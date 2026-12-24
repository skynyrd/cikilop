import os
import signal
import sys
from collections.abc import Iterator
from uuid import uuid4

import pytest
from pymongo import MongoClient
from pymongo.database import Database

from cikilop import signals


@pytest.fixture(autouse=True)
def clean_process(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run without the settings of the developer, and undo what cikilop does to its process."""
    for name in ("CIKILOP_CONFIG", "CIKILOP_MIGRATIONS", "CIKILOP_ENV", "env", "CIKILOP_MONGO_URI"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("PYTHONUNBUFFERED", raising=False)
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "")
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(os, "fork", os.fork)
    monkeypatch.setattr(os, "_exit", sys.exit)  # The real one would end the whole test run.
    # Otherwise a signal that one test has left behind would interrupt the next one.
    for name, value in {"_handled": [], "_arrived": [], "_exit_code": None}.items():
        monkeypatch.setattr(signals, name, value)
    handlers = {number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM)}
    # A shell ignores SIGINT for a process that it starts in the background, e.g. `pytest &`.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    # If cikilop does not handle it, a test shall fail; by default it would end the whole test run.
    signal.signal(signal.SIGTERM, lambda number, frame: None)
    yield
    for number, handler in handlers.items():
        signal.signal(number, handler)
    for name in [name for name in sys.modules if name.split(".")[0] == "migrations"]:
        del sys.modules[name]


@pytest.fixture(scope="session")
def mongo_uri() -> str:
    uri = os.environ.get("CIKILOP_TEST_MONGO_URI")
    if not uri:
        pytest.skip(
            "needs a MongoDB: docker run --rm -d -p 27017:27017 mongo:9.0, "
            "then set CIKILOP_TEST_MONGO_URI=mongodb://127.0.0.1:27017"
        )
    return uri


@pytest.fixture(scope="session")
def mongo(mongo_uri: str) -> Iterator[MongoClient]:
    with MongoClient(mongo_uri, serverSelectionTimeoutMS=10_000) as client:
        client.admin.command("ping")
        yield client


@pytest.fixture
def database(mongo: MongoClient) -> Iterator[Database]:
    name = f"cikilop_test_{uuid4().hex[:12]}"
    yield mongo[name]
    mongo.drop_database(name)
