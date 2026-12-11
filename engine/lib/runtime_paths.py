"""Runtime state/log roots. Defaults keep production paths; env is for tests only."""
from __future__ import annotations

import os
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parents[1]


def reprice_root() -> Path:
    return Path(os.environ.get("HOSTEX_REPRICE_ROOT", str(DEFAULT_ROOT)))


def reprice_state() -> Path:
    return Path(os.environ.get("HOSTEX_REPRICE_STATE", str(reprice_root() / "state")))


def reprice_logs() -> Path:
    return Path(os.environ.get("HOSTEX_REPRICE_LOGS", str(reprice_root() / "logs")))


def wechat_hook_enabled() -> bool:
    return os.environ.get("HOSTEX_WECHAT_HOOK", "1").strip().lower() not in {"0", "false", "off", "no"}


def weidian_publish_enabled() -> bool:
    """Local Weidian inbox export. Default on; set HOSTEX_WEIDIAN_PAUSE=1 to skip."""
    return os.environ.get("HOSTEX_WEIDIAN_PAUSE", "0").strip().lower() not in {"1", "true", "yes", "on"}

