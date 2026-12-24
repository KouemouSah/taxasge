#!/usr/bin/env python3
"""Extract seed data from a live Postgres into idempotent SQL files.

Phase D-alt of the MIGRATIONS_BASELINE_REFACTOR_PLAN. Replaces the
classic `pg_dump --data-only --table=...` workflow with a Python-based
extractor that:

  - Connects via asyncpg (no pg_dump binary required).
  - Generates `INSERT INTO ... ON CONFLICT (pk) DO UPDATE SET ...` —
    idempotent by design, safe to apply on a populated DB.
  - Auto-detects the primary key from pg_constraint.
  - Falls back to `ON CONFLICT DO NOTHING` for tables without a PK.

Default table set (TIER_0): the **universal** seeds — RBAC + communication
templates. Reusable across any deployment of Facil (any country / org).
Permissions are also auto-synced at boot by `initialize_permissions()`
(see MEMORY.md rule #37); seeding them here is defense-in-depth.

TIER_1 is **deployment-specific** (TaxasGE Guinea-Ecuatorial taxonomies,
fiscal services, cities, etc.). NOT reusable across countries. See the
TIER_1_TABLES docstring inside this module for details.

Usage
-----
    # Extract the TIER_0 default set to database/seeds/
    python deploy/scripts/extract_seeds.py

    # Extend with TIER_1 reference data (fiscal_services, templates, etc.).
    python deploy/scripts/extract_seeds.py --tier=1

    # Extract a specific table.
    python deploy/scripts/extract_seeds.py --tables=cities,ministries

    # Custom output dir.
    python deploy/scripts/extract_seeds.py --output-dir=/tmp/seeds

Environment
-----------
DATABASE_URL  Required. Source DB to read from. NEVER mutated (read-only queries only).

Exit codes
----------
0  Extraction succeeded for all requested tables.
1  Configuration error (missing env, bad table name, etc.).
2  Database error during extraction.
3  No connection.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

try:
    import asyncpg
except ImportError:  # pragma: no cover
    print("ERROR: asyncpg required. Install: pip install asyncpg", file=sys.stderr)
    sys.exit(1)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUTPUT = REPO_ROOT / "packages" / "backend" / "database" / "seeds"


# ---------------------------------------------------------------------------
# Tiered table definitions
# ---------------------------------------------------------------------------

# TIER_0 — strict minimum requested by the user (2026-05-09):
#   roles, permissions, role_permissions, communication templates.
# Without these, the app can't sign up users (no roles) or send any
# transactional notification (no templates).
#
# Note: permissions are also auto-synced at boot by
# initialize_permissions() (see MEMORY.md rule #37). Including them in
# the seed is defense-in-depth — idempotent (ON CONFLICT DO UPDATE), no
# conflict with the boot sync. role_permissions are NOT auto-created by
# the boot, so the seed is the only way to provision them on a fresh DB.
TIER_0_TABLES: list[str] = [
    # Auth / RBAC
    "roles",
    "permissions",
    "role_permissions",
    # Communication templates
    "email_templates",
    "sms_templates",
    "push_templates",
    "notification_templates",
    "ussd_configurations",
    "communication_provider_settings",
]

# TIER_1 — DEPLOYMENT-SPECIFIC data. WARNING: this set is **NOT universal**.
# It contains tables whose content is bound to a specific country / state /
# institution (TaxasGE Guinea-Ecuatorial: Spanish ministries, local cities,
# country-specific fiscal services and tariffs, etc.).
#
# A new deployer in another country (e.g. Cameroon, Senegal) MUST NOT
# re-use this seed as-is — they should:
#   1. Skip TIER_1 on first deploy.
#   2. Configure their own taxonomies (ministries, sectors, categories,
#      cities, fiscal_services, etc.) via the admin UI.
#   3. Optionally re-run extract_seeds.py against THEIR DB to capture
#      their own TIER_1 for backups / disaster recovery.
#
# Use TIER_1 ONLY when re-bootstrapping an environment of the SAME
# deployment (e.g. setting up a staging clone of TaxasGE production).
TIER_1_TABLES: list[str] = TIER_0_TABLES + [
    # Country-specific taxonomies
    "categories",
    "ministries",
    "sectors",
    "cities",
    "entities",
    "entity_locations",
    # Country-specific catalog
    "fiscal_services",
    "service_keywords",
    "service_document_assignments",
    "service_procedure_assignments",
    "procedure_templates",
    "procedure_template_steps",
    "document_templates",
    "service_bundles",
    "service_bundle_items",
    "workflow_document_requirements",
    "workflow_tariffs",
    "workflow_supplement_config",
    "workflow_display_config",
    "tariff_supplements",
    # Country-specific i18n strings
    "translations",
    "entity_translations",
    # Country-specific scheduling
    "appointment_delay_rules",
    "appointment_slot_configs",
    # Mostly universal, but country-specific in practice (workflow names,
    # menu labels, etc.)
    "valid_workflow_codes",
    "system_rules",
    "workflow_menu_mapping",
    "workflows",
    "dashboard_registrations",
    "export_templates",
    # Pricing zones: service_bundle_items.zone_id and cities.zone_id point
    # here. Missing until 2026-12-24: a fresh install loaded 1 079 rows
    # pointing at zones that did not exist. Appended last so the existing
    # seed file numbers do not move.
    "commerce_zones",
]


# ---------------------------------------------------------------------------
# SQL literal formatting
# ---------------------------------------------------------------------------

def _array_element(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, (list, tuple)):
        return "{" + ",".join(_array_element(v) for v in value) + "}"
    if isinstance(value, bool):
        text = "true" if value else "false"
    else:
        text = str(value)
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def to_array_literal(value: list, array_type: str) -> str:
    """Postgres array literal, e.g. '{"a","b"}'::text[].

    asyncpg returns array columns (text[], uuid[], ...) as Python lists; they
    used to be rendered as JSONB, which a text[] column rejects ("column is
    of type text[] but expression is of type jsonb").
    """
    inner = "{" + ",".join(_array_element(v) for v in value) + "}"
    return "'" + inner.replace("'", "''") + "'::" + array_type


def to_sql_literal(value: Any, array_type: str | None = None) -> str:
    """Render a Python value as an inline Postgres literal.

    Handles: None, bool, int/float/Decimal, str, bytes, datetime/date/time,
    UUID, dict/list (JSONB), set, asyncpg Range types passthrough.
    `array_type` (e.g. "text[]") renders a list as a typed array literal.
    """
    if value is None:
        return "NULL"
    if array_type and isinstance(value, (list, tuple)):
        return to_array_literal(list(value), array_type)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float, Decimal)):
        return str(value)
    if isinstance(value, str):
        # Escape single quotes by doubling them. PG-style.
        return "'" + value.replace("'", "''") + "'"
    if isinstance(value, bytes):
        return "'\\x" + value.hex() + "'::bytea"
    if isinstance(value, UUID):
        return f"'{value}'::uuid"
    if isinstance(value, datetime):
        return f"'{value.isoformat()}'::timestamptz"
    if isinstance(value, date):
        return f"'{value.isoformat()}'::date"
    if isinstance(value, time):
        return f"'{value.isoformat()}'::time"
    if isinstance(value, (dict, list)):
        # JSONB. json.dumps escapes properly; then Postgres quote escape.
        as_json = json.dumps(value, default=str, ensure_ascii=False)
        return "'" + as_json.replace("'", "''") + "'::jsonb"
    if isinstance(value, set):
        # Postgres array literal — coerce to sorted list for determinism.
        items = sorted(str(v) for v in value)
        inner = ",".join(f'"{v}"' for v in items)
        return "'{" + inner + "}'"
    # Fallback: stringify and quote.
    return "'" + str(value).replace("'", "''") + "'"


# ---------------------------------------------------------------------------
# Schema introspection
# ---------------------------------------------------------------------------

@dataclass
class TableInfo:
    name: str
    columns: list[str]
    pk_columns: list[str]  # empty = no PK, will use ON CONFLICT DO NOTHING
    array_types: dict[str, str] = field(default_factory=dict)  # col -> "text[]"
    # Rendered as NULL: nullable FK columns whose target table is not seeded
    # (created_by -> users, ...: they would dangle on a fresh database) and
    # secret columns (is_secret_name).
    detached_columns: frozenset[str] = frozenset()
    json_columns: frozenset[str] = frozenset()  # values pass redact_json_column

    @property
    def has_pk(self) -> bool:
        return bool(self.pk_columns)


async def fetch_columns(conn: asyncpg.Connection, table: str) -> list[str]:
    rows = await conn.fetch(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = $1
        ORDER BY ordinal_position
        """,
        table,
    )
    return [r["column_name"] for r in rows]


async def fetch_array_types(conn: asyncpg.Connection, table: str) -> dict[str, str]:
    rows = await conn.fetch(
        """
        SELECT a.attname AS column_name,
               pg_catalog.format_type(a.atttypid, a.atttypmod) AS formatted
        FROM pg_attribute a
        JOIN pg_type t ON t.oid = a.atttypid
        WHERE a.attrelid = $1::regclass AND a.attnum > 0
          AND NOT a.attisdropped AND t.typcategory = 'A'
        """,
        f"public.{table}",
    )
    return {r["column_name"]: r["formatted"] for r in rows}


async def fetch_json_columns(conn: asyncpg.Connection, table: str) -> frozenset[str]:
    rows = await conn.fetch(
        """
        SELECT a.attname AS column_name
        FROM pg_attribute a
        WHERE a.attrelid = $1::regclass AND a.attnum > 0 AND NOT a.attisdropped
          AND a.atttypid IN ('json'::regtype, 'jsonb'::regtype)
        """,
        f"public.{table}",
    )
    return frozenset(r["column_name"] for r in rows)


async def fetch_pk_columns(conn: asyncpg.Connection, table: str) -> list[str]:
    rows = await conn.fetch(
        """
        SELECT a.attname AS column_name
        FROM pg_index i
        JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
        WHERE i.indrelid = $1::regclass AND i.indisprimary
        ORDER BY array_position(i.indkey, a.attnum)
        """,
        f"public.{table}",
    )
    return [r["column_name"] for r in rows]


async def table_exists(conn: asyncpg.Connection, table: str) -> bool:
    return bool(await conn.fetchval(
        """
        SELECT 1 FROM information_schema.tables
        WHERE table_schema = 'public' AND table_name = $1
        """,
        table,
    ))


# Secrets never go into a seed file (the repository is public). Matched on
# the column name, so a new *_encrypted / *_token column is covered without
# anyone remembering to list it. Until 2026-12-24 seed 009 shipped the
# Infobip API key ciphertext, encrypted with a key derived from the JWT
# secret stolen on 2026-12-14 (or from a constant published in the repo).
# Matched on the name with case, "_" and "-" removed (api_key, apiKey,
# API-KEY, apikey are the same key).
SECRET_WORDS = re.compile(
    r"(secret|password|passwd|token|encrypted|apikey|privatekey|accesskey|"
    r"authkey|authorization|bearer|credential|signingkey|clientkey)"
)
# A secret-named key that only names a location or a kind (token_endpoint,
# auth_type, token_ttl...) keeps its value when that value has the expected
# shape (positive allowlist); anything else is nulled.
_PLAIN_PATH = r"/[A-Za-z0-9._~{}%/-]*"
LOCATION_VALUE_SHAPES = (
    (re.compile(r"(endpoint|url|uri|path)$"),
     re.compile(rf"^(?:{_PLAIN_PATH}|https?://[A-Za-z0-9.-]+(?::\d+)?(?:{_PLAIN_PATH})?)$")),
    (re.compile(r"header$"), re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,63}$")),
    (re.compile(r"type$"), re.compile(r"^[A-Za-z0-9_-]{1,32}$")),
    (re.compile(r"(expiry|ttl)$"), re.compile(r"^\d{1,9}[smhd]?$")),
)

# Secret-shaped values, whatever their key or column: Fernet tokens, JWTs,
# PEM keys, URLs carrying credentials, auth headers, well-known API key
# prefixes. Checked on the value because a name-based matcher only sees
# what someone thought to call a secret.
SECRET_VALUE = re.compile(
    r"((?<![\w-])gAAAAA[\w-]{20,}"
    r"|\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*"
    r"|-----BEGIN [A-Z ]*KEY"
    # userinfo: user:password@ (any password character) and token@; only a
    # userinfo made entirely of {{placeholders}} is exempt.
    r"|://(?!(?:\{\{[^{}]*\}\}:?)+@)[^/\s'\"@]+@"
    r"|[?&](?:access_token|api_key|apikey|key|token|secret|password|sig|signature)=(?!\{\{)[^&\s'\"]+"
    r"|^\s*(?:bearer|basic)\s+[A-Za-z0-9+/=._~-]{16,}\s*$"
    r"|authorization[\"']?\s*[:=]\s*[\"']?(?:bearer|basic)\s+[A-Za-z0-9+/=._~-]{16,}"
    r"|\b(?:sk_live_|rk_live_|AKIA[0-9A-Z]{16}|AIza[\w-]{30,}|xox[abp]-|ghp_|github_pat_|SG\.[\w-]{16,}\.))",
    re.IGNORECASE,
)
# Normalised names that are secrets on their own, too short for SECRET_WORDS
# (which would then match "passport", "author"...).
SECRET_EXACT_NAMES = frozenset({"pass", "pwd", "auth", "signature", "hmac", "pin"})


def _normalized(name: str) -> str:
    return re.sub(r"[_\-\s]", "", name).lower()


def is_secret_name(name: str) -> bool:
    norm = _normalized(name)
    return norm in SECRET_EXACT_NAMES or bool(SECRET_WORDS.search(norm))


def looks_like_secret_value(value: Any) -> bool:
    return isinstance(value, str) and bool(SECRET_VALUE.search(value))


def secret_columns(columns: list[str]) -> frozenset[str]:
    return frozenset(c for c in columns if is_secret_name(c))


def _keeps_value(key: str, value: Any) -> bool:
    """A secret-named JSON key keeps its value only if it has the shape
    its name announces (a plain location, a header name, a short kind)."""
    if not isinstance(value, str) or looks_like_secret_value(value):
        return False
    norm = _normalized(key)
    return any(k.search(norm) and v.match(value) for k, v in LOCATION_VALUE_SHAPES)


_NOT_JSON = object()


def _as_json(text: str) -> Any:
    """Decoded value if `text` is a JSON object/array (leading BOM and
    whitespace ignored), else _NOT_JSON."""
    stripped = text.lstrip("\ufeff \t\r\n")
    if stripped[:1] not in ("{", "["):
        return _NOT_JSON
    try:
        return json.loads(stripped)
    except ValueError:
        return _NOT_JSON


_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")


def _malformed_json_with_secret_name(text: str) -> bool:
    """Text that starts like JSON but does not parse cannot be inspected key
    by key: fail closed as soon as any word in it is a secret name, whatever
    the quoting or escaping."""
    if text.lstrip("\ufeff \t\r\n")[:1] not in ("{", "["):
        return False
    if _as_json(text) is not _NOT_JSON:
        return False
    return any(is_secret_name(w) for w in _WORD.findall(text))


def redact_json_secrets(value: Any) -> Any:
    """Copy of a decoded JSON value with secrets nulled.

    Name-based column redaction misses credentials kept inside JSON
    configuration (seed 009 shipped the WhatsApp webhook verify token in
    communication_provider_settings.config). Fail-closed: a secret-named
    key loses its whole value, nested objects and lists included, and a
    secret-shaped string is nulled whatever its key.
    """
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if is_secret_name(k) and not _keeps_value(k, v):
                out[k] = None
            else:
                out[k] = redact_json_secrets(v)
        return out
    if isinstance(value, list):
        return [redact_json_secrets(v) for v in value]
    if looks_like_secret_value(value):
        return None
    if isinstance(value, str):
        # JSON stored as a string inside JSON gets the same check.
        nested = _as_json(value)
        if nested is not _NOT_JSON and redact_json_secrets(nested) != nested:
            return None
        if _malformed_json_with_secret_name(value):
            return None
    return value


def _holds_secret(value: Any) -> bool:
    """Secret-shaped anywhere inside a value: strings, bytes, containers
    (text[] columns), and text that is itself JSON (checked like a json
    column: a secret-named key with a value counts)."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = bytes(value).decode("utf-8", errors="replace")
    if isinstance(value, str):
        if looks_like_secret_value(value):
            return True
        decoded = _as_json(value)
        if decoded is not _NOT_JSON:
            return redact_json_secrets(decoded) != decoded
        return _malformed_json_with_secret_name(value)
    if isinstance(value, dict):
        return redact_json_secrets(value) != value or any(_holds_secret(v) for v in value.values())
    if isinstance(value, (list, tuple, set, frozenset)):
        return any(_holds_secret(v) for v in value)
    return False


def refuse_secret_text(info: "TableInfo", rows) -> None:
    """Non-JSON columns are not rewritten (nulling part of a template would
    corrupt it): a secret-shaped value stops the extraction instead."""
    for row in rows:
        for c in info.columns:
            if c in info.detached_columns or c in info.json_columns:
                continue
            if _holds_secret(row[c]):
                raise ValueError(
                    f"{info.name}.{c} holds a secret-shaped value: clean the source "
                    f"row or add the column to the redacted set before extracting."
                )


def redact_json_column(value: Any) -> Any:
    """asyncpg returns json/jsonb as text: decode, redact, re-encode the
    way Postgres prints jsonb (", " / ": " separators, key order kept)."""
    if value is None:
        return None
    if isinstance(value, str):
        redacted = redact_json_secrets(json.loads(value))
        return json.dumps(redacted, ensure_ascii=False)
    return redact_json_secrets(value)


FK_COLUMNS_SQL = """
    SELECT a.attname AS column_name, c.confrelid::regclass::text AS target,
           a.attnotnull AS not_null
    FROM pg_constraint c
    CROSS JOIN LATERAL unnest(c.conkey) AS k(attnum)
    JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum
    WHERE c.contype = 'f' AND c.conrelid = $1::regclass
"""


def _bare_table(regclass_text: str) -> str:
    name = regclass_text.split(".")[-1]
    return name.strip('"')


async def fetch_detached_columns(
    conn: asyncpg.Connection, table: str, seeded: frozenset[str],
) -> frozenset[str]:
    """FK columns of `table` whose target is outside the seed set.

    A NOT NULL one cannot be nulled: the seed set itself is incomplete, so
    extraction fails instead of producing seeds that cannot load cleanly.
    """
    detached = set()
    for row in await conn.fetch(FK_COLUMNS_SQL, f"public.{table}"):
        if _bare_table(row["target"]) in seeded:
            continue
        if row["not_null"]:
            raise ValueError(
                f"{table}.{row['column_name']} is NOT NULL and references "
                f"{row['target']}, which is not in the seed set: add it."
            )
        detached.add(row["column_name"])
    return frozenset(detached)


async def fetch_table_info(
    conn: asyncpg.Connection, table: str, seeded: frozenset[str] = frozenset(),
) -> TableInfo:
    cols = await fetch_columns(conn, table)
    pk = await fetch_pk_columns(conn, table)
    arrays = await fetch_array_types(conn, table)
    detached = await fetch_detached_columns(conn, table, seeded | {table})
    return TableInfo(name=table, columns=cols, pk_columns=pk,
                     array_types=arrays,
                     detached_columns=detached | secret_columns(cols),
                     json_columns=await fetch_json_columns(conn, table))


# ---------------------------------------------------------------------------
# Seed file generation
# ---------------------------------------------------------------------------

def render_seed_sql(info: TableInfo, rows: list[asyncpg.Record]) -> str:
    """Build the full .sql content for one table."""
    if not info.columns:
        return f"-- Table {info.name}: no columns introspected, skipping.\n"
    header = [
        f"-- Generated by deploy/scripts/extract_seeds.py — DO NOT EDIT",
        f"-- Table: public.{info.name}",
        f"-- Rows:  {len(rows)}",
        f"-- Generated: {datetime.now(timezone.utc).isoformat()}",
        "",
        "BEGIN;",
        "",
    ]
    body: list[str] = []

    if not rows:
        body.append(f"-- (empty — no rows to insert)")
    else:
        col_list = ", ".join(f'"{c}"' for c in info.columns)
        for row in rows:
            values = ", ".join(
                "NULL" if c in info.detached_columns
                else to_sql_literal(redact_json_column(row[c]), info.array_types.get(c))
                if c in info.json_columns
                else to_sql_literal(row[c], info.array_types.get(c))
                for c in info.columns
            )
            stmt = f'INSERT INTO public."{info.name}" ({col_list})\n  VALUES ({values})'
            if info.has_pk:
                pk_list = ", ".join(f'"{c}"' for c in info.pk_columns)
                non_pk = [c for c in info.columns if c not in info.pk_columns]
                if non_pk:
                    set_clause = ", ".join(
                        f'"{c}" = EXCLUDED."{c}"' for c in non_pk
                    )
                    stmt += f"\n  ON CONFLICT ({pk_list}) DO UPDATE SET {set_clause}"
                else:
                    stmt += f"\n  ON CONFLICT ({pk_list}) DO NOTHING"
            else:
                stmt += "\n  ON CONFLICT DO NOTHING"
            body.append(stmt + ";")

    return "\n".join(header) + "\n".join(body) + "\n\nCOMMIT;\n"


# ---------------------------------------------------------------------------
# Extraction orchestrator
# ---------------------------------------------------------------------------

@dataclass
class ExtractResult:
    table: str
    rows_extracted: int
    output_path: Path
    skipped_reason: str = ""


async def extract_table(
    conn: asyncpg.Connection,
    table: str,
    output_dir: Path,
    seed_index: int,
    seeded: frozenset[str] = frozenset(),
) -> ExtractResult:
    if not await table_exists(conn, table):
        return ExtractResult(
            table=table, rows_extracted=0,
            output_path=Path("/dev/null"),
            skipped_reason="table not found in public schema",
        )
    info = await fetch_table_info(conn, table, seeded)
    rows = await conn.fetch(f'SELECT * FROM public."{table}"')
    refuse_secret_text(info, rows)
    sql = render_seed_sql(info, rows)
    out_file = output_dir / f"{seed_index:03d}_{table}.sql"
    out_file.write_text(sql, encoding="utf-8")
    return ExtractResult(
        table=table,
        rows_extracted=len(rows),
        output_path=out_file,
    )


async def main_async(
    database_url: str,
    tables: list[str],
    output_dir: Path,
) -> int:
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        conn = await asyncpg.connect(database_url)
    except Exception as e:
        print(f"ERROR: could not connect to database: {e}", file=sys.stderr)
        return 3

    rc = 0
    try:
        results: list[ExtractResult] = []
        for idx, table in enumerate(tables, start=1):
            try:
                result = await extract_table(
                    conn, table, output_dir, idx, frozenset(tables),
                )
            except Exception as e:
                print(f"ERROR extracting {table}: {e}", file=sys.stderr)
                rc = 2
                continue
            results.append(result)
            if result.skipped_reason:
                print(f"  - {table}: SKIPPED ({result.skipped_reason})")
            else:
                print(f"  + {table}: {result.rows_extracted} rows -> "
                      f"{result.output_path.name}")
        print(f"\n[OK] Extracted {len(results)} tables to {output_dir}")
        total_rows = sum(r.rows_extracted for r in results)
        print(f"  Total rows: {total_rows}")
    finally:
        await conn.close()
    return rc


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_tables_arg(value: str | None, tier: int) -> list[str]:
    if value:
        return [t.strip() for t in value.split(",") if t.strip()]
    if tier == 1:
        return TIER_1_TABLES
    return TIER_0_TABLES


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--database-url",
        default=os.environ.get("DATABASE_URL"),
        help="Postgres URL (default: $DATABASE_URL).",
    )
    parser.add_argument(
        "--tier", type=int, choices=[0, 1], default=0,
        help="Preset table set: 0=minimum (default), 1=full reference data.",
    )
    parser.add_argument(
        "--tables", default=None,
        help="Comma-separated table names (overrides --tier).",
    )
    parser.add_argument(
        "--output-dir", type=Path, default=DEFAULT_OUTPUT,
        help=f"Directory for generated SQL (default: {DEFAULT_OUTPUT}).",
    )
    args = parser.parse_args(argv)

    if not args.database_url:
        print("ERROR: DATABASE_URL is required (env or --database-url).",
              file=sys.stderr)
        return 1

    tables = parse_tables_arg(args.tables, args.tier)
    if not tables:
        print("ERROR: no tables to extract.", file=sys.stderr)
        return 1

    print(f"Extracting {len(tables)} tables to {args.output_dir}")
    print(f"Tables: {', '.join(tables)}")
    return asyncio.run(main_async(args.database_url, tables, args.output_dir))


if __name__ == "__main__":
    sys.exit(main())
