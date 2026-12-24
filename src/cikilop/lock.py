"""Only one run at a time may work on a database."""

import os
import socket
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from threading import Event, Thread
from uuid import uuid4

import click
import pymongo
from pymongo.collection import Collection
from pymongo.errors import DuplicateKeyError, PyMongoError

from cikilop import signals
from cikilop.store import Document, reason

LEASE_SECONDS = 60.0
RENEW_SECONDS = 15.0


class Lock:
    """A document that expires by itself. All dates come from the clock of the server."""

    def __init__(self, collection: Collection[Document]) -> None:
        self._collection = collection
        self._mine = {"_id": "lock", "owner": uuid4().hex}
        self._released = Event()

    @contextmanager
    def hold(self) -> Iterator[None]:
        self._collection.delete_one({"_id": "lock", "$expr": {"$lt": ["$expires_at", "$$NOW"]}})
        signals.hold_back()
        try:
            self._acquire()
            Thread(target=self._keep_renewing, daemon=True).start()
            yield
        finally:
            # Once more, in case that a whole burst of signals got in the way of it after a script.
            signals.hold_back()
            self._release()

    def renew(self) -> bool:
        """False if the lock was lost: it had expired, and another run took it."""
        return self._extend(upsert=False)

    def _acquire(self) -> None:
        try:
            # Does not match the lock of somebody else, so it tries to insert a second one.
            self._extend(upsert=True)
        except DuplicateKeyError:
            holder = self._collection.find_one({"_id": "lock"}) or {}
            raise click.ClickException(
                "Another cikilop run is working on this database "
                f"(host {holder.get('host', 'unknown')}, pid {holder.get('pid', 'unknown')}). "
                "Try again when it is done; if it was killed, its lock expires within a minute."
            ) from None

    def _extend(self, *, upsert: bool) -> bool:
        lease = {
            "host": socket.gethostname(),
            "pid": os.getpid(),
            "expires_at": {"$add": ["$$NOW", int(LEASE_SECONDS * 1000)]},
        }
        result = self._collection.update_one(self._mine, [{"$set": lease}], upsert=upsert)
        return result.matched_count == 1

    def _keep_renewing(self) -> None:
        while not self._released.wait(RENEW_SECONDS):
            with suppress(PyMongoError):  # The next tick tries again.
                self.renew()

    def _release(self) -> None:
        self._released.set()
        try:
            with pymongo.timeout(5):
                self._collection.delete_one(self._mine)
        except PyMongoError as error:
            click.echo(
                f"The lock could not be released: {reason(error)}. "
                "It expires by itself within a minute.",
                err=True,
            )
