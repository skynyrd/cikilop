import threading
from datetime import datetime, timedelta

import pytest
from click import ClickException
from pymongo import MongoClient
from pymongo.collection import Collection
from pymongo.database import Database
from pymongo.errors import AutoReconnect

from cikilop import lock as lock_module
from cikilop.lock import Lock


@pytest.fixture
def history(database: Database) -> Collection:
    return database["migration_list"]


def now(collection: Collection) -> datetime:
    return collection.database.command("hello")["localTime"]


def test_only_one_can_hold_it(history: Collection) -> None:
    first, second = Lock(history), Lock(history)
    with first.hold():
        with pytest.raises(ClickException, match="Another cikilop run"), second.hold():
            pytest.fail("two runs at the same time")
        assert first.renew()  # The failure of the second one has not released it.
        assert not second.renew()
    assert history.count_documents({}) == 0
    with second.hold():
        assert not first.renew()


def test_it_is_released_after_an_error(history: Collection) -> None:
    with pytest.raises(RuntimeError), Lock(history).hold():
        raise RuntimeError
    assert history.count_documents({}) == 0


def test_the_lease_is_a_minute_of_the_server(history: Collection) -> None:
    before = now(history)
    with Lock(history).hold():
        expires_at = history.find_one({"_id": "lock"})["expires_at"]
    minute = timedelta(seconds=60)
    assert before + minute <= expires_at <= now(history) + minute


def test_one_failed_renewal_does_not_cost_the_lock() -> None:
    assert 2 * lock_module.RENEW_SECONDS < lock_module.LEASE_SECONDS


def test_an_expired_lock_is_taken_over(history: Collection) -> None:
    killed, new = Lock(history), Lock(history)
    killed._acquire()
    history.update_one({"_id": "lock"}, [{"$set": {"expires_at": {"$add": ["$$NOW", -1000]}}}])
    with new.hold():
        assert not killed.renew()
        killed._release()  # It may wake up again, but the lock is not its own any more.
        assert new.renew()


def test_an_expired_lock_that_nobody_took_can_be_renewed(history: Collection) -> None:
    lock = Lock(history)
    with lock.hold():
        history.update_one({"_id": "lock"}, {"$set": {"expires_at": datetime(2018, 1, 1)}})
        assert lock.renew()
        assert history.find_one({"_id": "lock"})["expires_at"] > now(history)


def test_it_has_no_field_that_makes_it_look_like_a_batch(history: Collection) -> None:
    with Lock(history).hold():
        assert set(history.find_one()) == {"_id", "owner", "host", "pid", "expires_at"}


def test_it_is_renewed_in_the_background_also_after_an_error(
    history: Collection, monkeypatch: pytest.MonkeyPatch, wait_until
) -> None:
    monkeypatch.setattr(lock_module, "RENEW_SECONDS", 0.02)
    renew = Lock.renew
    attempts = []

    def fails_twice(lock: Lock) -> bool:
        attempts.append(threading.current_thread())
        if len(attempts) <= 2:
            raise AutoReconnect("connection closed")
        return renew(lock)

    monkeypatch.setattr(Lock, "renew", fails_twice)
    with Lock(history).hold():
        first = history.find_one({"_id": "lock"})["expires_at"]
        wait_until(lambda: history.find_one({"_id": "lock"})["expires_at"] > first)
        [thread] = set(attempts)
        assert thread.daemon
    thread.join(timeout=10)
    assert not thread.is_alive()


def test_an_unreachable_server_does_not_hide_the_error_of_the_run(
    mongo_uri: str, history: Collection, capsys: pytest.CaptureFixture[str]
) -> None:
    client = MongoClient(mongo_uri)
    lock = Lock(client[history.database.name][history.name])
    with pytest.raises(RuntimeError, match="the real error"), lock.hold():
        client.close()
        raise RuntimeError("the real error")
    assert "It expires by itself within a minute." in capsys.readouterr().err
