"""Task manifest (`tasks.json`): schema, dependency graph and lane 1 verify gate.

The manifest states intent only: what each task is, what it depends on, and how
the host checks it. Anything that happens during a run (status, retries, commit
ids, approval requests) belongs in the run's own state and is refused here, so
an input file can never claim that work is already done.

Every failure is a ManifestError. Nothing in this module runs a task, writes a
file or executes a verify command.
"""

import hashlib
import json
import os
import re
import stat
import unicodedata

from . import config, gate, lanes
from .display import MAX_PATH_CHARS, as_text, clean_text, describe_error, has_credential, quote_value

VERSION = 1
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_NAME_CHARS = 80
MAX_REF_CHARS = 255
MAX_TASKS = 100
MAX_TITLE_CHARS = 160
MAX_PROMPT_CHARS = 32768
MAX_VERIFY_COMMANDS = 16
MAX_VERIFY_CHARS = 2048
VERIFY_TIMEOUT_RANGE = (5, 3600)
# Used until the config carries a `supervise` section of its own.
DEFAULT_MAX_RETRIES = 2
MAX_CONFIG_RETRIES = 999998  # an attempt's number, one more, has at most six digits

NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]*")
TASK_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")

REQUIRED_KEYS = frozenset({"v", "name", "tasks"})
TOP_KEYS = REQUIRED_KEYS | {"base_branch", "verify_timeout_seconds"}
REQUIRED_TASK_KEYS = frozenset({"id", "title", "prompt", "verify"})
TASK_KEYS = REQUIRED_TASK_KEYS | {"depends_on", "seat", "max_retries", "allow_empty_diff"}
RUNTIME_KEYS = frozenset({"status", "retry_count", "commit_sha", "request_ids"})

# What a run may record for a task. `ready` is also what no record means.
STATUSES = ("ready", "in_progress", "done", "blocked_lane3", "needs_review", "failed", "skipped")


class ManifestError(Exception):
    """The manifest is unusable. Callers refuse to start a run on this."""


def _shown(value):
    """A value quoted for an error message: one ASCII line, credentials hidden, bounded.

    A longer string is described, not cut: a cut could split a credential so that it
    is no longer recognized. The bound is that of the longest command we must name.
    """
    text = "null" if value is None else as_text(value)
    if len(text) > MAX_VERIFY_CHARS:
        return f"(a value of {len(text)} characters)"
    return quote_value(text)


def is_strict_int(value):
    """True for an int that is not a bool (which Python counts as an int)."""
    return isinstance(value, int) and not isinstance(value, bool)


# ---- reading ---------------------------------------------------------------------

def read_regular_file(path, max_bytes):
    """The bytes of a regular file of at most `max_bytes`. Raises OSError or ValueError.

    The type is checked before opening, so a FIFO or a device is never opened, and
    again on the open file, so a path swapped in between is refused.
    """
    before = os.lstat(str(path))
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("not a regular file")
    if before.st_size > max_bytes:
        raise ValueError(f"larger than {max_bytes} bytes")
    flags = (os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_NOFOLLOW", 0))
    fd = os.open(str(path), flags)
    with os.fdopen(fd, "rb") as handle:
        opened = os.fstat(handle.fileno())
        if (not stat.S_ISREG(opened.st_mode)
                or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)):
            raise ValueError("changed while it was being opened")
        raw = handle.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError(f"larger than {max_bytes} bytes")
    if len(raw) < max(before.st_size, opened.st_size):
        raise ValueError("cut short while it was being read")
    return raw


def unique_pairs(pairs):
    """A JSON object with no repeated key: which one counts would depend on the reader."""
    found = {}
    for key, value in pairs:
        if key in found:
            raise ManifestError(f"manifest repeats the key {_shown(key)} in one object")
        found[key] = value
    return found


def _no_constant(name):
    raise ManifestError(f"manifest holds {name}, which is not JSON")


def parse_manifest(raw):
    """Decode manifest bytes. Repeated keys and NaN are refused, not resolved silently."""
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ManifestError(f"manifest is larger than {MAX_MANIFEST_BYTES} bytes")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_pairs,
                          parse_constant=_no_constant)
    except UnicodeDecodeError as exc:
        raise ManifestError(f"manifest is not valid UTF-8: {exc.reason} at byte {exc.start}") from exc
    except (ValueError, RecursionError) as exc:
        raise ManifestError(f"manifest is not valid JSON: {exc}") from exc


# ---- schema ----------------------------------------------------------------------

def _check_keys(section, required, allowed, where):
    if not isinstance(section, dict):
        raise ManifestError(f"{where} must be an object")
    runtime = sorted(set(section) & RUNTIME_KEYS)
    if runtime:
        raise ManifestError(f"{where} holds runtime fields ({', '.join(runtime)}); a manifest states "
                            "intent only, and run state is recorded by the run")
    unknown = sorted(set(section) - allowed)
    if unknown:
        more = f" and {len(unknown) - 5} more" if len(unknown) > 5 else ""
        raise ManifestError(f"{where} has unknown keys: {', '.join(_shown(key) for key in unknown[:5])}{more}")
    missing = sorted(required - set(section))
    if missing:
        raise ManifestError(f"{where} is missing: {', '.join(missing)}")


def _check_int(value, minimum, maximum, where):
    if not is_strict_int(value) or not minimum <= value <= maximum:
        raise ManifestError(f"{where} must be an integer between {minimum} and {maximum}")


def _check_text(value, limit, where, single_line):
    if not isinstance(value, str) or not value.strip():
        raise ManifestError(f"{where} must be a non-empty string")
    if len(value) > limit:
        raise ManifestError(f"{where} is longer than {limit} characters")
    if any(0xD800 <= ord(char) <= 0xDFFF for char in value) or "\0" in value:
        raise ManifestError(f"{where} holds a character that cannot be written as text")
    if single_line and any(unicodedata.category(char) in ("Cc", "Zl", "Zp") for char in value):
        raise ManifestError(f"{where} must be a single line without control characters")


def max_retries_limit(cfg):
    """The most retries a task may ask for under this config."""
    section = cfg.get("supervise", {})
    limit = section.get("max_retries", DEFAULT_MAX_RETRIES) if isinstance(section, dict) else None
    if not is_strict_int(limit) or not 0 <= limit <= MAX_CONFIG_RETRIES:
        raise ManifestError("supervise.max_retries in the config must be an integer between 0 and "
                            f"{MAX_CONFIG_RETRIES}")
    return limit


def _validate_task(task, index, cfg):
    where = f"tasks[{index}]"
    _check_keys(task, REQUIRED_TASK_KEYS, TASK_KEYS, where)
    task_id = task["id"]
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        raise ManifestError(f"{where}.id must be 1 to 64 lower-case letters, digits, '-' or '_', "
                            f"starting with a letter or digit: {_shown(task_id)}")
    # Ids appear in every message, report and ref name, so a token must never be one.
    if has_credential(task_id):
        raise ManifestError(f"{where}.id looks like a credential")
    where = f"task {task_id}"
    _check_text(task["title"], MAX_TITLE_CHARS, f"{where}: title", single_line=True)
    _check_text(task["prompt"], MAX_PROMPT_CHARS, f"{where}: prompt", single_line=False)

    depends_on = task.get("depends_on", [])
    if not isinstance(depends_on, list) or not all(isinstance(item, str) for item in depends_on):
        raise ManifestError(f"{where}: depends_on must be a list of task ids")

    verify = task["verify"]
    if not isinstance(verify, list) or not 1 <= len(verify) <= MAX_VERIFY_COMMANDS:
        raise ManifestError(f"{where}: verify must be a list of 1 to {MAX_VERIFY_COMMANDS} commands")
    for number, command in enumerate(verify):
        # One line each: the lane rules read a line at a time, and a person reads
        # these commands in the launch preview, where a control character could hide one.
        _check_text(command, MAX_VERIFY_CHARS, f"{where}: verify[{number}]", single_line=True)

    seat = task.get("seat", "code")
    if not isinstance(seat, str) or seat not in config.SEATS:
        raise ManifestError(f"{where}: seat must be one of {', '.join(config.SEATS)}")
    allow_empty_diff = task.get("allow_empty_diff", False)
    if not isinstance(allow_empty_diff, bool):
        raise ManifestError(f"{where}: allow_empty_diff must be true or false")

    out = {"id": task_id, "title": task["title"], "prompt": task["prompt"], "depends_on": list(depends_on),
           "verify": list(verify), "seat": seat, "allow_empty_diff": allow_empty_diff}
    if "max_retries" in task:
        _check_int(task["max_retries"], 0, max_retries_limit(cfg), f"{where}: max_retries")
        out["max_retries"] = task["max_retries"]
    return out


def _validate_graph(tasks):
    seen = set()
    for task in tasks:
        if task["id"] in seen:
            raise ManifestError(f"task id {task['id']} is used more than once")
        seen.add(task["id"])
    for task in tasks:
        where, listed = f"task {task['id']}", set()
        for dependency in task["depends_on"]:
            if dependency == task["id"]:
                raise ManifestError(f"{where} depends on itself: {task['id']} -> {task['id']}")
            if dependency not in seen:
                raise ManifestError(f"{where} depends on an unknown task: {_shown(dependency)}")
            if dependency in listed:
                raise ManifestError(f"{where} lists the dependency {dependency} more than once")
            listed.add(dependency)
    cycle = detect_cycle(tasks)
    if cycle:
        raise ManifestError(f"tasks depend on each other in a cycle: {' -> '.join(cycle)}")


def _is_ref_name(text):
    """Git's own rules for a branch name or a full ref, plus no spaces of any kind.

    Git would read a leading dash as an option, and refuses HEAD as a branch's name.
    """
    return not (text.startswith("-") or text in ("@", "HEAD") or text.endswith(".")
                or re.search(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{", text) or any(char.isspace() for char in text)
                or any(not part or part.startswith(".") or part.endswith(".lock") for part in text.split("/")))


def validate_schema(doc, cfg):
    """Check a decoded manifest. Returns a new, normalized document.

    Fixed defaults are filled in. The two that come from the config (max_retries
    and verify_timeout_seconds) stay absent when absent, so a manifest's digest
    does not depend on the config it was read under.
    """
    max_retries_limit(cfg)  # a config that cannot be used is refused even when no task names a limit
    _check_keys(doc, REQUIRED_KEYS, TOP_KEYS, "manifest")
    if not is_strict_int(doc["v"]) or doc["v"] != VERSION:
        raise ManifestError(f"manifest v must be the integer {VERSION}")
    name = doc["name"]
    if not isinstance(name, str) or len(name) > MAX_NAME_CHARS or not NAME_RE.fullmatch(name):
        raise ManifestError(f"manifest name must be 1 to {MAX_NAME_CHARS} letters, digits, spaces, "
                            "'.', '_' or '-', starting with a letter or digit")
    if has_credential(name):
        raise ManifestError("manifest name looks like a credential")
    base_branch = doc.get("base_branch")
    if base_branch is not None:
        _check_text(base_branch, MAX_REF_CHARS, "manifest base_branch", single_line=True)
        if not _is_ref_name(base_branch):
            raise ManifestError(f"manifest base_branch is not a ref name: {_shown(base_branch)}")
    tasks = doc["tasks"]
    if not isinstance(tasks, list) or not 1 <= len(tasks) <= MAX_TASKS:
        raise ManifestError(f"manifest tasks must be a list of 1 to {MAX_TASKS} tasks")
    out = {"v": VERSION, "name": name, "base_branch": base_branch,
           "tasks": [_validate_task(task, index, cfg) for index, task in enumerate(tasks)]}
    if "verify_timeout_seconds" in doc:
        _check_int(doc["verify_timeout_seconds"], *VERIFY_TIMEOUT_RANGE, "manifest verify_timeout_seconds")
        out["verify_timeout_seconds"] = doc["verify_timeout_seconds"]
    _validate_graph(out["tasks"])
    # The snapshot escapes non-ASCII text, so it can outgrow the file it came from. It
    # must stay readable by the same bounded reader.
    size = len(canonical_snapshot(out))
    if size > MAX_MANIFEST_BYTES:
        raise ManifestError(f"manifest is {size} bytes in its canonical form, larger than {MAX_MANIFEST_BYTES}")
    return out


def check_verify_lanes(manifest, repo_root, cfg, env=None):
    """Refuse any verify command that is not lane 1. The host runs these unattended."""
    for task in manifest["tasks"]:
        for command in task["verify"]:
            result = lanes.classify(command, repo_root, cfg, env=env)
            if result.lane > 1:
                rules = ", ".join(sorted({match.rule_id for match in result.matches}))
                raise ManifestError(f"task {task['id']}: verify command {_shown(command)} is lane "
                                    f"{result.lane} (rules: {rules}); verify commands must be lane 1")


def validate_manifest(doc, repo_root, cfg, env=None):
    """Schema, graph and lane checks on a decoded manifest. Returns the normalized document."""
    manifest = validate_schema(doc, cfg)
    check_verify_lanes(manifest, repo_root, cfg, env)
    return manifest


def load_manifest(path, repo_root, cfg, env=None):
    """Read and fully validate a manifest file. Returns the normalized document."""
    try:
        raw = read_regular_file(path, MAX_MANIFEST_BYTES)
    except (OSError, ValueError) as exc:
        raise ManifestError(f"cannot read manifest {clean_text(str(path), MAX_PATH_CHARS)}: "
                            f"{describe_error(exc)}") from None  # the cause's own text repeats the path
    return validate_manifest(parse_manifest(raw), repo_root, cfg, env)


# ---- snapshot --------------------------------------------------------------------

def canonical_snapshot(manifest):
    """The one byte form of a normalized manifest, as a run freezes it."""
    return gate.canonical(manifest)


def snapshot_digest(manifest):
    """SHA-256 (hex) of the canonical snapshot."""
    return hashlib.sha256(canonical_snapshot(manifest)).hexdigest()


# ---- dependency graph ------------------------------------------------------------

def detect_cycle(tasks):
    """The first dependency cycle as a closed path of ids ([a, b, a]), or None.

    Depth-first with three colours: absent is unvisited, False is on the current
    path, True is finished. Iterative, so a long chain cannot exhaust the stack.
    """
    edges = {task["id"]: task.get("depends_on", []) for task in tasks}
    finished = {}
    for start in edges:
        if start in finished:
            continue
        finished[start] = False
        path, pending = [start], [iter(edges[start])]
        while path:
            for dependency in pending[-1]:
                if dependency not in edges:
                    continue
                if dependency not in finished:
                    finished[dependency] = False
                    path.append(dependency)
                    pending.append(iter(edges[dependency]))
                    break
                if not finished[dependency]:
                    return path[path.index(dependency):] + [dependency]
            else:
                finished[path.pop()] = True
                pending.pop()
    return None


def downstream_dependents(tasks, task_id):
    """Ids of every task that depends on `task_id`, directly or not, in manifest order."""
    dependents = {}
    for task in tasks:
        for dependency in task.get("depends_on", []):
            dependents.setdefault(dependency, []).append(task["id"])
    found, queue = set(), [task_id]
    while queue:
        for dependent in dependents.get(queue.pop(), []):
            if dependent not in found:
                found.add(dependent)
                queue.append(dependent)
    return [task["id"] for task in tasks if task["id"] in found and task["id"] != task_id]


def next_runnable_task(tasks, statuses):
    """The first ready task, in manifest order, whose dependencies are all done, or None.

    `statuses` maps task ids to STATUSES; a task without an entry is ready.
    """
    for task_id, status in statuses.items():
        if status not in STATUSES:
            raise ManifestError(f"task {_shown(task_id)} has an unknown status: {_shown(status)}")
    for task in tasks:
        if statuses.get(task["id"], "ready") == "ready" and all(
                statuses.get(dependency) == "done" for dependency in task.get("depends_on", [])):
            return task
    return None
