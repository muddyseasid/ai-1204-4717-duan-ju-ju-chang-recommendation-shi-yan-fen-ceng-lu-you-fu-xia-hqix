"""Short-drama theater recommendation A/B layering router and killswitch engine."""

from .core.gate_store import GateStore, load_policy_config

__all__ = ["GateStore", "load_policy_config"]
__version__ = "0.1.0"
