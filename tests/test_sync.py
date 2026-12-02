"""Tests for gitbit.sync."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from gitbit.config import AuthConfig, RepoConfig
from gitbit.exceptions import GitOperationError
from gitbit.sync import (
    RepoResult,
    export_repo,
    get_repo_status,
    import_repo,
    print_summary,
    run_parallel,
    sync_repo,
)


@pytest.fixture(autouse=True)
def _fake_mirrors_pass(mocker) -> None:
    """The mirrors in these tests are plain directories; the real check_mirror and
    uses_lfs are proven in tests/test_git_integration.py."""
    mocker.patch("gitbit.sync.git_ops.check_mirror")
    mocker.patch("gitbit.sync.git_ops.uses_lfs", return_value=False)


def _make_repo(name: str = "TestRepo", lfs: bool = False) -> RepoConfig:
    return RepoConfig(
        name=name,
        source="git@github.com:org/test.git",
        dest="git@backup.example.com:mirrors/test.git",
        lfs=lfs,
    )


# ---------------------------------------------------------------------------
# import_repo
# ---------------------------------------------------------------------------


class TestImportRepo:
    @pytest.fixture(autouse=True)
    def _no_lfs_scan(self, mocker) -> None:
        # The mirrors in these tests are fake directories; skip the real scan.
        self.uses_lfs = mocker.patch("gitbit.sync.git_ops.uses_lfs", return_value=False)

    def test_lfs_usage_with_lfs_false_fails(self, mocker, tmp_path: Path) -> None:
        mocker.patch("gitbit.sync.git_ops.clone_mirror")
        self.uses_lfs.return_value = True
        result = import_repo(_make_repo(), str(tmp_path), timeout=60, dry_run=False)
        assert result.success is False
        assert "lfs" in result.message.lower()

    def test_uses_source_auth_and_clean_url(self, mocker, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("SRC_TOKEN", "glpat-source-only")
        monkeypatch.setenv("DST_TOKEN", "glpat-dest-only")
        mock_clone = mocker.patch("gitbit.sync.git_ops.clone_mirror")
        repo = RepoConfig(
            name="R",
            source="https://old.example.com/g/p.git",
            dest="https://new/g/p.git",
            source_auth=AuthConfig(type="https", token_env="SRC_TOKEN"),
            dest_auth=AuthConfig(type="https", token_env="DST_TOKEN"),
        )
        assert import_repo(repo, str(tmp_path), timeout=60, dry_run=False).success
        args, kwargs = mock_clone.call_args
        assert args[0] == "https://old.example.com/g/p.git"  # no token in URL
        assert kwargs["env"]["GITBIT_GIT_TOKEN"] == "glpat-source-only"

    def test_git_env_is_allowlisted(self, mocker, tmp_path: Path, monkeypatch) -> None:
        """S7: the clone/fetch env holds only allowlisted variables and this side's token."""
        monkeypatch.setenv("SRC_TOKEN", "glpat-source-only")
        monkeypatch.setenv("LC_DST_TOKEN", "glpat-dest-only")  # allowlisted prefix, still dropped
        monkeypatch.setenv("UNRELATED_TOKEN", "glpat-unrelated")
        monkeypatch.setenv("GIT_SSL_NO_VERIFY", "1")
        monkeypatch.setenv("GIT_ASKPASS", "/bin/echo")
        monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
        monkeypatch.setenv("PATH", "/usr/bin:/bin")
        mock_clone = mocker.patch("gitbit.sync.git_ops.clone_mirror")
        mock_push = mocker.patch("gitbit.sync.git_ops.push_mirror")
        repo = RepoConfig(
            name="R",
            source="https://old.example.com/g/p.git",
            dest="https://new.example.com/g/p.git",
            source_auth=AuthConfig(type="https", token_env="SRC_TOKEN"),
            dest_auth=AuthConfig(type="https", token_env="LC_DST_TOKEN"),
        )
        assert sync_repo(repo, str(tmp_path), timeout=60, dry_run=True).success
        src_env = mock_clone.call_args.kwargs["env"]
        dst_env = mock_push.call_args.kwargs["env"]
        for env, token, other, host in (
            (src_env, "glpat-source-only", "glpat-dest-only", "old.example.com"),
            (dst_env, "glpat-dest-only", "glpat-source-only", "new.example.com"),
        ):
            assert env["GITBIT_GIT_TOKEN"] == token
            assert env["GITBIT_GIT_HOST"] == host  # helper scoped to this side's remote
            assert other not in env.values()
            assert "glpat-unrelated" not in env.values()
            for name in ("GIT_SSL_NO_VERIFY", "GIT_ASKPASS", "SRC_TOKEN", "LC_DST_TOKEN"):
                assert name not in env
            assert env["PATH"] == "/usr/bin:/bin"
            assert env["HOME"] == os.environ["HOME"]
            assert env["SSH_AUTH_SOCK"] == "/tmp/agent.sock"
            pairs = [
                (env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"])
                for i in range(int(env["GIT_CONFIG_COUNT"]))
            ]
            assert ("http.sslVerify", "true") in pairs

    def test_git_follow_redirects_reaches_both_sides(self, mocker, tmp_path: Path) -> None:
        clone = mocker.patch("gitbit.sync.git_ops.clone_mirror")
        push = mocker.patch("gitbit.sync.git_ops.push_mirror")
        for follow, value in ((False, "false"), (True, "initial")):
            assert sync_repo(
                _make_repo(), str(tmp_path), timeout=60, dry_run=True, git_follow_redirects=follow
            ).success
            for mock in (clone, push):
                env = mock.call_args.kwargs["env"]
                pairs = [
                    (env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"])
                    for i in range(int(env["GIT_CONFIG_COUNT"]))
                ]
                assert ("http.followRedirects", value) in pairs

    def test_missing_token_returns_failure_result(
        self, mocker, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.delenv("NOPE_TOKEN", raising=False)
        mocker.patch("gitbit.sync.git_ops.clone_mirror")
        repo = _make_repo().model_copy(
            update={
                "source": "https://gitlab.example.com/org/test.git",
                "auth": AuthConfig(type="https", token_env="NOPE_TOKEN"),
            }
        )
        result = import_repo(repo, str(tmp_path), timeout=60, dry_run=False)
        assert result.success is False
        assert "NOPE_TOKEN" in result.message

    def test_https_auth_with_ssh_url_needs_no_token(
        self, mocker, tmp_path: Path, monkeypatch
    ) -> None:
        # The helper is only ever scoped to an https:// remote, so an ssh URL
        # with https auth gets no token (and does not need one).
        monkeypatch.delenv("NOPE_TOKEN", raising=False)
        clone = mocker.patch("gitbit.sync.git_ops.clone_mirror")
        repo = _make_repo().model_copy(
            update={"auth": AuthConfig(type="https", token_env="NOPE_TOKEN")}
        )
        assert import_repo(repo, str(tmp_path), timeout=60, dry_run=False).success
        assert "GITBIT_GIT_TOKEN" not in clone.call_args.kwargs["env"]

    def test_clones_when_local_dir_missing(self, mocker, tmp_path: Path) -> None:
        mock_clone = mocker.patch("gitbit.sync.git_ops.clone_mirror")
        mock_fetch = mocker.patch("gitbit.sync.git_ops.fetch_mirror")
        repo = _make_repo()
        result = import_repo(repo, str(tmp_path), timeout=60, dry_run=False)
        mock_clone.assert_called_once()
        mock_fetch.assert_not_called()
        assert result.success is True
        assert result.name == "TestRepo"

    def test_new_mirrors_dir_is_owner_only(self, mocker, tmp_path: Path) -> None:
        mocker.patch("gitbit.sync.git_ops.clone_mirror")
        mirrors = tmp_path / "a" / "mirrors"
        old = os.umask(0o022)
        try:
            assert import_repo(_make_repo(), str(mirrors), timeout=60, dry_run=False).success
        finally:
            os.umask(old)
        assert oct(mirrors.stat().st_mode & 0o777) == "0o700"
        assert oct(mirrors.parent.stat().st_mode & 0o777) == "0o700"

    @pytest.mark.parametrize("problem", ["symlink", "world-writable"])
    def test_unsafe_mirrors_dir_fails_before_any_git(
        self, mocker, tmp_path: Path, problem: str
    ) -> None:
        clone = mocker.patch("gitbit.sync.git_ops.clone_mirror")
        outside = tmp_path / "outside"
        outside.mkdir()
        mirrors = tmp_path / "mirrors"
        if problem == "symlink":
            mirrors.symlink_to(outside, target_is_directory=True)
        else:
            mirrors.mkdir()
            mirrors.chmod(0o777)
        result = import_repo(_make_repo(), str(mirrors), timeout=60, dry_run=False)
        assert not result.success
        assert ("symbolic link" if problem == "symlink" else "chmod go-w") in result.message
        clone.assert_not_called()
        assert list(outside.iterdir()) == []

    def test_fetches_when_local_dir_exists(self, mocker, tmp_path: Path) -> None:
        mock_clone = mocker.patch("gitbit.sync.git_ops.clone_mirror")
        mock_fetch = mocker.patch("gitbit.sync.git_ops.fetch_mirror")
        # Create the mirror directory so it appears to exist
        local_dir = tmp_path / "TestRepo"
        local_dir.mkdir()
        repo = _make_repo()
        result = import_repo(repo, str(tmp_path), timeout=60, dry_run=False)
        mock_fetch.assert_called_once()
        mock_clone.assert_not_called()
        assert result.success is True

    def test_lfs_fetch_called_when_lfs_true(self, mocker, tmp_path: Path) -> None:
        mocker.patch("gitbit.sync.git_ops.clone_mirror")
        mock_lfs = mocker.patch("gitbit.sync.git_ops.lfs_fetch_all")
        repo = _make_repo(lfs=True)
        result = import_repo(repo, str(tmp_path), timeout=60, dry_run=False)
        mock_lfs.assert_called_once()
        assert result.success is True

    def test_lfs_fetch_not_called_when_lfs_false(self, mocker, tmp_path: Path) -> None:
        mocker.patch("gitbit.sync.git_ops.clone_mirror")
        mock_lfs = mocker.patch("gitbit.sync.git_ops.lfs_fetch_all")
        repo = _make_repo(lfs=False)
        import_repo(repo, str(tmp_path), timeout=60, dry_run=False)
        mock_lfs.assert_not_called()

    def test_git_operation_error_returns_failure_result(self, mocker, tmp_path: Path) -> None:
        mocker.patch(
            "gitbit.sync.git_ops.clone_mirror",
            side_effect=GitOperationError("clone failed"),
        )
        repo = _make_repo()
        result = import_repo(repo, str(tmp_path), timeout=60, dry_run=False)
        assert result.success is False
        assert "clone failed" in result.message

    def test_dry_run_still_returns_success(self, mocker, tmp_path: Path) -> None:
        mock_clone = mocker.patch("gitbit.sync.git_ops.clone_mirror")
        repo = _make_repo()
        result = import_repo(repo, str(tmp_path), timeout=60, dry_run=True)
        mock_clone.assert_called_once()
        assert result.success is True


# ---------------------------------------------------------------------------
# export_repo
# ---------------------------------------------------------------------------


class TestExportRepo:
    def test_push_called_when_local_dir_exists(self, mocker, tmp_path: Path) -> None:
        local_dir = tmp_path / "TestRepo"
        local_dir.mkdir()
        mock_push = mocker.patch("gitbit.sync.git_ops.push_mirror")
        repo = _make_repo()
        result = export_repo(repo, str(tmp_path), timeout=60, dry_run=False)
        mock_push.assert_called_once()
        assert result.success is True

    def test_returns_failure_when_local_dir_missing(self, tmp_path: Path) -> None:
        repo = _make_repo()
        result = export_repo(repo, str(tmp_path), timeout=60, dry_run=False)
        assert result.success is False
        assert "not found" in result.message.lower() or "import-all" in result.message

    def test_dry_run_skips_existence_check(self, mocker, tmp_path: Path) -> None:
        # local_dir does NOT exist but dry_run=True — should still proceed
        mock_push = mocker.patch("gitbit.sync.git_ops.push_mirror")
        repo = _make_repo()
        result = export_repo(repo, str(tmp_path), timeout=60, dry_run=True)
        mock_push.assert_called_once()
        assert result.success is True

    def test_lfs_push_called_when_lfs_true(self, mocker, tmp_path: Path) -> None:
        local_dir = tmp_path / "LFSRepo"
        local_dir.mkdir()
        mocker.patch("gitbit.sync.git_ops.push_mirror")
        mock_lfs = mocker.patch("gitbit.sync.git_ops.lfs_push_all")
        repo = _make_repo(name="LFSRepo", lfs=True)
        result = export_repo(repo, str(tmp_path), timeout=60, dry_run=False)
        mock_lfs.assert_called_once()
        assert result.success is True

    def test_lfs_pushed_before_refs(self, mocker, tmp_path: Path) -> None:
        (tmp_path / "LFSRepo").mkdir()
        order: list[str] = []
        mocker.patch(
            "gitbit.sync.git_ops.lfs_push_all", side_effect=lambda *a, **k: order.append("lfs")
        )
        mocker.patch(
            "gitbit.sync.git_ops.push_mirror", side_effect=lambda *a, **k: order.append("refs")
        )
        repo = _make_repo(name="LFSRepo", lfs=True)
        assert export_repo(repo, str(tmp_path), timeout=60, dry_run=False).success
        assert order == ["lfs", "refs"]

    def test_uses_dest_auth_and_exclude_refs(self, mocker, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("SRC_TOKEN", "glpat-source-only")
        monkeypatch.setenv("DST_TOKEN", "glpat-dest-only")
        (tmp_path / "R").mkdir()
        mock_push = mocker.patch("gitbit.sync.git_ops.push_mirror")
        repo = RepoConfig(
            name="R",
            source="https://old/g/p.git",
            dest="https://new.example.com/g/p.git",
            source_auth=AuthConfig(type="https", token_env="SRC_TOKEN"),
            dest_auth=AuthConfig(type="https", token_env="DST_TOKEN"),
        )
        result = export_repo(
            repo, str(tmp_path), timeout=60, dry_run=False, exclude_refs=["refs/x/*"]
        )
        assert result.success
        args, kwargs = mock_push.call_args
        assert args[1] == "https://new.example.com/g/p.git"
        assert kwargs["env"]["GITBIT_GIT_TOKEN"] == "glpat-dest-only"
        assert kwargs["exclude_refs"] == ["refs/x/*"]

    def test_lfs_push_not_called_when_lfs_false(self, mocker, tmp_path: Path) -> None:
        local_dir = tmp_path / "TestRepo"
        local_dir.mkdir()
        mocker.patch("gitbit.sync.git_ops.push_mirror")
        mock_lfs = mocker.patch("gitbit.sync.git_ops.lfs_push_all")
        repo = _make_repo(lfs=False)
        export_repo(repo, str(tmp_path), timeout=60, dry_run=False)
        mock_lfs.assert_not_called()

    def test_push_failure_returns_failure_result(self, mocker, tmp_path: Path) -> None:
        local_dir = tmp_path / "TestRepo"
        local_dir.mkdir()
        mocker.patch(
            "gitbit.sync.git_ops.push_mirror",
            side_effect=GitOperationError("push failed"),
        )
        repo = _make_repo()
        result = export_repo(repo, str(tmp_path), timeout=60, dry_run=False)
        assert result.success is False
        assert "push failed" in result.message


def _guard_error() -> Exception:
    """The DeletionGuardError git_ops raises, with its real message."""
    from gitbit import git_ops

    try:
        git_ops._refuse_deletions(
            [f"refs/heads/b{i}" for i in range(10)], 10, action="push to x", side="the", why=""
        )
    except Exception as e:  # noqa: BLE001 - returned for the test to raise
        return e
    raise AssertionError("the guard did not refuse")


class TestDeletionGuardResult:
    """Review (SEC1 round 1): migrate must tell a deletion-guard refusal from other
    failures to give its own advice; the mirroring commands keep git_ops's."""

    def test_fetch_and_push_refusals_are_marked(self, mocker, tmp_path: Path) -> None:
        (tmp_path / "TestRepo").mkdir()
        mocker.patch("gitbit.sync.git_ops.fetch_mirror", side_effect=_guard_error())
        result = import_repo(_make_repo(), str(tmp_path), timeout=60, dry_run=False)
        assert not result.success and result.deletion_guard
        assert result.message.endswith("re-run with --allow-deletions")
        mocker.patch("gitbit.sync.git_ops.push_mirror", side_effect=_guard_error())
        result = export_repo(_make_repo(), str(tmp_path), timeout=60, dry_run=False)
        assert not result.success and result.deletion_guard
        assert result.message.endswith("re-run with --allow-deletions")

    @pytest.mark.parametrize("step", ["fetch_mirror", "push_mirror"])
    def test_log_line_without_the_advice_for_migrate(
        self, mocker, tmp_path: Path, caplog, step: str
    ) -> None:
        """Review (SEC1 round 2): migrate's parity sync logged git_ops's
        're-run with --allow-deletions' (an option migrate does not have) before
        its own --force-overwrite advice."""
        (tmp_path / "TestRepo").mkdir()
        mocker.patch("gitbit.sync.git_ops.fetch_mirror")
        mocker.patch("gitbit.sync.git_ops.check_lfsconfig")
        mocker.patch(f"gitbit.sync.git_ops.{step}", side_effect=_guard_error())
        result = sync_repo(
            _make_repo(), str(tmp_path), timeout=60, dry_run=False, guard_advice=False
        )
        assert result.deletion_guard
        assert result.message.endswith("re-run with --allow-deletions")  # migrate strips it
        assert "refusing to push to x" in caplog.text
        assert "--allow-deletions" not in caplog.text
        caplog.clear()
        sync_repo(_make_repo(), str(tmp_path), timeout=60, dry_run=False)
        assert "re-run with --allow-deletions" in caplog.text  # the mirroring commands

    def test_other_failures_are_not_marked(self, mocker, tmp_path: Path) -> None:
        (tmp_path / "TestRepo").mkdir()
        mocker.patch("gitbit.sync.git_ops.push_mirror", side_effect=GitOperationError("p"))
        result = export_repo(_make_repo(), str(tmp_path), timeout=60, dry_run=False)
        assert not result.success and not result.deletion_guard


class TestStageNamesInTheLog:
    """Lab: a migration's parity push failure was logged as 'Export failed:'."""

    def test_default_names(self, mocker, tmp_path: Path, caplog) -> None:
        (tmp_path / "TestRepo").mkdir()
        mocker.patch("gitbit.sync.git_ops.push_mirror", side_effect=GitOperationError("x"))
        export_repo(_make_repo(), str(tmp_path), timeout=60, dry_run=False)
        assert "[TestRepo] Export failed: x" in caplog.text

    def test_given_names_for_fetch_and_push(self, mocker, tmp_path: Path, caplog) -> None:
        stages = ("Git parity fetch", "Git parity push")
        mocker.patch("gitbit.sync.git_ops.clone_mirror", side_effect=GitOperationError("f"))
        sync_repo(_make_repo(), str(tmp_path), timeout=60, dry_run=False, stage_names=stages)
        assert "[TestRepo] Git parity fetch failed: f" in caplog.text
        (tmp_path / "TestRepo").mkdir()
        mocker.patch("gitbit.sync.git_ops.fetch_mirror")
        mocker.patch("gitbit.sync.git_ops.uses_lfs", return_value=False)
        mocker.patch("gitbit.sync.git_ops.check_lfsconfig")
        mocker.patch("gitbit.sync.git_ops.push_mirror", side_effect=GitOperationError("p"))
        sync_repo(_make_repo(), str(tmp_path), timeout=60, dry_run=False, stage_names=stages)
        assert "[TestRepo] Git parity push failed: p" in caplog.text
        assert "Export failed" not in caplog.text and "Import failed" not in caplog.text


# ---------------------------------------------------------------------------
# sync_repo
# ---------------------------------------------------------------------------


class TestSyncRepo:
    def test_sync_calls_import_then_export(self, mocker, tmp_path: Path) -> None:
        mock_import = mocker.patch(
            "gitbit.sync.import_repo",
            return_value=RepoResult(name="R", success=True, message="import ok"),
        )
        mock_export = mocker.patch(
            "gitbit.sync.export_repo",
            return_value=RepoResult(name="R", success=True, message="export ok"),
        )
        repo = _make_repo()
        result = sync_repo(repo, str(tmp_path), timeout=60, dry_run=False)
        mock_import.assert_called_once()
        mock_export.assert_called_once()
        assert result.success is True

    def test_sync_short_circuits_on_import_failure(self, mocker, tmp_path: Path) -> None:
        mocker.patch(
            "gitbit.sync.import_repo",
            return_value=RepoResult(name="R", success=False, message="import failed"),
        )
        mock_export = mocker.patch("gitbit.sync.export_repo")
        repo = _make_repo()
        result = sync_repo(repo, str(tmp_path), timeout=60, dry_run=False)
        mock_export.assert_not_called()
        assert result.success is False
        assert "import failed" in result.message


# ---------------------------------------------------------------------------
# run_parallel
# ---------------------------------------------------------------------------


class TestLfsUsageCheckedOnce:
    """Review N1: sync_repo ran the git grep of uses_lfs in import and again in export,
    on the same unchanged mirror."""

    @pytest.fixture()
    def mirror(self, mocker, tmp_path: Path) -> Path:
        mocker.patch("gitbit.sync.git_ops.fetch_mirror")
        self.push = mocker.patch("gitbit.sync.git_ops.push_mirror")
        local_dir = tmp_path / "TestRepo"
        local_dir.mkdir()
        return local_dir

    def test_sync_repo_checks_it_once(self, mocker, mirror: Path) -> None:
        uses = mocker.patch("gitbit.sync.git_ops.uses_lfs", return_value=False)
        result = sync_repo(_make_repo(), str(mirror.parent), timeout=60, dry_run=False)
        assert result.success, result.message
        assert uses.call_count == 1
        self.push.assert_called_once()

    def test_export_alone_still_checks_and_refuses(self, mocker, mirror: Path) -> None:
        uses = mocker.patch("gitbit.sync.git_ops.uses_lfs", return_value=True)
        result = export_repo(_make_repo(), str(mirror.parent), timeout=60, dry_run=False)
        assert not result.success and "lfs=false" in result.message
        assert uses.call_count == 1
        self.push.assert_not_called()


class TestRunParallel:
    def test_runs_all_repos(self, mocker, tmp_path: Path) -> None:
        repos = [_make_repo(f"Repo{i}") for i in range(3)]

        def fake_op(repo, mirrors_dir, *, timeout, dry_run):
            return RepoResult(name=repo.name, success=True, message="ok")

        results = run_parallel(fake_op, repos, str(tmp_path), workers=2, timeout=60, dry_run=False)
        assert len(results) == 3
        assert all(r.success for r in results)

    def test_on_result_reports_each_finished_repo_from_the_calling_thread(
        self, tmp_path: Path
    ) -> None:
        """Audit M3: the CLI saves each result as it arrives (a crash then loses at most
        the running repos). The callback runs in the thread that called run_parallel,
        never concurrently, and not for repos that never started."""
        import threading

        from gitbit import cancel

        repos = [_make_repo(f"Repo{i}") for i in range(4)]
        seen: list = []

        def fake_op(repo, mirrors_dir, *, timeout, dry_run):
            if repo.name == "Repo1":
                cancel.request()  # Repo2 and Repo3 never start
            return RepoResult(name=repo.name, success=True, message="ok")

        def on_result(result: RepoResult) -> None:
            seen.append((result.name, threading.current_thread() is threading.main_thread()))

        results = run_parallel(
            fake_op,
            repos,
            str(tmp_path),
            workers=1,
            timeout=60,
            dry_run=False,
            on_result=on_result,
        )
        assert seen == [("Repo0", True), ("Repo1", True)]
        assert [r.name for r in results] == ["Repo0", "Repo1", "Repo2", "Repo3"]
        assert results[2].interrupted and results[3].interrupted

    def test_extra_kwargs_forwarded(self, tmp_path: Path) -> None:
        seen: list = []

        def fake_op(repo, mirrors_dir, *, timeout, dry_run, exclude_refs):
            seen.append(exclude_refs)
            return RepoResult(name=repo.name, success=True, message="ok")

        run_parallel(
            fake_op,
            [_make_repo()],
            str(tmp_path),
            workers=1,
            timeout=60,
            dry_run=False,
            extra_kwargs={"exclude_refs": ["refs/x/*"]},
        )
        assert seen == [["refs/x/*"]]

    def test_captures_unexpected_exceptions(self, tmp_path: Path) -> None:
        repos = [_make_repo("BadRepo")]

        def exploding_op(repo, mirrors_dir, *, timeout, dry_run):
            raise RuntimeError("unexpected boom")

        results = run_parallel(
            exploding_op, repos, str(tmp_path), workers=1, timeout=60, dry_run=False
        )
        assert len(results) == 1
        assert results[0].success is False
        assert "unexpected boom" in results[0].message

    def test_partial_failures_recorded(self, tmp_path: Path) -> None:
        repos = [_make_repo("Good"), _make_repo("Bad")]

        def mixed_op(repo, mirrors_dir, *, timeout, dry_run):
            if repo.name == "Bad":
                return RepoResult(name=repo.name, success=False, message="failed")
            return RepoResult(name=repo.name, success=True, message="ok")

        results = run_parallel(mixed_op, repos, str(tmp_path), workers=2, timeout=60, dry_run=False)
        assert len(results) == 2
        successes = [r for r in results if r.success]
        failures = [r for r in results if not r.success]
        assert len(successes) == 1
        assert len(failures) == 1


# ---------------------------------------------------------------------------
# print_summary
# ---------------------------------------------------------------------------


class TestPrintSummary:
    def test_logs_summary_without_raising(self, caplog) -> None:
        import logging

        results = [
            RepoResult(name="A", success=True, message="ok"),
            RepoResult(name="B", success=False, message="err"),
        ]
        with caplog.at_level(logging.INFO, logger="gitbit.sync"):
            print_summary(results)
        assert "1 succeeded" in caplog.text
        assert "1 failed" in caplog.text


# ---------------------------------------------------------------------------
# get_repo_status
# ---------------------------------------------------------------------------


class TestGetRepoStatus:
    def test_missing_mirror_returns_not_present(self, tmp_path: Path) -> None:
        repo = _make_repo("NoMirror")
        status = get_repo_status(repo, str(tmp_path))
        assert status.present is False
        assert status.name == "NoMirror"
        assert status.size_mb == 0.0
        assert status.last_modified is None

    def test_existing_mirror_returns_present(self, tmp_path: Path) -> None:
        mirror = tmp_path / "TestRepo"
        mirror.mkdir()
        (mirror / "HEAD").write_text("ref: refs/heads/main\n")
        repo = _make_repo("TestRepo")
        status = get_repo_status(repo, str(tmp_path))
        assert status.present is True
        assert status.size_mb > 0
        assert status.last_modified is not None

    def test_mirror_path_is_correct(self, tmp_path: Path) -> None:
        repo = _make_repo("MyRepo")
        status = get_repo_status(repo, str(tmp_path))
        assert status.mirror_path.endswith("MyRepo")

    def test_size_reflects_file_contents(self, tmp_path: Path) -> None:
        mirror = tmp_path / "SizedRepo"
        mirror.mkdir()
        (mirror / "packfile").write_bytes(b"x" * 500_000)
        repo = _make_repo("SizedRepo")
        status = get_repo_status(repo, str(tmp_path))
        assert status.size_mb == 0.5  # decimal MB (10**6 bytes)

    def test_dir_size_handles_oserror_gracefully(self, tmp_path: Path, mocker) -> None:
        from gitbit.sync import _dir_size_mb

        mirror = tmp_path / "ErrRepo"
        mirror.mkdir()
        (mirror / "HEAD").write_text("ref: refs/heads/main\n")
        mocker.patch("os.path.getsize", side_effect=OSError("gone"))
        size = _dir_size_mb(str(mirror))
        assert size == 0.0

    def test_dir_last_modified_handles_oserror_gracefully(self, tmp_path: Path, mocker) -> None:
        from gitbit.sync import _dir_last_modified

        mirror = tmp_path / "ErrRepo"
        mirror.mkdir()
        (mirror / "HEAD").write_text("ref: refs/heads/main\n")
        mocker.patch("os.path.getmtime", side_effect=OSError("gone"))
        result = _dir_last_modified(str(mirror))
        assert result is None


# ---------------------------------------------------------------------------
# run_parallel — fail_fast branch
# ---------------------------------------------------------------------------


class TestRunParallelFailFast:
    def test_fail_fast_marks_remaining_repos_skipped(self, tmp_path: Path) -> None:
        """fail_fast=True: repos that are still pending (not yet dequeued) when
        the first failure is processed must be cancelled and appear in results
        with 'skipped' in their message.

        Setup: workers=4, 7 repos.  A fails quickly.  B/C/D block permanently
        (keeping their 3 worker threads occupied so the 4th is the one that ran
        A).  E/F/G also block briefly — this ensures the worker thread freed by
        A can pick up E but F and G remain in the queue long enough for
        Future.cancel() to succeed on them.
        After run_parallel returns, both blocking events are released.
        """
        import threading
        import time as _t

        repos = [_make_repo(f"Repo{c}") for c in ["A", "B", "C", "D", "E", "F", "G"]]

        blockers_release = threading.Event()  # releases B, C, D
        efg_release = threading.Event()  # releases E, F, G

        def op(repo, mirrors_dir, *, env=None, timeout=300, dry_run=False):
            if repo.name == "RepoA":
                _t.sleep(0.05)
                return RepoResult(name="RepoA", success=False, message="clone failed")
            if repo.name in ("RepoB", "RepoC", "RepoD"):
                blockers_release.wait(timeout=10)
                return RepoResult(name=repo.name, success=True, message="ok")
            # RepoE/F/G: also block so the worker freed by A doesn't pick them
            # up before cancel() is called for F and G.
            efg_release.wait(timeout=10)
            return RepoResult(name=repo.name, success=True, message="ok")

        # Release the blocked workers shortly after fail-fast has triggered;
        # run_parallel must wait for them and record their real results.
        def release() -> None:
            efg_release.set()
            blockers_release.set()

        timer = threading.Timer(0.5, release)
        timer.start()
        results = run_parallel(
            op,
            repos,
            str(tmp_path),
            workers=4,
            timeout=60,
            dry_run=False,
            fail_fast=True,
        )
        timer.cancel()
        release()

        # Every repo is reported exactly once: nothing dropped, nothing doubled.
        assert sorted(r.name for r in results) == sorted(r.name for r in repos)
        # B, C and D were already running; their real results must be kept.
        for name in ("RepoB", "RepoC", "RepoD"):
            assert any(r.name == name and r.success for r in results)

        failed = [r for r in results if not r.success and "skipped" not in r.message]
        skipped = [r for r in results if "skipped" in r.message]

        # RepoA must be the failure that triggered fail-fast.
        assert len(failed) >= 1
        assert any(r.name == "RepoA" for r in failed)
        # At least some repos were skipped (F and G reliably are).
        assert len(skipped) >= 1
        assert all("RepoA" in r.message for r in skipped)

    def test_fail_fast_false_runs_all_repos(self, tmp_path: Path) -> None:
        """With fail_fast=False, all repos run even after a failure."""
        repos = [_make_repo(f"Repo{c}") for c in ["A", "B", "C"]]

        def first_fails(repo, mirrors_dir, *, env=None, timeout=300, dry_run=False):
            if repo.name == "RepoA":
                return RepoResult(name="RepoA", success=False, message="failed")
            return RepoResult(name=repo.name, success=True, message="ok")

        results = run_parallel(
            first_fails,
            repos,
            str(tmp_path),
            workers=1,
            timeout=60,
            dry_run=False,
            fail_fast=False,
        )
        assert len(results) == 3
        skipped = [r for r in results if "skipped" in r.message]
        assert len(skipped) == 0  # no skips when fail_fast=False


class TestRunParallelInterrupted:
    """Lab: with --parallel 1, Ctrl-C during project 1 still ran project 1 AND the
    queued project 2 to the end. After cancel.request() nothing new starts."""

    def test_nothing_starts_after_an_interruption(self, tmp_path: Path) -> None:
        import signal

        from gitbit import cancel
        from gitbit.exceptions import OperationCancelled

        started: list[str] = []

        def op(repo, mirrors_dir, *, timeout=300, dry_run=False):
            started.append(repo.name)
            cancel.request(signal.SIGINT)  # Ctrl-C while the first repo runs
            try:
                cancel.check("during the test step")
            except OperationCancelled as e:
                return RepoResult(repo.name, False, str(e), interrupted=True)
            return RepoResult(repo.name, True, "ok")  # pragma: no cover

        repos = [_make_repo(n) for n in ("RepoA", "RepoB", "RepoC")]
        results = run_parallel(op, repos, str(tmp_path), workers=1, timeout=60, dry_run=False)
        assert started == ["RepoA"]
        assert [r.name for r in results] == ["RepoA", "RepoB", "RepoC"]
        assert all(r.interrupted and not r.success for r in results)
        assert results[1].message == "interrupted (SIGINT) before it started"

    def test_workers_limit_what_is_in_flight(self, tmp_path: Path) -> None:
        import threading

        running, peak = [0], [0]
        lock = threading.Lock()

        def op(repo, mirrors_dir, *, timeout=300, dry_run=False):
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            import time as _t

            _t.sleep(0.02)
            with lock:
                running[0] -= 1
            return RepoResult(repo.name, True, "ok")

        repos = [_make_repo(f"Repo{i}") for i in range(8)]
        results = run_parallel(op, repos, str(tmp_path), workers=3, timeout=60, dry_run=False)
        assert len(results) == 8 and all(r.success for r in results) and peak[0] <= 3

    def test_interrupted_git_step_marks_the_result(self, tmp_path: Path, mocker) -> None:
        from gitbit.exceptions import OperationCancelled

        mocker.patch(
            "gitbit.sync.git_ops.clone_mirror", side_effect=OperationCancelled("interrupted")
        )
        result = import_repo(_make_repo("RepoA"), str(tmp_path), timeout=60, dry_run=False)
        assert not result.success and result.interrupted
        (tmp_path / "RepoA").mkdir()
        mocker.patch(
            "gitbit.sync.git_ops.push_mirror", side_effect=OperationCancelled("interrupted")
        )
        result = export_repo(_make_repo("RepoA"), str(tmp_path), timeout=60, dry_run=False)
        assert not result.success and result.interrupted
