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
  GitOperationError — Transient git failure. Retried automatically (up to 5x;
                      a timeout once).
  DeletionGuardError — A fetch or push would delete too many refs (an emptied,
                      wrong or recreated repository). NOT retried.
  AuthError         — Credential failure. NOT retried; bad creds always fail.
  DiskSpaceError    — Not enough disk space (pre-flight guard, or "No space
                      left on device"). NOT retried. Free up disk and re-run.
  RemoteForbiddenError — The server refused a git operation (HTTP 403). NOT retried.
  RemoteNotFoundError — git says the remote repository does not exist. NOT retried.
  PrerequisiteError — A required tool or capability is missing (git too old,
                      git-lfs not installed). NOT retried.
  UnsafeLfsConfigError — A repository's committed .lfsconfig sets a key
                      gitbit does not allow. NOT retried.
  LockError         — Another gitbit run holds the mirrors directory lock.
  UnsafePathError   — A path gitbit writes to is a symlink, not owned by the
                      user, or of the wrong type. NOT retried.
  GitLabAPIError    — A GitLab REST API call failed or returned bad data.
  OperationCancelled — The run was interrupted (SIGINT / SIGTERM). NOT retried.
  MigrationError    — A GitLab project migration step failed a safety check.
  ForeignJournalError — A project's migration journal belongs to another
                      migration (other paths or servers). NOT retried.

Exception hierarchy:
    GitMirrorError
    ├── ConfigError
    ├── GitOperationError
    ├── DeletionGuardError
    ├── AuthError
    ├── DiskSpaceError
    ├── PrerequisiteError
    │   └── UnsafeGitConfigError
    │       ├── TLSVerificationDisabledError
    │       ├── TLSTrustOverrideError
    │       └── GitUrlRewriteError
    ├── RemoteRejectedError
    ├── RemoteForbiddenError
    ├── RemoteNotFoundError
    ├── UnsafeLfsConfigError
    ├── LockError
    ├── UnsafePathError
    ├── GitLabAPIError
    ├── OperationCancelled
    └── MigrationError
        └── ForeignJournalError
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
    backoff before re-raising; a timeout (the error's __cause__ is
    subprocess.TimeoutExpired) is retried once only.

    Note: Authentication failures raise AuthError (a sibling class, NOT a
    subclass) so the retry decorator can distinguish them and skip retrying.
    """


class DeletionGuardError(GitMirrorError):
    """Raised when a fetch or push would delete too many refs (git_ops deletion guard).

    An emptied, wrong or recreated source repository makes the mirror's
    pruning fetch delete its refs, and the next pruning push then deletes
    them on the destination. Not retried: the same refs would be deleted on
    every attempt. Check the repository; re-run with --allow-deletions if the
    deletions are intended.
    """


class AuthError(GitMirrorError):
    """Raised when authentication fails or cannot be configured.

    Common causes:
      - SSH private key file does not exist or is not readable.
      - The environment variable referenced by token_env is unset or empty.
      - Git reports 'Authentication failed' or 'Permission denied (publickey' in stderr.
      - The remote returns HTTP 401 (an HTTP 403 that names no credential failure
        is RemoteForbiddenError: the server refused the operation itself).

    This exception intentionally bypasses all retry logic. Retrying a bad
    credential will always fail and may trigger rate-limiting or account
    lockouts on the remote. Fix the credential and re-run.
    """


class DiskSpaceError(GitMirrorError):
    """Raised when there is not enough free disk space.

    gitbit checks that at least MIN_FREE_GB (default 1 GB) is available on
    the filesystem that will hold the mirror before running git clone --mirror.
    This prevents partial clones that consume space but leave an unusable,
    corrupted mirror directory behind. It is also raised when git reports
    "No space left on device" for this machine (a server's 'remote:' line
    does not count) and when the disk fills up during a migrate export
    download.

    Not a GitOperationError, so it is never retried: retrying cannot free space.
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


class UnsafeGitConfigError(PrerequisiteError):
    """Base class: git's configuration would make a network operation unsafe.

    Before every git / git-lfs network operation over http(s), gitbit asks
    git — in the operation's environment and directory — which settings
    apply to the URL (git_ops.ensure_tls_verification). A config file
    (~/.gitconfig, /etc/gitconfig or the mirror's own config) that disables
    or re-anchors TLS verification, or rewrites the URL, refuses the
    operation before any request is sent.

    A PrerequisiteError: like a missing tool, it is a condition of this
    machine's configuration — not a credential problem and not transient —
    so it is never retried and callers that handle PrerequisiteError keep
    working.
    """


class TLSVerificationDisabledError(UnsafeGitConfigError):
    """Raised when git's configuration would disable TLS verification for a URL."""


class TLSTrustOverrideError(UnsafeGitConfigError):
    """Raised when git's configuration changes TLS trust or client identity for a URL.

    http.sslCAInfo / sslCAPath / proxySSLCAInfo would let a planted CA make
    "verified" TLS meaningless; sslCert / sslKey / sslCertPasswordProtected /
    sslBackend change the TLS client. gitbit trusts only the system store or
    the configured ca_bundle (passed as GIT_SSL_CAINFO, not as git config).
    """


class GitUrlRewriteError(UnsafeGitConfigError):
    """Raised when a url.<base>.insteadOf / pushInsteadOf rule rewrites a remote URL.

    git (and git-lfs, for its endpoints) would then talk to a different URL
    than the one gitbit checked and holds credentials for.
    """


class RemoteRejectedError(GitMirrorError):
    """Raised when the remote refuses some or all refs of a push.

    Typical causes: a protected branch refuses a forced update or deletion,
    a server-side hook declines the push, GitLab refuses an internal hidden
    ref, or LFS objects referenced by the push are missing on the server.

    Never retried: the server's answer does not change between attempts.
    The message lists every rejected ref with the reason git reported.
    """


class RemoteForbiddenError(GitMirrorError):
    """Raised when the server refuses a git operation with HTTP 403.

    The credentials were accepted (a refused credential is HTTP 401, an
    AuthError), but the server does not allow the operation, e.g. GitLab's
    "You can't push code to an archived project." (lab: a push to an
    archived destination), or a token whose user may not push. The message
    starts with "Permission denied by the server (HTTP 403)" and quotes the
    server's own message line ('remote: ...', cleaned) when git relayed one.

    Never retried: the server's answer does not change between attempts.
    """


class RemoteNotFoundError(GitMirrorError):
    """Raised when git reports that the remote repository does not exist.

    Examples: GitLab's "A repository for this project does not exist yet"
    (a project with no commits), "fatal: repository '<url>' not found" (an
    HTTP 404, e.g. a wiki without pages) or "Repository not found".

    Never retried: the answer is deterministic, so retrying only adds the
    backoff (about 40 s per missing wiki). Not a GitOperationError, so a
    caller that treats a missing repository as empty must catch it
    explicitly.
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


class UnsafePathError(GitMirrorError):
    """Raised when a path gitbit is about to write to is not safe to use.

    gitbit never writes through a symbolic link and never puts its data into
    a directory owned by someone else (see fsutil.py). Common causes:
      - A directory gitbit uses (mirrors_dir, work_dir, ~/.gitbit, ...) or a
        file it writes (lock, state, report, export archive) is a symlink.
      - The directory is owned by another user.
      - A file or directory is in the way where gitbit expects the other.

    Never retried: the condition does not change between attempts. Use the
    real (resolved) path in the configuration, or remove what is in the way.
    """


class GitLabAPIError(GitMirrorError):
    """Raised when a GitLab REST API request fails or returns unexpected data.

    Carries the HTTP status code (None for network-level failures) so callers
    can distinguish "not found" from permission and server errors. For an
    HTTP error answer it also carries the request as '<METHOD> <API path>'
    (e.g. 'POST /projects/6/export') and server_message: the "message" string
    of a JSON object body ({"message": "..."}, GitLab's error format),
    clean()ed, or None when the body is not such an object. Callers that act
    on a specific GitLab answer match these fields, never the free text of
    the exception message (which also echoes the path and the whole body).
    """

    def __init__(
        self,
        message: str,
        status: int | None = None,
        *,
        request: str | None = None,
        server_message: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.request = request
        self.server_message = server_message


class OperationCancelled(GitMirrorError):
    """Raised when the run was interrupted (SIGINT / SIGTERM) and work must stop.

    Raised between stages, while waiting, and by a git command that was
    stopped or never started because of the interruption (see cancel.py).
    Never retried; the project is recorded as interrupted.
    """


class MigrationError(GitMirrorError):
    """Raised when a GitLab project migration step fails or a safety check trips.

    Examples: the destination project is not empty and --force-overwrite was
    not given, the import finished with failed relations, or the source changed
    while the migration was running.
    """


class ForeignJournalError(MigrationError):
    """Raised when a project's migration journal was written for another migration.

    Its source or target path, or a server URL, differs from the configuration
    (journal.Journal.mismatch()). migrate refuses the project, and preflight
    reports the same refusal as an error; the journal never counts as gitbit's
    record of this migration.
    """
