"""
Guard for debug / diagnostic HTTP endpoints.

Policy (incident 2026-12-14, debug endpoints were used for reconnaissance):
1. Disabled by default everywhere -> 404 (indistinguishable from a missing route).
2. When ``ENABLE_DEBUG_ENDPOINTS=true`` (local troubleshooting only), an admin
   JWT is still required.

Usage on a route::

    @router.get("/debug/x", dependencies=DEBUG_ENDPOINT_DEPENDENCIES)

The enable-check is listed first so a disabled endpoint answers 404 before any
authentication error could reveal that it exists.
"""

from fastapi import Depends, HTTPException, status

from app.config import get_settings
from app.modules.auth.middleware.auth_middleware import get_current_admin_user

__all__ = ["require_debug_endpoints_enabled", "DEBUG_ENDPOINT_DEPENDENCIES"]


def require_debug_endpoints_enabled() -> None:
    if not get_settings().ENABLE_DEBUG_ENDPOINTS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


DEBUG_ENDPOINT_DEPENDENCIES = [
    Depends(require_debug_endpoints_enabled),
    Depends(get_current_admin_user),
]
