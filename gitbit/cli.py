"""
Click-based command-line interface for gitbit.

This module defines all user-facing subcommands and wires them to the sync
and config layers. It is the outermost layer of the application — it handles
user input, sets up logging, and translates library results into exit codes.

Command overview
----------------
  sync-all    Full pipeline: fetch all sources, push to all destinations.
  import-all  Fetch sources only (no push). Stage mirrors for later export.
  export-all  Push mirrors to destinations only (no fetch). Requires import first.
  sync        Ad-hoc single-repo mirror without a config file.
  validate    Check the config file offline — no network, no git calls.
  status      Show local mirror state (size, last-modified) — no network.
  logs        View and filter the persistent activity log.
  preflight   Read-only GitLab migration checks (versions, admin, settings, data).
  migrate     GitLab → GitLab project migration (export/import + git parity + verify).
  verify      Compare migrated projects SHA by SHA and by GitLab data counts.

Architecture notes
------------------
  Shared option decorators (_config_option, _dry_run_option, etc.) are defined
  once as module-level Click option objects and applied via the decorator syntax
  (@_config_option) to avoid duplicating the same option definitions across the
  four batch commands.

  _setup_logging() is called at the start of every command so the log level
  and format are consistent regardless of which subcommand is invoked. It
  resolves ~/.gitbit once (fsutil.resolve_trusted: $HOME may be a trusted
  link), creates it and its logs directory owner-only (fsutil.secure_mkdir)
  and tightens log files older versions left readable to others.

  Data directories (mirrors_dir, work_dir, sync --mirrors-dir) are resolved
  once when loaded and prepared by _prepare_data_dir(): inside ~/.gitbit
  they belong to gitbit and are tightened; elsewhere a shared directory is
  refused, never chmod-ed.

  main() sets the process umask to 077 before any command runs, so every
  file and directory gitbit, git and git-lfs create (mirror objects, refs,
  packs, export archives, reports, temporary files) is owner-only (0600 /
  0700). Mirrors and archives contain complete repository and project data;
  the default umask (typically 022) would make them readable by every local
  user. git honours the umask unless a repository sets core.sharedRepository,
  which gitbit never does.

  main() also installs sys.excepthook and threading.excepthook handlers
  that print an uncaught exception's traceback through redact.clean()
  (sanitize, then redact), so a bug can never print a registered token, URL
  credentials or a server's terminal control sequences (log records are
  cleaned by RedactingFilter on both handlers). Everything the commands
  print goes through _echo(), i.e. redact.clean(), since lines embed server
  and git text, config values and command-line names.

  All commands catch GitMirrorError from the config/sync layers and convert
  them to a user-readable message on stderr + sys.exit(1). Library code never
  calls sys.exit() directly.

  Exit codes:
    0 — all repos succeeded (or no errors found for validate).
    1 — one or more repos failed, config is invalid, or errors were found.
    130 / 143 / 129 / 131 — a command that runs git (sync, sync-all,
          import-all, export-all, preflight, migrate, verify) was interrupted
          by SIGINT (Ctrl-C) / SIGTERM / SIGHUP / SIGQUIT: no new repo or
          project started, running git commands were stopped (cancel.py), and
          the results so far were saved (batch commands record the
          interrupted ones as 'interrupted').
"""

from __future__ import annotations

import contextlib
import io
import logging
import os
import re
import shlex
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import TracebackType
from typing import Any, Callable, Iterator, Protocol, TypeVar, cast

import click
from pydantic import ValidationError

from . import __version__, cancel, git_ops
from .config import (
    DEFAULT_TIMEOUT,
    MAX_MIGRATE_PARALLEL,
    MAX_PARALLEL,
    MIN_TIMEOUT,
    Config,
    MigrationConfig,
    MigrationProject,
    RepoConfig,
    is_gitbit_owned,
    load_config,
    load_migration_config,
    validate_config,
)
from .exceptions import GitMirrorError, OperationCancelled
from .fsutil import resolve_trusted, restrict_file, secure_mkdir, size_text
from .lock import run_lock
from .migrate import MigrationContext, build_context, migrate_project, verify_project
from .preflight import Finding, run_preflight
from .redact import RedactingFilter, clean
from .state import get_failed_repos, load_state, record_results, save_state, state_path
from .sync import (
    RepoResult,
    export_repo,
    get_repo_status,
    import_repo,
    print_summary,
    run_parallel,
    sync_repo,
)
from .verify import Check, VerifyReport, write_report


class _HasName(Protocol):
    @property
    def name(self) -> str: ...


# Anything selectable by name: RepoConfig or MigrationProject.
_Named = TypeVar("_Named", bound=_HasName)


# Shared Click context settings: support both -h and --help, and allow longer
# help text to avoid word-wrapping option descriptions too aggressively.
CONTEXT_SETTINGS = dict(help_option_names=["-h", "--help"], max_content_width=100)

# ---------------------------------------------------------------------------
# Persistent file logging
# ---------------------------------------------------------------------------

_LOG_DIR = Path.home() / ".gitbit" / "logs"
_LOG_FILE = _LOG_DIR / "gitbit.log"
_LOG_MAX_BYTES = 5 * 1024 * 1024  # 5 MB per file before rotation
_LOG_BACKUP_COUNT = 5  # keep 5 rotated files → up to 30 MB total

# Third-party loggers that write request URLs at DEBUG; kept at INFO (_setup_logging).
_HTTP_LOGGERS = ("urllib3", "requests")

# Process umask set by main(): new files 0600, new directories 0700.
_PRIVATE_UMASK = 0o077

# Parses a structured line written by the file log handler:
#   2026-05-08T10:30:00 INFO     sync-all     [Test Project] Cloning mirror...
_LOG_LINE_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})"
    r"\s+(?P<level>[A-Z]+)"
    r"\s+(?P<command>\S+)"
    r"\s+(?P<message>.*)$"
)

_LEVEL_VALUES: dict[str, int] = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
}


class _PrivateRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler that creates log files readable by the owner only (0600)."""

    def _open(self) -> io.TextIOWrapper:
        fd = os.open(self.baseFilename, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        return cast(io.TextIOWrapper, os.fdopen(fd, self.mode, encoding=self.encoding))


class _CommandFilter(logging.Filter):
    """Inject the active command name into every log record for the file handler."""

    def __init__(self, command: str) -> None:
        super().__init__()
        self._command = command

    def filter(self, record: logging.LogRecord) -> bool:
        record.command = self._command
        return True


def _echo(message: object = "", err: bool = False) -> None:
    """click.echo through redact.clean(): every line the CLI prints may embed
    external text (server or git output, config values, command-line names)."""
    click.echo(clean(str(message)), err=err)


def _prepare_data_dir(path: str) -> None:
    """Create or check a top-level data directory (mirrors_dir, work_dir).

    Inside ~/.gitbit (the defaults) the directory is gitbit's own and is
    tightened to owner-only if an older version or a umask-002 system left
    it open; a directory the user configured elsewhere is refused instead
    (fsutil.secure_mkdir). `path` must already be resolved.
    """
    secure_mkdir(path, private=is_gitbit_owned(path))


def _setup_logging(verbose: bool, command: str = "gitbit") -> None:
    """Configure root logger for the current command invocation.

    Sets up two handlers:
      - StreamHandler (stderr) for interactive terminal output.
      - RotatingFileHandler (~/.gitbit/logs/gitbit.log) for persistent audit log.

    The file handler includes the command name in every entry so logs from
    different commands can be filtered by source. Console output is unchanged.

    ~/.gitbit and its logs directory are gitbit's own: they are created, or
    tightened, to 0700, and refused if they are symlinks. Log files left
    world-readable by gitbit 0.3.x (only new files used to get 0600) are
    chmod-ed to 0600 — regular files owned by the user only, never through
    a symlink (fsutil.restrict_file). Exits 1 if a directory is unsafe.

    Args:
        verbose: When True, sets log level to DEBUG.
        command: Active CLI command name injected into every file log entry.
    """
    level = logging.DEBUG if verbose else logging.INFO

    console_handler = logging.StreamHandler(sys.stderr)
    console_handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s %(levelname)-8s %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
    )

    try:
        # Resolved once ($HOME may legitimately be a link); used from here on.
        log_dir = Path(resolve_trusted(_LOG_DIR))
        secure_mkdir(log_dir.parent, private=True)
        secure_mkdir(log_dir, private=True)
    except GitMirrorError as e:
        _echo(f"Error: {e}", err=True)
        sys.exit(1)
    log_file = log_dir / _LOG_FILE.name
    for old_log in [log_file] + [
        log_dir / f"{_LOG_FILE.name}.{i}" for i in range(1, _LOG_BACKUP_COUNT + 1)
    ]:
        restrict_file(old_log)
    file_handler = _PrivateRotatingFileHandler(
        log_file,
        maxBytes=_LOG_MAX_BYTES,
        backupCount=_LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    file_handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s %(levelname)-8s %(command)-12s %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
    )

    # Attach the filter to the file_handler, NOT the root logger.
    # Logger-level filters are only applied to records logged directly to that
    # logger; records that propagate from child loggers (gitbit.sync, git_ops,
    # worker threads) bypass the root logger's own filter() call via
    # callHandlers(). Attaching to the handler ensures _CommandFilter.filter()
    # is called for every record the handler processes, regardless of origin.
    file_handler.addFilter(_CommandFilter(command))

    # Backstop: mask every registered secret (tokens) in both outputs.
    console_handler.addFilter(RedactingFilter())
    file_handler.addFilter(RedactingFilter())

    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()
    root.filters.clear()
    root.addHandler(console_handler)
    root.addHandler(file_handler)
    # The HTTP libraries log every request target at DEBUG, query included. A
    # redirect to object storage carries a presigned query (X-Amz-Signature=...)
    # that RedactingFilter cannot recognise and that downloads the export without
    # a token (see gitlab_api's module docstring). Only gitbit's own lines, which
    # name origins, describe requests, whatever --verbose says.
    for name in _HTTP_LOGGERS:
        logging.getLogger(name).setLevel(logging.INFO)


# ---------------------------------------------------------------------------
# Custom help renderer
# ---------------------------------------------------------------------------


class _GitbitGroup(click.Group):
    """Click Group subclass that renders a styled, modern help screen."""

    def get_help(self, ctx: click.Context) -> str:
        # Use colors only when writing to a real terminal (respects NO_COLOR).
        color = sys.stdout.isatty() and "NO_COLOR" not in os.environ

        def s(text: str, *codes: str) -> str:
            """Wrap text in ANSI SGR codes when color is enabled."""
            return f"\033[{';'.join(codes)}m{text}\033[0m" if color else text

        def section(label: str, width: int = 68) -> str:
            """Return a styled "── LABEL ─────" divider filling `width` columns."""
            prefix = "  ── "  # "  ── "
            fill = max(0, width - len(prefix) - len(label) - 1)
            line = prefix + label + " " + "─" * fill
            return s(line, "1", "33")  # bold yellow

        def cmd_row(name: str, desc: str) -> str:
            return f"    {s(f'{name:<12}', '1', '32')}  {desc}"

        def short(name: str) -> str:
            cmd = self.commands.get(name)
            return cmd.get_short_help_str(limit=70) if cmd else ""

        lines = [
            "",
            (
                f"  {s('gitbit', '1', '36')}"
                f"  {s('v' + __version__, '90')}"
                f"  {s(chr(183), '90')}"  # · middle dot
                f"  {s('Mirror Git repositories with full ref fidelity', '2')}"
            ),
            "",
            (
                f"  {s('Usage:', '1')}"
                f"  gitbit"
                f"  {s('[OPTIONS]', '90')}"
                f"  {s('COMMAND', '1')}"
                f"  {s('[ARGS]...', '90')}"
            ),
            "",
            section("Batch Commands"),
            cmd_row("sync-all", short("sync-all")),
            cmd_row("import-all", short("import-all")),
            cmd_row("export-all", short("export-all")),
            "",
            section("Single Repository"),
            cmd_row("sync", short("sync")),
            "",
            section("GitLab Migration"),
            cmd_row("preflight", short("preflight")),
            cmd_row("migrate", short("migrate")),
            cmd_row("verify", short("verify")),
            "",
            section("Inspect & Verify"),
            cmd_row("validate", short("validate")),
            cmd_row("status", short("status")),
            cmd_row("logs", short("logs")),
            "",
            section("Options"),
            f"    {s('--version', '1')}      Show the version and exit.",
            f"    {s('-h, --help', '1')}     Show this message and exit.",
            "",
            "  " + s("Run 'gitbit COMMAND --help' for detailed help on any command.", "2"),
            "",
        ]
        return "\n".join(lines)


@click.group(cls=_GitbitGroup, context_settings=CONTEXT_SETTINGS)
@click.version_option(__version__, prog_name="gitbit")
def main() -> None:
    """Gitbit — mirror Git repositories with full ref fidelity."""
    # Owner-only for everything created from here on, by gitbit and by the
    # git / git-lfs processes it starts (they inherit the umask).
    os.umask(_PRIVATE_UMASK)
    _install_excepthooks()


# Printed instead when a hook itself fails: fixed text, so nothing secret.
_HOOK_FAILURE = "gitbit: internal error (details suppressed)\n"


def _write_stderr(text: str) -> None:
    """Write to stderr in its own encoding; unencodable characters are backslash-escaped."""
    stream = sys.stderr
    if stream is None:  # e.g. pythonw: nowhere to print
        return
    encoding = getattr(stream, "encoding", None) or "utf-8"
    stream.write(text.encode(encoding, "backslashreplace").decode(encoding, "replace"))
    stream.flush()


def _report(render: Callable[[], str]) -> None:
    """Print render() through clean(); never raise, never show uncleaned text.

    Any failure — formatting the traceback, repr() of an object, clean(),
    encoding or writing — prints only _HOOK_FAILURE (or nothing, if even
    that cannot be written). There is no fallback to Python's default
    display, which would print the raw text.
    """
    try:
        _write_stderr(clean(render()))
    except BaseException:
        try:
            _write_stderr(_HOOK_FAILURE)
        except BaseException:
            pass


def _redacting_excepthook(
    exc_type: type[BaseException], exc: BaseException, tb: TracebackType | None
) -> None:
    """sys.excepthook: print the traceback as Python would, through clean()."""
    _report(lambda: "".join(traceback.format_exception(exc_type, exc, tb)))


def _redacting_thread_excepthook(args: threading.ExceptHookArgs) -> None:
    """threading.excepthook: like the default (SystemExit is silent), through clean()."""
    if args.exc_type is SystemExit:
        return

    def render() -> str:
        name = args.thread.name if args.thread is not None else threading.get_ident()
        lines = traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)
        return f"Exception in thread {name}:\n" + "".join(lines)

    _report(render)


def _redacting_unraisablehook(args: sys.UnraisableHookArgs) -> None:
    """sys.unraisablehook (exceptions in __del__, finalizers, GC callbacks), through clean()."""

    def render() -> str:
        head = args.err_msg or "Exception ignored in"
        if args.object is not None:
            head = f"{head}: {args.object!r}"
        lines = traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)
        return f"{head}\n" + "".join(lines)

    _report(render)


def _install_excepthooks() -> None:
    """Route uncaught and unraisable exceptions through redact.clean().

    An unexpected exception (a bug) is printed by Python's default hooks
    with its full message, which may contain a token git or a server echoed,
    or terminal control sequences from a server. Logging already cleans
    what it emits (RedactingFilter); these hooks clean the rest: the main
    thread (sys.excepthook), worker threads (threading.excepthook) and
    exceptions Python cannot raise, e.g. in __del__ (sys.unraisablehook).
    Each hook is total: it never raises and never falls back to the default.
    """
    sys.excepthook = _redacting_excepthook
    threading.excepthook = _redacting_thread_excepthook
    sys.unraisablehook = _redacting_unraisablehook


# ---------------------------------------------------------------------------
# Shared option decorators
#
# Defined once here and applied to each batch command via:
#   @main.command("name")
#   @_config_option
#   @_dry_run_option
#   ...
#
# This avoids repeating the same option definitions in four places and
# ensures that all batch commands have identical flag names and help text.
# ---------------------------------------------------------------------------

_config_option = click.option(
    "-c",
    "--config",
    "config_path",
    required=True,
    metavar="FILE",
    help="Path to the JSON configuration file.",
)
_dry_run_option = click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Print each git command without executing it. No data is transferred.",
)
# The same bounds as the config values they override (config.py); a value outside
# them is a usage error (exit 2), never a traceback or a bypassed limit.
_parallel_option = click.option(
    "--parallel",
    default=None,
    type=click.IntRange(1, MAX_PARALLEL),
    metavar="N",
    help=f"Number of repositories to process concurrently (1-{MAX_PARALLEL}). "
    "Overrides the config value.",
)
_migrate_parallel_option = click.option(
    "--parallel",
    default=None,
    type=click.IntRange(1, MAX_MIGRATE_PARALLEL),
    metavar="N",
    help=f"Number of projects to migrate concurrently (1-{MAX_MIGRATE_PARALLEL}), and to "
    "check in the pre-flight that runs first. Overrides the config value parallel.",
)
_preflight_parallel_option = click.option(
    "--parallel",
    default=None,
    type=click.IntRange(1, MAX_MIGRATE_PARALLEL),
    metavar="N",
    help=f"Number of projects to check concurrently (1-{MAX_MIGRATE_PARALLEL}). "
    "Overrides the config value parallel.",
)
_timeout_option = click.option(
    "--timeout",
    default=None,
    type=click.IntRange(min=MIN_TIMEOUT),
    metavar="SECONDS",
    help=f"Maximum time allowed per git command (at least {MIN_TIMEOUT}). Overrides the "
    f"config value; sync uses {DEFAULT_TIMEOUT} unless given.",
)
_verbose_option = click.option(
    "--verbose",
    is_flag=True,
    default=False,
    help="Enable DEBUG-level logging including every git command and retry attempt.",
)
_only_option = click.option(
    "--only",
    "only",
    multiple=True,
    metavar="NAME",
    help=(
        "Process ONLY the named repo(s). May be repeated. "
        "Mutually exclusive with --exclude and --retry-failed."
    ),
)
_exclude_option = click.option(
    "--exclude",
    "exclude",
    multiple=True,
    metavar="NAME",
    help=(
        "Skip the named repo(s). May be repeated. "
        "Mutually exclusive with --only and --retry-failed."
    ),
)
_fail_fast_option = click.option(
    "--fail-fast",
    "fail_fast",
    is_flag=True,
    default=False,
    help="Stop processing after the first repository failure.",
)
_retry_failed_option = click.option(
    "--retry-failed",
    "retry_failed",
    is_flag=True,
    default=False,
    help=(
        "Re-run only repos that failed in the previous run (from state file). "
        "Mutually exclusive with --only and --exclude."
    ),
)


_allow_deletions_option = click.option(
    "--allow-deletions",
    "allow_deletions",
    is_flag=True,
    default=False,
    help=(
        "Let this run delete refs even when a fetch or push would delete more than half "
        "of a repository's refs (at least 10, or all of them; a push also counts forced "
        "updates that keep no old commit). Without it such a step is refused: an emptied, "
        "wrong or recreated repository would wipe the mirror and then the destination."
    ),
)


def _format_sync_age(iso_str: str | None) -> str:
    """Convert an ISO-8601 timestamp from the state file to a relative age string.

    Parses the stored ``last_sync_at`` value and delegates to ``_format_age()``
    for the human-readable representation. Returns ``"never"`` when no timestamp
    has been recorded yet.

    Args:
        iso_str: An ISO-8601 datetime string like ``"2026-05-08T10:30:12"``,
                 or None if the repo has never been synced.

    Returns:
        A short relative age string (e.g. ``"2h ago"``) or ``"never"``.
    """
    if not iso_str:
        return "never"
    try:
        dt = datetime.strptime(iso_str, "%Y-%m-%dT%H:%M:%S")
        return _format_age(dt.timestamp())
    except ValueError:
        return "?"


def _select_repos(
    repos: list[_Named],
    only: tuple[str, ...],
    exclude: tuple[str, ...],
    retry_failed: bool,
    state: dict[str, Any],
) -> list[_Named] | None:
    """Filter the repo list according to --only, --exclude, and --retry-failed.

    Validates mutual exclusivity of the flags and that named repos exist in the
    config. Emits warnings for --exclude names that are not in the config (they
    may be typos but are non-fatal). Emits errors and returns None for --only
    names that are not in the config (those are always mistakes).

    Args:
        repos:        Full list of RepoConfig objects from the loaded config.
        only:         Tuple of repo names from --only (may be empty).
        exclude:      Tuple of repo names from --exclude (may be empty).
        retry_failed: Whether --retry-failed was set.
        state:        State dict from load_state().

    Returns:
        The filtered list of RepoConfig objects, or None if a validation error
        was detected (the caller should then exit with code 1).
    """
    # --- Mutual exclusivity checks ---
    flags_set = [bool(only), bool(exclude), retry_failed]
    active = sum(flags_set)
    if active > 1:
        combos = []
        if only:
            combos.append("--only")
        if exclude:
            combos.append("--exclude")
        if retry_failed:
            combos.append("--retry-failed")
        _echo(
            f"Error: {' and '.join(combos)} are mutually exclusive. " "Use at most one.",
            err=True,
        )
        return None

    name_to_repo = {r.name: r for r in repos}

    # --- --only: keep only the explicitly named repos ---
    if only:
        missing = [n for n in only if n not in name_to_repo]
        if missing:
            for m in missing:
                _echo(f"Error: --only '{m}' is not defined in the config.", err=True)
            return None
        return [name_to_repo[n] for n in only if n in name_to_repo]

    # --- --exclude: remove the named repos ---
    if exclude:
        unknown = [n for n in exclude if n not in name_to_repo]
        for u in unknown:
            _echo(f"Warning: --exclude '{u}' is not in config — skipping.", err=True)
        return [r for r in repos if r.name not in set(exclude)]

    # --- --retry-failed: keep only repos that failed last time ---
    if retry_failed:
        failed_names = get_failed_repos(state)
        if not failed_names:
            _echo("No failed repos recorded in state. Nothing to retry.")
            return []  # Empty list — caller should exit 0
        # Warn about names in state that are no longer in config.
        for name in failed_names:
            if name not in name_to_repo:
                _echo(
                    f"Warning: failed repo '{name}' is no longer in config — skipping.",
                    err=True,
                )
        selected = [name_to_repo[n] for n in failed_names if n in name_to_repo]
        if not selected:
            _echo("No matching repos left after filtering. Nothing to retry.")
            return []
        return selected

    # --- No filter flags: process all repos ---
    return repos


def _run_batch(
    command: str,
    operation: Callable[..., RepoResult],
    config_path: str,
    dry_run: bool,
    parallel: int | None,
    timeout: int | None,
    verbose: bool,
    only: tuple[str, ...],
    exclude: tuple[str, ...],
    fail_fast: bool,
    retry_failed: bool,
    allow_deletions: bool,
) -> None:
    """Shared body of sync-all, import-all and export-all.

    Loads the config, takes the mirrors_dir run lock, checks the git version,
    selects repos (--only/--exclude/--retry-failed), runs `operation` on them
    in parallel, prints the summary, records state, and exits 1 if any repo
    failed so the caller (cron, CI, etc.) can detect errors.
    """
    _setup_logging(verbose, command)
    try:
        cfg = load_config(config_path)
    except GitMirrorError as e:
        _echo(f"Error: {e}", err=True)
        sys.exit(1)

    resume = f"gitbit {command} -c {shlex.quote(config_path)} --retry-failed"
    with _interruptible(resume, "" if dry_run else _SAVED):  # a dry run saves nothing
        try:
            git_ops.ensure_git_version()
            # Hold the lock for the whole run, including the state read/write, so
            # two concurrent runs can neither race on mirrors nor clobber state.
            _prepare_data_dir(cfg.global_config.mirrors_dir)
            with run_lock(cfg.global_config.mirrors_dir):
                results = _run_selected(
                    command,
                    operation,
                    cfg,
                    dry_run,
                    parallel,
                    timeout,
                    only,
                    exclude,
                    fail_fast,
                    retry_failed,
                    allow_deletions,
                )
        except GitMirrorError as e:
            _echo(f"Error: {e}", err=True)
            sys.exit(1)

    if any(not r.success for r in results):
        sys.exit(1)


_SAVED = "Finished results were saved; the interrupted and never-started ones are recorded as such."


@contextlib.contextmanager
def _interruptible(resume: str, note: str = "") -> Iterator[None]:
    """Run a command's git work with SIGINT, SIGTERM, SIGHUP and SIGQUIT handled.

    The handlers (cancel.install_handlers, main thread) stay installed until
    the block ends, i.e. until the results and the state are saved: a second
    Ctrl-C only escalates the stop of git, it cannot interrupt the save. If an
    interruption was requested, the command then exits with 128 + the signal
    number (130 SIGINT, 143 SIGTERM, 129 SIGHUP, 131 SIGQUIT), also when the
    block itself ended with an error exit. From the moment that is decided
    (cancel.finish) until the process exits, these signals are ignored: a
    further Ctrl-C cannot end gitbit by signal instead of exit code 130.
    """
    cancel.reset()
    restore = cancel.install_handlers()
    error_exit: SystemExit | None = None
    try:
        yield
    except SystemExit as e:
        error_exit = e
    finally:
        interrupted = cancel.finish(restore)
    if interrupted:
        _echo(
            f"Interrupted ({cancel.signal_name()}). {note + ' ' if note else ''}"
            f"Re-run with: {resume}",
            err=True,
        )
        sys.exit(cancel.exit_code())
    if error_exit is not None:
        raise error_exit


def _run_selected(
    command: str,
    operation: Callable[..., RepoResult],
    cfg: Config,
    dry_run: bool,
    parallel: int | None,
    timeout: int | None,
    only: tuple[str, ...],
    exclude: tuple[str, ...],
    fail_fast: bool,
    retry_failed: bool,
    allow_deletions: bool,
) -> list[RepoResult]:
    """Select repos, run the batch, persist results (not for a dry run). Exits on bad selection.

    The results are kept in '<mirrors_dir>/.gitbit-state.json' (state.state_path);
    the caller holds that directory's run lock.
    """
    path = state_path(cfg.global_config.mirrors_dir)
    state = load_state(path)
    selected = _select_repos(cfg.repos, only, exclude, retry_failed, state)
    if selected is None:
        sys.exit(1)
    if not selected:
        sys.exit(0)

    # CLI flags override config values when provided; fall back to config defaults.
    workers = parallel or cfg.global_config.parallel
    secs = timeout or cfg.global_config.timeout
    extra: dict[str, Any] = {
        "git_follow_redirects": cfg.global_config.git_follow_redirects,
        "exclude_refs": cfg.global_config.exclude_refs,  # not pushed, pruned or guarded
        "allow_deletions": allow_deletions,
    }

    saved: list[RepoResult] = []
    results = run_parallel(
        operation,
        selected,
        cfg.global_config.mirrors_dir,
        workers=workers,
        timeout=secs,
        dry_run=dry_run,
        fail_fast=fail_fast,
        extra_kwargs=extra,
        # A dry run transferred nothing: the last real results stay.
        on_result=None if dry_run else _saving_each(command, saved, state, path),
    )
    print_summary(results)
    if not dry_run:
        _save_results(results[len(saved) :], command, state, path)  # the never-started ones
    return results


def _save_results(
    results: list[RepoResult], command: str, state: dict[str, Any], path: Path
) -> None:
    """Record these results in `state` and write it to `path` (state.save_state).
    The caller holds the run lock of the directory `path` is in."""
    if results:
        record_results(state, results, command)
        save_state(state, path)


def _saving_each(
    command: str, saved: list[RepoResult], state: dict[str, Any], path: Path
) -> Callable[[RepoResult], None]:
    """run_parallel's on_result: save each result as soon as it arrives and append
    it to `saved` (run_parallel lists those first, then the never-started ones).
    A crash (SIGKILL, OOM, reboot) then loses only the repos still running."""

    def save(result: RepoResult) -> None:
        saved.append(result)
        _save_results([result], command, state, path)

    return save


# ---------------------------------------------------------------------------
# sync-all
# ---------------------------------------------------------------------------


@main.command("sync-all")
@_config_option
@_dry_run_option
@_parallel_option
@_timeout_option
@_verbose_option
@_only_option
@_exclude_option
@_fail_fast_option
@_retry_failed_option
@_allow_deletions_option
def sync_all(
    config_path: str,
    dry_run: bool,
    parallel: int | None,
    timeout: int | None,
    verbose: bool,
    only: tuple[str, ...],
    exclude: tuple[str, ...],
    fail_fast: bool,
    retry_failed: bool,
    allow_deletions: bool,
) -> None:
    """Full sync: fetch all sources, then push to all destinations.

    \b
    For each repository defined in the config file:
      1. Clone the source (or fetch updates if already cloned).
      2. Optionally fetch all Git LFS objects.
      3. Push LFS objects (if enabled), then force-push every ref to the
         destination, pruning deleted refs. GitLab hidden refs are skipped.

    Repositories are processed in parallel up to the --parallel limit.
    Failed repositories are reported in the summary but do not stop others
    unless --fail-fast is set.
    """
    _run_batch(
        "sync-all",
        sync_repo,
        config_path,
        dry_run,
        parallel,
        timeout,
        verbose,
        only,
        exclude,
        fail_fast,
        retry_failed,
        allow_deletions,
    )


# ---------------------------------------------------------------------------
# import-all
# ---------------------------------------------------------------------------


@main.command("import-all")
@_config_option
@_dry_run_option
@_parallel_option
@_timeout_option
@_verbose_option
@_only_option
@_exclude_option
@_fail_fast_option
@_retry_failed_option
@_allow_deletions_option
def import_all(
    config_path: str,
    dry_run: bool,
    parallel: int | None,
    timeout: int | None,
    verbose: bool,
    only: tuple[str, ...],
    exclude: tuple[str, ...],
    fail_fast: bool,
    retry_failed: bool,
    allow_deletions: bool,
) -> None:
    """Fetch all source repositories into local mirrors.

    \b
    For each repository in the config file, either:
      - Clones the source as a bare mirror (first run), or
      - Fetches and prunes updates into the existing mirror.

    Does NOT push to destinations. Use 'export-all' as a follow-up step,
    or use 'sync-all' to do both in one command.
    """
    _run_batch(
        "import-all",
        import_repo,
        config_path,
        dry_run,
        parallel,
        timeout,
        verbose,
        only,
        exclude,
        fail_fast,
        retry_failed,
        allow_deletions,
    )


# ---------------------------------------------------------------------------
# export-all
# ---------------------------------------------------------------------------


@main.command("export-all")
@_config_option
@_dry_run_option
@_parallel_option
@_timeout_option
@_verbose_option
@_only_option
@_exclude_option
@_fail_fast_option
@_retry_failed_option
@_allow_deletions_option
def export_all(
    config_path: str,
    dry_run: bool,
    parallel: int | None,
    timeout: int | None,
    verbose: bool,
    only: tuple[str, ...],
    exclude: tuple[str, ...],
    fail_fast: bool,
    retry_failed: bool,
    allow_deletions: bool,
) -> None:
    """Push all local mirrors to their configured destinations.

    \b
    Force-pushes every ref from the local mirror to the destination and
    prunes refs deleted at the source (GitLab hidden refs are skipped).
    Does NOT fetch from sources first.

    Requires local mirrors to exist — run 'import-all' beforehand,
    or use 'sync-all' to fetch and push in a single step.
    """
    _run_batch(
        "export-all",
        export_repo,
        config_path,
        dry_run,
        parallel,
        timeout,
        verbose,
        only,
        exclude,
        fail_fast,
        retry_failed,
        allow_deletions,
    )


# ---------------------------------------------------------------------------
# sync (ad-hoc, no config file required)
# ---------------------------------------------------------------------------


@main.command("sync")
@click.option(
    "--source",
    required=True,
    metavar="URL",
    help="Source Git repository URL (SSH or HTTPS).",
)
@click.option(
    "--dest",
    required=True,
    metavar="URL",
    help="Destination Git repository URL (SSH or HTTPS).",
)
@click.option(
    "--name",
    default="adhoc",
    show_default=True,
    metavar="NAME",
    help="Name of the local mirror folder, <mirrors-dir>/<name>; also labels the log lines.",
)
@click.option(
    "--lfs",
    is_flag=True,
    default=False,
    help="Also mirror Git LFS objects (requires git-lfs).",
)
@click.option(
    "--mirrors-dir",
    default="~/.gitbit/mirrors",
    show_default=True,
    metavar="PATH",
    help="Directory where local mirror clones are stored.",
)
@click.option(
    "--git-follow-redirects",
    is_flag=True,
    default=False,
    help="Let git follow HTTP redirects (off by default; see git_follow_redirects).",
)
@_dry_run_option
@_timeout_option
@_verbose_option
@_allow_deletions_option
def sync_single(
    source: str,
    dest: str,
    name: str,
    lfs: bool,
    mirrors_dir: str,
    git_follow_redirects: bool,
    dry_run: bool,
    timeout: int | None,
    verbose: bool,
    allow_deletions: bool,
) -> None:
    """Mirror a single repository from source to destination.

    \b
    No config file required. Clones the source as a bare mirror (or fetches
    updates if already cloned), then pushes all refs to the destination.
    Credentials are picked up from SSH agent or environment variables.
    """
    _setup_logging(verbose, "sync")

    # Expand ~ and $VAR in the mirrors-dir path since Click does not do this
    # automatically, then resolve trusted links once, like GlobalConfig does.
    try:
        mirrors_dir = resolve_trusted(os.path.expandvars(os.path.expanduser(mirrors_dir)))
    except GitMirrorError as e:
        _echo(f"Error: {e}", err=True)
        sys.exit(1)
    secs = timeout or DEFAULT_TIMEOUT

    # Build a minimal RepoConfig with no auth block — credentials come from
    # the ambient SSH agent or environment, which git uses by default.
    try:
        repo = RepoConfig(name=name, source=source, dest=dest, lfs=lfs)
    except ValidationError as e:
        _echo(f"Error: {e.errors()[0]['msg']}", err=True)
        sys.exit(1)

    with _interruptible("the same gitbit sync command"):
        try:
            git_ops.ensure_git_version()
            _prepare_data_dir(mirrors_dir)
            with run_lock(mirrors_dir):
                result = sync_repo(
                    repo,
                    mirrors_dir,
                    timeout=secs,
                    dry_run=dry_run,
                    allow_deletions=allow_deletions,
                    git_follow_redirects=git_follow_redirects,
                )
        except GitMirrorError as e:
            _echo(f"Error: {e}", err=True)
            sys.exit(1)

    if result.success:
        _echo(f"Success: {result.message}")
    else:
        _echo(f"Failed: {result.message}", err=True)
        sys.exit(1)


# ---------------------------------------------------------------------------
# GitLab migration: preflight / migrate / verify
# ---------------------------------------------------------------------------

_force_overwrite_option = click.option(
    "--force-overwrite",
    is_flag=True,
    default=False,
    help=(
        "Allow overwriting destination projects that already contain data, and "
        "export and import each selected project again from scratch (also after a "
        "completed import). Their existing data is DESTROYED."
    ),
)


def _load_migration(
    config_path: str, force_overwrite: bool
) -> tuple[MigrationConfig, MigrationContext]:
    """Load migrate.json and connect to both servers; exit 1 on any error."""
    try:
        cfg = load_migration_config(config_path)
        ctx = build_context(cfg, force_overwrite=force_overwrite, config_path=config_path)
        ctx.config_path = config_path  # for the exact commands in messages
        return cfg, ctx
    except GitMirrorError as e:
        _echo(f"Error: {e}", err=True)
        sys.exit(1)


def _check_work_dir(ctx: MigrationContext) -> None:
    """Check work_dir before preflight or verify read the journals in it; exit 1 if unsafe.

    The journals decide findings (what may be overwritten, whether a name
    mismatch is only a warning), so an existing work_dir is checked by
    migrate's rule (_prepare_data_dir): one others can write, or owned by
    someone else, is refused, never trusted. A missing one is not created
    (both commands are read-only), and then no journal is read at all, even
    one that appears later (ctx.read_journals): without a work_dir at the
    check there is nothing of gitbit's to trust.
    """
    if not os.path.lexists(ctx.work_dir):
        ctx.read_journals = False
        return
    try:
        _prepare_data_dir(ctx.work_dir)
    except GitMirrorError as e:
        _echo(f"Error: {e}", err=True)
        sys.exit(1)


def _project_names(values: tuple[str, ...]) -> tuple[str, ...]:
    """Accept 'group/sub/app' as well as the internal 'group__sub__app' name."""
    return tuple(v.strip("/").replace("/", "__") for v in values)


def _print_findings(findings: list[Finding]) -> int:
    """Print pre-flight findings grouped by scope; return the number of errors."""
    tags = {"error": "[error]", "warning": "[warn] ", "info": "[info] "}
    scope = None
    for f in findings:
        if f.scope != scope:
            scope = f.scope
            _echo(f"\n  {scope}")
        _echo(f"    {tags[f.level]}  {f.message}")
    errors = sum(1 for f in findings if f.level == "error")
    warnings = sum(1 for f in findings if f.level == "warning")
    _echo(f"\n  {errors} error(s), {warnings} warning(s)")
    return errors


def _preflight_or_exit(
    ctx: MigrationContext, projects: list[MigrationProject], parallel: int | None
) -> None:
    """Run preflight, print the findings, and exit 1 if any error was found.

    `parallel`: projects checked at once (--parallel); None: the config's parallel.
    """
    try:
        findings = run_preflight(ctx, projects, parallel=parallel)
    except GitMirrorError as e:
        _echo(f"Error: pre-flight could not complete: {e}", err=True)
        sys.exit(1)
    if _print_findings(findings):
        _echo("Pre-flight found blocking errors; nothing was changed.", err=True)
        sys.exit(1)


@main.command("preflight")
@_config_option
@_preflight_parallel_option
@_verbose_option
@_only_option
@_exclude_option
@_force_overwrite_option
def preflight_cmd(
    config_path: str,
    parallel: int | None,
    verbose: bool,
    only: tuple[str, ...],
    exclude: tuple[str, ...],
    force_overwrite: bool,
) -> None:
    """Check a GitLab migration without changing anything.

    \b
    Verifies server versions and export/import compatibility, admin tokens,
    export/import settings, local git and git-lfs, disk space, each source
    project and destination path, LFS usage, data GitLab does not export,
    and members whose contributions will not map to the same user.
    Projects are checked concurrently (--parallel, default: the config's
    parallel). Exits 1 if anything would block 'gitbit migrate'.
    """
    _setup_logging(verbose, "preflight")
    cfg, ctx = _load_migration(config_path, force_overwrite)
    _check_work_dir(ctx)
    selected = _select_repos(cfg.projects, _project_names(only), _project_names(exclude), False, {})
    if selected is None:
        sys.exit(1)
    _echo(f"Pre-flight for {len(selected)} project(s) from {config_path}")
    with _interruptible(f"gitbit preflight -c {shlex.quote(config_path)}"):
        _preflight_or_exit(ctx, selected, parallel)
    _echo("Pre-flight passed.")


@main.command("migrate")
@_config_option
@_dry_run_option
@_migrate_parallel_option
@_verbose_option
@_only_option
@_exclude_option
@_fail_fast_option
@_retry_failed_option
@_force_overwrite_option
@click.option("--yes", "-y", is_flag=True, default=False, help="Do not ask for confirmation.")
def migrate_cmd(
    config_path: str,
    dry_run: bool,
    parallel: int | None,
    verbose: bool,
    only: tuple[str, ...],
    exclude: tuple[str, ...],
    fail_fast: bool,
    retry_failed: bool,
    force_overwrite: bool,
    yes: bool,
) -> None:
    """Migrate GitLab projects with all their data to another GitLab.

    \b
    Runs pre-flight first and stops on any error. Then, per project:
      export -> download + integrity check -> import
      -> git parity sync (repo + wiki, LFS) -> verify -> freeze check.
    The source must be frozen (no pushes or edits) while this runs.
    """
    _setup_logging(verbose, "migrate")
    cfg, ctx = _load_migration(config_path, force_overwrite)
    work_dir = cfg.global_config.work_dir
    resume = f"gitbit migrate -c {shlex.quote(config_path)} --retry-failed"
    with _interruptible(resume, "" if dry_run else _SAVED):  # a dry run saves nothing
        try:
            _prepare_data_dir(work_dir)
            ctx.read_journals = True  # work_dir now exists and is checked (see _check_work_dir)
            with run_lock(work_dir):
                path = state_path(work_dir)  # '<work_dir>/.gitbit-state.json'
                state = load_state(path)
                selected = _select_repos(
                    cfg.projects,
                    _project_names(only),
                    _project_names(exclude),
                    retry_failed,
                    state,
                )
                if selected is None:
                    sys.exit(1)
                if not selected:
                    sys.exit(0)
                _preflight_or_exit(ctx, selected, parallel)
                if not dry_run and not yes:
                    with cancel.default_sigint():  # Ctrl-C at the prompt aborts
                        click.confirm(
                            f"\nMigrate {len(selected)} project(s) from "
                            f"{cfg.gitlab.source.url} to {cfg.gitlab.dest.url}? Destination "
                            "projects at the same paths are overwritten, and the source must "
                            "be frozen",
                            abort=True,
                        )
                cancel.check()  # e.g. SIGTERM / SIGHUP while the prompt was shown
                saved: list[RepoResult] = []
                results = run_parallel(
                    migrate_project,
                    selected,
                    cfg.global_config.mirrors_dir,
                    workers=parallel or cfg.global_config.parallel,
                    timeout=cfg.global_config.timeout,
                    dry_run=dry_run,
                    fail_fast=fail_fast,
                    extra_kwargs={"ctx": ctx},
                    on_result=None if dry_run else _saving_each("migrate", saved, state, path),
                )
                print_summary(results)
                if not dry_run:
                    _save_results(results[len(saved) :], "migrate", state, path)  # never started
        except GitMirrorError as e:
            _echo(f"Error: {e}", err=True)
            sys.exit(1)
        if not dry_run:
            _echo(f"Reports, journals and export archives: {work_dir}")
    if any(not r.success for r in results):
        if not dry_run:
            _echo(
                "Re-run the failed or interrupted projects with: "
                f"gitbit migrate -c {shlex.quote(config_path)} --retry-failed "
                "(each project's message above says what that run will do)"
            )
        sys.exit(1)


@main.command("verify")
@_config_option
@_verbose_option
@_only_option
@_exclude_option
@click.option(
    "--report",
    "report_path",
    default=None,
    metavar="FILE",
    help="Write the JSON report here (default: <work_dir>/reports/verify-<time>.json).",
)
def verify_cmd(
    config_path: str,
    verbose: bool,
    only: tuple[str, ...],
    exclude: tuple[str, ...],
    report_path: str | None,
) -> None:
    """Verify migrated projects SHA by SHA and by GitLab data counts.

    \b
    Read-only. Compares source and destination branches, tags and all other
    refs (repo and wiki), default branch, name, description, issue / merge
    request / release / snippet / wiki page counts, labels and milestones,
    and runs git fsck on local mirrors. Exits 1 on any mismatch.
    """
    _setup_logging(verbose, "verify")
    cfg, ctx = _load_migration(config_path, False)
    _check_work_dir(ctx)
    selected = _select_repos(cfg.projects, _project_names(only), _project_names(exclude), False, {})
    if selected is None:
        sys.exit(1)
    reports: list[VerifyReport] = []
    resume = f"gitbit verify -c {shlex.quote(config_path)}"
    with _interruptible(resume, "The report covers the projects verified so far."):
        for project in selected:
            if cancel.requested():
                break
            try:
                report = verify_project(ctx, project)
            except OperationCancelled:
                break  # this project and the rest stay "unverified"
            except GitMirrorError as e:
                report = VerifyReport(project.name, project.source_path, project.target_path)
                report.checks.append(Check("verify", False, str(e)))
            if cancel.requested():
                # Interrupted while verifying it: a check may have recorded the
                # interruption as a failure; the project counts as unverified.
                break
            reports.append(report)
            tag = "OK  " if report.ok else "FAIL"
            _echo(f"  [{tag}] {project.source_path} -> {project.target_path}: {report.summary()}")
        try:
            path = report_path or os.path.join(
                ctx.subdir("reports"), f"verify-{datetime.now().strftime('%Y%m%dT%H%M%S')}.json"
            )
            done = {r.project for r in reports}
            write_report(
                reports,
                path,
                interrupted=cancel.requested(),
                unverified=[p.source_path for p in selected if p.name not in done],
            )
        except GitMirrorError as e:
            _echo(f"Error: cannot write the report: {e}", err=True)
            sys.exit(1)
        _echo(f"\nReport: {path}")
    if not all(r.ok for r in reports):
        sys.exit(1)


# ---------------------------------------------------------------------------
# validate
# ---------------------------------------------------------------------------


@main.command("validate")
@_config_option
@_verbose_option
def validate_cmd(config_path: str, verbose: bool) -> None:
    """Check the configuration file without making any network connections.

    \b
    Verifies:
      - Valid JSON syntax and schema
      - No duplicate repository names
      - HTTPS token environment variables are set and non-empty
      - SSH private key files exist on disk
      - mirrors_dir accessibility (warning if absent)

    Exits 0 if no errors are found (warnings do not affect the exit code).
    """
    _setup_logging(verbose, "validate")
    try:
        cfg = load_config(config_path)
    except GitMirrorError as e:
        _echo(f"Error: {e}", err=True)
        sys.exit(1)

    # Collect all semantic issues; separate into errors and warnings for display.
    issues = validate_config(cfg)
    errors = [i for i in issues if i.severity == "error"]
    warnings = [i for i in issues if i.severity == "warning"]

    _echo(f"Validating {config_path}")
    _echo(
        f"  {len(cfg.repos)} repo(s) defined  |  " f"mirrors_dir: {cfg.global_config.mirrors_dir}"
    )
    _echo()

    if not issues:
        _echo("  All checks passed.")
    else:
        # Print every issue with a severity tag and the dotted field path so the
        # user knows exactly what to fix and where to find it in the config file.
        for issue in issues:
            tag = "[error]" if issue.severity == "error" else "[warn] "
            scope = f"{issue.repo} > {issue.field}" if issue.repo else issue.field
            _echo(f"  {tag}  {scope}: {issue.message}")

    _echo()
    _echo(f"  {len(errors)} error(s), {len(warnings)} warning(s)")

    # Only errors cause a non-zero exit. Warnings are informational and should
    # not block automated pipelines that run validate as a pre-flight step.
    if errors:
        sys.exit(1)


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def _format_age(ts: float) -> str:
    """Convert a Unix timestamp to a human-readable relative age string.

    Used in the status table to show when each mirror was last updated.
    Rounds down to the nearest whole unit for brevity.

    Args:
        ts: Unix timestamp (float) to measure age from now.

    Returns:
        A short string like '42s ago', '15m ago', '3h ago', or '2d ago'.
    """
    delta = int(time.time() - ts)
    if delta < 60:
        return f"{delta}s ago"
    if delta < 3600:
        return f"{delta // 60}m ago"
    if delta < 86400:
        return f"{delta // 3600}h ago"
    return f"{delta // 86400}d ago"


@main.command("status")
@_config_option
@_verbose_option
def status_cmd(config_path: str, verbose: bool) -> None:
    """Show local mirror status for all configured repositories.

    \b
    Displays for each repository:
      - Whether the local mirror directory exists
      - Total mirror size on disk
      - Time since the mirror was last modified
      - Time since the last successful or failed sync (from state file)
      - Last sync status: success, failed, or — (never synced)

    No network connections are made.
    """
    _setup_logging(verbose, "status")
    try:
        cfg = load_config(config_path)
    except GitMirrorError as e:
        _echo(f"Error: {e}", err=True)
        sys.exit(1)

    # The results of this mirrors_dir's runs, for the LAST SYNC / STATUS columns.
    state = load_state(state_path(cfg.global_config.mirrors_dir))
    repo_state = state.get("repos", {})

    # Collect status for every repo by walking their local mirror directories.
    statuses = [get_repo_status(r, cfg.global_config.mirrors_dir) for r in cfg.repos]
    present = sum(1 for s in statuses if s.present)

    _echo(f"Mirror status  —  {config_path}")
    _echo(f"Mirrors directory: {cfg.global_config.mirrors_dir}")
    _echo()

    if not statuses:
        _echo("  No repositories defined.")
        return

    # Compute column width dynamically based on the longest repo name so the
    # table stays aligned regardless of name length.
    name_w = max(len(s.name) for s in statuses) + 2

    _echo(
        f"  {'NAME':<{name_w}}  {'MIRROR':<9}  {'SIZE':<11}  {'LAST MODIFIED':<22}"
        f"  {'LAST SYNC':<12}  STATUS"
    )
    _echo(f"  {'-' * name_w}  {'-' * 9}  {'-' * 11}  {'-' * 22}  {'-' * 12}  {'-' * 7}")

    for s in statuses:
        # Pull sync metadata from the state file (may be absent for unseen repos).
        entry = repo_state.get(s.name, {})
        last_sync = _format_sync_age(entry.get("last_sync_at"))
        sync_status = entry.get("last_sync_status", "—") if entry else "—"

        if s.present:
            size = size_text(s.size_mb * 10**6)
            # last_modified is None only for empty directories; normally it is set.
            modified = _format_age(s.last_modified) if s.last_modified else "—"
            _echo(
                f"  {s.name:<{name_w}}  {'present':<9}  {size:<11}  {modified:<22}"
                f"  {last_sync:<12}  {sync_status}"
            )
        else:
            _echo(
                f"  {s.name:<{name_w}}  {'missing':<9}  {'—':<11}  {'—':<22}"
                f"  {last_sync:<12}  {sync_status}"
            )

    _echo()
    pending = len(statuses) - present
    _echo(f"  {len(statuses)} repo(s)  —  {present} mirrored, {pending} pending")


# ---------------------------------------------------------------------------
# Log viewer helpers
# ---------------------------------------------------------------------------


def _log_files() -> list[Path]:
    """Return all gitbit log files ordered from oldest to newest."""
    files: list[Path] = []
    for i in range(_LOG_BACKUP_COUNT, 0, -1):
        p = _LOG_FILE.parent / f"{_LOG_FILE.name}.{i}"
        if p.exists():
            files.append(p)
    if _LOG_FILE.exists():
        files.append(_LOG_FILE)
    return files


def _parse_since(value: str) -> datetime:
    """Parse a --since expression into an absolute datetime cutoff.

    Accepts relative durations (30m, 2h, 7d) and absolute timestamps
    (2026-05-08, 2026-05-08T10:30:00).
    """
    m = re.fullmatch(r"(\d+)([hmd])", value.strip())
    if m:
        n, unit = int(m.group(1)), m.group(2)
        delta = {"h": timedelta(hours=n), "m": timedelta(minutes=n), "d": timedelta(days=n)}[unit]
        return datetime.now() - delta
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(value.strip(), fmt)
        except ValueError:
            continue
    raise ValueError(
        f"Cannot parse '{value}'. " "Use: 30m, 2h, 7d, 2026-05-08, or 2026-05-08T10:30:00"
    )


def _read_log_lines(since_dt: datetime | None) -> list[str]:
    """Read log lines from all log files, optionally skipping entries before since_dt.

    A line that does not start an entry (_LOG_LINE_RE) continues the entry
    before it and is skipped with it.
    """
    lines: list[str] = []
    for log_file in _log_files():
        skipping = False  # a record never spans two files (rotation is per record)
        try:
            with log_file.open(encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    line = raw.rstrip("\n")
                    if not line:
                        continue
                    if since_dt is not None:
                        match = _LOG_LINE_RE.match(line)
                        if match:
                            try:
                                ts = datetime.strptime(match.group("ts"), "%Y-%m-%dT%H:%M:%S")
                                skipping = ts < since_dt
                            except ValueError:
                                skipping = False
                        if skipping:
                            continue
                    lines.append(line)
        except OSError:
            pass
    return lines


def _log_entries(lines: list[str]) -> list[list[str]]:
    """Group log lines into entries: a line in the entry format (_LOG_LINE_RE)
    starts one, and every other line continues the entry before it. The log
    writes an entry's further lines indented (redact.one_entry), so text from a
    server cannot pass for an entry of its own. Lines before the first entry
    belong to none and are left out."""
    entries: list[list[str]] = []
    for line in lines:
        if _LOG_LINE_RE.match(line):
            entries.append([line])
        elif entries:
            entries[-1].append(line)
    return entries


def _matches_filters(
    line: str,
    min_level_int: int,
    cmd_filter: str | None,
    repo_filter: str | None,
) -> bool:
    """Return True if the log line passes all active filters."""
    match = _LOG_LINE_RE.match(line)
    if not match:
        return False
    if _LEVEL_VALUES.get(match.group("level").upper(), 0) < min_level_int:
        return False
    if cmd_filter and match.group("command").lower() != cmd_filter.lower():
        return False
    if repo_filter and f"[{repo_filter}]" not in match.group("message"):
        return False
    return True


# ---------------------------------------------------------------------------
# logs
# ---------------------------------------------------------------------------


@main.command("logs")
@click.option(
    "-n",
    "--tail",
    default=100,
    type=int,
    metavar="N",
    show_default=True,
    help="Show the last N entries. Use 0 to show all entries.",
)
@click.option(
    "--level",
    "min_level",
    type=click.Choice(["DEBUG", "INFO", "WARNING", "ERROR"], case_sensitive=False),
    default=None,
    help="Show only entries at or above this log level.",
)
@click.option(
    "--command",
    "cmd_filter",
    # Every command that writes log lines, under the name it logs with (_setup_logging).
    type=click.Choice(
        [
            "sync-all",
            "import-all",
            "export-all",
            "sync",
            "validate",
            "status",
            "preflight",
            "migrate",
            "verify",
        ],
        case_sensitive=False,
    ),
    default=None,
    help="Show only entries produced by this command.",
)
@click.option(
    "--repo",
    "repo_filter",
    default=None,
    metavar="NAME",
    help="Show only entries that mention this repository name.",
)
@click.option(
    "--since",
    "since_str",
    default=None,
    metavar="EXPR",
    help=(
        "Show entries from this point forward. "
        "Accepts: 30m, 2h, 7d, 2026-05-08, 2026-05-08T10:30:00"
    ),
)
@click.option(
    "-f",
    "--follow",
    is_flag=True,
    default=False,
    help="Stream new log entries as they are written (Ctrl-C to stop).",
)
def logs_cmd(
    tail: int,
    min_level: str | None,
    cmd_filter: str | None,
    repo_filter: str | None,
    since_str: str | None,
    follow: bool,
) -> None:
    """View and filter the persistent gitbit activity log.

    \b
    Reads ~/.gitbit/logs/gitbit.log and all rotated backups.
    Every command except logs itself records its runs there automatically.

    \b
    Examples:
      gitbit logs                                    Last 100 entries
      gitbit logs -n 50                              Last 50 entries
      gitbit logs --level ERROR                      Errors only
      gitbit logs --level WARNING                    Warnings and errors
      gitbit logs --command sync-all                 sync-all activity only
      gitbit logs --repo "Test Project"              One repo's activity
      gitbit logs --since 1h                         Last hour
      gitbit logs --since 2026-05-08                 From a specific date
      gitbit logs --command sync-all --level ERROR   Errors from sync-all
      gitbit logs -f                                 Follow live (Ctrl-C to stop)
    """
    if not _log_files():
        _echo("No log file found. Run a gitbit command first to generate logs.")
        return

    since_dt: datetime | None = None
    if since_str:
        try:
            since_dt = _parse_since(since_str)
        except ValueError as e:
            _echo(f"Error: {e}", err=True)
            sys.exit(1)

    min_level_int = _LEVEL_VALUES.get((min_level or "").upper(), 0)

    def passes(line: str) -> bool:
        return _matches_filters(line, min_level_int, cmd_filter, repo_filter)

    # Filters apply to an entry's first line; its other lines go with it.
    filtered = [entry for entry in _log_entries(_read_log_lines(since_dt)) if passes(entry[0])]

    if follow:
        for entry in filtered:
            for line in entry:
                _echo(line)
        # Tail the live log file for new entries.
        try:
            with _LOG_FILE.open(encoding="utf-8", errors="replace") as fh:
                fh.seek(0, 2)  # jump to end of file
                showing = False  # whether the current entry passed the filters
                while True:
                    raw = fh.readline()
                    if raw:
                        line = raw.rstrip("\n")
                        if _LOG_LINE_RE.match(line):
                            showing = passes(line)
                        if line and showing:
                            _echo(line)
                            sys.stdout.flush()
                    else:
                        time.sleep(0.3)
        except KeyboardInterrupt:
            pass
        return

    if tail > 0:
        filtered = filtered[-tail:]

    if not filtered:
        _echo("No log entries match the given filters.")
        return

    for entry in filtered:
        for line in entry:
            _echo(line)
