"""
Minimum response time for endpoints whose duration would reveal an account.

"Forgot password" and "send me a verification code" answer the same text
whether the address has an account or not, but only an existing (or new)
address triggers the database write and the SMTP send: the response time
told an attacker which addresses are registered. Every outcome of a wrapped
endpoint now returns no earlier than ``seconds`` after the request started.

The work is awaited, not left running after the response: Cloud Run throttles
the CPU once a response is sent, so a background send could stall until the
next request. If the work itself takes longer than the floor (SMTP slower
than usual) the answer is late for every address alike only above that
duration; the floor is chosen above the usual send time.
"""

from __future__ import annotations

import asyncio
import functools
import time
from typing import Any, Awaitable, Callable, TypeVar

T = TypeVar("T")

# Above a normal SMTP connect + TLS + send to the relay (~1-2 s).
ACCOUNT_DISCLOSURE_FLOOR_SECONDS = 2.5


def response_floor(seconds: float) -> Callable[[Callable[..., Awaitable[T]]], Callable[..., Awaitable[T]]]:
    """Decorate an async endpoint so that it never answers before ``seconds``.

    functools.wraps keeps the signature visible to FastAPI (it follows
    ``__wrapped__``), so parameters and dependencies are unchanged.
    """

    def decorator(endpoint: Callable[..., Awaitable[T]]) -> Callable[..., Awaitable[T]]:
        @functools.wraps(endpoint)
        async def wrapper(*args: Any, **kwargs: Any) -> T:
            started = time.monotonic()
            try:
                return await endpoint(*args, **kwargs)
            finally:
                remaining = seconds - (time.monotonic() - started)
                if remaining > 0:
                    await asyncio.sleep(remaining)

        return wrapper

    return decorator
