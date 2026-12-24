from collections.abc import Callable
from datetime import datetime, timedelta

import pytest
from pymongo import MongoClient
from pymongo.database import Database
from pymongo.errors import PyMongoError
from pymongo.monitoring import CommandListener

from cikilop.config import Config
from cikilop.store import BatchClosedError, History


@pytest.fixture
def config(database: Database, mongo_uri: str) -> Config:
    return Config(mongo_uri, database.name, "migration_list")


@pytest.fixture
def history(mongo: MongoClient, config: Config) -> History:
    return History(mongo, config)


def add_1x_batch(history: History, day: int, *items: str, is_reverted: bool = False) -> None:
    date = datetime(2018, 3, day)
    history.collection.insert_one(
        {
            "migration_items": list(items),
            "is_reverted": is_reverted,
            "created_at": date,
            "updated_at": date,
        }
    )


def test_reads_the_documents_of_1x(history: History) -> None:
    add_1x_batch(history, 3, "03-c", "04-d")
    add_1x_batch(history, 1, "01-a")
    add_1x_batch(history, 4, "05-e", is_reverted=True)
    add_1x_batch(history, 2, "02-b", is_reverted=True)
    assert history.applied() == {
        "01-a": datetime(2018, 3, 1),
        "03-c": datetime(2018, 3, 3),
        "04-d": datetime(2018, 3, 3),
    }
    assert history.last_batch().to_undo == ["04-d", "03-c"]


def test_a_new_batch_is_the_last_one(history: History) -> None:
    add_1x_batch(history, 1, "01-a")
    batch_id = history.open_batch()
    assert history.last_batch().id == batch_id
    assert history.last_batch().to_undo == []


def test_the_id_decides_between_batches_of_the_same_millisecond(history: History) -> None:
    for name in ("01-a", "02-b", "03-c"):
        add_1x_batch(history, 1, name)
    assert history.last_batch().to_undo == ["03-c"]


def test_a_file_is_applied_until_it_is_reverted(history: History) -> None:
    batch_id = history.open_batch()
    history.record_applied(batch_id, "01-a")
    history.record_applied(batch_id, "02-b")
    assert set(history.applied()) == {"01-a", "02-b"}
    assert history.last_batch().to_undo == ["02-b", "01-a"]

    history.record_reverted(batch_id, "02-b", is_last=False)
    assert set(history.applied()) == {"01-a"}
    assert history.last_batch().to_undo == ["01-a"]

    history.record_reverted(batch_id, "01-a", is_last=True)
    assert history.applied() == {}
    assert history.last_batch() is None


def test_every_change_updates_the_date(history: History) -> None:
    batch_id = history.open_batch()
    long_ago = datetime(2018, 1, 1)
    changes = [
        lambda: history.record_applied(batch_id, "01-a"),
        lambda: history.record_reverted(batch_id, "01-a", is_last=False),
        lambda: history.close_batch(batch_id),
    ]
    for change in changes:
        dates = {"created_at": long_ago, "updated_at": long_ago}
        history.collection.update_one({"_id": batch_id}, {"$set": dates})
        change()
        [batch] = history.collection.find()
        assert batch["created_at"] == long_ago
        assert batch["updated_at"] > long_ago + timedelta(days=1)


def test_a_batch_that_is_closed_or_gone_is_an_error(history: History) -> None:
    batch_id = history.open_batch()
    history.close_batch(batch_id)
    with pytest.raises(BatchClosedError):
        history.record_applied(batch_id, "01-a")
    history.collection.drop()
    with pytest.raises(PyMongoError, match="gone"):
        history.record_applied(batch_id, "01-a")
    assert history.collection.count_documents({}) == 0


# Options of the URI


class Recorder(CommandListener):
    def __init__(self) -> None:
        self.commands: list[str] = []

    def started(self, event) -> None:
        self.commands.append(repr(event.command))

    def succeeded(self, event) -> None:
        pass

    def failed(self, event) -> None:
        pass


def test_the_clock_of_the_client_does_not_matter(mongo_uri: str, config: Config) -> None:
    recorder = Recorder()
    with MongoClient(mongo_uri, event_listeners=[recorder]) as client:
        history = History(client, config)
        batch_id = history.open_batch()
        history.record_applied(batch_id, "01-a")
        history.record_reverted(batch_id, "01-a", is_last=True)
    assert len([command for command in recorder.commands if "migration_list" in command]) == 3
    assert not [command for command in recorder.commands if "datetime" in command]


@pytest.fixture
def add_to_uri(project, mongo_uri: str) -> Callable[[str], None]:
    def add_to_uri(options: str) -> None:
        project.use_uri(f"{mongo_uri}{'&' if '?' in mongo_uri else '/?'}{options}")

    return add_to_uri


# These files do not use the database: with the URI of the test they could not read from it, and an
# unacknowledged write could arrive after the end of the test and create the database again.
EMPTY_FILE = "def success(client): pass\ndef fail(client): pass\n"


def test_reads_go_to_the_primary(project, add_to_uri) -> None:
    # Fails on a replica set without a secondary; a standalone server ignores the preference.
    add_to_uri("readPreference=secondary&serverSelectionTimeoutMS=2000")
    (project.folder / "01-a.py").write_text(EMPTY_FILE)
    for action in ("migrate", "migrate", "status", "revert"):
        assert project.run(action).code == 0


def test_the_lock_works_with_unacknowledged_writes(project, add_to_uri) -> None:
    add_to_uri("w=0")
    (project.folder / "01-a.py").write_text(EMPTY_FILE)
    lock = {"_id": "lock", "owner": "them", "expires_at": datetime(9999, 1, 1)}
    project.history.insert_one(lock)
    assert "Another cikilop run" in project.run().err
    project.history.delete_one({"_id": "lock"})
    assert project.run().code == 0
    assert [batch["migration_items"] for batch in project.batches] == [["01-a"]]


def test_the_write_concern_of_the_uri_is_used(mongo_uri: str, config: Config) -> None:
    with MongoClient(mongo_uri, w=1, journal=True) as client:
        concern = History(client, config).collection.write_concern
    assert concern.document == {"w": 1, "j": True}
