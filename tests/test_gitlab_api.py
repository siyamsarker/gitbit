"""Tests for gitbit.gitlab_api (HTTP mocked with `responses`, plus real local servers)."""

from __future__ import annotations

import os
import re
import signal
import stat
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator

import pytest
import requests
import responses

from gitbit import cancel
from gitbit.exceptions import GitLabAPIError, OperationCancelled, UnsafePathError
from gitbit.gitlab_api import GitLabClient, Version, client_for
from tests import servers

BASE = "https://gl.example.com"
API = f"{BASE}/api/v4"


@pytest.fixture()
def sleeps() -> list:
    return []


@pytest.fixture()
def client(sleeps: list) -> GitLabClient:
    return GitLabClient(BASE + "/", "glpat-api-token-xyz", sleep=sleeps.append)


class TestVersion:
    @pytest.mark.parametrize(
        "text, expected",
        [
            ("13.12.15", Version(13, 12, 15)),
            ("16.8.1-ee", Version(16, 8, 1)),
            ("17.0", Version(17, 0, 0)),
        ],
    )
    def test_parse(self, text: str, expected: Version) -> None:
        assert Version.parse(text) == expected

    def test_parse_invalid(self) -> None:
        with pytest.raises(GitLabAPIError, match="Unrecognised"):
            Version.parse("unknown")

    def test_ordering_and_str(self) -> None:
        assert Version(13, 12, 15) < Version(14, 0, 0)
        assert str(Version(16, 8, 1)) == "16.8.1"


class TestTransport:
    @responses.activate
    def test_sends_private_token_header(self, client: GitLabClient) -> None:
        responses.get(f"{API}/version", json={"version": "16.8.1-ee"})
        assert client.version() == Version(16, 8, 1)
        assert client.raw_version() == "16.8.1-ee"
        assert responses.calls[0].request.headers["PRIVATE-TOKEN"] == "glpat-api-token-xyz"

    def test_tls_verification_settings(self) -> None:
        assert GitLabClient(BASE, "tok-1234")._session.verify is True
        assert GitLabClient(BASE, "tok-1234", ca_bundle="/ca.pem")._session.verify == "/ca.pem"

    @responses.activate
    def test_configured_ca_bundle_beats_env_ca_bundle(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # requests replaces a verify of None/True with $REQUESTS_CA_BUNDLE, so the
        # configured CA must be passed explicitly on every request to win.
        monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/env/requests-ca.pem")
        monkeypatch.setenv("CURL_CA_BUNDLE", "/env/curl-ca.pem")
        c = GitLabClient(BASE, "tok-1234", ca_bundle="/cfg/ca.pem")
        merged = c._session.merge_environment_settings(API, {}, None, c._verify, None)
        assert merged["verify"] == "/cfg/ca.pem"
        responses.get(f"{API}/user", json={})
        c.current_user()
        assert responses.calls[0].request.req_kwargs["verify"] == "/cfg/ca.pem"

    @responses.activate
    def test_env_cannot_disable_tls_verification(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Without a configured CA, requests' own environment handling applies:
        # an env bundle may replace the trust store, but never turn verification off.
        monkeypatch.setenv("REQUESTS_CA_BUNDLE", "")
        monkeypatch.setenv("CURL_CA_BUNDLE", "")
        responses.get(f"{API}/user", json={})
        GitLabClient(BASE, "tok-1234").current_user()
        assert responses.calls[0].request.req_kwargs["verify"] is True

    @responses.activate
    def test_get_retries_5xx_then_succeeds(self, client: GitLabClient, sleeps: list) -> None:
        responses.get(f"{API}/user", status=503)
        responses.get(f"{API}/user", status=502)
        responses.get(f"{API}/user", json={"username": "root", "is_admin": True})
        assert client.current_user()["is_admin"] is True
        assert sleeps == [2, 4]

    @responses.activate
    def test_retry_after_header_is_honoured(self, client: GitLabClient, sleeps: list) -> None:
        responses.get(f"{API}/user", status=429, headers={"Retry-After": "17"})
        responses.get(f"{API}/user", json={})
        client.current_user()
        assert sleeps == [17]

    @pytest.mark.parametrize(
        "retry_after, expected",
        [
            ("Thu, 01 Jan 1970 00:01:40 GMT", 40),  # 100 s after epoch, clock at 60 s
            ("Thu, 01 Jan 1970 00:01:40 -0000", 40),  # no timezone: HTTP-dates are GMT
            ("Thu, 01 Jan 1970 00:00:10 GMT", 0),  # already in the past
            ("300", 300),  # exactly the cap
            ("soon", 2),  # unparseable: exponential backoff
            ("\u00b2", 2),  # superscript two: str.isdigit() but not an ASCII number
            ("\u0661\u0662", 2),  # Arabic-Indic digits
        ],
    )
    @responses.activate
    def test_retry_after_forms(self, sleeps: list, retry_after: str, expected: int) -> None:
        c = GitLabClient(BASE, "tok-1234", sleep=sleeps.append, clock=lambda: 60.0)
        responses.get(f"{API}/user", status=503, headers={"Retry-After": retry_after})
        responses.get(f"{API}/user", json={})
        c.current_user()
        assert sleeps == [expected]

    @pytest.mark.parametrize("retry_after", ["301", "Thu, 01 Jan 1970 00:06:01 GMT", "9" * 4000])
    @responses.activate
    def test_retry_after_above_cap_fails_instead_of_sleeping(
        self, sleeps: list, retry_after: str
    ) -> None:
        c = GitLabClient(BASE, "tok-1234", sleep=sleeps.append, clock=lambda: 0.0)
        responses.get(f"{API}/user", status=429, headers={"Retry-After": retry_after})
        with pytest.raises(GitLabAPIError, match="Retry-After .* more than the 300s") as exc:
            c.current_user()
        assert exc.value.status == 429
        assert sleeps == []
        assert len(responses.calls) == 1

    @responses.activate
    def test_get_gives_up_after_max_attempts(self, client: GitLabClient, sleeps: list) -> None:
        responses.get(f"{API}/user", status=500)
        with pytest.raises(GitLabAPIError) as exc:
            client.current_user()
        assert exc.value.status == 500
        assert len(responses.calls) == 6

    @responses.activate
    def test_post_not_retried_on_5xx(self, client: GitLabClient) -> None:
        responses.post(f"{API}/projects/5/export", status=500)
        with pytest.raises(GitLabAPIError):
            client.schedule_export(5)
        assert len(responses.calls) == 1

    @responses.activate
    def test_post_retried_on_429(self, client: GitLabClient) -> None:
        responses.post(f"{API}/projects/5/export", status=429)
        responses.post(f"{API}/projects/5/export", status=202)
        client.schedule_export(5)
        assert len(responses.calls) == 2

    @responses.activate
    def test_connection_error_retried_for_get_only(
        self, client: GitLabClient, sleeps: list
    ) -> None:
        responses.get(f"{API}/user", body=requests.ConnectionError("reset"))
        responses.get(f"{API}/user", json={"username": "u"})
        assert client.current_user()["username"] == "u"
        responses.post(f"{API}/projects/1/export", body=requests.ConnectionError("reset"))
        with pytest.raises(GitLabAPIError, match="failed"):
            client.schedule_export(1)

    @responses.activate
    def test_certificate_error_is_not_retried(self, client: GitLabClient, sleeps: list) -> None:
        responses.get(
            f"{API}/user",
            body=requests.exceptions.SSLError("[SSL: CERTIFICATE_VERIFY_FAILED] self-signed"),
        )
        with pytest.raises(GitLabAPIError) as exc:
            client.current_user()
        assert len(responses.calls) == 1 and sleeps == []
        assert f"TLS certificate verification failed (SSLError) for {BASE}:443" in str(exc.value)
        assert '"ca_bundle"' in str(exc.value)

    @responses.activate
    def test_certificate_error_with_a_configured_ca_bundle_names_that_bundle(
        self, sleeps: list
    ) -> None:
        """Lab: with a wrong ca_bundle set, the message still said 'set ca_bundle'."""
        client = GitLabClient(
            BASE, "tok-1234", ca_bundle="/etc/ssl/wrong-ca.pem", sleep=sleeps.append
        )
        responses.get(
            f"{API}/user",
            body=requests.exceptions.SSLError("[SSL: CERTIFICATE_VERIFY_FAILED] unknown CA"),
        )
        with pytest.raises(GitLabAPIError) as exc:
            client.current_user()
        message = str(exc.value)
        # Lab: the sentence after the full stop started with a lowercase 'the'.
        assert message == (
            f"GET /user: TLS certificate verification failed (SSLError) for {BASE}:443. "
            f"The configured ca_bundle /etc/ssl/wrong-ca.pem does not verify this server "
            f"({BASE}:443): point ca_bundle at a PEM file containing the CA that issued its "
            "certificate"
        )
        assert "set " not in message and sleeps == []

    # GitLab's answer to POST /projects/:id/export while an export is queued or
    # running (lib/api/project_export.rb; lab 18.11 -> 19.1: HTTP 400).
    EXPORT_RUNNING_BODY = (
        '{"message":"An export is already running or queued for this project. '
        "Please try again once it's done.\"}"
    )

    @responses.activate
    def test_http_error_keeps_the_request_and_the_json_message(self, client: GitLabClient) -> None:
        responses.post(f"{API}/projects/6/export", status=400, body=self.EXPORT_RUNNING_BODY)
        with pytest.raises(GitLabAPIError) as exc:
            client.schedule_export(6)
        assert exc.value.status == 400
        assert exc.value.request == "POST /projects/6/export"
        assert exc.value.server_message == (
            "An export is already running or queued for this project. "
            "Please try again once it's done."
        )

    @pytest.mark.parametrize(
        "body",
        [
            "An export is already running or queued for this project.",  # not JSON
            '["An export is already running or queued"]',  # JSON, not an object
            '{"message":{"base":["An export is already running or queued"]}}',  # not a string
            '{"error":"An export is already running or queued"}',  # no message field
            '{"message":"An export is already running or queued',  # cut off
            "[" * 200_000,  # nested past the parser's recursion limit
        ],
    )
    @responses.activate
    def test_server_message_only_from_a_json_string_message(
        self, client: GitLabClient, body: str
    ) -> None:
        responses.post(f"{API}/projects/6/export", status=400, body=body)
        with pytest.raises(GitLabAPIError) as exc:
            client.schedule_export(6)
        assert exc.value.server_message is None
        assert exc.value.request == "POST /projects/6/export"

    MIB = 1024 * 1024

    @pytest.mark.parametrize(
        "body, expected",
        [
            ("[" * MIB, None),  # nesting: RecursionError
            ('{"message":' + "1" * MIB + "}", None),  # int digit limit: ValueError
            ('{"message":"' + "\\u0041" * (MIB // 6) + '"}', "A" * 250),  # escapes
            ('{"message":"a' + " " * MIB + 'b"}', "a" + " " * 249),  # blank run
            (" " * MIB + '{"message":"ok"}', "ok"),
        ],
    )
    def test_json_message_is_fast_on_a_huge_body(self, body: str, expected: Any) -> None:
        """The error body is read up to 1 MiB of server text: parsing it stays fast."""
        import time

        from gitbit.gitlab_api import _json_message

        start = time.monotonic()
        message = _json_message(body)
        assert time.monotonic() - start < 1.0
        if expected is None:
            assert message is None
        else:
            assert message is not None and message.startswith(expected)

    @responses.activate
    def test_server_message_is_cleaned(self, client: GitLabClient) -> None:
        from gitbit.redact import register_secret

        register_secret("glpat-message-SECRET")
        responses.get(
            f"{API}/user",
            status=403,
            body='{"message":"\\u001b[31mno\\u001b[0m glpat-message-SECRET"}',
        )
        with pytest.raises(GitLabAPIError) as exc:
            client.current_user()
        assert exc.value.server_message == "no ***"

    def test_errors_without_an_http_answer_have_no_request_fields(self) -> None:
        error = GitLabAPIError("GET /user: ConnectionError (https://h:443): request failed")
        assert error.status is None and error.request is None and error.server_message is None

    @responses.activate
    def test_error_message_redacts_token(self, client: GitLabClient) -> None:
        responses.get(f"{API}/user", status=401, body="bad token glpat-api-token-xyz")
        with pytest.raises(GitLabAPIError) as exc:
            client.current_user()
        assert "glpat-api-token-xyz" not in str(exc.value)
        assert exc.value.status == 401

    @responses.activate
    def test_error_body_terminal_sequences_are_stripped(self, client: GitLabClient) -> None:
        """S10(b): an OSC/CSI payload in an error body never reaches a terminal or log."""
        from tests.test_redact import PAYLOAD, assert_clean

        responses.get(f"{API}/user", status=403, body=f"forbidden {PAYLOAD} by policy")
        with pytest.raises(GitLabAPIError) as exc:
            client.current_user()
        assert_clean(str(exc.value))
        assert "forbidden linkred by policy" in str(exc.value)

    @responses.activate
    @pytest.mark.parametrize("index", range(6))
    def test_split_token_in_error_body_is_masked(self, client: GitLabClient, index: int) -> None:
        from gitbit.redact import register_secret
        from tests.test_redact import SPLIT_TOKEN, SPLITS, assert_no_token

        register_secret(SPLIT_TOKEN)
        responses.get(f"{API}/user", status=403, body=f"echo {SPLITS[index]}")
        with pytest.raises(GitLabAPIError) as exc:
            client.current_user()
        assert_no_token(str(exc.value))

    @responses.activate
    @pytest.mark.parametrize("offset", [1, 5, 9, 15])
    def test_error_body_is_cleaned_before_it_is_cut(
        self, client: GitLabClient, offset: int
    ) -> None:
        """WP-SEC2 review: the body was cut at 500 characters and then cleaned, so
        a secret across the cut lost its tail and only its head was shown. Now the
        whole body is cleaned first, then cut (redact.truncate) to 500 characters."""
        from gitbit.redact import register_secret
        from tests.test_redact import longest_secret_run

        secret = "glpat-BODYcutQ7wz-0042"
        register_secret(secret)
        at = 250 - offset  # the kept head ends `offset` characters into the secret
        body = "." * at + secret + "." * 2000 + "TAIL"
        responses.get(f"{API}/user", status=403, body=body)
        with pytest.raises(GitLabAPIError) as exc:
            client.current_user()
        message = str(exc.value)
        assert longest_secret_run(message, secret) < 4, message
        assert "characters omitted ...]" in message and message.endswith("TAIL")

    @responses.activate
    @pytest.mark.parametrize("method", ["GET", "POST"])
    def test_huge_error_body_is_read_only_up_to_the_cap(
        self, client: GitLabClient, method: str
    ) -> None:
        """Security review: the whole error body was read and cleaned. Only the
        first _ERROR_BODY_READ bytes are read now (then cleaned whole, then cut)."""
        import io
        import time

        from gitbit.gitlab_api import _ERROR_BODY_READ

        class Endless(io.RawIOBase):
            """50 MB of 'x' that counts how much of it was read."""

            size, sent = 50 * 1024 * 1024, 0

            def readable(self) -> bool:
                return True

            def readinto(self, buffer: Any) -> int:
                n = min(len(buffer), self.size - self.sent)
                buffer[:n] = b"x" * n
                self.sent += n
                return n

        raw = Endless()
        url = f"{API}/user" if method == "GET" else f"{API}/projects/1/export"
        responses.add(method, url, status=400, body=io.BufferedReader(raw))
        start = time.perf_counter()
        with pytest.raises(GitLabAPIError, match="HTTP 400") as exc:
            if method == "GET":
                client.current_user()
            else:
                client.schedule_export(1)
        assert time.perf_counter() - start < 1.0
        assert raw.sent <= _ERROR_BODY_READ + 256 * 1024, raw.sent
        assert "characters omitted ...]" in str(exc.value)

    @responses.activate
    @pytest.mark.parametrize("offset", [1, 5, 9, 15])
    def test_secret_across_the_tail_cut_of_an_error_body_is_masked(
        self, client: GitLabClient, offset: int
    ) -> None:
        from gitbit.redact import register_secret
        from tests.test_redact import longest_secret_run

        secret = "glpat-TAILcutQ7wz-0042"
        register_secret(secret)
        # The kept tail (last 250 characters) starts `offset` characters before
        # the secret ends.
        body = "HEAD" + "." * 2000 + secret + "." * (250 - offset)
        responses.get(f"{API}/user", status=403, body=body)
        with pytest.raises(GitLabAPIError) as exc:
            client.current_user()
        assert longest_secret_run(str(exc.value), secret) < 4, str(exc.value)

    @responses.activate
    def test_error_body_that_breaks_off_is_still_an_api_error(self, client: GitLabClient) -> None:
        import io

        class Broken(io.RawIOBase):
            done = False

            def readable(self) -> bool:
                return True

            def readinto(self, buffer: Any) -> int:
                if self.done:
                    raise OSError("connection reset")
                self.done = True
                buffer[:12] = b"partial body"
                return 12

        responses.post(f"{API}/projects/1/export", status=400, body=io.BufferedReader(Broken(), 12))
        with pytest.raises(GitLabAPIError, match="returned HTTP 400"):
            client.schedule_export(1)

    @responses.activate
    def test_error_body_in_an_unknown_charset_is_decoded_safely(self, client: GitLabClient) -> None:
        responses.get(
            f"{API}/user",
            status=403,
            body=b"denied \xff\xfe",
            content_type="text/plain; charset=no-such-codec",
        )
        with pytest.raises(GitLabAPIError, match="HTTP 403: denied"):
            client.current_user()

    @pytest.mark.parametrize("url", ["https://gl.exa\tmple.com", "https://[gl/"])
    def test_unparseable_base_url_is_an_api_error(self, url: str) -> None:
        """No raw urllib3/requests traceback for a URL the parsers reject."""
        with pytest.raises(GitLabAPIError, match="invalid GitLab URL"):
            GitLabClient(url, "glpat-x-token")

    def test_missing_response_is_an_error_not_an_assert(self, client: GitLabClient) -> None:
        """S10(c): the check holds under `python -O`, which strips assert statements."""
        from unittest.mock import patch

        with patch.object(client, "_request", return_value=None):
            for call in (
                lambda: client.get("/user"),
                lambda: list(client.paginate("/users")),
                lambda: client.schedule_export(5),
            ):
                with pytest.raises(GitLabAPIError, match="no response"):
                    call()

    @responses.activate
    def test_not_found_returns_none(self, client: GitLabClient) -> None:
        responses.get(f"{API}/projects/g%2Fsub%2Fapp", status=404)
        assert client.project("g/sub/app") is None

    @responses.activate
    def test_project_with_statistics(self, client: GitLabClient) -> None:
        responses.get(f"{API}/projects/g%2Fapp", json={"id": 3})
        assert client.project("g/app", statistics=True) == {"id": 3}
        assert "statistics=true" in responses.calls[0].request.url

    @responses.activate
    def test_namespace_and_settings(self, client: GitLabClient) -> None:
        responses.get(f"{API}/namespaces/g%2Fsub", json={"id": 9})
        responses.get(f"{API}/application/settings", json={"import_sources": []})
        assert client.namespace("g/sub") == {"id": 9}
        assert client.app_settings() == {"import_sources": []}

    @responses.activate
    def test_namespace_projects_of_a_group_and_of_a_user(self, client: GitLabClient) -> None:
        responses.get(f"{API}/groups/9/projects", json=[{"name": "App"}])
        responses.get(f"{API}/users/alice/projects", json=[{"name": "Tool"}])
        group = {"id": 9, "kind": "group", "full_path": "g/sub", "path": "sub"}
        user = {"id": 4, "kind": "user", "full_path": "alice", "path": "alice"}
        assert client.namespace_projects(group, "App") == [{"name": "App"}]
        assert client.namespace_projects(user, "Tool") == [{"name": "Tool"}]
        group_query = responses.calls[0].request.params
        assert group_query["search"] == "App" and group_query["include_subgroups"] == "false"
        assert group_query["with_shared"] == "false"
        assert responses.calls[1].request.params["search"] == "Tool"


def public_dns(host: str) -> list[str]:
    """Test resolver: every hostname resolves to a public address."""
    return ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"]


def no_dns(host: str) -> list[str]:
    raise AssertionError(f"unexpected DNS lookup of {host}")


@pytest.fixture()
def storage_client(sleeps: list) -> GitLabClient:
    """A client allowed to follow redirects to an object store and a CDN."""
    return GitLabClient(
        BASE,
        "glpat-api-token-xyz",
        sleep=sleeps.append,
        allowed_redirect_hosts=["Objects.Example.NET", "cdn.example.org", "gl.example.com"],
        resolver=public_dns,
    )


def _in_thread(func: Callable[[], Any]) -> Any:
    """func()'s result, run in a new thread (an exception is re-raised here)."""
    import threading

    out: dict[str, Any] = {}

    def run() -> None:
        try:
            out["value"] = func()
        except BaseException as e:  # pragma: no cover - re-raised below
            out["error"] = e

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(10)
    if "error" in out:  # pragma: no cover
        raise out["error"]
    return out["value"]


class TestThreads:
    """requests.Session is not documented as thread-safe, and migrate and
    preflight share one GitLabClient per server across worker threads: each
    thread gets its own Session, configured exactly like the first."""

    def test_each_thread_has_its_own_identically_configured_session(self) -> None:
        c = GitLabClient(BASE, "glpat-thread-token", ca_bundle="/ca.pem")
        main = c._session
        assert c._session is main  # one per thread, kept
        other = _in_thread(lambda: c._session)
        assert other is not main
        for session in (main, other):
            assert session.headers["PRIVATE-TOKEN"] == "glpat-thread-token"
            assert session.verify == "/ca.pem"
            assert session.trust_env is True  # proxy variables keep working
            assert session.max_redirects == requests.Session().max_redirects
        assert dict(other.headers) == dict(main.headers)

    def test_an_injected_session_serves_every_thread(self) -> None:
        injected = requests.Session()
        c = GitLabClient(BASE, "glpat-thread-token", session=injected)
        assert c._session is injected
        assert _in_thread(lambda: c._session) is injected
        assert injected.headers["PRIVATE-TOKEN"] == "glpat-thread-token"

    def test_a_finished_threads_session_is_closed(self, mocker: Any) -> None:
        import gc

        c = GitLabClient(BASE, "glpat-thread-token")
        close = mocker.spy(requests.Session, "close")
        session_id = _in_thread(lambda: id(c._session))
        gc.collect()
        assert [id(call.args[0]) for call in close.call_args_list] == [session_id]

    @responses.activate
    def test_concurrent_requests_and_redirects(self, storage_client: GitLabClient) -> None:
        """Many threads at once: every answer reaches its own caller, each
        thread uses only its own session, and the token never leaves the
        server's origin on a redirect followed in a worker thread."""
        from concurrent.futures import ThreadPoolExecutor

        foreign = "https://objects.example.net/bucket/x"
        for n in range(40):
            responses.get(f"{API}/projects/{n}", json={"id": n})
        responses.get(f"{API}/user", status=302, headers={"Location": foreign})
        responses.get(foreign, json={"username": "u"})
        used: dict[int, set[int]] = {}
        original = requests.Session.request

        def request(session: requests.Session, *a: Any, **k: Any) -> Any:
            import threading

            used.setdefault(threading.get_ident(), set()).add(id(session))
            return original(session, *a, **k)

        with mock_request(request):
            with ThreadPoolExecutor(max_workers=8) as pool:
                found = list(pool.map(lambda n: storage_client.project(n), range(40)))
                users = list(pool.map(lambda _: storage_client.current_user(), range(8)))
        assert [p["id"] for p in found if p] == list(range(40))
        assert users == [{"username": "u"}] * 8
        assert all(len(ids) == 1 for ids in used.values())  # one session per thread
        assert len({i for ids in used.values() for i in ids}) == len(used)  # never shared
        for call in responses.calls:
            sent = call.request.headers.get("PRIVATE-TOKEN")
            assert sent == ("glpat-api-token-xyz" if call.request.url.startswith(API) else None)


@contextmanager
def mock_request(replacement: Callable[..., Any]) -> Iterator[None]:
    original = requests.Session.request
    requests.Session.request = replacement  # type: ignore[method-assign]
    try:
        yield
    finally:
        requests.Session.request = original  # type: ignore[method-assign]


class TestRedirects:
    """Redirects are followed by gitbit itself so PRIVATE-TOKEN never leaves the server."""

    FOREIGN = "https://objects.example.net/bucket/export.tar.gz?signature=abc"

    @responses.activate
    def test_cross_origin_redirect_drops_token_and_streams(
        self, storage_client: GitLabClient, tmp_path: Path
    ) -> None:
        responses.get(
            f"{API}/projects/7/export/download", status=302, headers={"Location": self.FOREIGN}
        )
        responses.get(self.FOREIGN, body=b"archive-bytes")
        dest = tmp_path / "a.tar.gz"
        assert storage_client.download_export(7, str(dest)) == len(b"archive-bytes")
        assert dest.read_bytes() == b"archive-bytes"
        assert responses.calls[0].request.headers["PRIVATE-TOKEN"] == "glpat-api-token-xyz"
        assert "PRIVATE-TOKEN" not in responses.calls[1].request.headers
        assert responses.calls[1].request.url == self.FOREIGN

    @responses.activate
    def test_other_port_on_same_host_is_another_origin(self, storage_client: GitLabClient) -> None:
        other = "https://gl.example.com:8443/api/v4/user"
        responses.get(f"{API}/user", status=302, headers={"Location": other})
        responses.get(other, json={"username": "u"})
        storage_client.current_user()
        assert "PRIVATE-TOKEN" not in responses.calls[1].request.headers

    @responses.activate
    def test_token_absent_on_every_off_origin_hop(self, storage_client: GitLabClient) -> None:
        cdn = "https://cdn.example.org/a"
        responses.get(f"{API}/user", status=302, headers={"Location": self.FOREIGN})
        responses.get(self.FOREIGN, status=307, headers={"Location": cdn})
        responses.get(cdn, json={"username": "u"})
        assert storage_client.current_user() == {"username": "u"}
        assert [("PRIVATE-TOKEN" in c.request.headers) for c in responses.calls] == [
            True,
            False,
            False,
        ]

    @responses.activate
    def test_redirect_back_to_origin_after_leaving_refused(
        self, storage_client: GitLabClient
    ) -> None:
        responses.get(f"{API}/user", status=302, headers={"Location": self.FOREIGN})
        responses.get(self.FOREIGN, status=302, headers={"Location": f"{API}/users/1"})
        with pytest.raises(GitLabAPIError, match="back to the GitLab server"):
            storage_client.current_user()
        assert len(responses.calls) == 2
        assert "PRIVATE-TOKEN" not in responses.calls[1].request.headers

    @responses.activate
    def test_host_not_allowlisted_refused(self, sleeps: list) -> None:
        c = GitLabClient(BASE, "glpat-api-token-xyz", sleep=sleeps.append, resolver=no_dns)
        responses.get(f"{API}/user", status=302, headers={"Location": self.FOREIGN})
        with pytest.raises(GitLabAPIError) as exc:
            c.current_user()
        assert "objects.example.net" in str(exc.value)
        assert "allowed_redirect_hosts" in str(exc.value)
        assert len(responses.calls) == 1
        assert sleeps == []  # refused, not retried

    @pytest.mark.parametrize(
        "address",
        [
            "169.254.169.254",
            "127.0.0.1",
            "::1",
            "fe80::1%en0",
            "::ffff:127.0.0.1",
            "0.0.0.0",
            "::127.0.0.1",  # IPv4-compatible
            "64:ff9b::7f00:1",  # NAT64 well-known prefix -> 127.0.0.1
            "64:ff9b::a9fe:a9fe",  # NAT64 -> 169.254.169.254
            "2002:7f00:1::1",  # 6to4 -> 127.0.0.1
            "2002:a9fe:a9fe::",  # 6to4 -> 169.254.169.254
        ],
    )
    @responses.activate
    def test_allowlisted_host_resolving_to_internal_address_refused(
        self, sleeps: list, address: str
    ) -> None:
        c = GitLabClient(
            BASE,
            "glpat-api-token-xyz",
            sleep=sleeps.append,
            allowed_redirect_hosts=["objects.example.net"],
            resolver=lambda host: ["93.184.216.34", address],  # any bad address refuses
        )
        responses.get(f"{API}/user", status=302, headers={"Location": self.FOREIGN})
        with pytest.raises(GitLabAPIError, match="loopback or link-local"):
            c.current_user()
        assert len(responses.calls) == 1

    @pytest.mark.parametrize(
        "location, host",
        [
            ("https://127.0.0.1/latest/meta-data", "127.0.0.1"),
            ("https://[::1]:8443/x", "::1"),
            ("https://169.254.169.254/latest/meta-data", "169.254.169.254"),
        ],
    )
    @responses.activate
    def test_ip_literal_internal_address_refused_even_if_allowlisted(
        self, sleeps: list, location: str, host: str
    ) -> None:
        c = GitLabClient(
            BASE,
            "glpat-api-token-xyz",
            sleep=sleeps.append,
            allowed_redirect_hosts=[host],
            resolver=no_dns,
        )
        responses.get(f"{API}/user", status=302, headers={"Location": location})
        with pytest.raises(GitLabAPIError, match="loopback or link-local"):
            c.current_user()
        assert len(responses.calls) == 1

    @pytest.mark.parametrize(
        "address", ["64:ff9b::5db8:d822", "2002:5db8:d822::1", "::5db8:d822", "10.1.2.3"]
    )
    def test_embedded_public_or_private_ipv4_is_not_internal(self, address: str) -> None:
        from gitbit.gitlab_api import _is_internal_address

        assert _is_internal_address(address) is False

    @responses.activate
    def test_private_network_object_store_allowed(self, sleeps: list) -> None:
        """Self-hosted MinIO on an RFC 1918 address is a normal setup and is allowed."""
        minio_ip = "https://10.0.0.5:9000/exports/a.tar.gz"
        minio_name = "https://minio.internal/exports/b.tar.gz"
        c = GitLabClient(
            BASE,
            "glpat-api-token-xyz",
            sleep=sleeps.append,
            allowed_redirect_hosts=["10.0.0.5", "minio.internal"],
            resolver=lambda host: ["192.168.10.20"],
        )
        responses.get(f"{API}/projects/1/export", status=302, headers={"Location": minio_ip})
        responses.get(minio_ip, json={"export_status": "finished"})
        responses.get(f"{API}/projects/2/export", status=302, headers={"Location": minio_name})
        responses.get(minio_name, json={"export_status": "finished"})
        assert c.export_status(1) == "finished"
        assert c.export_status(2) == "finished"
        assert "PRIVATE-TOKEN" not in responses.calls[1].request.headers
        assert "PRIVATE-TOKEN" not in responses.calls[3].request.headers

    def test_default_resolver_uses_getaddrinfo(self, mocker) -> None:
        from gitbit import gitlab_api

        gai = mocker.patch(
            "gitbit.gitlab_api.socket.getaddrinfo",
            return_value=[
                (2, 1, 6, "", ("10.1.2.3", 0)),
                (30, 1, 6, "", ("fe80::1%en0", 0, 0, 4)),
            ],
        )
        assert gitlab_api._resolve("minio.internal") == ["10.1.2.3", "fe80::1%en0"]
        assert gai.call_args[0][0] == "minio.internal"

    @responses.activate
    def test_unresolvable_redirect_host_refused(self, mocker, sleeps: list) -> None:
        import socket

        mocker.patch(
            "gitbit.gitlab_api.socket.getaddrinfo", side_effect=socket.gaierror("no such host")
        )
        c = GitLabClient(
            BASE,
            "glpat-api-token-xyz",
            sleep=sleeps.append,
            allowed_redirect_hosts=["objects.example.net"],
        )
        responses.get(f"{API}/user", status=302, headers={"Location": self.FOREIGN})
        with pytest.raises(GitLabAPIError, match="cannot resolve redirect host"):
            c.current_user()

    @responses.activate
    def test_same_origin_redirect_keeps_token(self, client: GitLabClient) -> None:
        responses.get(f"{API}/user", status=301, headers={"Location": "/api/v4/users/1"})
        responses.get(f"{API}/users/1", json={"username": "root"})
        assert client.current_user() == {"username": "root"}
        assert responses.calls[1].request.headers["PRIVATE-TOKEN"] == "glpat-api-token-xyz"

    @responses.activate
    def test_query_comes_from_location_after_redirect(self, client: GitLabClient) -> None:
        responses.get(
            f"{API}/users", status=302, headers={"Location": f"{API}/users2?page=1&per_page=100"}
        )
        responses.get(f"{API}/users2", json=[{"id": 1}])
        assert client.users() == [{"id": 1}]
        assert responses.calls[1].request.url == f"{API}/users2?page=1&per_page=100"

    @responses.activate
    def test_https_to_http_redirect_refused(self, client: GitLabClient) -> None:
        responses.get(
            f"{API}/user", status=302, headers={"Location": "http://gl.example.com/api/v4/user"}
        )
        with pytest.raises(GitLabAPIError, match="insecure redirect"):
            client.current_user()
        assert len(responses.calls) == 1

    @responses.activate
    def test_non_http_redirect_refused(self, client: GitLabClient) -> None:
        responses.get(f"{API}/user", status=302, headers={"Location": "file:///etc/passwd"})
        with pytest.raises(GitLabAPIError, match="unsupported redirect"):
            client.current_user()

    @responses.activate
    def test_invalid_redirect_location_refused(self, client: GitLabClient) -> None:
        responses.get(f"{API}/user", status=302, headers={"Location": "https://h:notaport/x"})
        with pytest.raises(GitLabAPIError, match="invalid redirect"):
            client.current_user()

    @responses.activate
    def test_too_many_redirects(self, client: GitLabClient) -> None:
        responses.get(f"{API}/user", status=302, headers={"Location": f"{API}/user"})
        with pytest.raises(GitLabAPIError, match="too many redirects"):
            client.current_user()
        assert len(responses.calls) == 6  # the request plus 5 followed redirects

    @responses.activate
    def test_redirect_without_location_is_an_error(self, client: GitLabClient) -> None:
        responses.get(f"{API}/user", status=302)
        with pytest.raises(GitLabAPIError) as exc:
            client.current_user()
        assert exc.value.status == 302

    @responses.activate
    def test_post_cross_origin_redirect_refused(self, storage_client: GitLabClient) -> None:
        # Refused even though the host is allowlisted: only GET may leave the server.
        responses.post(f"{API}/projects/5/export", status=307, headers={"Location": self.FOREIGN})
        with pytest.raises(GitLabAPIError, match="another server"):
            storage_client.schedule_export(5)
        assert len(responses.calls) == 1

    @responses.activate
    def test_post_same_origin_307_resends_fresh_body(
        self, client: GitLabClient, tmp_path: Path
    ) -> None:
        archive = tmp_path / "export.tar.gz"
        archive.write_bytes(b"archive-bytes")
        responses.post(
            f"{API}/projects/import", status=307, headers={"Location": f"{API}/projects/import2"}
        )
        responses.post(f"{API}/projects/import2", status=201, json={"id": 9})
        result = client.import_project(
            str(archive),
            namespace="g",
            path="a",
            name="a",
            overwrite=False,
            server_version=Version(16, 0),
        )
        assert result == {"id": 9}
        req = responses.calls[1].request
        assert req.method == "POST"
        assert req.headers["PRIVATE-TOKEN"] == "glpat-api-token-xyz"
        body = req.body.read() if hasattr(req.body, "read") else req.body
        assert b"archive-bytes" in body

    @responses.activate
    def test_post_redirect_that_would_become_get_refused(self, client: GitLabClient) -> None:
        responses.post(
            f"{API}/projects/5/export", status=302, headers={"Location": f"{API}/elsewhere"}
        )
        with pytest.raises(GitLabAPIError, match="would turn POST into GET"):
            client.schedule_export(5)
        assert len(responses.calls) == 1


@contextmanager
def http_server(respond: Callable[[BaseHTTPRequestHandler], None]) -> Iterator[tuple[int, list]]:
    """Run a real HTTP server on 127.0.0.1; yield (port, [(path, PRIVATE-TOKEN), ...])."""
    seen: list = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append((self.path, self.headers.get("PRIVATE-TOKEN")))
            respond(self)

        def log_message(self, *args: object) -> None:
            pass

    with servers.serve(Handler) as server:  # bounded: tests/servers.py
        yield server.server_port, seen


def _json_ok(h: BaseHTTPRequestHandler) -> None:
    h.send_response(200)
    h.send_header("Content-Type", "application/json")
    h.send_header("Content-Length", "2")
    h.end_headers()
    h.wfile.write(b"{}")


class TestRedirectParserConsistency:
    """D1: origin decisions use the parser that decides where requests connects."""

    @pytest.mark.parametrize(
        "location",
        [
            "http://127.0.0.1:{evil}\\@localhost:{origin}/x",
            "//127.0.0.1:{evil}\\@localhost:{origin}/x",
        ],
    )
    def test_backslash_userinfo_never_reaches_second_server(self, location: str) -> None:
        """Real servers: python's urlsplit sees 'localhost', urllib3 connects to the other."""
        with http_server(_json_ok) as (evil, evil_seen):
            target = location.format(evil=evil, origin="{origin}")

            def redirect(h: BaseHTTPRequestHandler) -> None:
                h.send_response(302)
                h.send_header("Location", target.format(origin=h.server.server_port))
                h.send_header("Content-Length", "0")
                h.end_headers()

            with http_server(redirect) as (origin, origin_seen):
                client = GitLabClient(f"http://localhost:{origin}", "glpat-real-secret")
                with pytest.raises(GitLabAPIError, match="unsafe redirect location"):
                    client.get("/projects")
        assert origin_seen and origin_seen[0][1] == "glpat-real-secret"
        assert evil_seen == []  # the second server was never contacted at all

    def test_real_same_origin_redirect_still_works(self) -> None:
        def respond(h: BaseHTTPRequestHandler) -> None:
            if h.path.startswith("/api/v4/projects"):
                h.send_response(301)
                h.send_header("Location", "/api/v4/moved")
                h.send_header("Content-Length", "0")
                h.end_headers()
            else:
                _json_ok(h)

        with http_server(respond) as (port, seen):
            assert (
                GitLabClient(f"http://localhost:{port}", "glpat-real-secret").get("/projects") == {}
            )
        assert seen == [
            ("/api/v4/projects", "glpat-real-secret"),
            ("/api/v4/moved", "glpat-real-secret"),
        ]

    # Candidates from the review (exp_diff.py), relative to the API URL.
    CANDIDATES = [
        "https://evil.com\\@gl.example.com/",
        "https://evil.com\t@gl.example.com/",
        "https://evil.com%5C@gl.example.com/",
        "https:evil.com",
        "https:/evil.com",
        "//evil.com\\@gl.example.com/",
        "\\\\evil.com",
        "/\\evil.com",
        "https://evil.com#@gl.example.com/",
        "https://evil.com?@gl.example.com/",
        "https://gl.example.com\\.evil.com/",
        "https://evil.com;@gl.example.com/",
        " https://evil.com/",
        "https://evil.com\r@gl.example.com/",
        "HTTPS://GL.EXAMPLE.COM:443/x",
        "https://gl.example.com./x",
        "https://evil.com\u3002@gl.example.com/",
        "https://evil.com\uff3c@gl.example.com/",
        "https://[::1]\\@gl.example.com/",
        "http://[not-an-ip]/x",
    ]

    @pytest.mark.parametrize("location", CANDIDATES)
    def test_origin_matches_where_requests_connects(self, location: str) -> None:
        from urllib3.util import parse_url

        from gitbit.gitlab_api import _redirect_target

        try:
            prepared, origin = _redirect_target(f"{API}/projects", location)
        except GitLabAPIError:
            return  # refused: nothing is sent
        u = parse_url(requests.Request("GET", prepared).prepare().url)
        assert requests.Request("GET", prepared).prepare().url == prepared  # sent as-is
        assert origin[1] == (u.host or "").strip("[]").lower()
        assert origin[2] == (u.port or {"http": 80, "https": 443}[u.scheme])

    @pytest.mark.parametrize(
        "location",
        [
            "https://evil.com\\@gl.example.com/",
            "/\\evil.com",
            "https://evil.com\t@x/",
            "https://evil.com\u3002@gl.example.com/",
            " https://evil.com/",
            "/x\x7f",
        ],
    )
    def test_backslash_control_and_non_ascii_locations_refused(self, location: str) -> None:
        from gitbit.gitlab_api import _redirect_target

        with pytest.raises(GitLabAPIError, match="unsafe redirect location"):
            _redirect_target(f"{API}/projects", location)

    @responses.activate
    def test_unparseable_location_is_api_error(self, client: GitLabClient) -> None:
        """D3: a malformed Location surfaces as GitLabAPIError, never a raw ValueError."""
        responses.get(f"{API}/user", status=302, headers={"Location": "http://[not-an-ip]/x"})
        with pytest.raises(GitLabAPIError, match="invalid redirect location"):
            client.current_user()


class TestPagination:
    @responses.activate
    def test_paginate_follows_next_page(self, client: GitLabClient) -> None:
        responses.get(f"{API}/users", json=[{"id": 1}], headers={"X-Next-Page": "2"})
        responses.get(f"{API}/users", json=[{"id": 2}], headers={"X-Next-Page": ""})
        assert [u["id"] for u in client.users()] == [1, 2]
        assert "page=2" in responses.calls[1].request.url

    @responses.activate
    def test_count_uses_x_total(self, client: GitLabClient) -> None:
        responses.get(f"{API}/projects/1/issues", json=[{}], headers={"X-Total": "1234"})
        assert client.count("/projects/1/issues", {"state": "all"}) == 1234
        assert "per_page=1" in responses.calls[0].request.url

    @responses.activate
    def test_count_without_x_total_pages_through(self, client: GitLabClient) -> None:
        responses.get(f"{API}/projects/1/issues", json=[{}])  # probe, no X-Total
        responses.get(f"{API}/projects/1/issues", json=[{}] * 100, headers={"X-Next-Page": "2"})
        responses.get(f"{API}/projects/1/issues", json=[{}] * 7)
        assert client.count("/projects/1/issues") == 107

    @responses.activate
    def test_count_missing_endpoint_is_none(self, client: GitLabClient) -> None:
        responses.get(f"{API}/projects/1/secure_files", status=404)
        assert client.count("/projects/1/secure_files") is None

    @pytest.mark.parametrize("total", ["²", "١٢", "-1", "+1", " 12", "1e3", "0x10", "1" * 13])
    @responses.activate
    def test_count_refuses_an_x_total_that_is_not_a_plain_number(
        self, client: GitLabClient, total: str
    ) -> None:
        """Security audit (SEC1): str.isdigit() accepts '²' and other Unicode
        digits, which int() then rejects with a bare ValueError; X-Total is read
        like paginate() reads it: ASCII digits, at most 12."""
        responses.get(f"{API}/projects/1/issues", json=[{}], headers={"X-Total": total})
        with pytest.raises(GitLabAPIError, match="GET /projects/1/issues: invalid X-Total"):
            client.count("/projects/1/issues")


class TestExport:
    @responses.activate
    def test_schedule_returns_server_time(self, client: GitLabClient) -> None:
        responses.post(
            f"{API}/projects/7/export",
            status=202,
            headers={"Date": "Wed, 29 Oct 2026 10:00:00 GMT"},
        )
        assert client.schedule_export(7) == 1793268000.0

    @responses.activate
    def test_schedule_without_date(self, client: GitLabClient) -> None:
        responses.post(f"{API}/projects/7/export", status=202)
        # `responses` adds no Date header unless asked.
        assert client.schedule_export(7) is None

    @responses.activate
    def test_export_status(self, client: GitLabClient) -> None:
        responses.get(f"{API}/projects/7/export", json={"export_status": "started"})
        assert client.export_status(7) == "started"

    @responses.activate
    def test_download_streams_to_file(self, client: GitLabClient, tmp_path: Path) -> None:
        body = b"x" * 10_000
        responses.get(
            f"{API}/projects/7/export/download",
            body=body,
            headers={"Content-Length": str(len(body))},
        )
        dest = tmp_path / "a.tar.gz"
        assert client.download_export(7, str(dest)) == len(body)
        assert dest.read_bytes() == body
        assert not (tmp_path / "a.tar.gz.part").exists()

    @responses.activate
    def test_full_disk_is_a_disk_space_error(
        self, client: GitLabClient, tmp_path: Path, mocker
    ) -> None:
        """Audit M4: a full disk is not a download failure that a retry could fix."""
        import errno

        from gitbit.exceptions import DiskSpaceError

        responses.get(f"{API}/projects/7/export/download", body=b"x" * 10)
        real_fdopen = os.fdopen

        def fdopen(fd: int, mode: str) -> Any:
            fh = mocker.MagicMock(wraps=real_fdopen(fd, mode))
            fh.__enter__.return_value = fh
            fh.__exit__.return_value = False  # never swallow the error
            fh.write.side_effect = OSError(errno.ENOSPC, "No space left on device")
            return fh

        mocker.patch("gitbit.gitlab_api.os.fdopen", side_effect=fdopen)
        with pytest.raises(DiskSpaceError, match="No space left on device") as e:
            client.download_export(7, str(tmp_path / "a.tar.gz"))
        assert str(tmp_path) in str(e.value)
        assert not (tmp_path / "a.tar.gz.part").exists()

    @responses.activate
    @pytest.mark.parametrize(
        "length, estimate, needed",
        [
            # The server's Content-Length decides, plus the 64 MB margin...
            ("3000000000", None, "3.07 GB"),  # 3,064,000,000 rounded up
            ("3000000000", 10, "3.07 GB"),
            # ...and without one, the caller's estimate (project statistics).
            (None, 2_000_000_000, "2.07 GB"),
        ],
    )
    def test_too_little_space_is_refused_before_writing(
        self,
        client: GitLabClient,
        tmp_path: Path,
        mocker: Any,
        length: Any,
        estimate: Any,
        needed: str,
    ) -> None:
        from gitbit.exceptions import DiskSpaceError

        headers = {"Content-Length": length} if length else {}
        responses.get(f"{API}/projects/7/export/download", body=b"", headers=headers)
        usage = mocker.patch(
            "gitbit.gitlab_api.shutil.disk_usage", return_value=mocker.Mock(free=1_000_000_000)
        )
        with pytest.raises(DiskSpaceError) as e:
            client.download_export(7, str(tmp_path / "a.tar.gz"), estimate=estimate)
        usage.assert_called_once_with(str(tmp_path))
        assert str(e.value) == (
            f"Insufficient disk space at {tmp_path} for the export archive: "
            f"1.00 GB free, need {needed} ("
            + ("the size the server sent" if length else "estimated from the project's size")
            + ", plus 64.0 MB to spare). Free space there, or set work_dir to a folder on a "
            "larger disk, then re-run"
        )
        assert os.listdir(tmp_path) == []  # no archive, no '.part' left behind

    MALFORMED_LENGTHS = ["-5", "+5", "1e9", " 5", "5 ", "5 5", "0x10", "", "\u00b2", "\u0663"]

    @responses.activate
    @pytest.mark.parametrize("length", MALFORMED_LENGTHS)
    @pytest.mark.parametrize("estimate", [None, 10])
    def test_a_malformed_content_length_is_refused_before_writing(
        self, client: GitLabClient, tmp_path: Path, mocker: Any, length: str, estimate: Any
    ) -> None:
        """A Content-Length that is present but not 1 to 18 ASCII digits (a
        sign, spaces, hex, empty, non-ASCII digits such as '\u00b2', which
        str.isdigit() accepts) is an error, never an absent size."""
        responses.get(
            f"{API}/projects/7/export/download",
            body=b"abc",
            headers={"Content-Length": length},
            auto_calculate_content_length=False,
        )
        write = mocker.patch.object(requests.Response, "iter_content", return_value=iter([b"ab"]))
        with pytest.raises(GitLabAPIError, match="invalid Content-Length from the server"):
            client.download_export(7, str(tmp_path / "a.tar.gz"), estimate=estimate)
        write.assert_not_called()
        assert os.listdir(tmp_path) == []  # no archive, no '.part'

    @responses.activate
    def test_an_absent_content_length_is_allowed(
        self, client: GitLabClient, tmp_path: Path, mocker: Any
    ) -> None:
        """Without the header (e.g. a chunked answer) nothing is compared;
        check_archive's gzip CRC and length check still guards the archive."""
        responses.get(
            f"{API}/projects/7/export/download", body=b"abc", auto_calculate_content_length=False
        )
        mocker.patch.object(requests.Response, "iter_content", return_value=iter([b"ab"]))
        mocker.patch("gitbit.gitlab_api.shutil.disk_usage", side_effect=AssertionError)
        assert client.download_export(7, str(tmp_path / "a.tar.gz")) == 2

    @responses.activate
    @pytest.mark.parametrize("estimate", [None, 10])
    def test_an_over_long_content_length_is_larger_than_any_disk(
        self, client: GitLabClient, tmp_path: Path, estimate: Any
    ) -> None:
        from gitbit.exceptions import DiskSpaceError

        responses.get(
            f"{API}/projects/7/export/download",
            body=b"",
            headers={"Content-Length": "1" * 19},
            auto_calculate_content_length=False,
        )
        with pytest.raises(DiskSpaceError) as e:
            client.download_export(7, str(tmp_path / "a.tar.gz"), estimate=estimate)
        assert str(e.value) == (
            f"Insufficient disk space at {tmp_path} for the export archive: the server sent a "
            "size of 19 digits (Content-Length), larger than any disk. Check the source "
            "server's export, then re-run"
        )
        assert os.listdir(tmp_path) == []

    @responses.activate
    @pytest.mark.parametrize(
        "chunks, error", [([b"abc"], None), ([b"ab"], "truncated: got 2 of 3")]
    )
    def test_one_parsed_length_for_the_space_and_the_length_check(
        self, client: GitLabClient, tmp_path: Path, mocker: Any, chunks: list, error: Any
    ) -> None:
        responses.get(
            f"{API}/projects/7/export/download", body=b"abc", headers={"Content-Length": "3"}
        )
        mocker.patch.object(requests.Response, "iter_content", return_value=iter(chunks))
        usage = mocker.patch(
            "gitbit.gitlab_api.shutil.disk_usage", return_value=mocker.Mock(free=10**12)
        )
        dest = tmp_path / "a.tar.gz"
        if error:
            with pytest.raises(GitLabAPIError, match=error):
                client.download_export(7, str(dest))
            assert os.listdir(tmp_path) == []
        else:
            assert client.download_export(7, str(dest)) == 3
            assert dest.read_bytes() == b"abc"
        usage.assert_called_once_with(str(tmp_path))

    @pytest.mark.parametrize("estimate", [-1, True, "5", 2**63, 10**400])
    def test_an_invalid_estimate_is_refused(
        self, client: GitLabClient, tmp_path: Path, estimate: Any
    ) -> None:
        """The callers pass a validated estimate; anything else is a bug, never
        a smaller (or skipped) space check."""
        with pytest.raises(ValueError, match="estimate"):
            client.download_export(7, str(tmp_path / "a.tar.gz"), estimate=estimate)
        assert os.listdir(tmp_path) == []

    @responses.activate
    def test_a_failed_free_space_query_is_a_local_error(
        self, client: GitLabClient, tmp_path: Path, mocker: Any
    ) -> None:
        """statvfs failing is a problem on this machine, not a download failure
        that a retry could fix (GitLabAPIError would be retried by migrate)."""
        from gitbit.exceptions import DiskSpaceError

        responses.get(
            f"{API}/projects/7/export/download", body=b"abc", headers={"Content-Length": "3"}
        )
        mocker.patch(
            "gitbit.gitlab_api.shutil.disk_usage",
            side_effect=PermissionError(13, "Permission denied"),
        )
        with pytest.raises(DiskSpaceError) as e:
            client.download_export(7, str(tmp_path / "a.tar.gz"))
        assert str(e.value) == (
            f"Cannot check the free space at {tmp_path} for the export archive "
            "(PermissionError: Permission denied); check that folder, then re-run"
        )
        assert os.listdir(tmp_path) == []

    def test_free_space_helper_refuses_a_negative_size(self, tmp_path: Path) -> None:
        from gitbit.gitlab_api import _check_free_space

        with pytest.raises(ValueError, match="negative"):
            _check_free_space(str(tmp_path / "a"), -1, "test")

    @responses.activate
    def test_free_and_needed_never_look_equal_when_refused(
        self, client: GitLabClient, tmp_path: Path, mocker: Any
    ) -> None:
        """Free is rounded down and needed up: 1,005,000,000 free against
        945,000,000 + 64 MB needed once read '1.00 GB free, need 1.00 GB'."""
        from gitbit.exceptions import DiskSpaceError

        responses.get(
            f"{API}/projects/7/export/download", body=b"", headers={"Content-Length": "945000000"}
        )
        mocker.patch(
            "gitbit.gitlab_api.shutil.disk_usage", return_value=mocker.Mock(free=1_005_000_000)
        )
        with pytest.raises(DiskSpaceError, match="1.00 GB free, need 1.01 GB"):
            client.download_export(7, str(tmp_path / "a.tar.gz"))

    @responses.activate
    def test_enough_space_or_no_size_downloads(
        self, client: GitLabClient, tmp_path: Path, mocker: Any
    ) -> None:
        usage = mocker.patch(
            "gitbit.gitlab_api.shutil.disk_usage", return_value=mocker.Mock(free=10**12)
        )
        responses.get(
            f"{API}/projects/7/export/download", body=b"abc", headers={"Content-Length": "3"}
        )
        assert client.download_export(7, str(tmp_path / "a.tar.gz"), estimate=10**15) == 3
        assert usage.call_count == 1
        # No Content-Length and no estimate: nothing to compare, no check.
        responses.replace(responses.GET, f"{API}/projects/7/export/download", body=b"abcd")
        mocker.patch("gitbit.gitlab_api.shutil.disk_usage", side_effect=AssertionError)
        assert client.download_export(7, str(tmp_path / "b.tar.gz")) == 4

    @responses.activate
    def test_truncated_download_rejected(self, client: GitLabClient, tmp_path: Path) -> None:
        responses.get(
            f"{API}/projects/7/export/download",
            body=b"abc",
            headers={"Content-Length": "999"},
            auto_calculate_content_length=False,
        )
        dest = tmp_path / "a.tar.gz"
        with pytest.raises(GitLabAPIError, match="download failed"):
            client.download_export(7, str(dest))
        assert not dest.exists()
        assert not (tmp_path / "a.tar.gz.part").exists()

    @responses.activate
    def test_short_body_rejected_by_length_check(
        self, client: GitLabClient, tmp_path: Path, mocker
    ) -> None:
        responses.get(
            f"{API}/projects/7/export/download", body=b"abc", headers={"Content-Length": "3"}
        )
        # Simulate a transport that silently stops early.
        mocker.patch.object(requests.Response, "iter_content", return_value=iter([b"ab"]))
        dest = tmp_path / "a.tar.gz"
        with pytest.raises(GitLabAPIError, match="truncated: got 2 of 3"):
            client.download_export(7, str(dest))
        assert not dest.exists()
        assert not (tmp_path / "a.tar.gz.part").exists()

    @responses.activate
    def test_write_error_raises(self, client: GitLabClient, tmp_path: Path) -> None:
        responses.get(f"{API}/projects/7/export/download", body=b"abc")
        with pytest.raises(UnsafePathError, match="Cannot use .*missing-dir"):
            client.download_export(7, str(tmp_path / "missing-dir" / "a.tar.gz"))
        assert len(responses.calls) == 0

    @responses.activate
    def test_http_error_removes_part(self, client: GitLabClient, tmp_path: Path) -> None:
        responses.get(f"{API}/projects/7/export/download", status=404, json={})
        with pytest.raises(GitLabAPIError):
            client.download_export(7, str(tmp_path / "a.tar.gz"))
        assert list(tmp_path.iterdir()) == []

    @responses.activate
    def test_archive_is_owner_only_whatever_the_umask(
        self, client: GitLabClient, tmp_path: Path
    ) -> None:
        responses.get(f"{API}/projects/7/export/download", body=b"archive")
        old = os.umask(0o022)
        try:
            client.download_export(7, str(tmp_path / "a.tar.gz"))
        finally:
            os.umask(old)
        assert stat.S_IMODE((tmp_path / "a.tar.gz").stat().st_mode) == 0o600

    @responses.activate
    def test_stale_own_part_file_replaced(self, client: GitLabClient, tmp_path: Path) -> None:
        responses.get(f"{API}/projects/7/export/download", body=b"fresh")
        (tmp_path / "a.tar.gz.part").write_bytes(b"stale bytes from a killed run")
        assert client.download_export(7, str(tmp_path / "a.tar.gz")) == 5
        assert (tmp_path / "a.tar.gz").read_bytes() == b"fresh"
        assert not (tmp_path / "a.tar.gz.part").exists()

    @responses.activate
    def test_symlinked_part_refused_before_any_request(
        self, client: GitLabClient, tmp_path: Path
    ) -> None:
        responses.get(f"{API}/projects/7/export/download", body=b"attacker-chosen")
        victim = tmp_path / "victim"
        victim.write_text("original")
        (tmp_path / "a.tar.gz.part").symlink_to(victim)
        with pytest.raises(UnsafePathError, match="not a regular file"):
            client.download_export(7, str(tmp_path / "a.tar.gz"))
        assert victim.read_text() == "original"
        assert (tmp_path / "a.tar.gz.part").is_symlink()
        assert len(responses.calls) == 0

    @responses.activate
    def test_part_directory_refused(self, client: GitLabClient, tmp_path: Path) -> None:
        (tmp_path / "a.tar.gz.part").mkdir()
        with pytest.raises(UnsafePathError, match="not a regular file"):
            client.download_export(7, str(tmp_path / "a.tar.gz"))

    @responses.activate
    def test_part_of_another_user_refused(
        self, client: GitLabClient, tmp_path: Path, mocker
    ) -> None:
        # Pretend to be another user (creating a foreign file needs root).
        (tmp_path / "a.tar.gz.part").write_bytes(b"theirs")
        mocker.patch("gitbit.fsutil.os.geteuid", return_value=os.geteuid() + 1)
        with pytest.raises(UnsafePathError, match="not owned by"):
            client.download_export(7, str(tmp_path / "a.tar.gz"))
        assert (tmp_path / "a.tar.gz.part").read_bytes() == b"theirs"

    @responses.activate
    def test_part_planted_after_cleanup_refused_and_left_alone(
        self, client: GitLabClient, tmp_path: Path, mocker
    ) -> None:
        victim = tmp_path / "victim"
        victim.write_text("original")
        part = tmp_path / "a.tar.gz.part"
        mocker.patch(
            "gitbit.gitlab_api.remove_stale_file", side_effect=lambda p: part.symlink_to(victim)
        )
        with pytest.raises(UnsafePathError, match="appeared"):
            client.download_export(7, str(tmp_path / "a.tar.gz"))
        assert part.is_symlink() and victim.read_text() == "original"

    @responses.activate
    def test_symlinked_archive_path_refused_before_any_request(
        self, client: GitLabClient, tmp_path: Path
    ) -> None:
        responses.get(f"{API}/projects/7/export/download", body=b"attacker-chosen")
        victim = tmp_path / "victim"
        victim.write_text("original")
        (tmp_path / "a.tar.gz").symlink_to(victim)
        with pytest.raises(UnsafePathError, match="symbolic link"):
            client.download_export(7, str(tmp_path / "a.tar.gz"))
        assert victim.read_text() == "original"
        assert len(responses.calls) == 0
        assert not (tmp_path / "a.tar.gz.part").exists()

    @responses.activate
    def test_archive_link_planted_during_download_is_replaced_not_followed(
        self, client: GitLabClient, tmp_path: Path, mocker
    ) -> None:
        victim = tmp_path / "victim"
        victim.write_text("original")
        dest = tmp_path / "a.tar.gz"
        responses.get(f"{API}/projects/7/export/download", body=b"archive")

        def chunks(*a: object, **k: object) -> Iterator[bytes]:
            dest.symlink_to(victim)  # planted while the archive streams in
            yield b"archive"

        mocker.patch.object(requests.Response, "iter_content", side_effect=chunks)
        client.download_export(7, str(dest))
        assert victim.read_text() == "original"
        assert not dest.is_symlink() and dest.read_bytes() == b"archive"


class TestImport:
    def _archive(self, tmp_path: Path) -> str:
        p = tmp_path / "export.tar.gz"
        p.write_bytes(b"archive-bytes")
        return str(p)

    @pytest.mark.parametrize(
        "version, field",
        [
            (Version(16, 11, 0), "namespace"),
            (Version(18, 7, 0), "namespace_path"),
        ],
    )
    @responses.activate
    def test_upload_fields(
        self, client: GitLabClient, tmp_path: Path, version: Version, field: str
    ) -> None:
        responses.post(f"{API}/projects/import", status=201, json={"id": 42})
        result = client.import_project(
            self._archive(tmp_path),
            namespace="g/sub",
            path="app",
            name="App",
            overwrite=True,
            server_version=version,
        )
        assert result == {"id": 42}
        req = responses.calls[0].request
        body = req.body.read() if hasattr(req.body, "read") else req.body
        assert f'name="{field}"'.encode() in body
        assert b"g/sub" in body
        assert b'name="overwrite"\r\n\r\ntrue' in body
        assert b"archive-bytes" in body

    @staticmethod
    def _fields(request: requests.PreparedRequest) -> bytes:
        body = request.body.read() if hasattr(request.body, "read") else request.body
        return bytes(body)

    @responses.activate
    def test_name_is_sent_only_when_given(self, client: GitLabClient, tmp_path: Path) -> None:
        """Lab (GitLab 19.1 / 19.6): overwriting a project with the same `name`
        fails with HTTP 400 'Project namespace name has already been taken'; the
        overwrite must be sent without a name (GitLab keeps the project's own)."""
        responses.post(f"{API}/projects/import", status=201, json={"id": 1})
        for name in ("App", None):
            client.import_project(
                self._archive(tmp_path),
                namespace="g",
                path="app",
                name=name,
                overwrite=name is None,
                server_version=Version(19, 6),
            )
        with_name, without_name = (self._fields(c.request) for c in responses.calls)
        assert b'name="name"\r\n\r\nApp' in with_name
        assert b'name="name"' not in without_name
        assert b'name="path"\r\n\r\napp' in without_name
        assert b'name="overwrite"\r\n\r\ntrue' in without_name

    @responses.activate
    def test_upload_retried_on_429_with_fresh_body(
        self, client: GitLabClient, tmp_path: Path
    ) -> None:
        responses.post(f"{API}/projects/import", status=429)
        responses.post(f"{API}/projects/import", status=201, json={"id": 1})
        client.import_project(
            self._archive(tmp_path),
            namespace="g",
            path="a",
            name="a",
            overwrite=False,
            server_version=Version(16, 0),
        )
        assert len(responses.calls) == 2

    @responses.activate
    def test_import_status(self, client: GitLabClient) -> None:
        responses.get(f"{API}/projects/42/import", json={"import_status": "finished"})
        assert client.import_status(42)["import_status"] == "finished"


def _parse_multipart(content_type: str, body: bytes) -> list[tuple[str, Any, bytes]]:
    """(name, filename, content) of each part, parsed by the standard library."""
    import email.parser
    import email.policy

    message = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
        f"Content-Type: {content_type}\r\n\r\n".encode() + body
    )
    assert message.is_multipart() and not message.defects
    return [
        (
            part.get_param("name", header="content-disposition"),
            part.get_filename(),
            part.get_payload(decode=True),
        )
        for part in message.iter_parts()
    ]


class TestMultipartBody:
    """requests-toolbelt's MultipartEncoder (last release 2023) is replaced by
    gitbit's own streaming multipart/form-data body (_MultipartBody)."""

    FIELDS = [("namespace_path", "g/sub"), ("path", "app"), ("name", "App"), ("overwrite", "true")]

    def _archive(self, tmp_path: Path, size: int = 300_000) -> tuple[str, bytes]:
        data = os.urandom(size)
        path = tmp_path / "g__app-20261202T101010.tar.gz"
        path.write_bytes(data)
        return str(path), data

    @responses.activate
    def test_body_parses_back_to_the_fields_and_the_file(
        self, client: GitLabClient, tmp_path: Path
    ) -> None:
        archive, data = self._archive(tmp_path)
        responses.post(f"{API}/projects/import", status=201, json={"id": 1})
        client.import_project(
            archive,
            namespace="g/sub",
            path="app",
            name="App",
            overwrite=True,
            server_version=Version(19, 6),
        )
        request = responses.calls[0].request
        body = request.body if isinstance(request.body, bytes) else request.body.read()
        assert request.headers["Content-Length"] == str(len(body))
        assert "Transfer-Encoding" not in request.headers
        parts = _parse_multipart(request.headers["Content-Type"], body)
        assert [(n, f, c.decode()) for n, f, c in parts[:-1]] == [
            (name, None, value) for name, value in self.FIELDS
        ]
        assert parts[-1] == ("file", "g__app-20261202T101010.tar.gz", data)
        assert request.headers["Content-Type"].startswith("multipart/form-data; boundary=")

    def test_real_upload_has_a_content_length_and_streams_the_file(self, tmp_path: Path) -> None:
        archive, data = self._archive(tmp_path, 3 * 1024 * 1024 + 17)
        seen: dict[str, Any] = {}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                seen["headers"] = dict(self.headers)
                seen["body"] = self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "8")
                self.end_headers()
                self.wfile.write(b'{"id":5}')

            def log_message(self, *args: object) -> None:
                pass

        with servers.serve(Handler) as server:
            client = GitLabClient(f"http://127.0.0.1:{server.server_port}", "glpat-upload")
            created = client.import_project(
                archive,
                namespace="g",
                path="app",
                name=None,
                overwrite=False,
                server_version=Version(16, 0),
            )
        assert created == {"id": 5}
        headers = {k.lower(): v for k, v in seen["headers"].items()}
        assert "transfer-encoding" not in headers
        assert int(headers["content-length"]) == len(seen["body"])
        parts = _parse_multipart(headers["content-type"], seen["body"])
        assert [(n, c) for n, _, c in parts[:-1]] == [
            ("namespace", b"g"),
            ("path", b"app"),
            ("overwrite", b"false"),
        ]
        assert parts[-1] == ("file", os.path.basename(archive), data)

    def test_reads_are_bounded_and_never_hold_the_archive(self, tmp_path: Path) -> None:
        import io

        from gitbit.gitlab_api import _MultipartBody

        data = os.urandom(100_000)
        sizes: list[int] = []

        class Recording(io.BytesIO):
            def read(self, size: Any = -1) -> bytes:
                sizes.append(size)
                return super().read(size)

        body = _MultipartBody(self.FIELDS, "file", "a.tar.gz", Recording(data), len(data))
        chunks = []
        while chunk := body.read(8192):
            assert len(chunk) <= 8192
            chunks.append(chunk)
        assert sum(map(len, chunks)) == len(body)
        assert sizes and max(sizes) <= 8192 and -1 not in sizes
        whole = _MultipartBody(self.FIELDS, "file", "a.tar.gz", io.BytesIO(data), len(data))
        assert whole.read() == b"".join(chunks).replace(
            body.content_type.split("=")[1].encode(), whole.content_type.split("=")[1].encode()
        )

    def test_boundary_is_random_and_never_in_a_field_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import io

        from gitbit import gitlab_api
        from gitbit.gitlab_api import _MultipartBody

        tokens = iter(["0" * 32, "a" * 32])
        monkeypatch.setattr(gitlab_api.secrets, "token_hex", lambda n: next(tokens))
        fields = [("name", "x" + "0" * 32)]
        body = _MultipartBody(fields, "file", "a.tar.gz", io.BytesIO(b"z"), 1)
        assert body.content_type == "multipart/form-data; boundary=" + "a" * 32
        monkeypatch.undo()
        boundaries = {
            _MultipartBody(fields, "f", "a", io.BytesIO(b""), 0).content_type for _ in range(3)
        }
        assert len(boundaries) == 3
        assert all(
            re.fullmatch(r"multipart/form-data; boundary=[0-9a-f]{32}", b) for b in boundaries
        )

    def test_quotes_and_line_breaks_in_the_filename_are_escaped(self) -> None:
        import io

        from gitbit.gitlab_api import _MultipartBody

        body = _MultipartBody([], "file", 'a"b\r\nc.tar.gz', io.BytesIO(b""), 0)
        assert b'filename="a%22b%0D%0Ac.tar.gz"' in body.read()

    def test_archive_that_changes_size_fails_the_upload(self, tmp_path: Path) -> None:
        import io

        from gitbit.gitlab_api import _MultipartBody

        body = _MultipartBody([], "file", "a.tar.gz", io.BytesIO(b"short"), 10)
        with pytest.raises(GitLabAPIError, match="changed size during the upload"):
            while body.read(4):
                pass
        longer = _MultipartBody([], "file", "a.tar.gz", io.BytesIO(b"x" * 20), 10)
        assert len(longer.read()) == len(longer)  # never more than Content-Length

    def test_requests_toolbelt_is_not_used(self) -> None:
        import sys

        import gitbit.gitlab_api  # noqa: F401

        assert "requests_toolbelt" not in sys.modules


class TestProjectChanges:
    """DELETE /projects/:id (gitbit's own failed uploads) and PUT /projects/:id
    (restoring a project name GitLab left temporary)."""

    @pytest.mark.parametrize("status", [202, 204])
    @responses.activate
    def test_delete_project(self, client: GitLabClient, status: int) -> None:
        # GitLab answers 202 Accepted: the project is deleted, or (18.0+) only
        # marked for deletion, by a background job.
        body = {"json": {"message": "202 Accepted"}} if status == 202 else {}
        responses.delete(f"{API}/projects/42", status=status, **body)
        assert client.delete_project(42) is None
        assert responses.calls[0].request.method == "DELETE"

    @responses.activate
    def test_delete_failure_raises_and_is_not_retried(
        self, client: GitLabClient, sleeps: list
    ) -> None:
        responses.delete(f"{API}/projects/42", status=503)
        with pytest.raises(GitLabAPIError, match="DELETE /projects/42 returned HTTP 503"):
            client.delete_project(42)
        assert len(responses.calls) == 1 and sleeps == []

    @responses.activate
    def test_update_project_sends_the_fields(self, client: GitLabClient) -> None:
        responses.put(f"{API}/projects/42", json={"id": 42, "name": "App"})
        assert client.update_project(42, name="App") == {"id": 42, "name": "App"}
        request = responses.calls[0].request
        assert request.method == "PUT" and request.body == "name=App"


class TestClientFor:
    def test_missing_token_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("NOPE", raising=False)
        with pytest.raises(GitLabAPIError, match="NOPE"):
            client_for(SimpleNamespace(url=BASE, token_env="NOPE", ca_bundle=None))

    def test_builds_client(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setenv("TOK", "glpat-client-for")
        bundle = tmp_path / "ca.pem"
        bundle.write_text("")
        link = tmp_path / "link.pem"
        link.symlink_to(bundle)
        c = client_for(
            SimpleNamespace(
                url=BASE,
                token_env="TOK",
                ca_bundle=str(link),
                allowed_redirect_hosts=["minio.internal"],
            )
        )
        assert c.api == API
        assert c._session.verify == str(bundle.resolve())  # the file that was checked
        assert c._redirect_hosts == frozenset({"minio.internal"})

    @pytest.mark.parametrize("problem", ["folder", "file", "missing"])
    def test_untrusted_ca_bundle_refused(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, problem: str
    ) -> None:
        """Security audit (SEC1): a CA bundle others can replace lets them pick
        which server receives the admin token."""
        monkeypatch.setenv("TOK", "glpat-client-for")
        shared = tmp_path / "shared"
        shared.mkdir()
        bundle = shared / "ca.pem"
        if problem != "missing":
            bundle.write_text("")
        if problem == "folder":
            shared.chmod(0o777)
        elif problem == "file":
            bundle.chmod(0o666)
        server = SimpleNamespace(
            url=BASE, token_env="TOK", ca_bundle=str(bundle), allowed_redirect_hosts=[]
        )
        try:
            with pytest.raises(GitLabAPIError, match=f"ca_bundle of {BASE}: .*CA bundle"):
                client_for(server)
        finally:
            shared.chmod(0o700)


class TestNoSignedUrlInVerboseLogs:
    """Security audit (SEC1): with --verbose the root logger is at DEBUG, and
    urllib3 logs every request target at DEBUG, query included. A redirected
    export download put the presigned object-storage URL (X-Amz-Credential,
    X-Amz-Signature) on stderr and into ~/.gitbit/logs/gitbit.log."""

    SIGNATURE = "VERIFIERSIG0000111122223333"
    CREDENTIAL = "AKIAVERIFIERCRED"

    def test_redirected_download_under_verbose_logs_no_signed_query(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import logging

        from gitbit import cli

        query = (
            f"X-Amz-Credential={self.CREDENTIAL}&X-Amz-Expires=600"
            f"&X-Amz-Signature={self.SIGNATURE}"
        )

        def storage(h: BaseHTTPRequestHandler) -> None:
            h.send_response(200)
            h.send_header("Content-Length", "16")
            h.end_headers()
            h.wfile.write(b"0123456789abcdef")

        root = logging.getLogger()
        cli._setup_logging(True, "migrate")  # --verbose, exactly as the CLI does
        try:
            with http_server(storage) as (storage_port, stored):

                def api(h: BaseHTTPRequestHandler) -> None:
                    h.send_response(302)
                    location = f"http://localhost:{storage_port}/bucket/e.tar.gz?{query}"
                    h.send_header("Location", location)
                    h.send_header("Content-Length", "0")
                    h.end_headers()

                with http_server(api) as (api_port, _):
                    client = GitLabClient(
                        f"http://127.0.0.1:{api_port}",
                        "glpat-verbose-token",
                        allowed_redirect_hosts=["localhost"],
                        resolver=lambda host: ["10.20.30.40"],
                    )
                    assert client.download_export(1, str(tmp_path / "e.tar.gz")) == 16
            assert stored and self.SIGNATURE in stored[0][0]  # the signed URL was used
            for handler in root.handlers:
                handler.flush()
            log = cli._LOG_FILE.read_text(encoding="utf-8")
        finally:
            root.handlers.clear()
            root.filters.clear()
        stderr = capsys.readouterr().err
        assert "DEBUG" in log and "DEBUG" in stderr  # verbose: gitbit's own debug lines
        for text in (log, stderr):
            assert self.SIGNATURE not in text and self.CREDENTIAL not in text
            assert "X-Amz" not in text and "/bucket/e.tar.gz" not in text

    @pytest.mark.parametrize("verbose", [True, False])
    def test_http_library_loggers_stay_at_info(self, verbose: bool) -> None:
        import logging

        from gitbit import cli

        cli._setup_logging(verbose, "migrate")
        try:
            for name in ("urllib3", "urllib3.connectionpool", "urllib3.util.retry", "requests"):
                assert logging.getLogger(name).getEffectiveLevel() >= logging.INFO, name
        finally:
            logging.getLogger().handlers.clear()


class TestNoSignedUrlInMessages:
    """Security review: requests' exception text embeds the full request URL. On
    a redirect hop to object storage that URL carries a signed query string
    (X-Amz-Signature=...), which clean() cannot recognise as a secret. Messages
    name the origin of the hop that failed, never its path or query."""

    SIGNED = "https://objects.example.net/bucket/exports/p7.tar.gz?X-Amz-Signature=SECRETSIG"

    def _assert_safe(self, text: str) -> None:
        assert "SECRETSIG" not in text and "X-Amz" not in text
        assert "/bucket/exports" not in text and "p7.tar.gz" not in text

    @responses.activate
    @pytest.mark.parametrize(
        "error, expected",
        [
            (
                requests.exceptions.SSLError(f"certificate verify failed for url: {SIGNED}"),
                "TLS certificate verification failed",
            ),
            (
                requests.exceptions.ConnectionError(
                    f"HTTPSConnectionPool(host='objects.example.net', port=443): Max retries "
                    f"exceeded with url: {SIGNED} (Caused by NewConnectionError('refused'))"
                ),
                "ConnectionError",
            ),
        ],
        ids=["ssl", "connection"],
    )
    def test_failed_redirect_hop_is_named_by_origin_only(
        self,
        storage_client: GitLabClient,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        error: Exception,
        expected: str,
    ) -> None:
        responses.get(
            f"{API}/projects/7/export/download", status=302, headers={"Location": self.SIGNED}
        )
        responses.get(self.SIGNED, body=error)
        with pytest.raises(GitLabAPIError) as exc:
            storage_client.download_export(7, str(tmp_path / "a.tar.gz"))
        message = str(exc.value)
        assert expected in message
        assert "https://objects.example.net:443" in message
        assert "gl.example.com" not in message.split(":", 1)[1]  # the failing hop, not the API
        self._assert_safe(message)
        self._assert_safe(caplog.text)  # retry log lines too

    @responses.activate
    def test_ssl_error_message_has_class_and_fixed_reason(self, client: GitLabClient) -> None:
        responses.get(
            f"{API}/user",
            body=requests.exceptions.SSLError("weird text ?token=SECRETSIG /secret/path"),
        )
        with pytest.raises(GitLabAPIError) as exc:
            client.current_user()
        message = str(exc.value)
        assert message.startswith(
            "GET /user: TLS certificate verification failed (SSLError) for "
            "https://gl.example.com:443."
        )
        assert '"ca_bundle"' in message
        assert "SECRETSIG" not in message and "/secret/path" not in message

    @responses.activate
    def test_broken_download_stream_names_origin_only(
        self, storage_client: GitLabClient, tmp_path: Path
    ) -> None:
        import io

        class Broken(io.RawIOBase):
            def readable(self) -> bool:
                return True

            def readinto(self, buffer: Any) -> int:
                raise OSError(f"connection reset while reading {self_signed}")

        self_signed = self.SIGNED
        responses.get(
            f"{API}/projects/7/export/download", status=302, headers={"Location": self.SIGNED}
        )
        responses.get(self.SIGNED, body=io.BufferedReader(Broken()))
        with pytest.raises(GitLabAPIError) as exc:
            storage_client.download_export(7, str(tmp_path / "a.tar.gz"))
        assert "Export download failed" in str(exc.value)
        assert "https://objects.example.net:443" in str(exc.value)
        self._assert_safe(str(exc.value))

    def test_invalid_redirect_location_message_has_no_url(self) -> None:
        from gitbit.gitlab_api import _redirect_target

        with pytest.raises(GitLabAPIError) as exc:
            _redirect_target(f"{API}/x", "https://[::1/path?X-Amz-Signature=SECRETSIG")
        assert "invalid redirect location" in str(exc.value)
        self._assert_safe(str(exc.value))
        assert "SECRETSIG" not in str(exc.value)

    @responses.activate
    def test_operating_system_reason_is_kept(self, client: GitLabClient, sleeps: list) -> None:
        refused = ConnectionRefusedError(61, "Connection refused")
        error = requests.exceptions.ConnectionError(f"pool url: {self.SIGNED}")
        error.__context__ = refused
        responses.post(f"{API}/projects/1/export", body=error)
        with pytest.raises(GitLabAPIError) as exc:
            client.schedule_export(1)
        assert str(exc.value) == (
            "POST /projects/1/export: ConnectionError: Connection refused "
            "(https://gl.example.com:443): request failed"
        )

    @responses.activate
    def test_body_that_breaks_off_is_retried_and_named_by_origin(
        self, client: GitLabClient, sleeps: list, caplog: pytest.LogCaptureFixture
    ) -> None:
        import io

        class Broken(io.RawIOBase):
            def readable(self) -> bool:
                return True

            def readinto(self, buffer: Any) -> int:
                raise OSError("reset while reading /api/v4/user?private_token=SECRETSIG")

        responses.get(f"{API}/user", status=200, body=io.BufferedReader(Broken()))
        responses.get(f"{API}/user", json={"username": "u"})
        assert client.current_user() == {"username": "u"}
        assert len(sleeps) == 1
        assert "https://gl.example.com:443" in caplog.text
        assert "SECRETSIG" not in caplog.text


class TestInterruption:
    @responses.activate
    def test_download_stops_at_the_next_chunk(
        self, client: GitLabClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import signal

        from gitbit import cancel, gitlab_api
        from gitbit.exceptions import OperationCancelled

        monkeypatch.setattr(gitlab_api, "_DOWNLOAD_CHUNK", 4)
        responses.get(f"{API}/projects/7/export/download", body=b"0123456789abcdef")
        real_check = cancel.check
        chunks = {"n": 0}

        def check(where: str = "") -> None:
            chunks["n"] += 1
            if chunks["n"] == 2:
                cancel.request(signal.SIGINT)
            real_check(where)

        monkeypatch.setattr(cancel, "check", check)
        dest = tmp_path / "a.tar.gz"
        with pytest.raises(OperationCancelled, match="during the export download"):
            client.download_export(7, str(dest))
        assert not dest.exists() and not (tmp_path / "a.tar.gz.part").exists()

    def test_upload_reader_stops_at_an_interruption(self, tmp_path: Path) -> None:
        import io
        import signal

        from gitbit import cancel
        from gitbit.exceptions import OperationCancelled
        from gitbit.gitlab_api import _CancellableReader

        reader = _CancellableReader(io.BytesIO(b"archive-bytes"))
        assert reader.read(7) == b"archive" and reader.tell() == 7
        cancel.request(signal.SIGTERM)
        with pytest.raises(OperationCancelled, match="during the archive upload"):
            reader.read(4)

    @responses.activate
    def test_upload_is_not_sent_after_an_interruption(
        self, client: GitLabClient, tmp_path: Path
    ) -> None:
        import signal

        from gitbit import cancel
        from gitbit.exceptions import OperationCancelled

        archive = tmp_path / "e.tar.gz"
        archive.write_bytes(b"archive-bytes")
        responses.post(f"{API}/projects/import", status=201, json={"id": 1})
        cancel.request(signal.SIGINT)
        with pytest.raises(OperationCancelled):
            client.import_project(
                str(archive),
                namespace="g",
                path="a",
                name=None,
                overwrite=True,
                server_version=Version(19, 6),
            )


class TestAdversarialPagination:
    """Review: paginate followed X-Next-Page forever, and later ended silently on
    anomalies — a truncated list can make a verify comparison pass. Only a page
    without X-Next-Page ends a list; every anomaly is a (non-retried) error that
    names the endpoint path, never a URL or query."""

    @responses.activate
    def test_last_page_without_next_page_ends_the_list(self, client: GitLabClient) -> None:
        responses.get(f"{API}/users", json=[{"id": 1}], headers={"X-Next-Page": "2"})
        responses.get(f"{API}/users", json=[], headers={"X-Next-Page": ""})
        assert list(client.paginate("/users")) == [{"id": 1}]

    @responses.activate
    def test_empty_page_announcing_more_is_an_error(self, client: GitLabClient) -> None:
        responses.get(f"{API}/users", json=[], headers={"X-Next-Page": "2"})
        with pytest.raises(GitLabAPIError, match="GET /users: empty page 1") as exc:
            list(client.paginate("/users"))
        assert "per_page" not in str(exc.value) and len(responses.calls) == 1

    @responses.activate
    @pytest.mark.parametrize("next_page", ["1", "0"])
    def test_next_page_must_move_forward(self, client: GitLabClient, next_page: str) -> None:
        responses.get(f"{API}/users", json=[{"id": 1}], headers={"X-Next-Page": next_page})
        with pytest.raises(GitLabAPIError, match="does not move forward"):
            list(client.paginate("/users"))
        assert len(responses.calls) == 1

    @responses.activate
    @pytest.mark.parametrize("junk", ["2a", "-3", "\uff12", "1e3", " 4", "9" * 5000, "1234567890"])
    def test_junk_next_page_is_an_api_error(self, client: GitLabClient, junk: str) -> None:
        responses.get(f"{API}/users", json=[{"id": 1}], headers={"X-Next-Page": junk})
        with pytest.raises(GitLabAPIError, match="invalid X-Next-Page") as exc:
            list(client.paginate("/users"))
        assert len(str(exc.value)) < 200

    @responses.activate
    def test_page_cap_is_an_api_error(self, sleeps: list) -> None:
        client = GitLabClient(BASE, "glpat-api-token-xyz", sleep=sleeps.append, max_pages=3)
        for page in range(1, 10):
            responses.get(
                f"{API}/users", json=[{"id": page}], headers={"X-Next-Page": str(page + 1)}
            )
        with pytest.raises(GitLabAPIError, match="more than 3 pages"):
            list(client.paginate("/users"))
        assert len(responses.calls) == 3

    @responses.activate
    def test_count_disagreeing_with_x_total_is_an_error(self, client: GitLabClient) -> None:
        responses.get(f"{API}/users", json=[{"id": 1}], headers={"X-Total": "5"})
        with pytest.raises(GitLabAPIError, match="1 items listed but X-Total says 5"):
            list(client.paginate("/users"))

    @responses.activate
    def test_matching_x_total_passes(self, client: GitLabClient) -> None:
        responses.get(
            f"{API}/users", json=[{"id": 1}], headers={"X-Total": "2", "X-Next-Page": "2"}
        )
        responses.get(f"{API}/users", json=[{"id": 2}], headers={"X-Total": "2"})
        assert len(list(client.paginate("/users"))) == 2

    @responses.activate
    def test_a_list_body_is_required(self, client: GitLabClient) -> None:
        responses.get(f"{API}/users", json={"not": "a list"})
        with pytest.raises(GitLabAPIError, match="not a list"):
            list(client.paginate("/users"))

    @responses.activate
    @pytest.mark.parametrize(
        "pages",
        [
            [([], {"X-Next-Page": "2"})],  # empty page announcing more
            [([{"name": "bug"}], {"X-Next-Page": "1"})],  # repeated page
            [([{"name": "bug"}], {"X-Total": "3"})],  # truncated
            [([{"name": "bug"}], {"X-Next-Page": "x"})],  # junk
        ],
        ids=["empty-with-next", "repeat", "x-total", "junk"],
    )
    def test_verify_never_passes_on_a_truncated_list(
        self, client: GitLabClient, pages: list
    ) -> None:
        """Through verify: the destination label list is cut short by the
        server; the comparison must not pass."""
        from gitbit.verify import api_checks
        from tests.fake_gitlab import FakeGitLab

        src = FakeGitLab()
        sp = src.add_project("g/a")
        src.set(sp, "labels", [{"name": "bug"}, {"name": "feature"}, {"name": "ui"}])
        for name in ("issues", "merge_requests", "releases", "snippets", "milestones"):
            responses.get(f"{API}/projects/5/{name}", json=[], headers={"X-Total": "0"})
        responses.get(f"{API}/projects/5/wikis", json=[])
        for body, headers in pages:
            responses.get(f"{API}/projects/5/labels", json=body, headers=headers)
        dp = {"id": 5, "name": "a", "default_branch": "main", "description": ""}
        with pytest.raises(GitLabAPIError):
            api_checks(src, client, sp, dp)  # type: ignore[arg-type]

    def test_client_for_passes_the_page_cap(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TOK", "glpat-client-for")
        server = SimpleNamespace(
            url=BASE, token_env="TOK", ca_bundle=None, allowed_redirect_hosts=[]
        )
        assert client_for(server, max_pages=7)._max_pages == 7


def _start_thread(call: Callable[[], Any]) -> tuple[threading.Thread, dict[str, BaseException]]:
    """Run call() in a daemon thread; the dict gets the exception it raised."""
    outcome: dict[str, BaseException] = {}

    def run() -> None:
        try:
            call()
        except BaseException as e:  # noqa: BLE001 # the test inspects it
            outcome["error"] = e

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    return worker, outcome


def _wait_for_calls(count: int) -> None:
    """Wait until the `responses` mock has seen `count` requests."""
    deadline = time.monotonic() + 5
    while len(responses.calls) < count:
        assert time.monotonic() < deadline, "the request was never sent"
        time.sleep(0.01)


class TestRetryInterruption:
    """Security audit (WP-SEC3): Ctrl-C / SIGTERM during an API retry wait.

    The clients migrate, preflight and verify build waited out Retry-After
    (up to 300 s, for up to 5 attempts) with time.sleep and kept sending
    requests after the interruption; the audit measured 14.5 s and 10 more
    requests against a server answering 429.
    """

    @responses.activate
    def test_build_context_clients_stop_a_retry_after_wait(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from gitbit.config import MigrationConfig
        from gitbit.migrate import build_context

        monkeypatch.setenv("OLD_T", "glpat-old-token")
        monkeypatch.setenv("NEW_T", "glpat-new-token")
        cfg = MigrationConfig.model_validate(
            {
                "global": {"work_dir": str(tmp_path / "work")},
                "gitlab": {
                    "source": {"url": BASE, "token_env": "OLD_T"},
                    "dest": {"url": "https://new.example.com", "token_env": "NEW_T"},
                },
                "projects": [{"source_path": "g/app"}],
            }
        )
        responses.get(f"{API}/version", status=429, headers={"Retry-After": "300"})
        worker, outcome = _start_thread(lambda: build_context(cfg))
        _wait_for_calls(1)
        started = time.monotonic()
        cancel.request(signal.SIGTERM)
        worker.join(5)
        assert not worker.is_alive(), "the retry wait ignored the interruption"
        assert time.monotonic() - started < 5
        assert isinstance(outcome.get("error"), OperationCancelled)
        assert "SIGTERM" in str(outcome["error"])
        time.sleep(0.1)
        assert len(responses.calls) == 1  # no request after the interruption

    @responses.activate
    def test_client_for_honours_an_interruption_requested_before_the_call(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TOK", "glpat-client-for")
        server = SimpleNamespace(
            url=BASE, token_env="TOK", ca_bundle=None, allowed_redirect_hosts=[]
        )
        client = client_for(server)
        responses.get(f"{API}/user", status=429, headers={"Retry-After": "300"})
        cancel.request(signal.SIGINT)
        worker, outcome = _start_thread(client.current_user)
        worker.join(5)
        assert not worker.is_alive(), "the retry wait ignored the interruption"
        assert isinstance(outcome.get("error"), OperationCancelled)
        assert len(responses.calls) == 1

    @responses.activate
    def test_a_client_built_without_a_sleep_stops_its_wait(self) -> None:
        """GitLabClient's own default: every client honours the interruption."""
        client = GitLabClient(BASE, "glpat-default-sleep")
        responses.get(f"{API}/user", status=503, headers={"Retry-After": "300"})
        worker, outcome = _start_thread(client.current_user)
        _wait_for_calls(1)
        cancel.request()
        worker.join(5)
        assert not worker.is_alive(), "the retry wait ignored the interruption"
        assert isinstance(outcome.get("error"), OperationCancelled)
        assert len(responses.calls) == 1

    @responses.activate
    @pytest.mark.parametrize(
        "failure",
        [
            {"status": 429},
            {"status": 503},
            {"body": requests.ConnectionError("connection reset")},
        ],
        ids=["429", "503", "network"],
    )
    def test_no_next_attempt_after_an_interruption(self, failure: dict) -> None:
        """Even when the sleep does not raise (an injected one), no further
        request is sent once an interruption is requested."""
        sleeps: list[float] = []

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            cancel.request(signal.SIGTERM)  # arrives during the wait; returns normally

        client = GitLabClient(BASE, "glpat-no-retry", sleep=sleep)
        responses.get(f"{API}/user", **failure)
        responses.get(f"{API}/user", json={"username": "root"})
        with pytest.raises(OperationCancelled, match=r"interrupted \(SIGTERM\) .*GET /user"):
            client.current_user()
        assert len(sleeps) == 1
        assert len(responses.calls) == 1

    @responses.activate
    def test_a_post_429_sends_no_next_attempt_after_an_interruption(self) -> None:
        client = GitLabClient(BASE, "glpat-no-retry", sleep=lambda seconds: cancel.request())
        responses.post(f"{API}/projects/1/export", status=429)
        responses.post(f"{API}/projects/1/export", status=202, json={})
        with pytest.raises(OperationCancelled):
            client.schedule_export(1)
        assert len(responses.calls) == 1

    @responses.activate
    def test_paginate_requests_no_further_page_after_an_interruption(
        self, client: GitLabClient
    ) -> None:
        for page in (1, 2, 3):
            responses.get(
                f"{API}/users",
                json=[{"id": page}],
                headers={"X-Next-Page": str(page + 1)} if page < 3 else {},
                match=[
                    responses.matchers.query_param_matcher({"per_page": "100", "page": str(page)})
                ],
            )
        items = client.paginate("/users")
        assert next(items) == {"id": 1}
        cancel.request(signal.SIGTERM)
        with pytest.raises(OperationCancelled, match=r"interrupted \(SIGTERM\) .*GET /users"):
            next(items)
        assert len(responses.calls) == 1

    @responses.activate
    def test_paginate_after_an_interruption_requests_nothing(self, client: GitLabClient) -> None:
        responses.get(f"{API}/users", json=[{"id": 1}])
        cancel.request()
        with pytest.raises(OperationCancelled):
            list(client.paginate("/users"))
        assert len(responses.calls) == 0

    @responses.activate
    def test_without_an_interruption_a_default_client_retries_as_before(self) -> None:
        responses.get(f"{API}/user", status=429, headers={"Retry-After": "0"})
        responses.get(f"{API}/user", json={"username": "root"})
        assert GitLabClient(BASE, "glpat-x").current_user() == {"username": "root"}
        assert len(responses.calls) == 2
