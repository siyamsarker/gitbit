"""
Custom exception hierarchy for gitbit.

All gitbit-specific exceptions inherit from GitMirrorError, which makes it
easy for callers to handle any internal error with a single except clause:

    try:
        sync_repo(...)
    except GitMirrorError as e:
        log_and_exit(e)

Each subclass represents a distinct failure category with different handling:

  ConfigError       — Bad input before any git work starts. Fix the config file.
  GitOperationError — Transient git failure. Retried automatically (up to 5x).
  AuthError         — Credential failure. NOT retried; bad creds always fail.
  DiskSpaceError    — Pre-flight guard triggered. Free up disk before retrying.
  PrerequisiteError — A required tool or capability is missing (git too old,
                      git-lfs not installed). NOT retried.
  UnsafeLfsConfigError — A repository's committed .lfsconfig sets a key
                      gitbit does not allow. NOT retried.
  LockError         — Another gitbit run holds the mirrors directory lock.
  GitLabAPIError    — A GitLab REST API call failed or returned bad data.
  MigrationError    — A GitLab project migration step failed a safety check.

Exception hierarchy:
    GitMirrorError
    ├── ConfigError
    ├── GitOperationError
    ├── AuthError
    ├── DiskSpaceError
    ├── PrerequisiteError
    │   └── TLSVerificationDisabledError
    ├── RemoteRejectedError
    ├── UnsafeLfsConfigError
    ├── LockError
    ├── GitLabAPIError
    └── MigrationError
"""

from __future__ import annotations


class GitMirrorError(Exception):
    """Base class for all gitbit-specific exceptions.

    Catching this type handles any error raised by this package without
    needing to import every subclass individually. Use a subclass when
    you need to distinguish error categories (e.g. auth vs. network).
    """


class ConfigError(GitMirrorError):
    """Raised when the configuration file cannot be loaded or is structurally invalid.

    Common causes:
      - The file path does not exist on disk.
      - The file contains invalid JSON.
      - The JSON structure fails Pydantic schema validation (e.g. a required
        field is missing, 'parallel' is out of the 1–32 range, wrong type).

    This error is raised by load_config() before any network activity begins.
    Fix the config file and re-run; no retry logic applies.
    """


class GitOperationError(GitMirrorError):
    """Raised when a git subprocess command exits with a non-zero return code.

    Covers transient, potentially recoverable failures such as:
      - Network timeout or connection reset mid-transfer.
      - Remote server temporarily unavailable (5xx errors).
      - Protocol-level errors that may succeed on a subsequent attempt.

    This exception is retryable. The tenacity decorator in _retryable_run()
    (git_ops.py) will attempt the same command up to 5 times with exponential
    backoff before re-raising.

    Note: Authentication failures raise AuthError (a sibling class, NOT a
    subclass) so the retry decorator can distinguish them and skip retrying.
    """


class AuthError(GitMirrorError):
    """Raised when authentication fails or cannot be configured.

    Common causes:
      - SSH private key file does not exist or is not readable.
      - The environment variable referenced by token_env is unset or empty.
      - Git reports 'Authentication failed' or 'Permission denied' in stderr.
      - The remote returns HTTP 401 or HTTP 403.

    This exception intentionally bypasses all retry logic. Retrying a bad
    credential will always fail and may trigger rate-limiting or account
    lockouts on the remote. Fix the credential and re-run.
    """


class DiskSpaceError(GitMirrorError):
    """Raised when there is insufficient free disk space to begin a clone.

    gitbit checks that at least MIN_FREE_GB (default 1 GB) is available on
    the filesystem that will hold the mirror before running git clone --mirror.
    This prevents partial clones that consume space but leave an unusable,
    corrupted mirror directory behind.

    Free up disk space and re-run; the clone will restart from scratch.
    """


class PrerequisiteError(GitMirrorError):
    """Raised when a required tool or capability is missing on this machine.

    Common causes:
      - git is older than the minimum version gitbit requires.
      - A repository is configured with lfs=true but git-lfs is not installed.
      - A repository uses Git LFS but lfs=false in the config.

    Never retried: the condition does not change between attempts. Silently
    skipping the step instead would report success while data is missing.
    """


class TLSVerificationDisabledError(PrerequisiteError):
    """Raised when git's configuration would disable TLS verification for a URL.

    Before every git / git-lfs network operation over http(s), gitbit asks
    git (`git config --get-urlmatch http.sslVerify <url>`, in the operation's
    environment and directory) whether TLS verification is on. Some config
    file (~/.gitconfig, /etc/gitconfig or the mirror's own config) turns it
    off for that URL in a way gitbit's forced settings did not override, so
    the operation is refused before any request is sent.

    A PrerequisiteError: like a missing tool, it is a condition of this
    machine's configuration — not a credential problem and not transient —
    so it is never retried and callers that handle PrerequisiteError keep
    working.
    """


class RemoteRejectedError(GitMirrorError):
    """Raised when the remote refuses some or all refs of a push.

    Typical causes: a protected branch refuses a forced update or deletion,
    a server-side hook declines the push, GitLab refuses an internal hidden
    ref, or LFS objects referenced by the push are missing on the server.

    Never retried: the server's answer does not change between attempts.
    The message lists every rejected ref with the reason git reported.
    """


class UnsafeLfsConfigError(GitMirrorError):
    """Raised when a repository's .lfsconfig sets a key gitbit does not allow.

    git-lfs reads settings such as lfs.url from the .lfsconfig file committed
    at HEAD (also in a bare mirror), so anyone who can push to the source
    could redirect LFS transfers — and the credentials sent with them — or
    weaken them. gitbit forces the safe values itself and accepts only an
    allowlist of keys (see git_ops "Git LFS safety"); any other key, or an
    endpoint other than the remote's own, stops LFS commands until the file
    is fixed or removed.

    Never retried: the committed file does not change between attempts.
    """


class LockError(GitMirrorError):
    """Raised when another gitbit process already holds the mirrors directory lock.

    Two concurrent runs against the same mirrors_dir would race on the same
    bare repositories and can corrupt them. Wait for the other run to finish.
    """


class GitLabAPIError(GitMirrorError):
    """Raised when a GitLab REST API request fails or returns unexpected data.

    Carries the HTTP status code (None for network-level failures) so callers
    can distinguish "not found" from permission and server errors.
    """

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class MigrationError(GitMirrorError):
    """Raised when a GitLab project migration step fails or a safety check trips.

    Examples: the destination project is not empty and --force-overwrite was
    not given, the import finished with failed relations, or the source changed
    while the migration was running.
    """
