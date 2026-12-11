#!/usr/bin/env python3
"""Hostex 销量快照（只读）。

口径（与 /workspace/sales-diagnosis-20261106 对齐，已用该批数据回归）：
- 时区 Asia/Shanghai
- 到手 net = rates.rate.amount - rates.commission.amount
- 多晚均摊到每间夜；取消不计售出，另计 cancel_room_nights
- 储值/会员充值不计（不在 Hostex stay rates）
- 月目标默认 70000 只算实际卖房到手
- 分母默认 24 间全开（config.capacity_rooms）

默认写报告到 fast-ops/out/，绝不改价/发信/写 automation 状态。
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from lib_common import (
    load_config,
    shanghai_now,
    prop_to_rt_from_cfg,
    room_caps_from_cfg,
    write_json,
    add_automation_path,
)


def stay_net(s: dict) -> float | None:
    rates = s.get("rates") or {}
    rate = (rates.get("rate") or {}).get("amount")
    if rate is None:
        return None
    comm = (rates.get("commission") or {}).get("amount") or 0
    return float(rate) - float(comm)


def stay_gross(s: dict) -> float | None:
    rates = s.get("rates") or {}
    rate = (rates.get("rate") or {}).get("amount")
    return float(rate) if rate is not None else None


def is_cancelled(s: dict) -> bool:
    return bool(s.get("cancelled_at")) or s.get("status") == "cancelled"


def fetch_reservations_live(cfg: dict, stop_before: date, token_path: Path) -> list[dict]:
    """Paginate GET /reservations newest-first until check_in < stop_before or pages exhausted."""
    limit = int(cfg.get("reservation_page_limit") or 100)
    max_pages = int(cfg.get("reservation_max_pages") or 40)
    timeout = int(cfg.get("reservation_timeout_sec") or 180)
    api = "https://api.hostex.io/v3"
    token = token_path.read_text(encoding="utf-8").strip()
    out: list[dict] = []
    seen: set[str] = set()
    offset = 0
    for page in range(max_pages):
        url = f"{api}/reservations?offset={offset}&limit={limit}"
        cmd = [
            "curl", "-sS", "--http1.1", "-X", "GET", url,
            "-H", f"Hostex-Access-Token: {token}",
            "-H", "Content-Type: application/json",
        ]
        last_err = None
        resp = None
        for attempt in range(3):
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
                resp = json.loads(r.stdout)
                break
            except Exception as e:
                last_err = e
                time.sleep(1.5 * (attempt + 1))
        if resp is None:
            raise RuntimeError(f"reservations fetch failed offset={offset}: {last_err}")
        if resp.get("error_code") != 200:
            raise RuntimeError(
                f"reservations API error offset={offset} code={resp.get('error_code')} "
                f"msg={resp.get('error_msg')}"
            )
        batch = (resp.get("data") or {}).get("reservations") or []
        if not batch:
            break
        oldest_ci = None
        for s in batch:
            key = s.get("stay_code") or s.get("reservation_code") or json.dumps(s, sort_keys=True)[:80]
            if key in seen:
                continue
            seen.add(key)
            out.append(s)
            try:
                ci = datetime.strptime(s["check_in_date"], "%Y-%m-%d").date()
            except Exception:
                continue
            oldest_ci = ci if oldest_ci is None else min(oldest_ci, ci)
        # stop when this page's oldest check-in is already before our lookback
        if oldest_ci is not None and oldest_ci < stop_before and page >= 2:
            # keep going one more page for multi-night that started earlier but still overlap
            # actually multi-night with early CI would appear when booked recently at front;
            # older pages needed for historical nights. Continue until oldest_ci << stop_before
            if oldest_ci < (stop_before - timedelta(days=7)):
                break
        if len(batch) < limit:
            break
        offset += limit
    return out


def expand_rows(
    stays: list[dict],
    p2r: dict[int, str],
    start: date,
    end: date,
) -> list[dict]:
    rows: list[dict] = []
    for s in stays:
        if s.get("status") == "denied":
            continue
        try:
            ci = datetime.strptime(s["check_in_date"], "%Y-%m-%d").date()
            co = datetime.strptime(s["check_out_date"], "%Y-%m-%d").date()
        except Exception:
            continue
        nights = (co - ci).days
        if nights <= 0:
            continue
        net = stay_net(s)
        gross = stay_gross(s)
        if net is None:
            continue
        per_net = net / nights
        per_gross = (gross / nights) if gross is not None else 0.0
        rt = p2r.get(s.get("property_id"), "?")
        ch = s.get("channel_type") or "?"
        cancelled = is_cancelled(s)
        d = ci
        while d < co:
            if start <= d <= end:
                rows.append(
                    {
                        "date": d.isoformat(),
                        "rt": rt,
                        "ch": ch,
                        "net": per_net,
                        "gross": per_gross,
                        "cancelled": cancelled,
                        "status": s.get("status"),
                    }
                )
            d += timedelta(days=1)
    return rows


def summarize_window(
    label: str,
    start: date,
    end: date,
    stays: list[dict],
    p2r: dict[int, str],
    capacity_rooms: int,
) -> dict:
    rows = expand_rows(stays, p2r, start, end)
    sold = [r for r in rows if (not r["cancelled"]) and r["status"] == "accepted"]
    canc = [r for r in rows if r["cancelled"]]
    nights = (end - start).days + 1
    cap = nights * capacity_rooms
    net = sum(r["net"] for r in sold)
    gross = sum(r["gross"] for r in sold)
    rn = len(sold)
    by_rt: dict[str, int] = defaultdict(int)
    by_ch: dict[str, int] = defaultdict(int)
    daily_map: dict[str, dict] = {}
    for r in sold:
        by_rt[r["rt"]] += 1
        by_ch[r["ch"]] += 1
        d = daily_map.setdefault(
            r["date"],
            {"date": r["date"], "sold": 0, "net": 0.0, "by_ch": defaultdict(int), "by_rt": defaultdict(int)},
        )
        d["sold"] += 1
        d["net"] += r["net"]
        d["by_ch"][r["ch"]] += 1
        d["by_rt"][r["rt"]] += 1
    daily = []
    for ds in sorted(daily_map):
        d = daily_map[ds]
        daily.append(
            {
                "date": ds,
                "sold": d["sold"],
                "net": round(d["net"], 2),
                "occ": round(d["sold"] / capacity_rooms, 3) if capacity_rooms else 0,
                "by_ch": dict(d["by_ch"]),
                "by_rt": dict(d["by_rt"]),
            }
        )
    return {
        "label": label,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "nights": nights,
        "sold_room_nights": rn,
        "capacity": cap,
        "occ": round(rn / cap, 4) if cap else 0,
        "net": round(net, 2),
        "gross": round(gross, 2),
        "ADR_net": round(net / rn, 2) if rn else 0,
        "RevPAR_net": round(net / cap, 2) if cap else 0,
        "cancel_room_nights": len(canc),
        "by_rt": dict(by_rt),
        "by_ch": dict(by_ch),
        "daily": daily,
    }


def empty_nights(future: dict, capacity_rooms: int) -> list[dict]:
    """Days in future window with sold==0 or low occ — for 空房 readout."""
    start = datetime.strptime(future["start"], "%Y-%m-%d").date()
    end = datetime.strptime(future["end"], "%Y-%m-%d").date()
    sold_by = {d["date"]: d["sold"] for d in future.get("daily") or []}
    out = []
    d = start
    while d <= end:
        ds = d.isoformat()
        sold = int(sold_by.get(ds, 0))
        rem = capacity_rooms - sold
        out.append(
            {
                "date": ds,
                "sold": sold,
                "empty_est": rem,
                "occ": round(sold / capacity_rooms, 3) if capacity_rooms else 0,
            }
        )
        d += timedelta(days=1)
    return out


def build_snapshot(cfg: dict, stays: list[dict], as_of: date, source: str) -> dict:
    p2r = prop_to_rt_from_cfg(cfg)
    caps = room_caps_from_cfg(cfg)
    capacity = int(cfg.get("capacity_rooms") or sum(caps.values()))
    target = int(cfg.get("monthly_net_target") or 70000)
    past_n = int(cfg.get("default_past_days") or 28)
    future_n = int(cfg.get("default_future_days") or 14)

    today = as_of
    # complete past nights exclude today
    past7_end = today - timedelta(days=1)
    past7_start = past7_end - timedelta(days=6)
    past14_start = past7_end - timedelta(days=13)
    past28_start = past7_end - timedelta(days=27)
    month_start = today.replace(day=1)
    month_complete_end = today - timedelta(days=1)
    future_start = today + timedelta(days=1)
    future_end = today + timedelta(days=future_n)

    windows = {
        "today": summarize_window("today", today, today, stays, p2r, capacity),
        "past_7": summarize_window("past_7_complete", past7_start, past7_end, stays, p2r, capacity),
        "past_14": summarize_window("past_14_complete", past14_start, past7_end, stays, p2r, capacity),
        "past_28": summarize_window("past_28_complete", past28_start, past7_end, stays, p2r, capacity),
        "month_complete": summarize_window(
            "month_complete_nights",
            month_start,
            month_complete_end if month_complete_end >= month_start else month_start,
            stays,
            p2r,
            capacity,
        )
        if month_complete_end >= month_start
        else summarize_window("month_complete_nights", month_start, month_start, stays, p2r, capacity),
        "month_incl_today": summarize_window(
            "month_incl_today", month_start, today, stays, p2r, capacity
        ),
        "future_14": summarize_window(
            f"future_{future_n}", future_start, future_end, stays, p2r, capacity
        ),
    }
    # if month just started (day==1), month_complete empty
    if today.day == 1:
        windows["month_complete"] = {
            "label": "month_complete_nights",
            "start": month_start.isoformat(),
            "end": None,
            "nights": 0,
            "sold_room_nights": 0,
            "capacity": 0,
            "occ": 0,
            "net": 0,
            "gross": 0,
            "ADR_net": 0,
            "RevPAR_net": 0,
            "cancel_room_nights": 0,
            "by_rt": {},
            "by_ch": {},
            "daily": [],
            "note": "月初无完整夜",
        }

    mc = windows["month_complete"]
    mc_nights = int(mc.get("nights") or 0)
    mc_net = float(mc.get("net") or 0)
    daily_avg = (mc_net / mc_nights) if mc_nights else 0
    # days in month
    if month_start.month == 12:
        next_month = month_start.replace(year=month_start.year + 1, month=1, day=1)
    else:
        next_month = month_start.replace(month=month_start.month + 1, day=1)
    days_in_month = (next_month - month_start).days
    incl = windows["month_incl_today"]
    incl_net = float(incl.get("net") or 0)
    elapsed_incl = (today - month_start).days + 1
    pace = {
        "target_monthly_net": target,
        "month": month_start.strftime("%Y-%m"),
        "days_in_month": days_in_month,
        "complete_nights": mc_nights,
        "complete_net": round(mc_net, 2),
        "complete_daily_avg": round(daily_avg, 2),
        "implied_month_if_continue_complete_only": round(daily_avg * days_in_month, 2) if mc_nights else None,
        "incl_today_net_est": round(incl_net, 2),
        "implied_month_incl_today": round((incl_net / elapsed_incl) * days_in_month, 2)
        if elapsed_incl
        else None,
        "needed_daily_avg_for_target": round(target / days_in_month, 2),
        "gap_vs_target_complete_pace": round(target - (daily_avg * days_in_month), 2)
        if mc_nights
        else None,
        "rule": "月目标只算实际卖房到手；储值不计",
    }

    empty = empty_nights(windows["future_14"], capacity)
    empty_days = sum(1 for x in empty if x["sold"] == 0)
    future_empty_rn = sum(x["empty_est"] for x in empty)

    now = shanghai_now()
    return {
        "title": "Hostex 销量快照",
        "as_of": now.strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai"),
        "as_of_date": today.isoformat(),
        "source": source,
        "method": "只读；net=rate-commission；取消不计售出；储值不计；分母全开房间",
        "capacity_rooms": capacity,
        "monthly_net_target": target,
        "windows": windows,
        "month_pace": pace,
        "future_empty": {
            "days": empty,
            "fully_empty_days": empty_days,
            "empty_room_nights_est": future_empty_rn,
            "note": "空房≈capacity-已订；未扣维修关房（可用 availabilities 交叉）",
        },
        "brief_zh": _brief_zh(windows, pace, empty_days, future_empty_rn),
    }


def _brief_zh(windows: dict, pace: dict, empty_days: int, empty_rn: int) -> str:
    t = windows["today"]
    m = windows["month_incl_today"]
    p7 = windows["past_7"]
    f = windows["future_14"]
    implied = pace.get("implied_month_incl_today")
    target = pace["target_monthly_net"]
    lines = [
        f"今日：间夜{t['sold_room_nights']}/{t['capacity']} Occ{t['occ']*100:.1f}% 到手{t['net']:.0f}",
        f"本月含今日：间夜{m['sold_room_nights']} 到手{m['net']:.0f}；完整夜日均{pace.get('complete_daily_avg')}",
        f"近7完整夜：Occ{p7['occ']*100:.1f}% 到手{p7['net']:.0f} ADR{p7['ADR_net']}",
        f"未来{f['nights']}日已订{f['sold_room_nights']}间夜/估到手{f['net']:.0f}；全空日{empty_days}、空房间夜估{empty_rn}",
    ]
    if implied is not None:
        lines.append(
            f"相对月目标{target}：外推≈{implied:.0f}（{'未达标' if implied < target else '节奏达标'}）"
        )
    lines.append("口径：卖房到手；储值不计；Asia/Shanghai")
    return "；".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="Hostex 销量快照（只读）")
    ap.add_argument("--config", default=None, help="fast-ops config.json")
    ap.add_argument("--from-file", help="本地 reservations JSON（含 reservations 数组）")
    ap.add_argument("--as-of", help="业务日 YYYY-MM-DD，默认上海今天")
    ap.add_argument("--no-live", action="store_true", help="禁止打 API（必须 --from-file）")
    ap.add_argument("--save-cache", action="store_true", help="把拉取的订单缓存到 out/")
    args = ap.parse_args()

    cfg = load_config(args.config)
    now = shanghai_now()
    as_of = datetime.strptime(args.as_of, "%Y-%m-%d").date() if args.as_of else now.date()

    source = ""
    stays: list[dict]
    if args.from_file:
        raw = json.loads(Path(args.from_file).read_text(encoding="utf-8"))
        stays = raw["reservations"] if isinstance(raw, dict) and "reservations" in raw else raw
        source = f"file:{args.from_file}"
    else:
        if args.no_live:
            print(json.dumps({"ok": False, "error": "no_live requires --from-file"}, ensure_ascii=False))
            return 2
        # lookback: past 28 complete + month start + buffer for multi-night
        stop_before = min(as_of.replace(day=1), as_of - timedelta(days=35)) - timedelta(days=7)
        token_path = Path(cfg["token_path"])
        if not token_path.exists():
            print(json.dumps({"ok": False, "error": f"missing token at {token_path}"}, ensure_ascii=False))
            return 2
        stays = fetch_reservations_live(cfg, stop_before, token_path)
        source = f"live:/reservations n={len(stays)}"
        if args.save_cache:
            cache = Path(cfg["out_dir"]) / f"reservations_cache_{as_of.isoformat()}.json"
            write_json(
                cache,
                {
                    "fetched_at": now.strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai"),
                    "count": len(stays),
                    "reservations": stays,
                },
            )

    snap = build_snapshot(cfg, stays, as_of, source)
    out_path = Path(cfg["out_dir"]) / f"sales_snapshot_{as_of.isoformat()}.json"
    write_json(out_path, snap)
    md_path = Path(cfg["out_dir"]) / f"sales_snapshot_{as_of.isoformat()}.md"
    md_path.write_text(
        f"# 销量快照 {snap['as_of']}\n\n{snap['brief_zh']}\n\n详情 JSON：`{out_path}`\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "ok": True,
                "as_of": snap["as_of"],
                "source": source,
                "brief_zh": snap["brief_zh"],
                "month_pace": snap["month_pace"],
                "today": {
                    "sold": snap["windows"]["today"]["sold_room_nights"],
                    "occ": snap["windows"]["today"]["occ"],
                    "net": snap["windows"]["today"]["net"],
                },
                "future_14_sold": snap["windows"]["future_14"]["sold_room_nights"],
                "out_json": str(out_path),
                "out_md": str(md_path),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
