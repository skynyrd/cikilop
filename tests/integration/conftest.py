import json
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from textwrap import dedent
from typing import Any

import pytest
from pymongo import MongoClient
from pymongo.database import Database
from pymongo.monitoring import CommandListener

from cikilop.cli import main


@dataclass
class Result:
    code: int
    out: str
    err: str


class Project:
    """What a user has: a config file, a folder with migration files, and a database."""

    def __init__(
        self, path: Path, database: Database, uri: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self.path = path
        self.database = database
        self.history = database["migration_list"]
        self.folder = path / "migrations"
        self.folder.mkdir()
        self.processes: list[subprocess.Popen[str]] = []
        self.listeners: list[CommandListener] = []  # for the clients of run()
        self.open_clients: list[MongoClient] = []  # what run() has not closed
        self._capsys = capsys
        self.use_uri(uri)

    def connect(self, uri: str) -> MongoClient:
        project = self

        class WatchedClient(MongoClient):
            def close(self) -> None:
                super().close()
                project.open_clients = [
                    other for other in project.open_clients if other is not self
                ]

        client = WatchedClient(uri, event_listeners=self.listeners)
        self.open_clients.append(client)
        return client

    def use_uri(self, uri: str) -> None:
        names = {
            "migrations_db_name": self.database.name,
            "migrations_coll_name": self.history.name,
        }
        config = {"local": {"mongo_uri": uri, **names}}
        (self.path / "config.json").write_text(json.dumps(config))

    def add(self, *names: str, success: str = "", fail: str = "") -> None:
        """Add files that write `+name` and `-name` to the log, and then do what is given here.

        The code can use `client`, `database`, `history` and `log(text)`.
        """
        for name in names:
            source = f"""\
                def prepare(client):
                    global database, history, log
                    database = client[{self.database.name!r}]
                    history = database[{self.history.name!r}]
                    log = lambda text: database.log.insert_one({{"text": text}})

                def success(client):
                    prepare(client)
                    log({f"+{name}"!r})
                    {success or "pass"}

                def fail(client):
                    prepare(client)
                    log({f"-{name}"!r})
                    {fail or "pass"}
                """
            (self.folder / f"{name}.py").write_text(dedent(source))

    def remove(self, *names: str) -> None:
        for name in names:
            (self.folder / f"{name}.py").unlink()

    @property
    def _options(self) -> list[str]:
        return ["-c", str(self.path / "config.json"), "-m", str(self.folder)]

    def run(self, *arguments: str) -> Result:
        """Run the command line in this process."""
        self._capsys.readouterr()
        with pytest.raises(SystemExit) as caught:
            main([*self._options, *arguments])
        result = Result(caught.value.code, *self._capsys.readouterr())
        assert "Traceback" not in result.out
        return result

    def start(self, *arguments: str) -> subprocess.Popen[str]:
        """Start the command line in a process of its own."""
        process = subprocess.Popen(
            [sys.executable, "-m", "cikilop", *self._options, *arguments],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.processes.append(process)
        return process

    def read_log(self) -> list[str]:
        """What the files did since the last call, in this order."""
        texts = [entry["text"] for entry in self.database.log.find().sort("$natural", 1)]
        self.database.log.delete_many({})
        return texts

    @property
    def batches(self) -> list[dict[str, Any]]:
        """The history without the lock, oldest first, without the ids and dates."""
        batches = self.history.find({"_id": {"$ne": "lock"}}, {"_id": 0}).sort("created_at", 1)
        return [
            {name: value for name, value in batch.items() if not name.endswith("_at")}
            for batch in batches
        ]

    @property
    def is_locked(self) -> bool:
        return self.history.count_documents({"_id": "lock"}) > 0


@pytest.fixture
def project(
    tmp_path: Path,
    database: Database,
    mongo_uri: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Project]:
    project = Project(tmp_path, database, mongo_uri, capsys)
    monkeypatch.setattr("cikilop.store.MongoClient", project.connect)
    yield project
    for client in project.open_clients:
        client.close()
    for process in project.processes:
        process.kill()
        process.communicate()


@pytest.fixture
def wait_until() -> Callable[[Callable[[], object]], None]:
    def wait_until(condition: Callable[[], object]) -> None:
        deadline = time.monotonic() + 20
        while not condition():
            assert time.monotonic() < deadline, "waited too long"
            time.sleep(0.02)

    return wait_until
