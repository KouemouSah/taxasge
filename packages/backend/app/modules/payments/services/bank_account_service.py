"""
Entity bank accounts and collection routing (phase F2, 2026-12-19).

Decisions:
- treasury_collects is the default (no collection_routing row) and the
  current reality; an entity may switch a channel (counter, bank_transfer,
  electronic) to entity_collects once it has an active collection account.
- A licence single payment (L2) always goes to the configured collector;
  entity_collects only applies to the entity's own non-licence payments.
  The DB trigger (migration 356) freezes collector + account per payment.
- MOCK accounts (number 'MOCK-…', is_mock) stand in for missing real
  accounts. In production they are forced inactive at startup and cannot be
  created or activated. They are NEVER printed on a citizen document:
  `document_account()` is the single resolver for documents.
- Account numbers leave the service masked, except through
  `document_account()` (the payer needs the real number to transfer).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional
from uuid import UUID

from loguru import logger

BANK_CODES = ("BANGE", "CCEIBANK", "SGBGE", "ECOBANK", "BGFI")
CHANNELS = ("counter", "bank_transfer", "electronic")
MODES = ("treasury_collects", "entity_collects")
MOCK_PREFIX = "MOCK-"


class BankAccountError(ValueError):
    """Business refusal; str(e) is a stable code for the UI."""


def _is_production() -> bool:
    from app.config import get_settings
    return get_settings().ENVIRONMENT == "production"


def mask_number(number: Optional[str]) -> Optional[str]:
    if not number:
        return number
    if number.startswith(MOCK_PREFIX):
        return number  # placeholder, not a secret — shows it is fictitious
    tail = number[-4:] if len(number) > 4 else number[-2:]
    return "•••• " + tail


def _public(row) -> Dict[str, Any]:
    d = dict(row)
    d["account_number_masked"] = mask_number(d.pop("account_number", None))
    iban = d.pop("iban", None)
    d["iban_masked"] = mask_number(iban) if iban else None
    for k in ("id", "created_by", "updated_by"):
        if d.get(k) is not None:
            d[k] = str(d[k])
    for k in ("created_at", "updated_at"):
        if d.get(k) is not None:
            d[k] = d[k].isoformat()
    return d


@dataclass
class AccountInput:
    entity_code: str
    bank_code: str
    label: str
    account_number: str
    iban: Optional[str] = None
    accepts_collection: bool = True
    accepts_reversement: bool = False
    is_primary_collection: bool = False
    is_primary_reversement: bool = False
    is_active: bool = True
    notes: Optional[str] = None


_ACCOUNT_COLS = """id, entity_code, bank_code, label, account_number, iban, currency,
    accepts_collection, accepts_reversement, is_primary_collection,
    is_primary_reversement, is_mock, is_active, notes, created_at, updated_at"""


class BankAccountService:

    # ------------------------------------------------------------- reads
    @staticmethod
    async def overview(conn) -> Dict[str, Any]:
        """Accounts (masked), routing and per-entity coverage alerts for the
        entities that have accounts, routing or that the Treasury collects for."""
        accounts = await conn.fetch("""
            SELECT a.*, e.name AS entity_name
            FROM entity_bank_accounts a JOIN entities e ON e.code = a.entity_code
            ORDER BY a.entity_code, a.is_mock, a.bank_code""")
        routing = await conn.fetch("""
            SELECT cr.entity_code, cr.channel, cr.mode, cr.updated_at, u.full_name AS updated_by_name
            FROM collection_routing cr LEFT JOIN users u ON u.id = cr.updated_by
            ORDER BY cr.entity_code, cr.channel""")
        collector = await conn.fetchval("SELECT default_payment_collector()")
        entities = await conn.fetch("""
            SELECT e.code, e.name
            FROM entities e
            WHERE e.is_active AND (
                e.code IN (SELECT entity_code FROM entity_bank_accounts)
                OR e.code IN (SELECT entity_code FROM collection_routing)
                OR e.code IN (SELECT DISTINCT beneficiary_entity_code FROM payment_allocations)
                OR e.code = default_payment_collector())
            ORDER BY e.code""")
        by_entity: Dict[str, List[Dict[str, Any]]] = {}
        for a in accounts:
            by_entity.setdefault(a["entity_code"], []).append(a)
        coverage = []
        for e in entities:
            rows = by_entity.get(e["code"], [])
            active = [a for a in rows if a["is_active"]]
            real = [a for a in active if not a["is_mock"]]
            coverage.append({
                "entity_code": e["code"], "entity_name": e["name"],
                "is_collector": e["code"] == collector,
                "active_accounts": len(active), "real_accounts": len(real),
                "has_collection_account": any(a["accepts_collection"] for a in active),
                "has_reversement_account": any(a["accepts_reversement"] for a in active),
                "only_mock": bool(active) and not real,
                "missing_real_account": not real,
            })
        return {
            "environment_is_production": _is_production(),
            "default_collector": collector,
            "accounts": [_public(a) for a in accounts],
            "routing": [{**dict(r), "updated_at": r["updated_at"].isoformat()} for r in routing],
            "coverage": coverage,
            "channels": list(CHANNELS),
            "banks": list(BANK_CODES),
        }

    # ------------------------------------------------------------ writes
    @staticmethod
    def _validate(inp: AccountInput) -> None:
        if inp.bank_code not in BANK_CODES:
            raise BankAccountError("INVALID_BANK")
        number = (inp.account_number or "").strip()
        if len(number) < 4 or len(number) > 64:
            raise BankAccountError("INVALID_ACCOUNT_NUMBER")
        if number.startswith(MOCK_PREFIX) and _is_production():
            raise BankAccountError("MOCK_FORBIDDEN_IN_PRODUCTION")
        if not (inp.accepts_collection or inp.accepts_reversement):
            raise BankAccountError("PURPOSE_REQUIRED")
        if inp.is_primary_collection and not (inp.accepts_collection and inp.is_active):
            raise BankAccountError("PRIMARY_NEEDS_ACTIVE_PURPOSE")
        if inp.is_primary_reversement and not (inp.accepts_reversement and inp.is_active):
            raise BankAccountError("PRIMARY_NEEDS_ACTIVE_PURPOSE")

    @staticmethod
    async def _clear_primaries(conn, entity_code: str, inp: AccountInput, keep: Optional[UUID]) -> None:
        if inp.is_primary_collection:
            await conn.execute("""UPDATE entity_bank_accounts SET is_primary_collection = false, updated_at = now()
                                  WHERE entity_code = $1 AND is_primary_collection AND id IS DISTINCT FROM $2""",
                               entity_code, keep)
        if inp.is_primary_reversement:
            await conn.execute("""UPDATE entity_bank_accounts SET is_primary_reversement = false, updated_at = now()
                                  WHERE entity_code = $1 AND is_primary_reversement AND id IS DISTINCT FROM $2""",
                               entity_code, keep)

    @classmethod
    async def create(cls, conn, inp: AccountInput, user_id: Optional[UUID]) -> Dict[str, Any]:
        cls._validate(inp)
        number = inp.account_number.strip()
        async with conn.transaction():
            if not await conn.fetchval("SELECT 1 FROM entities WHERE code = $1 AND is_active", inp.entity_code):
                raise BankAccountError("ENTITY_NOT_FOUND")
            if await conn.fetchval("SELECT 1 FROM entity_bank_accounts WHERE bank_code = $1 AND account_number = $2",
                                   inp.bank_code, number):
                raise BankAccountError("ACCOUNT_ALREADY_EXISTS")
            await cls._clear_primaries(conn, inp.entity_code, inp, None)
            row = await conn.fetchrow(f"""
                INSERT INTO entity_bank_accounts (entity_code, bank_code, label, account_number, iban,
                    accepts_collection, accepts_reversement, is_primary_collection, is_primary_reversement,
                    is_mock, is_active, notes, created_by, updated_by)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$13)
                RETURNING {_ACCOUNT_COLS}""",
                inp.entity_code, inp.bank_code, inp.label.strip(), number, (inp.iban or "").strip() or None,
                inp.accepts_collection, inp.accepts_reversement, inp.is_primary_collection,
                inp.is_primary_reversement, number.startswith(MOCK_PREFIX), inp.is_active,
                inp.notes, user_id)
        logger.info(f"Bank account {row['id']} created for {inp.entity_code} ({inp.bank_code}) by {user_id}")
        return _public(row)

    @classmethod
    async def update(cls, conn, account_id: UUID, changes: Dict[str, Any], user_id: Optional[UUID]) -> Dict[str, Any]:
        """Partial update. The number and the bank are immutable (history,
        frozen payments): replace the account instead."""
        allowed = {"label", "iban", "accepts_collection", "accepts_reversement", "is_primary_collection",
                   "is_primary_reversement", "is_active", "notes"}
        unknown = set(changes) - allowed
        if unknown:
            raise BankAccountError("FIELD_NOT_EDITABLE")
        async with conn.transaction():
            cur = await conn.fetchrow(f"SELECT {_ACCOUNT_COLS} FROM entity_bank_accounts WHERE id = $1 FOR UPDATE",
                                      account_id)
            if cur is None:
                raise LookupError("ACCOUNT_NOT_FOUND")
            merged = {**dict(cur), **changes}
            inp = AccountInput(entity_code=cur["entity_code"], bank_code=cur["bank_code"],
                               label=merged["label"], account_number=cur["account_number"],
                               iban=merged["iban"], accepts_collection=merged["accepts_collection"],
                               accepts_reversement=merged["accepts_reversement"],
                               is_primary_collection=merged["is_primary_collection"],
                               is_primary_reversement=merged["is_primary_reversement"],
                               is_active=merged["is_active"], notes=merged["notes"])
            if cur["is_mock"] and inp.is_active and _is_production():
                raise BankAccountError("MOCK_FORBIDDEN_IN_PRODUCTION")
            cls._validate(inp)
            if not inp.is_active or not inp.accepts_collection:
                # The last collection account of an entity that collects itself.
                still = await conn.fetchval("""
                    SELECT count(*) FROM entity_bank_accounts
                    WHERE entity_code = $1 AND id <> $2 AND is_active AND accepts_collection""",
                    cur["entity_code"], account_id)
                routed = await conn.fetchval("""SELECT 1 FROM collection_routing
                                                WHERE entity_code = $1 AND mode = 'entity_collects'""",
                                             cur["entity_code"])
                if routed and not still:
                    raise BankAccountError("LAST_ACCOUNT_OF_SELF_COLLECTING_ENTITY")
            await cls._clear_primaries(conn, cur["entity_code"], inp, account_id)
            row = await conn.fetchrow(f"""
                UPDATE entity_bank_accounts SET label = $2, iban = $3, accepts_collection = $4,
                    accepts_reversement = $5, is_primary_collection = $6, is_primary_reversement = $7,
                    is_active = $8, notes = $9, updated_by = $10, updated_at = now()
                WHERE id = $1 RETURNING {_ACCOUNT_COLS}""",
                account_id, inp.label.strip(), (inp.iban or "").strip() or None, inp.accepts_collection,
                inp.accepts_reversement, inp.is_primary_collection, inp.is_primary_reversement,
                inp.is_active, inp.notes, user_id)
        logger.info(f"Bank account {account_id} updated by {user_id}: {sorted(changes)}")
        return _public(row)

    @staticmethod
    async def set_routing(conn, entity_code: str, channel: str, mode: str, user_id: Optional[UUID]) -> Dict[str, Any]:
        if channel not in CHANNELS:
            raise BankAccountError("INVALID_CHANNEL")
        if mode not in MODES:
            raise BankAccountError("INVALID_MODE")
        async with conn.transaction():
            if not await conn.fetchval("SELECT 1 FROM entities WHERE code = $1 AND is_active", entity_code):
                raise BankAccountError("ENTITY_NOT_FOUND")
            if entity_code == await conn.fetchval("SELECT default_payment_collector()"):
                raise BankAccountError("COLLECTOR_ALWAYS_COLLECTS")
            if mode == "entity_collects":
                ok = await conn.fetchval("""
                    SELECT 1 FROM entity_bank_accounts
                    WHERE entity_code = $1 AND is_active AND accepts_collection AND (NOT is_mock OR NOT $2)""",
                    entity_code, _is_production())
                if not ok:
                    raise BankAccountError("ENTITY_HAS_NO_COLLECTION_ACCOUNT")
                await conn.execute("""
                    INSERT INTO collection_routing (entity_code, channel, mode, updated_by, updated_at)
                    VALUES ($1, $2, $3, $4, now())
                    ON CONFLICT (entity_code, channel) DO UPDATE
                        SET mode = EXCLUDED.mode, updated_by = EXCLUDED.updated_by, updated_at = now()""",
                    entity_code, channel, mode, user_id)
            else:
                # Default mode = no row (one source of truth for "current reality").
                await conn.execute("DELETE FROM collection_routing WHERE entity_code = $1 AND channel = $2",
                                   entity_code, channel)
        logger.info(f"Collection routing {entity_code}/{channel} -> {mode} by {user_id}")
        return {"entity_code": entity_code, "channel": channel, "mode": mode}

    # --------------------------------------------------- citizen documents
    @staticmethod
    async def document_account(conn, payment_id) -> Optional[Dict[str, Any]]:
        """THE resolver for citizen documents: the account frozen on the
        payment, only if real (never a mock, in any environment) and active.
        None → the document shows no account (pay at the counter)."""
        row = await conn.fetchrow("""
            SELECT a.bank_code, a.account_number, a.iban, a.label, a.is_mock, a.is_active,
                   e.name AS owner_name, bc.bank_name
            FROM service_payments sp
            JOIN entity_bank_accounts a ON a.id = sp.collection_account_id
            JOIN entities e ON e.code = a.entity_code
            LEFT JOIN bank_configurations bc ON bc.bank_code = a.bank_code
            WHERE sp.id = $1::uuid""", str(payment_id))
        if row is None or row["is_mock"] or not row["is_active"] or row["account_number"].startswith(MOCK_PREFIX):
            return None
        return {"bank_code": row["bank_code"], "bank_name": row["bank_name"] or row["bank_code"],
                "account_number": row["account_number"], "iban": row["iban"],
                "holder": row["owner_name"]}

    # ---------------------------------------------------------- startup
    @staticmethod
    async def enforce_production_mock_guard(conn) -> int:
        """Production: every mock account inactive and never primary.
        Returns how many rows were changed (0 when already clean)."""
        if not _is_production():
            return 0
        changed = await conn.fetchval("""
            WITH upd AS (
                UPDATE entity_bank_accounts
                SET is_active = false, is_primary_collection = false, is_primary_reversement = false,
                    updated_at = now()
                WHERE is_mock AND (is_active OR is_primary_collection OR is_primary_reversement)
                RETURNING 1)
            SELECT count(*) FROM upd""")
        if changed:
            logger.critical(f"Production: {changed} MOCK bank account(s) deactivated at startup")
        return int(changed or 0)
