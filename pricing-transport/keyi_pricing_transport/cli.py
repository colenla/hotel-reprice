from __future__ import annotations

import argparse
import json
import time
from datetime import datetime
from pathlib import Path
from .apply import apply_once
from .http_post import live_poster, live_reverify_poster
from .model import ALLOWED_ENDPOINT, ALLOWED_REVERIFY_ENDPOINT, SHANGHAI
from .readback import sqlite_identity, sqlite_reader
from .reverify_apply import apply_reverify_once
from .watch import watch_once


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="把改价 inbox 送到测试 VPS 的唯一 writer。不读取共享目录里的凭据。")
    sub = parser.add_subparsers(dest="cmd", required=True)
    apply = sub.add_parser("apply")
    apply.add_argument("--current", type=Path, required=True)
    apply.add_argument("--state", type=Path, default=Path("/var/lib/keyi-pricing-transport/delivery"))
    apply.add_argument("--lock", type=Path, default=Path("/run/keyi-pricing-transport.lock"))
    apply.add_argument("--endpoint", default=ALLOWED_ENDPOINT)
    apply.add_argument("--token-file", type=Path, default=Path("/etc/keyi-pricing-push.token"))
    apply.add_argument("--db", type=Path, default=Path("/var/lib/keyi-sandbox/sandbox.sqlite"))
    reverify = sub.add_parser("reverify")
    reverify.add_argument("--current", type=Path, required=True)
    reverify.add_argument("--outbox", type=Path, default=None)
    reverify.add_argument("--lock", type=Path, default=Path("/run/keyi-pricing-transport.lock"))
    reverify.add_argument("--endpoint", default=ALLOWED_REVERIFY_ENDPOINT)
    reverify.add_argument("--token-file", type=Path, default=Path("/etc/keyi-pricing-push.token"))
    watch = sub.add_parser("watch")
    watch.add_argument("--inbox", type=Path, required=True)
    watch.add_argument("--once", action="store_true")
    watch.add_argument("--interval", type=float, default=5.0)
    watch.add_argument("--ssh-target", default="")
    args = parser.parse_args(argv)
    if args.cmd == "apply":
        ack = apply_once(
            args.current,
            args.state,
            live_poster(args.endpoint, args.token_file),
            sqlite_reader(args.db),
            lambda: datetime.now(SHANGHAI),
            args.lock,
            sqlite_identity(args.db),
        )
        print(json.dumps(ack, ensure_ascii=False))
        return 0 if ack.get("readbackMatched") is True else 2
    if args.cmd == "reverify":
        outbox = args.outbox or (args.current.parent / "outbox")
        ack = apply_reverify_once(
            args.current,
            live_reverify_poster(args.endpoint, args.token_file),
            lambda: datetime.now(SHANGHAI),
            args.lock,
            outbox,
        )
        print(json.dumps(ack, ensure_ascii=False))
        return 0 if ack.get("readbackMatched") else 2
    while True:
        watch_once(args.inbox, Path("/var/lib/keyi-pricing-transport/stage"), _remote_apply(args.ssh_target))
        if args.once:
            return 0
        time.sleep(args.interval)


def _remote_apply(target: str):
    def run(current: Path) -> dict:
        if not target:
            raise SystemExit("没有 --ssh-target。box 上的 watch 不会自己 POST。")
        from .ssh import copy_command, remote_apply_command, run_checked
        import json as jsonlib
        remote = f"/var/lib/keyi-pricing-transport/incoming/{current.name}"
        run_checked(copy_command(target, current, remote))
        text = run_checked(remote_apply_command(target, remote))
        return jsonlib.loads(text)
    return run


if __name__ == "__main__":
    raise SystemExit(main())
