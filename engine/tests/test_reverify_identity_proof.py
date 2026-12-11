#!/usr/bin/env python3
"""Identity-proof reverify tests require jsonschema+referencing+contract trees.

Omitted from the sanitized offline package; run against a full contracts checkout.
"""
from __future__ import annotations
import unittest

@unittest.skip("reverify identity-proof contracts/jsonschema/referencing omitted from sanitized package")
class TestReverifyIdentityProofOmitted(unittest.TestCase):
    def test_placeholder(self):
        self.assertTrue(True)

if __name__ == "__main__":
    unittest.main()
