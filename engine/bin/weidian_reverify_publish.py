#!/usr/bin/env python3
"""Atomically write the independent reverify tree from a prior official run dir.

READY is OFF by default (schema not finalized). Never POSTs VPS.
"""
from __future__ import annotations
import argparse, json, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from lib.weidian_export import inbox_root
from lib.weidian_reverify import publish_reverify

def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--inbox", type=Path, default=None)
    ap.add_argument("--run-dir", type=Path, required=True)
    ap.add_argument("--write-ready", action="store_true", default=False)
    args = ap.parse_args(argv)
    if args.write_ready:
        print("refusing: --write-ready blocked until joint schema is finalized", file=sys.stderr)
        return 3
    run_dir = args.run_dir
    req = json.loads((run_dir / "reverify.request.json").read_text())
    pack = json.loads((run_dir / "evidence_pack.canonical.json").read_text())
    summary = json.loads((run_dir / "summary.json").read_text())
    cells = json.loads((run_dir / "cell_results.json").read_text())
    wrap = {
        "request": req,
        "evidenceSha256": summary.get("evidenceSha256"),
        "evidencePackSha256": summary.get("evidencePackSha256"),
        "validUntil": summary.get("validUntil"),
        "staleVsClock": summary.get("staleVsClock"),
        "idempotencyKey": req.get("idempotencyKey"),
    }
    run = {
        "ok": bool(summary.get("ok")),
        "decision": summary.get("decision"),
        "reasons": summary.get("reasons") or [],
        "requestWrap": wrap,
        "evidencePack": pack,
        "cellResults": cells,
        "scope": summary.get("scope"),
    }
    # Re-check stale at publish time
    from datetime import datetime
    from lib.weidian_reverify import now_sh
    vu = wrap.get("validUntil")
    if vu:
        try:
            wrap["staleVsClock"] = datetime.fromisoformat(vu) <= now_sh()
        except Exception:
            wrap["staleVsClock"] = True
    pub = publish_reverify(run, inbox=args.inbox or inbox_root(), write_ready=False)
    print(json.dumps(pub, ensure_ascii=False, indent=2))
    return 0 if pub.get("published") else 2

if __name__ == "__main__":
    raise SystemExit(main())
