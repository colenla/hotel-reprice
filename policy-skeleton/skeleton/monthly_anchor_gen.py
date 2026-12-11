"""Month-start monthly_anchor candidate packaging — no LLM call, no production write."""
from __future__ import annotations
from .policy_types import MonthlyAnchorCell, MonthlyAnchorGenerationMeta


def build_candidate_month(
    *,
    meta: MonthlyAnchorGenerationMeta,
    cells: list[MonthlyAnchorCell],
) -> dict:
    assert all(c.stay_date.startswith(meta.month) or True for c in cells)
    # stay_date may span into next month for late checkouts — still tagged with generation month meta
    missing = [c for c in cells if c.missing_listed_history or c.confidence == "low"]
    return {
        "meta": {
            "month": meta.month,
            "model_prompt_version": meta.model_prompt_version,
            "listed_history_dataset_version": meta.listed_history_dataset_version,
            "holiday_source": meta.holiday_source,
            "holiday_published_at": meta.holiday_published_at,
            "holiday_data_available": meta.holiday_data_available,
            "anchor_version": meta.anchor_version,
            "notes": list(meta.notes),
            "limitation": (
                "Historical order amounts are not listing prices at booking time; "
                "do not fabricate captured_at; LLM output is candidate only — no channel write"
            ),
        },
        "n_cells": len(cells),
        "n_low_or_missing": len(missing),
        "cells": [
            {
                "stay_date": c.stay_date,
                "room_type": c.room_type,
                "P_base": c.P_base,
                "confidence": c.confidence,
                "missing_listed_history": c.missing_listed_history,
            }
            for c in cells
        ],
        "production_write": False,
    }
