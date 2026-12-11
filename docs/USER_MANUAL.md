# 用户手册

面向运营 / 实施人员：按本文准备材料、完成配置，并能做 **dry-run** 与受控 live。  
配置示例一律是占位符；**不要**把真实 token、listing 编号、微信 `to_wxid`、订单或账本提交到 Git。

更短的「只列配置项」清单仍见 [USER_SETUP.md](./USER_SETUP.md)。大模型产物见 [LLM_AND_AGENTS.md](./LLM_AND_AGENTS.md)。渠道规则见 [CHANNEL_RULES.md](./CHANNEL_RULES.md)。

---

## 1. 系统做什么

本系统通过 **Hostex / MyHost 官方 API v3**（唯一官方写价接口）读取库存与订单，在校验通过的**大模型决策产物**（JSON）之后，把执行价写到已接入渠道，并可选地：

- 早 08:00（Asia/Shanghai）对「当天 + 未来 2～3 天」做重算写价；
- 进单后按余房变化评估是否加价（webhook 或约 5 分钟轮询）；
- 把半价结果导出到自有微店收件箱（**本侧不直接 POST VPS**）；
- 用微信 WebSocket 发一条结果摘要（**不自动补发历史队列**）。

脚本只做校验、门控、写渠道与审计，**不会用固定公式代替模型给出 `P_proposed`**。仓库**不内置**任何模型厂商 SDK，不可宣称「只填 API key 就能全自动跑」。

### 四渠道（泛型）

| 渠道 | 写入 |
|---|---|
| 美团酒店 `meituan_hotel`、携程 `ctrip` | 卖价 `P` |
| 抖音 `tiktok`、自有微店 | `round(P/2)`（微店为 `priceFen = round(P/2)*100`） |
| 住客云 `zhukeyun` | **已停用**，引擎不写 |

携程日历读回约 `0.88×P` 是**净价展示**，不是第二个卖价。  
挂牌 `P` 是提交到平台的卖价；**不得**把 Hostex「合同应得 / ACCOMMODATION」直接和挂牌 `P` 比较。

---

## 2. 你要准备什么

**必须**

1. Hostex / MyHost **Access Token**（请求头 `Hostex-Access-Token`）。
2. 要改价的渠道 listing 清单（每个房型在每个渠道的 `listing_id`、`channel_type`、`room_type`）。
3. 能访问 `https://api.myhostex.com/v3` 的 Linux 主机，Python **3.10+**。
4. 总策略版本字符串（默认示例 `2026-11-19-t30-user`）以及产出决策 JSON 的方式（人工或外部大模型流程）。

**按需**

5. 国内 VPS：只读代理、订单 webhook、或微店本机写价服务。  
6. 微信：本机可达的 WebSocket 网关 + 目标文件（含 `to_wxid`，禁止提交）。  
7. 自有微店房型数字 id、收件箱目录；运输组件可选。  
8. 已知「美团超团 / 团购」listing 列表（Hostex 不能改这些价，核验需跳过）。

```bash
cp .env.example .env
cp config/listing_map.example.json config/listing_map.json
cp config/tiktok_price_sync.example.json config/tiktok_price_sync.json   # 若用半价渠道
cp config/chaotuan_listings.example.json config/chaotuan_listings.json # 若有超团
mkdir -p config/secrets
# 将 token 写成单行文件：config/secrets/hostex-access-token
chmod 600 config/secrets/hostex-access-token
```

真实的 `listing_map.json`、`chaotuan_listings.json`、`config/secrets/*`、填好的 `.env` **不要 git add**。

---

## 3. 必须理解的运营口径（泛型）

总则版本：`MASTER_POLICY_VERSION=2026-11-19-t30-user`。  
**改总则正文或门控，需要用户两次独立确认。**

1. **最小改价步长**：`|Δ| < 20`（可用 `HOSTEX_MIN_STEP` 覆盖）则跳过；拟价等于现价也跳过。不写库存、不写限制条件。  
2. **入住当天不降价换量**；可按库存加价换利润。剩 1 间也可以加价，**不是**机械拉满。手工单 / 官方直连也占用官方库存，余房下降应评估加价。  
3. **取消与改期只重评、不自动降价。**  
4. **进单保护**：按**入住夜**戳到该夜次日 **08:00 Asia/Shanghai**（多晚订单按夜分别保护）。  
5. **早上口径**：恢复**当天**到月度基本盘（已高于基本盘的当天挂牌不得再降）；未来 2～3 天做限价换量并形成阶梯（离入住越远越便宜，默认 `HOSTEX_MORNING_FUTURE_DAYS=3`）。  
   - **已知限制（勿在未授权时改门控）**：保护窗目前会阻挡把「换量低价」涨回基本盘；早间任务可能因此跳过部分抬回。文档记录该限制，实施时用人工复核或授权覆盖，而不是私自改保护逻辑。  
6. **月 7 万目标只是输入**，不单独作为涨价理由。  
7. **美团超团 / 团购价**可能被 Hostex 误读为挂牌，**不能经 Hostex 改**。读回不变时要核对是否超团，不要反复 POST。把已知超团 listing 配进 `chaotuan_listings.json`（占位符见示例）。  
8. **微店**：官方写价成功后出**完整包**（默认不含未授权的 1 月；`priceFen=round(P/2)*100`）。不要截断包、不要改旧包 TTL；同一 `batchId + contentSha256` 已交付核对过的不要再交。本侧不直接 POST VPS。  
9. **微信**：默认本机直连 WebSocket；缺配置则跳过；**不自动补发**历史队列。

---

## 4. dry-run 与 live

| 模式 | 怎么做 | 会不会 `POST /listings/prices` |
|---|---|---|
| dry-run（默认） | 不加 `--live`，或跑 `run_*_dry.sh` | 否 |
| live | 显式 `--live`，且产物 `write_allowed=true`、校验通过、历史输入完整 | 是（仅 Hostex v3） |

```bash
# 离线单测（不写价）
./scripts/run_offline_tests.sh

# 看入口帮助
python3 engine/bin/morning_recompute.py --help
python3 engine/bin/on_order_decide.py --help
python3 engine/bin/live_morning_write.py --help
python3 engine/bin/live_on_order_write.py --help
```

**写价入口退出码（务读 `n_ok` 与官方读回，不要只看进程码）：**

| 码 | 常见含义 |
|---|---|
| 0 | 无写或跳过（保护、步长不足、已在目标、取消不降价等） |
| 1 | 本次有成功写入路径（**不等于失败**；请看结果里的 `n_ok` / 读回） |
| 2 | 鉴权失败 |
| 3 | API / 网络 |
| 4 | 写后核对失败或写失败 |
| 5 | 缺产物 / 缺历史 / 锁 / 状态不完整 |

进单循环使用**排他租约**（mutex / cycle owner）；不要并行跑两套 live 进单写价。

---

## 5. 例行任务（你自己调度）

本包**不会**自建 cron。典型节奏：

1. **每天 08:00 Asia/Shanghai**：准备历史输入 → 外部产出决策产物 → `run_morning_dry.sh` 复核 → 授权后 `run_morning_live.sh`。  
2. **进单**：webhook 入队唤醒，或 `order-monitor` 约 5 分钟轮询 → pending → 决策产物 → `run_on_order_live.sh`（带互斥）。  
3. **只读对账**：拉日历 / 库存，核对挂牌与账本；超团 listing 跳过核验。  
4. **微店**：官方成功后检查收件箱完整包与 ack；已核过的 `batchId+contentSha256` 不要再交。  
5. **微信**：仅发送当次摘要；失败入 failures，不自动重放历史。

---

## 6. 常见问题

**Q: 只填了模型 API key，为什么不能自动改价？**  
A: 仓库没有内置厂商 SDK；引擎只消费你提供的决策 JSON。

**Q: 写价脚本返回 1，是不是失败了？**  
A: 不一定。先看输出里的 `n_ok`、`n_fail` 和官方读回。

**Q: 为什么早上没有把某天抬回基本盘？**  
A: 常见原因是进单保护窗仍有效，门控会挡住自动回滚式降价/部分抬回。这是已知限制。

**Q: 读回价格不变，要不要连 POST 几次？**  
A: 先核对是否超团 / 团购 listing；是则加入跳过列表，不要反复 POST。

**Q: 能否把合同应得 × 系数当成挂牌？**  
A: 不能。合同应得只作诊断；挂牌 `P` 才是渠道卖价。

**Q: 微店包能不能只导几天？**  
A: 现口径要求完整包（按你配置的日期窗与格数门控）；不要截断、不要改旧包 TTL。

---

## 7. 禁止操作

- 未经用户明确授权对现网 `--live` 写价，或启动定时任务打现网。  
- 把 Hostex token、填好的 `.env`、真实 listing / 超团 id、订单、住客、微信 `to_wxid`、VPS 账号、策略账本提交到 Git 或发到公开处。  
- 用 `legacy/` 公式脚本作为现网写价路径。  
- 经 Hostex 改超团价；或把住客云重新加进写价渠道。  
- 本侧直接 POST 微店 VPS；或对已交付核对过的同一内容指纹再交一份。  
- 改总则 / 门控却未经用户**两次独立确认**。  
- 在本任务或日常运维中「顺手」放宽保护窗以实现早间抬回（先文档化，再走确认）。
