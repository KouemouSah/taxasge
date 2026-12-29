"""
Sentry initialisation (error tracking + 5% performance traces).

Extracted from main.py so the exact production call is exercised by tests
(tests/security/test_sentry_init.py). Until 2026-12-15 this code only ran when
DEBUG=False, which staging never used; enabling DEBUG=false surfaced that the
unpinned sentry-sdk had moved to 3.x (transaction_style, profiles_sample_rate
and send_default_pii removed) and the container crashed at import time.

Policy: observability must never take the API down. Any init error is logged
loudly and the application keeps starting. requirements.txt pins sentry-sdk<3.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from loguru import logger

__all__ = ["init_sentry"]


def init_sentry(
    *,
    dsn: str,
    environment: str,
    release: Optional[str],
    before_send: Callable[[dict, Any], Optional[dict]],
) -> bool:
    """Initialise Sentry. Returns True on success, False (logged) on failure."""
    try:
        import sentry_sdk
        from sentry_sdk.integrations.asyncpg import AsyncPGIntegration
        from sentry_sdk.integrations.fastapi import FastApiIntegration
        from sentry_sdk.integrations.redis import RedisIntegration
        from sentry_sdk.integrations.starlette import StarletteIntegration

        sentry_sdk.init(
            dsn=dsn,
            integrations=[
                FastApiIntegration(transaction_style="endpoint"),
                StarletteIntegration(transaction_style="endpoint"),
                AsyncPGIntegration(),
                RedisIntegration(),
            ],
            environment=environment,
            release=release,
            traces_sample_rate=0.05,
            profiles_sample_rate=0.0,  # Profiling not needed yet; off to save quota
            send_default_pii=False,    # Never send IP / cookies / headers by default
            # Frame locals hold passwords, reset tokens and codes under names
            # the default scrubber does not know (new_password, code, ...).
            include_local_variables=False,
            # Strip authorization headers + auth bodies before any event leaves
            # the server — defense in depth on top of FastAPI's own scrubbing.
            before_send=before_send,
        )
        sentry_sdk.set_tag("service", "taxasge-backend")
        logger.info(f"✅ Sentry initialised — env={environment}")
        return True
    except Exception as exc:  # pragma: no cover - exercised via test monkeypatch
        logger.error(f"❌ Sentry initialisation failed, continuing without it: {exc!r}")
        return False
