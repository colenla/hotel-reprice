#!/usr/bin/env python3
"""改价通知：微信服务号模板消息优先；邮件正文格式化给 routine 备份用。

配置（可选）: config/secrets/wechat-oa.json
  {
    "app_id": "...",
    "app_secret": "...",
    "template_id": "...",
    "touser_openid": "...",
    "ip_note": "optional"
  }

缺配置时优雅跳过，不抛异常、不拖垮改价。

用法:
  python3 notify.py --test
  python3 notify.py --from-report last_same_day_report.json
  python3 notify.py --from-report /abs/path/report.json --trigger 定时
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any

WECHAT_CFG = Path('config/secrets/wechat-oa.json')
AUTOMATION_DIR = Path(__file__).resolve().parent

# 微信 thing 类字段建议 ≤20 汉字/字符
THING_MAX = 20

TRIGGER_LABELS = {
    'on_order': '剩间跨档',
    'scheduled': '定时',
    'weekly': '周更',
    'hourly': '小时扫',
    '跨档': '剩间跨档',
    '剩间跨档': '剩间跨档',
    '定时': '定时',
    '周更': '周更',
    '小时扫': '小时扫',
    '推理写价': '推理写价',
    '推理写价·定时': '推理写价·定时',
    '推理写价·进单': '推理写价·进单',
    '推理写价·周更': '推理写价·周更',
    '推理写价·小时扫': '推理写价·小时扫',
    'test': '测试',
    '测试': '测试',
}


def _now_ts() -> str:
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S Asia/Shanghai')


def load_wechat_config() -> tuple[dict | None, str | None]:
    """返回 (cfg, skip_reason)。cfg 齐全时 skip_reason=None。"""
    if not WECHAT_CFG.exists():
        return None, f'配置文件不存在: {WECHAT_CFG}'
    try:
        cfg = json.loads(WECHAT_CFG.read_text())
    except Exception as e:
        return None, f'配置文件解析失败: {e}'
    required = ('app_id', 'app_secret', 'template_id', 'touser_openid')
    missing = [k for k in required if not str(cfg.get(k) or '').strip()]
    if missing:
        return None, f'配置缺少字段: {", ".join(missing)}'
    return cfg, None


def _thing(s: str, max_len: int = THING_MAX) -> str:
    s = (s or '').replace('\n', ' ').strip()
    if len(s) <= max_len:
        return s or '-'
    return s[: max_len - 1] + '…'


def _curl_json(method: str, url: str, body: dict | None = None, timeout: int = 30) -> dict:
    cmd = ['curl', '-sS', '-X', method, url, '-H', 'Content-Type: application/json']
    if body is not None:
        tmp = Path('/tmp/wechat_api_body.json')
        tmp.write_text(json.dumps(body, ensure_ascii=False))
        cmd += ['-d', f'@{tmp}']
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception as e:
        return {'errcode': -1, 'errmsg': f'curl_error:{e}'}
    try:
        return json.loads(r.stdout) if r.stdout else {'errcode': -1, 'errmsg': f'empty stdout stderr:{r.stderr[:200]}'}
    except Exception as e:
        return {'errcode': -1, 'errmsg': f'parse:{e} stdout:{r.stdout[:300]}'}


def get_access_token(app_id: str, app_secret: str) -> tuple[str | None, str | None]:
    q = urllib.parse.urlencode({
        'grant_type': 'client_credential',
        'appid': app_id,
        'secret': app_secret,
    })
    url = f'https://api.weixin.qq.com/cgi-bin/token?{q}'
    resp = _curl_json('GET', url)
    token = resp.get('access_token')
    if token:
        return token, None
    return None, resp.get('errmsg') or json.dumps(resp, ensure_ascii=False)[:200]


def resolve_trigger(report: dict, trigger: str | None) -> str:
    if trigger:
        return TRIGGER_LABELS.get(trigger, trigger)
    mode = report.get('mode') or ''
    if mode in TRIGGER_LABELS:
        return TRIGGER_LABELS[mode]
    if report.get('range') or report.get('as_of'):
        return '周更'
    return '定时'


def extract_changes(report: dict) -> list[dict]:
    """从报告取出变更列表；周更报告无 changes 时从 by_date 摘要。"""
    changes = report.get('changes')
    if isinstance(changes, list) and changes:
        return [c for c in changes if isinstance(c, dict) and ('P_new' in c or 'P' in c or 'rt' in c)]

    # weekly: by_date {date: {rt: price}}
    by_date = report.get('by_date')
    if isinstance(by_date, dict) and by_date:
        # 每房型取区间内首末价作摘要
        rts: dict[str, list] = {}
        for ds in sorted(by_date):
            day = by_date[ds] or {}
            for rt, p in day.items():
                if p is None:
                    continue
                rts.setdefault(rt, []).append((ds, p))
        out = []
        rng = report.get('range') or []
        for rt, pairs in rts.items():
            prices = [p for _, p in pairs]
            out.append({
                'rt': rt,
                'P_new': prices[0] if len(set(prices)) == 1 else f'{min(prices)}~{max(prices)}',
                'P_cur': None,
                'action': '周更',
                'range': rng,
                'n_days': len(pairs),
            })
        return out
    return []


def summarize_changes(changes: list[dict], trigger_label: str) -> list[dict]:
    """组装模板字段；多条合并，thing 超长则拆多条。

    每条返回 {thing_rooms, thing_prices, thing_reason, character_string_price, time}
    """
    if not changes:
        return []

    parts_room: list[str] = []
    parts_price: list[str] = []
    for c in changes:
        rt = str(c.get('rt') or '?')
        action = c.get('action') or ''
        p_new = c.get('P_new', c.get('P'))
        p_cur = c.get('P_cur')
        if p_cur is not None and p_new is not None and action in ('UP', 'DOWN'):
            arrow = '↑' if action == 'UP' else '↓'
            parts_price.append(f'{rt}{arrow}{p_new}')
        else:
            parts_price.append(f'{rt}:{p_new}')
        parts_room.append(rt)

    reason = f'{trigger_label}改价{len(changes)}项'
    ts = _now_ts().replace(' Asia/Shanghai', '')

    # 尝试合并成一条
    rooms_joined = '、'.join(parts_room)
    prices_joined = '；'.join(parts_price)
    if len(rooms_joined) <= THING_MAX and len(prices_joined) <= THING_MAX:
        return [{
            'thing_rooms': _thing(rooms_joined),
            'thing_prices': _thing(prices_joined),
            'thing_reason': _thing(reason),
            'character_string_price': str(changes[0].get('P_new', changes[0].get('P', '')))[:32],
            'time': ts,
            'n': len(changes),
        }]

    # 超长：按条拆（每条一房型），或缩写合并多条
    msgs = []
    batch_rooms: list[str] = []
    batch_prices: list[str] = []
    for i, c in enumerate(changes):
        rt = str(c.get('rt') or '?')
        action = c.get('action') or ''
        p_new = c.get('P_new', c.get('P'))
        p_cur = c.get('P_cur')
        if p_cur is not None and p_new is not None and action in ('UP', 'DOWN'):
            arrow = '↑' if action == 'UP' else '↓'
            price_s = f'{rt}{arrow}{p_new}'
        else:
            # 缩写房型名：取前若干字
            short_rt = rt if len(rt) <= 4 else rt[:4]
            price_s = f'{short_rt}:{p_new}'
        short_rt = rt if len(rt) <= 6 else rt[:5] + '…'
        # 若加入后超长，先冲刷
        trial_r = '、'.join(batch_rooms + [short_rt])
        trial_p = '；'.join(batch_prices + [price_s])
        if batch_rooms and (len(trial_r) > THING_MAX or len(trial_p) > THING_MAX):
            msgs.append({
                'thing_rooms': _thing('、'.join(batch_rooms)),
                'thing_prices': _thing('；'.join(batch_prices)),
                'thing_reason': _thing(f'{trigger_label}改价{len(batch_rooms)}项'),
                'character_string_price': str(batch_prices[-1])[:32] if batch_prices else '',
                'time': ts,
                'n': len(batch_rooms),
            })
            batch_rooms, batch_prices = [], []
        batch_rooms.append(short_rt)
        batch_prices.append(price_s)

    if batch_rooms:
        msgs.append({
            'thing_rooms': _thing('、'.join(batch_rooms)),
            'thing_prices': _thing('；'.join(batch_prices)),
            'thing_reason': _thing(f'{trigger_label}改价{len(batch_rooms)}项'),
            'character_string_price': str(batch_prices[-1])[:32] if batch_prices else '',
            'time': ts,
            'n': len(batch_rooms),
        })
    return msgs


def build_template_data(fields: dict) -> dict:
    """兼容常见模板关键字：thing / time / character_string。

    同一语义写多个可能的 key，微信只取模板里实际存在的字段，多余忽略。
    """
    rooms = fields['thing_rooms']
    prices = fields['thing_prices']
    reason = fields['thing_reason']
    price_cs = fields.get('character_string_price') or prices
    ts = fields.get('time') or _now_ts().replace(' Asia/Shanghai', '')

    # 常见命名：thing1=房型, thing2=价格/摘要, thing3=原因；或 thing8/thing9 等
    data = {
        'thing1': {'value': rooms},
        'thing2': {'value': prices},
        'thing3': {'value': reason},
        'thing4': {'value': reason},
        'thing5': {'value': prices},
        'thing8': {'value': rooms},
        'thing9': {'value': prices},
        'thing10': {'value': reason},
        'time1': {'value': ts},
        'time2': {'value': ts},
        'time3': {'value': ts},
        'character_string1': {'value': str(price_cs)[:32]},
        'character_string2': {'value': str(price_cs)[:32]},
        # 部分模板用 phrase / const
        'phrase1': {'value': _thing(reason, 5)},
        'phrase2': {'value': _thing(rooms, 5)},
    }
    return data


def send_wechat_template(cfg: dict, template_data: dict) -> dict:
    token, err = get_access_token(cfg['app_id'], cfg['app_secret'])
    if not token:
        return {'ok': False, 'channel': 'wechat', 'error': f'access_token失败: {err}'}
    url = f'https://api.weixin.qq.com/cgi-bin/message/template/send?access_token={urllib.parse.quote(token)}'
    body = {
        'touser': cfg['touser_openid'],
        'template_id': cfg['template_id'],
        'data': template_data,
    }
    # 可选跳转（配置里有 url 才带）
    if cfg.get('url'):
        body['url'] = cfg['url']
    resp = _curl_json('POST', url, body)
    if resp.get('errcode') == 0:
        return {'ok': True, 'channel': 'wechat', 'msgid': resp.get('msgid')}
    return {
        'ok': False,
        'channel': 'wechat',
        'error': resp.get('errmsg') or json.dumps(resp, ensure_ascii=False)[:300],
        'errcode': resp.get('errcode'),
    }


def format_email_body(report: dict, trigger: str | None = None) -> str:
    """给 routine / Gmail 用的纯文本正文（本脚本不发信）。

    字段含：规则初值 P_rule、推理最终 P_reason、delta、是否裁沿、触发源。
    """
    label = resolve_trigger(report, trigger)
    changes = extract_changes(report)
    lines = [
        f'【百居易改价通知 · {label}】',
        f'时间: {report.get("ts") or _now_ts()}',
        f'ok: {report.get("ok")}  empty_change: {report.get("empty_change")}',
    ]
    if report.get('date'):
        lines.append(f'日期: {report["date"]}')
    if report.get('mode'):
        lines.append(f'模式: {report["mode"]}')
    if report.get('range'):
        lines.append(f'区间: {report["range"]}')
    if report.get('H') is not None:
        lines.append(f'距午夜H: {report["H"]}')
    if report.get('occ_hotel') is not None:
        lines.append(f'整店Occ: {report["occ_hotel"]}')
    bounds = report.get('delta_bounds_pct') or {
        'min': 0.03, 'max_up': 0.12, 'max_down': 0.18,
    }
    lines.append(
        f'推理边界: MIN={bounds.get("min", 0.03):.0%} '
        f'MAX_UP={bounds.get("max_up", 0.12):.0%} '
        f'MAX_DOWN={bounds.get("max_down", 0.18):.0%}（沿内听推理，越界裁沿）'
    )
    lines.append('')
    if not changes:
        lines.append('无价格变更。')
    else:
        lines.append(f'变更 {len(changes)} 项:')
        for c in changes:
            rt = c.get('rt')
            action = c.get('action', '')
            p_cur = c.get('P_cur', c.get('P_live'))
            p_rule = c.get('P_rule')
            p_reason = c.get('P_reason', c.get('P_new', c.get('P')))
            p_new = c.get('P_new', p_reason)
            date_s = c.get('date')
            src = c.get('trigger_source') or label
            rho = c.get('rho')
            extra = []
            if date_s:
                extra.append(str(date_s))
            if rho is not None:
                extra.append(f'ρ={rho}')
            if c.get('rem_tier'):
                extra.append(f'rem_tier={c["rem_tier"]}')
            elif c.get('tier'):
                extra.append(f'tier={c["tier"]}')
            if c.get('n_days'):
                extra.append(f'{c["n_days"]}天')
            if c.get('clipped'):
                extra.append('裁沿')
            if c.get('delta_pct') is not None:
                extra.append(f'delta_pct={c["delta_pct"]:+.1%}' if isinstance(c['delta_pct'], float)
                             else f'delta_pct={c["delta_pct"]}')
            if c.get('reason_short'):
                extra.append(str(c['reason_short'])[:60])
            ex = (' (' + ', '.join(extra) + ')') if extra else ''
            # 主行：live → 推理最终；附规则初值
            if p_cur is not None and p_rule is not None and p_reason is not None:
                lines.append(
                    f'  - {rt} [{action}] live {p_cur} → 规则 {p_rule} → 推理最终 {p_reason}'
                    f'（写入 {p_new}）· 触发:{src}{ex}'
                )
            elif p_rule is not None and p_reason is not None:
                lines.append(
                    f'  - {rt} [{action}] 规则 {p_rule} → 推理最终 {p_reason}'
                    f'（写入 {p_new}）· 触发:{src}{ex}'
                )
            elif p_cur is not None:
                lines.append(f'  - {rt} [{action}] {p_cur} → {p_new} · 触发:{src}{ex}')
            else:
                lines.append(f'  - {rt} [{action}] → {p_new} · 触发:{src}{ex}')
            if c.get('verify'):
                voks = [v.get('ok') for v in c['verify'] if isinstance(v, dict)]
                if voks:
                    lines.append(f'      读回核对: {"通过" if all(voks) else "失败"} {c["verify"]}')
    zk = report.get('zhukeyun_sync') or {}
    if zk and (zk.get('n_cells') or 0) > 0:
        lines.append('')
        v = zk.get('verify') or {}
        lines.append(
            f"微店(zhukeyun)半价同步: 格数={zk.get('n_cells')} "
            f"房型={zk.get('n_room_types')} ok={zk.get('ok')} "
            f"(价=美团×0.5；核对 zhukeyun calendar "
            f"mismatch={v.get('n_mismatch', 'n/a')})"
        )
        if zk.get('failures'):
            lines.append(f'  微店同步失败: {zk["failures"]}')
        tt = zk.get('tiktok_sync') or {}
        if tt and not tt.get('skipped'):
            tv = tt.get('verify') or {}
            lines.append(
                f"抖音(tiktok)同价同步: 格数={tt.get('n_cells')} "
                f"房型={tt.get('n_room_types')} ok={tt.get('ok')} "
                f"(价=微店卖价，非美团原价；核对 tiktok calendar "
                f"mismatch={tv.get('n_mismatch', 'n/a')})"
            )
            if tt.get('failures') or tv.get('mismatch'):
                lines.append(
                    f"  抖音同步失败: failures={tt.get('failures') or []} "
                    f"verify_mismatch={tv.get('n_mismatch')}"
                )
    tt = report.get('tiktok_sync') or {}
    if tt and not tt.get('skipped') and not (zk.get('tiktok_sync') or {}).get('n_cells'):
        tv = tt.get('verify') or {}
        lines.append('')
        lines.append(
            f"抖音(tiktok)同价同步: 格数={tt.get('n_cells')} "
            f"房型={tt.get('n_room_types')} ok={tt.get('ok')} "
            f"(价=微店卖价，非美团原价；核对 tiktok calendar "
            f"mismatch={tv.get('n_mismatch', 'n/a')})"
        )
        if tt.get('failures') or tv.get('mismatch'):
            lines.append(
                f"  抖音同步失败: failures={tt.get('failures') or []} "
                f"verify_mismatch={tv.get('n_mismatch')}"
            )
    if report.get('failures'):
        lines.append('')
        lines.append(f'失败: {report["failures"]}')
    if report.get('skipped_has_orders') or (report.get('hourly_stats') or {}).get('skipped_has_orders'):
        n = report.get('skipped_has_orders') or report['hourly_stats']['skipped_has_orders']
        lines.append(f'跳过(有订单格): {n}')
    lines.append('')
    lines.append('（直发 operator@example.com；微信为优先通道；成功写价且读回核对后才发；微店随美团半价同步）')
    return '\n'.join(lines)


def notify_price_changes(report: dict, trigger: str | None = None) -> dict:
    """有实际改价时通知。返回写入报告的 notify 块。

    {
      "wechat": {ok, channel, msgid?, error?, skipped?, reason?},
      "email_body": "...",
      "trigger": "跨档|定时|周更",
      "ts": "..."
    }
    """
    label = resolve_trigger(report, trigger)
    email_body = format_email_body(report, trigger=label)
    out: dict[str, Any] = {
        'trigger': label,
        'email_body': email_body,
        'ts': _now_ts(),
    }

    changes = extract_changes(report)
    if not changes:
        out['wechat'] = {
            'ok': True,
            'channel': 'wechat',
            'skipped': True,
            'reason': '无变更，跳过微信通知',
        }
        return out

    cfg, skip = load_wechat_config()
    if skip:
        out['wechat'] = {
            'ok': True,
            'channel': 'wechat',
            'skipped': True,
            'reason': skip,
        }
        return out

    field_batches = summarize_changes(changes, label)
    results = []
    last_ok = None
    for fields in field_batches:
        data = build_template_data(fields)
        res = send_wechat_template(cfg, data)
        results.append(res)
        last_ok = res
        if not res.get('ok'):
            # 一条失败不阻断后续；汇总到 error
            pass

    if len(results) == 1:
        out['wechat'] = results[0]
    else:
        ok_all = all(r.get('ok') for r in results)
        msgids = [r.get('msgid') for r in results if r.get('msgid')]
        errors = [r.get('error') for r in results if not r.get('ok')]
        out['wechat'] = {
            'ok': ok_all,
            'channel': 'wechat',
            'msgid': msgids[0] if len(msgids) == 1 else msgids or None,
            'error': '; '.join(errors) if errors else None,
            'n_messages': len(results),
        }
    if last_ok and last_ok.get('ok') is False and out['wechat'].get('ok') is False:
        # 确保有 error
        out['wechat'].setdefault('error', last_ok.get('error'))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description='百居易改价微信/邮件通知')
    ap.add_argument('--test', action='store_true', help='发一条测试模板消息')
    ap.add_argument('--from-report', help='从报告 JSON 通知（相对 automation/ 或绝对路径）')
    ap.add_argument('--trigger', help='覆盖触发原因：跨档/定时/周更')
    args = ap.parse_args()

    if args.test:
        cfg, skip = load_wechat_config()
        if skip:
            result = {
                'ok': True,
                'channel': 'wechat',
                'skipped': True,
                'reason': skip,
                'hint': '填好 wechat-oa.json 后再 --test；勿把凭证写进仓库',
            }
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        fake = {
            'ok': True,
            'empty_change': False,
            'date': datetime.now().strftime('%Y-%m-%d'),
            'mode': 'scheduled',
            'changes': [{
                'rt': '电竞大床', 'action': 'UP', 'P_cur': 288, 'P_new': 318,
                'rho': 0.33, 'tier': 'le_0.50',
            }],
            'ts': _now_ts(),
        }
        notify = notify_price_changes(fake, trigger=args.trigger or '测试')
        print(json.dumps(notify, ensure_ascii=False, indent=2))
        return 0 if notify.get('wechat', {}).get('ok') or notify.get('wechat', {}).get('skipped') else 1

    if args.from_report:
        path = Path(args.from_report)
        if not path.is_absolute():
            path = AUTOMATION_DIR / path
        if not path.exists():
            print(json.dumps({'ok': False, 'error': f'报告不存在: {path}'}, ensure_ascii=False))
            return 1
        report = json.loads(path.read_text())
        changes = extract_changes(report)
        if not changes:
            notify = {
                'trigger': resolve_trigger(report, args.trigger),
                'email_body': format_email_body(report, trigger=args.trigger),
                'wechat': {
                    'ok': True, 'channel': 'wechat', 'skipped': True,
                    'reason': '报告无变更，跳过微信',
                },
                'ts': _now_ts(),
            }
        else:
            notify = notify_price_changes(report, trigger=args.trigger)
        report['notify'] = notify
        # 写回报告（便于 routine 读 email_body）
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps(notify, ensure_ascii=False, indent=2))
        return 0

    ap.print_help()
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
