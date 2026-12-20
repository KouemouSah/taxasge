"""Field control planning — pure rules (phase M7).

No database access here: the SQL of FieldPlanningService aggregates the
facts of every licence in one set-based query, these functions turn them
into a risk score with its reasons and spread the chosen targets over the
agents' days. Kept pure so every rule is unit-tested.

Risk score (0-100, explained) of a licence FOR THE PLANNING ENTITY — only the
obligations whose beneficiary is that entity count (a national entity never
plans a control on another entity's debt):

    OVERDUE_DEBT        overdue obligations (or in an instalment plan with an
                        overdue tranche)                     30 + up to 10 by amount
    UNPAID_DEBT         pending (not yet due) obligations     8
    PLAN_DEFAULTED      instalment plan defaulted (L3)       25
    INSTALMENT_OVERDUE  instalment plan with an overdue tranche 15
    MED_EXPIRED         formal notice expired, not settled   25
    MED_OPEN            formal notice running, not settled   15
    SEAL_HISTORY        seal applied in the last 24 months   10
    NEVER_INSPECTED     never controlled by the entity       25
    COVERAGE_DUE        last control older than the coverage window 25
    COVERAGE_SOON       last control older than 75 % of it   10
    RECENTLY_INSPECTED  controlled < 30 days ago (×0.3, unless an expired
                        formal notice needs the follow-up visit)
    LICENCE_PAID        paid / complete licence: capped at 30 (coverage only)
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

PAID_LICENCE_STATUSES = frozenset({"paid", "complete"})
EXCLUDED_LICENCE_STATUSES = frozenset({"closed"})
RECENT_DAYS = 30
SEAL_HISTORY_DAYS = 730
PAID_CAP = 30.0
HIGH_RISK = 50.0
MEDIUM_RISK = 25.0


def week_start(d: date) -> date:
    """Monday of the ISO week of `d`."""
    return d - timedelta(days=d.weekday())


def next_week_start(today: date) -> date:
    return week_start(today) + timedelta(days=7)


def risk_level(score: float) -> str:
    if score >= HIGH_RISK:
        return "high"
    if score >= MEDIUM_RISK:
        return "medium"
    return "low"


def _reason(code: str, points: float, value: Any = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"code": code, "points": round(float(points), 1)}
    if value is not None:
        out["value"] = value
    return out


def score_licence(facts: Dict[str, Any], coverage_days: int, today: date) -> Tuple[float, List[Dict]]:
    """(score, reasons) of one licence from its aggregated facts.

    Expected keys (missing = 0/None): overdue_count, overdue_amount,
    pending_count, plan_defaulted, instalment_overdue, med_expired, med_open,
    seal_recent, last_inspection_date, license_status.
    """
    reasons: List[Dict] = []
    score = 0.0

    overdue = int(facts.get("overdue_count") or 0)
    if overdue:
        amount = float(facts.get("overdue_amount") or 0)
        pts = 30 + min(10, math.floor(amount / 100_000))
        reasons.append(_reason("OVERDUE_DEBT", pts, {"count": overdue, "amount": round(amount)}))
        score += pts
    pending = int(facts.get("pending_count") or 0)
    if pending:
        reasons.append(_reason("UNPAID_DEBT", 8, {"count": pending}))
        score += 8

    if facts.get("plan_defaulted"):
        reasons.append(_reason("PLAN_DEFAULTED", 25))
        score += 25
    elif facts.get("instalment_overdue"):
        reasons.append(_reason("INSTALMENT_OVERDUE", 15))
        score += 15

    med_expired = bool(facts.get("med_expired"))
    if med_expired:
        reasons.append(_reason("MED_EXPIRED", 25))
        score += 25
    elif facts.get("med_open"):
        reasons.append(_reason("MED_OPEN", 15))
        score += 15

    if facts.get("seal_recent"):
        reasons.append(_reason("SEAL_HISTORY", 10))
        score += 10

    coverage_days = max(int(coverage_days or 365), 1)
    last = facts.get("last_inspection_date")
    days_since: Optional[int] = (today - last).days if last else None
    if days_since is None:
        reasons.append(_reason("NEVER_INSPECTED", 25))
        score += 25
    elif days_since >= coverage_days:
        reasons.append(_reason("COVERAGE_DUE", 25, {"days": days_since}))
        score += 25
    elif days_since >= 0.75 * coverage_days:
        reasons.append(_reason("COVERAGE_SOON", 10, {"days": days_since}))
        score += 10

    if days_since is not None and days_since < RECENT_DAYS and not med_expired:
        reduced = score * 0.3
        reasons.append(_reason("RECENTLY_INSPECTED", reduced - score, {"days": days_since}))
        score = reduced

    if (facts.get("license_status") or "") in PAID_LICENCE_STATUSES and score > PAID_CAP:
        reasons.append(_reason("LICENCE_PAID", PAID_CAP - score))
        score = PAID_CAP

    return round(min(score, 100.0), 1), reasons


def geo_key(item: Dict[str, Any]) -> Tuple:
    """City → zone → address ordering (no coordinates yet: M3 captures them)."""
    return (
        (item.get("city_name") or "").lower(),
        (item.get("zone_code") or "").lower(),
        (item.get("address") or "").lower(),
        (item.get("company_name") or "").lower(),
    )


@dataclass
class Slot:
    """One agent on one day of the plan."""
    agent_id: str
    agent_profile_id: str
    day: date
    capacity: int
    items: List[Dict[str, Any]] = field(default_factory=list)


def plan_days(week: date, today: date) -> List[date]:
    """Days of the week still plannable (today counts)."""
    return [week + timedelta(days=i) for i in range(7) if week + timedelta(days=i) >= today]


def build_slots(
    agents: Sequence[Dict[str, Any]],
    days: Iterable[date],
    per_agent_day: int,
    max_agents_per_day: int,
) -> List[Slot]:
    """Agent-days available for the plan.

    agents: dicts with agent_id, agent_profile_id, working_days (ISO 1-7,
    None = Mon-Fri), absent_days (set of dates), busy_days (dates already on
    another mission).
    """
    slots: List[Slot] = []
    for d in days:
        count = 0
        for a in agents:
            working = a.get("working_days") or [1, 2, 3, 4, 5]
            if d.isoweekday() not in working:
                continue
            if d in (a.get("absent_days") or set()) or d in (a.get("busy_days") or set()):
                continue
            if count >= max_agents_per_day:
                break
            slots.append(Slot(str(a["agent_id"]), str(a["agent_profile_id"]), d, per_agent_day))
            count += 1
    return slots


def select_targets(candidates: Sequence[Dict[str, Any]], capacity: int,
                   min_score: float = 0.1) -> List[Dict[str, Any]]:
    """Carried-over targets first, then the highest risk, up to capacity."""
    carried = [c for c in candidates if c.get("carried_from_target_id")]
    others = sorted(
        (c for c in candidates if not c.get("carried_from_target_id") and c["risk_score"] >= min_score),
        key=lambda c: (-c["risk_score"], geo_key(c)),
    )
    carried.sort(key=lambda c: -c["risk_score"])
    return (carried + others)[:max(capacity, 0)]


def allocate(targets: Sequence[Dict[str, Any]], slots: List[Slot]) -> List[Dict[str, Any]]:
    """Spread the targets over the slots, keeping neighbours together.

    Targets are taken in geographic order and poured slot after slot (day by
    day, agent by agent). Each slot gets an even share (ceil(n / slots),
    never above its capacity), so the load is balanced across agents rather
    than filling the first agents' days. Returns the targets with agent_id,
    agent_profile_id, planned_date and planned_order; targets beyond the
    total capacity stay unassigned (agent_id None).
    """
    ordered = sorted(targets, key=geo_key)
    if not slots:
        return [dict(t, agent_id=None, agent_profile_id=None, planned_date=None, planned_order=0)
                for t in ordered]
    share = max(1, math.ceil(len(ordered) / len(slots)))
    out: List[Dict[str, Any]] = []
    idx = 0
    for slot in slots:
        take = min(share, slot.capacity)
        for order, t in enumerate(ordered[idx: idx + take], start=1):
            out.append(dict(t, agent_id=slot.agent_id, agent_profile_id=slot.agent_profile_id,
                            planned_date=slot.day, planned_order=order))
        idx += take
        if idx >= len(ordered):
            break
    for t in ordered[idx:]:
        out.append(dict(t, agent_id=None, agent_profile_id=None, planned_date=None, planned_order=0))
    return out


# ------------------------------------------------------------ templates

def template_due_on(tpl: Dict[str, Any], d: date) -> bool:
    """Does a recurring mission template run on day `d`?

    biweekly: every other week counted from the anchor week (anchor_date, or
    the week the template was created) — ISO week parity shifted at year
    end (week 53 → week 1 are two odd weeks in a row).
    """
    rec = tpl.get("recurrence")
    if rec == "daily":
        return True
    if rec == "weekly":
        return tpl.get("day_of_week") == d.weekday()
    if rec == "biweekly":
        if tpl.get("day_of_week") != d.weekday():
            return False
        anchor = tpl.get("anchor_date")
        if anchor is None:
            created = tpl.get("created_at")
            anchor = created.date() if hasattr(created, "date") else (created or d)
        weeks = (week_start(d) - week_start(anchor)).days // 7
        return weeks % 2 == 0
    if rec == "monthly":
        return tpl.get("day_of_month") == d.day
    return False


def zones_from_scored(scored: Sequence[Dict[str, Any]], zones: Dict[str, Dict[str, Any]],
                      limit: int = 10) -> List[Dict[str, Any]]:
    """Zone suggestions from the licences' risk scores (replaces the old
    suggest_zones SQL: it counted every entity's obligations, ignored the
    site and the L statuses, and ranked never-inspected zones last).

    Ranked by total risk; priority = level of the riskiest licence.
    """
    agg: Dict[str, Dict[str, Any]] = {}
    for s in scored:
        zid = s.get("zone_id")
        if not zid or zid not in zones:
            continue
        a = agg.setdefault(zid, {"risk_total": 0.0, "max_risk": 0.0, "high": 0, "count": 0,
                                 "debt": 0, "never": False, "days": None})
        a["risk_total"] += s["risk_score"]
        a["max_risk"] = max(a["max_risk"], s["risk_score"])
        a["count"] += 1
        a["high"] += 1 if s["risk_level"] == "high" else 0
        codes = {r["code"] for r in s.get("risk_reasons", [])}
        a["debt"] += 1 if codes & {"OVERDUE_DEBT", "UNPAID_DEBT"} else 0
        d = s.get("days_since_last_inspection")
        if d is None:
            a["never"] = True
        else:
            a["days"] = d if a["days"] is None else min(a["days"], d)
    out = []
    for zid, a in agg.items():
        z = zones[zid]
        out.append({
            "zone_id": zid,
            "zone_code": z["zone_code"],
            "zone_name": z["name_es"],
            "zone_tier": str(z["zone_tier"] or "").strip() or "-",
            # most recent control in the zone; None = some licence never controlled
            "days_since_last_inspection": None if a["never"] else a["days"],
            "pending_obligations_count": a["debt"],
            "suggested_priority": risk_level(a["max_risk"]),
            "risk_total": round(a["risk_total"], 1),
            "high_risk_count": a["high"],
            "licences_count": a["count"],
        })
    out.sort(key=lambda z: (-z["risk_total"], z["zone_code"]))
    return out[:max(limit, 1)]
