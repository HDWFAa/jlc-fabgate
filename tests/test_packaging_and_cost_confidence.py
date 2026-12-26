"""Offline regression tests for T2.1: packaged runtime data, importlib.resources,
CLI/MCP --rules/--catalog overrides, cost quote confidence grading, and hygiene invariants."""

from __future__ import annotations

import ast
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
import unittest
import zipfile
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
FIXTURES = ROOT / "fixtures"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from jlc_fabgate import EXIT_ERROR, EXIT_OK, EXIT_UNKNOWN, __version__, cli
from jlc_fabgate.audit import audit_board, render_audit_markdown
from jlc_fabgate.catalog import DEFAULT_CATALOG_PATH, OfflineCatalog
from jlc_fabgate.cost import analyze_bom_cost, load_rates, load_rates_meta
from jlc_fabgate.eval_harness import emit_lceda_advisory_script
from jlc_fabgate.mcp_server import TOOL_SCHEMAS, handle_jsonrpc_message
from jlc_fabgate.resources import read_catalog_bytes, read_rules_json
from jlc_fabgate.rules import DEFAULT_RULES_PATH, check_fab_gates, load_rules


def _minimal_clean_env(pythonpath: str | None = None) -> dict[str, str]:
    """Build a minimal subprocess env without leaking repo paths."""
    env: dict[str, str] = {"PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    for key in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "PATH", "HOME", "USERPROFILE", "LOCALAPPDATA"):
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    if pythonpath is not None:
        env["PYTHONPATH"] = pythonpath
    return env


def _copy_package_only(dest_parent: Path) -> Path:
    pkg_dst = dest_parent / "jlc_fabgate"
    shutil.copytree(
        SRC / "jlc_fabgate",
        pkg_dst,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )
    return pkg_dst


def _make_custom_catalog_copy(target: Path, flip_lcsc: str, new_library: str) -> Path:
    """Copy packaged SQLite snapshot to `target` and flip one part's library for override tests."""
    shutil.copy2(DEFAULT_CATALOG_PATH, target)
    conn = sqlite3.connect(target)
    try:
        cur = conn.execute("UPDATE parts SET library = ? WHERE lcsc = ?", (new_library, flip_lcsc))
        if cur.rowcount != 1:
            raise AssertionError(f"Expected to update 1 row for {flip_lcsc}, got {cur.rowcount}")
        conn.commit()
    finally:
        conn.close()
    return target


def _make_custom_rules_copy(
    target: Path,
    *,
    version: str = "2026-cn-custom-test",
    eco_extended: int = 3500,
    std_double_side_start_fen: int = 55000,
) -> Path:
    data = json.loads(DEFAULT_RULES_PATH.read_text(encoding="utf-8"))
    data["version"] = version
    data["smt_rates_cn_fen"]["version"] = version
    data["smt_rates_cn_fen"]["eco_extended"] = eco_extended
    data["smt_rates_cn_meta"]["std_double_side_start_fen"] = std_double_side_start_fen
    target.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return target


class PackagingAndCostConfidenceTest(unittest.TestCase):
    def test_isolated_package_with_spaces_and_chinese_path_no_repo_data(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fg iso ") as td:
            base = Path(td)
            pkg_parent = base / "独立 包路径 space"
            pkg_parent.mkdir(parents=True)
            _copy_package_only(pkg_parent)
            # Confirm no sibling repo root data/ exists beside the copied package.
            self.assertFalse((pkg_parent / "data").exists())
            self.assertFalse((base / "data").exists())

            work_dir = base / "无关工作目录 cwd"
            work_dir.mkdir()
            for rel in (
                "fixtures/fixture1_small_2layer",
                "fixtures/order_eco.json",
                "fixtures/fixture6_dfm_geometry_traps",
                "fixtures/order_dfm_trap.json",
            ):
                src = ROOT / rel
                dst = work_dir / src.name
                if src.is_dir():
                    shutil.copytree(src, dst)
                else:
                    shutil.copy2(src, dst)

            env = _minimal_clean_env(str(pkg_parent))

            # Verify runtime loaded strictly from isolated package path (never repo src/).
            probe = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-S",
                    "-X",
                    "utf8",
                    "-c",
                    (
                        "import json, pathlib, sys, jlc_fabgate; "
                        "print(json.dumps({'file': jlc_fabgate.__file__, 'sys_path': sys.path}, ensure_ascii=False))"
                    ),
                ],
                cwd=work_dir,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(probe.returncode, 0, probe.stderr)
            probe_info = json.loads(probe.stdout)
            self.assertTrue(Path(probe_info["file"]).resolve().is_relative_to(pkg_parent.resolve()))
            self.assertFalse(any(str(SRC.resolve()) == str(Path(p).resolve()) for p in probe_info["sys_path"] if p))

            # CLI audit
            audit_run = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-X",
                    "utf8",
                    "-m",
                    "jlc_fabgate.cli",
                    "audit",
                    "fixture1_small_2layer",
                    "--order",
                    "order_eco.json",
                    "--format",
                    "json",
                ],
                cwd=work_dir,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(audit_run.returncode, EXIT_OK, audit_run.stderr)
            cli_audit = json.loads(audit_run.stdout)
            self.assertTrue(cli_audit["readonly_sha256_verified"])
            self.assertEqual(cli_audit["bom_cost"]["catalog_metadata"]["part_count"], "1424")
            self.assertEqual(cli_audit["fab_gates"]["rules_version"], "2026-cn-v4.1")
            expected_rules_sha = hashlib.sha256(DEFAULT_RULES_PATH.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
            expected_cat_sha = hashlib.sha256(DEFAULT_CATALOG_PATH.read_bytes()).hexdigest()
            self.assertEqual(cli_audit["evaluation_context"]["rules_sha256"], expected_rules_sha)
            self.assertEqual(cli_audit["evaluation_context"]["catalog_snapshot_sha256"], expected_cat_sha)

            # CLI dfm
            dfm_run = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-X",
                    "utf8",
                    "-m",
                    "jlc_fabgate.cli",
                    "dfm",
                    "fixture6_dfm_geometry_traps",
                    "--order",
                    "order_dfm_trap.json",
                ],
                cwd=work_dir,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(dfm_run.returncode, EXIT_UNKNOWN, dfm_run.stderr)
            dfm_data = json.loads(dfm_run.stdout)
            self.assertEqual(dfm_data["status"], "FAIL")

            # MCP stdio 1-to-1 parity
            order_obj = json.loads((work_dir / "order_eco.json").read_text(encoding="utf-8"))
            reqs = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "audit_board",
                        "arguments": {"project_path": "fixture1_small_2layer", "order_config": order_obj, "format": "json"},
                    },
                },
            ]
            mcp_run = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", "-m", "jlc_fabgate.mcp_server"],
                input="\n".join(json.dumps(r) for r in reqs) + "\n",
                cwd=work_dir,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(mcp_run.returncode, 0, mcp_run.stderr)
            resps = [json.loads(line) for line in mcp_run.stdout.strip().splitlines()]
            self.assertEqual(len(resps), 3)
            self.assertEqual(len(resps[1]["result"]["tools"]), 7)
            self.assertFalse(resps[2]["result"]["isError"])
            self.assertEqual(resps[2]["result"]["_meta"]["exit_code"], EXIT_OK)
            mcp_audit = json.loads(resps[2]["result"]["content"][0]["text"])
            self.assertEqual(cli_audit, mcp_audit)

    def test_zipimport_and_traversable_as_file_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fg-zip-") as td:
            base = Path(td)
            zip_path = base / "jlc_fabgate_pkg.zip"
            pkg_src = SRC / "jlc_fabgate"
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for item in sorted(pkg_src.rglob("*")):
                    if not item.is_file():
                        continue
                    if "__pycache__" in item.parts or item.suffix in (".pyc", ".pyo"):
                        continue
                    arcname = Path("jlc_fabgate") / item.relative_to(pkg_src)
                    zf.write(item, arcname.as_posix())

            work_dir = base / "zip-cwd"
            work_dir.mkdir()
            shutil.copytree(FIXTURES / "fixture1_small_2layer", work_dir / "fixture1_small_2layer")
            shutil.copy2(FIXTURES / "order_eco.json", work_dir / "order_eco.json")

            code = (
                "import json, pathlib, jlc_fabgate; "
                "from jlc_fabgate.resources import read_rules_json, read_catalog_bytes; "
                "from jlc_fabgate.catalog import OfflineCatalog; "
                "from jlc_fabgate.audit import audit_board; "
                "assert '.zip' in jlc_fabgate.__file__, jlc_fabgate.__file__; "
                "rules = read_rules_json(); "
                "cat_bytes = read_catalog_bytes(); "
                "assert len(cat_bytes) > 100000; "
                "cat = OfflineCatalog(); "
                "extracted = cat.db_path; "
                "assert extracted.exists(); "
                "meta = cat.metadata(); "
                "cat.close(); "
                "cat.close(); "  # idempotent
                "order = json.loads(pathlib.Path('order_eco.json').read_text(encoding='utf-8')); "
                "res = audit_board('fixture1_small_2layer', order_config=order); "
                "print(json.dumps({'rules_v': rules['version'], 'part_count': meta['part_count'], "
                "'extracted_cleaned': not extracted.exists(), 'audit_exit': res['exit_code'], "
                "'readonly': res['readonly_sha256_verified']}))"
            )
            run = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", "-c", code],
                cwd=work_dir,
                env=_minimal_clean_env(str(zip_path)),
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            info = json.loads(run.stdout)
            self.assertEqual(info["rules_v"], "2026-cn-v4.1")
            self.assertEqual(info["part_count"], "1424")
            self.assertTrue(info["extracted_cleaned"])
            self.assertEqual(info["audit_exit"], EXIT_OK)
            self.assertTrue(info["readonly"])

            # Also test mocked Traversable + importlib.resources.as_file cleanup & idempotent close().
            cleaned: list[Path] = []
            temp_copy = base / "extracted_mock.sqlite"
            shutil.copy2(DEFAULT_CATALOG_PATH, temp_copy)
            fake_resource = object()

            class _FakeFiles:
                def joinpath(self, name: str) -> object:
                    assert name == "catalog_snapshot.sqlite"
                    return fake_resource

            @contextmanager
            def _fake_as_file(res: object):
                assert res is fake_resource
                try:
                    yield temp_copy
                finally:
                    temp_copy.unlink(missing_ok=True)
                    cleaned.append(temp_copy)

            with (
                mock.patch("jlc_fabgate.resources.importlib.resources.files", return_value=_FakeFiles()),
                mock.patch("jlc_fabgate.resources.importlib.resources.as_file", side_effect=_fake_as_file),
            ):
                cat = OfflineCatalog()
                self.assertEqual(cat.metadata()["part_count"], "1424")
                self.assertTrue(temp_copy.exists())
                cat.close()
                cat.close()  # idempotent second close must not fail
                self.assertEqual(cleaned, [temp_copy])
                self.assertFalse(temp_copy.exists())

    def test_custom_rules_and_catalog_overrides_parity_and_errors(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fg-ov-") as td:
            base = Path(td)
            custom_rules = _make_custom_rules_copy(
                base / "custom_rules.json",
                version="2026-cn-override-t21",
                eco_extended=3500,
                std_double_side_start_fen=55000,
            )
            # fixture1 contains C25744 (basic 10k 0402) or other parts — pick an actual SMD LCSC from fixture1.
            base_audit = audit_board(FIXTURES / "fixture1_small_2layer", order_config={"pcb_quantity": 5})
            sample_lcsc = next(
                p["lcsc"] for p in base_audit["bom_cost"]["parts"] if p.get("lcsc") and p.get("library") == "basic"
            )
            custom_cat = _make_custom_catalog_copy(base / "custom_catalog.sqlite", sample_lcsc, "extended")

            order_file = base / "order.json"
            order_obj = {
                "soldermask_color": "green",
                "surface_finish": "OSP",
                "pcb_quantity": 5,
                "customer_panelize": False,
                "full_reel_coupon_k": 0,
            }
            order_file.write_text(json.dumps(order_obj), encoding="utf-8")

            # Direct Core double-sided override verifies analyze_bom_cost forwards rules_path to load_rates_meta().
            double_comps = [{"designator": "R1", "lcsc": sample_lcsc, "assembly_role": "SMD", "fitted": True, "library": "extended"}]
            double_res = analyze_bom_cost(
                double_comps,
                catalog=None,
                order_config={"mounting_sides": "both", "full_reel_coupon_k": 0},
                rules_path=custom_rules,
            )
            self.assertEqual(double_res["rates"]["version"], "2026-cn-override-t21")
            self.assertEqual(double_res["rates"]["eco_extended"], 3500)
            self.assertEqual(double_res["summary"]["std_start_for_sides_fen"], 55000)
            self.assertEqual(double_res["summary"]["std_subtotal_fen"], 55800)  # 55000 + 800

            # Core / CLI / MCP parity with BOTH custom rules & custom catalog
            core_audit = audit_board(
                FIXTURES / "fixture1_small_2layer",
                order_config=order_obj,
                rules_path=custom_rules,
                catalog_path=custom_cat,
            )
            expected_rules_sha = hashlib.sha256(custom_rules.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
            expected_cat_sha = hashlib.sha256(custom_cat.read_bytes()).hexdigest()
            self.assertEqual(core_audit["fab_gates"]["rules_version"], "2026-cn-override-t21")
            self.assertEqual(core_audit["bom_cost"]["rates"]["eco_extended"], 3500)
            self.assertEqual(core_audit["evaluation_context"]["rules_sha256"], expected_rules_sha)
            self.assertEqual(core_audit["evaluation_context"]["catalog_snapshot_sha256"], expected_cat_sha)
            flipped_part = next(p for p in core_audit["bom_cost"]["parts"] if p["lcsc"] == sample_lcsc)
            self.assertEqual(flipped_part["library"], "extended")
            self.assertEqual(flipped_part["eco_feeder_fee_fen"], 3500)

            out_buf = io.StringIO()
            with redirect_stdout(out_buf):
                cli_rc = cli.main(
                    [
                        "audit",
                        str(FIXTURES / "fixture1_small_2layer"),
                        "--order",
                        str(order_file),
                        "--rules",
                        str(custom_rules),
                        "--catalog",
                        str(custom_cat),
                        "--format",
                        "json",
                    ]
                )
            self.assertEqual(cli_rc, int(core_audit["exit_code"]))
            cli_audit = json.loads(out_buf.getvalue())
            self.assertEqual(core_audit, cli_audit)

            mcp_resp = handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {
                        "name": "audit_board",
                        "arguments": {
                            "project_path": str(FIXTURES / "fixture1_small_2layer"),
                            "order_config": order_obj,
                            "rules_path": str(custom_rules),
                            "catalog_path": str(custom_cat),
                            "format": "json",
                        },
                    },
                }
            )
            self.assertEqual(mcp_resp["result"]["_meta"]["exit_code"], int(core_audit["exit_code"]))
            self.assertFalse(mcp_resp["result"]["isError"])
            self.assertEqual(core_audit, json.loads(mcp_resp["result"]["content"][0]["text"]))

            # CLI subcommands: fab-gates, bom-cost, guardrails, emit-lceda-script with overrides
            fg_buf = io.StringIO()
            with redirect_stdout(fg_buf):
                fg_rc = cli.main(
                    ["fab-gates", str(FIXTURES / "fixture1_small_2layer"), "--order", str(order_file), "--rules", str(custom_rules)]
                )
            self.assertEqual(fg_rc, EXIT_OK)
            fg_mcp = handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {
                        "name": "check_fab_gates",
                        "arguments": {
                            "project_path": str(FIXTURES / "fixture1_small_2layer"),
                            "order_config": order_obj,
                            "rules_path": str(custom_rules),
                        },
                    },
                }
            )
            self.assertEqual(json.loads(fg_buf.getvalue()), json.loads(fg_mcp["result"]["content"][0]["text"]))

            bc_buf = io.StringIO()
            with redirect_stdout(bc_buf):
                bc_rc = cli.main(
                    [
                        "bom-cost",
                        str(FIXTURES / "fixture1_small_2layer"),
                        "--order",
                        str(order_file),
                        "--rules",
                        str(custom_rules),
                        "--catalog",
                        str(custom_cat),
                    ]
                )
            self.assertEqual(bc_rc, int(core_audit["exit_code"]))
            bc_mcp = handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "tools/call",
                    "params": {
                        "name": "analyze_bom_cost",
                        "arguments": {
                            "project_path": str(FIXTURES / "fixture1_small_2layer"),
                            "order_config": order_obj,
                            "rules_path": str(custom_rules),
                            "catalog_path": str(custom_cat),
                        },
                    },
                }
            )
            self.assertEqual(json.loads(bc_buf.getvalue()), json.loads(bc_mcp["result"]["content"][0]["text"]))

            gr_buf = io.StringIO()
            with redirect_stdout(gr_buf):
                gr_rc = cli.main(
                    ["guardrails", str(FIXTURES / "fixture1_small_2layer"), "--order", str(order_file), "--catalog", str(custom_cat)]
                )
            gr_mcp = handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 13,
                    "method": "tools/call",
                    "params": {
                        "name": "check_safety_guardrails",
                        "arguments": {
                            "project_path": str(FIXTURES / "fixture1_small_2layer"),
                            "order_config": order_obj,
                            "catalog_path": str(custom_cat),
                        },
                    },
                }
            )
            self.assertEqual(gr_rc, gr_mcp["result"]["_meta"]["exit_code"])
            self.assertEqual(json.loads(gr_buf.getvalue()), json.loads(gr_mcp["result"]["content"][0]["text"]))

            emit_buf = io.StringIO()
            with redirect_stdout(emit_buf):
                emit_rc = cli.main(
                    [
                        "emit-lceda-script",
                        str(FIXTURES / "fixture1_small_2layer"),
                        "--order",
                        str(order_file),
                        "--rules",
                        str(custom_rules),
                        "--catalog",
                        str(custom_cat),
                        "--format",
                        "json",
                    ]
                )
            self.assertEqual(emit_rc, EXIT_OK)
            emit_data = json.loads(emit_buf.getvalue())
            self.assertEqual(emit_data, emit_lceda_advisory_script(core_audit))
            self.assertEqual(emit_data["audit_exit_code"], int(core_audit["exit_code"]))
            self.assertTrue(emit_data["readonly_sha256_verified"])

            # Standalone --counts mode supports --rules and rejects --catalog cleanly.
            cnt_buf = io.StringIO()
            with redirect_stdout(cnt_buf):
                cnt_rc = cli.main(
                    ["bom-cost", "--counts", "5", "2", "--coupon", "0", "--extra", "0", "--rules", str(custom_rules), "--format", "json"]
                )
            self.assertEqual(cnt_rc, EXIT_OK)
            cnt_data = json.loads(cnt_buf.getvalue())
            self.assertEqual(cnt_data["rates"]["eco_extended"], 3500)
            self.assertEqual(cnt_data["eco_fen"], 5000 + 2 * 3500)

            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                bad_cnt_rc = cli.main(["bom-cost", "--counts", "5", "2", "--catalog", str(custom_cat)])
            self.assertEqual(bad_cnt_rc, EXIT_ERROR)
            self.assertIn("--catalog", err_buf.getvalue())

            # Negative paths: missing, directory, NUL, blank, invalid JSON, missing sections, corrupt SQLite.
            missing_file = base / "nope.json"
            bad_dir = base / "a_dir"
            bad_dir.mkdir()
            not_json = base / "not_json.json"
            not_json.write_text("{broken", encoding="utf-8")
            list_json = base / "list.json"
            list_json.write_text("[]", encoding="utf-8")
            missing_sec = base / "missing_sec.json"
            missing_sec.write_text(json.dumps({"version": "x"}), encoding="utf-8")
            missing_rate_key = base / "missing_rate_key.json"
            d_miss = json.loads(DEFAULT_RULES_PATH.read_text(encoding="utf-8"))
            del d_miss["smt_rates_cn_fen"]["eco_extended"]
            missing_rate_key.write_text(json.dumps(d_miss), encoding="utf-8")
            corrupt_db = base / "corrupt.sqlite"
            corrupt_db.write_bytes(b"definitely not a sqlite database")
            empty_tables_db = base / "empty_tables.sqlite"
            sqlite3.connect(empty_tables_db).close()

            bad_rules_cases = [str(missing_file), str(bad_dir), "a\x00b.json", "", str(not_json), str(list_json), str(missing_sec), str(missing_rate_key)]
            for bad_r in bad_rules_cases:
                with self.subTest(bad_rules=bad_r):
                    eb = io.StringIO()
                    with redirect_stderr(eb):
                        rc = cli.main(["audit", str(FIXTURES / "fixture1_small_2layer"), "--rules", bad_r])
                    self.assertEqual(rc, EXIT_ERROR)
                    resp = handle_jsonrpc_message(
                        {
                            "jsonrpc": "2.0",
                            "id": 99,
                            "method": "tools/call",
                            "params": {
                                "name": "audit_board",
                                "arguments": {
                                    "project_path": str(FIXTURES / "fixture1_small_2layer"),
                                    "rules_path": bad_r,
                                },
                            },
                        }
                    )
                    self.assertTrue(resp["result"]["isError"])
                    self.assertEqual(resp["result"]["_meta"]["exit_code"], EXIT_ERROR)

            bad_cat_cases = [str(missing_file), str(bad_dir), "a\x00b.sqlite", "", str(corrupt_db), str(empty_tables_db)]
            for bad_c in bad_cat_cases:
                with self.subTest(bad_catalog=bad_c):
                    eb = io.StringIO()
                    with redirect_stderr(eb):
                        rc = cli.main(["audit", str(FIXTURES / "fixture1_small_2layer"), "--catalog", bad_c])
                    self.assertEqual(rc, EXIT_ERROR)
                    resp = handle_jsonrpc_message(
                        {
                            "jsonrpc": "2.0",
                            "id": 98,
                            "method": "tools/call",
                            "params": {
                                "name": "audit_board",
                                "arguments": {
                                    "project_path": str(FIXTURES / "fixture1_small_2layer"),
                                    "catalog_path": bad_c,
                                },
                            },
                        }
                    )
                    self.assertTrue(resp["result"]["isError"])
                    self.assertEqual(resp["result"]["_meta"]["exit_code"], EXIT_ERROR)

            # Invalid --rules/--catalog must still exit 3 on needs_board_selection and error projects.
            for proj in (FIXTURES / "fixture2_complex_4layer_multiboard", base / "nonexistent_proj"):
                for flag_args in (["--rules", str(missing_file)], ["--catalog", str(bad_dir)]):
                    eb = io.StringIO()
                    with redirect_stderr(eb):
                        rc = cli.main(["audit", str(proj), *flag_args])
                    self.assertEqual(rc, EXIT_ERROR)
            for flag_args in (["--rules", str(missing_file)], ["--catalog", str(corrupt_db)]):
                eb = io.StringIO()
                with redirect_stderr(eb):
                    rc = cli.main(["emit-lceda-script", str(FIXTURES / "fixture1_small_2layer"), *flag_args])
                self.assertEqual(rc, EXIT_ERROR)

            # Direct MCP tool schema check confirms 1-to-1 optional overrides on the 4 tools only.
            schema_props = {t["name"]: set(t["inputSchema"]["properties"]) for t in TOOL_SCHEMAS}
            self.assertIn("rules_path", schema_props["check_fab_gates"])
            self.assertNotIn("catalog_path", schema_props["check_fab_gates"])
            self.assertIn("rules_path", schema_props["analyze_bom_cost"])
            self.assertIn("catalog_path", schema_props["analyze_bom_cost"])
            self.assertNotIn("rules_path", schema_props["check_safety_guardrails"])
            self.assertIn("catalog_path", schema_props["check_safety_guardrails"])
            self.assertIn("rules_path", schema_props["audit_board"])
            self.assertIn("catalog_path", schema_props["audit_board"])
            for unchanged_tool in ("inspect_eprj3", "check_pcb_dfm", "diff_gate_reports"):
                self.assertNotIn("rules_path", schema_props[unchanged_tool])
                self.assertNotIn("catalog_path", schema_props[unchanged_tool])

            # Direct loader validation errors
            with self.assertRaises(ValueError):
                read_rules_json(list_json)
            with self.assertRaises(ValueError):
                load_rules(missing_sec)
            with self.assertRaises(ValueError):
                load_rates(missing_rate_key)
            with self.assertRaises(ValueError):
                load_rates_meta(not_json)
            with self.assertRaises(ValueError):
                OfflineCatalog(corrupt_db)
            with self.assertRaises(ValueError):
                OfflineCatalog(empty_tables_db)
            with self.assertRaises(FileNotFoundError):
                OfflineCatalog(missing_file)
            with self.assertRaises(ValueError):
                OfflineCatalog(bad_dir)

    def test_cross_tier_quote_confidence_matrix_and_markdown(self) -> None:
        comps_known = [
            {"designator": "R1", "lcsc": "C25744", "assembly_role": "SMD", "fitted": True, "library": "basic"},
            {"designator": "R2", "lcsc": "C60490", "assembly_role": "SMD", "fitted": True, "library": "extended"},
        ]
        # 1) diff_fee_fen & diff_fee_yuan -> diff_fee_only / conditional_diff_fee_only
        for order in ({"std_diff_fee_fen": 0}, {"std_diff_fee_yuan": "12.50"}):
            res = analyze_bom_cost(comps_known, catalog=None, order_config=order)
            self.assertEqual(res["summary"]["cross_tier_quote_basis"], "diff_fee_only")
            self.assertEqual(res["summary"]["cross_tier_confidence"], "conditional_diff_fee_only")
            self.assertIsNotNone(res["cross_tier_confidence_note"])
            self.assertIn("std_diff_fee_*", res["cross_tier_confidence_note"])

        # 2) std_minus_eco_other_fen & yuan -> all_other_fees_reconciled / full_other_fees_reconciled
        for order in ({"std_minus_eco_other_fen": 0}, {"std_minus_eco_other_yuan": "12.50"}):
            res = analyze_bom_cost(comps_known, catalog=None, order_config=order)
            self.assertEqual(res["summary"]["cross_tier_quote_basis"], "all_other_fees_reconciled")
            self.assertEqual(res["summary"]["cross_tier_confidence"], "full_other_fees_reconciled")
            self.assertIsNotNone(res["cross_tier_confidence_note"])
            self.assertIn("std_minus_eco_other_*", res["cross_tier_confidence_note"])

        # 3) Missing diff quote -> none / unverified_pending_quote
        res_pending = analyze_bom_cost(comps_known, catalog=None, order_config={})
        self.assertEqual(res_pending["summary"]["cross_tier_recommendation"], "eco_default_pending_quote")
        self.assertEqual(res_pending["summary"]["cross_tier_quote_basis"], "none")
        self.assertEqual(res_pending["summary"]["cross_tier_confidence"], "unverified_pending_quote")
        self.assertIsNone(res_pending["cross_tier_confidence_note"])

        # 4) Double-sided forced standard -> none / not_applicable
        res_both = analyze_bom_cost(comps_known, catalog=None, order_config={"mounting_sides": "both", "std_diff_fee_fen": 0})
        self.assertEqual(res_both["summary"]["cross_tier_recommendation"], "standard_required_by_process")
        self.assertEqual(res_both["summary"]["cross_tier_quote_basis"], "none")
        self.assertEqual(res_both["summary"]["cross_tier_confidence"], "not_applicable")
        self.assertIsNone(res_both["cross_tier_confidence_note"])

        # 5) eco_eligible=None (needs_review) -> none / not_applicable
        fg_review = {"economic_smt_2026": {"status": "needs_review", "findings": []}, "fab_manufacturability": {"manufacturable": "needs_review"}}
        res_review = analyze_bom_cost(comps_known, catalog=None, fab_gates=fg_review, order_config={"std_diff_fee_fen": 0})
        self.assertEqual(res_review["summary"]["cross_tier_recommendation"], "unknown")
        self.assertEqual(res_review["summary"]["cross_tier_quote_basis"], "none")
        self.assertEqual(res_review["summary"]["cross_tier_confidence"], "not_applicable")
        self.assertIsNone(res_review["cross_tier_confidence_note"])

        # 6) Unknown part or unknown K -> none / not_applicable
        comps_unk = [{"designator": "U1", "lcsc": "C99999999", "assembly_role": "SMD", "fitted": True}]
        res_unk = analyze_bom_cost(comps_unk, catalog=None, order_config={"std_minus_eco_other_fen": 0})
        self.assertEqual(res_unk["summary"]["cross_tier_recommendation"], "unknown")
        self.assertEqual(res_unk["summary"]["cross_tier_quote_basis"], "none")
        self.assertEqual(res_unk["summary"]["cross_tier_confidence"], "not_applicable")
        self.assertIsNone(res_unk["cross_tier_confidence_note"])

        res_unk_k = analyze_bom_cost(comps_known, catalog=None, order_config={"full_reel_coupon_k": None, "std_diff_fee_fen": 0})
        self.assertEqual(res_unk_k["summary"]["cross_tier_recommendation"], "unknown")
        self.assertEqual(res_unk_k["summary"]["cross_tier_quote_basis"], "none")
        self.assertEqual(res_unk_k["summary"]["cross_tier_confidence"], "not_applicable")
        self.assertIsNone(res_unk_k["cross_tier_confidence_note"])

        # 7) Markdown rendering distinguishes both quote bases
        base_order = {
            "soldermask_color": "green",
            "surface_finish": "OSP",
            "pcb_quantity": 5,
            "customer_panelize": False,
        }
        aud_diff = audit_board(FIXTURES / "fixture1_small_2layer", order_config={**base_order, "std_diff_fee_fen": 0})
        md_diff = render_audit_markdown(aud_diff)
        self.assertIn("有条件比较（仅填差价费，默认其余费用持平）", md_diff)
        self.assertIn("口径说明", md_diff)
        self.assertIn(aud_diff["bom_cost"]["cross_tier_confidence_note"], md_diff)

        aud_full = audit_board(FIXTURES / "fixture1_small_2layer", order_config={**base_order, "std_minus_eco_other_fen": 0})
        md_full = render_audit_markdown(aud_full)
        self.assertIn("全口径核对（两档其他费用全核齐）", md_full)
        self.assertNotIn("口径说明", md_full)

    def test_hygiene_zero_third_party_no_parents2_pure_lf_and_single_data_source(self) -> None:
        stdlib = set(sys.stdlib_module_names)
        pkg_dir = SRC / "jlc_fabgate"
        for py_file in sorted(pkg_dir.rglob("*.py")):
            source = py_file.read_text(encoding="utf-8")
            self.assertNotIn("parents[2]", source, f"Found parents[2] in {py_file}")
            tree = ast.parse(source, filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertIn(top, stdlib, f"Non-stdlib import {alias.name!r} in {py_file}")
                elif isinstance(node, ast.ImportFrom):
                    if node.level == 0 and node.module is not None:
                        top = node.module.split(".")[0]
                        self.assertIn(top, stdlib, f"Non-stdlib import from {node.module!r} in {py_file}")

        for lf_path in (
            FIXTURES / "order_dfm_trap.json",
            FIXTURES / "order_eco.json",
            FIXTURES / "order_osp_trap.json",
            pkg_dir / "data" / "rules_2026_cn.json",
        ):
            raw = lf_path.read_bytes()
            self.assertNotIn(b"\r\n", raw, f"CRLF found in {lf_path}")
            self.assertNotIn(b"\r", raw, f"CR found in {lf_path}")

        # Single source of truth: runtime data lives strictly inside src/jlc_fabgate/data/.
        self.assertFalse((ROOT / "data" / "rules_2026_cn.json").exists())
        self.assertFalse((ROOT / "data" / "catalog_snapshot.sqlite").exists())
        self.assertTrue((ROOT / "data" / "catalog_seed_cn.json").is_file())
        self.assertTrue((pkg_dir / "data" / "rules_2026_cn.json").is_file())
        self.assertTrue((pkg_dir / "data" / "catalog_snapshot.sqlite").is_file())

        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(pyproject["project"]["version"], "1.2.0")
        self.assertEqual(__version__, "1.2.0")
        self.assertEqual(pyproject["project"]["dependencies"], [])
        self.assertEqual(
            pyproject["tool"]["setuptools"]["package-data"]["jlc_fabgate.data"],
            ["*.json", "*.sqlite"],
        )


if __name__ == "__main__":
    unittest.main()
