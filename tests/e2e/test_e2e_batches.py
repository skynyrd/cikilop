"""migrate and revert when nothing goes wrong: what runs, in which order, and what is remembered."""

import re
import sys
from datetime import UTC, datetime

import pytest

ALL_APPLIED = "All the migration files already applied, skipping..."


def test_the_first_run_applies_and_records_every_file(project):
    project.files("02-b", "01-a", "03-c")
    before = project.server_time()

    result = project.run()

    assert result.calls == ["+01-a", "+02-b", "+03-c"]
    assert re.findall("Migration file (.+) is going to be applied...", result.stdout) == [
        "01-a",
        "02-b",
        "03-c",
    ]
    assert re.search(r"(?<![\w-])3(?![\w-])", result.stdout), "the number of applied files"
    assert "\x1b" not in result.output, "no colors in a CI log"
    assert "Warning" not in result.output
    [batch] = project.documents
    assert set(batch) == {"_id", "migration_items", "is_reverted", "created_at", "updated_at"}
    assert batch["migration_items"] == ["01-a", "02-b", "03-c"]
    assert batch["is_reverted"] is False
    assert before <= batch["created_at"] <= batch["updated_at"] <= project.server_time()
    assert project.lock is None


def test_the_second_run_does_nothing(project):
    project.files("01-a", "02-b")
    project.run()
    history = project.documents

    result = project.run("migrate")

    assert result.calls == []
    assert ALL_APPLIED in result.stdout
    assert project.documents == history


def test_revert_goes_back_batch_by_batch_until_nothing_is_left(project):
    project.files("02-b", "03-c")
    assert project.run().calls == ["+02-b", "+03-c"]
    project.files("01-late", "10-d", "09-e")
    assert project.run().calls == ["+01-late", "+09-e", "+10-d"]
    first, second = project.documents

    result = project.run("--revert")

    assert result.calls == ["-10-d", "-09-e", "-01-late"]
    assert re.findall("REVERT: Migration file (.+) is going to be reverted...", result.stdout) == [
        "10-d",
        "09-e",
        "01-late",
    ]
    untouched, reverted = project.documents
    assert untouched == first
    assert reverted.pop("reverted_items") == ["10-d", "09-e", "01-late"]
    assert reverted["updated_at"] > second["updated_at"]
    assert reverted == second | {"is_reverted": True, "updated_at": reverted["updated_at"]}

    assert project.run("--revert").calls == ["-03-c", "-02-b"]
    history = project.documents
    assert project.run("--revert").calls == []
    assert project.documents == history

    assert project.run().calls == ["+01-late", "+02-b", "+03-c", "+09-e", "+10-d"]
    assert project.batches[2:] == [(["01-late", "02-b", "03-c", "09-e", "10-d"], [], "open")]
    assert project.lock is None


@pytest.mark.parametrize(
    "args", [["revert"], ["revert", "--revert"], ["-e", "local", "--revert", "-c", "config.json"]]
)
def test_ways_to_ask_for_a_revert(project, args):
    project.files("01-a")
    project.seed("01-a")

    assert project.run(*args).calls == ["-01-a"]


def test_python_dash_m(project):
    project.files("01-a")

    assert project.run(command=[sys.executable, "-m", "cikilop"]).calls == ["+01-a"]


def test_order_is_by_number_and_then_by_name(project):
    names = [
        "1-z",
        "02-b",
        "2-a",
        "2-c",
        "03",
        "4-v1.2-index",
        "4-v1.3",
        "5-with space",
        "6-ğüş",
        "10-a",
        "20261224-x",
    ]
    project.files(*reversed(names))

    assert project.run().calls == [f"+{name}" for name in names]
    assert project.batches == [(names, [], "open")]
    assert project.run("--revert").calls == [f"-{name}" for name in reversed(names)]


def test_revert_follows_the_recorded_order_not_the_numbers(project):
    project.files("01-late", "02-b", "03-c")
    project.seed("02-b", "03-c", "01-late")

    assert project.run("--revert").calls == ["-01-late", "-03-c", "-02-b"]


def test_history_written_by_1x(project):
    project.files("01-a", "02-b", "03-c", "04-d")
    project.seed("01-a", "02-b", reverted=True, at=datetime(2018, 3, 1, tzinfo=UTC))
    project.seed("01-a", "02-b", at=datetime(2018, 3, 2, tzinfo=UTC))
    project.seed("03-c", reverted=True, at=datetime(2018, 3, 3, tzinfo=UTC))
    old = project.documents

    assert project.run().calls == ["+03-c", "+04-d"]
    assert project.documents[:3] == old
    assert project.run("--revert").calls == ["-04-d", "-03-c"]
    assert project.run("--revert").calls == ["-02-b", "-01-a"]

    assert project.documents[1]["created_at"] == old[1]["created_at"]
    assert project.batches == [
        (["01-a", "02-b"], [], "reverted"),
        (["01-a", "02-b"], ["02-b", "01-a"], "reverted"),
        (["03-c"], [], "reverted"),
        (["03-c", "04-d"], ["04-d", "03-c"], "reverted"),
    ]


def test_the_last_batch_does_not_depend_on_the_clock_of_the_client(project, wrong_clock):
    project.files("01-a")
    project.run()
    project.files("02-b")
    project.run(env=wrong_clock(hours=-48))

    assert project.batches == [(["01-a"], [], "open"), (["02-b"], [], "open")]
    assert project.run("--revert").calls == ["-02-b"]


def test_history_is_read_from_the_primary(project):
    """A reader that lags behind would apply files again."""
    if "setName" not in project.client.admin.command("hello"):
        pytest.skip("needs a replica set")
    project.files("01-a")
    # There is no secondary in the test server, so any read that follows this preference fails.
    uri = f"{project.uri}&readPreference=secondary&serverSelectionTimeoutMS=2000"
    project.write_config({"local": project.settings(mongo_uri=uri)})

    assert project.run().calls == ["+01-a"]
    assert project.run("status").calls == []
    assert project.run("--revert").calls == ["-01-a"]
