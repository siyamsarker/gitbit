"""Tests for gitbit.auth."""

from __future__ import annotations

import shlex
import subprocess

import pytest

from gitbit.auth import TOKEN_ENV_VAR, build_auth_env, read_token, safe_url
from gitbit.config import AuthConfig
from gitbit.exceptions import AuthError
from gitbit.redact import redact


class TestBuildAuthEnv:
    def test_no_auth_returns_copy_with_prompts_disabled(self) -> None:
        base = {"PATH": "/usr/bin", "HOME": "/home/user"}
        result = build_auth_env(None, base)
        assert result is not base  # must be a copy
        assert result["PATH"] == "/usr/bin"
        assert result["GIT_TERMINAL_PROMPT"] == "0"
        assert "BatchMode=yes" in result["GIT_SSH_COMMAND"]

    def test_ssh_with_private_key_sets_git_ssh_command(self) -> None:
        auth = AuthConfig(type="ssh", private_key="/home/user/.ssh/id_ed25519")
        result = build_auth_env(auth, {"PATH": "/usr/bin"})
        cmd = result["GIT_SSH_COMMAND"]
        assert cmd.startswith("ssh -i /home/user/.ssh/id_ed25519 ")
        assert "IdentitiesOnly=yes" in cmd
        assert "StrictHostKeyChecking=accept-new" in cmd
        assert "BatchMode=yes" in cmd

    def test_ssh_key_path_is_shell_quoted(self) -> None:
        auth = AuthConfig(type="ssh", private_key="/keys/my key;rm -rf")
        cmd = build_auth_env(auth, {})["GIT_SSH_COMMAND"]
        assert "'/keys/my key;rm -rf'" in cmd

    def test_ssh_without_private_key_keeps_user_command_in_batch_mode(self) -> None:
        auth = AuthConfig(type="ssh", private_key=None)
        result = build_auth_env(auth, {"GIT_SSH_COMMAND": "ssh -p 2222"})
        assert result["GIT_SSH_COMMAND"].startswith("ssh -p 2222 ")
        assert "BatchMode=yes" in result["GIT_SSH_COMMAND"]

    def test_default_host_key_policy_is_accept_new(self) -> None:
        for auth in (None, AuthConfig(type="ssh"), AuthConfig(type="ssh", private_key="/k")):
            cmd = build_auth_env(auth, {})["GIT_SSH_COMMAND"]
            assert "-o StrictHostKeyChecking=accept-new" in cmd
            assert "UserKnownHostsFile" not in cmd

    def test_strict_host_key_policy_and_known_hosts_file(self) -> None:
        auth = AuthConfig(
            type="ssh",
            private_key="/k",
            ssh_host_key_policy="yes",
            known_hosts_file="/etc/gitbit/known hosts",
        )
        cmd = build_auth_env(auth, {})["GIT_SSH_COMMAND"]
        assert "-o StrictHostKeyChecking=yes" in cmd
        assert "accept-new" not in cmd
        assert "-o UserKnownHostsFile='/etc/gitbit/known hosts'" in cmd
        assert shlex.split(cmd)[-1] == "BatchMode=yes"

    def test_real_ssh_parses_generated_command(self) -> None:
        """`ssh -G` prints the effective options without connecting anywhere."""
        auth = AuthConfig(
            type="ssh",
            private_key="/keys/id key",
            ssh_host_key_policy="yes",
            known_hosts_file="/etc/known hosts",
        )
        cmd = build_auth_env(auth, {})["GIT_SSH_COMMAND"]
        out = subprocess.run(
            ["sh", "-c", f"{cmd} -G example.invalid"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        assert "stricthostkeychecking true" in out  # 'yes'
        assert "batchmode yes" in out
        assert "identitiesonly yes" in out
        assert any(line.startswith("userknownhostsfile ") and "known hosts" in line for line in out)

    def test_known_hosts_file_without_key_keeps_user_command(self) -> None:
        auth = AuthConfig(type="ssh", ssh_host_key_policy="yes", known_hosts_file="/kh")
        cmd = build_auth_env(auth, {"GIT_SSH_COMMAND": "ssh -p 2222"})["GIT_SSH_COMMAND"]
        assert cmd.startswith("ssh -p 2222 ")
        assert "-o StrictHostKeyChecking=yes -o UserKnownHostsFile=/kh" in cmd

    def test_https_sets_credential_helper_not_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MY_TOKEN", "glpat-abcdef")
        auth = AuthConfig(type="https", token_env="MY_TOKEN")
        result = build_auth_env(auth, {"PATH": "/usr/bin"})
        assert result[TOKEN_ENV_VAR] == "glpat-abcdef"
        assert result["GITBIT_GIT_USERNAME"] == "oauth2"
        assert result["GIT_CONFIG_COUNT"] == "2"
        assert result["GIT_CONFIG_KEY_0"] == "credential.helper"
        assert result["GIT_CONFIG_VALUE_0"] == ""  # resets configured helpers
        assert result["GIT_CONFIG_KEY_1"] == "credential.helper"
        # The token itself is never baked into the helper or any config value.
        assert "glpat-abcdef" not in result["GIT_CONFIG_VALUE_1"]

    def test_https_custom_username(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MY_TOKEN", "glpat-abcdef")
        auth = AuthConfig(type="https", token_env="MY_TOKEN", username="deployer")
        assert build_auth_env(auth, {})["GITBIT_GIT_USERNAME"] == "deployer"

    def test_https_appends_to_existing_git_config_entries(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MY_TOKEN", "glpat-abcdef")
        base = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "a.b", "GIT_CONFIG_VALUE_0": "c"}
        result = build_auth_env(AuthConfig(type="https", token_env="MY_TOKEN"), base)
        assert result["GIT_CONFIG_COUNT"] == "3"
        assert result["GIT_CONFIG_KEY_0"] == "a.b"
        assert result["GIT_CONFIG_KEY_2"] == "credential.helper"

    def test_https_invalid_existing_count_starts_at_zero(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MY_TOKEN", "glpat-abcdef")
        result = build_auth_env(
            AuthConfig(type="https", token_env="MY_TOKEN"), {"GIT_CONFIG_COUNT": "x"}
        )
        assert result["GIT_CONFIG_COUNT"] == "2"

    def test_ca_bundle_sets_git_ssl_cainfo(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MY_TOKEN", "glpat-abcdef")
        auth = AuthConfig(type="https", token_env="MY_TOKEN", ca_bundle="/etc/ca.pem")
        assert build_auth_env(auth, {})["GIT_SSL_CAINFO"] == "/etc/ca.pem"
        assert "GIT_SSL_CAINFO" not in build_auth_env(None, {})

    def test_https_missing_token_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("NOPE_TOKEN", raising=False)
        with pytest.raises(AuthError, match="NOPE_TOKEN"):
            build_auth_env(AuthConfig(type="https", token_env="NOPE_TOKEN"), {})

    def test_does_not_mutate_base_env(self) -> None:
        auth = AuthConfig(type="ssh", private_key="/tmp/key")
        base = {"PATH": "/usr/bin"}
        build_auth_env(auth, base)
        assert base == {"PATH": "/usr/bin"}

    def test_credential_helper_answers_git(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """End-to-end: real `git credential fill` gets the token from the helper."""
        monkeypatch.setenv("MY_TOKEN", "glpat-e2e-token")
        env = build_auth_env(
            AuthConfig(type="https", token_env="MY_TOKEN"),
            {"PATH": __import__("os").environ["PATH"], "HOME": "/nonexistent"},
        )
        out = subprocess.run(
            ["git", "credential", "fill"],
            input="protocol=https\nhost=gitlab.example.com\n\n",
            capture_output=True,
            text=True,
            env=env,
            check=True,
        ).stdout
        assert "username=oauth2" in out
        assert "password=glpat-e2e-token" in out


class TestReadToken:
    def test_returns_and_registers_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TOK", "glpat-registered-1")
        assert read_token(AuthConfig(type="https", token_env="TOK")) == "glpat-registered-1"
        assert redact("x glpat-registered-1 y") == "x *** y"

    def test_none_token_env_raises(self) -> None:
        with pytest.raises(AuthError, match="token_env"):
            read_token(AuthConfig(type="https", token_env=None))

    def test_empty_token_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TOK", "")
        with pytest.raises(AuthError, match="not set or empty"):
            read_token(AuthConfig(type="https", token_env="TOK"))


class TestSafeUrl:
    def test_url_without_credentials_unchanged(self) -> None:
        url = "https://github.com/org/repo.git"
        assert safe_url(url) == url

    def test_url_with_password_redacted(self) -> None:
        url = "https://oauth2:s3cr3t@github.com/org/repo.git"
        result = safe_url(url)
        assert "s3cr3t" not in result
        assert "github.com" in result

    def test_url_with_username_redacted(self) -> None:
        url = "https://myuser@github.com/org/repo.git"
        result = safe_url(url)
        assert "myuser" not in result
        assert "github.com" in result

    def test_ssh_url_no_credentials_unchanged(self) -> None:
        url = "git@github.com:org/repo.git"
        assert safe_url(url) == url

    def test_url_with_credentials_and_port_preserves_port(self) -> None:
        url = "https://oauth2:s3cr3t@git.example.com:8443/org/repo.git"
        result = safe_url(url)
        assert "s3cr3t" not in result
        assert "8443" in result
        assert "git.example.com:8443" in result
