"""M2 audience_filter: viewer targeting, [start, end) window checks, and overlap auditing."""

from .contracts import (
    ExperimentSchedule,
    FilterDecision,
    OverlapConflict,
    ScheduleAuditSummary,
    ScheduleValidationError,
    ViewerProfile,
)
from .service import AudienceFilterService

__all__ = [
    "AudienceFilterService",
    "ExperimentSchedule",
    "FilterDecision",
    "OverlapConflict",
    "ScheduleAuditSummary",
    "ScheduleValidationError",
    "ViewerProfile",
]
