"""The guards a supervised run relies on: who may start one, and the scan of its commits."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentsitter import codes, config, enforce, gitscan, lanes, state

from . import helpers

LIMIT = 1000
TOKEN = "gh" + "p_" + "A1b2C3d4E5" * 4  # assembled, so this file holds nothing a scanner would stop


class SuperviseRuleTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.env = helpers.base_env(self.tmp)

    def test_every_form_is_for_the_terminal_only_and_opens_no_request(self):
        st = state.for_project(self.tmp, self.env)
        for command in ("agentsitter supervise --manifest tasks.json", "agentsitter supervise --dry-run --manifest t",
                        "agentsitter.exe supervise --resume 261201010101-aaaa", "agentsitter supervise",
                        "python -m agentsitter supervise --cleanup x", "cd x && agentsitter  supervise --yes",
                        'bash -c "agentsitter supervise --resume x"', "/usr/local/bin/agentsitter supervise",
                        "nohup agentsitter supervise --manifest t &", "AGENTSITTER SUPERVISE"):
            found = lanes.classify(command, self.tmp, config.defaults(), env=self.env)
            self.assertIn(("governance-supervise", 3, True),
                          [(m.rule_id, m.lane, m.terminal_only) for m in found.matches], command)
            for mode in ("run", "hook"):
                outcome = enforce.check_command(command, self.tmp, config.defaults(), self.env, st, mode=mode)
                self.assertEqual((outcome.code, outcome.status, outcome.request_id),
                                 (codes.APPROVE_REFUSED, "terminal-only", ""), command)
        self.assertEqual(list(st.approvals.iterdir()), [])

    def test_the_entry_point_module_and_file_are_the_same_program(self):
        rules = {"approve 0123abcd": "self-approval", "auto on --ttl 60": "governance-auto",
                 "supervise --manifest t": "governance-supervise"}
        for start in ("python -m agentsitter.__main__", "python3 -I -m agentsitter.__main__", 'python -m "agentsitter.__main__"',
                      "python agentsitter/__main__.py", "python ./agentsitter/__main__.py",
                      r"python.exe .\agentsitter\__main__.py", 'python "/opt/my tools/agentsitter/__main__.py"',
                      "python ./agentsitter", 'python "/opt/my tools/agentsitter/"', "python -magentsitter",
                      "python -I -magentsitter.__main__", "py -m babysitter.__main__", "python -m agent_babysitter.__main__"):
            for words, rule in rules.items():
                with self.subTest(start=start, words=words):
                    found = lanes.classify(f"{start} {words}", self.tmp, config.defaults(), env=self.env)
                    self.assertIn((rule, True), [(m.rule_id, m.terminal_only) for m in found.matches])
        for command in ("python -m agentsitter.__main__ status", "python agentsitter/__main__.py auto status",
                        "python other/__main__.py approve x", "python my_agentsitter/__main__.py approve x",
                        "ls agentsitter/__main__.py auto.py supervise.py", "ls agentsitter supervise-notes.md", "python -m agentsitter.__main__x supervise"):
            self.assertEqual(lanes.classify(command, self.tmp, config.defaults(), env=self.env).lane, 1, command)
        for start in ("python -m agentsitter.__main__", "python3 -I -m agentsitter", "py -m agentsitter", "agentsitter",
                      "python agentsitter/__main__.py", '"/opt/python3" -m "agentsitter.__main__"'):
            wrapped = enforce.check_command(start + " run -- npm publish", self.tmp, config.defaults(), self.env,
                                            state.for_project(self.tmp, self.env), mode="hook")
            self.assertIn("without the `agentsitter run --` wrapper", wrapped.message, start)

    def test_other_commands_are_left_alone(self):
        for command in ("agentsitter report", "agentsitter status", "agentsitter requests", "agentsitter supervised",
                        "python -m unittest tests.test_supervise", "cat agentsitter_supervise.md"):
            found = lanes.classify(command, self.tmp, config.defaults(), env=self.env)
            self.assertNotIn("governance-supervise", [m.rule_id for m in found.matches], command)


class CommitRangeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = helpers.make_repo(Path(tmp.name) / "repo")
        self.base = self.head()
        self.git = gitscan.Git(cwd=self.repo)

    def head(self):
        return helpers.git(self.repo, "rev-parse", "HEAD").stdout.strip()

    def commit(self, name="work.txt", text="fine\n"):
        path = self.repo / name
        if text is None:
            path.unlink()
        else:
            path.write_text(text, encoding="utf-8")
        helpers.git(self.repo, "add", "-A")
        helpers.git(self.repo, "commit", "-q", "-m", "work")
        return self.head()

    def scan(self, base=None, head=None):
        return gitscan.scan_commit_range(self.git, base or self.base, head or self.head(), LIMIT)

    def test_clean_work_has_no_findings_and_no_remote_is_asked(self):
        self.commit()
        with mock.patch.object(gitscan, "destination_commits", side_effect=AssertionError("asked a remote")):
            self.assertEqual(self.scan(), [])

    def test_a_secret_a_name_and_a_size_are_found(self):
        self.commit("a.txt", f"x = {TOKEN}\n")
        self.commit(".env", "A=1\n")
        self.commit("big.txt", "y" * (LIMIT + 1))
        found = "\n".join(self.scan())
        for label in ("GitHub token: a.txt", "environment file: .env", f"file over {LIMIT} bytes"):
            self.assertIn(label, found)
        self.assertNotIn(TOKEN, found)

    def test_a_secret_removed_by_a_later_commit_is_still_found(self):
        self.commit("a.txt", TOKEN)
        self.commit("a.txt", None)
        self.assertEqual(len(self.scan()), 1)

    def test_what_came_before_the_range_is_not_scanned(self):
        base = self.commit("a.txt", TOKEN)
        self.commit("b.txt")
        self.assertEqual(self.scan(base=base), [])

    def test_a_range_that_cannot_be_read_whole_is_an_error_not_a_clean_scan(self):
        head = self.commit()
        helpers.git(self.repo, "checkout", "-q", "-b", "other", self.base)
        other = self.commit("other.txt")
        for base, tip in ((head, head), (head, other), (head, self.base), ("0" * 40, head), ("HEAD", head),
                          (self.base, "HEAD"), (self.base, "f" * 40), (self.base, None), (self.base[:12], head)):
            with self.assertRaises(gitscan.ScanError, msg=(base, tip)):
                gitscan.scan_commit_range(self.git, base, tip, LIMIT)

    def test_it_reads_the_directory_it_was_given(self):
        head = self.commit("a.txt", TOKEN)
        with self.assertRaises(gitscan.ScanError):
            gitscan.scan_commit_range(gitscan.Git(cwd=self.repo.parent), self.base, head, LIMIT)
        self.assertEqual(len(self.scan(head=head)), 1)


if __name__ == "__main__":
    unittest.main()
