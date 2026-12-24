from datetime import datetime

import pytest
from pymongo.errors import AutoReconnect

from cikilop.lock import Lock


def items(project) -> list[tuple[list[str], list[str], bool]]:
    """migration_items, reverted_items and is_reverted of every batch."""
    return [
        (batch["migration_items"], batch.get("reverted_items", []), batch["is_reverted"])
        for batch in project.batches
    ]


def test_undoes_the_last_batch_in_reverse_order(project) -> None:
    project.add("01-a")
    project.run()
    project.add("02-b", "03-c", "04-d")
    project.run()
    project.read_log()

    result = project.run("--revert")
    assert result.code == 0
    assert result.err == ""
    assert project.read_log() == ["-04-d", "-03-c", "-02-b"]
    assert "REVERT: Migration file 04-d is going to be reverted..." in result.out
    assert "3 migration file(s) reverted." in result.out
    assert items(project) == [
        (["01-a"], [], False),
        (["02-b", "03-c", "04-d"], ["04-d", "03-c", "02-b"], True),
    ]
    assert not project.is_locked

    assert project.run("revert").code == 0
    assert project.read_log() == ["-01-a"]


def test_the_order_is_the_reverse_of_the_recorded_one(project) -> None:
    # Not of the numbers. 1.x recorded files with the same number in any order.
    project.add("01-a", "01-b", "02-c")
    project.history.insert_one(
        {
            "migration_items": ["01-b", "01-a", "02-c"],
            "is_reverted": False,
            "created_at": datetime(2018, 3, 11),
            "updated_at": datetime(2018, 3, 11),
        }
    )
    assert project.run("revert").code == 0
    assert project.read_log() == ["-02-c", "-01-a", "-01-b"]


def test_reverted_files_are_applied_again_in_a_new_batch(project) -> None:
    project.add("01-a")
    project.run()
    project.run("--revert")
    assert project.run().code == 0
    assert project.read_log() == ["+01-a", "-01-a", "+01-a"]
    assert items(project) == [(["01-a"], ["01-a"], True), (["01-a"], [], False)]


def test_nothing_to_revert(project) -> None:
    result = project.run("revert")
    assert result.code == 0
    assert "nothing to revert" in result.out
    assert project.batches == []
    assert not project.is_locked


@pytest.mark.parametrize("success", ["raise ValueError", "syntax error"])
def test_a_run_that_applied_nothing_shields_the_one_before(project, success: str) -> None:
    # 1.x undid the healthy batch here.
    project.add("01-a")
    project.run()
    project.add("02-b", success=success)
    assert project.run().code == 1
    project.read_log()

    result = project.run("--revert")
    assert result.code == 0
    assert "nothing to revert: the last run failed before it applied anything" in result.out
    assert project.read_log() == []
    assert items(project) == [(["01-a"], [], False), ([], [], True)]

    assert project.run("--revert").code == 0
    assert project.read_log() == ["-01-a"]


def test_after_a_failed_run_only_this_run_is_undone(project) -> None:
    project.add("01-a")
    project.run()
    project.add("02-b", "03-c")
    project.add("04-d", success="raise ValueError")
    assert project.run().code == 1
    project.read_log()

    assert project.run("--revert").code == 0
    assert project.read_log() == ["-03-c", "-02-b"]


def test_missing_files_are_an_error_and_nothing_changes(project) -> None:
    # 1.x skipped them, marked the batch as reverted and exited with 0.
    project.add("01-a", "02-b", "03-c")
    project.run()
    project.remove("01-a", "03-c")
    project.read_log()
    before = list(project.history.find())

    result = project.run("--revert")
    assert result.code == 1
    assert result.err.startswith("Error: Nothing was reverted")
    assert "01-a.py" in result.err
    assert "03-c.py" in result.err
    assert "02-b.py" not in result.err
    assert project.read_log() == []
    assert list(project.history.find()) == before


def test_a_broken_file_is_noticed_before_the_first_one_is_undone(project) -> None:
    project.add("01-a", "02-b")
    project.run()
    (project.folder / "01-a.py").write_text("def success(client): pass")
    project.read_log()
    before = list(project.history.find())

    result = project.run("--revert")
    assert result.code == 1
    assert "01-a.py has no function fail(client)" in result.err
    assert project.read_log() == []
    assert list(project.history.find()) == before


def test_only_the_files_of_the_batch_are_imported(project) -> None:
    project.add("01-a")
    project.run()
    (project.folder / "02-b.py").write_text("raise RuntimeError")
    assert project.run("--revert").code == 0


def test_a_failed_revert_continues_where_it_stopped(project) -> None:
    project.add("01-a", "03-c")
    project.add("02-b", fail="raise ValueError('not yet')")
    project.run()
    project.read_log()

    result = project.run("--revert")
    assert result.code == 1
    assert project.read_log() == ["-03-c", "-02-b"]
    assert items(project) == [(["01-a", "02-b", "03-c"], ["03-c"], False)]
    assert not project.is_locked
    traceback, _, message = result.err.rpartition("Error: ")
    assert "ValueError: not yet" in traceback
    assert message.startswith("02-b failed and is not recorded as reverted")
    assert "Reverted by this run: 03-c." in message
    assert "--revert again to continue" in message

    project.remove("03-c")  # Not needed any more.
    project.add("02-b")
    assert project.run("--revert").code == 0
    assert project.read_log() == ["-02-b", "-01-a"]
    assert items(project) == [(["01-a", "02-b", "03-c"], ["03-c", "02-b", "01-a"], True)]


def test_migrate_after_a_half_revert_applies_only_what_was_undone(project) -> None:
    project.add("01-a", fail="raise ValueError")
    project.add("02-b")
    project.run()
    project.run("--revert")
    assert project.read_log() == ["+01-a", "+02-b", "-02-b", "-01-a"]

    assert project.run().code == 0
    assert project.read_log() == ["+02-b"]
    assert items(project) == [(["01-a", "02-b"], ["02-b"], False), (["02-b"], [], False)]

    project.add("01-a")
    project.run("--revert")
    project.run("--revert")
    assert project.read_log() == ["-02-b", "-01-a"]


def test_a_file_that_was_reverted_but_not_recorded(project) -> None:
    project.add("01-a")
    project.add("02-b", fail="history.drop()")
    project.run()
    project.read_log()
    result = project.run("--revert")
    assert result.code == 1
    assert "Error: 02-b was reverted, but recording it failed: " in result.err
    assert "the lock was lost" not in result.err
    assert "`cikilop status` still shows 02-b as applied" in result.err
    assert project.read_log() == ["-02-b"]


def test_another_run_has_already_reverted_the_same_batch(project) -> None:
    # That is how it ends for a run that was suspended for longer than its lock lives.
    project.add("01-a")
    project.add("02-b", fail="history.update_many({}, {'$set': {'is_reverted': True}})")
    project.run()
    result = project.run("--revert")
    assert result.code == 1
    assert "Error: 02-b was reverted, but recording it failed: " in result.err
    assert "the lock was lost" in result.err
    assert "Another run may therefore have reverted the same files." in result.err
    assert "Reverted by this run: 02-b. Look at `cikilop status`" in result.err


def test_mongodb_is_gone_after_the_last_file(project, monkeypatch: pytest.MonkeyPatch) -> None:
    renew = Lock.renew

    def gone_at_the_end(lock: Lock) -> bool:
        if project.history.find_one({"is_reverted": True}):
            raise AutoReconnect("connection closed")
        return renew(lock)

    monkeypatch.setattr(Lock, "renew", gone_at_the_end)
    project.add("01-a")
    project.run()
    result = project.run("--revert")
    assert result.code == 1
    # Not "run it with --revert again": that would undo the batch of an earlier run.
    assert result.err == (
        "Error: MongoDB: connection closed. Reverted by this run: 01-a. "
        "Look at `cikilop status` before you go on.\n"
    )


def test_somebody_else_has_the_lock(project) -> None:
    project.add("01-a")
    project.run()
    project.history.insert_one({"_id": "lock", "owner": "them", "expires_at": datetime(9999, 1, 1)})
    result = project.run("--revert")
    assert result.code == 1
    assert "Another cikilop run" in result.err
    assert project.read_log() == ["+01-a"]
