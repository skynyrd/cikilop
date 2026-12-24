"""Runs that are killed. Most of them need a process of their own."""

import os
import signal
import socket
import sys
from datetime import datetime
from textwrap import dedent

import pytest
from pymongo.monitoring import (
    CommandListener,
    CommandStartedEvent,
    CommandSucceededEvent,
)

from cikilop import runner, signals
from cikilop.lock import Lock
from cikilop.store import History

# Many short sleeps, because Python notices a signal that arrives just before a blocking call only
# when that call is over.
HANG = "import time; log('hanging'); [time.sleep(0.01) for _ in range(6000)]"


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT])
def test_an_interrupted_file_is_not_recorded(project, wait_until, number: signal.Signals) -> None:
    project.add("01-a", "03-c")
    project.add("02-b", success=HANG)
    process = project.start()
    wait_until(lambda: project.database.log.find_one({"text": "hanging"}))
    process.send_signal(number)
    _, err = process.communicate(timeout=10)

    assert process.returncode == 1
    assert err.startswith("Error: 02-b was interrupted and is not recorded as applied")
    assert "Applied by this run: 01-a." in err
    assert "--revert" in err
    assert err.count("\n") == 1
    assert [batch["migration_items"] for batch in project.batches] == [["01-a"]]
    assert not project.is_locked

    project.read_log()
    project.add("02-b")
    assert project.run().code == 0
    assert project.read_log() == ["+02-b", "+03-c"]


def test_an_interrupted_revert_continues(project, wait_until) -> None:
    project.add("01-a", fail=HANG)
    project.add("02-b")
    project.run()
    process = project.start("--revert")
    wait_until(lambda: project.database.log.find_one({"text": "hanging"}))
    process.send_signal(signal.SIGTERM)
    _, err = process.communicate(timeout=10)

    assert process.returncode == 1
    assert "01-a was interrupted and is not recorded as reverted" in err
    assert "Reverted by this run: 02-b." in err
    assert not project.is_locked

    project.read_log()
    project.add("01-a")
    assert project.run("--revert").code == 0
    assert project.read_log() == ["-01-a"]


def test_the_lock_of_a_killed_run_expires(project, wait_until) -> None:
    project.add("01-a", success=HANG)
    process = project.start()
    wait_until(lambda: project.database.log.find_one({"text": "hanging"}))
    process.kill()
    process.communicate(timeout=10)

    result = project.run()
    assert result.code == 1
    assert f"pid {process.pid}" in result.err

    project.history.update_one({"_id": "lock"}, {"$set": {"expires_at": datetime(2018, 1, 1)}})
    project.read_log()
    project.add("01-a")
    assert project.run().code == 0
    assert project.read_log() == ["+01-a"]


class Commands(CommandListener):
    """Everything that cikilop and the files send to MongoDB, with a signal in the middle of one."""

    def __init__(self, position: int | None = None) -> None:
        self.names: list[str] = []
        self.unfinished: list[str] = []
        self._position = position

    def started(self, event: CommandStartedEvent) -> None:
        if event.command_name.startswith("sasl"):
            return  # The login of a new connection, in the middle of another command.
        self.names.append(event.command_name)
        self.unfinished.append(event.command_name)
        if len(self.names) - 1 == self._position:
            signal.raise_signal(signal.SIGTERM)

    def succeeded(self, event: CommandSucceededEvent) -> None:
        if event.command_name in self.unfinished:
            self.unfinished.remove(event.command_name)

    failed = succeeded


@pytest.mark.parametrize("action", ["migrate", "revert"])
def test_a_signal_during_any_command(project, action: str) -> None:
    project.add("01-a", "02-b")
    order = ["01-a", "02-b"] if action == "migrate" else ["02-b", "01-a"]
    field = "migration_items" if action == "migrate" else "reverted_items"

    def prepare(position: int | None = None) -> Commands:
        project.listeners.clear()
        project.history.drop()
        if action == "revert":
            project.run()
        project.read_log()
        project.listeners.append(Commands(position))
        return project.listeners[0]

    commands = prepare()
    assert project.run(action).code == 0
    names = commands.names
    locked = names.index("update")  # the first one takes the lock
    first_check = names.index("update", locked + 1)
    assert names.index("delete") < locked
    assert names.count("insert") == 2  # what the files do

    for position, name in enumerate(names):
        commands = prepare(position)
        result = project.run(action)
        raised = position < locked or name == "insert"
        case = f"{position} {name}: {result.err}"

        assert commands.unfinished == ([name] if raised else []), case
        # What was in use when the interrupt came is not touched any more, the rest is closed.
        assert len(project.open_clients) == result.code, case
        for client in project.open_clients:
            client.close()
        assert not project.is_locked, case

        finished = [text[1:] for text in project.read_log()]
        assert finished == order[: names[:position].count("insert")], case
        recorded = [item for batch in project.batches for item in batch.get(field, [])]
        assert recorded == finished, case
        assert result.out.count(" is going to be ") == len(finished) + (name == "insert"), case

        if finished == order:
            assert result.code == 0, case
            assert result.err == "", case
            assert "\n2 migration file(s) " in result.out, case
            continue
        assert result.code == 1, case
        assert result.err.count("\n") == 1, case
        if name == "insert":
            assert result.err.startswith(f"Error: {order[len(finished)]} was interrupted and"), case
        else:
            assert result.err.startswith("Error: Interrupted."), case
        if position >= first_check:
            assert f"by this run: {', '.join(finished) or 'nothing'}." in result.err, case


@pytest.mark.parametrize("action", ["migrate", "revert", "status"])
def test_ctrl_c_does_not_wait_for_a_server_that_does_not_answer(project, action: str) -> None:
    project.add("01-a")
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(20)
        project.use_uri(f"mongodb://127.0.0.1:{server.getsockname()[1]}")
        process = project.start(action)
        connection, _ = server.accept()
        with connection:
            process.send_signal(signal.SIGINT)
            _, err = process.communicate(timeout=10)  # The driver waits for 30 seconds.
    assert process.returncode == 1
    # Python can also complain about a half-built object of PyMongo.
    assert "Error: Interrupted.\n" in err


def test_a_burst_of_signals_does_not_cost_the_lock(
    project, monkeypatch: pytest.MonkeyPatch
) -> None:
    hold_back, release = signals.hold_back, Lock._release
    burst = [KeyboardInterrupt] * 3

    def interrupted_hold_back() -> None:
        # Always one more after the file, before this function can do anything.
        if burst and project.database.log.find_one():
            raise burst.pop()
        hold_back()

    def interrupted_release(lock: Lock) -> None:
        signal.raise_signal(signal.SIGTERM)
        release(lock)

    monkeypatch.setattr(signals, "hold_back", interrupted_hold_back)
    monkeypatch.setattr(Lock, "_release", interrupted_release)
    project.add("01-a", success="import signal; signal.raise_signal(signal.SIGTERM)")
    result = project.run()
    assert not burst
    assert result.code == 1
    assert result.err.startswith("Error: 01-a was interrupted and is not recorded as applied")
    assert not project.is_locked


def test_asyncio_can_clean_up(project) -> None:
    source = """\
        import asyncio, signal

        async def work():
            try:
                signal.raise_signal(signal.SIGINT)
                print("not raised here")
                await asyncio.sleep(10)
            finally:
                print("cleaned up")

        def success(client):
            asyncio.run(work())

        fail = success
        """
    (project.folder / "01-a.py").write_text(dedent(source))
    result = project.run()
    assert result.out.endswith("\nnot raised here\ncleaned up\n")
    assert result.err.startswith("Error: 01-a was interrupted and is not recorded as applied")


def test_an_interrupt_that_turns_into_another_error(project) -> None:
    # PyMongo does that: a lock that it could not take is released, "release unlocked lock".
    source = """\
        import signal

        def success(client):
            client.admin.command("ping")
            try:
                signal.raise_signal(signal.SIGTERM)
            finally:
                raise RuntimeError("release unlocked lock")

        fail = success
        """
    (project.folder / "01-a.py").write_text(dedent(source))
    result = project.run()
    assert result.code == 1
    assert result.err.startswith("Error: 01-a was interrupted and is not recorded as applied")
    assert len(project.open_clients) == 1  # close() could wait forever.


@pytest.mark.parametrize("action", ["migrate", "status"])
def test_the_same_before_the_lock_is_taken(
    project, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    def interrupted(history: History) -> None:
        try:
            signal.raise_signal(signal.SIGTERM)
        finally:
            raise RuntimeError("release unlocked lock")

    monkeypatch.setattr(History, "applied", interrupted)
    project.add("01-a")
    result = project.run(action)
    assert result.code == 1
    assert result.err == "Error: Interrupted.\n"
    assert len(project.open_clients) == 1


def test_a_file_that_was_not_started_is_not_named(project, monkeypatch: pytest.MonkeyPatch) -> None:
    say = runner._say

    def interrupted(message: str) -> None:
        say(message)
        if "is going to be applied" in message:
            signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(runner, "_say", interrupted)
    project.add("01-a")
    result = project.run()
    assert result.code == 1
    assert result.err.startswith("Error: Interrupted. Applied by this run: nothing.")
    assert project.read_log() == []


def test_an_import_can_be_interrupted(project) -> None:
    (project.folder / "01-a.py").write_text(
        "import signal\nsignal.raise_signal(signal.SIGTERM)\nraise ValueError('it went on')\n"
    )
    result = project.run()
    assert result.code == 1
    assert result.err == "Error: Interrupted.\n"
    assert not project.is_locked


def test_sigint_was_ignored_at_the_start(project) -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    interrupt = "import signal; signal.raise_signal(signal.SIGINT)"
    project.add("01-a", success=interrupt)
    project.add("02-b", success=interrupt.replace("INT", "TERM"))
    result = project.run()
    assert "02-b was interrupted" in result.err
    assert signal.getsignal(signal.SIGINT) is signal.SIG_IGN
    assert [batch["migration_items"] for batch in project.batches] == [["01-a"]]


# After the end


@pytest.mark.parametrize("action", ["migrate", "revert", "status"])
def test_a_signal_after_the_end_keeps_the_exit_code(project, action: str) -> None:
    project.add("01-a")
    for arguments, code in (([], 0), ([], 0), (["-e", "missing"], 1)):
        assert project.run(action, *arguments).code == code
        for number in (signal.SIGINT, signal.SIGTERM):
            with pytest.raises(SystemExit) as caught:  # what the tests have for os._exit()
                signal.raise_signal(number)
            assert caught.value.code == code


@pytest.mark.parametrize("closed", [["stdout"], ["stderr"], ["stdout", "stderr"]], ids="+".join)
def test_the_same_with_closed_outputs(
    project, monkeypatch: pytest.MonkeyPatch, closed: list[str]
) -> None:
    for name in closed:
        monkeypatch.setattr(sys, name, None)  # as Python does it for `cikilop >&-`
    project.add("01-a")
    for arguments, code in (
        (["migrate"], 0),
        (["status"], 0),
        (["--revert"], 0),
        (["-e", "missing"], 1),
    ):
        assert project.run(*arguments).code == code
        with pytest.raises(SystemExit) as caught:
            signal.raise_signal(signal.SIGTERM)
        assert caught.value.code == code
    assert project.read_log() == ["+01-a", "-01-a"]


def test_a_signal_after_the_last_file_waits_for_the_end(
    project, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = Lock._release
    codes: list[int] = []

    def interrupted(lock: Lock) -> None:
        signal.raise_signal(signal.SIGTERM)
        release(lock)

    monkeypatch.setattr(os, "_exit", codes.append)
    monkeypatch.setattr(Lock, "_release", interrupted)
    project.add("01-a")
    result = project.run()
    assert result.out.endswith("\n1 migration file(s) applied.\n")
    assert not project.is_locked
    assert codes == [0]


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT])
@pytest.mark.parametrize("interrupted", [False, True])
def test_a_signal_after_the_end_does_not_wait_for_a_thread(
    project, number: signal.Signals, interrupted: bool
) -> None:
    source = f"""\
        import os, signal, threading, time

        def left():
            threading.main_thread().join()  # That is when Python begins to wait for this one.
            for _ in range(600):  # More than one because of the gap that HANG is about.
                os.kill(os.getpid(), {number})
                time.sleep(0.1)

        def success(client):
            threading.Thread(target=left).start()
            print("said by the script")
            if {interrupted}:
                signal.raise_signal({number})

        fail = success
        """
    (project.folder / "01-a.py").write_text(dedent(source))
    process = project.start()
    out, err = process.communicate(timeout=10)
    if interrupted:
        assert process.returncode == 1
        assert err.startswith("Error: 01-a was interrupted and is not recorded as applied")
        assert err.endswith("or with --revert to undo this run.\n")
        assert out.endswith("\nsaid by the script\n")
    else:
        assert process.returncode == 0
        assert err == ""
        assert out.endswith("\nsaid by the script\n1 migration file(s) applied.\n")


# Child processes


def test_a_forked_child_dies_from_sigterm(project) -> None:
    source = """\
        import multiprocessing, time

        context = multiprocessing.get_context("fork")

        def work(started):
            started.set()
            time.sleep(60)

        def success(client):
            started = context.Event()
            child = context.Process(target=work, args=[started])
            child.start()
            started.wait()
            child.terminate()
            child.join()
            print("exit code", child.exitcode)

        fail = success
        """
    (project.folder / "01-a.py").write_text(dedent(source))
    process = project.start()
    out, err = process.communicate(timeout=10)
    assert f"\nexit code {-signal.SIGTERM}\n" in out
    assert err == ""


@pytest.mark.parametrize(
    ("number", "exit_code"), [(signal.SIGTERM, -signal.SIGTERM), (signal.SIGINT, 0)]
)
def test_a_signal_for_a_child_that_has_just_been_forked(
    project, number: signal.Signals, exit_code: int
) -> None:
    # SIGTERM must not get lost: Pool sends it only once and then waits for the child. SIGINT must,
    # as always in Python: raised that early it makes the child run the rest of cikilop.
    source = f"""\
        import multiprocessing, os

        def success(client):
            os.register_at_fork(after_in_child=lambda: os.kill(os.getpid(), {number}))
            child = multiprocessing.get_context("fork").Process(target=str)
            child.start()
            child.join()
            print("exit code", child.exitcode)

        fail = success
        """
    (project.folder / "01-a.py").write_text(dedent(source))
    process = project.start()
    out, err = process.communicate(timeout=10)
    assert f"\nexit code {exit_code}\n" in out
    assert err == ""
