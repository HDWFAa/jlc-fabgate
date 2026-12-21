"""Unit tests for integer-fen arithmetic baseline (176,850 combinations + edge cases) and BOM ledger."""

import csv
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from jlc_fabgate.bom import load_catalog_overrides, read_bom
from jlc_fabgate.cost import EXAMPLE, Counts, analyze_bom_cost, compare, load_rates, load_rates_meta, money, parse_yuan


class CostArithmeticBaselineTest(unittest.TestCase):
    """Migrated from v0.1.0 baseline: verifies integer-fen exactness & 176,850 combinations."""

    def test_fixed_examples(self):
        with (ROOT / "fixtures" / "cost_cases.csv").open(encoding="utf-8") as csvfile:
            rows = list(csv.DictReader(csvfile))
        self.assertEqual(len(rows), 7)
        for row in rows:
            with self.subTest(row=row):
                counts = Counts(*(int(row[name]) for name in ("n", "e", "k")))
                result = compare(counts, int(row["x_fen"]) if row["x_fen"] else None)
                for key in ("eco_fen", "std_fen", "net_fen"):
                    self.assertEqual(getattr(result, key), int(row[key]) if row[key] else None)
                self.assertEqual(result.result, row["result"])

    def test_all_176850_combinations(self):
        checked = 0
        for n in range(1, 101):
            for e in range(n + 1):
                for k in range(e + 1):
                    r = compare(Counts(n, e, k), 0)
                    self.assertEqual(r.eco_fen, 5000 + 2000 * e - 1500 * k)
                    self.assertEqual(r.std_fen, 20000 + 800 * n - 300 * k)
                    self.assertEqual(r.threshold_fen, 2000 * e - 800 * n - 15000 - 1200 * k)
                    if n <= 12:
                        self.assertEqual(r.result, "eco")
                    checked += 1
        self.assertEqual(checked, 176850)

    def test_missing_coupon(self):
        r = compare(Counts(20, 17, None), 0)
        self.assertIsNone(r.eco_fen)
        self.assertIsNone(r.threshold_fen)
        self.assertIsNone(r.net_fen)
        self.assertEqual(r.result, "unknown")

    def test_no_extended(self):
        self.assertEqual(compare(Counts(1, 0, None), 0).eco_fen, 5000)

    def test_negative_extra(self):
        self.assertEqual(compare(Counts(12, 12, 0), -601).net_fen, 1)

    def test_unlimited_no_800_cap(self):
        self.assertEqual(compare(Counts(120, 10, 0)).std_fen, 116000)

    def test_reject_bad_counts(self):
        for args in [
            (0, 0, 0),
            (2, -1, 0),
            (2, 3, 0),
            (1, 1, 2),
            (1, 0, -1),
            (True, 1, 1),
            (3, 1.2, 0),
            (1, 1, False),
        ]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                Counts(*args)

    def test_rate_override(self):
        rates = replace(EXAMPLE, version="test", std_discounted=400)
        self.assertEqual(compare(Counts(20, 17, 2), 0, rates).net_fen, 800)
        with self.assertRaises(ValueError):
            replace(EXAMPLE, std_start=-1)

    def test_exact_money(self):
        for value in ("29.999", "NaN", "1e2", "", "0.1.0"):
            with self.assertRaises(ValueError):
                parse_yuan(value)
        self.assertEqual(parse_yuan("-0.01"), -1)
        self.assertEqual(parse_yuan("0.1"), 10)
        self.assertEqual(money(-1), "-0.01 元")
        self.assertEqual(money(None), "未知")
        with self.assertRaises(ValueError):
            compare(Counts(1, 1, 0), 1.5)


class BomCsvTest(unittest.TestCase):
    def read(self, rows: str) -> Counts:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "测试 BOM.csv"
            original = ("ref,part,fitted,library,coupon\n" + rows).encode("utf-8-sig")
            path.write_bytes(original)
            counts = read_bom(path)
            self.assertEqual(original, path.read_bytes())
            return counts

    def test_dedupe_and_exclude(self):
        rows = "R1,C1,1,extended,1\nR2,c1,1,extended,1\nR3,,0,,"
        self.assertEqual(self.read(rows), Counts(1, 1, 1))

    def test_unknown_coupon(self):
        for marker in ("", "?"):
            self.assertIsNone(self.read("R1,C123,1,extended," + marker).k)

    def test_bom_errors(self):
        for rows in (
            "R1,C1,1,?,0",
            "R1,C1,1,basic,1",
            "D1,,0,,",
            "C1,,1,basic,0",
            "R1,C1,1,basic,0\nr1,C1,1,basic,0",
            "D1,C2,1,extended,1\nD2,C2,1,extended,0",
            "R1,C1,1,basic",
            "R1,C1,1,basic,0,extra",
            "R1,C1,1,extended,2",
        ):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.read(rows)

    def test_catalog_overrides(self):
        with tempfile.TemporaryDirectory() as folder:
            jp = Path(folder) / "ov.json"
            jp.write_text(json.dumps({"c1525": "BASIC", "C60490": "extended"}), encoding="utf-8")
            self.assertEqual(load_catalog_overrides(jp), {"C1525": "basic", "C60490": "extended"})
            cp = Path(folder) / "ov.csv"
            cp.write_text("lcsc,library\nC1525,basic\nC60490,extended\n", encoding="utf-8")
            self.assertEqual(load_catalog_overrides(cp), {"C1525": "basic", "C60490": "extended"})


class BomLedgerBehaviorTest(unittest.TestCase):
    def test_smd_tht_dnp_split_and_diff_fee_guard(self):
        comps = [
            {"designator": "R1", "lcsc": "C25744", "assembly_role": "SMD", "fitted": True, "library": "basic"},
            {"designator": "R2", "lcsc": "C60490", "assembly_role": "SMD", "fitted": True, "library": "extended"},
            {"designator": "J1", "lcsc": "C50981", "assembly_role": "THT", "fitted": True, "library": "extended"},
            {"designator": "R9", "lcsc": "C99999", "assembly_role": "DNP", "fitted": False, "library": "extended"},
            {"designator": "QR1", "lcsc": None, "assembly_role": "NON_BOM", "fitted": False},
        ]
        res = analyze_bom_cost(comps, catalog=None)
        self.assertEqual(res["summary"]["smd_unique_parts"], 2)
        self.assertEqual(res["summary"]["smd_basic_parts"], 1)
        self.assertEqual(res["summary"]["smd_extended_parts"], 1)
        self.assertEqual(res["summary"]["tht_component_count"], 1)
        self.assertEqual(res["summary"]["dnp_component_count"], 1)
        self.assertEqual(res["summary"]["non_bom_excluded_count"], 1)
        # Eco subtotal = 5000 + 2000 * 1 = 7000 fen (THT J1 excluded!)
        self.assertEqual(res["summary"]["eco_subtotal_fen"], 7000)
        self.assertEqual(res["summary"]["cross_tier_recommendation"], "eco_default_pending_quote")
        self.assertIsNotNone(res["diff_fee_warning"])
        self.assertIn("135.42", res["diff_fee_warning"])
        self.assertNotIn("200.53", res["diff_fee_warning"])
        self.assertNotIn("one-less-reel", res["diff_fee_warning"])

    def test_v41_rates_meta_double_sided_start_and_public_reconciliation(self):
        rates = load_rates()
        self.assertEqual(rates.version, "2026-cn-v4.1")
        self.assertEqual(
            (rates.eco_start, rates.std_start, rates.eco_extended, rates.std_per_type, rates.eco_discounted, rates.std_discounted),
            (5000, 20000, 2000, 800, 500, 500),
        )
        meta = load_rates_meta()
        self.assertEqual(meta["std_engineering_per_side_fen"], 15000)
        self.assertEqual(meta["std_stencil_per_side_fen"], 5000)
        self.assertEqual(meta["std_double_side_start_fen"], 40000)
        self.assertEqual(meta["full_reel_coupon_per_reel_fen"], 30000)
        self.assertEqual(meta["manual_soldering_status"], "unverified_conflict_with_2021_0_1_yuan")

        comps = [
            {"designator": "R1", "lcsc": "C25744", "assembly_role": "SMD", "fitted": True, "library": "basic"},
            {"designator": "R2", "lcsc": "C60490", "assembly_role": "SMD", "fitted": True, "library": "extended"},
        ]
        res_both = analyze_bom_cost(comps, catalog=None, order_config={"mounting_sides": "both"})
        self.assertFalse(res_both["summary"]["eco_eligible"])
        self.assertEqual(res_both["summary"]["std_start_for_sides_fen"], 40000)
        self.assertEqual(res_both["summary"]["std_subtotal_fen"], 41600)  # 40000 + 2 * 800
        self.assertIsNone(res_both["summary"]["eco_subtotal_fen"])
        self.assertIsNone(res_both["summary"]["eco_after_safe_swap_fen"])
        self.assertIsNone(res_both["summary"]["theoretical_threshold_fen"])
        self.assertIsNone(res_both["summary"]["cross_tier_net_fen"])
        self.assertIsNone(res_both["diff_fee_warning"])
        self.assertEqual(res_both["summary"]["cross_tier_recommendation"], "standard_required_by_process")
        self.assertIn("¥300.00", res_both["std_start_breakdown_note"])
        self.assertIn("¥100.00", res_both["std_start_breakdown_note"])
        self.assertIn("¥400.00", res_both["std_start_breakdown_note"])

        # Single unique extended part split across top & bottom (Codex review repro: 40000 + 800 = 40800)
        comps_1_both = [{"designator": "R1", "lcsc": "C60490", "assembly_role": "SMD", "fitted": True, "library": "extended"}]
        res_1_both = analyze_bom_cost(comps_1_both, catalog=None, order_config={"mounting_sides": "both", "full_reel_coupon_k": 0})
        self.assertEqual(res_1_both["summary"]["std_start_for_sides_fen"], 40000)
        self.assertEqual(res_1_both["summary"]["std_subtotal_fen"], 40800)
        self.assertIsNone(res_1_both["summary"]["eco_subtotal_fen"])
        self.assertIsNone(res_1_both["summary"]["theoretical_threshold_fen"])

        sample = json.loads((ROOT / "fixtures" / "real_order_reconciliation.example.json").read_text(encoding="utf-8"))
        self.assertEqual(sample["evidence_level"], "public_case")
        self.assertIsNone(sample["actual_quote"]["eco_total_fen"])
        self.assertEqual(sample["actual_quote"]["std_total_fen"], 95464)
        self.assertEqual(sample["actual_quote"]["std_diff_fee_fen"], 13542)
        bd = sample["std_breakdown_fen"]
        self.assertEqual(
            bd["engineering_start_fen"] + bd["stencil_fee_fen"] + bd["feeder_per_type_fen"]
            + bd["solder_joint_fee_fen"] + bd["other_fee_fen"] + bd["diff_fee_fen"],
            bd["total_fen"],
        )
        # 2026 public official wiki.lckfb.com reference orders included in integer fen without closing G3
        pub_orders = {o["order_id"]: o for o in sample["public_reference_orders"]}
        self.assertIn("lckfb-tspi3-20260209-1170", pub_orders)
        self.assertIn("lckfb-fdb-1000", pub_orders)
        tspi = pub_orders["lckfb-tspi3-20260209-1170"]
        self.assertEqual(tspi["date"], "2026-02-09")
        self.assertEqual(tspi["evidence_level"], "public_case")
        self.assertEqual(tspi["smt_type"], "inferred")
        self.assertEqual(tspi["smt_type_inferred"], "standard_double_sided")
        self.assertEqual(tspi["smt_type_evidence"], "inferred_from_amount_only")
        self.assertNotIn("验证为", tspi["note"])
        self.assertEqual(tspi["breakdown_fen"]["engineering_fee_fen"], 30000)
        self.assertEqual(tspi["breakdown_fen"]["stencil_fee_fen"], 10000)
        self.assertEqual(tspi["breakdown_fen"]["feeder_fee_fen"], 80000)
        self.assertEqual(tspi["extra_items_from_note_fen"]["test_fixture_fee_fen"], 100000)
        self.assertEqual(tspi["extra_items_from_note_fen"]["xray_fee_fen"], 234000)
        t_bd = tspi["breakdown_fen"]
        t_ex = tspi["extra_items_from_note_fen"]
        listed_7 = (
            t_bd["engineering_fee_fen"]
            + t_bd["stencil_fee_fen"]
            + t_bd["feeder_fee_fen"]
            + t_bd["solder_joint_fee_fen"]
            + t_ex["tht_solder_joint_fee_fen"]
            + t_ex["test_fixture_fee_fen"]
            + t_ex["xray_fee_fen"]
        )
        remaining_6 = (
            t_ex["baking_fee_fen"]
            + t_ex["nitrogen_fee_fen"]
            + t_ex["other_fee_fen"]
            + t_ex["packaging_fee_fen"]
            + t_ex["tht_engineering_fee_fen"]
            + t_ex["dfm_fee_fen"]
        )
        self.assertEqual(listed_7, t_ex["listed_7_smt_items_sum_fen"])
        self.assertEqual(remaining_6, 552620)
        self.assertEqual(remaining_6, t_ex["remaining_6_smt_items_sum_fen"])
        self.assertEqual(listed_7 + remaining_6, t_bd["smt_processing_total_fen"])
        self.assertIsNone(tspi["breakdown_fen"]["diff_fee_fen"])
        self.assertTrue(tspi["source_url"].startswith("https://wiki.lckfb.com/"))

        fdb = pub_orders["lckfb-fdb-1000"]
        self.assertEqual(fdb["evidence_level"], "public_case")
        self.assertTrue(fdb["source_url"].startswith("https://wiki.lckfb.com/"))
        self.assertIn("2025-12-25", fdb["pricing_basis_note"])
        f_bd = fdb["breakdown_fen"]
        f_ex = fdb["extra_items_from_note_fen"]
        fdb_7_sum = (
            f_bd["solder_joint_fee_fen"]
            + f_ex["tht_solder_joint_fee_fen"]
            + f_bd["stencil_fee_fen"]
            + f_ex["xray_fee_fen"]
            + f_ex["smt_combined_eng_feeder_packaging_fen"]
            + f_ex["baking_clean_fee_fen"]
            + f_ex["dfm_fee_fen"]
        )
        self.assertEqual(fdb_7_sum, 3944053)
        self.assertEqual(fdb_7_sum, f_ex["smt_items_sum_fen"])
        self.assertEqual(f_ex["smt_processing_excl_parts_fen"] - fdb_7_sum, 2000)
        self.assertEqual(f_ex["source_unexplained_delta_fen"], 2000)
        self.assertEqual(f_ex["smt_processing_excl_parts_fen"] + f_bd["components_fee_fen"], f_ex["smt_total_with_mall_parts_fen"])
        self.assertIn("partial", sample["reconciliation_gap_note"])

    def test_diff_fee_exit_policy_matrix(self):
        # 1) Unknown diff fee + eco cheaper on paper (threshold <= 0) -> status=ok, verified_x_fen=None, eco_default_pending_quote
        comps_eco = [
            {"designator": "R1", "lcsc": "C25744", "assembly_role": "SMD", "fitted": True, "library": "basic"},
            {"designator": "R2", "lcsc": "C60490", "assembly_role": "SMD", "fitted": True, "library": "extended"},
        ]
        r_eco_unk = analyze_bom_cost(comps_eco, catalog=None, order_config={"full_reel_coupon_k": 0})
        self.assertEqual(r_eco_unk["status"], "ok")
        self.assertIsNone(r_eco_unk["summary"]["verified_x_fen"])
        self.assertIsNone(r_eco_unk["summary"]["cross_tier_net_fen"])
        self.assertEqual(r_eco_unk["summary"]["cross_tier_recommendation"], "eco_default_pending_quote")
        self.assertIsNotNone(r_eco_unk["diff_fee_warning"])

        # 2) Unknown diff fee + std cheaper on paper (threshold > 0) -> status=unknown (triggers exit code 2)
        comps_std_paper = [
            {"designator": f"U{i}", "lcsc": f"C900{i:02d}", "assembly_role": "SMD", "fitted": True, "library": "extended"}
            for i in range(1, 16)
        ]
        r_std_unk = analyze_bom_cost(comps_std_paper, catalog=None, order_config={"full_reel_coupon_k": 0})
        self.assertGreater(r_std_unk["summary"]["theoretical_threshold_fen"], 0)
        self.assertEqual(r_std_unk["status"], "unknown")
        self.assertIsNone(r_std_unk["summary"]["verified_x_fen"])
        self.assertTrue(r_std_unk["unknown_reasons"])

        # 3) Explicit zero diff fee (verified 0 != unknown None)
        r_zero = analyze_bom_cost(
            comps_std_paper, catalog=None, order_config={"full_reel_coupon_k": 0, "std_diff_fee_fen": 0}
        )
        self.assertEqual(r_zero["status"], "ok")
        self.assertEqual(r_zero["summary"]["verified_x_fen"], 0)
        self.assertEqual(r_zero["summary"]["cross_tier_net_fen"], r_zero["summary"]["theoretical_threshold_fen"])
        self.assertEqual(r_zero["summary"]["cross_tier_recommendation"], "std_cheaper_with_verified_quote")

        # 4) Known non-zero diff fee flipping the recommendation back to eco
        r_nonzero = analyze_bom_cost(
            comps_std_paper, catalog=None, order_config={"full_reel_coupon_k": 0, "std_diff_fee_fen": 13542}
        )
        self.assertEqual(r_nonzero["status"], "ok")
        self.assertEqual(r_nonzero["summary"]["verified_x_fen"], 13542)
        self.assertLess(r_nonzero["summary"]["cross_tier_net_fen"], 0)
        self.assertEqual(r_nonzero["summary"]["cross_tier_recommendation"], "eco_cheaper_with_verified_quote")

    def test_p1_04_strict_int_fen_decimal_coupon_clamping_and_mutual_exclusion(self):
        from decimal import Decimal

        comps = [
            {"designator": "R1", "lcsc": "C60490", "assembly_role": "SMD", "fitted": True, "library": "extended"},
            {"designator": "R2", "lcsc": "C60491", "assembly_role": "SMD", "fitted": True, "library": "extended"},
        ]
        # Float/bool fen MUST be rejected (never silently truncated to 1).
        for bad_cfg in (
            {"std_diff_fee_fen": 1.99},
            {"std_diff_fee_fen": True},
            {"std_minus_eco_other_fen": 2.5},
            {"std_minus_eco_other_fen": False},
            {"full_reel_coupon_k": 1.5},
            {"full_reel_coupon_k": True},
            # K=3 > extended_count=2 MUST raise ValueError (never silently clamped to 2).
            {"full_reel_coupon_k": 3},
            # Mutual exclusion: fen vs yuan, and total other diff vs diff fee (no double counting).
            {"std_diff_fee_fen": 100, "std_diff_fee_yuan": "1.00"},
            {"std_minus_eco_other_fen": 100, "std_minus_eco_other_yuan": "1.00"},
            {"std_minus_eco_other_fen": 100, "std_diff_fee_fen": 50},
            {"std_minus_eco_other_yuan": "1.00", "std_diff_fee_yuan": "0.50"},
        ):
            with self.subTest(bad_cfg=bad_cfg), self.assertRaises(ValueError):
                analyze_bom_cost(comps, catalog=None, order_config=bad_cfg)

        # Decimal yuan accepted precisely; float/bool/int rejected by parse_yuan.
        self.assertEqual(parse_yuan(Decimal("12.34")), 1234)
        self.assertEqual(parse_yuan(Decimal("-0.05")), -5)
        for bad_y in (1.23, True, 100, Decimal("1.234"), Decimal("NaN"), Decimal("Infinity")):
            with self.subTest(bad_y=bad_y), self.assertRaises(ValueError):
                parse_yuan(bad_y)  # type: ignore[arg-type]

        # Documented coupon K source: omitted -> default_omitted_0, explicit null -> explicit_unknown.
        r_omit = analyze_bom_cost(comps, catalog=None)
        self.assertEqual(r_omit["summary"]["full_reel_coupon_k"], 0)
        self.assertEqual(r_omit["summary"]["full_reel_coupon_k_source"], "default_omitted_0")

        r_null = analyze_bom_cost(comps, catalog=None, order_config={"full_reel_coupon_k": None})
        self.assertIsNone(r_null["summary"]["full_reel_coupon_k"])
        self.assertEqual(r_null["summary"]["full_reel_coupon_k_source"], "explicit_unknown")
        self.assertIsNone(r_null["summary"]["eco_subtotal_fen"])
        self.assertEqual(r_null["status"], "unknown")

        # Double-sided with std_diff_fee_fen=123 MUST keep all cross-tier fields (incl. verified_x_fen) None!
        r_both_fee = analyze_bom_cost(
            comps, catalog=None, order_config={"mounting_sides": "both", "std_diff_fee_fen": 123, "full_reel_coupon_k": 0}
        )
        self.assertEqual(r_both_fee["summary"]["std_subtotal_fen"], 41600)
        self.assertIsNone(r_both_fee["summary"]["verified_x_fen"])
        self.assertIsNone(r_both_fee["summary"]["cross_tier_net_fen"])
        self.assertIsNone(r_both_fee["summary"]["eco_subtotal_fen"])
        self.assertIsNone(r_both_fee["summary"]["total_safe_saving_fen"])
        self.assertEqual(r_both_fee["summary"]["eliminable_extended_parts"], 0)

    def test_p1_new_01_std_diff_fee_rejects_negative_in_validation_and_cost_engine(self):
        from decimal import Decimal
        from unittest.mock import patch

        comps = [
            {"designator": "R1", "lcsc": "C60490", "assembly_role": "SMD", "fitted": True, "library": "extended"},
        ]
        bad_neg_cfgs = (
            {"std_diff_fee_fen": -100},
            {"std_diff_fee_fen": -1},
            {"std_diff_fee_yuan": "-1.00"},
            {"std_diff_fee_yuan": "-0.00"},
            {"std_diff_fee_yuan": Decimal("-1.00")},
            {"std_diff_fee_yuan": Decimal("-0.00")},
            {"actual_quote": {"std_diff_fee_fen": -1}},
        )
        for bad_cfg in bad_neg_cfgs:
            with self.subTest(bad_cfg=bad_cfg), self.assertRaises(ValueError):
                analyze_bom_cost(comps, catalog=None, order_config=bad_cfg)

        # Defense-in-depth inside cost.py even if validation were bypassed.
        for bad_cfg in (
            {"std_diff_fee_fen": -100},
            {"std_diff_fee_yuan": "-1.00"},
            {"actual_quote": {"std_diff_fee_fen": -5}},
        ):
            with self.subTest(bypass_cfg=bad_cfg), patch("jlc_fabgate.cost.validate_order_config", side_effect=lambda x: dict(x or {})):
                with self.assertRaises(ValueError):
                    analyze_bom_cost(comps, catalog=None, order_config=bad_cfg)

        # std_minus_eco_other_* MUST still accept negative values.
        r_neg_other = analyze_bom_cost(comps, catalog=None, order_config={"std_minus_eco_other_fen": -500, "full_reel_coupon_k": 0})
        self.assertEqual(r_neg_other["summary"]["verified_x_fen"], -500)
        r_neg_yuan = analyze_bom_cost(comps, catalog=None, order_config={"std_minus_eco_other_yuan": "-0.50", "full_reel_coupon_k": 0})
        self.assertEqual(r_neg_yuan["summary"]["verified_x_fen"], -50)

    def test_p2_new_03_non_eligible_and_unknown_line_clear_misleading_summary_fields(self):
        comps = [
            {"designator": "R1", "lcsc": "C60490", "assembly_role": "SMD", "fitted": True, "library": "extended"},
            {"designator": "R2", "lcsc": "C25744", "assembly_role": "SMD", "fitted": True, "library": "basic"},
        ]
        guardrails_with_swap = {
            "items": [],
            "part_eliminations": [
                {
                    "lcsc": "C60490",
                    "status": "full_elimination_safe",
                    "replacement": {"lcsc": "C25744", "mpn": "0402WGF1002TCE"},
                    "reason": "synthetic swap",
                }
            ],
        }
        fake_overrides = {"C60490": "extended", "C25744": "basic"}

        # 1) eco_eligible is False (ineligible single-sided standard): eliminable_extended_parts=0, eco=None, std computed.
        r_inelig = analyze_bom_cost(
            comps,
            catalog=None,
            fab_gates={"economic_smt_2026": {"status": "ineligible", "findings": [{"severity": "error", "message": "tiny package"}]}},
            guardrails=guardrails_with_swap,
            order_config={"full_reel_coupon_k": 0},
            overrides=fake_overrides,
        )
        bs_in = r_inelig["summary"]
        self.assertIs(bs_in["eco_eligible"], False)
        self.assertEqual(bs_in["eliminable_extended_parts"], 0)
        self.assertIsNone(bs_in["eco_subtotal_fen"])
        self.assertIsNone(bs_in["total_safe_saving_fen"])
        self.assertEqual(bs_in["std_subtotal_fen"], 21600)

        # 2) eco_eligible is None (needs_review, e.g. missing thickness): eliminable=0, BOTH subtotals None.
        for label, part_list in (("with_parts", comps), ("empty_smd", [])):
            with self.subTest(label=label):
                r_rev = analyze_bom_cost(
                    part_list,
                    catalog=None,
                    fab_gates={"economic_smt_2026": {"status": "needs_review", "findings": [{"severity": "warning", "message": "thickness missing"}]}},
                    guardrails=guardrails_with_swap,
                    order_config={"full_reel_coupon_k": 0},
                    overrides=fake_overrides,
                )
                bs_rev = r_rev["summary"]
                self.assertIsNone(bs_rev["eco_eligible"])
                self.assertEqual(bs_rev["eliminable_extended_parts"], 0)
                self.assertIsNone(bs_rev["eco_subtotal_fen"])
                self.assertIsNone(bs_rev["std_subtotal_fen"])
                self.assertIsNone(bs_rev["eco_after_safe_swap_fen"])
                self.assertIsNone(bs_rev["theoretical_threshold_fen"])
                self.assertIsNone(bs_rev["total_safe_saving_fen"])

        # 3) Control: eco_eligible is True -> eliminable_extended_parts == 1 and saving computed.
        r_ok = analyze_bom_cost(
            comps,
            catalog=None,
            fab_gates={"economic_smt_2026": {"status": "eligible", "findings": []}},
            guardrails=guardrails_with_swap,
            order_config={"full_reel_coupon_k": 0},
            overrides=fake_overrides,
        )
        self.assertEqual(r_ok["summary"]["eliminable_extended_parts"], 1)
        self.assertEqual(r_ok["summary"]["eco_subtotal_fen"], 7000)
        self.assertEqual(r_ok["summary"]["eco_after_safe_swap_fen"], 5000)
        self.assertEqual(r_ok["summary"]["total_safe_saving_fen"], 2000)


if __name__ == "__main__":
    unittest.main()
