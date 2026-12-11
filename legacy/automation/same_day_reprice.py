#!/usr/bin/env python3
"""当天改价：T1–T6 + 推理 overlay；定时 9 点主攻 D+1/D+2，D+0 偏硬。

两种模式:
  定时（默认）:
    - **9 点档（约 08–10 点）**：主调整 **明天(D+1)、后天(D+2)** 推理价
      （相对 P_rule 裁沿：下修≤18%、上修≤12%、非中性时 |delta|≥3%）；
      当天(D+0) 只做稀缺 UP / 持平，**不破地板、禁填量砍价**。
    - **18 点**：D+0 轻量地板/稀缺巡检（已取消 13:00）；不破地板、禁填量负向；
      DOWN 仅临近午夜清仓（H≤4）且受地板约束。进单每 30 分仍是当天主通道。
  进单 --on-order: 轻量检查；仅当某房型「剩余间数档」相对上次状态跨档，
                   或整店 Occ 跨过 0.70（T2 阈值，对 rem<=2 房型）时，
                   才对该房型跑规则+推理并可能写价（仍只动 D+0）；
                   未跨档 → empty_change，exit 0，不写价。

说明:
  进单触发与 T1–T6 decide_action 均按剩余间数 rem / rem_tier
  （+ H + Occ）；ρ / rho_tier 仅报告对照，不驱动 action。
  rem_1 alone 不再自动 UP（cap=1 全空 ≠ 惜售）；见 decide_action。
  写价链路：P规则（T 档 P' 或持有 live）→ 推理 → P写入=P_reason；
  |P写入-live|≥MIN_STEP 且未超当日改价次数才写；Hostex PMS 写接口成功后才 notify
  （不以美团 calendar 读回作门闩）。微店 zhukeyun = 美团×0.5 必同步。

用法:
  python3 legacy/automation/same_day_reprice.py
  python3 .../same_day_reprice.py --on-order
  python3 .../same_day_reprice.py --dry-run --on-order
  python3 .../same_day_reprice.py --date 2026-10-30

退出码: 0（含无变更）；非 0 表示写价/核对失败。
报告: legacy/automation/last_same_day_report.json
状态: legacy/automation/same_day_state.json
"""
from __future__ import annotations
import argparse, json, sys, time
from datetime import datetime, date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from hostex_pricing_lib import (
    DATA, load_listing_map, load_room_caps, prop_to_rt, round10,
    fetch_calendar, write_prices, curl_json, load_price_hist, CN_DOW,
    verify_write_hostex_pms, optional_channel_side_evidence,
    listings_ota_write, sync_zhukeyun_half,
    compute_forward_price, fetch_property_avail_range, group_ranges,
)
import notify as notify_mod
import reasoning_overlay as ro
import forward_anchor_ledger as anchors
import channel_compensate as chcomp

STATE_PATH = Path(__file__).resolve().parent / 'same_day_state.json'
REPORT_PATH = Path(__file__).resolve().parent / 'last_same_day_report.json'
MAX_CHANGES_PER_RT = 3
MIN_STEP = 20
OCC_T2_THRESHOLD = 0.70  # T2: Occ_hotel >= 0.70

# 当天软地板（美团挂牌）：Occ 再低也不破；与 2026-11-02 整改报告一致
SOFT_FLOOR_TODAY = {
    # 2026-11-02 通话确认回补价即当天地板（Occ 再低也不破）
    '电竞大床': 370,
    '电竞双人': 380,
    '电竞四人': 440,
    '电竞单人': 200,
    '豪华单人': 250,
    '豪华浴缸': 390,
    '商务大床': 300,
    '商务双床': 240,
}

# 9 点 routine 窗口（Asia/Shanghai 本地小时）：主攻 D+1/D+2
MORNING_HOUR_LO = 8
MORNING_HOUR_HI = 10  # inclusive


def hours_to_midnight(now: datetime) -> float:
    end = datetime.combine(now.date(), datetime.strptime('23:59', '%H:%M').time())
    return max(0.0, (end - now).total_seconds() / 3600.0)


def rho_tier(rho: float) -> str:
    """余房占比档位（仍供 T1–T6 decide_action / 报告对照）：≤0.25 / ≤0.50 / ≤0.75 / >0.75。

    进单触发已改用 rem_tier（按剩余间数）；本函数不再驱动 --on-order 跨档。
    """
    if rho <= 0.25:
        return 'le_0.25'
    if rho <= 0.50:
        return 'le_0.50'
    if rho <= 0.75:
        return 'le_0.75'
    return 'gt_0.75'


def rem_tier(rem: int) -> str:
    """按该房型剩余间数定档（小库存 1–4 间视角；进单 --on-order 触发用）。"""
    rem = int(rem)
    if rem <= 0:
        return 'rem_0'
    if rem == 1:
        return 'rem_1'
    if rem == 2:
        return 'rem_2'
    return 'rem_3plus'


def load_state(today: str) -> dict:
    if STATE_PATH.exists():
        st = json.loads(STATE_PATH.read_text())
        if st.get('date') == today:
            st.setdefault('changes', {})
            st.setdefault('rho_tier', {})  # 并行保留，供对照/旧逻辑
            st.setdefault('rem_tier', {})  # rt -> 上次剩余间数档
            # occ_ge_070: None = 尚无快照；bool = 上次是否 ≥0.70
            if 'occ_ge_070' not in st:
                st['occ_ge_070'] = None
            return st
    return {
        'date': today,
        'changes': {},       # rt -> 当日已改次数
        'rho_tier': {},      # rt -> 上次 ρ 档位（并行对照；触发已改用 rem_tier）
        'rem_tier': {},      # rt -> 上次剩余间数档 rem_0/1/2/3plus
        'occ_ge_070': None,  # 上次整店 Occ 是否 ≥ 0.70
    }


def save_state(st: dict) -> None:
    STATE_PATH.write_text(json.dumps(st, ensure_ascii=False, indent=2))


def hist_median_meituan(hist, rt: str, today: str, lookback_days: int = 30) -> float | None:
    import statistics
    from datetime import timedelta
    td = datetime.strptime(today, '%Y-%m-%d')
    start = td - timedelta(days=lookback_days)
    end = td - timedelta(days=1)
    dow = CN_DOW[td.weekday()]
    vals = [p for d, p, dw in hist.get(rt, [])
            if start <= datetime.strptime(d, '%Y-%m-%d') <= end and dw == dow]
    if not vals:
        vals = [p for d, p, _ in hist.get(rt, [])
                if start <= datetime.strptime(d, '%Y-%m-%d') <= end]
    return statistics.median(vals) if vals else None


def adr_hist_net(rt: str) -> float:
    """近30日到手 ADR 近似：用策略表硬编码/stats；缺省用挂牌*0.40。"""
    defaults = {
        '电竞大床': 201.2, '电竞双人': 208.6, '电竞四人': 282.3, '电竞单人': 116.1,
        '豪华单人': 136.2, '豪华浴缸': 100.3, '商务大床': 122.4, '商务双床': 134.1,
    }
    return defaults.get(rt, 150.0)


def decide_action(rem: int, H: float, occ_hotel: float, is_we_hol: bool,
                  P_cur: float, P_hist: float | None,
                  cap: int | None = None) -> str | None:
    """T1–T6：按剩余间数 rem / rem_tier 决定 UP/DOWN（不用 ρ 阈值）。

    小库存语义：
      - 剩 1 间 ≠ 最高惜售档。尤其 cap=1 时 rem_1=型内全空，禁止因此自动 UP。
      - 已废除「rem_tier==rem_1 ∧ H≤12 → UP」。
      - 真正卖过只剩 1：rem < cap 且 rem≤1 → 可 UP。
      - 整店 Occ≥0.70 且 rem≤2 → 可 UP（店级紧张）。
      - rem==cap（型内全空）不因 rem_1 涨价。
      - 剩得多（rem_3plus）偏清仓降；rem_0 售罄跳过。

    映射（2026-11-01 rem_1 修正后）：
      UP：
        - rem≤2 且 Occ≥0.70 且 H≤18
        - 或 rem < cap 且 rem≤1（真正卖到只剩1；含周末/历史偏低场景）
      DOWN：
        - rem_tier==rem_3plus 且 H≤8
        - 或 rem≥2 且 H≤4
      rem_0：None
    """
    rem = int(rem)
    tier = rem_tier(rem)
    if tier == 'rem_0' or rem <= 0:
        return None  # 售罄：不改价
    sold_down = (cap is None) or (rem < int(cap))  # rem==cap → 型内全空，非「卖到剩1」
    # UP first (mutex) — 不再用 rem_1∧H≤12 盲涨
    if rem <= 2 and occ_hotel >= OCC_T2_THRESHOLD and H <= 18:
        return 'UP'
    if sold_down and rem <= 1:
        # 真正卖过只剩1；周末/历史偏低也落在此分支
        _ = (is_we_hol, P_cur, P_hist)  # 保留入参供审计；不再单独开 rem==1 盲涨
        return 'UP'
    # DOWN：仅临近午夜清仓（H≤4）；白天禁止填量式降价（9/13/18 近端偏硬）
    if tier == 'rem_3plus' and H <= 4:
        return 'DOWN'
    if rem >= 2 and H <= 4:
        return 'DOWN'
    return None


def calc_P_prime(action: str, P_cur: float, rho: float, H: float,
                 P_hist: float | None, adr: float, is_we_hol: bool) -> int | None:
    """返回新价；DOWN 时若已低于地板则返回 None（跳过，避免地板反推涨价）。"""
    ph = P_hist or P_cur
    floor = 1.15 * adr / 0.40
    if action == 'UP':
        p = min(P_cur * (1 + 0.06 + 0.10 * (1 - rho) + (0.04 if is_we_hol else 0)),
                1.20 * ph, P_cur + 80)
        Pp = round10(p)
        if Pp - P_cur < MIN_STEP:
            Pp = round10(P_cur + MIN_STEP)
        return int(Pp)
    # DOWN: 乘法下调，但不低于 max(0.85*P_hist, floor, P_cur-100)；且不得高于 P_cur
    raw = P_cur * (0.92 - (0.05 if H <= 4 else 0))
    lower = max(0.85 * ph, floor, P_cur - 100)
    if P_cur <= lower + 1e-6:
        return None  # 已在地板附近，降不动
    p = max(raw, lower)
    p = min(p, P_cur)  # 降价动作禁止上调
    Pp = round10(p)
    if P_cur - Pp < MIN_STEP:
        Pp = round10(P_cur - MIN_STEP)
    if Pp >= P_cur:
        return None
    if Pp < lower - 15:  # 圆整后略破地板可接受小偏差，过低则拉回
        Pp = round10(lower)
    if Pp >= P_cur:
        return None
    return int(Pp)



def soft_floor_today(rt: str) -> int:
    return int(SOFT_FLOOR_TODAY.get(rt, 0))


def is_morning_slot(now: datetime) -> bool:
    """9 点 routine 窗口：主攻 D+1/D+2（总则：定时仅 9+18，已取消 13）。"""
    return MORNING_HOUR_LO <= now.hour <= MORNING_HOUR_HI


def is_evening_slot(now: datetime) -> bool:
    """18 点 D+0 地板/稀缺巡检窗口。"""
    return 17 <= now.hour <= 19


def apply_d0_floor(rt: str, P_cur: int, P_write: int, action_eff: str | None) -> tuple[int, str | None]:
    """夹当天地板；若地板迫使升到 ≥P_cur 且本非 UP，则视为持平跳过（由调用方处理）。"""
    fl = soft_floor_today(rt)
    note = None
    if fl and P_write < fl:
        P_write = fl
        note = f'clamp_floor_{fl}'
    return int(P_write), note



def same_day_channel_scope(today_s: str, morning: bool, now: datetime) -> tuple[str, str]:
    """当天任务覆盖：D+0；9 点窗口另含 D+1/D+2。"""
    start = today_s
    end = today_s
    if morning:
        _d1, d2 = anchors.morning_dates(now)
        end = d2
    return start, end


def run_morning_capture_and_channel_repair(
    *,
    today_s: str,
    now: datetime,
    morning: bool,
    lm: list,
    dry_run: bool,
) -> tuple[dict | None, dict | None]:
    """9 点窗口官方读回后落锚（不重置已有入住日）；并在覆盖范围内补偿渠道。不发信。"""
    capture = None
    repair = None
    if morning and not dry_run:
        d1, d2 = anchors.morning_dates(now)
        capture = anchors.capture_morning_anchors(
            now=now, dates=[d1, d2], lm=lm, force=False,
        )
    if not dry_run:
        start, end = same_day_channel_scope(today_s, morning, now)
        repair = chcomp.repair_channels_in_range(start, end, lm=lm, dry_run=False)
    return capture, repair


def plan_morning_d1_d2(
    *,
    today_s: str,
    caps: dict,
    lm: list,
    hist,
    allp,
    occ_hotel: float,
    pace_gap_ratio: float | None,
) -> tuple[list[dict], dict]:
    """9 点主调整：明天/后天推理价。

    上下限相对前一日 9 点已落地挂牌锚（-18%/+12%），同入住日滚动不重置。
    缺锚 fail-closed 跳过，不以 P_rule 或现价顶替。
    最小动作阈值：相对现价 P_cur 变动 <3% 或绝对差≤10 则不动（与锚参照分开）。
    """
    today_d = datetime.strptime(today_s, '%Y-%m-%d').date()
    d1 = (today_d + timedelta(days=1)).strftime('%Y-%m-%d')
    d2 = (today_d + timedelta(days=2)).strftime('%Y-%m-%d')
    start_s, end_s = d1, d2
    meta = {'range': [start_s, end_s], 'skipped': [], 'ok': True}
    try:
        avail_fwd, avail_meta = fetch_property_avail_range(start_s, end_s)
    except Exception as e:
        meta['ok'] = False
        meta['error'] = str(e)
        return [], meta
    if not avail_meta.get('ok') or not avail_fwd:
        meta['ok'] = False
        meta['error'] = 'property_availabilities_failed'
        meta['avail_meta'] = avail_meta
        return [], meta
    meta['avail_meta'] = avail_meta

    mt = []
    seen = set()
    for x in lm:
        if x['channel_type'] != 'meituan_hotel':
            continue
        if x['room_type'] in seen:
            continue
        seen.add(x['room_type'])
        mt.append(x)
    cal = fetch_calendar(mt, start_s, end_s)
    live: dict[tuple[str, str], int] = {}
    if cal.get('error_code') == 200:
        id2 = {x['listing_id']: x for x in mt}
        for L in (cal.get('data') or {}).get('listings') or []:
            meta_l = id2.get(L['listing_id'])
            if not meta_l:
                continue
            rt = meta_l['room_type']
            for day in L.get('calendar') or []:
                ds = day.get('date')
                pr = day.get('price')
                if ds and pr is not None and (rt, ds) not in live:
                    live[(rt, ds)] = int(pr)

    suggest = None
    bt = DATA / 'backtest_single_rooms.json'
    if bt.exists():
        try:
            suggest = json.loads(bt.read_text())['conclusion']['suggest_table']
        except Exception:
            suggest = None

    rev_rows = ro.load_revenue_rows()
    changes: list[dict] = []
    for ds in (d1, d2):
        dta = (datetime.strptime(ds, '%Y-%m-%d').date() - today_d).days
        for rt in caps:
            rem = int((avail_fwd.get(rt) or {}).get(ds, caps[rt]))
            rho = rem / caps[rt] if caps[rt] else 1.0
            row = compute_forward_price(rt, ds, today_d, rho, hist, allp, suggest)
            P_rule = row.get('P')
            if P_rule is None:
                meta['skipped'].append({'rt': rt, 'date': ds, 'skip': 'no_P_rule'})
                continue
            P_anchor = anchors.lookup_anchor_price(rt, ds)
            if P_anchor is None:
                meta['skipped'].append(anchors.missing_anchor_skip(rt, ds, dta))
                continue
            ov = ro.overlay_for_forward_cell(
                P_rule=int(P_rule), rt=rt, ds=ds, today=today_s, rho=rho,
                dta=dta, hist=hist, allp=allp, rev_rows=rev_rows,
                pace_gap_ratio=pace_gap_ratio, layer='week',
                P_anchor=int(P_anchor),
            )
            P_new = int(ov['P_reason'])
            P_cur = live.get((rt, ds))
            if P_cur is None:
                meta['skipped'].append({'rt': rt, 'date': ds, 'skip': 'no_live'})
                continue
            # 最小动作阈值：相对现价 P_cur（不是锚）变动 <3% 或差≤10 则不动
            rel = abs(P_new - P_cur) / float(P_cur) if P_cur else 1.0
            if rel < 0.03 or abs(P_new - P_cur) <= 10:
                meta['skipped'].append({
                    'rt': rt, 'date': ds, 'skip': 'below_3pct_or_10',
                    'P_cur': P_cur, 'P_rule': int(P_rule), 'P_reason': P_new,
                    'P_anchor': int(P_anchor),
                    'rel_pct': round(rel, 4),
                    'bounds_ref': ov.get('bounds_ref'),
                })
                continue
            changes.append({
                'rt': rt,
                'date': ds,
                'dta': dta,
                'action': 'FORWARD_REASON',
                'P_cur': P_cur,
                'P_rule': int(P_rule),
                'P_anchor': int(P_anchor),
                'P_reason': P_new,
                'P_new': P_new,
                'delta_pct': ov.get('delta_pct'),
                'clipped': ov.get('clipped'),
                'bounds': ov.get('bounds'),
                'bounds_ref': ov.get('bounds_ref'),
                'reason_short': ov.get('reason_short'),
                'rho': round(rho, 3),
                'remaining': rem,
                'rem_tier': rem_tier(rem),
                'occ_hotel': round(occ_hotel, 3),
                'trigger_source': '定时9点·D+1/D+2',
            })
    meta['n_planned'] = len(changes)
    return changes, meta


def all_property_ids() -> list[int]:
    """全部物理房源 id（room_types.json）。"""
    rt = json.loads((DATA / 'room_types.json').read_text())['data']['room_types']
    return [p['id'] for x in rt for p in x['properties']]


def fetch_property_avail(today: str) -> tuple[dict[str, int], dict]:
    """主库存：GET /availabilities?property_ids=...（房源主日历，含现场/手工占用）。

    必须带 property_ids；禁止 POST（POST 是关房写接口）。
    成功返回 (各房型可售间数, meta)；失败返回 ({}, meta)，由调用方报警，勿静默当全空。
    """
    caps = load_room_caps()
    p2r = prop_to_rt()
    ids = ','.join(str(i) for i in all_property_ids())
    resp = curl_json(
        'GET',
        f'/availabilities?property_ids={ids}&start_date={today}&end_date={today}',
    )
    meta = {
        'ok': False,
        'source': 'property_availabilities',
        'error_code': resp.get('error_code'),
        'error_msg': resp.get('error_msg'),
        'request_id': resp.get('request_id'),
        'n_properties': 0,
        'unavailable_property_ids': [],
    }
    if resp.get('error_code') != 200 or 'data' not in resp:
        return {}, meta

    counts = {rt: 0 for rt in caps}
    unavail = []
    for prop in (resp.get('data') or {}).get('properties') or []:
        meta['n_properties'] += 1
        rt = p2r.get(prop['id'])
        if not rt:
            continue
        for a in prop.get('availabilities') or []:
            if a.get('date') != today:
                continue
            if a.get('available'):
                counts[rt] += 1
            else:
                unavail.append({'property_id': prop['id'], 'room_type': rt})
    meta['ok'] = True
    meta['unavailable_property_ids'] = unavail
    meta['available_rooms'] = sum(counts.values())
    meta['occupied_or_blocked'] = len(unavail)
    return counts, meta


def count_stays_covering(today: str) -> dict:
    """交叉核对：/reservations 覆盖 tonight 的 accepted 单（含 hostex_direct 现场/手工）。"""
    p2r = prop_to_rt()
    by_rt = {rt: 0 for rt in load_room_caps()}
    by_channel: dict[str, int] = {}
    samples = []
    offset = 0
    scanned = 0
    while offset <= 500:
        resp = curl_json('GET', f'/reservations?offset={offset}&limit=100')
        items = (resp.get('data') or {}).get('reservations') or []
        if not items:
            break
        for x in items:
            scanned += 1
            st = x.get('status')
            if st not in ('accepted', 'wait_pay', 'wait_accept'):
                continue
            cin = x.get('check_in_date')
            cout = x.get('check_out_date')
            if not cin or not cout or not (cin <= today < cout):
                continue
            ch = x.get('channel_type') or 'unknown'
            by_channel[ch] = by_channel.get(ch, 0) + 1
            pid = x.get('property_id')
            rt = p2r.get(pid) if pid is not None else None
            if rt:
                by_rt[rt] = by_rt.get(rt, 0) + 1
            if len(samples) < 8:
                samples.append({
                    'reservation_code': x.get('reservation_code'),
                    'channel_type': ch,
                    'property_id': pid,
                    'room_type': rt,
                    'check_in_date': cin,
                    'check_out_date': cout,
                    'status': st,
                })
        if len(items) < 100:
            break
        offset += 100
    occupied = sum(by_rt.values())
    return {
        'ok': True,
        'source': 'reservations',
        'occupied_rooms': occupied,
        'by_room_type': by_rt,
        'by_channel': by_channel,
        'scanned': scanned,
        'samples': samples,
    }


MONTHLY_NET_TARGET = 70000  # 整月到手总账（用户确认）


def month_kpi_snapshot(today: str) -> dict:
    """本月累计到手 ÷ 已过夜数，对标 MONTHLY_NET_TARGET。

    数据源优先 daily_revenue_full.json；缺文件则只返回目标说明。
    """
    from datetime import datetime as _dt
    td = _dt.strptime(today, '%Y-%m-%d').date()
    month_start = td.replace(day=1).isoformat()
    path = DATA / 'daily_revenue_full.json'
    out = {
        'target_month_net': MONTHLY_NET_TARGET,
        'target_avg_per_night': round(MONTHLY_NET_TARGET / 30.0, 1),
        'month': td.strftime('%Y-%m'),
        'as_of': today,
        'source': None,
        'mtd_net': None,
        'nights_elapsed': None,
        'avg_per_night': None,
        'pace_month_projection': None,
        'vs_target_avg': None,
    }
    if not path.exists():
        out['note'] = '缺 daily_revenue_full.json，仅记录目标'
        return out
    try:
        rows = json.loads(path.read_text())
    except Exception as e:
        out['note'] = f'read fail: {e}'
        return out
    # rows: date -> {net/...} or list
    mtd = 0.0
    nights = 0
    if isinstance(rows, dict) and 'days' in rows:
        iterable = rows['days']
    elif isinstance(rows, list):
        iterable = rows
    elif isinstance(rows, dict):
        iterable = [{'date': k, **(v if isinstance(v, dict) else {'net': v})}
                    for k, v in rows.items()]
    else:
        out['note'] = 'unknown daily_revenue shape'
        return out

    for row in iterable:
        if not isinstance(row, dict):
            continue
        d = row.get('date') or row.get('day')
        if not d or d < month_start or d >= today:
            continue  # 已过夜：不含今天未结束
        net = row.get('net')
        if net is None:
            net = (row.get('revenue_net_到手') or row.get('net_revenue')
                   or row.get('到手') or row.get('received')
                   or row.get('revenue_received_est'))
        if net is None and isinstance(row.get('totals'), dict):
            net = row['totals'].get('net')
        if net is None:
            continue
        try:
            mtd += float(net)
            nights += 1
        except (TypeError, ValueError):
            continue
    out['source'] = 'daily_revenue_full.json'
    out['mtd_net'] = round(mtd, 1)
    out['nights_elapsed'] = nights
    if nights > 0:
        avg = mtd / nights
        out['avg_per_night'] = round(avg, 1)
        # 按当月天数粗投影
        import calendar
        dim = calendar.monthrange(td.year, td.month)[1]
        out['pace_month_projection'] = round(avg * dim, 1)
        out['vs_target_avg'] = round(avg - out['target_avg_per_night'], 1)
    return out


def crosscheck_inventory(avail: dict[str, int], caps: dict[str, int],
                         today: str) -> dict:
    """主日历占用 vs 订单占用；差 >1 间则报警。"""
    sold_by_avail = {rt: caps[rt] - avail.get(rt, 0) for rt in caps}
    sold_hotel = sum(sold_by_avail.values())
    res = count_stays_covering(today)
    occ_res = res.get('occupied_rooms', 0)
    delta = sold_hotel - occ_res
    alert = abs(delta) > 1
    return {
        'sold_from_property_avail': sold_hotel,
        'sold_by_room_type_avail': sold_by_avail,
        'reservations': res,
        'delta_avail_minus_reservations': delta,
        'alert': alert,
        'alert_msg': (
            f'库存交叉核对异常：主日历占用 {sold_hotel} 间，订单覆盖 {occ_res} 间，差 {delta}'
            if alert else None
        ),
    }


def select_on_order_rts(
    caps: dict[str, int],
    avail: dict[str, int],
    occ_hotel: float,
    state: dict,
) -> tuple[set[str], dict]:
    """进单模式：选出「剩余间数档」跨档或受 Occ≥0.70 跨档影响的房型。

    档位按 rem（该房型还剩几间）：rem_0 / rem_1 / rem_2 / rem_3plus。
    无 rem_tier 快照（含仅有旧 rho_tier 的 state）：只建立基线，不触发改价。
    返回 (candidate_rts, debug_info)。
    """
    prev_rem: dict = state.get('rem_tier') or {}
    prev_occ = state.get('occ_ge_070')  # None | bool
    cur_occ_ge = occ_hotel >= OCC_T2_THRESHOLD
    cur_rem_tiers = {}
    cur_rho_tiers = {}  # 报告对照
    crossed_rem = []
    candidates: set[str] = set()

    # 无 rem_tier：视为首次基线（兼容旧 state 仅有 rho_tier）
    has_rem_baseline = bool(prev_rem)

    for rt in caps:
        rem = int(avail.get(rt, caps[rt]))
        rho = rem / caps[rt] if caps[rt] else 1.0
        tier = rem_tier(rem)
        cur_rem_tiers[rt] = tier
        cur_rho_tiers[rt] = rho_tier(rho)
        if not has_rem_baseline:
            continue
        prev = prev_rem.get(rt)
        if prev is None:
            # 该房型尚无历史：不跨档，仅快照
            continue
        if prev != tier:
            crossed_rem.append({
                'rt': rt, 'from': prev, 'to': tier,
                'rem': rem, 'rho': round(rho, 3),
            })
            candidates.add(rt)

    occ_crossed = False
    if has_rem_baseline and prev_occ is not None and bool(prev_occ) != cur_occ_ge:
        occ_crossed = True
        # Occ 跨过 0.70 → 对可能受 T2 影响的偏空房型（当前 rem<=2，≈ρ≤0.50）再评估
        for rt in caps:
            rem = int(avail.get(rt, caps[rt]))
            if rem <= 2:
                candidates.add(rt)

    info = {
        'cur_rem_tiers': cur_rem_tiers,
        'prev_rem_tiers': dict(prev_rem),
        'cur_tiers': cur_rho_tiers,  # 兼容旧报告字段名（ρ 档对照）
        'prev_tiers': dict(state.get('rho_tier') or {}),
        'crossed_rem': crossed_rem,
        'crossed_rho': crossed_rem,  # 兼容旧字段名；内容已是 rem 跨档
        'occ_crossed': occ_crossed,
        'prev_occ_ge_070': prev_occ,
        'cur_occ_ge_070': cur_occ_ge,
        'baseline_only': not has_rem_baseline,
        'trigger': 'rem_tier',
    }
    return candidates, info


def snapshot_tiers_into_state(
    state: dict,
    caps: dict[str, int],
    avail: dict[str, int],
    occ_hotel: float,
) -> None:
    """把当前 rem 档位（及并行 ρ 档）与 Occ≥0.70 写入 state（不碰 changes 计数）。"""
    rem_tiers = {}
    rho_tiers = {}
    for rt in caps:
        rem = int(avail.get(rt, caps[rt]))
        rho = rem / caps[rt] if caps[rt] else 1.0
        rem_tiers[rt] = rem_tier(rem)
        rho_tiers[rt] = rho_tier(rho)
    state['rem_tier'] = rem_tiers
    state['rho_tier'] = rho_tiers  # 并行保留对照
    state['occ_ge_070'] = occ_hotel >= OCC_T2_THRESHOLD


def main() -> int:
    ap = argparse.ArgumentParser(
        description='百居易当天改价：定时全量 T1–T6，或 --on-order 按剩余间数跨档轻量检查')
    ap.add_argument('--date', help='入住日 YYYY-MM-DD，默认今天(Asia/Shanghai)')
    ap.add_argument('--dry-run', action='store_true', help='只算不写价、不写 same_day_state（正式 state 不污染）')
    ap.add_argument(
        '--on-order', action='store_true',
        help='进单触发：仅当剩余间数档(rem)跨档或 Occ 跨过 0.70 时才对该房型跑 T1–T6')
    ap.add_argument(
        '--force-morning', action='store_true',
        help='自检：强制走 9 点主攻 D+1/D+2 分支（不改时钟）')
    args = ap.parse_args()
    now = datetime.now()  # box is Asia/Shanghai
    today = args.date or now.strftime('%Y-%m-%d')
    H = hours_to_midnight(now) if today == now.strftime('%Y-%m-%d') else 12.0
    mode = 'on_order' if args.on_order else 'scheduled'

    caps = load_room_caps()
    lm = load_listing_map()
    hist, allp_boot = load_price_hist()
    state = load_state(today)

    # current prices + inventory from calendar
    cal = fetch_calendar(lm, today, today)
    if cal.get('error_code') != 200:
        report = {
            'ok': False, 'empty_change': True, 'error': cal.get('error_msg'),
            'date': today, 'mode': mode, 'changes': [],
        }
        REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps(report, ensure_ascii=False))
        return 1

    id2 = {x['listing_id']: x for x in lm}
    cur_price = {}
    # 美团日历只取挂牌价（不参与整店入住/余房）
    meituan_inv_debug = {rt: None for rt in caps}
    for L in cal['data']['listings']:
        meta = id2[L['listing_id']]
        if meta['channel_type'] != 'meituan_hotel':
            continue
        for d in L['calendar']:
            if d['date'] != today:
                continue
            rt = meta['room_type']
            if rt not in cur_price:
                cur_price[rt] = d.get('price')
            inv = d.get('inventory')
            if inv is not None:
                prev = meituan_inv_debug[rt]
                meituan_inv_debug[rt] = inv if prev is None else max(prev, inv)

    avail, avail_meta = fetch_property_avail(today)
    if not avail_meta.get('ok') or not avail:
        report = {
            'ok': False, 'empty_change': True,
            'error': 'property_availabilities_failed',
            'avail_meta': avail_meta,
            'date': today, 'mode': mode, 'changes': [],
            'kpi_month': month_kpi_snapshot(today),
            'ts': now.strftime('%Y-%m-%d %H:%M:%S Asia/Shanghai'),
        }
        REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps({
            'ok': False, 'error': 'property_availabilities_failed',
            'error_msg': avail_meta.get('error_msg'),
        }, ensure_ascii=False))
        return 1

    inv_cross = crosscheck_inventory(avail, caps, today)
    sold_hotel = inv_cross['sold_from_property_avail']
    occ_hotel = sold_hotel / 24.0
    is_we = datetime.strptime(today, '%Y-%m-%d').weekday() in (4, 5)
    kpi_month = month_kpi_snapshot(today)

    # 进单模式：跨档筛选
    on_order_info = None
    evaluate_rts = set(caps.keys())
    if args.on_order:
        candidates, on_order_info = select_on_order_rts(caps, avail, occ_hotel, state)
        evaluate_rts = candidates
        if not evaluate_rts:
            # 未跨档（或首次建基线）：更新档位快照后 empty_change
            if not args.dry_run:
                snapshot_tiers_into_state(state, caps, avail, occ_hotel)
                save_state(state)
            report = {
                'ok': True,
                'empty_change': True,
                'reason': 'no_tier_cross' if not on_order_info.get('baseline_only')
                          else 'baseline_snapshot',
                'date': today,
                'mode': mode,
                'H': round(H, 2),
                'occ_hotel': round(occ_hotel, 3),
                'avail': avail,
                'avail_meta': avail_meta,
                'inventory_crosscheck': inv_cross,
                'meituan_inventory_debug_only': meituan_inv_debug,
                'kpi_month': kpi_month,
                'rem_tiers': on_order_info['cur_rem_tiers'],
                'rho_tiers': on_order_info['cur_tiers'],
                'on_order': on_order_info,
                'changes': [],
                'dry_run': args.dry_run,
                'ts': now.strftime('%Y-%m-%d %H:%M:%S Asia/Shanghai'),
            }
            if inv_cross.get('alert'):
                report['ok'] = False
                report['alert'] = inv_cross.get('alert_msg')
            REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2))
            print(json.dumps({
                'ok': True, 'empty_change': True, 'mode': mode,
                'reason': report['reason'], 'n_candidates': 0,
            }, ensure_ascii=False))
            return 0

    planned = []
    for rt in caps:
        if rt not in evaluate_rts:
            continue
        rem = avail.get(rt, caps[rt])
        rho = rem / caps[rt] if caps[rt] else 1.0
        P_cur = cur_price.get(rt)
        if P_cur is None:
            continue
        P_hist = hist_median_meituan(hist, rt, today)
        action = decide_action(rem, H, occ_hotel, is_we, P_cur, P_hist, cap=caps[rt])
        used = state['changes'].get(rt, 0)
        if used >= MAX_CHANGES_PER_RT:
            planned.append({'rt': rt, 'skip': 'max_changes', 'action': action,
                            'rho': round(rho, 3), 'tier': rho_tier(rho),
                            'rem': rem, 'rem_tier': rem_tier(rem)})
            continue
        # 无 T 动作：持有 live 作 P_rule，仍叠推理；有动作先算 P'
        if action:
            Pp = calc_P_prime(action, P_cur, rho, H, P_hist, adr_hist_net(rt), is_we)
        else:
            Pp = None
        if Pp is None:
            P_rule = int(P_cur)
            action_eff = None
        else:
            P_rule = int(Pp)
            action_eff = action
        ov = ro.overlay_for_same_day_cell(
            P_rule=P_rule, P_cur=P_cur, P_hist=P_hist, adr=adr_hist_net(rt),
            rho=rho, occ_hotel=occ_hotel, today=today, rt=rt, hist=hist,
            pace_gap_ratio=kpi_month.get('pace_gap_ratio') if isinstance(kpi_month, dict) else None,
        )
        P_write = int(ov['P_reason'])
        P_write, floor_note = apply_d0_floor(rt, int(P_cur), P_write, action_eff)
        # 非稀缺 UP 时：不允许地板/规则把当天价再砍下去（不靠降价换量）
        if (action_eff != 'UP') and P_write < int(P_cur):
            planned.append({
                'rt': rt, 'skip': 'd0_no_fill_cut',
                'action': action_eff or action, 'P_cur': P_cur,
                'P_rule': P_rule, 'P_reason': int(ov['P_reason']),
                'P_clamped': P_write, 'floor_note': floor_note,
                'rho': round(rho, 3), 'tier': rho_tier(rho),
                'remaining': rem, 'rem_tier': rem_tier(rem),
            })
            continue
        if abs(P_write - P_cur) < MIN_STEP:
            planned.append({
                'rt': rt, 'skip': 'below_min_step_after_overlay',
                'action': action_eff or action, 'P_cur': P_cur,
                'P_rule': P_rule, 'P_reason': P_write,
                'floor_note': floor_note,
                'rho': round(rho, 3), 'tier': rho_tier(rho),
                'remaining': rem, 'rem_tier': rem_tier(rem),
                'overlay': {k: ov.get(k) for k in
                            ('delta_pct', 'delta', 'clipped', 'bounds', 'reason_short')},
            })
            continue
        if P_write == P_cur:
            continue
        planned.append({
            'rt': rt,
            'date': today,
            'dta': 0,
            'action': action_eff or 'REASON',
            'P_cur': P_cur, 'P_rule': P_rule, 'P_reason': P_write, 'P_new': P_write,
            'delta_rule_to_reason': ov.get('delta'),
            'delta_pct': ov.get('delta_pct'),
            'clipped': ov.get('clipped'),
            'bounds': ov.get('bounds'),
            'reason_short': ov.get('reason_short'),
            'floor_note': floor_note,
            'rho': round(rho, 3), 'tier': rho_tier(rho),
            'remaining': rem, 'rem_tier': rem_tier(rem),
            'H': round(H, 2),
            'occ_hotel': round(occ_hotel, 3), 'P_hist': P_hist,
            'trigger_source': '进单' if args.on_order else '定时',
        })

    changes = [p for p in planned if 'P_new' in p]
    forward_meta = None
    morning = (not args.on_order) and (is_morning_slot(now) or args.force_morning)
    if morning:
        # hist already loaded as hist,_ — need allp for forward; reload pair
        fwd_changes, forward_meta = plan_morning_d1_d2(
            today_s=today, caps=caps, lm=lm, hist=hist, allp=allp_boot,
            occ_hotel=occ_hotel,
            pace_gap_ratio=(kpi_month.get('pace_gap_ratio')
                            if isinstance(kpi_month, dict) else None),
        )
        forward_meta['morning_slot'] = True
        forward_meta['hour'] = now.hour
        changes = changes + fwd_changes
    else:
        forward_meta = {
            'morning_slot': False,
            'hour': now.hour,
            'note': '非9点窗口或进单模式：不扫 D+1/D+2',
        }

    from hostex_pricing_lib import scoped_locked_price
    lock_skipped = [c for c in changes if scoped_locked_price(c['rt'], c.get('date') or today) is not None]
    changes = [c for c in changes if scoped_locked_price(c['rt'], c.get('date') or today) is None]
    planned.extend({**c, 'skip': 'business_room_price_lock'} for c in lock_skipped)

    if not changes and not args.dry_run:
        snapshot_tiers_into_state(state, caps, avail, occ_hotel)
        save_state(state)

    write_log = []
    failures = []
    changes_pms_verify = None
    changes_channel_side = []
    zhukeyun_sync = None
    if not args.dry_run:
        for chg in changes:
            rt = chg['rt']
            listings = listings_ota_write(lm, rt)  # meituan+ctrip; zhukeyun half-synced after
            ok_all = True
            ds = chg.get('date') or today
            for L in listings:
                resp = write_prices(L['channel_type'], L['listing_id'],
                                    [(ds, ds, chg['P_new'])])
                entry = {
                    'rt': rt, 'listing_id': L['listing_id'],
                    'channel_type': L['channel_type'], 'price': chg['P_new'],
                    'date': ds,
                    'ok': resp.get('error_code') == 200,
                    'request_id': resp.get('request_id'),
                    'error': resp.get('error_msg'),
                }
                write_log.append(entry)
                if not entry['ok']:
                    ok_all = False
                time.sleep(0.15)
            if ok_all:
                # 仅当天改价计入当日次数；D+1/D+2 不占 MAX_CHANGES_PER_RT
                if int(chg.get('dta') or 0) == 0 and (chg.get('date') or today) == today:
                    state['changes'][rt] = state['changes'].get(rt, 0) + 1
            else:
                failures.append({'rt': rt, 'date': chg.get('date') or today})
        snapshot_tiers_into_state(state, caps, avail, occ_hotel)
        save_state(state)
        # Hostex PMS 核对：写接口成功即通过；OTA calendar 仅旁证，不阻塞、不因滞后补写
        targets = [(c['rt'], c.get('date') or today, int(c['P_new'])) for c in changes]
        # 仅对写失败的格子重试写价本身
        for chg in changes:
            rt = chg['rt']
            bad = [x for x in write_log if x.get('rt') == rt and not x.get('ok')]
            if not bad:
                continue
            ds = chg.get('date') or today
            for L in listings_ota_write(lm, rt):
                resp = write_prices(L['channel_type'], L['listing_id'],
                                    [(ds, ds, chg['P_new'])])
                entry = {
                    'rt': rt, 'listing_id': L['listing_id'], 'date': ds,
                    'channel_type': L['channel_type'], 'price': chg['P_new'],
                    'ok': resp.get('error_code') == 200,
                    'request_id': resp.get('request_id'),
                    'error': resp.get('error_msg'),
                    'retry': True,
                }
                write_log.append(entry)
                time.sleep(0.12)
        # ensure write_log rows carry date for PMS verify
        for x in write_log:
            x.setdefault('date', today)
        # 微店 zhukeyun：成功美团写后半价同步
        zk_pairs = [
            (c['rt'], c.get('date') or today, int(c['P_new']))
            for c in changes
            if any(
                x.get('rt') == c['rt']
                and x.get('date', today) == (c.get('date') or today)
                and x.get('channel_type') == 'meituan_hotel' and x.get('ok')
                for x in write_log
            )
        ]
        zhukeyun_sync = sync_zhukeyun_half(zk_pairs, write_log=write_log, lm=lm, verify=True)
        channel_side = []
        try:
            channel_side = optional_channel_side_evidence(
                lm, id2, targets, today, today)
        except Exception as e:
            channel_side = [{'note': f'channel_side_skip:{e}', 'channel_lag_ok': True, 'role': '旁证'}]
        # avail may be flat {rt: rem} for today — adapt to nested for helper
        avail_nested = {rt: {today: avail.get(rt, caps[rt])} for rt in caps}
        pms_verify = verify_write_hostex_pms(
            targets, write_log, avail=avail_nested, caps=caps,
            channel_side=channel_side,
        )
        for chg in changes:
            cell = next((c for c in pms_verify['cells'] if c['rt'] == chg['rt']), None)
            chg['verify'] = [{
                'ok': bool(cell and cell.get('write_ok')),
                'note': 'hostex_pms_write',
                'source': 'hostex_pms',
                'pms_avail_note': (cell or {}).get('pms_avail_note'),
            }]
        # 主结论只看 PMS 写回；清空早期 write 失败标记（已重试）
        failures = [
            f"pms_verify:{m['rt']}/{m['date']}:{m.get('reason')}"
            for m in (pms_verify.get('mismatch') or [])
        ]
        if zhukeyun_sync and not zhukeyun_sync.get('ok'):
            for f in (zhukeyun_sync.get('failures') or []):
                failures.append(f'zhukeyun_half:{f}')
            vm = (zhukeyun_sync.get('verify') or {}).get('mismatch') or []
            for m in vm:
                failures.append(
                    f"zhukeyun_verify:{m.get('rt')}/{m.get('date')}:"
                    f"got={m.get('got')} expect={m.get('expect_zhukeyun')}"
                )
        changes_pms_verify = pms_verify
        changes_channel_side = channel_side
    else:
        # dry-run：报告里带上将写入的档位，但不落盘
        pass

    morning_capture = None
    channel_repair = None
    if not args.dry_run:
        morning_capture, channel_repair = run_morning_capture_and_channel_repair(
            today_s=today, now=now, morning=bool(morning), lm=lm, dry_run=False,
        )
        if channel_repair and not channel_repair.get('ok'):
            for f in (channel_repair.get('failures') or []):
                failures.append(f'channel_repair:{f}')
        if channel_repair:
            changes = list(changes) + list(channel_repair.get('changes') or [])
        if forward_meta is not None and morning_capture is not None:
            forward_meta = {**forward_meta, 'morning_anchor_capture': {
                'ok': morning_capture.get('ok'),
                'captured': morning_capture.get('captured'),
                'skipped_existing': morning_capture.get('skipped_existing'),
                'reason': morning_capture.get('reason'),
                'n_conflicts': morning_capture.get('n_conflicts'),
                'request_id': morning_capture.get('request_id'),
            }}

    # 报告用当前档位快照（即便 dry-run）
    cur_rem_tiers_report = {
        rt: rem_tier(int(avail.get(rt, caps[rt])))
        for rt in caps
    }
    cur_tiers_report = {
        rt: rho_tier((avail.get(rt, caps[rt]) / caps[rt]) if caps[rt] else 1.0)
        for rt in caps
    }

    n_main_or_repair = len(changes)
    report = {
        'ok': len(failures) == 0 and not inv_cross.get('alert'),
        'empty_change': n_main_or_repair == 0,
        'date': today,
        'mode': mode,
        'H': round(H, 2),
        'occ_hotel': round(occ_hotel, 3),
        'avail': avail,
        'avail_meta': avail_meta,
        'inventory_crosscheck': inv_cross,
        'meituan_inventory_debug_only': meituan_inv_debug,
        'kpi_month': kpi_month,
        'rem_tiers': cur_rem_tiers_report,
        'rho_tiers': cur_tiers_report,
        'evaluate_rts': sorted(evaluate_rts),
        'on_order': on_order_info,
        'forward_d1_d2': forward_meta,
        'morning_slot': bool(morning),
        'changes': changes,
        'write_log': write_log,
        'failures': failures,
        'hostex_pms_verify': changes_pms_verify,
        'meituan_mismatch': [],
        'meituan_mismatch_deprecated': (
            '已废止美团读回门闩；核对读 Hostex PMS 写回+物业主日历房态'
        ),
        'channel_side_evidence': changes_channel_side,
        'zhukeyun_sync': zhukeyun_sync,
        'channel_repair': channel_repair,
        'morning_anchor_capture': morning_capture,
        'state_changes': state['changes'],
        'dry_run': args.dry_run,
        'ts': now.strftime('%Y-%m-%d %H:%M:%S Asia/Shanghai'),
    }
    if inv_cross.get('alert'):
        report['alert'] = inv_cross.get('alert_msg')
    # 成功写价且有变更 → 微信优先通知；缺配置则跳过，不拖垮改价
    if changes and not args.dry_run and report['ok']:
        try:
            trigger = '推理写价·进单' if args.on_order else '推理写价·定时'
            report['notify'] = notify_mod.notify_price_changes(report, trigger=trigger)
        except Exception as e:
            report['notify'] = {
                'wechat': {
                    'ok': True, 'channel': 'wechat', 'skipped': True,
                    'reason': f'notify异常: {e}',
                },
                'email_body': notify_mod.format_email_body(report),
                'ts': now.strftime('%Y-%m-%d %H:%M:%S Asia/Shanghai'),
            }
    elif changes and args.dry_run:
        report['notify'] = {
            'wechat': {
                'ok': True, 'channel': 'wechat', 'skipped': True,
                'reason': 'dry-run，跳过微信',
            },
            'email_body': notify_mod.format_email_body(report),
            'ts': now.strftime('%Y-%m-%d %H:%M:%S Asia/Shanghai'),
        }
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({
        'ok': report['ok'], 'mode': mode, 'n_changes': len(changes),
        'n_candidates': len(evaluate_rts), 'failures': failures,
        'dry_run': args.dry_run,
        'morning_slot': report.get('morning_slot'),
        'forward_n': (forward_meta or {}).get('n_planned'),
        'notify': (report.get('notify') or {}).get('wechat'),
    }, ensure_ascii=False))
    return 0 if report['ok'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
