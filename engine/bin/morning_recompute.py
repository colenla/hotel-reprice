#!/usr/bin/env python3
"""Morning 08:00 Asia/Shanghai recompute entry — default dry-run, no POST.

Window (t228u/t229u): restore today to the ledger monthly base
(P_monthly_or_temp_base), then volume-markdown only the next 2–3 stay dates
(default 3). Today is never marked down if already above base. Inventory
take-higher / LLM uplift today only if leftover decreased. This entry never POSTs.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lib.apply_rules import (
    build_cell_out,
    history_refs_for_date,
    in_write_window,
    plan_morning_window,
)
from lib.constants import MORNING_CLOCK, MORNING_FUTURE_DAYS, WRITE_DATE_HI, WRITE_DATE_LO
from lib.history_inputs import build_history_bundle
from lib.llm_gate import expected_policy, validate
from lib.protection import ProtectionStore, now_sh_dt
from lib.runtime_paths import reprice_logs, reprice_state
from lib.strategy_ledger import StrategyLedger

SH = timezone(timedelta(hours=8))
STATE = reprice_state()
LOGS = reprice_logs()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--as-of", help="YYYY-MM-DD stay date to recompute (default: today Shanghai)")
    ap.add_argument("--future-days", type=int, default=MORNING_FUTURE_DAYS,
                    help="Future volume-markdown days in {2,3}; default 3")
    ap.add_argument("--artifact-json", help="LLM decision artifact path (optional; clamped to morning rules)")
    ap.add_argument("--inventory-before-json", help='{"room_type": available_int, ...} baseline')
    ap.add_argument("--inventory-now-json", help='{"room_type": available_int, ...} current')
    ap.add_argument("--live", action="store_true", help="FORBIDDEN until acceptance; still no POST this binary")
    ap.add_argument("--persist-ledger", action="store_true", help="persist strategy ledger (still no channel POST)")
    args = ap.parse_args()
    global LOGS, STATE
    LOGS = reprice_logs()
    STATE = reprice_state()
    LOGS.mkdir(parents=True, exist_ok=True)
    STATE.mkdir(parents=True, exist_ok=True)

    if args.live:
        print(json.dumps({
            "error": "LIVE_NOT_ENABLED",
            "message": "Acceptance required; this entry never POSTs channel prices. Refuse --live.",
        }, ensure_ascii=False), file=sys.stderr)
        return 5

    as_of = args.as_of or now_sh_dt().date().isoformat()
    ledger = StrategyLedger(STATE / "strategy_ledger_v1.json").load()
    if not ledger.data.get("cells"):
        ledger.seed_from_freeze_if_empty()
        ledger.save()
    prot = ProtectionStore(STATE / "protection_windows.json").load()
    hist = build_history_bundle(as_of)

    inv_before = json.loads(Path(args.inventory_before_json).read_text()) if args.inventory_before_json else {}
    inv_now = json.loads(Path(args.inventory_now_json).read_text()) if args.inventory_now_json else {}

    # Protection must be expired for morning recompute of this stay_date cells
    clock_note = {
        "morning_clock": MORNING_CLOCK,
        "timezone": "Asia/Shanghai",
        "as_of_stay_date": as_of,
        "in_write_window": in_write_window(as_of),
    }

    as_of_morning = datetime.combine(date.fromisoformat(as_of), time(8, 0), tzinfo=SH)

    artifact = None
    vres = None
    if args.artifact_json:
        artifact = json.loads(Path(args.artifact_json).read_text(encoding="utf-8"))
        vres = validate(artifact)

    room_types = sorted({
        c["room_type"] for c in ledger.data["cells"].values() if c["stay_date"] == as_of
    })
    if not room_types and in_write_window(as_of):
        room_types = sorted({c["room_type"] for c in ledger.data["cells"].values()})

    llm_by_cell = {}
    if artifact and isinstance(artifact.get("cells"), list):
        for c in artifact["cells"]:
            if c.get("stay_date") and c.get("room_type") is not None and c.get("P_proposed") is not None:
                llm_by_cell[(c["stay_date"], c["room_type"])] = int(c["P_proposed"])

    plan = plan_morning_window(
        as_of=as_of,
        get_cell=ledger.get,
        room_types=room_types,
        future_days=args.future_days,
        protection_active=lambda ds, rt: prot.active(ds, rt, as_of=as_of_morning),
        inv_before=inv_before,
        inv_now=inv_now,
        history_bundle=hist,
        llm_by_cell=llm_by_cell,
    )
    results = []
    for row in plan["results"]:
        P_sugg = row.get("P_suggested")
        # This entry never POSTs; ledger persist still requires --persist-ledger.
        out = {
            "stay_date": row["stay_date"],
            "room_type": row["room_type"],
            "role": row.get("role"),
            "k": row.get("k"),
            "P_current_strategy": row.get("P_current_strategy"),
            "P_monthly_or_temp_base": row.get("P_monthly_or_temp_base"),
            "P_hist_listing": row.get("P_hist_listing"),
            "P_suggested": P_sugg,
            "reason": row.get("reason"),
            "take_higher_applied": row.get("take_higher_applied"),
            "would_write": bool(row.get("would_write")),
            "would_write_channels": False,
            "would_update_ledger": bool(row.get("would_write")) and args.persist_ledger,
            "protection_until": row.get("protection_until"),
            "channel_plan": build_cell_out(row["stay_date"], row["room_type"], int(P_sugg), row.get("reason") or "")["channel_plan"]
            if P_sugg is not None
            else None,
        }
        results.append(out)

    summary = {
        "mode": "morning_recompute_dry_run",
        "master_policy_version": expected_policy(),
        "clock": clock_note,
        "future_days": plan["future_days"],
        "window_dates": plan["window_dates"],
        "base_field": plan["base_field"],
        "min_step": plan["min_step"],
        "volume_floor": plan["volume_floor"],
        "history_ok": hist["has_minimum_history_for_window"],
        "history_gaps": hist["gaps"],
        "history_source_calibers": [s["caliber"] for s in hist["sources"]],
        "history_listing_caliber": next((s["caliber"] for s in hist["sources"] if s.get("name")=="weekday_listing_comparable_adr"), None),
        "weekday_listing_refs_for_as_of": history_refs_for_date(hist, as_of, room_types),
        "do_not_compare_contract_yingde_to_listing_P": True,
        "artifact_validated": bool(vres and vres.ok) if vres else False,
        "artifact_errors": (vres.errors if vres else ["no_artifact"]),
        "channel_post": False,
        "results": results,
        "write_window": [WRITE_DATE_LO, WRITE_DATE_HI],
    }
    (LOGS / "last_morning_recompute.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
