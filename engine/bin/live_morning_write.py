#!/usr/bin/env python3
"""Morning 08:00 live/dry gated writer.

Default: dry-run (no POST). Evaluates today + the next 2–3 stay dates
(default 3): restore today to P_monthly_or_temp_base if below, never markdown
today if already above base, volume-markdown only the future window.

--live POSTs only when an LLM artifact validates and write_allowed is true;
engine morning rules still clamp every cell. Protection and MIN_STEP remain.

Exit: 0 silent ok/skip; 1 wrote; 2 auth; 3 API; 4 postcheck fail; 5 artifact/state.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lib.apply_rules import build_cell_out, history_refs_for_date, in_write_window, plan_morning_window
from lib.channel_writer import (
    AuthError,
    ApiError,
    MockTransport,
    execute_writes,
    filter_cells_for_write,
    load_token,
    now_sh,
)
from lib.constants import MIN_STEP, MORNING_CLOCK, MORNING_FUTURE_DAYS, WRITE_DATE_HI, WRITE_DATE_LO
from lib.history_inputs import build_history_bundle
from lib.llm_gate import expected_policy, validate
from lib.locks import WriteLock
from lib.protection import ProtectionStore, now_sh_dt
from lib.runtime_paths import reprice_logs, reprice_state, wechat_hook_enabled
from lib.strategy_ledger import StrategyLedger
from lib.weidian_export import publish_weidian_final_from_ledger

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "order-monitor" / "bin"))
import pipeline_sync as sync

LOGS = reprice_logs()
STATE = reprice_state()
SH = timezone(timedelta(hours=8))


def _wechat_notify_safe(*, summary=None, live=False):
    if not wechat_hook_enabled():
        return
    try:
        import sys as _sys
        _sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "wechat-notify"))
        import hook_entry
        hook_entry.hook_morning_live(summary=summary, live=live)
    except Exception as e:
        try:
            import sys as _sys
            _sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "wechat-notify"))
            import hook_entry
            hook_entry.record_hook_error("live_morning_write", e)
        except Exception:
            pass



def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--as-of", help="YYYY-MM-DD stay date (default today Shanghai)")
    ap.add_argument("--future-days", type=int, default=MORNING_FUTURE_DAYS,
                    help="Future volume-markdown days in {2,3}; default 3")
    ap.add_argument("--artifact-json", required=False, help="LLM decision artifact (required for --live)")
    ap.add_argument("--inventory-before-json")
    ap.add_argument("--inventory-now-json")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--mock-transport", action="store_true", help="tests only: no real network")
    ap.add_argument("--live-meituan-json", help='optional {"date|rt": P} for min-step skip')
    args = ap.parse_args(argv)
    global LOGS, STATE
    LOGS = reprice_logs()
    STATE = reprice_state()
    # Same order as on-order: pipeline -> write; no stale pre-lock ledger copy.
    try:
        with sync.pipeline_lock():
            with WriteLock(STATE / "write.lock"):
                as_of = args.as_of or now_sh_dt().date().isoformat()
                if args.live:
                    if sync.load_cycle_unlocked() or sync.load_transactions_unlocked().get("active"):
                        print(json.dumps({"error": "on_order_cycle_or_recovery_pending", "posted": False}), file=sys.stderr)
                        return 5
                return run_locked(args)
    except (TimeoutError, RuntimeError, ValueError, KeyError) as e:
        print(json.dumps({"error": "state_or_lock_failure", "detail": str(e), "posted": False}), file=sys.stderr)
        return 5


def run_locked(args) -> int:
    global LOGS, STATE
    LOGS = reprice_logs()
    STATE = reprice_state()
    LOGS.mkdir(parents=True, exist_ok=True)
    STATE.mkdir(parents=True, exist_ok=True)

    as_of = args.as_of or now_sh_dt().date().isoformat()

    if not in_write_window(as_of):
        raise ValueError("invalid_stay_date")

    artifact = None
    vres = None
    if args.live and not args.artifact_json:
        print(json.dumps({"error": "missing_llm_artifact", "posted": False}, ensure_ascii=False), file=sys.stderr)
        return 5
    if args.artifact_json:
        try:
            artifact = json.loads(Path(args.artifact_json).read_text(encoding="utf-8"))
        except Exception as e:
            print(json.dumps({"error": f"artifact_read:{e}", "posted": False}, ensure_ascii=False), file=sys.stderr)
            return 5
        vres = validate(artifact)
        if not vres.ok:
            print(json.dumps({"error": "artifact_invalid", "errors": vres.errors, "posted": False}, ensure_ascii=False), file=sys.stderr)
            return 5
        if args.live and not artifact.get("write_allowed"):
            print(json.dumps({"error": "write_allowed_false", "posted": False}, ensure_ascii=False), file=sys.stderr)
            return 5

    hist = build_history_bundle(as_of)
    if args.live and not hist["has_minimum_history_for_window"]:
        print(json.dumps({"error": "missing_history", "gaps": hist["gaps"], "posted": False}, ensure_ascii=False), file=sys.stderr)
        return 5

    ledger = StrategyLedger(STATE / "strategy_ledger_v1.json").load()
    if not ledger.data.get("cells"):
        ledger.seed_from_freeze_if_empty()
        ledger.save()
    prot = ProtectionStore(STATE / "protection_windows.json").load()

    inv_before = json.loads(Path(args.inventory_before_json).read_text()) if args.inventory_before_json else {}
    inv_now = json.loads(Path(args.inventory_now_json).read_text()) if args.inventory_now_json else {}
    live_map = {}
    if args.live_meituan_json:
        raw = json.loads(Path(args.live_meituan_json).read_text())
        for k, v in raw.items():
            ds, rt = k.split("|", 1)
            live_map[(ds, rt)] = int(v)

    llm_by_cell = {}
    if artifact and isinstance(artifact.get("cells"), list):
        for c in artifact.get("cells") or []:
            if c.get("stay_date") and c.get("room_type") is not None and c.get("P_proposed") is not None:
                llm_by_cell[(c["stay_date"], c["room_type"])] = int(c["P_proposed"])

    room_types = sorted({
        c["room_type"] for c in ledger.data["cells"].values() if c["stay_date"] == as_of
    }) or sorted({rt for (_ds, rt) in llm_by_cell})

    # Protection evaluated as of the morning clock on as_of (not wall-clock "now"),
    # so --as-of simulations and real 08:00 runs agree.
    as_of_morning = datetime.combine(date.fromisoformat(as_of), time(8, 0), tzinfo=SH)
    plan = plan_morning_window(
        as_of=as_of,
        get_cell=ledger.get,
        room_types=room_types,
        future_days=getattr(args, "future_days", MORNING_FUTURE_DAYS),
        protection_active=lambda ds, rt: prot.active(ds, rt, as_of=as_of_morning),
        inv_before=inv_before,
        inv_now=inv_now,
        history_bundle=hist,
        llm_by_cell=llm_by_cell,
    )

    proposed_cells = []
    results_detail = []
    for row in plan["results"]:
        detail = {
            "stay_date": row["stay_date"],
            "room_type": row["room_type"],
            "role": row.get("role"),
            "k": row.get("k"),
            "P_current_strategy": row.get("P_current_strategy"),
            "P_monthly_or_temp_base": row.get("P_monthly_or_temp_base"),
            "P_hist_listing": row.get("P_hist_listing"),
            "P_suggested": row.get("P_suggested"),
            "reason": row.get("reason"),
            "take_higher_applied": row.get("take_higher_applied"),
            "would_write": bool(row.get("would_write")),
        }
        if row.get("protection_until"):
            detail["protection_until"] = row["protection_until"]
        if row.get("would_write") and row.get("P_suggested") is not None:
            proposed_cells.append(build_cell_out(
                row["stay_date"], row["room_type"], int(row["P_suggested"]), row.get("reason") or "",
            ))
        results_detail.append(detail)

    missing = ledger.missing_bases(proposed_cells)
    if missing:
        print(json.dumps({"error": "missing_monthly_anchor_or_strategy_base", "cells": missing,
                          "posted": False}), file=sys.stderr)
        return 5
    to_write, skipped = filter_cells_for_write(proposed_cells, live_meituan=live_map)

    transport = MockTransport() if args.mock_transport else None
    if args.live and not args.mock_transport:
        try:
            load_token()
        except AuthError as e:
            print(json.dumps({"error": "auth", "detail": str(e)}, ensure_ascii=False), file=sys.stderr)
            return 2

    try:
        write_res = execute_writes(
            to_write,
            live=bool(args.live),
            transport=transport,
            audit_path=LOGS / "last_morning_write_results.json" if args.live else None,
        )
        if args.live and not write_res.get("n_fail") and write_res.get("n_ok") and not args.mock_transport:
            ledger.apply_decision(
                cells=to_write,
                decision_id=str(artifact.get("decision_id") or "morning_live"),
                reason="morning_history_recompute_live",
                dry_run=False,
            )
            try:
                publish_weidian_final_from_ledger(
                    STATE / "strategy_ledger_v1.json",
                    trigger=f"morning:{as_of}",
                    date_lo="2026-11-20",
                    date_hi="2026-12-31",
                )
            except Exception:
                pass
        elif args.live and args.mock_transport and write_res.get("n_ok"):
            # persist ledger even under mock for test observability? keep dry for mock
            pass
    except TimeoutError:
        print(json.dumps({"error": "lock_timeout", "posted": False}, ensure_ascii=False), file=sys.stderr)
        return 5
    except ApiError as e:
        print(json.dumps({"error": "api", "detail": str(e)}, ensure_ascii=False), file=sys.stderr)
        return 3

    if write_res.get("n_fail"):
        summary = {
            "mode": "morning_live_gated",
            "at": now_sh(),
            "as_of": as_of,
            "master_policy_version": expected_policy(),
            "weekday_listing_refs_for_as_of": history_refs_for_date(hist, as_of, room_types),
            "do_not_compare_contract_yingde_to_listing_P": True,
            "posted": write_res.get("posted"),
            "write": write_res,
            "results": results_detail,
            "skipped": skipped,
            "postcheck": "api_fail_skip_full_postcheck",
        }
        (LOGS / "last_morning_live.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
        print(json.dumps(summary, ensure_ascii=False))
        return 4

    # lightweight postcheck for mock: ensure posts exist when expected
    postcheck_ok = True
    if args.live and args.mock_transport and to_write:
        postcheck_ok = write_res.get("n_ok", 0) > 0 and write_res.get("n_fail", 0) == 0

    summary = {
        "mode": "morning_live_gated",
        "at": now_sh(),
        "as_of": as_of,
        "master_policy_version": expected_policy(),
        "future_days": plan["future_days"],
        "window_dates": plan["window_dates"],
        "base_field": plan["base_field"],
        "volume_floor": plan["volume_floor"],
        "weekday_listing_refs_for_as_of": history_refs_for_date(hist, as_of, room_types),
        "do_not_compare_contract_yingde_to_listing_P": True,
        "live_flag": bool(args.live),
        "posted": bool(write_res.get("posted")),
        "n_proposed": len(proposed_cells),
        "n_to_write": len(to_write),
        "n_skipped_min_step_or_window": len(skipped),
        "min_step": MIN_STEP,
        "write": {k: write_res[k] for k in ("live", "posted", "n_requests", "n_ok", "n_fail", "note") if k in write_res},
        "results": results_detail,
        "skipped": skipped,
        "postcheck_ok": postcheck_ok,
        "window": [WRITE_DATE_LO, WRITE_DATE_HI],
    }
    (LOGS / "last_morning_live.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(summary, ensure_ascii=False))
    _wechat_notify_safe(summary=summary, live=bool(args.live))
    if args.live and write_res.get("posted") and write_res.get("n_ok", 0) > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
