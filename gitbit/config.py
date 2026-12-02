"""
Configuration models and JSON loader for gitbit.

This module owns the entire configuration schema. It uses Pydantic v2 models
for two reasons: automatic type coercion (e.g. strings to ints) and structured
error messages that tell the user exactly which field is wrong and why.

Config file structure (repos.json):
------------------------------------
    {
      "global": {           <- optional; all fields have defaults
        "parallel":    4,
        "timeout":     3600,
        "verbose":     false,
        "mirrors_dir": "~/.gitbit/mirrors"
      },
      "repos": [            <- required; may be empty []
        {
          "name":   "ProjectA",
          "source": "git@github.com:org/ProjectA.git",
          "dest":   "git@backup.example.com:mirrors/ProjectA.git",
          "auth":   { "type": "ssh", "private_key": "~/.ssh/id_deploy" },
          "lfs":    true
        }
      ]
    }

Loading vs. validation
-----------------------
load_config()     — Parses JSON and validates schema structure. Fast, offline.
                    Raises ConfigError on any structural problem, including
                    an unknown (e.g. misspelt) key and a source/dest URL
                    with embedded credentials. Messages
                    are built by format_validation_error(): field location
                    and reason only, never the offending value (pydantic's
                    own text would echo it, and with it a token).

validate_config() — Performs semantic checks that schema validation cannot do:
                    env var existence, SSH key file presence, duplicate names.
                    Returns a list of ValidationIssue rather than raising, so
                    all findings can be displayed at once (used by `gitbit validate`).

Path expansion
--------------
Both AuthConfig.private_key and GlobalConfig.mirrors_dir apply os.expanduser()
and os.expandvars() via Pydantic field validators, so paths like
'~/keys/id_rsa' and '$HOME/mirrors' work transparently. The data directories
(GlobalConfig.mirrors_dir, MigrationGlobal.work_dir) are then canonicalised
once with fsutil.resolve_trusted(): only trusted symbolic links are followed
(an untrusted one raises UnsafePathError while loading), and the resolved,
link-free path is what every later check and git command uses.
is_gitbit_owned() tells whether such a directory lies in ~/.gitbit.
"""

from __future__ import annotations

import json
import os
import re
import stat
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal, Optional
from urllib.parse import urlparse

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from .exceptions import ConfigError
from .fsutil import resolve_trusted
from .redact import clean

# Bounds of the numeric settings, shared with the CLI options that override them
# (cli._parallel_option, _migrate_parallel_option, _timeout_option).
MAX_PARALLEL = 32  # repos.json "parallel"
MAX_MIGRATE_PARALLEL = 8  # migrate.json "parallel"
MIN_TIMEOUT = 10  # "timeout" (seconds), both files
# Default "timeout" (seconds) of both files and of `gitbit sync`. A timeout is
# retried once, so a large but healthy clone must fit in it (300 s did not).
DEFAULT_TIMEOUT = 3600

# GitLab-internal ref namespaces that GitLab (Gitaly) manages itself and rejects
# on push with "deny updating a hidden ref". They are fetched from the source
# but never pushed, and never pruned on the destination.
DEFAULT_EXCLUDED_REFS: tuple[str, ...] = (
    "refs/merge-requests/*",
    "refs/pipelines/*",
    "refs/environments/*",
    "refs/keep-around/*",
    "refs/tmp/*",
)


def _check_exclude_refs(patterns: list[str]) -> list[str]:
    """Validate exclude_refs entries: plain 'refs/...' patterns ('^' is added later)."""
    for pattern in patterns:
        if not pattern.startswith("refs/"):
            raise ValueError(f"exclude_refs entry {pattern!r} must start with 'refs/'")
    return patterns


# A bare ASCII hostname or IPv4 address (allowed_redirect_hosts entries).
_BARE_HOST_RE = re.compile(r"[a-z0-9_]([a-z0-9_.-]*[a-z0-9_])?")


def _is_http(url: str) -> bool:
    """True for a plain-text http:// URL (scheme compared case-insensitively)."""
    return urlparse(url).scheme.lower() == "http"


# 'scheme://' at the start of a URL (RFC 3986 scheme characters).
_URL_SCHEME_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*)://")


# git's remote-helper syntax '<transport>::<address>' (transport.c accepts
# these characters before '::'): ext:: runs a command, fd:: uses inherited
# file descriptors, and none of the allowed transports needs it.
_TRANSPORT_HELPER_RE = re.compile(r"[A-Za-z0-9+.-]+::")  # used with match()

# scp-like git remote: [user@]host:path, with no slash before the colon.
_SCP_LIKE_RE = re.compile(r"(?:[^@/]+@)?[^/:]+:")  # used with match()


def _hidden_character(char: str) -> bool:
    """C0/DEL/C1 control, Unicode format (Cf) or whitespace other than a plain space."""
    if char == " ":
        return False
    return char.isspace() or unicodedata.category(char) in ("Cc", "Cf")


def remote_url_problem(url: str) -> Optional[str]:
    """Return why a source/dest URL must not be used, or None if it is acceptable.

    Hidden characters: urllib.parse strips leading spaces and C0 controls and
    deletes tab, CR and LF anywhere, so ' https://user:pw@host' or
    'ht<TAB>tps://user:pw@host' would not look like a URL to the checks
    below yet be parsed as one later (the GitLab client then sent Basic
    auth). Leading or trailing whitespace, any control character (C0, DEL,
    C1), Unicode format character and any whitespace but a plain space are
    refused; a plain space only inside a local path.

    Argument injection: a value starting with '-' would be read by git as an
    option ('--upload-pack=<cmd>', '-oProxyCommand=<cmd>'), and git's
    '<transport>::<address>' remote-helper syntax reaches arbitrary helpers
    (ext:: runs a command). Both are refused here; git_ops also passes URLs
    after '--' and auth.build_auth_env() allows only the https, http and ssh
    transports (plus file for a local remote), so each layer holds on its own.

    Credentials: everything between 'scheme://' and the first '/' is treated
    as the authority, and an '@' in it means userinfo. git and curl end the
    authority at '?' and '#' too; stopping only at '/' also catches a
    password containing them (which they would misread as a garbled host).

      - http(s): any userinfo is refused — 'user:password@', a bare token as
        the user name ('https://TOKEN@host') and an empty one. It would end
        up in git's argv (visible in `ps`), the mirror's .git/config and
        error output; auth.token_env hands the token over safely.
      - any other scheme (ssh://, git+ssh://, file://): a user name is fine
        (ssh://git@host is how ssh remotes name the account), a password
        ('user:password@') is refused — ssh never uses it.
      - scp-like 'user@host:path' has no password syntax: always accepted.

    The returned text never contains the URL itself.
    """
    scheme = _URL_SCHEME_RE.match(url)
    if url != url.strip() or any(_hidden_character(c) for c in url):
        return (
            "URL must not contain control characters, invisible (format) characters or "
            "whitespace other than a space, and must not start or end with whitespace"
        )
    if url.startswith("-"):
        return "URL must not start with '-' (git would read it as a command-line option)"
    if _TRANSPORT_HELPER_RE.match(url):
        return (
            "URL must not use git's '<transport>::' remote-helper syntax "
            "(ext:: would run a command); use an https://, ssh:// or scp-like URL or a path"
        )
    if " " in url and (scheme is not None or _SCP_LIKE_RE.match(url)):
        return "URL must not contain spaces (only a local path may)"
    if scheme is None:
        return None
    authority = url[scheme.end() :].split("/", 1)[0]
    userinfo, at, _ = authority.rpartition("@")
    if not at:
        return None
    if scheme.group(1).lower() in ("http", "https"):
        return (
            "URL contains credentials (a user name or token before '@'); remove them and "
            "set auth.token_env to the name of an environment variable holding the token"
        )
    if ":" in userinfo:
        return (
            "URL contains a password, which ssh never uses; remove it (authenticate with "
            "auth.private_key or an SSH agent, or use https with auth.token_env)"
        )
    return None


def format_validation_error(error: ValidationError) -> str:
    """Render a pydantic ValidationError without the offending input values.

    str(ValidationError) includes `input_value=...` for every error — for a
    model validator that is the whole input dict, so a token in any field
    would be printed. Only each error's location and message are used, and
    the result is passed through redact.clean() as a backstop.
    """
    lines = [f"{error.error_count()} validation error(s) for {error.title}"]
    for item in error.errors():
        location = ".".join(str(part) for part in item["loc"]) or "(root)"
        message = _UNKNOWN_KEY if item["type"] == "extra_forbidden" else item["msg"]
        lines.append(f"{location}\n  {message}")
    return clean("\n".join(lines))


# Every config model refuses keys it does not define (pydantic's extra="forbid"):
# a misspelt key such as 'dest_auht' would otherwise be ignored silently and the
# repository would fall back to other credentials or defaults. The error names the
# key's path only (format_validation_error), never its value.
_STRICT_KEYS = ConfigDict(extra="forbid")
_UNKNOWN_KEY = "unknown setting (check its spelling against the documented keys)"


# Repo names become directory names under mirrors_dir. Disallowing path
# separators and a leading dot rules out traversal ("..", "../x") and hidden
# directories, so a mirror never collides with gitbit's own entries there
# ('.partial', '.wikis', '.gitbit.lock', '.gitbit-state.json'). Migration
# project names (_PROJECT_PATH_RE) cannot start with '.' either.
_REPO_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9 _.@+-]*")  # used with fullmatch()


class AuthConfig(BaseModel):
    """Authentication configuration for a single repository.

    Specifies how gitbit should authenticate when talking to the source
    or destination Git remote. Two methods are supported:

    SSH key authentication (type='ssh'):
        gitbit sets GIT_SSH_COMMAND to use a specific private key file.
        If private_key is omitted, git uses the ambient SSH agent and
        default key files (~/.ssh/id_rsa, etc.) from the calling environment.

    HTTPS token authentication (type='https'):
        gitbit reads a bearer token from the named environment variable at
        runtime and hands it to git through a credential helper scoped to the
        remote's https:// origin (see auth.py); it is never put in a URL and
        never sent over http://. The token itself is never stored in this
        config; only the variable name is.

    Attributes:
        type:        Authentication method. Must be 'ssh' or 'https'.
        private_key: Path to the SSH private key file. ~ and $ENVVAR are
                     expanded at parse time. Only relevant when type='ssh'.
        token_env:   Name of the environment variable that holds the HTTPS
                     access token (e.g. 'GITHUB_TOKEN'). Only relevant when
                     type='https'.
        username:    HTTPS username sent alongside the token. GitLab accepts
                     'oauth2' (the default) for personal access tokens.
        ca_bundle:   Path to a PEM CA bundle used to verify the server's TLS
                     certificate (internal CA / self-signed). TLS verification
                     is never disabled. ~ and $ENVVAR are expanded. Like
                     known_hosts_file, it must be a file nobody else can
                     change (trusted_ca_bundle_path()); validate_config()
                     reports violations and auth.build_auth_env() refuses them.
        ssh_host_key_policy: ssh StrictHostKeyChecking value. 'accept-new'
                     trusts a host key the first time it is seen and rejects
                     changed keys; 'yes' accepts only keys that are already
                     known (pre-seed known_hosts_file). When not set, it is
                     'yes' if known_hosts_file is set, else 'accept-new'
                     (see effective_host_key_policy).
        known_hosts_file: Path of the known_hosts file ssh uses instead of
                     ~/.ssh/known_hosts. ~ and $ENVVAR are expanded. It must
                     be a regular file owned by the current user or root and
                     not group/world-writable, in directories nobody else can
                     write to (trusted_known_hosts_path());
                     validate_config() reports violations as errors and
                     auth.build_auth_env() refuses to run with them.
    """

    model_config = _STRICT_KEYS

    type: Literal["ssh", "https"]
    username: str = "oauth2"  # HTTPS username sent with the token
    ca_bundle: Optional[str] = None  # PEM file of CAs trusted for HTTPS (self-signed servers)
    private_key: Optional[str] = None  # path to SSH private key; ~ and $VAR expanded
    token_env: Optional[str] = None  # name of env var holding the HTTPS bearer token
    ssh_host_key_policy: Literal["accept-new", "yes"] = "accept-new"
    known_hosts_file: Optional[str] = None  # ssh UserKnownHostsFile; ~ and $VAR expanded

    @field_validator("private_key", "ca_bundle", "known_hosts_file")
    @classmethod
    def expand_key_path(cls, v: Optional[str]) -> Optional[str]:
        """Expand ~ and $ENVVAR references in file paths at parse time.

        Expanding at parse time (rather than at use time) means the stored path
        is always a fully resolved absolute path, avoiding repeated expansion and
        making the value safe to compare against os.path.exists() directly.
        """
        if v:
            return os.path.expandvars(os.path.expanduser(v))
        return v

    @property
    def effective_host_key_policy(self) -> Literal["accept-new", "yes"]:
        """The StrictHostKeyChecking value to use.

        A pinned known_hosts_file means "trust only these keys", so unless
        ssh_host_key_policy was set explicitly it defaults to 'yes' then.
        """
        if self.known_hosts_file and "ssh_host_key_policy" not in self.model_fields_set:
            return "yes"
        return self.ssh_host_key_policy


class RepoConfig(BaseModel):
    """Configuration for a single repository mirror operation.

    Each entry in the 'repos' list of the config file maps to one RepoConfig.
    The name is used both as a human-readable label and as the local mirror
    directory name: <mirrors_dir>/<name>

    Attributes:
        name:   Unique identifier for this repository. Used as:
                  - A label in log output and status tables.
                  - The local mirror directory name (<name>).
                Must be unique across all repos in the config; duplicates
                are caught by validate_config(). Letters, digits, space and
                '_.@+-' only, not starting with '.', so it can never escape
                mirrors_dir.
        source: URL of the source repository to clone/fetch from.
                Supports SSH format (git@host:org/repo.git) and
                HTTPS format (https://host/org/repo.git). Must not embed
                credentials (remote_url_problem): rejected at load time.
        dest:   URL of the destination repository to push to.
                Same format options and rules as source.
        auth:   Authentication used for both source and dest unless
                source_auth / dest_auth override it. When all are None, gitbit
                inherits credentials from the calling environment (SSH agent).
        source_auth: Authentication for the source remote only.
        dest_auth:   Authentication for the destination remote only.
        lfs:    When True, fetch and push Git LFS objects in addition to
                standard refs. Requires git-lfs to be installed on the system.
                Defaults to False.
        allow_insecure_http: Permit an http:// source or dest on a side that
                uses HTTPS token auth (rejected otherwise). The token is
                still never sent over http (the credential helper only
                answers https://), so such a remote must allow anonymous
                access. Defaults to False.
    """

    model_config = _STRICT_KEYS

    name: str
    source: str
    dest: str
    auth: Optional[AuthConfig] = None
    source_auth: Optional[AuthConfig] = None
    dest_auth: Optional[AuthConfig] = None
    lfs: bool = False
    allow_insecure_http: bool = False

    @field_validator("name")
    @classmethod
    def check_name(cls, v: str) -> str:
        """Reject names that are unsafe to use as a directory name."""
        # fullmatch, not match + '$': '$' also matches before a trailing newline.
        if not _REPO_NAME_RE.fullmatch(v):
            raise ValueError(
                f"invalid repo name {v!r}: use letters, digits, space and '_.@+-' "
                "only, and do not start with '.'"
            )
        return v

    @field_validator("source", "dest")
    @classmethod
    def check_remote_url(cls, v: str, info: ValidationInfo) -> str:
        """Reject a URL remote_url_problem() refuses; the value itself is never echoed."""
        problem = remote_url_problem(v)
        if problem:
            raise ValueError(f"{info.field_name} {problem}")
        return v

    @model_validator(mode="after")
    def check_insecure_http(self) -> "RepoConfig":
        """Reject http:// on a side that uses HTTPS token auth unless explicitly allowed."""
        if self.allow_insecure_http:
            return self
        for side, url, auth in (
            ("source", self.source, self.get_source_auth()),
            ("dest", self.dest, self.get_dest_auth()),
        ):
            if auth is not None and auth.type == "https" and _is_http(url):
                raise ValueError(
                    f"{side} URL uses http:// but the {side} uses HTTPS token auth; use "
                    "https:// (or set allow_insecure_http: true for a remote that allows "
                    "anonymous access — the token is never sent over http)"
                )
        return self

    def get_source_auth(self) -> Optional[AuthConfig]:
        """Return the auth used for the source remote (source_auth, else auth)."""
        return self.source_auth or self.auth

    def get_dest_auth(self) -> Optional[AuthConfig]:
        """Return the auth used for the destination remote (dest_auth, else auth)."""
        return self.dest_auth or self.auth


class GlobalConfig(BaseModel):
    """Global settings that apply to all repositories in a config file.

    All fields are optional — omitting the entire 'global' section from the
    JSON file is valid and applies the defaults listed below.

    Attributes:
        parallel:    Maximum number of repositories processed concurrently.
                     Constrained to [1, 32]. Higher values speed up large
                     batches but increase memory and network load. Default: 4.
        timeout:     Maximum seconds allowed for any single git operation
                     (clone, fetch, or push). Operations that exceed this are
                     killed and retried once. Constrained to >= 10. Default: 3600.
        verbose:     Has no effect (use the --verbose flag). Still accepted
                     because older documentation listed it, so existing
                     configs keep loading now that unknown keys are refused.
        mirrors_dir: Root directory where all bare mirror clones are stored.
                     Each repo creates a subdirectory: <mirrors_dir>/<name>
                     ~ and $ENVVAR are expanded at parse time. Default:
                     ~/.gitbit/mirrors
        exclude_refs: Ref patterns that are never pushed and never pruned on
                     the destination. Defaults to GitLab's internal hidden ref
                     namespaces (DEFAULT_EXCLUDED_REFS).
        git_follow_redirects: Let git follow HTTP redirects (git's default,
                     "initial"). Default False: http.followRedirects=false, so a
                     server or proxy cannot silently redirect a mirror to other
                     content; set True for legitimate http->https or proxy
                     redirects. Does not affect git-lfs (own HTTP client).
    """

    model_config = _STRICT_KEYS

    parallel: int = Field(default=4, ge=1, le=MAX_PARALLEL)
    timeout: int = Field(default=DEFAULT_TIMEOUT, ge=MIN_TIMEOUT)
    verbose: bool = False
    mirrors_dir: str = Field(default="~/.gitbit/mirrors", validate_default=True)
    exclude_refs: list[str] = Field(default_factory=lambda: list(DEFAULT_EXCLUDED_REFS))
    git_follow_redirects: bool = False

    @field_validator("exclude_refs")
    @classmethod
    def check_exclude_refs(cls, v: list[str]) -> list[str]:
        """Require plain 'refs/...' patterns; gitbit adds the '^' itself."""
        return _check_exclude_refs(v)

    @field_validator("mirrors_dir")
    @classmethod
    def expand_dir(cls, v: str) -> str:
        """Expand ~ and $ENVVAR, then resolve trusted links once (fsutil.resolve_trusted).

        Raises:
            UnsafePathError: If the path goes through an untrusted symbolic link.
        """
        return resolve_trusted(os.path.expandvars(os.path.expanduser(v)))


class Config(BaseModel):
    """Root configuration model representing a complete gitbit config file.

    This is the top-level object returned by load_config(). It maps directly
    to the JSON structure: a 'global' section and a 'repos' list.

    The 'global' JSON key is a Python reserved keyword, so Pydantic's alias
    mechanism is used: the JSON field 'global' maps to the Python attribute
    'global_config'. Both names work when constructing the model programmatically
    (enabled by populate_by_name=True).

    Attributes:
        global_config: Global processing settings. Populated from the 'global'
                       JSON key. When the 'global' key is absent, all defaults
                       from GlobalConfig are applied automatically.
        repos:         Ordered list of repository mirror definitions. An empty
                       list is valid; all batch commands will succeed with no
                       repos processed.
    """

    global_config: GlobalConfig = Field(default_factory=GlobalConfig, alias="global")
    repos: list[RepoConfig] = []

    # populate_by_name=True allows constructing Config(..., global_config=...) in
    # Python code while still accepting the 'global' alias from JSON input.
    model_config = ConfigDict(populate_by_name=True, extra="forbid")


def gitbit_home() -> str:
    """gitbit's own directory, '~/.gitbit' (not resolved)."""
    return os.path.join(os.path.expanduser("~"), ".gitbit")


def is_gitbit_owned(path: str) -> bool:
    """True if a resolved path is ~/.gitbit or inside it.

    Directories there belong to gitbit (default mirrors_dir and work_dir), so
    gitbit tightens them (secure_mkdir(private=True)) instead of refusing
    them when an older version or a umask-002 system left them open.
    """
    home = resolve_trusted(gitbit_home())
    return path == home or path.startswith(home + os.sep)


def _same_directory_groups(names: list[str]) -> list[list[str]]:
    """Groups of names that would share one directory on a case-insensitive file system.

    Names double as mirror directory names. macOS (APFS, by default) and
    Windows file systems ignore case, so 'Repo' and 'repo' are one directory.
    Names are ASCII (see _REPO_NAME_RE / _PROJECT_PATH_RE), so casefold() is
    an exact model of that comparison.
    """
    groups: dict[str, list[str]] = {}
    for name in names:
        groups.setdefault(name.casefold(), []).append(name)
    return [group for group in groups.values() if len(group) > 1]


def load_config(path: str) -> Config:
    """Load and validate a gitbit configuration file from disk.

    Reads the JSON file at the given path, parses it, and validates it against
    the Config Pydantic schema. All field validators (path expansion, range
    constraints) run automatically during validation.

    Args:
        path: Filesystem path to the JSON configuration file (e.g. 'repos.json').

    Returns:
        A fully validated Config instance with all defaults applied. The returned
        object is safe to pass directly to sync functions.

    Raises:
        ConfigError: If the file does not exist at path.
        ConfigError: If the file content is not valid JSON.
        ConfigError: If the parsed JSON fails Pydantic schema validation —
                     for example, a missing required field, a value outside an
                     allowed range, or a wrong type. The error message includes
                     the Pydantic validation report for easy debugging.
        ConfigError: If two repos have names that differ only by case (or not
                     at all): they would share one mirror directory.
    """
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        raise ConfigError(f"Config file not found: {path}")
    except json.JSONDecodeError as e:
        raise ConfigError(f"Invalid JSON in config: {e}")
    try:
        cfg = Config.model_validate(data)
    except ValidationError as e:
        raise ConfigError(f"Config validation failed:\n{format_validation_error(e)}")
    dupes = _same_directory_groups([r.name for r in cfg.repos])
    if dupes:
        raise ConfigError(
            "Duplicate repository names (compared ignoring case: they are directory "
            "names): " + "; ".join(", ".join(group) for group in dupes)
        )
    return cfg


@dataclass
class ValidationIssue:
    """A single finding from validate_config().

    Issues are collected into a list and returned together rather than raising
    an exception, so the 'gitbit validate' command can display every problem
    at once instead of stopping at the first error.

    Attributes:
        field:    Dotted path to the config field that triggered the issue.
                  Examples: 'auth.token_env', 'auth.private_key', 'name',
                  'mirrors_dir'.
        message:  Human-readable description of the problem or warning.
        severity: 'error'   — will cause sync operations to fail; must be fixed.
                  'warning' — may be intentional or self-healing; does not
                              affect the validate command's exit code.
        repo:     Name of the repository this issue belongs to, or None for
                  global-level issues (e.g. mirrors_dir, duplicate repo names).
    """

    field: str
    message: str
    severity: str  # "error" | "warning"
    repo: Optional[str] = None  # None means this is a global (non-repo) issue


def validate_config(cfg: Config) -> list[ValidationIssue]:
    """Perform semantic validation of a loaded Config without network access.

    Checks things that Pydantic schema validation cannot catch at parse time —
    specifically, runtime environment state (env vars, file paths on disk) and
    logical constraints that span multiple repos (duplicate names).

    This function is safe to call in offline/air-gapped environments. It only
    reads the local filesystem and environment variables; no network calls are made.

    Checks performed (in order):
      1. Duplicate repo names (error): Each repo name is used as a directory
         name inside mirrors_dir. Duplicates would cause one repo's mirror to
         silently overwrite another's on the first sync. Names are compared
         ignoring case (case-insensitive file systems such as default APFS).
      2. mirrors_dir existence (warning): The directory is created automatically
         by import_repo() on first use, so missing is expected on a fresh setup.
         It is a warning, not an error, because the sync will still succeed.
      3. HTTPS token env var set (error): If a repo uses HTTPS auth, the
         environment variable named by token_env must be set and non-empty right
         now. A missing token causes an immediate AuthError at sync time.
      4. SSH key file exists (error): If a repo specifies a private_key path,
         that file must exist on disk. A missing key file causes an immediate
         AuthError at sync time. Likewise a configured known_hosts_file
         must pass known_hosts_problem() (exists, regular file, owned by
         the user or root, not group/world-writable); an explicit
         'accept-new' policy next to it is a warning (weakened pinning).
      5. ca_bundle trusted (error): a configured ca_bundle must pass
         trusted_ca_bundle_path() (exists, regular file, owned by the user
         or root, neither it nor a folder above it writable by others).
      Checks 3 to 5 run for both the source and the destination auth.

    Unsafe source/dest URLs (embedded credentials, see remote_url_problem)
    are not checked here: RepoConfig refuses them, so load_config() already
    failed with a message naming the field.

    Args:
        cfg: A fully loaded and schema-validated Config instance, as returned
             by load_config().

    Returns:
        A list of ValidationIssue objects, possibly empty. An empty list means
        the config passed all checks. Errors and warnings are mixed in the same
        list; callers filter by issue.severity as needed.
    """
    issues: list[ValidationIssue] = []

    # --- Check 1: Duplicate repository names ---
    # Names double as directory names; duplicates would cause one repo to
    # silently overwrite another's mirror on the first sync run.
    for group in _same_directory_groups([repo.name for repo in cfg.repos]):
        for name in group[1:]:
            issues.append(
                ValidationIssue(
                    field="name",
                    message=(
                        f"Duplicate repository name '{name}' (same directory as '{group[0]}'; "
                        "names are compared ignoring case)"
                    ),
                    severity="error",
                    repo=name,
                )
            )

    # --- Check 2: mirrors_dir existence ---
    # A missing mirrors_dir is expected on a first-time setup — import_repo()
    # calls Path.mkdir(parents=True, exist_ok=True) before cloning. Flag as
    # warning so the user is aware, but don't block them from running.
    if not Path(cfg.global_config.mirrors_dir).exists():
        issues.append(
            ValidationIssue(
                field="mirrors_dir",
                message=(
                    f"'{cfg.global_config.mirrors_dir}' does not exist"
                    " — will be created automatically on first import"
                ),
                severity="warning",
            )
        )

    # --- Checks 3 & 4: Per-repo authentication pre-flight ---
    for repo in cfg.repos:
        for field_name, auth in (
            ("source_auth", repo.get_source_auth()),
            ("dest_auth", repo.get_dest_auth()),
        ):
            issues.extend(_check_auth(auth, field_name, repo.name))

    return issues


def _check_auth(
    auth: Optional[AuthConfig], field_name: str, repo_name: str
) -> list[ValidationIssue]:
    """Validate one auth block for a repo; returns the issues found."""
    if auth is None:
        return []  # No auth block; git uses ambient credentials — nothing to check.
    issues: list[ValidationIssue] = []
    if auth.ca_bundle:
        # Checked exactly as build_auth_env() and gitlab_api.client_for() will.
        try:
            trusted_ca_bundle_path(auth.ca_bundle)
        except ValueError as e:
            issues.append(
                ValidationIssue(
                    field=f"{field_name}.ca_bundle",
                    message=str(e),
                    severity="error",
                    repo=repo_name,
                )
            )
    return issues + _check_credentials(auth, field_name, repo_name)


def _check_credentials(auth: AuthConfig, field_name: str, repo_name: str) -> list[ValidationIssue]:
    """The token, key and known_hosts checks of _check_auth()."""
    if auth.type == "https":
        if not auth.token_env:
            return [
                ValidationIssue(
                    field=f"{field_name}.token_env",
                    message="https auth requires token_env to be set",
                    severity="error",
                    repo=repo_name,
                )
            ]
        # The token must exist in the environment right now: build_auth_env()
        # reads it at the start of every import/export. Missing means instant failure.
        if not os.environ.get(auth.token_env):
            return [
                ValidationIssue(
                    field=f"{field_name}.token_env",
                    message=f"Environment variable '{auth.token_env}' is not set or empty",
                    severity="error",
                    repo=repo_name,
                )
            ]
    elif auth.private_key:
        # The key path was already expanded (~ / $VAR) by the Pydantic
        # validator; check it exactly as build_auth_env() will.
        try:
            trusted_private_key_path(auth.private_key)
        except ValueError as e:
            return [
                ValidationIssue(
                    field=f"{field_name}.private_key",
                    message=str(e),
                    severity="error",
                    repo=repo_name,
                )
            ]
    if auth.known_hosts_file:
        # A missing file would make ssh treat every host as unknown; a file
        # others can write could be filled with an attacker's host key.
        problem = known_hosts_problem(auth.known_hosts_file)
        if problem:
            return [
                ValidationIssue(
                    field=f"{field_name}.known_hosts_file",
                    message=problem,
                    severity="error",
                    repo=repo_name,
                )
            ]
        if auth.effective_host_key_policy == "accept-new":
            return [
                ValidationIssue(
                    field=f"{field_name}.ssh_host_key_policy",
                    message=(
                        "ssh_host_key_policy 'accept-new' with a known_hosts_file weakens "
                        "pinning: hosts missing from the file are trusted on first use and "
                        "added to it. Remove the setting (pinned files default to 'yes')"
                    ),
                    severity="warning",
                    repo=repo_name,
                )
            ]
    return []


# The only characters allowed in a known_hosts path handed to ssh. ssh parses
# the UserKnownHostsFile value itself: whitespace separates a list of files,
# quotes and backslashes are interpreted, and %-tokens, ${VAR} and a leading
# ~ are expanded (all confirmed with `ssh -G`). Letters, digits, '_', '.',
# '-' and '/' are ordinary path characters; '+', '@', ':' and ',' have no
# meaning in that parser. Everything else is refused (allowlist, fail-closed).
_SSH_PATH_SAFE_RE = re.compile(r"[A-Za-z0-9_./+@:,-]+")

# private_key goes to ssh as its own argv element (`-i <path>`), which ssh
# does not split on whitespace (proven with `ssh -v`), so a plain space is
# allowed there too; %-tokens, ${VAR}, quotes and backslashes still are not.
_SSH_KEY_PATH_SAFE_RE = re.compile(r"[A-Za-z0-9_./+@:, -]+")


def trusted_known_hosts_path(path: str) -> str:
    """Resolve a known_hosts_file and check that nobody else can change it.

    Symlinks are resolved first, and the RESOLVED path is returned so ssh
    opens exactly the file that was checked (ssh opens the file itself, so
    gitbit cannot hand it an already-open, fstat-ed descriptor instead).
    Then, from the root down, every ancestor directory must be owned by the
    current user or root and must not be writable by group or others unless
    it has the sticky bit (like /tmp, where others cannot rename or delete
    entries they do not own). Finally the file must be a regular file owned by
    the current user or root and not writable by group or others. The
    resolved path may only contain the characters of _SSH_PATH_SAFE_RE: ssh
    parses the UserKnownHostsFile value as a whitespace-separated list with
    quoting, %-token and ${VAR} expansion, so it would open other files.

    Args:
        path: The configured (already ~/$VAR-expanded) known_hosts_file.

    Returns:
        The resolved absolute path of the file.

    Raises:
        ValueError: With a human-readable reason when the file is unacceptable.
    """
    return _trusted_file(path, "SSH known_hosts file", _check_ssh_path_characters)


def trusted_ca_bundle_path(path: str) -> str:
    """Resolve a ca_bundle and check that nobody else can change it.

    The CA bundle decides which servers receive the tokens, and requests, git
    and git-lfs open it again by path for every new TLS connection. The rules
    are trusted_known_hosts_path()'s without its ssh character allowlist
    (requests and git take the path as it is): the RESOLVED path is
    returned, every ancestor directory must be owned by the current user or
    root and not group- or world-writable unless sticky, and the file must be
    a regular file owned by the current user or root and not group- or
    world-writable.

    Raises:
        ValueError: With a human-readable reason when the file is unacceptable.
    """
    return _trusted_file(path, "CA bundle")


def _trusted_file(
    path: str, what: str, check_characters: Optional[Callable[[Path, str], None]] = None
) -> str:
    """The rules of trusted_known_hosts_path() and trusted_ca_bundle_path() for a
    file named `what` in messages; check_characters(resolved, what) runs right
    after the path is resolved. Returns the resolved path; raises ValueError."""
    uid = os.getuid()
    try:
        real = Path(path).resolve(strict=True)
        st = real.stat()
    except (OSError, RuntimeError):  # RuntimeError: symlink loop on older Pythons
        raise ValueError(f"{what} not found: {path}")
    if check_characters is not None:
        check_characters(real, what)
    for directory in reversed(real.parents):  # "/" first
        dst = directory.stat()
        if dst.st_uid not in (uid, 0):
            raise ValueError(
                f"directory {directory} of {what} {path} is owned by uid "
                f"{dst.st_uid}, not by the current user or root"
            )
        if dst.st_mode & 0o022 and not dst.st_mode & stat.S_ISVTX:
            raise ValueError(
                f"directory {directory} of {what} {path} is group- or "
                "world-writable without the sticky bit (others could replace the file)"
            )
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"{what} is not a regular file: {path}")
    if st.st_uid not in (uid, 0):
        raise ValueError(
            f"{what} {path} is owned by uid {st.st_uid}, not by the current user or root"
        )
    if st.st_mode & 0o022:
        raise ValueError(f"{what} {path} is group- or world-writable; run chmod go-w on it")
    return str(real)


def _check_ssh_path_characters(
    real: Path, what: str, allowed: re.Pattern[str] = _SSH_PATH_SAFE_RE
) -> None:
    """Raise ValueError unless a resolved path only has `allowed` characters.

    ssh would expand or split such a path and read another file than the one
    gitbit checked (see _SSH_PATH_SAFE_RE / _SSH_KEY_PATH_SAFE_RE).
    """
    if not allowed.fullmatch(str(real)):
        extra = "space and " if " " in allowed.pattern else ""
        raise ValueError(
            f"{what} path {str(real)!r} may only contain letters, digits, {extra}"
            "'_./+@:,-' (no other whitespace, quotes, backslashes, '%', '$', '~' ...) because "
            "ssh would parse it as different files; move the file to a path without them"
        )


def trusted_private_key_path(path: str) -> str:
    """Resolve an SSH private_key and check ssh will open exactly that file.

    Symlinks are resolved (strict) and the RESOLVED path is returned for
    `ssh -i`. It must be a regular file whose path only has the characters of
    _SSH_KEY_PATH_SAFE_RE (like known_hosts, plus a plain space): OpenSSH
    expands %-tokens and ${VAR} in -i values when it loads keys (proven in
    tests/test_auth.py), but does not split them on whitespace. No ownership or mode check
    is added: ssh itself refuses private keys readable by group or others.

    Raises:
        ValueError: With a human-readable reason when the key is unusable.
    """
    try:
        real = Path(path).resolve(strict=True)
        st = real.stat()
    except (OSError, RuntimeError):  # RuntimeError: symlink loop on older Pythons
        raise ValueError(f"SSH key not found: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"SSH key is not a regular file: {path}")
    _check_ssh_path_characters(real, "SSH private key", _SSH_KEY_PATH_SAFE_RE)
    return str(real)


def known_hosts_problem(path: str) -> Optional[str]:
    """Return why `path` cannot be trusted as an SSH known_hosts file, or None if it can.

    See trusted_known_hosts_path() for the rules.
    """
    try:
        trusted_known_hosts_path(path)
    except ValueError as e:
        return str(e)
    return None


# ---------------------------------------------------------------------------
# GitLab-to-GitLab migration config (migrate.json)
# ---------------------------------------------------------------------------


class GitLabServerConfig(BaseModel):
    """Connection settings for one GitLab server (source or destination).

    Attributes:
        url:       Base URL, e.g. 'https://gitlab.example.com' (no /api/v4).
        token_env: Name of the environment variable holding an ADMIN personal
                   access token with the 'api' scope. Used for the REST API and,
                   through the credential helper, for git over HTTPS.
        username:  HTTPS username sent with the token for git. Default 'oauth2'.
        ca_bundle: Optional PEM CA bundle for servers with an internal CA; it
                   must pass trusted_ca_bundle_path() when gitlab_api.client_for()
                   and auth.build_auth_env() use it.
        allowed_redirect_hosts: Hostnames (no scheme, port or path) the API
                   client may follow a GET redirect to on another origin,
                   typically the object storage GitLab sends export downloads
                   to. Matched exactly, case-insensitively; the token is never
                   sent there. Default: none, so any cross-origin redirect fails.
        allow_insecure_http: Permit an http:// url (rejected otherwise). The
                   API token is then sent in cleartext in the PRIVATE-TOKEN
                   header; git never receives a token over http (the
                   credential helper only answers https://), so git steps
                   work only for projects readable anonymously.
    """

    model_config = _STRICT_KEYS

    url: str
    token_env: str
    username: str = "oauth2"
    ca_bundle: Optional[str] = None
    allowed_redirect_hosts: list[str] = []
    allow_insecure_http: bool = False

    @field_validator("allowed_redirect_hosts")
    @classmethod
    def check_redirect_hosts(cls, v: list[str]) -> list[str]:
        """Require bare ASCII hostnames or IPv4 addresses; store them lowercased.

        Letters, digits, '.', '-' and '_' only: no scheme, port, brackets
        (IPv6 literals are not supported), path, query or userinfo.
        """
        hosts = []
        for entry in v:
            host = entry.strip().lower()
            if not _BARE_HOST_RE.fullmatch(host):
                raise ValueError(
                    f"allowed_redirect_hosts entry {entry!r} must be a bare hostname "
                    "(letters, digits, '.', '-', '_'; no scheme, port, brackets, user or path)"
                )
            hosts.append(host)
        return hosts

    @field_validator("url")
    @classmethod
    def check_url(cls, v: str) -> str:
        """Require an http(s) base URL without credentials; strip trailing '/'.

        remote_url_problem() runs first (hidden characters, a leading '-',
        '<transport>::', credentials), so no message below can echo a secret;
        urlparse's own userinfo is checked as well, as a second opinion.
        """
        problem = remote_url_problem(v)
        if problem:
            raise ValueError(f"url: {problem}")
        parsed = urlparse(v)
        try:
            parsed.port  # raises ValueError for a non-numeric or out-of-range port
        except ValueError:
            raise ValueError(f"url {v!r} must be an http(s) URL with a valid port")
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValueError("url must be an http(s) URL with a host and no credentials")
        return v.rstrip("/")

    @model_validator(mode="after")
    def check_insecure_http(self) -> "GitLabServerConfig":
        """Reject an http:// url unless allow_insecure_http is set."""
        if _is_http(self.url) and not self.allow_insecure_http:
            raise ValueError(
                f"url {self.url!r} uses http://, which would send the admin API token in "
                "cleartext; use https:// (or set allow_insecure_http: true)"
            )
        return self

    @field_validator("ca_bundle")
    @classmethod
    def expand_ca_bundle(cls, v: Optional[str]) -> Optional[str]:
        """Expand ~ and $ENVVAR references in the CA bundle path."""
        return os.path.expandvars(os.path.expanduser(v)) if v else v

    def auth(self) -> AuthConfig:
        """Return the git HTTPS auth for this server."""
        return AuthConfig(
            type="https",
            token_env=self.token_env,
            username=self.username,
            ca_bundle=self.ca_bundle,
        )

    def git_url(self, path: str, *, wiki: bool = False) -> str:
        """Return the HTTPS git URL of a project (or its wiki) on this server."""
        return f"{self.url}/{path}{'.wiki' if wiki else ''}.git"


class GitLabPair(BaseModel):
    """The two servers of a migration."""

    model_config = _STRICT_KEYS

    source: GitLabServerConfig
    dest: GitLabServerConfig


# Used with fullmatch(). Segments never start with '.', so project names can
# never collide with gitbit's own '.partial' / '.wikis' directories.
_PROJECT_PATH_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(/[A-Za-z0-9_][A-Za-z0-9_.-]*)+")

# A-Z -> a-z only. GitLab paths are ASCII and case-insensitive, so two target
# paths that differ only in case name one project (migrate.same_path; this
# module cannot import migrate, which imports it).
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


class MigrationProject(BaseModel):
    """One project to migrate.

    Attributes:
        source_path: Full path on the old server, e.g. 'group/sub/app'.
        dest_path:   Full path on the new server. The parent group(s) must
                     already exist there. Defaults to source_path.
        lfs:         Mirror Git LFS objects in the git parity step. If the
                     source project stores LFS objects and this is false, the
                     project fails (nothing is skipped silently).
        wiki:        Also mirror and verify the project wiki repository.
    """

    model_config = _STRICT_KEYS

    source_path: str
    dest_path: Optional[str] = None
    lfs: bool = False
    wiki: bool = True

    @field_validator("source_path", "dest_path")
    @classmethod
    def check_path(cls, v: Optional[str]) -> Optional[str]:
        """Require 'namespace/project' paths with safe characters."""
        if v is not None:
            v = v.strip("/")
            if not _PROJECT_PATH_RE.fullmatch(v) or ".." in v:
                raise ValueError(f"invalid project path {v!r}: expected 'group/project'")
        return v

    @property
    def target_path(self) -> str:
        """The destination path (dest_path, or source_path when not set)."""
        return self.dest_path or self.source_path

    @property
    def name(self) -> str:
        """Unique label used for logs, state and local directories."""
        return self.source_path.replace("/", "__")


class MigrationGlobal(BaseModel):
    """Global settings for a migration run.

    Attributes:
        parallel:      Projects migrated concurrently. Export/import load the
                       GitLab servers' background workers; keep this small.
        timeout:       Seconds allowed for a single git operation.
        stage_timeout: Seconds to wait for one GitLab export or import to finish.
        poll_interval: Seconds between export/import status checks.
        api_timeout:   Seconds to wait for a GitLab API connection or response
                       (also bounds the wait after a large archive upload).
        work_dir:      Directory for export archives (which stay after a
                       project's success is set by keep_exports), local
                       mirrors, journals and verification reports.
        exclude_refs:  GitLab-internal ref namespaces never pushed or pruned.
        git_follow_redirects: As GlobalConfig.git_follow_redirects (default False).
        preflight_author_scan_limit: Issues plus merge requests read per project
                       to check their authors and assignees for user mapping
                       (each kind gets at least half).
        preflight_notes_per_item_limit: Comments read per issue or merge request.
        preflight_notes_limit: Comments read per project in all.
        api_max_pages: Most pages (of 100 items) one API list may have; more is
                       an error (a misbehaving server cannot page forever).
        max_archive_age: Seconds an export archive of an earlier run may be
                       re-used (same source snapshot and SHA-256); older ones
                       are exported again.
                       preflight says which of these limits a project hit.
        keep_exports:  Export archives of a project kept in <work_dir>/exports
                       after it migrated successfully: "last" (default) only
                       the archive it imported, "none" none, "all" every one
                       (migrate._prune_exports). Failed or interrupted projects
                       keep everything.
    """

    model_config = _STRICT_KEYS

    parallel: int = Field(default=2, ge=1, le=MAX_MIGRATE_PARALLEL)
    timeout: int = Field(default=DEFAULT_TIMEOUT, ge=MIN_TIMEOUT)
    stage_timeout: int = Field(default=6 * 3600, ge=60)
    poll_interval: int = Field(default=10, ge=1)
    api_timeout: int = Field(default=600, ge=10)
    work_dir: str = Field(default="~/.gitbit/migration", validate_default=True)
    exclude_refs: list[str] = Field(default_factory=lambda: list(DEFAULT_EXCLUDED_REFS))
    git_follow_redirects: bool = False
    preflight_author_scan_limit: int = Field(default=20000, ge=2)
    preflight_notes_per_item_limit: int = Field(default=1000, ge=1)
    preflight_notes_limit: int = Field(default=100000, ge=1)
    api_max_pages: int = Field(default=10000, ge=1)
    max_archive_age: int = Field(default=3600, ge=0)
    keep_exports: Literal["last", "all", "none"] = "last"

    @field_validator("work_dir")
    @classmethod
    def expand_dir(cls, v: str) -> str:
        """Expand ~ and $ENVVAR, then resolve trusted links once (fsutil.resolve_trusted).

        Raises:
            UnsafePathError: If the path goes through an untrusted symbolic link.
        """
        return resolve_trusted(os.path.expandvars(os.path.expanduser(v)))

    @field_validator("exclude_refs")
    @classmethod
    def check_exclude_refs(cls, v: list[str]) -> list[str]:
        """Require plain 'refs/...' patterns; gitbit adds the '^' itself."""
        return _check_exclude_refs(v)

    @property
    def mirrors_dir(self) -> str:
        """Local bare mirrors used by the git parity step."""
        return os.path.join(self.work_dir, "mirrors")


class MigrationConfig(BaseModel):
    """Root model of a migrate.json file."""

    global_config: MigrationGlobal = Field(default_factory=MigrationGlobal, alias="global")
    gitlab: GitLabPair
    projects: list[MigrationProject] = []

    model_config = ConfigDict(populate_by_name=True, extra="forbid")


def load_migration_config(path: str) -> MigrationConfig:
    """Load and validate a migrate.json file.

    Raises:
        ConfigError: If the file is missing, is not valid JSON, fails schema
                     validation, or lists the same source or destination
                     project twice (source names are compared ignoring case:
                     they are directory names; destination paths ignoring
                     ASCII case, as GitLab compares them).
    """
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        raise ConfigError(f"Config file not found: {path}")
    except json.JSONDecodeError as e:
        raise ConfigError(f"Invalid JSON in config: {e}")
    try:
        cfg = MigrationConfig.model_validate(data)
    except ValidationError as e:
        raise ConfigError(f"Config validation failed:\n{format_validation_error(e)}")
    names = _same_directory_groups([p.name for p in cfg.projects])
    if names:
        raise ConfigError(
            "Duplicate project name (compared ignoring case: names are directory names): "
            + "; ".join(", ".join(group) for group in names)
        )
    targets: dict[str, list[str]] = {}
    for project in cfg.projects:
        targets.setdefault(project.target_path.translate(_ASCII_LOWER), []).append(
            project.target_path
        )
    dupes = sorted(sorted(group) for group in targets.values() if len(group) > 1)
    if dupes:
        raise ConfigError(
            "Duplicate project target path (compared ignoring case: GitLab paths are "
            "case-insensitive): " + "; ".join(", ".join(group) for group in dupes)
        )
    return cfg
