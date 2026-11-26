"""Bounded local servers and child processes for the tests that use real ones.

A test that fails must never hang the suite (lab: one pytest run hung for
more than 10 minutes after a failure near the real-redirect tests: 4 threads,
no children). Everything here has a time limit:

  - serve(): a threaded HTTP(S) server on 127.0.0.1. Each connection is
    handled in its own daemon thread with a socket timeout (IO_TIMEOUT), so
    a client that connects and stalls (or a TLS handshake that never
    completes - it runs in that thread too, never in the accept loop) can
    neither block the server nor shutdown(). On exit the accept loop is
    stopped and its thread joined with a timeout; the socket is closed.
  - run(): subprocess.run() for a git (or ssh) command that talks to such a
    server: it runs in its own process group, which is SIGKILLed when the
    timeout expires - git's helpers (git-remote-http) included, so the
    pipes close and the call returns - and git's own low-speed limit stops
    a transfer that stalls.
"""

from __future__ import annotations

import contextlib
import os
import signal
import socket
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Iterator, Optional

# Seconds a connection may block on a read or write (incl. the TLS handshake).
IO_TIMEOUT = 10.0
# Default seconds a child process may run.
RUN_TIMEOUT = 60.0
# Seconds allowed for the accept loop to stop.
SHUTDOWN_TIMEOUT = 10.0


class _Server(ThreadingHTTPServer):
    daemon_threads = True  # never joined at close: a stuck handler cannot block it
    block_on_close = False
    tls: Optional[ssl.SSLContext] = None

    def finish_request(self, request: Any, client_address: Any) -> None:
        request.settimeout(IO_TIMEOUT)
        if self.tls is None:
            super().finish_request(request, client_address)
            return
        wrapped = self.tls.wrap_socket(request, server_side=True)  # handshake: timed
        try:
            super().finish_request(wrapped, client_address)
        finally:
            wrapped.close()

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A client that gives up (refused certificate, timeout) is not an error here."""


@contextlib.contextmanager
def serve(
    handler: type[BaseHTTPRequestHandler], tls: Optional[ssl.SSLContext] = None
) -> Iterator[ThreadingHTTPServer]:
    """Run `handler` on 127.0.0.1 (an ephemeral port) until the block ends."""
    server = _Server(("127.0.0.1", 0), handler)
    server.tls = tls
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()  # returns within poll_interval: handlers run elsewhere
        thread.join(SHUTDOWN_TIMEOUT)
        server.server_close()


def low_speed_env(env: Optional[dict[str, str]] = None) -> dict[str, str]:
    """`env` (default: os.environ) with git's low-speed limit: a transfer below
    1 byte/s for 10 s is aborted by git itself."""
    result = dict(os.environ if env is None else env)
    result.update(GIT_HTTP_LOW_SPEED_LIMIT="1", GIT_HTTP_LOW_SPEED_TIME="10")
    return result


def run(
    cmd: list[str], *, timeout: float = RUN_TIMEOUT, **kwargs: Any
) -> subprocess.CompletedProcess[Any]:
    """subprocess.run() whose whole process group is SIGKILLed after `timeout`.

    Accepts subprocess.run's capture_output / text / check / cwd / env.

    Raises:
        subprocess.TimeoutExpired: The command (group killed) did not finish.
        subprocess.CalledProcessError: check=True and it failed.
    """
    check = kwargs.pop("check", False)
    if kwargs.pop("capture_output", False):
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    process = subprocess.Popen(cmd, start_new_session=True, **kwargs)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=SHUTDOWN_TIMEOUT)
        raise
    finally:
        if process.poll() is None:  # e.g. an exception while communicating
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait(SHUTDOWN_TIMEOUT)
    result = subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)
    if check:
        result.check_returncode()
    return result


def listening_socket() -> socket.socket:
    """A TCP socket listening on 127.0.0.1 (an ephemeral port), with a timeout."""
    server = socket.socket()
    server.settimeout(IO_TIMEOUT)
    server.bind(("127.0.0.1", 0))
    server.listen(4)
    return server
