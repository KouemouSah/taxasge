"""
Webhooks Module - BANGE Bank Integration & Transaction Reconciliation

Module critique pour réception des callbacks BANGE:
- Webhooks BANGE (confirmations paiements)
- Réconciliation automatique transactions ↔ payments
- Configuration multi-banques (BANGE, BGFI, ECOBANK, etc.)
- Validation HMAC signature (secrets Secret Manager)

2 Tables DB:
1. bank_configurations (config intégrations bancaires)
   - bank_code, bank_name (BANGE, BGFI, CCEIBANK, SGBGE, ECOBANK)
   - api_endpoint, api_key_encrypted (webhook secrets: Secret Manager)
   - treasury_account_number (compte Trésor Public)
   - supports_webhooks, supports_direct_integration
   - is_active (enable/disable par banque)

2. bank_transactions (transactions reçues webhooks)
   - bank_code, bank_reference (UNIQUE composite)
   - amount, currency, bank_transaction_date
   - service_payment_id (FK → service_payments - réconciliation)
   - status: unreconciled, reconciled, disputed
   - raw_data JSONB (payload complet pour audit)
   - reconciled_at, reconciled_by

Relations clés:
- bank_transactions.service_payment_id → service_payments.id (réconciliation)
- service_payments.bank_transaction_id → bank_transactions.id (bidirectionnelle)
- bank_transactions.reconciled_by → users.id (qui a réconcilié)

Endpoints:
- POST /webhooks/bange, /webhooks/{bank_code} (signed bank callbacks)
- GET  /webhooks/transactions/unreconciled, /transactions/{id}
- GET  /webhooks/transactions/review (events awaiting a treasury decision)
- POST /webhooks/transactions/review/{event_id}/resolve
- POST /webhooks/transactions/reconcile (guarded link credit ↔ payment)
- GET/POST/PUT /webhooks/bank-configurations

Features (phase F1, migration 355):
- Secrets from Secret Manager only (503 when missing), constant-time HMAC
- Idempotency: payment_gateway_events UNIQUE (bank, reference, status)
- Only a "succeeded" event completes a payment, amount + currency checked
- Late / mismatched / unmatched money → review queue + supervisor alert
- Raw data JSONB (audit trail)

Priorité: 🔴 CRITIQUE P1 (Sans webhooks BANGE, revenus bloqués)
"""

from app.modules.webhooks.api.webhook_routes import router as webhook_router

__all__ = ["webhook_router"]
