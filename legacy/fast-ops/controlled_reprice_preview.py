#!/usr/bin/env python3
"""受控跑价 · 独立预览器（默认且强制只预览）。

背景：automation 里 same_day_reprice / weekly_forward_reprice 的 --dry-run
仍会覆盖 last_*_report.json，周更还会写 week_prices_auto_*.json。
因此本脚本：
  1) 永远以 dry-run 调用决策逻辑；
  2) 把报告/派生 JSON 重定向到 fast-ops/out/；
  3) 拦截对 same_day_state / far_promo_state 的写入；
  4) 拦截 hostex_pricing_lib.write_prices / sync_zhukeyun_half 的实写；
  5) 不调用 notify 实发（dry-run 本身跳过微信；并阻断 notify_price_changes）。

本任务/默认路径禁止生产写价。若未来要写，必须另走「新鲜预览 + 用户本轮明确写入
+ 检查快照未过期」门闩；本文件不提供静默写入口。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Callable

from lib_common import load_config, shanghai_now, add_automation_path, write_json

BLOCKED_NAME_PARTS = (
    "same_day_state.json",
    "far_promo_state.json",
    "last_same_day_report.json",
    "last_weekly_report.json",
    "last_hourly_forward_report.json",
    "week_prices_auto_",
    "last_zhukeyun_halfprice_write.json",
    "pending_gmail",
)


def _install_guards(out_dir: Path, auto_dir: Path) -> dict:
    """Monkeypatch Path.write_text + pricing write APIs. Returns audit log dict."""
    audit = {"redirected_writes": [], "blocked_writes": [], "blocked_api": []}

    # Patch pathlib.Path.write_text globally for this process
    from pathlib import Path as P

    orig_write_text = P.write_text

    def guarded_write_text(self, data, *args, encoding=None, errors=None, newline=None, **kwargs):
        s = str(self)
        # allow writes under out_dir and /tmp hostex body
        if s.startswith(str(out_dir)) or s.startswith("/tmp/hostex_api_body"):
            return orig_write_text(
                self, data, *args, encoding=encoding, errors=errors, newline=newline, **kwargs
            )
        for part in BLOCKED_NAME_PARTS:
            if part in s:
                # redirect report-like artifacts
                if "last_same_day_report.json" in s:
                    alt = out_dir / "preview_same_day_report.json"
                elif "last_hourly_forward_report.json" in s:
                    alt = out_dir / "preview_hourly_forward_report.json"
                elif "last_weekly_report.json" in s:
                    alt = out_dir / "preview_weekly_report.json"
                elif "week_prices_auto_" in s:
                    alt = out_dir / Path(s).name.replace("week_prices_auto_", "preview_week_prices_")
                else:
                    audit["blocked_writes"].append(s)
                    raise RuntimeError(f"blocked write to production path: {s}")
                audit["redirected_writes"].append({"from": s, "to": str(alt)})
                return orig_write_text(
                    alt, data, *args, encoding=encoding, errors=errors, newline=newline, **kwargs
                )
        # other writes under automation/ → block
        if str(auto_dir) in s or str(auto_dir.parent) in s and "/hostex-data/" in s:
            # allow reading-only; block unexpected writes in hostex-data except our out
            if "/fast-ops/out/" not in s:
                audit["blocked_writes"].append(s)
                raise RuntimeError(f"blocked unexpected write: {s}")
        return orig_write_text(
            self, data, *args, encoding=encoding, errors=errors, newline=newline, **kwargs
        )

    P.write_text = guarded_write_text  # type: ignore

    import hostex_pricing_lib as hpl

    orig_wp = hpl.write_prices

    def blocked_write_prices(*a, **k):
        audit["blocked_api"].append({"fn": "write_prices", "args0": a[:2] if a else None})
        raise RuntimeError("write_prices blocked in controlled preview")

    hpl.write_prices = blocked_write_prices  # type: ignore

    orig_sync = hpl.sync_zhukeyun_half

    def blocked_sync(*a, **k):
        # allow dry_run=True path that doesn't call write; if called with dry_run False, block
        if k.get("dry_run") is True:
            return orig_sync(*a, **k)
        audit["blocked_api"].append({"fn": "sync_zhukeyun_half"})
        raise RuntimeError("sync_zhukeyun_half real write blocked in controlled preview")

    hpl.sync_zhukeyun_half = blocked_sync  # type: ignore

    try:
        import notify as notify_mod

        def blocked_notify(*a, **k):
            audit["blocked_api"].append({"fn": "notify_price_changes"})
            return {
                "wechat": {
                    "ok": True,
                    "channel": "wechat",
                    "skipped": True,
                    "reason": "controlled preview: notify blocked",
                },
                "email_body": None,
                "ts": shanghai_now().strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai"),
            }

        notify_mod.notify_price_changes = blocked_notify  # type: ignore
    except Exception:
        pass

    return audit


def run_same_day(argv_extra: list[str]) -> int:
    import same_day_reprice as sd

    # keep STATE_PATH as real file for read; dry-run must not save — still guard write_text
    sys.argv = ["same_day_reprice.py", "--dry-run", *argv_extra]
    return int(sd.main())


def run_weekly(argv_extra: list[str]) -> int:
    import weekly_forward_reprice as wf

    sys.argv = ["weekly_forward_reprice.py", "--dry-run", *argv_extra]
    return int(wf.main() or 0)


def main() -> int:
    ap = argparse.ArgumentParser(description="受控跑价独立预览（强制 dry-run + 路径隔离）")
    ap.add_argument("--config", default=None)
    ap.add_argument(
        "--mode",
        choices=["same_day", "hourly", "weekly"],
        required=True,
        help="same_day=当天/D+1/D+2；hourly=小时扫；weekly=周更预览",
    )
    ap.add_argument("--on-order", action="store_true", help="same_day 进单模式")
    ap.add_argument("--date", help="same_day --date")
    ap.add_argument("--as-of", help="weekly/hourly --as-of")
    ap.add_argument(
        "--allow-far-promo-in-preview",
        action="store_true",
        help="仅文档标记；预览仍走脚本默认（不替用户开启新促远量开关）",
    )
    args = ap.parse_args()

    cfg = load_config(args.config)
    out_dir = Path(cfg["out_dir"])
    auto = add_automation_path(cfg)
    audit = _install_guards(out_dir, auto)

    extra: list[str] = []
    try:
        if args.mode == "same_day":
            if args.on_order:
                extra.append("--on-order")
            if args.date:
                extra += ["--date", args.date]
            rc = run_same_day(extra)
            report_guess = out_dir / "preview_same_day_report.json"
        elif args.mode == "hourly":
            extra.append("--hourly")
            if args.as_of:
                extra += ["--as-of", args.as_of]
            rc = run_weekly(extra)
            report_guess = out_dir / "preview_hourly_forward_report.json"
        else:
            if args.as_of:
                extra += ["--as-of", args.as_of]
            rc = run_weekly(extra)
            report_guess = out_dir / "preview_weekly_report.json"
    except Exception as e:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": str(e),
                    "audit": audit,
                    "mode": args.mode,
                },
                ensure_ascii=False,
            )
        )
        return 2

    summary = {
        "ok": True,
        "mode": args.mode,
        "forced_dry_run": True,
        "as_of": shanghai_now().strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai"),
        "exit_code": rc,
        "report_path": str(report_guess) if report_guess.exists() else None,
        "audit": audit,
        "policy_reminders": [
            "D+1/D+2：以前一日9点已落地价为锚，有界下18%上12%；相对变动<3%或差<=10元不动",
            "D+0：不填量降价；有房保持转化",
            "微店 zhukeyun=美团×0.5；Hostex 读回门闩，不以 OTA 滞后为准",
            "同入住日滚动不得重置；不替用户开启促远量或修 rem_0",
            "生产写价需新鲜预览+精确范围+用户本轮明确确认+重读快照未过期；本预览器不写价",
        ],
        "write_gate": "本脚本无写价入口；确认写入须另走生产脚本且用户本轮点名",
    }
    # enrich from report if present
    if report_guess.exists():
        try:
            rep = json.loads(report_guess.read_text(encoding="utf-8"))
            summary["preview_ok"] = rep.get("ok")
            summary["empty_change"] = rep.get("empty_change")
            summary["n_changes"] = len(rep.get("changes") or [])
            summary["dry_run_flag_in_report"] = rep.get("dry_run")
            summary["failures"] = rep.get("failures")
            if args.mode != "same_day":
                summary["n_cells_to_write"] = rep.get("n_cells_to_write") or len(
                    rep.get("changes") or []
                )
                summary["far_lead_promo"] = {
                    "n_trigger": (rep.get("far_lead_promo") or {}).get("n_trigger"),
                    "dry_run": (rep.get("far_lead_promo") or {}).get("dry_run"),
                }
        except Exception as e:
            summary["report_parse_error"] = str(e)

    meta_path = out_dir / f"controlled_preview_meta_{args.mode}.json"
    write_json(meta_path, summary)
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if summary.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
