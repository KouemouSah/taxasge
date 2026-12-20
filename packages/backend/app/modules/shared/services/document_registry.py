"""
Registry of verifiable documents (phase C — 2026-12-18, migration 344).

Inspection reports, formal notices (mise en demeure), seal notices, mission
reports and inspection exports carry a QR code that opens

    {FRONTEND_URL}/verify/document/{code}?t={token}

- `code`  : random, 12 base32 characters (60 bits), stored in
            document_verifications. It identifies the document without
            exposing any internal id.
- `token` : HMAC-SHA256(receipt verification secret, "facil-doc|v1|" + code),
            24 hex characters (96 bits). A forged or guessed code without its
            token is refused, and the domain string keeps these tokens
            distinct from receipt and licence tokens signed with the same key.

Inspection documents have ONE stable code per (doc_type, source_id): a PDF
regenerated later shows the same QR, and the public page reflects the live
state of the inspection. Exports are snapshots — one row per issue.
"""

import base64
import hashlib
import hmac
import json
import secrets
from typing import Any, Dict, Optional

import asyncpg


DOC_TYPES = frozenset({
    "inspection_report", "mise_en_demeure", "seal", "mission_report", "inspection_export",
    # Licence payment attestation (migration 346): proves the payment, NOT
    # the licence — its QR shows the live ministry processing progress.
    "payment_attestation",
    # Cash count report of a booked drawer (phase E4, migration 351):
    # aggregated amounts only, no personal data.
    "cash_arqueo",
})
SNAPSHOT_TYPES = frozenset({"inspection_export"})

_TOKEN_DOMAIN = "facil-doc|v1|"
_TOKEN_HEX = 24


def new_code() -> str:
    """12 random base32 characters (A-Z, 2-7)."""
    return base64.b32encode(secrets.token_bytes(10)).decode("ascii")[:12]


def _get_verification_secret() -> str:
    from app.core.secrets import get_receipt_verification_secret
    return get_receipt_verification_secret()


def document_token(code: str) -> str:
    return hmac.new(
        _get_verification_secret().encode(), f"{_TOKEN_DOMAIN}{code}".encode(), hashlib.sha256
    ).hexdigest()[:_TOKEN_HEX]


def verify_document_token(code: str, token: Optional[str]) -> bool:
    if not isinstance(code, str) or not isinstance(token, str) or len(token) != _TOKEN_HEX:
        return False
    return hmac.compare_digest(document_token(code), token.lower())


def _frontend_url() -> str:
    from app.config import get_settings
    return get_settings().FRONTEND_URL.rstrip("/")


def verification_url(code: str) -> str:
    base = _frontend_url()
    return f"{base}/verify/document/{code}?t={document_token(code)}"


def public_verify_host() -> str:
    """Host shown in printed "verify at …" labels, derived from FRONTEND_URL
    (never hard-coded: staging, prod and white-label domains differ)."""
    base = _frontend_url()
    host = base.split("://", 1)[-1]
    return f"{host}/verify"


async def ensure_document_code(
    db: asyncpg.Connection,
    doc_type: str,
    source_id: Any,
    entity_id: Any = None,
    issued_by: Any = None,
) -> str:
    """Stable code of a source-bound document (created on first issue)."""
    if doc_type not in DOC_TYPES or doc_type in SNAPSHOT_TYPES:
        raise ValueError(f"not a source-bound document type: {doc_type}")
    if source_id is None:
        raise ValueError("source_id is required")
    for _ in range(3):
        try:
            row = await db.fetchrow(
                """
            INSERT INTO document_verifications (code, doc_type, source_id, entity_id, issued_by)
            VALUES ($1, $2, $3::uuid, $4::uuid, $5::uuid)
            ON CONFLICT (doc_type, source_id) WHERE doc_type <> 'inspection_export'
            DO UPDATE SET doc_type = EXCLUDED.doc_type
            RETURNING code
            """,
                new_code(), doc_type, str(source_id),
                str(entity_id) if entity_id else None,
                str(issued_by) if issued_by else None,
            )
        except asyncpg.UniqueViolationError:  # random code collision — retry
            continue
        if row:
            return row["code"]
    raise RuntimeError("could not allocate a document code")


async def register_snapshot(
    db: asyncpg.Connection,
    doc_type: str,
    entity_id: Any,
    issued_by: Any,
    summary: Dict[str, Any],
) -> str:
    """New code for a snapshot document; `summary` is what the PDF prints."""
    if doc_type not in SNAPSHOT_TYPES:
        raise ValueError(f"not a snapshot document type: {doc_type}")
    for _ in range(3):
        try:
            return await db.fetchval(
                """
                INSERT INTO document_verifications
                    (code, doc_type, entity_id, issued_by, public_summary)
                VALUES ($1, $2, $3::uuid, $4::uuid, $5::jsonb)
                RETURNING code
                """,
                new_code(), doc_type,
                str(entity_id) if entity_id else None,
                str(issued_by) if issued_by else None,
                json.dumps(summary, default=str),
            )
        except asyncpg.UniqueViolationError:
            continue
    raise RuntimeError("could not allocate a document code")


# ----------------------------------------------------------------------------
# Public view — what the verification page may show. Whitelisted fields only:
# no agent names, no NIF, no amounts owed by a company, no internal ids.
# ----------------------------------------------------------------------------

_PAID_OBLIGATION_STATES = ("paid", "processing", "completed")


def _iso(value) -> Optional[str]:
    return value.isoformat() if value is not None and hasattr(value, "isoformat") else None


async def _attestation_view(db, license_id) -> Optional[Dict[str, Any]]:
    """Live view of a licence payment attestation.

    state 'paid'     → paid, the ministries are still processing;
    state 'complete' → every obligation processed, licence delivered.
    A licence that fell back below 'paid' (data correction) vouches nothing.
    """
    row = await db.fetchrow(
        """
        SELECT cl.status, cl.fiscal_year, cl.amount_paid,
               cl.attestation_generated_at, c.legal_name,
               COUNT(lo.id) FILTER (WHERE lo.status <> 'cancelled') AS obligations,
               COUNT(lo.id) FILTER (WHERE lo.status IN ('completed', 'waived'))
                   AS processed
        FROM commercial_licenses cl
        JOIN companies c ON c.id = cl.company_id
        LEFT JOIN license_obligations lo ON lo.license_id = cl.id
        WHERE cl.id = $1
        GROUP BY cl.id, c.legal_name
        """,
        license_id,
    )
    if not row:
        return None
    if row["status"] == "closed":
        state = "closed"
    elif row["status"] in ("paid", "complete"):
        state = row["status"]
    else:
        return None
    return {
        "company_name": row["legal_name"],
        "document_date": _iso(row["attestation_generated_at"]),
        "state": state,
        "summary": {
            "fiscal_year": row["fiscal_year"],
            "obligations": row["obligations"],
            "processed": row["processed"],
            "amount_paid": float(row["amount_paid"] or 0),
            "currency": "XAF",
        },
    }


async def _inspection_view(db, doc_type: str, source_id) -> Optional[Dict[str, Any]]:
    row = await db.fetchrow(
        """
        SELECT fi.inspection_date, fi.status, fi.result,
               fi.mise_en_demeure_deadline, fi.mise_en_demeure_obligations,
               fi.seal_approved_at, fi.mise_en_demeure_issued, c.legal_name,
               fi.seal_lifted_at
        FROM field_inspections fi
        LEFT JOIN companies c ON c.id = fi.company_id
        WHERE fi.id = $1
        """,
        source_id,
    )
    if not row:
        return None
    view: Dict[str, Any] = {
        "company_name": row["legal_name"],
        "document_date": _iso(row["inspection_date"]),
    }
    if doc_type == "inspection_report":
        view["state"] = row["result"]
    elif doc_type == "mise_en_demeure":
        if not row["mise_en_demeure_issued"]:
            return None  # notice withdrawn or never issued: nothing to vouch for
        raw = row["mise_en_demeure_obligations"]
        ids = json.loads(raw) if isinstance(raw, str) else (raw or [])
        unpaid = 0
        if ids:
            unpaid = await db.fetchval(
                """
                SELECT count(*) FROM license_obligations
                WHERE id = ANY($1::uuid[]) AND status <> ALL($2::text[])
                """,
                ids, list(_PAID_OBLIGATION_STATES),
            )
        deadline = row["mise_en_demeure_deadline"]
        view["deadline"] = _iso(deadline)
        if not unpaid:
            view["state"] = "settled"
        else:
            from datetime import datetime, timezone
            overdue = deadline is not None and deadline < datetime.now(timezone.utc)
            view["state"] = "overdue" if overdue else "pending"
    elif doc_type == "seal":
        view["state"] = {
            "seal_proposed": "proposed",
            "seal_approved": "approved",
            "seal_rejected": "rejected",
        }.get(row["status"], "closed")
        if row.get("seal_lifted_at") is not None:
            view["state"] = "closed"  # seal lifted (M2)
        view["decided_at"] = _iso(row["seal_approved_at"])
    return view


async def public_view(db: asyncpg.Connection, code: str, token: Optional[str]) -> Optional[Dict[str, Any]]:
    """Public data of a registered document, or None (unknown code, bad token,
    or vanished source — the caller answers all three identically)."""
    if not isinstance(code, str) or not code.isalnum() or len(code) > 16:
        return None
    code = code.upper()
    if not verify_document_token(code, token):
        return None
    reg = await db.fetchrow(
        """
        SELECT dv.doc_type, dv.source_id, dv.public_summary, dv.issued_at,
               dv.revoked_at, e.name AS entity_name
        FROM document_verifications dv
        LEFT JOIN entities e ON e.id = dv.entity_id
        WHERE dv.code = $1
        """,
        code,
    )
    if not reg:
        return None
    view: Dict[str, Any] = {
        "code": code,
        "doc_type": reg["doc_type"],
        "issued_at": _iso(reg["issued_at"]),
        "entity_name": reg["entity_name"],
        "revoked": reg["revoked_at"] is not None,
    }
    doc_type = reg["doc_type"]
    if doc_type in SNAPSHOT_TYPES:
        summary = reg["public_summary"]
        if isinstance(summary, str):
            summary = json.loads(summary)
        view["summary"] = {
            k: summary.get(k) for k in (
                "period", "inspections", "conforme", "non_conforme",
                "total_collected", "currency",
            )
        }
        return view
    if doc_type == "payment_attestation":
        detail = await _attestation_view(db, reg["source_id"])
        if detail is None:
            return None
        view.update(detail)
        return view
    if doc_type == "cash_arqueo":
        row = await db.fetchrow(
            """
            SELECT cs.kind, cs.status, cs.business_date, cs.opening_float,
                   cs.expected_cash, cs.expected_check, cs.counted_cash,
                   cs.counted_check, cs.variance, cs.payments_count,
                   el.location_name
            FROM cash_sessions cs
            LEFT JOIN entity_locations el ON el.id = cs.treasury_location_id
            WHERE cs.id = $1
            """,
            reg["source_id"],
        )
        if not row or row["status"] != "booked":
            return None
        from app.modules.payments.services.cash_arqueo_service import arqueo_public_summary
        view.update({
            "document_date": _iso(row["business_date"]),
            "state": "booked",
            "summary": arqueo_public_summary(dict(row), row["location_name"]),
        })
        return view
    if doc_type == "mission_report":
        row = await db.fetchrow(
            """
            SELECT fm.mission_date, fm.status, el.location_name
            FROM field_missions fm
            LEFT JOIN entity_locations el ON el.id = fm.entity_location_id
            WHERE fm.id = $1
            """,
            reg["source_id"],
        )
        if not row:
            return None
        # M6: aggregated counts only (site, controls, outcomes) — no agent,
        # company or amount on the public page. One indexed aggregate
        # (field_inspections.mission_id): this endpoint is unauthenticated.
        counts = await db.fetchrow(
            """
            SELECT COUNT(*) AS inspections,
                   COUNT(*) FILTER (WHERE result = 'conforme') AS conforme,
                   COUNT(*) FILTER (WHERE result = 'non_conforme') AS non_conforme
            FROM field_inspections
            WHERE mission_id = $1 AND status <> 'cancelled'
            """,
            reg["source_id"],
        ) or {}
        from app.modules.inspections.services.mission_stats_service import (
            MissionStatsService,
        )
        view.update({
            "document_date": _iso(row["mission_date"]),
            "state": row["status"],
            "summary": MissionStatsService.public_summary({
                "site_name": row.get("location_name"), "summary": dict(counts),
            }),
        })
        return view
    detail = await _inspection_view(db, doc_type, reg["source_id"])
    if detail is None:
        return None
    view.update(detail)
    return view
