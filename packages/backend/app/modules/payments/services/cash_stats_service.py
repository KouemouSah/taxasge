"""
Cash module statistics and monitoring (phase E5).

Statistics (GET /treasury/cash/stats, supervisor overview block, analyst
tools) are computed from `cash_sessions` / `cash_session_payments` only —
no N+1, a handful of aggregate queries on the 351/352 indexes, built for
100+ agents.

Two kinds of figures, on purpose:
  * PERIOD figures (business_date within [from, to]): session counts by
    status, booked cash/cheques, variances, clean rate, remittance delay,
    daily series, per-beneficiary amounts;
  * LIVE figures (whatever the period, the risk right now): cash not yet
    remitted (open/closed sessions), remitted-but-not-booked amount, oldest
    unremitted session per agent, blocked agents.

Historical sessions (migration 351 backfill, no real count) only count in
the money totals (cash/cheques booked, beneficiaries, daily), never in the
session counts, variances, clean rate or delays.

Scope is injected by the caller as a function that appends its parameters
and returns an SQL fragment on alias `cs` (route: supervisor scope of the
remittance queue or global; analyst tools: AnalystScope).

Monitoring (`run_monitoring`, hourly scheduler job under an advisory lock):
late remittances (once per session per day), escalation of unresolved
discrepancies (once), cancellation of stale empty sessions. Every
transition is a guarded UPDATE … RETURNING, so a second run — or a second
instance — finds nothing to do.
"""

import logging
from datetime import date, timedelta
from typing import Any, Callable, Dict, List, Optional

from app.modules.payments.services.cash_remittance_service import CashRemittanceService
from app.modules.payments.services.cash_session_service import (
    CashError,
    CashSessionService,
)

logger = logging.getLogger(__name__)

MAX_PERIOD_DAYS = 366
DEFAULT_PERIOD_DAYS = 30
MAX_AGENTS = 200

# Appends its params to the list and returns " AND …" on alias cs.
ScopeFn = Callable[[List[Any]], str]


def _f(value: Any) -> float:
    if value is None:
        return 0.0
    return round(float(value), 2)


def resolve_period(date_from: Optional[date], date_to: Optional[date]) -> tuple:
    date_to = date_to or date.today()
    date_from = date_from or (date_to - timedelta(days=DEFAULT_PERIOD_DAYS - 1))
    if date_from > date_to or (date_to - date_from).days >= MAX_PERIOD_DAYS:
        raise CashError("CASH_INVALID_PERIOD")
    return date_from, date_to


def no_scope(_params: List[Any]) -> str:
    return ""


def supervisor_scope(user_id) -> ScopeFn:
    """Same scope as the remittance queue (cash_remittance_service.scope_sql)."""
    def fn(params: List[Any]) -> str:
        params.append(user_id)
        return " AND " + CashRemittanceService.scope_sql(f"${len(params)}::uuid")
    return fn


def analyst_scope(scope) -> ScopeFn:
    """AnalystScope (server-injected) → entity + site of the session."""
    def fn(params: List[Any]) -> str:
        e_sql, e_params = scope.entity_clause("cs.entity_code", len(params))
        params.extend(e_params)
        s_sql, s_params = scope.site_clause("cs.treasury_location_id", len(params))
        params.extend(s_params)
        return e_sql + s_sql
    return fn


def _filters(params: List[Any], scope_fn: ScopeFn, site_id=None,
             entity_code: Optional[str] = None, kind: Optional[str] = None) -> str:
    sql = scope_fn(params)
    if site_id:
        params.append(site_id)
        sql += f" AND cs.treasury_location_id = ${len(params)}::uuid"
    if entity_code:
        params.append(entity_code)
        sql += f" AND cs.entity_code = ${len(params)}"
    if kind in ("counter", "field"):
        params.append(kind)
        sql += f" AND cs.kind = ${len(params)}"
    return sql


class CashStatsService:
    """Stateless; every method takes the caller's connection."""

    # ---------------------------------------------------------- full stats
    @staticmethod
    async def stats(conn, *, scope_fn: ScopeFn, date_from: Optional[date] = None,
                    date_to: Optional[date] = None, site_id=None,
                    entity_code: Optional[str] = None,
                    kind: Optional[str] = None) -> Dict[str, Any]:
        d_from, d_to = resolve_period(date_from, date_to)
        cfg = await CashSessionService.settings(conn)

        # -- totals (period + live) in one statement
        p: List[Any] = [d_from, d_to]
        flt = _filters(p, scope_fn, site_id, entity_code, kind)
        t = await conn.fetchrow(f"""
            WITH per AS (
                SELECT cs.* FROM cash_sessions cs
                WHERE cs.status <> 'cancelled'
                  AND cs.business_date BETWEEN $1 AND $2 {flt}
            ), live AS (
                SELECT cs.* FROM cash_sessions cs
                WHERE NOT cs.is_historical
                  AND cs.status IN ('open', 'closed', 'remitted', 'discrepancy') {flt}
            )
            SELECT
              (SELECT COUNT(*) FILTER (WHERE NOT is_historical AND status = 'open')        FROM per) AS s_open,
              (SELECT COUNT(*) FILTER (WHERE NOT is_historical AND status = 'closed')      FROM per) AS s_closed,
              (SELECT COUNT(*) FILTER (WHERE NOT is_historical AND status = 'remitted')    FROM per) AS s_remitted,
              (SELECT COUNT(*) FILTER (WHERE NOT is_historical AND status = 'discrepancy') FROM per) AS s_discrepancy,
              (SELECT COUNT(*) FILTER (WHERE NOT is_historical AND status = 'booked')      FROM per) AS s_booked,
              (SELECT COUNT(*) FILTER (WHERE NOT is_historical AND status = 'booked'
                                         AND COALESCE(variance, 0) = 0)                    FROM per) AS s_clean,
              (SELECT SUM(expected_cash)  FILTER (WHERE status = 'booked') FROM per) AS cash_booked,
              (SELECT SUM(expected_check) FILTER (WHERE status = 'booked') FROM per) AS checks_booked,
              (SELECT SUM(variance) FILTER (WHERE NOT is_historical
                        AND status IN ('booked', 'discrepancy')) FROM per) AS variance_total,
              (SELECT SUM(ABS(variance)) FILTER (WHERE NOT is_historical
                        AND status IN ('booked', 'discrepancy')) FROM per) AS variance_abs,
              (SELECT AVG(EXTRACT(EPOCH FROM (remitted_at - opened_at)) / 3600)
                        FILTER (WHERE NOT is_historical AND remitted_at IS NOT NULL) FROM per) AS avg_delay,
              (SELECT SUM(expected_cash + expected_check)
                        FILTER (WHERE status IN ('open', 'closed')) FROM live) AS unremitted,
              (SELECT SUM(expected_cash + expected_check)
                        FILTER (WHERE status IN ('remitted', 'discrepancy')) FROM live) AS remitted_pending
        """, *p)

        by_agent, blocked_agents = await CashStatsService._agents(
            conn, cfg, scope_fn, d_from, d_to, site_id, entity_code, kind, limit=MAX_AGENTS,
        )

        # -- per site (live unremitted + period figures)
        p = [d_from, d_to]
        flt = _filters(p, scope_fn, site_id, entity_code, kind)
        sites = await conn.fetch(f"""
            SELECT cs.treasury_location_id AS site_id,
                   COALESCE(el.location_name, cs.entity_code) AS site_name,
                   cs.entity_code,
                   SUM(cs.expected_cash + cs.expected_check) FILTER (
                       WHERE NOT cs.is_historical AND cs.status IN ('open', 'closed')) AS unremitted,
                   SUM(cs.expected_cash) FILTER (
                       WHERE cs.status = 'booked' AND cs.business_date BETWEEN $1 AND $2) AS booked,
                   SUM(cs.variance) FILTER (
                       WHERE NOT cs.is_historical AND cs.status IN ('booked', 'discrepancy')
                         AND cs.business_date BETWEEN $1 AND $2) AS variance_total,
                   COUNT(*) FILTER (
                       WHERE NOT cs.is_historical AND cs.status = 'discrepancy'
                         AND cs.business_date BETWEEN $1 AND $2) AS discrepancy
            FROM cash_sessions cs
            LEFT JOIN entity_locations el ON el.id = cs.treasury_location_id
            WHERE cs.status <> 'cancelled'
              AND (cs.business_date BETWEEN $1 AND $2
                   OR (NOT cs.is_historical AND cs.status IN ('open', 'closed'))) {flt}
            GROUP BY 1, 2, 3
            ORDER BY unremitted DESC NULLS LAST, booked DESC NULLS LAST
        """, *p)

        # -- per beneficiary: booked ledger lines (signed, reversals
        # included) split pro rata of the payment allocations (licence
        # single payments, phase L2); other payments → collecting entity.
        p = [d_from, d_to]
        flt = _filters(p, scope_fn, site_id, entity_code, kind)
        benef = await conn.fetch(f"""
            WITH lines AS (
                SELECT l.amount AS line_amount, sp.id AS payment_id,
                       sp.entity_code AS collector
                FROM cash_sessions cs
                JOIN cash_session_payments l ON l.session_id = cs.id
                JOIN service_payments sp ON sp.id = l.payment_id
                WHERE cs.status = 'booked' AND cs.business_date BETWEEN $1 AND $2 {flt}
            ), alloc AS (
                SELECT pa.payment_id, pa.beneficiary_entity_code AS beneficiary,
                       (pa.amount + COALESCE(pa.penalty_amount, 0)) AS part,
                       SUM(pa.amount + COALESCE(pa.penalty_amount, 0))
                           OVER (PARTITION BY pa.payment_id) AS whole
                FROM payment_allocations pa
                WHERE pa.payment_id IN (SELECT payment_id FROM lines)
            )
            SELECT COALESCE(a.beneficiary, li.collector) AS entity_code,
                   ROUND(SUM(CASE WHEN a.payment_id IS NULL OR COALESCE(a.whole, 0) = 0
                                  THEN li.line_amount
                                  ELSE li.line_amount * a.part / a.whole END), 2) AS amount
            FROM lines li
            LEFT JOIN alloc a ON a.payment_id = li.payment_id
            GROUP BY 1
            ORDER BY 2 DESC
        """, *p)

        # -- daily series
        p = [d_from, d_to]
        flt = _filters(p, scope_fn, site_id, entity_code, kind)
        daily = await conn.fetch(f"""
            SELECT cs.business_date AS day,
                   SUM(cs.expected_cash) FILTER (WHERE cs.status = 'booked') AS booked,
                   SUM(cs.variance) FILTER (WHERE NOT cs.is_historical
                                              AND cs.status IN ('booked', 'discrepancy')) AS variance
            FROM cash_sessions cs
            WHERE cs.status <> 'cancelled' AND cs.business_date BETWEEN $1 AND $2 {flt}
            GROUP BY 1 ORDER BY 1
        """, *p)

        booked = int(t["s_booked"] or 0)
        return {
            "period": {"from": d_from.isoformat(), "to": d_to.isoformat()},
            "totals": {
                "sessions_open": int(t["s_open"] or 0),
                "sessions_closed": int(t["s_closed"] or 0),
                "sessions_remitted": int(t["s_remitted"] or 0),
                "sessions_discrepancy": int(t["s_discrepancy"] or 0),
                "sessions_booked": booked,
                "cash_unremitted": _f(t["unremitted"]),
                # Amount remitted to a supervisor and not booked yet (the
                # contract kept this key name).
                "cash_remitted_pending": _f(t["remitted_pending"]),
                "cash_booked": _f(t["cash_booked"]),
                "checks_booked": _f(t["checks_booked"]),
                "variance_total": _f(t["variance_total"]),
                "variance_abs_total": _f(t["variance_abs"]),
                # 0.0 when nothing was booked: read with sessions_booked.
                "clean_rate": round(int(t["s_clean"] or 0) / booked, 4) if booked else 0.0,
                "avg_remittance_delay_hours": (
                    round(float(t["avg_delay"]), 1) if t["avg_delay"] is not None else None
                ),
                "blocked_agents": blocked_agents,
            },
            "by_site": [{
                "site_id": str(r["site_id"]) if r["site_id"] else None,
                "site_name": r["site_name"],
                "entity_code": r["entity_code"],
                "cash_unremitted": _f(r["unremitted"]),
                "cash_booked": _f(r["booked"]),
                "variance_total": _f(r["variance_total"]),
                "sessions_discrepancy": int(r["discrepancy"] or 0),
            } for r in sites],
            "by_agent": by_agent,
            "by_beneficiary": [
                {"entity_code": r["entity_code"], "amount_booked": _f(r["amount"])}
                for r in benef
            ],
            "daily": [{
                "date": r["day"].isoformat(),
                "cash_booked": _f(r["booked"]),
                "variance_total": _f(r["variance"]),
            } for r in daily],
        }

    @staticmethod
    async def _agents(conn, cfg, scope_fn: ScopeFn, d_from: date, d_to: date,
                      site_id=None, entity_code=None, kind=None,
                      limit: int = MAX_AGENTS, blocked_only: bool = False):
        """(rows sorted by risk, number of blocked agents). Same block rule
        as CashSessionService.block_status: unremitted session older than
        the threshold, or cash held ≥ ceiling, and no active lift."""
        p: List[Any] = [
            d_from, d_to,
            float(cfg["max_hours"]["counter"]), float(cfg["max_hours"]["field"]),
            float(cfg["max_held"] or 0),
        ]
        flt = _filters(p, scope_fn, site_id, entity_code, kind)
        p.append(max(1, min(int(limit), MAX_AGENTS)))
        lim = f"${len(p)}"
        rows = await conn.fetch(f"""
            WITH f AS (
                SELECT cs.agent_id, cs.kind, cs.status, cs.business_date, cs.opened_at,
                       cs.expected_cash, cs.expected_check, cs.variance
                FROM cash_sessions cs
                WHERE NOT cs.is_historical AND cs.status <> 'cancelled'
                  AND (cs.business_date BETWEEN $1 AND $2
                       OR cs.status IN ('open', 'closed')) {flt}
            ), agg AS (
                SELECT agent_id, kind,
                       SUM(expected_cash + expected_check) FILTER (
                           WHERE status IN ('open', 'closed')) AS unremitted,
                       SUM(expected_cash) FILTER (WHERE status IN ('open', 'closed')) AS held_cash,
                       MIN(opened_at) FILTER (WHERE status IN ('open', 'closed')) AS oldest,
                       SUM(variance) FILTER (WHERE status IN ('booked', 'discrepancy')
                                               AND business_date BETWEEN $1 AND $2) AS variance_total,
                       COUNT(*) FILTER (WHERE status = 'booked'
                                          AND business_date BETWEEN $1 AND $2) AS booked
                FROM f GROUP BY agent_id, kind
            ), ranked AS (
                SELECT a.*,
                       ROUND((EXTRACT(EPOCH FROM (NOW() - a.oldest)) / 3600)::numeric, 1) AS oldest_hours,
                       (
                         (a.oldest < NOW() - make_interval(secs =>
                              (CASE a.kind WHEN 'counter' THEN $3::float8 ELSE $4::float8 END) * 3600)
                          OR ($5::float8 > 0 AND COALESCE(a.held_cash, 0) >= $5::float8))
                         AND NOT EXISTS (
                             SELECT 1 FROM cash_block_lifts bl
                             WHERE bl.agent_id = a.agent_id AND bl.kind = a.kind
                               AND bl.lifted_until > NOW())
                       ) AS blocked
                FROM agg a
            )
            SELECT r.agent_id, u.full_name AS agent_name, r.kind, r.unremitted,
                   r.oldest_hours, r.variance_total, r.booked, r.blocked,
                   (SELECT COUNT(DISTINCT agent_id) FROM ranked WHERE blocked) AS blocked_total
            FROM ranked r
            JOIN users u ON u.id = r.agent_id
            WHERE ({'r.blocked' if blocked_only else 'true'})
            ORDER BY r.blocked DESC, r.oldest_hours DESC NULLS LAST,
                     ABS(COALESCE(r.variance_total, 0)) DESC, r.unremitted DESC NULLS LAST
            LIMIT {lim}
        """, *p)
        blocked_total = int(rows[0]["blocked_total"]) if rows else 0
        return [{
            "agent_id": str(r["agent_id"]),
            "agent_name": r["agent_name"],
            "kind": r["kind"],
            "cash_unremitted": _f(r["unremitted"]),
            "oldest_unremitted_hours": (
                float(r["oldest_hours"]) if r["oldest_hours"] is not None else None
            ),
            "variance_total": _f(r["variance_total"]),
            "sessions_booked": int(r["booked"] or 0),
            "blocked": bool(r["blocked"]),
        } for r in rows], blocked_total

    # ---------------------------------------------------------- compact block
    @staticmethod
    async def compact(conn, *, scope_fn: ScopeFn = no_scope, site_id=None,
                      days: int = 30) -> Dict[str, Any]:
        """Small live/period block for dashboards (supervisor overview)."""
        d_to = date.today()
        d_from = d_to - timedelta(days=max(1, min(int(days), MAX_PERIOD_DAYS)) - 1)
        cfg = await CashSessionService.settings(conn)
        p: List[Any] = [d_from, d_to]
        flt = _filters(p, scope_fn, site_id)
        row = await conn.fetchrow(f"""
            SELECT
              SUM(cs.expected_cash + cs.expected_check) FILTER (
                  WHERE NOT cs.is_historical AND cs.status IN ('open', 'closed')) AS unremitted,
              SUM(cs.expected_cash + cs.expected_check) FILTER (
                  WHERE NOT cs.is_historical AND cs.status IN ('remitted', 'discrepancy')) AS to_count,
              COUNT(*) FILTER (WHERE NOT cs.is_historical AND cs.status = 'discrepancy') AS discrepancy,
              SUM(ABS(cs.variance)) FILTER (
                  WHERE NOT cs.is_historical AND cs.status IN ('booked', 'discrepancy')
                    AND cs.business_date BETWEEN $1 AND $2) AS variance_abs,
              SUM(cs.expected_cash) FILTER (
                  WHERE cs.status = 'booked' AND cs.business_date BETWEEN $1 AND $2) AS booked
            FROM cash_sessions cs
            WHERE cs.status <> 'cancelled'
              AND (cs.business_date BETWEEN $1 AND $2
                   OR cs.status IN ('open', 'closed', 'remitted', 'discrepancy')) {flt}
        """, *p)
        _, blocked = await CashStatsService._agents(
            conn, cfg, scope_fn, d_from, d_to, site_id, limit=1, blocked_only=True,
        )
        return {
            "cash_unremitted": _f(row["unremitted"]),
            "cash_to_count": _f(row["to_count"]),
            "sessions_discrepancy": int(row["discrepancy"] or 0),
            "variance_abs_total": _f(row["variance_abs"]),
            "cash_booked": _f(row["booked"]),
            "blocked_agents": blocked,
            "period_days": (d_to - d_from).days + 1,
        }

    # ---------------------------------------------------------- monitoring job
    @staticmethod
    async def run_monitoring(conn) -> Dict[str, int]:
        """Late remittances, discrepancy escalation, stale empty sessions.
        Caller holds the advisory lock; each step is idempotent on its own."""
        cfg = await CashSessionService.settings(conn)
        stats = {"late_sessions": 0, "late_notifications": 0,
                 "escalated": 0, "escalation_notifications": 0,
                 "stale_cancelled": 0}

        async with conn.transaction():
            late = await conn.fetch("""
                UPDATE cash_sessions cs
                SET late_notified_on = CURRENT_DATE, updated_at = NOW()
                WHERE NOT cs.is_historical
                  AND cs.status IN ('open', 'closed')
                  AND (cs.payments_count > 0 OR cs.opening_float > 0)
                  AND cs.opened_at < NOW() - make_interval(secs =>
                        (CASE cs.kind WHEN 'counter' THEN $1::float8 ELSE $2::float8 END) * 3600)
                  AND (cs.late_notified_on IS NULL OR cs.late_notified_on < CURRENT_DATE)
                RETURNING cs.id,
                          ROUND((EXTRACT(EPOCH FROM (NOW() - cs.opened_at)) / 3600)::numeric) AS hours
            """, float(cfg["max_hours"]["counter"]), float(cfg["max_hours"]["field"]))

            escalated = await conn.fetch("""
                UPDATE cash_sessions cs
                SET discrepancy_escalated_at = NOW(), updated_at = NOW()
                WHERE NOT cs.is_historical
                  AND cs.status = 'discrepancy'
                  AND cs.discrepancy_escalated_at IS NULL
                  AND COALESCE(cs.escalated_at, cs.counted_at) < NOW() - make_interval(secs => $1::float8 * 3600)
                RETURNING cs.id,
                          ROUND((EXTRACT(EPOCH FROM (NOW() - COALESCE(cs.escalated_at, cs.counted_at))) / 3600)::numeric) AS hours
            """, float(cfg["discrepancy_escalation_hours"]))

            # Empty and without float: no cash at stake, but it would block
            # its agent after the threshold. payments_count is maintained by
            # the ledger trigger in the same transaction as an attach, and the
            # row lock re-checks it, so a concurrent attach wins.
            stale = await conn.fetch("""
                UPDATE cash_sessions cs
                SET status = 'cancelled', closed_at = NOW(), updated_at = NOW(),
                    notes = CONCAT_WS(' | ', NULLIF(cs.notes, ''), 'auto_cancelled_empty')
                WHERE NOT cs.is_historical
                  AND cs.status = 'open'
                  AND cs.payments_count = 0
                  AND cs.opening_float = 0
                  AND cs.opened_at < NOW() - make_interval(secs => $1::float8 * 3600)
                  AND NOT EXISTS (SELECT 1 FROM cash_session_payments l WHERE l.session_id = cs.id)
                RETURNING cs.id
            """, float(cfg["stale_empty_hours"]))

        stats["late_sessions"] = len(late)
        stats["escalated"] = len(escalated)
        stats["stale_cancelled"] = len(stale)
        # Notifications after commit (never inside the transaction).
        for r in late:
            stats["late_notifications"] += await CashRemittanceService.publish(
                conn, "CASH_REMITTANCE_LATE", r["id"], ["agent", "site"],
                extra={"hours_late": int(r["hours"] or 0)},
            )
        for r in escalated:
            stats["escalation_notifications"] += await CashRemittanceService.publish(
                conn, "CASH_VARIANCE_DETECTED", r["id"], ["escalation"],
                extra={"hours_late": int(r["hours"] or 0), "escalation": True},
            )
        return stats
