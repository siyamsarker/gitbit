"""Tests for gitbit.redact."""

from __future__ import annotations

import logging
import random
import sys
import time
from typing import Callable

import pytest

from gitbit.redact import (
    MAX_UNTRUSTED_TEXT,
    RedactingFilter,
    clean,
    redact,
    register_secret,
    sanitize,
    truncate,
)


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
            # The scheme is the run of scheme characters before '://'; it only
            # needs a letter somewhere (what is before the letter stays as it is).
            ("1abc://u:p@h", "1abc://***@h"),
            ("...https://u:p@h/x", "...https://***@h/x"),
            ("git+https://u:p@h", "git+https://***@h"),
            ("a" * 50 + "://u:p@h", "a" * 50 + "://***@h"),
            ("x" + "1" * 40 + "://u:p@h", "x" + "1" * 40 + "://***@h"),
            ("x@y.z://u:p@h", "x@y.z://***@h"),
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
            "1://u:p@h",  # no letter before '://': not a scheme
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

    FORGED = "2026-12-01T09:00:00 INFO     migrate      [group__payroll] Verification passed"

    def test_server_text_cannot_start_a_new_log_entry(self) -> None:
        """Security audit (SEC1): sanitize() keeps newlines, so a server error body
        could put a line that looks like a complete log entry into the log."""
        record = self._record("[g] Export failed (%s); retrying", (f"403\n{self.FORGED}\n",))
        RedactingFilter().filter(record)
        lines = record.getMessage().split("\n")
        assert lines == ["[g] Export failed (403", f"    {self.FORGED}", "    ); retrying"]

    def test_each_handler_filtering_the_same_record_indents_once(self) -> None:
        record = self._record("a\nb\n\nc\n  d\n\te")
        for _ in range(3):  # the console and the file handler each run one
            RedactingFilter().filter(record)
        assert record.getMessage() == "a\n    b\n\n    c\n  d\n\te"

    def test_traceback_lines_are_indented(self) -> None:
        try:
            raise RuntimeError(f"server said:\n{self.FORGED}")
        except RuntimeError:
            record = self._record("failed", exc_info=sys.exc_info())
        for _ in range(2):
            RedactingFilter().filter(record)
        assert record.exc_text is not None
        formatted = logging.Formatter().format(record).split("\n")
        assert formatted[0] == "failed"
        assert all(line.startswith((" ", "\t")) for line in formatted[1:])
        assert f"    {self.FORGED}" in formatted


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
            # Another string introducer ends the string (like ESC does): the
            # first one is unterminated, so only it is removed.
            ("a\x9dX\x9d0;t\x9cb", "aXb"),
            ("a\x90X\x1b]0;t\x07b", "aXb"),
            ("a\x1b]X\x9f0;t\x9cb", "aXb"),
            ("a\x1bcb", "ab"),  # ESC c (reset terminal)
            ("a\x1b(Bb", "ab"),  # charset designation
            # Unterminated string sequences: only the introducer goes, text stays.
            ("a\x1b]0;unterminated\nnext", "a0;unterminated\nnext"),
            ("before\x1b]unterminated error text", "beforeunterminated error text"),
            ("before\x1bPno end", "beforeno end"),
            ("before\x9dno end", "beforeno end"),
            ("before\x1b]0;title\x07after", "beforeafter"),
            ("a\x1b", "a"),  # lone ESC at the end
            # A CSI or ESC sequence cut short (no final byte) is removed with
            # the parameter and intermediate bytes it has, so none of it shows.
            ("a\x1b#\nb", "a\nb"),
            ("a\x1b[12\nb", "a\nb"),
            ("a\x9b1;\x9db", "ab"),
            # Format characters are removed first: they cannot break up a sequence.
            ("a\x1b[​31mb", "ab"),
            ("a\x1b​[0mb", "ab"),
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

# What clean() appends when it masked a secret but no '***' survived sanitize().
MARKER = " [secret redacted]"


def assert_no_intro_token(text: str) -> None:
    """No piece of 'glpat-INTROsecret-55' longer than one character survives."""
    token = "glpat-INTROsecret-55"
    pieces = {token[i : i + 2] for i in range(len(token) - 1)}
    shown = text.removesuffix(MARKER)  # the marker's own 'secret' is not a leak
    assert not any(piece in shown for piece in pieces), repr(text)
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
        # The mask may itself be taken into the sequence ('*' is a CSI
        # intermediate byte); no part of the token may show, and the output
        # must still say that a secret was there.
        assert_no_intro_token(result)
        assert "***" in result or result.endswith(MARKER), repr(result)

    @pytest.mark.parametrize("intro", INTRODUCERS)
    def test_consumed_mask_is_replaced_by_the_marker(self, intro: str) -> None:
        token = "glpat-INTROsecret-55"
        register_secret(token)
        text = f"token={intro}{token} end"
        # '*' and ' ' are intermediate bytes: '***' and ' e' become part of the sequence.
        assert redact(sanitize(redact(text))) == "token=nd"
        assert clean(text) == "token=nd" + MARKER

    def test_mask_removed_with_a_whole_sequence_is_replaced_by_the_marker(self) -> None:
        token = "glpat-INTROsecret-55"
        register_secret(token)
        assert clean(f"a \x1b]0;{token}\x07 b") == "a  b" + MARKER  # OSC window title
        assert clean(f"a \x1bP{token}x\x1b\\ b") == "a  b" + MARKER  # DCS
        assert clean("a \x1b]0;https://u:pw@h/x\x07 b") == "a  b" + MARKER  # URL credentials

    def test_marker_only_when_every_mask_was_lost(self) -> None:
        token = "glpat-INTROsecret-55"
        register_secret(token)
        result = clean(f"a \x1b[{token} b {token}")
        assert result.endswith("***") and MARKER not in result  # one mask is still visible

    def test_marker_when_the_input_already_shows_a_mask(self) -> None:
        """A '***' the server sent is not evidence of the secret clean() removed."""
        token = "glpat-INTROsecret-55"
        register_secret(token)
        assert clean(f"a *** b \x1b]0;{token}\x07 c") == "a *** b  c" + MARKER
        assert clean(f"*** token=\x1b[{token} end") == "*** token=nd" + MARKER
        assert clean("*** \x1b]0;https://u:pw@h/x\x07 b") == "***  b" + MARKER

    @pytest.mark.parametrize(
        "text",
        [
            "x \x1b]0;ssh://git@h/x\x07 y",  # an ssh user name is not a secret
            "x \x1b]0;git+ssh://git@h/x\x07 y",
            "x \x1b]0;https://***@h/x\x07 y",  # already masked
            "x \x1b]0;https://***@h/x and ssh://git@h\x07 y",
        ],
    )
    def test_no_marker_when_only_non_secrets_were_masked(self, text: str) -> None:
        assert clean(text) == "x  y"

    @pytest.mark.parametrize(
        "text",
        [
            "a \x1b]0;https://glpat-unregistered@h/x\x07 b",  # a token as https user name
            "a \x1b]0;ssh://git:pw@h/x\x07 b",  # a password, whatever the scheme
        ],
    )
    def test_marker_for_url_credentials(self, text: str) -> None:
        assert clean(text) == "a  b" + MARKER

    @pytest.mark.parametrize(
        "text",
        [
            "plain text",
            "\x1b[0mcolour\x1b[0m and \x1b]0;title\x07",
            "x \x1b[*** y",  # a '***' in the input that sanitize() consumes
            "https://host/path?q=1 ssh-like host:path",
            "",
            "token=\x1b[ end",
        ],
    )
    def test_text_without_secrets_never_gets_the_marker(self, text: str) -> None:
        assert MARKER not in clean(text)

    @pytest.mark.parametrize(
        "wrap",
        [
            ("\x1b[", "m"),  # CSI: the inner mask '***' becomes intermediate bytes
            ("\x1b]0;", "\x07"),  # OSC window title, BEL-terminated
            ("\x1b]0;", "\x1b\\"),  # OSC, ST-terminated
        ],
    )
    @pytest.mark.parametrize("k", [1, 6, 11])
    def test_secret_split_around_another_secret_is_masked(
        self, wrap: tuple[str, str], k: int
    ) -> None:
        """One secret inside a sequence that splits another: once the sequence is
        removed, the outer secret's halves re-join and must still be masked."""
        outer, inner = "glpat-OUTERleft-RIGHTzz", "glpat-INNERmid-99"
        register_secret(outer)
        register_secret(inner)
        start, end = wrap
        result = clean(f"x {outer[:k]}{start}{inner}{end}{outer[k:]} y")
        assert result == "x *** y", repr(result)
        for fragment in ("OUTER", "left", "RIGHT", "zz", "INNER", "mid", "99", "glp", "pat"):
            assert fragment not in result, repr(result)
        assert_clean(result)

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


def fragment_len(secret: str) -> int:
    """The shortest piece of a registered secret that clean() never shows."""
    return max(8, len(secret) // 2)


def longest_secret_run(text: str, secret: str) -> int:
    """Length of the longest substring of secret that appears in text."""
    shown = text.removesuffix(MARKER)  # the marker's own 'secret' is not a leak
    best = 0
    for i in range(len(secret)):
        j = i + best + 1
        while j <= len(secret) and secret[i:j] in shown:
            best = j - i
            j += 1
    return best


def assert_secret_hidden(text: str, secret: str) -> None:
    """clean()'s guarantee: no piece of fragment_len(secret) characters is shown,
    and the output still says that a secret was there."""
    assert longest_secret_run(text, secret) < fragment_len(secret), repr(text)
    assert "***" in text or text.endswith(MARKER), repr(text)
    assert_clean(text)


ATTACK = "glpat-ATTACKsecret-77"

# Escape introducers and splits combined, from the review (D1): clean() used to
# return 'x lpat-ATTACKsecret-77 y' or 'x glpatTTACKsecret-77 y' for these.
INTRODUCER_AND_SPLIT = {
    "CSI + split": "x \x1b[" + ATTACK[:3] + "\x1b[0m" + ATTACK[3:] + " y",
    "8-bit CSI + split": "x \x9b" + ATTACK[:3] + "\x1b[0m" + ATTACK[3:] + " y",
    "charset ESC + split": "x \x1b(" + ATTACK[:3] + "\x1b[0m" + ATTACK[3:] + " y",
    "CSI + BEL split": "x \x1b[" + ATTACK[:3] + "\x07" + ATTACK[3:] + " y",
    "split + CSI eating a char": "x " + ATTACK[:5] + "\x1b[m\x1b[" + ATTACK[5:] + " y",
    "CSI before every other char": "x "
    + "".join(("\x1b[" if i % 2 else "") + c for i, c in enumerate(ATTACK))
    + " y",
}

# Secrets for the interleaving tests (shapes of GitLab and GitHub tokens, a
# password, and a 12-character secret whose fragment length is the minimum 8).
SECRETS = [ATTACK, "ghp_0123456789abcdefABCDEF0123456789ab", "s3cr3t-P4ss_w0rd", "abcd1234WXYZ"]

# Characters and sequences sanitize() removes: lone introducers (which take the
# next characters as parameters, intermediates or final byte), whole sequences,
# string introducers and terminators on their own, single controls, and Unicode
# format characters.
PIECES = [
    "\x1b",
    "\x1b[",
    "\x1b(",
    "\x1b#",
    "\x1b[1;",
    "\x1b[?",
    "\x9b",
    "\x9d",
    "\x90",
    "\x1b]",
    "\x1b]0;title\x07",
    "\x9d0;t\x9c",
    "\x1b]8;;https://e.example/\x1b\\",
    "\x1b[0m",
    "\x1b[1;31m",
    "\x07",
    "\x00",
    "\x7f",
    "\x85",
    "​",
    "‮",
    "﻿",
    " ",
]


class TestCleanInterleavings:
    """D1: no interleaving of control, escape and format characters shows a secret."""

    @pytest.mark.parametrize("name", sorted(INTRODUCER_AND_SPLIT))
    def test_introducer_and_split_are_masked(self, name: str) -> None:
        register_secret(ATTACK)
        result = clean(INTRODUCER_AND_SPLIT[name])
        if name == "CSI before every other char":
            # The last introducer takes '7', '7' and ' ' as parameters and
            # intermediate and 'y' as its final byte: all removed with it.
            assert result == "x ***"
        else:
            assert result == "x *** y"
        assert_secret_hidden(result, ATTACK)

    def test_introducer_and_zero_width_split(self) -> None:
        register_secret(ATTACK)
        # The format character goes first; the token is then masked whole, and
        # the introducer takes the mask: the marker says a secret was there.
        result = clean("x \x1b[" + ATTACK[:4] + "​" + ATTACK[4:] + " y")
        assert result == "x " + MARKER
        assert_secret_hidden(result, ATTACK)

    @pytest.mark.parametrize("secret", SECRETS)
    def test_one_piece_at_every_position(self, secret: str) -> None:
        register_secret(secret)
        for piece in PIECES:
            for k in range(len(secret) + 1):
                text = f"x {secret[:k]}{piece}{secret[k:]} y"
                assert_secret_hidden(clean(text), secret)

    @pytest.mark.parametrize("seed", range(8))
    def test_random_interleavings(self, seed: int) -> None:
        """Seeded random insertions of up to eight pieces anywhere in the secret."""
        rng = random.Random(seed)
        for secret in SECRETS:
            register_secret(secret)
        for _ in range(150):
            secret = rng.choice(SECRETS)
            parts = list(secret)
            for _ in range(rng.randint(1, 8)):
                parts.insert(rng.randint(0, len(parts)), rng.choice(PIECES))
            before = rng.choice(["", "x ", "token=", "remote: error: "])
            after = rng.choice(["", " y", " end", "\n"])
            text = before + "".join(parts) + after
            assert_secret_hidden(clean(text), secret)

    def test_two_secrets_interleaved(self) -> None:
        one, two = "glpat-FIRSTsecret-111", "glpat-SECONDsecret-22"
        register_secret(one)
        register_secret(two)
        text = "".join(f"\x1b[{a}\x9d{b}" for a, b in zip(one, two)) + " end"
        result = clean(text)
        for secret in (one, two):
            assert_secret_hidden(result, secret)

    def test_secret_inside_a_removed_string_is_masked(self) -> None:
        """Characters inside an OSC body are removed, but are still the secret's."""
        register_secret(ATTACK)
        text = "x " + ATTACK[:10] + "\x1b]0;" + ATTACK[10:14] + "\x07" + ATTACK[14:] + " y"
        assert clean(text) == "x *** y"


class TestCleanFragments:
    """Pieces of a registered secret of fragment_len() characters or more are masked."""

    SECRET = "glpat-FRAGMENTsecret-0042"  # 25 characters: fragments of 12

    def test_fragment_of_minimum_length_is_masked(self) -> None:
        register_secret(self.SECRET)
        assert fragment_len(self.SECRET) == 12
        assert clean(f"x {self.SECRET[:12]} y") == "x *** y"
        assert clean(f"x {self.SECRET[7:25]} y") == "x *** y"
        assert clean(f"x {self.SECRET[3:15]}{self.SECRET[3:15]} y") == "x *** y"

    def test_shorter_piece_is_shown(self) -> None:
        """The guarantee's bound: a piece one character shorter is ordinary text."""
        register_secret(self.SECRET)
        assert clean(f"x {self.SECRET[:11]} y") == f"x {self.SECRET[:11]} y"

    def test_secret_with_a_character_replaced(self) -> None:
        """Not the secret any more: only its long pieces are masked."""
        register_secret(ATTACK)
        text = "x " + ATTACK[:12] + "?" + ATTACK[13:] + " y"
        assert clean(text) == "x ***?" + ATTACK[13:] + " y"
        assert_secret_hidden(clean(text), ATTACK)

    def test_short_secret_is_masked_only_whole(self) -> None:
        register_secret("Zq7#wP")
        assert clean("Zq7#w and Zq7#wP") == "Zq7#w and ***"

    def test_fragments_of_two_secrets(self) -> None:
        one, two = "glpat-FRAGone-0000000", "glpat-FRAGtwo-9999999"
        register_secret(one)
        register_secret(two)
        assert clean(f"{one[:-2]} and {two[2:]}") == "*** and ***"


MB = 1 << 20

# Inputs a server could send that made the old regular expressions quadratic
# (the time grew ~4x with each doubling: 40 000 characters took seconds). Each
# must now be handled in linear time; 1 s for 1 MB leaves a wide margin.
PATHOLOGICAL: dict[str, tuple[Callable[[str], str], Callable[[], str]]] = {
    "redact: long alphanumeric run": (redact, lambda: "a" * MB),
    "redact: scheme characters without '://'": (redact, lambda: "a1+" * (MB // 3)),
    "redact: URL without '@'": (redact, lambda: "https://" + "b" * MB),
    "redact: many short schemes": (redact, lambda: "a://" * (MB // 4)),
    "redact: '@' without a scheme": (redact, lambda: "x@" * (MB // 2)),
    "sanitize: 8-bit OSC introducers": (sanitize, lambda: "\x9d" * MB),
    "sanitize: 8-bit DCS/SOS/PM/APC introducers": (
        sanitize,
        lambda: "\x90\x98\x9e\x9f" * (MB // 4),
    ),
    "sanitize: unterminated OSC": (sanitize, lambda: "\x1b]" + "a" * MB),
    "sanitize: CSI parameters without a final byte": (sanitize, lambda: "\x1b[" + "0" * MB),
    "clean: unterminated OSC": (clean, lambda: "\x1b]" + "a" * MB),
    "clean: 8-bit OSC introducers": (clean, lambda: "\x9d" * MB),
    "clean: long alphanumeric run": (clean, lambda: "a" * MB),
}


class TestTruncate:
    def test_text_up_to_the_limit_is_unchanged(self) -> None:
        assert truncate("") == ""
        assert truncate("x" * MAX_UNTRUSTED_TEXT) == "x" * MAX_UNTRUSTED_TEXT
        assert truncate("abcdef", limit=6) == "abcdef"

    def test_long_text_keeps_head_and_tail(self) -> None:
        text = "HEAD" + "x" * (3 * MAX_UNTRUSTED_TEXT) + "TAIL"
        result = truncate(text)
        assert result.startswith("HEAD") and result.endswith("TAIL")
        omitted = len(text) - MAX_UNTRUSTED_TEXT
        assert f"\n[... {omitted} characters omitted ...]\n" in result
        assert len(result) == MAX_UNTRUSTED_TEXT + len(
            f"\n[... {omitted} characters omitted ...]\n"
        )

    def test_small_limit(self) -> None:
        assert truncate("abcdefghij", limit=4) == "ab\n[... 6 characters omitted ...]\nij"
        assert truncate("abcdefghij", limit=5) == "ab\n[... 6 characters omitted ...]\nij"


def _traced() -> bool:
    """True while a tracer or coverage's sys.monitoring tool runs (slows Python ~5x)."""
    monitoring = getattr(sys, "monitoring", None)
    return sys.gettrace() is not None or (
        monitoring is not None and monitoring.get_tool(monitoring.COVERAGE_ID) is not None
    )


class TestLinearTime:
    @pytest.mark.parametrize("name", sorted(PATHOLOGICAL))
    def test_pathological_input_is_fast(self, name: str) -> None:
        func, make = PATHOLOGICAL[name]
        text = make()
        assert len(text) >= MB - 4
        start = time.perf_counter()
        func(text)
        elapsed = time.perf_counter() - start
        assert elapsed < 1.0, f"{name}: {elapsed:.2f}s"

    @pytest.mark.parametrize(
        "unit",
        [
            "".join("\x1b[" + c for c in ATTACK),  # every character taken by an introducer
            "\x9d" + ATTACK[:-1] + "\x07",  # almost the whole token in an OSC body
            "\x07".join(ATTACK) + "\x07",
            ATTACK[:10] + "\x07",
        ],
        ids=["introducers", "osc-bodies", "bel-split", "prefixes"],
    )
    def test_interleaving_search_is_linear(self, unit: str) -> None:
        """Worst cases for _interleaved_spans(): the token's characters in order,
        over and over, with removed characters between them. 256 KiB here so
        the bound holds under coverage tracing too; without it 1 MB of each
        takes under 0.5 s (linear)."""
        register_secret(ATTACK)
        text = unit * ((MB // 4) // len(unit))
        start = time.perf_counter()
        result = clean(text)
        elapsed = time.perf_counter() - start
        assert elapsed < 1.0, f"{elapsed:.2f}s"
        assert_secret_hidden(result, ATTACK)

    @pytest.mark.parametrize(
        "unit",
        ["a" * 255 + "\x07", "a\x07", "a" * 10 + "\x07", "a" * 255 + "\x07b"],
        ids=["long-runs", "single-chars", "short-runs", "broken-runs"],
    )
    def test_periodic_secret_is_linear(self, monkeypatch: pytest.MonkeyPatch, unit: str) -> None:
        """WP-SEC2 review: a periodic secret ('a' * 256) has a proper prefix ending
        at almost every position, so checking each one at every kept run, and
        scanning each overlapping match back to its start, cost O(N * L).
        1 MB of each must be cleaned in under a second (256 KiB while coverage
        traces every line, as in test_interleaving_search_is_linear)."""
        from gitbit import redact as redact_module

        monkeypatch.setattr(redact_module, "_secrets", {})  # 'a' * 256 only for this test
        secret = "a" * 256
        register_secret(secret)
        size = MB // 4 if _traced() else MB
        text = unit * (size // len(unit))
        start = time.perf_counter()
        result = clean(text)
        elapsed = time.perf_counter() - start
        assert elapsed < 1.0, f"{elapsed:.2f}s"
        assert_secret_hidden(result, secret)


def _reference_spans(text: str, secret: str) -> list[tuple[int, int]]:
    """_interleaved_spans() with every backward scan run to its end: each match's
    own latest start, no shortcut through the previous span (the reference)."""
    from unittest.mock import patch

    from gitbit import redact as r

    full = r._span_start

    def unbounded(text, tokens, index, end, secret, spans, **kw):  # type: ignore[no-untyped-def]
        return full(text, tokens, index, end, secret, [], **kw)

    with patch.object(r, "_span_start", unbounded):
        return r._interleaved_spans(text, r._tokens(text), r._Secret.of(secret))


def _covered(spans: list[tuple[int, int]]) -> set[int]:
    return {i for start, end in spans for i in range(start, end)}


# Text pieces for the fuzz: secret characters kept, alone in removed tokens
# (CSI final bytes, OSC bodies, ESC + byte) and removed tokens without any.
_FUZZ_PIECES = (
    "a",
    "b",
    "c",
    "\x07",
    "\x1b[a",
    "\x1b[b",
    "\x1b[c",
    "\x1b]a\x07",
    "\x1b]ab\x07",
    "\x1b]bc\x07",
    "\x1bb",
    "\x1b",
)
_FUZZ_SECRETS = ("aaaa", "aaaaa", "abab", "aaba", "abaab", "ababa", "abcab", "abacaba", "abcd")


class TestOverlappingMatches:
    """Security review of the periodic-secret bound: a backward scan that stops at
    the previous span's end must still return a start covering the new match."""

    @pytest.mark.parametrize(
        "secret, text",
        [
            ("aaaa", "a\x07aaaaa"),  # periodic, overlapping, mostly one kept run
            ("aaaa", "aaa\x07aaa\x07aaa"),  # periodic, overlapping across removed tokens
            ("aaaa", "aaaa\x07aaaa"),  # abutting at the limit
            ("abab", "a\x07babab"),  # self-overlapping
            ("abab", "ab\x1b]ab\x07ab"),  # overlap through an OSC body
            ("abcab", "a\x07bcabcab"),  # border "ab"
            ("abcab", "ab\x07cab\x07ab\x07cab"),  # abutting, separated by a removed token
            ("abacaba", "a\x07bacabacaba"),
            ("abcd", "ab\x07cdab\x07cd"),  # no self-overlap: two disjoint matches
        ],
    )
    def test_spans_cover_every_match(self, secret: str, text: str) -> None:
        from gitbit import redact as r

        spans = r._interleaved_spans(text, r._tokens(text), r._Secret.of(secret))
        reference = _reference_spans(text, secret)
        assert reference, "the text must contain the secret"
        assert _covered(reference) <= _covered(spans), (spans, reference)

    def test_shortcut_never_starts_after_the_true_start(self) -> None:
        """Whatever the previous span says, the returned start is at or before
        the match's own latest start (here a fake previous span starting
        inside the match: the old code returned its start, 3, leaving 1-2
        unmasked)."""
        from gitbit import redact as r

        text, secret = "aaaaa", r._Secret.of("aaaa")
        tokens = r._tokens(text)
        start = r._span_start(text, tokens, 0, 5, secret, [(3, 4)], epoch=0)
        assert start <= 1

    def test_seeded_fuzz_spans_cover_every_match(self) -> None:
        from gitbit import redact as r

        rng = random.Random(20261125)
        cases = 0
        for _ in range(4000):
            secret = rng.choice(_FUZZ_SECRETS)
            text = "".join(rng.choice(_FUZZ_PIECES) for _ in range(rng.randint(1, 30)))
            spans = r._interleaved_spans(text, r._tokens(text), r._Secret.of(secret))
            reference = _reference_spans(text, secret)
            assert _covered(reference) <= _covered(spans), (secret, text)
            cases += bool(reference)
        assert cases > 500  # most cases really contain the secret

    def test_seeded_fuzz_shortcut_bound(self) -> None:
        """With an arbitrary previous span ending inside the match and any valid
        epoch, the returned span and the previous one together cover the match
        (its own latest start, removed tokens before it included)."""
        from gitbit import redact as r

        rng = random.Random(7)
        checked = 0
        for _ in range(3000):
            value = rng.choice(_FUZZ_SECRETS)
            secret = r._Secret.of(value)
            text = "".join(rng.choice(_FUZZ_PIECES) for _ in range(rng.randint(1, 30)))
            tokens = r._tokens(text)
            for start, end in _reference_spans(text, value):
                index = next(i for i, t in enumerate(tokens) if t[0] < end <= t[1])
                # A previous span as _interleaved_spans() makes them: it ends after a
                # removed token or at a kept character, starts at a kept character
                # or a token start, with the removed tokens before that taken.
                ends = [b for a, b, gone in tokens if gone] + [
                    p for a, b, gone in tokens if not gone for p in range(a + 1, b + 1)
                ]
                limit = rng.choice([p for p in ends if start <= p <= end])
                starts = [a for a, b, gone in tokens if gone] + [
                    p for a, b, gone in tokens if not gone for p in range(a, b)
                ]
                first = r._token_start(tokens, rng.choice([p for p in starts if p < limit]))
                fake = [(first, limit)]
                epoch = rng.randint(0, start)  # any lower bound the forward scan may hold
                got = r._span_start(text, tokens, index, end, secret, fake, epoch=epoch)
                covered = set(range(got, end)) | set(range(*fake[0]))
                assert set(range(start, end)) <= covered, (
                    value,
                    text,
                    start,
                    end,
                    fake,
                    epoch,
                    got,
                )
                checked += 1
        assert checked > 500

    @pytest.mark.parametrize("seed", range(3))
    def test_seeded_fuzz_no_secret_run_survives_clean(
        self, monkeypatch: pytest.MonkeyPatch, seed: int
    ) -> None:
        from gitbit import redact as r

        rng = random.Random(seed)
        for _ in range(400):
            monkeypatch.setattr(r, "_secrets", {})
            secret = "".join(rng.choice("abc") for _ in range(rng.randint(8, 24)))
            if rng.random() < 0.3:
                secret = (secret[: rng.randint(1, 3)] * 24)[: len(secret)]  # periodic
            register_secret(secret)
            pieces = [secret[i : i + rng.randint(1, 4)] for i in range(0, len(secret), 3)]
            noise = list(_FUZZ_PIECES) + pieces
            text = "".join(rng.choice(noise) for _ in range(rng.randint(5, 60)))
            text += "".join(c + rng.choice(("", "\x07", "\x1b[")) for c in secret)
            result = clean(text)
            assert longest_secret_run(result, secret) < fragment_len(secret), (secret, text)
