"""Phase F4 — internal deposit slip (PDF) handed to the bank with the cash.

Lists the booked sessions of the deposit and the destination account
(full number: the carrier needs it at the bank counter; MOCK accounts are
flagged, and refused in production by the service). Every value is escaped.
"""

from __future__ import annotations

import html
from io import BytesIO
from typing import Any

from app.modules.payments.services.deposit_service import DepositError

LABELS = {
    "es": {"title": "Bordereau de depósito en banco", "reference": "Referencia", "entity": "Entidad",
           "bank": "Banco", "account": "Cuenta", "amount": "Importe a depositar", "carrier": "Portador",
           "prepared": "Preparado por", "sessions": "Cajas contadas", "session": "Caja",
           "date": "Fecha", "agent": "Agente", "mock": "CUENTA FICTICIA — NO DEPOSITAR",
           "sign": "Firma del portador / sello del banco", "total": "Total"},
    "fr": {"title": "Bordereau de dépôt en banque", "reference": "Référence", "entity": "Entité",
           "bank": "Banque", "account": "Compte", "amount": "Montant à déposer", "carrier": "Porteur",
           "prepared": "Préparé par", "sessions": "Caisses comptées", "session": "Caisse",
           "date": "Date", "agent": "Agent", "mock": "COMPTE FICTIF — NE PAS DÉPOSER",
           "sign": "Signature du porteur / cachet de la banque", "total": "Total"},
    "en": {"title": "Bank deposit slip", "reference": "Reference", "entity": "Entity",
           "bank": "Bank", "account": "Account", "amount": "Amount to deposit", "carrier": "Carrier",
           "prepared": "Prepared by", "sessions": "Counted sessions", "session": "Session",
           "date": "Date", "agent": "Agent", "mock": "FICTITIOUS ACCOUNT — DO NOT DEPOSIT",
           "sign": "Carrier signature / bank stamp", "total": "Total"},
}


def _e(v: Any) -> str:
    return html.escape("" if v is None else str(v))


def _amount(v: Any) -> str:
    return f"{float(v or 0):,.0f}".replace(",", " ") + " XAF"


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
    </style></head><body>{body}</body></html>"""
    buf = BytesIO()
    result = pisa.CreatePDF(doc, dest=buf, encoding="utf-8", link_callback=safe_link_callback)
    if result.err:
        raise DepositError("DOCUMENT_GENERATION_FAILED")
    return buf.getvalue()


async def deposit_slip_pdf(conn, deposit_id, lang: str, *, production: bool) -> bytes:
    t = LABELS.get(lang, LABELS["es"])
    d = await conn.fetchrow("""
        SELECT d.*, COALESCE(e.name, d.entity_code) AS entity_name, a.bank_code,
               a.account_number, a.label AS account_label, a.is_mock,
               pu.full_name AS prepared_by_name, cu.full_name AS carried_by_name
        FROM bank_deposits d
        LEFT JOIN entities e ON e.code = d.entity_code
        LEFT JOIN entity_bank_accounts a ON a.id = d.destination_account_id
        LEFT JOIN users pu ON pu.id = d.prepared_by
        LEFT JOIN users cu ON cu.id = d.carried_by
        WHERE d.id = $1
    """, deposit_id)
    if not d:
        raise LookupError("DEPOSIT_NOT_FOUND")
    if d["status"] == "cancelled":
        raise DepositError("INVALID_STATUS")
    if d["is_mock"] and production:
        raise DepositError("MOCK_ACCOUNT_IN_PRODUCTION")
    sessions = await conn.fetch("""
        SELECT cs.session_number, cs.business_date, bds.amount, u.full_name AS agent_name
        FROM bank_deposit_sessions bds
        JOIN cash_sessions cs ON cs.id = bds.session_id
        LEFT JOIN users u ON u.id = cs.agent_id
        WHERE bds.deposit_id = $1 AND bds.line_status = 'active'
        ORDER BY cs.business_date, cs.session_number
    """, deposit_id)
    rows = "".join(
        f"<tr><td>{_e(s['session_number'])}</td><td>{_e(s['business_date'])}</td>"
        f"<td>{_e(s['agent_name'])}</td><td class='num'>{_amount(s['amount'])}</td></tr>"
        for s in sessions)
    mock = f"<p class='warn'>{_e(t['mock'])}</p>" if d["is_mock"] else ""
    body = f"""
        <h1>{_e(t['title'])}</h1>{mock}
        <table>
          <tr><th>{_e(t['reference'])}</th><td>{_e(d['reference'])}</td></tr>
          <tr><th>{_e(t['entity'])}</th><td>{_e(d['entity_name'])}</td></tr>
          <tr><th>{_e(t['bank'])}</th><td>{_e(d['bank_code'])}</td></tr>
          <tr><th>{_e(t['account'])}</th><td>{_e(d['account_number'])} {_e(d['account_label'])}</td></tr>
          <tr><th>{_e(t['amount'])}</th><td><strong>{_amount(d['expected_amount'])}</strong></td></tr>
          <tr><th>{_e(t['carrier'])}</th><td>{_e(d['carried_by_name'])}</td></tr>
          <tr><th>{_e(t['prepared'])}</th><td>{_e(d['prepared_by_name'])} — {_e(d['prepared_at'].date())}</td></tr>
        </table>
        <h3>{_e(t['sessions'])}</h3>
        <table>
          <tr><th>{_e(t['session'])}</th><th>{_e(t['date'])}</th><th>{_e(t['agent'])}</th>
              <th class='num'>{_e(t['amount'])}</th></tr>
          {rows}
          <tr><th colspan='3'>{_e(t['total'])}</th><th class='num'>{_amount(d['expected_amount'])}</th></tr>
        </table>
        <p style="margin-top:40px">{_e(t['sign'])}: ______________________________</p>
    """
    return _pdf(body)
