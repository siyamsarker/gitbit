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
  sanitize(text)          — remove terminal control sequences (CSI, OSC, ...)
                            and control characters except '\\n' and '\\t'.
  clean(text)             — redact(sanitize(redact(text))): what every sink uses
                            (console, log, exceptions, state file, reports).
                            Sanitising first means a token a server splits
                            with escape codes is reassembled, then masked.
                            If sanitize() consumed every mask of the first
                            pass, ' [secret redacted]' is appended.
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

import logging
import re
import threading
import unicodedata

_lock = threading.Lock()
_secrets: set[str] = set()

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
_CONTROL_RE = re.compile(
    r"(?:\x1b\[|\x9b)[\x30-\x3f]*[\x20-\x2f]*[\x40-\x7e]"
    rf"|(?:\x1b[\]PX^_]|[{_C1_STRING_INTRODUCERS}])"
    rf"[^\x07\x1b\x9c\n{_C1_STRING_INTRODUCERS}]*(?:\x07|\x1b\\|\x9c)"
    r"|\x1b[\x20-\x2f]*[\x30-\x7e]"
    r"|[\x00-\x08\x0b-\x1f\x7f-\x9f]"
)

# Secrets shorter than this are not registered: replacing very short strings
# would mangle unrelated text, and no real access token is this short.
_MIN_SECRET_LEN = 4

_MASK = "***"

# Longest untrusted text (git stderr, GitLab import errors) kept for a message:
# truncate() keeps the first and last half of it. GitLab error bodies are cut
# to 500 characters where they are read (gitlab_api).
MAX_UNTRUSTED_TEXT = 64 * 1024

# Appended by clean() when its first pass masked something but no '***' is
# left in the result (see clean()), so the output still shows that a secret
# was there. A fixed suffix: its position never depends on where the
# secret was.
_REDACTED_MARKER = " [secret redacted]"


def register_secret(value: str | None) -> None:
    """Remember a secret value so redact() masks it everywhere.

    Args:
        value: The secret. None, empty, and very short values are ignored.
    """
    if value and len(value) >= _MIN_SECRET_LEN:
        with _lock:
            _secrets.add(value)


def redact(text: str) -> str:
    """Return text with every registered secret and URL credential masked.

    Args:
        text: Any string that may contain credentials.

    Returns:
        The string with each registered secret replaced by '***' and the
        userinfo of every 'scheme://userinfo@host' URL replaced by '***'.
    """
    return _redact_counting(text)[0]


def _redact_counting(text: str) -> tuple[str, int]:
    """redact(), also returning how many secrets and URL credentials it masked."""
    with _lock:
        secrets = sorted(_secrets, key=len, reverse=True)
    masked = 0
    for secret in secrets:
        masked += text.count(secret)
        text = text.replace(secret, _MASK)
    text, urls = _URL_CREDENTIALS_RE.subn(rf"\g<scheme>://{_MASK}@", text)
    return text, masked + urls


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
    separators U+2028 / U+2029 are removed too, so text cannot be reordered
    or hidden on screen. Other printable non-ASCII text is kept.

    Args:
        text: Any string that may contain terminal control sequences.

    Returns:
        The string with them removed.
    """
    text = _CONTROL_RE.sub("", text)
    return "".join(c for c in text if not _is_invisible(c))


def _is_invisible(char: str) -> bool:
    """True for a Unicode format character (Cf) or U+2028 / U+2029 (see sanitize())."""
    return char in "  " or (char > "\x7f" and unicodedata.category(char) == "Cf")


def clean(text: str) -> str:
    """Make untrusted text safe to print or store: redact(sanitize(redact(text))).

    Both passes are needed. A server can split a registered token with
    control sequences ('glp<ESC>[0mat-...'), which only the redact() after
    sanitize() matches. And an introducer right before a token ('<ESC>[' +
    token) makes sanitize() take the token's first character as the
    sequence's final byte, leaving a fragment the second redact() no longer
    recognises; the first redact() masks the intact token before that. Use
    this at every sink (console, log, exceptions, state file, reports).

    The first pass's '***' is ordinary text to sanitize(), and '*' (like ' ')
    is an intermediate byte of ESC and CSI sequences, so a mask right after
    an introducer can be consumed with it ('token=<ESC>[' + token + ' end'
    gives 'token=nd'); a mask inside an OSC/DCS string is removed with the
    string. No part of the secret is shown, but the evidence that one was
    there would be lost. So when the first pass masked anything and no
    '***' is left at the end, ' [secret redacted]' is appended.

    Rejected alternative: masking with a placeholder character that
    sanitize() keeps, turned into '***' afterwards. A placeholder left where
    a removed sequence was keeps the halves of a second secret split around
    that sequence (A[:k] + '<ESC>[' + B + 'm' + A[k:]) from re-joining, so
    the final redact() could not mask A and its halves would leak.
    """
    text, masked = _redact_counting(text)
    text = redact(sanitize(text))
    if masked and _MASK not in text:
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
