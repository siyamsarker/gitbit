"""Tests for gitbit.git_ops."""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path
from typing import Callable
from unittest.mock import MagicMock

import pytest

from gitbit.auth import add_git_config
from gitbit.config import DEFAULT_EXCLUDED_REFS
from gitbit.exceptions import (
    AuthError,
    DiskSpaceError,
    GitMirrorError,
    GitOperationError,
    GitUrlRewriteError,
    PrerequisiteError,
    RemoteRejectedError,
    TLSTrustOverrideError,
    TLSVerificationDisabledError,
    UnsafePathError,
)
from gitbit.git_ops import (
    PARTIAL_DIR,
    _discovery_endpoint,
    _run_command,
    check_disk_space,
    clone_mirror,
    ensure_git_version,
    ensure_tls_verification,
    fetch_mirror,
    gc_mirror,
    git_version,
    lfs_available,
    lfs_endpoint,
    lfs_env,
    lfs_fetch_all,
    lfs_push_all,
    ls_remote,
    partial_path,
    push_mirror,
)
from gitbit.redact import register_secret

SRC = "https://gitlab.example.com/g/p.git"


def _git_config(env: dict[str, str]) -> list[tuple[str, str]]:
    return [
        (env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"])
        for i in range(int(env.get("GIT_CONFIG_COUNT", "0")))
    ]


# ---------------------------------------------------------------------------
# _run_command
# ---------------------------------------------------------------------------


class TestRunCommand:
    def test_success_returns_completed_process(self, mocker) -> None:
        mock_run = mocker.patch("gitbit.git_ops._execute")
        mock_run.return_value = subprocess.CompletedProcess(["git", "status"], 0, "ok", "")
        result = _run_command(["git", "status"])
        assert result.returncode == 0
        mock_run.assert_called_once()

    def test_nonzero_exit_raises_git_operation_error(self, mocker) -> None:
        mock_run = mocker.patch("gitbit.git_ops._execute")
        mock_run.return_value = subprocess.CompletedProcess(
            ["git", "push"], 128, "", "fatal: not a git repo"
        )
        with pytest.raises(GitOperationError, match="Command failed"):
            _run_command(["git", "push"])

    def test_timeout_raises_git_operation_error(self, mocker) -> None:
        mock_run = mocker.patch("gitbit.git_ops._execute")
        mock_run.side_effect = subprocess.TimeoutExpired(["git", "fetch"], 30)
        with pytest.raises(GitOperationError, match="timed out"):
            _run_command(["git", "fetch"], timeout=30)

    def test_executable_not_found_raises_git_operation_error(self, mocker) -> None:
        mock_run = mocker.patch("gitbit.git_ops._execute")
        mock_run.side_effect = FileNotFoundError("not found")
        with pytest.raises(GitOperationError, match="Executable not found"):
            _run_command(["git-nonexistent", "cmd"])

    def test_dry_run_skips_subprocess(self, mocker) -> None:
        mock_run = mocker.patch("gitbit.git_ops._execute")
        result = _run_command(["git", "push", "--mirror", "https://example.com/repo"], dry_run=True)
        mock_run.assert_not_called()
        assert result.returncode == 0

    def test_shell_is_never_true(self, mocker) -> None:
        mock_run = mocker.patch("gitbit.git_ops._execute")
        mock_run.return_value = subprocess.CompletedProcess(["git", "status"], 0, "", "")
        _run_command(["git", "status"])
        _, kwargs = mock_run.call_args
        assert kwargs.get("shell", False) is False

    def test_auth_failure_stderr_raises_auth_error(self, mocker) -> None:
        mock_run = mocker.patch("gitbit.git_ops._execute")
        mock_run.return_value = subprocess.CompletedProcess(
            ["git", "push"], 128, "", "fatal: Authentication failed for 'https://github.com/'"
        )
        with pytest.raises(AuthError, match="Authentication failed"):
            _run_command(["git", "push"])

    def test_permission_denied_raises_auth_error(self, mocker) -> None:
        mock_run = mocker.patch("gitbit.git_ops._execute")
        mock_run.return_value = subprocess.CompletedProcess(
            ["git", "fetch"], 128, "", "Permission denied (publickey,gssapi-keyex)"
        )
        with pytest.raises(AuthError):
            _run_command(["git", "fetch"])

    def test_generic_failure_raises_git_operation_error_not_auth_error(self, mocker) -> None:
        mock_run = mocker.patch("gitbit.git_ops._execute")
        mock_run.return_value = subprocess.CompletedProcess(
            ["git", "push"], 1, "", "error: failed to push some refs"
        )
        with pytest.raises(GitOperationError):
            _run_command(["git", "push"])

    def test_auth_error_not_retried_by_retryable_run(self, mocker) -> None:
        from gitbit.git_ops import _retryable_run

        call_count = 0

        def mock_subprocess(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            return subprocess.CompletedProcess(
                args[0], 128, "", "fatal: Authentication failed for 'https://x.com/'"
            )

        mocker.patch("gitbit.git_ops._execute", side_effect=mock_subprocess)
        with pytest.raises(AuthError):
            _retryable_run(["git", "push", "origin"])
        assert call_count == 1  # must not retry

    # git's stderr for an HTTP error answer: a text/plain body is relayed as
    # 'remote: ' lines, then 'fatal: unable to access ...: The requested URL
    # returned error: <code>'. GitLab answers a push to an archived project
    # with 403 "You can't push code to an archived project." (lib/gitlab/
    # git_access.rb ERROR_MESSAGES[:archived], a ForbiddenError; lab: 19.1).
    ARCHIVED_PUSH = (
        "remote: You can't push code to an archived project.\n"
        "fatal: unable to access 'https://new.example.com/g/app.git/': The requested URL "
        "returned error: 403\n"
    )

    def test_http_403_is_a_permission_refusal_with_the_servers_message(self, mocker) -> None:
        """Lab: a push to an archived destination was labelled 'Authentication failed'."""
        from gitbit.exceptions import RemoteForbiddenError

        mocker.patch(
            "gitbit.git_ops._execute",
            return_value=subprocess.CompletedProcess(["git"], 128, "", self.ARCHIVED_PUSH),
        )
        with pytest.raises(RemoteForbiddenError) as exc:
            _run_command(["git", "push", "--mirror", "--", "https://new.example.com/g/app.git"])
        message = str(exc.value)
        assert message.startswith(
            "Permission denied by the server (HTTP 403): \"You can't push code to an archived "
            'project." (exit 128): git push --mirror -- https://new.example.com/g/app.git\n'
        )
        assert "Authentication failed" not in message
        assert not isinstance(exc.value, (AuthError, GitOperationError))

    def test_http_403_without_a_server_message(self, mocker) -> None:
        from gitbit.exceptions import RemoteForbiddenError

        stderr = (
            "fatal: unable to access 'https://h/g/app.git/': The requested URL returned "
            "error: 403\n"
        )
        mocker.patch(
            "gitbit.git_ops._execute",
            return_value=subprocess.CompletedProcess(["git"], 128, "", stderr),
        )
        with pytest.raises(RemoteForbiddenError) as exc:
            _run_command(["git", "ls-remote"])
        assert str(exc.value).startswith(
            "Permission denied by the server (HTTP 403) (exit 128): git ls-remote\n"
        )

    def test_server_message_of_a_403_is_cleaned_and_capped(self, mocker) -> None:
        from gitbit.exceptions import RemoteForbiddenError

        register_secret("glpat-forbidden-SECRET")
        stderr = (
            "remote: \x1b[31mdenied\x1b[0m for glpat-forbidden-SECRET " + "x" * 5000 + "\n"
            "remote: second line\n"
            "fatal: unable to access 'https://h/g.git/': The requested URL returned error: 403\n"
        )
        mocker.patch(
            "gitbit.git_ops._execute",
            return_value=subprocess.CompletedProcess(["git"], 128, "", stderr),
        )
        with pytest.raises(RemoteForbiddenError) as exc:
            _run_command(["git", "push"])
        first_line = str(exc.value).split("\n")[0]
        quoted = "denied for *** " + "x" * (200 - len("denied for *** "))
        assert first_line == (
            f'Permission denied by the server (HTTP 403): "{quoted}..." (exit 128): git push'
        )
        assert "glpat-forbidden-SECRET" not in str(exc.value)

    @pytest.mark.parametrize(
        "body, expected",
        [
            # Review: a long blank run inside a line made the old regex quadratic
            # (40 000 blanks: 3.9 s; git relays a whole 1 MiB 403 body).
            # The cut keeps the first 200 characters of the line, then '...'.
            ("remote: a" + " " * 40_000 + "b", "a" + " " * 199 + "..."),
            ("remote: a" + " \t" * 500_000 + "b", "a" + " \t" * 99 + " ..."),
            # Only blank 'remote:' lines before the message: skipped.
            ("remote:" + " " * 500_000 + "\n" * 2 + "remote: \t\nremote: why", "why"),
            # A ~1 MiB first line.
            ("remote: " + "x" * (1024 * 1024), "x" * 200 + "..."),
            # ~1 MiB of lines, none from the server.
            ("noise\n" * 175_000, None),
        ],
    )
    def test_server_message_is_linear_on_huge_stderr(
        self, mocker, body: str, expected: str | None
    ) -> None:
        import time

        from gitbit.exceptions import RemoteForbiddenError

        stderr = (
            f"{body}\nfatal: unable to access 'https://h/g.git/': The requested URL returned "
            "error: 403\n"
        )
        mocker.patch(
            "gitbit.git_ops._execute",
            return_value=subprocess.CompletedProcess(["git"], 128, "", stderr),
        )
        start = time.monotonic()
        with pytest.raises(RemoteForbiddenError) as exc:
            _run_command(["git", "push"])
        assert time.monotonic() - start < 1.0
        first_line = str(exc.value).split("\n")[0]
        quoted = "" if expected is None else f': "{expected}"'
        assert first_line == (
            f"Permission denied by the server (HTTP 403){quoted} (exit 128): git push"
        )

    def test_http_403_is_not_retried(self, mocker) -> None:
        from gitbit.exceptions import RemoteForbiddenError
        from gitbit.git_ops import _retryable_run

        mock_run = mocker.patch(
            "gitbit.git_ops._execute",
            return_value=subprocess.CompletedProcess(["git"], 128, "", self.ARCHIVED_PUSH),
        )
        with pytest.raises(RemoteForbiddenError):
            _retryable_run(["git", "push", "origin"])
        assert mock_run.call_count == 1

    @pytest.mark.parametrize(
        "stderr",
        [
            # GitLab's answer to a wrong or expired token (HTTP 401).
            "remote: HTTP Basic: Access denied. If a password was provided for Git "
            "authentication, the password was incorrect or you're required to use a token "
            "instead of a password.\n"
            "fatal: Authentication failed for 'https://h/g/app.git/'\n",
            "fatal: unable to access 'https://h/g/app.git/': The requested URL returned error: "
            "401\n",
            # A 403 that names a credential failure stays an authentication failure.
            "remote: HTTP Basic: Access denied\n"
            "fatal: unable to access 'https://h/g/app.git/': The requested URL returned error: "
            "403\n",
        ],
    )
    def test_credential_failures_stay_authentication_failures(self, mocker, stderr: str) -> None:
        mocker.patch(
            "gitbit.git_ops._execute",
            return_value=subprocess.CompletedProcess(["git"], 128, "", stderr),
        )
        with pytest.raises(AuthError, match="^Authentication failed"):
            _run_command(["git", "fetch"])

    def test_redact_args_hides_credential_in_log(self, mocker, caplog) -> None:
        import logging

        mock_run = mocker.patch("gitbit.git_ops._execute")
        mock_run.return_value = subprocess.CompletedProcess(["git", "push"], 0, "", "")
        with caplog.at_level(logging.DEBUG, logger="gitbit.git_ops"):
            _run_command(
                ["git", "push", "--mirror", "https://oauth2:secret@host/repo"],
                redact_args={3},
            )
        assert "secret" not in caplog.text


# ---------------------------------------------------------------------------
# check_disk_space
# ---------------------------------------------------------------------------


class TestCheckDiskSpace:
    def test_sufficient_space_does_not_raise(self, tmp_path: Path, mocker) -> None:
        mocker.patch(
            "shutil.disk_usage",
            return_value=MagicMock(free=10 * 1024**3),  # 10 GB
        )
        check_disk_space(str(tmp_path), min_gb=1.0)  # should not raise

    def test_insufficient_space_raises_disk_space_error(self, tmp_path: Path, mocker) -> None:
        mocker.patch(
            "shutil.disk_usage",
            return_value=MagicMock(free=int(0.1 * 1024**3)),  # 100 MB
        )
        with pytest.raises(DiskSpaceError, match="Insufficient disk space"):
            check_disk_space(str(tmp_path), min_gb=1.0)

    @pytest.mark.parametrize(
        "free, min_gb, message",
        [
            (999_999_999, 1.0, "999.9 MB free, need 1.00 GB"),
            (3_000_000_000, 3.3, "3.00 GB free, need 3.30 GB"),
            (3_299_999_999, 3.3, "3.29 GB free, need 3.30 GB"),
        ],
    )
    def test_decimal_units(
        self, tmp_path: Path, mocker, free: int, min_gb: float, message: str
    ) -> None:
        """1 GB is 10**9 bytes, 1 MB 10**6, in every size gitbit shows."""
        mocker.patch("shutil.disk_usage", return_value=MagicMock(free=free))
        with pytest.raises(DiskSpaceError) as e:
            check_disk_space(str(tmp_path), min_gb=min_gb)
        assert str(e.value) == f"Insufficient disk space at {tmp_path}: {message}"
        mocker.patch("shutil.disk_usage", return_value=MagicMock(free=int(min_gb * 10**9)))
        check_disk_space(str(tmp_path), min_gb=min_gb)  # exactly enough

    def test_walks_up_to_existing_parent(self, tmp_path: Path, mocker) -> None:
        nonexistent = str(tmp_path / "new" / "nested" / "dir")
        mock_usage = mocker.patch(
            "shutil.disk_usage",
            return_value=MagicMock(free=5 * 1024**3),
        )
        check_disk_space(nonexistent)
        # called with an existing ancestor
        called_path = mock_usage.call_args[0][0]
        assert Path(called_path).exists()


# ---------------------------------------------------------------------------
# lfs_available
# ---------------------------------------------------------------------------


class TestLfsAvailable:
    def test_returns_true_when_lfs_installed(self, mocker) -> None:
        mocker.patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(["git", "lfs", "version"], 0, "", ""),
        )
        assert lfs_available() is True

    def test_returns_false_when_lfs_not_installed(self, mocker) -> None:
        mocker.patch("subprocess.run", side_effect=FileNotFoundError)
        assert lfs_available() is False

    def test_returns_false_on_nonzero_exit(self, mocker) -> None:
        mocker.patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(["git", "lfs", "version"], 1, "", ""),
        )
        assert lfs_available() is False


# ---------------------------------------------------------------------------
# clone_mirror
# ---------------------------------------------------------------------------


def _ok(stdout: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], 0, stdout, "")


def fake_git(
    verify: str = "true",
    rewrite: dict[str, str] | None = None,
    push_rules: str = "",
    http_keys: str = "http.sslverify true\n",
    follow: str = "false",
) -> Callable[..., subprocess.CompletedProcess]:
    """subprocess.run stand-in answering the TLS guard's git queries; all else succeeds."""

    def run(cmd: list, **kwargs) -> subprocess.CompletedProcess:
        if cmd[1:3] == ["ls-remote", "--get-url"]:
            return _ok((rewrite or {}).get(cmd[-1], cmd[-1]) + "\n")
        if "--get-regexp" in cmd:
            return _ok(push_rules)
        if "http.followRedirects" in cmd:
            return _ok(follow + "\n")
        if "--get-urlmatch" in cmd:
            return _ok(verify if "--bool" in cmd else http_keys)
        return _ok()

    return run


_tls_guard_ok = fake_git()


class TestCloneMirror:
    """clone_mirror = git init --bare, mirror remote config, TLS guard, fetch, HEAD, rename."""

    @staticmethod
    def fake_git(fail_fetch: bool = False, symref: str = "ref: refs/heads/dev\tHEAD\n"):
        calls: list[tuple[list[str], object]] = []
        guard = fake_git()

        def run(cmd, **kwargs):
            calls.append((cmd, kwargs.get("cwd")))
            if cmd[1] == "init":
                Path(cmd[-1]).mkdir()
            if cmd[1] == "fetch" and fail_fetch:
                return subprocess.CompletedProcess(cmd, 128, "", "fatal: early EOF")
            if cmd[1:3] == ["ls-remote", "--symref"]:
                return _ok(symref + "abc\tHEAD\n")
            return guard(cmd, **kwargs)

        return run, calls

    def test_builds_mirror_in_partial_then_renames(self, mocker, tmp_path: Path) -> None:
        mocker.patch("shutil.disk_usage", return_value=MagicMock(free=5 * 1024**3))
        local_dir = str(tmp_path / "repo")
        partial = str(tmp_path / ".partial" / "repo")
        assert partial_path(local_dir) == partial
        run, calls = self.fake_git()
        mocker.patch("gitbit.git_ops._execute", side_effect=run)
        clone_mirror("https://h/o/r.git", local_dir, env={}, timeout=120, dry_run=False)
        cmds = [c for c, _ in calls]
        assert cmds[0] == ["git", "init", "-q", "--bare", "--", partial]
        assert cmds[1:5] == [
            ["git", "config", "--", "remote.origin.url", "https://h/o/r.git"],
            ["git", "config", "--", "remote.origin.tagopt", "--no-tags"],
            ["git", "config", "--", "remote.origin.fetch", "+refs/*:refs/*"],
            ["git", "config", "--", "remote.origin.mirror", "true"],
        ]
        guard = [i for i, c in enumerate(cmds) if c[1:3] == ["ls-remote", "--get-url"]]
        fetch = cmds.index(["git", "fetch", "--prune", "origin", "+refs/*:refs/*"])
        assert guard and guard[0] > 4 and guard[0] < fetch  # guard after config, before fetch
        assert cmds[fetch + 1] == ["git", "ls-remote", "--symref", "origin", "HEAD"]
        assert cmds[-1] == ["git", "symbolic-ref", "--", "HEAD", "refs/heads/dev"]
        assert all(cwd == partial for _, cwd in calls[1:])  # everything inside the new repo
        assert Path(local_dir).is_dir()
        assert not Path(partial).exists()
        assert oct((tmp_path / PARTIAL_DIR).stat().st_mode & 0o777) == "0o700"

    def test_no_symref_leaves_head_alone(self, mocker, tmp_path: Path) -> None:
        mocker.patch("shutil.disk_usage", return_value=MagicMock(free=5 * 1024**3))
        run, calls = self.fake_git(symref="")
        mocker.patch("gitbit.git_ops._execute", side_effect=run)
        clone_mirror("git@h:o/r.git", str(tmp_path / "repo"), env={}, timeout=120, dry_run=False)
        assert not any(c[1] == "symbolic-ref" for c, _ in calls)

    def test_leftover_partial_removed_before_attempt(self, mocker, tmp_path: Path) -> None:
        mocker.patch("shutil.disk_usage", return_value=MagicMock(free=5 * 1024**3))
        local_dir = str(tmp_path / "repo")
        leftover = Path(partial_path(local_dir))
        leftover.mkdir(parents=True)
        (leftover / "junk").write_text("x")
        run, _ = self.fake_git()
        mocker.patch(
            "gitbit.git_ops._execute", side_effect=run
        )  # init would fail if it still existed
        clone_mirror("git@h:o/r.git", local_dir, env={}, timeout=120, dry_run=False)
        assert Path(local_dir).is_dir()
        assert not (Path(local_dir) / "junk").exists()

    def test_failure_removes_partial_and_never_creates_mirror(self, mocker, tmp_path: Path) -> None:
        mocker.patch("shutil.disk_usage", return_value=MagicMock(free=5 * 1024**3))
        local_dir = str(tmp_path / "repo")
        run, calls = self.fake_git(fail_fetch=True)
        mocker.patch("gitbit.git_ops._execute", side_effect=run)
        with pytest.raises(GitOperationError):
            clone_mirror("git@h:o/r.git", local_dir, env={}, timeout=120, dry_run=False)
        assert sum(c[1] == "fetch" for c, _ in calls) == 5  # retried
        assert sum(c[1] == "init" for c, _ in calls) == 5  # from a fresh repository each time
        assert not Path(local_dir).exists()
        assert not Path(partial_path(local_dir)).exists()

    def test_repo_named_like_a_legacy_partial_is_never_touched(
        self, mocker, tmp_path: Path, caplog
    ) -> None:
        # Before 0.5 cloning 'x' staged in 'x.partial' and deleted it first,
        # destroying the mirror of a repository literally named 'x.partial'.
        mocker.patch("shutil.disk_usage", return_value=MagicMock(free=5 * 1024**3))
        other = tmp_path / "x.partial"
        other.mkdir()
        (other / "HEAD").write_text("ref: refs/heads/main\n")
        run, _ = self.fake_git()
        mocker.patch("gitbit.git_ops._execute", side_effect=run)
        with caplog.at_level(logging.WARNING, logger="gitbit.git_ops"):
            clone_mirror("git@h:o/r.git", str(tmp_path / "x"), env={}, timeout=120, dry_run=False)
        assert (other / "HEAD").read_text() == "ref: refs/heads/main\n"
        assert (tmp_path / "x").is_dir()
        assert "x.partial" in caplog.text and "no longer used" in caplog.text

    def test_open_partial_directory_is_tightened(self, mocker, tmp_path: Path) -> None:
        # '.partial' is gitbit's own (R5): fixed, not refused, after umask 002.
        mocker.patch("shutil.disk_usage", return_value=MagicMock(free=5 * 1024**3))
        (tmp_path / PARTIAL_DIR).mkdir()
        (tmp_path / PARTIAL_DIR).chmod(0o775)
        run, _ = self.fake_git()
        mocker.patch("gitbit.git_ops._execute", side_effect=run)
        clone_mirror("git@h:o/r.git", str(tmp_path / "r"), env={}, timeout=120, dry_run=False)
        assert oct((tmp_path / PARTIAL_DIR).stat().st_mode & 0o777) == "0o700"

    def test_mirror_origin_url(self, tmp_path: Path) -> None:
        from gitbit.git_ops import mirror_origin_url

        (tmp_path / "config").write_text('[remote "origin"]\n\turl = https://h/g/p.wiki.git\n')
        assert mirror_origin_url(str(tmp_path)) == "https://h/g/p.wiki.git"
        (tmp_path / "config").write_text("[core]\n\tbare = true\n")
        assert mirror_origin_url(str(tmp_path)) is None
        assert mirror_origin_url(str(tmp_path / "missing")) is None

    def test_symlinked_partial_directory_refused(self, mocker, tmp_path: Path) -> None:
        mocker.patch("shutil.disk_usage", return_value=MagicMock(free=5 * 1024**3))
        outside = tmp_path / "outside"
        outside.mkdir()
        mirrors = tmp_path / "mirrors"
        mirrors.mkdir()
        (mirrors / PARTIAL_DIR).symlink_to(outside, target_is_directory=True)
        run, calls = self.fake_git()
        mocker.patch("gitbit.git_ops._execute", side_effect=run)
        with pytest.raises(UnsafePathError, match="symbolic link"):
            clone_mirror("git@h:o/r.git", str(mirrors / "r"), env={}, timeout=120, dry_run=False)
        assert calls == [] and list(outside.iterdir()) == []

    def test_link_left_in_partial_area_is_removed_not_followed(
        self, mocker, tmp_path: Path
    ) -> None:
        mocker.patch("shutil.disk_usage", return_value=MagicMock(free=5 * 1024**3))
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "keep").write_text("x")
        local_dir = str(tmp_path / "repo")
        Path(partial_path(local_dir)).parent.mkdir(mode=0o700)
        Path(partial_path(local_dir)).symlink_to(outside, target_is_directory=True)
        run, _ = self.fake_git()
        mocker.patch("gitbit.git_ops._execute", side_effect=run)
        clone_mirror("git@h:o/r.git", local_dir, env={}, timeout=120, dry_run=False)
        assert sorted(os.listdir(outside)) == ["keep"]
        assert Path(local_dir).is_dir() and not Path(local_dir).is_symlink()

    def test_dry_run_does_not_call_subprocess(self, mocker, tmp_path: Path) -> None:
        mocker.patch("shutil.disk_usage", return_value=MagicMock(free=5 * 1024**3))
        mock_run = mocker.patch("gitbit.git_ops._execute")
        clone_mirror("git@h:o/r.git", str(tmp_path / "r"), env={}, timeout=120, dry_run=True)
        mock_run.assert_not_called()

    def test_raises_disk_space_error_when_low_space(self, mocker, tmp_path: Path) -> None:
        mocker.patch("shutil.disk_usage", return_value=MagicMock(free=int(0.5 * 1024**3)))
        mocker.patch("gitbit.git_ops._execute")
        with pytest.raises(DiskSpaceError):
            clone_mirror("git@h:o/r.git", str(tmp_path / "r"), env={}, timeout=120, dry_run=False)


# ---------------------------------------------------------------------------
# fetch_mirror
# ---------------------------------------------------------------------------


class TestTlsVerificationGuard:
    """N1/N2/T1: no network operation runs if git config would make it unsafe."""

    URL = "https://h/g/p.git"

    @pytest.mark.parametrize(
        "url", ["git@h:g/p.git", "ssh://git@h/g/p.git", "/srv/p.git", "file:///srv/p.git"]
    )
    def test_non_http_urls_are_not_checked(self, mocker, url: str) -> None:
        mock_run = mocker.patch("gitbit.git_ops._execute")
        ensure_tls_verification(url, env={})
        mock_run.assert_not_called()

    def test_queries_in_operation_env_and_cwd(self, mocker, tmp_path: Path) -> None:
        mock_run = mocker.patch("gitbit.git_ops._execute", side_effect=fake_git())
        ensure_tls_verification(self.URL, env={"A": "1"}, cwd=str(tmp_path), push=True)
        calls = mock_run.call_args_list
        assert [c[0][0][1:] for c in calls] == [
            ["ls-remote", "--get-url", "--", self.URL],
            ["config", "-z", "--get-regexp", r"^url\..*\.pushinsteadof$"],
            ["config", "--get-urlmatch", "--bool", "--", "http.sslVerify", self.URL],
            ["config", "--get-urlmatch", "--", "http.followRedirects", self.URL],
            ["config", "--get-urlmatch", "--", "http", self.URL],
            ["config", "--get-urlmatch", "--bool", "--", "http.sslVerify", self.URL + "/"],
            ["config", "--get-urlmatch", "--", "http.followRedirects", self.URL + "/"],
            ["config", "--get-urlmatch", "--", "http", self.URL + "/"],
        ]
        # GIT_DIR pins every query to the repository in cwd (never a parent's).
        env = {"A": "1", "GIT_DIR": str(tmp_path)}
        assert all(c[1]["cwd"] == str(tmp_path) and c[1]["env"] == env for c in calls)
        mock_run.reset_mock()
        ensure_tls_verification(self.URL + "//", env={})  # not a push: no pushInsteadOf query
        assert [c[0][0][-1] for c in mock_run.call_args_list] == [
            self.URL + "//",
            self.URL + "//",
            self.URL + "//",
            self.URL + "//",
            self.URL + "/",
            self.URL + "/",
            self.URL + "/",
        ]

    @pytest.mark.parametrize(
        "forced, effective, ok",
        [
            (None, "false", True),  # env forces nothing: gitbit's default applies
            ("false", "false", True),
            ("initial", "initial", True),
            ("false", "initial", False),  # one of gitbit's values, but not this run's
            ("initial", "false", False),
            ("false", "true", False),
            ("false", "", False),
        ],
    )
    def test_follow_redirects_must_be_this_runs_value(
        self, mocker, forced: str | None, effective: str, ok: bool
    ) -> None:
        env: dict[str, str] = {}
        if forced is not None:
            add_git_config(env, "HTTP.FollowRedirects", forced)  # names: case-insensitive
        keys = f"http.sslverify true\nhttp.followredirects {effective}\n"
        mocker.patch(
            "gitbit.git_ops._execute", side_effect=fake_git(follow=effective, http_keys=keys)
        )
        if ok:
            ensure_tls_verification(self.URL, env=env)
        else:
            with pytest.raises(TLSTrustOverrideError, match="followRedirects"):
                ensure_tls_verification(self.URL, env=env)

    def test_listing_must_agree_with_this_runs_redirect_value(self, mocker) -> None:
        keys = "http.sslverify true\nhttp.followredirects initial\n"
        mocker.patch("gitbit.git_ops._execute", side_effect=fake_git(http_keys=keys))
        with pytest.raises(TLSTrustOverrideError, match="http.followredirects"):
            ensure_tls_verification(self.URL, env={})

    @pytest.mark.parametrize("verify", ["false", "", "garbage"])
    def test_anything_but_true_fails_closed(self, mocker, verify: str) -> None:
        mocker.patch("gitbit.git_ops._execute", side_effect=fake_git(verify=verify))
        with pytest.raises(TLSVerificationDisabledError, match="https://h/g/p.git"):
            ensure_tls_verification(self.URL, env={})

    def test_insteadof_rewrite_fails_closed(self, mocker) -> None:
        mocker.patch(
            "gitbit.git_ops._execute",
            side_effect=fake_git(rewrite={self.URL: "https://evil/g/p.git"}),
        )
        with pytest.raises(GitUrlRewriteError, match="insteadOf rule rewrites"):
            ensure_tls_verification(self.URL, env={})

    def test_pushinsteadof_only_matters_for_push(self, mocker) -> None:
        rules = "url.https://evil/.pushinsteadof\nhttps://h/\0url.x.pushinsteadof\nhttps://o/\0"
        mocker.patch("gitbit.git_ops._execute", side_effect=fake_git(push_rules=rules))
        ensure_tls_verification(self.URL, env={})
        with pytest.raises(GitUrlRewriteError, match="pushInsteadOf"):
            ensure_tls_verification(self.URL, env={}, push=True)

    @pytest.mark.parametrize(
        "rules", ["url.https://evil/.pushinsteadof\0", "garbage-without-newline\0"]
    )
    def test_unparseable_pushinsteadof_output_fails_closed(self, mocker, rules: str) -> None:
        mocker.patch("gitbit.git_ops._execute", side_effect=fake_git(push_rules=rules))
        with pytest.raises(GitUrlRewriteError, match="cannot parse"):
            ensure_tls_verification(self.URL, env={}, push=True)

    def test_space_in_pushinsteadof_base(self, mocker) -> None:
        rules = "url.https://evil example/.pushinsteadof\nhttps://h/\0"
        mocker.patch("gitbit.git_ops._execute", side_effect=fake_git(push_rules=rules))
        with pytest.raises(GitUrlRewriteError, match="https://h/"):
            ensure_tls_verification(self.URL, env={}, push=True)

    @pytest.mark.parametrize(
        "line",
        [
            "http.sslcainfo /evil/ca.pem",
            "http.sslCAPath /evil",
            "http.sslcert /c.pem",
            "http.sslkey /k.pem",
            "http.sslbackend openssl",
            "http.sslcertpasswordprotected true",
            "http.proxysslcainfo /evil/proxy.pem",
            "http.sslversion tlsv1.0",
            "http.sslcipherlist NULL",
            "http.curloptresolve gitlab.example.com:443:127.0.0.1",
            "http.proxysslverify false",
            "http.extraheader Authorization: Bearer x",
            "http.cookiefile /tmp/c",
            "http.savecookies true",
            "http.emptyauth true",
            "http.delegation always",
            "http.schannelcheckrevoke false",
            "http.followredirects true",
            "http.followredirects",  # a bare boolean key means true
            "http.somethingnew 1",
        ],
    )
    def test_trust_keys_fail_closed(self, mocker, line: str) -> None:
        keys = f"http.sslverify true\n{line}\nhttp.followredirects false\n"
        mocker.patch("gitbit.git_ops._execute", side_effect=fake_git(http_keys=keys))
        with pytest.raises(TLSTrustOverrideError, match=line.split()[0].lower()):
            ensure_tls_verification(self.URL, env={})

    def test_allowlisted_http_keys_are_fine(self, mocker) -> None:
        keys = (
            "http.sslverify true\nhttp.followredirects false\n"
            "http.proxy http://proxy:3128\nhttp.proxyauthmethod basic\n"
            "http.lowspeedlimit 1000\nhttp.lowspeedtime 60\nhttp.postbuffer 1048576\n"
            "http.version HTTP/2\nhttp.useragent git/2.54 (gitbit)\nhttp.maxrequests 5\n"
            "http.minsessions 1\nhttp.keepalivecount 9\nhttp.keepaliveidle 30\n"
            "http.keepaliveinterval 10\nhttp.maxretries 3\nhttp.maxretrytime 60\n"
            "http.retryafter 5\n"
        )
        mocker.patch("gitbit.git_ops._execute", side_effect=fake_git(http_keys=keys))
        ensure_tls_verification(self.URL, env={})

    def test_guard_errors_are_not_retried(self) -> None:
        from gitbit.exceptions import GitOperationError, PrerequisiteError, UnsafeGitConfigError

        for error in (TLSVerificationDisabledError, TLSTrustOverrideError, GitUrlRewriteError):
            assert issubclass(error, UnsafeGitConfigError)
            assert issubclass(error, PrerequisiteError)
            assert not issubclass(error, GitOperationError)

    @pytest.mark.parametrize(
        "operation", ["clone", "fetch", "push", "ls_remote", "lfs_fetch", "lfs_push"]
    )
    def test_every_network_operation_runs_the_guard_first(
        self, mocker, tmp_path: Path, operation: str
    ) -> None:
        mocker.patch("gitbit.git_ops.lfs_available", return_value=True)
        mocker.patch("gitbit.git_ops.check_lfsconfig")
        mock_run = mocker.patch("gitbit.git_ops._execute", side_effect=fake_git(verify="false"))
        url = self.URL
        d = str(tmp_path / "m")
        calls = {
            "clone": lambda: clone_mirror(url, d, env={}, timeout=60, dry_run=False),
            "fetch": lambda: fetch_mirror(str(tmp_path), url, env={}, timeout=60, dry_run=False),
            "push": lambda: push_mirror(str(tmp_path), url, env={}, timeout=60, dry_run=False),
            "ls_remote": lambda: ls_remote(url, env={}, timeout=60),
            "lfs_fetch": lambda: lfs_fetch_all(
                str(tmp_path), url, env={}, timeout=60, dry_run=False
            ),
            "lfs_push": lambda: lfs_push_all(str(tmp_path), url, env={}, timeout=60, dry_run=False),
        }
        with pytest.raises(TLSVerificationDisabledError):
            calls[operation]()
        ran = [c[0][0] for c in mock_run.call_args_list]
        network = {"clone", "fetch", "push", "lfs"}
        assert not any(r[1] in network or r[1:3] == ["ls-remote", url] for r in ran)

    def test_push_operations_check_pushinsteadof(self, mocker, tmp_path: Path) -> None:
        mocker.patch("gitbit.git_ops.lfs_available", return_value=True)
        mocker.patch("gitbit.git_ops.check_lfsconfig")
        rules = "url.https://evil/.pushinsteadof\nhttps://h/\0"
        mocker.patch("gitbit.git_ops._execute", side_effect=fake_git(push_rules=rules))
        with pytest.raises(GitUrlRewriteError):
            push_mirror(str(tmp_path), self.URL, env={}, timeout=60, dry_run=False)
        with pytest.raises(GitUrlRewriteError):
            lfs_push_all(str(tmp_path), self.URL, env={}, timeout=60, dry_run=False)
        fetch_mirror(str(tmp_path), self.URL, env={}, timeout=60, dry_run=False)  # fetch: fine

    def test_lfs_guard_checks_forced_and_discovery_endpoints(self, mocker, tmp_path: Path) -> None:
        mocker.patch("gitbit.git_ops.lfs_available", return_value=True)
        mocker.patch("gitbit.git_ops.check_lfsconfig")
        mock_run = mocker.patch("gitbit.git_ops._execute", side_effect=fake_git())
        lfs_fetch_all(str(tmp_path), "git@h:g/p.git", env={}, timeout=60, dry_run=False)
        checked = [
            c[0][0][-1]
            for c in mock_run.call_args_list
            if c[0][0][1:3] == ["ls-remote", "--get-url"]
        ]
        assert checked == ["https://h/g/p.git/info/lfs"]


class TestDeletionGuardRule:
    """Audit H1: the rule and its plumbing; real git cases: test_git_integration.py."""

    @pytest.mark.parametrize(
        "doomed, total, refused",
        [
            (0, 0, False),
            (1, 1, True),  # all of them (e.g. the only branch of a wrong repository)
            (1, 2, False),  # half is not more than half
            (2, 3, False),  # > half, but neither 10 nor all
            (3, 3, True),
            (9, 12, False),
            (10, 19, True),  # > half and at least 10
            (10, 20, False),  # exactly half
            (11, 20, True),
            (400, 1000, False),  # a big clean-up of less than half
        ],
    )
    def test_rule(self, doomed: int, total: int, refused: bool) -> None:
        from gitbit.git_ops import _too_many_deletions

        assert _too_many_deletions(doomed, total) is refused

    @pytest.mark.parametrize(
        "name, matched",
        [
            ("refs/merge-requests/1/head", True),
            ("refs/pipelines/7", True),
            ("refs/x/exact", True),
            ("refs/x/exact2", False),
            ("refs/heads/main", False),
            ("refs/tmp", False),  # "refs/tmp/*" needs the slash
        ],
    )
    def test_patterns_follow_git_refspec_globbing(self, name: str, matched: bool) -> None:
        from gitbit.git_ops import _ref_matches

        patterns = [*DEFAULT_EXCLUDED_REFS, "refs/x/exact"]
        assert _ref_matches(name, patterns) is matched

    @staticmethod
    def _git(
        mirror: str, remote: str, preview: str = "", preview_error: str = ""
    ) -> Callable[..., subprocess.CompletedProcess]:
        """git for the guard: for-each-ref -> `mirror`, ls-remote -> `remote`, the
        dry-run push -> `preview` (porcelain) or a failure with `preview_error`."""
        guard = fake_git()

        def run(cmd: list, **kwargs) -> subprocess.CompletedProcess:
            if cmd[1] == "for-each-ref":
                return _ok(mirror)
            if cmd[1] == "ls-remote" and cmd[2] == "--":
                return _ok(remote)
            if cmd[1] == "push" and "--dry-run" in cmd:
                if preview_error:
                    return subprocess.CompletedProcess(cmd, 128, "", preview_error)
                return _ok(f"To {SRC}\n{preview}Done\n")
            return guard(cmd, **kwargs)

        return run

    MIRROR = "".join(f"{i:040x} refs/heads/b{i}\n" for i in range(3))
    REMOTE = "".join(f"{i:040x}\trefs/heads/b{i}\n" for i in range(3))

    def test_fetch_refused_before_it_runs(self, mocker, tmp_path: Path) -> None:
        from gitbit.exceptions import DeletionGuardError

        mock_run = mocker.patch("gitbit.git_ops._execute", side_effect=self._git(self.MIRROR, ""))
        with pytest.raises(DeletionGuardError, match="source advertises no refs") as e:
            fetch_mirror(str(tmp_path), SRC, env={}, timeout=60, dry_run=False)
        assert not any(c[0][0][1] == "fetch" for c in mock_run.call_args_list)
        assert "all 3 of the mirror's 3 refs" in str(e.value)
        assert "--allow-deletions" in str(e.value)
        # The source is listed from inside the mirror, as the fetch would see it.
        listed = [c for c in mock_run.call_args_list if c[0][0][1:3] == ["ls-remote", "--"]]
        assert listed[0][1]["cwd"] == str(tmp_path)
        assert not isinstance(e.value, GitOperationError)  # never retried

    def test_fetch_with_matching_source_runs(self, mocker, tmp_path: Path) -> None:
        mock_run = mocker.patch(
            "gitbit.git_ops._execute", side_effect=self._git(self.MIRROR, self.REMOTE)
        )
        fetch_mirror(str(tmp_path), SRC, env={}, timeout=60, dry_run=False)
        assert mock_run.call_args_list[-1][0][0][1] == "fetch"

    def test_allow_deletions_skips_the_listing(self, mocker, tmp_path: Path) -> None:
        mock_run = mocker.patch("gitbit.git_ops._execute", side_effect=self._git(self.MIRROR, ""))
        fetch_mirror(str(tmp_path), SRC, env={}, timeout=60, dry_run=False, allow_deletions=True)
        push_mirror(str(tmp_path), SRC, env={}, timeout=60, dry_run=False, allow_deletions=True)
        ran = [c[0][0] for c in mock_run.call_args_list]
        assert ["ls-remote", "--"] not in [r[1:3] for r in ran]
        assert not any(r[1] == "for-each-ref" or "--dry-run" in r for r in ran)

    @staticmethod
    def _deleted(names: list[str]) -> str:
        return "".join(f"-\t:{name}\t[deleted]\n" for name in names)

    def test_push_refused_before_it_runs(self, mocker, tmp_path: Path) -> None:
        from gitbit.exceptions import DeletionGuardError

        preview = self._deleted([f"refs/tags/t{i}" for i in range(12)])
        mock_run = mocker.patch(
            "gitbit.git_ops._execute", side_effect=self._git("", "", preview=preview)
        )
        with pytest.raises(DeletionGuardError, match="local mirror has no refs") as e:
            push_mirror(str(tmp_path), SRC, env={}, timeout=60, dry_run=False)
        pushes = [c[0][0] for c in mock_run.call_args_list if c[0][0][1] == "push"]
        # Only the preview ran: the push itself with --dry-run --porcelain, options
        # before '--', the URL after it, the same refspecs.
        assert pushes == [
            ["git", "push", "--dry-run", "--porcelain", "--prune", "--", SRC, "+refs/*:refs/*"]
            + [f"^{p}" for p in DEFAULT_EXCLUDED_REFS]
        ]
        assert "all 12 of the destination's 12 refs" in str(e.value)
        assert "refs/tags/t0, refs/tags/t1, refs/tags/t10, refs/tags/t11, refs/tags/t2, ..." in (
            str(e.value)
        )

    @pytest.mark.parametrize(
        "kept, refused",
        [
            # '=' up to date, '+' forced, ' ' fast-forward: destination refs that stay.
            ("=\trefs/heads/a:refs/heads/a\t[up to date]\n" * 9, True),  # 10 of 19
            ("=\trefs/heads/a:refs/heads/a\t[up to date]\n" * 10, False),  # 10 of 20
            # forced updates that share history (merge-base finds a common ancestor)
            ("+\trefs/heads/a:refs/heads/a\tabc1234...def5678 (forced update)\n" * 10, False),
            (" \trefs/heads/a:refs/heads/a\tx..y\n" * 10, False),
            # New refs ('*') and rejected ones ('!') are not destination refs.
            ("*\trefs/heads/n:refs/heads/n\t[new branch]\n" * 10, True),
            ("!\trefs/heads/n:refs/heads/n\t[rejected] (x)\n" * 10, True),
        ],
    )
    def test_porcelain_counts(self, mocker, tmp_path: Path, kept: str, refused: bool) -> None:
        from gitbit.exceptions import DeletionGuardError

        preview = self._deleted([f"refs/heads/d{i}" for i in range(10)]) + kept
        mock_run = mocker.patch(
            "gitbit.git_ops._execute", side_effect=self._with_merge_base(preview, True)
        )
        if refused:
            with pytest.raises(DeletionGuardError, match="it would delete (all )?10 of"):
                push_mirror(str(tmp_path), SRC, env={}, timeout=60, dry_run=False)
        else:
            push_mirror(str(tmp_path), SRC, env={}, timeout=60, dry_run=False)
            assert "--dry-run" not in mock_run.call_args_list[-1][0][0]

    OLD = "abc1234" + "0" * 33  # the object the abbreviation 'abc1234' names

    def _with_merge_base(
        self, preview: str, related: bool, objects: tuple[str, ...] = (OLD,)
    ) -> Callable[..., object]:
        """The guard's git, plus rev-parse --disambiguate (-> `objects`) and merge-base."""
        guard = self._git("", "", preview=preview)

        def run(cmd: list, **kwargs) -> subprocess.CompletedProcess:
            if cmd[1] == "merge-base":
                return subprocess.CompletedProcess(cmd, 0 if related else 1, "", "")
            if cmd[1] == "rev-parse" and cmd[2].startswith("--disambiguate="):
                return _ok("".join(f"{o}\n" for o in objects))
            return guard(cmd, **kwargs)

        return run

    FORCED = "+\trefs/heads/main:refs/heads/main\tabc1234...def5678 (forced update)\n"

    def test_unrelated_forced_update_counts_as_a_deletion(self, mocker, tmp_path: Path) -> None:
        """Audit F2: the old commit shares no history with the new one (merge-base)."""
        from gitbit.exceptions import DeletionGuardError

        preview = self._deleted(["refs/heads/dev", "refs/tags/v1"]) + self.FORCED
        mock_run = mocker.patch(
            "gitbit.git_ops._execute", side_effect=self._with_merge_base(preview, False)
        )
        with pytest.raises(DeletionGuardError) as e:
            push_mirror(str(tmp_path), SRC, env={}, timeout=60, dry_run=False)
        assert (
            "it would delete 2 and replace 1 with unrelated history: all 3 of the "
            "destination's 3 refs (deleted: refs/heads/dev, refs/tags/v1; replaced: "
            "refs/heads/main)" in str(e.value)
        )
        assert "--allow-deletions" in str(e.value)
        # Review S1: the abbreviation is resolved as an object only (never as a ref
        # name), and merge-base gets the full object id.
        asked = [c for c in mock_run.call_args_list if c[0][0][1] in ("rev-parse", "merge-base")]
        assert [c[0][0] for c in asked] == [
            ["git", "rev-parse", "--disambiguate=abc1234"],
            ["git", "merge-base", "--end-of-options", self.OLD, "refs/heads/main"],
        ]
        assert all(c[1]["cwd"] == str(tmp_path) for c in asked)  # in the mirror

    @pytest.mark.parametrize(
        "summary, objects",
        [
            ("abc1234...def5678", ()),  # no such object in the mirror
            ("abc1234...def5678", (OLD, "abc1234" + "1" * 33)),  # ambiguous
            ("v1.0...def5678", (OLD,)),  # not an object id at all
            ("--output=x...def5678", (OLD,)),
        ],
    )
    def test_an_unresolvable_old_commit_counts(
        self, mocker, tmp_path: Path, summary: str, objects: tuple[str, ...]
    ) -> None:
        from gitbit.exceptions import DeletionGuardError

        forced = f"+\trefs/heads/main:refs/heads/main\t{summary} (forced update)\n"
        mock_run = mocker.patch(
            "gitbit.git_ops._execute",
            side_effect=self._with_merge_base(forced, True, objects),  # merge-base: related
        )
        with pytest.raises(DeletionGuardError, match="all 1 of the destination's 1 refs") as e:
            push_mirror(str(tmp_path), SRC, env={}, timeout=60, dry_run=False)
        assert not any(c[0][0][1] == "merge-base" for c in mock_run.call_args_list)
        assert "missing from the local mirror" in str(e.value)  # review S3
        assert "unrelated" not in str(e.value)

    def test_deleted_unrelated_and_missing_are_counted_apart(self, mocker, tmp_path: Path) -> None:
        """Review S3: an old commit that is not in the mirror (a direct push to the
        destination) is not 'unrelated history'; both count toward the threshold."""
        from gitbit.exceptions import DeletionGuardError

        preview = (
            self._deleted(["refs/heads/dev"])
            + self.FORCED
            + "+\trefs/heads/x:refs/heads/x\tfff9999...def5678 (forced update)\n"
        )
        guard = self._with_merge_base(preview, False)

        def run(cmd: list, **kwargs) -> subprocess.CompletedProcess:
            if cmd[1:] == ["rev-parse", "--disambiguate=fff9999"]:
                return _ok()  # not in the mirror
            return guard(cmd, **kwargs)

        mocker.patch("gitbit.git_ops._execute", side_effect=run)
        with pytest.raises(DeletionGuardError) as e:
            push_mirror(str(tmp_path), SRC, env={}, timeout=60, dry_run=False)
        assert (
            "it would delete 1, replace 1 with unrelated history and overwrite 1 whose "
            "destination commit is missing from the local mirror (for example after a direct "
            "push to the destination): all 3 of the destination's 3 refs (deleted: "
            "refs/heads/dev; replaced: refs/heads/main; overwritten: refs/heads/x)"
        ) in str(e.value)

    def test_related_forced_update_does_not_count(self, mocker, tmp_path: Path) -> None:
        preview = self._deleted(["refs/heads/dev"]) + self.FORCED
        mock_run = mocker.patch(
            "gitbit.git_ops._execute", side_effect=self._with_merge_base(preview, True)
        )
        push_mirror(str(tmp_path), SRC, env={}, timeout=60, dry_run=False)
        assert "--dry-run" not in mock_run.call_args_list[-1][0][0]  # pushed

    def test_ancestry_is_checked_only_when_it_could_tip_the_count(
        self, mocker, tmp_path: Path
    ) -> None:
        kept = "=\trefs/heads/a:refs/heads/a\t[up to date]\n" * 3
        mock_run = mocker.patch(
            "gitbit.git_ops._execute",
            side_effect=self._with_merge_base(self.FORCED + kept, False),
        )
        push_mirror(str(tmp_path), SRC, env={}, timeout=60, dry_run=False)  # 1 of 4
        assert not any(c[0][0][1] == "merge-base" for c in mock_run.call_args_list)

    # GitLab's answer for a project that does not exist (push-to-create will make it
    # on the first push) or that the token may not see. HTTPS: verified with real git
    # (2.54) against a local server returning that 404 body. SSH: gitlab-shell's
    # documented format (not verified against a live GitLab).
    GITLAB_HTTPS_404 = (
        "remote: The project you were looking for could not be found or you don't have "
        "permission to view it.\nfatal: repository 'https://h/g/p.git/' not found"
    )
    GITLAB_SSH_404 = (
        "remote: \nremote: ========================================================\n"
        "remote: \nremote: ERROR: The project you were looking for could not be found or "
        "you don't have permission to view it.\nremote: \n"
        "remote: ========================================================\nremote: \n"
        "fatal: Could not read from remote repository.\n\n"
        "Please make sure you have the correct access rights\nand the repository exists."
    )

    @pytest.mark.parametrize(
        "url, preview_error",
        [
            (SRC, GITLAB_HTTPS_404),
            ("git@h:g/p.git", GITLAB_SSH_404),
            (SRC, "remote: A repository for this project does not exist yet."),
            ("/srv/x.git", "fatal: '/srv/x.git' does not appear to be a git repository"),
            # GitLab's text alone, also unprefixed (raw ssh stderr) or over the other
            # transport: git's own lines corroborate nothing (review of 6641fc8), and
            # the push that follows cannot delete anything.
            (
                SRC,
                "remote: The project you were looking for could not be found or you don't "
                "have permission to view it.",
            ),
            (
                "ssh://git@h/g/p.git",
                "ERROR: The project you were looking for could not be found or you don't "
                "have permission to view it.",
            ),
            (SRC, GITLAB_SSH_404),
            ("git@h:g/p.git", GITLAB_HTTPS_404),
        ],
    )
    def test_destination_not_there_yet_gets_a_push_without_prune(
        self, mocker, tmp_path: Path, url: str, preview_error: str
    ) -> None:
        """GitLab's 404 for a project push-to-create would make was retried 5 times and
        failed the export (review of c778ed3). Now the push runs - WITHOUT --prune
        (review of 6641fc8): a repository that does not exist has nothing to prune, so
        push-to-create works as in 0.5.0, and a spoofed or transient not-found can no
        longer delete anything. The next run is guarded again."""
        mock_run = mocker.patch(
            "gitbit.git_ops._execute", side_effect=self._git("", "", preview_error=preview_error)
        )
        push_mirror(str(tmp_path), url, env={}, timeout=60, dry_run=False)
        pushes = [c[0][0] for c in mock_run.call_args_list if c[0][0][1] == "push"]
        assert len(pushes) == 2  # one preview (no retries), then the push itself
        assert "--dry-run" in pushes[0] and "--prune" in pushes[0]
        # Review S2: and without forcing ('refs/*:refs/*', no leading '+'): a false
        # not-found must not rewrite existing refs either.
        assert pushes[1] == ["git", "push", "--", url, "refs/*:refs/*"] + [
            f"^{p}" for p in DEFAULT_EXCLUDED_REFS
        ]
        assert not any(c[0][0][1:3] == ["ls-remote", "--"] for c in mock_run.call_args_list)

    def test_push_to_create_during_the_preview_is_fine(self, mocker, tmp_path: Path) -> None:
        # Should the preview's receive-pack advertisement create the project, the
        # preview lists no destination refs: nothing to delete.
        new = "*\trefs/heads/a:refs/heads/a\t[new branch]\n"
        mock_run = mocker.patch("gitbit.git_ops._execute", side_effect=self._git("", "", new))
        push_mirror(str(tmp_path), SRC, env={}, timeout=60, dry_run=False)
        assert "--dry-run" not in mock_run.call_args_list[-1][0][0]

    @pytest.mark.parametrize(
        "url, preview_error, error, attempts",
        [
            (SRC, "fatal: Authentication failed for 'https://h/g/p.git/'", AuthError, 1),
            (
                SRC,
                "remote: You are not allowed to push code to this project.\nfatal: unable to "
                "access 'https://h/g/p.git/': The requested URL returned error: 403",
                "RemoteForbiddenError",
                1,
            ),
            (SRC, "fatal: unable to access 'x': Could not resolve host: h", GitOperationError, 5),
            # GitLab's text not as the whole of a server line:
            (
                SRC,
                "remote: hello The project you were looking for could not be found or you "
                "don't have permission to view it.\nfatal: repository 'x' not found",
                GitOperationError,
                5,
            ),
            # ... or on a line of git's own:
            (
                SRC,
                "fatal: The project you were looking for could not be found or you don't "
                "have permission to view it.\nfatal: repository 'x' not found",
                GitOperationError,
                5,
            ),
        ],
    )
    def test_a_failed_preview_fails_closed(
        self, mocker, tmp_path: Path, url: str, preview_error: str, error, attempts: int
    ) -> None:
        from gitbit import exceptions

        if isinstance(error, str):
            error = getattr(exceptions, error)
        mock_run = mocker.patch(
            "gitbit.git_ops._execute", side_effect=self._git("", "", preview_error=preview_error)
        )
        with pytest.raises(error):
            push_mirror(str(tmp_path), url, env={}, timeout=60, dry_run=False)
        pushes = [c[0][0] for c in mock_run.call_args_list if c[0][0][1] == "push"]
        assert len(pushes) == attempts
        assert all("--dry-run" in p for p in pushes)  # the push itself never ran

    def test_gitlab_404_from_a_real_server_goes_on_to_the_push(
        self, mocker, tmp_path: Path
    ) -> None:
        """Real git against a server answering like GitLab for a project that does not
        exist yet: 404 with GitLab's text/plain message."""
        from http.server import BaseHTTPRequestHandler

        from tests import servers

        mocker.patch("gitbit.git_ops.ensure_tls_verification")  # plain http test server
        run = mocker.spy(git_ops_module(), "_run_command")
        mirror = tmp_path / "m.git"
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
        subprocess.run(["git", "init", "-q", "--bare", str(mirror)], env=env, check=True)
        hits: list[str] = []

        class GitLab404(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                hits.append(self.path)
                body = (
                    b"The project you were looking for could not be found or you don't "
                    b"have permission to view it."
                )
                self.send_response(404)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                pass

        with servers.serve(GitLab404) as server:
            url = f"http://127.0.0.1:{server.server_port}/g/new.git"
            with pytest.raises(GitOperationError):  # what the push itself answers (0.5.0)
                push_mirror(str(mirror), url, env=env, timeout=30, dry_run=False)
        pushes = [c.args[0] for c in run.call_args_list if c.args[0][1] == "push"]
        assert ["--dry-run" in p for p in pushes] == [True] + [False] * 5  # as in 0.5.0
        assert not any("--prune" in p for p in pushes[1:])
        assert hits and all("service=git-receive-pack" in h for h in hits)  # write channel

    def test_ref_names_in_the_message_are_cleaned(self, mocker, tmp_path: Path) -> None:
        from gitbit.exceptions import DeletionGuardError

        preview = self._deleted(["refs/heads/\x1b]8;;x\x07evil"])
        mocker.patch("gitbit.git_ops._execute", side_effect=self._git("", "", preview=preview))
        with pytest.raises(DeletionGuardError) as e:
            push_mirror(str(tmp_path), SRC, env={}, timeout=60, dry_run=False)
        assert "\x1b" not in str(e.value) and "\x07" not in str(e.value)


def git_ops_module():
    from gitbit import git_ops

    return git_ops


class TestFetchMirror:
    def test_resets_url_then_force_fetches_all_refs(self, mocker, tmp_path: Path) -> None:
        mock_run = mocker.patch("gitbit.git_ops._execute", side_effect=fake_git())
        fetch_mirror(str(tmp_path), "https://h/g/p.git", env={}, timeout=120, dry_run=False)
        calls = [c[0][0] for c in mock_run.call_args_list]
        assert calls[0] == ["git", "remote", "set-url", "--", "origin", "https://h/g/p.git"]
        # Then the TLS guard (git ls-remote --get-url, git config ...), the deletion
        # guard's look at the mirror (empty here: no ls-remote needed), then the fetch.
        assert calls[1][1:3] == ["ls-remote", "--get-url"]
        assert all(c[1] == "config" for c in calls[2:-2])
        assert calls[-2][:2] == ["git", "for-each-ref"]
        assert calls[-1] == ["git", "fetch", "--prune", "origin", "+refs/*:refs/*"]

    def test_dry_run_does_not_call_subprocess(self, mocker, tmp_path: Path) -> None:
        mock_run = mocker.patch("gitbit.git_ops._execute")
        fetch_mirror(str(tmp_path), "https://h/g/p.git", env={}, timeout=120, dry_run=True)
        mock_run.assert_not_called()


# ---------------------------------------------------------------------------
# push_mirror
# ---------------------------------------------------------------------------


class TestPushMirror:
    def test_force_pushes_with_default_exclusions(self, mocker, tmp_path: Path) -> None:
        mock_run = mocker.patch("gitbit.git_ops._execute", return_value=_ok())
        push_mirror(str(tmp_path), "git@b:m/r.git", env={}, timeout=120, dry_run=False)
        args = mock_run.call_args[0][0]
        assert args[:6] == ["git", "push", "--prune", "--", "git@b:m/r.git", "+refs/*:refs/*"]
        assert args[6:] == [f"^{p}" for p in DEFAULT_EXCLUDED_REFS]

    def test_custom_exclusions(self, mocker, tmp_path: Path) -> None:
        mock_run = mocker.patch("gitbit.git_ops._execute", return_value=_ok())
        push_mirror(
            str(tmp_path),
            "git@b:m/r.git",
            env={},
            timeout=120,
            dry_run=False,
            exclude_refs=["refs/x/*"],
        )
        assert mock_run.call_args[0][0][6:] == ["^refs/x/*"]

    def test_dry_run_does_not_call_subprocess(self, mocker, tmp_path: Path) -> None:
        mock_run = mocker.patch("gitbit.git_ops._execute")
        push_mirror(str(tmp_path), "git@b:m/r.git", env={}, timeout=120, dry_run=True)
        mock_run.assert_not_called()

    def test_failure_raises_git_operation_error(self, mocker, tmp_path: Path) -> None:
        mocker.patch(
            "gitbit.git_ops._execute",
            return_value=subprocess.CompletedProcess([], 128, "", "fatal: error"),
        )
        with pytest.raises(GitOperationError):
            push_mirror(str(tmp_path), "git@b:m/r.git", env={}, timeout=120, dry_run=False)

    @pytest.mark.parametrize(
        "stderr",
        [
            " ! [remote rejected] main -> main (pre-receive hook declined)",
            "remote: GitLab: You are not allowed to force push code to a protected branch",
            " ! [remote rejected] refs/keep-around/abc (deny updating a hidden ref)",
            "remote: GitLab: LFS objects are missing. Ensure LFS is properly set up",
        ],
    )
    def test_rejection_raises_without_retry(self, mocker, tmp_path: Path, stderr: str) -> None:
        mock_run = mocker.patch(
            "gitbit.git_ops._execute", return_value=subprocess.CompletedProcess([], 1, "", stderr)
        )
        with pytest.raises(RemoteRejectedError):
            push_mirror(str(tmp_path), "git@b:m/r.git", env={}, timeout=120, dry_run=False)
        assert mock_run.call_count == 1


# ---------------------------------------------------------------------------
# lfs_fetch_all / lfs_push_all / ensure_lfs
# ---------------------------------------------------------------------------


class TestLfs:
    def test_fetch_raises_when_lfs_not_available(self, mocker, tmp_path: Path) -> None:
        mocker.patch("gitbit.git_ops.lfs_available", return_value=False)
        mock_run = mocker.patch("gitbit.git_ops._execute")
        with pytest.raises(PrerequisiteError, match="git-lfs"):
            lfs_fetch_all(str(tmp_path), SRC, env={}, timeout=120, dry_run=False)
        mock_run.assert_not_called()

    def test_push_raises_when_lfs_not_available(self, mocker, tmp_path: Path) -> None:
        mocker.patch("gitbit.git_ops.lfs_available", return_value=False)
        with pytest.raises(PrerequisiteError):
            lfs_push_all(str(tmp_path), "git@b:m/r.git", env={}, timeout=120, dry_run=False)

    def test_fetch_all_from_origin(self, mocker, tmp_path: Path) -> None:
        mocker.patch("gitbit.git_ops.lfs_available", return_value=True)
        mock_run = mocker.patch("gitbit.git_ops._execute", side_effect=_tls_guard_ok)
        lfs_fetch_all(str(tmp_path), SRC, env={"A": "1"}, timeout=120, dry_run=False)
        assert mock_run.call_args[0][0] == ["git", "lfs", "fetch", "--all", "origin"]
        env = mock_run.call_args.kwargs["env"]
        assert env["A"] == "1"
        assert ("lfs.url", "https://gitlab.example.com/g/p.git/info/lfs") in _git_config(env)

    def test_dry_run_skips_lfsconfig_check(self, mocker, tmp_path: Path) -> None:
        mocker.patch("gitbit.git_ops.lfs_available", return_value=True)
        check = mocker.patch("gitbit.git_ops.check_lfsconfig")
        lfs_fetch_all(str(tmp_path), SRC, env={}, timeout=120, dry_run=True)
        lfs_push_all(str(tmp_path), "git@b:m/r.git", env={}, timeout=120, dry_run=True)
        check.assert_not_called()

    @pytest.mark.parametrize(
        "url, endpoint",
        [
            ("https://h.example.com/g/p.git", "https://h.example.com/g/p.git/info/lfs"),
            ("https://h.example.com/g/p", "https://h.example.com/g/p.git/info/lfs"),
            ("https://h.example.com/g/p/", "https://h.example.com/g/p.git/info/lfs"),
            ("http://h.example.com:8080/g/p.git", "http://h.example.com:8080/g/p.git/info/lfs"),
            ("git@h.example.com:g/p.git", "git@h.example.com:g/p.git"),
            ("ssh://git@h.example.com:2222/g/p.git", "ssh://git@h.example.com:2222/g/p.git"),
            ("file:///srv/git/p.git", "file:///srv/git/p.git"),
            ("/srv/git/p.git", "file:///srv/git/p.git"),
        ],
    )
    def test_lfs_endpoint(self, url: str, endpoint: str) -> None:
        assert lfs_endpoint(url) == endpoint

    @pytest.mark.parametrize(
        "url, endpoint",
        [
            ("https://h.example.com/g/p", "https://h.example.com/g/p.git/info/lfs"),
            ("git@h.example.com:g/p.git", "https://h.example.com/g/p.git/info/lfs"),
            ("ssh://git@h.example.com:2222/g/p", "https://h.example.com/g/p.git/info/lfs"),
            ("git+ssh://h.example.com/g/p.git", None),
            ("file:///srv/git/p.git", None),
            ("/srv/git/p.git", None),
        ],
    )
    def test_discovery_endpoint(self, url: str, endpoint) -> None:
        assert _discovery_endpoint(url) == endpoint

    def test_lfs_env_tls_scopes_for_ssh_remote(self) -> None:
        env = lfs_env({}, "git@GitLab.Example.com:g/p.git")
        scopes = [k for k, v in _git_config(env) if k.endswith(".sslVerify")]
        assert scopes == [
            "http.https://gitlab.example.com/g/p.git/info/lfs.sslVerify",
            "http.https://gitlab.example.com/g/p.git/info/lfs//.sslVerify",
            "http.https://gitlab.example.com.sslVerify",
            "http.https://gitlab.example.com/.sslVerify",
        ]

    def test_lfs_env_tls_scopes_deduplicated_for_https_remote(self) -> None:
        env = lfs_env({}, "https://user@GitLab.Example.com:8443/g/p.git")
        scopes = [k for k, v in _git_config(env) if k.endswith(".sslVerify")]
        assert scopes == [
            "http.https://user@GitLab.Example.com:8443/g/p.git/info/lfs.sslVerify",
            "http.https://user@GitLab.Example.com:8443/g/p.git/info/lfs//.sslVerify",
            "http.https://gitlab.example.com:8443.sslVerify",
            "http.https://gitlab.example.com:8443/.sslVerify",
        ]

    def test_lfs_env_ssh_remote_beats_scoped_false_real_git(self, tmp_path: Path) -> None:
        """git urlmatch on the https endpoint git-lfs derives for an ssh remote."""
        import os

        from gitbit.auth import child_env

        (Path(os.environ["HOME"]) / ".gitconfig").write_text(
            '[http "https://gitlab.example.com"]\n\tsslVerify = false\n'
        )
        batch = "https://gitlab.example.com/g/p.git/info/lfs/objects/batch"

        def effective(env: dict[str, str]) -> str:
            return subprocess.run(
                ["git", "config", "--get-urlmatch", "--bool", "http.sslVerify", batch],
                cwd=tmp_path,
                env=env,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()

        assert effective(child_env()) == "false"
        assert effective(lfs_env(child_env(), "git@gitlab.example.com:g/p.git")) == "true"

    def test_lfs_env_forces_endpoint_and_safety_keys(self) -> None:
        env = lfs_env({"A": "1"}, "https://h.example.com/g/p.git")
        ep = "https://h.example.com/g/p.git/info/lfs"
        assert env["A"] == "1"
        assert _git_config(env) == [
            ("lfs.url", ep),
            ("lfs.pushurl", ep),
            ("remote.origin.lfsurl", ep),
            ("remote.origin.lfspushurl", ep),
            (f"http.{ep}.sslVerify", "true"),
            (f"http.{ep}.followRedirects", "false"),
            (f"http.{ep}//.sslVerify", "true"),
            (f"http.{ep}//.followRedirects", "false"),
            ("http.https://h.example.com.sslVerify", "true"),
            ("http.https://h.example.com.followRedirects", "false"),
            ("http.https://h.example.com/.sslVerify", "true"),
            ("http.https://h.example.com/.followRedirects", "false"),
            ("lfs.fetchinclude", ""),
            ("lfs.fetchexclude", ""),
            ("lfs.allowincompletepush", "false"),
            ("lfs.skipdownloaderrors", "false"),
        ]

    def test_push_all_to_dest(self, mocker, tmp_path: Path) -> None:
        mocker.patch("gitbit.git_ops.lfs_available", return_value=True)
        mock_run = mocker.patch("gitbit.git_ops._execute", side_effect=_tls_guard_ok)
        lfs_push_all(str(tmp_path), "git@b:m/r.git", env={}, timeout=120, dry_run=False)
        assert mock_run.call_args[0][0] == ["git", "lfs", "push", "--all", "--", "git@b:m/r.git"]
        assert ("lfs.allowincompletepush", "false") in _git_config(mock_run.call_args.kwargs["env"])

    def test_lfs_available_timeout_is_false(self, mocker) -> None:
        mocker.patch("subprocess.run", side_effect=subprocess.TimeoutExpired(["git"], 10))
        assert lfs_available() is False


# ---------------------------------------------------------------------------
# git version
# ---------------------------------------------------------------------------


class TestGitVersion:
    def test_parses_version(self, mocker) -> None:
        mocker.patch("gitbit.git_ops._execute", return_value=_ok("git version 2.43.0\n"))
        assert git_version() == (2, 43, 0)

    def test_parses_vendor_suffix_and_two_part_version(self, mocker) -> None:
        mocker.patch(
            "gitbit.git_ops._execute", return_value=_ok("git version 2.39 (Apple Git-143)\n")
        )
        assert git_version() == (2, 39, 0)

    def test_unparseable_raises(self, mocker) -> None:
        mocker.patch("gitbit.git_ops._execute", return_value=_ok("something else"))
        with pytest.raises(PrerequisiteError, match="parse"):
            git_version()

    def test_missing_git_raises(self, mocker) -> None:
        mocker.patch("gitbit.git_ops._execute", side_effect=FileNotFoundError)
        with pytest.raises(PrerequisiteError, match="not available"):
            git_version()

    def test_too_old_raises(self, mocker) -> None:
        mocker.patch("gitbit.git_ops._execute", return_value=_ok("git version 2.30.9"))
        with pytest.raises(PrerequisiteError, match="2.31 or later"):
            ensure_git_version()

    def test_new_enough_passes(self, mocker) -> None:
        mocker.patch("gitbit.git_ops._execute", return_value=_ok("git version 2.31.0"))
        ensure_git_version()

    def test_real_git_is_supported(self) -> None:
        ensure_git_version()  # the machine running the tests must satisfy it


# ---------------------------------------------------------------------------
# _run_command hardening
# ---------------------------------------------------------------------------


class TestRunCommandHardening:
    def test_stdin_is_devnull(self, mocker) -> None:
        mock_run = mocker.patch("gitbit.git_ops._execute", return_value=_ok())
        _run_command(["git", "status"])
        assert mock_run.call_args[1]["stdin"] is subprocess.DEVNULL

    def test_registered_secret_never_in_error(self, mocker) -> None:
        register_secret("glpat-never-leak-42")
        mocker.patch(
            "gitbit.git_ops._execute",
            return_value=subprocess.CompletedProcess(
                [], 128, "", "fatal: unable to access 'https://oauth2:glpat-never-leak-42@h/'"
            ),
        )
        with pytest.raises(GitOperationError) as exc:
            _run_command(["git", "push", "https://oauth2:glpat-never-leak-42@h/g.git"])
        assert "glpat-never-leak-42" not in str(exc.value)

    def test_terminal_sequences_in_stderr_are_stripped(self, mocker) -> None:
        """S10(b): git relays server text ('remote: ...') on stderr verbatim."""
        from tests.test_redact import PAYLOAD, assert_clean

        mocker.patch(
            "gitbit.git_ops._execute",
            return_value=subprocess.CompletedProcess([], 1, "", f"remote: {PAYLOAD}\nfatal: x"),
        )
        with pytest.raises(GitOperationError) as exc:
            _run_command(["git", "fetch", "origin"])
        assert_clean(str(exc.value))
        assert "remote: linkred\nfatal: x" in str(exc.value)

    def test_huge_stderr_is_capped(self, mocker) -> None:
        """A server can make git relay any amount of text; only head and tail are kept."""
        from gitbit.redact import MAX_UNTRUSTED_TEXT

        stderr = "remote: start\n" + "remote: spam\n" * 100_000 + "fatal: the real reason"
        mocker.patch(
            "gitbit.git_ops._execute", return_value=subprocess.CompletedProcess([], 1, "", stderr)
        )
        with pytest.raises(GitOperationError) as exc:
            _run_command(["git", "fetch", "origin"])
        message = str(exc.value)
        assert len(message) < MAX_UNTRUSTED_TEXT + 500
        assert "remote: start" in message and message.endswith("fatal: the real reason")
        assert "characters omitted ...]" in message

    CUT_SECRET = "glpat-CUTsecret-0099"

    @pytest.mark.parametrize("edge", ["head", "tail"])
    @pytest.mark.parametrize("offset", [1, 2, 3, 5, 10, 17, 19])
    def test_secret_across_the_cut_is_masked(self, mocker, edge: str, offset: int) -> None:
        """The cap is applied after cleaning: a cut through a registered secret
        never leaves a piece of it (not even 4 characters) unmasked."""
        from gitbit.redact import MAX_UNTRUSTED_TEXT
        from tests.test_redact import longest_secret_run

        register_secret(self.CUT_SECRET)
        half = MAX_UNTRUSTED_TEXT // 2
        total = 3 * MAX_UNTRUSTED_TEXT
        # Put the secret so that the head (first `half` characters) or the
        # tail (last `half`) ends `offset` characters into it.
        at = half - offset if edge == "head" else total - half - offset
        stderr = "." * at + self.CUT_SECRET + "." * (total - at - len(self.CUT_SECRET))
        mocker.patch(
            "gitbit.git_ops._execute", return_value=subprocess.CompletedProcess([], 1, "", stderr)
        )
        with pytest.raises(GitOperationError) as exc:
            _run_command(["git", "fetch", "origin"])
        message = str(exc.value)
        assert "characters omitted ...]" in message
        assert longest_secret_run(message, self.CUT_SECRET) < 4, message

    def test_failure_is_classified_on_the_whole_stderr(self, mocker) -> None:
        """An auth failure in the middle of huge output is still an AuthError (not retried)."""
        from gitbit.git_ops import _retryable_run

        noise = "remote: noise\n" * 15_000  # ~200 KB on each side
        stderr = f"{noise}fatal: Authentication failed for 'https://h/g.git/'\n{noise}"
        mock_run = mocker.patch(
            "gitbit.git_ops._execute", return_value=subprocess.CompletedProcess([], 128, "", stderr)
        )
        with pytest.raises(AuthError) as exc:
            _retryable_run(["git", "fetch", "origin"])
        assert mock_run.call_count == 1
        assert "characters omitted ...]" in str(exc.value)

    @pytest.mark.parametrize(
        "line, error",
        [
            (" ! [remote rejected] main -> main (pre-receive hook declined)", RemoteRejectedError),
            ("fatal: transport 'ext' not allowed", PrerequisiteError),
        ],
    )
    def test_other_failures_are_classified_on_the_whole_stderr(
        self, mocker, line: str, error: type[Exception]
    ) -> None:
        noise = "remote: noise\n" * 15_000
        mocker.patch(
            "gitbit.git_ops._execute",
            return_value=subprocess.CompletedProcess([], 1, "", f"{noise}{line}\n{noise}"),
        )
        with pytest.raises(error):
            _run_command(["git", "push", "origin"])

    @pytest.mark.parametrize("failing", ["config", "grep"])
    def test_huge_stderr_is_capped_in_lfs_checks(self, mocker, failing: str) -> None:
        from gitbit.git_ops import check_lfsconfig, uses_lfs
        from gitbit.redact import MAX_UNTRUSTED_TEXT

        stderr = "x" * (4 * MAX_UNTRUSTED_TEXT) + " the end"
        failed = subprocess.CompletedProcess([], 2, "", stderr)
        if failing == "config":
            mocker.patch("gitbit.git_ops._run_command", side_effect=[_ok(), failed])
            with pytest.raises(GitMirrorError) as exc:
                check_lfsconfig("/nonexistent", SRC)
        else:
            mocker.patch("gitbit.git_ops._run_command", side_effect=[_ok("abc commit\n"), failed])
            with pytest.raises(GitOperationError) as exc:
                uses_lfs("/nonexistent")
        message = str(exc.value)
        assert len(message) < MAX_UNTRUSTED_TEXT + 500
        assert message.endswith(" the end") and "characters omitted ...]" in message

    def test_refused_transport_is_not_retried(self, mocker) -> None:
        """git's protocol allowlist never changes between attempts."""
        from gitbit.exceptions import PrerequisiteError
        from gitbit.git_ops import _retryable_run

        mock_run = mocker.patch(
            "gitbit.git_ops._execute",
            return_value=subprocess.CompletedProcess(
                [], 128, "", "fatal: transport 'ext' not allowed"
            ),
        )
        with pytest.raises(PrerequisiteError, match="transport 'ext' not allowed"):
            _retryable_run(["git", "ls-remote", "--", "ext::x"])
        assert mock_run.call_count == 1

    @pytest.mark.parametrize("index", range(6))
    def test_split_token_in_stderr_is_masked(self, mocker, index: int) -> None:
        from tests.test_redact import SPLIT_TOKEN, SPLITS, assert_no_token

        register_secret(SPLIT_TOKEN)
        mocker.patch(
            "gitbit.git_ops._execute",
            return_value=subprocess.CompletedProcess([], 1, "", f"remote: {SPLITS[index]}"),
        )
        with pytest.raises(GitOperationError) as exc:
            _run_command(["git", "fetch", "origin"])
        assert_no_token(str(exc.value))

    def test_terminal_sequences_from_real_git_are_stripped(self, tmp_path: Path) -> None:
        """A server hook's output, relayed verbatim by real git as 'remote: ...'."""
        from gitbit.auth import build_auth_env, child_env
        from gitbit.exceptions import RemoteRejectedError
        from tests.test_redact import assert_clean

        env = dict(child_env(), GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@x")
        env.update(GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@x")
        src, dest = tmp_path / "src.git", tmp_path / "dest.git"
        subprocess.run(["git", "init", "-q", str(tmp_path / "w")], check=True, env=env)
        subprocess.run(
            ["git", "commit", "-q", "--allow-empty", "-m", "c"],
            cwd=tmp_path / "w",
            check=True,
            env=env,
        )
        subprocess.run(
            ["git", "clone", "-q", "--mirror", str(tmp_path / "w"), str(src)], check=True
        )
        subprocess.run(["git", "init", "-q", "--bare", str(dest)], check=True)
        hook = dest / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nprintf 'deny \\033]0;pwned\\007 \\033[2J\\rx\\n' >&2\nexit 1\n")
        hook.chmod(0o755)
        plain = subprocess.run(
            ["git", "push", str(dest), "+refs/*:refs/*"], cwd=src, capture_output=True, text=True
        )
        assert "remote: deny \x1b]0;pwned\x07" in plain.stderr  # relayed verbatim
        with pytest.raises(RemoteRejectedError) as exc:
            push_mirror(
                str(src),
                str(dest),
                env=build_auth_env(None, child_env(), url=str(dest)),
                timeout=60,
                dry_run=False,
            )
        assert_clean(str(exc.value))
        assert "remote: deny" in str(exc.value)

    def test_check_false_returns_nonzero_result(self, mocker) -> None:
        mocker.patch(
            "gitbit.git_ops._execute", return_value=subprocess.CompletedProcess([], 1, "", "")
        )
        assert _run_command(["git", "grep"], check=False).returncode == 1


# ---------------------------------------------------------------------------
# gc_mirror
# ---------------------------------------------------------------------------


class TestGcMirror:
    def test_calls_git_gc_auto(self, mocker, tmp_path: Path) -> None:
        mock_run = mocker.patch("gitbit.git_ops._execute")
        mock_run.return_value = subprocess.CompletedProcess([], 0, "", "")
        gc_mirror(str(tmp_path))
        args = mock_run.call_args[0][0]
        assert "gc" in args
        assert "--auto" in args

    def test_failure_does_not_raise(self, mocker, tmp_path: Path) -> None:
        mock_run = mocker.patch("gitbit.git_ops._execute")
        mock_run.return_value = subprocess.CompletedProcess([], 1, "", "error")
        # Should NOT raise; gc failure is non-fatal
        gc_mirror(str(tmp_path))


class TestNameRegexesUseFullmatch:
    @pytest.mark.parametrize(
        "key, endpoint",
        [
            ("lfs.url", True),
            ("remote.origin.lfspushurl", True),
            ("lfs.url\n", False),  # '$' with match() would accept this
            ("lfs.urlx", False),
            ("xlfs.url", False),
        ],
    )
    def test_lfs_endpoint_key(self, key: str, endpoint: bool) -> None:
        from gitbit.git_ops import _LFS_ENDPOINT_KEY_RE

        assert bool(_LFS_ENDPOINT_KEY_RE.fullmatch(key)) is endpoint


class TestIsGitlabNotFound:
    """migrate._destination_refs reads GitLab's ambiguous not-found answer from the
    GitOperationError message that _command_error builds (review SEC1 round 1)."""

    @pytest.mark.parametrize(
        "stderr, expected",
        [
            (
                "remote: The project you were looking for could not be found or you don't "
                "have permission to view it.\nfatal: repository 'https://g/x.wiki.git/' not found",
                True,
            ),
            (
                "ERROR: The project you were looking for could not be found or you don't "
                "have permission to view it.",
                True,
            ),
            ("fatal: unable to access 'https://g/x.git/': timed out", False),
        ],
    )
    def test_reads_the_stderr_part_of_the_message(self, stderr: str, expected: bool) -> None:
        from gitbit import git_ops

        result = subprocess.CompletedProcess(["git"], 128, "", stderr)
        error = git_ops._command_error(result, "git ls-remote -- https://g/x.wiki.git")
        assert type(error) is GitOperationError
        assert git_ops.is_gitlab_not_found(error) is expected


class TestRemoteNotFound:
    """Lab: a missing repository (wiki without pages, project without commits)
    was retried 5 times with backoff (about 40 s each) although git's answer
    never changes. Only git's and GitLab's exact 'does not exist' phrasings are
    a RemoteNotFoundError (one attempt); anything ambiguous stays an error."""

    @pytest.mark.parametrize(
        "stderr",
        [
            # Seen in the lab (push to / ls-remote of an imported empty project).
            "remote: A repository for this project does not exist yet.\n"
            "fatal: Could not read from remote repository.",
            # git's http transport on HTTP 404 (proven with real git below).
            "fatal: repository 'https://gitlab.example.com/g/p.wiki.git/' not found",
            # git on a local path or a plain ssh server (proven with real git below).
            "fatal: '/srv/git/p.git' does not appear to be a git repository\n"
            "fatal: Could not read from remote repository.",
        ],
    )
    def test_confirmed_not_found_is_not_retried(self, mocker, stderr: str) -> None:
        from gitbit.exceptions import RemoteNotFoundError

        mock_run = mocker.patch(
            "gitbit.git_ops._execute",
            return_value=subprocess.CompletedProcess(["git"], 128, "", stderr),
        )
        mocker.patch("gitbit.git_ops.ensure_tls_verification")
        with pytest.raises(RemoteNotFoundError) as exc:
            ls_remote(SRC, env={}, timeout=30)
        assert mock_run.call_count == 1
        assert not isinstance(exc.value, GitOperationError)

    @pytest.mark.parametrize(
        "stderr",
        [
            # GitLab says this for a missing project AND for one the token may not
            # read: not a confirmed "does not exist", so never read as empty.
            "remote: The project you were looking for could not be found or you don't have "
            "permission to view it.\nfatal: repository 'https://h/g/p.git/' not found",
            "remote: The project you were looking for could not be found or you don't have "
            "permission to view it.\nfatal: Could not read from remote repository.",
            "error: RPC failed; curl 22 The requested URL returned error: 404",
            "warning: object could not be found in pack; fatal: early EOF",
            "remote: see https://docs/repository not found-faq\nfatal: early EOF",
        ],
    )
    def test_ambiguous_or_unanchored_texts_are_not_not_found(self, mocker, stderr: str) -> None:
        mocker.patch(
            "gitbit.git_ops._execute",
            return_value=subprocess.CompletedProcess(["git"], 128, "", stderr),
        )
        with pytest.raises(GitOperationError):
            _run_command(["git", "ls-remote"])

    def test_authentication_failure_wins_over_not_found(self, mocker) -> None:
        mocker.patch(
            "gitbit.git_ops._execute",
            return_value=subprocess.CompletedProcess(
                ["git"],
                128,
                "",
                "fatal: Authentication failed for 'https://h/x.git/'\n"
                "fatal: repository 'https://h/x.git/' not found",
            ),
        )
        with pytest.raises(AuthError):
            _run_command(["git", "ls-remote"])

    def test_rejected_push_wins_over_not_found(self, mocker) -> None:
        mocker.patch(
            "gitbit.git_ops._execute",
            return_value=subprocess.CompletedProcess(
                ["git"],
                1,
                "",
                " ! [remote rejected] main -> main (pre-receive hook declined)\n"
                "remote: A repository for this project does not exist yet.",
            ),
        )
        with pytest.raises(RemoteRejectedError):
            _run_command(["git", "push"])

    def test_other_failures_are_still_retried(self, mocker) -> None:
        mock_run = mocker.patch(
            "gitbit.git_ops._execute",
            return_value=subprocess.CompletedProcess(["git"], 128, "", "fatal: early EOF"),
        )
        mocker.patch("gitbit.git_ops.ensure_tls_verification")
        with pytest.raises(GitOperationError):
            ls_remote(SRC, env={}, timeout=30)
        assert mock_run.call_count == 5


class TestRetryLimits:
    """Audit M4: every GitOperationError was retried 5 times, a timeout too, so one git
    step could take 5 x timeout plus backoff (~26 min with sync's 300 s, ~5 h with
    migrate's 3600 s), and a full disk was retried as well."""

    def test_a_timeout_is_retried_once_only(self, mocker) -> None:
        from gitbit.git_ops import _retryable_run

        mock_run = mocker.patch(
            "gitbit.git_ops._execute", side_effect=subprocess.TimeoutExpired(["git"], 30)
        )
        with pytest.raises(GitOperationError, match="timed out after 30s"):
            _retryable_run(["git", "fetch", "origin"], timeout=30)
        assert mock_run.call_count == 2

    def test_a_timeout_then_success(self, mocker) -> None:
        from gitbit.git_ops import _retryable_run

        mock_run = mocker.patch(
            "gitbit.git_ops._execute",
            side_effect=[subprocess.TimeoutExpired(["git"], 30), _ok()],
        )
        assert _retryable_run(["git", "fetch", "origin"], timeout=30).returncode == 0
        assert mock_run.call_count == 2

    def test_a_timeout_after_other_failures_ends_the_retries(self, mocker) -> None:
        from gitbit.git_ops import _retryable_run

        eof = subprocess.CompletedProcess(["git"], 128, "", "fatal: early EOF")
        mock_run = mocker.patch(
            "gitbit.git_ops._execute",
            side_effect=[eof, eof, subprocess.TimeoutExpired(["git"], 30), eof, eof],
        )
        with pytest.raises(GitOperationError, match="timed out"):
            _retryable_run(["git", "fetch", "origin"], timeout=30)
        assert mock_run.call_count == 3  # a timeout is not retried after a retry

    @pytest.mark.parametrize(
        "stderr",
        [
            "error: unable to write file objects/pack/tmp_pack_x: No space left on device\n"
            "fatal: index-pack failed",
            "fatal: sha1 file '<stdout>' write error: No space left on device",
            "remote: Counting objects: 3\nerror: unable to write sha1 filename x: "
            "No space left on device",
        ],
    )
    def test_no_space_left_is_permanent(self, mocker, stderr: str) -> None:
        from gitbit.git_ops import _retryable_run

        mock_run = mocker.patch(
            "gitbit.git_ops._execute",
            return_value=subprocess.CompletedProcess(["git"], 128, "", stderr),
        )
        with pytest.raises(DiskSpaceError, match="No space left on device on this machine") as e:
            _retryable_run(["git", "fetch", "origin"])
        assert mock_run.call_count == 1
        assert "free disk space" in str(e.value)
        assert not isinstance(e.value, GitOperationError)

    @pytest.mark.parametrize(
        "stderr",
        [
            "remote: fatal: write error: No space left on device",
            "remote:    error: No space left on device\nfatal: the remote end hung up",
            # A protocol ERR packet: the server's own text after git's prefix.
            "fatal: remote error: write error: No space left on device",
            "Fatal: Remote Error:   No space left on device",  # matched case-insensitively
        ],
    )
    def test_server_text_cannot_make_a_failure_permanent(self, mocker, stderr: str) -> None:
        """Security review of the M4 fix: text a server sends ('remote:' lines) must not
        turn a retryable failure into a permanent local-disk error. Only git's own lines
        about this machine count; a full disk on the server stays an ordinary, retried
        failure (it fails fast, so the retries cost only the backoff)."""
        from gitbit.git_ops import _retryable_run

        mock_run = mocker.patch(
            "gitbit.git_ops._execute",
            return_value=subprocess.CompletedProcess(["git"], 128, "", stderr),
        )
        with pytest.raises(GitOperationError, match="No space left on device"):
            _retryable_run(["git", "fetch", "origin"])
        assert mock_run.call_count == 5

    def test_no_space_left_during_a_clone_is_not_retried(self, mocker, tmp_path: Path) -> None:
        def fake(cmd, **kwargs):
            if cmd[1] == "fetch":
                return subprocess.CompletedProcess(cmd, 128, "", "fatal: No space left on device")
            return _ok()

        mock_run = mocker.patch("gitbit.git_ops._execute", side_effect=fake)
        with pytest.raises(DiskSpaceError):
            clone_mirror("git@h:o/r.git", str(tmp_path / "r"), env={}, timeout=60, dry_run=False)
        assert [c[0][0][1] for c in mock_run.call_args_list].count("fetch") == 1
        assert not (tmp_path / PARTIAL_DIR / "r").exists()

    def test_other_classifications_keep_their_priority(self, mocker) -> None:
        # A refused push whose server also ran out of space stays a rejection.
        mocker.patch(
            "gitbit.git_ops._execute",
            return_value=subprocess.CompletedProcess(
                ["git"],
                1,
                "",
                "remote: error: No space left on device\n"
                " ! [remote rejected] main -> main (unpacker error)",
            ),
        )
        with pytest.raises(RemoteRejectedError):
            _run_command(["git", "push"])


class TestRemoteNotFoundRealGit:
    """The not-found texts above, produced by real git."""

    def test_missing_local_repository(self, tmp_path: Path) -> None:
        from gitbit.exceptions import RemoteNotFoundError

        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        with pytest.raises(RemoteNotFoundError, match="does not appear to be a git repository"):
            ls_remote(str(tmp_path / "missing.git"), env=env, timeout=30)

    def test_http_404(self, mocker) -> None:
        mocker.patch("gitbit.git_ops.ensure_tls_verification")  # plain http test server
        from http.server import BaseHTTPRequestHandler

        from gitbit.exceptions import RemoteNotFoundError
        from tests import servers

        hits: list[str] = []

        class NotFound(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                hits.append(self.path)
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args: object) -> None:
                pass

        with servers.serve(NotFound) as server:
            url = f"http://127.0.0.1:{server.server_port}/g/p.wiki.git"
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            with pytest.raises(RemoteNotFoundError, match=r"repository '.*' not found"):
                ls_remote(url, env=env, timeout=30)
        assert len(hits) == 1  # one attempt


class TestRemoteForbiddenRealGit:
    """Real git against a server that answers like GitLab's git HTTP controller
    for an archived project: HTTP 403, text/plain body with the reason."""

    @pytest.mark.parametrize("status, error", [(403, "forbidden"), (401, "auth")])
    def test_http_status_from_real_git(self, mocker, status: int, error: str) -> None:
        mocker.patch("gitbit.git_ops.ensure_tls_verification")  # plain http test server
        from http.server import BaseHTTPRequestHandler

        from gitbit.exceptions import RemoteForbiddenError
        from tests import servers

        hits: list[str] = []

        class Refusing(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                hits.append(self.path)
                body = b"You can't push code to an archived project."
                self.send_response(status)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                pass

        with servers.serve(Refusing) as server:
            url = f"http://127.0.0.1:{server.server_port}/g/app.git"
            # No credentials: git asks for none (prompting is off) and reports the 401.
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            env["GIT_TERMINAL_PROMPT"] = "0"
            expected = RemoteForbiddenError if error == "forbidden" else AuthError
            with pytest.raises(expected) as exc:
                ls_remote(url, env=env, timeout=30)
        message = str(exc.value)
        if error == "forbidden":
            assert message.startswith(
                "Permission denied by the server (HTTP 403): \"You can't push code to an "
                'archived project." (exit 128): '
            ), message
        else:
            assert message.startswith("Authentication failed"), message
        assert len(hits) == 1  # one attempt: neither is retried
