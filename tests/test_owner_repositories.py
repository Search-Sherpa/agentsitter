"""Owner mode: repositories in which merges of the default branch and reviewed PR merges need no signature.

Real git, the real hooks and stub advisor CLIs, as in test_autonomous_git. `gh` is never run:
the tests ask what the shell rules decide about it.
"""

import io
import json
import os
import time
import unittest
from unittest import mock

from agentsitter import cli, codes, config, consult, enforce, gate, gitpolicy, gitscan, lanes, prmerge, state

from . import helpers
from .test_autonomous_git import BLOCK, ZERO, Fixture, fake_github, fake_openai


# gh takes options in front of a subcommand. Each of these is the plain form in another order.
GH_OPTION_FIRST = ("gh pr -R o/r merge 1", "gh pr --repo o/r merge 1", "gh pr --repo=o/r merge 1", "gh -R o/r pr merge 1",
                   "gh pr -R 'o/r' merge 1 --admin", "gh pr --repo=\"o/r\" merge 1", "gh -R o/r pr -R o/r merge 1",
                   "gh release -R o/r create v1", "gh workflow --repo o/r run ci.yml", "gh repo -x delete o/r",
                   "gh --x api -X PUT repos/o/r/pulls/1/merge")
GH_STILL_ROUTINE = ("gh pr -R o/r view 1", "gh pr --repo o/r list --search merge", "gh pr view merge", "gh release -R o/r list",
                    "gh workflow -R o/r view run", "gh -R o/r pr checks 1",
                    # An option with `=` has its value, so what follows is the subcommand.
                    "gh pr --repo=o/r list --search merge", "gh pr --repo=o/r view --json mergeable",
                    "gh release --repo=o/r view v1 --json createdAt", "gh workflow --repo=o/r view run",
                    "gh pr -R=o/r list --search merge", "gh pr view 1 --json mergeable",
                    # A longer word is not the action it starts with.
                    "gh pr --web view --json mergeable", "gh release --web view --json createdAt",
                    "gh repo --web view --json deletedAt", "gh workflow --yaml view runner.yml")


def gh_problems(cfg, cwd, pin=""):
    """The option-first commands that are not lane 3, and the reading ones that are not lane 1."""
    return ([c for c in GH_OPTION_FIRST if lanes.classify(c + pin, str(cwd), cfg).lane != 3]
            + [c for c in GH_STILL_ROUTINE if lanes.classify(c, str(cwd), cfg).lane != 1])


class OwnerConfigTest(unittest.TestCase):
    def test_bad_shapes_are_rejected(self):
        here = os.path.abspath(os.sep)
        good = config.merge(config.defaults(), {"git": {"autonomous_repositories": [os.path.join(here, "work", "app")]}})
        self.assertEqual(len(config.validate(good)["git"]["autonomous_repositories"]), 1)
        for value in (None, "x", {}, True, [""], [" "], [None], [7], ["relative/app"], ["~/app"], ["*"], ["."],
                      [os.path.join(here, "work", "*")], [os.path.join(here, "work") + " "],
                      [os.path.join(here, "a\nb")], [os.path.join(here, "work", "app?")]):
            with self.subTest(value=value):
                with self.assertRaises(config.ConfigError):
                    config.validate(config.merge(config.defaults(), {"git": {"autonomous_repositories": value}}))


    @unittest.skipUnless(os.name == "nt", "only Windows has paths that depend on the current drive")
    def test_a_rooted_path_without_a_drive_is_rejected(self):
        for value in ("/work/app", "\\work\\app"):
            cfg = config.merge(config.defaults(), {"git": {"autonomous_repositories": [value]}})
            with self.subTest(value=value):
                with self.assertRaises(config.ConfigError):
                    config.validate(cfg)
                with mock.patch.object(config.os.path, "isabs", return_value=True):  # as Python before 3.13 says
                    with self.assertRaises(config.ConfigError):
                        config.validate(cfg)


class OwnerFixture(Fixture):
    LISTED = True

    def setUp(self):
        super().setUp()
        self.plain("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")

    def configure(self, git):
        listed = [str(self.repo)] if self.LISTED else []
        super().configure({"autonomous_repositories": listed, **git})

    def advance_main(self, name="m.txt", data="main\n"):
        """A colleague's commit reaches the remote's main, and this repository fetches it."""
        branch = self.plain("symbolic-ref", "--short", "HEAD").stdout.strip()
        self.plain("checkout", "-q", "main")
        self.human_commit(name, data)
        self.plain("push", "-q", "--no-verify", "origin", "main")
        self.plain("checkout", "-q", branch)

    def on_feature(self, name="a.txt"):
        self.feature()
        self.assertEqual(self.commit(name).returncode, 0)

    def pr_merge(self, sha=None, number="1"):
        return f"gh pr merge {number} --merge --match-head-commit {sha or self.head()}"

    def consult(self, mode, sha=None, brief="A small change.", **extra):
        brief_file = self.tmp / "brief.md"
        brief_file.write_text(brief, encoding="utf-8")
        env = dict(self.env, STUB_MODE=mode, **extra)
        return helpers.cli(["consult", "--decision", f"pr-merge:{sha or self.head()}", "--seat", "code",
                            "--brief-file", str(brief_file)], env, self.repo)


class OwnerModeTest(OwnerFixture):
    def test_which_repositories_are_in_owner_mode(self):
        self.assertTrue(gitpolicy.owner_mode(self.cfg, self.repo))
        self.assertTrue(gitpolicy.owner_mode(self.cfg, self.repo / ".git"))
        linked = self.tmp / "elsewhere"
        self.plain("worktree", "add", "-q", "-b", "linked", str(linked))
        self.assertTrue(gitpolicy.owner_mode(self.cfg, linked), "a linked worktree is its main checkout")
        # Neighbours: a longer name, a repository inside the listed folder, and no repository at all.
        for place in (self.tmp / "repo2", self.repo / "nested"):
            helpers.make_repo(place)
            self.assertFalse(gitpolicy.owner_mode(self.cfg, place), place)
        self.assertFalse(gitpolicy.owner_mode(self.cfg, self.tmp))
        self.assertFalse(gitpolicy.owner_mode(self.cfg, self.tmp / "missing"))
        # Listing a linked worktree lists nothing: only the main checkout counts.
        cfg = config.merge(self.cfg, {"git": {"autonomous_repositories": [str(linked)]}})
        self.assertFalse(gitpolicy.owner_mode(cfg, linked))
        off = config.merge(self.cfg, {"git": {"autonomous_feature_branch": False}})
        self.assertFalse(gitpolicy.owner_mode(off, self.repo))

    def listing(self, *folders):
        return config.merge(self.cfg, {"git": {"autonomous_repositories": [str(folder) for folder in folders]}})

    def test_a_git_directory_that_is_not_the_checkouts_own_folder_is_not_owner_mode(self):
        # In each case the folder that holds the git directory is listed too.
        self.assertFalse(gitpolicy.owner_mode(self.listing(self.tmp, self.remote), self.remote), "a bare repository")
        self.plain("-c", "protocol.file.allow=always", "submodule", "--quiet", "add", str(self.remote), "sub")
        listed = self.listing(self.repo, self.repo / "sub", self.repo / ".git" / "modules")
        self.assertTrue(gitpolicy.owner_mode(listed, self.repo), "control")
        self.assertFalse(gitpolicy.owner_mode(listed, self.repo / "sub"), "a submodule")
        apart, store = self.tmp / "apart", self.tmp / "store"
        store.mkdir()
        helpers.git(self.tmp, "init", "-q", f"--separate-git-dir={store / 'data'}", str(apart))
        self.assertFalse(gitpolicy.owner_mode(self.listing(apart, store), apart), "a git directory kept elsewhere")

    def test_an_environment_that_points_git_elsewhere_is_not_owner_mode(self):
        other = helpers.make_repo(self.tmp / "other")
        git_dir = str(self.repo / ".git")
        for name, value in (("GIT_COMMON_DIR", git_dir), ("GIT_DIR", git_dir), ("GIT_WORK_TREE", str(self.repo)),
                            ("GIT_INDEX_FILE", str(self.tmp / "index")), ("GIT_NAMESPACE", "x"),
                            ("GIT_OBJECT_DIRECTORY", str(self.repo / ".git" / "objects")),
                            ("GIT_ALTERNATE_OBJECT_DIRECTORIES", str(other / ".git" / "objects")),
                            ("GIT_CONFIG_COUNT", "0"), ("GIT_CONFIG_PARAMETERS", "'a.b=c'")):
            for place in (other, self.repo):
                with self.subTest(name=name, place=place.name):
                    env = {**self.env, name: value}
                    self.assertFalse(gitpolicy.owner_mode(self.cfg, place, env))
                    self.assertIsNone(prmerge.local_head(place, env))
        # Our hook runs without a place to judge. There GIT_DIR is git's own, GIT_COMMON_DIR never is.
        with mock.patch.dict(os.environ, {"GIT_COMMON_DIR": git_dir}):
            with mock.patch.object(gitscan.Git, "run", side_effect=AssertionError("git must not be asked")):
                self.assertFalse(gitpolicy.owner_mode(self.cfg))
        self.on_feature()
        outcome = enforce.check_command("git merge origin/main", str(self.repo), self.cfg,
                                        {**self.env, "GIT_WORK_TREE": str(other)}, self.state)
        self.assertEqual(outcome.code, codes.APPROVAL_REQUIRED)
        self.assertTrue(gitpolicy.owner_mode(self.cfg, self.repo, self.env), "control")

    def test_a_git_directory_that_only_claims_the_listed_one_is_not_owner_mode(self):
        other = helpers.make_repo(self.tmp / "other")
        (other / ".git" / "commondir").write_text((self.repo / ".git").as_posix() + "\n", encoding="utf-8")
        named = helpers.git(other, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
        self.assertEqual(os.path.realpath(named), os.path.realpath(self.repo / ".git"), "git believes it")
        self.assertFalse(gitpolicy.owner_mode(self.cfg, other))

    @unittest.skipUnless(os.name == "nt", "Windows compares paths without case and takes both slashes")
    def test_case_and_slashes_do_not_matter_on_windows(self):
        for entry in (str(self.repo).upper(), str(self.repo).replace("\\", "/").lower(), str(self.repo) + "\\"):
            cfg = config.merge(self.cfg, {"git": {"autonomous_repositories": [entry]}})
            self.assertTrue(gitpolicy.owner_mode(config.validate(cfg), self.repo), entry)

    def test_a_linked_worktree_merges_without_a_signature(self):
        linked = self.tmp / "elsewhere"
        self.plain("worktree", "add", "-q", "-b", "linked", str(linked))
        self.human_commit("m.txt", "main\n")
        self.plain("push", "-q", "--no-verify", "origin", "main")
        (linked / "a.txt").write_text("x\n", encoding="utf-8")
        helpers.git(linked, "add", "a.txt")
        for args in (("commit", "-q", "-m", "a"), ("merge", "-q", "--no-edit", "origin/main")):
            done = helpers.git(linked, *args, env=self.env, check=False)
            self.assertEqual(done.returncode, 0, done.stderr)


class MergeTest(OwnerFixture):
    def test_the_default_branch_merges_into_a_feature_branch_without_a_signature(self):
        self.on_feature()
        self.advance_main()
        info, code = self.check("git merge --no-edit origin/main")
        self.assertEqual((code, info["status"]), (codes.OK, "deferred-to-git-hook"), info)
        done = self.git("merge", "-q", "--no-edit", "origin/main")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(self.plain("rev-list", "--parents", "-1", "HEAD").stdout.split()), 3)
        self.assertEqual(self.requests("git-merge-commit"), [])
        last = self.audit()[-1]
        self.assertEqual((last["git_hook"], last["status"]), ("pre-merge-commit", "owner-repository"))
        self.assertIn("refs/remotes/origin/main", last["reason"])
        [asked] = [r for r in self.state.records("audit") if r.get("rule") == "git-merge"]
        self.assertTrue(asked["reason"])

    def test_any_other_merge_commit_needs_a_signature(self):
        self.on_feature()
        self.plain("checkout", "-q", "-b", "other", "main")
        self.human_commit("o.txt", "other\n")
        self.plain("checkout", "-q", "feat")
        before = self.head()
        done = self.git("merge", "-q", "--no-edit", "other")
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.head(), before)
        self.assertIn("is not on refs/remotes/origin/main", done.stderr)
        self.assertEqual(len(self.requests("git-merge-commit")), 1)
        concluded = self.git("commit", "-q", "-m", "merge")  # the same merge through the other hook
        self.assertNotEqual(concluded.returncode, 0)
        self.assertEqual(self.head(), before)
        self.plain("merge", "--abort")
        # One good parent does not carry a second one, and a name in GIT_REFLOG_ACTION proves nothing.
        self.advance_main()
        env = dict(self.env, GIT_REFLOG_ACTION="merge origin/main")
        both = helpers.git(self.repo, "merge", "-q", "--no-edit", "origin/main", "other", env=env, check=False)
        self.assertNotEqual(both.returncode, 0)
        self.assertEqual(self.head(), before)

    def test_merge_heads_that_are_missing_or_malformed_are_refused(self):
        self.on_feature()
        good = "GITHEAD_" + self.plain("rev-parse", "origin/main").stdout.strip()
        merge_head = self.repo / ".git" / "MERGE_HEAD"
        clean = {name: value for name, value in os.environ.items() if not name.startswith("GITHEAD_")}
        here = os.getcwd()
        os.chdir(self.repo)
        try:
            for hook, names, recorded, words in (
                    ("pre-merge-commit", [], None, "did not name"),
                    ("pre-merge-commit", ["GITHEAD_"], None, "cannot be read"),
                    ("pre-merge-commit", ["GITHEAD_nothex"], None, "cannot be read"),
                    ("pre-merge-commit", [good, "GITHEAD_" + "1" * 39], None, "cannot be read"),
                    ("pre-merge-commit", [good, "GITHEAD_" + "1" * 40], None, "merge-base failed"),
                    ("pre-merge-commit", [good], "", "MERGE_HEAD is empty"),
                    ("pre-merge-commit", [good], "garbage\n", "cannot be read"),
                    ("pre-commit", [], "", "MERGE_HEAD is empty"), ("pre-commit", [], "garbage\n", "cannot be read")):
                with self.subTest(hook=hook, names=names, recorded=recorded):
                    if recorded is not None:
                        merge_head.write_text(recorded, encoding="ascii")
                    with mock.patch.dict(os.environ, {**clean, **{name: "x" for name in names}}, clear=True):
                        allowed, reason = gitpolicy.decide(hook, [], "", self.cfg)
                    merge_head.unlink(missing_ok=True)
                    self.assertFalse(allowed, reason)
                    self.assertIn(words, reason)
            with mock.patch.dict(os.environ, {**clean, good: "x"}, clear=True):
                self.assertTrue(gitpolicy.decide("pre-merge-commit", [], "", self.cfg)[0], "control")
        finally:
            os.chdir(here)

    def test_a_merge_commit_on_a_protected_branch_needs_a_signature(self):
        self.advance_main()
        self.plain("reset", "-q", "--hard", "HEAD~1")
        self.human_commit("local.txt", "x\n")
        before = self.head()
        done = self.git("merge", "-q", "--no-edit", "origin/main")
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.head(), before)
        self.assertIn("protected branch", done.stderr)

    def test_without_a_recorded_default_branch_no_merge_is_waived(self):
        self.on_feature()
        self.advance_main()
        self.plain("symbolic-ref", "-d", "refs/remotes/origin/HEAD")
        done = self.git("merge", "-q", "--no-edit", "origin/main")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("set-head", done.stderr)
        self.assertIn("WARNING", self.cli("status").stdout)

    def test_a_fast_forward_of_a_protected_branch_is_blocked(self):
        self.on_feature()
        self.plain("checkout", "-q", "main")
        before = self.head()
        for command in ("git merge feat", "git merge --abort", "git merge --ff feat"):
            with self.subTest(command=command):
                payload = {"cwd": str(self.repo), "hook_event_name": "PreToolUse", "tool_name": "Bash",
                           "tool_input": {"command": command}}
                done = self.cli("hook", "agent", stdin=json.dumps(payload))
                self.assertEqual(done.returncode, BLOCK, done.stderr)
        self.assertEqual(self.head(), before)

    def test_only_plain_forms_are_left_to_the_hooks(self):
        self.on_feature()
        for command in ("git merge origin/main", "git merge --no-ff -q -v --no-edit origin/main", "git merge --abort",
                        "git merge --continue", "git merge -m 'take main' origin/main", "git merge --message=x origin/main",
                        "git fetch origin && git merge origin/main", "git merge --ff origin/main && git push origin feat"):
            with self.subTest(command=command):
                info, code = self.check(command)
                self.assertEqual((code, info["status"]), (codes.OK, "deferred-to-git-hook"), info)
        for command in ("git merge -s ours origin/main", "git merge --strategy=ours origin/main", "git merge -sours main",
                        "git merge -X theirs origin/main", "git merge --squash origin/main", "git merge --no-commit main",
                        "git merge --no-verify origin/main", "git merge --no-veri origin/main", "git merge --quit",
                        "git merge --ff-only main", "git merge", "git merge a b", "git merge --abort x", "git merge -- main",
                        "git merge -m x", "git merge -m 'a\" --squash \"b' origin/main", "git merge $X",
                        "git -C . merge origin/main", "git -c a=b merge origin/main", "FOO=1 git merge origin/main",
                        "cd . && git merge origin/main", "git checkout main && git merge feat",
                        "git switch main && git merge feat", "git checkout -b x && git merge main",
                        "git merge origin/main && echo done", "git pull origin main", "git rebase origin/main"):
            with self.subTest(command=command):
                info, code = self.check(command)
                self.assertEqual(code, codes.APPROVAL_REQUIRED, info)

    def test_a_missing_hook_or_a_detached_head_keeps_the_merge_lane_3(self):
        self.on_feature()
        command = "git merge origin/main"
        for name in ("pre-merge-commit", "pre-commit"):
            with self.subTest(hook=name):
                hook = self.repo / ".git" / "hooks" / name
                text = hook.read_bytes()
                hook.unlink()
                self.assertEqual(self.check(command)[1], codes.APPROVAL_REQUIRED)
                self.assertIn(f"WARNING: the {name} hook", self.cli("status").stdout)
                hook.write_bytes(text)
                os.chmod(hook, 0o755)
        self.assertEqual(self.check(command)[1], codes.OK, "control")
        self.plain("checkout", "-q", "--detach")
        self.assertEqual(self.check(command)[1], codes.APPROVAL_REQUIRED)


class PushTest(OwnerFixture):
    def assertRefused(self, done, words, ref="refs/heads/feat", before=None):
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("push refused", done.stderr)
        self.assertIn(words, done.stderr)
        self.assertEqual(self.remote_ref(ref), before)
        self.assertEqual(self.requests("git-push"), [], "a refused push must not open an approval request")
        last = self.audit()[-1]
        self.assertEqual((last["git_hook"], last["status"], last["code"]), ("pre-push", "push-refused", codes.PUSH_REFUSED))
        self.assertIn(words, last["reason"])

    def test_a_secret_added_in_a_conflict_resolution_stops_the_push(self):
        self.feature()
        self.assertEqual(self.commit("same.txt", "ours\n").returncode, 0)
        self.assertEqual(self.git("push", "-q", "origin", "feat").returncode, 0)
        pushed = self.remote_ref("refs/heads/feat")
        self.advance_main("same.txt", "theirs\n")
        self.assertNotEqual(self.git("merge", "-q", "--no-edit", "origin/main").returncode, 0, "it must conflict")
        (self.repo / "same.txt").write_text("k=" + fake_openai() + "\n", encoding="utf-8")
        self.plain("add", "same.txt")
        done = self.git("commit", "-q", "-m", "resolve")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertRefused(self.git("push", "-q", "origin", "feat"), "OpenAI API key", before=pushed)

    def test_the_hook_itself_exits_23_on_a_refusal(self):
        self.on_feature()
        self.assertEqual(self.commit("s.txt", "token: " + fake_github() + "\n").returncode, 0)
        line = f"refs/heads/feat {self.head()} refs/heads/feat {ZERO}\n"
        self.assertEqual(codes.PUSH_REFUSED, 23)
        done = self.cli("hook", "git", "pre-push", "origin", str(self.remote), stdin=line)
        self.assertEqual(done.returncode, 23, done.stderr)
        unasked = self.cli("hook", "git", "pre-push", "origin", str(self.tmp / "nowhere.git"), stdin=line)
        self.assertEqual(unasked.returncode, 23, unasked.stderr)
        self.assertIn("could not run", unasked.stderr)

    def test_an_approval_cannot_carry_a_finding_through(self):
        self.on_feature()
        self.assertEqual(self.commit("s.txt", "token: " + fake_github() + "\n").returncode, 0)
        # The request that the push would have opened outside owner mode, signed by the approver.
        self.LISTED = False
        self.configure(self.GIT)
        self.assertNotEqual(self.git("push", "-q", "origin", "feat").returncode, 0)
        [request] = self.requests("git-push")
        gate.sign(self.state, request["id"], self.key, self.cfg)
        self.LISTED = True
        self.configure(self.GIT)
        done = self.git("push", "-q", "origin", "feat")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("GitHub token", done.stderr)
        self.assertIsNone(self.remote_ref("refs/heads/feat"))

    def test_commits_the_remote_holds_are_not_scanned_again_after_a_merge(self):
        self.configure({**self.GIT, "max_file_bytes": 2000})
        self.on_feature()
        self.assertEqual(self.git("push", "-q", "origin", "feat").returncode, 0)
        self.advance_main("big.bin", "a" * 2001)
        self.assertEqual(self.git("merge", "-q", "--no-edit", "origin/main").returncode, 0)
        done = self.git("push", "-q", "origin", "feat")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.remote_ref("refs/heads/feat"), self.head())
        pushed = self.head()
        self.assertEqual(self.commit("big2.bin", "b" * 2001).returncode, 0)
        self.assertRefused(self.git("push", "-q", "origin", "feat"), "big2.bin", before=pushed)

    def test_what_stopped_for_a_person_still_does(self):
        self.on_feature()
        main = self.remote_ref("refs/heads/main")
        self.assertBlockedPush(self.git("push", "-q", "origin", "feat:main"), "refs/heads/main", main)
        self.assertEqual(self.git("push", "-q", "origin", "feat").returncode, 0)
        pushed = self.head()
        self.assertBlockedPush(self.git("push", "-q", "origin", ":feat"), "refs/heads/feat", pushed)
        self.plain("reset", "-q", "--hard", "HEAD~1")
        self.assertEqual(self.commit("b.txt").returncode, 0)
        self.assertBlockedPush(self.git("push", "-q", "--force", "origin", "feat"), "refs/heads/feat", pushed)
        self.plain("tag", "v1")
        self.assertBlockedPush(self.git("push", "-q", "origin", "v1"), "refs/tags/v1", None)
        for command in ("git commit --amend -m x", "git push --force origin feat", "git push --no-verify origin feat",
                        "git push origin :feat", "git tag v2", "git rebase main"):
            with self.subTest(command=command):
                if command.endswith(":feat"):
                    continue  # left to the pre-push hook, which has just refused it
                self.assertEqual(self.check(command)[1], codes.APPROVAL_REQUIRED)


class ScanWithoutOwnerModeTest(Fixture):
    GIT = {}

    def test_an_option_in_front_of_merge_is_lane_3_with_every_setting_off(self):
        self.assertEqual(gh_problems(self.cfg, self.repo), [])
        for command in GH_OPTION_FIRST[:4]:
            self.assertEqual(self.check(command)[1], codes.APPROVAL_REQUIRED, command)

    def test_findings_are_bound_into_the_request_and_shown_with_every_setting_off(self):
        self.feature()
        self.human_commit("s.txt", "token: " + fake_github() + "\n")
        done = self.git("push", "-q", "origin", "feat")
        self.assertBlockedPush(done, "refs/heads/feat", None)
        self.assertIn("GitHub token: s.txt", done.stderr)
        [request] = self.requests("git-push")
        self.assertIn("1 scan finding", request["summary"])
        [finding] = gate.load_request(self.state, request["id"])["action"]["scan_findings"]
        self.assertIn("GitHub token: s.txt", finding)
        out = io.StringIO()
        cli.approve_request(self.state, self.cfg, request["id"], self.key, confirm=lambda _: "n", out=out)
        self.assertIn("GitHub token: s.txt", out.getvalue())
        gate.sign(self.state, request["id"], self.key, self.cfg)
        self.assertEqual(self.git("push", "-q", "origin", "feat").returncode, 0, "the approver may still sign it")

    def test_a_scan_that_cannot_run_is_a_refusal_no_signature_can_lift(self):
        blob = self.store("k=" + fake_github())  # rev-list would pass over it in silence
        self.plain("tag", "loose", blob)
        done = self.git("push", "-q", "origin", "loose")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("could not run", done.stderr)
        self.assertIsNone(self.remote_ref("refs/tags/loose"))
        self.assertEqual(self.requests("git-push"), [])

    def test_a_remote_commit_that_is_not_here_only_widens_the_scan(self):
        self.feature()
        self.human_commit("s.txt", "token: " + fake_github() + "\n")
        found = gitscan.scan_push(gitscan.Git(cwd=self.repo), self.head(), "2" * 40, 10 ** 6, str(self.remote))
        self.assertEqual(len(found), 1)


class PrMergeTest(OwnerFixture):
    def test_an_option_in_front_of_merge_does_not_get_around_the_gate(self):
        self.on_feature()
        self.assertEqual(self.consult("approve").returncode, codes.OK)
        pin = f" --match-head-commit {self.head()}"
        self.assertEqual(gh_problems(self.cfg, self.repo), [])
        for command in GH_OPTION_FIRST[:7]:
            with self.subTest(command=command):
                self.assertEqual(self.code(command + pin), codes.APPROVAL_REQUIRED)

    def code(self, command):
        return self.check(command)[1]

    def test_the_merge_is_bound_to_the_reviewed_commit(self):
        self.on_feature()
        first = self.head()
        self.assertEqual(self.code(self.pr_merge()), codes.CONSULT_REQUIRED)
        self.assertEqual(self.consult("approve").returncode, codes.OK)
        info, code = self.check(self.pr_merge())
        self.assertEqual((code, info["status"]), (codes.OK, "pr-merge-approved"), info)
        [record] = [r for r in self.state.records("audit") if r["status"] == "pr-merge-approved"]
        self.assertEqual(record["rule"], "gh-publish")
        self.assertIn(first[:12], record["reason"])
        self.assertEqual(self.commit("b.txt").returncode, 0)
        self.assertEqual(self.code(self.pr_merge(first)), codes.APPROVAL_REQUIRED, "HEAD has moved on")
        self.assertEqual(self.code(self.pr_merge()), codes.CONSULT_REQUIRED, "nobody reviewed the new commit")
        self.assertEqual(self.code("gh pr merge 1 --merge"), codes.APPROVAL_REQUIRED)

    def test_only_an_explicit_approval_unlocks_it(self):
        for mode in ("changes", "verdict", "quoted", "fail", "narration"):
            with self.subTest(mode=mode):
                self.plain("checkout", "-q", "-B", "feat", "main")
                self.assertEqual(self.commit(mode + ".txt").returncode, 0)
                self.configure({**self.GIT})
                self.consult(mode)
                self.assertEqual(self.code(self.pr_merge()), codes.CONSULT_REQUIRED)
                self.consult(mode)
                self.assertNotEqual(self.consult("approve").returncode, codes.OK, "the attempts are used up")
                info, code = self.check(self.pr_merge())
                self.assertEqual(code, codes.BUDGET_EXHAUSTED, info)
                self.reset_window()

    def reset_window(self):
        self.state.append("budget-resets", {"consults_before": len(self.state.records("consults"))})

    def test_a_receipt_from_the_same_family_or_for_another_decision_proves_nothing(self):
        self.on_feature()
        self.assertEqual(self.consult("approve").returncode, codes.OK)
        [path] = self.state.receipts.glob("*.json")
        good = json.loads(path.read_text(encoding="utf-8"))
        for change in ({"advisor": good["builder"]}, {"decision": "pr-merge:" + "1" * 40}, {"builder": None},
                       {"verdict": "VERDICT: APPROVE once the test is fixed"}, {"verdict": None}):
            with self.subTest(change=change):
                path.write_text(json.dumps({**good, **change}), encoding="utf-8")
                self.assertNotEqual(self.code(self.pr_merge()), codes.OK)
        path.write_text(json.dumps(good), encoding="utf-8")
        self.assertEqual(self.code(self.pr_merge()), codes.OK, "control")

    def test_every_other_form_stays_lane_3_even_after_an_approval(self):
        self.on_feature()
        self.assertEqual(self.consult("approve").returncode, codes.OK)
        pin = f"--match-head-commit {self.head()}"
        for command in (f"gh pr merge 1 {pin}", f"gh pr merge --squash {pin}", f"gh pr merge 1 -r {pin.replace(' ', '=')}"):
            self.assertEqual(self.code(command), codes.OK, command)
        url = "https" + "://example.invalid/o/r/pull/1"
        for command in (f"gh pr merge 1 --admin {pin}", f"gh pr merge 1 -d {pin}", f"gh pr merge 1 --delete-branch {pin}",
                        f"gh pr merge 1 -sd {pin}", f"gh pr merge 1 -R o/r {pin}", f"gh pr merge 1 --repo o/r {pin}",
                        f"gh pr merge 1 --repo=o/r {pin}", f"gh pr merge 1 --auto {pin}", f"gh pr merge {url} {pin}",
                        f"gh pr merge $PR {pin}", f"gh pr merge 1 --match-head-commit $SHA", f"gh pr merge other {pin}",
                        f"gh pr merge 1 2 {pin}", f"gh pr merge 1 {pin} {pin}", f"gh pr merge 1 {pin[:-1]}",
                        f"gh pr merge 1 --body-file x {pin}", f"gh pr merge 1 {pin} > out.txt",
                        f"GH_REPO=o/r gh pr merge 1 {pin}", f"env GH_REPO=o/r gh pr merge 1 {pin}",
                        f"cd . && gh pr merge 1 {pin}", "gh api -X PUT repos/o/r/pulls/1/merge",
                        "gh release create v1", "gh repo delete o/r", "gh workflow run ci.yml"):
            with self.subTest(command=command):
                info, code = self.check(command)
                self.assertEqual(code, codes.APPROVAL_REQUIRED, info)
        for name in ("GH_REPO", "GH_HOST", "AGENTSITTER_SUPERVISE_RUN"):
            with self.subTest(inherited=name):
                outcome = enforce.check_command(self.pr_merge(), str(self.repo), self.cfg, {**self.env, name: "x"}, self.state)
                self.assertEqual(outcome.code, codes.APPROVAL_REQUIRED)

    def test_a_thin_brief_still_delivers_the_real_diff(self):
        self.feature()
        self.assertEqual(self.commit("app.py", "print('the real change')\n").returncode, 0)
        seen = self.tmp / "prompt.log"
        # This builder is reviewed through a CLI that takes the prompt as an argument, which the stub records.
        done = self.consult("approve", brief="trivial", AGENTSITTER_HOST_FAMILY="codex", STUB_ARGS_LOG=str(seen))
        self.assertEqual(done.returncode, codes.OK, done.stderr)
        prompt = seen.read_text(encoding="utf-8")
        for words in ("trivial", "+print('the real change')", '- "app.py"', "VERDICT: CHANGES_REQUESTED"):
            self.assertIn(words, prompt)
        self.assertNotIn("NOT shown in full", prompt)

    def test_a_consult_from_a_subfolder_reviews_the_same_change(self):
        self.feature()
        self.assertEqual(self.commit("src/app.py", "print('the real change')\n").returncode, 0)
        self.assertEqual(self.commit("top.txt", "at the top\n").returncode, 0)
        seen = self.tmp / "prompt.log"
        brief = self.repo / "brief.md"  # not tracked, which is fine
        brief.write_text("trivial", encoding="utf-8")
        env = dict(self.env, STUB_MODE="approve", AGENTSITTER_HOST_FAMILY="codex", STUB_ARGS_LOG=str(seen))
        done = helpers.cli(["consult", "--decision", f"pr-merge:{self.head()}", "--seat", "code",
                            "--brief-file", str(brief)], env, self.repo / "src")
        self.assertEqual(done.returncode, codes.OK, done.stderr)
        prompt = seen.read_text(encoding="utf-8")
        self.assertIn("+print('the real change')", prompt)
        self.assertIn("+at the top", prompt)
        # The advisor is started at the top as well, where the paths in the brief are right.
        folder = prompt.split("--cwd\n", 1)[1].splitlines()[0]
        self.assertEqual(os.path.realpath(folder), os.path.realpath(self.repo))

    def refused(self, words, cfg=None, max_bytes=None):
        with self.assertRaisesRegex(prmerge.PrMergeError, words):
            prmerge.review_brief("pr-merge:" + self.head(), "x", self.repo, cfg or self.cfg, max_bytes)

    def test_tracked_files_that_differ_from_the_commit_stop_the_review(self):
        self.on_feature()
        (self.repo / "a.txt").write_text("edited\n", encoding="utf-8")
        self.refused("tracked files differ")
        self.assertEqual(self.consult("approve").returncode, codes.USAGE)
        self.plain("add", "a.txt")
        self.refused("tracked files differ")
        self.plain("reset", "-q", "--hard")
        (self.repo / "brief.md").write_text("untracked\n", encoding="utf-8")
        self.assertIn("+x\n", prmerge.review_brief("pr-merge:" + self.head(), "x", self.repo, self.cfg))

    def test_a_change_that_cannot_be_shown_is_not_reviewed(self):
        self.refused("changes nothing")
        self.on_feature()
        self.refused("no room for the diff", max_bytes=500)
        real = gitscan.Git.run

        def silent(git, args, *more, **named):
            done = real(git, args, *more, **named)
            return mock.Mock(stdout=b"", returncode=0) if "-p" in args else done

        with mock.patch.object(gitscan.Git, "run", silent):
            self.refused("no diff for")
        with mock.patch.object(prmerge, "top_level", return_value=str(self.tmp)):
            self.refused("could not be read")
        with self.assertRaisesRegex(prmerge.PrMergeError, "top folder"):
            prmerge.top_level(self.tmp)
        self.plain("symbolic-ref", "-d", "refs/remotes/origin/HEAD")
        self.refused("no allowed remote")
        self.plain("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.plain("checkout", "-q", "--orphan", "fresh")
        self.assertEqual(self.git("commit", "-q", "-m", "root").returncode, 0)
        self.refused("could not be read")

    def test_a_used_up_window_blocks_a_commit_that_was_never_reviewed(self):
        self.on_feature()
        self.state.append("consults", {"decision": "something else", "status": "verdict"})
        cfg = config.merge(self.cfg, {"budget": {"per_window": 1}})
        outcome = enforce.check_command(self.pr_merge(), str(self.repo), cfg, self.env, self.state)
        self.assertEqual(outcome.code, codes.BUDGET_EXHAUSTED)
        # With a rolling window the same record stops counting when it is old enough.
        cfg = config.merge(cfg, {"budget": {"window_seconds": 3600}})
        self.assertEqual(self.pr_merge_code(cfg), codes.BUDGET_EXHAUSTED)
        with mock.patch.object(consult.time, "time", return_value=time.time() + 3700):
            self.assertEqual(self.pr_merge_code(cfg), codes.CONSULT_REQUIRED)

    def pr_merge_code(self, cfg):
        return enforce.check_command(self.pr_merge(), str(self.repo), cfg, self.env, self.state).code

    def test_a_rejected_commit_gets_no_new_attempts_when_the_window_rolls_on(self):
        self.on_feature()
        cfg = config.merge(self.cfg, {"budget": {"window_seconds": 3600}})
        for _ in range(2):
            self.state.append("consults", {"decision": "pr-merge:" + self.head(), "status": "verdict", "at": 1})
        self.assertEqual(self.pr_merge_code(cfg), codes.BUDGET_EXHAUSTED)

    def test_the_names_and_wrappers_a_pinned_merge_may_have(self):
        sha = "a1" * 20
        rest = f"pr merge 1 --merge --match-head-commit {sha}"
        for start in ("gh ", "gh.exe ", "rtk gh ", "time gh "):
            self.assertEqual(prmerge.pinned_head(start + rest), sha, start)
        for start in ("env gh ", "rtk time gh ", "./gh ", "sudo gh ", "GH "):
            self.assertIsNone(prmerge.pinned_head(start + rest), start)

    def test_a_diff_that_is_too_long_names_what_it_leaves_out(self):
        self.feature()
        self.assertEqual(self.commit("a.txt", "a\n").returncode, 0)
        self.assertEqual(self.commit("b.txt", "b" * 6000 + "\n").returncode, 0)
        self.assertEqual(self.commit("c.txt", "c\n").returncode, 0)
        cfg = config.merge(self.cfg, {"supervise": {"max_review_diff_bytes": 4096}})
        text = prmerge.review_brief("pr-merge:" + self.head(), "x", self.repo, cfg)
        listed, left_out = text.split("# NOT shown in full")
        self.assertIn("+a\n", listed)
        for name in ("a.txt", "b.txt", "c.txt"):
            self.assertIn(f'- "{name}"', listed)
        self.assertNotIn("a.txt", left_out)
        self.assertIn("b.txt", left_out)
        self.assertIn("c.txt", left_out)
        self.assertLess(len(prmerge.review_brief("pr-merge:" + self.head(), "x", self.repo, cfg, 3000)), 3000)

    def test_a_merge_brief_too_long_for_one_advisor_goes_to_the_next(self):
        self.on_feature()
        decision = "pr-merge:" + self.head()
        cfg = config.merge(self.cfg, {"advisor_order": ["grok", "claude", "gemini", "codex"]})
        env = dict(self.env, AGENTSITTER_HOST_FAMILY="codex")
        asked, passed = [], []

        def run(args, run_env, timeout, cwd):
            asked.append(os.path.basename(args[1]))
            return 0, "VERDICT: APPROVE\n", ""

        def ask(settings):
            return consult.consult_in_order(self.state, settings, env, decision, "code", "x", self.repo,
                                            tell=passed.append, run=run)

        with mock.patch.object(consult, "MAX_ARGUMENT_BYTES", 500):
            result = ask(cfg)
            self.assertEqual((result.status, result.advisor), ("verdict", "gemini"))
            self.assertEqual(asked, ["ask-gemini.sh"])
            self.assertEqual([p.advisor for p in passed], ["grok", "claude"])
            self.assertIn("no room for the diff", passed[0].stderr)
            # Nobody else was asked, so this is one attempt, with one record.
            self.assertEqual([(r["advisor"], r.get("follows")) for r in self.state.records("consults")], [("gemini", None)])
            with self.assertRaisesRegex(consult.ConsultError, "no room for the diff"):
                ask(config.merge(cfg, {"advisor_order": ["grok", "claude"]}))
        self.assertEqual(asked, ["ask-gemini.sh"])

    def test_a_review_of_another_commit_is_not_started(self):
        self.on_feature()
        old = self.head()
        self.assertEqual(self.commit("b.txt").returncode, 0)
        for sha in (old, "1" * 40, "HEAD", self.head()[:12]):
            with self.subTest(sha=sha):
                self.assertEqual(self.consult("approve", sha=sha).returncode, codes.USAGE)
        self.assertEqual(self.state.records("consults"), [])

    def test_receipts_cannot_be_written_by_the_agent(self):
        target = self.state.receipts / "x.json"
        for tool, given in (("Write", {"file_path": str(target), "content": "{}"}),
                            ("Bash", {"command": f"echo x > '{target.as_posix()}'"})):
            with self.subTest(tool=tool):
                payload = {"cwd": str(self.repo), "hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": given}
                self.assertEqual(self.cli("hook", "agent", stdin=json.dumps(payload)).returncode, BLOCK)


class NotListedTest(OwnerFixture):
    """The setting on, the repository not in the list: merges and PR merges are as before."""

    LISTED = False

    def test_an_option_in_front_of_merge_is_lane_3(self):
        self.assertEqual(gh_problems(self.cfg, self.repo), [])

    def test_merges_and_pr_merges_stay_lane_3(self):
        self.on_feature()
        self.advance_main()
        self.assertEqual(self.consult("approve").returncode, codes.OK)
        for command in ("git merge origin/main", "git merge --abort", self.pr_merge()):
            with self.subTest(command=command):
                self.assertEqual(self.check(command)[1], codes.APPROVAL_REQUIRED)
        done = self.git("merge", "-q", "--no-edit", "origin/main")
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(len(self.requests("git-merge-commit")), 1)
        self.assertNotEqual(self.git("commit", "-q", "-m", "merge").returncode, 0)
        self.assertIn("owner mode: off for this repository", self.cli("status").stdout)

    def test_the_status_of_a_listed_repository(self):
        self.LISTED = True
        self.configure(self.GIT)
        done = self.cli("status")
        self.assertIn("owner mode: ON for this repository", done.stdout)
        self.assertNotIn("WARNING", done.stdout)
        self.env["GIT_CONFIG_COUNT"] = "0"
        self.assertIn("owner mode: off while GIT_CONFIG_COUNT is set in the environment", self.cli("status").stdout)


del Fixture, OwnerFixture  # so that they are not collected here again

if __name__ == "__main__":
    unittest.main()
