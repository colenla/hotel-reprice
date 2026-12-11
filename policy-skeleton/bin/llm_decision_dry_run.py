#!/usr/bin/env python3
"""Collect inputs + validate LLM decision artifact. Default dry-run; writes forbidden unless
explicit --i-understand-this-writes-production AND --enable-writes (neither used this round).

Does NOT call a live LLM in this stub unless --artifact-json is provided (offline fixture /
precomputed artifact). Generating prices via fixed formulas is forbidden.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from skeleton.master_policy import MASTER_POLICY_VERSION, MASTER_POLICY_TEXT
from skeleton.llm_artifact import validate_llm_decision_artifact

SH = timezone(timedelta(hours=8))
OUT = ROOT / "logs"
ANCHOR = Path(__import__("os").environ.get("HOSTEX_ANCHOR_CSV", str(Path(__file__).resolve().parents[2] / "config" / "history" / "anchor_ledger.example.csv")))


def now_sh() -> str:
    return datetime.now(SH).strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai")


def collect_input_bundle(trigger: str) -> dict:
    """Readonly context for an LLM — no channel writes."""
    import csv
    anchors = []
    if ANCHOR.is_file():
        for r in csv.DictReader(open(ANCHOR, encoding="utf-8")):
            anchors.append({
                "stay_date": r["stay_date"],
                "room_type": r["room_type"],
                "P_monthly_or_temp_base": int(r["P_anchor"]),
                "source": "temp_freeze_ledger_22_30_acting_as_base_ref",
            })
    return {
        "collected_at": now_sh(),
        "master_policy_version": MASTER_POLICY_VERSION,
        "master_policy_text": MASTER_POLICY_TEXT,
        "trigger": trigger,
        "month_target": {"amount": 70000, "caliber": "room_fee_plus_platform_subsidy_no_commission", "guarantee": False},
        "pending_params": [
            "morning_restore_clock",
            "on_order_protection_duration",
            "morning_restore_vs_on_order_conflict_rule",
            "amplitude_cap",
            "authorized_date_window_beyond_temp_freeze",
        ],
        "base_ref_cells": anchors,
        "note": "Script does not invent P_proposed. Provide --artifact-json from LLM.",
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--trigger", default="manual_review",
                    choices=["morning_restore", "on_order", "future_discount_pass", "manual_review", "month_start_anchor_candidate"])
    ap.add_argument("--artifact-json", help="path to LLM decision artifact JSON")
    ap.add_argument("--enable-writes", action="store_true", help="FORBIDDEN unless paired with acknowledge flag")
    ap.add_argument("--i-understand-this-writes-production", action="store_true")
    ap.add_argument("--auth-date-lo", default="2026-11-22")
    ap.add_argument("--auth-date-hi", default="2026-11-30")
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)

    bundle = collect_input_bundle(args.trigger)
    (OUT / "last_llm_input_bundle.json").write_text(
        json.dumps(bundle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    write_path_armed = args.enable_writes and args.i_understand_this_writes_production
    if args.enable_writes and not args.i_understand_this_writes_production:
        print("WRITE_ACK_REQUIRED", file=sys.stderr)
        return 5
    if write_path_armed:
        print("WRITE_PATH_NOT_RUN_THIS_ROUND", file=sys.stderr)
        # still do not write
        write_path_armed = False

    if not args.artifact_json:
        # dry-run scaffold only
        summary = {
            "mode": "dry_run_input_only",
            "at": now_sh(),
            "trigger": args.trigger,
            "master_policy_version": MASTER_POLICY_VERSION,
            "write_attempted": False,
            "next": "supply --artifact-json with LLM output for validation",
        }
        (OUT / "last_llm_dry_run_summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(json.dumps(summary, ensure_ascii=False))
        return 0

    artifact = json.loads(Path(args.artifact_json).read_text(encoding="utf-8"))
    # force pending params if amplitude/window incomplete in artifact
    if not artifact.get("unauthorized_params"):
        # if write_allowed true but we know global pending, inject for safety when morning/on_order unprotected
        if artifact.get("write_allowed") and args.trigger in ("on_order", "future_discount_pass", "morning_restore"):
            # do not silently clear — validator will use artifact fields
            pass

    result = validate_llm_decision_artifact(
        artifact,
        authorized_date_lo=args.auth_date_lo,
        authorized_date_hi=args.auth_date_hi,
        protected_cells=set(),
    )
    out = {
        "mode": "dry_run_validate",
        "at": now_sh(),
        "ok": result.ok,
        "write_allowed": result.write_allowed,
        "errors": result.errors,
        "warnings": result.warnings,
        "write_attempted": False,
        "write_path_armed_but_suppressed": False,
    }
    (OUT / "last_llm_validation.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(out, ensure_ascii=False))
    return 0 if result.ok else 4


if __name__ == "__main__":
    raise SystemExit(main())
