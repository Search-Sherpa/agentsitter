"""Before a supervised run starts: who may start it, what is checked, and what is shown."""

import json
import os
import unittest
from pathlib import Path
from unittest import mock

from agentsitter import codes, lanes, preflight, runs, supervise

from . import helpers
from .supervised import Supervised, write

ONE = ("t1", [], {})


class LaunchTest(Supervised):
    def everything(self):
        """Every file and ref that a launch could make."""
        files = sorted(str(path) for path in self.tmp.rglob("*") if path.name != "tasks.json")
        return files, self.git("for-each-ref"), self.git("worktree", "list")

    def refused(self, word, plan=None, **options):
        plan = plan or self.manifest(ONE)
        before = self.everything()
        with self.assertRaises(runs.RunError) as caught:
            self.launch(plan, **options)
        self.assertIn(word, str(caught.exception))
        self.assertEqual(self.everything(), before)

    def test_a_dry_run_and_a_no_create_nothing(self):
        plan, before = self.manifest(ONE), self.everything()
        self.assertEqual(self.launch(plan, dry_run=True), codes.OK)
        for answer in ("", "n", "yes", "Y e s"):
            self.assertEqual(self.launch(plan, yes=False, ask=lambda _: answer), codes.APPROVE_REFUSED)
        self.assertEqual(self.launch(plan, yes=False, ask=mock.Mock(side_effect=EOFError)), codes.APPROVE_REFUSED)
        self.assertEqual(self.everything(), before)
        self.sessions = [write("a.txt")]
        self.assertEqual(self.launch(plan, yes=False, ask=lambda _: "Y"), codes.OK)

    def test_the_preview_shows_what_a_person_decides_on(self):
        plan = self.manifest(("t1", [], {"verify": ["true", "echo \u202e hidden"]}), ("t2", [], {"seat": "ux"}))
        self.override = {"advisors": {"gemini": {"model": "gemini-test-model"}}}
        self.configure()
        self.launch(plan, dry_run=True, max_hours=2.5, max_consults=7)
        text = "\n".join(self.printed)
        for part in ('"true"', '"echo \\u202e hidden"', "2.5 hours, 7 consults", "code by codex, ux by gemini",
                     "agent hook: found in", "claude: ", "agentsitter/run-", "trees"):
            self.assertIn(part, text)
        self.assertTrue(text.isascii())

    def test_commit_signing_is_warned_about(self):
        for value, warned in (("false", False), ("true", True)):
            self.git("config", "commit.gpgsign", value)
            self.printed.clear()
            self.launch(self.manifest(ONE), dry_run=True)
            self.assertEqual("commit.gpgsign is on" in "\n".join(self.printed), warned)

    def test_every_check_refuses_before_anything_is_made(self):
        self.refused("lane 3", self.manifest(("t1", [], {"verify": ["git push origin x"]})))
        self.refused("a device", self.manifest(("aux", [], {})))
        self.refused("does not name a commit", base="no-such")
        self.refused("dash", base="--all")
        for branch, word in (("main", "protected"), ("MASTER", "protected"), ("a b", "not a branch name"),
                             ("refs/heads/x", "not a branch name"), ("-x", "not a branch name")):
            self.refused(word, branch=branch)
        self.git("branch", "taken")
        self.refused("exists already", branch="taken")
        self.refused("overlaps the repository", worktree_root=str(self.repo / "inside"))
        self.refused("overlaps the repository", worktree_root=str(self.tmp))
        self.refused("overlaps the state directory", worktree_root=str(self.tmp / "state" / "x"))
        self.refused("overlaps the config directory", worktree_root=str(self.tmp / "etc"))
        self.refused("overlaps the agentsitter package", worktree_root=str(lanes.PACKAGE_DIR / "x"))
        self.refused("supervise.builders.grok is not configured", builder="grok")
        with mock.patch.dict(self.env, GIT_DIR=str(self.repo / ".git")):
            self.refused("GIT_DIR is set")
        with mock.patch.dict(self.env, GIT_INDEX_FILE=""):  # set to nothing is set, as for owner mode
            self.refused("GIT_INDEX_FILE is set")

    def test_a_remote_s_default_branch_is_protected_too(self):
        self.git("update-ref", "refs/remotes/origin/trunk", "HEAD")
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
        self.refused("protected", branch="trunk")

    def test_the_hooks_must_be_ours_and_current(self):
        hook = self.repo / ".git" / "hooks" / "pre-commit"
        text = hook.read_bytes()
        hook.write_bytes(text + b"# more\n")
        self.refused("pre-commit")
        hook.unlink()
        self.refused("pre-commit")
        hook.write_bytes(text)
        os.chmod(hook, 0o755)
        self.assertEqual(self.launch(self.manifest(ONE), dry_run=True), codes.OK)

    def test_the_feature_branch_setting_must_be_on(self):
        self.cfg["git"]["autonomous_feature_branch"] = False
        self.refused("autonomous_feature_branch is off")

    def test_the_reviewers_must_be_there(self):
        self.refused("gemini-* model", self.manifest(("t1", [], {"seat": "ux"})))
        found = preflight.shutil.which
        with mock.patch.object(preflight.shutil, "which",
                               side_effect=lambda name, path=None: None if name == "codex" else found(name, path=path)):
            self.refused("the codex CLI for seat code")

    def test_a_run_s_worktree_is_checked_as_well(self):
        real, calls = preflight.check_hooks, []

        def second_fails(root):
            calls.append(root)
            if len(calls) > 1:
                raise runs.RunError("not in the worktree")
            real(root)
        with mock.patch.object(preflight, "check_hooks", side_effect=second_fails):
            self.assertEqual(self.launch(self.manifest(ONE)), codes.RUN_INCOMPLETE)
        self.assertEqual((os.path.realpath(calls[1]), self.prompts), (os.path.realpath(self.worktree()), []))
        self.assertEqual((self.record()["status"], self.record()["status_reason"]), ("creating", "not in the worktree"))
        self.sessions = [write("a.txt")]
        self.assertEqual(self.resume(), codes.OK, self.printed)


class HarnessHookTest(Supervised):
    def check(self, settings, **builder):
        path = self.tmp / "home" / ".claude" / "settings.json"
        path.write_text(settings if isinstance(settings, str) else json.dumps(settings), encoding="utf-8")
        entry = {**self.cfg["supervise"]["builders"]["claude"], **builder}
        cfg = dict(self.cfg, supervise=dict(self.cfg["supervise"], builders={"claude": entry}))
        try:
            return preflight.harness_hook("claude", cfg, self.env)
        except runs.RunError:
            return None

    def wired(self, command="agentsitter hook agent", matcher="Bash|Edit|Write", **more):
        return {"hooks": {"PreToolUse": [{"matcher": matcher, "hooks": [{"type": "command", "command": command}]}]}, **more}

    def test_a_hook_that_covers_shell_and_edits_is_found(self):
        for command in ("agentsitter hook agent", '"/opt/my tools/agentsitter" hook agent', "/x/agentsitter.exe hook agent",
                        "python3 -m agentsitter hook agent", '"/py thon/python.exe" -m agentsitter hook agent'):
            self.assertIn("found in", self.check(self.wired(command)) or "", command)
        for matcher in ("*", "", "Bash|PowerShell|Edit|MultiEdit|Write"):
            self.assertTrue(self.check(self.wired(matcher=matcher)), matcher)

    def test_anything_less_is_refused_unless_a_person_vouches_for_it(self):
        weak = ["", "{", {}, {"hooks": []}, self.wired(disableAllHooks=True), self.wired("echo agentsitter hook agent"),
                self.wired("agentsitter hook agent || true"), self.wired("agentsitter status"), self.wired("# agentsitter hook agent"),
                self.wired(matcher="Bash"), self.wired(matcher="Edit|Write"), self.wired(matcher="("),
                {"hooks": {"Stop": self.wired()["hooks"]["PreToolUse"]}}]
        for settings in weak:
            self.assertIsNone(self.check(settings), settings)
            self.assertIn("NOT CHECKED", self.check(settings, harness_hooks=True))
        for option in preflight.HOOKLESS_OPTIONS:
            self.assertIsNone(self.check(self.wired(), command=["claude", "-p", option + "=user"]), option)

    def test_another_family_needs_a_person_s_word(self):
        entry = {"command": ["grok"], "prompt_mode": "stdin"}
        for vouched in (False, True):
            cfg = dict(self.cfg, supervise={"builders": {"grok": dict(entry, harness_hooks=vouched)}})
            if vouched:
                self.assertIn("NOT CHECKED", preflight.harness_hook("grok", cfg, self.env))
            else:
                with self.assertRaises(runs.RunError):
                    preflight.harness_hook("grok", cfg, self.env)

    def test_a_batch_file_takes_only_stdin_and_plain_words(self):
        def command(words, mode):
            cfg = {"supervise": {"builders": {"claude": {"command": words, "prompt_mode": mode}}}}
            return preflight.builder_command("claude", cfg, self.env)
        with mock.patch.object(preflight.shutil, "which", return_value="/tools/claude.CMD"):
            self.assertEqual(command(["claude", "-p"], "stdin")[1:], ["-p"])
            for words, mode in ((["claude", "-p"], "file_arg"), (["claude", "a&b"], "stdin"), (["claude", "%X%"], "stdin")):
                with self.assertRaises(runs.RunError):
                    command(words, mode)


class TerminalOnlyTest(Supervised):
    """The real command line. Only a person at a terminal gets past the first check."""

    FORMS = (["--manifest", "tasks.json", "--dry-run"], ["--resume", "261201010101-aaaa", "--yes"],
             ["--cleanup", "261201010101-aaaa"])

    def test_an_agent_a_pipe_and_an_advisor_are_refused_in_every_form(self):
        plan = self.manifest(ONE)
        before = self.git("for-each-ref")
        for form in self.FORMS:
            args = ["supervise", *[str(plan) if word == "tasks.json" else word for word in form]]
            self.assertEqual(helpers.cli(args, self.env, self.repo).returncode, codes.APPROVE_REFUSED, form)
            for extra in ({"CLAUDECODE": "1"}, {"GEMINI_CLI": "1"}, {"ADVISOR_DEPTH": "1"}, {"ADVISOR_DEPTH": "x"},
                          {"ADVISOR_DEPTH": "-1"}, {"AGENTSITTER_SUPERVISE_RUN": "261201010101-aaaa"}):
                done = helpers.cli_at_terminal(args, dict(self.env, **extra), self.repo)
                self.assertEqual(done.returncode, codes.APPROVE_REFUSED, (form, extra))
        self.assertEqual(self.git("for-each-ref"), before)
        self.assertFalse(self.root.exists())

    def test_a_person_at_a_terminal_gets_through(self):
        """The control: without it, the refusals above could have any cause."""
        done = helpers.cli_at_terminal(["supervise", "--manifest", str(self.manifest(ONE)), "--dry-run"], self.env, self.repo)
        self.assertEqual(done.returncode, codes.OK, done.stdout + done.stderr)
        self.assertIn("Dry run: nothing was created.", done.stdout)
        for form in self.FORMS[1:]:
            done = helpers.cli_at_terminal(["supervise", *form], self.env, self.repo)
            self.assertEqual(done.returncode, codes.USAGE)
            self.assertIn("no supervised run", done.stderr)

    def test_options_of_another_form_are_refused(self):
        for args in (["--resume", "x", "--builder", "codex"], ["--cleanup", "x", "--yes"], ["--cleanup", "x", "--retry", "a"],
                     ["--manifest", "x", "--retry", "a"], ["--resume", "x", "--dry-run"], ["--manifest", "x", "--resume", "y"], []):
            done = helpers.cli_at_terminal(["supervise", *args], self.env, self.repo)
            self.assertEqual(done.returncode, codes.USAGE, args)

    def test_limits_outside_the_bounds_are_refused(self):
        for args in (["--max-hours", "0"], ["--max-hours", "25"], ["--max-hours", "nan"], ["--max-consults", "0"],
                     ["--max-consults", "101"]):
            with self.assertRaises(supervise.config.ConfigError, msg=args):
                name, value = args[0][2:].replace("-", "_"), args[1]
                self.launch(self.manifest(ONE), dry_run=True, **{name: float(value) if "hours" in name else int(value)})


class RunStateTest(Supervised):
    def test_the_run_directory_is_in_the_state_and_outside_every_worktree(self):
        self.sessions = [write("a.txt")]
        self.launch(self.manifest(ONE))
        directory = self.root / self.run_id()
        self.assertTrue(lanes._is_under(directory, self.env["AGENTSITTER_STATE_DIR"], strict=True))
        for worktree in (self.repo, self.worktree()):
            self.assertFalse(lanes._is_under(directory, worktree, strict=False))
            self.assertEqual(runs.runs_root(runs.main_worktree(worktree), self.env), self.root)

    def test_a_write_that_fails_leaves_the_old_record_and_no_other_file(self):
        path = self.tmp / "folder" / "run.json"
        path.parent.mkdir()
        runs.write_atomically(path, b"old")
        with mock.patch("agentsitter.report.os.replace", side_effect=PermissionError("held")) as replaced, \
                mock.patch("agentsitter.report.time.sleep"), self.assertRaises(PermissionError):
            runs.write_atomically(path, b"new")
        self.assertGreater(replaced.call_count, 1)  # it was tried again before giving up
        self.assertEqual((path.read_bytes(), [item.name for item in path.parent.iterdir()]), (b"old", ["run.json"]))

    def test_a_second_process_cannot_take_the_lock_and_a_dead_one_does_not_hold_it(self):
        code = ("import sys; from pathlib import Path; from agentsitter import runs\n"
                f"with runs.lock(Path({str(self.root)!r})): print('taken')")

        def other():
            return helpers.subprocess.run([helpers.sys.executable, "-c", code], capture_output=True, text=True,
                                          env=self.env, stdin=helpers.subprocess.DEVNULL)
        with runs.lock(self.root):
            self.assertIn("another supervised run", other().stderr)
        self.assertIn("taken", other().stdout)
        with runs.lock(self.root):
            pass


if __name__ == "__main__":
    unittest.main()
