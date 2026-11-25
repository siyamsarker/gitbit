"""
Interruption (Ctrl-C, SIGTERM, terminal hangup) for gitbit commands that run git.

Every command that runs git (sync, sync-all, import-all, export-all,
preflight, migrate, verify) calls install_handlers() in the main thread and
keeps the handlers until its results and state are saved. SIGINT, SIGTERM,
SIGHUP (terminal or ssh session closed) and SIGQUIT then do not kill gitbit
on the spot or raise KeyboardInterrupt; the handler only sets a flag and
signals children (nothing else is safe there: no logging, no locks that
normal code may hold, no threads):

  - the first signal sets a process-wide event: run_parallel() starts no
    further repository or project, migration steps stop at the next stage
    boundary or poll (check(), sleep()), export downloads and archive
    uploads at the next chunk, and git commands not yet started are refused;
  - every running git / git-lfs child gets SIGTERM to its whole process
    group. Each child runs in its own session (spawn():
    start_new_session=True), so the terminal's signals never reach it
    directly; gitbit stops it. A watcher thread (started by
    install_handlers) logs the interruption and, after GRACE_SECONDS,
    SIGKILLs the process group of every child signalled — even when the
    group's leader (git) exited and only a grandchild is left. A git command
    stopped this way raises OperationCancelled (never retried), and its
    group is SIGKILLed once git has exited, so no grandchild survives;
  - a second signal SIGKILLs the children's groups at once.

The command then records a result for every finished repository or project
and an 'interrupted' one for those in flight or never started, saves the
state, and exits with 128 + the signal number: 130 (SIGINT), 143 (SIGTERM),
129 (SIGHUP), 131 (SIGQUIT). At interpreter exit any child still tracked
is SIGKILLed (atexit). SIGKILL to gitbit itself cannot be handled: its git
children then run on until they finish or hit their own timeout.
"""

from __future__ import annotations

import atexit
import contextlib
import logging
import os
import signal
import subprocess  # nosec B404 # git children are started here; see git_ops._run_command()
import threading
from typing import Any, Callable, Iterator, Optional

from .exceptions import OperationCancelled

logger = logging.getLogger(__name__)

# Seconds a child has to exit after SIGTERM before its group gets SIGKILL.
GRACE_SECONDS = 5.0

# The signals install_handlers() routes to the interruption.
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)

_event = threading.Event()
_lock = threading.RLock()  # re-entrant: the handler runs in the main thread
_children: set[subprocess.Popen[Any]] = set()
_signalled: list[subprocess.Popen[Any]] = []  # children signalled by the first request
_signal: list[Optional[int]] = [None]
_timers: list[threading.Timer] = []  # pending SIGKILLs of request(), cancelled by reset()


def requested() -> bool:
    """True once an interruption was requested."""
    return _event.is_set()


def signal_name() -> str:
    """'SIGINT', 'SIGTERM', ... (or 'interrupt' when requested without a signal)."""
    number = _signal[0]
    return signal.Signals(number).name if number else "interrupt"


def exit_code() -> int:
    """128 + the signal number: 130 SIGINT (the default), 143 SIGTERM, 129 SIGHUP, 131 SIGQUIT."""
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
        _signalled.clear()
        for timer in _timers:
            timer.cancel()
        _timers.clear()


def _signal_group(process: subprocess.Popen[Any], sig: int) -> None:
    """Send sig to the process group of a child started by spawn()."""
    try:
        os.killpg(process.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass  # the whole group is gone


def _kill_survivors(signalled: list[subprocess.Popen[Any]]) -> None:
    """SIGKILL the process groups of the children signalled by the first request.

    The whole group, whether or not its leader (git) is still running: a
    grandchild that ignores SIGTERM is killed too. Only these groups: a child
    started later (e.g. after reset()) is never touched.
    """
    for process in signalled:
        if process.poll() is None:
            logger.warning("git process %s did not stop after SIGTERM; killing it", process.pid)
        _signal_group(process, signal.SIGKILL)


def _trigger(signum: Optional[int]) -> bool:
    """Set the event and signal the children; True for the first request.

    Safe in a signal handler: only flags, a re-entrant lock and kill(2).
    The first request sends SIGTERM to each child's group, a later one SIGKILL.
    """
    with _lock:
        first = not _event.is_set()
        if first:
            _signal[0] = signum
            _event.set()
            _signalled[:] = list(_children)
        children = list(_children)
    for process in children:
        _signal_group(process, signal.SIGTERM if first else signal.SIGKILL)
    return first


def request(signum: Optional[int] = None) -> None:
    """Interrupt the run (see the module docstring): for normal code and tests.

    The first request SIGTERMs every child's group and SIGKILLs them after
    GRACE_SECONDS; a second one SIGKILLs them at once.
    """
    if _trigger(signum) and _signalled:
        timer = threading.Timer(GRACE_SECONDS, _kill_survivors, args=(list(_signalled),))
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
    """SIGKILL a child's whole process group (timeouts, errors, interruption)."""
    _signal_group(process, signal.SIGKILL)


def _kill_all_children() -> None:
    """atexit: SIGKILL every child still tracked (gitbit is exiting)."""
    with _lock:
        children = list(_children)
    for process in children:
        _signal_group(process, signal.SIGKILL)


atexit.register(_kill_all_children)


def _handler(signum: int, frame: Any) -> None:
    """The signal handler: flags and kill(2) only (see _trigger)."""
    _trigger(signum)


def _watch(stop: threading.Event) -> None:
    """Thread of install_handlers(): report the interruption, then escalate."""
    while not stop.is_set():
        if _event.wait(0.05):
            logger.warning(
                "%s received: stopping. No new work starts; running git commands are "
                "stopped; the results so far are saved. Send it again to kill git at once.",
                signal_name(),
            )
            with _lock:
                signalled = list(_signalled)
            if signalled and not stop.wait(GRACE_SECONDS):
                _kill_survivors(signalled)
            return


def install_handlers() -> Callable[[], None]:
    """Route SIGINT, SIGTERM, SIGHUP and SIGQUIT to the interruption (main thread only).

    Returns a function that restores the previous handlers. A pending
    escalation still SIGKILLs the children it signalled, so call it only
    once the command's results are saved.
    """
    stop = threading.Event()
    watcher = threading.Thread(target=_watch, args=(stop,), name="gitbit-cancel", daemon=True)
    watcher.start()
    previous = {sig: signal.signal(sig, _handler) for sig in SIGNALS}

    def restore() -> None:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        if not _event.is_set():
            stop.set()  # nothing to escalate; otherwise let the watcher finish its job

    return restore


@contextlib.contextmanager
def default_sigint() -> Iterator[None]:
    """Let Ctrl-C raise KeyboardInterrupt for a while (an interactive prompt)."""
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)
