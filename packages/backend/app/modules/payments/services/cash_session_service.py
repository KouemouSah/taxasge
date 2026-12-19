"""
Cash sessions (phase E2): the drawer of a counter agent or a field inspector.

Every cash/cheque payment an agent validates at the counter, and every cash
payment an inspector collects in the field, is written to the agent's open
session IN THE SAME TRANSACTION as the validation / collection. The session
is opened automatically at the first payment.

Rules (decisions validated 2026-12-19):
  * one open session per (agent, kind) — partial unique index;
  * cheques are counter-only (field collection is cash only, phase M1);
  * an agent with a non-historical session still open/closed (not handed
    over) past CASH_MAX_UNREMITTED_HOURS_COUNTER (24 h) / _FIELD (48 h), or
    holding CASH_MAX_HELD_XAF or more (when set), cannot take cash/cheques
    nor open a session until remittance — unless a supervisor lifted the
    block (time-boxed, audited);
  * the ledger is append-only: a correction is a reversal line.

Lock order (100+ agents): cash_sessions FOR UPDATE → service_payments.
Counter and field sessions are distinct rows (kind), so the counter path
(session → payment → licence) and the field path (licence → inspection →
session → payment) never wait on the same session row: no lock cycle.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import date
from decimal import Decimal
from typing import Any, Dict, Optional
from uuid import UUID

from app.modules.inspections.services.field_scope import (
    FIELD_ERROR_MESSAGES,
    FieldConflictError,
    FieldError,
)

logger = logging.getLogger(__name__)

KINDS = ("counter", "field")
CASH_METHODS = ("cash", "check")
# Not handed over yet: these sessions are the agent's responsibility.
UNREMITTED_STATUSES = ("open", "closed")

CASH_ERROR_MESSAGES: Dict[str, tuple] = {
    "CASH_BLOCKED_UNREMITTED": (
        "Tiene una caja sin remitir desde hace demasiado tiempo. Ciérrela y "
        "entréguela a su supervisor antes de cobrar en efectivo.",
        "Vous avez une caisse non remise depuis trop longtemps. Clôturez-la et "
        "remettez-la à votre superviseur avant d'encaisser des espèces.",
        "You have a cash session not handed over for too long. Close it and "
        "hand it to your supervisor before taking cash.",
    ),
    "CASH_BLOCKED_CEILING": (
        "El efectivo en su poder alcanzó el tope autorizado. Haga una remesa "
        "intermedia a su supervisor.",
        "Les espèces que vous détenez ont atteint le plafond autorisé. Faites "
        "une remise intermédiaire à votre superviseur.",
        "The cash you hold reached the authorised ceiling. Make an "
        "intermediate remittance to your supervisor.",
    ),
    "CASH_SESSION_ALREADY_OPEN": (
        "Ya tiene una caja abierta.",
        "Vous avez déjà une caisse ouverte.",
        "You already have an open cash session.",
    ),
    "CASH_NO_OPEN_SESSION": (
        "No tiene ninguna caja abierta.",
        "Vous n'avez aucune caisse ouverte.",
        "You have no open cash session.",
    ),
    "CASH_FIELD_CHECK_FORBIDDEN": (
        "En terreno solo se cobra en efectivo.",
        "Sur le terrain, seules les espèces sont acceptées.",
        "Only cash is accepted in the field.",
    ),
    "CASH_INVALID_KIND": (
        "Tipo de caja no válido.",
        "Type de caisse non valide.",
        "Invalid cash session kind.",
    ),
    "CASH_INVALID_FLOAT": (
        "El fondo de caja no puede ser negativo.",
        "Le fonds de caisse ne peut pas être négatif.",
        "The opening float cannot be negative.",
    ),
    "CASH_OUT_OF_SCOPE": (
        "Este agente no pertenece a su ámbito.",
        "Cet agent n'appartient pas à votre périmètre.",
        "This agent is outside your scope.",
    ),
    "CASH_SELF_LIFT": (
        "No puede desbloquear su propia caja.",
        "Vous ne pouvez pas lever le blocage de votre propre caisse.",
        "You cannot lift the block on your own cash session.",
    ),
    "CASH_NOT_BLOCKED": (
        "Este agente no está bloqueado.",
        "Cet agent n'est pas bloqué.",
        "This agent is not blocked.",
    ),
    "CASH_INVALID_PERIOD": (
        "Periodo inválido: la fecha de inicio debe ser anterior a la de fin (máximo 366 días).",
        "Période invalide : la date de début doit précéder la date de fin (366 jours au plus).",
        "Invalid period: the start date must precede the end date (366 days at most).",
    ),
    "CASH_PAYMENT_NOT_IN_SESSION": (
        "Este pago no figura en ninguna caja.",
        "Ce paiement ne figure dans aucune caisse.",
        "This payment is not in any cash session.",
    ),
    "CASH_ALREADY_REVERSED": (
        "Este cobro ya fue anulado en caja.",
        "Cet encaissement a déjà été contre-passé.",
        "This collection was already reversed.",
    ),
}
# One coded-error registry for every field / cash refusal (translated by
# field_scope.error_detail / to_http).
FIELD_ERROR_MESSAGES.update(CASH_ERROR_MESSAGES)


class CashError(FieldError):
    """Cash rule refused (422 unless a subclass says otherwise)."""


class CashConflictError(FieldConflictError, CashError):
    """State conflict (409)."""


class CashBlockedError(CashError):
    """The agent must hand over their cash first (423 Locked)."""

    status_code = 423


class CashScopeError(CashError):
    status_code = 403


def _num(value: Any, default: float = 0.0) -> float:
    try:
        if isinstance(value, str):
            value = json.loads(value)
        return float(value)
    except (TypeError, ValueError):
        return default


class CashSessionService:
    """Stateless helpers; every method takes the caller's connection."""

    # ------------------------------------------------------------- settings
    @staticmethod
    async def settings(conn) -> Dict[str, Any]:
        rows = await conn.fetch(
            "SELECT rule_code, rule_value FROM system_rules "
            "WHERE rule_code LIKE 'CASH\\_%' AND is_active = true"
        )
        raw = {r["rule_code"]: r["rule_value"] for r in rows}

        def js(code, default):
            v = raw.get(code)
            if v is None:
                return default
            if isinstance(v, str):
                try:
                    return json.loads(v)
                except ValueError:
                    return default
            return v

        return {
            "opening_float": js("CASH_OPENING_FLOAT_XAF", {"default": 0, "by_location": {}}),
            "variance_tolerance": _num(raw.get("CASH_VARIANCE_TOLERANCE_XAF"), 0),
            "max_hours": {
                "counter": _num(raw.get("CASH_MAX_UNREMITTED_HOURS_COUNTER"), 24),
                "field": _num(raw.get("CASH_MAX_UNREMITTED_HOURS_FIELD"), 48),
            },
            "max_held": _num(raw.get("CASH_MAX_HELD_XAF"), 0),
            "lift_hours": _num(raw.get("CASH_BLOCK_LIFT_HOURS"), 4),
            "denominations": js("CASH_DENOMINATIONS_XAF", {"notes": [], "coins": []}),
            # Phase E5 monitoring (migration 353).
            "discrepancy_escalation_hours": _num(raw.get("CASH_DISCREPANCY_ESCALATION_HOURS"), 24),
            "stale_empty_hours": _num(raw.get("CASH_STALE_EMPTY_SESSION_HOURS"), 24),
        }

    @staticmethod
    def default_float(cfg: Dict[str, Any], location_id: Optional[UUID]) -> Decimal:
        conf = cfg.get("opening_float") or {}
        if not isinstance(conf, dict):
            return Decimal(str(_num(conf, 0)))
        by_loc = conf.get("by_location") or {}
        if location_id and str(location_id) in by_loc:
            return Decimal(str(_num(by_loc[str(location_id)], 0)))
        return Decimal(str(_num(conf.get("default"), 0)))

    # ------------------------------------------------------------- blocking
    @staticmethod
    async def block_status(conn, agent_id: UUID, kind: str,
                           cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Why (if) the agent may not take cash of this kind right now."""
        cfg = cfg or await CashSessionService.settings(conn)
        hours = cfg["max_hours"][kind]
        row = await conn.fetchrow("""
            SELECT
              (SELECT MIN(opened_at) FROM cash_sessions
                WHERE agent_id = $1 AND kind = $2 AND NOT is_historical
                  AND status = ANY($3::text[])
                  AND opened_at < NOW() - make_interval(secs => $4::float8 * 3600))
                AS overdue_since,
              (SELECT COALESCE(SUM(expected_cash), 0) FROM cash_sessions
                WHERE agent_id = $1 AND kind = $2 AND NOT is_historical
                  AND status = ANY($3::text[])) AS held,
              (SELECT MAX(lifted_until) FROM cash_block_lifts
                WHERE agent_id = $1 AND kind = $2 AND lifted_until > NOW())
                AS lifted_until
        """, agent_id, kind, list(UNREMITTED_STATUSES), float(hours))
        held = Decimal(str(row["held"] or 0))
        reason = None
        if row["overdue_since"] is not None:
            reason = "CASH_BLOCKED_UNREMITTED"
        elif cfg["max_held"] > 0 and held >= Decimal(str(cfg["max_held"])):
            reason = "CASH_BLOCKED_CEILING"
        lifted = row["lifted_until"] is not None
        return {
            "blocked": reason is not None and not lifted,
            "reason": reason,
            "overdue_since": row["overdue_since"].isoformat() if row["overdue_since"] else None,
            "held": float(held),
            "max_held": cfg["max_held"] or None,
            "max_hours": hours,
            "lifted_until": row["lifted_until"].isoformat() if row["lifted_until"] else None,
        }

    @staticmethod
    async def assert_not_blocked(conn, agent_id: UUID, kind: str,
                                 cfg: Optional[Dict[str, Any]] = None) -> None:
        status = await CashSessionService.block_status(conn, agent_id, kind, cfg)
        if status["blocked"]:
            raise CashBlockedError(status["reason"], extra={"block": status})

    # ------------------------------------------------------------- sessions
    @staticmethod
    def _number(kind: str, business_date: date) -> str:
        prefix = "CJ" if kind == "counter" else "CT"
        return f"{prefix}-{business_date:%Y%m%d}-{uuid.uuid4().hex[:8].upper()}"

    @staticmethod
    async def _locked_open(conn, agent_id: UUID, kind: str):
        return await conn.fetchrow("""
            SELECT * FROM cash_sessions
            WHERE agent_id = $1 AND kind = $2 AND status = 'open'
            FOR UPDATE
        """, agent_id, kind)

    @staticmethod
    async def _insert(conn, agent_id: UUID, kind: str, *, entity_code: str,
                      location_id: Optional[UUID], agent_profile_id: Optional[UUID],
                      mission_id: Optional[UUID], opening_float: Decimal,
                      client_key: Optional[str]):
        today = await conn.fetchval("SELECT (NOW() AT TIME ZONE 'Africa/Malabo')::date")
        return await conn.fetchrow("""
            INSERT INTO cash_sessions (
                session_number, agent_id, agent_profile_id, entity_code,
                treasury_location_id, kind, mission_id, business_date,
                opening_float, client_key
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
            RETURNING *
        """, CashSessionService._number(kind, today), agent_id, agent_profile_id,
            entity_code, location_id, kind, mission_id if kind == "field" else None,
            today, opening_float, client_key)

    @staticmethod
    async def _agent_defaults(conn, agent_id: UUID) -> Dict[str, Any]:
        row = await conn.fetchrow("""
            SELECT ap.id AS profile_id, ap.entity_location_id, e.code AS entity_code
            FROM agent_profiles ap
            LEFT JOIN entities e ON e.id = ap.entity_id
            WHERE ap.user_id = $1 AND ap.is_active = true
            ORDER BY ap.updated_at DESC NULLS LAST
            LIMIT 1
        """, agent_id)
        return dict(row) if row else {}

    @staticmethod
    async def acquire_session(conn, agent_id: UUID, kind: str, *,
                              method: str = "cash",
                              entity_code: Optional[str] = None,
                              location_id: Optional[UUID] = None,
                              agent_profile_id: Optional[UUID] = None,
                              mission_id: Optional[UUID] = None):
        """Open session of the agent (created at the first payment), locked.

        Must run inside the caller's transaction, BEFORE the payment row is
        written or updated (lock order session → payment). Raises
        CashBlockedError when the agent must hand over their cash first.
        """
        if kind not in KINDS:
            raise CashError("CASH_INVALID_KIND")
        if method not in CASH_METHODS:
            raise CashError("CASH_INVALID_KIND")
        if kind == "field" and method != "cash":
            raise CashError("CASH_FIELD_CHECK_FORBIDDEN")

        cfg = await CashSessionService.settings(conn)
        await CashSessionService.assert_not_blocked(conn, agent_id, kind, cfg)

        session = await CashSessionService._locked_open(conn, agent_id, kind)
        if session:
            return session
        # Auto-open: serialize the agent's concurrent first payments.
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext($1))",
            f"cash_session:{agent_id}:{kind}",
        )
        session = await CashSessionService._locked_open(conn, agent_id, kind)
        if session:
            return session
        defaults = await CashSessionService._agent_defaults(conn, agent_id)
        location_id = location_id or defaults.get("entity_location_id")
        return await CashSessionService._insert(
            conn, agent_id, kind,
            entity_code=entity_code or defaults.get("entity_code") or "UNKNOWN",
            location_id=location_id,
            agent_profile_id=agent_profile_id or defaults.get("profile_id"),
            mission_id=mission_id,
            opening_float=CashSessionService.default_float(cfg, location_id),
            client_key=None,
        )

    @staticmethod
    async def attach_payment(conn, session, payment_id: UUID, method: str,
                             amount: Decimal, created_by: Optional[UUID] = None) -> None:
        """Ledger line + accounting_status, same transaction as the payment."""
        if session["status"] != "open":
            raise CashConflictError("CASH_NO_OPEN_SESSION")
        if session["kind"] == "field" and method != "cash":
            raise CashError("CASH_FIELD_CHECK_FORBIDDEN")
        await conn.execute("""
            INSERT INTO cash_session_payments
                (session_id, payment_id, entry_type, method, amount, created_by)
            VALUES ($1, $2, 'collection', $3, $4, $5)
            ON CONFLICT (payment_id, entry_type) DO NOTHING
        """, session["id"], payment_id, method, Decimal(str(amount or 0)), created_by)
        await conn.execute("""
            UPDATE service_payments
            SET accounting_status = 'pending_remittance'
            WHERE id = $1 AND accounting_status IS NULL
        """, payment_id)

    @staticmethod
    async def open_session(conn, agent_id: UUID, kind: str = "counter", *,
                           opening_float: Optional[Decimal] = None,
                           client_key: Optional[str] = None,
                           mission_id: Optional[UUID] = None) -> Dict[str, Any]:
        """Explicit opening (agent screen), with an optional float."""
        if kind not in KINDS:
            raise CashError("CASH_INVALID_KIND")
        if opening_float is not None and Decimal(str(opening_float)) < 0:
            raise CashError("CASH_INVALID_FLOAT")
        async with conn.transaction():
            if client_key:
                replay = await conn.fetchrow(
                    "SELECT * FROM cash_sessions WHERE agent_id = $1 AND client_key = $2",
                    agent_id, client_key,
                )
                if replay:
                    return dict(replay)
            cfg = await CashSessionService.settings(conn)
            await CashSessionService.assert_not_blocked(conn, agent_id, kind, cfg)
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1))",
                f"cash_session:{agent_id}:{kind}",
            )
            if await CashSessionService._locked_open(conn, agent_id, kind):
                raise CashConflictError("CASH_SESSION_ALREADY_OPEN")
            defaults = await CashSessionService._agent_defaults(conn, agent_id)
            location_id = defaults.get("entity_location_id")
            float_amount = (
                Decimal(str(opening_float)) if opening_float is not None
                else CashSessionService.default_float(cfg, location_id)
            )
            row = await CashSessionService._insert(
                conn, agent_id, kind,
                entity_code=defaults.get("entity_code") or "UNKNOWN",
                location_id=location_id,
                agent_profile_id=defaults.get("profile_id"),
                mission_id=mission_id, opening_float=float_amount,
                client_key=client_key,
            )
            await _audit(conn, agent_id, "cash_session.opened", row["id"], {
                "kind": kind, "opening_float": float(float_amount),
            })
            return dict(row)

    @staticmethod
    async def close_session(conn, agent_id: UUID, kind: str = "counter",
                            notes: Optional[str] = None) -> Dict[str, Any]:
        """Agent ends the day: the session awaits remittance (phase E3)."""
        if kind not in KINDS:
            raise CashError("CASH_INVALID_KIND")
        async with conn.transaction():
            session = await CashSessionService._locked_open(conn, agent_id, kind)
            if not session:
                raise CashConflictError("CASH_NO_OPEN_SESSION")
            row = await conn.fetchrow("""
                UPDATE cash_sessions
                SET status = 'closed', closed_at = NOW(), closed_by = $2,
                    notes = COALESCE($3, notes), updated_at = NOW()
                WHERE id = $1 AND status = 'open'
                RETURNING *
            """, session["id"], agent_id, (notes or None) and notes[:1000])
            await _audit(conn, agent_id, "cash_session.closed", row["id"], {
                "kind": kind,
                "expected_cash": float(row["expected_cash"]),
                "expected_check": float(row["expected_check"]),
                "payments_count": row["payments_count"],
            })
            return dict(row)

    @staticmethod
    async def current(conn, agent_id: UUID) -> Dict[str, Any]:
        """Agent view: open session per kind + sessions awaiting remittance."""
        cfg = await CashSessionService.settings(conn)
        rows = await conn.fetch("""
            SELECT * FROM cash_sessions
            WHERE agent_id = $1 AND NOT is_historical
              AND status IN ('open', 'closed', 'remitted', 'discrepancy')
            ORDER BY opened_at DESC
            LIMIT 20
        """, agent_id)
        out: Dict[str, Any] = {"sessions": [serialize(r) for r in rows], "blocks": {}}
        for kind in KINDS:
            out["blocks"][kind] = await CashSessionService.block_status(conn, agent_id, kind, cfg)
        out["open"] = {
            kind: next((serialize(r) for r in rows
                        if r["kind"] == kind and r["status"] == "open"), None)
            for kind in KINDS
        }
        out["denominations"] = cfg["denominations"]
        return out

    # ------------------------------------------------------------- reversal
    @staticmethod
    async def reverse_payment(conn, payment_id: UUID, by_user: UUID,
                              reason: str) -> Dict[str, Any]:
        """Append a reversal line (never edit the collection line).

        Written to the original session while it is still in the agent's
        hands (open), else to the agent's open session of the same kind
        (auto-opened, not subject to the remittance block: a correction
        must always be recordable). The payment's accounting_status becomes
        'reversed'. The business annulment / refund (obligations, receipt)
        belongs to phase F, which calls this.
        """
        if len((reason or "").strip()) < 10:
            raise CashError("REASON_REQUIRED")
        async with conn.transaction():
            line = await conn.fetchrow("""
                SELECT l.*, cs.agent_id, cs.kind, cs.status AS session_status,
                       cs.entity_code, cs.treasury_location_id
                FROM cash_session_payments l
                JOIN cash_sessions cs ON cs.id = l.session_id
                WHERE l.payment_id = $1 AND l.entry_type = 'collection'
            """, payment_id)
            if not line:
                raise CashConflictError("CASH_PAYMENT_NOT_IN_SESSION")
            if await conn.fetchval(
                "SELECT 1 FROM cash_session_payments WHERE payment_id = $1 "
                "AND entry_type = 'reversal'", payment_id,
            ):
                raise CashConflictError("CASH_ALREADY_REVERSED")
            target = await conn.fetchrow(
                "SELECT * FROM cash_sessions WHERE id = $1 FOR UPDATE", line["session_id"],
            )
            if target["status"] != "open":
                target = await CashSessionService._locked_open(conn, line["agent_id"], line["kind"])
                if not target:
                    await conn.execute(
                        "SELECT pg_advisory_xact_lock(hashtext($1))",
                        f"cash_session:{line['agent_id']}:{line['kind']}",
                    )
                    target = await CashSessionService._locked_open(
                        conn, line["agent_id"], line["kind"],
                    ) or await CashSessionService._insert(
                        conn, line["agent_id"], line["kind"],
                        entity_code=line["entity_code"],
                        location_id=line["treasury_location_id"],
                        agent_profile_id=None, mission_id=None,
                        opening_float=Decimal("0"), client_key=None,
                    )
            await conn.execute("""
                INSERT INTO cash_session_payments
                    (session_id, payment_id, entry_type, method, amount, reason, created_by)
                VALUES ($1, $2, 'reversal', $3, $4, $5, $6)
            """, target["id"], payment_id, line["method"], -line["amount"],
                reason.strip()[:1000], by_user)
            await conn.execute(
                "UPDATE service_payments SET accounting_status = 'reversed', booked_at = NULL "
                "WHERE id = $1", payment_id,
            )
            await _audit(conn, by_user, "cash_payment.reversed", target["id"], {
                "payment_id": str(payment_id), "amount": float(line["amount"]),
                "original_session_id": str(line["session_id"]), "reason": reason.strip(),
            })
            return {"payment_id": str(payment_id), "session_id": str(target["id"]),
                    "amount": -float(line["amount"])}

    # ----------------------------------------------------------- block lift
    @staticmethod
    async def assert_supervisor_scope(conn, supervisor_id: UUID, agent_id: UUID) -> None:
        """Global admins, or a supervisor of the agent's entity on the
        agent's site (main-office supervisors cover every site)."""
        role = await conn.fetchval("""
            SELECT r.code FROM users u JOIN roles r ON r.id = u.role_id WHERE u.id = $1
        """, supervisor_id)
        if role in ("admin", "super_admin"):
            return
        ok = await conn.fetchval("""
            SELECT 1
            FROM agent_profiles sup
            JOIN agent_profiles ag ON ag.user_id = $2 AND ag.is_active
            LEFT JOIN entity_locations sl ON sl.id = sup.entity_location_id
            WHERE sup.user_id = $1 AND sup.is_active AND sup.is_supervisor
              AND sup.entity_id = ag.entity_id
              AND (sup.entity_location_id IS NULL
                   OR COALESCE(sl.is_main_office, false)
                   OR sup.entity_location_id = ag.entity_location_id)
            LIMIT 1
        """, supervisor_id, agent_id)
        if not ok:
            raise CashScopeError("CASH_OUT_OF_SCOPE")

    @staticmethod
    async def lift_block(conn, supervisor_id: UUID, agent_id: UUID, kind: str,
                         reason: str, hours: Optional[float] = None) -> Dict[str, Any]:
        if kind not in KINDS:
            raise CashError("CASH_INVALID_KIND")
        if supervisor_id == agent_id:
            raise CashScopeError("CASH_SELF_LIFT")
        if len((reason or "").strip()) < 10:
            raise CashError("REASON_REQUIRED")
        await CashSessionService.assert_supervisor_scope(conn, supervisor_id, agent_id)
        cfg = await CashSessionService.settings(conn)
        status = await CashSessionService.block_status(conn, agent_id, kind, cfg)
        if not status["reason"]:
            raise CashConflictError("CASH_NOT_BLOCKED")
        duration = float(hours or cfg["lift_hours"] or 4)
        duration = max(0.5, min(duration, 24.0))
        async with conn.transaction():
            row = await conn.fetchrow("""
                INSERT INTO cash_block_lifts (agent_id, kind, lifted_by, reason, lifted_until)
                VALUES ($1, $2, $3, $4, NOW() + make_interval(secs => $5::float8 * 3600))
                RETURNING *
            """, agent_id, kind, supervisor_id, reason.strip()[:1000], duration)
            await _audit(conn, supervisor_id, "cash_block.lifted", row["id"], {
                "agent_id": str(agent_id), "kind": kind, "reason": reason.strip(),
                "block_reason": status["reason"], "hours": duration,
            })
        return {
            "agent_id": str(agent_id), "kind": kind,
            "lifted_until": row["lifted_until"].isoformat(),
            "block_reason": status["reason"],
        }


def serialize(row) -> Dict[str, Any]:
    d = dict(row)
    out: Dict[str, Any] = {}
    for k, v in d.items():
        if isinstance(v, Decimal):
            out[k] = float(v)
        elif isinstance(v, UUID):
            out[k] = str(v)
        elif hasattr(v, "isoformat"):
            out[k] = v.isoformat()
        else:
            out[k] = v
    out.pop("client_key", None)
    return out


async def _audit(conn, user_id: UUID, action: str, entity_id, details: Dict) -> None:
    """Persistent audit trail; a failed insert must not abort the caller."""
    try:
        async with conn.transaction():
            await conn.execute("""
                INSERT INTO audit_logs (user_id, action, entity_type, entity_id,
                                        new_values, ip_address, created_at)
                VALUES ($1, $2, 'cash_session', $3, $4, '0.0.0.0'::inet, NOW())
            """, user_id, action, str(entity_id), json.dumps(details, default=str))
    except Exception as e:  # pragma: no cover - logged, never raised
        logger.warning("Cash audit log failed for %s/%s: %s", action, entity_id, e)
