#!/usr/bin/env python3
"""Hostex pricing helpers — stdlib only."""
from __future__ import annotations
import json, subprocess, time, statistics, csv
from datetime import datetime, timedelta, date
from collections import defaultdict
from pathlib import Path
from typing import Any

DATA = Path('/workspace/hostex-data')
OVERRIDES_PATH = DATA / 'automation' / 'base_price_overrides.json'


def load_base_overrides() -> dict:
    """每月1日审阅产出的基价锚覆盖：{room_type: {"base_mult": 1.05, "note": "..."}} 或 {"YYYY-MM": {...}}。"""
    if not OVERRIDES_PATH.exists():
        return {}
    try:
        return json.loads(OVERRIDES_PATH.read_text())
    except Exception:
        return {}


def effective_base_mult(rt: str, as_of: str | None = None) -> float:
    ov = load_base_overrides()
    if not ov:
        return 1.0
    # month key preferred
    if as_of and as_of[:7] in ov and isinstance(ov[as_of[:7]], dict):
        cell = ov[as_of[:7]].get(rt) or ov[as_of[:7]].get('_all')
        if isinstance(cell, dict) and cell.get('base_mult'):
            return float(cell['base_mult'])
        if isinstance(cell, (int, float)):
            return float(cell)
    cell = ov.get(rt) or ov.get('_all')
    if isinstance(cell, dict) and cell.get('base_mult'):
        return float(cell['base_mult'])
    if isinstance(cell, (int, float)):
        return float(cell)
    return 1.0

TOKEN_PATH = Path('config/secrets/hostex-access-token')
API = 'https://api.hostex.io/v3'
CN_DOW = {0:'一',1:'二',2:'三',3:'四',4:'五',5:'六',6:'日'}

def load_token() -> str:
    return TOKEN_PATH.read_text().strip()

def curl_json(method: str, path: str, body: dict | None = None, timeout: int = 90) -> dict:
    token = load_token()
    cmd = ['curl','-sS','--http1.1','-X', method, f'{API}{path}',
           '-H', f'Hostex-Access-Token: {token}',
           '-H', 'Content-Type: application/json']
    if body is not None:
        tmp = Path('/tmp/hostex_api_body.json')
        tmp.write_text(json.dumps(body, ensure_ascii=False))
        cmd += ['-d', f'@{tmp}']
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    try:
        return json.loads(r.stdout)
    except Exception as e:
        return {'error_code': -1, 'error_msg': f'parse:{e} stdout:{r.stdout[:300]} stderr:{r.stderr[:200]}'}

def load_listing_map() -> list[dict]:
    return json.loads((DATA/'listing_map.json').read_text())

def load_room_caps() -> dict[str, int]:
    rt = json.loads((DATA/'room_types.json').read_text())['data']['room_types']
    return {x['title']: len(x['properties']) for x in rt}

def prop_to_rt() -> dict[int, str]:
    rt = json.loads((DATA/'room_types.json').read_text())['data']['room_types']
    return {p['id']: x['title'] for x in rt for p in x['properties']}

def round10(x: float) -> int:
    return int(10 * round(x / 10.0))

def group_ranges(pairs: list[tuple[str,int]]) -> list[tuple[str,str,int]]:
    if not pairs: return []
    pairs = sorted(pairs)
    out=[]; sd,sp = pairs[0]; ed=sd
    for d,p in pairs[1:]:
        prev=datetime.strptime(ed,'%Y-%m-%d'); cur=datetime.strptime(d,'%Y-%m-%d')
        if p==sp and (cur-prev).days==1:
            ed=d
        else:
            out.append((sd,ed,sp)); sd,ed,sp=d,d,p
    out.append((sd,ed,sp)); return out

SCOPED_LOCK_PATH = DATA / 'automation' / 'business_room_price_lock.json'


def scoped_locked_price(rt: str, ds: str, channel_type: str = 'meituan_hotel') -> int | None:
    """User-approved exact scoped room/day lock. Read per call; no price laddering."""
    if not SCOPED_LOCK_PATH.exists():
        return None
    lock = json.loads(SCOPED_LOCK_PATH.read_text())
    if not lock.get('enabled') or datetime.now().strftime('%Y-%m-%d') > lock['expires_after_date']:
        return None
    if rt not in lock.get('scope_room_types', ('商务大床', '商务双床')) or not lock.get('check_in_start', '2026-11-09') <= ds <= lock['expires_after_date']:
        return None
    value = (lock.get('prices') or {}).get(rt, {}).get(ds)
    if value is None:
        return None
    return int(value) if channel_type in (ZK_CHANNEL, TT_CHANNEL) else int(value) * 2


def scoped_guard_ranges(channel_type: str, listing_id: str, ranges: list[tuple[str,str,int]]) -> tuple[list, list]:
    """Drop conflicting locked dates, retain every unrelated date/type unchanged."""
    meta = next((x for x in load_listing_map() if x['listing_id'] == listing_id
                 and x['channel_type'] == channel_type), None)
    if not meta:
        return ranges, []
    kept, blocked = [], []
    for start, end, price in ranges:
        d, last = date.fromisoformat(start), date.fromisoformat(end)
        while d <= last:
            ds = d.isoformat()
            fixed = scoped_locked_price(meta['room_type'], ds, channel_type)
            if fixed is not None and int(price) != fixed:
                blocked.append({'rt': meta['room_type'], 'date': ds,
                                'requested': int(price), 'locked': fixed})
            else:
                kept.append((ds, int(price)))
            d += timedelta(days=1)
    return group_ranges(kept), blocked


def write_prices(channel_type: str, listing_id: str, ranges: list[tuple[str,str,int]]) -> dict:
    allowed, blocked = scoped_guard_ranges(channel_type, listing_id, ranges)
    if not allowed:
        return {'error_code': 200, 'error_msg': 'scoped_price_lock_no_write',
                'scoped_lock_blocked': blocked, 'no_api_write': True}
    result = curl_json('POST', '/listings/prices', {
        'channel_type': channel_type,
        'listing_id': listing_id,
        'prices': [{'start_date':a,'end_date':b,'price':int(p)} for a,b,p in allowed]
    })
    if blocked:
        result['scoped_lock_blocked'] = blocked
    return result

def fetch_calendar(listings: list[dict], start: str, end: str) -> dict:
    return curl_json('POST', '/listings/calendar', {
        'listings': [{'listing_id':x['listing_id'],'channel_type':x['channel_type']} for x in listings],
        'start_date': start, 'end_date': end
    })


# --- 微店 zhukeyun：美团挂牌 ×0.5（无平台折扣）---
OTA_PRICE_CHANNELS = frozenset({'meituan_hotel', 'ctrip'})
ZK_CHANNEL = 'zhukeyun'
ZK_HALF_FACTOR = 0.5
TT_CHANNEL = 'tiktok'
# 抖音官方直连写价闸门：默认关闭。enabled 必须是 JSON 布尔 true 才会写 tiktok 价。
# 不把 tiktok 写入 listing_map.json，以免被未过滤的遍历误用美团价。
TT_SYNC_CONFIG_PATH = DATA / 'automation' / 'tiktok_price_sync.json'


def half_of_meituan(price: int | float) -> int:
    """微店价 = round(美团挂牌 × 0.5)。"""
    return int(round(float(price) * ZK_HALF_FACTOR))


def listings_ota_write(lm: list[dict], rt: str | None = None) -> list[dict]:
    """美团+携程 listing（写规则价/推理价）；不含 zhukeyun。"""
    out = [x for x in lm if x.get('channel_type') in OTA_PRICE_CHANNELS]
    if rt is not None:
        out = [x for x in out if x.get('room_type') == rt]
    return out


def listing_zhukeyun(lm: list[dict], rt: str) -> dict | None:
    for x in lm:
        if x.get('room_type') == rt and x.get('channel_type') == ZK_CHANNEL:
            return x
    return None


def load_tiktok_sync_config(path: Path | None = None) -> dict:
    """读取抖音同价同步闸门。缺文件或 enabled 不是 true 都视为关闭。"""
    cfg_path = path or TT_SYNC_CONFIG_PATH
    if not cfg_path.exists():
        return {'enabled': False, 'listings': [], 'reason': 'missing_config'}
    try:
        cfg = json.loads(cfg_path.read_text())
    except Exception as e:
        return {'enabled': False, 'listings': [], 'reason': f'invalid_json:{e}'}
    if not isinstance(cfg, dict):
        return {'enabled': False, 'listings': [], 'reason': 'config_not_object'}
    listings = cfg.get('listings') if isinstance(cfg.get('listings'), list) else []
    return {**cfg, 'enabled': cfg.get('enabled') is True, 'listings': listings}


def tiktok_sync_enabled(cfg: dict | None = None) -> bool:
    cfg = cfg if cfg is not None else load_tiktok_sync_config()
    return cfg.get('enabled') is True


def listing_tiktok(rt: str, cfg: dict | None = None) -> dict | None:
    cfg = cfg if cfg is not None else load_tiktok_sync_config()
    for x in cfg.get('listings') or []:
        if not isinstance(x, dict):
            continue
        if x.get('room_type') == rt and x.get('listing_id'):
            return x
    return None


def _tiktok_sync_skipped(reason: str, cfg: dict | None = None) -> dict:
    return {
        'enabled': False,
        'skipped': True,
        'reason': reason,
        'channel_type': TT_CHANNEL,
        'ok': True,
        'n_cells': 0,
        'config_enabled': (cfg or {}).get('enabled') is True,
    }


def sync_tiktok_same_as_zhukeyun(
    rt_date_zk_pairs: list[tuple[str, str, int]],
    *,
    cfg: dict | None = None,
    verify: bool = True,
    dry_run: bool = False,
    sleep_s: float = 0.15,
) -> dict:
    """把与微店相同的卖价写入官方直连 tiktok。默认不执行；须 feature gate enabled is True。

    入参是已换算好的微店卖价 (rt, date, zhukeyun_price)，不是美团原价。
    不改库存、不走美团价、不加折扣。
    """
    cfg = cfg if cfg is not None else load_tiktok_sync_config()
    if not tiktok_sync_enabled(cfg):
        return _tiktok_sync_skipped('feature_gate_default_off', cfg)

    by_cell: dict[tuple[str, str], int] = {}
    for rt, ds, price in rt_date_zk_pairs:
        by_cell[(str(rt), str(ds))] = int(price)
    pairs = [(rt, ds, p) for (rt, ds), p in sorted(by_cell.items())]
    by_rt: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for rt, ds, price in pairs:
        by_rt[rt].append((ds, int(price)))

    write_entries: list[dict] = []
    failures: list[str] = []
    planned: list[dict] = []
    write_calls: list[dict] = []

    for rt in sorted(by_rt):
        day_pairs = by_rt[rt]
        listing = listing_tiktok(rt, cfg)
        ranges = group_ranges(day_pairs)
        planned.append({
            'rt': rt,
            'n_days': len(day_pairs),
            'n_ranges': len(ranges),
            'listing_id': (listing or {}).get('listing_id'),
            'price_min': min(p for _, p in day_pairs) if day_pairs else None,
            'price_max': max(p for _, p in day_pairs) if day_pairs else None,
        })
        if not listing:
            failures.append(f'missing_tiktok_listing:{rt}')
            write_entries.append({
                'rt': rt, 'channel_type': TT_CHANNEL, 'ok': False,
                'error': 'missing_tiktok_listing', 'n_days': len(day_pairs),
            })
            continue
        if dry_run:
            write_entries.append({
                'rt': rt, 'listing_id': listing['listing_id'],
                'channel_type': TT_CHANNEL, 'ok': True, 'dry_run': True,
                'n_days': len(day_pairs), 'n_ranges': len(ranges),
                'ranges_preview': ranges[:8],
            })
            continue
        resp = write_prices(TT_CHANNEL, listing['listing_id'], ranges)
        ok = resp.get('error_code') == 200
        write_calls.append({
            'rt': rt, 'listing_id': listing['listing_id'],
            'channel_type': TT_CHANNEL, 'ok': ok,
            'error_code': resp.get('error_code'),
            'error': resp.get('error_msg'),
            'n_days': len(day_pairs), 'n_ranges': len(ranges),
        })
        entry = {
            'rt': rt,
            'listing_id': listing['listing_id'],
            'channel_type': TT_CHANNEL,
            'n_days': len(day_pairs),
            'n_ranges': len(ranges),
            'ok': ok,
            'error_code': resp.get('error_code'),
            'error': resp.get('error_msg'),
            'request_id': resp.get('request_id'),
            'ranges_preview': ranges[:8],
        }
        for ds, price in day_pairs:
            write_entries.append({**entry, 'date': ds, 'price': int(price)})
        if not ok:
            failures.append(f'{rt}/{listing["listing_id"]}:{resp.get("error_msg")}')
        if sleep_s:
            time.sleep(sleep_s)

    verify_result = None
    if verify and pairs and not dry_run:
        verify_result = verify_tiktok_same_as_zhukeyun(pairs, cfg=cfg)

    return {
        'enabled': True,
        'skipped': False,
        'ok': len(failures) == 0 and (verify_result is None or verify_result.get('ok', True)),
        'mode': 'tiktok_same_as_zhukeyun_sell_price',
        'channel_type': TT_CHANNEL,
        'note': '抖音无额外折扣，卖价与微店 zhukeyun 相同；不以美团原价写入',
        'n_cells': len(pairs),
        'n_room_types': len(by_rt),
        'planned': planned,
        'write_log': write_entries,
        'write_calls': write_calls,
        'failures': failures,
        'dry_run': dry_run,
        'verify': verify_result,
    }


def verify_tiktok_same_as_zhukeyun(
    rt_date_zk_pairs: list[tuple[str, str, int]],
    cfg: dict | None = None,
    tol: int = 1,
) -> dict:
    """读回 tiktok calendar，核对价 == 微店卖价。"""
    cfg = cfg if cfg is not None else load_tiktok_sync_config()
    if not rt_date_zk_pairs:
        return {'ok': True, 'n_cells': 0, 'n_mismatch': 0, 'mismatch': [], 'cells': []}
    dates = sorted({ds for _, ds, _ in rt_date_zk_pairs})
    start, end = dates[0], dates[-1]
    listings = []
    id2 = {}
    rts = sorted({rt for rt, _, _ in rt_date_zk_pairs})
    for rt in rts:
        item = listing_tiktok(rt, cfg)
        if item:
            listings.append({'listing_id': item['listing_id'], 'channel_type': TT_CHANNEL, 'room_type': rt})
            id2[item['listing_id']] = {'room_type': rt}
    if not listings:
        return {'ok': False, 'n_cells': 0, 'n_mismatch': 0, 'mismatch': [], 'cells': [],
                'error': 'missing_tiktok_listings'}
    cal = fetch_calendar(listings, start, end)
    got: dict[tuple[str, str], float] = {}
    for L in (cal.get('data') or {}).get('listings') or []:
        meta = id2.get(L['listing_id'])
        if not meta:
            continue
        rt = meta['room_type']
        for day in L.get('calendar') or []:
            if day.get('price') is not None:
                got[(rt, day['date'])] = float(day['price'])
    cells = []
    mismatch = []
    for rt, ds, price in rt_date_zk_pairs:
        expect = int(price)
        g = got.get((rt, ds))
        aligned = g is not None and abs(float(g) - float(expect)) <= tol
        cell = {
            'rt': rt, 'date': ds,
            'expect_tiktok': expect, 'got': g, 'aligned': aligned,
            'source': 'tiktok_calendar',
        }
        cells.append(cell)
        if not aligned:
            mismatch.append(cell)
    return {
        'ok': len(mismatch) == 0 and (cal.get('error_code') == 200),
        'error_code': cal.get('error_code'),
        'n_cells': len(cells),
        'n_mismatch': len(mismatch),
        'mismatch': mismatch,
        'cells': cells,
        'note': '核对读 tiktok calendar；目标为微店卖价而非美团原价',
    }


def meituan_success_pairs_from_write_log(
    write_log: list[dict] | None,
) -> list[tuple[str, str, int]]:
    """从写日志提取成功的美团 (rt, date, price)，同格多 listing 取最后一次成功价。"""
    best: dict[tuple[str, str], int] = {}
    for x in write_log or []:
        if x.get('channel_type') != 'meituan_hotel' or not x.get('ok'):
            continue
        rt, ds, p = x.get('rt'), x.get('date'), x.get('price')
        if rt is None or ds is None or p is None:
            continue
        try:
            best[(str(rt), str(ds))] = int(p)
        except (TypeError, ValueError):
            continue
    return [(rt, ds, p) for (rt, ds), p in sorted(best.items())]


def sync_zhukeyun_half(
    rt_date_price_pairs: list[tuple[str, str, int]] | None = None,
    write_log: list[dict] | None = None,
    lm: list[dict] | None = None,
    *,
    verify: bool = True,
    dry_run: bool = False,
    sleep_s: float = 0.15,
) -> dict:
    """每个成功美团价写入 zhukeyun = round(meituan_price * 0.5)。

    入参二选一或并用：
    - rt_date_price_pairs: [(rt, date, meituan_price), ...]
    - write_log: 从中筛 channel_type=meituan_hotel 且 ok 的格
    若两者都给：取交集优先（写日志成功的格）；若 pairs 非空且 write_log 无 date，则用 pairs。

    按房型 group_ranges 后 POST；可选读回 zhukeyun calendar 核对（不以美团读回作门闩）。
    携程价不半价、不在此函数改。
    """
    lm = lm if lm is not None else load_listing_map()
    if rt_date_price_pairs is None:
        pairs = meituan_success_pairs_from_write_log(write_log)
    else:
        pairs = [(str(rt), str(ds), int(P)) for rt, ds, P in rt_date_price_pairs]
        if write_log:
            ok_keys = {
                (x.get('rt'), x.get('date'))
                for x in write_log
                if x.get('channel_type') == 'meituan_hotel' and x.get('ok')
                and x.get('rt') is not None and x.get('date') is not None
            }
            # 若 write_log 里能识别成功格，则只同步那些；否则保留 pairs
            if ok_keys:
                pairs = [t for t in pairs if (t[0], t[1]) in ok_keys]

    # dedupe last price wins
    by_cell: dict[tuple[str, str], int] = {}
    for rt, ds, P in pairs:
        by_cell[(rt, ds)] = int(P)
    pairs = [(rt, ds, P) for (rt, ds), P in sorted(by_cell.items())]

    by_rt: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for rt, ds, P_mt in pairs:
        by_rt[rt].append((ds, half_of_meituan(P_mt)))

    write_entries: list[dict] = []
    failures: list[str] = []
    planned: list[dict] = []

    for rt in sorted(by_rt):
        half_pairs = by_rt[rt]
        listing = listing_zhukeyun(lm, rt)
        ranges = group_ranges(half_pairs)
        planned.append({
            'rt': rt,
            'n_days': len(half_pairs),
            'n_ranges': len(ranges),
            'listing_id': (listing or {}).get('listing_id'),
            'price_min': min(p for _, p in half_pairs) if half_pairs else None,
            'price_max': max(p for _, p in half_pairs) if half_pairs else None,
        })
        if not listing:
            failures.append(f'missing_zhukeyun_listing:{rt}')
            write_entries.append({
                'rt': rt, 'channel_type': ZK_CHANNEL, 'ok': False,
                'error': 'missing_zhukeyun_listing', 'n_days': len(half_pairs),
            })
            continue
        if dry_run:
            write_entries.append({
                'rt': rt, 'listing_id': listing['listing_id'],
                'channel_type': ZK_CHANNEL, 'ok': True, 'dry_run': True,
                'n_days': len(half_pairs), 'n_ranges': len(ranges),
                'ranges_preview': ranges[:8],
            })
            continue
        resp = write_prices(ZK_CHANNEL, listing['listing_id'], ranges)
        ok = resp.get('error_code') == 200
        entry = {
            'rt': rt,
            'listing_id': listing['listing_id'],
            'channel_type': ZK_CHANNEL,
            'n_days': len(half_pairs),
            'n_ranges': len(ranges),
            'ok': ok,
            'error_code': resp.get('error_code'),
            'error': resp.get('error_msg'),
            'request_id': resp.get('request_id'),
            'ranges_preview': ranges[:8],
            'factor': ZK_HALF_FACTOR,
        }
        # expand per-day for callers that want cell-level logs
        for ds, p_half in half_pairs:
            write_entries.append({
                **entry,
                'date': ds,
                'price': int(p_half),
                'meituan_price': by_cell[(rt, ds)],
            })
        if not ok:
            failures.append(f'{rt}/{listing["listing_id"]}:{resp.get("error_msg")}')
        if sleep_s:
            time.sleep(sleep_s)

    verify_result = None
    if verify and pairs and not dry_run:
        verify_result = verify_zhukeyun_half(pairs, lm=lm)

    n_ok = sum(1 for e in write_entries if e.get('ok') and e.get('date'))
    # if no per-day (missing listing), count planned
    summary = {
        'ok': len(failures) == 0 and (
            verify_result is None or verify_result.get('ok', True)
        ),
        'mode': 'zhukeyun_half_of_meituan',
        'factor': ZK_HALF_FACTOR,
        'note': '微店无折扣，按美团挂牌×0.5 写入 zhukeyun；不以美团读回作门闩',
        'n_cells': len(pairs),
        'n_room_types': len(by_rt),
        'planned': planned,
        'write_log': write_entries,
        'failures': failures,
        'dry_run': dry_run,
        'verify': verify_result,
    }
    # 抖音官方直连：仅在明确打开闸门时，把同一微店卖价写入 tiktok。默认跳过，不改变现网写价。
    zk_sell_pairs = [(rt, ds, half_of_meituan(P_mt)) for rt, ds, P_mt in pairs]
    tt_cfg = load_tiktok_sync_config()
    if tiktok_sync_enabled(tt_cfg) and zk_sell_pairs:
        tiktok_sync = sync_tiktok_same_as_zhukeyun(
            zk_sell_pairs, cfg=tt_cfg, verify=verify, dry_run=dry_run, sleep_s=sleep_s,
        )
        summary['tiktok_sync'] = tiktok_sync
        if tiktok_sync and not tiktok_sync.get('ok'):
            summary['ok'] = False
            for f in (tiktok_sync.get('failures') or []):
                failures.append(f'tiktok_same:{f}')
            for m in (tiktok_sync.get('verify') or {}).get('mismatch') or []:
                failures.append(
                    f"tiktok_verify:{m.get('rt')}/{m.get('date')}:"
                    f"got={m.get('got')} expect={m.get('expect_tiktok')}"
                )
            # 微店可能已写成功，但整笔同步不得报成成功
            summary['note'] = (
                (summary.get('note') or '')
                + '；抖音同价同步失败，zhukeyun 已写格不回滚，整体 ok=false'
            ).lstrip('；')
    else:
        reason = tt_cfg.get('reason') or 'feature_gate_default_off'
        if not zk_sell_pairs:
            reason = 'no_zhukeyun_cells'
        summary['tiktok_sync'] = _tiktok_sync_skipped(reason, tt_cfg)
    return summary


def verify_zhukeyun_half(
    rt_date_meituan_pairs: list[tuple[str, str, int]],
    lm: list[dict] | None = None,
    tol: int = 1,
) -> dict:
    """读回 zhukeyun calendar，核对价 == round(meituan*0.5)。"""
    lm = lm if lm is not None else load_listing_map()
    if not rt_date_meituan_pairs:
        return {'ok': True, 'n_cells': 0, 'n_mismatch': 0, 'mismatch': [], 'cells': []}
    dates = sorted({ds for _, ds, _ in rt_date_meituan_pairs})
    start, end = dates[0], dates[-1]
    zk_listings = [x for x in lm if x.get('channel_type') == ZK_CHANNEL]
    cal = fetch_calendar(zk_listings, start, end)
    id2 = {x['listing_id']: x for x in zk_listings}
    got: dict[tuple[str, str], float] = {}
    for L in (cal.get('data') or {}).get('listings') or []:
        meta = id2.get(L['listing_id'])
        if not meta:
            continue
        rt = meta['room_type']
        for day in L.get('calendar') or []:
            if day.get('price') is not None:
                got[(rt, day['date'])] = float(day['price'])
    cells = []
    mismatch = []
    for rt, ds, P_mt in rt_date_meituan_pairs:
        expect = half_of_meituan(P_mt)
        g = got.get((rt, ds))
        aligned = g is not None and abs(float(g) - float(expect)) <= tol
        cell = {
            'rt': rt, 'date': ds, 'meituan': int(P_mt),
            'expect_zhukeyun': expect, 'got': g, 'aligned': aligned,
            'source': 'zhukeyun_calendar',
        }
        cells.append(cell)
        if not aligned:
            mismatch.append(cell)
    return {
        'ok': len(mismatch) == 0 and (cal.get('error_code') == 200),
        'error_code': cal.get('error_code'),
        'n_cells': len(cells),
        'n_mismatch': len(mismatch),
        'mismatch': mismatch,
        'cells': cells,
        'note': '核对读 zhukeyun calendar；非美团读回',
    }


def find_zhukeyun_half_mismatches(
    start: str,
    end: str,
    lm: list[dict] | None = None,
    tol: int = 1,
) -> dict:
    """比美团 live 与 zhukeyun live：找出 zhukeyun != round(meituan*0.5) 的格。"""
    lm = lm if lm is not None else load_listing_map()
    mt = [x for x in lm if x.get('channel_type') == 'meituan_hotel']
    zk = [x for x in lm if x.get('channel_type') == ZK_CHANNEL]
    id2 = {x['listing_id']: x for x in lm}
    mt_cal = fetch_calendar(mt, start, end)
    zk_cal = fetch_calendar(zk, start, end)
    mt_got: dict[tuple[str, str], float] = {}
    zk_got: dict[tuple[str, str], float] = {}
    for L in (mt_cal.get('data') or {}).get('listings') or []:
        meta = id2.get(L['listing_id'])
        if not meta:
            continue
        for day in L.get('calendar') or []:
            key = (meta['room_type'], day['date'])
            if day.get('price') is not None and key not in mt_got:
                mt_got[key] = float(day['price'])
    for L in (zk_cal.get('data') or {}).get('listings') or []:
        meta = id2.get(L['listing_id'])
        if not meta:
            continue
        for day in L.get('calendar') or []:
            key = (meta['room_type'], day['date'])
            if day.get('price') is not None:
                zk_got[key] = float(day['price'])
    bad = []
    ok_n = 0
    rts = sorted({x['room_type'] for x in zk})
    d0 = datetime.strptime(start, '%Y-%m-%d')
    d1 = datetime.strptime(end, '%Y-%m-%d')
    while d0 <= d1:
        ds = d0.strftime('%Y-%m-%d')
        for rt in rts:
            mt_p = mt_got.get((rt, ds))
            zk_p = zk_got.get((rt, ds))
            if mt_p is None:
                continue
            expect = half_of_meituan(mt_p)
            if zk_p is None or abs(float(zk_p) - float(expect)) > tol:
                bad.append({
                    'rt': rt, 'date': ds,
                    'meituan': mt_p, 'zhukeyun': zk_p, 'expect': expect,
                })
            else:
                ok_n += 1
        d0 += timedelta(days=1)
    return {
        'ok': len(bad) == 0,
        'range': [start, end],
        'n_ok': ok_n,
        'n_mismatch': len(bad),
        'mismatches': bad,
        'mt_cal_error': mt_cal.get('error_code'),
        'zk_cal_error': zk_cal.get('error_code'),
    }


def all_property_ids() -> list[int]:
    """全部物理房源 id（room_types.json）。"""
    rt = json.loads((DATA / 'room_types.json').read_text())['data']['room_types']
    return [p['id'] for x in rt for p in x['properties']]


def fetch_property_avail_range(start: str, end: str) -> tuple[dict[str, dict[str, int]], dict]:
    """GET /availabilities?property_ids=... 按日期返回各房型可售间数。

    返回 (avail[rt][date]=count, meta)。失败时 avail 为空且 meta.ok=False。
    缺失日期填满库存（接口稀疏时），但会在 meta.filled_missing 里计数。
    """
    from datetime import datetime, timedelta
    caps = load_room_caps()
    p2r = prop_to_rt()
    ids = ','.join(str(i) for i in all_property_ids())
    resp = curl_json(
        'GET',
        f'/availabilities?property_ids={ids}&start_date={start}&end_date={end}',
    )
    meta = {
        'ok': False,
        'source': 'property_availabilities',
        'error_code': resp.get('error_code'),
        'error_msg': resp.get('error_msg'),
        'request_id': resp.get('request_id'),
        'filled_missing': 0,
    }
    if resp.get('error_code') != 200 or 'data' not in resp:
        return {}, meta
    out = {rt: {} for rt in caps}
    for prop in (resp.get('data') or {}).get('properties') or []:
        rt = p2r.get(prop['id'])
        if not rt:
            continue
        for a in prop.get('availabilities') or []:
            ds = a.get('date')
            if not ds:
                continue
            if a.get('available'):
                out[rt][ds] = out[rt].get(ds, 0) + 1
            else:
                out[rt].setdefault(ds, out[rt].get(ds, 0))
    d0 = datetime.strptime(start, '%Y-%m-%d')
    d1 = datetime.strptime(end, '%Y-%m-%d')
    while d0 <= d1:
        ds = d0.strftime('%Y-%m-%d')
        for rt in caps:
            if ds not in out[rt]:
                out[rt][ds] = caps[rt]
                meta['filled_missing'] += 1
        d0 += timedelta(days=1)
    meta['ok'] = True
    return out, meta

def f_lead_raw(dta: int) -> float:
    if dta >= 21: return 0.90
    if dta >= 14: return 0.94
    if dta >= 7: return 0.98
    if dta >= 3: return 1.04
    return 1.08

def f_inv(rho: float) -> float:
    if rho <= 0.25: return 1.15
    if rho <= 0.50: return 1.08
    if rho <= 0.75: return 1.00
    return 0.90

def f_we_raw(dt: str) -> float:
    return 1.08 if datetime.strptime(dt,'%Y-%m-%d').weekday() in (4,5) else 1.00

def median_base(hist: dict, rt: str, target_date: str, lookback: int = 90) -> float | None:
    td = datetime.strptime(target_date,'%Y-%m-%d')
    start = td - timedelta(days=lookback); end = td - timedelta(days=1)
    target_dow = CN_DOW[td.weekday()]
    vals = [p for d,p,dow in hist.get(rt,[])
            if start <= datetime.strptime(d,'%Y-%m-%d') <= end and dow == target_dow]
    if not vals:
        vals = [p for d,p,_ in hist.get(rt,[])
                if start <= datetime.strptime(d,'%Y-%m-%d') <= end]
    return statistics.median(vals) if vals else None

def load_price_hist() -> tuple[dict, dict]:
    rows = list(csv.DictReader(open(DATA/'daily_listing_prices.csv')))
    caps = load_room_caps(); rts = list(caps)
    hist = defaultdict(list); allp = defaultdict(list)
    for r in rows:
        for rt in rts:
            p = r.get(f'{rt}_meituan_list','')
            if p:
                try:
                    fp=float(p); hist[rt].append((r['date'],fp,r['dow'])); allp[rt].append(fp)
                except: pass
    return hist, allp

def compute_forward_price(rt: str, dt: str, today: date, rho: float, hist, allp,
                          suggest: dict | None = None) -> dict:
    td = datetime.strptime(dt,'%Y-%m-%d')
    dta = (td.date() - today).days
    base = median_base(hist, rt, dt)
    if base is None:
        return {'date':dt,'rt':rt,'P':None,'error':'no_base'}
    # 每月1日审阅写入的基价乘数（默认 1.0）
    bmult = effective_base_mult(rt, dt)
    if bmult != 1.0:
        base = float(base) * bmult
    lead = f_lead_raw(dta); we = f_we_raw(dt); inv = f_inv(rho)
    if rho > 0.75:
        we_eff = 1.0 + 0.25*(we-1.0)
        if dta <= 2: lead = 1.02
    else:
        we_eff = we
    p0 = base * lead * inv * we_eff
    hs = allp.get(rt) or [base]
    P = round10(max(0.85*min(hs), min(1.25*max(hs), p0)))
    notes=[]
    if rt=='电竞单人' and rho>0.5:
        soft=max(270, round10(base*1.02))
        if P>soft: notes.append(f'soft->{soft}'); P=soft
        if P>280: notes.append('abs->280'); P=280
    if rt=='豪华单人':
        if rho>0.75 and P>round10(base*1.0):
            notes.append(f'lux_empty->{round10(base)}'); P=round10(base*1.0)
        if rho>0.5 and we>1.0 and P>340:
            notes.append('lux_we->340'); P=340
    if suggest and dt in suggest and rt in suggest[dt]:
        sug=suggest[dt][rt]
        if P>sug: notes.append(f'suggest->{sug}'); P=sug
    return {'date':dt,'rt':rt,'P':int(P),'base':base,'base_mult':bmult,'lead':lead,'inv':inv,
            'we':we_eff,'rho':rho,'dta':dta,'notes':notes}


def summarize_write_ok(write_log: list[dict], rt: str, ds: str, target: int | None = None) -> dict:
    """按房型×日期汇总 POST /listings/prices 写回是否全部成功。

    主结论口径（百居易 Hostex PMS / 物业侧）：以写接口 error_code==200 为准，
    不以 OTA（美团）listings/calendar 读回作为通过/失败门闩。
    """
    log = write_log or []
    dated = [x for x in log if x.get('rt') == rt and x.get('date') == ds]
    if dated:
        entries = dated
    elif target is not None:
        # apply_reasoning / same_day: 有 price 字段；周更 range 写可能无 date
        priced = [x for x in log if x.get('rt') == rt and x.get('price') == target]
        entries = priced if priced else [x for x in log if x.get('rt') == rt]
    else:
        entries = [x for x in log if x.get('rt') == rt]
    if not entries:
        return {
            'write_ok': False,
            'n': 0,
            'channels': [],
            'note': 'no_write_log_for_cell',
        }
    ok = all(bool(x.get('ok')) for x in entries)
    return {
        'write_ok': ok,
        'n': len(entries),
        'channels': sorted({x.get('channel_type') for x in entries if x.get('channel_type')}),
        'request_ids': [x.get('request_id') for x in entries if x.get('request_id')],
        'errors': [x.get('error') for x in entries if not x.get('ok')],
        'note': None if ok else 'write_api_failed',
    }


def verify_write_hostex_pms(
    targets: list[tuple[str, str, int]],
    write_log: list[dict],
    avail: dict | None = None,
    caps: dict | None = None,
    channel_side: list[dict] | None = None,
) -> dict:
    """Hostex PMS 写价核对（主源），不把美团 calendar 当门闩。

    targets: (rt, date, P)
    write_ok: POST /listings/prices 对该格相关 listing 均 error_code==200
    pms_avail_note: GET /availabilities 余房备注（库存主日历）
    channel_side: 可选 OTA 旁证列表，每项可含 channel_lag_ok；绝不计入 mismatch 主结论
    mismatch: 仅写接口失败或目标无法对应
    """
    cells = []
    mismatches = []
    for rt, ds, P in targets:
        w = summarize_write_ok(write_log, rt, ds, P)
        rem = None
        if avail is not None:
            rem = (avail.get(rt) or {}).get(ds)
        cap = (caps or {}).get(rt) if caps else None
        note_parts = []
        if rem is not None and cap is not None:
            note_parts.append(f'avail={rem}/{cap}')
        elif rem is not None:
            note_parts.append(f'avail={rem}')
        else:
            note_parts.append('avail=n/a')
        cell = {
            'rt': rt,
            'date': ds,
            'target': int(P),
            'write_ok': bool(w.get('write_ok')),
            'write_n': w.get('n'),
            'write_channels': w.get('channels'),
            'pms_avail_note': ';'.join(note_parts),
            'source': 'hostex_pms',
        }
        if not w.get('write_ok'):
            cell['mismatch'] = True
            cell['mismatch_reason'] = w.get('note') or 'write_api_failed'
            cell['write_errors'] = w.get('errors')
            mismatches.append({
                'rt': rt, 'date': ds, 'target': int(P),
                'reason': cell['mismatch_reason'],
                'write_errors': w.get('errors'),
            })
        else:
            cell['mismatch'] = False
        # attach optional channel旁证 (never gate)
        if channel_side:
            sides = [s for s in channel_side if s.get('rt') == rt and s.get('date') == ds]
            if sides:
                cell['channel_side'] = sides
                cell['channel_lag_ok'] = all(s.get('channel_lag_ok', True) for s in sides)
        cells.append(cell)
    return {
        'ok': len(mismatches) == 0,
        'source': 'hostex_pms',
        'n_cells': len(cells),
        'n_mismatch': len(mismatches),
        'cells': cells,
        'mismatch': mismatches,
        'note': (
            '房价正确性以 POST /listings/prices error_code==200 为准；'
            '库存读 GET /availabilities 物业主日历；'
            'OTA calendar 仅旁证(channel_lag_ok)，不阻塞、不触发补写。'
        ),
    }


def optional_channel_side_evidence(
    lm: list[dict],
    id2: dict,
    targets: list[tuple[str, str, int]],
    start: str,
    end: str,
    channels: tuple[str, ...] = ('meituan_hotel', 'ctrip'),
    tol: int = 10,
) -> list[dict]:
    """可选：读 OTA listings/calendar 作旁证，标注 channel_lag_ok / 旁证。

    差异不构成失败，也不应触发仅为对齐的补写。
    """
    out = []
    for ch in channels:
        listings = [x for x in lm if x.get('channel_type') == ch]
        if not listings:
            continue
        cal = fetch_calendar(listings, start, end)
        got = {}
        for L in (cal.get('data') or {}).get('listings') or []:
            meta = id2.get(L['listing_id'])
            if not meta:
                continue
            for day in L.get('calendar') or []:
                got[(meta['room_type'], L['listing_id'], day['date'])] = day.get('price')
        for rt, ds, P in targets:
            for listing in listings:
                if listing['room_type'] != rt:
                    continue
                g = got.get((rt, listing['listing_id'], ds))
                aligned = g is not None and abs(float(g) - float(P)) <= tol
                out.append({
                    'rt': rt,
                    'date': ds,
                    'listing_id': listing['listing_id'],
                    'channel_type': ch,
                    'target': int(P),
                    'got': g,
                    'aligned': aligned,
                    'channel_lag_ok': True,  # lag never fails primary
                    'role': '旁证',
                    'note': 'channel_lag_ok' if not aligned else 'channel_aligned',
                })
    return out
