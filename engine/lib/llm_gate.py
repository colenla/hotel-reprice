"""Bridge to isolation llm_artifact validator — no price invention."""
from __future__ import annotations

import os

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DESIGN = Path(
    os.environ.get("HOSTEX_POLICY_SKELETON", str(REPO_ROOT / "policy-skeleton"))
)
sys.path.insert(0, str(DESIGN))
from skeleton.llm_artifact import validate_llm_decision_artifact  # noqa: E402
from skeleton.master_policy import MASTER_POLICY_VERSION  # noqa: E402

from .date_scope import valid_stay_date


def validate(artifact: dict):
    # No date authorization bounds; keep the shared policy validator unchanged.
    result = validate_llm_decision_artifact(artifact)
    for cell in artifact.get("cells") or []:
        if isinstance(cell, dict) and not valid_stay_date(cell.get("stay_date")):
            result.errors.append(f"invalid_stay_date:{cell.get('stay_date')}")
    if result.errors:
        result.ok = result.write_allowed = False
    return result


def expected_policy() -> str:
    return MASTER_POLICY_VERSION
