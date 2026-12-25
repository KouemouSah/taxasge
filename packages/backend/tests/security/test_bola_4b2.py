"""
Phase 4b-2 — object-level authorization outside /agent/service-requests.

Each block pins one hole closed on 2026-12-17:
- verified identifiers: 4 routes without any access check; the supervisor
  check itself raised (ANY()/unnest() on jsonb) for every supervisor;
- batches: agent entity routes trusted the URL entity; the citizen owner was
  always refused (asyncpg UUID != str id);
- signed document URL (24h) and appointment confirmation: any agent, any entity;
- treasury receipt download: no per-payment scope;
- inspection PDFs (report, mise en demeure, seal): no IDOR check;
- licence compliance events: no zone check;
- assignments: any supervisor could read/cancel/reassign any entity's work.
"""

import ast
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.core.agent_scope import AgentScope

APP = Path(__file__).resolve().parents[2] / "app"

DGT = AgentScope(uuid4(), False, frozenset({"DGT"}), frozenset({"CONDUCIR_NUEVO"}))
CNEDOGE = AgentScope(uuid4(), False, frozenset({"CNEDOGE_PASAPORTE"}), frozenset({"PASAPORTE_NUEVO"}))
ADMIN = AgentScope(uuid4(), True, frozenset(), frozenset())


def _fn(rel, name):
    tree = ast.parse((APP / rel).read_text(encoding="utf-8"))
    return next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == name)


def _body(fn):
    first = fn.body[0]
    return fn.body[1:] if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) else fn.body


class Rows:
    """Minimal asyncpg stand-in: fetchrow/fetch/fetchval answer from callables."""

    def __init__(self, fetchrow=None, fetch=None, fetchval=None):
        self._row, self._rows, self._val = fetchrow, fetch, fetchval
        self.calls = []

    async def fetchrow(self, sql, *a):
        self.calls.append(sql)
        return self._row(sql, *a) if callable(self._row) else self._row

    async def fetch(self, sql, *a):
        self.calls.append(sql)
        return self._rows(sql, *a) if callable(self._rows) else (self._rows or [])

    async def fetchval(self, sql, *a):
        self.calls.append(sql)
        return self._val(sql, *a) if callable(self._val) else self._val


# ─── verified identifiers ───────────────────────────────────────────

VI = "modules/verified_identifiers/api/verified_identifiers_routes.py"


@pytest.mark.asyncio
@pytest.mark.parametrize("scope, has_view_all, assigned_to_me, expected", [
    (CNEDOGE, True, False, True),    # supervisor, request in scope
    (DGT, True, False, False),       # supervisor of another entity
    (DGT, False, True, True),        # assigned agent
    (DGT, False, False, False),      # agent, not assigned
    (ADMIN, False, False, True),
])
async def test_verification_access_matrix(monkeypatch, scope, has_view_all, assigned_to_me, expected):
    from app.modules.verified_identifiers.api import verified_identifiers_routes as vi

    me = uuid4()

    async def fake_scope(conn, user_id):
        return scope

    monkeypatch.setattr(vi, "resolve_agent_scope_by_user_id", fake_scope)
    conn = Rows(fetchrow={"entity_code": "CNEDOGE_PASAPORTE", "workflow_code": "PASAPORTE_NUEVO",
                          "assigned_to": me if assigned_to_me else uuid4()})
    assert await vi.check_verification_access(conn, uuid4(), me, has_view_all) is expected


@pytest.mark.asyncio
async def test_verification_access_unknown_request(monkeypatch):
    from app.modules.verified_identifiers.api import verified_identifiers_routes as vi
    assert await vi.check_verification_access(Rows(fetchrow=None), uuid4(), uuid4(), True) is False


def test_verification_routes_all_checked():
    src = (APP / VI).read_text(encoding="utf-8")
    assert "ANY(e.workflow_codes)" not in src and "unnest(workflow_codes)" not in src
    assert "build_access_filter_sql" not in src  # dead + broken helper removed
    for name in ("verify_manually", "re_verify", "get_verification_status", "trigger_verification"):
        assert "require_verification_access" in ast.unparse(_body(_fn(VI, name))[0]), name
    for name in ("get_verification_details", "verify_identifier", "verify_batch", "reject_identifier"):
        assert "check_verification_access" in ast.unparse(_fn(VI, name)), name
    for name in ("list_pending_verifications", "get_verification_details"):
        assert ".require_entity(entity_code)" in ast.unparse(_fn(VI, name)), name


# ─── batches ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_batch_owner_is_not_refused_by_uuid_vs_str(monkeypatch):
    from app.modules.batch_requests.api import batch_routes as br

    owner = uuid4()

    async def find(db, batch_id):
        return {"id": batch_id, "submitted_by": owner}  # asyncpg → uuid.UUID

    monkeypatch.setattr(br.batch_repository, "find_batch_by_id", find)
    assert (await br._get_batch_or_404(None, uuid4(), str(owner)))["submitted_by"] == owner
    with pytest.raises(HTTPException) as e:
        await br._get_batch_or_404(None, uuid4(), str(uuid4()))
    assert e.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("name, extra", [
    ("agent_list_entity_batches", {}),
    ("agent_get_batch_detail", {"batch_id": uuid4()}),
    ("agent_bulk_decision", {"batch_id": uuid4(), "body": None, "background_tasks": None}),
])
async def test_agent_batch_routes_refuse_another_entity(name, extra):
    from app.modules.batch_requests.api import batch_routes as br
    db = Rows()
    with pytest.raises(HTTPException) as e:
        await getattr(br, name)(entity_code="CNEDOGE_PASAPORTE", db=db, scope=DGT, **extra)
    assert e.value.status_code == 403 and db.calls == []


# ─── signed document URL / appointment confirmation ─────────────────

@pytest.mark.asyncio
async def test_signed_document_url_refused_outside_scope(monkeypatch):
    from app.core import agent_scope
    from app.core.errors import TranslatedException
    from app.modules.permissions.services import permission_service as ps
    from app.modules.service_requests.api import routes
    import importlib
    dr = importlib.import_module("app.modules.service_requests.repositories.document_repository")
    from app.modules.service_requests.repositories.service_request_repository import service_request_repository

    async def find_by_id(db, rid):
        return {"id": rid, "user_id": uuid4(), "entity_code": "CNEDOGE_PASAPORTE", "workflow_code": "PASAPORTE_NUEVO"}

    async def resolve(db, user):
        return DGT

    class Perm:
        async def has_permission(self, *a, **k):
            return True

    async def must_not_load(*a, **k):  # pragma: no cover
        raise AssertionError("document loaded before the scope check")

    monkeypatch.setattr(service_request_repository, "find_by_id", find_by_id)
    monkeypatch.setattr(agent_scope, "resolve_agent_scope", resolve)
    monkeypatch.setattr(ps, "create_permission_service", lambda db: Perm())
    monkeypatch.setattr(dr.document_repository, "find_by_code", must_not_load)

    with pytest.raises(TranslatedException):
        await routes.get_document_url(request_id=uuid4(), document_code="dip", db=None,
                                      current_user=SimpleNamespace(id=str(uuid4()), role="agent"))


def test_confirm_hold_scoped_for_staff():
    src = ast.unparse(_fn("modules/service_requests/api/appointment_routes.py", "confirm_appointment_hold"))
    assert "resolve_agent_scope" in src and "allows_request" in src


# ─── treasury receipt / licence events ──────────────────────────────

def test_receipt_download_authorized_before_pdf():
    src = ast.unparse(_fn("modules/service_requests/api/admin_routes.py", "download_receipt_pdf"))
    assert src.index("_authorize_payment_action") < src.index("receipt_service.generate_receipt_pdf")


def test_license_events_zone_checked():
    src = ast.unparse(_fn("modules/fiscal_services/api/license_routes.py", "list_compliance_events"))
    assert "await scope.ensure_license(db, license_row)" in src


# ─── inspection PDFs ────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["download_inspection_report", "download_med_pdf", "download_seal_pdf"])
async def test_inspection_pdf_refused_for_another_agent(monkeypatch, name):
    from app.modules.inspections.api import inspection_routes as ir

    async def get_by_id(db, iid):
        return {"id": iid, "agent_id": uuid4(), "entity_id": uuid4()}

    async def ctx(db, uid):
        return {"is_supervisor": False, "entity_id": uuid4()}

    monkeypatch.setattr(ir.InspectionRepository, "get_by_id", get_by_id)
    monkeypatch.setattr(ir.InspectionService, "resolve_inspector_context", ctx)
    with pytest.raises(HTTPException) as e:
        await getattr(ir, name)(inspection_id=uuid4(), language="es", db=None,
                                current_user=SimpleNamespace(id=str(uuid4())))
    assert e.value.status_code == 403


# ─── assignments ────────────────────────────────────────────────────

AS = "modules/assignment/api/assignment_routes.py"


def _assignment_db(entity_of_assignment, entity_of_target="DGT"):
    return Rows(fetch=lambda sql, ids: [{"id": i, "entity_code": entity_of_assignment} for i in ids],
                fetchval=lambda sql, pid: entity_of_target)


@pytest.mark.asyncio
async def test_assignment_scope(monkeypatch):
    from app.modules.assignment.services import assignment_scope as sc

    async def as_dgt(db, user):
        return DGT

    monkeypatch.setattr(sc, "resolve_agent_scope", as_dgt)
    user = SimpleNamespace(id=str(uuid4()), role="agent")
    await sc.require_assignment_scope(_assignment_db("DGT"), user, [uuid4(), uuid4()], uuid4())
    with pytest.raises(HTTPException) as e:
        await sc.require_assignment_scope(_assignment_db("CNEDOGE_PASAPORTE"), user, [uuid4()])
    assert e.value.status_code == 404
    with pytest.raises(HTTPException) as e:   # unknown id → not in the result set
        await sc.require_assignment_scope(Rows(fetch=[]), user, [uuid4()])
    assert e.value.status_code == 404
    with pytest.raises(HTTPException) as e:   # target agent of another entity
        await sc.require_assignment_scope(_assignment_db("DGT", "TESORO"), user, [uuid4()], uuid4())
    assert e.value.status_code == 403


@pytest.mark.asyncio
async def test_assignment_scope_admin_skips_queries(monkeypatch):
    from app.modules.assignment.services import assignment_scope as sc

    async def as_admin(db, user):
        return ADMIN

    monkeypatch.setattr(sc, "resolve_agent_scope", as_admin)
    db = Rows()
    await sc.require_assignment_scope(db, SimpleNamespace(id="x", role="admin"), [uuid4()], uuid4())
    assert db.calls == []


@pytest.mark.parametrize("name", [
    "get_assignment", "reassign_assignment", "cancel_assignment", "update_priority",
    "extend_deadline", "update_notes", "bulk_reassign", "create_manual_assignment",
])
def test_assignment_routes_check_scope_first(name):
    """First statement, i.e. outside the routes' `except Exception` that would
    turn the HTTPException into a 500."""
    assert "_require_" in ast.unparse(_body(_fn(AS, name))[0]), name


def test_supervisor_bulk_reassign_scoped_before_update():
    src = ast.unparse(_fn("modules/assignment/api/supervisor_routes.py", "bulk_reassign"))
    assert src.index("require_assignment_scope") < src.index("UPDATE assignments")


# ─── manual assignment: item resolved by id, fail closed ────────────

def _item_db(sr=None, sp=None, obligation_ministry=None, ministry_match=False):
    def row(sql, key):
        if "FROM service_requests" in sql:
            return sr
        if "FROM service_payments" in sql:
            return sp
        return None

    def val(sql, *a):
        if "FROM license_obligations" in sql:
            return obligation_ministry
        return ministry_match

    return Rows(fetchrow=row, fetchval=val)


@pytest.mark.asyncio
@pytest.mark.parametrize("db, expected", [
    (_item_db(sr={"entity_code": "DGT", "workflow_code": "CONDUCIR_NUEVO"}), True),
    (_item_db(sr={"entity_code": "CNEDOGE_PASAPORTE", "workflow_code": "PASAPORTE_NUEVO"}), False),
    (_item_db(sp={"entity_code": "DGT"}), True),
    (_item_db(sp={"entity_code": "TESORO"}), False),
    (_item_db(obligation_ministry=91, ministry_match=True), True),
    (_item_db(obligation_ministry=91, ministry_match=False), False),
    (_item_db(), False),  # resolves nowhere (declaration, typo, forged type) → refused
])
async def test_item_in_scope_is_fail_closed(db, expected):
    from app.modules.assignment.services.assignment_scope import item_in_scope
    assert await item_in_scope(db, DGT, uuid4()) is expected


@pytest.mark.asyncio
async def test_manual_assignment_ignores_declared_item_type(monkeypatch):
    """A forged item_type must not skip the item check."""
    from app.modules.assignment.services import assignment_scope as sc

    async def as_dgt(db, user):
        return DGT

    monkeypatch.setattr(sc, "resolve_agent_scope", as_dgt)
    db = _item_db(sr={"entity_code": "CNEDOGE_PASAPORTE", "workflow_code": "PASAPORTE_NUEVO"})
    db._val = lambda sql, *a: "DGT"  # target agent is in scope
    with pytest.raises(HTTPException) as e:
        await sc.require_new_assignment_scope(db, SimpleNamespace(id="x", role="agent"),
                                              uuid4(), "iva_real", uuid4())
    assert e.value.status_code == 404
