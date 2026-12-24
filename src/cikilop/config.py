"""The config file."""

import json
import os
from dataclasses import dataclass, field, fields
from pathlib import Path

from click import ClickException


@dataclass(frozen=True)
class Config:
    mongo_uri: str = field(repr=False)
    migrations_db_name: str
    migrations_coll_name: str


def load_config(path: Path, env: str) -> Config:
    try:
        environments = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as error:
        raise ClickException(f"Cannot read the config file {path}: {error.strerror}.") from error
    except ValueError as error:
        raise ClickException(f"The config file {path} is not valid JSON: {error}.") from error
    if not isinstance(environments, dict):
        raise ClickException(f"The config file {path} must be a JSON object with environments.")

    if env not in environments:
        known = ", ".join(environments) or "none"
        raise ClickException(f"Missing environment configuration: {env}. {path} has: {known}.")
    values = environments[env]
    if not isinstance(values, dict):
        raise ClickException(f"The environment {env} in {path} must be a JSON object.")

    if uri := os.environ.get("CIKILOP_MONGO_URI"):
        values = {**values, "mongo_uri": uri}
    names = [f.name for f in fields(Config)]
    wrong = [name for name in names if not isinstance(values.get(name), str) or not values[name]]
    if wrong:
        raise ClickException(
            f"The environment {env} in {path} needs a non-empty string for: {', '.join(wrong)}."
        )
    return Config(**{name: values[name] for name in names})
