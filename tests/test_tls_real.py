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


@pytest.mark.parametrize("suffix", ["", "/", "/g/p.git"])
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
