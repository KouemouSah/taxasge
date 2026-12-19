"""Payment allocations — beneficiary visibility and reversement basis (phase L2).

A licence is paid ONCE at the collector entity (guichet unique). Each payment
is split by beneficiary in `payment_allocations`; an allocation counts as
received once its payment completed (`applied_at` set by
LicencePaymentService.apply_completed_payment).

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
    """Per beneficiary: received (completed payments) and in flight, by collector."""
    rows = await db.fetch("""
        SELECT pa.beneficiary_entity_code AS beneficiary,
               COALESCE(e.name, pa.beneficiary_entity_code) AS beneficiary_name,
               COALESCE(sp.collector_entity_code, sp.entity_code) AS collector,
               COUNT(DISTINCT sp.id) FILTER (WHERE pa.applied_at IS NOT NULL) AS payments_received,
               COALESCE(SUM(pa.amount) FILTER (WHERE pa.applied_at IS NOT NULL), 0) AS principal_received,
               COALESCE(SUM(pa.penalty_amount) FILTER (WHERE pa.applied_at IS NOT NULL), 0) AS penalty_received,
               COUNT(DISTINCT sp.id) FILTER (
                   WHERE pa.applied_at IS NULL
                     AND sp.status::text IN ('pending', 'processing')
               ) AS payments_in_flight,
               COALESCE(SUM(pa.amount + pa.penalty_amount) FILTER (
                   WHERE pa.applied_at IS NULL
                     AND sp.status::text IN ('pending', 'processing')
               ), 0) AS amount_in_flight
        FROM payment_allocations pa
        JOIN service_payments sp ON sp.id = pa.payment_id
        LEFT JOIN entities e ON e.code = pa.beneficiary_entity_code
        WHERE COALESCE(pa.applied_at, pa.created_at) >= $1
          AND COALESCE(pa.applied_at, pa.created_at) < $2
          AND ($3::text IS NULL OR pa.beneficiary_entity_code = $3)
        GROUP BY 1, 2, 3
        ORDER BY 1, 3
    """, start, end, beneficiary)
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        b = out.setdefault(r["beneficiary"], {
            "beneficiary_entity_code": r["beneficiary"],
            "beneficiary_name": r["beneficiary_name"],
            "received": 0.0, "principal_received": 0.0, "penalty_received": 0.0,
            "payments_received": 0, "in_flight": 0.0, "payments_in_flight": 0,
            "by_collector": [],
        })
        received = float(r["principal_received"]) + float(r["penalty_received"])
        b["received"] += received
        b["principal_received"] += float(r["principal_received"])
        b["penalty_received"] += float(r["penalty_received"])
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
    """Amounts to transfer per beneficiary per period: allocations of completed
    payments, net of what the beneficiary collected itself (collector = beneficiary).
    Collector = the frozen service_payments.collector_entity_code (F2), else
    entity_code for rows older than migration 356."""
    if period not in PERIODS:
        raise ValueError("INVALID_PERIOD")
    rows = await db.fetch("""
        SELECT date_trunc($4, pa.applied_at AT TIME ZONE 'UTC')::date AS period_start,
               pa.beneficiary_entity_code AS beneficiary,
               COALESCE(e.name, pa.beneficiary_entity_code) AS beneficiary_name,
               COUNT(DISTINCT pa.payment_id) AS payments,
               COUNT(*) AS allocations,
               COALESCE(SUM(pa.amount), 0) AS principal,
               COALESCE(SUM(pa.penalty_amount), 0) AS penalty,
               COALESCE(SUM(pa.amount + pa.penalty_amount), 0) AS total,
               COALESCE(SUM(pa.amount + pa.penalty_amount)
                        FILTER (WHERE COALESCE(sp.collector_entity_code, sp.entity_code) = pa.beneficiary_entity_code), 0)
                   AS collected_directly,
               COALESCE(SUM(pa.amount + pa.penalty_amount)
                        FILTER (WHERE COALESCE(sp.collector_entity_code, sp.entity_code) <> pa.beneficiary_entity_code), 0)
                   AS to_transfer,
               array_agg(DISTINCT COALESCE(sp.collector_entity_code, sp.entity_code)) AS collectors
        FROM payment_allocations pa
        JOIN service_payments sp ON sp.id = pa.payment_id
        LEFT JOIN entities e ON e.code = pa.beneficiary_entity_code
        WHERE pa.applied_at IS NOT NULL
          AND sp.workflow_status::text = 'completed'
          AND pa.applied_at >= $1 AND pa.applied_at < $2
          AND ($3::text IS NULL OR pa.beneficiary_entity_code = $3)
        GROUP BY 1, 2, 3
        ORDER BY 1, 2
    """, start, end, beneficiary, period)
    return [
        {
            "period_start": r["period_start"].isoformat(),
            "beneficiary_entity_code": r["beneficiary"],
            "beneficiary_name": r["beneficiary_name"],
            "payments": r["payments"],
            "allocations": r["allocations"],
            "principal": _num(r["principal"]),
            "penalty": _num(r["penalty"]),
            "total": _num(r["total"]),
            "collected_directly": _num(r["collected_directly"]),
            "to_transfer": _num(r["to_transfer"]),
            "collectors": sorted(c for c in (r["collectors"] or []) if c),
        }
        for r in rows
    ]
