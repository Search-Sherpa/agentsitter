"""The git allowlist used while `git.autonomous_feature_branch` is on. Standard library only.

With the setting on, the git hooks let some commits and pushes through without a
signed approval, and they trust the repository's own state to decide which. A
list of dangerous git commands can never be complete: git has too many ways to
move a ref, skip a hook or redirect a remote. So while the setting is on the
shell rules work the other way round. A git command line is routine only when it
has one of the forms below; anything else, including any form this module cannot
read with certainty, is lane 3.

`violation()` returns a short reason when a command segment is not an allowed
git form, and None when it is. Plain `git commit` and `git push` forms that pass
here are still lane 3 in `lanes.py` and are then left to the installed hooks.
"""

import fnmatch
import os
import re
import shlex

# git named bare or by a path (`/usr/bin/git`, `C:\\Git\\cmd\\git.exe`).
GIT_WORD = re.compile(r"(?:^|[\s/\\\x22'])git(?:\.exe)?(?=[\s\x22']|$)", re.IGNORECASE)
FIRST_WORD = re.compile(r"^\s*(?:&\s*)?(?:(?:then|do|else|elif|if|while|until|!|\{|time|rtk)\s+)*"
                        r"(?:\x22([^\x22]*)\x22|'([^']*)'|(\S+))", re.IGNORECASE)
# A shell changes these before git sees any word: variables and command output,
# brace expansion, PowerShell's backtick escape, and a backslash that escapes a
# space, a quote or another backslash (PowerShell and POSIX shells disagree on it).
SHELL_REWRITE = re.compile(r"[$`]|\{[^{}\s]*(?:,|\.\.)[^{}\s]*\}|\\[\s\x22'\\]")
GLOB = re.compile(r"[*?\[]")
# Commands that only print their arguments may mention git in passing.
TEXT_COMMANDS = {"echo", "printf", "grep", "egrep", "fgrep", "rg", "findstr", "cat", "head", "tail",
                 "less", "more", "man", "which", "where", "type", "select-string", "write-host",
                 "write-output", "wc", "sort", "uniq", "cut", "tr", "awk"}
CONTROL_WORDS = {"then", "do", "else", "elif", "if", "while", "until", "!", "{", "time", "rtk"}
GLOBAL_OPTIONS = {"--no-pager", "-P", "--no-optional-locks"}

# Subcommands that only read. Options that run a program or write a file are refused below.
READ_ONLY = {
    "status", "diff", "log", "show", "blame", "annotate", "grep", "shortlog", "describe", "rev-parse",
    "rev-list", "ls-files", "ls-tree", "ls-remote", "cat-file", "show-ref", "whatchanged", "merge-base",
    "name-rev", "var", "help", "version", "count-objects", "check-ignore", "check-attr", "diff-tree",
    "diff-index", "diff-files", "for-each-ref", "range-diff", "cherry", "show-branch", "verify-commit",
    "verify-tag", "fsck", "check-ref-format", "hash-object",
}
READ_REFUSED = re.compile(r"^(?:--output(?:=|$)|-O|--open-files-in-pager|--ext-diff$|-w$|--write$|--stdin-paths$)")
# Local work on the files and the index. None of these moves a branch or reaches a remote.
# Not `apply`: with `--unsafe-paths` (in any abbreviation) a patch can write into .git.
LOCAL = {"add", "mv", "restore", "format-patch"}


def _flags(args):
    """The option words before a `--`, and everything after it."""
    if "--" in args:
        at = args.index("--")
        return args[:at], args[at + 1:]
    return args, []


def _only(words, allowed, takes_value=()):
    """None when every option is in `allowed`; options in `takes_value` consume the next word."""
    i = 0
    while i < len(words):
        word = words[i]
        if word.startswith("-"):
            name = word.split("=", 1)[0]
            if name not in allowed and name not in takes_value:
                return f"option {word.split('=', 1)[0]} is not in the allowlist"
            if name in takes_value and "=" not in word:
                i += 1
        i += 1
    return None


def _positional(words, takes_value=()):
    out, i = [], 0
    while i < len(words):
        word = words[i]
        if word.startswith("-"):
            if word.split("=", 1)[0] in takes_value and "=" not in word:
                i += 1
        else:
            out.append(word)
        i += 1
    return out


def _commit(args):
    before, _ = _flags(args)
    i = 0
    while i < len(before):
        word = before[i]
        if word in ("-m", "-F", "--message", "--file", "--author", "--date", "-C", "-c", "--cleanup"):
            if word in ("-C", "-c"):
                return "commit -C/-c reuses another commit's message and metadata"
            i += 2
            continue
        if word.startswith(("--message=", "--file=", "--author=", "--date=", "--cleanup=")):
            i += 1
            continue
        if word in ("-a", "--all", "-q", "--quiet", "-v", "--verbose", "-s", "--signoff", "--allow-empty",
                    "--allow-empty-message", "-e", "--edit", "--no-edit", "-u", "--untracked-files",
                    "-o", "--only", "-i", "--include", "--no-status", "--status"):
            i += 1
            continue
        if re.fullmatch(r"-[aqvsuoi]*m", word):  # -am MESSAGE
            i += 2
            continue
        if re.fullmatch(r"-[aqvsuoi]+", word):
            i += 1
            continue
        if word.startswith("-"):
            return f"commit option {word.split('=', 1)[0]} is not in the allowlist"
        i += 1  # a pathspec
    return None


def _push(args, remotes):
    flags = [a for a in args if a.startswith("-")]
    problem = _only(flags, {"-q", "--quiet", "-u", "--set-upstream", "-v", "--verbose", "--porcelain",
                            "--progress", "--no-progress"})
    if problem:
        return "push " + problem
    if "--" in args:
        return "push with -- is not in the allowlist"
    rest = [a for a in args if not a.startswith("-")]
    if len(rest) < 2:
        return "a push must name an allowed remote and at least one branch"
    if rest[0] not in remotes:
        return "the push target is not a listed remote name"
    for spec in rest[1:]:
        if spec.startswith("+") or GLOB.search(spec):
            return "a forced or wildcard refspec is not in the allowlist"
    return None


def _fetch(name, args):
    allowed = {"-q", "--quiet", "-v", "--verbose", "-p", "--prune", "--no-tags", "--tags", "--all",
               "--progress", "--no-progress"}
    problem = _only([a for a in args if a.startswith("-")], allowed)
    if problem:
        return f"{name} {problem}"
    for spec in (a for a in args if not a.startswith("-")):
        if ":" in spec.split("://", 1)[-1] or spec.startswith("+") or GLOB.search(spec):
            return f"{name} with a refspec that writes a ref is not in the allowlist"
    return None


def _checkout(args):
    before, after = _flags(args)
    problem = _only(before, {"-q", "--quiet", "-t", "--track", "--no-track", "--guess", "--no-guess"},
                    takes_value=("-b",))
    if problem:
        return "checkout " + problem
    return None


def _switch(args):
    problem = _only(args, {"-q", "--quiet", "-t", "--track", "--no-track", "--guess", "--no-guess",
                           "-d", "--detach"}, takes_value=("-c", "--create"))
    return "switch " + problem if problem else None


def _branch(args):
    listing = {"-a", "--all", "-r", "--remotes", "-v", "-vv", "--verbose", "-l", "--list", "--show-current",
               "--no-color", "--color", "--no-column", "--column", "-i", "--ignore-case"}
    valued = ("--contains", "--no-contains", "--merged", "--no-merged", "--sort", "--format", "--points-at")
    flags = [a for a in args if a.startswith("-")]
    problem = _only(flags, listing, takes_value=valued)
    if problem:
        return "branch " + problem
    names = _positional(args, valued)
    if flags and names and not any(f in ("-l", "--list") for f in flags):
        return "branch with options and names is not in the allowlist"
    if not flags and len(names) > 2:
        return "branch with more than a new name and a start point is not in the allowlist"
    return None


def _remote(args):
    if not args or args in (["-v"], ["--verbose"]):
        return None
    if args[0] == "show" or (args[0] == "get-url" and _only(args[1:], {"--push", "--all"}) is None):
        return None
    return "only `git remote`, `remote -v`, `remote show` and `remote get-url` are in the allowlist"


def _config(args):
    scopes = {"--local", "--global", "--system", "--worktree", "--show-origin", "--show-scope", "--name-only",
              "-z", "--null", "--includes", "--no-includes"}
    words = [a for a in args if a not in scopes and not a.startswith("--type=")]
    if not words:
        return "config with no action is not in the allowlist"
    if words[0] in ("--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l", "get", "list"):
        return None
    if len(words) == 2 and words[0].lower() in ("user.name", "user.email") and not words[1].startswith("-"):
        return None
    return "only reading config, and setting user.name or user.email, are in the allowlist"


def _reset(args):
    """Only unstaging: `git reset`, `git reset HEAD [paths]`, `git reset -- paths`. HEAD stays put."""
    before, _ = _flags(args)
    if _only(before, {"-q", "--quiet"}):
        return "reset with a mode or other option moves a branch; it is not in the allowlist"
    names = [a for a in before if not a.startswith("-")]
    if names and names[0] not in ("HEAD", "@"):
        return "reset to anything but HEAD moves a branch; it is not in the allowlist"
    return None


def _stash(args):
    if not args or args[0] in ("push", "save", "list", "show", "apply", "pop") or args[0].startswith("-"):
        return None
    return f"stash {args[0]} is not in the allowlist"


def _tag(args):
    if _only([a for a in args if a.startswith("-")],
             {"-l", "--list", "-n"}, takes_value=("--contains", "--no-contains", "--points-at", "--sort",
                                                  "--merged", "--no-merged", "--format")):
        return "tag options other than listing are not in the allowlist"
    if _positional(args, ("--contains", "--no-contains", "--points-at", "--sort", "--merged", "--no-merged",
                          "--format")) and not any(a in ("-l", "--list") for a in args):
        return "creating a tag is not in the allowlist"
    return None


def _clean(args):
    if any(a in ("-n", "--dry-run") or re.fullmatch(r"-[a-zA-Z]*n[a-zA-Z]*", a) for a in args):
        return None
    return "clean is allowed only as a dry run"


def _worktree(args, settings):
    """Only create fresh branches. Never move a ref or reuse another checkout."""
    if args[:1] == ["list"]:
        return None
    reason = "only worktree list or worktree add [--no-track] -b NEW .worktrees/NAME [BASE] is allowed"
    if args[:1] != ["add"]:
        return reason
    words = args[2:] if args[1:2] == ["--no-track"] else args[1:]
    if len(words) not in (3, 4) or words[0] != "-b":
        return reason
    branch, path = words[1:3]
    component = r"[A-Za-z0-9_][A-Za-z0-9_.-]*"
    if not re.fullmatch(r"(?:[.]worktrees|[.]claude/worktrees)/" + component, path):
        return reason
    if any(not re.fullmatch(component, part) or part.endswith((".", ".lock")) or ".." in part
           for part in branch.split("/")):
        return reason
    for pattern in settings["protected_branches"]:
        ref = pattern.casefold()
        if not ref.startswith("refs/"):
            ref = "refs/heads/" + ref
        if fnmatch.fnmatchcase("refs/heads/" + branch.casefold(), ref):
            return "worktree branch matches a protected branch"
    if len(words) == 4 and words[3] not in ("HEAD", "main", "master"):
        if not any(words[3] in (remote + "/main", remote + "/master")
                   for remote in settings["allowed_remotes"]):
            return reason
    return None


def _submodule(args):
    return None if args[:1] in ([], ["status"], ["summary"]) else "only submodule status is in the allowlist"


def _reflog(args):
    if not args or args[0] == "show" or args[0].startswith("-"):
        return None
    return "reflog changes are not in the allowlist"


def _subcommand(name, args, cfg):
    if name in READ_ONLY:
        for word in args:
            if READ_REFUSED.match(word):
                return f"{name} {word.split('=', 1)[0]} can run a program or write a file"
        return None
    if name in LOCAL:
        return None
    if name == "rm":
        return None  # a forced rm is caught by its own rule
    checks = {"commit": _commit, "checkout": _checkout, "switch": _switch, "branch": _branch,
              "remote": _remote, "config": _config, "reset": _reset, "stash": _stash, "tag": _tag,
              "clean": _clean, "submodule": _submodule, "reflog": _reflog}
    if name == "worktree":
        return _worktree(args, cfg["git"])
    if name == "push":
        return _push(args, cfg["git"]["allowed_remotes"])
    if name == "fetch":
        return _fetch(name, args)
    # `pull` is not allowed: even `--ff-only` can advance a protected local branch
    # (`git switch main && git pull --ff-only . feat`) without any hook running.
    if name in checks:
        return checks[name](args)
    return f"`git {name}` is not in the allowlist"


def _option_globs(segment):
    """True when an unquoted wildcard could expand to a name starting with `-`.

    The shell expands `*`, `?` and `[` against the files in the directory, so a file
    named `-n` or `--amend` would become an option git reads. A `--` word does not end
    the check: it may be the value of the option before it (`git commit -m -- ?n`).
    """
    quote, token, literal, globbed = None, [], [], False
    for ch in segment + " ":
        if quote:
            if ch == quote:
                quote = None
            else:
                literal.append(ch)
            token.append(ch)
            continue
        if ch in "\x22'":
            quote = ch
            token.append(ch)
        elif ch.isspace():
            if token and globbed:
                return True
            token, literal, globbed = [], [], False
        else:
            token.append(ch)
            if ch in "*?[" and not globbed and not literal:
                globbed = True
            elif ch in "*?[" and not globbed and literal[0] == "-":
                globbed = True
            elif not globbed:
                literal.append(ch)
    return False


# Commands that only read files may name a path ending in .git.
READ_COMMANDS = {"cat", "type", "ls", "dir", "get-content", "gc", "get-childitem", "gci", "test-path", "stat",
                 "file", "head", "tail", "less", "more", "wc", "du", "tree"} | TEXT_COMMANDS
URL_WORD = re.compile(r"[\x22']?\b[a-z][a-z0-9+.-]*://[^\s\x22']*[\x22']?", re.IGNORECASE)
DOT_GIT_TOKEN = re.compile(r"(?:^|[\s\x22'=,])(?:[^\s\x22'=,]*[/\\])?\.git[\x22']?(?=[\s;,)]|$)", re.IGNORECASE)


def git_dir_write(segment):
    """Why a command other than git, naming a path that ends in `.git`, could replace it, or None.

    A linked worktree's `.git` is a file pointing at its git directory; copying,
    moving or writing over it, or over the directory, changes what every check reads.
    """
    found = FIRST_WORD.match(segment)
    raw_first = next((g for g in found.groups() if g is not None), "") if found else ""
    first = os.path.basename(raw_first.replace("\\", "/")).lower()
    if first in ("git", "git.exe") or first in READ_COMMANDS:
        return None
    rest = segment[found.end():] if found else segment
    # A URL is not a local path; drop only the URL itself, so a local destination beside
    # it (`curl https://host/x -o .git`) is still judged.
    rest = URL_WORD.sub(" ", rest)
    if DOT_GIT_TOKEN.search(rest):
        return "a command that may write over a path named .git"
    return None


def violation(segment, cfg):
    """Why this command segment is not an allowed form while autonomy is on, or None."""
    if not GIT_WORD.search(segment):
        return None
    found = FIRST_WORD.match(segment)
    raw_first = next((g for g in found.groups() if g is not None), "") if found else ""
    first = os.path.basename(raw_first.replace("\\", "/")).lower()
    try:
        words = shlex.split(segment.lstrip().lstrip("&"), posix=True)
    except ValueError:
        return "a git command line that cannot be split into words"
    while words and (words[0].lower() in CONTROL_WORDS):
        words = words[1:]
    if first not in ("git", "git.exe"):
        if first in TEXT_COMMANDS:
            return None
        return "git run through another program, whose arguments cannot be read"
    if SHELL_REWRITE.search(segment):
        return "a git command line that the shell rewrites before git sees it"
    args = words[1:]
    while args and args[0] in GLOBAL_OPTIONS:
        args = args[1:]
    if not args:
        return None
    if args[0].startswith("-"):
        return f"git option {args[0].split('=', 1)[0]} before the subcommand is not in the allowlist"
    name, rest = args[0], args[1:]
    if any(GLOB.search(word) for word in rest if word.startswith("-")) or _option_globs(segment):
        return "a wildcard that the shell could expand into an option"
    return _subcommand(name, rest, cfg)
