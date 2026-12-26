"""Regression tests for M1-fix4 (Codex R2 P1-E and P1-F).

Covers:
- P1-E: Reject empty, blank/non-string, selected_board_id-only, and missing-project-identity
  normal single-board reports in both `revision` and `cross_project` modes, bidirectionally,
  across Core, CLI, and stdio MCP entry points; also enforce verifiable board identity on
  legacy v1.1 reports in `cross_project` mode while preserving valid cross-project and v1.1
  weak-match positive cases.
- P1-F: Reuse `policy.py` (`decide_audit` / `decide_fab_gates`) in `_check_report_integrity`
  to reject contradictory reports across BOM unknown cost, guardrails review count, coupon /
  economic SMT needs_review or review_count, `fab_gates.gate_decision` mismatches, M1-fix3
  `unverified_outline_count`, invalid canvas unit, corrupt counter/container types, and
  reverse ok-pillars-vs-needs_attention contradictions. Verify Core/CLI/stdio MCP parity and
  preserve genuine same-board `improved_to_pass`, E01 fatal priority, `cross_project`, and
  `comparison_board` compatibility.

All synthetic .eprj3 and JSON files live inside TemporaryDirectory(); repo fixtures stay read-only.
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
SCRIPTS = ROOT / "scripts"
FIXTURES = ROOT / "fixtures"
for _p in (str(SRC), str(SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import generate_fixtures as gf  # noqa: E402
from refresh_showcase import comparison_board  # noqa: E402
from jlc_fabgate import EXIT_ERROR, EXIT_OK, EXIT_UNKNOWN  # noqa: E402
from jlc_fabgate.audit import REPORT_SCHEMA_VERSION, audit_board  # noqa: E402
from jlc_fabgate.eval_harness import diff_gate_reports, render_diff_markdown  # noqa: E402
from jlc_fabgate.parser import compute_dir_sha256  # noqa: E402

FIXTURE1 = FIXTURES / "fixture1_small_2layer"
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
_FAKE_REASON = {
    "code": "SYNTHETIC_REASON",
    "pillar": "fab_gates",
    "severity": "blocker",
    "message": "synthetic conflict",
}
_FAKE_REVIEW_REASON = {
    "code": "SYNTHETIC_REVIEW",
    "pillar": "fab_gates",
    "severity": "review",
    "message": "synthetic review",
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


def _audit_ro(project_path: Path, order_config: dict[str, Any]) -> dict[str, Any]:
    sha_before = compute_dir_sha256(project_path)
    report = audit_board(project_path, order_config=order_config)
    sha_after = compute_dir_sha256(project_path)
    if sha_before != sha_after:
        raise AssertionError(f"Read-only SHA-256 mutated for {project_path}")
    if report["status"] != "readonly_violation" and report.get("readonly_sha256_verified") is not True:
        raise AssertionError(f"Expected readonly_sha256_verified=True, got {report.get('readonly_sha256_verified')!r}")
    return report


def _write_same_board(proj: Path, height_mm: float, width_mm: float = 40.0) -> Path:
    """Write a minimal single-board .eprj3 with deterministic project & board identity fields."""
    data = gf._fp_two_pad_smd("fp", "R0402")
    data += gf._device("dev", "0402WGF1002TCE", "C60490", "0402")
    data += gf._std_pcb_header("uuid-PCB1", width_mm, height_mm)
    # Place components well inside 40 mm x 9 mm (h_mil ≈ 354.3): y=120/240 mil (> 2.6 mm from edges).
    data += gf._comp("c1", "R1", "dev", "fp", 1, {"1": "NET_A", "2": "NET_B"}, x=600, y=120)
    data += gf._comp("c2", "R2", "dev", "fp", 1, {"1": "NET_A", "2": "NET_B"}, x=600, y=240)
    data += [
        gf._track("A", 1, 580, 120, 580, 240, 10, "NET_A"),
        gf._track("B", 1, 620, 120, 620, 240, 10, "NET_B"),
    ]
    gf._write_project(proj, "m1_fix4_same_board", {"PCB1": data}, {"b1": "MainBoard"})
    return proj


def _legacy_v11_report(
    *,
    project_name: str | None = "legacy_proj",
    selected_board: dict[str, Any] | None = None,
    exit_code: int = EXIT_OK,
    status: str = "ok",
    eco_subtotal_fen: int | None = 5000,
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
                "eco_subtotal_fen": eco_subtotal_fen,
                "eco_after_safe_swap_fen": eco_subtotal_fen,
                "total_safe_saving_fen": 0,
            }
        },
        "agent_actions": [],
    }


def _set_matching_identity(
    report: dict[str, Any],
    *,
    selected_board: dict[str, Any],
    project_name: str | None,
    project_uuid: str | None = None,
) -> dict[str, Any]:
    out = copy.deepcopy(report)
    out["inspection"]["selected_board"] = selected_board
    out["inspection"]["project_name"] = project_name
    out["inspection"]["project_uuid"] = project_uuid

    def _clean(v: Any) -> str | None:
        if isinstance(v, str):
            s = v.strip()
            return s or None
        return None

    b_title = _clean(selected_board.get("board_title"))
    p_title = _clean(selected_board.get("pcb_title"))
    out["board_identity"] = {
        "project_uuid": _clean(project_uuid),
        "project_name": _clean(project_name),
        "board_uuid": _clean(selected_board.get("pcb_uuid")),
        "selected_board_id": _clean(selected_board.get("board_id")),
        "board_name": b_title or p_title,
        "pcb_title": p_title,
        "pcb_file": _clean(selected_board.get("pcb_file")),
    }
    return out


class TestM1Fix4DiffPolicy(unittest.TestCase):
    def setUp(self) -> None:
        self._f1_sha = compute_dir_sha256(FIXTURE1)
        self._f6_sha = compute_dir_sha256(FIXTURE6)

    def tearDown(self) -> None:
        self.assertEqual(compute_dir_sha256(FIXTURE1), self._f1_sha, "fixture1 mutated")
        self.assertEqual(compute_dir_sha256(FIXTURE6), self._f6_sha, "fixture6 mutated")

    def _assert_not_comparable_zeroed(
        self,
        diff: dict[str, Any],
        *,
        expected_reason: str | None = None,
    ) -> None:
        self.assertFalse(diff["comparable"])
        self.assertFalse(diff["identity_match"])
        self.assertEqual(diff["identity_confidence"], "none")
        self.assertEqual(diff["verdict"], "not_comparable")
        self.assertTrue(diff["incomparable_reasons"])
        if expected_reason is not None:
            self.assertIn(expected_reason, diff["incomparable_reasons"])

        vr = str(diff.get("verdict_reason", ""))
        for forbidden in ("improved_to_pass", "已消除", "修复成功", "--mode cross_project"):
            self.assertNotIn(forbidden, vr)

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
        for rid, chk in dd["checks"].items():
            self.assertIsNone(chk["changed"], rid)

        cd = diff["cost_delta_fen"]
        self.assertIsNone(cd["eco_subtotal_delta_fen"])
        self.assertIsNone(cd["eco_after_safe_swap_delta_fen"])
        self.assertIsNone(cd["total_safe_saving_delta_fen"])

        md = render_diff_markdown(diff)
        self.assertIn("not_comparable", md)
        self.assertNotIn("improved_to_pass", md)
        self.assertNotIn("已消除", md)

    def _assert_three_entrypoint_parity(
        self,
        before: dict[str, Any],
        after: dict[str, Any],
        *,
        modes: tuple[str, ...] = ("revision", "cross_project"),
    ) -> dict[str, dict[str, Any]]:
        results: dict[str, dict[str, Any]] = {}
        with tempfile.TemporaryDirectory() as td:
            bp = Path(td) / "before.json"
            ap = Path(td) / "after.json"
            bp.write_text(json.dumps(before, ensure_ascii=False), encoding="utf-8")
            ap.write_text(json.dumps(after, ensure_ascii=False), encoding="utf-8")
            for mode in modes:
                core_d = diff_gate_reports(before, after, comparison_mode=mode)
                cli_proc = _run_cli("diff", str(bp), str(ap), "--mode", mode, "--format", "json")
                self.assertEqual(cli_proc.returncode, EXIT_OK, cli_proc.stderr)
                cli_d = json.loads(cli_proc.stdout)
                self.assertEqual(cli_d, core_d, f"CLI mismatch for mode={mode}")

                mcp_d, is_err, exit_code = _call_mcp_stdio(
                    "diff_gate_reports",
                    {"before_report": str(bp), "after_report": str(ap), "comparison_mode": mode, "format": "json"},
                )
                self.assertFalse(is_err, f"MCP error for mode={mode}: {mcp_d}")
                self.assertEqual(exit_code, EXIT_OK, f"MCP exit_code for mode={mode}")
                self.assertEqual(mcp_d, core_d, f"MCP mismatch for mode={mode}")
                results[mode] = core_d
        return results

    # ------------------------------------------------------------------
    # P1-E: Empty / unverifiable board identity matrix & positive guards
    # ------------------------------------------------------------------
    def test_p1_e_empty_and_unverifiable_identity_blocked_both_modes_and_directions(self) -> None:
        a = _audit_ro(FIXTURE6, ORDER_ECO)
        b = _audit_ro(FIXTURE1, ORDER_ECO)
        self.assertEqual(b["exit_code"], EXIT_OK)
        self.assertEqual(b["status"], "ok")

        # 1) Exact Codex R2 repro: selected_board={}, board_identity={"project_name": ...}
        empty_codex = copy.deepcopy(b)
        empty_codex["inspection"]["selected_board"] = {}
        empty_codex["board_identity"] = {"project_name": b["inspection"]["project_name"]}

        # 2) Blank / None / non-string board fields
        blank_non_str = _set_matching_identity(
            b,
            selected_board={"board_id": "  ", "pcb_uuid": "", "board_title": None, "pcb_title": 123},
            project_name=b["inspection"]["project_name"],
        )

        # 3) Only selected_board_id="b1" (all 4 verifiable keys empty)
        only_board_id = _set_matching_identity(
            b,
            selected_board={"board_id": "b1"},
            project_name=b["inspection"]["project_name"],
        )

        # 4) Normal 1.2 single-board report missing project identity (project_name=None, project_uuid=None)
        missing_project = _set_matching_identity(
            b,
            selected_board=copy.deepcopy(b["inspection"]["selected_board"]),
            project_name=None,
            project_uuid=None,
        )

        variants = [
            ("codex_empty_selected_board", empty_codex, "missing_or_invalid_selected_board"),
            ("blank_and_non_string_fields", blank_non_str, "missing_or_invalid_selected_board"),
            ("only_selected_board_id", only_board_id, "insufficient_board_identity"),
            ("missing_project_identity", missing_project, "insufficient_board_identity"),
        ]
        for label, bad_rep, exp_reason in variants:
            for mode in ("revision", "cross_project"):
                with self.subTest(case=label, mode=mode):
                    d_after = diff_gate_reports(a, bad_rep, comparison_mode=mode)
                    self._assert_not_comparable_zeroed(d_after, expected_reason=exp_reason)
                    self.assertIn("insufficient_board_identity", d_after["incomparable_reasons"])

                    d_before = diff_gate_reports(bad_rep, a, comparison_mode=mode)
                    self._assert_not_comparable_zeroed(d_before, expected_reason=exp_reason)
                    self.assertIn("insufficient_board_identity", d_before["incomparable_reasons"])

        # Three-entrypoint parity for Codex R2 exact repro (both directions & modes)
        self._assert_three_entrypoint_parity(a, empty_codex)
        self._assert_three_entrypoint_parity(empty_codex, a)

        # 5) Legacy v1.1 reports with missing / empty / board_id-only selected_board rejected in cross_project
        v11_valid = _legacy_v11_report(
            project_name="leg_a",
            selected_board={
                "board_id": "b1",
                "board_title": "BoardA",
                "pcb_uuid": "bu-a",
                "pcb_title": "PCB1",
                "pcb_file": "pcb/PCB1.epcb2",
            },
            eco_subtotal_fen=8000,
        )
        v11_bad_cases = [
            ("v11_missing_sb", _legacy_v11_report(project_name="leg_b", selected_board=None, eco_subtotal_fen=3000)),
            ("v11_empty_sb", _legacy_v11_report(project_name="leg_b", selected_board={}, eco_subtotal_fen=3000)),
            (
                "v11_only_board_id",
                _legacy_v11_report(project_name="leg_b", selected_board={"board_id": "b1"}, eco_subtotal_fen=3000),
            ),
            (
                "v11_missing_project_name",
                _legacy_v11_report(
                    project_name=None,
                    selected_board={
                        "board_id": "b1",
                        "board_title": "BoardB",
                        "pcb_uuid": "bu-b",
                        "pcb_title": "PCB1",
                        "pcb_file": "pcb/PCB1.epcb2",
                    },
                    eco_subtotal_fen=3000,
                ),
            ),
        ]
        for label, v11_bad in v11_bad_cases:
            for mode in ("revision", "cross_project"):
                with self.subTest(case=label, mode=mode):
                    self._assert_not_comparable_zeroed(
                        diff_gate_reports(v11_valid, v11_bad, comparison_mode=mode),
                        expected_reason="insufficient_board_identity",
                    )
                    self._assert_not_comparable_zeroed(
                        diff_gate_reports(v11_bad, v11_valid, comparison_mode=mode),
                        expected_reason="insufficient_board_identity",
                    )

    def test_p1_e_positive_cross_project_and_v11_weak_match(self) -> None:
        a = _audit_ro(FIXTURE6, ORDER_ECO)
        b = _audit_ro(FIXTURE1, ORDER_ECO)

        xp = diff_gate_reports(a, b, comparison_mode="cross_project")
        self.assertTrue(xp["comparable"])
        self.assertEqual(xp["verdict"], "cross_project_comparison")
        self.assertFalse(xp["identity_match"])
        self.assertEqual(xp["identity_confidence"], "none")
        self.assertEqual(xp["actions_delta"]["resolved_count"], 0)
        self.assertIs(type(xp["dfm_delta"]["fail_count"]["delta"]), int)

        sb = {
            "board_id": "b1",
            "board_title": "MainBoard",
            "pcb_uuid": "bu-1",
            "pcb_title": "PCB1",
            "pcb_file": "pcb/PCB1.epcb2",
        }
        v11_b = _legacy_v11_report(project_name="leg_proj", selected_board=sb, exit_code=EXIT_UNKNOWN, status="needs_attention")
        v11_a = _legacy_v11_report(project_name="leg_proj", selected_board=sb, exit_code=EXIT_OK, status="ok")
        d_11_11 = diff_gate_reports(v11_b, v11_a)
        self.assertTrue(d_11_11["comparable"])
        self.assertTrue(d_11_11["identity_match"])
        self.assertEqual(d_11_11["identity_confidence"], "weak")
        self.assertEqual(d_11_11["verdict"], "improved_to_pass")

        v12_a = copy.deepcopy(v11_a)
        v12_a["report_schema_version"] = REPORT_SCHEMA_VERSION
        v12_a["inspection"]["project_uuid"] = "pu-v12"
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
            "gate_decision": copy.deepcopy(_OK_GD),
        }
        v12_a["board_identity"] = {
            "project_uuid": "pu-v12",
            "project_name": "leg_proj",
            "board_uuid": "bu-1",
            "selected_board_id": "b1",
            "board_name": "MainBoard",
            "pcb_title": "PCB1",
            "pcb_file": "pcb/PCB1.epcb2",
        }
        v12_a["gate_decision"] = copy.deepcopy(_OK_GD)
        d_11_12 = diff_gate_reports(v11_b, v12_a)
        self.assertTrue(d_11_12["comparable"])
        self.assertTrue(d_11_12["identity_match"])
        self.assertEqual(d_11_12["identity_confidence"], "weak")
        self.assertEqual(d_11_12["verdict"], "improved_to_pass")

    # ------------------------------------------------------------------
    # P1-F: Unified policy.py consistency matrix & positive guards
    # ------------------------------------------------------------------
    def test_p1_f_policy_contradictions_and_corrupt_types_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p_bad = _write_same_board(Path(td) / "rev_9mm", height_mm=9.0, width_mm=40.0)
            p_good = _write_same_board(Path(td) / "rev_10mm", height_mm=10.0, width_mm=40.0)

            before_blk = _audit_ro(p_bad, ORDER_ECO)
            after_ok = _audit_ro(p_good, ORDER_ECO)
            self.assertEqual(before_blk["exit_code"], EXIT_UNKNOWN)
            self.assertEqual(before_blk["status"], "needs_attention")
            self.assertEqual(after_ok["exit_code"], EXIT_OK)
            self.assertEqual(after_ok["status"], "ok")

            # Also build real fixture1 ok/0 and Codex R2 BOM-unknown forged ok/0
            f1_ok = _audit_ro(FIXTURE1, ORDER_ECO)
            self.assertEqual(f1_ok["exit_code"], EXIT_OK)
            f1_bom_unk = _audit_ro(FIXTURE1, {**ORDER_ECO, "full_reel_coupon_k": None})
            self.assertEqual(f1_bom_unk["bom_cost"]["status"], "unknown")
            f1_bom_forged = {**copy.deepcopy(f1_bom_unk), "status": "ok", "exit_code": EXIT_OK, "gate_decision": copy.deepcopy(_OK_GD)}

            # Same-board BOM-unknown forged ok/0 (for before_blk -> forged improved_to_pass probe)
            same_bom_unk = _audit_ro(p_good, {**ORDER_ECO, "full_reel_coupon_k": None})
            self.assertEqual(same_bom_unk["bom_cost"]["status"], "unknown")
            same_bom_forged = {
                **copy.deepcopy(same_bom_unk),
                "status": "ok",
                "exit_code": EXIT_OK,
                "gate_decision": copy.deepcopy(_OK_GD),
            }

            def _tamper(fn: Any, base: dict[str, Any] = after_ok) -> dict[str, Any]:
                out = copy.deepcopy(base)
                fn(out)
                return out

            cases: list[tuple[str, dict[str, Any]]] = [
                ("codex_bom_unknown_forged_ok", same_bom_forged),
                ("guardrails_needs_review_count_1", _tamper(lambda r: r["guardrails"]["summary"].__setitem__("needs_review_count", 1))),
                ("coupon_status_needs_review", _tamper(lambda r: r["fab_gates"]["free_pcb_coupon_2026"].__setitem__("status", "needs_review"))),
                ("coupon_review_count_1", _tamper(lambda r: r["fab_gates"]["free_pcb_coupon_2026"].__setitem__("review_count", 1))),
                ("eco_smt_status_needs_review", _tamper(lambda r: r["fab_gates"]["economic_smt_2026"].__setitem__("status", "needs_review"))),
                ("eco_smt_review_count_1", _tamper(lambda r: r["fab_gates"]["economic_smt_2026"].__setitem__("review_count", 1))),
                ("fg_gd_exit0_status_needs_attention", _tamper(lambda r: r["fab_gates"]["gate_decision"].__setitem__("status", "needs_attention"))),
                ("fg_gd_exit0_nonempty_blocking", _tamper(lambda r: r["fab_gates"]["gate_decision"].__setitem__("blocking_reasons", [_FAKE_REASON]))),
                ("fg_gd_exit0_nonempty_review", _tamper(lambda r: r["fab_gates"]["gate_decision"].__setitem__("review_reasons", [_FAKE_REVIEW_REASON]))),
                ("fg_gd_missing_on_v12", _tamper(lambda r: r["fab_gates"].pop("gate_decision", None))),
                ("fg_gd_none_on_v12", _tamper(lambda r: r["fab_gates"].__setitem__("gate_decision", None))),
                (
                    "m1_fix3_unverified_outline_count_1",
                    _tamper(lambda r: r["pcb_dfm"].setdefault("unverified_geometry", {}).__setitem__("unverified_outline_count", 1)),
                ),
                ("canvas_unit_valid_false", _tamper(lambda r: r["inspection"].setdefault("canvas", {}).__setitem__("unit_valid", False))),
                ("corrupt_review_count_str", _tamper(lambda r: r["fab_gates"]["free_pcb_coupon_2026"].__setitem__("review_count", "oops"))),
                ("corrupt_needs_review_count_bool", _tamper(lambda r: r["guardrails"]["summary"].__setitem__("needs_review_count", True))),
                (
                    "corrupt_unverified_outline_neg",
                    _tamper(lambda r: r["pcb_dfm"].setdefault("unverified_geometry", {}).__setitem__("unverified_outline_count", -1)),
                ),
                ("corrupt_eco_review_count_float", _tamper(lambda r: r["fab_gates"]["economic_smt_2026"].__setitem__("review_count", 1.5))),
                ("corrupt_fab_gates_not_dict", _tamper(lambda r: r.__setitem__("fab_gates", "corrupt"))),
                ("corrupt_guardrails_not_dict", _tamper(lambda r: r.__setitem__("guardrails", []))),
                ("corrupt_unknown_reasons_str", _tamper(lambda r: r["bom_cost"].__setitem__("unknown_reasons", "oops"))),
                ("corrupt_advisory_reasons_item", _tamper(lambda r: r["gate_decision"].__setitem__("advisory_reasons", ["not-a-dict"]))),
                (
                    "reverse_clean_pillars_as_na_empty_reasons",
                    _tamper(
                        lambda r: r.update(
                            {
                                "exit_code": EXIT_UNKNOWN,
                                "status": "needs_attention",
                                "gate_decision": {
                                    "exit_code": EXIT_UNKNOWN,
                                    "status": "needs_attention",
                                    "blocking_reasons": [],
                                    "review_reasons": [],
                                    "advisory_reasons": [],
                                },
                            }
                        )
                    ),
                ),
                (
                    "reverse_clean_pillars_as_na_fake_reason",
                    _tamper(
                        lambda r: r.update(
                            {
                                "exit_code": EXIT_UNKNOWN,
                                "status": "needs_attention",
                                "gate_decision": {
                                    "exit_code": EXIT_UNKNOWN,
                                    "status": "needs_attention",
                                    "blocking_reasons": [_FAKE_REASON],
                                    "review_reasons": [],
                                    "advisory_reasons": [],
                                },
                            }
                        )
                    ),
                ),
                (
                    "na_missing_expected_review_reasons",
                    _tamper(
                        lambda r: r["gate_decision"].__setitem__("review_reasons", []),
                        base=same_bom_unk,
                    ),
                ),
                (
                    "inspection_error_claimed_as_na",
                    _tamper(
                        lambda r: (
                            r["inspection"].__setitem__("status", "error"),
                            r.update(
                                {
                                    "exit_code": EXIT_UNKNOWN,
                                    "status": "needs_attention",
                                    "gate_decision": {
                                        "exit_code": EXIT_UNKNOWN,
                                        "status": "needs_attention",
                                        "blocking_reasons": [_FAKE_REASON],
                                        "review_reasons": [],
                                        "advisory_reasons": [],
                                    },
                                }
                            ),
                        )
                    ),
                ),
            ]

            for label, tampered in cases:
                for mode in ("revision", "cross_project"):
                    with self.subTest(case=label, mode=mode):
                        d_after = diff_gate_reports(before_blk, tampered, comparison_mode=mode)
                        self._assert_not_comparable_zeroed(d_after, expected_reason="report_internal_inconsistency")
                        d_before = diff_gate_reports(tampered, before_blk, comparison_mode=mode)
                        self._assert_not_comparable_zeroed(d_before, expected_reason="report_internal_inconsistency")

            # Three-entrypoint parity for Codex R2 bom repro and M1-fix3 unverified_outline_count=1
            self._assert_three_entrypoint_parity(f1_bom_unk, f1_bom_forged)
            self._assert_three_entrypoint_parity(
                before_blk,
                _tamper(lambda r: r["pcb_dfm"].setdefault("unverified_geometry", {}).__setitem__("unverified_outline_count", 1)),
            )

            # Positive guard: genuine same-board <10mm -> 10.0mm returns improved_to_pass across Core/CLI/stdio MCP
            pos_res = self._assert_three_entrypoint_parity(before_blk, after_ok, modes=("revision",))
            pos_diff = pos_res["revision"]
            self.assertTrue(pos_diff["comparable"])
            self.assertTrue(pos_diff["identity_match"])
            self.assertEqual(pos_diff["verdict"], "improved_to_pass")

            # Verify fixture1 ok/0 baseline vs itself is unchanged (clean full 1.2 bidirectional policy check)
            d_self = diff_gate_reports(f1_ok, copy.deepcopy(f1_ok))
            self.assertTrue(d_self["comparable"])
            self.assertEqual(d_self["verdict"], "unchanged")

    def test_p1_f_positive_e01_priority_and_comparison_board(self) -> None:
        r6_na = _audit_ro(FIXTURE6, ORDER_DFM_TRAP)
        r1_ok = _audit_ro(FIXTURE1, ORDER_ECO)
        with patch("jlc_fabgate.audit._check_readonly_after", return_value=("deadbeef" * 8, False)):
            r6_ro = _audit_ro(FIXTURE6, ORDER_DFM_TRAP)
            r1_ro = _audit_ro(FIXTURE1, ORDER_ECO)

        # Even if a fatal report carries corrupt pillar counters, E01 priority stays preserved
        r6_ro_corrupt_pillar = copy.deepcopy(r6_ro)
        r6_ro_corrupt_pillar["fab_gates"] = {"free_pcb_coupon_2026": {"review_count": "oops"}}
        d_2_to_3 = diff_gate_reports(r6_na, r6_ro_corrupt_pillar)
        self.assertFalse(d_2_to_3["comparable"])
        self.assertEqual(d_2_to_3["verdict"], "regressed")

        d_3_to_0 = diff_gate_reports(r1_ro, r1_ok)
        self.assertFalse(d_3_to_0["comparable"])
        self.assertEqual(d_3_to_0["verdict"], "unchanged")

        # Showcase compatibility: fixture6 vs comparison_board remains improved_still_blocked
        after_cmp = comparison_board(FIXTURE6, ORDER_DFM_TRAP)
        d_cmp = diff_gate_reports(r6_na, after_cmp)
        self.assertTrue(d_cmp["comparable"])
        self.assertTrue(d_cmp["identity_match"])
        self.assertEqual(d_cmp["verdict"], "improved_still_blocked")


if __name__ == "__main__":
    unittest.main()
