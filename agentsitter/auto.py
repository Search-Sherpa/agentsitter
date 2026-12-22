"""Autonomous continuation loop: bounded Stop-hook nudges, plan tracking, and circuit breakers.

Autonomy is strictly opt-in from the approver's terminal (`agentsitter auto on`) and
never weakens Lane 2 or Lane 3 enforcement. All Stop-hook and auto-state errors
degrade safely to exit 0 so a session is never trapped in an infinite loop.
"""

import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import tempfile
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from . import codes, enforce, gate, lanes

MAX_PLAN_BYTES = 1024 * 1024
LOCK_TIMEOUT_SECONDS = 2.0
HEX_16_RE = re.compile(r"^[0-9a-f]{16}$")
GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
ACTIVATION_RE = re.compile(r"^[0-9a-f]+$")
BLOCKED_LANE3_RE = re.compile(r"\bBLOCKED_LANE_3\(([0-9a-f]{16})\)")
FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")
TASK_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\[([ xX])\]\s+(.+?)\s*$")

STATE_KEYS = frozenset({
    "v",
    "activation_id",
    "enabled",
    "enabled_at",
    "expires_at",
    "session_id",
    "start_head",
    "plan",
    "initial_task_hashes",
    "max_nudges",
    "max_stalled_nudges",
    "max_question_blocks",
    "block_ask_user",
    "nudges",
    "stalled_nudges",
    "question_blocks",
    "budget_blocked",
    "final_checkpoint_blocked",
    "opened_requests",
    "last_fingerprint",
    "ended_at",
    "ended_reason",
})
OPTIONAL_STATE_KEYS = frozenset({"final_checkpoint_blocked"})
REQUIRED_STATE_KEYS = STATE_KEYS - OPTIONAL_STATE_KEYS


class AutoError(Exception):
    """Base error for autonomous continuation setup and state."""


class PlanError(AutoError):
    """The bound plan file is missing, unreadable, unsafe, oversized, or has no tasks."""


class FingerprintError(AutoError):
    """The workspace fingerprint could not be computed within the hook deadline."""


class StateCorruptError(AutoError):
    """The persisted auto.json state failed schema validation."""


class LockTimeoutError(AutoError):
    """Timed out waiting for the cross-process auto state lock."""


def _is_strict_int(value):
    return not isinstance(value, bool) and isinstance(value, int)


def _state_path(st):
    return st.root / "auto.json"


def _lock_path(st):
    return st.root / "auto.lock"


def _remaining(deadline, default=15.0):
    if deadline is None:
        return default
    rem = deadline - time.monotonic()
    if rem <= 0:
        raise FingerprintError("hook deadline exceeded")
    return rem


def sanitize_summary(text, limit=160):
    """Redact URL credentials, replace control chars with spaces, and truncate."""
    redacted = enforce.redact(str(text))
    cleaned = "".join(
        " " if (ord(ch) < 32 or ord(ch) == 127 or 0x80 <= ord(ch) <= 0x9F) else ch
        for ch in redacted
    )
    cleaned = re.sub(r" +", " ", cleaned).strip()
    if len(cleaned) > limit:
        return cleaned[:limit - 3] + "..."
    return cleaned


def _best_effort_audit(st, record):
    try:
        st.append("audit", record)
    except OSError:
        pass


@contextmanager
def _state_lock(st, deadline=None):
    st.root.mkdir(parents=True, exist_ok=True)
    lock_file = _lock_path(st)
    max_wait = LOCK_TIMEOUT_SECONDS
    if deadline is not None:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise LockTimeoutError("hook deadline exceeded before lock")
        max_wait = min(max_wait, rem)
    lock_deadline = time.monotonic() + max_wait
    fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        while True:
            try:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() >= lock_deadline:
                    raise LockTimeoutError("timed out waiting for auto state lock")
                time.sleep(0.02)
        yield
    finally:
        if locked:
            try:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _validate_doc(doc):
    if not isinstance(doc, dict):
        raise StateCorruptError("auto state has missing or unexpected keys")
    keys = set(doc)
    if not REQUIRED_STATE_KEYS.issubset(keys) or not keys.issubset(STATE_KEYS):
        raise StateCorruptError("auto state has missing or unexpected keys")
    if not _is_strict_int(doc["v"]) or doc["v"] != 1:
        raise StateCorruptError("auto state version must be 1")
    if not isinstance(doc["activation_id"], str) or not ACTIVATION_RE.fullmatch(doc["activation_id"]):
        raise StateCorruptError("auto state activation_id is invalid")
    if not isinstance(doc["enabled"], bool):
        raise StateCorruptError("auto state enabled must be a boolean")
    if not _is_strict_int(doc["enabled_at"]) or doc["enabled_at"] <= 0:
        raise StateCorruptError("auto state enabled_at must be a positive integer")
    if not _is_strict_int(doc["expires_at"]) or doc["expires_at"] < doc["enabled_at"]:
        raise StateCorruptError("auto state expires_at is invalid")
    if doc["expires_at"] - doc["enabled_at"] > 604800:
        raise StateCorruptError("auto state TTL exceeds 7 days")
    if not isinstance(doc["session_id"], str):
        raise StateCorruptError("auto state session_id must be a string")
    if not isinstance(doc["start_head"], str) or (
            doc["start_head"] != "" and not GIT_SHA_RE.fullmatch(doc["start_head"])):
        raise StateCorruptError("auto state start_head is invalid")
    if doc["plan"] is not None and (not isinstance(doc["plan"], str) or not doc["plan"].strip()):
        raise StateCorruptError("auto state plan must be null or a non-empty string")
    hashes = doc["initial_task_hashes"]
    if not isinstance(hashes, list) or not all(isinstance(item, str) for item in hashes):
        raise StateCorruptError("auto state initial_task_hashes must be a list of strings")
    for key in ("max_nudges", "max_stalled_nudges", "max_question_blocks"):
        if not _is_strict_int(doc[key]) or doc[key] < 1:
            raise StateCorruptError(f"auto state {key} must be a positive integer")
    if not isinstance(doc["block_ask_user"], bool) or not isinstance(doc["budget_blocked"], bool):
        raise StateCorruptError("auto state block_ask_user/budget_blocked must be booleans")
    if "final_checkpoint_blocked" in doc and not isinstance(doc["final_checkpoint_blocked"], bool):
        raise StateCorruptError("auto state final_checkpoint_blocked must be a boolean")
    for key in ("nudges", "stalled_nudges", "question_blocks"):
        if not _is_strict_int(doc[key]) or doc[key] < 0:
            raise StateCorruptError(f"auto state {key} must be a non-negative integer")
    opened = doc["opened_requests"]
    if not isinstance(opened, list) or not all(isinstance(r, str) and HEX_16_RE.fullmatch(r) for r in opened):
        raise StateCorruptError("auto state opened_requests is invalid")
    if not isinstance(doc["last_fingerprint"], str):
        raise StateCorruptError("auto state last_fingerprint must be a string")
    if doc["ended_at"] is not None and (not _is_strict_int(doc["ended_at"]) or doc["ended_at"] < 0):
        raise StateCorruptError("auto state ended_at is invalid")
    if not isinstance(doc["ended_reason"], str):
        raise StateCorruptError("auto state ended_reason must be a string")
    return doc


def _load_unlocked(st):
    path = _state_path(st)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StateCorruptError(f"cannot read auto state: {exc}") from exc
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise StateCorruptError(f"auto state is not valid JSON: {exc}") from exc
    return _validate_doc(doc)


def _save_unlocked(st, doc):
    _validate_doc(doc)
    st.root.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(doc, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=str(st.root), prefix="auto.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp_path), str(_state_path(st)))
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _disabled_stub(reason, now=None):
    now = int(time.time()) if now is None else int(now)
    return {
        "v": 1,
        "activation_id": "0" * 24,
        "enabled": False,
        "enabled_at": now,
        "expires_at": now,
        "session_id": "",
        "start_head": "",
        "plan": None,
        "initial_task_hashes": [],
        "max_nudges": 1,
        "max_stalled_nudges": 1,
        "max_question_blocks": 1,
        "block_ask_user": True,
        "nudges": 0,
        "stalled_nudges": 0,
        "question_blocks": 0,
        "budget_blocked": False,
        "final_checkpoint_blocked": False,
        "opened_requests": [],
        "last_fingerprint": "",
        "ended_at": now,
        "ended_reason": reason,
    }


def _mutate_active(st, expected_id, mutator, *, deadline=None, session_id=None,
                   require_unexpired=False, require_nudge_budget=False,
                   require_question_budget=False, require_not_budget_blocked=False):
    """Re-read under lock, re-verify active invariants, apply mutator, and save.

    Returns (True, doc) if saved, else (False, None). Never raises on lock/IO/corrupt errors.
    """
    try:
        with _state_lock(st, deadline=deadline):
            doc = _load_unlocked(st)
            if doc is None or not doc["enabled"] or doc["activation_id"] != expected_id:
                return False, None
            if session_id is not None and doc["session_id"] != "" and doc["session_id"] != session_id:
                return False, None
            now = int(time.time())
            if require_unexpired and now >= doc["expires_at"]:
                doc["enabled"] = False
                doc["ended_at"] = now
                doc["ended_reason"] = "expired"
                try:
                    _save_unlocked(st, doc)
                except OSError:
                    pass
                _best_effort_audit(st, {"event": "auto-off", "activation_id": expected_id, "reason": "expired"})
                return False, None
            if require_nudge_budget and doc["nudges"] >= doc["max_nudges"]:
                doc["enabled"] = False
                doc["ended_at"] = now
                doc["ended_reason"] = "max-nudges-reached"
                try:
                    _save_unlocked(st, doc)
                except OSError:
                    pass
                _best_effort_audit(st, {
                    "event": "auto-off",
                    "activation_id": expected_id,
                    "reason": "max-nudges-reached",
                })
                return False, None
            if require_question_budget and doc["question_blocks"] >= doc["max_question_blocks"]:
                doc["enabled"] = False
                doc["ended_at"] = now
                doc["ended_reason"] = "max-question-blocks-reached"
                try:
                    _save_unlocked(st, doc)
                except OSError:
                    pass
                _best_effort_audit(st, {
                    "event": "auto-off",
                    "activation_id": expected_id,
                    "reason": "max-question-blocks-reached",
                })
                return False, None
            if require_not_budget_blocked and doc["budget_blocked"]:
                return False, None
            if mutator(doc) is False:
                return False, None
            _save_unlocked(st, doc)
            return True, doc
    except (AutoError, OSError, RecursionError, ValueError, TypeError) as exc:
        _best_effort_audit(st, {"event": "auto-state-error", "detail": sanitize_summary(str(exc))})
        return False, None


def _best_effort_mutate(st, expected_id, mutator, deadline=None):
    return _mutate_active(st, expected_id, mutator, deadline=deadline)


def _is_reparse_or_link(info):
    if stat.S_ISLNK(info.st_mode):
        return True
    flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    if flag and ((getattr(info, "st_file_attributes", 0) or 0) & flag):
        return True
    return False


def _resolve_plan_candidate(plan_ref, project_root, cwd=None):
    raw = str(plan_ref)
    if os.path.isabs(raw):
        return Path(os.path.abspath(raw))
    base = Path(cwd) if cwd is not None else Path(project_root)
    return Path(os.path.abspath(str(base / raw)))


def _check_in_repo_no_links(abs_candidate, project_root):
    abs_root = Path(os.path.abspath(str(project_root)))
    norm_cand = os.path.normcase(str(abs_candidate))
    norm_root = os.path.normcase(str(abs_root))
    prefix = norm_root.rstrip("\\/") + os.sep
    if norm_cand == norm_root or not norm_cand.startswith(prefix):
        raise PlanError("plan file must be inside the repository root")
    rel_parts = Path(os.path.relpath(str(abs_candidate), str(abs_root))).parts
    cur = abs_root
    for part in rel_parts:
        cur = cur / part
        try:
            info = os.lstat(cur)
        except OSError as exc:
            raise PlanError(f"cannot access plan path {cur}: {exc}") from exc
        if _is_reparse_or_link(info):
            raise PlanError("plan file cannot use symbolic links or reparse points")
    if not lanes._is_under(os.path.realpath(str(abs_candidate)), os.path.realpath(str(abs_root)), strict=True):
        raise PlanError("plan file resolves outside the repository root")


def _read_plan_bytes(plan_ref, project_root, must_be_in_repo, cwd=None):
    candidate = _resolve_plan_candidate(plan_ref, project_root, cwd=cwd)
    if must_be_in_repo:
        _check_in_repo_no_links(candidate, project_root)
        target = candidate
    else:
        target = Path(os.path.realpath(str(candidate)))
    try:
        pre_info = os.lstat(str(target))
    except OSError as exc:
        raise PlanError(f"cannot access plan file {plan_ref}: {exc}") from exc
    if not stat.S_ISREG(pre_info.st_mode):
        raise PlanError("plan file must be a regular file")
    if pre_info.st_size > MAX_PLAN_BYTES:
        raise PlanError(f"plan file exceeds {MAX_PLAN_BYTES} bytes")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    if os.name != "nt":
        flags |= getattr(os, "O_NONBLOCK", 0)
    if must_be_in_repo:
        flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(target), flags)
    except OSError as exc:
        raise PlanError(f"cannot open plan file {plan_ref}: {exc}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise PlanError("plan file must be a regular file")
        if (info.st_dev, info.st_ino) != (pre_info.st_dev, pre_info.st_ino):
            raise PlanError("plan file changed while opening")
        if info.st_size > MAX_PLAN_BYTES:
            raise PlanError(f"plan file exceeds {MAX_PLAN_BYTES} bytes")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(MAX_PLAN_BYTES + 1)
    except OSError as exc:
        raise PlanError(f"cannot read plan file {plan_ref}: {exc}") from exc
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > MAX_PLAN_BYTES:
        raise PlanError(f"plan file exceeds {MAX_PLAN_BYTES} bytes")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PlanError(f"plan file is not valid UTF-8: {exc}") from exc
    return candidate, raw, text


def _normalize_stored_plan_path(abs_candidate, project_root):
    real_cand = os.path.realpath(str(abs_candidate))
    real_root = os.path.realpath(str(project_root))
    if lanes._is_under(real_cand, real_root, strict=True):
        return os.path.relpath(real_cand, real_root).replace("\\", "/")
    return real_cand.replace("\\", "/")


def parse_plan(text):
    """Parse markdown checklist tasks outside fenced code blocks."""
    tasks = []
    fence = None
    for line in text.splitlines():
        if fence is None:
            opened = FENCE_RE.match(line)
            if opened:
                marker, info = opened.group(1), opened.group(2)
                if marker[0] == "~" or "`" not in info:
                    fence = (marker[0], len(marker))
                    continue
        else:
            closed = re.match(r"^\s{0,3}(`+|~+)\s*$", line)
            if closed and closed.group(1)[0] == fence[0] and len(closed.group(1)) >= fence[1]:
                fence = None
            continue
        matched = TASK_RE.match(line)
        if matched:
            done = matched.group(1).lower() == "x"
            task_text = matched.group(2).strip()
            task_hash = hashlib.sha256(task_text.encode("utf-8")).hexdigest()[:16]
            tasks.append({"done": done, "text": task_text, "hash": task_hash})
    return tasks


def _classify_tasks(tasks, doc, st, cfg, env, deadline=None):
    """Split tasks into done, unblocked, and verified blocked_lane3."""
    done_tasks = []
    unblocked = []
    blocked_lane3 = []
    opened_set = set(doc["opened_requests"])
    seen_blocker_ids = set()

    for task in tasks:
        if task["done"]:
            done_tasks.append(task)
            continue
        match = BLOCKED_LANE3_RE.search(task["text"])
        if not match:
            unblocked.append(task)
            continue
        req_id = match.group(1)
        if req_id in seen_blocker_ids or req_id not in opened_set:
            unblocked.append(task)
            continue
        try:
            req = gate.load_request(st, req_id)
        except (gate.GateError, OSError, RecursionError, ValueError, TypeError):
            unblocked.append(task)
            continue
        requested_at = req.get("requested_at")
        if not _is_strict_int(requested_at) or requested_at < doc["enabled_at"]:
            unblocked.append(task)
            continue
        approval_path = st.approvals / f"{req_id}.approval.json"
        if approval_path.exists():
            try:
                approval_bytes = approval_path.read_bytes()
            except OSError:
                unblocked.append(task)
                continue
            if (st.spent / hashlib.sha256(approval_bytes).hexdigest()).exists():
                unblocked.append(task)
                continue
        remaining = deadline - time.monotonic() if deadline is not None else 30.0
        if remaining <= 0:
            unblocked.append(task)
            continue
        try:
            verdict = gate.verify(
                st, req["action"], cfg, env, consume=False,
                timeout=max(1, min(30, int(remaining))),
            )
        except (gate.GateError, OSError, RecursionError, ValueError, TypeError):
            unblocked.append(task)
            continue
        if verdict.ok or verdict.code == "spent" or verdict.code not in ("missing", "invalid"):
            unblocked.append(task)
            continue
        seen_blocker_ids.add(req_id)
        blocked_lane3.append({
            "request_id": req_id,
            "text": task["text"],
            "summary": sanitize_summary(enforce.summarize(req["action"])),
        })
    return done_tasks, unblocked, blocked_lane3


def _task_delta(initial_hashes, current_tasks):
    initial_counts = Counter(initial_hashes)
    current_counts = Counter(task["hash"] for task in current_tasks)
    missing = sum((initial_counts - current_counts).values())
    added = sum((current_counts - initial_counts).values())
    done_count = sum(1 for task in current_tasks if task["done"])
    return {
        "initial": len(initial_hashes),
        "current": len(current_tasks),
        "done": done_count,
        "missing": missing,
        "added": added,
    }


def _git_run(root, args, deadline=None):
    try:
        return subprocess.run(
            ["git", "--no-optional-locks", "-C", str(root), *args],
            capture_output=True,
            timeout=_remaining(deadline, default=15.0),
        )
    except subprocess.TimeoutExpired as exc:
        raise FingerprintError(f"git {args[0]} timed out") from exc
    except OSError as exc:
        raise FingerprintError(f"git {args[0]} failed: {exc}") from exc


def _current_head(root, deadline=None):
    top = _git_run(root, ["rev-parse", "--show-toplevel"], deadline=deadline)
    if top.returncode != 0 or not top.stdout.strip():
        return None, ""
    git_root = Path(top.stdout.decode("utf-8", "replace").strip())
    head = _git_run(git_root, ["rev-parse", "--verify", "-q", "HEAD"], deadline=deadline)
    if head.returncode == 0:
        return git_root, head.stdout.decode("utf-8", "replace").strip()
    return git_root, ""


def _initial_start_head(root, deadline=None):
    git_root, head = _current_head(root, deadline=deadline)
    if git_root is None:
        return ""
    if head:
        return head
    try:
        done = subprocess.run(
            ["git", "-C", str(git_root), "hash-object", "-t", "tree", "--stdin"],
            input=b"",
            capture_output=True,
            timeout=_remaining(deadline, default=15.0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise FingerprintError(f"git hash-object failed: {exc}") from exc
    return done.stdout.decode("ascii", "replace").strip()


def _parse_status_z(git_root, raw_bytes):
    text = raw_bytes.decode("utf-8", "replace")
    tokens = text.split("\0")
    entries = []
    index = 0
    while index < len(tokens):
        rec = tokens[index]
        index += 1
        if not rec:
            continue
        if rec.startswith("1 "):
            parts = rec.split(" ", 8)
            relpath = parts[8] if len(parts) == 9 else ""
        elif rec.startswith("2 "):
            parts = rec.split(" ", 9)
            relpath = parts[9] if len(parts) == 10 else ""
            index += 1
        elif rec.startswith("u "):
            parts = rec.split(" ", 10)
            relpath = parts[10] if len(parts) == 11 else ""
        elif rec.startswith("? ") or rec.startswith("! "):
            relpath = rec[2:]
        else:
            relpath = rec
        size, mtime_ns = -1, -1
        if relpath:
            try:
                info = os.lstat(git_root / relpath)
                size, mtime_ns = info.st_size, info.st_mtime_ns
            except OSError:
                pass
        entries.append([rec, relpath, size, mtime_ns])
    return entries


def compute_fingerprint(root, st, plan_bytes, blocked_ids, deadline=None, plan_error=None):
    """Compute workspace + governance fingerprint under the shared deadline."""
    git_root, head = _current_head(root, deadline=deadline)
    if git_root is not None:
        status_done = _git_run(
            git_root,
            ["status", "--porcelain=v2", "-z", "--untracked-files=all"],
            deadline=deadline,
        )
        if status_done.returncode != 0:
            raise FingerprintError("git status failed")
        status_entries = _parse_status_z(git_root, status_done.stdout)
        head_tag = head or "unborn"
    else:
        status_entries = []
        head_tag = ""

    if plan_bytes is not None:
        plan_tag = hashlib.sha256(plan_bytes).hexdigest()
    elif plan_error is not None:
        plan_tag = "error:" + sanitize_summary(str(plan_error))
    else:
        plan_tag = "none"

    consults_path = st.root / "consults.jsonl"
    try:
        if consults_path.is_file():
            consult_lines = sum(
                1 for line in consults_path.read_text(encoding="utf-8", errors="replace").splitlines()
                if line.strip()
            )
        else:
            consult_lines = 0
    except OSError:
        consult_lines = -1

    payload = {
        "head": head_tag,
        "status": status_entries,
        "plan_sha": plan_tag,
        "consult_lines": consult_lines,
        "blocked_ids": sorted(blocked_ids),
    }
    return hashlib.sha256(gate.canonical(payload)).hexdigest()


def enable(st, cfg, project_root, cwd, plan=None, ttl=None, max_nudges=None,
           max_stalled=None, max_question_blocks=None, allow_ask_user=False):
    """Enable autonomous continuation under lock and return the new state doc."""
    auto_cfg = cfg["auto"]
    if plan is None and ttl is None:
        raise AutoError("--ttl is required when --plan is omitted (ad-hoc mode)")
    effective_ttl = auto_cfg["default_ttl_seconds"] if ttl is None else ttl
    if not _is_strict_int(effective_ttl) or effective_ttl < 1 or effective_ttl > auto_cfg["max_ttl_seconds"]:
        raise AutoError(f"--ttl must be between 1 and {auto_cfg['max_ttl_seconds']} seconds")

    effective_nudges = auto_cfg["max_nudges"] if max_nudges is None else max_nudges
    if not _is_strict_int(effective_nudges) or effective_nudges < 1 or effective_nudges > auto_cfg["max_nudges"]:
        raise AutoError(f"--max-nudges must be between 1 and {auto_cfg['max_nudges']}")

    effective_stalled = auto_cfg["max_stalled_nudges"] if max_stalled is None else max_stalled
    if (not _is_strict_int(effective_stalled) or effective_stalled < 1
            or effective_stalled > auto_cfg["max_stalled_nudges"]):
        raise AutoError(f"--max-stalled must be between 1 and {auto_cfg['max_stalled_nudges']}")

    effective_qblocks = auto_cfg["max_question_blocks"] if max_question_blocks is None else max_question_blocks
    if (not _is_strict_int(effective_qblocks) or effective_qblocks < 1
            or effective_qblocks > auto_cfg["max_question_blocks"]):
        raise AutoError(f"--max-question-blocks must be between 1 and {auto_cfg['max_question_blocks']}")

    block_ask_user = False if allow_ask_user else auto_cfg["block_ask_user"]

    stored_plan = None
    plan_bytes = None
    initial_hashes = []
    if plan is not None:
        candidate, plan_bytes, text = _read_plan_bytes(
            plan, project_root, auto_cfg["plan_must_be_in_repo"], cwd=cwd
        )
        tasks = parse_plan(text)
        if not tasks:
            raise PlanError("plan file contains no markdown checklist tasks (`- [ ] ...`)")
        stored_plan = _normalize_stored_plan_path(candidate, project_root)
        initial_hashes = sorted(task["hash"] for task in tasks)

    deadline = time.monotonic() + auto_cfg["hook_timeout_seconds"]
    start_head = _initial_start_head(project_root, deadline=deadline)
    initial_fp = compute_fingerprint(project_root, st, plan_bytes, [], deadline=deadline)
    now = int(time.time())
    doc = {
        "v": 1,
        "activation_id": secrets.token_hex(12),
        "enabled": True,
        "enabled_at": now,
        "expires_at": now + effective_ttl,
        "session_id": "",
        "start_head": start_head,
        "plan": stored_plan,
        "initial_task_hashes": initial_hashes,
        "max_nudges": effective_nudges,
        "max_stalled_nudges": effective_stalled,
        "max_question_blocks": effective_qblocks,
        "block_ask_user": block_ask_user,
        "nudges": 0,
        "stalled_nudges": 0,
        "question_blocks": 0,
        "budget_blocked": False,
        "final_checkpoint_blocked": False,
        "opened_requests": [],
        "last_fingerprint": initial_fp,
        "ended_at": None,
        "ended_reason": "",
    }
    with _state_lock(st, deadline=deadline):
        _save_unlocked(st, doc)
    _best_effort_audit(st, {
        "event": "auto-on",
        "activation_id": doc["activation_id"],
        "plan": stored_plan,
        "expires_at": doc["expires_at"],
        "start_head": start_head,
    })
    return doc


def disable(st, reason="manual"):
    """Disable autonomous continuation under lock. Returns previous-or-updated state summary."""
    now = int(time.time())
    with _state_lock(st):
        try:
            doc = _load_unlocked(st)
        except (StateCorruptError, RecursionError, OSError, ValueError, TypeError):
            stub = _disabled_stub(reason, now=now)
            _save_unlocked(st, stub)
            _best_effort_audit(st, {"event": "auto-off", "reason": reason, "corrupt_replaced": True})
            return stub, True
        if doc is None:
            return None, False
        if not doc["enabled"]:
            return doc, False
        doc["enabled"] = False
        doc["ended_at"] = now
        doc["ended_reason"] = reason
        _save_unlocked(st, doc)
        _best_effort_audit(st, {"event": "auto-off", "activation_id": doc["activation_id"], "reason": reason})
        return doc, True


def status(st, cfg=None, env=None):
    """Read-only status dictionary for `agentsitter auto status`."""
    state_path = _state_path(st)
    if not state_path.exists() and not state_path.is_symlink():
        return {"enabled": False, "status": "off"}
    try:
        with _state_lock(st):
            doc = _load_unlocked(st)
    except (StateCorruptError, RecursionError, ValueError, TypeError) as exc:
        return {"enabled": False, "status": "corrupt", "error": sanitize_summary(str(exc))}
    except (LockTimeoutError, OSError) as exc:
        return {"enabled": False, "status": "unavailable", "error": sanitize_summary(str(exc))}
    if doc is None:
        return {"enabled": False, "status": "off"}
    now = int(time.time())
    expired = bool(doc["enabled"] and now >= doc["expires_at"])
    active = bool(doc["enabled"] and not expired)
    return {
        "enabled": active,
        "raw_enabled": doc["enabled"],
        "expired": expired,
        "status": "expired" if expired else ("on" if active else "off"),
        "activation_id": doc["activation_id"],
        "session_id": doc["session_id"],
        "plan": doc["plan"],
        "start_head": doc["start_head"],
        "enabled_at": doc["enabled_at"],
        "expires_at": doc["expires_at"],
        "remaining_seconds": max(0, doc["expires_at"] - now) if active else 0,
        "nudges": doc["nudges"],
        "max_nudges": doc["max_nudges"],
        "stalled_nudges": doc["stalled_nudges"],
        "max_stalled_nudges": doc["max_stalled_nudges"],
        "question_blocks": doc["question_blocks"],
        "max_question_blocks": doc["max_question_blocks"],
        "block_ask_user": doc["block_ask_user"],
        "budget_blocked": doc["budget_blocked"],
        "final_checkpoint_blocked": doc.get("final_checkpoint_blocked", False),
        "opened_requests": list(doc["opened_requests"]),
        "ended_at": doc["ended_at"],
        "ended_reason": doc["ended_reason"],
    }


def observe_session(payload, cfg, st):
    """Best-effort bind session_id on the first hook event when auto is active."""
    if not _state_path(st).exists():
        return
    sid = payload.get("session_id")
    if not isinstance(sid, str) or not sid:
        return
    try:
        with _state_lock(st):
            doc = _load_unlocked(st)
            if doc is None or not doc["enabled"] or int(time.time()) >= doc["expires_at"]:
                return
            if doc["session_id"] == "":
                doc["session_id"] = sid
                _save_unlocked(st, doc)
    except (AutoError, OSError, RecursionError, ValueError, TypeError):
        pass


def record_opened_request(st, cfg, request_id, session_id=None):
    """Best-effort record a Lane 3 request opened during the active auto activation."""
    if not _state_path(st).exists() or not isinstance(request_id, str) or not HEX_16_RE.fullmatch(request_id):
        return
    try:
        with _state_lock(st):
            doc = _load_unlocked(st)
            if doc is None or not doc["enabled"] or int(time.time()) >= doc["expires_at"]:
                return
            if session_id is not None and doc["session_id"] != "":
                if not isinstance(session_id, str) or not session_id or doc["session_id"] != session_id:
                    return
            if request_id not in doc["opened_requests"]:
                doc["opened_requests"].append(request_id)
                _save_unlocked(st, doc)
    except (AutoError, OSError, RecursionError, ValueError, TypeError):
        pass


def _safe_input_digest(tool_input):
    try:
        return gate.detail_digest(tool_input)
    except (TypeError, ValueError):
        return gate.detail_digest({})


def on_question(payload, cfg, st):
    """Handle a PreToolUse call to a configured question tool. Returns (exit_code, message)."""
    if not _state_path(st).exists():
        return 0, ""
    tool = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    sid = payload.get("session_id")
    valid_sid = isinstance(sid, str) and bool(sid)
    now = int(time.time())

    try:
        with _state_lock(st):
            try:
                doc = _load_unlocked(st)
            except (StateCorruptError, RecursionError, ValueError, TypeError) as exc:
                _best_effort_audit(st, {"event": "auto-corrupt", "where": "question", "detail": sanitize_summary(str(exc))})
                return 0, ""
            if doc is None or not doc["enabled"]:
                return 0, ""
            if doc["session_id"] != "" and (not valid_sid or doc["session_id"] != sid):
                return 0, ""
            if now >= doc["expires_at"]:
                doc["enabled"] = False
                doc["ended_at"] = now
                doc["ended_reason"] = "expired"
                try:
                    _save_unlocked(st, doc)
                except OSError:
                    pass
                _best_effort_audit(st, {"event": "auto-off", "activation_id": doc["activation_id"], "reason": "expired"})
                return 0, ""
            if doc["session_id"] == "" and valid_sid:
                doc["session_id"] = sid
            if not doc["block_ask_user"]:
                if doc["session_id"] == sid and valid_sid:
                    try:
                        _save_unlocked(st, doc)
                    except OSError:
                        pass
                return 0, ""
            if doc["question_blocks"] >= doc["max_question_blocks"]:
                doc["enabled"] = False
                doc["ended_at"] = now
                doc["ended_reason"] = "max-question-blocks-reached"
                try:
                    _save_unlocked(st, doc)
                except OSError:
                    pass
                _best_effort_audit(st, {
                    "event": "auto-off",
                    "activation_id": doc["activation_id"],
                    "reason": "max-question-blocks-reached",
                    "tool": str(tool),
                })
                return 0, ""
            doc["question_blocks"] += 1
            count = doc["question_blocks"]
            max_q = doc["max_question_blocks"]
            plan_name = doc["plan"]
            remaining_ttl = max(0, doc["expires_at"] - now)
            try:
                _save_unlocked(st, doc)
            except OSError as exc:
                _best_effort_audit(st, {"event": "auto-state-error", "where": "question", "detail": sanitize_summary(str(exc))})
                return 0, ""
    except (AutoError, LockTimeoutError, OSError, RecursionError, ValueError, TypeError) as exc:
        _best_effort_audit(st, {"event": "auto-lock-error", "where": "question", "detail": sanitize_summary(str(exc))})
        return 0, ""

    _best_effort_audit(st, {
        "event": "ask-user-blocked",
        "tool": str(tool),
        "input_sha256": _safe_input_digest(tool_input),
        "question_blocks": count,
    })
    ttl_note = (f" Ad-hoc mode is active (no plan; {remaining_ttl}s TTL remaining)."
                if plan_name is None else "")
    message = (
        f"Autonomous continuation is active; {tool} is blocked ({count}/{max_q}). "
        f"Make a reasonable decision yourself and keep working.{ttl_note} "
        "If you hit a genuine Lane 3 human-approval gate, mark that task `BLOCKED_LANE_3(<request_id>)` "
        "in the plan or move to remaining unblocked work."
    )
    return 2, message


def _format_plan_nudge(unblocked, delta, doc, new_nudges):
    remaining_nudges = max(0, doc["max_nudges"] - new_nudges)
    preview = "; ".join(sanitize_summary(t["text"], limit=80) for t in unblocked[:3])
    parts = [
        f"Autonomous continuation: {len(unblocked)} unblocked plan task(s) remain "
        f"({delta['done']}/{delta['current']} checked; nudge {new_nudges}/{doc['max_nudges']}, "
        f"{remaining_nudges} remaining).",
    ]
    if preview:
        parts.append(f"Next: {preview}.")
    if delta["missing"] > 0:
        parts.append(
            f"Warning: {delta['missing']} task(s) from the initial plan are missing or altered."
        )
    parts.append("Continue working on the remaining tasks before stopping.")
    return " ".join(parts)


def _release_or_final_checkpoint(cwd, root, cfg, env, st, snapshot, deadline, expected_sid,
                                 ended_reason, *, stalled_count=None):
    """Before releasing on a breaker, run one bounded cumulative start_head checkpoint."""
    expected_id = snapshot["activation_id"]
    if not snapshot.get("final_checkpoint_blocked", False) and snapshot["start_head"]:
        try:
            _, head_now = _current_head(root, deadline=deadline)
        except FingerprintError:
            head_now = ""
        if head_now and head_now != snapshot["start_head"]:
            try:
                outcome = enforce.checkpoint(
                    cwd, cfg, env, st, base=snapshot["start_head"], deadline=deadline
                )
            except enforce.CheckpointError:
                outcome = None
            if outcome is not None and (
                outcome.code == codes.CONSULT_REQUIRED
                or (outcome.code == codes.BUDGET_EXHAUSTED and not snapshot["budget_blocked"])
            ):
                def _mark_final_blocked(cur):
                    if cur.get("final_checkpoint_blocked", False):
                        return False
                    cur["final_checkpoint_blocked"] = True
                    if outcome.code == codes.BUDGET_EXHAUSTED:
                        cur["budget_blocked"] = True
                    if stalled_count is not None:
                        cur["stalled_nudges"] = stalled_count

                saved, _ = _mutate_active(
                    st, expected_id, _mark_final_blocked,
                    deadline=deadline, session_id=expected_sid,
                    require_unexpired=True,
                    require_not_budget_blocked=(outcome.code == codes.BUDGET_EXHAUSTED),
                )
                if saved:
                    _best_effort_audit(st, {
                        "event": "auto-nudge",
                        "activation_id": expected_id,
                        "reason": "final-checkpoint-" + outcome.status,
                    })
                    return 2, outcome.message

    def _disable_breaker(cur):
        cur["enabled"] = False
        cur["ended_at"] = int(time.time())
        cur["ended_reason"] = ended_reason
        if stalled_count is not None and not cur.get("final_checkpoint_blocked", False):
            cur["stalled_nudges"] = stalled_count

    saved, _ = _mutate_active(
        st, expected_id, _disable_breaker, deadline=deadline, session_id=expected_sid
    )
    if saved:
        audit_rec = {
            "event": "auto-off",
            "activation_id": expected_id,
            "reason": ended_reason,
        }
        if stalled_count is not None:
            audit_rec["stalled_nudges"] = stalled_count
        _best_effort_audit(st, audit_rec)
    return None


def on_stop(payload, cfg, env, st):
    """Run the Phase 2 Stop state machine when auto is active for this session.

    Returns None when auto is absent, disabled, expired, released, degraded, or
    belongs to a different session (caller falls back to legacy Stop behavior).
    Returns (code, message) when auto actively nudged (2) or verified Stop OK (0).
    Never raises.
    """
    state_path = _state_path(st)
    if not state_path.exists() and not state_path.is_symlink():
        return None

    deadline = time.monotonic() + cfg["auto"]["hook_timeout_seconds"]
    cwd = payload.get("cwd") or os.getcwd()
    rem = deadline - time.monotonic()
    root = lanes.project_root(cwd, timeout=min(10.0, rem)) if rem > 0 else Path(cwd)
    sid = payload.get("session_id")
    valid_sid = isinstance(sid, str) and bool(sid)
    expected_sid = sid if valid_sid else ""
    now = int(time.time())

    # Steps 2-6 under lock: validate, check session/expiry, bind session_id, check nudge cap.
    max_nudges_tripped = False
    try:
        with _state_lock(st, deadline=deadline):
            try:
                doc = _load_unlocked(st)
            except (StateCorruptError, RecursionError, ValueError, TypeError) as exc:
                _best_effort_audit(st, {"event": "auto-corrupt", "where": "stop", "detail": sanitize_summary(str(exc))})
                try:
                    _save_unlocked(st, _disabled_stub("corrupt-state", now=now))
                except OSError:
                    pass
                return None
            if doc is None or not doc["enabled"]:
                return None
            if doc["session_id"] != "" and (not valid_sid or doc["session_id"] != sid):
                return None
            if now >= doc["expires_at"]:
                doc["enabled"] = False
                doc["ended_at"] = now
                doc["ended_reason"] = "expired"
                try:
                    _save_unlocked(st, doc)
                except OSError:
                    pass
                _best_effort_audit(st, {"event": "auto-off", "activation_id": doc["activation_id"], "reason": "expired"})
                return None
            if doc["session_id"] == "" and valid_sid:
                doc["session_id"] = sid
                try:
                    _save_unlocked(st, doc)
                except OSError as exc:
                    _best_effort_audit(st, {"event": "auto-state-error", "where": "stop", "detail": sanitize_summary(str(exc))})
                    return None
            if doc["nudges"] >= doc["max_nudges"]:
                if doc.get("final_checkpoint_blocked", False) or not doc["start_head"]:
                    doc["enabled"] = False
                    doc["ended_at"] = now
                    doc["ended_reason"] = "max-nudges-reached"
                    try:
                        _save_unlocked(st, doc)
                    except OSError:
                        pass
                    _best_effort_audit(st, {
                        "event": "auto-off",
                        "activation_id": doc["activation_id"],
                        "reason": "max-nudges-reached",
                    })
                    return None
                max_nudges_tripped = True
            snapshot = dict(doc)
            snapshot["initial_task_hashes"] = list(doc["initial_task_hashes"])
            snapshot["opened_requests"] = list(doc["opened_requests"])
    except (AutoError, LockTimeoutError, OSError, RecursionError, ValueError, TypeError) as exc:
        _best_effort_audit(st, {"event": "auto-lock-error", "where": "stop", "detail": sanitize_summary(str(exc))})
        return None

    if max_nudges_tripped:
        return _release_or_final_checkpoint(
            cwd, root, cfg, env, st, snapshot, deadline, expected_sid, "max-nudges-reached"
        )

    expected_id = snapshot["activation_id"]

    # Step 6b: read and classify bound plan (if any).
    plan_bytes = None
    plan_error = None
    done_tasks, unblocked, blocked_lane3 = [], [], []
    delta = {"initial": 0, "current": 0, "done": 0, "missing": 0, "added": 0}
    if snapshot["plan"] is not None:
        try:
            _, plan_bytes, plan_text = _read_plan_bytes(
                snapshot["plan"], root, cfg["auto"]["plan_must_be_in_repo"], cwd=root
            )
            tasks = parse_plan(plan_text)
            if not tasks:
                raise PlanError("plan file contains no checklist items")
            done_tasks, unblocked, blocked_lane3 = _classify_tasks(
                tasks, snapshot, st, cfg, env, deadline=deadline
            )
            delta = _task_delta(snapshot["initial_task_hashes"], tasks)
        except PlanError as exc:
            plan_error = str(exc)

    # Step 7: compute workspace + plan fingerprint under deadline.
    blocked_ids = [item["request_id"] for item in blocked_lane3]
    try:
        fp = compute_fingerprint(root, st, plan_bytes, blocked_ids, deadline=deadline, plan_error=plan_error)
        fp_ok = True
    except FingerprintError:
        fp = snapshot["last_fingerprint"]
        fp_ok = False

    stalled_this_stop = not fp_ok or fp == snapshot["last_fingerprint"]
    stalled = (snapshot["stalled_nudges"] + 1) if stalled_this_stop else 0

    # Step 8: stall circuit breaker.
    if stalled >= snapshot["max_stalled_nudges"] or snapshot.get("final_checkpoint_blocked", False):
        return _release_or_final_checkpoint(
            cwd, root, cfg, env, st, snapshot, deadline, expected_sid,
            "no-progress-circuit-breaker",
            stalled_count=stalled if stalled >= snapshot["max_stalled_nudges"] else None,
        )

    def _expire_if_needed():
        if int(time.time()) >= snapshot["expires_at"]:
            def _mark_expired(cur):
                cur["enabled"] = False
                cur["ended_at"] = int(time.time())
                cur["ended_reason"] = "expired"
            saved, _ = _mutate_active(
                st, expected_id, _mark_expired, deadline=deadline, session_id=expected_sid
            )
            if saved:
                _best_effort_audit(st, {"event": "auto-off", "activation_id": expected_id, "reason": "expired"})
            return True
        return False

    # Step 9: plan check.
    if snapshot["plan"] is not None and (plan_error is not None or unblocked):
        if _expire_if_needed():
            return None

        def _record_plan_nudge(cur):
            cur["nudges"] += 1
            cur["stalled_nudges"] = stalled
            if fp_ok:
                cur["last_fingerprint"] = fp

        saved, updated = _mutate_active(
            st, expected_id, _record_plan_nudge,
            deadline=deadline, session_id=expected_sid,
            require_unexpired=True, require_nudge_budget=True,
        )
        if not saved:
            return None
        if plan_error is not None:
            _best_effort_audit(st, {
                "event": "auto-nudge",
                "activation_id": expected_id,
                "reason": "plan-error",
                "detail": sanitize_summary(plan_error),
                "nudges": updated["nudges"],
            })
            return 2, (
                f"Autonomous continuation: cannot read bound plan ({sanitize_summary(plan_error)}); "
                f"nudge {updated['nudges']}/{updated['max_nudges']}. Restore the plan file before stopping."
            )
        _best_effort_audit(st, {
            "event": "auto-nudge",
            "activation_id": expected_id,
            "reason": "tasks-remaining",
            "remaining": len(unblocked),
            "nudges": updated["nudges"],
            "delta": delta,
        })
        return 2, _format_plan_nudge(unblocked, delta, updated, updated["nudges"])

    # Step 10: checkpoint check (all unblocked tasks done or ad-hoc mode).
    try:
        outcome = enforce.checkpoint(cwd, cfg, env, st, deadline=deadline)
        if outcome.code == codes.OK and snapshot["start_head"]:
            _, head_now = _current_head(root, deadline=deadline)
            if head_now and head_now != snapshot["start_head"]:
                outcome = enforce.checkpoint(cwd, cfg, env, st, base=snapshot["start_head"], deadline=deadline)
    except (enforce.CheckpointError, FingerprintError) as exc:
        if not stalled_this_stop:
            stalled = snapshot["stalled_nudges"] + 1
        if stalled >= snapshot["max_stalled_nudges"]:
            def _trip_ckpt(cur):
                cur["enabled"] = False
                cur["ended_at"] = int(time.time())
                cur["ended_reason"] = "checkpoint-error-circuit-breaker"
                cur["stalled_nudges"] = stalled
            saved, _ = _mutate_active(
                st, expected_id, _trip_ckpt, deadline=deadline, session_id=expected_sid
            )
            if saved:
                _best_effort_audit(st, {
                    "event": "auto-off",
                    "activation_id": expected_id,
                    "reason": "checkpoint-error-circuit-breaker",
                    "detail": sanitize_summary(str(exc)),
                })
            return None
        if _expire_if_needed():
            return None

        def _record_ckpt_err(cur):
            cur["nudges"] += 1
            cur["stalled_nudges"] = stalled

        saved, updated = _mutate_active(
            st, expected_id, _record_ckpt_err,
            deadline=deadline, session_id=expected_sid,
            require_unexpired=True, require_nudge_budget=True,
        )
        if not saved:
            return None
        _best_effort_audit(st, {
            "event": "auto-nudge",
            "activation_id": expected_id,
            "reason": "checkpoint-error",
            "detail": sanitize_summary(str(exc)),
            "nudges": updated["nudges"],
        })
        return 2, f"{sanitize_summary(str(exc))}. Resolve and retry before stopping."

    if outcome.code == codes.CONSULT_REQUIRED:
        if _expire_if_needed():
            return None

        def _record_consult_nudge(cur):
            cur["nudges"] += 1
            cur["stalled_nudges"] = stalled
            if fp_ok:
                cur["last_fingerprint"] = fp

        saved, updated = _mutate_active(
            st, expected_id, _record_consult_nudge,
            deadline=deadline, session_id=expected_sid,
            require_unexpired=True, require_nudge_budget=True,
        )
        if not saved:
            return None
        _best_effort_audit(st, {
            "event": "auto-nudge",
            "activation_id": expected_id,
            "reason": "consult-required",
            "nudges": updated["nudges"],
        })
        return 2, outcome.message

    if outcome.code == codes.BUDGET_EXHAUSTED:
        if not snapshot["budget_blocked"]:
            if _expire_if_needed():
                return None

            def _record_budget_block(cur):
                cur["budget_blocked"] = True
                cur["nudges"] += 1
                cur["stalled_nudges"] = stalled
                if fp_ok:
                    cur["last_fingerprint"] = fp

            saved, updated = _mutate_active(
                st, expected_id, _record_budget_block,
                deadline=deadline, session_id=expected_sid,
                require_unexpired=True, require_nudge_budget=True,
                require_not_budget_blocked=True,
            )
            if not saved:
                return None
            _best_effort_audit(st, {
                "event": "auto-nudge",
                "activation_id": expected_id,
                "reason": "budget-blocked",
                "nudges": updated["nudges"],
            })
            return 2, outcome.message
        def _finish_budget(cur):
            cur["enabled"] = False
            cur["ended_at"] = int(time.time())
            cur["ended_reason"] = "budget-exhausted"

        saved, _ = _mutate_active(
            st, expected_id, _finish_budget, deadline=deadline, session_id=expected_sid
        )
        if not saved:
            return None
        _best_effort_audit(st, {
            "event": "auto-off",
            "activation_id": expected_id,
            "reason": "budget-exhausted",
        })
        return 0, ""

    # Checkpoint OK
    if snapshot["plan"] is not None:
        end_reason = "blocked-lane3" if blocked_lane3 else "completed"

        def _finish_plan(cur):
            cur["enabled"] = False
            cur["ended_at"] = int(time.time())
            cur["ended_reason"] = end_reason
            cur["stalled_nudges"] = 0
            cur["budget_blocked"] = False
            if fp_ok:
                cur["last_fingerprint"] = fp

        saved, _ = _mutate_active(
            st, expected_id, _finish_plan, deadline=deadline, session_id=expected_sid
        )
        if saved:
            _best_effort_audit(st, {
                "event": "auto-off",
                "activation_id": expected_id,
                "reason": end_reason,
                "blockers": [
                    {"id": item["request_id"], "summary": item["summary"]}
                    for item in blocked_lane3
                ],
                "delta": delta,
            })
        return 0, ""

    # Ad-hoc mode (plan is None): keep active until TTL, update fingerprint.
    def _refresh_adhoc(cur):
        cur["stalled_nudges"] = 0
        cur["budget_blocked"] = False
        if fp_ok:
            cur["last_fingerprint"] = fp

    _mutate_active(
        st, expected_id, _refresh_adhoc,
        deadline=deadline, session_id=expected_sid, require_unexpired=True,
    )
    return 0, ""
