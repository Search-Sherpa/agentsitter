"""Start, resume and clean up a supervised run. The task loop itself is in engine.py.

A person does this in their own terminal; `cli.py` refuses anyone else before it calls anything
here. That refusal, like the rule `governance-supervise`, is a tripwire and not a wall.
"""

import json
import os
import secrets
import signal
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import codes, config, engine, gate, manifest as manifest_mod, preflight, procs, report, runs
from . import state as state_mod
from .display import clean_text, describe_error
from .runs import RunError

STOP_SIGNALS = ("SIGINT", "SIGTERM", "SIGBREAK", "SIGHUP")
MADE_BRANCH = "agentsitter: made for supervised run "


def _change_worktrees(root, run_dir, env, lock_fd, *args):
    """`git worktree add` or `remove`, which may take minutes in a big repository."""
    _change(root, run_dir, env, lock_fd, "worktree", *args)


def _change(root, run_dir, env, lock_fd, *args):
    """A git command that changes the repository before the engine has a worktree to work in.

    It holds the run's lock like every other child, so that no resume meets it at work."""
    options = ["-c", "core.longpaths=true"] if os.name == "nt" else []
    what = " ".join(args[:2]) if args[0] == "worktree" else args[0]
    fd, log = tempfile.mkstemp(dir=str(run_dir), prefix=".worktree-", suffix=".log")
    os.close(fd)
    try:
        done = procs.run(["git", "-C", str(root), *options, *args], root, env, log, engine.GIT_SECONDS,
                         lock_fd=lock_fd)
        said = Path(log).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise RunError(f"git {what} could not run ({type(exc).__name__})") from None
    finally:
        Path(log).unlink(missing_ok=True)
    if not done.ok:
        raise RunError(f"git {what} " + ("ran out of time" if done.timed_out else f"failed: {clean_text(said, 300)}"))


def _refuse_a_locked_branch(root, ref):
    """A lock on the branch that is still to be made is left by a git that was killed, or held by one
    that is at work. Nothing here can tell which, so a person decides."""
    shared = Path(os.path.join(str(root), preflight.git_text(root, "rev-parse", "--git-common-dir")[1]))
    if os.path.lexists(str(shared / (ref + ".lock"))):
        raise RunError(f"the lock file {_plain(ref + '.lock')} is in the repository's git folder. A git that was "
                       "stopped left it, or one that is running holds it. When no git is running, delete that "
                       "file and resume")


def _registered(root):
    """The real paths of all worktrees git knows of."""
    return [os.path.realpath(line[len("worktree "):])
            for line in preflight.git_text(root, "worktree", "list", "--porcelain")[1].splitlines()
            if line.startswith("worktree ")]


def _create_worktree(root, run, run_dir, env, lock_fd, again=False):
    """Make the run's branch and worktree. `again`: finish what a stop left undone; no task has begun.
    Returns False when the worktree was there already.

    A branch that is there already is someone else's, unless its name holds this run's id or its
    reflog says, in its one entry, that this run made it. A branch with a name of the user's own
    is therefore made first and by itself, with that entry."""
    branch, path, ref = run["run_branch"], run["worktree"], engine.HEADS + run["run_branch"]
    if again and os.path.realpath(path) in _registered(root):
        return False
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    made = MADE_BRANCH + run["run_id"]
    there = again and preflight.git_text(root, "for-each-ref", "--format=%(objectname)", ref)[1]
    if there and (there != run["base_sha"] or not (
            run["run_id"] in branch
            or preflight.git_text(root, "log", "-g", "--format=%gs", ref, "--", ok=(0, 128))[1].splitlines() == [made])):
        raise RunError(f"the branch {_plain(branch)} exists, and the run cannot tell whether it made it. Start a new run")
    if not there and run["run_id"] not in branch:
        if again:
            _refuse_a_locked_branch(root, ref)
        # It fails when the branch exists by now: the old value it asks for is "no such ref".
        _change(root, run_dir, env, lock_fd, "update-ref", "--create-reflog", "-m", made, ref, run["base_sha"],
                "0" * len(run["base_sha"]))
        there = True
    _change_worktrees(root, run_dir, env, lock_fd, "add", "-q",
                      *([path, branch] if there else ["-b", branch, path, run["base_sha"]]))
    return True


def _ask(question):
    return input(question)


def _limits(cfg, max_hours, max_consults):
    """The run's own limits: what was asked for, held to the bounds of the config."""
    hours = cfg["supervise"]["max_hours"] if max_hours is None else max_hours
    consults = cfg["supervise"]["max_consults"] if max_consults is None else max_consults
    config.check_max_hours(hours)
    config.check_supervise_int("max_consults", consults)
    return hours, consults


def _plain(text):
    """Text from the manifest exactly, in one ASCII line, so that nothing in it can hide."""
    return json.dumps(text)


def _preview(out, title, plan, facts, reviewers, warnings, settings):
    out(title)
    for name, value in facts:
        out(f"  {name}: {value}")
    out(f"  reviewers: {', '.join(f'{seat} by {advisor}' for seat, advisor in reviewers.items())}")
    out(f"  tasks: {len(plan['tasks'])}, and the verify commands this computer will run without asking:")
    seconds = plan.get("verify_timeout_seconds", settings["verify_timeout_seconds"])
    for task in plan["tasks"]:
        out(f"    {task['id']}: {_plain(task['title'])}")
        for command in task["verify"]:
            out(f"      {_plain(command)}")
    out(f"  each verify command may take {seconds}s, each builder session {settings['task_timeout_seconds']}s")
    for warning in warnings:
        out(f"  WARNING: {warning}")
    out("  Leave the repository alone while the run lasts: any other change to its branches, worktrees or git "
        "config stops the run.")


def _confirmed(out, yes, ask):
    if yes:
        return True
    try:
        answer = ask("Start? [y/N] ").strip().lower()
    except EOFError:
        answer = ""
    if answer != "y":
        out("Not started.")
    return answer == "y"


def launch(cwd, cfg, env, manifest_path, builder=None, branch=None, base=None, max_hours=None, max_consults=None,
           worktree_root=None, dry_run=False, yes=False, out=print, ask=_ask, prepare=lambda run: None):
    """Check everything, show it, and after a yes create the worktree and run. Returns the exit code.

    `prepare` gets the engine before it starts; tests use it to replace the model calls."""
    root = runs.main_worktree(cwd)
    settings = cfg["supervise"]
    hours, consults = _limits(cfg, max_hours, max_consults)
    preflight.check_repository(root, cfg, env)
    plan = preflight.load_plan(manifest_path, root, cfg, env)
    family = builder or settings["builder"]
    if family not in config.FAMILIES:
        raise RunError("name the builder with --builder or supervise.builder: " + ", ".join(config.FAMILIES))
    argv = preflight.builder_command(family, cfg, env)
    hook = preflight.harness_hook(family, cfg, env)
    reviewers = preflight.check_reviewers(plan, family, cfg, env)
    base_name = base or plan["base_branch"] or "HEAD"
    base_sha = preflight.resolve_base(root, base_name)
    run_id = time.strftime("%y%m%d%H%M%S", time.gmtime()) + "-" + secrets.token_hex(2)
    branch = branch or f"agentsitter/run-{run_id}"
    ref = preflight.branch_ref(root, branch, cfg)
    preflight.check_new_branch(root, ref)
    folder = preflight.check_worktree_root(
        worktree_root or settings["worktree_root"]
        or config.home(env) / ".local" / "share" / "agentsitter" / "worktrees", root, env)
    worktree = folder / state_mod.project_key(root) / run_id
    _preview(out, f"Supervised run {run_id}: {plan['name']}", plan, [
        ("repository", _plain(str(root))), ("base", f"{_plain(base_name)} ({base_sha[:12]})"), ("branch", _plain(branch)),
        ("worktree", _plain(str(worktree))), ("builder", f"{family}: {_plain(' '.join(argv))}"),
        ("agent hook", hook), ("budget", f"{hours} hours, {consults} consults")],
        reviewers, preflight.git_warnings(root), settings)
    if dry_run:
        out("Dry run: nothing was created.")
        return codes.OK
    if not _confirmed(out, yes, ask):
        return codes.APPROVE_REFUSED

    runs_root = runs.runs_root(root, env)
    with runs.lock(runs_root) as lock_fd:
        run_dir = runs_root / run_id
        for name in ("logs", "prompts", "artifacts"):
            (run_dir / name).mkdir(parents=True)
        runs.write_atomically(run_dir / runs.LOCKED_MANIFEST, manifest_mod.canonical_snapshot(plan))
        run = {"v": 1, "run_id": run_id, "run_branch": branch, "base_sha": base_sha, "accepted_sha": base_sha,
               "worktree": os.path.realpath(str(worktree)).replace("\\", "/"), "builder": family,
               "manifest_sha256": manifest_mod.snapshot_digest(plan), "status": "creating", "status_reason": "",
               "tasks": {}}
        runs.save_run(run_dir, run)
        new = _create_worktree(root, run, run_dir, env, lock_fd)
        out(f"run {run_id} started; stop it with Ctrl+C")
        return _drive(run_dir, run, plan, cfg, env, argv, hours, consults, out, prepare, lambda _: None, lock_fd, new)


def resume(cwd, cfg, env, run_id, max_hours=None, max_consults=None, retry=(), yes=False, out=print, ask=_ask,
           prepare=lambda run: None):
    """Go on with a run that has ended: approved work first, then whatever can run."""
    root = runs.main_worktree(cwd)
    hours, consults = _limits(cfg, max_hours, max_consults)
    runs_root = runs.runs_root(root, env)
    run_dir = runs.find_run(runs_root, run_id)
    with runs.lock(runs_root) as lock_fd:
        run, plan = runs.load_run(run_dir)
        _check_record(run, plan)
        if run["status"] == "cleaned":
            raise RunError(f"run {run_id} was cleaned up; its worktree is gone")
        if run["status"] != "creating" and not Path(run["worktree"]).is_dir():
            raise RunError("the run's worktree does not exist, so the run cannot go on")
        preflight.check_repository(root, cfg, env)
        preflight.branch_ref(root, run["run_branch"], cfg)
        family = run["builder"]
        argv = preflight.builder_command(family, cfg, env)
        hook = preflight.harness_hook(family, cfg, env)
        reviewers = preflight.check_reviewers(plan, family, cfg, env)
        for name in retry:
            status = run["tasks"].get(name, {}).get("status")
            if status not in ("failed", "needs_review"):
                raise RunError(f"--retry {clean_text(name, 64)}: only a task that failed or needs review can be "
                               f"tried again (it is {clean_text(status or 'not known or not started', 40)})")
        _preview(out, f"Resume run {run_id}: {plan['name']}", plan, [
            ("branch", _plain(run["run_branch"])), ("last accepted commit", run["accepted_sha"][:12]),
            ("worktree", _plain(run["worktree"])), ("builder", f"{family}: {_plain(' '.join(argv))}"),
            ("agent hook", hook), ("budget", f"{hours} more hours, {consults} consults for the whole run"),
            ("try again", ", ".join(retry) or "no task")],
            reviewers, preflight.git_warnings(root), cfg["supervise"])
        if not _confirmed(out, yes, ask):
            return codes.APPROVE_REFUSED
        new = run["status"] == "creating" and _create_worktree(root, run, run_dir, env, lock_fd, again=True)
        return _drive(run_dir, run, plan, cfg, env, argv, hours, consults, out, prepare,
                      lambda running: _make_ready(running, retry), lock_fd, new)


def _check_record(run, plan):
    """The parts of the run record that a resume acts on. Anything odd is a refusal, not a guess."""
    known = {task["id"] for task in plan["tasks"]}
    sound = (isinstance(run.get("run_branch"), str) and isinstance(run.get("status"), str)
             and run.get("builder") in config.FAMILIES
             and isinstance(run.get("accepted_sha"), str) and report.COMMIT_RE.fullmatch(run["accepted_sha"])
             and all(name in known and isinstance(entry, dict) and entry.get("status") in manifest_mod.STATUSES
                     and manifest_mod.is_strict_int(entry.get("retry_count")) and entry["retry_count"] >= 0
                     and isinstance(entry.get("request_ids"), list)
                     for name, entry in run["tasks"].items()))
    if not sound:
        raise RunError(f"the record of run {run['run_id']} is damaged")


def _make_ready(running, retry):
    """Decide, once the run is settled, which tasks a resume may work on."""
    taken = set()
    for task in running.plan["tasks"]:
        entry = running.entry(task)
        if entry["status"] == "skipped":
            entry.update(status="ready", reason=None)
        elif task["id"] in retry and entry["status"] in ("failed", "needs_review"):
            # Attempts that were reviewed are used up; ones that never got that far are not.
            entry.update(status="ready", reason=None, request_ids=[], retry_count=running.consulted_attempts(task))
        elif entry["status"] == "blocked_lane3":
            _take_approvals(running, task, entry, taken)
    running.save()


def _take_approvals(running, task, entry, taken):
    """Free a blocked task when every request it waits for has an approval that can be used now.

    Two tasks can wait for the same command. An approval works once, so only the first gets it."""
    commit, approvals, waiting = running.blocked_commit(entry), {}, []
    for request_id in entry["request_ids"]:
        ok, reason, marker = running.approval_state(request_id)
        if ok and request_id in taken:
            waiting.append(f"{request_id}: another task uses this approval; approve it again after that")
        elif ok:
            approvals[request_id] = marker
        else:
            waiting.append(f"{request_id}: {reason}")
    if waiting or not approvals:
        entry["reason"] = "still waiting for a signed approval (" + ("; ".join(waiting) or "no request on file") + ")"
        running.out(f"task {task['id']}: {clean_text(entry['reason'], 300)}")
        return
    taken.update(approvals)
    entry.update(status="ready", reason=None,
                 resume={"kind": "commit" if commit else "command", "approvals": approvals})


@contextmanager
def _signals(running):
    """End the run in order on the signals that ask a program to stop."""
    def handler(number, _frame):
        running.request_stop(f"stopped by {signal.Signals(number).name}")
    before = {}
    if threading.current_thread() is threading.main_thread():
        for name in STOP_SIGNALS:
            if hasattr(signal, name):
                before[name] = signal.signal(getattr(signal, name), handler)
    try:
        yield
    finally:
        for name, previous in before.items():
            signal.signal(getattr(signal, name), previous)


def _drive(run_dir, run, plan, cfg, env, argv, hours, consults, out, prepare, make_ready, lock_fd, new):
    """Run the engine to an end of any kind, settle the run, and leave a report. Returns the exit code.

    `new`: this call has just made the worktree, so nobody but git and its hooks has written in it."""
    running = engine.Engine(run_dir, run, plan, cfg, env, argv, hours, consults, out)
    running.lock_fd = lock_fd
    prepare(running)
    with _signals(running):
        try:
            preflight.check_hooks(running.worktree)
            preflight.check_verify_lanes(plan, running.worktree, cfg, env)
            if new:
                running.reset_to_accepted()  # a hook of the user's may have written something
            elif run["status"] == "creating":
                running.finish_checkout()  # a stop may have come in the middle of it
            running.recover("the run was interrupted")
            run.update(status="running", status_reason="")
            make_ready(running)
            running.save()
            try:
                running.loop()
                ending = ("finished", "")
            except engine.Stopped as stop:
                running.recover(str(stop))
                ending = ("stopped", str(stop))
            running.refresh_commit_requests()
        except (engine.Halt, RunError) as exc:
            ending = ("halted", str(exc))
        except (OSError, ValueError, gate.GateError) as exc:
            ending = ("halted", f"unexpected {type(exc).__name__}: {describe_error(exc)}")
        # A run whose worktree was never made ready stays in that state, so that a resume makes it ready.
        run.update(status=run["status"] if run["status"] == "creating" else ending[0],
                   status_reason=clean_text(ending[1], 400))
        running.save()
        return _finish(run_dir, run, plan, cfg, env, out)


def _finish(run_dir, run, plan, cfg, env, out):
    out(f"run {run['run_id']} {run['status']}" + (f": {run['status_reason']}" if run["status_reason"] else ""))
    try:
        records = report.collect_records(state_mod.for_project(Path(run["worktree"]), env), run)
        data = report.build_report_data(plan, run, records, cfg)
        path = report.write_report(data, run_dir / "report.md")
    except report.ReportError as exc:
        out(f"the report could not be written: {exc}")
        return codes.RUN_INCOMPLETE
    counts = data["counts"]
    out(f"{counts['completed']} of {counts['tasks']} tasks completed, {counts['pending_approvals']} waiting for "
        f"approval, {counts['attention']} not completed")
    out(f"report: {path.as_posix()}")
    return codes.OK if run["status"] == "finished" and counts["completed"] == counts["tasks"] else codes.RUN_INCOMPLETE


def cleanup(cwd, env, run_id, out=print):
    """Remove a run's worktree. Its branch, parked work, logs, patches and report stay."""
    root = runs.main_worktree(cwd)
    runs_root = runs.runs_root(root, env)
    run_dir = runs.find_run(runs_root, run_id)
    with runs.lock(runs_root) as lock_fd:
        run, _ = runs.load_run(run_dir)
        worktree = run["worktree"]
        own = os.path.realpath(worktree)
        if own == os.path.realpath(str(root)):
            raise RunError("the record names the main worktree; nothing was removed")
        if own in _registered(root):
            if os.path.isdir(worktree):
                head = preflight.git_text(worktree, "symbolic-ref", "-q", "HEAD", ok=(0, 1))[1]
                if head != engine.HEADS + str(run.get("run_branch")):
                    raise RunError("the worktree is not on the run branch, so commits in it could be lost; "
                                   "nothing was removed")
                if preflight.git_text(worktree, "status", "--porcelain", "--untracked-files=all")[1]:
                    raise RunError("the worktree has changes that are not committed; nothing was removed")
            _change_worktrees(root, run_dir, env, lock_fd, "remove", worktree)
        run.update(status="cleaned", status_reason="")
        runs.save_run(run_dir, run)
    out(f"removed the worktree of run {run_id}. Kept: the branch {_plain(str(run.get('run_branch')))}, the refs under "
        f"{engine.PARKED}{run_id}/ and {run_dir.as_posix()}")
    return codes.OK
