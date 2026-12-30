"""Personal mode uses a temporary home and real Git hooks."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentsitter import codes, config, consult, enforce, hooks, state
from . import helpers


class AdvisorOnlyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.repo = helpers.make_repo(self.home / "repo")
        self.env = {k: v for k, v in os.environ.items() if k in
                    ("PATH", "SystemRoot", "SYSTEMROOT", "TEMP", "TMP", "PATHEXT", "COMSPEC", "WINDIR")}
        self.env.update(HOME=tmp.name, USERPROFILE=tmp.name, CODEX_THREAD_ID="test",
                        PYTHONPATH=str(helpers.REPO_ROOT))
        self.path = config.config_path(self.env)
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"mode": "advisor-only", "git": {"autonomous_feature_branch": True},
                                         "changeset": {"max_files": 0}}), encoding="utf-8")
        self.st = state.for_project(self.repo, self.env)

    def cli(self, *args, stdin=None, code=0):
        result = helpers.cli(list(args), self.env, self.repo, stdin=stdin)
        self.assertEqual(result.returncode, code, result.stderr)
        return result.stdout

    def test_explicit_user_opt_in_only(self):
        self.assertEqual(config.defaults()["mode"], "governed")
        self.assertEqual(config.load({"HOME": str(self.repo)})["mode"], "governed")
        with self.assertRaises(config.ConfigError):
            config.load({"HOME": str(self.repo), "AGENTSITTER_CONFIG": str(self.path)})
        with self.assertRaises(config.ConfigError):
            config.load({"HOME": str(self.home), "AGENTSITTER_SUPERVISE_RUN": "fixture"})
        for raw in ('{"mode":true}', '{"mode":"off"}', '{"mode":"governed","mode":"advisor-only"}'):
            self.path.write_text(raw, encoding="utf-8")
            with self.assertRaises(config.ConfigError):
                config.load(self.env)

    def test_routes_and_nonblocking_checks(self):
        self.assertIn("pushes are NOT scanned for secrets here", self.cli("status"))
        self.cli("install-hooks")
        status = self.cli("status")
        for label in ("mode: advisor-only", "builder family: codex", "advisor order: grok, gemini, claude",
                      "refused when a secret is found"):
            self.assertIn(label, status)
        for command in ("git push origin feat", "npm install dep", "npm publish"):
            outcome = json.loads(self.cli("check", "--json", "--", command))
            self.assertEqual(outcome["status"], "advisor-only")
            self.assertFalse(outcome["request_id"])
        (self.repo / "source.txt").write_text("change", encoding="utf-8")
        self.assertEqual(json.loads(self.cli("checkpoint", "--json"))["seat"], "code")
        self.cli("hook", "agent", stdin=json.dumps({"hook_event_name": "Stop"}))
        self.assertFalse((self.st.root / "approvals").exists())

    def test_controls_are_still_protected(self):
        self.cli("check", "--", "unset CODEX_THREAD_ID", code=codes.APPROVE_REFUSED)
        self.cli("check", "--", "agentsitter approve abc", code=codes.APPROVE_REFUSED)
        self.cli("check", "--", "echo x > .git/hooks/pre-push", code=codes.APPROVE_REFUSED)
        self.cli("hook", "agent", stdin=json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Edit",
                                                    "tool_input": {"file_path": str(self.path)}}), code=2)
        self.assertFalse((self.st.root / "approvals").exists())

    def test_optional_consult_still_routes_across_families(self):
        self.env.update(PATH=str(helpers.STUBS) + os.pathsep + self.env["PATH"],
                        STUB_MODE="verdict", STUB_LOG=str(self.home / "calls"))
        brief = self.home / "brief"
        brief.write_text("Choose one approach.", encoding="utf-8")
        args = ("consult", "--seat", "architecture", "--decision", "one", "--brief-file", str(brief))
        self.cli(*args, "--advisor", "codex", code=codes.SELF_FAMILY)
        self.assertIn("VERDICT", self.cli(*args))
        self.assertEqual((self.home / "calls").read_text().split(), ["claude"])  # grok has no login here

    def pushing(self):
        remote = self.home / "remote.git"
        helpers.git(self.home, "init", "-q", "--bare", str(remote))
        helpers.git(self.repo, "remote", "add", "origin", str(remote))
        helpers.git(self.repo, "checkout", "-qb", "topic")
        self.cli("install-hooks")
        return remote

    def commit(self, name, text):
        (self.repo / name).write_text(text, encoding="utf-8")
        helpers.git(self.repo, "add", name)
        helpers.git(self.repo, "commit", "-qm", "change", env=self.env)

    def push(self, *args):
        return subprocess.run(["git", "push", *(args or ("origin", "topic"))], cwd=self.repo, env=self.env,
                              capture_output=True, text=True)

    def test_a_secret_is_still_refused_and_never_repeated(self):
        self.pushing()
        value = "AbCdEfGhIj1" + "234567890xyz"
        for name, text in (("a", "password: " + value), ("b", "s=" + "AKIA" + "ABCDEFGHIJKLMNOP"), (".env", "A=1")):
            with self.subTest(name=name):
                self.commit(name, text)
                result = self.push()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("may hold a secret", result.stderr)
                self.assertNotIn(value, result.stderr)
                self.assertEqual(self.st.records("audit")[-1]["status"], "push-refused")
                helpers.git(self.repo, "reset", "-q", "--hard", "HEAD~1")
        self.assertFalse((self.st.root / "approvals").exists())

    def test_a_secret_is_refused_with_the_branch_checks_off_too(self):
        self.path.write_text(json.dumps({"mode": "advisor-only"}), encoding="utf-8")
        self.pushing()
        self.commit("a", "password: " + "AbCdEfGhIj1" + "234567890xyz")
        self.assertIn("may hold a secret", self.push().stderr)

    def test_a_secret_in_a_file_that_is_too_large_is_refused(self):
        settings = json.loads(self.path.read_text(encoding="utf-8"))
        settings["git"]["max_file_bytes"] = 100
        self.path.write_text(json.dumps(settings), encoding="utf-8")
        self.pushing()
        self.commit("big", "x" * 200 + "\ns=" + "AKIA" + "ABCDEFGHIJKLMNOP")
        result = self.push()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("AWS access key id: big", result.stderr)

    def test_branch_warnings_do_not_need_the_governed_setting(self):
        self.path.write_text(json.dumps({"mode": "advisor-only"}), encoding="utf-8")
        self.pushing()
        self.commit("a", "text")
        result = self.push("origin", "topic:main")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("main is a protected branch", result.stderr)

    def test_a_publish_that_would_skip_the_scan_is_refused(self):
        for command in ("git send-pack origin topic", "git http-push url topic", "git push --no-verify origin topic",
                        "git -c core.hooksPath=x push origin topic", "git -c CORE.HOOKSPATH=x push origin topic",
                        "git --config-env=core.hooksPath=X push origin topic"):
            self.cli("check", "--", command, code=codes.APPROVE_REFUSED)
        self.cli("check", "--", "git push origin topic")  # a repository nobody listed may have no hook
        settings = json.loads(self.path.read_text(encoding="utf-8"))
        settings["git"]["autonomous_repositories"] = [str(self.repo)]
        self.path.write_text(json.dumps(settings), encoding="utf-8")
        self.cli("check", "--", "git push origin topic", code=codes.APPROVE_REFUSED)
        self.cli("install-hooks")
        self.cli("check", "--", "git push origin topic")

    def test_a_push_that_cannot_be_scanned_is_refused(self):
        self.pushing()
        cfg = config.load(self.env)
        # In process, so the repository that is asked is the one these tests lie in: a CI clone is shallow.
        with mock.patch.object(hooks.gitpolicy, "scan", side_effect=hooks.gitscan.ScanError("no answer")), \
                mock.patch.object(hooks.gitpolicy, "out_of_sight", return_value=""), \
                mock.patch.object(sys, "stderr", io.StringIO()) as said:
            self.assertEqual(hooks.git_hook("pre-push", ["origin", "x"], "a b c d\n", cfg, self.env), codes.PUSH_REFUSED)
        self.assertIn("could not run: no answer", said.getvalue())

    def test_a_push_that_publishes_more_than_the_scan_sees_is_refused(self):
        self.pushing()
        self.commit("a.txt", "a\n")
        for key, value in (("push.recurseSubmodules", "on-demand"), ("submodule.recurse", "true")):
            with self.subTest(key=key):
                helpers.git(self.repo, "config", key, value)
                result = self.push()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("could not run: push.recurseSubmodules", result.stderr)
                helpers.git(self.repo, "config", "--unset", key)
        for option in ("--recurse-submodules=on-demand", "--recurse-submodules=only", "--recurse-submodules on-demand",
                       "--recurse=on-demand", "--recu=on-demand"):
            for start in ("git", "rtk proxy git", "env -u TOKEN git"):
                self.cli("check", "--", f"{start} push {option} origin topic", code=codes.APPROVE_REFUSED)
        for option in ("--recurse-submodules=check", "--recurse-submodules=no", "--no-recurse-submodules"):
            self.cli("check", "--", f"git push {option} origin topic")
        shallow = self.repo / ".git" / "shallow"
        shallow.write_text(helpers.git(self.repo, "rev-parse", "HEAD").stdout, encoding="ascii")
        result = self.push()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("this repository is shallow", result.stderr)
        shallow.unlink()
        self.assertEqual(self.push().returncode, 0)

    def test_a_push_or_merge_is_judged_by_the_repository_it_acts_on(self):
        settings = json.loads(self.path.read_text(encoding="utf-8"))
        settings["git"]["autonomous_repositories"] = [str(self.repo)]
        self.path.write_text(json.dumps(settings), encoding="utf-8")
        outside = self.home / "outside"
        outside.mkdir()
        cfg, there = config.load(self.env), self.repo.as_posix()
        linked = (self.home / "linked").as_posix()
        helpers.git(self.repo, "worktree", "add", "-q", "-b", "side", linked)

        def code(command):
            return enforce.check_command(command, str(outside), cfg, self.env, self.st).code

        pushes = (f"git -C {there} push origin topic", f"cd {there} && git push origin topic", "cd ../repo && git push",
                  f"git --git-dir={there}/.git push origin topic", f"git --git-dir {there}/.git push origin topic",
                  f"git --git-dir={linked}/.git push origin side", f"env -u GITHUB_TOKEN git -C {linked} push origin side",
                  f"rtk proxy git -C {there} push origin topic", f"bash -c 'cd {there} && git push origin topic'")
        merges = (f"cd {there} && gh pr merge 1 --merge", "cd ../repo; gh api -X PUT repos/o/r/pulls/1/merge",
                  f"cd {there} && env -u GITHUB_TOKEN gh pr merge 1 --merge", f"cd {there} && rtk proxy gh pr merge 1 --merge",
                  f"unset GITHUB_TOKEN; cd {linked}; GH_TOKEN= gh pr merge 1 --merge",
                  f"bash -lc 'cd {there} && gh pr merge 1 --merge'")
        for command in pushes + merges:
            with self.subTest(command=command):
                self.assertEqual(code(command), codes.APPROVE_REFUSED)
        self.cli("install-hooks")
        for command in pushes + ("git push origin topic", "gh pr merge 1 --merge"):
            with self.subTest(command=command, hook="installed"):
                self.assertEqual(code(command), codes.OK)
        for command in merges:
            self.assertEqual(code(command), codes.APPROVE_REFUSED)

    def test_a_large_file_and_a_protected_branch_only_warn(self):
        settings = json.loads(self.path.read_text(encoding="utf-8"))
        settings["git"]["max_file_bytes"] = 100
        self.path.write_text(json.dumps(settings), encoding="utf-8")
        remote = self.pushing()
        self.commit("video", "x" * 200)
        for target in ("topic", "topic:main"):
            result = self.push("origin", target)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("advisor-only warning", result.stderr)
        self.assertEqual(helpers.git(remote, "rev-parse", "main").stdout, helpers.git(self.repo, "rev-parse", "HEAD").stdout)
        self.assertFalse((self.st.root / "approvals").exists())

    def test_a_merge_in_an_owner_repository_still_needs_another_familys_approval(self):
        settings = json.loads(self.path.read_text(encoding="utf-8"))
        settings["git"]["autonomous_repositories"] = [str(self.repo)]
        self.path.write_text(json.dumps(settings), encoding="utf-8")
        sha = helpers.git(self.repo, "rev-parse", "HEAD").stdout.strip()
        merge = f"gh pr merge 1 --merge --match-head-commit {sha}"
        self.assertIn("owner mode: ON for this repository", self.cli("status"))
        self.cli("check", "--", merge, code=codes.CONSULT_REQUIRED)
        for other in ("gh pr merge 1 --merge", f"{merge} --admin", "gh pr merge 1 --auto",
                      "gh api -X PUT repos/o/r/pulls/1/merge", f"cd . && {merge}",
                      "gh api -X POST repos/o/r/merges -f base=main -f head=x",
                      "gh api graphql -f query='mutation { mergePullRequest(input: {}) { clientMutationId } }'",
                      "gh api graphql --input body.json", "gh api graphql -F query=@merge.graphql",
                      "gh api --input - graphql", 'gh api graphql -f query="$(cat merge.graphql)"',
                      'gh api graphql -f query="$QUERY"', "gh api graphql -f query=`cat merge.graphql`",
                      'gh api graphql -f query="`cat merge.graphql`"', 'gh api -X PUT "$endpoint"',
                      "gh api ${ENDPOINT} -X PUT", "gh pr \\\n  merge 1 --merge", "gh \\\n pr merge 1"):
            with self.subTest(command=other):
                self.cli("check", "--", other, code=codes.APPROVE_REFUSED)
        for reading in ("gh pr view 1", "gh api graphql -f query='query($n: Int!) { viewer { login } }' -F n=1", "gh api repos/o/r/pulls/1",
                        'gh api -X POST "repos/$REPO/issues/1/comments" -f body="$BODY"', 'gh api -X POST repos/o/r/labels -f "$F"'):
            self.cli("check", "--", reading)
        decision = "pr-merge:" + sha
        for verdict, code in (("VERDICT: CHANGES_REQUESTED", codes.CONSULT_REQUIRED), ("VERDICT: APPROVE", codes.OK)):
            consult._write_receipt(consult._receipt_path(self.st, decision), {
                "decision": decision, "advisor": "grok", "builder": "codex", "verdict": verdict})
            self.cli("check", "--", merge, code=code)
        self.assertFalse((self.st.root / "approvals").exists())
