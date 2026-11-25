"""Tests for gitbit.redact."""

from __future__ import annotations

import logging
import sys

import pytest

from gitbit.redact import RedactingFilter, clean, redact, register_secret, sanitize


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


# A server-controlled payload: OSC 0 (set window title), OSC 8 (hyperlink),
# CSI (clear screen, cursor home, colour), 8-bit CSI, BEL, a carriage return
# that would overwrite the line, NUL, DEL and NEL.
PAYLOAD = (
    "\x1b]0;pwned title\x07\x1b]8;;https://evil.example/\x1b\\link\x1b]8;;\x1b\\"
    "\x1b[2J\x1b[H\x1b[31mred\x1b[0m\x9b31m\r\x07\x00\x7f\x85"
)


def assert_clean(text: str) -> None:
    """No C0 (except tab and newline), DEL or C1 character remains."""
    bad = [c for c in text if (ord(c) < 0x20 and c not in "\t\n") or 0x7F <= ord(c) <= 0x9F]
    assert bad == [], repr(text)


class TestSanitize:
    def test_whole_sequences_are_removed(self) -> None:
        assert sanitize(f"error: {PAYLOAD} end") == "error: linkred end"

    @pytest.mark.parametrize(
        "text, expected",
        [
            ("a\x1b[1;31mb", "ab"),  # CSI with parameters
            ("a\x1b[?25lb", "ab"),  # private CSI (hide cursor)
            ("a\x1b]2;title\x1b\\b", "ab"),  # OSC ended by ST
            ("a\x1b]2;title\x07b", "ab"),  # OSC ended by BEL
            ("a\x1bPdcs data\x1b\\b", "ab"),  # DCS
            ("a\x1b_apc\x1b\\b", "ab"),  # APC
            ("a\x9d0;title\x9cb", "ab"),  # 8-bit OSC ... 8-bit ST
            ("a\x1bcb", "ab"),  # ESC c (reset terminal)
            ("a\x1b(Bb", "ab"),  # charset designation
            # Unterminated string sequences: only the introducer goes, text stays.
            ("a\x1b]0;unterminated\nnext", "a0;unterminated\nnext"),
            ("before\x1b]unterminated error text", "beforeunterminated error text"),
            ("before\x1bPno end", "beforeno end"),
            ("before\x9dno end", "beforeno end"),
            ("before\x1b]0;title\x07after", "beforeafter"),
            ("a\x1b", "a"),  # lone ESC at the end
            ("tab\tand\nnewline", "tab\tand\nnewline"),  # kept
            # Unicode format characters (Trojan Source reordering, invisible
            # characters) and the Unicode line/paragraph separators.
            ("a‮evil‬b", "aevilb"),
            ("a⁦x⁩b", "axb"),
            ("zero​width‌‍", "zerowidth"),
            ("﻿bom", "bom"),
            ("soft­hyphen", "softhyphen"),
            ("a b c", "abc"),
            ("ünïcödé ✓ 漢字", "ünïcödé ✓ 漢字"),  # printable non-ASCII kept
        ],
    )
    def test_cases(self, text: str, expected: str) -> None:
        assert sanitize(text) == expected
        assert_clean(sanitize(text))

    def test_filter_sanitises_message_and_traceback(self) -> None:
        record = logging.LogRecord("t", logging.ERROR, __file__, 1, "git: %s", (PAYLOAD,), None)
        try:
            raise RuntimeError(PAYLOAD)
        except RuntimeError:
            record.exc_info = sys.exc_info()
        RedactingFilter().filter(record)
        assert_clean(record.getMessage())
        assert record.exc_text is not None
        assert_clean(record.exc_text)
        assert "RuntimeError" in record.exc_text


# A registered token a server splits with control sequences, hoping that
# redact() misses it and stripping the sequences then reassembles it.
SPLIT_TOKEN = "glpat-SPLITsecret-77"
SPLITS = [
    "glp\x1b[0mat-SPLITsecret-77",  # CSI
    "glpat-SPL\x1b]0;x\x07ITsecret-77",  # OSC
    "glpat-SPLITsec\x9b1mret-77",  # 8-bit CSI
    "glpat\x85-SPLITsecret-77",  # C1 (NEL)
    "glpat-SPLITsecret\x7f-77",  # DEL
    "https://oauth2:glpat-SPLIT\x1b[0msecret-77@h/x",  # inside URL credentials
]


# Escape introducers that sanitize() could combine with the character after them.
INTRODUCERS = ["\x1b[", "\x1b", "\x9b", "\x1b(", "\x1b#", "\x1b[1;", "\x1b[?"]

# clean()'s internal mask placeholder (a private-use character).
PUA = chr(0xE000)


def assert_no_intro_token(text: str) -> None:
    """No piece of 'glpat-INTROsecret-55' longer than one character survives."""
    token = "glpat-INTROsecret-55"
    pieces = {token[i : i + 2] for i in range(len(token) - 1)}
    assert not any(piece in text for piece in pieces - {"**"}), repr(text)
    assert_clean(text)


def assert_no_token(text: str) -> None:
    """Neither the registered SPLIT_TOKEN nor any control character survives."""
    assert SPLIT_TOKEN not in text and "SPLITsecret" not in text, repr(text)
    assert_clean(text)


class TestClean:
    """clean() = redact(sanitize(text)): sequences go first, so a split token is still masked."""

    @pytest.mark.parametrize("split", SPLITS)
    def test_split_token_is_masked(self, split: str) -> None:
        register_secret(SPLIT_TOKEN)
        if "://" not in split:  # the inverted order would leak a registered token
            assert SPLIT_TOKEN in sanitize(redact(split))
        assert_no_token(clean(f"error: {split} end"))
        assert "***" in clean(split)

    @pytest.mark.parametrize("intro", INTRODUCERS)
    def test_introducer_right_before_a_token_cannot_eat_its_first_char(self, intro: str) -> None:
        """D2: sanitize() alone would swallow 'g' as a final byte, leaving 'lpat-...'."""
        token = "glpat-INTROsecret-55"
        register_secret(token)
        text = f"token={intro}{token} end"
        assert "INTROsecret" in redact(sanitize(text))  # the threat (any order without a pre-pass)
        result = clean(text)
        assert "INTROsecret" not in result and "lpat-" not in result
        assert_clean(result)

    @pytest.mark.parametrize("intro", INTRODUCERS)
    def test_mask_survives_an_introducer_right_before_a_token(self, intro: str) -> None:
        """'*' is a CSI intermediate byte: the mask itself must not be eaten ('token=d')."""
        token = "glpat-INTROsecret-55"
        register_secret(token)
        result = clean(f"token={intro}{token} end")
        assert result.endswith("*** end") and result.startswith("token="), repr(result)
        # Only what sanitize() leaves of the introducer itself stands between
        # 'token=' and the mask ('1;' of 'ESC[1;', '?' of 'ESC[?'): no token character.
        leftover = result[len("token=") : -len("*** end")]
        assert leftover == sanitize(intro + PUA).replace(PUA, ""), repr(result)
        assert leftover in ("", "(", "#", "1;", "?"), repr(result)
        assert_no_intro_token(result)

    @pytest.mark.parametrize("intro", ["\x1b[", "\x9b", "\x1b[1;", "\x1b[?"])
    def test_a_plain_mask_after_a_csi_introducer_is_consumed(self, intro: str) -> None:
        """Why clean() masks with a placeholder first: '***' are CSI intermediate bytes."""
        token = "glpat-INTROsecret-55"
        register_secret(token)
        text = f"token={intro}{token} end"
        assert redact(sanitize(redact(text))) == "token=nd"  # mask and ' e' eaten as one CSI
        assert clean(text).endswith("*** end")

    def test_mask_survives_a_sequence_removed_as_a_whole(self) -> None:
        token = "glpat-INTROsecret-55"
        register_secret(token)
        assert clean(f"a \x1b]0;{token}\x07 b") == "a *** b"  # OSC window title
        assert clean(f"a \x1bP{token}x\x1b\\ b") == "a *** b"  # DCS
        assert clean("a \x1b]0;title\x07 b") == "a  b"  # no secret: nothing is left behind

    def test_placeholder_in_the_input_never_becomes_a_mask(self) -> None:
        assert clean(f"a{PUA}b \x1b]0;{PUA}\x07c") == "ab c"
        assert sanitize(f"a{PUA}b") == f"a{PUA}b"  # sanitize() alone keeps private-use text
        assert redact(f"a{PUA}b") == f"a{PUA}b"

    def test_url_credentials_after_an_introducer_keep_the_mask(self) -> None:
        assert clean("x \x1b[https://u:pw@h/r") == "x ttps://***@h/r"

    @pytest.mark.parametrize("char", ["​", "‎", "‏", "‪", "‮", "⁦", "⁩", "﻿"])
    def test_format_characters_cannot_split_a_token(self, char: str) -> None:
        register_secret(SPLIT_TOKEN)
        result = clean(f"x glpat-SPLIT{char}secret-77 y")
        assert result == "x *** y"  # the invisible character is gone, the token masked
        assert_no_token(result)

    @pytest.mark.parametrize("split", SPLITS)
    def test_filter_masks_split_token(self, split: str) -> None:
        register_secret(SPLIT_TOKEN)
        record = logging.LogRecord("t", logging.ERROR, __file__, 1, "git: %s", (split,), None)
        try:
            raise RuntimeError(split)
        except RuntimeError:
            record.exc_info = sys.exc_info()
        RedactingFilter().filter(record)
        assert_no_token(record.getMessage())
        assert record.exc_text is not None
        assert_no_token(record.exc_text)
