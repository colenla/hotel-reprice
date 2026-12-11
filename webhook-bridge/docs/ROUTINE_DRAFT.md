# 父代理创建用 — 进单 webhook 唤醒 routine（草稿）

**本文件不创建 routine。** 父代理用 UpdateRoutine / CreateRoutine。

## Trigger（不要同时传 schedule）

```json
{ "type": "webhook" }
```

## Saved prompt（意图文案，勿写死 MCP schema）

当被 webhook 事件唤醒时：

1. 读取本次唤醒附带的 webhook 事件正文（JSON）。
2. 若 `synthetic=true` 或 `dry_run_only=true`：只做连通性确认与只读/dry-run；**禁止任何写价、禁止改库存、禁止改 Hostex webhook**；用一两句向用户汇报后结束。
3. 若为真实订单信号（`reservation_created` / `reservation_updated` / `reservation_cancelled`）：
   - 用 `event_id` 去重；已处理则安静结束。
   - 按官方薄载荷，自行查询当前订单详情（只读）。
   - 映射为进单事件后，走现有进单 LLM 决策；**价格必须来自校验通过的 LLM 产物**，禁止公式代填。
   - 写价仅限已授权日期窗 **2026-11-22 至 2026-11-30**；取消**不**自动降价；其余策略与现网一致。
   - 5 分钟订单轮询是永久兜底，不要关掉。
4. 有实际上渠道写入时再通知用户；无变化可保持安静。
5. 结果接收方：本聊天的用户。无新事时不要刷屏。

## 建议名

`Hostex 进单 webhook 唤醒（改价）`

## 验证顺序

1. 先合成事件（dry_run_only）确认能唤醒且不写价。  
2. 再等真实新单或继续依赖 5 分钟轮询。  
3. **未完成合成验证前，不得宣称秒级全链路完成。**
