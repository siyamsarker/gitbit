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
                            The first pass masks with a placeholder that
                            sanitize() cannot consume, so the '***' survives.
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
_URL_CREDENTIALS_RE = re.compile(r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*://)[^/\s]*@")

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
#   other  ESC intermediates final                          ESC c (reset), ESC ( B
#   single any other C0 control except \t and \n, DEL, any other C1 control
_CONTROL_RE = re.compile(
    r"(?:\x1b\[|\x9b)[\x30-\x3f]*[\x20-\x2f]*[\x40-\x7e]"
    r"|(?:\x1b[\]PX^_]|[\x9d\x90\x98\x9e\x9f])[^\x07\x1b\x9c\n]*(?:\x07|\x1b\\|\x9c)"
    r"|\x1b[\x20-\x2f]*[\x30-\x7e]"
    r"|[\x00-\x08\x0b-\x1f\x7f-\x9f]"
)

# Secrets shorter than this are not registered: replacing very short strings
# would mangle unrelated text, and no real access token is this short.
_MIN_SECRET_LEN = 4

_MASK = "***"

# Placeholder for a mask during clean()'s first pass. '*' is a CSI
# intermediate byte, so a '***' written right after an escape introducer
# could be swallowed by sanitize() together with it ('<ESC>[***d' -> 'd').
# U+E000 is a private-use character (category Co): no control-sequence
# pattern matches it and sanitize() keeps it, so it survives as a marker and
# becomes '***' afterwards. It is removed from the input first, so only
# clean()'s own placeholders turn into masks.
_PLACEHOLDER = "\ue000"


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
    return _mask_secrets(text, _MASK)


def _mask_secrets(text: str, mask: str) -> str:
    """Replace every registered secret and URL credential in text with mask (see redact())."""
    with _lock:
        secrets = sorted(_secrets, key=len, reverse=True)
    for secret in secrets:
        text = text.replace(secret, mask)
    return _URL_CREDENTIALS_RE.sub(lambda m: f"{m.group('scheme')}{mask}@", text)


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
    return _sanitize(text, keep_placeholders=False)


def _sanitize(text: str, keep_placeholders: bool) -> str:
    """sanitize(); with keep_placeholders, a removed sequence leaves its placeholders behind.

    A secret inside a sequence that is removed as a whole (an OSC window
    title, a DCS string) would otherwise vanish with it, and with it the
    sign that a secret was there. The placeholder itself is never part of a
    control sequence's syntax, so keeping it cannot leave terminal control.
    """
    if keep_placeholders:
        text = _CONTROL_RE.sub(lambda m: _PLACEHOLDER * m.group().count(_PLACEHOLDER), text)
    else:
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

    The first pass masks with _PLACEHOLDER, not '***': '*' is a valid CSI
    intermediate byte, so '<ESC>[***' could be consumed as one sequence and
    the mask, the only trace that a secret was there, would be lost. The
    placeholders become '***' after sanitize(), then the final redact()
    masks what sanitize() reassembled.
    """
    text = _mask_secrets(text.replace(_PLACEHOLDER, ""), _PLACEHOLDER)
    text = _sanitize(text, keep_placeholders=True)
    return redact(text.replace(_PLACEHOLDER, _MASK))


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
