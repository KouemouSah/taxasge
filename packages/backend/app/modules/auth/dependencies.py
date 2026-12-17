"""
Auth Dependencies - Central export for auth-related dependencies.

This module provides a single import point for commonly used auth dependencies:
- get_current_user: Get authenticated user from JWT token
- require_permission: Check single permission
- require_permissions: Check multiple permissions (at least one required)
"""

from app.modules.auth.middleware.auth_middleware import (
    get_current_user,
    get_current_user_optional,
    get_current_admin_user,
)
from fastapi import Depends

from app.modules.permissions.middleware.permission_middleware import (
    permission_required,
    permission_required_any,
    require_permission,
    require_any_permission,
    require_all_permissions,
    check_permission,
)

# Alias for backwards compatibility - require_permissions accepts a list
# and requires at least one permission (same as require_any_permission)
def require_permissions(permissions: list[str]):
    """
    Require at least one of the specified permissions.

    This is an alias for permission_required with the first permission,
    but supports a list syntax for compatibility.

    Usage:
        @router.get("/example")
        async def example(
            current_user=Depends(require_permissions(["perm1", "perm2"]))
        ):
            ...

    Args:
        permissions: List of permission names (at least one required)

    Returns:
        Dependency function that checks permissions
    """
    if not permissions:
        raise ValueError("At least one permission must be specified")

    # permission_required*/ return None (they are guards, not user providers),
    # and require_any_permission is a decorator, not a dependency. Callers of
    # require_permissions use the result as ``current_user``: return the user
    # once the guard passed. get_current_user is cached per request by
    # FastAPI, so the guard and this dependency share one lookup.
    guard = permission_required_any(*permissions)

    async def _require_permissions_dependency(
        _guard: None = Depends(guard),
        current_user=Depends(get_current_user),
    ):
        return current_user

    return _require_permissions_dependency


__all__ = [
    # Auth middleware
    "get_current_user",
    "get_current_user_optional",
    "get_current_admin_user",
    # Permission middleware
    "permission_required",
    "require_permission",
    "require_permissions",
    "require_any_permission",
    "require_all_permissions",
    "check_permission",
]
