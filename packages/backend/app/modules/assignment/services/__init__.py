"""
Assignment Services - dispatch (rules, then multi-criteria scoring).
Service-request state changes go through
app.modules.service_requests.services.request_transitions.
"""

from app.modules.assignment.services.auto_assignment_service import (
    AutoAssignmentService,
    get_auto_assignment_service,
)
from app.modules.assignment.services.rules_engine import (
    RulesEngine,
    get_rules_engine,
)

__all__ = [
    "AutoAssignmentService",
    "get_auto_assignment_service",
    "RulesEngine",
    "get_rules_engine",
]
