"""Conflict helpers under master policy."""
from __future__ import annotations


def mechanical_repair_forbidden_under_master_policy() -> str:
    return (
        "FORBIDDEN_UNDER_MASTER_POLICY: mechanical |Δ| repair without LLM decision artifact "
        "(platform 9/18 should be readonly)"
    )


def future_discount_vs_on_order(protected: bool, is_future_discount: bool) -> str | None:
    if is_future_discount and protected:
        return "BLOCK: future discount must not override on-order protection (threshold TBD)"
    return None
