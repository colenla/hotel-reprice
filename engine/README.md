> 去敏包内的引擎说明。默认 dry-run；无密钥与真实 listing。
> 总览见仓库根 `README.md`、`docs/DEVELOPER.md`、`docs/USER_MANUAL.md`。
> `legacy/` 与旧公式路径默认不用于现网写价。

# 自动改价引擎（日期执行限制已取消）

确认规则见 `docs/00_CONFIRMED_EXEC_RULES_1510.md`。  
**未上线自动写价。** 渠道 POST 不在本目录执行器内。

## 入口
| 脚本 | 作用 |
|------|------|
| `bin/morning_recompute.py` | 08:00 历史重算 dry-run |
| `bin/on_order_decide.py` | 进单/改期/取消决策 dry-run |
| `bin/preview_readonly_2230.py` | GET 余房 + 脱敏预览 |
| `bin/run_morning_dry.sh` / `run_on_order_dry.sh` | routine 包装 |

## 状态
- `state/strategy_ledger_v1.json` — 策略执行价版本化（冻表种子）
- `state/protection_windows.json` — 进单保护至次日 08:00

只读监测与 9/18 只读对账：**不改动**。

## Live 执行器（用户 15:28 开启授权；父代理挂 routine）
- `bin/live_morning_write.py` / `bin/run_morning_live.sh`
- `bin/live_on_order_write.py` / `bin/run_on_order_live.sh`
- 详见 `ROUTINE_ENTRY.md`
- 默认 dry-run；`--live` 才可能 POST；本执行器交付轮次不做真实试写
- 窗外日期（如 11/20–21 的「当天」）跳过写入 exit 0

最新范围授权与数据/事务边界：`docs/DATE_SCOPE_OPEN_20261120.md`；目录名2230只是历史名称。
