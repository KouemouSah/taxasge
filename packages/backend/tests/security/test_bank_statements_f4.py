"""
Phase F4 — bank statement readers (MT940 / camt.053), pure Python.

All fixtures are synthetic, hand-built from the public standards (SWIFT MT940,
ISO 20022 camt.053.001.xx). No real bank data, no real account numbers.

Guarantees:
  - MT940: multi-statement files, SWIFT envelope or bare, multi-line :86:,
    RC/RD reversal sign, MMDD entry date across the year boundary, comma or
    point decimal, funds code check;
  - camt.053: any 001.xx version by namespace, BOOK only (PDNG/INFO ignored),
    batch entry = one line, reversal flips the sign, PRCD fallback, DtTm;
  - balance control (opening + lines == closing) and currency control;
  - hardened XML (DOCTYPE / ENTITY / XXE refused before parsing);
  - hostile input never raises anything but StatementError with a stable code.
"""

import random
from datetime import date
from decimal import Decimal

import pytest

from app.modules.payments.services.statements import (
    ParsedLine,
    ParsedStatement,
    StatementError,
    detect_format,
    parse_statement,
)


def _err(content, **kw) -> str:
    with pytest.raises(StatementError) as exc:
        parse_statement(content, **kw)
    assert isinstance(exc.value, ValueError)
    return str(exc.value)


# ---------------------------------------------------------------------------
# MT940 fixtures
# ---------------------------------------------------------------------------

ACC = "GQ70TEST0000000000000001"

MT940_MULTI = (
    "{1:F01TESTGQGQAXXX0000000000}{2:O9401200261231TESTGQGQAXXX00000000002612311200N}{4:\r\n"
    ":20:STMT-0001\r\n"
    f":25:{ACC}\r\n"
    ":28C:00001/001\r\n"
    ":60F:C261231XAF1000000,00\r\n"
    ":61:2612310101C250000,00NTRFREF-CUST-1//BANKREF-1\r\n"
    "SUPPL DETAILS\r\n"
    ":86:DEPOSITO EFECTIVO\r\n"
    "RECAUDACION OFICINA 12\r\n"
    "SOBRE 4471\r\n"
    ":61:261231D50000,NMSCNONREF//BR-2\r\n"
    ":86:COMISION\r\n"
    ":61:261231RD10000,00NTRFNONREF//BR-3\r\n"
    ":61:261231RC5000,00NTRFC-4\r\n"
    ":62F:C261231XAF1205000,00\r\n"
    ":64:C261231XAF1205000,00\r\n"
    "-}{5:{CHK:000000000000}}\r\n"
    ":20:STMT-0002\r\n"
    f":25:{ACC}\r\n"
    ":28C:2/1\r\n"
    ":60F:C270101XAF1205000.00\r\n"
    ":61:2701011231CF7500.NTRFDEP-77//BR-5\r\n"
    ":86:DEPOSITO\r\n"
    ":61:2701011231D12500.NCHGNONREF\r\n"
    ":62F:C270101XAF1200000.\r\n"
    ":65:C270102XAF1200000,\r\n"
    ":86:INFORMACION DEL EXTRACTO\r\n"
).encode("utf-8")


def _mt(lines_61, opening="C261201XAF1000,", closing="C261201XAF1000,", extra=""):
    return (
        ":20:REF1\n"
        f":25:{ACC}\n"
        ":28C:1\n"
        f":60F:{opening}\n"
        + "".join(lines_61)
        + f":62F:{closing}\n"
        + extra
    ).encode("utf-8")


class TestMT940:
    def test_detect(self):
        assert detect_format(MT940_MULTI) == "mt940"
        assert detect_format(b"\xef\xbb\xbf\r\n:20:X\n") == "mt940"

    def test_multi_statement_envelope_and_bare(self):
        s1, s2 = parse_statement(MT940_MULTI)
        assert isinstance(s1, ParsedStatement)
        assert s1.format == "mt940"
        assert s1.statement_id == "STMT-0001/00001/001"
        assert s1.account_number == ACC
        assert s1.currency == "XAF"
        assert s1.opening_balance == Decimal("1000000")
        assert s1.opening_date == date(2026, 12, 31)
        assert s1.closing_balance == Decimal("1205000")
        assert [ln.sequence for ln in s1.lines] == [1, 2, 3, 4]
        assert s2.statement_id == "STMT-0002/2/1"
        assert s2.opening_balance == Decimal("1205000.00")
        assert s2.closing_balance == Decimal("1200000")
        assert len(s2.lines) == 2

    def test_line_fields_and_multiline_86(self):
        first = parse_statement(MT940_MULTI)[0].lines[0]
        assert isinstance(first, ParsedLine)
        assert first.amount == Decimal("250000.00")
        assert first.currency == "XAF"
        assert first.customer_reference == "REF-CUST-1"
        assert first.bank_reference == "BANKREF-1"
        assert first.transaction_code == "NTRF"
        assert first.description == "DEPOSITO EFECTIVO RECAUDACION OFICINA 12 SOBRE 4471"
        assert first.raw["supplementary"] == "SUPPL DETAILS"
        assert first.raw["mark"] == "C"

    def test_nonref_and_debit(self):
        line = parse_statement(MT940_MULTI)[0].lines[1]
        assert line.amount == Decimal("-50000")
        assert line.customer_reference is None
        assert line.bank_reference == "BR-2"
        assert line.transaction_code == "NMSC"
        assert line.booking_date is None

    def test_reversal_signs(self):
        lines = parse_statement(MT940_MULTI)[0].lines
        rd, rc = lines[2], lines[3]
        assert rd.raw["mark"] == "RD" and rd.amount == Decimal("10000.00")  # reversal of debit = credit
        assert rc.raw["mark"] == "RC" and rc.amount == Decimal("-5000.00")  # reversal of credit = debit
        assert rc.customer_reference == "C-4" and rc.bank_reference is None
        assert rd.description == "" and rc.description == ""

    def test_entry_date_year_crossing(self):
        s1, s2 = parse_statement(MT940_MULTI)
        assert s1.lines[0].value_date == date(2026, 12, 31)
        assert s1.lines[0].booking_date == date(2027, 1, 1)
        assert s2.lines[0].value_date == date(2027, 1, 1)
        assert s2.lines[0].booking_date == date(2026, 12, 31)

    def test_point_decimal_and_funds_code(self):
        line = parse_statement(MT940_MULTI)[1].lines[0]
        assert line.amount == Decimal("7500")
        assert line.customer_reference == "DEP-77"

    def test_iso_8859_1_fallback(self):
        utf8 = _mt([":61:261201C5,NTRFX\n", ":86:Recaudaci\u00f3n\n"], closing="C261201XAF1005,")
        latin = utf8.replace(b"\xc3\xb3", b"\xf3")  # same text, ISO-8859-1 encoded
        assert parse_statement(utf8)[0].lines[0].description == "Recaudaci\u00f3n"
        assert parse_statement(latin)[0].lines[0].description == "Recaudaci\u00f3n"

    def test_control_chars_removed_and_truncation(self):
        long86 = ":86:" + "\n".join(["A\x07B" + "x" * 60] * 30) + "\n"
        stmt = parse_statement(_mt([":61:261201C5,NTRFX\n", long86], closing="C261201XAF1005,"))[0]
        desc = stmt.lines[0].description
        assert "\x07" not in desc and len(desc) == 1000

    def test_debit_opening_balance(self):
        stmt = parse_statement(_mt([":61:261201C1500,NTRFX\n"],
                                   opening="D261201XAF1000,", closing="C261201XAF500,"))[0]
        assert stmt.opening_balance == Decimal("-1000")
        assert stmt.closing_balance == Decimal("500")

    def test_balance_mismatch(self):
        assert _err(_mt([":61:261201C5,NTRFX\n"], closing="C261201XAF1006,")) == "BALANCE_MISMATCH"

    def test_multiple_currencies(self):
        assert _err(_mt([], closing="C261201EUR1000,")) == "MULTIPLE_CURRENCIES"

    def test_funds_code_mismatch(self):
        assert _err(_mt([":61:261201CR5,NTRFX\n"], closing="C261201XAF1005,")) == "CURRENCY_MISMATCH"

    @pytest.mark.parametrize("line61,code", [
        (":61:261301C5,NTRFX\n", "MALFORMED_61"),      # month 13
        (":61:2612010230C5,NTRFX\n", "MALFORMED_61"),  # 30 Feb entry date
        (":61:261201X5,NTRFX\n", "MALFORMED_61"),      # bad mark
        (":61:261201C5,5,5NTRFX\n", "MALFORMED_61"),   # two separators
        (":61:261201C5,QTRFX\n", "MALFORMED_61"),      # bad type code
        (":61:261201C,NTRFX\n", "MALFORMED_61"),       # no digits
    ])
    def test_malformed_61(self, line61, code):
        assert _err(_mt([line61])) == code

    def test_structure_errors(self):
        assert _err(b":25:X\n:20:A\n") == "UNKNOWN_FORMAT"  # bare file must start with :20:
        assert _err(b"{1:F01X}{4:\n:25:X\n:20:A\n") == "MALFORMED_20"
        assert _err(_mt([]).replace(b":28C:1\n", b"")) == "MALFORMED_STRUCTURE"
        assert _err(_mt([]).replace(b":62F:C261201XAF1000,\n", b"")) == "MALFORMED_62"
        assert _err(_mt([], extra=":99:X\n")) == "MALFORMED_STRUCTURE"
        assert _err(_mt([":61:261201C5,NTRFX\n", ":86:A\n", ":86:B\n"])) == "MALFORMED_86"
        assert _err(_mt([]).replace(b":60F:C261201", b":60F:X261201")) == "MALFORMED_60"
        assert _err(_mt([]).replace(b":28C:1", b":28C:1/2/3")) == "MALFORMED_28C"
        assert _err(b":20:" + b"R" * 17 + b"\n") == "MALFORMED_20"

    def test_envelope_only_is_empty(self):
        assert _err(b"{1:F01TESTGQGQAXXX0000000000}{2:O940}{4:\r\n-}") == "EMPTY"

    def test_max_lines(self):
        lines = [":61:261201C1,NTRFX\n"] * 6
        content = _mt(lines, closing="C261201XAF1006,")
        assert len(parse_statement(content, max_lines=6)[0].lines) == 6
        assert _err(content, max_lines=5) == "TOO_MANY_LINES"

    def test_utf16_refused(self):
        assert _err(":20:A\n".encode("utf-16")) == "ENCODING"


# ---------------------------------------------------------------------------
# camt.053 fixtures
# ---------------------------------------------------------------------------

def _bal(code, amount, ind="CRDT", ccy="XAF", dt="<Dt>2026-12-01</Dt>"):
    return (f"<Bal><Tp><CdOrPrtry><Cd>{code}</Cd></CdOrPrtry></Tp>"
            f'<Amt Ccy="{ccy}">{amount}</Amt><CdtDbtInd>{ind}</CdtDbtInd><Dt>{dt}</Dt></Bal>')


def _ntry(amount, ind="CRDT", sts="<Sts>BOOK</Sts>", ccy="XAF", extra="", details="",
          ref="BR-1", val="<ValDt><Dt>2026-12-01</Dt></ValDt>"):
    return (f'<Ntry><Amt Ccy="{ccy}">{amount}</Amt><CdtDbtInd>{ind}</CdtDbtInd>{extra}{sts}'
            f"<BookgDt><Dt>2026-12-01</Dt></BookgDt>{val}"
            f"<AcctSvcrRef>{ref}</AcctSvcrRef>"
            "<BkTxCd><Domn><Cd>PMNT</Cd><Fmly><Cd>RCDT</Cd><SubFmlyCd>ESCT</SubFmlyCd></Fmly></Domn></BkTxCd>"
            f"{details}</Ntry>")


def _camt(entries, version="02", opening=None, closing=None, acct=None, stmts=1, decl=True):
    opening = opening if opening is not None else _bal("OPBD", "1000")
    closing = closing if closing is not None else _bal("CLBD", "1000")
    acct = acct if acct is not None else f"<Acct><Id><IBAN>{ACC[:4]} {ACC[4:]}</IBAN></Id><Ccy>XAF</Ccy></Acct>"
    body = "".join(
        f"<Stmt><Id>CAMT-STMT-{i}</Id><CreDtTm>2026-12-01T18:00:00</CreDtTm>{acct}{opening}{closing}"
        + "".join(entries) + "</Stmt>"
        for i in range(1, stmts + 1)
    )
    head = '<?xml version="1.0" encoding="UTF-8"?>\n' if decl else ""
    return (head + f'<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.{version}">'
            "<BkToCstmrStmt><GrpHdr><MsgId>MSG-1</MsgId><CreDtTm>2026-12-01T18:00:00</CreDtTm></GrpHdr>"
            f"{body}</BkToCstmrStmt></Document>").encode("utf-8")


BATCH_DETAILS = (
    "<NtryDtls><Btch><NbOfTxs>3</NbOfTxs></Btch>"
    "<TxDtls><Refs><InstrId>INS-1</InstrId><EndToEndId>NOTPROVIDED</EndToEndId></Refs>"
    "<RmtInf><Ustrd>PAGO 1</Ustrd></RmtInf></TxDtls>"
    "<TxDtls><Refs><EndToEndId>E2E-2</EndToEndId></Refs><RmtInf><Ustrd>PAGO 2</Ustrd></RmtInf></TxDtls>"
    "<TxDtls><Refs><EndToEndId>E2E-3</EndToEndId></Refs></TxDtls>"
    "</NtryDtls>"
)


class TestCamt053:
    def test_v02_full(self):
        content = _camt([
            _ntry("500", extra="", details=BATCH_DETAILS, ref="BR-BATCH")
            .replace("<AcctSvcrRef>", "<AddtlNtryInf>LOTE DEPOSITOS</AddtlNtryInf><AcctSvcrRef>"),
            _ntry("999", sts="<Sts>PDNG</Sts>", ref="BR-PEND"),
            _ntry("999", sts="<Sts>INFO</Sts>", ref="BR-INFO"),
            _ntry("200", ind="DBIT", ref="BR-DEB"),
            _ntry("50", ind="CRDT", extra="<RvslInd>true</RvslInd>", ref="BR-REV"),
        ], closing=_bal("CLBD", "1250"))
        assert detect_format(content) == "camt053"
        (stmt,) = parse_statement(content)
        assert stmt.format == "camt053"
        assert stmt.statement_id == "CAMT-STMT-1"
        assert stmt.account_number == ACC
        assert stmt.currency == "XAF"
        assert (stmt.opening_balance, stmt.closing_balance) == (Decimal("1000"), Decimal("1250"))
        assert [ln.bank_reference for ln in stmt.lines] == ["BR-BATCH", "BR-DEB", "BR-REV"]
        assert [ln.sequence for ln in stmt.lines] == [1, 2, 3]
        batch, debit, rev = stmt.lines
        assert batch.amount == Decimal("500")
        assert batch.customer_reference == "INS-1"  # EndToEndId NOTPROVIDED -> InstrId
        assert batch.raw["tx_count"] == "3" and batch.raw["batch_nb_of_txs"] == "3"
        assert batch.description == "LOTE DEPOSITOS PAGO 1 PAGO 2"
        assert batch.transaction_code == "PMNT/RCDT/ESCT"
        assert batch.value_date == date(2026, 12, 1) and batch.booking_date == date(2026, 12, 1)
        assert debit.amount == Decimal("-200") and debit.customer_reference is None
        assert rev.amount == Decimal("-50") and rev.raw["reversal"] == "true"

    def test_v08_prcd_othr_dttm(self):
        content = _camt(
            [_ntry("10.50", val="<ValDt><DtTm>2026-12-02T09:30:00+01:00</DtTm></ValDt>",
                   details="<NtryDtls><TxDtls><Refs><EndToEndId>E2E-9</EndToEndId></Refs></TxDtls></NtryDtls>")
             .replace("<BkTxCd><Domn><Cd>PMNT</Cd><Fmly><Cd>RCDT</Cd><SubFmlyCd>ESCT</SubFmlyCd></Fmly></Domn></BkTxCd>",
                      "<BkTxCd><Prtry><Cd>DEP01</Cd></Prtry></BkTxCd>")],
            version="08",
            opening=_bal("PRCD", "100.00", ind="DBIT", dt="<DtTm>2026-11-30T23:59:59Z</DtTm>"),
            closing=_bal("CLBD", "89.50", ind="DBIT"),
            acct="<Acct><Id><Othr><Id>0001 2345 6789</Id></Othr></Id></Acct>",
        )
        (stmt,) = parse_statement(content)
        assert stmt.account_number == "000123456789"
        assert stmt.opening_balance == Decimal("-100.00")
        assert stmt.opening_date == date(2026, 11, 30)
        assert stmt.closing_balance == Decimal("-89.50")
        line = stmt.lines[0]
        assert line.value_date == date(2026, 12, 2)
        assert line.customer_reference == "E2E-9"
        assert line.transaction_code == "DEP01"

    def test_later_version_status_code_and_multi_stmt(self):
        content = _camt([_ntry("5", sts="<Sts><Cd>BOOK</Cd></Sts>")], version="13",
                        closing=_bal("CLBD", "1005"), stmts=2, decl=False)
        stmts = parse_statement(content)
        assert [s.statement_id for s in stmts] == ["CAMT-STMT-1", "CAMT-STMT-2"]
        assert all(len(s.lines) == 1 for s in stmts)

    def test_bom_tolerated(self):
        assert len(parse_statement(b"\xef\xbb\xbf" + _camt([]))) == 1

    def test_balance_mismatch(self):
        assert _err(_camt([_ntry("5")])) == "BALANCE_MISMATCH"

    def test_currency_mismatch_line(self):
        assert _err(_camt([_ntry("5", ccy="EUR")], closing=_bal("CLBD", "1005"))) == "CURRENCY_MISMATCH"

    def test_multiple_currencies_balances(self):
        assert _err(_camt([], closing=_bal("CLBD", "1000", ccy="EUR"))) == "MULTIPLE_CURRENCIES"

    def test_missing_closing(self):
        assert _err(_camt([], closing="")) == "MALFORMED_BAL"

    @pytest.mark.parametrize("payload", [
        b'<?xml version="1.0"?><!DOCTYPE d [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
        b'<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02">&x;</Document>',
        b'<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;">]><lolz>&lol2;</lolz>',
        b'<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02"><!entity x "y"></Document>',
    ])
    def test_xxe_and_billion_laughs_refused(self, payload):
        assert _err(payload) == "UNSAFE_XML"

    def test_non_utf8_declared_encoding_refused(self):
        content = _camt([]).replace(b'encoding="UTF-8"', b'encoding="UTF-7"')
        assert _err(content) == "ENCODING"

    def test_truncated_xml(self):
        content = _camt([_ntry("5")], closing=_bal("CLBD", "1005"))
        assert _err(content[: len(content) // 2]) == "MALFORMED_XML"

    def test_other_xml_is_unknown(self):
        assert _err(b"<html><body>x</body></html>") == "UNKNOWN_FORMAT"
        other = b'<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.054.001.02"><x>camt.053.001.02</x></Document>'
        assert _err(other) == "UNKNOWN_FORMAT"
        assert _err(_camt([]).replace(b"camt.053.001.02", b"camt.053.001.xx")) == "UNKNOWN_FORMAT"

    @pytest.mark.parametrize("amount", ["-5", "1e3", "NaN", "5,0", "", "1.2.3"])
    def test_bad_amount(self, amount):
        assert _err(_camt([_ntry(amount)])) == "MALFORMED_NTRY"

    def test_missing_status_and_account(self):
        assert _err(_camt([_ntry("5", sts="")])) == "MALFORMED_NTRY"
        assert _err(_camt([], acct="<Acct><Id/></Acct>")) == "MALFORMED_ACCT"

    def test_max_lines_counts_every_entry(self):
        entries = [_ntry("1")] * 3 + [_ntry("1", sts="<Sts>PDNG</Sts>")]
        content = _camt(entries, closing=_bal("CLBD", "1003"))
        assert len(parse_statement(content, max_lines=4)[0].lines) == 3
        assert _err(content, max_lines=3) == "TOO_MANY_LINES"


# ---------------------------------------------------------------------------
# Generic negative cases & light fuzzing
# ---------------------------------------------------------------------------

class TestHostileInput:
    @pytest.mark.parametrize("content", [b"", b"   \r\n\t", b"\xef\xbb\xbf"])
    def test_empty(self, content):
        assert _err(content) == "EMPTY"

    @pytest.mark.parametrize("content", [b"hello", b"%PDF-1.7", b"PK\x03\x04", b"date;amount\n"])
    def test_unknown(self, content):
        assert _err(content) == "UNKNOWN_FORMAT"

    def test_invalid_arguments(self):
        assert _err("text") == "INVALID_ARGUMENT"
        assert _err(MT940_MULTI, max_lines=0) == "INVALID_ARGUMENT"

    def test_fuzz_random_bytes(self):
        rng = random.Random(0)
        prefixes = [b"", b":20:", b"{1:", b"<", b'<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02">']
        for _ in range(400):
            blob = rng.choice(prefixes) + bytes(rng.randrange(256) for _ in range(rng.randrange(0, 200)))
            try:
                parse_statement(blob)
            except StatementError as exc:
                assert str(exc) != "PARSER_ERROR", blob

    def test_fuzz_mutations_of_valid_files(self):
        rng = random.Random(0)
        seeds = [MT940_MULTI, _camt([_ntry("5", details=BATCH_DETAILS)], closing=_bal("CLBD", "1005"))]
        for _ in range(400):
            data = bytearray(rng.choice(seeds))
            for _ in range(rng.randrange(1, 6)):
                op = rng.randrange(3)
                pos = rng.randrange(len(data))
                if op == 0:
                    data[pos] = rng.randrange(256)
                elif op == 1:
                    del data[pos:pos + rng.randrange(1, 20)]
                else:
                    data[pos:pos] = bytes(rng.randrange(32, 127) for _ in range(rng.randrange(1, 10)))
            try:
                result = parse_statement(bytes(data))
            except StatementError as exc:
                assert str(exc) != "PARSER_ERROR", bytes(data)
            else:
                for stmt in result:  # any accepted mutation still satisfies the balance control
                    assert stmt.opening_balance + sum(ln.amount for ln in stmt.lines) == stmt.closing_balance

    def test_deep_nesting_is_controlled(self):
        depth = 5000
        content = (b'<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02">'
                   + b"<a>" * depth + b"</a>" * depth + b"</Document>")
        assert _err(content) in ("MALFORMED_XML", "UNKNOWN_FORMAT")

    def test_long_line_is_linear(self):
        content = b":20:A\n:25:" + b"1" * 2_000_000 + b"\n"
        assert _err(content) == "MALFORMED_25"
