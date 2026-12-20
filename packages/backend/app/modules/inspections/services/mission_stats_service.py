"""Phase M6 — field control statistics and mission reports.

One place for the figures shown on the Missions > Statistics tab, the mission
detail, the mission report PDF and the supervisor assistant, so the four
always agree.

Scope: the caller's entity and — for a site-bound caller — the caller's site
only (field_scope.location_filter: asking for another site is refused, never
silently widened). A main-office supervisor of a national entity may filter
one site or see every site of the entity.

Every figure is computed with set-based SQL on indexed columns (entity_id,
entity_location_id, inspection_date / mission_date, mission_id): no per-row
query, paginated per-agent breakdown, capped per-site breakdown — sized for
100+ supervisors refreshing at the same time.

Consistency rule (tested): the per-agent and per-site rows use exactly the
same filter as the summary, so their totals add up to the summary.
"""

import json
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple
from uuid import UUID

from app.modules.inspections.services.field_scope import (
    FieldError,
    FieldScopeError,
    ensure_in_scope,
    location_filter,
)

MAX_PERIOD_DAYS = 366
MAX_SITES = 200
TARGET_STATUSES = ("planned", "visited", "missed", "replanned")  # mission_targets CHECK
DEFAULT_PHOTO_TRIGGERS = ("non_conforme", "mise_en_demeure", "seal")


# ------------------------------------------------------------------ helpers

def ratio(num: Any, den: Any) -> float:
    """num / den rounded to 4 decimals; 0.0 when the denominator is empty."""
    try:
        n, d = float(num or 0), float(den or 0)
    except (TypeError, ValueError):
        return 0.0
    return round(n / d, 4) if d > 0 else 0.0


def validate_period(date_from: date, date_to: date) -> None:
    if date_from > date_to or (date_to - date_from).days > MAX_PERIOD_DAYS:
        raise FieldError("STATS_PERIOD_INVALID", extra={"max_days": MAX_PERIOD_DAYS})


def target_summary(counts: Dict[str, int]) -> Dict[str, Any]:
    """Planned-vs-done figures of a set of mission targets.

    A `replanned` target was not visited (carried to a later week): it counts
    as missed for the mission that planned it. Unknown statuses are ignored.
    """
    c = {s: int(counts.get(s, 0) or 0) for s in TARGET_STATUSES}
    due = sum(c.values())
    return {
        "total": due,
        "due": due,
        "visited": c["visited"],
        "missed": c["missed"] + c["replanned"],
        "pending": c["planned"],
        "completion_rate": ratio(c["visited"], due),
    }


def derive_kpis(insp: Dict[str, Any]) -> Dict[str, float]:
    """Rates derived from one inspection aggregate row."""
    return {
        "off_site_rate": ratio(insp.get("off_site"), insp.get("inspections")),
        "evidence_coverage": (
            ratio(insp.get("photo_ok"), insp.get("photo_required"))
            if insp.get("photo_required") else 1.0
        ),
        "med_conversion_rate": ratio(insp.get("med_settled"), insp.get("med_issued")),
        "seal_rate": ratio(insp.get("seals_applied"), insp.get("inspections")),
        "non_conformity_rate": ratio(insp.get("non_conforme"), insp.get("inspections")),
    }


def _num(v: Any) -> Any:
    """asyncpg Decimal → float/int for JSON."""
    if v is None:
        return 0
    if isinstance(v, int):
        return v
    try:
        f = float(v)
    except (TypeError, ValueError):
        return v
    return int(f) if f.is_integer() else round(f, 2)


def _clean(row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    return {k: (_num(v) if not isinstance(v, (str, UUID, date, datetime, bool)) else v)
            for k, v in (row or {}).items()}


async def photo_triggers(conn) -> List[str]:
    """FIELD_PHOTO_REQUIRED_RESULTS (M3) — the outcomes that need a photo."""
    raw = await conn.fetchval(
        "SELECT rule_value FROM system_rules WHERE rule_code = 'FIELD_PHOTO_REQUIRED_RESULTS' "
        "AND is_active = true")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    if isinstance(raw, list) and all(isinstance(x, str) for x in raw):
        return list(raw)
    return list(DEFAULT_PHOTO_TRIGGERS)


# One aggregate over field_inspections, shared by every breakdown. `{where}`
# is built by the caller from bound parameters only ($1..$n), `{group}` adds
# the breakdown key. $T is the photo-trigger array parameter.
_INSPECTION_AGG = """
    COUNT(*)::int AS inspections,
    COUNT(*) FILTER (WHERE fi.result = 'conforme')::int AS conforme,
    COUNT(*) FILTER (WHERE fi.result = 'non_conforme')::int AS non_conforme,
    COUNT(*) FILTER (WHERE fi.status = 'in_progress')::int AS in_progress,
    COUNT(*) FILTER (WHERE fi.mise_en_demeure_issued)::int AS med_issued,
    COUNT(*) FILTER (WHERE fi.mise_en_demeure_issued
                     AND fi.med_settled_at IS NOT NULL)::int AS med_settled,
    COUNT(*) FILTER (WHERE fi.seal_proposed_at IS NOT NULL)::int AS seals_proposed,
    COUNT(*) FILTER (WHERE fi.seal_applied)::int AS seals_applied,
    COUNT(*) FILTER (WHERE fi.off_site)::int AS off_site,
    COUNT(*) FILTER (WHERE fi.off_site AND fi.off_site_reviewed_at IS NULL)::int
        AS off_site_unreviewed,
    COUNT(*) FILTER (WHERE {trigger})::int AS photo_required,
    COUNT(*) FILTER (WHERE ({trigger}) AND EXISTS (
        SELECT 1 FROM field_inspection_evidence ev
        WHERE ev.inspection_id = fi.id AND ev.kind = 'photo' AND ev.deleted_at IS NULL
    ))::int AS photo_ok,
    COUNT(*) FILTER (WHERE fi.payment_collected)::int AS collections,
    COALESCE(SUM(fi.payment_amount) FILTER (WHERE fi.payment_collected), 0) AS collected_amount
"""


def _trigger_sql(param: str) -> str:
    return (f"(fi.result = ANY({param}) "
            f"OR (fi.mise_en_demeure_issued AND 'mise_en_demeure' = ANY({param})) "
            f"OR (fi.seal_proposed_at IS NOT NULL AND 'seal' = ANY({param})))")


def inspection_agg_sql(trigger_param: str) -> str:
    return _INSPECTION_AGG.format(trigger=_trigger_sql(trigger_param))


class MissionStatsService:
    """Read-only statistics (no write, no notification)."""

    # ------------------------------------------------------------ scope
    @staticmethod
    def require_supervisor(ctx: Dict) -> None:
        if not ctx.get("is_supervisor"):
            raise FieldScopeError("SUPERVISOR_ONLY")

    # ------------------------------------------------------------ period
    @staticmethod
    async def period_stats(conn, ctx: Dict, date_from: date, date_to: date, *,
                           location_id: Optional[UUID] = None,
                           page: int = 1, page_size: int = 50,
                           with_coverage: bool = True) -> Dict[str, Any]:
        """KPIs of the caller's scope over [date_from, date_to]."""
        MissionStatsService.require_supervisor(ctx)
        validate_period(date_from, date_to)
        loc = location_filter(ctx, location_id)
        page = max(1, int(page))
        page_size = max(1, min(int(page_size), 100))
        triggers = await photo_triggers(conn)
        entity_id = ctx["entity_id"]

        base = [entity_id, date_from, date_to, loc, triggers]
        fi_where = """fi.entity_id = $1 AND fi.inspection_date BETWEEN $2 AND $3
                      AND fi.status <> 'cancelled'
                      AND ($4::uuid IS NULL OR fi.entity_location_id = $4)"""
        agg = inspection_agg_sql("$5::text[]")

        summary = _clean(dict(await conn.fetchrow(
            f"SELECT {agg} FROM field_inspections fi WHERE {fi_where}", *base) or {}))

        missions = await conn.fetchrow("""
            WITH m AS (
                SELECT id, status FROM field_missions
                WHERE entity_id = $1 AND mission_date BETWEEN $2 AND $3
                  AND ($4::uuid IS NULL OR entity_location_id = $4)
            ), t AS (
                SELECT mt.status, COUNT(*)::int AS n
                FROM mission_targets mt JOIN m ON m.id = mt.mission_id
                GROUP BY mt.status
            )
            SELECT (SELECT COUNT(*) FROM m)::int AS total,
                   (SELECT COUNT(*) FROM m WHERE status = 'completed')::int AS completed,
                   (SELECT COUNT(*) FROM m WHERE status = 'cancelled')::int AS cancelled,
                   (SELECT COUNT(*) FROM m WHERE status IN ('planned', 'in_progress'))::int AS open,
                   COALESCE((SELECT jsonb_object_agg(status, n) FROM t), '{}'::jsonb) AS targets
        """, entity_id, date_from, date_to, loc)
        targets = missions["targets"] if missions else {}
        if isinstance(targets, str):
            targets = json.loads(targets)

        cash = _clean(dict(await conn.fetchrow("""
            SELECT COUNT(*)::int AS sessions,
                   COALESCE(SUM(payments_count), 0)::int AS payments,
                   COALESCE(SUM(expected_cash), 0) AS expected_cash,
                   COALESCE(SUM(counted_cash) FILTER (WHERE status = 'booked'), 0) AS booked_cash,
                   COUNT(*) FILTER (WHERE status IN ('open', 'closed'))::int AS unremitted,
                   COUNT(*) FILTER (WHERE status = 'booked' AND variance <> 0)::int AS with_variance,
                   ROUND(AVG(EXTRACT(EPOCH FROM (counted_at - closed_at)) / 3600)
                         FILTER (WHERE counted_at IS NOT NULL AND closed_at IS NOT NULL)::numeric, 1)
                       AS avg_remittance_hours,
                   ROUND(MAX(EXTRACT(EPOCH FROM (counted_at - closed_at)) / 3600)
                         FILTER (WHERE counted_at IS NOT NULL AND closed_at IS NOT NULL)::numeric, 1)
                       AS max_remittance_hours
            FROM cash_sessions cs
            WHERE cs.kind = 'field' AND NOT cs.is_historical
              AND cs.entity_code = $1
              AND cs.business_date BETWEEN $2 AND $3
              AND ($4::uuid IS NULL OR cs.treasury_location_id = $4)
        """, ctx.get("entity_code"), date_from, date_to, loc) or {}))

        agents, agents_total = await MissionStatsService._agent_rows(
            conn, base, fi_where, agg, page, page_size)
        sites = [] if loc is not None else await MissionStatsService._site_rows(
            conn, base, fi_where, agg)

        coverage = None
        if with_coverage:
            coverage = await MissionStatsService._coverage(conn, ctx, loc)

        return {
            "period": {"date_from": date_from.isoformat(), "date_to": date_to.isoformat()},
            "entity_location_id": str(loc) if loc else None,
            "summary": summary,
            "kpis": derive_kpis(summary),
            "missions": {
                "total": missions["total"] if missions else 0,
                "completed": missions["completed"] if missions else 0,
                "cancelled": missions["cancelled"] if missions else 0,
                "open": missions["open"] if missions else 0,
            },
            "targets": target_summary(targets or {}),
            "field_cash": cash,
            "coverage": coverage,
            "agents": agents,
            "agents_total": agents_total,
            "page": page,
            "page_size": page_size,
            "sites": sites,
        }

    @staticmethod
    async def _agent_rows(conn, base: Sequence[Any], fi_where: str, agg: str,
                          page: int, page_size: int) -> Tuple[List[Dict], int]:
        total = await conn.fetchval(
            f"SELECT COUNT(DISTINCT fi.agent_id) FROM field_inspections fi WHERE {fi_where}",
            *base[:4])
        rows = await conn.fetch(f"""
            SELECT fi.agent_id, u.full_name AS agent_name, {agg}
            FROM field_inspections fi
            JOIN users u ON u.id = fi.agent_id
            WHERE {fi_where}
            GROUP BY fi.agent_id, u.full_name
            ORDER BY inspections DESC, u.full_name
            LIMIT $6 OFFSET $7
        """, *base, page_size, (page - 1) * page_size)
        items = [_clean(dict(r)) for r in rows]
        if not items:
            return [], int(total or 0)
        # Targets of the page's agents only (one query, no N+1).
        trows = await conn.fetch("""
            SELECT mt.agent_id, mt.status, COUNT(*)::int AS n
            FROM mission_targets mt
            JOIN field_missions fm ON fm.id = mt.mission_id
            WHERE fm.entity_id = $1 AND fm.mission_date BETWEEN $2 AND $3
              AND ($4::uuid IS NULL OR fm.entity_location_id = $4)
              AND mt.agent_id = ANY($5::uuid[])
            GROUP BY mt.agent_id, mt.status
        """, *base[:4], [i["agent_id"] for i in items])
        by_agent: Dict[str, Dict[str, int]] = {}
        for r in trows:
            by_agent.setdefault(str(r["agent_id"]), {})[r["status"]] = r["n"]
        for i in items:
            i["targets"] = target_summary(by_agent.get(str(i["agent_id"]), {}))
            i["kpis"] = derive_kpis(i)
            i["agent_id"] = str(i["agent_id"])
        return items, int(total or 0)

    @staticmethod
    async def _site_rows(conn, base: Sequence[Any], fi_where: str, agg: str) -> List[Dict]:
        rows = await conn.fetch(f"""
            SELECT fi.entity_location_id, el.location_name AS site_name, {agg}
            FROM field_inspections fi
            LEFT JOIN entity_locations el ON el.id = fi.entity_location_id
            WHERE {fi_where}
            GROUP BY fi.entity_location_id, el.location_name
            ORDER BY inspections DESC
            LIMIT {MAX_SITES}
        """, *base)
        out = []
        for r in rows:
            d = _clean(dict(r))
            d["entity_location_id"] = str(d["entity_location_id"]) if d.get("entity_location_id") else None
            d["kpis"] = derive_kpis(d)
            out.append(d)
        return out

    @staticmethod
    async def _coverage(conn, ctx: Dict, loc: Optional[UUID]) -> Optional[Dict[str, Any]]:
        """Licence coverage of one site (M7 rule FIELD_COVERAGE_DAYS)."""
        from app.modules.inspections.services.field_planning_service import FieldPlanningService
        try:
            cov = await FieldPlanningService.coverage(conn, ctx, loc, limit=1)
        except FieldError:
            return None  # caller without a site (e.g. profile not attached)
        cov.pop("gaps", None)
        cov.pop("by_city", None)
        return cov

    # ------------------------------------------------------------ mission
    @staticmethod
    async def scoped_mission(conn, ctx: Dict, mission_id: UUID) -> Dict[str, Any]:
        row = await conn.fetchrow("""
            SELECT fm.id, fm.entity_id, fm.entity_location_id, fm.mission_date, fm.status,
                   fm.title, el.location_name
            FROM field_missions fm
            LEFT JOIN entity_locations el ON el.id = fm.entity_location_id
            WHERE fm.id = $1
        """, mission_id)
        if not row:
            raise FieldError("MISSION_NOT_FOUND")
        ensure_in_scope(ctx, row["entity_id"], row["entity_location_id"])
        return dict(row)

    @staticmethod
    async def mission_stats(conn, ctx: Dict, mission_id: UUID) -> Dict[str, Any]:
        """Figures of one mission for the supervisor (scope checked)."""
        MissionStatsService.require_supervisor(ctx)
        mission = await MissionStatsService.scoped_mission(conn, ctx, mission_id)
        return await MissionStatsService.mission_figures(conn, mission)

    @staticmethod
    async def mission_figures(conn, mission: Dict[str, Any]) -> Dict[str, Any]:
        """Figures of one mission — NO scope check: callers (scoped route,
        mission report PDF behind a scoped route, public verification
        summary) must have checked access first."""
        mission_id = mission["id"]
        triggers = await photo_triggers(conn)
        agg = inspection_agg_sql("$2::text[]")
        where = "fi.mission_id = $1 AND fi.status <> 'cancelled'"

        summary = _clean(dict(await conn.fetchrow(
            f"SELECT {agg} FROM field_inspections fi WHERE {where}", mission_id, triggers) or {}))

        trows = await conn.fetch("""
            SELECT agent_id, status, COUNT(*)::int AS n
            FROM mission_targets WHERE mission_id = $1
            GROUP BY agent_id, status
        """, mission_id)
        all_targets: Dict[str, int] = {}
        by_agent_t: Dict[str, Dict[str, int]] = {}
        for r in trows:
            all_targets[r["status"]] = all_targets.get(r["status"], 0) + r["n"]
            if r["agent_id"] is not None:
                by_agent_t.setdefault(str(r["agent_id"]), {})[r["status"]] = r["n"]

        arows = await conn.fetch(f"""
            SELECT fma.agent_id, u.full_name AS agent_name, fma.status AS agent_status,
                   fma.target_inspections, agg.*
            FROM field_mission_agents fma
            JOIN users u ON u.id = fma.agent_id
            LEFT JOIN LATERAL (
                SELECT {agg} FROM field_inspections fi
                WHERE {where} AND fi.agent_id = fma.agent_id
            ) agg ON true
            WHERE fma.mission_id = $1
            ORDER BY u.full_name
        """, mission_id, triggers)
        agents = []
        for r in arows:
            d = _clean(dict(r))
            d["agent_id"] = str(d["agent_id"])
            d["targets"] = target_summary(by_agent_t.get(d["agent_id"], {}))
            d["kpis"] = derive_kpis(d)
            agents.append(d)

        cash = _clean(dict(await conn.fetchrow("""
            SELECT COUNT(*)::int AS sessions,
                   COALESCE(SUM(payments_count), 0)::int AS payments,
                   COALESCE(SUM(expected_cash), 0) AS expected_cash,
                   COALESCE(SUM(counted_cash) FILTER (WHERE status = 'booked'), 0) AS booked_cash,
                   COUNT(*) FILTER (WHERE status IN ('open', 'closed'))::int AS unremitted
            FROM cash_sessions WHERE mission_id = $1 AND kind = 'field' AND NOT is_historical
        """, mission_id) or {}))

        return {
            "mission_id": str(mission_id),
            "mission_date": mission["mission_date"].isoformat()
            if hasattr(mission.get("mission_date"), "isoformat") else mission.get("mission_date"),
            "status": mission.get("status"),
            "site_name": mission.get("location_name"),
            "summary": summary,
            "kpis": derive_kpis(summary),
            "targets": target_summary(all_targets),
            "agents": agents,
            "field_cash": cash,
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }

    @staticmethod
    def public_summary(figures: Dict[str, Any]) -> Dict[str, Any]:
        """What the public QR verification page may show for a mission
        report: aggregated counts only — no agent, company or amount."""
        s = figures.get("summary") or {}
        return {
            "site": figures.get("site_name"),
            "inspections": s.get("inspections", 0),
            "conforme": s.get("conforme", 0),
            "non_conforme": s.get("non_conforme", 0),
        }
