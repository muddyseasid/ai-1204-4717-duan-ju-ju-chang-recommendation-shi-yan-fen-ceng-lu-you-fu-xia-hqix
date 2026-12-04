"""M5 sequential_eval: PIT CUPED covariates, Welford online variance, and mSPRT evaluation."""

from .contracts import (
    ArmSequentialStats,
    CUPEDBaselineSummary,
    EvalConfig,
    SequentialVerdict,
    WatchRecord,
    WelfordMoments,
)
from .service import SequentialEvalService

__all__ = [
    "ArmSequentialStats",
    "CUPEDBaselineSummary",
    "EvalConfig",
    "SequentialEvalService",
    "SequentialVerdict",
    "WatchRecord",
    "WelfordMoments",
]
