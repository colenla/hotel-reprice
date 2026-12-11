# Routine 提示词草案：每月1日调基础价（Asia/Shanghai）

**建议 schedule：** `CRON_TZ=Asia/Shanghai 20 8 1 * *`（每月1日 08:20）

**注意：** 执行者环境若无 UpdateRoutine 工具，由主会话用本提示创建/更新 routine。

## Prompt（意图，勿写死 MCP schema）

今天是 Asia/Shanghai 的每月1日基价审阅日。按《百居易电竞酒店调价总则》第4条：

1. 运行 `legacy/automation/monthly_base_review.py`（先 propose；若上月节奏偏离日均到手约2500超过约5%，再 `--apply` 合并到 `base_price_overrides.json`）。
2. 对照上月卖房到手（储值不算）与月目标约70000、日均约2500，说明建议的 base_mult 与原因。
3. 不要改当天(D+0)地板价；不要在本 routine 里对 D+0 做填量砍价。
4. 有实质建议或已 apply 时，用 Gmail **直接发送**详情到 operator@example.com（用户永久授权直发，禁止草稿卡）。无变化可安静不发。
5. 把一句话结论发到本聊天给用户。

结果接收：用户本人（本聊天）+ 有改动时邮件 operator@example.com。无新内容时安静结束。
