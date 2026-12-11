#!/usr/bin/env python3
"""Guarantees historical refs are listing-comparable, not raw 合同应得."""
import sys
import unittest
from unittest import skipUnless
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lib.listing_comparable_adr import (
    CALIBER,
    add_extension_amount,
    assert_ref_is_listing_comparable,
    comparable_listing_P,
    contract_times_two_forbidden,
    implied_listing_from_yingde,
    listing_from_receipt_if_now_50off,
    should_keep_for_listing_ref,
    summarize_room_dow,
    weekday_listing_refs,
)


def night(**kw):
    base = {
        "date": "2026-11-01",  # Sunday
        "dow_iso": "7",
        "room_type": "电竞大床",
        "channel_type": "meituan_hotel",
        "channel": "美团",
        "yingde_per": "422.40",
        "received_per": "211.20",
        "subsidy_per": "211.20",
        "nights": "1",
        "exclude": "False",
        "exclude_reason": "",
    }
    base.update(kw)
    return base


class TestRestoreFormulas(unittest.TestCase):
    def test_meituan_yingde_42240_is_listing_480_not_422(self):
        p = implied_listing_from_yingde("422.40")
        self.assertEqual(float(p), 480.0)
        got, method = comparable_listing_P(night())
        self.assertEqual(float(got), 480.0)
        self.assertEqual(method, "meituan_yingde_div_0.88")
        self.assertNotEqual(float(got), 422.40)

    def test_contract_times_two_is_forbidden_and_not_used(self):
        info = contract_times_two_forbidden("316.80")
        self.assertTrue(info["forbidden"])
        self.assertEqual(info["illegal_times_2"], 633.60)
        got, _ = comparable_listing_P(night(yingde_per="316.80", received_per="158.40", subsidy_per="158.40"))
        self.assertEqual(float(got), 360.0)
        self.assertNotEqual(float(got), 633.60)

    def test_ctrip_pre50off_uses_receipt_not_contract_layer(self):
        row = night(
            date="2026-10-22",
            dow_iso="4",
            channel_type="ctrip",
            channel="携程",
            yingde_per="230",
            received_per="202.40",
            subsidy_per="0",
        )
        got, method = comparable_listing_P(row)
        self.assertEqual(method, "ctrip_pre50off_received_times_2_div_0.88")
        self.assertEqual(float(got), 460.0)
        self.assertNotEqual(float(got), 230.0)
        self.assertNotEqual(float(got), 460.0 and 230.0 / 0.88)  # sanity: not yingde/0.88=261.36
        self.assertNotAlmostEqual(float(got), float(230) / 0.88, places=2)

    def test_ctrip_after_cutoff_with_50off_subsidy_uses_yingde_div_088(self):
        row = night(
            date="2026-11-25",
            dow_iso="3",
            channel_type="ctrip",
            channel="携程",
            yingde_per="316.80",
            received_per="158.40",
            subsidy_per="158.40",
        )
        got, method = comparable_listing_P(row)
        self.assertEqual(method, "ctrip_50off_yingde_div_0.88")
        self.assertEqual(float(got), 360.0)


class TestExclusionsAndExtension(unittest.TestCase):
    def test_manual_weidian_zero_excluded(self):
        ok, _ = should_keep_for_listing_ref(night(channel_type="hostex_direct", channel="直连"))
        self.assertFalse(ok)
        ok, _ = should_keep_for_listing_ref(night(channel_type="zhukeyun", channel="微店"))
        self.assertFalse(ok)
        ok, _ = should_keep_for_listing_ref(night(yingde_per="0", received_per="0", listing_p=""))
        self.assertFalse(ok)
        ok, _ = should_keep_for_listing_ref(night())
        self.assertTrue(ok)

    def test_pre_excluded_abnormal_and_coupon_honored(self):
        ok, why = should_keep_for_listing_ref(night(exclude="True", exclude_reason="极端券"))
        self.assertFalse(ok)
        self.assertIn("极端券", why)

    def test_extension_added_back_before_split(self):
        # 2-night Ctrip: ACCOMMODATION 264, extension 228.8 → 492.8 / 2 = 246.40
        total, added, rule = add_extension_amount(264, 228.8, 2, received=220 * 2, total_rate=264, commission=0)
        self.assertTrue(added)
        self.assertAlmostEqual(float(total), 492.8, places=2)
        self.assertAlmostEqual(float(total) / 2, 246.40, places=2)


class TestSummaryDoesNotUseContractAsListing(unittest.TestCase):
    def test_sunday_mix_does_not_report_blended_yingde_as_P_ref(self):
        rows = [
            night(yingde_per="422.40", received_per="211.20", subsidy_per="211.20"),  # listing 480
            night(
                date="2026-04-05",
                channel_type="ctrip",
                channel="携程",
                yingde_per="230",
                received_per="202.40",
                subsidy_per="0",
            ),  # listing 460
            night(channel_type="hostex_direct", channel="直连", yingde_per="200", received_per="200"),
        ]
        s = summarize_room_dow(rows, "电竞大床", 7)
        self.assertEqual(s["caliber"], CALIBER)
        self.assertTrue(s["P_ref_is_listing_comparable"])
        self.assertEqual(s["P_ref_primary"], 480.0)  # meituan median preferred
        self.assertEqual(s["meituan"]["P_ref_primary"], 480.0)
        self.assertEqual(s["ctrip"]["P_ref_primary"], 460.0)
        # Blended 合同应得 would be (422.40+230)/2 = 326.20, or with direct (422.4+230+200)/3=284.13
        yingde_blend = s["meituan"]["contract_yingde_diagnostic_only"]["mean"]
        self.assertEqual(yingde_blend, 422.40)
        self.assertNotEqual(s["P_ref_primary"], yingde_blend)
        self.assertTrue(s["meituan"]["contract_yingde_diagnostic_only"]["do_not_compare_to_listing_P"])
        self.assertEqual(s["n_kept"], 2)
        self.assertTrue(s["excluded_counts"])

    def test_extreme_high_does_not_become_hard_mean_anchor(self):
        rows = [
            night(room_type="豪华单人", yingde_per="253.44", received_per="126.72", subsidy_per="126.72"),  # 288
            night(room_type="豪华单人", date="2026-11-08", yingde_per="255.20", received_per="140.36", subsidy_per="114.84"),  # 290
            night(
                room_type="豪华单人",
                date="2026-11-15",
                yingde_per="1240.80",
                received_per="682.44",
                subsidy_per="558.36",
            ),  # 1410
        ]
        s = summarize_room_dow(rows, "豪华单人", 7)
        self.assertEqual(s["meituan"]["n"], 3)
        self.assertGreaterEqual(s["meituan"]["mean"], 600)  # pulled up
        self.assertLess(s["meituan"]["mean_robust"], 400)
        self.assertEqual(s["P_ref_primary"], s["meituan"]["median"])
        self.assertNotEqual(s["P_ref_primary"], s["meituan"]["mean"])
        self.assertIn("skewed_by_extreme_high_mean_uses_robust", s["meituan"]["flags"])

    def test_thin_sample_flagged(self):
        rows = [night(room_type="电竞四人", yingde_per="528.00", received_per="264.00", subsidy_per="264.00")]
        s = summarize_room_dow(rows, "电竞四人", 7)
        self.assertIn("thin_sample_not_a_hard_anchor", s["flags"])
        self.assertIn("thin_sample_not_a_hard_anchor", s["meituan"]["flags"])


class TestGuardRejectsOldMorningCaliber(unittest.TestCase):
    def test_old_weekday_adr_payload_is_rejected(self):
        old = {
            "caliber": "realized_complete_stay_nights_contract_ADR_even_split_ACCOMMODATION_plus_recorded_subsidy_no_commission",
            "ADR_合同应得": "354.09",
            "nights": 40,
        }
        errs = assert_ref_is_listing_comparable(old)
        self.assertIn("contract_yingde_passed_as_listing", errs)

    def test_confirmed_payload_is_accepted_and_not_equal_to_yingde(self):
        rows = [night(), night(date="2026-11-08", yingde_per="404.80", received_per="202.40", subsidy_per="202.40")]
        s = summarize_room_dow(rows, "电竞大床", 7)
        errs = assert_ref_is_listing_comparable(s)
        self.assertEqual(errs, [])
        self.assertNotEqual(s["P_ref_primary"], s["meituan"]["contract_yingde_diagnostic_only"]["mean"])

    @skipUnless(False, 'sanitized package ships placeholder listing_comparable CSV only')
    def test_default_pack_sunday_dianjing_dachuang_near_confirmed_review(self):
        # Live pack used by the engine; must not yield the old 354-as-listing figure.
        bundle = weekday_listing_refs()
        self.assertEqual(bundle["caliber"], CALIBER)
        sun = bundle["by_room"]["电竞大床"]["7"]
        self.assertEqual(assert_ref_is_listing_comparable(sun), [])
        self.assertGreater(sun["P_ref_primary"], 400)
        self.assertNotAlmostEqual(sun["P_ref_primary"], 354.09, places=0)
        # Confirmed review: Meituan Sunday listing mean/median 468.89/460 (n listing 27 of 28)
        self.assertEqual(sun["meituan"]["median"], 460.0)
        self.assertAlmostEqual(sun["meituan"]["mean"], 468.89, places=2)
        yingde = sun["meituan"]["contract_yingde_diagnostic_only"]["mean"]
        self.assertNotAlmostEqual(sun["P_ref_primary"], yingde, places=0)


if __name__ == "__main__":
    unittest.main()
