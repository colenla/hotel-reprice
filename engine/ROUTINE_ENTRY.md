# Routine 接管要点（父代理 CreateRoutine / UpdateRoutine；本目录不自行调度）

用户已授权开启持续性进单调价与每天 08:00 自动改价。日期执行窗口已全部开放（pt77u）；所有有效入住日期适用，其他安全/定价规则不变。

## 已有只读（勿改写价）
| 用途 | 命令 | 建议 cron |
|------|------|-----------|
| 订单监测 | `./order-monitor/bin/run_order_monitor.sh` | `*/5 * * * *` Asia/Shanghai |
| 9/18 只读对账 | （现有 platform routine，保持 readonly） | 约 09:00 / 18:00 |

## 新：早上 08:00 写价（需先有 LLM 产物）
```bash
ARTIFACT_JSON=/path/to/morning_artifact.json \
  ./engine/bin/run_morning_live.sh
# 或: run_morning_live.sh /path/to/artifact.json [AS_OF]
```
- 建议 cron：`0 8 * * *` Asia/Shanghai（含周末）
- **所有入住日期**：不再因旧22–30窗口跳过；缺LLM产物或具体日期策略/月锚数据仍明确拒绝，不捏造。
- 无产物 / 校验失败：exit 5，不 POST

## 新：进单写价（监测有变化后）
```bash
./engine/bin/run_on_order_live.sh \
  /path/to/event.json /path/to/artifact.json
```
- 编排：只读监测 exit 1 → 生成 event + 调大模型出产物 → 本脚本 `--live`
- 取消：不降价（exit 0）
- 保护：次日 08:00 Asia/Shanghai

## 退出码
| code | 含义 | UX |
|------|------|----|
| 0 | 无写或跳过（窗外/取消/已在目标） | 寂静 |
| 1 | 已写入渠道 | 可通知 |
| 2 | 鉴权 | 告警 |
| 3 | API/网络 | 告警 |
| 4 | 写后核对/写失败 | 告警 |
| 5 | 缺产物/历史/锁/状态 | 告警 |

## 门控
- 校验通过的 LLM 产物 + `write_allowed`（live 时）
- 总策略版本 `2026-11-19-t30-user`
- 禁公式代填；禁住客云/微店/库存/限制
- `|Δ| < 20` 跳过；美团/携程写 P，抖音 `round(P/2)`
- dry-run 入口仍可用：`run_morning_dry.sh` / `run_on_order_dry.sh` / `live_*_write.py` 不加 `--live`

## 父代理注意
- **不要**让本执行器在无 LLM 产物时自行发明价格
- 早上 routine 建议两段：先出产物，再 `run_morning_live.sh`
- 本包**未**调用 UpdateRoutine

详见 `docs/DATE_SCOPE_OPEN_20261120.md`。本地提示文档不代表平台routine已更新。
