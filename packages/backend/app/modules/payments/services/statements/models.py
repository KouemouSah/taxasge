"""Bank statement data model (phase F4) — pure, immutable, no I/O.

Shared contract between the MT940 / CAMT.053 readers and the F4 deposit /
bank reconciliation services. Amounts are exact ``Decimal`` values, signed
from the account holder's point of view: credit > 0, debit < 0.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Dict, Optional, Tuple

FORMAT_MT940 = "mt940"
FORMAT_CAMT053 = "camt053"

MAX_REFERENCE_LEN = 128
MAX_DESCRIPTION_LEN = 1000
MAX_RAW_VALUE_LEN = 200


class StatementError(ValueError):
    """Any statement reading failure.

    ``str(e)`` is always the stable machine code (``e.code``), e.g.
    ``BALANCE_MISMATCH``. ``e.detail`` is a short, non-sensitive hint for logs
    (never echoed file content beyond a few characters).
    """

    def __init__(self, code: str, detail: Optional[str] = None) -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail

    def __str__(self) -> str:
        return self.code


@dataclass(frozen=True)
class ParsedLine:
    sequence: int
    value_date: date
    booking_date: Optional[date]
    amount: Decimal
    currency: str
    bank_reference: Optional[str]
    customer_reference: Optional[str]
    description: str
    transaction_code: Optional[str]
    raw: Dict[str, str]


@dataclass(frozen=True)
class ParsedStatement:
    format: str
    statement_id: str
    account_number: str
    currency: str
    opening_balance: Decimal
    opening_date: date
    closing_balance: Decimal
    closing_date: date
    lines: Tuple[ParsedLine, ...]


# ---------------------------------------------------------------------------
# Shared helpers (used by both readers)
# ---------------------------------------------------------------------------

def clean_text(value: Optional[str], max_len: int) -> str:
    """Remove control characters, collapse whitespace, truncate."""
    if not value:
        return ""
    out = []
    for ch in value:
        if ch in "\r\n\t":
            out.append(" ")
        elif unicodedata.category(ch) in ("Cc", "Cs"):
            continue
        else:
            out.append(ch)
    return " ".join("".join(out).split())[:max_len]


def clean_ref(value: Optional[str], *, null_tokens: Tuple[str, ...] = ()) -> Optional[str]:
    """Reference cleanup: stripped, control chars removed, max 128, empty/null token -> None."""
    text = clean_text(value, MAX_REFERENCE_LEN)
    if not text or text.upper() in null_tokens:
        return None
    return text


def raw_value(value: Optional[str]) -> str:
    return clean_text(value, MAX_RAW_VALUE_LEN)


def is_currency(code: str) -> bool:
    return len(code) == 3 and all("A" <= c <= "Z" for c in code)
