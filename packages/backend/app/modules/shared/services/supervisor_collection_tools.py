"""
Supervisor "collection" tool group (phase D, limit L1 — 2026-12-18).

For supervisors of entities that collect payments THEMSELVES (Ayuntamiento,
Cámara de Comercio, …): their cash desk is not run by the Treasury, so the
treasury analyst never covers it. Enabled when the supervisor holds
`treasury.validate_payment` (DB-driven, see analyst_routes._resolve_agent_context
→ ctx["collects_payments"]); no entity code is hard-coded.

Read-only. Every query is restricted by the server-injected `_scope`
(`scope_of(kwargs)`, fail closed):
  - service_payments.entity_code (the COLLECTING entity) ∈ scope entities
  - licence payments collected by ANOTHER entity (guichet unique, phase L2):
    payment_allocations.beneficiary_entity_code ∈ scope entities — the
    beneficiary sees its share, never the collector's other lines
  - site: pending payments by their cash desk (`treasury_location_id`),
    decisions by the deciding agent's site, field cash by the collector's site.
"""

from decimal import Decimal
from typing import Any, Dict, List

from app.modules.shared.services.analyst_scope import scope_of

try:
    from vertexai.generative_models import FunctionDeclaration
    _VERTEX = True
except ImportError:
    _VERTEX = False


def _int_arg(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


def _rows(records) -> List[Dict[str, Any]]:
    out = []
    for r in records:
        d = dict(r)
        for k, v in d.items():
            if hasattr(v, "isoformat"):
                d[k] = v.isoformat()
            elif isinstance(v, Decimal):
                d[k] = float(v)
        out.append(d)
    return out


async def get_pending_manual_payments(db, **kwargs) -> dict:
    """Cash/check payments awaiting validation, per cash desk, with aging and SLA."""
    scope = scope_of(kwargs)
    e_sql, e_params = scope.entity_clause("sp.entity_code", 0)
    s_sql, s_params = scope.site_clause("sp.treasury_location_id", len(e_params))
    rows = await db.fetch(f"""
        SELECT COALESCE(el.location_name, 'Sin ventanilla') AS cash_desk,
               COUNT(*) AS pending,
               COALESCE(SUM(sp.total_amount), 0) AS amount,
               MIN(sp.created_at) AS oldest,
               ROUND(EXTRACT(EPOCH FROM (NOW() - MIN(sp.created_at))) / 3600) AS oldest_hours,
               COUNT(*) FILTER (WHERE sp.sla_target_date < NOW()) AS sla_overdue,
               COUNT(*) FILTER (WHERE sp.workflow_status = 'escalated_supervisor') AS escalated
        FROM service_payments sp
        LEFT JOIN entity_locations el ON el.id = sp.treasury_location_id
        WHERE sp.workflow_status IN ('pending_agent_review', 'escalated_supervisor')
          AND sp.payment_method IN ('cash', 'check')
          {e_sql}{s_sql}
        GROUP BY 1
        ORDER BY pending DESC
    """, *e_params, *s_params)
    desks = _rows(rows)
    return {
        "cash_desks": desks,
        "total_pending": sum(d["pending"] for d in desks),
        "total_amount": sum(d["amount"] for d in desks),
    }


async def get_collections_by_agent(db, **kwargs) -> dict:
    """Validated / rejected manual payments per agent over the last N days."""
    scope = scope_of(kwargs)
    days = _int_arg(kwargs.get("days", 7), 7, 1, 366)
    e_sql, e_params = scope.entity_clause("sp.entity_code", 1)
    s_sql, s_params = scope.site_clause("ap.entity_location_id", 1 + len(e_params))
    rows = await db.fetch(f"""
        SELECT COALESCE(u.full_name, TRIM(CONCAT(u.first_name, ' ', u.last_name))) AS agent,
               el.location_name AS cash_desk,
               COUNT(*) FILTER (WHERE pva.action = 'approve') AS validated,
               COALESCE(SUM(sp.total_amount) FILTER (WHERE pva.action = 'approve'), 0) AS validated_amount,
               COUNT(*) FILTER (WHERE pva.action = 'reject') AS rejected,
               COALESCE(SUM(sp.total_amount) FILTER (WHERE pva.action = 'reject'), 0) AS rejected_amount
        FROM payment_validation_audit pva
        JOIN service_payments sp ON sp.id = pva.payment_id
        JOIN agent_profiles ap ON ap.id = pva.agent_profile_id
        JOIN users u ON u.id = ap.user_id
        LEFT JOIN entity_locations el ON el.id = ap.entity_location_id
        WHERE pva.action IN ('approve', 'reject')
          AND pva.created_at >= NOW() - make_interval(days => $1)
          {e_sql}{s_sql}
        GROUP BY 1, 2
        ORDER BY validated_amount DESC
        LIMIT 100
    """, days, *e_params, *s_params)
    return {"days": days, "agents": _rows(rows)}


async def get_field_collections_pending(db, **kwargs) -> dict:
    """Field cash collected by inspectors and not yet booked by a supervisor
    count. `past_block_threshold`: collections older than the field cash
    block delay (CASH_MAX_UNREMITTED_HOURS_FIELD, phase E)."""
    scope = scope_of(kwargs)
    e_sql, e_params = scope.entity_clause("sp.entity_code", 0)
    s_sql, s_params = scope.site_clause("ap.entity_location_id", len(e_params))
    rows = await db.fetch(f"""
        SELECT COALESCE(u.full_name, TRIM(CONCAT(u.first_name, ' ', u.last_name))) AS collector,
               COUNT(*) AS collections,
               COALESCE(SUM(sp.total_amount), 0) AS amount,
               MIN(sp.created_at) AS oldest,
               ROUND(EXTRACT(EPOCH FROM (NOW() - MIN(sp.created_at))) / 3600) AS oldest_hours,
               COUNT(*) FILTER (
                   WHERE sp.created_at < NOW() - make_interval(secs => 3600 * COALESCE((
                       SELECT (sr.rule_value #>> '{{}}')::float8 FROM system_rules sr
                       WHERE sr.rule_code = 'CASH_MAX_UNREMITTED_HOURS_FIELD'
                         AND sr.is_active), 48))
               ) AS past_block_threshold
        FROM service_payments sp
        JOIN users u ON u.id = sp.collected_by
        LEFT JOIN agent_profiles ap ON ap.user_id = sp.collected_by AND ap.is_active = true
        WHERE sp.collection_type = 'field'
          AND sp.workflow_status = 'field_collected'
          {e_sql}{s_sql}
        GROUP BY 1
        ORDER BY amount DESC
        LIMIT 100
    """, *e_params, *s_params)
    collectors = _rows(rows)
    return {
        "collectors": collectors,
        "total_collections": sum(c["collections"] for c in collectors),
        "total_amount": sum(c["amount"] for c in collectors),
    }


async def get_beneficiary_allocations(db, **kwargs) -> dict:
    """Money due to the entity as beneficiary (licence shares and its own
    services), whoever collected it — F3 shares view: received = money held
    by the collector (cash counted, electronic completed)."""
    scope = scope_of(kwargs)
    days = _int_arg(kwargs.get("days", 30), 30, 1, 366)
    e_sql, e_params = scope.entity_clause("s.beneficiary_entity_code", 1)
    rows = await db.fetch(f"""
        SELECT s.beneficiary_entity_code AS beneficiary,
               s.collector_entity_code AS collector,
               entity_reversement_policy(s.beneficiary_entity_code) AS policy,
               COUNT(DISTINCT s.payment_id) FILTER (WHERE s.is_held AND NOT s.is_reversed) AS payments_received,
               COALESCE(SUM(s.amount) FILTER (WHERE s.is_held AND NOT s.is_reversed), 0) AS received,
               COUNT(DISTINCT s.payment_id) FILTER (
                   WHERE NOT s.is_held AND NOT s.is_reversed
                     AND s.payment_status IN ('pending', 'processing', 'completed')
               ) AS payments_in_flight,
               COALESCE(SUM(s.amount) FILTER (
                   WHERE NOT s.is_held AND NOT s.is_reversed
                     AND s.payment_status IN ('pending', 'processing', 'completed')
               ), 0) AS in_flight
        FROM v_payment_shares s
        JOIN service_payments sp ON sp.id = s.payment_id
        WHERE COALESCE(s.held_at, sp.created_at) >= NOW() - make_interval(days => $1)
          {e_sql}
        GROUP BY 1, 2, 3
        ORDER BY received DESC
        LIMIT 200
    """, days, *e_params)
    lines = _rows(rows)
    return {
        "days": days,
        "by_collector": lines,
        "total_received": sum(r["received"] for r in lines),
        "total_in_flight": sum(r["in_flight"] for r in lines),
        # Only own-budget entities receive transfers; the rest is State budget.
        "to_be_transferred": sum(
            r["received"] for r in lines
            if r["collector"] != r["beneficiary"] and r["policy"] == "transfer"
        ),
    }


async def get_reversement_status(db, **kwargs) -> dict:
    """Reversement batches of the entity (as beneficiary or debtor): live
    batches by status, overdue approvals, last transfers (phase F3)."""
    scope = scope_of(kwargs)
    if scope.is_admin:
        where, params = "", []
    else:
        where = (" AND (b.beneficiary_entity_code = ANY($1::text[])"
                 " OR b.debtor_entity_code = ANY($1::text[]))")
        params = [list(scope.entity_codes)]
    rows = await db.fetch(f"""
        SELECT b.reference, b.debtor_entity_code AS debtor, b.beneficiary_entity_code AS beneficiary,
               b.period_start, b.period_end, b.status, b.total_amount, b.lines_count,
               b.approved_at, b.executed_at, b.value_date, b.confirmed_at,
               (b.status = 'approved' AND b.approved_at < NOW() - make_interval(days => COALESCE(
                    (SELECT (r.rule_value #>> '{{}}')::int FROM system_rules r
                     WHERE r.rule_code = 'REVERSEMENT_EXECUTION_SLA_DAYS' AND r.is_active), 10)))
                   AS overdue
        FROM reversement_batches b
        WHERE (b.status IN ('draft', 'submitted', 'approved', 'executed')
               OR b.updated_at > NOW() - interval '90 days'){where}
        ORDER BY b.updated_at DESC
        LIMIT 50
    """, *params)
    batches = _rows(rows)
    live = [b for b in batches if b["status"] in ("draft", "submitted", "approved")]
    return {
        "batches": batches,
        "live_count": len(live),
        "live_amount": sum(b["total_amount"] for b in live),
        "overdue": [b["reference"] for b in batches if b["overdue"]],
        "awaiting_confirmation": [b["reference"] for b in batches if b["status"] == "executed"],
    }


async def get_bank_reconciliation_status(db, **kwargs) -> dict:
    """Bank deposits of the entity's counted cash and unreconciled bank
    statement lines of its accounts (phase F4): what is still to deposit,
    in transit, in discrepancy, and the old unmatched movements."""
    scope = scope_of(kwargs)
    if scope.is_admin:
        cond_d, cond_s, cond_l, params = "TRUE", "TRUE", "TRUE", []
    else:
        cond_d = "d.entity_code = ANY($1::text[])"
        cond_s = "cs.entity_code = ANY($1::text[])"
        cond_l = "a.entity_code = ANY($1::text[])"
        params = [list(scope.entity_codes)]
    deposits = _rows(await db.fetch(f"""
        SELECT d.reference, d.entity_code, d.status, d.expected_amount, d.confirmed_amount,
               d.slip_number, d.slip_date, d.sent_at, d.sessions_count
        FROM bank_deposits d
        WHERE {cond_d} AND (d.status IN ('prepared', 'in_transit', 'discrepancy')
                            OR d.updated_at > NOW() - interval '30 days')
        ORDER BY d.updated_at DESC LIMIT 50
    """, *params))
    to_deposit = await db.fetchrow(f"""
        SELECT COUNT(*) AS sessions,
               MIN((cs.booked_at AT TIME ZONE 'Africa/Malabo')::date) AS oldest_booked
        FROM cash_sessions cs
        WHERE {cond_s} AND cs.status = 'booked' AND NOT cs.is_historical
          AND NOT EXISTS (SELECT 1 FROM bank_deposit_sessions bds
                          WHERE bds.session_id = cs.id AND bds.line_status = 'active')
    """, *params)
    lines = _rows(await db.fetch(f"""
        SELECT a.entity_code, a.bank_code, l.value_date, l.amount, l.bank_reference,
               left(l.description, 80) AS description, l.match_status
        FROM bank_statement_lines l
        JOIN entity_bank_accounts a ON a.id = l.account_id
        WHERE {cond_l} AND l.match_status IN ('unmatched', 'disputed')
        ORDER BY l.value_date LIMIT 50
    """, *params))
    pending = _rows([to_deposit])[0] if to_deposit else {}
    return {
        "deposits": deposits,
        "in_transit": [d["reference"] for d in deposits if d["status"] == "in_transit"],
        "discrepancies": [d["reference"] for d in deposits if d["status"] == "discrepancy"],
        "sessions_to_deposit": int(pending.get("sessions") or 0),
        "oldest_booked_not_deposited": pending.get("oldest_booked"),
        "unreconciled_lines": lines,
    }


COLLECTION_FUNCTION_MAP: Dict[str, Any] = {
    "get_pending_manual_payments": get_pending_manual_payments,
    "get_collections_by_agent": get_collections_by_agent,
    "get_field_collections_pending": get_field_collections_pending,
    "get_beneficiary_allocations": get_beneficiary_allocations,
    "get_reversement_status": get_reversement_status,
    "get_bank_reconciliation_status": get_bank_reconciliation_status,
}

COLLECTION_FUNC_DECLS: list = []
if _VERTEX:
    COLLECTION_FUNC_DECLS = [
        FunctionDeclaration(name="get_pending_manual_payments", description="Pagos en efectivo/cheque pendientes de validacion por ventanilla (antiguedad, SLA, escalados)", parameters={"type": "object", "properties": {}}),
        FunctionDeclaration(name="get_collections_by_agent", description="Pagos validados y rechazados por agente en los ultimos N dias", parameters={"type": "object", "properties": {"days": {"type": "integer", "description": "Periodo en dias (default 7)"}}}),
        FunctionDeclaration(name="get_field_collections_pending", description="Cobros de campo pendientes de conciliacion por el supervisor, por cobrador", parameters={"type": "object", "properties": {}}),
        FunctionDeclaration(name="get_beneficiary_allocations", description="Importes que corresponden a tu entidad como beneficiaria (licencias y servicios propios, cobrados por la ventanilla unica u otra entidad): recibido (dinero contado/confirmado), en curso y por transferir", parameters={"type": "object", "properties": {"days": {"type": "integer", "description": "Periodo en dias (default 30)"}}}),
        FunctionDeclaration(name="get_reversement_status", description="Lotes de reversion de tu entidad (beneficiaria o deudora): en preparacion, por aprobar, aprobados sin ejecutar (retrasos), transferidos por confirmar", parameters={"type": "object", "properties": {}}),
        FunctionDeclaration(name="get_bank_reconciliation_status", description="Depositos bancarios del efectivo contado de tu entidad (por depositar, en transito, con diferencia) y movimientos de extracto bancario no conciliados", parameters={"type": "object", "properties": {}}),
    ]

COLLECTION_PROMPT_FRAGMENT = """
HERRAMIENTAS DE CAJA (tu entidad cobra directamente):
| Funcion | Descripcion |
|---|---|
| get_pending_manual_payments | Pagos efectivo/cheque pendientes por ventanilla |
| get_collections_by_agent | Validaciones y rechazos por agente |
| get_field_collections_pending | Cobros de campo pendientes de arqueo (fuera de plazo) |
| get_beneficiary_allocations | Importes cobrados para tu entidad por otra entidad (ventanilla unica) |
| get_reversement_status | Lotes de reversion: por aprobar, retrasados, por confirmar |
| get_bank_reconciliation_status | Depositos bancarios pendientes/diferencias y movimientos no conciliados |
"""
