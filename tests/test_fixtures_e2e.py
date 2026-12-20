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
        # 3 unique SMD (1 basic C1525 + 2 extended C60490/C60491); J1 THT excluded!
        bs = data["bom_cost"]["summary"]
        self.assertEqual(bs["smd_unique_parts"], 3)
        self.assertEqual(bs["tht_component_count"], 1)
        self.assertEqual(bs["eco_subtotal_fen"], 9000)  # 5000 + 2 * 2000
        self.assertEqual(bs["total_safe_saving_fen"], 4000)  # both resistors safely replaced!
        self.assertEqual(bs["eco_after_safe_swap_fen"], 5000)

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
        # Only R3 (C60491) is safely eliminable -> exact 2000 fen saved!
        self.assertEqual(data["guardrails"]["summary"]["total_verified_saving_fen"], 2000)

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


if __name__ == "__main__":
    unittest.main()
