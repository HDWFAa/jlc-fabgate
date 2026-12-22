"""Regression tests for F04: unified order_config schema registry & strict unknown-key rejection."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import FrozenInstanceError
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from jlc_fabgate import EXIT_ERROR, EXIT_OK, EXIT_UNKNOWN, cli
from jlc_fabgate.audit import audit_board
from jlc_fabgate.catalog import OfflineCatalog
from jlc_fabgate.cost import analyze_bom_cost
from jlc_fabgate.dfm import check_pcb_dfm
from jlc_fabgate.eval_harness import evaluate_electrical_margins
from jlc_fabgate.guardrails import check_safety_guardrails
from jlc_fabgate.mcp_server import handle_jsonrpc_message
from jlc_fabgate.parser import compute_dir_sha256, inspect_eprj3
from jlc_fabgate.rules import check_fab_gates
from jlc_fabgate.validation import (
    ACTUAL_QUOTE_SCHEMA,
    KNOWN_ACTUAL_QUOTE_KEYS,
    KNOWN_ORDER_CONFIG_KEYS,
    ORDER_CONFIG_SCHEMA,
    OrderFieldSpec,
    _suggest_close_keys,
    validate_order_config,
)

FIXTURE1 = ROOT / "fixtures" / "fixture1_small_2layer"


def _call_mcp(tool_name: str, arguments: dict[str, Any], req_id: int = 1) -> tuple[dict[str, Any], bool, int]:
    resp = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }
    )
    assert resp is not None
    result = resp["result"]
    payload = json.loads(result["content"][0]["text"])
    return payload, bool(result["isError"]), int(result["_meta"]["exit_code"])


def _run_cli_inproc(argv: list[str]) -> tuple[int, str, str]:
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    with redirect_stdout(out_buf), redirect_stderr(err_buf):
        rc = cli.main(argv)
    return rc, out_buf.getvalue(), err_buf.getvalue()


def _run_cli_subproc(argv: list[str]) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "PYTHONPATH": str(SRC),
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    return subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", "jlc_fabgate.cli", *argv],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        cwd=str(ROOT),
    )


class OrderConfigSchemaRegistryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._sha_before = compute_dir_sha256(FIXTURE1)

    def tearDown(self) -> None:
        self.assertEqual(
            compute_dir_sha256(FIXTURE1),
            self._sha_before,
            "fixture1_small_2layer must remain byte-for-byte read-only",
        )

    def test_schema_registry_structure_and_exact_counts(self) -> None:
        self.assertIsInstance(ORDER_CONFIG_SCHEMA, dict)
        self.assertIsInstance(ACTUAL_QUOTE_SCHEMA, dict)
        self.assertEqual(len(ORDER_CONFIG_SCHEMA), 35)
        self.assertEqual(len(ACTUAL_QUOTE_SCHEMA), 8)
        self.assertIsInstance(KNOWN_ORDER_CONFIG_KEYS, frozenset)
        self.assertIsInstance(KNOWN_ACTUAL_QUOTE_KEYS, frozenset)
        self.assertEqual(KNOWN_ORDER_CONFIG_KEYS, frozenset(ORDER_CONFIG_SCHEMA))
        self.assertEqual(KNOWN_ACTUAL_QUOTE_KEYS, frozenset(ACTUAL_QUOTE_SCHEMA))

        for schema in (ORDER_CONFIG_SCHEMA, ACTUAL_QUOTE_SCHEMA):
            for key, spec in schema.items():
                self.assertIsInstance(spec, OrderFieldSpec)
                self.assertEqual(spec.name, key)
                self.assertTrue(spec.kind)
                self.assertTrue(spec.default_summary)
                self.assertIsInstance(spec.aliases, tuple)
                with self.assertRaises(FrozenInstanceError):
                    spec.name = "mutated"  # type: ignore[misc]

    def test_all_fixture_order_files_pass_strict_validation(self) -> None:
        order_files = sorted((ROOT / "fixtures").glob("order_*.json"))
        self.assertGreaterEqual(len(order_files), 3)
        for path in order_files:
            with self.subTest(file=path.name):
                raw = json.loads(path.read_text(encoding="utf-8-sig"))
                validated = validate_order_config(raw)
                self.assertEqual(set(validated), set(raw))

    def test_reconciliation_example_doc_keys_not_whitelisted_but_actual_quote_valid(self) -> None:
        rec = json.loads((ROOT / "fixtures" / "real_order_reconciliation.example.json").read_text(encoding="utf-8-sig"))
        with self.assertRaises(ValueError) as ctx:
            validate_order_config(rec)
        self.assertIn("order_config.public_reference_orders", str(ctx.exception))
        # Nested actual_quote alone must validate strictly.
        validated = validate_order_config({"actual_quote": rec["actual_quote"]})
        self.assertEqual(set(validated["actual_quote"]), KNOWN_ACTUAL_QUOTE_KEYS)

    def test_every_registered_field_accepts_valid_value_strictly(self) -> None:
        top_samples: dict[str, Any] = {
            "customer_panelize": False,
            "factory_internal_panel": False,
            "impedance_control": False,
            "moisture_sensitive": False,
            "low_mid_temp_reflow": False,
            "sink_board": False,
            "clip_board": False,
            "soldermask_color": "green",
            "material": "FR-4",
            "surface_finish": "OSP",
            "mounting_sides": "top",
            "pcb_quantity": 5,
            "copper_layers": 2,
            "override_width_mm": 50.0,
            "override_height_mm": 40.0,
            "thickness_mm": 1.6,
            "enig_area_pct": 12.5,
            "min_ic_pitch_mm": 0.5,
            "min_bga_pitch_mm": 0.8,
            "min_bga_pad_mm": 0.3,
            "drill_density_per_m2": 10000.0,
            "min_trace_width_mil": 6.0,
            "slot_milling_0_8_1_0_m_per_m2": 10.0,
            "slot_milling_gt_1_0_m_per_m2": 5.0,
            "outer_copper_oz": 1.0,
            "inner_copper_oz": 0.5,
            "std_minus_eco_other_fen": -100,
            "full_reel_coupon_k": 0,
            "flying_probe_test_points": 500,
            "std_diff_fee_fen": 13542,
            "std_minus_eco_other_yuan": Decimal("12.34"),
            "std_diff_fee_yuan": "135.42",
            "rail_voltages": {"+5V": 5.0, "GND": 0.0},
            "rail_currents_a": {"+5V": 1.5},
            "actual_quote": {"std_diff_fee_fen": 13542},
        }
        self.assertEqual(set(top_samples), KNOWN_ORDER_CONFIG_KEYS)
        for key, val in top_samples.items():
            with self.subTest(field=key):
                out = validate_order_config({key: val})
                self.assertIn(key, out)

        quote_samples: dict[str, Any] = {
            "eco_total_fen": 10000,
            "std_total_fen": 95464,
            "std_diff_fee_fen": 13542,
            "eco_feeder_and_start_fen": 5000,
            "date": "2026-12-23",
            "note": "",
            "evidence_level": "public_case",
            "source_url": "https://example.invalid/order",
        }
        self.assertEqual(set(quote_samples), KNOWN_ACTUAL_QUOTE_KEYS)
        for key, val in quote_samples.items():
            with self.subTest(actual_quote_field=key):
                out = validate_order_config({"actual_quote": {key: val}})
                self.assertIn(key, out["actual_quote"])
                out_null = validate_order_config({"actual_quote": {key: None}})
                self.assertIsNone(out_null["actual_quote"][key])

    def test_actual_quote_field_types_strictly_checked(self) -> None:
        meta_keys = ("date", "note", "evidence_level", "source_url")
        for key in meta_keys:
            for bad_val in (123, True, [], {}):
                with self.subTest(key=key, bad_val=bad_val):
                    with self.assertRaises(ValueError) as ctx:
                        validate_order_config({"actual_quote": {key: bad_val}})
                    self.assertIn(f"order_config.actual_quote.{key}", str(ctx.exception))

        for key in ("eco_total_fen", "std_total_fen", "std_diff_fee_fen", "eco_feeder_and_start_fen"):
            for bad_val in (True, 12.5, "100"):
                with self.subTest(int_key=key, bad_val=bad_val):
                    with self.assertRaises(ValueError) as ctx:
                        validate_order_config({"actual_quote": {key: bad_val}})
                    self.assertIn(f"order_config.actual_quote.{key}", str(ctx.exception))

        with self.assertRaises(ValueError) as ctx:
            validate_order_config({"actual_quote": {"std_diff_fee_fen": -1}})
        self.assertIn("order_config.actual_quote.std_diff_fee_fen", str(ctx.exception))

    def test_f04_exact_hasl_vs_surface_finsh_across_core_cli_mcp(self) -> None:
        insp = inspect_eprj3(FIXTURE1)
        good_cfg = {"surface_finish": "HASL", "full_reel_coupon_k": 0}
        typo_cfg = {"surface_finsh": "HASL", "full_reel_coupon_k": 0}

        # Valid explicit HASL -> ineligible free coupon, exit 0 everywhere.
        fg_good = check_fab_gates(insp, order_config=good_cfg)
        self.assertEqual(fg_good["evaluated_params"]["surface_finish_source"], "explicit")
        self.assertEqual(fg_good["free_pcb_coupon_2026"]["status"], "ineligible")
        aud_good = audit_board(FIXTURE1, order_config=good_cfg)
        self.assertEqual(aud_good["exit_code"], EXIT_OK)
        self.assertEqual(aud_good["fab_gates"]["evaluated_params"]["surface_finish_source"], "explicit")
        self.assertEqual(aud_good["fab_gates"]["free_pcb_coupon_2026"]["status"], "ineligible")

        mcp_fg_ok, is_err, code = _call_mcp("check_fab_gates", {"project_path": str(FIXTURE1), "order_config": good_cfg})
        self.assertFalse(is_err)
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(mcp_fg_ok["free_pcb_coupon_2026"]["status"], "ineligible")

        mcp_au_ok, is_err, code = _call_mcp("audit_board", {"project_path": str(FIXTURE1), "order_config": good_cfg, "format": "json"})
        self.assertFalse(is_err)
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(mcp_au_ok["fab_gates"]["free_pcb_coupon_2026"]["status"], "ineligible")

        # Typo "surface_finsh" -> ValueError in all Core entry points.
        with self.assertRaises(ValueError) as ctx:
            validate_order_config(typo_cfg)
        self.assertIn("order_config.surface_finsh", str(ctx.exception))
        self.assertIn("surface_finish", str(ctx.exception))

        with OfflineCatalog() as cat:
            core_calls = [
                ("audit_board", lambda: audit_board(FIXTURE1, order_config=typo_cfg)),
                ("check_fab_gates", lambda: check_fab_gates(insp, order_config=typo_cfg)),
                ("check_pcb_dfm", lambda: check_pcb_dfm(insp, order_config=typo_cfg)),
                ("analyze_bom_cost", lambda: analyze_bom_cost(insp["components"], catalog=cat, order_config=typo_cfg)),
                ("check_safety_guardrails", lambda: check_safety_guardrails(insp, catalog=cat, order_config=typo_cfg)),
                ("evaluate_electrical_margins", lambda: evaluate_electrical_margins(insp, order_config=typo_cfg, catalog=cat)),
            ]
            for label, fn in core_calls:
                with self.subTest(core=label):
                    with self.assertRaises(ValueError) as err_ctx:
                        fn()
                    msg = str(err_ctx.exception)
                    self.assertIn("order_config.surface_finsh", msg)
                    self.assertIn("surface_finish", msg)

        # CLI: real subprocess for audit & fab-gates + in-proc for all 6 order-bearing commands.
        with tempfile.TemporaryDirectory() as td:
            good_path = Path(td) / "good.json"
            typo_path = Path(td) / "typo.json"
            good_path.write_text(json.dumps(good_cfg), encoding="utf-8")
            typo_path.write_text(json.dumps(typo_cfg), encoding="utf-8")

            for subcmd in ("audit", "fab-gates"):
                proc_ok = _run_cli_subproc([subcmd, str(FIXTURE1), "--order", str(good_path), "--format", "json"])
                self.assertEqual(proc_ok.returncode, EXIT_OK, proc_ok.stderr)
                parsed_ok = json.loads(proc_ok.stdout)
                fg_obj = parsed_ok["fab_gates"] if subcmd == "audit" else parsed_ok
                self.assertEqual(fg_obj["evaluated_params"]["surface_finish_source"], "explicit")
                self.assertEqual(fg_obj["free_pcb_coupon_2026"]["status"], "ineligible")

                proc_bad = _run_cli_subproc([subcmd, str(FIXTURE1), "--order", str(typo_path), "--format", "json"])
                self.assertEqual(proc_bad.returncode, EXIT_ERROR, proc_bad.stdout)
                self.assertIn("输入错误", proc_bad.stderr)
                self.assertIn("order_config.surface_finsh", proc_bad.stderr)
                self.assertIn("surface_finish", proc_bad.stderr)
                self.assertNotIn("Traceback", proc_bad.stderr)

            for subcmd in ("audit", "fab-gates", "dfm", "bom-cost", "guardrails", "emit-lceda-script"):
                with self.subTest(cli=subcmd):
                    rc, _, err = _run_cli_inproc([subcmd, str(FIXTURE1), "--order", str(typo_path)])
                    self.assertEqual(rc, EXIT_ERROR)
                    self.assertIn("输入错误", err)
                    self.assertIn("order_config.surface_finsh", err)
                    self.assertIn("surface_finish", err)

        # MCP: all 5 order-bearing tools fail with isError=True & _meta.exit_code=3.
        for tool in ("audit_board", "check_fab_gates", "check_pcb_dfm", "analyze_bom_cost", "check_safety_guardrails"):
            with self.subTest(mcp=tool):
                payload, is_err, code = _call_mcp(tool, {"project_path": str(FIXTURE1), "order_config": typo_cfg})
                self.assertTrue(is_err)
                self.assertEqual(code, EXIT_ERROR)
                self.assertIn("order_config.surface_finsh", payload["error"])
                self.assertIn("surface_finish", payload["error"])

    def test_four_state_input_matrix(self) -> None:
        insp = inspect_eprj3(FIXTURE1)

        # 1) Legitimate omission -> existing defaults (default_omitted_OSP, 5, green).
        omit_cfg = {"full_reel_coupon_k": 0}
        fg_omit = check_fab_gates(insp, order_config=omit_cfg)
        ev = fg_omit["evaluated_params"]
        self.assertEqual(ev["surface_finish_source"], "default_omitted_OSP")
        self.assertEqual(ev["requested_surface_finish"], "OSP")
        self.assertEqual(ev["pcb_quantity"], 5)
        self.assertEqual(ev["soldermask_color"], "green")
        self.assertEqual(audit_board(FIXTURE1, order_config=omit_cfg)["exit_code"], EXIT_OK)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "omit.json"
            p.write_text(json.dumps(omit_cfg), encoding="utf-8")
            rc, out, err = _run_cli_inproc(["fab-gates", str(FIXTURE1), "--order", str(p), "--format", "json"])
            self.assertEqual(rc, EXIT_OK, err)
            cli_ev = json.loads(out)["evaluated_params"]
            self.assertEqual(cli_ev["surface_finish_source"], "default_omitted_OSP")
            self.assertEqual(cli_ev["pcb_quantity"], 5)
            self.assertEqual(cli_ev["soldermask_color"], "green")
        mcp_omit, is_err, code = _call_mcp("check_fab_gates", {"project_path": str(FIXTURE1), "order_config": omit_cfg})
        self.assertFalse(is_err)
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(mcp_omit["evaluated_params"]["surface_finish_source"], "default_omitted_OSP")

        # 2) Explicit null semantics.
        self.assertIn("enig_area_pct", validate_order_config({"enig_area_pct": None}))
        self.assertIn("std_diff_fee_fen", validate_order_config({"std_diff_fee_fen": None}))

        null_sf = {"surface_finish": None, "full_reel_coupon_k": 0}
        aud_null_sf = audit_board(FIXTURE1, order_config=null_sf)
        self.assertEqual(aud_null_sf["exit_code"], EXIT_UNKNOWN)
        self.assertEqual(aud_null_sf["fab_gates"]["free_pcb_coupon_2026"]["status"], "needs_review")
        self.assertIn("SURFACE_FINISH_UNKNOWN", {f["code"] for f in aud_null_sf["fab_gates"]["free_pcb_coupon_2026"]["findings"]})

        # 3) Empty / whitespace strings.
        with tempfile.TemporaryDirectory() as td:
            for idx, review_cfg in enumerate((null_sf, {"surface_finish": "", "full_reel_coupon_k": 0}, {"surface_finish": "   ", "full_reel_coupon_k": 0})):
                with self.subTest(needs_review_cfg=review_cfg):
                    aud_r = audit_board(FIXTURE1, order_config=review_cfg)
                    self.assertEqual(aud_r["exit_code"], EXIT_UNKNOWN)
                    self.assertEqual(aud_r["fab_gates"]["free_pcb_coupon_2026"]["status"], "needs_review")

                    p = Path(td) / f"rev_{idx}.json"
                    p.write_text(json.dumps(review_cfg), encoding="utf-8")
                    rc, _, _ = _run_cli_inproc(["audit", str(FIXTURE1), "--order", str(p), "--format", "json"])
                    self.assertEqual(rc, EXIT_UNKNOWN)

                    _, is_err, code = _call_mcp("audit_board", {"project_path": str(FIXTURE1), "order_config": review_cfg, "format": "json"})
                    self.assertFalse(is_err)
                    self.assertEqual(code, EXIT_UNKNOWN)

            invalid_cfgs: list[tuple[dict[str, Any], list[str]]] = [
                ({"pcb_quantity": None}, ["order_config.pcb_quantity"]),
                ({"soldermask_color": None}, ["order_config.soldermask_color"]),
                ({"soldermask_color": ""}, ["order_config.soldermask_color"]),
                ({"material": " "}, ["order_config.material"]),
                ({"Surface_Finish": "HASL"}, ["order_config.Surface_Finish", "surface_finish"]),
                ({"SURFACE_FINISH": "HASL"}, ["order_config.SURFACE_FINISH", "surface_finish"]),
                ({"Surface_Finsh": "HASL"}, ["order_config.Surface_Finsh", "surface_finish"]),
                ({"pcb_quantty": 5}, ["order_config.pcb_quantty", "pcb_quantity"]),
                ({"unknown_xyz": 1}, ["order_config.unknown_xyz", "合法字段"]),
                ({"actual_quote": {"std_diff_fe_fen": 100}}, ["order_config.actual_quote.std_diff_fe_fen", "std_diff_fee_fen"]),
                ({"actual_quote": {"DATE": "2026-12-23"}}, ["order_config.actual_quote.DATE", "date"]),
                ({"zzz_bad": 1, "surface_finsh": "HASL"}, ["order_config.surface_finsh", "surface_finish", "order_config.zzz_bad"]),
            ]
            for idx, (bad_cfg, expected_tokens) in enumerate(invalid_cfgs):
                with self.subTest(bad_cfg=bad_cfg):
                    with self.assertRaises(ValueError) as ctx:
                        validate_order_config(bad_cfg)
                    msg = str(ctx.exception)
                    for tok in expected_tokens:
                        self.assertIn(tok, msg)

                    p = Path(td) / f"bad_{idx}.json"
                    p.write_text(json.dumps(bad_cfg), encoding="utf-8")
                    rc, _, err = _run_cli_inproc(["audit", str(FIXTURE1), "--order", str(p), "--format", "json"])
                    self.assertEqual(rc, EXIT_ERROR)
                    self.assertIn("输入错误", err)
                    for tok in expected_tokens:
                        self.assertIn(tok, err)

                    payload, is_err, code = _call_mcp("audit_board", {"project_path": str(FIXTURE1), "order_config": bad_cfg})
                    self.assertTrue(is_err)
                    self.assertEqual(code, EXIT_ERROR)
                    for tok in expected_tokens:
                        self.assertIn(tok, payload["error"])

    def test_non_string_keys_strict_false_and_existing_guards_preserved(self) -> None:
        # Non-string keys always rejected (top-level and nested actual_quote, even with strict=False).
        for strict in (True, False):
            with self.assertRaises(ValueError) as ctx_top:
                validate_order_config({123: "x"}, strict=strict)
            self.assertIn("order_config", str(ctx_top.exception))
            self.assertIn("123", str(ctx_top.exception))

            with self.assertRaises(ValueError) as ctx_aq:
                validate_order_config({"actual_quote": {456: 1}}, strict=strict)
            self.assertIn("order_config.actual_quote", str(ctx_aq.exception))
            self.assertIn("456", str(ctx_aq.exception))

        # strict=False tolerates unknown string keys while still enforcing known field types.
        out = validate_order_config({"surface_finish": "OSP", "custom_note": "ok"}, strict=False)
        self.assertEqual(out["custom_note"], "ok")
        with self.assertRaises(ValueError):
            validate_order_config({"pcb_quantity": True, "custom_note": "ok"}, strict=False)

        # Mutual exclusion & bool-as-int guards preserved.
        with self.assertRaises(ValueError):
            validate_order_config({"std_minus_eco_other_fen": 100, "std_minus_eco_other_yuan": "1.00"})
        with self.assertRaises(ValueError):
            validate_order_config({"std_diff_fee_fen": 100, "std_diff_fee_yuan": "1.00"})
        with self.assertRaises(ValueError):
            validate_order_config({"std_minus_eco_other_fen": 100, "std_diff_fee_fen": 50})
        with self.assertRaises(ValueError):
            validate_order_config({"full_reel_coupon_k": True})

        # Suggestion helper supports registered aliases on OrderFieldSpec (capped at 3).
        mini_schema = {
            "surface_finish": OrderFieldSpec("surface_finish", "str", "OSP", aliases=("finish_type",)),
        }
        self.assertEqual(_suggest_close_keys("FINISH_TYPE", mini_schema), ["surface_finish"])


if __name__ == "__main__":
    unittest.main()
