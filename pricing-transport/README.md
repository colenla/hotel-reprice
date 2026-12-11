# 自有微店最终价运输（可选）

把改价引擎发布到本地收件箱的快照，经受管 SSH 交给 VPS 本机 writer。Writer 只向本机 HTTP 接口 POST 价格分（`priceFen`）。凭据只留 VPS 本机。

窗口（房型数字 id、日期范围、TTL、endpoint、SSH 目标）全部来自 `KEYI_TRANSPORT_WINDOW_FILE`（见 `config/ministore_window.example.json`），不要把真实 id 写回源码。

- 无 pending 信号时不发任何价格。
- 读回一致才认为投递成功。
- 离线测试：`PYTHONPATH=pricing-transport python3 -m unittest discover -s pricing-transport/tests -v`（合成数据，不连 VPS）。

未部署时，美团 / 携程 / 抖音主链路不受影响。安装脚本不会擅自 enable 旧的自动写价 timer。
