"""Lines that can only read need no approval, and the nearest thing to each still does."""

import tempfile
import unittest
from pathlib import Path

from agentsitter import config, lanes, reading

KEYS = "~/.config/agentsitter"

# Each of these was refused although it can only read.
READS = [
    "cat .claude/settings.json",
    'grep -n "npm publish" README.md',
    "grep -rn 'agentsitter approve' docs | head -5",
    r'grep -n "allowed_signers\|core.hooksPath" src/gate.py',
    "grep -rn allowed_signers src",
    "git grep -n allowed_signers src",
    "cat notes.md | grep allowed_signers",
    "Select-String -Pattern allowed_signers -Path notes.md",
    "test -f .claude/settings.json && cat .claude/settings.json",
    "ls -la .git/hooks 2>/dev/null",
    f"ls -la {KEYS}",
    f"ls {KEYS} 2>&1 | grep signers",
    "find .git/hooks -name 'pre-*' | wc -l",
    "Get-ChildItem .git/hooks 2>$null | Format-Table",
    "rtk grep -n 'npm publish' README.md",
    r"cat src\.claude/settings.json",
    "git diff HEAD^ --output-indicator-new=+ -- .claude/settings.json",
    f"Test-Path {KEYS}/config.json",
    "Get-Content .claude/settings.json | Select-Object -First 5",
    "sed -n '1,20p;30p' .codex/config.toml",
    "date +%F; cat .claude/settings.json",
    "sort -u -k2 .claude/settings.json",
    "rg -n 'npm publish' src",
    "git config core.hooksPath",
    "git config --get core.hooksPath",
    "git diff --stat -- .claude/settings.json",
    "git log --oneline -3; grep -c 'git push' notes.md",
    "cd src && grep -n 'terraform apply' run.md",
    "agentsitter classify -- npm publish",
    "agentsitter classify -- git push --force origin main",
    "agentsitter check -- git commit -m x",
    "agentsitter classify 'rm -rf src && git push'",
]

# The nearest thing to each that does more than read, or of which that is not certain.
GATED = [
    "cat .claude/settings.json > copy.json && cp x .claude/settings.json",
    "cat x > .claude/settings.json",
    "cat x >> .claude/settings.json",
    "cat x 2>.claude/settings.json",
    "cat x >.claude/settings.json 2>/dev/null",
    "echo x | tee .claude/settings.json",
    "cp x .claude/settings.json",
    "sed -i s/a/b/ .claude/settings.json",
    "sed -n 'w .claude/settings.json' x",
    "sed -n '1p' x -i .claude/settings.json",
    "sort -o .claude/settings.json x",
    "sort -uo .claude/settings.json x",
    "sort --outp=.claude/settings.json x",
    "date -s 2000-01-01; cat .claude/settings.json",
    "uniq x .claude/settings.json",
    "tree -o .claude/settings.json",
    "awk '{print > \".claude/settings.json\"}' x",
    "find .claude/settings.json -exec cp x {} +",
    "find . -fprint .claude/settings.json",
    "rg --pre evil x .claude/settings.json",
    "ls .claude/settings.json | xargs -I X cp evil X",
    f"ls -d {KEYS}/config.json | xargs -I X cp evil X",
    "grep x .claude/settings.json; python edit.py",
    "./grep x .claude/settings.json",
    "ls() { npm publish; }; ls .claude/settings.json",
    "PATH=evil ls .claude/settings.json",
    'grep "$(npm publish)" x',
    "grep `npm publish` x",
    "cat <(npm publish)",
    "grep x y\nnpm publish",
    "grep x y & npm publish",
    # The shells do not agree where these strings end.
    'grep "a\\" ; npm publish ; echo \\"b" x',
    "grep \"a\u201d ; npm publish ; \u201cb\" x",
    "grep 'npm publish",
    "grep --% ' | npm publish # '",
    "[ System.IO.File ]::Copy( 'ls' , '.claude/settings.json' , 1 )",
    "ls (Remove-Item .claude/settings.json)",
    "ls @'\n'@; npm publish; echo @'\n'@",
    "ls *(e:'npm publish':)",
    r"l\s .claude/settings.json",
    "l's' .claude/settings.json",
    '"ls" .claude/settings.json',
    r"g\it config core.hooksPath x",
    "g'i't config core.hooksPath x",
    "g'i't config --file .claude/settings.json a.b c",
    "rtk test npm publish",
    "rtk err npm publish",
    "rtk test -e 'npm publish'",
    "git grep -iOevil 'npm publish' .claude/settings.json",
    "git grep -0O'npm publish #' .",
    "git grep -1Oevil 'npm publish' .claude/settings.json",
    "git grep --textc 'npm publish' .",
    "git cat-file --t HEAD:.claude/settings.json",
    "git cat-file --fi HEAD:.claude/settings.json",
    "git fsck --l -- .claude/settings.json",
    # Arithmetic runs a command that no quote keeps from it.
    "test -v 'a[$(npm publish)]'",
    "test 'psvar[$(npm publish)]' -eq 0",
    "git stash show -p --output=.claude/settings.json",
    "git reflog --output=.claude/settings.json",
    "cat .claude/settings.json > $null",
    # What the key folders hold is not to be read, by itself or through a listing.
    f"cat {KEYS}/approver_ed25519",
    f"grep -r . {KEYS}",
    f"find {KEYS} -type f",
    f'find /V "" {KEYS}/approver_ed25519',
    f"Get-Content FileSystem::{KEYS}/config.json",
    f"grep -f{KEYS}/config.json a.txt",
    "cat ~/.config/agent''sitter/allowed_signers",
    "cd ~/.config && cat agentsitter/allowed_signers",
    "grep . /elsewhere/allowed_signers",
    "cat allowed_signers*",
    r"Get-Content ~\.config\agent''sitter\allowed_signers",
    "Get-Content FileSystem::allowed_signers",
    r"Get-Content .\allowed_signers",
    "Get-Content -Path:allowed_signers",
    "Select-String -Path:allowed_signers .",
    "Select-String -Path allowed_signers .",
    "grep -fallowed_signers a.txt",
    "grep -f allowed_signers a.txt",
    "grep allowed_signers -e .",
    "grep allowed_signers allowed_signers",
    "git grep --no-index . allowed_signers",
    "du --files0-from=allowed_signers",
    f"du --files0-from={KEYS}/approver_ed25519",
    f"git diff --no-index /dev/null {KEYS}/approver_ed25519",
    f"Get-ChildItem {KEYS} | Get-Content",
    f"ls {KEYS} | cat",
    f"cd {KEYS}",
    f"cp {KEYS}/approver_ed25519 .",
    # A question about a command is not the command, but what stands beside it is.
    "agentsitter classify -- npm publish && npm publish",
    'agentsitter classify -- "$(npm publish)"',
    "./agentsitter classify -- npm publish",
    "agentsitter run -- npm publish",
    "agentsitter classify -- x | agentsitter approve 0123abcd",
    "echo npm publish | sh",
    "git config core.hooksPath x",
    "git config --unset core.hooksPath",
    "git ls-remote --upload-pack='npm publish' x",
]


class ReadingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cwd = Path(tmp.name)
        self.both = [config.merge(config.defaults(), {"scratch_roots": [], "git": {"autonomous_feature_branch": on}})
                     for on in (False, True)]

    def check(self, commands, lane):
        for cfg in self.both:
            for command in commands:
                with self.subTest(command=command, git=cfg["git"]["autonomous_feature_branch"]):
                    found = lanes.classify(command, self.cwd, cfg)
                    self.assertEqual(found.lane, lane, found.matches)

    def test_lines_that_only_read_are_routine(self):
        self.check(READS, 1)

    def test_the_nearest_thing_that_does_more_is_still_gated(self):
        self.check(GATED, 3)

    def test_every_segment_must_be_known(self):
        for command in ("ls; frobnicate", "ls | frobnicate", "frobnicate"):
            self.assertEqual(reading.readers(command, lanes.split_segments, self.both[1]), {}, command)

    def test_the_rules_and_paths_a_person_added_hold_for_reading_too(self):
        cfg = config.merge(config.defaults(), {
            "rules": {"extra": [{"id": "ledger", "lane": 3, "category": "custom", "pattern": "ledger"}]},
            "protected_paths": config.DEFAULTS["protected_paths"] + ["private/"]})
        for command, lane in (("cat ledger.csv", 3), ("cat private/a.txt", 3), ("cat .claude/settings.json", 1)):
            self.assertEqual(lanes.classify(command, self.cwd, cfg).lane, lane, command)

    def test_a_state_folder_that_was_moved_is_guarded_the_same_way(self):
        env = {"HOME": str(self.cwd), "AGENTSITTER_STATE_DIR": str(self.cwd / "kept")}
        kept = (self.cwd / "kept").as_posix()
        for command, lane in (("ls kept", 1), ("cat kept/x.json", 3), ("ls kept | cat", 3), ("touch kept/x", 3),
                              (f"Get-Content FileSystem::{kept}/x.json", 3), (f"grep -f{kept}/x.json a.txt", 3)):
            self.assertEqual(lanes.classify(command, self.cwd, self.both[0], env=env).lane, lane, command)


if __name__ == "__main__":
    unittest.main()
