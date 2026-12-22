"""Bank statement readers (phase F4): SWIFT MT940 and ISO 20022 camt.053.

Pure functions — no database, no network. Every failure is a
``StatementError`` whose ``str()`` is a stable code:

    UNKNOWN_FORMAT, EMPTY, ENCODING, TOO_MANY_LINES, UNSAFE_XML, MALFORMED_XML,
    MALFORMED_STRUCTURE, MALFORMED_20, MALFORMED_25, MALFORMED_28C,
    MALFORMED_60, MALFORMED_61, MALFORMED_62, MALFORMED_64, MALFORMED_65,
    MALFORMED_86, MALFORMED_STMT, MALFORMED_ACCT, MALFORMED_BAL,
    MALFORMED_NTRY, BALANCE_MISMATCH,
    CURRENCY_MISMATCH (a line is not in the account currency),
    MULTIPLE_CURRENCIES (the statement balances disagree on the currency),
    INVALID_ARGUMENT, PARSER_ERROR (unexpected internal failure — a bug).

Each statement is checked: opening + sum(lines) == closing (exact Decimal)
and every line is in the account currency.
"""

from __future__ import annotations

from decimal import localcontext
from typing import List

from app.modules.payments.services.statements import camt053, mt940
from app.modules.payments.services.statements.models import (
    FORMAT_CAMT053,
    FORMAT_MT940,
    ParsedLine,
    ParsedStatement,
    StatementError,
)

__all__ = [
    "FORMAT_CAMT053",
    "FORMAT_MT940",
    "ParsedLine",
    "ParsedStatement",
    "StatementError",
    "detect_format",
    "parse_statement",
]

_CAMT_MARKER = camt053.NS_PREFIX.encode("ascii")


def _as_bytes(content: object) -> bytes:
    if isinstance(content, bytes):
        return content
    if isinstance(content, (bytearray, memoryview)):
        return bytes(content)
    raise StatementError("INVALID_ARGUMENT", "content must be bytes")


def detect_format(content: bytes) -> str:
    """'mt940' | 'camt053' ; raises StatementError EMPTY / ENCODING / UNKNOWN_FORMAT."""
    data = camt053.strip_bom(_as_bytes(content))
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise StatementError("ENCODING", "utf-16")
    head = data.lstrip()
    if not head:
        raise StatementError("EMPTY")
    if head.startswith(b"<"):
        if _CAMT_MARKER in data:
            return FORMAT_CAMT053
        raise StatementError("UNKNOWN_FORMAT")
    if head.startswith((b"{1:", b"{4:", b":20:")):
        return FORMAT_MT940
    raise StatementError("UNKNOWN_FORMAT")


def _check_statement(stmt: ParsedStatement) -> None:
    if any(line.currency != stmt.currency for line in stmt.lines):
        raise StatementError("CURRENCY_MISMATCH", "line")
    with localcontext() as ctx:
        ctx.prec = 60  # exact: no rounding even on 20 000 x 18-digit amounts
        total = stmt.opening_balance
        for line in stmt.lines:
            total += line.amount
        if total != stmt.closing_balance:
            raise StatementError("BALANCE_MISMATCH", stmt.statement_id[:40])


def parse_statement(content: bytes, *, max_lines: int = 20000) -> List[ParsedStatement]:
    """Parse one MT940 or camt.053 file (it may hold several statements)."""
    if isinstance(max_lines, bool) or not isinstance(max_lines, int) or max_lines < 1:
        raise StatementError("INVALID_ARGUMENT", "max_lines")
    data = _as_bytes(content)
    try:
        if data.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"<"):
            # XML safety first, even when the namespace is not camt.053
            camt053.assert_safe_xml(camt053.strip_bom(data))
        fmt = detect_format(data)
        if fmt == FORMAT_CAMT053:
            statements = camt053.parse(data, max_lines)
        else:
            statements = mt940.parse(data, max_lines)
        for stmt in statements:
            _check_statement(stmt)
        return statements
    except StatementError:
        raise
    except RecursionError:
        raise StatementError("MALFORMED_XML", "nesting") from None
    except Exception as exc:  # safety net: hostile input never escapes uncontrolled
        raise StatementError("PARSER_ERROR", type(exc).__name__) from exc
