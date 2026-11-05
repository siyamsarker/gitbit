"""Tests for gitbit.auth."""

from __future__ import annotations

import shlex
import subprocess

import pytest

from gitbit.auth import TOKEN_ENV_VAR, build_auth_env, child_env, read_token, safe_url
from gitbit.config import AuthConfig
from gitbit.exceptions import AuthError
from gitbit.redact import redact


def git_config(env: dict[str, str]) -> list[tuple[str, str]]:
    """Return the GIT_CONFIG_KEY_n/VALUE_n pairs of an environment, in order."""
    return [
        (env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"])
        for i in range(int(env.get("GIT_CONFIG_COUNT", "0")))
    ]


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
        pairs = git_config(result)
        helpers = [(k, v) for k, v in pairs if k.startswith("credential.")]
        assert helpers[0] == ("credential.helper", "")  # resets configured helpers
        assert len(helpers) == 2
        # The token itself is never baked into the helper or any config value.
        assert all("glpat-abcdef" not in v for _, v in pairs)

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
        pairs = git_config(result)
        assert pairs[0] == ("a.b", "c")
        assert ("credential.helper", "") in pairs[1:]

    def test_https_invalid_existing_count_starts_at_zero(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MY_TOKEN", "glpat-abcdef")
        result = build_auth_env(
            AuthConfig(type="https", token_env="MY_TOKEN"), {"GIT_CONFIG_COUNT": "x"}
        )
        assert result["GIT_CONFIG_KEY_0"] == "http.sslVerify"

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


class TestChildEnv:
    """S7: git children get an allowlisted environment, never the whole of os.environ."""

    def test_keeps_only_allowlisted_variables(self, monkeypatch: pytest.MonkeyPatch) -> None:
        keep = {
            "PATH": "/usr/bin",
            "HOME": "/home/u",
            "USER": "u",
            "LOGNAME": "u",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "LC_CTYPE": "C.UTF-8",
            "TZ": "UTC",
            "TMPDIR": "/tmp/u",
            "TERM": "xterm",
            "SSH_AUTH_SOCK": "/tmp/agent.sock",
            "XDG_CONFIG_HOME": "/home/u/.config",
            "http_proxy": "http://proxy:3128",
            "HTTPS_PROXY": "http://proxy:3128",
            "no_proxy": "localhost",
            "ALL_PROXY": "socks5://proxy:1080",
            "GIT_SSH_COMMAND": "ssh -p 2222",
        }
        drop = {
            "GIT_SSL_NO_VERIFY": "1",
            "GIT_ASKPASS": "/bin/echo",
            "SSH_ASKPASS": "/bin/echo",
            "OTHER_GITLAB_TOKEN": "glpat-other",
            "GIT_CONFIG_COUNT": "1",
            "GIT_SSL_CAINFO": "/env/ca.pem",
            "PYTHONPATH": "/x",
        }
        for key, value in {**keep, **drop}.items():
            monkeypatch.setenv(key, value)
        env = child_env()
        assert {k: env[k] for k in keep} == keep
        assert not set(drop) & set(env)

    def test_exclude_drops_allowlisted_names(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # A token variable whose name happens to be allowlisted is still never passed.
        monkeypatch.setenv("LC_DEPLOY_TOKEN", "glpat-lc")
        monkeypatch.setenv("LC_ALL", "C")
        env = child_env(exclude=["LC_DEPLOY_TOKEN", None])
        assert "LC_DEPLOY_TOKEN" not in env
        assert env["LC_ALL"] == "C"

    def test_build_auth_env_drops_denied_variables_and_own_token_var(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LC_MY_TOKEN", "glpat-abcdef")
        base = {
            "PATH": "/usr/bin",
            "GIT_SSL_NO_VERIFY": "1",
            "GIT_ASKPASS": "/bin/echo",
            "SSH_ASKPASS": "/bin/echo",
            "LC_MY_TOKEN": "glpat-abcdef",
        }
        env = build_auth_env(AuthConfig(type="https", token_env="LC_MY_TOKEN"), base)
        assert env[TOKEN_ENV_VAR] == "glpat-abcdef"  # only via the helper's variable
        for name in ("GIT_SSL_NO_VERIFY", "GIT_ASKPASS", "SSH_ASKPASS", "LC_MY_TOKEN"):
            assert name not in env

    def test_ssl_verify_forced_for_every_auth(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MY_TOKEN", "glpat-abcdef")
        for auth in (None, AuthConfig(type="ssh"), AuthConfig(type="https", token_env="MY_TOKEN")):
            assert ("http.sslVerify", "true") in git_config(build_auth_env(auth, {}))

    def test_ssl_verify_overrides_repository_config(self, tmp_path) -> None:
        """Real git: the forced value wins over http.sslVerify=false in the repo config."""
        repo = tmp_path / "r.git"
        subprocess.run(["git", "init", "-q", "--bare", str(repo)], check=True)
        subprocess.run(
            ["git", "config", "http.sslVerify", "false"], cwd=repo, check=True, env=child_env()
        )
        out = subprocess.run(
            ["git", "config", "--get", "--bool", "http.sslVerify"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
            env=build_auth_env(None, child_env()),
        ).stdout.strip()
        assert out == "true"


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
