"""Integration fixtures: one throwaway MongoDB container per session, one database per test."""

from collections.abc import AsyncIterator, Iterator

import pytest
from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase

from fab.db.mongo import create_client, ensure_indexes

MONGO_IMAGE = "mongo:7"


def _docker_available() -> bool:
    try:
        import docker

        docker.from_env().ping()
    except Exception:
        return False
    return True


@pytest.fixture(scope="session")
def mongo_url() -> Iterator[str]:
    if not _docker_available():
        pytest.skip("Docker is not available: integration tests need a Mongo container")
    from testcontainers.community.mongodb import MongoDbContainer

    with MongoDbContainer(MONGO_IMAGE) as container:
        yield container.get_connection_url()


@pytest.fixture
async def mongo_client(mongo_url: str) -> AsyncIterator[AsyncMongoClient[dict[str, object]]]:
    client = create_client(mongo_url)
    try:
        yield client
    finally:
        await client.close()


@pytest.fixture
async def db(
    mongo_client: AsyncMongoClient[dict[str, object]], request: pytest.FixtureRequest
) -> AsyncIterator[AsyncDatabase[dict[str, object]]]:
    name = f"fab_test_{abs(hash(request.node.nodeid)) % 10**10}"
    database = mongo_client[name]
    await ensure_indexes(database)
    try:
        yield database
    finally:
        await mongo_client.drop_database(name)
