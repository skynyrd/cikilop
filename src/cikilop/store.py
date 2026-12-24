"""The history in MongoDB: one document (a batch) for every migrate run, as in 1.x."""

import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from bson import ObjectId
from click import ClickException
from pymongo import ASCENDING, DESCENDING, MongoClient, ReadPreference, ReturnDocument, WriteConcern
from pymongo.collection import Collection
from pymongo.errors import InvalidURI, PyMongoError
from pymongo.read_concern import ReadConcern

from cikilop import signals
from cikilop.config import Config

Document = dict[str, Any]


class BatchClosedError(PyMongoError):
    """Another run has reverted the batch, which it can only do after this one lost the lock."""


@contextmanager
def connect(uri: str) -> Iterator[MongoClient[Document]]:
    try:
        # PyMongo would take `user:12` of `mongodb://user:12/34@host` for a server and name it in
        # its error message.
        if "@" in uri.partition("://")[2].partition("?")[0].partition("/")[2]:
            raise ValueError
        client: MongoClient[Document] = MongoClient(uri)
    except OSError as error:  # SSLError is one, too.
        raise ClickException(
            f"mongo_uri names a certificate or key file that cannot be used: {error.strerror}."
        ) from error
    except (InvalidURI, ValueError):
        # The text of these errors can contain a piece of the password.
        raise ClickException(
            "mongo_uri is not a valid MongoDB URI. It must begin with mongodb:// or mongodb+srv:// "
            "and special characters in the user name or password must be percent-encoded "
            "(for example %40 instead of @)."
        ) from None
    try:
        yield client
    finally:
        # After an interrupt close() could wait forever, see signals.py.
        if not signals.was_interrupted(sys.exception()):
            client.close()


def reason(error: PyMongoError) -> str:
    """The text of an error without the state of the driver, which would bury our own message."""
    text = re.sub(r" \(configured timeouts: .*?\)", "", str(error))
    return re.split(r", (?:Timeout|full error): ", text)[0].rstrip(".")


@dataclass(frozen=True)
class Batch:
    id: ObjectId
    to_undo: list[str]  # the last applied file comes first


class History:
    def __init__(self, client: MongoClient[Document], config: Config) -> None:
        collection = client[config.migrations_db_name][config.migrations_coll_name]
        concern = collection.write_concern
        # Whatever the URI says: stale reads would run a file twice, and with w=0 nobody would
        # notice that somebody else has the lock or that a file was not recorded.
        self.collection: Collection[Document] = collection.with_options(
            read_preference=ReadPreference.PRIMARY,
            read_concern=ReadConcern("local"),
            write_concern=concern if concern.acknowledged else WriteConcern(),
        )

    def applied(self) -> dict[str, datetime]:
        """The applied files, each with the date of its batch."""
        batches = self.collection.find({"is_reverted": False}).sort("created_at", ASCENDING)
        return {name: batch["created_at"] for batch in batches for name in _still_applied(batch)}

    def last_batch(self) -> Batch | None:
        batch = self.collection.find_one(
            {"is_reverted": False}, sort=[("created_at", DESCENDING), ("_id", DESCENDING)]
        )
        return Batch(batch["_id"], _still_applied(batch)[::-1]) if batch else None

    def open_batch(self) -> ObjectId:
        """Start a batch dated now; one that was left behind without any file is used again."""
        batch = self.collection.find_one_and_update(
            {"is_reverted": False, "migration_items": []},
            {"$currentDate": {"created_at": True, "updated_at": True}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        assert batch  # because of the upsert
        batch_id: ObjectId = batch["_id"]
        return batch_id

    def record_applied(self, batch_id: ObjectId, name: str) -> None:
        self._update(batch_id, {"$addToSet": {"migration_items": name}})

    def record_reverted(self, batch_id: ObjectId, name: str, *, is_last: bool) -> None:
        change: Document = {"$addToSet": {"reverted_items": name}}
        if is_last:
            change["$set"] = {"is_reverted": True}
        self._update(batch_id, change)

    def close_batch(self, batch_id: ObjectId) -> None:
        self._update(batch_id, {"$set": {"is_reverted": True}})

    def _update(self, batch_id: ObjectId, change: Document) -> None:
        change["$currentDate"] = {"updated_at": True}
        batch = {"_id": batch_id, "is_reverted": False}
        if not self.collection.update_one(batch, change).matched_count:
            if self.collection.find_one(batch_id):
                raise BatchClosedError("another run has already reverted the batch of this run")
            raise PyMongoError(f"the batch of this run is gone from {self.collection.full_name}")


def _still_applied(batch: Document) -> list[str]:
    reverted = batch.get("reverted_items", [])
    return [name for name in batch["migration_items"] if name not in reverted]
