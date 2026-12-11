#!/usr/bin/env python3
"""按用户确认的 preview would_write 格写 Hostex：用 P_final，不重算 overlay。

一次性授权工具；非常态链路。不得用于当天填量砍价；D+0 应走 same_day 总则。"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from hostex_pricing_lib import (
    load_listing_map, load_room_caps, write_prices,
    fetch_property_avail_range, fetch_calendar,
    verify_write_hostex_pms, optional_channel_side_evidence,
    listings_ota_write, sync_zhukeyun_half,
)
import notify as notify_mod

PREVIEW = Path(__file__).resolve().parent / "nov2026_reasoning_plan_preview.json"
OUT = Path(__file__).resolve().parent / "last_reasoning_write_report.json"
TOL = 10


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
    now = datetime.now()
    preview = json.loads(PREVIEW.read_text())
    assert preview.get("generated_at") == "2026-11-01 15:30:43 Asia/Shanghai", preview.get("generated_at")
    cells = [c for c in preview.get("cells") or []
             if c.get("would_write") is True or c.get("action") == "would_write"]
    caps = load_room_caps()
    lm = load_listing_map()
    id2 = {x["listing_id"]: x for x in lm}

    date_min = min(c["date"] for c in cells)
    date_max = max(c["date"] for c in cells)
    avail, avail_meta = fetch_property_avail_range(date_min, date_max)
    if not avail_meta.get("ok"):
        report = {
            "ok": False, "error": "avail_failed", "avail_meta": avail_meta,
            "mode": "reasoning_confirmed_month_write",
            "preview_generated_at": preview.get("generated_at"),
            "ts": now.strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai"),
        }
        OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1

    # refresh live from meituan calendar (for tol skip only; not write gate)
    mt = [x for x in lm if x["channel_type"] == "meituan_hotel"]
    cal = fetch_calendar(mt, date_min, date_max)
    live = {}
    for L in (cal.get("data") or {}).get("listings") or []:
        meta = id2.get(L["listing_id"])
        if not meta:
            continue
        for day in L.get("calendar") or []:
            key = (meta["room_type"], day["date"])
            if key not in live and day.get("price") is not None:
                live[key] = float(day["price"])

    all_write_log = []
    all_changes = []
    all_targets = []
    skipped_new_orders = []
    skipped_tol_refresh = []
    failures = []

    for c in cells:
        rt, ds = c["rt"], c["date"]
        P_final = int(c["P_final"])
        cap = caps.get(rt, c.get("cap"))
        rem = avail.get(rt, {}).get(ds, cap)
        live_p = live.get((rt, ds))
        if live_p is None and c.get("live") is not None:
            live_p = float(c["live"])

        base = {
            "rt": rt, "date": ds,
            "P_final": P_final, "P_new": P_final, "P_reason": int(c.get("P_reason") or P_final),
            "P_rule": c.get("P_rule"),
            "P_cur": int(live_p) if live_p is not None else c.get("live"),
            "P_live": int(live_p) if live_p is not None else c.get("live"),
            "reason_short": c.get("reason_short"),
            "rem": rem, "cap": cap,
            "rho": round(rem / cap, 3) if cap else None,
            "action": "confirmed_month_write",
            "trigger_source": "11月推理价确认实写",
            "preview_diff_live": c.get("diff_live"),
        }

        if rem is not None and cap is not None and rem < cap:
            skipped_new_orders.append({**base, "skip": "new_order", "reason": "has_orders"})
            continue
        if live_p is not None and abs(P_final - live_p) <= TOL:
            skipped_tol_refresh.append({**base, "skip": "tol_refresh", "reason": "within_tol_refresh"})
            continue

        all_changes.append(base)
        all_targets.append((rt, ds, P_final))
        logs = write_cell(lm, rt, ds, P_final)
        all_write_log.extend(logs)
        if not all(x["ok"] for x in logs):
            failures.append(f"write:{rt}/{ds}")

    # retry failed write API only
    failed_cells = {
        (x["rt"], x["date"], x["price"])
        for x in all_write_log if not x.get("ok") and x.get("date")
    }
    if failed_cells:
        for rt, ds, P in sorted(failed_cells):
            logs = write_cell(lm, rt, ds, int(P))
            all_write_log.extend(logs)
            time.sleep(0.12)
            if all(x["ok"] for x in logs):
                failures = [f for f in failures if f != f"write:{rt}/{ds}"]
            else:
                if f"write:{rt}/{ds}" not in failures:
                    failures.append(f"write:{rt}/{ds}")

    pms_verify = None
    channel_side = []
    mismatches = []
    if all_targets:
        dates = sorted({ds for _, ds, _ in all_targets})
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
        for ch in all_changes:
            key = (ch["rt"], ch["date"])
            ch["verify"] = [{
                "ok": key not in mm_set,
                "note": "hostex_pms_write",
                "source": "hostex_pms",
            }]

    zhukeyun_sync = None
    if all_targets:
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

    by_rt = {}
    for ch in all_changes:
        rt = ch["rt"]
        by_rt.setdefault(rt, {"n": 0, "prices": []})
        by_rt[rt]["n"] += 1
        by_rt[rt]["prices"].append(ch["P_final"])
    for rt, v in by_rt.items():
        v["avg_P_final"] = round(sum(v["prices"]) / len(v["prices"]), 1) if v["prices"] else None
        del v["prices"]

    write_ok = sum(1 for x in all_write_log if x.get("ok"))
    report = {
        "ok": len(failures) == 0,
        "empty_change": len(all_changes) == 0,
        "mode": "reasoning_confirmed_month_write",
        "preview_generated_at": preview.get("generated_at"),
        "preview_path": str(PREVIEW),
        "as_of": preview.get("as_of"),
        "range": preview.get("range"),
        "tol_abs": TOL,
        "n_preview_would_write": len(cells),
        "n_written_cells": len(all_changes),
        "n_written": len(all_changes),
        "write_prices_calls": len(all_write_log),
        "write_ok_calls": write_ok,
        "n_skipped_new_orders": len(skipped_new_orders),
        "n_skipped_tol_refresh": len(skipped_tol_refresh),
        "changes": all_changes,
        "skipped": {
            "new_orders": skipped_new_orders,
            "tol_refresh": skipped_tol_refresh,
        },
        "skipped_new_orders": skipped_new_orders,
        "skipped_tol_refresh": skipped_tol_refresh,
        "write_log": all_write_log,
        "failures": failures,
        "hostex_pms_verify": pms_verify,
        "meituan_mismatch": [],
        "meituan_mismatch_deprecated": (
            "已废止 meituan_mismatch 阻塞；OTA calendar 仅旁证 channel_lag_ok，"
            "主结论见 hostex_pms_verify / source=hostex_pms"
        ),
        "channel_side_evidence": channel_side,
        "zhukeyun_sync": zhukeyun_sync,
        "avail_meta": avail_meta,
        "by_rt": by_rt,
        "delta_bounds_pct": preview.get("delta_bounds_pct") or {
            "min": 0.03, "max_up": 0.12, "max_down": 0.18,
        },
        "kpi": preview.get("kpi"),
        "ts": now.strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai"),
        "reasoning_overlay": False,
        "note": "写入确认清单 P_final；未重算 overlay",
    }
    # normalize delta_bounds for notify
    db = report["delta_bounds_pct"]
    if "MIN" in db and "min" not in db:
        report["delta_bounds_pct"] = {
            "min": db.get("MIN", 0.03),
            "max_up": db.get("MAX_UP", 0.12),
            "max_down": db.get("MAX_DOWN", 0.18),
        }

    report["notify"] = {
        "wechat": {"ok": True, "skipped": True, "reason": "gmail_direct_only"},
        "email_body": notify_mod.format_email_body(report, trigger="11月推理价确认实写"),
    }

    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    summary = {
        "ok": report["ok"],
        "n_written": len(all_changes),
        "n_skipped_new_orders": len(skipped_new_orders),
        "n_skipped_tol_refresh": len(skipped_tol_refresh),
        "write_prices_calls": len(all_write_log),
        "pms_ok": (pms_verify or {}).get("ok"),
        "n_mismatch": len(mismatches),
        "failures": failures[:20],
        "report": str(OUT),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
