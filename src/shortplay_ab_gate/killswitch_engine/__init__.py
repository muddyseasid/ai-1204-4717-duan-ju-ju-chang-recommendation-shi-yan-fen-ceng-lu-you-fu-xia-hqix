"""M6 killswitch_engine: negative guardrail circuit breaker with optimistic locking and cache invalidation."""

from .contracts import (
    BreakerDecision,
    GuardrailThresholds,
    KillswitchState,
)
from .service import KillswitchService

__all__ = [
    "BreakerDecision",
    "GuardrailThresholds",
    "KillswitchService",
    "KillswitchState",
]
