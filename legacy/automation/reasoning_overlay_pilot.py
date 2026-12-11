#!/usr/bin/env python3
"""推理修正层试点：规则初值 vs 启发式推理修正（只读，绝不写价）。

叠在 same_day / weekly_forward v2 之上，不替换规则。
冲突=推理价越出「以 P_rule 为中心的规则带」才裁到沿；带内听推理（保留 P_raw）。
规则价只作上下限边界，不是硬覆盖。经济地板/T1–T6 硬约束仍属规则层写价；
本试点对照层按规则带裁减。

用法:
  python3 legacy/automation/reasoning_overlay_pilot.py
  python3 .../reasoning_overlay_pilot.py --as-of 2026-11-01

报告:
  legacy/automation/reasoning_overlay_pilot_report.json
  legacy/automation/reasoning_overlay_pilot_report_b18.json  # 下18%/上12%边界标签
  legacy/automation/reasoning_overlay_pilot_report_clipfix.json  # 规则带裁减修正后
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from hostex_pricing_lib import (  # noqa: E402
    DATA,
    CN_DOW,
    compute_forward_price,
    fetch_calendar,
    fetch_property_avail_range,
    load_listing_map,
    load_price_hist,
    load_room_caps,
    prop_to_rt,
    round10,
)
import same_day_reprice as sd  # noqa: E402
import reasoning_overlay as ro  # noqa: E402

REPORT_PATH = Path(__file__).resolve().parent / "reasoning_overlay_pilot_report.json"
REPORT_PATH_B18 = Path(__file__).resolve().parent / "reasoning_overlay_pilot_report_b18.json"
REPORT_PATH_CLIPFIX = Path(__file__).resolve().parent / "reasoning_overlay_pilot_report_clipfix.json"
MONTHLY_NET_TARGET = 70000
HOTEL_ROOMS = 24

# 共享边界与核心函数（见 reasoning_overlay.py）
DELTA_MIN_PCT = ro.DELTA_MIN_PCT
DELTA_MAX_UP_PCT = ro.DELTA_MAX_UP_PCT
DELTA_MAX_DOWN_PCT = ro.DELTA_MAX_DOWN_PCT
DELTA_MAX_PCT = ro.DELTA_MAX_PCT
_clamp = ro._clamp
rule_band_bounds = ro.rule_band_bounds
rule_bounds_forward = ro.rule_bounds_forward
rule_bounds_same_day = ro.rule_bounds_same_day
compute_reasoning_delta_pct = ro.compute_reasoning_delta_pct
apply_overlay = ro.apply_overlay
channel_mix_and_sold = ro.channel_mix_and_sold
same_dow_list_median = ro.same_dow_list_median
weekend_proximity = ro.weekend_proximity


def load_revenue_rows() -> list[dict]:
    path = DATA / "daily_revenue_full.json"
    if not path.exists():
        return []
    rows = json.loads(path.read_text())
    return rows if isinstance(rows, list) else []


def load_reservations_local() -> list[dict]:
    path = DATA / "reservations_all.json"
    if not path.exists():
        return []
    raw = json.loads(path.read_text())
    if isinstance(raw, dict):
        return raw.get("reservations") or (raw.get("data") or {}).get("reservations") or []
    return []


def month_kpi(today: str, rev_rows: list[dict]) -> dict:
    """本月累计÷已过夜数（不含今天）。"""
    td = datetime.strptime(today, "%Y-%m-%d").date()
    month_start = td.replace(day=1).isoformat()
    mtd = 0.0
    nights = 0
    for row in rev_rows:
        d = row.get("date")
        if not d or d < month_start or d >= today:
            continue
        net = row.get("revenue_net_到手")
        if net is None:
            continue
        mtd += float(net)
        nights += 1
    target_avg = MONTHLY_NET_TARGET / 30.0
    out = {
        "target_month_net": MONTHLY_NET_TARGET,
        "target_avg_per_night": round(target_avg, 1),
        "month": td.strftime("%Y-%m"),
        "as_of": today,
        "mtd_net": round(mtd, 1),
        "nights_elapsed": nights,
        "avg_per_night": round(mtd / nights, 1) if nights else None,
        "vs_target_avg": round(mtd / nights - target_avg, 1) if nights else None,
        "pace_gap_ratio": None,
    }
    if nights:
        out["pace_gap_ratio"] = round((mtd / nights) / target_avg - 1.0, 4)
    else:
        # 月初无过夜：用上月整月均夜相对目标作弱先验
        prev = (td.replace(day=1) - timedelta(days=1))
        pm = prev.strftime("%Y-%m")
        prev_rows = [r for r in rev_rows if str(r.get("date", "")).startswith(pm)]
        if prev_rows:
            avg = sum(float(r.get("revenue_net_到手") or 0) for r in prev_rows) / len(prev_rows)
            out["prior_month"] = pm
            out["prior_avg_per_night"] = round(avg, 1)
            out["pace_gap_ratio"] = round(avg / target_avg - 1.0, 4)
            out["note"] = "本月尚无已过夜；用上月均夜作弱节奏先验"
        else:
            out["pace_gap_ratio"] = 0.0
            out["note"] = "无节奏先验，节奏项=0"
    return out


def yoy_list_price(hist, rt: str, target_date: str) -> float | None:
    """去年同日历日挂牌（若有）。"""
    td = datetime.strptime(target_date, "%Y-%m-%d")
    try:
        yoy = td.replace(year=td.year - 1).strftime("%Y-%m-%d")
    except ValueError:
        return None
    for d, p, _ in hist.get(rt, []):
        if d == yoy:
            return float(p)
    return None


def meituan_live_prices(lm, start: str, end: str) -> dict[tuple[str, str], float]:
    mt = [x for x in lm if x["channel_type"] == "meituan_hotel"]
    cal = fetch_calendar(mt, start, end)
    id2 = {x["listing_id"]: x for x in lm}
    live: dict[tuple[str, str], float] = {}
    if cal.get("error_code") != 200:
        return live
    for L in (cal.get("data") or {}).get("listings") or []:
        meta = id2.get(L["listing_id"])
        if not meta:
            continue
        rt = meta["room_type"]
        for day in L.get("calendar") or []:
            ds = day.get("date")
            p = day.get("price")
            if ds is None or p is None:
                continue
            key = (rt, ds)
            if key not in live:
                live[key] = float(p)
    return live


def build_same_day(
    today: str,
    now: datetime,
    caps: dict,
    hist,
    rev_rows: list[dict],
    kpi: dict,
    avail_today: dict[str, int],
    live: dict,
) -> dict:
    H = sd.hours_to_midnight(now) if today == now.strftime("%Y-%m-%d") else 12.0
    sold_hotel = sum(caps[rt] - avail_today.get(rt, caps[rt]) for rt in caps)
    occ_hotel = sold_hotel / float(HOTEL_ROOMS)
    is_we = datetime.strptime(today, "%Y-%m-%d").weekday() in (4, 5)
    pace = kpi.get("pace_gap_ratio")
    rows = []
    clips = []
    for rt in caps:
        rem = avail_today.get(rt, caps[rt])
        rho = rem / caps[rt] if caps[rt] else 1.0
        P_cur = live.get((rt, today))
        if P_cur is None:
            rows.append({"rt": rt, "error": "no_live_price", "rho": round(rho, 3)})
            continue
        P_hist = sd.hist_median_meituan(hist, rt, today, 30)
        adr = sd.adr_hist_net(rt)
        action = sd.decide_action(rem, H, occ_hotel, is_we, P_cur, P_hist, cap=caps[rt])
        if action:
            Pp = sd.calc_P_prime(action, P_cur, rho, H, P_hist, adr, is_we)
            P_rule = int(Pp) if Pp is not None else int(P_cur)
            if Pp is None:
                action = f"{action}_skip_floor"
        else:
            P_rule = int(P_cur)
        lo, hi, econ_floor_ref = rule_bounds_same_day(P_cur, P_hist, adr, P_rule)
        mix = channel_mix_and_sold(rev_rows, rt, today, 7)
        mix14 = channel_mix_and_sold(rev_rows, rt, today, 14)
        we = weekend_proximity(today)
        hist_med = same_dow_list_median(hist, rt, today, 90)
        delta_pct, reasons = compute_reasoning_delta_pct(
            layer="same_day",
            rho=rho,
            occ_hotel=occ_hotel,
            pace_gap_ratio=pace,
            sold_7=mix["room_nights_sold"],
            sold_14=mix14["room_nights_sold"],
            adr_net=mix["adr_net"] or mix14["adr_net"],
            P_rule=P_rule,
            we=we,
            channel_share=mix14["channel_share"],
            hist_med=hist_med,
            dta=0,
        )
        ov = apply_overlay(P_rule, delta_pct, lo, hi, reasons)
        if ov["clipped"]:
            clips.append({"layer": "same_day", "rt": rt, "date": today, **ov})
        rows.append(
            {
                "rt": rt,
                "date": today,
                "live": int(P_cur),
                "action_rule": action,
                "rho": round(rho, 3),
                "rem": rem,
                "cap": caps[rt],
                "P_hist30": round(P_hist, 1) if P_hist else None,
                "adr_ref": adr,
                "H": round(H, 2),
                "features": {
                    "sold_7": mix["room_nights_sold"],
                    "sold_14": mix14["room_nights_sold"],
                    "adr_7": mix["adr_net"],
                    "channel_14": mix14["channel_share"],
                    "hist_dow_med": round(hist_med, 1) if hist_med else None,
                    "yoy": yoy_list_price(hist, rt, today),
                    "econ_floor_ref": round(econ_floor_ref, 1),
                },
                **ov,
            }
        )
    n_adj = sum(1 for r in rows if r.get("delta"))
    return {
        "layer": "same_day",
        "date": today,
        "H": round(H, 2),
        "occ_hotel": round(occ_hotel, 3),
        "weights_note": "偏近几日同时段成交、余房ρ、月节奏；周末权中等",
        "rows": rows,
        "n_adjusted": n_adj,
        "n_clipped": len(clips),
        "clips": clips,
    }


def build_week(
    today_d: date,
    caps: dict,
    hist,
    allp,
    rev_rows: list[dict],
    kpi: dict,
    avail: dict,
    live: dict,
    suggest,
) -> dict:
    start = today_d + timedelta(days=1)
    end = start + timedelta(days=7)  # 明天起 8 天：11-02..11-09
    pace = kpi.get("pace_gap_ratio")
    cells = []
    clips = []
    flagged = []
    d = start
    while d <= end:
        ds = d.strftime("%Y-%m-%d")
        we = weekend_proximity(ds)
        for rt in caps:
            rem = avail.get(rt, {}).get(ds, caps[rt])
            rho = rem / caps[rt] if caps[rt] else 1.0
            row = compute_forward_price(rt, ds, today_d, rho, hist, allp, suggest)
            P_rule = row.get("P")
            live_p = live.get((rt, ds))
            if P_rule is None:
                cells.append({"rt": rt, "date": ds, "error": row.get("error"), "live": live_p})
                continue
            lo, hi = rule_bounds_forward(rt, allp, row)
            mix7 = channel_mix_and_sold(rev_rows, rt, today_d.isoformat(), 7)
            mix14 = channel_mix_and_sold(rev_rows, rt, today_d.isoformat(), 14)
            hist_med = same_dow_list_median(hist, rt, ds, 90)
            delta_pct, reasons = compute_reasoning_delta_pct(
                layer="week",
                rho=rho,
                occ_hotel=None,
                pace_gap_ratio=pace,
                sold_7=mix7["room_nights_sold"],
                sold_14=mix14["room_nights_sold"],
                adr_net=mix14["adr_net"],
                P_rule=P_rule,
                we=we,
                channel_share=mix14["channel_share"],
                hist_med=hist_med,
                dta=row.get("dta"),
            )
            # 节假日临近度加权已在 weekend；渠道在 reasons
            ov = apply_overlay(int(P_rule), delta_pct, lo, hi, reasons)
            cell = {
                "rt": rt,
                "date": ds,
                "dow": we["dow"],
                "live": int(live_p) if live_p is not None else None,
                "rho": round(rho, 3),
                "v2_base": row.get("base"),
                **ov,
            }
            if live_p is not None:
                cell["live_minus_v2"] = int(live_p - P_rule)
            cells.append(cell)
            if ov["clipped"]:
                clips.append({"layer": "week", **cell})
            # flagged: |live-v2|>10 or |P_reason-P_rule|>10
            if (live_p is not None and abs(live_p - P_rule) > 10) or abs(ov["delta"]) > 10:
                flagged.append(cell)
        d += timedelta(days=1)

    # 矩阵：rt × date -> {live,P_rule,P_reason,delta}
    dates = []
    dd = start
    while dd <= end:
        dates.append(dd.strftime("%Y-%m-%d"))
        dd += timedelta(days=1)
    matrix = {}
    for rt in caps:
        matrix[rt] = {}
        for ds in dates:
            hit = next((c for c in cells if c.get("rt") == rt and c.get("date") == ds), None)
            if hit and "P_rule" in hit:
                matrix[rt][ds] = {
                    "live": hit.get("live"),
                    "P_rule": hit["P_rule"],
                    "P_reason": hit["P_reason"],
                    "delta": hit["delta"],
                    "clipped": hit["clipped"],
                }
    return {
        "layer": "week",
        "range": [start.isoformat(), end.isoformat()],
        "weights_note": "偏节假日临近度、渠道分布、近端销量；月节奏中等权重",
        "n_cells": len([c for c in cells if "P_rule" in c]),
        "n_flagged": len(flagged),
        "n_adjusted": sum(1 for c in cells if c.get("delta")),
        "n_clipped": len(clips),
        "dates": dates,
        "matrix": matrix,
        "flagged": flagged,
        "clips": clips,
        "cells": cells,
    }


def build_month(
    today_d: date,
    caps: dict,
    hist,
    allp,
    rev_rows: list[dict],
    kpi: dict,
    avail: dict,
    live: dict,
    suggest,
) -> dict:
    start = today_d + timedelta(days=1)
    end = today_d + timedelta(days=30)  # ~11-02..12-01
    pace = kpi.get("pace_gap_ratio")
    # 周汇总 + 重点偏差日
    week_buckets: dict[str, list] = defaultdict(list)
    focus = []
    clips = []
    sample_days = []
    d = start
    idx = 0
    while d <= end:
        ds = d.strftime("%Y-%m-%d")
        # 每周抽周一/周五/周六作展示抽样；全部仍进周汇总
        wd = d.weekday()
        week_id = (d - timedelta(days=wd)).strftime("%Y-%m-%d")  # 周起始周一
        we = weekend_proximity(ds)
        for rt in caps:
            rem = avail.get(rt, {}).get(ds, caps[rt])
            rho = rem / caps[rt] if caps[rt] else 1.0
            row = compute_forward_price(rt, ds, today_d, rho, hist, allp, suggest)
            P_rule = row.get("P")
            if P_rule is None:
                continue
            lo, hi = rule_bounds_forward(rt, allp, row)
            mix14 = channel_mix_and_sold(rev_rows, rt, today_d.isoformat(), 14)
            mix30 = channel_mix_and_sold(rev_rows, rt, today_d.isoformat(), 30)
            hist_med = same_dow_list_median(hist, rt, ds, 90)
            yoy = yoy_list_price(hist, rt, ds)
            delta_pct, reasons = compute_reasoning_delta_pct(
                layer="month",
                rho=rho,
                occ_hotel=None,
                pace_gap_ratio=pace,
                sold_7=channel_mix_and_sold(rev_rows, rt, today_d.isoformat(), 7)[
                    "room_nights_sold"
                ],
                sold_14=mix14["room_nights_sold"],
                adr_net=mix30["adr_net"] or mix14["adr_net"],
                P_rule=P_rule,
                we=we,
                channel_share=mix30["channel_share"],
                hist_med=hist_med,
                dta=row.get("dta"),
            )
            if yoy and P_rule > 1.15 * yoy:
                delta_pct = max(delta_pct - 0.02, -DELTA_MAX_DOWN_PCT)
                reasons.append(f"高于去年同日挂牌{yoy:.0f}")
            ov = apply_overlay(int(P_rule), delta_pct, lo, hi, reasons)
            cell = {
                "rt": rt,
                "date": ds,
                "dow": we["dow"],
                "week_start": week_id,
                "live": int(live[(rt, ds)]) if (rt, ds) in live else None,
                "rho": round(rho, 3),
                "yoy": yoy,
                "hist_dow_med": round(hist_med, 1) if hist_med else None,
                **ov,
            }
            week_buckets[week_id].append(cell)
            if ov["clipped"]:
                clips.append({"layer": "month", "rt": rt, "date": ds, "delta": ov["delta"],
                              "P_rule": ov["P_rule"], "P_reason": ov["P_reason"],
                              "reason_short": ov["reason_short"]})
            if abs(ov["delta"]) >= 20 or (cell["live"] is not None and abs(cell["live"] - P_rule) > 30):
                focus.append(cell)
        if wd in (0, 4, 5):  # 一/五/六
            sample_days.append(ds)
        d += timedelta(days=1)
        idx += 1

    weekly = []
    for ws in sorted(week_buckets):
        cells = week_buckets[ws]
        # 按房型汇总均价
        by_rt = defaultdict(list)
        for c in cells:
            by_rt[c["rt"]].append(c)
        rt_sum = []
        for rt, lst in by_rt.items():
            avg_rule = sum(x["P_rule"] for x in lst) / len(lst)
            avg_reason = sum(x["P_reason"] for x in lst) / len(lst)
            n_adj = sum(1 for x in lst if x["delta"])
            rt_sum.append(
                {
                    "rt": rt,
                    "avg_P_rule": round(avg_rule, 1),
                    "avg_P_reason": round(avg_reason, 1),
                    "avg_delta": round(avg_reason - avg_rule, 1),
                    "n_days": len(lst),
                    "n_adjusted": n_adj,
                }
            )
        weekly.append(
            {
                "week_start": ws,
                "n_cells": len(cells),
                "mean_delta": round(
                    sum(c["delta"] for c in cells) / max(1, len(cells)), 2
                ),
                "n_adjusted": sum(1 for c in cells if c["delta"]),
                "by_rt": sorted(rt_sum, key=lambda x: x["rt"]),
            }
        )

    # 抽样格：样本日 × 全部房型
    samples = []
    for ds in sample_days:
        for rt in caps:
            hit = next(
                (c for c in week_buckets[(datetime.strptime(ds, "%Y-%m-%d")
                                          - timedelta(days=datetime.strptime(ds, "%Y-%m-%d").weekday()))
                                         .strftime("%Y-%m-%d")]
                 if c["rt"] == rt and c["date"] == ds),
                None,
            )
            # 上面查找脆弱；直接扫
        pass
    samples = []
    all_cells = [c for lst in week_buckets.values() for c in lst]
    for ds in sample_days:
        for rt in caps:
            hit = next((c for c in all_cells if c["date"] == ds and c["rt"] == rt), None)
            if hit:
                samples.append(
                    {
                        "date": ds,
                        "dow": hit["dow"],
                        "rt": rt,
                        "P_rule": hit["P_rule"],
                        "P_reason": hit["P_reason"],
                        "delta": hit["delta"],
                        "clipped": hit["clipped"],
                        "reason_short": hit["reason_short"],
                    }
                )

    focus_sorted = sorted(focus, key=lambda x: -abs(x["delta"]))[:40]
    return {
        "layer": "month",
        "range": [start.isoformat(), end.isoformat()],
        "weights_note": "拉长整月趋势与同DOW/同比；月节奏权重较低；远端DTA收敛",
        "n_cells": len(all_cells),
        "n_adjusted": sum(1 for c in all_cells if c["delta"]),
        "n_clipped": len(clips),
        "weekly": weekly,
        "focus_deviations": focus_sorted,
        "samples": samples,
        "clips": clips[:30],
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--as-of", help="覆盖今天 YYYY-MM-DD")
    args = ap.parse_args()
    now = datetime.now()
    today_d = (
        datetime.strptime(args.as_of, "%Y-%m-%d").date() if args.as_of else now.date()
    )
    today = today_d.isoformat()

    caps = load_room_caps()
    lm = load_listing_map()
    hist, allp = load_price_hist()
    rev_rows = load_revenue_rows()
    kpi = month_kpi(today, rev_rows)

    suggest = None
    bt = DATA / "backtest_single_rooms.json"
    if bt.exists():
        try:
            suggest = json.loads(bt.read_text())["conclusion"]["suggest_table"]
        except Exception:
            suggest = None

    # 取库存与挂牌（只读）
    month_end = (today_d + timedelta(days=30)).isoformat()
    week_end = (today_d + timedelta(days=8)).isoformat()
    avail, avail_meta = fetch_property_avail_range(today, month_end)
    live = meituan_live_prices(lm, today, month_end)

    avail_today = {rt: avail.get(rt, {}).get(today, caps[rt]) for rt in caps}

    same_day = build_same_day(
        today, now, caps, hist, rev_rows, kpi, avail_today, live
    )
    week = build_week(today_d, caps, hist, allp, rev_rows, kpi, avail, live, suggest)
    month = build_month(today_d, caps, hist, allp, rev_rows, kpi, avail, live, suggest)

    all_clips = (
        same_day.get("clips", [])
        + week.get("clips", [])
        + month.get("clips", [])
    )

    # 摘要数字
    sd_deltas = [r["delta"] for r in same_day["rows"] if r.get("delta") is not None]
    wk_deltas = [c["delta"] for c in week.get("cells", []) if c.get("delta") is not None]
    mo_cell_deltas = [c["delta"] for c in month.get("focus_deviations", []) if "delta" in c]
    for s in month.get("samples", []):
        if "delta" in s:
            mo_cell_deltas.append(s["delta"])

    def _mm(xs):
        if not xs:
            return {"max_up": 0, "max_down": 0}
        ups = [x for x in xs if x > 0]
        dns = [x for x in xs if x < 0]
        return {
            "max_up": max(ups) if ups else 0,
            "max_down": min(dns) if dns else 0,
        }

    summary = {
        "same_day_n_adjusted": same_day["n_adjusted"],
        "same_day_n_clipped": same_day["n_clipped"],
        "same_day_extrema": _mm(sd_deltas),
        "week_n_flagged": week["n_flagged"],
        "week_n_adjusted": week["n_adjusted"],
        "week_n_clipped": week["n_clipped"],
        "week_extrema": _mm(wk_deltas),
        "month_n_adjusted": month["n_adjusted"],
        "month_n_clipped": month["n_clipped"],
        "month_focus_n": len(month.get("focus_deviations") or []),
        "month_extrema_focus": _mm(mo_cell_deltas),
        "n_conflict_clips_total": len(all_clips),
    }

    report = {
        "hotel": "百居易电竞酒店",
        "hostex": "Hostex",
        "location": "四川遂宁蓬溪",
        "rooms": "24间/8房型",
        "as_of": today,
        "tz": "Asia/Shanghai",
        "ts": now.strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai"),
        "writes": False,
        "write_prices_called": False,
        "method": {
            "type": "auditable_heuristic_overlay",
            "not": "llm_black_box",
            "delta_bounds_pct": {
                "min": DELTA_MIN_PCT,
                "max_up": DELTA_MAX_UP_PCT,
                "max_down": DELTA_MAX_DOWN_PCT,
                "note": "回测建议非对称：升[0.03,0.12]，降[0.03,0.18]；旧试点为对称±0.03～±0.08",
            },
            "delta_bounds_legacy_symmetric_pct": [0.03, 0.08],
            "round": "round10",
            "conflict_policy": "规则价只作上下限边界非硬覆盖：推理价在规则带内以推理为准(保留P_raw)；仅低于下沿/高于上沿才裁到对应边界并标注冲突裁剪。规则带=P_rule*(1±DELTA_MAX_DOWN/UP)。econ_floor仅报告参考，不参与对照层裁减。",
            "target": "月均到手约70000（看板=本月累计÷已过夜数）",
            "layers": {
                "same_day": "近几日成交、余房ρ、同时段、月节奏权重大",
                "week": "节假日临近度、渠道mix、近端销量；月节奏中等",
                "month": "整月趋势、同DOW中位、同比（若有）；远端收敛",
            },
            "features": [
                "余房/入住ρ（房型与整店）",
                "近7/14/30日成交间夜与到手ADR",
                "渠道mix（meituan/ctrip/hostex_direct≈direct）",
                "周末临近度（周五六）",
                "同DOW历史挂牌中位；去年同日若有",
                "月均7万进度 gap",
            ],
        },
        "kpi_month": kpi,
        "avail_meta": avail_meta,
        "same_day": same_day,
        "week": week,
        "month": month,
        "conflict_clips": all_clips,
        "summary": summary,
        "paths": {
            "script": str(Path(__file__).resolve()),
            "report": str(REPORT_PATH),
        },
    }

    # 瘦身：week.cells 全量保留供审计，但可接受；若过大可剔
    report["paths"]["report_b18"] = str(REPORT_PATH_B18)
    report["paths"]["report_clipfix"] = str(REPORT_PATH_CLIPFIX)
    report["paths"]["report_legacy_b08_copy"] = str(
        Path(__file__).resolve().parent / "reasoning_overlay_pilot_report_b08_old.json"
    )
    report["paths"]["report_pre_clipfix_copy"] = str(
        Path(__file__).resolve().parent / "reasoning_overlay_pilot_report_pre_clipfix.json"
    )
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    REPORT_PATH.write_text(payload)
    REPORT_PATH_B18.write_text(payload)
    REPORT_PATH_CLIPFIX.write_text(payload)
    # 控制台摘要
    print(
        json.dumps(
            {
                "ok": True,
                "writes": False,
                "write_prices_called": False,
                "report": str(REPORT_PATH),
                "report_b18": str(REPORT_PATH_B18),
                "report_clipfix": str(REPORT_PATH_CLIPFIX),
                "delta_bounds": {
                    "min": DELTA_MIN_PCT,
                    "max_up": DELTA_MAX_UP_PCT,
                    "max_down": DELTA_MAX_DOWN_PCT,
                },
                "summary": summary,
                "kpi": kpi,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
