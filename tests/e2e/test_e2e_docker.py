"""The docker image, called directly and through ciki.sh."""

import os
import pty
import shutil
import stat
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest

IMAGE = os.environ.get("CIKILOP_TEST_IMAGE")
CIKI_SH = Path(__file__).parents[2] / "ciki.sh"

pytestmark = pytest.mark.skipif(
    not IMAGE, reason="needs the docker image: build it and set CIKILOP_TEST_IMAGE to its name"
)


def docker_run(project, *options, extra_volume_options=""):
    """The command line of 1.x. (--network host because the MongoDB is on this machine.)"""
    return [
        *["docker", "run", "--rm", "--network", "host", "-e", "env=local"],
        *["-v", f"{project.config}:/app/src/config/config.json{extra_volume_options}"],
        *["-v", f"{project.folder}:/app/src/migrations{extra_volume_options}"],
        *options,
        IMAGE,
    ]


@pytest.fixture
def container():
    """The name for a container that has to be gone after the test, whatever happens."""
    name = f"cikilop-e2e-{uuid4().hex[:12]}"
    yield name
    subprocess.run(["docker", "rm", "--force", name], check=False, capture_output=True)


class TestImage:
    def test_the_docker_command_of_1x(self, project):
        project.raw("_helpers.py", "HELP = 1")
        project.files("02-b")
        project.script("01-a", top="from migrations._helpers import HELP")
        files = project.tree()
        command = docker_run(project)

        assert project.run(command=command).calls == ["+01-a", "+02-b"]
        again = project.run(command=command)
        assert "All the migration files already applied, skipping..." in again.stdout
        assert "02-b" in project.run("status", command=command).stdout
        assert project.run("--revert", command=command).calls == ["-02-b", "-01-a"]
        assert project.batches == [(["01-a", "02-b"], ["02-b", "01-a"], "reverted")]
        assert project.tree() == files

    def test_read_only_mounts_and_an_arbitrary_user(self, project):
        project.raw("_helpers.py", "HELP = 1")
        project.script("01-a", top="from ._helpers import HELP")
        command = docker_run(
            project, "--read-only", "--user", "12345:12345", extra_volume_options=":ro"
        )

        assert project.run(command=command).calls == ["+01-a"]
        assert project.run("--revert", command=command).calls == ["-01-a"]

    def test_a_config_file_without_read_permission(self, project):
        project.files("01-a")
        project.config.chmod(0o600)
        command = docker_run(project, "--user", f"{os.geteuid() + 1}")

        assert "config.json" in project.run(command=command, exit_code=1).error

    def test_a_script_with_worker_processes(self, project, container):
        """With the start method of the image, which is not the one of every machine."""
        project.script(
            "01-a",
            top="import multiprocessing\ndef double(n):\n    return 2 * n",
            success="""
with multiprocessing.Pool(2) as pool:
    assert pool.map(double, [1, 2, 3]) == [2, 4, 6]
""",
        )

        run = project.start(command=docker_run(project, "--name", container))

        assert run.finish().calls == ["+01-a"]

    def test_docker_stop_when_only_a_thread_is_left(self, project, container, leave_a_thread):
        """For the first process of a container, the kernel ignores what has no handler."""
        project.script("01-a", success=leave_a_thread)
        run = project.start(command=docker_run(project, "--name", container))
        run.wait_until_only_a_thread_is_left()

        subprocess.run(["docker", "stop", container], check=True, capture_output=True)

        assert run.finish(exit_code=None).exit_code == 0, "137 is the exit code of a killed one"
        assert project.batches == [(["01-a"], [], "open")]

    def test_exit_codes(self, project):
        project.script("01-a", success="raise RuntimeError('boom')")

        assert "01-a" in project.run(command=docker_run(project), exit_code=1).error
        project.run("--nope", command=docker_run(project), exit_code=2)
        project.run(command=docker_run(project, "-e", "env=unknown"), exit_code=1)

    def test_the_uri_from_the_environment(self, project):
        project.files("01-a")
        project.write_config({"staging": project.settings(mongo_uri=None)})
        command = docker_run(project, "-e", "env=staging", "-e", "CIKILOP_MONGO_URI")
        env = {"CIKILOP_MONGO_URI": project.uri}

        assert project.run(command=command, env=env).calls == ["+01-a"]

    def test_docker_stop(self, project, container, wait_for_gate):
        project.files("01-a", "03-c")
        project.script("02-b", success=wait_for_gate)
        run = project.start(command=docker_run(project, "--name", container))
        run.wait_until_at_gate()

        subprocess.run(["docker", "stop", container], check=True, capture_output=True)

        assert run.finish(exit_code=None).exit_code not in (0, 137), "137: it had to be killed"
        assert project.batches == [(["01-a"], [], "open")]
        assert project.lock is None


class DockerSpy:
    """Stands in front of the real docker: notes the arguments and labels the containers."""

    def __init__(self, folder: Path) -> None:
        self.label = f"cikilop-e2e={uuid4().hex}"
        self.log = folder / "arguments"
        script = folder / "docker"
        script.write_text(f"""#!/bin/sh
printf '%s\\n' "$@" >> '{self.log}'
[ -z "$SPY_ONLY" ] || exit 0
[ "$1" = run ] || exit 99
shift
exec '{shutil.which("docker")}' run --label {self.label} "$@"
""")
        script.chmod(0o755)
        self.env = {
            "PATH": f"{folder}{os.pathsep}{os.environ['PATH']}",
            "CIKILOP_IMAGE": IMAGE or "",
        }

    @property
    def arguments(self) -> list[str]:
        """The arguments of all calls. Empty when docker was not called."""
        return self.log.read_text().splitlines() if self.log.exists() else []

    def containers(self) -> list[str]:
        """The containers that exist, running or not."""
        command = ["docker", "ps", "--all", "--quiet", "--filter", f"label={self.label}"]
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout.split()


@pytest.fixture
def docker(tmp_path_factory):
    spy = DockerSpy(tmp_path_factory.mktemp("docker"))
    yield spy
    for container in spy.containers():
        subprocess.run(["docker", "rm", "--force", container], check=True, capture_output=True)


@pytest.fixture
def project(project):
    """The same as elsewhere, but with a config file name and paths as people have them."""
    project.root = project.root / "my project"
    project.root.mkdir()
    project.config = project.config.rename(project.root / "config.local.json")
    project.folder = project.folder.rename(project.root / "my migrations")
    return project


RELATIVE = ["-e", "local", "-c", "config.local.json", "-m", "my migrations", "-n", "host"]


class TestCikiSh:
    @pytest.fixture(autouse=True)
    def _script(self, project, docker):
        project.command = ["bash", str(CIKI_SH)]
        self.env = docker.env

    def test_migrate_status_revert(self, project, docker):
        project.files("01-a", "02-b")
        files = project.tree()
        paths = ["-c", str(project.config), "-m", str(project.folder)]
        absolute = ["-e", "local", *paths, "-n", "host"]
        elsewhere = {"cwd": project.root.parent, "env": self.env}

        assert project.run(*RELATIVE, env=self.env).calls == ["+01-a", "+02-b"]
        result = project.run(*absolute, "status", **elsewhere)
        assert result.calls == []
        assert "02-b" in result.stdout
        assert project.run(*absolute, "-r", "false", **elsewhere).calls == []
        assert project.run(*absolute, "-r", "true", **elsewhere).calls == ["-02-b", "-01-a"]

        assert docker.containers() == []
        assert project.tree() == files

    @pytest.mark.parametrize("args", [["-r", "TRUE"], ["revert"], ["--revert"]], ids=" ".join)
    def test_ways_to_ask_for_a_revert(self, project, args):
        project.files("01-a")
        project.seed("01-a")

        assert project.run(*RELATIVE, *args, env=self.env).calls == ["-01-a"]

    def test_exit_codes(self, project, docker):
        project.script("01-a", success="raise RuntimeError('boom')")

        assert "01-a" in project.run(*RELATIVE, env=self.env, exit_code=1).error
        project.run(*RELATIVE, "bogus", env=self.env, exit_code=2)
        assert docker.containers() == []

    @pytest.mark.parametrize(
        "args",
        [
            ["-e", "local", "-c", "missing.json", "-m", "my migrations"],
            ["-e", "local", "-c", "config.local.json", "-m", "missing"],
            ["-e", "local", "-c", "my migrations", "-m", "my migrations"],
            ["-e", "local", "-c", "config.local.json", "-m", "config.local.json"],
            ["-c", "config.local.json", "-m", "my migrations"],
            ["-e", "local", "-m", "my migrations"],
            ["-e", "local", "-c", "config.local.json"],
            [*RELATIVE, "-r", "maybe"],
            [*RELATIVE, "-e"],
            [],
        ],
        ids=" ".join,
    )
    def test_wrong_arguments_never_reach_docker(self, project, docker, args):
        files = project.tree()

        result = project.run(*args, env=self.env, exit_code=None)

        assert result.exit_code != 0
        assert result.output
        assert docker.arguments == []
        assert project.tree() == files, "docker would have created a folder for the missing file"

    def test_the_uri_does_not_appear_on_the_command_line(self, project, docker):
        project.files("01-a")
        project.write_config({"local": project.settings(mongo_uri=None)})

        env = self.env | {"CIKILOP_MONGO_URI": project.uri}

        assert project.run(*RELATIVE, env=env).calls == ["+01-a"]
        assert docker.arguments
        assert [argument for argument in docker.arguments if project.uri in argument] == []

    @pytest.mark.parametrize("terminal", [True, False])
    def test_what_the_container_looks_like_from_inside(self, project, terminal):
        project.script(
            "01-a",
            success="""
import os, sys
config = os.environ["CIKILOP_CONFIG"]
writable = os.access(config, os.W_OK)
client[DB].facts.insert_one(
    {"terminal": sys.stdout.isatty(), "config": config, "writable": writable}
)
""",
        )
        ours, theirs = pty.openpty()

        project.run(*RELATIVE, env=self.env, stdout=theirs if terminal else subprocess.PIPE)

        os.close(ours)
        os.close(theirs)
        [facts] = project.client[project.app_db].facts.find({}, {"_id": 0})
        assert facts == {
            "terminal": terminal,
            "config": "/app/src/config/config.json",
            "writable": False,
        }

    def test_a_cancelled_ci_job(self, project, docker, wait_for_gate):
        """Only the script gets the signal. The container must not go on without it."""
        project.files("01-a", "03-c")
        project.script("02-b", success=wait_for_gate)
        run = project.start(*RELATIVE, env=self.env)
        run.wait_until_at_gate()

        run.process.terminate()

        assert run.finish(exit_code=None).exit_code != 0
        assert docker.containers() == []
        assert project.batches == [(["01-a"], [], "open")]
        assert project.lock is None

    @pytest.mark.parametrize("image", [None, "example.org/mirror/cikilop:2"])
    def test_the_name_of_the_image(self, project, docker, image):
        """`latest` on Docker Hub is a broken 1.1."""
        env = self.env | {"SPY_ONLY": "1", "CIKILOP_IMAGE": image or ""}

        project.run(*RELATIVE, "status", env=env)

        assert docker.arguments[-2:] == [image or "skynyrd/cikilop:2", "status"]


def test_the_script_is_executable_for_everybody_who_clones_the_repository():
    assert CIKI_SH.stat().st_mode & stat.S_IXUSR
