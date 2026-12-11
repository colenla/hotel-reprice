#!/usr/bin/env python3
"""Prove hook_entry works even after the reprice `lib` package is loaded."""
from __future__ import annotations

import sys
from pathlib import Path

REPRICE = Path(__import__("os").environ.get("HOSTEX_REPRICE_ROOT", str(Path(__file__).resolve().parents[2] / "engine")))
NOTIFY = Path(__file__).resolve().parents[1]


def main() -> int:
    sys.path.insert(0, str(REPRICE))
    import lib.constants as c  # noqa: F401

    assert "lib" in sys.modules
    assert "hostex-auto-reprice-2230/lib" in (getattr(sys.modules["lib"], "__file__", "") or "")

    try:
        sys.path.insert(0, str(NOTIFY))
        from lib.writer_hook import hook_on_order_live  # noqa: F401

        print("UNEXPECTED: from lib.writer_hook succeeded after reprice lib load")
        return 1
    except ModuleNotFoundError:
        pass

    sys.path.insert(0, str(NOTIFY))
    import hook_entry
    import os

    # Import test only: never attempt a live WeChat send.
    os.environ["WECHAT_NOTIFY_DRY_RUN"] = "1"
    os.environ["WECHAT_NOTIFY_PREPARE_ONLY"] = "1"

    hook_entry.hook_on_order_live(
        event={"kind": "new", "room_type": "豪华单人"},
        summary={"mode": "on_order_live_gated", "n_proposed": 1, "n_to_write": 0, "skipped": [{"skip_reason": "within_min_step_20"}]},
        live=True,
        cached_receipt=False,
    )
    print("hook_entry_after_reprice_lib OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
