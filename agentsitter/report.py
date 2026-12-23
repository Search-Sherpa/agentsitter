"""The morning handoff report: what a run finished, decided, and left for a person.

Deterministic: the same manifest, run record and worktree state give the same
bytes. No model is called, no clock is read and nothing is written except the
report file itself.

Titles, reasons, commands and advisor replies come from agents, so every one is
cleaned before it is shown (`sanitize_display`). The approve and resume commands
are the exception: a person pastes them, so they are built only from checked
parts and are either exact or not shown at all.

The run record (`run.json`) holds:

  v, run_id, run_branch, base_sha, worktree, builder, manifest_sha256
  tasks: {task id: {status, retry_count, commit_sha, request_ids, reason,
                    empty_diff, verify_results: [{command, exit_code}],
                    review: {advisor, decision, verdict},
                    parked_ref, patch}}

`empty_diff` is true only when the host saw that an allowed task changed nothing. Such a
task has no commit, no review and no consult for its attempt.
`verdict` is the parsed verdict (`APPROVE` or `VERDICT: APPROVE`), without comments,
and `decision` is the consult's key, `supervise:<run_id>:<task id>:<attempt>`,
where the attempt is `retry_count` (0 when absent, never above the task's or the config's retry
limit) plus one. The consult's ledger line and receipt must be there and agree (same seat as the task, no
comment on its verdict line either), and the ledger must hold exactly one verdict for that
decision: without this the task is not reported as verified. Nor is any task when
`manifest_sha256` is absent, since the run may have been of another manifest.
"""

import hashlib
import json
import os
import re
import stat
import tempfile
import time
import unicodedata
from pathlib import Path

from . import config, enforce, gate, manifest as manifest_mod, state as state_mod
from .display import (MAX_DISPLAY_INPUT, MAX_PATH_CHARS, clean_text, describe_error, has_credential,
                      sanitize_display)

SECTIONS = ("Completed & Verified", "Advisor Decisions Logged", "Pending Lane 3 Approvals",
            "Skipped / Failed / Escalated")
NOT_RESUMABLE_NOTE = ("Edit-type and secret-scan blocks are not resumable: an approval does not restart "
                      "them. Handle that work by hand.")
MAX_LEDGER_BYTES = 8 * 1024 * 1024
MAX_LISTED_DECISIONS = 500  # the most recent ones; more would bury the rest of the report
MAX_RECEIPT_BYTES = 256 * 1024

RUN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
REQUEST_ID_RE = re.compile(r"[0-9a-f]{16}")
COMMIT_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
APPROVE_RE = re.compile(r"(?:VERDICT:[ \t]*)?APPROVE")
# A receipt keeps the advisor's whole verdict line. Only a line that says nothing else is an
# approval: words after APPROVE can take it back. Bold or italic marks are no words.
RECEIPT_APPROVE_RE = re.compile(r"[*_]{0,3}VERDICT:[*_ \t]{0,8}APPROVE[*_]{0,3}\.?[*_]{0,3}")
DECISION_RE = re.compile(r"supervise:([^:]+):([^:]+):([0-9]+)")
CONSULT_STATUSES = ("verdict", "failed", "no_verdict")
ATTEMPT_RE = re.compile(r"[1-9][0-9]{0,5}")


class ReportError(Exception):
    """The run record cannot be reported on. Nothing is guessed in its place."""


# ---- reading the worktree's state ------------------------------------------------

class _ReadOnlyState(state_mod.State):
    """The state's paths, without creating the directories they name."""

    def _dir(self, name):
        return Path(self.root) / name


def _decode(raw):
    return json.loads(raw.decode("utf-8"), object_pairs_hook=manifest_mod.unique_pairs)


def _is_absent(path):
    """True only when there is nothing at `path` in a directory that is there, or could be made.

    A link to nowhere, a file in the place of a directory, and a place that cannot be looked
    at also make a read fail, but there they may hide what was recorded."""
    path = Path(path)
    for place in (path, *path.parents):
        try:
            os.lstat(str(place))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):  # ValueError: a path that no file can have
            return False
        return place != path and os.path.isdir(str(place))
    return False


def _read_ledger(path, warnings):
    """(records, complete, raw): `complete` is False when any of the ledger could not be read or
    does not say which decision it is about and how that went. `raw` is None without a ledger."""
    if _is_absent(path):
        return [], True, None
    try:
        raw = manifest_mod.read_regular_file(path, MAX_LEDGER_BYTES)
    except (OSError, ValueError) as exc:
        warnings.append(f"The consult ledger could not be read ({describe_error(exc)}); "
                        "the decisions listed here are incomplete.")
        return [], False, None
    records, bad, vague = [], 0, 0
    for line in raw.split(b"\n"):
        if not line.strip():
            continue
        try:
            record = _decode(line)
        except (ValueError, RecursionError, manifest_mod.ManifestError):
            record = None
        if isinstance(record, dict):
            records.append(record)
            if (not isinstance(record.get("decision"), str) or not record["decision"].strip()
                    or record.get("status") not in CONSULT_STATUSES):
                vague += 1
        else:
            bad += 1
    if bad:
        warnings.append(f"{bad} line(s) of the consult ledger could not be read and are not listed.")
    if vague:
        warnings.append(f"{vague} line(s) of the consult ledger do not name a decision and a known outcome.")
    return records, not bad and not vague, raw


def _receipt_name(decision):
    return hashlib.sha256(decision.encode("utf-8", "replace")).hexdigest()[:32] + ".json"


def _read_receipts(root, consults, run_id):
    """({file name: receipt}, lost): every saved receipt, {} for one that cannot be used.

    `lost` is True when a receipt of this run has no verdict on the ledger, or when a receipt
    cannot be read or is filed under another decision's name, so that it may be such a one. The
    ledger line is written before the receipt, so the ledger has lost it, and maybe others."""
    listed = {_receipt_name(record["decision"]) for record in consults
              if isinstance(record.get("decision"), str) and record.get("status") == "verdict"}
    try:
        names = [name for name in os.listdir(str(root / "receipts")) if name.lower().endswith(".json")]
    except (OSError, ValueError):
        return {}, not _is_absent(root / "receipts")
    receipts, lost = {}, False
    for name in names:
        receipts[name] = {}
        try:
            receipt = _decode(manifest_mod.read_regular_file(root / "receipts" / name, MAX_RECEIPT_BYTES))
            decision = receipt["decision"]
            if _receipt_name(decision) == name:
                receipts[name] = receipt
                lost = lost or (name not in listed and decision.startswith(f"supervise:{run_id}:"))
            else:
                lost = True
        except (OSError, ValueError, RecursionError, manifest_mod.ManifestError, AttributeError, KeyError, TypeError):
            lost = True
    return receipts, lost


def collect_records(worktree_state, run):
    """Read what the report joins from the worktree's state, without creating anything there."""
    root = Path(worktree_state.root)
    warnings = []
    consults, complete, raw = _read_ledger(root / "consults.jsonl", warnings)
    saved, lost = _read_receipts(root, consults, run.get("run_id") if isinstance(run, dict) else None)
    if lost:
        complete = False
        warnings.append("The consult ledger and the saved receipts do not match; the decisions listed here "
                        "may be incomplete.")
    # A consult writes its line before its receipt, so a receipt read above that is newer than
    # the ledger read above shows as a change of the ledger here.
    if complete and _read_ledger(root / "consults.jsonl", [])[1:] != (True, raw):
        complete = False
        warnings.append("The consult ledger changed while it was being read; make the report again.")
    # A review names its decision itself, so its receipt is used even when the ledger lacks it.
    reviews = [entry.get("review") for entry in _run_tasks(run).values()]
    named = [record.get("decision") for record in consults + [item for item in reviews if isinstance(item, dict)]]
    receipts = {decision: saved[_receipt_name(decision)] for decision in named
                if isinstance(decision, str) and _receipt_name(decision) in saved}
    requests = {}
    for entry in _run_tasks(run).values():
        for request_id in _request_ids(entry):
            if not REQUEST_ID_RE.fullmatch(request_id):
                continue
            try:
                requests[request_id] = gate.load_request(_ReadOnlyState(root), request_id)
            except (gate.GateError, OSError, ValueError, TypeError, RecursionError):
                continue  # reported as a request that could not be verified
    return {"consults": consults, "consults_complete": complete, "receipts": receipts, "requests": requests,
            "warnings": warnings}


# ---- the run record --------------------------------------------------------------

def _run_tasks(run):
    tasks = run.get("tasks") if isinstance(run, dict) else None
    if not isinstance(tasks, dict) or not all(isinstance(entry, dict) for entry in tasks.values()):
        raise ReportError("run record: tasks must map task ids to objects")
    return tasks


def _request_ids(entry):
    found = entry.get("request_ids")
    found = [] if found is None else found
    if not isinstance(found, list) or not all(isinstance(item, str) for item in found):
        raise ReportError("run record: request_ids must be a list of strings")
    return list(dict.fromkeys(found))


def _check_run(run, manifest):
    tasks = _run_tasks(run)
    if not manifest_mod.is_strict_int(run.get("v")) or run["v"] != 1:
        raise ReportError("run record: v must be the integer 1")
    if not isinstance(run.get("run_id"), str) or not RUN_ID_RE.fullmatch(run["run_id"]):
        raise ReportError("run record: run_id is missing or malformed")
    if has_credential(run["run_id"]):
        raise ReportError("run record: run_id looks like a credential")
    strangers = sorted(set(tasks) - {task["id"] for task in manifest["tasks"]})
    if strangers:
        raise ReportError("run record names tasks the manifest does not have: "
                          + ", ".join(clean_text(name, 64) for name in strangers[:5]))
    if "manifest_sha256" in run and run["manifest_sha256"] != manifest_mod.snapshot_digest(manifest):
        raise ReportError("run record was made from a different manifest (manifest_sha256 does not match)")
    return tasks


def _missing_evidence(task, entry, run, records, retry_limit):
    """Why a task recorded as done does not count as verified. Empty when it does."""
    problems = []
    if "manifest_sha256" not in run:  # one that is there was checked against this manifest
        problems.append("the run record does not say which manifest it ran")
    commit = entry.get("commit_sha")
    committed = isinstance(commit, str) and bool(COMMIT_RE.fullmatch(commit)) and set(commit) != {"0"}
    # Nothing changed, so there is nothing to commit or to review. The permission alone
    # does not show that: the host must have recorded it, and nothing may contradict it.
    empty = (task["allow_empty_diff"] and entry.get("empty_diff") is True and commit is None
             and entry.get("review") is None)
    if not committed and not empty:
        problems.append("no commit recorded")
    if not empty and entry.get("empty_diff") not in (None, False):
        problems.append("the record says that nothing changed, which the rest of it or the manifest contradicts")
    results = entry.get("verify_results")
    results = results if isinstance(results, list) and all(isinstance(r, dict) for r in results) else []
    if [result.get("command") for result in results] != task["verify"]:
        problems.append("verify results do not cover every verify command")
    elif not all(manifest_mod.is_strict_int(r.get("exit_code")) and r["exit_code"] == 0 for r in results):
        problems.append("a verify command did not pass")
    attempt = _current_attempt(entry, task, retry_limit)
    if empty:
        if not records.get("consults_complete"):
            problems.append("the consult records are not complete, so a later attempt may be missing")
        elif attempt is None or not _none_after(attempt - 1, run, task, records):
            problems.append("the record is not of the task's latest attempt, or that attempt was reviewed")
    else:
        review = entry.get("review") if isinstance(entry.get("review"), dict) else {}
        advisor, builder, decision = review.get("advisor"), run.get("builder"), review.get("decision")
        named = DECISION_RE.fullmatch(decision) if isinstance(decision, str) else None
        if not isinstance(review.get("verdict"), str) or not APPROVE_RE.fullmatch(review["verdict"].strip()):
            problems.append("no approving review recorded")
        elif advisor not in config.FAMILIES or builder not in config.FAMILIES or advisor == builder:
            problems.append("the review is not from another model family")
        elif not named or named.groups()[:2] != (run["run_id"], task["id"]):
            problems.append("the review was not made for this task in this run")
        elif decision not in records["receipts"]:
            problems.append("no consult receipt was found for the recorded review")
        elif not records.get("consults_complete"):
            problems.append("the consult records are not complete, so a later review may be missing")
        elif attempt is None or named.group(3) != str(attempt) or not _none_after(attempt, run, task, records):
            problems.append("the review is not of the task's latest attempt")
        elif not _receipt_approves(records, decision, advisor, builder, task["seat"]):
            problems.append("the consult receipt does not agree with the recorded review")
    return problems


def _current_attempt(entry, task, retry_limit):
    """The number of the attempt the run record is at, or None when the task may not have had it."""
    retries = entry.get("retry_count", 0)
    limit = min(task.get("max_retries", retry_limit), retry_limit)
    return retries + 1 if manifest_mod.is_strict_int(retries) and 0 <= retries <= limit else None


def _none_after(attempt, run, task, records):
    """True when every attempt the ledger names for this task is a readable number up to `attempt`."""
    prefix = f"supervise:{run['run_id']}:{task['id']}:"
    others = [record["decision"][len(prefix):] for record in records["consults"]
              if isinstance(record.get("decision"), str) and record["decision"].startswith(prefix)]
    return all(ATTEMPT_RE.fullmatch(other) and int(other) <= attempt for other in others)


def _receipt_approves(records, decision, advisor, builder, seat):
    """True when the receipt is a plain approval by this advisor for this builder and seat,
    and matches the decision's only verdict on the ledger. With several, the receipt may be an
    earlier one's: the ledger line is written first, and a stop can come before the receipt."""
    receipt = records["receipts"][decision]
    if (receipt.get("advisor"), receipt.get("builder"), receipt.get("seat")) != (advisor, builder, seat):
        return False
    if not isinstance(receipt.get("verdict"), str) or not RECEIPT_APPROVE_RE.fullmatch(receipt["verdict"].strip()):
        return False
    listed = [record for record in records["consults"]
              if record.get("decision") == decision and record.get("status") == "verdict"]
    return len(listed) == 1 and _receipt_matches(receipt, listed[0])


def _quoted_path(path):
    """`path` as one shell word that is the same in the shells a person may paste into, or None.

    None also when the path looks like it holds a credential: a command is shown exactly
    or not at all.
    """
    # Pi and Pf hold the curly quotes, which PowerShell reads as quotes; Ps and Pe hold
    # low quotes beside ordinary brackets.
    if not isinstance(path, str) or len(path) > MAX_DISPLAY_INPUT or any(
            unicodedata.category(char) in ("Cc", "Cf", "Cs", "Zl", "Zp", "Pi", "Pf") or char in "\u201a\u201e"
            for char in path) or has_credential(path):
        return None
    if re.match(r"[A-Za-z]:[\\/]|\\\\", path):
        path = path.replace("\\", "/")  # a bare backslash is an escape to a POSIX shell
    elif not path.startswith("/"):
        return None
    if re.fullmatch(r"[A-Za-z0-9/._:+-]+", path):
        return path
    # Only single quotes hold these, and cmd.exe does not treat those as quotes at all.
    return None if re.search(r"[\"$`\\!%]", path) else f'"{path}"'


def _resumable(action):
    """True for a complete action of a kind the run can pick up again once it is approved."""
    needed = {"command": ("command", "cwd"), "git-commit": ("repo", "tree", "parent")}.get(
        action["kind"] if isinstance(action.get("kind"), str) else None)
    if needed is None or not all(isinstance(action.get(key), str) and action[key].strip() for key in needed):
        return False
    return action["kind"] == "command" or (
        bool(COMMIT_RE.fullmatch(action["tree"]))
        and (action["parent"] == "none" or bool(COMMIT_RE.fullmatch(action["parent"]))))


def _showable(action):
    """`action` with every string already cleaned, since a summary may write strings out
    escaped, and with a list or an object only named. A push's list of updates stays.

    A name that is not clean is replaced, so it cannot take the place of a real one."""
    shown = {}
    for number, (key, value) in enumerate(action.items(), 1):
        if key != "updates":
            name = key if clean_text(key, 40) == key else f"(unreadable name {number})"
            shown[name] = clean_text(value, MAX_DISPLAY_INPUT) if value is not None else None
    updates = action.get("updates")
    if isinstance(updates, list):
        shown["updates"] = [[clean_text(part) for part in update] for update in updates if isinstance(update, list)]
    return shown


def _describe_request(request_id, document, worktree):
    action = document.get("action") if isinstance(document, dict) else None
    if not REQUEST_ID_RE.fullmatch(request_id) or not isinstance(action, dict):
        return {"id": clean_text(request_id, 64), "kind": "unknown", "resumable": False, "approve_command": None,
                "summary": "The request record is missing or does not verify; inspect it before approving anything."}
    try:
        summary = enforce.summarize(_showable(action))
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        summary = "The request's action cannot be summarized."
    resumable = _resumable(action)
    path = _quoted_path(worktree)
    return {"id": request_id, "kind": clean_text(action.get("kind"), 40), "resumable": resumable,
            "summary": clean_text(summary),
            "approve_command": f"agentsitter approve --cwd {path} {request_id}" if resumable and path else None}


def _unblocked_by(tasks, task_id, statuses):
    """(unblocked, still blocked): the unfinished tasks downstream of `task_id` that finishing it
    would newly free to run in turn, and those that would stay held back. A task that can
    already run without it is in neither."""
    finished = {name for name, status in statuses.items() if status == "done"}
    without, given = _reachable(tasks, statuses, finished), _reachable(tasks, statuses, finished | {task_id})
    downstream = [name for name in manifest_mod.downstream_dependents(tasks, task_id)
                  if name not in finished and name not in without]
    return [name for name in downstream if name in given], [name for name in downstream if name not in given]


def _reachable(tasks, statuses, finished):
    """`finished`, and every waiting task that can run in turn once those are done."""
    reachable, progress = set(finished), True
    while progress:
        progress = False
        for task in tasks:
            if (task["id"] not in reachable and statuses[task["id"]] in ("ready", "skipped")
                    and reachable.issuperset(task["depends_on"])):
                reachable.add(task["id"])
                progress = True
    return reachable


# ---- building --------------------------------------------------------------------

def _consult_time(value):
    try:
        if manifest_mod.is_strict_int(value) and value >= 0:
            return time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(value))
    except (OverflowError, OSError, ValueError):
        pass
    return ""


def _receipt_matches(receipt, record):
    """True when the receipt is complete and was written for this consult."""
    if receipt is None or not isinstance(receipt.get("verdict"), str):
        return False
    builder, advisor = record.get("builder"), record.get("advisor")
    if (builder not in config.FAMILIES or advisor not in config.FAMILIES or builder == advisor
            or record.get("seat") not in config.SEATS
            or not (record.get("model") is None or isinstance(record["model"], str))
            or not manifest_mod.is_strict_int(record.get("exit")) or record["exit"] != 0):
        return False
    if record.get("verdict", receipt["verdict"]) != receipt["verdict"]:
        return False  # the ledger need not repeat the verdict, but must not say another
    return all(key in receipt and key in record and receipt[key] == record[key]
               for key in ("advisor", "builder", "seat", "model"))


def _advisor_decisions(records, run_id):
    """The last MAX_LISTED_DECISIONS consults on the ledger, oldest first, with the verdict each
    one's receipt holds."""
    # A decision has one receipt, which its latest verdict overwrites.
    latest, repeated = {}, set()
    for index, record in enumerate(records["consults"]):
        if record.get("status") == "verdict" and isinstance(record.get("decision"), str):
            if record["decision"] in latest:
                repeated.add(record["decision"])
            latest[record["decision"]] = index
    out = []
    first = max(0, len(records["consults"]) - MAX_LISTED_DECISIONS)
    for index, record in enumerate(records["consults"][first:], first):
        decision = record.get("decision")
        known = decision if isinstance(decision, str) else ""
        receipt = records["receipts"].get(known)
        if record.get("status") != "verdict":
            verdict = "No verdict: the consult did not succeed."
        elif latest.get(known) != index:
            verdict = "Replaced by a later verdict on the same decision."
        elif not _receipt_matches(receipt, record):
            verdict = "The receipt is missing or does not match this consult."
        else:
            verdict = clean_text(receipt.get("verdict"))
            if known in repeated:
                verdict = "(several verdicts on this decision; may be an earlier one's) " + verdict
        named = DECISION_RE.fullmatch(known)
        out.append({
            "at": _consult_time(record.get("at")),
            "task": clean_text(named.group(2), 64) if named and named.group(1) == run_id else "",
            "decision": clean_text(decision), "seat": clean_text(record.get("seat"), 40),
            "builder": clean_text(record.get("builder"), 40), "advisor": clean_text(record.get("advisor"), 40),
            "status": clean_text(record.get("status"), 40), "verdict": verdict,
        })
    return out


def build_report_data(manifest, run, records=None, cfg=None):
    """The report as plain data. Every manifest task lands in exactly one of
    `completed`, `pending_approvals` and `attention`.

    `manifest` is a normalized manifest, `run` the run record, and `records` what
    `collect_records` read from the worktree's state.
    """
    entries = _check_run(run, manifest)
    cfg = config.defaults() if cfg is None else cfg
    try:
        retry_limit = manifest_mod.max_retries_limit(cfg)
    except manifest_mod.ManifestError as exc:
        raise ReportError(str(exc)) from exc
    warnings = []
    if records is None:
        records = {"consults": [], "receipts": {}, "requests": {}}
        warnings.append("The worktree's state was not read: consults and approval requests are not verified, "
                        "and no task is reported as verified.")
    warnings += records.get("warnings", [])
    if len(records["consults"]) > MAX_LISTED_DECISIONS:
        warnings.append(f"Only the last {MAX_LISTED_DECISIONS} of {len(records['consults'])} consults on the ledger "
                        "are listed.")
    tasks, run_id, worktree = manifest["tasks"], run["run_id"], run.get("worktree")
    if _quoted_path(worktree) is None:
        warnings.append("The worktree path is missing or cannot be quoted safely, so no approve command is shown.")

    statuses, problems = {}, {}
    for task in tasks:
        entry = entries.get(task["id"], {})
        status = entry.get("status", "ready")
        if status not in manifest_mod.STATUSES:
            problems[task["id"]] = [f"unknown status {clean_text(status, 40)}"]
            status = "needs_review"
        elif status == "done":
            missing = _missing_evidence(task, entry, run, records, retry_limit)
            if missing:
                problems[task["id"]] = ["recorded as done, but " + "; ".join(missing)]
                status = "needs_review"
        statuses[task["id"]] = status

    completed, pending, attention = [], [], []
    for task in tasks:
        task_id, status = task["id"], statuses[task["id"]]
        entry = entries.get(task_id, {})
        base = {"id": task_id, "title": clean_text(task["title"])}
        requests = [_describe_request(request_id, records["requests"].get(request_id), worktree)
                    for request_id in _request_ids(entry)]
        if status == "done":
            review = entry.get("review") if isinstance(entry.get("review"), dict) else {}
            completed.append(dict(base, commit_sha=entry.get("commit_sha"), verify_passed=len(task["verify"]),
                                  review_advisor=clean_text(review.get("advisor"), 40),
                                  review_verdict=clean_text(review.get("verdict"))))
        elif status == "blocked_lane3":
            resumable = bool(requests) and all(request["resumable"] for request in requests)
            unblocked, still_blocked = _unblocked_by(tasks, task_id, statuses)
            if not resumable:  # then no single approval gets the task going, so none is asked for
                requests = [dict(request, approve_command=None) for request in requests]
                unblocked, still_blocked = [], unblocked + still_blocked
                still_blocked = [task["id"] for task in tasks if task["id"] in still_blocked]
            pending.append(dict(base, resumable=resumable, requests=requests,
                                unblocks=unblocked, still_blocked=still_blocked,
                                reason=clean_text(entry.get("reason"))))
        else:
            # Such a task does not wait for an approval, so none is asked for.
            requests = [dict(request, approve_command=None) for request in requests]
            reasons = problems.get(task_id, []) + [clean_text(entry.get("reason"))]
            attention.append(dict(
                base, status=status, reason="; ".join(reason for reason in reasons if reason),
                waiting_on=[name for name in task["depends_on"] if statuses[name] != "done"],
                requests=requests, parked_ref=clean_text(entry.get("parked_ref"), MAX_PATH_CHARS),
                patch=clean_text(entry.get("patch"), MAX_PATH_CHARS)))

    return {
        "v": 1,
        "run": {"id": run_id, "name": clean_text(manifest["name"]),
                "manifest_sha256": manifest_mod.snapshot_digest(manifest),
                "branch": clean_text(run.get("run_branch"), 255), "base_sha": clean_text(run.get("base_sha"), 64),
                "builder": clean_text(run.get("builder"), 40), "worktree": clean_text(worktree, MAX_PATH_CHARS)},
        "counts": {"tasks": len(tasks), "completed": len(completed), "pending_approvals": len(pending),
                   "attention": len(attention)},
        "warnings": warnings,
        "completed": completed,
        "advisor_decisions": _advisor_decisions(records, run_id),
        "approval_ttl_seconds": cfg["approval"]["ttl_seconds"],
        "resume_command": f"agentsitter supervise --resume {run_id}",
        "pending_approvals": pending,
        "attention": attention,
    }


# ---- rendering -------------------------------------------------------------------

def _table(headings, rows):
    lines = ["| " + " | ".join(headings) + " |", "|" + " --- |" * len(headings)]
    return lines + ["| " + " | ".join(cell or "-" for cell in row) + " |" for row in rows]


def _names(ids):
    return ", ".join(sanitize_display(name) for name in ids)


def _completed_lines(data):
    return _table(("Task", "Title", "Commit", "Verify", "Review"), [
        (sanitize_display(item["id"]), sanitize_display(item["title"]),
         (item["commit_sha"] or "no changes")[:12],
         f"{item['verify_passed']} passed",
         sanitize_display(": ".join(filter(None, (item["review_advisor"], item["review_verdict"])))))
        for item in data["completed"]]) if data["completed"] else []


def _decision_lines(data):
    keys = ("at", "task", "decision", "seat", "advisor", "status", "verdict")
    return _table([key.capitalize() for key in keys], [
        [sanitize_display(item[key]) for key in keys] for item in data["advisor_decisions"]
    ]) if data["advisor_decisions"] else []


def _pending_lines(data):
    if not data["pending_approvals"]:
        return []
    ttl = data["approval_ttl_seconds"]
    lines = [f"A signed approval is valid for {ttl} seconds and for one use. Approve in your own terminal, "
             "then resume the run before it expires.", "", NOT_RESUMABLE_NOTE, ""]
    for item in data["pending_approvals"]:
        lines.append(f"- **{sanitize_display(item['id'])}**: {sanitize_display(item['title'])}")
        if item["reason"]:
            lines.append(f"  - Reason: {sanitize_display(item['reason'])}")
        if not item["requests"]:
            lines.append("  - No approval request is recorded for this task; it cannot be resumed by an approval.")
        for request in item["requests"]:
            lines.append(f"  - Request {sanitize_display(request['id'], 64)} "
                         f"({sanitize_display(request['kind'], 40)}): {sanitize_display(request['summary'])}")
            if request["approve_command"]:
                lines.append(f"    - Approve: `{request['approve_command']}`")
            elif not request["resumable"]:
                lines.append("    - Not resumable by an approval.")
            elif not item["resumable"]:
                lines.append("    - Approving this is not enough: another request of this task is not resumable.")
        lines.append(f"  - Unblocks: {_names(item['unblocks']) or 'no other task'}")
        if item["still_blocked"]:
            lines.append(f"  - Still held back afterwards: {_names(item['still_blocked'])}")
    if any(item["resumable"] for item in data["pending_approvals"]):
        lines += ["", f"Resume the run: `{data['resume_command']}`"]
    return lines


def _attention_lines(data):
    rows = []
    for item in data["attention"]:
        details = [sanitize_display(item["reason"], 400)] if item["reason"] else []
        if item["waiting_on"]:
            details.append("waiting on " + _names(item["waiting_on"]))
        details += [f"request {sanitize_display(request['id'], 64)} ({sanitize_display(request['kind'], 40)}) "
                    + ("is on file" if request["resumable"] else "is not resumable by an approval")
                    for request in item["requests"]]
        details += [f"{label} {sanitize_display(item[key], MAX_PATH_CHARS)}"
                    for label, key in (("work parked at", "parked_ref"), ("patch", "patch")) if item[key]]
        rows.append((sanitize_display(item["id"]), sanitize_display(item["title"]), item["status"], "; ".join(details)))
    return _table(("Task", "Title", "Status", "Details"), rows) if rows else []


def render_markdown(data):
    """The report as markdown. All four sections are always present, in order."""
    run, counts = data["run"], data["counts"]
    lines = [f"# Morning handoff: {sanitize_display(run['name'])}", ""]
    for label, key in (("Run", "id"), ("Branch", "branch"), ("Base", "base_sha"), ("Builder", "builder"),
                       ("Worktree", "worktree"), ("Manifest", "manifest_sha256")):
        if run[key]:
            lines.append(f"- {label}: {sanitize_display(run[key], MAX_PATH_CHARS)}")
    lines.append(f"- Tasks: {counts['tasks']} total, {counts['completed']} completed, "
                 f"{counts['pending_approvals']} waiting for approval, {counts['attention']} not completed")
    lines += [f"- Warning: {sanitize_display(warning, 400)}" for warning in data["warnings"]]
    bodies = (_completed_lines, _decision_lines, _pending_lines, _attention_lines)
    for number, (title, body) in enumerate(zip(SECTIONS, bodies), 1):
        lines += ["", f"## {number}. {title}", "", *(body(data) or ["_None._"])]
    return "\n".join(lines) + "\n"


def render_json(data):
    """The report as JSON, with one byte form for the same data."""
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


RENDERERS = {"markdown": render_markdown, "json": render_json}


def write_report(data, path, fmt="markdown"):
    """Write the report to `path` in one step, so a reader never sees half of it. Returns the path."""
    if fmt not in RENDERERS:
        raise ReportError(f"unknown report format {clean_text(fmt, 40)}; expected one of "
                          f" {', '.join(sorted(RENDERERS))}")
    text, path = RENDERERS[fmt](data), Path(path)
    try:
        if os.path.lexists(str(path)) and not stat.S_ISREG(os.lstat(str(path)).st_mode):
            raise ReportError(f"cannot write the report: {clean_text(str(path), MAX_PATH_CHARS)} exists "
                              "and is not a regular file")
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=".report-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
            _replace(temporary, str(path))
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
    except (OSError, ValueError, RecursionError) as exc:  # mkdir recurses once for each missing parent
        raise ReportError(f"cannot write the report to {clean_text(str(path), MAX_PATH_CHARS)}: "
                          f"{describe_error(exc)}") from None  # the cause's own text repeats the path
    return path


def _replace(source, target, attempts=5):
    """os.replace, retried briefly: on Windows a scanner or viewer can hold the target open."""
    for attempt in range(attempts):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.05 * (attempt + 1))
