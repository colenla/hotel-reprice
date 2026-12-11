#!/usr/bin/env python3
"""推理修正幅度回测（只读）：P_rule vs 成交锚定偏差 → 建议 DELTA_MIN/MAX_PCT。

禁止写价：不导入/调用 write_prices，不 POST /listings/prices。

用法:
  python3 legacy/automation/reasoning_delta_backtest.py

输出:
  legacy/automation/reasoning_delta_backtest_report.json
"""
from __future__ import annotations

import csv
import json
import math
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
    load_price_hist,
    load_room_caps,
    prop_to_rt,
    round10,
)

REPORT_PATH = Path(__file__).resolve().parent / "reasoning_delta_backtest_report.json"
PILOT_MIN = 0.03
PILOT_MAX = 0.08
NET_TO_LIST = 0.40  # 历史经验：净≈0.4×美团挂牌
HOTEL_ROOMS = 24
MONTHLY_NET_TARGET = 70000
TZ = "Asia/Shanghai"

# 主窗：含 10 月且 ≥3 个月；8 月营收全空 → 用 07–10
PRIMARY_START = "2026-07-01"
PRIMARY_END = "2026-10-31"
# 对照：全运营期（本地营收覆盖）
FULL_START = "2026-04-03"
FULL_END = "2026-10-29"


def pctile(sorted_vals: list[float], q: float) -> float | None:
    if not sorted_vals:
        return None
    n = len(sorted_vals)
    if n == 1:
        return float(sorted_vals[0])
    pos = (n - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    w = pos - lo
    return float(sorted_vals[lo] * (1 - w) + sorted_vals[hi] * w)


def mad(vals: list[float]) -> float | None:
    if not vals:
        return None
    med = statistics.median(vals)
    return float(statistics.median([abs(x - med) for x in vals]))


def summarize(errs: list[float]) -> dict:
    if not errs:
        return {"n": 0}
    abs_e = sorted(abs(x) for x in errs)
    signed = sorted(errs)
    return {
        "n": len(errs),
        "mean": round(statistics.mean(errs), 4),
        "median": round(statistics.median(errs), 4),
        "mad": round(mad(errs) or 0, 4),
        "mean_abs": round(statistics.mean(abs_e), 4),
        "median_abs": round(statistics.median(abs_e), 4),
        "signed_p50": round(pctile(signed, 0.50) or 0, 4),
        "signed_p75": round(pctile(signed, 0.75) or 0, 4),
        "signed_p90": round(pctile(signed, 0.90) or 0, 4),
        "signed_p95": round(pctile(signed, 0.95) or 0, 4),
        "abs_p50": round(pctile(abs_e, 0.50) or 0, 4),
        "abs_p75": round(pctile(abs_e, 0.75) or 0, 4),
        "abs_p90": round(pctile(abs_e, 0.90) or 0, 4),
        "abs_p95": round(pctile(abs_e, 0.95) or 0, 4),
        "share_neg": round(sum(1 for x in errs if x < 0) / len(errs), 4),
        "share_pos": round(sum(1 for x in errs if x > 0) / len(errs), 4),
    }


def min_B_for_coverage(abs_errs: list[float], target: float) -> float | None:
    """最小 B 使得 P(|err| ≤ B) ≥ target。"""
    if not abs_errs:
        return None
    s = sorted(abs_errs)
    need = int(math.ceil(target * len(s) - 1e-12))
    need = max(1, min(len(s), need))
    return round(s[need - 1], 4)


def coverage_at(abs_errs: list[float], B: float) -> float | None:
    if not abs_errs:
        return None
    return round(sum(1 for x in abs_errs if x <= B) / len(abs_errs), 4)


def load_rev() -> list[dict]:
    return json.loads((DATA / "daily_revenue_full.json").read_text())


def load_listing_prices() -> dict[str, dict]:
    out = {}
    for r in csv.DictReader(open(DATA / "daily_listing_prices.csv")):
        out[r["date"]] = r
    return out


def load_reservations() -> list[dict]:
    raw = json.loads((DATA / "reservations_all.json").read_text())
    if isinstance(raw, dict):
        return raw.get("reservations") or (raw.get("data") or {}).get("reservations") or []
    return list(raw)


def is_weekend_fri_sat(ds: str) -> bool:
    return datetime.strptime(ds, "%Y-%m-%d").weekday() in (4, 5)


def build_hist_asof(price_rows: dict[str, dict], caps: dict[str, int], asof: str):
    """仅用 asof 之前（含）挂牌，近似当时可得信息；同 DOW 中位数基线仍由 lib 的 lookback 截断。"""
    hist = defaultdict(list)
    allp = defaultdict(list)
    for ds in sorted(price_rows):
        if ds > asof:
            break
        row = price_rows[ds]
        dow = row.get("dow") or CN_DOW[datetime.strptime(ds, "%Y-%m-%d").weekday()]
        for rt in caps:
            p = row.get(f"{rt}_meituan_list") or ""
            if not p:
                continue
            try:
                fp = float(p)
            except ValueError:
                continue
            hist[rt].append((ds, fp, dow))
            allp[rt].append(fp)
    return hist, allp


def reconstruct_P_rule(
    rt: str,
    ds: str,
    caps: dict[str, int],
    price_rows: dict[str, dict],
    sold: int,
) -> dict:
    """事后 v2：同日视角 dta=0；ρ≈当日剩余可售/库存（优先挂牌 inv，否则 cap-sold）。

    Limitation：非历史当日真实规则机运行时快照；用事后公式按 DOW/季节/lead=same_day 重算。
    """
    # hist：截止昨日，避免把当日挂牌泄漏进 base（更贴近「当时可得」）
    yday = (datetime.strptime(ds, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
    hist, allp = build_hist_asof(price_rows, caps, yday)
    # allp 仍用较长历史幅度上下限：用至昨日全序列
    cap = caps.get(rt) or 1
    inv = None
    prow = price_rows.get(ds) or {}
    raw_inv = prow.get(f"{rt}_meituan_inv") or ""
    if raw_inv != "":
        try:
            inv = int(float(raw_inv))
        except ValueError:
            inv = None
    if inv is None:
        inv = max(0, cap - int(sold))
    # 日初可售代理：日末 inv + 当日 sold（避免售罄日 ρ→0 把 f_inv 顶到 1.15）
    start_avail = min(cap, max(0, int(inv) + int(sold)))
    rho = start_avail / cap if cap else 1.0
    rho = max(0.0, min(1.0, rho))
    today_d = datetime.strptime(ds, "%Y-%m-%d").date()
    row = compute_forward_price(rt, ds, today_d, rho, hist, allp, suggest=None)
    row["rho_used"] = round(rho, 4)
    row["inv_end"] = inv
    row["inv_used"] = start_avail
    row["cap"] = cap
    row["limitation"] = (
        "事后用 v2/compute_forward_price：today=该日、dta=0（same_day lead）、"
        "ρ≈(meituan_inv+sold)/cap 日初可售代理；base=过去90天同 DOW 中位数（至昨日）。"
        "非历史当日自动化机精确复现。"
    )
    return row


def collect_samples(
    rev_rows: list[dict],
    price_rows: dict[str, dict],
    caps: dict[str, int],
    start: str,
    end: str,
) -> list[dict]:
    samples = []
    for r in rev_rows:
        ds = r.get("date")
        if not ds or ds < start or ds > end:
            continue
        we = bool(r.get("is_weekend")) or is_weekend_fri_sat(ds)
        for rt, cap in caps.items():
            sold = int(r.get(f"{rt}_sold") or 0)
            if sold <= 0:
                continue
            net = float(r.get(f"{rt}_net") or 0)
            gross = float(r.get(f"{rt}_gross") or 0)
            # 锚定1：当日美团挂牌（营收行优先，否则挂牌长序列）
            ml = r.get(f"{rt}_meituan_list")
            if ml in (None, ""):
                ml = (price_rows.get(ds) or {}).get(f"{rt}_meituan_list") or ""
            try:
                P_list = float(ml) if ml not in (None, "") else None
            except ValueError:
                P_list = None
            adr_net = net / sold if sold else None
            P_implied = (adr_net / NET_TO_LIST) if adr_net and adr_net > 0 else None
            # 主口径：有挂牌用挂牌；否则用隐含挂牌
            if P_list and P_list > 0:
                P_anchor = P_list
                anchor_src = "meituan_list"
            elif P_implied and P_implied > 0:
                P_anchor = P_implied
                anchor_src = "implied_net_div_0.40"
            else:
                continue

            pr = reconstruct_P_rule(rt, ds, caps, price_rows, sold)
            P_rule = pr.get("P")
            if not P_rule or P_rule <= 0:
                continue
            err = (P_anchor - P_rule) / P_rule
            err_implied = (
                (P_implied - P_rule) / P_rule if P_implied and P_implied > 0 else None
            )
            err_list_vs_rule = (
                (P_list - P_rule) / P_rule if P_list and P_list > 0 else None
            )
            samples.append(
                {
                    "date": ds,
                    "month": ds[:7],
                    "rt": rt,
                    "dow": r.get("dow") or CN_DOW[datetime.strptime(ds, "%Y-%m-%d").weekday()],
                    "is_weekend": we,
                    "sold": sold,
                    "net": round(net, 2),
                    "gross": round(gross, 2),
                    "adr_net": round(adr_net, 2) if adr_net else None,
                    "P_meituan_list": round(P_list, 1) if P_list else None,
                    "P_implied_list": round(P_implied, 1) if P_implied else None,
                    "P_anchor": round(P_anchor, 1),
                    "anchor_src": anchor_src,
                    "P_rule": int(P_rule),
                    "P_rule_base": pr.get("base"),
                    "P_rule_rho": pr.get("rho_used"),
                    "err_pct": round(err, 6),
                    "err_pct_implied": round(err_implied, 6) if err_implied is not None else None,
                    "err_pct_list": round(err_list_vs_rule, 6) if err_list_vs_rule is not None else None,
                    "period_oct": ds.startswith("2026-10"),
                    "period_pre_oct_in_window": (start <= ds < "2026-10-01"),
                }
            )
    return samples


def slice_stats(samples: list[dict], key: str = "err_pct") -> dict:
    errs = [s[key] for s in samples if s.get(key) is not None]
    abs_e = [abs(x) for x in errs]
    cov = {
        "B50": min_B_for_coverage(abs_e, 0.50),
        "B75": min_B_for_coverage(abs_e, 0.75),
        "B90": min_B_for_coverage(abs_e, 0.90),
        "cov_at_3pct": coverage_at(abs_e, 0.03),
        "cov_at_5pct": coverage_at(abs_e, 0.05),
        "cov_at_8pct": coverage_at(abs_e, 0.08),
        "cov_at_10pct": coverage_at(abs_e, 0.10),
        "cov_at_12pct": coverage_at(abs_e, 0.12),
        "cov_at_15pct": coverage_at(abs_e, 0.15),
        "pilot_band_3_8_covers_abs": {
            "note": "当前试点幅度是 |Δ|∈[3%,8%] 的有界修正能力上界≈8%",
            "cov_abs_le_8pct": coverage_at(abs_e, 0.08),
            "cov_abs_le_3pct": coverage_at(abs_e, 0.03),
            "enough_for_75": (coverage_at(abs_e, 0.08) or 0) >= 0.75,
            "enough_for_90": (coverage_at(abs_e, 0.08) or 0) >= 0.90,
        },
    }
    # 非对称：下修（成交锚定低于规则 → err<0）与上修
    neg = sorted(abs(x) for x in errs if x < 0)
    pos = sorted(x for x in errs if x > 0)
    asym = {
        "n_below_rule": len(neg),
        "n_above_rule": len(pos),
        "below_B75": min_B_for_coverage(neg, 0.75) if neg else None,
        "below_B90": min_B_for_coverage(neg, 0.90) if neg else None,
        "above_B75": min_B_for_coverage(pos, 0.75) if pos else None,
        "above_B90": min_B_for_coverage(pos, 0.90) if pos else None,
    }
    return {"dist": summarize(errs), "coverage": cov, "asymmetric": asym}


def group_breakdown(samples: list[dict]) -> dict:
    by_rt = defaultdict(list)
    by_we = {"weekday": [], "weekend": []}
    by_period = {"oct": [], "pre_oct_in_window": [], "aug_gap_note": []}
    for s in samples:
        by_rt[s["rt"]].append(s)
        by_we["weekend" if s["is_weekend"] else "weekday"].append(s)
        if s["period_oct"]:
            by_period["oct"].append(s)
        elif s["period_pre_oct_in_window"]:
            by_period["pre_oct_in_window"].append(s)
        if s["month"] == "2026-08":
            by_period["aug_gap_note"].append(s)
    out = {
        "by_room_type": {rt: slice_stats(v) for rt, v in sorted(by_rt.items())},
        "by_weekday_weekend": {k: slice_stats(v) for k, v in by_we.items()},
        "by_period": {
            k: slice_stats(v) for k, v in by_period.items() if k != "aug_gap_note"
        },
        "aug_sold_nights_in_samples": len(by_period["aug_gap_note"]),
    }
    return out


def cancel_vs_price_bias(
    reservations: list[dict],
    price_rows: dict[str, dict],
    caps: dict[str, int],
    p2r: dict[int, str],
    start: str,
    end: str,
) -> dict:
    """取消率 vs 挂牌相对事后规则价偏高分位（数据够才有意义）。"""
    # 按入住夜展开：每条 reservation 的每个过夜
    nights = []  # (date, rt, status, list_vs_rule_err)
    for x in reservations:
        ci = x.get("check_in_date")
        co = x.get("check_out_date")
        st = x.get("status")
        if not ci or not co or st not in ("accepted", "cancelled"):
            continue
        if co <= start or ci > end:
            continue
        pid = x.get("property_id")
        rt = p2r.get(pid)
        if not rt:
            continue
        d0 = datetime.strptime(ci, "%Y-%m-%d")
        d1 = datetime.strptime(co, "%Y-%m-%d")
        while d0 < d1:
            ds = d0.strftime("%Y-%m-%d")
            d0 += timedelta(days=1)
            if ds < start or ds > end:
                continue
            prow = price_rows.get(ds) or {}
            ml = prow.get(f"{rt}_meituan_list") or ""
            try:
                P_list = float(ml) if ml else None
            except ValueError:
                P_list = None
            if not P_list:
                continue
            # sold unknown at booking; use inv for rho
            sold_proxy = 0
            pr = reconstruct_P_rule(rt, ds, caps, price_rows, sold_proxy)
            P_rule = pr.get("P")
            if not P_rule:
                continue
            err = (P_list - P_rule) / P_rule
            nights.append({"date": ds, "rt": rt, "status": st, "err_pct": err})

    if len(nights) < 30:
        return {"ok": False, "n": len(nights), "note": "样本不足，跳过分层"}

    abs_sorted = sorted(abs(n["err_pct"]) for n in nights)
    # 用有符号：偏高 = err>p75 of positive or overall p75
    signed = sorted(n["err_pct"] for n in nights)
    p75 = pctile(signed, 0.75) or 0
    p90 = pctile(signed, 0.90) or 0

    def rate(subset):
        if not subset:
            return None
        c = sum(1 for n in subset if n["status"] == "cancelled")
        return round(c / len(subset), 4)

    high = [n for n in nights if n["err_pct"] >= p75]
    low = [n for n in nights if n["err_pct"] < p75]
    very_high = [n for n in nights if n["err_pct"] >= p90]
    return {
        "ok": True,
        "n_nights": len(nights),
        "cancel_rate_all": rate(nights),
        "signed_p75": round(p75, 4),
        "signed_p90": round(p90, 4),
        "cancel_rate_err_ge_p75": rate(high),
        "cancel_rate_err_lt_p75": rate(low),
        "cancel_rate_err_ge_p90": rate(very_high),
        "n_high": len(high),
        "n_low": len(low),
        "note": "按入住夜×房型；挂牌相对事后P_rule；取消含全渠道",
    }


def suggest_bounds(primary_stats: dict) -> dict:
    """建议上下界：下修可宽于上修（填量优先）。"""
    cov = primary_stats["coverage"]
    asym = primary_stats["asymmetric"]
    dist = primary_stats["dist"]
    B75 = cov.get("B75") or 0.08
    B90 = cov.get("B90") or 0.12
    below90 = asym.get("below_B90") or B90
    above90 = asym.get("above_B90") or B90
    below75 = asym.get("below_B75") or B75
    above75 = asym.get("above_B75") or B75

    # 试点对称 [3%,8%]：最小修正门槛 3%，最大 8%
    # 建议：MAX 取覆盖 ~75–90% 之间的折中，并允许下修更宽
    # 下修（负 err → 需要调低规则价）幅度用 below_*；上修用 above_*
    # 落地为 DELTA_MIN_PCT（最小有意义修正）与 DELTA_MAX_PCT（上修封顶），
    # 另给 DELTA_MAX_DOWN_PCT / DELTA_MAX_UP_PCT 非对称建议。

    # 圆整到 0.5pct
    def r5(x: float) -> float:
        return round(round(x * 200) / 200, 3)

    # 最小修正：保持 ~3%（低于此 round10 常无感），若中位绝对偏差很小可略降
    med_abs = dist.get("median_abs") or 0.03
    delta_min = 0.03 if med_abs >= 0.02 else 0.02

    # 上修封顶：约 above B75～B90 折中，封在 0.06–0.12
    up_max = r5(min(0.12, max(0.06, 0.5 * (above75 + above90))))
    # 下修封顶：略宽，约 below B75～B90，封在 0.08–0.15
    down_max = r5(min(0.15, max(0.08, 0.5 * (below75 + below90))))

    # 对称兼容字段：取较大者作 DELTA_MAX（试点脚本目前对称）
    delta_max_sym = max(up_max, down_max)

    pilot_ok_75 = bool(cov.get("pilot_band_3_8_covers_abs", {}).get("enough_for_75"))
    pilot_ok_90 = bool(cov.get("pilot_band_3_8_covers_abs", {}).get("enough_for_90"))
    cov8 = cov.get("cov_at_8pct")

    rationale = []
    rationale.append(
        f"主窗 |err| 分位：p50={dist.get('median_abs')}, p75={cov.get('B75')}, p90={cov.get('B90')}（即 B 覆盖阈值）"
    )
    rationale.append(
        f"当前 ±3%～±8%：|err|≤8% 覆盖 {cov8}；够75%={pilot_ok_75}，够90%={pilot_ok_90}"
    )
    if not pilot_ok_75:
        rationale.append("8% 盖不住 75% 偏差 → 建议抬高 MAX，或接受仅修正「近端」偏差")
    elif not pilot_ok_90:
        rationale.append("8% 够 75% 但不够 90% → 可作为试点上沿；若要覆盖尾部需 ~B90")
    else:
        rationale.append("8% 已覆盖 ≥90% |err| → 当前带偏保守/充足")

    share_neg = dist.get("share_neg") or 0
    if share_neg >= 0.55:
        rationale.append(
            f"有符号偏差偏负占比 {share_neg}：成交锚定常低于事后规则价 → 下修优先、下修带可宽于上修"
        )
    rationale.append(
        f"非对称建议：上修 MAX≈{up_max:.0%}，下修 MAX≈{down_max:.0%}；"
        f"对称兼容 DELTA_MAX_PCT={delta_max_sym:.0%}；DELTA_MIN_PCT={delta_min:.0%}"
    )
    rationale.append(
        "对月均 7 万净到手：若规则价系统性偏高（err 偏负），加宽下修有助于填量→抬高入住率与净收；"
        "上修过宽在空房时可能抑制转化。建议试点先非对称放宽下修、上修维持或略收。"
    )

    return {
        "DELTA_MIN_PCT": delta_min,
        "DELTA_MAX_PCT": delta_max_sym,  # 对称兼容
        "DELTA_MAX_UP_PCT": up_max,
        "DELTA_MAX_DOWN_PCT": down_max,
        "pilot_3_8": {
            "DELTA_MIN_PCT": PILOT_MIN,
            "DELTA_MAX_PCT": PILOT_MAX,
            "covers_75_abs": pilot_ok_75,
            "covers_90_abs": pilot_ok_90,
            "cov_abs_le_8pct": cov8,
            "verdict_zh": (
                "合理作近端试点上沿"
                if pilot_ok_75 and not pilot_ok_90
                else (
                    "偏紧，75%覆盖不足"
                    if not pilot_ok_75
                    else "充足（已盖≥90%）"
                )
            ),
        },
        "rationale_zh": rationale,
        "impact_on_70k_zh": (
            "方向：扩大下修上限 → 规则偏高时更敢降以换入住，利于逼近月均 7 万；"
            "收紧上修 → 减少虚高挂牌吓退；不替代库存/周末/lead 规则本身。"
        ),
    }


def month_gap_note(rev_rows: list[dict]) -> dict:
    by = {}
    for r in rev_rows:
        m = r["date"][:7]
        by.setdefault(m, {"nights": 0, "rooms_sold": 0, "net": 0.0})
        by[m]["nights"] += 1
        by[m]["rooms_sold"] += int(r.get("rooms_sold") or 0)
        by[m]["net"] += float(r.get("revenue_net_到手") or 0)
    return {
        "monthly": {
            m: {
                "nights": v["nights"],
                "rooms_sold": v["rooms_sold"],
                "net": round(v["net"], 1),
            }
            for m, v in sorted(by.items())
        },
        "august_gap": {
            "month": "2026-08",
            "rooms_sold": by.get("2026-08", {}).get("rooms_sold", 0),
            "note_zh": "2026-08 营收/售出间夜为 0（数据缺口或未入账）；主窗改用 2026-07-01～10-31，并含 10 月。",
        },
    }



def alt_collect(rev_rows, price_rows, caps, start, end, dta_mode: str) -> list[dict]:
    """dta_mode: same_day | forward7_rho05"""
    samples = []
    for r in rev_rows:
        ds = r.get("date")
        if not ds or ds < start or ds > end:
            continue
        we = bool(r.get("is_weekend")) or is_weekend_fri_sat(ds)
        for rt, cap in caps.items():
            sold = int(r.get(f"{rt}_sold") or 0)
            if sold <= 0:
                continue
            net = float(r.get(f"{rt}_net") or 0)
            ml = r.get(f"{rt}_meituan_list")
            if ml in (None, ""):
                ml = (price_rows.get(ds) or {}).get(f"{rt}_meituan_list") or ""
            try:
                P_list = float(ml) if ml not in (None, "") else None
            except ValueError:
                P_list = None
            adr_net = net / sold if sold else None
            P_implied = (adr_net / NET_TO_LIST) if adr_net and adr_net > 0 else None
            if P_list and P_list > 0:
                P_anchor, anchor_src = P_list, "meituan_list"
            elif P_implied and P_implied > 0:
                P_anchor, anchor_src = P_implied, "implied_net_div_0.40"
            else:
                continue
            yday = (datetime.strptime(ds, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
            hist, allp = build_hist_asof(price_rows, caps, yday)
            prow = price_rows.get(ds) or {}
            raw_inv = prow.get(f"{rt}_meituan_inv") or ""
            try:
                inv = int(float(raw_inv)) if raw_inv != "" else max(0, cap - sold)
            except ValueError:
                inv = max(0, cap - sold)
            start_avail = min(cap, max(0, inv + sold))
            if dta_mode == "same_day":
                today_d = datetime.strptime(ds, "%Y-%m-%d").date()
                rho = start_avail / cap if cap else 1.0
            else:  # forward7_rho05：近似周前挂牌，ρ 中性
                today_d = (datetime.strptime(ds, "%Y-%m-%d") - timedelta(days=7)).date()
                rho = 0.5
            row = compute_forward_price(rt, ds, today_d, rho, hist, allp, suggest=None)
            P_rule = row.get("P")
            if not P_rule:
                continue
            err = (P_anchor - P_rule) / P_rule
            samples.append({
                "date": ds, "month": ds[:7], "rt": rt, "is_weekend": we,
                "sold": sold, "P_anchor": round(P_anchor, 1), "anchor_src": anchor_src,
                "P_meituan_list": round(P_list, 1) if P_list else None,
                "P_implied_list": round(P_implied, 1) if P_implied else None,
                "P_rule": int(P_rule), "P_rule_rho": round(rho, 4),
                "P_rule_base": row.get("base"), "err_pct": round(err, 6),
                "err_pct_implied": round((P_implied - P_rule) / P_rule, 6) if P_implied else None,
                "err_pct_list": round((P_list - P_rule) / P_rule, 6) if P_list else None,
                "period_oct": ds.startswith("2026-10"),
                "period_pre_oct_in_window": start <= ds < "2026-10-01",
                "dta_mode": dta_mode,
            })
    return samples


def debiased_overlay_bounds(samples: list[dict]) -> dict:
    """去掉结构性中位偏差后，残差分布决定推理修正层该有多宽。"""
    errs = [s["err_pct"] for s in samples]
    if not errs:
        return {"n": 0}
    med = statistics.median(errs)
    resid = [x - med for x in errs]
    st = slice_stats([{"err_pct": x} for x in resid], "err_pct")
    # 建议：残差 B75/B90
    B75 = st["coverage"]["B75"]
    B90 = st["coverage"]["B90"]
    neg = [abs(x) for x in resid if x < 0]
    pos = [x for x in resid if x > 0]
    def r5(x):
        return round(round(x * 200) / 200, 3)
    down75 = min_B_for_coverage(neg, 0.75) if neg else B75
    down90 = min_B_for_coverage(neg, 0.90) if neg else B90
    up75 = min_B_for_coverage(pos, 0.75) if pos else B75
    up90 = min_B_for_coverage(pos, 0.90) if pos else B90
    up_max = r5(min(0.12, max(0.06, 0.55 * up75 + 0.45 * up90)))
    down_max = r5(min(0.18, max(0.08, 0.55 * down75 + 0.45 * down90)))
    return {
        "structural_median_bias_err_pct": round(med, 4),
        "structural_note_zh": (
            f"事后 same_day 规则价相对成交锚定的中位偏差为 {med:.1%}："
            "属规则层校准问题，不应全靠 ±3～8% 推理层吞掉。"
        ),
        "residual": st,
        "DELTA_MIN_PCT": 0.03,
        "DELTA_MAX_UP_PCT": up_max,
        "DELTA_MAX_DOWN_PCT": down_max,
        "DELTA_MAX_PCT": max(up_max, down_max),
        "pilot_cov_residual_at_8pct": st["coverage"]["cov_at_8pct"],
        "pilot_covers_residual_75": bool(st["coverage"]["pilot_band_3_8_covers_abs"]["enough_for_75"]),
        "pilot_covers_residual_90": bool(st["coverage"]["pilot_band_3_8_covers_abs"]["enough_for_90"]),
        "verdict_zh": (
            "去偏后 ±8% 仍偏紧" if not st["coverage"]["pilot_band_3_8_covers_abs"]["enough_for_75"]
            else ("去偏后 ±8% 够 75% 残差、不够 90%" if not st["coverage"]["pilot_band_3_8_covers_abs"]["enough_for_90"]
                  else "去偏后 ±8% 充足")
        ),
    }


def run_window(name, start, end, rev, prices, caps, reservations, p2r) -> dict:
    samples = collect_samples(rev, prices, caps, start, end)
    # 主口径
    primary = slice_stats(samples, "err_pct")
    # 仅挂牌锚定子集
    list_only = [s for s in samples if s["anchor_src"] == "meituan_list"]
    implied_errs = slice_stats(samples, "err_pct_implied")
    list_errs = slice_stats(list_only, "err_pct_list") if list_only else {"dist": {"n": 0}}
    br = group_breakdown(samples)
    cancel = cancel_vs_price_bias(reservations, prices, caps, p2r, start, end)
    hotel_nights = len({s["date"] for s in samples})
    return {
        "name": name,
        "start": start,
        "end": end,
        "n_rt_date_sold": len(samples),
        "n_hotel_nights_with_any_sold_rt": hotel_nights,
        "anchor_mix": {
            "meituan_list": sum(1 for s in samples if s["anchor_src"] == "meituan_list"),
            "implied_net_div_0.40": sum(
                1 for s in samples if s["anchor_src"] == "implied_net_div_0.40"
            ),
        },
        "primary_anchor_vs_Prule": primary,
        "implied_vs_Prule": implied_errs,
        "list_only_vs_Prule": list_errs,
        "breakdown": br,
        "cancel_vs_price": cancel,
        "suggest": suggest_bounds(primary) if primary["dist"].get("n") else None,
        # 轻量样本预览（每房型最多 2 条）
        "sample_preview": _preview(samples),
    }


def _preview(samples: list[dict], per_rt: int = 2) -> list[dict]:
    seen = defaultdict(int)
    out = []
    for s in sorted(samples, key=lambda x: (x["rt"], x["date"])):
        if seen[s["rt"]] >= per_rt:
            continue
        seen[s["rt"]] += 1
        out.append(
            {
                k: s[k]
                for k in (
                    "date",
                    "rt",
                    "sold",
                    "P_meituan_list",
                    "P_implied_list",
                    "P_anchor",
                    "P_rule",
                    "err_pct",
                    "anchor_src",
                )
            }
        )
    return out


def main() -> int:
    assert "write_prices" not in dir()  # belt
    caps = load_room_caps()
    rev = load_rev()
    prices = load_listing_prices()
    reservations = load_reservations()
    p2r = prop_to_rt()
    gaps = month_gap_note(rev)

    primary = run_window(
        "primary_Jul_Oct_2026",
        PRIMARY_START,
        PRIMARY_END,
        rev,
        prices,
        caps,
        reservations,
        p2r,
    )
    full = run_window(
        "full_ops_Apr_Oct_2026",
        FULL_START,
        FULL_END,
        rev,
        prices,
        caps,
        reservations,
        p2r,
    )
    # 也跑建议的 08–10（说明 8 月缺口）
    aug_oct = run_window(
        "Aug_Oct_2026_with_aug_gap",
        "2026-08-01",
        "2026-10-31",
        rev,
        prices,
        caps,
        reservations,
        p2r,
    )

    # 敏感度：周前视角 + 去偏残差（主窗）
    fwd = alt_collect(rev, prices, caps, PRIMARY_START, PRIMARY_END, "forward7_rho05")
    fwd_stats = slice_stats(fwd, "err_pct")
    debias = debiased_overlay_bounds(
        collect_samples(rev, prices, caps, PRIMARY_START, PRIMARY_END)
    )
    # 最终建议：以去偏残差为主（推理层职责），并报告原始缺口
    if debias.get("residual", {}).get("dist", {}).get("n"):
        primary["suggest"] = {
            "DELTA_MIN_PCT": debias["DELTA_MIN_PCT"],
            "DELTA_MAX_PCT": debias["DELTA_MAX_PCT"],
            "DELTA_MAX_UP_PCT": debias["DELTA_MAX_UP_PCT"],
            "DELTA_MAX_DOWN_PCT": debias["DELTA_MAX_DOWN_PCT"],
            "pilot_3_8": {
                "DELTA_MIN_PCT": PILOT_MIN,
                "DELTA_MAX_PCT": PILOT_MAX,
                "covers_75_abs_raw": bool(
                    (primary.get("primary_anchor_vs_Prule") or {})
                    .get("coverage", {})
                    .get("pilot_band_3_8_covers_abs", {})
                    .get("enough_for_75")
                ),
                "covers_90_abs_raw": bool(
                    (primary.get("primary_anchor_vs_Prule") or {})
                    .get("coverage", {})
                    .get("pilot_band_3_8_covers_abs", {})
                    .get("enough_for_90")
                ),
                "cov_abs_le_8pct_raw": (primary.get("primary_anchor_vs_Prule") or {})
                .get("coverage", {})
                .get("cov_at_8pct"),
                "cov_abs_le_8pct_residual": debias.get("pilot_cov_residual_at_8pct"),
                "covers_75_residual": debias.get("pilot_covers_residual_75"),
                "covers_90_residual": debias.get("pilot_covers_residual_90"),
                "verdict_zh": debias.get("verdict_zh"),
            },
            "structural_median_bias_err_pct": debias.get("structural_median_bias_err_pct"),
            "residual_abs_B50": debias["residual"]["coverage"]["B50"],
            "residual_abs_B75": debias["residual"]["coverage"]["B75"],
            "residual_abs_B90": debias["residual"]["coverage"]["B90"],
            "raw_abs_B50": (primary.get("primary_anchor_vs_Prule") or {}).get("coverage", {}).get("B50"),
            "raw_abs_B75": (primary.get("primary_anchor_vs_Prule") or {}).get("coverage", {}).get("B75"),
            "raw_abs_B90": (primary.get("primary_anchor_vs_Prule") or {}).get("coverage", {}).get("B90"),
            "forward7_rho05": fwd_stats,
            "rationale_zh": [
                debias.get("structural_note_zh", ""),
                f"原始 |err|：p50={_pct((primary.get('primary_anchor_vs_Prule') or {}).get('coverage', {}).get('B50'))}，"
                f"p75={_pct((primary.get('primary_anchor_vs_Prule') or {}).get('coverage', {}).get('B75'))}，"
                f"p90={_pct((primary.get('primary_anchor_vs_Prule') or {}).get('coverage', {}).get('B90'))}；"
                f"±8% 原始覆盖 { _pct((primary.get('primary_anchor_vs_Prule') or {}).get('coverage', {}).get('cov_at_8pct')) }",
                f"去偏残差 |err|：p50={_pct(debias['residual']['coverage']['B50'])}，"
                f"p75={_pct(debias['residual']['coverage']['B75'])}，"
                f"p90={_pct(debias['residual']['coverage']['B90'])}；"
                f"±8% 残差覆盖 {_pct(debias.get('pilot_cov_residual_at_8pct'))}（{debias.get('verdict_zh')}）",
                f"周前视角 forward7/ρ=0.5：|err| p50={_pct(fwd_stats['coverage']['B50'])}，"
                f"p75={_pct(fwd_stats['coverage']['B75'])}，p90={_pct(fwd_stats['coverage']['B90'])}，"
                f"±8%覆盖 {_pct(fwd_stats['coverage']['cov_at_8pct'])}",
                f"建议推理层：DELTA_MIN={_pct(debias['DELTA_MIN_PCT'])}，"
                f"上修MAX={_pct(debias['DELTA_MAX_UP_PCT'])}，下修MAX={_pct(debias['DELTA_MAX_DOWN_PCT'])}"
                f"（对称MAX={_pct(debias['DELTA_MAX_PCT'])}）；规则层另需消化结构性偏高",
                "对月均7万：优先加宽下修、并下调 same_day lead/软顶，避免虚高挂牌伤转化。",
            ],
            "impact_on_70k_zh": (
                "方向：规则偏高为主因时，单靠 ±8% 推理层不够；应（1）校准 P_rule 下行"
                "（2）推理层下修带加宽到约 "
                f"{_pct(debias['DELTA_MAX_DOWN_PCT'])}，利于填量冲 7 万净到手。"
            ),
        }

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    report = {
        "hotel": "百居易电竞酒店",
        "hostex": "Hostex",
        "location": "四川遂宁蓬溪",
        "rooms": f"{HOTEL_ROOMS}间/8房型",
        "tz": TZ,
        "ts": f"{now} {TZ}",
        "writes": False,
        "write_prices_called": False,
        "read_only": True,
        "method": {
            "question_zh": "纯规则价 P_rule 与实际成交锚定偏差分布，多大修正幅度能覆盖大部分真实成交",
            "P_actual_anchor_zh": (
                "主口径：房型×有 sold>0 的日期，优先当日美团挂牌 *_meituan_list 作市场成交对应挂牌锚定；"
                f"若无挂牌则用隐含挂牌 = (net/sold)/{NET_TO_LIST}。"
                "另报告 implied-only 与 list-only 偏差。"
            ),
            "P_rule_zh": (
                "事后重算 v2 compute_forward_price：today=该日、dta=0、ρ=meituan_inv/cap（缺则 cap-sold），"
                "base=截至昨日 90 天同 DOW 中位数。limitation：非历史当日规则机精确复现。"
            ),
            "err_pct": "(P_actual_anchor - P_rule) / P_rule",
            "pilot_bounds": [PILOT_MIN, PILOT_MAX],
            "net_to_list_factor": NET_TO_LIST,
            "monthly_net_target": MONTHLY_NET_TARGET,
        },
        "data_gaps": gaps,
        "windows": {
            "primary": primary,
            "full_ops": full,
            "aug_oct_reference": aug_oct,
        },
        "recommendation": primary.get("suggest"),
        "paths": {
            "script": str(Path(__file__).resolve()),
            "report": str(REPORT_PATH),
        },
        "one_liner_zh": None,
    }

    # 一句话结论
    sug = primary.get("suggest") or {}
    dist = (primary.get("primary_anchor_vs_Prule") or {}).get("dist") or {}
    cov = (primary.get("primary_anchor_vs_Prule") or {}).get("coverage") or {}
    report["sensitivity"] = {
        "forward7_rho05_primary": fwd_stats,
        "debiased_residual_primary": debias,
    }
    p3 = sug.get("pilot_3_8") or {}
    report["one_liner_zh"] = (
        f"主窗{PRIMARY_START}～{PRIMARY_END}共{dist.get('n', 0)}个房型×售出夜："
        f"原始|偏差| p50/p75/p90≈{_pct(cov.get('B50'))}/{_pct(cov.get('B75'))}/{_pct(cov.get('B90'))}，"
        f"±8%仅覆盖约{_pct(cov.get('cov_at_8pct'))}；"
        f"去偏后残差 p50/p75/p90≈{_pct(sug.get('residual_abs_B50'))}/{_pct(sug.get('residual_abs_B75'))}/{_pct(sug.get('residual_abs_B90'))}，"
        f"±8%残差覆盖约{_pct(p3.get('cov_abs_le_8pct_residual'))}（{p3.get('verdict_zh','')}）；"
        f"建议 DELTA_MIN={_pct(sug.get('DELTA_MIN_PCT'))}、上修MAX={_pct(sug.get('DELTA_MAX_UP_PCT'))}、"
        f"下修MAX={_pct(sug.get('DELTA_MAX_DOWN_PCT'))}；规则层另有约{_pct(sug.get('structural_median_bias_err_pct'))}结构性偏高需校准；零写价。"
    )

    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({
        "ok": True,
        "report": str(REPORT_PATH),
        "n_primary": dist.get("n"),
        "B50": cov.get("B50"),
        "B75": cov.get("B75"),
        "B90": cov.get("B90"),
        "cov8": cov.get("cov_at_8pct"),
        "suggest": sug,
        "one_liner_zh": report["one_liner_zh"],
        "write_prices_called": False,
    }, ensure_ascii=False, indent=2))
    return 0


def _pct(x) -> str:
    if x is None:
        return "n/a"
    try:
        return f"{float(x) * 100:.1f}%"
    except Exception:
        return str(x)


if __name__ == "__main__":
    raise SystemExit(main())
