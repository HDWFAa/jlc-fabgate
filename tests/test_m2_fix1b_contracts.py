"""Regression tests for M2-fix1b contracts (P0-01, P1-01, P1-05, P1-06).

Pure Python 3.12+ standard library only. All synthetic `.xlsx` files and directory
variants are generated inside `tempfile.TemporaryDirectory()` and never touch committed
fixtures, real boards, or desktop `.xlsx` samples.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures"
SRC = ROOT / "src"
TESTS = ROOT / "tests"
for _p in (str(SRC), str(TESTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from jlc_fabgate.audit import audit_board
from jlc_fabgate.jlc_dfm_report import parse_jlc_dfm_xlsx
from jlc_fabgate.parser import compute_dir_sha256, inspect_eprj3
from jlc_fabgate.validation import validate_jlc_dfm_binding
from test_jlc_dfm_report import (
    _NS_MAIN,
    _NS_PKG_REL,
    _NS_REL,
    _assert_no_abs_paths_in_json,
    _build_xlsx,
    _default_pcb_items,
    _default_smt_items,
    _make_binding,
    _make_sheet_xml,
    _reason_codes,
)


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": str(SRC), "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", "jlc_fabgate.cli", *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
    )


def _run_mcp_stdio(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    env = {**os.environ, "PYTHONPATH": str(SRC), "PYTHONDONTWRITEBYTECODE": "1"}
    payload = "\n".join(json.dumps(m, ensure_ascii=False) for m in messages) + "\n"
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", "jlc_fabgate.mcp_server"],
        cwd=str(ROOT),
        input=payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"MCP server exited {proc.returncode}: {proc.stderr}")
    return [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]


def _patch_zip_entry_name(zip_bytes: bytes, old_name: str, new_name: str) -> bytes:
    """Replace equal-length entry name in both ZIP local and central directory headers."""
    old_b = old_name.encode("utf-8")
    new_b = new_name.encode("utf-8")
    if len(old_b) != len(new_b):
        raise ValueError("old_name and new_name must have identical byte length")
    return zip_bytes.replace(old_b, new_b)


def _replace_zip_member(src_path: Path, dst_path: Path, replacements: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(src_path, "r") as zin, zipfile.ZipFile(
        dst_path, "w", compression=zipfile.ZIP_DEFLATED
    ) as zout:
        for info in zin.infolist():
            data = replacements.get(info.filename, zin.read(info.filename))
            zout.writestr(info, data)
    return dst_path


class M2Fix1bContractsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.f1 = FIXTURES / "fixture1_small_2layer"
        self.f2 = FIXTURES / "fixture2_complex_4layer_multiboard"
        self.order_eco = json.loads((FIXTURES / "order_eco.json").read_text(encoding="utf-8"))

    def _assert_all_three_exit_3(
        self,
        *,
        proj: Path,
        order_path: Path,
        xlsx_paths: list[Path] | None = None,
        binding: dict[str, Any] | None = None,
        binding_path: Path | None = None,
        label: str,
    ) -> None:
        with self.assertRaises(ValueError, msg=f"Core did not raise ValueError for {label}"):
            audit_board(
                proj,
                order_config=self.order_eco,
                jlc_dfm_reports=xlsx_paths,
                jlc_dfm_binding=binding,
            )

        cli_args = ["audit", str(proj), "--order", str(order_path), "--format", "json"]
        for xp in xlsx_paths or []:
            cli_args.extend(["--jlc-dfm-report", str(xp)])
        if binding_path is not None:
            cli_args.extend(["--jlc-dfm-binding", str(binding_path)])
        cli_proc = _run_cli(*cli_args)
        self.assertEqual(cli_proc.returncode, 3, f"CLI [{label}]: {cli_proc.stderr} {cli_proc.stdout}")
        self.assertNotIn("Traceback", cli_proc.stderr, label)
        self.assertNotIn("Traceback", cli_proc.stdout, label)

    def _assert_mcp_exit_3_batch(self, cases: list[tuple[str, dict[str, Any]]]) -> None:
        msgs = [
            {
                "jsonrpc": "2.0",
                "id": idx + 1,
                "method": "tools/call",
                "params": {"name": "audit_board", "arguments": args},
            }
            for idx, (_label, args) in enumerate(cases)
        ]
        resps = _run_mcp_stdio(msgs)
        self.assertEqual(len(resps), len(cases))
        for (label, _args), resp in zip(cases, resps):
            self.assertTrue(resp["result"]["isError"], f"MCP [{label}] expected isError=True: {resp}")
            self.assertEqual(resp["result"]["_meta"]["exit_code"], 3, label)
            self.assertNotIn("Traceback", resp["result"]["content"][0]["text"], label)

    def _assert_all_three_equal(
        self,
        *,
        proj: Path,
        order_path: Path,
        xlsx_paths: list[Path],
        binding: dict[str, Any] | None,
        binding_path: Path | None,
        expected_exit_code: int,
        label: str,
    ) -> dict[str, Any]:
        core = audit_board(
            proj,
            order_config=self.order_eco,
            jlc_dfm_reports=xlsx_paths,
            jlc_dfm_binding=binding,
        )
        self.assertEqual(core["exit_code"], expected_exit_code, label)

        cli_args = ["audit", str(proj), "--order", str(order_path), "--format", "json"]
        for xp in xlsx_paths:
            cli_args.extend(["--jlc-dfm-report", str(xp)])
        if binding_path is not None:
            cli_args.extend(["--jlc-dfm-binding", str(binding_path)])
        cli_proc = _run_cli(*cli_args)
        self.assertEqual(cli_proc.returncode, expected_exit_code, f"CLI [{label}]: {cli_proc.stderr}")
        self.assertEqual(json.loads(cli_proc.stdout), core, f"CLI!=Core [{label}]")

        mcp_args: dict[str, Any] = {
            "project_path": str(proj),
            "order_config": self.order_eco,
            "jlc_dfm_reports": [str(xp) for xp in xlsx_paths],
            "format": "json",
        }
        if binding is not None:
            mcp_args["jlc_dfm_binding"] = binding
        mcp_resp = _run_mcp_stdio(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "audit_board", "arguments": mcp_args},
                }
            ]
        )[0]
        self.assertFalse(mcp_resp["result"]["isError"], label)
        self.assertEqual(mcp_resp["result"]["_meta"]["exit_code"], expected_exit_code, label)
        self.assertEqual(json.loads(mcp_resp["result"]["content"][0]["text"]), core, f"MCP!=Core [{label}]")
        return core

    # ------------------------------------------------------------------
    # P0-01: Bidirectional manifest completeness & structure validation
    # ------------------------------------------------------------------
    def test_p0_01_binding_manifest_bidirectional_and_structure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            order_path = tmp / "order_eco.json"
            order_path.write_text(json.dumps(self.order_eco, ensure_ascii=False), encoding="utf-8")

            base = audit_board(self.f1, order_config=self.order_eco)
            f1_sha = compute_dir_sha256(self.f1)
            order_sha = base["evaluation_context"]["order_config_sha256"]

            pcb_green, pcb_sha = _build_xlsx(tmp / "pcb_green.xlsx", kind="pcb", dims="50.00x40.00mm")
            smt_lines = _default_smt_items(dims="50.00x40.00mm")
            smt_lines[5][3:] = ["0.2mm", "错误"]
            smt_red, smt_sha = _build_xlsx(
                tmp / "smt_red.xlsx",
                kind="smt",
                items=smt_lines,
                result_label="不通过",
                error_count=1,
                violations=[["1", "(2,3)", "引脚间距不足"]],
            )
            smt_green, smt_green_sha = _build_xlsx(tmp / "smt_green.xlsx", kind="smt", dims="50.00x40.00mm")

            bind_dual = _make_binding(
                f1_sha,
                [
                    {"sha256": pcb_sha, "report_type": "pcb"},
                    {"sha256": smt_sha, "report_type": "smt"},
                ],
                board_identity=base["board_identity"],
                order_config_sha256=order_sha,
            )
            bind_dual_path = tmp / "bind_dual.json"
            bind_dual_path.write_text(json.dumps(bind_dual, ensure_ascii=False), encoding="utf-8")

            # 1) Both reports supplied against 2-report manifest -> verified_bound / error / 2
            res_both = self._assert_all_three_equal(
                proj=self.f1,
                order_path=order_path,
                xlsx_paths=[pcb_green, smt_red],
                binding=bind_dual,
                binding_path=bind_dual_path,
                expected_exit_code=2,
                label="dual_both",
            )
            self.assertEqual(res_both["jlc_dfm_reports"]["binding_status"], "verified_bound")
            self.assertEqual(res_both["jlc_dfm_reports"]["status"], "error")
            self.assertEqual(
                [r["item_count"] for r in res_both["jlc_dfm_reports"]["reports"]], [18, 7]
            )

            # 2) Omitting the red SMT report -> binding_mismatch / 2 (Core == CLI == stdio-MCP)
            res_omit = self._assert_all_three_equal(
                proj=self.f1,
                order_path=order_path,
                xlsx_paths=[pcb_green],
                binding=bind_dual,
                binding_path=bind_dual_path,
                expected_exit_code=2,
                label="dual_omit_smt",
            )
            j_omit = res_omit["jlc_dfm_reports"]
            self.assertEqual(j_omit["binding_status"], "binding_mismatch")
            self.assertEqual(j_omit["status"], "binding_mismatch")
            self.assertTrue(j_omit["affects_exit_code"])
            mismatch_codes = {m["code"] for m in j_omit["binding_mismatches"]}
            self.assertIn("BINDING_MANIFEST_REPORT_MISSING", mismatch_codes)
            self.assertIn(
                "JLC_DFM_BINDING_MISMATCH",
                _reason_codes(res_omit["gate_decision"], "blocking_reasons"),
            )
            self.assertTrue(
                any(
                    a["priority"] == "P0_BLOCKER" and a["rule_code"] == "JLC_DFM_BINDING_MISMATCH"
                    for a in res_omit["agent_actions"]
                )
            )

            # 3) Supplying extra SMT report against 1-report PCB manifest -> binding_mismatch / 2
            bind_single = _make_binding(
                f1_sha,
                [{"sha256": pcb_sha, "report_type": "pcb"}],
                board_identity=base["board_identity"],
                order_config_sha256=order_sha,
            )
            res_extra = audit_board(
                self.f1,
                order_config=self.order_eco,
                jlc_dfm_reports=[pcb_green, smt_green],
                jlc_dfm_binding=bind_single,
            )
            self.assertEqual(res_extra["exit_code"], 2)
            self.assertEqual(res_extra["jlc_dfm_reports"]["binding_status"], "binding_mismatch")
            self.assertIn(
                "REPORT_SHA256_MISMATCH",
                {m["code"] for m in res_extra["jlc_dfm_reports"]["binding_mismatches"]},
            )

            # 4) Reversing manifest order & report input order -> verified_bound & identical JSON
            bind_dual_rev = _make_binding(
                f1_sha,
                [
                    {"sha256": smt_sha, "report_type": "smt"},
                    {"sha256": pcb_sha, "report_type": "pcb"},
                ],
                board_identity=base["board_identity"],
                order_config_sha256=order_sha,
            )
            res_rev = audit_board(
                self.f1,
                order_config=self.order_eco,
                jlc_dfm_reports=[smt_red, pcb_green],
                jlc_dfm_binding=bind_dual_rev,
            )
            self.assertEqual(res_rev["jlc_dfm_reports"]["binding_status"], "verified_bound")
            self.assertEqual(
                json.dumps(res_both, ensure_ascii=False, sort_keys=True),
                json.dumps(res_rev, ensure_ascii=False, sort_keys=True),
            )

            # 5) Normal 1-to-1 single PCB manifest -> verified_bound / pass / 0
            res_one = audit_board(
                self.f1,
                order_config=self.order_eco,
                jlc_dfm_reports=[pcb_green],
                jlc_dfm_binding=bind_single,
            )
            self.assertEqual(res_one["exit_code"], 0)
            self.assertEqual(res_one["jlc_dfm_reports"]["binding_status"], "verified_bound")
            self.assertEqual(res_one["jlc_dfm_reports"]["status"], "pass")

            # 6) Illegal manifest structures: duplicate report_type / 3 entries -> exit 3
            illegal_manifests = [
                (
                    "dup_report_type_pcb",
                    _make_binding(
                        f1_sha,
                        [
                            {"sha256": pcb_sha, "report_type": "pcb"},
                            {"sha256": smt_green_sha, "report_type": "pcb"},
                        ],
                        board_identity=base["board_identity"],
                        order_config_sha256=order_sha,
                    ),
                ),
                (
                    "three_reports_manifest",
                    _make_binding(
                        f1_sha,
                        [
                            {"sha256": pcb_sha, "report_type": "pcb"},
                            {"sha256": smt_sha, "report_type": "smt"},
                            {"sha256": smt_green_sha},
                        ],
                        board_identity=base["board_identity"],
                        order_config_sha256=order_sha,
                    ),
                ),
            ]
            mcp_cases: list[tuple[str, dict[str, Any]]] = []
            for label, bad_bind in illegal_manifests:
                with self.assertRaises(ValueError, msg=label):
                    validate_jlc_dfm_binding(bad_bind)
                bad_path = tmp / f"{label}.json"
                bad_path.write_text(json.dumps(bad_bind, ensure_ascii=False), encoding="utf-8")
                self._assert_all_three_exit_3(
                    proj=self.f1,
                    order_path=order_path,
                    xlsx_paths=[pcb_green],
                    binding=bad_bind,
                    binding_path=bad_path,
                    label=label,
                )
                mcp_cases.append(
                    (
                        label,
                        {
                            "project_path": str(self.f1),
                            "order_config": self.order_eco,
                            "jlc_dfm_reports": [str(pcb_green)],
                            "jlc_dfm_binding": bad_bind,
                        },
                    )
                )
            self._assert_mcp_exit_3_batch(mcp_cases)

    # ------------------------------------------------------------------
    # P1-01: Sheet integrity, metadata consistency, placeholder & bound missing_data
    # ------------------------------------------------------------------
    def test_p1_01_sheet_integrity_metadata_placeholder_and_bound_missing_data(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            order_path = tmp / "order_eco.json"
            order_path.write_text(json.dumps(self.order_eco, ensure_ascii=False), encoding="utf-8")
            base = audit_board(self.f1, order_config=self.order_eco)
            f1_sha = compute_dir_sha256(self.f1)
            order_sha = base["evaluation_context"]["order_config_sha256"]

            base_pcb_items = _default_pcb_items(dims="50.00x40.00mm")
            base_smt_items = _default_smt_items(dims="50.00x40.00mm")

            # Replaced row 3 (纵横尺寸) with duplicate 层数 (18 items total)
            replaced_dim = [list(r) for r in base_pcb_items]
            replaced_dim[2] = ["3", "层数", "1-64层", "4层", "OK"]

            # Duplicate ID (two row 2s, 18 items total)
            dup_id = [list(r) for r in base_pcb_items]
            dup_id[17][0] = "2"

            # Out-of-range ID (18 -> 19)
            bad_range_id = [list(r) for r in base_pcb_items]
            bad_range_id[17][0] = "19"

            # Zero ID (1 -> 0)
            zero_id = [list(r) for r in base_pcb_items]
            zero_id[0][0] = "0"

            bad_reports: list[tuple[str, dict[str, Any]]] = [
                ("pcb_truncated_1", {"kind": "pcb", "items": base_pcb_items[:1]}),
                (
                    "pcb_19_dup_layers",
                    {"kind": "pcb", "items": base_pcb_items + [["2", "层数", "1-64层", "4层", "OK"]]},
                ),
                (
                    "pcb_19_dup_dims",
                    {"kind": "pcb", "items": base_pcb_items + [["19", "纵横尺寸", "3x3 - 670x600mm", "50.00x40.00mm", "OK"]]},
                ),
                ("pcb_18_replaced_dim_with_dup_layers", {"kind": "pcb", "items": replaced_dim}),
                ("pcb_dup_id", {"kind": "pcb", "items": dup_id}),
                ("pcb_id_out_of_range", {"kind": "pcb", "items": bad_range_id}),
                ("pcb_id_zero", {"kind": "pcb", "items": zero_id}),
                ("smt_6_rows", {"kind": "smt", "items": base_smt_items[:6]}),
                (
                    "smt_8_rows",
                    {"kind": "smt", "items": base_smt_items + [["8", "额外项", "-", "OK", "OK"]]},
                ),
                (
                    "pcb_meta_thickness_conflict_num",
                    {"kind": "pcb", "board_thickness": "0.8mm", "items": _default_pcb_items(dims="50.00x40.00mm", thickness="1.6mm")},
                ),
                (
                    "pcb_meta_thickness_conflict_unparseable_item",
                    {"kind": "pcb", "board_thickness": "1.6mm", "items": _default_pcb_items(dims="50.00x40.00mm", thickness="未知")},
                ),
                (
                    "pcb_meta_thickness_conflict_unparseable_meta",
                    {"kind": "pcb", "board_thickness": "未知", "items": _default_pcb_items(dims="50.00x40.00mm", thickness="1.6mm")},
                ),
                (
                    "pcb_meta_material_conflict",
                    {"kind": "pcb", "board_material": "FR4", "items": _default_pcb_items(dims="50.00x40.00mm", material="铝基板")},
                ),
                (
                    "error_with_placeholder_violation",
                    {
                        "kind": "pcb",
                        "result_label": "不通过",
                        "error_count": 1,
                        "items": _default_pcb_items(
                            dims="50.00x40.00mm",
                            item_overrides={13: ("最小线距", "≥0.1mm", "0.09mm", "错误")},
                        ),
                        "violations": [["无违规项,全部通过", "", ""]],
                    },
                ),
                (
                    "warning_with_placeholder_violation",
                    {
                        "kind": "pcb",
                        "result_label": "不通过",
                        "error_count": 0,
                        "warning_count": 1,
                        "items": _default_pcb_items(
                            dims="50.00x40.00mm",
                            item_overrides={15: ("有铜插件焊盘焊环", "≥0.25mm", "0.20mm", "警告")},
                        ),
                        "violations": [["无违规项,全部通过", "", ""]],
                    },
                ),
            ]

            mcp_cases: list[tuple[str, dict[str, Any]]] = []
            for label, kwargs in bad_reports:
                p, _ = _build_xlsx(tmp / f"{label}.xlsx", **kwargs)
                with self.assertRaises(ValueError, msg=label):
                    parse_jlc_dfm_xlsx(p)
                mcp_cases.append(
                    (
                        label,
                        {
                            "project_path": str(self.f1),
                            "order_config": self.order_eco,
                            "jlc_dfm_reports": [str(p)],
                        },
                    )
                )
            # Check representative cases across CLI as well (plus all cases across MCP batch).
            for rep_label in (
                "pcb_truncated_1",
                "pcb_19_dup_layers",
                "pcb_meta_material_conflict",
                "error_with_placeholder_violation",
            ):
                p = tmp / f"{rep_label}.xlsx"
                self._assert_all_three_exit_3(
                    proj=self.f1,
                    order_path=order_path,
                    xlsx_paths=[p],
                    label=rep_label,
                )
            self._assert_mcp_exit_3_batch(mcp_cases)

            # Full 18/7-item sheets with unparseable physical values:
            # unbound -> allowed reference_only / 0; bound -> binding_mismatch / 2 with exact code
            missing_cases = [
                (
                    "pcb_unknown_dims",
                    "pcb",
                    {"kind": "pcb", "items": _default_pcb_items(dims="未知")},
                    "CROSS_CHECK_DIMENSIONS_MISSING_DATA",
                ),
                (
                    "pcb_unknown_layers",
                    "pcb",
                    {"kind": "pcb", "items": _default_pcb_items(dims="50.00x40.00mm", layers="未知")},
                    "CROSS_CHECK_LAYERS_MISSING_DATA",
                ),
                (
                    "pcb_unknown_thickness",
                    "pcb",
                    {
                        "kind": "pcb",
                        "board_thickness": "未知",
                        "items": _default_pcb_items(dims="50.00x40.00mm", thickness="未知"),
                    },
                    "CROSS_CHECK_THICKNESS_MISSING_DATA",
                ),
                (
                    "smt_unknown_mounting_sides",
                    "smt",
                    {"kind": "smt", "items": _default_smt_items(dims="50.00x40.00mm", mounting_side="???")},
                    "CROSS_CHECK_MOUNTING_SIDES_MISSING_DATA",
                ),
            ]
            for label, rtype, kwargs, expected_code in missing_cases:
                with self.subTest(missing_case=label):
                    p, sha = _build_xlsx(tmp / f"{label}.xlsx", **kwargs)
                    unbound = audit_board(self.f1, order_config=self.order_eco, jlc_dfm_reports=[p])
                    self.assertEqual(unbound["exit_code"], 0, label)
                    self.assertEqual(unbound["jlc_dfm_reports"]["binding_status"], "unbound_reference_only", label)

                    bind = _make_binding(
                        f1_sha,
                        [{"sha256": sha, "report_type": rtype}],
                        board_identity=base["board_identity"],
                        order_config_sha256=order_sha,
                    )
                    bound = audit_board(
                        self.f1,
                        order_config=self.order_eco,
                        jlc_dfm_reports=[p],
                        jlc_dfm_binding=bind,
                    )
                    self.assertEqual(bound["exit_code"], 2, label)
                    self.assertEqual(bound["jlc_dfm_reports"]["binding_status"], "binding_mismatch", label)
                    self.assertIn(
                        expected_code,
                        {m["code"] for m in bound["jlc_dfm_reports"]["binding_mismatches"]},
                        label,
                    )
                    self.assertTrue(
                        any(
                            a["priority"] == "P0_BLOCKER" and a["rule_code"] == "JLC_DFM_BINDING_MISMATCH"
                            for a in bound["agent_actions"]
                        ),
                        label,
                    )

            # SMT with local mounting_sides="none" -> skipped_local_none remains verified_bound / 0
            order_none_ms = {**self.order_eco, "mounting_sides": "none"}
            base_none_ms = audit_board(self.f1, order_config=order_none_ms)
            smt_ok, smt_ok_sha = _build_xlsx(tmp / "smt_ok_none_local.xlsx", kind="smt", dims="50.00x40.00mm")
            bind_none_ms = _make_binding(
                f1_sha,
                [{"sha256": smt_ok_sha, "report_type": "smt"}],
                board_identity=base_none_ms["board_identity"],
                order_config_sha256=base_none_ms["evaluation_context"]["order_config_sha256"],
            )
            res_none_ms = audit_board(
                self.f1,
                order_config=order_none_ms,
                jlc_dfm_reports=[smt_ok],
                jlc_dfm_binding=bind_none_ms,
            )
            self.assertEqual(res_none_ms["exit_code"], 0)
            self.assertEqual(res_none_ms["jlc_dfm_reports"]["binding_status"], "verified_bound")
            self.assertEqual(
                res_none_ms["jlc_dfm_reports"]["cross_checks"][0]["mounting_sides"]["status"],
                "skipped_local_none",
            )

    # ------------------------------------------------------------------
    # P1-06: Raw ZIP orig_filename & full-package OpenXML validation
    # ------------------------------------------------------------------
    def test_p1_06_zip_orig_filename_and_full_package_openxml(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            order_path = tmp / "order_eco.json"
            order_path.write_text(json.dumps(self.order_eco, ensure_ascii=False), encoding="utf-8")

            # 1) Raw backslash in ZIP orig_filename (normalized by Windows ZipInfo.filename)
            p_bs_src, _ = _build_xlsx(
                tmp / "bs_src.xlsx", dims="50.00x40.00mm", extra_entries={"xl/unused.xml": b"<x/>"}
            )
            p_bs = tmp / "bs_patched.xlsx"
            p_bs.write_bytes(_patch_zip_entry_name(p_bs_src.read_bytes(), "xl/unused.xml", "xl\\unused.xml"))
            with zipfile.ZipFile(p_bs) as zf:
                hit = [(i.orig_filename, i.filename) for i in zf.infolist() if "unused" in i.orig_filename]
            self.assertEqual(hit[0][0], "xl\\unused.xml")

            # 2) Third worksheet declared in workbook.xml with <f>1+1</f>
            wb_3 = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<workbook xmlns="{_NS_MAIN}" xmlns:r="{_NS_REL}">'
                "<sheets>"
                '<sheet name="检查结果" sheetId="1" r:id="rId1"/>'
                '<sheet name="违规明细" sheetId="2" r:id="rId2"/>'
                '<sheet name="Sheet3" sheetId="3" r:id="rId4"/>'
                "</sheets></workbook>"
            ).encode("utf-8")
            rels_3 = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<Relationships xmlns="{_NS_PKG_REL}">'
                f'<Relationship Id="rId1" Type="{_NS_REL}/worksheet" Target="worksheets/sheet1.xml"/>'
                f'<Relationship Id="rId2" Type="{_NS_REL}/worksheet" Target="worksheets/sheet2.xml"/>'
                f'<Relationship Id="rId3" Type="{_NS_REL}/styles" Target="styles.xml"/>'
                f'<Relationship Id="rId4" Type="{_NS_REL}/worksheet" Target="worksheets/sheet3.xml"/>'
                "</Relationships>"
            ).encode("utf-8")
            sheet3_formula = _make_sheet_xml(
                [["1"]],
                raw_cell_overrides={(1, 1): '<c r="{REF}" s="1"><f>1+1</f><v>2</v></c>'},
            )
            p_third_sheet, _ = _build_xlsx(
                tmp / "third_sheet.xlsx",
                dims="50.00x40.00mm",
                raw_workbook_xml=wb_3,
                raw_workbook_rels_xml=rels_3,
                extra_entries={"xl/worksheets/sheet3.xml": sheet3_formula},
            )

            # 3) Unreferenced TargetMode="External" relationship in xl/_rels/workbook.xml.rels
            rels_ext = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<Relationships xmlns="{_NS_PKG_REL}">'
                f'<Relationship Id="rId1" Type="{_NS_REL}/worksheet" Target="worksheets/sheet1.xml"/>'
                f'<Relationship Id="rId2" Type="{_NS_REL}/worksheet" Target="worksheets/sheet2.xml"/>'
                f'<Relationship Id="rId3" Type="{_NS_REL}/styles" Target="styles.xml"/>'
                f'<Relationship Id="rId9" Type="{_NS_REL}/hyperlink" Target="https://evil.example" TargetMode="External"/>'
                "</Relationships>"
            ).encode("utf-8")
            p_wb_ext, _ = _build_xlsx(tmp / "wb_ext_rel.xlsx", dims="50.00x40.00mm", raw_workbook_rels_xml=rels_ext)

            # 4) Unreferenced worksheet relationship in xl/_rels/workbook.xml.rels
            rels_unused_ws = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<Relationships xmlns="{_NS_PKG_REL}">'
                f'<Relationship Id="rId1" Type="{_NS_REL}/worksheet" Target="worksheets/sheet1.xml"/>'
                f'<Relationship Id="rId2" Type="{_NS_REL}/worksheet" Target="worksheets/sheet2.xml"/>'
                f'<Relationship Id="rId3" Type="{_NS_REL}/styles" Target="styles.xml"/>'
                f'<Relationship Id="rId4" Type="{_NS_REL}/worksheet" Target="worksheets/sheet1.xml"/>'
                "</Relationships>"
            ).encode("utf-8")
            p_unused_ws_rel, _ = _build_xlsx(
                tmp / "unused_ws_rel.xlsx", dims="50.00x40.00mm", raw_workbook_rels_xml=rels_unused_ws
            )

            # 5) _rels/.rels with TargetMode="External"
            base_ok, _ = _build_xlsx(tmp / "base_ok.xlsx", dims="50.00x40.00mm")
            bad_root_rels = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<Relationships xmlns="{_NS_PKG_REL}">'
                f'<Relationship Id="rId1" Type="{_NS_REL}/officeDocument" Target="xl/workbook.xml"/>'
                f'<Relationship Id="rId2" Type="{_NS_REL}/hyperlink" Target="https://evil.example" TargetMode="External"/>'
                "</Relationships>"
            ).encode("utf-8")
            p_root_ext = _replace_zip_member(base_ok, tmp / "root_ext_rel.xlsx", {"_rels/.rels": bad_root_rels})

            # 6) xl/styles.xml with <!DOCTYPE ...>
            bad_styles = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<!DOCTYPE styleSheet []>'
                f'<styleSheet xmlns="{_NS_MAIN}"/>'
            ).encode("utf-8")
            p_styles_dt = _replace_zip_member(base_ok, tmp / "styles_doctype.xlsx", {"xl/styles.xml": bad_styles})

            # 7) Unreferenced xl/worksheets/sheet3.xml in package entries
            p_unlinked_s3, _ = _build_xlsx(
                tmp / "unlinked_s3.xlsx",
                dims="50.00x40.00mm",
                extra_entries={"xl/worksheets/sheet3.xml": _make_sheet_xml([["extra"]])},
            )

            # 8) Missing Type in workbook.xml.rels
            rels_missing_type = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<Relationships xmlns="{_NS_PKG_REL}">'
                f'<Relationship Id="rId1" Type="{_NS_REL}/worksheet" Target="worksheets/sheet1.xml"/>'
                f'<Relationship Id="rId2" Type="{_NS_REL}/worksheet" Target="worksheets/sheet2.xml"/>'
                '<Relationship Id="rId3" Target="styles.xml"/>'
                "</Relationships>"
            ).encode("utf-8")
            p_missing_type, _ = _build_xlsx(
                tmp / "missing_rel_type.xlsx", dims="50.00x40.00mm", raw_workbook_rels_xml=rels_missing_type
            )

            # 9) Formula <f> inside an extra XML part
            p_extra_formula, _ = _build_xlsx(
                tmp / "extra_xml_formula.xlsx",
                dims="50.00x40.00mm",
                extra_entries={"xl/calc.xml": b'<root xmlns="x"><f>1+1</f></root>'},
            )

            cases = [
                ("zip_orig_backslash", p_bs),
                ("third_sheet_with_formula", p_third_sheet),
                ("wb_rels_external", p_wb_ext),
                ("wb_rels_unused_ws", p_unused_ws_rel),
                ("root_rels_external", p_root_ext),
                ("styles_doctype", p_styles_dt),
                ("unreferenced_sheet3", p_unlinked_s3),
                ("wb_rels_missing_type", p_missing_type),
                ("extra_xml_formula", p_extra_formula),
            ]
            mcp_cases: list[tuple[str, dict[str, Any]]] = []
            for label, path in cases:
                self._assert_all_three_exit_3(
                    proj=self.f1,
                    order_path=order_path,
                    xlsx_paths=[path],
                    label=label,
                )
                mcp_cases.append(
                    (
                        label,
                        {
                            "project_path": str(self.f1),
                            "order_config": self.order_eco,
                            "jlc_dfm_reports": [str(path)],
                        },
                    )
                )
            self._assert_mcp_exit_3_batch(mcp_cases)

    # ------------------------------------------------------------------
    # P1-05: No project_root / host absolute paths in outputs & Windows assertion fix
    # ------------------------------------------------------------------
    def test_p1_05_no_project_root_or_abs_paths_and_assertion_fix(self) -> None:
        # 1) Verify _assert_no_abs_paths_in_json catches double-backslash serialized Windows paths
        fake_win = Path(r"C:\Users\alice\secret\board_proj")
        leaked_obj = json.loads(json.dumps({"nested": [f"path={fake_win}"]}, ensure_ascii=False))
        with self.assertRaises(AssertionError):
            _assert_no_abs_paths_in_json(self, leaked_obj, [fake_win])
        with self.assertRaises(AssertionError):
            _assert_no_abs_paths_in_json(self, {"inspection": {"project_root": "relative"}}, [])

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            order_path = tmp / "order_eco.json"
            order_path.write_text(json.dumps(self.order_eco, ensure_ascii=False), encoding="utf-8")

            f1_abs = self.f1.resolve()
            f2_abs = self.f2.resolve()
            missing_parent = tmp / "secret_host_parent"
            missing_target = missing_parent / "nonexistent_proj"

            f1_sha = compute_dir_sha256(f1_abs)
            base_f1 = audit_board(f1_abs, order_config=self.order_eco)
            pcb_ok, pcb_sha = _build_xlsx(tmp / "pcb_ok.xlsx", kind="pcb", dims="50.00x40.00mm")
            bind_ok = _make_binding(
                f1_sha,
                [{"sha256": pcb_sha, "report_type": "pcb"}],
                board_identity=base_f1["board_identity"],
                order_config_sha256=base_f1["evaluation_context"]["order_config_sha256"],
            )
            bind_path = tmp / "bind_ok.json"
            bind_path.write_text(json.dumps(bind_ok, ensure_ascii=False), encoding="utf-8")

            scenarios: list[tuple[str, Path, str | None, list[Path], dict[str, Any] | None, Path | None, int]] = [
                ("f1_no_report", f1_abs, None, [], None, None, 0),
                ("f1_unbound", f1_abs, None, [pcb_ok], None, None, 0),
                ("f1_bound", f1_abs, None, [pcb_ok], bind_ok, bind_path, 0),
                ("f2_unselected", f2_abs, None, [], None, None, 2),
                ("f2_ambiguous", f2_abs, "b1", [], None, None, 2),
                ("f2_selected", f2_abs, "MainBoard", [], None, None, 0),
                ("missing_deep", missing_target, None, [], None, None, 3),
            ]
            forbidden = [f1_abs, f2_abs, pcb_ok, bind_path, missing_parent, missing_target]

            mcp_msgs: list[dict[str, Any]] = []
            for idx, (label, proj, board_id, xpaths, bind_obj, _bpath, exp_rc) in enumerate(scenarios):
                # Core
                core_res = audit_board(
                    proj,
                    order_config=self.order_eco,
                    board_id=board_id,
                    jlc_dfm_reports=xpaths or None,
                    jlc_dfm_binding=bind_obj,
                )
                self.assertEqual(core_res["exit_code"], exp_rc, label)
                _assert_no_abs_paths_in_json(self, core_res, forbidden)

                # CLI
                cli_args = ["audit", str(proj), "--order", str(order_path), "--format", "json"]
                if board_id is not None:
                    cli_args.extend(["--board", board_id])
                for xp in xpaths:
                    cli_args.extend(["--jlc-dfm-report", str(xp)])
                if _bpath is not None:
                    cli_args.extend(["--jlc-dfm-binding", str(_bpath)])
                cli_proc = _run_cli(*cli_args)
                self.assertEqual(cli_proc.returncode, exp_rc, f"CLI [{label}]: {cli_proc.stderr}")
                cli_payload = json.loads(cli_proc.stdout) if cli_proc.stdout.strip() else {}
                if cli_payload:
                    _assert_no_abs_paths_in_json(self, cli_payload, forbidden)
                if cli_proc.stderr:
                    _assert_no_abs_paths_in_json(self, cli_proc.stderr, [missing_parent, f1_abs, f2_abs])

                # Queue MCP call
                mcp_args: dict[str, Any] = {
                    "project_path": str(proj),
                    "order_config": self.order_eco,
                    "format": "json",
                }
                if board_id is not None:
                    mcp_args["board_id"] = board_id
                if xpaths:
                    mcp_args["jlc_dfm_reports"] = [str(xp) for xp in xpaths]
                if bind_obj is not None:
                    mcp_args["jlc_dfm_binding"] = bind_obj
                mcp_msgs.append(
                    {
                        "jsonrpc": "2.0",
                        "id": idx + 1,
                        "method": "tools/call",
                        "params": {"name": "audit_board", "arguments": mcp_args},
                    }
                )

            mcp_resps = _run_mcp_stdio(mcp_msgs)
            self.assertEqual(len(mcp_resps), len(scenarios))
            for (label, _proj, _bid, _xps, _bobj, _bpath, exp_rc), resp in zip(scenarios, mcp_resps):
                self.assertEqual(resp["result"]["_meta"]["exit_code"], exp_rc, label)
                text = resp["result"]["content"][0]["text"]
                parsed = json.loads(text)
                _assert_no_abs_paths_in_json(self, parsed, forbidden)

            # Empty directory missing .eprj3 must also omit parent absolute path
            empty_dir = missing_parent / "empty_no_eprj3"
            empty_dir.mkdir(parents=True, exist_ok=True)
            empty_insp = inspect_eprj3(empty_dir)
            self.assertEqual(empty_insp["status"], "error")
            _assert_no_abs_paths_in_json(self, empty_insp, [missing_parent, empty_dir])

            # Explicit include_project_root=True returns project_root for all 3 branches
            self.assertEqual(
                inspect_eprj3(f1_abs, include_project_root=True)["project_root"], str(f1_abs)
            )
            self.assertEqual(
                inspect_eprj3(f2_abs, include_project_root=True)["project_root"], str(f2_abs)
            )
            self.assertEqual(
                inspect_eprj3(f2_abs, board_id="b1", include_project_root=True)["project_root"],
                str(f2_abs),
            )
            self.assertNotIn("project_root", inspect_eprj3(f1_abs))
            self.assertNotIn("project_root", inspect_eprj3(f2_abs))
            self.assertNotIn("project_root", inspect_eprj3(f2_abs, board_id="b1"))


if __name__ == "__main__":
    unittest.main()
