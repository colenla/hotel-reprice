# 父代理 routine 最小提示差异（执行器不改 routines）

## 已在本机脚本启用（无需改 routine 亦可生效）
- 进单 writer：API 全成功后做官方日历回读；回读失败不 mark-done、不落账、不重 POST 已成功渠道
- 阶段耗时写入 summary.phases
- 落账成功后原子发布到 `./var/ministore-inbox/current` + outbox 信号
- ACK 只读判别 + 安全清 pending：`bin/weidian_ack_status.py` / `bin/weidian_ack_clear_pending.py`（默认 dry-run）

## 建议父代理增补（可选，最小）
1. **进单 drain 成功后**（writer exit 1）：读取  
   `./var/ministore-inbox/outbox/latest_event.json`  
   若存在且 `PENDING_DELIVERY` 在，通知/转交酒店微店「源有更新」；**不要**本侧推 VPS。
2. **早晨 / 人工 live 成功后**同检 outbox（脚本已尝试自动 publish；routine 可作兜底再跑  
   `bin/publish_weidian_inbox.py --trigger morning_routine`）。
3. **投递 ACK 轮询（新增，只读）**：每次 inbox 相关 wake / 定期兜底：
   ```
   cd ./engine
   python3 bin/weidian_ack_status.py
   # 仅当 summaryDecision=clearable 且 best.wouldClearPending=true 时：
   python3 bin/weidian_ack_clear_pending.py --apply
   ```
   - 识别新 ACK：`outbox/acks/<batch>.json`（`payloadFileSha256`/`payloadHash`、`vpsWritten`、`readbackMatched`=bool、`already_applied`+`deliveredAt`=null 用 `ackedAt`/`verifiedAt`）
   - 兼容旧：`delivery/acks/<batch>.json`（`payloadSha256`、整型 `readbackMatched`=格数）
   - **禁止**：把 bool true 当计数 1；字段不足当成功；旧 ACK 清掉新 PENDING；失败/未知清 pending；续 TTL；改策略源；本侧 POST VPS
4. **不要**把 LLM 2–3 分钟说成代码可消；若要缩短「发现延迟」，需另议轮询/webhook wake 间隔（本次未改 webhook/注册）。
5. mark-done 仍要求成功 receipt；exit 4（写失败或回读失败）保持 prepared，勿 mark-done。

## 未宣称
无新真实进单 → **无实测提速**；微店运输仍卡在对方 SSH/python3.11 修复 → **不能报持续闭环**；88 格一次性补全已成功，不等于自动同步打通。

## 复核续期（本地 CLI，READY 默认关闭）
- 绑定期身份：`python3 bin/weidian_reverify_bind.py`（必须同时看到 `sourceGeneratedAt` 与 `vpsGeneratedAt`，缺 VPS 原生成时间 fail closed；禁止把 22:56:41 当成 22:55:40）
- 官方只读核价：`python3 bin/weidian_reverify_official.py --out <独立目录>`（禁止写晨间日志；不 POST 渠道价/VPS）
- 落盘但不 READY：`python3 bin/weidian_reverify_publish.py --run-dir <上一步 out>`（`--write-ready` 在契约定稿前被拒绝）
- ACK：`python3 bin/weidian_reverify_ack_status.py`；仅 clearable 时再 `--clear --apply`
- `validUntil` = 真实 `verifiedAt` + 最多 60 分钟，禁止 now+60
- 新 ledger version 即使同价也不得绑旧 VPS batch；先正常推价（需队友 source-identity-aware 去重）
- 不要把兼容包文件 sha 与 VPS DB `payload_hash` 硬比
- 08:29:45 样本与任何未 READY 包都不要自动投递
