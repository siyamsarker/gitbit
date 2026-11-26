"""Tests for gitbit.verify."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from gitbit.exceptions import UnsafePathError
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


class TestSanitisedDetails:
    def test_check_name_and_detail_are_sanitised(self) -> None:
        """S10(b): details embed server data (titles, values, git output)."""
        from gitbit.verify import Check
        from tests.test_redact import PAYLOAD, assert_clean

        check = Check(f"labels{PAYLOAD}", False, f"1 missing: {PAYLOAD}")
        assert (check.name, check.detail) == ("labelslinkred", "1 missing: linkred")
        report = VerifyReport("p", "g/a", "g/a", [check])
        assert_clean(report.summary())

    def test_secrets_never_reach_a_report(self, tmp_path: Path) -> None:
        """A registered token, split with control sequences or not, is masked in reports."""
        from gitbit.redact import register_secret
        from tests.test_redact import SPLIT_TOKEN, SPLITS, assert_no_token

        register_secret(SPLIT_TOKEN)
        checks = [Check(f"c{s}", False, f"detail {s} {SPLIT_TOKEN}") for s in SPLITS]
        report = VerifyReport("p", "g/a", "g/a", checks)
        for check in checks:
            assert_no_token(check.name)
            assert_no_token(check.detail)
        assert_no_token(report.summary())
        reports = tmp_path / "reports"
        reports.mkdir(mode=0o700)
        write_report([report], str(reports / "r.json"))
        assert SPLIT_TOKEN not in (reports / "r.json").read_text()

    def test_api_check_with_hostile_titles(self) -> None:
        from tests.test_redact import PAYLOAD, assert_clean

        src, dst = FakeGitLab(), FakeGitLab()
        sp = src.add_project("g/a", description=f"d{PAYLOAD}")
        dp = dst.add_project("g/a", description="d")
        src.set(sp, "labels", [{"name": f"bug{PAYLOAD}"}])
        dst.set(dp, "labels", [])
        checks = api_checks(src, dst, sp, dp)  # type: ignore[arg-type]
        for check in checks:
            assert_clean(check.detail)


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

    def test_write_report_new_directories_owner_only(self, tmp_path: Path) -> None:
        path = tmp_path / "work" / "reports" / "r.json"
        old = os.umask(0o022)
        try:
            write_report([VerifyReport("p", "g/p", "g/p")], str(path))
        finally:
            os.umask(old)
        assert oct(path.parent.stat().st_mode & 0o777) == "0o700"
        assert oct(path.parent.parent.stat().st_mode & 0o777) == "0o700"
        assert oct(path.stat().st_mode & 0o777) == "0o600"
        assert [p.name for p in path.parent.iterdir()] == ["r.json"]  # no temp file left

    def test_write_report_follows_own_link_but_refuses_shared_parent(self, tmp_path: Path) -> None:
        # The directory is resolved once (trusted links only) and must be private.
        real = tmp_path / "real"
        real.mkdir()
        (tmp_path / "via-link").symlink_to(real, target_is_directory=True)
        write_report([VerifyReport("p", "g/p", "g/p")], str(tmp_path / "via-link" / "r.json"))
        assert json.loads((real / "r.json").read_text())["ok"] is True
        shared = tmp_path / "shared"
        shared.mkdir()
        shared.chmod(0o1777)
        with pytest.raises(UnsafePathError, match="group/world-writable"):
            write_report([VerifyReport("p", "g/p", "g/p")], str(shared / "r.json"))
        assert list(shared.iterdir()) == []

    def test_write_report_resolves_dot_dot_physically(self, tmp_path: Path) -> None:
        (tmp_path / "a" / "lk-target").mkdir(parents=True)
        (tmp_path / "b").mkdir()
        (tmp_path / "b" / "lk").symlink_to(tmp_path / "a" / "lk-target")
        write_report(
            [VerifyReport("p", "g/p", "g/p")], str(tmp_path / "b" / "lk" / ".." / "r.json")
        )
        assert (tmp_path / "a" / "r.json").is_file()
        assert not (tmp_path / "b" / "r.json").exists()

    def test_write_report_refuses_symlink_and_leaves_target(self, tmp_path: Path) -> None:
        victim = tmp_path / "victim.txt"
        victim.write_text("original")
        path = tmp_path / "r.json"
        path.symlink_to(victim)
        with pytest.raises(UnsafePathError, match="symbolic link"):
            write_report([VerifyReport("p", "g/p", "g/p")], str(path))
        assert victim.read_text() == "original"
        assert path.is_symlink()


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


class TestPrecreatedName:
    def test_name_mismatch_is_a_warning_only_for_a_precreated_destination(self) -> None:
        src, dst = FakeGitLab(), FakeGitLab()
        sp = src.add_project("g/a", name="App")
        dp = dst.add_project("g/a", name="Renamed")
        created = {c.name: c for c in api_checks(src, dst, sp, dp)}  # type: ignore[arg-type]
        assert not created["name"].ok and created["name"].severity == "error"
        precreated = {
            c.name: c
            for c in api_checks(src, dst, sp, dp, dest_precreated=True)  # type: ignore[arg-type]
        }
        name = precreated["name"]
        assert not name.ok and name.severity == "warning"
        assert "GitLab kept its name" in name.detail
        same = api_checks(src, dst, sp, dict(dp, name="App"), dest_precreated=True)  # type: ignore
        assert next(c for c in same if c.name == "name").ok


class TestGroupLabels:
    def test_parent_group_labels_on_the_source_are_ignored(self) -> None:
        """Lab (18.11 and 19.4): GET /projects/:id/labels?include_ancestor_groups=false
        still lists the parent group's labels (is_project_label false). Group
        labels are not part of a project export, so they are not compared."""
        src, dst = FakeGitLab(), FakeGitLab()
        sp = src.add_project("g/a")
        dp = dst.add_project("g/a")
        src.set(
            sp,
            "labels",
            [
                {"name": "bug", "is_project_label": True},
                {"name": "group-wide", "is_project_label": False},
                {"name": "legacy"},  # servers without the field: a project label
            ],
        )
        dst.set(dp, "labels", [{"name": "bug"}, {"name": "legacy"}])
        labels = next(c for c in api_checks(src, dst, sp, dp) if c.name == "labels")  # type: ignore
        assert labels.ok and labels.detail == "all 2 present"
        dst.set(dp, "labels", [{"name": "bug"}])
        labels = next(c for c in api_checks(src, dst, sp, dp) if c.name == "labels")  # type: ignore
        assert not labels.ok and labels.detail == "1 missing: legacy"


class TestAttributesNotExported:
    def test_topics_and_ci_config_path_are_warnings(self) -> None:
        src, dst = FakeGitLab(), FakeGitLab()
        sp = src.add_project("g/a", topics=["b", "a"], ci_config_path="ci/x.yml")
        dp = dst.add_project("g/a", topics=[], ci_config_path=None)
        checks = {c.name: c for c in api_checks(src, dst, sp, dp)}  # type: ignore[arg-type]
        for name in ("topics", "ci_config_path"):
            assert not checks[name].ok and checks[name].severity == "warning"
            assert "not in GitLab's export" in checks[name].detail
        assert "['a', 'b']" in checks["topics"].detail
        dp.update(topics=["a", "b"], ci_config_path="ci/x.yml")
        checks = {c.name: c for c in api_checks(src, dst, sp, dp)}  # type: ignore[arg-type]
        assert checks["topics"].ok and checks["ci_config_path"].ok

    def test_unset_on_both_sides_passes(self) -> None:
        src, dst = FakeGitLab(), FakeGitLab()
        sp, dp = src.add_project("g/a"), dst.add_project("g/a", ci_config_path="")
        checks = {c.name: c for c in api_checks(src, dst, sp, dp)}  # type: ignore[arg-type]
        assert checks["topics"].ok and checks["ci_config_path"].ok
        sp["tag_list"] = ["old"]  # GitLab < 14.0 calls them tag_list
        checks = {c.name: c for c in api_checks(src, dst, sp, dp)}  # type: ignore[arg-type]
        assert not checks["topics"].ok
