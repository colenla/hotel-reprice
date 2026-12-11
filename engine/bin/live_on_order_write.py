#!/usr/bin/env python3
"""On-order live/dry gated writer.

Default dry-run. --live POSTs only with validated LLM artifact; dates unrestricted. Cancel never auto-discounts. Date-change uses night union.
Marks protection until that stay night's next day 08:00 Asia/Shanghai.
Protection blocks automatic rollback and same-order repeats; new/date-change
(or inventory decrease) may still recompute and raise a protected cell.


Exit: 0 silent; 1 wrote; 2 auth; 3 API; 4 postcheck; 5 artifact/state.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
DESIGN = Path(__import__("os").environ.get("HOSTEX_POLICY_SKELETON", str(Path(__file__).resolve().parents[2] / "policy-skeleton")))
sys.path.insert(0, str(DESIGN))

from skeleton.nights import expand_nights  # noqa: E402

from lib.apply_rules import build_cell_out, cancel_auto_discount_forbidden, formula_fill_forbidden, history_refs_for_date, in_write_window
from lib.channel_writer import (
    AuthError,
    ApiError,
    MockTransport,
    default_transport_factory,
    execute_writes,
    fetch_calendar_quotes_for_cells,
    filter_cells_for_write,
    load_token,
    now_sh,
    verify_official_readback,
)
from lib.weidian_export import publish_weidian_final_from_ledger
from lib.constants import MIN_STEP, WRITE_DATE_HI, WRITE_DATE_LO
from lib.history_inputs import build_history_bundle
from lib.llm_gate import expected_policy, validate
from lib.locks import WriteLock
from lib.protection import (
    MATERIAL_RECOMPUTE_KINDS,
    ProtectionStore,
    gate_on_order_cell,
    now_sh_dt,
    should_notify_on_order,
)
from lib.runtime_paths import reprice_logs, reprice_state, wechat_hook_enabled
from lib.strategy_ledger import StrategyLedger

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "order-monitor" / "bin"))
import pipeline_sync as sync

LOGS = reprice_logs()
STATE = reprice_state()


def _wechat_notify_safe(*, event=None, summary=None, artifact=None, live=False, cached_receipt=False):
    """Best-effort Colen WeChat; never affects writer exit/locks/ledger."""
    if not wechat_hook_enabled():
        return
    try:
        import sys as _sys
        _sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "wechat-notify"))
        import hook_entry
        hook_entry.hook_on_order_live(event=event, summary=summary, artifact=artifact, live=live, cached_receipt=cached_receipt)
    except Exception as e:
        try:
            import sys as _sys
            _sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "wechat-notify"))
            import hook_entry
            hook_entry.record_hook_error("live_on_order_write", e)
        except Exception:
            pass



def _same_price_hold(to_write: list, skipped: list) -> bool:
    """True when this event held the already-current price (no real price change)."""
    cells = list(to_write or []) + [s for s in (skipped or []) if isinstance(s, dict) and s.get("P_proposed") is not None]
    if not cells:
        return False
    for c in cells:
        P = int(c["P_proposed"])
        refs = []
        for k in ("P_live", "P_live_observed", "P_current_strategy", "P_previous_target"):
            if c.get(k) is not None:
                refs.append(int(c[k]))
        if not refs or any(r != P for r in refs):
            return False
    return True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--event-json", required=True)
    ap.add_argument("--artifact-json")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--mock-transport", action="store_true")
    ap.add_argument("--live-meituan-json")
    ap.add_argument("--persist-protection", action="store_true")
    ap.add_argument("--require-cycle-owner", help="refuse --live unless production cycle lease owned by token")
    args = ap.parse_args(argv)
    global LOGS, STATE
    LOGS = reprice_logs()
    STATE = reprice_state()
    # Global lock order: pipeline -> write; keep both until POST+ledger+receipt
    # complete. Check ownership AFTER waiting for write.lock, never before.
    try:
        with sync.pipeline_lock():
            with WriteLock(STATE / "write.lock"):
                if args.live and args.require_cycle_owner:
                    chk = sync.cycle_check(args.require_cycle_owner)
                    if not chk.get("ok"):
                        print(json.dumps({"error": "cycle_owner_required", "detail": chk, "posted": False}), file=sys.stderr)
                        return 5
                elif args.live and sync.load_cycle_unlocked():
                    print(json.dumps({"error": "unowned_writer_while_cycle_exists", "posted": False}), file=sys.stderr)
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

    ev = json.loads(Path(args.event_json).read_text(encoding="utf-8"))
    kind = ev.get("kind")
    rt = ev["room_type"]
    # Prefer unique change_id so distinct updates on same stay are not collapsed
    event_id = str(ev.get("change_id") or ev.get("event_id") or ev.get("stay_key") or "anon")

    txpath = STATE / "on_order_transactions.json"
    tx = json.loads(txpath.read_text()) if txpath.exists() else {"version": 1, "events": {}, "active": None}
    if not isinstance(tx, dict) or not isinstance(tx.get("events"), dict) or "active" not in tx:
        raise RuntimeError("invalid transaction journal")
    if tx["active"] and (tx["active"] not in tx["events"] or tx["events"][tx["active"]].get("status") != "prepared"):
        raise RuntimeError("invalid active transaction")
    prior = tx["events"].get(event_id)
    if prior and prior.get("event") != ev:
        raise RuntimeError("event_id collision with different event")
    if args.live and args.require_cycle_owner:
        pending = sync.load_pending_unlocked()
        item = next((x for x in pending if x.get("change_id") == event_id), None)
        if not item or sync.build_event(item) != ev:
            raise RuntimeError("live event must equal canonical pending build-event")
        claim = sync._read_claim(event_id)
        if not sync._claim_valid(claim) or claim.get("owner_token") != args.require_cycle_owner:
            raise RuntimeError("valid event claim required")
        if event_id in sync.load_processed_unlocked():
            raise RuntimeError("event already processed")
    if args.live and tx.get("active") and tx["active"] != event_id:
        print(json.dumps({"error": "unfinished_event_must_recover_first", "active": tx["active"]}), file=sys.stderr)
        return 5
    if args.live and prior and prior.get("status") == "done":
        print(json.dumps(prior["summary"], ensure_ascii=False))
        # do not re-send WeChat on durable receipt replay
        return 0

    if kind not in MATERIAL_RECOMPUTE_KINDS | {"cancelled"}:
        summary = {
            "mode": "on_order_live_gated",
            "kind": kind,
            "event_id": event_id,
            "action": "immaterial_same_order_update",
            "posted": False,
            "notify": False,
            "at": now_sh(),
        }
        sync.atomic_write_json(LOGS / "last_on_order_live.json", summary)
        print(json.dumps(summary, ensure_ascii=False))
        return 0

    if kind == "new":
        nights = expand_nights(ev["check_in"], ev["check_out"])
    elif kind == "date_change":
        before = expand_nights(ev["check_in_before"], ev["check_out_before"])
        after = expand_nights(ev["check_in"], ev["check_out"])
        nights = sorted(set(before) | set(after))
    elif kind == "cancelled":
        nights = expand_nights(
            ev.get("check_in_before") or ev["check_in"],
            ev.get("check_out_before") or ev["check_out"],
        )
    else:
        nights = expand_nights(ev["check_in"], ev["check_out"])

    nights_in_window = [d for d in nights if in_write_window(d)]

    if kind == "cancelled":
        summary = {
            "mode": "on_order_live_gated",
            "kind": kind,
            "nights_eval": nights,
            "nights_in_window": nights_in_window,
            "action": cancel_auto_discount_forbidden(),
            "posted": False,
            "at": now_sh(),
        }
        (LOGS / "last_on_order_live.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
        print(json.dumps(summary, ensure_ascii=False))
        _wechat_notify_safe(event=ev, summary=summary, live=bool(args.live))
        return 0

    if not nights_in_window:
        summary = {
            "mode": "on_order_live_gated",
            "kind": kind,
            "nights_eval": nights,
            "skipped": True,
            "reason": "no_valid_event_nights",
            "posted": False,
            "at": now_sh(),
        }
        (LOGS / "last_on_order_live.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
        print(json.dumps(summary, ensure_ascii=False))
        return 0

    if not args.artifact_json:
        print(json.dumps({
            "error": "missing_llm_artifact",
            "refuse": [formula_fill_forbidden()],
            "posted": False,
            "nights_in_window": nights_in_window,
        }, ensure_ascii=False), file=sys.stderr)
        return 5

    artifact = json.loads(Path(args.artifact_json).read_text(encoding="utf-8"))
    if args.live and prior and prior.get("artifact") != artifact:
        print(json.dumps({"error": "retry_requires_frozen_artifact", "event_id": event_id,
                          "journal": str(txpath), "posted": False}), file=sys.stderr)
        return 5
    vres = validate(artifact)
    if not vres.ok:
        print(json.dumps({"error": "artifact_invalid", "errors": vres.errors, "posted": False}, ensure_ascii=False), file=sys.stderr)
        return 5
    if args.live and not artifact.get("write_allowed"):
        print(json.dumps({"error": "write_allowed_false", "posted": False}, ensure_ascii=False), file=sys.stderr)
        return 5

    hist = build_history_bundle()
    if not hist["has_minimum_history_for_window"]:
        print(json.dumps({"error": "missing_history", "posted": False}, ensure_ascii=False), file=sys.stderr)
        return 5

    ledger = StrategyLedger(STATE / "strategy_ledger_v1.json").load()
    if not ledger.data.get("cells"):
        if args.live and args.require_cycle_owner:
            raise RuntimeError("missing current strategy ledger; never price canonical event from frozen seed")
        ledger.seed_from_freeze_if_empty()
        ledger.save()
    # Do not re-interpret a prepared recovery transaction or invent a new base.
    relevant = [c for c in artifact.get("cells") or []
                if c.get("room_type") == rt and c.get("stay_date") in nights_in_window]
    if not prior:
        missing = ledger.missing_bases(relevant)
        if missing:
            print(json.dumps({"error": "missing_monthly_anchor_or_strategy_base", "cells": missing,
                              "posted": False}), file=sys.stderr)
            return 5
    if args.live and args.require_cycle_owner and not prior:
        for c in artifact.get("cells") or []:
            if c.get("room_type") == rt and c.get("stay_date") in nights_in_window:
                current = (ledger.get(c["stay_date"], rt) or {}).get("P_strategy")
                if current is None or c.get("P_previous_target") != current:
                    raise RuntimeError("stale/missing P_previous_target; refresh ledger and rerun LLM")
    prot = ProtectionStore(STATE / "protection_windows.json").load()

    # mark protection (persist when live or explicitly requested)
    persist_prot = bool(args.live) or bool(args.persist_protection)
    # dry-run default: do not persist protection unless --live or --persist-protection
    prior_mark = next((x.get("marked_at") for x in (prot.data.get("windows") or {}).values()
                       if x.get("event_id") == event_id and x.get("marked_at")), None)
    protection_event_at = datetime.fromisoformat(prior_mark) if prior_mark else now_sh_dt()
    marked = prot.mark_on_order(
        nights_in_window,
        rt,
        event_id=event_id,
        event_at=protection_event_at,
        dry_run=not persist_prot,
    )

    # collect artifact cells intersecting eval nights + room type
    night_set = set(nights_in_window)
    proposed = []
    for c in artifact.get("cells") or []:
        if c.get("room_type") != rt:
            continue
        ds = c.get("stay_date")
        if ds not in night_set:
            continue
        if c.get("P_proposed") is None:
            continue
        cell = build_cell_out(ds, rt, int(c["P_proposed"]), "on_order_llm")
        for k in ("P_live_observed", "P_previous_target", "P_live"):
            if c.get(k) is not None:
                cell[k] = int(c[k])
        proposed.append(cell)

    if not proposed:
        print(json.dumps({
            "error": "artifact_has_no_cells_for_event_nights",
            "nights_in_window": nights_in_window,
            "posted": False,
        }, ensure_ascii=False), file=sys.stderr)
        return 5

    live_map = {}
    if args.live_meituan_json:
        raw = json.loads(Path(args.live_meituan_json).read_text())
        for k, v in raw.items():
            ds, rtx = k.split("|", 1)
            live_map[(ds, rtx)] = int(v)

    today = now_sh_dt().date().isoformat()
    gated_proposed = []
    gate_skipped = []
    for c in proposed:
        ds = c["stay_date"]
        current = (ledger.get(ds, rt) or {}).get("P_strategy")
        current_i = int(current) if current is not None else None
        if current_i is not None:
            c["P_current_strategy"] = current_i
        win = prot.active(ds, rt)
        dec = gate_on_order_cell(
            kind=kind,
            P_proposed=int(c["P_proposed"]),
            P_current=current_i,
            protected=bool(win),
            stay_date=ds,
            today=today,
        )
        if not dec["allow_write"]:
            gate_skipped.append({
                **c,
                "skip_reason": dec["reason"],
                "P_current_strategy": current_i,
                "protected": bool(win),
            })
            continue
        gated_proposed.append({**c, "protection_gate": dec["reason"]})
    to_write, skipped = filter_cells_for_write(gated_proposed, live_meituan=live_map)
    skipped = list(skipped) + gate_skipped
    if args.live:
        if prior:
            if prior.get("event") != ev:
                raise RuntimeError("event_id collision with different event")
            to_write = prior["to_write"]
        else:
            # Durable intent BEFORE the first POST, freezing absolute targets.
            # Unknown/partial outcome retries exact same P, never another increment.
            tx["events"][event_id] = {"status": "prepared", "event": ev, "artifact": artifact,
                                       "to_write": to_write, "created_at": now_sh()}
            tx["active"] = event_id
            sync.atomic_write_json(txpath, tx)
    transport = MockTransport() if args.mock_transport else None
    if args.live and not args.mock_transport:
        try:
            load_token()
        except AuthError as e:
            print(json.dumps({"error": "auth", "detail": str(e), "posted": False}, ensure_ascii=False), file=sys.stderr)
            return 2

    phases = {
        "write_started_at": None,
        "write_finished_at": None,
        "verify_started_at": None,
        "verify_finished_at": None,
        "ledger_applied_at": None,
        "weidian_publish": None,
        "done_at": None,
    }
    skip_ok = set((prior or {}).get("write_ok_keys") or []) if args.live else set()

    try:
        phases["write_started_at"] = now_sh()
        write_res = execute_writes(
            to_write,
            live=bool(args.live),
            transport=transport,
            audit_path=LOGS / "last_on_order_write_results.json" if args.live else None,
            skip_ok_keys=skip_ok or None,
        )
        phases["write_finished_at"] = now_sh()
    except TimeoutError:
        print(json.dumps({"error": "lock_timeout"}, ensure_ascii=False), file=sys.stderr)
        return 5
    except ApiError as e:
        print(json.dumps({"error": "api", "detail": str(e)}, ensure_ascii=False), file=sys.stderr)
        return 3

    if args.live:
        # Persist API successes on frozen tx; never mark-done yet.
        evrec = tx["events"].setdefault(event_id, {"status": "prepared", "event": ev, "artifact": artifact,
                                                    "to_write": to_write, "created_at": now_sh()})
        evrec["write_ok_keys"] = list(write_res.get("ok_keys") or [])
        evrec["write_results"] = write_res.get("results") or []
        evrec["phases"] = dict(phases)
        tx["events"][event_id] = evrec
        if tx.get("active") is None:
            tx["active"] = event_id
        sync.atomic_write_json(txpath, tx)

    if write_res.get("n_fail"):
        summary = {
            "mode": "on_order_live_gated",
            "kind": kind,
            "event_id": event_id,
            "posted": True,
            "write": {k: write_res[k] for k in ("live", "posted", "n_requests", "n_ok", "n_fail", "note") if k in write_res},
            "write_ok_keys": write_res.get("ok_keys") or [],
            "verify": {"skipped": True, "reason": "write_had_failures"},
            "phases": phases,
            "protection_windows": marked,
            "at": now_sh(),
            "note": "partial_api_write; left prepared/active; retry skips ok channels; not mark-done",
        }
        if args.live:
            tx["events"][event_id]["status"] = "prepared"
            tx["active"] = event_id
            tx["events"][event_id]["last_error"] = "write_n_fail"
            sync.atomic_write_json(txpath, tx)
        sync.atomic_write_json(LOGS / "last_on_order_live.json", summary)
        print(json.dumps(summary, ensure_ascii=False))
        if should_notify_on_order(kind):
            _wechat_notify_safe(event=ev, summary=summary, artifact=locals().get("artifact"), live=bool(args.live))
        return 4

    # Official Hostex calendar readback AFTER all API Done. Not OTA frontend.
    # Failure must NOT re-POST already-ok channels; leave prepared for re-verify.
    verify_checks = []
    verify_ok = True
    need_verify = bool(args.live and to_write)
    if need_verify:
        phases["verify_started_at"] = now_sh()
        try:
            vtransport = transport
            if vtransport is None:
                vtransport = default_transport_factory(load_token())
            quotes = fetch_calendar_quotes_for_cells(to_write, transport=vtransport)
            verify_checks = verify_official_readback(to_write, quotes)
            verify_ok = all(c.get("ok") for c in verify_checks)
        except Exception as e:
            verify_ok = False
            verify_checks = [{"ok": False, "error": str(e)}]
        phases["verify_finished_at"] = now_sh()
        if args.live:
            sync.atomic_write_json(LOGS / "last_on_order_verify.json", {
                "at": phases["verify_finished_at"],
                "event_id": event_id,
                "ok": verify_ok,
                "checks": verify_checks,
                "caliber": "official_hostex_calendar; ctrip exact sell P or ~0.88P net-band; not OTA frontend",
            })
            tx["events"][event_id]["verify"] = {"ok": verify_ok, "checks": verify_checks}
            tx["events"][event_id]["phases"] = dict(phases)
            # All API channels already ok — keep write_ok_keys so retry does not re-POST
            sync.atomic_write_json(txpath, tx)

    if args.live and to_write and not verify_ok:
        summary = {
            "mode": "on_order_live_gated",
            "kind": kind,
            "event_id": event_id,
            "posted": True,
            "write": {k: write_res[k] for k in ("live", "posted", "n_requests", "n_ok", "n_fail", "note") if k in write_res},
            "write_ok_keys": write_res.get("ok_keys") or [],
            "verify": {
                "ok": False,
                "n_ok": sum(1 for c in verify_checks if c.get("ok")),
                "n_fail": sum(1 for c in verify_checks if not c.get("ok")),
                "checks": verify_checks,
                "caliber": "official_hostex_calendar_not_ota_frontend",
            },
            "phases": phases,
            "protection_windows": marked,
            "at": now_sh(),
            "note": "api_done_but_official_readback_failed; no ledger; not mark-done; retry reuses write_ok_keys and re-verifies only",
        }
        tx["events"][event_id]["status"] = "prepared"
        tx["active"] = event_id
        tx["events"][event_id]["last_error"] = "verify_failed"
        sync.atomic_write_json(txpath, tx)
        sync.atomic_write_json(LOGS / "last_on_order_live.json", summary)
        print(json.dumps(summary, ensure_ascii=False))
        if should_notify_on_order(kind):
            _wechat_notify_safe(event=ev, summary=summary, artifact=locals().get("artifact"), live=bool(args.live))
        return 4

    # Ledger only after API ok (+ verify ok when there was something to write)
    if args.live and to_write and not write_res.get("n_fail") and verify_ok:
        decision_id = str(artifact.get("decision_id") or event_id)
        already = all(
            (ledger.get(c["stay_date"], c["room_type"]) or {}).get("decision_id") == decision_id
            and (ledger.get(c["stay_date"], c["room_type"]) or {}).get("P_strategy") == int(c["P_proposed"])
            for c in to_write
        )
        if not already:
            ledger.apply_decision(
                cells=to_write,
                decision_id=decision_id,
                reason="on_order_llm_live",
                dry_run=False,
            )
        phases["ledger_applied_at"] = now_sh()
        # Local atomic weidian publish (hash-deduped); never VPS push from here.
        try:
            phases["weidian_publish"] = publish_weidian_final_from_ledger(
                STATE / "strategy_ledger_v1.json",
                trigger=f"on_order:{event_id}",
                date_lo="2026-11-20",
                date_hi="2026-12-31",
            )
        except Exception as e:
            phases["weidian_publish"] = {"published": False, "error": str(e)}

    phases["done_at"] = now_sh()
    summary = {
        "mode": "on_order_live_gated",
        "event_id": event_id,
        "kind": kind,
        "at": phases["done_at"],
        "master_policy_version": expected_policy(),
        "nights_eval": nights,
        "nights_in_window": nights_in_window,
        "weekday_listing_refs_by_night": {d: history_refs_for_date(hist, d, [rt] if rt else None) for d in nights_in_window},
        "do_not_compare_contract_yingde_to_listing_P": True,
        "protection_windows": marked,
        "live_flag": bool(args.live),
        "posted": bool(write_res.get("posted")),
        "n_proposed": len(proposed),
        "n_to_write": len(to_write),
        "skipped": skipped,
        "protection_gate_skipped": gate_skipped,
        "min_step": MIN_STEP,
        "write": {k: write_res[k] for k in ("live", "posted", "n_requests", "n_ok", "n_fail", "note") if k in write_res},
        "write_ok_keys": write_res.get("ok_keys") or [],
        "verify": {
            "ok": bool(verify_ok),
            "n_ok": sum(1 for c in verify_checks if c.get("ok")),
            "n_fail": sum(1 for c in verify_checks if not c.get("ok")),
            "n_cells": len(verify_checks),
            "caliber": "official_hostex_calendar_not_ota_frontend",
            "skipped": not need_verify,
            "checks": verify_checks,
        },
        "phases": phases,
        "window": [WRITE_DATE_LO, WRITE_DATE_HI],
        "order_created_at": ev.get("order_created_at"),
        "order_booked_at": ev.get("order_booked_at"),
    }
    if args.live:
        tx["events"][event_id]["status"] = "done"
        tx["events"][event_id]["summary"] = summary
        tx["events"][event_id]["phases"] = phases
        tx["active"] = None
        sync.atomic_write_json(txpath, tx)
    sync.atomic_write_json(LOGS / "last_on_order_live.json", summary)
    print(json.dumps(summary, ensure_ascii=False))
    if should_notify_on_order(kind):
        _wechat_notify_safe(event=ev, summary=summary, artifact=locals().get("artifact"), live=bool(args.live))
    if args.live and write_res.get("posted") and write_res.get("n_ok", 0) > 0:
        # n_ok>0 n_fail=0 + official verify ok is success, never a failure exit.
        # Same-price holds (should have been skipped) still return 0, like min-step.
        if write_res.get("n_fail"):
            return 4
        if _same_price_hold(to_write, skipped):
            return 0
        return 1
    return 0



if __name__ == "__main__":
    raise SystemExit(main())
