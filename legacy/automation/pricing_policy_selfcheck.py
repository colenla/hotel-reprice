#!/usr/bin/env python3
"""总则自检：打印关键常量/行为是否对齐（不写价）。"""
from __future__ import annotations
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import reasoning_overlay as ro
import same_day_reprice as sd
from hostex_pricing_lib import OVERRIDES_PATH

checks = []

def ok(name, cond, detail=''):
    checks.append({'name': name, 'ok': bool(cond), 'detail': detail})
    print(('OK ' if cond else 'FAIL'), name, detail)

ok('overlay bounds', ro.DELTA_MIN_PCT==0.03 and ro.DELTA_MAX_UP_PCT==0.12 and ro.DELTA_MAX_DOWN_PCT==0.18,
   f'min={ro.DELTA_MIN_PCT} up={ro.DELTA_MAX_UP_PCT} down={ro.DELTA_MAX_DOWN_PCT}')
ok('soft floors present', all(rt in sd.SOFT_FLOOR_TODAY for rt in
    ['电竞大床','电竞双人','电竞四人','电竞单人','豪华单人','豪华浴缸','商务大床','商务双床']))
# ban negative same_day: simulate by checking source
src = Path('reasoning_overlay.py').read_text()
ok('d0 ban fill down in overlay', '当天禁填量负向' in src)
ok('morning planner exists', hasattr(sd, 'plan_morning_d1_d2'))
ok('evening slot helper', hasattr(sd, 'is_evening_slot'))
ok('DOWN only H<=4', 'H <= 4' in Path('same_day_reprice.py').read_text() and
   'rem_3plus' in Path('same_day_reprice.py').read_text())
wf = Path('weekly_forward_reprice.py').read_text()
ok('weekly refuses dta<1', 'dta' in wf and '< 1' in wf)
ok('monthly script exists', Path('monthly_base_review.py').exists())
ok('overrides file', OVERRIDES_PATH.exists())
readme = Path('README.md').read_text()
ok('readme cancel 13', '取消 13' in readme or '已取消 13' in readme or '取消13' in readme)
ok('readme 9+18', '9:00' in readme and '18:00' in readme)
import far_lead_promo as flp
ok('far_lead_promo module', hasattr(flp, 'apply_far_promo') and hasattr(flp, 'compute_p_promo'))
ok('far promo dta band', flp.DTA_LO==3 and flp.DTA_HI==7)
ok('far promo pct weak/guard', flp.promo_pct_for_rt('电竞单人')==-0.08 and flp.promo_pct_for_rt('电竞大床')==-0.04)
ok('far promo holiday set', '2026-10-01' in flp.CN_LEGAL_HOLIDAYS and '2026-10-06' in flp.CN_LEGAL_HOLIDAYS)
ok('readme 促远量', '促远量' in readme and 'far_lead_promo' in readme)
ok('weekly hooks far promo', 'far_lead_promo' in wf and 'apply_far_promo' in wf)
unit = flp.selfcheck_unit()
ok('far promo unit', unit.get('ok'), str(unit.get('fails')))

failed = [c for c in checks if not c['ok']]
print(json.dumps({'ok': not failed, 'n_fail': len(failed), 'fails': failed}, ensure_ascii=False))
raise SystemExit(0 if not failed else 2)
