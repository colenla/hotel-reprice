"""Stay-night expansion and modify/cancel date unions."""
from __future__ import annotations
from datetime import date, timedelta
from .policy_types import StaySnapshot


def expand_nights(check_in: str, check_out: str) -> list[str]:
    """Nights D with check_in <= D < check_out (Hostex stay-night rule)."""
    a = date.fromisoformat(check_in)
    b = date.fromisoformat(check_out)
    if b <= a:
        return []
    out = []
    d = a
    while d < b:
        out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def nights_for_stay(s: StaySnapshot) -> list[str]:
    return expand_nights(s.check_in, s.check_out)


def eval_nights_for_event(
    stays_before: list[StaySnapshot],
    stays_after: list[StaySnapshot],
    kind: str,
) -> dict[str, set[str]]:
    """Return room_type -> set of stay_dates that must be re-evaluated.

    - created: after nights
    - updated: union of before and after nights (per room_type; if room type changed, both)
    - cancelled: before nights (re-eval only; no auto discount)
    """
    out: dict[str, set[str]] = {}

    def add(rt: str, nights: list[str]) -> None:
        out.setdefault(rt, set()).update(nights)

    if kind == "reservation_created":
        for s in stays_after:
            add(s.room_type, nights_for_stay(s))
    elif kind == "reservation_cancelled":
        for s in stays_before:
            add(s.room_type, nights_for_stay(s))
    else:  # updated / poll_diff
        for s in stays_before:
            add(s.room_type, nights_for_stay(s))
        for s in stays_after:
            add(s.room_type, nights_for_stay(s))
    return out
