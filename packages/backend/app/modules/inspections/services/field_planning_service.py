"""Field control planning (phase M7).

Weekly plan PROPOSAL per site, built from an explained risk score of every
licence in the site's jurisdiction, then edited and approved by the
supervisor. Nothing is ever approved automatically (decision 2026-12-19):
the weekly job only prepares drafts and notifies.

Scope (field_scope.py, decision 2026-12-18):
- a plan belongs to one site of one entity;
- municipal entities (AYUNTAMIENTO, CAMARA_COMERCIO) plan the licences of
  their site's city only;
- national entities plan the licences of the site's city, and the main
  office also covers the cities where the entity has no other active site;
- only the obligations whose beneficiary is the planning entity weigh in
  the score (national entities never judge another entity's debt).

Concurrency (100+ agents, several supervisors): draft generation and
approval take a transaction advisory lock per site and week; approval also
locks the draft row, so two approvals of the same draft → one wins, the
other gets PLAN_NOT_DRAFT (409). Missions + agents + targets are created in
the approval transaction; notifications are published after commit by the
caller (returned in ``_notify``).
"""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple
from uuid import UUID

from app.modules.inspections.services.field_planning_logic import (
    allocate,
    build_slots,
    next_week_start,
    plan_days,
    risk_level,
    score_licence,
    select_targets,
    week_start as monday_of,
)
from app.modules.inspections.services.field_scope import (
    CITY_SCOPED_ENTITIES,
    FIELD_ERROR_MESSAGES,
    FieldConflictError,
    FieldError,
    FieldScopeError,
    ensure_in_scope,
    location_filter,
)

logger = logging.getLogger(__name__)

# Planning error messages (es, fr, en) — registered in the shared catalogue
# so routes answer with the same coded, translated payload.
FIELD_ERROR_MESSAGES.update({
    "PLAN_NOT_FOUND": (
        "Plan no encontrado.", "Plan introuvable.", "Plan not found.",
    ),
    "PLAN_NOT_DRAFT": (
        "El plan ya fue aprobado o descartado.",
        "Le plan a déjà été approuvé ou écarté.",
        "The plan was already approved or discarded.",
    ),
    "PLAN_ALREADY_APPROVED": (
        "El plan de esta semana ya fue aprobado para esta sede.",
        "Le plan de cette semaine est déjà approuvé pour ce site.",
        "This week's plan is already approved for this site.",
    ),
    "PLAN_WEEK_PAST": (
        "No se puede planificar una semana pasada.",
        "Impossible de planifier une semaine passée.",
        "A past week cannot be planned.",
    ),
    "PLAN_ITEMS_UNASSIGNED": (
        "Algunas empresas del plan no tienen agente o día: asígnelas o retírelas.",
        "Certaines entreprises du plan n'ont pas d'agent ou de jour : affectez-les ou retirez-les.",
        "Some companies of the plan have no agent or day: assign or remove them.",
    ),
    "PLAN_DATE_PAST": (
        "Hay empresas planificadas en un día ya pasado: muévalas.",
        "Des entreprises sont planifiées un jour déjà passé : déplacez-les.",
        "Some companies are planned on a past day: move them.",
    ),
    "PLAN_EMPTY": (
        "El plan no contiene ninguna empresa.",
        "Le plan ne contient aucune entreprise.",
        "The plan contains no company.",
    ),
    "PLAN_DAY_OUTSIDE_WEEK": (
        "El día debe estar dentro de la semana del plan.",
        "Le jour doit être dans la semaine du plan.",
        "The day must be within the plan's week.",
    ),
    "AGENT_NOT_IN_SITE": (
        "El agente no pertenece a esta sede o no está activo.",
        "L'agent n'appartient pas à ce site ou n'est pas actif.",
        "The agent does not belong to this site or is not active.",
    ),
    "AGENT_UNAVAILABLE": (
        "El agente no está disponible ese día (ausencia, día no laborable u otra misión).",
        "L'agent n'est pas disponible ce jour-là (absence, jour non travaillé ou autre mission).",
        "The agent is not available that day (absence, non-working day or another mission).",
    ),
    "LICENCE_OUT_OF_PLAN_SCOPE": (
        "La licencia no pertenece a la jurisdicción de esta sede.",
        "La licence ne relève pas de la juridiction de ce site.",
        "The licence is outside this site's jurisdiction.",
    ),
    "ABSENCE_NOT_FOUND": (
        "Ausencia no encontrada.", "Absence introuvable.", "Absence not found.",
    ),
    "SUPERVISOR_REQUIRED": (
        "Acción reservada a los supervisores.",
        "Action réservée aux superviseurs.",
        "Action reserved to supervisors.",
    ),
})

DEFAULT_ENTITY_FEE = {"AYUNTAMIENTO": "municipal", "CAMARA_COMERCIO": "chamber"}
ABSENCE_REASONS = ("leave", "sick", "training", "mission", "other")


async def _rule_int(conn, code: str, default: int) -> int:
    raw = await conn.fetchval(
        "SELECT rule_value FROM system_rules WHERE rule_code = $1 AND is_active = true", code,
    )
    try:
        return max(int(json.loads(raw) if isinstance(raw, str) else raw), 0) if raw is not None else default
    except (TypeError, ValueError):
        return default


def _jsonb(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


class FieldPlanningService:
    """Risk scoring, weekly plan drafts, approval, targets, absences."""

    # ------------------------------------------------------------ context
    @staticmethod
    async def supervisor_ctx(conn, user_id: UUID) -> Dict:
        from app.modules.inspections.services.inspection_service import InspectionService
        ctx = await InspectionService.resolve_inspector_context(conn, user_id)
        if not ctx.get("is_supervisor"):
            raise FieldScopeError("SUPERVISOR_REQUIRED")
        return ctx

    @staticmethod
    async def site(conn, ctx: Dict, location_id: Optional[UUID] = None) -> Dict:
        """The planned site: the caller's own site, or (main-office supervisor
        of a national entity) another site of the same entity."""
        loc = location_filter(ctx, location_id) or ctx.get("entity_location_id")
        row = await conn.fetchrow("""
            SELECT el.id, el.entity_id, el.city_id, el.location_name,
                   COALESCE(el.is_main_office, false) AS is_main_office,
                   e.code AS entity_code
            FROM entity_locations el
            JOIN entities e ON e.id = el.entity_id
            WHERE el.id = $1
        """, loc)
        if not row:
            raise FieldError("OTHER_SITE")
        ensure_in_scope(ctx, row["entity_id"], row["id"])
        return dict(row)

    @staticmethod
    async def entity_fee_types(conn, entity_code: str) -> List[str]:
        """fee_types whose beneficiary (payment validator) is the entity."""
        try:
            rows = await conn.fetch("""
                SELECT DISTINCT validates_fee_type FROM v_obligation_routing
                WHERE routing_role = 'payment_validator' AND entity_code = $1
            """, entity_code)
            fees = [r["validates_fee_type"] for r in rows if r["validates_fee_type"]]
        except Exception:  # view missing in a test database
            fees = []
        return fees or [DEFAULT_ENTITY_FEE.get(entity_code, "tesoro")]

    @staticmethod
    async def _city_scope(conn, site: Dict) -> Tuple[Optional[UUID], List[UUID], bool]:
        """(site city, other sites' cities, main_office_wide).

        main_office_wide: national main office → licences of every city with
        no other active site of the entity (and licences without a city).
        """
        if site["entity_code"] in CITY_SCOPED_ENTITIES or not site["is_main_office"]:
            return site["city_id"], [], False
        rows = await conn.fetch("""
            SELECT DISTINCT city_id FROM entity_locations
            WHERE entity_id = $1 AND COALESCE(is_active, true) AND id <> $2
              AND city_id IS NOT NULL
        """, site["entity_id"], site["id"])
        others = [r["city_id"] for r in rows if r["city_id"] != site["city_id"]]
        return site["city_id"], others, True

    # ------------------------------------------------------------ risk
    @staticmethod
    async def licence_facts(conn, site: Dict, licence_ids: Optional[Sequence[UUID]] = None) -> List[Dict]:
        """Aggregated facts of every licence in the site's jurisdiction
        (current licence of each company), one set-based query."""
        fees = await FieldPlanningService.entity_fee_types(conn, site["entity_code"])
        city, others, wide = await FieldPlanningService._city_scope(conn, site)
        rows = await conn.fetch("""
            WITH lic AS (
                SELECT DISTINCT ON (cl.company_id)
                       cl.id AS license_id, cl.company_id, cl.status AS license_status,
                       cl.city_id, cl.zone_id, cl.fiscal_year,
                       COALESCE(c.trade_name, c.legal_name) AS company_name,
                       c.address, ci.name AS city_name, cz.zone_code
                FROM commercial_licenses cl
                JOIN companies c ON c.id = cl.company_id
                LEFT JOIN cities ci ON ci.id = cl.city_id
                LEFT JOIN commerce_zones cz ON cz.id = cl.zone_id
                WHERE cl.status <> 'closed'
                  AND c.archived_at IS NULL
                  AND COALESCE(c.is_active, true)
                  AND (
                        ($3::bool AND (cl.city_id IS NULL OR cl.city_id = $2
                                       OR NOT (cl.city_id = ANY($4::uuid[]))))
                     OR (NOT $3::bool AND cl.city_id = $2)
                  )
                  AND ($6::uuid[] IS NULL OR cl.id = ANY($6::uuid[]))
                ORDER BY cl.company_id, cl.fiscal_year DESC, cl.created_at DESC
            ),
            obl AS (
                SELECT lo.license_id,
                       COUNT(*) FILTER (WHERE lo.status = 'overdue' OR (lo.status = 'selected' AND po.overdue)) AS overdue_count,
                       COALESCE(SUM(GREATEST(COALESCE(lo.amount, 0) + COALESCE(lo.penalty_amount, 0) - COALESCE(lo.amount_paid, 0), 0))
                                FILTER (WHERE lo.status = 'overdue' OR (lo.status = 'selected' AND po.overdue)), 0)
                           AS overdue_amount,
                       COUNT(*) FILTER (WHERE lo.status = 'pending') AS pending_count
                FROM license_obligations lo
                JOIN lic ON lic.license_id = lo.license_id
                LEFT JOIN LATERAL (
                    SELECT EXISTS (
                        SELECT 1 FROM license_payment_plans p
                        JOIN license_payment_installments i ON i.plan_id = p.id
                        WHERE p.license_id = lo.license_id
                          AND p.status IN ('active', 'defaulted')
                          AND lo.id = ANY(p.obligation_ids)
                          AND i.status = 'overdue'
                    ) AS overdue
                ) po ON true
                WHERE lo.fee_type = ANY($5::text[])
                GROUP BY lo.license_id
            ),
            plans AS (
                SELECT p.license_id,
                       bool_or(p.status = 'defaulted') AS plan_defaulted,
                       bool_or(p.status = 'active' AND EXISTS (
                           SELECT 1 FROM license_payment_installments i
                           WHERE i.plan_id = p.id AND i.status = 'overdue')) AS instalment_overdue
                FROM license_payment_plans p
                JOIN lic ON lic.license_id = p.license_id
                WHERE p.status IN ('active', 'defaulted')
                  AND EXISTS (SELECT 1 FROM license_obligations lo2
                              WHERE lo2.id = ANY(p.obligation_ids) AND lo2.fee_type = ANY($5::text[]))
                GROUP BY p.license_id
            ),
            insp AS (
                SELECT fi.license_id,
                       MAX(fi.inspection_date) FILTER (WHERE fi.entity_id = $1) AS last_inspection_date,
                       bool_or(fi.entity_id = $1 AND fi.status = 'mise_en_demeure'
                               AND fi.med_settled_at IS NULL
                               AND fi.mise_en_demeure_deadline < NOW()) AS med_expired,
                       bool_or(fi.entity_id = $1 AND fi.status = 'mise_en_demeure'
                               AND fi.med_settled_at IS NULL
                               AND fi.mise_en_demeure_deadline >= NOW()) AS med_open,
                       bool_or(fi.status = 'seal_approved'
                               AND fi.seal_approved_at > NOW() - INTERVAL '730 days') AS seal_recent
                FROM field_inspections fi
                JOIN lic ON lic.license_id = fi.license_id
                WHERE fi.status <> 'cancelled'
                GROUP BY fi.license_id
            )
            SELECT lic.*, COALESCE(obl.overdue_count, 0) AS overdue_count,
                   COALESCE(obl.overdue_amount, 0) AS overdue_amount,
                   COALESCE(obl.pending_count, 0) AS pending_count,
                   COALESCE(plans.plan_defaulted, false) AS plan_defaulted,
                   COALESCE(plans.instalment_overdue, false) AS instalment_overdue,
                   insp.last_inspection_date,
                   COALESCE(insp.med_expired, false) AS med_expired,
                   COALESCE(insp.med_open, false) AS med_open,
                   COALESCE(insp.seal_recent, false) AS seal_recent
            FROM lic
            LEFT JOIN obl ON obl.license_id = lic.license_id
            LEFT JOIN plans ON plans.license_id = lic.license_id
            LEFT JOIN insp ON insp.license_id = lic.license_id
        """, site["entity_id"], city, wide, others, fees,
            list(licence_ids) if licence_ids else None)
        return [dict(r) for r in rows]

    @staticmethod
    async def scored_licences(conn, site: Dict, today: Optional[date] = None,
                              licence_ids: Optional[Sequence[UUID]] = None) -> List[Dict]:
        today = today or date.today()
        coverage = await _rule_int(conn, "FIELD_COVERAGE_DAYS", 365)
        out = []
        for f in await FieldPlanningService.licence_facts(conn, site, licence_ids):
            score, reasons = score_licence(f, coverage, today)
            last = f.get("last_inspection_date")
            out.append({
                "license_id": str(f["license_id"]),
                "company_id": str(f["company_id"]),
                "company_name": f["company_name"],
                "address": f["address"],
                "city_name": f["city_name"],
                "zone_id": str(f["zone_id"]) if f["zone_id"] else None,
                "zone_code": f["zone_code"],
                "license_status": f["license_status"],
                "fiscal_year": f["fiscal_year"],
                "last_inspection_date": last.isoformat() if last else None,
                "days_since_last_inspection": (today - last).days if last else None,
                "overdue_amount": float(f["overdue_amount"] or 0),
                "risk_score": score,
                "risk_level": risk_level(score),
                "risk_reasons": reasons,
            })
        out.sort(key=lambda r: -r["risk_score"])
        return out

    @staticmethod
    async def coverage(conn, ctx: Dict, location_id: Optional[UUID] = None,
                       limit: int = 20) -> Dict:
        """Coverage of the site: licences controlled within the window."""
        site = await FieldPlanningService.site(conn, ctx, location_id)
        coverage_days = await _rule_int(conn, "FIELD_COVERAGE_DAYS", 365)
        scored = await FieldPlanningService.scored_licences(conn, site)
        total = len(scored)
        covered = sum(1 for s in scored if s["days_since_last_inspection"] is not None
                      and s["days_since_last_inspection"] < coverage_days)
        never = sum(1 for s in scored if s["days_since_last_inspection"] is None)
        by_city: Dict[str, Dict[str, int]] = {}
        for s in scored:
            c = by_city.setdefault(s["city_name"] or "-", {"total": 0, "covered": 0, "high_risk": 0})
            c["total"] += 1
            if s["days_since_last_inspection"] is not None and s["days_since_last_inspection"] < coverage_days:
                c["covered"] += 1
            if s["risk_level"] == "high":
                c["high_risk"] += 1
        return {
            "site": {"id": str(site["id"]), "name": site["location_name"], "entity_code": site["entity_code"]},
            "coverage_days": coverage_days,
            "licences_total": total,
            "licences_covered": covered,
            "licences_never_inspected": never,
            "coverage_rate": round(covered / total, 4) if total else 0.0,
            "high_risk": sum(1 for s in scored if s["risk_level"] == "high"),
            "by_city": [dict(city=k, **v) for k, v in sorted(by_city.items(), key=lambda kv: -kv[1]["total"])],
            "gaps": [s for s in scored if s["days_since_last_inspection"] is None
                     or s["days_since_last_inspection"] >= coverage_days][:max(1, min(limit, 200))],
        }

    # ------------------------------------------------------------ agents
    @staticmethod
    async def site_agents(conn, site: Dict, d_from: date, d_to: date,
                          exclude_plan_id: Optional[UUID] = None) -> List[Dict]:
        """Active field agents of the site with their absences and the days
        they are already on a mission (missions of the draft being approved
        excluded)."""
        rows = await conn.fetch("""
            SELECT ap.user_id AS agent_id, ap.id AS agent_profile_id,
                   u.full_name AS agent_name, ap.working_days,
                   COALESCE((
                       SELECT array_agg(DISTINCT d::date)
                       FROM agent_absences ab,
                            generate_series(GREATEST(ab.date_from, $3), LEAST(ab.date_to, $4),
                                            INTERVAL '1 day') d
                       WHERE ab.agent_id = ap.user_id AND ab.cancelled_at IS NULL
                         AND ab.date_from <= $4 AND ab.date_to >= $3
                   ), ARRAY[]::date[]) AS absent_days,
                   COALESCE((
                       SELECT array_agg(DISTINCT fm.mission_date)
                       FROM field_mission_agents fma
                       JOIN field_missions fm ON fm.id = fma.mission_id
                       WHERE fma.agent_id = ap.user_id
                         AND fm.mission_date BETWEEN $3 AND $4
                         AND fm.status IN ('planned', 'in_progress')
                         AND ($5::uuid IS NULL OR fm.plan_draft_id IS DISTINCT FROM $5)
                   ), ARRAY[]::date[]) AS busy_days
            FROM agent_profiles ap
            JOIN users u ON u.id = ap.user_id
            WHERE ap.entity_id = $1 AND ap.entity_location_id = $2
              AND ap.is_active = true AND COALESCE(ap.is_supervisor, false) = false
              AND u.status = 'active'
            ORDER BY u.full_name
        """, site["entity_id"], site["id"], d_from, d_to, exclude_plan_id)
        out = []
        for r in rows:
            out.append({
                "agent_id": str(r["agent_id"]),
                "agent_profile_id": str(r["agent_profile_id"]),
                "agent_name": r["agent_name"],
                "working_days": list(r["working_days"] or [1, 2, 3, 4, 5]),
                "absent_days": set(r["absent_days"] or []),
                "busy_days": set(r["busy_days"] or []),
            })
        return out

    # ------------------------------------------------------------ drafts
    @staticmethod
    async def _lock_site_week(conn, site_id, week: date) -> None:
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
            f"field_plan:{site_id}:{week.isoformat()}",
        )

    @staticmethod
    async def _carried_targets(conn, site: Dict) -> Dict[str, str]:
        """licence_id → missed target id (latest), still to replan."""
        rows = await conn.fetch("""
            SELECT DISTINCT ON (mt.license_id) mt.license_id, mt.id
            FROM mission_targets mt
            JOIN field_missions fm ON fm.id = mt.mission_id
            WHERE fm.entity_location_id = $1 AND mt.status = 'missed'
            ORDER BY mt.license_id, fm.mission_date DESC
        """, site["id"])
        return {str(r["license_id"]): str(r["id"]) for r in rows}

    @staticmethod
    async def _already_planned(conn, site: Dict, today: date) -> set:
        rows = await conn.fetch("""
            SELECT DISTINCT mt.license_id
            FROM mission_targets mt
            JOIN field_missions fm ON fm.id = mt.mission_id
            WHERE fm.entity_id = $1 AND mt.status = 'planned'
              AND fm.mission_date >= $2 AND fm.status IN ('planned', 'in_progress')
        """, site["entity_id"], today)
        return {str(r["license_id"]) for r in rows}

    @staticmethod
    async def generate_draft(conn, ctx: Dict, *, week: Optional[date] = None,
                             location_id: Optional[UUID] = None, regenerate: bool = False,
                             generated_by: str = "user", user_id: Optional[UUID] = None,
                             today: Optional[date] = None) -> Dict:
        """Build (or return) the proposal of a site and week.

        Existing draft: returned as is, unless regenerate (computed items are
        replaced; items the supervisor added by hand are kept). Approved plan:
        PLAN_ALREADY_APPROVED.
        """
        today = today or date.today()
        site = await FieldPlanningService.site(conn, ctx, location_id)
        week = monday_of(week) if week else next_week_start(today)
        if week + timedelta(days=6) < today:
            raise FieldError("PLAN_WEEK_PAST")

        async with conn.transaction():
            await FieldPlanningService._lock_site_week(conn, site["id"], week)
            draft = await conn.fetchrow("""
                SELECT * FROM field_plan_drafts
                WHERE entity_location_id = $1 AND week_start = $2
                  AND status IN ('draft', 'approved')
            """, site["id"], week)
            if draft and draft["status"] == "approved":
                raise FieldConflictError("PLAN_ALREADY_APPROVED")
            if draft and not regenerate:
                return await FieldPlanningService.get_draft(conn, ctx, draft["id"])

            if draft:
                draft_id = draft["id"]
                await conn.execute(
                    "DELETE FROM field_plan_draft_items WHERE draft_id = $1 AND NOT added_manually",
                    draft_id,
                )
            else:
                draft_id = await conn.fetchval("""
                    INSERT INTO field_plan_drafts (entity_id, entity_location_id, week_start,
                                                   generated_by, generated_by_user)
                    VALUES ($1, $2, $3, $4, $5) RETURNING id
                """, site["entity_id"], site["id"], week, generated_by, user_id)

            per_day = await _rule_int(conn, "FIELD_MISSION_DEFAULT_TARGET", 10) or 10
            max_agents = await _rule_int(conn, "FIELD_MISSION_MAX_AGENTS", 20) or 20
            days = plan_days(week, today)
            agents = await FieldPlanningService.site_agents(conn, site, week, week + timedelta(days=6))
            slots = build_slots(agents, days, per_day, max_agents)

            kept = {str(r["license_id"]) for r in await conn.fetch(
                "SELECT license_id FROM field_plan_draft_items WHERE draft_id = $1", draft_id)}
            carried = await FieldPlanningService._carried_targets(conn, site)
            planned = await FieldPlanningService._already_planned(conn, site, today)
            candidates = []
            for s in await FieldPlanningService.scored_licences(conn, site, today):
                lid = s["license_id"]
                if lid in kept or lid in planned:
                    continue
                if lid in carried:
                    s = dict(s, carried_from_target_id=carried[lid],
                             risk_reasons=s["risk_reasons"] + [{"code": "CARRIED_OVER", "points": 0}])
                candidates.append(s)
            capacity = sum(sl.capacity for sl in slots) - len(kept)
            chosen = select_targets(candidates, capacity)
            placed = allocate(chosen, slots)

            if placed:
                await conn.executemany("""
                    INSERT INTO field_plan_draft_items (
                        draft_id, license_id, company_id, agent_id, planned_date,
                        planned_order, risk_score, risk_reasons, carried_from_target_id
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9)
                    ON CONFLICT (draft_id, license_id) DO NOTHING
                """, [
                    (draft_id, UUID(p["license_id"]), UUID(p["company_id"]),
                     UUID(p["agent_id"]) if p["agent_id"] else None, p["planned_date"],
                     p["planned_order"], p["risk_score"], json.dumps(p["risk_reasons"]),
                     UUID(p["carried_from_target_id"]) if p.get("carried_from_target_id") else None)
                    for p in placed
                ])
            summary = {
                "candidates": len(candidates),
                "capacity": sum(sl.capacity for sl in slots),
                "slots": len(slots),
                "agents": len({sl.agent_id for sl in slots}),
                "selected": len(placed),
                "carried": sum(1 for p in placed if p.get("carried_from_target_id")),
                "unassigned": sum(1 for p in placed if not p["agent_id"]),
            }
            await conn.execute("""
                UPDATE field_plan_drafts SET summary = $2::jsonb, updated_at = NOW(),
                       generated_by = $3, generated_by_user = COALESCE($4, generated_by_user)
                WHERE id = $1
            """, draft_id, json.dumps(summary), generated_by, user_id)
        return await FieldPlanningService.get_draft(conn, ctx, draft_id)

    @staticmethod
    async def _scoped_draft(conn, ctx: Dict, draft_id: UUID, lock: bool = False) -> Dict:
        row = await conn.fetchrow(
            "SELECT * FROM field_plan_drafts WHERE id = $1" + (" FOR UPDATE" if lock else ""),
            draft_id,
        )
        if not row:
            raise FieldError("PLAN_NOT_FOUND")
        ensure_in_scope(ctx, row["entity_id"], row["entity_location_id"])
        return dict(row)

    @staticmethod
    async def find_draft(conn, ctx: Dict, week: date, location_id: Optional[UUID] = None) -> Optional[Dict]:
        site = await FieldPlanningService.site(conn, ctx, location_id)
        draft_id = await conn.fetchval("""
            SELECT id FROM field_plan_drafts
            WHERE entity_location_id = $1 AND week_start = $2 AND status IN ('draft', 'approved')
        """, site["id"], monday_of(week))
        if not draft_id:
            return None
        return await FieldPlanningService.get_draft(conn, ctx, draft_id)

    @staticmethod
    async def get_draft(conn, ctx: Dict, draft_id: UUID) -> Dict:
        draft = await FieldPlanningService._scoped_draft(conn, ctx, draft_id)
        items = await conn.fetch("""
            SELECT i.id, i.license_id, i.company_id, i.agent_id, i.planned_date, i.planned_order,
                   i.risk_score, i.risk_reasons, i.carried_from_target_id, i.added_manually, i.removed,
                   COALESCE(c.trade_name, c.legal_name) AS company_name, c.address,
                   ci.name AS city_name, cz.zone_code, cl.status AS license_status,
                   u.full_name AS agent_name
            FROM field_plan_draft_items i
            JOIN companies c ON c.id = i.company_id
            JOIN commercial_licenses cl ON cl.id = i.license_id
            LEFT JOIN cities ci ON ci.id = cl.city_id
            LEFT JOIN commerce_zones cz ON cz.id = cl.zone_id
            LEFT JOIN users u ON u.id = i.agent_id
            WHERE i.draft_id = $1
            ORDER BY i.removed, i.planned_date NULLS LAST, u.full_name NULLS LAST, i.planned_order
        """, draft_id)
        site = await conn.fetchrow(
            "SELECT location_name FROM entity_locations WHERE id = $1", draft["entity_location_id"],
        )
        week = draft["week_start"]
        agents = await FieldPlanningService.site_agents(
            conn, {"entity_id": draft["entity_id"], "id": draft["entity_location_id"]},
            week, week + timedelta(days=6), exclude_plan_id=draft_id,
        )
        missions = await conn.fetch("""
            SELECT id, mission_date, status FROM field_missions
            WHERE plan_draft_id = $1 ORDER BY mission_date
        """, draft_id)
        return {
            "id": str(draft["id"]),
            "entity_location_id": str(draft["entity_location_id"]),
            "site_name": site["location_name"] if site else None,
            "week_start": week.isoformat(),
            "days": [(week + timedelta(days=i)).isoformat() for i in range(7)],
            "status": draft["status"],
            "generated_by": draft["generated_by"],
            "summary": _jsonb(draft["summary"]) or {},
            "approved_at": draft["approved_at"].isoformat() if draft["approved_at"] else None,
            "updated_at": draft["updated_at"].isoformat() if draft["updated_at"] else None,
            "agents": [{
                "agent_id": a["agent_id"], "agent_name": a["agent_name"],
                "working_days": a["working_days"],
                "absent_days": sorted(d.isoformat() for d in a["absent_days"]),
                "busy_days": sorted(d.isoformat() for d in a["busy_days"]),
            } for a in agents],
            "items": [{
                "id": str(r["id"]),
                "license_id": str(r["license_id"]),
                "company_id": str(r["company_id"]),
                "company_name": r["company_name"],
                "address": r["address"],
                "city_name": r["city_name"],
                "zone_code": r["zone_code"],
                "license_status": r["license_status"],
                "agent_id": str(r["agent_id"]) if r["agent_id"] else None,
                "agent_name": r["agent_name"],
                "planned_date": r["planned_date"].isoformat() if r["planned_date"] else None,
                "planned_order": r["planned_order"],
                "risk_score": float(r["risk_score"]),
                "risk_level": risk_level(float(r["risk_score"])),
                "risk_reasons": _jsonb(r["risk_reasons"]) or [],
                "carried_over": r["carried_from_target_id"] is not None,
                "added_manually": r["added_manually"],
                "removed": r["removed"],
            } for r in items],
            "missions": [{"id": str(m["id"]), "mission_date": m["mission_date"].isoformat(),
                          "status": m["status"]} for m in missions],
        }

    @staticmethod
    async def _check_agent_day(conn, draft: Dict, agent_id: Optional[UUID], day: Optional[date]) -> None:
        week = draft["week_start"]
        if day is not None and not (week <= day <= week + timedelta(days=6)):
            raise FieldError("PLAN_DAY_OUTSIDE_WEEK")
        if agent_id is None:
            return
        site = {"entity_id": draft["entity_id"], "id": draft["entity_location_id"]}
        agents = {a["agent_id"]: a for a in await FieldPlanningService.site_agents(
            conn, site, week, week + timedelta(days=6), exclude_plan_id=draft["id"])}
        agent = agents.get(str(agent_id))
        if not agent:
            raise FieldScopeError("AGENT_NOT_IN_SITE")
        if day is not None and (
            day.isoweekday() not in agent["working_days"]
            or day in agent["absent_days"] or day in agent["busy_days"]
        ):
            raise FieldConflictError("AGENT_UNAVAILABLE")

    @staticmethod
    async def update_item(conn, ctx: Dict, draft_id: UUID, item_id: UUID, *,
                          agent_id: Optional[UUID] = None, planned_date: Optional[date] = None,
                          removed: Optional[bool] = None, planned_order: Optional[int] = None,
                          clear_assignment: bool = False) -> Dict:
        async with conn.transaction():
            draft = await FieldPlanningService._scoped_draft(conn, ctx, draft_id, lock=True)
            if draft["status"] != "draft":
                raise FieldConflictError("PLAN_NOT_DRAFT")
            item = await conn.fetchrow(
                "SELECT * FROM field_plan_draft_items WHERE id = $1 AND draft_id = $2",
                item_id, draft_id,
            )
            if not item:
                raise FieldError("PLAN_NOT_FOUND")
            new_agent = None if clear_assignment else (agent_id or item["agent_id"])
            new_day = None if clear_assignment else (planned_date or item["planned_date"])
            if not clear_assignment and (agent_id or planned_date):
                await FieldPlanningService._check_agent_day(conn, draft, new_agent, new_day)
            order = planned_order
            if order is None and (agent_id or planned_date) and new_agent and new_day:
                order = (await conn.fetchval("""
                    SELECT COALESCE(MAX(planned_order), 0) + 1 FROM field_plan_draft_items
                    WHERE draft_id = $1 AND agent_id = $2 AND planned_date = $3 AND id <> $4
                """, draft_id, new_agent, new_day, item_id))
            await conn.execute("""
                UPDATE field_plan_draft_items
                SET agent_id = $2, planned_date = $3,
                    planned_order = COALESCE($4, planned_order),
                    removed = COALESCE($5, removed), updated_at = NOW()
                WHERE id = $1
            """, item_id, new_agent, new_day, order, removed)
            await conn.execute("UPDATE field_plan_drafts SET updated_at = NOW() WHERE id = $1", draft_id)
        return await FieldPlanningService.get_draft(conn, ctx, draft_id)

    @staticmethod
    async def add_item(conn, ctx: Dict, draft_id: UUID, license_id: UUID, *,
                       agent_id: Optional[UUID] = None, planned_date: Optional[date] = None) -> Dict:
        async with conn.transaction():
            draft = await FieldPlanningService._scoped_draft(conn, ctx, draft_id, lock=True)
            if draft["status"] != "draft":
                raise FieldConflictError("PLAN_NOT_DRAFT")
            site = await FieldPlanningService.site(conn, ctx, draft["entity_location_id"])
            scored = await FieldPlanningService.scored_licences(conn, site, licence_ids=[license_id])
            if not scored:
                raise FieldScopeError("LICENCE_OUT_OF_PLAN_SCOPE")
            s = scored[0]
            await FieldPlanningService._check_agent_day(conn, draft, agent_id, planned_date)
            await conn.execute("""
                INSERT INTO field_plan_draft_items (
                    draft_id, license_id, company_id, agent_id, planned_date, planned_order,
                    risk_score, risk_reasons, added_manually
                ) VALUES ($1, $2, $3, $4, $5,
                          (SELECT COALESCE(MAX(planned_order), 0) + 1 FROM field_plan_draft_items
                           WHERE draft_id = $1 AND agent_id = $4 AND planned_date = $5),
                          $6, $7::jsonb, true)
                ON CONFLICT (draft_id, license_id)
                DO UPDATE SET removed = false, agent_id = EXCLUDED.agent_id,
                              planned_date = EXCLUDED.planned_date, updated_at = NOW()
            """, draft_id, license_id, UUID(s["company_id"]), agent_id, planned_date,
                s["risk_score"], json.dumps(s["risk_reasons"]))
            await conn.execute("UPDATE field_plan_drafts SET updated_at = NOW() WHERE id = $1", draft_id)
        return await FieldPlanningService.get_draft(conn, ctx, draft_id)

    @staticmethod
    async def discard(conn, ctx: Dict, draft_id: UUID, user_id: UUID) -> Dict:
        async with conn.transaction():
            draft = await FieldPlanningService._scoped_draft(conn, ctx, draft_id, lock=True)
            if draft["status"] != "draft":
                raise FieldConflictError("PLAN_NOT_DRAFT")
            await conn.execute("""
                UPDATE field_plan_drafts SET status = 'discarded', discarded_by = $2,
                       discarded_at = NOW(), updated_at = NOW()
                WHERE id = $1
            """, draft_id, user_id)
        return {"id": str(draft_id), "status": "discarded"}

    @staticmethod
    async def approve(conn, ctx: Dict, draft_id: UUID, user_id: UUID,
                      today: Optional[date] = None) -> Dict:
        """Approve a draft: one mission per planned day, agents with their
        target = their companies of the day, ordered mission_targets.

        Never automatic: only a supervisor call reaches this method.
        """
        from app.modules.inspections.repositories.mission_repository import MissionRepository
        from app.modules.inspections.services.inspection_service import _log_audit

        today = today or date.today()
        async with conn.transaction():
            draft = await FieldPlanningService._scoped_draft(conn, ctx, draft_id)
            await FieldPlanningService._lock_site_week(conn, draft["entity_location_id"], draft["week_start"])
            draft = await FieldPlanningService._scoped_draft(conn, ctx, draft_id, lock=True)
            if draft["status"] != "draft":
                raise FieldConflictError("PLAN_NOT_DRAFT")
            items = [dict(r) for r in await conn.fetch("""
                SELECT i.*, cl.zone_id FROM field_plan_draft_items i
                JOIN commercial_licenses cl ON cl.id = i.license_id
                WHERE i.draft_id = $1 AND NOT i.removed
            """, draft_id)]
            if not items:
                raise FieldError("PLAN_EMPTY")
            unassigned = [i for i in items if not i["agent_id"] or not i["planned_date"]]
            if unassigned:
                raise FieldError("PLAN_ITEMS_UNASSIGNED", extra={"count": len(unassigned)})
            if any(i["planned_date"] < today for i in items):
                raise FieldError("PLAN_DATE_PAST")

            week = draft["week_start"]
            site = {"entity_id": draft["entity_id"], "id": draft["entity_location_id"]}
            agents = {a["agent_id"]: a for a in await FieldPlanningService.site_agents(
                conn, site, week, week + timedelta(days=6), exclude_plan_id=draft_id)}
            for aid in sorted({str(i["agent_id"]) for i in items}):
                for d in sorted({i["planned_date"] for i in items if str(i["agent_id"]) == aid}):
                    await conn.execute(
                        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                        f"field_mission_agent:{aid}:{d}",
                    )
            # Re-read availability under the agent/day locks.
            agents = {a["agent_id"]: a for a in await FieldPlanningService.site_agents(
                conn, site, week, week + timedelta(days=6), exclude_plan_id=draft_id)}
            problems = []
            for i in items:
                a = agents.get(str(i["agent_id"]))
                d = i["planned_date"]
                if not a:
                    problems.append({"item_id": str(i["id"]), "reason": "AGENT_NOT_IN_SITE"})
                elif (d.isoweekday() not in a["working_days"] or d in a["absent_days"]
                      or d in a["busy_days"]):
                    problems.append({"item_id": str(i["id"]), "reason": "AGENT_UNAVAILABLE"})
            if problems:
                raise FieldConflictError("AGENT_UNAVAILABLE", extra={"items": problems[:50]})

            site_name = await conn.fetchval(
                "SELECT location_name FROM entity_locations WHERE id = $1", draft["entity_location_id"])
            notify_agents: List[Dict] = []
            missions: List[Dict] = []
            for d in sorted({i["planned_date"] for i in items}):
                day_items = [i for i in items if i["planned_date"] == d]
                zone_ids = sorted({i["zone_id"] for i in day_items if i["zone_id"]}, key=str)
                mission = await MissionRepository.create(conn, {
                    "entity_id": draft["entity_id"],
                    "entity_location_id": draft["entity_location_id"],
                    "supervisor_id": user_id,
                    "mission_date": d,
                    "title": f"Plan {week.isoformat()} · {d.isoformat()}",
                    "notes": None,
                    "zone_ids": zone_ids or None,
                    "status": "planned",
                })
                await conn.execute(
                    "UPDATE field_missions SET plan_draft_id = $2 WHERE id = $1", mission["id"], draft_id,
                )
                per_agent: Dict[str, List[Dict]] = {}
                for i in day_items:
                    per_agent.setdefault(str(i["agent_id"]), []).append(i)
                await MissionRepository.add_agents(conn, mission["id"], [{
                    "agent_id": UUID(aid),
                    "agent_profile_id": UUID(agents[aid]["agent_profile_id"]),
                    "assigned_zones": sorted({x["zone_id"] for x in lst if x["zone_id"]}, key=str) or None,
                    "target_inspections": len(lst),
                } for aid, lst in per_agent.items()])
                await conn.executemany("""
                    INSERT INTO mission_targets (
                        mission_id, license_id, company_id, agent_id, planned_order,
                        risk_score, risk_reasons, draft_item_id, carried_from_target_id
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8, $9)
                """, [
                    (mission["id"], i["license_id"], i["company_id"], i["agent_id"],
                     rank, i["risk_score"], json.dumps(_jsonb(i["risk_reasons"]) or []),
                     i["id"], i["carried_from_target_id"])
                    for lst in per_agent.values()
                    for rank, i in enumerate(sorted(lst, key=lambda x: x["planned_order"]), start=1)
                ])
                missions.append({"id": str(mission["id"]), "mission_date": d.isoformat(),
                                 "agents": len(per_agent), "targets": len(day_items)})
                for aid, lst in per_agent.items():
                    notify_agents.append({"agent_id": aid, "mission_id": str(mission["id"]),
                                          "mission_date": d.isoformat(),
                                          "mission_title": mission["title"], "targets": len(lst)})

            carried_ids = [i["carried_from_target_id"] for i in items if i["carried_from_target_id"]]
            if carried_ids:
                await conn.execute("""
                    UPDATE mission_targets SET status = 'replanned', closed_at = NOW(), updated_at = NOW()
                    WHERE id = ANY($1::uuid[]) AND status = 'missed'
                """, carried_ids)
            summary = dict(_jsonb(draft["summary"]) or {})
            summary.update({"missions": len(missions), "approved_targets": len(items),
                            "approved_agents": len({str(i["agent_id"]) for i in items})})
            await conn.execute("""
                UPDATE field_plan_drafts
                SET status = 'approved', approved_by = $2, approved_at = NOW(),
                    summary = $3::jsonb, updated_at = NOW()
                WHERE id = $1
            """, draft_id, user_id, json.dumps(summary))
            await _log_audit(conn, user_id, "field_plan.approved", "field_plan_draft",
                             str(draft_id), {"missions": len(missions), "targets": len(items)})

        return {
            "id": str(draft_id),
            "status": "approved",
            "week_start": week.isoformat(),
            "missions": missions,
            "_notify": {
                "agents": notify_agents,
                "supervisor_id": str(user_id),
                "site_name": site_name,
                "week_start": week.isoformat(),
                "missions_count": len(missions),
                "targets_count": len(items),
                "agents_count": len({str(i["agent_id"]) for i in items}),
            },
        }

    # ------------------------------------------------------------ targets
    @staticmethod
    async def mission_targets(conn, mission_id: UUID, agent_id: Optional[UUID] = None) -> List[Dict]:
        rows = await conn.fetch("""
            SELECT mt.id, mt.license_id, mt.company_id, mt.agent_id, mt.planned_order, mt.status,
                   mt.inspection_id, mt.risk_score, mt.risk_reasons, mt.visited_at,
                   mt.carried_from_target_id IS NOT NULL AS carried_over,
                   COALESCE(c.trade_name, c.legal_name) AS company_name,
                   COALESCE(c.nif, c.registration_number) AS company_nif, c.address,
                   ci.name AS city_name, cz.zone_code, cl.status AS license_status,
                   u.full_name AS agent_name
            FROM mission_targets mt
            JOIN companies c ON c.id = mt.company_id
            JOIN commercial_licenses cl ON cl.id = mt.license_id
            LEFT JOIN cities ci ON ci.id = cl.city_id
            LEFT JOIN commerce_zones cz ON cz.id = cl.zone_id
            LEFT JOIN users u ON u.id = mt.agent_id
            WHERE mt.mission_id = $1 AND ($2::uuid IS NULL OR mt.agent_id = $2)
            ORDER BY u.full_name NULLS LAST, mt.planned_order
        """, mission_id, agent_id)
        return [{
            "id": str(r["id"]),
            "license_id": str(r["license_id"]),
            "company_id": str(r["company_id"]),
            "company_name": r["company_name"],
            "company_nif": r["company_nif"],
            "address": r["address"],
            "city_name": r["city_name"],
            "zone_code": r["zone_code"],
            "license_status": r["license_status"],
            "agent_id": str(r["agent_id"]) if r["agent_id"] else None,
            "agent_name": r["agent_name"],
            "planned_order": r["planned_order"],
            "status": r["status"],
            "inspection_id": str(r["inspection_id"]) if r["inspection_id"] else None,
            "risk_score": float(r["risk_score"]),
            "risk_level": risk_level(float(r["risk_score"])),
            "risk_reasons": _jsonb(r["risk_reasons"]) or [],
            "carried_over": r["carried_over"],
            "visited_at": r["visited_at"].isoformat() if r["visited_at"] else None,
        } for r in rows]

    @staticmethod
    async def target_counts(conn, mission_id: UUID) -> Dict[str, int]:
        row = await conn.fetchrow("""
            SELECT COUNT(*) FILTER (WHERE status = 'visited') AS visited,
                   COUNT(*) FILTER (WHERE status IN ('missed', 'replanned')) AS missed,
                   COUNT(*) FILTER (WHERE status = 'planned') AS planned,
                   COUNT(*) AS total
            FROM mission_targets WHERE mission_id = $1
        """, mission_id)
        return {k: int(row[k] or 0) for k in ("visited", "missed", "planned", "total")} if row else {}

    # ------------------------------------------------------------ absences
    @staticmethod
    async def list_absences(conn, ctx: Dict, location_id: Optional[UUID], d_from: date, d_to: date) -> List[Dict]:
        site = await FieldPlanningService.site(conn, ctx, location_id)
        rows = await conn.fetch("""
            SELECT ab.id, ab.agent_id, u.full_name AS agent_name, ab.date_from, ab.date_to,
                   ab.reason, ab.notes, ab.created_at
            FROM agent_absences ab
            JOIN agent_profiles ap ON ap.id = ab.agent_profile_id
            JOIN users u ON u.id = ab.agent_id
            WHERE ap.entity_id = $1 AND ap.entity_location_id = $2
              AND ab.cancelled_at IS NULL AND ab.date_from <= $4 AND ab.date_to >= $3
            ORDER BY ab.date_from, u.full_name
        """, site["entity_id"], site["id"], d_from, d_to)
        return [{
            "id": str(r["id"]), "agent_id": str(r["agent_id"]), "agent_name": r["agent_name"],
            "date_from": r["date_from"].isoformat(), "date_to": r["date_to"].isoformat(),
            "reason": r["reason"], "notes": r["notes"],
        } for r in rows]

    @staticmethod
    async def create_absence(conn, ctx: Dict, user_id: UUID, *, agent_id: UUID, date_from: date,
                             date_to: date, reason: str, notes: Optional[str] = None) -> Dict:
        if date_to < date_from or (date_to - date_from).days > 366:
            raise FieldError("PLAN_DAY_OUTSIDE_WEEK")
        if reason not in ABSENCE_REASONS:
            raise ValueError("INVALID_ABSENCE_REASON")
        prof = await conn.fetchrow("""
            SELECT id, entity_id, entity_location_id FROM agent_profiles
            WHERE user_id = $1 AND is_active = true AND COALESCE(is_supervisor, false) = false
        """, agent_id)
        if not prof:
            raise FieldScopeError("AGENT_NOT_IN_SITE")
        ensure_in_scope(ctx, prof["entity_id"], prof["entity_location_id"])
        row = await conn.fetchrow("""
            INSERT INTO agent_absences (agent_profile_id, agent_id, date_from, date_to, reason, notes, created_by)
            VALUES ($1, $2, $3, $4, $5, $6, $7) RETURNING id
        """, prof["id"], agent_id, date_from, date_to, reason, notes, user_id)
        return {"id": str(row["id"]), "agent_id": str(agent_id), "date_from": date_from.isoformat(),
                "date_to": date_to.isoformat(), "reason": reason, "notes": notes}

    @staticmethod
    async def cancel_absence(conn, ctx: Dict, user_id: UUID, absence_id: UUID) -> None:
        row = await conn.fetchrow("""
            SELECT ab.id, ap.entity_id, ap.entity_location_id FROM agent_absences ab
            JOIN agent_profiles ap ON ap.id = ab.agent_profile_id
            WHERE ab.id = $1 AND ab.cancelled_at IS NULL
        """, absence_id)
        if not row:
            raise FieldError("ABSENCE_NOT_FOUND")
        ensure_in_scope(ctx, row["entity_id"], row["entity_location_id"])
        await conn.execute("""
            UPDATE agent_absences SET cancelled_at = NOW(), cancelled_by = $2 WHERE id = $1
        """, absence_id, user_id)

    # ------------------------------------------------------------ weekly job
    @staticmethod
    async def run_weekly_generation(conn, today: Optional[date] = None) -> Dict[str, Any]:
        """Prepare next week's draft for every site running field missions.

        Runs daily; acts from FIELD_PLAN_GENERATION_WEEKDAY on, once per site
        and week (an existing draft is left untouched). Never approves.
        Returns stats and the supervisors to notify (``_notify``).
        """
        today = today or date.today()
        gen_day = await _rule_int(conn, "FIELD_PLAN_GENERATION_WEEKDAY", 3)
        if today.weekday() < min(gen_day, 6):
            return {"skipped": "not_generation_day"}
        week = next_week_start(today)
        sites = await conn.fetch("""
            SELECT el.id AS location_id, el.entity_id, el.location_name,
                   sup.user_id AS supervisor_id
            FROM entity_locations el
            JOIN LATERAL (
                SELECT ap.user_id FROM agent_profiles ap
                JOIN users u ON u.id = ap.user_id
                WHERE ap.entity_location_id = el.id AND ap.is_active AND ap.is_supervisor
                  AND u.status = 'active'
                  AND EXISTS (SELECT 1 FROM role_permissions rp JOIN permissions p ON p.id = rp.permission_id
                              WHERE rp.role_id = u.role_id AND p.name = 'inspection.manage_missions')
                ORDER BY ap.created_at LIMIT 1
            ) sup ON true
            WHERE COALESCE(el.is_active, true)
              AND EXISTS (SELECT 1 FROM agent_profiles a2 JOIN users u2 ON u2.id = a2.user_id
                          WHERE a2.entity_location_id = el.id AND a2.is_active
                            AND NOT COALESCE(a2.is_supervisor, false)
                            AND EXISTS (SELECT 1 FROM role_permissions rp2 JOIN permissions p2 ON p2.id = rp2.permission_id
                                        WHERE rp2.role_id = u2.role_id AND p2.name = 'inspection.create'))
              AND NOT EXISTS (SELECT 1 FROM field_plan_drafts d
                              WHERE d.entity_location_id = el.id AND d.week_start = $1
                                AND d.status IN ('draft', 'approved', 'discarded'))
        """, week)
        from app.modules.inspections.services.inspection_service import InspectionService
        stats = {"week_start": week.isoformat(), "drafts": 0, "errors": 0}
        notify: List[Dict] = []
        for s in sites:
            try:
                ctx = await InspectionService.resolve_inspector_context(conn, s["supervisor_id"])
                draft = await FieldPlanningService.generate_draft(
                    conn, ctx, week=week, location_id=s["location_id"],
                    generated_by="job", today=today,
                )
                stats["drafts"] += 1
                notify.append({
                    "draft_id": draft["id"], "location_id": str(s["location_id"]),
                    "site_name": s["location_name"], "week_start": week.isoformat(),
                    "targets_count": draft["summary"].get("selected", 0),
                    "agents_count": draft["summary"].get("agents", 0),
                    "carried_count": draft["summary"].get("carried", 0),
                })
            except Exception as e:  # one site must not stop the others
                stats["errors"] += 1
                logger.warning("Weekly plan generation failed for site %s: %s", s["location_id"], e)
        stats["_notify"] = notify
        return stats

    @staticmethod
    async def site_supervisors(conn, location_id: UUID) -> List[Dict]:
        rows = await conn.fetch("""
            SELECT u.id, u.email, u.full_name, COALESCE(u.preferred_language, 'es') AS lang
            FROM agent_profiles ap JOIN users u ON u.id = ap.user_id
            WHERE ap.entity_location_id = $1 AND ap.is_active AND ap.is_supervisor
              AND u.status = 'active'
              AND EXISTS (SELECT 1 FROM role_permissions rp JOIN permissions p ON p.id = rp.permission_id
                          WHERE rp.role_id = u.role_id AND p.name = 'inspection.manage_missions')
        """, location_id)
        return [dict(r) for r in rows]
