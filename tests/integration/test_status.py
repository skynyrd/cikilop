from datetime import datetime, timedelta

LAST_1X_RUN = datetime(2018, 6, 13, 12, 30, 45)


def states(out: str) -> list[list[str]]:
    """The lines of the list, split into the name and the state."""
    lines = out.splitlines()[1:-1]  # Without the environment and without what a revert would undo.
    return [line.split(maxsplit=1) for line in lines]


def test_every_known_file_is_listed_in_order(project) -> None:
    project.history.insert_one(
        {
            "migration_items": ["01-a", "9-gone", "12-gone", "no number"],
            "is_reverted": False,
            "created_at": LAST_1X_RUN,
            "updated_at": LAST_1X_RUN + timedelta(days=1),
        }
    )
    project.add("10-c", "01-a", "2-b")
    result = project.run("status")
    assert result.code == 0
    assert result.err == ""
    assert states(result.out) == [
        ["no", "number  applied 2018-06-13 12:30:45 UTC, but missing from the folder"],
        ["01-a", "applied 2018-06-13 12:30:45 UTC"],
        ["2-b", "pending"],
        ["9-gone", "applied 2018-06-13 12:30:45 UTC, but missing from the folder"],
        ["10-c", "pending"],
        ["12-gone", "applied 2018-06-13 12:30:45 UTC, but missing from the folder"],
    ]


def test_it_says_when_a_revert_would_refuse(project) -> None:
    project.add("01-a", "02-b", "03-c")
    project.run()
    project.remove("01-a", "03-c")
    missing = f"because {project.folder} does not contain 03-c.py, 01-a.py."
    assert project.run("status").out.endswith(f"\nA revert would refuse, {missing}\n")
    assert missing in project.run("revert").err


def test_it_announces_what_a_revert_really_does(project) -> None:
    def announced() -> str:
        return project.run("status").out.rpartition("A revert would undo: ")[2].strip()

    project.add("01-a", fail="raise ValueError")
    project.add("02-b", "03-c")
    assert announced() == "nothing"
    project.run()
    assert announced() == "03-c, 02-b, 01-a"
    project.run("--revert")
    assert announced() == "01-a"
    project.add("02-b", success="raise ValueError")
    project.run()
    assert announced() == "nothing"
    project.run("--revert")
    assert announced() == "01-a"


def test_a_reverted_file_is_pending(project) -> None:
    project.add("01-a")
    project.run()
    project.run("--revert")
    assert states(project.run("status").out) == [["01-a", "pending"]]


def test_it_only_reads_and_does_not_need_the_lock(project) -> None:
    project.add("01-a")
    project.run()
    project.history.insert_one({"_id": "lock", "owner": "them", "expires_at": datetime(9999, 1, 1)})
    (project.folder / "02-b.py").write_text("raise RuntimeError('status must not import files')")
    before = list(project.history.find())
    assert project.run("status").code == 0
    assert list(project.history.find()) == before


def test_no_file_is_known(project) -> None:
    result = project.run("status")
    assert result.code == 0
    assert result.out.splitlines()[1:] == [
        f"There are no migration files in {project.folder}.",
        "A revert would undo: nothing",
    ]
    assert project.database.list_collection_names() == []
