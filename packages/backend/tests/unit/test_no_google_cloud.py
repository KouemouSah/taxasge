"""The suite never reaches a real Google Cloud project (tests/conftest.py)."""

import pytest
from google.auth.exceptions import DefaultCredentialsError


def test_credential_discovery_is_refused() -> None:
    import google.auth

    with pytest.raises(DefaultCredentialsError, match="disabled in tests"):
        google.auth.default()


def test_storage_client_cannot_reach_the_bucket() -> None:
    from google.cloud import storage

    with pytest.raises(DefaultCredentialsError):
        storage.Client(project="taxasge-dev")


def test_no_database_or_redis_from_backend_env() -> None:
    """CI parity: a stray pool or cache never reaches a real server."""
    from app.config import get_settings

    settings = get_settings()
    assert not settings.DATABASE_URL
    assert not settings.REDIS_URL


@pytest.mark.asyncio
async def test_pool_refuses_to_open_without_network() -> None:
    from app.database.connection import DatabaseManager

    with pytest.raises(ValueError, match="DATABASE_URL is not configured"):
        await DatabaseManager().connect()


def test_outbound_socket_is_refused() -> None:
    """Any connection outside loopback fails, whatever library opens it."""
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        with pytest.raises(RuntimeError, match="refused in tests"):
            s.connect(("8.8.8.8", 443))


def test_loopback_socket_is_allowed() -> None:
    """Local services (test Postgres, local stubs) stay reachable."""
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as c:
            c.connect(srv.getsockname())


def test_test_database_host_is_allowed() -> None:
    """The TEST_DATABASE_URL host (e.g. a compose container address) stays reachable."""
    from tests.conftest import _is_loopback

    assert not _is_loopback(("10.0.0.5", 5432))
    assert _is_loopback(("10.0.0.5", 5432), frozenset({"10.0.0.5"}))
