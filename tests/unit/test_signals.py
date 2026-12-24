import os
import signal
import sys
from collections.abc import Callable
from types import CodeType

import pytest

from cikilop import signals

BOTH = [signal.SIGINT, signal.SIGTERM]


@pytest.fixture(autouse=True)
def taken_over() -> None:
    signals.take_over()


@pytest.mark.parametrize("number", BOTH)
def test_a_signal_is_only_remembered(number: signal.Signals) -> None:
    signals.stop_if_interrupted()
    signal.raise_signal(number)
    with pytest.raises(KeyboardInterrupt):
        signals.stop_if_interrupted()


@pytest.mark.parametrize("number", BOTH)
def test_every_signal_raises_in_code_of_the_user(number: signal.Signals) -> None:
    raised = []

    def script(client: object) -> None:
        for attempt in (1, 2):
            with pytest.raises(KeyboardInterrupt):
                signal.raise_signal(number)
            raised.append(attempt)

    signals.interruptible(script, None)
    assert raised == [1, 2]
    signal.raise_signal(number)


def test_a_remembered_signal_raises_before_the_call() -> None:
    signal.raise_signal(signal.SIGTERM)
    with pytest.raises(KeyboardInterrupt):
        signals.interruptible(lambda client: pytest.fail("called"), None)


def test_a_handler_of_a_script_ends_with_the_script() -> None:
    signals.interruptible(lambda client: signal.signal(signal.SIGTERM, signal.SIG_IGN), None)
    signal.raise_signal(signal.SIGTERM)
    with pytest.raises(KeyboardInterrupt):
        signals.stop_if_interrupted()


def test_an_ignored_sigint_stays_ignored() -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signals.take_over()
    signals.interruptible(signal.raise_signal, signal.SIGINT)
    signal.raise_signal(signal.SIGINT)
    signals.stop_if_interrupted()
    assert signal.getsignal(signal.SIGINT) is signal.SIG_IGN
    with pytest.raises(KeyboardInterrupt):
        signals.interruptible(signal.raise_signal, signal.SIGTERM)


@pytest.fixture
def killed(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    """What os.kill() is called with, instead of doing it."""
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "kill", lambda pid, number: killed.append((pid, number)))
    return killed


@pytest.mark.parametrize("number", BOTH)
def test_a_signal_during_a_fork_interrupts_the_parent(
    monkeypatch: pytest.MonkeyPatch, killed: list[tuple[int, int]], number: signal.Signals
) -> None:
    monkeypatch.setattr(signals, "_original_fork", lambda: signal.raise_signal(number) or 42)
    with pytest.raises(KeyboardInterrupt):
        signals.interruptible(lambda client: os.fork(), None)
    assert signal.pthread_sigmask(signal.SIG_BLOCK, ()) == set()
    assert killed == [(42, signal.SIGTERM)]  # Nobody else knows this child.


def test_a_child_lives_on_without_a_signal(
    monkeypatch: pytest.MonkeyPatch, killed: list[tuple[int, int]]
) -> None:
    monkeypatch.setattr(signals, "_original_fork", lambda: 42)
    pids: list[int] = []
    signals.interruptible(lambda client: pids.append(os.fork()), None)
    assert pids == [42]
    assert killed == []


@pytest.fixture
def handlers_of_a_child(monkeypatch: pytest.MonkeyPatch) -> Callable[[], list[object]]:
    """What a forked child finds, first for SIGINT, then for SIGTERM."""
    monkeypatch.setattr(signals, "_original_fork", lambda: 0)

    def handlers() -> list[object]:
        assert os.fork() == 0
        assert signal.pthread_sigmask(signal.SIG_BLOCK, ()) == set()
        return [signal.getsignal(number) for number in BOTH]

    return handlers


def test_a_child_has_the_handlers_of_python(handlers_of_a_child) -> None:
    seen: list[object] = []
    signals.interruptible(lambda client: seen.extend(handlers_of_a_child()), None)
    assert seen == [signal.default_int_handler, signal.SIG_DFL]
    # A thread that a script has left can fork as well.
    signals.hold_back()
    assert handlers_of_a_child() == [signal.default_int_handler, signal.SIG_DFL]


def test_a_child_keeps_the_handlers_of_a_script(handlers_of_a_child) -> None:
    def script(client: object) -> None:
        signal.signal(signal.SIGINT, print)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        assert handlers_of_a_child() == [print, signal.SIG_IGN]

    signals.interruptible(script, None)


def test_an_ignored_sigint_stays_ignored_in_a_child(handlers_of_a_child) -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signals.take_over()
    assert handlers_of_a_child() == [signal.SIG_IGN, signal.SIG_DFL]


@pytest.mark.skipif(sys.version_info < (3, 12), reason="needs sys.monitoring")
@pytest.mark.parametrize("number", BOTH)
def test_no_two_signals_lose_a_finished_script(number: signal.Signals) -> None:
    """Every pair of steps, where a step is a line or a return in signals.py."""
    passed = 0
    chosen: tuple[int, ...] = ()

    def step(code: CodeType, *position: object) -> None:
        nonlocal passed
        if code.co_filename == signals.__file__:
            passed += 1
            if passed in chosen:
                signal.raise_signal(number)

    def attempt(*steps: int) -> tuple[bool, bool]:
        nonlocal passed, chosen
        finished = []
        raised = False
        signals.take_over()
        passed, chosen = 0, steps
        sys.monitoring.set_events(tool, events.LINE | events.PY_RETURN)
        try:
            signals.interruptible(finished.append, 1)
        except KeyboardInterrupt:
            raised = True
        finally:
            sys.monitoring.set_events(tool, 0)
        return bool(finished), raised

    tool, events = 4, sys.monitoring.events  # Any number that nobody else uses.
    sys.monitoring.use_tool_id(tool, "test")
    for event in (events.LINE, events.PY_RETURN):
        sys.monitoring.register_callback(tool, event, step)
    try:
        assert attempt() == (True, False)
        for first in range(1, passed + 1):
            for second in range(first, first + 30):
                finished, raised = attempt(first, second)
                assert finished != raised, (first, second)
                for each in BOTH:
                    assert signal.getsignal(each) is signals._remember, (first, second)
                if finished:
                    with pytest.raises(KeyboardInterrupt):
                        signals.stop_if_interrupted()
    finally:
        sys.monitoring.free_tool_id(tool)
