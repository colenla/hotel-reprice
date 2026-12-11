"""Prepare ASCII/BOM PowerShell send script + local target stub for user machine."""
from __future__ import annotations

import base64
import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Any

from .secrets import load_public_meta, load_to_wxid

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "templates" / "send_text_3001.ps1"
STAGING = ROOT / "staging"


def prepare_send_bundle(content: str, *, notify_id: str | None = None) -> dict[str, Any]:
    """Create staging files on the box. Returns public paths/meta (no to_wxid)."""
    if not content or not str(content).strip():
        raise ValueError("empty_content")
    STAGING.mkdir(parents=True, exist_ok=True)
    nid = notify_id or uuid.uuid4().hex
    run_dir = STAGING / nid
    if run_dir.exists():
        shutil.rmtree(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(run_dir, 0o700)

    # Copy template (already UTF-8 BOM)
    ps1 = run_dir / "send_text_3001.ps1"
    shutil.copyfile(TEMPLATE, ps1)
    os.chmod(ps1, 0o600)

    # Target stub with only to_wxid — never commit elsewhere
    wid = load_to_wxid()
    target_stub = run_dir / "target.json"
    target_stub.write_text(json.dumps({"to_wxid": wid}, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(target_stub, 0o600)

    content_b64 = base64.b64encode(content.encode("utf-8")).decode("ascii")
    (run_dir / "content.b64").write_text(content_b64 + "\n", encoding="ascii")
    os.chmod(run_dir / "content.b64", 0o600)

    meta = load_public_meta()
    machine = meta.get("machine") or "12462f1f-643b-4e92-b8e4-d6187846a0c4"
    # Remote paths suggestion (Windows temp)
    remote_dir = rf"C:\Users\Public\AppData\Local\Temp\wechat-notify-{nid}"
    result = {
        "notify_id": nid,
        "machine_id": machine,
        "box_run_dir": str(run_dir),
        "box_ps1": str(ps1),
        "box_target": str(target_stub),
        "content_b64": content_b64,
        "content_len": len(content),
        "content_preview": content[:60] + ("…" if len(content) > 60 else ""),
        "remote_dir": remote_dir,
        "remote_ps1": remote_dir + r"\send_text_3001.ps1",
        "remote_target": remote_dir + r"\target.json",
        "remote_out": remote_dir + r"\out.json",
        "powershell_args": [
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            remote_dir + r"\send_text_3001.ps1",
            remote_dir + r"\target.json",
            content_b64,
            remote_dir + r"\out.json",
        ],
        "api": "ws://127.0.0.1:8080/ type1000 then type3001 only",
        "cleanup_remote": True,
    }
    manifest = {k: v for k, v in result.items() if k != "content_b64"}
    # keep b64 in manifest file for deliverer but mode 0600
    full = dict(result)
    (run_dir / "manifest.json").write_text(json.dumps(full, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(run_dir / "manifest.json", 0o600)
    # public view without b64 duplication in return is fine; include b64 for agent copy
    return result


def cleanup_bundle(notify_id: str) -> None:
    run_dir = STAGING / notify_id
    if run_dir.exists():
        shutil.rmtree(run_dir, ignore_errors=True)
