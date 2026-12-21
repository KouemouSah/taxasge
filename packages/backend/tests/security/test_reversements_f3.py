"""
Phase F3 — reversements to own-budget entities (2026-12-21, migration 363).

Guarantees:
  - only `transfer` beneficiaries (own budget) are owed anything; ministries,
    departments and TESORO are the State budget;
  - a share is owed once the money is really held (cash counted by a
    supervisor, electronic completed) — never at the agent's validation;
  - every payment has a beneficiary share (licence allocations, otherwise the
    whole payment), batch payments included;
  - four eyes in the service AND in the database; the executor never
    confirms; a share sits in at most one active line;
  - an executed batch is never modified: a later reversal is a negative line;
  - MOCK accounts never receive money in production;
  - entity supervisors only see their batches (404 otherwise);
  - documents escape HTML and neutralise spreadsheet formulas;
  - no notification inside a transaction; jobs are idempotent and locked.
"""

import asyncio
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest

from app.modules.payments.services import reversement_service as rsvc
from app.modules.payments.services.reversement_service import (
    ReversementAccess,
    ReversementError,
    ReversementService as S,
    previous_month,
    sniff_proof,
    validate_period,
)

BACKEND = Path(__file__).resolve().parents[2]
APP = BACKEND / "app"
MIGRATION = (BACKEND / "database" / "migrations" / "363_reversements.sql").read_text(encoding="utf-8")


def run(coro):
    return asyncio.run(coro)


def _src(rel):
    return (APP / rel).read_text(encoding="utf-8")


class _Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class Conn:
    """Scripted connection: the first rule whose key is in the query answers
    (a value, or a callable(query, args)). Every call is recorded."""

    def __init__(self, rules=None):
        self.rules = rules or []
        self.calls = []

    def transaction(self):
        return _Tx()

    def _answer(self, kind, query, args):
        self.calls.append((kind, " ".join(query.split()), args))
        for key, value in self.rules:
            if key in query:
                if isinstance(value, Exception):
                    raise value
                return value(query, args) if callable(value) else value
        return None

    async def fetchval(self, q, *a):
        return self._answer("val", q, a)

    async def fetchrow(self, q, *a):
        return self._answer("row", q, a)

    async def fetch(self, q, *a):
        return self._answer("fetch", q, a) or []

    async def execute(self, q, *a):
        self._answer("exec", q, a)
        return "OK"

    async def executemany(self, q, records):
        self._answer("many", q, (records,))

    def sql(self, kind=None):
        return [c[1] for c in self.calls if kind is None or c[0] == kind]


A, B, C = uuid4(), uuid4(), uuid4()
ACC = uuid4()


def batch(status="draft", **kw):
    b = {
        "id": uuid4(), "reference": "REV-202611-AYUNTAMI-ABC123",
        "debtor_entity_code": "TESORO", "beneficiary_entity_code": "AYUNTAMIENTO",
        "period_start": date(2026, 11, 1), "period_end": date(2026, 11, 30),
        "status": status, "total_amount": 1000, "lines_count": 2,
        "destination_account_id": ACC, "created_by": A, "submitted_by": None,
        "executed_by": None, "approved_by": None,
    }
    b.update(kw)
    return b


def access(uid=A, *, view_all=False, prepare=False, approve=False, entity=None):
    return ReversementAccess(user_id=uid, view_all=view_all, can_prepare=prepare,
                             can_approve=approve, entity_code=entity)


GOOD_ACCOUNT = {"id": ACC, "entity_code": "AYUNTAMIENTO", "is_mock": False,
                "is_active": True, "accepts_reversement": True}


@pytest.fixture(autouse=True)
def no_side_effects(monkeypatch):
    """Zero outbound: events and storage are captured, never sent."""
    sent = []
    monkeypatch.setattr(S, "_notify_approvers",
                        staticmethod(lambda conn, b, **kw: _record(sent, "approvers", b, kw)))
    monkeypatch.setattr(S, "_notify_beneficiary",
                        staticmethod(lambda conn, b: _record(sent, "beneficiary", b, {})))
    uploads = []

    async def fake_upload(user_id, batch_id, filename, content, mime):
        uploads.append((batch_id, mime))
        return f"user-documents/{user_id}/{batch_id}/proof"

    monkeypatch.setattr(rsvc, "_upload_proof", fake_upload)
    monkeypatch.setattr(rsvc, "_is_production", lambda: False)
    return {"sent": sent, "uploads": uploads}


async def _record(sent, kind, b, kw):
    sent.append((kind, b["reference"], kw))
    return 1


# ====================================================================== migration
class TestMigration:
    def test_four_eyes_and_lifecycle_checks_in_database(self):
        assert "CONSTRAINT rb_four_eyes CHECK (approved_by IS NULL" in MIGRATION
        assert "approved_by IS DISTINCT FROM submitted_by AND approved_by IS DISTINCT FROM created_by" in MIGRATION
        assert "CONSTRAINT rb_executed CHECK" in MIGRATION and "transfer_reference IS NOT NULL" in MIGRATION
        assert "length(btrim(COALESCE(cancel_reason, ''))) >= 10" in MIGRATION
        assert "CONSTRAINT rb_parties CHECK (debtor_entity_code <> beneficiary_entity_code)" in MIGRATION

    def test_a_share_is_transferred_once(self):
        assert "CREATE UNIQUE INDEX IF NOT EXISTS uq_rl_active_share" in MIGRATION
        assert "ON reversement_lines (share_kind, share_id, line_type)\n    WHERE line_status = 'active'" in MIGRATION
        assert "CREATE UNIQUE INDEX IF NOT EXISTS uq_rb_live_period" in MIGRATION
        assert "CONSTRAINT rl_sign CHECK" in MIGRATION

    def test_only_own_budget_entities_transfer(self):
        assert "WHERE e.code IN ('AYUNTAMIENTO', 'CAMARA_COMERCIO')" in MIGRATION
        assert "ORDER BY c.depth LIMIT 1), 'state_budget')" in MIGRATION  # inherit, else State

    def test_held_means_counted_or_completed(self):
        assert MIGRATION.count("THEN sp.accounting_status IN ('booked', 'deposited')") == 2
        assert MIGRATION.count("ELSE sp.status::text = 'completed' END, false)") == 2
        # every payment has a share: allocations or the whole payment
        assert "NOT EXISTS (SELECT 1 FROM payment_allocations pa WHERE pa.payment_id = sp.id)" in MIGRATION
        assert "upper(COALESCE(sr.entity_code, sp.entity_code))" in MIGRATION

    def test_permissions_and_menu(self):
        assert "'treasury.prepare_reversement'" in MIGRATION and "'treasury.approve_reversement'" in MIGRATION
        assert "('agent_tesoro'" not in MIGRATION  # counter agents never move money between entities
        assert "WHERE r.code IN ('supervisor_tesoro', 'supervisor_ayuntamiento', 'supervisor_camara')" in MIGRATION
        assert "'/dashboard/agent/treasury/reversements'" in MIGRATION
        assert "set_config('app.current_user_id', v_actor::text, true)" in MIGRATION

    def test_trilingual_templates_and_valid_rule_category(self):
        for code in ("reversement_to_approve", "reversement_executed", "reversement_overdue"):
            assert f"'{code}'" in MIGRATION
        assert "html_content, html_content_fr, html_content_en" in MIGRATION
        assert "SELECT v.code, 'workflow', v.es" in MIGRATION

    def test_registry_matches_migration(self):
        src = _src("modules/permissions/module_permissions/treasury_permissions.py")
        assert src.count('"treasury.prepare_reversement"') == 2
        assert src.count('"treasury.approve_reversement"') == 2


# ====================================================================== pure rules
class TestRules:
    def test_period_must_be_closed(self):
        today = date(2026, 12, 21)
        validate_period(date(2026, 11, 1), date(2026, 11, 30), today)
        for start, end, code in [
            (date(2026, 12, 1), date(2026, 12, 21), "PERIOD_NOT_CLOSED"),
            (date(2026, 11, 30), date(2026, 11, 1), "INVALID_PERIOD"),
            (date(2025, 1, 1), date(2026, 11, 30), "PERIOD_TOO_LONG"),
        ]:
            with pytest.raises(ReversementError, match=code):
                validate_period(start, end, today)

    def test_previous_month(self):
        assert previous_month(date(2026, 1, 15)) == (date(2025, 12, 1), date(2025, 12, 31))
        assert previous_month(date(2026, 3, 2)) == (date(2026, 2, 1), date(2026, 2, 28))

    def test_proof_is_sniffed_not_trusted(self):
        assert sniff_proof(b"%PDF-1.7 x") == "application/pdf"
        assert sniff_proof(b"\x89PNG\r\n\x1a\nxx") == "image/png"
        assert sniff_proof(b"\xff\xd8\xff\xe0xx") == "image/jpeg"
        for content, code in [(b"", "PROOF_REQUIRED"), (b"<html>", "PROOF_TYPE_NOT_ALLOWED"),
                              (b"%PDF-" + b"0" * rsvc.MAX_PROOF_BYTES, "PROOF_TOO_LARGE")]:
            with pytest.raises(ReversementError, match=code):
                sniff_proof(content)


# ====================================================================== access
class TestAccess:
    def test_entity_supervisor_reads_only_own_batches(self):
        sup = access(entity="AYUNTAMIENTO")
        assert sup.can_read(batch()) and not sup.treasury
        assert not sup.can_read(batch(beneficiary_entity_code="CAMARA_COMERCIO"))
        assert sup.entity_filter() == "AYUNTAMIENTO"
        assert access(view_all=True).entity_filter() is None

    def test_no_role_no_entity_is_refused(self):
        with pytest.raises(ReversementError, match="FORBIDDEN"):
            access().entity_filter()
        assert not access().can_read(batch())

    def test_actions_follow_four_eyes(self):
        b = batch("submitted", created_by=A, submitted_by=B)
        assert "approve" not in S.allowed_actions(b, access(A, approve=True))
        assert "approve" not in S.allowed_actions(b, access(B, approve=True))
        assert {"approve", "return"} <= set(S.allowed_actions(b, access(C, approve=True)))
        assert S.allowed_actions(batch("draft"), access(A, prepare=True))[:2] == ["refresh", "submit"]

    def test_executor_never_confirms(self):
        b = batch("executed", executed_by=A)
        assert "confirm" not in S.allowed_actions(b, access(A, approve=True))
        assert "confirm" in S.allowed_actions(b, access(B, entity="AYUNTAMIENTO"))
        assert "confirm" not in S.allowed_actions(b, access(B, entity="CAMARA_COMERCIO"))
        assert "transfer_order" not in S.allowed_actions(b, access(B, entity="AYUNTAMIENTO"))

    def test_resolve_access_honours_expired_and_revoked_grants(self):
        conn = Conn([("WITH perms AS", {"view_all": False, "can_prepare": True,
                                         "can_approve": False, "entity_code": "TESORO"})])
        acc = run(rsvc.resolve_access(conn, A))
        assert acc.can_prepare and acc.entity_code == "TESORO"
        q = conn.sql()[0]
        assert "up.expires_at IS NULL OR up.expires_at > now()" in q and "rp.granted" in q


# ====================================================================== creation
def create_conn(*, policy="transfer", shares=None, reversals=None, unique=False, entities=2):
    shares = shares if shares is not None else [
        {"share_kind": "allocation", "share_id": uuid4(), "payment_id": uuid4(),
         "amount": 600, "held_at": datetime(2026, 11, 10, tzinfo=timezone.utc)},
        {"share_kind": "payment", "share_id": uuid4(), "payment_id": uuid4(),
         "amount": 400, "held_at": datetime(2026, 10, 3, tzinfo=timezone.utc)},
    ]
    row = batch()
    return Conn([
        ("COUNT(*) FROM entities", entities),
        ("entity_reversement_policy($1)", policy),
        ("INSERT INTO reversement_batches", asyncpg.UniqueViolationError("dup") if unique else row),
        ("FROM v_payment_shares s\n    WHERE s.collector_entity_code = $1", shares),
        ("FROM reversement_lines l\n    JOIN reversement_batches b", reversals or []),
    ])


class TestCreate:
    P = dict(debtor="TESORO", beneficiary="AYUNTAMIENTO",
             period_start=date(2026, 11, 1), period_end=date(2026, 11, 30), actor=A)

    def test_lines_include_late_bookings_and_lock_the_pair(self):
        conn = create_conn()
        out = run(S.create(conn, **self.P))
        assert out["total_amount"] == 1000 and out["lines_count"] == 2
        assert any("pg_advisory_xact_lock" in q for q in conn.sql("exec"))
        held_until = [c[2] for c in conn.calls if "WHERE s.collector_entity_code = $1" in c[1]][0][2]
        assert held_until == datetime(2026, 12, 1, tzinfo=timezone.utc)  # whole period, older too
        assert any("SET LOCAL lock_timeout" in q for q in conn.sql("exec"))

    def test_state_budget_beneficiary_refused(self):
        with pytest.raises(ReversementError, match="BENEFICIARY_NOT_TRANSFER"):
            run(S.create(create_conn(policy="state_budget"), **{**self.P, "beneficiary": "DGT"}))

    def test_same_entity_and_unknown_entity(self):
        with pytest.raises(ReversementError, match="SAME_ENTITY"):
            run(S.create(create_conn(), **{**self.P, "beneficiary": "tesoro"}))
        with pytest.raises(ReversementError, match="ENTITY_NOT_FOUND"):
            run(S.create(create_conn(entities=1), **self.P))

    def test_nothing_or_negative(self):
        with pytest.raises(ReversementError, match="NOTHING_TO_TRANSFER"):
            run(S.create(create_conn(shares=[]), **self.P))
        rev = [{"share_kind": "payment", "share_id": uuid4(), "payment_id": uuid4(),
                "amount": 5000, "held_at": None}]
        with pytest.raises(ReversementError, match="NEGATIVE_BALANCE"):
            run(S.create(create_conn(reversals=rev), **self.P))

    def test_reversal_is_a_negative_line(self):
        rev = [{"share_kind": "payment", "share_id": uuid4(), "payment_id": uuid4(),
                "amount": 300, "held_at": None}]
        conn = create_conn(reversals=rev)
        out = run(S.create(conn, **self.P))
        assert out["total_amount"] == 700 and out["reversals"] == 1
        records = [c[2][0] for c in conn.calls if c[0] == "many"][0]
        assert [r[4] for r in records] == ["share", "share", "reversal"]
        assert records[-1][5] == -300

    def test_duplicate_period_is_a_conflict(self):
        with pytest.raises(ReversementError, match="BATCH_ALREADY_EXISTS_FOR_PERIOD"):
            run(S.create(create_conn(unique=True), **self.P))

    def test_concurrent_share_capture_is_a_conflict(self):
        conn = create_conn()

        async def boom(q, records):
            raise asyncpg.UniqueViolationError("uq_rl_active_share")
        conn.executemany = boom
        with pytest.raises(ReversementError, match="SHARES_ALREADY_IN_BATCH"):
            run(S.create(conn, **self.P))


# ====================================================================== transitions
def trans_conn(b, *, account=GOOD_ACCOUNT, stale=0, policy="transfer", source_owner="TESORO"):
    return Conn([
        ("FROM reversement_batches WHERE id = $1 FOR UPDATE", b),
        ("SELECT * FROM reversement_batches WHERE id = $1", b),
        ("entity_reversement_policy($1)", policy),
        ("FROM entity_bank_accounts WHERE id = $1", account),
        ("JOIN v_payment_shares s ON s.share_kind = l.share_kind", stale),
        ("WHERE id = $1 AND is_active AND accepts_collection", source_owner),
    ])


class TestTransitions:
    def test_submit_notifies_approvers_but_not_the_preparers(self, no_side_effects):
        b = batch("draft", created_by=A)
        conn = trans_conn(b)
        assert run(S.submit(conn, b["id"], B))["status"] == "submitted"
        assert any("status = 'submitted'" in q for q in conn.sql("exec"))
        kind, ref, kw = no_side_effects["sent"][0]
        assert kind == "approvers" and set(kw["exclude"]) == {A, B}

    def test_submit_guards(self, monkeypatch):
        with pytest.raises(ReversementError, match="INVALID_STATUS"):
            run(S.submit(trans_conn(batch("approved")), uuid4(), A))
        with pytest.raises(ReversementError, match="NO_REVERSEMENT_ACCOUNT"):
            run(S.submit(trans_conn(batch(destination_account_id=None)), uuid4(), A))
        other = {**GOOD_ACCOUNT, "entity_code": "CAMARA_COMERCIO"}
        with pytest.raises(ReversementError, match="NO_REVERSEMENT_ACCOUNT"):
            run(S.submit(trans_conn(batch(), account=other), uuid4(), A))
        with pytest.raises(ReversementError, match="SHARES_CHANGED"):
            run(S.submit(trans_conn(batch(), stale=1), uuid4(), A))
        with pytest.raises(ReversementError, match="BENEFICIARY_NOT_TRANSFER"):
            run(S.submit(trans_conn(batch(), policy="state_budget"), uuid4(), A))
        monkeypatch.setattr(rsvc, "_is_production", lambda: True)
        with pytest.raises(ReversementError, match="MOCK_ACCOUNT_IN_PRODUCTION"):
            run(S.submit(trans_conn(batch(), account={**GOOD_ACCOUNT, "is_mock": True}), uuid4(), A))

    def test_mock_allowed_outside_production(self):
        b = batch()
        assert run(S.submit(trans_conn(b, account={**GOOD_ACCOUNT, "is_mock": True}), b["id"], B))

    def test_four_eyes_on_approve_and_return(self):
        b = batch("submitted", created_by=A, submitted_by=B)
        for actor in (A, B):
            with pytest.raises(ReversementError, match="FOUR_EYES"):
                run(S.approve(trans_conn(b), b["id"], actor))
            with pytest.raises(ReversementError, match="FOUR_EYES"):
                run(S.send_back(trans_conn(b), b["id"], actor, "Montant à revoir svp"))
        assert run(S.approve(trans_conn(b), b["id"], C))["status"] == "approved"

    def test_auto_proposal_still_needs_two_people(self):
        b = batch("submitted", created_by=None, submitted_by=A)
        with pytest.raises(ReversementError, match="FOUR_EYES"):
            run(S.approve(trans_conn(b), b["id"], A))
        assert run(S.approve(trans_conn(b), b["id"], B))

    def test_reason_required(self):
        b = batch("submitted", created_by=A, submitted_by=B)
        with pytest.raises(ReversementError, match="REASON_REQUIRED"):
            run(S.send_back(trans_conn(b), b["id"], C, "court"))
        with pytest.raises(ReversementError, match="REASON_REQUIRED"):
            run(S.cancel(trans_conn(b), b["id"], C, "   "))

    def test_cancel_releases_lines_but_never_after_execution(self):
        b = batch("approved")
        conn = trans_conn(b)
        run(S.cancel(conn, b["id"], C, "Erreur de période constatée"))
        assert any("SET line_status = 'released'" in q for q in conn.sql("exec"))
        for st in ("executed", "confirmed", "cancelled"):
            with pytest.raises(ReversementError, match="INVALID_STATUS"):
                run(S.cancel(trans_conn(batch(st)), uuid4(), C, "Erreur de période constatée"))

    def test_execute_requires_valid_proof_before_any_upload(self, no_side_effects):
        b = batch("approved")
        today = datetime.now(timezone.utc).date()
        with pytest.raises(ReversementError, match="PROOF_TYPE_NOT_ALLOWED"):
            run(S.execute(trans_conn(b), b["id"], A, transfer_reference="VIR-1",
                          value_date=today, source_account_id=None, proof=b"MZ..", proof_filename="x.exe"))
        with pytest.raises(ReversementError, match="TRANSFER_REFERENCE_REQUIRED"):
            run(S.execute(trans_conn(b), b["id"], A, transfer_reference=" ab ",
                          value_date=today, source_account_id=None, proof=b"%PDF-1", proof_filename="o.pdf"))
        with pytest.raises(ReversementError, match="INVALID_VALUE_DATE"):
            run(S.execute(trans_conn(b), b["id"], A, transfer_reference="VIR-0001",
                          value_date=today + timedelta(days=30), source_account_id=None,
                          proof=b"%PDF-1", proof_filename="o.pdf"))
        with pytest.raises(ReversementError, match="INVALID_SOURCE_ACCOUNT"):
            run(S.execute(trans_conn(b, source_owner="AYUNTAMIENTO"), b["id"], A,
                          transfer_reference="VIR-0001", value_date=today, source_account_id=uuid4(),
                          proof=b"%PDF-1", proof_filename="o.pdf"))
        assert no_side_effects["uploads"] == []

    def test_execute_records_proof_hash_and_notifies_beneficiary(self, no_side_effects):
        b = batch("approved")
        conn = trans_conn(b)
        today = datetime.now(timezone.utc).date()
        out = run(S.execute(conn, b["id"], A, transfer_reference="VIR-0001", value_date=today,
                            source_account_id=uuid4(), proof=b"%PDF-1.4 x", proof_filename="o.pdf"))
        assert out["status"] == "executed"
        upd = [c for c in conn.calls if "SET status = 'executed'" in c[1]][0]
        assert len(upd[2][6]) == 64  # sha256 of the proof
        assert no_side_effects["sent"][0][0] == "beneficiary"

    def test_execute_race_deletes_orphan_proof(self, no_side_effects, monkeypatch):
        """Cancelled between the pre-check and the lock: the uploaded proof is removed."""
        deleted = []

        async def fake_delete(path):
            deleted.append(path)

        monkeypatch.setattr(rsvc, "_delete_proof", fake_delete)
        b = batch("approved")
        conn = trans_conn(b)
        conn.rules.insert(0, ("FROM reversement_batches WHERE id = $1 FOR UPDATE", batch("cancelled")))
        with pytest.raises(ReversementError, match="INVALID_STATUS"):
            run(S.execute(conn, b["id"], A, transfer_reference="VIR-0001",
                          value_date=datetime.now(timezone.utc).date(), source_account_id=None,
                          proof=b"%PDF-1.4 x", proof_filename="o.pdf"))
        assert len(no_side_effects["uploads"]) == 1
        assert deleted == [f"user-documents/{A}/{b['id']}/proof"]
        assert no_side_effects["sent"] == []

    def test_execute_success_keeps_proof(self, no_side_effects, monkeypatch):
        deleted = []

        async def fake_delete(path):
            deleted.append(path)

        monkeypatch.setattr(rsvc, "_delete_proof", fake_delete)
        b = batch("approved")
        run(S.execute(trans_conn(b), b["id"], A, transfer_reference="VIR-0001",
                      value_date=datetime.now(timezone.utc).date(), source_account_id=None,
                      proof=b"%PDF-1.4 x", proof_filename="o.pdf"))
        assert deleted == []

    def test_delete_proof_never_raises(self, monkeypatch):
        import importlib
        st = importlib.import_module("app.modules.documents.services.storage_service")

        class Boom:
            async def delete_file(self, path):
                raise RuntimeError("gcs down")

        monkeypatch.setattr(st, "firebase_storage_service", Boom())
        run(rsvc._delete_proof("p"))  # logged, not raised

    def test_execute_only_from_approved(self):
        for st in ("draft", "submitted", "executed"):
            with pytest.raises(ReversementError, match="INVALID_STATUS"):
                run(S.execute(trans_conn(batch(st)), uuid4(), A, transfer_reference="VIR-0001",
                              value_date=datetime.now(timezone.utc).date(), source_account_id=None,
                              proof=b"%PDF-1", proof_filename="o.pdf"))

    def test_confirm(self):
        b = batch("executed", executed_by=A)
        with pytest.raises(ReversementError, match="FORBIDDEN"):
            run(S.confirm(trans_conn(b), b["id"], access(A, approve=True), None))
        with pytest.raises(LookupError):
            run(S.confirm(trans_conn(b), b["id"], access(C, entity="CAMARA_COMERCIO"), None))
        assert run(S.confirm(trans_conn(b), b["id"], access(B, entity="AYUNTAMIENTO"), "ok"))["status"] == "confirmed"

    def test_detail_hides_other_entities_and_account_numbers(self):
        b = {**batch("executed"), "destination_number": "GQ00123456789", "source_number": None,
             "proof_file_path": "user-documents/x/y/proof"}
        conn = Conn([("FROM reversement_batches b", b)])
        with pytest.raises(LookupError):
            run(S.detail(conn, b["id"], access(C, entity="CAMARA_COMERCIO")))
        out = run(S.detail(conn, b["id"], access(B, view_all=True)))
        assert out["destination_account_masked"] == "•••• 6789"
        assert "proof_file_path" not in out and out["has_proof"] is True
        assert "GQ00123456789" not in str(out)


# ====================================================================== pending / jobs
class TestPendingAndJobs:
    def test_pending_filters_policy_per_entity_not_per_share(self):
        conn = Conn()
        run(S.pending(conn, entity="AYUNTAMIENTO"))
        q = conn.sql()[0]
        assert "SELECT code FROM entities WHERE entity_reversement_policy(code) = 'transfer'" in q
        assert "s.is_held AND NOT s.is_reversed" in q
        assert "-COALESCE(SUM(l.amount), 0) AS amount" in q  # reversals are deducted
        assert conn.calls[0][2][1] == "AYUNTAMIENTO"

    def test_monthly_proposal_waits_for_the_day(self, monkeypatch):
        conn = Conn([("rule_value", 5)])
        assert run(S.propose_monthly(conn, today=date(2026, 12, 3))) == {"created": 0, "skipped": 0, "errors": 0}

    def test_monthly_proposal_creates_once(self, monkeypatch):
        created = []

        async def pending(conn, **kw):
            assert kw["until"] == date(2026, 12, 1)
            return [{"debtor_entity_code": "TESORO", "beneficiary_entity_code": "AYUNTAMIENTO", "net": 10},
                    {"debtor_entity_code": "TESORO", "beneficiary_entity_code": "CAMARA_COMERCIO", "net": 5},
                    {"debtor_entity_code": "TESORO", "beneficiary_entity_code": "X", "net": -3}]

        async def create(conn, **kw):
            created.append(kw)
            return {}
        monkeypatch.setattr(S, "pending", staticmethod(pending))
        monkeypatch.setattr(S, "create", staticmethod(create))
        conn = Conn([("rule_value", 2),
                     ("FROM reversement_batches\n                WHERE debtor_entity_code",
                      lambda q, a: 1 if a[1] == "CAMARA_COMERCIO" else None)])
        stats = run(S.propose_monthly(conn, today=date(2026, 12, 2)))
        assert stats == {"created": 1, "skipped": 1, "errors": 0}
        assert created[0]["origin"] == "auto" and created[0]["actor"] is None
        assert created[0]["period_start"] == date(2026, 11, 1)

    def test_overdue_alert_once_a_day(self, no_side_effects):
        b = {**batch("approved"), "approved_at": datetime.now(timezone.utc) - timedelta(days=12)}
        conn = Conn([("rule_value", 10), ("WHERE b.status = 'approved' AND b.approved_at", [b])])
        assert run(S.overdue_alerts(conn)) == 1
        q = [c for c in conn.calls if "b.status = 'approved'" in c[1]][0][1]
        assert "ev.action = 'overdue_alert'" in q and "interval '23 hours'" in q

    def test_scheduler_job_locked(self):
        src = _src("core/scheduler.py")
        assert '"reversement-monthly"' in src
        assert "pg_try_advisory_lock(hashtext('reversement-monthly'))" in src
        assert "pg_advisory_unlock(hashtext('reversement-monthly'))" in src

    def test_notifications_wired(self):
        src = _src("modules/communications/handlers/notification_handler.py")
        for code, ev in [("reversement_to_approve", "REVERSEMENT_TO_APPROVE"),
                         ("reversement_executed", "REVERSEMENT_EXECUTED"),
                         ("reversement_overdue", "REVERSEMENT_OVERDUE")]:
            assert f'template_code="{code}"' in src and f'"{code}": "{ev}"' in src

    def test_notification_failure_never_raises(self, monkeypatch):
        # Real implementation (not the fixture stub): a broken query is swallowed.
        monkeypatch.undo()
        conn = Conn([("FROM users u", RuntimeError("db down"))])
        assert run(S._notify_approvers(conn, batch(), exclude=[A])) == 0


# ====================================================================== policies
class TestPolicies:
    def test_treasury_is_always_state_budget(self):
        with pytest.raises(ReversementError, match="TREASURY_IS_STATE_BUDGET"):
            run(S.set_policy(Conn(), "tesoro", "transfer", A, None))

    def test_set_policy_is_audited(self):
        conn = Conn([("SELECT 1 FROM entities", 1), ("SELECT policy FROM", "state_budget"),
                     ("entity_reversement_policy($1)", "transfer")])
        out = run(S.set_policy(conn, "itv", "transfer", A, "Budget autonome"))
        assert out == {"entity_code": "ITV", "policy": "transfer", "effective_policy": "transfer"}
        assert any("INSERT INTO audit_logs" in q and "reversement_policy_changed" in q for q in conn.sql("exec"))

    def test_clear_policy_inherits(self):
        conn = Conn([("SELECT 1 FROM entities", 1), ("entity_reversement_policy($1)", "state_budget")])
        run(S.set_policy(conn, "ITV", None, A, None))
        assert any("DELETE FROM entity_reversement_policies" in q for q in conn.sql("exec"))

    def test_invalid_policy(self):
        with pytest.raises(ReversementError, match="INVALID_POLICY"):
            run(S.set_policy(Conn(), "ITV", "split", A, None))


# ====================================================================== documents
class TestDocuments:
    def _conn(self, **kw):
        b = {**batch("approved"), "beneficiary_name": "<script>alert(1)</script>",
             "debtor_name": "Tesoro", "dest_bank": "BANGE", "dest_number": "GQ001", "dest_iban": None,
             "dest_mock": False, "dest_label": "x", "src_bank": None, "src_number": None,
             "created_by_name": "A", "submitted_by_name": "B", "approved_by_name": "C",
             "approved_at": datetime(2026, 12, 3), "transfer_reference": None, "value_date": None}
        b.update(kw)
        lines = [{"line_type": "share", "amount": 1000, "held_at": datetime(2026, 11, 2),
                  "payment_reference": "=HYPERLINK(\"http://x\")", "payment_method": "cash",
                  "request_reference": "+SR-1"}]
        return Conn([("FROM reversement_batches b", b), ("FROM reversement_lines l", lines)])

    def test_transfer_order_escapes_and_guards(self, monkeypatch):
        from app.modules.payments.services import reversement_documents as docs
        captured = {}
        monkeypatch.setattr(docs, "_pdf", lambda body: captured.setdefault("body", body) and b"%PDF")
        run(docs.transfer_order_pdf(self._conn(), uuid4(), "fr", production=False))
        assert "<script>" not in captured["body"] and "&lt;script&gt;" in captured["body"]
        assert "Ordre de virement" in captured["body"] and "GQ001" in captured["body"]
        with pytest.raises(ReversementError, match="INVALID_STATUS"):
            run(docs.transfer_order_pdf(self._conn(status="submitted"), uuid4(), "fr", production=False))
        with pytest.raises(ReversementError, match="MOCK_ACCOUNT_IN_PRODUCTION"):
            run(docs.transfer_order_pdf(self._conn(dest_mock=True), uuid4(), "es", production=True))

    def test_mock_order_is_marked_outside_production(self, monkeypatch):
        from app.modules.payments.services import reversement_documents as docs
        captured = {}
        monkeypatch.setattr(docs, "_pdf", lambda body: captured.setdefault("body", body) and b"%PDF")
        run(docs.transfer_order_pdf(self._conn(dest_mock=True), uuid4(), "en", production=False))
        assert "FICTITIOUS ACCOUNT" in captured["body"]

    def test_statement_xlsx_neutralises_formulas(self):
        from openpyxl import load_workbook
        from io import BytesIO

        from app.modules.payments.services import reversement_documents as docs
        data = run(docs.statement(self._conn(), uuid4(), "es", "xlsx"))
        ws = load_workbook(BytesIO(data)).active
        values = [c.value for row in ws.iter_rows() for c in row if c.value is not None]
        assert "'=HYPERLINK(\"http://x\")" in values and "'+SR-1" in values
        assert 1000.0 in values  # amounts stay numeric


# ====================================================================== listing at scale
class TestListingAtScale:
    def test_summary_is_one_scoped_query(self):
        rows = [{"status": "approved", "n": 3, "amount": 900, "overdue": 2},
                {"status": "draft", "n": 1, "amount": 50, "overdue": 0}]
        conn = Conn([("GROUP BY b.status", rows)])
        out = run(S.summary(conn, entity="AYUNTAMIENTO"))
        assert len(conn.calls) == 1 and conn.calls[0][2] == ("AYUNTAMIENTO",)
        assert out["overdue"] == 2
        assert out["by_status"]["approved"] == {"count": 3, "amount": 900.0}
        assert out["by_status"]["confirmed"] == {"count": 0, "amount": 0.0}
        assert "REVERSEMENT_EXECUTION_SLA_DAYS" in conn.sql()[0]

    def test_summary_without_scope_is_forbidden_for_outsiders(self):
        with pytest.raises(ReversementError, match="FORBIDDEN"):
            access(C).entity_filter()

    def test_list_filters_are_bound_and_search_is_literal(self):
        conn = Conn([("COUNT(*)", 0)])
        run(S.list_batches(conn, entity=None, status="approved", beneficiary="CAMARA_COMERCIO",
                           q="50%_x", limit=10, offset=20))
        count_args, list_args = conn.calls[0][2], conn.calls[1][2]
        assert count_args == (None, "approved", "CAMARA_COMERCIO", "%50\\%\\_x%")
        assert list_args == count_args + (10, 20)
        assert "ILIKE $4" in conn.sql()[1] and "LIMIT $5 OFFSET $6" in conn.sql()[1]

    def test_empty_search_is_no_filter(self):
        conn = Conn([("COUNT(*)", 0)])
        run(S.list_batches(conn, entity=None, q="   "))
        assert conn.calls[0][2][3] is None

    def test_lines_are_paged_with_stable_order(self):
        conn = Conn([("COUNT(*)", 250)])
        out = run(S.lines(conn, uuid4(), limit=100, offset=200))
        assert out["total"] == 250
        q = conn.sql("fetch")[0]
        assert q.endswith("LIMIT $2 OFFSET $3") and "l.id" in q.split("ORDER BY")[1]
        assert conn.calls[1][2][1:] == (100, 200)

    def test_detail_embeds_first_page_only(self):
        b = batch("draft", proof_file_path=None, destination_number="GQ123456789")
        conn = Conn([("FROM reversement_batches b", b), ("COUNT(*)", 1000)])
        out = run(S.detail(conn, b["id"], access(B, view_all=True)))
        assert out["lines_total"] == 1000
        lines_q = [c for c in conn.calls if c[0] == "fetch" and "reversement_lines l" in c[1]]
        assert lines_q[0][2][1] == rsvc.DETAIL_LINES

    def test_new_routes_registered(self):
        from app.modules.payments.api.reversement_routes import router
        paths = {(r.path, tuple(sorted(r.methods))) for r in router.routes}
        assert ("/treasury/reversements/summary", ("GET",)) in paths
        assert ("/treasury/reversements/batches/{batch_id}/lines", ("GET",)) in paths
        src = _src("modules/payments/api/reversement_routes.py")
        # /lines goes through the same no-enumeration read check as the documents.
        body = src.split('"/batches/{batch_id}/lines"')[1].split("@router")[0]
        assert "await _readable(db, batch_id, current_user)" in body


# ====================================================================== routes / wiring
class TestRoutes:
    def test_routes_registered_with_permissions(self):
        from app.modules.payments.api.reversement_routes import router
        paths = {(r.path, tuple(sorted(r.methods))) for r in router.routes}
        for p, m in [("/treasury/reversements/pending", "GET"),
                     ("/treasury/reversements/batches", "POST"),
                     ("/treasury/reversements/batches/{batch_id}/approve", "POST"),
                     ("/treasury/reversements/batches/{batch_id}/execute", "POST"),
                     ("/treasury/reversements/batches/{batch_id}/confirm", "POST"),
                     ("/treasury/reversements/batches/{batch_id}/transfer-order", "GET"),
                     ("/treasury/reversements/policies/{entity_code}", "PUT")]:
            assert (p, (m,)) in paths
        src = _src("modules/payments/api/reversement_routes.py")
        assert src.count('permission_required("treasury.prepare_reversement")') == 3
        assert src.count('permission_required("treasury.approve_reversement")') == 2
        assert src.count("permission_required_any(*TREASURY_ACTORS)") == 4
        assert src.count('permission_required("treasury.manage_settings")') == 2
        assert src.count('extra="forbid"') == 4
        assert '"Cache-Control": "no-store"' in src
        assert "reversement_routes import router as reversement_router" in _src("main.py")

    def test_not_found_and_not_yours_look_the_same(self):
        from app.modules.payments.api.reversement_routes import _http
        assert _http(LookupError("x")).status_code == 404
        assert _http(ReversementError("FOUR_EYES")).status_code == 409
        assert _http(ReversementError("SOMETHING_NEW")).status_code == 422


# ====================================================================== basis + analyst
class TestBasisAndAnalyst:
    def test_basis_reads_held_shares_and_policy(self):
        from app.modules.payments.services import payment_allocation_service as pas
        conn = Conn()
        now = datetime.now(timezone.utc)
        run(pas.reversement_basis(conn, start=now, end=now, beneficiary="AYUNTAMIENTO", period="month"))
        q = conn.sql()[0]
        assert "FROM v_payment_shares s" in q and "s.is_held AND NOT s.is_reversed" in q
        assert "entity_reversement_policy(s.beneficiary_entity_code) AS policy" in q

    def test_basis_splits_transfer_and_state_budget(self):
        from app.modules.payments.services import payment_allocation_service as pas
        rows = [{"period_start": date(2026, 11, 1), "beneficiary": b, "beneficiary_name": b, "policy": p,
                 "payments": 1, "shares": 1, "total": 100, "collected_directly": 0,
                 "collected_by_others": 100, "in_batches": 0, "collectors": ["TESORO"]}
                for b, p in (("AYUNTAMIENTO", "transfer"), ("DGT", "state_budget"))]
        out = run(pas.reversement_basis(Conn([("v_payment_shares", rows)]), start=None, end=None,
                                        beneficiary=None, period="month"))
        assert (out[0]["to_transfer"], out[0]["state_budget"]) == (100, 0)
        assert (out[1]["to_transfer"], out[1]["state_budget"]) == (0, 100)

    def test_analyst_tools_scoped(self):
        from app.modules.shared.services.analyst_scope import AnalystScope, ScopeDenied
        from app.modules.shared.services.supervisor_collection_tools import COLLECTION_FUNCTION_MAP
        fn = COLLECTION_FUNCTION_MAP["get_reversement_status"]
        with pytest.raises(ScopeDenied):
            run(fn(Conn()))
        conn = Conn()
        run(fn(conn, _scope=AnalystScope(user_id="u", is_admin=False, entity_codes=("AYUNTAMIENTO",))))
        q = conn.sql()[0]
        assert "b.beneficiary_entity_code = ANY($1::text[])" in q and conn.calls[0][2][0] == ["AYUNTAMIENTO"]
        conn = Conn()
        run(COLLECTION_FUNCTION_MAP["get_beneficiary_allocations"](
            conn, _scope=AnalystScope(user_id="u", is_admin=False, entity_codes=("CAMARA_COMERCIO",))))
        assert "s.beneficiary_entity_code = ANY(" in conn.sql()[0]
