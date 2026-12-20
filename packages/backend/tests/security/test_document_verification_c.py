"""
Phase C — verifiable inspection documents (2026-12-18, migration 344).

Before: inspection report / mise en demeure / seal / mission QR codes pointed
to /verify/{type}/{id[:8]}?t= — no endpoint, no page, and 8 characters of an
id cannot identify a document. The export PDF signed a fingerprint never
stored. Receipts printed a hard-coded domain.
"""

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

# Import with the real settings: module-level gateway setup reads settings
# that the fake namespace used by the tests does not carry.
from app.modules.payments.api import verify_routes  # noqa: F401
from app.modules.payments.services import payment_slip_service  # noqa: F401

APP = Path(__file__).resolve().parents[2] / "app"
MIGRATIONS = Path(__file__).resolve().parents[2] / "database" / "migrations"
SECRET = "s" * 64


def _settings(monkeypatch, **values):
    import app.config as config

    base = {"RECEIPT_VERIFICATION_SECRET": SECRET, "FRONTEND_URL": "https://front.example/"}
    base.update(values)
    fake = SimpleNamespace(**base)
    monkeypatch.setattr(config, "get_settings", lambda: fake)
    return fake


@pytest.fixture
def reg(monkeypatch):
    _settings(monkeypatch)
    from app.modules.shared.services import document_registry
    return document_registry


def run(coro):
    return asyncio.run(coro)


class FakeDB:
    """Answers fetchrow/fetchval from a list of (sql-substring, result) rules."""

    def __init__(self, rules=None):
        self.rules = rules or []
        self.calls = []

    def _match(self, sql):
        for needle, result in self.rules:
            if needle in sql:
                return result(self) if callable(result) else result
        return None

    async def fetchrow(self, sql, *args):
        self.calls.append((sql, args))
        return self._match(sql)

    async def fetchval(self, sql, *args):
        self.calls.append((sql, args))
        return self._match(sql)


# ------------------------------------------------------------ codes & tokens

def test_code_matches_migration_check(reg):
    sql = (MIGRATIONS / "344_document_verifications.sql").read_text(encoding="utf-8")
    pattern = re.search(r"code ~ '(\^\[A-Z2-7\]\{12,16\}\$)'", sql).group(1)
    codes = {reg.new_code() for _ in range(200)}
    assert len(codes) == 200
    assert all(re.fullmatch(pattern, c) for c in codes)


def test_token_roundtrip_and_rejections(reg):
    code = reg.new_code()
    tok = reg.document_token(code)
    assert len(tok) == 24
    assert reg.verify_document_token(code, tok)
    assert reg.verify_document_token(code, tok.upper())
    assert not reg.verify_document_token(code, tok[:-1] + ("0" if tok[-1] != "0" else "1"))
    assert not reg.verify_document_token(code, tok[:16])
    assert not reg.verify_document_token(code, None)
    assert not reg.verify_document_token(reg.new_code(), tok)


def test_token_domain_differs_from_other_signers(reg):
    import hashlib
    import hmac

    code = reg.new_code()
    legacy = hmac.new(SECRET.encode(), f"inspect-verify|seal|{code}".encode(), hashlib.sha256).hexdigest()[:24]
    assert not reg.verify_document_token(code, legacy)
    from app.modules.payments.services import payment_slip_service

    assert not reg.verify_document_token(code, payment_slip_service.slip_token(code))


def test_missing_secret_fails_closed(monkeypatch):
    _settings(monkeypatch, RECEIPT_VERIFICATION_SECRET="")
    from app.modules.shared.services import document_registry as reg

    with pytest.raises(RuntimeError):
        reg.document_token("ABCDEFGHIJKL")
    with pytest.raises(RuntimeError):
        reg.verify_document_token("ABCDEFGHIJKL", "0" * 24)


def test_url_and_host_follow_frontend_url(reg):
    url = reg.verification_url("ABCDEFGHIJKL")
    assert url.startswith("https://front.example/verify/document/ABCDEFGHIJKL?t=")
    assert reg.public_verify_host() == "front.example/verify"


# ------------------------------------------------------------ registry writes

def test_ensure_code_rejects_snapshot_and_missing_source(reg):
    with pytest.raises(ValueError):
        run(reg.ensure_document_code(FakeDB(), "inspection_export", uuid4()))
    with pytest.raises(ValueError):
        run(reg.ensure_document_code(FakeDB(), "seal", None))
    with pytest.raises(ValueError):
        run(reg.ensure_document_code(FakeDB(), "unknown", uuid4()))


def test_ensure_code_is_stable_upsert(reg):
    db = FakeDB([("INSERT INTO document_verifications", {"code": "STABLECODE23"})])
    assert run(reg.ensure_document_code(db, "seal", uuid4())) == "STABLECODE23"
    sql = db.calls[0][0]
    assert "ON CONFLICT (doc_type, source_id)" in sql and "RETURNING code" in sql


def test_ensure_code_retries_on_collision(reg):
    import asyncpg

    state = {"n": 0}

    def answer(_db):
        state["n"] += 1
        if state["n"] == 1:
            raise asyncpg.UniqueViolationError("dup")
        return {"code": "SECONDTRY234"}

    db = FakeDB([("INSERT INTO document_verifications", answer)])
    assert run(reg.ensure_document_code(db, "mise_en_demeure", uuid4())) == "SECONDTRY234"


def test_snapshot_stores_summary(reg):
    db = FakeDB([("INSERT INTO document_verifications", "SNAPSHOTCODE")])
    code = run(reg.register_snapshot(db, "inspection_export", uuid4(), uuid4(), {"inspections": 3}))
    assert code == "SNAPSHOTCODE"
    assert json.loads(db.calls[0][1][4]) == {"inspections": 3}
    with pytest.raises(ValueError):
        run(reg.register_snapshot(FakeDB(), "seal", uuid4(), None, {}))


# ------------------------------------------------------------ public view

def _reg_row(doc_type, **kw):
    row = {
        "doc_type": doc_type, "source_id": uuid4(), "public_summary": {},
        "issued_at": datetime(2026, 12, 18, tzinfo=timezone.utc),
        "revoked_at": None, "entity_name": "Tesoro",
    }
    row.update(kw)
    return row


def test_bad_token_never_touches_the_database(reg):
    db = FakeDB()
    assert run(reg.public_view(db, "ABCDEFGHIJKL", "0" * 24)) is None
    assert run(reg.public_view(db, "ABC'; DROP--", "x")) is None
    assert db.calls == []


def test_unknown_code_returns_none(reg):
    code = "ABCDEFGHIJKL"
    assert run(reg.public_view(FakeDB(), code, reg.document_token(code))) is None


def test_lowercase_code_is_normalised(reg):
    code = "ABCDEFGHIJKL"
    db = FakeDB([
        ("FROM document_verifications", _reg_row("mission_report")),
        ("FROM field_missions", {"mission_date": datetime(2026, 4, 22).date(), "status": "completed"}),
    ])
    view = run(reg.public_view(db, code.lower(), reg.document_token(code)))
    assert view["code"] == code and view["state"] == "completed"
    assert "title" not in view


def test_mission_report_public_summary_is_counts_only(reg):
    """M6: site + control counts, never agents, companies or amounts."""
    code = "ABCDEFGHIJKL"
    db = FakeDB([
        ("FROM document_verifications", _reg_row("mission_report")),
        ("FROM field_missions", {"mission_date": None, "status": "completed", "location_name": "Malabo"}),
        ("FROM field_inspections", {"inspections": 3, "conforme": 2, "non_conforme": 1}),
    ])
    view = run(reg.public_view(db, code, reg.document_token(code)))
    assert view["summary"] == {"site": "Malabo", "inspections": 3, "conforme": 2, "non_conforme": 1}
    agg = [s for s, _ in db.calls if "FROM field_inspections" in s][0]
    assert "status <> 'cancelled'" in agg and "payment" not in agg


def test_export_summary_is_whitelisted(reg):
    code = "EXPORTCODE23"
    summary = {"period": "p", "inspections": 4, "conforme": 3, "non_conforme": 1,
               "total_collected": 10.0, "currency": "XAF", "supervisor_email": "leak"}
    db = FakeDB([("FROM document_verifications",
                  _reg_row("inspection_export", source_id=None, public_summary=json.dumps(summary)))])
    view = run(reg.public_view(db, code, reg.document_token(code)))
    assert view["summary"]["inspections"] == 4
    assert "supervisor_email" not in view["summary"]


def _inspection(**kw):
    row = {
        "inspection_date": datetime(2026, 12, 1, tzinfo=timezone.utc), "status": "mise_en_demeure",
        "result": "non_conforme", "mise_en_demeure_deadline": None,
        "mise_en_demeure_obligations": json.dumps([str(uuid4())]),
        "seal_approved_at": None, "mise_en_demeure_issued": True, "legal_name": "ACME SL",
    }
    row.update(kw)
    return row


@pytest.mark.parametrize("unpaid,deadline_delta,expected", [
    (0, -1, "settled"),
    (1, -1, "overdue"),
    (1, +5, "pending"),
])
def test_mise_en_demeure_live_state(reg, unpaid, deadline_delta, expected):
    code = "MEDCODEABCDE"
    deadline = datetime.now(timezone.utc) + timedelta(days=deadline_delta)
    db = FakeDB([
        ("FROM document_verifications", _reg_row("mise_en_demeure")),
        ("FROM field_inspections", _inspection(mise_en_demeure_deadline=deadline)),
        ("FROM license_obligations", unpaid),
    ])
    view = run(reg.public_view(db, code, reg.document_token(code)))
    assert view["state"] == expected
    assert view["company_name"] == "ACME SL"
    assert not {"agent_name", "nif", "amount"} & set(view)


@pytest.mark.parametrize("status,expected", [
    ("seal_proposed", "proposed"), ("seal_approved", "approved"),
    ("seal_rejected", "rejected"), ("completed", "closed"),
])
def test_seal_state_mapping(reg, status, expected):
    code = "SEALCODEABCD"
    db = FakeDB([
        ("FROM document_verifications", _reg_row("seal")),
        ("FROM field_inspections", _inspection(status=status)),
    ])
    assert run(reg.public_view(db, code, reg.document_token(code)))["state"] == expected


def test_unissued_notice_is_invalid(reg):
    code = "MEDCODEABCDE"
    db = FakeDB([
        ("FROM document_verifications", _reg_row("mise_en_demeure")),
        ("FROM field_inspections", _inspection(mise_en_demeure_issued=False)),
    ])
    assert run(reg.public_view(db, code, reg.document_token(code))) is None


def test_vanished_source_is_invalid(reg):
    code = "GONECODEABCD"
    db = FakeDB([("FROM document_verifications", _reg_row("inspection_report"))])
    assert run(reg.public_view(db, code, reg.document_token(code))) is None


# ------------------------------------------------------------ route

class _Conn:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, *a):
        return False


def _call_route(monkeypatch, db, code, token):
    from app.modules.payments.api import verify_routes

    monkeypatch.setattr(verify_routes.db_manager, "get_connection", lambda: _Conn(db))
    return run(verify_routes.verify_document(code=code, t=token))


def test_route_same_answer_for_unknown_and_forged(monkeypatch, reg):
    from app.modules.payments.api.verify_routes import _INVALID_DOCUMENT_MESSAGE

    code = "ABCDEFGHIJKL"
    forged = _call_route(monkeypatch, FakeDB(), code, "0" * 24)
    unknown = _call_route(monkeypatch, FakeDB(), code, reg.document_token(code))
    assert forged.valid is unknown.valid is False
    assert forged.message == unknown.message == _INVALID_DOCUMENT_MESSAGE
    assert forged.doc_type is unknown.doc_type is None


def test_route_revoked_and_valid(monkeypatch, reg):
    code = "MISSIONCODE2"
    revoked = FakeDB([
        ("FROM document_verifications", _reg_row("mission_report", revoked_at=datetime.now(timezone.utc))),
        ("FROM field_missions", {"mission_date": None, "status": "completed"}),
    ])
    r = _call_route(monkeypatch, revoked, code, reg.document_token(code))
    assert r.valid is False and "revoked" in r.message.lower() and r.state is None
    ok = FakeDB([
        ("FROM document_verifications", _reg_row("mission_report")),
        ("FROM field_missions", {"mission_date": None, "status": "completed"}),
    ])
    r = _call_route(monkeypatch, ok, code, reg.document_token(code))
    assert r.valid is True and r.doc_type == "mission_report" and r.entity_name == "Tesoro"


def test_route_is_public_and_rate_limited():
    from app.modules.payments.api import verify_routes

    route = next(r for r in verify_routes.router.routes if r.path == "/document/{code}")
    assert route.methods == {"GET"}
    assert verify_routes.router.dependencies, "router-level per-IP rate limit missing"


# ------------------------------------------------------------ wiring

def test_inspection_pdfs_use_registry():
    src = (APP / "modules/inspections/services/inspection_pdf_service.py").read_text(encoding="utf-8")
    assert "[:8]}?t=" not in src
    for doc_type in ("inspection_report", "mise_en_demeure", "seal", "mission_report"):
        assert f'"{doc_type}"' in src
    assert src.count("verification_code=verification_code") == 4
    for tpl in ("inspection_report", "mise_en_demeure", "seal_report", "mission_report"):
        html = (APP / f"modules/inspections/templates/{tpl}.html").read_text(encoding="utf-8")
        assert "verification_code" in html


def test_export_pdf_registers_snapshot():
    src = (APP / "modules/inspections/services/export_service.py").read_text(encoding="utf-8")
    assert "register_snapshot(" in src and "report_fingerprint" not in src
    routes = (APP / "modules/inspections/api/filter_export_routes.py").read_text(encoding="utf-8")
    assert "issued_by=current_user.id" in routes


def test_no_hard_coded_verify_domain_in_receipts():
    src = (APP / "modules/payments/services/receipt_service.py").read_text(encoding="utf-8")
    assert "emacsah.com/verify" not in src and "{verify_host}" in src


def test_migration_344_shape():
    sql = (MIGRATIONS / "344_document_verifications.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS document_verifications" in sql
    assert "uq_document_verifications_source" in sql and "WHERE doc_type <> 'inspection_export'" in sql
    assert "CHECK (doc_type = 'inspection_export' OR source_id IS NOT NULL)" in sql


def test_enrichment_agent_registers():
    from app.modules.shared.services.tool_registry import ToolRegistry, _register_enrichment

    registry = ToolRegistry()
    _register_enrichment(registry)
    assert registry.get("enrichment") is not None
