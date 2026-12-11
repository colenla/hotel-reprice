#!/usr/bin/env python3
"""Official read-only calendar reverify + evidence pack. Never POST /listings/prices or VPS.

Default: write artifacts to an independent out dir; do not publish READY.
"""
from __future__ import annotations
import argparse, json, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from lib.channel_writer import AuthError
from lib.runtime_paths import reprice_state
from lib.weidian_export import inbox_root
from lib.weidian_reverify import (
    DEFAULT_COMPAT_PAYLOAD,
    canonical_bytes,
    load_token,
    readonly_calendar_transport,
    run_official_reverify,
    sha256_file,
)

def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--inbox", type=Path, default=None)
    ap.add_argument("--ledger", type=Path, default=None)
    ap.add_argument("--out", type=Path, required=True, help="Independent output directory (not morning logs)")
    ap.add_argument("--compat-payload", type=Path, default=DEFAULT_COMPAT_PAYLOAD)
    ap.add_argument("--date-hi", default="2026-11-30")
    ap.add_argument("--mock", action="store_true", help="Use in-process MockTransport (tests only)")
    args = ap.parse_args(argv)
    inbox = args.inbox or inbox_root()
    ledger = args.ledger or (reprice_state() / "strategy_ledger_v1.json")
    if args.mock:
        from lib.channel_writer import MockTransport
        raise SystemExit("use tests for mock; live CLI requires official calendar")
    token = load_token()
    try:
        transport = readonly_calendar_transport(token)
        run = run_official_reverify(
            ledger_path=ledger,
            inbox=inbox,
            transport=transport,
            date_hi=args.date_hi,
            compat_payload=args.compat_payload if args.compat_payload.is_file() else None,
        )
    finally:
        token = None  # noqa
    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    # persist artifacts (no READY)
    slim = {k: v for k, v in run.items() if k not in ("cellResults", "evidencePack", "requestWrap")}
    # include request without huge pack
    if run.get("requestWrap"):
        slim["request"] = run["requestWrap"]["request"]
        slim["evidenceSha256"] = run["requestWrap"]["evidenceSha256"]
        slim["evidencePackSha256"] = run["requestWrap"]["evidencePackSha256"]
        slim["validUntil"] = run["requestWrap"]["validUntil"]
        slim["staleVsClock"] = run["requestWrap"]["staleVsClock"]
    (out / "summary.json").write_text(json.dumps(slim, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out / "cell_results.json").write_text(json.dumps(run.get("cellResults") or [], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if run.get("evidencePack"):
        (out / "evidence_pack.canonical.json").write_bytes(canonical_bytes(run["evidencePack"]) + b"\n")
    if run.get("requestWrap"):
        (out / "reverify.request.json").write_text(
            json.dumps(run["requestWrap"]["request"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    names = [p.name for p in out.iterdir() if p.is_file()]
    sums = "\n".join(f"{sha256_file(out/n)}  {n}" for n in sorted(names)) + "\n"
    (out / "SHA256SUMS.txt").write_text(sums, encoding="utf-8")
    print(json.dumps({
        "out": str(out),
        "ok": run.get("ok"),
        "decision": run.get("decision"),
        "reasons": run.get("reasons"),
        "verifiedAt": run.get("verifiedAt"),
        "scope": run.get("scope"),
        "vpsGeneratedAt": (run.get("bind") or {}).get("bind", {}).get("vpsGeneratedAt"),
        "sourceGeneratedAt": (run.get("bind") or {}).get("bind", {}).get("sourceGeneratedAt"),
        "closedLoop": False,
        "writeReady": False,
    }, ensure_ascii=False, indent=2))
    return 0 if run.get("ok") else 2

if __name__ == "__main__":
    raise SystemExit(main())
