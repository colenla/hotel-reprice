# 基础设施

哪些必须、哪些可选；本包不会替你创建云资源或推 Git。

## 必须

| 组件 | 说明 |
|---|---|
| Hostex / MyHost 账号与 Access Token | 读写官方 API v3 |
| 可出网主机 | Python 3.10+；时钟按 Asia/Shanghai |
| listing 映射文件 | 你自己的渠道 listing |
| 决策产物来源 | 人工或外部大模型流程（**无内置 SDK**） |

## 可选

| 组件 | 目录 | 说明 |
|---|---|---|
| 订单轮询 | `order-monitor/` | 默认约 5 分钟；与 webhook 可并存 |
| 订单 webhook 接收 | `webhook-receiver/` | Node；快速 2xx 后入队 |
| 唤醒桥 | `webhook-bridge/` | 把队列事件转到平台 routine |
| 国内只读代理 | `readonly-proxy/` | VPS 本机 `127.0.0.1` 转发只读 GET |
| 微信通知 | `wechat-notify/` | 默认箱子直连 `ws://127.0.0.1:18080/`（示例）；不自动补发历史 |
| 微店运输 | `pricing-transport/` | SSH + 本机 HTTP；引擎默认只写本地 inbox |

## 微信

- 目标文件含 `to_wxid`，权限收紧，禁止提交。  
- 网关用 `config/wechat-gateway.example.json` / `WECHAT_NOTIFY_WS_URL`。  
- `WECHAT_NOTIFY_PREPARE_ONLY=1` 或 `DRY_RUN=1` 时不真实发送。  
- 失败进入 `failures/`；**不要**写自动重放历史队列的例程，除非用户明确要求。

## 微店

- 引擎在官方写价成功后写完整包到 `HOSTEX_WEIDIAN_INBOX`。  
- 对端可 SSH 拉走；本侧不直接 POST VPS。  
- 完整包与指纹约定见开发手册 §5。

## 调度

cron / systemd / 平台 routine 由你方配置。本包脚本是被调用方，启动时不会注册定时器。
