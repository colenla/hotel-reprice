# 闪断重试 + 可选国内代理（2026-11-19 16:01 用户同意）

## 已落盘到现网监测
`bin/order_monitor_readonly.py`：
- SSL EOF / connection reset / timeout：最多 3 次尝试，退避 0.8/1.6/3.2s
- 当轮重试成功 → 正常 exit 0/1（按是否有订单变化）
- 全部失败 → exit 3；鉴权失败 → exit 2（不按闪断重试）
- 仍只 GET，不写价

## 代理（默认关闭）
仅当设置：
- `KEYI_HOSTEX_READONLY_PROXY_BASE`
- `KEYI_HOSTEX_READONLY_PROXY_TOKEN`（代理调用令牌，非 Hostex token）
才走 VPS 转发。未设置则继续直连 `https://api.myhostex.com/v3`。

VPS 交付包：`/workspace/deliverables/keyi-hostex-readonly-proxy-vps-20261119/`
