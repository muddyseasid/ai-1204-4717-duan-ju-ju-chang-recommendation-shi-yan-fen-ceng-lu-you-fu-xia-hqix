"""M3 salt_router: deterministic salted hash routing with stale-cache invalidation."""

from .contracts import (
    BatchRoutingReport,
    RoutingContext,
    RoutingOutcome,
    RoutingRequest,
)
from .service import SaltRouterService

__all__ = [
    "BatchRoutingReport",
    "RoutingContext",
    "RoutingOutcome",
    "RoutingRequest",
    "SaltRouterService",
]
