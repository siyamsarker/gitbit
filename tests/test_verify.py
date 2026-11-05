"""Tests for gitbit.verify."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gitbit.verify import (
    Check,
    VerifyReport,
    api_checks,
    compare_refs,
    fsck_check,
    is_excluded,
    write_report,
)
from tests.fake_gitlab import FakeGitLab

EXCLUDE = ["refs/merge-requests/*", "refs/keep-around/*", "refs/exact"]


class TestRefs:
    @pytest.mark.parametrize(
        "ref, excluded",
        [
            ("refs/merge-requests/1/head", True),
            ("refs/keep-around/abc", True),
            ("refs/exact", True),
            ("refs/exactly", False),
            ("refs/heads/main", False),
        ],
    )
    def test_is_excluded(self, ref: str, excluded: bool) -> None:
        assert is_excluded(ref, EXCLUDE) is excluded

    def test_identical(self) -> None:
        check = compare_refs("repo", {"refs/heads/a": "1"}, {"refs/heads/a": "1"}, EXCLUDE)
        assert check.ok and check.detail == "1 refs identical"

    def test_excluded_namespaces_ignored(self) -> None:
        check = compare_refs(
            "repo",
            {"refs/heads/a": "1", "refs/merge-requests/1/head": "x"},
            {"refs/heads/a": "1", "refs/keep-around/y": "y"},
            EXCLUDE,
        )
        assert check.ok

    def test_reports_missing_extra_and_different(self) -> None:
        src = {f"refs/heads/b{i}": "1" for i in range(12)} | {"refs/tags/t": "1"}
        dst = {"refs/tags/t": "2", "refs/heads/stray": "1"}
        check = compare_refs("repo", src, dst, EXCLUDE)
        assert not check.ok
        assert "12 missing" in check.detail and " …" in check.detail
        assert "1 extra: refs/heads/stray" in check.detail
        assert "1 different: refs/tags/t" in check.detail


class TestApiChecks:
    def _pair(self) -> tuple[FakeGitLab, FakeGitLab, dict, dict]:
        src, dst = FakeGitLab(), FakeGitLab()
        sp = src.add_project("g/a", description="d", statistics={"lfs_objects_size": 10})
        dp = dst.add_project("g/a", description="d", statistics={"lfs_objects_size": 10})
        for gl, p in ((src, sp), (dst, dp)):
            gl.set(p, "issues", [{}, {}])
            gl.set(p, "merge_requests", [{}])
            gl.set(p, "releases", [])
            gl.set(p, "snippets", [])
            gl.set(p, "wikis", [{"slug": "home"}])
            gl.set(p, "labels", [{"name": "bug"}])
            gl.set(p, "milestones", [{"title": "m1"}])
        return src, dst, sp, dp

    def test_all_equal(self) -> None:
        src, dst, sp, dp = self._pair()
        checks = api_checks(src, dst, sp, dp)  # type: ignore[arg-type]
        assert all(c.ok for c in checks), [c for c in checks if not c.ok]
        assert {c.name for c in checks} >= {
            "default_branch",
            "name",
            "description",
            "visibility",
            "archived",
            "issues",
            "merge_requests",
            "releases",
            "snippets",
            "wiki_pages",
            "labels",
            "milestones",
            "lfs_storage",
        }

    def test_mismatches_detected(self) -> None:
        src, dst, sp, dp = self._pair()
        dp.update(default_branch="master", visibility="internal")
        dp["statistics"] = {"lfs_objects_size": 3}
        dst.set(dp, "issues", [{}])
        dst.set(dp, "labels", [])
        dst.set(dp, "wikis", None)  # wiki disabled on destination
        checks = {c.name: c for c in api_checks(src, dst, sp, dp)}  # type: ignore[arg-type]
        assert not checks["default_branch"].ok and checks["default_branch"].severity == "error"
        assert not checks["visibility"].ok and checks["visibility"].severity == "warning"
        assert checks["issues"].detail == "source 2, destination 1"
        assert checks["labels"].detail == "1 missing: bug"
        assert checks["wiki_pages"].detail == "source 1, destination None"
        assert not checks["lfs_storage"].ok and checks["lfs_storage"].severity == "warning"

    def test_unavailable_endpoints(self) -> None:
        src, dst, sp, dp = self._pair()
        for gl, p in ((src, sp), (dst, dp)):
            for r in ("releases", "wikis", "labels", "milestones"):
                gl.data[p["id"]].pop(r)
        sp["statistics"] = {}
        checks = {c.name: c for c in api_checks(src, dst, sp, dp)}  # type: ignore[arg-type]
        assert checks["releases"].ok and "not available" in checks["releases"].detail
        assert checks["labels"].ok
        assert "lfs_storage" not in checks

    def test_label_listing_404_counts_as_empty(self) -> None:
        src, dst, sp, dp = self._pair()
        from gitbit.exceptions import GitLabAPIError

        def not_found(path, params=None):
            raise GitLabAPIError("HTTP 404", status=404)

        dst.paginate = not_found  # type: ignore[method-assign]
        checks = {c.name: c for c in api_checks(src, dst, sp, dp)}  # type: ignore[arg-type]
        assert checks["labels"].detail == "1 missing: bug"

    def test_label_listing_errors_other_than_404_propagate(self) -> None:
        src, dst, sp, dp = self._pair()

        def boom(path, params=None):
            from gitbit.exceptions import GitLabAPIError

            raise GitLabAPIError("HTTP 500", status=500)

        src.paginate = boom  # type: ignore[method-assign]
        from gitbit.exceptions import GitLabAPIError

        with pytest.raises(GitLabAPIError):
            api_checks(src, dst, sp, dp)  # type: ignore[arg-type]


class TestReport:
    def test_ok_and_summary(self) -> None:
        r = VerifyReport(
            "p",
            "g/p",
            "g/p",
            [
                Check("a", True),
                Check("b", False, "x", severity="warning"),
            ],
        )
        assert r.ok
        assert r.summary() == "1/2 checks passed; warnings: b"
        r.checks.append(Check("c", False, "boom"))
        assert not r.ok
        assert "FAILED: c (boom)" in r.summary()

    def test_write_report(self, tmp_path: Path) -> None:
        path = tmp_path / "out" / "r.json"
        write_report([VerifyReport("p", "g/p", "g/p", [Check("a", True)])], str(path))
        data = json.loads(path.read_text())
        assert data["ok"] is True and data["projects"][0]["ok"] is True
        assert oct(path.stat().st_mode & 0o777) == "0o600"


class TestFsckCheck:
    def test_absent_mirror(self, tmp_path: Path) -> None:
        assert fsck_check(str(tmp_path / "nope"), timeout=10) is None

    def test_ok_and_failure(self, tmp_path: Path, mocker) -> None:
        mocker.patch("gitbit.verify.git_ops.fsck_mirror")
        assert fsck_check(str(tmp_path), timeout=10).ok
        from gitbit.exceptions import GitOperationError

        mocker.patch(
            "gitbit.verify.git_ops.fsck_mirror",
            side_effect=GitOperationError("error: object corrupt\nmore"),
        )
        check = fsck_check(str(tmp_path), timeout=10)
        assert not check.ok and check.detail == "error: object corrupt"
