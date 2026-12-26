"""LangGraph checkpoint storage in the fab MongoDB database."""

from datetime import UTC

from langgraph.checkpoint.mongodb import MongoDBSaver
from pymongo import MongoClient

from fab.db.mongo import DEFAULT_DB


def create_checkpointer(uri: str, *, db_name: str | None = None) -> MongoDBSaver:
    """Saver on its own (sync) client; collections ``checkpoints`` / ``checkpoint_writes``.

    langgraph-checkpoint-mongodb 0.5 has no async saver: its async methods run the sync ones
    in a thread pool, which is fine inside the async graph. Creating it builds indexes
    (blocking), so call it at startup or via ``asyncio.to_thread``.
    """
    client: MongoClient[dict[str, object]] = MongoClient(
        uri, tz_aware=True, tzinfo=UTC, serverSelectionTimeoutMS=5000, appname="fab-checkpoints"
    )
    name = db_name or client.get_default_database(default=DEFAULT_DB).name
    return MongoDBSaver(client, db_name=name)
