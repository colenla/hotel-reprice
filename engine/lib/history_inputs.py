"""Assemble historical inputs for LLM — does not invent prices.

Caliber notes (limitations must travel with every bundle):
- listing/calendar P = 挂牌卖价 (Meituan standard sell), not guest paid / contract
- weekday_listing_refs = 可与挂牌 P 比较的历史星期几参考（2026-11-26 确认口径）。
  禁止把合同应得（ACCOMMODATION）直接和挂牌比，禁止用合同应得×2 当挂牌。
- reservation rates when available = 成交相关；prior revenue CSVs may mix calibers
- capture times are file pulled_at; not a continuous tick history
"""
from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

from .date_scope import valid_stay_date
from .constants import ANCHOR_CSV, WRITE_DATE_HI, WRITE_DATE_LO
from .listing_comparable_adr import CALIBER as LISTING_ADR_CALIBER, weekday_listing_refs

MEITUAN_CSV = Path(
    "/workspace/deliverables/keyi-official-calendar-20261119-now/03_meituan_standard_sell_P.csv"
)
INV_CSV = Path(
    "/workspace/deliverables/keyi-official-calendar-20261119-now/02_physical_inventory_by_room_type.csv"
)
WRITE_VERIFY = Path(
    "/workspace/deliverables/keyi-proposed-prices-20261119-write/01_verify_changed_cells.csv"
)


def _read_csv(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    with path.open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def build_history_bundle(as_of_stay_date: str | None = None) -> dict[str, Any]:
    meituan = _read_csv(MEITUAN_CSV)
    inv = _read_csv(INV_CSV)
    verify = _read_csv(WRITE_VERIFY)
    freeze = _read_csv(Path(ANCHOR_CSV))

    listing_series = []
    capture = None
    for r in meituan:
        capture = capture or r.get("pulled_at")
        listing_series.append({
            "stay_date": r["date"],
            "room_type": r["room_type"],
            "P_listing_meituan": int(float(r["meituan_standard_sell_P"]))
            if r.get("meituan_standard_sell_P") not in (None, "")
            else None,
            "caliber": "listing_sell_P_meituan_standard",
        })

    inv_rows = []
    for r in inv:
        inv_rows.append({
            "stay_date": r["date"],
            "room_type": r["room_type"],
            "capacity": int(r["capacity_rooms"]) if r.get("capacity_rooms") else None,
            "available": int(r["available_rooms"]) if r.get("available_rooms") not in (None, "") else None,
            "caliber": "physical_availability_hostex_properties",
            "pulled_at": r.get("pulled_at"),
        })

    freeze_rows = [
        {
            "stay_date": r["stay_date"],
            "room_type": r["room_type"],
            "P": int(r["P_anchor"]),
            "caliber": "temp_freeze_strategy_seed_postwrite_22_30",
        }
        for r in freeze
        if valid_stay_date(r["stay_date"])
    ]

    # completeness for window
    keys = {(r["stay_date"], r["room_type"]) for r in freeze_rows}
    has_listing_for_window = any(
        valid_stay_date(r["stay_date"]) and r["P_listing_meituan"] is not None
        for r in listing_series
    )

    listing_adr = weekday_listing_refs()
    has_listing_adr = bool((listing_adr.get("by_room") or {}) and (listing_adr.get("coverage") or {}).get("n_rows"))
    gaps = []
    if not (keys and has_listing_for_window):
        gaps.append("insufficient_history_or_freeze_for_window")
    if not has_listing_adr:
        gaps.append("missing_listing_comparable_adr")

    sources = [
            {
                "name": "meituan_calendar_listing",
                "path": str(MEITUAN_CSV),
                "caliber": "挂牌卖价 listing sell P",
                "pulled_at": capture,
                "limitation": "单次官方日历快照，非连续成交序列；携程读回约为净底价约0.88不可当第二套卖价",
            },
            {
                "name": "physical_inventory",
                "path": str(INV_CSV),
                "caliber": "物理可售间数 GET /availabilities",
                "pulled_at": (inv[0].get("pulled_at") if inv else None),
                "limitation": "快照；与渠道套餐库存不同",
            },
            {
                "name": "temp_freeze_22_30",
                "path": ANCHOR_CSV,
                "caliber": "已写核验后的临时策略种子",
                "limitation": "仅覆盖文件所列日期，不是月首大模型月度锚；缺其他月份的锚须由月度LLM流程补齐，不能跨月复制，也不需要另行日期授权",
            },
            {
                "name": "postwrite_verify_cells",
                "path": str(WRITE_VERIFY),
                "n_rows": len(verify),
                "caliber": "写后核对格",
            },
            {
                "name": "weekday_listing_comparable_adr",
                "path": (listing_adr.get("coverage") or {}).get("source_path"),
                "caliber": LISTING_ADR_CALIBER,
                "pulled_at": None,
                "limitation": (
                    "可与挂牌 P 比较的历史星期几参考（中位数优先，分渠道）。"
                    "合同应得仅作诊断字段。覆盖以源表为准，不是实时全量。"
                    "禁止把合同应得直接和挂牌比，禁止合同应得×2 当挂牌。"
                ),
                "coverage": listing_adr.get("coverage"),
            },
        ]
    return {
        "as_of_stay_date": as_of_stay_date,
        "write_window": [WRITE_DATE_LO, WRITE_DATE_HI],
        "sources": sources,
        "listing_series": listing_series,
        "inventory_snapshot": inv_rows,
        "freeze_strategy_seed": freeze_rows,
        "weekday_listing_refs": listing_adr,
        "has_listing_comparable_adr": has_listing_adr,
        "has_minimum_history_for_window": bool(keys) and has_listing_for_window and has_listing_adr,
        "gaps": gaps,
    }
