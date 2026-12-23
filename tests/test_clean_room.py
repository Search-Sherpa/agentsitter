"""Clean-room scan: the repository must not leak machine paths, addresses, pinned models or CRLF.

Extra banned terms (names, hostnames and so on) are private. They come from
outside the tracked files, so the list itself never lands in the repository:

  .lint-banned.local             one term per line, ignored by git, loaded when
                                 present in this checkout or, for a linked
                                 worktree, in the primary checkout
  AGENTSITTER_LINT_BANNED_FILE   another file with one term per line, added to it
  AGENTSITTER_LINT_BANNED        comma-separated terms, added to both

With none of these the private scan does not run, and a line on stderr says so.
A source that is there but cannot be read, or a named file that is missing, also
fails the test. A finding names a private term only by its number in the order
above (blank lines and repeats are not counted), never by its text.

That promise covers the findings and messages this module writes; its notices
are fixed texts that do not depend on the terms. A traceback printed by the test
runner shows local file paths as usual.

Every pattern below is assembled from fragments, so this file contains no
literal example of anything it bans and does not flag itself.
"""

import io
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent

SKIP_DIRS = {".git", "__pycache__", "build", "dist", ".eggs", ".venv", "venv",
             ".pytest_cache", ".mypy_cache", ".ruff_cache"}
SKIP_SUFFIXES = (".pyc", ".pyo")
# A local banned-terms list kept in the checkout (and ignored by git) holds the
# very terms it bans, so it is never scanned. Compared in lower case: where file
# names ignore case, the list is found under any spelling.
LOCAL_LIST = ".lint-banned.local"
SKIP_FILES = {LOCAL_LIST}
# The build writes these into a source archive, with the line endings of the
# machine that built it. They are made from files this scan already reads.
GENERATED_AT_ROOT = {"PKG-INFO", "setup.cfg"}

ALLOWED_MAIL_DOMAIN = "example" + "." + "invalid"
FAMILIES = ["gem" + "ini", "cla" + "ude", "g" + "pt", "gr" + "ok"]
NOT_APPLIED = "private banned-terms list not found or empty; private scan NOT applied"
UNREAD = "a private banned-terms source could not be read; it was NOT applied"
COLON = ":"
CR = chr(13)


def _build_patterns():
    users = "Us" + "ers"
    home = "ho" + "me"
    return [
        ("drive-letter path",
         re.compile(r"(?<![A-Za-z0-9])[A-Za-z]" + COLON + r"[\\/][\w.~$-]")),
        ("home directory path",
         re.compile("/(?:" + users + "|" + home + r")/[^/\s]+/")),
        ("windows profile path",
         re.compile(r"\\(?:" + users + r"|Documents and Settings)\\[^\\\s]+")),
        ("email address",
         re.compile(r"[\w.+-]+" + "@" + r"([\w-]+(?:\.[\w-]+)+)")),
        ("pinned model id",
         re.compile(r"(?<![\w-])(?:" + "|".join(FAMILIES) + r")-\d", re.IGNORECASE)),
    ]


PATTERNS = _build_patterns()


def primary_checkout(root):
    """The primary checkout that root belongs to, or None when it cannot be told.

    In a linked worktree .git is a file naming a private git directory, and the
    commondir file in there leads to the .git directory of the primary checkout.
    """
    try:
        dot_git = Path(root) / ".git"
        if dot_git.is_dir():
            return Path(root)
        key, _, value = dot_git.read_text(encoding="utf-8").partition(COLON)
        if key != "gitdir" or not value.strip():
            return None
        git_dir = Path(root) / value.strip()
        common = (git_dir / "commondir").read_text(encoding="utf-8").strip()
        shared = (git_dir / common).resolve()
        return shared.parent if common and shared.name == ".git" and shared.is_dir() else None
    except (OSError, ValueError, RuntimeError):
        return None


def banned_terms(env, root):
    """Private terms from the local list, then the file and terms named in env.

    Returns (terms, unread); unread is True when a source could not be read. The
    local list is the one in root, else the one in its primary checkout.
    """
    terms, unread = [], False

    def load(listed, optional):
        nonlocal unread
        try:
            # utf-8-sig: a byte order mark would otherwise hide the first term.
            terms.extend(Path(listed).read_text(encoding="utf-8-sig").splitlines())
            return True
        except FileNotFoundError:
            unread = unread or not optional
        except (OSError, ValueError):
            unread = True
        return False

    if not load(Path(root) / LOCAL_LIST, optional=True):
        primary = primary_checkout(root)
        if primary is not None:
            load(primary / LOCAL_LIST, optional=True)
    if env.get("AGENTSITTER_LINT_BANNED_FILE"):
        load(env["AGENTSITTER_LINT_BANNED_FILE"], optional=False)
    terms += env.get("AGENTSITTER_LINT_BANNED", "").split(",")
    return list(dict.fromkeys(t.strip() for t in terms if t.strip())), unread


def banned_terms_with_notices(env, root, stream):
    """banned_terms, with visible lines on stream for what was not applied."""
    terms, unread = banned_terms(env, root)
    for notice, wanted in ((UNREAD, unread), (NOT_APPLIED, not terms)):
        if wanted:
            stream.write("\nNOTICE: " + notice + "\n")
            stream.flush()
    return terms, unread


def hide_terms(label, terms):
    """A file path can hold a private term too, so blank it out of the label."""
    for term in sorted(terms, key=len, reverse=True):
        label = re.sub(re.escape(term), "[private]", label, flags=re.IGNORECASE)
    return label


def withhold(findings, terms):
    """Replace every finding whose own wording still shows a private term.

    A term can equal a word the findings use, or reappear when a path is blanked.
    Very short terms can match the replacement as well; the last resort is an
    empty line, which matches nothing and still counts as a finding.
    """
    lowered = [t.lower() for t in terms]
    safe = []
    for number, finding in enumerate(findings, start=1):
        for wording in (finding, f"finding #{number}: details withheld", f"#{number}", ""):
            if not any(term in wording.lower() for term in lowered):
                safe.append(wording)
                break
    return safe


def scan_text(label, text, extra_terms=()):
    """Return 'label:line: class' findings for one file's text.

    extra_terms are private: a finding gives the number of the term, not the term.
    """
    findings = []
    label = hide_terms(label, extra_terms)
    lowered_terms = [t.lower() for t in extra_terms]
    for number, line in enumerate(text.split("\n"), start=1):
        if CR in line:
            findings.append(f"{label}:{number}: carriage return (use LF line endings)")
        for name, pattern in PATTERNS:
            for found in pattern.finditer(line):
                if name == "email address" and found.group(1).lower() == ALLOWED_MAIL_DOMAIN:
                    continue
                findings.append(f"{label}:{number}: {name}")
                break
        lower = line.lower()
        for position, term in enumerate(lowered_terms, start=1):
            if term in lower:
                findings.append(f"{label}:{number}: private term #{position}")
    return findings


def repo_files(root=REPO_ROOT):
    for directory, dirs, files in os.walk(root):
        dirs[:] = sorted(
            d for d in dirs
            if d not in SKIP_DIRS
            and not d.endswith(".egg-info")
            and not (d == ".worktrees" and Path(directory) == Path(root))
        )
        for name in sorted(files):
            if name.endswith(SKIP_SUFFIXES) or name.lower() in SKIP_FILES:
                continue
            if name in GENERATED_AT_ROOT and Path(directory) == Path(root):
                continue
            if name == ".git" and Path(directory) == Path(root):
                continue  # in a git worktree, .git is a file naming the main checkout
            yield Path(directory) / name


def scan_repo(root=REPO_ROOT, extra_terms=()):
    findings = []
    for path in repo_files(root):
        label = path.relative_to(root).as_posix()
        try:
            text = path.read_bytes().decode("utf-8", "replace")
        except OSError:  # its message holds the path, and so perhaps a private term
            findings.append(hide_terms(label, extra_terms) + ": cannot be read")
            continue
        findings += scan_text(label, text, extra_terms)
    return withhold(findings, extra_terms)


def assert_clean(case, env, root, stream):
    terms, unread = banned_terms_with_notices(env, root, stream)
    problems = scan_repo(root, terms) + ([UNREAD] if unread else [])
    if problems:
        case.fail("clean-room leaks:\n" + "\n".join(problems))


class CleanRoomTest(unittest.TestCase):
    def test_the_repository_has_no_leaks(self):
        files = list(repo_files())
        # Prove the walk saw the repository, not an empty directory.
        names = {p.relative_to(REPO_ROOT).as_posix() for p in files}
        # Not assertIn: it would print every file name, unredacted.
        for wanted in ("agentsitter/enforce.py", "tests/test_clean_room.py"):
            self.assertTrue(wanted in names, "the walk did not see " + wanted)
        assert_clean(self, os.environ, REPO_ROOT, sys.stderr)


class ScannerPositiveControlTest(unittest.TestCase):
    """The scanner must catch each leak class, or a clean result means nothing."""

    PLANTED = {
        "drive-letter path": "see " + "C" + COLON + "/" + "work/notes.txt",
        "drive-letter path (backslash)": "path=" + "D" + COLON + "\\" + "src\\app",
        "home directory path": "cd " + "/" + "home" + "/" + "alice" + "/project",
        "macOS user path": "open " + "/" + "Us" + "ers" + "/" + "bob" + "/x",
        "windows profile path": "dir " + "\\" + "Us" + "ers" + "\\" + "carol" + "\\Desktop",
        "email address": "contact " + "someone" + "@" + "corp" + ".test",
        "pinned model id (gemini)": "model " + FAMILIES[0] + "-" + "2.5-pro",
        "pinned model id (claude)": "model " + FAMILIES[1].upper() + "-" + "4",
        "pinned model id (gpt)": "model " + FAMILIES[2] + "-" + "4o",
        "pinned model id (grok)": "model " + FAMILIES[3] + "-" + "3",
        "carriage return": "line one" + CR,
    }

    def test_each_planted_leak_is_caught(self):
        for label, line in self.PLANTED.items():
            with self.subTest(leak=label):
                self.assertNotEqual(scan_text("planted", line), [], f"missed: {label}")

    def test_allowed_shapes_are_not_flagged(self):
        clean = [
            "builder" + "@" + ALLOWED_MAIL_DOMAIN,
            "https" + COLON + "//example.com/a",
            "model " + FAMILIES[0] + "-REPLACE-WITH-YOUR-MODEL",
            "path ~/.config/agentsitter/config.json",
        ]
        for line in clean:
            with self.subTest(line=line):
                self.assertEqual(scan_text("clean", line), [])

    def test_an_env_supplied_banned_term_is_caught(self):
        term = "Plan" + "ted" + "Corp"
        with tempfile.TemporaryDirectory() as tmp:
            terms = banned_terms({"AGENTSITTER_LINT_BANNED": " other , " + term}, tmp)[0]
        self.assertEqual(terms, ["other", term])
        found = scan_text("planted", "made by " + term.lower() + " staff", terms)
        self.assertEqual(found, ["planted:1: private term #2"])

    def test_a_file_supplied_banned_term_is_caught(self):
        term = "Plan" + "ted" + "Host"
        with tempfile.TemporaryDirectory() as tmp:
            listed = Path(tmp) / "banned.txt"
            listed.write_bytes(("\n" + term + "\n").encode("utf-8"))
            terms = banned_terms({"AGENTSITTER_LINT_BANNED_FILE": str(listed)}, tmp)[0]
        self.assertEqual(terms, [term])
        self.assertEqual(scan_text("planted", "on " + term.upper(), terms),
                         ["planted:1: private term #1"])

    def test_the_walk_skips_build_output_and_caches(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            leak = "x " + "/" + "home" + "/" + "dave" + "/y\n"
            for rel in ("src/a.txt", "__pycache__/b.txt", "pkg.egg-info/c.txt", "build/d.txt",
                        ".git/e.txt", "f.pyc", ".worktrees/w/g.txt", "src/.worktrees/h.txt"):
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(leak.encode("utf-8"))
            self.assertEqual(
                scan_repo(root),
                ["src/a.txt:1: home directory path", "src/.worktrees/h.txt:1: home directory path"],
            )


class PrivateListTest(unittest.TestCase):
    """The private list is found, its absence is announced, its terms stay hidden."""

    TERM = "Plan" + "ted" + "Name"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()

    def write(self, rel, text):
        path = self.tmp / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
        return path

    def linked_worktree(self, gitdir, commondir="../..\n"):
        """A hand-made worktree 'linked' of the checkout 'primary', without git."""
        self.write("primary/.git/worktrees/linked/commondir", commondir)
        self.write("linked/.git", "gitdir" + COLON + " " + gitdir + "\n")
        return self.tmp / "linked"

    def test_a_list_in_the_checkout_is_loaded_automatically(self):
        self.write(LOCAL_LIST, "\n" + self.TERM + "\n  second one \n")
        stream = io.StringIO()
        self.assertEqual(banned_terms_with_notices({}, self.tmp, stream),
                         ([self.TERM, "second one"], False))
        self.assertEqual(stream.getvalue(), "")

    def test_the_environment_adds_to_the_list(self):
        self.write(LOCAL_LIST, self.TERM + "\n")
        listed = self.write("more.txt", "from file\n" + self.TERM + "\n")
        env = {"AGENTSITTER_LINT_BANNED": "from env",
               "AGENTSITTER_LINT_BANNED_FILE": str(listed)}
        self.assertEqual(banned_terms(env, self.tmp),
                         ([self.TERM, "from file", "from env"], False))

    def test_a_byte_order_mark_does_not_hide_the_first_term(self):
        self.write(LOCAL_LIST, chr(0xFEFF) + self.TERM + "\n")
        self.assertEqual(banned_terms({}, self.tmp), ([self.TERM], False))

    def test_a_missing_or_empty_list_is_announced(self):
        for content in (None, "\n  \n"):
            with self.subTest(content=content):
                if content is not None:
                    self.write(LOCAL_LIST, content)
                stream = io.StringIO()
                assert_clean(self, {}, self.tmp, stream)
                self.assertEqual(banned_terms({}, self.tmp), ([], False))
                self.assertEqual(stream.getvalue(), "\nNOTICE: " + NOT_APPLIED + "\n")

    def test_a_linked_worktree_uses_the_list_of_the_primary_checkout(self):
        self.write("primary/" + LOCAL_LIST, self.TERM + "\n")
        absolute = str(self.tmp / "primary" / ".git" / "worktrees" / "linked")
        for gitdir in (absolute, "../primary/.git/worktrees/linked"):
            with self.subTest(gitdir=gitdir):
                root = self.linked_worktree(gitdir)
                self.assertEqual(primary_checkout(root), self.tmp / "primary")
                self.assertEqual(banned_terms({}, root), ([self.TERM], False))

    def test_a_broken_worktree_link_means_not_found(self):
        self.write("primary/" + LOCAL_LIST, self.TERM + "\n")
        good = "../primary/.git/worktrees/linked"
        for gitdir, commondir in ((good, ""), (good, "../../elsewhere"), (good, chr(0)),
                                  (good, "../missing/.git"),
                                  ("", "../.."), ("../missing", "../.."), (chr(0), "../..")):
            with self.subTest(gitdir=gitdir, commondir=commondir):
                root = self.linked_worktree(gitdir, commondir)
                self.assertIsNone(primary_checkout(root))
                self.assertEqual(banned_terms({}, root), ([], False))
        (self.tmp / "linked" / ".git").write_bytes(b"\xff\xfe not a link")
        self.assertIsNone(primary_checkout(self.tmp / "linked"))

    def test_a_private_term_is_reported_without_being_printed(self):
        self.write(LOCAL_LIST, "unused\n" + self.TERM + "\n")
        self.write("notes.txt", "fine\nmade by " + self.TERM.upper() + " staff\n")
        self.write("docs/" + self.TERM + ".txt", self.TERM + "\n")
        failure, printed = self.failure({})
        self.assertTrue("notes.txt:2: private term #2" in failure, "the term in a file was missed")
        self.assertTrue("docs/[private].txt:1: private term #2" in failure, "the path was not blanked")
        self.assertTrue(self.TERM.lower() not in (failure + printed).lower(), "a private term was printed")

    def test_a_term_equal_to_a_word_of_the_findings_is_withheld(self):
        self.write("notes.txt", "one Private word\n")
        for terms, expected in ((["private"], ["finding #1: details withheld"]),
                                (["term", "private"], ["finding #1: details withheld"]),
                                (["private", "finding"], ["#1"]),
                                (["e", "#"], [""])):
            with self.subTest(expected=expected):
                found = scan_repo(self.tmp, terms)
                shown = "\n".join(found).lower()
                self.assertTrue(not any(term in shown for term in terms), "a private term was printed")
                self.assertTrue(found == expected, "unexpected findings")

    def test_a_term_that_blanking_or_case_folding_brings_back_is_withheld(self):
        # Blanking "xx" in "axxb" yields "a[private]b"; U+0130 changes length in lower case.
        for name, terms in (("axxb.txt", ["xx", "a[priv"]),
                            ("i" + chr(0x307) + "pek.txt", [chr(0x130) + "pek"])):
            with self.subTest(terms=len(terms)):
                found = withhold([hide_terms(name, terms) + ":1: carriage return"], terms)
                self.assertTrue(found == ["finding #1: details withheld"], "the finding was not withheld")

    def test_a_source_that_cannot_be_read_is_announced_and_fails(self):
        self.write("notes.txt", "fine\n")
        other = {"AGENTSITTER_LINT_BANNED": "from env"}
        missing = dict(other, AGENTSITTER_LINT_BANNED_FILE=str(self.tmp / (self.TERM + ".txt")))
        with self.subTest(source="missing file named in env"):
            self.check_unread(missing)
        denied = PermissionError(13, "denied", self.TERM)
        with self.subTest(source="unreadable list"), \
                mock.patch.object(Path, "read_text", side_effect=denied):
            self.check_unread(other)
        (self.tmp / LOCAL_LIST).write_bytes(self.TERM.encode("utf-8") + b"\n\xff\n")
        with self.subTest(source="list that is not UTF-8"):
            self.check_unread(other)
        with self.subTest(source="no other source"):
            failure, printed = self.failure({})
            self.assertTrue(UNREAD in failure and UNREAD in printed and NOT_APPLIED in printed,
                            "both notices were expected")

    def check_unread(self, env):
        self.assertEqual(banned_terms(env, self.tmp), (["from env"], True))
        failure, printed = self.failure(env)
        self.assertTrue(failure == "clean-room leaks:\n" + UNREAD, "unexpected failure text")
        self.assertTrue(printed == "\nNOTICE: " + UNREAD + "\n", "unexpected notice")

    def failure(self, env):
        """The failure text of a scan that must fail, and what it wrote to the stream."""
        stream = io.StringIO()
        with self.assertRaises(AssertionError) as caught:
            assert_clean(self, env, self.tmp, stream)
        return str(caught.exception), stream.getvalue()

    def test_the_list_is_skipped_under_any_spelling(self):
        leak = "x " + "/" + "home" + "/" + "erin" + "/y\n"
        self.write(LOCAL_LIST.upper(), leak)
        self.write("seen.txt", leak)
        self.assertEqual(scan_repo(self.tmp), ["seen.txt:1: home directory path"])

    def test_an_unreadable_file_is_reported_without_its_private_name(self):
        self.write(LOCAL_LIST, self.TERM + "\n")
        self.write(self.TERM + ".txt", "fine\n")
        denied = PermissionError(13, "denied", self.TERM + ".txt")
        terms, _ = banned_terms({}, self.tmp)
        with mock.patch.object(Path, "read_bytes", side_effect=denied):
            self.assertEqual(scan_repo(self.tmp, terms), ["[private].txt: cannot be read"])


if __name__ == "__main__":
    unittest.main()
