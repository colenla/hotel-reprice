# 官方订单 webhook 接收端（可选）

接收 Hostex / MyHost 的 `reservation_created`、`reservation_updated`、`reservation_cancelled`。  
本包不含令牌、listing id 或客人信息。

推荐：在国内 VPS 用 HTTPS 反代，本进程只听 `127.0.0.1`。立刻返回 2xx，慢活异步。用 `event_id` 幂等。

不要用 smee.io 或助手平台 routine URL 作为 Hostex 的主登记地址。  
5 分钟只读轮询必须保留（官方无延迟补发）。

离线测试：`node tests/test_receiver.mjs`  
本组件不写价、不修改官方 webhook 登记。
