#!/usr/bin/env python3
"""Weekday listing-comparable historical refs. Default: local confirmed pack, no Hostex POST.

Replaces the old morning helper that emitted ADR_合同应得 as if it could be
compared with listing P. This binary never POSTs channel prices and, by
default, never calls the Hostex API (it reads the 2026-11-26 cleaned night
table). Optional --night-level-csv points at another cleaned table.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lib.listing_comparable_adr import (  # noqa: E402
    CALIBER,
    DEFAULT_NIGHT_LEVEL,
    ROOM_TYPES,
    weekday_listing_refs,
)

SH = timezone(timedelta(hours=8))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--night-level-csv", default=str(DEFAULT_NIGHT_LEVEL))
    ap.add_argument("--out-json", help="write full by-room by-dow payload")
    ap.add_argument("--as-of-dow", type=int, help="ISO weekday 1-7 to print first (default: all)")
    args = ap.parse_args()
    src = Path(args.night_level_csv)
    if not src.is_file():
        print(json.dumps({"error": "missing_night_level_csv", "path": str(src), "channel_price_post": False}, ensure_ascii=False))
        return 2
    bundle = weekday_listing_refs(path=src)
    pulled_at = datetime.now(SH).strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai")
    bundle["pulled_at"] = pulled_at
    bundle["channel_price_post"] = False
    bundle["hostex_api_called"] = False

    if args.out_json:
        Path(args.out_json).write_text(json.dumps(bundle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def rows_for(dow: int):
        out = []
        for rt in ROOM_TYPES:
            ref = (bundle.get("by_room") or {}).get(rt, {}).get(str(dow)) or {}
            out.append({
                "room_type": rt,
                "dow_iso": dow,
                "dow_cn": ref.get("dow_cn"),
                "caliber": CALIBER,
                "P_ref_primary": ref.get("P_ref_primary"),
                "P_ref_primary_source": ref.get("P_ref_primary_source"),
                "P_ref_is_listing_comparable": True,
                "meituan_listing_mean": (ref.get("meituan") or {}).get("mean"),
                "meituan_listing_median": (ref.get("meituan") or {}).get("median"),
                "meituan_n": (ref.get("meituan") or {}).get("n"),
                "ctrip_listing_if_now_50off_mean": (ref.get("ctrip") or {}).get("mean"),
                "ctrip_listing_if_now_50off_median": (ref.get("ctrip") or {}).get("median"),
                "ctrip_n": (ref.get("ctrip") or {}).get("n"),
                "flags": ref.get("flags"),
                "contract_yingde_diagnostic_do_not_compare": {
                    "meituan": (ref.get("meituan") or {}).get("contract_yingde_diagnostic_only"),
                    "ctrip": (ref.get("ctrip") or {}).get("contract_yingde_diagnostic_only"),
                },
            })
        return out

    summary = {
        "pulled_at": pulled_at,
        "caliber": CALIBER,
        "note": (
            "P_ref_primary 可与挂牌 P 比较（中位数优先）。"
            "合同应得只在 diagnostic 字段，禁止直接和挂牌比，禁止 ×2 当挂牌。"
            "默认读取本地已清洗间夜表，不调用 Hostex，不写价。"
        ),
        "source_csv": str(src),
        "coverage": bundle.get("coverage"),
        "sunday": rows_for(7),
        "saturday": rows_for(6),
        "friday": rows_for(5),
        "wrote": args.out_json,
        "pii": False,
        "channel_price_post": False,
        "hostex_api_called": False,
    }
    if args.as_of_dow:
        summary["as_of_dow"] = rows_for(args.as_of_dow)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
