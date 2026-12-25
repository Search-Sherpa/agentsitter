"""Git forms that are routine while autonomous feature branches are on, and their nearest neighbours."""

import os
import unittest

from agentsitter import gitallow, lanes

from .test_autonomous_git import Fixture


class GitFormsTest(Fixture):
    def lanes_of(self, commands, lane, cwd=None):
        for command in commands:
            with self.subTest(command=command):
                found = lanes.classify(command, str(cwd or self.repo), self.cfg)
                self.assertEqual(found.lane, lane, found.matches)

    def test_every_way_to_write_the_same_new_worktree_is_routine(self):
        top = self.repo.as_posix()
        same = ("add .worktrees/task -b fix/task origin/main", "add -b fix/task --no-track .worktrees/task",
                "add -q -b fix/task ./.worktrees/task main", "add -b fix/task .worktrees/task refs/remotes/origin/main",
                f"add -b fix/task '{top}/.worktrees/task' origin/main", f"add '{top}/.claude/worktrees/task' -b fix/task")
        self.lanes_of([prefix + args for args in same for prefix in ("git worktree ", "rtk git worktree ")], 1)
        more = ("add .worktrees/task origin/main", "add .worktrees/task -b", "add .worktrees/task -b main",
                "add .worktrees/task -B fix/task", "add --detach .worktrees/task -b fix/task",
                "add --orphan -b fix/task .worktrees/task", "add --lock -b fix/task .worktrees/task",
                "add -b fix/task -b fix/b .worktrees/task", "add -b fix/task .worktrees/task fix/other",
                "add -b fix/task .worktrees/task refs/remotes/other/main", "add -b fix/task .worktrees/a/b",
                "add -b fix/task .worktrees/..", f"add -b fix/task '{top}/../.worktrees/task'",
                f"add -b fix/task '{top}/task'", f"add -b fix/task '{top}/src/.worktrees/task'",
                "add -b fix/task /elsewhere/.worktrees/task", "add -b fix/task $HOME/.worktrees/task")
        self.lanes_of(["git worktree " + args for args in more], 3)
        # Which repository a full path belongs to is not known after a change of directory.
        self.lanes_of([f"cd ../other && git worktree add -b fix/task '{top}/.worktrees/task'"], 3)

    @unittest.skipUnless(os.name == "nt", "only Windows has drives")
    def test_a_drive_alone_is_its_top_folder_not_the_one_that_is_current_there(self):
        drive = os.path.splitdrive(os.getcwd())[0]
        for written in ("/" + drive[0], "/" + drive[0] + "/", drive + "/"):
            self.assertEqual(gitallow._same_folder(written), os.path.normcase(drive + os.sep))

    def test_a_linked_worktree_may_name_the_folder_of_the_main_checkout(self):
        linked = self.repo / ".worktrees" / "linked"
        self.plain("worktree", "add", "-q", "-b", "feat/linked", str(linked))
        self.lanes_of([f"git worktree add -b fix/task '{self.repo.as_posix()}/.worktrees/task'"], 1, cwd=linked)

    def test_git_that_only_reads_elsewhere_or_through_a_plain_wrapper_is_routine(self):
        self.lanes_of(("git --version", "git -C ../other status -sb", "git -C ../other log --oneline -3",
                       "git -C ../other fetch origin", "git -C ../other worktree list", "git -C ../other branch -avv",
                       "git -C '../my other' diff -w", "git --no-pager -C ../other show HEAD", "rtk proxy git diff",
                       "env -u GITHUB_TOKEN -u GH_TOKEN git fetch origin", "env -u GH_TOKEN git status",
                       "git config core.autocrlf", "git diff --output-indicator-new=+", "git diff --ours", "git -C ../other config remote.origin.url",
                       "git -C ../other config user.name", "git -C ../other config --get user.email"), 1)
        self.lanes_of(("git -C ../other add x", "git -C ../other checkout main", "git -C ../other commit -m x",
                       "git -C ../other branch topic", "git -C ../other config user.name x", "git -C * status", "git -C ../o* status",
                       "git -C . -C ../o* status", "git -C . -C -c status", "git -C ../other help log",
                       "git -C ../other grep -iOevil x", "git -C ../other stash list --output=x",
                       "git -C ../other stash show -p --out=x", "git -C ../other reflog --output=x",
                       "git -C ../other reflog show -p --ext-diff", "git -C ../other fsck --lost-found",
                       "git -C ../other fsck --l", "git -C ../other ls-remote --u=evil .", "git -C ../other grep -0Oevil x",
                       "env -u GH_TOKEN git ls-remote --u=evil .", "git -C ../other cat-file --filters HEAD:x",
                       "git -C ../other cat-file --textconv HEAD:x", "git -C ../other diff-tree -p --textconv HEAD",
                       "git -C ../other ls-remote --upload-pack=evil .", "git status --% x",
                       "env -u GH_TOKEN git ls-remote --exec=evil .", "git hash-object --stdin-",
                       "git -C ../other stash", "git -C ../other worktree add -b a .worktrees/a",
                       "git -C ../other -c a=b status", "git -C $X status", "git -C -c status",
                       "git -C ../other fetch . feat:main", "git -C ../other push origin feat",
                       "rtk proxy git commit -m x", "rtk proxy git push origin feat", "rtk proxy git add x",
                       "env -u GH_TOKEN git commit -m x", "env -u GH_TOKEN git push origin feat",
                       "env -u HOME git status", "env -u GH_TOKEN HOME=x git status", "env -i git status",
                       "git --version push", "git diff --outp=x", "git grep --open=evil x", "git hash-object -w x",
                       "git log --ext-diff", "git config core.autocrlf true", "git config edit"), 3)

    def test_a_blocked_command_says_which_rule_matched(self):
        info, _ = self.check("git -C ../other add x && npm publish")
        self.assertIn("Matched: git-allowlist (git option -C before the subcommand is not in the allowlist), "
                      "package-publish.", info["message"])


del Fixture  # so that it is not collected here again

if __name__ == "__main__":
    unittest.main()
