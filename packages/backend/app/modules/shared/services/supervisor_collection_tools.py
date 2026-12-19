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
    """Licence money due to the entity (as beneficiary), whoever collected it."""
    scope = scope_of(kwargs)
    days = _int_arg(kwargs.get("days", 30), 30, 1, 366)
    e_sql, e_params = scope.entity_clause("pa.beneficiary_entity_code", 1)
    rows = await db.fetch(f"""
        SELECT pa.beneficiary_entity_code AS beneficiary,
               sp.entity_code AS collector,
               COUNT(DISTINCT pa.payment_id) FILTER (WHERE pa.applied_at IS NOT NULL) AS payments_received,
               COALESCE(SUM(pa.amount + pa.penalty_amount)
                        FILTER (WHERE pa.applied_at IS NOT NULL), 0) AS received,
               COUNT(DISTINCT pa.payment_id) FILTER (
                   WHERE pa.applied_at IS NULL AND sp.status::text IN ('pending', 'processing')
               ) AS payments_in_flight,
               COALESCE(SUM(pa.amount + pa.penalty_amount) FILTER (
                   WHERE pa.applied_at IS NULL AND sp.status::text IN ('pending', 'processing')
               ), 0) AS in_flight
        FROM payment_allocations pa
        JOIN service_payments sp ON sp.id = pa.payment_id
        WHERE COALESCE(pa.applied_at, pa.created_at) >= NOW() - make_interval(days => $1)
          {e_sql}
        GROUP BY 1, 2
        ORDER BY received DESC
    """, days, *e_params)
    lines = _rows(rows)
    return {
        "days": days,
        "by_collector": lines,
        "total_received": sum(r["received"] for r in lines),
        "total_in_flight": sum(r["in_flight"] for r in lines),
        "to_be_transferred": sum(
            r["received"] for r in lines if r["collector"] != r["beneficiary"]
        ),
    }


COLLECTION_FUNCTION_MAP: Dict[str, Any] = {
    "get_pending_manual_payments": get_pending_manual_payments,
    "get_collections_by_agent": get_collections_by_agent,
    "get_field_collections_pending": get_field_collections_pending,
    "get_beneficiary_allocations": get_beneficiary_allocations,
}

COLLECTION_FUNC_DECLS: list = []
if _VERTEX:
    COLLECTION_FUNC_DECLS = [
        FunctionDeclaration(name="get_pending_manual_payments", description="Pagos en efectivo/cheque pendientes de validacion por ventanilla (antiguedad, SLA, escalados)", parameters={"type": "object", "properties": {}}),
        FunctionDeclaration(name="get_collections_by_agent", description="Pagos validados y rechazados por agente en los ultimos N dias", parameters={"type": "object", "properties": {"days": {"type": "integer", "description": "Periodo en dias (default 7)"}}}),
        FunctionDeclaration(name="get_field_collections_pending", description="Cobros de campo pendientes de conciliacion por el supervisor, por cobrador", parameters={"type": "object", "properties": {}}),
        FunctionDeclaration(name="get_beneficiary_allocations", description="Importes de licencias que corresponden a tu entidad como beneficiaria (cobrados por la ventanilla unica u otra entidad): recibido, en curso y por transferir", parameters={"type": "object", "properties": {"days": {"type": "integer", "description": "Periodo en dias (default 30)"}}}),
    ]

COLLECTION_PROMPT_FRAGMENT = """
HERRAMIENTAS DE CAJA (tu entidad cobra directamente):
| Funcion | Descripcion |
|---|---|
| get_pending_manual_payments | Pagos efectivo/cheque pendientes por ventanilla |
| get_collections_by_agent | Validaciones y rechazos por agente |
| get_field_collections_pending | Cobros de campo pendientes de arqueo (fuera de plazo) |
| get_beneficiary_allocations | Cuota de licencias cobradas para tu entidad (ventanilla unica) |
"""
