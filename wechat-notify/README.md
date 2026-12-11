> 去敏包内说明。默认直连本地 WebSocket 示例网关；不自动补发历史队列；无真实 `to_wxid`。
> 总览见仓库根文档。

# wechat-notify（Colen）

改价/进单用户可见结果 → 默认由 box 直连 `ws://127.0.0.1:18080/`（type 1000 然后 3001）发微信。

- 目标：`colen-target.json`（0600），源码与日志不写 to_wxid
- 写价器调用 `lib.writer_hook`（失败不影响主路径）；成功移入 `sent/`，失败留在 `outbox/`
- 地址见 `gateway.json` 或 `WECHAT_NOTIFY_WS_URL` 等；`WECHAT_NOTIFY_PREPARE_ONLY=1` 只组装不发送
- 直连失败时的兜底仍是用户电脑 staging PS1；见 `HANDOFF.md` / `ROUTINE_PROMPT_PATCHES.md`
- 离线测试：`python3 tests/test_notify_offline.py` 与 `python3 tests/test_direct_ws.py`
