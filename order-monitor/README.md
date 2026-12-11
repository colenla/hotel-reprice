# 只读订单监测

默认每 5 分钟由你自己的调度调用 `bin/run_canonical_on_order_cycle.sh`。  
只 GET `/reservations`、`/room_types`、`/availabilities`。不写价。

闪断重试已内置。可选国内只读代理见仓库 `docs/INFRASTRUCTURE.md`。  
Webhook 是可选加速，不能替代本轮询。
