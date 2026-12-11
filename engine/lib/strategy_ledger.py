"""Versioned strategy_final / current_approved_target ledger.

Readonly reconcile elsewhere must chase strategy_final here — never mechanical
repair to monthly_anchor without LLM.
"""
from __future__ import annotations

import csv
import json
from copy import deepcopy
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

from .date_scope import valid_stay_date
from .constants import ANCHOR_CSV, WRITE_DATE_HI, WRITE_DATE_LO

SH = timezone(timedelta(hours=8))


def now_sh() -> str:
    return datetime.now(SH).strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai")


def cell_key(stay_date: str, room_type: str) -> str:
    return f"{stay_date}|{room_type}"


class StrategyLedger:
    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, Any] = {
            "version": 0,
            "updated_at": None,
            "write_window": [WRITE_DATE_LO, WRITE_DATE_HI],
            "cells": {},  # key -> {P_strategy, P_monthly_or_temp_base, source, decision_id, updated_at}
            "history": [],  # append-only version bumps
        }

    def load(self) -> "StrategyLedger":
        if self.path.is_file():
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        # Metadata only: do not mutate the live ledger during deployment.
        self.data["write_window"] = [WRITE_DATE_LO, WRITE_DATE_HI]
        return self

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        from .durable_json import atomic_write_json
        atomic_write_json(self.path, self.data)

    def seed_from_freeze_if_empty(self) -> int:
        if self.data.get("cells"):
            return 0
        n = 0
        with open(ANCHOR_CSV, encoding="utf-8") as f:
            for r in csv.DictReader(f):
                ds, rt = r["stay_date"], r["room_type"]
                if not (valid_stay_date(ds)):
                    continue
                P = int(r["P_anchor"])
                self.data["cells"][cell_key(ds, rt)] = {
                    "stay_date": ds,
                    "room_type": rt,
                    "P_strategy": P,
                    "P_monthly_or_temp_base": P,
                    "source": "seed_from_temp_freeze_ledger_postwrite",
                    "decision_id": None,
                    "updated_at": now_sh(),
                }
                n += 1
        self.data["version"] = 1
        self.data["updated_at"] = now_sh()
        self.data["history"].append({
            "version": 1,
            "at": now_sh(),
            "reason": "seed_freeze_as_initial_strategy_final",
            "n_cells": n,
        })
        return n

    def missing_bases(self, cells: list[dict]) -> list[str]:
        """No borrowed November anchor for a new date/month. An existing dated
        strategy/monthly-or-temp base must come from the separate LLM workflow.
        This is a data prerequisite, never a request for extra date authorization.
        """
        return sorted({cell_key(c["stay_date"], c["room_type"]) for c in cells
                       if (self.get(c["stay_date"], c["room_type"]) or {}).get("P_strategy") is None})

    def get(self, stay_date: str, room_type: str) -> dict | None:
        return self.data["cells"].get(cell_key(stay_date, room_type))

    def apply_decision(
        self,
        *,
        cells: list[dict],
        decision_id: str,
        reason: str,
        dry_run: bool = True,
    ) -> dict:
        """Apply validated LLM cells into strategy_final. dry_run=True does not persist."""
        proposed = []
        new_cells = deepcopy(self.data["cells"])
        for c in cells:
            ds, rt, P = c["stay_date"], c["room_type"], int(c["P_proposed"])
            if not (valid_stay_date(ds)):
                proposed.append({"stay_date": ds, "room_type": rt, "rejected": "invalid_stay_date"})
                continue
            prev = new_cells.get(cell_key(ds, rt), {})
            entry = {
                "stay_date": ds,
                "room_type": rt,
                "P_strategy": P,
                "P_monthly_or_temp_base": prev.get("P_monthly_or_temp_base", P),
                "P_previous_strategy": prev.get("P_strategy"),
                "source": reason,
                "decision_id": decision_id,
                "updated_at": now_sh(),
                "channel_plan": c.get("channel_plan"),
            }
            new_cells[cell_key(ds, rt)] = entry
            proposed.append(entry)
        if dry_run:
            return {
                "dry_run": True,
                "would_bump_to_version": self.data["version"] + 1,
                "cells": proposed,
                "persisted": False,
            }
        self.data["cells"] = new_cells
        self.data["version"] = int(self.data["version"]) + 1
        self.data["updated_at"] = now_sh()
        self.data["history"].append({
            "version": self.data["version"],
            "at": now_sh(),
            "reason": reason,
            "decision_id": decision_id,
            "n_cells": len(proposed),
        })
        self.save()
        return {"dry_run": False, "version": self.data["version"], "cells": proposed, "persisted": True}
