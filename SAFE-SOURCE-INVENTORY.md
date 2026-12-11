# Hostex 改价系统 — 去敏源码与文档包（2026-12-05）

生成时间：2026-12-05 Asia/Shanghai。  
供上传到**私有 GitHub 仓库**。本任务**未**执行 `git push`，也未创建远程仓库。

## 相对 2026-11-21 去敏包的主要变化

上一份：`/workspace/deliverables/hostex-reprice-source-safe-20261121/`。  
本目录在其结构上对照 12 月现网（`hostex-auto-reprice-2230` / `hostex-order-monitor` / `wechat-notify` 等）补齐并去敏：

- 早间窗：当天恢复月度基本盘 + 未来 2～3 天换量阶梯（`MORNING_FUTURE_DAYS`）
- 进单保护按**入住夜**到该夜次日 08:00
- 超团 listing 统一跳过写价/核验（配置化占位符，无真实 id）
- 微店完整包门控、ack/handoff 状态、`weidian_publish_enabled`
- 写回恢复 / manual review 辅助库与单测
- listing-comparable 诊断口径（合同应得 ≠ 挂牌 P）
- 微信默认箱子直连 WebSocket（示例网关 `127.0.0.1`，无真实 IP / wxid）
- 用户手册 + 开发手册重写；README 导航；现行运营口径写入文档
- 已知限制写明：保护窗会挡「换量低价涨回基本盘」（本包不改该门控实现）

## 去敏做法

- 去掉 token、真实路径、公网 IP、批次指纹、现网 inbox 绝对路径
- listing / 房型数字 id / 超团 id → 占位符或 example 配置加载
- 硬编码绝对路径 → 仓库相对路径 + 环境变量
- 运行时 `state/` `logs/` `outbox/` `sent/` 与 handoff 私信不纳入
- 配置只留 `.example`；`.gitignore` 覆盖常见实物文件名

## 包含

见 `FILE-LIST.txt`（约 313 个文件）。主要分组与 README 结构树一致。

## 未纳入

- Access Token、微信 `to_wxid`、webhook secret、代理调用令牌、SSH 私钥  
- 真实订单、客人、房源编号、官方日历观察、现网账本与保护窗窗口  
- 门店实际挂牌与进单事件 ID  
- 未落地的模型供应商 SDK  

## 推仓

1. 用户提供**空的私有 GitHub 仓库 URL**。  
2. 父级在干净工作区 init / 扫描后推送。  
3. 本包与本次任务均不 `git push`、不建远程。
