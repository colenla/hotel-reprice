#!/usr/bin/env python3
"""Morning-of-stay restore-to-anchor entry SKELETON.

Master policy requires restoring that stay-date to monthly_anchor in the morning.
Clock is NOT approved (candidate 09:00 Asia/Shanghai — PENDING).
This script only builds an input bundle + optional artifact validation; never writes;
does not create routines.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from skeleton.master_policy import MASTER_POLICY_VERSION
from skeleton.llm_artifact import validate_llm_decision_artifact

SH = timezone(timedelta(hours=8))
OUT = ROOT / "logs"
CANDIDATE_CLOCK = "08:00"  # user confirmed 15:10; full engine in hostex-auto-reprice-2230


def now_sh() -> str:
    return datetime.now(SH).strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--as-of", help="YYYY-MM-DD stay date to restore; default today Shanghai")
    ap.add_argument("--artifact-json", help="LLM artifact that must set P_proposed=P_monthly_anchor")
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    as_of = args.as_of or datetime.now(SH).date().isoformat()
    bundle = {
        "at": now_sh(),
        "trigger": "morning_restore",
        "stay_date": as_of,
        "candidate_clock_asia_shanghai": CANDIDATE_CLOCK,
        "clock_status": "PENDING_USER_APPROVAL",
        "master_policy_version": MASTER_POLICY_VERSION,
        "conflict_pending": [
            "if on-order protection covers this stay_date, restore vs protection order UNDEFINEDINED",
            "on_order_protection_duration undefined",
        ],
        "routine": "NOT_CREATED",
        "write_attempted": False,
        "note": "Requires LLM artifact; script will not invent restore prices",
    }
    (OUT / "last_morning_restore_bundle.json").write_text(
        json.dumps(bundle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    if args.artifact_json:
        art = json.loads(Path(args.artifact_json).read_text(encoding="utf-8"))
        r = validate_llm_decision_artifact(art)
        print(json.dumps({"bundle": bundle, "validation_ok": r.ok, "errors": r.errors, "write_allowed": r.write_allowed}, ensure_ascii=False))
        return 0 if r.ok else 4
    print(json.dumps(bundle, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
