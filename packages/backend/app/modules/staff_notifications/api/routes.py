"""Staff notifications API (P8-6c): the caller's own notices only.

Every query is keyed by the authenticated user's id: there is no id of
another user to pass, and marking someone else's notice answers 404.
"""

from datetime import datetime
from typing import Any, Dict, List, Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.core.database import get_db_connection
from app.modules.auth.middleware.auth_middleware import get_current_user
from app.modules.staff_notifications import service
from app.modules.users.models.user import UserResponse

router = APIRouter(prefix="/staff/notifications", tags=["staff-notifications"])

NotificationKind = Literal["escalation_created", "request_assigned", "escalation_decided", "escalation_expired"]


class StaffNotification(BaseModel):
    id: UUID
    kind: NotificationKind
    service_request_id: Optional[UUID] = None
    payload: Dict[str, Any] = Field(default_factory=dict,
                                    description="reference, workflow_code, decision, actor_name, ...")
    created_at: datetime
    read_at: Optional[datetime] = None


class StaffNotificationPage(BaseModel):
    items: List[StaffNotification]
    total: int = Field(description="Notices matching the filter")
    unread: int = Field(description="Unread notices of the caller (bell badge)")


class UnreadCount(BaseModel):
    count: int


class MarkedRead(BaseModel):
    updated: int


@router.get("", response_model=StaffNotificationPage)
async def list_notifications(
    unread_only: bool = Query(False),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_db_connection),
):
    """The caller's notices, newest first."""
    return await service.list_for_user(db, current_user.id, unread_only=unread_only,
                                       limit=limit, offset=offset)


@router.get("/unread-count", response_model=UnreadCount)
async def unread_count(
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_db_connection),
):
    """Cheap count for the header bell (partial index on unread rows)."""
    return {"count": await service.unread_count(db, current_user.id)}


@router.post("/read-all", response_model=MarkedRead)
async def mark_all_read(
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_db_connection),
):
    return {"updated": await service.mark_all_read(db, current_user.id)}


@router.post("/{notification_id}/read", response_model=MarkedRead)
async def mark_read(
    notification_id: UUID,
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_db_connection),
):
    """404 for an unknown notice or one of another user (ids cannot be probed)."""
    if not await service.mark_read(db, current_user.id, notification_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notification not found")
    return {"updated": 1}
