"""Enforcement: turn a lane classification into a decision the agent must obey.

Lane 1 runs. Lane 2 runs once a cross-family consult is on record for this exact
decision. Lane 3 runs only on a valid signed approval for this exact action;
otherwise a request is opened for the approver.
"""

import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from . import codes, consult, gate, gitpolicy, gitscan, hooks, lanes

RUN_PREFIX = re.compile(
    # agent-babysitter and babysitter are the pre-0.2.0 names.
    r"""^\s*(?:(?:agentsitter|(?:agent-)?babysitter)(?:\.exe)?|(?:"[^"]*python[^"]*"|'[^']*python[^']*'|\S*python\S*)\s+-m\s+(?:agentsitter|agent_babysitter)(?:\.__main__)?)\s+run\s+--(?:\s+|$)""",
    re.IGNORECASE,
)


@dataclass
class Outcome:
    code: int
    lane: int
    status: str
    message: str
    decision: str = ""
    seat: str = ""
    request_id: str = ""

    def as_dict(self):
        return {"lane": self.lane, "code": self.code, "status": self.status, "message": self.message,
                "decision": self.decision, "seat": self.seat, "request_id": self.request_id}


def _slash(path):
    return os.path.realpath(str(path)).replace("\\", "/")


USERINFO = re.compile(r"(\b[a-z][a-z0-9+.-]*://)[^/\s@'\x22]+@", re.IGNORECASE)


def redact(text):
    """The text with any URL credential (`scheme://user:secret@host`) hidden. For display and logs only."""
    return USERINFO.sub(r"\1***@", text)


def summarize(action):
    kind = action.get("kind")
    if kind == "command":
        return f"{action.get('command')}  (in {action.get('cwd')})"
    if kind in ("git-commit", "git-merge-commit"):
        return f"commit tree {str(action.get('tree'))[:12]} on {str(action.get('parent'))[:12]} in {action.get('repo')}"
    if kind == "git-push":
        refs = ", ".join(f"{u[0]} -> {u[2]}" for u in action.get("updates", []) if len(u) >= 3)
        return f"push to {action.get('remote')}: {refs}"
    if kind == "git-rebase":
        return f"rebase {action.get('branch')} onto {action.get('upstream')} in {action.get('repo')}"
    if kind == "edit":
        return f"{action.get('tool')} {action.get('path')}"
    if kind == "budget-reset":
        return f"reset the consult budget ({action.get('consults')} consults so far)"
    return json.dumps(action, sort_keys=True)[:200]


def command_action(command, cwd):
    return {"kind": "command", "command": RUN_PREFIX.sub("", command.strip(), count=1).strip(),
            "cwd": _slash(cwd)}


def approval_outcome(state, action, cfg, env, consume, lane, what, detail=None):
    """Lane 3 for any action: approved, or a request opened with instructions."""
    verdict = gate.verify(state, action, cfg, env, consume=consume)
    if verdict.ok:
        return Outcome(codes.OK, lane, "approved", f"{what}: a valid signed approval is on file.",
                       request_id=verdict.request_id)
    request_id = gate.open_request(state, action, detail)
    if verdict.code == "invalid":
        code, status = codes.APPROVAL_INVALID, "approval-invalid"
        lead = f"{what} is lane 3 and the approval on file is not valid ({verdict.reason})."
    else:
        code, status = codes.APPROVAL_REQUIRED, "approval-required"
        lead = f"{what} is lane 3 and needs a signed human approval."
    message = (f"{lead} Request {request_id} is open. Ask the approver to run "
               f"`agentsitter approve {request_id}` in their own terminal, then retry the identical "
               "action. An advisor's opinion never substitutes for this approval.")
    return Outcome(code, lane, status, message, request_id=request_id)


def record_autonomy(state, hook, allowed, reason):
    """Log one branch-aware git decision. The reason names checks, never secret text."""
    state.append("audit", {"git_hook": hook, "lane": 3,
                           "status": "autonomous-feature-branch" if allowed else "autonomy-declined",
                           "code": codes.OK if allowed else codes.APPROVAL_REQUIRED,
                           "reason": reason[:500]})


def consult_outcome(state, cfg, decision, seat, lane, what):
    """Lane 2 for any decision: covered, budget exhausted, or consult required."""
    covered, _ = consult.has_cover(state, cfg, decision)
    if covered:
        verdict_on_file = consult._receipt_path(state, decision).is_file()
        status = "consulted" if verdict_on_file else "consult-fallback"
        note = ("a consult verdict is on record" if verdict_on_file
                else "the consult attempts failed; proceed on your own judgment, which is logged")
        return Outcome(codes.OK, lane, status, f"{what}: {note}.", decision=decision, seat=seat)
    if len(consult.window(state)) >= cfg["budget"]["per_window"]:
        message = (f"{what} needs a consult, but the consult budget for this window is used up. Stop and "
                   "report your progress to the approver, who can run `agentsitter budget reset`.")
        return Outcome(codes.BUDGET_EXHAUSTED, lane, "budget-exhausted", message, decision=decision, seat=seat)
    message = (f"{what} is lane 2 and needs one cross-family consult on record first. Write the question "
               "and its context to a brief file, then run: "
               f"agentsitter consult --decision {decision} --seat {seat} --brief-file <file> "
               "and retry once you have weighed the verdict.")
    return Outcome(codes.CONSULT_REQUIRED, lane, "consult-required", message, decision=decision, seat=seat)


# Wrappers that only time or reshape output, taken with no options of their own.
OUTPUT_WRAPPERS = {"rtk", "time"}
# Words that set variables for what runs after them, or load a file that may.
ENV_WORDS = {"export", "unset", "declare", "typeset", "readonly", "local", "setx", "setenv", "source", "."}
POWERSHELL_ENV = re.compile(
    r"\$env:\w+\s*[-+]?=|SetEnvironmentVariable"
    r"|\b(?:Set-Item|si|New-Item|ni|Set-Content|sc|Remove-Item|ri|rm|del|Clear-Item|cli)\b[^;|\n]*\benv:",
    re.IGNORECASE)


def _sets_environment(command):
    """True when the command line may change the environment a later program runs in.

    Our git hook finds its config, trust anchor and state through HOME, its tools
    through PATH and git's own behaviour through GIT_*. A commit that sets any
    variable is therefore not left to the hook alone.
    """
    text = lanes.strip_heredocs(command)
    if POWERSHELL_ENV.search(text):
        return True
    for segment in lanes.split_segments(text):
        tokens = lanes._tokens(segment)
        while tokens:
            word = os.path.basename(tokens[0].replace("\\", "/")).lower()
            if lanes.ASSIGNMENT.match(tokens[0]) or word in ENV_WORDS:
                return True
            if word == "env" and len(tokens) > 1 and tokens[1].startswith("-"):
                return True
            if word == "set" and any(lanes.ASSIGNMENT.match(token) for token in tokens[1:]):
                return True
            if word not in lanes.PREFIX_WORDS:
                break
            tokens = tokens[1:]
            while tokens and (tokens[0].startswith("-") or tokens[0].isdigit()):
                tokens = tokens[1:]
    return False


def _changes_directory(command):
    segments = lanes.split_segments(lanes.strip_heredocs(command))
    return any(lanes._command_and_args(segment)[0] in lanes.CHDIR_WORDS for segment in segments)


def _git_words(segment):
    """The words of a segment that runs git itself, unquoted as the shell would, else None.

    A wrapper that only times or reshapes output may stand in front. Any other
    wrapper may change how git runs: `exec -c` clears the environment, and `env`,
    `command`, `nohup` and `xargs` take options we do not model.
    """
    try:
        words = shlex.split(segment, posix=True)
    except ValueError:
        return None
    if len(words) > 1 and lanes._word(words[0]) in OUTPUT_WRAPPERS:
        words = words[1:]
    return words if words and lanes._word(words[0]) == "git" else None


def _git_hook_covers(match, command, cwd, chdir, strict=False):
    """Our installed git hook will gate this match only if every part of the command
    line is git itself, git acts on cwd's repository, and it runs in the environment
    we were started in."""
    if chdir or _sets_environment(command):
        return False
    segments = lanes.split_segments(lanes.strip_heredocs(command))
    if any(_git_words(segment) is None for segment in segments):
        # Anything beside git on the line can change what `git` means or where it runs:
        # a shell function or alias named git, eval, a variable set in a way we do not model.
        return False
    words = _git_words(match.segment)
    if words is None:
        return False
    raw = match.segment
    if strict and (
            # A backslash before a quote is an escape to POSIX shells and a literal to PowerShell,
            # and a shell expands `${x}`, a backtick, `$'..'` and `{a,b}` before git sees any
            # word, so which words git receives is not known from the text.
            re.search(r"\\[\"']|\$|`|\{[^{}\s]*(?:,|\.\.)[^{}\s]*\}", raw)
            # The same flags, found in the text itself, wherever the words were split. This also
            # refuses a message that merely contains such a word; an approval covers it.
            or re.search(r"(?<![\w-])--no-v", raw)
            or (match.rule_id == "git-commit"
                and re.search(r"(?<![\w-])(?:--am|-[A-Za-z0-9]*n[A-Za-z0-9]*(?![\w-]))", raw))):
        return False
    args = words[1:]
    if not args or args[0].startswith("-"):
        # An option before the subcommand (-C, -c, --git-dir, --work-tree, --config-env,
        # --namespace, ...) can move git to another repository or change which hooks run.
        return False
    # Every word after the subcommand counts, including those after a "--": `-m` can take
    # "--" as its message, which leaves `--amend` or `-nm1` after it still live options.
    options = args[1:]
    if match.rule_id == "git-rebase" and any(arg.startswith("-") for arg in options):
        # The pre-rebase hook is told only the upstream and the branch. --onto (which git
        # also accepts abbreviated) and every other option are outside what it can bind.
        return False
    if any(arg.startswith("--no-v") for arg in options):
        return False  # --no-verify, which git accepts abbreviated, skips the hook
    if match.rule_id == "git-commit":
        if any(arg.startswith("--am") for arg in options):
            # The hook sees the same tree and HEAD for a new commit and for an amend, but
            # an amend replaces HEAD. git accepts --amend abbreviated.
            return False
        if any(arg.startswith("-") and not arg.startswith("--") and "n" in arg[1:] for arg in options):
            return False  # -n is --no-verify for git commit
    return hooks.installed(lanes.project_root(cwd), match.git_hook)


def check_command(command, cwd, cfg, env, state, mode="run", consume=False):
    result = lanes.classify(command, cwd, cfg, env=env)
    chdir = _changes_directory(command)
    live, deferred_to_git = [], False
    for match in result.matches:
        if match.lane == 3 and match.git_hook and _git_hook_covers(match, command, cwd, chdir, cfg["git"]["autonomous_feature_branch"]):
            deferred_to_git = True
            continue
        live.append(match)

    action = command_action(command, cwd)
    shown = f"`{redact(action['command'])}`"
    if any(m.terminal_only for m in live):
        outcome = Outcome(codes.APPROVE_REFUSED, result.lane, "terminal-only",
                          f"{shown} can only be run by the approver in their own terminal; "
                          "refusing without opening an approval request.")
    elif mode == "hook" and any(m.lane == 3 for m in live) and RUN_PREFIX.match(command):
        # Approving here and again inside `agentsitter run` would spend the approval
        # twice, so the hook sends the agent to the unwrapped command instead.
        outcome = Outcome(codes.APPROVAL_REQUIRED, result.lane, "approval-required",
                          f"{shown} is lane 3. This session is already governed by a hook, so run the "
                          "command directly without the `agentsitter run --` wrapper; the hook will then "
                          "open an approval request for it.")
    elif any(m.lane == 3 for m in live):
        outcome = approval_outcome(state, action, cfg, env, consume, result.lane, shown)
    elif any(m.lane == 2 for m in live):
        seat = next(m.seat for m in live if m.lane == 2) or "code"
        outcome = consult_outcome(state, cfg, gate.action_digest(action), seat, result.lane, shown)
    elif deferred_to_git:
        if cfg["git"]["autonomous_feature_branch"]:
            note = ("our git hook will decide: a feature-branch commit, or a non-force push of a feature "
                    "branch to an allowed remote with a clean secret and size scan, goes through; anything "
                    "else needs an approval bound to the exact content.")
        else:
            note = "our git hook will require an approval bound to the exact content."
        outcome = Outcome(codes.OK, result.lane, "deferred-to-git-hook", f"{shown}: {note}")
    else:
        outcome = Outcome(codes.OK, result.lane, "routine", f"{shown}: routine.")
    state.append("audit", {"command": redact(command), "lane": result.lane, "status": outcome.status,
                           "code": outcome.code})
    return outcome


class CheckpointError(Exception):
    """The change set cannot be read. Callers fail closed: unknown is not routine."""


CHECKPOINT_BASE_RE = re.compile(r"^(?:HEAD|[0-9a-f]{40}(?:[0-9a-f]{24})?)$")


def _remaining_timeout(deadline, default=60):
    if deadline is None:
        return default
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CheckpointError("cannot read the change set: hook deadline exceeded")
    return remaining


def _git(root, *args, deadline=None):
    try:
        return subprocess.run(["git", "--no-optional-locks", "-C", str(root), *args],
                              capture_output=True, timeout=_remaining_timeout(deadline))
    except subprocess.TimeoutExpired as exc:
        raise CheckpointError(f"cannot read the change set: git {args[0]} timed out") from exc
    except OSError as exc:
        raise CheckpointError(f"cannot read the change set: git {args[0]} failed ({exc})") from exc


def _git_output(root, *args, deadline=None):
    done = _git(root, *args, deadline=deadline)
    if done.returncode != 0:
        detail = done.stderr.decode("utf-8", "replace").strip().splitlines()
        raise CheckpointError(f"cannot read the change set: git {args[0]} failed"
                              + (f" ({detail[0]})" if detail else ""))
    return done.stdout


HISTORY_LIMIT = 10000


def record_waived_commit(state, action):
    """Note a commit that the hook lets through unsigned, so that a later checkpoint still sees it.

    The commit does not exist yet. Its parent and its tree name it exactly once it does."""
    state.append("waived-commits", {"parent": action["parent"], "tree": action["tree"]})


def _unreviewed_commits(root, state, deadline):
    """{commit: its parent} for the unsigned commits in the history of HEAD that no review has covered."""
    waived = {("" if r.get("parent") == "none" else r.get("parent"), r.get("tree"))
              for r in state.records("waived-commits")}
    if not waived:
        return {}
    done = {commit for r in state.records("reviewed-commits") for commit in r.get("commits", [])}
    history = _git_output(root, "log", "--no-show-signature", f"--max-count={HISTORY_LIMIT}", "--format=%H,%P,%T",
                          "HEAD", "--", deadline=deadline).decode("ascii", "replace")
    found = {}
    for line in history.splitlines():
        commit, parent, tree = line.split(",")
        if (parent, tree) in waived and commit not in done:
            found[commit] = parent
    return found


def _published_bases(root, cfg, deadline):
    """Where the history of HEAD leaves the protected branches: what lies before was accepted there."""
    try:
        branches = gitpolicy.Branches(gitscan.Git(cwd=root), cfg["git"])
    except gitscan.ScanError as exc:
        raise CheckpointError(f"cannot read the change set: {exc}") from exc
    names = _git_output(root, "for-each-ref", "--format=%(refname)", "refs/remotes", "refs/heads",
                        deadline=deadline).decode("utf-8", "replace").splitlines()
    remote = [name for name in names for prefix in (f"refs/remotes/{r}/" for r in cfg["git"]["allowed_remotes"])
              if name.startswith(prefix) and branches.protects(gitpolicy.HEADS + name[len(prefix):])]
    # A local branch says less than the remote it follows, so it counts only when there is no remote one.
    local = [name for name in names if name.startswith(gitpolicy.HEADS) and branches.protects(name)]
    bases = []
    for name in remote or local:
        found = _git(root, "merge-base", "HEAD", name, deadline=deadline)
        if found.returncode == 0:
            bases.append(found.stdout.decode("ascii", "replace").strip())
    return bases


def _review_base(root, head, cfg, env, state, deadline):
    """(commit to compare against, the unsigned commits after it).

    With nothing unsigned in the history that is HEAD: only what is not committed yet counts."""
    if env.get("AGENTSITTER_SUPERVISE_RUN"):
        return head, []  # the run itself has every commit reviewed
    commits = _unreviewed_commits(root, state, deadline)
    if not commits:
        return head, []
    parents = sorted(set(commits.values()))
    shared = _git(root, "merge-base", "--octopus", *parents[:200], deadline=deadline) if all(parents) else None
    start = shared.stdout.decode("ascii", "replace").strip() if shared and shared.returncode == 0 else ""
    published = _published_bases(root, cfg, deadline)
    if published:
        # Only the newest count. After a merge from the protected branch that is where it was merged from,
        # and comparing with it leaves out what the merge brought in.
        newest = _git_output(root, "merge-base", "--independent", *filter(None, [start, *published]),
                             deadline=deadline).decode("ascii", "replace").split()
        start = next((base for base in published if base in newest), start)
    return start or _empty_tree(root, deadline), sorted(commits)


def _empty_tree(root, deadline):
    try:
        done = subprocess.run(["git", "-C", str(root), "hash-object", "-t", "tree", "--stdin"], input=b"",
                              capture_output=True, timeout=_remaining_timeout(deadline))
    except (OSError, subprocess.SubprocessError) as exc:
        raise CheckpointError(f"cannot read the change set: git hash-object failed ({exc})") from exc
    return done.stdout.decode("ascii").strip()


def _read_entry(root, path):
    """(mode, content) of a file or link in the work tree; the content of a link is its target."""
    full = os.path.join(str(root), path)
    shown = path.encode("utf-8", "replace").decode("utf-8")
    try:
        before = os.lstat(full)
        if stat.S_ISLNK(before.st_mode):
            return "120000", os.readlink(full).encode("utf-8", "surrogateescape")
        if not stat.S_ISREG(before.st_mode):
            raise CheckpointError(f"cannot read the change set: {shown} is not a regular file")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        if os.name != "nt":
            flags |= getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(full, flags), "rb") as handle:
            opened = os.fstat(handle.fileno())
            if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
                raise CheckpointError(f"cannot read the change set: {shown} changed while reading")
            executable = os.name != "nt" and before.st_mode & stat.S_IXUSR
            return "100755" if executable else "100644", handle.read()
    except (OSError, UnicodeEncodeError) as exc:
        raise CheckpointError(f"cannot read the change set: {shown}: {exc}") from exc


def checkpoint(cwd, cfg, env, state, base=None, deadline=None):
    """Lane 2 when the finished change set is big or touches sensitive paths.

    The change set is what is not committed yet, and every commit that was let through
    unsigned and that no review has covered."""
    found = _git(cwd, "rev-parse", "--show-toplevel", deadline=deadline)
    if found.returncode != 0 or not found.stdout.strip():
        return Outcome(codes.OK, 1, "routine", "Not a git repository: no change set to check.")
    root = Path(found.stdout.decode("utf-8").strip())
    if base is not None and (not isinstance(base, str) or not CHECKPOINT_BASE_RE.fullmatch(base)):
        raise CheckpointError("cannot read the change set: invalid checkpoint base")
    commits = []
    named = _git(root, "rev-parse", "--verify", "-q", "HEAD", deadline=deadline)
    head = named.stdout.decode("ascii", "replace").strip() if named.returncode == 0 else ""
    if base is None:
        base, commits = _review_base(root, head, cfg, env, state, deadline) if head else (_empty_tree(root, deadline), [])
    elif base == "HEAD":
        base = head
    if not base:
        raise CheckpointError("cannot read the change set: git could not name a base to compare against")

    def names(raw):
        # The names as git holds them, so that every one of them can be opened.
        return [part.decode("utf-8", "surrogateescape") for part in raw.split(b"\0") if part]

    diff_args = ("diff", "--no-color", "--no-ext-diff", "--no-renames")
    raw = names(_git_output(root, *diff_args, "--raw", "--no-abbrev", "-z", base, "--", deadline=deadline))
    numstat = _git_output(root, *diff_args, "--numstat", "-z", base, "--", deadline=deadline)
    untracked = names(_git_output(root, "ls-files", "--others", "--exclude-standard", "-z", deadline=deadline))

    # The digest names the base and what each changed path holds now. Committing the same work
    # changes neither, so a review done before the commit still counts after it.
    files, lines, held = [], 0, {}
    for record in names(numstat):
        parts = record.split("\t", 2)
        lines += sum(int(n) for n in parts[:2] if n.isdigit())
    for info, path in zip(raw[::2], raw[1::2]):
        mode, files = info.split()[1], files + [path]
        if mode == "160000":  # a submodule: git's own words for the commit it is at
            held[path] = mode, _git_output(root, *diff_args, base, "--", path, deadline=deadline)
        elif mode == "000000" and not (info.endswith("U") and os.path.lexists(os.path.join(str(root), path))):
            held[path] = mode, b""
        else:
            _remaining_timeout(deadline)
            held[path] = mode, _read_entry(root, path)[1]
    for path in untracked:
        _remaining_timeout(deadline)
        files.append(path)
        held[path] = mode, content = _read_entry(root, path)
        if mode != "120000":
            lines += content.count(b"\n") + (1 if content and not content.endswith(b"\n") else 0)
    digest = hashlib.sha256(base.encode("ascii"))
    for path, (mode, content) in sorted(held.items()):
        digest.update(f"\0{path}\0{mode}\0{hashlib.sha256(content).hexdigest()}".encode("utf-8", "surrogateescape"))
    files = [path.encode("utf-8", "surrogateescape").decode("utf-8", "replace") for path in dict.fromkeys(files)]

    limits = cfg["changeset"]
    sensitive = sorted({f for f in files for pattern in limits["sensitive_paths"] if re.search(pattern, f)})
    reasons = []
    if len(files) > limits["max_files"]:
        reasons.append(f"{len(files)} files changed (limit {limits['max_files']})")
    if lines > limits["max_lines"]:
        reasons.append(f"{lines} lines changed (limit {limits['max_lines']})")
    if sensitive:
        reasons.append("sensitive paths: " + ", ".join(sensitive))
    if not reasons:
        return Outcome(codes.OK, 1, "routine", f"Change set is routine ({len(files)} files, {lines} lines).")
    since = f", with {len(commits)} unsigned commit(s) since {base[:12]}," if commits else ""
    what = f"This change set{since} (" + "; ".join(reasons) + ")"
    outcome = consult_outcome(state, cfg, "changeset:" + digest.hexdigest(), "code", 2, what)
    if commits and outcome.status == "consulted" and not untracked and _git(
            root, "diff", "--quiet", "--no-ext-diff", "HEAD", "--", deadline=deadline).returncode == 0:
        # All of it is in these commits, and a verdict on it is on record. Failed consults do not count here.
        state.append("reviewed-commits", {"commits": commits})
    return outcome
