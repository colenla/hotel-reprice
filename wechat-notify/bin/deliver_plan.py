#!/usr/bin/env python3
"""Print a concrete deliver plan for one staged notify_id (no secrets)."""
from __future__ import annotations
import json, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
nid = sys.argv[1] if len(sys.argv) > 1 else ""
man = ROOT / "staging" / nid / "manifest.json"
if not man.exists():
    print(json.dumps({"error": "missing_manifest", "notify_id": nid}, ensure_ascii=False))
    raise SystemExit(2)
m = json.loads(man.read_text(encoding="utf-8"))
# strip to_wxid if somehow present; never print content_b64 in chat if huge — keep for agent tool use via file
public = {k: m[k] for k in m if k not in {"content_b64"} or True}
# Actually content_b64 is needed for powershell args; it's not a secret. to_wxid is only in target.json file.
if "to_wxid" in json.dumps(public):
    public = {k: v for k, v in public.items() if "wxid" not in k.lower()}
print(json.dumps({
    "notify_id": m["notify_id"],
    "machine_id": m["machine_id"],
    "box_ps1": m["box_ps1"],
    "box_target": m["box_target"],
    "remote_dir": m["remote_dir"],
    "remote_ps1": m["remote_ps1"],
    "remote_target": m["remote_target"],
    "remote_out": m["remote_out"],
    "content_preview": m.get("content_preview"),
    "content_b64_file": str(ROOT / "staging" / nid / "content.b64"),
    "powershell_command_template": "powershell -NoProfile -ExecutionPolicy Bypass -File REMOTE_PS1 REMOTE_TARGET CONTENT_B64 REMOTE_OUT",
}, ensure_ascii=False, indent=2))
