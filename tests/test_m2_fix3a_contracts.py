"""Regression contract tests for M2-fix3a (Q-06..Q-11, Q-15..Q-17, GATE P2-04/P2-05, eval_harness P2)."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures"
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from jlc_fabgate import EXIT_ERROR, EXIT_OK, EXIT_UNKNOWN
from jlc_fabgate.audit import audit_board, render_audit_markdown
from jlc_fabgate.bom import load_catalog_overrides
from jlc_fabgate.catalog import FRESHNESS_STALE, FRESHNESS_UNKNOWN_CRAWL, OfflineCatalog, describe_freshness_note
from jlc_fabgate.cost import analyze_bom_cost, load_rates
from jlc_fabgate.eval_harness import diff_gate_reports
from jlc_fabgate.guardrails import LDO_1117_RE, check_safety_guardrails
from jlc_fabgate.mcp_server import TOOL_SCHEMAS, handle_jsonrpc_message
from jlc_fabgate.parser import inspect_eprj3
from jlc_fabgate.rules import check_fab_gates
from jlc_fabgate.validation import ACTUAL_QUOTE_SCHEMA, ORDER_CONFIG_SCHEMA, validate_order_config
from run_acceptance import _gate_status
from test_parser import _rec


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "jlc_fabgate.cli", *args],
        cwd=cwd or ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
    )


def _call_mcp_tool(name: str, arguments: dict) -> dict:
    resp = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    )
    assert resp is not None
    return resp["result"]


def _make_single_cap_eprj3(
    root: Path,
    *,
    lcsc: str = "C1525",
    package: str = "0402",
    net1: str = "+5V",
    net2: str = "-5V",
) -> Path:
    """Create a minimal read-only temp .eprj3 with one SMD MLCC connected to (net1, net2)."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "pcb").mkdir(exist_ok=True)
    (root / "sch" / "Schematic1").mkdir(parents=True, exist_ok=True)

    idx = {
        "name": "cap-bias-test",
        "format": "folder",
        "profile": {
            "boards": {"board1-uuid": {"uuid": "board1-uuid", "title": "Board1"}},
            "pcbs": {"pcb1-uuid": {"uuid": "pcb1-uuid", "title": "PCB1", "board": "board1-uuid"}},
            "schematics": {"sch1-uuid": {"uuid": "sch1-uuid", "name": "Schematic1", "board": "board1-uuid"}},
            "sheets": {"sheet1-uuid": {"uuid": "sheet1-uuid", "title": "P1", "schematic_uuid": "sch1-uuid"}},
        },
    }
    (root / "cap-bias-test.eprj3").write_text(json.dumps(idx, indent=2), encoding="utf-8")

    lines = [
        _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "DEVICE", "uuid": "dev-c1", "client": "c1"}),
        _rec(
            {"type": "META", "ticket": 1, "id": "META"},
            {
                "title": "CL05B104KO5NNNC",
                "attributes": {
                    "Supplier Part": lcsc,
                    "Supplier Footprint": package,
                    "Add into BOM": "yes",
                    "LCSC Part Name": "100nF 16V X7R 0402",
                },
            },
        ),
        _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "FOOTPRINT", "uuid": "fp-c1", "client": "c1"}),
        _rec({"type": "META", "ticket": 1, "id": "META"}, {"title": "C0402"}),
        _rec({"type": "PAD", "ticket": 1, "id": "p1"}, {"layerId": 1, "num": "1", "centerX": -20, "centerY": 0, "hole": None, "defaultPad": {"padType": "RECT", "width": 20, "height": 20}}),
        _rec({"type": "PAD", "ticket": 2, "id": "p2"}, {"layerId": 1, "num": "2", "centerX": 20, "centerY": 0, "hole": None, "defaultPad": {"padType": "RECT", "width": 20, "height": 20}}),
        _rec({"type": "DOCHEAD", "ticket": 10}, {"docType": "PCB", "uuid": "pcb1-uuid", "client": "c1"}),
        _rec({"type": "CANVAS", "ticket": 1, "id": "CANVAS"}, {"originX": 0, "originY": 0, "unit": "mil"}),
        _rec({"type": "LAYER", "ticket": 1, "id": '["LAYER",1]'}, {"layerType": "TOP", "layerName": "Top Layer", "use": True}),
        _rec({"type": "LAYER", "ticket": 1, "id": '["LAYER",2]'}, {"layerType": "BOTTOM", "layerName": "Bottom Layer", "use": True}),
        _rec({"type": "LAYER", "ticket": 1, "id": '["LAYER",11]'}, {"layerType": "OUTLINE", "layerName": "Board Outline", "use": True}),
        _rec({"type": "LAYER_PHYS", "ticket": 1, "id": '["LAYER_PHYS",1]'}, {"material": "COPPER", "thickness": 1.379}),
        _rec({"type": "LAYER_PHYS", "ticket": 1, "id": '["LAYER_PHYS",361]'}, {"material": "FR4", "thickness": 59.449}),
        _rec({"type": "LAYER_PHYS", "ticket": 1, "id": '["LAYER_PHYS",2]'}, {"material": "COPPER", "thickness": 1.378}),
        _rec({"type": "POLY", "ticket": 1, "id": "outline1"}, {"layerId": 11, "width": 10, "path": ["R", 0, 1500, 2000, 1500, 0, 0]}),
        _rec({"type": "LINE", "ticket": 1, "id": "tr1"}, {"layerId": 1, "startX": 200, "startY": 200, "endX": 400, "endY": 200, "width": 12, "netName": net1}),
        _rec({"type": "LINE", "ticket": 1, "id": "tr2"}, {"layerId": 2, "startX": 200, "startY": 300, "endX": 400, "endY": 300, "width": 12, "netName": net2}),
        _rec({"type": "COMPONENT", "ticket": 1, "id": "comp-c1"}, {"layerId": 1, "x": 400, "y": 400, "angle": 0, "attrs": {}}),
        _rec({"type": "ATTR", "ticket": 1, "id": "a1"}, {"parentId": "comp-c1", "key": "Designator", "value": "C1"}),
        _rec({"type": "ATTR", "ticket": 1, "id": "a2"}, {"parentId": "comp-c1", "key": "Device", "value": "dev-c1"}),
        _rec({"type": "ATTR", "ticket": 1, "id": "a3"}, {"parentId": "comp-c1", "key": "Footprint", "value": "fp-c1"}),
        _rec({"type": "PAD_NET", "ticket": 1, "id": '["PAD_NET","comp-c1","1","p1"]'}, {"padNet": net1}),
        _rec({"type": "PAD_NET", "ticket": 1, "id": '["PAD_NET","comp-c1","2","p2"]'}, {"padNet": net2}),
    ]
    (root / "pcb" / "PCB1.epcb2").write_text("\n".join(lines), encoding="utf-8")
    return root


class OverrideContractsTest(unittest.TestCase):
    """Q-06 + Q-10: strict JSON/CSV override validation."""

    def test_csv_bom_crlf_conflict_and_dedupe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Forward conflict
            p_fwd = Path(td) / "fwd.csv"
            p_fwd.write_bytes(b"\xef\xbb\xbf lcsc , Library \r\nc60490,basic\r\n C60490 , extended \r\n")
            with self.assertRaises(ValueError) as ctx:
                load_catalog_overrides(p_fwd)
            msg = str(ctx.exception)
            self.assertIn("2", msg)
            self.assertIn("3", msg)
            self.assertIn("C60490", msg)

            # Reverse conflict
            p_rev = Path(td) / "rev.csv"
            p_rev.write_bytes(b"\xef\xbb\xbfLCSC,library\r\n C60490 , extended \r\nc60490,basic\r\n")
            with self.assertRaises(ValueError) as ctx_rev:
                load_catalog_overrides(p_rev)
            msg_rev = str(ctx_rev.exception)
            self.assertIn("2", msg_rev)
            self.assertIn("3", msg_rev)
            self.assertIn("C60490", msg_rev)

            # Identical normalized duplicates allowed to dedupe; normalized header accepted
            p_ok = Path(td) / "ok.csv"
            p_ok.write_bytes(b"\xef\xbb\xbf lcsc , Library \r\nc60490,BASIC\r\n C60490 , basic \r\n")
            self.assertEqual(load_catalog_overrides(p_ok), {"C60490": "basic"})

    def test_json_duplicate_keys_conflict_dedupe_and_bad_types(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p_conflict = Path(td) / "conflict.json"
            p_conflict.write_text('{"c60490": "basic", " C60490 ": "extended"}', encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                load_catalog_overrides(p_conflict)
            self.assertIn("C60490", str(ctx.exception))

            p_dedupe = Path(td) / "dedupe.json"
            p_dedupe.write_text('{"c60490": "BASIC", " C60490 ": "basic"}', encoding="utf-8")
            self.assertEqual(load_catalog_overrides(p_dedupe), {"C60490": "basic"})

            bad_payloads = [
                "[]",
                '{"": "basic"}',
                '{"   ": "basic"}',
                '{"C1525": true}',
                '{"C1525": 1}',
                '{"C1525": null}',
                '{"C1525": {}}',
                '{"C1525": ["basic"]}',
                '{"C1525": "unknown"}',
            ]
            for idx, payload in enumerate(bad_payloads):
                with self.subTest(payload=payload):
                    bp = Path(td) / f"bad_{idx}.json"
                    bp.write_text(payload, encoding="utf-8")
                    with self.assertRaises(ValueError):
                        load_catalog_overrides(bp)

    def test_csv_strict_headers_rows_and_directory_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Directory path must raise ValueError
            dir_p = Path(td) / "dir_ov.csv"
            dir_p.mkdir()
            with self.assertRaises(ValueError):
                load_catalog_overrides(dir_p)

            cases = [
                ("empty_lcsc", "lcsc,library\n,basic\n", "2"),
                ("comma_only", "lcsc,library\n,\n", "2"),
                ("extra_col", "lcsc,library\nC1525,basic,extra\n", "2"),
                ("missing_col", "lcsc,library\nC1525\n", "2"),
                ("dup_header", "lcsc,LCSC,library\nC1525,C1525,basic\n", "重复"),
                ("missing_header", "lcsc,cat\nC1525,basic\n", "library"),
                ("empty_col_header", "lcsc,,library\nC1525,,basic\n", "空列名"),
                ("bad_lib", "lcsc,library\nC1525,invalid\n", "2"),
            ]
            for name, content, expected_token in cases:
                with self.subTest(case=name):
                    cp = Path(td) / f"{name}.csv"
                    cp.write_text(content, encoding="utf-8")
                    with self.assertRaises(ValueError) as ctx:
                        load_catalog_overrides(cp)
                    self.assertIn(expected_token, str(ctx.exception))

            # CLI --override and MCP override_path both return exit_code=3 on conflict CSV
            bad_csv = Path(td) / "bad_cli_mcp.csv"
            bad_csv.write_text("lcsc,library\nc60490,basic\n C60490 ,extended\n", encoding="utf-8")
            order_path = FIXTURES / "order_eco.json"
            proj = FIXTURES / "fixture1_small_2layer"
            for cmd in ("bom-cost", "guardrails", "audit"):
                proc = _run_cli(cmd, str(proj), "--order", str(order_path), "--override", str(bad_csv))
                self.assertEqual(proc.returncode, EXIT_ERROR, f"{cmd}: {proc.stderr}")
                self.assertNotIn("Traceback", proc.stderr)
            for tool in ("analyze_bom_cost", "check_safety_guardrails", "audit_board"):
                res = _call_mcp_tool(tool, {"project_path": str(proj), "override_path": str(bad_csv)})
                self.assertTrue(res["isError"], tool)
                self.assertEqual(res["_meta"]["exit_code"], EXIT_ERROR, tool)


class EmptyPathCliParityTest(unittest.TestCase):
    """Q-07: reject empty/whitespace/NUL CLI paths while preserving explicit '.'."""

    def test_empty_and_whitespace_paths_return_exit_3_without_traceback(self) -> None:
        fixture_cwd = FIXTURES / "fixture1_small_2layer"
        order_abs = str((FIXTURES / "order_eco.json").resolve())
        commands = [
            ["audit", "", "--order", order_abs, "--format", "json"],
            ["audit", "   ", "--order", order_abs, "--format", "json"],
            ["inspect", ""],
            ["fab-gates", ""],
            ["dfm", ""],
            ["bom-cost", ""],
            ["guardrails", ""],
            ["diff", "", ""],
            ["emit-lceda-script", ""],
            ["audit", ".", "--rules", ""],
            ["audit", ".", "--catalog", "   "],
            ["audit", ".", "--order", ""],
            ["audit", ".", "--override", "   "],
        ]
        for argv in commands:
            with self.subTest(argv=argv):
                proc = _run_cli(*argv, cwd=fixture_cwd)
                self.assertEqual(proc.returncode, EXIT_ERROR, f"argv={argv} stderr={proc.stderr} stdout={proc.stdout}")
                self.assertNotIn("Traceback", proc.stderr)

        # MCP parity for empty project_path
        mcp_res = _call_mcp_tool("audit_board", {"project_path": ""})
        self.assertTrue(mcp_res["isError"])
        self.assertEqual(mcp_res["_meta"]["exit_code"], EXIT_ERROR)

        # Explicit "." still works identically to passing the absolute path
        proc_dot = _run_cli("audit", ".", "--order", order_abs, "--format", "json", cwd=fixture_cwd)
        proc_abs = _run_cli("audit", str(fixture_cwd.resolve()), "--order", order_abs, "--format", "json", cwd=fixture_cwd)
        self.assertEqual(proc_dot.returncode, EXIT_OK, proc_dot.stderr)
        self.assertEqual(proc_abs.returncode, EXIT_OK, proc_abs.stderr)
        j_dot = json.loads(proc_dot.stdout)
        j_abs = json.loads(proc_abs.stdout)
        self.assertEqual(j_dot["exit_code"], j_abs["exit_code"])
        self.assertEqual(j_dot["readonly_sha256"], j_abs["readonly_sha256"])
        self.assertEqual(j_dot["bom_cost"]["summary"], j_abs["bom_cost"]["summary"])


class BipolarDifferentialAnd1117AliasTest(unittest.TestCase):
    """Q-08 + Q-11: signed rail potentials, |V_a - V_b| cap bias check, and LM-1117 alias."""

    def test_validation_accepts_signed_rail_voltages_and_rejects_bad_values(self) -> None:
        self.assertIn("有符号", ORDER_CONFIG_SCHEMA["rail_voltages"].default_summary)
        out = validate_order_config({"rail_voltages": {"-5V": -5.0, "+5V": 5.0, "GND": 0.0, "NEG": -12}})
        self.assertEqual(out["rail_voltages"]["-5V"], -5.0)
        self.assertEqual(out["rail_voltages"]["+5V"], 5.0)
        self.assertEqual(out["rail_voltages"]["GND"], 0.0)
        for bad in (True, False, None, float("nan"), float("inf"), float("-inf"), "-5.0"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_order_config({"rail_voltages": {"-5V": bad}})

    def test_capacitor_differential_voltage_matrix_and_three_entry_parity(self) -> None:
        with OfflineCatalog() as cat:
            cases = [
                # (name, net1, net2, order_cfg, exp_status, exp_v, exp_state, must_have_code, must_not_have_code)
                ("bipolar_netname", "+5V", "-5V", {}, "declared", 10.0, "NEEDS_REVIEW", "HV_RAIL_CLASS2_MLCC_DC_BIAS", None),
                (
                    "bipolar_explicit_rails",
                    "RAIL_A",
                    "RAIL_B",
                    {"rail_voltages": {"RAIL_A": 5.0, "RAIL_B": -5.0}},
                    "declared",
                    10.0,
                    "NEEDS_REVIEW",
                    "HV_RAIL_CLASS2_MLCC_DC_BIAS",
                    None,
                ),
                ("10v_gnd", "10V", "GND", {}, "declared", 10.0, "NEEDS_REVIEW", "HV_RAIL_CLASS2_MLCC_DC_BIAS", None),
                ("12v_11v_no_false_pos", "12V", "11V", {}, "declared", 1.0, "ALREADY_BASIC", None, "HV_RAIL_CLASS2_MLCC_DC_BIAS"),
                ("one_side_unknown", "+12V", "SIG_UNKNOWN", {}, "unknown", None, "NEEDS_REVIEW", "UNKNOWN_RAIL_VOLTAGE_BIAS_CAP", "HV_RAIL_CLASS2_MLCC_DC_BIAS"),
            ]
            with tempfile.TemporaryDirectory() as td:
                for idx, (name, n1, n2, order_cfg, exp_rstat, exp_v, exp_state, must_code, forbid_code) in enumerate(cases):
                    with self.subTest(case=name):
                        proj = _make_single_cap_eprj3(Path(td) / f"proj_{idx}", lcsc="C1525", net1=n1, net2=n2)
                        insp = inspect_eprj3(proj)
                        core_res = check_safety_guardrails(insp, cat, order_config=order_cfg)
                        item = core_res["items"][0]
                        self.assertEqual(item["rail_voltage_status"], exp_rstat)
                        self.assertEqual(item["rail_voltage_v"], exp_v)
                        self.assertEqual(item["state"], exp_state)
                        self.assertIsInstance(item["terminal_potentials_v"], dict)
                        codes = {r["code"] for r in item["reasons"]}
                        if must_code:
                            self.assertIn(must_code, codes)
                        if forbid_code:
                            self.assertNotIn(forbid_code, codes)

                        # CLI + MCP parity
                        cli_args = ["guardrails", str(proj), "--format", "json"]
                        if order_cfg:
                            op = Path(td) / f"order_{idx}.json"
                            op.write_text(json.dumps(order_cfg), encoding="utf-8")
                            cli_args.extend(["--order", str(op)])
                        proc = _run_cli(*cli_args)
                        exp_rc = EXIT_UNKNOWN if exp_state == "NEEDS_REVIEW" else EXIT_OK
                        self.assertEqual(proc.returncode, exp_rc, proc.stderr)
                        cli_json = json.loads(proc.stdout)
                        self.assertEqual(cli_json["items"][0]["rail_voltage_v"], exp_v)
                        self.assertEqual(cli_json["items"][0]["state"], exp_state)

                        mcp_res = _call_mcp_tool(
                            "check_safety_guardrails",
                            {"project_path": str(proj), "order_config": order_cfg},
                        )
                        self.assertFalse(mcp_res["isError"])
                        self.assertEqual(mcp_res["_meta"]["exit_code"], exp_rc)
                        mcp_json = json.loads(mcp_res["content"][0]["text"])
                        self.assertEqual(mcp_json["items"][0], cli_json["items"][0])

    def test_vcc_hyphen_5v_not_parsed_as_negative_and_lm1117_aliases(self) -> None:
        from jlc_fabgate.guardrails import _extract_declared_rail_voltage

        self.assertEqual(_extract_declared_rail_voltage("VCC-5V", {}), 5.0)
        self.assertEqual(_extract_declared_rail_voltage("-5V", {}), -5.0)
        self.assertEqual(_extract_declared_rail_voltage("VEE_-5V", {}), -5.0)
        self.assertEqual(_extract_declared_rail_voltage("NEG_-12V_ANA", {}), -12.0)
        self.assertEqual(_extract_declared_rail_voltage("-3V3", {}), -3.3)
        self.assertEqual(_extract_declared_rail_voltage("PWR_-1V8", {}), -1.8)

        for hit in ("LM-1117-3.3", "AMS-1117", "LM 1117", "AMS1117-3.3", "NCP1117ST33T3G"):
            with self.subTest(hit=hit):
                self.assertIsNotNone(LDO_1117_RE.search(hit))
        for miss in ("TLV1117LV33", "LT1117", "LT1117-3.3", "MYLD1117"):
            with self.subTest(miss=miss):
                self.assertIsNone(LDO_1117_RE.search(miss))

        with OfflineCatalog() as cat:
            for dev_name, cap_lcsc, exp_code in (
                ("LM-1117-3.3", "C7198", "LDO_1117_LOW_ESR_OSCILLATION"),
                ("AMS-1117", "C1525", "LDO_1117_OUTPUT_CAP_ESR_REVIEW"),
                ("TLV1117LV33", "C7198", None),
                ("LT1117", "C7198", None),
            ):
                with self.subTest(dev_name=dev_name):
                    board = {
                        "components": [
                            {
                                "designator": "U1",
                                "device_name": dev_name,
                                "assembly_role": "SMD",
                                "fitted": True,
                                "pins": [
                                    {"pin_number": "1", "pin_name": "GND", "net": "GND"},
                                    {"pin_number": "2", "pin_name": "VOUT", "net": "3V3"},
                                    {"pin_number": "3", "pin_name": "VIN", "net": "+5V"},
                                ],
                            },
                            {
                                "designator": "C_OUT",
                                "lcsc": cap_lcsc,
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
                                {"designator": "U1", "device_name": dev_name, "pin_number": "2", "pin_name": "VOUT"},
                                {"designator": "C_OUT", "device_name": cap_lcsc, "pin_number": "1", "pin_name": "1"},
                            ]
                        },
                    }
                    res = check_safety_guardrails(board, cat)
                    codes = {r["code"] for r in res["items"][0]["reasons"]}
                    if exp_code is not None:
                        self.assertIn(exp_code, codes)
                    else:
                        self.assertNotIn("LDO_1117_LOW_ESR_OSCILLATION", codes)
                        self.assertNotIn("LDO_1117_OUTPUT_CAP_ESR_REVIEW", codes)


class UnpanelizedCostAndDynamicStartNoteTest(unittest.TestCase):
    """Q-16 + Q-17: < 10 mm cost precondition and dynamic std_start_breakdown_note."""

    def test_under_10mm_cost_returns_not_applicable_until_panelized_across_all_entries(self) -> None:
        proj = FIXTURES / "fixture1_small_2layer"
        order = {"override_width_mm": 9.99, "full_reel_coupon_k": 0}
        with tempfile.TemporaryDirectory() as td:
            order_path = Path(td) / "order_tiny.json"
            order_path.write_text(json.dumps(order), encoding="utf-8")

            # Core
            insp = inspect_eprj3(proj)
            fg = check_fab_gates(insp, order_config=order)
            with OfflineCatalog() as cat:
                gr = check_safety_guardrails(insp, cat, order_config=order)
                bc = analyze_bom_cost(insp["components"], catalog=cat, fab_gates=fg, guardrails=gr, order_config=order)
            self.assertEqual(bc["status"], "unknown")
            self.assertEqual(bc["summary"]["cross_tier_recommendation"], "not_applicable_until_panelized")
            self.assertIsNone(bc["summary"]["std_subtotal_fen"])
            self.assertIsNone(bc["summary"]["eco_subtotal_fen"])
            self.assertIsNone(bc["summary"]["total_safe_saving_fen"])

            # CLI bom-cost
            proc = _run_cli("bom-cost", str(proj), "--order", str(order_path), "--format", "json")
            self.assertEqual(proc.returncode, EXIT_UNKNOWN, proc.stderr)
            cli_bc = json.loads(proc.stdout)
            self.assertEqual(cli_bc["status"], "unknown")
            self.assertEqual(cli_bc["summary"]["cross_tier_recommendation"], "not_applicable_until_panelized")
            self.assertIsNone(cli_bc["summary"]["std_subtotal_fen"])

            # MCP analyze_bom_cost
            mcp_bc_res = _call_mcp_tool("analyze_bom_cost", {"project_path": str(proj), "order_config": order})
            self.assertFalse(mcp_bc_res["isError"])
            self.assertEqual(mcp_bc_res["_meta"]["exit_code"], EXIT_UNKNOWN)
            mcp_bc = json.loads(mcp_bc_res["content"][0]["text"])
            self.assertEqual(mcp_bc["summary"], cli_bc["summary"])

            # audit_board + Markdown
            aud = audit_board(proj, order_config=order)
            self.assertEqual(aud["exit_code"], EXIT_UNKNOWN)
            blk_codes = {r["code"] for r in aud["gate_decision"]["blocking_reasons"]}
            self.assertIn("FAB_MANUFACTURABILITY_INELIGIBLE", blk_codes)
            md = render_audit_markdown(aud)
            self.assertIn("not_applicable_until_panelized", md)

    def test_dynamic_std_start_breakdown_note_with_custom_rules(self) -> None:
        base_rules = json.loads((ROOT / "src" / "jlc_fabgate" / "data" / "rules_2026_cn.json").read_text(encoding="utf-8"))
        comps = [
            {"designator": "R1", "lcsc": "C25744", "assembly_role": "SMD", "fitted": True, "library": "basic"},
        ]
        # Default rules keep original breakdown text
        r_def_both = analyze_bom_cost(comps, catalog=None, order_config={"mounting_sides": "both"})
        self.assertIn("¥300.00", r_def_both["std_start_breakdown_note"])
        self.assertIn("¥100.00", r_def_both["std_start_breakdown_note"])
        self.assertIn("¥400.00", r_def_both["std_start_breakdown_note"])

        with tempfile.TemporaryDirectory() as td:
            custom = copy.deepcopy(base_rules)
            custom["smt_rates_cn_fen"]["std_start"] = 25000
            custom["smt_rates_cn_meta"]["std_double_side_start_fen"] = 55000
            rules_path = Path(td) / "custom_rules.json"
            rules_path.write_text(json.dumps(custom, ensure_ascii=False), encoding="utf-8")

            r_both = analyze_bom_cost(
                comps, catalog=None, order_config={"mounting_sides": "both"}, rules_path=rules_path
            )
            note_both = r_both["std_start_breakdown_note"]
            self.assertIn("¥550.00", note_both)
            self.assertNotIn("¥300.00", note_both)
            self.assertNotIn("¥100.00", note_both)
            self.assertNotIn("¥400.00", note_both)

            r_top = analyze_bom_cost(
                comps, catalog=None, order_config={"mounting_sides": "top"}, rules_path=rules_path
            )
            note_top = r_top["std_start_breakdown_note"]
            self.assertIn("¥250.00", note_top)
            self.assertNotIn("¥150.00", note_top)
            self.assertNotIn("¥200.00", note_top)


class ActualQuoteNonNegativeAndEchoTest(unittest.TestCase):
    """GATE P2-05: non-negative actual_quote totals and metadata echo."""

    def test_all_four_actual_quote_fields_reject_negative_and_echo_metadata(self) -> None:
        fields = ("eco_total_fen", "std_total_fen", "eco_feeder_and_start_fen", "std_diff_fee_fen")
        for key in fields:
            self.assertEqual(ACTUAL_QUOTE_SCHEMA[key].kind, "nullable_non_neg_int_fen")

        proj = FIXTURES / "fixture1_small_2layer"
        comps = [{"designator": "R1", "lcsc": "C25744", "assembly_role": "SMD", "fitted": True, "library": "basic"}]
        with tempfile.TemporaryDirectory() as td:
            for key in fields:
                bad_cfg = {"actual_quote": {key: -1}}
                with self.subTest(field=key):
                    with self.assertRaises(ValueError) as ctx:
                        validate_order_config(bad_cfg)
                    self.assertIn(f"order_config.actual_quote.{key}", str(ctx.exception))

                    # Defense-in-depth inside cost.py bypassing validation
                    with mock.patch("jlc_fabgate.cost.validate_order_config", side_effect=lambda x: dict(x or {})):
                        with self.assertRaises(ValueError):
                            analyze_bom_cost(comps, catalog=None, order_config=bad_cfg)

                    op = Path(td) / f"bad_{key}.json"
                    op.write_text(json.dumps(bad_cfg), encoding="utf-8")
                    proc = _run_cli("bom-cost", str(proj), "--order", str(op))
                    self.assertEqual(proc.returncode, EXIT_ERROR, proc.stderr)

                    mcp_res = _call_mcp_tool("analyze_bom_cost", {"project_path": str(proj), "order_config": bad_cfg})
                    self.assertTrue(mcp_res["isError"])
                    self.assertEqual(mcp_res["_meta"]["exit_code"], EXIT_ERROR)

        # Valid actual_quote including zero total and traceability metadata
        good_cfg = {
            "actual_quote": {
                "date": "2026-12-26",
                "note": "test quote",
                "eco_total_fen": 0,
                "std_total_fen": 12000,
                "std_diff_fee_fen": 0,
                "eco_feeder_and_start_fen": 0,
                "evidence_level": "public_case",
                "source_url": "https://example.invalid/order/1",
            }
        }
        res = analyze_bom_cost(comps, catalog=None, order_config=good_cfg)
        rec = res["reconciliation"]
        self.assertIsNotNone(rec)
        self.assertEqual(rec["evidence_level"], "public_case")
        self.assertEqual(rec["source_url"], "https://example.invalid/order/1")
        self.assertIn("order_config_sha256", rec["metadata_note"])
        self.assertEqual(rec["quoted_eco_total_fen"], 0)
        self.assertEqual(rec["actual_std_minus_eco_fen"], 12000)


class FreshnessAndDecisionCardTest(unittest.TestCase):
    """Q-09 + Q-15: static snapshot freshness wording and 4-bullet decision card."""

    def test_catalog_freshness_static_reference_wording(self) -> None:
        with OfflineCatalog() as cat:
            meta = cat.metadata()
        built_at = meta["built_at"]
        ref_note = meta["freshness_reference_note"]
        self.assertIn(built_at, ref_note)
        self.assertIn("不随当前系统日期动态重算", ref_note)

        stale_part = {
            "freshness": FRESHNESS_STALE,
            "page_crawl_date": "2025-01-01",
            "cn_verified_status": "verified",
            "source_url": "https://item.szlcsc.com/1.html",
        }
        note_no_date = describe_freshness_note(stale_part)
        self.assertIsNotNone(note_no_date)
        self.assertNotIn("距今可能超 6 个月", note_no_date)
        self.assertIn("静态参照", note_no_date)
        note_with_date = describe_freshness_note(stale_part, snapshot_built_at=built_at)
        self.assertIn(built_at, note_with_date)
        self.assertNotIn("距今可能超 6 个月", note_with_date)

        unk_note = describe_freshness_note({"freshness": FRESHNESS_UNKNOWN_CRAWL})
        self.assertIn("静态离线快照", unk_note)

    def test_decision_card_present_and_escaped_across_fixtures(self) -> None:
        order_eco = json.loads((FIXTURES / "order_eco.json").read_text(encoding="utf-8"))
        fixture_specs = [
            ("fixture1", FIXTURES / "fixture1_small_2layer", order_eco),
            ("fixture3", FIXTURES / "fixture3_fab_gate_traps", order_eco),
            ("fixture4", FIXTURES / "fixture4_safety_guardrails", order_eco),
            ("fixture6", FIXTURES / "fixture6_dfm_geometry_traps", order_eco),
            ("tiny", FIXTURES / "fixture1_small_2layer", {"override_width_mm": 9.99, "full_reel_coupon_k": 0}),
        ]
        for label, proj, cfg in fixture_specs:
            with self.subTest(fixture=label):
                aud = audit_board(proj, order_config=cfg)
                md = render_audit_markdown(aud)
                idx_card = md.find("## 放行决策速览")
                idx_sec1 = md.find("## 一、工程只读解析摘要")
                self.assertGreater(idx_card, 0)
                self.assertGreater(idx_sec1, idx_card)
                card_block = md[idx_card:idx_sec1].strip().splitlines()
                self.assertEqual(len(card_block) - 1, 4, card_block)
                self.assertIn(f"exit_code={aud['exit_code']}", card_block[1])
                self.assertIn("原生 DRC", card_block[1])
                self.assertIn("推荐产线", card_block[2])
                if label == "tiny":
                    self.assertIn("not_applicable_until_panelized", card_block[3])
                self.assertIn("优先行动（Top 3）", card_block[4])

        # Injection escaping inside quick decision card
        injected = audit_board(FIXTURES / "fixture1_small_2layer", order_config=order_eco)
        injected["agent_actions"] = [
            {
                "action_id": "ACT-INJ-1",
                "action_type": "test",
                "rule_code": "INJ_CODE",
                "priority": "P0_BLOCKER",
                "pillar": "pcb_dfm",
                "target_scope": "board",
                "targets": ["R1"],
                "untrusted_data": {},
                "summary": "bad\n## H2 | injected `tick`",
                "suggested_fix": "none",
                "safety_constraint": "readonly",
            }
        ]
        md_inj = render_audit_markdown(injected)
        idx_card = md_inj.find("## 放行决策速览")
        idx_sec1 = md_inj.find("## 一、工程只读解析摘要")
        card_text = md_inj[idx_card:idx_sec1]
        self.assertNotIn("\n## H2", card_text)
        self.assertIn(r"\#\# H2", card_text)
        self.assertIn(r"\|", card_text)
        self.assertIn(r"\`tick\`", card_text)


class EvalHarnessAndAcceptanceP2Test(unittest.TestCase):
    """M2-fix2 P2 (_validate_bom_cost_internals) and GATE P2-04 (run_acceptance g5_missing)."""

    def test_missing_bom_parts_or_summary_count_rejected_in_both_modes_and_directions(self) -> None:
        order_eco = json.loads((FIXTURES / "order_eco.json").read_text(encoding="utf-8"))
        base = audit_board(FIXTURES / "fixture1_small_2layer", order_config=order_eco)
        self.assertEqual(base["report_schema_version"], "1.2")

        def _make_tampered(drop_kind: str) -> dict:
            t = copy.deepcopy(base)
            t["exit_code"] = 0
            t["status"] = "ok"
            t["gate_decision"] = {
                "exit_code": 0,
                "status": "ok",
                "blocking_reasons": [],
                "review_reasons": [],
                "advisory_reasons": [],
            }
            if drop_kind == "parts":
                t["bom_cost"].pop("parts", None)
            elif drop_kind == "smd_extended_parts":
                t["bom_cost"]["summary"].pop("smd_extended_parts", None)
            return t

        for drop_kind in ("parts", "smd_extended_parts"):
            tampered = _make_tampered(drop_kind)
            for mode in ("revision", "cross_project"):
                for direction, (b_rep, a_rep) in (
                    ("tampered_before", (tampered, base)),
                    ("tampered_after", (base, tampered)),
                ):
                    with self.subTest(drop_kind=drop_kind, mode=mode, direction=direction):
                        d = diff_gate_reports(b_rep, a_rep, comparison_mode=mode)
                        self.assertEqual(d["verdict"], "not_comparable")
                        self.assertFalse(d["comparable"])
                        self.assertIn("report_internal_inconsistency", d["incomparable_reasons"])

    def test_run_acceptance_g5_missing_contains_required_manual_evidence(self) -> None:
        src = (ROOT / "scripts" / "run_acceptance.py").read_text(encoding="utf-8")
        self.assertIn('"test_m2_fix3a_contracts.py"', src)
        self.assertIn("嘉立创官方下单检查 v1.0.5 真实导出失败表样本待实采复验", src)
        self.assertIn("2–3 名陌生目标用户独立实装试用记录待补录", src)
        self.assertEqual(_gate_status(True, ["item"]), "partial")
        self.assertEqual(len(TOOL_SCHEMAS), 7)


if __name__ == "__main__":
    unittest.main()
