"""
Run the blocking SMTP sends of EmailService off the event loop.

EmailService uses smtplib (connect + TLS + send, up to a 10 s timeout). Called
directly from an ``async def`` it froze the whole worker - every request of
every user - for the duration of the send. Async code awaits ``deliver``
instead; the send runs on a small dedicated pool so a slow SMTP server can
neither block the loop nor exhaust the default executor that other work uses.

Sync code (scheduler jobs already running in a thread) keeps calling the
EmailService methods directly.

tests/security/test_async_blocking_io.py fails if an async function calls an
EmailService send method without going through ``deliver``.
"""

from __future__ import annotations

import asyncio
import functools
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, TypeVar

T = TypeVar("T")

# SMTP is I/O bound: threads wait on the network, not on the CPU. Eight
# concurrent sends per instance is far above the auth flows' rate limits and
# keeps the number of simultaneous SMTP connections modest for the relay.
SMTP_MAX_WORKERS = 8

_executor = ThreadPoolExecutor(max_workers=SMTP_MAX_WORKERS, thread_name_prefix="smtp")
# Account mail (codes, password reset, lockout, e-mail change) has its own
# pool: a batch of document notifications cannot queue ahead of a user who
# is waiting for a code, nor stretch the constant-time endpoints.
_auth_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="smtp-auth")


async def deliver(send: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Await ``send(*args, **kwargs)`` on the SMTP pool and return its result."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_executor, functools.partial(send, *args, **kwargs))


async def deliver_auth(send: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Same as ``deliver`` on the account-mail pool."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_auth_executor, functools.partial(send, *args, **kwargs))
