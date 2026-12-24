"""Finding and importing the migration files of the user."""

import inspect
import os
import sys
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType
from typing import Any

import click
from click import ClickException
from pymongo import MongoClient

from cikilop import signals

PACKAGE = "migrations"
NOTHING_RAN = "No migration file was run."

Step = Callable[[MongoClient[dict[str, Any]]], object]


@dataclass(frozen=True)
class Script:
    name: str
    success: Step
    fail: Step


def number(name: str) -> int | None:
    """What 1.x took for the number of a file; the histories are full of names that follow this."""
    try:
        name.encode()  # MongoDB could not store any other name.
        return int(name.split("-")[0])
    except ValueError:
        return None


def run_order(name: str) -> tuple[int, str]:
    return number(name) or 0, name


def find_migrations(folder: Path) -> list[str]:
    """The names of the migration files, without `.py`, in the order in which they run."""
    try:
        files = [
            path
            for path in folder.iterdir()
            if path.suffix.lower() == ".py"
            and not path.name.startswith(("_", "."))
            and not path.is_dir()
        ]
    except OSError as error:
        raise ClickException(
            f"Cannot read the migrations folder {folder}: {error.strerror}."
        ) from error

    wrong = [path.name for path in files if path.suffix != ".py" or number(path.stem) is None]
    if wrong:
        raise ClickException(
            f"Not a valid name for a migration file: {', '.join(sorted(wrong))}. It must look like "
            "01-add-users.py, in UTF-8; the name of a helper module must start with an underscore."
        )
    return sorted((path.stem for path in files), key=run_order)


def load_scripts(folder: Path, names: list[str]) -> list[Script]:
    """Import and check the files. The folder becomes the package `migrations`, as in 1.x."""
    # Never set back, because a script can import a helper as late as in success(). The variable is
    # for its child processes.
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    folder = folder.absolute()
    # The workers of multiprocessing import `migrations.01-x` themselves, from here. Without it a
    # Pool in a script waits forever where they are not forked: on macOS and since Python 3.14.
    sys.path.append(str(folder.parent))
    init = folder / "__init__.py"
    if init.exists():
        _import(PACKAGE, init, search=[str(folder)])
    else:
        package = ModuleType(PACKAGE)
        package.__path__ = [str(folder)]
        sys.modules[PACKAGE] = package
    return [_load_script(folder / f"{name}.py", name) for name in names]


def _load_script(path: Path, name: str) -> Script:
    # A dot would make `migrations.02-v1` the parent of `02-v1.2-index` and break relative imports.
    # A slash cannot be part of a file name, so two files never end up as the same module.
    module = _import(f"{PACKAGE}.{name.replace('.', '/')}", path)
    for function in ("success", "fail"):
        step = getattr(module, function, None)
        if not callable(step):
            raise ClickException(f"{path.name} has no function {function}(client). {NOTHING_RAN}")
        if (
            inspect.iscoroutinefunction(step)
            or inspect.isasyncgenfunction(step)
            or inspect.isgeneratorfunction(step)
        ):
            raise ClickException(
                f"{function}(client) in {path.name} must be a plain function: "
                f"calling an async or generator function does nothing. {NOTHING_RAN}"
            )
    return Script(name, module.success, module.fail)


def _import(module_name: str, path: Path, search: list[str] | None = None) -> ModuleType:
    spec = spec_from_file_location(module_name, path, submodule_search_locations=search)
    assert spec and spec.loader  # always there for a .py file
    module = module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        signals.interruptible(spec.loader.exec_module, module)
    except KeyboardInterrupt:
        raise
    except BaseException as error:
        print_traceback(error)
        raise ClickException(
            f"{path.name} cannot be imported, see the traceback above. {NOTHING_RAN}"
        ) from error
    return module


def print_traceback(error: BaseException) -> None:
    """Print the traceback of a script, beginning in the file of the user."""
    internal = (f"{Path(__file__).parent}{os.sep}", "<frozen importlib")
    start = error.__traceback__
    while start and start.tb_frame.f_code.co_filename.startswith(internal):
        start = start.tb_next
    lines = traceback.format_exception(type(error), error, start)
    click.echo("".join(lines), err=True, nl=False)
