"""Shared list of known Meituan 超团 (super group-buy) listings to skip.

These Hostex listing IDs are not hangpai and cannot be changed via the official
price API. Calendar reads may return 403; price POSTs must never be sent.
Morning readonly pull, on-order verify, official reconcile, and the writer
must all import this list — do not scatter a second hardcoded copy.

Hangpai listings for the same room types remain readable and writable.

In this sanitized tree the IDs come from env/config placeholders. Put your
own known 超团 listing ids in config/chaotuan_listings.example.json (copy to
chaotuan_listings.json) or set HOSTEX_CHAOTUAN_LISTINGS=id1,id2.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from .constants import REPO_ROOT

CHAOTUAN_CHANNEL = "meituan_hotel"


def _load_ids() -> frozenset[str]:
    env = os.environ.get("HOSTEX_CHAOTUAN_LISTINGS", "").strip()
    if env:
        return frozenset(x.strip() for x in env.split(",") if x.strip())
    path = Path(
        os.environ.get(
            "HOSTEX_CHAOTUAN_LISTINGS_FILE",
            str(REPO_ROOT / "config" / "chaotuan_listings.example.json"),
        )
    )
    if not path.is_file():
        return frozenset()
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        items = raw.get("listing_ids") or raw.get("ids") or []
    else:
        items = raw
    return frozenset(str(x).strip() for x in items if str(x).strip())


CHAOTUAN_LISTING_IDS = _load_ids()


def listing_key(channel_type: str, listing_id: str) -> str:
    return f"{channel_type}:{listing_id}"


def chaotuan_listing_keys() -> frozenset[str]:
    return frozenset(listing_key(CHAOTUAN_CHANNEL, lid) for lid in CHAOTUAN_LISTING_IDS)


def is_chaotuan_id(listing_id: str | None) -> bool:
    if listing_id is None:
        return False
    s = str(listing_id).strip()
    if s in CHAOTUAN_LISTING_IDS:
        return True
    if ":" in s:
        return s.split(":", 1)[-1] in CHAOTUAN_LISTING_IDS
    return False


def is_chaotuan_key(channel_type: str | None, listing_id: str | None) -> bool:
    if is_chaotuan_id(listing_id):
        if not channel_type or str(channel_type) == CHAOTUAN_CHANNEL:
            return True
        return True
    if channel_type and listing_id:
        return listing_key(str(channel_type), str(listing_id)) in chaotuan_listing_keys()
    return False


def skip_record(room_type: str, channel_type: str, listing_id: str, *, error_code=None, reason: str = "known_chaotuan_skipped") -> dict:
    rec = {
        "room_type": room_type,
        "channel_type": channel_type,
        "listing_id": str(listing_id),
        "reason": reason,
        "note": "super_group_calendar_skipped",
    }
    if error_code is not None:
        rec["error_code"] = error_code
    return rec


def hangpai_targets(targets: list[tuple[str, str, str]]) -> list[tuple[str, str, str]]:
    """Drop known 超团 listings from a build_targets() row."""
    return [(ch, lid, mode) for ch, lid, mode in targets if not is_chaotuan_id(lid)]
