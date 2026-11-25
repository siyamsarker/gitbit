"""
Process-wide secret registry and redaction helpers for gitbit.

Tokens are kept out of command lines and URLs (see auth.py), but git, git-lfs
and HTTP libraries can still echo credentials back in error output. This
module is the backstop: every secret gitbit reads is registered here, and
every message that may reach a log, an exception, the state file or a report
is passed through clean() first.

  register_secret(value)  — remember a secret value (tokens read from env vars).
  redact(text)            — replace every registered secret, and the
                            credentials (userinfo) of any scheme:// URL,
                            with '***'.
  sanitize(text)          — remove terminal control sequences (CSI, OSC, ...),
                            control characters except '\\n' and '\\t', and
                            invisible Unicode format characters.
  clean(text)             — what every sink uses (console, log, exceptions,
                            state file, reports): masks secrets before and
                            after sanitize(), also a secret interleaved with
                            control sequences, and any long piece of one
                            (see clean() for the guarantee). If no '***' is
                            left to show that a secret was there,
                            ' [secret redacted]' is appended.
  truncate(text)          — keep only the head and tail of untrusted text
                            longer than MAX_UNTRUSTED_TEXT (64 KiB), where
                            git or server output enters a message.
  RedactingFilter         — logging.Filter that applies clean() to every
                            record a handler emits, including its arguments
                            and traceback.

The CLI also installs sys.excepthook / threading.excepthook handlers that pass
an uncaught exception's traceback through clean() (cli.main).
"""

from __future__ import annotations

import functools
import logging
import re
import sys
import threading
import unicodedata
from dataclasses import dataclass

# Matches the userinfo of scheme://userinfo@host URLs: everything between
# '://' and the LAST '@' before the first '/' or whitespace. git prints
# configured URLs raw, so a password may contain any character ('?', '#',
# '"', '\\', even '@'); stopping only at '/' or whitespace masks all of it.
# Covers 'user:password@' and a bare token as user name ('glpat-x@').
# ssh://git@host becomes ssh://***@host (user names are masked too). A query
# or fragment after a '/' is never touched; plain-text e-mail addresses have
# no '://' and are never touched either.
#
# The scheme is the whole run of scheme characters before '://' and must
# contain a letter (what precedes the letter is kept as it is, as before).
# The lookbehind starts a match only where such a run begins, so every run
# is scanned once: a bare '[a-zA-Z][a-zA-Z0-9+.-]*' restarted at each letter
# of a long run and took quadratic time ('a' * 40000 took over a second).
_URL_CREDENTIALS_RE = re.compile(
    r"(?<![a-zA-Z0-9+.-])(?P<scheme>[0-9+.-]*[a-zA-Z][a-zA-Z0-9+.-]*)://(?P<userinfo>[^/\s]*)@"
)

# Introducers of string sequences (OSC, DCS, SOS, PM, APC) as 8-bit C1 controls.
_C1_STRING_INTRODUCERS = "\x90\x98\x9d\x9e\x9f"

# Terminal control in text from servers or git (see sanitize()). Alternatives
# are tried in order at each position, so a whole sequence is matched before
# its lone introducer would be:
#   CSI    ESC [ (or 8-bit 0x9B) params intermediates final   colours, cursor, erase
#   OSC, DCS, SOS, PM, APC  ESC ] P X ^ _ (or 0x9D 0x90 0x98 0x9E 0x9F) ... up to
#          BEL or ST (ESC \ or 0x9C) on the same line (window title, OSC 8
#          hyperlinks, clipboard writes, ...). The terminator is required:
#          without one only the introducer is removed (by the next two
#          alternatives) and the text after it is kept, so a server cannot
#          hide the rest of an error message behind an unterminated sequence.
#          ESC or another string introducer ends the string too (and then
#          it is unterminated): the body never runs over the start of
#          another sequence, so each character is scanned by at most one
#          body and the expression stays linear ('\x9d' * 40000 took 6 s
#          when every introducer rescanned the rest of the line).
#   other  ESC intermediates final                          ESC c (reset), ESC ( B
#   single any other C0 control except \t and \n, DEL, any other C1 control
# The final byte of a CSI or other ESC sequence is optional: a sequence cut
# short (by a control character, a non-ASCII character or the end) is removed
# with the parameter and intermediate bytes it has, so no part of it is shown.
_CONTROL_RE = re.compile(
    r"(?:\x1b\[|\x9b)[\x30-\x3f]*[\x20-\x2f]*[\x40-\x7e]?"
    rf"|(?:\x1b[\]PX^_]|[{_C1_STRING_INTRODUCERS}])"
    rf"[^\x07\x1b\x9c\n{_C1_STRING_INTRODUCERS}]*(?:\x07|\x1b\\|\x9c)"
    r"|\x1b[\x20-\x2f]*[\x30-\x7e]?"
    r"|[\x00-\x08\x0b-\x1f\x7f-\x9f]"
)

# Secrets shorter than this are not registered: replacing very short strings
# would mangle unrelated text, and no real access token is this short.
_MIN_SECRET_LEN = 4

# clean() masks every piece of a registered secret that is at least
# max(_MIN_FRAGMENT_LEN, len(secret) // 2) characters long (see clean()).
_MIN_FRAGMENT_LEN = 8

_MASK = "***"

# Longest untrusted text (git stderr, GitLab import errors) kept for a message:
# truncate() keeps the first and last half of it. GitLab error bodies are cut
# to 500 characters where they are read (gitlab_api).
MAX_UNTRUSTED_TEXT = 64 * 1024

# Appended by clean() when it masked something but no '***' is left in the
# result (see clean()), so the output still shows that a secret was there.
# A fixed suffix: its position never depends on where the secret was.
_REDACTED_MARKER = " [secret redacted]"


@dataclass(frozen=True)
class _Secret:
    """A registered secret and what clean() needs to find it."""

    value: str
    # Matches (from the start) any text that contains value's characters in
    # order: no fuzzy match is possible without that. Atomic groups make it
    # one linear scan.
    subsequence: re.Pattern[str]
    # Every substring of max(_MIN_FRAGMENT_LEN, len(value) // 2) characters
    # (none for a secret shorter than _MIN_FRAGMENT_LEN).
    fragments: frozenset[str]
    # Last character -> lengths of value's proper prefixes ending with it.
    prefix_ends: dict[str, tuple[int, ...]]

    @classmethod
    def of(cls, value: str) -> _Secret:
        """Precompute the matching data for a secret value."""
        subsequence = "".join(f"(?>[^{re.escape(c)}]*){re.escape(c)}" for c in value)
        size = max(_MIN_FRAGMENT_LEN, len(value) // 2)
        ends: dict[str, list[int]] = {}
        for count in range(1, len(value)):
            ends.setdefault(value[count - 1], []).append(count)
        return cls(
            value=value,
            subsequence=re.compile(subsequence),
            fragments=frozenset(value[i : i + size] for i in range(len(value) - size + 1)),
            prefix_ends={c: tuple(counts) for c, counts in ends.items()},
        )


_lock = threading.Lock()
_secrets: dict[str, _Secret] = {}


def register_secret(value: str | None) -> None:
    """Remember a secret value so redact() masks it everywhere.

    Args:
        value: The secret. None, empty, and very short values are ignored.
    """
    if value and len(value) >= _MIN_SECRET_LEN:
        with _lock:
            if value not in _secrets:
                _secrets[value] = _Secret.of(value)


def _registered() -> list[_Secret]:
    """The registered secrets, longest first (a longer secret may contain a shorter one)."""
    with _lock:
        return sorted(_secrets.values(), key=lambda s: len(s.value), reverse=True)


def redact(text: str) -> str:
    """Return text with every registered secret and URL credential masked.

    Args:
        text: Any string that may contain credentials.

    Returns:
        The string with each registered secret replaced by '***' and the
        userinfo of every 'scheme://userinfo@host' URL replaced by '***'.
    """
    return _redact_counting(text, _registered())[0]


def _redact_counting(text: str, secrets: list[_Secret]) -> tuple[str, int]:
    """redact(), also returning how many secrets and URL credentials it masked."""
    masked = 0
    for secret in secrets:
        masked += text.count(secret.value)
        text = text.replace(secret.value, _MASK)
    text, urls = _URL_CREDENTIALS_RE.subn(rf"\g<scheme>://{_MASK}@", text)
    return text, masked + urls


@functools.cache
def _invisible_table() -> dict[int, None]:
    """str.translate() table deleting Unicode format characters (category Cf)
    and U+2028 / U+2029. Built once, on first use (~0.1 s)."""
    return {
        code: None
        for code in range(0x80, sys.maxunicode + 1)
        if code in (0x2028, 0x2029) or unicodedata.category(chr(code)) == "Cf"
    }


def _strip_invisible(text: str) -> str:
    """text without the invisible characters sanitize() removes."""
    return text if text.isascii() else text.translate(_invisible_table())


def sanitize(text: str) -> str:
    """Return text without terminal control sequences or control characters.

    Text from a server (GitLab error bodies, import errors) or relayed by git
    ('remote: ...' lines, URLs, paths) could otherwise rewrite the user's
    terminal: change the window title, plant OSC 8 hyperlinks, clear or
    overwrite lines ('\\r'), write the clipboard. Removed: every C0 control
    except '\\n' and '\\t' (including '\\r'), DEL, every C1 control, and the
    whole ESC/C1-introduced sequence (CSI, OSC, DCS, SOS, PM, APC and other
    escape sequences), not just its introducer. Unicode format characters
    (category Cf: bidi overrides and isolates as in "Trojan Source",
    zero-width characters, BOM, soft hyphen) and the line/paragraph
    separators U+2028 / U+2029 are removed too, first, so text cannot be
    reordered or hidden on screen and they cannot break up a sequence. Other
    printable non-ASCII text is kept.

    Args:
        text: Any string that may contain terminal control sequences.

    Returns:
        The string with them removed.
    """
    return _CONTROL_RE.sub("", _strip_invisible(text))


def _tokens(text: str) -> list[tuple[int, int, bool]]:
    """Split text the way sanitize() parses it: (start, end, removed) for each
    sequence or control character it removes and each run of text it keeps."""
    tokens: list[tuple[int, int, bool]] = []
    pos = 0
    for match in _CONTROL_RE.finditer(text):
        if match.start() > pos:
            tokens.append((pos, match.start(), False))
        tokens.append((match.start(), match.end(), True))
        pos = match.end()
    if pos < len(text):
        tokens.append((pos, len(text), False))
    return tokens


def _keep_earliest(states: dict[int, int], count: int, origin: int) -> None:
    if states.get(count, origin) >= origin:
        states[count] = origin


def _interleaved_spans(
    text: str, tokens: list[tuple[int, int, bool]], secret: _Secret
) -> list[tuple[int, int]]:
    """Spans of text that are the secret interleaved with what sanitize() removes.

    A span matches when its characters are the secret's, in order, plus any
    number of characters that sanitize() removes from text (tokens marked
    removed). A removed character may itself be one of the secret's: an
    introducer right before a secret character makes sanitize() remove that
    character as the sequence's final byte ('\\x1b[' + 'g' + 'lpat-...'), and
    an OSC body can hold some of them. Kept characters must all be the
    secret's. A match that begins with whole kept or removed tokens also
    takes the removed tokens right before it, so no introducer is left to
    take the mask that replaces it.

    This is a non-deterministic automaton run over the tokens: the states are
    how many of the secret's characters are matched, each with the earliest
    start. Linear in len(text) times len(secret); no backtracking, so a server
    cannot make it slow with ambiguous input.
    """
    value = secret.value
    size = len(value)
    states: dict[int, int] = {}  # characters of the secret matched -> earliest start
    spans: list[tuple[int, int]] = []
    noise_start = 0  # where the removed tokens right before the current token begin
    after_noise = False
    for start, end, removed in tokens:
        new: dict[int, int] = {}
        if removed:
            if not after_noise:
                noise_start, after_noise = start, True
            chunk = text[start:end]
            new.update(states)  # every character of the chunk skipped
            for done, origin in [*states.items(), (0, noise_start)]:
                matched, pos = done, 0
                while matched < size and (pos := chunk.find(value[matched], pos)) >= 0:
                    matched += 1
                    pos += 1
                for count in range(done + 1, matched + 1):
                    if count == size:
                        spans.append((origin, end))
                    else:
                        _keep_earliest(new, count, origin)
        else:
            run = text[start:end]
            for done, origin in states.items():
                rest = value[done:]
                if run.startswith(rest):
                    spans.append((origin, start + len(rest)))
                elif value.startswith(run, done):
                    _keep_earliest(new, done + len(run), origin)
            for count in secret.prefix_ends.get(run[-1], ()):
                if run.endswith(value[:count]):
                    whole = count == len(run) and after_noise
                    _keep_earliest(new, count, noise_start if whole else end - count)
            after_noise = False
        states = new
    return spans


def _mask_spans(text: str, spans: list[tuple[int, int]]) -> tuple[str, int]:
    """Replace each span (overlapping or touching spans merged) with one mask."""
    merged: list[list[int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    pieces: list[str] = []
    pos = 0
    for start, end in merged:
        pieces += [text[pos:start], _MASK]
        pos = end
    pieces.append(text[pos:])
    return "".join(pieces), len(merged)


def _mask_interleaved(text: str, secrets: list[_Secret]) -> tuple[str, int]:
    """Mask every secret interleaved with control sequences (_interleaved_spans())."""
    if _CONTROL_RE.search(text) is None:
        return text, 0  # nothing is removed: redact() already found every secret
    masked = 0
    tokens = None
    for secret in secrets:
        if secret.subsequence.match(text) is None:
            continue
        if tokens is None:
            tokens = _tokens(text)
        spans = _interleaved_spans(text, tokens, secret)
        if spans:
            text, count = _mask_spans(text, spans)
            masked += count
            tokens = None
    return text, masked


def _mask_fragments(text: str, secrets: list[_Secret]) -> tuple[str, int]:
    """Mask every piece of a secret that is at least its fragment length long."""
    masked = 0
    for secret in secrets:
        found = [fragment for fragment in secret.fragments if fragment in text]
        spans: list[tuple[int, int]] = []
        for fragment in found:
            pos = text.find(fragment)
            while pos >= 0:
                spans.append((pos, pos + len(fragment)))
                pos = text.find(fragment, pos + 1)
        if spans:
            text, count = _mask_spans(text, spans)
            masked += count
    return text, masked


def clean(text: str) -> str:
    """Make untrusted text safe to print or store. Use this at every sink
    (console, log, exceptions, state file, reports).

    Guarantee (tested with seeded random interleavings in test_redact.py):
    for every registered secret, no run of max(8, len(secret) // 2) or more
    consecutive characters of it appears in the result, whatever control,
    escape or format characters a server interleaved with it; and when
    anything was masked, the result shows '***' or ends with
    ' [secret redacted]'. Shorter pieces of a secret that is not there in
    full (for instance cut by truncate()) can remain.

    Steps, after removing invisible format characters:
      1. redact(): every intact secret and URL credential.
      2. A secret interleaved with what sanitize() removes, including
         characters an introducer makes sanitize() remove as part of a
         sequence: '<ESC>[' + 'glp' + '<ESC>[0m' + 'at-...' shows
         'lpat-...', which neither redact() before nor after sanitize()
         matches (_interleaved_spans(); linear time).
      3. sanitize(), then redact() again: a token split by whole sequences
         ('glp<ESC>[0mat-...') is joined by sanitize() and masked here; so
         is one whose halves surround another secret's mask ('A[:k] +
         <ESC>[*** m + A[k:]').
      4. Every remaining piece of a secret of the length above.

    The masks of steps 1 and 2 are ordinary text to sanitize(), and '*'
    (like ' ') is an intermediate byte of ESC and CSI sequences, so a mask
    right after an introducer can be consumed with it ('token=<ESC>[' +
    token + ' end' gives 'token=nd'); a mask inside an OSC/DCS string is
    removed with the string. No part of the secret is shown, but the
    evidence that one was there would be lost. So when anything was masked
    and no '***' is left, ' [secret redacted]' is appended.

    Rejected alternative: masking with a placeholder character that
    sanitize() keeps, turned into '***' afterwards. A placeholder left where
    a removed sequence was keeps the halves of a second secret split around
    that sequence (A[:k] + '<ESC>[' + B + 'm' + A[k:]) from re-joining, so
    the final redact() could not mask A and its halves would leak.
    """
    secrets = _registered()
    text = _strip_invisible(text)
    text, masked = _redact_counting(text, secrets)
    text, interleaved = _mask_interleaved(text, secrets)
    text, again = _redact_counting(_CONTROL_RE.sub("", text), secrets)
    text, pieces = _mask_fragments(text, secrets)
    if masked + interleaved + again + pieces and _MASK not in text:
        text += _REDACTED_MARKER
    return text


def truncate(text: str, limit: int = MAX_UNTRUSTED_TEXT) -> str:
    """Return text cut to its first and last limit // 2 characters if it is longer.

    Applied where server or git output enters a message (before clean()), so
    a server cannot make gitbit log, store or process megabytes of text. The
    removed middle is replaced by a line saying how many characters it had.

    Args:
        text:  Untrusted text of any length.
        limit: Longest text returned unchanged.

    Returns:
        text itself, or its head and tail around '[... N characters omitted ...]'.
    """
    if len(text) <= limit:
        return text
    half = limit // 2
    omitted = len(text) - 2 * half
    return f"{text[:half]}\n[... {omitted} characters omitted ...]\n{text[-half:]}"


class RedactingFilter(logging.Filter):
    """Logging filter that redacts secrets and strips terminal control from each record.

    Attach it to handlers (not loggers) so it also applies to records that
    propagate from child loggers and worker threads. Both the console and
    the log file get the cleaned text (clean(): sanitize(), then redact()).
    """

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = clean(record.getMessage())
        record.args = None
        # Pre-format the traceback so Formatter.format() uses the redacted copy
        # (it only calls formatException() when exc_text is not already set).
        if record.exc_info and not record.exc_text:
            record.exc_text = clean(logging.Formatter().formatException(record.exc_info))
        return True
