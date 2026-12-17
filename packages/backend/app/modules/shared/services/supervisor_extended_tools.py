"""
Supervisor Extended Tools — Composable tools for entity-specific supervision.

These tools extend the base supervisor tools (supervisor_tools.py) with
domain-specific functions for inspections, licenses, and appointments.

Loaded conditionally based on entity workflow_codes:
  - Inspection tools → entities with INSPECCION/MATRICULACION workflows
  - License tools → entities with OMS/commercial license workflows
  - Appointment tools → entities with appointment-based workflows

Authorization (phase B — 2026-12-17): every function reads its scope ONLY
from the server-injected `_scope` (`scope_of(kwargs)`, fail closed):
  - inspections   → field_inspections.entity_id / entity_location_id
  - appointments  → the owning service request (entity + site)
  - licences      → the SAME scope as the licence routes
                    (OmsAgentService.resolve_agent_context: city, processing
                    mode, fee_type / ministry of the obligations). A caller
                    without an OMS licence scope (e.g. ONRC) gets ScopeDenied.
Companies are matched exactly (NIF, or legal name case-insensitively).
"""

from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID


from app.modules.shared.services.analyst_scope import AnalystScope, ScopeDenied, scope_of

try:
    from vertexai.generative_models import FunctionDeclaration
    _VERTEX = True
except ImportError:
    _VERTEX = False


def _int_arg(value: Any, default: int, lo: int, hi: int) -> int:
    """Clamp a model-provided integer argument."""
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


# ============================================================================
# SCOPE HELPERS
# ============================================================================

def _inspection_clause(scope: AnalystScope, alias: str, offset: int) -> Tuple[str, List[Any]]:
    """field_inspections row inside the scope (entity_id + entity_location_id,
    the same two columns as agent_profiles)."""
    return scope.agent_clause(alias, offset)


async def _licence_scope(db, scope: AnalystScope) -> Optional[Dict[str, Any]]:
    """Licence queue scope of the caller, None for admin.

    Mirrors license_routes.get_agent_scope: only OMS processor roles have one.
    """
    if scope.is_admin:
        return None
    from app.modules.fiscal_services.services.oms_agent_service import OmsAgentService
    try:
        return await OmsAgentService.resolve_agent_context(db, UUID(scope.user_id))
    except ValueError as exc:
        raise ScopeDenied(f"no licence scope: {exc}")


def _licence_clause(ctx: Optional[Dict[str, Any]], alias: str, offset: int) -> Tuple[str, List[Any]]:
    """commercial_licenses row (alias) inside the licence scope — the same
    predicates as license_routes.AgentScope.ensure_license."""
    if ctx is None:
        return "", []
    parts: List[str] = []
    params: List[Any] = []
    if ctx.get("queue_city_id") is not None:
        params.append(ctx["queue_city_id"])
        parts.append(f"{alias}.city_id = ${offset + len(params)}::uuid")
    if ctx.get("queue_processing_mode"):
        params.append(ctx["queue_processing_mode"])
        parts.append(f"{alias}.processing_mode = ${offset + len(params)}")
    fee_type, ministry = ctx.get("queue_fee_type"), ctx.get("queue_ministry_id")
    if fee_type or ministry is not None:
        params.extend([fee_type, ministry])
        n_fee, n_min = offset + len(params) - 1, offset + len(params)
        parts.append(
            f"EXISTS (SELECT 1 FROM license_obligations lo_sc WHERE lo_sc.license_id = {alias}.id"
            f" AND (${n_fee}::text IS NULL OR lo_sc.fee_type = ${n_fee})"
            f" AND (${n_min}::int IS NULL OR lo_sc.ministry_id = ${n_min}))"
        )
    if not parts:
        # A non-admin licence scope must restrict something — fail closed.
        raise ScopeDenied("empty licence scope")
    return "".join(f" AND {p}" for p in parts), params


def _obligation_clause(ctx: Optional[Dict[str, Any]], alias: str, offset: int) -> Tuple[str, List[Any]]:
    """license_obligations lines of the caller's own fee_type / ministry
    (license_routes.AgentScope.ensure_obligations)."""
    if ctx is None:
        return "", []
    fee_type, ministry = ctx.get("queue_fee_type"), ctx.get("queue_ministry_id")
    if not fee_type and ministry is None:
        return "", []
    n_fee, n_min = offset + 1, offset + 2
    return (
        f" AND (${n_fee}::text IS NULL OR {alias}.fee_type = ${n_fee})"
        f" AND (${n_min}::int IS NULL OR {alias}.ministry_id = ${n_min})",
        [fee_type, ministry],
    )


def _company_query(kwargs: Dict[str, Any]) -> str:
    query = kwargs.get("query", "")
    return query.strip() if isinstance(query, str) else ""


# ============================================================================
# INSPECTION TOOLS (OMS, ITVE)
# ============================================================================

async def get_inspection_stats(db, **kwargs) -> dict:
    """Stats inspections par periode (total, en cours, completees, scelles en attente)."""
    scope = scope_of(kwargs)
    days = _int_arg(kwargs.get("days", 30), 30, 1, 366)
    ic, ip = _inspection_clause(scope, "fi", 1)
    row = await db.fetchrow(f"""
        SELECT
            COUNT(*) AS total,
            COUNT(*) FILTER (WHERE fi.status = 'completed') AS completed,
            COUNT(*) FILTER (WHERE fi.status = 'in_progress') AS in_progress,
            COUNT(*) FILTER (WHERE fi.seal_applied = true) AS sealed,
            COUNT(*) FILTER (WHERE fi.seal_applied = true AND fi.seal_approved_by IS NULL) AS pending_seal_approval,
            COUNT(*) FILTER (WHERE fi.mise_en_demeure_issued = true) AS mise_en_demeure,
            COUNT(*) FILTER (WHERE fi.payment_collected = true) AS with_payment,
            COALESCE(SUM(fi.payment_amount) FILTER (WHERE fi.payment_collected = true), 0) AS total_collected
        FROM field_inspections fi
        WHERE fi.created_at >= NOW() - make_interval(days => $1)
          {ic}
    """, days, *ip)
    return dict(row) if row else {}


async def get_pending_seals(db, **kwargs) -> dict:
    """Scelles en attente d'approbation superviseur."""
    scope = scope_of(kwargs)
    ic, ip = _inspection_clause(scope, "fi", 0)
    rows = await db.fetch(f"""
        SELECT fi.id::text, fi.inspection_date::text, fi.seal_reason,
               fi.seal_proposed_at::text, fi.seal_notes,
               c.legal_name AS company_name, u.first_name || ' ' || u.last_name AS agent_name
        FROM field_inspections fi
        LEFT JOIN companies c ON c.id = fi.company_id
        LEFT JOIN users u ON u.id = fi.agent_id
        WHERE fi.seal_applied = true
          AND fi.seal_approved_by IS NULL
          {ic}
        ORDER BY fi.seal_proposed_at ASC
        LIMIT 20
    """, *ip)
    return {"pending_seals": [dict(r) for r in rows], "total": len(rows)}


async def get_inspections_by_company(db, **kwargs) -> dict:
    """Inspections d'une entreprise par NIF ou raison sociale exacte."""
    scope = scope_of(kwargs)
    query = _company_query(kwargs)
    if not query:
        return {"error": "Provide company NIF or exact legal name"}
    ic, ip = _inspection_clause(scope, "fi", 1)
    rows = await db.fetch(f"""
        SELECT fi.id::text, fi.inspection_date::text, fi.status, fi.result,
               fi.activity_conforme, fi.unpaid_obligations_count,
               fi.unpaid_obligations_amount, fi.seal_applied,
               c.legal_name AS company_name
        FROM field_inspections fi
        JOIN companies c ON c.id = fi.company_id
        WHERE (c.nif = $1 OR lower(c.legal_name) = lower($1))
          {ic}
        ORDER BY fi.created_at DESC
        LIMIT 15
    """, query, *ip)
    return {"inspections": [dict(r) for r in rows], "total": len(rows)}


async def get_compliance_summary(db, **kwargs) -> dict:
    """Resume conformite par zone (licences du perimetre)."""
    scope = scope_of(kwargs)
    lc, lp = _licence_clause(await _licence_scope(db, scope), "cl", 0)
    rows = await db.fetch(f"""
        SELECT cz.zone_code, cz.name_es AS zone_name,
               COUNT(DISTINCT cl.id) AS total_licenses,
               COUNT(DISTINCT cl.id) FILTER (WHERE cl.compliance_score >= 80) AS compliant,
               COUNT(DISTINCT cl.id) FILTER (WHERE cl.compliance_score < 50) AS critical,
               ROUND(AVG(cl.compliance_score)::numeric, 1) AS avg_score
        FROM commercial_licenses cl
        JOIN commerce_zones cz ON cz.id = cl.zone_id
        WHERE cl.status IN ('active', 'overdue')
          {lc}
        GROUP BY cz.zone_code, cz.name_es
        ORDER BY avg_score ASC
    """, *lp)
    return {"zones": [dict(r) for r in rows], "total": len(rows)}


async def get_overdue_obligations(db, **kwargs) -> dict:
    """Obligations en retard par priorite (lignes du perimetre)."""
    scope = scope_of(kwargs)
    ctx = await _licence_scope(db, scope)
    lc, lp = _licence_clause(ctx, "cl", 0)
    oc, op = _obligation_clause(ctx, "lo", len(lp))
    rows = await db.fetch(f"""
        SELECT lo.id::text, lo.fee_type, lo.amount, lo.penalty_amount,
               lo.due_date::text, lo.status,
               c.legal_name AS company_name, c.nif
        FROM license_obligations lo
        JOIN commercial_licenses cl ON cl.id = lo.license_id
        JOIN companies c ON c.id = cl.company_id
        WHERE lo.status = 'overdue'
          AND lo.due_date < NOW()
          {lc} {oc}
        ORDER BY lo.due_date ASC
        LIMIT 20
    """, *lp, *op)
    return {"overdue": [dict(r) for r in rows], "total": len(rows)}


# ============================================================================
# LICENSE TOOLS (OMS)
# ============================================================================

async def get_license_stats(db, **kwargs) -> dict:
    """Stats licences commerciales (actives, expirees, suspendues)."""
    scope = scope_of(kwargs)
    lc, lp = _licence_clause(await _licence_scope(db, scope), "cl", 0)
    rows = await db.fetch(f"""
        SELECT cl.status, COUNT(*) AS count,
               COALESCE(SUM(cl.total_amount), 0) AS total_amount
        FROM commercial_licenses cl
        WHERE TRUE {lc}
        GROUP BY cl.status
        ORDER BY count DESC
    """, *lp)
    return {"by_status": [dict(r) for r in rows]}


async def get_expiring_licenses(db, **kwargs) -> dict:
    """Licences qui expirent dans N jours."""
    scope = scope_of(kwargs)
    days = _int_arg(kwargs.get("days", 30), 30, 1, 366)
    lc, lp = _licence_clause(await _licence_scope(db, scope), "cl", 1)
    rows = await db.fetch(f"""
        SELECT cl.id::text, cl.fiscal_year, cl.deadline::text, cl.status,
               cl.total_amount, cl.compliance_score,
               c.legal_name AS company_name, c.nif,
               cz.name_es AS zone_name
        FROM commercial_licenses cl
        JOIN companies c ON c.id = cl.company_id
        LEFT JOIN commerce_zones cz ON cz.id = cl.zone_id
        WHERE cl.deadline BETWEEN NOW() AND NOW() + make_interval(days => $1)
          AND cl.status = 'active'
          {lc}
        ORDER BY cl.deadline ASC
        LIMIT 20
    """, days, *lp)
    return {"expiring": [dict(r) for r in rows], "total": len(rows)}


async def get_license_by_company(db, **kwargs) -> dict:
    """Detail licence + obligations d'une entreprise (NIF ou raison sociale exacte)."""
    scope = scope_of(kwargs)
    query = _company_query(kwargs)
    if not query:
        return {"error": "Provide company NIF or exact legal name"}
    ctx = await _licence_scope(db, scope)
    lc, lp = _licence_clause(ctx, "cl", 1)
    row = await db.fetchrow(f"""
        SELECT cl.id, cl.fiscal_year, cl.status, cl.total_amount,
               cl.amount_paid, cl.penalty_amount,
               cl.obligations_total, cl.obligations_paid, cl.obligations_overdue,
               cl.compliance_score, cl.deadline::text,
               c.legal_name AS company_name, c.nif
        FROM commercial_licenses cl
        JOIN companies c ON c.id = cl.company_id
        WHERE (c.nif = $1 OR lower(c.legal_name) = lower($1))
          {lc}
        ORDER BY cl.created_at DESC
        LIMIT 1
    """, query, *lp)
    if not row:
        return {"error": f"No license found for '{query}'"}
    result = dict(row)
    oc, op = _obligation_clause(ctx, "lo", 1)
    obligations = await db.fetch(f"""
        SELECT lo.fee_type, lo.amount, lo.penalty_amount, lo.due_date::text, lo.status
        FROM license_obligations lo
        WHERE lo.license_id = $1
          {oc}
        ORDER BY lo.due_date
    """, row["id"], *op)
    result["obligations"] = [dict(o) for o in obligations]
    return result


async def get_zone_coverage(db, **kwargs) -> dict:
    """Couverture par zone commerciale (licences du perimetre)."""
    scope = scope_of(kwargs)
    lc, lp = _licence_clause(await _licence_scope(db, scope), "cl", 0)
    rows = await db.fetch(f"""
        SELECT cz.zone_code, cz.name_es AS zone_name, cz.zone_tier AS tier,
               COUNT(cl.id) AS license_count,
               COUNT(cl.id) FILTER (WHERE cl.status = 'active') AS active,
               COALESCE(SUM(cl.total_amount) FILTER (WHERE cl.status = 'active'), 0) AS revenue
        FROM commerce_zones cz
        LEFT JOIN commercial_licenses cl ON cl.zone_id = cz.id {lc}
        GROUP BY cz.id, cz.zone_code, cz.name_es, cz.zone_tier
        ORDER BY license_count DESC
    """, *lp)
    return {"zones": [dict(r) for r in rows], "total": len(rows)}


# ============================================================================
# APPOINTMENT TOOLS (CNEDOGE, DGT)
# ============================================================================

async def get_appointment_stats(db, **kwargs) -> dict:
    """Stats rendez-vous (confirmes, no-show, taux)."""
    scope = scope_of(kwargs)
    days = _int_arg(kwargs.get("days", 30), 30, 1, 366)
    rc, rp = scope.request_clause("sr", 1)
    row = await db.fetchrow(f"""
        SELECT
            COUNT(*) AS total,
            COUNT(*) FILTER (WHERE ar.status = 'confirmed') AS confirmed,
            COUNT(*) FILTER (WHERE ar.status = 'completed') AS completed,
            COUNT(*) FILTER (WHERE ar.status = 'cancelled') AS cancelled,
            COUNT(*) FILTER (WHERE sr.no_show_at IS NOT NULL) AS no_show
        FROM appointment_reservations ar
        JOIN service_requests sr ON sr.id = ar.service_request_id
        WHERE ar.created_at >= NOW() - make_interval(days => $1)
          {rc}
    """, days, *rp)
    result = dict(row) if row else {}
    total = result.get("total", 0)
    if total > 0:
        result["completion_rate"] = round(result.get("completed", 0) / total * 100, 1)
        result["no_show_rate"] = round(result.get("no_show", 0) / total * 100, 1)
    return result


async def get_slot_utilization(db, **kwargs) -> dict:
    """Taux de remplissage par creneau (sites du perimetre)."""
    scope = scope_of(kwargs)
    ec, ep = scope.entity_clause("e.code", 0)
    sc, sp = scope.site_clause("el.id", len(ep))
    rows = await db.fetch(f"""
        SELECT asc2.day_of_week, asc2.start_time::text,
               asc2.max_appointments_per_slot AS capacity,
               COUNT(ar.id) AS booked,
               el.location_name
        FROM appointment_slot_configs asc2
        JOIN entity_locations el ON el.id = asc2.entity_location_id
        JOIN entities e ON e.id = el.entity_id
        LEFT JOIN appointment_reservations ar ON ar.entity_location_id = asc2.entity_location_id
            AND EXTRACT(DOW FROM ar.appointment_date) = asc2.day_of_week
            AND ar.appointment_time = asc2.start_time
            AND ar.status NOT IN ('cancelled', 'expired')
            AND ar.appointment_date >= NOW() - INTERVAL '30 days'
        WHERE asc2.is_active = true
          {ec} {sc}
        GROUP BY asc2.day_of_week, asc2.start_time, asc2.max_appointments_per_slot, el.location_name
        ORDER BY asc2.day_of_week, asc2.start_time
    """, *ep, *sp)
    return {"slots": [dict(r) for r in rows], "total": len(rows)}


async def get_no_show_patterns(db, **kwargs) -> dict:
    """Patterns de no-show par jour/heure."""
    scope = scope_of(kwargs)
    rc, rp = scope.request_clause("sr", 0)
    rows = await db.fetch(f"""
        SELECT
            EXTRACT(DOW FROM sr.cita_date)::int AS day_of_week,
            sr.cita_time::text AS time_slot,
            COUNT(*) AS no_shows
        FROM service_requests sr
        WHERE sr.no_show_at IS NOT NULL
          AND sr.cita_date IS NOT NULL
          {rc}
        GROUP BY day_of_week, time_slot
        ORDER BY no_shows DESC
        LIMIT 10
    """, *rp)
    return {"patterns": [dict(r) for r in rows], "total": len(rows)}


# ============================================================================
# FUNCTION MAPS
# ============================================================================

INSPECTION_FUNCTION_MAP: Dict[str, Any] = {
    "get_inspection_stats": get_inspection_stats,
    "get_pending_seals": get_pending_seals,
    "get_inspections_by_company": get_inspections_by_company,
    "get_compliance_summary": get_compliance_summary,
    "get_overdue_obligations": get_overdue_obligations,
}

LICENSE_FUNCTION_MAP: Dict[str, Any] = {
    "get_license_stats": get_license_stats,
    "get_expiring_licenses": get_expiring_licenses,
    "get_license_by_company": get_license_by_company,
    "get_zone_coverage": get_zone_coverage,
}

APPOINTMENT_FUNCTION_MAP: Dict[str, Any] = {
    "get_appointment_stats": get_appointment_stats,
    "get_slot_utilization": get_slot_utilization,
    "get_no_show_patterns": get_no_show_patterns,
}


# ============================================================================
# FUNCTION DECLARATIONS (Gemini)
# ============================================================================

INSPECTION_FUNC_DECLS: list = []
LICENSE_FUNC_DECLS: list = []
APPOINTMENT_FUNC_DECLS: list = []

if _VERTEX:
    INSPECTION_FUNC_DECLS = [
        FunctionDeclaration(name="get_inspection_stats", description="Estadisticas de inspecciones (total, completadas, scellados pendientes)", parameters={"type": "object", "properties": {"days": {"type": "integer", "description": "Periodo en dias (default 30)"}}}),
        FunctionDeclaration(name="get_pending_seals", description="Scellados pendientes de aprobacion del supervisor", parameters={"type": "object", "properties": {}}),
        FunctionDeclaration(name="get_inspections_by_company", description="Inspecciones de una empresa por nombre o NIF", parameters={"type": "object", "properties": {"query": {"type": "string", "description": "NIF exacto o razón social exacta de la empresa"}}, "required": ["query"]}),
        FunctionDeclaration(name="get_compliance_summary", description="Resumen de conformidad por zona comercial", parameters={"type": "object", "properties": {}}),
        FunctionDeclaration(name="get_overdue_obligations", description="Obligaciones vencidas por prioridad", parameters={"type": "object", "properties": {}}),
    ]

    LICENSE_FUNC_DECLS = [
        FunctionDeclaration(name="get_license_stats", description="Estadisticas de licencias comerciales (activas, expiradas)", parameters={"type": "object", "properties": {}}),
        FunctionDeclaration(name="get_expiring_licenses", description="Licencias que expiran en los proximos N dias", parameters={"type": "object", "properties": {"days": {"type": "integer", "description": "Dias hacia adelante (default 30)"}}}),
        FunctionDeclaration(name="get_license_by_company", description="Detalle de licencia y obligaciones de una empresa", parameters={"type": "object", "properties": {"query": {"type": "string", "description": "NIF exacto o razón social exacta de la empresa"}}, "required": ["query"]}),
        FunctionDeclaration(name="get_zone_coverage", description="Cobertura de licencias por zona comercial", parameters={"type": "object", "properties": {}}),
    ]

    APPOINTMENT_FUNC_DECLS = [
        FunctionDeclaration(name="get_appointment_stats", description="Estadisticas de citas (confirmadas, no-show, tasa)", parameters={"type": "object", "properties": {"days": {"type": "integer", "description": "Periodo en dias (default 30)"}}}),
        FunctionDeclaration(name="get_slot_utilization", description="Tasa de utilizacion por horario de cita", parameters={"type": "object", "properties": {}}),
        FunctionDeclaration(name="get_no_show_patterns", description="Patrones de no-show por dia y hora", parameters={"type": "object", "properties": {}}),
    ]


# ============================================================================
# PROMPT FRAGMENTS (appended to supervisor base prompt)
# ============================================================================

INSPECTION_PROMPT_FRAGMENT = """
HERRAMIENTAS DE INSPECCION (disponibles para tu entidad):
| Funcion | Descripcion |
|---|---|
| get_inspection_stats | Estadisticas inspecciones (total, completadas, scellados) |
| get_pending_seals | Scellados pendientes de aprobacion |
| get_inspections_by_company | Inspecciones de una empresa |
| get_compliance_summary | Conformidad por zona |
| get_overdue_obligations | Obligaciones vencidas |
"""

LICENSE_PROMPT_FRAGMENT = """
HERRAMIENTAS DE LICENCIAS (disponibles para tu entidad):
| Funcion | Descripcion |
|---|---|
| get_license_stats | Estadisticas licencias (activas, expiradas) |
| get_expiring_licenses | Licencias proximas a expirar |
| get_license_by_company | Detalle licencia de una empresa |
| get_zone_coverage | Cobertura por zona comercial |
"""

APPOINTMENT_PROMPT_FRAGMENT = """
HERRAMIENTAS DE CITAS (disponibles para tu entidad):
| Funcion | Descripcion |
|---|---|
| get_appointment_stats | Estadisticas citas (confirmadas, no-show) |
| get_slot_utilization | Tasa de utilizacion por horario |
| get_no_show_patterns | Patrones de no-show |
"""
