"""Shared fixture for supervised-run tests: a governed repository, and a builder and advisor made of code.

No model is called and no builder CLI is started unless a test says so. A test scripts what each
builder session does to the worktree and what each review answers. Everything between them is
real: git, the installed hooks, the engine, the consult wrapper and the report.
"""

import atexit
import itertools
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agentsitter import config, hooks, procs, report, runs, state, supervise

from . import helpers

APPROVE = "VERDICT: APPROVE\n- Fine."
CHANGES = "VERDICT: CHANGES_REQUESTED\n- Fix the name."


_made = []


def _template():
    """One governed repository, made once and copied for every test: git is slow to start on some systems."""
    if not _made:
        folder = tempfile.TemporaryDirectory()
        repo = helpers.make_repo(Path(folder.name) / "repo")
        helpers.git(repo, "config", "core.autocrlf", "false")
        (repo / "README.md").write_bytes(b"seed\n")
        helpers.git(repo, "add", "README.md")  # git goes by the old size of the file until then
        helpers.git(repo, "commit", "-q", "-m", "the same bytes everywhere", check=False)
        hooks.install(repo)
        _made.append((folder, repo))
        atexit.register(folder.cleanup)
    return _made[0][1]


class Crash(BaseException):
    """The process dies here: no cleanup of the engine may run."""


def write(name, text="work\n"):
    def session(worktree, **_):
        path = Path(worktree) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))  # the same bytes on every system
        return 0
    return session


def nothing(worktree, **_):
    return 0


# Every run here starts some sixty processes. The Windows machines in CI are too slow at that to do
# it all within the job's time limit, so there a class can name the tests that matter for Windows:
# processes, files and signals, and a sample of the rest. All tests run everywhere else.
WINDOWS_CI = os.name == "nt" and bool(os.environ.get("CI"))


class Supervised(unittest.TestCase):
    override = {}
    on_windows_ci = None  # None: all of them

    def setUp(self):
        if WINDOWS_CI and self.on_windows_ci is not None and self._testMethodName not in self.on_windows_ci:
            self.skipTest("too slow for the Windows jobs in CI; it runs on the other systems")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(os.path.realpath(tmp.name))
        (self.tmp / "etc").mkdir()
        (self.tmp / "bin").mkdir()
        if os.name == "nt":  # there only a file with an extension counts as a program; nothing starts these
            for name in ("agy", "claude", "codex", "grok"):
                (self.tmp / "bin" / f"{name}.exe").touch()
        self.repo = self.tmp / "repo"
        shutil.copytree(_template(), self.repo)
        self.key = None
        self.configure()
        self.root = runs.runs_root(self.repo, self.env)
        self.sessions, self.reviews, self.prompts, self.briefs, self.printed = [], [], [], [], []
        self.waited = []
        self.engine = None
        # Two runs can start in one second here, and then only the random end of an id would order them.
        count = itertools.count()
        ordered = mock.patch.object(supervise, "secrets", SimpleNamespace(
            token_hex=lambda size: f"{next(count):0{2 * size}x}"))
        ordered.start()
        self.addCleanup(ordered.stop)

    def configure(self, **supervise_settings):
        home = self.tmp / "home"
        (home / ".claude").mkdir(parents=True, exist_ok=True)
        settings = (helpers.REPO_ROOT / "examples" / "agent-hook-settings.json").read_text(encoding="utf-8")
        (home / ".claude" / "settings.json").write_text(settings, encoding="utf-8")
        section = {"builder": "claude", "worktree_root": str(self.tmp / "trees"), "backoff_base_seconds": 1,
                   "backoff_cap_seconds": 4, **supervise_settings}
        chosen = {"git": {"autonomous_feature_branch": True}, "supervise": section}
        if self.key:
            chosen["approver"] = {"allowed_signers": str(self.tmp / "allowed_signers")}
        self.env = helpers.base_env(self.tmp / "etc", config=config.merge(chosen, self.override), family=None)
        self.env.update(HOME=str(home), USERPROFILE=str(home), GIT_CONFIG_NOSYSTEM="1",
                        AGENTSITTER_STATE_DIR=str(self.tmp / "state"))
        self.env["PATH"] = self.env["PATH"].replace(
            str(helpers.STUBS), str(helpers.STUBS) + os.pathsep + str(self.tmp / "bin"), 1)
        self.env.pop("CLAUDE_CONFIG_DIR", None)
        self.cfg = config.load(self.env)

    def trust_a_key(self):
        self.key, public = helpers.make_key(self.tmp, "approver_key")
        helpers.trust(self.tmp, public)
        self.configure()

    # ---- scripting a run ----------------------------------------------------------------
    def manifest(self, *tasks, **top):
        """Tasks as (id, [dependencies], {other fields}); the check is one that always passes."""
        listed = [{"id": name, "title": f"Do {name}", "prompt": f"Work on {name}.", "verify": ["true"],
                   "depends_on": depends_on, **fields} for name, depends_on, fields in tasks]
        path = self.tmp / "tasks.json"
        path.write_text(json.dumps({"v": 1, "name": "Night run", "tasks": listed, **top}), encoding="utf-8")
        return path

    def prepare(self, engine):
        """Replace the builder and the advisor's CLI, and nothing else."""
        self.engine = engine
        real = engine.run_process

        def process(argv, cwd, env, log, timeout, stdin_path=None, should_stop=lambda: False, lock_fd=None):
            if list(argv[:len(engine.argv)]) != engine.argv:
                return real(argv, cwd, env, log, timeout, stdin_path, should_stop, lock_fd)
            self.prompts.append(Path(stdin_path or argv[-1]).read_text(encoding="utf-8"))
            Path(log).write_text("session\n", encoding="utf-8")
            done = self.sessions.pop(0)(cwd, env=env)
            return done if isinstance(done, procs.Result) else procs.Result(done)

        def consult(st, cfg, env, decision, seat, brief, cwd):
            from agentsitter import consult as module
            self.briefs.append(brief)
            answer = self.reviews.pop(0) if self.reviews else APPROVE
            answer = answer(cwd) if callable(answer) else answer
            args = subprocess.CompletedProcess([], 0 if answer is not None else 1, answer or "", "")
            with mock.patch.object(module.subprocess, "run", return_value=args):
                return module.consult(st, cfg, env, decision, seat, brief, cwd)

        engine.run_process, engine.consult = process, consult
        engine.sleep = self.waited.append if getattr(self, "fake_clock", False) else engine.sleep

    def launch(self, plan, **options):
        return supervise.launch(self.repo, self.cfg, self.env, plan, yes=options.pop("yes", True),
                                out=self.printed.append, prepare=self.prepare, **options)

    def resume(self, **options):
        return supervise.resume(self.repo, self.cfg, self.env, self.run_id(), yes=True, out=self.printed.append,
                                prepare=self.prepare, **options)

    # ---- looking at a run -----------------------------------------------------------------
    def run_id(self):
        return runs.run_ids(self.root)[-1]

    def record(self):
        return runs.load_run(self.root / self.run_id())[0]

    def task(self, name):
        return self.record()["tasks"][name]

    def statuses(self):
        return {name: entry["status"] for name, entry in self.record()["tasks"].items()}

    def data(self):
        run, plan = runs.load_run(self.root / self.run_id())
        return report.build_report_data(plan, run, report.collect_records(self.worktree_state(), run), self.cfg)

    def completed(self):
        """What the real report calls completed and verified, from the record the engine wrote."""
        return [item["id"] for item in self.data()["completed"]]

    def worktree(self):
        return Path(self.record()["worktree"])

    def worktree_state(self):
        return state.for_project(self.worktree(), self.env)

    def git(self, *args, cwd=None, check=True):
        # With the test's own config: the hooks must not go by the one of whoever runs the tests.
        return helpers.git(cwd or self.repo, *args, env=self.env, check=check).stdout.strip()

    def head(self):
        return self.git("rev-parse", self.record()["run_branch"])

    def show(self, spec):
        return helpers.git(self.repo, "show", spec, check=False).stdout

    def assert_settled(self):
        self.assertEqual(self.head(), self.record()["accepted_sha"])
        self.assertEqual(self.git("symbolic-ref", "--short", "HEAD", cwd=self.worktree()), self.record()["run_branch"])
        self.assertEqual(self.git("status", "--porcelain", cwd=self.worktree()), "")
