"""
Minimal GitLab REST API (v4) client for gitbit's migration commands.

Only the endpoints the migration needs are implemented. Every request:

  - sends the token in the PRIVATE-TOKEN header (never in a URL),
  - verifies TLS (optionally against a custom CA bundle; never disabled),
  - retries idempotent requests (GET) on connection errors, HTTP 429 and
    HTTP 5xx with exponential backoff, honouring Retry-After,
  - retries non-idempotent requests (POST) only on HTTP 429, where GitLab
    guarantees the request was not processed,
  - raises GitLabAPIError with a redacted message on failure.

Large files are streamed in both directions: export archives are written to
disk in chunks, and imports are uploaded with a streaming multipart encoder,
so multi-gigabyte projects never have to fit in memory.
"""

from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Iterator, Optional
from urllib.parse import quote

import requests
from requests_toolbelt.multipart.encoder import MultipartEncoder

from .exceptions import GitLabAPIError
from .redact import redact, register_secret

logger = logging.getLogger(__name__)

_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
_MAX_ATTEMPTS = 6
_DOWNLOAD_CHUNK = 4 * 1024 * 1024
_VERSION_RE = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?")


@dataclass(frozen=True, order=True)
class Version:
    """A GitLab version (major, minor, patch) parsed from GET /version."""

    major: int
    minor: int
    patch: int = 0

    @classmethod
    def parse(cls, text: str) -> "Version":
        """Parse '13.12.15', '16.8.1-ee' or '17.0' into a Version.

        Raises:
            GitLabAPIError: If text does not start with a version number.
        """
        m = _VERSION_RE.match(text.strip())
        if not m:
            raise GitLabAPIError(f"Unrecognised GitLab version {text!r}")
        return cls(int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))

    def __str__(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}"


class GitLabClient:
    """Client for one GitLab server.

    Args:
        base_url:  Server URL without /api/v4, e.g. 'https://gitlab.example.com'.
        token:     Personal access token (admin, 'api' scope).
        ca_bundle: Optional PEM CA bundle path for TLS verification.
        timeout:   Seconds allowed for connecting and for each read.
        session:   Optional requests.Session (tests inject one).
        sleep:     Sleep function used between retries (tests inject a no-op).
    """

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        ca_bundle: Optional[str] = None,
        timeout: int = 120,
        session: Optional[requests.Session] = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        register_secret(token)
        self.base_url = base_url.rstrip("/")
        self.api = f"{self.base_url}/api/v4"
        self.timeout = timeout
        self._sleep = sleep
        self._session = session or requests.Session()
        self._session.headers["PRIVATE-TOKEN"] = token
        self._session.verify = ca_bundle if ca_bundle else True

    # ------------------------------------------------------------------
    # Transport
    # ------------------------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        data: Any = None,
        headers: Optional[dict[str, str]] = None,
        stream: bool = False,
        ok: tuple[int, ...] = (200,),
        allow_404: bool = False,
        body_factory: Optional[Callable[[], tuple[Any, dict[str, str]]]] = None,
    ) -> Optional[requests.Response]:
        """Send a request with retries; return the response, or None for an allowed 404.

        body_factory, when given, is called before every attempt to build a
        fresh (data, headers) pair — needed for streamed uploads, which can
        only be read once.
        """
        url = f"{self.api}{path}"
        idempotent = method == "GET"
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            if body_factory is not None:
                data, headers = body_factory()
            try:
                resp = self._session.request(
                    method,
                    url,
                    params=params,
                    data=data,
                    headers=headers,
                    stream=stream,
                    timeout=self.timeout,
                )
            except requests.RequestException as e:
                if idempotent and attempt < _MAX_ATTEMPTS:
                    self._backoff(attempt, None, f"{method} {path}: {e}")
                    continue
                raise GitLabAPIError(redact(f"{method} {path} failed: {e}")) from e

            if resp.status_code in ok:
                return resp
            if resp.status_code == 404 and allow_404:
                return None
            retryable = resp.status_code == 429 or (
                idempotent and resp.status_code in _RETRY_STATUSES
            )
            if retryable and attempt < _MAX_ATTEMPTS:
                self._backoff(attempt, resp.headers.get("Retry-After"), f"HTTP {resp.status_code}")
                continue
            raise GitLabAPIError(
                redact(f"{method} {path} returned HTTP {resp.status_code}: {resp.text[:500]}"),
                status=resp.status_code,
            )
        raise AssertionError("unreachable")  # pragma: no cover

    def _backoff(self, attempt: int, retry_after: Optional[str], reason: str) -> None:
        """Sleep before the next attempt: Retry-After if given, else exponential."""
        delay = min(2**attempt, 60)
        if retry_after and retry_after.isdigit():
            delay = int(retry_after)
        logger.warning("GitLab API retry %d/%d in %ss (%s)", attempt, _MAX_ATTEMPTS, delay, reason)
        self._sleep(delay)

    def get(self, path: str, params: Optional[dict[str, Any]] = None) -> Any:
        """GET a JSON resource."""
        resp = self._request("GET", path, params=params)
        assert resp is not None
        return resp.json()

    def get_or_none(self, path: str, params: Optional[dict[str, Any]] = None) -> Any:
        """GET a JSON resource; return None if it does not exist (HTTP 404)."""
        resp = self._request("GET", path, params=params, allow_404=True)
        return None if resp is None else resp.json()

    def paginate(self, path: str, params: Optional[dict[str, Any]] = None) -> Iterator[Any]:
        """Yield every item of a paginated list endpoint (offset pagination)."""
        query = dict(params or {}, per_page=100, page=1)
        while True:
            resp = self._request("GET", path, params=query)
            assert resp is not None
            yield from resp.json()
            next_page = resp.headers.get("X-Next-Page", "")
            if not next_page:
                return
            query["page"] = int(next_page)

    def count(self, path: str, params: Optional[dict[str, Any]] = None) -> Optional[int]:
        """Return the number of items of a list endpoint, or None if it does not exist.

        Uses the X-Total header when GitLab provides it; GitLab omits it for
        very large collections, in which case every page is counted.
        """
        resp = self._request(
            "GET", path, params=dict(params or {}, per_page=1, page=1), allow_404=True
        )
        if resp is None:
            return None
        total = resp.headers.get("X-Total", "")
        if total.isdigit():
            return int(total)
        return sum(1 for _ in self.paginate(path, params))

    # ------------------------------------------------------------------
    # Instance
    # ------------------------------------------------------------------

    def version(self) -> Version:
        """Return the server version (GET /version)."""
        return Version.parse(str(self.get("/version")["version"]))

    def raw_version(self) -> str:
        """Return the version string exactly as reported (e.g. '16.8.1-ee')."""
        return str(self.get("/version")["version"])

    def current_user(self) -> dict[str, Any]:
        """Return the token's user (GET /user)."""
        return dict(self.get("/user"))

    def app_settings(self) -> dict[str, Any]:
        """Return instance application settings (admin only)."""
        return dict(self.get("/application/settings"))

    def users(self) -> list[dict[str, Any]]:
        """Return every user (admin view, includes emails)."""
        return list(self.paginate("/users"))

    # ------------------------------------------------------------------
    # Projects and namespaces
    # ------------------------------------------------------------------

    @staticmethod
    def _id(path_or_id: str | int) -> str:
        return quote(str(path_or_id), safe="")

    def project(
        self, path_or_id: str | int, *, statistics: bool = False
    ) -> Optional[dict[str, Any]]:
        """Return a project by full path or ID, or None if it does not exist."""
        params = {"statistics": "true"} if statistics else None
        found = self.get_or_none(f"/projects/{self._id(path_or_id)}", params)
        return None if found is None else dict(found)

    def namespace(self, path: str) -> Optional[dict[str, Any]]:
        """Return a namespace (group or user) by full path, or None."""
        found = self.get_or_none(f"/namespaces/{self._id(path)}")
        return None if found is None else dict(found)

    # ------------------------------------------------------------------
    # Export
    # ------------------------------------------------------------------

    def schedule_export(self, project_id: int) -> Optional[float]:
        """Start a new project export (POST /projects/:id/export).

        Returns:
            The server's clock at scheduling time (from the HTTP Date header) as
            a Unix timestamp, or None if the server sent no usable Date header.
            Used to reject a stale archive left over from an earlier export.
        """
        resp = self._request("POST", f"/projects/{project_id}/export", ok=(200, 201, 202))
        assert resp is not None
        try:
            return parsedate_to_datetime(resp.headers["Date"]).timestamp()
        except (KeyError, TypeError, ValueError):
            return None

    def export_status(self, project_id: int) -> str:
        """Return export_status: none, queued, started, finished, regeneration_in_progress."""
        return str(self.get(f"/projects/{project_id}/export")["export_status"])

    def download_export(self, project_id: int, dest: str) -> int:
        """Stream the finished export archive to `dest`; return its size in bytes.

        The download is written to '<dest>.part' and renamed only when the
        byte count matches Content-Length (when the server sends it).

        Raises:
            GitLabAPIError: On HTTP errors or a truncated download.
        """
        resp = self._request("GET", f"/projects/{project_id}/export/download", stream=True)
        assert resp is not None
        expected = resp.headers.get("Content-Length", "")
        part = dest + ".part"
        written = 0
        try:
            with open(part, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=_DOWNLOAD_CHUNK):
                    fh.write(chunk)
                    written += len(chunk)
        except (OSError, requests.RequestException) as e:
            if os.path.exists(part):
                os.remove(part)
            raise GitLabAPIError(redact(f"Export download failed: {e}")) from e
        finally:
            resp.close()
        if expected.isdigit() and int(expected) != written:
            os.remove(part)
            raise GitLabAPIError(f"Export download truncated: got {written} of {expected} bytes")
        os.replace(part, dest)
        return written

    # ------------------------------------------------------------------
    # Import
    # ------------------------------------------------------------------

    def import_project(
        self,
        archive: str,
        *,
        namespace: str,
        path: str,
        name: str,
        overwrite: bool,
        server_version: Version,
    ) -> dict[str, Any]:
        """Upload an export archive (POST /projects/import); return the new project.

        GitLab 18.7 introduced 'namespace_path' and deprecated 'namespace';
        the parameter matching the destination version is used.
        """
        ns_field = "namespace_path" if server_version >= Version(18, 7) else "namespace"
        opened: list[Any] = []

        def body() -> tuple[Any, dict[str, str]]:
            fh = open(archive, "rb")
            opened.append(fh)
            encoder = MultipartEncoder(
                fields={
                    ns_field: namespace,
                    "path": path,
                    "name": name,
                    "overwrite": "true" if overwrite else "false",
                    "file": (os.path.basename(archive), fh, "application/gzip"),
                }
            )
            return encoder, {"Content-Type": encoder.content_type}

        try:
            resp = self._request("POST", "/projects/import", ok=(200, 201), body_factory=body)
        finally:
            for fh in opened:
                fh.close()
        assert resp is not None
        return dict(resp.json())

    def import_status(self, project_id: int) -> dict[str, Any]:
        """Return GET /projects/:id/import (import_status, import_error, failed_relations)."""
        return dict(self.get(f"/projects/{project_id}/import"))


def client_for(
    server: Any, *, timeout: int = 600, sleep: Callable[[float], None] = time.sleep
) -> GitLabClient:
    """Build a GitLabClient from a GitLabServerConfig, reading its token.

    Raises:
        GitLabAPIError: If the token environment variable is unset or empty.
    """
    token = os.environ.get(server.token_env, "")
    if not token:
        raise GitLabAPIError(f"Environment variable '{server.token_env}' is not set or empty")
    return GitLabClient(server.url, token, ca_bundle=server.ca_bundle, timeout=timeout, sleep=sleep)
