"""What is recorded when something fails, and where the next run goes on."""

import pytest

FINE = "def success(client): pass\ndef fail(client): pass\n"

# Legal, and the chain of causes has no end: the first error is its own cause, the next two are
# the cause of each other.
ITS_OWN_CAUSE = "error = RuntimeError('boom')\nraise error from error"
CAUSE_EACH_OTHER = """
error, other = RuntimeError('boom'), ValueError('bang')
other.__cause__ = error
raise error from other
"""

UNUSABLE_FILES = {
    "syntax error": ("def success(client:\n", "SyntaxError"),
    "import error": ("import no_such_module\n" + FINE, "no_such_module"),
    "its own cause": (ITS_OWN_CAUSE, "RuntimeError: boom"),
    "exit at import": ("import sys\nsys.exit(0)\n" + FINE, ""),
    "no success": ("def fail(client): pass", "success"),
    "no fail": ("def success(client): pass", "fail"),
    "success is not a function": ("success = 1\ndef fail(client): pass", "success"),
    "async success": ("async def success(client): pass\ndef fail(client): pass", "success"),
    "async fail": ("def success(client): pass\nasync def fail(client): pass", "fail"),
    "generator": ("def success(client):\n    yield\ndef fail(client): pass", "success"),
    "async generator": ("async def success(client):\n    yield\ndef fail(client): pass", "success"),
}


@pytest.mark.parametrize(("source", "shown"), UNUSABLE_FILES.values(), ids=UNUSABLE_FILES)
def test_an_unusable_file_is_noticed_before_anything_runs(project, source, shown):
    project.files("01-old", "02-good")
    project.raw("03-bad.py", source)
    project.seed("01-old")

    result = project.run(exit_code=1)

    assert result.calls == []
    assert "03-bad" in result.error
    assert shown in result.output
    assert project.lock is None
    # The failed run is a batch of its own, so that --revert does not reach back to the healthy one.
    assert project.batches == [(["01-old"], [], "open"), ([], [], "open")]
    assert project.run("--revert").calls == []
    assert project.batches == [(["01-old"], [], "open"), ([], [], "reverted")]
    assert project.lock is None


@pytest.mark.parametrize(
    "body",
    [
        "raise RuntimeError('boom')",
        "import sys; sys.exit(0)",
        "import sys; sys.exit()",
        "raise SystemExit('boom')",
        pytest.param(ITS_OWN_CAUSE, id="its own cause"),
        pytest.param(CAUSE_EACH_OTHER, id="cause each other"),
    ],
)
def test_the_first_file_fails(project, body):
    project.files("01-old", "03-c")
    project.script("02-bad", success=body)
    project.seed("01-old")

    result = project.run(exit_code=1)

    assert result.calls == ["+02-bad"]
    assert "02-bad" in result.error
    assert project.lock is None
    assert project.batches == [(["01-old"], [], "open"), ([], [], "open")]
    assert project.run("--revert").calls == []
    assert project.batches == [(["01-old"], [], "open"), ([], [], "reverted")]


@pytest.fixture
def third_file_fails(project):
    """01-old is from an earlier run; 02-b and 03-c were applied, 04-d failed, 05-e never ran."""
    project.files("01-old", "02-b", "03-c", "05-e")
    project.script("04-d", success="raise RuntimeError('boom')")
    project.seed("01-old")

    result = project.run(exit_code=1)

    assert result.calls == ["+02-b", "+03-c", "+04-d"]
    assert "Traceback" in result.output
    assert "RuntimeError: boom" in result.output
    for part in ["04-d", "02-b", "03-c", "--revert"]:
        assert part in result.error
    assert "05-e" not in result.output
    assert project.batches == [(["01-old"], [], "open"), (["02-b", "03-c"], [], "open")]
    assert project.lock is None
    return project


def test_the_next_run_continues_after_a_failure(third_file_fails):
    project = third_file_fails
    project.files("04-d")

    assert project.run().calls == ["+04-d", "+05-e"]
    assert project.batches == [
        (["01-old"], [], "open"),
        (["02-b", "03-c"], [], "open"),
        (["04-d", "05-e"], [], "open"),
    ]


def test_revert_after_a_failure_undoes_only_what_that_run_applied(third_file_fails):
    project = third_file_fails

    assert project.run("--revert").calls == ["-03-c", "-02-b"]
    assert project.batches == [
        (["01-old"], [], "open"),
        (["02-b", "03-c"], ["03-c", "02-b"], "reverted"),
    ]


def test_failing_again_and_again_leaves_one_batch(project):
    project.raw("01-a.py", "import no_such_module")
    project.run(exit_code=1)
    [first] = project.documents
    project.run(exit_code=1)
    [second] = project.documents
    assert second["_id"] == first["_id"]
    assert second["created_at"] > first["created_at"]

    project.files("01-a")
    assert project.run().calls == ["+01-a"]
    assert project.batches == [(["01-a"], [], "open")]


@pytest.mark.parametrize(
    "body",
    [
        "raise RuntimeError('boom')",
        "import sys; sys.exit(0)",
        pytest.param(ITS_OWN_CAUSE, id="its own cause"),
        # What the README of 1.x taught. PyMongo 4 has no remove().
        "client[DB]['people'].remove({'_id': 1})",
    ],
)
def test_a_revert_that_fails_halfway_is_continued(project, body):
    project.files("01-a", "03-c", "04-d")
    project.script("02-b", fail=body)
    project.seed("01-a", "02-b", "03-c", "04-d")

    result = project.run("--revert", exit_code=1)

    assert result.calls == ["-04-d", "-03-c", "-02-b"]
    for name in ["02-b", "03-c", "04-d"]:
        assert name in result.error
    assert project.batches == [(["01-a", "02-b", "03-c", "04-d"], ["04-d", "03-c"], "open")]
    assert project.lock is None

    project.files("02-b")
    (project.folder / "04-d.py").unlink()  # already undone, so it is not needed any more
    assert project.run("--revert").calls == ["-02-b", "-01-a"]
    assert project.batches == [
        (["01-a", "02-b", "03-c", "04-d"], ["04-d", "03-c", "02-b", "01-a"], "reverted")
    ]


def test_migrate_after_half_a_revert(project):
    project.files("01-a", "02-b", "03-c")
    project.seed("01-a", "02-b", "03-c", undone=("03-c",))

    assert project.run().calls == ["+03-c"]
    assert project.batches == [(["01-a", "02-b", "03-c"], ["03-c"], "open"), (["03-c"], [], "open")]
    assert project.run("--revert").calls == ["-03-c"]
    assert project.run("--revert").calls == ["-02-b", "-01-a"]


def test_revert_refuses_when_files_are_missing(project):
    project.files("00-old", "02-b", "04-d")
    project.seed("00-old")
    project.seed("01-a", "02-b", "03-c", "04-d")
    history = project.documents

    result = project.run("--revert", exit_code=1)

    assert result.calls == []
    assert "01-a" in result.error
    assert "03-c" in result.error
    assert "Traceback" not in result.output
    assert project.documents == history
    assert project.lock is None


def test_revert_checks_all_files_before_it_undoes_the_first(project):
    project.files("02-b")
    project.raw("01-a.py", "def success(client): pass")
    project.seed("01-a", "02-b")
    history = project.documents

    result = project.run("--revert", exit_code=1)

    assert result.calls == []
    assert "01-a" in result.error
    assert project.documents == history


@pytest.mark.parametrize(
    ("args", "frozen_field", "called"),
    [([], "migration_items", "+01-a"), (["--revert"], "reverted_items", "-02-b")],
)
def test_a_file_that_ran_but_cannot_be_recorded(project, args, frozen_field, called):
    # The script makes the history refuse the update that would record it.
    freeze = f"""
client["{project.history_db}"].command(
    "collMod",
    "{project.history_collection}",
    validator={{"{frozen_field}.0": {{"$exists": False}}}},
)"""
    project.script("01-a", success=freeze)
    project.script("02-b", fail=freeze)
    if args:
        project.seed("01-a", "02-b")

    result = project.run(*args, exit_code=1)

    assert result.calls == [called], "it stops at once"
    assert called[1:] in result.error
    assert project.lock is None
