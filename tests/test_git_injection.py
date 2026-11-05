"""Real-git tests for argument injection and transport restrictions (S6).

Config validation refuses option-like and ext::/fd:: URLs (test_config.py);
these tests bypass it on purpose and prove that the git layer holds on its
own: gitbit's environment only allows the https, http, ssh and file
transports, and every user-controlled URL or path reaches git after '--'.
Each test first shows the threat with plain git where that is meaningful.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gitbit import git_ops
from gitbit.auth import ALLOWED_PROTOCOLS, build_auth_env, child_env
from gitbit.exceptions import GitMirrorError, GitOperationError

_GIT_ID = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


@pytest.fixture(autouse=True)
def _single_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    from tenacity import stop_after_attempt

    monkeypatch.setitem(git_ops._RETRY_POLICY, "stop", stop_after_attempt(1))


@pytest.fixture()
def source(tmp_path: Path) -> Path:
    """A non-bare repository with one commit on 'main'."""
    work = tmp_path / "src"
    work.mkdir()
    env = dict(child_env(), **_GIT_ID)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=work, check=True, env=env)
    subprocess.run(
        ["git", "commit", "-q", "--allow-empty", "-m", "c"], cwd=work, check=True, env=env
    )
    return work


def _ext_url(marker: Path) -> str:
    """An ext:: URL whose command creates `marker` (git turns '% ' into a space)."""
    return f"ext::sh -c touch% {marker}"


class TestProtocolAllowlist:
    """S6(b): only https, http, ssh and file transports, whatever git config says."""

    def test_environment(self) -> None:
        env = build_auth_env(None, {}, url="/srv/p.git")
        assert env["GIT_ALLOW_PROTOCOL"] == "https:http:ssh:file"
        assert ALLOWED_PROTOCOLS == ("https", "http", "ssh", "file")
        count = int(env["GIT_CONFIG_COUNT"])
        forced = [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(count)]
        assert forced[-5:] == [
            ("protocol.allow", "never"),
            ("protocol.https.allow", "always"),
            ("protocol.http.allow", "always"),
            ("protocol.ssh.allow", "always"),
            ("protocol.file.allow", "always"),
        ]

    def test_inherited_allow_protocol_is_replaced(self) -> None:
        env = build_auth_env(None, {"GIT_ALLOW_PROTOCOL": "ext"}, url="/srv/p.git")
        assert env["GIT_ALLOW_PROTOCOL"] == "https:http:ssh:file"

    def test_ext_transport_runs_a_command_in_plain_git(self, tmp_path: Path) -> None:
        """The threat: once a config file allows ext, git runs the URL's command."""
        threat = tmp_path / "threat"
        subprocess.run(["git", "config", "--global", "protocol.ext.allow", "always"], check=True)
        subprocess.run(["git", "ls-remote", _ext_url(threat)], env=child_env(), capture_output=True)
        assert threat.exists()

    @pytest.mark.parametrize("prefix", ["ext", "EXT", "Ext"])
    def test_ext_transport_never_runs_its_command(self, tmp_path: Path, prefix: str) -> None:
        marker = tmp_path / "pwned"
        url = _ext_url(marker).replace("ext::", f"{prefix}::", 1)
        with pytest.raises(GitOperationError, match="not allowed"):
            git_ops.ls_remote(url, env=build_auth_env(None, child_env(), url=url), timeout=30)
        assert not marker.exists()

    def test_planted_protocol_policy_cannot_reenable_ext(self, tmp_path: Path) -> None:
        """protocol.<name>.allow beats protocol.allow; GIT_ALLOW_PROTOCOL beats both."""
        subprocess.run(["git", "config", "--global", "protocol.ext.allow", "always"], check=True)
        marker = tmp_path / "pwned"
        url = _ext_url(marker)
        env = build_auth_env(None, child_env(), url=url)
        config_only = {k: v for k, v in env.items() if k != "GIT_ALLOW_PROTOCOL"}
        # The GIT_CONFIG_* allowlist alone loses to the planted per-protocol key.
        subprocess.run(["git", "ls-remote", url], env=config_only, capture_output=True)
        assert marker.exists()
        marker.unlink()
        with pytest.raises(GitOperationError, match="transport 'ext' not allowed"):
            git_ops.ls_remote(url, env=env, timeout=30)
        assert not marker.exists()

    @pytest.mark.parametrize("url", ["fd::3", "git://127.0.0.1:1/p.git", "foo::bar"])
    def test_other_transports_refused(self, url: str) -> None:
        with pytest.raises(GitOperationError, match="not allowed"):
            git_ops.ls_remote(url, env=build_auth_env(None, child_env(), url=url), timeout=30)

    def test_local_path_and_file_url_allowed(self, source: Path) -> None:
        for url in (str(source), source.as_uri()):
            refs = git_ops.ls_remote(
                url, env=build_auth_env(None, child_env(), url=url), timeout=30
            )
            assert "refs/heads/main" in refs

    @pytest.mark.parametrize(
        "url",
        [
            "git@gitlab.example.com:g/p.git",
            "ssh://git@gitlab.example.com/g/p.git",
            "git+ssh://git@gitlab.example.com/g/p.git",
            "ssh+git://git@gitlab.example.com/g/p.git",
        ],
    )
    def test_ssh_remotes_use_the_ssh_transport(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str
    ) -> None:
        """scp-like and every ssh URL spelling is git's 'ssh' protocol, so it is allowed."""
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        log = tmp_path / "ssh.log"
        fake = bin_dir / "ssh"
        fake.write_text(f'#!/bin/sh\necho "$@" >> {log}\nexit 1\n')
        fake.chmod(0o755)
        monkeypatch.setenv("GIT_SSH_COMMAND", str(fake))
        env = build_auth_env(None, child_env(), url=url)
        with pytest.raises(GitMirrorError):
            git_ops.ls_remote(url, env=env, timeout=30)
        assert "gitlab.example.com" in log.read_text()
        assert "git-upload-pack" in log.read_text()
