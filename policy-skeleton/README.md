# 总策略与决策产物骨架

`skeleton/llm_artifact.py` 校验决策 JSON；`skeleton/master_policy.py` 做版本门控。  
脚本不发明价格。测试：`python3 -m unittest discover -s policy-skeleton/tests -v`

字段说明见仓库 `docs/LLM_AND_AGENTS.md`。总策略里的月营收目标由运营方自行配置，本包不内置某家店的经营数字。
