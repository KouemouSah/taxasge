"""
Kill switch and daily LLM budget of the AI analyst (phase B — 2026-12-17).

After the 2026-12-14 LLMjacking incident every Gemini call made on behalf of
an agent is metered here:

- `ANALYST_ENABLED` (Settings, default False) turns the whole analyst off;
  the routes answer 503 before any model or SQL work.
- `ANALYST_DAILY_LLM_BUDGET` caps the Gemini calls one user can trigger per
  UTC day. A question costs 1 unit and every nested call made by a decision
  tool (`_llm_analyze`) costs 1 more, so a tool cannot multiply the spend.

The user being served is carried in a ContextVar set by the route, so nested
calls need no extra parameter (asyncio tasks copy the context). A nested call
with no user in context is refused: no anonymous spend.
"""

from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Optional

from loguru import logger

from app.config import get_settings
from app.core.cache import get_cache

current_analyst_user: ContextVar[Optional[str]] = ContextVar("current_analyst_user", default=None)

_DAY_SECONDS = 86400


def analyst_enabled() -> bool:
    return bool(getattr(get_settings(), "ANALYST_ENABLED", False))


def _daily_limit() -> int:
    return int(getattr(get_settings(), "ANALYST_DAILY_LLM_BUDGET", 100))


def _key(user_id: str) -> str:
    return f"analyst:llm_budget:{user_id}:{datetime.now(timezone.utc):%Y%m%d}"


async def consume_llm_budget(user_id: Optional[str], units: int = 1) -> bool:
    """Charge `units` LLM calls to `user_id` for today. False = refused.

    Fail closed: no user, a cache failure (incr returned 0) or an exhausted
    budget all refuse the call.
    """
    if not user_id or units < 1:
        return False
    cache = get_cache()
    key = _key(str(user_id))
    count = await cache.incr(key, units)
    if count <= 0:
        logger.warning("Analyst budget: cache failure — LLM call refused (fail-closed)")
        return False
    if count == units:
        await cache.expire(key, _DAY_SECONDS)
    if count > _daily_limit():
        logger.warning(f"Analyst budget exhausted for user {user_id} ({count}/{_daily_limit()})")
        return False
    return True


async def consume_nested_llm_budget() -> bool:
    """Charge one nested LLM call to the user of the current analyst request."""
    return await consume_llm_budget(current_analyst_user.get(), 1)
