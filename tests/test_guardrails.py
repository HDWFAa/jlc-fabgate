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
        # R3 (C60491) has no blocked sibling -> safe full elimination saving 2000 fen!
        self.assertEqual(by_ref["R3"]["state"], "CANDIDATE")
        self.assertEqual(by_ref["R3"]["recommended_replacement"]["lcsc"], "C11702")
        self.assertEqual(res["summary"]["total_verified_saving_fen"], 2000)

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
        self.assertEqual(res["summary"]["total_verified_saving_fen"], 0)


if __name__ == "__main__":
    unittest.main()
