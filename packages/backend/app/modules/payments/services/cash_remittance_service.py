"""
Cash remittance, count and booking (phase E3).

Life of a drawer (cash_sessions):

    open ──close──► closed ──remit (agent, declared billetage)──► remitted
                                                                    │
                     count (supervisor, counted billetage) ◄────────┘
                     │  |variance| <= tolerance (cash AND cheques,
                     │  same cheque count)            → booked
                     │  otherwise                     → discrepancy
                     ▼
                discrepancy ──recount──► booked | discrepancy (new count row)
                            ──resolve (justification, other supervisor than
                              the last counter)──► booked (variance recorded)

Rules (decisions validated 2026-12-19):
  * expected cash = opening float + net cash of the ledger; cheques apart;
  * tolerance CASH_VARIANCE_TOLERANCE_XAF (0 by default);
  * segregation of duties: the counter / resolver is never the session
    agent nor anyone who validated or collected a payment of the session;
  * field cash is counted by a supervisor of the inspector's entity on the
    session site (main-office supervisors and global admins cover all);
  * a booked drawer is frozen (DB trigger); counts are append-only.

Booking a FIELD session completes its field_collected payments (citizen
pipeline: on_payment_completed) — the per-payment field reconciliation route
is superseded by this count. REC receipts are issued after commit by the
caller (slow PDF/storage I/O must not hold the locks).

Lock order: cash_sessions FOR UPDATE → service_payments → licence (via
on_payment_completed). A field collection locks the agent's OPEN session,
never a remitted/discrepancy one: no cycle with the booking path.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID

from app.modules.payments.services.cash_session_service import (
    CashConflictError,
    CashError,
    CashScopeError,
    CashSessionService,
    FIELD_ERROR_MESSAGES,
    _audit,
    serialize,
)

logger = logging.getLogger(__name__)

QR_PREFIX = "FACILCASH"
_QR_DOMAIN = "facil-cashremit|v1|"
_QR_TOKEN_LEN = 24
GLOBAL_ROLES = ("admin", "super_admin")
QUEUE_STATUSES = ("open", "closed", "remitted", "discrepancy", "booked")
DEFAULT_QUEUE = ("remitted", "discrepancy")
MAX_PIECES = 1_000_000

REMIT_ERROR_MESSAGES: Dict[str, tuple] = {
    "CASH_SESSION_NOT_FOUND": (
        "Caja no encontrada.", "Caisse introuvable.", "Cash session not found.",
    ),
    "CASH_NOT_YOUR_SESSION": (
        "Esta caja no es suya.", "Cette caisse n'est pas la vôtre.",
        "This cash session is not yours.",
    ),
    "CASH_NOT_REMITTABLE": (
        "Esta caja ya fue entregada o contabilizada.",
        "Cette caisse a déjà été remise ou comptabilisée.",
        "This cash session was already handed over or booked.",
    ),
    "CASH_NOT_COUNTABLE": (
        "Esta caja no espera recuento.",
        "Cette caisse n'attend pas de comptage.",
        "This cash session is not waiting for a count.",
    ),
    "CASH_NOT_IN_DISCREPANCY": (
        "Esta caja no presenta diferencia.",
        "Cette caisse ne présente pas d'écart.",
        "This cash session has no variance.",
    ),
    "CASH_SELF_COUNT": (
        "No puede contar una caja en la que cobró o validó pagos.",
        "Vous ne pouvez pas compter une caisse dans laquelle vous avez encaissé ou validé.",
        "You cannot count a cash session in which you collected or validated payments.",
    ),
    "CASH_RESOLVER_IS_COUNTER": (
        "La diferencia debe resolverla otro supervisor que el último que contó.",
        "L'écart doit être résolu par un autre superviseur que le dernier compteur.",
        "The variance must be resolved by another supervisor than the last counter.",
    ),
    "CASH_INVALID_DENOMINATION": (
        "Billete o moneda no válidos.", "Billet ou pièce non valide.",
        "Invalid note or coin.",
    ),
    "CASH_FIELD_NO_CHECKS": (
        "Una caja de terreno no contiene cheques.",
        "Une caisse terrain ne contient pas de chèques.",
        "A field cash session holds no cheques.",
    ),
    "CASH_INVALID_CURSOR": (
        "Página no válida.", "Page non valide.", "Invalid page cursor.",
    ),
    "CASH_INVALID_QR": (
        "Código QR de remesa no válido.", "QR de remise non valide.",
        "Invalid remittance QR code.",
    ),
    "CASH_ARQUEO_NOT_READY": (
        "El acta de arqueo solo existe para una caja contabilizada.",
        "Le procès-verbal d'arqueo n'existe que pour une caisse comptabilisée.",
        "The arqueo report only exists for a booked cash session.",
    ),
    "CASH_FIELD_RECONCILE_MOVED": (
        "La conciliación pago por pago fue sustituida por el recuento de la caja del inspector.",
        "La réconciliation paiement par paiement est remplacée par le comptage de la caisse de l'inspecteur.",
        "Per-payment reconciliation was replaced by counting the inspector's cash session.",
    ),
}
FIELD_ERROR_MESSAGES.update(REMIT_ERROR_MESSAGES)


class CashNotFoundError(CashError):
    status_code = 404


# ---------------------------------------------------------------- QR
def _qr_token(session_number: str) -> str:
    from app.modules.payments.services.payment_slip_service import _get_verification_secret

    msg = f"{_QR_DOMAIN}{session_number}".encode()
    return hmac.new(_get_verification_secret().encode(), msg, hashlib.sha256).hexdigest()[:_QR_TOKEN_LEN]


def remit_qr_payload(session_number: str) -> str:
    """`FACILCASH|<session_number>|<token>` (not a URL)."""
    return f"{QR_PREFIX}|{session_number}|{_qr_token(session_number)}"


def parse_remit_qr(payload: Any) -> Optional[str]:
    """Session number of an authentic remittance QR, else None (never raises)."""
    try:
        if not isinstance(payload, str) or len(payload) > 120:
            return None
        parts = payload.strip().split("|")
        if len(parts) != 3 or parts[0] != QR_PREFIX:
            return None
        number, token = parts[1], parts[2]
        if not number or len(number) > 40 or len(token) != _QR_TOKEN_LEN:
            return None
        if not hmac.compare_digest(_qr_token(number), token.lower()):
            return None
        return number
    except Exception:  # noqa: BLE001 — scanner input must never crash the caller
        return None


# ---------------------------------------------------------------- billetage
def billetage_total(denoms: Dict[str, Any], cfg_denoms: Dict[str, Any]) -> Tuple[Dict, Decimal]:
    """Validate {"notes": {"10000": n}, "coins": {"500": n}} against the
    configured denominations; returns (normalized, total)."""
    allowed = {
        "notes": {str(int(v)) for v in (cfg_denoms or {}).get("notes") or []},
        "coins": {str(int(v)) for v in (cfg_denoms or {}).get("coins") or []},
    }
    if not isinstance(denoms, dict) or set(denoms.keys()) - {"notes", "coins"}:
        raise CashError("CASH_INVALID_DENOMINATION")
    out: Dict[str, Dict[str, int]] = {"notes": {}, "coins": {}}
    total = Decimal("0")
    for kind in ("notes", "coins"):
        items = (denoms or {}).get(kind) or {}
        if not isinstance(items, dict):
            raise CashError("CASH_INVALID_DENOMINATION")
        for key, qty in items.items():
            k = str(key).strip()
            if k not in allowed[kind]:
                raise CashError("CASH_INVALID_DENOMINATION")
            try:
                q = int(qty)
            except (TypeError, ValueError):
                raise CashError("CASH_INVALID_DENOMINATION")
            if q < 0 or q > MAX_PIECES:
                raise CashError("CASH_INVALID_DENOMINATION")
            if q:
                out[kind][k] = q
                total += Decimal(k) * q
    return out, total


def variance_of(session, cash_total: Decimal, check_total: Decimal,
                check_count: int) -> Dict[str, Any]:
    expected_cash = Decimal(str(session["opening_float"] or 0)) + Decimal(str(session["expected_cash"] or 0))
    expected_check = Decimal(str(session["expected_check"] or 0))
    v_cash = cash_total - expected_cash
    v_check = check_total - expected_check
    return {
        "expected_cash": expected_cash,
        "expected_check": expected_check,
        "variance_cash": v_cash,
        "variance_check": v_check,
        "variance": v_cash + v_check,
        "check_count_ok": int(check_count) == int(session["check_count"] or 0),
    }


def within_tolerance(var: Dict[str, Any], tolerance: float) -> bool:
    tol = Decimal(str(tolerance or 0))
    return (abs(var["variance_cash"]) <= tol and abs(var["variance_check"]) <= tol
            and var["check_count_ok"])


# ---------------------------------------------------------------- service
class CashRemittanceService:
    """Stateless; every method takes the caller's connection."""

    # ---------------------------------------------------------- scope
    @staticmethod
    async def is_global(conn, user_id: UUID) -> bool:
        role = await conn.fetchval(
            "SELECT r.code FROM users u JOIN roles r ON r.id = u.role_id WHERE u.id = $1",
            user_id,
        )
        return role in GLOBAL_ROLES

    # SQL predicate: the session `cs` is in the scope of supervisor $<n>.
    @staticmethod
    def scope_sql(param: str) -> str:
        return f"""EXISTS (
            SELECT 1 FROM agent_profiles sup
            JOIN entities se ON se.id = sup.entity_id
            LEFT JOIN entity_locations sl ON sl.id = sup.entity_location_id
            WHERE sup.user_id = {param} AND sup.is_active AND sup.is_supervisor
              AND se.code = cs.entity_code
              AND (sup.entity_location_id IS NULL
                   OR COALESCE(sl.is_main_office, false)
                   OR cs.treasury_location_id IS NULL
                   OR sup.entity_location_id = cs.treasury_location_id)
        )"""

    @staticmethod
    async def assert_session_scope(conn, user_id: UUID, session) -> None:
        if await CashRemittanceService.is_global(conn, user_id):
            return
        ok = await conn.fetchval(
            f"SELECT 1 FROM cash_sessions cs WHERE cs.id = $1 AND "
            f"{CashRemittanceService.scope_sql('$2')}",
            session["id"], user_id,
        )
        if not ok:
            raise CashScopeError("CASH_OUT_OF_SCOPE")

    @staticmethod
    async def assert_segregation(conn, user_id: UUID, session) -> None:
        if str(session["agent_id"]) == str(user_id):
            raise CashScopeError("CASH_SELF_COUNT")
        involved = await conn.fetchval("""
            SELECT 1
            FROM cash_session_payments l
            JOIN service_payments sp ON sp.id = l.payment_id
            LEFT JOIN agent_profiles ap ON ap.id = sp.validated_by_agent_id
            WHERE l.session_id = $1
              AND ($2 = l.created_by OR $2 = ap.user_id OR $2 = sp.collected_by)
            LIMIT 1
        """, session["id"], user_id)
        if involved:
            raise CashScopeError("CASH_SELF_COUNT")

    @staticmethod
    async def _locked(conn, session_id: UUID):
        row = await conn.fetchrow(
            "SELECT * FROM cash_sessions WHERE id = $1 FOR UPDATE", session_id,
        )
        if not row:
            raise CashNotFoundError("CASH_SESSION_NOT_FOUND")
        return row

    @staticmethod
    async def _supervisor_profile(conn, user_id: UUID, entity_code: str) -> Optional[UUID]:
        return await conn.fetchval("""
            SELECT ap.id FROM agent_profiles ap
            JOIN entities e ON e.id = ap.entity_id
            WHERE ap.user_id = $1 AND ap.is_active
            ORDER BY (e.code = $2) DESC, ap.is_supervisor DESC
            LIMIT 1
        """, user_id, entity_code)

    # ---------------------------------------------------------- remit
    @staticmethod
    async def remit(conn, agent_id: UUID, session_id: UUID, *,
                    denominations: Dict[str, Any], check_count: int = 0,
                    check_total: Decimal = Decimal("0"),
                    client_key: Optional[str] = None,
                    notes: Optional[str] = None) -> Dict[str, Any]:
        """Agent hands the drawer over with a declared billetage."""
        async with conn.transaction():
            if client_key:
                replay = await conn.fetchval("""
                    SELECT session_id FROM cash_counts
                    WHERE counted_by = $1 AND client_key = $2 AND role = 'declared'
                """, agent_id, client_key)
                if replay:
                    row = await conn.fetchrow("SELECT * FROM cash_sessions WHERE id = $1", replay)
                    return {"session": serialize(row), "replayed": True}
            session = await CashRemittanceService._locked(conn, session_id)
            if str(session["agent_id"]) != str(agent_id):
                raise CashNotFoundError("CASH_SESSION_NOT_FOUND")  # no probing
            if session["status"] not in ("open", "closed"):
                raise CashConflictError("CASH_NOT_REMITTABLE")
            if session["kind"] == "field" and (check_count or Decimal(str(check_total or 0))):
                raise CashError("CASH_FIELD_NO_CHECKS")
            cfg = await CashSessionService.settings(conn)
            normalized, cash_total = billetage_total(denominations, cfg["denominations"])
            check_total = Decimal(str(check_total or 0))
            await conn.execute("""
                INSERT INTO cash_counts (session_id, count_no, role, counted_by,
                                         denominations, cash_total, check_count,
                                         check_total, client_key)
                VALUES ($1, 1, 'declared', $2, $3::jsonb, $4, $5, $6, $7)
            """, session_id, agent_id, json.dumps(normalized), cash_total,
                int(check_count or 0), check_total, client_key)
            row = await conn.fetchrow("""
                UPDATE cash_sessions
                SET status = 'remitted',
                    closed_at = COALESCE(closed_at, NOW()),
                    closed_by = COALESCE(closed_by, $2),
                    remitted_at = NOW(),
                    declared_cash = $3, declared_check = $4,
                    declared_check_count = $5,
                    notes = COALESCE($6, notes), updated_at = NOW()
                WHERE id = $1
                RETURNING *
            """, session_id, agent_id, cash_total, check_total, int(check_count or 0),
                (notes or None) and notes[:1000])
            await conn.execute("""
                UPDATE service_payments sp
                SET accounting_status = 'remitted'
                FROM cash_session_payments l
                WHERE l.session_id = $1 AND l.entry_type = 'collection'
                  AND sp.id = l.payment_id AND sp.accounting_status = 'pending_remittance'
            """, session_id)
            await _audit(conn, agent_id, "cash_session.remitted", session_id, {
                "declared_cash": float(cash_total), "declared_check": float(check_total),
                "check_count": int(check_count or 0),
                "expected_cash": float((row["opening_float"] or 0) + (row["expected_cash"] or 0)),
            })
            return {"session": serialize(row), "replayed": False}

    # ---------------------------------------------------------- count
    @staticmethod
    async def count(conn, user_id: UUID, session_id: UUID, *,
                    denominations: Dict[str, Any], check_count: int = 0,
                    check_total: Decimal = Decimal("0"),
                    justification: Optional[str] = None,
                    client_key: Optional[str] = None) -> Dict[str, Any]:
        """Supervisor count (or recount). Exact within tolerance → booked."""
        async with conn.transaction():
            if client_key:
                replay = await conn.fetchval("""
                    SELECT session_id FROM cash_counts
                    WHERE counted_by = $1 AND client_key = $2 AND role = 'counted'
                """, user_id, client_key)
                if replay:
                    row = await conn.fetchrow("SELECT * FROM cash_sessions WHERE id = $1", replay)
                    return {"session": serialize(row), "booked": row["status"] == "booked",
                            "field_payment_ids": [], "replayed": True}
            session = await CashRemittanceService._locked(conn, session_id)
            # Segregation first: the agent gets the precise reason.
            await CashRemittanceService.assert_segregation(conn, user_id, session)
            await CashRemittanceService.assert_session_scope(conn, user_id, session)
            if session["status"] not in ("remitted", "discrepancy"):
                raise CashConflictError("CASH_NOT_COUNTABLE")
            if session["kind"] == "field" and (check_count or Decimal(str(check_total or 0))):
                raise CashError("CASH_FIELD_NO_CHECKS")
            cfg = await CashSessionService.settings(conn)
            normalized, cash_total = billetage_total(denominations, cfg["denominations"])
            check_total = Decimal(str(check_total or 0))
            var = variance_of(session, cash_total, check_total, int(check_count or 0))
            count_no = await conn.fetchval("""
                SELECT COALESCE(MAX(count_no), 0) + 1 FROM cash_counts
                WHERE session_id = $1 AND role = 'counted'
            """, session_id)
            await conn.execute("""
                INSERT INTO cash_counts (session_id, count_no, role, counted_by,
                                         denominations, cash_total, check_count,
                                         check_total, variance, variance_check,
                                         justification, client_key)
                VALUES ($1, $2, 'counted', $3, $4::jsonb, $5, $6, $7, $8, $9, $10, $11)
            """, session_id, count_no, user_id, json.dumps(normalized), cash_total,
                int(check_count or 0), check_total, var["variance_cash"],
                var["variance_check"], (justification or None) and justification[:2000],
                client_key)
            ok = within_tolerance(var, cfg["variance_tolerance"])
            first_discrepancy = False
            if ok:
                field_ids = await CashRemittanceService._book(
                    conn, session, user_id, cash_total, check_total,
                    int(check_count or 0), var, justification=None, resolver=None,
                )
                row = await conn.fetchrow("SELECT * FROM cash_sessions WHERE id = $1", session_id)
            else:
                first_discrepancy = session["status"] != "discrepancy"
                row = await conn.fetchrow("""
                    UPDATE cash_sessions
                    SET status = 'discrepancy', counted_cash = $2, counted_check = $3,
                        counted_check_count = $4, variance_cash = $5,
                        variance_check = $6, variance = $7,
                        counted_at = NOW(), counted_by = $8,
                        escalated_at = COALESCE(escalated_at, NOW()),
                        updated_at = NOW()
                    WHERE id = $1
                    RETURNING *
                """, session_id, cash_total, check_total, int(check_count or 0),
                    var["variance_cash"], var["variance_check"], var["variance"], user_id)
                field_ids = []
            await _audit(conn, user_id, "cash_session.counted", session_id, {
                "count_no": count_no, "counted_cash": float(cash_total),
                "counted_check": float(check_total),
                "variance_cash": float(var["variance_cash"]),
                "variance_check": float(var["variance_check"]),
                "check_count_ok": var["check_count_ok"], "booked": ok,
            })
            return {"session": serialize(row), "booked": ok, "count_no": count_no,
                    "field_payment_ids": field_ids, "replayed": False,
                    "first_discrepancy": first_discrepancy,
                    "variance": float(var["variance"])}

    # ---------------------------------------------------------- resolve
    @staticmethod
    async def resolve(conn, user_id: UUID, session_id: UUID,
                      justification: str) -> Dict[str, Any]:
        """Accept a discrepancy with a justification → booked with variance."""
        if len((justification or "").strip()) < 10:
            raise CashError("REASON_REQUIRED")
        async with conn.transaction():
            session = await CashRemittanceService._locked(conn, session_id)
            # Segregation first: the agent gets the precise reason.
            await CashRemittanceService.assert_segregation(conn, user_id, session)
            await CashRemittanceService.assert_session_scope(conn, user_id, session)
            if session["status"] != "discrepancy":
                raise CashConflictError("CASH_NOT_IN_DISCREPANCY")
            last = await conn.fetchrow("""
                SELECT * FROM cash_counts WHERE session_id = $1 AND role = 'counted'
                ORDER BY count_no DESC LIMIT 1
            """, session_id)
            if last is None:
                raise CashConflictError("CASH_NOT_COUNTABLE")
            if str(last["counted_by"]) == str(user_id):
                raise CashScopeError("CASH_RESOLVER_IS_COUNTER")
            var = variance_of(session, Decimal(str(last["cash_total"])),
                              Decimal(str(last["check_total"])), last["check_count"])
            field_ids = await CashRemittanceService._book(
                conn, session, last["counted_by"], Decimal(str(last["cash_total"])),
                Decimal(str(last["check_total"])), last["check_count"], var,
                justification=justification.strip()[:2000], resolver=user_id,
            )
            row = await conn.fetchrow("SELECT * FROM cash_sessions WHERE id = $1", session_id)
            await _audit(conn, user_id, "cash_session.discrepancy_resolved", session_id, {
                "variance": float(var["variance"]),
                "variance_cash": float(var["variance_cash"]),
                "variance_check": float(var["variance_check"]),
                "justification": justification.strip(),
            })
            return {"session": serialize(row), "booked": True,
                    "field_payment_ids": field_ids, "variance": float(var["variance"])}

    # ---------------------------------------------------------- booking
    @staticmethod
    async def _book(conn, session, counter_id, cash_total: Decimal,
                    check_total: Decimal, check_count: int, var: Dict[str, Any], *,
                    justification: Optional[str], resolver: Optional[UUID]) -> List[str]:
        """Freeze the drawer and book its payments (caller's transaction,
        session row already locked). Returns field payment ids completed
        here (receipts are issued after commit by the caller)."""
        field_ids: List[str] = []
        if session["kind"] == "field":
            field_ids = await CashRemittanceService._complete_field_payments(
                conn, session, counter_id,
            )
        await conn.execute("""
            UPDATE service_payments sp
            SET accounting_status = 'booked', booked_at = NOW()
            FROM cash_session_payments l
            WHERE l.session_id = $1 AND l.entry_type = 'collection'
              AND sp.id = l.payment_id
              AND sp.accounting_status IN ('pending_remittance', 'remitted')
        """, session["id"])
        await conn.execute("""
            UPDATE cash_sessions
            SET status = 'booked', counted_cash = $2, counted_check = $3,
                counted_check_count = $4, variance_cash = $5, variance_check = $6,
                variance = $7, counted_at = COALESCE(
                    CASE WHEN $10::uuid IS NULL THEN NOW() END, counted_at, NOW()),
                counted_by = $8, booked_at = NOW(),
                resolution_justification = $9, resolved_by = $10,
                resolved_at = CASE WHEN $10::uuid IS NULL THEN NULL ELSE NOW() END,
                updated_at = NOW()
            WHERE id = $1
        """, session["id"], cash_total, check_total, int(check_count or 0),
            var["variance_cash"], var["variance_check"], var["variance"],
            counter_id, justification, resolver)
        # Arqueo verification code (phase C registry), stable per session.
        from app.modules.shared.services.document_registry import ensure_document_code
        entity_id = await conn.fetchval(
            "SELECT id FROM entities WHERE code = $1", session["entity_code"],
        )
        await ensure_document_code(conn, "cash_arqueo", session["id"],
                                   entity_id=entity_id, issued_by=resolver or counter_id)
        return field_ids

    @staticmethod
    async def _complete_field_payments(conn, session, counter_id) -> List[str]:
        """Field cash counted → its payments complete (same pipeline as the
        former per-payment reconciliation: obligations routed)."""
        from app.modules.fiscal_services.services.license_service import LicenseService

        profile_id = await CashRemittanceService._supervisor_profile(
            conn, counter_id, session["entity_code"],
        )
        rows = await conn.fetch("""
            SELECT sp.id FROM cash_session_payments l
            JOIN service_payments sp ON sp.id = l.payment_id
            WHERE l.session_id = $1 AND l.entry_type = 'collection'
              AND sp.workflow_status::text = 'field_collected'
              AND COALESCE(sp.accounting_status, '') <> 'reversed'
            ORDER BY sp.id
            FOR UPDATE OF sp
        """, session["id"])
        done: List[str] = []
        for r in rows:
            updated = await conn.fetchval("""
                UPDATE service_payments
                SET workflow_status = 'completed', status = 'completed',
                    validated_by_agent_id = $2, validated_at = NOW(),
                    paid_at = COALESCE(paid_at, NOW()), updated_at = NOW()
                WHERE id = $1 AND workflow_status = 'field_collected'
                RETURNING id
            """, r["id"], profile_id)
            if updated:
                await LicenseService.on_payment_completed(conn, str(r["id"]))
                done.append(str(r["id"]))
        return done

    # ---------------------------------------------------------- reads
    @staticmethod
    async def get_session(conn, user_id: UUID, session_id: UUID, *,
                          may_supervise: bool) -> Dict[str, Any]:
        row = await conn.fetchrow("""
            SELECT cs.*, u.full_name AS agent_name, el.location_name AS site_name,
                   cu.full_name AS counted_by_name, ru.full_name AS resolved_by_name
            FROM cash_sessions cs
            JOIN users u ON u.id = cs.agent_id
            LEFT JOIN entity_locations el ON el.id = cs.treasury_location_id
            LEFT JOIN users cu ON cu.id = cs.counted_by
            LEFT JOIN users ru ON ru.id = cs.resolved_by
            WHERE cs.id = $1
        """, session_id)
        if not row:
            raise CashNotFoundError("CASH_SESSION_NOT_FOUND")
        if str(row["agent_id"]) != str(user_id):
            if not may_supervise:
                raise CashNotFoundError("CASH_SESSION_NOT_FOUND")
            try:
                await CashRemittanceService.assert_session_scope(conn, user_id, row)
            except CashScopeError:
                raise CashNotFoundError("CASH_SESSION_NOT_FOUND")
        ledger = await conn.fetch("""
            SELECT l.id, l.entry_type, l.method, l.amount, l.reason, l.created_at,
                   sp.payment_reference, sp.receipt_number, sp.accounting_status,
                   sp.workflow_status::text AS workflow_status
            FROM cash_session_payments l
            JOIN service_payments sp ON sp.id = l.payment_id
            WHERE l.session_id = $1
            ORDER BY l.created_at, l.id
        """, session_id)
        counts = await conn.fetch("""
            SELECT c.count_no, c.role, c.denominations, c.cash_total, c.check_count,
                   c.check_total, c.variance, c.variance_check, c.justification,
                   c.created_at, u.full_name AS counted_by_name
            FROM cash_counts c JOIN users u ON u.id = c.counted_by
            WHERE c.session_id = $1
            ORDER BY c.role, c.count_no
        """, session_id)
        out = serialize(row)
        out["expected_cash_total"] = float((row["opening_float"] or 0) + (row["expected_cash"] or 0))
        out["ledger"] = [serialize(r) for r in ledger]
        out["counts"] = []
        for c in counts:
            d = serialize(c)
            if isinstance(d.get("denominations"), str):
                d["denominations"] = json.loads(d["denominations"])
            out["counts"].append(d)
        out["arqueo_available"] = row["status"] == "booked"
        return out

    @staticmethod
    async def queue(conn, user_id: UUID, *, statuses: Optional[List[str]] = None,
                    kind: Optional[str] = None, site: Optional[UUID] = None,
                    cursor: Optional[str] = None, limit: int = 50) -> Dict[str, Any]:
        """Supervisor queue, keyset-paginated on (sort timestamp, id)."""
        statuses = [s for s in (statuses or DEFAULT_QUEUE) if s in QUEUE_STATUSES] or list(DEFAULT_QUEUE)
        limit = max(1, min(int(limit or 50), 200))
        is_global = await CashRemittanceService.is_global(conn, user_id)
        params: List[Any] = [statuses, user_id]
        where = ["cs.status = ANY($1::text[])", "NOT cs.is_historical OR cs.status <> 'booked'"]
        if is_global:
            where.append("$2::uuid IS NOT NULL")  # keeps $2 typed
        else:
            where.append(CashRemittanceService.scope_sql("$2"))
        if kind in ("counter", "field"):
            params.append(kind)
            where.append(f"cs.kind = ${len(params)}")
        if site:
            params.append(site)
            where.append(f"cs.treasury_location_id = ${len(params)}")
        base_where = " AND ".join(f"({w})" for w in where)
        ts = "COALESCE(cs.remitted_at, cs.closed_at, cs.opened_at)"
        page_where = base_where
        if cursor:
            try:
                c_ts, c_id = cursor.split("|", 1)
                params.append(datetime.fromisoformat(c_ts))
                params.append(UUID(c_id))
                page_where += f" AND ({ts}, cs.id) > (${len(params) - 1}, ${len(params)})"
            except (ValueError, TypeError):
                raise CashError("CASH_INVALID_CURSOR")
        params.append(limit + 1)
        rows = await conn.fetch(f"""
            SELECT cs.id, cs.session_number, cs.kind, cs.status, cs.business_date,
                   cs.entity_code, cs.treasury_location_id, el.location_name AS site_name,
                   cs.agent_id, u.full_name AS agent_name, cs.mission_id,
                   cs.opening_float, cs.expected_cash, cs.expected_check, cs.check_count,
                   cs.payments_count, cs.declared_cash, cs.declared_check,
                   cs.variance, cs.opened_at, cs.closed_at, cs.remitted_at,
                   {ts} AS sort_ts
            FROM cash_sessions cs
            JOIN users u ON u.id = cs.agent_id
            LEFT JOIN entity_locations el ON el.id = cs.treasury_location_id
            WHERE {page_where}
            ORDER BY sort_ts, cs.id
            LIMIT ${len(params)}
        """, *params)
        has_more = len(rows) > limit
        rows = rows[:limit]
        # Counters on the whole scope (not the page) for the badges.
        n_params = params[: len(params) - (3 if cursor else 1)]
        counts = await conn.fetch(f"""
            SELECT cs.status, COUNT(*) AS n,
                   COALESCE(SUM(cs.opening_float + cs.expected_cash + cs.expected_check), 0) AS amount
            FROM cash_sessions cs
            WHERE {base_where}
            GROUP BY cs.status
        """, *n_params)
        items = []
        for r in rows:
            d = serialize(r)
            d["expected_total"] = float((r["opening_float"] or 0) + (r["expected_cash"] or 0)
                                        + (r["expected_check"] or 0))
            d.pop("sort_ts", None)
            items.append(d)
        next_cursor = None
        if has_more and rows:
            last = rows[-1]
            next_cursor = f"{last['sort_ts'].isoformat()}|{last['id']}"
        return {
            "items": items,
            "next_cursor": next_cursor,
            "counts": {r["status"]: {"count": r["n"], "amount": float(r["amount"])} for r in counts},
        }

    @staticmethod
    async def remit_qr(conn, agent_id: UUID, session_id: UUID) -> Dict[str, Any]:
        row = await conn.fetchrow("SELECT * FROM cash_sessions WHERE id = $1", session_id)
        if not row or str(row["agent_id"]) != str(agent_id):
            raise CashNotFoundError("CASH_SESSION_NOT_FOUND")
        if row["status"] not in ("closed", "remitted", "discrepancy", "open"):
            raise CashConflictError("CASH_NOT_REMITTABLE")
        payload = remit_qr_payload(row["session_number"])
        qr_png = None
        try:
            from app.modules.payments.services.receipt_service import receipt_service
            qr_png = receipt_service._generate_qr_code(payload)
        except Exception as e:  # pragma: no cover - the payload alone is enough
            logger.warning("Remittance QR image failed: %s", e)
        return {"session_number": row["session_number"], "payload": payload,
                "qr_png_base64": qr_png}

    @staticmethod
    async def lookup(conn, user_id: UUID, payload: str) -> Dict[str, Any]:
        number = parse_remit_qr(payload)
        if not number:
            raise CashNotFoundError("CASH_INVALID_QR")
        sid = await conn.fetchval(
            "SELECT id FROM cash_sessions WHERE session_number = $1", number,
        )
        if not sid:
            raise CashNotFoundError("CASH_INVALID_QR")
        return await CashRemittanceService.get_session(conn, user_id, sid, may_supervise=True)

    # ---------------------------------------------------------- notifications
    @staticmethod
    async def notification_targets(conn, session_id: UUID, kind: str) -> List[Dict[str, Any]]:
        """Recipients: 'agent' (the session agent), 'site' (supervisors of
        the session scope), 'escalation' (main-office supervisors of the
        entity + global admins)."""
        if kind == "agent":
            rows = await conn.fetch("""
                SELECT u.id, u.email, u.full_name, u.phone_number, u.preferred_language
                FROM cash_sessions cs JOIN users u ON u.id = cs.agent_id
                WHERE cs.id = $1 AND u.status = 'active'
            """, session_id)
        elif kind == "site":
            rows = await conn.fetch(f"""
                SELECT DISTINCT u.id, u.email, u.full_name, u.phone_number, u.preferred_language
                FROM cash_sessions cs
                JOIN entities pe ON pe.code = cs.entity_code
                JOIN agent_profiles p ON p.entity_id = pe.id AND p.is_active AND p.is_supervisor
                JOIN users u ON u.id = p.user_id AND u.status = 'active'
                WHERE cs.id = $1 AND u.id <> cs.agent_id
                  AND {CashRemittanceService.scope_sql('p.user_id')}
                LIMIT 20
            """, session_id)
        else:
            rows = await conn.fetch("""
                SELECT DISTINCT u.id, u.email, u.full_name, u.phone_number, u.preferred_language
                FROM cash_sessions cs
                JOIN entities e ON e.code = cs.entity_code
                JOIN agent_profiles ap ON ap.entity_id = e.id AND ap.is_supervisor AND ap.is_active
                JOIN entity_locations el ON el.id = ap.entity_location_id AND el.is_main_office
                JOIN users u ON u.id = ap.user_id AND u.status = 'active'
                WHERE cs.id = $1 AND u.id <> cs.agent_id
                UNION
                SELECT u.id, u.email, u.full_name, u.phone_number, u.preferred_language
                FROM users u JOIN roles r ON r.id = u.role_id
                WHERE r.code IN ('admin', 'super_admin') AND u.status = 'active'
                LIMIT 20
            """, session_id)
        return [dict(r) for r in rows]

    @staticmethod
    async def publish(conn, event_name: str, session_id: UUID,
                      targets: List[str],
                      extra: Optional[Dict[str, Any]] = None) -> int:
        """Publish one event per recipient (after commit). Never raises.
        `extra` adds template variables (e.g. hours_late for the E5 job)."""
        try:
            from app.core.events import EventBus, EventType

            event = getattr(EventType, event_name)
            s = await conn.fetchrow("""
                SELECT cs.*, u.full_name AS agent_name, el.location_name AS site_name
                FROM cash_sessions cs
                JOIN users u ON u.id = cs.agent_id
                LEFT JOIN entity_locations el ON el.id = cs.treasury_location_id
                WHERE cs.id = $1
            """, session_id)
            if not s:
                return 0
            expected = (s["opening_float"] or 0) + (s["expected_cash"] or 0) + (s["expected_check"] or 0)
            counted = (s["counted_cash"] or 0) + (s["counted_check"] or 0)
            base = {
                "session_id": str(s["id"]),
                "session_number": s["session_number"],
                "agent_name": s["agent_name"],
                "site_name": s["site_name"] or s["entity_code"],
                "cash_expected_total": float(expected),
                "cash_counted_total": float(counted),
                "cash_variance": float(s["variance"] or 0),
                "payments_count": s["payments_count"],
                "kind": s["kind"],
                **(extra or {}),
            }
            sent = 0
            seen = set()
            for t in targets:
                for r in await CashRemittanceService.notification_targets(conn, session_id, t):
                    if r["id"] in seen or not (r["email"] or r["phone_number"]):
                        continue
                    seen.add(r["id"])
                    EventBus.publish_nowait(event, {
                        **base,
                        "user_id": str(r["id"]),
                        "user_email": r["email"],
                        "user_phone": r["phone_number"],
                        "user_name": r["full_name"],
                        "preferred_language": r["preferred_language"] or "es",
                    })
                    sent += 1
            return sent
        except Exception as e:  # pragma: no cover - notifications never break the flow
            logger.warning("Cash event %s failed for %s: %s", event_name, session_id, e)
            return 0

