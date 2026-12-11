#!/usr/bin/env python3
"""On-order decision entry — default dry-run.

New/modify: evaluate all stay nights (modify = union). Protection until next day 08:00.
Cancel: re-eval flag only — never auto discount.
Requires LLM artifact for any price proposal; no formula fill.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
DESIGN = Path(__import__("os").environ.get("HOSTEX_POLICY_SKELETON", str(Path(__file__).resolve().parents[2] / "policy-skeleton")))
sys.path.insert(0, str(DESIGN))

from skeleton.nights import expand_nights  # noqa: E402

from lib.apply_rules import build_cell_out, cancel_auto_discount_forbidden, formula_fill_forbidden, history_refs_for_date, in_write_window
from lib.constants import WRITE_DATE_HI, WRITE_DATE_LO
from lib.history_inputs import build_history_bundle
from lib.llm_gate import expected_policy, validate
from lib.protection import ProtectionStore, now_sh_dt
from lib.runtime_paths import reprice_logs, reprice_state
from lib.strategy_ledger import StrategyLedger

LOGS = reprice_logs()
STATE = reprice_state()
SH = timezone(timedelta(hours=8))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--event-json", required=True, help="path to event: kind, room_type, check_in/out before/after")
    ap.add_argument("--artifact-json")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--persist-protection", action="store_true")
    args = ap.parse_args()
    global LOGS, STATE
    LOGS = reprice_logs()
    STATE = reprice_state()
    LOGS.mkdir(parents=True, exist_ok=True)
    STATE.mkdir(parents=True, exist_ok=True)

    if args.live:
        print(json.dumps({"error": "LIVE_NOT_ENABLED", "channel_post": False}, ensure_ascii=False), file=sys.stderr)
        return 5

    ev = json.loads(Path(args.event_json).read_text(encoding="utf-8"))
    kind = ev.get("kind")  # new | date_change | cancelled | status_change
    rt = ev["room_type"]
    event_id = ev.get("event_id") or ev.get("stay_key") or "anon"

    nights: list[str] = []
    if kind == "new":
        nights = expand_nights(ev["check_in"], ev["check_out"])
    elif kind == "date_change":
        before = expand_nights(ev["check_in_before"], ev["check_out_before"])
        after = expand_nights(ev["check_in"], ev["check_out"])
        nights = sorted(set(before) | set(after))
    elif kind == "cancelled":
        nights = expand_nights(ev.get("check_in_before") or ev["check_in"], ev.get("check_out_before") or ev["check_out"])
    else:
        nights = expand_nights(ev["check_in"], ev["check_out"])

    nights_in_window = [d for d in nights if in_write_window(d)]
    hist = build_history_bundle()
    ledger = StrategyLedger(STATE / "strategy_ledger_v1.json").load()
    if not ledger.data.get("cells"):
        ledger.seed_from_freeze_if_empty()
        ledger.save()
    prot = ProtectionStore(STATE / "protection_windows.json").load()

    if kind == "cancelled":
        summary = {
            "mode": "on_order_dry_run",
            "kind": kind,
            "nights_eval": nights,
            "nights_in_window": nights_in_window,
            "action": cancel_auto_discount_forbidden(),
            "would_write": False,
            "channel_post": False,
            "suggestions": [
                {
                    "stay_date": d,
                    "room_type": rt,
                    "P_suggested": None,
                    "reason": "cancel_re_eval_only_no_auto_discount",
                    "would_write": False,
                }
                for d in nights_in_window
            ],
        }
        (LOGS / "last_on_order.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
        print(json.dumps(summary, ensure_ascii=False))
        return 0

    # mark protection (dry unless persist)
    marked = prot.mark_on_order(
        nights_in_window,
        rt,
        event_id=str(event_id),
        event_at=now_sh_dt(),
        dry_run=not args.persist_protection,
    )

    artifact = None
    vres = None
    if args.artifact_json:
        artifact = json.loads(Path(args.artifact_json).read_text(encoding="utf-8"))
        vres = validate(artifact)
    else:
        # refuse formula
        summary = {
            "mode": "on_order_dry_run",
            "kind": kind,
            "master_policy_version": expected_policy(),
            "nights_eval": nights,
            "nights_in_window": nights_in_window,
            "protection_windows": marked,
            "would_write": False,
            "refuse": ["missing_llm_artifact", formula_fill_forbidden()],
            "history_ok": hist["has_minimum_history_for_window"],
            "channel_post": False,
            "suggestions": [
                {
                    "stay_date": d,
                    "room_type": rt,
                    "P_current_strategy": (ledger.get(d, rt) or {}).get("P_strategy"),
                    "P_suggested": None,
                    "reason": "hold_awaiting_llm",
                    "would_write": False,
                    "outside_window": not in_write_window(d),
                }
                for d in nights
            ],
        }
        (LOGS / "last_on_order.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
        print(json.dumps(summary, ensure_ascii=False))
        return 0

    suggestions = []
    for c in artifact.get("cells") or []:
        ds, rt_c, P = c.get("stay_date"), c.get("room_type"), c.get("P_proposed")
        if ds is None or rt_c is None or P is None:
            suggestions.append({"refuse": "cell_incomplete", "cell": c})
            continue
        if not in_write_window(ds):
            suggestions.append({
                "stay_date": ds, "room_type": rt_c, "would_write": False, "reason": "invalid_stay_date",
            })
            continue
        ok = bool(vres and vres.ok and artifact.get("write_allowed") and hist["has_minimum_history_for_window"])
        suggestions.append({
            "stay_date": ds,
            "room_type": rt_c,
            "P_current_strategy": (ledger.get(ds, rt_c) or {}).get("P_strategy"),
            "P_suggested": int(P),
            "channel_plan": build_cell_out(ds, rt_c, int(P), "on_order_llm")["channel_plan"],
            "reason": "on_order_llm",
            "would_write_channels": False,
            "ledger_ready": ok,
            "protection": next((m for m in marked if m["stay_date"] == ds and m["room_type"] == rt_c), None),
        })

    summary = {
        "mode": "on_order_dry_run",
        "kind": kind,
        "master_policy_version": expected_policy(),
        "weekday_listing_refs_by_night": {d: history_refs_for_date(hist, d, [rt]) for d in nights_in_window},
        "do_not_compare_contract_yingde_to_listing_P": True,
        "artifact_ok": bool(vres and vres.ok),
        "artifact_errors": vres.errors if vres else [],
        "nights_eval": nights,
        "nights_in_window": nights_in_window,
        "protection_windows": marked,
        "suggestions": suggestions,
        "channel_post": False,
        "write_window": [WRITE_DATE_LO, WRITE_DATE_HI],
    }
    (LOGS / "last_on_order.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
