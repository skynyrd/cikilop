import pytest
from pymongo.errors import OperationFailure, PyMongoError, ServerSelectionTimeoutError

from cikilop.store import reason

TIMEOUTS = "(configured timeouts: socketTimeoutMS: 20000.0ms, connectTimeoutMS: 20000.0ms)"


@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (
            ServerSelectionTimeoutError(
                f"a:1: refused {TIMEOUTS},b:2: timed out {TIMEOUTS}, Timeout: 30s, "
                f"Topology Description: <TopologyDescription id: 6b, servers: [{TIMEOUTS}]>"
            ),
            "a:1: refused,b:2: timed out",
        ),
        (OperationFailure("Authentication failed.", 18, {"ok": 0.0}), "Authentication failed"),
        (PyMongoError("something else"), "something else"),
    ],
    ids=["no server", "refused by the server", "other"],
)
def test_the_reason_is_short(error: PyMongoError, shown: str) -> None:
    assert reason(error) == shown
