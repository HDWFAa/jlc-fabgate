"""Regression tests for M1-fix2 invariants (Codex P1-01 ~ P1-05).

Covers:
- P1-01: Unrounded board outline dimensions used across all thresholds, non-contradictory
  formatting, raw/display exposure in inspection.geometry, and Core/CLI/MCP parity.
- P1-05: Context-independent exact Decimal/str yuan-to-fen conversion shared by
  validation.parse_yuan_to_fen and cost.parse_yuan, plus identical order_config_sha256.
- P1-02: Identity source completeness (inspection / selected_board) for 1.2+ reports and
  reports carrying board_identity, in both revision and cross_project modes, plus legacy
  v1.1 inspection_fallback compatibility.
- P1-03: Internal consistency checks across top-level status/exit_code, gate_decision,
  pcb_dfm, fab_gates, agent_actions, inspection, and readonly_sha256_verified, while
  preserving genuine E01 fatal priority.
- P1-04: evaluation_context completeness and field validity checks (distinguishing missing
  override_sha256 key from explicit null), strict type-change disclosure, and Markdown sync.

All synthetic .eprj3 projects are created inside TemporaryDirectory(); repo fixtures are read-only.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
SCRIPTS = ROOT / "scripts"
FIXTURES = ROOT / "fixtures"
for _p in (str(SRC), str(SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import generate_fixtures as gf  # noqa: E402
from jlc_fabgate import EXIT_ERROR, EXIT_OK, EXIT_UNKNOWN  # noqa: E402
from jlc_fabgate.audit import REPORT_SCHEMA_VERSION, audit_board, render_audit_markdown  # noqa: E402
from jlc_fabgate.cost import parse_yuan  # noqa: E402
from jlc_fabgate.eval_harness import diff_gate_reports, render_diff_markdown  # noqa: E402
from jlc_fabgate.parser import MIL_TO_MM, compute_dir_sha256, inspect_eprj3  # noqa: E402
from jlc_fabgate.rules import check_fab_gates  # noqa: E402
from jlc_fabgate.validation import parse_yuan_to_fen, validate_order_config  # noqa: E402

FIXTURE1 = FIXTURES / "fixture1_small_2layer"
FIXTURE6 = FIXTURES / "fixture6_dfm_geometry_traps"
ORDER_ECO = json.loads((FIXTURES / "order_eco.json").read_text(encoding="utf-8"))
ORDER_DFM_TRAP = json.loads((FIXTURES / "order_dfm_trap.json").read_text(encoding="utf-8"))

_CONSISTENT_MD_TEXT = "一致（5 项核心哈希与版本均相等）"
_CTX_REQUIRED_FIELDS = (
    "rules_version",
    "rules_sha256",
    "catalog_snapshot_sha256",
    "order_config_sha256",
)
_CTX_ALL_FIELDS = (*_CTX_REQUIRED_FIELDS, "override_sha256")
_OK_GATE_DECISION = {
    "exit_code": 0,
    "status": "ok",
    "blocking_reasons": [],
    "review_reasons": [],
    "advisory_reasons": [],
}


def _subprocess_env() -> dict[str, str]:
    return {
        **os.environ,
        "PYTHONPATH": str(SRC),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
    }


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", "jlc_fabgate.cli", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_subprocess_env(),
    )


def _call_mcp_stdio(tool_name: str, arguments: dict[str, Any], req_id: int = 1) -> tuple[dict[str, Any], bool, int]:
    req = {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
    }
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-S", "-m", "jlc_fabgate.mcp_server"],
        cwd=ROOT,
        input=json.dumps(req, ensure_ascii=False) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_subprocess_env(),
    )
    if proc.returncode != 0:
        raise AssertionError(f"stdio MCP failed (rc={proc.returncode}): {proc.stderr}")
    resp = json.loads(proc.stdout.strip().splitlines()[-1])
    res = resp["result"]
    return json.loads(res["content"][0]["text"]), bool(res["isError"]), int(res["_meta"]["exit_code"])


def _audit_ro(project_path: Path, order_config: dict[str, Any] | None = None) -> dict[str, Any]:
    sha_before = compute_dir_sha256(project_path)
    report = audit_board(project_path, order_config=order_config)
    sha_after = compute_dir_sha256(project_path)
    if sha_before != sha_after:
        raise AssertionError(f"Read-only SHA-256 mutated for {project_path}: {sha_before} != {sha_after}")
    if report["status"] != "readonly_violation" and not report.get("readonly_sha256_verified"):
        raise AssertionError(f"readonly_sha256_verified not True for {project_path}: {report.get('readonly_sha256_verified')!r}")
    return report


def _write_dim_board(base_dir: Path, name: str, width_mm: float = 50.0, height_mm: float = 40.0) -> Path:
    """Create a minimal single-board .eprj3 with exact _std_pcb_header mil rounding."""
    proj = base_dir / name
    data = gf._fp_two_pad_smd("fp", "R0402")
    data += gf._device("dev", "0402WGF1002TCE", "C25744", "0402")
    data += gf._std_pcb_header("uuid-PCB1", width_mm, height_mm)
    for idx, y in ((1, 100), (2, 270)):
        data += gf._comp(f"c{idx}", f"R{idx}", "dev", "fp", 1, {"1": "NET_A", "2": "NET_B"}, x=600, y=y)
    data += [
        gf._track("t1", 1, 1000, 200, 1200, 200, 12, "GND"),
        gf._track("t2", 2, 1000, 300, 1200, 300, 12, "GND"),
        gf._track("A", 1, 580, 100, 580, 270, 10, "NET_A"),
        gf._track("B", 1, 620, 100, 620, 270, 10, "NET_B"),
    ]
    gf._write_project(proj, "dim_probe", {"PCB1": data}, {"b1": "Board1"})
    return proj


def _legacy_v11_report(
    *,
    project_name: str = "legacy_proj",
    selected_board: dict[str, Any] | None = None,
    exit_code: int = 0,
    status: str = "ok",
    actions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    insp: dict[str, Any] = {"project_name": project_name}
    if selected_board is not None:
        insp["selected_board"] = selected_board
    return {
        "tool": "jlc-fabgate",
        "version": "1.1.0",
        "exit_code": exit_code,
        "status": status,
        "readonly_sha256_verified": True,
        "inspection": insp,
        "pcb_dfm": {
            "status": "PASS",
            "summary": {
                "pass_count": 5,
                "warn_count": 0,
                "fail_count": 0,
                "routed_net_count": 2,
                "total_net_count": 2,
                "min_edge_clearance_mm": 1.2,
            },
            "checks": [{"rule_id": f"DFM-0{i}", "status": "PASS", "findings": []} for i in range(1, 6)],
        },
        "bom_cost": {
            "summary": {
                "eco_subtotal_fen": 5000,
                "eco_after_safe_swap_fen": 5000,
                "total_safe_saving_fen": 0,
            }
        },
        "agent_actions": actions if actions is not None else [],
    }


def _finding_codes(fg: dict[str, Any], gate_key: str) -> set[str]:
    return {f["code"] for f in fg[gate_key]["findings"]}


def _all_fg_messages(fg: dict[str, Any]) -> list[str]:
    msgs: list[str] = []
    for gate_key in ("free_pcb_coupon_2026", "economic_smt_2026"):
        msgs.extend(str(f.get("message", "")) for f in fg[gate_key]["findings"])
    msgs.extend(str(n) for n in fg["fab_manufacturability"].get("notes") or [])
    if isinstance(fg.get("small_board_panel_coupling"), dict):
        msgs.append(str(fg["small_board_panel_coupling"].get("message", "")))
    if isinstance(fg.get("standard_smt_70mm_boundary_notice"), dict):
        msgs.append(str(fg["standard_smt_70mm_boundary_notice"].get("note", "")))
    for sur in fg.get("hidden_surcharges") or []:
        msgs.append(str(sur.get("message", "")))
    return msgs


class TestM1Fix2Invariants(unittest.TestCase):
    def setUp(self) -> None:
        self._f1_sha = compute_dir_sha256(FIXTURE1)
        self._f6_sha = compute_dir_sha256(FIXTURE6)

    def tearDown(self) -> None:
        self.assertEqual(compute_dir_sha256(FIXTURE1), self._f1_sha, "fixture1 mutated")
        self.assertEqual(compute_dir_sha256(FIXTURE6), self._f6_sha, "fixture6 mutated")

    def _assert_not_comparable_zeroed(self, diff: dict[str, Any], *, forbid_cross_project_hint: bool = True) -> None:
        self.assertFalse(diff["comparable"])
        self.assertFalse(diff["identity_match"])
        self.assertEqual(diff["identity_confidence"], "none")
        self.assertEqual(diff["verdict"], "not_comparable")
        self.assertTrue(diff["incomparable_reasons"])

        reason = str(diff.get("verdict_reason", ""))
        for forbidden in ("improved_to_pass", "已消除", "修复成功"):
            self.assertNotIn(forbidden, reason)
        if forbid_cross_project_hint:
            self.assertNotIn("--mode cross_project", reason)

        ad = diff["actions_delta"]
        self.assertEqual(ad["resolved"], [])
        self.assertEqual(ad["resolved_count"], 0)
        self.assertEqual(ad["remaining"], [])
        self.assertEqual(ad["remaining_count"], 0)
        self.assertEqual(ad["newly_introduced"], [])
        self.assertEqual(ad["newly_introduced_count"], 0)
        self.assertEqual(ad["escalated_actions"], [])
        self.assertEqual(ad["escalated_count"], 0)
        self.assertEqual(ad["escalated_to_p0_count"], 0)
        for row in ad["by_priority"].values():
            self.assertIsNone(row["delta"])
        self.assertEqual(diff["quality_regressions"], [])

        dd = diff["dfm_delta"]
        for key in (
            "fail_count",
            "warn_count",
            "pass_count",
            "cross_net_short_count",
            "cross_net_clearance_fail_count",
            "cross_net_clearance_warn_count",
            "cross_net_raw_warn_pair_count",
            "cross_net_grouped_warn_count",
            "cross_net_raw_fail_pair_count",
            "routed_net_count",
            "total_net_count",
        ):
            self.assertIsNone(dd[key]["delta"], key)
        self.assertIsNone(dd["min_edge_clearance_mm"]["delta_mm"])
        self.assertIsNone(dd["min_cross_net_clearance_mm"]["delta_mm"])
        for chk_id, chk in dd["checks"].items():
            self.assertIsNone(chk["changed"], chk_id)

        cd = diff["cost_delta_fen"]
        self.assertIsNone(cd["eco_subtotal_delta_fen"])
        self.assertIsNone(cd["eco_after_safe_swap_delta_fen"])
        self.assertIsNone(cd["total_safe_saving_delta_fen"])

        md = render_diff_markdown(diff)
        for forbidden in ("improved_to_pass", "已消除", "修复成功"):
            self.assertNotIn(forbidden, md)
        self.assertIn("not_comparable", md)

    # ------------------------------------------------------------------
    # P1-01: Unrounded board outline dimensions & non-contradictory msgs
    # ------------------------------------------------------------------
    def test_p1_01_raw_dimensions_match_override_and_three_entrypoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            p_raw = _write_dim_board(base, "raw_9_9999", width_mm=50.0, height_mm=9.9999)
            order_path = base / "order_eco.json"
            order_override = {**ORDER_ECO, "override_height_mm": 9.9999}
            order_path.write_text(json.dumps(ORDER_ECO, ensure_ascii=False), encoding="utf-8")

            raw_insp = inspect_eprj3(p_raw)
            geom = raw_insp["geometry"]
            expected_raw_h = 393.6969 * MIL_TO_MM  # 9.99990126 mm
            self.assertIn("raw_width_mm", geom)
            self.assertIn("raw_height_mm", geom)
            self.assertAlmostEqual(geom["raw_height_mm"], expected_raw_h, places=10)
            self.assertEqual(geom["height_mm"], 10.0)  # 3-decimal display preserved
            self.assertEqual(geom["width_mm"], 50.0)
            self.assertAlmostEqual(geom["raw_width_mm"], round(50.0 / MIL_TO_MM, 4) * MIL_TO_MM, places=8)

            # Raw 393.6969 mil vs explicit override_height_mm=9.9999
            r_raw = _audit_ro(p_raw, ORDER_ECO)
            r_ovr = _audit_ro(p_raw, order_override)
            fg_raw_direct = check_fab_gates(raw_insp, order_config=ORDER_ECO)
            fg_ovr_direct = check_fab_gates(raw_insp, order_config=order_override)

            for label, rep, fg in (
                ("raw", r_raw, fg_raw_direct),
                ("override", r_ovr, fg_ovr_direct),
            ):
                self.assertEqual(rep["exit_code"], EXIT_UNKNOWN, label)
                self.assertEqual(rep["status"], "needs_attention", label)
                self.assertEqual(fg["gate_decision"]["exit_code"], EXIT_UNKNOWN, label)
                self.assertEqual(fg["fab_manufacturability"]["manufacturable"], "ineligible", label)
                self.assertIn("SIZE_BELOW_MIN_10MM", _finding_codes(fg, "free_pcb_coupon_2026"), label)
                self.assertIn("SMT_SIZE_BELOW_10MM", _finding_codes(fg, "economic_smt_2026"), label)
                self.assertEqual(
                    rep["fab_gates"]["fab_manufacturability"]["manufacturable"],
                    "ineligible",
                    label,
                )

            # Evaluated height records the exact unrounded value
            self.assertAlmostEqual(fg_raw_direct["evaluated_params"]["height_mm"], expected_raw_h, places=10)
            self.assertAlmostEqual(fg_ovr_direct["evaluated_params"]["height_mm"], 9.9999, places=10)

            # No contradictory "10.0 mm 存在小于 10.0 mm" wording anywhere in findings/notes/Markdown
            md_raw = render_audit_markdown(r_raw)
            for text in (*_all_fg_messages(fg_raw_direct), md_raw):
                self.assertNotIn("10.0 mm 存在小于 10.0 mm", text)
                self.assertNotIn("50.0 × 10.0 mm 存在小于 10.0 mm", text)
                self.assertNotIn("10.0 × 50.0 mm 存在小于 10.0 mm", text)
            joined_msgs = "\n".join(_all_fg_messages(fg_raw_direct))
            self.assertIn("9.9999", joined_msgs)

            # Core / CLI / MCP parity for both audit and fab-gates on raw 393.6969 mil board
            cli_audit = _run_cli("audit", str(p_raw), "--order", str(order_path), "--format", "json")
            self.assertEqual(cli_audit.returncode, EXIT_UNKNOWN, cli_audit.stderr)
            self.assertEqual(json.loads(cli_audit.stdout), r_raw)

            cli_fg = _run_cli("fab-gates", str(p_raw), "--order", str(order_path), "--format", "json")
            self.assertEqual(cli_fg.returncode, EXIT_UNKNOWN, cli_fg.stderr)
            self.assertEqual(json.loads(cli_fg.stdout), fg_raw_direct)

            mcp_audit, err_a, code_a = _call_mcp_stdio(
                "audit_board",
                {"project_path": str(p_raw), "order_config": ORDER_ECO, "format": "json"},
            )
            self.assertFalse(err_a)
            self.assertEqual(code_a, EXIT_UNKNOWN)
            self.assertEqual(mcp_audit, r_raw)

            mcp_fg, err_fg, code_fg = _call_mcp_stdio(
                "check_fab_gates",
                {"project_path": str(p_raw), "order_config": ORDER_ECO, "format": "json"},
            )
            self.assertFalse(err_fg)
            self.assertEqual(code_fg, EXIT_UNKNOWN)
            self.assertEqual(mcp_fg, fg_raw_direct)

    def test_p1_01_controls_below_exact_and_above_100mm(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            p_9994 = _write_dim_board(base, "h_9_9994", width_mm=50.0, height_mm=9.9994)
            p_1000 = _write_dim_board(base, "h_10_0000", width_mm=50.0, height_mm=10.0)
            p_100_over = _write_dim_board(base, "w_100_0004", width_mm=100.0004, height_mm=40.0)

            # 393.6772 mil = 9.99940088 mm -> exit 2, ineligible
            r_9994 = _audit_ro(p_9994, ORDER_ECO)
            self.assertEqual(r_9994["exit_code"], EXIT_UNKNOWN)
            self.assertEqual(r_9994["fab_gates"]["fab_manufacturability"]["manufacturable"], "ineligible")
            self.assertIn("SIZE_BELOW_MIN_10MM", _finding_codes(r_9994["fab_gates"], "free_pcb_coupon_2026"))
            self.assertAlmostEqual(r_9994["inspection"]["geometry"]["raw_height_mm"], 393.6772 * MIL_TO_MM, places=10)

            # 393.7008 mil = 10.00000032 mm -> exit 0, eligible
            r_1000 = _audit_ro(p_1000, ORDER_ECO)
            self.assertEqual(r_1000["exit_code"], EXIT_OK)
            self.assertEqual(r_1000["fab_gates"]["fab_manufacturability"]["manufacturable"], "eligible")
            self.assertNotIn("SIZE_BELOW_MIN_10MM", _finding_codes(r_1000["fab_gates"], "free_pcb_coupon_2026"))
            self.assertNotIn("SMT_SIZE_BELOW_10MM", _finding_codes(r_1000["fab_gates"], "economic_smt_2026"))
            self.assertAlmostEqual(r_1000["inspection"]["geometry"]["raw_height_mm"], 393.7008 * MIL_TO_MM, places=10)

            # 3937.0236 mil = 100.00039944 mm matches override_width_mm=100.0004 -> SIZE_ABOVE_MAX_100MM, exit 0
            r_over_raw = _audit_ro(p_100_over, ORDER_ECO)
            r_over_ovr = _audit_ro(p_100_over, {**ORDER_ECO, "override_width_mm": 100.0004})
            for label, rep in (("raw_100_0004", r_over_raw), ("ovr_100_0004", r_over_ovr)):
                self.assertEqual(rep["exit_code"], EXIT_OK, label)
                self.assertEqual(rep["fab_gates"]["fab_manufacturability"]["manufacturable"], "eligible", label)
                self.assertIn("SIZE_ABOVE_MAX_100MM", _finding_codes(rep["fab_gates"], "free_pcb_coupon_2026"), label)
                self.assertEqual(rep["fab_gates"]["free_pcb_coupon_2026"]["status"], "ineligible", label)
            self.assertEqual(r_over_raw["inspection"]["geometry"]["width_mm"], 100.0)
            self.assertAlmostEqual(
                r_over_raw["inspection"]["geometry"]["raw_width_mm"],
                3937.0236 * MIL_TO_MM,
                places=10,
            )
            over_msgs = "\n".join(_all_fg_messages(r_over_raw["fab_gates"]))
            self.assertNotIn("100.0 × 40.0 mm 超出 100.0 × 100.0 mm", over_msgs)
            self.assertIn("100.000", over_msgs)

    # ------------------------------------------------------------------
    # P1-05: Context-independent exact Decimal/str yuan-to-fen conversion
    # ------------------------------------------------------------------
    def test_p1_05_decimal_vs_str_audit_independent_of_localcontext(self) -> None:
        for prec in (1, 4):
            with self.subTest(prec=prec):
                with localcontext() as ctx:
                    ctx.prec = prec
                    r_str = _audit_ro(FIXTURE1, {"std_diff_fee_yuan": "123.45"})
                    r_dec = _audit_ro(FIXTURE1, {"std_diff_fee_yuan": Decimal("123.45")})
                self.assertEqual(r_str["exit_code"], EXIT_OK)
                self.assertEqual(r_dec["exit_code"], EXIT_OK)
                self.assertEqual(r_str["bom_cost"]["summary"]["verified_x_fen"], 12345)
                self.assertEqual(r_dec["bom_cost"]["summary"]["verified_x_fen"], 12345)
                self.assertEqual(
                    r_str["evaluation_context"]["order_config_sha256"],
                    r_dec["evaluation_context"]["order_config_sha256"],
                )

    def test_p1_05_rejects_subfen_nonfinite_oom_and_negative_zero(self) -> None:
        always_reject = (
            Decimal("1.00000000000000000000000000001"),
            Decimal("1.005"),
            Decimal("1E-1000000"),
            Decimal("1E+1000000"),
            Decimal("NaN"),
            Decimal("sNaN"),
            Decimal("Infinity"),
            Decimal("-Infinity"),
        )
        for prec in (None, 4):
            for bad in always_reject:
                with self.subTest(prec=prec, bad=repr(bad)):
                    if prec is None:
                        with self.assertRaises(ValueError):
                            validate_order_config({"std_diff_fee_yuan": bad})
                        with self.assertRaises(ValueError):
                            parse_yuan(bad)
                    else:
                        with localcontext() as ctx:
                            ctx.prec = prec
                            with self.assertRaises(ValueError):
                                validate_order_config({"std_diff_fee_yuan": bad})
                            with self.assertRaises(ValueError):
                                parse_yuan(bad)

        # Decimal("-0.00") is rejected for non-negative std_diff_fee_yuan / allow_negative=False
        for neg_zero in (Decimal("-0.00"), "-0.00"):
            with self.subTest(neg_zero=repr(neg_zero)):
                with self.assertRaises(ValueError):
                    validate_order_config({"std_diff_fee_yuan": neg_zero})
                with self.assertRaises(ValueError):
                    parse_yuan_to_fen(neg_zero, allow_negative=False, field="std_diff_fee_yuan")
                self.assertEqual(parse_yuan(neg_zero), 0)

        # Non-str / non-Decimal types rejected
        for bad_type in (1.23, True, 100, None):
            with self.subTest(bad_type=repr(bad_type)):
                with self.assertRaises(ValueError):
                    parse_yuan(bad_type)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    parse_yuan_to_fen(bad_type, allow_negative=True, field="test")  # type: ignore[arg-type]

    def test_p1_05_huge_exact_and_trailing_zero_forms(self) -> None:
        huge_str = "123456789012345678901234567.89"
        huge_dec = Decimal(huge_str)
        expected_huge_fen = 12345678901234567890123456789

        for prec in (None, 1, 4):
            with self.subTest(prec=prec):
                ctx_mgr = localcontext() if prec is not None else None
                if ctx_mgr is not None:
                    ctx = ctx_mgr.__enter__()
                    ctx.prec = prec
                try:
                    if prec in (None, 4):
                        self.assertEqual(parse_yuan(huge_dec), expected_huge_fen)
                        self.assertEqual(parse_yuan(huge_str), expected_huge_fen)
                        self.assertEqual(parse_yuan_to_fen(huge_dec, allow_negative=False), expected_huge_fen)
                        validate_order_config({"std_diff_fee_yuan": huge_dec})
                    self.assertEqual(parse_yuan(Decimal("123.4500")), 12345)
                    self.assertEqual(parse_yuan(Decimal("1E+2")), 10000)
                    self.assertEqual(parse_yuan(Decimal("0E-1000000")), 0)
                    self.assertEqual(parse_yuan(Decimal("0E+1000000")), 0)
                    self.assertEqual(parse_yuan_to_fen(Decimal("123.4500"), allow_negative=False), 12345)
                    self.assertEqual(parse_yuan_to_fen(Decimal("1E+2"), allow_negative=False), 10000)
                    self.assertEqual(parse_yuan_to_fen(Decimal("0E-1000000"), allow_negative=False), 0)
                finally:
                    if ctx_mgr is not None:
                        ctx_mgr.__exit__(None, None, None)

    # ------------------------------------------------------------------
    # P1-02: Identity source completeness (1.2+ & board_identity)
    # ------------------------------------------------------------------
    def test_p1_02_missing_or_corrupt_inspection_blocked_both_modes_and_entrypoints(self) -> None:
        a = _audit_ro(FIXTURE6, ORDER_DFM_TRAP)
        b = _audit_ro(FIXTURE1, ORDER_ECO)

        def _base_tamper() -> dict[str, Any]:
            x = copy.deepcopy(b)
            x["board_identity"] = copy.deepcopy(a["board_identity"])
            return x

        mutations: list[tuple[str, dict[str, Any]]] = []
        m_del_insp = _base_tamper()
        del m_del_insp["inspection"]
        mutations.append(("drop_inspection", m_del_insp))

        for bad_label, bad_val in (("insp_none", None), ("insp_list", []), ("insp_str", "bad")):
            m = _base_tamper()
            m["inspection"] = bad_val
            mutations.append((bad_label, m))

        m_del_sb = _base_tamper()
        del m_del_sb["inspection"]["selected_board"]
        mutations.append(("drop_selected_board", m_del_sb))

        for bad_label, bad_val in (("sb_none", None), ("sb_list", [])):
            m = _base_tamper()
            m["inspection"]["selected_board"] = bad_val
            mutations.append((bad_label, m))

        m_downgrade = _base_tamper()
        del m_downgrade["report_schema_version"]
        del m_downgrade["inspection"]
        mutations.append(("drop_schema_and_inspection", m_downgrade))

        for name, x in mutations:
            for mode in ("revision", "cross_project"):
                with self.subTest(mutation=name, mode=mode):
                    d_after = diff_gate_reports(a, x, comparison_mode=mode)
                    self._assert_not_comparable_zeroed(d_after)
                    d_before = diff_gate_reports(x, a, comparison_mode=mode)
                    self._assert_not_comparable_zeroed(d_before)

        # CLI & stdio MCP match Core on dropped-inspection tamper in both modes
        with tempfile.TemporaryDirectory() as td:
            ap = Path(td) / "a.json"
            xp = Path(td) / "x_drop_insp.json"
            ap.write_text(json.dumps(a, ensure_ascii=False), encoding="utf-8")
            xp.write_text(json.dumps(m_del_insp, ensure_ascii=False), encoding="utf-8")

            for mode in ("revision", "cross_project"):
                core_d = diff_gate_reports(a, m_del_insp, comparison_mode=mode)
                cli_proc = _run_cli("diff", str(ap), str(xp), "--mode", mode, "--format", "json")
                self.assertEqual(cli_proc.returncode, EXIT_OK, cli_proc.stderr)
                self.assertEqual(json.loads(cli_proc.stdout), core_d)

                mcp_d, is_err, code = _call_mcp_stdio(
                    "diff_gate_reports",
                    {"before_report": str(ap), "after_report": str(xp), "comparison_mode": mode, "format": "json"},
                )
                self.assertFalse(is_err)
                self.assertEqual(code, EXIT_OK)
                self.assertEqual(mcp_d, core_d)

    def test_p1_02_positive_guard_legacy_v11_inspection_fallback(self) -> None:
        sb = {
            "board_id": "b1",
            "board_title": "MainBoard",
            "pcb_uuid": "bu-1",
            "pcb_title": "PCB1",
            "pcb_file": "pcb/PCB1.epcb2",
        }
        v11_b = _legacy_v11_report(project_name="leg_proj", selected_board=sb, exit_code=2, status="needs_attention")
        v11_a = _legacy_v11_report(project_name="leg_proj", selected_board=sb, exit_code=0, status="ok")
        d_11_11 = diff_gate_reports(v11_b, v11_a)
        self.assertTrue(d_11_11["comparable"])
        self.assertTrue(d_11_11["identity_match"])
        self.assertEqual(d_11_11["identity_confidence"], "weak")
        self.assertEqual(d_11_11["board_identity_comparison"]["before_source"], "inspection_fallback")
        self.assertEqual(d_11_11["board_identity_comparison"]["after_source"], "inspection_fallback")

        v12_a = copy.deepcopy(v11_a)
        v12_a["report_schema_version"] = REPORT_SCHEMA_VERSION
        v12_a["board_identity"] = {
            "project_uuid": "pu-1",
            "project_name": "leg_proj",
            "board_uuid": "bu-1",
            "selected_board_id": "b1",
            "board_name": "MainBoard",
            "pcb_title": "PCB1",
            "pcb_file": "pcb/PCB1.epcb2",
        }
        v12_a["inspection"]["project_uuid"] = "pu-1"
        v12_a["inspection"]["status"] = "ok"
        v12_a["pcb_dfm"]["unverified_geometry"] = {"unverified_outline_count": 0}
        v12_a["guardrails"] = {
            "summary": {
                "evaluated_rc_count": 0,
                "blocked_count": 0,
                "needs_review_count": 0,
                "safe_candidate_count": 0,
            },
            "items": [],
        }
        v12_a["bom_cost"]["status"] = "ok"
        v12_a["bom_cost"]["unknown_reasons"] = []
        v12_a["bom_cost"]["parts"] = []
        v12_a["bom_cost"]["summary"].update(
            {
                "smd_unique_parts": 0,
                "smd_basic_parts": 0,
                "smd_extended_parts": 0,
                "smd_unknown_parts": 0,
                "full_reel_coupon_k": 0,
                "eco_eligible": True,
                "eco_gate_status": "eligible",
            }
        )
        v12_a["fab_gates"] = {
            "fab_manufacturability": {
                "manufacturable": "eligible",
                "recommended_smt_tier": "economic",
                "notes": [],
            },
            "free_pcb_coupon_2026": {
                "status": "eligible",
                "blocker_count": 0,
                "review_count": 0,
                "findings": [],
            },
            "economic_smt_2026": {
                "status": "eligible",
                "blocker_count": 0,
                "review_count": 0,
                "findings": [],
            },
            "gate_decision": copy.deepcopy(_OK_GATE_DECISION),
        }
        v12_a["gate_decision"] = copy.deepcopy(_OK_GATE_DECISION)
        d_11_12 = diff_gate_reports(v11_b, v12_a)
        self.assertTrue(d_11_12["comparable"])
        self.assertTrue(d_11_12["identity_match"])
        self.assertEqual(d_11_12["identity_confidence"], "weak")
        self.assertEqual(d_11_12["board_identity_comparison"]["before_source"], "inspection_fallback")
        self.assertEqual(d_11_12["board_identity_comparison"]["after_source"], "board_identity")

    # ------------------------------------------------------------------
    # P1-03: Internal consistency checks & E01 priority preservation
    # ------------------------------------------------------------------
    def test_p1_03_contradictory_reports_blocked_both_modes_and_entrypoints(self) -> None:
        a = _audit_ro(FIXTURE6, ORDER_DFM_TRAP)
        self.assertEqual(a["exit_code"], EXIT_UNKNOWN)
        self.assertEqual(a["gate_decision"]["exit_code"], EXIT_UNKNOWN)
        self.assertEqual(a["pcb_dfm"]["status"], "FAIL")

        # 1) Codex repro: flip only top-level status/exit_code
        y_codex = copy.deepcopy(a)
        y_codex["status"] = "ok"
        y_codex["exit_code"] = EXIT_OK

        # Helper to build a baseline "pass-claimed" copy with clean gate_decision
        def _clean_pass_copy() -> dict[str, Any]:
            r = copy.deepcopy(a)
            r["status"] = "ok"
            r["exit_code"] = EXIT_OK
            r["gate_decision"] = copy.deepcopy(_OK_GATE_DECISION)
            r["agent_actions"] = []
            r["pcb_dfm"]["status"] = "PASS"
            r["pcb_dfm"]["summary"]["fail_count"] = 0
            for chk in r["pcb_dfm"]["checks"]:
                chk["status"] = "PASS"
            r["fab_gates"]["fab_manufacturability"]["manufacturable"] = "eligible"
            r["fab_gates"]["gate_decision"] = copy.deepcopy(_OK_GATE_DECISION)
            r["inspection"]["status"] = "ok"
            return r

        # 2) Rewritten gate_decision=ok/0 while keeping pcb_dfm.status="FAIL"
        y_dfm_fail = _clean_pass_copy()
        y_dfm_fail["pcb_dfm"]["status"] = "FAIL"

        # 3) Rewritten gate_decision=ok/0 while keeping P0_BLOCKER action
        y_p0_action = _clean_pass_copy()
        y_p0_action["agent_actions"] = [next(act for act in a["agent_actions"] if act["priority"] == "P0_BLOCKER")]
        self.assertEqual(y_p0_action["agent_actions"][0]["priority"], "P0_BLOCKER")

        # 4) Rewritten gate_decision=ok/0 while keeping fab_manufacturability="ineligible"
        y_manuf_inel = _clean_pass_copy()
        y_manuf_inel["fab_gates"]["fab_manufacturability"]["manufacturable"] = "ineligible"

        # 5) Rewritten gate_decision=ok/0 while keeping fab_gates.gate_decision.exit_code=2
        y_fg_gd = _clean_pass_copy()
        y_fg_gd["fab_gates"]["gate_decision"]["exit_code"] = EXIT_UNKNOWN

        # 6) Delete gate_decision entirely (on pass-claimed copy and on original 1.2 report)
        y_del_gd = _clean_pass_copy()
        del y_del_gd["gate_decision"]
        a_del_gd = copy.deepcopy(a)
        del a_del_gd["gate_decision"]

        # 7) Reverse contradiction: exit_code=2, status="needs_attention" with gate_decision.exit_code=0
        y_reverse = copy.deepcopy(a)
        y_reverse["gate_decision"] = copy.deepcopy(_OK_GATE_DECISION)

        # 8) readonly_sha256_verified=False with status="ok" / exit_code=0
        y_ro_false = _clean_pass_copy()
        y_ro_false["readonly_sha256_verified"] = False

        # 9) bool exit_code inside gate_decision (False == 0 in Python, must NOT pass strict int check)
        y_bool_gd = _clean_pass_copy()
        y_bool_gd["gate_decision"]["exit_code"] = False

        cases = [
            ("codex_top_level_only", y_codex),
            ("dfm_status_fail", y_dfm_fail),
            ("p0_blocker_action", y_p0_action),
            ("fab_manufacturability_ineligible", y_manuf_inel),
            ("fab_gates_gate_decision_mismatch", y_fg_gd),
            ("drop_gate_decision_on_pass", y_del_gd),
            ("drop_gate_decision_on_needs_attention", a_del_gd),
            ("reverse_needs_attention_vs_gd_ok", y_reverse),
            ("readonly_false_with_ok", y_ro_false),
            ("bool_exit_code_in_gate_decision", y_bool_gd),
        ]
        for label, tampered in cases:
            for mode in ("revision", "cross_project"):
                with self.subTest(case=label, mode=mode):
                    d_after = diff_gate_reports(a, tampered, comparison_mode=mode)
                    self._assert_not_comparable_zeroed(d_after)
                    d_before = diff_gate_reports(tampered, a, comparison_mode=mode)
                    self._assert_not_comparable_zeroed(d_before)

        # CLI & stdio MCP parity for Codex repro in both modes
        with tempfile.TemporaryDirectory() as td:
            ap = Path(td) / "a.json"
            yp = Path(td) / "y_codex.json"
            ap.write_text(json.dumps(a, ensure_ascii=False), encoding="utf-8")
            yp.write_text(json.dumps(y_codex, ensure_ascii=False), encoding="utf-8")

            for mode in ("revision", "cross_project"):
                core_d = diff_gate_reports(a, y_codex, comparison_mode=mode)
                cli_proc = _run_cli("diff", str(ap), str(yp), "--mode", mode, "--format", "json")
                self.assertEqual(cli_proc.returncode, EXIT_OK, cli_proc.stderr)
                self.assertEqual(json.loads(cli_proc.stdout), core_d)

                mcp_d, is_err, code = _call_mcp_stdio(
                    "diff_gate_reports",
                    {"before_report": str(ap), "after_report": str(yp), "comparison_mode": mode, "format": "json"},
                )
                self.assertFalse(is_err)
                self.assertEqual(code, EXIT_OK)
                self.assertEqual(mcp_d, core_d)

    def test_p1_03_positive_guard_genuine_1_2_e01_readonly_violation(self) -> None:
        r6_na = _audit_ro(FIXTURE6, ORDER_DFM_TRAP)
        r1_ok = _audit_ro(FIXTURE1, ORDER_ECO)
        with patch("jlc_fabgate.audit._check_readonly_after", return_value=("deadbeef" * 8, False)):
            r6_ro = _audit_ro(FIXTURE6, ORDER_DFM_TRAP)
            r1_ro = _audit_ro(FIXTURE1, ORDER_ECO)

        self.assertEqual(r6_ro["exit_code"], EXIT_ERROR)
        self.assertEqual(r6_ro["status"], "readonly_violation")
        self.assertEqual(r6_ro["gate_decision"]["exit_code"], EXIT_ERROR)
        self.assertFalse(r6_ro["readonly_sha256_verified"])

        d_2_to_3 = diff_gate_reports(r6_na, r6_ro)
        self.assertFalse(d_2_to_3["comparable"])
        self.assertEqual(d_2_to_3["verdict"], "regressed")

        d_3_to_0 = diff_gate_reports(r1_ro, r1_ok)
        self.assertFalse(d_3_to_0["comparable"])
        self.assertEqual(d_3_to_0["verdict"], "unchanged")

    # ------------------------------------------------------------------
    # P1-04: evaluation_context completeness, validity & Markdown sync
    # ------------------------------------------------------------------
    def test_p1_04_incomplete_or_invalid_context_never_claims_consistent(self) -> None:
        base = _audit_ro(FIXTURE1, ORDER_ECO)
        base_ctx = copy.deepcopy(base["evaluation_context"])

        def _with_ctx(ctx_obj: dict[str, Any]) -> dict[str, Any]:
            r = copy.deepcopy(base)
            r["evaluation_context"] = ctx_obj
            return r

        def _assert_unknown_ctx(diff: dict[str, Any], expected_fields: tuple[str, ...]) -> None:
            self.assertIsNone(diff["context_consistent"])
            self.assertEqual(diff["context_changes"], [])
            notice = str(diff.get("context_notice", ""))
            for fname in expected_fields:
                self.assertIn(fname, notice, f"missing field {fname!r} from notice: {notice!r}")
            md = render_diff_markdown(diff)
            self.assertNotIn(_CONSISTENT_MD_TEXT, md)
            for fname in expected_fields:
                self.assertIn(fname.replace("_", r"\_"), md, f"missing field {fname!r} from markdown: {md!r}")

        # 1) Empty evaluation_context
        empty = _with_ctx({})
        _assert_unknown_ctx(diff_gate_reports(empty, empty), _CTX_ALL_FIELDS)

        # 2) Only rules_version present
        only_ver = _with_ctx({"rules_version": "2026-cn-v4.1"})
        _assert_unknown_ctx(
            diff_gate_reports(only_ver, only_ver),
            ("rules_sha256", "catalog_snapshot_sha256", "order_config_sha256", "override_sha256"),
        )

        # 3) One side missing override_sha256 key vs other side explicit override_sha256: null
        missing_ov = {k: v for k, v in base_ctx.items() if k != "override_sha256"}
        explicit_null_ov = {**base_ctx, "override_sha256": None}
        _assert_unknown_ctx(
            diff_gate_reports(_with_ctx(missing_ov), _with_ctx(explicit_null_ov)),
            ("override_sha256",),
        )
        _assert_unknown_ctx(
            diff_gate_reports(_with_ctx(explicit_null_ov), _with_ctx(missing_ov)),
            ("override_sha256",),
        )

        # 4) Required fields set identically to invalid values on both sides
        for field in _CTX_REQUIRED_FIELDS:
            bad_vals: list[Any] = [None, "", "   ", 123]
            if field != "rules_version":
                bad_vals.append("abcd")  # too short to be SHA-256 hex
            for bad_val in bad_vals:
                with self.subTest(field=field, bad_val=bad_val):
                    ctx_bad = {**base_ctx, field: bad_val}
                    rep_bad = _with_ctx(ctx_bad)
                    _assert_unknown_ctx(diff_gate_reports(rep_bad, rep_bad), (field,))

        # 5) override_sha256 set identically to invalid values (non-null non-SHA256)
        for bad_ov in ("", "deadbeef", 123):
            with self.subTest(field="override_sha256", bad_ov=bad_ov):
                rep_bad_ov = _with_ctx({**base_ctx, "override_sha256": bad_ov})
                _assert_unknown_ctx(diff_gate_reports(rep_bad_ov, rep_bad_ov), ("override_sha256",))

    def test_p1_04_positive_valid_and_change_disclosure_guards(self) -> None:
        base = _audit_ro(FIXTURE1, ORDER_ECO)
        base_ctx = copy.deepcopy(base["evaluation_context"])
        self.assertIsNone(base_ctx["override_sha256"])

        # 1) All 5 valid (including explicit override_sha256: null) -> True + consistent Markdown text
        d_same = diff_gate_reports(base, copy.deepcopy(base))
        self.assertIs(d_same["context_consistent"], True)
        self.assertEqual(d_same["context_changes"], [])
        self.assertIn(_CONSISTENT_MD_TEXT, render_diff_markdown(d_same))

        # 2) Effective change: override_sha256 None -> valid 64-hex -> False
        r_ov_changed = copy.deepcopy(base)
        r_ov_changed["evaluation_context"] = {**base_ctx, "override_sha256": "a" * 64}
        d_ov = diff_gate_reports(base, r_ov_changed)
        self.assertIs(d_ov["context_consistent"], False)
        self.assertEqual([c["field"] for c in d_ov["context_changes"]], ["override_sha256"])
        self.assertIn("override_sha256", d_ov["context_notice"])

        # 3) Strict type difference: 1 vs True and 0 vs False -> False disclosing field names
        r_int_types = copy.deepcopy(base)
        r_bool_types = copy.deepcopy(base)
        r_int_types["evaluation_context"] = {**base_ctx, "rules_version": 1, "order_config_sha256": 0}
        r_bool_types["evaluation_context"] = {**base_ctx, "rules_version": True, "order_config_sha256": False}
        d_types = diff_gate_reports(r_int_types, r_bool_types)
        self.assertIs(d_types["context_consistent"], False)
        self.assertEqual(
            [c["field"] for c in d_types["context_changes"]],
            ["rules_version", "order_config_sha256"],
        )
        self.assertIn("rules_version", d_types["context_notice"])
        self.assertIn("order_config_sha256", d_types["context_notice"])


if __name__ == "__main__":
    unittest.main()
