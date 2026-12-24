"""Which command lines can only read. Standard library only.

The lane rules match text, so a search for the words "npm publish" or a look at a
protected settings file would be judged like the action itself. This module names the
lines for which that is plainly wrong. It works by allowlist, and on the whole line:
every command on it must have a form below, and nothing on it may write to a file, run
another program or be rewritten by the shell. One command that is not known here leaves
the whole line to the rules, because it could use what the others print.

A line means the same to a POSIX shell and to PowerShell only without the characters on
which they disagree, so those are refused as well.
"""

import re
import shlex

from . import gitallow

# What a command does with the names it is given. NAMES never opens a file for its content.
NAMES, CONTENT, QUERY, NEUTRAL = "names", "content", "query", "neutral"

# Commands without any option that writes a file or runs a program.
PLAIN = {
    **dict.fromkeys(("ls", "dir", "stat", "test", "[", "basename", "dirname", "realpath", "readlink", "which",
                     "get-childitem", "gci", "get-item", "test-path", "resolve-path", "split-path", "get-command",
                     "get-process", "get-ciminstance"), NAMES),
    # These only see what the command before them prints, unless they are given a file.
    **dict.fromkeys(("cat", "head", "tail", "wc", "cut", "tr", "du", "grep", "egrep", "fgrep", "diff", "cmp", "sha256sum",
                     "md5sum", "type", "get-content", "gc", "select-string", "get-filehash"), CONTENT),
    **dict.fromkeys(("select-object", "sort-object", "measure-object", "format-table", "format-list", "out-string"),
                    NAMES),
    # Their own words keep being judged as text: `echo` is how a line is handed to something else.
    **dict.fromkeys(("echo", "printf", "pwd", "true", "cd"), NEUTRAL),
}
# PowerShell hands these the files a listing names, not the text of the listing.
OPENS_WHAT_IT_IS_PIPED = {"cat", "type", "get-content", "gc", "select-string", "get-filehash", "diff"}

FIND_WORDS = {"-name", "-iname", "-path", "-ipath", "-type", "-maxdepth", "-mindepth", "-not", "-o", "-a", "-and",
              "-or", "-newer", "-size", "-mtime", "-mmin", "-empty", "-print", "-print0", "-H", "-L", "-P"}
SORT_OPTION = re.compile(r"-[bdfghinruVk0-9.,]+|--(?:reverse|unique|numeric-sort|human-numeric-sort|version-sort)")
SED_PRINT = re.compile(r"(?:\d+(?:,(?:\d+|\$))?p)(?:;\d+(?:,(?:\d+|\$))?p)*")

# Redirections that only drop output or join the two streams.
SILENCED = re.compile(r"(?:(?<=\s)|^)(?:2>&1|(?:[12]|&)?>\s?(?:/dev/null|\$null))(?=[\s;|)]|$)")
# PowerShell reads typographic quotes as quotes; a POSIX shell does not.
ODD_QUOTES = re.compile("[\u2018-\u201f]")
# Read-only git subcommands that can also be told to run a program, or to write.
GIT_NOT_PLAIN = {"ls-remote", "help", "hash-object", "fetch"}
GIT_RUNS_OR_WRITES = re.compile(r"^(?:-O|--(?:out|op|ext|textconv|up|exec))")


def _outside_quotes(line):
    """(text outside single quotes, text outside all quotes), or None when the quotes do not pair up."""
    quote, no_single, bare = None, [], []
    for ch in line:
        if quote:
            if ch == quote:
                quote = None
                ch = " " if ch == "'" else ch
            elif quote == '"':
                no_single.append(ch)
                continue
            else:
                continue
        elif ch in "'\"":
            quote = ch
        no_single.append(ch if ch != "'" else " ")
        bare.append(ch if ch not in "'\"" else "_")
    return None if quote else ("".join(no_single), "".join(bare))


def _is_plain_text(line):
    """True when no shell can expand, redirect or split the line in a way its text does not show."""
    if ODD_QUOTES.search(line) or "\r" in line:
        return False
    parts = _outside_quotes(line)
    if parts is None:
        return False
    no_single, bare = parts
    # A backslash before a quote is an escape to one shell and a plain character to the other.
    if re.search(r"\\[\"']", line) or re.search(r"[$`]", no_single):
        return False
    return not re.search(r"[<>{}#]|\\(?!\w)", bare)


def _words(segment):
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        return []


def _kind(segment, cfg):
    """(kind, command word) of one command, or None when it is not known to only read."""
    segment = gitallow.unwrapped(segment)
    words = _words(segment)
    if len(words) > 1 and words[0] in ("rtk", "time"):
        words = words[1:]
    if not words:
        return None
    # Bare names only: `./ls` is whatever file lies there.
    word, args = words[0].lower(), words[1:]
    if word in PLAIN:
        return PLAIN[word], word
    if word == "git":
        name, rest = gitallow.subcommand(args)
        if (gitallow.violation(segment, cfg) is None and gitallow.reads_only(name, rest)
                and name not in GIT_NOT_PLAIN and not any(GIT_RUNS_OR_WRITES.match(arg) for arg in rest)):
            return CONTENT, word
    if word in ("agentsitter", "agentsitter.exe") and args[:1] in (["classify"], ["check"]):
        return QUERY, word  # it prints the lane of its words and runs none of them
    if word == "date" and all(arg.startswith("+") for arg in args):
        return NEUTRAL, word
    options = [arg for arg in args if arg.startswith("-")]
    if gitallow._option_globs(segment):
        return None  # a file name could become an option of the commands below
    if word == "find" and all(arg in FIND_WORDS or not arg.startswith("-") for arg in args):
        return NAMES, word
    if word == "sort" and all(SORT_OPTION.fullmatch(option) for option in options):
        return CONTENT, word
    if word == "sed" and len(args) > 1 and options == ["-n"] == args[:1] and SED_PRINT.fullmatch(args[1]):
        return CONTENT, word
    if word == "rg" and not any(option.startswith(("--pre", "--hostname")) for option in options):
        return CONTENT, word
    return None


def readers(command, split, cfg):
    """{segment: (kind, command word)} when the whole command line can only read, else {}."""
    line = SILENCED.sub(" ", command)
    if not _is_plain_text(line):
        return {}
    found = {}
    for segment in split(command):
        kind = _kind(SILENCED.sub(" ", segment), cfg)
        if kind is None:
            return {}
        found[segment] = kind
    return found
