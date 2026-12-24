"""Which files count as migrations, and what the code in them may do."""

import os
import sys
from pathlib import Path

import pytest


def test_which_files_count(project):
    project.files("01-a")
    for name in [
        "_helpers.py",
        "__init__.py",
        ".hidden.py",
        "notes.txt",
        "data.json",
        "02-b.py~",
        "02-b.py.bak",
    ]:
        project.raw(name, "")
    (project.folder / "._01-a.py").write_bytes(b"\x00\x05\x16\x07 macOS resource fork")
    project.raw("03-folder.py/04-nested.py", "raise RuntimeError('not a migration')")
    # A folder mounted from a Kubernetes ConfigMap contains links to files in a hidden folder.
    project.files("05-linked")
    (project.folder / "..data").mkdir()
    (project.folder / "05-linked.py").rename(project.folder / "..data" / "05-linked.py")
    (project.folder / "05-linked.py").symlink_to(Path("..data") / "05-linked.py")

    assert project.run().calls == ["+01-a", "+05-linked"]
    assert project.batches == [(["01-a", "05-linked"], [], "open")]


@pytest.mark.parametrize(
    "args", [[], ["--revert"], ["status"]], ids=["migrate", "revert", "status"]
)
def test_badly_named_files_are_an_error(project, args):
    bad_names = ["helpers.py", "add-users.py", "03-x.PY", "04_users.py", "1.5-x.py", "²-x.py"]
    project.files("01-a", "05-new")
    project.seed("01-a")
    for name in bad_names:
        project.raw(name, "")

    result = project.run(*args, exit_code=1)

    assert [name for name in bad_names if name not in result.error] == []
    assert "Traceback" not in result.output
    assert result.calls == []
    assert project.batches == [(["01-a"], [], "open")]
    assert project.lock is None


def test_names_that_1x_accepted(project):
    """They are in the histories of its users. A renamed file would be applied twice."""
    old = ["01 - add users", "20180501_1200-x"]
    new = ["2 -b", "20180502-y", "20180501_1300-z"]
    project.files(*old, *new)
    project.seed(*old)

    assert project.run().calls == [f"+{name}" for name in new], "in the order of int(name)"
    assert project.batches == [(old, [], "open"), (new, [], "open")]
    assert "pending" not in project.run("status").stdout
    assert project.run("--revert").calls == [f"-{name}" for name in reversed(new)]
    assert project.run("--revert").calls == [f"-{name}" for name in reversed(old)]


def test_a_name_that_mongodb_cannot_store(project):
    project.files("01-a")
    broken = os.fsencode(project.folder) + b"/02-m\xfcller.py"
    Path(os.fsdecode(broken)).write_text("def success(client): pass\ndef fail(client): pass")

    result = project.run(exit_code=None)

    assert result.calls == []
    assert project.batches == []
    assert "Traceback" not in result.output
    assert result.exit_code == 1
    assert "02-m" in result.error


@pytest.mark.parametrize("folder_name", ["migrations", "my changes.v2", "json"])
def test_helpers_in_any_folder(project, folder_name):
    project.folder = project.root / folder_name
    project.raw("__init__.py", "PACKAGE = 'package'")
    project.raw("_helpers.py", "EARLY = 'early'")
    project.raw("_late.py", "LATE = 'late'")
    project.raw("_lib/__init__.py", "")
    project.raw("_lib/tools.py", "TOOL = 'tool'")
    project.raw("data.json", "neighbour")
    project.script(
        "01-a",
        top="""
from __future__ import annotations
from dataclasses import dataclass
from pathlib import Path
from . import PACKAGE
from ._helpers import EARLY
from migrations._helpers import EARLY as SAME
from migrations._lib.tools import TOOL

@dataclass
class Fact:
    _id: str
""",
        success="""
from ._late import LATE
neighbour = Path(__file__).with_name("data.json").read_text()
facts = [PACKAGE, EARLY + SAME, TOOL, LATE, neighbour]
client[DB].facts.insert_many([vars(Fact(fact)) for fact in facts])
""",
    )
    files = project.tree()

    project.run("-m", folder_name)
    project.run("-m", folder_name, "--revert")

    facts = {fact["_id"] for fact in project.client[project.app_db].facts.find()}
    assert facts == {"package", "earlyearly", "tool", "late", "neighbour"}
    assert project.tree() == files, "nothing may be written into the folder, no __pycache__ either"


def test_the_current_directory_as_migrations_folder(project):
    project.raw("_helpers.py", "HELP = 1")
    project.script("01-a", top="from ._helpers import HELP\nfrom migrations._helpers import HELP")

    result = project.run("-m", ".", "-c", "../config.json", cwd=project.folder)

    assert result.calls == ["+01-a"]


def test_modules_next_to_the_folder(project):
    """1.x could import them. They must not get in the way of the installed ones."""
    (project.root / "company.py").write_text("NAME = 'ours'")
    (project.root / "json.py").write_text("raise RuntimeError('not the json of Python')")
    project.script(
        "01-a", top="import json\nimport company", success="assert company.NAME == 'ours'"
    )

    assert project.run().calls == ["+01-a"]


POOL = """
with multiprocessing.get_context("spawn").Pool(2) as pool:
    assert pool.map(double, [1, 2, 3]) == [2, 4, 6]
"""


@pytest.mark.parametrize(
    "command", [None, [sys.executable, "-m", "cikilop"]], ids=["cikilop", "-m"]
)
def test_a_script_with_worker_processes(project, command):
    double = "import multiprocessing\ndef double(n):\n    return 2 * n"
    project.script("01-a", top=double, success=POOL, fail=POOL)

    # A worker that cannot import the script is replaced by a new one, forever.
    assert project.run(command=command).calls == ["+01-a"]
    assert project.run("--revert", command=command).calls == ["-01-a"]


CHILD = """
import ctypes
import multiprocessing
import os
import signal
import time

context = multiprocessing.get_context("fork")

def report_and_wait(connection):
    connection.send(signal.getsignal(signal.SIGINT) is signal.default_int_handler)
    time.sleep(20)

def end():
    pass
"""


def test_a_forked_child_dies_from_sigterm(project):
    """Like the child of any other program: it does not inherit how cikilop handles signals."""
    project.script(
        "01-a",
        top=CHILD,
        success="""
here, there = context.Pipe()
child = context.Process(target=report_and_wait, args=(there,))
child.start()
assert here.recv(), "the child has another handler for SIGINT than Python's own"
child.terminate()
child.join()
assert child.exitcode == -signal.SIGTERM, child.exitcode
""",
    )

    assert project.run().stderr == ""


def test_a_forked_child_dies_from_a_sigterm_that_comes_very_early(project):
    """Before Python has done anything in the child: fork() itself waits there for the signal."""
    project.script(
        "01-a",
        top=CHILD,
        success="""
libc = ctypes.CDLL(None)
# The C library calls getchar() in the child before fork() returns: it waits for a byte on stdin.
at_fork = getattr(libc, "__register_atfork", None) or libc.pthread_atfork
at_fork(None, None, libc.getchar, None)
stdin, write_to_child = os.pipe()
os.dup2(stdin, 0)

child = context.Process(target=end)
child.start()
child.terminate()
os.write(write_to_child, b"go on")
child.join()
assert child.exitcode == -signal.SIGTERM, child.exitcode
""",
    )

    assert project.run().stderr == ""


def test_applied_files_are_not_imported_again(project):
    project.files("01-a", "02-b", "04-d")
    project.seed("01-a", "02-b")
    project.raw("01-a.py", "raise RuntimeError('needs a module that is gone')")

    assert project.run().calls == ["+04-d"]
    assert project.run("--revert").calls == ["-04-d"]


def test_every_call_gets_its_own_client_and_may_close_it(project):
    project.raw("_shared.py", "clients = []")
    remember = "from ._shared import clients\nclients.append(client)"
    project.script("01-a", success=f"{remember}\nclient.close()", fail="client.close()")
    project.script("02-b", success=remember, fail="client.close()")
    project.script(
        "03-c",
        success="""
from pymongo.errors import InvalidOperation
from ._shared import clients
assert client is not clients[0] and client is not clients[1]
try:
    clients[1].admin.command("ping")
except InvalidOperation:
    pass
else:
    raise AssertionError("the client of 02-b is still open")
""",
    )

    assert project.run().calls == ["+01-a", "+02-b", "+03-c"]
    assert project.run("--revert").calls == ["-03-c", "-02-b", "-01-a"]


def test_a_transaction_that_fails_leaves_nothing_behind(project):
    if "setName" not in project.client.admin.command("hello"):
        pytest.skip("transactions need a replica set")
    people = project.client[project.app_db].people
    people.insert_one({"_id": "before"})
    transaction = """
with client.start_session() as session, session.start_transaction():
    client[DB].people.delete_one({"_id": "before"}, session=session)
    client[DB].people.insert_one({"_id": "after"}, session=session)
"""
    project.script("01-a", success=transaction + "    raise RuntimeError('halfway')")

    project.run(exit_code=1)
    assert [person["_id"] for person in people.find()] == ["before"]
    assert project.batches == [([], [], "open")]

    project.script("01-a", success=transaction)
    project.run()
    assert [person["_id"] for person in people.find()] == ["after"]
    assert project.batches == [(["01-a"], [], "open")]
