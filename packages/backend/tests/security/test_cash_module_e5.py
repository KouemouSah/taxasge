"""
Phase E5 — cash statistics, analyst tools, monitoring job (no DB needed).

Covers: the exact /treasury/cash/stats contract (keys and types), scope
filtering (global, supervisor, analyst scope, site/entity/kind filters),
period validation, tool gating and fail-closed scope, monitoring job
idempotency guards and post-commit notifications, and the retirement of the
duplicate field cash SLA checks.
"""

from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from app.modules.payments.services import cash_stats_service as css
from app.modules.payments.services.cash_session_service import CashError
from app.modules.shared.services.analyst_scope import AnalystScope, ScopeDenied

APP = Path(__file__).resolve().parents[2] / "app"
MIG = Path(__file__).resolve().parents[2] / "database" / "migrations"

SITE = str(uuid4())
OWNER = str(uuid4())
SCOPED = AnalystScope(user_id=OWNER, is_admin=False, entity_codes=("TESORO",), location_id=SITE)
MAIN = AnalystScope(user_id=OWNER, is_admin=False, entity_codes=("TESORO",), location_id=None)
ADMIN = AnalystScope(user_id=OWNER, is_admin=True)


class FakeConn:
    """Records SQL; answers by SQL fingerprint."""

    def __init__(self, agents=None, monitoring=None):
        self.calls = []
        self.agents = agents or []
        self.monitoring = monitoring or {}
        self.in_tx = False
        self.events = []

    @asynccontextmanager
    async def transaction(self):
        self.in_tx = True
        try:
            yield
        finally:
            self.in_tx = False

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        if "FROM system_rules" in sql:
            return []
        if "WITH f AS" in sql:
            return self.agents
        if "SET late_notified_on" in sql:
            return self.monitoring.get("late", [])
        if "SET discrepancy_escalated_at" in sql:
            return self.monitoring.get("escalated", [])
        if "auto_cancelled_empty" in sql:
            return self.monitoring.get("stale", [])
        if "GROUP BY 1, 2, 3" in sql:  # by_site
            return [{"site_id": uuid4(), "site_name": "MALABO II", "entity_code": "TESORO",
                     "unremitted": Decimal("1500"), "booked": Decimal("9000.5"),
                     "variance_total": Decimal("-500"), "discrepancy": 1}]
        if "WITH lines AS" in sql:  # by_beneficiary
            return [{"entity_code": "AYUNTAMIENTO", "amount": Decimal("3000")}]
        if "AS day" in sql:  # daily
            return [{"day": date(2026, 12, 18), "booked": Decimal("9000.5"),
                     "variance": Decimal("-500")}]
        return []

    async def fetchrow(self, sql, *args):
        self.calls.append((sql, args))
        if "s_open" in sql:
            return {"s_open": 2, "s_closed": 1, "s_remitted": 1, "s_discrepancy": 1,
                    "s_booked": 4, "s_clean": 3, "cash_booked": Decimal("9000.5"),
                    "checks_booked": Decimal("30000"), "variance_total": Decimal("-500"),
                    "variance_abs": Decimal("500"), "avg_delay": Decimal("7.26"),
                    "unremitted": Decimal("1500"), "remitted_pending": Decimal("2000")}
        if "to_count" in sql:
            return {"unremitted": None, "to_count": None, "discrepancy": 0,
                    "variance_abs": None, "booked": None}
        return None

    async def fetchval(self, sql, *args):
        self.calls.append((sql, args))
        return None


def _agent_row(blocked=True):
    return {"agent_id": uuid4(), "agent_name": "Agente Uno", "kind": "counter",
            "unremitted": Decimal("1500"), "oldest_hours": Decimal("30.5"),
            "variance_total": Decimal("0"), "booked": 2, "blocked": blocked,
            "blocked_total": 1 if blocked else 0}


# --------------------------------------------------------------- contract

@pytest.mark.asyncio
async def test_stats_contract_exact_keys_and_types():
    conn = FakeConn(agents=[_agent_row()])
    out = await css.CashStatsService.stats(
        conn, scope_fn=css.no_scope, date_from=date(2026, 12, 1), date_to=date(2026, 12, 18),
    )
    assert set(out) == {"period", "totals", "by_site", "by_agent", "by_beneficiary", "daily"}
    assert out["period"] == {"from": "2026-12-01", "to": "2026-12-18"}
    t = out["totals"]
    assert set(t) == {
        "sessions_open", "sessions_closed", "sessions_remitted", "sessions_discrepancy",
        "sessions_booked", "cash_unremitted", "cash_remitted_pending", "cash_booked",
        "checks_booked", "variance_total", "variance_abs_total", "clean_rate",
        "avg_remittance_delay_hours", "blocked_agents",
    }
    for k in ("sessions_open", "sessions_closed", "sessions_remitted",
              "sessions_discrepancy", "sessions_booked", "blocked_agents"):
        assert isinstance(t[k], int), k
    for k in ("cash_unremitted", "cash_remitted_pending", "cash_booked",
              "checks_booked", "variance_total", "variance_abs_total", "clean_rate"):
        assert isinstance(t[k], float), k
    assert t["clean_rate"] == 0.75 and t["avg_remittance_delay_hours"] == 7.3
    assert t["blocked_agents"] == 1 and t["cash_booked"] == 9000.5
    assert set(out["by_site"][0]) == {"site_id", "site_name", "entity_code", "cash_unremitted",
                                      "cash_booked", "variance_total", "sessions_discrepancy"}
    a = out["by_agent"][0]
    assert set(a) == {"agent_id", "agent_name", "kind", "cash_unremitted",
                      "oldest_unremitted_hours", "variance_total", "sessions_booked", "blocked"}
    assert a["blocked"] is True and isinstance(a["oldest_unremitted_hours"], float)
    assert out["by_beneficiary"] == [{"entity_code": "AYUNTAMIENTO", "amount_booked": 3000.0}]
    assert out["daily"] == [{"date": "2026-12-18", "cash_booked": 9000.5, "variance_total": -500.0}]


@pytest.mark.asyncio
async def test_clean_rate_zero_and_delay_null_without_booked_sessions():
    conn = FakeConn()

    async def fetchrow(sql, *args):
        return {k: None for k in ("cash_booked", "checks_booked", "variance_total",
                                  "variance_abs", "avg_delay", "unremitted",
                                  "remitted_pending")} | {
            "s_open": 0, "s_closed": 0, "s_remitted": 0, "s_discrepancy": 0,
            "s_booked": 0, "s_clean": 0}
    conn.fetchrow = fetchrow
    out = await css.CashStatsService.stats(conn, scope_fn=css.no_scope)
    assert out["totals"]["clean_rate"] == 0.0
    assert out["totals"]["avg_remittance_delay_hours"] is None
    assert out["totals"]["blocked_agents"] == 0 and out["by_agent"] == []


@pytest.mark.parametrize("d_from,d_to", [
    (date(2026, 12, 10), date(2026, 12, 1)),
    (date(2025, 1, 1), date(2026, 12, 31)),
])
def test_invalid_period_is_coded(d_from, d_to):
    with pytest.raises(CashError) as e:
        css.resolve_period(d_from, d_to)
    assert e.value.code == "CASH_INVALID_PERIOD"


def test_default_period_is_last_30_days():
    d_from, d_to = css.resolve_period(None, None)
    assert d_to == date.today() and (d_to - d_from).days == 29


# --------------------------------------------------------------- scope

def test_scope_functions():
    p = []
    assert css.no_scope(p) == "" and p == []

    uid = uuid4()
    p = [1, 2]
    sql = css.supervisor_scope(uid)(p)
    assert "sup.user_id = $3::uuid" in sql and "sup.is_supervisor" in sql and p[-1] == uid

    p = [1, 2]
    sql = css.analyst_scope(SCOPED)(p)
    assert "cs.entity_code = ANY($3::text[])" in sql
    assert "cs.treasury_location_id = $4::uuid" in sql and p[2:] == [["TESORO"], SITE]

    p = []
    assert css.analyst_scope(MAIN)(p).count("$") == 1
    p = []
    assert css.analyst_scope(ADMIN)(p) == "" and p == []


@pytest.mark.asyncio
async def test_every_stats_query_carries_scope_and_filters():
    uid, site = uuid4(), uuid4()
    conn = FakeConn()
    await css.CashStatsService.stats(
        conn, scope_fn=css.supervisor_scope(uid), site_id=site,
        entity_code="TESORO", kind="field",
    )
    data_calls = [(s, a) for s, a in conn.calls if "FROM system_rules" not in s]
    assert len(data_calls) == 5  # totals, agents, sites, beneficiaries, daily — no N+1
    for sql, args in data_calls:
        assert "sup.user_id" in sql, sql[:80]
        assert "cs.treasury_location_id = $" in sql and site in args
        assert "cs.entity_code = $" in sql and "TESORO" in args
        assert "cs.kind = $" in sql and "field" in args


@pytest.mark.asyncio
async def test_unknown_kind_is_ignored_not_injected():
    conn = FakeConn()
    await css.CashStatsService.stats(conn, scope_fn=css.no_scope, kind="x' OR 1=1 --")
    assert all("OR 1=1" not in s for s, _ in conn.calls)


def test_route_permission_and_global_rule():
    src = (APP / "modules/payments/api/cash_routes.py").read_text(encoding="utf-8")
    i = src.index('@router.get("/stats")')
    block = src[i:i + 1400]
    assert 'permission_required("cash_report.view")' in block
    assert "supervisor_scope(" in block and "no_scope" in block
    g = src[src.index("async def _has_global_cash_view"):i]
    assert '"treasury.view_all"' in g and "is_global" in g and "return False" in g


def test_agents_limit_capped_and_risk_sorted():
    src = (APP / "modules/payments/services/cash_stats_service.py").read_text(encoding="utf-8")
    assert "MAX_AGENTS = 200" in src
    assert "ORDER BY r.blocked DESC, r.oldest_hours DESC NULLS LAST" in src
    # Same block rule as CashSessionService.block_status (lift honoured).
    assert "cash_block_lifts" in src and "lifted_until > NOW()" in src


# --------------------------------------------------------------- overview

def test_supervisor_overview_has_additive_cash_block():
    src = (APP / "modules/service_requests/api/admin_routes.py").read_text(encoding="utf-8")
    assert '"cash": cash_block,' in src and "async def q_cash()" in src
    assert "treasury:supervisor_overview:v3:" in src
    assert "CashStatsService.compact(" in src


@pytest.mark.asyncio
async def test_compact_block_keys():
    out = await css.CashStatsService.compact(FakeConn(), site_id=uuid4(), days=30)
    assert set(out) == {"cash_unremitted", "cash_to_count", "sessions_discrepancy",
                        "variance_abs_total", "cash_booked", "blocked_agents", "period_days"}
    assert out["period_days"] == 30 and out["cash_unremitted"] == 0.0


# --------------------------------------------------------------- analyst tools

@pytest.mark.asyncio
@pytest.mark.parametrize("name", [
    "get_cash_overview", "get_unremitted_cash_by_agent", "get_cash_variances",
    "get_blocked_agents",
])
async def test_cash_tools_fail_closed_without_scope(name):
    from app.modules.shared.services.supervisor_cash_tools import CASH_FUNCTION_MAP

    with pytest.raises(ScopeDenied):
        await CASH_FUNCTION_MAP[name](FakeConn())


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [
    "get_cash_overview", "get_unremitted_cash_by_agent", "get_cash_variances",
    "get_blocked_agents",
])
async def test_cash_tools_scoped_to_entity_and_site(name):
    from app.modules.shared.services.supervisor_cash_tools import CASH_FUNCTION_MAP

    conn = FakeConn()
    await CASH_FUNCTION_MAP[name](conn, _scope=SCOPED, entity_code="AYUNTAMIENTO", days="99999")
    data = [(s, a) for s, a in conn.calls if "FROM system_rules" not in s]
    assert data
    for sql, args in data:
        assert "cs.entity_code = ANY(" in sql and ["TESORO"] in args
        assert "cs.treasury_location_id = $" in sql and SITE in args
        assert "AYUNTAMIENTO" not in str(args)


@pytest.mark.asyncio
async def test_variances_tool_clamps_model_arguments():
    from app.modules.shared.services.supervisor_cash_tools import get_cash_variances

    conn = FakeConn()
    await get_cash_variances(conn, _scope=SCOPED, days="99999", limit=10_000)
    sql, args = conn.calls[0]
    assert args[-1] == 50
    assert (args[1] - args[0]).days == 365


def test_registry_cash_group_and_treasury_tools():
    from app.modules.shared.services.tool_registry import (
        ToolRegistry, _register_supervisor, _register_treasury, supervisor_tool_groups,
    )

    names = {"get_cash_overview", "get_unremitted_cash_by_agent",
             "get_cash_variances", "get_blocked_agents"}
    registry = ToolRegistry()
    _register_supervisor(registry)
    ts = registry.get("supervisor")
    assert set(ts.tool_groups["cash"][1]) == names
    assert "cash" in supervisor_tool_groups({"collects_payments": True, "workflow_codes": []})
    assert "cash" in supervisor_tool_groups({"workflow_codes": ["INSPECCION_OMS"]})
    assert "cash" not in supervisor_tool_groups({"workflow_codes": ["PASAPORTE"]})

    _register_treasury(registry)
    tr = registry.get("treasury")
    assert names <= set(tr.function_map)


def test_tools_have_no_hardcoded_entity():
    src = (APP / "modules/shared/services/supervisor_cash_tools.py").read_text(encoding="utf-8")
    for code in ("AYUNTAMIENTO", "CAMARA", "TESORO"):
        assert f"'{code}'" not in src and f'"{code}"' not in src


# --------------------------------------------------------------- monitoring job

@pytest.mark.asyncio
async def test_monitoring_guards_make_it_idempotent():
    conn = FakeConn()
    stats = await css.CashStatsService.run_monitoring(conn)
    assert stats == {"late_sessions": 0, "late_notifications": 0, "escalated": 0,
                     "escalation_notifications": 0, "stale_cancelled": 0}
    sqls = {s for s, _ in conn.calls}
    late = next(s for s in sqls if "SET late_notified_on" in s)
    assert "late_notified_on IS NULL OR cs.late_notified_on < CURRENT_DATE" in late
    assert "NOT cs.is_historical" in late and "cs.status IN ('open', 'closed')" in late
    esc = next(s for s in sqls if "SET discrepancy_escalated_at" in s)
    assert "discrepancy_escalated_at IS NULL" in esc and "status = 'discrepancy'" in esc
    stale = next(s for s in sqls if "auto_cancelled_empty" in s)
    assert "payments_count = 0" in stale and "opening_float = 0" in stale
    assert "NOT EXISTS (SELECT 1 FROM cash_session_payments" in stale
    assert "status = 'open'" in stale


@pytest.mark.asyncio
async def test_monitoring_notifies_after_commit_once_per_returned_row(monkeypatch):
    sid_late, sid_esc = uuid4(), uuid4()
    conn = FakeConn(monitoring={
        "late": [{"id": sid_late, "hours": Decimal("30")}],
        "escalated": [{"id": sid_esc, "hours": Decimal("26")}],
        "stale": [{"id": uuid4()}],
    })
    published = []

    async def fake_publish(c, event, session_id, targets, extra=None):
        published.append((event, session_id, tuple(targets), extra, c.in_tx))
        return 2

    monkeypatch.setattr(css.CashRemittanceService, "publish", staticmethod(fake_publish))
    stats = await css.CashStatsService.run_monitoring(conn)
    assert stats["late_sessions"] == 1 and stats["late_notifications"] == 2
    assert stats["escalated"] == 1 and stats["escalation_notifications"] == 2
    assert stats["stale_cancelled"] == 1
    assert published == [
        ("CASH_REMITTANCE_LATE", sid_late, ("agent", "site"), {"hours_late": 30}, False),
        ("CASH_VARIANCE_DETECTED", sid_esc, ("escalation",),
         {"hours_late": 26, "escalation": True}, False),
    ]

    # Second run: the guarded UPDATEs return nothing → no duplicate.
    conn.monitoring = {}
    published.clear()
    stats = await css.CashStatsService.run_monitoring(conn)
    assert published == [] and not any(stats.values())


def test_scheduler_job_registered_with_advisory_lock():
    src = (APP / "core/scheduler.py").read_text(encoding="utf-8")
    assert '"cash-monitoring",' in src and "self._cash_monitoring" in src
    body = src[src.index("async def _cash_monitoring"):]
    body = body[:body.index("async def _receipt_pdf_regeneration")]
    assert "pg_try_advisory_lock(hashtext('cash-monitoring'))" in body
    assert "pg_advisory_unlock(hashtext('cash-monitoring'))" in body
    assert "finally:" in body


def test_migration_353_idempotent_and_retires_field_cash_rules():
    sql = (MIG / "353_cash_monitoring.sql").read_text(encoding="utf-8")
    assert "ADD COLUMN IF NOT EXISTS late_notified_on" in sql
    assert "ADD COLUMN IF NOT EXISTS discrepancy_escalated_at" in sql
    assert "WHERE NOT EXISTS (SELECT 1 FROM system_rules s WHERE s.rule_code = v.code)" in sql
    assert "'FIELD_CASH_SLA_WARNING_HOURS', 'FIELD_CASH_SLA_ESCALATION_DAYS'" in sql


# --------------------------------------------------------------- no double notification

def test_field_sla_no_longer_checks_field_cash():
    src = (APP / "modules/inspections/services/field_sla_service.py").read_text(encoding="utf-8")
    assert "_check_unreconciled_cash" not in src and "_check_cash_escalations" not in src
    assert "FIELD_CASH_SLA" not in src.split('"""', 2)[2]  # code, not the docstring
    sched = (APP / "core/scheduler.py").read_text(encoding="utf-8")
    assert "cash_warnings_sent" not in sched and "cash_escalations_sent" not in sched


def test_field_collections_tool_uses_cash_threshold_not_dead_flag():
    src = (APP / "modules/shared/services/supervisor_collection_tools.py").read_text(encoding="utf-8")
    assert "field_sla_warning_sent" not in src
    assert "CASH_MAX_UNREMITTED_HOURS_FIELD" in src


def test_late_event_carries_hours_late_template_variable():
    from app.modules.communications.handlers import notification_handler as nh

    assert "hours_late" in nh._CASH_KEYS
    src = (APP / "modules/payments/services/cash_remittance_service.py").read_text(encoding="utf-8")
    assert "**(extra or {})," in src

