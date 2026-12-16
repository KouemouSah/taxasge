"""Vertex AI budget kill switch — decision logic and Service Usage client.

Flow: Cloud Billing budget -> Pub/Sub topic -> push subscription (OIDC) ->
this service (Cloud Run, private) -> disables aiplatform.googleapis.com when the
budget's cost reaches its amount.

Design choices
- Stdlib only: no third-party dependency to patch, tiny image, no Cloud Build.
- Fail closed on the decision (any budget at/over 100 % cuts), fail loud on the
  action (an API error raises -> HTTP 500 -> Pub/Sub retries + CRITICAL log).
- Idempotent: the service state is read first; an already disabled API is a no-op.
- Re-arming is manual: re-enable the API in the console. If the period is still
  over budget the next notification cuts again, unless that period is listed in
  GUARD_EXEMPT_PERIODS (set only through the deploy workflow).
"""
from __future__ import annotations

import base64
import json
import logging
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable, Dict, FrozenSet, Optional

LOG = logging.getLogger("security-guard")

METADATA_TOKEN_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
)
SERVICE_USAGE = "https://serviceusage.googleapis.com/v1/projects/{project}/services/{service}"
VERTEX_SERVICE = "aiplatform.googleapis.com"


class GuardError(RuntimeError):
    """The protective action could not be completed (caller must retry/alert)."""


class PoisonMessage(ValueError):
    """The delivery itself can never be processed (safe to acknowledge).

    Deliberately distinct from ValueError: json.JSONDecodeError and other
    ValueErrors raised while ACTING must never be mistaken for a bad message,
    or the kill switch would fail open with the message acknowledged.
    """


@dataclass(frozen=True)
class BudgetNotice:
    budget_name: str
    cost: float
    budget: float
    period_start: str  # ISO date, e.g. "2026-12-01T08:00:00Z"
    currency: str

    @property
    def period(self) -> str:
        """Billing period key, YYYY-MM (used for exemptions)."""
        return self.period_start[:7]

    @property
    def ratio(self) -> float:
        return self.cost / self.budget if self.budget > 0 else float("inf")


def parse_push_envelope(body: bytes) -> BudgetNotice:
    """Parse a Pub/Sub push envelope carrying a Cloud Billing budget notification.

    Raises ValueError on anything that is not a well-formed budget notification;
    the HTTP layer answers 400 (Pub/Sub then dead-letters instead of retrying forever).
    """
    try:
        envelope = json.loads(body)
        message = envelope["message"]
        payload = json.loads(base64.b64decode(message["data"]))
        return BudgetNotice(
            budget_name=str(payload["budgetDisplayName"]),
            cost=float(payload["costAmount"]),
            budget=float(payload["budgetAmount"]),
            period_start=str(payload["costIntervalStart"]),
            currency=str(payload.get("currencyCode", "")),
        )
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"not a budget notification: {exc}") from exc


def should_cut(notice: BudgetNotice, exempt_periods: FrozenSet[str], threshold: float = 1.0) -> bool:
    if notice.period in exempt_periods:
        return False
    return notice.ratio >= threshold


HttpFn = Callable[[str, str, Optional[bytes], Dict[str, str]], tuple]


def _http(method: str, url: str, data: Optional[bytes], headers: Dict[str, str]) -> tuple:
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310 (fixed Google URLs)
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


class ServiceUsage:
    def __init__(self, project: str, http: HttpFn = _http):
        self.project = project
        self.http = http

    def _token(self) -> str:
        status, body = self.http("GET", METADATA_TOKEN_URL, None, {"Metadata-Flavor": "Google"})
        if status != 200:
            raise GuardError(f"metadata token: HTTP {status}")
        return json.loads(body)["access_token"]

    def state(self, service: str, token: str) -> str:
        url = SERVICE_USAGE.format(project=self.project, service=service)
        status, body = self.http("GET", url, None, {"Authorization": f"Bearer {token}"})
        if status != 200:
            raise GuardError(f"get {service}: HTTP {status} {body[:300]!r}")
        return json.loads(body).get("state", "STATE_UNSPECIFIED")

    def disable(self, service: str) -> str:
        """Disable `service`; return 'already-disabled' or 'disabled'."""
        token = self._token()
        if self.state(service, token) == "DISABLED":
            return "already-disabled"
        url = SERVICE_USAGE.format(project=self.project, service=service) + ":disable"
        payload = json.dumps({"disableDependentServices": False, "checkIfServiceHasUsage": "SKIP"})
        status, body = self.http("POST", url, payload.encode(), {
            "Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        if status != 200:
            raise GuardError(f"disable {service}: HTTP {status} {body[:300]!r}")
        return "disabled"


def handle_budget(body: bytes, project: str, exempt_periods: FrozenSet[str],
                  usage: Optional[ServiceUsage] = None) -> Dict[str, object]:
    """Process one push delivery. Returns a JSON-serialisable outcome."""
    try:
        notice = parse_push_envelope(body)
    except ValueError as exc:
        raise PoisonMessage(str(exc)) from exc
    outcome: Dict[str, object] = {
        "budget": notice.budget_name, "cost": notice.cost, "amount": notice.budget,
        "currency": notice.currency, "period": notice.period, "ratio": round(notice.ratio, 4),
    }
    if not should_cut(notice, exempt_periods):
        outcome["action"] = "exempt-period" if notice.period in exempt_periods else "below-threshold"
        return outcome
    try:
        result = (usage or ServiceUsage(project)).disable(VERTEX_SERVICE)
    except GuardError:
        raise
    except Exception as exc:  # network, timeout, unexpected API payload: fail CLOSED (retry + alert)
        raise GuardError(f"disable {VERTEX_SERVICE}: {type(exc).__name__}: {exc}") from exc
    outcome["action"] = f"vertex-{result}"
    return outcome
