"""
Authentication helpers for gitbit.

This module handles credential setup for both supported auth methods so that
every other module can stay credential-agnostic — they just call
build_auth_env() and pass the returned environment to git.

Every environment returned by build_auth_env() sets GIT_TERMINAL_PROMPT=0 so
git never blocks waiting for a username or password on a terminal.

Child process environment
-------------------------
git and git-lfs never see gitbit's whole environment. Callers build the base
with child_env(), which copies only these variables from os.environ:

  PATH HOME USER LOGNAME LANG LC_* TZ TMPDIR TERM SSH_AUTH_SOCK XDG_CONFIG_HOME
  http_proxy https_proxy no_proxy all_proxy (and their UPPER-CASE forms)
  GIT_SSH_COMMAND (extended with the options below, as before)

Everything else is dropped — notably other tokens (another server's token_env,
unrelated CI secrets), GIT_SSL_NO_VERIFY, GIT_SSL_CAINFO and askpass helpers.
On top of that:

  - child_env(exclude=...) drops named variables even when allowlisted;
    callers pass every configured token_env, so a token is only ever handed
    to git as GITBIT_GIT_TOKEN for the one remote it belongs to,
  - build_auth_env() removes GIT_SSL_NO_VERIFY, GIT_ASKPASS, SSH_ASKPASS and
    the remote's own token_env from whatever base it is given,
  - build_auth_env() forces http.sslVerify=true through GIT_CONFIG_* entries,
    which take precedence over every git config file (including a mirror's
    own .git/config), so TLS verification cannot be switched off for git or
    git-lfs. http.<remote URL>.sslVerify=true is forced too: git's urlmatch
    would let a URL-scoped sslVerify=false beat the generic key.
  - build_auth_env() sets http.followRedirects=false unless the config's
    git_follow_redirects opts in ("initial", git's default). git-lfs uses its
    own HTTP client, so this does not cover LFS transfers.

Transport allowlist
-------------------
build_auth_env() lets git use only the transports in NETWORK_PROTOCOLS:
https, http and ssh (also git+ssh://, ssh+git:// and scp-like
[user@]host:path). file (local paths and file:// URLs) is added only when
the command's own remote URL is local — a local mirror or test repository
(allowed_protocols()). For an https or ssh remote, file gets no policy at
all, so protocol.allow=never covers it: a url.<base>.insteadOf rule that
rewrites the remote to a local path cannot make git read local
repositories (proven with the TLS guard bypassed). Everything else —
git://, ext:: (runs a command), fd:: and any other remote helper
('<name>::...') — fails with "transport '<name>' not allowed" (git-config(1),
protocol.allow / protocol.<name>.allow). Two layers, both env-scoped:

  - GIT_CONFIG_* entries protocol.allow=never plus protocol.<name>.allow=always
    for each allowed transport. Alone they are not enough: a per-protocol
    key in any config file (protocol.ext.allow=always in ~/.gitconfig)
    beats the generic protocol.allow (proven in tests/test_git_injection.py).
  - GIT_ALLOW_PROTOCOL=https:http:ssh (':file' for a local remote), which
    git documents as "behave as if protocol.allow is set to never, and each
    of the listed protocols has protocol.<name>.allow set to always
    (overriding any existing configuration)". GIT_ALLOW_PROTOCOL is never
    copied from gitbit's own environment (child_env), so it always has this
    value.

http is allowed as a transport: config validation decides where http:// may
be used (never with token auth unless allow_insecure_http), and the
credential helper never answers it.

SSH authentication
------------------
gitbit sets the GIT_SSH_COMMAND environment variable. The options used are:

  -o StrictHostKeyChecking=<auth.effective_host_key_policy>
      'accept-new' (default, also used without an auth block) accepts a host
      key the first time it is seen but rejects changed keys, so automated
      pipelines never hit a "yes/no" prompt. 'yes' accepts only keys already
      in known_hosts; it is the default when known_hosts_file is set.

  -o UserKnownHostsFile=<auth.known_hosts_file>   (only when configured)
      Use this known_hosts file instead of ~/.ssh/known_hosts (shell-quoted).
      The symlink-resolved path is passed, after config.trusted_known_hosts_path()
      checked it (regular file owned by the user or root, not group/world-
      writable, every ancestor directory owned by the user or root and not
      group/world-writable unless sticky). Otherwise AuthError is raised: a
      missing file would silently fall back to trust-on-first-use.

  -o BatchMode=yes
      Disables all interactive prompts. If the key fails, git exits immediately
      instead of asking for a passphrase. Always set, even without a key file.

  -i <key> -o IdentitiesOnly=yes   (only when private_key is configured)
      Use exactly this key. Without IdentitiesOnly, keys loaded in an
      ssh-agent are offered first and could authenticate as a different user.
      <key> is the symlink-resolved path, checked by
      config.trusted_private_key_path(): a regular file whose path ssh will
      not reinterpret (OpenSSH expands %-tokens and ${VAR} in -i values when
      it loads keys). ssh itself refuses keys readable by group or others.

ssh keeps the FIRST value it sees for each option, so gitbit's options are
placed directly after the program name. With a private_key the command is
`ssh <options> -i <key> ...`; without one, an inherited GIT_SSH_COMMAND is
split with shlex, gitbit's options are inserted after its first word (the ssh
program), and the user's remaining arguments follow. An inherited command
that sets one of these options itself is overridden (with a warning). For
an ssh remote the inherited command must start with the ssh program and is
re-quoted, so shell syntax in it (variables, pipes) is not interpreted; for
an https or local remote (ssh is never run) an unusable inherited command is
replaced by plain 'ssh' instead of failing.

HTTPS authentication
--------------------
The token is read from the environment variable named by token_env and is
never placed in a URL or on a command line. build_auth_env() must be given
the remote URL the git command talks to; for an https:// URL the git process
receives:

  GITBIT_GIT_TOKEN=<token>
  GITBIT_GIT_HOST=<host[:port] of the URL, lowercased>
  GIT_CONFIG_COUNT/KEY/VALUE entries that set
      credential.helper=            (reset: ignore helpers from git config files,
                                     including URL-scoped ones)
      credential.https://<host[:port]>.helper=!<inline helper>

git and git-lfs both ask this helper for credentials, so the token never lands
in the mirror's .git/config, in `ps` output, or in git's error messages.
Requires git 2.31+ (GIT_CONFIG_COUNT support).

The token goes only to the remote's own https origin, in two layers:

  1. git consults the helper only for requests matching the scoped key —
     same scheme (https), host and port (git normalises case and default
     ports). A redirect to another host, http://, or another port gets none.
  2. The inline helper itself reads git's request from stdin and prints a
     password only for protocol=https and a host= equal to $GITBIT_GIT_HOST
     (compared case-insensitively); otherwise it prints nothing.

For a URL that is not https:// (http://, ssh, scp-like, local path) no helper
and no token are added, so a token is never sent in cleartext — even when
allow_insecure_http permits an http:// remote. build_auth_env() raises
AuthError when HTTPS auth is given without a URL (fail closed: there is
nothing to scope the helper to).

Credential safety
-----------------
  - shlex.quote() prevents shell injection via unusual key path characters.
    GIT_SSH_COMMAND is a shell string (not a list), so quoting is mandatory.
  - Every token read is registered with redact.register_secret(), so it is
    masked if git or a server ever echoes it back.
  - safe_url() strips credentials before any URL is passed to a logger.
  - No credential value is ever written to disk by this module.
"""

from __future__ import annotations

import logging
import os
import re
import shlex
from pathlib import PurePosixPath
from typing import Iterable, Optional
from urllib.parse import urlparse, urlsplit, urlunparse

from .config import (
    AuthConfig,
    trusted_ca_bundle_path,
    trusted_known_hosts_path,
    trusted_private_key_path,
)
from .exceptions import AuthError
from .redact import register_secret

logger = logging.getLogger(__name__)

# Environment variable that carries the HTTPS token to the credential helper.
TOKEN_ENV_VAR = "GITBIT_GIT_TOKEN"  # nosec B105 # the variable name, not a token

# Variables copied from gitbit's environment into git child processes.
_CHILD_ENV_ALLOWED = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "LANG",
        "TZ",
        "TMPDIR",
        "TERM",
        "SSH_AUTH_SOCK",
        "XDG_CONFIG_HOME",
        "GIT_SSH_COMMAND",
        *(f"{name}_proxy" for name in ("http", "https", "no", "all")),
        *(f"{name}_PROXY" for name in ("HTTP", "HTTPS", "NO", "ALL")),
    }
)
_CHILD_ENV_ALLOWED_PREFIXES = ("LC_",)

# Never passed to git, whatever base environment a caller supplies:
# GIT_SSL_NO_VERIFY disables TLS verification (and beats http.sslVerify);
# askpass programs could answer credential prompts behind gitbit's back.
_CHILD_ENV_DENIED = frozenset({"GIT_SSL_NO_VERIFY", "GIT_ASKPASS", "SSH_ASKPASS"})


def child_env(exclude: Iterable[Optional[str]] = ()) -> dict[str, str]:
    """Return the allowlisted part of os.environ for a git child process.

    See "Child process environment" in the module docstring for the list.
    The result is a fresh dict, so each thread can extend its own copy.

    Args:
        exclude: Variable names to drop even if allowlisted — every configured
                 token_env (None entries are ignored, for convenience).

    Returns:
        A new dict with only the allowlisted variables that are set.
    """
    excluded = {name for name in exclude if name} | _CHILD_ENV_DENIED
    return {
        key: value
        for key, value in os.environ.items()
        if (key in _CHILD_ENV_ALLOWED or key.startswith(_CHILD_ENV_ALLOWED_PREFIXES))
        and key not in excluded
    }


# Environment variable naming the only host[:port] the helper answers for.
HOST_ENV_VAR = "GITBIT_GIT_HOST"

# The git transports gitbit lets git use for any remote (see "Transport
# allowlist" in the module docstring); 'ssh' covers ssh://, git+ssh://,
# ssh+git:// and scp-like remotes. 'file' (local paths and file:// URLs) is
# added only for a remote that is itself local (allowed_protocols()).
NETWORK_PROTOCOLS = ("https", "http", "ssh")

# Inline git credential helper. git runs it via the shell with the action
# ("get", "store" or "erase") as $1 and the request ("key=value" lines ending
# with a blank line) on stdin; only a "get" for https://$GITBIT_GIT_HOST is
# answered. Hostnames are compared lowercased (git passes host= as written).
_CREDENTIAL_HELPER = (
    '!f() { test "$1" = get || exit 0; p=; h=; '
    'while IFS= read -r l; do case "$l" in '
    'protocol=*) p="${l#protocol=}";; host=*) h="${l#host=}";; "") break;; '
    "esac; done; "
    "h=$(printf '%s' \"$h\" | tr '[:upper:]' '[:lower:]'); "
    'test "$p" = https && test -n "$h" && test "$h" = "$GITBIT_GIT_HOST" || exit 0; '
    'echo "username=${GITBIT_GIT_USERNAME}"; '
    'echo "password=${GITBIT_GIT_TOKEN}"; }; f'
)


# ssh options gitbit controls; an inherited GIT_SSH_COMMAND setting them is overridden.
_SSH_ENFORCED_OPTIONS = ("StrictHostKeyChecking", "UserKnownHostsFile", "BatchMode")


def _ssh_options(auth: AuthConfig | None) -> list[str]:
    """Return gitbit's host-key and batch-mode ssh arguments (placed first; see docstring).

    Raises:
        AuthError: If a configured known_hosts_file is missing or untrusted.
    """
    policy = auth.effective_host_key_policy if auth is not None else "accept-new"
    args = ["-o", f"StrictHostKeyChecking={policy}"]
    if auth is not None and auth.known_hosts_file:
        try:
            # The resolved path: ssh then opens exactly the file that was checked.
            known_hosts = trusted_known_hosts_path(auth.known_hosts_file)
        except ValueError as e:
            raise AuthError(str(e)) from e
        args += ["-o", f"UserKnownHostsFile={known_hosts}"]
    return args + ["-o", "BatchMode=yes"]


def _ssh_command(auth: AuthConfig | None, inherited: str | None, url: Optional[str]) -> str:
    """Build GIT_SSH_COMMAND with gitbit's options right after the program name.

    Args:
        auth:      Auth for the remote, or None.
        inherited: The GIT_SSH_COMMAND from the base environment, if any.
                   Ignored when auth has a private_key.
        url:       The remote URL. The inherited command is only validated for
                   an ssh remote (or an unknown one, url=None); for https or
                   local remotes ssh is never run, so an unusable inherited
                   command is replaced by plain 'ssh' instead of failing.

    Returns:
        A shell-quoted command string (git runs GIT_SSH_COMMAND via the shell).

    Raises:
        AuthError: If, for an ssh remote, the inherited command cannot be
                   parsed or does not start with ssh; or a configured
                   private_key / known_hosts_file is missing or untrusted.
    """
    options = _ssh_options(auth)
    if auth is not None and auth.type == "ssh" and auth.private_key:
        try:
            # The resolved path, which ssh will not expand (see the docstring).
            key = trusted_private_key_path(auth.private_key)
        except ValueError as e:
            raise AuthError(str(e)) from e
        return shlex.join(["ssh", *options, "-i", key, "-o", "IdentitiesOnly=yes"])
    try:
        program, user_args = _inherited_ssh(inherited)
    except AuthError:
        if url is None or _is_ssh_remote(url):
            raise
        logger.debug("Ignoring unusable GIT_SSH_COMMAND for non-ssh remote %s", safe_url(url))
        program, user_args = "ssh", []
    overridden = sorted(_ssh_option_names(user_args) & {o.lower() for o in _SSH_ENFORCED_OPTIONS})
    if overridden:
        names = ", ".join(o for o in _SSH_ENFORCED_OPTIONS if o.lower() in overridden)
        logger.warning(
            "GIT_SSH_COMMAND sets %s; gitbit's value takes precedence (it is passed first)", names
        )
    return shlex.join([program, *options, *user_args])


def _inherited_ssh(inherited: str | None) -> tuple[str, list[str]]:
    """Split an inherited GIT_SSH_COMMAND into (ssh program, its arguments).

    Raises:
        AuthError: If it cannot be parsed or its first word is not ssh.
    """
    try:
        words = shlex.split(inherited or "")
    except ValueError as e:
        raise AuthError(f"Cannot parse GIT_SSH_COMMAND from the environment: {e}") from e
    program, user_args = (words[0], words[1:]) if words else ("ssh", [])
    if "\\" in program or PurePosixPath(program).name not in ("ssh", "ssh.exe"):
        # gitbit's -o options are inserted after the first word; for a wrapper
        # (sshpass, env, a script) they would not reach ssh at all. On POSIX a
        # backslash is part of a file name ('evil\\ssh' is not ssh), so it is
        # never accepted.
        raise AuthError(
            f"GIT_SSH_COMMAND from the environment must start with the ssh program "
            f"(found {program!r}); gitbit passes its host-key options to that program"
        )
    return program, user_args


# scp-like git remote: [user@]host:path, with no slash before the colon.
_SCP_LIKE_RE = re.compile(r"^(?:[^@/]+@)?[^/:]+:")

# A URL: a valid scheme directly followed by '://' (as git's is_url()).
_URL_SCHEME_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*)://")


def _is_ssh_remote(url: str) -> bool:
    """True for ssh://, git+ssh://, ssh+git:// and scp-like ([user@]host:path) remotes."""
    if "://" in url:
        return urlsplit(url).scheme.lower() in ("ssh", "git+ssh", "ssh+git")
    return bool(_SCP_LIKE_RE.match(url))


def _ssh_option_names(args: list[str]) -> set[str]:
    """Return the lowercased names of every `-o Name=value` / `-oName value` in ssh args."""
    names = set()
    for i, arg in enumerate(args):
        if arg == "-o" and i + 1 < len(args):
            value = args[i + 1]
        elif arg.startswith("-o") and len(arg) > 2:
            value = arg[2:]
        else:
            continue
        names.add(re.split(r"[=\s]", value.strip(), maxsplit=1)[0].lower())
    return names


def read_token(auth: AuthConfig) -> str:
    """Read the HTTPS token named by auth.token_env and register it as a secret.

    Args:
        auth: An HTTPS AuthConfig.

    Returns:
        The token value.

    Raises:
        AuthError: If token_env is not configured, or the environment variable
                   it names is unset or empty.
    """
    if auth.token_env is None:
        raise AuthError("https auth requires token_env to be set")
    token = os.environ.get(auth.token_env)
    if not token:
        raise AuthError(f"Environment variable '{auth.token_env}' is not set or empty")
    register_secret(token)
    return token


def redirect_policy(follow_redirects: bool) -> str:
    """gitbit's http.followRedirects value: 'initial' (git's default) if opted in, else 'false'."""
    return "initial" if follow_redirects else "false"


def forced_git_config(env: dict[str, str], key: str) -> Optional[str]:
    """Return the last GIT_CONFIG_* value forced for `key` in env, or None.

    Section and variable names are compared case-insensitively, as git does;
    meant for keys without a subsection (e.g. 'http.followRedirects').
    """
    try:
        count = int(env.get("GIT_CONFIG_COUNT", "0"))
    except ValueError:
        count = 0
    value = None
    for i in range(count):
        if env.get(f"GIT_CONFIG_KEY_{i}", "").lower() == key.lower():
            value = env.get(f"GIT_CONFIG_VALUE_{i}")
    return value


def add_git_config(env: dict[str, str], key: str, value: str) -> None:
    """Append one GIT_CONFIG_KEY_n/VALUE_n pair, preserving any existing entries."""
    try:
        count = int(env.get("GIT_CONFIG_COUNT", "0"))
    except ValueError:
        count = 0
    env[f"GIT_CONFIG_KEY_{count}"] = key
    env[f"GIT_CONFIG_VALUE_{count}"] = value
    env["GIT_CONFIG_COUNT"] = str(count + 1)


def build_auth_env(
    auth: AuthConfig | None,
    base_env: dict[str, str],
    url: Optional[str] = None,
    *,
    follow_redirects: bool = False,
) -> dict[str, str]:
    """Build the subprocess environment dictionary for a git command.

    Args:
        auth:     Authentication configuration for the remote this git command
                  talks to, or None to use ambient credentials (SSH agent,
                  default keys).
        base_env: The base environment to copy and augment. Should be
                  child_env() called by the calling thread, so each thread
                  gets its own allowlisted copy.
        url:      The remote URL the git command talks to. Required for HTTPS
                  auth: the credential helper is scoped to its origin, and no
                  token is added unless it is an https:// URL.
        follow_redirects: Let git follow HTTP redirects ("initial", git's own
                  default). False (default) sets http.followRedirects=false.

    Returns:
        A new dict based on base_env with GIT_TERMINAL_PROMPT=0, SSH batch
        options and http.sslVerify=true always set, the denied variables and
        the remote's own token_env removed, plus the key file (SSH) or the
        credential helper and token (HTTPS) when configured.

    Raises:
        AuthError: For HTTPS auth whose token variable is missing or empty, a
                   configured known_hosts_file or ca_bundle that is missing or untrusted,
                   or an inherited GIT_SSH_COMMAND that cannot be parsed.
    """
    env = {key: value for key, value in base_env.items() if key not in _CHILD_ENV_DENIED}
    if auth is not None and auth.token_env:
        # The token reaches git only as GITBIT_GIT_TOKEN (below), never under
        # its own name — even if that name happens to be allowlisted.
        env.pop(auth.token_env, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    # Command-scope config beats every config file, so a mirror's (or the
    # user's) http.sslVerify=false can never turn TLS verification off.
    add_git_config(env, "http.sslVerify", "true")
    # git's urlmatch prefers the most specific http.<url>.* key, so a
    # URL-scoped value would beat a generic key. git matches the remote URL
    # with '/' appended and strips one trailing '/' from keys, so
    # '<remote>//' is the most specific key that can match; among equally
    # specific keys the command-scope one is read last. Variants not covered
    # here are caught by git_ops.ensure_tls_verification before any network
    # operation.
    scopes = (
        [url, f"{url.rstrip('/')}//"]
        if url is not None and urlsplit(url).scheme.lower() in ("http", "https")
        else []
    )
    for scope in scopes:
        add_git_config(env, f"http.{scope}.sslVerify", "true")
    # By default a server (or proxy) cannot silently send the mirror to other
    # content via an HTTP redirect; the scoped helper already protects the token.
    # Forced for the URL's own scopes too: a planted http.<url>//.followRedirects
    # would otherwise beat the generic key.
    redirects = redirect_policy(follow_redirects)
    add_git_config(env, "http.followRedirects", redirects)
    for scope in scopes:
        add_git_config(env, f"http.{scope}.followRedirects", redirects)
    _allow_protocols(env, url)

    # Quoting (shlex.join) is required because git interprets GIT_SSH_COMMAND
    # as a shell string: a key path with spaces or metacharacters would
    # otherwise break the command. A user-provided command is kept, but it
    # can never prompt or override the host-key options.
    env["GIT_SSH_COMMAND"] = _ssh_command(auth, env.get("GIT_SSH_COMMAND"), url)

    if auth is not None and auth.ca_bundle:
        # Honoured by both git and git-lfs. The resolved path of a file nobody
        # else can change: git reads it again for every connection.
        try:
            env["GIT_SSL_CAINFO"] = trusted_ca_bundle_path(auth.ca_bundle)
        except ValueError as e:
            raise AuthError(str(e)) from e

    if auth is not None and auth.type == "https":
        if url is None:
            raise AuthError(
                "https auth needs the remote URL to scope its credential helper "
                "(internal error: build_auth_env called without url)"
            )
        host = _https_host(url)
        if host is None:
            # http://, ssh, scp-like or a local path: nothing may receive the token.
            logger.debug("No HTTPS credentials for non-https remote %s", safe_url(url))
            return env
        env[TOKEN_ENV_VAR] = read_token(auth)
        env["GITBIT_GIT_USERNAME"] = auth.username
        env[HOST_ENV_VAR] = host.lower()
        # An empty helper value clears every helper configured in git config
        # files (URL-scoped ones too), so only the token from this run is used.
        add_git_config(env, "credential.helper", "")
        add_git_config(env, f"credential.https://{host}.helper", _CREDENTIAL_HELPER)
    return env


def _is_local_remote(url: str) -> bool:
    """True for a file:// URL or a local path — what git's 'file' transport serves.

    git-config(1), protocol.<name>.allow: "file: any local file-based path
    (including file:// URLs, or local paths)". Anything with a scheme other
    than file://, and scp-like [user@]host:path (ssh), is not local.

    Like git (transport.c is_url / url_is_local_not_ssh), a URL needs a valid
    scheme right before '://': '/srv/a://b' is a path, not a URL.
    """
    scheme = _URL_SCHEME_RE.match(url)
    if scheme is not None:
        return scheme.group(1).lower() == "file"
    return not _SCP_LIKE_RE.match(url)


def allowed_protocols(url: Optional[str]) -> tuple[str, ...]:
    """The transports git may use for a command talking to `url`.

    NETWORK_PROTOCOLS, plus 'file' only when `url` itself is local (a local
    mirror or test repository). For an https or ssh remote 'file' gets no
    policy at all, so protocol.allow=never applies: a rewrite of that remote
    to a local path (url.<base>.insteadOf) cannot read local repositories.
    """
    if url is not None and _is_local_remote(url):
        return (*NETWORK_PROTOCOLS, "file")
    return NETWORK_PROTOCOLS


def _allow_protocols(env: dict[str, str], url: Optional[str]) -> None:
    """Restrict git to allowed_protocols(url) (see "Transport allowlist" in the module docstring).

    git-config(1): protocol.allow is the default policy "for all protocols
    which don't explicitly have a policy (protocol.<name>.allow)"; 'always'
    and 'never' are unconditional ('user' would depend on
    GIT_PROTOCOL_FROM_USER, so it is never used). git(1), GIT_ALLOW_PROTOCOL:
    "behave as if protocol.allow is set to never, and each of the listed
    protocols has protocol.<name>.allow set to always (overriding any
    existing configuration)".
    """
    protocols = allowed_protocols(url)
    add_git_config(env, "protocol.allow", "never")
    for name in protocols:
        add_git_config(env, f"protocol.{name}.allow", "always")
    # A per-protocol key in any config file (protocol.ext.allow=always) beats
    # the generic protocol.allow above; GIT_ALLOW_PROTOCOL overrides all of it.
    env["GIT_ALLOW_PROTOCOL"] = ":".join(protocols)


def _https_host(url: str) -> Optional[str]:
    """Return host[:port] exactly as written in an https:// URL, else None.

    git passes the same text as host= to credential helpers, and matches the
    credential.<url>.helper key case-insensitively with default ports
    normalised, so the URL's own spelling is used for both.
    """
    parts = urlsplit(url)
    if parts.scheme.lower() != "https" or not parts.hostname:
        return None
    return parts.netloc.rpartition("@")[2]


def safe_url(url: str) -> str:
    """Strip credentials from a URL so it is safe to include in log messages.

    gitbit never embeds tokens in URLs itself, but a user-supplied URL may
    contain credentials. This function removes the username and password from
    the netloc while preserving the host, port, path, and query.

    Example:
        Input:  https://oauth2:ghp_secret@github.com:443/org/repo.git
        Output: https://github.com:443/org/repo.git

    Args:
        url: Any URL string, with or without embedded credentials.

    Returns:
        The URL with username and password removed from the netloc.
        Returns url unchanged if no credentials are present, avoiding
        unnecessary parsing overhead on plain URLs.
    """
    parsed = urlparse(url)
    if parsed.password or parsed.username:
        # Rebuild the netloc as bare host[:port] with no credentials.
        host = parsed.hostname or ""
        if parsed.port:
            host = f"{host}:{parsed.port}"
        return urlunparse(parsed._replace(netloc=host))
    return url
