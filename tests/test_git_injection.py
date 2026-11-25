"""Real-git tests for argument injection and transport restrictions (S6).

Config validation refuses option-like and ext::/fd:: URLs (test_config.py);
these tests bypass it on purpose and prove that the git layer holds on its
own: gitbit's environment only allows the https, http and ssh transports
(plus file, for a remote that is itself a local path or file:// URL), and
every user-controlled URL or path reaches git after '--'.
Each test first shows the threat with plain git where that is meaningful.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from gitbit import git_ops
from gitbit.auth import NETWORK_PROTOCOLS, allowed_protocols, build_auth_env, child_env
from gitbit.exceptions import GitMirrorError, GitOperationError, PrerequisiteError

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


def _forced(env: dict[str, str]) -> list[tuple[str, str]]:
    count = int(env["GIT_CONFIG_COUNT"])
    return [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(count)]


class TestProtocolAllowlist:
    """S6(b): only https, http, ssh (and file for a local remote), whatever git config says."""

    @pytest.mark.parametrize("url", ["/srv/p.git", "rel/p.git", "file:///srv/p.git", "FILE:///x"])
    def test_environment_for_a_local_remote(self, url: str) -> None:
        env = build_auth_env(None, {}, url=url)
        assert env["GIT_ALLOW_PROTOCOL"] == "https:http:ssh:file"
        assert NETWORK_PROTOCOLS == ("https", "http", "ssh")
        assert allowed_protocols(url) == ("https", "http", "ssh", "file")
        assert _forced(env)[-5:] == [
            ("protocol.allow", "never"),
            ("protocol.https.allow", "always"),
            ("protocol.http.allow", "always"),
            ("protocol.ssh.allow", "always"),
            ("protocol.file.allow", "always"),
        ]

    @pytest.mark.parametrize(
        "url",
        [
            "https://gitlab.example.com/g/p.git",
            "http://gitlab.example.com/g/p.git",
            "ssh://git@gitlab.example.com/g/p.git",
            "git@gitlab.example.com:g/p.git",
            None,  # no remote known: nothing local is allowed
        ],
    )
    def test_no_file_transport_for_other_remotes(self, url: str | None) -> None:
        """file is not even given the 'user' tier: protocol.allow=never covers it."""
        env = build_auth_env(None, {}, url=url)
        assert env["GIT_ALLOW_PROTOCOL"] == "https:http:ssh"
        forced = _forced(env)
        assert not any(key.startswith("protocol.file") for key, _ in forced)
        assert forced[-4:] == [
            ("protocol.allow", "never"),
            ("protocol.https.allow", "always"),
            ("protocol.http.allow", "always"),
            ("protocol.ssh.allow", "always"),
        ]

    def test_inherited_allow_protocol_is_replaced(self) -> None:
        env = build_auth_env(None, {"GIT_ALLOW_PROTOCOL": "ext:file"}, url="https://h/p.git")
        assert env["GIT_ALLOW_PROTOCOL"] == "https:http:ssh"

    @pytest.mark.parametrize("planted", [False, True])
    def test_https_remote_cannot_reach_a_local_repository(
        self, source: Path, monkeypatch: pytest.MonkeyPatch, planted: bool
    ) -> None:
        """A url.<file://...>.insteadOf rewrite fails at git's protocol check (guard bypassed)."""
        url = "https://gitlab.example.com/g/p.git"
        for target in (source.as_uri(), str(source)):
            subprocess.run(
                ["git", "config", "--global", f"url.{target}.insteadOf", url], check=True
            )
            if planted:  # a config file trying to re-allow the transport
                subprocess.run(
                    ["git", "config", "--global", "protocol.file.allow", "always"], check=True
                )
            # The threat: plain git follows the rewrite to the local repository.
            plain = subprocess.run(
                ["git", "ls-remote", url], env=child_env(), capture_output=True, text=True
            )
            assert "refs/heads/main" in plain.stdout
            # Layer 2 (ensure_tls_verification) would refuse the rewrite first;
            # bypass it to prove the protocol layer holds on its own.
            monkeypatch.setattr(git_ops, "ensure_tls_verification", lambda *a, **k: None)
            env = build_auth_env(None, child_env(), url=url)
            with pytest.raises(PrerequisiteError, match="transport 'file' not allowed"):
                git_ops.ls_remote(url, env=env, timeout=30)
            subprocess.run(["git", "config", "--global", "--remove-section", f"url.{target}"])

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
        with pytest.raises(PrerequisiteError, match="not allowed"):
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
        with pytest.raises(PrerequisiteError, match="transport 'ext' not allowed"):
            git_ops.ls_remote(url, env=env, timeout=30)
        assert not marker.exists()

    @pytest.mark.parametrize("url", ["fd::3", "git://127.0.0.1:1/p.git", "foo::bar"])
    def test_other_transports_refused(self, url: str) -> None:
        with pytest.raises(PrerequisiteError, match="not allowed"):
            git_ops.ls_remote(url, env=build_auth_env(None, child_env(), url=url), timeout=30)

    def test_local_path_containing_scheme_separator_is_local(self, tmp_path: Path) -> None:
        """'/x/a://b' has no valid scheme before '://', so gitbit classifies it as a path.

        git itself does not open such a path: it takes '/x/a' as a remote-helper
        name and fails with "protocol ... is not supported", with or without
        gitbit's environment, so the file transport is never what refuses it.
        """
        repo = tmp_path / "a:" / "b"
        repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "--bare", str(repo)], check=True)
        url = f"{tmp_path}/a://b"
        assert allowed_protocols(url)[-1] == "file"
        assert allowed_protocols("relative/a://b")[-1] == "file"
        assert "file" not in allowed_protocols("https://h/a://b")
        assert "file" not in allowed_protocols("git@h:a://b")
        plain = subprocess.run(["git", "ls-remote", "--", url], capture_output=True, text=True)
        assert "is not supported" in plain.stderr
        with pytest.raises(GitOperationError, match="is not supported"):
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


def _mirror(tmp_path: Path, source: Path) -> Path:
    """A bare mirror of `source` (origin = source), made with plain git."""
    mirror = tmp_path / "m.git"
    subprocess.run(["git", "clone", "-q", "--mirror", str(source), str(mirror)], check=True)
    return mirror


def _local_env(url: str) -> dict[str, str]:
    return build_auth_env(None, child_env(), url=url)


class TestEndOfOptions:
    """S6(c): user-controlled URLs and paths reach git after '--', never as options."""

    def test_ls_remote(self, tmp_path: Path, source: Path, monkeypatch) -> None:
        marker = tmp_path / "pwned"
        value = f"--upload-pack=touch {marker}"
        # The threat: in a repository with a default remote (as clone_mirror's
        # staging repo), the value is an option and git runs the command.
        mirror = _mirror(tmp_path, source)
        subprocess.run(
            ["git", "ls-remote", value], cwd=mirror, env=child_env(), capture_output=True
        )
        assert marker.exists()
        marker.unlink()
        monkeypatch.chdir(mirror)
        with pytest.raises(GitOperationError) as exc:
            git_ops.ls_remote(value, env=_local_env(value), timeout=30)
        assert not marker.exists()
        assert "strange pathname" in str(exc.value)  # read as a repository

    def test_fetch_mirror_stores_the_value_as_url(self, tmp_path: Path, source: Path) -> None:
        mirror = _mirror(tmp_path, source)
        value = "-oProxyCommand=x"
        plain = subprocess.run(
            ["git", "remote", "set-url", "origin", value],
            cwd=mirror,
            capture_output=True,
            text=True,
        )
        assert plain.returncode != 0 and "unknown switch" in plain.stderr  # parsed as an option
        with pytest.raises(GitOperationError, match="strange pathname"):
            git_ops.fetch_mirror(
                str(mirror), value, env=_local_env(value), timeout=30, dry_run=False
            )
        url = subprocess.run(
            ["git", "config", "remote.origin.url"], cwd=mirror, capture_output=True, text=True
        )
        assert url.stdout.strip() == value  # set-url took it as the new URL

    def test_push_mirror(self, tmp_path: Path, source: Path) -> None:
        mirror = _mirror(tmp_path, source)
        marker = tmp_path / "pwned"
        value = f"--receive-pack=touch {marker}"
        with pytest.raises(GitOperationError) as exc:
            git_ops.push_mirror(
                str(mirror), value, env=_local_env(value), timeout=30, dry_run=False
            )
        assert not marker.exists()
        assert "strange pathname" in str(exc.value)

    def test_lfs_push_all(self, tmp_path: Path, source: Path) -> None:
        mirror = _mirror(tmp_path, source)
        value = "-oFoo"
        plain = subprocess.run(
            ["git", "lfs", "push", "--all", value], cwd=mirror, capture_output=True, text=True
        )
        assert plain.returncode != 0 and "flag" in plain.stderr  # parsed as an option
        with pytest.raises(GitOperationError, match="Invalid remote name"):
            git_ops.lfs_push_all(
                str(mirror), value, env=_local_env(value), timeout=30, dry_run=False
            )

    def test_bundle_list_heads(self, tmp_path: Path, source: Path, monkeypatch) -> None:
        from gitbit.archive import _bundle_heads

        monkeypatch.chdir(tmp_path)
        bundle = "-x.bundle"
        subprocess.run(
            ["git", "bundle", "create", str(tmp_path / bundle), "--all"],
            cwd=source,
            check=True,
            capture_output=True,
        )
        plain = subprocess.run(
            ["git", "bundle", "list-heads", bundle], capture_output=True, text=True
        )
        assert plain.returncode != 0  # parsed as an option
        assert "refs/heads/main" in _bundle_heads(bundle)

    def test_mirror_origin_url_file_option_takes_any_path(
        self, tmp_path: Path, source: Path, monkeypatch
    ) -> None:
        """--file consumes its value even when it starts with '-' (no '--' needed)."""
        mirror = _mirror(tmp_path, source)
        os.rename(mirror, tmp_path / "-m.git")
        monkeypatch.chdir(tmp_path)
        assert git_ops.mirror_origin_url("-m.git") == str(source)

    def test_clone_mirror_paths_and_head(self, tmp_path: Path, source: Path, monkeypatch) -> None:
        """init gets its directory after '--', symbolic-ref its ref; a relative '-' path works."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(git_ops, "check_disk_space", lambda *a, **k: None)
        url = str(source)
        git_ops.clone_mirror(url, "-clone", env=_local_env(url), timeout=30, dry_run=False)
        head = subprocess.run(
            ["git", "symbolic-ref", "HEAD"], cwd=tmp_path / "-clone", capture_output=True, text=True
        )
        assert head.stdout.strip() == "refs/heads/main"
