"""SWIFT MT940 (Customer Statement Message) reader — strict public standard.

Supported fields: 20, 21, 25 / 25P, 28C, 60F / 60M, 61, 86, 62F / 62M, 64, 65.
Any other tag is rejected (``MALFORMED_STRUCTURE``): no bank-specific variant
is assumed. SWIFT block envelopes ``{1:..}{2:..}{3:..}{4:`` / ``-}`` / ``{5:..}``
are tolerated, as are bare files without envelope.

No regular expression is used: parsing is a linear character scan, so hostile
input cannot trigger catastrophic backtracking.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Dict, List, Optional, Tuple

from app.modules.payments.services.statements.models import (
    FORMAT_MT940,
    MAX_DESCRIPTION_LEN,
    ParsedLine,
    ParsedStatement,
    StatementError,
    clean_ref,
    clean_text,
    is_currency,
    raw_value,
)

_KNOWN_TAGS = {"20", "21", "25", "25P", "28C", "60F", "60M", "61", "86", "62F", "62M", "64", "65"}
_DIGITS = "0123456789"
_UPPER = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_ALNUM = _DIGITS + _UPPER + "abcdefghijklmnopqrstuvwxyz"


# ---------------------------------------------------------------------------
# Decoding & tokenising
# ---------------------------------------------------------------------------

def decode(content: bytes) -> str:
    """UTF-8 (BOM tolerated), fallback ISO-8859-1. Binary / UTF-16 is refused."""
    if content.startswith(b"\xef\xbb\xbf"):
        content = content[3:]
    if content.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in content:
        raise StatementError("ENCODING", "utf-16 or binary content")
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        return content.decode("iso-8859-1")


def _tag_of(line: str) -> Optional[Tuple[str, str]]:
    """``:TAG:value`` -> (TAG, value) when TAG is 2 digits + optional letter."""
    if len(line) < 4 or line[0] != ":":
        return None
    end = line.find(":", 1, 5)
    if end not in (3, 4):
        return None
    tag = line[1:end]
    if tag[0] not in _DIGITS or tag[1] not in _DIGITS:
        return None
    if len(tag) == 3 and tag[2] not in _UPPER:
        return None
    return tag, line[end + 1:]


def _strip_envelope(line: str) -> Optional[str]:
    """Remove SWIFT block headers/trailers. None = line carries no field data."""
    stripped = line.strip()
    if stripped.startswith("{"):
        pos = stripped.find("{4:")
        if pos < 0:
            return None  # {1:..}{2:..}{3:..} or {5:..} line
        stripped = stripped[pos + 3:].strip()
        return stripped or None
    if stripped == "-" or stripped.startswith("-}"):
        return None  # end of text block
    return line.rstrip()


def tokenize(text: str, max_lines: int) -> List[Tuple[str, str]]:
    """Split into (tag, value) fields; continuation lines are joined with '\\n'."""
    fields: List[List[str]] = []
    entries = 0
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = _strip_envelope(raw)
        if line is None or not line.strip():
            continue
        parsed = _tag_of(line)
        if parsed is not None:
            tag, value = parsed
            if tag not in _KNOWN_TAGS:
                raise StatementError("MALFORMED_STRUCTURE", f"unsupported tag {tag[:3]}")
            if tag == "61":
                entries += 1
                if entries > max_lines:
                    raise StatementError("TOO_MANY_LINES")
            fields.append([tag, value])
        elif fields:
            fields[-1][1] = fields[-1][1] + "\n" + line
        else:
            raise StatementError("MALFORMED_STRUCTURE", "data before first tag")
    return [(t, v) for t, v in fields]


# ---------------------------------------------------------------------------
# Elementary sub-fields
# ---------------------------------------------------------------------------

def parse_yymmdd(value: str, code: str) -> date:
    if len(value) != 6 or any(c not in _DIGITS for c in value):
        raise StatementError(code, "date")
    try:
        # YY -> 20YY : MT940 statements are contemporary (no 19xx business)
        return date(2000 + int(value[:2]), int(value[2:4]), int(value[4:6]))
    except ValueError:
        raise StatementError(code, "date") from None


def parse_amount(value: str, code: str) -> Decimal:
    """SWIFT 15d: digits with one decimal separator (',' per standard, '.' tolerated)."""
    if not value or len(value) > 15:
        raise StatementError(code, "amount")
    seps = 0
    for ch in value:
        if ch in ",.":
            seps += 1
        elif ch not in _DIGITS:
            raise StatementError(code, "amount")
    if seps > 1 or value[0] in ",.":
        raise StatementError(code, "amount")
    normalized = value.replace(",", ".")
    if normalized.endswith("."):
        normalized = normalized[:-1]
    try:
        return Decimal(normalized)
    except InvalidOperation:
        raise StatementError(code, "amount") from None


def parse_balance(value: str, code: str) -> Tuple[Decimal, date, str]:
    """``1!a6!n3!a15d`` : D/C mark, YYMMDD, currency, amount -> signed amount."""
    v = value.strip()
    if len(v) < 11 or v[0] not in "CD":
        raise StatementError(code, "balance")
    when = parse_yymmdd(v[1:7], code)
    currency = v[7:10]
    if not is_currency(currency):
        raise StatementError(code, "currency")
    amount = parse_amount(v[10:], code)
    return (-amount if v[0] == "D" else amount), when, currency


def _infer_entry_date(value_date: date, mmdd: str) -> date:
    """Entry date MMDD takes the year of the value date, choosing among
    year-1 / year / year+1 the closest valid date (handles Dec/Jan crossing)."""
    if len(mmdd) != 4 or any(c not in _DIGITS for c in mmdd):
        raise StatementError("MALFORMED_61", "entry date")
    month, day = int(mmdd[:2]), int(mmdd[2:])
    best: Optional[date] = None
    for year in (value_date.year - 1, value_date.year, value_date.year + 1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        if best is None or abs((candidate - value_date).days) < abs((best - value_date).days):
            best = candidate
    if best is None:
        raise StatementError("MALFORMED_61", "entry date")
    return best


def parse_61(value: str, currency: str) -> Dict[str, object]:
    """``6!n[4!n]2a[1!a]15d1!a3!c16x[//16x][CrLf34x]``."""
    first, _, supplementary = value.partition("\n")
    s = first.strip()
    if len(s) < 6:
        raise StatementError("MALFORMED_61", "too short")
    value_date = parse_yymmdd(s[:6], "MALFORMED_61")
    i = 6
    booking_date: Optional[date] = None
    if len(s) >= 10 and all(c in _DIGITS for c in s[6:10]):
        booking_date = _infer_entry_date(value_date, s[6:10])
        i = 10
    # Debit/credit mark: C, D, RC (reversal of credit), RD (reversal of debit)
    if s[i:i + 2] in ("RC", "RD"):
        mark = s[i:i + 2]
        i += 2
    elif s[i:i + 1] in ("C", "D"):
        mark = s[i]
        i += 1
    else:
        raise StatementError("MALFORMED_61", "mark")
    # Optional funds code = 3rd character of the currency code
    if i < len(s) and s[i] in _UPPER:
        if s[i] != currency[2]:
            raise StatementError("CURRENCY_MISMATCH", "funds code")
        i += 1
    start = i
    while i < len(s) and (s[i] in _DIGITS or s[i] in ",."):
        i += 1
    amount = parse_amount(s[start:i], "MALFORMED_61")
    # Transaction type identification code: N/F/S + 3 alphanumerics
    type_code = s[i:i + 4]
    if len(type_code) != 4 or type_code[0] not in "NFS" or any(c not in _ALNUM for c in type_code[1:]):
        raise StatementError("MALFORMED_61", "type code")
    i += 4
    rest = s[i:]
    customer, sep, bank = rest.partition("//")
    # Sign: C/RD -> credit (+), D/RC -> debit (-) — a reversal inverts the original
    signed = amount if mark in ("C", "RD") else -amount
    return {
        "value_date": value_date,
        "booking_date": booking_date,
        "amount": signed,
        "mark": mark,
        "type_code": type_code,
        "customer_reference": clean_ref(customer, null_tokens=("NONREF",)),
        "bank_reference": clean_ref(bank) if sep else None,
        "supplementary": clean_text(supplementary, 34 * 2),
        "raw": first,
    }


# ---------------------------------------------------------------------------
# Statement assembly
# ---------------------------------------------------------------------------

def _account(value: str, tag: str) -> str:
    first = value.split("\n", 1)[0]
    account = "".join(first.split())
    if not account or len(account) > 35:
        raise StatementError("MALFORMED_25", tag)
    return account


def _statement_number(value: str) -> str:
    v = value.strip()
    parts = v.split("/")
    if len(parts) > 2 or any(not p or len(p) > 5 or any(c not in _DIGITS for c in p) for p in parts):
        raise StatementError("MALFORMED_28C")
    return v


class _Builder:
    """Ordered state machine for one MT940 message."""

    # stages: 0 after :20:, 1 after :25:, 2 after :28C:, 3 after :60:, 4 after :62:
    def __init__(self, reference: str) -> None:
        ref = reference.strip()
        if not ref or len(ref) > 16 or "\n" in ref:
            raise StatementError("MALFORMED_20")
        self.reference = ref
        self.stage = 0
        self.account: Optional[str] = None
        self.number: Optional[str] = None
        self.currency: Optional[str] = None
        self.opening: Optional[Tuple[Decimal, date]] = None
        self.closing: Optional[Tuple[Decimal, date]] = None
        self.lines: List[Dict[str, object]] = []
        self.last_had_86 = True  # True = no open :61: waiting for its :86:

    def add(self, tag: str, value: str) -> None:
        if tag == "21":
            if self.stage != 0:
                raise StatementError("MALFORMED_STRUCTURE", "21")
        elif tag in ("25", "25P"):
            if self.stage != 0:
                raise StatementError("MALFORMED_STRUCTURE", "25")
            self.account = _account(value, tag)
            self.stage = 1
        elif tag == "28C":
            if self.stage != 1:
                raise StatementError("MALFORMED_STRUCTURE", "28C")
            self.number = _statement_number(value)
            self.stage = 2
        elif tag in ("60F", "60M"):
            if self.stage != 2:
                raise StatementError("MALFORMED_STRUCTURE", "60")
            amount, when, ccy = parse_balance(value, "MALFORMED_60")
            self.opening, self.currency = (amount, when), ccy
            self.stage = 3
        elif tag == "61":
            if self.stage != 3 or self.currency is None:
                raise StatementError("MALFORMED_STRUCTURE", "61")
            entry = parse_61(value, self.currency)
            entry["description"] = ""
            self.lines.append(entry)
            self.last_had_86 = False
        elif tag == "86":
            if self.stage == 3 and not self.last_had_86:
                self.lines[-1]["description"] = clean_text(value, MAX_DESCRIPTION_LEN)
                self.last_had_86 = True
            elif self.stage == 4 or (self.stage == 3 and not self.lines):
                pass  # statement-level information (before first :61: or after :62:)
            else:
                raise StatementError("MALFORMED_86", "misplaced or repeated")
        elif tag in ("62F", "62M"):
            if self.stage != 3:
                raise StatementError("MALFORMED_STRUCTURE", "62")
            amount, when, ccy = parse_balance(value, "MALFORMED_62")
            if ccy != self.currency:
                raise StatementError("MULTIPLE_CURRENCIES", "62")
            self.closing = (amount, when)
            self.stage = 4
            self.last_had_86 = True
        elif tag in ("64", "65"):
            if self.stage != 4:
                raise StatementError("MALFORMED_STRUCTURE", tag)
            _, _, ccy = parse_balance(value, f"MALFORMED_{tag}")
            if ccy != self.currency:
                raise StatementError("MULTIPLE_CURRENCIES", tag)
        else:  # pragma: no cover - tokenize() already rejects unknown tags
            raise StatementError("MALFORMED_STRUCTURE", tag)

    def build(self) -> ParsedStatement:
        if self.account is None:
            raise StatementError("MALFORMED_25", "missing")
        if self.number is None:
            raise StatementError("MALFORMED_28C", "missing")
        if self.opening is None or self.currency is None:
            raise StatementError("MALFORMED_60", "missing")
        if self.closing is None:
            raise StatementError("MALFORMED_62", "missing")
        lines = []
        for seq, e in enumerate(self.lines, start=1):
            raw = {"tag61": raw_value(str(e["raw"])), "mark": str(e["mark"])}
            if e["supplementary"]:
                raw["supplementary"] = str(e["supplementary"])
            lines.append(ParsedLine(
                sequence=seq,
                value_date=e["value_date"],  # type: ignore[arg-type]
                booking_date=e["booking_date"],  # type: ignore[arg-type]
                amount=e["amount"],  # type: ignore[arg-type]
                currency=self.currency,
                bank_reference=e["bank_reference"],  # type: ignore[arg-type]
                customer_reference=e["customer_reference"],  # type: ignore[arg-type]
                description=str(e["description"]),
                transaction_code=str(e["type_code"]),
                raw=raw,
            ))
        return ParsedStatement(
            format=FORMAT_MT940,
            statement_id=f"{self.reference}/{self.number}",
            account_number=self.account,
            currency=self.currency,
            opening_balance=self.opening[0],
            opening_date=self.opening[1],
            closing_balance=self.closing[0],
            closing_date=self.closing[1],
            lines=tuple(lines),
        )


def parse(content: bytes, max_lines: int) -> List[ParsedStatement]:
    fields = tokenize(decode(content), max_lines)
    statements: List[ParsedStatement] = []
    current: Optional[_Builder] = None
    for tag, value in fields:
        if tag == "20":
            if current is not None:
                statements.append(current.build())
            current = _Builder(value)
        elif current is None:
            raise StatementError("MALFORMED_20", "missing")
        else:
            current.add(tag, value)
    if current is not None:
        statements.append(current.build())
    if not statements:
        raise StatementError("EMPTY")
    return statements
