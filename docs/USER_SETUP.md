# 使用者最简配置

完整说明见 **[USER_MANUAL.md](./USER_MANUAL.md)**。本节只保留「要准备什么 + 配置项表」。

## 准备

1. Hostex Access Token → `config/secrets/hostex-access-token`（gitignore）  
2. `config/listing_map.json`（从 example 复制并填自己的 listing）  
3. 半价渠道时：`config/tiktok_price_sync.json`  
4. 有超团时：`config/chaotuan_listings.json`  
5. Python 3.10+；时区按 Asia/Shanghai  
6. 决策产物产出方式（见 `LLM_AND_AGENTS.md`）— **仓库无模型 SDK**

```bash
cp .env.example .env
cp config/listing_map.example.json config/listing_map.json
mkdir -p config/secrets
chmod 600 config/secrets/hostex-access-token   # 写入 token 后
./scripts/run_offline_tests.sh                 # 先离线
```

## 文件

| 文件 | 必须？ | 作用 |
|---|---|---|
| `config/secrets/hostex-access-token` | 调 API 时 | Hostex token |
| `config/listing_map.json` | 写价 / 拉日历 | `channel_type`, `listing_id`, `room_type`, `room_type_id` |
| `config/tiktok_price_sync.json` | 半价渠道 | 抖音等 listing |
| `config/chaotuan_listings.json` | 有超团时 | 不可经 Hostex 改价的 listing id |
| `config/history/*.csv` | 早间写价时 | 锚点 / 历史挂牌 / 库存 / 写回核对 |
| `config/llm-artifact.example.json` | 否 | 产物字段样例 |
| `config/wechat-target.json` | 发微信时 | 含 `to_wxid`，禁止提交 |
| `config/wechat-gateway.json` | 直连 WS 时 | host/port/path/tls |
| `config/ministore_room_map.json` | 微店 | 房型数字 id |
| `config/ministore_window.json` | 微店运输 | 日期窗与 endpoint |

`listing_map` 示例见 `config/listing_map.example.json`（`LISTING_*` / `1001` 起）。不要配置 `zhukeyun` 为写价目标。

## 主环境变量

| 变量 | 默认 / 示例 | 含义 |
|---|---|---|
| `HOSTEX_API_BASE` | `https://api.myhostex.com/v3` | 官方基址 |
| `HOSTEX_ACCESS_TOKEN_FILE` | `config/secrets/hostex-access-token` | token 文件 |
| `HOSTEX_LISTING_MAP` | example 路径 | listing 映射 |
| `HOSTEX_TIKTOK_SYNC` | example 路径 | 半价 listing |
| `HOSTEX_MASTER_POLICY_VERSION` | `2026-11-19-t30-user` | 须与产物一致 |
| `HOSTEX_MIN_STEP` | `20` | 小于则跳过 |
| `HOSTEX_CHANNELS_FULL_P` | `meituan_hotel,ctrip` | 写 `P` |
| `HOSTEX_CHANNELS_HALF` | `tiktok` | 写 `round(P/2)` |
| `HOSTEX_MORNING_CLOCK` / `HOSTEX_PROTECTION_UNTIL_CLOCK` | `08:00` | 早间 / 保护截止 |
| `HOSTEX_MORNING_FUTURE_DAYS` | `3` | 早间未来换量天数（2 或 3） |
| `HOSTEX_CHAOTUAN_LISTINGS_FILE` | example | 超团 id 列表 |
| `HOSTEX_WECHAT_HOOK` | `1` | `0` 关闭钩子 |
| `WECHAT_NOTIFY_WS_URL` / `WECHAT_NOTIFY_GATEWAY_JSON` | 本地示例 | 直连网关 |
| `HOSTEX_WEIDIAN_INBOX` | `var/ministore-inbox` | 微店收件箱 |
| `HOSTEX_WEIDIAN_PAUSE` | `0` | `1` 暂停导出 |
| `KEYI_HOSTEX_READONLY_PROXY_BASE` | 空=直连 | 只读代理 |

完整列表见仓库根 `.env.example`。

## dry-run vs live

- 默认不加 `--live` = dry-run，不 `POST /listings/prices`。  
- live 必须显式 `--live` + 校验通过的产物。  
- 写价退出码 `1` 常表示有成功写入，**要看 `n_ok` 与读回**，详见用户手册。
