# 离线测试

在任意有 Node ≥18 的机器上（含本 Bot 盒）：

```bash
cd /path/to/keyi-hostex-order-webhook-receiver-20261119
node tests/test_receiver.mjs
```

覆盖：密钥校验、非目标路径硬拒绝、非订单事件 2xx 忽略、快速 ACK、`event_id` 去重、队列产物无额外 PII 字段。

不访问公网，不读真实令牌文件。
