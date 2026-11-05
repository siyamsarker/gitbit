"""Real TLS tests: git and git-lfs against a local HTTPS server with a self-signed cert.

They prove that gitbit's environment keeps TLS verification on even when a
user's ~/.gitconfig or the mirror's own config turns it off for exactly that
server with a URL-scoped `http.<url>.sslVerify = false` (git's urlmatch makes
such a key beat the plain `http.sslVerify`). Without gitbit's environment the
same git command completes the TLS handshake and reaches the server.
"""

from __future__ import annotations

import os
import shutil
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Iterator

import pytest

from gitbit import git_ops
from gitbit.auth import build_auth_env, child_env
from gitbit.exceptions import GitMirrorError, TLSVerificationDisabledError

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")

_GIT_ID = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


@pytest.fixture()
def https_server(tmp_path: Path) -> Iterator[tuple[int, list]]:
    """A self-signed HTTPS server on 127.0.0.1; yields (port, [(method, path), ...])."""
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
    )
    hits: list = []

    class Handler(BaseHTTPRequestHandler):
        def _deny(self) -> None:
            hits.append((self.command, self.path))
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = _deny
        do_POST = _deny

        def log_message(self, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert), str(key))
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_port, hits
    finally:
        server.shutdown()
        server.server_close()


def _disable_verification_for(prefix: str, repo: Path) -> None:
    """Plant URL-scoped sslVerify=false in the test HOME's .gitconfig and the repo config."""
    home_config = Path(os.environ["HOME"]) / ".gitconfig"
    home_config.write_text(f'[http "{prefix}"]\n\tsslVerify = false\n')
    subprocess.run(["git", "config", f"http.{prefix}.sslVerify", "false"], cwd=repo, check=True)


@pytest.mark.parametrize("suffix", ["", "/", "/g/p.git", "/g/p.git/", "/g/p.git//"])
def test_git_keeps_tls_verification_against_scoped_sslverify_false(
    tmp_path: Path, https_server: tuple[int, list], suffix: str
) -> None:
    port, hits = https_server
    url = f"https://localhost:{port}/g/p.git"
    repo = tmp_path / "m.git"
    subprocess.run(["git", "init", "-q", "--bare", str(repo)], check=True)
    _disable_verification_for(f"https://localhost:{port}{suffix}", repo)
    plain = dict(child_env(), GIT_TERMINAL_PROMPT="0")
    first = subprocess.run(
        ["git", "ls-remote", url], cwd=repo, env=plain, capture_output=True, text=True
    )
    assert hits, first.stderr  # the planted key really disabled verification
    hits.clear()
    result = subprocess.run(
        ["git", "ls-remote", url],
        cwd=repo,
        env=build_auth_env(None, child_env(), url=url),
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "certificate" in result.stderr.lower()
    assert hits == []  # no HTTP request was ever sent over the unverified connection


# git-lfs honours only host-level keys (a path-scoped key is ignored by it).
@pytest.mark.parametrize("suffix", ["", "/"])
def test_git_lfs_keeps_tls_verification_against_scoped_sslverify_false(
    tmp_path: Path, https_server: tuple[int, list], suffix: str
) -> None:
    port, hits = https_server
    url = f"https://localhost:{port}/g/p.git"
    work = tmp_path / "work"
    work.mkdir()
    git_env = dict(child_env(), **_GIT_ID)
    for args in (["init", "-q", "-b", "main"],):
        subprocess.run(["git", *args], cwd=work, check=True, env=git_env)
    (work / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n")
    (work / "a.bin").write_text(
        "version https://git-lfs.github.com/spec/v1\n" f"oid sha256:{'a' * 64}\nsize 3\n"
    )
    subprocess.run(["git", "add", "."], cwd=work, check=True, env=git_env)
    subprocess.run(["git", "commit", "-q", "-m", "c"], cwd=work, check=True, env=git_env)
    mirror = tmp_path / "m.git"
    subprocess.run(
        ["git", "clone", "-q", "--mirror", str(work), str(mirror)], check=True, env=git_env
    )
    subprocess.run(["git", "remote", "set-url", "origin", url], cwd=mirror, check=True)
    _disable_verification_for(f"https://localhost:{port}{suffix}", mirror)
    plain = dict(child_env(), GIT_TERMINAL_PROMPT="0")
    first = subprocess.run(
        ["git", "lfs", "fetch", "--all", "origin"],
        cwd=mirror,
        env=plain,
        capture_output=True,
        text=True,
    )
    assert any(m == "POST" for m, _ in hits), first.stderr  # TLS was accepted
    hits.clear()
    env = git_ops.lfs_env(build_auth_env(None, child_env(), url=url), url)
    result = subprocess.run(
        ["git", "lfs", "fetch", "--all", "origin"],
        cwd=mirror,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert hits == []


def _lfs_mirror(tmp_path: Path, url: str) -> Path:
    """A bare mirror with one LFS pointer, its origin set to `url`."""
    work = tmp_path / "work"
    work.mkdir()
    git_env = dict(child_env(), **_GIT_ID)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=work, check=True, env=git_env)
    (work / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n")
    (work / "a.bin").write_text(
        "version https://git-lfs.github.com/spec/v1\n" f"oid sha256:{'b' * 64}\nsize 3\n"
    )
    subprocess.run(["git", "add", "."], cwd=work, check=True, env=git_env)
    subprocess.run(["git", "commit", "-q", "-m", "c"], cwd=work, check=True, env=git_env)
    mirror = tmp_path / "m.git"
    subprocess.run(
        ["git", "clone", "-q", "--mirror", str(work), str(mirror)], check=True, env=git_env
    )
    subprocess.run(["git", "remote", "set-url", "origin", url], cwd=mirror, check=True)
    return mirror


def _operations(url: str, mirror: Path, tmp_path: Path, env_for):
    """Every git_ops network operation against `url`, each with env_for(url, lfs)."""
    return {
        "clone": lambda: git_ops.clone_mirror(
            url, str(tmp_path / "clone"), env=env_for(url, False), timeout=30, dry_run=False
        ),
        "ls_remote": lambda: git_ops.ls_remote(url, env=env_for(url, False), timeout=30),
        "fetch": lambda: git_ops.fetch_mirror(
            str(mirror), url, env=env_for(url, False), timeout=30, dry_run=False
        ),
        "push": lambda: git_ops.push_mirror(
            str(mirror), url, env=env_for(url, False), timeout=30, dry_run=False
        ),
        "lfs_fetch": lambda: git_ops.lfs_fetch_all(
            str(mirror), url, env=env_for(url, True), timeout=30, dry_run=False
        ),
        "lfs_push": lambda: git_ops.lfs_push_all(
            str(mirror), url, env=env_for(url, True), timeout=30, dry_run=False
        ),
    }


@pytest.fixture()
def single_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    from tenacity import stop_after_attempt

    monkeypatch.setitem(git_ops._RETRY_POLICY, "stop", stop_after_attempt(1))


@pytest.mark.parametrize("where", ["home", "repo"])
@pytest.mark.parametrize("suffix", ["/g/p.git//", "/g/p.git/", "/g/p.git", "", "/"])
def test_network_operations_never_talk_over_unverified_tls(
    tmp_path: Path, https_server: tuple[int, list], single_attempt: None, suffix: str, where: str
) -> None:
    """N1: with gitbit's environment, no planted sslVerify=false lets a request through."""
    port, hits = https_server
    url = f"https://localhost:{port}/g/p.git"
    mirror = _lfs_mirror(tmp_path, url)
    scope = f"https://localhost:{port}{suffix}"
    if where == "home":
        (Path(os.environ["HOME"]) / ".gitconfig").write_text(
            f'[http "{scope}"]\n\tsslVerify = false\n'
        )
    else:
        subprocess.run(
            ["git", "config", f"http.{scope}.sslVerify", "false"], cwd=mirror, check=True
        )

    def gitbit_env(u: str, lfs: bool) -> dict[str, str]:
        env = build_auth_env(None, child_env(), url=u)
        return env if not lfs else env  # lfs_* add lfs_env themselves

    for name, run in _operations(url, mirror, tmp_path, gitbit_env).items():
        with pytest.raises(GitMirrorError):
            run()
        assert hits == [], name


def test_guard_fails_closed_before_any_request(
    tmp_path: Path, https_server: tuple[int, list], single_attempt: None, monkeypatch
) -> None:
    """Layer 2 alone: if a planted key beats the forced ones, nothing is sent at all."""
    port, hits = https_server
    url = f"https://localhost:{port}/g/p.git"
    mirror = _lfs_mirror(tmp_path, url)
    (Path(os.environ["HOME"]) / ".gitconfig").write_text(
        f'[http "https://localhost:{port}/g/p.git//"]\n\tsslVerify = false\n'
        f'[http "https://localhost:{port}"]\n\tsslVerify = false\n'
    )
    # Simulate a gap in layer 1: only the generic key, as before N1.
    generic = dict(child_env(), GIT_TERMINAL_PROMPT="0", GIT_CONFIG_COUNT="1")
    generic.update(GIT_CONFIG_KEY_0="http.sslVerify", GIT_CONFIG_VALUE_0="true")
    monkeypatch.setattr(git_ops, "_tls_scopes", lambda remote_url: [])
    control = subprocess.run(["git", "ls-remote", url], env=generic, capture_output=True)
    assert hits, control.stderr  # without the guard git really talks to the server
    hits.clear()
    for name, run in _operations(url, mirror, tmp_path, lambda u, lfs: dict(generic)).items():
        with pytest.raises(TLSVerificationDisabledError, match="disables TLS"):
            run()
        assert hits == [], name
