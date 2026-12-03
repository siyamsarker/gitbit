"""
Minimal GitLab REST API (v4) client for gitbit's migration commands.

Only the endpoints the migration needs are implemented. Every request:

  - sends the token in the PRIVATE-TOKEN header (never in a URL), and only to
    the configured server's origin (scheme, host, port),
  - verifies TLS (optionally against a custom CA bundle; never disabled).
    verify= is passed explicitly on every request: requests would otherwise
    let $REQUESTS_CA_BUNDLE / $CURL_CA_BUNDLE replace the configured CA
    bundle. Without a configured bundle requests' default applies (an env
    bundle may replace the trust store but cannot disable verification);
    proxy variables keep working because trust_env stays enabled,
  - follows redirects itself (see "Redirects" below),
  - fails at once on a TLS error (e.g. an untrusted certificate: retrying
    cannot help), naming the server and the ca_bundle setting,
  - never puts a request URL into a message or log line: requests' and
    urllib3's exception texts embed it, and on a redirect hop to object
    storage it carries a signed query string clean() cannot recognise; a
    network error is reported as its class, the OS reason and the origin
    (scheme://host:port) of the hop that failed (_network_reason),
  - retries idempotent requests (GET) on connection errors, HTTP 429 and
    HTTP 5xx with exponential backoff, honouring Retry-After (seconds or an
    HTTP-date) up to _MAX_RETRY_AFTER seconds; a server asking for a longer
    wait fails the request instead of stalling the run,
  - stops at Ctrl-C / SIGTERM (cancel.py): a retry wait ends at once with
    OperationCancelled (the default sleep is cancel.sleep), and no further
    attempt or page is requested once an interruption is requested,
  - retries non-idempotent requests (POST) only on HTTP 429, where GitLab
    guarantees the request was not processed,
  - raises GitLabAPIError with a message passed through redact.clean():
    terminal control sequences in server text (an error body) are removed
    and secrets masked, so neither reaches the console or the log. An error
    body is read only up to 1 MiB (requests are streamed, so the rest never
    arrives), cleaned whole, then cut to its first and last 250 characters
    (redact.truncate) — never cut before it is cleaned.

Large files are streamed in both directions: export archives are written to
disk in chunks, and imports are uploaded as a streaming multipart body (_MultipartBody),
so multi-gigabyte projects never have to fit in memory. A downloaded archive
is created owner-only (0600) and never through a symbolic link (see
download_export).

Redirects
---------
requests' built-in redirect handling strips only the Authorization header on
a cross-host redirect, so it would forward PRIVATE-TOKEN to whatever host a
redirect names (GitLab sends export downloads to object storage this way).
Every request is therefore sent with allow_redirects=False and up to
_MAX_REDIRECTS redirects (301, 302, 303, 307, 308) are followed here:

  - same origin as the configured server: followed with the token,
  - another origin: followed for GET only, WITHOUT the PRIVATE-TOKEN header,
    and only to a host listed in allowed_redirect_hosts (exact, case-
    insensitive hostname match) — anything else is refused, so a server
    cannot steer gitbit to arbitrary hosts (SSRF),
  - once the chain has left the configured origin the token is never sent
    again, and a redirect leading back to the configured origin is refused
    (a real object-storage download never bounces back to the API),
  - a cross-origin target that is, or resolves to, a loopback, link-local
    (incl. 169.254.169.254 cloud metadata) or unspecified address is refused
    even when allowlisted. Private (RFC 1918) addresses are allowed: a
    self-hosted GitLab commonly redirects to an internal MinIO,
  - origins are decided with urllib3's parse of the URL as requests prepares
    it, and exactly that prepared URL is sent, so the checked host is the
    host connected to; a Location containing a backslash, whitespace,
    control or non-ASCII characters is refused before parsing (parsers
    disagree on them, e.g. 'https://evil\\@gitlab/' is gitlab for
    urllib.parse but evil for urllib3),
  - https -> http, or to a non-http(s) URL: refused (GitLabAPIError),
  - non-GET requests: only 307/308 to the same origin are followed (method
    and a freshly built body are re-sent); 301/302/303 would turn the request
    into a GET and drop its body, so they are refused.

The address check resolves the hostname before requests connects, so a DNS
answer that changes between the two lookups (DNS rebinding) is not caught;
the hostname allowlist is the primary control.
"""

from __future__ import annotations

import contextlib
import errno
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import shutil
import socket
import threading
import time
import weakref
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Iterable, Iterator, Optional
from urllib.parse import quote, urljoin

import requests
from urllib3.util import parse_url

from . import cancel
from .config import trusted_ca_bundle_path
from .exceptions import DiskSpaceError, GitLabAPIError, UnsafePathError
from .fsutil import open_nofollow, remove_stale_file, size_text
from .redact import clean, register_secret, truncate

logger = logging.getLogger(__name__)

_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
_MAX_ATTEMPTS = 6
# Longest server-requested Retry-After wait gitbit honours, in seconds.
_MAX_RETRY_AFTER = 300
_DOWNLOAD_CHUNK = 4 * 1024 * 1024
# Free space required beyond an export archive's size before it is downloaded.
_DOWNLOAD_MARGIN = 64 * 10**6  # 64 MB (decimal, as fsutil.size_text)
# Largest size in bytes gitbit accepts from a server (statistics) or a caller:
# a signed 64-bit integer, as GitLab stores sizes. A bigger number is no real
# size, and float arithmetic on e.g. 10**400 overflows.
MAX_SIZE = 2**63 - 1
# Most digits of a Content-Length used as an archive's size (10**18 bytes is
# an exabyte); a longer, signed or non-decimal value is not a size.
_LENGTH_DIGITS = 18
_VERSION_RE = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?")
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_MAX_REDIRECTS = 5
_DEFAULT_PORTS = {"http": 80, "https": 443}
# Characters of an HTTP error body kept in a GitLabAPIError (head and tail).
_ERROR_BODY_LIMIT = 500
# Bytes of an HTTP error body read at most: a server can send any amount, and
# redact.clean() is linear-time (1 MiB in well under a second).
_ERROR_BODY_READ = 1024 * 1024
_ERROR_BODY_CHUNK = 16 * 1024

# (scheme, host, port) — two URLs with the same origin talk to the same server.
_Origin = tuple[str, str, int]


# A Location that contains any of these is refused before parsing: parsers
# disagree about backslashes (urllib.parse treats '\\' as part of userinfo,
# urllib3 as a path separator), and whitespace, control and non-ASCII
# characters are not valid in a URL (RFC 3986) and are normalised differently.
_UNSAFE_LOCATION_RE = re.compile(r"[\\\x00-\x20\x7f-\U0010ffff]")


def _origin(url: str) -> _Origin:
    """Return the (scheme, lowercase host, port) origin of a PREPARED URL.

    Uses urllib3's parser — the one that decides where requests connects — so
    the origin can never differ from the host the request actually goes to.
    IPv6 brackets are removed and default ports filled in.

    Raises:
        ValueError: If urllib3 cannot parse the URL (LocationParseError is a
                    ValueError).
    """
    u = parse_url(url)
    scheme = (u.scheme or "").lower()
    host = (u.host or "").strip("[]").lower()
    return scheme, host, u.port or _DEFAULT_PORTS.get(scheme, 0)


def _prepared(url: str) -> str:
    """Return the URL exactly as requests will send it (requests' own normalisation)."""
    return str(requests.Request("GET", url).prepare().url)


def _redirect_target(current_url: str, location: str) -> tuple[str, _Origin]:
    """Resolve a redirect Location to (URL to send, its origin).

    The Location is joined to the current URL, prepared by requests, and the
    origin is derived from urllib3's parse of that prepared URL, which is then
    sent unchanged — origin checks and the connection use the same parser.

    Raises:
        GitLabAPIError: If the Location contains a backslash, whitespace,
                        control or non-ASCII characters, or cannot be parsed.
    """
    if _UNSAFE_LOCATION_RE.search(location):
        raise GitLabAPIError(
            "refusing unsafe redirect location (backslash, whitespace, control or non-ASCII "
            "characters)"
        )
    try:
        prepared = _prepared(urljoin(current_url, location))
        return prepared, _origin(prepared)
    except (ValueError, requests.RequestException) as e:
        # The parser's message quotes the URL (it may carry a signed query).
        raise GitLabAPIError(f"invalid redirect location ({type(e).__name__})") from e


def _resolve(host: str) -> list[str]:
    """Return every address `host` resolves to (the default redirect resolver).

    Raises:
        GitLabAPIError: If the name cannot be resolved.
    """
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except OSError as e:  # socket.gaierror is an OSError
        raise GitLabAPIError(f"cannot resolve redirect host {host!r}: {e}") from e
    return [str(info[4][0]) for info in infos]


_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")


def _is_internal_address(address: str) -> bool:
    """True for loopback, link-local and unspecified addresses.

    IPv6 addresses that embed an IPv4 address are judged by that IPv4
    address: IPv4-mapped (::ffff:a.b.c.d), IPv4-compatible (::a.b.c.d), the
    NAT64 well-known prefix (64:ff9b::/96) and 6to4 (2002::/16).
    """
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address):
        value = int(ip)
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip.sixtofour is not None:
            ip = ip.sixtofour
        elif ip in _NAT64_WELL_KNOWN or (value >> 32 == 0 and value > 1):
            ip = ipaddress.IPv4Address(value & 0xFFFFFFFF)  # :: and ::1 judged as IPv6
    return ip.is_loopback or ip.is_link_local or ip.is_unspecified


def _required(resp: Optional[requests.Response], label: str) -> requests.Response:
    """Return a response that must exist; never an `assert` (`python -O` strips those).

    _request() returns None only for an allowed 404, which the callers of this
    helper never allow, so None here is an internal error.

    Raises:
        GitLabAPIError: If resp is None.
    """
    if resp is None:
        raise GitLabAPIError(f"{label}: no response (internal error)")
    return resp


class _CancellableReader:
    """A binary file whose read() stops the upload at Ctrl-C / SIGTERM (cancel.py).

    The interruption surfaces from inside requests as OperationCancelled, so
    an archive upload stops at the next chunk instead of running to the end.
    """

    def __init__(self, fh: Any) -> None:
        self._fh = fh

    def read(self, size: int = -1) -> bytes:
        cancel.check("during the archive upload")
        return bytes(self._fh.read(size))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._fh, name)


class _MultipartBody:
    """A multipart/form-data request body (RFC 7578) that streams its file part.

    The text fields, then one file part, each in the usual form:

        --<boundary>\\r\\n
        Content-Disposition: form-data; name="<name>"[; filename="<filename>"]\\r\\n
        [Content-Type: application/gzip\\r\\n]
        \\r\\n
        <value or file bytes>\\r\\n
        ...
        --<boundary>--\\r\\n

    requests sends it as a file-like body: read(size) returns at most `size`
    bytes and reads at most that much of the file, so the archive is never
    held in memory; __len__ is the exact total, so requests sends a
    Content-Length (no chunked encoding, which GitLab's import may refuse).
    There is no __iter__ (requests would then stream it as an iterable).

    The boundary is 32 random hex digits (secrets) and never occurs in a
    field value or the filename (a new one is drawn until it does not); the
    archive's bytes cannot be checked, but cannot guess it. Field names are
    gitbit's own; the filename's '"', CR and LF are escaped as %22, %0D and
    %0A (as browsers and urllib3 do). The file must have exactly `size`
    bytes: more are never sent, fewer raise GitLabAPIError. A body is read
    once; GitLabClient.import_project builds a new one, with a newly opened
    file, for every attempt and every 307/308 redirect.
    """

    def __init__(
        self,
        fields: list[tuple[str, str]],
        file_field: str,
        filename: str,
        fh: Any,
        size: int,
        file_type: str = "application/gzip",
    ) -> None:
        boundary = secrets.token_hex(16)
        while any(boundary in text for _, text in fields) or boundary in filename:
            boundary = secrets.token_hex(16)
        self.content_type = f"multipart/form-data; boundary={boundary}"
        head = "".join(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
            for name, value in fields
        )
        quoted = filename.replace('"', "%22").replace("\r", "%0D").replace("\n", "%0A")
        head += (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; '
            f'filename="{quoted}"\r\nContent-Type: {file_type}\r\n\r\n'
        )
        self._head = head.encode("utf-8")
        self._tail = f"\r\n--{boundary}--\r\n".encode("ascii")
        self._fh = fh
        self._size = size
        self._sent = 0  # bytes of the whole body returned so far

    def __len__(self) -> int:
        return len(self._head) + self._size + len(self._tail)

    def read(self, size: int = -1) -> bytes:
        """At most `size` bytes of the body (all that is left if size < 0); b"" at the end."""
        if size is None or size < 0:
            size = len(self)
        out = bytearray()
        while len(out) < size and self._sent < len(self):
            want = size - len(out)
            head_left = len(self._head) - self._sent
            file_end = len(self._head) + self._size
            if head_left > 0:
                chunk = self._head[self._sent : self._sent + min(want, head_left)]
            elif self._sent < file_end:
                chunk = self._fh.read(min(want, file_end - self._sent))
                if not chunk:
                    raise GitLabAPIError(
                        "the export archive changed size during the upload; retry the import"
                    )
            else:
                start = self._sent - file_end
                chunk = self._tail[start : start + want]
            out += chunk
            self._sent += len(chunk)
        return bytes(out)


def _error_text(resp: requests.Response) -> str:
    """The first _ERROR_BODY_READ bytes of a streamed error response, decoded.

    The rest is never read; the connection is closed. Undecodable bytes (or
    an unknown charset) are replaced, never raised; a body that breaks off
    yields what arrived.
    """
    data = bytearray()
    try:
        for chunk in resp.iter_content(chunk_size=_ERROR_BODY_CHUNK):
            data += chunk
            if len(data) >= _ERROR_BODY_READ:
                break
    except requests.RequestException:
        pass  # show what arrived
    finally:
        resp.close()
    raw = bytes(data[:_ERROR_BODY_READ])
    try:
        return raw.decode(resp.encoding or "utf-8", errors="replace")
    except LookupError:  # the server named a charset Python does not know
        return raw.decode("utf-8", errors="replace")


def _json_message(text: str) -> Optional[str]:
    """The "message" string of a JSON object error body (GitLab's {"message":
    "..."}), clean()ed and capped like an error body; None for anything else
    (not JSON, not an object, no message, or a message that is not a string).

    The body is server text of up to _ERROR_BODY_READ bytes: nesting deeper
    than the parser's recursion limit raises RecursionError, not ValueError,
    and counts as not JSON too.
    """
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):  # json.JSONDecodeError is a ValueError
        return None
    message = data.get("message") if isinstance(data, dict) else None
    if not isinstance(message, str):
        return None
    return truncate(clean(message), _ERROR_BODY_LIMIT)


def _network_reason(error: BaseException) -> str:
    """'<exception class>' or '<class>: <OS reason>' for a network or I/O error.

    Never str(error): requests and urllib3 put the full request URL into
    their messages, and on a redirect hop to object storage it carries a
    signed query string (X-Amz-Signature=...) that clean() cannot recognise.
    Only the operating system's reason (strerror, e.g. 'Connection
    refused') found in the exception's causes is added.
    """
    seen: set[int] = set()
    stack: list[BaseException] = [error]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, OSError) and current.strerror:
            return f"{type(error).__name__}: {current.strerror}"
        reason = getattr(current, "reason", None)
        causes = [reason, current.__cause__, current.__context__, *current.args]
        stack.extend(c for c in causes if isinstance(c, BaseException))
    return type(error).__name__


def _origin_str(origin: _Origin) -> str:
    """Format an origin for messages (never the full URL: it may carry a signature)."""
    return f"{origin[0]}://{origin[1]}:{origin[2]}"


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
        session:   Optional requests.Session (tests inject one); it then serves
                   every thread. Without one, each thread gets its own (see
                   _session).
        sleep:     Sleep function used between retries (tests inject a no-op).
                   The default, cancel.sleep, ends the wait with
                   OperationCancelled at Ctrl-C / SIGTERM.
        clock:     Current Unix time; used to turn an HTTP-date Retry-After
                   into a delay (tests inject a fixed clock).
        allowed_redirect_hosts: Hostnames a GET may be redirected to on another
                   origin (case-insensitive exact match), e.g. object storage.
        resolver:  Returns the addresses of a hostname; used to refuse
                   redirects to loopback/link-local hosts (tests inject one).
        max_pages: Most pages one paginate() call requests (100 items each).
    """

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        ca_bundle: Optional[str] = None,
        timeout: int = 120,
        session: Optional[requests.Session] = None,
        sleep: Callable[[float], None] = cancel.sleep,
        clock: Callable[[], float] = time.time,
        allowed_redirect_hosts: Iterable[str] = (),
        resolver: Callable[[str], list[str]] = _resolve,
        max_pages: int = 10000,
    ) -> None:
        register_secret(token)
        self._max_pages = max_pages
        self.base_url = base_url.rstrip("/")
        self.api = f"{self.base_url}/api/v4"
        try:
            self._origin = _origin(_prepared(self.base_url))
        except (ValueError, requests.RequestException) as e:  # LocationParseError, InvalidURL
            raise GitLabAPIError(clean(f"invalid GitLab URL: {e}")) from e
        self._redirect_hosts = frozenset(h.lower() for h in allowed_redirect_hosts)
        self._resolver = resolver
        self.timeout = timeout
        self._sleep = sleep
        self._clock = clock
        self._token = token
        # Passed as verify= on every request; see the module docstring.
        self._verify: str | bool = ca_bundle if ca_bundle else True
        self._local = threading.local()
        self._injected = self._configure(session) if session is not None else None

    def _configure(self, session: requests.Session) -> requests.Session:
        """Give a Session the token header and TLS setting; everything else
        (trust_env, adapters, redirect limit) stays requests' default. Redirects
        are never left to the Session: _send passes allow_redirects=False."""
        session.headers["PRIVATE-TOKEN"] = self._token
        session.verify = self._verify
        return session

    @property
    def _session(self) -> requests.Session:
        """The calling thread's Session (the injected one, if any, for all threads).

        requests does not document Session as thread-safe (its cookie jar and
        connection pools are shared state), and migrate and preflight share
        one client per server across worker threads. So each thread gets its
        own Session, configured by _configure exactly like every other; all
        security behaviour (token only to the configured origin, verify= on
        every request, the redirect rules) is per request in _request/_send,
        not in the Session. A thread's Session is closed when the thread
        object goes away (weakref.finalize), releasing its connections.
        """
        if self._injected is not None:
            return self._injected
        session: Optional[requests.Session] = getattr(self._local, "session", None)
        if session is None:
            session = self._configure(requests.Session())
            self._local.session = session
            weakref.finalize(threading.current_thread(), session.close)
        return session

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

        Raises:
            OperationCancelled: Ctrl-C / SIGTERM during a retry wait, or
                                before a retry (no further attempt is sent).
        """
        url = f"{self.api}{path}"
        idempotent = method == "GET"
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            if attempt > 1:
                # The sleep stops at an interruption, but an injected one may not.
                cancel.check(f"before retrying {method} {path}")
            if body_factory is not None:
                data, headers = body_factory()
            try:
                # Always streamed, so an error body is never read whole (see
                # _error_text); a successful body is read here unless the
                # caller streams it, so read errors are retried as before.
                resp = self._send(
                    method,
                    url,
                    label=f"{method} {path}",
                    params=params,
                    data=data,
                    headers=headers,
                    stream=True,
                    body_factory=body_factory,
                )
                if resp.status_code in ok and not stream:
                    try:
                        resp.content  # noqa: B018 # read the body now
                    except requests.RequestException as e:
                        e.gitbit_origin = _origin(resp.url or url)  # type: ignore[attr-defined]
                        raise
            except requests.exceptions.SSLError as e:
                # A certificate the trust store rejects is rejected again on every
                # attempt: fail at once (retrying cost about a minute). The hop
                # that failed is named by its origin only (see _network_reason).
                where = _origin_str(getattr(e, "gitbit_origin", self._origin))
                if isinstance(self._verify, str):
                    advice = (
                        f"The configured ca_bundle {self._verify} does not verify this server "
                        f"({where}): point ca_bundle at a PEM file containing the CA that "
                        "issued its certificate"
                    )
                else:
                    advice = (
                        "If this server's certificate is issued by a private or self-signed "
                        'CA, set "ca_bundle" for this server in the config to a PEM file '
                        "containing that CA"
                    )
                raise GitLabAPIError(
                    f"{method} {path}: TLS certificate verification failed "
                    f"({type(e).__name__}) for {where}. {advice}"
                ) from e
            except requests.RequestException as e:
                where = _origin_str(getattr(e, "gitbit_origin", self._origin))
                reason = f"{method} {path}: {_network_reason(e)} ({where})"
                if idempotent and attempt < _MAX_ATTEMPTS:
                    self._backoff(attempt, None, reason)
                    continue
                raise GitLabAPIError(f"{reason}: request failed") from e

            if resp.status_code in ok:
                return resp
            if resp.status_code == 404 and allow_404:
                resp.close()
                return None
            retryable = resp.status_code == 429 or (
                idempotent and resp.status_code in _RETRY_STATUSES
            )
            if retryable and attempt < _MAX_ATTEMPTS:
                resp.close()
                self._backoff(
                    attempt,
                    resp.headers.get("Retry-After"),
                    f"{method} {path}: HTTP {resp.status_code}",
                    status=resp.status_code,
                )
                continue
            # The body is server text: at most _ERROR_BODY_READ bytes are read,
            # secrets masked and terminal control removed from all of that, and
            # only then cut (cutting first could split a secret into pieces
            # clean() no longer recognises).
            text = _error_text(resp)
            body = truncate(clean(text), _ERROR_BODY_LIMIT)
            raise GitLabAPIError(
                f"{method} {path} returned HTTP {resp.status_code}: {body}",
                status=resp.status_code,
                request=f"{method} {path}",
                server_message=_json_message(text),
            )
        raise AssertionError("unreachable")  # pragma: no cover

    def _send(
        self,
        method: str,
        url: str,
        *,
        label: str,
        params: Optional[dict[str, Any]],
        data: Any,
        headers: Optional[dict[str, str]],
        stream: bool,
        body_factory: Optional[Callable[[], tuple[Any, dict[str, str]]]],
    ) -> requests.Response:
        """Send one request, following up to _MAX_REDIRECTS redirects safely.

        See "Redirects" in the module docstring for the rules. The token is
        sent only until the chain first leaves the configured server's origin.

        Args:
            method:       HTTP method of the original request.
            url:          Absolute URL of the original request.
            label:        "<METHOD> <path>" used in error messages.
            params:       Query parameters for the first hop only; a redirect's
                          Location carries its own query.
            data:         Request body for the first hop.
            headers:      Extra request headers for the first hop.
            stream:       Stream the response body (export downloads).
            body_factory: Rebuilds (data, headers) when a 307/308 redirect
                          requires the body to be sent again.

        Returns:
            The first response that is not a followed redirect.

        Raises:
            GitLabAPIError: If a redirect is refused or there are too many.
            requests.RequestException: On network errors (retried by the caller).
        """
        left_origin = False  # becomes True for good once a hop leaves the server
        current = self._origin  # url is always under self.api on the first hop
        for hop in range(_MAX_REDIRECTS + 1):
            send_headers: dict[str, Optional[str]] = dict(headers or {})
            if left_origin:
                # requests drops headers whose merged value is None, which
                # removes the session-level PRIVATE-TOKEN for this request.
                send_headers["PRIVATE-TOKEN"] = None
            try:
                resp = self._session.request(
                    method,
                    url,
                    params=params,
                    data=data,
                    headers=send_headers,
                    stream=stream,
                    timeout=self.timeout,
                    verify=self._verify,
                    allow_redirects=False,
                )
            except requests.RequestException as e:
                # Network errors are retried by the caller, which names the hop
                # that failed by this origin (never its URL: see _network_reason).
                e.gitbit_origin = current  # type: ignore[attr-defined]
                raise
            except ValueError as e:
                # Even with allow_redirects=False, Session.send pre-parses the
                # next redirect with urllib, which raises on e.g. 'http://[x]/'.
                # Its message quotes the URL, so only the class is shown.
                raise GitLabAPIError(
                    f"{label}: invalid redirect location or URL ({type(e).__name__})"
                ) from e
            location = resp.headers.get("Location")
            if resp.status_code not in _REDIRECT_STATUSES or not location:
                return resp
            resp.close()  # release the connection of a streamed redirect response
            if hop == _MAX_REDIRECTS:
                raise GitLabAPIError(f"{label}: too many redirects (more than {_MAX_REDIRECTS})")
            try:
                target_url, target = _redirect_target(resp.url or url, location)
            except GitLabAPIError as e:
                raise GitLabAPIError(f"{label}: {e}") from e
            self._check_redirect(label, method, resp.status_code, current, target, left_origin)
            logger.debug("%s: following HTTP %s redirect to %s", label, resp.status_code, target)
            left_origin = left_origin or target != self._origin
            if method != "GET" and body_factory is not None:
                data, headers = body_factory()
            url, params, current = target_url, None, target
        raise AssertionError("unreachable")  # pragma: no cover

    def _check_redirect(
        self,
        label: str,
        method: str,
        status: int,
        current: _Origin,
        target: _Origin,
        left_origin: bool,
    ) -> None:
        """Raise GitLabAPIError unless a redirect from `current` to `target` may be followed.

        Args:
            label:       "<METHOD> <path>" used in error messages.
            method:      HTTP method of the request being redirected.
            status:      The redirect's HTTP status.
            current:     Origin of the URL that answered with the redirect.
            target:      Origin of the redirect's Location.
            left_origin: True if an earlier hop already left the configured origin.
        """
        where = f"{_origin_str(current)} -> {_origin_str(target)}"
        if target[0] not in _DEFAULT_PORTS or not target[1]:
            raise GitLabAPIError(f"{label}: refusing unsupported redirect ({where})")
        if current[0] == "https" and target[0] == "http":
            raise GitLabAPIError(
                f"{label}: refusing insecure redirect from https to http ({where})"
            )
        if target == self._origin:
            if left_origin:
                raise GitLabAPIError(
                    f"{label}: refusing redirect back to the GitLab server after leaving it "
                    f"({where})"
                )
        elif method != "GET":
            raise GitLabAPIError(
                f"{label}: refusing to follow a {method} redirect to another server ({where})"
            )
        else:
            self._check_foreign_host(label, target[1])
        if method != "GET" and status not in (307, 308):
            raise GitLabAPIError(
                f"{label}: refusing HTTP {status} redirect that would turn {method} into "
                f"GET and drop the request body ({where})"
            )

    def _check_foreign_host(self, label: str, host: str) -> None:
        """Allow a cross-origin redirect host only if allowlisted and not internal.

        Raises:
            GitLabAPIError: If `host` is not in allowed_redirect_hosts, or it is
                            (or resolves to) a loopback, link-local or
                            unspecified address.
        """
        if host not in self._redirect_hosts:
            raise GitLabAPIError(
                f"{label}: refusing redirect to host '{host}', which is not in "
                f"allowed_redirect_hosts for {self.base_url}. If this is the server's object "
                f'storage (e.g. for export downloads), add "{host}" to that server\'s '
                '"allowed_redirect_hosts" list in migrate.json'
            )
        try:
            addresses = [str(ipaddress.ip_address(host))]  # an IP literal: no DNS lookup
        except ValueError:
            addresses = self._resolver(host)
        bad = sorted({a for a in addresses if _is_internal_address(a)})
        if bad:
            raise GitLabAPIError(
                f"{label}: refusing redirect to host '{host}': it is or resolves to a loopback "
                f"or link-local address ({', '.join(bad)})"
            )

    def _backoff(
        self,
        attempt: int,
        retry_after: Optional[str],
        reason: str,
        status: Optional[int] = None,
    ) -> None:
        """Sleep before the next attempt: Retry-After if usable, else exponential.

        Args:
            attempt:     The attempt that just failed (1-based).
            retry_after: The response's Retry-After header, if any: delay
                         seconds or an HTTP-date. Unparseable values are ignored.
            reason:      Why the attempt failed, for the log line.
            status:      HTTP status of the failed attempt, for the error.

        Raises:
            GitLabAPIError: If the server asks to wait longer than
                            _MAX_RETRY_AFTER seconds.
        """
        delay = min(2**attempt, 60)
        requested = self._retry_after_seconds(retry_after)
        if requested is not None:
            if requested > _MAX_RETRY_AFTER:
                raise GitLabAPIError(
                    f"{reason}: server asked to retry after {requested}s (Retry-After "
                    f"{retry_after!r}), more than the {_MAX_RETRY_AFTER}s gitbit waits; "
                    "try again later",
                    status=status,
                )
            delay = requested
        logger.warning("GitLab API retry %d/%d in %ss (%s)", attempt, _MAX_ATTEMPTS, delay, reason)
        self._sleep(delay)

    def _retry_after_seconds(self, value: Optional[str]) -> Optional[int]:
        """Return the delay a Retry-After value asks for, or None if absent/unparseable.

        Accepts both forms allowed by RFC 9110: delay-seconds and an HTTP-date
        (a date in the past means "now").
        """
        if not value:
            return None
        value = value.strip()
        try:
            # isascii(): str.isdigit() also accepts e.g. '²', which int() rejects.
            if value.isascii() and value.isdigit():
                # A huge number is just "longer than the cap"; never int() it.
                return int(value) if len(value) <= 9 else _MAX_RETRY_AFTER + 1
            when = parsedate_to_datetime(value)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)  # HTTP-dates are always GMT
            return max(0, math.ceil(when.timestamp() - self._clock()))
        except (TypeError, ValueError, OverflowError):
            return None

    def get(self, path: str, params: Optional[dict[str, Any]] = None) -> Any:
        """GET a JSON resource."""
        resp = self._request("GET", path, params=params)
        resp = _required(resp, f"GET {path}")
        return resp.json()

    def get_or_none(self, path: str, params: Optional[dict[str, Any]] = None) -> Any:
        """GET a JSON resource; return None if it does not exist (HTTP 404)."""
        resp = self._request("GET", path, params=params, allow_404=True)
        return None if resp is None else resp.json()

    def paginate(self, path: str, params: Optional[dict[str, Any]] = None) -> Iterator[Any]:
        """Yield every item of a paginated list endpoint (offset pagination).

        Fail-closed whatever the server sends: only a page without an
        X-Next-Page header ends the list. An empty page that announces more,
        an X-Next-Page that does not move forward or is not a plain number of
        at most 9 digits, a body that is not a list, more than max_pages
        pages, or — when the list was read to its end — a count that
        disagrees with X-Total all raise GitLabAPIError (not retried; the
        message names the endpoint path, never a URL or query). A truncated
        list can therefore never make a comparison pass.

        Raises:
            OperationCancelled: Ctrl-C / SIGTERM; checked before every page,
                                so no further page is requested.
        """
        query = dict(params or {}, per_page=100, page=1)
        listed = 0
        total: Optional[int] = None
        for _ in range(self._max_pages):
            page = query["page"]
            cancel.check(f"while listing GET {path} (before page {page})")
            resp = self._request("GET", path, params=query)
            resp = _required(resp, f"GET {path}")
            items = resp.json()
            if not isinstance(items, list):
                raise GitLabAPIError(f"GET {path}: the response is not a list")
            header = resp.headers.get("X-Next-Page", "")
            if header and not (header.isascii() and header.isdigit() and len(header) <= 9):
                raise GitLabAPIError(f"GET {path}: invalid X-Next-Page header on page {page}")
            reported = resp.headers.get("X-Total", "")
            if reported.isascii() and reported.isdigit() and len(reported) <= 12:
                total = int(reported)
            if not items and header:
                raise GitLabAPIError(
                    f"GET {path}: empty page {page} although X-Next-Page announces page {header}"
                )
            listed += len(items)
            yield from items
            if not header:
                if total is not None and listed != total:
                    raise GitLabAPIError(
                        f"GET {path}: {listed} items listed but X-Total says {total}; the "
                        "list changed or was cut short — run it again"
                    )
                return
            if int(header) <= page:
                raise GitLabAPIError(
                    f"GET {path}: X-Next-Page {header} does not move forward from page {page}"
                )
            query["page"] = int(header)
        raise GitLabAPIError(
            f"GET {path}: more than {self._max_pages} pages (api_max_pages); refusing to "
            "page on — raise api_max_pages in migrate.json if the list is really that long"
        )

    def count(self, path: str, params: Optional[dict[str, Any]] = None) -> Optional[int]:
        """Return the number of items of a list endpoint, or None if it does not exist.

        None (HTTP 404) means the list could not be read, never zero items.
        Uses the X-Total header when GitLab provides it; GitLab omits it for
        very large collections, in which case every page is counted. An
        X-Total that is not a plain number of at most 12 ASCII digits (as
        paginate() reads it) raises GitLabAPIError.
        """
        resp = self._request(
            "GET", path, params=dict(params or {}, per_page=1, page=1), allow_404=True
        )
        if resp is None:
            return None
        total = resp.headers.get("X-Total", "")
        if not total:
            return sum(1 for _ in self.paginate(path, params))
        # isascii(): str.isdigit() also accepts e.g. '²', which int() rejects.
        if not (total.isascii() and total.isdigit() and len(total) <= 12):
            raise GitLabAPIError(f"GET {path}: invalid X-Total header (not a plain number)")
        return int(total)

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

    def namespace_projects(self, namespace: dict[str, Any], search: str) -> list[dict[str, Any]]:
        """Projects directly in a namespace (from namespace()) matching `search`.

        GitLab's search is a case-insensitive substring match on the name and
        path; callers compare names themselves. A group's subgroups and
        projects shared with it are left out; a user namespace lists the
        user's own projects.
        """
        params = {"search": search, "simple": "true"}
        if namespace.get("kind") == "user":
            return list(self.paginate(f"/users/{self._id(namespace['path'])}/projects", params))
        params.update(include_subgroups="false", with_shared="false")
        return list(self.paginate(f"/groups/{self._id(namespace['id'])}/projects", params))

    # ------------------------------------------------------------------
    # Export
    # ------------------------------------------------------------------

    def schedule_export(self, project_id: int) -> Optional[float]:
        """Start a new project export (POST /projects/:id/export).

        Returns:
            The server's clock at scheduling time (from the HTTP Date header) as
            a Unix timestamp, or None if the server sent no usable Date header.
            Used to reject a stale archive left over from an earlier export.

        Raises:
            GitLabAPIError: e.g. HTTP 400 "An export is already running or queued
                            for this project..." while an export is queued or
                            running (migrate._schedule_export waits for it).
        """
        resp = self._request("POST", f"/projects/{project_id}/export", ok=(200, 201, 202))
        resp = _required(resp, f"POST /projects/{project_id}/export")
        try:
            return parsedate_to_datetime(resp.headers["Date"]).timestamp()
        except (KeyError, TypeError, ValueError):
            return None

    def export_status(self, project_id: int) -> str:
        """Return export_status (GET /projects/:id/export) for the token's user.

        none, queued, started, finished or regeneration_in_progress
        (docs.gitlab.com/api/project_import_export), or failed (GitLab's
        app/models/project.rb export_status: the export job failed).
        """
        return str(self.get(f"/projects/{project_id}/export")["export_status"])

    def download_export(self, project_id: int, dest: str, *, estimate: Optional[int] = None) -> int:
        """Stream the finished export archive to `dest`; return its size in bytes.

        The download is written to '<dest>.part' and renamed only when the
        byte count matches Content-Length (when the server sends it). Before
        the first byte is written, the free space in `dest`'s folder must be
        at least the archive's size plus _DOWNLOAD_MARGIN: the size is the
        response's Content-Length, or else `estimate` (the caller's guess
        from the project statistics); with neither, nothing is checked (a
        full disk is still caught while writing: ENOSPC, below). The header
        is parsed once (_content_length) for this check and the length
        check; a header that is present but malformed is refused before
        anything is written. The archive holds a whole project, so before
        any request is sent:

          - `dest` must not be a symbolic link,
          - a stale '.part' from an interrupted run is removed only if it is
            a regular file owned by the user (anything else is refused),
          - '.part' is created with O_CREAT|O_EXCL|O_NOFOLLOW, mode 0600, so
            nothing that appears there in between is ever opened.

        rename(2) never follows a link at `dest`, so a link planted during the
        download is replaced, not written through. A failed download removes
        its '.part' file.

        Raises:
            GitLabAPIError:  On HTTP errors, a malformed Content-Length or a
                             truncated download.
            DiskSpaceError:  If the disk is full, or has too little free space
                             for the archive (not retried by migrate).
            UnsafePathError: If `dest` or '<dest>.part' is not safe to write.
            ValueError:      If `estimate` is not None or an int >= 0 (a bug in
                             the caller: it validates server data first).
        """
        if estimate is not None and (
            isinstance(estimate, bool) or not isinstance(estimate, int) or not 0 <= estimate
        ):
            raise ValueError(f"export size estimate must be an int >= 0 or None, not {estimate!r}")
        if estimate is not None and estimate > MAX_SIZE:
            raise ValueError("export size estimate is larger than MAX_SIZE")
        part = dest + ".part"
        if os.path.islink(dest):
            raise UnsafePathError(
                f"Refusing to write the export archive {dest}: it is a symbolic link"
            )
        remove_stale_file(part)
        try:
            fd = open_nofollow(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as e:
            raise UnsafePathError(
                f"Refusing to write {part}: it appeared while gitbit was preparing the download"
            ) from e
        # Any other failure is an UnsafePathError ('Cannot use <path>: ...').
        written = 0
        fh = os.fdopen(fd, "wb")
        try:
            resp = self._request("GET", f"/projects/{project_id}/export/download", stream=True)
            resp = _required(resp, f"GET /projects/{project_id}/export/download")
            try:
                expected = _content_length(resp.headers.get("Content-Length"), dest)
                if expected is not None:
                    _check_free_space(dest, expected, "the size the server sent")
                elif estimate:
                    _check_free_space(dest, estimate, "estimated from the project's size")
                with fh:
                    for chunk in resp.iter_content(chunk_size=_DOWNLOAD_CHUNK):
                        cancel.check("during the export download")
                        fh.write(chunk)
                        written += len(chunk)
            except (OSError, requests.RequestException) as e:
                if isinstance(e, OSError) and e.errno == errno.ENOSPC:
                    # Not a download failure: downloading again cannot help.
                    raise DiskSpaceError(
                        f"No space left on device writing the export archive {dest}; "
                        "free disk space and re-run"
                    ) from e
                where = _origin_str(_origin(resp.url or self.api))
                raise GitLabAPIError(
                    f"Export download failed ({where}): {_network_reason(e)}"
                ) from e
            finally:
                resp.close()
            if expected is not None and expected != written:
                raise GitLabAPIError(
                    f"Export download truncated: got {written} of {expected} bytes"
                )
            os.replace(part, dest)
        except BaseException:
            fh.close()
            with contextlib.suppress(FileNotFoundError):
                os.unlink(part)  # ours: created with O_EXCL above
            raise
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
        name: Optional[str],
        overwrite: bool,
        server_version: Version,
    ) -> dict[str, Any]:
        """Upload an export archive (POST /projects/import); return the new project.

        GitLab 18.7 introduced 'namespace_path' and deprecated 'namespace';
        the parameter matching the destination version is used.

        `name` None sends no name. A project name must be unique in its
        namespace, so GitLab (19.1 and 19.6) refuses an overwrite whose name
        is the existing project's own with HTTP 400 "Project namespace name
        has already been taken". Without a name, GitLab before 19.6 (lab:
        19.1.10) gives the import the archive's project name and its import
        job then fails asynchronously with the same error whenever that is
        the existing project's name; migrate therefore overwrites with a
        unique temporary name (migrate.temporary_name). When an overwrite
        finishes, the project takes the existing project's name.
        """
        ns_field = "namespace_path" if server_version >= Version(18, 7) else "namespace"
        opened: list[Any] = []

        def body() -> tuple[Any, dict[str, str]]:
            raw = open(archive, "rb")
            opened.append(raw)
            fields = [(ns_field, namespace), ("path", path)]
            if name is not None:
                fields.append(("name", name))
            fields.append(("overwrite", "true" if overwrite else "false"))
            encoder = _MultipartBody(
                fields,
                "file",
                os.path.basename(archive),
                _CancellableReader(raw),
                os.fstat(raw.fileno()).st_size,
            )
            return encoder, {"Content-Type": encoder.content_type}

        try:
            resp = self._request("POST", "/projects/import", ok=(200, 201), body_factory=body)
        finally:
            for fh in opened:
                fh.close()
        resp = _required(resp, "POST /projects/import")
        return dict(resp.json())

    def import_status(self, project_id: int) -> dict[str, Any]:
        """Return GET /projects/:id/import (import_status, import_error, failed_relations)."""
        return dict(self.get(f"/projects/{project_id}/import"))

    def delete_project(self, project_id: int) -> None:
        """DELETE /projects/:id (GitLab answers 202 Accepted).

        Per https://docs.gitlab.com/api/projects/#delete-a-project the request
        "Marks a project for deletion": since GitLab 18.0 (also on Free) the
        project is only deleted at the end of the instance's retention period
        and stays visible (marked_for_deletion_on) until then; older CE
        servers delete it at once, in a background job. Callers look the
        project up again to tell which happened. Not retried (not a GET).
        """
        self._request("DELETE", f"/projects/{project_id}", ok=(200, 202, 204))

    def update_project(self, project_id: int, **attributes: str) -> dict[str, Any]:
        """PUT /projects/:id with the given attributes (e.g. name=...); return the project."""
        resp = self._request("PUT", f"/projects/{project_id}", data=attributes)
        resp = _required(resp, f"PUT /projects/{project_id}")
        return dict(resp.json())


def _content_length(value: Optional[str], dest: str) -> Optional[int]:
    """The archive size a Content-Length header gives; None if there is none.

    Absent (None, e.g. a chunked answer) is allowed: nothing can be compared
    then, and check_archive's gzip CRC32 and length check still catches a
    truncated or corrupt archive. Valid: 1 to _LENGTH_DIGITS ASCII digits
    (str.isdigit() alone also accepts e.g. '\u00b2' and Arabic-Indic digits).
    Anything else that is present is refused: a server or proxy sending a
    malformed length is not trusted with the archive.

    Raises:
        GitLabAPIError: For a present but malformed value (a sign, spaces,
                        other characters, or empty); the message never quotes it.
        DiskSpaceError: For an all-ASCII-digit value longer than _LENGTH_DIGITS:
                        more bytes than any disk holds.
    """
    if value is None:
        return None
    if not (value.isascii() and value.isdigit()):
        raise GitLabAPIError(
            "Export download refused: invalid Content-Length from the server (not a plain "
            "number of bytes)"
        )
    if len(value) > _LENGTH_DIGITS:
        raise DiskSpaceError(
            f"Insufficient disk space at {os.path.dirname(dest) or '.'} for the export "
            f"archive: the server sent a size of {len(value)} digits (Content-Length), larger "
            "than any disk. Check the source server's export, then re-run"
        )
    return int(value)


def _check_free_space(dest: str, size: int, source: str) -> None:
    """Raise DiskSpaceError unless `dest`'s folder has `size` + _DOWNLOAD_MARGIN bytes free.

    `source` says where `size` came from, for the message. Sizes are shown
    with fsutil.size_text (decimal MB and GB), as everywhere in gitbit.

    Raises:
        DiskSpaceError: Too little free space, or the free space cannot be read.
        ValueError:     If `size` is negative (never a smaller check).
    """
    if size < 0:
        raise ValueError(f"archive size must not be negative, not {size}")
    folder = os.path.dirname(dest) or "."
    try:
        free = shutil.disk_usage(folder).free
    except OSError as e:
        # A local problem: never reported (and retried) as a download failure.
        raise DiskSpaceError(
            f"Cannot check the free space at {folder} for the export archive "
            f"({type(e).__name__}: {e.strerror or e}); check that folder, then re-run"
        ) from e
    needed = size + _DOWNLOAD_MARGIN
    if free < needed:
        raise DiskSpaceError(
            f"Insufficient disk space at {folder} for the export archive: {size_text(free)} "
            f"free, need {size_text(needed, up=True)} ({source}, plus "
            f"{size_text(_DOWNLOAD_MARGIN)} to spare). Free space there, or set work_dir to a "
            "folder on a larger disk, then re-run"
        )


def client_for(
    server: Any,
    *,
    timeout: int = 600,
    sleep: Callable[[float], None] = cancel.sleep,
    max_pages: int = 10000,
) -> GitLabClient:
    """Build a GitLabClient from a GitLabServerConfig, reading its token.

    The client's retry waits end at Ctrl-C / SIGTERM (cancel.sleep), as do
    those of the clients build_context makes with it for migrate, preflight
    and verify.

    A configured ca_bundle must pass config.trusted_ca_bundle_path(), and the
    client gets its resolved path: requests reads the file again for every
    new connection, so nobody else may be able to change it.

    Raises:
        GitLabAPIError: If the token environment variable is unset or empty,
                        or the ca_bundle is missing or others could change it.
    """
    token = os.environ.get(server.token_env, "")
    if not token:
        raise GitLabAPIError(f"Environment variable '{server.token_env}' is not set or empty")
    ca_bundle = None
    if server.ca_bundle:
        try:
            ca_bundle = trusted_ca_bundle_path(server.ca_bundle)
        except ValueError as e:
            raise GitLabAPIError(f"ca_bundle of {server.url}: {e}") from e
    return GitLabClient(
        server.url,
        token,
        ca_bundle=ca_bundle,
        timeout=timeout,
        sleep=sleep,
        allowed_redirect_hosts=server.allowed_redirect_hosts,
        max_pages=max_pages,
    )
