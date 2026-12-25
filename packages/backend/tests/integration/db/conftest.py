"""Database tests: run against a throwaway Postgres only.

The connection comes from TEST_DATABASE_URL and nothing else. These files
used to read DATABASE_URL from backend/.env: on a workstation with a valid
.env they ran against the live database. Each test runs in a transaction
that is rolled back.

Local run (throwaway container, as in the CI db-tests job):
    docker run -d --name taxasge-testdb -e POSTGRES_PASSWORD=testpw \\
        -e POSTGRES_DB=taxasge_test -p 55432:5432 pgvector/pgvector:pg16
    export TEST_DATABASE_URL=postgresql://postgres:testpw@127.0.0.1:55432/taxasge_test
    DATABASE_URL=$TEST_DATABASE_URL python scripts/deploy/init_database.py   # exit 4
    psql "$TEST_DATABASE_URL" -f tests/integration/db/bootstrap_admin.sql
    DATABASE_URL=$TEST_DATABASE_URL python scripts/deploy/init_database.py   # exit 0
    pytest tests/integration/db --no-cov
"""

import os
from urllib.parse import urlparse

import asyncpg
import pytest
import pytest_asyncio

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "postgres"}


def _require_throwaway_url() -> str:
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set: database tests need a throwaway Postgres")
    host = urlparse(TEST_DATABASE_URL).hostname or ""
    if host not in _LOCAL_HOSTS and os.environ.get("TEST_DATABASE_ALLOW_REMOTE") != "1":
        pytest.fail(
            f"Refusing TEST_DATABASE_URL on host {host!r}: database tests write "
            f"(rolled back) and must target a throwaway local Postgres."
        )
    return TEST_DATABASE_URL


@pytest_asyncio.fixture(scope="function")
async def conn():
    """Connection inside an outer transaction rolled back after the test."""
    c = await asyncpg.connect(_require_throwaway_url())
    tr = c.transaction()
    await tr.start()
    try:
        yield c
    finally:
        await tr.rollback()
        await c.close()


@pytest_asyncio.fixture(scope="function")
async def world():
    """Committed review world (citizen, two CNEDOGE agents, one request held by
    the first), deleted afterwards: see review_world.py."""
    from tests.integration.db.review_world import World, _cleanup, _setup

    w = World(_require_throwaway_url())
    c = await w.connect()
    try:
        async with c.transaction():
            await _setup(c, w)
        yield w
    finally:
        await _cleanup(c, w)
        await c.close()
