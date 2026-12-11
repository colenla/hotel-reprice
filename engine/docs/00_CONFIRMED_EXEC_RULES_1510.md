# Confirmed execution rules — user 2026-11-19 ~15:10 Asia/Shanghai

Supersedes prior “morning anchor vs on-order take-max directly” misunderstanding.
Does **not** bump MASTER_POLICY_VERSION (still `2026-11-19-t30-user`); this clarifies morning/on-order parameters under that policy.

1. On-order adjustments remain in force until **next calendar day 08:00 Asia/Shanghai**.
2. At 08:00, that stay-date’s sell price is **recomputed by LLM from historical inputs** — do not blindly keep old strategy price, and do not simply paste monthly_anchor.
3. **Take-higher** (`max(P_new, P_current)`) applies **only if** prior bookings caused that room-type’s physical available rooms on that stay-date to **decrease**; if inventory did not decrease, do **not** apply take-higher (use LLM recompute result as-is after validation).
4. Every write requires a validated LLM decision artifact; scripts validate/execute only — **no fixed-formula price invention**.
5. Execution dates: **unrestricted** (pt77u, 2026-11-20 Asia/Shanghai); per-date data and other safety gates remain. Channels: Meituan+Ctrip write `P`; TikTok `round(P/2)`. No zhukeyun/ministore in this engine.
6. Missing history inputs or incomplete artifact → **refuse write**.
7. Ctrip: write sell `P`; calendar readback ~0.88× is net display, not a second sell price.
8. This round: **dry-run only**; no POST; no write routines; `--live` only after user acceptance + explicit enable.

Master policy still highest priority (月7万目标、降未来价不违背进单、改总策略两次确认).

## 2026-11-27 addendum（已写入总则正文，两次独立确认）
9. 次要规则：入住当天应尽量合理提价换取利润。按官方库存和需求由模型判断，不是机械拉满；余房下降（包括手工单占用的官方库存）可以加价，剩 1 间也可以加价。不得覆盖「每次变价由模型算」「当天不降价换量」「不能违背进单调价」；月 7 万不单独作为涨价理由；最小写步仍为 20；往后几天仍可降价换量。`MASTER_POLICY_VERSION` 仍为 `2026-11-19-t30-user`。
