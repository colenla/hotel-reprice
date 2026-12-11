"""Import-safe entry for live writers.

Do not `from lib.writer_hook import ...` inside hostex-auto-reprice writers:
those processes already loaded the reprice `lib` package, so that import fails
and was previously swallowed. Load this file instead (unique module name).
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PKG = "keyi_wechat_notify"
SH = timezone(timedelta(hours=8))


def _ensure_pkg():
    existing = sys.modules.get(PKG)
    if existing is not None and getattr(existing, "__path__", None):
        return existing
    init = ROOT / "lib" / "__init__.py"
    spec = importlib.util.spec_from_file_location(
        PKG,
        init,
        submodule_search_locations=[str(ROOT / "lib")],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot_load {PKG}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[PKG] = mod
    spec.loader.exec_module(mod)
    return mod


def hook_on_order_live(**kwargs):
    _ensure_pkg()
    from keyi_wechat_notify.writer_hook import hook_on_order_live as fn

    return fn(**kwargs)


def hook_morning_live(**kwargs):
    _ensure_pkg()
    from keyi_wechat_notify.writer_hook import hook_morning_live as fn

    return fn(**kwargs)


def hook_manual_review_live(**kwargs):
    _ensure_pkg()
    from keyi_wechat_notify.writer_hook import hook_manual_review_live as fn

    return fn(**kwargs)


def record_hook_error(where: str, exc: BaseException) -> None:
    """Best-effort redacted failure log; never raises."""
    try:
        dest = ROOT / "failures"
        dest.mkdir(mode=0o700, exist_ok=True)
        rec = {
            "at": datetime.now(SH).strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai"),
            "where": str(where)[:120],
            "error_type": type(exc).__name__,
            "error": str(exc)[:300],
        }
        name = datetime.now(SH).strftime("%Y%m%dT%H%M%S") + "_hook_error.json"
        path = dest / name
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(rec, f, ensure_ascii=False, indent=2)
            f.write("\n")
    except Exception:
        pass
