"""Channel price mapping — no writes here."""
from __future__ import annotations
from .constants import CHANNELS_FULL_P, CHANNELS_HALF


def channel_price(P: int, channel: str) -> int:
    if channel in CHANNELS_HALF:
        return int(round(P / 2))
    if channel in CHANNELS_FULL_P:
        return int(P)
    raise ValueError(f"channel_not_in_engine:{channel}")


def plan_for_P(P: int) -> dict:
    return {
        "meituan_hotel": channel_price(P, "meituan_hotel"),
        "ctrip": channel_price(P, "ctrip"),
        "tiktok": channel_price(P, "tiktok"),
        "zhukeyun": None,
        "ministore": None,
        "note": "ctrip write sell P; ~0.88 calendar readback is net display not second sell",
    }
