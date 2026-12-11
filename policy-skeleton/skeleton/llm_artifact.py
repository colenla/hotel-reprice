"""Validate LLM decision artifacts. Does not invent prices."""
from __future__ import annotations
from dataclasses import dataclass, field
from typing import Any
from .master_policy import MASTER_POLICY_VERSION, gate_ok


REQUIRED_TOP = (
    "decision_id",
    "created_at",
    "master_policy_version",
    "trigger",
    "cells",
    "constraints_ack",
    "write_allowed",
)


@dataclass
class ValidationResult:
    ok: bool
    write_allowed: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def validate_llm_decision_artifact(
    artifact: dict[str, Any],
    *,
    authorized_date_lo: str | None = None,
    authorized_date_hi: str | None = None,
    max_abs_delta_vs_previous: int | None = None,
    protected_cells: set[tuple[str, str]] | None = None,
) -> ValidationResult:
    errors: list[str] = []
    warnings: list[str] = []

    for k in REQUIRED_TOP:
        if k not in artifact:
            errors.append(f"missing_field:{k}")

    if errors:
        return ValidationResult(False, False, errors, warnings)

    if not gate_ok(str(artifact.get("master_policy_version"))):
        errors.append("master_policy_version_mismatch")

    trigger = artifact.get("trigger")
    if trigger not in {
        "morning_restore",
        "morning_history_recompute",  # user 15:10: 8:00 history LLM recompute (not blind anchor paste)
        "on_order",
        "future_discount_pass",
        "manual_review",
        "month_start_anchor_candidate",
    }:
        errors.append(f"bad_trigger:{trigger}")

    ack = artifact.get("constraints_ack") or {}
    for key in ("morning_restore", "future_discount", "on_order_protection"):
        if key not in ack:
            warnings.append(f"constraints_ack_missing:{key}")

    cells = artifact.get("cells")
    if not isinstance(cells, list) or not cells:
        errors.append("cells_empty")
        cells = []

    protected = protected_cells or set()
    # also merge artifact-declared protections
    for item in artifact.get("on_order_protected_cells") or []:
        if isinstance(item, dict) and item.get("room_type") and item.get("stay_date"):
            protected.add((item["room_type"], item["stay_date"]))

    unauthorized = artifact.get("unauthorized_params") or []
    write_flag = bool(artifact.get("write_allowed"))

    if unauthorized and write_flag:
        errors.append("write_allowed_true_but_unauthorized_params_present")

    for c in cells:
        if not isinstance(c, dict):
            errors.append("cell_not_object")
            continue
        for ck in ("room_type", "stay_date", "P_proposed"):
            if ck not in c:
                errors.append(f"cell_missing:{ck}")
        ds = c.get("stay_date")
        rt = c.get("room_type")
        if authorized_date_lo and ds and ds < authorized_date_lo:
            errors.append(f"date_before_auth_window:{ds}")
        if authorized_date_hi and ds and ds > authorized_date_hi:
            errors.append(f"date_after_auth_window:{ds}")
        if (rt, ds) in protected and trigger == "future_discount_pass":
            # future discount must not override on-order protection
            errors.append(f"future_discount_hits_protected:{rt}:{ds}")
        if trigger == "morning_restore":
            # legacy literal restore-to-anchor trigger
            if "P_monthly_anchor" in c and c.get("P_proposed") != c.get("P_monthly_anchor"):
                errors.append(f"morning_restore_not_equal_anchor:{rt}:{ds}")
        # morning_history_recompute: P_proposed is LLM history recompute; take-higher applied outside validator
        prev = c.get("P_previous_target")
        prop = c.get("P_proposed")
        if (
            max_abs_delta_vs_previous is not None
            and prev is not None
            and prop is not None
            and abs(int(prop) - int(prev)) > max_abs_delta_vs_previous
        ):
            errors.append(f"delta_cap_exceeded:{rt}:{ds}")

    # Script must not accept artifacts that look like formula stubs without model id
    if not artifact.get("model_id") and trigger != "month_start_anchor_candidate":
        warnings.append("missing_model_id")

    ok = not errors
    write_allowed = ok and write_flag and not unauthorized
    return ValidationResult(ok=ok, write_allowed=write_allowed, errors=errors, warnings=warnings)
