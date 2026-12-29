"""Lane 2: one consult with an advisor CLI from a different model family.

The builder's family is established first and fails closed. The advisor comes
from the advisor order and can never be the builder's own family. Every
attempt is logged; a verdict also leaves a receipt, which is what counts as
"a consult on record". The budget is checked before anything runs.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from . import codes, lanes, prmerge
from .config import FAMILIES, SEATS

ADVISORS_DIR = Path(__file__).resolve().parent / "advisors"
WRAPPERS = {"claude": "ask-claude.sh", "gemini": "ask-gemini.sh", "codex": "ask-codex.sh", "grok": "ask-grok.sh"}
VERDICT_RE = re.compile(r"^\W{0,4}verdict\b[*_\s]{0,3}[:\-][*_\s]{0,4}\S", re.MULTILINE | re.IGNORECASE)
REPLY_FORMAT = 'Reply format: begin with one line "VERDICT: <your decision>", then at most 5 short bullets.'
TIMED_OUT = 124
# Some advisor wrappers hand the brief to their CLI as one argument, which the system limits.
ARGUMENT_ADVISORS = ("claude", "grok")
MAX_ARGUMENT_BYTES = 24000 if os.name == "nt" else 120000


class ConsultError(Exception):
    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


class AdvisorCannotTake(ConsultError):
    """This advisor cannot be given the brief, so it was not asked. Another one may take it."""


@dataclass
class ConsultResult:
    code: int
    status: str  # "verdict" | "no_verdict" | "failed"
    advisor: str
    verdict: str
    output: str
    stderr: str = ""


def find_bash(cfg, env):
    """A POSIX bash for the wrappers. Never the WSL launcher in system32."""
    explicit = env.get("AGENTSITTER_BASH") or cfg.get("bash")
    if explicit:
        return str(explicit)
    path = env.get("PATH")
    if os.name == "nt":
        git = shutil.which("git", path=path)
        if git:
            parents = Path(git).resolve().parents
            for level in (1, 2):
                if len(parents) > level:
                    candidate = parents[level] / "bin" / "bash.exe"
                    if candidate.is_file():
                        return str(candidate)
    found = shutil.which("bash", path=path)
    if found and "system32" not in found.lower():
        return found
    raise ConsultError("no POSIX bash found; set AGENTSITTER_BASH or the config key 'bash'", codes.USAGE)


def host_family(cfg, env):
    """The builder's model family, or ConsultError(FAMILY_UNKNOWN)."""
    declared = env.get("AGENTSITTER_HOST_FAMILY") or cfg.get("host_family")
    markers = {family for name, family in cfg["family_markers"].items() if env.get(name)}
    if declared and declared not in FAMILIES:
        raise ConsultError(f"builder family {declared!r} is not one of {', '.join(FAMILIES)}",
                           codes.FAMILY_UNKNOWN)
    if len(markers) > 1:
        raise ConsultError(f"session markers name more than one family ({', '.join(sorted(markers))})",
                           codes.FAMILY_UNKNOWN)
    if declared and markers and declared not in markers:
        raise ConsultError(f"declared builder family {declared!r} contradicts the session marker for "
                           f"{next(iter(markers))!r}", codes.FAMILY_UNKNOWN)
    if declared:
        return declared
    if markers:
        return next(iter(markers))
    raise ConsultError("builder family unknown; set AGENTSITTER_HOST_FAMILY", codes.FAMILY_UNKNOWN)


def order(cfg, builder):
    """The advisor families to ask, in turn. Never the builder's own."""
    return [family for family in cfg["advisor_order"] if family != builder]


def route(cfg, builder, seat):
    """(advisor, model, timeout) for this builder and seat."""
    if seat not in SEATS:
        raise ConsultError(f"unknown seat {seat!r}; expected one of {', '.join(SEATS)}", codes.USAGE)
    entry = cfg["seats"].get(builder, {}).get(seat, {})
    advisor = entry.get("advisor") or order(cfg, builder)[0]
    base = cfg["advisors"].get(advisor, {})
    model = entry.get("model", base.get("model"))
    timeout = entry.get("timeout", base.get("timeout"))
    return advisor, model, timeout


def since_reset(state):
    """Consult records since the most recent budget reset."""
    consults = state.records("consults")
    resets = state.records("budget-resets")
    start = resets[-1].get("consults_before", 0) if resets else 0
    return consults[start:]


def attempts(state, decision):
    """The records of this decision since the reset that count as an attempt at it. One pass
    down the advisor order is one attempt, however many advisors gave no verdict."""
    return [r for r in since_reset(state) if r.get("decision") == decision and not r.get("follows")]


def window(state, cfg):
    """The records that count against the window cap: since the reset, and with
    `budget.window_seconds` set only the recent ones. One whose time is unknown counts."""
    records, seconds = since_reset(state), cfg["budget"].get("window_seconds")
    if seconds is None:
        return records
    start = time.time() - seconds
    return [r for r in records if type(r.get("at")) is not int or r["at"] > start]


def rolls(cfg):
    """What to add to a message about a full window, when it empties by itself."""
    seconds = cfg["budget"].get("window_seconds")
    return "" if seconds is None else f" A consult also stops counting {seconds} seconds after it was made."


def _receipt_path(state, decision):
    return state.receipts / (hashlib.sha256(decision.encode("utf-8")).hexdigest()[:32] + ".json")


def has_cover(state, cfg, decision):
    """(covered, reason): a verdict is on record, or the consult budget for it failed out."""
    if _receipt_path(state, decision).is_file():
        return True, "a consult verdict is on record"
    failed = [r for r in attempts(state, decision) if r.get("status") != "verdict"]
    if len(failed) >= cfg["budget"]["per_decision"]:
        return True, f"{len(failed)} consult attempts failed; the builder decides and that is logged"
    return False, "no consult on record for this decision"


def _verdict_line(output):
    match = VERDICT_RE.search(output)
    if not match:
        return ""
    return output[match.start():].lstrip().splitlines()[0].strip()


def _text(value):
    if value is None:
        return ""
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else value


def _run_wrapper(args, env, timeout, cwd):
    """(exit code, stdout, stderr) of one advisor wrapper, started in `cwd`."""
    try:
        done = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              env=env, timeout=timeout, cwd=cwd)
        return done.returncode, done.stdout, done.stderr
    except subprocess.TimeoutExpired as exc:
        return TIMED_OUT, _text(exc.stdout), _text(exc.stderr)


def _write_receipt(path, receipt):
    """In one step, so that a stop at any moment leaves no half of a receipt."""
    fd, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.stem}-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
        for attempt in range(5):
            try:
                os.replace(temporary, str(path))
                return
            except PermissionError:  # on Windows another program can hold the old one open for a moment
                if attempt == 4:
                    raise
                time.sleep(0.1 * (attempt + 1))
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def consult_in_order(state, cfg, env, decision, seat, brief, cwd, tell=lambda result: None, run=_run_wrapper):
    """Ask the advisors in their order until one gives a verdict, whatever that verdict is.

    Only an advisor that fails, stays silent or cannot be given the brief is passed over: a
    verdict that rejects ends the turn, so nobody can go on asking until someone agrees. A seat with an advisor of its own in the
    config has just that one. `tell` gets each result that was passed over.
    """
    builder = host_family(cfg, env)
    if cfg["seats"].get(builder, {}).get(seat, {}).get("advisor"):
        return consult(state, cfg, env, decision, seat, brief, cwd, run=run)
    families, before = order(cfg, builder), None
    for family in families:
        try:
            result = consult(state, cfg, env, decision, seat, brief, cwd, advisor=family, run=run, follows=before)
        except AdvisorCannotTake as exc:
            if family == families[-1]:
                raise
            # Not asked, so nothing is on record and the next one is not a follow-up of it.
            tell(ConsultResult(codes.CONSULT_FAILED, "failed", family, "", "", str(exc)))
            continue
        except ConsultError as exc:
            # The window filled up on the way down: what was asked is on record, so say how it ended.
            if before and exc.code == codes.BUDGET_EXHAUSTED:
                return result
            raise
        if result.status == "verdict" or family == families[-1]:
            return result
        tell(result)
        before = family


def consult(state, cfg, env, decision, seat, brief, cwd, advisor=None, run=_run_wrapper, follows=None):
    """Ask one advisor and put the answer on record. `run` starts the wrapper, as `_run_wrapper` does.
    `follows` names the advisor that gave no verdict just before, in the same attempt."""
    raw_depth = env.get("ADVISOR_DEPTH", "0") or "0"
    # Anything but plain digits is treated as nested: an unreadable depth is not depth zero.
    depth = int(raw_depth) if raw_depth.isascii() and raw_depth.isdigit() else 1
    if depth >= 1:
        raise ConsultError("consult called from inside an advisor; consults do not nest", codes.RECURSION)

    builder = host_family(cfg, env)

    if advisor is None:
        advisor, model, timeout = route(cfg, builder, seat)
    else:
        base = cfg["advisors"].get(advisor, {})
        model, timeout = base.get("model"), base.get("timeout")
    if advisor == builder:
        raise ConsultError(f"advisor {advisor!r} is the builder's own family", codes.SELF_FAMILY)
    if advisor not in WRAPPERS:
        raise ConsultError(f"unknown advisor {advisor!r}; expected one of {', '.join(WRAPPERS)}", codes.USAGE)

    budget = cfg["budget"]
    if len(window(state, cfg)) >= budget["per_window"]:
        raise ConsultError(f"consult budget exhausted: the window cap of {budget['per_window']} consults is "
                           f"used up; the approver can reset the budget.{rolls(cfg)}", codes.BUDGET_EXHAUSTED)
    made = len(attempts(state, decision))
    if not follows and made >= budget["per_decision"]:
        raise ConsultError(f"consult budget exhausted: decision {decision!r} already had {made} attempts "
                           f"(per-decision cap {budget['per_decision']}); the approver must reset the budget",
                           codes.BUDGET_EXHAUSTED)

    # Some advisor CLIs read from the folder they are started in, whatever the wrapper is told.
    cwd = os.path.abspath(lanes.project_root(cwd))
    merging = decision.startswith(prmerge.PREFIX)
    if merging:
        limit = MAX_ARGUMENT_BYTES - len(REPLY_FORMAT) - 2 if advisor in ARGUMENT_ADVISORS else None
        try:
            brief = prmerge.review_brief(decision, brief, cwd, cfg, limit, env)
            cwd = prmerge.top_level(cwd, env)  # the brief names files from there
        except prmerge.BriefTooLong as exc:
            raise AdvisorCannotTake(str(exc), codes.USAGE) from None
        except prmerge.PrMergeError as exc:
            raise ConsultError(str(exc), codes.USAGE) from None

    bash = find_bash(cfg, env)
    timeout = int(timeout or 600)
    # A directory of its own: a wrapper may let the advisor read the brief's directory,
    # and that must not be the whole system temp directory.
    brief_dir = tempfile.mkdtemp(prefix="agentsitter-brief-")
    prompt_path = os.path.join(brief_dir, "brief.md")
    try:
        with open(prompt_path, "w", encoding="utf-8", newline="\n") as prompt:
            prompt.write(brief.rstrip("\n") + "\n\n" + REPLY_FORMAT + "\n")
        args = [bash, (ADVISORS_DIR / WRAPPERS[advisor]).as_posix(), "--prompt-file",
                Path(prompt_path).as_posix(), Path(cwd).as_posix()]
        if advisor == "gemini" and model:
            args.append(model)
        run_env = dict(env)
        run_env["AGENTSITTER_HOST_FAMILY"] = builder
        run_env[f"ASK_{advisor.upper()}_TIMEOUT"] = str(timeout)
        if model:
            run_env[f"ASK_{advisor.upper()}_MODEL"] = str(model)
        exit_code, output, stderr = run(args, run_env, timeout + 60, cwd)
    finally:
        shutil.rmtree(brief_dir, ignore_errors=True)

    verdict = _verdict_line(output) if exit_code == 0 else ""
    if merging and verdict != next((line.strip() for line in output.splitlines() if line.strip()), ""):
        verdict = ""  # a verdict further down may be quoted from the diff
    if exit_code != 0:
        status = "failed"
    elif not verdict:
        status = "no_verdict"
    else:
        status = "verdict"

    record = {"decision": decision, "seat": seat, "builder": builder, "advisor": advisor,
              "model": model, "status": status, "exit": exit_code}
    if follows:
        record["follows"] = follows
    state.append("consults", record)
    if status == "verdict":
        receipt = {"decision": decision, "seat": seat, "builder": builder, "advisor": advisor, "model": model,
                   "verdict": verdict, "output_sha256": hashlib.sha256(output.encode("utf-8")).hexdigest()}
        _write_receipt(_receipt_path(state, decision), receipt)
    return ConsultResult(codes.OK if status == "verdict" else codes.CONSULT_FAILED,
                         status, advisor, verdict, output, stderr)
