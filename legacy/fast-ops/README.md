# Hostex fast-ops（只读运营工具）

本地非仓库工作目录。**禁止**改 `legacy/automation/` 生产脚本/状态/例程。

| 脚本 | 用途 |
|------|------|
| `sales_snapshot.py` | 销量快照（今天/本月/入住率/到手/未来空房） |
| `price_audit.py` | 美团 vs 微店×0.5 挂牌核对 |
| `controlled_reprice_preview.py` | 受控跑价**独立预览**（强制 dry-run + 报告重定向） |

配置：`config.json`（可自 `config.example.json` 复制）。Token 路径在配置里，**勿**把 token 写入技能正文。

输出一律进 `out/`。

## 重要：不要直接跑 production `--dry-run`

`same_day_reprice.py --dry-run` / `weekly_forward_reprice.py --dry-run` **仍会覆盖**  
`last_*_report.json`，周更还会写 `week_prices_auto_*.json`。预览必须用本目录 `controlled_reprice_preview.py`。

## 技能正文（供父代理 UpdateSkill）

见 `skill-bodies/`：`*.body.md` + `*.description.txt`。
