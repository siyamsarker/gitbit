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
    git-lfs.

SSH authentication
------------------
gitbit sets the GIT_SSH_COMMAND environment variable. The options used are:

  -i <key> -o IdentitiesOnly=yes   (only when private_key is configured)
      Use exactly this key. Without IdentitiesOnly, keys loaded in an
      ssh-agent are offered first and could authenticate as a different user.

  -o StrictHostKeyChecking=<auth.ssh_host_key_policy>
      'accept-new' (default, also used without an auth block) accepts a host
      key the first time it is seen but rejects changed keys, so automated
      pipelines never hit a "yes/no" prompt. 'yes' accepts only keys already
      in known_hosts — the strict choice for a pre-seeded known_hosts_file.

  -o UserKnownHostsFile=<auth.known_hosts_file>   (only when configured)
      Use this known_hosts file instead of ~/.ssh/known_hosts (shell-quoted).

  -o BatchMode=yes
      Disables all interactive prompts. If the key fails, git exits immediately
      instead of asking for a passphrase. Always set, even without a key file.

HTTPS authentication
--------------------
The token is read from the environment variable named by token_env and is
never placed in a URL or on a command line. Instead, the git process receives:

  GITBIT_GIT_TOKEN=<token>
  GIT_CONFIG_COUNT/KEY/VALUE entries that set
      credential.helper=            (reset: ignore helpers from git config files)
      credential.helper=!<inline helper that prints username and $GITBIT_GIT_TOKEN>

git and git-lfs both ask this helper for credentials, so the token never lands
in the mirror's .git/config, in `ps` output, or in git's error messages.
Requires git 2.31+ (GIT_CONFIG_COUNT support).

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

import os
import shlex
from typing import Iterable, Optional
from urllib.parse import urlparse, urlunparse

from .config import AuthConfig
from .exceptions import AuthError
from .redact import register_secret

# Environment variable that carries the HTTPS token to the credential helper.
TOKEN_ENV_VAR = "GITBIT_GIT_TOKEN"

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


# Inline git credential helper. git runs it via the shell with the action
# ("get", "store" or "erase") as $1; only "get" should answer.
_CREDENTIAL_HELPER = (
    '!f() { test "$1" = get || exit 0; '
    'echo "username=${GITBIT_GIT_USERNAME}"; '
    'echo "password=${GITBIT_GIT_TOKEN}"; }; f'
)


def _ssh_options(auth: AuthConfig | None) -> str:
    """Return the host-key and batch-mode options appended to every ssh command."""
    policy = auth.ssh_host_key_policy if auth is not None else "accept-new"
    opts = f"-o StrictHostKeyChecking={policy}"
    if auth is not None and auth.known_hosts_file:
        opts += f" -o UserKnownHostsFile={shlex.quote(auth.known_hosts_file)}"
    return f"{opts} -o BatchMode=yes"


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


def _add_git_config(env: dict[str, str], key: str, value: str) -> None:
    """Append one GIT_CONFIG_KEY_n/VALUE_n pair, preserving any existing entries."""
    try:
        count = int(env.get("GIT_CONFIG_COUNT", "0"))
    except ValueError:
        count = 0
    env[f"GIT_CONFIG_KEY_{count}"] = key
    env[f"GIT_CONFIG_VALUE_{count}"] = value
    env["GIT_CONFIG_COUNT"] = str(count + 1)


def build_auth_env(auth: AuthConfig | None, base_env: dict[str, str]) -> dict[str, str]:
    """Build the subprocess environment dictionary for a git command.

    Args:
        auth:     Authentication configuration for the remote this git command
                  talks to, or None to use ambient credentials (SSH agent,
                  default keys).
        base_env: The base environment to copy and augment. Should be
                  child_env() called by the calling thread, so each thread
                  gets its own allowlisted copy.

    Returns:
        A new dict based on base_env with GIT_TERMINAL_PROMPT=0, SSH batch
        options and http.sslVerify=true always set, the denied variables and
        the remote's own token_env removed, plus the key file (SSH) or the
        credential helper and token (HTTPS) when configured.

    Raises:
        AuthError: For HTTPS auth whose token variable is missing or empty.
    """
    env = {key: value for key, value in base_env.items() if key not in _CHILD_ENV_DENIED}
    if auth is not None and auth.token_env:
        # The token reaches git only as GITBIT_GIT_TOKEN (below), never under
        # its own name — even if that name happens to be allowlisted.
        env.pop(auth.token_env, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    # Command-scope config beats every config file, so a mirror's (or the
    # user's) http.sslVerify=false can never turn TLS verification off.
    _add_git_config(env, "http.sslVerify", "true")

    if auth is not None and auth.type == "ssh" and auth.private_key:
        # shlex.quote() is required here because GIT_SSH_COMMAND is
        # interpreted as a shell string by git. A key path containing spaces
        # or special characters would otherwise break the command.
        env["GIT_SSH_COMMAND"] = (
            f"ssh -i {shlex.quote(auth.private_key)} -o IdentitiesOnly=yes {_ssh_options(auth)}"
        )
    else:
        # Keep any user-provided ssh command but never allow it to prompt.
        env["GIT_SSH_COMMAND"] = f"{env.get('GIT_SSH_COMMAND', 'ssh')} {_ssh_options(auth)}"

    if auth is not None and auth.ca_bundle:
        # Honoured by both git and git-lfs.
        env["GIT_SSL_CAINFO"] = auth.ca_bundle

    if auth is not None and auth.type == "https":
        env[TOKEN_ENV_VAR] = read_token(auth)
        env["GITBIT_GIT_USERNAME"] = auth.username
        # An empty helper value clears helpers configured in system/global git
        # config, so only the token from this run is ever used.
        _add_git_config(env, "credential.helper", "")
        _add_git_config(env, "credential.helper", _CREDENTIAL_HELPER)
    return env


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
