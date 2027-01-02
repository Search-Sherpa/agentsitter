"""Checks on the commits a push would publish. Standard library only.

The git hooks run this under `python -I -S`, so nothing here may import a
third-party module. The scan reads the pushed commits themselves, not the work
tree and not only the tip: a secret added in an early commit and removed in a
later one is still published, and is still found.

Every failure is an exception (`ScanError`). Callers treat it as "not safe":
a git command that errors or times out never counts as a clean scan. Findings
name a label, a path and a short commit id, and never repeat the matched text.
"""

import math
import os
import re
import subprocess
import time
from collections import Counter

GIT_TIMEOUT = 60        # seconds for any one git command
SCAN_SECONDS = 240      # seconds for everything one hook run does
BATCH_BYTES = 32 * 1024 * 1024  # blob bytes read in one `git cat-file --batch`
ENV_TEMPLATES = {"example", "sample", "template", "dist"}
SENSITIVE_NAMES = {"id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "allowed_signers", "master_token.json"}
HEX_ID = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
# What git sends is the real history and the real objects. `git replace` and an
# info/grafts file change what the repository shows its own commands, not what a push
# transfers, so every check reads the repository with both switched off.
GIT_ENV = {"GIT_NO_REPLACE_OBJECTS": "1", "GIT_GRAFT_FILE": os.devnull,
           # `ls-remote` must never wait on a password prompt; a credential helper still works.
           "GIT_TERMINAL_PROMPT": "0"}


class ScanError(Exception):
    """A git step or the scan itself failed. The push is not known to be safe."""


def is_zero(sha):
    return bool(sha) and set(sha) == {"0"}


class Git:
    """Plain git under one overall deadline: by default in the current directory and with the
    hook's inherited environment, or in `cwd` and with `env`."""

    def __init__(self, seconds=None, cwd=None, env=None):
        self.deadline = time.monotonic() + (SCAN_SECONDS if seconds is None else seconds)
        self.cwd = None if cwd is None else str(cwd)
        self.env = env

    def check_time(self):
        if self.deadline - time.monotonic() <= 0:
            raise ScanError("the checks ran out of time")

    def run(self, args, stdin=b"", ok=(0,)):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise ScanError("the checks ran out of time")
        try:
            done = subprocess.run(["git", "--no-optional-locks", *args], input=stdin,
                                  capture_output=True, timeout=min(GIT_TIMEOUT, remaining), cwd=self.cwd,
                                  env=dict(os.environ if self.env is None else self.env, **GIT_ENV))
        except subprocess.TimeoutExpired:
            raise ScanError(f"git {args[0]} timed out") from None
        except (OSError, subprocess.SubprocessError) as exc:
            raise ScanError(f"git {args[0]} could not run ({exc.__class__.__name__})") from None
        if done.returncode not in ok:
            raise ScanError(f"git {args[0]} failed (exit {done.returncode})")
        return done


# ---- what is being published ------------------------------------------------------

def destination_commits(git, url, known=()):
    """Commits the push destination holds now, as far as this repository has them.

    `known` are ids git itself read from the destination for this push.

    Asked of the destination itself (`git ls-remote` on the URL git is pushing to),
    because local remote-tracking refs can be stale, forged, or belong to another
    URL. A ref whose object is missing here cannot be used to exclude anything.
    """
    if not url:
        raise ScanError("git did not name the URL it is pushing to")
    out = git.run(["ls-remote", "--", url]).stdout.decode("ascii", "replace")
    held = set(known)
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 2 or not HEX_ID.match(parts[0]):
            raise ScanError("git ls-remote printed a line that cannot be read")
        held.add(parts[0])
    if not held:
        return []
    ordered = sorted(held)
    lines = git.run(["cat-file", "--batch-check"],
                    stdin=("\n".join(ordered) + "\n").encode("ascii")).stdout.decode("ascii", "replace").splitlines()
    if len(lines) != len(ordered):
        raise ScanError("git cat-file answered for a different set of objects")
    present = []
    for sha, line in zip(ordered, lines):
        parts = line.split()
        if parts == [sha, "missing"]:
            continue  # not here, so it cannot exclude anything
        if len(parts) != 3 or parts[0] != sha:
            raise ScanError(f"object {sha[:12]} could not be read")
        if parts[1] in ("commit", "tag"):
            present.append(sha)
    return present


def pushed_commits(git, local_sha, remote_sha, url):
    """Commits the push adds, oldest first.

    That is everything not reachable from a commit the destination already holds, on
    any of its refs. So a branch that has merged the default branch is not scanned
    again for what the default branch brought in.
    """
    # `rev-list` passes over a tree or a blob in silence, so what is not a commit is an error here.
    if git.run(["rev-parse", "-q", "--verify", local_sha + "^{commit}"], ok=(0, 1, 128)).returncode != 0:
        raise ScanError(f"object {local_sha[:12]} is not a commit that can be read")
    known = () if is_zero(remote_sha) else (remote_sha,)
    return _listed_commits(git, "\n".join([local_sha] + ["^" + sha for sha in destination_commits(git, url, known)]) + "\n")


def _listed_commits(git, stdin):
    """The commits `git rev-list` names for these revisions, oldest first."""
    listed = git.run(["rev-list", "--reverse", "--stdin"],
                     stdin=stdin.encode("ascii")).stdout.decode("ascii", "replace").split()
    for sha in listed:
        if not HEX_ID.match(sha):
            raise ScanError("git rev-list printed something that is not a commit id")
    return listed


def changed_files(git, commit, *, with_parent=False):
    """(path, blob id) for every file the commit adds or changes.

    A merge is judged by its combined diff: only what differs from every parent.
    The rest of a merge's content came from commits that are in the range
    themselves, or from commits the remote already has.
    """
    out = git.run(["diff-tree", "-r", "-z", "-c", "--root", "--no-commit-id", "--no-renames",
                   "--raw", commit]).stdout
    tokens = out.split(b"\0")
    found, i = [], 0
    while i < len(tokens):
        head = tokens[i]
        if not head:
            i += 1
            continue
        if not head.startswith(b":") or i + 1 >= len(tokens):
            raise ScanError("git diff-tree printed output that cannot be read")
        path = tokens[i + 1].decode("utf-8", "replace")
        if not path:
            raise ScanError("git diff-tree printed a record without a path")
        i += 2
        parents = len(head) - len(head.lstrip(b":"))
        fields = head.lstrip(b":").split(b" ")
        if len(fields) != 2 * (parents + 1) + 1:
            raise ScanError("git diff-tree printed a record that cannot be read")
        mode, blob = fields[parents], fields[2 * parents + 1].decode("ascii", "replace")
        if mode in (b"000000", b"160000") or is_zero(blob):
            continue  # a deletion, or a submodule pointer that names no blob here
        if not HEX_ID.match(blob):
            raise ScanError("git diff-tree printed an object id that cannot be read")
        # Only compare regular files at the same path with one known parent.
        previous = None
        if with_parent and parents == 1 and fields[0] == mode and mode in (b"100644", b"100755"):
            previous = fields[2].decode("ascii", "replace")
            if not HEX_ID.match(previous) or is_zero(previous):
                raise ScanError("git diff-tree printed an invalid parent blob id")
        found.append((path, blob, previous) if with_parent else (path, blob))
    return found


# ---- the checks ------------------------------------------------------------------

def sensitive_name(path):
    """A label when the file name alone marks the file as a secret, else None."""
    name = path.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if name == ".env" or (name.startswith(".env.") and name[5:] not in ENV_TEMPLATES):
        return "environment file"
    if name.endswith(".pem") or name.endswith(".key"):
        return "key or certificate file"
    if name in SENSITIVE_NAMES:
        return "credential file"
    return None


SECRET_PATTERNS = [
    ("private key block", re.compile(rb"-----BEGIN (?:[A-Z0-9]+ ){0,3}PRIVATE KEY(?: BLOCK)?-----")),
    ("GitHub token", re.compile(
        rb"(?<![A-Za-z0-9])(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{40,})")),
    ("AWS access key id", re.compile(
        rb"(?<![A-Za-z0-9])(?:AKIA|ASIA|AGPA|AIDA|AROA|ANPA|ANVA|AIPA)[A-Z0-9]{16}(?![A-Za-z0-9])")),
    ("Anthropic API key", re.compile(rb"(?<![A-Za-z0-9])sk-ant-[A-Za-z0-9_-]{20,}")),
    # A real key carries a digit; the digit is checked after the match, not with a
    # look-ahead that would be retried at every `sk-`.
    ("OpenAI API key", re.compile(rb"(?<![A-Za-z0-9])sk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{32,}"), re.compile(rb"[0-9]")),
    ("Google API key", re.compile(rb"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{35}(?![0-9A-Za-z_-])")),
    ("Google OAuth token or client secret", re.compile(
        rb"(?<![A-Za-z0-9])(?:ya29\.[0-9A-Za-z_-]{30,}|GOCSPX-[0-9A-Za-z_-]{20,})")),
    ("Stripe live key", re.compile(rb"(?<![A-Za-z0-9])[sr]k_live_[0-9A-Za-z]{16,}")),
    ("Slack token", re.compile(rb"(?<![A-Za-z0-9])xox[abeoprs]-[0-9A-Za-z-]{10,}")),
    ("Slack webhook URL", re.compile(
        rb"https://hooks\.slack\.com/services/T[A-Z0-9]+/B[A-Z0-9]+/[A-Za-z0-9]{16,}")),
    ("npm token", re.compile(rb"(?<![A-Za-z0-9])npm_[A-Za-z0-9]{36}(?![A-Za-z0-9])")),
]

# `name = value` where the name says it is a secret. Two steps keep it linear: find
# the keyword (a fixed word, cheap at every position), then match what follows it at
# that one place with bounded repeats. Scanning for the name's start first would
# retry up to 33 characters at every position of a hostile file.
KEYWORD = re.compile(
    rb"(?i)secret|token|passw(?:or)?d|passwd|pwd|api[_-]?key|apikey|access[_-]?key|private[_-]?key"
    rb"|credential|auth[_-]?key")
AFTER_KEYWORD = re.compile(
    rb"[A-Za-z0-9_.-]{0,16}[\"']?\s{0,4}(?::=|=>|[:=])\s{0,4}[\"']?([A-Za-z0-9+/=_~.-]{20,128})")
PLACEHOLDER_STARTS = ("your", "example", "changeme", "change_me", "change-me", "placeholder", "dummy",
                      "replace", "sample", "redacted", "insert", "todo", "fixme")
MIN_ENTROPY = 3.5
IDENTIFIER = re.compile(r"^[a-z]+(?:[_.-][a-z0-9]+){2,}$")
VARIABLE_NAME = re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+){2,}$")


def entropy(text):
    """Shannon entropy of a string, in bits per character."""
    counts = {}
    for char in text:
        counts[char] = counts.get(char, 0) + 1
    size = len(text)
    return -sum(n / size * math.log2(n / size) for n in counts.values())


def high_entropy_value(raw):
    """True for a value that looks like a generated secret rather than a word or a placeholder."""
    text = raw.decode("ascii", "replace")
    low = text.lower().lstrip("_.-~/+=")
    if low.startswith(PLACEHOLDER_STARTS) or "xxxx" in low:
        return False
    if not (any(c.isdigit() for c in text) and any(c.isalpha() for c in text)):
        return False
    if len(set(text)) < 8:
        return False
    if IDENTIFIER.match(text):
        return False  # snake_case or kebab-case words, not a generated token
    if VARIABLE_NAME.match(text):
        parts = text.split("_")
        if 2 * sum(any(c.isdigit() for c in part) for part in parts) < len(parts):
            return False  # words: the name of an environment variable that holds the secret
    return entropy(text) >= MIN_ENTROPY


SIZE_LABEL = "file over "
ENTROPY_LABEL = "high-entropy value assigned to a secret-like name"


def content_findings(data):
    """Labels of the secret patterns found in one blob's bytes."""
    labels = []
    for label, pattern, *check in SECRET_PATTERNS:
        if any(not check or check[0].search(found.group()) for found in pattern.finditer(data)):
            labels.append(label)
    if not labels:
        for word in KEYWORD.finditer(data):
            found = AFTER_KEYWORD.match(data, word.end())
            if found and high_entropy_value(found.group(1)):
                labels.append(ENTROPY_LABEL)
                break
    return labels


def blob_sizes(git, blobs):
    """{blob id: size}. Anything that is not a readable blob is an error, not a skip."""
    if not blobs:
        return {}
    out = git.run(["cat-file", "--batch-check"], stdin=("\n".join(blobs) + "\n").encode("ascii")).stdout
    lines = out.decode("ascii", "replace").splitlines()
    if len(lines) != len(blobs):
        raise ScanError("git cat-file answered for a different set of objects")
    sizes = {}
    for blob, line in zip(blobs, lines):
        parts = line.split()
        if len(parts) != 3 or parts[0] != blob or parts[1] != "blob" or not parts[2].isdigit():
            raise ScanError(f"object {blob[:12]} is not a readable blob")
        sizes[blob] = int(parts[2])
    return sizes


def read_blobs(git, blobs, sizes):
    """Yield (blob id, bytes), reading in bounded batches."""
    batch, total = [], 0
    for blob in blobs + [None]:
        if blob is not None:
            batch.append(blob)
            total += sizes[blob]
            if total < BATCH_BYTES:
                continue
        if batch:
            out = git.run(["cat-file", "--batch"], stdin=("\n".join(batch) + "\n").encode("ascii")).stdout
            at = 0
            for expected in batch:
                end = out.find(b"\n", at)
                header = out[at:end].split(b" ") if end >= 0 else []
                if len(header) != 3 or header[0].decode("ascii", "replace") != expected \
                        or header[1] != b"blob" or header[2] != str(sizes[expected]).encode("ascii"):
                    raise ScanError(f"git cat-file did not return blob {expected[:12]}")
                at, size = end + 1, sizes[expected]
                if at + size + 1 > len(out) or out[at + size:at + size + 1] != b"\n":
                    raise ScanError(f"git cat-file returned a truncated blob {expected[:12]}")
                yield expected, out[at:at + size]
                at += size + 1
            if at != len(out):
                raise ScanError("git cat-file returned more than was asked for")
        batch, total = [], 0


def _inherited_assignments(git, data, previous):
    """Only discount unchanged, single-line heuristic matches in the same file.

    A parent is either already held by the destination or scanned in this push.
    Count copies so adding another occurrence still counts as a new finding.
    """
    if not previous or b"\0" in data:
        return False
    sizes = blob_sizes(git, [previous])
    [(_, old)] = read_blobs(git, [previous], sizes)
    if b"\0" in old:
        return False
    # Keep ambiguous multi-line assignments under the full-blob rule.
    for word in KEYWORD.finditer(data):
        match = AFTER_KEYWORD.match(data, word.end())
        if match and b"\n" in match[0]:
            return False
    lines = Counter(line for line in data.split(b"\n") if KEYWORD.search(line))
    lines.subtract(line for line in old.split(b"\n") if line in lines)
    return not any(count > 0 and content_findings(line) for line, count in lines.items())


def scan_push(git, local_sha, remote_sha, max_file_bytes, url):
    """Findings for the commits one ref update would publish. Empty means clean.

    Raises ScanError when the range cannot be read completely.
    """
    return _scan_commits(git, pushed_commits(git, local_sha, remote_sha, url), max_file_bytes, push=True)


def scan_commit_range(git, base_sha, head_sha, max_file_bytes):
    """Findings for the commits after `base_sha` up to `head_sha`. Empty means clean.

    Every commit is read, not only the last tree. `base_sha` must be an ancestor: otherwise
    the range would leave out what the two do not share. No remote is asked. Raises ScanError
    when the range is empty or cannot be read completely.
    """
    for sha in (base_sha, head_sha):
        if not isinstance(sha, str) or not HEX_ID.match(sha) or is_zero(sha):
            raise ScanError("a commit range needs two full commit ids")
    if git.run(["merge-base", "--is-ancestor", base_sha, head_sha], ok=(0, 1)).returncode != 0:
        raise ScanError(f"{base_sha[:12]} is not an ancestor of {head_sha[:12]}")
    commits = _listed_commits(git, f"{head_sha}\n^{base_sha}\n")
    if not commits:
        raise ScanError("the commit range is empty")
    return _scan_commits(git, commits, max_file_bytes)


def _scan_commits(git, commits, max_file_bytes, *, push=False):
    findings, origins = [], {}
    for commit in commits:
        for path, blob, previous in changed_files(git, commit, with_parent=True):
            origins.setdefault(blob, []).append((path, commit, previous))
            label = sensitive_name(path)
            if label:
                findings.append(f"{label}: {path} (commit {commit[:12]})")
    blobs = sorted(origins)
    sizes = blob_sizes(git, blobs)
    read = []
    for blob in blobs:
        path, commit, _ = origins[blob][0]
        if sizes[blob] > max_file_bytes:
            findings.append(f"{SIZE_LABEL}{max_file_bytes} bytes ({sizes[blob]}): {path} (commit {commit[:12]})")
        # A push may go on with a file that is only too large, so its content is checked as well.
        if push or sizes[blob] <= max_file_bytes:
            read.append(blob)
    for blob, data in read_blobs(git, read, sizes):
        git.check_time()  # content scanning is not a git call, so it checks the clock itself
        path, commit, _ = origins[blob][0]
        for label in content_findings(data):
            if push and label == ENTROPY_LABEL:
                for path, commit, previous in origins[blob]:
                    if not _inherited_assignments(git, data, previous):
                        break
                else:
                    continue
            findings.append(f"{label}: {path} (commit {commit[:12]})")
    git.check_time()  # the last blob may have taken the scan past its deadline
    return findings


def scan_staged(git):
    """Scan staged blobs (ACMRT, NUL-delimited, reading by blob id) in `git`'s repository.

    Skips submodule gitlinks (mode 160000). Uses `git diff --cached --raw -z` and
    `read_blobs()` so crafted filenames such as `0:notes.txt` cannot be misparsed by
    `git show :<path>`. Returns (findings, scanned_count). Raises ScanError when git
    cannot list or read staged blobs.
    """
    raw = git.run(
        ["-c", "diff.relative=false", "diff", "--cached", "--raw", "--no-abbrev", "-z", "--no-renames", "--diff-filter=ACMRT"]
    ).stdout
    parts = raw.split(b"\0")
    entries = []
    idx = 0
    while idx < len(parts):
        meta = parts[idx]
        idx += 1
        if not meta:
            continue
        if idx >= len(parts):
            raise ScanError("git diff --raw -z returned an entry without a path")
        path = parts[idx].decode("utf-8", "surrogateescape")
        idx += 1
        # Format: ":<oldmode> <newmode> <oldsha> <newsha> <status>"
        fields = meta.decode("ascii", "replace").lstrip(":").split()
        if len(fields) < 5:
            raise ScanError("git diff --raw -z returned a malformed entry")
        new_mode, new_sha = fields[1], fields[3]
        if new_mode == "160000" or is_zero(new_sha):
            continue
        entries.append((path, new_sha))

    findings = []
    by_blob = {}
    for rel, blob in entries:
        git.check_time()
        safe_rel = rel.replace("\r", "\\r").replace("\n", "\\n")
        label = sensitive_name(rel)
        if label:
            findings.append(f"{label}: {safe_rel}")
        by_blob.setdefault(blob, []).append(safe_rel)

    blobs = sorted(by_blob)
    sizes = blob_sizes(git, blobs)
    for blob, data in read_blobs(git, blobs, sizes):
        git.check_time()
        hits = content_findings(data)
        for safe_rel in by_blob[blob]:
            for hit in hits:
                findings.append(f"{hit}: {safe_rel}")
    return findings, len(entries)


def scan_paths(paths):
    """Scan explicit filesystem paths as raw bytes.

    Returns (findings, scanned_count). Raises ScanError if any path cannot be read.
    """
    findings = []
    for path in paths:
        try:
            with open(path, "rb") as handle:
                data = handle.read()
        except OSError as exc:
            raise ScanError(f"cannot read {path}: {exc}") from None
        norm = str(path).replace("\\", "/")
        safe_norm = norm.replace("\r", "\\r").replace("\n", "\\n")
        label = sensitive_name(norm)
        if label:
            findings.append(f"{label}: {safe_norm}")
        for hit in content_findings(data):
            findings.append(f"{hit}: {safe_norm}")
    return findings, len(paths)
