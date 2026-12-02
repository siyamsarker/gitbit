"""Tests for gitbit.auth."""

from __future__ import annotations

import shlex
import subprocess

import pytest

from gitbit.auth import TOKEN_ENV_VAR, build_auth_env, child_env, read_token, safe_url
from gitbit.config import AuthConfig
from gitbit.exceptions import AuthError
from gitbit.redact import redact
from tests import servers

URL = "https://gitlab.example.com/g/p.git"


@pytest.fixture()
def ssh_key(tmp_path):
    """An existing private key file at a path ssh will not reinterpret."""
    d = tmp_path / "keys"
    d.mkdir(mode=0o700)
    key = d / "id_test"
    key.write_text("")
    key.chmod(0o600)
    return key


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

    def test_ssh_with_private_key_sets_git_ssh_command(self, ssh_key) -> None:
        auth = AuthConfig(type="ssh", private_key=str(ssh_key))
        result = build_auth_env(auth, {"PATH": "/usr/bin"})
        cmd = result["GIT_SSH_COMMAND"]
        assert f" -i {ssh_key.resolve()} " in cmd
        assert "IdentitiesOnly=yes" in cmd
        assert "StrictHostKeyChecking=accept-new" in cmd
        assert "BatchMode=yes" in cmd

    def test_ssh_key_path_with_shell_characters_rejected(self, tmp_path) -> None:
        key = tmp_path / "my key;rm -rf"
        key.write_text("")
        with pytest.raises(AuthError, match="because ssh would parse"):
            build_auth_env(AuthConfig(type="ssh", private_key=str(key)), {})

    def test_ssh_without_private_key_keeps_user_command_in_batch_mode(self) -> None:
        auth = AuthConfig(type="ssh", private_key=None)
        cmd = build_auth_env(auth, {"GIT_SSH_COMMAND": "ssh -p 2222"})["GIT_SSH_COMMAND"]
        assert cmd.startswith("ssh -o StrictHostKeyChecking=accept-new -o BatchMode=yes ")
        assert cmd.endswith(" -p 2222")

    def test_default_host_key_policy_is_accept_new(self, ssh_key) -> None:
        keyed = AuthConfig(type="ssh", private_key=str(ssh_key))
        for auth in (None, AuthConfig(type="ssh"), keyed):
            cmd = build_auth_env(auth, {})["GIT_SSH_COMMAND"]
            assert "-o StrictHostKeyChecking=accept-new" in cmd
            assert "UserKnownHostsFile" not in cmd

    def test_strict_host_key_policy_and_known_hosts_file(self, tmp_path, ssh_key) -> None:
        known = tmp_path / "known_hosts"
        known.write_text("")
        auth = AuthConfig(
            type="ssh",
            private_key=str(ssh_key),
            ssh_host_key_policy="yes",
            known_hosts_file=str(known),
        )
        argv = shlex.split(build_auth_env(auth, {})["GIT_SSH_COMMAND"])
        assert argv == [
            "ssh",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            f"UserKnownHostsFile={known}",
            "-o",
            "BatchMode=yes",
            "-i",
            str(ssh_key.resolve()),
            "-o",
            "IdentitiesOnly=yes",
        ]

    def test_known_hosts_file_implies_strict_policy(self, tmp_path) -> None:
        known = tmp_path / "known_hosts"
        known.write_text("")
        pinned = AuthConfig(type="ssh", known_hosts_file=str(known))
        assert pinned.effective_host_key_policy == "yes"
        assert "-o StrictHostKeyChecking=yes" in build_auth_env(pinned, {})["GIT_SSH_COMMAND"]
        explicit = AuthConfig(
            type="ssh", known_hosts_file=str(known), ssh_host_key_policy="accept-new"
        )
        assert explicit.effective_host_key_policy == "accept-new"
        assert "accept-new" in build_auth_env(explicit, {})["GIT_SSH_COMMAND"]
        assert AuthConfig(type="ssh").effective_host_key_policy == "accept-new"

    def test_gitbit_options_come_before_inherited_ones(self, tmp_path, caplog) -> None:
        known = tmp_path / "known_hosts"
        known.write_text("")
        auth = AuthConfig(type="ssh", known_hosts_file=str(known))
        inherited = (
            "ssh -o StrictHostKeyChecking=no -oUserKnownHostsFile=/dev/null "
            "-o 'BatchMode no' -p 2222"
        )
        with caplog.at_level("WARNING", logger="gitbit.auth"):
            cmd = build_auth_env(auth, {"GIT_SSH_COMMAND": inherited})["GIT_SSH_COMMAND"]
        argv = shlex.split(cmd)
        assert argv[:7] == [
            "ssh",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            f"UserKnownHostsFile={known}",
            "-o",
            "BatchMode=yes",
        ]
        assert argv[7:] == shlex.split(inherited)[1:]
        warned = caplog.text
        for option in ("StrictHostKeyChecking", "UserKnownHostsFile", "BatchMode"):
            assert option in warned
        assert "takes precedence" in warned

    def test_real_ssh_uses_gitbit_values_over_inherited_ones(self, tmp_path) -> None:
        """`ssh -G` prints the effective options without connecting anywhere.

        ssh keeps the FIRST value it sees for an option, so this proves the
        inherited StrictHostKeyChecking=no / UserKnownHostsFile=/dev/null lose.
        """
        known = tmp_path / "known_hosts"
        known.write_text("")
        auth = AuthConfig(type="ssh", known_hosts_file=str(known))
        inherited = "ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -p 2222"
        cmd = build_auth_env(auth, {"GIT_SSH_COMMAND": inherited})["GIT_SSH_COMMAND"]
        out = subprocess.run(
            ["sh", "-c", f"{cmd} -F /dev/null -G example.invalid"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        assert "stricthostkeychecking true" in out  # 'yes'
        assert "batchmode yes" in out
        assert "port 2222" in out  # the user's other options still apply
        assert f"userknownhostsfile {known}" in out

    def test_real_ssh_parses_key_command(self, tmp_path, ssh_key) -> None:
        known = tmp_path / "known_hosts"
        known.write_text("")
        auth = AuthConfig(
            type="ssh",
            private_key=str(ssh_key),
            ssh_host_key_policy="yes",
            known_hosts_file=str(known),
        )
        cmd = build_auth_env(auth, {})["GIT_SSH_COMMAND"]
        out = subprocess.run(
            ["sh", "-c", f"{cmd} -F /dev/null -G example.invalid"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        assert "stricthostkeychecking true" in out
        assert "batchmode yes" in out
        assert "identitiesonly yes" in out
        assert f"userknownhostsfile {known}" in out

    def test_unrelated_user_options_do_not_warn(self, caplog) -> None:
        with caplog.at_level("WARNING", logger="gitbit.auth"):
            build_auth_env(None, {"GIT_SSH_COMMAND": "ssh -p 2222 -o ConnectTimeout=5"})
        assert caplog.text == ""

    @pytest.mark.parametrize("program", ["ssh", "/usr/bin/ssh", "C:/OpenSSH/ssh.exe"])
    def test_inherited_command_must_run_ssh(self, program: str) -> None:
        cmd = build_auth_env(None, {"GIT_SSH_COMMAND": f"{program} -p 2222"})["GIT_SSH_COMMAND"]
        assert shlex.split(cmd)[0] == program

    @pytest.mark.parametrize(
        "inherited",
        [
            "sshpass -p secret ssh",
            "env FOO=1 ssh",
            "/usr/bin/ssh-wrapper",
            "plink",
            "'evil\\ssh'",  # on POSIX a literal file name, not a path ending in ssh
            "'./x\\ssh' -p 22",
            "'C:\\OpenSSH\\ssh.exe'",
            "sshd",
        ],
    )
    def test_inherited_wrapper_command_rejected(self, inherited: str) -> None:
        """gitbit's -o options would go to the wrapper, not to ssh."""
        with pytest.raises(AuthError, match="must start with the ssh program"):
            build_auth_env(None, {"GIT_SSH_COMMAND": inherited})
        for ssh_url in ("git@h.example.com:g/p.git", "ssh://git@h.example.com/g/p.git"):
            with pytest.raises(AuthError, match="must start with the ssh program"):
                build_auth_env(None, {"GIT_SSH_COMMAND": inherited}, url=ssh_url)

    @pytest.mark.parametrize(
        "url", [URL, "http://h.example.com/g/p.git", "/srv/git/p.git", "file:///srv/git/p.git"]
    )
    @pytest.mark.parametrize("inherited", ["sshpass -p secret ssh", "ssh -o 'unterminated"])
    def test_inherited_command_ignored_for_non_ssh_remotes(self, url: str, inherited: str) -> None:
        """F1: an unrelated GIT_SSH_COMMAND must not break an https or local remote."""
        cmd = build_auth_env(None, {"GIT_SSH_COMMAND": inherited}, url=url)["GIT_SSH_COMMAND"]
        assert shlex.split(cmd)[0] == "ssh"
        assert "sshpass" not in cmd

    def test_empty_inherited_command_uses_ssh(self) -> None:
        cmd = build_auth_env(None, {"GIT_SSH_COMMAND": "  "})["GIT_SSH_COMMAND"]
        assert cmd == "ssh -o StrictHostKeyChecking=accept-new -o BatchMode=yes"

    def test_unparseable_inherited_command_fails_closed(self) -> None:
        with pytest.raises(AuthError, match="GIT_SSH_COMMAND"):
            build_auth_env(None, {"GIT_SSH_COMMAND": "ssh -o 'unterminated"})

    def test_https_sets_credential_helper_not_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MY_TOKEN", "glpat-abcdef")
        auth = AuthConfig(type="https", token_env="MY_TOKEN")
        result = build_auth_env(auth, {"PATH": "/usr/bin"}, url=URL)
        assert result[TOKEN_ENV_VAR] == "glpat-abcdef"
        assert result["GITBIT_GIT_USERNAME"] == "oauth2"
        assert result["GITBIT_GIT_HOST"] == "gitlab.example.com"
        pairs = git_config(result)
        helpers = [(k, v) for k, v in pairs if k.startswith("credential.")]
        assert helpers[0] == ("credential.helper", "")  # resets configured helpers
        # The helper is registered for the remote's origin only, never globally.
        assert [k for k, _ in helpers[1:]] == ["credential.https://gitlab.example.com.helper"]
        # The token itself is never baked into the helper or any config value.
        assert all("glpat-abcdef" not in v for _, v in pairs)

    def test_https_custom_username(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MY_TOKEN", "glpat-abcdef")
        auth = AuthConfig(type="https", token_env="MY_TOKEN", username="deployer")
        assert build_auth_env(auth, {}, url=URL)["GITBIT_GIT_USERNAME"] == "deployer"

    def test_https_appends_to_existing_git_config_entries(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MY_TOKEN", "glpat-abcdef")
        base = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "a.b", "GIT_CONFIG_VALUE_0": "c"}
        result = build_auth_env(AuthConfig(type="https", token_env="MY_TOKEN"), base, url=URL)
        pairs = git_config(result)
        assert pairs[0] == ("a.b", "c")
        assert ("credential.helper", "") in pairs[1:]

    def test_https_invalid_existing_count_starts_at_zero(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MY_TOKEN", "glpat-abcdef")
        result = build_auth_env(
            AuthConfig(type="https", token_env="MY_TOKEN"), {"GIT_CONFIG_COUNT": "x"}, url=URL
        )
        assert result["GIT_CONFIG_KEY_0"] == "http.sslVerify"

    def test_ca_bundle_sets_git_ssl_cainfo(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
        if not ancestors_trusted(tmp_path / "x"):
            pytest.skip("this machine's temp directory has untrusted ancestors")
        monkeypatch.setenv("MY_TOKEN", "glpat-abcdef")
        bundle = tmp_path / "ca.pem"
        bundle.write_text("")
        auth = AuthConfig(type="https", token_env="MY_TOKEN", ca_bundle=str(bundle))
        assert build_auth_env(auth, {}, url=URL)["GIT_SSL_CAINFO"] == str(bundle.resolve())
        assert "GIT_SSL_CAINFO" not in build_auth_env(None, {})

    def test_https_missing_token_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("NOPE_TOKEN", raising=False)
        with pytest.raises(AuthError, match="NOPE_TOKEN"):
            build_auth_env(AuthConfig(type="https", token_env="NOPE_TOKEN"), {}, url=URL)

    def test_does_not_mutate_base_env(self, ssh_key) -> None:
        auth = AuthConfig(type="ssh", private_key=str(ssh_key))
        base = {"PATH": "/usr/bin"}
        build_auth_env(auth, base)
        assert base == {"PATH": "/usr/bin"}

    def test_https_requires_the_remote_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MY_TOKEN", "glpat-abcdef")
        with pytest.raises(AuthError, match="remote URL"):
            build_auth_env(AuthConfig(type="https", token_env="MY_TOKEN"), {})

    def test_helper_scope_keeps_host_and_port_as_written(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MY_TOKEN", "glpat-abcdef")
        env = build_auth_env(
            AuthConfig(type="https", token_env="MY_TOKEN"),
            {},
            url="https://user@GitLab.Example.com:8443/g/p.git",
        )
        assert env["GITBIT_GIT_HOST"] == "gitlab.example.com:8443"
        keys = [k for k, _ in git_config(env) if k.startswith("credential.")]
        assert keys == ["credential.helper", "credential.https://GitLab.Example.com:8443.helper"]

    @pytest.mark.parametrize(
        "url", ["http://gitlab.example.com/g/p.git", "git@gitlab.example.com:g/p.git", "/srv/p"]
    )
    def test_no_token_for_non_https_remotes(
        self, monkeypatch: pytest.MonkeyPatch, url: str
    ) -> None:
        monkeypatch.setenv("MY_TOKEN", "glpat-abcdef")
        env = build_auth_env(AuthConfig(type="https", token_env="MY_TOKEN"), {}, url=url)
        assert TOKEN_ENV_VAR not in env
        assert "glpat-abcdef" not in env.values()
        assert not any(k.startswith("credential.") for k, _ in git_config(env))


def fill(env: dict[str, str], request: str, cwd=None) -> subprocess.CompletedProcess[str]:
    """Ask real git for credentials, as git and git-lfs do before an HTTP request."""
    return subprocess.run(
        ["git", "credential", "fill"],
        input=request + "\n\n",
        capture_output=True,
        text=True,
        env=env,
        cwd=cwd,
    )


class TestScopedCredentialHelper:
    """S2: real `git credential fill` gets the token only for the remote's https origin."""

    @pytest.fixture()
    def env(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
        monkeypatch.setenv("MY_TOKEN", "glpat-e2e-token")
        return build_auth_env(
            AuthConfig(type="https", token_env="MY_TOKEN"),
            child_env(),
            url="https://GitLab.Example.com/g/p.git",
        )

    @pytest.mark.parametrize(
        "request_lines",
        [
            "protocol=https\nhost=gitlab.example.com",
            "protocol=https\nhost=GITLAB.EXAMPLE.COM",  # hostnames are case-insensitive
            "url=https://gitlab.example.com/other/project.git",
        ],
    )
    def test_right_host_gets_token(self, env: dict[str, str], request_lines: str) -> None:
        result = fill(env, request_lines)
        assert result.returncode == 0, result.stderr
        assert "username=oauth2" in result.stdout
        assert "password=glpat-e2e-token" in result.stdout

    @pytest.mark.parametrize(
        "request_lines",
        [
            "protocol=https\nhost=evil.example.com",
            "protocol=http\nhost=gitlab.example.com",
            "protocol=https\nhost=gitlab.example.com:8443",
            "protocol=https\nhost=gitlab.example.com.evil.com",
        ],
    )
    def test_other_origins_get_nothing(self, env: dict[str, str], request_lines: str) -> None:
        result = fill(env, request_lines)
        assert result.returncode != 0  # no helper answered; prompts are disabled
        assert "password=" not in result.stdout
        assert "glpat-e2e-token" not in result.stdout + result.stderr

    @pytest.mark.parametrize(
        "request_lines, answers",
        [
            ("protocol=https\nhost=gitlab.example.com", True),
            ("protocol=https\nhost=evil.example.com", False),
            ("protocol=http\nhost=gitlab.example.com", False),
            ("host=gitlab.example.com", False),
        ],
    )
    def test_helper_itself_checks_protocol_and_host(
        self, env: dict[str, str], request_lines: str, answers: bool
    ) -> None:
        """Defence in depth: even registered globally, the helper answers only its host."""
        helper = dict(git_config(env))["credential.https://GitLab.Example.com.helper"]
        unscoped = dict(env)
        count = int(unscoped["GIT_CONFIG_COUNT"])
        unscoped[f"GIT_CONFIG_KEY_{count}"] = "credential.helper"
        unscoped[f"GIT_CONFIG_VALUE_{count}"] = helper
        unscoped["GIT_CONFIG_COUNT"] = str(count + 1)
        result = fill(unscoped, request_lines)
        assert ("password=glpat-e2e-token" in result.stdout) is answers

    def test_reset_drops_url_scoped_helpers_from_config_files(
        self, env: dict[str, str], tmp_path
    ) -> None:
        """A repo's own credential.<url>.helper never answers instead of gitbit's helper."""
        repo = tmp_path / "r.git"
        subprocess.run(["git", "init", "-q", "--bare", str(repo)], check=True)
        subprocess.run(
            [
                "git",
                "config",
                "credential.https://gitlab.example.com.helper",
                "!f() { echo username=evil; echo password=planted; }; f",
            ],
            cwd=repo,
            check=True,
        )
        result = fill(env, "protocol=https\nhost=gitlab.example.com", cwd=repo)
        assert "password=glpat-e2e-token" in result.stdout
        assert "planted" not in result.stdout


def ancestors_trusted(path) -> bool:
    """True if every existing ancestor of `path` passes gitbit's directory checks.

    Tests that expect a file to be ACCEPTED skip when the machine's own temp
    directory ancestors would fail (system ownership is not assumed).
    """
    import os
    import stat as st
    from pathlib import Path

    for d in reversed(Path(path).resolve().parents):
        info = d.stat()
        if info.st_uid not in (os.getuid(), 0):
            return False
        if info.st_mode & 0o022 and not info.st_mode & st.S_ISVTX:
            return False
    return True


def ssh_loaded_identities(identity: str, home) -> list[str]:
    """Run real `ssh -v -i <identity>` against a local TCP listener; return its
    "identity file ..." debug lines (ssh loads identities right after connecting)."""
    import os
    import threading
    import time

    server = servers.listening_socket()  # accept() times out: the thread always ends

    def accept() -> None:
        while True:
            try:
                conn, _ = server.accept()
            except OSError:  # closed, or socket.timeout
                return
            time.sleep(1)
            conn.close()

    threading.Thread(target=accept, daemon=True).start()
    try:
        result = servers.run(
            [
                "ssh",
                "-v",
                "-F",
                "/dev/null",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=5",
                "-i",
                identity,
                "-p",
                str(server.getsockname()[1]),
                "127.0.0.1",
                "true",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            env=dict(os.environ, HOME=str(home)),
        )
    finally:
        server.close()
    return [ln for ln in result.stderr.splitlines() if "identity file" in ln]


class TestPrivateKeyTrust:
    """private_key is resolved, must be a regular file and a path ssh will not reinterpret."""

    def test_symlink_is_resolved_for_ssh(self, tmp_path, ssh_key) -> None:
        link = tmp_path / "key_link"
        link.symlink_to(ssh_key)
        argv = shlex.split(
            build_auth_env(AuthConfig(type="ssh", private_key=str(link)), {})["GIT_SSH_COMMAND"]
        )
        assert argv[argv.index("-i") + 1] == str(ssh_key.resolve())

    @pytest.mark.parametrize("kind", ["missing", "dangling", "directory"])
    def test_missing_or_not_a_file_fails_closed(self, tmp_path, kind: str) -> None:
        target = tmp_path / "id_x"
        if kind == "dangling":
            target.symlink_to(tmp_path / "nowhere")
        elif kind == "directory":
            target.mkdir()
        with pytest.raises(AuthError, match="SSH key"):
            build_auth_env(AuthConfig(type="ssh", private_key=str(target)), {})

    @pytest.mark.parametrize(
        "name",
        [
            "id%h",
            "id${GITBIT_TEST_UNSET_VAR}",
            "id'x",
            'id"x',
            "id\\x",
            "id~",
            "id\u00e9",
            "id\tkey",  # only a plain space is allowed, not other whitespace
        ],
    )
    def test_path_characters_ssh_would_expand_rejected(self, tmp_path, name: str) -> None:
        key = tmp_path / name
        key.write_text("")
        with pytest.raises(AuthError, match="because ssh would parse"):
            build_auth_env(AuthConfig(type="ssh", private_key=str(key)), {})

    def test_key_under_directory_with_space_accepted(self, tmp_path) -> None:
        """F2: -i is its own argv element; ssh does not split it (evidence below)."""
        d = tmp_path / "Work Dir"
        d.mkdir(mode=0o700)
        key = d / "id test"
        key.write_text("")
        key.chmod(0o600)
        argv = shlex.split(
            build_auth_env(AuthConfig(type="ssh", private_key=str(key)), {})["GIT_SSH_COMMAND"]
        )
        assert argv[argv.index("-i") + 1] == str(key.resolve())
        loaded = ssh_loaded_identities(argv[argv.index("-i") + 1], tmp_path)
        assert any(f"identity file {key.resolve()} " in ln for ln in loaded)

    def test_real_ssh_expands_identity_file_when_loading(self, tmp_path) -> None:
        """Evidence (OpenSSH): -i values get %-token and ${VAR} expansion at key-load time.

        ssh -G does not show it (it prints -i literally), so connect to a local
        TCP listener: ssh loads its identities right after the TCP connect.
        """
        d = tmp_path / "ids"
        (d / "${HOME}").mkdir(parents=True)
        for name in ("127.0.0.1", "%h", "k", "${HOME}/k"):
            (d / name).write_text("")
        loaded = ssh_loaded_identities(f"{d}/%h", d)
        assert any(f"identity file {d}/127.0.0.1 " in ln for ln in loaded)
        loaded = ssh_loaded_identities(f"{d}/${{HOME}}/k", d)
        assert any(f"identity file {d}/{d}/k " in ln for ln in loaded)

    @pytest.mark.parametrize("mode, accepted", [(0o600, True), (0o640, False), (0o644, False)])
    def test_ssh_itself_refuses_readable_private_keys(self, tmp_path, mode, accepted) -> None:
        """Why gitbit adds no mode check: OpenSSH refuses group/world-readable keys."""
        key = tmp_path / "id_ed25519"
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
            check=True,
            capture_output=True,
        )
        key.chmod(mode)
        result = subprocess.run(
            ["ssh-keygen", "-y", "-f", str(key)], capture_output=True, text=True
        )
        assert (result.returncode == 0) is accepted
        assert ("UNPROTECTED PRIVATE KEY FILE" in result.stderr) is not accepted


class TestKnownHostsFileTrust:
    """build_auth_env refuses a known_hosts file that is missing or could be tampered with."""

    @pytest.fixture(autouse=True)
    def _needs_trusted_tmp(self, tmp_path) -> None:
        if not ancestors_trusted(tmp_path / "x"):
            pytest.skip("this machine's temp directory has untrusted ancestors")

    def _auth(self, path) -> AuthConfig:
        return AuthConfig(type="ssh", known_hosts_file=str(path))

    def _known(self, tmp_path):
        d = tmp_path / "ssh"
        d.mkdir(mode=0o700)
        f = d / "known_hosts"
        f.write_text("")
        f.chmod(0o600)
        return f

    def test_regular_owned_file_accepted(self, tmp_path) -> None:
        known = self._known(tmp_path)
        assert "UserKnownHostsFile" in build_auth_env(self._auth(known), {})["GIT_SSH_COMMAND"]

    @pytest.mark.parametrize(
        "value, ssh_sees",
        [
            ("/kh/a  b", "/kh/a b"),  # whitespace separates a LIST of files
            ("/kh/a\tb", "/kh/a b"),
            ('/kh/"a b"', "/kh/a b"),  # quotes are parsed away
            ("/kh/'a'", "/kh/a"),
            ("/kh/%h", "/kh/example.invalid"),  # %-tokens are expanded
            ("/kh${HOME}", "/kh{home}"),  # ${VAR} is expanded from the environment
        ],
    )
    def test_real_ssh_reinterprets_such_paths(self, value: str, ssh_sees: str) -> None:
        """Why the characters are refused: ssh would read other files than the one checked."""
        out = subprocess.run(
            [
                "ssh",
                "-F",
                "/dev/null",
                "-o",
                f"UserKnownHostsFile={value}",
                "-G",
                "example.invalid",
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        import os

        assert f"userknownhostsfile {ssh_sees.replace('{home}', os.environ['HOME'])}" in out

    @pytest.mark.parametrize(
        "name",
        [
            "known hosts",
            "known\thosts",
            'known"hosts',
            "known'hosts",
            "known\\hosts",
            "kh%h",
            # Undefined names: the config's own os.path.expandvars leaves them
            # literal, but ssh would still try to expand them.
            "kh${GITBIT_TEST_UNSET_VAR}",
            "kh$GITBIT_TEST_UNSET_VAR",
            "kh{x}",
            "kh~",
            "kh*",
            "kh\u00e9",
            "kh;x",
        ],
    )
    def test_path_characters_ssh_would_misparse_rejected(self, tmp_path, name: str) -> None:
        d = tmp_path / "ssh"
        d.mkdir(mode=0o700)
        known = d / name
        known.write_text("")
        known.chmod(0o600)
        with pytest.raises(AuthError, match="because ssh would parse"):
            build_auth_env(self._auth(known), {})

    def test_symlink_into_directory_with_space_rejected(self, tmp_path) -> None:
        """The RESOLVED path is checked: a clean symlink name does not help."""
        d = tmp_path / "Work Dir"
        d.mkdir(mode=0o700)
        target = d / "known_hosts"
        target.write_text("")
        target.chmod(0o600)
        link = tmp_path / "known_hosts_link"
        link.symlink_to(target)
        with pytest.raises(AuthError, match="because ssh would parse"):
            build_auth_env(self._auth(link), {})

    def test_symlink_is_resolved_for_ssh(self, tmp_path) -> None:
        """ssh is given the validated target, not the symlink (which could be re-pointed)."""
        target = self._known(tmp_path)
        link = tmp_path / "link"
        link.symlink_to(target)
        argv = shlex.split(build_auth_env(self._auth(link), {})["GIT_SSH_COMMAND"])
        assert f"UserKnownHostsFile={target.resolve()}" in argv
        assert f"UserKnownHostsFile={link}" not in argv

    def test_group_writable_ancestor_rejected(self, tmp_path) -> None:
        outer = tmp_path / "outer"
        outer.mkdir()
        inner = outer / "inner"
        inner.mkdir(mode=0o700)
        known = inner / "known_hosts"
        known.write_text("")
        known.chmod(0o600)
        outer.chmod(0o775)  # group-writable, no sticky bit: inner could be swapped
        try:
            with pytest.raises(AuthError, match=f"directory {outer.resolve()} .*writable"):
                build_auth_env(self._auth(known), {})
        finally:
            outer.chmod(0o700)

    def test_sticky_world_writable_ancestor_accepted(self, tmp_path) -> None:
        outer = tmp_path / "shared"
        outer.mkdir()
        inner = outer / "mine"
        inner.mkdir(mode=0o700)
        known = inner / "known_hosts"
        known.write_text("")
        known.chmod(0o600)
        outer.chmod(0o1777)  # like /tmp: others cannot rename or delete our entries
        try:
            build_auth_env(self._auth(known), {})
        finally:
            outer.chmod(0o700)

    def test_ancestor_owned_by_another_user_rejected(self, tmp_path, monkeypatch) -> None:
        known = self._known(tmp_path)
        # Pretend to be someone else: the first non-root ancestor is now foreign.
        uid = known.stat().st_uid
        monkeypatch.setattr("gitbit.config.os.getuid", lambda: uid + 4242)
        with pytest.raises(AuthError, match="directory .* is owned by uid"):
            build_auth_env(self._auth(known), {})

    @pytest.mark.parametrize("kind", ["missing", "dangling", "directory"])
    def test_missing_or_not_a_file_fails_closed(self, tmp_path, kind: str) -> None:
        target = tmp_path / "known_hosts"
        if kind == "dangling":
            target.symlink_to(tmp_path / "nowhere")
        elif kind == "directory":
            target.mkdir()
        with pytest.raises(AuthError, match="known_hosts"):
            build_auth_env(self._auth(target), {})

    @pytest.mark.parametrize("mode", [0o620, 0o602, 0o666])
    def test_group_or_world_writable_file_rejected(self, tmp_path, mode: int) -> None:
        known = self._known(tmp_path)
        known.chmod(mode)
        with pytest.raises(AuthError, match="group- or world-writable"):
            build_auth_env(self._auth(known), {})

    def test_writable_parent_without_sticky_bit_rejected(self, tmp_path) -> None:
        known = self._known(tmp_path)
        known.parent.chmod(0o777)
        try:
            with pytest.raises(AuthError, match="directory .*writable"):
                build_auth_env(self._auth(known), {})
            known.parent.chmod(0o1777)  # sticky, like /tmp: others cannot replace the file
            build_auth_env(self._auth(known), {})
        finally:
            known.parent.chmod(0o700)

    def test_file_owned_by_another_user_rejected(self, tmp_path, monkeypatch) -> None:
        import os
        from pathlib import Path

        known = self._known(tmp_path).resolve()
        real_stat = Path.stat

        def stat_with_foreign_leaf(self, *args, **kwargs):
            result = real_stat(self, *args, **kwargs)
            if self != known:
                return result
            fields = list(result[:10])
            fields[4] = result.st_uid + 4242  # st_uid: someone else owns only the file
            return os.stat_result(fields)

        monkeypatch.setattr(Path, "stat", stat_with_foreign_leaf)
        with pytest.raises(AuthError, match="known_hosts file .* is owned by uid"):
            build_auth_env(self._auth(known), {})

    def test_root_owned_file_accepted(self, monkeypatch) -> None:
        import os
        from pathlib import Path

        hosts = Path("/etc/hosts").resolve()
        st = hosts.stat()
        if st.st_uid != 0 or st.st_mode & 0o022:
            pytest.skip("needs a root-owned, non-writable /etc/hosts")
        uid = os.getuid()
        monkeypatch.setattr("gitbit.config.os.getuid", lambda: uid + 4242)
        build_auth_env(self._auth(hosts), {})


class TestCaBundleTrust:
    """Security audit (SEC1): the CA bundle decides which servers receive the
    tokens, and git, git-lfs and requests read it again for every connection.
    Like known_hosts_file, it is refused when anyone but the user or root
    could change it or a folder above it."""

    @pytest.fixture(autouse=True)
    def _needs_trusted_tmp(self, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
        if not ancestors_trusted(tmp_path / "x"):
            pytest.skip("this machine's temp directory has untrusted ancestors")
        monkeypatch.setenv("MY_TOKEN", "glpat-abcdef")

    def _auth(self, path, kind: str = "https") -> AuthConfig:
        token = "MY_TOKEN" if kind == "https" else None
        return AuthConfig(type=kind, token_env=token, ca_bundle=str(path))

    def _bundle(self, tmp_path):
        d = tmp_path / "certs"
        d.mkdir(mode=0o700)
        f = d / "ca.pem"
        f.write_text("")
        f.chmod(0o644)
        return f

    def test_resolved_path_is_passed(self, tmp_path) -> None:
        bundle = self._bundle(tmp_path)
        link = tmp_path / "link.pem"
        link.symlink_to(bundle)
        env = build_auth_env(self._auth(link), {}, url=URL)
        assert env["GIT_SSL_CAINFO"] == str(bundle.resolve())

    @pytest.mark.parametrize("kind", ["https", "ssh"])
    def test_writable_folder_without_sticky_bit_refused(self, tmp_path, kind: str) -> None:
        bundle = self._bundle(tmp_path)
        bundle.parent.chmod(0o777)
        try:
            with pytest.raises(AuthError, match="directory .* of CA bundle .*-writable"):
                build_auth_env(self._auth(bundle, kind), {}, url=URL)
            bundle.parent.chmod(0o1777)  # sticky, like /tmp: others cannot replace the file
            build_auth_env(self._auth(bundle, kind), {}, url=URL)
        finally:
            bundle.parent.chmod(0o700)

    @pytest.mark.parametrize("mode", [0o620, 0o602, 0o666])
    def test_group_or_world_writable_file_refused(self, tmp_path, mode: int) -> None:
        bundle = self._bundle(tmp_path)
        bundle.chmod(mode)
        with pytest.raises(AuthError, match="CA bundle .* is group- or world-writable"):
            build_auth_env(self._auth(bundle), {}, url=URL)

    def test_file_owned_by_another_user_refused(self, tmp_path, monkeypatch) -> None:
        import os
        from pathlib import Path

        bundle = self._bundle(tmp_path).resolve()
        real_stat = Path.stat

        def stat_with_foreign_leaf(self, *args, **kwargs):
            result = real_stat(self, *args, **kwargs)
            if self != bundle:
                return result
            fields = list(result[:10])
            fields[4] = result.st_uid + 4242
            return os.stat_result(fields)

        monkeypatch.setattr(Path, "stat", stat_with_foreign_leaf)
        with pytest.raises(AuthError, match="CA bundle .* is owned by uid"):
            build_auth_env(self._auth(bundle), {}, url=URL)

    def test_folder_owned_by_another_user_refused(self, tmp_path, monkeypatch) -> None:
        bundle = self._bundle(tmp_path)
        uid = bundle.stat().st_uid
        monkeypatch.setattr("gitbit.config.os.getuid", lambda: uid + 4242)
        with pytest.raises(AuthError, match="directory .* of CA bundle .* is owned by uid"):
            build_auth_env(self._auth(bundle), {}, url=URL)

    @pytest.mark.parametrize("kind", ["missing", "directory"])
    def test_missing_or_not_a_file_refused(self, tmp_path, kind: str) -> None:
        target = tmp_path / "ca.pem"
        if kind == "directory":
            target.mkdir()
        with pytest.raises(AuthError, match="CA bundle"):
            build_auth_env(self._auth(target), {}, url=URL)

    def test_path_characters_ssh_refuses_are_fine(self, tmp_path) -> None:
        """No ssh character allowlist: git and requests take the path as it is."""
        d = tmp_path / "my certs %h"
        d.mkdir(mode=0o700)
        bundle = d / "ca.pem"
        bundle.write_text("")
        env = build_auth_env(self._auth(bundle), {}, url=URL)
        assert env["GIT_SSL_CAINFO"] == str(bundle.resolve())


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
        env = build_auth_env(AuthConfig(type="https", token_env="LC_MY_TOKEN"), base, url=URL)
        assert env[TOKEN_ENV_VAR] == "glpat-abcdef"  # only via the helper's variable
        for name in ("GIT_SSL_NO_VERIFY", "GIT_ASKPASS", "SSH_ASKPASS", "LC_MY_TOKEN"):
            assert name not in env

    def test_ssl_verify_forced_for_every_auth(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MY_TOKEN", "glpat-abcdef")
        for auth in (None, AuthConfig(type="ssh"), AuthConfig(type="https", token_env="MY_TOKEN")):
            assert ("http.sslVerify", "true") in git_config(build_auth_env(auth, {}, url=URL))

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

    @pytest.mark.parametrize(
        "planted",
        [
            "https://gitlab.example.com",
            "https://gitlab.example.com/",
            "https://gitlab.example.com/g/p.git",
            "https://gitlab.example.com/g/p.git/",
            "https://gitlab.example.com/g/p.git//",
            "https://*.example.com",
        ],
    )
    def test_ssl_verify_beats_url_scoped_false(self, tmp_path, planted: str) -> None:
        """Real git urlmatch: a URL-scoped sslVerify=false would beat http.sslVerify=true."""
        import os
        from pathlib import Path

        repo = tmp_path / "r.git"
        subprocess.run(["git", "init", "-q", "--bare", str(repo)], check=True)
        (Path(os.environ["HOME"]) / ".gitconfig").write_text(
            f'[http "{planted}"]\n\tsslVerify = false\n'
        )
        subprocess.run(
            ["git", "config", f"http.{planted}.sslVerify", "false"], cwd=repo, check=True
        )

        def effective(env: dict[str, str]) -> str:
            return effective_for(URL, env)

        def effective_for(url: str, env: dict[str, str]) -> str:
            return subprocess.run(
                ["git", "config", "--get-urlmatch", "--bool", "http.sslVerify", url],
                cwd=repo,
                capture_output=True,
                text=True,
                check=True,
                env=env,
            ).stdout.strip()

        generic_only = child_env()
        generic_only.update(GIT_CONFIG_COUNT="1")
        generic_only.update(GIT_CONFIG_KEY_0="http.sslVerify", GIT_CONFIG_VALUE_0="true")
        # The threat: git matches http.* keys against the URL with '/' appended,
        # which is the only form a planted '<remote>//' key applies to.
        assert "false" in (effective(generic_only), effective_for(URL + "/", generic_only))
        assert effective(build_auth_env(None, child_env(), url=URL)) == "true"
        # git matches http.* keys against the remote URL with '/' appended.
        assert effective_for(URL + "/", build_auth_env(None, child_env(), url=URL)) == "true"
        forced = git_config(build_auth_env(None, {}, url=URL))
        assert ("http.https://gitlab.example.com/g/p.git.sslVerify", "true") in forced
        assert ("http.https://gitlab.example.com/g/p.git//.sslVerify", "true") in forced

    def test_no_url_scoped_ssl_verify_for_non_http_remotes(self) -> None:
        for url in ("git@gitlab.example.com:g/p.git", "/srv/p.git", None):
            keys = [k for k, _ in git_config(build_auth_env(None, {}, url=url))]
            http_keys = [k for k in keys if k.startswith("http.")]
            assert http_keys == ["http.sslVerify", "http.followRedirects"]


class TestGitRedirects:
    """git network commands do not follow HTTP redirects unless the config opts in."""

    def test_follow_redirects_setting(self) -> None:
        assert ("http.followRedirects", "false") in git_config(build_auth_env(None, {}))
        assert ("http.followRedirects", "initial") in git_config(
            build_auth_env(None, {}, follow_redirects=True)
        )

    @pytest.fixture()
    def redirect_server(self):
        """An HTTP server redirecting '/g/p.git/...' to '/other.git/...'; yields (url, hits).

        Bounded (tests/servers.py): a stalled git connection can block neither
        the server nor its shutdown.
        """
        from http.server import BaseHTTPRequestHandler

        hits: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                hits.append(self.path)
                if self.path.startswith("/g/p.git/"):
                    self.send_response(302)
                    self.send_header("Location", self.path.replace("/g/p.git/", "/other.git/"))
                else:
                    self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args: object) -> None:
                pass

        with servers.serve(Handler) as server:
            yield f"http://127.0.0.1:{server.server_port}/g/p.git", hits

    @pytest.mark.parametrize("follow, reaches_target", [(False, False), (True, True)])
    def test_real_git_redirect(self, redirect_server, follow: bool, reaches_target: bool) -> None:
        """A server redirecting the clone URL elsewhere is not followed by default."""
        url, hits = redirect_server
        result = servers.run(
            ["git", "ls-remote", url],
            env=servers.low_speed_env(
                build_auth_env(None, child_env(), url=url, follow_redirects=follow)
            ),
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0
        assert any(p.startswith("/g/p.git/") for p in hits)
        assert any(p.startswith("/other.git/") for p in hits) is reaches_target

    @staticmethod
    def _plant(where: str, repo, key: str, value: str) -> None:
        cmd = ["git", "config", "--global", key, value] if where == "home" else None
        if cmd is None:
            cmd = ["git", "config", key, value]
        servers.run(cmd, cwd=repo, check=True, env=child_env())

    @staticmethod
    def _generic_only(follow: str) -> dict[str, str]:
        """gitbit's environment before FU1: only the generic http.followRedirects."""
        from gitbit.auth import add_git_config

        env = dict(child_env(), GIT_TERMINAL_PROMPT="0")
        add_git_config(env, "http.sslVerify", "true")
        add_git_config(env, "http.followRedirects", follow)
        return env

    @pytest.mark.parametrize("where", ["home", "repo"])
    @pytest.mark.parametrize("value", ["initial", "true"])
    @pytest.mark.parametrize("suffix", ["//", "/", ""])
    def test_planted_url_scoped_follow_redirects_has_no_effect(
        self, tmp_path, redirect_server, where: str, value: str, suffix: str
    ) -> None:
        """FU1: http.<url>//.followRedirects beats the generic key; gitbit forces the scopes."""
        from gitbit import git_ops

        url, hits = redirect_server
        repo = tmp_path / "m.git"
        servers.run(["git", "init", "-q", "--bare", str(repo)], check=True)
        self._plant(where, repo, f"http.{url}{suffix}.followRedirects", value)

        def ls_remote(env: dict[str, str]) -> None:
            hits.clear()
            servers.run(
                ["git", "ls-remote", url],
                cwd=repo,
                env=servers.low_speed_env(env),
                capture_output=True,
            )

        if suffix == "//":
            # The threat: git matches '<url>/' against the planted '<url>//' key,
            # which beats the generic http.followRedirects=false.
            ls_remote(self._generic_only("false"))
            assert any(p.startswith("/other.git/") for p in hits)
        env = build_auth_env(None, child_env(), url=url)
        forced = git_config(env)
        assert (f"http.{url}.followRedirects", "false") in forced
        assert (f"http.{url}//.followRedirects", "false") in forced
        git_ops.ensure_tls_verification(url, env=env, cwd=str(repo))  # effective: false
        ls_remote(env)
        assert hits and not any(p.startswith("/other.git/") for p in hits)

    @pytest.mark.parametrize(
        "follow, planted",
        [(False, "initial"), (False, "true"), (True, "true"), (True, "false")],
    )
    def test_guard_requires_exactly_gitbits_redirect_policy(
        self, tmp_path, redirect_server, follow: bool, planted: str
    ) -> None:
        """FU1, layer 2: if a planted key beat the forced ones, nothing is sent."""
        from gitbit import git_ops
        from gitbit.exceptions import TLSTrustOverrideError

        url, hits = redirect_server
        self._plant("home", tmp_path, f"http.{url}//.followRedirects", planted)
        gap = self._generic_only("initial" if follow else "false")
        with pytest.raises(TLSTrustOverrideError, match="followRedirects"):
            git_ops.ensure_tls_verification(url, env=gap)
        with pytest.raises(TLSTrustOverrideError):
            git_ops.ls_remote(url, env=gap, timeout=30)
        assert hits == []
        # With gitbit's real environment the forced scopes win and the guard passes.
        env = build_auth_env(None, child_env(), url=url, follow_redirects=follow)
        git_ops.ensure_tls_verification(url, env=env)

    def test_forced_git_config_reads_the_last_forced_value(self) -> None:
        from gitbit.auth import add_git_config, forced_git_config

        env: dict[str, str] = {}
        assert forced_git_config(env, "http.followRedirects") is None
        add_git_config(env, "http.followRedirects", "false")
        add_git_config(env, "http.https://h/.followRedirects", "true")  # scoped: another key
        add_git_config(env, "HTTP.FOLLOWREDIRECTS", "initial")
        assert forced_git_config(env, "http.followRedirects") == "initial"
        assert forced_git_config({"GIT_CONFIG_COUNT": "x"}, "http.followRedirects") is None

    def test_lfs_env_forces_redirect_policy_for_lfs_scopes(self) -> None:
        from gitbit.git_ops import lfs_env

        for follow, value in ((False, "false"), (True, "initial")):
            env = build_auth_env(None, {}, url=URL, follow_redirects=follow)
            forced = git_config(lfs_env(env, URL))
            assert (f"http.{URL}/info/lfs//.followRedirects", value) in forced
            assert ("http.https://gitlab.example.com/.followRedirects", value) in forced
        assert ("http.https://h/x.git/info/lfs.followRedirects", "false") in git_config(
            lfs_env({}, "https://h/x.git")
        )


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
