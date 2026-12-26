"""Regression closure suite for M2-GATE R2 findings N1-N8 (pure Python 3.12 stdlib)."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures"
SRC = ROOT / "src"
SCRIPTS = ROOT / "scripts"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from jlc_fabgate import EXIT_ERROR, EXIT_OK, EXIT_UNKNOWN
from jlc_fabgate.audit import audit_board
from jlc_fabgate.bom import load_catalog_overrides
from jlc_fabgate.catalog import OfflineCatalog
from jlc_fabgate.eval_harness import _lookup_rail_current, diff_gate_reports, evaluate_electrical_margins
from jlc_fabgate.guardrails import LDO_1117_RE, _extract_declared_rail_voltage, check_safety_guardrails
from jlc_fabgate.jlc_dfm_report import CANONICAL_ITEM_NAMES, parse_jlc_dfm_xlsx
from jlc_fabgate.parser import compute_dir_sha256, inspect_eprj3
from jlc_fabgate.validation import normalize_rail_map, validate_order_config
from refresh_showcase import comparison_board
from test_jlc_dfm_report import _build_xlsx, _default_pcb_items, _default_smt_items, _make_binding
from test_m1_fix4_diff_policy import _write_same_board
from test_m2_fix3a_contracts import _make_single_cap_eprj3

_DESKTOP_NE555_PCB = Path(r"c:\Users\overseas\Desktop\EDA\jlc_dfm_pcb_ne555_sample.xlsx")
_DESKTOP_NE555_SMT = Path(r"c:\Users\overseas\Desktop\EDA\jlc_dfm_smt_ne555_sample.xlsx")


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": str(SRC), "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", "jlc_fabgate.cli", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )


def _call_stdio_mcp_batch(calls: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    """Execute one or more tools/call requests against a real stdio MCP subprocess."""
    env = {**os.environ, "PYTHONPATH": str(SRC), "PYTHONDONTWRITEBYTECODE": "1"}
    frames = [
        {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
    ]
    for idx, (name, args) in enumerate(calls, start=1):
        frames.append(
            {
                "jsonrpc": "2.0",
                "id": idx,
                "method": "tools/call",
                "params": {"name": name, "arguments": args},
            }
        )
    payload = ("\n".join(json.dumps(f, ensure_ascii=False) for f in frames) + "\n").encode("utf-8")
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", "jlc_fabgate.mcp_server"],
        cwd=ROOT,
        input=payload,
        capture_output=True,
        env=env,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"stdio MCP exited with {proc.returncode}: stderr={proc.stderr.decode('utf-8', errors='replace')}"
        )
    lines = [ln for ln in proc.stdout.decode("utf-8").splitlines() if ln.strip()]
    if len(lines) != len(frames):
        raise AssertionError(f"Expected {len(frames)} MCP responses, got {len(lines)}: {lines!r}")
    responses = [json.loads(ln) for ln in lines]
    return [r["result"] for r in responses[1:]]


def _assert_not_comparable_cleared(
    tc: unittest.TestCase,
    diff: dict[str, Any],
    expected_reason: str,
) -> None:
    tc.assertEqual(diff["verdict"], "not_comparable", diff)
    tc.assertFalse(diff["comparable"])
    tc.assertIn(expected_reason, diff["incomparable_reasons"])
    ad = diff["actions_delta"]
    tc.assertEqual(ad["resolved_count"], 0)
    tc.assertEqual(ad["resolved"], [])
    tc.assertEqual(ad["remaining"], [])
    tc.assertEqual(ad["newly_introduced"], [])
    for prio_info in ad["by_priority"].values():
        tc.assertIsNone(prio_info["delta"])
    dd = diff["dfm_delta"]
    tc.assertIsNone(dd["fail_count"]["delta"])
    tc.assertIsNone(dd["warn_count"]["delta"])
    tc.assertIsNone(dd["pass_count"]["delta"])
    tc.assertIsNone(dd["min_edge_clearance_mm"]["delta_mm"])
    for chk in dd["checks"].values():
        tc.assertIsNone(chk["changed"])
    cd = diff["cost_delta_fen"]
    tc.assertIsNone(cd["eco_subtotal_delta_fen"])
    tc.assertIsNone(cd["eco_after_safe_swap_delta_fen"])
    tc.assertIsNone(cd["total_safe_saving_delta_fen"])


def _bound_audit(
    proj: Path,
    order_cfg: dict[str, Any],
    xlsx_path: Path,
    kind: str,
    items: list[list[str]],
    **xlsx_kw: Any,
) -> dict[str, Any]:
    base = audit_board(proj, order_config=order_cfg)
    f_path, f_sha = _build_xlsx(xlsx_path, kind=kind, items=items, **xlsx_kw)
    manifest = _make_binding(
        base["readonly_sha256"],
        [{"report_type": kind, "sha256": f_sha}],
        board_identity=base["board_identity"],
        order_config_sha256=base["evaluation_context"]["order_config_sha256"],
    )
    return audit_board(proj, order_config=order_cfg, jlc_dfm_reports=[f_path], jlc_dfm_binding=manifest)


class M2Fix4R2ClosureTest(unittest.TestCase):
    """Verify full closure of M2-GATE R2 findings N1 through N8."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.f1 = FIXTURES / "fixture1_small_2layer"
        cls.f6 = FIXTURES / "fixture6_dfm_geometry_traps"
        cls.order_eco = json.loads((FIXTURES / "order_eco.json").read_text(encoding="utf-8"))
        cls.order_trap = json.loads((FIXTURES / "order_dfm_trap.json").read_text(encoding="utf-8"))
        cls._fixture_shas_before = {
            "f1": compute_dir_sha256(cls.f1),
            "f6": compute_dir_sha256(cls.f6),
        }
        cls._desktop_shas_before = {
            str(p): _file_sha256(p) for p in (_DESKTOP_NE555_PCB, _DESKTOP_NE555_SMT) if p.is_file()
        }

    @classmethod
    def tearDownClass(cls) -> None:
        assert compute_dir_sha256(cls.f1) == cls._fixture_shas_before["f1"], "fixture1 modified!"
        assert compute_dir_sha256(cls.f6) == cls._fixture_shas_before["f6"], "fixture6 modified!"
        for p_str, old_sha in cls._desktop_shas_before.items():
            assert _file_sha256(Path(p_str)) == old_sha, f"desktop sample modified: {p_str}"

    # ------------------------------------------------------------------
    # N1: Rail map normalization, conflict rejection, same-input consistency
    # ------------------------------------------------------------------
    def test_n1_rail_conflicts_dedupe_and_same_input_consistency(self) -> None:
        # Direct helper checks (insertion-order independence)
        self.assertEqual(
            normalize_rail_map({" rail_a ": -0.0, "RAIL_A": 0}, field_name="rail_voltages"),
            {"RAIL_A": 0.0},
        )
        self.assertEqual(
            normalize_rail_map({"rail_a": 12, "RAIL_A": 12.0}, field_name="rail_voltages"),
            {"RAIL_A": 12.0},
        )
        self.assertEqual(
            normalize_rail_map({"vdd": 1.5, " VDD ": 1.5}, field_name="rail_currents_a", non_negative=True),
            {"VDD": 1.5},
        )
        with self.assertRaises(ValueError):
            normalize_rail_map({"vdd": -0.1}, field_name="rail_currents_a", non_negative=True)
        for bad_raw in ({"rail_a": 12, "Rail_A": 1}, {"Rail_A": 1, "rail_a": 12}):
            with self.assertRaises(ValueError) as ctx_v:
                _extract_declared_rail_voltage("RAIL_A", bad_raw)
            msg_v = str(ctx_v.exception)
            self.assertIn("RAIL_A", msg_v)
            self.assertIn("rail_a", msg_v)
            self.assertIn("Rail_A", msg_v)
            self.assertIn("12", msg_v)
            self.assertIn("1", msg_v)
            with self.assertRaises(ValueError) as ctx_c:
                _lookup_rail_current("RAIL_A", bad_raw)
            self.assertIn("RAIL_A", str(ctx_c.exception))

        self.assertEqual(_extract_declared_rail_voltage("RAIL_A", {"rail_a": 5, "RAIL_A": 5.0}), 5.0)
        self.assertEqual(_lookup_rail_current("RAIL_A", {"rail_a": 0.5, " RAIL_A ": 0.5}), 0.5)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cap_proj = _make_single_cap_eprj3(tmp / "cap", lcsc="C1525", net1="RAIL_A", net2="GND")

            # Conflicting rail_voltages (3 variants) & rail_currents_a across Core / CLI / stdio-MCP
            conflicts = [
                ("rv_fwd", "rail_voltages", {"rail_a": 12, "Rail_A": 1}, ("RAIL_A", "rail_a", "Rail_A", "12", "1")),
                ("rv_rev", "rail_voltages", {"Rail_A": 1, "rail_a": 12}, ("RAIL_A", "Rail_A", "rail_a", "1", "12")),
                ("rv_ws", "rail_voltages", {" rail_a ": 12, "RAIL_A": 1}, ("RAIL_A", " rail_a ", "RAIL_A", "12", "1")),
                ("rc_fwd", "rail_currents_a", {"rail_a": 0.5, "Rail_A": 1.5}, ("RAIL_A", "rail_a", "Rail_A", "0.5", "1.5")),
                ("rc_rev", "rail_currents_a", {"Rail_A": 1.5, "rail_a": 0.5}, ("RAIL_A", "Rail_A", "rail_a", "1.5", "0.5")),
            ]
            mcp_calls: list[tuple[str, dict[str, Any]]] = []
            for label, field, bad_map, tokens in conflicts:
                cfg = {**self.order_eco, field: bad_map}
                with self.assertRaises(ValueError, msg=label) as ctx:
                    audit_board(cap_proj, order_config=cfg)
                err_txt = str(ctx.exception)
                for tok in tokens:
                    self.assertIn(tok, err_txt, f"{label}: missing {tok!r} in {err_txt!r}")

                cfg_path = tmp / f"{label}.json"
                cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
                proc = _run_cli("audit", str(cap_proj), "--order", str(cfg_path), "--format", "json")
                self.assertEqual(proc.returncode, EXIT_ERROR, f"{label}: {proc.stderr}")
                self.assertNotIn("Traceback", proc.stderr)
                for tok in tokens:
                    self.assertIn(tok, proc.stderr + proc.stdout, f"{label} CLI")

                mcp_calls.append(("audit_board", {"project_path": str(cap_proj), "order_config": cfg}))

            mcp_results = _call_stdio_mcp_batch(mcp_calls)
            for (label, _field, _bad_map, tokens), res in zip(conflicts, mcp_results):
                self.assertTrue(res["isError"], label)
                self.assertEqual(res["_meta"]["exit_code"], EXIT_ERROR, label)
                txt = res["content"][0]["text"]
                for tok in tokens:
                    self.assertIn(tok, txt, f"{label} MCP")

            # Identical normalized variants produce exact same order_config_sha256 & full JSON
            r_eq1 = audit_board(cap_proj, order_config={**self.order_eco, "rail_voltages": {"rail_a": 12, "RAIL_A": 12.0}})
            r_eq2 = audit_board(cap_proj, order_config={**self.order_eco, "rail_voltages": {"RAIL_A": 12, " rail_a ": 12}})
            self.assertEqual(r_eq1["evaluation_context"]["order_config_sha256"], r_eq2["evaluation_context"]["order_config_sha256"])
            self.assertEqual(r_eq1, r_eq2)

            # Conflict-free bipolar positive control (+5V / -5V / GND)
            bipolar_proj = _make_single_cap_eprj3(tmp / "bipolar", lcsc="C1525", net1="+5V", net2="-5V")
            r_bip = audit_board(
                bipolar_proj,
                order_config={**self.order_eco, "rail_voltages": {"+5V": 5.0, "-5V": -5.0, "GND": 0.0}},
            )
            self.assertEqual(r_bip["exit_code"], EXIT_UNKNOWN)
            self.assertEqual(r_bip["guardrails"]["items"][0]["rail_voltage_v"], 10.0)

            # Same version/schema/board/readonly_sha256/context with conflicting business outcomes -> not_comparable
            r_high = audit_board(cap_proj, order_config={**self.order_eco, "rail_voltages": {"RAIL_A": 12}})
            r_low = audit_board(cap_proj, order_config={**self.order_eco, "rail_voltages": {"RAIL_A": 1}})
            r_low_same_ctx = copy.deepcopy(r_low)
            r_low_same_ctx["evaluation_context"] = copy.deepcopy(r_high["evaluation_context"])

            for mode in ("revision", "cross_project"):
                for a, b in ((r_high, r_low_same_ctx), (r_low_same_ctx, r_high)):
                    d = diff_gate_reports(a, b, comparison_mode=mode)
                    _assert_not_comparable_cleared(self, d, "same_input_conflicting_reports")

            # Copy-only wording change still judged unchanged
            r_wording = copy.deepcopy(r_high)
            r_wording["gate_decision"]["review_reasons"][0]["message"] += "（仅文案调整）"
            r_wording["agent_actions"][0]["summary"] += "（仅文案调整）"
            d_word = diff_gate_reports(r_high, r_wording)
            self.assertEqual(d_word["verdict"], "unchanged")

            # Context-changed pair keeps existing attribution behavior (not same_input_conflicting_reports)
            d_ctx = diff_gate_reports(r_high, r_low)
            self.assertEqual(d_ctx["verdict"], "context_changed_not_attributed")

            # Legacy v1.1 weak-match behavior remains intact
            legacy_a = {
                "tool": "jlc-fabgate",
                "version": "1.1.0",
                "exit_code": 2,
                "status": "needs_attention",
                "readonly_sha256_verified": True,
                "inspection": {"project_name": "LegacyProj", "selected_board": {"pcb_title": "Main"}},
                "agent_actions": [{"action_id": "A1", "priority": "P0_BLOCKER", "rule_code": "R1", "pillar": "pcb_dfm", "summary": "s"}],
            }
            legacy_b = {
                "tool": "jlc-fabgate",
                "version": "1.1.0",
                "exit_code": 0,
                "status": "ok",
                "readonly_sha256_verified": True,
                "inspection": {"project_name": "LegacyProj", "selected_board": {"pcb_title": "Main"}},
                "agent_actions": [],
            }
            d_leg = diff_gate_reports(legacy_a, legacy_b)
            self.assertEqual(d_leg["identity_confidence"], "weak")
            self.assertEqual(d_leg["verdict"], "improved_to_pass")

    # ------------------------------------------------------------------
    # N2: Full v1.0.5 item checklist & empty actual value rejection
    # ------------------------------------------------------------------
    def test_n2_full_item_checklist_and_no_empty_actual_values(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            base = audit_board(self.f1, order_config=self.order_eco)
            order_path = tmp / "order.json"
            order_path.write_text(json.dumps(self.order_eco, ensure_ascii=False), encoding="utf-8")

            pcb_bad_name = _default_pcb_items(dims="50.00x40.00mm")
            pcb_bad_name[12][1] = "无关项"
            smt_bad_name = _default_smt_items(dims="50.00x40.00mm")
            smt_bad_name[5][1] = "无关项"
            pcb_empty_thick = _default_pcb_items(dims="50.00x40.00mm")
            pcb_empty_thick[3][3] = ""
            pcb_empty_spacing = _default_pcb_items(dims="50.00x40.00mm")
            pcb_empty_spacing[12][3] = "   "
            pcb_swapped_names = _default_pcb_items(dims="50.00x40.00mm")
            pcb_swapped_names[11][1], pcb_swapped_names[12][1] = pcb_swapped_names[12][1], pcb_swapped_names[11][1]
            pcb_unparse_thick = _default_pcb_items(dims="50.00x40.00mm", thickness="未知")
            pcb_empty_mat = _default_pcb_items(dims="50.00x40.00mm", material="")

            bad_cases = [
                ("pcb_irrelevant_item13", "pcb", pcb_bad_name),
                ("smt_irrelevant_item6", "smt", smt_bad_name),
                ("pcb_empty_thickness_actual", "pcb", pcb_empty_thick),
                ("pcb_empty_spacing_actual", "pcb", pcb_empty_spacing),
                ("pcb_swapped_item_names", "pcb", pcb_swapped_names),
                ("pcb_unparseable_thickness_with_meta", "pcb", pcb_unparse_thick),
                ("pcb_empty_material_actual", "pcb", pcb_empty_mat),
            ]
            mcp_calls: list[tuple[str, dict[str, Any]]] = []
            for label, kind, rows in bad_cases:
                xp, xsha = _build_xlsx(tmp / f"{label}.xlsx", kind=kind, items=rows)
                with self.assertRaises(ValueError, msg=label):
                    parse_jlc_dfm_xlsx(xp)
                manifest = _make_binding(
                    base["readonly_sha256"],
                    [{"report_type": kind, "sha256": xsha}],
                    board_identity=base["board_identity"],
                    order_config_sha256=base["evaluation_context"]["order_config_sha256"],
                )
                mp = tmp / f"{label}_bind.json"
                mp.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
                proc = _run_cli(
                    "audit", str(self.f1), "--order", str(order_path),
                    "--jlc-dfm-report", str(xp), "--jlc-dfm-binding", str(mp), "--format", "json",
                )
                self.assertEqual(proc.returncode, EXIT_ERROR, f"{label}: {proc.stderr}")
                self.assertNotIn("Traceback", proc.stderr)
                mcp_calls.append((
                    "audit_board",
                    {"project_path": str(self.f1), "order_config": self.order_eco,
                     "jlc_dfm_reports": [str(xp)], "jlc_dfm_binding": manifest},
                ))
            for (label, _kind, _rows), res in zip(bad_cases, _call_stdio_mcp_batch(mcp_calls)):
                self.assertTrue(res["isError"], label)
                self.assertEqual(res["_meta"]["exit_code"], EXIT_ERROR, label)

            # Shuffled rows with matching ID->name and gentle full-width/space normalization pass
            pcb_shuffled = list(reversed(_default_pcb_items(dims="50.00x40.00mm")))
            pcb_shuffled[4][1] = "焊盘 ／ 过孔到线间距"
            xp_shuf, _ = _build_xlsx(tmp / "pcb_shuffled.xlsx", kind="pcb", items=pcb_shuffled)
            parsed_shuf = parse_jlc_dfm_xlsx(xp_shuf)
            self.assertEqual(parsed_shuf["item_count"], len(CANONICAL_ITEM_NAMES["pcb"]))

            # Explicit placeholders + unknown dims triggering missing_data -> binding_mismatch (exit 2)
            res_unknown_dim = _bound_audit(
                self.f1, self.order_eco, tmp / "pcb_unknown_dim.xlsx", "pcb",
                _default_pcb_items(dims="未知"),
            )
            self.assertEqual(res_unknown_dim["jlc_dfm_reports"]["binding_status"], "binding_mismatch")
            self.assertEqual(res_unknown_dim["exit_code"], EXIT_UNKNOWN)

        # Read-only parse positive control on real desktop NE555 xlsx samples (if present)
        for sample_path, exp_type, exp_count in (
            (_DESKTOP_NE555_PCB, "pcb", 18),
            (_DESKTOP_NE555_SMT, "smt", 7),
        ):
            if sample_path.is_file():
                parsed = parse_jlc_dfm_xlsx(sample_path)
                self.assertEqual(parsed["report_type"], exp_type)
                self.assertEqual(parsed["item_count"], exp_count)
                self.assertEqual(parsed["result_status"], "pass")

    # ------------------------------------------------------------------
    # N3: Official report labels, metadata, indices & cross-check consistency
    # ------------------------------------------------------------------
    def test_n3_official_report_internal_and_crosscheck_consistency(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            v1 = _write_same_board(tmp / "v1", height_mm=40.0, width_mm=50.0)
            v2 = _write_same_board(tmp / "v2", height_mm=41.0, width_mm=50.0)
            err_rows = _default_smt_items(dims="50x40mm")
            err_rows[5][3:] = ["0.2mm", "错误"]
            rep_a = _bound_audit(
                v1, self.order_eco, tmp / "a.xlsx", "smt", err_rows,
                result_label="不通过", error_count=1, violations=[["1", "(2,3)", "间距"]],
            )
            rep_b = _bound_audit(
                v2, self.order_eco, tmp / "b.xlsx", "smt", _default_smt_items(dims="50x41mm"),
            )

            # Positive control: legitimate re-exported green table on revised board
            ctrl = diff_gate_reports(rep_a, rep_b)
            self.assertEqual(ctrl["revision_attribution_reason"], "reexported_bound_evidence")
            self.assertEqual(ctrl["verdict"], "improved_to_pass")
            self.assertEqual(ctrl["actions_delta"]["resolved_count"], 1)

            def _tamper_label(r: dict[str, Any]) -> None:
                r["jlc_dfm_reports"]["reports"][0]["items"][5]["result_label"] = "错误"

            def _tamper_meta(r: dict[str, Any]) -> None:
                r["jlc_dfm_reports"]["reports"][0]["metadata"]["检查结果"] = "不通过"
                r["jlc_dfm_reports"]["reports"][0]["metadata"]["错误数量"] = "1"

            def _tamper_index(r: dict[str, Any]) -> None:
                r["jlc_dfm_reports"]["reports"][0]["items"][5]["index"] = "88"

            def _tamper_layers(r: dict[str, Any]) -> None:
                r["jlc_dfm_reports"]["reports"][0]["layers_count"] = 4

            pa = tmp / "rep_a.json"
            pa.write_text(json.dumps(rep_a, ensure_ascii=False), encoding="utf-8")

            mcp_calls: list[tuple[str, dict[str, Any]]] = []
            mcp_tags: list[tuple[str, str, str]] = []
            for tag, fn in (
                ("item_result_label", _tamper_label),
                ("metadata_fail_err1", _tamper_meta),
                ("item_index_88", _tamper_index),
                ("layers_count_4", _tamper_layers),
            ):
                bad = copy.deepcopy(rep_b)
                fn(bad)
                pb = tmp / f"bad_{tag}.json"
                pb.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
                for mode in ("revision", "cross_project"):
                    for direction, left, right, lp, rp in (
                        ("fwd", rep_a, bad, pa, pb),
                        ("rev", bad, rep_a, pb, pa),
                    ):
                        d_core = diff_gate_reports(left, right, comparison_mode=mode)
                        _assert_not_comparable_cleared(self, d_core, "report_internal_inconsistency")

                        proc = _run_cli("diff", str(lp), str(rp), "--mode", mode, "--format", "json")
                        self.assertEqual(proc.returncode, EXIT_OK, f"{tag}/{mode}/{direction}: {proc.stderr}")
                        d_cli = json.loads(proc.stdout)
                        _assert_not_comparable_cleared(self, d_cli, "report_internal_inconsistency")

                        mcp_tags.append((tag, mode, direction))
                        mcp_calls.append(("diff_gate_reports", {"before_report": left, "after_report": right, "comparison_mode": mode}))

            for (tag, mode, direction), res in zip(mcp_tags, _call_stdio_mcp_batch(mcp_calls)):
                self.assertFalse(res["isError"], f"{tag}/{mode}/{direction}")
                d_mcp = json.loads(res["content"][0]["text"])
                _assert_not_comparable_cleared(self, d_mcp, "report_internal_inconsistency")

    # ------------------------------------------------------------------
    # N4: pcb_dfm.checks[].findings & agent_actions blocker consistency
    # ------------------------------------------------------------------
    def test_n4_findings_and_agent_actions_blocker_consistency(self) -> None:
        base_f6 = audit_board(self.f6, order_config=self.order_trap)
        self.assertEqual(base_f6["pcb_dfm"]["summary"]["fail_count"], 4)

        def _n4a_drop_p0(r: dict[str, Any]) -> None:
            r["agent_actions"] = [a for a in r["agent_actions"] if a["priority"] != "P0_BLOCKER"]

        def _n4b_fake_pass(r: dict[str, Any]) -> None:
            for ch in r["pcb_dfm"]["checks"][:4]:
                ch["status"] = "PASS"
            r["pcb_dfm"]["status"] = "PASS"
            r["pcb_dfm"]["summary"].update(fail_count=0, pass_count=5)
            r["gate_decision"]["blocking_reasons"] = []

        def _drop_gr_review(r: dict[str, Any]) -> None:
            r["agent_actions"] = [
                a for a in r["agent_actions"]
                if not (a["pillar"] == "guardrails" and a["rule_code"] == "GUARDRAIL_NEEDS_REVIEW")
            ]

        def _drop_gr_blocked(r: dict[str, Any]) -> None:
            r["agent_actions"] = [
                a for a in r["agent_actions"]
                if not (a["pillar"] == "guardrails" and a["rule_code"] == "GUARDRAIL_BLOCKED")
            ]

        def _add_unknown_p0(r: dict[str, Any]) -> None:
            r["agent_actions"].append(
                {
                    "action_id": "FAKE-P0-999",
                    "priority": "P0_BLOCKER",
                    "rule_code": "UNKNOWN_P0",
                    "pillar": "bom_cost",
                    "summary": "fake blocker",
                }
            )

        def _drop_jlc_err_p0(r: dict[str, Any]) -> None:
            r["agent_actions"] = [
                a for a in r["agent_actions"]
                if not (a["pillar"] == "jlc_dfm_reports" and a["rule_code"] == "JLC_DFM_OFFICIAL_ERROR")
            ]

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cap_proj = _make_single_cap_eprj3(tmp / "cap_rev", lcsc="C1525", net1="+12V", net2="GND")
            base_gr = audit_board(cap_proj, order_config=self.order_eco)
            self.assertGreater(base_gr["guardrails"]["summary"]["needs_review_count"], 0)
            base_f4 = audit_board(FIXTURES / "fixture4_safety_guardrails", order_config=self.order_eco)
            self.assertGreater(base_f4["guardrails"]["summary"]["blocked_count"], 0)

            err_items = _default_smt_items(dims="50x40mm")
            err_items[5][3:] = ["0.2mm", "错误"]
            base_jlc = _bound_audit(
                self.f1, self.order_eco, tmp / "jlc_err.xlsx", "smt", err_items,
                result_label="不通过", error_count=1, violations=[["1", "(2,3)", "间距"]],
            )

            cases = [
                ("N4a_drop_p0", base_f6, _n4a_drop_p0),
                ("N4b_fake_pass", base_f6, _n4b_fake_pass),
                ("drop_gr_review", base_gr, _drop_gr_review),
                ("drop_gr_blocked", base_f4, _drop_gr_blocked),
                ("add_unknown_p0", base_f6, _add_unknown_p0),
                ("drop_jlc_err_p0", base_jlc, _drop_jlc_err_p0),
            ]
            mcp_calls: list[tuple[str, dict[str, Any]]] = []
            mcp_meta: list[str] = []
            for label, orig, mutator in cases:
                bad = copy.deepcopy(orig)
                mutator(bad)
                po = tmp / f"{label}_orig.json"
                pb = tmp / f"{label}_bad.json"
                po.write_text(json.dumps(orig, ensure_ascii=False), encoding="utf-8")
                pb.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
                for mode in ("revision", "cross_project"):
                    for direction, left, right, lp, rp in (
                        ("fwd", orig, bad, po, pb),
                        ("rev", bad, orig, pb, po),
                    ):
                        _assert_not_comparable_cleared(
                            self,
                            diff_gate_reports(left, right, comparison_mode=mode),
                            "report_internal_inconsistency",
                        )
                        proc = _run_cli("diff", str(lp), str(rp), "--mode", mode, "--format", "json")
                        self.assertEqual(proc.returncode, EXIT_OK, f"{label}/{mode}/{direction}: {proc.stderr}")
                        _assert_not_comparable_cleared(
                            self, json.loads(proc.stdout), "report_internal_inconsistency"
                        )
                        mcp_meta.append(f"{label}/{mode}/{direction}")
                        mcp_calls.append(("diff_gate_reports", {"before_report": left, "after_report": right, "comparison_mode": mode}))

            for desc, res in zip(mcp_meta, _call_stdio_mcp_batch(mcp_calls)):
                self.assertFalse(res["isError"], desc)
                _assert_not_comparable_cleared(
                    self, json.loads(res["content"][0]["text"]), "report_internal_inconsistency"
                )

            # Positive controls: real board edit (comparison_board) & wording-only change
            revised_f6 = comparison_board(self.f6, self.order_trap)
            d_real = diff_gate_reports(base_f6, revised_f6)
            self.assertEqual(d_real["verdict"], "improved_still_blocked")
            self.assertEqual(d_real["actions_delta"]["resolved_count"], 10)
            self.assertEqual(d_real["dfm_delta"]["fail_count"]["delta"], -4)

            worded = copy.deepcopy(base_f6)
            worded["agent_actions"][0]["summary"] += "（仅文案调整）"
            worded["gate_decision"]["blocking_reasons"][0]["message"] += "（仅文案调整）"
            self.assertEqual(diff_gate_reports(base_f6, worded)["verdict"], "unchanged")

    # ------------------------------------------------------------------
    # N5: bom_cost.summary non-negative totals & arithmetic conservation
    # ------------------------------------------------------------------
    def test_n5_bom_cost_non_negative_and_conservation(self) -> None:
        base = audit_board(self.f1, order_config=self.order_eco)
        mutations = [
            ("neg_subtotal", {"eco_subtotal_fen": -999}),
            ("neg_safe_saving", {"total_safe_saving_fen": -100}),
            ("bad_safe_arith", {"eco_after_safe_swap_fen": base["bom_cost"]["summary"]["eco_subtotal_fen"] + 1}),
            ("bad_cond_arith", {"conditional_saving_fen": 999}),
        ]
        for label, patch in mutations:
            bad = copy.deepcopy(base)
            bad["bom_cost"]["summary"].update(patch)
            for mode in ("revision", "cross_project"):
                for left, right in ((base, bad), (bad, base)):
                    d = diff_gate_reports(left, right, comparison_mode=mode)
                    _assert_not_comparable_cleared(self, d, "report_internal_inconsistency")

        # Legal signed cross_tier_net_fen < 0 remains accepted
        signed_res = audit_board(self.f1, order_config={**self.order_eco, "std_diff_fee_fen": 1200})
        self.assertEqual(signed_res["bom_cost"]["summary"]["cross_tier_net_fen"], -14600)
        self.assertEqual(diff_gate_reports(signed_res, signed_res)["verdict"], "unchanged")

    # ------------------------------------------------------------------
    # N6: JSON key line numbers & CSV line 1 header errors
    # ------------------------------------------------------------------
    def test_n6_catalog_override_exact_line_numbers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            j_fwd = tmp / "fwd.json"
            j_fwd.write_bytes(b'\xef\xbb\xbf{\r\n  "c60490": "basic",\r\n  "C60490": "extended"\r\n}\r\n')
            j_rev = tmp / "rev.json"
            j_rev.write_bytes(b'\xef\xbb\xbf{\r\n  "C60490": "extended",\r\n  "c60490": "basic"\r\n}\r\n')
            for path in (j_fwd, j_rev):
                with self.assertRaises(ValueError) as ctx:
                    load_catalog_overrides(path)
                msg = str(ctx.exception)
                self.assertIn("第 2 行", msg)
                self.assertIn("第 3 行", msg)
                self.assertIn("C60490", msg)
                proc = _run_cli("bom-cost", str(self.f1), "--override", str(path))
                self.assertEqual(proc.returncode, EXIT_ERROR)
                self.assertIn("第 2 行", proc.stderr)
                self.assertIn("第 3 行", proc.stderr)

            j_empty = tmp / "empty_key.json"
            j_empty.write_bytes(b'\xef\xbb\xbf{\r\n  "C1525": "basic",\r\n  "   ": "extended"\r\n}\r\n')
            with self.assertRaises(ValueError) as ctx_empty:
                load_catalog_overrides(j_empty)
            self.assertIn("第 3 行", str(ctx_empty.exception))

            j_dedupe = tmp / "dedupe.json"
            j_dedupe.write_bytes(b'\xef\xbb\xbf{\r\n  "c60490": "BASIC",\r\n  " C60490 ": "basic"\r\n}\r\n')
            self.assertEqual(load_catalog_overrides(j_dedupe), {"C60490": "basic"})

            csv_cases = [
                ("empty.csv", b""),
                ("zh_hdr.csv", b"\xef\xbb\xbf\xe6\x96\x99\xe5\x8f\xb7,\xe5\xba\x93\xe5\x88\xab\r\nC1525,basic\r\n"),
                ("dup_hdr.csv", b"lcsc,LCSC,library\r\nC1525,C1525,basic\r\n"),
                ("blank_col.csv", b"lcsc,,library\r\nC1525,,basic\r\n"),
            ]
            for name, raw in csv_cases:
                cp = tmp / name
                cp.write_bytes(raw)
                with self.assertRaises(ValueError, msg=name) as ctx_csv:
                    load_catalog_overrides(cp)
                self.assertIn("第 1 行", str(ctx_csv.exception), name)
                proc = _run_cli("bom-cost", str(self.f1), "--override", str(cp))
                self.assertEqual(proc.returncode, EXIT_ERROR, name)
                self.assertIn("第 1 行", proc.stderr, name)

            mcp_res = _call_stdio_mcp_batch(
                [
                    ("analyze_bom_cost", {"project_path": str(self.f1), "override_path": str(j_fwd)}),
                    ("analyze_bom_cost", {"project_path": str(self.f1), "override_path": str(j_rev)}),
                ]
            )
            for res in mcp_res:
                self.assertTrue(res["isError"])
                self.assertEqual(res["_meta"]["exit_code"], EXIT_ERROR)
                self.assertIn("第 2 行", res["content"][0]["text"])
                self.assertIn("第 3 行", res["content"][0]["text"])

    # ------------------------------------------------------------------
    # N7: EM-05 capacitor derating supports negative-to-GND and dual-negative rails
    # ------------------------------------------------------------------
    def test_n7_em05_negative_and_dual_negative_rails(self) -> None:
        with OfflineCatalog() as cat, tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cases = [
                ("neg12_gnd", "-12V", "GND", "warn", 12.0, round(16.0 / 12.0, 3)),
                ("neg12_neg5", "-12V", "-5V", "pass", 7.0, round(16.0 / 7.0, 3)),
            ]
            for label, n1, n2, exp_st, exp_v, exp_ratio in cases:
                proj = _make_single_cap_eprj3(tmp / label, lcsc="C1525", net1=n1, net2=n2)
                em = evaluate_electrical_margins(inspect_eprj3(proj), catalog=cat)
                em05 = next(c for c in em["checks"] if c["check_id"] == "EM-05")
                self.assertEqual(em05["status"], exp_st, label)
                it = em05["details"]["items"][0]
                self.assertEqual(it["rail_v"], exp_v)
                self.assertEqual(it["derating_ratio"], exp_ratio)

            proj_gnd_unk = _make_single_cap_eprj3(tmp / "gnd_unk", lcsc="C1525", net1="GND", net2="SIG_UNKNOWN")
            em_gu = evaluate_electrical_margins(inspect_eprj3(proj_gnd_unk), catalog=cat)
            em05_gu = next(c for c in em_gu["checks"] if c["check_id"] == "EM-05")
            self.assertEqual(em05_gu["status"], "skipped_missing_input")
            self.assertEqual(em05_gu["details"]["skipped_missing_rail_count"], 1)

            proj_neg_unk = _make_single_cap_eprj3(tmp / "neg_unk", lcsc="C1525", net1="-12V", net2="SIG_UNKNOWN")
            em_nu = evaluate_electrical_margins(inspect_eprj3(proj_neg_unk), catalog=cat)
            em05_nu = next(c for c in em_nu["checks"] if c["check_id"] == "EM-05")
            self.assertEqual(em05_nu["status"], "skipped_missing_input")
            self.assertEqual(em05_nu["details"]["skipped_missing_voltage_count"], 1)
            self.assertEqual(len(em05_nu["details"]["skipped_items"]), 1)

    # ------------------------------------------------------------------
    # N8: LDO_1117_RE left/right alphanumeric boundaries
    # ------------------------------------------------------------------
    def test_n8_ldo_1117_regex_boundaries(self) -> None:
        for hit in ("AMS1117-3.3", "AMS1117CD-3.3", "LM-1117-3.3", "NCP1117ST33T3G", "LD1117V33", "AZ1117IH-3.3"):
            with self.subTest(hit=hit):
                self.assertIsNotNone(LDO_1117_RE.search(hit))
        for miss in ("LM-11170", "AMS11175", "TLV1117LV33", "LT1117"):
            with self.subTest(miss=miss):
                self.assertIsNone(LDO_1117_RE.search(miss))

        with OfflineCatalog() as cat:
            for dev_name, should_trigger in (
                ("LM-11170", False),
                ("AMS11175", False),
                ("LM-1117-3.3", True),
                ("NCP1117ST33T3G", True),
                ("TLV1117LV33", False),
                ("LT1117", False),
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
                                "lcsc": "C7198",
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
                                {"designator": "C_OUT", "device_name": "C7198", "pin_number": "1", "pin_name": "1"},
                            ]
                        },
                    }
                    res = check_safety_guardrails(board, cat)
                    codes = {r["code"] for r in res["items"][0]["reasons"]}
                    if should_trigger:
                        self.assertIn("LDO_1117_LOW_ESR_OSCILLATION", codes)
                    else:
                        self.assertNotIn("LDO_1117_LOW_ESR_OSCILLATION", codes)


if __name__ == "__main__":
    unittest.main()
