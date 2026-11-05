"""
Process-wide secret registry and redaction helpers for gitbit.

Tokens are kept out of command lines and URLs (see auth.py), but git, git-lfs
and HTTP libraries can still echo credentials back in error output. This
module is the backstop: every secret gitbit reads is registered here, and
every message that may reach a log, an exception, or the state file is passed
through redact() first.

  register_secret(value)  — remember a secret value (tokens read from env vars).
  redact(text)            — replace every registered secret, and the
                            credentials (userinfo) of any scheme:// URL,
                            with '***'.
  RedactingFilter         — logging.Filter that applies redact() to every
                            record a handler emits, including its arguments.
"""

from __future__ import annotations

import logging
import re
import threading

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

# Secrets shorter than this are not registered: replacing very short strings
# would mangle unrelated text, and no real access token is this short.
_MIN_SECRET_LEN = 4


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
    with _lock:
        secrets = sorted(_secrets, key=len, reverse=True)
    for secret in secrets:
        text = text.replace(secret, "***")
    return _URL_CREDENTIALS_RE.sub(r"\g<scheme>***@", text)


class RedactingFilter(logging.Filter):
    """Logging filter that redacts secrets from each record before it is emitted.

    Attach it to handlers (not loggers) so it also applies to records that
    propagate from child loggers and worker threads.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(record.getMessage())
        record.args = None
        # Pre-format the traceback so Formatter.format() uses the redacted copy
        # (it only calls formatException() when exc_text is not already set).
        if record.exc_info and not record.exc_text:
            record.exc_text = redact(logging.Formatter().formatException(record.exc_info))
        return True
