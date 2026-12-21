"""Beneficiary visibility and reversement basis (phases L2 + F3).

A licence is paid ONCE at the collector entity (guichet unique) and split by
beneficiary in `payment_allocations`. Since F3 every other payment is one
share for the entity of its service request: both come from the view
`v_payment_shares` (migration 363). A share counts as received once the
money is really held by the collector (`is_held`: cash counted by a
supervisor, electronic completed) — never at the counter agent's validation.
The reversement basis only counts beneficiaries whose policy is `transfer`
(own budget); State-budget entities are reported as such.

Read-only. Access (`resolve_access`):
  - treasury.view_all            → every beneficiary
  - supervisor of an entity       → that beneficiary only (AYUNTAMIENTO,
                                    CAMARA_COMERCIO, … see their share even
                                    though TESORO collected the money)
  - anyone else                   → denied
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional

PERIODS = ("day", "week", "month", "quarter", "year")
MAX_RANGE_DAYS = 366


@dataclass(frozen=True)
class BeneficiaryAccess:
    view_all: bool
    entity_code: Optional[str]

    def beneficiary_filter(self, requested: Optional[str]) -> Optional[str]:
        """Effective beneficiary filter; PermissionError when out of scope."""
        if self.view_all:
            return requested.upper() if requested else None
        if not self.entity_code:
            raise PermissionError("not a treasury viewer nor an entity supervisor")
        if requested and requested.upper() != self.entity_code:
            raise PermissionError("beneficiary outside your entity")
        return self.entity_code


async def resolve_access(db, user_id) -> BeneficiaryAccess:
    row = await db.fetchrow("""
        SELECT
            EXISTS (
                SELECT 1 FROM user_permissions up
                JOIN permissions p ON p.id = up.permission_id
                WHERE up.user_id = $1::uuid AND p.name = 'treasury.view_all'
                UNION
                SELECT 1 FROM users u
                JOIN role_permissions rp ON rp.role_id = u.role_id
                JOIN permissions p ON p.id = rp.permission_id
                WHERE u.id = $1::uuid AND p.name = 'treasury.view_all'
            ) AS view_all,
            (
                SELECT e.code FROM agent_profiles ap
                JOIN entities e ON e.id = ap.entity_id
                WHERE ap.user_id = $1::uuid AND ap.is_active = true
                  AND COALESCE(ap.is_supervisor, false) = true
                LIMIT 1
            ) AS entity_code
    """, str(user_id))
    return BeneficiaryAccess(view_all=bool(row["view_all"]), entity_code=row["entity_code"])


def date_window(date_from: Optional[date], date_to: Optional[date]):
    """[start, end) timestamps; default = current month; max 366 days."""
    today = datetime.now(timezone.utc).date()
    date_to = date_to or today
    date_from = date_from or date_to.replace(day=1)
    if date_from > date_to:
        raise ValueError("INVALID_DATE_RANGE")
    if (date_to - date_from).days > MAX_RANGE_DAYS:
        raise ValueError("DATE_RANGE_TOO_LARGE")
    start = datetime.combine(date_from, time.min, tzinfo=timezone.utc)
    end = datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=timezone.utc)
    return date_from, date_to, start, end


def _num(v: Any) -> Any:
    return float(v) if isinstance(v, Decimal) else v


async def beneficiary_totals(
    db, *, start: datetime, end: datetime, beneficiary: Optional[str],
) -> List[Dict[str, Any]]:
    """Per beneficiary: received (money held) and in flight, by collector."""
    rows = await db.fetch("""
        SELECT s.beneficiary_entity_code AS beneficiary,
               COALESCE(e.name, s.beneficiary_entity_code) AS beneficiary_name,
               s.collector_entity_code AS collector,
               COUNT(DISTINCT s.payment_id) FILTER (WHERE s.is_held AND NOT s.is_reversed) AS payments_received,
               COALESCE(SUM(s.amount) FILTER (WHERE s.is_held AND NOT s.is_reversed), 0) AS amount_received,
               COUNT(DISTINCT s.payment_id) FILTER (
                   WHERE NOT s.is_held AND NOT s.is_reversed
                     AND s.payment_status IN ('pending', 'processing', 'completed')
               ) AS payments_in_flight,
               COALESCE(SUM(s.amount) FILTER (
                   WHERE NOT s.is_held AND NOT s.is_reversed
                     AND s.payment_status IN ('pending', 'processing', 'completed')
               ), 0) AS amount_in_flight
        FROM v_payment_shares s
        LEFT JOIN entities e ON e.code = s.beneficiary_entity_code
        JOIN service_payments sp ON sp.id = s.payment_id
        WHERE COALESCE(s.held_at, sp.created_at) >= $1
          AND COALESCE(s.held_at, sp.created_at) < $2
          AND ($3::text IS NULL OR s.beneficiary_entity_code = $3)
        GROUP BY 1, 2, 3
        ORDER BY 1, 3
    """, start, end, beneficiary)
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        b = out.setdefault(r["beneficiary"], {
            "beneficiary_entity_code": r["beneficiary"],
            "beneficiary_name": r["beneficiary_name"],
            "received": 0.0, "payments_received": 0, "in_flight": 0.0, "payments_in_flight": 0,
            "by_collector": [],
        })
        received = float(r["amount_received"])
        b["received"] += received
        b["payments_received"] += r["payments_received"]
        b["in_flight"] += float(r["amount_in_flight"])
        b["payments_in_flight"] += r["payments_in_flight"]
        b["by_collector"].append({
            "collector_entity_code": r["collector"],
            "received": received,
            "payments_received": r["payments_received"],
            "in_flight": float(r["amount_in_flight"]),
        })
    return list(out.values())


async def reversement_basis(
    db, *, start: datetime, end: datetime, beneficiary: Optional[str], period: str,
) -> List[Dict[str, Any]]:
    """Amounts per beneficiary per period from the shares whose money is held
    (held_at in the window), net of what the beneficiary collected itself.
    `to_transfer` is only owed to `transfer` beneficiaries; for State-budget
    entities the same amount is reported as `state_budget`. What is already
    in a reversement batch is shown as `in_batches` (F3)."""
    if period not in PERIODS:
        raise ValueError("INVALID_PERIOD")
    rows = await db.fetch("""
        SELECT date_trunc($4, s.held_at AT TIME ZONE 'UTC')::date AS period_start,
               s.beneficiary_entity_code AS beneficiary,
               COALESCE(e.name, s.beneficiary_entity_code) AS beneficiary_name,
               entity_reversement_policy(s.beneficiary_entity_code) AS policy,
               COUNT(DISTINCT s.payment_id) AS payments,
               COUNT(*) AS shares,
               COALESCE(SUM(s.amount), 0) AS total,
               COALESCE(SUM(s.amount) FILTER (WHERE s.collector_entity_code = s.beneficiary_entity_code), 0)
                   AS collected_directly,
               COALESCE(SUM(s.amount) FILTER (WHERE s.collector_entity_code <> s.beneficiary_entity_code), 0)
                   AS collected_by_others,
               COALESCE(SUM(s.amount) FILTER (
                   WHERE s.collector_entity_code <> s.beneficiary_entity_code
                     AND EXISTS (SELECT 1 FROM reversement_lines l
                                 WHERE l.share_kind = s.share_kind AND l.share_id = s.share_id
                                   AND l.line_type = 'share' AND l.line_status = 'active')), 0)
                   AS in_batches,
               array_agg(DISTINCT s.collector_entity_code) AS collectors
        FROM v_payment_shares s
        LEFT JOIN entities e ON e.code = s.beneficiary_entity_code
        WHERE s.is_held AND NOT s.is_reversed
          AND s.held_at >= $1 AND s.held_at < $2
          AND ($3::text IS NULL OR s.beneficiary_entity_code = $3)
        GROUP BY 1, 2, 3, 4
        ORDER BY 1, 2
    """, start, end, beneficiary, period)
    out = []
    for r in rows:
        transfer = r["policy"] == "transfer"
        others = _num(r["collected_by_others"])
        out.append({
            "period_start": r["period_start"].isoformat(),
            "beneficiary_entity_code": r["beneficiary"],
            "beneficiary_name": r["beneficiary_name"],
            "policy": r["policy"],
            "payments": r["payments"],
            "allocations": r["shares"],
            "total": _num(r["total"]),
            "collected_directly": _num(r["collected_directly"]),
            "to_transfer": others if transfer else 0,
            "state_budget": 0 if transfer else others,
            "in_batches": _num(r["in_batches"]),
            "collectors": sorted(c for c in (r["collectors"] or []) if c),
        })
    return out
