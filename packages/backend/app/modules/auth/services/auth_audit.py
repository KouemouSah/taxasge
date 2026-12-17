"""Authentication audit trail (audit_logs, entity_type='auth').

Shared by AuthService and PasswordChangeService. Never raises: an audit
failure must not block or break an authentication flow.
"""
import asyncio
import json
from typing import Any, Dict, Optional

from loguru import logger

from app.database.connection import db_manager


async def audit_auth_event(
    action: str,
    user_id: Optional[str] = None,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
) -> None:
    """Insert one auth event into audit_logs (logged, never raised, on failure)."""
    try:
        await db_manager.execute_command(
            """
            INSERT INTO audit_logs (
                user_id, entity_type, entity_id, action,
                new_values, ip_address, user_agent, created_at
            ) VALUES ($1, 'auth', COALESCE($2, 'system'), $3, $4, $5, $6, NOW())
            """,
            user_id,
            user_id or "system",
            action,
            json.dumps(details) if details else None,
            ip_address,
            user_agent,
        )
    except Exception as e:
        logger.warning(f"Failed to log auth audit event {action}: {e}")


def fire_and_forget(coro) -> "asyncio.Task":
    """Schedule a coroutine without awaiting it; log its failure if any."""
    task = asyncio.create_task(coro)
    task.add_done_callback(
        lambda t: logger.error(f"Background task failed: {t.exception()}")
        if not t.cancelled() and t.exception() else None
    )
    return task
