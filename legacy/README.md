# 遗留脚本（2026-11-19 之前）

`automation/` 与 `fast-ops/` 来自 2026-11-18 去敏快照：当天/远期公式改价、推理 overlay、旧 webhook 中继、旧通知。

**不要把本目录当作当前写价路径。** 当前路径是仓库根下的 `engine/` + `order-monitor/` + `policy-skeleton/`。

特别说明：

- 旧脚本中的住客云（zhukeyun）半价同步 **已停用**，不得再对住客云写价。
- 个人邮箱与 smee 频道等已替换为占位符。
- 旧 API 基址可能仍写 `https://api.hostex.io/v3`；现网中国区请优先使用 `https://api.myhostex.com/v3`。
- 仅供阅读、对照和隔离单测，不要启用其中的 supervisor / 定时写价。
