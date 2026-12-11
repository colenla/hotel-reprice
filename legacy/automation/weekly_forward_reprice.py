#!/usr/bin/env python3
"""远期改价：v2 公式 → 推理 overlay → 写美团+携程挂牌；Hostex PMS 写回核对。

核对主源：POST /listings/prices 成功 + GET /availabilities 物业主日历。
不以美团 listings/calendar 读回作通过/失败门闩，不为 OTA 滞后补写。


模式:
  默认/周更: 明天～下周日，全量写 P_reason（v2=P规则 → 推理）；**拒绝 dta<1（不写当天）**
  --hourly: 明天起约 14 天（D+3+ 低频主路径之一）；无订单且价差>10 才写；**不写 D+0**
  D+3～7 促远量: P_rule 上叠负向（见 far_lead_promo）；触发格 trigger_source=促远量；
    小时扫不以 rem==cap 挡掉促远量；可用 --dry-run 自检

用法:
  python3 legacy/automation/weekly_forward_reprice.py
  python3 .../weekly_forward_reprice.py --dry-run
  python3 .../weekly_forward_reprice.py --hourly
  python3 .../weekly_forward_reprice.py --hourly --dry-run --as-of 2026-11-05

报告: last_weekly_report.json（周更）或 last_hourly_forward_report.json（小时扫）
"""
from __future__ import annotations
import argparse, json, sys, time
from datetime import datetime, timedelta, date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from hostex_pricing_lib import (
    DATA, load_listing_map, load_room_caps, prop_to_rt, round10,
    fetch_calendar, write_prices, curl_json, load_price_hist,
    compute_forward_price, group_ranges, CN_DOW,
    fetch_property_avail_range,
    verify_write_hostex_pms, optional_channel_side_evidence,
    listings_ota_write, sync_zhukeyun_half,
)
import notify as notify_mod
import reasoning_overlay as ro
import far_lead_promo as flp
import forward_anchor_ledger as anchors
import channel_compensate as chcomp

REPORT_WEEKLY = Path(__file__).resolve().parent / 'last_weekly_report.json'
REPORT_HOURLY = Path(__file__).resolve().parent / 'last_hourly_forward_report.json'
PRICE_DIFF_MIN = 10  # 挂牌与 v2 差超过才写


def week_range(today: date) -> tuple[date, date]:
    """明天 ～ 下周日（含）。若今天周日，则明天=周一到再下周日。"""
    start = today + timedelta(days=1)
    # upcoming Sunday: weekday() Mon=0 .. Sun=6; next Sunday from start
    # "下周日" = the Sunday of the next calendar week relative to today,
    # i.e. Sunday on or after (today + 7 - today.weekday()%7) ...
    # Spec: 明天～下周日. If today is Thu(3), tomorrow Fri, 下周日 = next Sun = today+3? 
    # 自然周: 下周日 = end of next week Sunday.
    # Common hotel ops: from tomorrow through the coming Sunday; if tomorrow is already
    # past this week's Sunday interpretation — use: end = start + (6 - start.weekday()) 
    # if start.weekday()!=6 else start, but extend to *next* Sunday when start is Mon-Sat
    # of current week... 
    # Clearer: 下周日 = the Sunday that ends the upcoming full week window.
    # If today Mon-Sat: 下周日 = this week's Sunday if tomorrow<=that Sunday, else next.
    # Simplest matching brief: end = today + (13 - today.weekday())  # next week's Sunday
    # Mon(0)->+13=Sun, Thu(3)->+10=Sun next week? Thu+10=Sun of next week. 
    # "明天～下周日": from tomorrow to next Sunday (the soonest Sunday that is >= tomorrow+something).
    # Chinese hotel: usually 本周剩余+下周到周日. Use: next Sunday after today (if today Sun, +7).
    days_to_sun = (6 - today.weekday()) % 7
    this_sun = today + timedelta(days=days_to_sun if days_to_sun else 7)
    # 下周日 = Sunday after this_sun if we want "next", else this_sun if tomorrow<=this_sun
    if start <= this_sun:
        # include through this Sunday; but "下周日" often means next week's Sunday
        end = this_sun + timedelta(days=7)  # 下周日
    else:
        end = this_sun + timedelta(days=7)
    return start, end


def fetch_avail(start: str, end: str) -> dict[str, dict[str, int]]:
    """主日历余房（含现场单）；失败抛错，禁止静默当全空。"""
    avail, meta = fetch_property_avail_range(start, end)
    if not meta.get('ok') or not avail:
        raise RuntimeError(f"property_availabilities failed: {meta}")
    return avail


def hourly_window(today: date) -> tuple[date, date]:
    """明天起共 14 天（含）。"""
    start = today + timedelta(days=1)
    end = today + timedelta(days=14)
    return start, end


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--as-of', help='覆盖今天 YYYY-MM-DD')
    ap.add_argument('--hourly', action='store_true',
                    help='小时扫描：只改无订单日期且价差>10 的格子')
    args = ap.parse_args()
    now = datetime.now()
    today = datetime.strptime(args.as_of, '%Y-%m-%d').date() if args.as_of else now.date()
    mode = 'hourly' if args.hourly else 'weekly'
    if args.hourly:
        start, end = hourly_window(today)
        report_path = REPORT_HOURLY
    else:
        start, end = week_range(today)
        report_path = REPORT_WEEKLY
    start_s, end_s = start.strftime('%Y-%m-%d'), end.strftime('%Y-%m-%d')

    # 顺手确认进单回调监管仍在（失败不影响本轮算价；不改价）
    try:
        from hostex_webhook_supervisor import ensure_async
        ensure_async()
    except Exception:
        pass

    caps = load_room_caps()
    lm = load_listing_map()
    hist, allp = load_price_hist()
    try:
        avail = fetch_avail(start_s, end_s)
    except Exception as e:
        report = {
            'ok': False, 'mode': mode, 'error': str(e),
            'as_of': today.strftime('%Y-%m-%d'), 'range': [start_s, end_s],
            'changes': [], 'dry_run': args.dry_run,
            'ts': now.strftime('%Y-%m-%d %H:%M:%S Asia/Shanghai'),
        }
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps({'ok': False, 'mode': mode, 'error': str(e)}, ensure_ascii=False))
        return 1

    suggest = None
    bt = DATA / 'backtest_single_rooms.json'
    if bt.exists():
        try:
            suggest = json.loads(bt.read_text())['conclusion']['suggest_table']
        except Exception:
            suggest = None

    # 美团挂牌价（只作价差对比，不用其 inventory）
    mt_listings = [x for x in lm if x['channel_type'] == 'meituan_hotel']
    cal = fetch_calendar(mt_listings, start_s, end_s)
    id2 = {x['listing_id']: x for x in lm}
    live_price: dict[tuple[str, str], float] = {}  # (rt, date) -> price
    if cal.get('error_code') == 200:
        for L in cal.get('data', {}).get('listings') or []:
            meta = id2.get(L['listing_id'])
            if not meta:
                continue
            rt = meta['room_type']
            for day in L.get('calendar') or []:
                ds = day.get('date')
                p = day.get('price')
                if ds is None or p is None:
                    continue
                key = (rt, ds)
                # 同房型多 listing 取首次；或保留一致价
                if key not in live_price:
                    live_price[key] = p

    plan = []
    by_date: dict[str, dict] = {}  # ds -> rt -> P_reason (写入目标)
    by_date_meta: dict[str, dict] = {}  # ds -> rt -> overlay meta
    # hourly: only cells to write; weekly: full by_date
    cells_to_write: list[tuple[str, str, int]] = []  # rt, date, P_reason
    cell_trigger_source: dict[tuple[str, str], str] = {}  # (rt,ds) -> 促远量|小时扫|周更
    empty_dates_checked = 0
    skipped_has_orders = 0
    skipped_within_tol = 0
    skipped_promo_protect = 0

    rev_rows = ro.load_revenue_rows()
    kpi = ro.month_kpi(today.strftime('%Y-%m-%d'), rev_rows)
    pace = kpi.get('pace_gap_ratio')
    today_s = today.strftime('%Y-%m-%d')

    # ---- 1) 算 P_rule → overlay → P_reason（全窗口；尚未筛写候选）----
    # D+1/D+2 必须用前一日 9 点锚限幅；缺锚不下发近端需求改价（不绕过 same_day 保护）
    skipped_missing_anchor = 0
    d = start
    while d <= end:
        ds = d.strftime('%Y-%m-%d')
        by_date[ds] = {}
        by_date_meta[ds] = {}
        for rt in caps:
            rem = avail[rt].get(ds, caps[rt])
            rho = rem / caps[rt] if caps[rt] else 1.0
            row = compute_forward_price(rt, ds, today, rho, hist, allp, suggest)
            P_rule = row.get('P')
            if P_rule is None:
                plan.append(row)
                by_date[ds][rt] = None
                continue
            dta = row.get('dta')
            P_anchor = None
            if dta is not None and int(dta) in (1, 2):
                P_anchor = anchors.lookup_anchor_price(rt, ds)
                if P_anchor is None:
                    skipped_missing_anchor += 1
                    skip_row = anchors.missing_anchor_skip(rt, ds, dta)
                    plan.append({**row, **skip_row, 'P': None})
                    by_date[ds][rt] = None
                    by_date_meta[ds][rt] = {
                        'P_rule': int(P_rule), 'live': live_price.get((rt, ds)),
                        'rem': rem, 'rho': round(rho, 3), 'dta': dta,
                        'skip': 'missing_yesterday_9am_anchor',
                        'trigger_source': '小时扫' if args.hourly else '周更',
                    }
                    continue
            ov = ro.overlay_for_forward_cell(
                P_rule=int(P_rule), rt=rt, ds=ds, today=today_s, rho=rho,
                dta=dta, hist=hist, allp=allp, rev_rows=rev_rows,
                pace_gap_ratio=pace, layer='week',
                P_anchor=P_anchor,
            )
            P = int(ov['P_reason'])
            row = {**row, 'P_rule': int(P_rule), 'P_reason': P,
                   'delta_pct': ov.get('delta_pct'), 'clipped': ov.get('clipped'),
                   'reason_short': ov.get('reason_short'), 'P': P,
                   'P_anchor': P_anchor, 'bounds_ref': ov.get('bounds_ref')}
            plan.append(row)
            by_date[ds][rt] = P
            by_date_meta[ds][rt] = {
                'P_rule': int(P_rule), 'P_reason': P, 'live': live_price.get((rt, ds)),
                'delta': ov.get('delta'), 'clipped': ov.get('clipped'),
                'rem': rem, 'rho': round(rho, 3), 'dta': dta,
                'reason_short': ov.get('reason_short'),
                'P_anchor': P_anchor, 'bounds_ref': ov.get('bounds_ref'),
                'trigger_source': '小时扫' if args.hourly else '周更',
            }
        d += timedelta(days=1)

    # ---- 2) D+3～7 促远量：在 overlay 之后、写候选之前覆盖触发格 ----
    # 非触发格保持现有 P_reason；促远量按 ρ/Occ 触发，不用 rem==cap 挡掉。
    far_promo_report = flp.apply_far_promo(
        caps=caps, avail=avail, by_date_meta=by_date_meta,
        live_price=live_price, today=today_s, now=now,
        dry_run=args.dry_run,
    )
    for ds, rt_map in by_date_meta.items():
        for rt, meta in (rt_map or {}).items():
            if meta and meta.get('far_promo_override') and meta.get('P_reason') is not None:
                by_date[ds][rt] = int(meta['P_reason'])
                # 同步 plan 行
                for row in plan:
                    if row.get('date') == ds and row.get('rt') == rt:
                        row['P'] = int(meta['P_reason'])
                        row['P_reason'] = int(meta['P_reason'])
                        row['P_promo'] = meta.get('P_promo')
                        row['trigger_source'] = '促远量'
                        row['reason_short'] = meta.get('reason_short')
                        break

    from hostex_pricing_lib import scoped_locked_price
    for locked_ds in by_date:
        for locked_rt in by_date[locked_ds]:
            if scoped_locked_price(locked_rt, locked_ds) is not None:
                by_date[locked_ds][locked_rt] = None
    far_promo_report['triggers'] = [ev for ev in (far_promo_report.get('triggers') or [])
        if scoped_locked_price(ev['rt'], ev['date']) is None]

    # ---- 3) 筛 cells_to_write（促远量单独入口；普通小时扫仍要求满库存）----
    far_keys = set()
    for ev in far_promo_report.get('triggers') or []:
        if not ev.get('write'):
            continue
        rt, ds, P = ev['rt'], ev['date'], int(ev['P_promo'])
        dta = ev.get('dta')
        if dta is not None and int(dta) < 1:
            continue  # 总则：永不写 D+0
        cells_to_write.append((rt, ds, P))
        cell_trigger_source[(rt, ds)] = '促远量'
        far_keys.add((rt, ds))

    d = start
    while d <= end:
        ds = d.strftime('%Y-%m-%d')
        for rt in caps:
            if (rt, ds) in far_keys:
                continue  # 已由促远量入口纳入
            meta = (by_date_meta.get(ds) or {}).get(rt) or {}
            P = by_date.get(ds, {}).get(rt)
            if P is None:
                continue
            dta = meta.get('dta')
            if dta is None:
                try:
                    dta = (datetime.strptime(ds, '%Y-%m-%d').date() - today).days
                except Exception:
                    dta = None
            if dta is not None and int(dta) < 1:
                continue  # 总则：禁止周更/小时扫改 D+0
            rem = meta.get('rem', avail[rt].get(ds, caps[rt]))
            live = live_price.get((rt, ds))
            if args.hourly:
                # 普通小时扫：无订单（可售==满库存）且价差>10
                if rem < caps[rt]:
                    skipped_has_orders += 1
                    continue
                empty_dates_checked += 1
                if live is not None and abs(live - P) <= PRICE_DIFF_MIN:
                    skipped_within_tol += 1
                    continue
            guard = flp.should_block_regular_write(
                rt=rt, ds=ds, live=live, p_target=int(P),
                rem=rem, cap=caps.get(rt),
                state=far_promo_report.get('state') or flp.load_state(),
                now=now,
            )
            if guard.get('block'):
                skipped_promo_protect += 1
                meta['promo_protect'] = {
                    'block': True,
                    'reason': guard.get('reason'),
                }
                continue
            if args.hourly:
                cells_to_write.append((rt, ds, int(P)))
                cell_trigger_source[(rt, ds)] = '小时扫'
            else:
                cells_to_write.append((rt, ds, int(P)))
                cell_trigger_source[(rt, ds)] = (
                    '促远量' if meta.get('trigger_source') == '促远量' else '周更'
                )
        d += timedelta(days=1)

    write_log = []
    failures = []
    meituan_mismatch = []  # deprecated; always empty gate
    channel_side = []
    pms_verify = None
    changed_pairs = []  # for notify summary
    zhukeyun_sync = None

    if args.hourly:
        # 按 listing × 单日写，仅 deltas
        if not args.dry_run and cells_to_write:
            # group by rt -> list of (date,price)
            by_rt: dict[str, list] = {}
            for rt, ds, P in cells_to_write:
                by_rt.setdefault(rt, []).append((ds, P))
            for rt, pairs in by_rt.items():
                listings = listings_ota_write(lm, rt)  # meituan+ctrip; zhukeyun half later
                ranges = group_ranges(pairs)
                for listing in listings:
                    resp = write_prices(listing['channel_type'], listing['listing_id'], ranges)
                    ok = resp.get('error_code') == 200
                    # expand per-day write_log for PMS cell verify
                    for ds, P in pairs:
                        entry = {
                            'rt': rt, 'date': ds, 'price': P,
                            'listing_id': listing['listing_id'],
                            'channel_type': listing['channel_type'], 'ok': ok,
                            'ranges': len(ranges), 'n_days': len(pairs),
                            'request_id': resp.get('request_id'),
                            'error': resp.get('error_msg'),
                        }
                        write_log.append(entry)
                    if not ok:
                        failures.append(f"{rt}/{listing['listing_id']}")
                    time.sleep(0.15)
                for ds, P in pairs:
                    live = live_price.get((rt, ds))
                    meta = (by_date_meta.get(ds) or {}).get(rt) or {}
                    src_tag = cell_trigger_source.get((rt, ds), '小时扫')
                    action = '小时扫·促远量' if src_tag == '促远量' else '小时扫·推理'
                    changed_pairs.append({
                        'rt': rt, 'date': ds, 'P_new': P, 'P_live': live,
                        'P_cur': live, 'P_rule': meta.get('P_rule'),
                        'P_reason': P, 'clipped': meta.get('clipped'),
                        'delta_pct': meta.get('delta_pct'),
                        'reason_short': meta.get('reason_short'),
                        'action': action,
                        'trigger_source': src_tag,
                    })
            # 写失败才重试写价本身；不为美团读回对齐补写
            bad_rts = {x['rt'] for x in write_log if not x.get('ok')}
            if bad_rts:
                for rt in sorted(bad_rts):
                    pairs = by_rt[rt]
                    ranges = group_ranges(pairs)
                    for listing in listings_ota_write(lm, rt):
                        resp = write_prices(listing['channel_type'], listing['listing_id'], ranges)
                        ok = resp.get('error_code') == 200
                        for ds, P in pairs:
                            write_log.append({
                                'rt': rt, 'date': ds, 'price': P,
                                'listing_id': listing['listing_id'],
                                'channel_type': listing['channel_type'], 'ok': ok,
                                'retry': True,
                                'request_id': resp.get('request_id'),
                                'error': resp.get('error_msg'),
                            })
                        time.sleep(0.12)
            # 微店半价同步（仅成功美团格）
            zhukeyun_sync = sync_zhukeyun_half(
                cells_to_write, write_log=write_log, lm=lm, verify=True)
            try:
                channel_side = optional_channel_side_evidence(
                    lm, id2, cells_to_write, start_s, end_s)
            except Exception as e:
                channel_side = [{'note': f'channel_side_skip:{e}', 'channel_lag_ok': True, 'role': '旁证'}]
            pms_verify = verify_write_hostex_pms(
                cells_to_write, write_log, avail=avail, caps=caps,
                channel_side=channel_side,
            )
            # clear write-level failures that PMS recheck says ok; keep real write fails
            failures = [
                f"pms_verify:{m['rt']}/{m['date']}:{m.get('reason')}"
                for m in (pms_verify.get('mismatch') or [])
            ]
            if zhukeyun_sync and not zhukeyun_sync.get('ok'):
                for f in (zhukeyun_sync.get('failures') or []):
                    failures.append(f'zhukeyun_half:{f}')
                for m in (zhukeyun_sync.get('verify') or {}).get('mismatch') or []:
                    failures.append(
                        f"zhukeyun_verify:{m.get('rt')}/{m.get('date')}:"
                        f"got={m.get('got')} expect={m.get('expect_zhukeyun')}"
                    )
            for cp in changed_pairs:
                cell = next(
                    (c for c in pms_verify['cells']
                     if c['rt'] == cp['rt'] and c['date'] == cp['date']), None)
                cp['verify'] = [{
                    'ok': bool(cell and cell.get('write_ok')),
                    'note': 'hostex_pms_write',
                    'source': 'hostex_pms',
                }]
        elif args.dry_run:
            for rt, ds, P in cells_to_write:
                meta = (by_date_meta.get(ds) or {}).get(rt) or {}
                live = live_price.get((rt, ds))
                src_tag = cell_trigger_source.get((rt, ds), '小时扫')
                action = '小时扫·促远量' if src_tag == '促远量' else '小时扫·推理'
                changed_pairs.append({
                    'rt': rt, 'date': ds, 'P_new': P, 'P_live': live,
                    'P_cur': live, 'P_rule': meta.get('P_rule'), 'P_reason': P,
                    'clipped': meta.get('clipped'),
                    'delta_pct': meta.get('delta_pct'),
                    'reason_short': meta.get('reason_short'),
                    'action': action, 'trigger_source': src_tag,
                })
    else:
        # weekly full write (原逻辑)
        if not args.dry_run:
            for listing in listings_ota_write(lm):  # meituan+ctrip only
                rt = listing['room_type']
                pairs = [(ds, by_date[ds][rt]) for ds in sorted(by_date)
                         if by_date[ds][rt] is not None]
                ranges = group_ranges(pairs)
                resp = write_prices(listing['channel_type'], listing['listing_id'], ranges)
                ok = resp.get('error_code') == 200
                entry = {'rt': rt, 'listing_id': listing['listing_id'],
                         'channel_type': listing['channel_type'], 'ok': ok,
                         'ranges': len(ranges), 'request_id': resp.get('request_id'),
                         'error': resp.get('error_msg')}
                if not ok:
                    for attempt in (1, 2):
                        all_ok = True
                        for a, b, p in ranges:
                            r2 = write_prices(listing['channel_type'], listing['listing_id'],
                                              [(a, b, p)])
                            if r2.get('error_code') != 200:
                                all_ok = False
                            time.sleep(0.12)
                        if all_ok:
                            entry['ok'] = True
                            entry['retried'] = attempt
                            break
                    if not entry['ok']:
                        failures.append(f"{rt}/{listing['listing_id']}")
                write_log.append(entry)
                time.sleep(0.15)

            # Hostex PMS 核对：写接口成功即主结论通过；OTA 仅旁证，禁止因滞后补写
            week_targets = []
            for ds in sorted(by_date):
                for rt in caps:
                    P = by_date[ds].get(rt)
                    if P is not None:
                        week_targets.append((rt, ds, int(P)))
            # expand write_log with dates for cell-level PMS verify
            expanded = []
            for entry in write_log:
                rt = entry['rt']
                for ds in sorted(by_date):
                    P = by_date[ds].get(rt)
                    if P is None:
                        continue
                    expanded.append({
                        **entry, 'date': ds, 'price': int(P),
                    })
            write_log = expanded or write_log
            zhukeyun_sync = sync_zhukeyun_half(
                week_targets, write_log=write_log, lm=lm, verify=True)
            try:
                channel_side = optional_channel_side_evidence(
                    lm, id2, week_targets, start_s, end_s)
            except Exception as e:
                channel_side = [{'note': f'channel_side_skip:{e}', 'channel_lag_ok': True, 'role': '旁证'}]
            pms_verify = verify_write_hostex_pms(
                week_targets, write_log, avail=avail, caps=caps,
                channel_side=channel_side,
            )
            failures = [
                f"pms_verify:{m['rt']}/{m['date']}:{m.get('reason')}"
                for m in (pms_verify.get('mismatch') or [])
            ]
            if zhukeyun_sync and not zhukeyun_sync.get('ok'):
                for f in (zhukeyun_sync.get('failures') or []):
                    failures.append(f'zhukeyun_half:{f}')
                for m in (zhukeyun_sync.get('verify') or {}).get('mismatch') or []:
                    failures.append(
                        f"zhukeyun_verify:{m.get('rt')}/{m.get('date')}:"
                        f"got={m.get('got')} expect={m.get('expect_zhukeyun')}"
                    )
            meituan_mismatch = []  # deprecated gate
            for rt in caps:
                prices = [by_date[ds][rt] for ds in sorted(by_date)
                          if by_date[ds].get(rt) is not None]
                if not prices:
                    continue
                rules = [by_date_meta[ds][rt]['P_rule'] for ds in sorted(by_date)
                         if (by_date_meta.get(ds) or {}).get(rt)]
                p_new = prices[0] if len(set(prices)) == 1 else f'{min(prices)}~{max(prices)}'
                p_rule = rules[0] if rules and len(set(rules)) == 1 else (
                    f'{min(rules)}~{max(rules)}' if rules else None)
                changed_pairs.append({
                    'rt': rt, 'action': '周更·推理', 'P_new': p_new,
                    'P_reason': p_new, 'P_rule': p_rule,
                    'n_days': len(prices), 'range': [start_s, end_s],
                    'trigger_source': '周更',
                })
        else:
            for rt in caps:
                prices = [by_date[ds][rt] for ds in sorted(by_date)
                          if by_date[ds].get(rt) is not None]
                if not prices:
                    continue
                rules = [by_date_meta[ds][rt]['P_rule'] for ds in sorted(by_date)
                         if (by_date_meta.get(ds) or {}).get(rt)]
                p_new = prices[0] if len(set(prices)) == 1 else f'{min(prices)}~{max(prices)}'
                p_rule = rules[0] if rules and len(set(rules)) == 1 else (
                    f'{min(rules)}~{max(rules)}' if rules else None)
                changed_pairs.append({
                    'rt': rt, 'action': '周更·推理', 'P_new': p_new,
                    'P_reason': p_new, 'P_rule': p_rule,
                    'n_days': len(prices), 'range': [start_s, end_s],
                    'trigger_source': '周更',
                })

    changes = changed_pairs
    channel_repair = None
    if not args.dry_run:
        channel_repair = chcomp.repair_channels_in_range(start_s, end_s, lm=lm, dry_run=False)
        if channel_repair and not channel_repair.get('ok'):
            for f in (channel_repair.get('failures') or []):
                failures.append(f'channel_repair:{f}')
        if channel_repair and (channel_repair.get('changes') or []):
            changes = list(changes) + list(channel_repair['changes'])
    n_repair = len((channel_repair or {}).get('changes') or [])
    empty_change = args.hourly and len(cells_to_write) == 0 and n_repair == 0

    # 周更报告：促远量触发格单独列出，便于与普通推理写区分
    far_changes = []
    for ev in far_promo_report.get('triggers') or []:
        far_changes.append({
            'rt': ev['rt'], 'date': ev['date'], 'P_new': ev.get('P_promo'),
            'P_live': ev.get('live'), 'P_rule': ev.get('P_rule'),
            'P_reason': ev.get('P_promo'),
            'delta_pct': ev.get('delta_pct_vs_live'),
            'reason_short': ev.get('reason'),
            'action': ('小时扫' if args.hourly else '周更') + '·促远量',
            'trigger_source': '促远量',
        })
    if not args.hourly and far_changes:
        # 周更摘要仍保留；附加促远量逐格
        changes = list(changes) + far_changes

    report = {
        'ok': len(failures) == 0,
        'mode': mode,
        'empty_change': empty_change,
        'as_of': today.strftime('%Y-%m-%d'),
        'range': [start_s, end_s],
        'n_plan': len(plan),
        'n_cells_to_write': len(cells_to_write),
        'hourly_stats': {
            'empty_dates_checked': empty_dates_checked,
            'skipped_has_orders': skipped_has_orders,
            'skipped_within_tol': skipped_within_tol,
            'skipped_promo_protect': skipped_promo_protect,
        } if args.hourly else None,
        'skipped_promo_protect': skipped_promo_protect,
        'skipped_missing_anchor': skipped_missing_anchor,
        'channel_repair': channel_repair,
        'by_date': by_date if not args.hourly else None,
        'by_date_meta': by_date_meta,
        'reasoning_overlay': True,
        'far_lead_promo': {
            'summary': far_promo_report.get('summary'),
            'triggers': far_promo_report.get('triggers'),
            'skips': far_promo_report.get('skips'),
            'n_trigger': (far_promo_report.get('summary') or {}).get('n_trigger'),
        },
        'delta_bounds_pct': {'min': ro.DELTA_MIN_PCT, 'max_up': ro.DELTA_MAX_UP_PCT, 'max_down': ro.DELTA_MAX_DOWN_PCT},
        'cells': [
            {
                'rt': rt, 'date': ds, 'P': P, 'live': live_price.get((rt, ds)),
                'trigger_source': cell_trigger_source.get((rt, ds)),
            }
            for rt, ds, P in cells_to_write
        ] if args.hourly else None,
        'changes': changes,
        'write_log': write_log,
        'failures': failures,
        'hostex_pms_verify': pms_verify,
        'meituan_mismatch': [],
        'meituan_mismatch_deprecated': (
            '已废止美团读回门闩与因滞后补写；核对读 Hostex PMS 写回+物业主日历房态'
        ),
        'channel_side_evidence': channel_side,
        'zhukeyun_sync': zhukeyun_sync,
        'dry_run': args.dry_run,
        'ts': now.strftime('%Y-%m-%d %H:%M:%S Asia/Shanghai'),
    }
    report['plan_sample'] = plan[:5]
    trigger = '推理写价·小时扫' if args.hourly else '推理写价·周更'
    if changes and not args.dry_run and report['ok'] and not empty_change:
        try:
            report['notify'] = notify_mod.notify_price_changes(report, trigger=trigger)
        except Exception as e:
            report['notify'] = {
                'wechat': {
                    'ok': True, 'channel': 'wechat', 'skipped': True,
                    'reason': f'notify异常: {e}',
                },
                'email_body': notify_mod.format_email_body(report, trigger=trigger),
                'ts': now.strftime('%Y-%m-%d %H:%M:%S Asia/Shanghai'),
            }
    elif changes and args.dry_run:
        report['notify'] = {
            'wechat': {
                'ok': True, 'channel': 'wechat', 'skipped': True,
                'reason': 'dry-run，跳过微信',
            },
            'email_body': notify_mod.format_email_body(report, trigger=trigger),
            'ts': now.strftime('%Y-%m-%d %H:%M:%S Asia/Shanghai'),
        }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    if not args.hourly:
        out = {'meta': {'source': 'weekly_forward_reprice', 'as_of': str(today),
                        'range': [start_s, end_s]}, 'plan': plan, 'by_date': by_date}
        (DATA / f"week_prices_auto_{start_s.replace('-','')}_{end_s.replace('-','')}.json").write_text(
            json.dumps(out, ensure_ascii=False, indent=2))
    print(json.dumps({
        'ok': report['ok'], 'mode': mode, 'range': [start_s, end_s],
        'empty_change': empty_change,
        'n_cells_to_write': len(cells_to_write),
        'far_promo_n_trigger': (report.get('far_lead_promo') or {}).get('n_trigger'),
        'far_promo_max_drop_pct': ((report.get('far_lead_promo') or {}).get('summary') or {}).get('max_drop_pct'),
        'failures': failures,
        'hourly_stats': report.get('hourly_stats'),
        'notify': (report.get('notify') or {}).get('wechat'),
        'dry_run': args.dry_run,
    }, ensure_ascii=False))
    return 0 if report['ok'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
