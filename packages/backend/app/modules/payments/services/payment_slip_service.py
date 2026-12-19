"""
Manual payment slip ("comprobante de pago") — phase C, item C5 (2026-12-18).

A citizen who chooses cash or check is told to present a proof at the
treasury office; until now no such document existed. This module issues it:

- a PDF the PAYER downloads while the payment waits for agent validation
  (workflow_status = 'pending_agent_review'). It is NOT a receipt: the
  official REC receipt is only issued when the agent validates.
- a QR that is NOT a public URL: `FACILPAY|<payment_reference>|<token>`,
  read by the agent's scanner (phase D lookup). The token is an HMAC of the
  reference under the receipt verification secret with its own domain
  string, so a receipt token can never be replayed as a slip token and a
  reference typed by hand cannot be turned into a valid QR.
"""

import hashlib
import hmac
from datetime import datetime, timezone
from io import BytesIO
from typing import Any, Dict, List, Optional

from loguru import logger

from app.core.pdf_safety import safe_link_callback

QR_PREFIX = "FACILPAY"
_DOMAIN = "facil-payslip|v1|"
_TOKEN_LEN = 24  # hex chars = 96 bits
_MAX_REFERENCE_LEN = 64

SLIP_TRANSLATIONS: Dict[str, Dict[str, str]] = {
    "es": {
        "title": "COMPROBANTE DE PAGO A PRESENTAR",
        "reference": "Referencia de pago",
        "amount": "Importe a pagar",
        "method": "Modalidad",
        "request": "Solicitud",
        "service": "Servicio",
        "payer": "Pagador",
        "issued": "Emitido el",
        "where": "Lugar de pago",
        "where_default": "Oficina del Tesoro",
        "account": "Cuenta de ingreso",
        "notice": (
            "Este documento NO es un recibo. El recibo oficial se emite "
            "después de la validación del pago por el agente."
        ),
        "instructions": (
            "Presente este comprobante y el importe exacto al agente. "
            "El agente escaneará el código QR."
        ),
        "method_cash": "Efectivo",
        "method_check": "Cheque",
        "batch_title": "COMPROBANTE DE PAGO DE LOTE",
        "batch_reference": "Referencia del lote",
        "batch_items": "Solicitudes pendientes",
        "batch_item_beneficiary": "Beneficiario",
        "split_title": "Reparto por beneficiario",
        "batch_more": "y {n} solicitudes más",
        "batch_instructions": (
            "Presente este comprobante y el importe total al agente. "
            "El agente escaneará el código QR para validar todo el lote."
        ),
    },
    "fr": {
        "title": "JUSTIFICATIF DE PAIEMENT À PRÉSENTER",
        "reference": "Référence de paiement",
        "amount": "Montant à payer",
        "method": "Mode",
        "request": "Demande",
        "service": "Service",
        "payer": "Payeur",
        "issued": "Émis le",
        "where": "Lieu de paiement",
        "where_default": "Bureau du Trésor",
        "account": "Compte de versement",
        "notice": (
            "Ce document n'est pas un reçu ; le reçu officiel est émis "
            "après validation par l'agent."
        ),
        "instructions": (
            "Présentez ce justificatif et le montant exact à l'agent. "
            "L'agent scannera le code QR."
        ),
        "method_cash": "Espèces",
        "method_check": "Chèque",
        "batch_title": "JUSTIFICATIF DE PAIEMENT DE LOT",
        "batch_reference": "Référence du lot",
        "batch_items": "Demandes en attente",
        "batch_item_beneficiary": "Bénéficiaire",
        "split_title": "Répartition par bénéficiaire",
        "batch_more": "et {n} demandes de plus",
        "batch_instructions": (
            "Présentez ce justificatif et le montant total à l'agent. "
            "L'agent scannera le code QR pour valider tout le lot."
        ),
    },
    "en": {
        "title": "PAYMENT SLIP TO PRESENT",
        "reference": "Payment reference",
        "amount": "Amount to pay",
        "method": "Method",
        "request": "Request",
        "service": "Service",
        "payer": "Payer",
        "issued": "Issued on",
        "where": "Where to pay",
        "where_default": "Treasury office",
        "account": "Deposit account",
        "notice": (
            "This document is NOT a receipt. The official receipt is issued "
            "once the agent validates the payment."
        ),
        "instructions": (
            "Present this slip and the exact amount to the agent. "
            "The agent will scan the QR code."
        ),
        "method_cash": "Cash",
        "method_check": "Check",
        "batch_title": "BATCH PAYMENT SLIP",
        "batch_reference": "Batch reference",
        "batch_items": "Pending requests",
        "batch_item_beneficiary": "Beneficiary",
        "split_title": "Split by beneficiary",
        "batch_more": "and {n} more requests",
        "batch_instructions": (
            "Present this slip and the total amount to the agent. "
            "The agent will scan the QR code to validate the whole batch."
        ),
    },
}


def _get_verification_secret() -> str:
    from app.core.secrets import get_receipt_verification_secret
    secret = get_receipt_verification_secret()
    if not secret:
        raise RuntimeError("Receipt verification secret is not configured")
    return secret


def slip_token(payment_reference: str) -> str:
    """HMAC token binding a payment reference to the slip domain."""
    msg = f"{_DOMAIN}{payment_reference}".encode()
    return hmac.new(_get_verification_secret().encode(), msg, hashlib.sha256).hexdigest()[:_TOKEN_LEN]


def slip_qr_payload(payment_reference: str) -> str:
    """QR content: `FACILPAY|<reference>|<token>` (not a URL)."""
    return f"{QR_PREFIX}|{payment_reference}|{slip_token(payment_reference)}"


def parse_slip_qr(payload: Any) -> Optional[str]:
    """The payment reference if `payload` is an authentic slip QR, else None.

    Never raises: garbage, tampered references or tokens, and a missing
    secret all answer None.
    """
    try:
        if not isinstance(payload, str) or len(payload) > 200:
            return None
        parts = payload.strip().split("|")
        if len(parts) != 3 or parts[0] != QR_PREFIX:
            return None
        reference, token = parts[1], parts[2]
        if not reference or len(reference) > _MAX_REFERENCE_LEN or len(token) != _TOKEN_LEN:
            return None
        if not hmac.compare_digest(slip_token(reference), token.lower()):
            return None
        return reference
    except Exception:  # noqa: BLE001 — a scanner input must never crash the caller
        return None


def _language(value: Any) -> str:
    lang = str(value or "es").lower()[:2]
    return lang if lang in SLIP_TRANSLATIONS else "es"


async def load_slip_data(db, payment_id: str) -> Optional[Dict[str, Any]]:
    """Payment + payer + request + payment place (+ split by beneficiary), or None.

    Payment place: the counter the payment waits at (treasury_location_id,
    phase D), else the request's location. A licence payment (guichet unique,
    phase L2) also lists its allocations grouped by beneficiary entity.
    """
    row = await db.fetchrow(
        """
        SELECT sp.id, sp.user_id, sp.payment_reference, sp.total_amount, sp.currency,
               sp.payment_method::text AS payment_method,
               sp.workflow_status::text AS workflow_status, sp.created_at,
               u.first_name, u.last_name, u.preferred_language,
               sr.reference AS request_reference, sr.workflow_code,
               w.name_es AS workflow_name,
               el.location_name, el.location_address, el.city
        FROM service_payments sp
        JOIN users u ON u.id = sp.user_id
        LEFT JOIN service_requests sr ON sr.id = sp.service_request_id
        LEFT JOIN workflows w ON w.code = sr.workflow_code
        LEFT JOIN entity_locations el
               ON el.id = COALESCE(sp.treasury_location_id, sr.entity_location_id)
        WHERE sp.id = $1::uuid
        """,
        payment_id,
    )
    if not row:
        return None
    data = dict(row)
    data["allocations"] = await load_slip_allocations(db, payment_id)
    # Deposit account (F2): only for a bank transfer, only a real account —
    # the single resolver never returns a MOCK placeholder.
    data["collection_account"] = None
    if data.get("payment_method") == "bank_transfer":
        from app.modules.payments.services.bank_account_service import BankAccountService
        data["collection_account"] = await BankAccountService.document_account(db, payment_id)
    return data


async def load_slip_allocations(db, payment_id: str) -> List[Dict[str, Any]]:
    """[{entity_code, entity_name, subtotal, items: [{name, amount}]}] by beneficiary."""
    rows = await db.fetch(
        """
        SELECT pa.beneficiary_entity_code AS entity_code,
               COALESCE(e.name, pa.beneficiary_entity_code) AS entity_name,
               COALESCE(fs.name_es, lo.fee_type) AS name,
               pa.amount + pa.penalty_amount AS amount
        FROM payment_allocations pa
        JOIN license_obligations lo ON lo.id = pa.obligation_id
        LEFT JOIN fiscal_services fs ON fs.id = pa.fiscal_service_id
        LEFT JOIN entities e ON e.code = pa.beneficiary_entity_code
        WHERE pa.payment_id = $1::uuid
        ORDER BY pa.beneficiary_entity_code, name
        """,
        payment_id,
    )
    groups: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        g = groups.setdefault(r["entity_code"], {
            "entity_code": r["entity_code"], "entity_name": r["entity_name"],
            "subtotal": 0.0, "items": [],
        })
        g["subtotal"] += float(r["amount"])
        g["items"].append({"name": r["name"], "amount": float(r["amount"])})
    return list(groups.values())


def generate_slip_pdf(data: Dict[str, Any]) -> bytes:
    """Render the slip PDF from `load_slip_data` output."""
    from xhtml2pdf import pisa  # same PDF stack as the receipts

    from app.modules.payments.services.receipt_service import receipt_service

    language = _language(data.get("preferred_language"))
    texts = SLIP_TRANSLATIONS[language]
    method = data.get("payment_method") or ""
    method_label = texts.get(f"method_{method}", method.replace("_", " ").title())
    where_parts = [p for p in (data.get("location_name"), data.get("location_address"), data.get("city")) if p]
    payer = f"{data.get('first_name') or ''} {data.get('last_name') or ''}".strip()
    reference = data["payment_reference"]
    currency = data.get("currency") or "XAF"

    template = receipt_service.env.get_template("payment_slip.html")
    html = template.render(
        language=language,
        texts=texts,
        logo_base64=receipt_service._get_logo_base64(),
        payment_reference=reference,
        amount=receipt_service._format_amount(data.get("total_amount"), data.get("currency") or "XAF"),
        method=method_label,
        request_reference=data.get("request_reference"),
        workflow_name=data.get("workflow_name") or data.get("workflow_code"),
        payer=payer,
        issued_at=datetime.now(timezone.utc).strftime("%d/%m/%Y %H:%M UTC"),
        where=", ".join(where_parts) if where_parts else texts["where_default"],
        collection_account=data.get("collection_account"),
        qr_code_base64=receipt_service._generate_qr_code(slip_qr_payload(reference)),
        allocations=[
            {
                "entity_name": g["entity_name"],
                "subtotal": receipt_service._format_amount(g["subtotal"], currency),
                "items": [
                    {"name": i["name"], "amount": receipt_service._format_amount(i["amount"], currency)}
                    for i in g["items"]
                ],
            }
            for g in data.get("allocations") or []
        ],
    )
    buf = BytesIO()
    status = pisa.CreatePDF(src=html, dest=buf, encoding="utf-8", link_callback=safe_link_callback)
    if status.err:
        logger.error(f"Payment slip PDF generation error: {status.err}")
        raise RuntimeError("Failed to generate payment slip PDF")
    return buf.getvalue()


# ----------------------------------------------------------------------------
# Batch slip (phase D): ONE document for a batch paid in cash/check, so the
# citizen does not carry one slip per request. Same QR format with the batch
# reference: the agent lookup resolves a batch reference to its payments.
# ----------------------------------------------------------------------------

BATCH_SLIP_MAX_LINES = 100


async def load_batch_slip_data(db, batch_id: str) -> Optional[Dict[str, Any]]:
    """Batch + submitter + its PENDING manual payments, or None if unknown."""
    batch = await db.fetchrow(
        """
        SELECT br.id, br.reference, br.submitted_by, br.workflow_code,
               w.name_es AS workflow_name,
               u.first_name, u.last_name, u.preferred_language
        FROM batch_requests br
        LEFT JOIN users u ON u.id = br.submitted_by
        LEFT JOIN workflows w ON w.code = br.workflow_code
        WHERE br.id = $1::uuid
        """,
        batch_id,
    )
    if not batch:
        return None
    items = await db.fetch(
        """
        SELECT sp.payment_reference, sp.total_amount, sp.currency,
               sp.payment_method::text AS payment_method, sp.user_id,
               sr.reference AS request_reference, bri.beneficiary_name
        FROM service_payments sp
        LEFT JOIN service_requests sr ON sr.id = sp.service_request_id
        LEFT JOIN batch_request_items bri
               ON bri.batch_id = sp.batch_id AND bri.service_request_id = sp.service_request_id
        WHERE sp.batch_id = $1::uuid
          AND sp.workflow_status = 'pending_agent_review'
        ORDER BY bri.item_order NULLS LAST, sp.created_at
        """,
        batch_id,
    )
    data = dict(batch)
    data["items"] = [dict(i) for i in items]
    return data


def batch_slip_owner_id(data: Dict[str, Any]) -> Optional[str]:
    """The batch submitter; payments' payer when the batch has no submitter."""
    if data.get("submitted_by"):
        return str(data["submitted_by"])
    payers = {str(i["user_id"]) for i in data.get("items", []) if i.get("user_id")}
    return payers.pop() if len(payers) == 1 else None


def generate_batch_slip_pdf(data: Dict[str, Any]) -> bytes:
    """Render the batch slip PDF from `load_batch_slip_data` output."""
    from xhtml2pdf import pisa

    from app.modules.payments.services.receipt_service import receipt_service

    items = data.get("items") or []
    if not items:
        raise ValueError("batch has no pending payment")
    language = _language(data.get("preferred_language"))
    texts = SLIP_TRANSLATIONS[language]
    currency = items[0].get("currency") or "XAF"
    method = items[0].get("payment_method") or ""
    total = sum(float(i.get("total_amount") or 0) for i in items)
    shown = items[:BATCH_SLIP_MAX_LINES]
    hidden = len(items) - len(shown)
    reference = data["reference"]

    template = receipt_service.env.get_template("payment_slip_batch.html")
    html = template.render(
        language=language,
        texts=texts,
        logo_base64=receipt_service._get_logo_base64(),
        batch_reference=reference,
        workflow_name=data.get("workflow_name") or data.get("workflow_code"),
        payer=f"{data.get('first_name') or ''} {data.get('last_name') or ''}".strip(),
        method=texts.get(f"method_{method}", method.replace("_", " ").title()),
        items=[
            {
                "request_reference": i.get("request_reference") or i.get("payment_reference"),
                "beneficiary": i.get("beneficiary_name") or "",
                "amount": receipt_service._format_amount(i.get("total_amount"), currency),
            }
            for i in shown
        ],
        more_label=texts["batch_more"].format(n=hidden) if hidden > 0 else "",
        items_count=len(items),
        total=receipt_service._format_amount(total, currency),
        issued_at=datetime.now(timezone.utc).strftime("%d/%m/%Y %H:%M UTC"),
        qr_code_base64=receipt_service._generate_qr_code(slip_qr_payload(reference)),
    )
    buf = BytesIO()
    status = pisa.CreatePDF(src=html, dest=buf, encoding="utf-8", link_callback=safe_link_callback)
    if status.err:
        logger.error(f"Batch slip PDF generation error: {status.err}")
        raise RuntimeError("Failed to generate batch slip PDF")
    return buf.getvalue()
