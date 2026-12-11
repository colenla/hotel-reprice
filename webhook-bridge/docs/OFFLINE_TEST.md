# 离线测试

```bash
cd /path/to/keyi-hostex-order-webhook-bridge-20261119
node tests/test_bridge.mjs
```

覆盖：最小 wake 体、合成强制 dry_run_only、Bearer 头形状、入队转发与去重、DRY_HTTP 无网、bot adapter 拒绝写价标记。

可选本机 dry 排空：

```bash
export ORDER_EVENT_QUEUE_DIR=/tmp/keyi-q
export ORDER_WAKE_DRY_HTTP=1
export ORDER_WAKE_ONCE=1
node tools/inject-synthetic-queue.mjs
node src/queue-to-platform-worker.mjs
```
