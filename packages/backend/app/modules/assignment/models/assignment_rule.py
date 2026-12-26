"""
Assignment Rule Models - Pydantic schemas for assignment rules

Based on DATABASE_SCHEMA_REFERENCE.md (2026-01-18):
- Table: assignment_rules
- Uses rule_status_enum (active, inactive, draft, archived)
- JSONB columns: conditions, actions
"""

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from typing import Optional, Dict, Any, List, Literal
from datetime import datetime
from uuid import UUID
from enum import Enum


class RuleStatus(str, Enum):
    """Rule status enum - aligned with rule_status_enum in DB"""
    ACTIVE = "active"
    INACTIVE = "inactive"
    DRAFT = "draft"
    ARCHIVED = "archived"


class RuleConditions(BaseModel):
    """Keys the rules engine evaluates (rules_engine._evaluate_rule).

    Any other key would be stored and silently ignored, so it is refused
    (P8-3b: the former treasury keys payment_methods / payment_types /
    has_penalties were never fed to the engine by any dispatcher).
    """
    model_config = ConfigDict(extra="forbid")

    item_types: Optional[List[str]] = Field(None, min_length=1, description="Workflow codes the rule applies to")
    min_amount: Optional[float] = Field(None, ge=0)
    max_amount: Optional[float] = Field(None, ge=0)
    min_priority: Optional[int] = Field(None, ge=1, le=10)
    entity_location_id: Optional[UUID] = Field(None, description="Site (entity_locations.id) the rule is limited to")

    @model_validator(mode="after")
    def _amount_range(self) -> "RuleConditions":
        if self.min_amount is not None and self.max_amount is not None and self.min_amount > self.max_amount:
            raise ValueError("min_amount must not exceed max_amount")
        return self


class RuleActions(BaseModel):
    """Keys the rules engine applies (rules_engine._apply_rule_actions)."""
    model_config = ConfigDict(extra="forbid")

    selection_strategy: Optional[Literal["load_balance", "round_robin", "specialization"]] = None
    specializations: Optional[List[str]] = Field(None, min_length=1)
    max_workload_pct: Optional[float] = Field(None, gt=0, le=100)


def _clean(model: type, value: Dict[str, Any]) -> Dict[str, Any]:
    return model.model_validate(value).model_dump(mode="json", exclude_none=True)


class AssignmentRuleCreate(BaseModel):
    """Create assignment rule request - aligned with assignment_rules table"""
    name: str = Field(..., min_length=1, max_length=200)
    description: Optional[str] = None
    entity_type: Optional[str] = Field(
        None, max_length=50,
        description="Ignored: derived from entities.entity_type of entity_id (P8-3b)",
    )
    entity_id: Optional[str] = Field(
        None, max_length=100,
        description="Owning entity CODE (entities.code); null = global rule (admin only)",
    )
    conditions: Dict[str, Any] = Field(
        default_factory=dict, description="JSONB conditions for rule matching (empty = every file of the entity)"
    )
    actions: Dict[str, Any] = Field(..., description="JSONB actions to execute (at least one)")
    priority: int = Field(default=50, ge=1, le=100, description="Rule priority (higher = more important)")
    status: RuleStatus = Field(default=RuleStatus.DRAFT, description="Rule status")

    @field_validator("conditions")
    @classmethod
    def _conditions_known(cls, value: Dict[str, Any]) -> Dict[str, Any]:
        return _clean(RuleConditions, value)

    @field_validator("actions")
    @classmethod
    def _actions_not_empty(cls, value: Dict[str, Any]) -> Dict[str, Any]:
        value = _clean(RuleActions, value)
        if not value:
            raise ValueError("a rule needs at least one action")
        return value


class AssignmentRuleUpdate(BaseModel):
    """Update assignment rule request"""
    name: Optional[str] = Field(None, min_length=1, max_length=200)
    description: Optional[str] = None
    entity_type: Optional[str] = Field(None, max_length=50, description="Ignored: derived from entity_id")
    entity_id: Optional[str] = Field(None, max_length=100, description="Owning entity CODE")
    conditions: Optional[Dict[str, Any]] = None
    actions: Optional[Dict[str, Any]] = None
    priority: Optional[int] = Field(None, ge=1, le=100)
    status: Optional[RuleStatus] = None

    @field_validator("conditions")
    @classmethod
    def _conditions_known(cls, value: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        return None if value is None else _clean(RuleConditions, value)

    @field_validator("actions")
    @classmethod
    def _actions_not_empty(cls, value: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if value is None:
            return None
        value = _clean(RuleActions, value)
        if not value:
            raise ValueError("a rule needs at least one action")
        return value


class AssignmentRule(BaseModel):
    """Assignment rule response model - aligned with assignment_rules table"""
    id: UUID
    name: str
    description: Optional[str] = None
    entity_type: str
    entity_id: Optional[str] = None
    conditions: Dict[str, Any] = Field(default_factory=dict)
    actions: Dict[str, Any] = Field(default_factory=dict)
    priority: int = 50
    status: RuleStatus = RuleStatus.DRAFT
    # Statistics
    times_applied: int = 0
    times_matched: int = 0
    successful_assignments: int = 0
    failed_assignments: int = 0
    success_rate: float = 0.0
    last_applied_at: Optional[datetime] = None
    # Audit
    created_by: UUID
    created_at: datetime
    updated_at: Optional[datetime] = None
    updated_by: Optional[UUID] = None

    class Config:
        from_attributes = True


class RuleMatchResult(BaseModel):
    """Result of rule matching evaluation"""
    rule_id: UUID
    rule_name: str
    matched: bool
    score: float = 0.0
    actions: Dict[str, Any] = Field(default_factory=dict)
    reason: Optional[str] = None
