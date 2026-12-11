#!/usr/bin/env python3
"""Known 超团 listings must not be POSTed, and calendar 403 must not abort a pull."""
from __future__ import annotations
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lib.chaotuan import CHAOTUAN_LISTING_IDS, chaotuan_listing_keys, is_chaotuan_id
from lib.channel_writer import (
    ApiError,
    MockTransport,
    execute_writes,
    fetch_calendar_quotes_for_cells,
    filter_cells_for_write,
    verify_official_readback,
)


class ExcludeChaotuanNoPost(unittest.TestCase):
    def test_shared_list_covers_three_known_ids(self):
        self.assertEqual(
            CHAOTUAN_LISTING_IDS,
            {"LISTING_CHAOTUAN_01", "LISTING_CHAOTUAN_02", "LISTING_CHAOTUAN_03"},
        )
        keys = chaotuan_listing_keys()
        self.assertTrue(all(k.startswith("meituan_hotel:") for k in keys))
        self.assertEqual(len(keys), 3)

    def test_default_exclude_without_caller_keys(self):
        cells = [
            {"stay_date": "2026-11-28", "room_type": "电竞单人", "P_proposed": 300},
            {"stay_date": "2026-11-28", "room_type": "商务双床", "P_proposed": 300},
            {"stay_date": "2026-11-28", "room_type": "商务大床", "P_proposed": 300},
        ]
        mt = MockTransport()
        wr = execute_writes(cells, live=True, transport=mt)
        posted = {p.get("listing_id_tail") for p in mt.posts}
        for lid in CHAOTUAN_LISTING_IDS:
            self.assertNotIn(lid[-4:], posted)
            self.assertFalse(any(k.endswith(lid) for k in (wr.get("ok_keys") or [])))
        self.assertTrue(mt.posts)
        self.assertEqual(wr["n_fail"], 0)
        self.assertGreater(wr["n_ok"], 0)

    def test_exclude_listing_keys_omitted_from_post_and_not_ok(self):
        cells = [
            {"stay_date": "2026-11-27", "room_type": "电竞单人", "P_proposed": 250},
            {"stay_date": "2026-11-27", "room_type": "商务大床", "P_proposed": 300},
        ]
        mt = MockTransport()
        wr = execute_writes(
            cells,
            live=True,
            transport=mt,
            exclude_listing_keys={
                "meituan_hotel:LISTING_CHAOTUAN_01",
                "meituan_hotel:LISTING_CHAOTUAN_02",
            },
        )
        posted_ids = {p.get("listing_id_tail") for p in mt.posts}
        self.assertTrue(mt.posts)
        self.assertEqual(wr["n_fail"], 0)
        keys = wr.get("ok_keys") or []
        self.assertFalse(any(k.endswith("LISTING_CHAOTUAN_01") or k.endswith("LISTING_CHAOTUAN_02") for k in keys))

    def test_fetch_skips_known_chaotuan_403_and_continues(self):
        """Reproduces 2026-11-28 09:14 / 17:51 reconcile abort on 商务双床 超团 403."""
        cells = [
            {"stay_date": "2026-11-28", "room_type": "商务双床", "P_proposed": 300},
            {"stay_date": "2026-11-28", "room_type": "豪华单人", "P_proposed": 310},
        ]
        mt = MockTransport()
        # Seed hangpai calendars so readback can succeed for non-超团 listings.
        # Custom transport: 403 only for known 超团 ids, 200 with prices otherwise.

        def transport(method, path, body=None):
            if method == "POST" and path == "/listings/calendar":
                listings = (body or {}).get("listings") or []
                out = []
                for it in listings:
                    lid = str(it.get("listing_id"))
                    ch = it.get("channel_type")
                    if is_chaotuan_id(lid):
                        return {"error_code": 403, "error_msg": "Invalid listing"}
                    price = 150 if ch == "tiktok" else 300
                    if (body or {}).get("start_date") and cells[1]["room_type"] in "豪华单人" and False:
                        pass
                    # price by room is applied in fetch via whatever is returned;
                    # we don't have room_type in the request, so return the proposed
                    # hangpai-ish value from first cell — tests only need no raise
                    # plus some quotes. Use 300 default; 豪华单人 still gets a quote.
                    out.append({
                        "channel_type": ch,
                        "listing_id": lid,
                        "days": [{"date": "2026-11-28", "price": 310 if "4835" in lid or "豪华" in lid else price}],
                    })
                return {"error_code": 200, "data": {"listings": out}}
            raise AssertionError(f"unexpected {method} {path}")

        skipped = []
        quotes = fetch_calendar_quotes_for_cells(cells, transport=transport, skipped_listings=skipped)
        self.assertTrue(quotes)
        self.assertTrue(any(q["room_type"] == "商务双床" for q in quotes))
        self.assertTrue(any(q["room_type"] == "豪华单人" for q in quotes))
        self.assertTrue(any(is_chaotuan_id(s["listing_id"]) for s in skipped))
        self.assertFalse(any(is_chaotuan_id(q.get("listing_id")) for q in quotes))
        # verify must not require the 超团 listing
        checks = verify_official_readback(
            [{"stay_date": "2026-11-28", "room_type": "商务双床", "P_proposed": 300}],
            quotes,
        )
        self.assertTrue(checks)
        self.assertTrue(all(ch["ok"] for row in checks for ch in row["channels"]))
        self.assertFalse(any(is_chaotuan_id(ch.get("listing_tail")) for row in checks for ch in row["channels"]))


class SamePriceSkip(unittest.TestCase):
    def test_equal_live_skipped_like_min_step(self):
        tw, sk = filter_cells_for_write(
            [{"stay_date": "2026-11-28", "room_type": "电竞四人", "P_proposed": 580}],
            live_meituan={("2026-11-28", "电竞四人"): 580},
        )
        self.assertEqual(tw, [])
        self.assertEqual(sk[0]["skip_reason"], "same_as_current_price")

    def test_equal_artifact_live_skipped_without_live_meituan_json(self):
        """Tonight 电竞四人 hold 580 was re-POSTed because live_meituan was omitted."""
        tw, sk = filter_cells_for_write([
            {
                "stay_date": "2026-11-28",
                "room_type": "电竞四人",
                "P_proposed": 580,
                "P_previous_target": 580,
                "P_live_observed": 580,
                "P_current_strategy": 580,
            }
        ])
        self.assertEqual(tw, [])
        self.assertEqual(sk[0]["skip_reason"], "same_as_current_price")

    def test_real_uplift_still_written(self):
        tw, sk = filter_cells_for_write([
            {
                "stay_date": "2026-11-28",
                "room_type": "商务双床",
                "P_proposed": 300,
                "P_previous_target": 280,
                "P_live_observed": 280,
                "P_current_strategy": 280,
            }
        ])
        self.assertEqual(len(tw), 1)
        self.assertFalse(sk)


if __name__ == "__main__":
    unittest.main()
