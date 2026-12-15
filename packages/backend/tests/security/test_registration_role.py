"""Public sign-up must never grant a privileged role (incident 2026-12-14: signup as admin)."""

import pytest
from pydantic import ValidationError

from app.modules.auth.api.auth_routes import RegisterRequest
from app.modules.users.models.user import SELF_REGISTRATION_ROLES, UserRole

BASE = dict(
    email="new.user@example.com",
    verification_code="123456",
    password="Str0ng!Passw0rd",
    first_name="Ana",
    last_name="Nguema",
    phone="222123456",
)


@pytest.mark.parametrize("role", ["admin", "agent", "funcionario", "accountant", "super_admin", "ADMIN", ""])
def test_privileged_or_unknown_roles_rejected(role):
    with pytest.raises(ValidationError):
        RegisterRequest(**BASE, role=role)


@pytest.mark.parametrize("role", ["citizen", "business"])
def test_public_roles_accepted(role):
    assert RegisterRequest(**BASE, role=role).role == role


def test_default_role_is_citizen():
    assert RegisterRequest(**BASE).role == "citizen"


def test_every_privileged_enum_value_is_excluded():
    # Guards against someone adding a new privileged UserRole and forgetting sign-up.
    privileged = {r.value for r in UserRole} - SELF_REGISTRATION_ROLES
    assert {"admin", "agent", "funcionario", "accountant"} <= privileged
    for role in privileged:
        with pytest.raises(ValidationError):
            RegisterRequest(**BASE, role=role)
