import sys
from datetime import datetime

import pytest
from bson import ObjectId
from pymongo.errors import AutoReconnect, InvalidOperation

from cikilop.lock import Lock
from cikilop.store import History


def batch(*items: str, is_reverted: bool = False, **more: object) -> dict[str, object]:
    return {"migration_items": list(items), "is_reverted": is_reverted, **more}


def test_applies_the_new_files_in_order_and_records_them(project) -> None:
    project.add("10-c", "02-b", "1-v1.2-a")
    result = project.run()
    assert result.code == 0
    assert result.err == ""
    assert project.read_log() == ["+1-v1.2-a", "+02-b", "+10-c"]
    announced = [
        f"Migration file {name} is going to be applied..." for name in ("1-v1.2-a", "10-c")
    ]
    assert all(line in result.out for line in announced)
    assert "3 migration file(s) applied." in result.out
    assert project.batches == [batch("1-v1.2-a", "02-b", "10-c")]
    assert not project.is_locked


def test_a_second_run_does_nothing(project) -> None:
    project.add("01-a")
    project.run()
    result = project.run("migrate")
    assert result.code == 0
    assert "All the migration files already applied, skipping..." in result.out
    assert project.read_log() == ["+01-a"]
    assert project.batches == [batch("01-a")]


def test_nothing_to_do_does_not_need_the_lock(project) -> None:
    project.add("01-a")
    project.run()
    project.history.insert_one({"_id": "lock", "owner": "me", "expires_at": datetime(9999, 1, 1)})
    assert project.run().code == 0


def test_only_new_files_are_applied_also_with_a_lower_number(project) -> None:
    project.add("02-b")
    project.run()
    project.add("01-a", "03-c")
    assert project.run().code == 0
    assert project.read_log() == ["+02-b", "+01-a", "+03-c"]
    assert project.batches == [batch("02-b"), batch("01-a", "03-c")]


def test_files_that_are_already_applied_are_not_imported(project) -> None:
    project.add("01-a")
    project.run()
    (project.folder / "01-a.py").write_text("raise RuntimeError")
    project.add("02-b")
    assert project.run().code == 0


def test_the_document_is_the_one_of_1x(project) -> None:
    project.add("01-a")
    project.run()
    [document] = project.history.find()
    assert {name: type(value) for name, value in document.items()} == {
        "_id": ObjectId,
        "migration_items": list,
        "is_reverted": bool,
        "created_at": datetime,
        "updated_at": datetime,
    }


def test_a_folder_without_files(project) -> None:
    result = project.run()
    assert result.code == 0
    assert result.out.endswith(f"\nThere are no migration files in {project.folder}.\n")
    assert project.database.list_collection_names() == []


def test_a_folder_without_files_is_an_error_when_files_were_applied(project) -> None:
    # Docker creates an empty directory for a path that does not exist.
    project.add("01-a", "02-b")
    project.run()
    project.remove("01-a", "02-b")
    before = list(project.history.find())
    result = project.run()
    assert result.code == 1
    assert f"no migration files in {project.folder}, but 2 file(s) were applied" in result.err
    assert "Is it the right folder?" in result.err
    assert list(project.history.find()) == before

    project.add("01-a", "02-b")
    project.run("revert")
    project.remove("01-a", "02-b")
    assert project.run().code == 0


def test_names_of_1x_are_recorded_as_they_are(project) -> None:
    names = ["01 - add users", "2 -b", "20180501_1200-x"]
    project.add(*names)
    assert project.run().code == 0
    assert project.batches == [batch(*names)]
    assert project.run("revert").code == 0
    assert project.read_log() == [
        *(f"+{name}" for name in names),
        *(f"-{name}" for name in names[::-1]),
    ]


def test_a_script_can_use_worker_processes(project) -> None:
    # Not a Pool: that waits forever if its workers cannot import the script.
    (project.folder / "_helpers.py").write_text("def double(number): return 2 * number\n")
    (project.folder / "01-a.py").write_text(
        "from concurrent.futures import ProcessPoolExecutor\n"
        "from multiprocessing import get_context\n"
        "from ._helpers import double\n"
        "def work(number): return double(number)\n"
        "def success(client):\n"
        "    with ProcessPoolExecutor(1, get_context('spawn')) as pool:\n"
        "        assert list(pool.map(work, [1, 2], timeout=30)) == [2, 4]\n"
        "def fail(client): pass\n"
    )
    process = project.start()
    _, err = process.communicate(timeout=60)
    assert err == ""
    assert process.returncode == 0
    assert sorted(path.name for path in project.folder.iterdir()) == ["01-a.py", "_helpers.py"]


@pytest.mark.parametrize("encoding", ["ascii", "latin-1"])
def test_the_encoding_of_the_output_does_not_stop_a_run(
    project, monkeypatch: pytest.MonkeyPatch, encoding: str
) -> None:
    monkeypatch.setenv("PYTHONIOENCODING", encoding)
    project.add("01-a", "02-kay\u0131t", success="print('Kay\u0131t')")
    for action in ("migrate", "status"):
        process = project.start(action)
        out, err = process.communicate(timeout=60)
        assert err == ""
        assert process.returncode == 0
        # click does not believe in ASCII and writes UTF-8 instead.
        assert encoding == "ascii" or r"02-kay\u0131t " in out


# A file fails


def test_a_failed_run_records_what_it_applied(project) -> None:
    # 1.x recorded nothing. The next run applied 02-b again, and --revert undid the run before.
    project.add("01-a")
    project.run()
    project.add("02-b", "04-d", "05-e")
    project.add("03-c", success="raise ValueError('no such field')")
    assert project.read_log() == ["+01-a"]

    result = project.run()
    assert result.code == 1
    assert project.read_log() == ["+02-b", "+03-c"]
    assert project.batches == [batch("01-a"), batch("02-b")]
    assert not project.is_locked

    traceback, _, message = result.err.rpartition("Error: ")
    assert "ValueError: no such field" in traceback
    assert "03-c.py" in traceback
    assert "cikilop/runner.py" not in traceback
    assert message.startswith("03-c failed and is not recorded as applied")
    assert "Applied by this run: 02-b." in message
    assert "again" in message
    assert "--revert" in message
    assert message.count("\n") == 1

    project.add("03-c")
    assert project.run().code == 0
    assert project.read_log() == ["+03-c", "+04-d", "+05-e"]
    assert project.batches == [batch("01-a"), batch("02-b"), batch("03-c", "04-d", "05-e")]


def test_each_file_is_recorded_before_the_next_one_starts(project) -> None:
    project.add("01-a")
    project.add("02-b", success="log(history.find_one({'migration_items': '01-a'})['is_reverted'])")
    project.run()
    assert project.read_log() == ["+01-a", "+02-b", False]


@pytest.mark.parametrize(
    "error",
    ["raise SystemExit(0)", "import asyncio; raise asyncio.CancelledError", "client.close(1, 2)"],
)
def test_every_kind_of_error_stops_the_run(project, error: str) -> None:
    project.add("01-a", success=error)
    project.add("02-b")
    result = project.run()
    assert result.code == 1
    assert "Error: 01-a failed and is not recorded as applied" in result.err
    assert "Applied by this run: nothing." in result.err
    assert project.read_log() == ["+01-a"]
    assert not project.is_locked


@pytest.mark.parametrize("place", ["import", "success", "fail"])
@pytest.mark.parametrize(
    "error",
    [
        "one = ValueError('boom'); raise one from one",
        "one, two = ValueError('boom'), KeyError(); two.__cause__ = one; raise one from two",
    ],
    ids=["itself", "each other"],
)
def test_an_error_that_is_its_own_cause(project, place: str, error: str) -> None:
    arguments = []
    message = f"01-a failed and is not recorded as {'reverted' if place == 'fail' else 'applied'}"
    if place == "import":
        (project.folder / "01-a.py").write_text(error)
        message = "01-a.py cannot be imported"
    else:
        project.add("01-a", **{place: error})
    if place == "fail":
        project.run()
        arguments = ["--revert"]

    # In a process of its own, because it went round in circles for ever, with the lock.
    process = project.start(*arguments)
    _, err = process.communicate(timeout=10)
    assert process.returncode == 1
    assert "Traceback" in err
    assert f"ValueError: boom\nError: {message}" in err
    assert not project.is_locked


def test_a_file_that_was_applied_but_not_recorded(project) -> None:
    project.add("01-a")
    project.add("02-b", success="history.drop()")
    project.add("03-c")
    result = project.run()
    assert result.code == 1
    assert "Error: 02-b was applied, but recording it failed: " in result.err
    assert "Applied by this run: 01-a, 02-b." in result.err
    assert "the lock was lost" not in result.err
    assert "`cikilop status` still shows 02-b as pending" in result.err
    assert project.read_log() == ["+01-a", "+02-b"]


# Checks before the first file runs


@pytest.mark.parametrize(
    "source",
    [
        "import does_not_exist",
        "def success(client:",
        "raise SystemExit",
        "def success(client): pass",
        "async def success(client): pass\ndef fail(client): pass",
    ],
)
def test_a_broken_file_is_noticed_before_the_first_one_runs(project, source: str) -> None:
    project.add("01-a")
    (project.folder / "02-b.py").write_text(source)
    result = project.run()
    assert result.code == 1
    assert "02-b.py" in result.err.splitlines()[-1]
    assert "No migration file was run." in result.err
    assert project.read_log() == []
    assert not project.is_locked


def test_a_badly_named_file_is_noticed_before_anything_happens(project) -> None:
    project.add("01-a", "helpers")
    result = project.run()
    assert result.code == 1
    assert "helpers.py" in result.err
    assert project.read_log() == []
    assert project.batches == []


def test_the_batch_of_a_run_that_applied_nothing_is_used_again(project) -> None:
    project.add("01-a")
    project.run()
    project.add("02-b", success="raise ValueError")
    for _ in range(2):
        assert project.run().code == 1
        assert project.batches == [batch("01-a"), batch()]
    [first, empty] = project.history.find().sort("created_at", 1)

    project.add("02-b")
    assert project.run().code == 0
    assert project.batches == [batch("01-a"), batch("02-b")]
    reused = project.history.find_one({"migration_items": "02-b"})
    assert reused["_id"] == empty["_id"]
    assert reused["created_at"] > empty["created_at"] > first["created_at"]


# The clients of the scripts


def test_every_file_gets_its_own_client_and_it_is_closed(project) -> None:
    (project.folder / "_shared.py").write_text("clients = []")
    remember = "from ._shared import clients; clients.append(client)"
    project.add("01-a", success=f"{remember}; client.close()")
    project.add("02-b", success=remember)
    assert project.run().code == 0

    clients = sys.modules["migrations._shared"].clients
    assert clients[0] is not clients[1]
    for client in clients:
        with pytest.raises(InvalidOperation):
            client.admin.command("ping")


# Lock


def test_somebody_else_has_the_lock(project) -> None:
    project.add("01-a")
    holder = {"owner": "them", "host": "ci-7", "pid": 42, "expires_at": datetime(9999, 1, 1)}
    project.history.insert_one({"_id": "lock", **holder})
    result = project.run()
    assert result.code == 1
    assert result.err.startswith("Error: Another cikilop run is working on this database")
    assert "host ci-7, pid 42" in result.err
    assert "within a minute" in result.err
    assert project.read_log() == []
    assert project.batches == []
    assert project.history.find_one({"_id": "lock"}) == {"_id": "lock", **holder}


def test_another_run_finished_between_the_first_look_and_the_lock(
    project, monkeypatch: pytest.MonkeyPatch
) -> None:
    project.add("01-a")
    look = History.applied
    looks = []

    def first_look_is_too_early(history: History) -> dict[str, datetime]:
        looks.append(look(history))
        if len(looks) == 1:
            history.record_applied(history.open_batch(), "01-a")
        return looks[-1]

    monkeypatch.setattr(History, "applied", first_look_is_too_early)
    result = project.run()
    assert result.code == 0
    assert "All the migration files already applied, skipping..." in result.out
    assert project.read_log() == []
    assert project.batches == [batch("01-a")]
    assert not project.is_locked


def test_many_runs_at_once_apply_every_file_once(project) -> None:
    # 1.x applied them in every run.
    names = [f"{number:02}-x" for number in range(1, 6)]
    project.add(*names)
    processes = [project.start() for _ in range(8)]
    ends = [(*process.communicate(timeout=30), process.returncode) for process in processes]
    assert project.read_log() == [f"+{name}" for name in names]
    assert project.batches == [batch(*names)]
    assert not project.is_locked
    for out, err, code in ends:
        if code:
            assert err.startswith("Error: Another cikilop run is working on this database")
        else:
            assert "5 migration file(s) applied." in out or "already applied, skipping" in out


def test_no_further_file_is_started_when_the_lock_is_lost(project) -> None:
    project.add("01-a", success="history.update_one({'_id': 'lock'}, {'$set': {'owner': 'them'}})")
    project.add("02-b")
    result = project.run()
    assert result.code == 1
    assert "the lock was lost" in result.err
    assert "Applied by this run: 01-a." in result.err
    assert project.read_log() == ["+01-a"]
    assert project.batches == [batch("01-a")]
    assert project.history.find_one({"_id": "lock"})["owner"] == "them"


def test_the_lock_was_lost_during_the_last_file(project) -> None:
    lose_lock = "history.update_one({'_id': 'lock'}, {'$set': {'owner': 'them'}})"
    project.add("01-a", fail=lose_lock)
    project.add("02-b", success=lose_lock)
    for action, verb, files in (
        ("migrate", "applied", "01-a, 02-b"),
        ("revert", "reverted", "02-b, 01-a"),
    ):
        result = project.run(action)
        assert result.code == 1
        assert "the lock was lost" in result.err
        assert f"Another run may therefore have {verb} the same files." in result.err
        assert f"{verb.capitalize()} by this run: {files}." in result.err
        assert "`cikilop status`" in result.err
        assert result.err.count("\n") == 1
        assert project.history.delete_one({"_id": "lock"}).deleted_count == 1
    assert project.batches == [
        batch("01-a", "02-b", is_reverted=True, reverted_items=["02-b", "01-a"])
    ]


def test_mongodb_is_gone_between_two_files(project, monkeypatch: pytest.MonkeyPatch) -> None:
    renew = Lock.renew

    def gone_after_the_first_file(lock: Lock) -> bool:
        if lock._collection.find_one({"migration_items": "01-a"}):
            raise AutoReconnect("connection closed")
        return renew(lock)

    monkeypatch.setattr(Lock, "renew", gone_after_the_first_file)
    project.add("01-a", "02-b")
    result = project.run()
    assert result.code == 1
    assert result.err.startswith(
        "Error: MongoDB: connection closed. Applied by this run: 01-a. Run"
    )
    assert project.read_log() == ["+01-a"]


def test_a_file_that_ends_after_its_batch_was_reverted_is_not_lost(project) -> None:
    # The lock was lost, and the other run closed the batch, which was still empty.
    project.add("01-a", success="history.update_many({}, {'$set': {'is_reverted': True}})")
    result = project.run()
    assert result.code == 1
    assert "Error: 01-a was applied, but recording it failed: " in result.err
    assert "the lock was lost" in result.err
    assert "Applied by this run: 01-a. Look at `cikilop status`" in result.err
