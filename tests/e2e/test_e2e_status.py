"""`cikilop status` tells the truth and changes nothing."""

import re
from datetime import UTC, datetime


def names_in(result) -> list[str]:
    """The migrations as they are printed: first the list, then what a revert would undo."""
    return re.findall(r"\d\d-[a-z]+", result.stdout)


def state_of(name: str, result) -> str:
    return next(line for line in result.stdout.splitlines() if name in line).lower()


def test_every_state(project):
    project.files("01-first", "03-undone", "04-kept", "05-kept", "06-undone")
    project.raw("07-broken.py", "raise RuntimeError('status must not import anything')")
    project.seed("01-first", "02-lost", at=datetime(2021, 3, 4, 23, 30, tzinfo=UTC))
    project.seed("03-undone", reverted=True, at=datetime(2021, 5, 6, tzinfo=UTC))
    project.seed(
        "04-kept",
        "05-kept",
        "06-undone",
        undone=("06-undone",),
        at=datetime(2021, 7, 8, tzinfo=UTC),
    )
    files, history = project.tree(), project.documents

    result = project.run("status", env={"TZ": "Pacific/Kiritimati"})  # where it is already 5 March

    assert names_in(result) == [
        *["01-first", "02-lost", "03-undone", "04-kept", "05-kept", "06-undone", "07-broken"],
        *["05-kept", "04-kept"],
    ]
    assert "applied" in state_of("01-first", result)
    assert "2021-03-04" in state_of("01-first", result)
    assert "applied" in state_of("04-kept", result)
    assert "2021-07-08" in state_of("04-kept", result)
    assert "missing" in state_of("02-lost", result)
    for name in ["03-undone", "06-undone", "07-broken"]:
        assert "pending" in state_of(name, result)
    for name in ["01-first", "02-lost", "04-kept", "05-kept"]:
        assert "pending" not in state_of(name, result)
    assert result.calls == []
    assert project.documents == history
    assert project.lock is None
    assert project.tree() == files


def test_when_a_revert_would_refuse(project):
    project.files("00-old", "02-b", "04-d")
    project.seed("00-old")
    project.seed("01-lost", "02-b", "03-gone", "04-d")

    result = project.run("status")

    assert names_in(result)[:5] == ["00-old", "01-lost", "02-b", "03-gone", "04-d"]
    assert "A revert would undo" not in result.stdout
    last_line = result.stdout.splitlines()[-1]
    assert re.fullmatch(
        r"A revert would refuse, because .*migrations does not contain 03-gone\.py\W+01-lost\.py\.",
        last_line,
    )
    assert project.run("--revert", exit_code=1).calls == []


def test_before_the_first_run(project):
    project.files("02-b", "01-a")

    result = project.run("status")

    assert names_in(result) == ["01-a", "02-b"], "a revert would undo nothing"
    assert "pending" in state_of("01-a", result)
    assert project.history_db not in project.client.list_database_names()


def test_after_a_run_that_failed_before_it_applied_anything(project):
    project.files("01-a", "02-b")
    project.seed("01-a")
    project.seed()

    result = project.run("status")

    assert names_in(result) == ["01-a", "02-b"], "a revert would undo the failed run, not 01-a"
    assert "applied" in state_of("01-a", result)


def test_a_folder_without_migration_files(project):
    """Docker creates an empty one for a mistyped path."""
    project.raw("_helpers.py", "")
    for action in ["migrate", "status"]:
        result = project.run(action)
        assert re.search(r"There are no migration files in .*migrations\.", result.stdout)
    assert project.history_db not in project.client.list_database_names()

    project.seed("01-a", reverted=True)
    history = project.documents
    assert "There are no migration files in" in project.run().stdout
    assert project.documents == history


def test_a_folder_without_the_files_that_are_applied(project):
    project.seed("01-a", "02-b", "03-c")
    history = project.documents

    result = project.run(exit_code=1)

    assert re.search(r"no migration files in .*migrations", result.error)
    assert re.search(r"\b3\b", result.error), "how many are applied"
    assert "?" in result.error, "is it the right folder?"
    assert "Traceback" not in result.output
    assert project.documents == history
    assert project.lock is None
