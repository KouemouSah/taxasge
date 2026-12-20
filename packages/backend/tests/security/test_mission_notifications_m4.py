"""
Phase M4 — mission, seal and weekly-plan notifications.

Before M4 every mission_* e-mail / SMS template referenced by
EVENT_NOTIFICATION_MAP was missing from the database, so the notifications
silently failed; the mission payload keys were dropped from the template
context, and the inspector app expected push types the backend never sent.

Pinned here:
- every template_code / sms_template_code of a mission, seal, MED,
  inspection or plan event exists in a migration;
- the mission and plan payload keys reach the template context (and the
  amount is formatted);
- every such template has a push type, and the inspector app handles it;
- template variables the e-mails use are produced by the context.
"""

import re
from pathlib import Path

import pytest

from app.core.events.event_types import EventType
from app.modules.communications.handlers import notification_handler as nh

ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = ROOT / "database" / "migrations"
REPO = ROOT.parents[1]
PUSH_SERVICE = REPO / "packages" / "inspector" / "src" / "modules" / "notifications" / "services" / "push-service.ts"

FIELD_PREFIXES = ("mission.", "field_plan.", "inspection.", "seal.", "mise_en_demeure.")


def _all_sql() -> str:
    # Current + historical migrations (249 holds the original seal/MED ones).
    files = sorted(MIGRATIONS.glob("*.sql")) + sorted((MIGRATIONS / "historical").glob("*.sql"))
    return "\n".join(p.read_text(encoding="utf-8", errors="ignore") for p in files)


SQL = _all_sql()


def _field_events():
    return {e: c for e, c in nh.EVENT_NOTIFICATION_MAP.items() if e.value.startswith(FIELD_PREFIXES)}


def test_there_are_field_events():
    events = _field_events()
    for e in (EventType.MISSION_AGENT_ASSIGNED, EventType.MISSION_STARTED, EventType.MISSION_COMPLETED,
              EventType.MISSION_CANCELLED, EventType.MISSION_REMINDER,
              EventType.FIELD_PLAN_DRAFT_READY, EventType.FIELD_PLAN_APPROVED):
        assert e in events, e


@pytest.mark.parametrize("event", sorted(_field_events(), key=lambda e: e.value), ids=lambda e: e.value)
def test_email_template_exists(event):
    code = nh.EVENT_NOTIFICATION_MAP[event].template_code
    assert re.search(rf"'{re.escape(code)}'", SQL), f"email template {code} missing for {event.value}"


def _field_events_with_sms():
    return [e for e, c in _field_events().items() if c.sms_template_code]


def test_some_field_events_send_sms():
    assert _field_events_with_sms(), "expected at least the mission SMS events"


@pytest.mark.parametrize("event", sorted(_field_events_with_sms(), key=lambda e: e.value), ids=lambda e: e.value)
def test_sms_template_exists(event):
    code = nh.EVENT_NOTIFICATION_MAP[event].sms_template_code
    assert re.search(rf"'{re.escape(code)}'", SQL), f"sms template {code} missing for {event.value}"


def test_mission_templates_defined_in_357():
    m357 = (MIGRATIONS / "357_field_planning.sql").read_text(encoding="utf-8")
    for code in ("mission_agent_assigned", "mission_started", "mission_completed_summary",
                 "mission_cancelled", "mission_daily_reminder", "field_plan_draft_ready",
                 "field_plan_approved", "MISSION_ASSIGNED", "MISSION_CANCELLED_SMS", "MISSION_REMINDER"):
        assert f"'{code}'" in m357, code


def test_mission_context_keeps_payload_keys():
    ctx = nh._mission_context({
        "agent_name": "A", "mission_title": "T", "mission_date": "2027-03-15",
        "targets_visited": "3", "targets_missed": "1", "site_name": "Malabo",
        "collected_amount": 150000, "unknown_key": "x", "zone_names": "",
    })
    assert ctx["agent_name"] == "A" and ctx["targets_missed"] == "1" and ctx["site_name"] == "Malabo"
    assert "unknown_key" not in ctx and "zone_names" not in ctx
    assert ctx["collected_amount"] != 150000  # formatted


def test_context_builder_uses_mission_context():
    import inspect
    assert "_mission_context(payload)" in inspect.getsource(nh)


@pytest.mark.parametrize("code", ["mission_agent_assigned", "mission_started", "mission_cancelled",
                                  "mission_daily_reminder", "mission_completed_summary",
                                  "field_plan_draft_ready", "field_plan_approved"])
def test_push_type_mapping(code):
    assert code in nh._TEMPLATE_TO_PUSH_TYPE


def test_inspector_handles_backend_push_types():
    src = PUSH_SERVICE.read_text(encoding="utf-8")
    for code in ("mission_agent_assigned", "mission_started", "mission_cancelled",
                 "mission_daily_reminder", "mission_completed_summary",
                 "field_plan_draft_ready", "field_plan_approved"):
        push_type = nh._TEMPLATE_TO_PUSH_TYPE[code]
        assert f"'{push_type}'" in src, f"inspector push-service ignores {push_type}"


def test_template_variables_are_produced():
    """Every {{var}} of the M4 templates is a key the context can produce."""
    m357 = (MIGRATIONS / "357_field_planning.sql").read_text(encoding="utf-8")
    used = set(re.findall(r"\{\{\s*(\w+)\s*\}\}", m357))
    producible = set(nh._MISSION_KEYS) | {"collected_amount", "user_name", "app_url", "current_year",
                                          "platform_name", "support_email"}
    handler_src = Path(nh.__file__).read_text(encoding="utf-8")
    missing = {v for v in used - producible if f'"{v}"' not in handler_src}
    assert not missing, missing
