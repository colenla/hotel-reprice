#!/usr/bin/env python3
"""推理修正层（可 import 共享模块）。

叠在 same_day T1–T6 / weekly_forward v2 规则初值之上：
  P_rule → compute_reasoning_delta_pct → apply_overlay → P_reason
边界：MIN=3%（最小动作阈值，调用方相对现价 P_cur 判断是否写）。
D+1/D+2 上下限必须相对「前一日 9 点已落地挂牌」锚：下修≤18%、上修≤12%；同一入住日滚动不得重置。
缺锚时不得用 P_rule 或现价顶替，由调用方 fail-closed 跳过近端需求改价。
D+3 及更远（周更/小时扫远端）仍相对 P_rule 裁带，不改变促远保护。
D+0（overlay_for_same_day_cell）：禁止负向 delta；地板由 same_day_reprice 再夹。

本模块只读计算，写价由 same_day_reprice / weekly_forward_reprice 调用。
"""
from __future__ import annotations

import json
import statistics
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from hostex_pricing_lib import DATA, CN_DOW, round10

# 边界来自回测建议（reasoning_delta_backtest）
DELTA_MIN_PCT = 0.03
DELTA_MAX_UP_PCT = 0.12
DELTA_MAX_DOWN_PCT = 0.18
DELTA_MAX_PCT = DELTA_MAX_DOWN_PCT  # 兼容旧对称引用：取更宽一侧


def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def load_revenue_rows() -> list[dict]:
    path = DATA / "daily_revenue_full.json"
    if not path.exists():
        return []
    rows = json.loads(path.read_text())
    return rows if isinstance(rows, list) else []


def month_kpi(today: str, rev_rows: list[dict] | None = None,
              monthly_net_target: float = 70000) -> dict:
    """本月累计÷已过夜数（不含今天）；供 pace_gap_ratio。"""
    if rev_rows is None:
        rev_rows = load_revenue_rows()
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
    target_avg = monthly_net_target / 30.0
    out: dict[str, Any] = {
        "target_month_net": monthly_net_target,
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


def channel_mix_and_sold(
    rev_rows: list[dict], rt: str, end_date: str, lookback: int
) -> dict:
    end = datetime.strptime(end_date, "%Y-%m-%d")
    start = end - timedelta(days=lookback)
    sold = 0
    net = 0.0
    ch = {"meituan": 0.0, "ctrip": 0.0, "direct": 0.0}
    nights = 0
    for r in rev_rows:
        d = r.get("date")
        if not d:
            continue
        dd = datetime.strptime(d, "%Y-%m-%d")
        if not (start <= dd < end):
            continue
        nights += 1
        s = int(r.get(f"{rt}_sold") or 0)
        n = float(r.get(f"{rt}_net") or 0)
        sold += s
        net += n
        ch["meituan"] += float(r.get("meituan_sold") or 0)
        ch["ctrip"] += float(r.get("ctrip_sold") or 0)
        ch["direct"] += float(r.get("direct_sold") or 0)
    tot_ch = sum(ch.values()) or 1.0
    adr = (net / sold) if sold else None
    return {
        "lookback_days": lookback,
        "room_nights_sold": sold,
        "net": round(net, 1),
        "adr_net": round(adr, 1) if adr else None,
        "channel_share": {k: round(v / tot_ch, 3) for k, v in ch.items()},
        "hotel_nights_in_window": nights,
    }


def same_dow_list_median(hist, rt: str, target_date: str, lookback: int = 90) -> float | None:
    td = datetime.strptime(target_date, "%Y-%m-%d")
    start = td - timedelta(days=lookback)
    end = td - timedelta(days=1)
    dow = CN_DOW[td.weekday()]
    vals = [
        p
        for d, p, dw in hist.get(rt, [])
        if start <= datetime.strptime(d, "%Y-%m-%d") <= end and dw == dow
    ]
    return statistics.median(vals) if vals else None


def weekend_proximity(dt: str) -> dict:
    wd = datetime.strptime(dt, "%Y-%m-%d").weekday()
    is_we = wd in (4, 5)
    if wd <= 4:
        to_fri = 4 - wd
    else:
        to_fri = 0 if wd == 5 else 6
    return {"is_weekend_fri_sat": is_we, "days_to_friday": to_fri, "dow": CN_DOW[wd]}


def rule_band_bounds(P_rule: float) -> tuple[int, int]:
    """以 P_rule 为中心的有界带。冲突=越出才裁沿；沿内听推理。"""
    lo = int(round10(P_rule * (1.0 - DELTA_MAX_DOWN_PCT)))
    hi = int(round10(P_rule * (1.0 + DELTA_MAX_UP_PCT)))
    if hi < lo:
        lo, hi = hi, lo
    return lo, hi


def rule_bounds_forward(rt: str, allp: dict, row: dict) -> tuple[int | None, int | None]:
    """远期：相对 P_rule 的规则带。"""
    if row.get("P") is None:
        return None, None
    P_rule = int(row["P"])
    return rule_band_bounds(P_rule)


def rule_bounds_same_day(
    P_cur: float, P_hist: float | None, adr: float, P_rule: float
) -> tuple[int, int, float]:
    """当天层：规则带裁减；econ_floor 仅参考。"""
    econ_floor = 1.15 * adr / 0.40
    lo, hi = rule_band_bounds(P_rule)
    _ = (P_cur, P_hist)
    return lo, hi, float(econ_floor)


def compute_reasoning_delta_pct(
    *,
    layer: str,
    rho: float,
    occ_hotel: float | None,
    pace_gap_ratio: float | None,
    sold_7: int,
    sold_14: int,
    adr_net: float | None,
    P_rule: float,
    we: dict,
    channel_share: dict,
    hist_med: float | None,
    dta: int | None,
) -> tuple[float, list[str]]:
    """返回相对修正比例（有符号）与理由。"""
    reasons: list[str] = []
    score = 0.0

    if layer == "same_day":
        if rho >= 0.75:
            score -= 0.35
            reasons.append(f"余房ρ={rho:.2f}偏高→填量降")
        elif rho <= 0.25:
            score += 0.40
            reasons.append(f"余房ρ={rho:.2f}紧张→收口升")
        elif rho <= 0.50:
            score += 0.15
            reasons.append(f"余房ρ={rho:.2f}中偏低→微升")
        if occ_hotel is not None and occ_hotel < 0.35 and rho >= 0.50:
            score -= 0.15
            reasons.append(f"整店Occ={occ_hotel:.2f}低且本房余房多→填量")
    else:
        if rho >= 0.99:
            score -= 0.20
            reasons.append("全日可售(无订单)→微降促订")
        elif rho <= 0.50:
            score += 0.25
            reasons.append(f"远期ρ={rho:.2f}偏紧→微升")

    if layer == "same_day":
        if sold_7 >= 4:
            score += 0.15
            reasons.append(f"近7日该房型成交{sold_7}间夜→需求尚可微升")
        elif sold_7 == 0 and sold_14 <= 1:
            score -= 0.25
            reasons.append(f"近7/14日几乎无成交({sold_7}/{sold_14})→填量")
    elif layer == "week":
        if sold_14 >= 6:
            score += 0.10
            reasons.append(f"近14日成交{sold_14}→近端需求支撑")
        elif sold_14 <= 1:
            score -= 0.20
            reasons.append(f"近14日成交弱({sold_14})→促订")
    else:
        if sold_14 <= 2:
            score -= 0.10
            reasons.append("近端销量弱→月曲线略降")
        elif sold_14 >= 8:
            score += 0.10
            reasons.append("近端销量强→月曲线略升")

    if adr_net and P_rule > 0:
        implied_list = adr_net / 0.40
        if implied_list < 0.85 * P_rule:
            score -= 0.15
            reasons.append(f"近端到手ADR{adr_net:.0f}暗示挂牌偏高")
        elif implied_list > 1.05 * P_rule:
            score += 0.10
            reasons.append(f"近端到手ADR{adr_net:.0f}相对挂牌有空间")

    if we.get("is_weekend_fri_sat"):
        if layer == "month":
            score += 0.20
            reasons.append("周末日→月曲线周末溢价")
        elif layer == "week":
            score += 0.25
            reasons.append("近周末→周末溢价")
        else:
            score += 0.10
            reasons.append("当天周末→微溢价")
    elif layer == "week" and we.get("days_to_friday", 9) <= 2:
        score += 0.10
        reasons.append("临近周五→微升")

    mt = channel_share.get("meituan", 0)
    di = channel_share.get("direct", 0)
    if di >= 0.35:
        score += 0.08
        reasons.append(f"直客占比{di:.0%}偏高→略收口")
    if mt >= 0.55 and rho >= 0.75 and layer in ("same_day", "week"):
        score -= 0.08
        reasons.append(f"美团占比{mt:.0%}且余房高→促渠道转化")

    if hist_med and P_rule:
        if P_rule > 1.12 * hist_med:
            score -= 0.12
            reasons.append(f"规则价高于同DOW中位{hist_med:.0f}→回调")
        elif P_rule < 0.90 * hist_med:
            score += 0.12
            reasons.append(f"规则价低于同DOW中位{hist_med:.0f}→上修")

    pgr = pace_gap_ratio if pace_gap_ratio is not None else 0.0
    if layer == "same_day":
        w = 0.45
    elif layer == "week":
        w = 0.30
    else:
        w = 0.15
    if pgr < -0.08:
        score -= 0.35 * w / 0.45
        reasons.append(f"月节奏低于目标({pgr:+.1%})→近端偏填量")
    elif pgr > 0.08:
        score += 0.30 * w / 0.45
        reasons.append(f"月节奏高于目标({pgr:+.1%})→近端偏收口")

    if layer == "month" and dta is not None and dta >= 21:
        score *= 0.6
        reasons.append("DTA≥21→月层修正收敛")

    score = _clamp(score, -1.0, 1.0)
    if score >= 0:
        mag = DELTA_MIN_PCT + (DELTA_MAX_UP_PCT - DELTA_MIN_PCT) * abs(score)
        delta_pct = mag
    else:
        mag = DELTA_MIN_PCT + (DELTA_MAX_DOWN_PCT - DELTA_MIN_PCT) * abs(score)
        delta_pct = -mag
    if abs(score) < 0.08:
        delta_pct = 0.0
        reasons.append("特征综合接近中性→不修正")
    return delta_pct, reasons


def apply_overlay(
    P_rule: int,
    delta_pct: float,
    lo: int | None,
    hi: int | None,
    reasons: list[str],
) -> dict:
    """P_reason = clip(P_raw, lo, hi)。带内保留 P_raw；禁止直接赋成 P_rule。"""
    raw = round10(P_rule * (1.0 + delta_pct))
    if raw == P_rule and delta_pct != 0:
        step = 10 if delta_pct > 0 else -10
        if abs(P_rule * delta_pct) >= 5:
            raw = P_rule + step
    clipped = False
    P_reason = raw
    if lo is not None and P_reason < lo:
        P_reason = lo
        clipped = True
    if hi is not None and P_reason > hi:
        P_reason = hi
        clipped = True
    return {
        "P_rule": int(P_rule),
        "delta_pct": round(delta_pct, 4),
        "P_raw": int(raw),
        "P_reason": int(P_reason),
        "delta": int(P_reason - P_rule),
        "clipped": clipped,
        "clip_label": "冲突裁剪" if clipped else None,
        "bounds": {"lo": lo, "hi": hi},
        "reasons": reasons[:6],
        "reason_short": "；".join(reasons[:3]) if reasons else "无",
    }


def overlay_for_same_day_cell(
    *,
    P_rule: int,
    P_cur: float,
    P_hist: float | None,
    adr: float,
    rho: float,
    occ_hotel: float,
    today: str,
    rt: str,
    hist,
    rev_rows: list[dict] | None = None,
    pace_gap_ratio: float | None = None,
) -> dict:
    """当天一格：规则初值 → 推理最终。"""
    if rev_rows is None:
        rev_rows = load_revenue_rows()
    if pace_gap_ratio is None:
        pace_gap_ratio = month_kpi(today, rev_rows).get("pace_gap_ratio")
    lo, hi, econ_floor_ref = rule_bounds_same_day(P_cur, P_hist, adr, P_rule)
    mix = channel_mix_and_sold(rev_rows, rt, today, 7)
    mix14 = channel_mix_and_sold(rev_rows, rt, today, 14)
    we = weekend_proximity(today)
    hist_med = same_dow_list_median(hist, rt, today, 90)
    delta_pct, reasons = compute_reasoning_delta_pct(
        layer="same_day",
        rho=rho,
        occ_hotel=occ_hotel,
        pace_gap_ratio=pace_gap_ratio,
        sold_7=mix["room_nights_sold"],
        sold_14=mix14["room_nights_sold"],
        adr_net=mix["adr_net"] or mix14["adr_net"],
        P_rule=P_rule,
        we=we,
        channel_share=mix14["channel_share"],
        hist_med=hist_med,
        dta=0,
    )
    # D+0：禁止以填量/低 Occ 产生负向 delta（当天不靠降价换量）
    if delta_pct < 0:
        reasons = list(reasons) + ["当天禁填量负向→取消下调"]
        delta_pct = 0.0
    ov = apply_overlay(int(P_rule), delta_pct, lo, hi, reasons)
    ov["econ_floor_ref"] = round(econ_floor_ref, 1)
    ov["features"] = {
        "sold_7": mix["room_nights_sold"],
        "sold_14": mix14["room_nights_sold"],
        "adr_7": mix["adr_net"],
        "channel_14": mix14["channel_share"],
        "hist_dow_med": round(hist_med, 1) if hist_med else None,
    }
    return ov


def overlay_for_forward_cell(
    *,
    P_rule: int,
    rt: str,
    ds: str,
    today: str,
    rho: float,
    dta: int | None,
    hist,
    allp: dict | None = None,
    rev_rows: list[dict] | None = None,
    pace_gap_ratio: float | None = None,
    layer: str = "week",
    P_anchor: int | None = None,
) -> dict:
    """远期一格：v2 P_rule → 推理最终。

    dta 1/2 必须传入 P_anchor（前一日 9 点已落地价），上下限相对该锚。
    未传 P_anchor 时保持相对 P_rule 的远端带（仅供 dta>=3）。
    """
    if rev_rows is None:
        rev_rows = load_revenue_rows()
    if pace_gap_ratio is None:
        pace_gap_ratio = month_kpi(today, rev_rows).get("pace_gap_ratio")
    if P_anchor is not None:
        lo, hi = rule_band_bounds(int(P_anchor))
    else:
        lo, hi = rule_band_bounds(P_rule)
    mix7 = channel_mix_and_sold(rev_rows, rt, today, 7)
    mix14 = channel_mix_and_sold(rev_rows, rt, today, 14)
    we = weekend_proximity(ds)
    hist_med = same_dow_list_median(hist, rt, ds, 90)
    delta_pct, reasons = compute_reasoning_delta_pct(
        layer=layer,
        rho=rho,
        occ_hotel=None,
        pace_gap_ratio=pace_gap_ratio,
        sold_7=mix7["room_nights_sold"],
        sold_14=mix14["room_nights_sold"],
        adr_net=mix14["adr_net"],
        P_rule=P_rule,
        we=we,
        channel_share=mix14["channel_share"],
        hist_med=hist_med,
        dta=dta,
    )
    ov = apply_overlay(int(P_rule), delta_pct, lo, hi, reasons)
    ov["bounds_ref"] = "yesterday_9am_anchor" if P_anchor is not None else "P_rule"
    if P_anchor is not None:
        ov["P_anchor"] = int(P_anchor)
    _ = allp
    return ov
