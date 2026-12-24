import json
import subprocess
import sys
import warnings
from pathlib import Path

import pytest

import cikilop
from cikilop import cli
from cikilop.config import Config

Call = tuple[str, str, str]


@pytest.fixture(autouse=True)
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A working directory with a config whose environments can be told apart by `mongo_uri`."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "migrations").mkdir()
    names = {"migrations_db_name": "db", "migrations_coll_name": "coll"}
    config = {env: {"mongo_uri": f"mongodb://{env}", **names} for env in ("local", "ci", "prod")}
    (tmp_path / "config.json").write_text(json.dumps(config))
    return tmp_path


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[Call]:
    """What the command line calls, instead of doing it."""
    calls: list[Call] = []
    for action in cli.ACTIONS:

        def record(config: Config, folder: Path, action: str = action) -> None:
            calls.append((action, config.mongo_uri, str(folder)))

        monkeypatch.setitem(cli.ACTIONS, action, record)
    return calls


def run(*arguments: str) -> int:
    with pytest.raises(SystemExit) as caught:
        cli.main(arguments)
    return caught.value.code


@pytest.mark.parametrize(
    ("arguments", "action"),
    [
        ([], "migrate"),
        (["migrate"], "migrate"),
        (["revert"], "revert"),
        (["--revert"], "revert"),
        (["revert", "--revert"], "revert"),
        (["--revert", "revert"], "revert"),
        (["status"], "status"),
    ],
    ids=" ".join,
)
def test_actions_and_defaults(calls: list[Call], arguments: list[str], action: str) -> None:
    assert run(*arguments) == 0
    assert calls == [(action, "mongodb://local", "migrations")]


def test_options_can_stand_before_and_after_the_action(calls: list[Call]) -> None:
    Path("other.json").write_text(Path("config.json").read_text())
    Path("config.json").unlink()
    assert run("-c", "other.json", "-m", "a b", "status", "-e", "ci") == 0
    assert run("status", "--config=other.json", "--migrations=a b", "--env=ci") == 0
    assert calls == [("status", "mongodb://ci", "a b")] * 2


def test_environment_variables(calls: list[Call], monkeypatch: pytest.MonkeyPatch) -> None:
    Path("config.json").rename("other.json")
    monkeypatch.setenv("CIKILOP_CONFIG", "other.json")
    monkeypatch.setenv("CIKILOP_MIGRATIONS", "elsewhere")
    monkeypatch.setenv("env", "ci")  # 1.x
    assert run() == 0
    monkeypatch.setenv("CIKILOP_ENV", "prod")
    assert run() == 0
    assert run("-e", "local", "-m", "here") == 0
    monkeypatch.setenv("CIKILOP_ENV", "")
    assert run() == 0
    assert calls == [
        ("migrate", "mongodb://ci", "elsewhere"),
        ("migrate", "mongodb://prod", "elsewhere"),
        ("migrate", "mongodb://local", "here"),
        ("migrate", "mongodb://ci", "elsewhere"),
    ]


@pytest.mark.parametrize(
    "arguments",
    [["--revert", "migrate"], ["status", "--revert"], ["undo"], ["migrate", "status"], ["--what"]],
    ids=" ".join,
)
def test_usage_errors(calls: list[Call], arguments: list[str]) -> None:
    assert run(*arguments) == 2
    assert calls == []


def test_help_and_version(calls: list[Call], capsys: pytest.CaptureFixture[str]) -> None:
    for option in ("-h", "--help"):
        assert run(option) == 0
        text = capsys.readouterr().out
        for word in ("CIKILOP_MONGO_URI", "CIKILOP_CONFIG", "CIKILOP_MIGRATIONS", "CIKILOP_ENV"):
            assert word in text
    assert run("--version") == 0
    assert "2.0.0" in capsys.readouterr().out
    assert calls == []


@pytest.mark.parametrize(
    "arguments",
    [["-c", "missing.json"], ["-e", "missing"], ["-m", "missing"]],
    ids=["config file", "environment", "migrations folder"],
)
@pytest.mark.parametrize("action", ["migrate", "revert", "status"])
def test_mistakes_do_not_look_like_success(
    capsys: pytest.CaptureFixture[str], action: str, arguments: list[str]
) -> None:
    # 1.x printed a message and exited with 0, so a CI job was green without migrating anything.
    assert run(action, *arguments) == 1
    message = capsys.readouterr().err
    assert message.startswith("Error: ")
    assert "missing" in message
    assert message.count("\n") == 1


@pytest.mark.parametrize(
    "uri",
    [
        "mongodb://user:top/secret@127.0.0.1:1/",
        "mongodb://user:12345/secret@127.0.0.1",
        "mongodb://user:top:secret@127.0.0.1:1/",
        "mongodb://user:top?secret@127.0.0.1:1/",
        "mongodb://user:top@secret@127.0.0.1:1/",
        "mongodb://user:topsecret@127.0.0.1:port/",
        "http://user:topsecret@127.0.0.1:1/",
        "mongodb://user:topsecret@127.0.0.1:1/?serverSelectionTimeoutMS=100",
    ],
)
def test_no_password_is_ever_shown(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, uri: str
) -> None:
    Path("migrations/01-a.py").touch()
    monkeypatch.setenv("CIKILOP_MONGO_URI", uri)
    assert run() == 1
    output = capsys.readouterr()
    assert output.err.startswith("Error: ")
    assert output.err.count("\n") == 1
    assert "secret" not in output.out + output.err
    assert "12345" not in output.out + output.err


@pytest.mark.parametrize("option", ["tlsCAFile", "tlsCertificateKeyFile", "tlsCRLFile"])
@pytest.mark.parametrize("exists", [False, True])
def test_a_bad_certificate_file(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, option: str, exists: bool
) -> None:
    if exists:
        Path("ca.pem").write_text("not a certificate")
    monkeypatch.setenv("CIKILOP_MONGO_URI", f"mongodb://user:secret@host/?tls=true&{option}=ca.pem")
    assert run("status") == 1
    message = capsys.readouterr().err
    assert message.startswith("Error: ")
    assert message.count("\n") == 1
    assert "secret" not in message
    assert "host" not in message


def test_a_file_that_may_not_be_read(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*arguments: object, **options: object) -> None:
        raise PermissionError(13, "Permission denied")

    # Pretended, because root may read everything.
    monkeypatch.setattr("os.access", lambda *arguments, **options: False)
    monkeypatch.setattr(Path, "read_text", refuse)
    assert run("status") == 1
    message = capsys.readouterr().err
    assert message == "Error: Cannot read the config file config.json: Permission denied.\n"


def test_an_unreachable_server(capsys: pytest.CaptureFixture[str], project: Path) -> None:
    config = json.loads((project / "config.json").read_text())
    config["local"]["mongo_uri"] = "mongodb://127.0.0.1:1/?serverSelectionTimeoutMS=100"
    (project / "config.json").write_text(json.dumps(config))
    for action in ("status", "revert"):
        assert run(action) == 1
        message = capsys.readouterr().err
        assert message.startswith("Error: MongoDB: 127.0.0.1:1: ")
        assert message.count("\n") == 1
        assert "Topology" not in message


def test_ctrl_c_is_an_error(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupt(config: Config, folder: Path) -> None:
        raise KeyboardInterrupt

    monkeypatch.setitem(cli.ACTIONS, "migrate", interrupt)
    assert run() == 1
    assert capsys.readouterr().err == "Error: Interrupted.\n"


@pytest.mark.parametrize("action", ["migrate", "revert", "status"])
def test_the_banner_is_plain_text_in_a_log(
    calls: list[Call], capsys: pytest.CaptureFixture[str], action: str
) -> None:
    assert run(action) == 0
    text = capsys.readouterr().out
    assert "\x1b" not in text
    assert "Running for environment: local" in text
    has_banner = r"| (__| |   <| | | (_) | |_) |" in text and "Easy mongo migration for all" in text
    assert has_banner == (action != "status")


def test_the_source_compiles_without_warnings() -> None:
    # The banner of 1.x had invalid escape sequences.
    [package] = cikilop.__path__
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        for path in Path(package).glob("*.py"):
            compile(path.read_text(encoding="utf-8"), path, "exec")


def test_python_dash_m() -> None:
    command = [sys.executable, "-m", "cikilop", "--version"]
    done = subprocess.run(command, capture_output=True, text=True, check=True)
    assert "2.0.0" in done.stdout
