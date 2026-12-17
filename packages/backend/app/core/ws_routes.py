"""
WebSocket Routes — Admin real-time notifications

Endpoint: ws://host/ws/admin — the JWT travels in the Sec-WebSocket-Protocol
header (the ?token= query form was removed: it leaked tokens into logs).
Only active admin / supervisor accounts can connect; role, status and the
mandatory-password-change flag are re-read from the database, never trusted
from the token claims (a demoted or suspended admin keeps a valid JWT until
it expires).
"""
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from loguru import logger

from app.core.ws_manager import ws_manager

router = APIRouter()


def is_ws_admin_allowed(role: str | None, status: str | None, password_must_change: bool | None,
                        role_code: str | None) -> bool:
    """Admin-channel gate, evaluated on database values only."""
    if status != "active" or password_must_change:
        return False
    if role == "admin":
        return True
    # Supervisors have role=agent and a supervisor_* role code.
    return role == "agent" and bool(role_code) and role_code.startswith("supervisor")


@router.websocket("/ws/admin")
async def ws_admin_endpoint(websocket: WebSocket):
    """
    WebSocket endpoint for admin real-time notifications.

    Authentication: Sec-WebSocket-Protocol header carrying the JWT.

    Events broadcasted:
        - rbac.permission.granted/revoked
        - rbac.role.updated/created/deleted
        - rbac.user.role_changed
        - rbac.agent.deactivated
    """
    ws_protocol_token = None
    for protocol in websocket.headers.get("sec-websocket-protocol", "").split(","):
        p = protocol.strip()
        if p and p != "websocket":
            ws_protocol_token = p
            break

    if not ws_protocol_token:
        await websocket.close(code=4001, reason="no_token")
        return

    user_id = None
    try:
        from app.modules.auth.services.auth_service import get_auth_service
        from app.database.connection import db_manager

        claims = await get_auth_service().validate_access_token(ws_protocol_token)
        if not claims:
            await websocket.close(code=4001, reason="invalid_token")
            return

        user_id = str(claims.get("sub", ""))
        if not user_id:
            await websocket.close(code=4001, reason="no_user_id")
            return

        async with db_manager.get_connection() as conn:
            row = await conn.fetchrow(
                """
                SELECT u.role::text AS role, u.status::text AS status,
                       u.password_must_change, r.code AS role_code
                FROM users u LEFT JOIN roles r ON r.id = u.role_id
                WHERE u.id = $1::uuid
                """,
                user_id,
            )
        if not row or not is_ws_admin_allowed(
            row["role"], row["status"], row["password_must_change"], row["role_code"]
        ):
            await websocket.close(code=4003, reason="admin_only")
            return

    except Exception as e:
        logger.warning(f"WS auth failed: {e}")
        await websocket.close(code=4001, reason="auth_error")
        return

    # Echo the subprotocol, as the WebSocket handshake requires.
    await websocket.accept(subprotocol=ws_protocol_token)
    await ws_manager.connect(websocket, user_id, already_accepted=True)

    try:
        # Keep connection alive — client sends pings, we echo pongs
        while True:
            data = await websocket.receive_text()
            if data == "ping":
                await websocket.send_text("pong")
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.debug(f"WS error for {user_id}: {e}")
    finally:
        await ws_manager.disconnect(user_id)
