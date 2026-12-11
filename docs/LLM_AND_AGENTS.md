# 大模型与决策产物

## 结论先说

- 引擎**不调用**模型 API，也**不内置** OpenAI / Anthropic / xAI 等 SDK。  
- 「只填 API key 就能全自动跑」**不成立**。  
- 模型（或人工）负责产出 JSON；本仓库负责校验与执行。

## 产物要求

样例：`config/llm-artifact.example.json`。  
校验入口：`policy-skeleton` → `engine/lib/llm_gate.py`。

至少包括（以校验器为准）：

- `master_policy_version` = 当前总则（默认 `2026-11-19-t30-user`）  
- 各房型各入住日的 `P_proposed`（整数卖价）  
- `write_allowed`（live 时须为 true）  
- 早间 / 进单场景需要的库存或事件上下文引用  

缺字段、版本不符、或历史 CSV 不齐 → **拒写**。

## 与规则的关系

- 月 7 万等经营目标可作为**模型输入**，不能在引擎里写成「因此强制涨价」。  
- 入住当天不降价换量、保护窗、最小步长、超团跳过等由引擎门控强制。  
- 改总则 / 门控需用户两次独立确认。

## 推荐流水线

1. `refresh_readonly_for_llm.py` / 官方只读拉数（GET + 日历 POST）。  
2. 外部模型阅读历史 CSV + 只读快照 → 写产物 JSON。  
3. `llm_decision_dry_run.py` 或引擎 dry-run 入口校验。  
4. 人工确认后 `--live`。

更短的字段备忘见 [LLM_DECISION_ARTIFACT.md](./LLM_DECISION_ARTIFACT.md)。
