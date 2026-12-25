"""Stopping a supervised run at any step and going on: no work is lost and none is accepted unreviewed."""

import os
import signal
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agentsitter import codes, enforce, engine, gate, runs, supervise

from .supervised import APPROVE, CHANGES, Crash, Supervised, write

ONE = ("t1", [], {})
ESCALATE = "VERDICT: ESCALATE\n- Ask."
STEPS = ("reset", "commit", "commit-tree", "update-ref")


class ResumeCase(Supervised):
    def parked(self, name="a.txt"):
        """The content of `name` in every parked commit of the latest run."""
        refs = self.git("for-each-ref", "--format=%(refname)", f"refs/agentsitter/parked/{self.run_id()}/").splitlines()
        return [self.show(f"{ref}:{name}") for ref in refs]


def stages_and_deletes(case, worktree, name="staged.txt"):
    """What a builder does that leaves work in the index and nowhere else."""
    write(name, "staged\n")(worktree)
    case.git("add", name, cwd=worktree)
    (Path(worktree) / name).unlink()


class CrashTest(ResumeCase):
    """The process dies right before each step that changes something, one step at a time."""

    on_windows_ci = {"test_a_crash_on_the_way_to_parking_part_1", "test_a_crash_on_the_way_to_acceptance",
                     "test_a_crash_while_the_builder_works"}

    def crash_at(self, number, review):
        """Launch, and die before the number-th changing step. Returns what that was, or None."""
        real_git, real_save, self.seen = engine.Engine._git_raw, engine.Engine.save, []
        seen = self.seen

        def step(what):
            seen.append(what)
            if len(seen) == number:
                raise Crash(what)

        def git(running, args, stdin=b""):
            if args[0] in STEPS:
                step(args[0])
            return real_git(running, args, stdin)

        def save(running):
            step("save")
            real_save(running)
        self.sessions, self.reviews = [write("a.txt", "first\n")], [review]
        with mock.patch.object(engine.Engine, "_git_raw", git), mock.patch.object(engine.Engine, "save", save):
            try:
                self.launch(self.manifest(ONE))
            except Crash:
                return seen[-1]
        return None

    def every_crash(self, review, start, stride=4):
        number = start
        while True:
            self.briefs, self.prompts = [], []
            kind = self.crash_at(number, review)
            if kind is None:
                break
            with self.subTest(step=number, kind=kind):
                built, reviewed = len(self.prompts), len(self.briefs)
                accepted = self.statuses().get("t1") == "done"
                self.assertEqual(self.completed(), ["t1"] if accepted else [])
                if accepted:
                    self.assertEqual(review, APPROVE)
                self.sessions, self.reviews = [write("a.txt", "second\n")], [APPROVE]
                self.resume()
                status, content = self.statuses()["t1"], self.show(self.head() + ":a.txt")
                self.assert_settled()
                self.assertIn(status, ("done", "needs_review"))
                self.assertEqual(self.completed(), ["t1"] if status == "done" else [], self.data()["attention"])
                if status == "done":
                    # What was accepted is what the last approval was given for.
                    self.assertEqual(content, "first\n" if accepted else "second\n")
                    self.assertIn("+" + content, self.briefs[-1])
                else:
                    self.assertEqual((review, content), (ESCALATE, ""))
                if built and not accepted:
                    self.assertIn("first\n", self.parked())
                decisions = [record["decision"] for record in self.worktree_state().records("consults")]
                self.assertEqual(len(decisions), len(set(decisions)), "an attempt number was used twice")
                self.assertGreaterEqual(len(decisions), reviewed)
            number += stride
        self.assertGreater(number, 8)  # the scenario has more steps than that, so many were tried
        if review == ESCALATE:
            self.assertTrue({"save", *STEPS} <= set(self.seen), self.seen)

    # In parts, so that they can run side by side.
    def test_a_crash_on_the_way_to_parking_part_1(self):
        self.every_crash(ESCALATE, 1)

    def test_a_crash_on_the_way_to_parking_part_2(self):
        self.every_crash(ESCALATE, 2)

    def test_a_crash_on_the_way_to_parking_part_3(self):
        self.every_crash(ESCALATE, 3)

    def test_a_crash_on_the_way_to_parking_part_4(self):
        self.every_crash(ESCALATE, 4)

    def test_a_crash_on_the_way_to_acceptance(self):
        """Up to the review the steps are the same as above, so only those after it are tried."""
        self.assertIsNone(self.crash_at(99, APPROVE))
        after_review = self.seen.index("update-ref") + 1
        self.assertEqual(self.seen[after_review - 1:], ["update-ref", "save", "save", "save"])
        self.every_crash(APPROVE, after_review, 1)

    def test_a_crash_while_the_worktree_is_made(self):
        real = supervise._change_worktrees

        def dies_before(root, *args):
            raise Crash()

        def dies_after(root, *args):
            real(root, *args)
            raise Crash()

        def branch_only(root, *args):
            self.git("branch", self.record()["run_branch"])
            raise Crash()
        def dies_with_a_lock(root, *args):
            real(root, *args)
            (self.worktree() / "README.md").unlink()
            self.leave_lock(self.half_made(), "index.lock")
            raise Crash()
        for dies in (dies_before, dies_after, dies_with_a_lock, branch_only):
            with self.subTest(dies=dies.__name__):
                with mock.patch.object(supervise, "_change_worktrees", dies), self.assertRaises(Crash):
                    self.launch(self.manifest(ONE))
                self.assertEqual(self.record()["status"], "creating")
                self.sessions = [write("a.txt")]
                self.assertEqual(self.resume(), codes.OK, self.printed)
                self.assertEqual(self.completed(), ["t1"])

    def half_made(self):
        """Take the worktree back to where git is while it writes the files. Returns its git folder."""
        own = Path(self.git("rev-parse", "--absolute-git-dir", cwd=self.worktree()))
        (own / "locked").write_text("initializing", encoding="utf-8")
        (own / "index").unlink()
        return own

    def test_git_holds_the_lock_and_cannot_outlive_the_run_while_it_makes_the_worktree(self):
        real, held = supervise.procs.run, []

        def run(argv, *args, **options):
            held.append(("worktree" in argv, options.get("lock_fd")))
            return real(argv, *args, **options)
        self.sessions = [write("a.txt")]
        with mock.patch.object(supervise.procs, "run", run):
            self.assertEqual(self.launch(self.manifest(ONE)), codes.OK, self.printed)
            supervise.cleanup(self.repo, self.env, self.run_id(), out=self.printed.append)
        self.assertEqual(sum(worktree for worktree, _ in held), 2)  # the add and the remove
        self.assertNotIn(None, [lock_fd for _, lock_fd in held])
        self.assertEqual([path.name for path in (self.root / self.run_id()).glob(".worktree-*")], [])

    def test_a_worktree_that_git_had_not_finished_is_finished_and_can_be_cleaned_up(self):
        real = supervise._change_worktrees

        def dies_early(*args):
            real(*args)
            self.half_made()
            raise Crash()
        with mock.patch.object(supervise, "_change_worktrees", dies_early), self.assertRaises(Crash):
            self.launch(self.manifest(ONE))
        self.sessions = [write("a.txt")]
        self.assertEqual(self.resume(), codes.OK, self.printed)
        self.assertEqual(list((self.root / self.run_id() / "artifacts").glob("leftover.*")), [])
        self.assertEqual(supervise.cleanup(self.repo, self.env, self.run_id(), out=self.printed.append), codes.OK)

    def test_what_a_person_wrote_in_a_half_made_worktree_is_kept(self):
        real = supervise._change_worktrees

        def dies_early(*args):
            real(*args)
            self.half_made()
            (self.worktree() / "README.md").write_bytes(b"mine\n")
            raise Crash()
        with mock.patch.object(supervise, "_change_worktrees", dies_early), self.assertRaises(Crash):
            self.launch(self.manifest(ONE))
        self.sessions = [write("a.txt")]
        self.assertEqual(self.resume(), codes.OK, self.printed)
        kept = self.root / self.run_id() / "artifacts" / "leftover.1" / "README.md"
        self.assertEqual((kept.read_bytes(), (self.worktree() / "README.md").read_bytes()), (b"mine\n", b"seed\n"))

    def test_nothing_a_person_did_in_a_finished_worktree_is_undone(self):
        def edits():
            (self.worktree() / "README.md").write_bytes(b"mine\n")

        def commits():
            edits()
            self.git("commit", "-q", "-a", "-m", "mine", cwd=self.worktree())
        for change, word in ((edits, "not clean"), (commits, "not at the last accepted commit")):
            with self.subTest(change=change.__name__):
                with mock.patch.object(supervise.preflight, "check_verify_lanes", side_effect=runs.RunError("not now")):
                    self.launch(self.manifest(ONE))
                self.assertEqual(self.record()["status"], "creating")
                change()
                self.assertEqual(self.resume(), codes.RUN_INCOMPLETE)  # no session is scripted: one would fail
                self.assertIn(word, self.record()["status_reason"])
                self.assertEqual((self.worktree() / "README.md").read_bytes(), b"mine\n")

    def test_what_the_user_s_own_checkout_hook_writes_does_not_stop_a_launch(self):
        hook = self.repo / ".git" / "hooks" / "post-checkout"
        hook.write_bytes(b"#!/bin/sh\necho made > made-by-a-hook\n")
        os.chmod(hook, 0o755)
        self.sessions = [write("a.txt")]
        self.assertEqual(self.launch(self.manifest(ONE)), codes.OK, self.printed)

    def test_a_worktree_that_a_person_locked_stays_locked(self):
        real = supervise._change_worktrees

        def dies_after(*args):
            real(*args)
            self.git("worktree", "lock", "--reason", "mine", str(self.worktree()))
            raise Crash()
        with mock.patch.object(supervise, "_change_worktrees", dies_after), self.assertRaises(Crash):
            self.launch(self.manifest(ONE))
        self.sessions = [write("a.txt")]
        self.assertEqual(self.resume(), codes.OK, self.printed)
        self.assertIn("locked mine", self.git("worktree", "list", "--porcelain"))

    def test_a_branch_somebody_else_made_is_never_taken_over(self):
        def ask(_):
            self.git("branch", "mine")  # after the check, before the start
            return "y"
        with self.assertRaises(runs.RunError):
            self.launch(self.manifest(ONE), branch="mine", yes=False, ask=ask)
        with self.assertRaisesRegex(runs.RunError, "cannot tell whether it made it"):
            self.resume()
        self.assertEqual((self.git("rev-parse", "mine"), self.prompts), (self.git("rev-parse", "HEAD"), []))

    def test_a_crash_before_the_worktree_of_a_branch_with_a_name_of_its_own_is_made(self):
        def dies_before(root, *args):
            raise Crash()
        with mock.patch.object(supervise, "_change_worktrees", dies_before), self.assertRaises(Crash):
            self.launch(self.manifest(ONE), branch="mine")
        self.assertEqual((self.record()["status"], self.git("rev-parse", "mine")),
                         ("creating", self.git("rev-parse", "HEAD")))
        self.sessions = [write("a.txt")]
        self.assertEqual(self.resume(), codes.OK, self.printed)
        self.assertEqual((self.completed(), self.record()["run_branch"]), (["t1"], "mine"))

    def test_a_lock_left_on_the_branch_that_is_still_to_be_made_is_for_a_person_to_remove(self):
        def dies_with_a_lock(root, *args):
            self.leave_lock(self.repo / ".git", "refs/heads/mine.lock")
            raise Crash()
        with mock.patch.object(supervise, "_change", dies_with_a_lock), self.assertRaises(Crash):
            self.launch(self.manifest(ONE), branch="mine")
        self.assertEqual(self.git("for-each-ref", "refs/heads/mine"), "")
        lock = self.repo / ".git" / "refs" / "heads" / "mine.lock"
        with self.assertRaisesRegex(runs.RunError, "delete that file and resume"):
            self.resume()
        self.assertTrue(lock.exists())  # however old it is: another git may hold it
        lock.unlink()
        self.sessions = [write("a.txt")]
        self.assertEqual(self.resume(), codes.OK, self.printed)
        self.assertEqual((self.completed(), self.record()["run_branch"]), (["t1"], "mine"))

    def test_a_branch_of_the_same_name_that_somebody_made_after_a_crash_is_not_taken_over(self):
        def dies_before(root, *args):
            raise Crash()
        with mock.patch.object(supervise, "_change_worktrees", dies_before), self.assertRaises(Crash):
            self.launch(self.manifest(ONE), branch="mine")
        self.git("branch", "-q", "-D", "mine")
        self.git("branch", "mine")  # at the same commit, so only its history tells them apart
        with self.assertRaisesRegex(runs.RunError, "cannot tell whether it made it"):
            self.resume()
        self.assertEqual(self.prompts, [])

    def test_a_crash_while_the_builder_works(self):
        def dies(worktree, **_):
            write("a.txt", "first\n")(worktree)
            raise Crash()
        self.sessions = [dies]
        with self.assertRaises(Crash):
            self.launch(self.manifest(ONE))
        self.assertEqual((self.statuses(), self.completed()), ({"t1": "in_progress"}, []))
        self.sessions = [write("a.txt", "second\n")]
        self.assertEqual(self.resume(), codes.OK, self.printed)
        self.assertEqual((self.parked(), self.completed()), (["first\n"], ["t1"]))

    def test_a_stop_right_after_staged_work_was_noted_does_not_lose_it(self):
        def session(worktree, **_):
            stages_and_deletes(self, worktree)
            return write("a.txt", "first\n")(worktree)

        real = engine.Engine._note_staged

        def dies(running):
            real(running)
            if "staged_trees" in running.run:
                raise Crash()  # before anything else is put on record
        self.sessions = [session]
        with mock.patch.object(engine.Engine, "_note_staged", dies), self.assertRaises(Crash):
            self.launch(self.manifest(ONE))
        self.assertEqual(len(self.record()["staged_trees"]), 1)
        self.sessions = [write("a.txt", "second\n")]
        self.assertEqual(self.resume(), codes.OK, self.printed)
        self.assertIn("staged\n", self.parked("staged.txt"))
        self.assertNotIn("staged_trees", self.record())
        self.assertEqual(self.show(self.head() + ":staged.txt"), "")

    def test_work_that_is_only_in_the_commit_or_only_staged_is_kept(self):
        def verify_dies(running, task, commit, before):
            (running.worktree / "a.txt").unlink()  # as a check might, right before the crash
            raise Crash()
        self.sessions = [write("a.txt", "first\n")]
        with mock.patch.object(engine.Engine, "_verify", verify_dies), self.assertRaises(Crash):
            self.launch(self.manifest(ONE))

        def stages_and_dies(worktree, **_):
            write("a.txt", "staged\n")(worktree)
            self.git("add", "a.txt", cwd=worktree)
            (Path(worktree) / "a.txt").unlink()
            raise Crash()
        self.sessions = [stages_and_dies]
        with self.assertRaises(Crash):
            self.resume()
        self.sessions = [write("a.txt", "last\n")]
        self.assertEqual(self.resume(), codes.OK, self.printed)
        self.assertEqual(set(self.parked()), {"first\n", "staged\n"})

    def leave_lock(self, folder, name):
        lock = Path(folder) / name
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_bytes(b"")
        os.utime(lock, (time.time() - 60, time.time() - 60))
        return lock

    def test_the_locks_of_a_killed_git_are_removed_and_no_others(self):
        others = []

        def dies(worktree, **_):
            write("a.txt", "first\n")(worktree)
            self.leave_lock(self.git("rev-parse", "--absolute-git-dir", cwd=worktree), "index.lock")
            shared = self.repo / ".git"
            self.leave_lock(shared, f"refs/heads/{self.record()['run_branch']}.lock")
            self.leave_lock(shared, f"refs/agentsitter/parked/{self.run_id()}/t1.lock")
            others.append(self.leave_lock(shared, "refs/heads/theirs.lock"))
            raise Crash()
        self.sessions = [dies]
        with self.assertRaises(Crash):
            self.launch(self.manifest(ONE))
        self.sessions = [write("a.txt", "second\n")]
        self.assertEqual(self.resume(), codes.OK, self.printed)
        self.assertEqual(self.parked(), ["first\n"])
        self.assertTrue(others[0].exists())

    def test_a_lock_that_is_removed_in_the_last_round_is_not_called_held(self):
        self.sessions = [write("a.txt")]
        self.launch(self.manifest(ONE))
        lock = self.leave_lock(self.git("rev-parse", "--absolute-git-dir", cwd=self.worktree()), "index.lock")
        made = lock.stat().st_mtime
        rounds = engine.STALE_LOCK_SECONDS * 2 + 2
        times = iter([made] * (rounds - 1) + [made + engine.STALE_LOCK_SECONDS + 1] * 9)
        self.engine.sleep = lambda _: None
        with mock.patch.object(engine.time, "time", lambda: next(times)):
            self.engine.clear_stale_locks()
        self.assertFalse(lock.exists())

    def test_an_approval_whose_acceptance_was_lost_is_not_taken_over(self):
        self.sessions = [write("a.txt", "first\n")]
        with mock.patch.object(engine.Engine, "_accept", side_effect=Crash()), self.assertRaises(Crash):
            self.launch(self.manifest(("t1", [], {"max_retries": 0})))
        self.resume()
        # The only attempt number is used up, so the work waits for a person.
        self.assertEqual((self.statuses(), self.completed()), ({"t1": "needs_review"}, []))
        self.assertIn("no attempt is left", self.task("t1")["reason"])
        self.assertEqual(self.parked(), ["first\n"])


class SignalTest(ResumeCase):
    def ends_in_order(self, name):
        number = getattr(signal, name, None)
        if number is None:
            self.skipTest(f"this system has no {name}")
        before = signal.getsignal(number)

        def interrupted(worktree, **_):
            write("a.txt", "first\n")(worktree)
            signal.raise_signal(number)
            return 1
        self.sessions = [interrupted]
        self.assertEqual(self.launch(self.manifest(ONE)), codes.RUN_INCOMPLETE)
        self.assertIs(signal.getsignal(number), before)
        self.assertEqual((self.record()["status"], self.statuses()), ("stopped", {"t1": "ready"}))
        self.assertIn(name, self.record()["status_reason"])
        self.assertTrue((self.root / self.run_id() / "report.md").is_file())
        self.assert_settled()
        self.assertEqual(self.parked(), ["first\n"])
        self.sessions = [write("a.txt", "second\n")]
        self.assertEqual(self.resume(), codes.OK, self.printed)

    def test_ctrl_c(self):
        self.ends_in_order("SIGINT")

    def test_sigterm(self):
        self.ends_in_order("SIGTERM")

    def test_ctrl_break(self):
        self.ends_in_order("SIGBREAK")

    def test_a_stop_during_a_review_does_not_wait_for_it_and_accepts_nothing(self):
        def answer(_):
            signal.raise_signal(signal.SIGINT)
            return APPROVE  # what a stopped advisor had written by then counts for nothing
        self.sessions, self.reviews = [write("a.txt")], [answer]
        self.launch(self.manifest(ONE))
        self.assertEqual((self.record()["status"], self.statuses(), self.completed()), ("stopped", {"t1": "ready"}, []))
        self.assertEqual(self.parked(), ["work\n"])
        # It is not on the ledger, and it still counts against the run's cap.
        self.assertEqual((self.worktree_state().records("consults"), self.record()["interrupted_consults"]), ([], 1))
        self.resume(max_consults=1)  # no session is scripted: one would fail
        self.assertIn("consult budget", self.record()["status_reason"])
        self.sessions = [write("a.txt")]
        self.assertEqual(self.resume(max_consults=2), codes.OK, self.printed)

    def test_a_stop_after_an_answer_is_on_record_does_not_undo_the_answer(self):
        self.sessions, self.reviews = [write("a.txt")], [ESCALATE]
        real = engine.Engine._check_commit_stands

        def stops(running, task, commit, before, who):
            real(running, task, commit, before, who)
            if who == "the advisor":
                signal.raise_signal(signal.SIGINT)
        with mock.patch.object(engine.Engine, "_check_commit_stands", stops):
            self.launch(self.manifest(ONE, ("t2", [], {})))
        self.assertEqual((self.record()["status"], self.statuses()), ("stopped", {"t1": "needs_review", "t2": "ready"}))
        self.assertIn("a person to decide", self.task("t1")["reason"])

    def test_an_answer_that_comes_together_with_a_stop_is_not_put_on_record(self):
        self.sessions, prepare = [write("a.txt")], self.prepare

        def ends_by_itself(running):
            prepare(running)
            scripted = running.run_process

            def process(*args, **options):
                result = scripted(*args, **options)
                if options.get("stderr_path"):
                    running.request_stop("stopped by a test")
                return result
            running.run_process = process
        self.prepare = ends_by_itself
        self.launch(self.manifest(ONE))
        self.assertEqual((self.statuses(), self.completed()), ({"t1": "ready"}, []))
        self.assertEqual((self.worktree_state().records("consults"), self.record()["interrupted_consults"]), ([], 1))

    def test_a_stop_ends_the_advisor_and_everything_it_started(self):
        """With the real wrapper, whose `timeout` puts the advisor in a process group of its own."""
        folder, pulse = self.tmp / "slow", self.tmp / "pulse"
        folder.mkdir()
        script = folder / "codex"
        script.write_bytes(b'#!/usr/bin/env bash\nfor i in $(seq 600); do printf x >> "$PULSE"; sleep 0.1; done\n')
        os.chmod(script, 0o755)
        self.env.update(PATH=str(folder) + os.pathsep + self.env["PATH"], PULSE=pulse.as_posix())
        self.real_advisor, self.sessions, prepare = True, [write("a.txt")], self.prepare

        def beats():
            return pulse.stat().st_size if pulse.exists() else 0

        def stops_when_it_works(running):
            prepare(running)

            def watch():
                for _ in range(600):
                    if beats() > 2:
                        break
                    time.sleep(0.05)
                running.request_stop("stopped by a test")
            threading.Thread(target=watch, daemon=True).start()
        self.prepare = stops_when_it_works
        self.launch(self.manifest(ONE))
        ended = beats()
        time.sleep(1)
        self.assertGreater(ended, 2)
        self.assertEqual(beats(), ended, "the advisor is still at work")
        self.assertEqual((self.record()["status"], self.statuses()), ("stopped", {"t1": "ready"}))
        self.assertEqual((self.worktree_state().records("consults"), self.record()["interrupted_consults"]), ([], 1))
        self.assertEqual(list((Path(self.worktree_state().root) / "receipts").glob("*")), [])

    def test_a_real_advisor_s_answer_is_read_without_its_error_output(self):
        folder = self.tmp / "talks"
        folder.mkdir()
        script = folder / "codex"
        script.write_bytes(b'#!/usr/bin/env bash\nwhile [ $# -gt 0 ]; do [ "$1" = -o ] && out="$2"; '
                           b'shift; done\nprintf "VERDICT: APPROVE\\n- Fine." > "$out"\n')
        os.chmod(script, 0o755)
        noise = folder / "noise"
        noise.write_bytes(b'echo "a warning" >&2\n')  # every bash says this first, as one with a bad locale does
        self.env.update(PATH=str(folder) + os.pathsep + self.env["PATH"], BASH_ENV=noise.as_posix())
        self.real_advisor, self.sessions = True, [write("a.txt")]
        self.assertEqual(self.launch(self.manifest(ONE)), codes.OK, self.printed)
        self.assertEqual(self.completed(), ["t1"])

    def test_the_lock_is_free_again_after_every_ending(self):
        self.sessions = [write("a.txt")]
        self.launch(self.manifest(ONE))
        with runs.lock(self.root):
            with self.assertRaisesRegex(runs.RunError, "another supervised run"):
                self.resume()
            with self.assertRaisesRegex(runs.RunError, "another supervised run"):
                supervise.cleanup(self.repo, self.env, self.run_id(), out=self.printed.append)
            with self.assertRaisesRegex(runs.RunError, "another supervised run"):
                self.launch(self.manifest(ONE))


class ApprovalTest(ResumeCase):
    COMMAND = "make release"
    on_windows_ci = {"test_a_blocked_command_waits_and_other_tasks_go_on",
                     "test_a_blocked_commit_is_replayed_exactly_and_its_approval_is_used_up",
                     "test_missing_expired_and_spent_approvals_are_reported_and_nothing_is_built"}

    def setUp(self):
        super().setUp()
        self.trust_a_key()
        self.override = {"rules": {"extra": [{"id": "make-release", "lane": 3, "pattern": r"\bmake\s+release\b"}]}}
        self.configure()

    def try_command(self, worktree):
        """What the agent hook does when the builder runs the command."""
        return enforce.check_command(self.COMMAND, worktree, self.cfg, self.env, self.worktree_state(), mode="hook",
                                     consume=True)

    def asks(self, name="a.txt", text="before\n"):
        def session(worktree, **_):
            write(name, text)(worktree)
            self.assertEqual(self.try_command(worktree).code, codes.APPROVAL_REQUIRED)
            return 0
        return session

    def runs_it(self, worktree, **_):
        self.assertEqual(self.try_command(worktree).code, codes.OK)
        return write("b.txt", "after\n")(worktree)

    def blocks_a_commit(self, name="a.txt"):
        """As when the pre-commit hook refuses the builder: the request is for the builder's tree and parent."""
        def session(worktree, **_):
            write(name)(worktree)
            gate.open_request(self.worktree_state(), {
                "kind": "git-commit", "repo": Path(worktree).as_posix(), "tree": "1" * 40, "parent": "2" * 40})
            return 0
        return session

    def sign(self, name="t1", **options):
        self.sign_ids(self.task(name)["request_ids"], **options)

    def sign_ids(self, request_ids, **options):
        for request_id in request_ids:
            gate.sign(self.worktree_state(), request_id, self.key, self.cfg, **options)

    def test_a_blocked_command_waits_and_other_tasks_go_on(self):
        self.sessions = [self.asks(), write("c.txt")]
        self.launch(self.manifest(ONE, ("t2", ["t1"], {}), ("t3", [], {})))
        self.assertEqual(self.statuses(), {"t1": "blocked_lane3", "t2": "skipped", "t3": "done"})
        self.assertEqual(self.completed(), ["t3"])
        pending = self.data()["pending_approvals"][0]
        self.assertTrue(pending["resumable"])
        self.assertIn(self.task("t1")["request_ids"][0], pending["requests"][0]["approve_command"])
        self.sign()
        self.sessions = [self.runs_it, write("d.txt")]
        self.assertEqual(self.resume(), codes.OK, self.printed)
        self.assertEqual(self.completed(), ["t1", "t2", "t3"])
        self.assertIn(self.COMMAND, self.prompts[2])
        # The earlier work was put back on top of what t3 had added since.
        self.assertEqual([self.show(f"{self.head()}:{name}") for name in ("a.txt", "b.txt")], ["before\n", "after\n"])

    def test_missing_expired_and_spent_approvals_are_reported_and_nothing_is_built(self):
        self.sessions = [self.asks()]
        self.launch(self.manifest(ONE))
        request_id = self.task("t1")["request_ids"][0]
        action = gate.load_request(self.worktree_state(), request_id)["action"]
        for prepare, word in ((lambda: None, "no signed approval"),
                              (lambda: self.sign(now=int(time.time()) - 5000), "expired"),
                              (lambda: (self.sign(), gate.verify(self.worktree_state(), action, self.cfg, self.env)),
                               "already used")):
            prepare()
            self.assertEqual(self.resume(), codes.RUN_INCOMPLETE)  # no session is scripted: one would fail
            self.assertEqual(self.statuses(), {"t1": "blocked_lane3"})
            self.assertIn(word, self.task("t1")["reason"])
            self.assertEqual(self.data()["pending_approvals"][0]["requests"][0]["id"], request_id)
        self.assertEqual(len(self.prompts), 1)

    def test_an_approved_command_that_was_not_run_leaves_the_task_open(self):
        self.sessions = [self.asks()]
        self.launch(self.manifest(ONE))
        self.sign()
        self.sessions = [write("b.txt")]
        self.resume()
        self.assertEqual(self.statuses(), {"t1": "needs_review"})
        self.assertIn("was not run", self.task("t1")["reason"])

    def test_a_blocked_commit_does_not_hide_that_the_approved_command_was_not_run(self):
        self.sessions = [self.asks()]
        self.launch(self.manifest(ONE))
        self.sign()
        self.sessions = [self.blocks_a_commit("b.txt")]
        self.resume()
        self.assertEqual(self.statuses(), {"t1": "needs_review"})
        self.assertIn("was not run", self.task("t1")["reason"])

    def test_work_that_was_only_partly_kept_is_not_offered_for_approval(self):
        def session(worktree, **_):
            (Path(worktree) / "inner").mkdir()
            self.git("init", "-q", cwd=Path(worktree) / "inner")
            return self.blocks_a_commit()(worktree)
        self.sessions = [session]
        self.launch(self.manifest(ONE))
        self.assertEqual(self.statuses(), {"t1": "needs_review"})
        self.assertIn("nested repository", self.task("t1")["reason"])

    def test_a_file_that_was_staged_and_then_deleted_is_kept_when_a_command_or_a_commit_is_blocked(self):
        for block in (self.asks, self.blocks_a_commit):
            with self.subTest(block=block.__name__):
                def session(worktree, **_):
                    stages_and_deletes(self, worktree)
                    return block()(worktree)
                self.sessions = [session]
                self.launch(self.manifest(ONE))
                entry = self.task("t1")
                # Approving would bring back the worktree's files only, so no approval is offered.
                self.assertEqual((entry["status"], self.completed()), ("needs_review", []), entry)
                self.assertIn("only bring back a part", entry["reason"])
                self.assertEqual(sorted(self.parked("staged.txt")), ["", "staged\n"])
                self.assertEqual(self.show(entry["parked_ref"] + ":staged.txt"), "")  # the record names the worktree's work
                self.assertNotEqual(self.show(entry["parked_ref"] + ":a.txt"), "")
                kept = [ref for ref in entry["reason"].split() if "/parked/" in ref]
                self.assertEqual([self.show(f"{ref}:staged.txt") for ref in kept], ["staged\n"])
                self.assertNotIn("staged_trees", self.record())
                self.assert_settled()

    def test_staged_work_that_git_no_longer_has_is_said_and_no_approval_is_asked_for(self):
        real = engine.Engine._staged_trees

        def pruned(running):
            running.run["staged_trees"] = ["0" * 39 + "1"]  # as after `git gc --prune=now` by a person
            return real(running)

        def session(worktree, **_):
            stages_and_deletes(self, worktree)
            return self.asks()(worktree)
        self.sessions = [session]
        with mock.patch.object(engine.Engine, "_staged_trees", pruned):
            self.launch(self.manifest(ONE))
        entry = self.task("t1")
        self.assertEqual(entry["status"], "needs_review", entry)
        self.assertIn("1 noted tree(s) of staged files are no longer in the repository", entry["reason"])
        self.assert_settled()

    def test_the_same_command_blocked_again_is_noticed(self):
        self.sessions = [self.asks()]
        self.launch(self.manifest(ONE))
        self.sign()

        def twice(worktree, **_):
            self.assertEqual(self.try_command(worktree).code, codes.OK)
            self.assertEqual(self.try_command(worktree).code, codes.APPROVAL_REQUIRED)
            return 0
        self.sessions = [twice]
        self.resume()
        self.assertEqual((self.statuses(), len(self.prompts)), ({"t1": "blocked_lane3"}, 2))

    def test_a_crash_before_the_approved_command_ran_keeps_the_approval_and_the_work(self):
        self.sessions = [self.asks()]
        self.launch(self.manifest(ONE))
        self.sign()

        def dies(worktree, **_):
            raise Crash()
        self.sessions = [dies]
        with self.assertRaises(Crash):
            self.resume()
        self.sessions = [self.runs_it]
        self.assertEqual(self.resume(), codes.OK, self.printed)
        self.assertIn("directory: ", self.prompts[-1])
        self.assertEqual([self.show(f"{self.head()}:{name}") for name in ("a.txt", "b.txt")], ["before\n", "after\n"])

    def test_a_crash_before_the_earlier_work_was_put_back_does_not_lose_it(self):
        self.sessions = [self.asks()]
        self.launch(self.manifest(ONE))
        self.sign()
        with mock.patch.object(engine.Engine, "_restore", side_effect=Crash()), self.assertRaises(Crash):
            self.resume()
        self.sessions = [self.runs_it]
        self.assertEqual(self.resume(), codes.OK, self.printed)
        self.assertEqual(self.show(f"{self.head()}:a.txt"), "before\n")

    def test_a_crash_in_the_middle_of_putting_it_back_does_not_spoil_it(self):
        self.sessions = [self.asks("README.md", "mine\n")]
        self.launch(self.manifest(ONE))
        self.sign()
        real = engine.Engine._git_raw

        def git(running, args, stdin=b""):
            if args[0] != "cherry-pick":
                return real(running, args, stdin)
            (running.worktree / "README.md").write_bytes(b"<<<<<<< half\n")
            raise Crash()
        with mock.patch.object(engine.Engine, "_git_raw", git), self.assertRaises(Crash):
            self.resume()
        self.sessions = [self.runs_it]
        self.assertEqual(self.resume(), codes.OK, self.printed)
        self.assertEqual(self.show(f"{self.head()}:README.md"), "mine\n")

    def test_an_approved_command_is_not_run_when_its_work_no_longer_applies(self):
        self.sessions = [self.asks("README.md", "mine\n"), write("README.md", "theirs\n")]
        self.launch(self.manifest(ONE, ("t2", [], {})))
        self.assertEqual(self.statuses(), {"t1": "blocked_lane3", "t2": "done"})
        self.sign()
        self.resume()  # no session is scripted: one would fail
        self.assertEqual(self.statuses(), {"t1": "needs_review", "t2": "done"})
        self.assertIn("no longer applies", self.task("t1")["reason"])
        self.assertEqual(self.parked("README.md"), ["mine\n"])
        self.assert_settled()

    def test_an_approval_signed_again_while_its_task_waited_is_the_one_that_counts(self):
        self.sessions = [self.asks()]
        self.launch(self.manifest(ONE))
        self.sign()
        with mock.patch.object(engine.Engine, "loop", side_effect=engine.Stopped("early")):
            self.resume()
        self.assertEqual(self.statuses(), {"t1": "ready"})
        self.sign_ids(self.task("t1")["resume"]["approvals"])
        self.sessions = [self.runs_it]
        self.assertEqual(self.resume(), codes.OK, self.printed)

    def test_one_approval_serves_one_of_two_tasks_that_want_the_same(self):
        self.sessions = [self.asks("a.txt"), self.asks("c.txt")]
        self.launch(self.manifest(ONE, ("t2", [], {})))
        self.assertEqual(self.task("t1")["request_ids"], self.task("t2")["request_ids"])
        self.sign()
        self.sessions = [self.runs_it]
        self.resume()
        self.assertEqual(self.statuses(), {"t1": "done", "t2": "blocked_lane3"})
        self.assertIn("another task uses this approval", self.task("t2")["reason"])
        self.sign("t2")
        self.sessions = [lambda worktree, **_: self.assertEqual(self.try_command(worktree).code, codes.OK) or 0]
        self.assertEqual(self.resume(), codes.OK, self.printed)

    def test_an_approval_that_ran_out_before_its_task_began_is_asked_for_again(self):
        self.sessions = [self.asks()]
        self.launch(self.manifest(ONE))
        self.sign()
        states = iter([(True, "", "marker"), (False, "approval has expired", "")])
        with mock.patch.object(engine.Engine, "approval_state", side_effect=lambda _: next(states)):
            self.resume()  # no session is scripted: one would fail
        self.assertEqual(self.statuses(), {"t1": "blocked_lane3"})
        self.assertIn("has expired", self.task("t1")["reason"])
        self.sign()
        self.sessions = [self.runs_it]
        self.assertEqual(self.resume(), codes.OK, self.printed)
        self.assertEqual(self.show(f"{self.head()}:a.txt"), "before\n")

    def test_a_crash_after_the_approved_command_ran_goes_to_a_person(self):
        self.sessions = [self.asks()]
        self.launch(self.manifest(ONE))
        self.sign()

        def dies(worktree, **_):
            self.runs_it(worktree)
            raise Crash()
        self.sessions = [dies]
        with self.assertRaises(Crash):
            self.resume()
        self.resume()  # no session is scripted: one would fail
        self.assertEqual((self.statuses(), self.completed()), ({"t1": "needs_review"}, []))
        self.assertIn("approved command had been started", self.task("t1")["reason"])
        self.assertEqual(self.parked("b.txt")[-1], "after\n")

    def test_a_used_approval_is_never_asked_for_again(self):
        self.sessions = [self.asks()]
        self.launch(self.manifest(ONE))
        self.sign()

        def runs_it_and_fails(worktree, **_):
            self.assertEqual(self.try_command(worktree).code, codes.OK)
            return 1  # with no change in the tree this counts as a failure of the infrastructure
        self.sessions = [runs_it_and_fails, write("b.txt")]
        self.assertEqual(self.resume(), codes.OK, self.printed)
        self.assertIn("Run each one exactly as written", self.prompts[1])
        self.assertNotIn("Run each one exactly as written", self.prompts[2])
        self.assertIn("Do not run them again", self.prompts[2])

    def test_an_approval_cannot_resume_an_edit_or_a_push(self):
        for action in ({"kind": "edit", "tool": "Write", "path": "/x"}, {"kind": "git-push", "updates": []},
                       {"kind": "command", "command": "x"}):
            def session(worktree, **_):
                write("a.txt")(worktree)
                gate.open_request(self.worktree_state(), action)
                return 0
            self.sessions = [session]
            self.launch(self.manifest(ONE))
            self.assertEqual((self.statuses(), self.completed()), ({"t1": "needs_review"}, []), action)
            self.assertEqual(self.parked(), ["work\n"])

    def test_a_blocked_commit_is_replayed_exactly_and_its_approval_is_used_up(self):
        self.sessions = [self.blocks_a_commit()]
        self.launch(self.manifest(ONE))
        action = gate.load_request(self.worktree_state(), self.task("t1")["request_ids"][0])["action"]
        self.assertEqual(action["parent"], self.record()["accepted_sha"])
        self.assertEqual(action["tree"], self.git("rev-parse", self.task("t1")["parked_ref"] + "^{tree}"))
        self.sign()
        self.assertEqual(self.resume(), codes.OK, self.printed)  # and no builder session was needed
        self.assertEqual((len(self.prompts), len(self.briefs), self.completed()), (1, 1, ["t1"]))
        self.assertEqual(self.git("rev-parse", self.head() + "^{tree}", self.head() + "^").split(),
                         [action["tree"], action["parent"]])
        self.assertEqual(gate.verify(self.worktree_state(), action, self.cfg, self.env).code, "spent")

    def test_a_used_commit_approval_is_not_asked_for_again_after_a_crash(self):
        self.sessions = [self.blocks_a_commit()]
        self.launch(self.manifest(("t1", [], {"verify": ["test -f b.txt"]})))
        self.sign()

        def dies(worktree, **_):
            raise Crash()
        self.sessions = [dies]  # the check fails first, which calls for this session
        with self.assertRaises(Crash):
            self.resume()
        self.sessions = [write("b.txt")]
        self.assertEqual(self.resume(), codes.OK, self.printed)

    def test_a_request_whose_parent_moved_is_replaced_and_never_loosened(self):
        self.sessions = [self.blocks_a_commit(), write("c.txt")]
        self.launch(self.manifest(ONE, ("t2", [], {})))
        self.assertEqual(self.statuses(), {"t1": "blocked_lane3", "t2": "done"})
        action = gate.load_request(self.worktree_state(), self.task("t1")["request_ids"][0])["action"]
        self.assertEqual(action["parent"], self.record()["accepted_sha"])  # after t2, not before it
        self.assertIn("new request", self.task("t1")["reason"])
        self.sign()
        self.assertEqual(self.resume(), codes.OK, self.printed)
        self.assertEqual(self.completed(), ["t1", "t2"])
        self.assertEqual([self.show(f"{self.head()}:{name}") for name in ("a.txt", "c.txt")], ["work\n", "work\n"])

    def test_what_one_task_left_out_does_not_count_against_another(self):
        def unborn(worktree, **_):
            (Path(worktree) / "inner").mkdir()
            self.git("init", "-q", cwd=Path(worktree) / "inner")
            return write("d.txt")(worktree)
        self.sessions = [self.blocks_a_commit(), write("c.txt"), unborn]
        self.launch(self.manifest(ONE, ("t2", [], {}), ("t3", [], {})))
        self.assertEqual(self.statuses(), {"t1": "blocked_lane3", "t2": "done", "t3": "needs_review"})
        self.assertIn("nested repository", self.task("t3")["reason"])
        self.assertIn("new request", self.task("t1")["reason"])

    def test_no_approval_is_asked_for_a_commit_that_has_nothing_left_in_it(self):
        self.sessions = [self.blocks_a_commit(), write("a.txt")]  # both make the same change
        self.launch(self.manifest(ONE, ("t2", [], {})))
        self.assertEqual(self.statuses(), {"t1": "needs_review", "t2": "done"})
        self.assertIn("nothing is left to commit", self.task("t1")["reason"])
        self.assert_settled()

    def test_an_approved_commit_that_another_task_made_needless_goes_to_a_person(self):
        def more(worktree, **_):
            write("b.txt")(worktree)
            return self.blocks_a_commit("a.txt")(worktree)
        self.sessions = [more, self.blocks_a_commit("a.txt")]
        self.launch(self.manifest(ONE, ("t2", [], {"allow_empty_diff": True})))
        self.sign("t1")
        self.sign("t2")
        self.resume()
        self.assertEqual(self.statuses(), {"t1": "done", "t2": "needs_review"})
        self.assertIn("nothing is left to commit", self.task("t2")["reason"])

    def test_of_two_approved_commits_the_second_needs_a_new_approval(self):
        self.sessions = [self.blocks_a_commit("a.txt"), self.blocks_a_commit("b.txt")]
        self.launch(self.manifest(ONE, ("t2", [], {})))
        self.sign("t1")
        self.sign("t2")
        old = self.task("t2")["request_ids"]
        self.resume()
        self.assertEqual(self.statuses(), {"t1": "done", "t2": "blocked_lane3"})
        self.assertNotEqual(self.task("t2")["request_ids"], old)
        self.sign("t2")
        self.assertEqual(self.resume(), codes.OK, self.printed)
        self.assertEqual(self.completed(), ["t1", "t2"])

    def test_a_blocked_commit_that_no_longer_applies_goes_to_a_person(self):
        self.sessions = [self.blocks_a_commit("a.txt"), write("a.txt", "other\n")]
        self.launch(self.manifest(ONE, ("t2", [], {})))
        self.assertEqual(self.statuses(), {"t1": "needs_review", "t2": "done"})
        self.assertEqual(self.parked(), ["work\n"])
        self.assert_settled()


class RetryTest(ResumeCase):
    on_windows_ci = {"test_attempts_that_were_never_reviewed_are_not_used_up"}

    def test_a_retry_starts_after_the_reviewed_attempts_and_keeps_both_works(self):
        self.sessions, self.reviews = [write("a.txt", "first\n"), write("a.txt", "x\n")], [ESCALATE, ESCALATE]
        self.launch(self.manifest(ONE))
        self.sessions = [write("a.txt", "first again\n")]
        self.resume()  # nothing is asked for, so nothing is tried
        self.assertEqual(len(self.prompts), 1)
        self.resume(retry=["t1"])
        self.assertEqual(self.task("t1")["review"]["decision"], f"supervise:{self.run_id()}:t1:2")
        self.assertEqual(set(self.parked()), {"first\n", "first again\n"})
        self.assertTrue(self.task("t1")["parked_ref"].endswith("/t1.2"))
        self.sessions, self.reviews = [write("a.txt", "third\n")], [APPROVE]
        self.assertEqual(self.resume(retry=["t1"]), codes.OK, self.printed)
        self.assertEqual(self.completed(), ["t1"])
        self.sessions = []

    def test_attempts_that_were_never_reviewed_are_not_used_up(self):
        self.sessions = [write("a.txt", str(n)) for n in range(3)]
        self.launch(self.manifest(("t1", [], {"verify": ["test -f b.txt"]})))
        self.assertEqual(self.task("t1")["retry_count"], 2)
        self.sessions = [write("b.txt")]
        self.assertEqual(self.resume(retry=["t1"]), codes.OK, self.printed)
        self.assertEqual((self.completed(), self.task("t1")["retry_count"]), (["t1"], 0))

    def test_no_retry_goes_past_the_limit_the_report_accepts(self):
        self.sessions, self.reviews = [write("a.txt", str(n)) for n in range(3)], [CHANGES] * 3
        self.launch(self.manifest(ONE))
        self.resume(retry=["t1"])
        self.assertEqual(len(self.prompts), 3)
        self.assertIn("no attempt is left", self.task("t1")["reason"])

    def test_only_a_task_that_ended_badly_can_be_retried(self):
        self.sessions = [write("a.txt")]
        self.launch(self.manifest(ONE))
        for name in ("t1", "other"):
            with self.assertRaisesRegex(runs.RunError, "--retry"):
                self.resume(retry=[name])


class ChangedByAPersonTest(ResumeCase):
    on_windows_ci = {"test_a_file_a_person_left_is_not_deleted", "test_cleanup_removes_only_the_worktree"}

    def setUp(self):
        super().setUp()
        self.sessions = [write("a.txt"), write("b.txt")]
        self.reviews = [APPROVE, ESCALATE]
        self.launch(self.manifest(ONE, ("t2", [], {})))

    def assert_halts(self, word):
        self.assertEqual(self.resume(retry=["t2"]), codes.RUN_INCOMPLETE)
        self.assertEqual(self.record()["status"], "halted")
        self.assertIn(word, self.record()["status_reason"])
        self.assertEqual(len(self.prompts), 2)

    def test_a_file_a_person_left_is_not_deleted(self):
        (self.worktree() / "note.txt").write_text("mine", encoding="utf-8")
        self.assert_halts("not clean")
        self.assertTrue((self.worktree() / "note.txt").exists())

    def test_a_commit_a_person_made_is_not_undone(self):
        self.git("commit", "-q", "--allow-empty", "-m", "mine", cwd=self.worktree())
        head = self.head()
        self.assert_halts("not at the last accepted commit")
        self.assertEqual(self.head(), head)

    def test_another_branch_in_the_worktree_is_not_reset(self):
        self.git("checkout", "-q", "-b", "mine", cwd=self.worktree())
        self.assert_halts("not on the run branch")

    def test_a_record_or_a_manifest_that_was_changed_is_refused(self):
        directory = self.root / self.run_id()
        record = (directory / runs.RUN_FILE).read_text(encoding="utf-8")
        for old, new in (('"retry_count": 0', '"retry_count": -1'), ('"done"', '"finished"'),
                         (self.record()["accepted_sha"], "HEAD"), ('"builder": "claude"', '"builder": "x"')):
            self.assertIn(old, record)
            (directory / runs.RUN_FILE).write_text(record.replace(old, new), encoding="utf-8")
            with self.assertRaises(runs.RunError, msg=new):
                self.resume()
        (directory / runs.RUN_FILE).write_text(record, encoding="utf-8")
        locked = directory / runs.LOCKED_MANIFEST
        locked.write_bytes(locked.read_bytes().replace(b"Work on t1", b"Work on t9"))
        with self.assertRaisesRegex(runs.RunError, "locked manifest"):
            self.resume()

    def test_cleanup_removes_only_the_worktree(self):
        worktree, run_id, head = self.worktree(), self.run_id(), self.head()
        refs = self.git("for-each-ref")
        kept = sorted(path.name for path in (self.root / run_id).rglob("*"))
        (worktree / "note.txt").write_text("mine", encoding="utf-8")
        with self.assertRaisesRegex(runs.RunError, "not committed"):
            supervise.cleanup(self.repo, self.env, run_id, out=self.printed.append)
        self.assertTrue((worktree / "note.txt").exists())
        (worktree / "note.txt").unlink()
        self.assertEqual(supervise.cleanup(self.repo, self.env, run_id, out=self.printed.append), codes.OK)
        self.assertFalse(worktree.exists())
        self.assertEqual((self.git("for-each-ref"), self.head()), (refs, head))
        self.assertEqual(sorted(path.name for path in (self.root / run_id).rglob("*")), kept)
        self.assertEqual(self.completed(), ["t1"])  # the report still works
        with self.assertRaisesRegex(runs.RunError, "cleaned up"):
            self.resume()

    def test_cleanup_keeps_a_worktree_that_is_on_something_else(self):
        self.git("checkout", "-q", "--detach", cwd=self.worktree())
        with self.assertRaisesRegex(runs.RunError, "nothing was removed"):
            supervise.cleanup(self.repo, self.env, self.run_id(), out=self.printed.append)
        self.assertTrue(self.worktree().exists())


class WindowsSampleTest(unittest.TestCase):
    def test_every_name_in_a_sample_is_a_test(self):
        from . import test_supervise
        for case in (CrashTest, ApprovalTest, RetryTest, ChangedByAPersonTest, test_supervise.RefuseTest,
                     test_supervise.InfrastructureTest):
            self.assertLessEqual(case.on_windows_ci, set(unittest.TestLoader().getTestCaseNames(case)), case)


if __name__ == "__main__":
    unittest.main()
