"""Where a supervised run keeps its record, and how that record is read and written.

A run belongs to the repository's main worktree, whichever linked worktree a command
starts in. Its directory is

    <state root>/<key of the main worktree>/supervise/<run id>/

which is outside every worktree and inside the state root, so the agent hook protects it
like all other state. It holds `manifest.locked.json` (the manifest as frozen at launch),
`run.json` (see report.py), `report.md`, and the folders `logs`, `prompts` and `artifacts`.
"""

import json
import os
import re
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from . import config, manifest as manifest_mod, report, state as state_mod
from .display import clean_text, describe_error

RUN_ID_RE = re.compile(r"[0-9]{12}-[0-9a-f]{4}")
MAX_RUN_BYTES = 8 * 1024 * 1024
RUN_FILE = "run.json"
LOCKED_MANIFEST = "manifest.locked.json"


class RunError(Exception):
    """A run cannot be found, read, started or continued. Nothing is guessed in its place."""


def main_worktree(cwd):
    """The top level of the repository's main worktree, from anywhere inside any of its worktrees."""
    try:
        done = subprocess.run(["git", "-C", str(cwd), "worktree", "list", "--porcelain"],
                              capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RunError(f"git could not list the worktrees ({type(exc).__name__})") from None
    first = done.stdout.decode("utf-8", "replace").split("\n\n", 1)[0].splitlines()
    if done.returncode != 0 or not first or not first[0].startswith("worktree "):
        raise RunError("this is not a git repository")
    if "bare" in first[1:]:
        raise RunError("this repository is bare: it has no main worktree")
    return Path(first[0][len("worktree "):])


def runs_root(main_root, env):
    return Path(state_mod.for_project(main_root, env).root) / "supervise"


def run_ids(root):
    """The ids of the runs on record, oldest first. An id starts with its launch time."""
    try:
        return sorted(path.name for path in Path(root).iterdir()
                      if RUN_ID_RE.fullmatch(path.name) and (path / RUN_FILE).is_file())
    except OSError:
        return []


def find_run(root, run_id=None):
    """The directory of one run, by default the latest."""
    known = run_ids(root)
    if run_id is None:
        if not known:
            raise RunError("no supervised run is on record for this repository")
        run_id = known[-1]
    # Compared with the names that are there, so an id is never used as a path before it is known.
    if run_id not in known:
        raise RunError(f"no supervised run {clean_text(run_id, 64)} is on record for this repository")
    return Path(root) / run_id


def _read(path, limit, what):
    try:
        return manifest_mod.read_regular_file(path, limit)
    except (OSError, ValueError) as exc:
        raise RunError(f"cannot read the {what}: {describe_error(exc)}") from None


def write_atomically(path, payload):
    """Replace a file in one step: a reader, or a stop at any moment, finds the old or the new bytes."""
    path = Path(path)
    fd, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        report._replace(temporary, str(path))  # it waits out a Windows program that holds the file open
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def save_run(run_dir, run):
    write_atomically(Path(run_dir) / RUN_FILE, (json.dumps(run, indent=1, sort_keys=True) + "\n").encode("ascii"))


@contextmanager
def lock(root):
    """The one lock of a repository's runs. The system drops it when the process ends, however it ends.

    It covers all runs of the repository and not one, because each run checks that nobody else
    changes the repository's refs and worktrees. It yields the open file: a child that inherits
    it on POSIX keeps the lock, so nobody resumes a run while a builder of it is still writing.
    """
    Path(root).mkdir(parents=True, exist_ok=True)
    fd = os.open(str(Path(root) / "lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            if os.name == "nt":
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RunError("another supervised run of this repository is active, or a builder that one left "
                           "behind is still working") from None
        yield fd
    finally:
        os.close(fd)  # this also releases the lock


def load_run(run_dir):
    """(run record, locked manifest). The manifest must be the one the record was made from."""
    run_dir = Path(run_dir)
    try:
        run = json.loads(_read(run_dir / RUN_FILE, MAX_RUN_BYTES, "run record").decode("utf-8"),
                         object_pairs_hook=manifest_mod.unique_pairs)
        # The limit is the widest the config allows: a lower one set since then decides what
        # may be retried, not whether the manifest of a run can still be read.
        widest = config.merge(config.defaults(), {"supervise": {"max_retries": manifest_mod.MAX_CONFIG_RETRIES}})
        plan = manifest_mod.validate_schema(manifest_mod.parse_manifest(
            _read(run_dir / LOCKED_MANIFEST, manifest_mod.MAX_MANIFEST_BYTES, "locked manifest")), widest)
    except (ValueError, RecursionError, manifest_mod.ManifestError) as exc:
        raise RunError(f"the record of run {run_dir.name} is not usable: {describe_error(exc)}") from None
    if not isinstance(run, dict) or run.get("run_id") != run_dir.name or not isinstance(run.get("worktree"), str) \
            or not isinstance(run.get("tasks"), dict):
        raise RunError(f"the record of run {run_dir.name} is not usable: it is incomplete or of another run")
    if run.get("manifest_sha256") != manifest_mod.snapshot_digest(plan):
        raise RunError(f"the locked manifest of run {run_dir.name} is not the one its record was made from")
    return run, plan
