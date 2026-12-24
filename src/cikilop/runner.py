"""What migrate, revert and status do."""

from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

import click
from click import ClickException
from pymongo import MongoClient
from pymongo.errors import PyMongoError

from cikilop import signals
from cikilop.config import Config
from cikilop.files import Step, find_migrations, load_scripts, print_traceback, run_order
from cikilop.lock import Lock
from cikilop.store import Batch, BatchClosedError, Document, History, connect, reason

LOOK_FIRST = "Look at `cikilop status` before you go on."


def migrate(config: Config, folder: Path) -> None:
    names = find_migrations(folder)
    with connect(config.mongo_uri) as client:
        history = History(client, config)
        if not names:
            if applied := history.applied():
                raise ClickException(
                    f"There are no migration files in {folder}, but {len(applied)} file(s) were "
                    "applied before. Is it the right folder?"
                )
            _say(f"There are no migration files in {folder}.")
            return
        if not _pending(names, history):
            _say("All the migration files already applied, skipping...")
            return
        lock = Lock(history.collection)
        with lock.hold():
            pending = _pending(names, history)
            if not pending:  # Another run was faster.
                _say("All the migration files already applied, skipping...")
                return
            # Before anything can fail, because --revert undoes the newest batch: after a run that
            # failed at its first file that must not be the healthy batch of an earlier run.
            batch_id = history.open_batch()
            run = Run(
                config.mongo_uri,
                lock,
                steps={script.name: script.success for script in load_scripts(folder, pending)},
                record=partial(history.record_applied, batch_id),
                announcement="Migration file {} is going to be applied...",
                verb="applied",
                before="pending",
                advice="Run cikilop again to continue, or with --revert to undo this run.",
            )
            run.execute()
    _say(f"{len(run.done)} migration file(s) applied.")


def revert(config: Config, folder: Path) -> None:
    names = find_migrations(folder)
    with connect(config.mongo_uri) as client:
        history = History(client, config)
        lock = Lock(history.collection)
        with lock.hold():
            batch = history.last_batch()
            if batch is None:
                _say("There is nothing to revert.")
                return
            if not batch.to_undo:
                history.close_batch(batch.id)
                _say(
                    "There is nothing to revert: the last run failed before it applied anything. "
                    "The next --revert undoes the run before it."
                )
                return
            if missing := _missing(batch, names):
                raise ClickException(
                    f"Nothing was reverted, because {folder} does not contain {missing}. "
                    "Put back what is missing and run it again."
                )
            batch_id, last = batch.id, batch.to_undo[-1]
            run = Run(
                config.mongo_uri,
                lock,
                steps={script.name: script.fail for script in load_scripts(folder, batch.to_undo)},
                record=lambda name: history.record_reverted(batch_id, name, is_last=name == last),
                announcement="REVERT: Migration file {} is going to be reverted...",
                verb="reverted",
                before="applied",
                advice="Run cikilop with --revert again to continue there.",
            )
            run.execute()
    _say(f"{len(run.done)} migration file(s) reverted.")


def status(config: Config, folder: Path) -> None:
    names = find_migrations(folder)
    with connect(config.mongo_uri) as client:
        history = History(client, config)
        applied = history.applied()
        last = history.last_batch()

    known = sorted({*names, *applied}, key=run_order)
    if not known:
        click.echo(f"There are no migration files in {folder}.")
    width = max(map(len, known), default=0)
    for name in known:
        state = f"applied {applied[name]:%Y-%m-%d %H:%M:%S} UTC" if name in applied else "pending"
        if name not in names:
            state += ", but missing from the folder"
        click.echo(f"{name:{width}}  {state}")
    if last and (missing := _missing(last, names)):
        click.echo(f"A revert would refuse, because {folder} does not contain {missing}.")
    else:
        undo = ", ".join(last.to_undo) if last else ""
        click.echo(f"A revert would undo: {undo or 'nothing'}")


@dataclass
class Run:
    """Runs one file after the other and records each one right after it succeeded."""

    uri: str
    lock: Lock
    steps: dict[str, Step]
    record: Callable[[str], None]
    announcement: str
    verb: str  # what a file is after its step ...
    before: str  # ... and what it was before
    advice: str  # what to do when it ends early
    done: list[str] = field(default_factory=list)

    def execute(self) -> None:
        try:
            for name, function in self.steps.items():
                self._check_lock()
                # A client of its own, so that a script can close it without hurting anybody else.
                with connect(self.uri) as client:
                    signals.stop_if_interrupted()
                    _say(self.announcement.format(name))
                    self._execute(name, function, client)
            self._check_lock()
        except signals.RememberedInterrupt:
            raise self._error("Interrupted.") from None
        except KeyboardInterrupt:
            raise self._error(
                f"{name} was interrupted and is not recorded as {self.verb}, "
                "but what it changed until then is still in the database."
            ) from None
        except PyMongoError as error:
            raise self._error(f"MongoDB: {reason(error)}.") from error

    def _check_lock(self) -> None:
        if not self.lock.renew():
            raise self._lock_lost()

    def _lock_lost(self, what: str = "") -> ClickException:
        return self._error(
            f"{what}This run was suspended or cut off for so long that the lock was lost. "
            f"Another run may therefore have {self.verb} the same files.",
            LOOK_FIRST,
        )

    def _execute(self, name: str, function: Step, client: MongoClient[Document]) -> None:
        try:
            signals.interruptible(function, client)
        except KeyboardInterrupt:
            raise  # as it is, because connect() has to see it.
        except BaseException as error:  # sys.exit() does not raise an Exception.
            print_traceback(error)
            raise self._error(
                f"{name} failed and is not recorded as {self.verb}, "
                "but what it changed before the error is still in the database."
            ) from error
        self.done.append(name)
        try:
            self.record(name)
        except PyMongoError as error:
            failure = f"{name} was {self.verb}, but recording it failed: {reason(error)}."
            if isinstance(error, BatchClosedError):
                raise self._lock_lost(f"{failure} ") from error
            raise self._error(
                failure,
                f"If `cikilop status` still shows {name} as {self.before}, the next run would "
                "repeat it: make sure first that this does no harm.",
            ) from error

    def _error(self, what: str, advice: str = "") -> ClickException:
        if not advice:
            # When every file is done, one more --revert would undo the batch of an earlier run.
            advice = LOOK_FIRST if self.done == list(self.steps) else self.advice
        files = ", ".join(self.done) or "nothing"
        return ClickException(f"{what} {self.verb.capitalize()} by this run: {files}. {advice}")


def _pending(names: list[str], history: History) -> list[str]:
    applied = history.applied()
    return [name for name in names if name not in applied]


def _missing(batch: Batch, names: list[str]) -> str:
    """The files that a revert needs and that are not in the folder."""
    return ", ".join(f"{name}.py" for name in batch.to_undo if name not in names)


def _say(message: str) -> None:
    click.secho(message, fg="green")
