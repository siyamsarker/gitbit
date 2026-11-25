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
from gitbit.config import AuthConfig
from gitbit.exceptions import (
    GitMirrorError,
    GitUrlRewriteError,
    TLSTrustOverrideError,
    TLSVerificationDisabledError,
)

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


def _plant(where: str, mirror: Path, lines: list[tuple[str, str]]) -> None:
    """Write git config keys into the test HOME's .gitconfig or the mirror's config."""
    for key, value in lines:
        cmd = ["git", "config", "--add", key, value]
        if where == "home":
            cmd.insert(2, "--global")
            subprocess.run(cmd, check=True, env=dict(child_env()))
        else:
            subprocess.run(cmd, cwd=mirror, check=True)


def _gitbit_env(u: str, lfs: bool) -> dict[str, str]:
    return build_auth_env(None, child_env(), url=u)


def _run_all(ops: dict, expected: type, guarded: set[str]) -> None:
    """Each op must fail; those in `guarded` with the guard's own error type."""
    for name, run in ops.items():
        with pytest.raises(GitMirrorError) as exc:
            run()
        if name in guarded:
            assert isinstance(exc.value, expected), (name, exc.value)


_ALL = {"clone", "ls_remote", "fetch", "push", "lfs_fetch", "lfs_push"}
_IN_MIRROR = {"fetch", "push", "lfs_fetch", "lfs_push"}  # read the mirror's own config


@pytest.mark.parametrize("where", ["home", "repo"])
@pytest.mark.parametrize("rule", ["insteadOf", "pushInsteadOf"])
def test_url_rewrite_rules_never_reach_a_server(
    tmp_path: Path, https_server: tuple[int, list], single_attempt: None, rule: str, where: str
) -> None:
    """N2: url.<base>.(push)insteadOf would send gitbit to another URL (here: unverified TLS)."""
    port, hits = https_server
    url = f"https://localhost:{port}/g/p.git"
    mirror = _lfs_mirror(tmp_path, url)
    _plant(
        where,
        mirror,
        [
            (f"url.https://127.0.0.1:{port}/g/.{rule}", f"https://localhost:{port}/g/"),
            (f"http.https://127.0.0.1:{port}.sslVerify", "false"),
        ],
    )
    if rule == "insteadOf" and where == "home":
        # The threat: plain git follows the rule and talks over unverified TLS.
        subprocess.run(["git", "ls-remote", url], env=_gitbit_env(url, False), capture_output=True)
        assert hits
        hits.clear()
    scope = _ALL if where == "home" else _IN_MIRROR
    guarded = scope if rule == "insteadOf" else scope & {"push", "lfs_push"}
    _run_all(_operations(url, mirror, tmp_path, _gitbit_env), GitUrlRewriteError, guarded)
    assert hits == []


@pytest.mark.parametrize("where", ["home", "repo"])
def test_planted_trust_anchor_refused(
    tmp_path: Path, https_server: tuple[int, list], single_attempt: None, where: str
) -> None:
    """T1: a planted http.sslCAInfo (an attacker CA) makes "verified" TLS meaningless."""
    port, hits = https_server
    url = f"https://localhost:{port}/g/p.git"
    mirror = _lfs_mirror(tmp_path, url)
    _plant(
        where, mirror, [(f"http.https://localhost:{port}.sslCAInfo", str(tmp_path / "cert.pem"))]
    )
    # The threat: git trusts the planted CA and really talks to the server.
    subprocess.run(
        ["git", "ls-remote", url], cwd=mirror, env=_gitbit_env(url, False), capture_output=True
    )
    assert hits
    hits.clear()
    guarded = _ALL if where == "home" else _IN_MIRROR
    _run_all(_operations(url, mirror, tmp_path, _gitbit_env), TLSTrustOverrideError, guarded)
    assert hits == []


@pytest.mark.parametrize(
    "key, value",
    [
        ("sslCAInfo", "/tmp/evil-ca.pem"),
        ("sslCAPath", "/tmp/evil-ca-dir"),
        ("sslCert", "/tmp/client.pem"),
        ("sslKey", "/tmp/client.key"),
        ("sslBackend", "openssl"),
        ("sslCertPasswordProtected", "true"),
        ("proxySSLCAInfo", "/tmp/evil-proxy-ca.pem"),
    ],
)
@pytest.mark.parametrize(
    "scope", ["", "https://gitlab.example.com.", "https://gitlab.example.com/g/p.git//."]
)
def test_every_trust_key_is_refused(tmp_path: Path, key: str, value: str, scope: str) -> None:
    url = "https://gitlab.example.com/g/p.git"
    _plant("home", tmp_path, [(f"http.{scope}{key}", value)])
    with pytest.raises(TLSTrustOverrideError, match=key.lower()):
        git_ops.ensure_tls_verification(url, env=_gitbit_env(url, False))
    if "/g/p.git" not in scope:  # LFS endpoints fall under generic and host-level keys
        with pytest.raises(TLSTrustOverrideError):
            git_ops._ensure_lfs_tls(
                url, git_ops.lfs_env(_gitbit_env(url, True), url), str(tmp_path)
            )


def test_configured_ca_bundle_is_allowed(
    tmp_path: Path, https_server: tuple[int, list], single_attempt: None, monkeypatch
) -> None:
    """gitbit's own ca_bundle reaches git as GIT_SSL_CAINFO (environment), not config."""
    port, hits = https_server
    url = f"https://localhost:{port}/g/p.git"
    monkeypatch.setenv("T", "glpat-ca-bundle")
    auth = AuthConfig(type="https", token_env="T", ca_bundle=str(tmp_path / "cert.pem"))
    env = build_auth_env(auth, child_env(exclude=["T"]), url=url)
    git_ops.ensure_tls_verification(url, env=env)
    with pytest.raises(GitMirrorError) as exc:
        git_ops.ls_remote(url, env=env, timeout=30)
    assert not isinstance(exc.value, TLSTrustOverrideError)
    assert hits  # TLS verified against the configured CA; the server was reached


def test_clone_guard_ignores_the_repository_gitbit_runs_in(
    tmp_path: Path, https_server: tuple[int, list], single_attempt: None, monkeypatch
) -> None:
    """M1: `git clone` ignores the current directory's repo config; so does its guard."""
    port, hits = https_server
    url = f"https://localhost:{port}/g/p.git"
    here = tmp_path / "workdir"
    subprocess.run(["git", "init", "-q", str(here)], check=True)
    subprocess.run(
        ["git", "config", f"http.https://localhost:{port}.sslCAInfo", "/tmp/evil-ca.pem"],
        cwd=here,
        check=True,
    )
    monkeypatch.chdir(here)
    with pytest.raises(GitMirrorError) as exc:
        git_ops.clone_mirror(
            url, str(tmp_path / "c1"), env=_gitbit_env(url, False), timeout=30, dry_run=False
        )
    assert not isinstance(exc.value, TLSTrustOverrideError)  # the clone itself ran
    assert "certificate" in str(exc.value).lower()
    # ls-remote does read the current repository's config, so its guard refuses.
    with pytest.raises(TLSTrustOverrideError):
        git_ops.ls_remote(url, env=_gitbit_env(url, False), timeout=30)
    # HOME config still applies to clone.
    _plant("home", tmp_path, [(f"http.https://localhost:{port}.sslCAInfo", "/tmp/evil-ca.pem")])
    with pytest.raises(TLSTrustOverrideError):
        git_ops.clone_mirror(
            url, str(tmp_path / "c2"), env=_gitbit_env(url, False), timeout=30, dry_run=False
        )
    assert hits == []


@pytest.mark.parametrize("condition", ["gitdir", "hasconfig"])
def test_clone_sees_conditional_includes_of_the_new_repository(
    tmp_path: Path, https_server: tuple[int, list], single_attempt: None, condition: str
) -> None:
    """N3: includeIf gitdir:/hasconfig: apply to the repository clone creates."""
    port, hits = https_server
    url = f"https://localhost:{port}/g/p.git"
    mirrors = tmp_path / "mirrors"
    mirrors.mkdir()
    evil = tmp_path / "evil.cfg"
    evil.write_text(f"[http]\n\tsslCAInfo = {tmp_path / 'cert.pem'}\n")
    cond = f"gitdir:{mirrors}/" if condition == "gitdir" else f"hasconfig:remote.*.url:{url}"
    (Path(os.environ["HOME"]) / ".gitconfig").write_text(f'[includeIf "{cond}"]\n\tpath = {evil}\n')
    with pytest.raises(TLSTrustOverrideError, match="sslcainfo"):
        git_ops.clone_mirror(
            url, str(mirrors / "r"), env=_gitbit_env(url, False), timeout=30, dry_run=False
        )
    assert hits == []
    assert not (mirrors / "r").exists() and not (mirrors / ".partial" / "r").exists()


def test_pushinsteadof_base_with_space_is_parsed_correctly(tmp_path: Path) -> None:
    """A1: records are read with -z, so a base containing a space keeps its prefix."""
    url = "https://gitlab.example.com/g/p.git"
    _plant(
        "home",
        tmp_path,
        [("url.https://evil example/.pushInsteadOf", "https://gitlab.example.com/")],
    )
    git_ops.ensure_tls_verification(url, env=_gitbit_env(url, False))  # fetch: unaffected
    with pytest.raises(GitUrlRewriteError, match="https://gitlab.example.com/"):
        git_ops.ensure_tls_verification(url, env=_gitbit_env(url, False), push=True)


@pytest.mark.parametrize("where", ["home", "repo"])
@pytest.mark.parametrize(
    "key, value, allowed",
    [
        ("http.extraHeader", "Authorization: Bearer stolen", False),
        ("http.cookieFile", "/tmp/cookies", False),
        ("http.sslVersion", "tlsv1.0", False),
        ("http.sslCipherList", "NULL", False),
        ("http.curloptResolve", "gitlab.example.com:443:127.0.0.1", False),
        ("http.emptyAuth", "true", False),
        # http.followRedirects: gitbit forces it for the URL's scopes, so this
        # host-scoped key has no effect (test_auth.TestGitRedirects, FU1).
        ("http.followRedirects", "true", True),
        ("http.proxy", "http://proxy.example.com:3128", True),
        ("http.proxyAuthMethod", "basic", True),
        ("http.lowSpeedLimit", "1000", True),
        ("http.postBuffer", "524288000", True),
        ("http.version", "HTTP/1.1", True),
    ],
)
def test_http_key_allowlist_real_git(
    tmp_path: Path, where: str, key: str, value: str, allowed: bool
) -> None:
    """A2: only allowlisted http.* keys may apply to a remote URL."""
    url = "https://gitlab.example.com/g/p.git"
    repo = tmp_path / "m.git"
    subprocess.run(["git", "init", "-q", "--bare", str(repo)], check=True)
    _plant(where, repo, [(f"http.https://gitlab.example.com.{key.split('.', 1)[1]}", value)])
    check = lambda: git_ops.ensure_tls_verification(  # noqa: E731
        url, env=_gitbit_env(url, False), cwd=str(repo)
    )
    if allowed:
        check()
    else:
        with pytest.raises(TLSTrustOverrideError, match=key.lower()):
            check()


def test_api_certificate_error_fails_fast_and_names_ca_bundle(
    https_server: tuple[int, list], tmp_path: Path
) -> None:
    """Lab: a GitLab API call to a server whose certificate is not trusted was
    retried 6 times with backoff (about 62 s). It fails at once now, with a
    message naming the server and the 'ca_bundle' setting."""
    import time

    from gitbit.exceptions import GitLabAPIError
    from gitbit.gitlab_api import GitLabClient

    port, hits = https_server
    sleeps: list = []
    client = GitLabClient(f"https://127.0.0.1:{port}", "glpat-tls-test", sleep=sleeps.append)
    start = time.perf_counter()
    with pytest.raises(GitLabAPIError) as exc:
        client.version()
    assert time.perf_counter() - start < 5
    assert sleeps == [] and hits == []  # one attempt; the handshake failed
    message = str(exc.value)
    assert "TLS certificate verification failed" in message
    assert f"https://127.0.0.1:{port}" in message and "ca_bundle" in message
