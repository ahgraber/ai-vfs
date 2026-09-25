"""MongoDB provisioning shared by the integration suites."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import importlib.util
import os

import pytest


@asynccontextmanager
async def mongo_database(suite: str) -> AsyncIterator[str]:
    """Yield a ``mongodb://`` URI for an empty ``aivfs_<suite>_<worker>`` database, then drop it.

    Skips the calling test when ``motor`` or the server is unavailable.
    """
    base_uri = os.environ.get("AIVFS_TEST_MONGO_URI")
    if importlib.util.find_spec("motor") is None or not base_uri:
        pytest.skip("requires motor and AIVFS_TEST_MONGO_URI")
    from motor.motor_asyncio import AsyncIOMotorClient
    from pymongo.errors import PyMongoError

    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    database = f"aivfs_{suite}_{worker}"
    scheme, _, remainder = base_uri.rstrip("/").partition("://")
    uri = f"{scheme}://{remainder.split('/', 1)[0]}/{database}"
    client = AsyncIOMotorClient(uri, serverSelectionTimeoutMS=3000)
    try:
        await client.drop_database(database)
    except (PyMongoError, OSError) as exc:
        client.close()
        pytest.skip(f"MongoDB unreachable: {exc}")
    try:
        yield uri
    finally:
        try:
            await client.drop_database(database)
        except (PyMongoError, OSError):
            pass  # best-effort teardown; the next run drops it
        finally:
            client.close()
