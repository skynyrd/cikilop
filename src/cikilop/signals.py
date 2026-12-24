"""Ctrl-C and SIGTERM raise KeyboardInterrupt in code of the user. Elsewhere they are remembered.

KeyboardInterrupt can come between any two steps of Python code. In the connection pool of PyMongo
that can leave a lock locked for good, and the next call, even close(), then waits forever.
"""

import os
import signal
import sys
from collections.abc import Callable
from types import FrameType
from typing import TypeVar

T = TypeVar("T")

_handled: list[signal.Signals] = []
_arrived: list[int] = []
_exit_code: int | None = None  # as soon as the run is over


class RememberedInterrupt(KeyboardInterrupt):
    """A signal came before the code of the user was started."""


def take_over() -> None:
    """Handle the signals from now on, until the process ends."""
    global _exit_code
    _exit_code = None
    _arrived.clear()
    # Python as PID 1 of a container ignores SIGTERM, everywhere else it would die without cleaning
    # up. Handling it makes `docker stop` and a cancelled CI job behave like Ctrl-C.
    _handled[:] = [signal.SIGTERM]
    # A shell ignores SIGINT for a process that it starts in the background. It stays like that.
    if signal.getsignal(signal.SIGINT) is not signal.SIG_IGN:
        _handled.append(signal.SIGINT)
    hold_back()
    if sys.platform != "win32":
        os.fork = _fork


def hold_back() -> None:
    """From now on the signals are only remembered."""
    for number in _handled:
        signal.signal(number, _remember)


def stop_if_interrupted() -> None:
    if _arrived:
        raise RememberedInterrupt


def interruptible(function: Callable[[T], object], argument: T) -> None:
    """Call it and let every signal raise until it has returned. After that nothing is raised."""
    returned: list[object] = []

    def call(shields: int) -> None:
        nonlocal returned
        try:
            if shields:
                call(shields - 1)
                return
            for number in _handled:
                # asyncio.run() only takes care of SIGINT if it finds exactly this function.
                signal.signal(number, signal.default_int_handler)
            stop_if_interrupted()
            # In one statement, so that no signal can come between the return and the note of it.
            returned = [function(argument)]
        except BaseException as error:
            if returned:
                _arrived.append(signal.SIGINT)
            elif was_interrupted(error) and not isinstance(error, KeyboardInterrupt):
                raise KeyboardInterrupt from error
            else:
                raise
        finally:
            hold_back()

    # Until hold_back() is through, a second signal can raise as well, even in the lines above that
    # deal with the first one. They do come in twos, e.g. from `timeout`. Then the next `try` helps.
    call(shields=2)


def was_interrupted(error: BaseException | None) -> bool:
    """Also if another error replaced the interrupt on its way out, as it happens in PyMongo."""
    seen: set[int] = set()  # `raise error from error` is legal.
    while error is not None and id(error) not in seen:
        if isinstance(error, KeyboardInterrupt):
            return True
        seen.add(id(error))
        error = error.__cause__ if error.__suppress_context__ else error.__context__
    return False


def exit_at_once(code: int) -> None:
    """The run is over: a signal, also a remembered one, ends the process with this code.

    Without a signal Python waits for the threads that a script has left.
    """
    global _exit_code
    _exit_code = code
    if _arrived:
        os._exit(code)


def _remember(number: int, frame: FrameType | None) -> None:
    if _exit_code is not None:
        os._exit(_exit_code)  # The default action does not end PID 1 of a container.
    _arrived.append(number)


if sys.platform != "win32":
    _original_fork = os.fork

    def _fork() -> int:
        """os.fork() with a child like that of any other program, e.g. for multiprocessing.

        Pool ends its workers with SIGTERM. os.register_at_fork() would be no help, because Python
        drops the interrupt that a signal raises in one of its hooks.
        """
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, ())
        pid = 0
        try:
            # What comes for the child has to wait until it has let go of our handlers.
            signal.pthread_sigmask(signal.SIG_BLOCK, _handled)
            pid = _original_fork()
            if pid == 0:
                handlers = (_remember, signal.default_int_handler)
                ours = [number for number in _handled if signal.getsignal(number) in handlers]
                if signal.SIGTERM in ours:
                    signal.signal(signal.SIGTERM, signal.SIG_DFL)
                if signal.SIGINT in ours:
                    # This discards a Ctrl-C that is waiting. It would be raised here, and the child
                    # would leave the script, report the interrupt and release the lock.
                    signal.signal(signal.SIGINT, signal.SIG_IGN)
                    signal.pthread_sigmask(signal.SIG_SETMASK, mask)
                    signal.signal(signal.SIGINT, signal.default_int_handler)
            return pid
        finally:
            try:
                signal.pthread_sigmask(signal.SIG_SETMASK, mask)
            except BaseException:
                if pid:
                    # The caller gets the interrupt instead of the pid, so nobody else can end it.
                    os.kill(pid, signal.SIGTERM)
                raise
