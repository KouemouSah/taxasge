#!/usr/bin/env bash
# One-time, idempotent infrastructure for the Vertex AI budget kill switch.
# Run by a project OWNER (not by CI: github-deployer must not hold IAM/Pub/Sub admin).
#
#   ./provision.sh base     # SAs, custom role, topic, deployer actAs  (before 1st deploy)
#   ./provision.sh wire     # invoker binding, push subscription, budget -> topic (after deploy)
#
# Env: GCLOUD (default: gcloud), BILLING_ACCOUNT, BUDGET_NAME (display name).
set -euo pipefail

GCLOUD="${GCLOUD:-gcloud}"
PROJECT=taxasge-dev
REGION=us-central1
SERVICE=security-guard
TOPIC=budget-alerts
SUBSCRIPTION=budget-alerts-to-security-guard
ROLE_ID=vertexKillSwitch
GUARD_SA="security-guard-sa@${PROJECT}.iam.gserviceaccount.com"
INVOKER_SA="budget-push-invoker@${PROJECT}.iam.gserviceaccount.com"
DEPLOYER_SA="github-deployer@${PROJECT}.iam.gserviceaccount.com"
BILLING_ACCOUNT="${BILLING_ACCOUNT:-018469-7EF5FB-1545CA}"
BUDGET_NAME="${BUDGET_NAME:-taxasge-dev garde-fou incident 2026-12}"

g() { "$GCLOUD" "$@" --project "$PROJECT" --quiet; }
exists() { "$@" >/dev/null 2>&1; }

base() {
  # Least privilege: the guard can read and DISABLE services, never enable one.
  if ! exists "$GCLOUD" iam roles describe "$ROLE_ID" --project "$PROJECT"; then
    g iam roles create "$ROLE_ID" --title "Vertex kill switch" \
      --description "Read service state and disable a service (security-guard)" \
      --permissions serviceusage.services.get,serviceusage.services.disable --stage GA
  fi
  for sa in security-guard-sa budget-push-invoker; do
    exists "$GCLOUD" iam service-accounts describe "${sa}@${PROJECT}.iam.gserviceaccount.com" --project "$PROJECT" \
      || g iam service-accounts create "$sa" --display-name "$sa (Vertex budget kill switch)"
  done
  g projects add-iam-policy-binding "$PROJECT" --member "serviceAccount:${GUARD_SA}" \
    --role "projects/${PROJECT}/roles/${ROLE_ID}" --condition=None --format=none
  # CI deploys the service as GUARD_SA.
  g iam service-accounts add-iam-policy-binding "$GUARD_SA" \
    --member "serviceAccount:${DEPLOYER_SA}" --role roles/iam.serviceAccountUser --format=none
  # Pub/Sub signs the push OIDC token as INVOKER_SA. No extra grant to the Pub/Sub
  # service agent: only projects created before 2021-04 needed tokenCreator.
  exists "$GCLOUD" pubsub topics describe "$TOPIC" --project "$PROJECT" || g pubsub topics create "$TOPIC"
  echo "base: done"
}

wire() {
  local url
  url=$("$GCLOUD" run services describe "$SERVICE" --region "$REGION" --project "$PROJECT" --format='value(status.url)')
  [ -n "$url" ] || { echo "service $SERVICE not deployed yet (run the Deploy Security Guard workflow)"; exit 1; }
  g run services add-iam-policy-binding "$SERVICE" --region "$REGION" \
    --member "serviceAccount:${INVOKER_SA}" --role roles/run.invoker --format=none
  if exists "$GCLOUD" pubsub subscriptions describe "$SUBSCRIPTION" --project "$PROJECT"; then
    g pubsub subscriptions update "$SUBSCRIPTION" --push-endpoint "${url}/budget" \
      --push-auth-service-account "$INVOKER_SA" --push-auth-token-audience "$url"
  else
    g pubsub subscriptions create "$SUBSCRIPTION" --topic "$TOPIC" \
      --push-endpoint "${url}/budget" --push-auth-service-account "$INVOKER_SA" \
      --push-auth-token-audience "$url" --ack-deadline 60 \
      --min-retry-delay 30s --max-retry-delay 600s --message-retention-duration 1d
  fi
  local budget
  budget=$("$GCLOUD" billing budgets list --billing-account "$BILLING_ACCOUNT" \
    --filter "displayName=\"${BUDGET_NAME}\"" --format 'value(name)')
  [ -n "$budget" ] || { echo "budget '${BUDGET_NAME}' not found"; exit 1; }
  # Credits included: a Google refund of the incident lowers the measured spend.
  "$GCLOUD" billing budgets update "$budget" --billing-account "$BILLING_ACCOUNT" \
    --notifications-rule-pubsub-topic "projects/${PROJECT}/topics/${TOPIC}" \
    --credit-types-treatment include-all-credits --quiet
  echo "wire: done ($url)"
}

case "${1:-}" in
  base) base ;;
  wire) wire ;;
  *) echo "usage: $0 base|wire"; exit 2 ;;
esac
