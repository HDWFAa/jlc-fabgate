"""Regression tests for M2-fix1 contracts (Q-01 through Q-05).

Pure Python 3.12+ standard library only. All fixture mutations happen inside
`tempfile.TemporaryDirectory()` copies; committed fixtures and real boards are never modified.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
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
from jlc_fabgate.mcp_server import handle_jsonrpc_message
from jlc_fabgate.parser import compute_dir_sha256, inspect_eprj3
from test_jlc_dfm_report import (
    _build_xlsx,
    _default_pcb_items,
    _default_smt_items,
    _make_binding,
    _reason_codes,
)


def _rec(outer: dict[str, Any], inner: Any) -> str:
    return f"{json.dumps(outer, ensure_ascii=False)}||{json.dumps(inner, ensure_ascii=False)}|"


def _no_utf8_env() -> dict[str, str]:
    keep_keys = {
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATH",
        "PATHEXT",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "HOME",
        "HOMEDRIVE",
        "HOMEPATH",
        "LOCALAPPDATA",
        "APPDATA",
    }
    env = {k: v for k, v in os.environ.items() if k.upper() in keep_keys}
    env["PYTHONPATH"] = str(SRC)
    env.pop("PYTHONUTF8", None)
    env.pop("PYTHONIOENCODING", None)
    return env


def _run_cli(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    run_env = dict(os.environ) if env is None else dict(env)
    run_env["PYTHONPATH"] = str(SRC)
    return subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", "jlc_fabgate.cli", *args],
        cwd=str(ROOT),
        env=run_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _run_mcp_raw_pipe(
    raw_input: bytes,
    *,
    strip_utf8_env: bool = True,
) -> tuple[subprocess.CompletedProcess[bytes], list[dict[str, Any]]]:
    cmd = [sys.executable, "-B", "-S", "-m", "jlc_fabgate.mcp_server"]
    env = _no_utf8_env() if strip_utf8_env else {**os.environ, "PYTHONPATH": str(SRC)}
    proc = subprocess.run(
        cmd,
        cwd=str(ROOT),
        env=env,
        input=raw_input,
        capture_output=True,
        text=False,
        check=False,
    )
    frames: list[dict[str, Any]] = []
    if proc.stdout:
        for raw_line in proc.stdout.splitlines():
            if raw_line.strip():
                frames.append(json.loads(raw_line.decode("utf-8")))
    return proc, frames


def _encode_rpc(msgs: list[dict[str, Any]]) -> bytes:
    return b"".join((json.dumps(m, ensure_ascii=False) + "\n").encode("utf-8") for m in msgs)


def _copy_fixture(name: str, dst: Path) -> Path:
    shutil.copytree(FIXTURES / name, dst)
    return dst


def _reverse_pcbs_order(eprj_path: Path) -> None:
    data = json.loads(eprj_path.read_text(encoding="utf-8"))
    pcbs = data["profile"]["pcbs"]
    data["profile"]["pcbs"] = dict(reversed(list(pcbs.items())))
    eprj_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _append_sch_r1_dnp(sch_path: Path, *, ticket_base: int = 11, lcsc: str = "C99999") -> None:
    lines = [
        _rec({"type": "COMPONENT", "ticket": ticket_base, "id": "sch_c_r1"}, {"attrs": {}}),
        _rec(
            {"type": "ATTR", "ticket": ticket_base + 1, "id": "sch_a_des"},
            {"parentId": "sch_c_r1", "key": "Designator", "value": "R1"},
        ),
        _rec(
            {"type": "ATTR", "ticket": ticket_base + 2, "id": "sch_a_bom"},
            {"parentId": "sch_c_r1", "key": "Add into BOM", "value": "no"},
        ),
        _rec(
            {"type": "ATTR", "ticket": ticket_base + 3, "id": "sch_a_lcsc"},
            {"parentId": "sch_c_r1", "key": "Supplier Part", "value": lcsc},
        ),
    ]
    existing = sch_path.read_text(encoding="utf-8").rstrip("\r\n")
    sch_path.write_text(existing + "\n" + "\n".join(lines) + "\n", encoding="utf-8")


def _set_fixture1_r1_bom_attr(
    pcb_path: Path,
    *,
    inner_has_key: bool = False,
    inner_val: Any = None,
    ext_has_key: bool = False,
    ext_val: Any = None,
    dev_val: Any = "yes",
    dev_has_key: bool = True,
) -> None:
    new_lines: list[str] = []
    for raw in pcb_path.read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        sep = raw.find("||")
        outer = json.loads(raw[:sep])
        tail = raw[sep + 2 :]
        if tail.endswith("|"):
            tail = tail[:-1]
        inner = json.loads(tail)

        if outer.get("type") == "META" and isinstance(inner, dict) and inner.get("title") == "RC0402FR-0710KL":
            attrs = dict(inner.get("attributes") or {})
            if dev_has_key:
                attrs["Add into BOM"] = dev_val
            else:
                attrs.pop("Add into BOM", None)
            inner["attributes"] = attrs
            new_lines.append(_rec(outer, inner))
            continue

        if outer.get("type") == "COMPONENT" and outer.get("id") == "c1":
            attrs = dict(inner.get("attrs") or {})
            if inner_has_key:
                attrs["Add into BOM"] = inner_val
            else:
                attrs.pop("Add into BOM", None)
            inner["attrs"] = attrs
            new_lines.append(_rec(outer, inner))
            continue

        new_lines.append(raw)

    if ext_has_key:
        new_lines.append(
            _rec(
                {"type": "ATTR", "ticket": 50, "id": "c1_add_bom"},
                {"parentId": "c1", "key": "Add into BOM", "value": ext_val},
            )
        )
    pcb_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


class M2Fix1ContractsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.f1 = FIXTURES / "fixture1_small_2layer"
        cls.f2 = FIXTURES / "fixture2_complex_4layer_multiboard"
        cls.order_eco_path = FIXTURES / "order_eco.json"
        cls.order_eco = json.loads(cls.order_eco_path.read_text(encoding="utf-8"))

    # ------------------------------------------------------------------
    # Q-01: Multi-board selection order-independence & ambiguity rejection
    # ------------------------------------------------------------------
    def test_q01_multiboard_selection_order_independent_and_ambiguity_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            f2_orig = _copy_fixture("fixture2_complex_4layer_multiboard", tmp / "f2_orig")
            f2_rev = _copy_fixture("fixture2_complex_4layer_multiboard", tmp / "f2_rev")
            _reverse_pcbs_order(f2_rev / "badge_multiboard.eprj3")

            # Shared board_id "b1" MUST return needs_board_selection (exit 2) identically in both orders.
            results_b1: list[list[dict[str, str]]] = []
            for label, proj in (("orig", f2_orig), ("rev", f2_rev)):
                with self.subTest(order=label, target="b1"):
                    core = audit_board(proj, order_config=self.order_eco, board_id="b1")
                    self.assertEqual(core["exit_code"], 2)
                    self.assertEqual(core["status"], "needs_board_selection")
                    self.assertEqual(core["inspection"]["ambiguous_board_id"], "b1")
                    avail = core["inspection"]["available_boards"]
                    self.assertEqual([b["pcb_uuid"] for b in avail], ["uuid-MainBoard", "uuid-SubBoard"])
                    results_b1.append(avail)

                    # Agent action keeps board_titles and exposes boards with pcb_uuid/pcb_title/board_id/pcb_file.
                    act = core["agent_actions"][0]
                    self.assertEqual(act["rule_code"], "NEEDS_BOARD_SELECTION")
                    self.assertIn("歧义", act["summary"])
                    self.assertEqual(act["untrusted_data"]["board_titles"], ["MainBoard", "SubBoard"])
                    self.assertEqual(
                        [b["pcb_uuid"] for b in act["untrusted_data"]["boards"]],
                        ["uuid-MainBoard", "uuid-SubBoard"],
                    )
                    for b in act["untrusted_data"]["boards"]:
                        self.assertEqual(set(b.keys()), {"pcb_uuid", "pcb_title", "board_id", "pcb_file"})

                    # CLI parity
                    cli = _run_cli(
                        "audit", str(proj), "--board", "b1", "--order", str(self.order_eco_path), "--format", "json"
                    )
                    self.assertEqual(cli.returncode, 2, cli.stderr)
                    cli_json = json.loads(cli.stdout)
                    self.assertEqual(cli_json["status"], "needs_board_selection")
                    self.assertEqual(cli_json["inspection"]["available_boards"], avail)

                    # MCP parity
                    mcp_resp = handle_jsonrpc_message(
                        {
                            "jsonrpc": "2.0",
                            "id": 11,
                            "method": "tools/call",
                            "params": {
                                "name": "audit_board",
                                "arguments": {
                                    "project_path": str(proj),
                                    "board_id": "b1",
                                    "order_config": self.order_eco,
                                },
                            },
                        }
                    )
                    self.assertFalse(mcp_resp["result"]["isError"])
                    self.assertEqual(mcp_resp["result"]["_meta"]["exit_code"], 2)
                    mcp_json = json.loads(mcp_resp["result"]["content"][0]["text"])
                    self.assertEqual(mcp_json["inspection"]["available_boards"], avail)

            self.assertEqual(results_b1[0], results_b1[1])

            # Unique selectors resolve to the exact same pcb_uuid regardless of dict order.
            for selector, exp_uuid in (
                ("MainBoard", "uuid-MainBoard"),
                ("SubBoard", "uuid-SubBoard"),
                ("uuid-MainBoard", "uuid-MainBoard"),
                ("uuid-SubBoard", "uuid-SubBoard"),
            ):
                for label, proj in (("orig", f2_orig), ("rev", f2_rev)):
                    with self.subTest(order=label, selector=selector):
                        insp = inspect_eprj3(proj, board_id=selector)
                        self.assertEqual(insp["status"], "ok")
                        self.assertEqual(insp["selected_board"]["pcb_uuid"], exp_uuid)

            # Duplicate pcb_title collision -> title rejected with exit 2, unique pcb_uuid succeeds.
            f2_dup = _copy_fixture("fixture2_complex_4layer_multiboard", tmp / "f2_dup")
            eprj_dup = f2_dup / "badge_multiboard.eprj3"
            dup_data = json.loads(eprj_dup.read_text(encoding="utf-8"))
            dup_data["profile"]["pcbs"]["uuid-MainBoard"]["title"] = "DupTitle"
            dup_data["profile"]["pcbs"]["uuid-SubBoard"]["title"] = "DupTitle"
            eprj_dup.write_text(json.dumps(dup_data, ensure_ascii=False, indent=2), encoding="utf-8")

            r_dup = audit_board(f2_dup, order_config=self.order_eco, board_id="DupTitle")
            self.assertEqual(r_dup["exit_code"], 2)
            self.assertEqual(r_dup["status"], "needs_board_selection")
            self.assertEqual(r_dup["inspection"]["ambiguous_board_id"], "DupTitle")
            self.assertEqual(
                [b["pcb_uuid"] for b in r_dup["inspection"]["available_boards"]],
                ["uuid-MainBoard", "uuid-SubBoard"],
            )
            r_uuid = inspect_eprj3(f2_dup, board_id="uuid-SubBoard")
            self.assertEqual(r_uuid["status"], "ok")
            self.assertEqual(r_uuid["selected_board"]["pcb_uuid"], "uuid-SubBoard")

    # ------------------------------------------------------------------
    # Q-02: Multi-board schematic cross-board isolation
    # ------------------------------------------------------------------
    def test_q02_multiboard_schematic_isolation_and_singleboard_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            # 1) SubBoard moved to b2 (no schematic); b1 schematic marks R1 DNP -> SubBoard MUST NOT be polluted.
            proj = _copy_fixture("fixture2_complex_4layer_multiboard", tmp / "f2_iso")
            eprj = proj / "badge_multiboard.eprj3"
            idx = json.loads(eprj.read_text(encoding="utf-8"))
            idx["profile"]["pcbs"]["uuid-SubBoard"]["board"] = "b2"
            eprj.write_text(json.dumps(idx, ensure_ascii=False, indent=2), encoding="utf-8")

            before_sub = audit_board(proj, order_config=self.order_eco, board_id="uuid-SubBoard")
            self.assertEqual(before_sub["inspection"]["status"], "ok")
            r1_before = next(c for c in before_sub["inspection"]["components"] if c["designator"] == "R1")
            cost_before = before_sub["bom_cost"]["summary"]["eco_subtotal_fen"]
            parts_before = before_sub["bom_cost"]["summary"]["smd_unique_parts"]

            # Pollute b1's schematic with R1 Add into BOM=no and a bogus LCSC.
            _append_sch_r1_dnp(proj / "sch" / "Schematic1" / "P1.esch2", ticket_base=11, lcsc="C99999")
            after_sub = audit_board(proj, order_config=self.order_eco, board_id="uuid-SubBoard")
            self.assertEqual(after_sub["inspection"]["status"], "ok")
            r1_after = next(c for c in after_sub["inspection"]["components"] if c["designator"] == "R1")
            self.assertEqual(r1_after["assembly_role"], r1_before["assembly_role"])
            self.assertEqual(r1_after["lcsc"], r1_before["lcsc"])
            self.assertEqual(after_sub["bom_cost"]["summary"]["eco_subtotal_fen"], cost_before)
            self.assertEqual(after_sub["bom_cost"]["summary"]["smd_unique_parts"], parts_before)
            self.assertTrue(
                any("跳过其他板卡的原理图属性补全" in w for w in after_sub["inspection"]["warnings"])
            )

            # 2) Attach dedicated sch-2 to b2 marking R1 DNP -> SubBoard detects DNP, MainBoard unaffected.
            proj2 = _copy_fixture("fixture2_complex_4layer_multiboard", tmp / "f2_dedicated")
            eprj2 = proj2 / "badge_multiboard.eprj3"
            idx2 = json.loads(eprj2.read_text(encoding="utf-8"))
            idx2["profile"]["pcbs"]["uuid-SubBoard"]["board"] = "b2"
            idx2["profile"]["schematics"]["sch-2"] = {
                "uuid": "sch-2",
                "name": "Schematic2",
                "board": "b2",
            }
            idx2["profile"]["sheets"]["sheet-2"] = {
                "uuid": "sheet-2",
                "title": "P2",
                "schematic_uuid": "sch-2",
            }
            eprj2.write_text(json.dumps(idx2, ensure_ascii=False, indent=2), encoding="utf-8")
            sch2_dir = proj2 / "sch" / "Schematic2"
            sch2_dir.mkdir(parents=True, exist_ok=True)
            sch2_file = sch2_dir / "P2.esch2"
            sch2_file.write_text(
                _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "SCH_PAGE", "uuid": "sheet-2", "client": "fg"})
                + "\n",
                encoding="utf-8",
            )
            _append_sch_r1_dnp(sch2_file, ticket_base=21, lcsc="C88888")

            sub_ded = audit_board(proj2, order_config=self.order_eco, board_id="uuid-SubBoard")
            main_ded = audit_board(proj2, order_config=self.order_eco, board_id="uuid-MainBoard")
            sub_r1 = next(c for c in sub_ded["inspection"]["components"] if c["designator"] == "R1")
            main_r1 = next(c for c in main_ded["inspection"]["components"] if c["designator"] == "R1")
            self.assertEqual(sub_r1["assembly_role"], "DNP")
            self.assertEqual(main_r1["assembly_role"], "SMD")
            self.assertEqual(main_r1["lcsc"], "C25744")

            # 3) Single-board fixture without profile.sheets retains fallback scanning (and excludes simSchematics).
            sb = _copy_fixture("fixture1_small_2layer", tmp / "f1_no_sheets")
            sb_eprj = sb / "small_board.eprj3"
            sb_idx = json.loads(sb_eprj.read_text(encoding="utf-8"))
            sb_idx["profile"].pop("sheets", None)
            sb_idx["profile"].pop("schematics", None)
            sb_idx["profile"]["simSchematics"] = {"sim-1": {"uuid": "sim-1"}}
            sb_eprj.write_text(json.dumps(sb_idx, ensure_ascii=False, indent=2), encoding="utf-8")

            # Normal schematic marks R1 DNP -> MUST be picked up by single-board fallback.
            _append_sch_r1_dnp(sb / "sch" / "Schematic1" / "P1.esch2", ticket_base=31, lcsc="C60490")
            # Simulation schematic marks R2 DNP -> MUST be ignored.
            sim_dir = sb / "sch" / "Sim1"
            sim_dir.mkdir(parents=True, exist_ok=True)
            (sim_dir / "SimP1.esch2").write_text(
                "\n".join(
                    [
                        _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "SCH_PAGE", "uuid": "sim-1", "client": "fg"}),
                        _rec({"type": "COMPONENT", "ticket": 2, "id": "sim_c"}, {"attrs": {}}),
                        _rec({"type": "ATTR", "ticket": 3, "id": "sim_des"}, {"parentId": "sim_c", "key": "Designator", "value": "R2"}),
                        _rec({"type": "ATTR", "ticket": 4, "id": "sim_bom"}, {"parentId": "sim_c", "key": "Add into BOM", "value": "no"}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            sb_insp = inspect_eprj3(sb)
            self.assertEqual(sb_insp["status"], "ok")
            by_des = {c["designator"]: c for c in sb_insp["components"]}
            self.assertEqual(by_des["R1"]["assembly_role"], "DNP")
            self.assertEqual(by_des["R2"]["assembly_role"], "SMD")

    # ------------------------------------------------------------------
    # Q-03: MCP stdio UTF-8 boundary without PYTHONUTF8 / -X utf8
    # ------------------------------------------------------------------
    def test_q03_mcp_stdio_utf8_without_pythonutf8_env(self) -> None:
        # 1) initialize + notifications/initialized + tools/list (must emit `µ` and 7 tools with rc=0)
        init_msgs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ]
        proc, frames = _run_mcp_raw_pipe(_encode_rpc(init_msgs), strip_utf8_env=True)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        self.assertNotIn(b"\r\n", proc.stdout)
        self.assertEqual(len(frames), 2)
        tools = frames[1]["result"]["tools"]
        self.assertEqual(len(tools), 7)
        self.assertIn("µ", json.dumps(tools, ensure_ascii=False))

        # 2) Chinese + space temp directory path through the same no-UTF8 pipe
        with tempfile.TemporaryDirectory() as td:
            zh_proj = _copy_fixture("fixture1_small_2layer", Path(td) / "中文 路径 测试板")
            sha_before = compute_dir_sha256(zh_proj)
            msgs = [
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {"name": "inspect_eprj3", "arguments": {"project_path": str(zh_proj)}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {
                        "name": "audit_board",
                        "arguments": {"project_path": str(zh_proj), "order_config": self.order_eco},
                    },
                },
            ]
            proc_zh, frames_zh = _run_mcp_raw_pipe(_encode_rpc(msgs), strip_utf8_env=True)
            self.assertEqual(proc_zh.returncode, 0, proc_zh.stderr.decode("utf-8", errors="replace"))
            self.assertEqual(len(frames_zh), 2)
            self.assertFalse(frames_zh[0]["result"]["isError"])
            self.assertFalse(frames_zh[1]["result"]["isError"])
            self.assertEqual(frames_zh[1]["result"]["_meta"]["exit_code"], 0)
            insp_zh = json.loads(frames_zh[0]["result"]["content"][0]["text"])
            audit_zh = json.loads(frames_zh[1]["result"]["content"][0]["text"])
            self.assertEqual(insp_zh["status"], "ok")
            self.assertNotIn("project_root", insp_zh)
            self.assertNotIn(str(zh_proj).lower(), json.dumps(insp_zh, ensure_ascii=False).lower())
            self.assertNotIn(zh_proj.as_posix().lower(), json.dumps(insp_zh, ensure_ascii=False).replace("\\\\", "/").lower())
            insp_zh_with_root = inspect_eprj3(zh_proj, include_project_root=True)
            self.assertIn("中文 路径 测试板", insp_zh_with_root["project_root"])
            self.assertEqual(audit_zh["exit_code"], 0)
            self.assertEqual(compute_dir_sha256(zh_proj), sha_before)

        # 3) Invalid UTF-8 byte line returns -32700 and server stays alive to answer ping
        bad_and_ping = b"\xff\xfe\n" + _encode_rpc([{"jsonrpc": "2.0", "id": 99, "method": "ping"}])
        proc_bad, frames_bad = _run_mcp_raw_pipe(bad_and_ping, strip_utf8_env=True)
        self.assertEqual(proc_bad.returncode, 0, proc_bad.stderr.decode("utf-8", errors="replace"))
        self.assertEqual(len(frames_bad), 2)
        self.assertEqual(frames_bad[0]["error"]["code"], -32700)
        self.assertEqual(frames_bad[1]["id"], 99)
        self.assertEqual(frames_bad[1]["result"], {})

    # ------------------------------------------------------------------
    # Q-04: Official v1.0.5 warning-only aggregation & exact item count
    # ------------------------------------------------------------------
    def test_q04_official_v105_warning_only_and_exact_item_counts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            order_path = tmp / "order_eco.json"
            order_path.write_text(json.dumps(self.order_eco, ensure_ascii=False), encoding="utf-8")
            base = audit_board(self.f1, order_config=self.order_eco)
            f1_sha = base["readonly_sha256"]

            # 1) Warning-only PCB + SMT (v1.0.5 top "不通过", 0 err, 1 warn, 2 violation rows)
            pcb_warn, pcb_warn_sha = _build_xlsx(
                tmp / "pcb_warn_v105.xlsx",
                kind="pcb",
                dims="50.00x40.00mm",
                result_label="不通过",
                error_count=0,
                warning_count=1,
                items=_default_pcb_items(
                    dims="50.00x40.00mm",
                    item_overrides={15: ("有铜插件焊盘焊环", "建议≥0.25 / 极限0.18mm", "最小0.20mm", "警告")},
                ),
                violations=[
                    ["1", "(10.0, 12.0)", "焊环偏小 0.20mm"],
                    ["2", "(15.0, 18.0)", "焊环偏小 0.21mm"],
                ],
            )
            smt_warn, smt_warn_sha = _build_xlsx(
                tmp / "smt_warn_v105.xlsx",
                kind="smt",
                dims="50.00x40.00mm",
                result_label="不通过",
                error_count=0,
                warning_count=1,
                items=_default_smt_items(
                    dims="50.00x40.00mm",
                    item_overrides={6: ("最小IC引脚间距", "最小0.4mm", "最小0.45mm", "警告")},
                ),
                violations=[
                    ["1", "(20.0, 22.0)", "引脚间距偏紧"],
                    ["2", "(21.0, 23.0)", "引脚间距偏紧"],
                ],
            )
            bind_warn = _make_binding(
                f1_sha,
                [
                    {"sha256": pcb_warn_sha, "report_type": "pcb"},
                    {"sha256": smt_warn_sha, "report_type": "smt"},
                ],
                board_identity=base["board_identity"],
                order_config_sha256=base["evaluation_context"]["order_config_sha256"],
            )
            bind_warn_path = tmp / "bind_warn.json"
            bind_warn_path.write_text(json.dumps(bind_warn, ensure_ascii=False), encoding="utf-8")

            for bound_mode, binding_obj, bind_cli, exp_bstat, exp_stat in (
                ("unbound", None, [], "unbound_reference_only", "reference_only"),
                ("bound", bind_warn, ["--jlc-dfm-binding", str(bind_warn_path)], "verified_bound", "warning"),
            ):
                with self.subTest(mode=bound_mode):
                    core = audit_board(
                        self.f1,
                        order_config=self.order_eco,
                        jlc_dfm_reports=[pcb_warn, smt_warn],
                        jlc_dfm_binding=binding_obj,
                    )
                    cli = _run_cli(
                        "audit",
                        str(self.f1),
                        "--order",
                        str(order_path),
                        "--jlc-dfm-report",
                        str(pcb_warn),
                        "--jlc-dfm-report",
                        str(smt_warn),
                        *bind_cli,
                        "--format",
                        "json",
                    )
                    mcp_args: dict[str, Any] = {
                        "project_path": str(self.f1),
                        "order_config": self.order_eco,
                        "jlc_dfm_reports": [str(pcb_warn), str(smt_warn)],
                    }
                    if binding_obj is not None:
                        mcp_args["jlc_dfm_binding"] = binding_obj
                    mcp = handle_jsonrpc_message(
                        {
                            "jsonrpc": "2.0",
                            "id": 41,
                            "method": "tools/call",
                            "params": {"name": "audit_board", "arguments": mcp_args},
                        }
                    )
                    self.assertEqual(core["exit_code"], 0)
                    self.assertEqual(cli.returncode, 0, cli.stderr)
                    self.assertFalse(mcp["result"]["isError"])
                    self.assertEqual(mcp["result"]["_meta"]["exit_code"], 0)

                    cli_j = json.loads(cli.stdout)
                    mcp_j = json.loads(mcp["result"]["content"][0]["text"])
                    for payload in (core, cli_j, mcp_j):
                        self.assertEqual(payload["exit_code"], 0)
                        self.assertEqual(payload["jlc_dfm_reports"]["binding_status"], exp_bstat)
                        self.assertEqual(payload["jlc_dfm_reports"]["status"], exp_stat)
                        self.assertEqual(payload["jlc_dfm_reports"]["summary"]["total_error_count"], 0)
                        self.assertEqual(payload["jlc_dfm_reports"]["summary"]["total_warning_count"], 2)
                        self.assertEqual(payload["jlc_dfm_reports"]["summary"]["total_violation_count"], 4)
                        self.assertFalse(any(a["priority"] == "P0_BLOCKER" for a in payload["agent_actions"]))
                        if bound_mode == "bound":
                            self.assertIn(
                                "JLC_DFM_OFFICIAL_WARNING",
                                _reason_codes(payload["gate_decision"], "advisory_reasons"),
                            )
                            self.assertTrue(
                                any(a["priority"] == "P2_DFM_WARN" for a in payload["agent_actions"])
                            )

            # 2) 1 error item + 18 violation rows (RA6E2 PCB1_1 shape) & 1 err + 1 warn mixed -> bound P0_BLOCKER (rc=2)
            pcb_18, pcb_18_sha = _build_xlsx(
                tmp / "pcb_18v.xlsx",
                kind="pcb",
                dims="50.00x40.00mm",
                result_label="不通过",
                error_count=1,
                warning_count=0,
                items=_default_pcb_items(
                    dims="50.00x40.00mm",
                    item_overrides={13: ("最小线距", "最小0.1mm", "最小0.09mm", "错误")},
                ),
                violations=[[str(i), f"({i}.0, {i}.0)", "线距不足"] for i in range(1, 19)],
            )
            pcb_mix, pcb_mix_sha = _build_xlsx(
                tmp / "pcb_mix.xlsx",
                kind="pcb",
                dims="50.00x40.00mm",
                result_label="不通过",
                error_count=1,
                warning_count=1,
                items=_default_pcb_items(
                    dims="50.00x40.00mm",
                    item_overrides={
                        13: ("最小线距", "最小0.1mm", "最小0.09mm", "错误"),
                        15: ("有铜插件焊盘焊环", "建议≥0.25", "最小0.20mm", "警告"),
                    },
                ),
                violations=[
                    ["1", "(1.0, 2.0)", "线距不足"],
                    ["2", "(3.0, 4.0)", "焊环偏小"],
                    ["3", "(5.0, 6.0)", "焊环偏小"],
                ],
            )
            for tag, fpath, fsha, exp_viols in (
                ("1err_18v", pcb_18, pcb_18_sha, 18),
                ("1err_1warn", pcb_mix, pcb_mix_sha, 3),
            ):
                with self.subTest(case=tag):
                    parsed = parse_jlc_dfm_xlsx(fpath)
                    self.assertEqual(len(parsed["violations"]), exp_viols)
                    bnd = _make_binding(
                        f1_sha,
                        [{"sha256": fsha, "report_type": "pcb"}],
                        board_identity=base["board_identity"],
                        order_config_sha256=base["evaluation_context"]["order_config_sha256"],
                    )
                    res = audit_board(
                        self.f1, order_config=self.order_eco, jlc_dfm_reports=[fpath], jlc_dfm_binding=bnd
                    )
                    self.assertEqual(res["exit_code"], 2)
                    self.assertIn("JLC_DFM_OFFICIAL_ERROR", _reason_codes(res["gate_decision"], "blocking_reasons"))
                    self.assertTrue(any(a["priority"] == "P0_BLOCKER" for a in res["agent_actions"]))

            # 3) All fail-closed negatives across Core / CLI / MCP
            negatives = [
                (
                    "pass_with_warning",
                    {
                        "result_label": "通过",
                        "error_count": 0,
                        "warning_count": 1,
                        "items": _default_pcb_items(
                            dims="50.00x40.00mm",
                            item_overrides={15: ("有铜插件焊盘焊环", "≥0.25", "0.20", "警告")},
                        ),
                        "violations": [["1", "(1,1)", "警告"]],
                    },
                ),
                (
                    "unofficial_top_warning",
                    {
                        "result_label": "警告",
                        "error_count": 0,
                        "warning_count": 1,
                        "items": _default_pcb_items(
                            dims="50.00x40.00mm",
                            item_overrides={15: ("有铜插件焊盘焊环", "≥0.25", "0.20", "警告")},
                        ),
                        "violations": [["1", "(1,1)", "警告"]],
                    },
                ),
                (
                    "err_count_2_item_1",
                    {
                        "result_label": "不通过",
                        "error_count": 2,
                        "warning_count": 0,
                        "items": _default_pcb_items(
                            dims="50.00x40.00mm",
                            item_overrides={13: ("最小线距", "≥0.1mm", "0.09mm", "错误")},
                        ),
                        "violations": [["1", "(1,1)", "错误"]],
                    },
                ),
                (
                    "warn_count_2_item_1",
                    {
                        "result_label": "不通过",
                        "error_count": 0,
                        "warning_count": 2,
                        "items": _default_pcb_items(
                            dims="50.00x40.00mm",
                            item_overrides={15: ("有铜插件焊盘焊环", "≥0.25", "0.20", "警告")},
                        ),
                        "violations": [["1", "(1,1)", "警告"]],
                    },
                ),
                (
                    "zero_counts_top_fail",
                    {
                        "result_label": "不通过",
                        "error_count": 0,
                        "warning_count": 0,
                        "items": _default_pcb_items(dims="50.00x40.00mm"),
                    },
                ),
            ]
            for name, kwargs in negatives:
                with self.subTest(negative=name):
                    bad_xlsx, _ = _build_xlsx(tmp / f"neg_{name}.xlsx", kind="pcb", **kwargs)
                    with self.assertRaises(ValueError):
                        parse_jlc_dfm_xlsx(bad_xlsx)
                    cli_bad = _run_cli(
                        "audit",
                        str(self.f1),
                        "--order",
                        str(order_path),
                        "--jlc-dfm-report",
                        str(bad_xlsx),
                        "--format",
                        "json",
                    )
                    self.assertEqual(cli_bad.returncode, 3, cli_bad.stderr)
                    mcp_bad = handle_jsonrpc_message(
                        {
                            "jsonrpc": "2.0",
                            "id": 42,
                            "method": "tools/call",
                            "params": {
                                "name": "audit_board",
                                "arguments": {
                                    "project_path": str(self.f1),
                                    "order_config": self.order_eco,
                                    "jlc_dfm_reports": [str(bad_xlsx)],
                                },
                            },
                        }
                    )
                    self.assertTrue(mcp_bad["result"]["isError"])
                    self.assertEqual(mcp_bad["result"]["_meta"]["exit_code"], 3)

    # ------------------------------------------------------------------
    # Q-05: Add into BOM types, 4-layer precedence & fail-closed errors
    # ------------------------------------------------------------------
    def test_q05_add_into_bom_types_precedence_and_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)

            # Baseline DNP using string "no"
            p_no = _copy_fixture("fixture1_small_2layer", tmp / "bom_no")
            _set_fixture1_r1_bom_attr(p_no / "pcb" / "PCB1.epcb2", inner_has_key=True, inner_val="no")
            base_dnp = audit_board(p_no, order_config=self.order_eco)
            self.assertEqual(base_dnp["exit_code"], 0)
            exp_dnp_parts = base_dnp["bom_cost"]["summary"]["smd_unique_parts"]
            exp_dnp_fen = base_dnp["bom_cost"]["summary"]["eco_subtotal_fen"]

            # All DNP representations match string "no" exactly
            for label, kwargs in (
                ("inner_false", {"inner_has_key": True, "inner_val": False}),
                ("inner_0", {"inner_has_key": True, "inner_val": 0}),
                ("ext_false", {"ext_has_key": True, "ext_val": False}),
                ("ext_0", {"ext_has_key": True, "ext_val": 0}),
                ("dev_false", {"dev_val": False}),
                ("dev_0", {"dev_val": 0}),
                ("str_false", {"inner_has_key": True, "inner_val": "false"}),
                ("str_0", {"inner_has_key": True, "inner_val": "0"}),
                ("str_zh_no", {"inner_has_key": True, "inner_val": "否"}),
            ):
                with self.subTest(dnp_case=label):
                    proj = _copy_fixture("fixture1_small_2layer", tmp / f"dnp_{label}")
                    _set_fixture1_r1_bom_attr(proj / "pcb" / "PCB1.epcb2", **kwargs)
                    res = audit_board(proj, order_config=self.order_eco)
                    self.assertEqual(res["exit_code"], 0)
                    r1 = next(c for c in res["inspection"]["components"] if c["designator"] == "R1")
                    self.assertEqual(r1["assembly_role"], "DNP")
                    self.assertEqual(res["bom_cost"]["summary"]["smd_unique_parts"], exp_dnp_parts)
                    self.assertEqual(res["bom_cost"]["summary"]["eco_subtotal_fen"], exp_dnp_fen)

            # Fitted overrides & precedence + empty-string transparent fallback
            for label, kwargs, exp_role in (
                ("ext_true_overrides_inner_no", {"inner_has_key": True, "inner_val": "no", "ext_has_key": True, "ext_val": True}, "SMD"),
                ("ext_1_overrides_dev_no", {"ext_has_key": True, "ext_val": 1, "dev_val": "no"}, "SMD"),
                ("ext_false_overrides_inner_yes", {"inner_has_key": True, "inner_val": "yes", "ext_has_key": True, "ext_val": False}, "DNP"),
                ("ext_empty_falls_back_to_inner_false", {"inner_has_key": True, "inner_val": False, "ext_has_key": True, "ext_val": ""}, "DNP"),
                ("ext_ws_falls_back_to_dev_0", {"ext_has_key": True, "ext_val": "   ", "dev_val": 0}, "DNP"),
            ):
                with self.subTest(prio_case=label):
                    proj = _copy_fixture("fixture1_small_2layer", tmp / f"prio_{label}")
                    _set_fixture1_r1_bom_attr(proj / "pcb" / "PCB1.epcb2", **kwargs)
                    res = audit_board(proj, order_config=self.order_eco)
                    self.assertEqual(res["exit_code"], 0)
                    r1 = next(c for c in res["inspection"]["components"] if c["designator"] == "R1")
                    self.assertEqual(r1["assembly_role"], exp_role)

            # Schematic ATTR layer: False overrides DEVICE "yes"; PCB empty falls through to schematic False
            sch_proj = _copy_fixture("fixture1_small_2layer", tmp / "sch_false")
            _set_fixture1_r1_bom_attr(sch_proj / "pcb" / "PCB1.epcb2", inner_has_key=True, inner_val="", dev_val="yes")
            sch_file = sch_proj / "sch" / "Schematic1" / "P1.esch2"
            sch_text = sch_file.read_text(encoding="utf-8").rstrip("\r\n")
            sch_file.write_text(
                sch_text
                + "\n"
                + "\n".join(
                    [
                        _rec({"type": "COMPONENT", "ticket": 10, "id": "sc1"}, {"attrs": {}}),
                        _rec({"type": "ATTR", "ticket": 11, "id": "sa1"}, {"parentId": "sc1", "key": "Designator", "value": "R1"}),
                        _rec({"type": "ATTR", "ticket": 12, "id": "sa2"}, {"parentId": "sc1", "key": "Add into BOM", "value": False}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            sch_res = audit_board(sch_proj, order_config=self.order_eco)
            self.assertEqual(sch_res["exit_code"], 0)
            sch_r1 = next(c for c in sch_res["inspection"]["components"] if c["designator"] == "R1")
            self.assertEqual(sch_r1["assembly_role"], "DNP")

            # Invalid types and values MUST fail closed (parse_errors + status="error" + exit_code=3)
            for label, bad_val in (
                ("list", [False]),
                ("dict", {"v": 0}),
                ("float", 0.5),
                ("int_2", 2),
                ("str_maybe", "maybe"),
            ):
                with self.subTest(invalid_case=label):
                    bad_proj = _copy_fixture("fixture1_small_2layer", tmp / f"bad_{label}")
                    _set_fixture1_r1_bom_attr(bad_proj / "pcb" / "PCB1.epcb2", ext_has_key=True, ext_val=bad_val)
                    res_bad = audit_board(bad_proj, order_config=self.order_eco)
                    self.assertEqual(res_bad["exit_code"], 3)
                    self.assertEqual(res_bad["inspection"]["status"], "error")
                    self.assertTrue(res_bad["inspection"]["parse_errors"])
                    self.assertTrue(any("R1" in e["reason"] and "Add into BOM" in e["reason"] for e in res_bad["inspection"]["parse_errors"]))


if __name__ == "__main__":
    unittest.main()
