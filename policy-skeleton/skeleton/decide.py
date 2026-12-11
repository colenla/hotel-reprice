"""Apply / interpret validated LLM artifact — never invent P_proposed.

Inventory etc. may be attached as context features for the model input builder
elsewhere; this module does not apply fixed % discounts.
"""
from __future__ import annotations
from .llm_artifact import validate_llm_decision_artifact, ValidationResult
from .policy_types import ApprovedTargetCell, LiveChannelPrice


def reconcile_action(
    *,
    target: ApprovedTargetCell,
    live: LiveChannelPrice | None,
    min_step: int = 20,
) -> str:
    """Readonly reconcile hint vs strategy_final — does not write."""
    if live is None:
        return "missing_live"
    if abs(live.P_live - target.P_target) < min_step:
        return "on_strategy_target"
    return "drift_from_strategy_target"


def gate_channel_writes(artifact: dict, **validator_kwargs) -> ValidationResult:
    return validate_llm_decision_artifact(artifact, **validator_kwargs)
