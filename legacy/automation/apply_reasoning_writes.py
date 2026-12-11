#!/usr/bin/env python3
"""授权实写：今天 + 近一周按推理最终价写美团+携程；Hostex PMS 写回核对，产出邮件正文。

核对主源：百居易 Hostex PMS（POST /listings/prices 成功 + GET /availabilities 房态）。
禁止以美团 listings/calendar 读回作为通过/失败门闩，禁止因 OTA 滞后补写。


用法:
  python3 apply_reasoning_writes.py --today
  python3 apply_reasoning_writes.py --week 2026-11-02 2026-11-08
  python3 apply_reasoning_writes.py --today --week 2026-11-02 2026-11-08
  python3 apply_reasoning_writes.py --dry-run --today
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from hostex_pricing_lib import (
    DATA, load_listing_map, load_room_caps, fetch_calendar, write_prices,
    load_price_hist, compute_forward_price, fetch_property_avail_range, group_ranges,
    verify_write_hostex_pms, optional_channel_side_evidence,
    listings_ota_write, sync_zhukeyun_half,
)
import reasoning_overlay as ro
import same_day_reprice as sd
import notify as notify_mod
import forward_anchor_ledger as anchors

OUT = Path(__file__).resolve().parent / "last_reasoning_write_report.json"


# verify_meituan 已废除：改用 hostex_pricing_lib.verify_write_hostex_pms


def write_cell(lm, rt: str, ds: str, P: int) -> list[dict]:
    """写美团+携程；微店半价由 sync_zhukeyun_half 统一处理。"""
    logs = []
    for listing in listings_ota_write(lm, rt):
        resp = write_prices(listing["channel_type"], listing["listing_id"], [(ds, ds, int(P))])
        logs.append({
            "rt": rt, "date": ds, "price": P,
            "listing_id": listing["listing_id"],
            "channel_type": listing["channel_type"],
            "ok": resp.get("error_code") == 200,
            "request_id": resp.get("request_id"),
            "error": resp.get("error_msg"),
        })
        time.sleep(0.12)
    return logs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--today", action="store_true", help="写今天推理价")
    ap.add_argument("--week", nargs=2, metavar=("START", "END"),
                    help="写区间推理价（无订单格；有单跳过）")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--as-of", help="覆盖今天")
    args = ap.parse_args()
    if not args.today and not args.week:
        ap.error("need --today and/or --week")

    now = datetime.now()
    today_d = datetime.strptime(args.as_of, "%Y-%m-%d").date() if args.as_of else now.date()
    today = today_d.isoformat()
    caps = load_room_caps()
    lm = load_listing_map()
    id2 = {x["listing_id"]: x for x in lm}
    hist, allp = load_price_hist()
    rev_rows = ro.load_revenue_rows()
    kpi = ro.month_kpi(today, rev_rows)
    pace = kpi.get("pace_gap_ratio")

    suggest = None
    bt = DATA / "backtest_single_rooms.json"
    if bt.exists():
        try:
            suggest = json.loads(bt.read_text())["conclusion"]["suggest_table"]
        except Exception:
            pass

    end_need = today
    if args.week:
        end_need = max(end_need, args.week[1])
    avail, avail_meta = fetch_property_avail_range(today, end_need)
    if not avail_meta.get("ok"):
        print(json.dumps({"ok": False, "error": "avail_failed", "meta": avail_meta}, ensure_ascii=False))
        return 1

    # live prices
    mt = [x for x in lm if x["channel_type"] == "meituan_hotel"]
    cal = fetch_calendar(mt, today, end_need)
    live = {}
    for L in (cal.get("data") or {}).get("listings") or []:
        meta = id2.get(L["listing_id"])
        if not meta:
            continue
        for day in L.get("calendar") or []:
            key = (meta["room_type"], day["date"])
            if key not in live and day.get("price") is not None:
                live[key] = float(day["price"])

    batches = []
    all_write_log = []
    all_changes = []
    all_targets = []
    skipped = []
    failures = []

    # --- TODAY ---
    if args.today:
        H = sd.hours_to_midnight(now) if today == now.strftime("%Y-%m-%d") else 12.0
        avail_today = {rt: avail.get(rt, {}).get(today, caps[rt]) for rt in caps}
        sold_hotel = sum(caps[rt] - avail_today.get(rt, caps[rt]) for rt in caps)
        occ_hotel = sold_hotel / 24.0
        is_we = today_d.weekday() in (4, 5)
        today_changes = []
        for rt in caps:
            rem = avail_today.get(rt, caps[rt])
            rho = rem / caps[rt] if caps[rt] else 1.0
            P_cur = live.get((rt, today))
            if P_cur is None:
                skipped.append({"batch": "today", "rt": rt, "reason": "no_live"})
                continue
            P_hist = sd.hist_median_meituan(hist, rt, today)
            action = sd.decide_action(rem, H, occ_hotel, is_we, P_cur, P_hist, cap=caps[rt])
            if action:
                Pp = sd.calc_P_prime(action, P_cur, rho, H, P_hist, sd.adr_hist_net(rt), is_we)
                P_rule = int(Pp) if Pp is not None else int(P_cur)
            else:
                P_rule = int(P_cur)
            ov = ro.overlay_for_same_day_cell(
                P_rule=P_rule, P_cur=P_cur, P_hist=P_hist, adr=sd.adr_hist_net(rt),
                rho=rho, occ_hotel=occ_hotel, today=today, rt=rt, hist=hist,
                rev_rows=rev_rows, pace_gap_ratio=pace,
            )
            P_write = int(ov["P_reason"])
            P_write, floor_note = sd.apply_d0_floor(rt, int(P_cur), P_write, action)
            # 总则 D+0：非稀缺 UP 不得降价换量
            if action != "UP" and P_write < int(P_cur):
                skipped.append({
                    "batch": "today", "rt": rt, "skip": "d0_no_fill_cut",
                    "P_cur": int(P_cur), "P_rule": P_rule,
                    "P_reason": int(ov["P_reason"]), "floor_note": floor_note,
                })
                continue
            chg = {
                "rt": rt, "date": today, "action": action or "REASON",
                "P_cur": int(P_cur), "P_rule": P_rule, "P_reason": P_write,
                "P_new": P_write, "delta_pct": ov.get("delta_pct"),
                "clipped": ov.get("clipped"), "bounds": ov.get("bounds"),
                "reason_short": ov.get("reason_short"),
                "floor_note": floor_note,
                "rem": rem, "rem_tier": sd.rem_tier(rem), "rho": round(rho, 3),
                "trigger_source": "推理写价·当天授权",
            }
            if abs(P_write - P_cur) < sd.MIN_STEP:
                chg["skip"] = "below_min_step_or_same"
                skipped.append({**chg, "batch": "today"})
                continue
            today_changes.append(chg)
            all_targets.append((rt, today, P_write))
            if not args.dry_run:
                logs = write_cell(lm, rt, today, P_write)
                all_write_log.extend(logs)
                if not all(x["ok"] for x in logs):
                    failures.append(f"write:{rt}/{today}")
        batches.append({
            "name": "today", "date": today, "H": round(H, 2),
            "occ_hotel": round(occ_hotel, 3), "changes": today_changes,
        })
        all_changes.extend(today_changes)

    # --- WEEK ---
    if args.week:
        w0, w1 = args.week
        week_changes = []
        d0 = datetime.strptime(w0, "%Y-%m-%d").date()
        d1 = datetime.strptime(w1, "%Y-%m-%d").date()
        d = d0
        while d <= d1:
            ds = d.isoformat()
            for rt in caps:
                rem = avail.get(rt, {}).get(ds, caps[rt])
                rho = rem / caps[rt] if caps[rt] else 1.0
                row = compute_forward_price(rt, ds, today_d, rho, hist, allp, suggest)
                P_rule = row.get("P")
                live_p = live.get((rt, ds))
                if P_rule is None:
                    skipped.append({"batch": "week", "rt": rt, "date": ds, "reason": "no_v2"})
                    continue
                if row.get("dta") is not None and int(row.get("dta")) < 1:
                    skipped.append({"batch": "week", "rt": rt, "date": ds, "reason": "refuse_d0"})
                    continue
                dta = row.get("dta")
                P_anchor = None
                if dta is not None and int(dta) in (1, 2):
                    P_anchor = anchors.lookup_anchor_price(rt, ds)
                    if P_anchor is None:
                        skipped.append(anchors.missing_anchor_skip(rt, ds, dta) | {"batch": "week"})
                        continue
                ov = ro.overlay_for_forward_cell(
                    P_rule=int(P_rule), rt=rt, ds=ds, today=today, rho=rho,
                    dta=dta, hist=hist, allp=allp, rev_rows=rev_rows,
                    pace_gap_ratio=pace, layer="week",
                    P_anchor=P_anchor,
                )
                P_write = int(ov["P_reason"])
                # 有订单：跳过
                if rem < caps[rt]:
                    skipped.append({
                        "batch": "week", "rt": rt, "date": ds,
                        "reason": "has_orders", "rem": rem, "cap": caps[rt],
                        "P_rule": int(P_rule), "P_reason": P_write,
                        "live": int(live_p) if live_p is not None else None,
                    })
                    continue
                chg = {
                    "rt": rt, "date": ds, "action": "周更·推理",
                    "P_cur": int(live_p) if live_p is not None else None,
                    "P_live": int(live_p) if live_p is not None else None,
                    "P_rule": int(P_rule), "P_reason": P_write, "P_new": P_write,
                    "delta_pct": ov.get("delta_pct"), "clipped": ov.get("clipped"),
                    "reason_short": ov.get("reason_short"),
                    "rem": rem, "rho": round(rho, 3),
                    "trigger_source": "推理写价·近一周授权",
                }
                if live_p is not None and abs(P_write - live_p) <= 10:
                    chg["skip"] = "within_tol"
                    skipped.append({**chg, "batch": "week"})
                    continue
                week_changes.append(chg)
                all_targets.append((rt, ds, P_write))
                if not args.dry_run:
                    logs = write_cell(lm, rt, ds, P_write)
                    all_write_log.extend(logs)
                    if not all(x["ok"] for x in logs):
                        failures.append(f"write:{rt}/{ds}")
            d += timedelta(days=1)
        batches.append({"name": "week", "range": [w0, w1], "changes": week_changes})
        all_changes.extend(week_changes)

    pms_verify = None
    channel_side = []
    mismatches = []  # PMS mismatch only (write fail / unmapped)
    legacy_meituan_mismatch_note = (
        "已废止 meituan_mismatch 阻塞；OTA calendar 仅旁证 channel_lag_ok，"
        "主结论见 hostex_pms_verify / source=hostex_pms"
    )
    if not args.dry_run and all_targets:
        # 仅当写接口本身失败时重试写价，不为 OTA 读回对齐补写
        failed_cells = {
            (x["rt"], x["date"], x["price"])
            for x in all_write_log if not x.get("ok") and x.get("date")
        }
        if failed_cells:
            for rt, ds, P in sorted(failed_cells):
                logs = write_cell(lm, rt, ds, int(P))
                all_write_log.extend(logs)
                time.sleep(0.12)
        dates = sorted({ds for _, ds, _ in all_targets})
        # 可选旁证（不阻塞、不补写）
        try:
            channel_side = optional_channel_side_evidence(
                lm, id2, all_targets, dates[0], dates[-1])
        except Exception as e:
            channel_side = [{"note": f"channel_side_skip:{e}", "channel_lag_ok": True, "role": "旁证"}]
        pms_verify = verify_write_hostex_pms(
            all_targets, all_write_log, avail=avail, caps=caps,
            channel_side=channel_side,
        )
        mismatches = pms_verify.get("mismatch") or []
        if mismatches:
            failures.extend([
                f"pms_verify:{m['rt']}/{m['date']}:{m.get('reason')}"
                for m in mismatches
            ])
        mm_set = {(m["rt"], m["date"]) for m in mismatches}
        for c in all_changes:
            key = (c["rt"], c["date"])
            c["verify"] = [{
                "ok": key not in mm_set,
                "note": "hostex_pms_write",
                "source": "hostex_pms",
            }]

    zhukeyun_sync = None
    if not args.dry_run and all_targets:
        zhukeyun_sync = sync_zhukeyun_half(
            all_targets, write_log=all_write_log, lm=lm, verify=True)
        if zhukeyun_sync and not zhukeyun_sync.get("ok"):
            for f in (zhukeyun_sync.get("failures") or []):
                failures.append(f"zhukeyun_half:{f}")
            for m in (zhukeyun_sync.get("verify") or {}).get("mismatch") or []:
                failures.append(
                    f"zhukeyun_verify:{m.get('rt')}/{m.get('date')}:"
                    f"got={m.get('got')} expect={m.get('expect_zhukeyun')}"
                )

    report = {
        "ok": len(failures) == 0,
        "empty_change": len(all_changes) == 0,
        "mode": "reasoning_authorized_write",
        "as_of": today,
        "date": today if args.today else None,
        "range": list(args.week) if args.week else None,
        "batches": [{"name": b["name"], "n": len(b.get("changes") or []),
                     **{k: b[k] for k in b if k != "changes"}} for b in batches],
        "changes": all_changes,
        "n_written_cells": len(all_changes),
        "skipped": skipped,
        "n_skipped": len(skipped),
        "write_log": all_write_log,
        "failures": failures,
        "hostex_pms_verify": pms_verify,
        "meituan_mismatch": [],  # deprecated gate; kept empty for旧报告兼容
        "meituan_mismatch_deprecated": legacy_meituan_mismatch_note,
        "channel_side_evidence": channel_side,
        "zhukeyun_sync": zhukeyun_sync,
        "avail_meta": avail_meta,
        "kpi_month": kpi,
        "delta_bounds_pct": {
            "min": ro.DELTA_MIN_PCT,
            "max_up": ro.DELTA_MAX_UP_PCT,
            "max_down": ro.DELTA_MAX_DOWN_PCT,
        },
        "dry_run": args.dry_run,
        "ts": now.strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai"),
        "reasoning_overlay": True,
    }
    # expand batches with changes for email
    report["batch_details"] = batches

    if all_changes and not args.dry_run and report["ok"]:
        try:
            report["notify"] = notify_mod.notify_price_changes(
                report, trigger="推理写价")
        except Exception as e:
            report["notify"] = {
                "wechat": {"ok": True, "skipped": True, "reason": str(e)},
                "email_body": notify_mod.format_email_body(report, trigger="推理写价"),
            }
    else:
        report["notify"] = {
            "wechat": {"ok": True, "skipped": True,
                       "reason": "dry-run或无变更或失败" if args.dry_run or not report["ok"] or not all_changes
                       else "无"},
            "email_body": notify_mod.format_email_body(report, trigger="推理写价"),
        }

    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({
        "ok": report["ok"],
        "n_written_cells": len(all_changes),
        "n_skipped": len(skipped),
        "failures": failures,
        "dry_run": args.dry_run,
        "report": str(OUT),
    }, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
