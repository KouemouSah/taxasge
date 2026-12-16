#!/usr/bin/env python3
"""Post-deploy black-box security smoke test (incident 2026-12-14 regression guard).

Replays, against the DEPLOYED backend, the unauthenticated steps of the
2026-12-14 attack chain plus generic hardening checks. No side effects:
- no account is created (sign-up payloads are rejected by validation),
- no authenticated call is made, nothing is written.

Usage:  python scripts/security_smoke.py https://<backend-url>
Exit code 0 = all checks passed, 1 = at least one failed, 2 = usage / unreachable.

Stdlib only (urllib) so it runs on a bare GitHub runner.
"""
from __future__ import annotations

import base64
import json
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Tuple

TIMEOUT_S = 20
LOOKALIKE_ORIGIN = "https://taxasge-dev--x.web.app.attacker.example"

# Routes that MUST refuse an anonymous caller (401/403). Kept in sync with the app
# by tests/security/test_security_smoke_routes.py (each must exist, method included).
PROTECTED_ROUTES: List[Tuple[str, str]] = [
    ("GET", "/api/v1/admin/users"),
    ("GET", "/api/v1/admin/diagnostic/secrets"),
    ("GET", "/api/v1/communications/webhooks"),
    ("POST", "/api/v1/communications/webhooks"),
    ("POST", "/api/v1/communications/webhooks/1/test"),
    ("GET", "/api/v1/webhooks/bank-configurations"),
    ("GET", "/api/v1/translations/frontend/stats"),
    ("POST", "/api/v1/translations/frontend/sync-from-json"),
    ("POST", "/api/v1/internal/cron/reembed-fiscal-services"),
    ("POST", "/api/v1/internal/cron/reindex-legislacion-pdfs"),
    ("POST", "/api/v1/internal/cron/retrain-nlp-classifier"),
    ("POST", "/api/v1/internal/cron/slow-query-snapshot"),
    ("POST", "/api/v1/user-documents/internal/cron/document-scan"),
]

# Routes that must look absent (404) in a deployed environment.
HIDDEN_ROUTES: List[Tuple[str, str]] = [
    ("GET", "/openapi.json"),
    ("GET", "/docs"),
    ("GET", "/redoc"),
    ("GET", "/api/v1/debug/service-requests-import"),
    ("GET", "/api/v1/chatbot/debug/search"),
    ("GET", "/api/v1/homepage/debug/translations/x"),
    ("GET", "/api/v1/procedure-templates/debug/steps-diagnostic"),
]

# Removed routes: 404 or 405 both prove the handler is gone.
REMOVED_ROUTES: List[Tuple[str, str]] = [
    ("POST", "/api/v1/translations/frontend/publish-to-github"),
]

REQUIRED_HEADERS: Dict[str, str] = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "",           # any value (DENY / SAMEORIGIN)
    "strict-transport-security": "max-age=",
}


@dataclass
class Resp:
    status: int
    headers: Dict[str, str]
    body: bytes


@dataclass
class Result:
    name: str
    ok: bool
    detail: str


def request(base: str, method: str, path: str, *, body: Optional[dict] = None,
            headers: Optional[Dict[str, str]] = None) -> Resp:
    data = json.dumps(body).encode() if body is not None else (b"" if method in ("POST", "PUT") else None)
    h = {"User-Agent": "facil-security-smoke/1", "Accept": "application/json"}
    if data is not None:
        h["Content-Type"] = "application/json"
    h.update(headers or {})
    req = urllib.request.Request(base.rstrip("/") + path, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:  # noqa: S310 (https URL from CI)
            return Resp(r.status, {k.lower(): v for k, v in r.headers.items()}, r.read(65536))
    except urllib.error.HTTPError as e:
        return Resp(e.code, {k.lower(): v for k, v in e.headers.items()}, e.read(65536))


def _forged_jwts() -> Iterable[Tuple[str, str]]:
    def b64(d: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    now = int(time.time())
    claims = {"sub": "00000000-0000-0000-0000-000000000000", "role": "admin", "exp": now + 3600}
    yield "alg-none", f"{b64({'alg': 'none', 'typ': 'JWT'})}.{b64(claims)}."
    yield "bad-signature", f"{b64({'alg': 'HS256', 'typ': 'JWT'})}.{b64(claims)}.c2lnbmF0dXJl"
    expired = dict(claims, exp=now - 3600)
    yield "expired-unsigned", f"{b64({'alg': 'HS256', 'typ': 'JWT'})}.{b64(expired)}.c2ln"
    yield "garbage", "not-a-jwt"


def run(base: str) -> List[Result]:
    out: List[Result] = []

    def check(name: str, ok: bool, detail: str) -> None:
        out.append(Result(name, ok, detail))

    health = request(base, "GET", "/health")
    check("health", health.status == 200, f"/health -> {health.status}")

    # 1. Sign-up cannot request a privileged role (validation error on body.role).
    signup = {
        "email": "smoke.never.created@example.invalid", "verification_code": "000000",
        "password": "Sm0ke!NotUsed#2026", "first_name": "Smoke", "last_name": "Test",
        "phone": "222000000", "role": "admin",
    }
    r = request(base, "POST", "/api/v1/auth/register", body=signup)
    role_rejected = r.status == 422 and b'"role"' in r.body
    check("signup-role-admin-rejected", role_rejected, f"register role=admin -> {r.status}")

    # 2. Anonymous access to privileged / internal routes.
    for method, path in PROTECTED_ROUTES:
        r = request(base, method, path, body={} if method == "POST" else None)
        check(f"anon {method} {path}", r.status in (401, 403), f"-> {r.status}")

    # 3. Forged / tampered JWTs are refused on an admin route.
    for label, token in _forged_jwts():
        r = request(base, "GET", "/api/v1/admin/users", headers={"Authorization": f"Bearer {token}"})
        check(f"jwt-{label}", r.status in (401, 403), f"-> {r.status}")

    # 4. Debug / docs surface hidden, removed routes gone.
    for method, path in HIDDEN_ROUTES:
        r = request(base, method, path)
        check(f"hidden {path}", r.status == 404, f"-> {r.status}")
    for method, path in REMOVED_ROUTES:
        r = request(base, method, path, body={})
        check(f"removed {path}", r.status in (404, 405), f"-> {r.status}")

    # 5. CORS: look-alike origin never reflected (preflight and error path).
    pre = request(base, "OPTIONS", "/api/v1/admin/users", headers={
        "Origin": LOOKALIKE_ORIGIN, "Access-Control-Request-Method": "GET"})
    err = request(base, "GET", "/api/v1/admin/users", headers={"Origin": LOOKALIKE_ORIGIN})
    for label, resp in (("preflight", pre), ("error-path", err)):
        acao = resp.headers.get("access-control-allow-origin", "")
        check(f"cors-lookalike-{label}", acao not in (LOOKALIKE_ORIGIN, "*"), f"ACAO={acao!r}")

    # 6. Security headers on API responses.
    for header, must_contain in REQUIRED_HEADERS.items():
        value = health.headers.get(header, "")
        check(f"header {header}", bool(value) and must_contain.lower() in value.lower(), f"{value!r}")

    return out


def main(argv: List[str]) -> int:
    if len(argv) != 2 or not argv[1].startswith("https://"):
        print("usage: security_smoke.py https://<backend-url>", file=sys.stderr)
        return 2
    try:
        results = run(argv[1])
    except (urllib.error.URLError, TimeoutError) as e:
        print(f"backend unreachable: {e}", file=sys.stderr)
        return 2
    failed = [r for r in results if not r.ok]
    for r in results:
        print(f"{'PASS' if r.ok else 'FAIL'}  {r.name:55s} {r.detail}")
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    for r in failed:
        print(f"::error title=security-smoke::{r.name} {r.detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
