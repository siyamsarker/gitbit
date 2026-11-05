"""Tests for gitbit.redact."""

from __future__ import annotations

import logging
import sys

import pytest

from gitbit.redact import RedactingFilter, redact, register_secret


class TestRedact:
    def test_registered_secret_is_masked(self) -> None:
        register_secret("glpat-redact-me-123")
        assert redact("token=glpat-redact-me-123 end") == "token=*** end"

    def test_short_and_empty_secrets_are_ignored(self) -> None:
        register_secret("")
        register_secret(None)
        register_secret("abc")
        assert redact("abc abc") == "abc abc"

    def test_url_credentials_are_masked(self) -> None:
        text = "fatal: unable to access 'https://oauth2:unregistered-xyz@host/g/p.git/'"
        result = redact(text)
        assert "unregistered-xyz" not in result
        assert "https://***@host/g/p.git/" in result

    @pytest.mark.parametrize(
        "text, expected",
        [
            # token as the user name, no ':' (GitLab accepts this form)
            ("https://glpat-SECRET@h/x.git", "https://***@h/x.git"),
            # '@' inside the password: everything up to the LAST '@' is userinfo
            ("https://user:p@ss@h/x", "https://***@h/x"),
            ("http://u:t@h:8080/x", "http://***@h:8080/x"),
            ("'https://oauth2:tok@h' failed", "'https://***@h' failed"),
            ("https://tok@h?x=1", "https://***@h?x=1"),
            ("https://u:it's@h/x", "https://***@h/x"),  # "'" is legal in userinfo
            # git prints configured URLs raw: any character may be in a password
            ("https://u:p?x@h/x", "https://***@h/x"),
            ("https://u:p#x@h/x", "https://***@h/x"),
            ("https://u:p\\x@h/x", "https://***@h/x"),
            ('https://u:p"x@h/x', "https://***@h/x"),
            ("https://u:p<x>`y@h/x", "https://***@h/x"),
            ('url="https://u:t@h"', 'url="https://***@h"'),
            # other schemes: ssh user names are masked too (acceptable)
            ("ssh://git@host:2222/g/p.git", "ssh://***@host:2222/g/p.git"),
            (
                "two https://a:b@h1/x and https://c@h2/y",
                "two https://***@h1/x and https://***@h2/y",
            ),
        ],
    )
    def test_userinfo_forms_are_masked(self, text: str, expected: str) -> None:
        assert redact(text) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "contact a@b.com for access",
            "mailto:a@b.com",
            "https://h/x?email=a@b.com",
            "https://h/path?x=a@b",
            "https://h/users/@me",
            "git@github.com:org/repo.git",  # scp-like: no credentials, nothing to mask
            "https://example.com and a@b.com",
        ],
    )
    def test_no_over_masking(self, text: str) -> None:
        assert redact(text) == text

    def test_url_without_credentials_untouched(self) -> None:
        assert redact("https://host/g/p.git") == "https://host/g/p.git"

    def test_longest_secret_masked_first(self) -> None:
        register_secret("overlap-token")
        register_secret("overlap-token-longer")
        assert redact("overlap-token-longer") == "***"


class TestRedactingFilter:
    def _record(self, msg: str, args: tuple = (), exc_info=None) -> logging.LogRecord:
        return logging.LogRecord("t", logging.ERROR, __file__, 1, msg, args, exc_info)

    def test_message_and_args_are_redacted(self) -> None:
        register_secret("glpat-filter-secret")
        record = self._record("push failed: %s", ("glpat-filter-secret",))
        assert RedactingFilter().filter(record) is True
        assert record.getMessage() == "push failed: ***"

    def test_traceback_is_redacted(self) -> None:
        register_secret("glpat-in-traceback")
        try:
            raise RuntimeError("boom glpat-in-traceback")
        except RuntimeError:
            record = self._record("failed", exc_info=sys.exc_info())
        RedactingFilter().filter(record)
        assert record.exc_text is not None
        assert "glpat-in-traceback" not in record.exc_text
        formatted = logging.Formatter().format(record)
        assert "glpat-in-traceback" not in formatted
