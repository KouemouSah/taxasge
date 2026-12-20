"""Field control planning tools for the LLM supervisor (phase M7).

Business tools on the weekly control plan of the CALLER'S site. Every tool
resolves the caller's inspector context from the server-injected scope
(`_scope.user_id`, fail closed) and goes through FieldPlanningService —
the same scope checks, rules and code as the planning screen, so the
assistant can never see or touch another site.

Write tools only touch a DRAFT (propose_plan, adjust_targets): approving a
plan stays a human action in the planning screen. Enabled with the
"inspection" tool group (entities running field missions).
"""

from datetime import date
from typing import Any, Dict, Optional
from uuid import UUID

from app.modules.inspections.services.field_planning_logic import next_week_start, week_start
from app.modules.inspections.services.field_planning_service import FieldPlanningService
from app.modules.shared.services.analyst_scope import ScopeDenied, scope_of

try:
    from vertexai.generative_models import FunctionDeclaration
    _VERTEX = True
except ImportError:
    _VERTEX = False


def _week(value: Any) -> date:
    if value:
        try:
            return week_start(date.fromisoformat(str(value)[:10]))
        except ValueError:
            pass
    return next_week_start(date.today())


def _limit(value: Any, default: int = 15) -> int:
    try:
        return max(1, min(50, int(value)))
    except (TypeError, ValueError):
        return default


async def _ctx(db, kwargs: Dict[str, Any]) -> Dict:
    scope = scope_of(kwargs)
    if scope.is_admin:
        raise ScopeDenied("planning tools act on the caller's own site")
    try:
        return await FieldPlanningService.supervisor_ctx(db, UUID(scope.user_id))
    except ValueError as e:
        raise ScopeDenied(str(e))


def _compact_item(i: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "item_id": i["id"], "license_id": i["license_id"], "company": i["company_name"],
        "city": i["city_name"], "zone": i["zone_code"], "agent": i["agent_name"],
        "day": i["planned_date"], "order": i["planned_order"],
        "risk": i["risk_score"], "level": i["risk_level"],
        "reasons": [r["code"] for r in i["risk_reasons"]],
        "carried_over": i["carried_over"], "removed": i["removed"],
    }


async def explain_plan(db, **kwargs) -> dict:
    """The week's proposal of the caller's site, item by item with reasons."""
    ctx = await _ctx(db, kwargs)
    draft = await FieldPlanningService.find_draft(db, ctx, _week(kwargs.get("week_start")))
    if not draft:
        return {"draft": None, "hint": "No proposal for that week: use propose_plan."}
    items = [i for i in draft["items"] if not i["removed"]]
    per_agent: Dict[str, int] = {}
    for i in items:
        per_agent[i["agent_name"] or "-"] = per_agent.get(i["agent_name"] or "-", 0) + 1
    return {
        "draft_id": draft["id"], "status": draft["status"], "week_start": draft["week_start"],
        "site": draft["site_name"], "summary": draft["summary"],
        "load_per_agent": per_agent,
        "items": [_compact_item(i) for i in items[:_limit(kwargs.get("limit"), 40)]],
    }


async def propose_plan(db, **kwargs) -> dict:
    """Generate (or regenerate) the DRAFT proposal of a week. Never approves."""
    ctx = await _ctx(db, kwargs)
    scope = scope_of(kwargs)
    draft = await FieldPlanningService.generate_draft(
        db, ctx, week=_week(kwargs.get("week_start")),
        regenerate=bool(kwargs.get("regenerate")), generated_by="assistant",
        user_id=UUID(scope.user_id),
    )
    return {
        "draft_id": draft["id"], "status": draft["status"], "week_start": draft["week_start"],
        "summary": draft["summary"],
        "note": "Draft only: the supervisor reviews and approves it in the planning screen.",
    }


async def adjust_targets(db, **kwargs) -> dict:
    """Remove / restore a company, move it to another agent or day (draft only)."""
    ctx = await _ctx(db, kwargs)
    draft_id, item_id = kwargs.get("draft_id"), kwargs.get("item_id")
    if not draft_id or not item_id:
        return {"error": "draft_id and item_id are required (see explain_plan)."}
    agent_id: Optional[UUID] = UUID(kwargs["agent_id"]) if kwargs.get("agent_id") else None
    day: Optional[date] = date.fromisoformat(kwargs["day"]) if kwargs.get("day") else None
    removed = kwargs.get("removed")
    draft = await FieldPlanningService.update_item(
        db, ctx, UUID(draft_id), UUID(item_id), agent_id=agent_id, planned_date=day,
        removed=bool(removed) if removed is not None else None,
    )
    item = next((i for i in draft["items"] if i["id"] == str(item_id)), None)
    return {"draft_id": draft["id"], "item": _compact_item(item) if item else None}


async def coverage_gaps(db, **kwargs) -> dict:
    """Coverage rate of the site and the riskiest licences not controlled
    within the coverage window."""
    ctx = await _ctx(db, kwargs)
    cov = await FieldPlanningService.coverage(db, ctx, limit=_limit(kwargs.get("limit")))
    return {
        "coverage_days": cov["coverage_days"], "coverage_rate": cov["coverage_rate"],
        "licences_total": cov["licences_total"], "licences_covered": cov["licences_covered"],
        "never_inspected": cov["licences_never_inspected"], "high_risk": cov["high_risk"],
        "by_city": cov["by_city"][:10],
        "gaps": [{
            "license_id": g["license_id"], "company": g["company_name"], "city": g["city_name"],
            "risk": g["risk_score"], "last_inspection": g["last_inspection_date"],
            "reasons": [r["code"] for r in g["risk_reasons"]],
        } for g in cov["gaps"]],
    }


async def list_off_site_inspections(db, **kwargs) -> dict:
    """M3: inspections farther than FIELD_OFFSITE_DISTANCE_M from the
    company's recorded position, in the caller's scope (read only: the
    review itself stays a human action with a justification)."""
    from app.modules.inspections.services.field_evidence_service import FieldEvidenceService

    ctx = await _ctx(db, kwargs)
    reviewed = bool(kwargs.get("reviewed", False))
    items = await FieldEvidenceService.off_site_list(
        db, ctx, reviewed=reviewed, limit=_limit(kwargs.get("limit"), 20),
    )
    return {
        "reviewed": reviewed,
        "count": len(items),
        "items": [{
            "inspection_id": str(i["id"]), "date": str(i["inspection_date"]),
            "company": i["company_name"], "agent": i["agent_name"], "site": i["site_name"],
            "distance_m": float(i["distance_m"]) if i["distance_m"] is not None else None,
            "gps_accuracy_m": float(i["gps_accuracy"]) if i["gps_accuracy"] is not None else None,
            "status": i["status"], "review_note": i["off_site_review_note"],
        } for i in items],
    }


def _date(value: Any, default: date) -> date:
    if value:
        try:
            return date.fromisoformat(str(value)[:10])
        except ValueError:
            pass
    return default


async def field_stats(db, **kwargs) -> dict:
    """M6: field control figures of the caller's scope over a period (read
    only) — same service as the Missions > Statistics tab."""
    from datetime import timedelta
    from app.modules.inspections.services.mission_stats_service import MissionStatsService

    ctx = await _ctx(db, kwargs)
    d_to = _date(kwargs.get("date_to"), date.today())
    d_from = _date(kwargs.get("date_from"), d_to - timedelta(days=29))
    try:
        data = await MissionStatsService.period_stats(
            db, ctx, d_from, d_to, page=1, page_size=_limit(kwargs.get("limit"), 10),
        )
    except ValueError as e:
        raise ScopeDenied(str(e))
    cov = data.get("coverage") or {}
    return {
        "period": data["period"],
        "summary": data["summary"],
        "kpis": data["kpis"],
        "missions": data["missions"],
        "targets": data["targets"],
        "field_cash": data["field_cash"],
        "coverage_rate": cov.get("coverage_rate"),
        "coverage_days": cov.get("coverage_days"),
        "agents": [{
            "agent": a.get("agent_name"), "inspections": a.get("inspections"),
            "visited": a["targets"]["visited"], "due": a["targets"]["due"],
            "off_site": a.get("off_site"), "photo_missing": a.get("photo_required", 0) - a.get("photo_ok", 0),
        } for a in data["agents"]],
        "sites": [{"site": x.get("site_name"), "inspections": x.get("inspections"),
                   "off_site": x.get("off_site")} for x in data["sites"][:20]],
    }


PLANNING_FUNCTION_MAP = {
    "explain_plan": explain_plan,
    "propose_plan": propose_plan,
    "adjust_targets": adjust_targets,
    "coverage_gaps": coverage_gaps,
    "list_off_site_inspections": list_off_site_inspections,
    "field_stats": field_stats,
}

PLANNING_FUNC_DECLS: list = []
if _VERTEX:
    PLANNING_FUNC_DECLS = [
        FunctionDeclaration(name="explain_plan", description="Propuesta de plan semanal de controles de la sede: empresas por agente y día, puntuación de riesgo y motivos", parameters={"type": "object", "properties": {"week_start": {"type": "string", "description": "Cualquier día de la semana (AAAA-MM-DD), por defecto la semana próxima"}, "limit": {"type": "integer"}}}),
        FunctionDeclaration(name="propose_plan", description="Genera o regenera el BORRADOR del plan semanal (nunca lo aprueba)", parameters={"type": "object", "properties": {"week_start": {"type": "string"}, "regenerate": {"type": "boolean"}}}),
        FunctionDeclaration(name="adjust_targets", description="Ajusta una empresa del borrador: retirar/restaurar, cambiar de agente o de día", parameters={"type": "object", "properties": {"draft_id": {"type": "string"}, "item_id": {"type": "string"}, "agent_id": {"type": "string"}, "day": {"type": "string", "description": "AAAA-MM-DD"}, "removed": {"type": "boolean"}}, "required": ["draft_id", "item_id"]}),
        FunctionDeclaration(name="coverage_gaps", description="Cobertura de control de la sede (licencias controladas en la ventana de cobertura) y empresas de mayor riesgo sin control", parameters={"type": "object", "properties": {"limit": {"type": "integer"}}}),
        FunctionDeclaration(name="list_off_site_inspections", description="Inspecciones realizadas lejos de la posición registrada de la empresa (fuera de sitio), por revisar o revisadas", parameters={"type": "object", "properties": {"reviewed": {"type": "boolean"}, "limit": {"type": "integer"}}}),
        FunctionDeclaration(name="field_stats", description="Estadísticas de control de campo del periodo: empresas previstas vs visitadas, resultados, fuera de sitio, cobertura de fotos, MED saldadas, precintos, caja de campo y cobertura anual, por agente y por sede", parameters={"type": "object", "properties": {"date_from": {"type": "string", "description": "AAAA-MM-DD (por defecto hace 30 días)"}, "date_to": {"type": "string", "description": "AAAA-MM-DD (por defecto hoy)"}, "limit": {"type": "integer"}}}),
    ]

PLANNING_PROMPT_FRAGMENT = """
HERRAMIENTAS DE PLANIFICACION DE CONTROLES (plan semanal de su sede):
| Funcion | Descripcion |
|---|---|
| explain_plan | Borrador o plan aprobado de la semana: quien controla que empresa, cuando y por que |
| propose_plan | Genera/regenera el BORRADOR (nunca aprueba) |
| adjust_targets | Retira, restaura o mueve una empresa del borrador |
| coverage_gaps | Cobertura anual y empresas de mayor riesgo sin control |
| list_off_site_inspections | Inspecciones fuera de sitio (distancia > umbral); la revisión la hace el supervisor con motivo |
| field_stats | Estadísticas del periodo: plan vs realizado, fuera de sitio, fotos, MED, precintos, caja de campo, cobertura |
La aprobacion del plan la hace siempre el supervisor en la pantalla Misiones > Plan semanal.
Motivos de riesgo: OVERDUE_DEBT, UNPAID_DEBT, PLAN_DEFAULTED, INSTALMENT_OVERDUE, MED_EXPIRED,
MED_OPEN, SEAL_HISTORY, NEVER_INSPECTED, COVERAGE_DUE, COVERAGE_SOON, RECENTLY_INSPECTED,
LICENCE_PAID, CARRIED_OVER (no visitada la semana anterior).
"""
