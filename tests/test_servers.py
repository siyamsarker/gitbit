"""The bounded test helpers (tests/servers.py) really are bounded."""

from __future__ import annotations

import socket
import subprocess
import sys
import time
import urllib.request
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from tests import servers


class _Ok(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args: object) -> None:
        pass


def test_a_stalled_client_blocks_neither_requests_nor_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(servers, "IO_TIMEOUT", 0.5)
    start = time.monotonic()
    with servers.serve(_Ok) as server:
        stalled = socket.create_connection(("127.0.0.1", server.server_port))
        stalled.send(b"GET / HT")  # never finished
        url = f"http://127.0.0.1:{server.server_port}/"
        with urllib.request.urlopen(url, timeout=5) as resp:  # nosec B310 - local test
            assert resp.read() == b"ok"
    stalled.close()
    assert time.monotonic() - start < 5


def test_a_tls_client_that_never_handshakes_cannot_block_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil
    import ssl

    if shutil.which("openssl") is None:
        pytest.skip("needs openssl")
    cert, key = tmp_path / "c.pem", tmp_path / "k.pem"
    servers.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1"]
        + ["-subj", "/CN=localhost", "-keyout", str(key), "-out", str(cert)],
        check=True,
        capture_output=True,
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert), str(key))
    monkeypatch.setattr(servers, "IO_TIMEOUT", 0.5)
    start = time.monotonic()
    with servers.serve(_Ok, tls=ctx) as server:
        silent = socket.create_connection(("127.0.0.1", server.server_port))
        time.sleep(0.1)
    silent.close()
    assert time.monotonic() - start < 5


def test_run_kills_the_whole_group_at_the_timeout() -> None:
    # The child's own child keeps the pipes open: plain subprocess.run would
    # wait for it after killing only the child.
    start = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        servers.run(["sh", "-c", "sleep 30 & sleep 30"], timeout=0.5, capture_output=True)
    assert time.monotonic() - start < 10


def test_run_returns_like_subprocess_run() -> None:
    result = servers.run([sys.executable, "-c", "print('hi')"], capture_output=True, text=True)
    assert result.returncode == 0 and result.stdout == "hi\n"
    with pytest.raises(subprocess.CalledProcessError):
        servers.run([sys.executable, "-c", "raise SystemExit(3)"], check=True)


def test_low_speed_env_sets_gits_limits() -> None:
    env = servers.low_speed_env({"A": "1"})
    assert env == {"A": "1", "GIT_HTTP_LOW_SPEED_LIMIT": "1", "GIT_HTTP_LOW_SPEED_TIME": "10"}
