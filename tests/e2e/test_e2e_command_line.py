"""Options, environment variables, the config file, and the errors about them."""

import json
import os
import re
from importlib.metadata import version
from urllib.parse import quote

import pytest

GOOD = {
    "mongo_uri": "mongodb://127.0.0.1:1",
    "migrations_db_name": "db",
    "migrations_coll_name": "coll",
}
FIELDS = list(GOOD)

BAD_CONFIGS = {
    "not utf-8": (b'{"local": "\xff\xfe"}', []),
    "not json": (b'{"local": ', []),
    "not an object": (b'["local"]', []),
    "environment is not an object": (b'{"local": "mongodb://127.0.0.1"}', ["local"]),
    "unknown environment": ({"staging": GOOD, "prod": GOOD}, ["local", "staging", "prod"]),
    "every field missing": ({"local": {}}, FIELDS),
    "every field unusable": ({"local": dict(zip(FIELDS, ["", 5, None], strict=True))}, FIELDS),
    "one field missing": (
        {"local": {k: v for k, v in GOOD.items() if k != "mongo_uri"}},
        ["mongo_uri"],
    ),
    "impossible database name": ({"local": GOOD | {"migrations_db_name": "a b/c"}}, []),
}


@pytest.mark.parametrize(("config", "mentioned"), BAD_CONFIGS.values(), ids=BAD_CONFIGS)
def test_a_bad_config_file(offline_project, config, mentioned):
    offline_project.config.write_bytes(
        config if isinstance(config, bytes) else json.dumps(config).encode()
    )

    result = offline_project.run(exit_code=1)

    assert [word for word in mentioned if word not in result.error] == []
    assert "Traceback" not in result.output
    if mentioned == ["mongo_uri"]:
        assert "migrations_db_name" not in result.error


@pytest.mark.parametrize("instead", ["nothing", "a directory", "an unreadable file"])
def test_no_config_file(offline_project, instead):
    if instead == "an unreadable file":
        if os.geteuid() == 0:
            pytest.skip("root can read every file; the test of the docker image covers this")
        offline_project.config.chmod(0)
    else:
        offline_project.config.unlink()
    if instead == "a directory":  # which is what docker creates for a missing file
        offline_project.config.mkdir()

    result = offline_project.run(exit_code=1)

    assert "config.json" in result.error
    assert "Traceback" not in result.output


@pytest.mark.parametrize("instead", ["nothing", "a file"])
def test_no_migrations_folder(offline_project, instead):
    offline_project.folder.rmdir()
    if instead == "a file":
        offline_project.folder.write_text("")

    result = offline_project.run(exit_code=1)

    assert "migrations" in result.error
    assert "Traceback" not in result.output


def test_a_config_file_with_a_byte_order_mark(project):
    project.files("01-a")
    project.write_config({"local": project.settings()}, encoding="utf-8-sig")

    assert project.run().calls == ["+01-a"]


@pytest.mark.parametrize(
    ("args", "env", "expected"),
    [
        ([], {}, "local"),
        ([], {"env": "from-1x"}, "from-1x"),
        ([], {"env": "from-1x", "CIKILOP_ENV": "from-2x"}, "from-2x"),
        ([], {"env": "from-1x", "CIKILOP_ENV": ""}, "from-1x"),
        ([], {"env": "", "CIKILOP_ENV": ""}, "local"),
        (["-e", "from-option"], {"env": "from-1x", "CIKILOP_ENV": "from-2x"}, "from-option"),
        (["migrate", "--env", "from-option"], {}, "from-option"),
    ],
)
def test_which_environment_is_used(project, args, env, expected):
    project.files("01-a")
    names = ["local", "from-1x", "from-2x", "from-option"]
    project.write_config({name: project.settings(migrations_coll_name=name) for name in names})

    project.run(*args, env=env)

    assert project.client[project.history_db].list_collection_names() == [expected]


def test_paths_from_the_environment_and_from_options(project, tmp_path_factory):
    project.files("01-a")
    paths = {"CIKILOP_CONFIG": str(project.config), "CIKILOP_MIGRATIONS": str(project.folder)}
    assert project.run(env=paths, cwd=tmp_path_factory.mktemp("elsewhere")).calls == ["+01-a"]

    wrong = {"CIKILOP_CONFIG": "/no/config.json", "CIKILOP_MIGRATIONS": "/no/migrations"}
    options = ["--config", "config.json", "--migrations", "migrations/"]
    assert project.run("--revert", *options, env=wrong).calls == ["-01-a"]


def test_the_uri_from_the_environment(project):
    project.files("01-a")
    unreachable = "mongodb://127.0.0.1:1/?serverSelectionTimeoutMS=300"
    good = {"CIKILOP_MONGO_URI": project.uri}

    project.write_config({"local": project.settings(mongo_uri=unreachable)})
    assert project.run(env=good).calls == ["+01-a"]
    project.write_config({"local": project.settings(mongo_uri=None)})
    assert project.run("--revert", env=good).calls == ["-01-a"]
    project.write_config({"local": project.settings()})
    assert project.run(env={"CIKILOP_MONGO_URI": ""}).calls == ["+01-a"]
    project.run("--revert", env={"CIKILOP_MONGO_URI": unreachable}, exit_code=1)


def test_a_bare_host_name(project):
    if "@" in project.uri:
        pytest.skip("needs a MongoDB without a login")
    project.files("01-a")
    host = re.split("[/?]", project.uri.partition("://")[2])[0]
    project.write_config({"local": project.settings(mongo_uri=host)})

    assert project.run().calls == ["+01-a"]


@pytest.mark.parametrize(
    "args",
    [
        ["--revert", "migrate"],
        ["status", "--revert"],
        ["migrate", "revert"],
        ["bogus"],
        ["--nope"],
        ["-e"],
    ],
    ids=" ".join,
)
def test_usage_errors(offline_project, args):
    assert offline_project.run(*args, exit_code=2).stderr


def test_help_and_version(offline_project):
    help_text = offline_project.run("--help").stdout
    assert offline_project.run("-h").stdout == help_text
    for word in [
        "CIKILOP_CONFIG",
        "CIKILOP_MIGRATIONS",
        "CIKILOP_ENV",
        "CIKILOP_MONGO_URI",
        "--revert",
        "status",
    ]:
        assert word in help_text
    assert version("cikilop") in offline_project.run("--version").stdout


SECRET = "s3cr3t"


@pytest.mark.parametrize(
    "args", [[], ["--revert"], ["status"]], ids=["migrate", "revert", "status"]
)
def test_an_unreachable_server(offline_project, args):
    offline_project.files("01-a")
    uri = f"mongodb://root:{SECRET}@127.0.0.1:1/?serverSelectionTimeoutMS=300"
    offline_project.write_config({"local": offline_project.settings(mongo_uri=uri)})

    result = offline_project.run(*args, exit_code=1)

    assert "Traceback" not in result.output
    assert SECRET not in result.output
    assert "mongodb://" not in result.output


@pytest.mark.parametrize(
    "uri",
    [
        f"mongodb://root:{SECRET}/x@127.0.0.1:1/",
        f"mongodb://root:x@{SECRET}@127.0.0.1:1/",
        f"mongodb://root:{SECRET}%zz@127.0.0.1:1/",
        f"mongo://root:{SECRET}@127.0.0.1:1/",
    ],
)
def test_a_uri_that_makes_no_sense(offline_project, uri):
    offline_project.files("01-a")

    result = offline_project.run(env={"CIKILOP_MONGO_URI": uri}, exit_code=1)

    assert "Traceback" not in result.output
    assert SECRET not in result.output


@pytest.mark.parametrize("option", ["tlsCAFile", "tlsCertificateKeyFile"])
@pytest.mark.parametrize("content", [None, "not a certificate"], ids=["missing", "garbage"])
def test_a_certificate_that_cannot_be_used(offline_project, option, content):
    offline_project.files("01-a")
    certificate = offline_project.root / "some.pem"
    if content:
        certificate.write_text(content)
    uri = f"mongodb://127.0.0.1:1/?serverSelectionTimeoutMS=300&tls=true&{option}={certificate}"

    result = offline_project.run(env={"CIKILOP_MONGO_URI": uri}, exit_code=None)

    assert "Traceback" not in result.output
    assert result.exit_code == 1
    assert result.error


@pytest.mark.parametrize("encoding", ["ascii", "cp1252"])
def test_an_output_that_does_not_know_every_letter(project, encoding):
    project.script("01-dağ", success="print('ğ')", fail="print('ğ')")

    for args, call in [([], ["+01-dağ"]), (["status"], []), (["--revert"], ["-01-dağ"])]:
        result = project.run(*args, env={"PYTHONIOENCODING": encoding})
        assert result.calls == call
        if encoding != "ascii":  # there click writes UTF-8 on purpose
            assert r"01-da\u011f" in result.stdout
    assert project.batches == [(["01-dağ"], ["01-dağ"], "reverted")]


def test_logins(project):
    """A password full of special characters works; a wrong one is not printed."""
    password = "p@ss:w/rd%1 ü?#"
    admin = project.client[project.app_db]
    # Exactly the rights that 1.x needed: the lock lives next to the history.
    roles = [{"role": "readWrite", "db": name} for name in [project.app_db, project.history_db]]
    admin.command("createUser", "somebody", pwd=password, roles=roles)
    try:
        host = re.split("[/?]", project.uri.partition("://")[2].rpartition("@")[2])[0]
        uri = f"mongodb://somebody:{{}}@{host}/?authSource={project.app_db}"
        project.files("01-a")
        project.write_config(
            {"local": project.settings(mongo_uri=uri.format(quote(password, safe="")))}
        )
        assert project.run().calls == ["+01-a"]
        assert project.run("status").calls == []
        assert project.run("--revert").calls == ["-01-a"]

        result = project.run(env={"CIKILOP_MONGO_URI": uri.format(SECRET)}, exit_code=1)
        assert "Traceback" not in result.output
        assert SECRET not in result.output
    finally:
        admin.command("dropUser", "somebody")
