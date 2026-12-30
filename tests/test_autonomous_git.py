"""Opt-in autonomy for feature-branch git: config, scanner, and the real hooks.

Everything here drives real git with our hooks installed. A bare repository
stands in for the remote. The tests play the human by signing with gate.sign.
Secret-shaped fixtures are assembled from fragments, so this file holds no
literal token and a secret scanner has nothing to find in it.
"""

import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agentsitter import codes, config, gate, gitpolicy, gitscan, lanes, state

from . import helpers

BLOCK = 2  # agent-harness hook protocol: exit 2 blocks
ZERO = "0" * 40
ASSIGNMENT = "auth_token: " + "AbCdEfGhIj1234567890xyz"


def fake_github():
    return "gh" + "p_" + "A1b2C3d4" * 5


def fake_aws():
    return "AK" + "IA" + "ABCDEFGH12345678"


def fake_openai():
    return "sk" + "-" + "proj-" + "Ab12" * 10


def fake_anthropic():
    return "sk" + "-ant-" + "api03-" + "Zy9X" * 8


def fake_google():
    return "AI" + "za" + ("Sy" + "A1b2C3d4" * 5)[:35]


def fake_stripe():
    return "sk" + "_live_" + "A1b2C3d4E5f6G7h8I9j0"


def fake_slack():
    return "xo" + "xb-" + "1234567890-abcdefghij"


def fake_google_oauth():
    return "ya" + "29." + "A1b2C3d4" * 4


def fake_google_secret():
    return "GOC" + "SPX-" + "A1b2C3d4" * 3


def fake_slack_hook():
    return "https://hooks." + "slack.com/services/" + "T0123ABCD/B0123ABCD/" + "A1b2C3d4" * 3


def fake_npm():
    return "np" + "m_" + "A1b2C3d4" * 4 + "A1b2"


def fake_github_pat():
    return "github" + "_pat_" + "A1b2C3d4" * 6


def fake_private_key():
    return "-----BEGIN " + "RSA PRIVATE" + " KEY-----"


class GitConfigTest(unittest.TestCase):
    def merged(self, git):
        return config.merge(config.defaults(), {"git": git})

    def test_the_defaults_are_off_and_conservative(self):
        section = config.validate(config.defaults())["git"]
        self.assertEqual(section, {"autonomous_feature_branch": False, "protected_branches": ["main", "master"],
                                   "allowed_remotes": ["origin"], "max_file_bytes": 5242880,
                                   "autonomous_repositories": []})

    def test_a_valid_override_is_accepted(self):
        section = config.validate(self.merged({
            "autonomous_feature_branch": True, "protected_branches": ["trunk", "release/*"],
            "allowed_remotes": ["origin", "backup-2"], "max_file_bytes": 1000}))["git"]
        self.assertTrue(section["autonomous_feature_branch"])
        self.assertEqual(section["allowed_remotes"], ["origin", "backup-2"])

    def test_every_wrong_shape_fails_closed(self):
        bad = [
            {"autonomous_feature_branch": "yes"}, {"autonomous_feature_branch": 1}, {"autonomous_feature_branch": None},
            {"protected_branches": []}, {"protected_branches": "main"}, {"protected_branches": [""]},
            {"protected_branches": [" main"]}, {"protected_branches": [7]}, {"protected_branches": ["a b"]},
            {"allowed_remotes": []}, {"allowed_remotes": "origin"}, {"allowed_remotes": [""]},
            {"allowed_remotes": ["https" + "://example.com/repo.git"]}, {"allowed_remotes": ["../elsewhere"]},
            {"allowed_remotes": ["/srv/repo.git"]}, {"allowed_remotes": ["-origin"]}, {"allowed_remotes": [None]},
            {"max_file_bytes": 0}, {"max_file_bytes": -1}, {"max_file_bytes": "5"}, {"max_file_bytes": True},
            {"max_file_bytes": 1.5}, {"max_file_bytes": None},
            {"surprise": 1},
        ]
        for git in bad:
            with self.subTest(git=git):
                with self.assertRaises(config.ConfigError):
                    config.validate(self.merged(git))

    def test_a_git_section_that_is_not_an_object_fails_closed(self):
        for value in (None, [], "on", 3):
            with self.subTest(value=value):
                with self.assertRaises(config.ConfigError):
                    config.validate(config.merge(config.defaults(), {"git": value}))

    def test_an_unknown_top_level_key_is_still_rejected(self):
        with self.assertRaises(config.ConfigError):
            config.validate(config.merge(config.defaults(), {"gitt": {}}))

    def test_a_config_file_with_a_bad_git_section_is_a_usage_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = helpers.base_env(tmp, config={"git": {"max_file_bytes": 0}})
            done = helpers.cli(["status"], env, tmp)
            self.assertEqual(done.returncode, codes.USAGE, done.stderr)
            self.assertNotIn("Traceback", done.stderr)


class ScannerTest(unittest.TestCase):
    def test_each_secret_family_is_found(self):
        cases = {
            "private key block": fake_private_key(),
            "GitHub token": "token: " + fake_github(),
            "AWS access key id": "id " + fake_aws(),
            "Anthropic API key": "k=" + fake_anthropic(),
            "OpenAI API key": "k=" + fake_openai(),
            "Google API key": "k=" + fake_google(),
            "Stripe live key": "k=" + fake_stripe(),
            "Slack token": "k=" + fake_slack(),
            "Google OAuth token or client secret": "t=" + fake_google_oauth() + " s=" + fake_google_secret(),
            "Slack webhook URL": "u=" + fake_slack_hook(),
            "npm token": "//registry:_authToken=" + fake_npm(),
        }
        for label, text in cases.items():
            with self.subTest(label=label):
                self.assertIn(label, gitscan.content_findings(text.encode("ascii")))

    def test_a_fine_grained_github_token_is_found(self):
        self.assertIn("GitHub token", gitscan.content_findings(("t=" + fake_github_pat()).encode("ascii")))
        self.assertIn("Google OAuth token or client secret",
                      gitscan.content_findings(("s=" + fake_google_secret()).encode("ascii")))

    def test_a_high_entropy_value_next_to_a_secret_like_name_is_found(self):
        opaque = "q8Zr2VtN6xLm4PwK" + "9sYb3HdC7fGa5JeU"
        for text in (f'api_key = "{opaque}"', "DB_PASSWORD=" + "9f86d081884c7d65" + "9a2feaa0c55ad015",
                     '{"client_secret": "' + opaque + '"}', "auth_token: " + "AbCdEfGhIj1" + "234567890xyz"):
            with self.subTest(text=text):
                self.assertTrue(gitscan.content_findings(text.encode("ascii")), text)

    def test_ordinary_text_and_placeholders_are_not_flagged(self):
        clean = [
            "token = os.environ['TOKEN']", 'password = "changeme-please-0123456789"', "api_key = ${API_KEY}",
            'secret = "your-secret-goes-here-123456"', "my_secret_token_value_42_abc = 1", "password = hunter2",
            "access_key = 'aaaaaaaaaaaaaaaaaaaaaaaa'", "A line about tokens and passwords, nothing more.",
            "ssh-keygen -t ed25519", "task-management-system", "sk-learn is a library",
        ]
        for text in clean:
            with self.subTest(text=text):
                self.assertEqual(gitscan.content_findings(text.encode("ascii")), [], text)

    def test_sensitive_file_names(self):
        flagged = [".env", ".ENV", "app/.env.production", "a/b/server.pem", "KEY.KEY", "keys/id_rsa", "id_ed25519",
                   "x/allowed_signers", "master_token.json", "deploy\\id_ecdsa"]
        allowed = [".env.example", ".env.sample", ".env.template", ".env.dist", "environment.md", "id_rsa.pub",
                   "src/keyboard.py", "pemfile.txt", "README.md"]
        for path in flagged:
            with self.subTest(path=path):
                self.assertIsNotNone(gitscan.sensitive_name(path))
        for path in allowed:
            with self.subTest(path=path):
                self.assertIsNone(gitscan.sensitive_name(path))

    def test_pathological_input_is_scanned_in_linear_time(self):
        # One default-limit blob of each of these took 10 to 18 seconds before the patterns
        # were made linear; now about one second. The bound leaves room for a slow machine. It is
        # on processor time, because other tests can run at the same time.
        for label, data in (("underscores", b"_" * 5242880), ("dots", b"." * 5242880),
                            ("words", b"a_" * 2621440), ("key prefixes", b"sk-" * 1700000),
                            ("headers", b"-----BEGIN " * 400000), ("names", b"token" * 1000000)):
            with self.subTest(shape=label):
                started = time.process_time()
                gitscan.content_findings(data)
                self.assertLess(time.process_time() - started, 6.0)


class FakeGit:
    """Stands in for gitscan.Git, answering with fixed bytes."""

    def __init__(self, stdout):
        self.stdout = stdout

    def run(self, args, stdin=b"", ok=(0,)):
        return SimpleNamespace(stdout=self.stdout, returncode=0)

    def check_time(self):
        pass


class ParserFailClosedTest(unittest.TestCase):
    BLOB = "a" * 40

    def test_unreadable_diff_tree_output_is_an_error(self):
        good = b":100644 100644 " + b"0" * 40 + b" " + self.BLOB.encode() + b" A\0x.txt\0"
        self.assertEqual(gitscan.changed_files(FakeGit(good), "c" * 40), [("x.txt", self.BLOB)])
        for label, out in {
            "no header": b"garbage\0x.txt\0",
            "no path": b":100644 100644 " + b"0" * 40 + b" " + self.BLOB.encode() + b" A\0",
            "short record": b":100644 100644 abc A\0x.txt\0",
            "bad object id": b":100644 100644 " + b"0" * 40 + b" nothex A\0x.txt\0",
        }.items():
            with self.subTest(case=label):
                with self.assertRaises(gitscan.ScanError):
                    gitscan.changed_files(FakeGit(out), "c" * 40)

    def test_deletions_and_submodules_are_not_blobs(self):
        zero, sub = b"0" * 40, b"1" * 40
        out = (b":100644 000000 " + sub + b" " + zero + b" D\0gone.txt\0"
               b":000000 160000 " + zero + b" " + sub + b" A\0module\0")
        self.assertEqual(gitscan.changed_files(FakeGit(out), "c" * 40), [])

    def test_a_cat_file_check_that_does_not_match_the_question_is_an_error(self):
        blobs = [self.BLOB, "b" * 40]
        self.assertEqual(gitscan.blob_sizes(FakeGit(f"{blobs[0]} blob 5\n{blobs[1]} blob 7\n".encode()), blobs),
                         {blobs[0]: 5, blobs[1]: 7})
        for label, out in {
            "too few lines": f"{blobs[0]} blob 5\n",
            "a tree": f"{blobs[0]} blob 5\n{blobs[1]} tree 7\n",
            "missing": f"{blobs[0]} blob 5\n{blobs[1]} missing\n",
            "size not a number": f"{blobs[0]} blob 5\n{blobs[1]} blob x\n",
            "wrong id": f"{blobs[0]} blob 5\n{'c' * 40} blob 7\n",
        }.items():
            with self.subTest(case=label):
                with self.assertRaises(gitscan.ScanError):
                    gitscan.blob_sizes(FakeGit(out.encode()), blobs)

    def test_a_truncated_or_padded_blob_stream_is_an_error(self):
        sizes = {self.BLOB: 10}
        head = f"{self.BLOB} blob 10\n".encode()
        self.assertEqual(list(gitscan.read_blobs(FakeGit(head + b"0123456789\n"), [self.BLOB], sizes)),
                         [(self.BLOB, b"0123456789")])
        for label, out in {
            "body cut short": head + b"0123",
            "no newline after body": head + b"0123456789X",
            "extra bytes": head + b"0123456789\nextra",
            "other blob": f"{'c' * 40} blob 10\n".encode() + b"0123456789\n",
            "empty": b"",
        }.items():
            with self.subTest(case=label):
                with self.assertRaises(gitscan.ScanError):
                    list(gitscan.read_blobs(FakeGit(out), [self.BLOB], sizes))


def _pushed(folder):
    """A repository, and the bare remote that holds its main branch."""
    repo, remote = helpers.make_repo(folder / "repo"), folder / "remote.git"
    helpers.git(repo, "branch", "-M", "main")
    helpers.git(folder, "init", "-q", "--bare", str(remote))
    helpers.still(remote)
    helpers.git(remote, "symbolic-ref", "HEAD", "refs/heads/main")
    helpers.git(repo, "remote", "add", "origin", str(remote))
    helpers.git(repo, "push", "-q", "-u", "origin", "main")  # the human, before any hook exists


class Fixture(unittest.TestCase):
    """One repository with a bare remote, a pushed main branch and our hooks installed."""

    GIT = {"autonomous_feature_branch": True}

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.key, public = helpers.make_key(self.tmp, "approver_key")
        self.anchor = helpers.trust(self.tmp, public)
        self.repo, self.remote = self.tmp / "repo", self.tmp / "remote.git"
        helpers.copy_of(_pushed, self.tmp)
        helpers.git(self.repo, "remote", "set-url", "origin", str(self.remote))
        self.configure(self.GIT)
        done = self.cli("install-hooks")
        self.assertEqual(done.returncode, codes.OK, done.stderr)

    def tearDown(self):
        self._tmp.cleanup()

    def configure(self, git):
        self.override = {"approver": {"allowed_signers": str(self.anchor)}, "git": git}
        self.env = helpers.base_env(self.tmp, config=self.override, family="claude")
        self.cfg = config.merge(config.defaults(), self.override)
        self.state = state.for_project(lanes.project_root(self.repo), self.env)

    def cli(self, *args, stdin=None):
        return helpers.cli(list(args), self.env, self.repo, stdin=stdin)

    def git(self, *args):
        """Git as the governed agent runs it: through our hooks."""
        return helpers.git(self.repo, *args, env=self.env, check=False)

    def plain(self, *args):
        """Git as a human fixture step that no hook sees (no commit or push goes through here)."""
        return helpers.git(self.repo, *args)

    def human_commit(self, name, text):
        (self.repo / name).write_text(text, encoding="utf-8")
        self.plain("add", name)
        self.plain("commit", "-q", "--no-verify", "-m", f"add {name}")

    def commit(self, name, data="x\n", message="change"):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
        self.plain("add", name)
        return self.git("commit", "-q", "-m", message)

    def head(self):
        return self.plain("rev-parse", "HEAD").stdout.strip()

    def remote_ref(self, ref):
        done = helpers.git(self.remote, "rev-parse", "-q", "--verify", ref, check=False)
        return done.stdout.strip() if done.returncode == 0 else None

    def requests(self, kind):
        done = self.cli("requests", "--json")
        self.assertEqual(done.returncode, codes.OK, done.stderr)
        return [r for r in json.loads(done.stdout) if r["kind"] == kind]

    def audit(self):
        return [r for r in self.state.records("audit") if r.get("git_hook")]

    def check(self, command):
        done = self.cli("check", "--json", "--", command)
        return json.loads(done.stdout), done.returncode

    def store(self, text):
        """Write one blob into the repository and return its id."""
        done = subprocess.run(["git", "-C", str(self.repo), "hash-object", "-w", "--stdin"], input=text,
                              capture_output=True, text=True, check=True)
        return done.stdout.strip()

    def feature(self, name="feat"):
        self.plain("checkout", "-q", "-b", name)

    def assertBlockedPush(self, done, ref, before):
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.remote_ref(ref), before)
        self.assertIn("needs a signed human approval", done.stderr)


class DefaultOffTest(Fixture):
    GIT = {}

    def test_off_keeps_every_commit_and_push_lane_3(self):
        self.feature()
        before = self.head()
        blocked = self.commit("a.txt")
        self.assertNotEqual(blocked.returncode, 0)
        self.assertEqual(self.head(), before)
        self.assertEqual(len(self.requests("git-commit")), 1)
        self.plain("commit", "-q", "--no-verify", "-m", "human commit")
        pushed = self.git("push", "-q", "origin", "feat")
        self.assertBlockedPush(pushed, "refs/heads/feat", None)
        self.assertEqual(len(self.requests("git-push")), 1)
        self.assertEqual(self.audit(), [], "the waiver must not even be consulted while it is off")


class SettingOffChangesNothingTest(Fixture):
    """The stricter rules belong to the opt-in. A user who has not turned it on sees only the plain bug fixes."""

    GIT = {}

    def test_state_commands_stay_routine_and_state_files_stay_editable(self):
        for command in ("git config remote.origin.url x", "git remote set-url origin x", "git branch -f main feat",
                        "git replace a b", "git fetch . HEAD:refs/remotes/origin/fake", "cat .git/config",
                        "git ${x}-C . status"):
            with self.subTest(command=command):
                info, code = self.check(command)
                self.assertEqual((code, info["lane"]), (codes.OK, 1), info)
        payload = {"cwd": str(self.repo), "hook_event_name": "PreToolUse", "tool_name": "Write",
                   "tool_input": {"file_path": str(self.repo / ".git" / "info" / "grafts"), "content": "x"}}
        self.assertEqual(self.cli("hook", "agent", stdin=json.dumps(payload)).returncode, 0)

    def test_the_plain_bug_fixes_apply_to_everyone(self):
        for command in ('git -c foo.bar="x y" push --no-verify origin main', "git --attr-source HEAD commit -m x",
                        "git -c x.y=a\\ b push --no-verify origin main",
                        "git send-pack url HEAD:refs/heads/main", "git commit -m -- --amend", "git commit -m -- -nm1"):
            with self.subTest(command=command):
                info, code = self.check(command)
                self.assertEqual(code, codes.APPROVAL_REQUIRED, info)


class AutonomousFeatureBranchTest(Fixture):
    def test_a_feature_commit_and_a_plain_push_to_origin_need_no_approval(self):
        self.feature()
        before = self.head()
        done = self.commit("a.txt")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotEqual(self.head(), before)
        pushed = self.git("push", "-q", "origin", "feat")
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        self.assertEqual(self.remote_ref("refs/heads/feat"), self.head())
        self.commit("b.txt")
        again = self.git("push", "-q", "origin", "feat")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(self.remote_ref("refs/heads/feat"), self.head())
        self.assertEqual(self.requests("git-commit") + self.requests("git-push"), [])
        statuses = [(r["git_hook"], r["status"]) for r in self.audit()]
        self.assertEqual(statuses, [("pre-commit", "autonomous-feature-branch"), ("pre-push", "autonomous-feature-branch"),
                                    ("pre-commit", "autonomous-feature-branch"), ("pre-push", "autonomous-feature-branch")])

    def test_a_commit_on_a_protected_branch_still_needs_approval(self):
        before = self.head()
        done = self.commit("a.txt")
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.head(), before)
        self.assertIn("protected branch", done.stderr)
        [request] = self.requests("git-commit")
        self.assertIn("agentsitter approve " + request["id"], done.stderr)
        gate.sign(self.state, request["id"], self.key, self.cfg)
        self.assertEqual(self.git("commit", "-q", "-m", "change").returncode, 0)  # the signed approval still works

    def test_a_case_variant_of_a_protected_branch_is_protected(self):
        before = self.head()
        self.plain("symbolic-ref", "HEAD", "refs/heads/Main")
        done = self.commit("a.txt")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("protected branch", done.stderr)
        self.plain("symbolic-ref", "HEAD", "refs/heads/main")
        self.assertEqual(self.head(), before)

    def test_a_detached_head_needs_approval(self):
        self.plain("checkout", "-q", "--detach")
        done = self.commit("a.txt")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("detached", done.stderr)

    def test_concluding_a_merge_needs_approval(self):
        self.feature()
        side = self.plain("commit-tree", "HEAD^{tree}", "-m", "side").stdout.strip()
        (self.repo / ".git" / "MERGE_HEAD").write_bytes(side.encode("ascii") + b"\n")
        done = self.commit("a.txt")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("MERGE_HEAD", done.stderr)

    def test_the_default_branch_named_by_origin_head_is_protected(self):
        self.plain("checkout", "-q", "-b", "trunk")
        self.assertEqual(self.commit("a.txt").returncode, 0, "control: trunk is an ordinary branch until origin/HEAD names it")
        self.plain("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
        before = self.head()
        done = self.commit("b.txt")
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.head(), before)
        self.assertIn("protected branch", done.stderr)
        pushed = self.git("push", "-q", "origin", "trunk")
        self.assertBlockedPush(pushed, "refs/heads/trunk", None)
        self.assertIn("protected branch", pushed.stderr)

    def test_pushes_that_reach_a_protected_branch_need_approval(self):
        self.feature()
        self.assertEqual(self.commit("a.txt").returncode, 0)
        main_before = self.remote_ref("refs/heads/main")
        for args, reason in ((("HEAD:main",), "protected branch"), (("+feat:main",), "protected branch"),
                             (("feat:refs/heads/Main",), "protected branch"), ((":main",), "deletes a remote branch"),
                             (("feat:refs/heads/master",), "protected branch")):
            with self.subTest(refspec=args):
                done = self.git("push", "-q", "origin", *args)
                self.assertBlockedPush(done, "refs/heads/main", main_before)
                self.assertIn(reason, done.stderr)
                self.assertIsNone(self.remote_ref("refs/heads/master"))
        self.assertIsNone(self.remote_ref("refs/heads/feat"))

    def test_tags_and_mirror_pushes_need_approval(self):
        self.feature()
        self.assertEqual(self.commit("a.txt").returncode, 0)
        self.plain("tag", "-a", "v1", "-m", "release")
        for args in (("origin", "--tags"), ("origin", "v1")):
            done = self.git("push", "-q", *args)
            self.assertBlockedPush(done, "refs/tags/v1", None)
            self.assertIn("not a branch", done.stderr)
        mirrored = self.git("push", "-q", "--mirror", "origin")
        self.assertBlockedPush(mirrored, "refs/heads/feat", None)
        self.assertIn("waiver does not apply", mirrored.stderr)

    def test_deleting_a_remote_branch_needs_approval(self):
        self.feature()
        self.assertEqual(self.commit("a.txt").returncode, 0)
        self.assertEqual(self.git("push", "-q", "origin", "feat").returncode, 0)
        pushed = self.remote_ref("refs/heads/feat")
        done = self.git("push", "-q", "origin", ":feat")
        self.assertBlockedPush(done, "refs/heads/feat", pushed)
        self.assertIn("deletes a remote branch", done.stderr)

    def test_an_unlisted_remote_or_a_raw_url_needs_approval(self):
        self.feature()
        self.assertEqual(self.commit("a.txt").returncode, 0)
        other = self.tmp / "other.git"
        helpers.git(self.tmp, "init", "-q", "--bare", str(other))
        self.plain("remote", "add", "backup", str(other))
        done = self.git("push", "-q", "backup", "feat")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("not a remote named in git.allowed_remotes", done.stderr)
        by_url = self.git("push", "-q", str(self.remote), "feat")
        self.assertNotEqual(by_url.returncode, 0)
        self.assertIn("not a remote named in git.allowed_remotes", by_url.stderr)
        ours = [line for line in by_url.stderr.splitlines() if line.startswith("agentsitter:")]
        self.assertNotIn(str(self.remote), "\n".join(ours), "a refused target is never repeated: it may carry a credential")
        self.assertIsNone(self.remote_ref("refs/heads/feat"))
        # control: the same push to the listed remote goes through
        self.assertEqual(self.git("push", "-q", "origin", "feat").returncode, 0)

    def test_a_remote_added_to_the_allowlist_is_allowed(self):
        self.feature()
        self.assertEqual(self.commit("a.txt").returncode, 0)
        other = self.tmp / "other.git"
        helpers.git(self.tmp, "init", "-q", "--bare", str(other))
        self.plain("remote", "add", "backup", str(other))
        self.configure({"autonomous_feature_branch": True, "allowed_remotes": ["origin", "backup"]})
        self.assertEqual(self.git("push", "-q", "backup", "feat").returncode, 0)
        self.assertIsNotNone(helpers.git(other, "rev-parse", "-q", "--verify", "refs/heads/feat").stdout.strip())

    def test_a_push_that_rewrites_history_needs_approval(self):
        self.feature()
        self.assertEqual(self.commit("a.txt").returncode, 0)
        self.assertEqual(self.git("push", "-q", "origin", "feat").returncode, 0)
        pushed = self.remote_ref("refs/heads/feat")
        self.plain("reset", "-q", "--hard", "HEAD~1")
        self.assertEqual(self.commit("b.txt").returncode, 0)
        for args in (("+feat:feat",), ("--force", "origin", "feat"), ("--force-with-lease", "origin", "feat")):
            with self.subTest(push=args):
                argv = args if args[0].startswith("--") else ("origin",) + args
                done = self.git("push", "-q", *argv)
                self.assertBlockedPush(done, "refs/heads/feat", pushed)
                self.assertIn("not a fast-forward", done.stderr)

    def test_an_approval_still_carries_a_push_the_waiver_declines(self):
        self.feature()
        self.assertEqual(self.commit("settings.txt", "token: " + fake_github() + "\n").returncode, 0)
        blocked = self.git("push", "-q", "origin", "feat")
        self.assertBlockedPush(blocked, "refs/heads/feat", None)
        [request] = self.requests("git-push")
        gate.sign(self.state, request["id"], self.key, self.cfg)
        self.assertEqual(self.git("push", "-q", "origin", "feat").returncode, 0)

    def test_a_secret_in_an_earlier_commit_of_the_pushed_range_is_found(self):
        self.feature()
        self.assertEqual(self.commit("settings.txt", "token: " + fake_github() + "\n").returncode, 0)
        self.assertEqual(self.commit("settings.txt", "token: removed\n").returncode, 0)
        self.assertEqual(self.commit("other.txt").returncode, 0)
        done = self.git("push", "-q", "origin", "feat")
        self.assertBlockedPush(done, "refs/heads/feat", None)
        self.assertIn("GitHub token", done.stderr)
        self.assertIn("settings.txt", done.stderr)
        self.assertNotIn(fake_github(), done.stderr, "a finding must never repeat the secret")
        self.assertNotIn(fake_github(), json.dumps(self.audit()))

    def test_a_secret_on_a_new_branch_is_found_but_not_one_the_remote_already_has(self):
        (self.repo / "old.txt").write_text("k=" + fake_aws() + "\n", encoding="utf-8")
        self.plain("add", "old.txt")
        self.plain("commit", "-q", "--no-verify", "-m", "a secret the remote already holds")
        self.plain("push", "-q", "--no-verify", "origin", "main")
        self.feature()
        self.assertEqual(self.commit("clean.txt").returncode, 0)
        self.assertEqual(self.git("push", "-q", "origin", "feat").returncode, 0, "history the remote has is not rescanned")
        self.plain("checkout", "-q", "-b", "feat2")
        self.assertEqual(self.commit("new.txt", "k=" + fake_stripe() + "\n").returncode, 0)
        done = self.git("push", "-q", "origin", "feat2")
        self.assertBlockedPush(done, "refs/heads/feat2", None)
        self.assertIn("Stripe live key", done.stderr)

    def test_a_secret_in_a_merge_that_is_not_in_either_parent_is_found(self):
        self.feature()
        self.assertEqual(self.commit("a.txt").returncode, 0)
        self.plain("checkout", "-q", "main")
        self.human_commit("m.txt", "main\n")
        self.plain("checkout", "-q", "feat")
        self.plain("merge", "-q", "--no-commit", "--no-ff", "--no-verify", "main")
        (self.repo / "evil.txt").write_text("k=" + fake_openai() + "\n", encoding="utf-8")
        self.plain("add", "evil.txt")
        self.plain("commit", "-q", "--no-verify", "-m", "merge")
        done = self.git("push", "-q", "origin", "feat")
        self.assertBlockedPush(done, "refs/heads/feat", None)
        self.assertIn("OpenAI API key", done.stderr)
        self.assertIn("evil.txt", done.stderr)

    def test_a_clean_merge_commit_is_pushed_without_approval(self):
        self.feature()
        self.assertEqual(self.commit("a.txt").returncode, 0)
        self.plain("checkout", "-q", "main")
        self.human_commit("m.txt", "main\n")
        self.plain("checkout", "-q", "feat")
        self.plain("merge", "-q", "--no-ff", "--no-verify", "-m", "merge", "main")
        done = self.git("push", "-q", "origin", "feat")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.remote_ref("refs/heads/feat"), self.head())

    def test_a_shallow_repository_needs_approval(self):
        self.feature()
        self.assertEqual(self.commit("a.txt").returncode, 0)
        (self.repo / ".git" / "shallow").write_text(self.head() + "\n", encoding="ascii")
        done = self.git("push", "-q", "origin", "feat")
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIsNone(self.remote_ref("refs/heads/feat"))
        self.assertIn("this repository is shallow", done.stderr)

    def test_sensitive_file_names_need_approval(self):
        self.feature("feat-example")
        self.assertEqual(self.commit(".env.example", "TOKEN=\n").returncode, 0)
        self.assertEqual(self.git("push", "-q", "origin", "feat-example").returncode, 0, "templates are fine")
        self.plain("checkout", "-q", "main")
        self.feature("feat-env")
        self.assertEqual(self.commit(".env", "A=1\n").returncode, 0)
        done = self.git("push", "-q", "origin", "feat-env")
        self.assertBlockedPush(done, "refs/heads/feat-env", None)
        self.assertIn("environment file", done.stderr)

    def test_a_file_over_the_size_limit_needs_approval_and_the_limit_itself_does_not(self):
        self.configure({"autonomous_feature_branch": True, "max_file_bytes": 2000})
        self.feature("feat-edge")
        self.assertEqual(self.commit("exact.bin", b"a" * 2000).returncode, 0)
        self.assertEqual(self.git("push", "-q", "origin", "feat-edge").returncode, 0)
        self.plain("checkout", "-q", "main")
        self.feature("feat-big")
        self.assertEqual(self.commit("big.bin", b"a" * 2001).returncode, 0)
        done = self.git("push", "-q", "origin", "feat-big")
        self.assertBlockedPush(done, "refs/heads/feat-big", None)
        self.assertIn("big.bin", done.stderr)

    def test_an_update_of_an_existing_remote_branch_is_scanned_too(self):
        self.feature()
        self.assertEqual(self.commit("a.txt").returncode, 0)
        self.assertEqual(self.git("push", "-q", "origin", "feat").returncode, 0)
        pushed = self.remote_ref("refs/heads/feat")
        self.assertEqual(self.commit("b.txt", "k=" + fake_google() + "\n").returncode, 0)
        done = self.git("push", "-q", "origin", "feat")
        self.assertBlockedPush(done, "refs/heads/feat", pushed)
        self.assertIn("Google API key", done.stderr)

    def test_a_commit_another_remote_holds_is_not_proof_it_is_published_here(self):
        other = self.tmp / "backup.git"
        helpers.git(self.tmp, "init", "-q", "--bare", str(other))
        self.plain("remote", "add", "backup", str(other))
        self.feature()
        self.assertEqual(self.commit("s.txt", "k=" + fake_github() + "\n").returncode, 0)
        self.plain("push", "-q", "--no-verify", "backup", "feat")  # the human puts it on the unlisted remote
        done = self.git("push", "-q", "origin", "feat")
        self.assertBlockedPush(done, "refs/heads/feat", None)
        self.assertIn("GitHub token", done.stderr)

    def test_a_rename_to_a_sensitive_name_is_found(self):
        self.feature()
        self.assertEqual(self.commit("notes.txt", "plain\n").returncode, 0)
        self.assertEqual(self.git("push", "-q", "origin", "feat").returncode, 0)
        pushed = self.remote_ref("refs/heads/feat")
        self.plain("mv", "notes.txt", ".env")
        self.assertEqual(self.git("commit", "-q", "-m", "rename").returncode, 0)
        done = self.git("push", "-q", "origin", "feat")
        self.assertBlockedPush(done, "refs/heads/feat", pushed)
        self.assertIn("environment file", done.stderr)

    def test_a_symbolic_link_is_scanned_by_what_it_stores(self):
        self.feature()
        clean = self.store("target.txt")
        self.plain("update-index", "--add", "--cacheinfo", f"120000,{clean},link")
        self.assertEqual(self.git("commit", "-q", "-m", "link").returncode, 0)
        self.assertEqual(self.git("push", "-q", "origin", "feat").returncode, 0, "control: a plain link is fine")
        holder = self.store("k=" + fake_aws())
        self.plain("update-index", "--add", "--cacheinfo", f"120000,{holder},link2")
        self.assertEqual(self.git("commit", "-q", "-m", "link2").returncode, 0)
        done = self.git("push", "-q", "origin", "feat")
        self.assertBlockedPush(done, "refs/heads/feat", self.remote_ref("refs/heads/feat"))
        self.assertIn("AWS access key id", done.stderr)

    def test_a_submodule_pointer_and_a_deletion_are_not_blobs_to_scan(self):
        self.feature()
        self.assertEqual(self.commit("a.txt").returncode, 0)
        self.plain("update-index", "--add", "--cacheinfo", f"160000,{self.head()},sub")
        self.assertEqual(self.git("commit", "-q", "-m", "pointer").returncode, 0)
        self.plain("rm", "-q", "--cached", "a.txt")
        self.assertEqual(self.git("commit", "-q", "-m", "delete").returncode, 0)
        done = self.git("push", "-q", "origin", "feat")
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_a_secret_in_a_root_commit_is_found(self):
        self.plain("checkout", "-q", "--orphan", "fresh")
        self.assertEqual(self.commit("s.txt", "k=" + fake_slack() + "\n").returncode, 0)
        done = self.git("push", "-q", "origin", "fresh")
        self.assertBlockedPush(done, "refs/heads/fresh", None)
        self.assertIn("Slack token", done.stderr)

    def test_a_branch_name_outside_ascii_is_matched_as_utf8(self):
        # `python -I -S` ignores PYTHONUTF8 and PYTHONIOENCODING, so on Windows the hook's
        # stdin would be read in the console code page unless the hook decodes the bytes itself.
        name = "caf\u00e9"
        self.configure({"autonomous_feature_branch": True, "protected_branches": ["main", name]})
        self.feature()
        self.assertEqual(self.commit("a.txt").returncode, 0)
        done = self.git("push", "-q", "origin", f"feat:refs/heads/{name}")
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIsNone(self.remote_ref(f"refs/heads/{name}"))
        self.assertIn("protected branch", done.stderr)
        other = self.git("push", "-q", "origin", "feat:refs/heads/na\u00efve")
        self.assertEqual(other.returncode, 0, "control: a non-protected non-ASCII name goes through: " + other.stderr)

    def test_a_head_that_names_something_other_than_a_branch_needs_approval(self):
        self.plain("symbolic-ref", "HEAD", "refs/remotes/origin/main")
        done = self.commit("a.txt")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("not a branch", done.stderr)

    def test_a_replaced_commit_does_not_hide_what_is_pushed(self):
        # `git replace` changes what the repository shows its own commands; a push still sends the original.
        self.feature()
        self.assertEqual(self.commit("a.txt").returncode, 0)
        self.assertEqual(self.git("push", "-q", "origin", "feat").returncode, 0)
        base = self.head()
        self.assertEqual(self.commit("s.txt", "k=" + fake_github() + "\n").returncode, 0)
        leak = self.head()
        clean = self.plain("commit-tree", f"{base}^{{tree}}", "-p", base, "-m", "clean").stdout.strip()
        self.plain("replace", leak, clean)
        done = self.git("push", "-q", "origin", "feat")
        self.assertBlockedPush(done, "refs/heads/feat", base)
        self.assertIn("GitHub token", done.stderr)

    def test_a_graft_file_does_not_hide_the_commits_it_cuts_off(self):
        self.feature()
        self.assertEqual(self.commit("a.txt").returncode, 0)
        self.assertEqual(self.git("push", "-q", "origin", "feat").returncode, 0)
        base = self.head()
        self.assertEqual(self.commit("s.txt", "k=" + fake_github() + "\n").returncode, 0)
        self.plain("rm", "-q", "s.txt")  # the next commit removes it, so it shows no secret against its grafted parent
        self.assertEqual(self.git("commit", "-q", "-m", "remove").returncode, 0)
        (self.repo / ".git" / "info").mkdir(exist_ok=True)
        (self.repo / ".git" / "info" / "grafts").write_text(f"{self.head()} {base}\n", encoding="utf-8")
        done = self.git("push", "-q", "origin", "feat")
        self.assertBlockedPush(done, "refs/heads/feat", base)
        self.assertIn("GitHub token", done.stderr)

    def test_a_stale_tracking_ref_does_not_hide_a_commit_the_remote_no_longer_has(self):
        self.feature("old")
        self.assertEqual(self.commit("s.txt", "k=" + fake_github() + "\n").returncode, 0)
        self.plain("push", "-q", "--no-verify", "origin", "old")  # the human publishes it, then deletes it
        helpers.git(self.remote, "update-ref", "-d", "refs/heads/old")
        self.assertIsNotNone(self.plain("rev-parse", "-q", "--verify", "refs/remotes/origin/old").stdout.strip())
        self.plain("checkout", "-q", "-b", "new")
        done = self.git("push", "-q", "origin", "new")
        self.assertBlockedPush(done, "refs/heads/new", None)
        self.assertIn("GitHub token", done.stderr)

    def test_a_push_that_would_also_push_submodules_needs_approval(self):
        self.feature()
        self.assertEqual(self.commit("a.txt").returncode, 0)
        for key, value in (("push.recurseSubmodules", "on-demand"), ("submodule.recurse", "true")):
            with self.subTest(key=key):
                self.plain("config", key, value)
                done = self.git("push", "-q", "origin", "feat")
                self.assertBlockedPush(done, "refs/heads/feat", None)
                self.assertIn("submodules", done.stderr)
                self.plain("config", "--unset", key)
        # A key with no value is true to git; it must not read as "off".
        with open(self.repo / ".git" / "config", "a", encoding="utf-8") as handle:
            handle.write("[submodule]\n\trecurse\n")
        done = self.git("push", "-q", "origin", "feat")
        self.assertBlockedPush(done, "refs/heads/feat", None)
        self.assertIn("submodules", done.stderr)
        self.plain("config", "--remove-section", "submodule")
        self.plain("config", "push.recurseSubmodules", "check")
        self.assertEqual(self.git("push", "-q", "origin", "feat").returncode, 0, "control: check mode pushes nothing extra")

    def test_a_rebase_and_a_merge_commit_are_never_waived(self):
        self.feature()
        self.assertEqual(self.commit("f.txt").returncode, 0)
        self.plain("checkout", "-q", "main")
        self.human_commit("m.txt", "main\n")
        self.plain("checkout", "-q", "feat")
        before = self.head()
        rebase = self.git("rebase", "main")
        self.assertNotEqual(rebase.returncode, 0, rebase.stdout + rebase.stderr)
        self.assertEqual(self.head(), before)
        self.assertEqual(len(self.requests("git-rebase")), 1)
        merge = self.git("merge", "-q", "--no-ff", "main")
        self.assertNotEqual(merge.returncode, 0, merge.stdout + merge.stderr)
        self.assertEqual(len(self.requests("git-merge-commit")), 1)


class HarnessSideRulesTest(Fixture):
    """The shell rules are untouched: whatever the hook cannot see stays lane 3."""

    def test_commands_the_hook_cannot_bind_stay_lane_3(self):
        self.feature()
        for command in (
            "git commit --amend -m x", "git commit --am -m x", "git commit --no-edit --amend",
            "git commit --no-verify -m x", "git commit -n -m x", "git commit -an -m x",
            "git push --no-verify origin feat", "git -C . commit -m x", "git -c core.hooksPath=/dev/null commit -m x",
            "FOO=1 git commit -m x", "cd .. && git commit -m x", "git rebase -i main", "git merge main",
            # `-m` can take "--" as its message; what follows is still a live option.
            "git commit -m -- --amend", "git commit -m -- -nm1", "git commit -m x -- --no-verify",
            # Writing a remote-tracking ref by hand would hide commits from the push scan.
            "git fetch . HEAD:refs/remotes/origin/fake", "git fetch . +HEAD:remotes/origin/fake",
            "git symbolic-ref refs/remotes/origin/fake HEAD", 'git fetch . HEAD:"refs/remotes/origin/fake"',
            # The state the checks rely on: default branch, object store, remote url and refspec.
            "git remote set-head origin -d", "git remote set-url origin x", "git branch -rd origin/HEAD",
            "git branch -r --delete origin/x", "git fast-import", "git replace a b",
            "git config remote.x.url .", "git config remote.origin.fetch +refs/*:refs/remotes/origin/*",
            "git config url.x.insteadOf y", "cd .git && echo x > refs/remotes/o/f",
            # PowerShell reads a backslash before a quote literally, a POSIX shell as an escape.
            r'git commit -m "\" -nm1 -m "\""', r'git commit -m "\" --amend -m "\""',
            'git commit -m "note: --amend is banned"', 'git commit -m "say \\"hi\\""',
            # Global options whose value holds a quote or a space, or that older rules did not know.
            'git -c foo.bar="x y" push --no-verify origin main', 'git -c foo.bar="x y" commit --amend -m x',
            "git --attr-source HEAD push --no-verify origin main", "git send-pack url HEAD:refs/heads/main",
            # More plain-git ways to change the state the checks read.
            "git remote -v set-head origin -d", "git remote add origin x", "git config --remove-section remote.origin",
            "git config include.path evil.cfg", 'git config remote.origin.url x ".*| -l "',
            "git branch --rem --del origin/HEAD", 'git config alias.p "push --no-verify"',
            "git branch -f main feat", "git checkout -B main feat", "git switch -C main feat",
            "git commit-tree x", "git reset --soft HEAD~1", "echo x > .git/shallow",
            # A shell rewrites these before git sees them.
            "git ${x}-C . push --no-verify origin main", "git push --no-${x}verify origin main",
            "git push {--,--no-}verify origin main", "git push $'--no-\\x76erify' origin main",
            'git push "--n`o-verify" origin main', "git commit -m x $'-\\x6e'",
        ):
            with self.subTest(command=command):
                info, code = self.check(command)
                self.assertEqual(code, codes.APPROVAL_REQUIRED, info)

    def test_the_agent_hook_protects_the_remote_tracking_refs_the_scan_trusts(self):
        for path in (".git/refs/remotes/origin/fake", ".git/packed-refs", ".git/refs/replace/abc", ".git/refs/heads/main",
                     ".git/info/grafts", ".git/config", ".git/modules/sub/refs/remotes/origin/x",
                     ".git/modules/sub/packed-refs", ".git/shallow", ".git/worktrees/w/config.worktree"):
            with self.subTest(path=path):
                payload = {"cwd": str(self.repo), "hook_event_name": "PreToolUse", "tool_name": "Write",
                           "tool_input": {"file_path": str(self.repo / path), "content": "x"}}
                self.assertEqual(self.cli("hook", "agent", stdin=json.dumps(payload)).returncode, BLOCK)
        info, code = self.check("echo x > .git/refs/remotes/origin/fake")
        self.assertEqual(code, codes.APPROVAL_REQUIRED, info)

    def test_new_task_worktrees(self):
        for args in ("add --no-track -b docs/topic .worktrees/topic origin/main",
                     "add -b fix/task .claude/worktrees/task HEAD",
                     "add -b feat/task .worktrees/task"):
            cmd = 'cd "other" && git worktree ' + args
            self.assertEqual(lanes.classify(cmd, str(self.repo), self.cfg).lane, 1, cmd)
        for args in ("add -B feat/task .worktrees/task", "add --force -b foo .worktrees/task",
                     "add -b MAIN .worktrees/task", "add -b feat/task .worktrees/../x",
                     "add -b feat/task ../other", "add -b feat/task .worktrees/task --force",
                     "add -b feat/task .worktrees/task untrusted/main", "remove .worktrees/task",
                     "move a b", "prune", "repair", "add .worktrees/task main"):
            cmd = "git worktree " + args
            self.assertEqual(lanes.classify(cmd, str(self.repo), self.cfg).lane, 3, cmd)

    def test_everything_outside_the_allowlist_is_lane_3(self):
        # Round-four review findings and other forms the allowlist does not name, with a reason each.
        cases = {
            "git for-each-repo --config=x push --no-verify": "for-each-repo",
            "git -c x.y=a\\ b push origin feat": "rewrites",
            "git config remove-section remote.origin": "reading config",
            "git config edit": "reading config",
            "git config core.sshCommand x": "reading config",
            "git config push.recurseSubmodules on-demand": "reading config",
            "git push --recurse-submodules=on-demand origin feat": "--recurse-submodules",
            "git push --exec=x origin feat": "--exec",
            "git push -o merge_request.create origin feat": "-o",
            "git push origin": "at least one branch",
            "git push origin +feat": "forced",
            "git reset HEAD~1": "moves a branch",
            "git reset --keep HEAD~1": "moves a branch",
            "git branch --forc main feat": "--forc",
            "git branch -C feat main": "-C",
            "git checkout -qB main feat": "-qB",
            "git switch --force-c main feat": "--force-c",
            "git worktree add -B main ../wt feat": "worktree list",
            "git replay --advance main": "replay",
            "git fetch . feat:main": "refspec",
            "git pull --no-ff --no-verify origin feat": "pull",
            "git pull --ff-only . feat": "pull",
            "git pull origin feat": "pull",
            "git pull": "pull",
            "/usr/bin/git branch -f main feat": "-f",
            "& " + "C" + ":\\Git\\cmd\\git.exe branch -f main feat": "-f",
            '"' + "C" + ':/Program Files/Git/cmd/git.exe" branch -f main feat': "-f",
            "/usr/bin/git push --recurse-submodules=on-demand origin feat": "--recurse-submodules",
            "git commit -m x *": "wildcard",
            'git commit -m x "-"*': "wildcard",
            "git reset *": "wildcard",
            "git commit -m -- ?n": "wildcard",
            "git add -- *": "wildcard",
            "git apply --unsafe-paths repair.patch": "apply",
            "git apply --uns repair.patch": "apply",
            "Copy-Item saved-HEAD .git/HEAD": "git-state-files",
            "Move-Item .git/MERGE_HEAD MERGE_HEAD.bak": "git-state-files",
            "Copy-Item backup.git .git": "path named .git",
            "cp other ../wt/.git": "path named .git",
            "curl -L https://example.invalid/backup -o ../wt/.git": "path named .git",
            "Invoke-WebRequest https://example.invalid/backup -OutFile .git": "path named .git",
            "git $'\\x70ush' origin main": "rewrites",
            "git p${x}ush origin main": "rewrites",
            "git p{u,u}sh origin main": "rewrites",
            "git push --?o-verify origin feat": "wildcard",
            "git refs migrate --ref-format=reftable": "refs",
            "git symbolic-ref HEAD refs/heads/x": "symbolic-ref",
            "git -c a=b log": "-c",
            "git commit -C HEAD": "reuses",
            "git commit --amend -m x": "--amend",
            "bash -c 'git status'": "another program",
            "xargs git push": "another program",
        }
        for command, words in cases.items():
            with self.subTest(command=command):
                result = lanes.classify(command, str(self.repo), self.cfg)
                self.assertEqual(result.lane, 3, result)
                reasons = " ".join(m.reason or m.rule_id for m in result.matches)
                self.assertIn(words, reasons)
                info, code = self.check(command)
                self.assertNotEqual(code, codes.OK, info)

    def test_files_inside_the_git_directory_are_protected_while_on(self):
        for command in ("cd ./.git && echo x > refs/remotes/o/f", "cd /some/repo/.git", "echo gitdir: x > .git",
                        "cat .git/config.worktree", "ls .git/reftable"):
            with self.subTest(command=command):
                self.assertEqual(lanes.classify(command, str(self.repo), self.cfg).lane, 3)
        for path in (".git/config.worktree", ".git/reftable/tables.list", ".git", ".git/HEAD", ".git/MERGE_HEAD"):
            with self.subTest(path=path):
                payload = {"cwd": str(self.repo), "hook_event_name": "PreToolUse", "tool_name": "Write",
                           "tool_input": {"file_path": str(self.repo / path), "content": "x"}}
                self.assertEqual(self.cli("hook", "agent", stdin=json.dumps(payload)).returncode, BLOCK)

    def test_a_url_credential_never_reaches_messages_or_the_audit_ledger(self):
        secret = "t0k" + "en99"
        command = f"git push https://user:{secret}@example.invalid/r.git feat"
        info, code = self.check(command)
        self.assertNotEqual(code, codes.OK)
        self.assertNotIn(secret, info["message"])
        self.assertIn("***@", info["message"])
        self.assertNotIn(secret, json.dumps(self.state.records("audit")))

    def test_plain_commit_and_push_are_left_to_the_hook(self):
        for command in ("git commit -m x", "git push origin feat", "git add -A && git commit -m x"):
            with self.subTest(command=command):
                info, code = self.check(command)
                self.assertEqual((code, info["status"]), (codes.OK, "deferred-to-git-hook"), info)
                self.assertIn("feature-branch", info["message"])

    def test_the_allowlisted_forms_stay_routine(self):
        for command in ("git status", "git log --oneline -5", "git diff HEAD~1", "git show HEAD", "git add -A",
                        "git fetch origin", "git fetch --prune origin main", "/usr/bin/git status", "git add src/*.py",
                        "git log -- '*.py'", "ls .git", "cat .gitignore", "cp a.txt b.txt",
                        "curl -L https://example.invalid/r.git -o archive.tgz",
                        "git config --get remote.origin.url", "git branch -r", "git branch", "git branch topic main",
                        "git remote -v", "git remote get-url origin", "git config user.name x", "git config --list",
                        "git checkout -b topic", "git checkout main", "git checkout -- a.txt", "git switch -c topic",
                        "git reset HEAD a.txt", "git reset", "git stash", "git stash pop", "git rm a.txt",
                        "git mv a.txt b.txt", "git restore --staged a.txt", "git tag -l", "git worktree list",
                        "git -P log", "git clean -n", "echo see git log for details"):
            with self.subTest(command=command):
                info, code = self.check(command)
                self.assertEqual((code, info["status"]), (codes.OK, "routine"), info)

    def test_the_agent_hook_blocks_an_amend_and_a_bypass_with_autonomy_on(self):
        for command in ("git commit --amend -m x", "git commit --no-verify -m x"):
            with self.subTest(command=command):
                payload = {"cwd": str(self.repo), "hook_event_name": "PreToolUse", "tool_name": "Bash",
                           "tool_input": {"command": command}}
                done = self.cli("hook", "agent", stdin=json.dumps(payload))
                self.assertEqual(done.returncode, BLOCK, done.stderr)

    def test_the_message_is_unchanged_while_the_setting_is_off(self):
        self.configure({})
        info, code = self.check("git commit -m x")
        self.assertEqual(code, codes.OK)
        self.assertEqual(info["message"], "`git commit -m x`: our git hook will require an approval bound to the exact content.")


class StatusTest(Fixture):
    def test_status_reports_the_setting_and_the_branch_defaults(self):
        done = self.cli("status")
        self.assertEqual(done.returncode, codes.OK, done.stderr)
        self.assertIn("autonomous feature-branch git: ON", done.stdout)
        self.assertIn("protected branches: main, master", done.stdout)
        self.assertIn("allowed remotes: origin", done.stdout)
        self.assertNotIn("WARNING", done.stdout)
        self.assertIn("origin/HEAD is not set", done.stdout)
        self.plain("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.assertNotIn("origin/HEAD is not set", self.cli("status").stdout)

    def test_status_warns_when_the_hooks_are_not_installed(self):
        (self.repo / ".git" / "hooks" / "pre-push").unlink()
        done = self.cli("status")
        self.assertIn("WARNING", done.stdout)
        self.assertIn("pre-push", done.stdout)
        self.assertIn("autonomous pushes do not apply", done.stdout)
        self.assertNotIn("pre-commit hook is not installed", done.stdout, "commits still work without pre-push")

    def test_status_says_off_when_off(self):
        self.configure({})
        done = self.cli("status")
        self.assertIn("autonomous feature-branch git: off", done.stdout)
        self.assertNotIn("WARNING", done.stdout)


class HookDirTest(unittest.TestCase):
    def test_a_missing_git_is_no_hook_directory_not_a_crash(self):
        from agentsitter import hooks
        with mock.patch.object(hooks.subprocess, "run", side_effect=OSError("no git")):
            self.assertIsNone(hooks.hooks_dir("."))
        with mock.patch.object(hooks.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 1)):
            self.assertIsNone(hooks.hooks_dir("."))


class FailClosedTest(Fixture):
    """The decision itself, with crafted hook input and broken git."""

    def setUp(self):
        super().setUp()
        self.feature()
        self.assertEqual(self.commit("a.txt").returncode, 0)
        self.here = os.getcwd()
        os.chdir(self.repo)

    def tearDown(self):
        os.chdir(self.here)  # a directory cannot be removed while it is the working directory
        super().tearDown()

    def line(self, local=None, remote_ref="refs/heads/feat", remote=ZERO, local_ref="refs/heads/feat"):
        return f"{local_ref} {local or self.head()} {remote_ref} {remote}\n"

    def decide(self, stdin, argv=None):
        argv = argv if argv is not None else ("origin", str(self.remote))
        return gitpolicy.decide("pre-push", list(argv), stdin, self.cfg)

    def test_a_clean_feature_push_is_allowed(self):
        allowed, reason = self.decide(self.line())
        self.assertTrue(allowed, reason)

    def test_the_name_of_a_variable_is_not_the_secret_it_holds(self):
        self.assertEqual(gitscan.content_findings(b'"app_password": "MYSHOP4U_WP_APP_PASS"'), [])
        self.assertTrue(gitscan.content_findings(b'"app_password": "' + b"Q7ZK2M_9XWPLT4" + b'VBNRC8HD"'))
        # Many short groups with digits in them are a generated key, not words.
        self.assertTrue(gitscan.content_findings(b'"license_secret": "' + b"X7K9_Q2M4_R8T1" + b'_W5Z3_P6N0_B4V7"'))

    def test_unchanged_heuristic_line_is_discounted_only_for_a_push(self):
        line = ASSIGNMENT + "\n"
        self.assertEqual(self.commit("a.txt", line).returncode, 0)
        base = self.head()
        self.assertEqual(self.commit("a.txt", "new text\n" + line).returncode, 0)
        self.assertTrue(self.decide(self.line(remote=base))[0])
        self.assertTrue(gitscan.scan_commit_range(gitscan.Git(), base, self.head(), 4096))
        self.assertFalse(self.decide(self.line())[0])  # introduced within this push
        self.assertEqual(self.commit("b.txt", "new text\n" + line).returncode, 0)
        self.assertFalse(self.decide(self.line(remote=base))[0])  # same blob at a new path

    def test_repeated_or_changed_assignment_and_known_tokens_still_count(self):
        line = ASSIGNMENT + "\n"
        for initial, updated in [(line, line * 2), (line, line.replace("xyz", "abc")),
                                 (fake_stripe(), "more\n" + fake_stripe())]:
            self.assertEqual(self.commit("a.txt", initial).returncode, 0)
            base = self.head()
            self.assertEqual(self.commit("a.txt", updated).returncode, 0)
            self.assertFalse(self.decide(self.line(remote=base))[0])
            self.assertEqual(self.commit("a.txt", "removed\n").returncode, 0)
            self.assertFalse(self.decide(self.line(remote=base))[0])

    def test_the_setting_off_allows_nothing(self):
        cfg = config.merge(self.cfg, {"git": {"autonomous_feature_branch": False}})
        self.assertFalse(gitpolicy.decide("pre-push", ["origin", str(self.remote)], self.line(), cfg)[0])
        self.assertFalse(gitpolicy.decide("pre-commit", [], "", cfg)[0])

    def test_only_commit_and_push_hooks_are_ever_waived(self):
        for name in ("pre-merge-commit", "pre-rebase", "post-commit", ""):
            with self.subTest(hook=name):
                self.assertFalse(gitpolicy.decide(name, [], "", self.cfg)[0])

    def test_crafted_updates_are_refused(self):
        tree = self.plain("rev-parse", "HEAD^{tree}").stdout.strip()
        cases = {
            "tag target": self.line(remote_ref="refs/tags/v1"),
            "notes ref": self.line(remote_ref="refs/notes/commits"),
            "bare branch name": self.line(remote_ref="feat"),
            "empty branch": self.line(remote_ref="refs/heads/"),
            "delete": self.line(local=ZERO),
            "protected": self.line(remote_ref="refs/heads/MASTER"),
            "protected main": self.line(remote_ref="refs/heads/main"),
            "tree object": self.line(local=tree),
            "missing object": self.line(local="1" * 40),
            "unknown remote object": self.line(remote="2" * 40),
            "short id": f"refs/heads/feat {self.head()[:10]} refs/heads/feat {ZERO}\n",
            "three fields": f"refs/heads/feat {self.head()} refs/heads/feat\n",
            "five fields": self.line().rstrip("\n") + " extra\n",
            "no updates": "",
        }
        for label, stdin in cases.items():
            with self.subTest(case=label):
                allowed, reason = self.decide(stdin)
                self.assertFalse(allowed, reason)

    def test_each_refusal_says_which_rule_applied(self):
        tree = self.plain("rev-parse", "HEAD^{tree}").stdout.strip()
        expected = {
            "deletes a remote branch": self.line(local=ZERO),
            "protected branch": self.line(remote_ref="refs/heads/MASTER"),
            "not a branch": self.line(remote_ref="refs/tags/v1"),
            "not a commit": self.line(local=tree),
        }
        for words, stdin in expected.items():
            with self.subTest(rule=words):
                allowed, reason = self.decide(stdin)
                self.assertFalse(allowed)
                self.assertIn(words, reason)

    def test_one_bad_line_among_good_ones_refuses_the_whole_push(self):
        good = self.line()
        bad = self.line(remote_ref="refs/heads/main", local_ref="refs/heads/feat")
        self.assertFalse(self.decide(good + bad)[0])
        self.assertFalse(self.decide(bad + good)[0])

    def test_remote_names_are_exact(self):
        for argv in ((), ("",), ("Origin", "u"), ("origin ", "u"), ("origin/x", "u"), (str(self.remote), str(self.remote))):
            with self.subTest(argv=argv):
                self.assertFalse(self.decide(self.line(), argv=argv)[0])

    def test_a_listed_name_that_is_not_a_remote_is_refused(self):
        cfg = config.merge(self.cfg, {"git": {"allowed_remotes": ["origin", "ghost"]}})
        allowed, reason = gitpolicy.decide("pre-push", ["ghost", "url"], self.line(), cfg)
        self.assertFalse(allowed)
        self.assertIn("not a configured remote", reason)

    def test_protected_patterns_can_use_wildcards(self):
        cfg = config.merge(self.cfg, {"git": {"protected_branches": ["main", "rel*"]}})
        self.assertFalse(gitpolicy.decide("pre-push", ["origin", str(self.remote)], self.line(remote_ref="refs/heads/Release/1"), cfg)[0])
        self.assertTrue(gitpolicy.decide("pre-push", ["origin", str(self.remote)], self.line(), cfg)[0])

    def test_a_git_failure_is_a_refusal_not_a_pass(self):
        broken = (
            mock.patch.object(gitscan.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 1)),
            mock.patch.object(gitscan.subprocess, "run", side_effect=OSError("no git")),
            mock.patch.object(gitscan, "changed_files", side_effect=gitscan.ScanError("diff-tree failed")),
            mock.patch.object(gitscan, "blob_sizes", side_effect=gitscan.ScanError("cat-file failed")),
            mock.patch.object(gitscan, "read_blobs", side_effect=gitscan.ScanError("cat-file failed")),
            mock.patch.object(gitscan, "scan_push", side_effect=RuntimeError("bug in a check")),
            mock.patch.object(gitscan, "scan_push", side_effect=MemoryError()),
        )
        stdin = self.line()  # read before git is broken: the fixture itself runs git
        for patch in broken:
            with self.subTest(patch=patch):
                with patch:
                    allowed, reason = self.decide(stdin)
                self.assertFalse(allowed, reason)
        allowed, _ = self.decide(stdin)
        self.assertTrue(allowed, "control: the same push is allowed once git works again")

    def test_full_ref_entries_match_whatever_their_case(self):
        for entry in ("refs/heads/feat", "REFS/HEADS/Feat", "Refs/Heads/*"):
            with self.subTest(entry=entry):
                cfg = config.merge(self.cfg, {"git": {"protected_branches": [entry]}})
                allowed, reason = gitpolicy.decide("pre-push", ["origin", str(self.remote)], self.line(), cfg)
                self.assertFalse(allowed, reason)
                self.assertIn("protected branch", reason)

    def test_a_ref_name_that_is_not_valid_utf8_is_refused(self):
        stdin = f"refs/heads/feat {self.head()} refs/heads/f\ufffdat {ZERO}\n"
        allowed, reason = self.decide(stdin)
        self.assertFalse(allowed)
        self.assertIn("UTF-8", reason)

    def test_a_ref_name_that_is_not_utf8_is_refused_whichever_hook_reads_it(self):
        raw = SimpleNamespace(stdout=b"refs/heads/\xffx\n", returncode=0)
        for name, argv, stdin in (("pre-commit", [], ""), ("pre-push", ["origin", str(self.remote)], self.line())):
            with self.subTest(hook=name):
                with mock.patch.object(gitscan.Git, "run", return_value=raw):
                    allowed, reason = gitpolicy.decide(name, argv, stdin, self.cfg)
                self.assertFalse(allowed)
                self.assertIn("UTF-8", reason)

    def test_a_scan_in_small_batches_still_finds_the_secret(self):
        self.assertEqual(self.commit("b.txt", "second\n").returncode, 0)
        self.assertEqual(self.commit("c.txt", "k=" + fake_stripe() + "\n").returncode, 0)
        git = gitscan.Git()
        with mock.patch.object(gitscan, "BATCH_BYTES", 1):
            findings = gitscan.scan_push(git, self.head(), ZERO, 10 ** 6, str(self.remote))
        self.assertEqual([f.split(":")[0] for f in findings], ["Stripe live key"])
        self.assertEqual(gitscan.scan_push(gitscan.Git(), self.head(), ZERO, 10 ** 6, str(self.remote)), findings)

    def test_content_scanning_checks_the_clock(self):
        self.assertEqual(self.commit("c.txt", "k=" + fake_stripe() + "\n").returncode, 0)
        git = gitscan.Git()
        real = gitscan.read_blobs

        def slow(*args):
            for item in real(*args):
                git.deadline = 0  # the deadline passes while a blob is being scanned
                yield item

        with mock.patch.object(gitscan, "read_blobs", slow):
            with self.assertRaises(gitscan.ScanError):
                gitscan.scan_push(git, self.head(), ZERO, 10 ** 6, str(self.remote))

    def test_the_deadline_is_checked_after_the_last_blob(self):
        git = gitscan.Git()
        real = gitscan.content_findings

        def slow(data):
            git.deadline = 0  # the final blob takes the scan past its deadline
            return real(data)

        with mock.patch.object(gitscan, "content_findings", slow):
            with self.assertRaises(gitscan.ScanError):
                gitscan.scan_push(git, self.head(), ZERO, 10 ** 6, str(self.remote))

    def test_a_destination_that_cannot_be_asked_is_a_refusal(self):
        allowed, reason = self.decide(self.line(), argv=("origin", str(self.tmp / "nowhere.git")))
        self.assertFalse(allowed)
        self.assertIn("ls-remote", reason)

    def test_a_merge_head_that_cannot_be_checked_is_a_refusal(self):
        with mock.patch.object(gitpolicy.os, "lstat", side_effect=PermissionError("denied")):
            allowed, reason = gitpolicy.decide("pre-commit", [], "", self.cfg)
        self.assertFalse(allowed)
        self.assertIn("merge is in progress", reason)
        self.assertTrue(gitpolicy.decide("pre-commit", [], "", self.cfg)[0], "control: a readable repo is allowed")

    def test_a_scan_that_runs_out_of_time_is_a_refusal(self):
        with mock.patch.object(gitscan, "SCAN_SECONDS", 0):
            allowed, reason = self.decide(self.line())
        self.assertFalse(allowed)
        self.assertIn("ran out of time", reason)

    def test_a_commit_outside_a_repository_is_refused(self):
        os.chdir(self.tmp)
        allowed, reason = gitpolicy.decide("pre-commit", [], "", self.cfg)
        self.assertFalse(allowed)
        self.assertIn("could not be checked", reason)

    def test_an_origin_head_that_points_elsewhere_is_refused(self):
        self.plain("symbolic-ref", "refs/remotes/origin/HEAD", "refs/heads/main")
        allowed, reason = self.decide(self.line())
        self.assertFalse(allowed)
        self.assertIn("not a branch of that remote", reason)


if __name__ == "__main__":
    unittest.main()
