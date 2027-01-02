"""Parse environment variable key names from a dotenv file without exposing values.

Standard library only. Never prints or returns any value bytes. Handles single-quoted,
double-quoted, multiline quoted, and multiline unquoted JSON object/array values so
lines inside a value (such as PEM private keys or trailing base64 lines with `=` padding)
can never be mistaken for variable names.
"""

import re

KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _consume_quoted(text, index, quote):
    """Advance past a single- or double-quoted value starting at the opening quote."""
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
    """Advance past an unquoted JSON-like `{...}` or `[...]` value across newlines."""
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
    return size


def _consume_to_eol(text, index):
    nl = text.find("\n", index)
    return len(text) if nl < 0 else nl + 1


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
    if ch in ("'", '"'):
        index = _consume_quoted(text, index, ch)
        return _consume_to_eol(text, index)
    if ch == "{":
        index = _consume_structured(text, index, "{", "}")
        return _consume_to_eol(text, index)
    if ch == "[":
        index = _consume_structured(text, index, "[", "]")
        return _consume_to_eol(text, index)
    return _consume_to_eol(text, index)


def parse_env_keys(text):
    """Return sorted unique environment variable names declared in `text`."""
    if text.startswith("\ufeff"):
        text = text[1:]
    keys = set()
    size = len(text)
    index = 0
    while index < size:
        # Skip horizontal whitespace at start of line.
        while index < size and text[index] in " \t":
            index += 1
        if index >= size:
            break
        ch = text[index]
        if ch in ("\n", "\r"):
            index += 1
            continue
        if ch == "#":
            index = _consume_to_eol(text, index)
            continue

        line_end = text.find("\n", index)
        if line_end < 0:
            line_end = size
        eq = text.find("=", index, line_end)
        if eq < 0:
            index = _consume_to_eol(text, index)
            continue

        lhs = text[index:eq].strip()
        if lhs.startswith("export ") or lhs.startswith("export\t"):
            lhs = lhs[6:].strip()
        if KEY_RE.match(lhs):
            keys.add(lhs)
            index = _consume_value(text, eq + 1)
        else:
            index = _consume_to_eol(text, index)
    return sorted(keys)
