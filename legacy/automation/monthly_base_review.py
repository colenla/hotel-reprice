#!/usr/bin/env python3
"""每月1日：回顾上月卖房到手 vs 月目标70000 / 日均约2500，提出基价锚调整。

默认 --propose：只写报告 + 建议写入 base_price_overrides.json.proposed
加 --apply：把建议合并进 base_price_overrides.json（影响 compute_forward_price）
加 --email：Gmail 直发 operator@example.com（需外部调用 connector；本脚本只产出 email_body）

用法:
  python3 monthly_base_review.py              # propose for next month
  python3 monthly_base_review.py --apply
  python3 monthly_base_review.py --as-of 2026-12-01
"""
from __future__ import annotations
import argparse, json, statistics
from datetime import datetime, date, timedelta
from pathlib import Path
from hostex_pricing_lib import DATA, load_room_caps, OVERRIDES_PATH, load_base_overrides

OUT = Path(__file__).resolve().parent / 'last_monthly_base_review.json'
PROPOSED = Path(__file__).resolve().parent / 'base_price_overrides.proposed.json'
MONTHLY_TARGET = 70000.0
DAILY_TARGET = 2500.0


def prev_month_range(as_of: date) -> tuple[str, str, str]:
    first = as_of.replace(day=1)
    last_prev = first - timedelta(days=1)
    first_prev = last_prev.replace(day=1)
    return first_prev.isoformat(), last_prev.isoformat(), last_prev.strftime('%Y-%m')


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--as-of', help='审阅日 YYYY-MM-DD，默认今天')
    ap.add_argument('--apply', action='store_true', help='合并建议到 base_price_overrides.json')
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()
    now = datetime.now()
    as_of = datetime.strptime(args.as_of, '%Y-%m-%d').date() if args.as_of else now.date()
    start, end, ym = prev_month_range(as_of)
    next_ym = as_of.strftime('%Y-%m')

    rev_path = DATA / 'daily_revenue_full.json'
    rows = json.loads(rev_path.read_text()) if rev_path.exists() else []
    month_rows = [r for r in rows if start <= str(r.get('date', '')) <= end]
    nets = [float(r.get('revenue_net_到手') or 0) for r in month_rows]
    solds = [int(r.get('rooms_sold') or 0) for r in month_rows]
    mtd = sum(nets)
    nights = len(nets)
    avg = (mtd / nights) if nights else None
    pace = (avg / DAILY_TARGET - 1.0) if avg else None

    # 建议乘数：相对日均目标的温和调整，夹在 0.92–1.08
    if pace is None:
        mult = 1.0
        reason = '无上月收入数据，维持乘数 1.0'
    elif pace < -0.12:
        mult = 0.96
        reason = f'上月日均到手{avg:.0f}低于2500逾12%→基价略降促远期锁量'
    elif pace < -0.05:
        mult = 0.98
        reason = f'上月日均到手{avg:.0f}略低于2500→基价微降'
    elif pace > 0.12:
        mult = 1.05
        reason = f'上月日均到手{avg:.0f}高于2500逾12%→基价上收'
    elif pace > 0.05:
        mult = 1.02
        reason = f'上月日均到手{avg:.0f}略高于2500→基价微升'
    else:
        mult = 1.0
        reason = f'上月日均到手{avg:.0f}贴近2500→基价不动'

    caps = load_room_caps()
    proposal = {
        next_ym: {
            rt: {'base_mult': mult, 'note': reason}
            for rt in caps
        },
        '_meta': {
            'as_of': as_of.isoformat(),
            'reviewed_month': ym,
            'mtd_net': round(mtd, 1),
            'nights': nights,
            'avg_per_night': round(avg, 1) if avg else None,
            'month_target': MONTHLY_TARGET,
            'daily_target': DAILY_TARGET,
            'pace_vs_daily': round(pace, 4) if pace is not None else None,
            'rooms_sold_sum': sum(solds),
            'proposed_mult': mult,
            'reason': reason,
        },
    }
    # strip _meta from applyable month block — keep parallel
    applyable = {next_ym: proposal[next_ym]}

    email_lines = [
        f'【Hostex】每月1日基价审阅 · {as_of.isoformat()} Asia/Shanghai',
        f'回顾月：{ym}  卖房到手合计：{mtd:.0f} / 目标{MONTHLY_TARGET:.0f}',
        f'日均到手：{(avg or 0):.0f} / 目标{DAILY_TARGET:.0f}  pace={pace}',
        f'建议下一月({next_ym}) base_mult={mult}  （{reason}）',
        f'写入文件：{OVERRIDES_PATH}  （--apply 才合并）',
        '说明：乘数作用于 v2 median 基价；9点 D+1/D+2 与周更/小时扫均会读到。',
        '未改当天地板；储值不计入卖房到手。',
    ]
    email_body = '\n'.join(email_lines)

    report = {
        'ok': True,
        'as_of': as_of.isoformat(),
        'reviewed_month': ym,
        'proposal': proposal,
        'email_body': email_body,
        'applied': False,
        'ts': now.strftime('%Y-%m-%d %H:%M:%S Asia/Shanghai'),
    }

    if not args.dry_run:
        PROPOSED.write_text(json.dumps(applyable, ensure_ascii=False, indent=2))
        if args.apply:
            cur = load_base_overrides()
            cur.update(applyable)
            cur['_updated'] = report['ts']
            cur['_reason'] = reason
            OVERRIDES_PATH.write_text(json.dumps(cur, ensure_ascii=False, indent=2))
            report['applied'] = True
        OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2))

    print(json.dumps({
        'ok': True, 'reviewed_month': ym, 'mult': mult, 'avg': avg,
        'mtd': mtd, 'applied': report['applied'], 'reason': reason,
    }, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
