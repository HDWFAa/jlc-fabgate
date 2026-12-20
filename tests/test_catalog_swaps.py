"""Regression tests for all 23 Muse D.json substitution pairs and C.json audit tags (v4.1 Stage 11)."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from jlc_fabgate.catalog import OfflineCatalog

# Exact 23 pairs from Muse D.json (2026-12-20):
# (extended_lcsc, basic_lcsc, expect_safe_match, rationale)
MUSE_D_SUBSTITUTION_PAIRS = [
    ("C60490", "C25744", True, "0402 10k ±1% 62.5mW 50V exact match"),
    ("C105637", "C11702", True, "0402 1k ±5% -> ±1% upgrade"),
    ("C6637747", "C25792", False, "0402 47k 125mW MUST NOT downgrade to 62.5mW"),
    ("C82868", "C25768", True, "0402 22k ±1% 62.5mW voltage unspecified -> 50V basic"),
    ("C416353", "C25744", False, "0402 10k ±0.5% MUST NOT downgrade to ±1%"),
    ("C140217", "C25076", True, "0402 100R ±1% 62.5mW voltage unspecified -> 50V basic"),
    ("C140197", "C11702", True, "0402 1k ±1% 62.5mW voltage unspecified -> 50V basic"),
    ("C100050", "C21190", False, "0603 1k ±0.5% MUST NOT downgrade to ±1%"),
    ("C105578", "C22935", True, "0603 1M ±1% 100mW 75V exact match"),
    ("C5859590", "C23162", False, "0603 4.7k 200mW MUST NOT downgrade to 100mW"),
    ("C20142029", "C23179", False, "0603 470R 200mW MUST NOT downgrade to 100mW"),
    ("C115324", "C25804", True, "0603 10k ±1% 50V -> 75V upgrade"),
    ("C136582", "C21189", True, "0603 0R ±1% 100mW voltage unspecified -> 75V basic"),
    ("C169849", "C25804", False, "0603 10k 150V MUST NOT downgrade to 75V"),
    ("C140868", "C17414", True, "0805 10k ±1% 125mW 150V exact match"),
    ("C20627023", "C17513", False, "0805 1k ±0.5% MUST NOT downgrade to ±1%"),
    ("C191557", "C17414", False, "0805 10k ±0.5% MUST NOT downgrade to ±1%"),
    ("C79496", "C17513", True, "0805 1k ±1% 125mW voltage unspecified -> 150V basic"),
    ("C17573633", "C17714", True, "0805 47R ±5% -> ±1% upgrade"),
    ("C1883542", "C17902", True, "1206 10k ±1% 250mW 200V exact match"),
    ("C7068150", "C4410", True, "1206 1k ±1% 250mW voltage unspecified -> 200V basic"),
    ("C47118733", "C17902", True, "1206 10k ±1% 250mW voltage unspecified -> 200V basic"),
    ("C193993", "C17902", True, "1206 10k ±1% 250mW voltage unspecified -> 200V basic"),
]

PENDING_LOGIN_PARTS = {
    "C25776",
    "C25111",
    "C412944",
    "C106258",
    "C882568",
    "C135339",
    "C20353637",
    "C20617584",
    "C32713270",
}


class CatalogSwapsTest(unittest.TestCase):
    def test_all_23_muse_d_substitution_pairs_no_downgrade(self):
        self.assertEqual(len(MUSE_D_SUBSTITUTION_PAIRS), 23)
        with OfflineCatalog() as cat:
            for ext_lcsc, basic_lcsc, expect_match, rationale in MUSE_D_SUBSTITUTION_PAIRS:
                with self.subTest(ext=ext_lcsc, basic=basic_lcsc, rationale=rationale):
                    ext = cat.get_part(ext_lcsc)
                    bas = cat.get_part(basic_lcsc)
                    self.assertIsNotNone(ext, f"Missing extended part {ext_lcsc}")
                    self.assertIsNotNone(bas, f"Missing basic part {basic_lcsc}")
                    self.assertEqual(ext["library"], "extended")
                    self.assertEqual(bas["library"], "basic")
                    cands = [c["lcsc"] for c in cat.find_basic_rc_candidates(ext)]
                    if expect_match:
                        self.assertIn(basic_lcsc, cands, rationale)
                    else:
                        self.assertNotIn(basic_lcsc, cands, rationale)
                        self.assertEqual(cands, [], f"Unexpected downgrade match for {ext_lcsc}: {cands}")

    def test_pending_login_provenance_preserved_in_seed(self):
        seed = json.loads((ROOT / "data" / "catalog_seed_cn.json").read_text(encoding="utf-8"))
        by_lcsc = {p["lcsc"].upper(): p for p in seed["parts"]}
        self.assertEqual(len(seed["parts"]), 488)
        for lcsc in PENDING_LOGIN_PARTS:
            self.assertIn(lcsc, by_lcsc)
            self.assertEqual(by_lcsc[lcsc].get("cn_verified_status"), "pending_login")

        # No record may claim "verified" with an empty source_url; C82868/C6637747 are pending_source.
        for lcsc in ("C82868", "C6637747"):
            self.assertEqual(by_lcsc[lcsc].get("cn_verified_status"), "pending_source")
            self.assertEqual(by_lcsc[lcsc].get("source_url"), "")
        verified_missing_url = [
            p["lcsc"]
            for p in seed["parts"]
            if p.get("cn_verified_status") == "verified" and not str(p.get("source_url") or "").strip()
        ]
        self.assertEqual(verified_missing_url, [])


if __name__ == "__main__":
    unittest.main()
