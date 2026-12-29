# -*- coding: utf-8 -*-
"""
Auth hardening A2, against a real Postgres (rolled back): after a failed
verification e-mail only the code of that request is removed - never a newer
code requested meanwhile, never an agent/admin invitation.
"""
import uuid
from contextlib import asynccontextmanager

import pytest

pytestmark = pytest.mark.asyncio


class _ConnDB:
    """db_manager facade bound to the test transaction."""

    def __init__(self, conn):
        self.c = conn

    async def execute_single(self, query, *args):
        return await self.c.fetchrow(query, *args)

    async def execute_command(self, query, *args):
        return await self.c.execute(query, *args)

    @asynccontextmanager
    async def get_connection(self):
        yield self.c


def _repo(conn):
    from app.modules.auth.repositories.pending_registration_repository import PendingRegistrationRepository
    repo = PendingRegistrationRepository()
    repo.db_manager = _ConnDB(conn)
    return repo


async def _count(conn, email):
    return await conn.fetchval("SELECT COUNT(*) FROM pending_registrations WHERE email = $1", email)


async def test_the_failed_code_is_removed(conn):
    repo = _repo(conn)
    email = f"a2-{uuid.uuid4().hex[:8]}@fixture.invalid"
    await repo.create(email, "111111")
    assert await repo.delete_unsent_code(email, "111111") is True
    assert await _count(conn, email) == 0


async def test_a_newer_code_requested_meanwhile_is_kept(conn):
    repo = _repo(conn)
    email = f"a2-{uuid.uuid4().hex[:8]}@fixture.invalid"
    await repo.create(email, "111111")  # request 1 (its e-mail will fail)
    await repo.create(email, "222222")  # request 2 replaced it, e-mail sent
    assert await repo.delete_unsent_code(email, "111111") is False
    assert await _count(conn, email) == 1


async def test_an_invitation_is_never_removed(conn):
    repo = _repo(conn)
    email = f"a2-{uuid.uuid4().hex[:8]}@fixture.invalid"
    await repo.create_agent_invitation(email, "111111", {"first_name": "Eva"}, {"agent_type": "x"}, str(uuid.uuid4()))
    assert await repo.delete_unsent_code(email, "111111") is False
    assert await _count(conn, email) == 1
