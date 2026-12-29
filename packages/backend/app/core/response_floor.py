"""
Minimum response time for endpoints whose duration would reveal an account.

"Forgot password" and "send me a verification code" answer the same text
whether the address has an account or not, but only an existing (or new)
address triggers the database write and the SMTP send: the response time
told an attacker which addresses are registered. Every outcome of a wrapped
endpoint now returns no earlier than ``seconds`` after the request started.

The account-dependent work runs through ``finish_within``: it is awaited up
to the floor, so it normally completes inside the request (Cloud Run throttles
the CPU once a response is sent). If it is slower (SMTP relay lagging) the
answer still leaves at the floor and the work finishes in the background, so
the response time never depends on whether the address has an account.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import time
from typing import Any, Awaitable, Callable, Coroutine, Set, TypeVar

from loguru import logger

T = TypeVar("T")

# Above a normal SMTP connect + TLS + send to the relay (~1-2 s).
ACCOUNT_DISCLOSURE_FLOOR_SECONDS = 2.5

# Absolute deadline (time.monotonic()) of the floored request being served.
# finish_within waits until it, so the account-dependent work and the floor
# share one clock started at the request, whatever ran before the work.
_deadline: contextvars.ContextVar[float | None] = contextvars.ContextVar("response_floor_deadline", default=None)

# Strong references to work that outlived its request (asyncio keeps only
# weak ones; an unreferenced task can be garbage-collected mid-flight).
_overrunning: Set["asyncio.Task[Any]"] = set()


def _log_outcome(task: "asyncio.Task[Any]") -> None:
    _overrunning.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error(f"Account e-mail work failed: {type(exc).__name__}: {exc}")


async def finish_within(work: Coroutine[Any, Any, Any]) -> None:
    """Run ``work`` until the floored request's deadline at most; never raise.

    Its outcome is not returned on purpose: the caller answers the same way
    whatever happened. Failures are logged; work still running at the
    deadline completes in the background. Must be called from an endpoint
    decorated with ``response_floor``.
    """
    deadline = _deadline.get()
    if deadline is None:
        raise RuntimeError("finish_within() used outside a @response_floor endpoint")
    task = asyncio.ensure_future(work)
    task.add_done_callback(_log_outcome)
    _overrunning.add(task)
    await asyncio.wait({task}, timeout=max(0.0, deadline - time.monotonic()))


def response_floor(seconds: float) -> Callable[[Callable[..., Awaitable[T]]], Callable[..., Awaitable[T]]]:
    """Decorate an async endpoint so that it never answers before ``seconds``.

    functools.wraps keeps the signature visible to FastAPI (it follows
    ``__wrapped__``), so parameters and dependencies are unchanged.
    """

    def decorator(endpoint: Callable[..., Awaitable[T]]) -> Callable[..., Awaitable[T]]:
        @functools.wraps(endpoint)
        async def wrapper(*args: Any, **kwargs: Any) -> T:
            deadline = time.monotonic() + seconds
            token = _deadline.set(deadline)
            try:
                return await endpoint(*args, **kwargs)
            finally:
                _deadline.reset(token)
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    await asyncio.sleep(remaining)

        return wrapper

    return decorator
