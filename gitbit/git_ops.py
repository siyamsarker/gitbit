"""
Core Git subprocess wrappers for gitbit.

This is the only module in the project that spawns git as a child process.
Keeping all subprocess calls here provides a single place to enforce security
and reliability invariants that must hold for every git operation.

Security guarantees
-------------------
  shell=False always
      Every git child receives a list of arguments, never a string with
      shell=True. This prevents shell injection attacks even if a URL or
      path contains shell metacharacters.

  Interruptible, no orphans
      Every git child runs in its own session (_execute via cancel.spawn), so
      Ctrl-C / SIGTERM is handled by gitbit (cancel.py): the child's whole
      process group gets SIGTERM, then SIGKILL after a grace period, and the
      command raises OperationCancelled (never retried). A timeout kills the
      whole group too.

  No credentials in URLs
      Tokens are supplied through an env-scoped credential helper (auth.py),
      so URLs passed here are clean and nothing secret is stored in a mirror's
      .git/config. As a backstop every message is passed through
      redact.redact(), and redact_args masks given argument positions.

  No terminal control from servers
      git relays server text ('remote: ...') and echoes URLs and paths on
      stderr. Every message built from git output, a URL or a command line
      goes through redact.clean(): terminal control sequences (CSI, OSC,
      ...) and control characters are removed first, then secrets masked
      (in that order, so a token split by escape codes is still masked).
      The cleaned stderr is then cut to redact.MAX_UNTRUSTED_TEXT (head and
      tail kept) for the message, since a server can make git relay any
      amount of text; failures are classified on all of it.

  No option injection
      Every URL or path that comes from configuration or a server is passed
      after '--' (clone's init, remote set-url, push, ls-remote, the guard's
      ls-remote --get-url / config --get-urlmatch, lfs push, symbolic-ref),
      so a value such as '--upload-pack=<cmd>' is a repository name to
      git, never an option (proven with real git in
      tests/test_git_injection.py; config.remote_url_problem() refuses such
      values earlier). `git config --file <path>` needs no '--': --file
      always consumes the next argument. auth.build_auth_env() allows only
      the https, http and ssh transports, plus file for a local remote
      (ext:: would run a command).

  Pinned to the mirror
      A command run in a repository (_run_command's cwd: a mirror, or a clone's
      staging repository) gets GIT_DIR=<that directory>, so git and git-lfs
      (which honours GIT_DIR too, proven in tests/test_git_integration.py)
      never search the parent directories for a repository; GIT_WORK_TREE,
      GIT_OBJECT_DIRECTORY, GIT_COMMON_DIR and the other repository-location
      variables (_REPO_LOCATION_VARS) of the caller's environment are dropped. Without it, a
      '<mirrors>/<name>' that is not a repository (an empty folder) inside
      another repository's work tree made git fetch into, prune and push that
      enclosing repository. check_mirror() also refuses such a directory
      before an existing mirror is used, with a clear message.

  No interactive prompts
      stdin is /dev/null, and auth.build_auth_env() sets GIT_TERMINAL_PROMPT=0
      and SSH BatchMode, so a missing credential fails fast instead of hanging.

Reliability guarantees
----------------------
  Retry with exponential backoff + jitter (_retryable_run)
      Network operations (clone, fetch, push, LFS) retry GitOperationError up
      to 5 times. Wait time starts at 4s, doubles each attempt up to 60s, with
      0-3s random jitter to prevent thundering-herd when many repos fail.
      A timeout is retried once only, and only as the first retry (_should_retry):
      one stalled connection does not fail a run, but a step that simply takes
      longer than `timeout` costs at most 2 x timeout instead of 5 x timeout
      plus backoff (~5 h with the default 3600 s).

  Fast-fail for errors that never succeed on retry
      AuthError (bad credentials), RemoteForbiddenError (the server refuses
      the operation with HTTP 403, e.g. a push to an archived GitLab
      project), RemoteRejectedError (protected branch,
      declined hook, hidden ref), RemoteNotFoundError (git or GitLab
      confirms the repository does not exist: see _NOT_FOUND_RE),
      PrerequisiteError (git/git-lfs missing) and DiskSpaceError (git reports
      "No space left on device" on this machine; a server's 'remote:' line
      saying so does not count) are siblings of GitOperationError, so the
      retry decorator ignores them.

  Atomic clones
      clone_mirror() builds the mirror in '<mirrors>/.partial/<name>' and
      renames it into place only after git succeeds. An interrupted clone
      never looks like a valid mirror. It is `git clone --mirror` done in
      steps (init, configure, guard, fetch, HEAD) so the TLS guard sees the
      new repository's config. Names cannot start with '.', so the staging
      area never collides with a repository (gitbit < 0.5 used
      '<name>.partial', the directory of a repository named 'x.partial').
      '.partial' is gitbit's own: created, or tightened, to 0700 (secure_mkdir).

  Disk space pre-flight
      check_disk_space() is called before git clone --mirror.

  Deletion guard (_check_fetch_deletions, _push_preview)
      The pruning fetch and push make one side exactly like the other, so an
      emptied, wrong or recreated source would delete every ref of the mirror
      and, on the next push, of the destination. Before an existing mirror is
      fetched, its refs (local_refs) are compared with the source's
      (ls_remote); only refs outside exclude_refs count (those are never
      pushed or pruned on the destination, and GitLab creates and removes
      them on its own, e.g. refs/pipelines/<id> while a pipeline runs).
      Before a push, the push itself is previewed (_push_preview: the same
      command with --dry-run --porcelain): its '-' lines are the deletions and
      every destination ref it lists is the total. That is exactly what the
      push can see and delete - not refs a server hides from pushes
      (receive.hideRefs: GitHub/Gitea refs/pull/*, Bitbucket
      refs/pull-requests/*), which ls-remote would list. A forced update ('+')
      counts as a deletion when the old destination commit shares no history
      with the new one in the mirror (git merge-base), or is not in the mirror:
      a recreated source rewrites its few remaining refs to unrelated history,
      which loses the old commits as surely as deleting them. A rebase or amend
      shares history and does not count. The fetch cannot check this before it
      runs (the new commits are not there yet), so it counts deletions only:
      the push protects the destination, not the mirror. If the preview
      itself (the write channel, as the push) answers that the repository does
      not exist - also GitLab's "could not be found or you don't have
      permission" (_gitlab_not_found), e.g. for a project push-to-create will
      make - the push runs WITHOUT --prune and WITHOUT forcing ('refs/*:refs/*'):
      a repository that does not exist has nothing to prune or rewrite, and a
      false not-found (spoofed, transient) can then delete or rewrite nothing
      (git rejects a diverged ref); the next run is guarded again. The step is refused
      (DeletionGuardError, not retried) when it would delete (push: or replace
      with unrelated history) more than half of that side's refs AND at least
      _GUARD_MIN_DELETIONS (10) of them or all of them - an emptied source (no
      refs at all) is the "all" case.
      Ordinary clean-ups (some merged branches) stay below that; a different
      repository behind the URL replaces the ref set wholesale. allow_deletions
      (--allow-deletions) skips the guard for a run; a dry run and a first
      clone never run it. It is best effort: refs that change between the
      ls-remote and the fetch or push are not seen.

Git LFS safety
--------------
  git-lfs reads part of its configuration from the .lfsconfig file committed
  at HEAD — also in a bare mirror (proven in tests/test_git_integration.py).
  Anyone able to push to the source could therefore point LFS at their own
  server (lfs.url, ...), make transfers incomplete, or change how
  credentials are sent. Two independent controls:

  1. Forced settings (lfs_env). Every LFS command runs with these
     GIT_CONFIG_* entries. git-lfs reads everything `git config -l` lists
     (environment entries included) and "Settings from Git configuration
     files override the .lfsconfig file" — see
     https://github.com/git-lfs/git-lfs/blob/main/docs/man/git-lfs-config.adoc
     (also proven with real git-lfs in the tests):
       lfs.url, lfs.pushurl, remote.origin.lfsurl, remote.origin.lfspushurl
           = lfs_endpoint(remote URL), the endpoint git-lfs server discovery
           derives (https://github.com/git-lfs/git-lfs/blob/main/docs/api/
           server-discovery.md): '<url without trailing / and .git>.git/info/lfs'
           for http(s); the remote URL itself for ssh:// and scp-like remotes
           (git-lfs then keeps using ssh git-lfs-authenticate discovery — an
           https lfs.url would silently drop it); file://<absolute path> for
           local paths and the file:// URL itself for file:// remotes.
       lfs.fetchinclude = lfs.fetchexclude = ""   (fetch everything)
       lfs.allowincompletepush = lfs.skipdownloaderrors = false

  2. Fail-closed .lfsconfig allowlist (check_lfsconfig). Before every LFS
     command the keys of HEAD:.lfsconfig are read; any key outside this list
     raises UnsafeLfsConfigError. The list is the subset of the keys git-lfs
     honours from .lfsconfig (git-lfs-config(5), "LFSCONFIG" section) that is
     harmless for a mirror:
       lfs.fetchinclude, lfs.fetchexclude, lfs.allowincompletepush,
       lfs.skipdownloaderrors   — allowed because they are forced (1),
       lfs.locksverify          — only controls the lock check of git-lfs's
                                  pre-push hook, which mirrors never install,
       lfs.url, lfs.pushurl, remote.<name>.lfsurl, remote.<name>.lfspushurl
                                — only when the value equals the forced
                                  endpoint or the server-discovery https
                                  endpoint of the remote (exact string).
     Rejected: lfs.<url>.access (changes how credentials are sent),
     lfs.gitprotocol (not documented, so not verified harmless), and every
     other key — e.g. lfs.standalonetransferagent, lfs.customtransfer.*,
     lfs.extension.* (run programs; git-lfs ignores them in .lfsconfig, but
     their presence is suspicious) and url.*.insteadof.

Public API (called by sync.py / verify.py)
-------------------------------------------
  ensure_git_version() — require git >= MIN_GIT_VERSION
  clone_mirror()       — `git clone --mirror` equivalent, guarded (atomic)
  fetch_mirror()       — git fetch --prune origin '+refs/*:refs/*'
  push_mirror()        — git push --prune '+refs/*:refs/*' minus excluded refs
  ensure_lfs()         — require git-lfs
  check_lfsconfig()    — refuse a committed .lfsconfig with disallowed keys
  lfs_endpoint()       — the LFS endpoint gitbit forces for a remote
  lfs_env()            — environment with LFS endpoint and safety settings forced
  lfs_fetch_all()      — git lfs fetch --all origin
  lfs_push_all()       — git lfs push --all <dest>
  uses_lfs()           — detect LFS filters at branch/tag tips
  ls_remote()          — refs advertised by a remote
  check_mirror()       — refuse a '<mirrors>/<name>' that is not a bare repository
  local_refs()         — refs stored in a local mirror
  fsck_mirror()        — git fsck --full --no-dangling
  gc_mirror()          — git gc --auto (best-effort, non-fatal)
  check_disk_space()   — pre-flight disk space guard
  lfs_available()      — probe whether git-lfs is installed
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess  # nosec B404 # gitbit drives git and git-lfs; see _run_command()
import tempfile
from pathlib import Path
from typing import Any, Callable, Optional, Sequence, TypeVar
from urllib.parse import urlsplit

from tenacity import (
    RetryCallState,
    Retrying,
    before_sleep_log,
    stop_after_attempt,
    wait_exponential,
    wait_random,
)

from . import cancel
from .auth import add_git_config, forced_git_config, redirect_policy
from .config import DEFAULT_EXCLUDED_REFS
from .exceptions import (
    AuthError,
    DeletionGuardError,
    DiskSpaceError,
    GitMirrorError,
    GitOperationError,
    GitUrlRewriteError,
    OperationCancelled,
    PrerequisiteError,
    RemoteForbiddenError,
    RemoteNotFoundError,
    RemoteRejectedError,
    TLSTrustOverrideError,
    TLSVerificationDisabledError,
    UnsafeLfsConfigError,
    UnsafePathError,
)
from .fsutil import secure_mkdir, size_text
from .redact import clean, truncate

logger = logging.getLogger(__name__)

# Minimum free disk space required before starting a git clone --mirror.
# 1 GB (10**9 bytes) is a conservative lower bound; real repositories vary widely
# in size.
MIN_FREE_GB = 1.0

# GIT_CONFIG_COUNT (used to pass the credential helper without touching any
# config file) was added in git 2.31. Negative refspecs need 2.29.
MIN_GIT_VERSION = (2, 31)

# Refspec that maps every ref to the same name; '+' forces non-fast-forward
# updates so the destination always ends up identical to the source.
MIRROR_REFSPEC = "+refs/*:refs/*"

# Directory (inside the mirrors directory) where a clone is written before it
# is renamed into place. Repository names cannot start with '.'.
PARTIAL_DIR = ".partial"

# Deletion guard (_refuse_deletions): a fetch or push that would delete more than
# half of the refs of the side it changes, and at least this many of them (or all
# of them), is refused unless allow_deletions is set.
_GUARD_MIN_DELETIONS = 10

# Environment variables that tell git where a repository's parts are, or where to
# search for one (git(1), "The Git Repository"). Never passed to a command run in a
# mirror (_run_command with cwd): only GIT_DIR=<the mirror> is.
_REPO_LOCATION_VARS = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_NAMESPACE",
        "GIT_CEILING_DIRECTORIES",
        "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    }
)

# Ref names shown as examples in a DeletionGuardError message.
_GUARD_EXAMPLES = 5

# An abbreviated or full object id as git prints it (rev-parse --disambiguate
# needs at least 4 hex digits; SHA-256 ids have 64).
_OBJECT_PREFIX_RE = re.compile(r"[0-9a-f]{4,64}")  # used with fullmatch()

# Suffix gitbit < 0.5 used for the staging directory ('<name>.partial').
_LEGACY_PARTIAL_SUFFIX = ".partial"


def partial_path(local_dir: str) -> str:
    """Staging directory of a clone into local_dir: '<parent>/.partial/<name>'."""
    parent, name = os.path.split(os.path.normpath(local_dir))
    return os.path.join(parent, PARTIAL_DIR, name)


def _remove_partial(partial: str) -> None:
    """Delete a staging directory; a symlink found there is unlinked, never followed."""
    if os.path.islink(partial):
        os.unlink(partial)
    else:
        shutil.rmtree(partial, ignore_errors=True)


# Lowercase substrings matched against git's stderr to classify a failure as
# an authentication error rather than a generic/transient git error.
_AUTH_FAILURE_PATTERNS = (
    "authentication failed",
    "permission denied (publickey",
    "could not read username",
    "invalid username or password",
    "remote: invalid username or password",
    "fatal: could not read password",
    "http basic: access denied",
    "the requested url returned error: 401",
)

# git's line for an HTTP 403 answer. The credentials were accepted but the
# server refuses the operation (GitLab: "You can't push code to an archived
# project.", lib/gitlab/git_access.rb; lab, 19.1): RemoteForbiddenError, never
# retried. Checked after _AUTH_FAILURE_PATTERNS, so a 403 that names a
# credential failure stays an AuthError.
_FORBIDDEN_PATTERN = "the requested url returned error: 403"

# What git relays of a text/plain HTTP error body: one 'remote: <line>' per line.
_REMOTE_PREFIX = "remote:"

# Characters of the server's message kept in a RemoteForbiddenError's first line.
_SERVER_MESSAGE_LIMIT = 200

# git's answer when the protocol allowlist (auth._allow_protocols) refuses a
# transport: "fatal: transport 'ext' not allowed". Never retried.
_TRANSPORT_REFUSED_RE = re.compile(r"transport '[^']*' not allowed")

# Lines (lowercased) that confirm the remote repository does not exist. The
# same on every attempt, so RemoteNotFoundError is raised and never retried.
# Anchored to whole fatal:/remote: lines, exactly as git and GitLab print them:
#   remote: A repository for this project does not exist yet.  (GitLab: a
#       project without commits; seen in the lab)
#   fatal: repository '<url>/' not found  (git's http transport on HTTP 404,
#       e.g. a GitLab wiki without pages; gitbit always sends credentials, so
#       GitLab answers 401, not 404, when they are refused)
#   fatal: '<path>' does not appear to be a git repository  (git on a local
#       path or a plain ssh server)
# NOT confirmed (stays a GitOperationError): GitLab's "The project you were
# looking for could not be found or you don't have permission to view it." -
# it is also the answer when the token may not read the project - so any
# stderr containing it is never a not-found, whatever else it says.
_NOT_FOUND_RE = re.compile(
    r"^(?:remote: a repository for this project does not exist yet\.?"
    r"|fatal: repository '[^'\n]*' not found"
    r"|fatal: '[^'\n]*' does not appear to be a git repository)\s*$",
    re.MULTILINE,
)
_NOT_FOUND_AMBIGUOUS = "could not be found or you don't have permission"

# Lowercase substrings that mean the remote received the push and refused it.
# Retrying cannot change the outcome, so these fail immediately.
_REJECTION_PATTERNS = (
    "[remote rejected]",
    "! [rejected]",
    "pre-receive hook declined",
    "deny updating a hidden ref",
    "protected branch",
    "lfs objects are missing",
)

# .lfsconfig keys that choose where git-lfs sends LFS traffic (git-lfs-config(5)).
# `git config --list` prints section and variable names lowercased.
_LFS_ENDPOINT_KEY_RE = re.compile(
    r"lfs\.(url|pushurl)|remote\..+\.(lfsurl|lfspushurl)"
)  # fullmatch

# .lfsconfig keys accepted with any value (see "Git LFS safety" above).
_LFSCONFIG_ALLOWED_KEYS = frozenset(
    {
        "lfs.fetchinclude",
        "lfs.fetchexclude",
        "lfs.allowincompletepush",
        "lfs.skipdownloaderrors",
        "lfs.locksverify",
    }
)

# Forced for every LFS command, after the endpoint keys (see "Git LFS safety").
_LFS_SAFETY_CONFIG = (
    ("lfs.fetchinclude", ""),
    ("lfs.fetchexclude", ""),
    ("lfs.allowincompletepush", "false"),
    ("lfs.skipdownloaderrors", "false"),
)

# scp-like git remote: [user@]host:path, with no slash before the colon.
_SCP_LIKE_RE = re.compile(r"^(?:[^@/]+@)?([^/:]+):")

_GIT_VERSION_RE = re.compile(r"git version (\d+)\.(\d+)(?:\.(\d+))?")

# strerror(ENOSPC), the same on Linux and macOS, lowercased. git prints it for a
# write that failed on this machine ("unable to write file ...", "write error"):
# retrying cannot free space, so that is a DiskSpaceError (_local_no_space). On a
# line of server text it must not decide that a failure is permanent (a server
# could send it at will); that stays an ordinary, retried GitOperationError - a
# full server disk fails fast, so retrying costs only the backoff. Known limit:
# over ssh the server's own stderr reaches git's stderr without a prefix, so an
# ssh server can still make its own repository's failure permanent (one
# repository fails without retries; nothing is deleted or changed). Matching
# git's local wording instead would not close that: a server can send the same
# words.
_NO_SPACE_PATTERN = "no space left on device"

# Lowercased line prefixes of server text in git's stderr: sideband and HTTP
# error bodies ('remote: ...') and a protocol ERR packet ('fatal: remote error: ...').
_SERVER_TEXT_PREFIXES = (_REMOTE_PREFIX, "fatal: remote error:")


def _local_no_space(stderr_lower: str) -> bool:
    """True if a line of git's own (not server text) reports ENOSPC.

    A linear scan; git starts every line it relays from the server with
    'remote:' (also after a carriage return, which _decoded turns into a
    line break) and an ERR packet with 'fatal: remote error:'.
    """
    return any(
        _NO_SPACE_PATTERN in line and not line.startswith(_SERVER_TEXT_PREFIXES)
        for line in stderr_lower.split("\n")
    )


def _timed_out(error: BaseException | None) -> bool:
    """True for the GitOperationError _run_command raises when git timed out."""
    return isinstance(error, GitOperationError) and isinstance(
        error.__cause__, subprocess.TimeoutExpired
    )


def _should_retry(state: RetryCallState) -> bool:
    """Retry a GitOperationError; a timeout only when it ended the first attempt."""
    error = state.outcome.exception() if state.outcome is not None else None
    if _timed_out(error):
        return state.attempt_number == 1
    return isinstance(error, GitOperationError)


_RETRY_POLICY: dict[str, Any] = dict(
    stop=stop_after_attempt(5),
    wait=wait_exponential(multiplier=2, min=4, max=60) + wait_random(0, 3),
    retry=_should_retry,
    before_sleep=before_sleep_log(logger, logging.WARNING),
    reraise=True,
)

_T = TypeVar("_T")


def _with_retry(fn: Callable[[], _T]) -> _T:
    """Call fn under _RETRY_POLICY (retries GitOperationError only; a timeout once)."""
    return Retrying(**_RETRY_POLICY)(fn)


def _stderr_text(result: subprocess.CompletedProcess[str]) -> str:
    """A failed command's stderr, safe for a message: terminal control removed,
    secrets masked, then capped (git relays any amount of server text).

    Cleaned before it is cut, so the cut can never split a secret into pieces
    that clean() would no longer recognise (clean() is linear-time).
    """
    return truncate(clean(result.stderr.strip()))


def _server_message(stderr: str) -> str:
    """': "<first line the server sent>"' from cleaned git stderr, or '' if none.

    git relays a text/plain HTTP error body as 'remote: ' lines; the first
    non-empty one is the server's own reason (e.g. GitLab's "You can't push
    code to an archived project."). `stderr` is already clean()ed (secrets
    masked, terminal control removed), so cutting the line to
    _SERVER_MESSAGE_LIMIT characters keeps the message on one line and
    cannot expose part of a secret.
    """
    # A plain scan, linear in len(stderr) - no regex: git relays the whole
    # error body (any size), and a pattern such as '(\S.*?)\s*$' backtracks
    # quadratically on a long blank run inside a line (review: 40 000 blanks
    # took 3.9 s). Each line is looked at once; the scan stops at the first
    # 'remote:' line with text.
    start, size = 0, len(stderr)
    while start < size:
        end = stderr.find("\n", start)
        if end < 0:
            end = size
        if stderr.startswith(_REMOTE_PREFIX, start, end):
            line = stderr[start + len(_REMOTE_PREFIX) : end].strip()
            if line:
                if len(line) > _SERVER_MESSAGE_LIMIT:
                    line = line[:_SERVER_MESSAGE_LIMIT] + "..."
                return f': "{line}"'
        start = end + 1
    return ""


def _execute(
    cmd: list[str],
    *,
    cwd: str | None,
    env: dict[str, str] | None,
    stdin: int,
    capture_output: bool,
    text: bool,
    errors: str,
    timeout: int,
) -> subprocess.CompletedProcess[str]:
    """subprocess.run() for git, with the child in its own session (cancel.spawn).

    Same arguments and result as subprocess.run(). The child (and every
    process it starts: git-remote-https, ssh, upload-pack, git-lfs, ...) is a
    process group of its own, so cancel.request() can stop the whole group
    on Ctrl-C / SIGTERM, and a timeout or any exception here kills the whole
    group, not only git itself.

    Raises:
        OperationCancelled:        An interruption was requested before the start.
        subprocess.TimeoutExpired: The command ran longer than `timeout`.
        FileNotFoundError:         The executable does not exist.
    """
    # Output goes to unlinked temporary files, not pipes: git is then waited
    # for without being reaped (cancel.wait_exit), so its process group can
    # still be killed safely before reap() — and no pipe can fill up.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        process = cancel.spawn(
            cmd,
            cwd=cwd,
            env=env,
            stdin=stdin,
            stdout=out if capture_output else None,
            stderr=err if capture_output else None,
        )
        try:
            if cancel.requested():  # requested while it was starting
                cancel.kill_group(process)
            try:
                exited = cancel.wait_exit(process, timeout)
            except BaseException:  # KeyboardInterrupt (no handlers installed), ...
                cancel.kill_group(process)
                cancel.reap(process)
                raise
            if not exited or cancel.requested():
                # Timed out, or interrupted: kill the whole group — also a
                # grandchild that ignores SIGTERM — while git is un-reaped.
                cancel.kill_group(process)
            cancel.reap(process)
        finally:
            cancel.release(process)
        if not exited:
            raise subprocess.TimeoutExpired(cmd, timeout)
        stdout, stderr = (_decoded(f, text, errors) if capture_output else None for f in (out, err))
    return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)


def _decoded(fh: Any, text: bool, errors: str) -> Any:
    """A captured output file's content: bytes, or text with universal newlines."""
    fh.seek(0)
    data = fh.read()
    if not text:
        return data
    return data.decode("utf-8", errors=errors).replace("\r\n", "\n").replace("\r", "\n")


def _run_command(
    cmd: list[str],
    *,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 300,
    dry_run: bool = False,
    redact_args: set[int] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Execute a git command as a subprocess and return the completed result.

    This is the lowest-level command runner. All git calls in this module pass
    through here. It enforces the non-negotiable invariants:

      - shell=False at all times; stdin is /dev/null.
      - Sensitive values are masked in log output and exception messages.
      - In dry-run mode the command is logged but never executed.
      - Non-zero exit codes raise AuthError (auth failures), RemoteForbiddenError
        (HTTP 403: the server refuses the operation), RemoteRejectedError
        (refused pushes), DiskSpaceError (no space left on device) or
        GitOperationError (everything else).
      - Timeouts and missing executables are wrapped into GitOperationError.

    Args:
        cmd:         The command and arguments as a list. Never a shell string.
        cwd:         The repository the command runs in (a mirror, or a clone's
                     staging repository): the working directory and GIT_DIR.
        env:         Full environment dict for the subprocess. When None, the
                     subprocess inherits the current process environment.
        timeout:     Seconds to wait before killing the process and raising
                     GitOperationError. Defaults to 300 s (5 minutes).
        dry_run:     When True, log the command at INFO level and return a
                     synthetic success result without spawning a process.
        redact_args: Zero-based argument indices to replace with '***' in
                     log output and error messages.
        check:       When False, a non-zero exit code is returned to the
                     caller instead of raising.

    Returns:
        subprocess.CompletedProcess with stdout and stderr as decoded strings.

    Raises:
        AuthError:           Non-zero exit and stderr matches an auth pattern.
        RemoteForbiddenError: Non-zero exit and git reports HTTP 403 (no auth pattern).
        RemoteNotFoundError: Non-zero exit and the remote repository does not exist.
        RemoteRejectedError: Non-zero exit and the remote refused the push.
        DiskSpaceError:      Non-zero exit and git reports no space left on device
                             on this machine (not on a 'remote:' line).
        PrerequisiteError:   git refused the transport (protocol allowlist).
        GitOperationError:   Any other non-zero exit, a timeout, or a missing
                             executable.
    """
    # Build a display-safe copy of the command by masking sensitive argument
    # positions. This copy is only used for logging; the original cmd is passed
    # to subprocess.run() unchanged.
    display_cmd = list(cmd)
    if redact_args:
        for i in redact_args:
            if i < len(display_cmd):
                display_cmd[i] = "***"
    display = clean(" ".join(display_cmd))
    logger.debug("Running: %s (cwd=%s)", display, cwd)

    if dry_run:
        logger.info("[DRY-RUN] Would run: %s", display)
        return subprocess.CompletedProcess(cmd, 0, "", "")
    if cwd is not None:
        # Pin git (and git-lfs) to the repository in cwd: without GIT_DIR, a cwd
        # that is not a repository makes git search the parent directories and act
        # on whatever repository encloses it (see "Pinned to the mirror"). Variables
        # that would point it at another work tree, object store or common dir are
        # dropped, whatever the caller's environment holds.
        base = os.environ if env is None else env
        env = {key: value for key, value in base.items() if key not in _REPO_LOCATION_VARS}
        env["GIT_DIR"] = os.path.abspath(cwd)

    try:
        result = _execute(
            cmd,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,  # Never let git read from the terminal
            capture_output=True,  # Capture stdout and stderr separately
            text=True,  # Decode output as UTF-8 strings
            errors="replace",  # Never crash on non-UTF-8 ref names/output
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        raise GitOperationError(f"Command timed out after {timeout}s: {display}") from e
    except FileNotFoundError as e:
        raise GitOperationError(f"Executable not found: {cmd[0]}") from e
    if result.returncode != 0 and cancel.requested():
        # Stopped by the interruption (cancel.request() signals its group).
        raise OperationCancelled(f"interrupted ({cancel.signal_name()}): {display}")

    if result.returncode != 0 and check:
        raise _command_error(result, display)

    return result


def _command_error(result: subprocess.CompletedProcess[str], display: str) -> GitMirrorError:
    """The exception for a failed git command, classified from its stderr."""
    # Classify on all of stderr (a pattern may be in the part the message
    # leaves out); only the message is capped.
    stderr = clean(result.stderr.strip())
    stderr_lower = stderr.lower()
    detail = f"(exit {result.returncode}): {display}\nstderr: {truncate(stderr)}"
    # AuthError and RemoteRejectedError are siblings of GitOperationError
    # (not subclasses), so the retry policy does NOT catch them — they
    # propagate immediately, skipping all retry attempts.
    if _TRANSPORT_REFUSED_RE.search(stderr_lower):
        # auth.build_auth_env()'s protocol allowlist: the same on every attempt.
        return PrerequisiteError(
            "git refused the remote's transport (gitbit allows https, http and ssh, "
            f"and file for a local remote) {detail}"
        )
    if any(p in stderr_lower for p in _AUTH_FAILURE_PATTERNS):
        return AuthError(f"Authentication failed {detail}")
    if _FORBIDDEN_PATTERN in stderr_lower:
        return RemoteForbiddenError(
            f"Permission denied by the server (HTTP 403){_server_message(stderr)} {detail}"
        )
    if any(p in stderr_lower for p in _REJECTION_PATTERNS):
        return RemoteRejectedError(f"Remote rejected the push {detail}")
    if _NOT_FOUND_RE.search(stderr_lower) and _NOT_FOUND_AMBIGUOUS not in stderr_lower:
        return RemoteNotFoundError(f"Remote repository not found {detail}")
    if _local_no_space(stderr_lower):
        return DiskSpaceError(
            f"No space left on device on this machine; free disk space and re-run {detail}"
        )
    return GitOperationError(f"Command failed {detail}")


def git_version() -> tuple[int, int, int]:
    """Return the installed git version as (major, minor, patch).

    Raises:
        PrerequisiteError: If git is missing or its version cannot be parsed.
    """
    try:
        out = _run_command(["git", "--version"], timeout=30).stdout
    except GitOperationError as e:
        raise PrerequisiteError(f"git is not available: {e}") from e
    m = _GIT_VERSION_RE.search(out)
    if not m:
        raise PrerequisiteError(f"Could not parse git version from: {out.strip()!r}")
    return int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)


def ensure_git_version(minimum: tuple[int, int] = MIN_GIT_VERSION) -> None:
    """Raise PrerequisiteError unless the installed git is at least `minimum`."""
    found = git_version()
    if found[:2] < minimum:
        raise PrerequisiteError(
            f"git {minimum[0]}.{minimum[1]} or later is required, found "
            f"{'.'.join(map(str, found))}"
        )


def check_disk_space(path: str, min_gb: float = MIN_FREE_GB) -> None:
    """Verify sufficient free disk space exists before starting a clone.

    Walks up the directory tree from path until it finds an existing ancestor,
    then queries disk usage on that filesystem. This correctly handles the case
    where the target directory (or its parent mirrors_dir) does not yet exist.

    Args:
        path:   The target path for the clone. Does not need to exist.
        min_gb: Minimum required free space in decimal gigabytes (10**9 bytes,
                as fsutil.size_text shows them). Defaults to MIN_FREE_GB.

    Raises:
        DiskSpaceError: If the filesystem that would contain path has less than
                        min_gb free at the time of the check.
    """
    # Walk up to find the first existing directory to query disk usage on.
    parent = Path(path)
    while not parent.exists():
        parent = parent.parent
    usage = shutil.disk_usage(str(parent))
    needed = round(min_gb * 10**9)  # whole bytes: 3.3 GB is 3300000000, never a float above
    if usage.free < needed:
        raise DiskSpaceError(
            f"Insufficient disk space at {parent}: {size_text(usage.free)} free, "
            f"need {size_text(needed, up=True)}"
        )


def lfs_available() -> bool:
    """Check whether git-lfs is installed and functional on this system.

    Returns:
        True if 'git lfs version' exits 0. False if the command is not found,
        times out, or returns a non-zero exit code.
    """
    try:
        result = subprocess.run(  # nosec B603, B607 # fixed argv; git from PATH as everywhere
            ["git", "lfs", "version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
        )
        return result.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def ensure_lfs() -> None:
    """Raise PrerequisiteError if git-lfs is not installed.

    LFS steps must never be skipped silently: a mirror without its LFS objects
    would be reported as successful while file contents are missing.
    """
    if not lfs_available():
        raise PrerequisiteError(
            "git-lfs is required for this repository (lfs=true) but is not installed"
        )


def _retryable_run(
    cmd: list[str],
    *,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 300,
    dry_run: bool = False,
    redact_args: set[int] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Wrap _run_command with tenacity retry logic for transient failures.

    Retry schedule (approximate, before jitter):
      Attempt 1: immediate
      Attempt 2: ~4s wait
      Attempt 3: ~8s wait
      Attempt 4: ~16s wait
      Attempt 5: ~32s wait (capped at 60s)

    Only GitOperationError is retried, and a timeout only once (when the
    first attempt timed out). AuthError, RemoteForbiddenError,
    RemoteRejectedError, DiskSpaceError and PrerequisiteError propagate
    immediately after the first attempt.

    Raises:
        AuthError / RemoteForbiddenError / RemoteRejectedError / DiskSpaceError:
                           Immediately on the first occurrence.
        GitOperationError: After all 5 retry attempts have been exhausted, or a
                           timeout of a retry.
    """
    return _with_retry(
        lambda: _run_command(
            cmd,
            cwd=cwd,
            env=env,
            timeout=timeout,
            dry_run=dry_run,
            redact_args=redact_args,
        )
    )


# What `git clone --mirror` writes for origin, in the same order (verified
# against real git in tests/test_git_integration.py::TestCloneMirrorParity).
def _mirror_remote_config(src_url: str) -> list[tuple[str, str]]:
    """The origin settings `git clone --mirror` writes.

    tagopt=--no-tags is written by newer git (2.54) but not by older (Debian's
    2.47.3); gitbit always writes it, so a mirror's config does not depend on
    the git version. It only turns off tag auto-following: the refspec
    '+refs/*:refs/*' fetches (and with --prune removes) every tag explicitly,
    so the mirrored tags are exactly the source's either way.
    """
    return [
        ("remote.origin.url", src_url),
        ("remote.origin.tagopt", "--no-tags"),
        ("remote.origin.fetch", MIRROR_REFSPEC),
        ("remote.origin.mirror", "true"),
    ]


def clone_mirror(
    src_url: str,
    local_dir: str,
    *,
    env: dict[str, str],
    timeout: int,
    dry_run: bool,
) -> None:
    """Create a bare mirror of a remote repository in a local directory.

    Equivalent to `git clone --mirror <src_url> <local_dir>`, done in steps
    so the TLS guard can inspect the new repository before any network
    access. `git clone` evaluates conditional includes (`includeIf
    "gitdir:..."`, `includeIf "hasconfig:remote.*.url:..."`) against the
    repository it creates, which no check outside that repository can see.
    So, inside <partial> = partial_path(local_dir) ('<mirrors>/.partial/<name>'):

        git init -q --bare -- <partial>
        git config -- remote.origin.{url,tagopt,fetch,mirror} ...   (as clone writes)
        ensure_tls_verification(src_url, cwd=<partial>)
        git fetch --prune origin '+refs/*:refs/*'
        git ls-remote --symref origin HEAD  ->  git symbolic-ref -- HEAD <ref>

    and <partial> is renamed to local_dir once all of it succeeds.
    The result has the same refs, HEAD and origin configuration as a mirror
    clone (every branch, tag, note, replace ref and host-specific ref). HEAD
    is left at git init's default when the source advertises no HEAD symref.
    Any staging directory left by an interrupted earlier attempt is deleted
    before each attempt, so a killed clone can always be retried. A legacy
    '<local_dir>.partial' (gitbit < 0.5) is only reported, never deleted: it
    may be the mirror of a repository named that way.

    Raises:
        DiskSpaceError:           If free space at local_dir is below MIN_FREE_GB.
        UnsafePathError:          If '.partial' is a symlink or not private.
        UnsafeGitConfigError:     If git config would make the fetch unsafe.
        AuthError:                If git reports an authentication failure.
        RemoteForbiddenError: If the server refuses it (HTTP 403).
        GitOperationError:        If a step fails after all retry attempts.
    """
    check_disk_space(local_dir, MIN_FREE_GB)
    partial = partial_path(local_dir)
    fetch_cmd = ["git", "fetch", "--prune", "origin", MIRROR_REFSPEC]
    configure = [
        ["git", "config", "--", key, value] for key, value in _mirror_remote_config(src_url)
    ]
    if dry_run:
        _run_command(["git", "init", "-q", "--bare", "--", partial], env=env, dry_run=True)
        for cmd in (*configure, fetch_cmd):
            _run_command(cmd, cwd=partial, env=env, timeout=timeout, dry_run=True)
        return

    secure_mkdir(os.path.dirname(partial), private=True)  # gitbit's own staging area
    legacy = os.path.normpath(local_dir) + _LEGACY_PARTIAL_SUFFIX
    if os.path.isdir(legacy):
        logger.warning(
            "Found %s, a partial clone left by gitbit < 0.5; it is no longer used. Delete it "
            "unless a repository is named '%s'",
            legacy,
            os.path.basename(legacy),
        )

    def _attempt() -> None:
        _remove_partial(partial)
        _run_command(["git", "init", "-q", "--bare", "--", partial], env=env, timeout=60)
        for cmd in configure:
            _run_command(cmd, cwd=partial, env=env, timeout=60)
        ensure_tls_verification(src_url, env=env, cwd=partial)
        _run_command(fetch_cmd, cwd=partial, env=env, timeout=timeout)
        head = _run_command(
            ["git", "ls-remote", "--symref", "origin", "HEAD"],
            cwd=partial,
            env=env,
            timeout=timeout,
        ).stdout
        for line in head.splitlines():
            if line.startswith("ref: ") and line.endswith("\tHEAD"):
                ref = line[len("ref: ") : -len("\tHEAD")]
                _run_command(["git", "symbolic-ref", "--", "HEAD", ref], cwd=partial, env=env)
                break

    try:
        _with_retry(_attempt)
    except BaseException:
        _remove_partial(partial)
        raise
    os.rename(partial, local_dir)


def fetch_mirror(
    local_dir: str,
    src_url: str,
    *,
    env: dict[str, str],
    timeout: int,
    dry_run: bool,
    exclude_refs: Sequence[str] = DEFAULT_EXCLUDED_REFS,
    allow_deletions: bool = False,
) -> None:
    """Update an existing bare mirror with every ref from the source.

    Runs from within the mirror directory:
        git remote set-url -- origin <src_url>
        git for-each-ref; git ls-remote -- <src_url>   (deletion guard)
        git fetch --prune origin '+refs/*:refs/*'

    set-url keeps the mirror pointed at the URL currently in the config (and
    replaces any credential-bearing URL written by older gitbit versions).
    The forced refspec plus --prune makes every local ref — including tags —
    exactly match the source: new refs are added, rewritten refs are updated,
    deleted refs are removed. Unless allow_deletions is set, the fetch is
    refused when it would delete too many of the mirror's refs outside
    exclude_refs (see "Deletion guard" in the module docstring).

    Raises:
        DeletionGuardError: If the fetch would delete too many refs.
        AuthError:         If git reports an authentication failure.
        RemoteForbiddenError: If the server refuses it (HTTP 403).
        GitOperationError: If the fetch fails after all retry attempts.
    """
    _run_command(
        ["git", "remote", "set-url", "--", "origin", src_url],
        cwd=local_dir,
        env=env,
        timeout=60,
        dry_run=dry_run,
    )
    if not dry_run:
        ensure_tls_verification(src_url, env=env, cwd=local_dir)
        if not allow_deletions:
            mirror = local_refs(local_dir)
            if mirror:  # an empty mirror has nothing to lose
                source = ls_remote(src_url, env=env, timeout=timeout, cwd=local_dir)
                _check_fetch_deletions(mirror, source, exclude_refs, src_url)
    _retryable_run(
        ["git", "fetch", "--prune", "origin", MIRROR_REFSPEC],
        cwd=local_dir,
        env=env,
        timeout=timeout,
        dry_run=dry_run,
    )


def push_mirror(
    local_dir: str,
    dest_url: str,
    *,
    env: dict[str, str],
    timeout: int,
    dry_run: bool,
    exclude_refs: Sequence[str] = DEFAULT_EXCLUDED_REFS,
    allow_deletions: bool = False,
) -> None:
    """Push every ref from a local mirror to a destination, forcing updates.

    Runs from within the mirror directory:
        git push --prune -- <dest_url> '+refs/*:refs/*' '^refs/merge-requests/*' ...

    Equivalent to 'git push --mirror' except that refs matching exclude_refs
    are neither pushed nor pruned. By default these are GitLab's internal
    hidden namespaces, which GitLab rejects with "deny updating a hidden ref"
    and manages itself on the destination. Negative refspecs need git 2.29+.

    '+' forces non-fast-forward updates (history rewritten on the source) and
    --prune deletes destination refs that no longer exist in the mirror, so the
    destination ends up identical to the source. Unless allow_deletions is
    set, the push is first previewed (_push_preview) and refused when it
    would delete too many of the destination's refs (see "Deletion guard" in
    the module docstring): e.g. a mirror emptied by hand, or the wrong
    destination URL.

    Raises:
        DeletionGuardError:  If the push would delete too many refs.
        AuthError:           If git reports an authentication failure.
        RemoteForbiddenError: If the server refuses it (HTTP 403).
        RemoteRejectedError: If the remote refuses refs (e.g. protected branch).
        GitOperationError:   If git push fails after all retry attempts.
    """
    guarded = True
    if not dry_run:
        ensure_tls_verification(dest_url, env=env, cwd=local_dir, push=True)
        if not allow_deletions:
            guarded = _push_preview(
                local_dir, dest_url, env=env, timeout=timeout, exclude_refs=exclude_refs
            )
    # Retried as every push (5 attempts), also the one after a not-found preview.
    # That one neither prunes nor forces: a new repository needs neither, and a
    # false not-found can then delete or rewrite nothing (git rejects a diverged
    # ref: RemoteRejectedError).
    _retryable_run(
        _push_command(dest_url, exclude_refs, *(("--prune",) if guarded else ()), force=guarded),
        cwd=local_dir,
        env=env,
        timeout=timeout,
        dry_run=dry_run,
    )


def _push_command(
    dest_url: str, exclude_refs: Sequence[str], *options: str, force: bool = True
) -> list[str]:
    """The mirror push; `options` (--dry-run, --porcelain, --prune) go before '--'.
    force=False pushes 'refs/*:refs/*' (no '+'): only new refs and fast-forwards."""
    refspec = MIRROR_REFSPEC if force else MIRROR_REFSPEC.lstrip("+")
    return ["git", "push", *options, "--", dest_url, refspec] + [
        f"^{pattern}" for pattern in exclude_refs
    ]


def _push_preview(
    local_dir: str,
    dest_url: str,
    *,
    env: dict[str, str],
    timeout: int,
    exclude_refs: Sequence[str],
) -> bool:
    """Deletion guard of a push: preview it with --dry-run --porcelain and refuse
    when it would delete, or replace with unrelated history, too many of the
    destination's refs. Returns whether the push may prune and force (False: the
    destination answered not-found, see below).

    Porcelain lines are '<flag>\\t<from>:<to>\\t<summary>'. '-' is a deletion;
    '=' (up to date), '+' (forced) and ' ' (fast-forward) are destination refs
    that stay; '*' is a new ref. Up-to-date refs are always listed in porcelain
    mode (git-push(1), OUTPUT). The total is every destination ref listed, so
    refs hidden from pushes and exclude_refs are in neither number.

    A forced update ('+', summary '<old>...<new> (forced update)') counts like
    a deletion when the old destination commit shares no history with the new
    one in the mirror, or is not in the mirror at all (_history_of; the message
    names the two apart): the
    old commits would become unreachable, as with a deletion. A forced update
    after a rebase or an amend shares history and does not count. merge-base
    runs only when the forced updates could tip the count.

    If the preview fails because the repository does not exist (RemoteNotFoundError,
    or GitLab's ambiguous not-found answer: _gitlab_not_found), False is
    returned at once (not retried) and the push runs without --prune and
    without forcing: GitLab's push-to-create makes the project with every ref
    (or the push fails exactly as in 0.5.0). Such an answer cannot be fully
    trusted - a server can make git print any line, a 404 can be transient - so
    it may never lead to a deletion or a rewrite: that push only adds refs and
    fast-forwards them, and git rejects a diverged ref. Should the
    preview's own advertisement already create the project, the preview lists
    no destination refs: nothing to delete. Any other failure is raised.

    Raises:
        DeletionGuardError: If the push would delete (or replace with unrelated
                            history) too many refs.
        (and whatever else the dry-run push raises: auth, 403, TLS, network, ...)
    """
    cmd = _push_command(dest_url, exclude_refs, "--dry-run", "--porcelain", "--prune")

    def preview() -> Optional[str]:
        result = _run_command(cmd, cwd=local_dir, env=env, timeout=timeout, check=False)
        if result.returncode == 0:
            return result.stdout
        error = _command_error(result, clean(" ".join(cmd)))
        if isinstance(error, RemoteNotFoundError) or (
            isinstance(error, GitOperationError) and _gitlab_not_found(clean(result.stderr).lower())
        ):
            return None  # not retried: the answer would be the same
        raise error

    out = _with_retry(preview)
    if out is None:
        logger.warning(
            "%s answered that the repository does not exist; pushing without --prune and "
            "without forcing (nothing can be deleted or rewritten; a later run mirrors fully, "
            "guarded)",
            clean(dest_url),
        )
        return False
    doomed: list[str] = []
    forced: list[tuple[str, str, str]] = []  # (destination ref, old object, local ref)
    total = 0
    sends = False
    for line in out.split("\n"):
        if line[1:2] != "\t":
            continue  # 'To <url>', 'Done', ...
        flag = line[0]
        pair, _, summary = line[2:].partition("\t")
        source, _, target = pair.partition(":")
        if flag == "-":
            doomed.append(target)
            total += 1
        elif flag in ("=", "+", " "):
            total += 1
            sends = True
            if flag == "+":  # summary: '<old>...<new> (forced update)'
                forced.append((target, summary.partition("...")[0], source))
        elif flag == "*":
            sends = True
    lost: dict[str, list[str]] = {_UNRELATED: [], _MISSING: []}
    # Ancestry is checked only when the forced updates could tip the count.
    if _too_many_deletions(len(doomed) + len(forced), total):
        for target, old, new in forced:
            history = _history_of(local_dir, old, new)
            if history != _SHARED:
                lost[history].append(target)
    _refuse_deletions(
        sorted(doomed),
        total,
        action=f"push to {dest_url}",
        side="the destination's",
        why="" if sends else "the local mirror has no refs; ",
        replaced=sorted(lost[_UNRELATED]),
        overwritten=sorted(lost[_MISSING]),
    )
    return True


# _history_of's answers.
_SHARED, _UNRELATED, _MISSING = "shared", "unrelated", "missing"


def _history_of(local_dir: str, old: str, new: str) -> str:
    """How the destination's old object `old` (as the push preview prints it,
    abbreviated) relates to the local ref `new` in the mirror:

      _SHARED     `git merge-base` finds a common ancestor (a rebase, an amend
                  of a later commit): the forced update does not count.
      _UNRELATED  no common ancestor (or merge-base fails on that object).
      _MISSING    `old` is not in the mirror (e.g. pushed to the destination
                  directly), so nothing shows the update keeps its commits.

    `old` is resolved as an object id only: it must be hex, and `git rev-parse
    --disambiguate` must find exactly one object starting with it; merge-base
    then gets that full id. git resolves a ref name before a short object id,
    so a ref (e.g. a tag on the source) named like the abbreviation would
    otherwise stand in for the old commit. Not hex, no object or an ambiguous
    prefix (the mirror cannot tell which commit it is) is _MISSING.
    """
    if not _OBJECT_PREFIX_RE.fullmatch(old):
        return _MISSING
    found = _run_command(
        ["git", "rev-parse", f"--disambiguate={old}"], cwd=local_dir, timeout=60, check=False
    ).stdout.split()
    if len(found) != 1:
        return _MISSING
    result = _run_command(
        ["git", "merge-base", "--end-of-options", found[0], new],
        cwd=local_dir,
        timeout=300,
        check=False,
    )
    return _SHARED if result.returncode == 0 else _UNRELATED


def _ref_matches(name: str, patterns: Sequence[str]) -> bool:
    """True if `name` matches a refspec pattern: the name itself, or one '*' that
    matches any characters, '/' included (git's refspec globbing)."""
    for pattern in patterns:
        prefix, star, suffix = pattern.partition("*")
        if not star:
            if name == pattern:
                return True
        elif (
            len(name) >= len(prefix) + len(suffix)
            and name.startswith(prefix)
            and name.endswith(suffix)
        ):
            return True
    return False


def _too_many_deletions(doomed: int, total: int) -> bool:
    """The deletion guard's rule: more than half of `total`, and at least
    _GUARD_MIN_DELETIONS or all of them. For a push, `doomed` also counts the
    forced updates to unrelated history (_push_preview)."""
    return doomed * 2 > total and (doomed >= _GUARD_MIN_DELETIONS or doomed == total)


# GitLab's answer, lowercased, when a project does not exist or the user may not
# see it (no trailing '.'): HTTP 404 with this text/plain body, and gitlab-shell's
# 'ERROR: ...' over ssh. Push-to-create answers it for a project the first push
# will create. See _gitlab_not_found.
_GITLAB_NOT_FOUND = (
    "the project you were looking for could not be found or you don't have permission " "to view it"
)


def _gitlab_not_found(stderr_lower: str) -> bool:
    """True if a whole line of cleaned, lowercased git stderr is GitLab's
    not-found text, after an optional 'remote:' and an optional 'error:' (http(s)
    body: 'remote: <text>'; gitlab-shell over ssh: '[remote: ]ERROR: <text>').

    It only decides between a guarded pruning push and a push without --prune
    and without forcing (_push_preview), so it needs no corroboration from git's own lines - which
    a server can fake anyway (after a CR in an http body; over ssh "Could not
    read from remote repository." follows any failure). A linear scan.
    """
    for line in stderr_lower.split("\n"):
        text = line.strip()
        if text.startswith(_REMOTE_PREFIX):
            text = text[len(_REMOTE_PREFIX) :].strip()
        if text.startswith("error:"):
            text = text[len("error:") :].strip()
        if text.rstrip(".") == _GITLAB_NOT_FOUND:
            return True
    return False


def is_gitlab_not_found(error: GitOperationError) -> bool:
    """True if a failed git command's error (_command_error) shows GitLab's
    ambiguous not-found answer (_gitlab_not_found) in its stderr part.
    RemoteNotFoundError is git's own, unambiguous not-found; callers check it apart."""
    return _gitlab_not_found(str(error).partition("\nstderr: ")[2].lower())


def _check_fetch_deletions(
    mirror: dict[str, str], source: dict[str, str], exclude_refs: Sequence[str], url: str
) -> None:
    """Deletion guard of a fetch: the mirror's refs outside exclude_refs that the
    source no longer has are the ones the pruning fetch would delete."""
    names = {name for name in mirror if not _ref_matches(name, exclude_refs)}
    advertised = any(not _ref_matches(name, exclude_refs) for name in source)
    _refuse_deletions(
        sorted(names - set(source)),
        len(names),
        action=f"fetch from {url}",
        side="the mirror's",
        why="" if advertised else "the source advertises no refs; ",
    )


def _examples(names: Sequence[str]) -> str:
    """The first _GUARD_EXAMPLES names, comma-separated, then ', ...' if there are more."""
    return ", ".join(names[:_GUARD_EXAMPLES]) + (", ..." if len(names) > _GUARD_EXAMPLES else "")


# The end of every DeletionGuardError message; migrate, which has no --allow-deletions,
# replaces it with its own advice.
ALLOW_DELETIONS_ADVICE = "; if these changes are intended, re-run with --allow-deletions"


def _refuse_deletions(
    doomed: list[str],
    total: int,
    *,
    action: str,
    side: str,
    why: str,
    replaced: Sequence[str] = (),
    overwritten: Sequence[str] = (),
) -> None:
    """Raise DeletionGuardError if deleting `doomed`, together (a push) with
    replacing `replaced` by unrelated history and overwriting `overwritten`
    (old commit not in the mirror), is too many of `total` refs
    (_too_many_deletions), naming each count, a few of the refs and the override."""
    counted = len(doomed) + len(replaced) + len(overwritten)
    if not _too_many_deletions(counted, total):
        return
    count = f"all {counted}" if counted == total else str(counted)
    if replaced or overwritten:
        parts = [
            (f"delete {len(doomed)}", "deleted", doomed),
            (f"replace {len(replaced)} with unrelated history", "replaced", replaced),
            (
                f"overwrite {len(overwritten)} whose destination commit is missing from the "
                "local mirror (for example after a direct push to the destination)",
                "overwritten",
                overwritten,
            ),
        ]
        clauses = [clause for clause, _, names in parts if names]
        groups = "; ".join(f"{label}: {_examples(names)}" for _, label, names in parts if names)
        listed = ", ".join(clauses[:-1]) + " and " + clauses[-1] if len(clauses) > 1 else clauses[0]
        what = f"{listed}: {count} of {side} {total} refs ({groups})"
    else:
        what = f"delete {count} of {side} {total} refs ({_examples(doomed)})"
    raise DeletionGuardError(
        clean(
            f"refusing to {action}: {why}it would {what}. An emptied, wrong or recreated "
            "repository would wipe the mirror and then the destination. Check the "
            "repository and its URL" + ALLOW_DELETIONS_ADVICE
        )
    )


def lfs_endpoint(remote_url: str) -> str:
    """Return the LFS endpoint gitbit forces as lfs.url for a remote (see module docstring).

    http(s): server discovery's '<url>.git/info/lfs' ('.git' and a trailing
    '/' are not doubled). ssh:// and scp-like: the remote URL itself, so
    git-lfs keeps its ssh git-lfs-authenticate discovery. file://: the URL
    itself. A local path: file://<absolute path> (proven to work with git-lfs;
    '<path>/info/lfs' does not).
    """
    if "://" in remote_url:
        scheme = urlsplit(remote_url).scheme.lower()
        if scheme in ("http", "https"):
            base = remote_url.rstrip("/")
            base = base[: -len(".git")] if base.endswith(".git") else base
            return f"{base}.git/info/lfs"
        return remote_url  # ssh://, git+ssh://, file://
    if _SCP_LIKE_RE.match(remote_url):
        return remote_url
    return Path(os.path.abspath(remote_url)).as_uri()


def _discovery_endpoint(remote_url: str) -> Optional[str]:
    """The https endpoint server discovery derives for an http(s)/ssh remote, else None.

    ssh://[user@]host[:port]/path and [user@]host:path map to
    https://host/path.git/info/lfs (port and user dropped, as git-lfs does).
    """
    if "://" in remote_url:
        parts = urlsplit(remote_url)
        scheme = parts.scheme.lower()
        if scheme in ("http", "https"):
            return lfs_endpoint(remote_url)
        if scheme != "ssh" or not parts.hostname:
            return None
        host, path = parts.hostname, parts.path
    else:
        m = _SCP_LIKE_RE.match(remote_url)
        if not m:
            return None
        host, path = m.group(1).lower(), remote_url[m.end() :]  # as urlsplit does
    path = path.strip("/")
    path = path[: -len(".git")] if path.endswith(".git") else path
    return f"https://{host}/{path}.git/info/lfs"


def check_lfsconfig(local_dir: str, remote_url: str) -> None:
    """Refuse a committed .lfsconfig with any key outside the allowlist.

    Reads HEAD:.lfsconfig (git config --blob, works in a bare mirror). Keys
    in _LFSCONFIG_ALLOWED_KEYS pass; endpoint keys pass only when their value
    equals lfs_endpoint(remote_url) or the server-discovery https endpoint;
    everything else fails. See "Git LFS safety" in the module docstring.

    Args:
        local_dir:  The local bare mirror.
        remote_url: URL of the remote the LFS command talks to.

    Raises:
        UnsafeLfsConfigError: For a disallowed key or endpoint value, or a
                              file that cannot be parsed.
    """
    found = _run_command(
        ["git", "rev-parse", "--verify", "--quiet", "HEAD:.lfsconfig"],
        cwd=local_dir,
        timeout=60,
        check=False,
    )
    if found.returncode != 0:
        return  # no .lfsconfig at HEAD (or HEAD is unborn): git-lfs reads nothing
    listed = _run_command(
        ["git", "config", "--blob", "HEAD:.lfsconfig", "--list", "-z"],
        cwd=local_dir,
        timeout=60,
        check=False,
    )
    if listed.returncode != 0:
        raise UnsafeLfsConfigError(
            f"cannot read the repository's .lfsconfig: {_stderr_text(listed)}"
        )
    endpoints = {lfs_endpoint(remote_url), _discovery_endpoint(remote_url)}
    for entry in filter(None, listed.stdout.split("\0")):
        key, _, value = entry.partition("\n")
        if key in _LFSCONFIG_ALLOWED_KEYS:
            continue
        if _LFS_ENDPOINT_KEY_RE.fullmatch(key):
            if value.strip() in endpoints:
                continue
            # Only the key is shown: the value may embed credentials.
            reason = f"sets {key} to an endpoint other than the remote's own LFS endpoint"
        else:
            reason = f"sets {key}, which gitbit does not allow in .lfsconfig"
        raise UnsafeLfsConfigError(
            f"the repository's .lfsconfig (at HEAD) {reason}; it could redirect or weaken "
            "Git LFS transfers. Fix or remove .lfsconfig in the source repository"
        )


def _tls_scopes(remote_url: str) -> list[str]:
    """URL scopes for which lfs_env forces http.<scope>.sslVerify=true.

    A URL-scoped sslVerify=false for the LFS server would otherwise beat the
    generic http.sslVerify=true. git-lfs matches these keys at host level
    ('<scheme>://<host[:port]>', with or without a trailing '/'), not by path
    like git (proven in tests/test_tls_real.py), so for each http(s) endpoint
    — the forced one and the server-discovery https endpoint (the one git-lfs
    uses for an ssh remote) — the endpoint, its origin (userinfo stripped,
    lower-cased) and origin + '/' are returned, deduplicated, in order.

    For an ssh remote git-lfs-authenticate may answer with an href on another
    host, which cannot be known in advance: there only the generic
    http.sslVerify=true applies, and a URL-scoped false for that host remains
    a documented limitation.
    """
    scopes: list[str] = []
    for endpoint in (lfs_endpoint(remote_url), _discovery_endpoint(remote_url)):
        if endpoint is None or not endpoint.startswith(("http://", "https://")):
            continue
        parts = urlsplit(endpoint)
        origin = f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}".lower()
        # '<endpoint>//' beats a planted '<endpoint>//' (git appends '/' to
        # the URL it matches and strips one from keys); see auth.build_auth_env.
        for scope in (endpoint, f"{endpoint.rstrip('/')}//", origin, f"{origin}/"):
            if scope not in scopes:
                scopes.append(scope)
    return scopes


# The only http.* settings (git-config(1), "http.*") allowed to apply to a
# remote URL. Everything else — CA/cert/key/backend/version/cipher settings
# (http.ssl*, http.proxySSL*, http.schannel*), http.curloptResolve (pins a
# host to another address), http.extraHeader, cookies (http.cookieFile,
# http.saveCookies), http.emptyAuth, http.proactiveAuth, http.delegation,
# http.pinnedPubkey, http.sslTry, http.noEPSV and any key git adds later — is
# refused (TLSTrustOverrideError). gitbit's own ca_bundle reaches git as
# GIT_SSL_CAINFO (environment, not config), so it is never listed here.
_HTTP_ALLOWED_KEYS = frozenset(
    {
        # Must be "true"; checked separately with --bool. gitbit forces it.
        "http.sslverify",
        # Proxy routing: for https remotes curl tunnels with CONNECT, so TLS
        # still runs end to end to the origin and is verified as usual.
        "http.proxy",
        "http.proxyauthmethod",
        # Timeouts, retries, buffers, connection reuse, protocol version and
        # the User-Agent header: performance and diagnostics only; none of
        # them changes who the peer is, how it is verified or what is sent
        # as credentials.
        "http.lowspeedlimit",
        "http.lowspeedtime",
        "http.maxrequests",
        "http.minsessions",
        "http.maxretries",
        "http.maxretrytime",
        "http.retryafter",
        "http.postbuffer",
        "http.keepalivecount",
        "http.keepaliveidle",
        "http.keepaliveinterval",
        "http.version",
        "http.useragent",
        # http.followredirects is allowed only with exactly gitbit's value for
        # this run ("false", or "initial" with git_follow_redirects) — see below.
    }
)


def _push_insteadof_prefixes(git: Callable[..., str]) -> list[str]:
    """Return every url.<base>.pushInsteadOf value, read with `git config -z`.

    Records are 'key\\nvalue\\0', so a base containing spaces or newlines
    cannot shift the value.

    Raises:
        GitUrlRewriteError: If a record has no value (the output cannot be
                            parsed, so it is not trusted).
    """
    prefixes = []
    for record in git("config", "-z", "--get-regexp", r"^url\..*\.pushinsteadof$").split("\0"):
        if not record:
            continue
        _, sep, value = record.partition("\n")
        if not sep or not value:
            raise GitUrlRewriteError(
                "cannot parse the url.<base>.pushInsteadOf rules in git configuration; "
                "gitbit refuses to push until they are fixed or removed"
            )
        prefixes.append(value)
    return prefixes


def ensure_tls_verification(
    url: str, *, env: dict[str, str], cwd: str | None = None, push: bool = False
) -> None:
    """Fail closed unless git would talk to exactly `url` over verified TLS.

    Runs in exactly the environment and directory the network operation will
    use, so every config file it would read is considered:

      1. URL rewriting: `git ls-remote --get-url -- <url>` applies
         url.<base>.insteadOf; any difference fails. For a push, any
         url.<base>.pushInsteadOf prefix of the URL fails too (git applies
         those only when pushing). git-lfs applies these rules to its
         endpoints as well (proven in the tests).
      2. `git config --get-urlmatch --bool http.sslVerify` must be "true".
      3. `git config --get-urlmatch http.followRedirects` must be exactly
         gitbit's value for this run — the one forced in `env`
         (auth.redirect_policy: "false", or "initial" with
         git_follow_redirects; "false" if env forces none). Any other value,
         also the other one of gitbit's two, means a config file won.
      4. `git config --get-urlmatch http` must not list any key outside
         _HTTP_ALLOWED_KEYS (CA, client certificate/key, TLS backend, ...).

    Checks 2 to 4 run for the URL and its trailing-slash form (git matches
    http.* keys against the remote URL with '/' appended). gitbit forces safe
    values for the known key shapes (auth.build_auth_env, lfs_env); this
    catches anything else instead of chasing variants. Non-http(s) URLs (ssh,
    local paths, file://) are not checked.

    Raises:
        GitUrlRewriteError:           If git would use a different URL.
        TLSVerificationDisabledError: If http.sslVerify is not "true".
        TLSTrustOverrideError:        If an http.* key outside the allowlist is
                                      configured, or http.followRedirects is
                                      not gitbit's value for this run.
    """
    if urlsplit(url).scheme.lower() not in ("http", "https"):
        return
    redirects = forced_git_config(env, "http.followRedirects") or redirect_policy(False)

    def git_config(*args: str) -> str:
        return _run_command(["git", *args], cwd=cwd, env=env, timeout=60, check=False).stdout

    effective = git_config("ls-remote", "--get-url", "--", url).strip()
    if effective != url:
        raise GitUrlRewriteError(
            f"a git url.<base>.insteadOf rule rewrites {clean(url)} to {clean(effective)}; "
            "gitbit refuses to talk to a different URL than configured — remove the rule "
            "from ~/.gitconfig, the system git config or the mirror's config, or configure "
            "the rewritten URL directly"
        )
    if push:
        for prefix in _push_insteadof_prefixes(git_config):
            if url.startswith(prefix):
                raise GitUrlRewriteError(
                    f"a git url.<base>.pushInsteadOf rule ({clean(prefix)}) rewrites pushes "
                    f"to {clean(url)}; gitbit refuses to push to a different URL than "
                    "configured — remove the rule or configure the rewritten URL directly"
                )
    for candidate in dict.fromkeys((url, url.rstrip("/") + "/")):
        verify = git_config(
            "config", "--get-urlmatch", "--bool", "--", "http.sslVerify", candidate
        ).strip()
        if verify != "true":
            raise TLSVerificationDisabledError(
                f"git configuration disables TLS verification for {clean(candidate)} "
                f"(http.sslVerify resolves to {verify or 'nothing'!r}); "
                "remove the http.<url>.sslVerify=false setting from ~/.gitconfig, the system "
                "git config or the mirror's config — gitbit never talks to a server over "
                "unverified TLS"
            )
        follow = git_config(
            "config", "--get-urlmatch", "--", "http.followRedirects", candidate
        ).strip()
        if follow != redirects:
            raise TLSTrustOverrideError(
                f"git configuration sets http.followRedirects to {follow or 'nothing'!r} for "
                f"{clean(candidate)}, but gitbit uses {redirects!r} for this run "
                "(git_follow_redirects) — remove the http.<url>.followRedirects setting from "
                "~/.gitconfig, the system git config or the mirror's config"
            )
        for line in git_config("config", "--get-urlmatch", "--", "http", candidate).splitlines():
            key, sep, value = line.partition(" ")
            key = key.lower()
            if key in _HTTP_ALLOWED_KEYS:
                continue
            if key == "http.followredirects" and sep and value.strip() == redirects:
                continue  # checked above: exactly gitbit's own value for this run
            raise TLSTrustOverrideError(
                f"git configuration sets {key} for {clean(candidate)}, which is not on "
                "gitbit's allowlist of http settings that cannot weaken TLS or identity — "
                "remove it from ~/.gitconfig, the system git config or the mirror's config "
                "(use ca_bundle in gitbit's config for an internal CA)"
            )


def lfs_env(env: dict[str, str], remote_url: str) -> dict[str, str]:
    """Return a copy of env with gitbit's LFS settings forced via GIT_CONFIG_*.

    The LFS endpoint keys are pinned to lfs_endpoint(remote_url), include and
    exclude filters are cleared, and incomplete pushes / skipped downloads are
    disabled. These take precedence over a committed .lfsconfig and over the
    mirror's own git config files. For every _tls_scopes() scope,
    http.<scope>.sslVerify=true and http.<scope>.followRedirects=<the value
    env forces generically> are added as well.
    """
    forced = dict(env)
    endpoint = lfs_endpoint(remote_url)
    for key in ("lfs.url", "lfs.pushurl", "remote.origin.lfsurl", "remote.origin.lfspushurl"):
        add_git_config(forced, key, endpoint)
    redirects = forced_git_config(env, "http.followRedirects") or redirect_policy(False)
    for scope in _tls_scopes(remote_url):
        add_git_config(forced, f"http.{scope}.sslVerify", "true")
        # Keeps the guard's followRedirects check true for the LFS endpoints.
        add_git_config(forced, f"http.{scope}.followRedirects", redirects)
    for key, value in _LFS_SAFETY_CONFIG:
        add_git_config(forced, key, value)
    return forced


def _ensure_lfs_tls(
    remote_url: str, env: dict[str, str], local_dir: str, push: bool = False
) -> None:
    """ensure_tls_verification() for the forced and the server-discovery LFS endpoints."""
    for endpoint in dict.fromkeys((lfs_endpoint(remote_url), _discovery_endpoint(remote_url))):
        if endpoint is not None:
            ensure_tls_verification(endpoint, env=env, cwd=local_dir, push=push)


def lfs_fetch_all(
    local_dir: str,
    src_url: str,
    *,
    env: dict[str, str],
    timeout: int,
    dry_run: bool,
) -> None:
    """Download every Git LFS object referenced by any ref from the source.

    Runs from within the mirror directory, after check_lfsconfig():
        git lfs fetch --all origin

    Args:
        local_dir: The local bare mirror.
        src_url:   The source URL (remote 'origin'); the LFS endpoint is forced
                   to lfs_endpoint(src_url).
        env:       Environment for git (lfs_env() settings are added).
        timeout:   Seconds allowed for the command.
        dry_run:   Log instead of running (the .lfsconfig check is skipped).

    Raises:
        PrerequisiteError:    If git-lfs is not installed.
        UnsafeLfsConfigError: If .lfsconfig has a disallowed key or endpoint.
        AuthError:            If git reports an authentication failure.
        RemoteForbiddenError: If the server refuses it (HTTP 403).
        GitOperationError:    If the LFS fetch fails after all retry attempts.
    """
    ensure_lfs()
    forced = lfs_env(env, src_url)
    if not dry_run:
        check_lfsconfig(local_dir, src_url)
        _ensure_lfs_tls(src_url, forced, local_dir)
    _retryable_run(
        ["git", "lfs", "fetch", "--all", "origin"],
        cwd=local_dir,
        env=forced,
        timeout=timeout,
        dry_run=dry_run,
    )


def lfs_push_all(
    local_dir: str,
    dest_url: str,
    *,
    env: dict[str, str],
    timeout: int,
    dry_run: bool,
) -> None:
    """Upload every Git LFS object in the local mirror to the destination.

    Runs from within the mirror directory, after check_lfsconfig():
        git lfs push --all -- <dest_url>

    Must run BEFORE push_mirror(): GitLab rejects a ref push that references
    LFS objects the server does not have yet ("LFS objects are missing").

    Raises:
        PrerequisiteError:    If git-lfs is not installed.
        UnsafeLfsConfigError: If .lfsconfig has a disallowed key or endpoint.
        AuthError:            If git reports an authentication failure.
        RemoteForbiddenError: If the server refuses it (HTTP 403).
        GitOperationError:    If the LFS push fails after all retry attempts
                              (including objects missing locally).
    """
    ensure_lfs()
    forced = lfs_env(env, dest_url)
    if not dry_run:
        check_lfsconfig(local_dir, dest_url)
        _ensure_lfs_tls(dest_url, forced, local_dir, push=True)
    _retryable_run(
        ["git", "lfs", "push", "--all", "--", dest_url],
        cwd=local_dir,
        env=forced,
        timeout=timeout,
        dry_run=dry_run,
    )


def check_mirror(local_dir: str) -> None:
    """Refuse an existing '<mirrors>/<name>' that is not a gitbit mirror.

    A mirror is a directory that is a bare git repository of its own: run
    with GIT_DIR=local_dir (_run_command), `git rev-parse
    --is-bare-repository` must answer "true". An empty folder, a work tree,
    or a file (a 'gitdir:' file would point git to another repository) is
    not one; using it would act on another repository, or fail with git's
    own confusing message.

    Raises:
        UnsafePathError: If local_dir is not such a repository (never retried).
    """
    if not os.path.isdir(local_dir) or (
        _run_command(
            ["git", "rev-parse", "--is-bare-repository"], cwd=local_dir, timeout=60, check=False
        ).stdout.strip()
        != "true"
    ):
        raise UnsafePathError(
            f"{local_dir} exists but is not a gitbit mirror (not a bare git repository); "
            "move it away and run again"
        )


def local_refs(local_dir: str) -> dict[str, str]:
    """Return {refname: object id} for every ref stored in a local mirror."""
    out = _run_command(
        ["git", "for-each-ref", "--format=%(objectname) %(refname)"],
        cwd=local_dir,
        timeout=300,
    ).stdout
    refs: dict[str, str] = {}
    for line in out.splitlines():
        sha, _, name = line.partition(" ")
        refs[name] = sha
    return refs


def ls_remote(
    url: str, *, env: dict[str, str], timeout: int, cwd: str | None = None
) -> dict[str, str]:
    """Return {refname: object id} for every ref a remote advertises.

    Peeled tag entries ('refs/tags/x^{}') and the symbolic 'HEAD' entry are
    left out, so the result is directly comparable with local_refs(). `cwd`
    (a mirror) makes the TLS guard and git read that repository's config too,
    exactly as a fetch or push run there would.

    Raises:
        TLSVerificationDisabledError: If git config disables TLS for `url`.
    """
    ensure_tls_verification(url, env=env, cwd=cwd)
    out = _retryable_run(["git", "ls-remote", "--", url], cwd=cwd, env=env, timeout=timeout).stdout
    refs: dict[str, str] = {}
    for line in out.splitlines():
        sha, _, name = line.partition("\t")
        if name.startswith("refs/") and not name.endswith("^{}"):
            refs[name] = sha
    return refs


def uses_lfs(local_dir: str) -> bool:
    """Detect whether a mirror uses Git LFS at any branch or tag tip.

    Searches every .gitattributes file at the tip of each branch and each tag
    that points to a commit for a 'filter=lfs' attribute. This catches every
    repository that currently tracks files with LFS; a repository that used
    LFS only in old history is not detected (GitLab-side statistics cover that
    case in the migrate workflow).
    """
    out = _run_command(
        [
            "git",
            "for-each-ref",
            "--format=%(objectname) %(objecttype) %(*objecttype)",
            "refs/heads",
            "refs/tags",
        ],
        cwd=local_dir,
        timeout=300,
    ).stdout
    tips = sorted(
        {
            parts[0]
            for parts in (line.split(" ") for line in out.splitlines())
            if "commit" in parts[1:]
        }
    )
    # Search in chunks to stay well below OS argument-length limits.
    for i in range(0, len(tips), 200):
        result = _run_command(
            [
                "git",
                "grep",
                "-q",
                "-I",
                "-e",
                "filter=lfs",
                *tips[i : i + 200],
                "--",
                ".gitattributes",
                ":(glob)**/.gitattributes",
            ],
            cwd=local_dir,
            timeout=300,
            check=False,
        )
        if result.returncode == 0:
            return True
        if result.returncode != 1:  # 1 = no match; anything else is an error
            raise GitOperationError(
                f"git grep failed (exit {result.returncode}): {_stderr_text(result)}"
            )
    return False


def mirror_origin_url(local_dir: str) -> Optional[str]:
    """remote.origin.url of a local mirror, or None if unset or unreadable.

    Reads only '<local_dir>/config' (`git config --file`, which ignores
    include directives by default), so nothing else the directory contains
    is evaluated.
    """
    result = _run_command(
        [
            "git",
            "config",
            "--file",
            os.path.join(local_dir, "config"),
            "--get",
            "remote.origin.url",
        ],
        timeout=60,
        check=False,
    )
    return result.stdout.strip() or None if result.returncode == 0 else None


def fsck_mirror(local_dir: str, *, timeout: int) -> None:
    """Verify the integrity of every object in a local mirror.

    Runs: git fsck --full --no-dangling

    Raises:
        GitOperationError: If git reports corrupt or missing objects.
    """
    _run_command(["git", "fsck", "--full", "--no-dangling"], cwd=local_dir, timeout=timeout)


def gc_mirror(local_dir: str, *, timeout: int = 120) -> None:
    """Run garbage collection on a local mirror to reclaim disk space.

    Runs from within the mirror directory:
        git gc --auto

    Failures are caught, logged at WARNING level, and silently swallowed. GC
    is a housekeeping step; its failure must never abort or fail a sync pipeline.
    """
    try:
        _run_command(["git", "gc", "--auto"], cwd=local_dir, timeout=timeout)
    except GitOperationError as e:
        # GC failure is explicitly non-fatal. Log for visibility but do not
        # propagate — the mirror data itself is unaffected by a GC failure.
        logger.warning("git gc failed (non-fatal): %s", e)
