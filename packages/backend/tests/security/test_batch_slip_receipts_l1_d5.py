"""
Phase D / D5 (2026-12-18).

1. Batch payment slip: ONE PDF + QR for a batch paid in cash/check; same
   FACILPAY format so the agent lookup resolves the batch reference;
   submitter only (same 404 unknown/foreign), 409 when nothing is pending.
2. Receipt PDF regeneration: re-renders with the EXISTING receipt number
   (never allocates), bounded attempts, one instance at a time.
3. L1: "collection" analyst tool group for supervisors whose entity runs its
   own cash desk — DB-driven gate, scoped queries, fail closed.
"""

import inspect
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.modules.payments.api import payment_routes
from app.modules.payments.services import payment_slip_service as slip
from app.modules.shared.services.analyst_scope import AnalystScope, ScopeDenied

APP = Path(__file__).resolve().parents[2] / "app"
SECRET = "unit-test-receipt-verification-secret"
OWNER = str(uuid4())
OTHER = str(uuid4())
BATCH_ID = str(uuid4())
BREF = "LOTE-2026-00042"


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setattr(slip, "_get_verification_secret", lambda: SECRET)


def _item(i, **over):
    row = {
        "payment_reference": f"PAY-{i:04d}", "total_amount": 15000, "currency": "XAF",
        "payment_method": "cash", "user_id": OWNER,
        "request_reference": f"SRV-2026-{i:05d}", "beneficiary_name": f"Persona {i}",
    }
    row.update(over)
    return row


def _batch(n=3, **over):
    data = {
        "id": BATCH_ID, "reference": BREF, "submitted_by": OWNER,
        "workflow_code": "PASAPORTE", "workflow_name": "Pasaporte",
        "first_name": "Ana", "last_name": "Obiang", "preferred_language": "es",
        "items": [_item(i) for i in range(n)],
    }
    data.update(over)
    return data


# ── 1. batch slip ────────────────────────────────────────────────────────

def test_batch_qr_resolves_to_batch_reference():
    assert slip.parse_slip_qr(slip.slip_qr_payload(BREF)) == BREF


def test_owner_is_submitter_else_single_payer():
    assert slip.batch_slip_owner_id(_batch()) == OWNER
    assert slip.batch_slip_owner_id(_batch(submitted_by=None)) == OWNER
    mixed = _batch(submitted_by=None, items=[_item(1), _item(2, user_id=OTHER)])
    assert slip.batch_slip_owner_id(mixed) is None


@pytest.fixture
def batch_env(monkeypatch):
    state = {"data": _batch()}

    async def fake_load(_db, _bid):
        return state["data"]

    async def allow(*_a, **_k):
        return True, 10

    import app.core.cache as cache_mod
    monkeypatch.setattr(slip, "load_batch_slip_data", fake_load)
    monkeypatch.setattr(slip, "generate_batch_slip_pdf", lambda data: b"%PDF-batch")
    monkeypatch.setattr(cache_mod, "check_rate_limit", allow)
    return state


@pytest.mark.asyncio
async def test_batch_owner_downloads(batch_env):
    resp = await payment_routes.download_batch_payment_slip(BATCH_ID, SimpleNamespace(id=OWNER), db=None)
    assert resp.media_type == "application/pdf" and resp.body == b"%PDF-batch"
    assert resp.headers["cache-control"] == "no-store"
    assert BREF in resp.headers["content-disposition"]


@pytest.mark.asyncio
async def test_batch_foreign_unknown_and_bad_id_same_404(batch_env):
    with pytest.raises(HTTPException) as foreign:
        await payment_routes.download_batch_payment_slip(BATCH_ID, SimpleNamespace(id=OTHER), db=None)
    batch_env["data"] = None
    with pytest.raises(HTTPException) as unknown:
        await payment_routes.download_batch_payment_slip(BATCH_ID, SimpleNamespace(id=OWNER), db=None)
    with pytest.raises(HTTPException) as bad:
        await payment_routes.download_batch_payment_slip("nope", SimpleNamespace(id=OWNER), db=None)
    assert foreign.value.status_code == unknown.value.status_code == bad.value.status_code == 404
    assert foreign.value.detail == unknown.value.detail


@pytest.mark.asyncio
async def test_batch_without_pending_payment_is_409(batch_env):
    batch_env["data"] = _batch(n=0)
    with pytest.raises(HTTPException) as exc:
        await payment_routes.download_batch_payment_slip(BATCH_ID, SimpleNamespace(id=OWNER), db=None)
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_batch_slip_rate_limited(batch_env, monkeypatch):
    import app.core.cache as cache_mod

    async def deny(*_a, **_k):
        return False, 0
    monkeypatch.setattr(cache_mod, "check_rate_limit", deny)
    with pytest.raises(HTTPException) as exc:
        await payment_routes.download_batch_payment_slip(BATCH_ID, SimpleNamespace(id=OWNER), db=None)
    assert exc.value.status_code == 429


@pytest.mark.parametrize("lang", ["es", "fr", "en"])
def test_batch_pdf_renders(lang):
    pytest.importorskip("xhtml2pdf")
    pdf = slip.generate_batch_slip_pdf(_batch(n=5, preferred_language=lang))
    assert pdf.startswith(b"%PDF")


def test_batch_pdf_caps_lines(monkeypatch):
    captured = {}

    class _Tpl:
        def render(self, **kw):
            captured.update(kw)
            return "<html><body>x</body></html>"

    from app.modules.payments.services.receipt_service import receipt_service
    monkeypatch.setattr(receipt_service.env, "get_template", lambda name: _Tpl())
    pytest.importorskip("xhtml2pdf")
    slip.generate_batch_slip_pdf(_batch(n=slip.BATCH_SLIP_MAX_LINES + 7))
    assert len(captured["items"]) == slip.BATCH_SLIP_MAX_LINES
    assert "7" in captured["more_label"]
    assert captured["items_count"] == slip.BATCH_SLIP_MAX_LINES + 7
    assert slip.parse_slip_qr(slip.slip_qr_payload(BREF)) == BREF


def test_batch_pdf_refuses_empty():
    with pytest.raises(ValueError):
        slip.generate_batch_slip_pdf(_batch(n=0))


def test_batch_loader_only_lists_pending():
    src = inspect.getsource(slip.load_batch_slip_data)
    assert "workflow_status = 'pending_agent_review'" in src
    routes = (APP / "modules/batch_requests/api/batch_routes.py").read_text(encoding="utf-8")
    assert '"has_pending_manual_payment"' in routes


def test_batch_message_points_to_slip():
    from app.modules.batch_requests.services.batch_persist_service import BatchPersistService
    from app.modules.payments.models.payment import PaymentMethod

    for method in (PaymentMethod.CASH, PaymentMethod.CHECK):
        msg = BatchPersistService._build_manual_result(BREF, 30000, "XAF", method, 2)["message_es"]
        assert "comprobante" in msg.lower() and BREF in msg


# ── 2. receipt PDF regeneration ─────────────────────────────────────────

class _Cache:
    def __init__(self):
        self.d = {}

    async def get(self, k):
        return self.d.get(k)

    async def set(self, k, v, ttl=None):
        self.d[k] = v

    async def delete(self, k):
        return self.d.pop(k, None) is not None


class _RegenDB:
    def __init__(self, rows):
        self.rows = rows
        self.sql = []

    async def fetch(self, sql, *args):
        self.sql.append(sql)
        return self.rows

    async def fetchrow(self, sql, *args):
        return None


def _paid(n="REC-2026-000007"):
    return {
        "id": uuid4(), "user_id": uuid4(), "receipt_number": n, "receipt_url": None,
        "validated_by_agent_id": uuid4(), "service_request_id": None,
        "paid_at": datetime.now(timezone.utc) - timedelta(hours=1),
        "validated_at": datetime.now(timezone.utc) - timedelta(hours=1),
        "total_amount": 1000,
    }


@pytest.fixture
def regen(monkeypatch):
    from app.modules.payments.services.receipt_service import ReceiptService
    import app.core.cache as cache_mod

    cache = _Cache()
    monkeypatch.setattr(cache_mod, "get_cache", lambda: cache)
    svc = ReceiptService()
    calls = []

    async def fake_store(**kw):
        calls.append(kw)
        return {"receipt_number": kw["receipt_number"], "receipt_url": "https://x/r.pdf"}

    async def never_allocate(_db):
        raise AssertionError("regeneration must never allocate a new number")

    svc.generate_and_store_receipt = fake_store
    svc.generate_receipt_number_from_db = never_allocate
    return svc, calls, cache


@pytest.mark.asyncio
async def test_regeneration_reuses_existing_number(regen):
    svc, calls, cache = regen
    db = _RegenDB([_paid("REC-2026-000007"), _paid("REC-2026-000008")])
    stats = await svc.regenerate_missing_receipt_pdfs(db)
    assert stats == {"regenerated": 2, "failed": 0, "skipped": 0}
    assert [c["receipt_number"] for c in calls] == ["REC-2026-000007", "REC-2026-000008"]
    sql = db.sql[0]
    assert "receipt_url IS NULL" in sql and "receipt_number IS NOT NULL" in sql
    assert "workflow_status = 'completed'" in sql and "10 minutes" in sql
    assert cache.d == {}  # success clears the attempt counter


@pytest.mark.asyncio
async def test_regeneration_failure_is_bounded(regen):
    svc, calls, cache = regen

    async def boom(**kw):
        raise RuntimeError("storage down")
    svc.generate_and_store_receipt = boom
    row = _paid()
    db = _RegenDB([row])
    for _ in range(5):
        assert (await svc.regenerate_missing_receipt_pdfs(db))["failed"] == 1
    stats = await svc.regenerate_missing_receipt_pdfs(db)
    assert stats == {"regenerated": 0, "failed": 0, "skipped": 1}


@pytest.mark.asyncio
async def test_regeneration_respects_limit(regen):
    svc, calls, _ = regen
    db = _RegenDB([_paid(f"REC-2026-{i:06d}") for i in range(9)])
    stats = await svc.regenerate_missing_receipt_pdfs(db, limit=4)
    assert stats["regenerated"] == 4 and len(calls) == 4


def test_generate_and_store_accepts_existing_number():
    from app.modules.payments.services.receipt_service import ReceiptService

    src = inspect.getsource(ReceiptService.generate_and_store_receipt)
    assert "receipt_number: Optional[str] = None" in src
    assert "if not receipt_number:" in src
    assert "ON CONFLICT (receipt_number) DO UPDATE" in src


def test_scheduler_job_is_single_instance():
    from app.core.scheduler import InternalScheduler

    src = inspect.getsource(InternalScheduler._receipt_pdf_regeneration)
    assert "pg_try_advisory_lock" in src and "pg_advisory_unlock" in src
    assert "receipt-pdf-regeneration" in inspect.getsource(InternalScheduler.start)


# ── 3. L1 collection tool group ─────────────────────────────────────────

SITE = str(uuid4())
SCOPED = AnalystScope(user_id=OWNER, is_admin=False, entity_codes=("AYUNTAMIENTO",), location_id=SITE)
MAIN = AnalystScope(user_id=OWNER, is_admin=False, entity_codes=("AYUNTAMIENTO",), location_id=None)


class _ToolDB:
    def __init__(self):
        self.calls = []

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        return []


def test_group_enabled_only_when_entity_collects():
    from app.modules.shared.services.tool_registry import supervisor_tool_groups

    assert "collection" in supervisor_tool_groups({"collects_payments": True, "workflow_codes": []})
    assert "collection" not in supervisor_tool_groups({"collects_payments": False, "workflow_codes": []})
    assert "collection" not in supervisor_tool_groups({"workflow_codes": ["LICENCIA_X"]})


def test_gate_is_db_driven_permission():
    src = (APP / "modules/agents/api/analyst_routes.py").read_text(encoding="utf-8")
    assert '"treasury.validate_payment"' in src and '"collects_payments"' in src
    tools = (APP / "modules/shared/services/supervisor_collection_tools.py").read_text(encoding="utf-8")
    for code in ("AYUNTAMIENTO", "CAMARA", "TESORO"):
        assert f"'{code}'" not in tools and f'"{code}"' not in tools


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [
    "get_pending_manual_payments", "get_collections_by_agent", "get_field_collections_pending",
])
async def test_tools_fail_closed_without_scope(name):
    from app.modules.shared.services.supervisor_collection_tools import COLLECTION_FUNCTION_MAP

    with pytest.raises(ScopeDenied):
        await COLLECTION_FUNCTION_MAP[name](_ToolDB())


@pytest.mark.asyncio
@pytest.mark.parametrize("name,site_col", [
    ("get_pending_manual_payments", "sp.treasury_location_id"),
    ("get_collections_by_agent", "ap.entity_location_id"),
    ("get_field_collections_pending", "ap.entity_location_id"),
])
async def test_tools_scope_entity_and_site(name, site_col):
    from app.modules.shared.services.supervisor_collection_tools import COLLECTION_FUNCTION_MAP

    db = _ToolDB()
    await COLLECTION_FUNCTION_MAP[name](db, _scope=SCOPED)
    sql, args = db.calls[0]
    assert "sp.entity_code = ANY(" in sql and ["AYUNTAMIENTO"] in args
    assert f"{site_col} = $" in sql and SITE in args

    db = _ToolDB()
    await COLLECTION_FUNCTION_MAP[name](db, _scope=MAIN)
    sql, args = db.calls[0]
    assert f"{site_col} = $" not in sql and SITE not in args


@pytest.mark.asyncio
async def test_model_arguments_cannot_widen_scope():
    from app.modules.shared.services.supervisor_collection_tools import get_collections_by_agent

    db = _ToolDB()
    await get_collections_by_agent(db, _scope=SCOPED, days="99999", entity_code="TESORO")
    sql, args = db.calls[0]
    assert args[0] == 366 and "TESORO" not in str(args)


def test_registry_exposes_group_only_when_enabled():
    from app.modules.shared.services.tool_registry import ToolRegistry, _register_supervisor

    registry = ToolRegistry()
    _register_supervisor(registry)
    ts = registry.get("supervisor")
    assert "collection" in ts.tool_groups
    assert set(ts.tool_groups["collection"][1]) == {
        "get_pending_manual_payments", "get_collections_by_agent", "get_field_collections_pending",
        "get_beneficiary_allocations", "get_reversement_status",
        "get_bank_reconciliation_status",
    }
    assert "collection" in ts.enabled_groups({"collects_payments": True, "workflow_codes": []})
    assert "collection" not in ts.enabled_groups({"collects_payments": False, "workflow_codes": []})
