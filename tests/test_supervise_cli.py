"""The commands around a supervised run: `report`, and `--cwd` on `approve` and `requests`."""

import contextlib
import io
import json
import os
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentsitter import cli, codes, config, gate, lanes, manifest, runs, state

from . import helpers

FIRST, LATEST = "261201010101-aaaa", "261202010101-0b0b"


class RunCommands(unittest.TestCase):
    """A repository with a linked worktree and the records of two runs, all written by hand."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(os.path.realpath(tmp.name))
        self.key, public = helpers.make_key(self.tmp, "approver_key")
        self.env = helpers.base_env(self.tmp, config={"approver": {
            "allowed_signers": str(helpers.trust(self.tmp, public)), "signing_key": str(self.key)}})
        self.cfg = config.load(self.env)
        self.repo = helpers.make_repo(self.tmp / "repo")
        self.worktree = self.tmp / "work trees" / "one"  # the space makes the report quote the path
        helpers.git(self.repo, "worktree", "add", "-q", "-b", "agentsitter/run", str(self.worktree))
        self.worktree_state = state.for_project(self.worktree, self.env)
        self.root = runs.runs_root(self.repo, self.env)
        self.action = {"kind": "command", "command": "make release", "cwd": self.worktree.as_posix()}
        self.request_id = gate.open_request(self.worktree_state, self.action)
        self.record(FIRST, {})
        self.record(LATEST, {"t1": {"status": "blocked_lane3", "request_ids": [self.request_id]}})

    def record(self, run_id, tasks, **fields):
        plan = manifest.validate_schema({"v": 1, "name": "Night run", "tasks": [
            {"id": "t1", "title": "Do it", "prompt": "Work.", "verify": ["git status"]}]}, self.cfg)
        directory = self.root / run_id
        directory.mkdir(parents=True, exist_ok=True)
        (directory / runs.LOCKED_MANIFEST).write_bytes(manifest.canonical_snapshot(plan))
        run = {"v": 1, "run_id": run_id, "worktree": self.worktree.as_posix(), "builder": "claude",
               "manifest_sha256": manifest.snapshot_digest(plan), "tasks": tasks, **fields}
        (directory / runs.RUN_FILE).write_text(json.dumps(run), encoding="utf-8")
        return directory

    def cli(self, *args, cwd=None):
        return helpers.cli(list(args), self.env, cwd or self.repo)

    def at_terminal(self, argv, answer="y"):
        """Run one command line in this process as the approver's own terminal would."""
        out, err = io.StringIO(), io.StringIO()
        before = os.getcwd()
        os.chdir(self.tmp)  # not the repository: only --cwd can lead to the request
        try:
            with mock.patch.dict(os.environ, self.env, clear=True), \
                    mock.patch.object(cli, "_agent_session_reason", return_value=""), \
                    mock.patch.object(cli.approve_request, "__defaults__", (None, lambda _: answer, None, None)), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(argv)
        finally:
            os.chdir(before)
        return code, out.getvalue(), err.getvalue()

    # ---- report -------------------------------------------------------------------
    def test_the_latest_run_is_shown_by_default_from_any_worktree(self):
        for cwd in (self.repo, self.worktree):
            done = self.cli("report", cwd=cwd)
            self.assertEqual((done.returncode, done.stderr), (codes.OK, ""))
            self.assertIn(f"- Run: {LATEST}", done.stdout)
        done = self.cli("report", FIRST, "--format", "json")
        self.assertEqual(json.loads(done.stdout)["run"]["id"], FIRST)

    def test_reporting_writes_nothing_but_the_file_it_was_asked_for(self):
        def files():
            return sorted(str(path) for path in self.tmp.rglob("*") if ".git" not in path.parts)
        before = files()
        self.cli("report")
        self.assertEqual(files(), before)
        out = self.tmp / "out" / "report.md"
        done = self.cli("report", "--out", str(out))
        self.assertEqual(done.returncode, codes.OK, done.stderr)
        self.assertEqual(out.read_text(encoding="utf-8"), self.cli("report").stdout)
        self.assertEqual(files(), sorted(before + [str(out.parent), str(out)]))

    def test_the_report_is_never_written_over_a_protected_file(self):
        for path in (self.tmp / "config.json", self.root / LATEST / runs.RUN_FILE, self.repo / ".git" / "hooks" / "x"):
            before = path.read_bytes() if path.exists() else None
            self.assertEqual(self.cli("report", "--out", str(path)).returncode, codes.USAGE)
            self.assertEqual(path.read_bytes() if path.exists() else None, before)

    def test_a_run_that_cannot_be_read_is_an_error(self):
        for name in ("261203010101-ffff", "../" + LATEST, "", "x"):
            self.assertEqual(self.cli("report", name).returncode, codes.USAGE, name)
        run = self.root / LATEST / runs.RUN_FILE
        good = json.loads(run.read_text(encoding="utf-8"))
        for change in ({"manifest_sha256": "0" * 64}, {"manifest_sha256": None}, {"run_id": FIRST},
                       {"worktree": None}, {"tasks": []}):
            run.write_text(json.dumps({**good, **change}), encoding="utf-8")
            done = self.cli("report")
            self.assertEqual((done.returncode, done.stdout), (codes.USAGE, ""), change)
        run.write_text("{", encoding="utf-8")
        self.assertEqual(self.cli("report").returncode, codes.USAGE)
        self.assertEqual(self.cli("report", cwd=self.tmp).returncode, codes.USAGE)  # no repository

    def test_reporting_is_lane_1(self):
        for command in ("agentsitter report", f"agentsitter report {LATEST} --format json --out notes/r.json"):
            self.assertEqual(lanes.classify(command, self.repo, self.cfg, env=self.env).lane, 1, command)

    # ---- --cwd --------------------------------------------------------------------
    def test_the_printed_approve_command_signs_that_request(self):
        data = json.loads(self.cli("report", "--format", "json").stdout)
        command = data["pending_approvals"][0]["requests"][0]["approve_command"]
        self.assertIn(f"`{command}`", self.cli("report").stdout)
        program, *argv = shlex.split(command)
        self.assertEqual(program, "agentsitter")
        args = cli.build_parser().parse_args(argv)
        self.assertEqual((args.request_id, os.path.realpath(args.cwd)), (self.request_id, str(self.worktree)))
        code, out, err = self.at_terminal(argv)
        self.assertEqual(code, codes.OK, out + err)
        self.assertTrue(gate.verify(self.worktree_state, self.action, self.cfg, self.env).ok)

    def test_a_request_of_a_worktree_is_found_only_where_it_is_looked_for(self):
        self.assertIn(self.request_id, self.cli("requests", "--cwd", str(self.worktree)).stdout)
        done = self.cli("requests")
        self.assertNotIn(self.request_id, done.stdout)
        self.assertNotIn(str(self.worktree), done.stdout + done.stderr)  # not even a hint: nothing was scanned
        code, _, _ = self.at_terminal(["approve", "--cwd", str(self.repo), self.request_id])
        self.assertEqual(code, codes.APPROVAL_INVALID)

    def test_a_cwd_that_is_no_directory_is_refused(self):
        self.assertEqual(self.cli("requests", "--cwd", str(self.tmp / "gone")).returncode, codes.USAGE)
        code, _, err = self.at_terminal(["approve", "--cwd", str(self.tmp / "gone"), self.request_id])
        self.assertEqual(code, codes.USAGE)
        self.assertIn("not a directory", err)

    def test_an_agent_session_still_cannot_approve(self):
        for env in (self.env, dict(self.env, CLAUDECODE="1"), dict(self.env, ADVISOR_DEPTH="1")):
            done = helpers.cli(["approve", "--cwd", str(self.worktree), self.request_id], env, self.repo)
            self.assertEqual(done.returncode, codes.APPROVE_REFUSED)
        done = helpers.cli_at_terminal(["approve", "--cwd", str(self.worktree), self.request_id],
                                       dict(self.env, CLAUDECODE="1"), self.repo)
        self.assertEqual(done.returncode, codes.APPROVE_REFUSED)
        self.assertEqual(gate.verify(self.worktree_state, self.action, self.cfg, self.env).code, "missing")


if __name__ == "__main__":
    unittest.main()
