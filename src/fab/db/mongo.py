"""MongoDB client factory and index definitions (SPEC §3 data model)."""

from datetime import UTC
from typing import Any

from pymongo import ASCENDING, DESCENDING, AsyncMongoClient, IndexModel
from pymongo.asynchronous.database import AsyncDatabase

Doc = dict[str, Any]
DEFAULT_DB = "fab"

INDEXES: dict[str, list[IndexModel]] = {
    "tasks": [
        IndexModel([("status", ASCENDING), ("created_at", DESCENDING)], name="status_created"),
        IndexModel([("created_at", DESCENDING)], name="created_desc"),
    ],
    "runs": [
        IndexModel(
            [("task_id", ASCENDING), ("attempt_no", ASCENDING)], name="task_attempt", unique=True
        ),
    ],
    "interactions": [
        IndexModel([("task_id", ASCENDING), ("created_at", ASCENDING)], name="task_created"),
        # At most one open interaction per task: `open_task_id` exists only while unanswered.
        IndexModel(
            [("open_task_id", ASCENDING)],
            name="one_open_per_task",
            unique=True,
            partialFilterExpression={"open_task_id": {"$exists": True}},
        ),
    ],
    "events": [
        IndexModel([("task_id", ASCENDING), ("ts", ASCENDING)], name="task_ts"),
    ],
}


def create_client(uri: str, *, timeout_ms: int = 5000) -> AsyncMongoClient[Doc]:
    """Client returning timezone-aware UTC datetimes."""
    return AsyncMongoClient(
        uri,
        tz_aware=True,
        tzinfo=UTC,
        serverSelectionTimeoutMS=timeout_ms,
        appname="fab",
    )


def get_database(client: AsyncMongoClient[Doc]) -> AsyncDatabase[Doc]:
    """Database named in the URI path (``mongodb://host/<db>``), else ``fab``."""
    return client.get_default_database(default=DEFAULT_DB)


async def ensure_indexes(db: AsyncDatabase[Doc]) -> None:
    """Create all indexes; safe to call on every start."""
    for collection, indexes in INDEXES.items():
        await db[collection].create_indexes(indexes)
