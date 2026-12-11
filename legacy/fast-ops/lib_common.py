#!/usr/bin/env python3
"""Shared helpers for hostex fast-ops read-only tools. Stdlib only."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = ROOT / "config.json"
EXAMPLE_CONFIG = ROOT / "config.example.json"


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    p = Path(path) if path else DEFAULT_CONFIG
    if not p.exists():
        p = EXAMPLE_CONFIG
    cfg = json.loads(p.read_text(encoding="utf-8"))
    # ensure out dir
    out = Path(cfg.get("out_dir") or (ROOT / "out"))
    out.mkdir(parents=True, exist_ok=True)
    cfg["out_dir"] = str(out)
    return cfg


def add_automation_path(cfg: dict[str, Any]) -> Path:
    auto = Path(cfg["automation_dir"])
    if str(auto) not in sys.path:
        sys.path.insert(0, str(auto))
    return auto


def shanghai_now():
    from datetime import datetime
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Asia/Shanghai"))
    except Exception:
        # fallback: box is already Asia/Shanghai
        return datetime.now().astimezone()


def prop_to_rt_from_cfg(cfg: dict[str, Any]) -> dict[int, str]:
    rt = json.loads(Path(cfg["room_types"]).read_text(encoding="utf-8"))["data"]["room_types"]
    return {p["id"]: x["title"] for x in rt for p in x["properties"]}


def room_caps_from_cfg(cfg: dict[str, Any]) -> dict[str, int]:
    rt = json.loads(Path(cfg["room_types"]).read_text(encoding="utf-8"))["data"]["room_types"]
    return {x["title"]: len(x["properties"]) for x in rt}


def write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
