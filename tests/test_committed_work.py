"""The review checkpoint sees work that was committed without a signature."""

import json
import unittest
from unittest import mock

from agentsitter import consult, enforce

from .test_autonomous_git import BLOCK, Fixture


class CommittedWorkIsReviewedTest(Fixture):
    """A commit that needed no signature does not take its content out of the review checkpoint."""

    def big(self, name="big.py", lines=400):
        done = self.commit(name, "x = 1\n" * lines)
        self.assertEqual(done.returncode, 0, done.stderr)

    def checkpoint(self, base=None, **env):
        return enforce.checkpoint(self.repo, self.cfg, dict(self.env, **env), self.state, base=base)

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
        self.assertIn("1 unsigned commit(s) since", after.message)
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
        self.assertEqual(self.state.records("reviewed-commits"), [])
        (self.repo / "open.txt").unlink()
        found = self.checkpoint()
        for _ in range(self.cfg["budget"]["per_decision"]):
            self.state.append("consults", {"decision": found.decision, "status": "failed"})
        self.assertEqual(self.checkpoint().status, "consult-fallback")
        self.assertEqual(self.state.records("reviewed-commits"), [])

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

    def test_a_history_that_cannot_be_read_fails_closed(self):
        self.feature()
        self.big()
        with mock.patch.object(enforce.gitscan, "Git", side_effect=enforce.gitscan.ScanError("no git")):
            with self.assertRaises(enforce.CheckpointError):
                self.checkpoint()


del Fixture  # so that it is not collected here again

if __name__ == "__main__":
    unittest.main()
