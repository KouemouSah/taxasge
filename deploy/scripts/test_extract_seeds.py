"""Tests for deploy/scripts/extract_seeds.py.

Pure unit tests for the SQL literal formatter and the SQL renderer. The
async asyncpg paths are not exercised here — they live in the integration
suite that runs against a live DATABASE_URL.

Run from repo root:
    pytest deploy/scripts/test_extract_seeds.py -v --no-cov
"""

from __future__ import annotations

import sys
from datetime import date, datetime, time, timezone
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest

SCRIPTS_DIR = Path(__file__).parent
sys.path.insert(0, str(SCRIPTS_DIR))

import extract_seeds as es  # noqa: E402


# ---------------------------------------------------------------------------
# to_sql_literal
# ---------------------------------------------------------------------------

class TestToSqlLiteral:
    @pytest.mark.parametrize("value,expected", [
        (None, "NULL"),
        (True, "true"),
        (False, "false"),
        (42, "42"),
        (-7, "-7"),
        (3.14, "3.14"),
        (0, "0"),
    ])
    def test_primitives(self, value: object, expected: str) -> None:
        assert es.to_sql_literal(value) == expected

    def test_decimal(self) -> None:
        assert es.to_sql_literal(Decimal("1234.56")) == "1234.56"

    def test_string_simple(self) -> None:
        assert es.to_sql_literal("hello") == "'hello'"

    def test_string_with_single_quote_doubled(self) -> None:
        # 'It's' must become 'It''s'
        assert es.to_sql_literal("It's") == "'It''s'"

    def test_string_unicode(self) -> None:
        # Spanish accents must survive verbatim.
        assert es.to_sql_literal("España") == "'España'"

    def test_uuid(self) -> None:
        u = UUID("12345678-1234-5678-1234-567812345678")
        assert es.to_sql_literal(u) == "'12345678-1234-5678-1234-567812345678'::uuid"

    def test_datetime_with_tz(self) -> None:
        dt = datetime(2026, 5, 9, 12, 30, 0, tzinfo=timezone.utc)
        result = es.to_sql_literal(dt)
        assert result.startswith("'2026-05-09T12:30:00")
        assert result.endswith("::timestamptz")

    def test_date(self) -> None:
        assert es.to_sql_literal(date(2026, 5, 9)) == "'2026-05-09'::date"

    def test_time(self) -> None:
        assert es.to_sql_literal(time(14, 30, 0)) == "'14:30:00'::time"

    def test_dict_jsonb(self) -> None:
        out = es.to_sql_literal({"key": "value", "num": 1})
        assert out.endswith("::jsonb")
        assert '"key": "value"' in out
        assert '"num": 1' in out

    def test_list_jsonb(self) -> None:
        out = es.to_sql_literal([1, 2, 3])
        assert out == "'[1, 2, 3]'::jsonb"

    def test_dict_with_quote_in_value(self) -> None:
        out = es.to_sql_literal({"name": "It's me"})
        # JSON escapes the inner quote, then PG escape doubles it.
        assert "::jsonb" in out
        assert "It''s me" in out

    def test_bytes_hex(self) -> None:
        out = es.to_sql_literal(b"\x01\x02")
        assert out == "'\\x0102'::bytea"

    def test_set_renders_as_sorted_array_literal(self) -> None:
        out = es.to_sql_literal({"b", "a", "c"})
        # Sorted alphabetically for determinism.
        assert out == "'{\"a\",\"b\",\"c\"}'"


# ---------------------------------------------------------------------------
# render_seed_sql
# ---------------------------------------------------------------------------

class FakeRecord(dict):
    """Mimics asyncpg.Record (dict-style access)."""


class TestRenderSeedSql:
    def test_with_pk_emits_on_conflict_do_update(self) -> None:
        info = es.TableInfo(
            name="roles",
            columns=["id", "name", "code"],
            pk_columns=["id"],
        )
        rows = [
            FakeRecord(id="r1", name="Citizen", code="citizen"),
        ]
        sql = es.render_seed_sql(info, rows)
        assert 'INSERT INTO public."roles"' in sql
        assert 'ON CONFLICT ("id") DO UPDATE SET' in sql
        assert '"name" = EXCLUDED."name"' in sql
        assert '"code" = EXCLUDED."code"' in sql
        # PK column itself must NOT appear in the SET clause.
        assert '"id" = EXCLUDED."id"' not in sql
        # File starts with header + BEGIN, ends with COMMIT.
        assert "BEGIN;" in sql
        assert sql.rstrip().endswith("COMMIT;")

    def test_pk_only_table_uses_do_nothing(self) -> None:
        info = es.TableInfo(
            name="role_links",
            columns=["role_a", "role_b"],
            pk_columns=["role_a", "role_b"],
        )
        rows = [FakeRecord(role_a="x", role_b="y")]
        sql = es.render_seed_sql(info, rows)
        assert 'ON CONFLICT ("role_a", "role_b") DO NOTHING' in sql

    def test_no_pk_uses_do_nothing(self) -> None:
        info = es.TableInfo(
            name="audit_logs",
            columns=["actor", "action"],
            pk_columns=[],
        )
        rows = [FakeRecord(actor="alice", action="login")]
        sql = es.render_seed_sql(info, rows)
        assert "ON CONFLICT DO NOTHING" in sql
        assert "DO UPDATE" not in sql

    def test_empty_rows(self) -> None:
        info = es.TableInfo(name="cities", columns=["id", "name"], pk_columns=["id"])
        sql = es.render_seed_sql(info, [])
        assert "(empty — no rows to insert)" in sql
        assert "Rows:  0" in sql

    def test_no_columns_skips(self) -> None:
        info = es.TableInfo(name="ghost", columns=[], pk_columns=[])
        sql = es.render_seed_sql(info, [])
        assert "no columns introspected, skipping" in sql

    def test_quotes_in_value_escape(self) -> None:
        info = es.TableInfo(name="t", columns=["x"], pk_columns=["x"])
        rows = [FakeRecord(x="O'Brien")]
        sql = es.render_seed_sql(info, rows)
        assert "'O''Brien'" in sql

    def test_uuid_value_cast(self) -> None:
        u = UUID("12345678-1234-5678-1234-567812345678")
        info = es.TableInfo(name="t", columns=["id"], pk_columns=["id"])
        rows = [FakeRecord(id=u)]
        sql = es.render_seed_sql(info, rows)
        assert "::uuid" in sql

    def test_jsonb_value(self) -> None:
        info = es.TableInfo(name="t", columns=["id", "config"], pk_columns=["id"])
        rows = [FakeRecord(id=1, config={"k": "v"})]
        sql = es.render_seed_sql(info, rows)
        assert "::jsonb" in sql


# ---------------------------------------------------------------------------
# CLI argument parsing
# ---------------------------------------------------------------------------

class TestParseTablesArg:
    def test_explicit_list(self) -> None:
        assert es.parse_tables_arg("a,b,c", tier=0) == ["a", "b", "c"]

    def test_strips_whitespace(self) -> None:
        assert es.parse_tables_arg("a, b , c", tier=0) == ["a", "b", "c"]

    def test_filters_empty_segments(self) -> None:
        assert es.parse_tables_arg("a,,b,", tier=0) == ["a", "b"]

    def test_tier_0_default(self) -> None:
        result = es.parse_tables_arg(None, tier=0)
        # User-defined TIER_0: roles + permissions + role_permissions +
        # communication templates (6 tables).
        assert "roles" in result
        assert "permissions" in result
        assert "role_permissions" in result
        assert "email_templates" in result
        assert "sms_templates" in result
        assert "push_templates" in result
        assert "notification_templates" in result
        assert "ussd_configurations" in result
        assert "communication_provider_settings" in result
        assert len(result) == len(es.TIER_0_TABLES)

    def test_tier_1_includes_tier_0(self) -> None:
        result = es.parse_tables_arg(None, tier=1)
        for table in es.TIER_0_TABLES:
            assert table in result
        # And much more.
        assert "fiscal_services" in result
        assert "translations" in result
        assert "categories" in result
        assert "ministries" in result
        assert len(result) > len(es.TIER_0_TABLES)


class TestArrayColumns:
    """asyncpg returns text[]/uuid[] columns as lists: rendering them as JSONB
    made seed 016 fail on a fresh database (regulatory_articles text[])."""

    def test_typed_array_literal(self) -> None:
        assert es.to_sql_literal(["a", "b"], "text[]") == "'{\"a\",\"b\"}'::text[]"

    def test_empty_array(self) -> None:
        assert es.to_sql_literal([], "text[]") == "'{}'::text[]"

    def test_array_escaping(self) -> None:
        out = es.to_sql_literal(['say "hi"', "back\\slash", "it's"], "text[]")
        assert out == "'{\"say \\\"hi\\\"\",\"back\\\\slash\",\"it''s\"}'::text[]"

    def test_null_and_nested_elements(self) -> None:
        assert es.to_sql_literal([None, "x"], "text[]") == "'{NULL,\"x\"}'::text[]"
        assert es.to_sql_literal([[1, 2], [3, 4]], "integer[]") == "'{{\"1\",\"2\"},{\"3\",\"4\"}}'::integer[]"

    def test_list_without_array_type_stays_jsonb(self) -> None:
        assert es.to_sql_literal([1, 2], None) == "'[1, 2]'::jsonb"

    def test_render_uses_the_column_array_type(self) -> None:
        info = es.TableInfo(
            name="fiscal_services", columns=["id", "regulatory_articles", "meta"],
            pk_columns=["id"], array_types={"regulatory_articles": "text[]"},
        )
        sql = es.render_seed_sql(info, [FakeRecord(id=1, regulatory_articles=["Art. 5"], meta=["m"])])
        assert "'{\"Art. 5\"}'::text[]" in sql
        assert "'[\"m\"]'::jsonb" in sql


class _FkConn:
    def __init__(self, rows):
        self.rows = rows

    async def fetch(self, sql, *args):
        return self.rows


class TestDetachedForeignKeys:
    """FK columns pointing outside the seed set (created_by -> users) used
    to keep the source environment's ids: 4 900+ dangling references."""

    def _run(self, coro):
        import asyncio
        return asyncio.run(coro)

    def test_nullable_fk_to_unseeded_table_is_detached(self) -> None:
        conn = _FkConn([
            {"column_name": "created_by", "target": "users", "not_null": False},
            {"column_name": "zone_id", "target": "commerce_zones", "not_null": True},
        ])
        got = self._run(es.fetch_detached_columns(conn, "cities", frozenset({"cities", "commerce_zones"})))
        assert got == frozenset({"created_by"})

    def test_schema_qualified_target_is_recognised(self) -> None:
        conn = _FkConn([{"column_name": "zone_id", "target": 'public."commerce_zones"', "not_null": False}])
        assert self._run(es.fetch_detached_columns(conn, "cities", frozenset({"commerce_zones"}))) == frozenset()

    def test_not_null_fk_outside_the_seed_set_fails_extraction(self) -> None:
        conn = _FkConn([{"column_name": "zone_id", "target": "commerce_zones", "not_null": True}])
        with pytest.raises(ValueError, match="commerce_zones"):
            self._run(es.fetch_detached_columns(conn, "service_bundle_items", frozenset({"service_bundle_items"})))

    def test_detached_column_renders_null(self) -> None:
        info = es.TableInfo(
            name="cities", columns=["id", "name", "created_by"], pk_columns=["id"],
            detached_columns=frozenset({"created_by"}),
        )
        sql = es.render_seed_sql(info, [FakeRecord(id=1, name="Bata", created_by="7c6073e3-66b0-45ba-be8d-80fcf98b7ad2")])
        assert "VALUES (1, 'Bata', NULL)" in sql
        assert "7c6073e3" not in sql

    def test_tier1_includes_commerce_zones_after_existing_tables(self) -> None:
        assert es.TIER_1_TABLES[-1] == "commerce_zones"


class TestSecretsNeverSeeded:
    """Seed 009 shipped a provider API key ciphertext (public repository)."""

    def test_secret_columns_are_matched_by_name(self) -> None:
        cols = ["id", "provider_name", "api_key_encrypted", "api_secret_encrypted",
                "webhook_token", "password_hash", "endpoint_url", "config"]
        assert es.secret_columns(cols) == frozenset(
            {"api_key_encrypted", "api_secret_encrypted", "webhook_token", "password_hash"}
        )

    def test_secret_column_renders_null(self) -> None:
        info = es.TableInfo(
            name="communication_provider_settings", columns=["id", "api_key_encrypted"],
            pk_columns=["id"], detached_columns=es.secret_columns(["id", "api_key_encrypted"]),
        )
        sql = es.render_seed_sql(info, [FakeRecord(id=1, api_key_encrypted="gAAAAABfake")])
        assert "gAAAAA" not in sql and "VALUES (1, NULL)" in sql

    def test_committed_seeds_hold_no_secret_material(self) -> None:
        seeds = Path(__file__).resolve().parents[2] / "packages" / "backend" / "database" / "seeds"
        files = sorted(seeds.glob("*.sql"))
        assert files, seeds
        for f in files:
            text = f.read_text(encoding="utf-8")
            assert "gAAAAA" not in text, f"Fernet token in {f.name}"
            assert "-----BEGIN" not in text, f"PEM material in {f.name}"


class TestJsonSecretsRedacted:
    """Credentials kept inside JSON configuration escape column-name
    redaction (seed 009 shipped the WhatsApp webhook verify token)."""

    def test_nested_secret_keys_are_nulled(self) -> None:
        value = {"phone_number_id": "123", "webhook_verify_token": "x",
                 "oauth": {"client_secret": "y", "token_endpoint": "/oauth/token"},
                 "items": [{"password": "z", "label": "ok"}], "api_key": None}
        assert es.redact_json_secrets(value) == {
            "phone_number_id": "123", "webhook_verify_token": None,
            "oauth": {"client_secret": None, "token_endpoint": "/oauth/token"},
            "items": [{"password": None, "label": "ok"}], "api_key": None,
        }

    def test_text_json_is_reencoded_like_postgres_prints_jsonb(self) -> None:
        raw = '{"sender": "Facil", "verify_token": "abc", "ñ": 1}'
        assert es.redact_json_column(raw) == '{"sender": "Facil", "verify_token": null, "ñ": 1}'
        assert es.redact_json_column(None) is None

    def test_render_redacts_json_columns_only(self) -> None:
        info = es.TableInfo(
            name="communication_provider_settings", columns=["id", "config", "notes"],
            pk_columns=["id"], json_columns=frozenset({"config"}),
        )
        sql = es.render_seed_sql(info, [FakeRecord(
            id=4, config='{"webhook_verify_token": "abc", "send_endpoint": "/messages"}',
            notes='{"token": "kept: not a json column"}',
        )])
        assert '"webhook_verify_token": null' in sql
        assert '"send_endpoint": "/messages"' in sql
        assert "kept: not a json column" in sql

    def test_committed_seed_json_holds_no_secret_value(self) -> None:
        import json as _json
        import re as _re
        seeds = Path(__file__).resolve().parents[2] / "packages" / "backend" / "database" / "seeds"
        leaks = []
        for f in sorted(seeds.glob("*.sql")):
            for m in _re.finditer(r"'((?:[^']|'')*)'", f.read_text(encoding="utf-8")):
                text = m.group(1).replace("''", "'")
                if text[:1] not in "{[":
                    continue
                try:
                    value = _json.loads(text)
                except ValueError:
                    continue
                if es.redact_json_secrets(value) != value:
                    leaks.append(f.name)
        assert leaks == []


class TestRedactionFailsClosed:
    def test_secret_key_loses_nested_object_and_list_values(self) -> None:
        value = {"credentials": {"user": "u", "pass": "p"}, "api_keys": ["k1", "k2"],
                 "oauth": {"tokens": [{"v": "t"}]}, "auth": {"type": "bearer"}}
        assert es.redact_json_secrets(value) == {
            "credentials": None, "api_keys": None, "oauth": {"tokens": None}, "auth": None,
        }

    @pytest.mark.parametrize("key", ["apiKey", "API-KEY", "api_key", "apikey",
                                     "privateKey", "accessKey", "Authorization",
                                     "bearer", "clientSecret", "signing_key"])
    def test_key_spellings_are_normalised(self, key: str) -> None:
        assert es.redact_json_secrets({key: "v"}) == {key: None}
        assert key in es.secret_columns([key, "label"])

    def test_location_key_keeps_only_a_plain_location(self) -> None:
        assert es.redact_json_secrets({"token_endpoint": "/oauth/token"}) == {"token_endpoint": "/oauth/token"}
        for leaky in ["https://user:pw@host/token", "/token?client_secret=x",
                      "Bearer abc", "basic dXNlcjpwdw=="]:
            assert es.redact_json_secrets({"token_endpoint": leaky}) == {"token_endpoint": None}
        assert es.redact_json_secrets({"token_header": {"k": "v"}}) == {"token_header": None}

    def test_ordinary_keys_are_untouched(self) -> None:
        value = {"sender_id": "Facil", "phone_number_id": "123", "keywords": ["a"]}
        assert es.redact_json_secrets(value) == value


# Synthetic samples, assembled at run time so that no literal in this file
# has the shape of a real credential (secret scanners would flag it).
_SAMPLE_LEAKS = [
    "gAAAAA" + "B" * 34,                                   # Fernet token
    "eyJ" + "x" * 10 + ".eyJ" + "y" * 10 + ".sig",         # JWT
    "-----BEGIN " + "PRIVATE KEY-----",                     # PEM
    "https://user:" + "pw@api.example.com/v1",              # URL userinfo
    "https://api.example.com/v1?api" + "_key=abc123",       # credential query
    "Bearer " + "a" * 32,                                   # auth header
    "AK" + "IA" + "Q" * 16,                                 # AWS key id shape
    "sk" + "_live_" + "abc",                                # Stripe key prefix
]


class TestValueShapedSecrets:
    @pytest.mark.parametrize("leak", _SAMPLE_LEAKS)
    def test_secret_shaped_values_are_detected(self, leak: str) -> None:
        assert es.looks_like_secret_value(leak)
        assert es.redact_json_secrets({"note": leak, "list": [leak]}) == {"note": None, "list": [None]}

    @pytest.mark.parametrize("ordinary", [
        "Basic procedure to register a company",
        "https://facil.gq/reset?token={{token}}",
        "https://api.infobip.com/sms/2/text/advanced",
        "Licencia de apertura",
    ])
    def test_ordinary_text_is_not_flagged(self, ordinary: str) -> None:
        assert not es.looks_like_secret_value(ordinary)

    @pytest.mark.parametrize("key,value,kept", [
        ("token_endpoint", "/oauth/token", True),
        ("token_url", "https://auth.example.com/oauth/token", True),
        ("token_url", "https://auth.example.com/oauth/token#frag", False),
        ("token_endpoint", "/oauth/token?client_id=x", False),
        ("token_header", "X-Api-Key", True),
        ("token_header", "X-Api-Key: abc", False),
        ("token_type", "bearer", True),
        ("token_ttl", "3600", True),
        ("token_ttl", "abcdefabcdef", False),
    ])
    def test_location_keys_use_a_positive_allowlist(self, key, value, kept) -> None:
        assert es.redact_json_secrets({key: value}) == {key: value if kept else None}

    @pytest.mark.parametrize("name", ["pass", "PWD", "auth", "signature", "hmac", "pin"])
    def test_short_secret_names(self, name: str) -> None:
        assert es.is_secret_name(name)

    @pytest.mark.parametrize("name", ["passport_number", "author", "pinned", "auth_level_label"])
    def test_short_names_do_not_overmatch(self, name: str) -> None:
        assert not es.is_secret_name(name)

    def test_secret_shaped_text_column_stops_extraction(self) -> None:
        info = es.TableInfo(name="t", columns=["id", "api_base_url"], pk_columns=["id"])
        with pytest.raises(ValueError, match="t.api_base_url"):
            es.refuse_secret_text(info, [FakeRecord(id=1, api_base_url="https://u:p@host/x")])
        es.refuse_secret_text(info, [FakeRecord(id=1, api_base_url="https://host/x")])


def test_committed_seeds_hold_no_secret_shaped_value() -> None:
    import re as _re
    seeds = Path(__file__).resolve().parents[2] / "packages" / "backend" / "database" / "seeds"
    flagged = [
        f.name
        for f in sorted(seeds.glob("*.sql"))
        for m in _re.finditer(r"'((?:[^']|'')*)'", f.read_text(encoding="utf-8"))
        if es.looks_like_secret_value(m.group(1).replace("''", "'"))
    ]
    assert flagged == []


class TestSecretDetectionEdges:
    @pytest.mark.parametrize("leak", [
        "https://:" + "pw@host/x",                               # empty username
        "https://tok" + "en123@host/x",                          # token-only userinfo
        "config=" + "gAAAAA" + "C" * 30,                         # embedded Fernet
        '{"Authori' + 'zation": "Bearer ' + "z" * 24 + '"}',      # header inside text
    ])
    def test_unanchored_and_userinfo_forms(self, leak: str) -> None:
        assert es.looks_like_secret_value(leak)

    def test_placeholder_userinfo_is_not_flagged(self) -> None:
        assert not es.looks_like_secret_value("https://{{user}}@host/x")
        assert not es.looks_like_secret_value("contact: soporte@facil.gq")

    def test_text_array_with_a_secret_element_stops_extraction(self) -> None:
        info = es.TableInfo(name="t", columns=["id", "notes"], pk_columns=["id"],
                            array_types={"notes": "text[]"})
        with pytest.raises(ValueError, match="t.notes"):
            es.refuse_secret_text(info, [FakeRecord(id=1, notes=["ok", "Bearer " + "k" * 20])])

    def test_bytes_and_json_text_are_inspected(self) -> None:
        info = es.TableInfo(name="t", columns=["id", "blob", "meta"], pk_columns=["id"])
        with pytest.raises(ValueError, match="t.blob"):
            es.refuse_secret_text(info, [FakeRecord(id=1, blob=("-----BEGIN " + "RSA KEY").encode(), meta=None)])
        with pytest.raises(ValueError, match="t.meta"):
            es.refuse_secret_text(info, [FakeRecord(id=1, blob=None, meta='{"client_secret": "x"}')])
        es.refuse_secret_text(info, [FakeRecord(id=1, blob=b"plain", meta='{"label": "x"}')])


class TestUserinfoAndNestedJson:
    @pytest.mark.parametrize("leak", [
        "https://user:p#ss" + "@host/x",
        "https://user:p?ss" + "@host/x",
        "https://user:p{s}s" + "@host/x",
        "https://{{user}}:literal" + "pw@host/x",
    ])
    def test_any_password_character_is_caught(self, leak: str) -> None:
        assert es.looks_like_secret_value(leak)

    def test_only_pure_placeholders_are_exempt(self) -> None:
        assert not es.looks_like_secret_value("https://{{user}}:{{password}}@host/x")
        assert not es.looks_like_secret_value("https://{{user}}@host/x")

    def test_json_text_with_bom_or_whitespace_is_inspected(self) -> None:
        info = es.TableInfo(name="t", columns=["id", "meta"], pk_columns=["id"])
        for text in ['\ufeff{"client_secret": "x"}', '  \n[{"password": "x"}]']:
            with pytest.raises(ValueError, match="t.meta"):
                es.refuse_secret_text(info, [FakeRecord(id=1, meta=text)])

    def test_json_string_nested_in_json_is_redacted(self) -> None:
        value = {"payload": '{"api_key": "x"}', "label": '{"name": "ok"}'}
        assert es.redact_json_secrets(value) == {"payload": None, "label": '{"name": "ok"}'}


def test_malformed_json_text_with_a_secret_key_stops_extraction() -> None:
    info = es.TableInfo(name="t", columns=["id", "meta"], pk_columns=["id"])
    with pytest.raises(ValueError, match="t.meta"):
        es.refuse_secret_text(info, [FakeRecord(id=1, meta="{client_secret: abc, label: x")])
    es.refuse_secret_text(info, [FakeRecord(id=1, meta="{label: x, broken")])


@pytest.mark.parametrize("text", [
    "{config: password=x",
    '{data: "api_key=x',
    '{\\"client_secret\\": \\"abc\\"',
])
def test_malformed_json_with_any_secret_name_is_refused(text: str) -> None:
    info = es.TableInfo(name="t", columns=["id", "meta"], pk_columns=["id"])
    with pytest.raises(ValueError, match="t.meta"):
        es.refuse_secret_text(info, [FakeRecord(id=1, meta=text)])
    assert es.redact_json_secrets({"nested": text}) == {"nested": None}
