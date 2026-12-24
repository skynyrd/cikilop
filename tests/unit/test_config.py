import json
from pathlib import Path

import pytest
from click import ClickException

from cikilop.config import Config, load_config

LOCAL = {
    "mongo_uri": "mongodb://user:secret@127.0.0.1",
    "migrations_db_name": "migrations_db",
    "migrations_coll_name": "migration_list",
}


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "config.json"


def error_of(path: Path, env: str = "local") -> str:
    with pytest.raises(ClickException) as caught:
        load_config(path, env)
    assert caught.value.exit_code == 1
    assert "\n" not in caught.value.message
    assert "secret" not in caught.value.message
    return caught.value.message


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_reads_the_environment(path: Path, encoding: str) -> None:
    path.write_text(json.dumps({"other": {}, "local": LOCAL}), encoding=encoding)
    assert load_config(path, "local") == Config(**LOCAL)


def test_a_missing_file_is_an_error(path: Path) -> None:
    assert error_of(path) == f"Cannot read the config file {path}: No such file or directory."


def test_a_directory_in_its_place_is_an_error(path: Path) -> None:
    # Docker creates one if the file to mount does not exist.
    path.mkdir()
    assert "Is a directory" in error_of(path)


@pytest.mark.parametrize(
    "content",
    [b'{"local": {"mongo_uri": "secret"', b"", b'{"local": "\xff"}'],
    ids=["cut off", "empty", "not utf-8"],
)
def test_invalid_json_is_an_error(path: Path, content: bytes) -> None:
    path.write_bytes(content)
    assert f"{path} is not valid JSON" in error_of(path)


@pytest.mark.parametrize("content", ["[]", '"local"', "null"])
def test_anything_but_an_object_is_an_error(path: Path, content: str) -> None:
    path.write_text(content)
    assert "must be a JSON object" in error_of(path)


def test_an_unknown_environment_names_the_known_ones(path: Path) -> None:
    path.write_text(json.dumps({"local": LOCAL, "prod": LOCAL}))
    message = error_of(path, "production")
    assert message == f"Missing environment configuration: production. {path} has: local, prod."


def test_an_environment_must_be_an_object(path: Path) -> None:
    path.write_text(json.dumps({"local": "mongodb://user:secret@127.0.0.1"}))
    assert "local" in error_of(path)


def test_all_wrong_fields_are_named_at_once(path: Path) -> None:
    path.write_text(json.dumps({"local": {"migrations_db_name": "", "migrations_coll_name": 1}}))
    assert error_of(path).endswith("mongo_uri, migrations_db_name, migrations_coll_name.")


def test_the_uri_can_come_from_the_environment(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    without_uri = {name: value for name, value in LOCAL.items() if name != "mongo_uri"}
    path.write_text(json.dumps({"local": LOCAL, "ci": without_uri}))

    monkeypatch.setenv("CIKILOP_MONGO_URI", "mongodb://ci")
    assert load_config(path, "local").mongo_uri == "mongodb://ci"
    assert load_config(path, "ci").mongo_uri == "mongodb://ci"

    monkeypatch.setenv("CIKILOP_MONGO_URI", "")
    assert load_config(path, "local").mongo_uri == LOCAL["mongo_uri"]
    assert error_of(path, "ci").endswith("for: mongo_uri.")


def test_the_uri_is_not_part_of_the_repr() -> None:
    assert "secret" not in repr(Config(**LOCAL))
