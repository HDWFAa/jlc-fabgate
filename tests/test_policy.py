"""Regression tests for Milestone 1 / T1.1 (F02): unified release policy (`policy.py`).

Covers:
1. Exact Codex F02 reproduction: 9.99 x 50 mm (unmanufacturable -> exit_code 2 + P0_BLOCKER)
   vs 10.00 x 50 mm (eligible -> exit_code 0) across Core, CLI, and MCP.
2. Strict separation of the 3+1 process states:
   - Coupon ineligible only (HASL / 100.01 mm) -> advisory, exit_code 0
   - Economic SMT ineligible only (75 x 75 mm double-sided) -> advisory, exit_code 0
   - Physically unmanufacturable (9.99 x 50 mm) -> blocker, exit_code 2
   - Missing/unknown params (thickness_mm=None / surface_finish="OSPP") -> review, exit_code 2
3. All 6 policy decision functions, immutability, minimal-dict tolerance, and deduplication.
4. Full cross-entrypoint parity (Core vs CLI vs MCP) for inspect, fab-gates, dfm,
   guardrails, bom-cost, and audit, plus MCP `isError` contract & `eval_harness.diff_gate_reports`.
5. Read-only SHA-256 integrity verification on every test fixture.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures"
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from generate_fixtures import (
    _comp,
    _device,
    _fp_two_pad_smd,
    _rec,
    _track,
    _write_project,
)
from jlc_fabgate import EXIT_ERROR, EXIT_OK, EXIT_UNKNOWN
from jlc_fabgate.audit import audit_board, render_audit_markdown
from jlc_fabgate.catalog import OfflineCatalog
from jlc_fabgate.cost import analyze_bom_cost, load_rates
from jlc_fabgate.dfm import check_pcb_dfm
from jlc_fabgate.eval_harness import diff_gate_reports
from jlc_fabgate.guardrails import check_safety_guardrails
from jlc_fabgate.mcp_server import handle_jsonrpc_message
from jlc_fabgate.parser import compute_dir_sha256, inspect_eprj3
from jlc_fabgate.policy import (
    GateDecision,
    GateReason,
    decide_audit,
    decide_bom_cost,
    decide_dfm,
    decide_fab_gates,
    decide_guardrails,
    decide_inspection,
)
from jlc_fabgate.rules import check_fab_gates


def _make_clean_board(
    folder: Path,
    name: str,
    width_mm: float,
    height_mm: float,
    *,
    double_sided: bool = False,
    unrouted_net: bool = False,
    canvas_unit: str = "mil",
    omit_thickness: bool = False,
) -> Path:
    """Create a synthetic 2-layer .eprj3 board using scripts/generate_fixtures.py helpers.

    All components are centered safely inside the board outline so DFM-01..DFM-05 PASS
    (unless `unrouted_net=True`). Uses known Basic part C25744 (0402WGF1002TCE) so BOM cost
    and guardrails stay fully deterministic with zero unknown/needs_review items.
    """
    w_mil = round(width_mm / 0.0254, 4)
    h_mil = round(height_mm / 0.0254, 4)
    cx = round(w_mil / 2.0, 4)
    cy_top = round(h_mil * 0.4, 4)
    cy_bot = round(h_mil * 0.6, 4)

    header = [
        _rec({"type": "DOCHEAD", "ticket": 100}, {"docType": "PCB", "uuid": "uuid-PCB1", "client": "fg"}),
        _rec({"type": "CANVAS", "ticket": 1, "id": "CANVAS"}, {"originX": 0, "originY": 0, "unit": canvas_unit}),
        _rec({"type": "LAYER", "ticket": 1, "id": '["LAYER",1]'}, {"layerType": "TOP", "layerName": "Top Layer", "use": True}),
        _rec({"type": "LAYER", "ticket": 1, "id": '["LAYER",2]'}, {"layerType": "BOTTOM", "layerName": "Bottom Layer", "use": True}),
        _rec({"type": "LAYER", "ticket": 1, "id": '["LAYER",11]'}, {"layerType": "OUTLINE", "layerName": "Board Outline", "use": True}),
    ]
    if not omit_thickness:
        header.extend(
            [
                _rec({"type": "LAYER_PHYS", "ticket": 1, "id": '["LAYER_PHYS",1]'}, {"material": "COPPER", "thickness": 1.379}),
                _rec({"type": "LAYER_PHYS", "ticket": 1, "id": '["LAYER_PHYS",361]'}, {"material": "FR4", "thickness": 59.449}),
                _rec({"type": "LAYER_PHYS", "ticket": 1, "id": '["LAYER_PHYS",2]'}, {"material": "COPPER", "thickness": 1.378}),
                _rec({"type": "LAYER_PHYS", "ticket": 1, "id": '["LAYER_PHYS",5]'}, {"material": "", "thickness": 0.394}),
                _rec({"type": "LAYER_PHYS", "ticket": 1, "id": '["LAYER_PHYS",6]'}, {"material": "", "thickness": 0.394}),
            ]
        )
    header.append(
        _rec({"type": "POLY", "ticket": 1, "id": "outline"}, {"layerId": 11, "width": 10, "path": ["R", 0, h_mil, w_mil, h_mil, 0, 0]}),
    )

    lines = (
        _fp_two_pad_smd("fp-0402", "R0402")
        + _device("dev-r10k-bas", "0402WGF1002TCE", "C25744", "0402")
        + header
        + _comp("c1", "R1", "dev-r10k-bas", "fp-0402", 1, {"1": "SIG1", "2": "GND"}, x=cx, y=cy_top)
        + _comp("c2", "R2", "dev-r10k-bas", "fp-0402", 1, {"1": "SIG1", "2": "GND"}, x=cx, y=round(cy_top + 120.0, 4))
    )
    if not unrouted_net:
        # Clean vertical tracks connecting R1.1 <-> R2.1 (SIG1) and R1.2 <-> R2.2 (GND)
        lines.extend(
            [
                _track("t_sig1", 1, cx - 20.0, cy_top, cx - 20.0, cy_top + 120.0, 10, "SIG1"),
                _track("t_gnd1", 1, cx + 20.0, cy_top, cx + 20.0, cy_top + 120.0, 10, "GND"),
            ]
        )
    if double_sided:
        lines.extend(
            _comp("c3", "R3", "dev-r10k-bas", "fp-0402", 2, {"1": "SIG2", "2": "SIG3"}, x=cx, y=cy_bot)
            + _comp("c4", "R4", "dev-r10k-bas", "fp-0402", 2, {"1": "SIG2", "2": "SIG3"}, x=cx, y=round(cy_bot + 120.0, 4))
            + [
                _track("t_sig2", 2, cx - 20.0, cy_bot, cx - 20.0, cy_bot + 120.0, 10, "SIG2"),
                _track("t_sig3", 2, cx + 20.0, cy_bot, cx + 20.0, cy_bot + 120.0, 10, "SIG3"),
            ]
        )
    else:
        # Ensure Layer 2 has copper so declared=2, effective=2 (no EMPTY_INNER_COPPER_LAYER warning)
        lines.append(_track("t_bot_gnd", 2, max(80.0, cx - 60.0), cy_bot, min(w_mil - 80.0, cx + 60.0), cy_bot, 12, "GND"))

    _write_project(folder, name, {"PCB1": lines}, {"b1": "PolicyBoard"})
    return folder


class PolicyUnitTest(unittest.TestCase):
    def test_gate_reason_and_decision_immutability_and_serialization(self):
        reason = GateReason(
            code="FAB_MANUFACTURABILITY_INELIGIBLE",
            pillar="fab_gates",
            severity="blocker",
            message="单片边长 < 10 mm",
        )
        with self.assertRaises(AttributeError):
            reason.severity = "advisory"  # type: ignore[misc]
        with self.assertRaises(ValueError):
            GateReason(code="BAD", pillar="fab_gates", severity="warn", message="invalid")

        dec = GateDecision(
            exit_code=EXIT_UNKNOWN,
            status="needs_attention",
            blocking_reasons=(reason,),
            review_reasons=(),
            advisory_reasons=(),
        )
        with self.assertRaises(AttributeError):
            dec.exit_code = 0  # type: ignore[misc]
        d = dec.to_dict()
        self.assertEqual(d["exit_code"], 2)
        self.assertEqual(d["status"], "needs_attention")
        self.assertEqual(
            d["blocking_reasons"],
            [
                {
                    "code": "FAB_MANUFACTURABILITY_INELIGIBLE",
                    "pillar": "fab_gates",
                    "severity": "blocker",
                    "message": "单片边长 < 10 mm",
                }
            ],
        )
        self.assertEqual(d["review_reasons"], [])
        self.assertEqual(d["advisory_reasons"], [])

    def test_decide_inspection_tolerates_minimal_dicts(self):
        self.assertEqual(decide_inspection(None).exit_code, EXIT_OK)
        self.assertEqual(decide_inspection({}).exit_code, EXIT_OK)
        self.assertEqual(decide_inspection({"status": "ok"}).exit_code, EXIT_OK)
        self.assertEqual(decide_inspection({"status": "error", "error": "boom"}).exit_code, EXIT_ERROR)

        sel = decide_inspection({"status": "needs_board_selection"})
        self.assertEqual(sel.exit_code, EXIT_UNKNOWN)
        self.assertEqual(sel.status, "needs_board_selection")

        bad_unit = decide_inspection({"canvas": {"unit_valid": False, "unit": "MIL"}})
        self.assertEqual(bad_unit.exit_code, EXIT_UNKNOWN)
        self.assertEqual(bad_unit.status, "needs_attention")
        self.assertEqual(bad_unit.review_reasons[0].code, "INVALID_CANVAS_UNIT")

        warn = decide_inspection({"status": "warning", "warnings": ["w1"]})
        self.assertEqual(warn.exit_code, EXIT_UNKNOWN)
        self.assertEqual(warn.review_reasons[0].code, "INSPECTION_WARNING")

    def test_decide_sub_engines_and_audit_deduplication(self):
        self.assertEqual(decide_dfm({}, {"status": "PASS"}).exit_code, EXIT_OK)
        warn_dfm = decide_dfm({}, {"status": "WARN", "checks": [{"rule_id": "DFM-01", "status": "WARN"}]})
        self.assertEqual(warn_dfm.exit_code, EXIT_OK)
        self.assertEqual(warn_dfm.advisory_reasons[0].code, "PCB_DFM_WARN")

        fail_dfm = decide_dfm({}, {"status": "FAIL", "checks": [{"rule_id": "DFM-04", "status": "FAIL"}]})
        self.assertEqual(fail_dfm.exit_code, EXIT_UNKNOWN)
        self.assertEqual(fail_dfm.blocking_reasons[0].code, "PCB_DFM_FAIL")

        self.assertEqual(decide_guardrails({"summary": {"needs_review_count": 0}}).exit_code, EXIT_OK)
        self.assertEqual(decide_guardrails({"summary": {"needs_review_count": 2}}).exit_code, EXIT_UNKNOWN)

        self.assertEqual(decide_bom_cost({"status": "ok"}).exit_code, EXIT_OK)
        self.assertEqual(decide_bom_cost({"status": "unknown", "unknown_reasons": ["u1"]}).exit_code, EXIT_UNKNOWN)

        # Deduplication & advisory-only electrical_margins (not even passed to decide_audit)
        warn_insp = {"status": "warning", "warnings": ["dup"]}
        fg = {
            "fab_manufacturability": {"manufacturable": "eligible", "recommended_smt_tier": "economic", "notes": []},
            "free_pcb_coupon_2026": {"status": "eligible", "review_count": 0, "findings": []},
            "economic_smt_2026": {"status": "eligible", "review_count": 0, "findings": []},
        }
        agg = decide_audit(warn_insp, fg, {"status": "PASS"}, {"summary": {"needs_review_count": 0}}, {"status": "ok"})
        self.assertEqual(agg.exit_code, EXIT_UNKNOWN)
        self.assertEqual(len(agg.review_reasons), 1)
        self.assertEqual(agg.review_reasons[0].code, "INSPECTION_WARNING")

    def test_coupon_ineligible_plus_review_still_exits_2(self):
        fg = {
            "fab_manufacturability": {"manufacturable": "eligible", "recommended_smt_tier": "economic", "notes": []},
            "free_pcb_coupon_2026": {
                "status": "ineligible",
                "review_count": 1,
                "findings": [
                    {"code": "HASL_FREE_COUPON_CANCELLED", "severity": "error"},
                    {"code": "EMPTY_INNER_COPPER_LAYER", "severity": "warning"},
                ],
            },
            "economic_smt_2026": {"status": "eligible", "review_count": 0, "findings": []},
        }
        dec = decide_fab_gates({}, fg)
        self.assertEqual(dec.exit_code, EXIT_UNKNOWN)
        self.assertEqual({r.code for r in dec.review_reasons}, {"FREE_PCB_COUPON_NEEDS_REVIEW"})
        self.assertEqual({r.code for r in dec.advisory_reasons}, {"FREE_PCB_COUPON_INELIGIBLE"})
        self.assertEqual(dec.blocking_reasons, ())


class PolicyCrossEntryTest(unittest.TestCase):
    def _run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "jlc_fabgate.cli", *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        )

    def _call_mcp(self, name: str, arguments: dict) -> tuple[dict, bool, int]:
        resp = handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
        assert resp is not None
        result = resp["result"]
        payload = json.loads(result["content"][0]["text"])
        return payload, bool(result["isError"]), int(result["_meta"]["exit_code"])

    def _load_order_eco(self) -> dict:
        return json.loads((FIXTURES / "order_eco.json").read_text(encoding="utf-8"))

    def _write_order(self, td: Path, filename: str, order: dict) -> Path:
        p = td / filename
        p.write_text(json.dumps(order, ensure_ascii=False), encoding="utf-8")
        return p

    def test_f02_9_99mm_vs_10_00mm_all_entrypoints_and_diff(self):
        order = self._load_order_eco()
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            order_path = self._write_order(td_path, "order_eco.json", order)
            p_999 = _make_clean_board(td_path / "b_999", "small_board_f02", 9.99, 50.0)
            p_100 = _make_clean_board(td_path / "b_100", "small_board_f02", 10.00, 50.0)

            h_999 = compute_dir_sha256(p_999)
            h_100 = compute_dir_sha256(p_100)

            # --- 9.99 mm: MUST block across Core, CLI, MCP ---
            insp_999 = inspect_eprj3(p_999)
            fg_999 = check_fab_gates(insp_999, order_config=order)
            self.assertEqual(fg_999["fab_manufacturability"]["manufacturable"], "ineligible")
            self.assertEqual(fg_999["fab_manufacturability"]["recommended_smt_tier"], "needs_panelization")
            self.assertEqual(fg_999["gate_decision"]["exit_code"], EXIT_UNKNOWN)
            self.assertEqual(fg_999["gate_decision"]["status"], "needs_attention")
            self.assertTrue(
                any(r["code"] == "FAB_MANUFACTURABILITY_INELIGIBLE" for r in fg_999["gate_decision"]["blocking_reasons"])
            )
            self.assertFalse(
                any(r["code"] == "ECONOMIC_SMT_INELIGIBLE_USE_STANDARD" for r in fg_999["gate_decision"]["advisory_reasons"])
            )

            aud_999 = audit_board(p_999, order_config=order)
            self.assertEqual(aud_999["pcb_dfm"]["status"], "PASS", f"Expected 5/5 DFM PASS, got: {aud_999['pcb_dfm']}")
            self.assertEqual(aud_999["exit_code"], EXIT_UNKNOWN)
            self.assertEqual(aud_999["status"], "needs_attention")
            self.assertEqual(aud_999["gate_decision"]["exit_code"], EXIT_UNKNOWN)
            self.assertTrue(
                any(r["code"] == "FAB_MANUFACTURABILITY_INELIGIBLE" for r in aud_999["gate_decision"]["blocking_reasons"])
            )
            p0_manuf = [
                a
                for a in aud_999["agent_actions"]
                if a["rule_code"] == "FAB_MANUFACTURABILITY_INELIGIBLE" and a["priority"] == "P0_BLOCKER"
            ]
            self.assertEqual(len(p0_manuf), 1)
            self.assertEqual(p0_manuf[0]["action_type"], "add_panelization_or_rails")
            self.assertEqual(p0_manuf[0]["pillar"], "fab_gates")
            self.assertEqual(p0_manuf[0]["target_scope"], "board")
            self.assertIn("拼板", p0_manuf[0]["summary"])
            self.assertIn("工艺边", p0_manuf[0]["summary"])
            self.assertIn("needs_panelization", p0_manuf[0]["summary"].replace("\\", ""))
            self.assertIn(
                "needs_panelization",
                aud_999["gate_decision"]["blocking_reasons"][0]["message"],
            )

            md_999 = render_audit_markdown(aud_999)
            self.assertIn("FAB_MANUFACTURABILITY_INELIGIBLE", md_999)
            self.assertIn("P0_BLOCKER", md_999)
            self.assertIn("拼板", md_999)

            cli_fg_999 = self._run_cli("fab-gates", str(p_999), "--order", str(order_path), "--format", "json")
            self.assertEqual(cli_fg_999.returncode, EXIT_UNKNOWN, cli_fg_999.stderr)
            self.assertEqual(json.loads(cli_fg_999.stdout)["gate_decision"], fg_999["gate_decision"])

            cli_aud_999 = self._run_cli("audit", str(p_999), "--order", str(order_path), "--format", "json")
            self.assertEqual(cli_aud_999.returncode, EXIT_UNKNOWN, cli_aud_999.stderr)
            self.assertEqual(json.loads(cli_aud_999.stdout)["gate_decision"], aud_999["gate_decision"])

            mcp_fg_999, mcp_fg_err, mcp_fg_code = self._call_mcp(
                "check_fab_gates", {"project_path": str(p_999), "order_config": order}
            )
            self.assertFalse(mcp_fg_err)
            self.assertEqual(mcp_fg_code, EXIT_UNKNOWN)
            self.assertEqual(mcp_fg_999["gate_decision"], fg_999["gate_decision"])

            mcp_aud_999, mcp_aud_err, mcp_aud_code = self._call_mcp(
                "audit_board", {"project_path": str(p_999), "order_config": order, "format": "json"}
            )
            self.assertFalse(mcp_aud_err)
            self.assertEqual(mcp_aud_code, EXIT_UNKNOWN)
            self.assertEqual(mcp_aud_999["gate_decision"], aud_999["gate_decision"])

            # --- 10.00 mm: MUST pass across Core, CLI, MCP ---
            insp_100 = inspect_eprj3(p_100)
            fg_100 = check_fab_gates(insp_100, order_config=order)
            self.assertEqual(fg_100["fab_manufacturability"]["manufacturable"], "eligible")
            self.assertEqual(fg_100["gate_decision"]["exit_code"], EXIT_OK)
            self.assertEqual(fg_100["gate_decision"]["status"], "ok")
            self.assertEqual(fg_100["gate_decision"]["blocking_reasons"], [])
            self.assertEqual(fg_100["gate_decision"]["review_reasons"], [])

            aud_100 = audit_board(p_100, order_config=order)
            self.assertEqual(aud_100["pcb_dfm"]["status"], "PASS", f"Expected 5/5 DFM PASS, got: {aud_100['pcb_dfm']}")
            self.assertEqual(aud_100["exit_code"], EXIT_OK)
            self.assertEqual(aud_100["status"], "ok")
            self.assertEqual(aud_100["gate_decision"]["exit_code"], EXIT_OK)

            cli_fg_100 = self._run_cli("fab-gates", str(p_100), "--order", str(order_path), "--format", "json")
            self.assertEqual(cli_fg_100.returncode, EXIT_OK, cli_fg_100.stderr)
            cli_aud_100 = self._run_cli("audit", str(p_100), "--order", str(order_path), "--format", "json")
            self.assertEqual(cli_aud_100.returncode, EXIT_OK, cli_aud_100.stderr)

            _, mcp_fg_100_err, mcp_fg_100_code = self._call_mcp(
                "check_fab_gates", {"project_path": str(p_100), "order_config": order}
            )
            self.assertFalse(mcp_fg_100_err)
            self.assertEqual(mcp_fg_100_code, EXIT_OK)
            _, mcp_aud_100_err, mcp_aud_100_code = self._call_mcp(
                "audit_board", {"project_path": str(p_100), "order_config": order, "format": "json"}
            )
            self.assertFalse(mcp_aud_100_err)
            self.assertEqual(mcp_aud_100_code, EXIT_OK)

            # eval_harness.diff_gate_reports compatibility: 9.99 -> 10.00 is an improvement
            diff = diff_gate_reports(aud_999, aud_100)
            self.assertEqual(diff["exit_code_transition"]["before"], EXIT_UNKNOWN)
            self.assertEqual(diff["exit_code_transition"]["after"], EXIT_OK)
            self.assertEqual(diff["verdict"], "improved_to_pass")
            self.assertIn(p0_manuf[0]["action_id"], diff["actions_delta"]["resolved"])

            # Read-only SHA-256 unchanged
            self.assertEqual(h_999, compute_dir_sha256(p_999))
            self.assertEqual(h_100, compute_dir_sha256(p_100))

    def test_three_process_states_strictly_separated_across_entrypoints(self):
        base_order = self._load_order_eco()
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)

            # 1) Only free coupon ineligible: HASL on 50 x 40 mm
            p_50 = _make_clean_board(td_path / "b_50", "b_50", 50.0, 40.0)
            h_50 = compute_dir_sha256(p_50)
            order_hasl = {**base_order, "surface_finish": "HASL"}
            order_hasl_path = self._write_order(td_path, "order_hasl.json", order_hasl)

            fg_hasl = check_fab_gates(inspect_eprj3(p_50), order_config=order_hasl)
            self.assertEqual(fg_hasl["fab_manufacturability"]["manufacturable"], "eligible")
            self.assertEqual(fg_hasl["free_pcb_coupon_2026"]["status"], "ineligible")
            self.assertEqual(fg_hasl["gate_decision"]["exit_code"], EXIT_OK)
            self.assertEqual(fg_hasl["gate_decision"]["blocking_reasons"], [])
            self.assertTrue(
                any(r["code"] == "FREE_PCB_COUPON_INELIGIBLE" for r in fg_hasl["gate_decision"]["advisory_reasons"])
            )
            aud_hasl = audit_board(p_50, order_config=order_hasl)
            self.assertEqual(aud_hasl["exit_code"], EXIT_OK)
            self.assertEqual(self._run_cli("fab-gates", str(p_50), "--order", str(order_hasl_path)).returncode, EXIT_OK)
            self.assertEqual(self._run_cli("audit", str(p_50), "--order", str(order_hasl_path), "--format", "json").returncode, EXIT_OK)
            _, err, code = self._call_mcp("check_fab_gates", {"project_path": str(p_50), "order_config": order_hasl})
            self.assertFalse(err)
            self.assertEqual(code, EXIT_OK)
            _, err, code = self._call_mcp("audit_board", {"project_path": str(p_50), "order_config": order_hasl})
            self.assertFalse(err)
            self.assertEqual(code, EXIT_OK)

            # 1b) Only free coupon ineligible: 100.01 x 50 mm with OSP
            p_10001 = _make_clean_board(td_path / "b_10001", "b_10001", 100.01, 50.0)
            h_10001 = compute_dir_sha256(p_10001)
            order_eco_path = self._write_order(td_path, "order_eco.json", base_order)
            fg_10001 = check_fab_gates(inspect_eprj3(p_10001), order_config=base_order)
            self.assertEqual(fg_10001["fab_manufacturability"]["manufacturable"], "eligible")
            self.assertEqual(fg_10001["free_pcb_coupon_2026"]["status"], "ineligible")
            self.assertEqual(fg_10001["gate_decision"]["exit_code"], EXIT_OK)
            self.assertEqual(fg_10001["gate_decision"]["blocking_reasons"], [])
            self.assertTrue(
                any(r["code"] == "FREE_PCB_COUPON_INELIGIBLE" for r in fg_10001["gate_decision"]["advisory_reasons"])
            )
            self.assertEqual(self._run_cli("fab-gates", str(p_10001), "--order", str(order_eco_path)).returncode, EXIT_OK)
            self.assertEqual(self._run_cli("audit", str(p_10001), "--order", str(order_eco_path), "--format", "json").returncode, EXIT_OK)

            # 2) Only Economic SMT ineligible: 75 x 75 mm double-sided SMD (standard viable)
            p_75_ds = _make_clean_board(td_path / "b_75_ds", "b_75_ds", 75.0, 75.0, double_sided=True)
            h_75_ds = compute_dir_sha256(p_75_ds)
            fg_ds = check_fab_gates(inspect_eprj3(p_75_ds), order_config=base_order)
            self.assertEqual(fg_ds["fab_manufacturability"]["manufacturable"], "eligible")
            self.assertEqual(fg_ds["fab_manufacturability"]["recommended_smt_tier"], "standard")
            self.assertEqual(fg_ds["economic_smt_2026"]["status"], "ineligible")
            self.assertEqual(fg_ds["gate_decision"]["exit_code"], EXIT_OK)
            self.assertEqual(fg_ds["gate_decision"]["blocking_reasons"], [])
            self.assertEqual(fg_ds["gate_decision"]["review_reasons"], [])
            self.assertTrue(
                any(
                    r["code"] == "ECONOMIC_SMT_INELIGIBLE_USE_STANDARD"
                    for r in fg_ds["gate_decision"]["advisory_reasons"]
                )
            )
            aud_ds = audit_board(p_75_ds, order_config=base_order)
            self.assertEqual(aud_ds["exit_code"], EXIT_OK, aud_ds["gate_decision"])
            self.assertEqual(self._run_cli("fab-gates", str(p_75_ds), "--order", str(order_eco_path)).returncode, EXIT_OK)
            self.assertEqual(self._run_cli("audit", str(p_75_ds), "--order", str(order_eco_path), "--format", "json").returncode, EXIT_OK)
            _, err, code = self._call_mcp("check_fab_gates", {"project_path": str(p_75_ds), "order_config": base_order})
            self.assertFalse(err)
            self.assertEqual(code, EXIT_OK)
            _, err, code = self._call_mcp("audit_board", {"project_path": str(p_75_ds), "order_config": base_order})
            self.assertFalse(err)
            self.assertEqual(code, EXIT_OK)

            # 3) Missing thickness_mm -> needs_review (in review_reasons, NOT blocking_reasons)
            p_no_thk = _make_clean_board(td_path / "b_no_thk", "b_no_thk", 50.0, 40.0, omit_thickness=True)
            h_no_thk = compute_dir_sha256(p_no_thk)
            fg_thk = check_fab_gates(inspect_eprj3(p_no_thk), order_config=base_order)
            self.assertEqual(fg_thk["fab_manufacturability"]["manufacturable"], "needs_review")
            self.assertEqual(fg_thk["gate_decision"]["exit_code"], EXIT_UNKNOWN)
            self.assertEqual(fg_thk["gate_decision"]["blocking_reasons"], [])
            self.assertTrue(
                any(r["code"] == "FAB_MANUFACTURABILITY_NEEDS_REVIEW" for r in fg_thk["gate_decision"]["review_reasons"])
            )
            self.assertEqual(self._run_cli("fab-gates", str(p_no_thk), "--order", str(order_eco_path)).returncode, EXIT_UNKNOWN)
            self.assertEqual(self._run_cli("audit", str(p_no_thk), "--order", str(order_eco_path), "--format", "json").returncode, EXIT_UNKNOWN)
            _, err, code = self._call_mcp("check_fab_gates", {"project_path": str(p_no_thk), "order_config": base_order})
            self.assertFalse(err)
            self.assertEqual(code, EXIT_UNKNOWN)
            _, err, code = self._call_mcp("audit_board", {"project_path": str(p_no_thk), "order_config": base_order})
            self.assertFalse(err)
            self.assertEqual(code, EXIT_UNKNOWN)

            # 4) Unknown surface_finish="OSPP" -> needs_review (in review_reasons, NOT blocking_reasons)
            order_ospp = {**base_order, "surface_finish": "OSPP"}
            order_ospp_path = self._write_order(td_path, "order_ospp.json", order_ospp)
            fg_ospp = check_fab_gates(inspect_eprj3(p_50), order_config=order_ospp)
            self.assertEqual(fg_ospp["fab_manufacturability"]["manufacturable"], "needs_review")
            self.assertEqual(fg_ospp["gate_decision"]["exit_code"], EXIT_UNKNOWN)
            self.assertEqual(fg_ospp["gate_decision"]["blocking_reasons"], [])
            self.assertTrue(
                any(r["code"] == "FAB_MANUFACTURABILITY_NEEDS_REVIEW" for r in fg_ospp["gate_decision"]["review_reasons"])
            )
            self.assertEqual(self._run_cli("fab-gates", str(p_50), "--order", str(order_ospp_path)).returncode, EXIT_UNKNOWN)
            self.assertEqual(self._run_cli("audit", str(p_50), "--order", str(order_ospp_path), "--format", "json").returncode, EXIT_UNKNOWN)
            _, err, code = self._call_mcp("check_fab_gates", {"project_path": str(p_50), "order_config": order_ospp})
            self.assertFalse(err)
            self.assertEqual(code, EXIT_UNKNOWN)
            _, err, code = self._call_mcp("audit_board", {"project_path": str(p_50), "order_config": order_ospp})
            self.assertFalse(err)
            self.assertEqual(code, EXIT_UNKNOWN)

            self.assertEqual(h_50, compute_dir_sha256(p_50))
            self.assertEqual(h_10001, compute_dir_sha256(p_10001))
            self.assertEqual(h_75_ds, compute_dir_sha256(p_75_ds))
            self.assertEqual(h_no_thk, compute_dir_sha256(p_no_thk))

    def test_cross_entrypoint_parity_all_six_commands(self):
        order_eco = self._load_order_eco()
        order_ospp = {**order_eco, "surface_finish": "OSPP"}
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cases = [
                ("clean_10x50", _make_clean_board(td_path / "clean", "clean", 10.0, 50.0), order_eco, EXIT_OK),
                ("dfm_fail", _make_clean_board(td_path / "dfm_fail", "dfm_fail", 50.0, 40.0, unrouted_net=True), order_eco, EXIT_UNKNOWN),
                ("unmanuf_9_99", _make_clean_board(td_path / "unmanuf", "unmanuf", 9.99, 50.0), order_eco, EXIT_UNKNOWN),
                ("review_ospp", _make_clean_board(td_path / "review", "review", 50.0, 40.0), order_ospp, EXIT_UNKNOWN),
            ]
            for label, proj, order, expected_audit_exit in cases:
                with self.subTest(case=label):
                    h0 = compute_dir_sha256(proj)
                    order_path = self._write_order(td_path, f"{label}.json", order)
                    insp = inspect_eprj3(proj)
                    fg = check_fab_gates(insp, order_config=order)
                    dfm = check_pcb_dfm(insp, order_config=order)
                    rates = load_rates()
                    with OfflineCatalog() as cat:
                        gr = check_safety_guardrails(insp, cat, order_config=order, eco_extended_fee_fen=rates.eco_extended)
                        bc = analyze_bom_cost(insp["components"], catalog=cat, fab_gates=fg, guardrails=gr, order_config=order, rates=rates)
                    aud = audit_board(proj, order_config=order)
                    self.assertEqual(aud["exit_code"], expected_audit_exit)

                    checks = [
                        ("inspect", "inspect_eprj3", decide_inspection(insp).exit_code, ["inspect", str(proj), "--format", "json"], {"project_path": str(proj)}),
                        ("fab-gates", "check_fab_gates", decide_fab_gates(insp, fg).exit_code, ["fab-gates", str(proj), "--order", str(order_path), "--format", "json"], {"project_path": str(proj), "order_config": order}),
                        ("dfm", "check_pcb_dfm", decide_dfm(insp, dfm).exit_code, ["dfm", str(proj), "--order", str(order_path), "--format", "json"], {"project_path": str(proj), "order_config": order}),
                        ("guardrails", "check_safety_guardrails", decide_guardrails(gr).exit_code, ["guardrails", str(proj), "--order", str(order_path), "--format", "json"], {"project_path": str(proj), "order_config": order}),
                        ("bom-cost", "analyze_bom_cost", decide_bom_cost(bc).exit_code, ["bom-cost", str(proj), "--order", str(order_path), "--format", "json"], {"project_path": str(proj), "order_config": order}),
                        ("audit", "audit_board", aud["exit_code"], ["audit", str(proj), "--order", str(order_path), "--format", "json"], {"project_path": str(proj), "order_config": order, "format": "json"}),
                    ]
                    for cli_cmd, mcp_tool, core_code, cli_args, mcp_args in checks:
                        cli_proc = self._run_cli(*cli_args)
                        _, mcp_err, mcp_code = self._call_mcp(mcp_tool, mcp_args)
                        self.assertFalse(mcp_err, f"{label}/{mcp_tool} unexpectedly set isError=True")
                        self.assertEqual(cli_proc.returncode, core_code, f"{label}/{cli_cmd} CLI != Core")
                        self.assertEqual(mcp_code, core_code, f"{label}/{mcp_tool} MCP != Core")
                    self.assertEqual(h0, compute_dir_sha256(proj))

    def test_audit_early_exit_paths_include_gate_decision(self):
        with tempfile.TemporaryDirectory() as td:
            bad_proj = Path(td) / "missing_dir"
            res_err = audit_board(bad_proj)
            self.assertEqual(res_err["exit_code"], EXIT_ERROR)
            self.assertEqual(res_err["status"], "error")
            self.assertEqual(res_err["gate_decision"]["exit_code"], EXIT_ERROR)
            self.assertEqual(res_err["gate_decision"]["status"], "error")

            _, mcp_err, mcp_code = self._call_mcp("audit_board", {"project_path": str(bad_proj)})
            self.assertTrue(mcp_err)
            self.assertEqual(mcp_code, EXIT_ERROR)

        multi = FIXTURES / "fixture2_complex_4layer_multiboard"
        h0 = compute_dir_sha256(multi)
        res_sel = audit_board(multi)
        self.assertEqual(res_sel["exit_code"], EXIT_UNKNOWN)
        self.assertEqual(res_sel["status"], "needs_board_selection")
        self.assertEqual(res_sel["gate_decision"]["exit_code"], EXIT_UNKNOWN)
        self.assertEqual(res_sel["gate_decision"]["status"], "needs_board_selection")
        self.assertEqual(h0, compute_dir_sha256(multi))

        _, mcp_err, mcp_code = self._call_mcp("audit_board", {"project_path": str(multi)})
        self.assertFalse(mcp_err)
        self.assertEqual(mcp_code, EXIT_UNKNOWN)


if __name__ == "__main__":
    unittest.main()
