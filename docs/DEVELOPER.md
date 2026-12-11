# 开发手册

下一任开发者按本文即可接手：目录、架构、门控、写价链、微店约定、测试与扩展。  
行为以仓库代码为准；未落地的能力不写成「已支持」。运营口径见 [USER_MANUAL.md](./USER_MANUAL.md)。

---

## 1. 目录职责

| 路径 | 职责 |
|---|---|
| `engine/lib/` | 核心库：渠道、规则、只读客户端、写价器、产物门控、保护窗、账本、超团跳过、微店导出、写回恢复 |
| `engine/bin/` | 入口：早间 / 进单决策与 live 写价（默认 dry-run）、只读刷新、微店 inbox / ack / handoff 状态 |
| `engine/tests/` | 引擎单测；依赖官方观察的夹具默认不随包提供 |
| `policy-skeleton/` | 总策略版本门、`validate_llm_decision_artifact`、夜次/冲突骨架 |
| `order-monitor/` | 只读订单监测、pending、管道同步、**排他租约**周期脚本 |
| `wechat-notify/` | 可选通知：默认箱子直连 WebSocket；可 prepare-only；不自动补发历史 |
| `readonly-proxy/` | 可选：国内 VPS 本机转发 Hostex **只读** GET |
| `webhook-receiver/` / `webhook-bridge/` | 可选：官方订单 webhook 入队与平台唤醒 |
| `pricing-transport/` | 可选：微店收件箱经受管 SSH 交 VPS 本机 writer（引擎默认不 POST VPS） |
| `legacy/` | 旧公式 / overlay；**默认不用于现网写价** |
| `config/` | 全部 example / 占位符 |

交叉引用：`engine/lib/llm_gate.py` 将 `HOSTEX_POLICY_SKELETON`（默认 `policy-skeleton/`）加入 `sys.path`。写价入口按需把 `order-monitor/bin` 与 `wechat-notify` 加入路径，失败不影响主写价。

---

## 2. 架构（数据流）

```
历史 CSV / 只读日历库存 ──►（外部大模型或人工）决策产物 JSON
                                    │
                                    ▼
                         policy-skeleton 校验
                         + engine llm_gate
                                    │
                    ┌───────────────┼───────────────┐
                    ▼               ▼               ▼
             早间 apply_rules  进单 apply_rules   人工 review
                    │               │               │
                    └───────────────┼───────────────┘
                                    ▼
                         channel_writer (Hostex v3)
                         美团/携程 P；抖音 round(P/2)
                                    │
                    ┌───────────────┼───────────────┐
                    ▼               ▼               ▼
              策略账本/保护窗    微店完整包导出    微信钩子（可选）
              engine/state/    inbox（不 POST VPS） 直连 WS
```

唯一官方写价接口：**Hostex API v3** `POST /listings/prices`。  
日历查询可走官方 `POST /listings/calendar`（只读语义）；禁止把写价打到其它基址冒充官方。

---

## 3. 决策产物与门控

- 产物必须通过 `validate_llm_decision_artifact`；`master_policy_version` 须等于 `MASTER_POLICY_VERSION`（默认 `2026-11-19-t30-user`）。  
- **改总则正文或门控：用户两次独立确认。**  
- `write_allowed=true` 且历史输入完整才允许 live。  
- 引擎**不发明** `P_proposed`；缺产物 / 缺历史 → 拒写（退出码 5 类）。  
- 保护窗：`protection_until_for_stay_night(stay_date)` → 该夜次日 08:00 Asia/Shanghai。  
- 最小步长 `MIN_STEP`（默认 20）；拟价=现价跳过。  
- 超团：`lib/chaotuan.py` 从配置加载 id，写价与读回核验统一跳过。  
- **已知限制**：保护窗会阻挡把换量低价自动涨回基本盘；不要在未确认时改该门控。

---

## 4. 写价验证链

1. 校验产物与策略版本。  
2. 应用早间 / 进单规则（含保护、取高条件、步长）。  
3. `build_targets()` + `hangpai_targets()`（去掉超团）。  
4. `execute_writes(..., live=False|True)` → 仅当 live 时 POST。  
5. 官方读回：美团/抖音对卖价；携程接受卖价或约 0.88× 净价带。  
6. 持久化账本；成功后可选微店导出与微信钩子。  
7. **解释结果时看 `n_ok` / `n_fail` / 读回**；包装脚本退出码 `1` 常表示有成功写入，**不等于写失败**。

进单 live 应走 `order-monitor` 的互斥 / cycle-owner，避免并行写。

---

## 5. 微店包约定

- 触发：官方写价成功且未 `HOSTEX_WEIDIAN_PAUSE`。  
- `priceFen = round(P/2) * 100`。  
- 完整包门控：日期窗与格数（`HOSTEX_WEIDIAN_PACK_*`）；**默认拒绝含 1 月 / 2027 的未授权格**。  
- 内容身份 = `batchId` + `contentSha256`；TTL（`generatedAt` / `staleAfter`）不能单独当成「新价格源」。  
- 已交付且核对过的同一指纹不要再交；不要截断包、不要改旧包 TTL。  
- 本仓库引擎**不**直接 POST VPS；`pricing-transport` 为可选旁路。

---

## 6. 本地运行与测试

```bash
cd /path/to/this-repo
cp .env.example .env
export HOSTEX_POLICY_SKELETON=$PWD/policy-skeleton
./scripts/run_offline_tests.sh
```

分组件：

```bash
python3 -m unittest discover -s policy-skeleton/tests -v
HOSTEX_MINISTORE_ROOM_MAP=$PWD/engine/tests/fixtures/ministore_room_map.json \
HOSTEX_LISTING_MAP=$PWD/engine/tests/fixtures/listing_map.json \
HOSTEX_TIKTOK_SYNC=$PWD/engine/tests/fixtures/tiktok_price_sync.json \
  python3 -m unittest discover -s engine/tests -v
python3 -m unittest discover -s order-monitor/tests -v
WECHAT_NOTIFY_TARGET_JSON=$PWD/wechat-notify/tests/fixtures/wechat-target.json \
  python3 -m unittest discover -s wechat-notify/tests -v
# 可选 Node
node readonly-proxy/tests/test_proxy_allowlist.mjs
```

开发机不要对现网加 `--live`，不要在本包内启 cron 打现网。

---

## 7. 如何扩展

| 需求 | 建议落点 |
|---|---|
| 新全价/半价渠道 | `constants.CHANNELS_*` + listing 映射；不要写死门店 id |
| 新早间窗逻辑 | `apply_rules.plan_morning_window`；改门控需两次确认 |
| 新超团 id | 只改配置 `chaotuan_listings.json`，勿再散落硬编码 |
| 新只读字段 | `hostex_readonly` / monitor ALLOWED_PATHS |
| 新通知通道 | `wechat-notify` 旁路；默认仍不补发历史 |
| 公式改价 | 不要复活 `legacy/` 当现网路径 |

仓库不内置模型 SDK：若要「自动产生产物」，在仓库外做，再把 JSON 交给门控。

---

## 8. 运维注意

- 时区与保护窗一律 **Asia/Shanghai**。  
- 密钥只放 `config/secrets/` 或环境变量指向的本机文件。  
- 推私有仓前跑敏感扫描（见根目录 `SCAN-REPORT.md`）。  
- `legacy/` 可保留阅读，默认不挂例程。  
- 写价与监测的网络失败有重试；代理令牌 ≠ Hostex token。  
- 合同应得 / listing-comparable 工具只作诊断与历史参照，禁止直接当挂牌写入。
