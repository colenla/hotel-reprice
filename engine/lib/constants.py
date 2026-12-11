"""Defaults for the auto-reprice engine. Override with environment variables.

This sanitized tree has no host tokens, listing ids, or production paths.
Copy the example config files and point the variables at your own files.
"""
from __future__ import annotations

import os
from pathlib import Path

# Repo root: .../engine/lib/constants.py -> repo root is parents[2]
REPO_ROOT = Path(__file__).resolve().parents[2]
ENGINE_ROOT = Path(__file__).resolve().parents[1]

MASTER_POLICY_VERSION = os.environ.get(
    "HOSTEX_MASTER_POLICY_VERSION", "2026-11-19-t30-user"
)
# Date execution restriction removed (unbounded authorization). Not an unbounded API query.
WRITE_DATE_LO = None
WRITE_DATE_HI = None
MORNING_CLOCK = os.environ.get("HOSTEX_MORNING_CLOCK", "08:00")  # Asia/Shanghai
PROTECTION_UNTIL_CLOCK = os.environ.get("HOSTEX_PROTECTION_UNTIL_CLOCK", "08:00")
MIN_STEP = int(os.environ.get("HOSTEX_MIN_STEP", "20"))
# Morning job: restore today to monthly base, then volume-markdown only the next 2–3 days.
MORNING_FUTURE_DAYS = int(os.environ.get("HOSTEX_MORNING_FUTURE_DAYS", "3"))
MORNING_FUTURE_DAYS_ALLOWED = (2, 3)
CHANNELS_FULL_P = tuple(
    x.strip()
    for x in os.environ.get("HOSTEX_CHANNELS_FULL_P", "meituan_hotel,ctrip").split(",")
    if x.strip()
)
CHANNELS_HALF = tuple(
    x.strip()
    for x in os.environ.get("HOSTEX_CHANNELS_HALF", "tiktok").split(",")
    if x.strip()
)
BASE = os.environ.get("HOSTEX_API_BASE", "https://api.myhostex.com/v3").rstrip("/")

_DEFAULT_SECRET = REPO_ROOT / "config" / "secrets" / "hostex-access-token"
TOKEN_PATH = os.environ.get("HOSTEX_ACCESS_TOKEN_FILE", str(_DEFAULT_SECRET))
TOKEN_FALLBACK = os.environ.get("HOSTEX_ACCESS_TOKEN_FALLBACK", TOKEN_PATH)

ANCHOR_CSV = os.environ.get(
    "HOSTEX_ANCHOR_CSV",
    str(REPO_ROOT / "config" / "history" / "anchor_ledger.example.csv"),
)
MAP_PATH = os.environ.get(
    "HOSTEX_LISTING_MAP",
    str(REPO_ROOT / "config" / "listing_map.example.json"),
)
TT_PATH = os.environ.get(
    "HOSTEX_TIKTOK_SYNC",
    str(REPO_ROOT / "config" / "tiktok_price_sync.example.json"),
)
