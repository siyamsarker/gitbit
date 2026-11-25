"""
Interruption (Ctrl-C / SIGTERM) for long-running gitbit commands.

`gitbit migrate`, `sync-all`, `import-all` and `export-all` call
install_handlers() in the main thread just before their worker threads
start. A SIGINT or SIGTERM then does not raise KeyboardInterrupt (which
left queued work running and saved no state) but calls request():

  - a process-wide event is set: run_parallel() starts no further repository
    or project, migration steps stop at the next stage boundary or poll
    (check(), sleep()), and export downloads and archive uploads stop at
    the next chunk;
  - every running git / git-lfs child is stopped: each is started in its
    own session (spawn(): start_new_session=True, so the terminal's Ctrl-C
    does not reach it directly), and its whole process group gets SIGTERM,
    then SIGKILL after GRACE_SECONDS if it is still alive. No orphaned
    process (git-remote-https, upload-pack, ...) is left behind;
  - a git command that was stopped this way, or that would start after the
    request, raises OperationCancelled (never retried).

The command then records a result for every finished repository or project
and an 'interrupted' one for those in flight or never started, saves the
state, and exits with 128 + the signal number: 130 for SIGINT, 143 for
SIGTERM. A second signal SIGKILLs the remaining children at once.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess  # nosec B404 # git children are started here; see git_ops._run_command()
import threading
from typing import Any, Callable, Optional

from .exceptions import OperationCancelled

logger = logging.getLogger(__name__)

# Seconds a child has to exit after SIGTERM before it gets SIGKILL.
GRACE_SECONDS = 5.0

_event = threading.Event()
_lock = threading.RLock()  # re-entrant: the handler runs in the main thread
_children: set[subprocess.Popen[Any]] = set()
_signal: list[Optional[int]] = [None]
_timers: list[threading.Timer] = []  # pending SIGKILLs, cancelled by reset()


def requested() -> bool:
    """True once an interruption was requested."""
    return _event.is_set()


def signal_name() -> str:
    """'SIGINT' / 'SIGTERM' (or 'interrupt' when requested without a signal)."""
    number = _signal[0]
    return signal.Signals(number).name if number else "interrupt"


def exit_code() -> int:
    """128 + the signal number: 130 for SIGINT (the default), 143 for SIGTERM."""
    return 128 + (_signal[0] or signal.SIGINT)


def check(where: str = "") -> None:
    """Raise OperationCancelled if an interruption was requested."""
    if _event.is_set():
        raise OperationCancelled(f"interrupted ({signal_name()}){' ' + where if where else ''}")


def sleep(seconds: float) -> None:
    """Sleep, but raise OperationCancelled as soon as an interruption is requested."""
    if _event.wait(seconds):
        check()


def reset() -> None:
    """Forget an earlier request (each command starts clean; tests)."""
    with _lock:
        _event.clear()
        _signal[0] = None
        for timer in _timers:
            timer.cancel()
        _timers.clear()


def _signal_group(process: subprocess.Popen[Any], sig: int) -> None:
    """Send sig to the process group of a child started by spawn()."""
    try:
        os.killpg(process.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass  # already gone (and possibly reaped)


def _kill_survivors(signalled: list[subprocess.Popen[Any]]) -> None:
    """SIGKILL those of the children signalled by request() that are still running.

    Only those: a child started later (e.g. after reset()) is never touched.
    """
    alive = [p for p in signalled if p.poll() is None]
    for process in alive:
        logger.warning("git process %s did not stop after SIGTERM; killing it", process.pid)
        _signal_group(process, signal.SIGKILL)


def request(signum: Optional[int] = None) -> None:
    """Interrupt the run: set the event and stop every git child (see the module docstring).

    A second request kills the remaining children at once.
    """
    with _lock:
        again = _event.is_set()
        if not again:
            _signal[0] = signum
            _event.set()
        children = list(_children)
    if again:
        for process in children:
            _signal_group(process, signal.SIGKILL)
        return
    for process in children:
        _signal_group(process, signal.SIGTERM)
    if children:
        timer = threading.Timer(GRACE_SECONDS, _kill_survivors, args=(children,))
        timer.daemon = True
        with _lock:
            _timers.append(timer)
        timer.start()


def spawn(cmd: list[str], **kwargs: Any) -> subprocess.Popen[Any]:
    """Start a child in its own session and track it until release().

    Raises:
        OperationCancelled: If an interruption was already requested (nothing
                            is started).
    """
    with _lock:
        check()
        process = subprocess.Popen(  # nosec B603 # argv list from git_ops, never a shell
            cmd, start_new_session=True, **kwargs
        )
        _children.add(process)
        return process


def release(process: subprocess.Popen[Any]) -> None:
    """Stop tracking a child that has exited."""
    with _lock:
        _children.discard(process)


def kill_group(process: subprocess.Popen[Any]) -> None:
    """SIGKILL a child's whole process group (timeouts, errors)."""
    _signal_group(process, signal.SIGKILL)


def _handler(signum: int, frame: Any) -> None:
    first = not _event.is_set()
    request(signum)
    if first:
        logger.warning(
            "%s received: stopping. No new project starts; running git commands are stopped; "
            "the results so far are saved. Press Ctrl-C again to kill git at once.",
            signal.Signals(signum).name,
        )


def install_handlers() -> Callable[[], None]:
    """Route SIGINT and SIGTERM to request() (main thread only); return a restorer."""
    previous = {sig: signal.signal(sig, _handler) for sig in (signal.SIGINT, signal.SIGTERM)}

    def restore() -> None:
        for sig, handler in previous.items():
            signal.signal(sig, handler)

    return restore
