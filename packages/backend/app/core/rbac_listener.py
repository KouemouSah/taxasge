"""
RBAC Cache Invalidation Listener

Listens to PostgreSQL NOTIFY 'rbac_changes' channel and invalidates
Redis permission caches in real-time (< 50ms latency).

Architecture:
  PostgreSQL trigger → NOTIFY 'rbac_changes' → this listener → Redis invalidation

This replaces the 10min TTL-based cache expiry with instant invalidation.
"""
import asyncio
import json
from typing import Optional

import asyncpg
from loguru import logger

from app.core.cache import (
    invalidate_user_permissions_cache,
    invalidate_role_permissions_cache,
    invalidate_all_permissions_cache,
)
from app.core.events import EventBus
from app.core.events.event_types import EventType
from app.core.ws_manager import ws_manager


CHANNEL = "rbac_changes"
# A half-open TCP connection (NAT/LB idle drop) fires no termination callback:
# probe it this often. Reconnect backoff doubles from 1 s up to the cap.
WATCHDOG_INTERVAL_SECONDS = 30.0
PROBE_TIMEOUT_SECONDS = 5.0
MAX_BACKOFF_SECONDS = 60.0


class RBACListener:
    """Listens to PostgreSQL NOTIFY for RBAC changes and invalidates caches.

    The LISTEN connection used to be acquired once at startup: when it dropped
    (database restart, failover, idle network cut) the listener stopped for
    good, silently, and permission changes waited for the cache TTL. A
    supervisor task now watches the connection (termination callback +
    periodic probe), reconnects with backoff, and on every reconnection
    invalidates all permission caches - the NOTIFYs sent while disconnected
    are lost.
    """

    def __init__(self):
        self._conn: Optional[asyncpg.Connection] = None
        self._pool: Optional[asyncpg.Pool] = None
        self._task: Optional[asyncio.Task] = None
        self._lost: Optional[asyncio.Event] = None
        self._stopping = False

    @property
    def connected(self) -> bool:
        return self._conn is not None and not self._conn.is_closed()

    async def start(self, pool: asyncpg.Pool) -> None:
        """Start listening and supervising the LISTEN connection."""
        if self._task is not None:
            return
        self._pool = pool
        self._stopping = False
        self._lost = asyncio.Event()
        if await self._connect():
            logger.info(f"RBAC cache listener started on channel '{CHANNEL}'")
        else:
            logger.warning("RBAC listener not connected yet (cache TTL fallback active); retrying in background")
        self._task = asyncio.create_task(self._supervise(), name="rbac-listener-supervisor")

    async def stop(self, pool: Optional[asyncpg.Pool] = None) -> None:
        """Stop the supervisor and release the dedicated connection."""
        self._stopping = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        await self._drop()
        logger.info("RBAC cache listener stopped")

    async def _connect(self) -> bool:
        conn = None
        try:
            # Held for the process lifetime: one pool slot, never returned
            # while listening.
            conn = await self._pool.acquire()
            await conn.add_listener(CHANNEL, self._on_notification)
            conn.add_termination_listener(self._on_terminated)
            self._conn = conn
            self._lost.clear()
            return True
        except Exception as e:
            logger.warning(f"RBAC listener connection failed: {type(e).__name__}: {e}")
            if conn is not None:
                self._conn = conn
                await self._drop()
            return False

    def _on_terminated(self, connection: asyncpg.Connection) -> None:
        if self._lost is not None:
            self._lost.set()

    async def _drop(self) -> None:
        conn, self._conn = self._conn, None
        if conn is None:
            return
        try:
            conn.remove_termination_listener(self._on_terminated)
        except Exception:
            pass
        try:
            if not conn.is_closed():
                await conn.remove_listener(CHANNEL, self._on_notification)
        except Exception:
            pass
        try:
            await self._pool.release(conn)
        except Exception:
            try:
                conn.terminate()
            except Exception:
                pass

    async def _supervise(self) -> None:
        backoff = 1.0
        while not self._stopping:
            if not self.connected:
                await self._drop()
                if not await self._connect():
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)
                    continue
                backoff = 1.0
                try:
                    await invalidate_all_permissions_cache()
                except Exception as e:
                    logger.error(f"RBAC listener: cache invalidation after reconnect failed: {e}")
                logger.warning("RBAC listener reconnected; all permission caches invalidated (missed NOTIFYs)")
            try:
                await asyncio.wait_for(self._lost.wait(), timeout=WATCHDOG_INTERVAL_SECONDS)
                logger.warning("RBAC listener connection terminated; reconnecting")
                await self._drop()
            except asyncio.TimeoutError:
                try:
                    await asyncio.wait_for(self._conn.fetchval("SELECT 1"), timeout=PROBE_TIMEOUT_SECONDS)
                except Exception as e:
                    logger.warning(f"RBAC listener probe failed ({type(e).__name__}); reconnecting")
                    await self._drop()

    def _on_notification(
        self,
        connection: asyncpg.Connection,
        pid: int,
        channel: str,
        payload: str,
    ) -> None:
        """Handle PostgreSQL NOTIFY — runs in asyncpg's callback thread."""
        # Schedule the async handler on the event loop
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._handle_rbac_change(payload))
        except RuntimeError:
            logger.warning("No event loop for RBAC notification handler")

    async def _handle_rbac_change(self, payload: str) -> None:
        """Process RBAC change notification and invalidate appropriate caches."""
        try:
            data = json.loads(payload)
            table = data.get('table')
            op = data.get('op')

            if table == 'users' and op == 'ROLE_CHANGE':
                # User's role changed → invalidate that user's permission cache
                user_id = data.get('user_id')
                if user_id:
                    await invalidate_user_permissions_cache(str(user_id))
                    EventBus.publish_nowait(EventType.RBAC_USER_ROLE_CHANGED, {
                        "user_id": str(user_id),
                        "old_role_id": data.get("old_role_id"),
                        "new_role_id": data.get("new_role_id"),
                    })
                    logger.info(f"RBAC NOTIFY: user {user_id} role changed → cache invalidated")
                    # Broadcast to admin WebSocket clients
                    await ws_manager.broadcast("rbac.user.role_changed", {
                        "user_id": str(user_id),
                        "old_role_id": data.get("old_role_id"),
                        "new_role_id": data.get("new_role_id"),
                    })

            elif table == 'user_permissions':
                # User-level permission changed → invalidate that user
                user_id = data.get('user_id')
                if user_id:
                    await invalidate_user_permissions_cache(str(user_id))
                    event_name = "rbac.permission.granted" if op == 'INSERT' else "rbac.permission.revoked"
                    event = EventType.RBAC_PERMISSION_GRANTED if op == 'INSERT' else EventType.RBAC_PERMISSION_REVOKED
                    EventBus.publish_nowait(event, {"user_id": str(user_id), "source": "user_override"})
                    logger.debug(f"RBAC NOTIFY: user_permission {op} for {user_id}")
                    await ws_manager.broadcast(event_name, {
                        "user_id": str(user_id), "source": "user_override", "op": op,
                    })

            elif table in ('role_permissions', 'roles'):
                # Role-level change → invalidate all user caches (users inherit from roles)
                await invalidate_all_permissions_cache()
                if table == 'role_permissions':
                    event_name = "rbac.permission.granted" if op == 'INSERT' else "rbac.permission.revoked"
                    event = EventType.RBAC_PERMISSION_GRANTED if op == 'INSERT' else EventType.RBAC_PERMISSION_REVOKED
                    EventBus.publish_nowait(event, {"role_id": data.get("role_id"), "source": "role"})
                    await ws_manager.broadcast(event_name, {
                        "role_id": data.get("role_id"), "source": "role", "op": op,
                    })
                else:
                    EventBus.publish_nowait(EventType.RBAC_ROLE_UPDATED, {"role_id": data.get("role_id")})
                    await ws_manager.broadcast("rbac.role.updated", {
                        "role_id": data.get("role_id"), "op": op,
                    })
                logger.info(f"RBAC NOTIFY: {table} {op} → all permission caches invalidated")

        except json.JSONDecodeError:
            logger.warning(f"Invalid RBAC notification payload: {payload}")
        except Exception as e:
            logger.error(f"Error handling RBAC notification: {e}")


# Singleton instance
rbac_listener = RBACListener()
