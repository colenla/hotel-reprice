#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import json
import math
import unittest
from unittest import skipUnless
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(ROOT))

from lib.reverify_fen_compare import (
    NOTE_EXACT,
    NOTE_MISMATCH,
    NOTE_NET,
    RULE_ID,
    classify_channel,
    compare_official_fen,
    weidian_half_fen,
    yuan_to_fen_exact,
)
from lib.weidian_reverify import canonical_bytes, compare_official

WRITER = ROOT / "lib" / "channel_writer.py"
# Updated 2026-11-28 after authorized chaotuan pre-exclude / same-price skip in channel_writer.py (user t218u). Still must not embed fen-compare rule id.
WRITER_SHA256 = "be8a6703dc2b344546e5f9cc669fe615913b3387c453561e2e22e1f801e2c3a5"
VECTORS = ROOT / "lib" / "reverify_fen_vectors.json"
FIXTURE = Path(
    "/workspace/deliverables/keyi-weidian-reverify-prep/observations/official-20261121-0828"
)
QUOTES_SHA = "55e61765e11ff4e83800d508600261f97d1dace1d20b06209cad775e33cb9bdc"


class TestWriterUntouched(unittest.TestCase):
    def test_channel_writer_bytes_unchanged(self):
        sha = hashlib.sha256(WRITER.read_bytes()).hexdigest()
        self.assertEqual(sha, WRITER_SHA256)
        text = WRITER.read_text()
        self.assertIn("def verify_official_readback", text)
        # reverify integer module must not have been copied into the writer
        self.assertNotIn("keyi.weidian-reverify-fen-compare.v1", text)


class TestIntegerFenVectors(unittest.TestCase):
    def test_vectors_and_formulas(self):
        raw = VECTORS.read_bytes()
        doc = json.loads(raw.decode("utf-8"))
        self.assertEqual(doc["ruleId"], RULE_ID)
        self.assertIn("abs(observedFen * 100 - Pfen * 88) <= max(30000, 3 * Pfen)", doc["formulas"]["ctripNetClosed"])
        n_ok = 0
        for v in doc["vectors"]:
            raw_obs = v.get("observed_yuan_raw")
            if v.get("observed_special") == "NaN":
                raw_obs = float("nan")
            got = classify_channel(
                v["channel_type"],
                v["P_strategy_yuan"],
                observed_fen=v.get("observed_fen_input"),
                observed_yuan_raw=raw_obs,
            )
            self.assertIs(got["ok"], v["expect_ok"], v["name"])
            self.assertIs(got["ok"] is True or got["ok"] is False, True)
            self.assertIsNot(got["ok"], 1)
            self.assertIsNot(got["ok"], 0)
            self.assertEqual(got["note"], v["expect_note"], v["name"])
            self.assertEqual(got["fen_parse"], v["expect_fen_parse"], v["name"])
            n_ok += 1
        self.assertEqual(n_ok, 25)

    def test_ok_is_real_bool_not_int(self):
        got = classify_channel("ctrip", 430, observed_fen=43000, observed_yuan_raw=430)
        self.assertIs(got["ok"], True)
        self.assertIsNot(got["ok"], 1)
        bad = classify_channel("ctrip", 430, observed_fen=42999, observed_yuan_raw=429.99)
        self.assertIs(bad["ok"], False)
        self.assertIsNot(bad["ok"], 0)

    def test_advertised_p430_closed_edges_and_exact(self):
        cases = [
            (43000, True, NOTE_EXACT),
            (42999, False, NOTE_MISMATCH),
            (36550, True, NOTE_NET),
            (36549, False, NOTE_MISMATCH),
            (39130, True, NOTE_NET),
            (39131, False, NOTE_MISMATCH),
        ]
        for ofen, ok, note in cases:
            got = classify_channel("ctrip", 430, observed_fen=ofen)
            self.assertIs(got["ok"], ok, ofen)
            self.assertEqual(got["note"], note, ofen)
            self.assertEqual(got["expected_fen"], 43000)

    def test_p170_and_low_price_three_yuan_floor(self):
        self.assertEqual(max(30000, 3 * 17000), 51000)
        self.assertEqual(max(30000, 3 * 5000), 30000)
        self.assertIs(classify_channel("ctrip", 170, observed_fen=14450)["ok"], True)
        self.assertIs(classify_channel("ctrip", 170, observed_fen=14449)["ok"], False)
        self.assertIs(classify_channel("ctrip", 170, observed_fen=15470)["ok"], True)
        self.assertIs(classify_channel("ctrip", 170, observed_fen=15471)["ok"], False)
        self.assertIs(classify_channel("ctrip", 50, observed_fen=4100)["ok"], True)
        self.assertIs(classify_channel("ctrip", 50, observed_fen=4099)["ok"], False)

    def test_missing_non_exact_bool_nan(self):
        miss = classify_channel("ctrip", 430, observed_yuan_raw=None)
        self.assertIs(miss["ok"], False)
        self.assertEqual(miss["fen_parse"], "missing")
        ne = classify_channel("ctrip", 430, observed_yuan_raw="378.401")
        self.assertIs(ne["ok"], False)
        self.assertEqual(ne["fen_parse"], "not_exact_fen")
        bl = classify_channel("ctrip", 430, observed_yuan_raw=True)
        self.assertIs(bl["ok"], False)
        self.assertEqual(bl["fen_parse"], "bool_not_money")
        nan = classify_channel("ctrip", 430, observed_yuan_raw=float("nan"))
        self.assertTrue(math.isnan(float("nan")))
        self.assertIs(nan["ok"], False)
        self.assertEqual(nan["fen_parse"], "nan_or_inf")
        self.assertEqual(yuan_to_fen_exact(True), (None, "bool_not_money"))

    def test_meituan_tiktok_and_half_even(self):
        self.assertEqual(weidian_half_fen(430), 21500)
        self.assertEqual(weidian_half_fen(215), 10800)
        self.assertIs(classify_channel("meituan_hotel", 430, observed_fen=43000)["ok"], True)
        self.assertIs(classify_channel("meituan_hotel", 430, observed_fen=37840)["ok"], False)
        self.assertIs(classify_channel("tiktok", 430, observed_fen=21500)["ok"], True)
        self.assertIs(classify_channel("tiktok", 430, observed_fen=43000)["ok"], False)
        self.assertEqual(classify_channel("tiktok", 215, observed_fen=10800)["note"], NOTE_EXACT)

    def test_does_not_trust_writer_ok_bool(self):
        quote = {
            "channel_type": "ctrip",
            "listing_id": "x",
            "stay_date": "2026-11-22",
            "observed_yuan_raw": 429.99,
            "observed_fen": 42999,
            "ok": True,  # misleading writer-style flag must be ignored
            "note": "exact",
        }
        got = classify_channel("ctrip", 430, quote=quote)
        self.assertIs(got["ok"], False)
        self.assertEqual(got["note"], NOTE_MISMATCH)
        self.assertTrue(got["writerOkUnused"])


class TestOfficial270FixtureOffline(unittest.TestCase):
    @skipUnless(False, 'official 270-quote fixture omitted from sanitized package')
    def test_rejudge_270_quotes_without_new_pull(self):
        quotes_path = FIXTURE / "official_quotes.json"
        self.assertEqual(hashlib.sha256(quotes_path.read_bytes()).hexdigest(), QUOTES_SHA)
        quotes = json.loads(quotes_path.read_text())
        self.assertEqual(len(quotes), 270)
        cells_prev = json.loads((FIXTURE / "cell_results.json").read_text())
        cells = [
            {"stay_date": c["stay_date"], "room_type": c["room_type"], "P_proposed": c["P_strategy_yuan"]}
            for c in cells_prev
        ]
        results, missing, extra = compare_official(cells, quotes)
        self.assertEqual(missing, [])
        self.assertEqual(extra, [])
        # Fixture still has 270 quotes, including 30 known 超团 Meituan rows.
        # Hangpai-only compare: 80 ctrip + 80 tiktok + 80 hangpai meituan = 240.
        n = sum(len(c["channels"]) for c in results)
        self.assertEqual(n, 240)
        self.assertEqual(sum(1 for c in results for ch in c["channels"] if ch["ok"] is True), 240)
        self.assertEqual(sum(1 for c in results if c["ok"] is True), 80)
        notes = {}
        for c in results:
            for ch in c["channels"]:
                self.assertIsInstance(ch["ok"], bool)
                self.assertIs(ch["ok"] is True or ch["ok"] is False, True)
                key = f"{ch['channel_type']}:{ch['note']}"
                notes[key] = notes.get(key, 0) + 1
        self.assertEqual(notes["ctrip:net_approx_0.88_compatible_not_frontend"], 80)
        self.assertEqual(notes["meituan_hotel:exact"], 80)
        self.assertEqual(notes["tiktok:exact"], 80)
        # same function used by compare_official_fen
        results2, _, _ = compare_official_fen(cells, quotes)
        self.assertEqual(
            [(c["stay_date"], c["roomTypeId"], c["ok"]) for c in results],
            [(c["stay_date"], c["roomTypeId"], c["ok"]) for c in results2],
        )


if __name__ == "__main__":
    unittest.main()
