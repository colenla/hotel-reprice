# Hostex 只读代理（可选，部署在国内 VPS）

在 VPS 本机转发 Hostex **只读**请求。不含任何 token、订单或 listing id。

- 默认听 `127.0.0.1:8787`，不要对公网暴露。
- 写价仍在改价进程直连官方 `POST /listings/prices`，不经本代理。
- 离线测试：`node tests/test_proxy_allowlist.mjs` 与 `node tests/test_proxy_http.mjs`
- 环境变量与 allowlist 见 `docs/INFRASTRUCTURE.md` 和 `src/hostex-readonly-proxy.mjs`
