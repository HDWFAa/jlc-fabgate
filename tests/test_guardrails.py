"""Unit tests for Stage 3: deterministic R/C safety guardrails and whole-part elimination."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from jlc_fabgate.catalog import OfflineCatalog
from jlc_fabgate.guardrails import check_safety_guardrails


class GuardrailsTest(unittest.TestCase):
    def setUp(self):
        self.cat = OfflineCatalog()

    def tearDown(self):
        self.cat.close()

    def test_fb_shared_part_blocks_whole_group_zero_saving(self):
        """R1 on FB pin + R2 pull-up share extended C60490 -> whole group saving MUST be 0."""
        board = {
            "components": [
                {
                    "designator": "U1",
                    "device_name": "TPS54302",
                    "assembly_role": "SMD",
                    "fitted": True,
                    "pins": [{"pin_number": "4", "pin_name": "FB", "net": "NET_FB"}],
                },
                {
                    "designator": "R1",
                    "lcsc": "C60490",
                    "package": "0402",
                    "assembly_role": "SMD",
                    "fitted": True,
                    "pins": [
                        {"pin_number": "1", "pin_name": "1", "net": "NET_FB"},
                        {"pin_number": "2", "pin_name": "2", "net": "GND"},
                    ],
                },
                {
                    "designator": "R2",
                    "lcsc": "C60490",
                    "package": "0402",
                    "assembly_role": "SMD",
                    "fitted": True,
                    "pins": [
                        {"pin_number": "1", "pin_name": "1", "net": "3V3"},
                        {"pin_number": "2", "pin_name": "2", "net": "GPIO_LED"},
                    ],
                },
                {
                    "designator": "R3",
                    "lcsc": "C60491",
                    "package": "0402",
                    "assembly_role": "SMD",
                    "fitted": True,
                    "pins": [
                        {"pin_number": "1", "pin_name": "1", "net": "3V3"},
                        {"pin_number": "2", "pin_name": "2", "net": "LED_ANODE"},
                    ],
                },
            ],
            "netlist": {
                "NET_FB": [
                    {"designator": "U1", "device_name": "TPS54302", "pin_number": "4", "pin_name": "FB"},
                    {"designator": "R1", "device_name": "RC0402FR-0710KL", "pin_number": "1", "pin_name": "1"},
                ],
                "3V3": [
                    {"designator": "R2", "device_name": "RC0402FR-0710KL", "pin_number": "1", "pin_name": "1"},
                    {"designator": "R3", "device_name": "RC0402FR-071KL", "pin_number": "1", "pin_name": "1"},
                ],
            },
        }
        res = check_safety_guardrails(board, self.cat)
        by_ref = {i["designator"]: i for i in res["items"]}
        self.assertEqual(by_ref["R1"]["state"], "BLOCKED")
        self.assertEqual(by_ref["R2"]["whole_part_override"], "ZERO_SAVING_PARTIAL_ELIMINATION")
        self.assertIsNone(by_ref["R2"]["recommended_replacement"])
        # R3 (C60491) has no blocked sibling -> safe candidate; unconfirmed freshness splits out of verified savings.
        self.assertEqual(by_ref["R3"]["state"], "CANDIDATE")
        self.assertEqual(by_ref["R3"]["recommended_replacement"]["lcsc"], "C11702")
        self.assertEqual(res["summary"]["total_verified_saving_fen"], 0)
        self.assertIsNone(res["summary"]["conditional_saving_fen"])
        pe_r3 = next(p for p in res["part_eliminations"] if p["lcsc"] == "C60491")
        self.assertEqual(pe_r3["status"], "conditional_freshness_review")
        self.assertFalse(pe_r3["freshness_confirmed"])
        self.assertFalse(res["summary"]["savings_reconciled_by_cost_engine"])

    def test_ams1117_output_cap_low_esr_blocked(self):
        board = {
            "components": [
                {
                    "designator": "U2",
                    "device_name": "AMS1117-3.3",
                    "assembly_role": "SMD",
                    "fitted": True,
                    "pins": [
                        {"pin_number": "1", "pin_name": "GND", "net": "GND"},
                        {"pin_number": "2", "pin_name": "VOUT", "net": "3V3_LDO"},
                        {"pin_number": "3", "pin_name": "VIN", "net": "+5V"},
                    ],
                },
                {
                    "designator": "C_OUT",
                    "lcsc": "C7198",
                    "package": "CASE-B-3528-21(MM)",
                    "assembly_role": "SMD",
                    "fitted": True,
                    "pins": [
                        {"pin_number": "1", "pin_name": "1", "net": "3V3_LDO"},
                        {"pin_number": "2", "pin_name": "2", "net": "GND"},
                    ],
                },
            ],
            "netlist": {
                "3V3_LDO": [
                    {"designator": "U2", "device_name": "AMS1117-3.3", "pin_number": "2", "pin_name": "VOUT"},
                    {"designator": "C_OUT", "device_name": "TAJB226K010RNJ", "pin_number": "1", "pin_name": "1"},
                ]
            },
        }
        res = check_safety_guardrails(board, self.cat)
        c_out = res["items"][0]
        self.assertEqual(c_out["state"], "BLOCKED")
        reason_1117 = next(r for r in c_out["reasons"] if r["code"] == "LDO_1117_LOW_ESR_OSCILLATION")
        self.assertIn("SNOS412Q", reason_1117["message"])
        self.assertIn("0.3–22 Ω", reason_1117["message"])
        self.assertIn("22 µF solid tantalum on the output", reason_1117["message"])
        self.assertEqual(res["summary"]["total_verified_saving_fen"], 0)

    def test_v41_crystal_and_typec_cc_attribution_notes(self):
        board = {
            "components": [
                {
                    "designator": "Y1",
                    "device_name": "X322512MSB4SI",
                    "assembly_role": "SMD",
                    "fitted": True,
                    "pins": [{"pin_number": "1", "pin_name": "OSC1", "net": "CLK_IN"}],
                },
                {
                    "designator": "C7",
                    "lcsc": "C1554",
                    "package": "0402",
                    "assembly_role": "SMD",
                    "fitted": True,
                    "pins": [
                        {"pin_number": "1", "pin_name": "1", "net": "CLK_IN"},
                        {"pin_number": "2", "pin_name": "2", "net": "GND"},
                    ],
                },
                {
                    "designator": "R1",
                    "lcsc": "C60490",
                    "package": "0402",
                    "assembly_role": "SMD",
                    "fitted": True,
                    "pins": [
                        {"pin_number": "1", "pin_name": "1", "net": "USB_CC1"},
                        {"pin_number": "2", "pin_name": "2", "net": "GND"},
                    ],
                },
            ],
            "netlist": {
                "CLK_IN": [
                    {"designator": "Y1", "device_name": "X322512MSB4SI", "pin_number": "1", "pin_name": "OSC1"},
                    {"designator": "C7", "device_name": "0402CG200J500NT", "pin_number": "1", "pin_name": "1"},
                ],
                "USB_CC1": [
                    {"designator": "R1", "device_name": "RC0402FR-0710KL", "pin_number": "1", "pin_name": "1"},
                ],
            },
        }
        res = check_safety_guardrails(board, self.cat)
        by_ref = {i["designator"]: i for i in res["items"]}
        c7_msgs = " ".join(r["message"] for r in by_ref["C7"]["reasons"])
        r1_msgs = " ".join(r["message"] for r in by_ref["R1"]["reasons"])
        self.assertIn("CD00221665", c7_msgs)
        self.assertIn("CL=(CL1*CL2)/(CL1+CL2)+Cs", c7_msgs)
        self.assertIn("5.1 kΩ", r1_msgs)
        self.assertIn("±10%", r1_msgs)
        self.assertIn("±5%", r1_msgs)
        self.assertIn("Type-C R2.0 Table 4-25", r1_msgs)

    def test_hv_rail_class2_mlcc_dc_bias_and_unknown_rail(self):
        board = {
            "components": [
                {
                    "designator": "C_HV",
                    "lcsc": "C57895",  # 2.2uF 25V 0603 X5R (extended)
                    "package": "0603",
                    "assembly_role": "SMD",
                    "fitted": True,
                    "pins": [
                        {"pin_number": "1", "pin_name": "1", "net": "+12V"},
                        {"pin_number": "2", "pin_name": "2", "net": "GND"},
                    ],
                },
                {
                    "designator": "C_UNK",
                    "lcsc": "C1525",
                    "package": "0402",
                    "assembly_role": "SMD",
                    "fitted": True,
                    "pins": [
                        {"pin_number": "1", "pin_name": "1", "net": "NET_MYSTERY"},
                        {"pin_number": "2", "pin_name": "2", "net": "GND"},
                    ],
                },
            ],
            "netlist": {
                "+12V": [{"designator": "C_HV", "device_name": "CL10A225KA8NNNC", "pin_number": "1", "pin_name": "1"}],
                "NET_MYSTERY": [{"designator": "C_UNK", "device_name": "CL05B104KO5NNNC", "pin_number": "1", "pin_name": "1"}],
            },
        }
        res = check_safety_guardrails(board, self.cat)
        by_ref = {i["designator"]: i for i in res["items"]}
        self.assertEqual(by_ref["C_HV"]["rail_voltage_v"], 12.0)
        self.assertIn("HV_RAIL_CLASS2_MLCC_DC_BIAS", {r["code"] for r in by_ref["C_HV"]["reasons"]})
        self.assertEqual(by_ref["C_HV"]["state"], "BLOCKED")  # also no 0603 25V 10uF Basic
        self.assertEqual(by_ref["C_UNK"]["rail_voltage_status"], "unknown")
        self.assertIsNone(by_ref["C_UNK"]["rail_voltage_v"])

    def test_degraded_mode_when_netlist_missing(self):
        board = {
            "components": [
                {
                    "designator": "R1",
                    "lcsc": "C60490",
                    "package": "0402",
                    "assembly_role": "SMD",
                    "fitted": True,
                    "pins": [],
                }
            ],
            "netlist": {},
        }
        res = check_safety_guardrails(board, self.cat)
        self.assertFalse(res["netlist_available"])
        self.assertEqual(res["items"][0]["state"], "NEEDS_REVIEW")
        self.assertIsNone(res["summary"]["total_verified_saving_fen"])

    def test_p0_07_unknown_rail_missing_pins_and_signal_not_applicable(self):
        board = {
            "components": [
                {
                    # Counterexample 1: C14445 on undeclared VIN_RAW + GND MUST be NEEDS_REVIEW (not CANDIDATE/C52923).
                    "designator": "C_RAW",
                    "lcsc": "C14445",
                    "package": "0402",
                    "assembly_role": "SMD",
                    "fitted": True,
                    "pins": [
                        {"pin_number": "1", "pin_name": "1", "net": "VIN_RAW"},
                        {"pin_number": "2", "pin_name": "2", "net": "GND"},
                    ],
                },
                {
                    # Counterexample 2: empty pins while board netlist exists -> NEEDS_REVIEW (MISSING_COMPONENT_PINS).
                    "designator": "C_NOPIN",
                    "lcsc": "C14445",
                    "package": "0402",
                    "assembly_role": "SMD",
                    "fitted": True,
                    "pins": [],
                },
                {
                    # Ordinary non-power signal nets on resistor -> rail_voltage_status="not_applicable", CANDIDATE!
                    "designator": "R_SIG",
                    "lcsc": "C60490",
                    "package": "0402",
                    "assembly_role": "SMD",
                    "fitted": True,
                    "pins": [
                        {"pin_number": "1", "pin_name": "1", "net": "GPIO_A"},
                        {"pin_number": "2", "pin_name": "2", "net": "GPIO_B"},
                    ],
                },
            ],
            "netlist": {
                "VIN_RAW": [{"designator": "C_RAW", "device_name": "CL05A105KP5NNNC", "pin_number": "1", "pin_name": "1"}],
                "GPIO_A": [{"designator": "R_SIG", "device_name": "RC0402FR-0710KL", "pin_number": "1", "pin_name": "1"}],
                "GPIO_B": [{"designator": "R_SIG", "device_name": "RC0402FR-0710KL", "pin_number": "2", "pin_name": "2"}],
            },
        }
        res = check_safety_guardrails(board, self.cat)
        by_ref = {i["designator"]: i for i in res["items"]}

        self.assertEqual(by_ref["C_RAW"]["state"], "NEEDS_REVIEW")
        self.assertEqual(by_ref["C_RAW"]["rail_voltage_status"], "unknown")
        self.assertIn("VIN_RAW", by_ref["C_RAW"]["unknown_rail_nets"])
        self.assertIsNone(by_ref["C_RAW"]["recommended_replacement"])
        self.assertIn("UNKNOWN_RAIL_VOLTAGE", {r["code"] for r in by_ref["C_RAW"]["reasons"]})

        self.assertEqual(by_ref["C_NOPIN"]["state"], "NEEDS_REVIEW")
        self.assertEqual(by_ref["C_NOPIN"]["pin_coverage_status"], "missing")
        self.assertIsNone(by_ref["C_NOPIN"]["recommended_replacement"])
        self.assertIn("MISSING_COMPONENT_PINS", {r["code"] for r in by_ref["C_NOPIN"]["reasons"]})

        # Same LCSC C14445 group MUST NOT be full_elimination_safe.
        pe_14445 = next(p for p in res["part_eliminations"] if p["lcsc"] == "C14445")
        self.assertEqual(pe_14445["status"], "needs_review_pending")
        self.assertIsNone(pe_14445["saving_fen"])
        self.assertIsNone(pe_14445["replacement"])

        # Resistor on ordinary signal nets is explicitly not_applicable (not forced unknown).
        self.assertEqual(by_ref["R_SIG"]["rail_voltage_status"], "not_applicable")
        self.assertEqual(by_ref["R_SIG"]["unknown_rail_nets"], [])
        self.assertEqual(by_ref["R_SIG"]["signal_nets"], ["GPIO_A", "GPIO_B"])
        self.assertEqual(by_ref["R_SIG"]["state"], "CANDIDATE")
        self.assertEqual(by_ref["R_SIG"]["recommended_replacement"]["lcsc"], "C25744")

    def test_p1_09_pending_login_and_pending_source_excluded_from_autoswap(self):
        board = {
            "components": [
                {
                    # C106258 is pending_login; parameter-matched C16772 is untagged (None).
                    "designator": "C16",
                    "lcsc": "C106258",
                    "package": "0402",
                    "assembly_role": "SMD",
                    "fitted": True,
                    "pins": [
                        {"pin_number": "1", "pin_name": "1", "net": "3V3"},
                        {"pin_number": "2", "pin_name": "2", "net": "GND"},
                    ],
                },
                {
                    # C82868 is pending_source; parameter-matched C25768 is untagged (None).
                    "designator": "R_SRC",
                    "lcsc": "C82868",
                    "package": "0402",
                    "assembly_role": "SMD",
                    "fitted": True,
                    "pins": [
                        {"pin_number": "1", "pin_name": "1", "net": "3V3"},
                        {"pin_number": "2", "pin_name": "2", "net": "GND"},
                    ],
                },
            ],
            "netlist": {
                "3V3": [
                    {"designator": "C16", "device_name": "C106258", "pin_number": "1", "pin_name": "1"},
                    {"designator": "R_SRC", "device_name": "C82868", "pin_number": "1", "pin_name": "1"},
                ]
            },
        }
        res = check_safety_guardrails(board, self.cat)
        by_ref = {i["designator"]: i for i in res["items"]}

        self.assertEqual(by_ref["C16"]["state"], "NEEDS_REVIEW")
        self.assertEqual(by_ref["C16"]["cn_verified_status"], "pending_login")
        self.assertIsNone(by_ref["C16"]["recommended_replacement"])
        self.assertEqual(by_ref["C16"]["parameter_matched_candidate"]["lcsc"], "C16772")
        self.assertIn("UNVERIFIED_PART_EVIDENCE", {r["code"] for r in by_ref["C16"]["reasons"]})
        self.assertIn("UNVERIFIED_CANDIDATE_EVIDENCE", {r["code"] for r in by_ref["C16"]["reasons"]})

        self.assertEqual(by_ref["R_SRC"]["state"], "NEEDS_REVIEW")
        self.assertEqual(by_ref["R_SRC"]["cn_verified_status"], "pending_source")
        self.assertIsNone(by_ref["R_SRC"]["recommended_replacement"])
        self.assertEqual(by_ref["R_SRC"]["parameter_matched_candidate"]["lcsc"], "C25768")

        for pe in res["part_eliminations"]:
            self.assertEqual(pe["status"], "needs_review_pending")
            self.assertIsNone(pe["saving_fen"])
            self.assertIsNone(pe["replacement"])


if __name__ == "__main__":
    unittest.main()
