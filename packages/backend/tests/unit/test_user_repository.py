"""
Unit tests for UserRepository.get_password_hash (UC-USER-010).

The DB layer is mocked: these tests pin the repository contract (parameterized
query, not-found handling, no driver error leaking to the caller). The former
version imported a removed module path and used
``pytest.raises((ValueError, Exception))`` against the real DB, which passed on
any error, connection failures included.
"""

from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from app.modules.users.repositories.user_repository import UserRepository


@pytest.fixture
def repo():
    return UserRepository()


class TestGetPasswordHash:

    @pytest.mark.asyncio
    async def test_returns_hash_with_parameterized_query(self, repo):
        user_id = str(uuid4())
        db = AsyncMock()
        db.execute_single.return_value = {"password_hash": "$2b$12$abcdefghijklmnopqrstuv"}

        with patch.object(repo, "db_manager", db):
            result = await repo.get_password_hash(user_id)

        assert result == "$2b$12$abcdefghijklmnopqrstuv"
        query, param = db.execute_single.call_args.args
        assert "$1" in query and user_id not in query
        assert param == user_id

    @pytest.mark.asyncio
    async def test_nonexistent_user_raises_not_found(self, repo):
        db = AsyncMock()
        db.execute_single.return_value = None

        with patch.object(repo, "db_manager", db):
            with pytest.raises(ValueError, match="not found"):
                await repo.get_password_hash(str(uuid4()))

    @pytest.mark.asyncio
    async def test_driver_error_is_not_leaked(self, repo):
        """A driver error (e.g. invalid UUID, connection string in the message)
        becomes a generic ValueError: nothing from the DB reaches the caller."""
        db = AsyncMock()
        db.execute_single.side_effect = RuntimeError(
            "invalid input syntax for type uuid; dsn=postgresql://u:secret@host/db"
        )

        with patch.object(repo, "db_manager", db):
            with pytest.raises(ValueError) as exc_info:
                await repo.get_password_hash("invalid-uuid")

        message = str(exc_info.value)
        assert message == "Error retrieving user password"
        assert "secret" not in message and "postgresql" not in message
