# 交付说明 — hostex-reprice-source-safe-20261205

- **新包路径**：`/workspace/deliverables/hostex-reprice-source-safe-20261205/`  
- **未覆盖**旧包：`/workspace/deliverables/hostex-reprice-source-safe-20261121/`  
- **本任务未**：git push、建远程、写价、启定时、POST Hostex/VPS、发微信、转交微店。父级拿到空私有仓 URL 后自行推送。

## 相对 11/21 包的主要变化

1. 对照 12 月现网同步引擎 / 监测 / 微信，并去敏。  
2. 早间窗：当天抬回月度基本盘 + 未来 2～3 天换量阶梯；保护按入住夜到次日 08:00。  
3. 超团 listing 配置化跳过；微店完整包 / ack / handoff；写回恢复库。  
4. 微信默认箱子直连 WebSocket（示例 `127.0.0.1`）。  
5. **重写** `docs/USER_MANUAL.md`、`docs/DEVELOPER.md`；更新 README 导航与其它 docs、`.env.example`。  
6. 写明已知限制：保护窗会挡「换量低价涨回基本盘」（本包不改门控实现）。  
7. listing-comparable / 合同应得诊断口径：不得与挂牌 P 直接比较。

## 手册路径

| 文档 | 路径 |
|---|---|
| 用户手册 | `docs/USER_MANUAL.md` |
| 开发手册 | `docs/DEVELOPER.md` |
| 最简配置 | `docs/USER_SETUP.md` |
| 导航 | `README.md` |

## 测试结果（`./scripts/run_offline_tests.sh`，2026-12-05）

| 组件 | 结果 |
|---|---|
| policy-skeleton | OK（18） |
| engine | OK（200，**skipped=24**） |
| order-monitor | OK（31） |
| wechat-notify | OK（27） |
| pricing-transport | OK（13） |
| node proxy/webhook/bridge | OK |

**跳过原因（已知，按实）**：无 jsonschema/referencing 与外部 reverify 合同树；无现网 llm_propose / 270 报价 / listing_comparable 实数 CSV；部分 manual_review 收口用例依赖真实 listing tail；个别需策略账本月度底的保护窗 CLI 用例。核心规则、写价门控、监测、微店完整包、微信离线与 Node 组件均已跑通。

## 扫描

见 `SCAN-REPORT.md`：**干净**（仅测试网段 IP / 示例占位 / 单测假密钥）。

## 仍缺什么

1. 用户提供的**空私有 GitHub 仓库 URL**（由父级推送）。  
2. 使用者自己的 token、listing 映射、超团列表、历史 CSV、决策产物流水线（仓库无模型 SDK）。  
3. 若要跑被 skip 的 reverify schema / identity 用例：另备合同树 + `jsonschema`/`referencing`。  
4. 现网例程 / cron 不在本包内注册，需实施方按手册自行调度。
