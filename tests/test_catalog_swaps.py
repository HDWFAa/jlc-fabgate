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
        self.assertEqual(len(seed["parts"]), 1424)
        for lcsc in PENDING_LOGIN_PARTS:
            self.assertIn(lcsc, by_lcsc)
            self.assertEqual(by_lcsc[lcsc].get("cn_verified_status"), "pending_login")

        # No record may claim "verified" with an empty source_url; C82868/C6637747 stay pending_source;
        # C60490 retains its original verified URL untouched.
        for lcsc in ("C82868", "C6637747"):
            self.assertEqual(by_lcsc[lcsc].get("cn_verified_status"), "pending_source")
            self.assertEqual(by_lcsc[lcsc].get("source_url"), "")
        self.assertEqual(by_lcsc["C60490"].get("cn_verified_status"), "verified")
        self.assertEqual(by_lcsc["C60490"].get("source_url"), "https://item.szlcsc.com/61542.html")
        verified_missing_url = [
            p["lcsc"]
            for p in seed["parts"]
            if p.get("cn_verified_status") == "verified" and not str(p.get("source_url") or "").strip()
        ]
        self.assertEqual(verified_missing_url, [])

        # All populated URLs must be canonical domestic szlcsc.com https links with no tracking params.
        from urllib.parse import parse_qsl, urlparse

        for p in seed["parts"]:
            u = str(p.get("source_url") or "").strip()
            if not u:
                continue
            parsed = urlparse(u)
            self.assertEqual(parsed.scheme, "https", p["lcsc"])
            host = (parsed.hostname or "").lower()
            self.assertTrue(host == "szlcsc.com" or host.endswith(".szlcsc.com"), (p["lcsc"], u))
            qkeys = {k.lower() for k, _ in parse_qsl(parsed.query)}
            self.assertTrue(qkeys.isdisjoint({"spm", "lcsc_vid", "jlc_vid", "fromzone"}), (p["lcsc"], u))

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

    def test_muse_v2_rc_parameter_parsers_strict_and_zero_guess(self):
        scripts_dir = str(ROOT / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        from merge_muse_catalog import (
            canonicalize_szlcsc_url,
            normalize_crawl_date,
            parse_cap_type,
            parse_capacitance_farads,
            parse_dielectric,
            parse_power_mw,
            parse_resistance_ohms,
            parse_tolerance_pct,
            parse_voltage_v,
        )

        # Resistance
        self.assertAlmostEqual(parse_resistance_ohms("1kΩ"), 1000.0)
        self.assertAlmostEqual(parse_resistance_ohms("4.7kΩ"), 4700.0)
        self.assertAlmostEqual(parse_resistance_ohms("4k7"), 4700.0)
        self.assertEqual(parse_resistance_ohms("0R"), 0.0)
        self.assertEqual(parse_resistance_ohms("0Ω"), 0.0)
        self.assertAlmostEqual(parse_resistance_ohms("10mΩ"), 0.01)
        self.assertAlmostEqual(parse_resistance_ohms("1MΩ"), 1e6)
        for amb in ("", None, "1k~10kΩ", "100Ω@100MHz", "-10kΩ", "100", "approx 1kΩ"):
            self.assertIsNone(parse_resistance_ohms(amb), repr(amb))

        # Capacitance
        self.assertAlmostEqual(parse_capacitance_farads("100nF"), 100e-9)
        self.assertAlmostEqual(parse_capacitance_farads("22uF"), 22e-6)
        self.assertAlmostEqual(parse_capacitance_farads("4.7µF"), 4.7e-6)
        self.assertAlmostEqual(parse_capacitance_farads("10pF"), 10e-12)
        for amb in ("", None, "0pF", "-10uF", "10nF~22nF", "100"):
            self.assertIsNone(parse_capacitance_farads(amb), repr(amb))

        # Tolerance & voltage
        self.assertEqual(parse_tolerance_pct("±1%"), 1.0)
        self.assertEqual(parse_tolerance_pct("±5%"), 5.0)
        for amb in ("", None, "-20%~+80%", "±0.5pF", "1%"):
            self.assertIsNone(parse_tolerance_pct(amb), repr(amb))
        self.assertEqual(parse_voltage_v("50V"), 50.0)
        self.assertEqual(parse_voltage_v("6.3V"), 6.3)
        self.assertEqual(parse_voltage_v("1kV"), 1000.0)
        for amb in ("", None, "16V/25V", "-10V", "50"):
            self.assertIsNone(parse_voltage_v(amb), repr(amb))

        # Power (handles Chinese prefix, fractions, decimal W, avoids model tokens & slash multi-candidates)
        self.assertEqual(parse_power_mw("功率100mW"), 100.0)
        self.assertEqual(parse_power_mw("1/8W"), 125.0)
        self.assertEqual(parse_power_mw("1/10W"), 100.0)
        self.assertEqual(parse_power_mw("1/4W"), 250.0)
        self.assertEqual(parse_power_mw("±1%/1/10W"), 100.0)
        self.assertEqual(parse_power_mw("0.25W"), 250.0)
        self.assertEqual(parse_power_mw("功率1W"), 1000.0)
        self.assertIsNone(parse_power_mw("0402WGF1002TCE"))
        self.assertIsNone(parse_power_mw("WR06X1000FTR"))
        self.assertIsNone(parse_power_mw("100mW 或 250mW"))
        self.assertIsNone(parse_power_mw("1/10W/1/4W"))
        self.assertIsNone(parse_power_mw("1/10W / 1/4W"))
        self.assertIsNone(parse_power_mw("100mW/250mW"))
        self.assertIsNone(parse_power_mw("1/10/1/4W"))
        self.assertIsNone(parse_power_mw("0.125W/1/8W"))
        self.assertIsNone(parse_power_mw("1/10W/100mW"))
        self.assertIsNone(parse_power_mw("无功率说明"))

        # Dielectric & cap chemistry
        self.assertEqual(parse_dielectric("温度系数X7R"), "X7R")
        self.assertEqual(parse_dielectric("贴片电容(MLCC) 10nF ±5% 50V C0G"), "C0G")
        self.assertEqual(parse_dielectric("温度系数NP0"), "NP0")
        self.assertIsNone(parse_dielectric("X5R/X7R"))
        self.assertIsNone(parse_dielectric("贴片电容(MLCC) 2.2nF ±10% 250V"))
        self.assertEqual(parse_cap_type("贴片电容(MLCC) 温度系数X7R"), "MLCC")
        self.assertEqual(parse_cap_type("钽电容 环氧树脂模压封装"), "TANTALUM")
        self.assertEqual(parse_cap_type("铝电解电容 100uF 25V"), "ELECTROLYTIC")
        self.assertIsNone(parse_cap_type("MLCC 或 钽电容"))

        # Crawl date normalization & URL canonicalization
        self.assertEqual(normalize_crawl_date("2026-07-03"), "2026-07-03")
        self.assertIsNone(normalize_crawl_date("unknown"))
        self.assertIsNone(normalize_crawl_date("2026-13-45"))
        self.assertEqual(
            canonicalize_szlcsc_url("https://item.szlcsc.com/123.html?spm=abc&lcsc_vid=xyz&fromZone=s_s", "C1"),
            "https://item.szlcsc.com/123.html",
        )
        self.assertEqual(
            canonicalize_szlcsc_url("https://list.szlcsc.com/brand/99.html?spm=abc&lcsc_vid=xyz&page=2", "C1"),
            "https://list.szlcsc.com/brand/99.html?page=2",
        )
        self.assertEqual(
            canonicalize_szlcsc_url("https://so.szlcsc.com/global.html?k=1N4007 编带&spm=abc&c=SS", "C1"),
            "https://so.szlcsc.com/global.html?k=1N4007+%E7%BC%96%E5%B8%A6&c=SS",
        )
        with self.assertRaises(ValueError):
            canonicalize_szlcsc_url("https://jlcpcb.com/partdetail/C123", "C123")
        with self.assertRaises(ValueError):
            canonicalize_szlcsc_url("https://www.lcsc.com/product-detail/C123.html", "C123")

    def test_muse_v2_protects_pending_rejects_conflicts_and_allows_unparsed_rc(self):
        scripts_dir = str(ROOT / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        from merge_muse_catalog import merge_muse_v2_catalog

        base_seed = {
            "parts": [
                {
                    "lcsc": "C100",
                    "mpn": "PENDING_LOGIN_PART",
                    "category": "capacitor",
                    "package": "0402",
                    "library": "basic",
                    "cn_verified_status": "pending_login",
                    "source_url": "https://item.szlcsc.com/100.html",
                },
                {
                    "lcsc": "C200",
                    "mpn": "PENDING_SRC_PART",
                    "category": "resistor",
                    "package": "0402",
                    "library": "extended",
                    "cn_verified_status": "pending_source",
                    "source_url": "",
                },
                {
                    "lcsc": "C300",
                    "mpn": "VERIFIED_PART",
                    "category": "resistor",
                    "package": "0402",
                    "library": "extended",
                    "cn_verified_status": "verified",
                    "source_url": "https://item.szlcsc.com/300.html",
                },
                {
                    "lcsc": "C400",
                    "mpn": "UNTAGGED_PART",
                    "category": "resistor",
                    "package": "0603",
                    "library": "basic",
                },
            ]
        }
        v2_input = {
            "records": [
                {
                    "lcsc": "C100",
                    "mpn": "PENDING_LOGIN_PART",
                    "category": "capacitor",
                    "package": "0402",
                    "library": "basic",
                    "source_url": "https://list.szlcsc.com/brand/1.html?spm=t",
                    "freshness": "fresh_<=6mo",
                    "page_crawl_date": "2026-10-01",
                },
                {
                    "lcsc": "C200",
                    "mpn": "PENDING_SRC_PART",
                    "category": "resistor",
                    "package": "0402",
                    "library": "extended",
                    "source_url": "",
                    "freshness": "unknown_crawl_date",
                    "page_crawl_date": None,
                },
                {
                    "lcsc": "C300",
                    "mpn": "VERIFIED_PART",
                    "category": "resistor",
                    "package": "0402",
                    "library": "extended",
                    "source_url": "",
                    "freshness": "unknown_crawl_date",
                    "page_crawl_date": None,
                },
                {
                    "lcsc": "C400",
                    "mpn": "UNTAGGED_PART",
                    "category": "resistor",
                    "package": "0603",
                    "library": "basic",
                    "source_url": "https://item.szlcsc.com/400.html?lcsc_vid=xyz",
                    "freshness": "fresh_<=6mo",
                    "page_crawl_date": "2026-09-15",
                },
                {
                    # Ambiguous new resistor: allowed for library lookup with value_ohms=None.
                    "lcsc": "C500",
                    "mpn": "AMB_RES",
                    "category": "resistor",
                    "package": "0603",
                    "library": "extended",
                    "value_text": "1k~10kΩ",
                    "tolerance_text": "±1%",
                    "description": "特殊可调电阻",
                    "source_url": "https://item.szlcsc.com/500.html?spm=x",
                    "freshness": "stale_or_unknown_crawl",
                    "page_crawl_date": "unknown",
                },
            ]
        }
        out, stats = merge_muse_v2_catalog(base_seed, v2_input)
        by_id = {p["lcsc"]: p for p in out["parts"]}
        # Sorted numerically ascending by LCSC.
        self.assertEqual([p["lcsc"] for p in out["parts"]], ["C100", "C200", "C300", "C400", "C500"])
        self.assertEqual(by_id["C100"]["cn_verified_status"], "pending_login")
        self.assertEqual(by_id["C100"]["source_url"], "https://item.szlcsc.com/100.html")
        self.assertEqual(by_id["C200"]["cn_verified_status"], "pending_source")
        self.assertEqual(by_id["C200"]["source_url"], "")
        self.assertEqual(by_id["C300"]["cn_verified_status"], "verified")
        self.assertEqual(by_id["C300"]["source_url"], "https://item.szlcsc.com/300.html")
        self.assertEqual(by_id["C400"]["cn_verified_status"], "verified")
        self.assertEqual(by_id["C400"]["source_url"], "https://item.szlcsc.com/400.html")
        self.assertEqual(by_id["C400"]["freshness"], "fresh_<=6mo")
        self.assertIsNone(by_id["C500"]["value_ohms"])
        self.assertIsNone(by_id["C500"]["power_mw"])
        self.assertIsNone(by_id["C500"]["page_crawl_date"])
        self.assertEqual(stats["v2_library_conflicts"], 0)
        self.assertEqual(stats["v2_upgraded_untagged"], 1)

        # Library conflict MUST raise ValueError.
        conflict_v2 = {"records": [{**v2_input["records"][3], "library": "extended"}]}
        with self.assertRaises(ValueError):
            merge_muse_v2_catalog(base_seed, conflict_v2)

        # Foreign domain MUST raise ValueError.
        foreign_v2 = {"records": [{**v2_input["records"][4], "lcsc": "C600", "source_url": "https://jlcpcb.com/x"}]}
        with self.assertRaises(ValueError):
            merge_muse_v2_catalog(base_seed, foreign_v2)

    def test_freshness_ranking_skips_null_params_and_snapshot_parity(self):
        import sqlite3
        import tempfile
        import time

        scripts_dir = str(ROOT / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        from build_catalog_snapshot import build_from_seed, verify_snapshot_matches_seed
        from jlc_fabgate.catalog import is_part_fresh_verified, is_part_verified
        from jlc_fabgate.guardrails import check_safety_guardrails

        # 1) Committed 1,424-part snapshot passes strict read-only verification and 500x10 lookup.
        rep = verify_snapshot_matches_seed(
            ROOT / "data" / "catalog_seed_cn.json",
            ROOT / "src" / "jlc_fabgate" / "data" / "catalog_snapshot.sqlite",
            require_lf_on_disk=True,
        )
        self.assertTrue(rep["ok"], rep)
        self.assertFalse(rep["seed_has_crlf"])
        self.assertEqual(rep["mismatch_count"], 0)
        self.assertEqual(rep["db_part_count"], 1424)

        ne555_ids = ["C14663", "C21190", "C2146", "C22775", "C2286", "C25804", "C31850", "C57112", "C72475", "C7593"]
        with OfflineCatalog() as cat:
            hits = 0
            for _ in range(500):
                hits += sum(1 for k in ne555_ids if cat.get_part(k) is not None)
            self.assertEqual(hits, 5000)

        # 2) Candidate ranking puts fresh_<=6mo ahead of stale/unknown, skips value_ohms=None,
        #    and is_part_verified rejects missing source_url.
        self.assertFalse(is_part_verified({"cn_verified_status": "verified", "source_url": ""}))
        self.assertTrue(
            is_part_fresh_verified(
                {"cn_verified_status": "verified", "source_url": "https://item.szlcsc.com/1.html", "freshness": "fresh_<=6mo"}
            )
        )
        self.assertFalse(
            is_part_fresh_verified(
                {"cn_verified_status": "verified", "source_url": "https://item.szlcsc.com/1.html", "freshness": "stale_or_unknown_crawl"}
            )
        )

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            seed_p = tmp / "seed.json"
            db_p = tmp / "snap.sqlite"
            synth = {
                "schema_version": "1.3",
                "parts": [
                    {
                        "lcsc": "C10",
                        "mpn": "ORIG_EXT",
                        "category": "resistor",
                        "package": "0603",
                        "value_ohms": 1000.0,
                        "tolerance_pct": 1.0,
                        "voltage_v": 50.0,
                        "power_mw": 100.0,
                        "library": "extended",
                        "cn_verified_status": "verified",
                        "source_url": "https://item.szlcsc.com/10.html",
                        "freshness": "fresh_<=6mo",
                        "page_crawl_date": "2026-10-01",
                    },
                    {
                        "lcsc": "C20",
                        "mpn": "STALE_BASIC",
                        "category": "resistor",
                        "package": "0603",
                        "value_ohms": 1000.0,
                        "tolerance_pct": 1.0,
                        "voltage_v": 75.0,
                        "power_mw": 100.0,
                        "library": "basic",
                        "cn_verified_status": "verified",
                        "source_url": "https://item.szlcsc.com/20.html",
                        "freshness": "stale_or_unknown_crawl",
                        "page_crawl_date": "2026-01-01",
                    },
                    {
                        "lcsc": "C30",
                        "mpn": "FRESH_BASIC",
                        "category": "resistor",
                        "package": "0603",
                        "value_ohms": 1000.0,
                        "tolerance_pct": 1.0,
                        "voltage_v": 50.0,
                        "power_mw": 100.0,
                        "library": "basic",
                        "cn_verified_status": "verified",
                        "source_url": "https://item.szlcsc.com/30.html",
                        "freshness": "fresh_<=6mo",
                        "page_crawl_date": "2026-10-02",
                    },
                    {
                        "lcsc": "C40",
                        "mpn": "NULL_PARAM_BASIC",
                        "category": "resistor",
                        "package": "0603",
                        "value_ohms": None,
                        "tolerance_pct": 1.0,
                        "voltage_v": 100.0,
                        "power_mw": 250.0,
                        "library": "basic",
                        "cn_verified_status": "verified",
                        "source_url": "https://item.szlcsc.com/40.html",
                        "freshness": "fresh_<=6mo",
                        "page_crawl_date": "2026-10-03",
                    },
                ],
            }
            seed_p.write_text(json.dumps(synth, ensure_ascii=False), encoding="utf-8", newline="\n")
            build_from_seed(seed_p, db_p)
            with OfflineCatalog(db_p) as cat:
                cands = cat.find_basic_rc_candidates(cat.get_part("C10"))
                self.assertEqual([c["lcsc"] for c in cands], ["C30", "C20"])
                self.assertNotIn("C40", [c["lcsc"] for c in cands])

                # Guardrails emits FRESHNESS_CONFIRM_ON_SZLCSC info note when matched candidate is stale.
                # Force stale candidate by overriding C30 -> extended.
                gr = check_safety_guardrails(
                    {
                        "components": [
                            {
                                "designator": "R1",
                                "lcsc": "C10",
                                "package": "0603",
                                "assembly_role": "SMD",
                                "fitted": True,
                                "pins": [
                                    {"pin_number": "1", "pin_name": "1", "net": "SIG_A"},
                                    {"pin_number": "2", "pin_name": "2", "net": "GND"},
                                ],
                            }
                        ],
                        "netlist": {
                            "SIG_A": [{"designator": "R1", "device_name": "R", "pin_number": "1", "pin_name": "1"}],
                            "GND": [{"designator": "R1", "device_name": "R", "pin_number": "2", "pin_name": "2"}],
                        },
                    },
                    cat,
                    overrides={"C30": "extended"},
                )
                self.assertEqual(gr["items"][0]["recommended_replacement"]["lcsc"], "C20")
                self.assertIn("FRESHNESS_CONFIRM_ON_SZLCSC", {r["code"] for r in gr["items"][0]["reasons"]})
                self.assertIn("freshness_warning", gr["part_eliminations"][0])
                self.assertEqual(gr["part_eliminations"][0]["status"], "conditional_freshness_review")
                self.assertFalse(gr["part_eliminations"][0]["freshness_confirmed"])

    def test_c01_freshness_split_verified_vs_conditional_savings(self):
        import tempfile

        scripts_dir = str(ROOT / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        from build_catalog_snapshot import build_from_seed
        from jlc_fabgate.cost import analyze_bom_cost
        from jlc_fabgate.guardrails import check_safety_guardrails

        synth = {
            "schema_version": "1.3",
            "parts": [
                {
                    "lcsc": "C10",
                    "mpn": "EXT_FRESH",
                    "category": "resistor",
                    "package": "0603",
                    "value_ohms": 1000.0,
                    "tolerance_pct": 1.0,
                    "voltage_v": 50.0,
                    "power_mw": 100.0,
                    "library": "extended",
                    "cn_verified_status": "verified",
                    "source_url": "https://item.szlcsc.com/10.html",
                    "freshness": "fresh_<=6mo",
                    "page_crawl_date": "2026-10-01",
                },
                {
                    "lcsc": "C11",
                    "mpn": "BAS_FRESH",
                    "category": "resistor",
                    "package": "0603",
                    "value_ohms": 1000.0,
                    "tolerance_pct": 1.0,
                    "voltage_v": 50.0,
                    "power_mw": 100.0,
                    "library": "basic",
                    "cn_verified_status": "verified",
                    "source_url": "https://item.szlcsc.com/11.html",
                    "freshness": "fresh_<=6mo",
                    "page_crawl_date": "2026-10-02",
                },
                {
                    "lcsc": "C20",
                    "mpn": "EXT_STALE",
                    "category": "resistor",
                    "package": "0603",
                    "value_ohms": 2000.0,
                    "tolerance_pct": 1.0,
                    "voltage_v": 50.0,
                    "power_mw": 100.0,
                    "library": "extended",
                    "cn_verified_status": "verified",
                    "source_url": "https://item.szlcsc.com/20.html",
                    "freshness": "stale_or_unknown_crawl",
                    "page_crawl_date": "2025-12-01",
                },
                {
                    "lcsc": "C21",
                    "mpn": "BAS_UNK_DATE",
                    "category": "resistor",
                    "package": "0603",
                    "value_ohms": 2000.0,
                    "tolerance_pct": 1.0,
                    "voltage_v": 50.0,
                    "power_mw": 100.0,
                    "library": "basic",
                    "cn_verified_status": "verified",
                    "source_url": "https://item.szlcsc.com/21.html",
                    "freshness": "unknown_crawl_date",
                    "page_crawl_date": None,
                },
                {
                    "lcsc": "C30",
                    "mpn": "EXT_NO_FRESH",
                    "category": "resistor",
                    "package": "0603",
                    "value_ohms": 3000.0,
                    "tolerance_pct": 1.0,
                    "voltage_v": 50.0,
                    "power_mw": 100.0,
                    "library": "extended",
                    "cn_verified_status": "verified",
                    "source_url": "https://item.szlcsc.com/30.html",
                    "freshness": None,
                    "page_crawl_date": None,
                },
                {
                    "lcsc": "C31",
                    "mpn": "BAS_FRESH_3K",
                    "category": "resistor",
                    "package": "0603",
                    "value_ohms": 3000.0,
                    "tolerance_pct": 1.0,
                    "voltage_v": 50.0,
                    "power_mw": 100.0,
                    "library": "basic",
                    "cn_verified_status": "verified",
                    "source_url": "https://item.szlcsc.com/31.html",
                    "freshness": "fresh_<=6mo",
                    "page_crawl_date": "2026-10-03",
                },
            ],
        }
        board = {
            "components": [
                {
                    "designator": "R1",
                    "lcsc": "C10",
                    "package": "0603",
                    "assembly_role": "SMD",
                    "fitted": True,
                    "pins": [
                        {"pin_number": "1", "pin_name": "1", "net": "SIG1"},
                        {"pin_number": "2", "pin_name": "2", "net": "GND"},
                    ],
                },
                {
                    "designator": "R2",
                    "lcsc": "C20",
                    "package": "0603",
                    "assembly_role": "SMD",
                    "fitted": True,
                    "pins": [
                        {"pin_number": "1", "pin_name": "1", "net": "SIG2"},
                        {"pin_number": "2", "pin_name": "2", "net": "GND"},
                    ],
                },
                {
                    "designator": "R3",
                    "lcsc": "C30",
                    "package": "0603",
                    "assembly_role": "SMD",
                    "fitted": True,
                    "pins": [
                        {"pin_number": "1", "pin_name": "1", "net": "SIG3"},
                        {"pin_number": "2", "pin_name": "2", "net": "GND"},
                    ],
                },
            ],
            "netlist": {
                "SIG1": [{"designator": "R1", "device_name": "R", "pin_number": "1", "pin_name": "1"}],
                "SIG2": [{"designator": "R2", "device_name": "R", "pin_number": "1", "pin_name": "1"}],
                "SIG3": [{"designator": "R3", "device_name": "R", "pin_number": "1", "pin_name": "1"}],
                "GND": [
                    {"designator": "R1", "device_name": "R", "pin_number": "2", "pin_name": "2"},
                    {"designator": "R2", "device_name": "R", "pin_number": "2", "pin_name": "2"},
                    {"designator": "R3", "device_name": "R", "pin_number": "2", "pin_name": "2"},
                ],
            },
        }
        with tempfile.TemporaryDirectory() as td:
            seed_p = Path(td) / "seed.json"
            db_p = Path(td) / "snap.sqlite"
            seed_p.write_text(json.dumps(synth, ensure_ascii=False), encoding="utf-8", newline="\n")
            build_from_seed(seed_p, db_p)
            with OfflineCatalog(db_p) as cat:
                # 1) Without overrides: only C10->C11 (both fresh_<=6mo) is verified (2000);
                #    C20->C21 (stale/unknown) and C30->C31 (missing freshness on orig) are conditional (4000).
                gr = check_safety_guardrails(board, cat)
                pe_map = {p["lcsc"]: p for p in gr["part_eliminations"]}
                self.assertEqual(pe_map["C10"]["status"], "full_elimination_safe")
                self.assertTrue(pe_map["C10"]["freshness_confirmed"])
                self.assertEqual(pe_map["C20"]["status"], "conditional_freshness_review")
                self.assertFalse(pe_map["C20"]["freshness_confirmed"])
                self.assertEqual(pe_map["C30"]["status"], "conditional_freshness_review")
                self.assertFalse(pe_map["C30"]["freshness_confirmed"])
                self.assertIn("freshness_warning", pe_map["C20"])
                self.assertIn("freshness_warning", pe_map["C30"])

                bc = analyze_bom_cost(board["components"], cat, guardrails=gr, order_config={"full_reel_coupon_k": 0})
                bs = bc["summary"]
                self.assertEqual(bs["eco_subtotal_fen"], 11000)
                self.assertEqual(bs["eliminable_extended_parts"], 1)
                self.assertEqual(bs["total_safe_saving_fen"], 2000)
                self.assertEqual(bs["eco_after_safe_swap_fen"], 9000)
                self.assertEqual(bs["conditional_eliminable_parts"], 2)
                self.assertEqual(bs["conditional_saving_fen"], 4000)
                self.assertEqual(bs["eco_after_conditional_swap_fen"], 5000)

                # 2) With explicit override confirming C20, C21, C30 -> all 3 move into verified savings (6000)!
                ov = {"C20": "extended", "C21": "basic", "C30": "extended"}
                gr_ov = check_safety_guardrails(board, cat, overrides=ov)
                bc_ov = analyze_bom_cost(
                    board["components"], cat, guardrails=gr_ov, order_config={"full_reel_coupon_k": 0}, overrides=ov
                )
                bs_ov = bc_ov["summary"]
                self.assertEqual(bs_ov["eliminable_extended_parts"], 3)
                self.assertEqual(bs_ov["total_safe_saving_fen"], 6000)
                self.assertEqual(bs_ov["eco_after_safe_swap_fen"], 5000)
                self.assertEqual(bs_ov["conditional_eliminable_parts"], 0)
                self.assertEqual(bs_ov["conditional_saving_fen"], 0)


if __name__ == "__main__":
    unittest.main()
