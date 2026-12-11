# 订单事件唤醒桥（可选）

把接收端已 ACK 入队的事件异步转发到平台 webhook routine，用于更快唤醒决策流程。  
不含密钥。不修改 5 分钟监测，不在本进程写价。

Hostex **不能**直接打平台 routine（缺少平台鉴权头，且难以保证时限内 2xx）。本 worker 在 VPS 侧补上鉴权并异步 POST。

离线测试：`node tests/test_bridge.mjs`  
Sender key、队列目录等只放服务器本机文件，通过环境变量指向，不要提交。
