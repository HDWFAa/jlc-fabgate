"""Milestone 1 / T1.4 (F03) regression tests: report identity constraints, context change gate, and dual diff modes."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures"
SRC = ROOT / "src"
SCRIPTS = ROOT / "scripts"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from refresh_showcase import comparison_board
from jlc_fabgate import EXIT_ERROR, EXIT_OK, EXIT_UNKNOWN
from jlc_fabgate.audit import REPORT_SCHEMA_VERSION, audit_board
from jlc_fabgate.catalog import DEFAULT_CATALOG_PATH
from jlc_fabgate.eval_harness import diff_gate_reports, render_diff_markdown
from jlc_fabgate.mcp_server import handle_jsonrpc_message
from jlc_fabgate.parser import compute_dir_sha256, inspect_eprj3
from jlc_fabgate.rules import DEFAULT_RULES_PATH
from test_parser import _make_minimal_eprj3, _rec


def _legacy_v11_report(
    *,
    project_name: str = "legacy_proj",
    selected_board: dict | None = None,
    exit_code: int = 0,
    status: str = "ok",
    actions: list[dict] | None = None,
    eco_subtotal_fen: int | None = 5000,
    eco_after_fen: int | None = 5000,
    saving_fen: int | None = 0,
    dfm_status: str = "PASS",
    fail_count: int = 0,
    warn_count: int = 0,
) -> dict:
    """Construct a v1.1 report without report_schema_version, board_identity, or evaluation_context."""
    insp: dict = {"project_name": project_name}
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
            "status": dfm_status,
            "summary": {
                "pass_count": 5 - fail_count - warn_count,
                "warn_count": warn_count,
                "fail_count": fail_count,
                "routed_net_count": 2,
                "total_net_count": 2,
                "min_edge_clearance_mm": 1.2,
            },
            "checks": [{"rule_id": f"DFM-0{i}", "status": "PASS", "findings": []} for i in range(1, 6)],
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


def _make_action(aid: str, prio: str = "P0_BLOCKER", code: str = "RULE", summary: str = "issue") -> dict:
    return {
        "action_id": aid,
        "action_type": "fix_item",
        "rule_code": code,
        "priority": prio,
        "pillar": "pcb_dfm",
        "target_scope": "board",
        "targets": ["B1"],
        "untrusted_data": {},
        "summary": summary,
        "suggested_fix": "fix",
        "safety_constraint": "readonly",
    }


def _set_project_uuid(proj_dir: Path, *, top_uuid: str | None = None, profile_uuid: str | None = None, name: str | None = None) -> None:
    idx_path = next(proj_dir.glob("*.eprj3"))
    data = json.loads(idx_path.read_text(encoding="utf-8"))
    if top_uuid is not None:
        data["uuid"] = top_uuid
    elif "uuid" in data:
        del data["uuid"]
    profile = data.setdefault("profile", {})
    if profile_uuid is not None:
        profile["uuid"] = profile_uuid
    elif "uuid" in profile:
        del profile["uuid"]
    if name is not None:
        data["name"] = name
    idx_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


class DiffIdentityAndContextTest(unittest.TestCase):
    def _run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "PYTHONPATH": str(SRC), "PYTHONDONTWRITEBYTECODE": "1"}
        return subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-m", "jlc_fabgate.cli", *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
        )

    def _call_mcp_diff(self, arguments: dict) -> tuple[str | dict, bool, int]:
        resp = handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "diff_gate_reports", "arguments": arguments},
            }
        )
        assert resp is not None
        res = resp["result"]
        raw_text = res["content"][0]["text"]
        is_err = bool(res["isError"])
        exit_code = int(res["_meta"]["exit_code"])
        if arguments.get("format") == "md" and not is_err:
            return raw_text, is_err, exit_code
        return json.loads(raw_text), is_err, exit_code

    def _assert_not_comparable_zeroed(self, diff: dict) -> None:
        self.assertFalse(diff["comparable"])
        self.assertFalse(diff["identity_match"])
        self.assertEqual(diff["identity_confidence"], "none")
        self.assertEqual(diff["verdict"], "not_comparable")
        self.assertTrue(diff["incomparable_reasons"])
        self.assertNotIn("improved_to_pass", diff["verdict_reason"])
        self.assertNotIn("已消除", diff["verdict_reason"])
        self.assertNotIn("修复成功", diff["verdict_reason"])

        ad = diff["actions_delta"]
        self.assertEqual(ad["resolved"], [])
        self.assertEqual(ad["resolved_count"], 0)
        self.assertEqual(ad["resolved_details"], [])
        self.assertEqual(ad["remaining"], [])
        self.assertEqual(ad["remaining_count"], 0)
        self.assertEqual(ad["newly_introduced"], [])
        self.assertEqual(ad["newly_introduced_count"], 0)
        self.assertEqual(ad["newly_introduced_details"], [])
        self.assertEqual(ad["escalated_actions"], [])
        self.assertEqual(ad["escalated_count"], 0)
        self.assertEqual(ad["escalated_to_p0_count"], 0)
        self.assertEqual(ad["rule_changed_actions"], [])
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
        for chk in dd["checks"].values():
            self.assertIsNone(chk["changed"])

        cd = diff["cost_delta_fen"]
        self.assertIsNone(cd["eco_subtotal_delta_fen"])
        self.assertIsNone(cd["eco_after_safe_swap_delta_fen"])
        self.assertIsNone(cd["total_safe_saving_delta_fen"])

    def test_01_f03_codex_fixture6_vs_fixture1_blocked_all_entrypoints(self) -> None:
        f6 = FIXTURES / "fixture6_dfm_geometry_traps"
        f1 = FIXTURES / "fixture1_small_2layer"
        sha6 = compute_dir_sha256(f6)
        sha1 = compute_dir_sha256(f1)

        r6 = audit_board(f6, order_config=json.loads((FIXTURES / "order_dfm_trap.json").read_text(encoding="utf-8")))
        r1 = audit_board(f1, order_config=json.loads((FIXTURES / "order_eco.json").read_text(encoding="utf-8")))
        self.assertEqual(sha6, compute_dir_sha256(f6))
        self.assertEqual(sha1, compute_dir_sha256(f1))

        core_diff = diff_gate_reports(r6, r1)
        self._assert_not_comparable_zeroed(core_diff)
        self.assertIn("project_name_mismatch", core_diff["incomparable_reasons"])
        self.assertIn("board_name_mismatch", core_diff["incomparable_reasons"])
        self.assertIn("cross_project", core_diff["verdict_reason"])
        self.assertEqual(core_diff["comparison_mode"], "revision")
        self.assertEqual(core_diff["board_identity_comparison"]["before_source"], "board_identity")
        self.assertEqual(core_diff["board_identity_comparison"]["after_source"], "board_identity")
        # before/after values remain preserved even when deltas are safely zeroed to None
        self.assertEqual(core_diff["dfm_delta"]["fail_count"]["before"], r6["pcb_dfm"]["summary"]["fail_count"])
        self.assertEqual(core_diff["dfm_delta"]["fail_count"]["after"], r1["pcb_dfm"]["summary"]["fail_count"])

        # Markdown never emits repair wording
        md = render_diff_markdown(core_diff)
        for forbidden in ("已消除", "修复成功", "improved_to_pass"):
            self.assertNotIn(forbidden, md)
        self.assertIn("not_comparable", md)

        with tempfile.TemporaryDirectory() as td:
            bp = Path(td) / "f6.json"
            ap = Path(td) / "f1.json"
            bp.write_text(json.dumps(r6, ensure_ascii=False), encoding="utf-8")
            ap.write_text(json.dumps(r1, ensure_ascii=False), encoding="utf-8")

            cli_proc = self._run_cli("diff", str(bp), str(ap), "--format", "json")
            self.assertEqual(cli_proc.returncode, EXIT_OK, cli_proc.stderr)
            cli_json = json.loads(cli_proc.stdout)
            self.assertEqual(cli_json, core_diff)

            mcp_json, is_err, exit_code = self._call_mcp_diff(
                {"before_report": str(bp), "after_report": str(ap), "format": "json"}
            )
            self.assertFalse(is_err)
            self.assertEqual(exit_code, EXIT_OK)
            self.assertEqual(mcp_json, core_diff)

            mcp_md, is_err_md, exit_md = self._call_mcp_diff(
                {"before_report": r6, "after_report": r1, "format": "md"}
            )
            self.assertFalse(is_err_md)
            self.assertEqual(exit_md, EXIT_OK)
            self.assertEqual(mcp_md, md)

    def test_02_same_project_multiboard_shared_board_id_blocked(self) -> None:
        f2 = FIXTURES / "fixture2_complex_4layer_multiboard"
        sha0 = compute_dir_sha256(f2)
        order = json.loads((FIXTURES / "order_eco.json").read_text(encoding="utf-8"))
        r_main = audit_board(f2, board_id="MainBoard", order_config=order)
        r_sub = audit_board(f2, board_id="SubBoard", order_config=order)
        self.assertEqual(sha0, compute_dir_sha256(f2))

        self.assertEqual(r_main["board_identity"]["project_name"], r_sub["board_identity"]["project_name"])
        self.assertEqual(r_main["board_identity"]["selected_board_id"], "b1")
        self.assertEqual(r_sub["board_identity"]["selected_board_id"], "b1")
        self.assertNotEqual(r_main["board_identity"]["board_uuid"], r_sub["board_identity"]["board_uuid"])

        diff = diff_gate_reports(r_main, r_sub)
        self._assert_not_comparable_zeroed(diff)
        self.assertIn("board_uuid_mismatch", diff["incomparable_reasons"])
        self.assertIn("pcb_title_mismatch", diff["incomparable_reasons"])
        self.assertIn("pcb_file_mismatch", diff["incomparable_reasons"])

    def test_03_same_project_different_dirs_revision_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d_bad = _make_minimal_eprj3(Path(td) / "dir_rev_a")
            d_good = _make_minimal_eprj3(Path(td) / "dir_rev_b")
            # Insert a DFM-01 edge-clearance FAIL via only in dir_rev_a
            pcb_a = d_bad / "pcb" / "PCB1.epcb2"
            pcb_b = d_good / "pcb" / "PCB1.epcb2"
            pcb_a.write_text(
                pcb_a.read_text(encoding="utf-8")
                + "\n"
                + _rec(
                    {"type": "VIA", "ticket": 900, "id": "via-edge"},
                    {"layerId": 1, "centerX": 5, "centerY": 500, "diameter": 24, "drill": 12, "net": "GND"},
                ),
                encoding="utf-8",
            )
            pcb_b.write_text(
                pcb_b.read_text(encoding="utf-8")
                + "\n"
                + _rec(
                    {"type": "VIA", "ticket": 901, "id": "via-edge"},
                    {"layerId": 1, "centerX": 400, "centerY": 500, "diameter": 24, "drill": 12, "net": "GND"},
                ),
                encoding="utf-8",
            )
            sha_a = compute_dir_sha256(d_bad)
            sha_b = compute_dir_sha256(d_good)
            r_bad = audit_board(d_bad, order_config={"full_reel_coupon_k": 0})
            r_good = audit_board(d_good, order_config={"full_reel_coupon_k": 0})
            self.assertEqual(sha_a, compute_dir_sha256(d_bad))
            self.assertEqual(sha_b, compute_dir_sha256(d_good))
            self.assertNotEqual(r_bad["readonly_sha256"], r_good["readonly_sha256"])

            d_imp = diff_gate_reports(r_bad, r_good)
            self.assertTrue(d_imp["comparable"])
            self.assertTrue(d_imp["identity_match"])
            self.assertEqual(d_imp["identity_confidence"], "weak")
            self.assertTrue(d_imp["context_consistent"])
            self.assertEqual(d_imp["context_changes"], [])
            self.assertEqual(d_imp["verdict"], "improved_to_pass")

            d_reg = diff_gate_reports(r_good, r_bad)
            self.assertTrue(d_reg["comparable"])
            self.assertTrue(d_reg["identity_match"])
            self.assertEqual(d_reg["verdict"], "regressed")

    def test_04_strong_uuid_anchor_profile_fallback_and_legacy_v11(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d1 = _make_minimal_eprj3(Path(td) / "u1")
            d2 = _make_minimal_eprj3(Path(td) / "u2")
            # Top-level uuid takes precedence over profile.uuid
            _set_project_uuid(d1, top_uuid="  proj-uuid-TOP  ", profile_uuid="proj-uuid-PROF", name="Alpha")
            _set_project_uuid(d2, top_uuid=None, profile_uuid="proj-uuid-TOP", name="AlphaRenamed")
            idx2 = next(d2.glob("*.eprj3"))
            data2 = json.loads(idx2.read_text(encoding="utf-8"))
            boards2 = data2["profile"]["boards"]
            next(iter(boards2.values()))["title"] = "RenamedBoard"
            idx2.write_text(json.dumps(data2, ensure_ascii=False, indent=2), encoding="utf-8")

            # Verify parser exposes trimmed project_uuid and handles blank/non-string safely
            insp1 = inspect_eprj3(d1)
            insp2 = inspect_eprj3(d2)
            self.assertEqual(insp1["project_uuid"], "proj-uuid-TOP")
            self.assertEqual(insp2["project_uuid"], "proj-uuid-TOP")

            r1 = audit_board(d1, order_config={"full_reel_coupon_k": 0})
            r2 = audit_board(d2, order_config={"full_reel_coupon_k": 0})
            d_strong = diff_gate_reports(r1, r2)
            self.assertTrue(d_strong["comparable"])
            self.assertTrue(d_strong["identity_match"])
            self.assertEqual(d_strong["identity_confidence"], "strong")
            self.assertTrue(d_strong["board_identity_comparison"]["notes"])

            # Different project_uuid with identical project_name MUST be rejected
            _set_project_uuid(d2, top_uuid="proj-uuid-DIFFERENT", name="Alpha")
            r2_diff = audit_board(d2, order_config={"full_reel_coupon_k": 0})
            d_uuid_mismatch = diff_gate_reports(r1, r2_diff)
            self._assert_not_comparable_zeroed(d_uuid_mismatch)
            self.assertIn("project_uuid_mismatch", d_uuid_mismatch["incomparable_reasons"])

            # Blank uuid resolves to None (never random UUID)
            _set_project_uuid(d2, top_uuid="   ", profile_uuid="", name="Alpha")
            self.assertIsNone(inspect_eprj3(d2)["project_uuid"])

        # Legacy v1.1 fallback report (no report_schema_version, board_identity, evaluation_context)
        sb = {"board_id": "b1", "board_title": "B1", "pcb_uuid": "uuid-1", "pcb_title": "PCB1", "pcb_file": "pcb/PCB1.epcb2"}
        leg_b = _legacy_v11_report(project_name="leg", selected_board=sb, exit_code=2, status="needs_attention", actions=[_make_action("A1")])
        leg_a = _legacy_v11_report(project_name="leg", selected_board=sb, exit_code=0, status="ok", actions=[])
        d_leg = diff_gate_reports(leg_b, leg_a)
        self.assertTrue(d_leg["comparable"])
        self.assertTrue(d_leg["identity_match"])
        self.assertEqual(d_leg["identity_confidence"], "weak")
        self.assertIsNone(d_leg["context_consistent"])
        self.assertEqual(d_leg["board_identity_comparison"]["before_source"], "inspection_fallback")
        self.assertEqual(d_leg["board_identity_comparison"]["after_source"], "inspection_fallback")
        self.assertIn("before_report", d_leg["context_notice"])
        self.assertIn("after_report", d_leg["context_notice"])
        self.assertEqual(d_leg["verdict"], "improved_to_pass")

    def test_05_unselected_missing_identity_schema_incompatible_and_audit_paths(self) -> None:
        # 1) All 5 audit_board return paths expose report_schema_version="1.2", board_identity, evaluation_context
        f1 = FIXTURES / "fixture1_small_2layer"
        f2 = FIXTURES / "fixture2_complex_4layer_multiboard"
        r_ok = audit_board(f1, order_config=json.loads((FIXTURES / "order_eco.json").read_text(encoding="utf-8")))
        r_na = audit_board(FIXTURES / "fixture6_dfm_geometry_traps", order_config=json.loads((FIXTURES / "order_dfm_trap.json").read_text(encoding="utf-8")))
        r_sel = audit_board(f2)
        with tempfile.TemporaryDirectory() as td:
            r_err = audit_board(Path(td) / "nonexistent")
            with patch("jlc_fabgate.audit._check_readonly_after", return_value=("deadbeef" * 8, False)):
                r_ro = audit_board(f1, order_config={"full_reel_coupon_k": 0})
        for lbl, rep, exp_status in (
            ("ok", r_ok, "ok"),
            ("needs_attention", r_na, "needs_attention"),
            ("needs_board_selection", r_sel, "needs_board_selection"),
            ("error", r_err, "error"),
            ("readonly_violation", r_ro, "readonly_violation"),
        ):
            self.assertEqual(rep["status"], exp_status, lbl)
            self.assertEqual(rep["report_schema_version"], REPORT_SCHEMA_VERSION, lbl)
            self.assertIn("board_identity", rep, lbl)
            self.assertIn("evaluation_context", rep, lbl)
            self.assertIsNone(rep["evaluation_context"]["override_sha256"], lbl)
            self.assertEqual(len(rep["evaluation_context"]["order_config_sha256"]), 64, lbl)
            if exp_status in ("needs_board_selection", "error"):
                for k in ("board_uuid", "selected_board_id", "board_name", "pcb_title", "pcb_file"):
                    self.assertIsNone(rep["board_identity"][k], f"{lbl}.{k}")

        # Verify rules_sha256 uses LF normalization & catalog_snapshot_sha256 uses raw bytes
        expected_rules_sha = hashlib.sha256(DEFAULT_RULES_PATH.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
        expected_cat_sha = hashlib.sha256(DEFAULT_CATALOG_PATH.read_bytes()).hexdigest()
        self.assertEqual(r_ok["evaluation_context"]["rules_sha256"], expected_rules_sha)
        self.assertEqual(r_ok["evaluation_context"]["catalog_snapshot_sha256"], expected_cat_sha)

        # Verify order_config_sha256 key-order invariance
        r_ord_a = audit_board(f1, order_config={"surface_finish": "OSP", "full_reel_coupon_k": 0})
        r_ord_b = audit_board(f1, order_config={"full_reel_coupon_k": 0, "surface_finish": "OSP"})
        self.assertEqual(
            r_ord_a["evaluation_context"]["order_config_sha256"],
            r_ord_b["evaluation_context"]["order_config_sha256"],
        )

        # 2) needs_board_selection -> not_comparable (both revision and cross_project)
        r_main = audit_board(f2, board_id="MainBoard")
        d_sel = diff_gate_reports(r_sel, r_main)
        self._assert_not_comparable_zeroed(d_sel)
        self.assertIn("unselected_board", d_sel["incomparable_reasons"])
        d_sel_xp = diff_gate_reports(r_sel, r_main, comparison_mode="cross_project")
        self._assert_not_comparable_zeroed(d_sel_xp)
        self.assertIn("unselected_board", d_sel_xp["incomparable_reasons"])

        # 3) Missing board identity -> not_comparable
        no_bid_b = _legacy_v11_report(project_name="proj_x", selected_board=None)
        no_bid_a = _legacy_v11_report(project_name="proj_x", selected_board=None)
        d_miss = diff_gate_reports(no_bid_b, no_bid_a)
        self._assert_not_comparable_zeroed(d_miss)
        self.assertIn("insufficient_board_identity", d_miss["incomparable_reasons"])

        # 4) Unsupported schema major version -> not_comparable (even in cross_project)
        for bad_ver in ("2.0", "9.0", "invalid"):
            v_after = copy.deepcopy(r_ok)
            v_after["report_schema_version"] = bad_ver
            d_sv = diff_gate_reports(r_ok, v_after)
            self._assert_not_comparable_zeroed(d_sv)
            self.assertIn("unsupported_report_schema_version", d_sv["incomparable_reasons"])
            d_sv_xp = diff_gate_reports(r_ok, v_after, comparison_mode="cross_project")
            self._assert_not_comparable_zeroed(d_sv_xp)

        # 5) Malformed metadata fields raise ValueError
        for bad_patch in (
            {"report_schema_version": ""},
            {"report_schema_version": 1.2},
            {"board_identity": []},
            {"evaluation_context": "bad"},
        ):
            bad_rep = copy.deepcopy(r_ok)
            bad_rep.update(bad_patch)
            with self.assertRaises(ValueError, msg=str(bad_patch)):
                diff_gate_reports(r_ok, bad_rep)

        # 6) Fatal state with explicit identity conflict -> not_comparable (instead of E01 regressed)
        fatal_other = copy.deepcopy(r_err)
        fatal_other["board_identity"] = {
            "project_uuid": None,
            "project_name": "totally_different_project",
            "board_uuid": "uuid-other",
            "selected_board_id": "b9",
            "board_name": "OtherBoard",
            "pcb_title": "PCB9",
            "pcb_file": "pcb/PCB9.epcb2",
        }
        fatal_other["inspection"] = {
            "status": "error",
            "error": "simulated cross-project fatal error",
            "project_uuid": None,
            "project_name": "totally_different_project",
            "selected_board": {
                "board_id": "b9",
                "board_title": "OtherBoard",
                "pcb_uuid": "uuid-other",
                "pcb_title": "PCB9",
                "pcb_file": "pcb/PCB9.epcb2",
            },
        }
        d_fc = diff_gate_reports(r_na, fatal_other)
        self._assert_not_comparable_zeroed(d_fc)
        self.assertIn("project_name_mismatch", d_fc["incomparable_reasons"])

    def test_06_context_change_disclosure(self) -> None:
        f1 = FIXTURES / "fixture1_small_2layer"
        base_order = json.loads((FIXTURES / "order_eco.json").read_text(encoding="utf-8"))
        hasl_order = {**base_order, "surface_finish": "HASL"}

        r_osp = audit_board(f1, order_config=base_order)
        r_hasl = audit_board(f1, order_config=hasl_order)
        d_ord = diff_gate_reports(r_osp, r_hasl)
        self.assertTrue(d_ord["comparable"])
        self.assertTrue(d_ord["identity_match"])
        self.assertIs(d_ord["context_consistent"], False)
        self.assertEqual([c["field"] for c in d_ord["context_changes"]], ["order_config_sha256"])
        self.assertIn("评估上下文已变更", d_ord["verdict_reason"])
        self.assertIn("order_config_sha256", d_ord["verdict_reason"])
        md_ord = render_diff_markdown(d_ord)
        self.assertIn("order_config_sha256", md_ord)
        self.assertIn("已变更", md_ord)

        with tempfile.TemporaryDirectory() as td:
            ov_path = Path(td) / "overrides.csv"
            ov_path.write_text("lcsc,library\nC14663,basic\n", encoding="utf-8")
            r_ov = audit_board(f1, order_config=base_order, override_path=ov_path)
            self.assertIsNotNone(r_ov["evaluation_context"]["override_sha256"])
            d_ov = diff_gate_reports(r_osp, r_ov)
            self.assertIs(d_ov["context_consistent"], False)
            self.assertEqual([c["field"] for c in d_ov["context_changes"]], ["override_sha256"])

        # Simulated rules_sha256 & catalog_snapshot_sha256 change
        r_sim = copy.deepcopy(r_osp)
        r_sim["evaluation_context"]["rules_sha256"] = "0" * 64
        r_sim["evaluation_context"]["catalog_snapshot_sha256"] = "f" * 64
        d_sim = diff_gate_reports(r_osp, r_sim)
        self.assertIs(d_sim["context_consistent"], False)
        self.assertEqual(
            sorted(c["field"] for c in d_sim["context_changes"]),
            ["catalog_snapshot_sha256", "rules_sha256"],
        )

    def test_07_cross_project_mode_and_invalid_comparison_mode(self) -> None:
        r6 = audit_board(
            FIXTURES / "fixture6_dfm_geometry_traps",
            order_config=json.loads((FIXTURES / "order_dfm_trap.json").read_text(encoding="utf-8")),
        )
        r1 = audit_board(
            FIXTURES / "fixture1_small_2layer",
            order_config=json.loads((FIXTURES / "order_eco.json").read_text(encoding="utf-8")),
        )
        xp = diff_gate_reports(r6, r1, comparison_mode="cross_project")
        self.assertTrue(xp["comparable"])
        self.assertEqual(xp["comparison_mode"], "cross_project")
        self.assertFalse(xp["identity_match"])
        self.assertEqual(xp["identity_confidence"], "none")
        self.assertEqual(xp["verdict"], "cross_project_comparison")
        self.assertEqual(xp["actions_delta"]["resolved"], [])
        self.assertEqual(xp["actions_delta"]["resolved_count"], 0)
        self.assertEqual(xp["actions_delta"]["newly_introduced"], [])
        self.assertEqual(xp["actions_delta"]["remaining"], [])
        self.assertEqual(xp["quality_regressions"], [])
        # Horizontal deltas preserved
        self.assertIs(type(xp["actions_delta"]["by_priority"]["P0_BLOCKER"]["delta"]), int)
        self.assertIs(type(xp["dfm_delta"]["fail_count"]["delta"]), int)
        md_xp = render_diff_markdown(xp)
        for forbidden in ("已消除", "修复成功", "improved_to_pass"):
            self.assertNotIn(forbidden, md_xp)
        self.assertIn("cross_project_comparison", md_xp)

        # CLI vs MCP parity and invalid mode errors
        with tempfile.TemporaryDirectory() as td:
            bp = Path(td) / "f6.json"
            ap = Path(td) / "f1.json"
            bp.write_text(json.dumps(r6, ensure_ascii=False), encoding="utf-8")
            ap.write_text(json.dumps(r1, ensure_ascii=False), encoding="utf-8")

            cli_xp = self._run_cli("diff", str(bp), str(ap), "--mode", "cross_project", "--format", "json")
            self.assertEqual(cli_xp.returncode, EXIT_OK, cli_xp.stderr)
            self.assertEqual(json.loads(cli_xp.stdout), xp)

            mcp_xp, is_err, exit_code = self._call_mcp_diff(
                {"before_report": str(bp), "after_report": str(ap), "comparison_mode": "cross_project", "format": "json"}
            )
            self.assertFalse(is_err)
            self.assertEqual(exit_code, EXIT_OK)
            self.assertEqual(mcp_xp, xp)

            # Invalid CLI mode -> exit 3
            cli_bad = self._run_cli("diff", str(bp), str(ap), "--mode", "bogus")
            self.assertEqual(cli_bad.returncode, EXIT_ERROR)

            # Invalid MCP mode -> isError=True, exit_code=3
            for bad_mode in ("bogus", "", 123, True):
                _, bad_err, bad_code = self._call_mcp_diff(
                    {"before_report": str(bp), "after_report": str(ap), "comparison_mode": bad_mode}
                )
                self.assertTrue(bad_err, repr(bad_mode))
                self.assertEqual(bad_code, EXIT_ERROR, repr(bad_mode))

            # Explicit None mode in MCP defaults to revision
            mcp_none, none_err, none_code = self._call_mcp_diff(
                {"before_report": str(bp), "after_report": str(ap), "comparison_mode": None, "format": "json"}
            )
            self.assertFalse(none_err)
            self.assertEqual(none_code, EXIT_OK)
            self.assertEqual(mcp_none["comparison_mode"], "revision")
            self.assertEqual(mcp_none["verdict"], "not_comparable")

        # Direct Python API rejects invalid comparison_mode
        for bad_mode in ("bogus", "", 123, None):
            with self.assertRaises(ValueError, msg=repr(bad_mode)):
                diff_gate_reports(r6, r1, comparison_mode=bad_mode)  # type: ignore[arg-type]

        # cross_project on fatal report still returns not_comparable
        with tempfile.TemporaryDirectory() as td:
            r_err = audit_board(Path(td) / "missing")
        xp_fatal = diff_gate_reports(r6, r_err, comparison_mode="cross_project")
        self._assert_not_comparable_zeroed(xp_fatal)
        self.assertIn("after_fatal_status", xp_fatal["incomparable_reasons"])

    def test_08_markdown_anti_injection_and_showcase_compat(self) -> None:
        evil_name = "proj\n## INJECTED_HEADER\n`bad`|pipe"
        evil_board = "brd\n## EVIL_BOARD"
        evil_title = "pcb\n## EVIL_PCB"
        evil_file = "pcb/`x`|## EVIL_FILE.epcb2"
        evil_pu = "pu\n## EVIL_PU"
        evil_bu = "bu\n## EVIL_BU"
        r_a = _legacy_v11_report(
            project_name=evil_name,
            selected_board={
                "board_id": "b1",
                "board_title": evil_board,
                "pcb_uuid": evil_bu,
                "pcb_title": evil_title,
                "pcb_file": evil_file,
            },
        )
        r_a["inspection"]["project_uuid"] = evil_pu
        r_b = copy.deepcopy(r_a)
        r_b["inspection"]["project_name"] = "other\n## OTHER_INJECT"

        md = render_diff_markdown(diff_gate_reports(r_a, r_b))
        for line in md.splitlines():
            stripped = line.lstrip()
            for bad_hdr in ("## INJECTED_HEADER", "## EVIL_BOARD", "## EVIL_PCB", "## EVIL_FILE", "## EVIL_PU", "## EVIL_BU", "## OTHER_INJECT"):
                self.assertFalse(stripped.startswith(bad_hdr), line)

        # Showcase compatibility: fixture6 vs comparison_board remains comparable same-board improved_still_blocked
        f6 = FIXTURES / "fixture6_dfm_geometry_traps"
        sha6 = compute_dir_sha256(f6)
        order = json.loads((FIXTURES / "order_dfm_trap.json").read_text(encoding="utf-8"))
        before = audit_board(f6, order_config=order)
        after = comparison_board(f6, order)
        self.assertEqual(sha6, compute_dir_sha256(f6))
        diff = diff_gate_reports(before, after)
        self.assertTrue(diff["comparable"])
        self.assertTrue(diff["identity_match"])
        self.assertEqual(diff["verdict"], "improved_still_blocked")

    def test_09_p1_1_weak_fallback_rejects_shared_board_id_and_partial_keys(self) -> None:
        def _rep_with_bi(bi: dict, *, exit_code: int = 0, status: str = "ok") -> dict:
            sb = {
                "board_id": bi.get("selected_board_id"),
                "board_title": bi.get("board_name"),
                "pcb_uuid": bi.get("board_uuid"),
                "pcb_title": bi.get("pcb_title"),
                "pcb_file": bi.get("pcb_file"),
            }
            rep = _legacy_v11_report(
                project_name=bi.get("project_name") or "p_weak",
                selected_board=sb,
                exit_code=exit_code,
                status=status,
            )
            if bi.get("project_uuid") is not None:
                rep["inspection"]["project_uuid"] = bi["project_uuid"]
            rep["board_identity"] = bi
            return rep

        full_bi = {
            "project_uuid": None,
            "project_name": "p_weak",
            "board_uuid": "bu-1",
            "selected_board_id": "b1",
            "board_name": "MainBoard",
            "pcb_title": "PCB1",
            "pcb_file": "pcb/PCB1.epcb2",
        }
        only_bid_bi = {
            "project_uuid": None,
            "project_name": "p_weak",
            "board_uuid": None,
            "selected_board_id": "b1",
            "board_name": None,
            "pcb_title": None,
            "pcb_file": None,
        }
        # 1) Full 5 board fields vs only shared selected_board_id="b1" -> not_comparable
        d_partial = diff_gate_reports(_rep_with_bi(full_bi), _rep_with_bi(only_bid_bi))
        self._assert_not_comparable_zeroed(d_partial)
        self.assertIn("insufficient_board_identity", d_partial["incomparable_reasons"])

        # 2) Both sides only carry selected_board_id="b1" -> not_comparable
        d_only_bid = diff_gate_reports(_rep_with_bi(only_bid_bi), _rep_with_bi(copy.deepcopy(only_bid_bi)))
        self._assert_not_comparable_zeroed(d_only_bid)
        self.assertIn("insufficient_board_identity", d_only_bid["incomparable_reasons"])

        # 3) One-sided missing board_uuid or pcb_file even when pcb_title matches -> not_comparable
        for missing_key in ("board_uuid", "pcb_file"):
            after_bi = dict(full_bi)
            after_bi[missing_key] = None
            d_miss_key = diff_gate_reports(_rep_with_bi(full_bi), _rep_with_bi(after_bi))
            self._assert_not_comparable_zeroed(d_miss_key)
            self.assertIn("insufficient_board_identity", d_miss_key["incomparable_reasons"])

        # 4) Positive guard: v1.1 (no project_uuid) vs v1.2 (with project_uuid) same board still weak-matches
        sb = {
            "board_id": "b1",
            "board_title": "MainBoard",
            "pcb_uuid": "bu-1",
            "pcb_title": "PCB1",
            "pcb_file": "pcb/PCB1.epcb2",
        }
        v11 = _legacy_v11_report(project_name="p_weak", selected_board=sb)
        v12 = copy.deepcopy(v11)
        v12["report_schema_version"] = REPORT_SCHEMA_VERSION
        v12["board_identity"] = {**full_bi, "project_uuid": "pu-v12"}
        v12["inspection"]["project_uuid"] = "pu-v12"
        v12["inspection"]["status"] = "ok"
        v12["pcb_dfm"]["unverified_geometry"] = {"unverified_outline_count": 0}
        v12["guardrails"] = {
            "summary": {
                "evaluated_rc_count": 0,
                "blocked_count": 0,
                "needs_review_count": 0,
                "safe_candidate_count": 0,
            },
            "items": [],
        }
        v12["bom_cost"]["status"] = "ok"
        v12["bom_cost"]["unknown_reasons"] = []
        v12["bom_cost"]["parts"] = []
        v12["bom_cost"]["summary"].update(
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
        v12["gate_decision"] = {
            "exit_code": v12["exit_code"],
            "status": v12["status"],
            "blocking_reasons": [],
            "review_reasons": [],
            "advisory_reasons": [],
        }
        v12["fab_gates"] = {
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
            "gate_decision": copy.deepcopy(v12["gate_decision"]),
        }
        d_v11_v12 = diff_gate_reports(v11, v12)
        self.assertTrue(d_v11_v12["comparable"])
        self.assertTrue(d_v11_v12["identity_match"])
        self.assertEqual(d_v11_v12["identity_confidence"], "weak")

    def test_10_p1_2_strong_uuid_note_accuracy(self) -> None:
        def _rep(bi: dict) -> dict:
            sb = {
                "board_id": bi.get("selected_board_id"),
                "board_title": bi.get("board_name"),
                "pcb_uuid": bi.get("board_uuid"),
                "pcb_title": bi.get("pcb_title"),
                "pcb_file": bi.get("pcb_file"),
            }
            rep = _legacy_v11_report(project_name=bi["project_name"] or "p", selected_board=sb)
            if bi.get("project_uuid") is not None:
                rep["inspection"]["project_uuid"] = bi["project_uuid"]
            rep["board_identity"] = bi
            return rep

        base_bi = {
            "project_uuid": "pu-same",
            "project_name": "AlphaOld",
            "board_uuid": "bu-1",
            "selected_board_id": "b1",
            "board_name": "Main",
            "pcb_title": "PCB1",
            "pcb_file": "pcb/PCB1.epcb2",
        }
        # 1) Same project_uuid, renamed project_name, conflicting board_uuid -> not_comparable, notes=[]
        conflict_bi = {**base_bi, "project_name": "AlphaNew", "board_uuid": "bu-2"}
        d_conflict = diff_gate_reports(_rep(base_bi), _rep(conflict_bi))
        self._assert_not_comparable_zeroed(d_conflict)
        self.assertIn("board_uuid_mismatch", d_conflict["incomparable_reasons"])
        self.assertEqual(d_conflict["board_identity_comparison"]["notes"], [])

        # 2) Same project_uuid, renamed project_name, both missing board_uuid -> weak match, honest note
        weak_b = {**base_bi, "board_uuid": None}
        weak_a = {**base_bi, "project_name": "AlphaNew", "board_uuid": None}
        d_weak = diff_gate_reports(_rep(weak_b), _rep(weak_a))
        self.assertTrue(d_weak["comparable"])
        self.assertTrue(d_weak["identity_match"])
        self.assertEqual(d_weak["identity_confidence"], "weak")
        notes = d_weak["board_identity_comparison"]["notes"]
        self.assertTrue(notes)
        for note in notes:
            self.assertNotIn("强 UUID 一致", note)
        self.assertTrue(any("仅 project_uuid 一致" in note for note in notes))

    def test_11_p1_3_board_identity_vs_inspection_cross_validation(self) -> None:
        f1 = FIXTURES / "fixture1_small_2layer"
        f6 = FIXTURES / "fixture6_dfm_geometry_traps"
        r1 = audit_board(f1, order_config=json.loads((FIXTURES / "order_eco.json").read_text(encoding="utf-8")))
        r6 = audit_board(f6, order_config=json.loads((FIXTURES / "order_dfm_trap.json").read_text(encoding="utf-8")))

        # 1) Forge fixture1 top-level board_identity to impersonate fixture6 (revision & cross_project)
        forged = copy.deepcopy(r1)
        forged["board_identity"] = copy.deepcopy(r6["board_identity"])
        for mode in ("revision", "cross_project"):
            d_forged = diff_gate_reports(r6, forged, comparison_mode=mode)
            self._assert_not_comparable_zeroed(d_forged)
            self.assertIn("board_identity_inspection_conflict", d_forged["incomparable_reasons"])
            self.assertNotIn("--mode cross_project", d_forged["verdict_reason"])

        # 2) Wipe board_identity.board_name on fixture1 -> conflict in both modes
        wiped = copy.deepcopy(r1)
        wiped["board_identity"]["board_name"] = None
        for mode in ("revision", "cross_project"):
            d_wiped = diff_gate_reports(r1, wiped, comparison_mode=mode)
            self._assert_not_comparable_zeroed(d_wiped)
            self.assertIn("board_identity_inspection_conflict", d_wiped["incomparable_reasons"])

        # 3) inspection.status == "needs_board_selection" with fabricated board_identity fields
        r_sel = audit_board(FIXTURES / "fixture2_complex_4layer_multiboard")
        sel_forged = copy.deepcopy(r_sel)
        sel_forged["board_identity"]["board_uuid"] = "fake-bu"
        sel_forged["board_identity"]["board_name"] = "FakeBoard"
        for mode in ("revision", "cross_project"):
            d_sel = diff_gate_reports(r1, sel_forged, comparison_mode=mode)
            self._assert_not_comparable_zeroed(d_sel)
            self.assertIn("board_identity_inspection_conflict", d_sel["incomparable_reasons"])

        # 4) inspection.selected_board is None (even with status="error") with fabricated board_identity fields
        err_none_sb = copy.deepcopy(r1)
        err_none_sb["exit_code"] = EXIT_ERROR
        err_none_sb["status"] = "error"
        err_none_sb["inspection"]["status"] = "error"
        err_none_sb["inspection"]["selected_board"] = None
        for mode in ("revision", "cross_project"):
            d_none_sb = diff_gate_reports(r1, err_none_sb, comparison_mode=mode)
            self._assert_not_comparable_zeroed(d_none_sb)
            self.assertIn("board_identity_inspection_conflict", d_none_sb["incomparable_reasons"])

        # 5) P1-N1: Real fixtures both have inspection.project_uuid=None and share board_uuid="uuid-PCB1".
        # Injecting the same fake project_uuid into top-level board_identity must NOT bypass F03.
        self.assertIsNone(r6["inspection"].get("project_uuid"))
        self.assertIsNone(r1["inspection"].get("project_uuid"))
        self.assertEqual(r6["board_identity"]["board_uuid"], "uuid-PCB1")
        self.assertEqual(r1["board_identity"]["board_uuid"], "uuid-PCB1")

        fake_r6 = copy.deepcopy(r6)
        fake_r1 = copy.deepcopy(r1)
        fake_r6["board_identity"]["project_uuid"] = "FAKE-SHARED-UUID"
        fake_r1["board_identity"]["project_uuid"] = "FAKE-SHARED-UUID"
        for mode in ("revision", "cross_project"):
            d_fake_both = diff_gate_reports(fake_r6, fake_r1, comparison_mode=mode)
            self._assert_not_comparable_zeroed(d_fake_both)
            self.assertIn("board_identity_inspection_conflict", d_fake_both["incomparable_reasons"])
            self.assertNotIn("improved_to_pass", d_fake_both["verdict_reason"])

        # Single-sided fake project_uuid injection must also be blocked in both modes
        for mode in ("revision", "cross_project"):
            d_fake_one = diff_gate_reports(r6, fake_r1, comparison_mode=mode)
            self._assert_not_comparable_zeroed(d_fake_one)
            self.assertIn("board_identity_inspection_conflict", d_fake_one["incomparable_reasons"])

    def test_12_p1_4_fatal_e01_zeroes_all_dfm_and_cost_deltas(self) -> None:
        before = _legacy_v11_report(
            project_name="e01_proj",
            selected_board={
                "board_id": "b1",
                "board_title": "Main",
                "pcb_uuid": "bu-1",
                "pcb_title": "PCB1",
                "pcb_file": "pcb/PCB1.epcb2",
            },
            exit_code=2,
            status="needs_attention",
            actions=[_make_action("ACT-P0-1", "P0_BLOCKER")],
            dfm_status="FAIL",
            fail_count=1,
            warn_count=1,
            eco_subtotal_fen=8000,
            eco_after_fen=5000,
            saving_fen=3000,
        )
        before["board_identity"] = {
            "project_uuid": None,
            "project_name": "e01_proj",
            "board_uuid": "bu-1",
            "selected_board_id": "b1",
            "board_name": "Main",
            "pcb_title": "PCB1",
            "pcb_file": "pcb/PCB1.epcb2",
        }
        before["pcb_dfm"]["summary"].update(
            {
                "cross_net_short_count": 0,
                "cross_net_clearance_fail_count": 0,
                "cross_net_clearance_warn_count": 2,
                "raw_warn_pair_count": 5,
                "grouped_warn_count": 2,
                "raw_fail_pair_count": 0,
                "min_cross_net_clearance_mm": 0.25,
            }
        )
        after = copy.deepcopy(before)
        after["exit_code"] = EXIT_ERROR
        after["status"] = "readonly_violation"
        after["agent_actions"] = []
        # Keep non-empty pcb_dfm and bom_cost values with altered numbers on after report
        after["pcb_dfm"]["status"] = "PASS"
        after["pcb_dfm"]["summary"].update(
            {
                "pass_count": 5,
                "warn_count": 0,
                "fail_count": 0,
                "min_edge_clearance_mm": 2.5,
                "routed_net_count": 4,
                "total_net_count": 4,
                "cross_net_short_count": 1,
                "cross_net_clearance_fail_count": 2,
                "cross_net_clearance_warn_count": 0,
                "raw_warn_pair_count": 0,
                "grouped_warn_count": 0,
                "raw_fail_pair_count": 2,
                "min_cross_net_clearance_mm": 0.1,
            }
        )
        after["pcb_dfm"]["checks"][0]["status"] = "FAIL"
        after["bom_cost"]["summary"].update(
            {"eco_subtotal_fen": 4000, "eco_after_safe_swap_fen": 3000, "total_safe_saving_fen": 1000}
        )

        diff = diff_gate_reports(before, after)
        self.assertEqual(diff["verdict"], "regressed")
        self.assertFalse(diff["comparable"])
        for row in diff["actions_delta"]["by_priority"].values():
            self.assertIsNone(row["delta"])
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
        self.assertIn("（不可比）", md)
        self.assertIn("`不可比`", md)

    def test_13_p2_1_evaluation_context_strict_type_check(self) -> None:
        base_ctx = {
            "rules_version": 1,
            "rules_sha256": "a" * 64,
            "catalog_snapshot_sha256": "b" * 64,
            "order_config_sha256": 0,
            "override_sha256": None,
        }
        sb = {
            "board_id": "b1",
            "board_title": "B1",
            "pcb_uuid": "bu-1",
            "pcb_title": "PCB1",
            "pcb_file": "pcb/PCB1.epcb2",
        }
        b = _legacy_v11_report(project_name="ctx_t", selected_board=sb)
        a = copy.deepcopy(b)
        b["evaluation_context"] = base_ctx
        a["evaluation_context"] = {**base_ctx, "rules_version": True, "order_config_sha256": False}

        diff = diff_gate_reports(b, a)
        self.assertIs(diff["context_consistent"], False)
        self.assertEqual(
            [c["field"] for c in diff["context_changes"]],
            ["rules_version", "order_config_sha256"],
        )

    def test_14_p2_5_dfm_table_markdown_anti_injection(self) -> None:
        def _split_gfm_row(row: str) -> list[str]:
            cells: list[str] = []
            buf: list[str] = []
            i = 0
            while i < len(row):
                ch = row[i]
                if ch == "\\" and i + 1 < len(row):
                    buf.append(ch)
                    buf.append(row[i + 1])
                    i += 2
                    continue
                if ch == "|":
                    cells.append("".join(buf))
                    buf = []
                else:
                    buf.append(ch)
                i += 1
            cells.append("".join(buf))
            return cells

        pipe_variants = [
            ("k0", "DFM|0`x\n## INJECTED_DFM", "FAIL|0`\n## INJECTED_DFM"),
            ("k1", "DFM\\|1`x\n## INJECTED_DFM", "FAIL\\|1`\n## INJECTED_DFM"),
            ("k2", "DFM\\\\|2`x\n## INJECTED_DFM", "FAIL\\\\|2`\n## INJECTED_DFM"),
            ("k3", "DFM\\\\\\|3`x\n## INJECTED_DFM", "FAIL\\\\\\|3`\n## INJECTED_DFM"),
        ]
        sb = {
            "board_id": "b1",
            "board_title": "B|1\\|2\\\\|3\\\\\\|4\n## INJECTED_DFM",
            "pcb_uuid": "bu-1",
            "pcb_title": "PCB\\|T\\\\|U\\\\\\|V\n## INJECTED_DFM",
            "pcb_file": "pcb/a|b\\|c\\\\|d\\\\\\|e.epcb2",
        }
        b = _legacy_v11_report(project_name="proj|p\\|q\\\\|r\\\\\\|s\n## INJECTED_DFM", selected_board=sb)
        b["pcb_dfm"]["status"] = "FAIL\\|s`\n## INJECTED_DFM"
        for _, evil_rule, evil_status in pipe_variants:
            b["pcb_dfm"]["checks"].append({"rule_id": evil_rule, "status": evil_status, "findings": []})
        a = copy.deepcopy(b)

        md = render_diff_markdown(diff_gate_reports(b, a))
        section = None
        checked_bi_rows = 0
        checked_dfm_rows = 0
        for line in md.splitlines():
            self.assertFalse(line.lstrip().startswith("## INJECTED_DFM"), line)
            if line.startswith("## 身份核对表"):
                section = "identity"
            elif line.startswith("## 一、"):
                section = "actions"
            elif line.startswith("## 二、"):
                section = "dfm"
            elif line.startswith("## 三、"):
                section = "cost"
            elif line.startswith("|"):
                cols = _split_gfm_row(line)
                if section == "identity":
                    self.assertEqual(len(cols), 5, f"Broken identity table columns in: {line!r}")
                    if "INJECTED_DFM" in line or "pcb/a" in line:
                        checked_bi_rows += 1
                elif section == "dfm":
                    self.assertEqual(len(cols), 6, f"Broken DFM table columns in: {line!r}")
                    if "INJECTED_DFM" in line:
                        checked_dfm_rows += 1
        self.assertGreaterEqual(checked_bi_rows, 4)
        self.assertEqual(checked_dfm_rows, len(pipe_variants))

    def test_15_p2_6_before_fatal_after_ok_verdict_reason(self) -> None:
        b = {
            "tool": "jlc-fabgate",
            "version": "1.2.0",
            "exit_code": EXIT_ERROR,
            "status": "error",
            "agent_actions": [],
        }
        a = _legacy_v11_report(project_name="after_ok_proj", selected_board=None, exit_code=EXIT_OK, status="ok")
        diff = diff_gate_reports(b, a)
        self.assertFalse(diff["comparable"])
        self.assertEqual(diff["verdict"], "unchanged")
        self.assertNotIn("两份报告均含", diff["verdict_reason"])
        self.assertIn("基准报告含审计异常或只读失败态", diff["verdict_reason"])
        self.assertIn("基准结果不完整", diff["verdict_reason"])


if __name__ == "__main__":
    unittest.main()
