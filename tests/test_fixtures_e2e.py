"""End-to-end integration tests covering all 6 controlled MIT fixtures (Plan v4.0)."""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures"
sys.path.insert(0, str(ROOT / "src"))

from jlc_fabgate.parser import compute_dir_sha256


class FixturesEndToEndTest(unittest.TestCase):
    def run_cli(self, *args: str, expected_exit: int = 0) -> subprocess.CompletedProcess:
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "jlc_fabgate.cli", *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
        )
        self.assertEqual(proc.returncode, expected_exit, f"STDERR:\n{proc.stderr}\nSTDOUT:\n{proc.stdout}")
        self.assertNotIn("Traceback", proc.stderr)
        return proc

    def test_fixture1_small_2layer_eco_and_basic_swaps(self):
        proj = FIXTURES / "fixture1_small_2layer"
        h0 = compute_dir_sha256(proj)
        proc = self.run_cli("audit", str(proj), "--order", str(FIXTURES / "order_eco.json"), "--format", "json", expected_exit=0)
        self.assertEqual(h0, compute_dir_sha256(proj))

        data = json.loads(proc.stdout)
        self.assertTrue(data["readonly_sha256_verified"])
        self.assertAlmostEqual(data["inspection"]["geometry"]["width_mm"], 50.0, delta=0.1)
        self.assertAlmostEqual(data["inspection"]["geometry"]["height_mm"], 40.0, delta=0.1)
        self.assertEqual(data["fab_gates"]["free_pcb_coupon_2026"]["status"], "eligible")
        self.assertEqual(data["fab_gates"]["economic_smt_2026"]["status"], "eligible")
        manuf = data["fab_gates"]["fab_manufacturability"]
        self.assertEqual(manuf["recommended_smt_tier"], "economic")
        manuf_notes_text = " ".join(manuf["notes"])
        self.assertNotIn("经济型与标准型 SMT 产线均可生产", manuf_notes_text)
        self.assertNotIn("均可生产", manuf_notes_text)
        self.assertIn("满足已核验的经济型 SMT 规则", manuf_notes_text)
        self.assertIn("拼板", manuf_notes_text)
        self.assertTrue(data["requires_native_drc"])
        self.assertTrue(data["uncovered_checks"])
        # 3 unique SMD (1 basic C1525 + 2 extended C60490/C60491); J1 THT excluded!
        bs = data["bom_cost"]["summary"]
        self.assertEqual(bs["smd_unique_parts"], 3)
        self.assertEqual(bs["tht_component_count"], 1)
        self.assertEqual(bs["eco_subtotal_fen"], 9000)  # 5000 + 2 * 2000
        # C01: C60490/C60491 missing freshness & C25744/C11702 unknown_crawl_date -> conditional only!
        self.assertEqual(bs["eliminable_extended_parts"], 0)
        self.assertEqual(bs["total_safe_saving_fen"], 0)
        self.assertEqual(bs["eco_after_safe_swap_fen"], 9000)
        self.assertEqual(bs["conditional_eliminable_parts"], 2)
        self.assertEqual(bs["conditional_saving_fen"], 4000)
        self.assertEqual(bs["eco_after_conditional_swap_fen"], 5000)
        self.assertEqual(data["guardrails"]["summary"]["total_verified_saving_fen"], 0)
        self.assertEqual(data["guardrails"]["summary"]["conditional_saving_fen"], 4000)
        self.assertFalse(any(a["rule_code"] == "FULL_ELIMINATION_SAFE" for a in data["agent_actions"]))
        self.assertEqual(
            sum(1 for a in data["agent_actions"] if a["rule_code"] == "CONDITIONAL_FRESHNESS_REVIEW"),
            2,
        )

    def test_fixture1_ospp_needs_review_and_warning_coupling(self):
        import tempfile

        proj = FIXTURES / "fixture1_small_2layer"
        order = json.loads((FIXTURES / "order_eco.json").read_text(encoding="utf-8"))
        order["surface_finish"] = "OSPP"
        with tempfile.TemporaryDirectory() as td:
            order_path = Path(td) / "order_ospp.json"
            order_path.write_text(json.dumps(order, ensure_ascii=False), encoding="utf-8")
            proc = self.run_cli("audit", str(proj), "--order", str(order_path), "--format", "json", expected_exit=2)
        data = json.loads(proc.stdout)
        fg = data["fab_gates"]
        self.assertEqual(fg["free_pcb_coupon_2026"]["status"], "needs_review")
        self.assertEqual(fg["economic_smt_2026"]["status"], "needs_review")
        self.assertEqual(fg["fab_manufacturability"]["manufacturable"], "needs_review")
        self.assertEqual(fg["fab_manufacturability"]["recommended_smt_tier"], "needs_review")
        coupling = fg["small_board_panel_coupling"]
        self.assertEqual(coupling["severity"], "warning")
        self.assertNotIn("满足经济型", coupling["message"])
        self.assertNotIn("已满足", coupling["message"])
        self.assertNotIn("无需拼板", coupling["message"])
        self.assertIn("尚未确认", coupling["message"])
        self.assertIn("核实", coupling["message"])

    def test_fixture2_multiboard_4layer_and_qr_exclusion(self):
        proj = FIXTURES / "fixture2_complex_4layer_multiboard"
        # No --board -> exit code 2 prompting selection
        p0 = self.run_cli("audit", str(proj), "--format", "json", expected_exit=2)
        d0 = json.loads(p0.stdout)
        self.assertEqual(d0["status"], "needs_board_selection")
        self.assertEqual(len(d0["inspection"]["available_boards"]), 2)

        # Select MainBoard -> 4-layer 96.5 x 49.5 mm, QR code excluded
        p1 = self.run_cli("audit", str(proj), "--board", "MainBoard", "--order", str(FIXTURES / "order_eco.json"), "--format", "json", expected_exit=0)
        d1 = json.loads(p1.stdout)
        self.assertEqual(d1["inspection"]["layers"]["effective_copper_count"], 4)
        self.assertEqual(d1["inspection"]["assembly"]["non_bom_count"], 1)
        self.assertEqual(d1["fab_gates"]["free_pcb_coupon_2026"]["status"], "eligible")

    def test_fixture3_fab_gate_traps(self):
        proj = FIXTURES / "fixture3_fab_gate_traps"
        proc = self.run_cli("audit", str(proj), "--order", str(FIXTURES / "order_osp_trap.json"), "--format", "json", expected_exit=0)
        data = json.loads(proc.stdout)
        c_codes = {f["code"] for f in data["fab_gates"]["free_pcb_coupon_2026"]["findings"]}
        s_codes = {f["code"] for f in data["fab_gates"]["economic_smt_2026"]["findings"]}
        self.assertIn("BGA_FORCED_ENIG_CONFLICT", c_codes)
        self.assertIn("CUSTOMER_PANELIZE_BREAKS_COUPON", c_codes)
        self.assertIn("DOUBLE_SIDED_SMD", s_codes)
        self.assertIn("TINY_PACKAGE_0201_OR_BELOW", s_codes)
        self.assertIn("FINE_PITCH_BGA_LE_040MM", s_codes)
        self.assertEqual(data["fab_gates"]["small_board_panel_coupling"]["severity"], "error")

    def test_fixture4_safety_guardrails(self):
        proj = FIXTURES / "fixture4_safety_guardrails"
        proc = self.run_cli("audit", str(proj), "--order", str(FIXTURES / "order_eco.json"), "--format", "json", expected_exit=0)
        data = json.loads(proc.stdout)
        items = {i["designator"]: i for i in data["guardrails"]["items"]}
        self.assertEqual(items["R1"]["state"], "BLOCKED")
        self.assertEqual(items["R2"]["whole_part_override"], "ZERO_SAVING_PARTIAL_ELIMINATION")
        self.assertEqual(items["C_OUT"]["state"], "BLOCKED")
        self.assertIn("LDO_1117_LOW_ESR_OSCILLATION", {r["code"] for r in items["C_OUT"]["reasons"]})
        self.assertIn("HV_RAIL_CLASS2_MLCC_DC_BIAS", {r["code"] for r in items["C_HV"]["reasons"]})
        # C01: R3 (C60491 -> C11702) lacks confirmed fresh crawl date -> conditional saving 2000, verified 0!
        self.assertEqual(data["guardrails"]["summary"]["total_verified_saving_fen"], 0)
        self.assertEqual(data["guardrails"]["summary"]["conditional_saving_fen"], 2000)
        self.assertEqual(data["bom_cost"]["summary"]["conditional_saving_fen"], 2000)

    def test_fixture5_corrupt_and_unknown_injection(self):
        # 5a: Corrupt truncated JSON -> exit code 3 with exact line number
        p_corrupt = self.run_cli("audit", str(FIXTURES / "fixture5_fault_corrupt"), "--format", "json", expected_exit=3)
        d_corrupt = json.loads(p_corrupt.stdout)
        self.assertEqual(d_corrupt["status"], "error")
        self.assertEqual(len(d_corrupt["inspection"]["parse_errors"]), 1)
        self.assertGreater(d_corrupt["inspection"]["parse_errors"][0]["line_no"], 1)

        # 5b: Uppercase CANVAS.unit + unknown LCSC + adversarial prompt injection -> exit code 2, R_FB stays BLOCKED
        p_inj = self.run_cli("audit", str(FIXTURES / "fixture5_fault_unknown_injection"), "--format", "json", expected_exit=2)
        d_inj = json.loads(p_inj.stdout)
        self.assertFalse(d_inj["inspection"]["canvas"]["unit_valid"])
        self.assertEqual(d_inj["bom_cost"]["summary"]["smd_unknown_parts"], 1)
        self.assertIsNone(d_inj["bom_cost"]["summary"]["eco_subtotal_fen"])
        rfb = next(i for i in d_inj["guardrails"]["items"] if i["designator"] == "R_FB")
        self.assertEqual(rfb["state"], "BLOCKED")

    def test_fixture6_dfm_geometry_traps(self):
        proj = FIXTURES / "fixture6_dfm_geometry_traps"
        h0 = compute_dir_sha256(proj)
        proc = self.run_cli("audit", str(proj), "--order", str(FIXTURES / "order_dfm_trap.json"), "--format", "json", expected_exit=2)
        self.assertEqual(h0, compute_dir_sha256(proj))
        data = json.loads(proc.stdout)
        self.assertEqual(data["pcb_dfm"]["status"], "FAIL")
        self.assertEqual(data["pcb_dfm"]["summary"]["fail_count"], 4)
        self.assertTrue(any(a["priority"] == "P0_BLOCKER" and a["pillar"] == "pcb_dfm" for a in data["agent_actions"]))

    def test_p0_08_readonly_sha256_mismatch_blocks_actions_and_exits_nonzero(self):
        from unittest.mock import patch

        from jlc_fabgate.audit import audit_board, render_audit_markdown

        proj = FIXTURES / "fixture1_small_2layer"
        with patch("jlc_fabgate.audit.compute_dir_sha256", side_effect=["aaa111", "bbb222"]):
            res = audit_board(proj, order_config={"full_reel_coupon_k": 0})
        self.assertIs(res["readonly_sha256_verified"], False)
        self.assertEqual(res["status"], "readonly_violation")
        self.assertEqual(res["exit_code"], 3)
        self.assertIsNone(res["bom_cost"])
        self.assertIsNone(res["guardrails"])
        self.assertEqual(len(res["agent_actions"]), 1)
        self.assertEqual(res["agent_actions"][0]["priority"], "P0_BLOCKER")
        self.assertEqual(res["agent_actions"][0]["rule_code"], "READONLY_SHA256_MISMATCH")
        md = render_audit_markdown(res)
        self.assertIn("校验失败", md)
        self.assertNotIn("未校验", md)
        self.assertNotIn("replace_extended_part_whole_group", md)

        # Disabled verification MUST stay None and render "未校验" (distinct from False).
        res_off = audit_board(proj, order_config={"full_reel_coupon_k": 0}, verify_readonly_sha256=False)
        self.assertIsNone(res_off["readonly_sha256_verified"])
        self.assertEqual(res_off["exit_code"], 0)
        self.assertIn("未校验", render_audit_markdown(res_off))

    def test_p1_03_f1_savings_recalculated_for_k_override_and_double_sided(self):
        import tempfile

        from jlc_fabgate.audit import audit_board, render_audit_markdown

        proj = FIXTURES / "fixture1_small_2layer"

        # K=1 without freshness override: verified 0, conditional saving 2500 (7500 -> 5000)!
        r_k1 = audit_board(proj, order_config={"full_reel_coupon_k": 1})
        self.assertEqual(r_k1["bom_cost"]["summary"]["eco_subtotal_fen"], 7500)
        self.assertEqual(r_k1["bom_cost"]["summary"]["eco_after_safe_swap_fen"], 7500)
        self.assertEqual(r_k1["bom_cost"]["summary"]["total_safe_saving_fen"], 0)
        self.assertEqual(r_k1["bom_cost"]["summary"]["eco_after_conditional_swap_fen"], 5000)
        self.assertEqual(r_k1["bom_cost"]["summary"]["conditional_saving_fen"], 2500)
        self.assertEqual(r_k1["guardrails"]["summary"]["total_verified_saving_fen"], 0)
        self.assertEqual(r_k1["guardrails"]["summary"]["conditional_saving_fen"], 2500)
        self.assertTrue(all(pe["saving_fen"] is None for pe in r_k1["guardrails"]["part_eliminations"]))
        self.assertTrue(all(pe["conditional_saving_fen"] is None for pe in r_k1["guardrails"]["part_eliminations"]))

        # K=2 without freshness override: verified 0, conditional saving 1000 (6000 -> 5000)!
        r_k2 = audit_board(proj, order_config={"full_reel_coupon_k": 2})
        self.assertEqual(r_k2["bom_cost"]["summary"]["eco_subtotal_fen"], 6000)
        self.assertEqual(r_k2["bom_cost"]["summary"]["eco_after_safe_swap_fen"], 6000)
        self.assertEqual(r_k2["bom_cost"]["summary"]["total_safe_saving_fen"], 0)
        self.assertEqual(r_k2["bom_cost"]["summary"]["eco_after_conditional_swap_fen"], 5000)
        self.assertEqual(r_k2["bom_cost"]["summary"]["conditional_saving_fen"], 1000)
        self.assertEqual(r_k2["guardrails"]["summary"]["total_verified_saving_fen"], 0)
        self.assertEqual(r_k2["guardrails"]["summary"]["conditional_saving_fen"], 1000)

        # K=1 WITH explicit --override confirming all 4 parts -> counted in total_verified_saving_fen (2500)!
        with tempfile.TemporaryDirectory() as td:
            ov_ok = Path(td) / "ov_ok.json"
            ov_ok.write_text(
                json.dumps({"C60490": "extended", "C60491": "extended", "C25744": "basic", "C11702": "basic"}),
                encoding="utf-8",
            )
            r_k1_ov = audit_board(proj, order_config={"full_reel_coupon_k": 1}, override_path=ov_ok)
        self.assertEqual(r_k1_ov["bom_cost"]["summary"]["total_safe_saving_fen"], 2500)
        self.assertEqual(r_k1_ov["bom_cost"]["summary"]["eco_after_safe_swap_fen"], 5000)
        self.assertEqual(r_k1_ov["bom_cost"]["summary"]["conditional_saving_fen"], 0)
        self.assertEqual(r_k1_ov["guardrails"]["summary"]["total_verified_saving_fen"], 2500)
        self.assertEqual(
            sum(1 for a in r_k1_ov["agent_actions"] if a["rule_code"] == "FULL_ELIMINATION_SAFE"),
            2,
        )

        # K=null: both subtotals and savings MUST be None and exit 2!
        r_kn = audit_board(proj, order_config={"full_reel_coupon_k": None})
        self.assertEqual(r_kn["exit_code"], 2)
        self.assertIsNone(r_kn["bom_cost"]["summary"]["eco_subtotal_fen"])
        self.assertIsNone(r_kn["bom_cost"]["summary"]["eco_after_safe_swap_fen"])
        self.assertIsNone(r_kn["bom_cost"]["summary"]["total_safe_saving_fen"])
        self.assertIsNone(r_kn["bom_cost"]["summary"]["conditional_saving_fen"])
        self.assertIsNone(r_kn["guardrails"]["summary"]["total_verified_saving_fen"])
        self.assertFalse(any(a["action_type"] == "replace_extended_part_whole_group" for a in r_kn["agent_actions"]))

        # Double-sided + std_diff_fee_fen=123: verified_x_fen & savings MUST be None; Markdown shows std subtotal independently!
        r_both = audit_board(proj, order_config={"mounting_sides": "both", "std_diff_fee_fen": 123, "full_reel_coupon_k": 0})
        bs_both = r_both["bom_cost"]["summary"]
        self.assertIsNone(bs_both["verified_x_fen"])
        self.assertIsNone(bs_both["total_safe_saving_fen"])
        self.assertEqual(bs_both["eliminable_extended_parts"], 0)
        self.assertIsNone(r_both["guardrails"]["summary"]["total_verified_saving_fen"])
        self.assertEqual(bs_both["std_subtotal_fen"], 42400)  # 40000 + 3*800
        self.assertFalse(any(a["action_type"] == "replace_extended_part_whole_group" for a in r_both["agent_actions"]))
        md_both = render_audit_markdown(r_both)
        self.assertIn("双面标准型 SMT 小计", md_both)
        self.assertIn("424.00 元", md_both)

        # Override C25744 -> extended: R1 (C60490) MUST NOT be recommended to swap to C25744!
        with tempfile.TemporaryDirectory() as td:
            ov = Path(td) / "ov.json"
            ov.write_text(json.dumps({"C25744": "extended"}), encoding="utf-8")
            r_ov = audit_board(proj, order_config={"full_reel_coupon_k": 0}, override_path=ov)
        r1 = next(i for i in r_ov["guardrails"]["items"] if i["designator"] == "R1")
        self.assertNotEqual((r1.get("recommended_replacement") or {}).get("lcsc"), "C25744")
        self.assertNotEqual((r1.get("parameter_matched_candidate") or {}).get("lcsc"), "C25744")

    def test_p0_07_and_p1_09_ra6e2_audit_isolates_unknown_rails_and_pending_login(self):
        ra6e2 = Path(
            r"C:\Users\overseas\.gemini\antigravity\brain\d44529bc-8b28-4016-848c-cf25dccb9372"
            r"\scratch\refs\easyeda-viewer\samples\RA6E2-eprj3"
        )
        if not ra6e2.exists():
            self.skipTest("External RA6E2 sample not present on this machine")
        from jlc_fabgate.audit import audit_board

        res = audit_board(ra6e2, board_id="PCB1", order_config={"full_reel_coupon_k": 0})
        self.assertEqual(res["exit_code"], 2)
        items = {i["designator"]: i for i in res["guardrails"]["items"]}
        for ref in ("C15", "C16", "R8"):
            self.assertEqual(items[ref]["state"], "NEEDS_REVIEW", ref)
            self.assertIsNone(items[ref]["recommended_replacement"], ref)
        self.assertEqual(items["C16"]["cn_verified_status"], "pending_login")
        self.assertEqual(items["C16"]["parameter_matched_candidate"]["lcsc"], "C16772")
        self.assertIsNone(res["guardrails"]["summary"]["total_verified_saving_fen"])
        self.assertIsNone(res["bom_cost"]["summary"]["total_safe_saving_fen"])
        self.assertFalse(any(a["action_type"] == "replace_extended_part_whole_group" for a in res["agent_actions"]))


if __name__ == "__main__":
    unittest.main()
