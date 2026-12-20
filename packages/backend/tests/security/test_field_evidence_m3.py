"""Phase M3 — field evidence (photos, signature file, GPS, company position)
and the debts cleared with it (debug import probes, availability checks,
template options referential)."""

import asyncio
import base64
import hashlib
import io
import json
import pathlib
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from PIL import Image

from app.modules.inspections.services import field_evidence_service as fes
from app.modules.inspections.services.field_evidence_service import (
    FieldEvidenceService,
    decode_signature,
    haversine_m,
    offsite_status,
    parse_device_time,
    photo_required_for,
    process_image,
    sniff_image_mime,
)
from app.modules.inspections.services.field_scope import FieldError, FIELD_ERROR_MESSAGES

BACKEND = pathlib.Path(__file__).resolve().parents[2]
MIGRATION = BACKEND / "database" / "migrations" / "358_field_evidence.sql"


def run(coro):
    return asyncio.run(coro)


def _png(size=(40, 30), color=(200, 10, 10)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _jpeg_with_exif_gps(lat=3.75, lng=8.78) -> bytes:
    img = Image.new("RGB", (64, 48), (10, 120, 30))
    exif = Image.Exif()
    exif[306] = "2026:12:19 10:30:00"
    gps = {
        1: "N", 2: (int(lat), int((lat % 1) * 60), 0.0),
        3: "E", 4: (int(lng), int((lng % 1) * 60), 0.0),
    }
    exif[0x8825] = gps
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif)
    return buf.getvalue()


# ------------------------------------------------------------------ pure

class TestPure:
    def test_haversine_300m(self):
        # 0.0027° of latitude ≈ 300 m
        d = haversine_m(3.7500, 8.7800, 3.7527, 8.7800)
        assert 295 < d < 305

    def test_sniff(self):
        assert sniff_image_mime(_png()) == "image/png"
        assert sniff_image_mime(_jpeg_with_exif_gps()) == "image/jpeg"
        assert sniff_image_mime(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"
        assert sniff_image_mime(b"%PDF-1.7 fake") is None

    def test_process_png_hashes(self):
        raw = _png()
        img = process_image(raw)
        assert img.mime_type == "image/png"
        assert img.original_sha256 == hashlib.sha256(raw).hexdigest()
        assert img.sha256 == hashlib.sha256(img.stored).hexdigest()
        assert (img.width, img.height) == (40, 30)

    def test_declared_type_ignored_fake_jpeg_refused(self):
        with pytest.raises(FieldError) as e:
            process_image(b"\xff\xd8\xff" + b"not really a jpeg" * 10)
        assert e.value.code == "EVIDENCE_NOT_AN_IMAGE"

    def test_non_image_refused(self):
        with pytest.raises(FieldError) as e:
            process_image(b"<script>alert(1)</script>")
        assert e.value.code == "EVIDENCE_NOT_AN_IMAGE"

    def test_size_limit(self):
        with pytest.raises(FieldError) as e:
            process_image(_png(), max_bytes=10)
        assert e.value.code == "EVIDENCE_TOO_LARGE"

    def test_empty(self):
        with pytest.raises(FieldError) as e:
            process_image(b"")
        assert e.value.code == "EVIDENCE_EMPTY"

    def test_exif_extracted_then_stripped(self):
        img = process_image(_jpeg_with_exif_gps(3.75, 8.5))
        assert img.exif_latitude == pytest.approx(3.75, abs=0.001)
        assert img.exif_longitude == pytest.approx(8.5, abs=0.001)
        assert img.exif_taken_at == datetime(2026, 12, 19, 10, 30, tzinfo=timezone.utc)
        stored_exif = Image.open(io.BytesIO(img.stored)).getexif()
        assert not stored_exif.get_ifd(0x8825)
        assert 306 not in stored_exif

    def test_signature_decode(self):
        raw = _png()
        url = "data:image/png;base64," + base64.b64encode(raw).decode()
        assert decode_signature(url) == raw
        for bad in ("data:image/png,xxx", "!!!", ""):
            with pytest.raises(FieldError) as e:
                decode_signature(bad)
            assert e.value.code == "SIGNATURE_INVALID"

    def test_device_time(self):
        now = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
        assert parse_device_time(None, now) is None
        ms = (now - timedelta(minutes=3)).timestamp() * 1000
        assert parse_device_time(ms, now) == now - timedelta(minutes=3)
        assert parse_device_time(str(int(ms)), now) == now - timedelta(minutes=3)
        # A clock running ahead never blocks evidence: device time dropped.
        assert parse_device_time((now + timedelta(hours=2)).isoformat(), now) is None
        assert parse_device_time(now + timedelta(minutes=5), now) == now + timedelta(minutes=5)
        with pytest.raises(FieldError) as e:
            parse_device_time("yesterday", now)
        assert e.value.code == "DEVICE_TIME_INVALID"

    def test_offsite_threshold_strict(self):
        assert not offsite_status(None, 150)
        assert not offsite_status(150.0, 150)
        assert offsite_status(150.1, 150)

    def test_photo_rule(self):
        rules = ["non_conforme", "mise_en_demeure", "seal"]
        assert photo_required_for("seal", rules)
        assert not photo_required_for("conforme", rules)

    def test_gps_columns(self):
        now = datetime.now(timezone.utc)
        with pytest.raises(FieldError) as e:
            FieldEvidenceService.gps_columns({"gps_latitude": 3.7}, now)
        assert e.value.code == "GPS_INCOMPLETE"
        with pytest.raises(FieldError) as e:
            FieldEvidenceService.gps_columns({"gps_latitude": 95, "gps_longitude": 8}, now)
        assert e.value.code == "GPS_OUT_OF_RANGE"
        cols = FieldEvidenceService.gps_columns(
            {"gps_latitude": 3.75, "gps_longitude": 8.78, "gps_accuracy": 12}, now)
        assert cols["gps_received_at"] == now and cols["gps_accuracy"] == 12.0

    def test_every_error_code_translated(self):
        src = (BACKEND / "app/modules/inspections/services/field_evidence_service.py").read_text(
            encoding="utf-8")
        import re
        codes = set(re.findall(r'(?:FieldError|FieldScopeError|FieldConflictError|StorageUnavailable)\("([A-Z_]+)"', src))
        codes.add("EVIDENCE_URL_NOT_ALLOWED")
        missing = sorted(c for c in codes if c not in FIELD_ERROR_MESSAGES)
        assert not missing, missing


# ------------------------------------------------------------ fake conn

class FakeConn:
    """Minimal asyncpg stand-in routing on SQL fragments."""

    def __init__(self, *, photos=0, rules=None, company=None, inspection=None):
        self.photos = photos
        self.rules = rules or {}
        self.company = company          # dict(latitude, longitude) or None
        self.inspection = inspection or {}
        self.executed = []

    async def fetchval(self, sql, *args):
        if "FROM system_rules" in sql:
            v = self.rules.get(args[0])
            return json.dumps(v) if v is not None else None
        if "COUNT(*) FROM field_inspection_evidence" in sql:
            return self.photos
        if sql.strip().startswith("UPDATE companies"):
            if self.company is None:
                self.company = {"latitude": args[1], "longitude": args[2]}
                return args[0]
            return None
        return None

    async def fetchrow(self, sql, *args):
        if "FROM field_inspections WHERE id" in sql:
            return self.inspection
        if "FROM companies WHERE id" in sql:
            return self.company
        return None

    async def execute(self, sql, *args):
        self.executed.append((sql, args))


class TestService:
    def test_photo_required_refused_without_photo(self):
        conn = FakeConn(photos=0)
        with pytest.raises(FieldError) as e:
            run(FieldEvidenceService.require_photo(conn, uuid4(), "non_conforme"))
        assert e.value.code == "PHOTO_REQUIRED"
        assert e.value.extra == {"trigger": "non_conforme"}

    def test_photo_required_ok_with_photo(self):
        run(FieldEvidenceService.require_photo(FakeConn(photos=1), uuid4(), "seal"))

    def test_photo_not_required_for_other_trigger(self):
        run(FieldEvidenceService.require_photo(FakeConn(photos=0), uuid4(), "conforme"))

    def test_rule_can_relax_a_trigger(self):
        conn = FakeConn(photos=0, rules={"FIELD_PHOTO_REQUIRED_RESULTS": ["seal"]})
        run(FieldEvidenceService.require_photo(conn, uuid4(), "mise_en_demeure"))
        with pytest.raises(FieldError):
            run(FieldEvidenceService.require_photo(conn, uuid4(), "seal"))

    def _insp(self, lat, lng, acc):
        return {"id": uuid4(), "company_id": uuid4(), "gps_latitude": lat,
                "gps_longitude": lng, "gps_accuracy": acc,
                "gps_captured_at": None, "gps_received_at": datetime.now(timezone.utc)}

    def test_first_precise_visit_captures_position(self):
        conn = FakeConn(company=None, inspection=self._insp(3.75, 8.78, 12))
        out = run(FieldEvidenceService.evaluate_location(conn, uuid4(), capture=True))
        assert out["captured"] is True and out["distance_m"] == 0.0 and not out["off_site"]

    def test_imprecise_fix_never_captures(self):
        conn = FakeConn(company=None, inspection=self._insp(3.75, 8.78, 80))
        out = run(FieldEvidenceService.evaluate_location(conn, uuid4(), capture=True))
        assert out == {"distance_m": None, "off_site": False, "captured": False}
        assert conn.company is None

    def test_position_never_overwritten_and_300m_flagged(self):
        conn = FakeConn(company={"latitude": 3.7500, "longitude": 8.7800},
                        inspection=self._insp(3.7527, 8.7800, 10))
        out = run(FieldEvidenceService.evaluate_location(conn, uuid4(), capture=True))
        assert out["captured"] is False
        assert conn.company == {"latitude": 3.7500, "longitude": 8.7800}
        assert out["off_site"] is True and 295 < out["distance_m"] < 305
        upd = [a for s, a in conn.executed if "SET distance_m" in s]
        assert upd and upd[-1][2] is True

    def test_off_site_threshold_from_rule(self):
        conn = FakeConn(company={"latitude": 3.7500, "longitude": 8.7800},
                        inspection=self._insp(3.7527, 8.7800, 10),
                        rules={"FIELD_OFFSITE_DISTANCE_M": 500})
        out = run(FieldEvidenceService.evaluate_location(conn, uuid4(), capture=False))
        assert out["off_site"] is False

    def test_supervisor_only(self):
        with pytest.raises(FieldError) as e:
            run(FieldEvidenceService.off_site_list(FakeConn(), {"is_supervisor": False}))
        assert e.value.code == "SUPERVISOR_ONLY"

    def test_review_needs_note(self):
        with pytest.raises(FieldError) as e:
            run(FieldEvidenceService.review_off_site(
                FakeConn(), {"is_supervisor": True}, uuid4(), uuid4(), "short"))
        assert e.value.code == "REVIEW_NOTE_REQUIRED"

    def test_storage_failure_is_503(self, monkeypatch):
        import importlib
        ss = importlib.import_module("app.modules.documents.services.storage_service")

        async def boom():
            raise RuntimeError("bucket down")
        monkeypatch.setattr(ss, "ensure_storage_initialized", boom)
        with pytest.raises(FieldError) as e:
            run(fes._upload("u", "i", "f.png", b"x", "image/png"))
        assert e.value.code == "STORAGE_UNAVAILABLE" and e.value.status_code == 503


# -------------------------------------------------- inspection service

class _DutyConn:
    """Fake conn for separation-of-duties / ownership checks."""

    def __init__(self, *, inspection=None, company=None, source=None, own_work=False):
        self.inspection = inspection
        self.company = company
        self.source = source
        self.own_work = own_work
        self.executed = []

    async def fetchrow(self, sql, *args):
        if "FOR UPDATE" in sql and "FROM field_inspections" in sql:
            return self.inspection
        if "FROM companies WHERE id" in sql:
            return self.company
        if "FROM field_inspections WHERE id" in sql:
            return self.source
        if sql.strip().startswith("UPDATE field_inspections"):
            return {"id": args[0], "off_site_reviewed_at": datetime.now(timezone.utc),
                    "off_site_review_note": args[2]}
        return None

    async def fetchval(self, sql, *args):
        if "agent_id = $2" in sql:
            return 1 if self.own_work else None
        return None

    async def execute(self, sql, *args):
        self.executed.append((sql, args))


class TestSecurityHardening:
    """Findings of the automated security review on PR #164."""

    ENTITY, SITE = uuid4(), uuid4()

    def _ctx(self):
        return {"is_supervisor": True, "entity_id": self.ENTITY,
                "entity_location_id": self.SITE, "entity_code": "TESORO",
                "is_main_office": False}

    @pytest.mark.parametrize("side", [7000, 9000], ids=["49MP-warn-zone", "81MP-pillow-error"])
    def test_pixel_bomb_refused_before_decoding(self, monkeypatch, side):
        # 49 MP: Pillow would only warn (cap 40 MP) -> our explicit check.
        # 81 MP: Pillow raises on open -> mapped to the same code.
        # Either way load() must never run.
        buf = io.BytesIO()
        Image.new("L", (side, side), 0).save(buf, format="PNG")
        big = buf.getvalue()
        called = []
        monkeypatch.setattr(Image.Image, "load", lambda self: called.append(1))
        with pytest.raises(FieldError) as e:
            process_image(big, max_bytes=len(big) + 1)
        assert e.value.code == "EVIDENCE_TOO_MANY_PIXELS"
        assert not called

    def test_signature_pixel_cap_is_smaller(self):
        sig = _png(size=(2500, 2000))  # 5 MP: fine for a photo, not a signature
        process_image(sig, max_bytes=len(sig) + 1)
        with pytest.raises(FieldError) as e:
            process_image(sig, max_bytes=len(sig) + 1, max_pixels=fes.MAX_SIGNATURE_PIXELS)
        assert e.value.code == "EVIDENCE_TOO_MANY_PIXELS"

    def _off_site(self, agent):
        return {"id": uuid4(), "agent_id": agent, "entity_id": self.ENTITY,
                "entity_location_id": self.SITE, "off_site": True,
                "off_site_reviewed_at": None}

    def test_self_review_forbidden(self):
        me = uuid4()
        conn = _DutyConn(inspection=self._off_site(me))
        with pytest.raises(FieldError) as e:
            run(FieldEvidenceService.review_off_site(
                conn, self._ctx(), uuid4(), me, "justification longue"))
        assert e.value.code == "SELF_REVIEW_FORBIDDEN"
        assert not conn.executed

    def test_review_by_other_supervisor_ok(self, monkeypatch):
        async def _noop(*a, **k):
            return None
        monkeypatch.setattr(fes, "_audit", _noop)
        conn = _DutyConn(inspection=self._off_site(uuid4()))
        out = run(FieldEvidenceService.review_off_site(
            conn, self._ctx(), uuid4(), uuid4(), "justification longue"))
        assert out["off_site_review_note"] == "justification longue"

    def _company(self):
        return {"id": uuid4(), "latitude": 3.75, "longitude": 8.78,
                "geo_accuracy_m": 10, "geo_inspection_id": uuid4()}

    def test_reset_refused_when_position_captured_by_other_entity(self):
        conn = _DutyConn(company=self._company(),
                         source={"agent_id": uuid4(), "entity_id": uuid4(),
                                 "entity_location_id": self.SITE})
        with pytest.raises(FieldError) as e:
            run(FieldEvidenceService.reset_company_location(
                conn, self._ctx(), uuid4(), uuid4(), "position erronée relevée"))
        assert e.value.code == "LOCATION_OWNED_BY_OTHER_ENTITY"
        assert not conn.executed

    def test_reset_refused_when_position_captured_by_other_site(self):
        conn = _DutyConn(company=self._company(),
                         source={"agent_id": uuid4(), "entity_id": self.ENTITY,
                                 "entity_location_id": uuid4()})
        with pytest.raises(FieldError) as e:
            run(FieldEvidenceService.reset_company_location(
                conn, self._ctx(), uuid4(), uuid4(), "position erronée relevée"))
        assert e.value.code == "LOCATION_OWNED_BY_OTHER_ENTITY"

    def test_reset_refused_on_own_field_work(self):
        conn = _DutyConn(company=self._company(), own_work=True,
                         source={"agent_id": uuid4(), "entity_id": self.ENTITY,
                                 "entity_location_id": self.SITE})
        with pytest.raises(FieldError) as e:
            run(FieldEvidenceService.reset_company_location(
                conn, self._ctx(), uuid4(), uuid4(), "position erronée relevée"))
        assert e.value.code == "SELF_REVIEW_FORBIDDEN"
        assert not conn.executed

    def test_reset_only_touches_own_scope_unreviewed(self, monkeypatch):
        async def _noop(*a, **k):
            return None
        monkeypatch.setattr(fes, "_audit", _noop)
        conn = _DutyConn(company=self._company(),
                         source={"agent_id": uuid4(), "entity_id": self.ENTITY,
                                 "entity_location_id": self.SITE})
        out = run(FieldEvidenceService.reset_company_location(
            conn, self._ctx(), uuid4(), uuid4(), "position erronée relevée"))
        assert out["reset"] is True
        upd = [(q, a) for q, a in conn.executed if "UPDATE field_inspections" in q]
        assert len(upd) == 1
        q, a = upd[0]
        assert "off_site_reviewed_at IS NULL" in q and "entity_id = $2" in q
        assert a[1] == self.ENTITY and a[2] == self.SITE


class TestInspectionServiceGuards:
    def test_client_photo_urls_refused(self, monkeypatch):
        from app.modules.inspections.services import inspection_service as svc
        agent = uuid4()

        async def get_by_id(conn, iid):
            return {"id": iid, "agent_id": agent, "status": "in_progress"}
        monkeypatch.setattr(svc.InspectionRepository, "get_by_id", get_by_id)
        with pytest.raises(FieldError) as e:
            run(svc.InspectionService.update_inspection(
                FakeConn(), uuid4(), agent, {"photos": ["https://evil.example/x.jpg"]}))
        assert e.value.code == "EVIDENCE_URL_NOT_ALLOWED"

    def test_seal_client_photo_url_refused(self, monkeypatch):
        from app.modules.inspections.services import inspection_service as svc
        agent = uuid4()

        class C(FakeConn):
            async def fetchrow(self, sql, *args):
                return {"id": args[0]}
        async def get_by_id(conn, iid):
            return {"id": iid, "agent_id": agent, "status": "in_progress",
                    "entity_id": uuid4()}
        monkeypatch.setattr(svc.InspectionRepository, "get_by_id", get_by_id)
        with pytest.raises(FieldError) as e:
            run(svc.InspectionService.propose_seal(
                C(), uuid4(), agent, "refus_controle", photo="https://evil.example/s.jpg"))
        assert e.value.code == "EVIDENCE_URL_NOT_ALLOWED"

    def test_complete_and_med_and_seal_call_require_photo(self):
        src = (BACKEND / "app/modules/inspections/services/inspection_service.py").read_text(
            encoding="utf-8")
        for trigger in ('"non_conforme"', '"mise_en_demeure"', '"seal"'):
            assert f"require_photo(conn, inspection_id, {trigger})" in src, trigger
        assert src.count("evaluate_location(conn, inspection_id, capture=True)") == 3


# ------------------------------------------------------- schema / routes

class TestSchemaAndRoutes:
    sql = MIGRATION.read_text(encoding="utf-8")

    def test_append_only_ledger(self):
        assert "trg_field_evidence_append_only" in self.sql
        assert "BEFORE UPDATE OR DELETE ON field_inspection_evidence" in self.sql
        assert "FIELD_EVIDENCE_APPEND_ONLY" in self.sql

    def test_rules_seeded(self):
        for code, val in (("FIELD_GPS_MAX_ACCURACY_M", "'50'"),
                          ("FIELD_OFFSITE_DISTANCE_M", "'150'"),
                          ("FIELD_PHOTO_REQUIRED_RESULTS", "non_conforme")):
            assert code in self.sql and val in self.sql

    def test_company_position_guarded(self):
        assert "companies_geo_coherent" in self.sql
        assert "geo_source IN ('field_inspection')" in self.sql

    def test_update_model_bounds(self):
        from pydantic import ValidationError
        from app.modules.inspections.models.inspection import InspectionUpdate
        with pytest.raises(ValidationError):
            InspectionUpdate(gps_latitude=91, gps_longitude=8)
        with pytest.raises(ValidationError):
            InspectionUpdate(gps_latitude=3, gps_longitude=8, gps_accuracy=-1)

    def test_photo_route_uses_server_evidence(self):
        src = (BACKEND / "app/modules/inspections/api/inspection_routes.py").read_text(
            encoding="utf-8")
        assert "FieldEvidenceService.add_photo" in src
        assert "firebase_storage_service.upload_user_document" not in src
        assert '"/supervisor/off-site"' in src and '"/{inspection_id}/off-site/review"' in src
        assert '"/companies/{company_id}/location/reset"' in src

    def test_template_options_referential(self):
        from typing import get_args
        from app.modules.inspections.api import mission_routes
        from app.modules.inspections.models.planning import Recurrence
        out = run(mission_routes.template_options(current_user=None, _=None))
        assert out["recurrences"] == list(get_args(Recurrence))
        assert out["days_of_week"] == list(range(7))


# --------------------------------------------------------------- debts

class TestDebts:
    def test_debug_probe_helper(self):
        from app.main import _import_attrs
        (fn,) = _import_attrs("json", "dumps")
        assert fn is json.dumps
        (sub,) = _import_attrs("email", "mime")      # submodule fallback
        assert sub.__name__ == "email.mime"
        with pytest.raises(ImportError):
            _import_attrs("app.does_not_exist", "x")
        with pytest.raises(ImportError):
            _import_attrs("json", "no_such_attr_or_module")

    def test_tool_registry_require(self):
        from app.modules.shared.services.tool_registry import _require
        _require("json", "dumps")
        with pytest.raises(ImportError):
            _require("json", "nope")

    def test_off_site_tool_registered(self):
        from app.modules.shared.services.supervisor_planning_tools import PLANNING_FUNCTION_MAP
        assert "list_off_site_inspections" in PLANNING_FUNCTION_MAP
