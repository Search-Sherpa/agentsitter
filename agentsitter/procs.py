"""Child processes a supervised run starts: no shell, no pipes, and a tree that can be killed.

Output goes straight to a log file, so a child that prints a lot can never block on a full
pipe, and a grandchild that keeps the output open cannot hold the run up.
"""

import os
import signal
import subprocess
import time
from dataclasses import dataclass

POLL_SECONDS = 0.1
GRACE_SECONDS = 5


@dataclass(frozen=True)
class Result:
    exit_code: int
    timed_out: bool = False
    stopped: bool = False

    @property
    def ok(self):
        return self.exit_code == 0 and not self.timed_out and not self.stopped


def group_options():
    """Popen options that put a child in a process group of its own, out of reach of Ctrl+C here."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


class _Job:
    """A Windows job object: everything the child starts belongs to it, and ends with it.

    The system closes it when this process ends in any way, so a builder cannot outlive the run.
    Without a job (`handle` is None) `kill_tree` falls back to taskkill, which can miss a process
    that is just starting.
    """

    KILL_ON_CLOSE, EXTENDED_LIMITS = 0x2000, 9

    def __init__(self, process):
        import ctypes
        from ctypes import wintypes
        self.handle, self.kernel = None, ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.CreateJobObjectW.restype = wintypes.HANDLE
        self.kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        self.kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        self.kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        size_t = ctypes.c_size_t

        class Limits(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
            _fields_ = [("times", ctypes.c_int64 * 2), ("flags", wintypes.DWORD), ("sets", size_t * 2),
                        ("active", wintypes.DWORD), ("affinity", size_t), ("classes", wintypes.DWORD * 2),
                        ("io", ctypes.c_uint64 * 6), ("memory", size_t * 4)]
        limits = Limits(flags=self.KILL_ON_CLOSE)
        handle = self.kernel.CreateJobObjectW(None, None)
        if not handle:
            return
        if self.kernel.SetInformationJobObject(handle, self.EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits)) \
                and self.kernel.AssignProcessToJobObject(handle, int(process._handle)):
            self.handle = handle
        else:
            self.kernel.CloseHandle(handle)

    def close(self):
        """End whatever is left in the job."""
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


def _job(process):
    try:
        return _Job(process) if os.name == "nt" else None
    except (OSError, AttributeError, ValueError):
        return None


def kill_tree(process, job=None):
    """End a child started with `group_options`, and what it started."""
    if job and job.handle:
        job.close()  # at once, and complete
    elif os.name == "nt":
        taskkill = os.path.join(os.environ.get("SystemRoot", r"\Windows"), "System32", "taskkill.exe")
        try:
            subprocess.run([taskkill, "/T", "/F", "/PID", str(process.pid)], stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        # The child is not waited for before the end: until then its id cannot be given to another.
        seen, deadline = set(), time.monotonic() + GRACE_SECONDS
        groups = _freeze(process.pid, seen)
        _signal_groups(groups, signal.SIGTERM)
        _signal_groups(groups, signal.SIGCONT)
        while time.monotonic() < deadline and _groups(process.pid, seen):
            time.sleep(POLL_SECONDS)
        _signal_groups(_freeze(process.pid, seen), signal.SIGKILL)
    try:
        process.kill()
    except OSError:
        pass
    process.wait(GRACE_SECONDS * 6)


def _groups(leader, seen):
    """The process groups in which the child, or anything it started, is still alive.

    `timeout`, which the advisor wrappers use, makes a group of its own, and so do some shells.
    `seen` keeps every process found so far, by its id and start: one whose parent has ended is
    still ours, and one that was given the id of an ended one is not."""
    try:
        listed = subprocess.run(["ps", "-A", "-o", "pid=", "-o", "ppid=", "-o", "pgid=", "-o", "stat=", "-o", "lstart="],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=True,
                                env=dict(os.environ, LC_ALL="C")).stdout.decode("ascii", "replace")
        rows = [(int(pid), int(parent), int(group), state, started) for pid, parent, group, state, started in
                (line.split(None, 4) for line in listed.splitlines() if line.strip())]
    except (OSError, ValueError, subprocess.SubprocessError):
        return {leader}  # without `ps` the child's own group is all there is to go by
    # Whatever is in the child's own group is ours too: it may have started after its parent was seen.
    family, grown = {leader} | {pid for pid, _, group, _, started in rows
                                if group == leader or (pid, started) in seen}, True
    while grown:
        more = {pid for pid, parent, _, _, _ in rows if parent in family} - family
        family, grown = family | more, bool(more)
    ours = [row for row in rows if row[0] in family]
    seen.update((pid, started) for pid, _, _, _, started in ours)
    return {group for _, _, group, state, _ in ours if not state.startswith("Z")} - {os.getpgrp(), 0, 1}


def _freeze(leader, seen):
    """Halt the whole tree, so that nothing in it can start or regroup a process unseen. Returns its groups."""
    frozen = set()
    for _ in range(20):
        new = _groups(leader, seen) - frozen
        if not new:
            break
        _signal_groups(new, signal.SIGSTOP)
        frozen |= new
    return frozen


def _signal_groups(groups, number):
    for group in groups:
        try:
            os.killpg(group, number)
        except OSError:
            pass


def run(argv, cwd, env, log_path, timeout, stdin_path=None, should_stop=lambda: False, lock_fd=None,
        stderr_path=None):
    """Run `argv` to its end, to its timeout, or until `should_stop()`. OSError when it cannot start.

    On POSIX the child also holds `lock_fd`, since it can outlive this process there. On
    Windows it cannot: its job ends it. Errors go to the log as well, unless `stderr_path` is given.
    """
    held = {"pass_fds": (lock_fd,)} if lock_fd is not None and os.name != "nt" else {}
    deadline = time.monotonic() + timeout
    with open(stdin_path or os.devnull, "rb") as source, open(log_path, "ab") as log, \
            open(stderr_path or os.devnull, "ab") as errors:
        process = subprocess.Popen(list(argv), cwd=str(cwd), env=env, stdin=source, stdout=log,
                                   stderr=errors if stderr_path else subprocess.STDOUT, shell=False, **held,
                                   **group_options())
        job = _job(process)
        try:
            while True:
                try:
                    code = process.wait(POLL_SECONDS)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if should_stop():
                    kill_tree(process, job)
                    return Result(process.returncode, stopped=True)
                if time.monotonic() >= deadline:
                    kill_tree(process, job)
                    return Result(process.returncode, timed_out=True)
        except BaseException:
            kill_tree(process, job)
            raise
        finally:
            if job:
                job.close()  # also what a child that ended by itself left running
        if os.name != "nt":
            _signal_groups({process.pid}, signal.SIGKILL)  # what the child left running in its group
        return Result(code)
