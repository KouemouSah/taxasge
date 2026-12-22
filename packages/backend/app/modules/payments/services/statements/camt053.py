"""ISO 20022 camt.053 (BankToCustomerStatement) reader — any 001.xx version.

The version is taken from the root namespace
``urn:iso:std:iso:20022:tech:xsd:camt.053.001.<NN>``; no version is hard-coded.
Only the elements common to all published versions are read.

Hardened XML: DOCTYPE / ENTITY declarations are refused on the raw bytes
before parsing (billion laughs, XXE), the declared encoding must be UTF-8,
and lxml runs without entity resolution, network, DTD loading or huge trees.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Dict, List, Optional, Tuple

from lxml import etree

from app.modules.payments.services.statements.models import (
    FORMAT_CAMT053,
    MAX_DESCRIPTION_LEN,
    ParsedLine,
    ParsedStatement,
    StatementError,
    clean_ref,
    clean_text,
    is_currency,
    raw_value,
)

NS_PREFIX = "urn:iso:std:iso:20022:tech:xsd:camt.053.001."
_DIGITS = "0123456789"
_BOOKED = ("BOOK", "Booked")
_NULL_REFS = ("NOTPROVIDED",)


# ---------------------------------------------------------------------------
# Byte-level guards
# ---------------------------------------------------------------------------

def strip_bom(content: bytes) -> bytes:
    return content[3:] if content.startswith(b"\xef\xbb\xbf") else content


def assert_safe_xml(content: bytes) -> None:
    """Refuse DTD / entity declarations and non UTF-8 documents before parsing."""
    if content.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in content:
        raise StatementError("ENCODING", "utf-16 or binary content")
    upper = content.upper()
    if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
        raise StatementError("UNSAFE_XML")
    try:
        content.decode("utf-8")
    except UnicodeDecodeError:
        raise StatementError("ENCODING", "not utf-8") from None
    head = content.lstrip()
    if head.startswith(b"<?xml"):
        end = head.find(b"?>")
        if end < 0:
            raise StatementError("MALFORMED_XML", "declaration")
        decl = head[:end].lower().replace(b'"', b"'").replace(b" ", b"")
        pos = decl.find(b"encoding=")
        if pos >= 0:
            value = decl[pos + 9:].strip(b"'").split(b"'", 1)[0]
            if value not in (b"utf-8", b"utf8"):
                raise StatementError("ENCODING", "declared encoding")


def namespace_version(namespace: str) -> Optional[str]:
    if not namespace.startswith(NS_PREFIX):
        return None
    version = namespace[len(NS_PREFIX):]
    if not 1 <= len(version) <= 3 or any(c not in _DIGITS for c in version):
        return None
    return version


def _parse_xml(content: bytes):
    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        huge_tree=False,
        dtd_validation=False,
        load_dtd=False,
        remove_comments=True,
        remove_pis=True,
    )
    try:
        return etree.fromstring(content, parser)
    except etree.XMLSyntaxError:
        raise StatementError("MALFORMED_XML") from None
    except (ValueError, etree.LxmlError):
        raise StatementError("MALFORMED_XML") from None


# ---------------------------------------------------------------------------
# Element helpers
# ---------------------------------------------------------------------------

class _Doc:
    def __init__(self, namespace: str) -> None:
        self.ns = {"c": namespace}

    def find(self, el, path: str):
        return el.find("/".join("c:" + p for p in path.split("/")), self.ns)

    def findall(self, el, path: str):
        return el.findall("/".join("c:" + p for p in path.split("/")), self.ns)

    def text(self, el, path: str) -> Optional[str]:
        node = self.find(el, path)
        if node is None or node.text is None:
            return None
        value = node.text.strip()
        return value or None


def parse_iso_date(value: Optional[str], code: str) -> date:
    """xs:date (optional timezone) or xs:dateTime -> calendar date as written."""
    if not value or len(value) < 10:
        raise StatementError(code, "date")
    head, tail = value[:10], value[10:]
    if (head[4] != "-" or head[7] != "-"
            or any(c not in _DIGITS for c in head[:4] + head[5:7] + head[8:10])):
        raise StatementError(code, "date")
    if tail and tail[0] not in "T+-Z":
        raise StatementError(code, "date")
    try:
        return date(int(head[:4]), int(head[5:7]), int(head[8:10]))
    except ValueError:
        raise StatementError(code, "date") from None


def _date_choice(doc: _Doc, el, path: str, code: str) -> Optional[date]:
    """``<X><Dt>`` or ``<X><DtTm>`` ; None when X is absent."""
    container = doc.find(el, path)
    if container is None:
        return None
    dt = doc.text(container, "Dt")
    if dt is None:
        dt = doc.text(container, "DtTm")
    return parse_iso_date(dt, code)


def parse_xs_amount(value: Optional[str], code: str) -> Decimal:
    """Non-negative xs:decimal without sign/exponent (ActiveOrHistoricCurrencyAndAmount)."""
    if not value or len(value) > 30:
        raise StatementError(code, "amount")
    dots = 0
    for ch in value:
        if ch == ".":
            dots += 1
        elif ch not in _DIGITS:
            raise StatementError(code, "amount")
    if dots > 1 or value in (".",):
        raise StatementError(code, "amount")
    try:
        return Decimal(value)
    except InvalidOperation:
        raise StatementError(code, "amount") from None


def _amount_ccy(doc: _Doc, el, code: str) -> Tuple[Decimal, str]:
    node = doc.find(el, "Amt")
    if node is None:
        raise StatementError(code, "Amt")
    amount = parse_xs_amount((node.text or "").strip(), code)
    currency = (node.get("Ccy") or "").strip()
    if not is_currency(currency):
        raise StatementError(code, "Ccy")
    return amount, currency


def _sign(doc: _Doc, el, amount: Decimal, code: str) -> Decimal:
    indicator = doc.text(el, "CdtDbtInd")
    if indicator == "CRDT":
        return amount
    if indicator == "DBIT":
        return -amount
    raise StatementError(code, "CdtDbtInd")


# ---------------------------------------------------------------------------
# Statement parts
# ---------------------------------------------------------------------------

def _account(doc: _Doc, stmt) -> Tuple[str, Optional[str]]:
    acct = doc.find(stmt, "Acct")
    if acct is None:
        raise StatementError("MALFORMED_ACCT", "missing")
    number = doc.text(acct, "Id/IBAN") or doc.text(acct, "Id/Othr/Id")
    number = "".join((number or "").split())
    if not number or len(number) > 34:
        raise StatementError("MALFORMED_ACCT", "id")
    currency = doc.text(acct, "Ccy")
    if currency is not None and not is_currency(currency):
        raise StatementError("MALFORMED_ACCT", "Ccy")
    return number, currency


def _balances(doc: _Doc, stmt) -> Dict[str, Tuple[Decimal, date, str]]:
    found: Dict[str, Tuple[Decimal, date, str]] = {}
    for bal in doc.findall(stmt, "Bal"):
        code = doc.text(bal, "Tp/CdOrPrtry/Cd")
        if code not in ("OPBD", "PRCD", "CLBD"):
            continue  # other / proprietary balance types are informative only
        if code in found:
            raise StatementError("MALFORMED_BAL", f"duplicate {code}")
        amount, currency = _amount_ccy(doc, bal, "MALFORMED_BAL")
        when = _date_choice(doc, bal, "Dt", "MALFORMED_BAL")
        if when is None:
            raise StatementError("MALFORMED_BAL", "date")
        found[code] = (_sign(doc, bal, amount, "MALFORMED_BAL"), when, currency)
    return found


def _status(doc: _Doc, ntry) -> str:
    sts = doc.find(ntry, "Sts")
    if sts is None:
        raise StatementError("MALFORMED_NTRY", "Sts")
    code = doc.text(sts, "Cd")  # 001.09+ : <Sts><Cd>BOOK</Cd></Sts>
    if code is None:
        code = (sts.text or "").strip()  # <= 001.08 : <Sts>BOOK</Sts>
    return code


def _transaction_code(doc: _Doc, ntry) -> Optional[str]:
    domain = doc.text(ntry, "BkTxCd/Domn/Cd")
    if domain:
        family = doc.text(ntry, "BkTxCd/Domn/Fmly/Cd") or ""
        sub = doc.text(ntry, "BkTxCd/Domn/Fmly/SubFmlyCd") or ""
        return clean_ref("/".join(p for p in (domain, family, sub) if p))
    return clean_ref(doc.text(ntry, "BkTxCd/Prtry/Cd"))


def _entry(doc: _Doc, ntry, currency: str, sequence: int) -> ParsedLine:
    amount, ccy = _amount_ccy(doc, ntry, "MALFORMED_NTRY")
    if ccy != currency:
        raise StatementError("CURRENCY_MISMATCH", "entry")
    signed = _sign(doc, ntry, amount, "MALFORMED_NTRY")
    reversal = (doc.text(ntry, "RvslInd") or "").lower()
    if reversal not in ("", "true", "false", "1", "0"):
        raise StatementError("MALFORMED_NTRY", "RvslInd")
    if reversal in ("true", "1"):
        signed = -signed
    booking_date = _date_choice(doc, ntry, "BookgDt", "MALFORMED_NTRY")
    value_date = _date_choice(doc, ntry, "ValDt", "MALFORMED_NTRY") or booking_date
    if value_date is None:
        raise StatementError("MALFORMED_NTRY", "date")

    txs = doc.findall(ntry, "NtryDtls/TxDtls")
    first = txs[0] if txs else None
    bank_ref = doc.text(ntry, "AcctSvcrRef")
    customer_ref: Optional[str] = None
    if first is not None:
        bank_ref = bank_ref or doc.text(first, "Refs/AcctSvcrRef")
        customer_ref = (clean_ref(doc.text(first, "Refs/EndToEndId"), null_tokens=_NULL_REFS)
                        or clean_ref(doc.text(first, "Refs/InstrId"), null_tokens=_NULL_REFS))

    texts: List[str] = []
    info = doc.text(ntry, "AddtlNtryInf")
    if info:
        texts.append(info)
    size = len(info or "")
    for tx in txs:
        if size > MAX_DESCRIPTION_LEN:
            break  # description is truncated anyway: stop collecting
        for node in doc.findall(tx, "RmtInf/Ustrd"):
            if node.text and node.text.strip():
                texts.append(node.text.strip())
                size += len(texts[-1]) + 1

    raw = {
        "status": raw_value(_status(doc, ntry)),
        "cdt_dbt": raw_value(doc.text(ntry, "CdtDbtInd")),
        "tx_count": str(len(txs)),
    }
    if reversal in ("true", "1"):
        raw["reversal"] = "true"
    ntry_ref = doc.text(ntry, "NtryRef")
    if ntry_ref:
        raw["ntry_ref"] = raw_value(ntry_ref)
    batch_count = doc.text(ntry, "NtryDtls/Btch/NbOfTxs")
    if batch_count:
        raw["batch_nb_of_txs"] = raw_value(batch_count)

    return ParsedLine(
        sequence=sequence,
        value_date=value_date,
        booking_date=booking_date,
        amount=signed,
        currency=ccy,
        bank_reference=clean_ref(bank_ref),
        customer_reference=customer_ref,
        description=clean_text(" ".join(texts), MAX_DESCRIPTION_LEN),
        transaction_code=_transaction_code(doc, ntry),
        raw=raw,
    )


def parse(content: bytes, max_lines: int) -> List[ParsedStatement]:
    content = strip_bom(content)
    assert_safe_xml(content)
    root = _parse_xml(content)
    qname = etree.QName(root)
    if qname.localname != "Document" or namespace_version(qname.namespace or "") is None:
        raise StatementError("UNKNOWN_FORMAT")
    doc = _Doc(qname.namespace)
    container = doc.find(root, "BkToCstmrStmt")
    if container is None:
        raise StatementError("UNKNOWN_FORMAT", "not BkToCstmrStmt")

    statements: List[ParsedStatement] = []
    entries_seen = 0
    for stmt in doc.findall(container, "Stmt"):
        stmt_id = clean_ref(doc.text(stmt, "Id"))
        if stmt_id is None:
            raise StatementError("MALFORMED_STMT", "Id")
        account, acct_ccy = _account(doc, stmt)
        balances = _balances(doc, stmt)
        opening = balances.get("OPBD") or balances.get("PRCD")
        closing = balances.get("CLBD")
        if opening is None or closing is None:
            raise StatementError("MALFORMED_BAL", "missing opening/closing")
        currency = acct_ccy or opening[2]
        if opening[2] != currency or closing[2] != currency:
            raise StatementError("MULTIPLE_CURRENCIES", "balance")

        lines: List[ParsedLine] = []
        for ntry in doc.findall(stmt, "Ntry"):
            entries_seen += 1
            if entries_seen > max_lines:
                raise StatementError("TOO_MANY_LINES")
            if _status(doc, ntry) not in _BOOKED:
                continue  # PDNG / INFO / FUTR ... are not booked movements
            lines.append(_entry(doc, ntry, currency, len(lines) + 1))

        statements.append(ParsedStatement(
            format=FORMAT_CAMT053,
            statement_id=stmt_id,
            account_number=account,
            currency=currency,
            opening_balance=opening[0],
            opening_date=opening[1],
            closing_balance=closing[0],
            closing_date=closing[1],
            lines=tuple(lines),
        ))
    if not statements:
        raise StatementError("EMPTY")
    return statements
