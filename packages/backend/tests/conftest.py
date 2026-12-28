# -*- coding: utf-8 -*-
"""
Pytest Configuration and Fixtures
Phase 3 - Infrastructure Testing
"""
import os
import pytest
import sys
from pathlib import Path

# Add backend root to path
backend_root = Path(__file__).parent.parent
sys.path.insert(0, str(backend_root))

# Same environment as CI, whatever backend/.env holds: no database and no
# Redis. An environment variable wins over .env in pydantic settings, and
# this runs before app.config is imported. Without it, any route test that
# answered 4xx/5xx made request_telemetry_middleware open the real pool and
# write a telemetry row to the database named in .env (the live one on a
# developer machine). Database tests use TEST_DATABASE_URL
# (tests/integration/db), never DATABASE_URL.
os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""

from app.config import get_settings


# ---------------------------------------------------------------------------
# No Google Cloud from the test suite
# ---------------------------------------------------------------------------
# CI runners have no Application Default Credentials, so every GCP client
# fails there. A developer machine usually has them (gcloud auth
# application-default login): an unmocked path then reached the real
# project, e.g. FirebaseStorageService.initialize() writes and deletes
# _test/access_test.txt in the bucket. Credential discovery is refused
# for the whole session, so a test behaves the same everywhere and never
# touches a real project. Storage, FCM, Secret Manager and Vertex clients
# all resolve credentials through google.auth.default.
@pytest.fixture(scope="session", autouse=True)
def _no_google_cloud_credentials():
    from unittest.mock import patch

    import google.auth
    from google.auth.exceptions import DefaultCredentialsError

    def _refuse(*args, **kwargs):
        raise DefaultCredentialsError(
            "Google Cloud credentials are disabled in tests (tests/conftest.py): "
            "mock the client instead of reaching a real project."
        )

    with patch.object(google.auth, "default", _refuse):
        yield


# ---------------------------------------------------------------------------
# No outbound network from the test suite
# ---------------------------------------------------------------------------
# Refusing credentials is not enough: a client built from an explicit key,
# an anonymous client or a plain HTTP call still leaves the machine (seen:
# a 403 from the real bucket while billing was suspended). Every socket
# connection outside loopback fails for the whole session, so a test that
# relies on the network fails in the same way on a developer machine and
# in CI. Local services (test Postgres, a local HTTP stub) stay reachable,
# and so does the TEST_DATABASE_URL host (e.g. "postgres" in docker compose,
# a container address), resolved once when the session starts.
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}


def _test_database_addresses() -> set:
    import socket
    from urllib.parse import urlparse

    host = urlparse(os.environ.get("TEST_DATABASE_URL", "")).hostname
    if not host:
        return set()
    try:
        return {info[4][0] for info in socket.getaddrinfo(host, None)} | {host}
    except OSError:
        return {host}


def _is_loopback(address, allowed=frozenset()) -> bool:
    if not isinstance(address, tuple):
        return True  # AF_UNIX path or socketpair: never leaves the machine
    host = str(address[0]).lower()
    return (host in _LOOPBACK_HOSTS or host in allowed or host.startswith("127.")
            or host == "::ffff:127.0.0.1")


class OutboundNetworkBlocked(RuntimeError):
    pass


@pytest.fixture(scope="session", autouse=True)
def _no_outbound_network():
    import socket
    from unittest.mock import patch

    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    allowed = frozenset(a.lower() for a in _test_database_addresses())

    def _check(address):
        if not _is_loopback(address, allowed):
            raise OutboundNetworkBlocked(
                f"Outbound connection to {address!r} refused in tests (tests/conftest.py): "
                "mock the client or use a local stub."
            )

    def _connect(self, address):
        _check(address)
        return real_connect(self, address)

    def _connect_ex(self, address):
        _check(address)
        return real_connect_ex(self, address)

    with patch.object(socket.socket, "connect", _connect), patch.object(
        socket.socket, "connect_ex", _connect_ex
    ):
        yield


@pytest.fixture(scope="session")
def settings():
    """
    Fixture pour acceder aux settings de l'application
    Scope session = une seule fois pour tous les tests
    """
    return get_settings()


@pytest.fixture(scope="session")
def supabase_client(settings):
    """
    Fixture client Supabase avec credentials restaures Phase 3
    Utilise les variables d'environnement du .env restaure
    """
    try:
        from supabase import create_client
        client = create_client(settings.SUPABASE_URL, settings.SUPABASE_ANON_KEY)
        return client
    except ImportError:
        pytest.skip("supabase-py not installed")
    except Exception as e:
        pytest.fail(f"Failed to create Supabase client: {e}")


@pytest.fixture(scope="session")
def supabase_admin_client(settings):
    """
    Fixture client Supabase avec service role key (admin)
    Pour tests necessitant privileges eleves
    """
    try:
        from supabase import create_client
        client = create_client(settings.SUPABASE_URL, settings.SUPABASE_SERVICE_ROLE_KEY)
        return client
    except ImportError:
        pytest.skip("supabase-py not installed")
    except Exception as e:
        pytest.fail(f"Failed to create Supabase admin client: {e}")


@pytest.fixture(scope="function")
def mock_env(monkeypatch):
    """
    Fixture pour mocker les variables d'environnement dans les tests
    Scope function = reset apres chaque test
    """
    def _set_env(key, value):
        monkeypatch.setenv(key, value)
    return _set_env


@pytest.fixture(scope="session")
def backend_root_path():
    """Retourne le chemin racine du backend"""
    return backend_root


# =========================================================================
# TASK-M01-005 STEP 3: Test Fixtures for Password Security & Validation
# =========================================================================

@pytest.fixture
def password_service():
    """
    Fixture: Password service instance for testing
    TASK-M01-005 STEP 1: Password security fixes
    """
    from app.modules.auth.services.password_service import PasswordService
    return PasswordService()


@pytest.fixture
def mock_user_data():
    """
    Fixture: Mock user data for testing
    TASK-M01-005 STEP 2: User validation fixes
    """
    from uuid import uuid4
    from datetime import datetime
    from app.modules.users.models.user import UserRole, UserStatus

    return {
        "id": str(uuid4()),
        "email": "testuser@example.com",
        "role": UserRole.citizen,
        "status": UserStatus.active,
        "first_name": "Test",
        "last_name": "User",
        "phone": "+240222123456",
        "address": "Test Address",
        "city": "Malabo",
        "language": "es",
        "avatar_url": None,
        "created_at": datetime.utcnow(),
        "updated_at": datetime.utcnow(),
        "last_login": None
    }
