"""Several runs at the same time, and runs that are stopped from outside."""

import re
import signal
import socket
from datetime import timedelta

import pytest

THREE = ["01-a", "02-b", "03-c"]

# The end of a run that applied one file: the number of files, in whatever words.
LAST_LINE = r"is going to be applied\.\.\.\n.*(?<![\w-])1(?![\w-]).*\n"


def test_the_lock_keeps_everybody_else_out(project, wait_for_gate, wrong_clock):
    project.script("01-a", success=wait_for_gate)
    project.files("02-b")
    first = project.start()
    first.wait_until_at_gate()
    holder = [str(first.process.pid), socket.gethostname()]

    for args, env in [([], None), (["--revert"], None), ([], wrong_clock(hours=48))]:
        result = project.run(*args, env=env, exit_code=1)
        assert result.calls == []
        assert [part for part in holder if part not in result.error] == []
    assert "02-b" in project.run("status").stdout, "status needs no lock"

    project.open_gate()
    first.finish()
    assert project.calls == ["+01-a", "+02-b"]
    assert project.batches == [(["01-a", "02-b"], [], "open")]
    assert project.lock is None


def test_simultaneous_runs_apply_every_file_once(project):
    project.files(*THREE)

    results = [run.finish(exit_code=None) for run in [project.start() for _ in range(6)]]

    assert project.calls == ["+01-a", "+02-b", "+03-c"]
    assert project.batches == [(THREE, [], "open")]
    codes = [result.exit_code for result in results]
    assert set(codes) <= {0, 1}
    assert 0 in codes
    assert all(result.error for result in results if result.exit_code == 1)
    assert project.lock is None


def test_a_run_that_was_overtaken_on_its_way_to_the_lock(project, patched_python):
    """It saw two new files. When it gets the lock, somebody else has just applied them."""
    stops, may_go_on = project.root / "stops", project.root / "may go on"
    stop_before_the_first_write = patched_python(f"""
import pathlib, time
from pymongo import monitoring

class Stop(monitoring.CommandListener):
    def started(self, event):
        if event.command_name in ("insert", "update", "delete", "findAndModify"):
            pathlib.Path({str(stops)!r}).touch()
            while not pathlib.Path({str(may_go_on)!r}).exists():
                time.sleep(0.02)
    def succeeded(self, event): pass
    def failed(self, event): pass

monitoring.register(Stop())
""")
    project.files("01-a", "02-b")
    slow = project.start(env=stop_before_the_first_write)
    slow.wait_until(stops.exists)
    project.run()
    may_go_on.touch()

    slow.finish()

    assert project.calls == ["+01-a", "+02-b"]
    assert project.batches == [(["01-a", "02-b"], [], "open")], "and no empty batch for --revert"
    assert project.lock is None


def test_simultaneous_reverts_undo_every_file_once(project):
    project.files(*THREE)
    project.seed(*THREE)

    codes = [
        run.finish(exit_code=None).exit_code
        for run in [project.start("--revert") for _ in range(6)]
    ]

    assert project.calls == ["-03-c", "-02-b", "-01-a"]
    assert project.batches == [(THREE, ["03-c", "02-b", "01-a"], "reverted")]
    assert set(codes) <= {0, 1}
    assert 0 in codes


def test_runs_with_nothing_to_do_need_no_lock(project):
    project.files(*THREE)
    project.seed(*THREE)
    project.set_lock(owner="somebody else", expires_at=project.server_time() + timedelta(minutes=1))
    lock, history = project.lock, project.documents

    for run in [project.start() for _ in range(5)]:
        assert "All the migration files already applied, skipping..." in run.finish().stdout
    assert project.lock == lock
    assert project.documents == history


@pytest.mark.parametrize(
    ("args", "continued"), [([], ["+02-b", "+03-c"]), (["--revert"], ["-01-a"])]
)
def test_the_lock_of_a_killed_run_expires(project, wait_for_gate, args, continued):
    project.files("01-a", "03-c")
    project.script("02-b", success=wait_for_gate)
    killed = project.start()
    killed.wait_until_at_gate()
    killed.process.kill()
    killed.finish(-signal.SIGKILL)
    project.open_gate()

    now = project.server_time()
    assert now < project.lock["expires_at"] <= now + timedelta(minutes=1)
    assert project.batches == [(["01-a"], [], "open")]
    assert str(killed.process.pid) in project.run(*args, exit_code=1).error

    project.set_lock(expires_at=now - timedelta(seconds=1))
    assert project.run(*args).calls == continued
    assert project.lock is None


@pytest.mark.parametrize(
    ("args", "last", "called", "expected"),
    [
        ([], "02-b", ["+01-a", "+02-b"], (["01-a", "02-b"], [], "open")),
        (["revert"], "01-a", ["-02-b", "-01-a"], (["01-a", "02-b"], ["02-b", "01-a"], "reverted")),
    ],
    ids=["migrate", "revert"],
)
def test_a_run_that_lost_its_lock(project, args, last, called, expected):
    """It slept too long, and another run took over while the last file was running."""
    steal = f"""
history = client["{project.history_db}"]["{project.history_collection}"]
assert history.update_one({{"_id": "lock"}}, {{"$set": {{"owner": "another run"}}}}).modified_count
"""
    project.files("01-a", "02-b")
    project.script(last, success=steal, fail=steal)
    if args:
        project.seed("01-a", "02-b")

    result = project.run(*args, exit_code=None)

    assert result.calls == called
    assert project.batches == [expected], "what ran is recorded"
    assert project.lock["owner"] == "another run", "it is not ours to release"
    assert result.exit_code == 1
    for part in ["lock", "01-a", "02-b", "cikilop status"]:
        assert part in result.error
    assert "Traceback" not in result.output


def stop(run, *signals):
    """Send the signals directly one after the other, as GNU timeout does with SIGTERM."""
    for number in signals:
        run.process.send_signal(number)
    result = run.finish(exit_code=None)
    assert result.exit_code != 0
    assert result.error
    assert "Aborted!" not in result.output
    assert "Traceback" not in result.output
    return result


@pytest.mark.parametrize(
    "signals",
    [
        [signal.SIGTERM],
        [signal.SIGINT],
        [signal.SIGTERM, signal.SIGTERM],
        [signal.SIGINT, signal.SIGTERM],
    ],
    ids=["TERM", "INT", "TERM-TERM", "INT-TERM"],
)
def test_a_stopped_migrate_releases_the_lock(project, wait_for_gate, signals):
    project.files("01-a", "03-c")
    project.script("02-b", success=wait_for_gate)
    run = project.start()
    run.wait_until_at_gate()

    result = stop(run, *signals)

    assert result.calls == ["+01-a", "+02-b"]
    assert "02-b" in result.error
    assert project.batches == [(["01-a"], [], "open")]
    assert project.lock is None
    project.open_gate()
    assert project.run().calls == ["+02-b", "+03-c"]


@pytest.mark.parametrize(
    "signals", [[signal.SIGTERM], [signal.SIGTERM, signal.SIGTERM]], ids=["TERM", "TERM-TERM"]
)
def test_a_stopped_revert_releases_the_lock(project, wait_for_gate, signals):
    project.files("01-a", "03-c")
    project.script("02-b", fail=wait_for_gate)
    project.seed(*THREE)
    run = project.start("--revert")
    run.wait_until_at_gate()

    result = stop(run, *signals)

    assert "02-b" in result.error
    assert project.batches == [(THREE, ["03-c"], "open")]
    assert project.lock is None
    project.open_gate()
    assert project.run("--revert").calls == ["-02-b", "-01-a"]


def test_a_stopped_coroutine_cleans_up(project):
    """asyncio.run() cancels it, but only as long as nobody has replaced the handler of SIGINT."""
    project.script(
        "01-a",
        top="""
import asyncio

async def work(facts):
    try:
        facts.insert_one({"_id": 1, "what": "started"})
        await asyncio.sleep(60)
    finally:
        await asyncio.sleep(0.01)
        facts.insert_one({"_id": 2, "what": "cleaned up"})
""",
        success="asyncio.run(work(client[DB].facts))",
    )
    facts = project.client[project.app_db].facts
    run = project.start()
    run.wait_until(facts.find_one)

    stop(run, signal.SIGINT)

    assert [fact["what"] for fact in facts.find().sort("_id")] == ["started", "cleaned up"]
    assert project.batches == [([], [], "open")]
    assert project.lock is None


@pytest.mark.parametrize("late", [signal.SIGTERM, signal.SIGINT], ids=["TERM", "INT"])
def test_a_signal_after_the_last_file_changes_nothing(project, late):
    project.files("01-a")
    run = project.start()
    run.wait_until(lambda: project.batches == [(["01-a"], [], "open")])

    run.process.send_signal(late)

    result = run.finish(exit_code=0)
    assert "Traceback" not in result.output
    assert project.lock is None


@pytest.mark.parametrize("last", [signal.SIGTERM, signal.SIGINT], ids=["TERM", "INT"])
def test_a_signal_ends_a_run_that_only_waits_for_a_thread(project, leave_a_thread, last):
    project.script("01-a", success=leave_a_thread)
    run = project.start()
    run.wait_until_only_a_thread_is_left()

    run.process.send_signal(last)

    result = run.finish(exit_code=0)
    assert result.stderr == ""
    assert re.search(LAST_LINE, result.stdout)
    assert project.batches == [(["01-a"], [], "open")]
    assert project.lock is None


@pytest.mark.parametrize("last", [signal.SIGTERM, signal.SIGINT], ids=["TERM", "INT"])
def test_a_signal_ends_a_stopped_run_that_only_waits_for_a_thread(
    project, leave_a_thread, wait_for_gate, last
):
    project.script("01-a", success=leave_a_thread + wait_for_gate)
    run = project.start()
    run.wait_until_at_gate()
    run.process.send_signal(signal.SIGINT)
    run.wait_until_only_a_thread_is_left()

    result = stop(run, last)

    assert result.exit_code == 1
    assert "01-a" in result.error
    assert project.batches == [([], [], "open")]
    assert project.lock is None


@pytest.mark.parametrize(
    ("then", "stream", "last_line", "exit_code"),
    [("", "stdout", LAST_LINE, 0), ("raise RuntimeError('boom')", "stderr", "^Error: .+\n", 1)],
    ids=["applied", "failed"],
)
def test_a_signal_directly_after_the_last_line_ends_the_run(
    project, leave_a_thread, patched_python, then, stream, last_line, exit_code
):
    """Whoever sees the last line can press Ctrl-C, whatever cikilop still has to clean up."""
    project.script("01-a", success=leave_a_thread + then)
    sends_a_signal = f"""
import io, os, re, signal, sys

class Stream(io.TextIOWrapper):
    text = ""

    def write(self, text):
        self.text += text
        return super().write(text)

    def flush(self):
        super().flush()
        if re.search({last_line!r}, self.text, re.MULTILINE):
            self.text = ""
            os.kill(os.getpid(), signal.SIGINT)

sys.{stream} = Stream(sys.{stream}.detach(), encoding="utf-8")
"""

    result = project.run(env=patched_python(sends_a_signal), exit_code=exit_code)

    assert re.search(last_line, getattr(result, stream), re.MULTILINE)
    assert "KeyboardInterrupt" not in result.output
    assert "Aborted!" not in result.output
    assert project.lock is None


def test_without_a_signal_a_thread_can_finish_its_work(project, leave_a_thread):
    project.script("01-a", success=leave_a_thread)
    run = project.start()
    run.wait_until_only_a_thread_is_left()

    project.open_gate()

    run.finish()
    assert (project.folder / "done").exists()
