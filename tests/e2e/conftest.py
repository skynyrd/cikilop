"""Black-box tests of the `cikilop` command, the docker image and ciki.sh.

A test writes migration files into a temporary folder, starts cikilop as a subprocess, and looks at
the exit code, the output and above all at the database.

    CIKILOP_TEST_MONGO_URI=mongodb://127.0.0.1:27017 pytest tests/e2e
    CIKILOP_TEST_MONGO_URI=… CIKILOP_TEST_IMAGE=cikilop:test pytest tests/e2e   # + docker, ciki.sh
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from pymongo import MongoClient

NOBODY_LISTENS_HERE = "mongodb://127.0.0.1:1/?serverSelectionTimeoutMS=300"

# Every call leaves a trace in the application's database: a test sees what ran and in which order.
SCRIPT = """\
{top}
DB = "{db}"


def success(client):
    client[DB].journal.insert_one({{"call": "+{name}"}})
{success}


def fail(client):
    client[DB].journal.insert_one({{"call": "-{name}"}})
{fail}
"""

# Without MongoDB: a signal in the middle of a PyMongo call can block that call for good.
WAIT_FOR_GATE = """
import pathlib, time
pathlib.Path(__file__).with_name("waiting").touch()
while not pathlib.Path(__file__).with_name("gate").exists():
    time.sleep(0.02)
"""

# It touches "alone" as soon as nothing else is left of the process: Python waits for this thread.
LEAVE_A_THREAD = """
import pathlib, threading, time
def work():
    folder = pathlib.Path(__file__).parent
    while threading.main_thread().is_alive():
        time.sleep(0.02)
    (folder / "alone").touch()
    while not (folder / "gate").exists():
        time.sleep(0.02)
    (folder / "done").touch()
threading.Thread(target=work).start()
"""


@dataclass
class Result:
    exit_code: int
    stdout: str
    stderr: str
    calls: list[str]
    """What this run called: "+01-a" is success() of 01-a.py, "-01-a" is its fail()."""

    @property
    def output(self) -> str:
        return self.stdout + self.stderr

    @property
    def error(self) -> str:
        """The one `Error: …` line that every failure ends with."""
        lines = [line for line in self.stderr.splitlines() if line.startswith("Error: ")]
        assert len(lines) == 1, f"expected one Error line on stderr\n{self}"
        return lines[0]


class Run:
    """A started process."""

    def __init__(
        self, project: Project, command: list[str], env: dict[str, str], cwd: Path, stdout: int
    ) -> None:
        self._project = project
        self._calls_before = len(project.calls)
        self.process = subprocess.Popen(
            command,
            env=env,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="backslashreplace",
            start_new_session=True,  # so that kill() reaches the children of a script, too
        )

    def wait_until(self, condition: Callable[[], Any]) -> None:
        deadline = time.monotonic() + 30
        while not condition():
            assert self.process.poll() is None, self.finish(exit_code=None)
            assert time.monotonic() < deadline, "waited too long"
            time.sleep(0.02)

    def wait_until_at_gate(self) -> None:
        """Wait until the script that waits for the gate does so."""
        self.wait_until((self._project.folder / "waiting").exists)

    def wait_until_only_a_thread_is_left(self) -> None:
        self.wait_until((self._project.folder / "alone").exists)

    def finish(self, exit_code: int | None = 0, timeout: int = 30) -> Result:
        """Wait for the end and check the exit code (None: whatever it is)."""
        stdout, stderr = self.process.communicate(timeout=timeout)
        calls = self._project.calls[self._calls_before :]
        result = Result(self.process.returncode, stdout or "", stderr, calls)
        if exit_code is not None:
            assert result.exit_code == exit_code, f"\n{result.stdout}\n{result.stderr}"
        if exit_code == 1:
            assert result.error
        return result

    def kill(self) -> None:
        if self.process.poll() is None:
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.communicate()


class Project:
    """A folder with a config file and migration files, and the two databases they work with."""

    def __init__(self, root: Path, uri: str, command: str) -> None:
        suffix = uuid4().hex[:12]
        self.root = root
        self.uri = uri
        self.command = [command]
        self.config = root / "config.json"
        self.folder = root / "migrations"
        self.folder.mkdir()
        self.app_db = f"cikilop_e2e_app_{suffix}"
        self.history_db = f"cikilop_e2e_history_{suffix}"
        self.history_collection = "migration_list"
        self.online = uri != NOBODY_LISTENS_HERE
        self.client: MongoClient[dict[str, Any]] = MongoClient(uri, tz_aware=True, connect=False)
        self.write_config({"local": self.settings()})
        self._runs: list[Run] = []

    # Files

    def settings(self, **changes: Any) -> dict[str, Any]:
        """One environment of the config file. A change to None removes the field."""
        settings = {
            "mongo_uri": self.uri,
            "migrations_db_name": self.history_db,
            "migrations_coll_name": self.history_collection,
        } | changes
        return {key: value for key, value in settings.items() if value is not None}

    def write_config(self, config: Any, encoding: str = "utf-8") -> None:
        self.config.write_text(json.dumps(config), encoding=encoding)

    def files(self, *names: str) -> None:
        """Write ordinary migration files."""
        for name in names:
            self.script(name)

    def script(self, name: str, *, success: str = "", fail: str = "", top: str = "") -> None:
        """Write a migration file that does something besides leaving its trace."""
        source = SCRIPT.format(
            db=self.app_db,
            name=name,
            top=top,
            success=textwrap.indent(success, "    "),
            fail=textwrap.indent(fail, "    "),
        )
        self.raw(f"{name}.py", source)

    def raw(self, file_name: str, source: str) -> None:
        path = self.folder / file_name
        path.parent.mkdir(exist_ok=True)
        path.write_text(source, encoding="utf-8")

    def tree(self) -> dict[str, bytes | None]:
        """Everything in the folder, to see whether something was written into it."""
        return {
            str(path.relative_to(self.root)): path.read_bytes() if path.is_file() else None
            for path in self.root.rglob("*")
        }

    def open_gate(self) -> None:
        """Let the scripts go on that WAIT_FOR_GATE."""
        (self.folder / "gate").touch()

    # Processes

    def start(
        self,
        *args: str,
        env: dict[str, str] | None = None,
        cwd: Path | None = None,
        command: list[str] | None = None,
        stdout: int = subprocess.PIPE,
    ) -> Run:
        ours = ("CIKILOP_", "PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX")
        clean = {
            key: value
            for key, value in os.environ.items()
            if key != "env" and not key.startswith(ours)
        }
        run = Run(
            self, [*(command or self.command), *args], clean | (env or {}), cwd or self.root, stdout
        )
        self._runs.append(run)
        return run

    def run(self, *args: str, exit_code: int | None = 0, **where: Any) -> Result:
        """Run cikilop in the project folder, where it finds everything without options."""
        return self.start(*args, **where).finish(exit_code)

    # Application data

    @property
    def calls(self) -> list[str]:
        """What all the runs together called, in order."""
        if not self.online:
            return []
        return [
            entry["call"] for entry in self.client[self.app_db].journal.find().sort("$natural", 1)
        ]

    # History

    @property
    def documents(self) -> list[dict[str, Any]]:
        """The stored batches, oldest first."""
        found = self.client[self.history_db][self.history_collection].find({"_id": {"$ne": "lock"}})
        return list(found.sort([("created_at", 1), ("_id", 1)]))

    @property
    def batches(self) -> list[tuple[list[str], list[str], str]]:
        """The same in short: (applied, undone, "open" or "reverted")."""
        return [
            (
                batch["migration_items"],
                batch.get("reverted_items", []),
                "reverted" if batch["is_reverted"] else "open",
            )
            for batch in self.documents
        ]

    def seed(
        self,
        *names: str,
        undone: tuple[str, ...] = (),
        reverted: bool = False,
        at: datetime | None = None,
    ) -> None:
        """Store a batch of an earlier run. Without `undone` it is exactly what 1.x wrote."""
        at = at or datetime.now(UTC) - timedelta(days=1) + timedelta(minutes=len(self.documents))
        batch = {
            "migration_items": list(names),
            "is_reverted": reverted,
            "created_at": at,
            "updated_at": at,
        }
        if undone:
            batch["reverted_items"] = list(undone)
        self.client[self.history_db][self.history_collection].insert_one(batch)

    @property
    def lock(self) -> dict[str, Any] | None:
        return self.client[self.history_db][self.history_collection].find_one({"_id": "lock"})

    def set_lock(self, **fields: Any) -> None:
        self.client[self.history_db][self.history_collection].update_one(
            {"_id": "lock"}, {"$set": fields}, upsert=True
        )

    def server_time(self) -> datetime:
        return self.client.admin.command("hello")["localTime"].replace(tzinfo=UTC)

    def close(self) -> None:
        for run in self._runs:
            run.kill()
        if self.online:
            self.client.drop_database(self.app_db)
            self.client.drop_database(self.history_db)
        self.client.close()


@pytest.fixture(scope="session")
def cikilop() -> str:
    search_path = os.pathsep.join([str(Path(sys.executable).parent), os.environ.get("PATH", "")])
    command = shutil.which("cikilop", path=search_path)
    if command is None:
        pytest.fail("the `cikilop` command is not installed in this environment (pip install -e .)")
    return command


@pytest.fixture
def project(
    tmp_path: Path, mongo_uri: str, mongo: MongoClient[Any], cikilop: str
) -> Iterator[Project]:
    project = Project(tmp_path, mongo_uri, cikilop)
    yield project
    project.close()


@pytest.fixture
def offline_project(tmp_path: Path, cikilop: str) -> Iterator[Project]:
    """For everything that has to be noticed before MongoDB is needed."""
    project = Project(tmp_path, NOBODY_LISTENS_HERE, cikilop)
    yield project
    project.close()


@pytest.fixture
def wait_for_gate() -> str:
    """The body of a script that does not end before `project.open_gate()`."""
    return WAIT_FOR_GATE


@pytest.fixture
def leave_a_thread() -> str:
    """The body of a script that ends, but its thread does not before `project.open_gate()`."""
    return LEAVE_A_THREAD


WRONG_CLOCK = """
import datetime
import time

real_time = time.time
time.time = lambda: real_time() + {seconds}


class WrongDatetime(datetime.datetime):
    @classmethod
    def now(cls, tz=None):
        return cls.fromtimestamp(time.time(), tz)

    @classmethod
    def utcnow(cls):
        return cls.now(datetime.UTC).replace(tzinfo=None)


datetime.datetime = WrongDatetime
"""


@pytest.fixture
def patched_python(tmp_path_factory: pytest.TempPathFactory) -> Callable[[str], dict[str, str]]:
    """The environment of a Python that executes some code of ours when it starts."""

    def environment(source: str) -> dict[str, str]:
        folder = tmp_path_factory.mktemp("site")
        (folder / "sitecustomize.py").write_text(source)
        return {"PYTHONPATH": os.pathsep.join([str(folder), os.environ.get("PYTHONPATH", "")])}

    return environment


@pytest.fixture
def wrong_clock(patched_python: Callable[[str], dict[str, str]]) -> Callable[[int], dict[str, str]]:
    """The environment of a Python on a machine whose clock is some hours off."""
    return lambda hours: patched_python(WRONG_CLOCK.format(seconds=hours * 3600))
