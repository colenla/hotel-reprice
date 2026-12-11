# 敏感信息扫描报告（2026-12-05 Asia/Shanghai）

扫描范围：`/workspace/deliverables/hostex-reprice-source-safe-20261205/` 全树（不含本报告自身的历史比对）。

## 结论

**干净，可放入私有 GitHub 仓库。**  
未发现 Hostex Access Token、填好的 `.env`、真实订单/住客、真实 listing / 超团数字 id、真实微信 `wxid`、现网公网 IP、VPS 账号、策略账本或保护窗窗口实物。

## 扫描项

| 类别 | 结果 |
|---|---|
| `/workspace/.private` 现网路径 | 无残留 |
| `agent-data/secrets` | 无残留 |
| 真实超团 / listing 长数字 id（如原 10 位房源号） | 已替换为 `LISTING_*` / 配置加载占位符 |
| 微店房型数字 id `20571x` | 已改为 example `1001`–`1008` 或由映射文件加载 |
| 批次指纹 / contentSha256 现网值 | 已改为 `strategy-EXAMPLE-*` 占位 |
| 微信 `to_wxid` 真值 | 无；示例为 `YOUR_WXID_DO_NOT_COMMIT` / `wxid_EXAMPLE_DO_NOT_USE` |
| 公网 IPv4 | 无现网 IP；测试中仅有文档用 TEST-NET / 实验室地址（见下） |
| 填好的 `.env` / `config/secrets/*` 实物 | 未纳入（gitignore） |

## 有意保留的非机密命中（可忽略）

1. `wechat-notify/tests/test_direct_ws.py`：`10.0.0.2`、`192.0.2.1`（RFC 测试网段，用于网关解析单测）。  
2. `config/wechat-target.example.json`：字段 `to_wxid` 值为 `YOUR_WXID_DO_NOT_COMMIT`。  
3. `legacy/automation/tests/test_webhook_isolated.py`、`webhook-receiver/tests/test_receiver.mjs`：字面量 `test-secret-*`（单测假密钥）。  
4. 文档与代码中的字段名 `to_wxid`、`Bearer` 头形状说明（无真实密钥）。  
5. 测试夹具中的中文房型名字符串（键名，不是 listing 编号）。

## 推仓前建议再做

```bash
# 在即将 git add 的工作区
rg -n 'wxid_[a-zA-Z0-9]{6,}|/workspace/\.private|hostex-access-token|BEGIN (RSA |OPENSSH )?PRIVATE' .
# 确认未跟踪：.env、config/listing_map.json、config/secrets/**
```

本次任务**未** `git init` / `git push` / 创建远程。
