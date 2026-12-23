"""Untrusted text made safe to show: terminal escapes, credentials and markdown.

Redaction is best effort. It is for display and error messages only and never
decides whether something may be committed or pushed; `gitscan` does that.
"""

import json
import re
import unicodedata
from bisect import bisect_left

from . import gitscan

# Longest input the display rules look at. Everything shown is shorter.
MAX_DISPLAY_INPUT = 4096
MAX_PATH_CHARS = 1024
MAX_NUMBER_BITS = 1024  # Python may refuse to write out an integer of thousands of digits

ANSI_RE = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"                             # colours, cursor movement
    r"|(?:\x1b\]|\x9d)[^\x07\x1b\x80-\x9f]*(?:\x07|\x1b\\|\x9c)"    # window titles, hyperlinks
    r"|(?:\x1b[PX^_]|[\x90\x98\x9e\x9f])[^\x1b\x80-\x9f]*(?:\x1b\\|\x9c)"  # device strings
    r"|\x1b(?![PX^_])[ -/]*[0-Z\\^-~]")                             # other escapes
# An escape that a cut left without its end.
_UNFINISHED = re.compile(r"[\x1b\x90\x98\x9b\x9d\x9e\x9f][^\x1b\x80-\x9f]*\x1b?$")
_SECRET_WORD = (r"(?:secret|token|passw(?:or)?d|passphrase|[_-]pass(?![a-z])|pwd|credential|jwt"
                r"|session[_-]?id|(?:api|access|private|auth|account|shared|signing|encryption)[_-]?key)")
# A quoted value may lack its closing quote (a cut-off log line): then all the rest is hidden.
_QUOTES = r"(?:\"(?:\\[\s\S]|[^\"\\])*(?:\"|\\?$)|'[^']*(?:'|$))"
# A logged command is often written into JSON, and that again into JSON.
MAX_JSON_LEVELS = 3
MAX_READINGS = 16  # ordinary text has one or two; with more than this, all of it is hidden
# Values may overlap, and each is read to its end. Past this many characters all the rest is hidden.
MAX_VALUE_WORK = 8 * MAX_DISPLAY_INPUT
_JSON_ESCAPE = re.compile(
    r"\\(?:u([dD][89abAB][0-9a-fA-F]{2})\\u([dD][c-fC-F][0-9a-fA-F]{2})"  # one character in two halves
    r"|u([0-9a-fA-F]{4})|([\"'\\/bfnrt]))")  # JSON has no \', but Python writes it
_JSON_CHARS = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
_QUOTED = r"\\{0,3}" + _QUOTES


def _value_rule(name, plain=r"[^\s\"'\\]", flags=re.IGNORECASE):
    """The rule for a value that follows `name`: quoted pieces and `plain` characters in any mix,
    as a shell reads them. The value is always last, so nothing after it can fail and send it
    back over the same text."""
    return re.compile(name + r"(?:\\[\s\S]?|" + _QUOTES + "|" + plain + ")+", flags)


_KEY_BLOCK = r"[A-Z0-9 ]{0,60}PRIVATE KEY(?: BLOCK)?-----"
# The commit scanner's own findings say where a secret is, which a person needs to see. Only the
# label (group 1) is exempt from the rules: the file name after it can hold a credential itself.
SCANNER_FINDING = re.compile(
    r"\b((?:" + "|".join(re.escape(label) for label, *_ in gitscan.SECRET_PATTERNS)
    + r"): )[\w ./-]{1,255}? \(commit [0-9a-f]{12}\)")
# Broader than the commit scanner on purpose: hiding too much here costs a word in a
# report, while the scanner must not stop ordinary code. What a rule hides is everything
# after its first group, or the whole match when it has none.
_ANYWHERE = [re.compile(pattern.pattern.decode("ascii")) for _, pattern, *_ in gitscan.SECRET_PATTERNS] + [
    re.compile(r"-----BEGIN " + _KEY_BLOCK + r".*?(?:-----END " + _KEY_BLOCK + r"|$)", re.DOTALL),
    re.compile(r"\beyJ[\w-]{8,}\.[\w-]+(?:\.[\w-]*)?"),
]
_AFTER_A_NAME = [
    re.compile(r"(\b[a-z][a-z0-9+.-]{0,31}://)[^\s/?#\"]*(?=@)", re.IGNORECASE),
    # Some of these headers hold a list of values, so all that follows one is hidden.
    re.compile(r"(\b(?:authorization|cookie)\\{0,3}[\"']?\s{0,4}[:=]\s{0,4}).+", re.IGNORECASE | re.DOTALL),
    re.compile(r"(\bbearer\s{1,4})(?:" + _QUOTED + r"|[\w+/=.~-]{8,})", re.IGNORECASE),
    _value_rule(r"(" + _SECRET_WORD + r"(?!-scan\b)[\w.-]{0,16}\\{0,3}[\"']?\s{0,4}(?::=|=>|[:=])\s{0,4})"),
    _value_rule(r"(--?[\w-]{0,32}" + _SECRET_WORD + r"[\w-]{0,16}\s{1,4})"),  # it may start with a dash
    _value_rule(r"([?&][\w.-]{0,40}(?:key|sig|signature|code|auth|session|sid)=)", r"[^&\s\"'#\\]"),
    _value_rule(r"((?<![\w.-])(?:-[a-zA-Z0-9#]{0,8}?[uU]\s{0,4}|--(?:proxy-)?user[\s=]))"
                  r"(?=\\{0,3}[\"']|[^\s:]{0,128}[:\"'\\])", flags=0),
]


def _spans_as_written(text):
    for pattern in _ANYWHERE:
        for found in pattern.finditer(text):
            yield found.span()
    findings = [found.span(1) for found in SCANNER_FINDING.finditer(text)]
    for pattern in _AFTER_A_NAME:
        found, work = pattern.search(text), 0
        while found:
            if not any(start <= found.start() < end for start, end in findings):
                yield found.end(1), found.end()
            work += found.end() - found.end(1)
            if work > MAX_VALUE_WORK:
                yield found.end(1), len(text)
                break
            # On from the name, not from the value: a quote misread as an opening one can
            # make a value reach over the next name, whose own value must be hidden as well.
            found = pattern.search(text, found.end(1))


def _unescaped(text):
    """(decoded, places): `text` with its JSON string escapes undone, and where in `text` each
    decoded character starts."""
    out, places, at = [], [], 0
    for found in _JSON_ESCAPE.finditer(text):
        out += text[at:found.start()]
        places += range(at, found.start() + 1)
        high, low, code, char = found.groups()
        if high:
            out.append(chr(0x10000 + ((int(high, 16) - 0xD800) << 10) + int(low, 16) - 0xDC00))
        else:
            out.append(chr(int(code, 16)) if code else _JSON_CHARS.get(char, char))
        at = found.end()
    return "".join(out) + text[at:], places + list(range(at, len(text) + 1))


def _cleaned(raw, drop_escapes=True):
    """(readings, places): `raw` as one clean line, read in up to four ways of the same length,
    and where in `raw` each of their characters is.

    The first is the line as it is shown. In the second only a space, tab or newline is a
    blank, as in a shell; other blanks belong to the word. In the last two, which are the same
    again, a backslash before something that is left out escaped that, and not what comes next.
    """
    kept, at = [], 0  # [shown character, the shell's character, index in raw, spent backslash]
    escapes = [found.span() for found in ANSI_RE.finditer(raw)] if drop_escapes else []
    for escape in escapes + [(len(raw), len(raw))]:
        for index in range(at, escape[0]):
            char = raw[index]
            kind = unicodedata.category(char)
            if char in "\t\n\r\v\f\x85" or kind in ("Zs", "Zl", "Zp"):
                blank = " " if char in " \t\n" else "\ue000"  # a private character no rule takes for a blank
                if kept and kept[-1][0] == " ":  # a run of blanks is shown as one
                    if blank == " ":
                        kept[-1][1] = " "
                else:
                    kept.append([" ", blank, index, False])
            elif kind not in ("Cc", "Cf", "Cs"):  # Cf: zero-width and text-direction characters
                kept.append([char, char, index, False])
            elif kept:
                kept[-1][3] = kept[-1][0] == "\\"
        if kept and escape[0] < escape[1]:
            kept[-1][3] = kept[-1][0] == "\\"
        at = escape[1]
    while kept and kept[-1][0] == " ":
        kept.pop()
    if kept and kept[0][0] == " ":
        del kept[0]
    readings = ["".join(item[column] for item in kept) for column in (0, 1)]
    if any(item[3] for item in kept):
        readings += ["".join("\ue000" if item[3] else item[column] for item in kept) for column in (0, 1)]
    return readings, [item[2] for item in kept]


def _credential_spans(raw):
    """Where `raw` holds a credential.

    The rules read it as it is, and as JSON written into JSON: with its escapes undone, up to
    MAX_JSON_LEVELS times. Each time they read the text and its clean line in each way that
    `_cleaned` gives, because each can show a credential the others miss. A decoded terminal escape is still shown as it
    was written, so there the line is read with the inside of such escapes as well.
    """
    texts, seen = [(raw, range(len(raw) + 1))], {raw}
    for level in range(MAX_JSON_LEVELS + 1):
        decodable = []
        for text, origin in texts:
            readings = {text: origin}
            for drop_escapes in (True, False) if level else (True,):
                lines, places = _cleaned(text, drop_escapes)
                # One more entry than there are characters: the end of the last one.
                places = [origin[place] for place in places] + [origin[places[-1] + 1] if places else origin[0]]
                for line in lines:
                    readings.setdefault(line, places)
            for reading, places in readings.items():
                for start, end in _spans_as_written(reading):
                    if start < end:
                        yield places[start], places[end]
            decodable += readings.items()
        texts = []
        for text, origin in decodable:  # each reading: what was removed may have split an escape
            decoded, inner = _unescaped(text)
            if decoded not in seen:
                seen.add(decoded)
                texts.append((decoded, [origin[index] for index in inner]))
        if len(seen) > MAX_READINGS:
            yield 0, len(raw)
            return


def _safe_end(raw):
    """Where to end `raw`, which was cut short, so that it holds no terminal escape without its
    end, at any JSON level: all of such an escape goes, as it would have uncut."""
    text, origin, end = raw, range(len(raw) + 1), len(raw)
    for _ in range(MAX_JSON_LEVELS + 1):
        whole = max([found.end() for found in ANSI_RE.finditer(text)], default=0)
        unfinished = _UNFINISHED.search(text, whole)
        if unfinished:
            end = min(end, origin[unfinished.start()])
        text, inner = _unescaped(text)
        origin = [origin[index] for index in inner]
    return end


def _hide(text, spans):
    """`text` with each of `spans` replaced by `***`; spans that touch or overlap become one."""
    out, at = [], 0
    for start, end in sorted(spans):
        if end <= at:
            continue
        if start > at or not out:
            out += [text[at:start], "***"]
        at = end
    return "".join(out) + text[at:]


def redact(text):
    """`text` with anything that looks like a credential replaced by `***`.

    Every rule reads the original text and all they find is hidden together, so no rule
    can remove what another needs to see. Callers bound the length of the text.
    """
    return _hide(text, _credential_spans(text))


def _read(raw):
    """(line, spans, shell): `raw` as one clean line, where that line holds credentials, and
    the line as a shell splits it, which has the same length."""
    (line, shell, *_), places = _cleaned(raw)
    spans = [(bisect_left(places, start), bisect_left(places, end)) for start, end in _credential_spans(raw)]
    return line, [(start, end) for start, end in spans if start < end], shell


def has_credential(text):
    """True when any reading of `text` holds something that looks like a credential."""
    return bool(_read(text)[1])


def quote_value(text):
    """`text` as one ASCII line for an error message: exact, unless it holds a credential
    or a terminal escape. What is inside an escape is never shown, as no rule reads it cleaned."""
    if ANSI_RE.search(text):
        return json.dumps(_hide(*_read(text)[:2])) + " (terminal escapes left out)"
    return json.dumps(redact(text))


def as_text(value):
    """`value` as text. A list or an object is only named: written out, its strings would be
    escaped, and an escape can hide a credential from the rules."""
    if isinstance(value, int) and value.bit_length() > MAX_NUMBER_BITS:
        return "(a very large number)"
    if value is None or isinstance(value, (str, int, float)):
        return "" if value is None else str(value)
    return {list: "(a list)", dict: "(an object)"}.get(type(value), "(not text)")


def _plain(value):
    """One clean line: no terminal escapes, control or invisible characters, or credentials."""
    raw = as_text(value)
    if len(raw) <= MAX_DISPLAY_INPUT:
        return _hide(*_read(raw)[:2])
    raw = raw[:MAX_DISPLAY_INPUT]
    line, spans, shell = _read(raw[:_safe_end(raw)])
    end = max(shell.rfind(" "), 0)  # the last word may be half a credential
    return _hide(line[:end], [(start, min(stop, end)) for start, stop in spans if start < end]) + "..."


def _cap(units, max_len):
    if sum(map(len, units)) <= max_len:
        return "".join(units)
    out, size, tail = [], 0, "..."[:max(0, max_len)]
    for unit in units:
        if size + len(unit) > max_len - len(tail):
            break
        out.append(unit)
        size += len(unit)
    return "".join(out) + tail


def clean_text(value, max_len=160):
    """Untrusted text for the JSON report: cleaned and capped, with no markdown escapes."""
    return _cap(list(_plain(value)), max_len)


def describe_error(exc):
    """What went wrong, cleaned. An OSError's own text repeats the path, so only its cause is given."""
    return clean_text((exc.strerror or type(exc).__name__) if isinstance(exc, OSError) else str(exc))


def sanitize_display(text, max_len=160):
    """Untrusted text for markdown: cleaned, escaped for a table cell, and capped.

    The escapes also keep the text from opening a code span, a link, an image, an HTML
    tag or emphasis. The cap counts them and never cuts one in half.
    """
    plain = _plain(text)
    units = []
    for index, char in enumerate(plain):
        # An underscore between letters or digits is never emphasis, so names stay readable.
        special = char in "\\|`[]<>*~" or (char == "_" and not (
            plain[index - 1:index].isalnum() and plain[index + 1:index + 2].isalnum()))
        units.append("\\" + char if special else char)
    return _cap(units, max_len)
