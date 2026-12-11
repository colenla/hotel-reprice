#!/usr/bin/env python3
"""挂牌核对：Hostex calendar 美团 vs 微店 zhukeyun≈美团×0.5（只读）。

复用 automation/hostex_pricing_lib.find_zhukeyun_half_mismatches 与 fetch_calendar。
可选附带携程价旁证（不作半价门闩）。
只写 fast-ops/out/，不写价、不发信、不改状态。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

from lib_common import load_config, shanghai_now, add_automation_path, write_json


def main() -> int:
    ap = argparse.ArgumentParser(description="Hostex 挂牌核对（只读）")
    ap.add_argument("--config", default=None)
    ap.add_argument("--start", help="YYYY-MM-DD，默认今天")
    ap.add_argument("--end", help="YYYY-MM-DD，默认 start+default_audit_days-1")
    ap.add_argument("--days", type=int, help="从 start 起天数（含），覆盖 --end")
    ap.add_argument("--tol", type=int, help="半价容差元，默认 config")
    ap.add_argument("--with-ctrip", action="store_true", help="附带携程挂牌旁证列")
    args = ap.parse_args()

    cfg = load_config(args.config)
    add_automation_path(cfg)
    from hostex_pricing_lib import (
        find_zhukeyun_half_mismatches,
        load_listing_map,
        fetch_calendar,
        half_of_meituan,
    )

    now = shanghai_now()
    start = args.start or now.strftime("%Y-%m-%d")
    if args.days:
        end = (
            datetime.strptime(start, "%Y-%m-%d") + timedelta(days=int(args.days) - 1)
        ).strftime("%Y-%m-%d")
    else:
        default_days = int(cfg.get("default_audit_days") or 14)
        end = args.end or (
            datetime.strptime(start, "%Y-%m-%d") + timedelta(days=default_days - 1)
        ).strftime("%Y-%m-%d")
    tol = int(args.tol if args.tol is not None else cfg.get("price_audit_tol") or 1)

    half = find_zhukeyun_half_mismatches(start, end, tol=tol)
    rows = []
    # build dense rows for report (meituan present cells)
    lm = load_listing_map()
    mt = [x for x in lm if x.get("channel_type") == "meituan_hotel"]
    zk = [x for x in lm if x.get("channel_type") == "zhukeyun"]
    ct = [x for x in lm if x.get("channel_type") == "ctrip"]
    id2 = {x["listing_id"]: x for x in lm}
    mt_cal = fetch_calendar(mt, start, end)
    zk_cal = fetch_calendar(zk, start, end)
    ct_cal = fetch_calendar(ct, start, end) if args.with_ctrip else {"data": {"listings": []}}

    def index(cal):
        got = {}
        for L in (cal.get("data") or {}).get("listings") or []:
            meta = id2.get(L["listing_id"])
            if not meta:
                continue
            for day in L.get("calendar") or []:
                if day.get("price") is not None:
                    key = (meta["room_type"], day["date"])
                    # first listing wins for meituan multi-listing
                    got.setdefault(key, float(day["price"]))
        return got

    mt_got = index(mt_cal)
    zk_got = index(zk_cal)
    ct_got = index(ct_cal) if args.with_ctrip else {}

    rts = sorted({x["room_type"] for x in zk})
    d0 = datetime.strptime(start, "%Y-%m-%d")
    d1 = datetime.strptime(end, "%Y-%m-%d")
    n_ok = 0
    n_bad = 0
    n_missing_mt = 0
    mismatches = []
    while d0 <= d1:
        ds = d0.strftime("%Y-%m-%d")
        for rt in rts:
            mt_p = mt_got.get((rt, ds))
            zk_p = zk_got.get((rt, ds))
            if mt_p is None:
                n_missing_mt += 1
                continue
            expect = half_of_meituan(mt_p)
            aligned = zk_p is not None and abs(float(zk_p) - float(expect)) <= tol
            row = {
                "rt": rt,
                "date": ds,
                "meituan": mt_p,
                "zhukeyun": zk_p,
                "mt_x05": expect,
                "zk_match_half": aligned,
            }
            if args.with_ctrip:
                row["ctrip"] = ct_got.get((rt, ds))
            rows.append(row)
            if aligned:
                n_ok += 1
            else:
                n_bad += 1
                mismatches.append(row)
        d0 += timedelta(days=1)

    report = {
        "title": "Hostex 挂牌核对",
        "as_of": now.strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai"),
        "range": [start, end],
        "tol": tol,
        "rule": "zhukeyun = round(meituan * 0.5)；门闩读 Hostex calendar，非 OTA 滞后",
        "ok": n_bad == 0
        and mt_cal.get("error_code") == 200
        and zk_cal.get("error_code") == 200,
        "n_ok": n_ok,
        "n_mismatch": n_bad,
        "n_missing_meituan": n_missing_mt,
        "mismatches": mismatches,
        "api": {
            "meituan_calendar": mt_cal.get("error_code"),
            "zhukeyun_calendar": zk_cal.get("error_code"),
            "ctrip_calendar": ct_cal.get("error_code") if args.with_ctrip else None,
            "lib_helper": {
                "ok": half.get("ok"),
                "n_ok": half.get("n_ok"),
                "n_mismatch": half.get("n_mismatch"),
            },
        },
        "sample_ok_rows": [r for r in rows if r.get("zk_match_half")][:5],
        "rows": rows,
        "brief_zh": (
            f"{start}～{end} 半价核对：对齐{n_ok} 偏差{n_bad} 美团缺价格{n_missing_mt}；"
            + ("全部对齐。" if n_bad == 0 else f"首条偏差 {mismatches[0]['rt']} {mismatches[0]['date']} "
               f"美团{mismatches[0]['meituan']} 微店{mismatches[0]['zhukeyun']} 期望{mismatches[0]['mt_x05']}。")
        ),
    }
    out = Path(cfg["out_dir"]) / f"price_audit_{start}_{end}.json"
    write_json(out, report)
    print(
        json.dumps(
            {
                "ok": report["ok"],
                "as_of": report["as_of"],
                "range": report["range"],
                "n_ok": n_ok,
                "n_mismatch": n_bad,
                "mismatches_preview": mismatches[:10],
                "brief_zh": report["brief_zh"],
                "out_json": str(out),
            },
            ensure_ascii=False,
        )
    )
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
