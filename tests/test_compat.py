"""Tests for gitbit.compat (GitLab export/import version rule)."""

from __future__ import annotations

import pytest

from gitbit.compat import check_compatibility, minor_distance
from gitbit.gitlab_api import Version


def v(text: str) -> Version:
    return Version.parse(text)


class TestMinorDistance:
    @pytest.mark.parametrize(
        "src, dst, expected",
        [
            ("13.0", "13.0", 0),
            ("12.10", "13.0", 1),  # GitLab docs example: 13.0 accepts 12.10
            ("12.9", "13.0", 2),  # GitLab docs example: 13.0 accepts 12.9
            ("12.10", "13.1", 2),  # GitLab docs example: 13.1 accepts 12.10
            ("13.12", "14.1", 2),
            ("14.10", "16.0", 13),
            ("16.0", "15.11", -1),
        ],
    )
    def test_distance(self, src: str, dst: str, expected: int) -> None:
        assert minor_distance(v(src), v(dst)) == expected

    def test_unknown_major_series(self) -> None:
        assert minor_distance(v("7.14"), v("8.1")) is None
        assert minor_distance(v("19.1"), v("20.0")) is None


class TestCheckCompatibility:
    @pytest.mark.parametrize(
        "src, dst",
        [
            ("16.8.1", "16.8.1"),
            ("16.8.1", "16.10.0"),
            ("12.9.0", "13.0.0"),
        ],
    )
    def test_compatible(self, src: str, dst: str) -> None:
        assert check_compatibility(v(src), v(dst)) is None

    def test_patch_versions_do_not_matter(self) -> None:
        assert check_compatibility(v("16.8.9"), v("16.10.0")) is None

    def test_destination_older(self) -> None:
        assert "older" in check_compatibility(v("16.8.0"), v("16.7.0"))

    def test_too_far_apart(self) -> None:
        reason = check_compatibility(v("13.12.15"), v("17.5.0"))
        assert "minor versions ahead" in reason
        assert "upgrade path" in reason

    def test_three_minors_rejected(self) -> None:
        assert check_compatibility(v("12.8.0"), v("13.0.0")) is not None

    def test_unknown_series_fails_closed(self) -> None:
        assert "refusing to guess" in check_compatibility(v("19.11.0"), v("20.0.0"))
