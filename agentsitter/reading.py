"""Which command lines can only read. Standard library only.

The lane rules match text, so a search for the words "npm publish" or a look at a
protected settings file would be judged like the action itself. This module names the
lines for which that is plainly wrong. It works by allowlist, and on the whole line:
every command on it must have a form below, and nothing on it may write to a file, run
another program or be rewritten by the shell. One command that is not known here leaves
the whole line to the rules, because it could use what the others print.

A line means the same to a POSIX shell and to PowerShell only as long as it stays plain.
So what may stand outside quotes is an allowlist too (`BARE`), and so is the name of a
command: one plain word, without quotes, a path or an escape.
"""

import re
import shlex

from . import gitallow

# What a command does with the names it is given. NAMES never opens a file for its content.
NAMES, CONTENT, QUERY, NEUTRAL = "names", "content", "query", "neutral"

# Commands without any option that writes a file or runs a program.
PLAIN = {
    **dict.fromkeys(("ls", "dir", "stat", "basename", "dirname", "realpath", "readlink", "which",
                     "get-childitem", "gci", "get-item", "test-path", "resolve-path", "split-path", "get-command",
                     "get-process", "get-ciminstance",
                     # These only shape what the command before them prints.
                     "select-object", "sort-object", "measure-object", "format-table", "format-list", "out-string"),
                    NAMES),
    **dict.fromkeys(("cat", "head", "tail", "wc", "cut", "tr", "du", "grep", "egrep", "fgrep", "diff", "cmp",
                     "sha256sum", "md5sum", "type", "get-content", "gc", "select-string", "get-filehash"), CONTENT),
    # Their own words keep being judged as text: `echo` is how a line is handed to something else.
    **dict.fromkeys(("echo", "printf", "pwd", "true", "cd"), NEUTRAL),
}
# PowerShell hands these the files a listing names, not the text of the listing.
OPENS_WHAT_IT_IS_PIPED = {"cat", "type", "get-content", "gc", "select-string", "get-filehash", "diff"}
# `rtk` runs other programs too (`rtk test COMMAND`). These of its words only read.
RTK_WORDS = {"ls", "grep", "wc", "git"}

FIND_WORDS = {"-name", "-iname", "-path", "-ipath", "-type", "-maxdepth", "-mindepth", "-not", "-o", "-a", "-and",
              "-or", "-newer", "-size", "-mtime", "-mmin", "-empty", "-print", "-print0", "-H", "-L", "-P"}
SORT_OPTION = re.compile(r"-[bdfghinruVk0-9.,]+|--(?:reverse|unique|numeric-sort|human-numeric-sort|version-sort)")
SED_PRINT = re.compile(r"(?:\d+(?:,(?:\d+|\$))?p)(?:;\d+(?:,(?:\d+|\$))?p)*")

# Redirections that only drop output or join the two streams.
SILENCED = re.compile(r"(?:(?<=\s)|^)(?:2>&1|(?:[12]|&)?>\s?(?:/dev/null|(?P<null>\$null)))(?=[\s;|]|$)")
# PowerShell reads typographic quotes as quotes and stops reading quotes at all after `--%`.
SHELLS_DISAGREE = re.compile("[\u2018-\u201f]|--%|\\\\[\"']")
BARE = re.compile(r"(?:[A-Za-z0-9_./:=,*?%+~^ \t\n;|&-]|\\(?=[A-Za-z0-9_.]))*")
COMMAND_WORD = re.compile(r"[A-Za-z][A-Za-z0-9-]*(?:\.exe)?")
# Read-only git subcommands that ask another program or repository.
GIT_NOT_PLAIN = {"ls-remote", "help", "hash-object", "fetch"}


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
    parts = None if SHELLS_DISAGREE.search(line) else _outside_quotes(line)
    if parts is None:
        return False
    no_single, bare = parts
    return not re.search(r"[$`]", no_single) and bool(BARE.fullmatch(bare))


def _words(segment):
    """The words of a segment, or [] when the command is not named by one plain word."""
    try:
        words = shlex.split(segment, posix=True)
    except ValueError:
        return []
    raw = segment.split()
    if len(words) > 1 and raw[0] in ("rtk", "time"):
        if raw[0] == "rtk" and raw[1] not in RTK_WORDS:
            return []
        words, raw = words[1:], raw[1:]
    # As it is written, not as one shell reads it: `l\s` and `./ls` are whatever file lies there.
    return words if raw and COMMAND_WORD.fullmatch(raw[0]) and raw[0] == words[0] else []


def _kind(segment, cfg):
    """(kind, command word) of one command, or None when it is not known to only read."""
    segment = gitallow.unwrapped(segment)
    words = _words(segment)
    if not words:
        return None
    word, args = words[0].lower(), words[1:]
    if word in PLAIN:
        return PLAIN[word], word
    if word == "git":
        name, rest = gitallow.subcommand(args)
        if (gitallow.violation(segment, cfg) is None and gitallow.reads_only(name, rest)
                and name not in GIT_NOT_PLAIN):
            return CONTENT, word
    if word in ("agentsitter", "agentsitter.exe") and args[:1] in (["classify"], ["check"]):
        return QUERY, word  # it prints the lane of its words and runs none of them
    if word == "test" and len(args) == 2 and re.fullmatch("-[defhrswxL]", args[0]):
        return NAMES, word  # its other forms do arithmetic, in which a shell runs `$(...)` even from quotes
    if word == "date" and all(arg.startswith("+") for arg in args):
        return NEUTRAL, word
    options = [arg for arg in args if arg.startswith("-")]
    if gitallow._option_globs(segment):
        return None  # a file name could become an option of the commands below
    if word == "find" and all(arg in FIND_WORDS or not arg.startswith("-") for arg in args):
        return CONTENT, word  # in PowerShell on Windows it is find.exe, which prints matching lines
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
    if any(match.group("null") for match in SILENCED.finditer(command)) and not all(
            "-" in word for _, word in found.values()):
        return {}  # `$null` is nothing only to PowerShell; elsewhere it is a variable
    return found
