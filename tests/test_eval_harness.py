"""Unit & integration tests for v5.0 Stage B: eval_harness, diff_gate_reports (CLI+MCP #7),
eval_metrics, Top-5 deterministic electrical_margins, and read-only emit-lceda-script."""

from __future__ import annotations

import copy
import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures"
sys.path.insert(0, str(ROOT / "src"))

from jlc_fabgate.audit import audit_board, render_audit_markdown
from jlc_fabgate.catalog import OfflineCatalog
from jlc_fabgate.eval_harness import (
    ADVISORY_HEADER,
    compute_eval_metrics,
    diff_gate_reports,
    emit_lceda_advisory_script,
    evaluate_electrical_margins,
    render_diff_markdown,
)
from jlc_fabgate.mcp_server import handle_jsonrpc_message
from jlc_fabgate.parser import compute_dir_sha256
from test_parser import _make_minimal_eprj3, _rec


def _sample_report(
    *,
    exit_code: int = 0,
    status: str = "ok",
    actions: list[dict] | None = None,
    dfm_status: str = "PASS",
    fail_count: int = 0,
    warn_count: int = 0,
    pass_count: int = 5,
    dfm_checks: dict[str, str] | None = None,
    min_edge_mm: float | None = 1.5,
    routed: int = 4,
    total_nets: int = 4,
    eco_subtotal_fen: int | None = 9000,
    eco_after_fen: int | None = 5000,
    saving_fen: int | None = 4000,
) -> dict:
    checks_map = dfm_checks or {f"DFM-0{i}": "PASS" for i in range(1, 6)}
    return {
        "tool": "jlc-fabgate",
        "version": "1.1.0",
        "exit_code": exit_code,
        "status": status,
        "readonly_sha256_verified": True,
        "inspection": {"project_name": "demo_proj"},
        "pcb_dfm": {
            "status": dfm_status,
            "summary": {
                "pass_count": pass_count,
                "warn_count": warn_count,
                "fail_count": fail_count,
                "routed_net_count": routed,
                "total_net_count": total_nets,
                "min_edge_clearance_mm": min_edge_mm,
            },
            "checks": [{"rule_id": k, "status": v, "findings": []} for k, v in sorted(checks_map.items())],
        },
        "bom_cost": {
            "summary": {
                "eco_subtotal_fen": eco_subtotal_fen,
                "eco_after_safe_swap_fen": eco_after_fen,
                "total_safe_saving_fen": saving_fen,
            }
        },
        "agent_actions": actions if actions is not None else [],
    }


def _act(aid: str, prio: str, code: str = "RULE", pillar: str = "pcb_dfm", summary: str = "msg") -> dict:
    return {
        "action_id": aid,
        "action_type": "fix_item",
        "rule_code": code,
        "priority": prio,
        "pillar": pillar,
        "target_scope": "component",
        "targets": ["R1"],
        "untrusted_data": {},
        "summary": summary,
        "suggested_fix": "fix it",
        "safety_constraint": "readonly",
    }


class _FakeCatalog:
    def __init__(self, mapping: dict[str, dict]) -> None:
        self._map = {k.upper(): v for k, v in mapping.items()}

    def get_part(self, lcsc: str | None) -> dict | None:
        if not lcsc:
            return None
        return self._map.get(lcsc.upper())


class EvalHarnessTest(unittest.TestCase):
    def _run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1"}
        return subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-m", "jlc_fabgate.cli", *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
        )

    # ------------------------------------------------------------------
    # 1. diff_gate_reports (4 verdicts, integer fen, validation, parity)
    # ------------------------------------------------------------------

    def test_diff_four_verdicts_and_integer_fen_deltas(self):
        # 1) improved_to_pass
        b1 = _sample_report(
            exit_code=2,
            status="needs_attention",
            actions=[_act("ACT-P0-1", "P0_BLOCKER"), _act("ACT-P1-1", "P1_COST")],
            dfm_status="FAIL",
            fail_count=1,
            pass_count=4,
            dfm_checks={"DFM-01": "FAIL", "DFM-02": "PASS", "DFM-03": "PASS", "DFM-04": "PASS", "DFM-05": "PASS"},
            min_edge_mm=0.12,
            routed=3,
            total_nets=4,
            eco_subtotal_fen=9000,
            eco_after_fen=5000,
            saving_fen=4000,
        )
        a1 = _sample_report(
            exit_code=0,
            status="ok",
            actions=[_act("ACT-P1-1", "P1_COST")],
            dfm_status="PASS",
            fail_count=0,
            pass_count=5,
            min_edge_mm=0.85,
            routed=4,
            total_nets=4,
            eco_subtotal_fen=7000,
            eco_after_fen=5000,
            saving_fen=2000,
        )
        d1 = diff_gate_reports(b1, a1)
        self.assertEqual(d1["verdict"], "improved_to_pass")
        self.assertEqual(d1["exit_code_transition"], {"before": 2, "after": 0})
        self.assertEqual(d1["actions_delta"]["resolved"], ["ACT-P0-1"])
        self.assertEqual(d1["actions_delta"]["remaining"], ["ACT-P1-1"])
        self.assertEqual(d1["actions_delta"]["newly_introduced"], [])
        self.assertEqual(d1["actions_delta"]["by_priority"]["P0_BLOCKER"], {"before": 1, "after": 0, "delta": -1})
        self.assertEqual(d1["dfm_delta"]["checks"]["DFM-01"], {"before": "FAIL", "after": "PASS", "changed": True})
        self.assertAlmostEqual(d1["dfm_delta"]["min_edge_clearance_mm"]["delta_mm"], 0.73, places=5)
        self.assertEqual(d1["dfm_delta"]["routed_net_count"]["delta"], 1)
        self.assertIs(type(d1["cost_delta_fen"]["eco_subtotal_delta_fen"]), int)
        self.assertEqual(d1["cost_delta_fen"]["eco_subtotal_delta_fen"], -2000)
        self.assertEqual(d1["cost_delta_fen"]["eco_after_safe_swap_delta_fen"], 0)
        self.assertEqual(d1["cost_delta_fen"]["total_safe_saving_delta_fen"], -2000)

        # 2) improved_still_blocked
        a2 = _sample_report(
            exit_code=2,
            status="needs_attention",
            actions=[_act("ACT-P0-2", "P0_BLOCKER"), _act("ACT-P1-1", "P1_COST")],
            dfm_status="FAIL",
            fail_count=1,
            pass_count=4,
            eco_subtotal_fen=None,
            eco_after_fen=5000,
            saving_fen=None,
        )
        b2 = _sample_report(
            exit_code=2,
            status="needs_attention",
            actions=[_act("ACT-P0-1", "P0_BLOCKER"), _act("ACT-P0-2", "P0_BLOCKER"), _act("ACT-P1-1", "P1_COST")],
            dfm_status="FAIL",
            fail_count=2,
            pass_count=3,
            eco_subtotal_fen=9000,
            eco_after_fen=5000,
            saving_fen=4000,
        )
        d2 = diff_gate_reports(b2, a2)
        self.assertEqual(d2["verdict"], "improved_still_blocked")
        # None propagation for integer-fen deltas
        self.assertIsNone(d2["cost_delta_fen"]["eco_subtotal_delta_fen"])
        self.assertIsNone(d2["cost_delta_fen"]["total_safe_saving_delta_fen"])
        self.assertEqual(d2["cost_delta_fen"]["eco_after_safe_swap_delta_fen"], 0)

        # 3) unchanged
        d3 = diff_gate_reports(a1, copy.deepcopy(a1))
        self.assertEqual(d3["verdict"], "unchanged")
        self.assertEqual(d3["actions_delta"]["resolved_count"], 0)
        self.assertEqual(d3["actions_delta"]["newly_introduced_count"], 0)

        # 4) regressed (new P0 / exit 0->2 / dfm fail increase)
        d4 = diff_gate_reports(a1, b1)
        self.assertEqual(d4["verdict"], "regressed")
        d4b = diff_gate_reports(
            _sample_report(exit_code=2, status="needs_attention", actions=[], fail_count=1, dfm_status="FAIL"),
            _sample_report(exit_code=2, status="needs_attention", actions=[_act("ACT-NEW-P0", "P0_BLOCKER")], fail_count=1, dfm_status="FAIL"),
        )
        self.assertEqual(d4b["verdict"], "regressed")

        # Markdown rendering escapes injected headers
        evil_after = _sample_report(
            exit_code=2,
            status="needs_attention",
            actions=[_act("ACT-EVIL", "P0_BLOCKER", summary="bad\n## INJECTED_HEADER")],
            fail_count=1,
            dfm_status="FAIL",
        )
        md = render_diff_markdown(diff_gate_reports(a1, evil_after))
        for line in md.splitlines():
            self.assertFalse(line.lstrip().startswith("## INJECTED_HEADER"), line)
        self.assertIn("regressed", md)

    def test_diff_invalid_inputs_and_cli_mcp_parity(self):
        bad_reports = [
            [],
            "not-a-dict",
            {"exit_code": 0},
            {"exit_code": True, "status": "ok", "agent_actions": []},
            {"tool": "other", "exit_code": 0, "status": "ok", "agent_actions": []},
            {"exit_code": 0, "status": "ok", "agent_actions": [{"action_id": "A1"}]},
            _sample_report(eco_subtotal_fen=90.5),  # type: ignore[arg-type]
        ]
        valid = _sample_report()
        for bad in bad_reports:
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                diff_gate_reports(bad, valid)  # type: ignore[arg-type]

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            b_path = tmp / "before.json"
            a_path = tmp / "after.json"
            bad_path = tmp / "bad.json"
            before = audit_board(FIXTURES / "fixture6_dfm_geometry_traps", order_config=json.loads((FIXTURES / "order_dfm_trap.json").read_text(encoding="utf-8")))
            after = audit_board(FIXTURES / "fixture1_small_2layer", order_config=json.loads((FIXTURES / "order_eco.json").read_text(encoding="utf-8")))
            b_path.write_text(json.dumps(before, ensure_ascii=False), encoding="utf-8")
            a_path.write_text(json.dumps(after, ensure_ascii=False), encoding="utf-8")
            bad_path.write_text('{"oops": 1}', encoding="utf-8")

            # CLI exit 3 on invalid report
            cli_bad = self._run_cli("diff", str(bad_path), str(a_path))
            self.assertEqual(cli_bad.returncode, 3, cli_bad.stderr)
            self.assertNotIn("Traceback", cli_bad.stderr)

            # MCP isError=True, exit_code=3 on invalid report
            mcp_bad = handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "diff_gate_reports", "arguments": {"before_report": {"oops": 1}, "after_report": after}},
                }
            )
            self.assertTrue(mcp_bad["result"]["isError"])
            self.assertEqual(mcp_bad["result"]["_meta"]["exit_code"], 3)

            # CLI vs MCP exact 1-to-1 JSON parity (both path mode and dict mode)
            cli_ok = self._run_cli("diff", str(b_path), str(a_path), "--format", "json")
            self.assertEqual(cli_ok.returncode, 0, cli_ok.stderr)
            cli_json = json.loads(cli_ok.stdout)

            mcp_dict = handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "diff_gate_reports",
                        "arguments": {"before_report": before, "after_report": after, "format": "json"},
                    },
                }
            )
            self.assertFalse(mcp_dict["result"]["isError"])
            self.assertEqual(mcp_dict["result"]["_meta"]["exit_code"], 0)
            self.assertEqual(cli_json, json.loads(mcp_dict["result"]["content"][0]["text"]))

            mcp_path = handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "diff_gate_reports",
                        "arguments": {"before_report": str(b_path), "after_report": str(a_path), "format": "json"},
                    },
                }
            )
            self.assertFalse(mcp_path["result"]["isError"])
            self.assertEqual(cli_json, json.loads(mcp_path["result"]["content"][0]["text"]))

            mcp_md = handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "diff_gate_reports",
                        "arguments": {"before_report": str(b_path), "after_report": str(a_path), "format": "md"},
                    },
                }
            )
            self.assertFalse(mcp_md["result"]["isError"])
            self.assertIn("improved_to_pass", mcp_md["result"]["content"][0]["text"])

    def test_e2e_temp_project_fail_to_pass_evolution(self):
        """Construct a real .eprj3 board with an edge-clearance FAIL, fix the pad in-place on temp copy, assert improved_to_pass."""
        with tempfile.TemporaryDirectory() as td:
            proj = _make_minimal_eprj3(Path(td) / "evolve")
            pcb_path = proj / "pcb" / "PCB1.epcb2"
            # Move R1 near the left edge (x=5 mil -> pad edge outside/too close to x=0 outline).
            orig_text = pcb_path.read_text(encoding="utf-8")
            # Insert a standalone via at (5, 500) mil -> 0.127 mm from board edge (< 0.30 mm FAIL).
            bad_via = _rec({"type": "VIA", "ticket": 900, "id": "via-edge"}, {"layerId": 1, "centerX": 5, "centerY": 500, "diameter": 24, "drill": 12, "net": "GND"})
            pcb_path.write_text(orig_text + "\n" + bad_via, encoding="utf-8")

            before = audit_board(proj, order_config={"full_reel_coupon_k": 0})
            self.assertEqual(before["exit_code"], 2)
            self.assertEqual(before["pcb_dfm"]["status"], "FAIL")

            # Fix the via by moving it well inside the board (x=400 mil = 10.16 mm).
            good_via = _rec({"type": "VIA", "ticket": 901, "id": "via-edge"}, {"layerId": 1, "centerX": 400, "centerY": 500, "diameter": 24, "drill": 12, "net": "GND"})
            pcb_path.write_text(orig_text + "\n" + good_via, encoding="utf-8")

            after = audit_board(proj, order_config={"full_reel_coupon_k": 0})
            self.assertEqual(after["exit_code"], 0)
            self.assertNotEqual(after["pcb_dfm"]["status"], "FAIL")

            diff = diff_gate_reports(before, after)
            self.assertEqual(diff["verdict"], "improved_to_pass")
            self.assertEqual(diff["exit_code_transition"], {"before": 2, "after": 0})
            self.assertEqual(diff["dfm_delta"]["checks"]["DFM-01"]["before"], "FAIL")
            self.assertEqual(diff["dfm_delta"]["checks"]["DFM-01"]["after"], "PASS")
            self.assertGreaterEqual(diff["actions_delta"]["resolved_count"], 1)

    # ------------------------------------------------------------------
    # 2. eval_metrics
    # ------------------------------------------------------------------

    def test_eval_metrics_compression_and_binary_exclusion(self):
        with tempfile.TemporaryDirectory() as td:
            proj = _make_minimal_eprj3(Path(td) / "metrics_proj")
            # Add a huge fake PNG binary file that MUST be excluded from raw_project_bytes.
            (proj / "preview.png").write_bytes(b"\x89PNG" + b"\x00" * 200_000)
            sha0 = compute_dir_sha256(proj)
            res = audit_board(proj, order_config={"full_reel_coupon_k": 0})
            self.assertEqual(sha0, compute_dir_sha256(proj))

            em = res["eval_metrics"]
            self.assertGreater(em["raw_project_bytes"], 0)
            self.assertLess(em["raw_project_bytes"], 100_000)  # PNG excluded
            self.assertNotIn(".png", em["raw_files_by_ext"])
            self.assertEqual(em["raw_estimated_tokens"], math.ceil(em["raw_project_bytes"] / 4))
            self.assertGreater(em["actions_compression_ratio"], 0.0)
            self.assertGreater(em["audit_compression_ratio"], 0.0)
            self.assertIn("UTF-8 字节数 / 4", em["token_estimator_note"])

            md = render_audit_markdown(res)
            self.assertIn("上下文压缩比（eval_metrics）", md)
            # Standalone helper matches expected formula
            em2 = compute_eval_metrics(proj, res)
            self.assertEqual(em2["raw_project_bytes"], em["raw_project_bytes"])

    # ------------------------------------------------------------------
    # 3. electrical_margins (Top 5 checks: hits + skipped_missing_input)
    # ------------------------------------------------------------------

    def test_electrical_margins_top5_all_skipped_when_empty(self):
        res = evaluate_electrical_margins({"components": [], "netlist": {}}, order_config={}, catalog=None)
        self.assertTrue(res["advisory_only"])
        self.assertEqual(res["summary"]["total_checks"], 5)
        self.assertEqual(res["summary"]["skipped_count"], 5)
        self.assertEqual([c["check_id"] for c in res["checks"]], ["EM-01", "EM-02", "EM-03", "EM-04", "EM-05"])

    def test_electrical_margins_em01_usbc_cc(self):
        # Fail: shared single CC resistor / shorted CC1 & CC2
        cat = _FakeCatalog({"CR5K1": {"category": "resistor", "value_ohms": 5100.0}, "CR10K": {"category": "resistor", "value_ohms": 10000.0}})
        comps_shared = [
            {"designator": "J1", "device_name": "TYPE-C-16P", "fitted": True, "pins": [{"pin_name": "CC1", "net": "CC_COM"}, {"pin_name": "CC2", "net": "CC_COM"}]},
            {"designator": "R1", "lcsc": "CR5K1", "value": "5.1kΩ", "fitted": True, "pins": [{"pin_name": "1", "net": "CC_COM"}, {"pin_name": "2", "net": "GND"}]},
        ]
        nl_shared = {
            "CC_COM": [{"designator": "J1", "pin_name": "CC1"}, {"designator": "J1", "pin_name": "CC2"}, {"designator": "R1", "pin_name": "1"}],
            "GND": [{"designator": "R1", "pin_name": "2"}],
        }
        r_fail = evaluate_electrical_margins({"components": comps_shared, "netlist": nl_shared}, catalog=cat)
        self.assertEqual(r_fail["checks"][0]["status"], "fail")

        # Warn: independent resistors but wrong value (10k instead of 5.1k)
        comps_wrong = [
            {"designator": "J1", "device_name": "USB-C", "fitted": True, "pins": [{"pin_name": "CC1", "net": "CC1"}, {"pin_name": "CC2", "net": "CC2"}]},
            {"designator": "R1", "lcsc": "CR10K", "value": "10k", "fitted": True, "pins": [{"pin_name": "1", "net": "CC1"}, {"pin_name": "2", "net": "GND"}]},
            {"designator": "R2", "lcsc": "CR5K1", "value": "5.1k", "fitted": True, "pins": [{"pin_name": "1", "net": "CC2"}, {"pin_name": "2", "net": "GND"}]},
        ]
        nl_wrong = {
            "CC1": [{"designator": "J1", "pin_name": "CC1"}, {"designator": "R1", "pin_name": "1"}],
            "CC2": [{"designator": "J1", "pin_name": "CC2"}, {"designator": "R2", "pin_name": "1"}],
            "GND": [{"designator": "R1", "pin_name": "2"}, {"designator": "R2", "pin_name": "2"}],
        }
        r_warn = evaluate_electrical_margins({"components": comps_wrong, "netlist": nl_wrong}, catalog=cat)
        self.assertEqual(r_warn["checks"][0]["status"], "warn")

        # Pass: independent 5.1k each
        comps_ok = copy.deepcopy(comps_wrong)
        comps_ok[1]["lcsc"] = "CR5K1"
        comps_ok[1]["value"] = "5.1k"
        r_ok = evaluate_electrical_margins({"components": comps_ok, "netlist": nl_wrong}, catalog=cat)
        self.assertEqual(r_ok["checks"][0]["status"], "pass")

    def test_electrical_margins_em02_i2c_pullups(self):
        cat = _FakeCatalog({"R4K7": {"category": "resistor", "value_ohms": 4700.0}, "R100K": {"category": "resistor", "value_ohms": 100000.0}})
        comps_warn = [
            {"designator": "R1", "lcsc": "R100K", "fitted": True, "pins": [{"pin_name": "1", "net": "SDA"}, {"pin_name": "2", "net": "3V3"}]},
            {"designator": "R2", "lcsc": "R4K7", "fitted": True, "pins": [{"pin_name": "1", "net": "SCL"}, {"pin_name": "2", "net": "3V3"}]},
        ]
        nl = {
            "SDA": [{"designator": "R1", "pin_name": "1"}],
            "SCL": [{"designator": "R2", "pin_name": "1"}],
            "3V3": [{"designator": "R1", "pin_name": "2"}, {"designator": "R2", "pin_name": "2"}],
        }
        r_warn = evaluate_electrical_margins({"components": comps_warn, "netlist": nl}, catalog=cat)
        self.assertEqual(r_warn["checks"][1]["status"], "warn")

        comps_ok = copy.deepcopy(comps_warn)
        comps_ok[0]["lcsc"] = "R4K7"
        r_ok = evaluate_electrical_margins({"components": comps_ok, "netlist": nl}, catalog=cat)
        self.assertEqual(r_ok["checks"][1]["status"], "pass")

        # Unknown resistance -> skipped_missing_input
        comps_unk = [
            {"designator": "R1", "value": "", "fitted": True, "pins": [{"pin_name": "1", "net": "SDA"}, {"pin_name": "2", "net": "3V3"}]},
            {"designator": "R2", "value": "", "fitted": True, "pins": [{"pin_name": "1", "net": "SCL"}, {"pin_name": "2", "net": "3V3"}]},
        ]
        r_skip = evaluate_electrical_margins({"components": comps_unk, "netlist": nl}, catalog=None)
        self.assertEqual(r_skip["checks"][1]["status"], "skipped_missing_input")

    def test_electrical_margins_em03_mcu_strap_hard_short(self):
        comps = [
            {"designator": "U1", "device_name": "ESP32", "fitted": True, "pins": [{"pin_name": "NRST", "net": "GND"}, {"pin_name": "BOOT0", "net": "3V3"}]},
        ]
        nl = {
            "GND": [{"designator": "U1", "pin_name": "NRST"}],
            "3V3": [{"designator": "U1", "pin_name": "BOOT0"}],
        }
        res = evaluate_electrical_margins({"components": comps, "netlist": nl}, catalog=None)
        em03 = res["checks"][2]
        self.assertEqual(em03["status"], "warn")
        self.assertEqual(len(em03["details"]["items"]), 2)

    def test_electrical_margins_em04_ldo_thermal_and_skip(self):
        cat = _FakeCatalog({"C6186": {"category": "ic_ldo", "mpn": "AMS1117-3.3"}})
        comps = [
            {
                "designator": "U1",
                "lcsc": "C6186",
                "device_name": "AMS1117-3.3",
                "fitted": True,
                "pins": [
                    {"pin_number": "3", "pin_name": "VIN", "net": "12V"},
                    {"pin_number": "2", "pin_name": "VOUT", "net": "3V3"},
                    {"pin_number": "1", "pin_name": "GND", "net": "GND"},
                ],
            }
        ]
        # Missing rail_currents_a -> skipped_missing_input
        r_skip = evaluate_electrical_margins({"components": comps, "netlist": {}}, order_config={}, catalog=cat)
        self.assertEqual(r_skip["checks"][3]["status"], "skipped_missing_input")

        # High dissipation: (12 - 3.3) * 0.2 = 1.74 W > 0.5 W -> warn
        r_hot = evaluate_electrical_margins(
            {"components": comps, "netlist": {}},
            order_config={"rail_currents_a": {"3V3": 0.2}},
            catalog=cat,
        )
        em04_hot = r_hot["checks"][3]
        self.assertEqual(em04_hot["status"], "warn")
        self.assertAlmostEqual(em04_hot["details"]["ldos"][0]["power_w"], 1.74, places=3)

        # Low dropout on 1117: (4.0 - 3.3) = 0.7 V < 1.0 V -> warn
        r_drop = evaluate_electrical_margins(
            {"components": comps, "netlist": {}},
            order_config={"rail_voltages": {"12V": 4.0}, "rail_currents_a": {"3V3": 0.1}},
            catalog=cat,
        )
        self.assertEqual(r_drop["checks"][3]["status"], "warn")

        # Reversed rails: (2.0 - 3.3) < 0 -> fail
        r_rev = evaluate_electrical_margins(
            {"components": comps, "netlist": {}},
            order_config={"rail_voltages": {"12V": 2.0}, "rail_currents_a": {"3V3": 0.1}},
            catalog=cat,
        )
        self.assertEqual(r_rev["checks"][3]["status"], "fail")

    def test_electrical_margins_em05_cap_derating(self):
        cat = _FakeCatalog(
            {
                "CAP10V": {"category": "capacitor", "voltage_v": 10.0},
                "CAP16V": {"category": "capacitor", "voltage_v": 16.0},
                "CAP50V": {"category": "capacitor", "voltage_v": 50.0},
            }
        )
        comps = [
            {"designator": "C1", "lcsc": "CAP10V", "fitted": True, "pins": [{"pin_name": "1", "net": "12V"}, {"pin_name": "2", "net": "GND"}]},
            {"designator": "C2", "lcsc": "CAP16V", "fitted": True, "pins": [{"pin_name": "1", "net": "12V"}, {"pin_name": "2", "net": "GND"}]},
            {"designator": "C3", "lcsc": "CAP50V", "fitted": True, "pins": [{"pin_name": "1", "net": "12V"}, {"pin_name": "2", "net": "GND"}]},
        ]
        res = evaluate_electrical_margins({"components": comps, "netlist": {}}, catalog=cat)
        em05 = res["checks"][4]
        self.assertEqual(em05["status"], "fail")
        by_des = {i["designator"]: i for i in em05["details"]["items"]}
        self.assertEqual(by_des["C1"]["status"], "fail")   # 10/12 = 0.833
        self.assertEqual(by_des["C2"]["status"], "warn")   # 16/12 = 1.333
        self.assertEqual(by_des["C3"]["status"], "pass")   # 50/12 = 4.167

    # ------------------------------------------------------------------
    # 4. emit-lceda-script (anti-injection + strictly read-only)
    # ------------------------------------------------------------------

    def test_emit_lceda_script_anti_injection_and_readonly(self):
        evil_des = "R1; rm -rf /; $(whoami)"
        evil_net = "NET`id`|cat>/tmp/pwn"
        with tempfile.TemporaryDirectory() as td:
            proj = _make_minimal_eprj3(Path(td) / "emit_proj")
            pcb_path = proj / "pcb" / "PCB1.epcb2"
            extra = [
                _rec({"type": "COMPONENT", "ticket": 950, "id": "comp-evil"}, {"layerId": 1, "x": 500, "y": 500, "angle": 0, "attrs": {}}),
                _rec({"type": "ATTR", "ticket": 951, "id": "ev1"}, {"parentId": "comp-evil", "key": "Designator", "value": evil_des}),
                _rec({"type": "ATTR", "ticket": 952, "id": "ev2"}, {"parentId": "comp-evil", "key": "Supplier Part", "value": "C60490"}),
                _rec({"type": "ATTR", "ticket": 953, "id": "ev3"}, {"parentId": "comp-evil", "key": "Footprint", "value": "fp-0402"}),
                _rec({"type": "PAD_NET", "ticket": 954, "id": '["PAD_NET","comp-evil","1","p1"]'}, {"padNet": evil_net}),
                _rec({"type": "PAD_NET", "ticket": 955, "id": '["PAD_NET","comp-evil","2","p2"]'}, {"padNet": "BUCK_FB"}),
            ]
            pcb_path.write_text(pcb_path.read_text(encoding="utf-8") + "\n" + "\n".join(extra), encoding="utf-8")

            sha_before = compute_dir_sha256(proj)
            audit_res = audit_board(proj, order_config={"full_reel_coupon_k": 0})
            emitted = emit_lceda_advisory_script(audit_res)
            text = emitted["script_text"]

            self.assertFalse(emitted["modifies_source_project"])
            self.assertIn(ADVISORY_HEADER, text)
            self.assertNotIn("$(whoami)", text)
            self.assertNotIn("`id`", text)
            self.assertNotIn("`", text)
            self.assertNotIn(";", text)
            self.assertNotIn("|cat", text)
            self.assertNotIn(">/tmp/pwn", text)

            # CLI refuses --out inside source .eprj3 directory (exit 3)
            bad_out = proj / "unsafe_script.txt"
            proc_bad = self._run_cli("emit-lceda-script", str(proj), "--out", str(bad_out))
            self.assertEqual(proc_bad.returncode, 3, proc_bad.stderr)
            self.assertFalse(bad_out.exists())

            # CLI writes cleanly to external --out and leaves source SHA-256 untouched
            safe_out = Path(td) / "advisory.txt"
            proc_ok = self._run_cli(
                "emit-lceda-script",
                str(proj),
                "--order",
                str(FIXTURES / "order_eco.json"),
                "--out",
                str(safe_out),
            )
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
            self.assertTrue(safe_out.exists())
            self.assertIn(ADVISORY_HEADER, safe_out.read_text(encoding="utf-8"))
            self.assertEqual(sha_before, compute_dir_sha256(proj))

            # CLI JSON mode matches direct function output
            proc_json = self._run_cli("emit-lceda-script", str(proj), "--order", str(FIXTURES / "order_eco.json"), "--format", "json")
            self.assertEqual(proc_json.returncode, 0, proc_json.stderr)
            self.assertEqual(json.loads(proc_json.stdout), emitted)
            self.assertEqual(sha_before, compute_dir_sha256(proj))


if __name__ == "__main__":
    unittest.main()
