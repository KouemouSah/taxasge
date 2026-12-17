"""
Phase B — treasury analyst tools take their authorization ONLY from the
server-built AnalystScope (`_scope`).

For every tool of FUNCTION_MAP and for generate_briefing:
1. no `_scope` (or only the legacy `_entity_code` kwargs) → ScopeDenied, before any SQL;
2. non-admin scope → every query on service_payments / payment_anomalies /
   payment_validation_audit / bank_transactions carries the scope's entity
   list (and the site when the caller is on a satellite site), and the
   number of $n placeholders matches the number of arguments;
3. admin scope → no entity parameter at all.
"""

import re

import pytest

from app.modules.service_requests.services import treasury_analyst_service as tas
from app.modules.shared.services.analyst_scope import AnalystScope, ScopeDenied

LOCATION = "11111111-1111-1111-1111-111111111111"
SCOPED_TABLES = (
    "service_payments",
    "payment_anomalies",
    "payment_validation_audit",
    "bank_transactions",
)


class _Row(dict):
    """Record stand-in: every missing column reads as 0."""

    def __getitem__(self, key):
        return dict.get(self, key, 0)


class FakeConn:
    def __init__(self):
        self.calls = []

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        return []

    async def fetchrow(self, sql, *args):
        self.calls.append((sql, args))
        return _Row()

    async def fetchval(self, sql, *args):
        self.calls.append((sql, args))
        return 0


def _placeholders(sql: str) -> int:
    nums = {int(n) for n in re.findall(r"\$(\d+)", sql)}
    return max(nums) if nums else 0


def _non_admin(location=None):
    return AnalystScope(user_id="u1", is_admin=False, entity_codes=("TESORO",), location_id=location)


def _admin():
    return AnalystScope(user_id="u0", is_admin=True)


TOOLS = sorted(tas.FUNCTION_MAP.items())


@pytest.mark.asyncio
@pytest.mark.parametrize("name,fn", TOOLS, ids=[n for n, _ in TOOLS])
async def test_tool_without_scope_is_denied(name, fn):
    db = FakeConn()
    with pytest.raises(ScopeDenied):
        await fn(db)
    # the legacy loose kwargs must not open a global view either
    with pytest.raises(ScopeDenied):
        await fn(db, _entity_code="TESORO", _is_main_office=True)
    assert db.calls == [], "no SQL may run before the scope is checked"


@pytest.mark.asyncio
@pytest.mark.parametrize("location", [None, LOCATION], ids=["main-office", "satellite"])
@pytest.mark.parametrize("name,fn", TOOLS, ids=[n for n, _ in TOOLS])
async def test_tool_queries_carry_scope(name, fn, location):
    db = FakeConn()
    await fn(db, _scope=_non_admin(location))
    scoped = [(s, a) for s, a in db.calls if any(t in s for t in SCOPED_TABLES)]
    assert scoped, f"{name}: no scoped query issued"
    for sql, args in db.calls:
        assert _placeholders(sql) == len(args), f"{name}: placeholders/args mismatch\n{sql}\n{args}"
    for sql, args in scoped:
        assert ["TESORO"] in list(args), f"{name}: query not entity-scoped\n{sql}"
        assert "ANY($" in sql
        if location and "bank_transactions" not in sql:
            assert LOCATION in args, f"{name}: satellite query not site-scoped\n{sql}"


@pytest.mark.asyncio
@pytest.mark.parametrize("name,fn", TOOLS, ids=[n for n, _ in TOOLS])
async def test_admin_scope_has_no_entity_filter(name, fn):
    db = FakeConn()
    await fn(db, _scope=_admin())
    assert db.calls
    for sql, args in db.calls:
        assert _placeholders(sql) == len(args), f"{name}\n{sql}\n{args}"
        assert ["TESORO"] not in list(args)
        assert "::text[]" not in sql


@pytest.mark.asyncio
async def test_payment_site_uses_agent_profile_id_not_user_id():
    """validated_by_agent_id is a FK to agent_profiles.id (the old helper
    compared it with agent_profiles.user_id, so satellite sites saw nothing)."""
    db = FakeConn()
    await tas._get_payment_trends(db, _scope=_non_admin(LOCATION))
    sql = db.calls[0][0]
    assert "validated_by_agent_id IN (SELECT ap_site.id FROM agent_profiles" in sql
    assert "ap_s.user_id" not in sql


@pytest.mark.asyncio
async def test_anomalies_never_include_non_payment_rows_for_non_admin():
    db = FakeConn()
    await tas._get_anomaly_summary(db, _scope=_non_admin())
    for sql, _ in db.calls:
        assert "pa.entity_type = 'service_payment' AND EXISTS" in sql
        assert "!=" not in sql


@pytest.mark.asyncio
async def test_reconciliation_hides_unattributable_bank_rows_for_non_admin():
    db = FakeConn()
    result = await tas._get_reconciliation_status(db, _scope=_non_admin())
    assert result["unreconciled_count"] is None
    assert result["unreconciled_amount"] is None
    assert "JOIN service_payments sp ON sp.id = bt.service_payment_id" in db.calls[0][0]


@pytest.mark.asyncio
async def test_anomaly_details_filters_and_scope_numbering():
    db = FakeConn()
    await tas._get_anomaly_details(
        db, anomaly_type="amount_mismatch", severity="high", _scope=_non_admin(LOCATION)
    )
    sql, args = db.calls[0]
    assert args[:2] == ("amount_mismatch", "high")
    assert "ANY($3::text[])" in sql and "$4::uuid" in sql
    assert list(args[2:]) == [["TESORO"], LOCATION]


# ── generate_briefing ────────────────────────────────────────────────────


class _ConnCtx:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


class _FakeManager:
    def __init__(self, conn):
        self.conn = conn

    def get_connection(self):
        return _ConnCtx(self.conn)


@pytest.fixture
def briefing_env(monkeypatch):
    from app.database import connection

    conn = FakeConn()
    monkeypatch.setattr(connection, "db_manager", _FakeManager(conn))
    service = tas.TreasuryAnalystService()
    monkeypatch.setattr(service, "_ensure_initialized", lambda: None)
    service._model = None  # deterministic fallback (no LLM)
    return service, conn


@pytest.mark.asyncio
async def test_briefing_without_scope_is_denied(briefing_env):
    service, conn = briefing_env
    with pytest.raises(ScopeDenied):
        await service.generate_briefing(conn, context={"entity_code": "TESORO", "is_main_office": True})
    assert conn.calls == []


@pytest.mark.asyncio
async def test_briefing_queries_are_scoped(briefing_env):
    service, conn = briefing_env
    result = await service.generate_briefing(conn, context={"scope": _non_admin(LOCATION)})
    assert "briefing" in result
    assert conn.calls
    for sql, args in conn.calls:
        assert _placeholders(sql) == len(args)
        if any(t in sql for t in SCOPED_TABLES):
            assert ["TESORO"] in list(args)
            assert LOCATION in args


def test_entity_breakdowns_group_by_service_entity():
    """Decision 2026-12-17: the treasury compares the entities it collects
    for — filter on the collecting entity, group on the paid request's entity."""
    with open(tas.__file__, encoding="utf-8") as fh:
        src = fh.read()
    assert src.count("GROUP BY COALESCE(sr_e.entity_code, sp.entity_code), e.name") == 3
    assert "GROUP BY sp.entity_code" not in src
