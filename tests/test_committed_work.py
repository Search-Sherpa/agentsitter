"""The review checkpoint sees work that was committed without a signature."""

import json
import os
import time
import unittest
from unittest import mock

from agentsitter import auto, consult, enforce, state

from . import helpers
from .test_autonomous_git import BLOCK, Fixture
from .test_owner_repositories import OwnerFixture


class CommittedWorkIsReviewedTest(Fixture):
    """A commit that needed no signature does not take its content out of the review checkpoint."""

    def big(self, name="big.py", lines=400):
        done = self.commit(name, "x = 1\n" * lines)
        self.assertEqual(done.returncode, 0, done.stderr)

    def checkpoint(self, base=None, **env):
        return enforce.checkpoint(self.repo, self.cfg, dict(self.env, **env), self.state, base=base)

    def records(self, name):
        return enforce.commit_records(self.repo, self.env).records(name)

    def at(self, folder):
        """The checkpoint of another worktree, with the state that worktree has."""
        return enforce.checkpoint(folder, self.cfg, self.env, state.for_project(folder, self.env))

    def verdict(self, outcome):
        """Put a verdict on record, as a consult on this change set would."""
        self.assertEqual(outcome.status, "consult-required", outcome)
        consult._receipt_path(self.state, outcome.decision).write_text("{}", encoding="utf-8")

    def test_the_same_work_needs_a_review_before_and_after_it_is_committed(self):
        self.feature()
        (self.repo / "big.py").write_bytes(b"x = 1\n" * 400)
        before = self.checkpoint()
        self.big()
        after = self.checkpoint()
        self.assertEqual((before.status, after.status), ("consult-required", "consult-required"))
        self.assertEqual(before.decision, after.decision, "a review before the commit counts after it")
        self.assertIn(f"1 unsigned commit(s) from {self.head()[:12]} on", after.message)
        payload = {"cwd": str(self.repo), "hook_event_name": "Stop"}
        self.assertEqual(self.cli("hook", "agent", stdin=json.dumps(payload)).returncode, BLOCK)

    def test_a_review_covers_the_commits_it_saw_and_later_ones_are_counted_from_there(self):
        self.feature()
        self.big()
        self.verdict(self.checkpoint())
        self.assertEqual([self.checkpoint().status for _ in range(2)], ["consulted", "routine"])
        self.commit("small.py")
        self.assertEqual(self.checkpoint().status, "routine")
        self.big("more.py")
        found = self.checkpoint()
        self.assertEqual(found.status, "consult-required")
        self.assertIn("2 unsigned commit(s)", found.message)
        self.assertIn("401 lines", found.message)

    def test_small_commits_add_up(self):
        self.feature()
        seen = []
        for number in range(4):
            self.big(f"part{number}.py", 100)
            seen.append(self.checkpoint().status)
        self.assertEqual(seen, ["routine", "routine", "routine", "consult-required"])

    def test_a_review_with_open_changes_or_a_failed_consult_does_not_close_the_commits(self):
        self.feature()
        self.big()
        (self.repo / "open.txt").write_text("x\n", encoding="utf-8")
        self.verdict(self.checkpoint())
        self.assertEqual(self.checkpoint().status, "consulted")
        self.assertEqual(self.records("reviewed-commits"), [])
        (self.repo / "open.txt").unlink()
        found = self.checkpoint()
        for _ in range(self.cfg["budget"]["per_decision"]):
            self.state.append("consults", {"decision": found.decision, "status": "failed"})
        self.assertEqual(self.checkpoint().status, "consult-fallback")
        self.assertEqual(self.records("reviewed-commits"), [])

    def test_only_unsigned_commits_of_this_history_count(self):
        self.feature("theirs")
        self.human_commit("theirs.py", "x = 1\n" * 400)
        self.assertEqual(self.checkpoint().status, "routine", "work the hook never let through is not the agent's")
        self.commit("small.py")
        self.assertEqual(self.checkpoint().status, "routine")
        self.big()
        self.assertIn("401 lines", self.checkpoint().message)
        self.plain("checkout", "-q", "main")
        self.assertEqual(self.checkpoint().status, "routine")
        self.plain("checkout", "-q", "theirs")
        self.assertEqual(self.checkpoint().status, "consult-required", "coming back to the branch brings it back")

    def test_what_a_merge_from_the_protected_branch_brings_in_is_not_counted(self):
        self.feature()
        self.commit("small.py")
        self.plain("checkout", "-q", "main")
        self.human_commit("upstream.py", "x = 1\n" * 900)
        self.plain("push", "-q", "--no-verify", "origin", "main")
        self.plain("checkout", "-q", "feat")
        self.plain("merge", "-q", "--no-verify", "-m", "merge main", "main")
        self.assertEqual(self.checkpoint().status, "routine")
        self.big()
        self.assertIn("401 lines", self.checkpoint().message)

    def test_work_that_is_in_the_protected_branch_is_settled(self):
        self.feature()
        self.big()
        self.plain("push", "-q", "--no-verify", "origin", "feat:main")
        self.plain("fetch", "-q", "origin")
        self.assertEqual(self.checkpoint().status, "routine")

    def test_a_supervised_run_reviews_its_own_commits(self):
        self.feature()
        self.big()
        self.assertEqual(self.checkpoint(AGENTSITTER_SUPERVISE_RUN="x").status, "routine")

    def test_every_kind_of_change_has_the_same_digest_before_and_after_the_commit(self):
        self.feature()
        for name in ("gone.txt", "kept.txt"):
            self.human_commit(name, "old\n" * 200)
        (self.repo / "gone.txt").unlink()
        (self.repo / "kept.txt").write_bytes(b"new\r\n" * 200)
        (self.repo / "name with space.txt").write_bytes(b"\0\1binary")
        before = self.checkpoint()
        self.plain("add", "-A")
        staged = self.checkpoint()
        self.assertEqual(self.git("commit", "-q", "-m", "all").returncode, 0)
        after = self.checkpoint()
        self.assertEqual([before.status, before.decision, before.decision], ["consult-required", staged.decision, after.decision])
        (self.repo / "kept.txt").write_bytes(b"other\n" * 200)
        self.assertNotEqual(self.checkpoint().decision, after.decision)

    def test_every_worktree_of_the_repository_sees_the_commit(self):
        self.feature()
        self.big()
        linked = self.repo / ".worktrees" / "next"
        self.plain("worktree", "add", "-q", "-b", "next", str(linked), "HEAD")
        self.assertEqual(self.at(linked).status, "consult-required")
        self.assertEqual(self.checkpoint().status, "consult-required", "the folder of the other worktree is no change here")
        (linked / "more.py").write_bytes(b"x = 1\n" * 400)
        helpers.git(linked, "add", "more.py")
        self.assertEqual(helpers.git(linked, "commit", "-q", "-m", "more", env=self.env, check=False).returncode, 0)
        self.plain("checkout", "-q", "-b", "back", "next")
        self.assertIn("2 unsigned commit(s)", self.checkpoint().message)

    def test_a_new_branch_with_a_protected_name_settles_nothing(self):
        self.plain("remote", "remove", "origin")
        self.feature()
        self.big()
        self.plain("branch", "master")
        self.assertEqual(self.checkpoint().status, "consult-required")

    def test_many_commits_start_before_the_first_of_them(self):
        self.feature()
        start, stream = self.head(), []
        for number in range(230):
            text = "x = 1\n" * (400 if number == 0 else 1)
            stream.append(f"commit refs/heads/feat\ncommitter A <a@example.invalid> {1700000000 + number} +0000\n"
                          f"data 1\nx\n" + (f"from {start}\n" if number == 0 else "")
                          + f"M 100644 inline f{number}.py\ndata {len(text)}\n{text}\n")
        helpers.subprocess.run(["git", "-C", str(self.repo), "fast-import", "--quiet", "--force"], input="".join(stream).encode(),
                               check=True)
        self.plain("reset", "-q", "--hard", "feat")
        kept = enforce.commit_records(self.repo, self.env)
        for line in self.plain("log", "--format=%P %T", f"{start}..HEAD").stdout.splitlines():
            parent, tree = line.split()
            kept.append("waived-commits", {"parent": parent, "tree": tree})
        found = self.checkpoint()
        self.assertIn("230 unsigned commit(s)", found.message)
        self.assertIn("230 files", found.message)
        self.assertIn("629 lines", found.message)

    def test_what_is_reviewed_or_a_person_s_own_stays_out_after_a_merge(self):
        self.feature()
        self.human_commit("theirs.py", "x = 1\n" * 400)
        self.big()
        self.verdict(self.checkpoint())
        self.assertEqual(self.checkpoint().status, "consulted")
        self.commit("small.py")
        self.plain("checkout", "-q", "main")
        self.human_commit("upstream.py", "x = 1\n" * 900)
        self.plain("push", "-q", "--no-verify", "origin", "main")
        self.plain("checkout", "-q", "feat")
        self.plain("merge", "-q", "--no-verify", "-m", "merge main", "main")
        self.assertEqual(self.checkpoint().status, "routine")

    def test_the_digest_follows_the_content_git_keeps_not_the_bytes_on_disk(self):
        self.feature()
        self.plain("config", "core.autocrlf", "true")
        self.commit("big.py", b"x = 1\r\n" * 400)
        before = self.checkpoint()
        (self.repo / "big.py").write_bytes(b"x = 1\n" * 400)
        self.assertEqual((before.status, self.checkpoint().decision), ("consult-required", before.decision))

    @unittest.skipIf(os.name == "nt", "Windows has no such file mode")
    def test_a_file_mode_counts_only_where_git_records_it(self):
        self.feature()
        path = self.repo / "run.sh"
        path.write_bytes(b"x\n" * 400)
        plain = self.checkpoint().decision
        path.chmod(0o755)
        self.assertNotEqual(self.checkpoint().decision, plain)
        self.plain("config", "core.filemode", "false")
        self.assertEqual(self.checkpoint().decision, plain)

    def test_the_mode_git_has_on_record_counts_where_it_ignores_the_one_on_disk(self):
        self.feature()
        self.plain("config", "core.filemode", "false")
        (self.repo / "run.sh").write_bytes(b"x\n" * 400)
        untracked = self.checkpoint()
        self.plain("add", "run.sh")
        staged = self.checkpoint()
        self.plain("update-index", "--chmod=+x", "run.sh")
        self.assertEqual((staged.status, staged.decision), ("consult-required", untracked.decision))
        self.assertNotEqual(self.checkpoint().decision, staged.decision)

    def test_a_review_on_one_branch_says_nothing_about_another(self):
        self.feature("one")
        self.big("first.py")
        self.plain("checkout", "-q", "-b", "two")
        (self.repo / "first.py").unlink()
        self.plain("add", "-A")
        self.big("second.py")
        self.verdict(self.checkpoint())
        self.assertEqual([self.checkpoint().status for _ in range(2)], ["consulted", "routine"])
        self.plain("checkout", "-q", "one")
        found = self.checkpoint()
        self.assertEqual(found.status, "consult-required", "the review on `two` never saw first.py")
        self.assertIn("400 lines", found.message)

    def test_a_path_changed_twice_goes_back_to_before_the_first_change(self):
        self.feature()
        self.human_commit("a.py", "old\n" * 10)
        self.commit("a.py", "new\n" * 390)
        self.commit("a.py", "new\n" * 391)
        found = self.checkpoint()
        self.assertEqual(found.status, "consult-required")
        self.assertIn("401 lines", found.message)

    def test_work_before_and_after_somebody_else_s_change_of_the_same_file_is_counted(self):
        self.feature()
        self.commit("shared.py", "x = 1\n")
        self.human_commit("shared.py", "x = 1\n" * 400)
        self.assertEqual(self.checkpoint().status, "routine")
        self.plain("rm", "-q", "shared.py")
        self.assertEqual(self.git("commit", "-q", "-m", "drop it").returncode, 0)
        found = self.checkpoint()
        self.assertEqual(found.status, "consult-required")
        self.assertIn("401 lines", found.message)
        self.verdict(found)
        self.assertEqual([self.checkpoint().status for _ in range(2)], ["consulted", "routine"])

    def test_a_path_that_was_a_file_and_then_a_folder_counts_as_both(self):
        self.feature()
        self.human_commit("thing", "x = 1\n" * 400)
        self.plain("rm", "-q", "thing")
        self.assertEqual(self.git("commit", "-q", "-m", "drop the file").returncode, 0)
        (self.repo / "thing").mkdir()
        self.human_commit("thing/inside", "x\n")
        self.human_commit("thing/kept", "x\n" * 50)
        self.plain("rm", "-q", "thing/inside")
        self.assertEqual(self.git("commit", "-q", "-m", "drop the other").returncode, 0)
        self.assertIn("401 lines", self.checkpoint().message)

    def test_a_folder_in_place_of_a_file_that_a_person_then_edits_hides_nothing(self):
        self.feature()
        self.human_commit("thing", "x = 1\n" * 400)
        self.plain("rm", "-q", "thing")
        self.assertEqual(self.git("commit", "-q", "-m", "drop the file").returncode, 0)
        (self.repo / "thing").mkdir()
        self.commit("thing/inside", "x\n")
        self.human_commit("thing/inside", "y\n")
        found = self.checkpoint()
        self.assertEqual(found.status, "consult-required")
        self.assertIn("401 lines", found.message)

    def test_a_file_replaced_by_a_folder_keeps_its_digest_when_it_is_committed(self):
        self.feature()
        self.human_commit("thing", "x = 1\n" * 400)
        (self.repo / "thing").unlink()
        (self.repo / "thing").mkdir()
        (self.repo / "thing" / "inside").write_bytes(b"x\n")
        before = self.checkpoint()
        self.plain("add", "-A")
        self.assertEqual(self.git("commit", "-q", "-m", "a folder now").returncode, 0)
        self.assertEqual((before.status, self.checkpoint().decision), ("consult-required", before.decision))

    def test_large_work_is_still_counted_when_a_person_then_touches_the_file(self):
        self.feature()
        self.big("shared.py")
        self.human_commit("shared.py", "y = 2\n" + "x = 1\n" * 400)
        self.commit("shared.py", "y = 3\n" + "x = 1\n" * 400)
        self.assertIn("402 lines", self.checkpoint().message)

    def test_deleting_what_a_merge_brought_in_is_counted(self):
        self.feature()
        self.commit("small.py")
        self.plain("checkout", "-q", "main")
        self.human_commit("upstream.py", "x = 1\n" * 900)
        self.plain("push", "-q", "--no-verify", "origin", "main")
        self.plain("checkout", "-q", "feat")
        self.plain("merge", "-q", "--no-verify", "-m", "merge main", "main")
        self.assertEqual(self.checkpoint().status, "routine")
        self.plain("rm", "-q", "upstream.py")
        self.assertEqual(self.git("commit", "-q", "-m", "drop it").returncode, 0)
        found = self.checkpoint()
        self.assertEqual(found.status, "consult-required")
        self.assertIn("901 lines", found.message)

    def test_auto_mode_still_counts_signed_commits_beside_a_reviewed_unsigned_one(self):
        self.feature()
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=None, ttl=1200)
        self.human_commit("signed.py", "x = 1\n" * 500)
        self.big()
        self.verdict(self.checkpoint())
        done = self.auto_stop()
        self.assertEqual(done.returncode, BLOCK, done.stderr)
        self.assertIn("900 lines", done.stderr)

    def test_auto_mode_counts_what_was_replaced_since_it_began(self):
        self.feature()
        self.big("a.py", 200)
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=None, ttl=1200)
        self.commit("a.py", "y = 2\n" * 200)
        self.assertEqual(self.checkpoint().status, "routine")
        done = self.auto_stop()
        self.assertEqual(done.returncode, BLOCK, done.stderr)
        self.assertIn("400 lines", done.stderr)

    def test_auto_mode_counts_what_was_undone_since_it_began_beside_reviewed_work(self):
        self.feature()
        self.commit("pyproject.toml", "x\n")
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=None, ttl=1200)
        self.plain("rm", "-q", "pyproject.toml")
        self.big()
        self.verdict(self.checkpoint())
        for _ in range(2):  # it does not pass by itself at the next stop either
            done = self.auto_stop()
            self.assertEqual(done.returncode, BLOCK, done.stderr)
            self.assertIn("sensitive paths: pyproject.toml", done.stderr)

    def test_auto_mode_counts_what_is_undone_when_nothing_else_is_done(self):
        self.feature()
        self.commit("pyproject.toml", "x\n")
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=None, ttl=1200)
        (self.repo / "pyproject.toml").unlink()
        done = self.auto_stop()
        self.assertEqual(done.returncode, BLOCK, done.stderr)
        self.assertIn("sensitive paths: pyproject.toml", done.stderr)

    def test_auto_mode_counts_what_is_undone_and_not_committed(self):
        self.feature()
        self.commit("pyproject.toml", "x\n")
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=None, ttl=1200)
        self.big()
        (self.repo / "pyproject.toml").unlink()
        self.verdict(self.checkpoint())
        done = self.auto_stop()
        self.assertEqual(done.returncode, BLOCK, done.stderr)
        self.assertIn("sensitive paths: pyproject.toml", done.stderr)

    def test_auto_mode_asks_once_for_a_review_of_signed_commits(self):
        self.feature()
        doc = auto.enable(self.state, self.cfg, self.repo, self.repo, plan=None, ttl=1200)
        self.human_commit("signed.py", "x = 1\n" * 500)

        def since():
            return enforce.checkpoint_since(self.repo, self.cfg, self.env, self.state, doc["start_head"])
        self.verdict(since())
        self.assertEqual(since().status, "consulted")
        self.commit("small.py")
        self.assertEqual(since().status, "routine")

    def test_auto_mode_counts_a_signed_change_of_a_file_that_was_reviewed_for_an_unsigned_one(self):
        self.feature()
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=None, ttl=1200)
        self.human_commit("shared.py", "x = 1\n" * 500)
        self.commit("shared.py", "x = 1\n" * 500 + "y = 2\n" * 400)
        self.verdict(self.checkpoint())
        done = self.auto_stop()
        self.assertEqual(done.returncode, BLOCK, done.stderr)
        self.assertIn("900 lines", done.stderr)

    def test_auto_mode_counts_what_a_merge_itself_adds_beside_reviewed_work(self):
        self.feature("side")
        self.commit("side.py", "x\n")
        self.plain("checkout", "-q", "-b", "feat", "main")
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=None, ttl=1200)
        self.big()
        self.plain("merge", "-q", "--no-commit", "--no-verify", "side")
        self.human_commit("pyproject.toml", "x\n")
        self.verdict(self.checkpoint())
        done = self.auto_stop()
        self.assertEqual(done.returncode, BLOCK, done.stderr)
        self.assertIn("sensitive paths: pyproject.toml", done.stderr)

    def test_auto_mode_adds_up_small_signed_commits(self):
        self.feature()
        doc = auto.enable(self.state, self.cfg, self.repo, self.repo, plan=None, ttl=1200)
        found = []
        for name in ("one.py", "two.py"):
            self.human_commit(name, "x = 1\n" * 200)
            found.append(enforce.checkpoint_since(self.repo, self.cfg, self.env, self.state, doc["start_head"]).status)
        self.assertEqual(found, ["routine", "consult-required"])

    def test_auto_mode_does_not_ask_again_for_a_small_commit_after_a_review(self):
        self.feature()
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=None, ttl=1200)
        self.big()
        self.verdict(self.checkpoint())
        self.assertEqual(self.auto_stop().returncode, 0)
        self.commit("small.py")
        done = self.auto_stop()
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_every_git_call_keeps_to_the_deadline(self):
        self.feature()
        self.big()
        seen, real = [], enforce.subprocess.run

        def spy(args, **options):
            seen.append((args, options.get("timeout")))
            return real(args, **options)
        start = self.plain("rev-parse", "main").stdout.strip()
        self.commit("small.py")
        self.cfg["changeset"]["max_lines"] = 9999
        with mock.patch.object(enforce.subprocess, "run", spy):
            enforce.checkpoint_since(self.repo, self.cfg, self.env, self.state, start, deadline=time.monotonic() + 9)
        self.assertGreater(len(seen), 16)
        self.assertEqual([args for args, timeout in seen if timeout is None or timeout > 9], [])

    def test_a_file_taken_out_of_git_is_not_the_same_as_a_changed_one(self):
        self.feature()
        self.human_commit("a.txt", "old\n" * 400)
        (self.repo / "a.txt").write_bytes(b"new\n" * 400)
        changed = self.checkpoint()
        self.plain("rm", "-q", "--cached", "a.txt")
        removed = self.checkpoint()
        self.assertEqual((changed.status, removed.status), ("consult-required", "consult-required"))
        self.assertNotEqual(changed.decision, removed.decision)

    def test_text_that_git_converts_is_counted_before_and_after_it_is_staged(self):
        self.feature()
        self.human_commit(".gitattributes", "*.ps1 text working-tree-encoding=UTF-16LE\n")
        (self.repo / "run.ps1").write_bytes(("x = 1\n" * 400).encode("utf-16-le"))
        before = self.checkpoint()
        self.plain("add", "run.ps1")
        self.assertEqual((before.status, self.checkpoint().decision), ("consult-required", before.decision))

    def test_work_that_is_only_staged_keeps_the_commits_open(self):
        self.feature()
        self.big()
        (self.repo / "staged.py").write_bytes(b"x\n")
        self.plain("add", "staged.py")
        (self.repo / "staged.py").unlink()
        self.verdict(self.checkpoint())
        self.assertEqual(self.checkpoint().status, "consulted")
        self.assertEqual(self.records("reviewed-commits"), [])

    def test_a_conflict_with_a_folder_in_the_way_can_be_read(self):
        self.feature("one")
        self.human_commit("thing", "a file\n")
        self.plain("checkout", "-q", "-b", "two", "main")
        (self.repo / "thing").mkdir()
        self.human_commit("thing/inside", "x\n")
        helpers.git(self.repo, "merge", "--no-verify", "one", check=False)
        self.assertIn(self.checkpoint().status, ("routine", "consult-required"))

    def test_a_damaged_record_fails_closed(self):
        self.feature()
        self.big()
        kept = enforce.commit_records(self.repo, self.env)
        with open(kept.root / "waived-commits.jsonl", "a", encoding="utf-8") as handle:
            handle.write('{"parent": ')
        with self.assertRaises(enforce.CheckpointError):
            self.checkpoint()

    def auto_stop(self):
        payload = {"cwd": str(self.repo), "hook_event_name": "Stop", "session_id": "s1", "stop_hook_active": False}
        return self.cli("hook", "agent", stdin=json.dumps(payload))

    def test_auto_mode_asks_for_one_review_of_the_commits_from_before_and_after_it_began(self):
        self.feature()
        self.big("before.py", 200)
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=None, ttl=1200)
        self.big("after.py", 400)
        found = self.checkpoint()
        self.assertIn(found.decision, self.auto_stop().stderr)
        self.verdict(found)
        done = self.auto_stop()
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_auto_mode_counts_what_was_cut_from_earlier_work_beside_reviewed_work(self):
        self.feature()
        self.big("a.py")
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=None, ttl=1200)
        self.commit("a.py", "y\n")
        self.big("b.py")
        self.verdict(self.checkpoint())
        done = self.auto_stop()
        self.assertEqual(done.returncode, BLOCK, done.stderr)
        self.assertIn("801 lines", done.stderr)

    def test_auto_mode_asks_about_signed_commits_with_the_one_block_it_has_before_it_lets_go(self):
        self.feature()
        doc = auto.enable(self.state, self.cfg, self.repo, self.repo, plan=None, ttl=1200)
        self.human_commit("pyproject.toml", "x\n")
        self.big()
        code, message = auto._release_or_final_checkpoint(
            self.repo, self.repo, self.cfg, self.env, self.state, doc, None, doc.get("session_id"), "max-nudges")
        self.assertEqual(code, BLOCK)
        self.assertIn("sensitive paths: pyproject.toml", message)
        self.assertEqual(self.checkpoint().status, "consult-required", "the rest is asked for at any later stop")

    def test_auto_mode_counts_earlier_commits_before_it_lets_go(self):
        self.feature()
        self.big("before.py", 200)
        doc = auto.enable(self.state, self.cfg, self.repo, self.repo, plan=None, ttl=1200)
        self.big("after.py", 200)
        code, message = auto._release_or_final_checkpoint(
            self.repo, self.repo, self.cfg, self.env, self.state, doc, None, doc.get("session_id"), "max-nudges")
        self.assertEqual(code, BLOCK)
        self.assertIn("2 unsigned commit(s)", message)

    def test_advisor_only_mode_advises_until_a_verdict_closes_the_commits(self):
        self.feature()
        self.big()
        self.cfg["mode"] = "advisor-only"
        found = self.checkpoint()
        self.assertEqual((found.status, found.code), ("advisor-only", 0))
        consult._receipt_path(self.state, found.decision).write_text("{}", encoding="utf-8")
        self.assertEqual([self.checkpoint().status for _ in range(2)], ["consulted", "routine"])

    def test_removing_what_a_person_put_back_does_not_cancel_out_with_adding_it(self):
        self.feature()
        self.big("same.py")
        self.plain("rm", "-q", "same.py")
        self.plain("commit", "-q", "--no-verify", "-m", "a person drops it")
        self.human_commit("same.py", "x = 1\n" * 400)
        self.plain("rm", "-q", "same.py")
        self.assertEqual(self.checkpoint().status, "consult-required", "before the commit")
        self.assertEqual(self.git("commit", "-q", "-m", "drop it").returncode, 0)
        self.assertEqual(self.checkpoint().status, "consult-required")

    def test_auto_mode_works_before_the_first_commit(self):
        self.plain("checkout", "-q", "--orphan", "feat")
        self.plain("rm", "-q", "-r", "-f", ".")
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=None, ttl=1200)
        (self.repo / "small.py").write_text("x\n", encoding="utf-8")
        done = self.auto_stop()
        self.assertEqual(done.returncode, 0, done.stderr)
        (self.repo / "big.py").write_text("x = 1\n" * 400, encoding="utf-8")
        before = self.auto_stop()
        self.assertEqual(before.returncode, BLOCK, before.stderr)
        self.assertIn("401 lines", before.stderr)
        self.plain("add", "-A")
        self.plain("commit", "-q", "--no-verify", "-m", "the first commit")
        after = self.auto_stop()
        self.assertEqual(after.returncode, BLOCK, after.stderr)
        self.assertIn("401 lines", after.stderr)

    def test_changes_on_two_branches_do_not_cancel_each_other_out(self):
        self.feature("one")
        self.big("same.py")
        self.plain("checkout", "-q", "-b", "two", "main")
        self.human_commit("other.py", "x\n")
        self.human_commit("same.py", "x = 1\n" * 400)
        self.plain("rm", "-q", "same.py")
        self.assertEqual(self.git("commit", "-q", "-m", "drop it").returncode, 0)
        self.plain("checkout", "-q", "one")
        self.plain("merge", "-q", "--no-commit", "--no-ff", "two")
        self.plain("commit", "-q", "--no-verify", "-m", "merge two")
        self.assertTrue((self.repo / "same.py").exists())
        self.assertEqual(self.checkpoint().status, "consult-required")

    def test_a_history_that_cannot_be_read_fails_closed(self):
        self.feature()
        self.big()
        with mock.patch.object(enforce.gitscan, "Git", side_effect=enforce.gitscan.ScanError("no git")):
            with self.assertRaises(enforce.CheckpointError):
                self.checkpoint()


class MergeCommitsAreReviewedTest(OwnerFixture):
    """In owner mode a merge of the default branch needs no signature. What main brings in was accepted
    there; what the agent makes of it was not."""

    BIG = "x = 1\n" * 400

    def checkpoint(self):
        return enforce.checkpoint(self.repo, self.cfg, self.env, self.state)

    def start_merge(self, *options):
        return self.git("merge", "--no-commit", "--no-ff", *options, "origin/main")

    def conclude(self):
        self.plain("add", "-A")
        done = self.git("commit", "-q", "-m", "merge main")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(" ", self.plain("log", "-1", "--format=%P").stdout.strip(), "not a merge commit")

    def assertCounts(self, lines):
        found = self.checkpoint()
        self.assertEqual(found.status, "consult-required", found)
        self.assertIn(f"{lines} lines changed", found.message)
        return found

    def test_work_added_while_a_merge_is_concluded_is_counted_and_what_main_brought_in_is_not(self):
        self.feature()
        self.advance_main(data="main\n" * 900)
        self.start_merge()
        (self.repo / "big.py").write_text(self.BIG, encoding="utf-8")
        self.conclude()
        self.assertEqual(self.assertCounts(400).changes[0][0], "big.py")

    def test_a_merge_that_changes_nothing_by_hand_is_routine(self):
        for by_hand in (False, True):
            with self.subTest(by_hand=by_hand):
                self.plain("checkout", "-q", "-B", "feat", "main")
                self.assertEqual(self.commit(f"small{by_hand}.py").returncode, 0)
                self.advance_main(f"up{by_hand}.txt", "main\n" * 900)
                if by_hand:
                    self.start_merge()
                    self.conclude()
                else:
                    done = self.git("merge", "-q", "--no-ff", "-m", "merge main", "origin/main")
                    self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(self.checkpoint().status, "routine")

    def test_a_file_that_git_merges_from_both_sides_is_not_counted(self):
        body = [f"line {n}\n" for n in range(900)]
        self.advance_main("both.txt", "".join(body))
        self.feature()
        self.assertEqual(self.commit("both.txt", "".join(body[:-1] + ["mine\n"])).returncode, 0)
        self.advance_main("both.txt", "".join(["theirs\n"] * 400 + body[400:]))
        self.start_merge()
        self.conclude()
        self.assertEqual(self.checkpoint().status, "routine")

    def test_resolving_a_conflict_counts_only_the_resolution(self):
        for resolution, status in (("both\n", "routine"), ("both\n" + self.BIG, "consult-required")):
            with self.subTest(status=status):
                self.plain("checkout", "-q", "-B", "feat", "main")
                self.assertEqual(self.commit("shared.txt", f"mine {status}\n").returncode, 0)
                self.advance_main("shared.txt", f"theirs {status}\n")
                self.advance_main(f"up{status}.txt", "main\n" * 900)
                self.assertEqual(self.start_merge().returncode, 1, "expected a conflict")
                (self.repo / "shared.txt").write_text(resolution, encoding="utf-8")
                self.conclude()
                self.assertEqual(self.checkpoint().status, status)

    def test_a_merge_that_throws_away_what_main_brought_in_is_counted(self):
        self.feature()
        self.advance_main(data="main\n" * 900)
        done = self.git("merge", "-q", "--no-ff", "-s", "ours", "-m", "merge main", "origin/main")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertCounts(900)

    def test_work_before_and_inside_the_merge_adds_up_and_one_review_covers_both(self):
        self.feature()
        self.assertEqual(self.commit("big.py", "x = 1\n" * 200).returncode, 0)
        self.advance_main()
        self.start_merge()
        (self.repo / "big.py").write_text(self.BIG, encoding="utf-8")
        self.conclude()
        found = self.assertCounts(400)
        self.assertIn("2 unsigned commit(s)", found.message)
        self.assertNotIn("then", dict(found.changes)["big.py"], "one change, from before the first commit to now")
        consult._receipt_path(self.state, found.decision).write_text("{}", encoding="utf-8")
        self.assertEqual([self.checkpoint().status for _ in range(2)], ["consulted", "routine"])

    def test_keeping_a_file_that_main_deleted_is_counted(self):
        self.advance_main("pyproject.toml", "x\n")
        self.feature()
        self.human_commit("pyproject.toml", "y\n")
        self.plain("checkout", "-q", "main")
        self.plain("rm", "-q", "pyproject.toml")
        self.advance_main()
        self.plain("checkout", "-q", "feat")
        self.assertEqual(self.start_merge().returncode, 1, "expected a conflict")
        self.conclude()
        self.assertIn("sensitive paths: pyproject.toml", self.checkpoint().message)

    def test_keeping_one_side_of_a_binary_conflict_is_counted(self):
        self.feature()
        self.human_commit("pyproject.toml", "mine\0\n")
        self.advance_main("pyproject.toml", "theirs\0\n")
        self.assertEqual(self.start_merge().returncode, 1, "expected a conflict")
        self.conclude()
        self.assertIn("sensitive paths: pyproject.toml", self.checkpoint().message)

    def test_keeping_and_editing_a_file_that_main_deleted_counts_all_of_it(self):
        self.advance_main("kept.py", "old\n")
        self.feature()
        self.human_commit("kept.py", self.BIG)
        self.plain("checkout", "-q", "main")
        self.plain("rm", "-q", "kept.py")
        self.advance_main()
        self.plain("checkout", "-q", "feat")
        self.assertEqual(self.start_merge().returncode, 1, "expected a conflict")
        (self.repo / "kept.py").write_text(self.BIG + "y = 2\n", encoding="utf-8")
        self.conclude()
        self.assertEqual(self.checkpoint().status, "consult-required")

    def test_keeping_a_folder_in_place_of_a_file_from_main_names_that_file(self):
        self.feature()
        (self.repo / "pyproject.toml").mkdir()
        self.human_commit("pyproject.toml/notes", "x\n")
        self.plain("checkout", "-q", "main")
        self.advance_main("pyproject.toml", "x\n")
        self.plain("checkout", "-q", "feat")
        self.assertEqual(self.start_merge().returncode, 1, "expected a conflict")
        for left in self.repo.glob("pyproject.toml~*"):
            left.unlink()
        self.conclude()
        self.assertTrue((self.repo / "pyproject.toml" / "notes").exists())
        self.assertRegex(self.checkpoint().message, r"sensitive paths: pyproject\.toml(,|\))")

    def test_dropping_what_main_added_counts_beside_equal_work_that_a_person_had_removed(self):
        self.feature()
        self.assertEqual(self.commit("pyproject.toml", "x\n").returncode, 0)
        self.plain("rm", "-q", "pyproject.toml")
        self.plain("commit", "-q", "--no-verify", "-m", "a person drops it")
        self.advance_main("pyproject.toml", "x\n")
        self.start_merge()
        self.plain("rm", "-q", "-f", "pyproject.toml")
        self.conclude()
        self.assertIn("sensitive paths: pyproject.toml", self.checkpoint().message)

    def test_a_file_that_git_does_not_merge_by_lines_is_compared_with_both_sides(self):
        self.advance_main(".gitattributes", "data.lock -merge\n")
        self.advance_main("data.lock", "start\n")
        self.feature()
        self.human_commit("data.lock", "start\nmine\n")
        self.advance_main("data.lock", "start\n" + "theirs\n" * 400)
        self.assertEqual(self.start_merge().returncode, 1, "expected a conflict")
        (self.repo / "data.lock").write_bytes(b"start\nmine\nmore\n")
        self.conclude()
        self.assertEqual(self.checkpoint().status, "consult-required")

    def test_removing_again_what_main_removed_and_put_back_counts(self):
        self.advance_main("pyproject.toml", "x\n")
        self.feature()
        self.plain("rm", "-q", "pyproject.toml")
        self.plain("commit", "-q", "--no-verify", "-m", "a person drops it")
        self.assertEqual(self.commit("pyproject.toml", "x\n").returncode, 0)
        for change in ("drop", "restore"):
            self.plain("checkout", "-q", "main")
            if change == "drop":
                self.plain("rm", "-q", "pyproject.toml")
                self.plain("commit", "-q", "--no-verify", "-m", "main drops it")
            self.advance_main(*(("m.txt", "m\n") if change == "drop" else ("pyproject.toml", "x\n")))
            self.plain("checkout", "-q", "feat")
            done = self.git("merge", "-q", "--no-ff", "-m", "merge main", "origin/main")
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertEqual((self.repo / "pyproject.toml").exists(), change == "restore")
        self.plain("rm", "-q", "pyproject.toml")
        self.assertEqual(self.git("commit", "-q", "-m", "drop it again").returncode, 0)
        self.assertIn("sensitive paths: pyproject.toml", self.checkpoint().message)

    def test_when_git_cannot_redo_the_merge_all_of_it_is_counted(self):
        for strategy in ((), ("-s", "ours")):  # one keeps what main brought in, the other drops it
            with self.subTest(strategy=strategy):
                self.plain("checkout", "-q", "-B", "feat", "main")
                self.advance_main(f"up{len(strategy)}.txt", "main\n" * 900)
                self.start_merge(*strategy)
                self.conclude()
                self.without_merge_tree()

    def without_merge_tree(self):
        real = enforce._git

        def old_git(root, *args, **options):  # git before 2.38 has no `merge-tree --write-tree`
            return real(root, *(("merge-tree", "--no-such-option") if args[0] == "merge-tree" else args), **options)
        with mock.patch.object(enforce, "_git", old_git):
            self.assertCounts(900)


del Fixture, OwnerFixture  # so that they are not collected here again

if __name__ == "__main__":
    unittest.main()
