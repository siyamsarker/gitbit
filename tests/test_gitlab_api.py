"""Tests for gitbit.gitlab_api (HTTP mocked with `responses`)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
import responses

from gitbit.exceptions import GitLabAPIError
from gitbit.gitlab_api import GitLabClient, Version, client_for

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
        ],
    )
    @responses.activate
    def test_retry_after_forms(self, sleeps: list, retry_after: str, expected: int) -> None:
        c = GitLabClient(BASE, "tok-1234", sleep=sleeps.append, clock=lambda: 60.0)
        responses.get(f"{API}/user", status=503, headers={"Retry-After": retry_after})
        responses.get(f"{API}/user", json={})
        c.current_user()
        assert sleeps == [expected]

    @pytest.mark.parametrize("retry_after", ["301", "Thu, 01 Jan 1970 00:06:01 GMT"])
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
    def test_error_message_redacts_token(self, client: GitLabClient) -> None:
        responses.get(f"{API}/user", status=401, body="bad token glpat-api-token-xyz")
        with pytest.raises(GitLabAPIError) as exc:
            client.current_user()
        assert "glpat-api-token-xyz" not in str(exc.value)
        assert exc.value.status == 401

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


class TestRedirects:
    """Redirects are followed by gitbit itself so PRIVATE-TOKEN never leaves the server."""

    FOREIGN = "https://objects.example.net/bucket/export.tar.gz?signature=abc"

    @responses.activate
    def test_cross_origin_redirect_drops_token_and_streams(
        self, client: GitLabClient, tmp_path: Path
    ) -> None:
        responses.get(
            f"{API}/projects/7/export/download", status=302, headers={"Location": self.FOREIGN}
        )
        responses.get(self.FOREIGN, body=b"archive-bytes")
        dest = tmp_path / "a.tar.gz"
        assert client.download_export(7, str(dest)) == len(b"archive-bytes")
        assert dest.read_bytes() == b"archive-bytes"
        assert responses.calls[0].request.headers["PRIVATE-TOKEN"] == "glpat-api-token-xyz"
        assert "PRIVATE-TOKEN" not in responses.calls[1].request.headers
        assert responses.calls[1].request.url == self.FOREIGN

    @responses.activate
    def test_other_port_on_same_host_is_another_origin(self, client: GitLabClient) -> None:
        other = "https://gl.example.com:8443/api/v4/user"
        responses.get(f"{API}/user", status=302, headers={"Location": other})
        responses.get(other, json={"username": "u"})
        client.current_user()
        assert "PRIVATE-TOKEN" not in responses.calls[1].request.headers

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
    def test_post_cross_origin_redirect_refused(self, client: GitLabClient) -> None:
        responses.post(f"{API}/projects/5/export", status=307, headers={"Location": self.FOREIGN})
        with pytest.raises(GitLabAPIError, match="another server"):
            client.schedule_export(5)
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
        assert b"archive-bytes" in (body if isinstance(body, bytes) else body.to_string())

    @responses.activate
    def test_post_redirect_that_would_become_get_refused(self, client: GitLabClient) -> None:
        responses.post(
            f"{API}/projects/5/export", status=302, headers={"Location": f"{API}/elsewhere"}
        )
        with pytest.raises(GitLabAPIError, match="would turn POST into GET"):
            client.schedule_export(5)
        assert len(responses.calls) == 1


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
        with pytest.raises(GitLabAPIError, match="download failed"):
            client.download_export(7, str(tmp_path / "missing-dir" / "a.tar.gz"))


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
        body = body if isinstance(body, bytes) else body.to_string()
        assert f'name="{field}"'.encode() in body
        assert b"g/sub" in body
        assert b'name="overwrite"\r\n\r\ntrue' in body
        assert b"archive-bytes" in body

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


class TestClientFor:
    def test_missing_token_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("NOPE", raising=False)
        with pytest.raises(GitLabAPIError, match="NOPE"):
            client_for(SimpleNamespace(url=BASE, token_env="NOPE", ca_bundle=None))

    def test_builds_client(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TOK", "glpat-client-for")
        c = client_for(SimpleNamespace(url=BASE, token_env="TOK", ca_bundle="/ca.pem"))
        assert c.api == API
        assert c._session.verify == "/ca.pem"
