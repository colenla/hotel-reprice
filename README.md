# Hostex 渠道改价系统（私有托管材料）

本目录是可放入**私有 GitHub 仓库**的去敏源码与文档包。  
目标：下一个开发者能直接上手；使用者按文档完成配置与 dry-run。  
**本包不含**密钥、真实订单、房源 / listing 编号、个人联系方式或现网策略账本。

> 生成日期：2026-12-05（Asia/Shanghai）。  
> 起点：2026-11-21 去敏包，并对照 12 月现网源码补齐（早间阶梯窗、超团跳过、微店完整包、写回恢复、直连微信 WS 等）。  
> 本包**不会**自行写价、不会启动定时任务、也不会 `git push` / 创建远程。父级在拿到空私有仓 URL 后自行推送。

## 这套系统实际做什么

通过 **Hostex / MyHost 官方 API v3** 读库存与订单，在通过校验的大模型决策产物之后写渠道价：

| 渠道（泛型） | 行为 |
|---|---|
| 美团 `meituan_hotel`、携程 `ctrip` | 写卖价 `P` |
| 抖音 `tiktok`、自有微店 | `round(P/2)`（微店 `priceFen=round(P/2)*100`） |
| 住客云 `zhukeyun` | **已停用** |

携程读回约 0.88× 是净价展示，不是第二卖价。挂牌 `P` ≠ Hostex「合同应得」。  
默认 `|Δ|<20` 跳过；取消/改期不自动降价；进单保护按入住夜到次日 08:00 Asia/Shanghai。  
总则版本示例：`MASTER_POLICY_VERSION=2026-11-19-t30-user`（改总则/门控需用户两次确认）。

脚本**不用固定公式代替模型给 `P_proposed`**；仓库**无**模型厂商 SDK。

## 仓库结构

```
README.md                 导航（本文件）
docs/USER_MANUAL.md       用户手册（配置、例行、禁止项）
docs/DEVELOPER.md         开发手册（架构、门控、测试、扩展）
docs/USER_SETUP.md        最简配置表（手册的短清单）
docs/INFRASTRUCTURE.md    必选/可选基础设施
docs/LLM_AND_AGENTS.md    决策产物与模型边界
docs/CHANNEL_RULES.md     泛型渠道规则
config/                   全部 example / 占位符
.env.example
engine/                   当前改价引擎
policy-skeleton/          总策略与产物校验
order-monitor/            只读订单监测 + 进单互斥
wechat-notify/            可选微信（默认直连 WS）
readonly-proxy/           可选只读代理
webhook-receiver/         可选订单 webhook
webhook-bridge/           可选唤醒桥
pricing-transport/        可选微店运输（SSH）
legacy/                   旧公式路径（默认不用于现网写价）
scripts/run_offline_tests.sh
SCAN-REPORT.md            去敏扫描结果
SAFE-SOURCE-INVENTORY.md  包内容说明
DELIVERY.md               交付说明
```

## 5 分钟上手（离线）

```bash
cp .env.example .env          # 先不要填真实密钥
./scripts/run_offline_tests.sh
python3 engine/bin/morning_recompute.py --help
python3 engine/bin/on_order_decide.py --help
```

接官方 API、listing 映射、产物格式：见 `docs/USER_MANUAL.md`。

## 文档导航

| 文档 | 给谁 |
|---|---|
| [docs/USER_MANUAL.md](docs/USER_MANUAL.md) | 使用者：做什么、配置、dry-run/live、例行、FAQ、禁止 |
| [docs/USER_SETUP.md](docs/USER_SETUP.md) | 使用者：最短配置表 |
| [docs/DEVELOPER.md](docs/DEVELOPER.md) | 开发者：目录、架构、门控、微店、测试、扩展 |
| [docs/INFRASTRUCTURE.md](docs/INFRASTRUCTURE.md) | 实施：主机 / VPS / 微信 / 调度 |
| [docs/LLM_AND_AGENTS.md](docs/LLM_AND_AGENTS.md) | 产物与模型边界 |
| [docs/CHANNEL_RULES.md](docs/CHANNEL_RULES.md) | 渠道写入与读回 |

## 安全与托管

- 仓库保持**私有**。推送前看 `SCAN-REPORT.md`。  
- 勿提交：`config/secrets/`、填好的 `.env`、真实 `listing_map.json` / `chaotuan_listings.json` / `wechat-target.json`、账本与订单。  
- 示例 id 与房型名不是任何现网房源。  
- 现网写价需运营方明确授权 + 校验通过且 `write_allowed=true` 的产物。
