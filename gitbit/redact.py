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
  truncate(text)          — keep only the head and tail of cleaned text
                            longer than MAX_UNTRUSTED_TEXT (65,536 characters), where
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
# truncate() keeps the first and last half of it. GitLab error bodies are
# cleaned, then truncate()d to 500 characters where they are read (gitlab_api).
MAX_UNTRUSTED_TEXT = 64 * 1024

# Appended by clean() when it masked a secret but none of its '***' is left
# in the result (see clean()), so the output still shows that one was there.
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
    # Shift-and tables for _interleaved_spans(): character -> bit c + 1 for
    # each c where value[c] (forward) or value[-1 - c] (backward) is it.
    forward: dict[str, int]
    backward: dict[str, int]

    @classmethod
    def of(cls, value: str) -> _Secret:
        """Precompute the matching data for a secret value."""
        subsequence = "".join(f"(?>[^{re.escape(c)}]*){re.escape(c)}" for c in value)
        size = max(_MIN_FRAGMENT_LEN, len(value) // 2)
        ends: dict[str, list[int]] = {}
        forward: dict[str, int] = {}
        backward: dict[str, int] = {}
        for count, char in enumerate(value, start=1):
            if count < len(value):
                ends.setdefault(char, []).append(count)
            forward[char] = forward.get(char, 0) | 1 << count
            backward[value[-count]] = backward.get(value[-count], 0) | 1 << count
        return cls(
            value=value,
            subsequence=re.compile(subsequence),
            fragments=frozenset(value[i : i + size] for i in range(len(value) - size + 1)),
            prefix_ends={c: tuple(counts) for c, counts in ends.items()},
            forward=forward,
            backward=backward,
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
    credentials = 0

    def mask(match: re.Match[str]) -> str:
        nonlocal credentials
        userinfo = match["userinfo"]
        # Counted as a secret: a password ('user:pw'), or an http(s) user name
        # (GitLab takes a token there). Not counted: an ssh-style user name
        # ('git') and userinfo that is already the mask.
        if userinfo != _MASK and (
            ":" in userinfo or match["scheme"].lower().endswith(("http", "https"))
        ):
            credentials += 1
        return f"{match['scheme']}://{_MASK}@"

    text = _URL_CREDENTIALS_RE.sub(mask, text)
    return text, masked + credentials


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

    A non-deterministic automaton run bit-parallel (shift-and): bit c of
    `state` is set when the secret's first c characters are matched. Each
    character costs a few integer operations, whatever the number of active
    states; kept runs are skipped at C speed while no state is active. Where
    a match ends, _span_start() finds where it begins. No backtracking: a
    server cannot make this slow with ambiguous input.
    """
    value = secret.value
    size = len(value)
    done = 1 << size
    forward = secret.forward
    spans: list[tuple[int, int]] = []
    state = 0
    # Where the current run of non-zero states began: every partial match
    # alive now (and so every match completed now) started at or after it.
    # _span_start() uses it as a lower bound when it stops scanning early.
    epoch = 0
    for index, (start, end, removed) in enumerate(tokens):
        if removed:
            if not state:
                epoch = start
            state |= 1  # a match may start anywhere in a removed token
            for char in text[start:end]:
                state |= (state << 1) & forward.get(char, 0)
            state &= ~1
            if state & done:
                spans.append(
                    (_span_start(text, tokens, index, end, secret, spans, epoch=epoch), end)
                )
                state &= ~done
        else:
            pos = start
            while state and pos < end:  # kept characters must all be taken
                state = (state << 1) & forward.get(text[pos], 0)
                pos += 1
                if state & done:
                    spans.append(
                        (_span_start(text, tokens, index, pos, secret, spans, epoch=epoch), pos)
                    )
                    state &= ~done
            # A match may start inside this run with one of value's proper
            # prefixes. One no longer than the run can end it, so at most
            # end - start candidates are checked (ascending): the work is
            # bounded by the run's length, not by the secret's.
            alive = bool(state)
            for count in secret.prefix_ends.get(text[end - 1], ()):
                if count > end - start:
                    break
                if text.endswith(value[:count], start, end):
                    state |= 1 << count
                    if not alive:
                        epoch = end - count  # the longest prefix starts first
    return spans


def _span_start(
    text: str,
    tokens: list[tuple[int, int, bool]],
    index: int,
    end: int,
    secret: _Secret,
    spans: list[tuple[int, int]],
    *,
    epoch: int,
) -> int:
    """Where the latest match ending at `end` (in tokens[index]) begins.

    The automaton of _interleaved_spans() run backwards from `end`. A match
    that begins in a removed token begins at that token's start; one that
    begins at the start of a token takes the removed tokens before it too.

    The scan never goes below the previous span's end (`limit`): no
    character is scanned backwards twice, so overlapping matches of a
    periodic secret ('aaaa…') cost O(N), not O(N * L). A match not complete
    by then starts before `limit` and overlaps the previous span; its own
    start is not known, so the earlier of the previous span's start and
    `epoch` (with the removed tokens before it) is returned. `epoch` is
    where the forward scan's current run of non-zero states began: the
    partial match that became this match was alive ever since it started,
    so it started at or after `epoch`. The returned start is therefore
    never after the match's own start, whatever the previous span is; the
    span may only grow to the left over text that kept a partial match of
    the secret alive.
    """
    done = 1 << len(secret.value)
    backward = secret.backward
    limit = spans[-1][1] if spans else -1
    state = 1
    stop = end
    while True:
        start, _, removed = tokens[index]
        if stop <= limit:
            return _earlier(spans[-1][0], tokens, epoch)
        if removed:
            for char in reversed(text[start:stop]):
                state |= (state << 1) & backward.get(char, 0)
            found = start if state & done else -1
        else:
            floor = max(start, limit)  # never below the previous span's end
            pos = stop
            while not state & done and pos > floor:
                pos -= 1
                state = (state << 1) & backward.get(text[pos], 0)
            if not state & done and floor > start:
                return _earlier(spans[-1][0], tokens, epoch)
            found = pos if state & done else -1
        if found == start:
            # Take the removed tokens before it, except those inside the
            # previous span (already covered: the spans are merged).
            first = spans[-1][0] if spans else -1
            while index > 0 and tokens[index - 1][2]:
                if tokens[index - 1][1] <= limit and tokens[index - 1][0] >= first:
                    break
                index -= 1
            return tokens[index][0]
        if found >= 0:
            return found
        index -= 1
        stop = tokens[index][1]


def _earlier(previous: int, tokens: list[tuple[int, int, bool]], epoch: int) -> int:
    """The start for a match that overlaps the previous span (see _span_start()).

    The match starts at or after `epoch`. If the previous span starts at or
    before `epoch`, its start covers the match. Otherwise the match may begin
    before it: `epoch`, with the removed tokens right before it. That walk
    back happens at most once per epoch (the span returned then starts at or
    before it), and the removed tokens before different epochs are disjoint,
    so it stays O(N) in all.
    """
    return previous if previous <= epoch else _token_start(tokens, epoch)


def _token_start(tokens: list[tuple[int, int, bool]], pos: int) -> int:
    """pos, or if pos begins a token, the start of the removed tokens right before it.

    A match that begins at the start of a token takes the removed tokens
    before it (see _span_start()). Binary search: O(log N).
    """
    low, high = 0, len(tokens)
    while low < high:  # first token starting at or after pos
        mid = (low + high) // 2
        if tokens[mid][0] < pos:
            low = mid + 1
        else:
            high = mid
    if low == len(tokens) or tokens[low][0] != pos:
        return pos
    while low > 0 and tokens[low - 1][2]:
        low -= 1
    return tokens[low][0]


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
    full can remain (hence truncate() only after clean()).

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
    evidence that one was there would be lost. So when a secret was masked
    and the result shows no more '***' than the input itself would after
    sanitize() (a server can send '***' too), ' [secret redacted]' is
    appended. Counted as secrets: registered secrets, URL passwords and
    http(s) user names; not ssh-style user names ('ssh://git@host') or
    userinfo that is already '***'.

    Rejected alternative: masking with a placeholder character that
    sanitize() keeps, turned into '***' afterwards. A placeholder left where
    a removed sequence was keeps the halves of a second secret split around
    that sequence (A[:k] + '<ESC>[' + B + 'm' + A[k:]) from re-joining, so
    the final redact() could not mask A and its halves would leak.
    """
    secrets = _registered()
    text = _strip_invisible(text)
    shown = _CONTROL_RE.sub("", text).count(_MASK)  # masks the input itself shows
    text, masked = _redact_counting(text, secrets)
    text, interleaved = _mask_interleaved(text, secrets)
    text, again = _redact_counting(_CONTROL_RE.sub("", text), secrets)
    text, pieces = _mask_fragments(text, secrets)
    if masked + interleaved + again + pieces and text.count(_MASK) <= shown:
        text += _REDACTED_MARKER
    return text


def truncate(text: str, limit: int = MAX_UNTRUSTED_TEXT) -> str:
    """Return text cut to its first and last limit // 2 characters if it is longer.

    Applied to the clean()ed text where server or git output enters a message,
    so a server cannot make gitbit log or store megabytes of text. Always cut
    after clean(), never before: a cut through a secret would leave pieces
    clean() no longer recognises (clean() is linear-time on any input). The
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


# A line break followed by a character that is not whitespace: the start of a
# line that could pass for a log entry of its own.
_UNINDENTED_LINE_RE = re.compile(r"\n(?=\S)")
_INDENT = "    "


def one_entry(text: str) -> str:
    """Indent every line after the first that does not start with whitespace.

    sanitize() keeps line breaks (a git or server message has several lines),
    so untrusted text could start a line that looks exactly like a log entry
    ('<time> INFO <command> [<project>] ...'). An entry line starts with a
    digit; after this, every line but the first starts with whitespace, so it
    can only continue the entry before it (`gitbit logs` attaches it there).
    Idempotent: the console's and the log file's RedactingFilter each run on
    the same record. The only line breaks clean() leaves are '\\n'
    ('\\r', U+2028 and the like are removed).
    """
    return _UNINDENTED_LINE_RE.sub("\n" + _INDENT, text)


class RedactingFilter(logging.Filter):
    """Logging filter that redacts secrets and strips terminal control from each record.

    Attach it to handlers (not loggers) so it also applies to records that
    propagate from child loggers and worker threads. Both the console and
    the log file get the cleaned text (clean(): sanitize(), then redact()),
    with every line after the first indented (one_entry()): text from a
    server can never start a log entry of its own. A traceback is indented
    whole, its first line too, since the formatter puts it on new lines.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = one_entry(clean(record.getMessage()))
        record.args = None
        # Pre-format the traceback so Formatter.format() uses the redacted copy
        # (it only calls formatException() when exc_text is not already set).
        if record.exc_info and not record.exc_text:
            record.exc_text = clean(logging.Formatter().formatException(record.exc_info))
        if record.exc_text:
            record.exc_text = one_entry("\n" + record.exc_text)[1:]
        return True
