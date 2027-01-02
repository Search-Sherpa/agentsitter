"""Parse environment variable key names from a dotenv file without exposing values.

Standard library only. Never prints or returns any value bytes. Handles single-quoted,
double-quoted, backtick-quoted, unquoted PEM blocks, and balanced multiline unquoted
JSON object/array values; continuation lines from unquoted multiline pastes (including
short or single-case trailing base64 `=` / `==` padding) are skipped rather than
mistaken for variable names.
"""

import re

KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
PEM_BEGIN_RE = re.compile(r"-----BEGIN [A-Z0-9 ]+-----")
PEM_END_RE = re.compile(r"-----END [A-Z0-9 ]+-----")


def _consume_quoted(text, index, quote):
    """Advance past a single-, double-, or backtick-quoted value starting at the opener."""
    size = len(text)
    index += 1
    while index < size:
        ch = text[index]
        if quote == '"' and ch == "\\" and index + 1 < size:
            index += 2
            continue
        if ch == quote:
            return index + 1
        index += 1
    return size


def _consume_structured(text, index, opener, closer):
    """Advance past a balanced unquoted JSON-like `{...}` or `[...]` value across newlines.

    Returns the index right after the matching closer, or None if unbalanced so the caller
    falls back to single-line consumption without swallowing later keys.
    """
    size = len(text)
    depth = 0
    in_string = False
    while index < size:
        ch = text[index]
        if in_string:
            if ch == "\\" and index + 1 < size:
                index += 2
                continue
            if ch == '"':
                in_string = False
            index += 1
            continue
        if ch == '"':
            in_string = True
        elif ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth <= 0:
                return index + 1
        index += 1
    return None


def _consume_pem(text, index):
    """Advance past an unquoted PEM block ending at its matching END marker."""
    end = PEM_END_RE.search(text, index)
    if end is None:
        return len(text)
    return _consume_to_eol(text, end.end())


def _consume_to_eol(text, index):
    nl = text.find("\n", index)
    return len(text) if nl < 0 else nl + 1


def _looks_like_base64_pad_line(lhs, rhs):
    """True for a standalone trailing base64 line (`<mixed-alnum>=` or `<mixed-alnum>==`)."""
    if rhs not in ("", "="):
        return False
    if len(lhs) < 24 or "_" in lhs:
        return False
    return any(c.islower() for c in lhs) and any(c.isupper() for c in lhs)


def _consume_value(text, index):
    """Advance past the value following `=` and its terminating newline."""
    size = len(text)
    while index < size and text[index] in " \t":
        index += 1
    if index >= size:
        return size
    ch = text[index]
    if ch in ("\n", "\r"):
        return _consume_to_eol(text, index)
    if ch in ("'", '"', "`"):
        index = _consume_quoted(text, index, ch)
        return _consume_to_eol(text, index)
    if ch == "{":
        closed = _consume_structured(text, index, "{", "}")
        return _consume_to_eol(text, closed if closed is not None else index)
    if ch == "[":
        closed = _consume_structured(text, index, "[", "]")
        return _consume_to_eol(text, closed if closed is not None else index)
    line_end = text.find("\n", index)
    if line_end < 0:
        line_end = size
    if PEM_BEGIN_RE.search(text, index, line_end):
        return _consume_pem(text, index)
    return _consume_to_eol(text, index)


def parse_env_keys(text):
    """Return sorted unique environment variable names declared in `text`."""
    if text.startswith("\ufeff"):
        text = text[1:]
    keys = set()
    size = len(text)
    index = 0
    in_continuation = False
    while index < size:
        while index < size and text[index] in " \t":
            index += 1
        if index >= size:
            break
        ch = text[index]
        if ch in ("\n", "\r"):
            in_continuation = False
            index += 1
            continue
        if ch == "#":
            in_continuation = False
            index = _consume_to_eol(text, index)
            continue

        line_end = text.find("\n", index)
        if line_end < 0:
            line_end = size

        eq = text.find("=", index, line_end)
        if eq < 0:
            if PEM_BEGIN_RE.search(text, index, line_end):
                in_continuation = False
                index = _consume_pem(text, index)
            else:
                in_continuation = True
                index = _consume_to_eol(text, index)
            continue

        lhs = text[index:eq].strip()
        rhs = text[eq + 1:line_end].strip()
        if lhs.startswith("export ") or lhs.startswith("export\t"):
            lhs = lhs[6:].strip()
            in_continuation = False
        if not KEY_RE.match(lhs):
            in_continuation = True
            index = _consume_to_eol(text, index)
            continue
        # Right after a non-assignment continuation line (e.g. an unquoted multiline paste),
        # a line ending in `=` or `==` with no value after it is base64 padding, not a key.
        if (in_continuation and rhs in ("", "=")) or _looks_like_base64_pad_line(lhs, rhs):
            index = _consume_to_eol(text, index)
            continue

        in_continuation = False
        keys.add(lhs)
        index = _consume_value(text, eq + 1)
    return sorted(keys)
