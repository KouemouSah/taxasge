"""HTTP entry point (Cloud Run). Private service: only the Pub/Sub push
subscription's OIDC identity holds roles/run.invoker, so Cloud Run itself
rejects every other caller before this code runs."""
from __future__ import annotations

import json
import logging
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import FrozenSet

from guard import GuardError, PoisonMessage, handle_budget

HEALTH_PATH = "/health"
# Pub/Sub push treats only 102/200/201/202/204 as an ack: any 4xx is redelivered
# until retention expires. A message that can never parse is acknowledged
# (logged as WARNING); only action failures answer 500 so Pub/Sub retries them.
POISON_ACK = 204
MAX_BODY = 64 * 1024


def _log(severity: str, event: str, **fields) -> None:
    # Cloud Logging parses one JSON object per line on stdout.
    print(json.dumps({"severity": severity, "event": event, **fields}), flush=True)


def _exempt_periods() -> FrozenSet[str]:
    raw = os.environ.get("GUARD_EXEMPT_PERIODS", "")
    return frozenset(p.strip() for p in raw.split(",") if p.strip())


class Handler(BaseHTTPRequestHandler):
    server_version = "security-guard"

    def _reply(self, status: int, payload: dict) -> None:
        body = b"" if status == 204 else json.dumps(payload).encode()  # 204: no body
        self.send_response(status)
        if body:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self) -> None:  # health probe
        # Not /healthz: Cloud Run's front end reserves paths ending in "z" and
        # answers 404 itself, so such a probe never reaches the container.
        self._reply(200 if self.path == HEALTH_PATH else 404, {"ok": self.path == HEALTH_PATH})

    def do_POST(self) -> None:
        if self.path != "/budget":
            self._reply(404, {"error": "not found"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY:
            _log("WARNING", "budget_message_rejected", error=f"bad length {length}")
            self._reply(POISON_ACK, {})
            return
        body = self.rfile.read(length)
        try:
            outcome = handle_budget(body, os.environ["GOOGLE_CLOUD_PROJECT"], _exempt_periods())
        except PoisonMessage as exc:
            _log("WARNING", "budget_message_rejected", error=str(exc))
            self._reply(POISON_ACK, {})
            return
        except GuardError as exc:
            _log("CRITICAL", "VERTEX_KILL_SWITCH_FAILED", error=str(exc))
            self._reply(500, {"error": "action failed"})  # Pub/Sub retries
            return
        tripped = str(outcome.get("action", "")).startswith("vertex-")
        _log("CRITICAL" if outcome.get("action") == "vertex-disabled" else "INFO",
             "VERTEX_KILL_SWITCH_TRIPPED" if tripped else "budget_checked", **outcome)
        self._reply(200, outcome)

    def log_message(self, fmt: str, *args) -> None:  # silence default access log
        return


def main() -> int:
    logging.basicConfig(level=logging.INFO)
    if not os.environ.get("GOOGLE_CLOUD_PROJECT"):
        print("GOOGLE_CLOUD_PROJECT is required", file=sys.stderr)
        return 2
    port = int(os.environ.get("PORT", "8080"))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()  # noqa: S104 (Cloud Run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
