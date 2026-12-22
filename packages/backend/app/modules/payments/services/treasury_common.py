"""Shared treasury helpers (phase F4): permissions, recipients, events,
documents in storage, rules, business days.

Every helper that talks to the outside (events, storage) never lets a
failure undo a money transition: it logs and returns a neutral value,
except the upload, whose failure is a business error (no proof, no step).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional
from uuid import UUID

from loguru import logger

MAX_DOCUMENT_BYTES = 5 * 1024 * 1024
DOCUMENT_MIME = {
    b"%PDF-": "application/pdf",
    b"\x89PNG\r\n\x1a\n": "image/png",
    b"\xff\xd8\xff": "image/jpeg",
}

# Effective permissions of a user: role grants + unexpired user grants.
_PERMS_CTE = """
    WITH perms AS (
        SELECT p.name FROM user_permissions up
        JOIN permissions p ON p.id = up.permission_id
        WHERE up.user_id = $1::uuid AND COALESCE(up.granted, true)
          AND (up.expires_at IS NULL OR up.expires_at > now())
        UNION
        SELECT p.name FROM users u
        JOIN role_permissions rp ON rp.role_id = u.role_id AND rp.granted
        JOIN permissions p ON p.id = rp.permission_id
        WHERE u.id = $1::uuid
    )
"""


async def user_flags(conn, user_id, names: Iterable[str]) -> Dict[str, Any]:
    """{permission: bool} + 'entity_code': the entity of the user's active
    agent profile (supervisor profile first), None when there is none."""
    names = list(names)
    row = await conn.fetchrow(_PERMS_CTE + """
        SELECT ARRAY(SELECT name FROM perms WHERE name = ANY($2::text[])) AS held,
               (SELECT e.code FROM agent_profiles ap
                JOIN entities e ON e.id = ap.entity_id
                WHERE ap.user_id = $1::uuid AND ap.is_active
                ORDER BY COALESCE(ap.is_supervisor, false) DESC, ap.created_at
                LIMIT 1) AS entity_code
    """, str(user_id), names)
    held = set(row["held"] or [])
    out: Dict[str, Any] = {n: n in held for n in names}
    out["entity_code"] = row["entity_code"]
    return out


async def recipients(conn, permission: str, *, entity_code: Optional[str] = None,
                     exclude: Iterable[Any] = ()) -> List[Dict[str, Any]]:
    """Active users holding `permission` (role or user grant), optionally
    limited to the agents of one entity."""
    rows = await conn.fetch("""
        SELECT DISTINCT u.id, u.email, u.phone_number, u.full_name, u.preferred_language
        FROM users u
        WHERE u.email IS NOT NULL AND u.status = 'active'
          AND u.id <> ALL($2::uuid[])
          AND (EXISTS (SELECT 1 FROM role_permissions rp JOIN permissions p ON p.id = rp.permission_id
                       WHERE rp.role_id = u.role_id AND rp.granted AND p.name = $1)
               OR EXISTS (SELECT 1 FROM user_permissions up JOIN permissions p ON p.id = up.permission_id
                          WHERE up.user_id = u.id AND COALESCE(up.granted, true)
                            AND (up.expires_at IS NULL OR up.expires_at > now())
                            AND p.name = $1))
          AND ($3::text IS NULL OR EXISTS (
                SELECT 1 FROM agent_profiles ap JOIN entities e ON e.id = ap.entity_id
                WHERE ap.user_id = u.id AND ap.is_active AND e.code = $3))
    """, permission, [UUID(str(e)) for e in exclude if e], entity_code)
    return [dict(r) for r in rows]


def publish(event_type, rows: List[Dict[str, Any]], metadata: Dict[str, Any]) -> int:
    """One event per recipient; never raises."""
    try:
        from app.core.events import EventBus
        for r in rows:
            EventBus.publish_nowait(event_type, {
                "user_id": str(r["id"]),
                "user_email": r["email"],
                "user_phone": r["phone_number"],
                "user_name": r["full_name"],
                "preferred_language": r["preferred_language"] or "es",
                "metadata": dict(metadata),
            })
        return len(rows)
    except Exception as e:
        logger.error("Treasury notification failed: {}", e)
        return 0


async def alert_once(conn, kind: str, scope: str, today: Optional[date] = None) -> bool:
    """True the first time (kind, scope) is alerted today."""
    got = await conn.fetchval("""
        INSERT INTO treasury_alert_log (kind, scope, alert_date) VALUES ($1, $2, $3)
        ON CONFLICT DO NOTHING RETURNING 1
    """, kind, scope[:80], today or await business_today(conn))
    return bool(got)


def money(v: Any) -> str:
    return f"{float(v or 0):,.0f}".replace(",", " ")


def to_public(row: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(row)
    for k, v in list(out.items()):
        if isinstance(v, UUID):
            out[k] = str(v)
        elif isinstance(v, Decimal):
            out[k] = float(v)
        elif isinstance(v, (date, datetime)):
            out[k] = v.isoformat()
    return out


def is_production() -> bool:
    from app.config import get_settings
    return get_settings().ENVIRONMENT == "production"


async def rule_int(conn, code: str, default: int) -> int:
    try:
        v = await conn.fetchval(
            "SELECT (rule_value #>> '{}')::int FROM system_rules "
            "WHERE rule_code = $1 AND is_active LIMIT 1", code)
        return int(v) if v is not None and int(v) >= 0 else default
    except Exception:
        return default


async def business_today(conn) -> date:
    """Business date of Equatorial Guinea (same source as the cash sessions)."""
    return await conn.fetchval("SELECT (NOW() AT TIME ZONE 'Africa/Malabo')::date")


def business_days_between(start: date, end: date) -> int:
    """Mon-Fri days strictly after `start` up to `end` (public holidays are
    not modelled: the rule is configurable instead)."""
    if end <= start:
        return 0
    days, d = 0, start
    while d < end:
        d += timedelta(days=1)
        if d.weekday() < 5:
            days += 1
    return days


def sniff_document(content: bytes, error_cls) -> str:
    if not content:
        raise error_cls("DOCUMENT_REQUIRED")
    if len(content) > MAX_DOCUMENT_BYTES:
        raise error_cls("DOCUMENT_TOO_LARGE")
    for magic, mime in DOCUMENT_MIME.items():
        if content.startswith(magic):
            return mime
    raise error_cls("DOCUMENT_TYPE_NOT_ALLOWED")


async def upload_document(user_id: str, owner_id: str, prefix: str, filename: str,
                          content: bytes, mime: str, error_cls) -> str:
    from app.modules.documents.services.storage_service import (
        ensure_storage_initialized, firebase_storage_service,
    )
    safe = "".join(c for c in (filename or "file") if c.isalnum() or c in "._-")[:80] or "file"
    try:
        await ensure_storage_initialized()
        result = await firebase_storage_service.upload_user_document(
            user_id=user_id, application_id=owner_id, file=content,
            metadata={
                "filename": f"{prefix}-{safe}", "mime_type": mime,
                "uploadedBy": user_id,
                "uploadedAt": datetime.now(timezone.utc).isoformat(),
                "applicationId": owner_id,
                "documentType": prefix,
            },
        )
    except Exception as e:
        logger.error("Treasury document upload failed ({}): {}", prefix, e)
        raise error_cls("STORAGE_UNAVAILABLE")
    return result.file_path


async def delete_document(file_path: Optional[str]) -> None:
    """Compensation of an upload whose transaction failed; never raises."""
    if not file_path:
        return
    try:
        from app.modules.documents.services.storage_service import firebase_storage_service
        if not await firebase_storage_service.delete_file(file_path):
            logger.error("Orphan treasury document not deleted: {}", file_path)
    except Exception as e:
        logger.error("Orphan treasury document not deleted: {} ({})", file_path, e)


async def signed_url(file_path: Optional[str]) -> Optional[str]:
    """Short-lived URL generated at read time (never stored)."""
    if not file_path:
        return None
    try:
        from app.modules.documents.services.storage_service import (
            ensure_storage_initialized, firebase_storage_service,
        )
        await ensure_storage_initialized()
        blob = firebase_storage_service.bucket.blob(file_path)
        return firebase_storage_service.generate_signed_url(
            blob, expiration=timedelta(minutes=15), method="GET")
    except Exception as e:
        logger.warning("Signed URL failed for treasury document: {}", e)
        return None
