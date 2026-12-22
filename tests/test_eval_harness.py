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


_DEFAULT_BOARD_SENTINEL = object()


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
    project_name: str = "demo_proj",
    selected_board: dict | None | object = _DEFAULT_BOARD_SENTINEL,
) -> dict:
    checks_map = dfm_checks or {f"DFM-0{i}": "PASS" for i in range(1, 6)}
    insp: dict = {"project_name": project_name}
    if selected_board is _DEFAULT_BOARD_SENTINEL:
        insp["selected_board"] = {
            "board_id": "b1",
            "board_title": "DemoBoard",
            "pcb_uuid": "uuid-DemoBoard",
            "pcb_title": "PCB1",
            "pcb_file": "pcb/PCB1.epcb2",
        }
    elif selected_board is not None:
        insp["selected_board"] = selected_board
    return {
        "tool": "jlc-fabgate",
        "version": "1.1.0",
        "exit_code": exit_code,
        "status": status,
        "readonly_sha256_verified": True,
        "inspection": insp,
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

            # CLI vs MCP exact 1-to-1 JSON parity: default revision mode blocks fixture6 vs fixture1 (F03)
            cli_nc = self._run_cli("diff", str(b_path), str(a_path), "--format", "json")
            self.assertEqual(cli_nc.returncode, 0, cli_nc.stderr)
            cli_nc_json = json.loads(cli_nc.stdout)
            self.assertFalse(cli_nc_json["comparable"])
            self.assertFalse(cli_nc_json["identity_match"])
            self.assertEqual(cli_nc_json["verdict"], "not_comparable")
            self.assertEqual(cli_nc_json["actions_delta"]["resolved"], [])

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
            self.assertEqual(cli_nc_json, json.loads(mcp_dict["result"]["content"][0]["text"]))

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
            self.assertEqual(cli_nc_json, json.loads(mcp_path["result"]["content"][0]["text"]))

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
            self.assertIn("not_comparable", mcp_md["result"]["content"][0]["text"])
            self.assertNotIn("improved_to_pass", mcp_md["result"]["content"][0]["text"])

            # Explicit cross_project mode: CLI --mode cross_project vs MCP comparison_mode="cross_project"
            cli_xp = self._run_cli("diff", str(b_path), str(a_path), "--mode", "cross_project", "--format", "json")
            self.assertEqual(cli_xp.returncode, 0, cli_xp.stderr)
            cli_xp_json = json.loads(cli_xp.stdout)
            self.assertTrue(cli_xp_json["comparable"])
            self.assertFalse(cli_xp_json["identity_match"])
            self.assertEqual(cli_xp_json["verdict"], "cross_project_comparison")
            self.assertEqual(cli_xp_json["actions_delta"]["resolved"], [])

            mcp_xp = handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "diff_gate_reports",
                        "arguments": {
                            "before_report": str(b_path),
                            "after_report": str(a_path),
                            "comparison_mode": "cross_project",
                            "format": "json",
                        },
                    },
                }
            )
            self.assertFalse(mcp_xp["result"]["isError"])
            self.assertEqual(mcp_xp["result"]["_meta"]["exit_code"], 0)
            self.assertEqual(cli_xp_json, json.loads(mcp_xp["result"]["content"][0]["text"]))

            # Same-project revision before/after: CLI vs MCP 1-to-1 parity returns improved_to_pass
            proj_rev = _make_minimal_eprj3(tmp / "rev_parity")
            pcb_rev = proj_rev / "pcb" / "PCB1.epcb2"
            orig_pcb = pcb_rev.read_text(encoding="utf-8")
            pcb_rev.write_text(
                orig_pcb
                + "\n"
                + _rec(
                    {"type": "VIA", "ticket": 900, "id": "via-edge"},
                    {"layerId": 1, "centerX": 5, "centerY": 500, "diameter": 24, "drill": 12, "net": "GND"},
                ),
                encoding="utf-8",
            )
            rev_before = audit_board(proj_rev, order_config={"full_reel_coupon_k": 0})
            pcb_rev.write_text(
                orig_pcb
                + "\n"
                + _rec(
                    {"type": "VIA", "ticket": 901, "id": "via-edge"},
                    {"layerId": 1, "centerX": 400, "centerY": 500, "diameter": 24, "drill": 12, "net": "GND"},
                ),
                encoding="utf-8",
            )
            rev_after = audit_board(proj_rev, order_config={"full_reel_coupon_k": 0})
            rb_path = tmp / "rev_before.json"
            ra_path = tmp / "rev_after.json"
            rb_path.write_text(json.dumps(rev_before, ensure_ascii=False), encoding="utf-8")
            ra_path.write_text(json.dumps(rev_after, ensure_ascii=False), encoding="utf-8")

            cli_rev = self._run_cli("diff", str(rb_path), str(ra_path), "--format", "json")
            self.assertEqual(cli_rev.returncode, 0, cli_rev.stderr)
            cli_rev_json = json.loads(cli_rev.stdout)
            self.assertTrue(cli_rev_json["comparable"])
            self.assertTrue(cli_rev_json["identity_match"])
            self.assertEqual(cli_rev_json["verdict"], "improved_to_pass")

            mcp_rev = handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {
                        "name": "diff_gate_reports",
                        "arguments": {"before_report": str(rb_path), "after_report": str(ra_path), "format": "json"},
                    },
                }
            )
            self.assertFalse(mcp_rev["result"]["isError"])
            self.assertEqual(cli_rev_json, json.loads(mcp_rev["result"]["content"][0]["text"]))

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

    # ------------------------------------------------------------------
    # 5. Batch B regressions: E01, E02, E03, E04, E05, E06, E07, P2-02
    # ------------------------------------------------------------------

    def test_e01_e02_e05_p2_02_diff_hardening_and_dfm05_deltas(self):
        # E01: invalid exit codes (9, bool, negative) and status/exit_code mismatch rejected.
        valid = _sample_report()
        invalid_reports = [
            _sample_report(exit_code=9, status="ok"),
            _sample_report(exit_code=1, status="ok"),
            _sample_report(exit_code=True, status="ok"),  # type: ignore[arg-type]
            _sample_report(exit_code=0, status="error"),
            _sample_report(exit_code=2, status="ok"),
            _sample_report(exit_code=3, status="needs_attention"),
            # E02: duplicate action_id within single report rejected.
            _sample_report(
                exit_code=2,
                status="needs_attention",
                actions=[_act("DUP-1", "P2_DFM_WARN"), _act("DUP-1", "P0_BLOCKER")],
            ),
            _sample_report(
                exit_code=2,
                status="needs_attention",
                actions=[_act("DUP-2", "P2_DFM_WARN"), _act(" DUP-2 ", "P2_DFM_WARN")],
            ),
        ]
        for bad in invalid_reports:
            with self.subTest(bad=bad["exit_code"], status=bad["status"]), self.assertRaises(ValueError):
                diff_gate_reports(valid, bad)
            with self.assertRaises(ValueError):
                diff_gate_reports(bad, valid)

        # E01: 2 -> 3 with error / readonly_violation and empty actions MUST be regressed (never "eliminated N P0").
        b_p0 = _sample_report(
            exit_code=2,
            status="needs_attention",
            actions=[_act("ACT-P0-1", "P0_BLOCKER")],
            dfm_status="FAIL",
            fail_count=1,
        )
        for fatal_status in ("error", "readonly_violation"):
            a_fatal = {
                "tool": "jlc-fabgate",
                "version": "1.1.0",
                "exit_code": 3,
                "status": fatal_status,
                "pcb_dfm": None,
                "bom_cost": None,
                "agent_actions": [],
            }
            d_fatal = diff_gate_reports(b_p0, a_fatal)
            self.assertEqual(d_fatal["verdict"], "regressed", fatal_status)
            self.assertFalse(d_fatal["comparable"])
            self.assertEqual(d_fatal["actions_delta"]["resolved_count"], 0)
            self.assertEqual(d_fatal["actions_delta"]["resolved"], [])
            self.assertIsNone(d_fatal["actions_delta"]["by_priority"]["P0_BLOCKER"]["delta"])
            self.assertNotIn("消除了", d_fatal["verdict_reason"])
            self.assertNotRegex(d_fatal["verdict_reason"], r"消除\s*\d+")
            self.assertIn("禁止将缺失动作视为已消除", d_fatal["verdict_reason"])
            self.assertNotIn("无回归", d_fatal["verdict_reason"])
            md_fatal = render_diff_markdown(d_fatal)
            self.assertIn("不可比", md_fatal)

        # Both exit 3 -> comparable=False, unchanged (not claiming identical metrics)
        a_err_b = {"tool": "jlc-fabgate", "exit_code": 3, "status": "error", "agent_actions": []}
        d_both_err = diff_gate_reports(a_err_b, copy.deepcopy(a_err_b))
        self.assertFalse(d_both_err["comparable"])
        self.assertEqual(d_both_err["verdict"], "unchanged")
        self.assertIn("不可比较", d_both_err["verdict_reason"])

        # E02: same action_id escalated from P2_DFM_WARN -> P0_BLOCKER (2 -> 2) MUST be regressed!
        b_esc = _sample_report(
            exit_code=2,
            status="needs_attention",
            actions=[_act("ACT-X", "P2_DFM_WARN", code="CROSS_NET_CLEARANCE_WARN")],
            dfm_status="WARN",
            warn_count=1,
            fail_count=0,
        )
        a_esc = _sample_report(
            exit_code=2,
            status="needs_attention",
            actions=[_act("ACT-X", "P0_BLOCKER", code="CROSS_NET_SHORT")],
            dfm_status="FAIL",
            warn_count=0,
            fail_count=0,  # deliberately keep fail_count same to isolate escalation rule
        )
        d_esc = diff_gate_reports(b_esc, a_esc)
        self.assertEqual(d_esc["verdict"], "regressed")
        self.assertEqual(d_esc["actions_delta"]["escalated_to_p0_count"], 1)
        self.assertEqual(d_esc["actions_delta"]["escalated_actions"][0]["action_id"], "ACT-X")
        self.assertEqual(d_esc["actions_delta"]["escalated_actions"][0]["before_priority"], "P2_DFM_WARN")
        self.assertEqual(d_esc["actions_delta"]["escalated_actions"][0]["after_priority"], "P0_BLOCKER")
        self.assertTrue(d_esc["actions_delta"]["escalated_actions"][0]["rule_code_changed"])
        self.assertEqual(len(d_esc["actions_delta"]["rule_changed_actions"]), 1)

        # E05: WARN 1->3 and min_edge 0.5->0.1 mm must appear in quality_regressions and never say "无回归".
        b_q = _sample_report(exit_code=2, status="needs_attention", actions=[_act("ACT-W1", "P2_DFM_WARN")], warn_count=1, min_edge_mm=0.5)
        a_q = _sample_report(exit_code=2, status="needs_attention", actions=[], warn_count=3, min_edge_mm=0.1)
        d_q = diff_gate_reports(b_q, a_q)
        self.assertEqual(d_q["verdict"], "improved_still_blocked")
        self.assertNotIn("无回归", d_q["verdict_reason"])
        self.assertTrue(any("warn_count" in msg for msg in d_q["quality_regressions"]))
        self.assertTrue(any("最小板边铜距" in msg for msg in d_q["quality_regressions"]))

        b_warn_only = _sample_report(exit_code=2, status="needs_attention", warn_count=1)
        a_warn_only = _sample_report(exit_code=2, status="needs_attention", warn_count=3)
        d_wo = diff_gate_reports(b_warn_only, a_warn_only)
        self.assertEqual(d_wo["verdict"], "unchanged")
        self.assertTrue(d_wo["quality_regressions"])
        self.assertNotIn("无回归", d_wo["verdict_reason"])

        # P2-02: DFM-05 numeric deltas (pre-/post-aggregation) + short increase forces regressed.
        b_d5 = _sample_report(exit_code=2, status="needs_attention", dfm_status="WARN", fail_count=0, warn_count=1)
        b_d5["pcb_dfm"]["summary"].update(
            {
                "cross_net_short_count": 0,
                "cross_net_clearance_fail_count": 0,
                "cross_net_clearance_warn_count": 10,
                "raw_warn_pair_count": 1017,
                "grouped_warn_count": 10,
                "raw_fail_pair_count": 0,
                "min_cross_net_clearance_mm": 0.10151,
            }
        )
        a_d5 = copy.deepcopy(b_d5)
        a_d5["pcb_dfm"]["summary"].update(
            {
                "cross_net_short_count": 1,
                "cross_net_clearance_fail_count": 2,
                "cross_net_clearance_warn_count": 4,
                "raw_warn_pair_count": 500,
                "grouped_warn_count": 4,
                "raw_fail_pair_count": 3,
                "min_cross_net_clearance_mm": 0.0,
            }
        )
        d_d5 = diff_gate_reports(b_d5, a_d5)
        self.assertEqual(d_d5["verdict"], "regressed")
        dd = d_d5["dfm_delta"]
        self.assertEqual(dd["cross_net_short_count"], {"before": 0, "after": 1, "delta": 1})
        self.assertEqual(dd["cross_net_clearance_fail_count"], {"before": 0, "after": 2, "delta": 2})
        self.assertEqual(dd["cross_net_clearance_warn_count"], {"before": 10, "after": 4, "delta": -6})
        self.assertEqual(dd["cross_net_raw_warn_pair_count"], {"before": 1017, "after": 500, "delta": -517})
        self.assertEqual(dd["cross_net_grouped_warn_count"], {"before": 10, "after": 4, "delta": -6})
        self.assertEqual(dd["cross_net_raw_fail_pair_count"], {"before": 0, "after": 3, "delta": 3})
        self.assertAlmostEqual(dd["min_cross_net_clearance_mm"]["delta_mm"], -0.10151, places=5)
        md_d5 = render_diff_markdown(d_d5)
        self.assertIn("DFM-05 跨网指标", md_d5)

    def test_e03_resistor_parser_0r0_milliohm_and_audit_isolation(self):
        from unittest.mock import patch

        from jlc_fabgate.eval_harness import _parse_resistor_ohms_text

        self.assertEqual(_parse_resistor_ohms_text("0R"), 0.0)
        self.assertEqual(_parse_resistor_ohms_text("0R0"), 0.0)
        self.assertEqual(_parse_resistor_ohms_text("0Ω"), 0.0)
        self.assertEqual(_parse_resistor_ohms_text("0ohm"), 0.0)
        self.assertEqual(_parse_resistor_ohms_text("0.0R"), 0.0)
        self.assertAlmostEqual(_parse_resistor_ohms_text("10mΩ"), 0.01)
        self.assertAlmostEqual(_parse_resistor_ohms_text("10mOHM"), 0.01)
        self.assertAlmostEqual(_parse_resistor_ohms_text("10mR"), 0.01)
        self.assertAlmostEqual(_parse_resistor_ohms_text("10MΩ"), 10_000_000.0)
        self.assertAlmostEqual(_parse_resistor_ohms_text("10MOHM"), 10_000_000.0)
        self.assertAlmostEqual(_parse_resistor_ohms_text("4K7"), 4700.0)
        self.assertAlmostEqual(_parse_resistor_ohms_text("4R7"), 4.7)
        self.assertIsNone(_parse_resistor_ohms_text("10kΩ ±1%"))

        # EM-01 & EM-02 with 0R0 direct short -> explicit fail (no ZeroDivisionError)
        comps = [
            {"designator": "J1", "device_name": "TYPE-C-16P", "fitted": True, "pins": [{"pin_name": "CC1", "net": "CC1"}, {"pin_name": "CC2", "net": "CC2"}]},
            {"designator": "R1", "value": "0R0", "fitted": True, "pins": [{"pin_name": "1", "net": "CC1"}, {"pin_name": "2", "net": "GND"}]},
            {"designator": "R2", "value": "5.1k", "fitted": True, "pins": [{"pin_name": "1", "net": "CC2"}, {"pin_name": "2", "net": "GND"}]},
            {"designator": "R3", "value": "0R0", "fitted": True, "pins": [{"pin_name": "1", "net": "SDA"}, {"pin_name": "2", "net": "3V3"}]},
            {"designator": "R4", "value": "4.7k", "fitted": True, "pins": [{"pin_name": "1", "net": "SCL"}, {"pin_name": "2", "net": "3V3"}]},
        ]
        nl = {
            "CC1": [{"designator": "J1", "pin_name": "CC1"}, {"designator": "R1", "pin_name": "1"}],
            "CC2": [{"designator": "J1", "pin_name": "CC2"}, {"designator": "R2", "pin_name": "1"}],
            "SDA": [{"designator": "R3", "pin_name": "1"}],
            "SCL": [{"designator": "R4", "pin_name": "1"}],
            "GND": [{"designator": "R1", "pin_name": "2"}, {"designator": "R2", "pin_name": "2"}],
            "3V3": [{"designator": "R3", "pin_name": "2"}, {"designator": "R4", "pin_name": "2"}],
        }
        em = evaluate_electrical_margins({"components": comps, "netlist": nl}, catalog=None)
        self.assertEqual(em["checks"][0]["status"], "fail")
        self.assertEqual(em["checks"][1]["status"], "fail")
        self.assertEqual(em["checks"][1]["details"]["pairs"][0]["lines"]["SDA"]["effective_ohms"], 0.0)

        # audit.py isolates unexpected exceptions from evaluate_electrical_margins without breaking SHA verification.
        f1 = FIXTURES / "fixture1_small_2layer"
        with patch("jlc_fabgate.audit.evaluate_electrical_margins", side_effect=RuntimeError("boom")):
            res_iso = audit_board(f1, order_config={"full_reel_coupon_k": 0})
        self.assertEqual(res_iso["exit_code"], 0)
        self.assertIs(res_iso["readonly_sha256_verified"], True)
        self.assertEqual(res_iso["electrical_margins"]["status"], "error")
        self.assertIn("RuntimeError: boom", res_iso["electrical_margins"]["error"])
        md_iso = render_audit_markdown(res_iso)
        self.assertIn("已隔离", md_iso)

        # Real board in-memory 0R0 test (prompt-badge-4layer if available)
        badge_dir = (
            Path.home()
            / ".gemini"
            / "antigravity"
            / "brain"
            / "d44529bc-8b28-4016-848c-cf25dccb9372"
            / "scratch"
            / "refs"
            / "badge-4layer"
            / "board"
            / "rev3-4layer"
        )
        if badge_dir.exists():
            from jlc_fabgate.parser import inspect_eprj3 as _real_inspect

            def _patched_inspect(path, board_id=None):
                insp = _real_inspect(path, board_id=board_id)
                for c in insp.get("components") or []:
                    if c.get("designator") in ("R1", "R2"):
                        c["lcsc"] = None
                        c["value"] = "0R0"
                return insp

            with patch("jlc_fabgate.audit.inspect_eprj3", side_effect=_patched_inspect):
                res_b = audit_board(badge_dir, order_config={"full_reel_coupon_k": 0})
            self.assertIs(res_b["readonly_sha256_verified"], True)
            self.assertIn(res_b["exit_code"], (0, 2))
            self.assertNotEqual(res_b["electrical_margins"].get("status"), "error")

    def test_e04_e07_parallel_unknown_cap_both_ends_mcu_identity_and_cc_wording(self):
        cat = _FakeCatalog(
            {
                "R5K1": {"category": "resistor", "value_ohms": 5100.0},
                "R4K7": {"category": "resistor", "value_ohms": 4700.0},
                "R10K": {"category": "resistor", "value_ohms": 10000.0},
                "R100K": {"category": "resistor", "value_ohms": 100000.0},
                "C6V3": {"category": "capacitor", "voltage_v": 6.3},
            }
        )
        # EM-01: CC1 = 5.1k || unknown, CC2 = 5.1k -> skipped_missing_input (NOT pass!)
        comps_cc_unk = [
            {"designator": "J1", "device_name": "TYPE-C", "fitted": True, "pins": [{"pin_name": "CC1", "net": "CC1"}, {"pin_name": "CC2", "net": "CC2"}]},
            {"designator": "R1", "lcsc": "R5K1", "fitted": True, "pins": [{"pin_name": "1", "net": "CC1"}, {"pin_name": "2", "net": "GND"}]},
            {"designator": "R2", "value": "", "fitted": True, "pins": [{"pin_name": "1", "net": "CC1"}, {"pin_name": "2", "net": "GND"}]},
            {"designator": "R3", "lcsc": "R5K1", "fitted": True, "pins": [{"pin_name": "1", "net": "CC2"}, {"pin_name": "2", "net": "GND"}]},
        ]
        nl_cc = {
            "CC1": [{"designator": "J1", "pin_name": "CC1"}, {"designator": "R1", "pin_name": "1"}, {"designator": "R2", "pin_name": "1"}],
            "CC2": [{"designator": "J1", "pin_name": "CC2"}, {"designator": "R3", "pin_name": "1"}],
            "GND": [{"designator": "R1", "pin_name": "2"}, {"designator": "R2", "pin_name": "2"}, {"designator": "R3", "pin_name": "2"}],
        }
        r_cc_skip = evaluate_electrical_margins({"components": comps_cc_unk, "netlist": nl_cc}, catalog=cat)
        self.assertEqual(r_cc_skip["checks"][0]["status"], "skipped_missing_input")

        # Keep independent violation on CC2 (10k -> warn, plus unified ±5% vs ±10% wording!)
        comps_cc_warn = copy.deepcopy(comps_cc_unk)
        comps_cc_warn[3]["lcsc"] = "R10K"
        r_cc_warn = evaluate_electrical_margins({"components": comps_cc_warn, "netlist": nl_cc}, catalog=cat)
        self.assertEqual(r_cc_warn["checks"][0]["status"], "warn")
        cc_msg = " ".join(r_cc_warn["checks"][0]["details"]["connectors"][0]["issues"])
        self.assertIn("±5%", cc_msg)
        self.assertIn("±10%", cc_msg)

        # EM-02: SDA = 4.7k || unknown, SCL = 4.7k -> skipped_missing_input; SCL = 100k -> warn preserved.
        comps_i2c_unk = [
            {"designator": "R1", "lcsc": "R4K7", "fitted": True, "pins": [{"pin_name": "1", "net": "SDA"}, {"pin_name": "2", "net": "3V3"}]},
            {"designator": "R2", "value": "", "fitted": True, "pins": [{"pin_name": "1", "net": "SDA"}, {"pin_name": "2", "net": "3V3"}]},
            {"designator": "R3", "lcsc": "R4K7", "fitted": True, "pins": [{"pin_name": "1", "net": "SCL"}, {"pin_name": "2", "net": "3V3"}]},
        ]
        nl_i2c = {
            "SDA": [{"designator": "R1", "pin_name": "1"}, {"designator": "R2", "pin_name": "1"}],
            "SCL": [{"designator": "R3", "pin_name": "1"}],
            "3V3": [{"designator": "R1", "pin_name": "2"}, {"designator": "R2", "pin_name": "2"}, {"designator": "R3", "pin_name": "2"}],
        }
        self.assertEqual(
            evaluate_electrical_margins({"components": comps_i2c_unk, "netlist": nl_i2c}, catalog=cat)["checks"][1]["status"],
            "skipped_missing_input",
        )
        comps_i2c_warn = copy.deepcopy(comps_i2c_unk)
        comps_i2c_warn[2]["lcsc"] = "R100K"
        self.assertEqual(
            evaluate_electrical_margins({"components": comps_i2c_warn, "netlist": nl_i2c}, catalog=cat)["checks"][1]["status"],
            "warn",
        )

        # EM-05: 6.3V cap on 5V / SIG_X MUST NOT assume 0V -> skipped_missing_voltage_count=1!
        comps_cap = [
            {"designator": "C1", "lcsc": "C6V3", "fitted": True, "pins": [{"pin_name": "1", "net": "5V"}, {"pin_name": "2", "net": "SIG_X"}]},
        ]
        em05 = evaluate_electrical_margins({"components": comps_cap, "netlist": {}}, catalog=cat)["checks"][4]
        self.assertEqual(em05["status"], "skipped_missing_input")
        self.assertEqual(em05["details"]["evaluated_count"], 0)
        self.assertEqual(em05["details"]["skipped_missing_voltage_count"], 1)
        self.assertEqual(len(em05["details"]["skipped_items"]), 1)

        # E07: Power ICs (ME6211 / AMS1117 / TPS54302) with EN tied to GND/3V3 MUST NOT trigger EM-03 MCU warning!
        comps_pwr = [
            {"designator": "U1", "device_name": "ME6211C33M5G-N", "fitted": True, "pins": [{"pin_name": "EN", "net": "GND"}]},
            {"designator": "U2", "device_name": "AMS1117-3.3", "fitted": True, "pins": [{"pin_name": "EN", "net": "3V3"}]},
            {"designator": "U3", "device_name": "TPS54302", "fitted": True, "pins": [{"pin_name": "EN", "net": "GND"}]},
        ]
        nl_pwr = {
            "GND": [{"designator": "U1", "pin_name": "EN"}, {"designator": "U3", "pin_name": "EN"}],
            "3V3": [{"designator": "U2", "pin_name": "EN"}],
            "EN": [{"designator": "U1", "pin_name": "EN"}],
        }
        em03_pwr = evaluate_electrical_margins({"components": comps_pwr, "netlist": nl_pwr}, catalog=None)["checks"][2]
        self.assertEqual(em03_pwr["status"], "skipped_missing_input")
        self.assertEqual(em03_pwr["details"]["items"], [])

    def test_e06_zero_filesystem_scan_after_sha_after(self):
        from unittest.mock import patch

        from jlc_fabgate import audit as audit_mod

        call_order: list[str] = []
        orig_compute = audit_mod.compute_eval_metrics
        orig_check_after = audit_mod._check_readonly_after
        orig_finalize = audit_mod.finalize_eval_metrics

        def _wrap_compute(*a, **kw):
            call_order.append("compute_eval_metrics")
            return orig_compute(*a, **kw)

        def _wrap_after(*a, **kw):
            call_order.append("check_readonly_after")
            return orig_check_after(*a, **kw)

        def _wrap_finalize(*a, **kw):
            call_order.append("finalize_eval_metrics")
            return orig_finalize(*a, **kw)

        with (
            patch.object(audit_mod, "compute_eval_metrics", side_effect=_wrap_compute),
            patch.object(audit_mod, "_check_readonly_after", side_effect=_wrap_after),
            patch.object(audit_mod, "finalize_eval_metrics", side_effect=_wrap_finalize),
        ):
            res = audit_board(FIXTURES / "fixture1_small_2layer", order_config={"full_reel_coupon_k": 0})
        self.assertEqual(call_order, ["compute_eval_metrics", "check_readonly_after", "finalize_eval_metrics"])
        self.assertIs(res["readonly_sha256_verified"], True)
        self.assertGreater(res["eval_metrics"]["selected_board_bytes"], 0)
        self.assertGreater(res["eval_metrics"]["audit_json_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
