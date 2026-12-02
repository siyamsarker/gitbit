"""
High-level sync orchestration for gitbit.

This module sits between the CLI layer (cli.py) and the raw Git operations
layer (git_ops.py). It is responsible for:

  1. Translating RepoConfig objects into concrete git operations.
  2. Deciding clone vs. fetch based on local mirror state.
  3. Coordinating the import → export sequence.
  4. Running multiple repos concurrently using a thread pool.
  5. Collecting structured results (RepoResult) without raising exceptions
     at the orchestration level — failures are captured, not propagated.
  6. Reporting mirror state (RepoStatus) without touching the network.

Data flow
---------
For 'gitbit sync-all':

    CLI
    └── run_parallel(sync_repo, repos, ...)
        └── sync_repo(repo, ...)
            ├── import_repo(repo, ...)   → git clone --mirror        (first run)
            │                              git fetch --prune origin  (later runs)
            │                              git lfs fetch --all       (if lfs=True)
            └── export_repo(repo, ...)  → git lfs push --all        (if lfs=True)
                                          git push --prune '+refs/*:refs/*'
                                                   minus GitLab hidden refs

Thread safety
-------------
Each import_repo() / export_repo() call builds its own git environment from
the allowlisted part of os.environ (auth.child_env) and then adds credentials
(auth.build_auth_env), so threads do not share environment dictionaries.
The source remote uses repo.get_source_auth(), the destination remote uses
repo.get_dest_auth(); tokens never appear in URLs, and the variables named by
both token_env settings are excluded from every git environment, so each git
process only receives the token of the remote it talks to (see auth.py).

Error handling strategy
-----------------------
Operations return RepoResult(success=False, message=...) on failure rather than
raising. This allows run_parallel() to collect results from all repos even when
some fail, enabling the summary to report the full picture. The CLI layer then
inspects the results and sets the process exit code appropriately.
"""

from __future__ import annotations

import logging
import os
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Protocol, Sequence

from . import cancel, git_ops
from .auth import build_auth_env, child_env, safe_url
from .config import DEFAULT_EXCLUDED_REFS, AuthConfig, RepoConfig
from .exceptions import (
    DeletionGuardError,
    GitMirrorError,
    OperationCancelled,
    PrerequisiteError,
)
from .fsutil import secure_mkdir

logger = logging.getLogger(__name__)


def _git_env(
    repo: RepoConfig, auth: Optional[AuthConfig], url: str, follow_redirects: bool = False
) -> dict[str, str]:
    """Build the environment for a git command talking to `url`, one of repo's remotes.

    Starts from the allowlisted environment (auth.child_env) with the token
    variables of BOTH sides excluded, then adds the credentials of `auth`.
    Each call returns a new dict, so threads never share one.

    Raises:
        AuthError: If auth is HTTPS and its token variable is unset or empty.
    """
    token_vars = [a.token_env for a in (repo.get_source_auth(), repo.get_dest_auth()) if a]
    return build_auth_env(
        auth, child_env(exclude=token_vars), url=url, follow_redirects=follow_redirects
    )


class _Named(Protocol):
    """Anything run_parallel can process: RepoConfig or MigrationProject."""

    @property
    def name(self) -> str: ...


@dataclass
class RepoResult:
    """Result of a single repository operation (import, export, or sync).

    Returned by import_repo(), export_repo(), and sync_repo(). Representing
    failures as a value (rather than raising an exception) allows run_parallel()
    to accumulate results from all repos even when individual ones fail, so the
    final summary always covers the complete batch.

    Attributes:
        name:    Repository name (from RepoConfig.name). Used for logging
                 and for associating the result with the original config entry.
        success: True if the operation completed without error. False if any
                 git operation raised GitMirrorError (or an unexpected exception
                 was caught by run_parallel).
        message: Human-readable status string. 'import ok' or 'export ok' on
                 success. The exception message (str(e)) on failure.
        interrupted: True if the run was interrupted (SIGINT / SIGTERM) before
                 this repo finished, or before it started.
        deletion_guard: True if the deletion guard refused the fetch or push
                 (DeletionGuardError). Its message advises --allow-deletions,
                 which the mirroring commands have; migrate gives its own.
    """

    name: str
    success: bool
    message: str = ""
    interrupted: bool = False
    deletion_guard: bool = False


@dataclass
class RepoStatus:
    """Local mirror state for a single repository, computed without network access.

    Returned by get_repo_status() and used by the 'gitbit status' CLI command
    to display a human-readable table of all mirrors at a glance.

    Attributes:
        name:          Repository name (from RepoConfig.name).
        mirror_path:   Absolute path to the expected bare mirror directory
                       (<mirrors_dir>/<name>). This path is set regardless
                       of whether it actually exists on disk.
        present:       True if the mirror directory exists on disk.
        size_mb:       Total size of all files under the mirror directory in
                       megabytes. 0.0 when the mirror is absent.
        last_modified: Unix timestamp (float) of the most recently modified
                       file found anywhere under the mirror directory.
                       None if the mirror is absent or contains no files.
    """

    name: str
    mirror_path: str
    present: bool
    size_mb: float = 0.0
    last_modified: Optional[float] = None  # Unix timestamp; None if mirror absent


def _mirrors_path(mirrors_dir: str, name: str) -> str:
    """Compute the absolute path for a named repository's mirror directory.

    Each repo gets its own subdirectory named directly after its repo config
    name — no .git suffix appended.

    Args:
        mirrors_dir: Root directory where all mirror clones are stored.
        name:        Repository name (from RepoConfig.name).

    Returns:
        Absolute path string: <mirrors_dir>/<name>
    """
    return str(Path(mirrors_dir) / name)


def _dir_size_mb(path: str) -> float:
    """Recursively calculate the total size of all files under a directory.

    Uses os.walk to traverse the complete directory tree. Individual file
    stat errors (permission denied, file deleted between walk and stat) are
    silently skipped so that a partially readable mirror still returns a
    useful — if slightly understated — size.

    Args:
        path: Root directory to measure. Must exist.

    Returns:
        Total size of all readable files under path, in decimal megabytes
        (10**6 bytes, as fsutil.size_text).
        Returns 0.0 if the directory is empty or all stat calls fail.
    """
    total = 0
    for dirpath, _, filenames in os.walk(path):
        for fname in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, fname))
            except OSError:
                pass  # File disappeared or is unreadable between walk and stat; skip it
    return total / 10**6


def _dir_last_modified(path: str) -> Optional[float]:
    """Find the most recent file modification time anywhere under a directory.

    Walks the full directory tree and tracks the highest mtime seen.
    Individual stat errors are silently skipped.

    Args:
        path: Root directory to scan. Must exist.

    Returns:
        The highest mtime found as a Unix timestamp (float), or None if the
        directory contains no files or all stat calls fail.
    """
    latest: Optional[float] = None
    for dirpath, _, filenames in os.walk(path):
        for fname in filenames:
            try:
                mtime = os.path.getmtime(os.path.join(dirpath, fname))
                if latest is None or mtime > latest:
                    latest = mtime
            except OSError:
                pass  # File disappeared or is unreadable between walk and stat; skip it
    return latest


def get_repo_status(repo: RepoConfig, mirrors_dir: str) -> RepoStatus:
    """Inspect local mirror state for a repository without making network calls.

    Checks whether the expected mirror directory exists on disk, and if so,
    computes its total size and last-modified timestamp by walking the tree.

    Args:
        repo:        Repository configuration. Only repo.name is used here.
        mirrors_dir: Root directory where all mirrors are stored.

    Returns:
        RepoStatus with present=False and zeroed/None fields when the mirror
        directory does not exist. Otherwise returns a fully populated status
        with size_mb and last_modified set from the actual directory contents.
    """
    local_dir = _mirrors_path(mirrors_dir, repo.name)
    if not Path(local_dir).exists():
        return RepoStatus(name=repo.name, mirror_path=local_dir, present=False)
    return RepoStatus(
        name=repo.name,
        mirror_path=local_dir,
        present=True,
        size_mb=_dir_size_mb(local_dir),
        last_modified=_dir_last_modified(local_dir),
    )


def _refuse_untracked_lfs(local_dir: str) -> None:
    """Fail a repository with lfs=false whose mirror tracks files with Git LFS.

    Pushed without its LFS objects, the destination would get the pointer
    files only and lose the file contents. import_repo and export_repo both
    check it, so export-all after a refused import-all cannot push it either.

    Raises:
        PrerequisiteError: If a branch or tag tip tracks files with LFS (git_ops.uses_lfs).
    """
    if git_ops.uses_lfs(local_dir):
        raise PrerequisiteError(
            'repository tracks files with Git LFS but lfs=false; set "lfs": true '
            "or the LFS file contents will not be mirrored"
        )


def _logged(error: GitMirrorError, guard_advice: bool) -> str:
    """The text a failed step logs: the error's, without the deletion guard's
    '--allow-deletions' advice when guard_advice is False (migrate, which has no
    such option and gives its own advice). RepoResult.message keeps it whole."""
    text = str(error)
    return text if guard_advice else text.removesuffix(git_ops.ALLOW_DELETIONS_ADVICE)


def import_repo(
    repo: RepoConfig,
    mirrors_dir: str,
    *,
    timeout: int,
    dry_run: bool,
    exclude_refs: Sequence[str] = DEFAULT_EXCLUDED_REFS,
    allow_deletions: bool = False,
    git_follow_redirects: bool = False,
    stage: str = "Import",
    guard_advice: bool = True,
) -> RepoResult:
    """Fetch a source repository into a local bare mirror.

    Implements the clone-or-fetch decision:
      - If the local mirror directory does NOT exist: runs git clone --mirror
        to create a fresh bare mirror.
      Either way mirrors_dir is first created (0700) or checked with
      fsutil.secure_mkdir: a symlinked, shared or foreign directory fails
      the import before any git command runs.
      - If the local mirror directory DOES exist: checks that it is a bare git
        repository of its own (git_ops.check_mirror; anything else fails the
        repository), then fetches with --prune to add new refs and remove
        deleted ones. No re-clone is needed.

    After cloning or fetching, if repo.lfs is True, also runs git lfs fetch --all
    to download all binary LFS objects from the source. If repo.lfs is False
    but a branch or tag tip tracks files with LFS, the import FAILS: pushing
    such a mirror without its LFS objects would lose file contents.

    Auth is set up per-call: _git_env() returns a new allowlisted dict so each
    thread in a parallel batch has its own copy of the environment.

    Args:
        repo:        Repository configuration (source URL, auth, lfs flag).
        mirrors_dir: Root directory where all mirrors are stored.
        timeout:     Maximum seconds allowed for any single git operation.
        dry_run:     When True, log all commands without executing them.
                     The local mirror existence check is still performed, so
                     dry-run accurately reflects what a real run would do.
        exclude_refs: Ref patterns the fetch's deletion guard does not count.
        allow_deletions: Skip the deletion guard (git_ops.fetch_mirror).
        git_follow_redirects: Let git follow HTTP redirects (see GlobalConfig).
        stage:       Names the step in the failure log line ('<stage> failed: ...').
        guard_advice: False leaves the deletion guard's --allow-deletions advice
                     out of that log line (migrate; see _logged).

    Returns:
        RepoResult(success=True) on completion.
        RepoResult(success=False, message=str(e)) if any GitMirrorError is raised.
    """
    local_dir = _mirrors_path(mirrors_dir, repo.name)
    src_url = repo.source

    try:
        # mirrors_dir must be a private directory of this user (created 0700 if
        # missing): others able to write there could change what gets pushed.
        secure_mkdir(mirrors_dir)
        # Each thread gets its own copy of the environment to avoid race
        # conditions when build_auth_env() adds credentials.
        env = _git_env(repo, repo.get_source_auth(), src_url, git_follow_redirects)

        if Path(local_dir).exists():
            if not dry_run:
                git_ops.check_mirror(local_dir)  # never an enclosing repository
            logger.info("[%s] Fetching updates into existing mirror", repo.name)
            git_ops.fetch_mirror(
                local_dir,
                src_url,
                env=env,
                timeout=timeout,
                dry_run=dry_run,
                exclude_refs=exclude_refs,
                allow_deletions=allow_deletions,
            )
        else:
            logger.info("[%s] Cloning mirror from %s", repo.name, safe_url(src_url))
            git_ops.clone_mirror(src_url, local_dir, env=env, timeout=timeout, dry_run=dry_run)

        if repo.lfs:
            logger.info("[%s] Fetching LFS objects", repo.name)
            git_ops.lfs_fetch_all(local_dir, src_url, env=env, timeout=timeout, dry_run=dry_run)
        elif not dry_run:
            _refuse_untracked_lfs(local_dir)

        return RepoResult(name=repo.name, success=True, message="import ok")

    except GitMirrorError as e:
        logger.error("[%s] %s failed: %s", repo.name, stage, _logged(e, guard_advice))
        return RepoResult(
            name=repo.name,
            success=False,
            message=str(e),
            interrupted=isinstance(e, OperationCancelled),
            deletion_guard=isinstance(e, DeletionGuardError),
        )


def export_repo(
    repo: RepoConfig,
    mirrors_dir: str,
    *,
    timeout: int,
    dry_run: bool,
    exclude_refs: Sequence[str] = DEFAULT_EXCLUDED_REFS,
    allow_deletions: bool = False,
    git_follow_redirects: bool = False,
    stage: str = "Export",
    lfs_checked: bool = False,
    guard_advice: bool = True,
) -> RepoResult:
    """Push a local mirror to the destination repository.

    Requires the local mirror to already exist (i.e. import_repo() was called
    first). If the mirror is missing and dry_run=False, returns an explicit
    failure result with a hint to run import-all first — rather than letting
    git fail with a cryptic error. A directory that is not a bare git
    repository of its own fails too (git_ops.check_mirror).

    In dry_run mode, the existence check is skipped. This lets --dry-run show
    the full command sequence (clone, fetch, push) for documentation purposes
    even when no local mirrors exist yet.

    If repo.lfs is True, git lfs push --all runs FIRST so the destination has
    every LFS object before the refs that reference them arrive (GitLab rejects
    pushes whose LFS objects are missing). If repo.lfs is False but the mirror
    tracks files with LFS, the export FAILS before any push, as the import
    does. Then all refs are pushed with a forced, pruning mirror refspec that
    skips exclude_refs.

    Args:
        repo:        Repository configuration (destination URL, auth, lfs flag).
        mirrors_dir: Root directory where all mirrors are stored.
        timeout:     Maximum seconds allowed for any single git operation.
        dry_run:     When True, log all commands without executing them, and
                     skip the local mirror existence check.
        exclude_refs: Ref patterns never pushed or pruned (GitLab hidden refs).
        allow_deletions: Skip the deletion guard (git_ops.push_mirror).
        git_follow_redirects: Let git follow HTTP redirects (see GlobalConfig).
        stage:       Names the step in the failure log line ('<stage> failed: ...').
        guard_advice: As for import_repo.
        lfs_checked: The LFS usage check already ran on this unchanged mirror
                     (sync_repo, right after import_repo): skip the second git grep.

    Returns:
        RepoResult(success=True) on completion.
        RepoResult(success=False) with an informative message if the local
        mirror is missing (only when dry_run=False).
        RepoResult(success=False, message=str(e)) on any GitMirrorError.
    """
    local_dir = _mirrors_path(mirrors_dir, repo.name)

    # Guard: provide a helpful error instead of a raw git failure when the
    # mirror was never imported. Skipped in dry_run to show the full pipeline.
    if not Path(local_dir).exists() and not dry_run:
        return RepoResult(
            name=repo.name,
            success=False,
            message=f"Local mirror not found at {local_dir}; run import-all first",
        )

    dest_url = repo.dest

    try:
        if not dry_run:
            git_ops.check_mirror(local_dir)  # never an enclosing repository
            if not repo.lfs and not lfs_checked:
                _refuse_untracked_lfs(local_dir)  # as import_repo: never push without them
        dest_env = _git_env(repo, repo.get_dest_auth(), dest_url, git_follow_redirects)

        if repo.lfs:
            logger.info("[%s] Pushing LFS objects", repo.name)
            git_ops.lfs_push_all(
                local_dir, dest_url, env=dest_env, timeout=timeout, dry_run=dry_run
            )

        logger.info("[%s] Pushing mirror to %s", repo.name, safe_url(dest_url))
        git_ops.push_mirror(
            local_dir,
            dest_url,
            env=dest_env,
            timeout=timeout,
            dry_run=dry_run,
            exclude_refs=exclude_refs,
            allow_deletions=allow_deletions,
        )

        return RepoResult(name=repo.name, success=True, message="export ok")

    except GitMirrorError as e:
        logger.error("[%s] %s failed: %s", repo.name, stage, _logged(e, guard_advice))
        return RepoResult(
            name=repo.name,
            success=False,
            message=str(e),
            interrupted=isinstance(e, OperationCancelled),
            deletion_guard=isinstance(e, DeletionGuardError),
        )


def sync_repo(
    repo: RepoConfig,
    mirrors_dir: str,
    *,
    timeout: int,
    dry_run: bool,
    exclude_refs: Sequence[str] = DEFAULT_EXCLUDED_REFS,
    allow_deletions: bool = False,
    git_follow_redirects: bool = False,
    stage_names: tuple[str, str] = ("Import", "Export"),
    guard_advice: bool = True,
) -> RepoResult:
    """Run a complete import → export cycle for a single repository.

    Calls import_repo() then export_repo() in sequence. If import fails,
    export is skipped — there is no point pushing a mirror we failed to
    import — and the import failure result is returned directly.

    This is the operation used by 'gitbit sync-all' and 'gitbit sync'.

    Args:
        repo:        Repository configuration.
        mirrors_dir: Root directory where all mirrors are stored.
        timeout:     Maximum seconds allowed for any single git operation.
        dry_run:     When True, log all commands without executing them.
        exclude_refs: Ref patterns never pushed or pruned (GitLab hidden refs).
        allow_deletions: Skip the deletion guard of the fetch and the push.
        git_follow_redirects: Let git follow HTTP redirects (see GlobalConfig).
        stage_names: How the failure log lines name the fetch and the push
                     (migrate: 'Git parity fetch', 'Git parity push').
        guard_advice: Passed to import_repo and export_repo.

    Returns:
        The export RepoResult on success.
        The import RepoResult (success=False) if the import step fails.
    """
    result = import_repo(
        repo,
        mirrors_dir,
        timeout=timeout,
        dry_run=dry_run,
        exclude_refs=exclude_refs,
        allow_deletions=allow_deletions,
        git_follow_redirects=git_follow_redirects,
        stage=stage_names[0],
        guard_advice=guard_advice,
    )
    if not result.success:
        # Short-circuit: skip export when import failed. The import result
        # already contains the error message the caller needs to report.
        return result
    return export_repo(
        repo,
        mirrors_dir,
        timeout=timeout,
        dry_run=dry_run,
        exclude_refs=exclude_refs,
        allow_deletions=allow_deletions,
        git_follow_redirects=git_follow_redirects,
        stage=stage_names[1],
        lfs_checked=True,  # import_repo just checked this mirror
        guard_advice=guard_advice,
    )


def run_parallel(
    operation: Callable[..., RepoResult],
    repos: Sequence[_Named],
    mirrors_dir: str,
    *,
    workers: int,
    timeout: int,
    dry_run: bool,
    fail_fast: bool = False,
    extra_kwargs: Optional[dict[str, Any]] = None,
    on_result: Optional[Callable[[RepoResult], None]] = None,
) -> list[RepoResult]:
    """Execute a sync operation on multiple repositories concurrently.

    Uses a ThreadPoolExecutor to process up to `workers` repos in parallel.
    Git operations are network/disk I/O bound, so threading gives real
    concurrency even with CPython's GIL.

    Repos are submitted lazily, at most `workers` at a time, and results
    arrive in completion order. By default all repos are processed
    regardless of individual failures.

    When fail_fast=True, no repo starts after the first failure; the ones
    never started appear with a "skipped — fail-fast triggered" message.
    Repos already running finish and their real results are reported.

    After Ctrl-C / SIGTERM (cancel.request()) no repo starts either: the ones
    never started get an interrupted result ("interrupted (SIGINT) before it
    started"); the running ones stop at their next git command or stage
    (cancel.py) and return their own interrupted result.

    Unexpected exceptions from futures (bugs in operation code, not git
    failures — those are captured inside import/export_repo) are caught and
    wrapped in failure RepoResult objects so they surface in the summary
    rather than being silently lost.

    Args:
        operation:   Callable with signature:
                       (repo: RepoConfig, mirrors_dir: str, *, timeout: int,
                        dry_run: bool) -> RepoResult
                     Typically sync_repo, import_repo, or export_repo.
        repos:       List of repositories to process. May be empty.
        mirrors_dir: Root directory where all mirrors are stored.
        workers:     Maximum number of concurrent threads. Sourced from
                     GlobalConfig.parallel or the --parallel CLI flag.
        timeout:     Maximum seconds per git operation, forwarded to operation.
        dry_run:     Forwarded verbatim to operation.
        fail_fast:   When True, stop processing after the first failure and
                     mark all pending (not yet started) futures as skipped.
        extra_kwargs: Additional keyword arguments forwarded to every
                     operation call (e.g. exclude_refs for export/sync).
        on_result:   Called with each started repo's result as soon as it
                     finishes, in the calling thread (never concurrently), so
                     the CLI can save it at once: a crash (SIGKILL, OOM,
                     reboot) then loses only the repos still running. Not
                     called for the repos that never started.

    Returns:
        List of RepoResult, exactly one per repo: the started ones in
        completion order, then the ones never started. The list always has
        the same length as repos.
    """
    results: list[RepoResult] = []
    extra = extra_kwargs or {}
    failed_repo: str | None = None  # name of the first repo that triggered fail-fast
    queue = iter(repos)
    running: dict[Future[RepoResult], _Named] = {}

    with ThreadPoolExecutor(max_workers=workers) as pool:

        def start_next() -> bool:
            """Submit the next repo unless the run is stopping; False when none was."""
            if cancel.requested() or failed_repo is not None:
                return False
            repo = next(queue, None)
            if repo is None:
                return False
            future = pool.submit(
                operation, repo, mirrors_dir, timeout=timeout, dry_run=dry_run, **extra
            )
            running[future] = repo
            return True

        # Submitted lazily, at most `workers` at a time: after Ctrl-C / SIGTERM
        # (cancel.requested()) or a fail-fast failure nothing new starts.
        for _ in range(workers):
            if not start_next():
                break
        while running:
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in done:
                repo = running.pop(future)
                try:
                    result = future.result()
                except Exception as e:
                    # A bug in the operation (GitMirrorError subclasses are
                    # captured inside it and returned as RepoResult).
                    logger.error("[%s] Unexpected error: %s", repo.name, e)
                    result = RepoResult(name=repo.name, success=False, message=str(e))
                results.append(result)
                if fail_fast and not result.success and failed_repo is None:
                    failed_repo = result.name
                    logger.warning(
                        "Fail-fast triggered by [%s] — cancelling remaining repos.", failed_repo
                    )
                start_next()
                if on_result is not None:
                    on_result(result)

    for repo in queue:  # never started
        if cancel.requested():
            results.append(
                RepoResult(
                    name=repo.name,
                    success=False,
                    message=f"interrupted ({cancel.signal_name()}) before it started",
                    interrupted=True,
                )
            )
        else:
            results.append(
                RepoResult(
                    name=repo.name,
                    success=False,
                    message=f"skipped — fail-fast triggered by [{failed_repo}]",
                )
            )
    return results


def print_summary(results: list[RepoResult]) -> None:
    """Log a structured summary of all repository operation results.

    Emits two sections to the INFO logger:
      1. A single-line totals line: "Summary: N succeeded, M failed"
      2. One line per repo: "[OK|FAIL] <name>: <message>"

    All output goes through the logger (not print/click.echo) so it respects
    the --verbose flag and the configured log format.

    Args:
        results: List of RepoResult from run_parallel() or a direct call to
                 import/export/sync_repo.
    """
    ok = sum(1 for r in results if r.success)
    fail = len(results) - ok
    logger.info("Summary: %d succeeded, %d failed", ok, fail)
    for r in results:
        status = "OK" if r.success else "FAIL"
        logger.info("  [%s] %s: %s", status, r.name, r.message)
