"""Personal mode uses a temporary home and real Git hooks."""

import json
import os
import tempfile
import unittest
from pathlib import Path

from agentsitter import codes, config, state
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
        status = self.cli("status")
        for label in ("mode: advisor-only", "builder family: codex", "architecture: claude",
                      "ux: gemini", "code: grok", "tiebreak: gemini", "warnings only"):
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
        self.assertEqual((self.home / "calls").read_text().split(), ["claude"])

    def test_real_push_warning_does_not_create_a_request(self):
        remote = self.home / "remote.git"
        helpers.git(self.home, "init", "-q", "--bare", str(remote))
        helpers.git(self.repo, "remote", "add", "origin", str(remote))
        helpers.git(self.repo, "checkout", "-qb", "topic")
        self.cli("install-hooks")
        (self.repo / "fixture").write_text("token: " + "AbCdEfGhIj1234567890xyz", encoding="utf-8")
        helpers.git(self.repo, "add", "fixture")
        helpers.git(self.repo, "commit", "-qm", "change", env=self.env)
        result = helpers.git(self.repo, "push", "origin", "topic", env=self.env)
        self.assertIn("advisor-only warning", result.stderr)
        self.assertIn("high-entropy", result.stderr)
        self.assertNotIn("AbCdEfGhIj", result.stderr)
        self.assertEqual(self.st.records("audit")[-1]["status"], "advisor-only")
        self.assertFalse((self.st.root / "approvals").exists())
