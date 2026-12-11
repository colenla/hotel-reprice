"""Master policy gate — isolation only."""
from __future__ import annotations
from dataclasses import dataclass

# Bump only after TWO independent user confirmations (recorded elsewhere).
MASTER_POLICY_VERSION = "2026-11-19-t30-user"

MASTER_POLICY_TEXT = (
    "每次价格变动都由大模型计算并遵循；"
    "月营收目标由运营方在总策略中配置（房费+平台补贴不扣佣，仅目标不保证）；"
    "当天早上恢复锚点价格；"
    "降价未来房间以促售；"
    "不能违背进单调价；"
    "改总策略须用户两次独立确认。"
)


@dataclass(frozen=True)
class MasterPolicyGate:
    active_version: str
    dual_confirm_revisions_only: bool = True


def gate_ok(artifact_master_policy_version: str, gate: MasterPolicyGate | None = None) -> bool:
    g = gate or MasterPolicyGate(active_version=MASTER_POLICY_VERSION)
    return artifact_master_policy_version == g.active_version
