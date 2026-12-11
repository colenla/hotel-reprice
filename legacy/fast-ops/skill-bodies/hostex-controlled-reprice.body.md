# Hostex 受控跑价（默认只预览）

## When
用户要「先预览再写」「跑一下今天/小时扫/周更看看会改什么」「dry-run 改价」等。

## Discover local config
读 `legacy/fast-ops/config.json`。决策逻辑仍来自现有 `automation_dir` 脚本，但**禁止直接执行**那些脚本的 `--dry-run` 当作安全预览。

## Critical safety（先读）
源码确认：`same_day_reprice.py --dry-run` **不写价、不写 same_day_state**，但仍覆盖 `last_same_day_report.json`。  
`weekly_forward_reprice.py --dry-run` 不写价、促远量 dry-run 不写 `far_promo_state`，但仍覆盖 `last_weekly_report.json` / `last_hourly_forward_report.json`，且周更还会写 `week_prices_auto_*.json`。  
因此预览**必须**用：

```bash
python3 legacy/fast-ops/controlled_reprice_preview.py --mode same_day
python3 legacy/fast-ops/controlled_reprice_preview.py --mode same_day --on-order
python3 legacy/fast-ops/controlled_reprice_preview.py --mode hourly
python3 legacy/fast-ops/controlled_reprice_preview.py --mode weekly
```

该预览器强制 `--dry-run`，把报告重定向到 `fast-ops/out/preview_*.json`，并拦截 state / `write_prices` / 通知实发。

## Policy boundaries（不可改口）
- Asia/Shanghai
- **D+1/D+2**：以前一日 9 点已落地价格为锚；有界下修 ≤18%、上修 ≤12%；相对变动 &lt;3% 或差 ≤10 元不动（与现网 overlay/小时扫一致）
- **D+0**：不填量降价；有房保持转化（地板/稀缺逻辑走现脚本）
- 微店 zhukeyun = 美团 ×0.5；**Hostex 写回/读回门闩**，不以 OTA 滞后为准
- 同入住日滚动**不得重置**；**不要**替用户开启促远量或修 `rem_0`
- 月 7 万只算卖房到手（本技能预览改价，不重算储值）

## Default inputs
- `--mode same_day|hourly|weekly`（必填）
- same_day 可选 `--date`、`--on-order`
- hourly/weekly 可选 `--as-of`
- 永远预览；本预览器**无写价开关**

## Output
- stdout JSON：`n_changes` / `empty_change` / `report_path` / `audit.redirected_writes` / `dry_run_flag_in_report`
- 报告在 `fast-ops/out/preview_same_day_report.json` 等
- 向用户用中文摘要拟改格（房型、日期、现价→拟定价、触发源），标明「未写入」

## Write gate（生产写价 — 仅当用户本轮明确要求）
同时满足才可考虑调用**现有生产脚本**（非本预览器）：
1. 本轮有**新鲜预览**报告，且用户确认的范围与预览一致（日期/房型/模式）
2. 用户**明确说写入/执行写价**（「预览」「看看」「dry-run」不算）
3. 重读预览快照：未过期、拟写入列表未空、与当前 live 差仍合理
4. 写后以 Hostex PMS 写回为准核对；再按现网逻辑半价同步（若走生产脚本自带路径）
5. **本技能执行会话若任务声明禁止写价，则停在预览**

失败即止：预览失败、快照过期、范围不清、用户未点名写入、拦截到意外写盘 → **不写**。

## Verify（每次预览后）
- `dry_run_flag_in_report == true`
- `audit.blocked_writes` 为空；生产 `last_*_report.json` / `*_state.json` / `week_prices_auto_*.json` mtime 不变
- `write_prices` 未被调用（`blocked_api` 无实写成功项）
- 未发邮件、未 flush webhook

## Do not
- 不要为了「方便」直接跑 `legacy/automation/* --dry-run`
- 不要在共享技能里写死收件人/token
- 不要擅自开促远量或改 rem 基线
