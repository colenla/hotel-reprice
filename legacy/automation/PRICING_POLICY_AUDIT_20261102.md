# 调价总则全面审计 · 2026-11-02 Asia/Shanghai

## 不符合点（审计时）→ 已改

1. **相对现价 &lt;3% 仍可能按绝对差写 D+1/D+2** → `plan_morning_d1_d2` 改为 rel&lt;3% 或差≤10 跳过。
2. **文档/README 仍写 9/13/18** → 改为仅 **9:00 + 18:00**（取消13）；策略 md 同步。
3. **`apply_reasoning_writes --today` 未夹地板、可填量砍** → 接入 `apply_d0_floor` + 禁非 UP 降价。
4. **周更/小时扫未硬拒绝 dta&lt;1** → 增加 continue 守卫（窗口本已从明天起）。
5. **每月1日基价无执行入口** → 新增 `monthly_base_review.py` + `base_price_overrides.json` 钩入 `compute_forward_price`；routine 提示词见 `routines/monthly_base_price.prompt.md`（执行者无 UpdateRoutine，需主会话创建）。
6. **overlay 当天负向填量** → 已在前轮禁止（保留）。
7. **SOFT_FLOOR / DOWN 仅 H≤4** → 已在前轮对齐（保留）。

## 自检

`python3 pricing_policy_selfcheck.py` → ok。
`same_day_reprice.py --dry-run --force-morning` → morning_slot=true。
`weekly_forward_reprice.py --hourly --dry-run` → range 自明天起。
`same_day_reprice.py --dry-run --on-order` → 无跨档则 empty。

## 待主会话

用 `routines/monthly_base_price.prompt.md` 创建 routine：`CRON_TZ=Asia/Shanghai 20 8 1 * *`。
确认线上 routine「当天改价 Hostex」已取消 13:00、仅 9 与 18。
