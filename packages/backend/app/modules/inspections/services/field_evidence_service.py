"""Field evidence — photos, signature file, GPS and company position (M3).

Decisions (2026-12-19):
* A company position is captured ON SITE at the first verified visit whose
  GPS accuracy is <= FIELD_GPS_MAX_ACCURACY_M — never from an external
  geocoder, never overwritten silently (a supervisor reset is audited).
* Distance to the recorded position is computed by the server. Farther than
  FIELD_OFFSITE_DISTANCE_M the inspection is flagged "off site" for the
  supervisor; it is NEVER blocked.
* At least one photo is mandatory for a non_conforme completion, a formal
  notice (mise en demeure) and a seal proposal (FIELD_PHOTO_REQUIRED_RESULTS).
* Evidence files are uploaded by the server only: the bytes are sniffed
  (real JPEG/PNG/WebP), decoded, EXIF time/GPS extracted for comparison then
  stripped from the stored copy, SHA-256 kept for the stored copy and the
  received bytes, server reception time recorded. Client-supplied URLs are
  refused. The evidence ledger is append-only (DB trigger).
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import math
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from uuid import UUID

from app.modules.inspections.services.field_scope import (
    FieldConflictError,
    FieldError,
    FieldScopeError,
    ensure_in_scope,
    location_filter,
)

logger = logging.getLogger(__name__)

MAX_PHOTO_BYTES = 5 * 1024 * 1024
MAX_SIGNATURE_BYTES = 300 * 1024
MAX_PHOTOS_PER_INSPECTION = 10
MAX_STORED_SIDE = 2560
MAX_PIXELS = 40_000_000          # decompression-bomb guard (photos)
MAX_SIGNATURE_PIXELS = 4_000_000  # signatures are small canvases
DEVICE_CLOCK_SKEW = timedelta(minutes=10)

DEFAULT_GPS_MAX_ACCURACY_M = 50.0
DEFAULT_OFFSITE_DISTANCE_M = 150.0
DEFAULT_PHOTO_REQUIRED = ("non_conforme", "mise_en_demeure", "seal")
PHOTO_TRIGGERS = frozenset(DEFAULT_PHOTO_REQUIRED)

_MIME_EXT = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
_PIL_FORMAT = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}


# ------------------------------------------------------------------ pure

def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance in metres."""
    r = 6_371_008.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def sniff_image_mime(content: bytes) -> Optional[str]:
    """MIME from the magic bytes — the declared content type is ignored."""
    if content[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if content[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    return None


def _ratio(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError, ZeroDivisionError):
        num, den = value
        return float(num) / float(den)


def _dms_to_deg(dms, ref) -> Optional[float]:
    try:
        d, m, s = (_ratio(x) for x in dms)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    deg = d + m / 60 + s / 3600
    if str(ref).upper() in ("S", "W"):
        deg = -deg
    return deg


@dataclass
class ProcessedImage:
    stored: bytes
    mime_type: str
    sha256: str
    original_sha256: str
    width: int
    height: int
    exif_taken_at: Optional[datetime]
    exif_latitude: Optional[float]
    exif_longitude: Optional[float]


def process_image(content: bytes, max_bytes: int = MAX_PHOTO_BYTES,
                  max_pixels: int = MAX_PIXELS) -> ProcessedImage:
    """Validate, read EXIF, strip it and re-encode the stored copy."""
    from PIL import Image, ImageOps

    if not content:
        raise FieldError("EVIDENCE_EMPTY")
    if len(content) > max_bytes:
        raise FieldError("EVIDENCE_TOO_LARGE", extra={"max_bytes": max_bytes})
    mime = sniff_image_mime(content)
    if mime is None:
        raise FieldError("EVIDENCE_NOT_AN_IMAGE")

    # Pillow only *errors* above 2x MAX_IMAGE_PIXELS (warns in between), so
    # the declared dimensions are checked explicitly BEFORE any decoding.
    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    try:
        with Image.open(io.BytesIO(content)) as probe:
            width, height = probe.size
            if width <= 0 or height <= 0:
                raise FieldError("EVIDENCE_NOT_AN_IMAGE")
            if width * height > max_pixels:
                raise FieldError("EVIDENCE_TOO_MANY_PIXELS", extra={"max_pixels": max_pixels})
            probe.verify()
        img = Image.open(io.BytesIO(content))
        img.load()
    except FieldError:
        raise
    except Image.DecompressionBombError:  # > 2x cap: Pillow refuses on open
        raise FieldError("EVIDENCE_TOO_MANY_PIXELS", extra={"max_pixels": max_pixels})
    except Exception:
        raise FieldError("EVIDENCE_NOT_AN_IMAGE")
    if _PIL_FORMAT[mime] != (img.format or "").upper():
        raise FieldError("EVIDENCE_NOT_AN_IMAGE")

    taken_at = lat = lng = None
    try:
        exif = img.getexif()
        raw_dt = exif.get_ifd(0x8769).get(36867) or exif.get(306)
        if raw_dt:
            taken_at = datetime.strptime(str(raw_dt).strip(), "%Y:%m:%d %H:%M:%S").replace(
                tzinfo=timezone.utc)
        gps = exif.get_ifd(0x8825)
        if gps and 2 in gps and 4 in gps:
            lat = _dms_to_deg(gps[2], gps.get(1, "N"))
            lng = _dms_to_deg(gps[4], gps.get(3, "E"))
            if lat is not None and not (-90 <= lat <= 90 and -180 <= (lng or 0) <= 180):
                lat = lng = None
    except Exception:  # unreadable EXIF is not an error: it is just absent
        taken_at = lat = lng = None

    img = ImageOps.exif_transpose(img)
    if max(img.size) > MAX_STORED_SIDE:
        img.thumbnail((MAX_STORED_SIDE, MAX_STORED_SIDE))
    out = io.BytesIO()
    if mime == "image/png":
        img.save(out, format="PNG", optimize=True)
    else:
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        img.save(out, format=_PIL_FORMAT[mime], quality=85)
    stored = out.getvalue()
    return ProcessedImage(
        stored=stored, mime_type=mime,
        sha256=hashlib.sha256(stored).hexdigest(),
        original_sha256=hashlib.sha256(content).hexdigest(),
        width=img.size[0], height=img.size[1],
        exif_taken_at=taken_at,
        exif_latitude=round(lat, 6) if lat is not None else None,
        exif_longitude=round(lng, 6) if lng is not None else None,
    )


def decode_signature(data_url: str) -> bytes:
    """Bytes of a SignaturePad data URL (or bare base64)."""
    raw = (data_url or "").strip()
    if raw.startswith("data:"):
        header, _, raw = raw.partition(",")
        if ";base64" not in header:
            raise FieldError("SIGNATURE_INVALID")
    try:
        content = base64.b64decode(raw, validate=True)
    except Exception:
        raise FieldError("SIGNATURE_INVALID")
    if not content:
        raise FieldError("SIGNATURE_INVALID")
    return content


def parse_device_time(value: Any, now: datetime) -> Optional[datetime]:
    """Device timestamp (ISO or epoch ms).

    Malformed values are refused (client bug). A device clock running ahead
    of the server is NOT a reason to lose field evidence: the value is
    dropped (None) and the server time remains authoritative."""
    if value in (None, ""):
        return None
    try:
        if isinstance(value, str) and value.strip().isdigit():
            value = int(value.strip())  # multipart form fields arrive as text
        if isinstance(value, (int, float)):
            dt = datetime.fromtimestamp(float(value) / 1000, tz=timezone.utc)
        elif isinstance(value, datetime):
            dt = value
        else:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError, OverflowError, OSError):
        raise FieldError("DEVICE_TIME_INVALID")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    if dt > now + DEVICE_CLOCK_SKEW:
        logger.warning("field evidence: device clock ahead of server, device time dropped")
        return None
    return dt


def offsite_status(distance_m: Optional[float], threshold_m: float) -> bool:
    return distance_m is not None and distance_m > threshold_m


def photo_required_for(trigger: str, rules: List[str]) -> bool:
    return trigger in set(rules)


# ----------------------------------------------------------------- rules

async def _rule(conn, code: str):
    raw = await conn.fetchval(
        "SELECT rule_value FROM system_rules WHERE rule_code = $1 AND is_active = true", code,
    )
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return raw
    return raw


async def rule_number(conn, code: str, default: float) -> float:
    try:
        value = float(await _rule(conn, code))
        return value if value > 0 else default
    except (TypeError, ValueError):
        return default


async def photo_required_rules(conn) -> List[str]:
    value = await _rule(conn, "FIELD_PHOTO_REQUIRED_RESULTS")
    if isinstance(value, list):
        return [str(v) for v in value if str(v) in PHOTO_TRIGGERS]
    return list(DEFAULT_PHOTO_REQUIRED)


# --------------------------------------------------------------- storage

class StorageUnavailable(FieldError):
    """Evidence could not be stored: the client keeps it and retries."""

    status_code = 503


async def _upload(user_id: str, inspection_id: str, filename: str, content: bytes,
                  mime: str) -> str:
    """Upload the stored copy; returns the server-side storage path."""
    from app.modules.documents.services.storage_service import (
        ensure_storage_initialized, firebase_storage_service,
    )
    try:
        await ensure_storage_initialized()
        result = await firebase_storage_service.upload_user_document(
            user_id=user_id, application_id=inspection_id, file=content,
            metadata={
                "filename": filename, "mime_type": mime,
                "uploadedBy": user_id,
                "uploadedAt": datetime.now(timezone.utc).isoformat(),
                "applicationId": inspection_id,
                "documentType": "field_evidence",
            },
        )
    except Exception as e:
        logger.error("Evidence upload failed: %s", e)
        raise StorageUnavailable("STORAGE_UNAVAILABLE")
    return result.file_path


async def signed_url(file_path: str) -> Optional[str]:
    """Short-lived URL generated at read time (never stored)."""
    try:
        from app.modules.documents.services.storage_service import (
            ensure_storage_initialized, firebase_storage_service,
        )
        await ensure_storage_initialized()
        blob = firebase_storage_service.bucket.blob(file_path)
        return firebase_storage_service.generate_signed_url(
            blob, expiration=timedelta(hours=1), method="GET",
        )
    except Exception as e:  # display degrades, evidence stays intact
        logger.warning("Signed URL failed for evidence: %s", e)
        return None


# --------------------------------------------------------------- service

class FieldEvidenceService:

    # ---------------------------------------------------------- photos
    @staticmethod
    async def _lock_inspection(conn, inspection_id: UUID) -> Dict:
        row = await conn.fetchrow(
            "SELECT * FROM field_inspections WHERE id = $1 FOR UPDATE", inspection_id,
        )
        if not row:
            raise FieldError("INSPECTION_NOT_FOUND")
        return dict(row)

    @staticmethod
    async def photo_count(conn, inspection_id: UUID) -> int:
        return await conn.fetchval("""
            SELECT COUNT(*) FROM field_inspection_evidence
            WHERE inspection_id = $1 AND kind = 'photo' AND deleted_at IS NULL
        """, inspection_id)

    @staticmethod
    async def _sync_photos(conn, inspection_id: UUID) -> None:
        """field_inspections.photos mirrors the live evidence paths (legacy
        column read by the PDF and older clients)."""
        await conn.execute("""
            UPDATE field_inspections fi
            SET photos = COALESCE((
                    SELECT jsonb_agg(e.file_path ORDER BY e.server_received_at)
                    FROM field_inspection_evidence e
                    WHERE e.inspection_id = fi.id AND e.kind = 'photo'
                      AND e.deleted_at IS NULL), '[]'::jsonb),
                updated_at = NOW()
            WHERE fi.id = $1
        """, inspection_id)

    @staticmethod
    async def add_photo(conn, inspection_id: UUID, user_id: UUID, content: bytes,
                        device_captured_at: Any = None) -> Dict:
        """Store one photo. Call inside a transaction."""
        now = datetime.now(timezone.utc)
        inspection = await FieldEvidenceService._lock_inspection(conn, inspection_id)
        if inspection["agent_id"] != user_id:
            raise FieldScopeError("INSPECTION_NOT_OWNER")
        if inspection["status"] not in ("in_progress", "mise_en_demeure"):
            raise FieldConflictError("INSPECTION_CLOSED")
        if await FieldEvidenceService.photo_count(conn, inspection_id) >= MAX_PHOTOS_PER_INSPECTION:
            raise FieldError("PHOTO_LIMIT", extra={"max": MAX_PHOTOS_PER_INSPECTION})
        device_at = parse_device_time(device_captured_at, now)
        img = process_image(content)
        dup = await conn.fetchval("""
            SELECT 1 FROM field_inspection_evidence
            WHERE inspection_id = $1 AND kind = 'photo' AND sha256 = $2
              AND deleted_at IS NULL
        """, inspection_id, img.sha256)
        if dup:
            raise FieldConflictError("EVIDENCE_DUPLICATE")

        exif_distance = None
        if (img.exif_latitude is not None and inspection.get("gps_latitude") is not None):
            exif_distance = round(haversine_m(
                img.exif_latitude, img.exif_longitude,
                float(inspection["gps_latitude"]), float(inspection["gps_longitude"]),
            ), 1)

        filename = f"photo-{uuid.uuid4().hex}.{_MIME_EXT[img.mime_type]}"
        path = await _upload(str(user_id), str(inspection_id), filename,
                             img.stored, img.mime_type)
        row = await conn.fetchrow("""
            INSERT INTO field_inspection_evidence (
                inspection_id, kind, file_path, sha256, original_sha256, mime_type,
                size_bytes, width, height, exif_taken_at, exif_latitude,
                exif_longitude, exif_distance_m, device_captured_at, uploaded_by
            ) VALUES ($1, 'photo', $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14)
            RETURNING *
        """, inspection_id, path, img.sha256, img.original_sha256, img.mime_type,
            len(img.stored), img.width, img.height, img.exif_taken_at,
            img.exif_latitude, img.exif_longitude, exif_distance, device_at, user_id)
        await FieldEvidenceService._sync_photos(conn, inspection_id)
        return dict(row)

    @staticmethod
    async def remove_photo(conn, inspection_id: UUID, user_id: UUID,
                           evidence_id: UUID) -> int:
        """Soft-delete (the ledger keeps the row and its hash)."""
        inspection = await FieldEvidenceService._lock_inspection(conn, inspection_id)
        if inspection["agent_id"] != user_id:
            raise FieldScopeError("INSPECTION_NOT_OWNER")
        if inspection["status"] != "in_progress":
            raise FieldConflictError("INSPECTION_CLOSED")
        done = await conn.fetchval("""
            UPDATE field_inspection_evidence
            SET deleted_at = NOW(), deleted_by = $3
            WHERE id = $1 AND inspection_id = $2 AND kind = 'photo'
              AND deleted_at IS NULL
            RETURNING id
        """, evidence_id, inspection_id, user_id)
        if not done:
            raise FieldError("EVIDENCE_NOT_FOUND")
        await FieldEvidenceService._sync_photos(conn, inspection_id)
        return await FieldEvidenceService.photo_count(conn, inspection_id)

    @staticmethod
    async def require_photo(conn, inspection_id: UUID, trigger: str) -> None:
        """Refuse an outcome that needs a photo when none is stored."""
        if not photo_required_for(trigger, await photo_required_rules(conn)):
            return
        if await FieldEvidenceService.photo_count(conn, inspection_id) < 1:
            raise FieldError("PHOTO_REQUIRED", extra={"trigger": trigger})

    @staticmethod
    async def list_evidence(conn, inspection_id: UUID, with_urls: bool = True) -> List[Dict]:
        rows = await conn.fetch("""
            SELECT id, kind, file_path, sha256, original_sha256, mime_type, size_bytes,
                   width, height, exif_taken_at, exif_latitude, exif_longitude,
                   exif_distance_m, device_captured_at, server_received_at
            FROM field_inspection_evidence
            WHERE inspection_id = $1 AND deleted_at IS NULL
            ORDER BY kind, server_received_at
        """, inspection_id)
        items = []
        for r in rows:
            item = dict(r)
            item["url"] = await signed_url(r["file_path"]) if with_urls else None
            item.pop("file_path")
            items.append(item)
        return items

    @staticmethod
    async def photo_urls(conn, inspection_id: UUID) -> List[str]:
        """Fresh display URLs of the live photos (replaces stored paths)."""
        urls = []
        for e in await FieldEvidenceService.list_evidence(conn, inspection_id):
            if e["kind"] == "photo" and e["url"]:
                urls.append(e["url"])
        return urls

    # ------------------------------------------------------- signature
    @staticmethod
    async def store_signature(conn, inspection: Dict, user_id: UUID, data_url: str) -> Dict:
        """Store the signature as a file + SHA-256; returns the columns to set."""
        content = decode_signature(data_url)
        img = process_image(content, max_bytes=MAX_SIGNATURE_BYTES,
                            max_pixels=MAX_SIGNATURE_PIXELS)
        filename = f"signature-{uuid.uuid4().hex}.{_MIME_EXT[img.mime_type]}"
        path = await _upload(str(user_id), str(inspection["id"]), filename,
                             img.stored, img.mime_type)
        await conn.execute("""
            UPDATE field_inspection_evidence SET deleted_at = NOW(), deleted_by = $2
            WHERE inspection_id = $1 AND kind = 'signature' AND deleted_at IS NULL
        """, inspection["id"], user_id)
        await conn.execute("""
            INSERT INTO field_inspection_evidence (
                inspection_id, kind, file_path, sha256, original_sha256, mime_type,
                size_bytes, width, height, uploaded_by
            ) VALUES ($1, 'signature', $2, $3, $4, $5, $6, $7, $8, $9)
        """, inspection["id"], path, img.sha256, img.original_sha256, img.mime_type,
            len(img.stored), img.width, img.height, user_id)
        return {"signature_file_path": path, "signature_sha256": img.sha256}

    # ------------------------------------------------------------- GPS
    @staticmethod
    def gps_columns(data: Dict, now: datetime) -> Dict:
        """Validated GPS columns from an update payload (server times)."""
        lat, lng = data.get("gps_latitude"), data.get("gps_longitude")
        if lat is None and lng is None:
            return {}
        if lat is None or lng is None:
            raise FieldError("GPS_INCOMPLETE")
        lat, lng = float(lat), float(lng)
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            raise FieldError("GPS_OUT_OF_RANGE")
        acc = data.get("gps_accuracy")
        if acc is not None and float(acc) < 0:
            raise FieldError("GPS_OUT_OF_RANGE")
        return {
            "gps_latitude": lat, "gps_longitude": lng,
            "gps_accuracy": float(acc) if acc is not None else None,
            "gps_captured_at": parse_device_time(data.get("gps_captured_at"), now),
            "gps_received_at": now,
        }

    @staticmethod
    async def evaluate_location(conn, inspection_id: UUID, *, capture: bool) -> Dict:
        """Distance to the company position and off-site flag. With capture,
        a company without position gets this inspection's fix when precise
        enough (first verified visit; never overwrites)."""
        insp = await conn.fetchrow("""
            SELECT id, company_id, gps_latitude, gps_longitude, gps_accuracy,
                   gps_captured_at, gps_received_at
            FROM field_inspections WHERE id = $1
        """, inspection_id)
        if not insp or insp["gps_latitude"] is None:
            return {"distance_m": None, "off_site": False, "captured": False}
        captured = False
        if capture and insp["gps_accuracy"] is not None:
            max_acc = await rule_number(conn, "FIELD_GPS_MAX_ACCURACY_M",
                                        DEFAULT_GPS_MAX_ACCURACY_M)
            if float(insp["gps_accuracy"]) <= max_acc:
                captured = bool(await conn.fetchval("""
                    UPDATE companies
                    SET latitude = $2, longitude = $3, geo_accuracy_m = $4,
                        geo_captured_at = COALESCE($5, $6, NOW()),
                        geo_source = 'field_inspection', geo_inspection_id = $7,
                        updated_at = NOW()
                    WHERE id = $1 AND latitude IS NULL
                    RETURNING id
                """, insp["company_id"], insp["gps_latitude"], insp["gps_longitude"],
                    insp["gps_accuracy"], insp["gps_captured_at"], insp["gps_received_at"],
                    inspection_id))
        company = await conn.fetchrow(
            "SELECT latitude, longitude FROM companies WHERE id = $1", insp["company_id"],
        )
        if not company or company["latitude"] is None:
            return {"distance_m": None, "off_site": False, "captured": False}
        distance = round(haversine_m(
            float(insp["gps_latitude"]), float(insp["gps_longitude"]),
            float(company["latitude"]), float(company["longitude"]),
        ), 1)
        threshold = await rule_number(conn, "FIELD_OFFSITE_DISTANCE_M",
                                      DEFAULT_OFFSITE_DISTANCE_M)
        off_site = offsite_status(distance, threshold)
        await conn.execute("""
            UPDATE field_inspections SET distance_m = $2, off_site = $3, updated_at = NOW()
            WHERE id = $1
        """, inspection_id, distance, off_site)
        return {"distance_m": distance, "off_site": off_site, "captured": captured}

    # ------------------------------------------------------ supervisor
    @staticmethod
    async def off_site_list(conn, ctx: Dict, *, reviewed: bool = False,
                            limit: int = 50) -> List[Dict]:
        if not ctx.get("is_supervisor"):
            raise FieldScopeError("SUPERVISOR_ONLY")
        location_id = location_filter(ctx)
        rows = await conn.fetch("""
            SELECT fi.id, fi.inspection_date, fi.status, fi.result, fi.distance_m,
                   fi.gps_accuracy, fi.gps_received_at, fi.off_site_reviewed_at,
                   fi.off_site_review_note,
                   c.legal_name AS company_name, c.geo_accuracy_m AS company_geo_accuracy_m,
                   u.full_name AS agent_name, el.location_name AS site_name
            FROM field_inspections fi
            JOIN companies c ON c.id = fi.company_id
            JOIN users u ON u.id = fi.agent_id
            LEFT JOIN entity_locations el ON el.id = fi.entity_location_id
            WHERE fi.off_site
              AND fi.entity_id = $1
              AND ($2::uuid IS NULL OR fi.entity_location_id = $2)
              AND (fi.off_site_reviewed_at IS NOT NULL) = $3
            ORDER BY fi.inspection_date DESC, fi.distance_m DESC
            LIMIT $4
        """, ctx["entity_id"], location_id, reviewed, max(1, min(limit, 200)))
        return [dict(r) for r in rows]

    @staticmethod
    async def review_off_site(conn, ctx: Dict, inspection_id: UUID, user_id: UUID,
                              note: str) -> Dict:
        if not ctx.get("is_supervisor"):
            raise FieldScopeError("SUPERVISOR_ONLY")
        if len((note or "").strip()) < 10:
            raise FieldError("REVIEW_NOTE_REQUIRED")
        insp = await conn.fetchrow("""
            SELECT id, agent_id, entity_id, entity_location_id, off_site,
                   off_site_reviewed_at
            FROM field_inspections WHERE id = $1 FOR UPDATE
        """, inspection_id)
        if not insp:
            raise FieldError("INSPECTION_NOT_FOUND")
        ensure_in_scope(ctx, insp["entity_id"], insp["entity_location_id"])
        # Separation of duties: nobody justifies their own off-site visit.
        if str(insp["agent_id"]) == str(user_id):
            raise FieldScopeError("SELF_REVIEW_FORBIDDEN")
        if not insp["off_site"]:
            raise FieldError("NOT_OFF_SITE")
        if insp["off_site_reviewed_at"] is not None:
            raise FieldConflictError("ALREADY_REVIEWED")
        row = await conn.fetchrow("""
            UPDATE field_inspections
            SET off_site_reviewed_at = NOW(), off_site_reviewed_by = $2,
                off_site_review_note = $3, updated_at = NOW()
            WHERE id = $1
            RETURNING id, off_site_reviewed_at, off_site_review_note
        """, inspection_id, user_id, note.strip())
        await _audit(conn, user_id, "INSPECTION_OFF_SITE_REVIEWED", "field_inspection",
                     str(inspection_id), {"note": note.strip()})
        return dict(row)

    @staticmethod
    async def reset_company_location(conn, ctx: Dict, company_id: UUID, user_id: UUID,
                                     reason: str) -> Dict:
        """Clear a wrong company position (audited). The next precise visit
        captures it again."""
        if not ctx.get("is_supervisor"):
            raise FieldScopeError("SUPERVISOR_ONLY")
        if len((reason or "").strip()) < 10:
            raise FieldError("REVIEW_NOTE_REQUIRED")
        company = await conn.fetchrow("""
            SELECT id, latitude, longitude, geo_accuracy_m, geo_inspection_id
            FROM companies WHERE id = $1 FOR UPDATE
        """, company_id)
        if not company:
            raise FieldError("COMPANY_NOT_FOUND")
        if company["latitude"] is None:
            raise FieldError("COMPANY_NO_POSITION")
        # The company position is shared by every entity that inspects it:
        # only the entity (and site) whose inspection captured it may reset
        # it; anything else goes through an administrator.
        location_id = location_filter(ctx)
        source = None
        if company["geo_inspection_id"] is not None:
            source = await conn.fetchrow("""
                SELECT agent_id, entity_id, entity_location_id
                FROM field_inspections WHERE id = $1
            """, company["geo_inspection_id"])
        if (source is None or str(source["entity_id"]) != str(ctx["entity_id"])
                or (location_id is not None
                    and str(source["entity_location_id"]) != str(location_id))):
            raise FieldScopeError("LOCATION_OWNED_BY_OTHER_ENTITY")
        # Separation of duties: a supervisor cannot erase a reference that
        # incriminates (or was captured by) their own field work.
        own_work = await conn.fetchval("""
            SELECT 1 FROM field_inspections
            WHERE company_id = $1 AND agent_id = $2
              AND (id = $3 OR status = 'in_progress'
                   OR (off_site AND off_site_reviewed_at IS NULL))
            LIMIT 1
        """, company_id, user_id, company["geo_inspection_id"])
        if own_work:
            raise FieldScopeError("SELF_REVIEW_FORBIDDEN")
        await conn.execute("""
            UPDATE companies
            SET latitude = NULL, longitude = NULL, geo_accuracy_m = NULL,
                geo_captured_at = NULL, geo_source = NULL, geo_inspection_id = NULL,
                updated_at = NOW()
            WHERE id = $1
        """, company_id)
        # Only in-progress, unreviewed inspections of the caller's scope lose
        # a distance computed against the wrong reference; reviewed or
        # closed records (and other entities' records) stay untouched.
        await conn.execute("""
            UPDATE field_inspections SET distance_m = NULL, off_site = false,
                   updated_at = NOW()
            WHERE company_id = $1 AND status = 'in_progress'
              AND off_site_reviewed_at IS NULL
              AND entity_id = $2
              AND ($3::uuid IS NULL OR entity_location_id = $3)
        """, company_id, ctx["entity_id"], location_id)
        await _audit(conn, user_id, "COMPANY_LOCATION_RESET", "company", str(company_id), {
            "reason": reason.strip(),
            "previous": {
                "latitude": float(company["latitude"]),
                "longitude": float(company["longitude"]),
                "accuracy_m": float(company["geo_accuracy_m"] or 0),
                "inspection_id": str(company["geo_inspection_id"] or ""),
            },
        })
        return {"company_id": str(company_id), "reset": True}


async def _audit(conn, user_id: UUID, action: str, entity_type: str, entity_id: str,
                 details: Dict) -> None:
    """Same contract as inspection_service._log_audit (savepoint)."""
    from app.modules.inspections.services.inspection_service import _log_audit
    await _log_audit(conn, user_id, action, entity_type, entity_id, details)
