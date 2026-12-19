"""Webhook Services.

Signature validation lives in each gateway (app.modules.payments.services.
gateways.*.verify_webhook_signature, secrets from Secret Manager) and the
reconciliation in GatewayReconciliationService (phase F1).
"""

__all__: list = []
