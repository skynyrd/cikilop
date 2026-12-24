from pathlib import Path

import pytest
from click import ClickException

from cikilop.files import find_migrations, load_scripts

EMPTY = "def success(client): pass\ndef fail(client): pass\n"


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    # Not called `migrations`, because the name of the folder must not matter.
    folder = tmp_path / "db scripts"
    folder.mkdir()
    return folder


def create(folder: Path, *names: str) -> None:
    for name in names:
        (folder / name).write_text(EMPTY)


# Finding


@pytest.mark.parametrize("backwards", [False, True])
def test_order_is_by_number_then_by_name(
    folder: Path, monkeypatch: pytest.MonkeyPatch, backwards: bool
) -> None:
    create(folder, "10-a.py", "2-b.py", "03.py", "02-c.py", "02-a.py", "20261224-x.py")
    # 1.x ran equal numbers in the order in which the file system happened to list them.
    listing = sorted(folder.iterdir(), reverse=backwards)
    monkeypatch.setattr(Path, "iterdir", lambda self: iter(listing))
    assert find_migrations(folder) == ["02-a", "02-c", "2-b", "03", "10-a", "20261224-x"]


def test_the_number_is_what_1x_took_for_it(folder: Path) -> None:
    # Such names are in the histories of 1.x. After a rename the file would be applied again.
    create(folder, "20180501_1200-x.py", "2 -b.py", "01 - add users.py", "10-v1.2-c.py", "3-.py")
    assert find_migrations(folder) == [
        "01 - add users",
        "2 -b",
        "3-",
        "10-v1.2-c",
        "20180501_1200-x",
    ]


def test_a_name_that_mongodb_cannot_store_is_an_error(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # What Python makes of the bytes `01-m\xfcller.py`. Not every file system allows them.
    monkeypatch.setattr(Path, "iterdir", lambda self: iter([folder / "01-m\udcfcller.py"]))
    with pytest.raises(ClickException, match="UTF-8") as caught:
        find_migrations(folder)
    assert "01-m\udcfcller.py" in caught.value.message


def test_other_files_are_ignored(folder: Path) -> None:
    create(folder, "01-a.py", "__init__.py", "_helpers.py", "._01-a.py", ".hidden.py")
    create(folder, "README.md", "01-a.pyc", "02-b.py.bak", "03-c.json", "py")
    (folder / "__pycache__").mkdir()
    (folder / "04-d.py").mkdir()
    assert find_migrations(folder) == ["01-a"]


def test_every_badly_named_file_is_named(folder: Path) -> None:
    wrong = ["-1-x.py", "01_add.py", "03-x.PY", "1.5-x.py", "add-users.py", "helpers.py"]
    create(folder, "01-a.py", *wrong)
    with pytest.raises(ClickException) as caught:
        find_migrations(folder)
    assert f": {', '.join(wrong)}. " in caught.value.message
    assert "01-add-users.py" in caught.value.message
    assert "underscore" in caught.value.message
    assert "01-a.py" not in caught.value.message


def test_a_missing_folder_is_an_error(folder: Path) -> None:
    with pytest.raises(ClickException, match=r"nowhere: No such file or directory"):
        find_migrations(folder / "nowhere")


# Importing


@pytest.mark.parametrize("package", [".", "migrations."])
@pytest.mark.parametrize("init", [False, True])
def test_a_file_can_import_a_helper(folder: Path, package: str, init: bool) -> None:
    if init:
        (folder / "__init__.py").write_text("from ._helpers import greet\nready = True\n")
    (folder / "_helpers.py").write_text("def greet(client): return f'hello {client}'\n")
    (folder / "01-v1.2-a.py").write_text(
        f"from {package}_helpers import greet as success\n"
        "def fail(client):\n"
        "    import migrations\n"
        "    return migrations.ready\n"
    )
    [script] = load_scripts(folder, ["01-v1.2-a"])
    assert script.name == "01-v1.2-a"
    assert script.success("you") == "hello you"
    if init:
        assert script.fail("you") is True


def test_the_folder_can_be_a_relative_path(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (folder / "01-a.py").write_text(
        "def success(client): from . import _late; return __file__\ndef fail(client): pass\n"
    )
    (folder / "_late.py").touch()
    monkeypatch.chdir(folder.parent)
    [script] = load_scripts(Path(folder.name), ["01-a"])
    monkeypatch.chdir("/")
    assert script.success(None) == str(folder / "01-a.py")


def test_similar_names_stay_separate_modules(folder: Path) -> None:
    # The pickle and dataclasses modules look a class up in sys.modules.
    for name in ("01-v1.2", "01-v1_2"):
        (folder / f"{name}.py").write_text(
            "import sys\n"
            f"name = {name!r}\n"
            "def success(client): return sys.modules[__name__].name\n"
            "def fail(client): pass\n"
        )
    first, second = load_scripts(folder, ["01-v1.2", "01-v1_2"])
    assert (first.success(None), second.success(None)) == ("01-v1.2", "01-v1_2")


def test_only_the_wanted_files_are_imported(folder: Path) -> None:
    create(folder, "02-b.py")
    (folder / "01-a.py").write_text("raise RuntimeError('already applied, must not be imported')")
    assert [script.name for script in load_scripts(folder, ["02-b"])] == ["02-b"]


def test_nothing_is_written_into_the_folder(folder: Path) -> None:
    (folder / "__init__.py").touch()
    (folder / "_early.py").touch()
    (folder / "_late.py").touch()
    (folder / "01-a.py").write_text(
        "from . import _early\ndef success(client): from . import _late\ndef fail(client): pass\n"
    )
    before = sorted(folder.rglob("*"))
    [script] = load_scripts(folder, ["01-a"])
    script.success(None)
    assert sorted(folder.rglob("*")) == before


@pytest.mark.parametrize(
    ("source", "shown"),
    [
        ("import does_not_exist", "ModuleNotFoundError: No module named 'does_not_exist'"),
        ("def success(client:", "SyntaxError: "),
        ("import sys\nsys.exit(0)", "SystemExit: 0"),
    ],
    ids=["import error", "syntax error", "sys.exit"],
)
def test_a_file_that_cannot_be_imported(
    folder: Path, capsys: pytest.CaptureFixture[str], source: str, shown: str
) -> None:
    (folder / "01-a.py").write_text(source)
    with pytest.raises(ClickException, match=r"01-a\.py cannot be imported.*No migration file"):
        load_scripts(folder, ["01-a"])
    traceback = capsys.readouterr().err
    assert shown in traceback
    assert str(folder / "01-a.py") in traceback
    assert "importlib" not in traceback
    assert "cikilop/files.py" not in traceback


def test_an_init_file_that_cannot_be_imported(folder: Path) -> None:
    create(folder, "01-a.py")
    (folder / "__init__.py").write_text("raise RuntimeError")
    with pytest.raises(ClickException, match=r"__init__\.py cannot be imported"):
        load_scripts(folder, ["01-a"])


def test_ctrl_c_during_the_import_is_not_an_error_of_the_file(folder: Path) -> None:
    (folder / "01-a.py").write_text("raise KeyboardInterrupt")
    with pytest.raises(KeyboardInterrupt):
        load_scripts(folder, ["01-a"])


@pytest.mark.parametrize("function", ["success", "fail"])
@pytest.mark.parametrize(
    ("definition", "problem"),
    [
        ("", "has no function {}(client)"),
        ("{} = 'not callable'", "has no function {}(client)"),
        ("async def {}(client): pass", "{}(client) in 01-a.py must be a plain function"),
        ("def {}(client): yield", "{}(client) in 01-a.py must be a plain function"),
        ("async def {}(client): yield", "{}(client) in 01-a.py must be a plain function"),
    ],
    ids=["missing", "not callable", "async", "generator", "async generator"],
)
def test_success_and_fail_must_be_plain_functions(
    folder: Path, function: str, definition: str, problem: str
) -> None:
    other = {"success": "fail", "fail": "success"}[function]
    (folder / "01-a.py").write_text(f"def {other}(client): pass\n{definition.format(function)}\n")
    with pytest.raises(ClickException) as caught:
        load_scripts(folder, ["01-a"])
    assert problem.format(function) in caught.value.message
    assert "01-a.py" in caught.value.message
    assert "No migration file was run." in caught.value.message
