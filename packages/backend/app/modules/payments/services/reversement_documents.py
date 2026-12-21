"""Reversement documents (phase F3): transfer order (PDF) and statement
(PDF / XLSX), in the reader's language (es / fr / en).

- The transfer order carries the FULL destination account number: the bank
  needs it. Only treasury users get it, only once the batch is approved, and
  never towards a MOCK account in production.
- Every value inserted in HTML is escaped; every text cell of the workbook is
  neutralised against formula injection (OWASP CSV injection).
"""

from __future__ import annotations

import html
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
from typing import Any, Dict, List

from app.modules.payments.services.reversement_service import ReversementError

LABELS: Dict[str, Dict[str, str]] = {
    "es": {
        "order_title": "Orden de transferencia — reversión",
        "statement_title": "Estado de reversión",
        "reference": "Referencia", "period": "Periodo", "debtor": "Ordenante",
        "beneficiary": "Beneficiario", "bank": "Banco", "account": "Cuenta",
        "source_account": "Cuenta de cargo", "amount": "Importe", "lines": "Líneas",
        "status": "Estado", "approved_by": "Aprobado por", "prepared_by": "Preparado por",
        "transfer_reference": "Referencia de transferencia", "value_date": "Fecha valor",
        "payment": "Pago", "request": "Solicitud", "method": "Medio", "held_at": "Fecha",
        "type": "Tipo", "share": "Cuota", "reversal": "Anulación", "total": "Total",
        "to_choose": "A indicar por el Tesoro", "generated": "Generado el",
        "mock": "CUENTA FICTICIA — NO TRANSFERIR",
    },
    "fr": {
        "order_title": "Ordre de virement — reversement",
        "statement_title": "État de reversement",
        "reference": "Référence", "period": "Période", "debtor": "Donneur d'ordre",
        "beneficiary": "Bénéficiaire", "bank": "Banque", "account": "Compte",
        "source_account": "Compte à débiter", "amount": "Montant", "lines": "Lignes",
        "status": "Statut", "approved_by": "Approuvé par", "prepared_by": "Préparé par",
        "transfer_reference": "Référence du virement", "value_date": "Date de valeur",
        "payment": "Paiement", "request": "Demande", "method": "Moyen", "held_at": "Date",
        "type": "Type", "share": "Part", "reversal": "Contre-passation", "total": "Total",
        "to_choose": "À indiquer par le Trésor", "generated": "Généré le",
        "mock": "COMPTE FICTIF — NE PAS VIRER",
    },
    "en": {
        "order_title": "Transfer order — reversement",
        "statement_title": "Reversement statement",
        "reference": "Reference", "period": "Period", "debtor": "Ordering party",
        "beneficiary": "Beneficiary", "bank": "Bank", "account": "Account",
        "source_account": "Account to debit", "amount": "Amount", "lines": "Lines",
        "status": "Status", "approved_by": "Approved by", "prepared_by": "Prepared by",
        "transfer_reference": "Transfer reference", "value_date": "Value date",
        "payment": "Payment", "request": "Request", "method": "Method", "held_at": "Date",
        "type": "Type", "share": "Share", "reversal": "Reversal", "total": "Total",
        "to_choose": "To be set by the Treasury", "generated": "Generated on",
        "mock": "FICTITIOUS ACCOUNT — DO NOT TRANSFER",
    },
}

ORDER_STATUSES = ("approved", "executed", "confirmed")


def _l(lang: str) -> Dict[str, str]:
    return LABELS.get((lang or "es")[:2], LABELS["es"])


def _e(v: Any) -> str:
    if v is None:
        return "—"
    if isinstance(v, (date, datetime)):
        return v.isoformat()[:10]
    return html.escape(str(v))


def _amount(v: Any) -> str:
    n = float(v) if isinstance(v, Decimal) else float(v or 0)
    return f"{n:,.0f}".replace(",", " ") + " XAF"


def _pdf(body: str) -> bytes:
    from xhtml2pdf import pisa

    from app.core.pdf_safety import safe_link_callback

    doc = f"""<html><head><meta charset="utf-8"><style>
        @page {{ size: A4; margin: 18mm; }}
        body {{ font-family: Helvetica; font-size: 10pt; color: #111827; }}
        h1 {{ font-size: 15pt; margin: 0 0 8px 0; }}
        table {{ width: 100%; border-collapse: collapse; }}
        td, th {{ border: 0.5px solid #9ca3af; padding: 4px; vertical-align: top; }}
        th {{ background: #e5e7eb; text-align: left; }}
        .num {{ text-align: right; }}
        .warn {{ color: #b91c1c; font-weight: bold; font-size: 12pt; }}
        .muted {{ color: #4b5563; font-size: 8pt; }}
    </style></head><body>{body}</body></html>"""
    buf = BytesIO()
    result = pisa.CreatePDF(doc, dest=buf, encoding="utf-8", link_callback=safe_link_callback)
    if result.err:
        raise ReversementError("DOCUMENT_GENERATION_FAILED")
    return buf.getvalue()


async def _load(conn, batch_id) -> Dict[str, Any]:
    row = await conn.fetchrow("""
        SELECT b.*, COALESCE(e.name, b.beneficiary_entity_code) AS beneficiary_name,
               COALESCE(d.name, b.debtor_entity_code) AS debtor_name,
               da.bank_code AS dest_bank, da.account_number AS dest_number, da.iban AS dest_iban,
               da.is_mock AS dest_mock, da.label AS dest_label,
               sa.bank_code AS src_bank, sa.account_number AS src_number,
               cu.full_name AS created_by_name, su.full_name AS submitted_by_name,
               au.full_name AS approved_by_name
        FROM reversement_batches b
        LEFT JOIN entities e ON e.code = b.beneficiary_entity_code
        LEFT JOIN entities d ON d.code = b.debtor_entity_code
        LEFT JOIN entity_bank_accounts da ON da.id = b.destination_account_id
        LEFT JOIN entity_bank_accounts sa ON sa.id = b.source_account_id
        LEFT JOIN users cu ON cu.id = b.created_by
        LEFT JOIN users su ON su.id = b.submitted_by
        LEFT JOIN users au ON au.id = b.approved_by
        WHERE b.id = $1
    """, batch_id)
    if not row:
        raise LookupError("REVERSEMENT_NOT_FOUND")
    return dict(row)


async def _lines(conn, batch_id) -> List[Dict[str, Any]]:
    rows = await conn.fetch("""
        SELECT l.line_type, l.amount, l.held_at, sp.payment_reference,
               sp.payment_method::text AS payment_method, sr.reference AS request_reference
        FROM reversement_lines l
        JOIN service_payments sp ON sp.id = l.payment_id
        LEFT JOIN service_requests sr ON sr.id = sp.service_request_id
        WHERE l.batch_id = $1 AND l.line_status = 'active'
        ORDER BY l.line_type, l.held_at, sp.payment_reference
    """, batch_id)
    return [dict(r) for r in rows]


async def transfer_order_pdf(conn, batch_id, lang: str, *, production: bool) -> bytes:
    b = await _load(conn, batch_id)
    if b["status"] not in ORDER_STATUSES:
        raise ReversementError("INVALID_STATUS")
    if b["dest_mock"] and production:
        raise ReversementError("MOCK_ACCOUNT_IN_PRODUCTION")
    t = _l(lang)
    src = (f"{_e(b['src_bank'])} — {_e(b['src_number'])}" if b["src_number"] else _e(t["to_choose"]))
    warn = f'<p class="warn">{_e(t["mock"])}</p>' if b["dest_mock"] else ""
    body = f"""
    <h1>{_e(t['order_title'])}</h1>{warn}
    <table>
      <tr><th>{_e(t['reference'])}</th><td>{_e(b['reference'])}</td></tr>
      <tr><th>{_e(t['period'])}</th><td>{_e(b['period_start'])} → {_e(b['period_end'])}</td></tr>
      <tr><th>{_e(t['debtor'])}</th><td>{_e(b['debtor_name'])}</td></tr>
      <tr><th>{_e(t['source_account'])}</th><td>{src}</td></tr>
      <tr><th>{_e(t['beneficiary'])}</th><td>{_e(b['beneficiary_name'])}</td></tr>
      <tr><th>{_e(t['bank'])}</th><td>{_e(b['dest_bank'])}</td></tr>
      <tr><th>{_e(t['account'])}</th><td>{_e(b['dest_number'])}{' / ' + _e(b['dest_iban']) if b['dest_iban'] else ''}</td></tr>
      <tr><th>{_e(t['amount'])}</th><td><b>{_e(_amount(b['total_amount']))}</b></td></tr>
      <tr><th>{_e(t['lines'])}</th><td>{_e(b['lines_count'])}</td></tr>
      <tr><th>{_e(t['prepared_by'])}</th><td>{_e(b['submitted_by_name'] or b['created_by_name'])}</td></tr>
      <tr><th>{_e(t['approved_by'])}</th><td>{_e(b['approved_by_name'])} — {_e(b['approved_at'])}</td></tr>
    </table>
    <p class="muted">{_e(t['generated'])} {_e(datetime.now().isoformat()[:16])}</p>
    """
    return _pdf(body)


async def statement(conn, batch_id, lang: str, fmt: str) -> bytes:
    b = await _load(conn, batch_id)
    lines = await _lines(conn, batch_id)
    t = _l(lang)
    if fmt == "xlsx":
        return _statement_xlsx(b, lines, t)
    rows = "".join(
        f"<tr><td>{_e(r['held_at'])}</td><td>{_e(r['payment_reference'])}</td>"
        f"<td>{_e(r['request_reference'])}</td><td>{_e(r['payment_method'])}</td>"
        f"<td>{_e(t[r['line_type']])}</td><td class='num'>{_e(_amount(r['amount']))}</td></tr>"
        for r in lines
    )
    body = f"""
    <h1>{_e(t['statement_title'])} {_e(b['reference'])}</h1>
    <p>{_e(t['debtor'])}: {_e(b['debtor_name'])} — {_e(t['beneficiary'])}: {_e(b['beneficiary_name'])}<br>
       {_e(t['period'])}: {_e(b['period_start'])} → {_e(b['period_end'])} — {_e(t['status'])}: {_e(b['status'])}<br>
       {_e(t['transfer_reference'])}: {_e(b['transfer_reference'])} — {_e(t['value_date'])}: {_e(b['value_date'])}</p>
    <table>
      <tr><th>{_e(t['held_at'])}</th><th>{_e(t['payment'])}</th><th>{_e(t['request'])}</th>
          <th>{_e(t['method'])}</th><th>{_e(t['type'])}</th><th>{_e(t['amount'])}</th></tr>
      {rows}
      <tr><th colspan="5">{_e(t['total'])}</th><th class="num">{_e(_amount(b['total_amount']))}</th></tr>
    </table>
    """
    return _pdf(body)


def _statement_xlsx(b: Dict[str, Any], lines: List[Dict[str, Any]], t: Dict[str, str]) -> bytes:
    from openpyxl import Workbook

    from app.modules.service_requests.services.treasury_export_service import neutralize_formula

    def txt(v: Any) -> str:
        if v is None:
            return ""
        if isinstance(v, (date, datetime)):
            return v.isoformat()[:10]
        return neutralize_formula(str(v))

    wb = Workbook()
    ws = wb.active
    ws.title = "reversement"
    ws.append([txt(t["reference"]), txt(b["reference"])])
    ws.append([txt(t["debtor"]), txt(b["debtor_name"])])
    ws.append([txt(t["beneficiary"]), txt(b["beneficiary_name"])])
    ws.append([txt(t["period"]), f"{txt(b['period_start'])} → {txt(b['period_end'])}"])
    ws.append([txt(t["status"]), txt(b["status"])])
    ws.append([txt(t["transfer_reference"]), txt(b["transfer_reference"])])
    ws.append([])
    ws.append([txt(t[k]) for k in ("held_at", "payment", "request", "method", "type", "amount")])
    for r in lines:
        ws.append([txt(r["held_at"]), txt(r["payment_reference"]), txt(r["request_reference"]),
                   txt(r["payment_method"]), txt(t[r["line_type"]]), float(r["amount"])])
    ws.append([txt(t["total"]), "", "", "", "", float(b["total_amount"])])
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
