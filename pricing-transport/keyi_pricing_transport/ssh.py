from __future__ import annotations

import shlex
import subprocess
from pathlib import Path
from typing import Callable

from .errors import TransportError
from .model import ALLOWED_SSH_TARGET

DEFAULT_REMOTE_PYTHON = "/usr/bin/python3.11"
MIN_PYTHON = (3, 11)
VersionProbe = Callable[[str], tuple[int, int]]


def select_remote_python(configured: str | None = None, probe: VersionProbe | None = None) -> str:
    """Pick a remote interpreter. Never fall back to the VPS system python3, which is 3.6."""
    candidate = (configured or DEFAULT_REMOTE_PYTHON).strip()
    if not candidate.startswith("/") or any(ch.isspace() for ch in candidate) or ".." in candidate.split("/"):
        raise TransportError("PYTHON", "解释器必须是不含空格的绝对路径。没有 POST。")
    if _explicit_at_least_311(Path(candidate).name):
        if probe is not None and probe(candidate) < MIN_PYTHON:
            raise TransportError("PYTHON_TOO_OLD", "指定的 python3.11 路径探测低于 3.11。没有回落到系统 python3。")
        return candidate
    if probe is None:
        raise TransportError("PYTHON_TOO_OLD", "未探测时不能使用系统 python3。VPS 的 /usr/bin/python3 是 3.6，没有回落。")
    version = probe(candidate)
    if version < MIN_PYTHON:
        raise TransportError("PYTHON_TOO_OLD", f"解释器是 {version[0]}.{version[1]}，低于 3.11。没有改用 /usr/bin/python3。")
    return candidate


def remote_apply_command(
    target: str,
    remote_current: str,
    python_bin: str | None = None,
    probe: VersionProbe | None = None,
) -> list[str]:
    if target != ALLOWED_SSH_TARGET:
        raise TransportError("SSH_TARGET", "SSH 目标不是受管测试机账号。没有连接。")
    if not remote_current.startswith("/var/lib/keyi-pricing-transport/"):
        raise TransportError("SSH_TARGET", "远端目录不在运输状态目录里。")
    py = shlex.quote(select_remote_python(python_bin, probe))
    current = shlex.quote(remote_current)
    remote = (
        f"sudo -n {py} -c 'import sys; raise SystemExit(0 if sys.version_info>=(3, 11) else 3)'"
        f" && sudo -n {py} -m keyi_pricing_transport.cli apply"
        f" --current {current}"
        " --state /var/lib/keyi-pricing-transport/delivery"
        " --lock /run/keyi-pricing-transport.lock"
    )
    return ["ssh", "-o", "BatchMode=yes", "-o", "ClearAllForwardings=yes", target, remote]


def remote_reverify_command(
    target: str,
    remote_current: str,
    python_bin: str | None = None,
    probe: VersionProbe | None = None,
) -> list[str]:
    if target != ALLOWED_SSH_TARGET:
        raise TransportError("SSH_TARGET", "SSH 目标不是受管测试机账号。没有连接。")
    if not remote_current.startswith("/var/lib/keyi-pricing-transport/"):
        raise TransportError("SSH_TARGET", "远端目录不在运输状态目录里。")
    py = shlex.quote(select_remote_python(python_bin, probe))
    current = shlex.quote(remote_current)
    remote = (
        f"sudo -n {py} -c 'import sys; raise SystemExit(0 if sys.version_info>=(3, 11) else 3)'"
        f" && sudo -n {py} -m keyi_pricing_transport.cli reverify"
        f" --current {current}"
        " --outbox /var/lib/keyi-pricing-transport/reverify/outbox"
        " --lock /run/keyi-pricing-transport.lock"
    )
    return ["ssh", "-o", "BatchMode=yes", "-o", "ClearAllForwardings=yes", target, remote]


def _explicit_at_least_311(name: str) -> bool:
    prefix = "python3."
    if not name.startswith(prefix) or not name[len(prefix):].isdigit():
        return False
    return int(name[len(prefix):]) >= 11


def copy_command(target: str, local: Path, remote: str) -> list[str]:
    if target != ALLOWED_SSH_TARGET:
        raise TransportError("SSH_TARGET", "SSH 目标不是受管测试机账号。没有传文件。")
    return ["scp", "-o", "BatchMode=yes", "-r", str(local), f"{target}:{remote}"]


def run_checked(argv: list[str]) -> str:
    if any("keyi-pricing-push.token" in part or "Authorization" in part for part in argv):
        raise TransportError("SSH_TARGET", "SSH 命令里出现了凭据路径。没有执行。")
    completed = subprocess.run(argv, check=False, text=True, capture_output=True)
    if completed.returncode != 0:
        raise TransportError("SSH_FAILED", "受管 SSH 没有完成。PENDING 仍保留。")
    return completed.stdout
