"""Regression tests for M2-fix2 (P1-02, P1-03, P1-04).

Covers:
- P1-02: `jlc_dfm_reports` detail/summary/cross-check consistency and recomputed
  `evaluation_context.jlc_dfm_reports_sha256` verification (dual modes, bidirectional,
  Core / CLI / stdio-MCP parity, plus valid error/warning/pass/mismatch/legacy positive guards).
- P1-03: Required 4 local business pillars on normal 1.2+ single-board reports,
  per-pillar detail/summary cross-checks, `gate_decision` `(code, pillar, severity)` reason-set
  parity against `policy.py`, localized message invariance, and preservation of v1.1 weak match,
  `needs_board_selection`, E01 fatal priority, and `comparison_board` compatibility.
- P1-04: Same-board `revision` attribution gate blocking context-only changes and revoked/downgraded
  evidence (plus core 5-key context changes), while permitting genuine revisions with legitimately
  re-exported `verified_bound` reports covering all prior report types. Verifies JSON & Markdown
  wording contracts and Core / CLI / stdio-MCP parity.

Pure Python 3.12+ standard library only. All synthetic projects, `.xlsx`, and JSON files live
inside `tempfile.TemporaryDirectory()` and committed fixtures stay strictly read-only.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
TESTS = ROOT / "tests"
SCRIPTS = ROOT / "scripts"
FIXTURES = ROOT / "fixtures"
for _p in (str(SRC), str(TESTS), str(SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from refresh_showcase import comparison_board  # noqa: E402
from jlc_fabgate import EXIT_ERROR, EXIT_OK, EXIT_UNKNOWN  # noqa: E402
from jlc_fabgate.audit import REPORT_SCHEMA_VERSION, audit_board  # noqa: E402
from jlc_fabgate.eval_harness import diff_gate_reports, render_diff_markdown  # noqa: E402
from jlc_fabgate.parser import compute_dir_sha256  # noqa: E402
from test_jlc_dfm_report import (  # noqa: E402
    _build_xlsx,
    _default_pcb_items,
    _default_smt_items,
    _make_binding,
)
from test_m1_fix4_diff_policy import _legacy_v11_report, _write_same_board  # noqa: E402

FIXTURE1 = FIXTURES / "fixture1_small_2layer"
FIXTURE2 = FIXTURES / "fixture2_complex_4layer_multiboard"
FIXTURE6 = FIXTURES / "fixture6_dfm_geometry_traps"
ORDER_ECO = json.loads((FIXTURES / "order_eco.json").read_text(encoding="utf-8"))
ORDER_DFM_TRAP = json.loads((FIXTURES / "order_dfm_trap.json").read_text(encoding="utf-8"))

_OK_GD = {
    "exit_code": EXIT_OK,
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
        check=False,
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
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"stdio MCP failed (rc={proc.returncode}): {proc.stderr}")
    resp = json.loads(proc.stdout.strip().splitlines()[-1])
    res = resp["result"]
    return json.loads(res["content"][0]["text"]), bool(res["isError"]), int(res["_meta"]["exit_code"])


class M2Fix2DiffIntegrityTest(unittest.TestCase):
    def setUp(self) -> None:
        self._f1_sha = compute_dir_sha256(FIXTURE1)
        self._f2_sha = compute_dir_sha256(FIXTURE2)
        self._f6_sha = compute_dir_sha256(FIXTURE6)

    def tearDown(self) -> None:
        self.assertEqual(compute_dir_sha256(FIXTURE1), self._f1_sha)
        self.assertEqual(compute_dir_sha256(FIXTURE2), self._f2_sha)
        self.assertEqual(compute_dir_sha256(FIXTURE6), self._f6_sha)

    def _assert_not_comparable_zeroed(self, diff: dict[str, Any], label: str = "") -> None:
        self.assertFalse(diff["comparable"], label)
        self.assertEqual(diff["verdict"], "not_comparable", label)
        self.assertIn("report_internal_inconsistency", diff["incomparable_reasons"], label)
        ad = diff["actions_delta"]
        self.assertEqual(ad["resolved"], [], label)
        self.assertEqual(ad["resolved_count"], 0, label)
        self.assertEqual(ad["resolved_details"], [], label)
        self.assertEqual(ad["remaining"], [], label)
        self.assertEqual(ad["newly_introduced"], [], label)
        for prio_row in ad["by_priority"].values():
            self.assertIsNone(prio_row["delta"], label)
        dd = diff["dfm_delta"]
        for key in (
            "fail_count",
            "warn_count",
            "pass_count",
            "cross_net_short_count",
            "cross_net_clearance_fail_count",
            "cross_net_clearance_warn_count",
            "routed_net_count",
            "total_net_count",
        ):
            self.assertIsNone(dd[key]["delta"], f"{label}:{key}")
        self.assertIsNone(dd["min_edge_clearance_mm"]["delta_mm"], label)
        self.assertIsNone(dd["min_cross_net_clearance_mm"]["delta_mm"], label)
        cd = diff["cost_delta_fen"]
        for key in (
            "eco_subtotal_delta_fen",
            "eco_after_safe_swap_delta_fen",
            "total_safe_saving_delta_fen",
        ):
            self.assertIsNone(cd[key], f"{label}:{key}")

    def _assert_three_entrypoint_parity(
        self,
        before: dict[str, Any],
        after: dict[str, Any],
        *,
        modes: tuple[str, ...] = ("revision", "cross_project"),
    ) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        with tempfile.TemporaryDirectory() as td:
            bp = Path(td) / "before.json"
            ap = Path(td) / "after.json"
            bp.write_text(json.dumps(before, ensure_ascii=False), encoding="utf-8")
            ap.write_text(json.dumps(after, ensure_ascii=False), encoding="utf-8")
            for mode in modes:
                core_d = diff_gate_reports(before, after, comparison_mode=mode)
                cli_proc = _run_cli("diff", str(bp), str(ap), "--mode", mode, "--format", "json")
                self.assertEqual(cli_proc.returncode, EXIT_OK, cli_proc.stderr)
                self.assertEqual(json.loads(cli_proc.stdout), core_d, f"CLI!=Core ({mode})")

                mcp_d, is_err, code = _call_mcp_stdio(
                    "diff_gate_reports",
                    {"before_report": str(bp), "after_report": str(ap), "comparison_mode": mode, "format": "json"},
                )
                self.assertFalse(is_err, mode)
                self.assertEqual(code, EXIT_OK, mode)
                self.assertEqual(mcp_d, core_d, f"MCP!=Core ({mode})")
                out[mode] = core_d
        return out

    def _assert_not_attributed_contract(
        self,
        diff: dict[str, Any],
        *,
        expected_reason: str,
        expected_exit_transition: dict[str, int],
        expected_status_transition: dict[str, str],
        expected_changed_fields: list[str],
        expected_project_unchanged: bool,
    ) -> str:
        self.assertEqual(diff["verdict"], "context_changed_not_attributed")
        self.assertTrue(diff["comparable"])
        self.assertTrue(diff["identity_match"])
        self.assertIs(diff["context_consistent"], False)
        self.assertIs(diff["revision_attributable"], False)
        self.assertEqual(diff["revision_attribution_reason"], expected_reason)
        self.assertIs(diff["project_content_unchanged"], expected_project_unchanged)
        self.assertEqual(diff["actions_delta"]["resolved_count"], 0)
        self.assertEqual(diff["actions_delta"]["resolved"], [])
        self.assertEqual(diff["actions_delta"]["resolved_details"], [])
        self.assertEqual(diff["exit_code_transition"], expected_exit_transition)
        self.assertEqual(diff["status_transition"], expected_status_transition)
        actual_fields = [c["field"] for c in diff["context_changes"]]
        for field in expected_changed_fields:
            self.assertIn(field, actual_fields)
        vr = diff["verdict_reason"]
        self.assertIn("评估上下文已变更", vr)
        for field in expected_changed_fields:
            self.assertIn(field, vr)
        for forbidden in ("improved_to_pass", "improved_still_blocked", "已消除", "修复成功"):
            self.assertNotIn(forbidden, vr)
        md = render_diff_markdown(diff)
        self.assertIn("context_changed_not_attributed", md)
        self.assertIn("基准报告", md)
        self.assertIn("对照报告", md)
        self.assertIn("评估上下文一致性", md)
        self.assertIn("已变更", md)
        self.assertNotIn("### 已消除动作", md)
        for forbidden in ("improved_to_pass", "已消除", "修复成功"):
            self.assertNotIn(forbidden, md)
        for field in expected_changed_fields:
            self.assertIn(field.replace("_", r"\_"), md)
        return md

    def _audit_with_binding(
        self,
        proj: Path,
        order_cfg: dict[str, Any],
        xlsx_entries: list[tuple[Path, str, str]],
    ) -> dict[str, Any]:
        """Audit `proj` with verified binding for `[(path, report_type, sha256), ...]`."""
        base = audit_board(proj, order_config=order_cfg)
        bind = _make_binding(
            compute_dir_sha256(proj),
            [{"report_type": rtype, "sha256": sha} for _p, rtype, sha in xlsx_entries],
            board_identity=base["board_identity"],
            order_config_sha256=base["evaluation_context"]["order_config_sha256"],
        )
        return audit_board(
            proj,
            order_config=order_cfg,
            jlc_dfm_reports=[p for p, _rt, _sha in xlsx_entries],
            jlc_dfm_binding=bind,
        )

    def _make_pcb_xlsx(
        self,
        path: Path,
        *,
        dims: str = "50.00x40.00mm",
        error: bool = False,
        warning: bool = False,
        layers: str = "2层",
        thickness: str = "1.6mm",
    ) -> tuple[Path, str]:
        if error:
            return _build_xlsx(
                path,
                kind="pcb",
                result_label="不通过",
                error_count=1,
                board_thickness=thickness,
                items=_default_pcb_items(
                    dims=dims,
                    layers=layers,
                    thickness=thickness,
                    item_overrides={13: ("最小线距", "≥0.1mm", "0.09mm", "错误")},
                ),
                violations=[["1", "(5,5)", "线距不足"]],
            )
        if warning:
            return _build_xlsx(
                path,
                kind="pcb",
                result_label="不通过",
                error_count=0,
                warning_count=1,
                board_thickness=thickness,
                items=_default_pcb_items(
                    dims=dims,
                    layers=layers,
                    thickness=thickness,
                    item_overrides={15: ("有铜插件焊盘焊环", "≥0.25mm", "0.20mm", "警告")},
                ),
                violations=[],
            )
        return _build_xlsx(
            path,
            kind="pcb",
            board_thickness=thickness,
            items=_default_pcb_items(dims=dims, layers=layers, thickness=thickness),
        )

    def _make_smt_xlsx(
        self,
        path: Path,
        *,
        dims: str = "50.00x40.00mm",
        error: bool = False,
        layers: str = "2层",
        thickness: str = "1.6mm",
        mounting_side: str = "TOP",
    ) -> tuple[Path, str]:
        items = _default_smt_items(
            dims=dims,
            layers=layers,
            thickness=thickness,
            mounting_side=mounting_side,
        )
        if error:
            items[5][3:] = ["0.2mm", "错误"]
            return _build_xlsx(
                path,
                kind="smt",
                items=items,
                result_label="不通过",
                error_count=1,
                violations=[["1", "(2,3)", "引脚间距不足"]],
            )
        return _build_xlsx(path, kind="smt", items=items)

    # ------------------------------------------------------------------
    # P1-02: jlc_dfm_reports integrity & context hash recomputation
    # ------------------------------------------------------------------
    def test_p1_02_jlc_dfm_reports_consistency_and_sha256_matrix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = audit_board(FIXTURE1, order_config=ORDER_ECO)
            pcb_green, pg_sha = self._make_pcb_xlsx(root / "pcb_green.xlsx")
            pcb_warn, pw_sha = self._make_pcb_xlsx(root / "pcb_warn.xlsx", warning=True)
            pcb_mismatch, pm_sha = self._make_pcb_xlsx(root / "pcb_mismatch.xlsx", dims="80.00x40.00mm")
            smt_red, sr_sha = self._make_smt_xlsx(root / "smt_red.xlsx", error=True)

            rep_err = self._audit_with_binding(FIXTURE1, ORDER_ECO, [(pcb_green, "pcb", pg_sha), (smt_red, "smt", sr_sha)])
            rep_warn = self._audit_with_binding(FIXTURE1, ORDER_ECO, [(pcb_warn, "pcb", pw_sha)])
            rep_pass = self._audit_with_binding(FIXTURE1, ORDER_ECO, [(pcb_green, "pcb", pg_sha)])
            rep_mismatch = self._audit_with_binding(FIXTURE1, ORDER_ECO, [(pcb_mismatch, "pcb", pm_sha)])
            rep_unbound = audit_board(FIXTURE1, order_config=ORDER_ECO, jlc_dfm_reports=[pcb_green, smt_red])

            self.assertEqual(rep_err["exit_code"], EXIT_UNKNOWN)
            self.assertEqual(rep_warn["jlc_dfm_reports"]["status"], "warning")
            self.assertEqual(rep_pass["jlc_dfm_reports"]["status"], "pass")
            self.assertEqual(rep_mismatch["jlc_dfm_reports"]["binding_status"], "binding_mismatch")
            self.assertEqual(rep_unbound["jlc_dfm_reports"]["binding_status"], "unbound_reference_only")

            def _tamper(src: dict[str, Any], fn: Any) -> dict[str, Any]:
                out = copy.deepcopy(src)
                fn(out)
                return out

            # M2-GATE R1 Appendix A: disagree
            t_disagree = _tamper(rep_err, lambda r: r["jlc_dfm_reports"]["summary"].__setitem__("total_error_count", 2))

            # M2-GATE R1 Appendix A: detail-still-red
            t_detail_still_red = _tamper(
                rep_err,
                lambda r: (
                    r["jlc_dfm_reports"]["summary"].__setitem__("total_error_count", 0),
                    r.update({k: copy.deepcopy(base[k]) for k in ("exit_code", "status", "gate_decision", "agent_actions")}),
                ),
            )

            cases = [
                ("disagree", t_disagree),
                ("detail_still_red", t_detail_still_red),
                ("empty_reports_list", _tamper(rep_err, lambda r: r["jlc_dfm_reports"].__setitem__("reports", []))),
                ("bool_report_entry", _tamper(rep_err, lambda r: r["jlc_dfm_reports"]["reports"].__setitem__(0, True))),
                (
                    "tampered_file_sha_keep_ctx_hash",
                    _tamper(
                        rep_pass,
                        lambda r: (
                            r["jlc_dfm_reports"]["reports"][0].__setitem__("file_sha256", "a" * 64),
                            r["jlc_dfm_reports"]["cross_checks"][0].__setitem__("file_sha256", "a" * 64),
                        ),
                    ),
                ),
                (
                    "truncated_items",
                    _tamper(rep_pass, lambda r: r["jlc_dfm_reports"]["reports"][0]["items"].pop()),
                ),
                (
                    "item_status_vs_error_count_conflict",
                    _tamper(rep_pass, lambda r: r["jlc_dfm_reports"]["reports"][0]["items"][0].__setitem__("status", "error")),
                ),
                (
                    "cross_check_mismatch_codes_conflict",
                    _tamper(
                        rep_pass,
                        lambda r: r["jlc_dfm_reports"]["cross_checks"][0]["dimensions"].__setitem__(
                            "status", "significant_mismatch"
                        ),
                    ),
                ),
                (
                    "verified_bound_with_missing_data",
                    _tamper(
                        rep_pass,
                        lambda r: r["jlc_dfm_reports"]["cross_checks"][0]["layers"].__setitem__("status", "missing_data"),
                    ),
                ),
                (
                    "verified_bound_with_nonempty_binding_mismatches",
                    _tamper(
                        rep_pass,
                        lambda r: r["jlc_dfm_reports"]["binding_mismatches"].append(
                            {"code": "FAKE_MISMATCH", "message": "should not be present"}
                        ),
                    ),
                ),
                (
                    "binding_mismatch_with_empty_list",
                    _tamper(rep_mismatch, lambda r: r["jlc_dfm_reports"].__setitem__("binding_mismatches", [])),
                ),
                (
                    "deleted_section_keep_ctx_hash",
                    _tamper(rep_pass, lambda r: r.pop("jlc_dfm_reports")),
                ),
                (
                    "provided_false_with_non_null_ctx_hash",
                    _tamper(base, lambda r: r["evaluation_context"].__setitem__("jlc_dfm_reports_sha256", "0" * 64)),
                ),
                (
                    "can_override_local_true",
                    _tamper(rep_pass, lambda r: r["jlc_dfm_reports"].__setitem__("can_override_local", True)),
                ),
                (
                    "unbound_affects_exit_code_true",
                    _tamper(rep_unbound, lambda r: r["jlc_dfm_reports"].__setitem__("affects_exit_code", True)),
                ),
                (
                    "verified_bound_affects_exit_code_false",
                    _tamper(rep_pass, lambda r: r["jlc_dfm_reports"].__setitem__("affects_exit_code", False)),
                ),
            ]

            for label, tampered in cases:
                for mode in ("revision", "cross_project"):
                    with self.subTest(case=label, mode=mode):
                        self._assert_not_comparable_zeroed(
                            diff_gate_reports(rep_err, tampered, comparison_mode=mode),
                            f"{label}:fwd:{mode}",
                        )
                        self._assert_not_comparable_zeroed(
                            diff_gate_reports(tampered, rep_err, comparison_mode=mode),
                            f"{label}:rev:{mode}",
                        )

            # Three-entrypoint parity for detail-still-red (both modes, both directions)
            for res_d in self._assert_three_entrypoint_parity(rep_err, t_detail_still_red).values():
                self._assert_not_comparable_zeroed(res_d, "detail_still_red_3ep_fwd")
            for res_d in self._assert_three_entrypoint_parity(t_detail_still_red, rep_err).values():
                self._assert_not_comparable_zeroed(res_d, "detail_still_red_3ep_rev")

            # Positive guards: legal verified_bound (error/warning/pass), binding_mismatch, legacy 5-key context
            for label, valid_rep in (
                ("valid_error", rep_err),
                ("valid_warning", rep_warn),
                ("valid_pass", rep_pass),
                ("valid_binding_mismatch", rep_mismatch),
            ):
                d_self = diff_gate_reports(valid_rep, copy.deepcopy(valid_rep))
                self.assertTrue(d_self["comparable"], label)
                self.assertEqual(d_self["verdict"], "unchanged", label)
                self.assertIs(d_self["context_consistent"], True, label)

            leg_5 = copy.deepcopy(base)
            leg_5.pop("jlc_dfm_reports", None)
            leg_5["evaluation_context"].pop("jlc_dfm_reports_sha256", None)
            d_leg5 = diff_gate_reports(leg_5, copy.deepcopy(leg_5))
            self.assertTrue(d_leg5["comparable"])
            self.assertIs(d_leg5["context_consistent"], True)

    # ------------------------------------------------------------------
    # P1-03: Four pillars, detail/summary checks, gate_decision reason-set parity
    # ------------------------------------------------------------------
    def test_p1_03_pillars_and_gate_decision_reason_set_matrix(self) -> None:
        base = audit_board(FIXTURE1, order_config=ORDER_ECO)
        order_unk_k = {**ORDER_ECO, "full_reel_coupon_k": None}
        base_unk_k = audit_board(FIXTURE1, order_config=order_unk_k)
        self.assertEqual(base_unk_k["exit_code"], EXIT_UNKNOWN)

        f6_trap = audit_board(FIXTURE6, order_config=ORDER_DFM_TRAP)
        self.assertEqual(f6_trap["exit_code"], EXIT_UNKNOWN)

        def _tamper(src: dict[str, Any], fn: Any) -> dict[str, Any]:
            out = copy.deepcopy(src)
            fn(out)
            return out

        # M2-GATE R1 Appendix A: missing-bom
        t_missing_bom = _tamper(
            base_unk_k,
            lambda r: (
                r.pop("bom_cost"),
                r.update({k: copy.deepcopy(base[k]) for k in ("exit_code", "status", "gate_decision")}),
            ),
        )

        # NE555 C2-like guardrails item/summary mismatch (zero or None count + rewritten ok/0)
        def _make_gr_forged(bad_count: Any) -> dict[str, Any]:
            return _tamper(
                base,
                lambda r: (
                    r["guardrails"]["items"].append(
                        {
                            "designator": "C2",
                            "lcsc": "C14663",
                            "state": "NEEDS_REVIEW",
                            "reasons": [],
                            "whole_part_override": None,
                        }
                    ),
                    r["guardrails"]["summary"].__setitem__("evaluated_rc_count", len(r["guardrails"]["items"])),
                    r["guardrails"]["summary"].__setitem__("needs_review_count", bad_count),
                ),
            )

        t_gr_zero = _make_gr_forged(0)
        t_gr_none = _make_gr_forged(None)

        cases = [
            ("missing_bom", t_missing_bom, base_unk_k),
            ("missing_guardrails", _tamper(base, lambda r: r.pop("guardrails")), base),
            ("none_guardrails", _tamper(base, lambda r: r.__setitem__("guardrails", None)), base),
            ("missing_fab_gates", _tamper(base, lambda r: r.pop("fab_gates")), base),
            ("none_fab_gates", _tamper(base, lambda r: r.__setitem__("fab_gates", None)), base),
            ("missing_pcb_dfm", _tamper(base, lambda r: r.pop("pcb_dfm")), base),
            ("none_pcb_dfm", _tamper(base, lambda r: r.__setitem__("pcb_dfm", None)), base),
            ("guardrails_needs_review_zero", t_gr_zero, base),
            ("guardrails_needs_review_none", t_gr_none, base),
            (
                "review_reasons_empty_dict",
                _tamper(base_unk_k, lambda r: r["gate_decision"].__setitem__("review_reasons", [{}])),
                base_unk_k,
            ),
            (
                "blocking_reasons_empty_dict",
                _tamper(f6_trap, lambda r: r["gate_decision"].__setitem__("blocking_reasons", [{}])),
                f6_trap,
            ),
            (
                "review_reason_wrong_severity",
                _tamper(
                    base_unk_k,
                    lambda r: r["gate_decision"]["review_reasons"][0].__setitem__("severity", "blocker"),
                ),
                base_unk_k,
            ),
            (
                "review_reason_wrong_code",
                _tamper(
                    base_unk_k,
                    lambda r: r["gate_decision"]["review_reasons"][0].__setitem__("code", "WRONG_CODE"),
                ),
                base_unk_k,
            ),
            (
                "bom_ok_with_unknown_reasons",
                _tamper(base, lambda r: (r["bom_cost"].__setitem__("unknown_reasons", ["still unknown"]))),
                base,
            ),
            (
                "bom_ok_with_smd_unknown_parts_1",
                _tamper(base, lambda r: r["bom_cost"]["summary"].__setitem__("smd_unknown_parts", 1)),
                base,
            ),
            (
                "bom_ok_with_null_k_and_extended_parts",
                _tamper(
                    base_unk_k,
                    lambda r: (
                        r["bom_cost"].__setitem__("status", "ok"),
                        r["bom_cost"].__setitem__("unknown_reasons", []),
                        r.update({k: copy.deepcopy(base[k]) for k in ("exit_code", "status", "gate_decision")}),
                    ),
                ),
                base_unk_k,
            ),
            (
                "bom_parts_summary_mismatch",
                _tamper(
                    base,
                    lambda r: r["bom_cost"]["summary"].__setitem__(
                        "smd_extended_parts", r["bom_cost"]["summary"]["smd_extended_parts"] + 1
                    ),
                ),
                base,
            ),
            (
                "dfm_fail_check_zero_fail_count",
                _tamper(
                    f6_trap,
                    lambda r: (
                        r["pcb_dfm"]["summary"].__setitem__("fail_count", 0),
                        r["pcb_dfm"].__setitem__("status", "PASS"),
                    ),
                ),
                f6_trap,
            ),
            (
                "dfm_missing_rule_dfm05",
                _tamper(
                    base,
                    lambda r: (
                        r["pcb_dfm"].__setitem__(
                            "checks", [c for c in r["pcb_dfm"]["checks"] if c["rule_id"] != "DFM-05"]
                        ),
                        r["pcb_dfm"]["summary"].__setitem__("pass_count", 4),
                    ),
                ),
                base,
            ),
            (
                "fab_gates_warning_zero_review_count",
                _tamper(
                    base,
                    lambda r: r["fab_gates"]["free_pcb_coupon_2026"]["findings"].append(
                        {"code": "FAKE_WARN", "severity": "warning", "message": "warn"}
                    ),
                ),
                base,
            ),
            (
                "readonly_sha_before_after_conflict",
                _tamper(base, lambda r: r.__setitem__("readonly_sha256_before", "0" * 64)),
                base,
            ),
        ]

        for label, tampered, partner in cases:
            for mode in ("revision", "cross_project"):
                with self.subTest(case=label, mode=mode):
                    self._assert_not_comparable_zeroed(
                        diff_gate_reports(partner, tampered, comparison_mode=mode),
                        f"{label}:fwd:{mode}",
                    )
                    self._assert_not_comparable_zeroed(
                        diff_gate_reports(tampered, partner, comparison_mode=mode),
                        f"{label}:rev:{mode}",
                    )

        # Three-entrypoint parity on missing-bom & guardrails mismatch
        for label, partner, tampered in (
            ("missing_bom", base_unk_k, t_missing_bom),
            ("gr_zero", base, t_gr_zero),
        ):
            for res_d in self._assert_three_entrypoint_parity(partner, tampered).values():
                self._assert_not_comparable_zeroed(res_d, f"{label}_3ep_fwd")
            for res_d in self._assert_three_entrypoint_parity(tampered, partner).values():
                self._assert_not_comparable_zeroed(res_d, f"{label}_3ep_rev")

        # Localized message text changes MUST remain comparable when (code, pillar, severity) match
        msg_changed = copy.deepcopy(base_unk_k)
        self.assertTrue(msg_changed["gate_decision"]["review_reasons"])
        msg_changed["gate_decision"]["review_reasons"][0]["message"] = "已改写的本地化提示文案（语义键未变）"
        d_msg = diff_gate_reports(base_unk_k, msg_changed)
        self.assertTrue(d_msg["comparable"])
        self.assertEqual(d_msg["verdict"], "unchanged")

        # Positive guards: v1.1 weak match, v1.1 vs v1.2, needs_board_selection, E01, comparison_board
        sb = {
            "board_id": "b1",
            "board_title": "MainBoard",
            "pcb_uuid": "bu-1",
            "pcb_title": "PCB1",
            "pcb_file": "pcb/PCB1.epcb2",
        }
        v11_b = _legacy_v11_report(project_name="leg_proj", selected_board=sb, exit_code=EXIT_UNKNOWN, status="needs_attention")
        v11_a = _legacy_v11_report(project_name="leg_proj", selected_board=sb, exit_code=EXIT_OK, status="ok")
        d_v11 = diff_gate_reports(v11_b, v11_a)
        self.assertTrue(d_v11["comparable"])
        self.assertEqual(d_v11["identity_confidence"], "weak")
        self.assertEqual(d_v11["verdict"], "improved_to_pass")

        v12_a = copy.deepcopy(v11_a)
        v12_a["report_schema_version"] = REPORT_SCHEMA_VERSION
        v12_a["inspection"]["project_uuid"] = "pu-v12"
        v12_a["inspection"]["status"] = "ok"
        v12_a["board_identity"] = {
            "project_uuid": "pu-v12",
            "project_name": "leg_proj",
            "board_uuid": "bu-1",
            "selected_board_id": "b1",
            "board_name": "MainBoard",
            "pcb_title": "PCB1",
            "pcb_file": "pcb/PCB1.epcb2",
        }
        v12_a["pcb_dfm"]["unverified_geometry"] = {"unverified_outline_count": 0}
        v12_a["guardrails"] = {
            "summary": {"evaluated_rc_count": 0, "blocked_count": 0, "needs_review_count": 0, "safe_candidate_count": 0},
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
        v12_a["gate_decision"] = copy.deepcopy(_OK_GD)
        v12_a["fab_gates"] = {
            "fab_manufacturability": {"manufacturable": "eligible", "recommended_smt_tier": "economic", "notes": []},
            "free_pcb_coupon_2026": {"status": "eligible", "blocker_count": 0, "review_count": 0, "findings": []},
            "economic_smt_2026": {"status": "eligible", "blocker_count": 0, "review_count": 0, "findings": []},
            "gate_decision": copy.deepcopy(_OK_GD),
        }
        d_11_12 = diff_gate_reports(v11_b, v12_a)
        self.assertTrue(d_11_12["comparable"])
        self.assertEqual(d_11_12["identity_confidence"], "weak")
        self.assertEqual(d_11_12["verdict"], "improved_to_pass")

        f2_unsel = audit_board(FIXTURE2, order_config=ORDER_ECO)
        self.assertEqual(f2_unsel["status"], "needs_board_selection")
        d_unsel = diff_gate_reports(f2_unsel, base)
        self.assertFalse(d_unsel["comparable"])
        self.assertIn("unselected_board", d_unsel["incomparable_reasons"])

        with patch("jlc_fabgate.audit._check_readonly_after", return_value=("deadbeef" * 8, False)):
            f6_ro = audit_board(FIXTURE6, order_config=ORDER_DFM_TRAP)
            f1_ro = audit_board(FIXTURE1, order_config=ORDER_ECO)
        d_2_3 = diff_gate_reports(f6_trap, f6_ro)
        self.assertFalse(d_2_3["comparable"])
        self.assertEqual(d_2_3["verdict"], "regressed")
        self.assertIsNone(d_2_3["revision_attributable"])
        self.assertIsNone(d_2_3["revision_attribution_reason"])
        d_3_0 = diff_gate_reports(f1_ro, base)
        self.assertFalse(d_3_0["comparable"])
        self.assertEqual(d_3_0["verdict"], "unchanged")

        d_cmp = diff_gate_reports(f6_trap, comparison_board(FIXTURE6, ORDER_DFM_TRAP))
        self.assertTrue(d_cmp["comparable"])
        self.assertEqual(d_cmp["verdict"], "improved_still_blocked")

    # ------------------------------------------------------------------
    # P1-04: Revision attribution gate (context-only, revoked, re-exported)
    # ------------------------------------------------------------------
    def test_p1_04_revision_attribution_gate_and_three_entrypoint_parity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1) Three native M2-GATE R1 Appendix A repros on unchanged fixture1
            f1_base = audit_board(FIXTURE1, order_config=ORDER_ECO)
            f1_unk_k = audit_board(FIXTURE1, order_config={**ORDER_ECO, "full_reel_coupon_k": None})
            pcb_g50, pg50_sha = self._make_pcb_xlsx(root / "f1_pcb_green.xlsx", dims="50.00x40.00mm")
            pcb_r50, pr50_sha = self._make_pcb_xlsx(root / "f1_pcb_red.xlsx", dims="50.00x40.00mm", error=True)
            smt_r50, sr50_sha = self._make_smt_xlsx(root / "f1_smt_red.xlsx", dims="50.00x40.00mm", error=True)

            f1_red_bound = self._audit_with_binding(
                FIXTURE1, ORDER_ECO, [(pcb_g50, "pcb", pg50_sha), (smt_r50, "smt", sr50_sha)]
            )
            f1_unbound = audit_board(FIXTURE1, order_config=ORDER_ECO, jlc_dfm_reports=[pcb_g50, smt_r50])

            native_repros = [
                ("order_only", f1_unk_k, f1_base, ["order_config_sha256"]),
                ("unbound", f1_red_bound, f1_unbound, ["jlc_dfm_reports_sha256"]),
                ("dropped_report", f1_red_bound, f1_base, ["jlc_dfm_reports_sha256"]),
            ]
            for label, b_rep, a_rep, exp_fields in native_repros:
                with self.subTest(native_repro=label):
                    self.assertEqual(b_rep["exit_code"], EXIT_UNKNOWN, label)
                    self.assertEqual(a_rep["exit_code"], EXIT_OK, label)
                    res_map = self._assert_three_entrypoint_parity(b_rep, a_rep, modes=("revision",))
                    self._assert_not_attributed_contract(
                        res_map["revision"],
                        expected_reason="context_only_change",
                        expected_exit_transition={"before": 2, "after": 0},
                        expected_status_transition={"before": "needs_attention", "after": "ok"},
                        expected_changed_fields=exp_fields,
                        expected_project_unchanged=True,
                    )

            # 2) Real revision (H1 != H2) + legitimately re-exported verified_bound reports -> positive!
            p_v1 = _write_same_board(root / "rev_v1", height_mm=40.0, width_mm=50.0)
            p_v2 = _write_same_board(root / "rev_v2", height_mm=41.0, width_mm=50.0)
            self.assertNotEqual(compute_dir_sha256(p_v1), compute_dir_sha256(p_v2))

            v1_pcb_r, v1_pr_sha = self._make_pcb_xlsx(root / "v1_pcb_r.xlsx", dims="50.00x40.00mm", error=True)
            v2_pcb_g, v2_pg_sha = self._make_pcb_xlsx(root / "v2_pcb_g.xlsx", dims="50.00x41.00mm")
            v1_pcb_g, v1_pg_sha = self._make_pcb_xlsx(root / "v1_pcb_g.xlsx", dims="50.00x40.00mm")
            v1_smt_r, v1_sr_sha = self._make_smt_xlsx(root / "v1_smt_r.xlsx", dims="50.00x40.00mm", error=True)
            v2_smt_g, v2_sg_sha = self._make_smt_xlsx(root / "v2_smt_g.xlsx", dims="50.00x41.00mm")

            # Scenario 1: red PCB (v1) -> re-exported green PCB (v2)
            r_v1_red_pcb = self._audit_with_binding(p_v1, ORDER_ECO, [(v1_pcb_r, "pcb", v1_pr_sha)])
            r_v2_grn_pcb = self._audit_with_binding(p_v2, ORDER_ECO, [(v2_pcb_g, "pcb", v2_pg_sha)])
            s1_res = self._assert_three_entrypoint_parity(r_v1_red_pcb, r_v2_grn_pcb, modes=("revision",))["revision"]
            self.assertEqual(s1_res["verdict"], "improved_to_pass")
            self.assertTrue(s1_res["comparable"])
            self.assertIs(s1_res["revision_attributable"], True)
            self.assertEqual(s1_res["revision_attribution_reason"], "reexported_bound_evidence")
            self.assertIs(s1_res["project_content_unchanged"], False)
            self.assertIs(s1_res["context_consistent"], False)
            self.assertEqual([c["field"] for c in s1_res["context_changes"]], ["jlc_dfm_reports_sha256"])
            self.assertIn("重导了覆盖原有类型的已绑定官方报告", s1_res["verdict_reason"])
            self.assertNotIn("⚠", s1_res["verdict_reason"])

            # Scenario 2: {pcb, smt} with red SMT (v1) -> re-exported {pcb, smt} all green (v2)
            r_v1_dual = self._audit_with_binding(
                p_v1, ORDER_ECO, [(v1_pcb_g, "pcb", v1_pg_sha), (v1_smt_r, "smt", v1_sr_sha)]
            )
            r_v2_dual = self._audit_with_binding(
                p_v2, ORDER_ECO, [(v2_pcb_g, "pcb", v2_pg_sha), (v2_smt_g, "smt", v2_sg_sha)]
            )
            s2_res = diff_gate_reports(r_v1_dual, r_v2_dual)
            self.assertEqual(s2_res["verdict"], "improved_to_pass")
            self.assertIs(s2_res["revision_attributable"], True)
            self.assertEqual(s2_res["revision_attribution_reason"], "reexported_bound_evidence")
            self.assertIs(s2_res["project_content_unchanged"], False)

            # Scenario 3: no report with local 9mm fail -> 10mm fix + added verified_bound green PCB
            p_9mm = _write_same_board(root / "rev_9mm", height_mm=9.0, width_mm=40.0)
            p_10mm = _write_same_board(root / "rev_10mm", height_mm=10.0, width_mm=40.0)
            r_9mm_nrep = audit_board(p_9mm, order_config=ORDER_ECO)
            pcb_10mm_g, p10_sha = self._make_pcb_xlsx(root / "pcb_10mm_g.xlsx", dims="40.00x10.00mm")
            r_10mm_bound = self._audit_with_binding(p_10mm, ORDER_ECO, [(pcb_10mm_g, "pcb", p10_sha)])
            s3_res = diff_gate_reports(r_9mm_nrep, r_10mm_bound)
            self.assertEqual(s3_res["verdict"], "improved_to_pass")
            self.assertIs(s3_res["revision_attributable"], True)
            self.assertEqual(s3_res["revision_attribution_reason"], "reexported_bound_evidence")

            # 3) Real revision (H1 != H2) + revoked/downgraded evidence or core context change -> blocked!
            r_v2_unbound = audit_board(p_v2, order_config=ORDER_ECO, jlc_dfm_reports=[v2_pcb_g])
            r_v2_nrep = audit_board(p_v2, order_config=ORDER_ECO)
            r_10mm_unk_k = audit_board(p_10mm, order_config=ORDER_ECO)
            r_9mm_unk_k = audit_board(p_9mm, order_config={**ORDER_ECO, "full_reel_coupon_k": None})

            rev_neg_cases = [
                ("dropped_smt_type", r_v1_dual, r_v2_grn_pcb, "evidence_revoked_or_downgraded", ["jlc_dfm_reports_sha256"]),
                ("downgraded_to_unbound", r_v1_red_pcb, r_v2_unbound, "evidence_revoked_or_downgraded", ["jlc_dfm_reports_sha256"]),
                ("dropped_all_reports", r_v1_red_pcb, r_v2_nrep, "evidence_revoked_or_downgraded", ["jlc_dfm_reports_sha256"]),
                ("core_order_changed", r_9mm_unk_k, r_10mm_unk_k, "core_context_changed", ["order_config_sha256"]),
            ]
            for label, b_rep, a_rep, exp_reason, exp_fields in rev_neg_cases:
                with self.subTest(real_rev_negative=label):
                    d_neg = diff_gate_reports(b_rep, a_rep)
                    self._assert_not_attributed_contract(
                        d_neg,
                        expected_reason=exp_reason,
                        expected_exit_transition={"before": 2, "after": 0},
                        expected_status_transition={"before": "needs_attention", "after": "ok"},
                        expected_changed_fields=exp_fields,
                        expected_project_unchanged=False,
                    )

            # 4) Regression protection & cross-project protection & same-context positive guard
            f1_new_red = self._audit_with_binding(FIXTURE1, ORDER_ECO, [(pcb_r50, "pcb", pr50_sha)])
            d_reg = diff_gate_reports(f1_base, f1_new_red)
            self.assertEqual(d_reg["verdict"], "regressed")
            self.assertEqual(d_reg["actions_delta"]["resolved_count"], 0)
            self.assertIs(d_reg["revision_attributable"], False)
            self.assertEqual(d_reg["revision_attribution_reason"], "context_only_change")

            d_xp = diff_gate_reports(f1_unk_k, f1_base, comparison_mode="cross_project")
            self.assertEqual(d_xp["verdict"], "cross_project_comparison")
            self.assertIsNone(d_xp["revision_attributable"])
            self.assertIsNone(d_xp["revision_attribution_reason"])

            d_same_ctx = diff_gate_reports(r_9mm_nrep, r_10mm_unk_k)
            self.assertEqual(d_same_ctx["verdict"], "improved_to_pass")
            self.assertIs(d_same_ctx["revision_attributable"], True)
            self.assertEqual(d_same_ctx["revision_attribution_reason"], "same_context")
            self.assertIs(d_same_ctx["project_content_unchanged"], False)


if __name__ == "__main__":
    unittest.main()
