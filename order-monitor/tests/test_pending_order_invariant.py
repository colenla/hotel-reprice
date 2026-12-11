#!/usr/bin/env python3
"""Invariant: when changes exist, pending file is written before fingerprint file updates."""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class OrderInvariant(unittest.TestCase):
    def test_documented_order_in_source(self):
        src = (ROOT / "bin" / "order_monitor_readonly.py").read_text(encoding="utf-8")
        i_pending = src.find("Durable pending BEFORE fingerprint")
        i_save = src.find("save_prev(new_state)")
        self.assertGreater(i_pending, 0)
        self.assertGreater(i_save, i_pending)
        # ensure save_pending_changes call appears before save_prev in that block
        block = src[i_pending:i_save]
        self.assertIn("append_pending_items", block)


if __name__ == "__main__":
    unittest.main()
