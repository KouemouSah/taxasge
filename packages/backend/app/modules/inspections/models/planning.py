"""Field control planning — request models (phase M7). Strict: unknown
fields are refused (extra='forbid')."""

from datetime import date
from typing import List, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PlanDraftGenerate(_Strict):
    """Generate (or return) the proposal of a site and week."""
    week_start: Optional[date] = Field(None, description="Any day of the week; default next week")
    entity_location_id: Optional[UUID] = None
    regenerate: bool = False


class PlanItemUpdate(_Strict):
    """Move / reorder / remove / restore one company of a draft."""
    agent_id: Optional[UUID] = None
    planned_date: Optional[date] = None
    planned_order: Optional[int] = Field(None, ge=1, le=500)
    removed: Optional[bool] = None
    clear_assignment: bool = False

    @model_validator(mode="after")
    def _something(self):
        if (self.agent_id is None and self.planned_date is None and self.planned_order is None
                and self.removed is None and not self.clear_assignment):
            raise ValueError("Nothing to update")
        if self.clear_assignment and (self.agent_id or self.planned_date):
            raise ValueError("clear_assignment excludes agent_id / planned_date")
        return self


class PlanItemAdd(_Strict):
    license_id: UUID
    agent_id: Optional[UUID] = None
    planned_date: Optional[date] = None


class AbsenceCreate(_Strict):
    agent_id: UUID
    date_from: date
    date_to: date
    reason: Literal["leave", "sick", "training", "mission", "other"] = "leave"
    notes: Optional[str] = Field(None, max_length=500)

    @model_validator(mode="after")
    def _range(self):
        if self.date_to < self.date_from:
            raise ValueError("date_to must be on or after date_from")
        if (self.date_to - self.date_from).days > 366:
            raise ValueError("An absence cannot exceed one year")
        return self


Recurrence = Literal["daily", "weekly", "biweekly", "monthly"]


class MissionTemplateBase(_Strict):
    name: str = Field(..., min_length=3, max_length=200)
    recurrence: Recurrence
    day_of_week: Optional[int] = Field(None, ge=0, le=6, description="0 = Monday")
    day_of_month: Optional[int] = Field(None, ge=1, le=28)
    anchor_date: Optional[date] = Field(None, description="Biweekly: first week of the cycle")
    zone_ids: Optional[List[UUID]] = Field(None, max_length=50)
    default_agent_ids: Optional[List[UUID]] = Field(None, max_length=50)
    target_inspections_per_agent: int = Field(10, ge=1, le=100)
    notes: Optional[str] = Field(None, max_length=1000)


def _check_recurrence(rec, dow, dom):
    if rec in ("weekly", "biweekly") and dow is None:
        raise ValueError("day_of_week is required for weekly/biweekly")
    if rec == "monthly" and dom is None:
        raise ValueError("day_of_month is required for monthly")


class MissionTemplateCreate(MissionTemplateBase):
    @model_validator(mode="after")
    def _rec(self):
        _check_recurrence(self.recurrence, self.day_of_week, self.day_of_month)
        return self


class MissionTemplateUpdate(_Strict):
    """Partial update; the merged result is validated again by the route."""
    name: Optional[str] = Field(None, min_length=3, max_length=200)
    recurrence: Optional[Recurrence] = None
    day_of_week: Optional[int] = Field(None, ge=0, le=6)
    day_of_month: Optional[int] = Field(None, ge=1, le=28)
    anchor_date: Optional[date] = None
    zone_ids: Optional[List[UUID]] = Field(None, max_length=50)
    default_agent_ids: Optional[List[UUID]] = Field(None, max_length=50)
    target_inspections_per_agent: Optional[int] = Field(None, ge=1, le=100)
    notes: Optional[str] = Field(None, max_length=1000)
    is_active: Optional[bool] = None
