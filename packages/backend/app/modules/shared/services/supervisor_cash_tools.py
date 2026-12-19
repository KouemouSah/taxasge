"""
Cash module tool group for the LLM supervisor / treasury analysts (phase E5).

Read-only business tools on the cash sessions of the caller's scope: the
server-injected `_scope` (AnalystScope, fail closed) restricts every query to
`cash_sessions.entity_code` ∈ scope entities and, for a satellite-site
caller, `cash_sessions.treasury_location_id` = their site. The figures come
from CashStatsService, the same code as GET /treasury/cash/stats, so the
assistant and the dashboard never disagree.

Enabled for:
  * the treasury analyst (always — the Treasury collects at its counters);
  * supervisors whose entity collects cash itself (group "collection", L1)
    or runs field missions (group "inspection": field cash of inspectors).
"""

from datetime import date, timedelta
from typing import Any, Dict

from app.modules.payments.services.cash_session_service import CashSessionService
from app.modules.payments.services.cash_stats_service import (
    CashStatsService,
    analyst_scope,
)
from app.modules.shared.services.analyst_scope import scope_of

try:
    from vertexai.generative_models import FunctionDeclaration
    _VERTEX = True
except ImportError:
    _VERTEX = False


def _days(value: Any, default: int = 30) -> int:
    try:
        return max(1, min(366, int(value)))
    except (TypeError, ValueError):
        return default


def _limit(value: Any, default: int = 10) -> int:
    try:
        return max(1, min(50, int(value)))
    except (TypeError, ValueError):
        return default


def _period(kwargs: Dict[str, Any]):
    days = _days(kwargs.get("days"))
    to = date.today()
    return to - timedelta(days=days - 1), to


async def get_cash_overview(db, **kwargs) -> dict:
    """Totals of the period + live risk, per site and per beneficiary."""
    scope = scope_of(kwargs)
    d_from, d_to = _period(kwargs)
    s = await CashStatsService.stats(
        db, scope_fn=analyst_scope(scope), date_from=d_from, date_to=d_to,
    )
    return {
        "period": s["period"],
        "totals": s["totals"],
        "by_site": s["by_site"][:10],
        "by_beneficiary": s["by_beneficiary"][:10],
    }


async def get_unremitted_cash_by_agent(db, **kwargs) -> dict:
    """Agents holding cash not yet remitted, oldest first."""
    scope = scope_of(kwargs)
    d_from, d_to = _period({"days": 1})
    cfg = await CashSessionService.settings(db)
    rows, blocked = await CashStatsService._agents(
        db, cfg, analyst_scope(scope), d_from, d_to, limit=200,
    )
    holders = [r for r in rows if r["cash_unremitted"] > 0][:_limit(kwargs.get("limit"))]
    block = await CashStatsService.compact(db, scope_fn=analyst_scope(scope), days=1)
    return {
        "agents": holders,
        "total_unremitted": block["cash_unremitted"],
        "blocked_agents": blocked,
        "block_after_hours": cfg["max_hours"],
    }


async def get_cash_variances(db, **kwargs) -> dict:
    """Sessions with a variance (booked with variance or in discrepancy)."""
    scope = scope_of(kwargs)
    d_from, d_to = _period(kwargs)
    params = [d_from, d_to]
    flt = analyst_scope(scope)(params)
    params.append(_limit(kwargs.get("limit"), 20))
    rows = await db.fetch(f"""
        SELECT cs.session_number, cs.kind, cs.status, cs.business_date,
               COALESCE(el.location_name, cs.entity_code) AS site,
               u.full_name AS agent, cs.variance, cs.variance_cash, cs.variance_check,
               cs.resolution_justification IS NOT NULL AS justified
        FROM cash_sessions cs
        JOIN users u ON u.id = cs.agent_id
        LEFT JOIN entity_locations el ON el.id = cs.treasury_location_id
        WHERE NOT cs.is_historical
          AND cs.status IN ('booked', 'discrepancy')
          AND COALESCE(cs.variance, 0) <> 0
          AND cs.business_date BETWEEN $1 AND $2 {flt}
        ORDER BY (cs.status = 'discrepancy') DESC, ABS(cs.variance) DESC
        LIMIT ${len(params)}
    """, *params)
    out = []
    for r in rows:
        out.append({
            "session_number": r["session_number"], "kind": r["kind"],
            "status": r["status"], "date": r["business_date"].isoformat(),
            "site": r["site"], "agent": r["agent"],
            "variance": float(r["variance"] or 0),
            "variance_cash": float(r["variance_cash"] or 0),
            "variance_check": float(r["variance_check"] or 0),
            "justified": bool(r["justified"]),
        })
    return {
        "period": {"from": d_from.isoformat(), "to": d_to.isoformat()},
        "sessions": out,
        "open_discrepancies": sum(1 for r in out if r["status"] == "discrepancy"),
    }


async def get_blocked_agents(db, **kwargs) -> dict:
    """Agents currently refused cash (late remittance or ceiling), no lift."""
    scope = scope_of(kwargs)
    d_from, d_to = _period({"days": 1})
    cfg = await CashSessionService.settings(db)
    rows, blocked = await CashStatsService._agents(
        db, cfg, analyst_scope(scope), d_from, d_to, limit=50, blocked_only=True,
    )
    return {"blocked_agents": blocked, "agents": rows,
            "block_after_hours": cfg["max_hours"],
            "ceiling_xaf": cfg["max_held"] or None}


CASH_FUNCTION_MAP = {
    "get_cash_overview": get_cash_overview,
    "get_unremitted_cash_by_agent": get_unremitted_cash_by_agent,
    "get_cash_variances": get_cash_variances,
    "get_blocked_agents": get_blocked_agents,
}

CASH_FUNC_DECLS: list = []
if _VERTEX:
    CASH_FUNC_DECLS = [
        FunctionDeclaration(name="get_cash_overview", description="Resumen de caja (arqueos): efectivo sin remitir, remitido por contar, contabilizado, diferencias, tasa de cajas sin diferencia, retraso medio de remesa, por sede y por entidad beneficiaria", parameters={"type": "object", "properties": {"days": {"type": "integer", "description": "Periodo en dias (default 30)"}}}),
        FunctionDeclaration(name="get_unremitted_cash_by_agent", description="Agentes/inspectores con efectivo sin entregar al supervisor, ordenados por antiguedad, con estado de bloqueo", parameters={"type": "object", "properties": {"limit": {"type": "integer", "description": "Maximo de agentes (default 10)"}}}),
        FunctionDeclaration(name="get_cash_variances", description="Cajas con diferencia (contabilizadas con diferencia o en discrepancia sin resolver)", parameters={"type": "object", "properties": {"days": {"type": "integer", "description": "Periodo en dias (default 30)"}, "limit": {"type": "integer", "description": "Maximo de cajas (default 20)"}}}),
        FunctionDeclaration(name="get_blocked_agents", description="Agentes bloqueados para cobrar en efectivo (remesa atrasada o tope de efectivo) sin desbloqueo vigente", parameters={"type": "object", "properties": {}}),
    ]

CASH_PROMPT_FRAGMENT = """
HERRAMIENTAS DE CAJA Y ARQUEO (sesiones de caja de ventanilla y de terreno):
| Funcion | Descripcion |
|---|---|
| get_cash_overview | Efectivo sin remitir, por contar, contabilizado, diferencias, por sede y beneficiario |
| get_unremitted_cash_by_agent | Quien tiene efectivo sin entregar y desde cuando |
| get_cash_variances | Cajas con diferencia de arqueo |
| get_blocked_agents | Agentes bloqueados para cobrar en efectivo |
Los importes son exactos: citalos sin redondear. "Sin remitir" = cajas abiertas o cerradas no entregadas.
"""
