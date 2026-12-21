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

    def test_p1_08_csv_importer_strict_encoding_quarantine_validation_and_atomic_write(self):
        import sqlite3
        import tempfile
        from unittest.mock import patch

        scripts_dir = str(ROOT / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        from import_catalog_csv import merge_csv_into_parts, write_sqlite_snapshot

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)

            # 1) GBK CSV fails strictly under default utf-8-sig, succeeds cleanly with encoding="gbk".
            gbk_csv = tmp / "gbk.csv"
            gbk_content = "商品编号,型号,品牌,封装,库类型,描述\nC999100,RES10K,国巨,0402,基础库,10k电阻\n"
            gbk_csv.write_bytes(gbk_content.encode("gbk"))
            with self.assertRaises(UnicodeDecodeError):
                merge_csv_into_parts(gbk_csv, [])
            merged_gbk, _ = merge_csv_into_parts(gbk_csv, [], encoding="gbk")
            self.assertEqual(merged_gbk[0]["library"], "basic")
            self.assertEqual(merged_gbk[0]["cn_verified_status"], "pending_source")

            # 2) Library typo & conflict MUST be quarantined, never silently classified as extended!
            typo_csv = tmp / "typo.csv"
            typo_csv.write_text(
                "lcsc,mfr,package,library_type,preferred,description\n"
                "C999101,M1,0402,basci,0,typo lib\n"
                "C999102,M2,0402,basic,1,conflict lib\n"
                "C999103,M3,0402,基础库,0,valid cn basic\n",
                encoding="utf-8",
            )
            quarantined: list[dict] = []
            merged_q, _ = merge_csv_into_parts(typo_csv, [], quarantined=quarantined)
            self.assertEqual([p["lcsc"] for p in merged_q], ["C999103"])
            self.assertEqual({q["lcsc"] for q in quarantined}, {"C999101", "C999102"})

            # 3) Duplicate LCSC, invalid C-number, empty package, negative value, bad URL all rejected!
            for label, content in [
                ("dup", "lcsc,mfr,package,library_type\nC999104,A,0402,basic\nC999104,B,0402,basic\n"),
                ("bad_id", "lcsc,mfr,package,library_type\nX123,A,0402,basic\n"),
                ("empty_pkg", "lcsc,mfr,package,library_type\nC999105,A,,basic\n"),
                ("neg_r", 'lcsc,mfr,package,library_type,attributes\nC999106,A,0402,basic,"{""Resistance"":""-10kΩ""}"\n'),
                ("bad_url", "lcsc,mfr,package,library_type,source_url\nC999107,A,0402,basic,?\n"),
                ("empty_rows", "lcsc,mfr,package,library_type\n"),
            ]:
                bad_p = tmp / f"{label}.csv"
                bad_p.write_text(content, encoding="utf-8")
                with self.subTest(case=label), self.assertRaises(ValueError):
                    merge_csv_into_parts(bad_p, [])

            # 4) Atomic write preserves existing DB if temp-file integrity check fails.
            db_path = tmp / "snap.sqlite"
            write_sqlite_snapshot(merged_q, db_path, source_name="ok", source_sha256="abc", built_at="2026-12-20")
            orig_bytes = db_path.read_bytes()
            with patch("import_catalog_csv._verify_sqlite_integrity_and_count", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    write_sqlite_snapshot(merged_gbk, db_path, source_name="fail", source_sha256="def", built_at="2026-12-20")
            self.assertEqual(db_path.read_bytes(), orig_bytes)
            conn = sqlite3.connect(db_path)
            try:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(parts)").fetchall()}
                self.assertTrue({"cn_verified_status", "verified_date", "source_url"}.issubset(cols))
            finally:
                conn.close()

    def test_p1_08_muse_merger_rejects_bad_ids_empty_pkg_negative_values_bad_url_and_dups(self):
        scripts_dir = str(ROOT / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        from merge_muse_catalog import merge_muse_catalog

        base_seed = {
            "parts": [
                {
                    "lcsc": "C100",
                    "mpn": "R10K",
                    "category": "resistor",
                    "package": "0402",
                    "library": "basic",
                }
            ]
        }
        empty_c = {"existing_audit": []}
        valid_d_rec = {
            "lcsc": "C200",
            "mpn": "R20K",
            "category": "resistor",
            "package": "0402",
            "library": "extended",
            "value_ohms": 20000.0,
            "source_url": "https://item.szlcsc.com/200.html",
        }
        # Valid baseline passes and records verified status.
        out, _ = merge_muse_catalog(base_seed, empty_c, {"records": [valid_d_rec]})
        self.assertEqual(next(p for p in out["parts"] if p["lcsc"] == "C200")["cn_verified_status"], "verified")

        bad_cases = [
            ("bad_lcsc", base_seed, empty_c, {"records": [{**valid_d_rec, "lcsc": "X123"}]}),
            ("empty_pkg", base_seed, empty_c, {"records": [{**valid_d_rec, "package": "   "}]}),
            ("neg_ohms", base_seed, empty_c, {"records": [{**valid_d_rec, "value_ohms": -100}]}),
            ("bad_url", base_seed, empty_c, {"records": [{**valid_d_rec, "source_url": "?"}]}),
            ("dup_d", base_seed, empty_c, {"records": [valid_d_rec, valid_d_rec]}),
            (
                "dup_seed",
                {"parts": [base_seed["parts"][0], base_seed["parts"][0]]},
                empty_c,
                {"records": []},
            ),
            (
                "c_verified_bad_url",
                base_seed,
                {"existing_audit": [{"lcsc": "C100", "status": "verified", "source_url": "?"}]},
                {"records": []},
            ),
        ]
        for label, s_in, c_in, d_in in bad_cases:
            with self.subTest(case=label), self.assertRaises(ValueError):
                merge_muse_catalog(s_in, c_in, d_in)


if __name__ == "__main__":
    unittest.main()
