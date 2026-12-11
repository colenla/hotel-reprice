"""Direct WeChat gateway config. Default is box → ws://127.0.0.1:18080/ (no TLS).

Override with gateway.json, WECHAT_NOTIFY_GATEWAY_JSON, WECHAT_NOTIFY_WS_URL,
or WECHAT_NOTIFY_WS_HOST / WECHAT_NOTIFY_WS_PORT / WECHAT_NOTIFY_WS_PATH /
WECHAT_NOTIFY_WS_TLS. Never stores secrets.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = ROOT / "gateway.json"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18080
DEFAULT_PATH = "/"
DEFAULT_TLS = False


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _normalize_path(path: str | None) -> str:
    p = (path or DEFAULT_PATH).strip() or DEFAULT_PATH
    if not p.startswith("/"):
        p = "/" + p
    return p


def _apply_url(cfg: dict[str, Any], url: str) -> None:
    raw = (url or "").strip()
    if not raw:
        return
    parsed = urlparse(raw)
    if parsed.scheme not in {"ws", "wss"}:
        raise ValueError("gateway_url_must_be_ws_or_wss")
    if not parsed.hostname:
        raise ValueError("gateway_url_missing_host")
    cfg["host"] = parsed.hostname
    cfg["tls"] = parsed.scheme == "wss"
    if parsed.port:
        cfg["port"] = int(parsed.port)
    elif cfg["tls"]:
        cfg["port"] = 443
    else:
        cfg["port"] = 80
    cfg["path"] = _normalize_path(parsed.path or "/")


def load_gateway(*, path: str | Path | None = None) -> dict[str, Any]:
    """Return public gateway settings (host/port/path/tls + url)."""
    cfg: dict[str, Any] = {
        "host": DEFAULT_HOST,
        "port": DEFAULT_PORT,
        "path": DEFAULT_PATH,
        "tls": DEFAULT_TLS,
    }
    cfg_path = Path(path or os.environ.get("WECHAT_NOTIFY_GATEWAY_JSON") or DEFAULT_CONFIG)
    if cfg_path.exists():
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("gateway_config_not_object")
        if raw.get("url"):
            _apply_url(cfg, str(raw["url"]))
        if raw.get("host"):
            cfg["host"] = str(raw["host"]).strip()
        if raw.get("port") is not None:
            cfg["port"] = int(raw["port"])
        if raw.get("path"):
            cfg["path"] = _normalize_path(str(raw["path"]))
        if "tls" in raw:
            cfg["tls"] = _truthy(raw["tls"])

    url = os.environ.get("WECHAT_NOTIFY_WS_URL")
    if url:
        _apply_url(cfg, url)
    if os.environ.get("WECHAT_NOTIFY_WS_HOST"):
        cfg["host"] = os.environ["WECHAT_NOTIFY_WS_HOST"].strip()
    if os.environ.get("WECHAT_NOTIFY_WS_PORT"):
        cfg["port"] = int(os.environ["WECHAT_NOTIFY_WS_PORT"])
    if os.environ.get("WECHAT_NOTIFY_WS_PATH"):
        cfg["path"] = _normalize_path(os.environ["WECHAT_NOTIFY_WS_PATH"])
    if os.environ.get("WECHAT_NOTIFY_WS_TLS") is not None and os.environ.get("WECHAT_NOTIFY_WS_TLS") != "":
        cfg["tls"] = _truthy(os.environ["WECHAT_NOTIFY_WS_TLS"])

    host = str(cfg.get("host") or "").strip()
    port = int(cfg.get("port"))
    if not host:
        raise ValueError("gateway_missing_host")
    if port <= 0 or port > 65535:
        raise ValueError("gateway_bad_port")
    cfg["host"] = host
    cfg["port"] = port
    cfg["path"] = _normalize_path(cfg.get("path"))
    cfg["tls"] = bool(cfg.get("tls"))
    scheme = "wss" if cfg["tls"] else "ws"
    cfg["url"] = f"{scheme}://{cfg['host']}:{cfg['port']}{cfg['path']}"
    return cfg


def gateway_public(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    g = cfg or load_gateway()
    return {
        "host": g["host"],
        "port": int(g["port"]),
        "path": g["path"],
        "tls": bool(g["tls"]),
        "url": g.get("url") or (
            f"{'wss' if g['tls'] else 'ws'}://{g['host']}:{int(g['port'])}{g['path']}"
        ),
    }
