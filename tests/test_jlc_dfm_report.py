"""Unit & integration tests for T2.2: JLC official DFM .xlsx read-only adapter (`--jlc-dfm-report`).

Pure Python 3.12 stdlib only: builds minimal `inlineStr` OpenXML `.xlsx` packages dynamically
with `zipfile` inside `tempfile.TemporaryDirectory()` so no binary `.xlsx` fixtures are committed.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as _xml_escape

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures"
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from jlc_fabgate.audit import audit_board, render_audit_markdown
from jlc_fabgate.eval_harness import diff_gate_reports, render_diff_markdown
from jlc_fabgate.jlc_dfm_report import (
    MAX_ZIP_ENTRIES,
    compute_jlc_dfm_reports_sha256,
    evaluate_jlc_dfm_reports,
    load_jlc_dfm_reports,
    parse_jlc_dfm_xlsx,
)
from jlc_fabgate.mcp_server import TOOL_SCHEMAS, handle_jsonrpc_message
from jlc_fabgate.parser import MIL_TO_MM, compute_dir_sha256
from jlc_fabgate.policy import decide_audit, decide_jlc_dfm_reports
from jlc_fabgate.validation import validate_jlc_dfm_binding, validate_jlc_dfm_reports
from test_parser import _make_minimal_eprj3

_NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
_NS_CT = "http://schemas.openxmlformats.org/package/2006/content-types"

_DEFAULT_NE555_DIR = Path.home() / "Documents" / "LCEDA-Pro" / "projects" / "NE555 呼吸灯 (CLI)"
_DEFAULT_NE555_PCB_XLSX = Path(r"c:\Users\overseas\Desktop\EDA\jlc_dfm_pcb_ne555_sample.xlsx")
_DEFAULT_NE555_SMT_XLSX = Path(r"c:\Users\overseas\Desktop\EDA\jlc_dfm_smt_ne555_sample.xlsx")


def _col_letter(idx_1based: int) -> str:
    chars: list[str] = []
    n = idx_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(ord("A") + rem))
    return "".join(reversed(chars))


def _inline_cell_xml(ref: str, text: str, *, style: str = "1") -> str:
    escaped = _xml_escape(text)
    return f'<c r="{ref}" s="{style}" t="inlineStr"><is><t xml:space="preserve">{escaped}</t></is></c>'


def _row_xml(row_num: int, values: list[str], *, raw_cells: dict[int, str] | None = None) -> str:
    cells: list[str] = []
    for col_idx, val in enumerate(values, start=1):
        ref = f"{_col_letter(col_idx)}{row_num}"
        if raw_cells and col_idx in raw_cells:
            cells.append(raw_cells[col_idx].replace("{REF}", ref))
        else:
            cells.append(_inline_cell_xml(ref, val))
    return f'<row r="{row_num}">{"".join(cells)}</row>'


def _make_sheet_xml(
    rows: list[list[str]],
    *,
    raw_cell_overrides: dict[tuple[int, int], str] | None = None,
    xml_prefix: str = "",
) -> bytes:
    row_parts: list[str] = []
    for r_idx, vals in enumerate(rows, start=1):
        row_raw: dict[int, str] = {}
        if raw_cell_overrides:
            for (rr, cc), snippet in raw_cell_overrides.items():
                if rr == r_idx:
                    row_raw[cc] = snippet
        row_parts.append(_row_xml(r_idx, vals, raw_cells=row_raw or None))
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f"{xml_prefix}"
        f'<worksheet xmlns="{_NS_MAIN}">'
        f'<sheetData>{"".join(row_parts)}</sheetData>'
        "</worksheet>"
    )
    return xml.encode("utf-8")


def _default_pcb_items(
    *,
    material: str = "FR4",
    layers: str = "2层",
    dims: str = "40.89x30.73mm",
    thickness: str = "1.6mm",
    item_overrides: dict[int, tuple[str, str, str, str]] | None = None,
) -> list[list[str]]:
    base = [
        ("1", "板材类型", "FR4 / HDI板 / 高频板 / 铝基板 / 铜基板", material, "OK"),
        ("2", "层数", "1-64层", layers, "OK"),
        ("3", "纵横尺寸", "3x3 - 670x600mm", dims, "OK"),
        ("4", "板厚", "0.4-4.8mm", thickness, "OK"),
        ("5", "外层铜厚", "（1oz，2oz）", "1oz", "OK"),
        ("6", "内层铜厚", "无内层", "无内层", "OK"),
        ("7", "过孔类型", "仅通孔", "通孔 2", "OK"),
        ("8", "钻孔直径", "0.15-6.3mm (双面板)", "0.305-1.100mm", "OK"),
        ("9", "过孔/焊盘外径", "最小0.25mm", "最小0.610mm", "OK"),
        ("10", "有铜槽孔", "最小槽宽0.5mm, 槽长1mm", "无槽孔", "OK"),
        ("11", "无铜槽孔", "最小槽宽1mm", "无槽孔", "OK"),
        ("12", "最小线宽", "最小0.1mm (单双面板)", "最小0.254mm", "OK"),
        ("13", "最小线距", "最小0.1mm (单双面板)", "线对线0.176mm", "OK"),
        ("14", "焊盘/过孔到线间距", "最小0.1mm", "最小0.155mm", "OK"),
        ("15", "有铜插件焊盘焊环", "建议≥0.25 / 极限0.18mm(双面板)", "最小0.350mm", "OK"),
        ("16", "无铜插件焊盘焊环", "建议≥0.45mm", "无无铜插件焊盘", "OK"),
        ("17", "BGA焊盘", "直径≥0.2 / 到线≥0.1mm", "无BGA焊盘", "OK"),
        ("18", "丝印字符", "高度≥0.8mm, 粗细≥0.15mm", "检查12个字符,最小高度1.143/粗细0.152mm", "OK"),
    ]
    rows: list[list[str]] = []
    for row in base:
        idx = int(row[0])
        if item_overrides and idx in item_overrides:
            name, std, actual, status = item_overrides[idx]
            rows.append([str(idx), name, std, actual, status])
        else:
            rows.append(list(row))
    return rows


def _default_smt_items(
    *,
    mounting_side: str = "TOP（单面）",
    layers: str = "2层",
    thickness: str = "1.6mm",
    dims: str = "40.89x30.73mm",
    item_overrides: dict[int, tuple[str, str, str, str]] | None = None,
) -> list[list[str]]:
    base = [
        ("1", "焊接面", "仅支持单面", mounting_side, "OK"),
        ("2", "层数", "支持2/4/6层", layers, "OK"),
        ("3", "板厚", "0.8-1.6mm", thickness, "OK"),
        ("4", "纵横尺寸", "10x10 - 470x570mm", dims, "OK"),
        ("5", "最小封装", "最小0402", "0603", "OK"),
        ("6", "最小IC引脚间距", "最小0.4mm", "最小1.270mm", "OK"),
        ("7", "BGA球径间距", "最小0.5mm", "无BGA器件", "OK"),
    ]
    rows: list[list[str]] = []
    for row in base:
        idx = int(row[0])
        if item_overrides and idx in item_overrides:
            name, std, actual, status = item_overrides[idx]
            rows.append([str(idx), name, std, actual, status])
        else:
            rows.append(list(row))
    return rows


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _build_xlsx(
    path: Path,
    *,
    kind: str = "pcb",
    title: str | None = None,
    checked_at: str = "2026/12/25 13:44:10",
    board_material: str = "FR4",
    board_thickness: str = "1.6mm",
    smt_standard: str = "经济型",
    result_label: str = "通过",
    error_count: int | str = 0,
    warning_count: int | str = 0,
    dims: str | None = None,
    metadata_rows: list[list[str]] | None = None,
    items: list[list[str]] | None = None,
    header_row: list[str] | None = None,
    leading_rows: list[list[str]] | None = None,
    pre_table_rows: list[list[str]] | None = None,
    violations: list[list[str]] | None = None,
    violations_header: list[str] | None = None,
    sheet1_name: str = "检查结果",
    sheet2_name: str = "违规明细",
    sheet1_target: str = "worksheets/sheet1.xml",
    sheet2_target: str = "worksheets/sheet2.xml",
    sheet1_zip_path: str | None = None,
    sheet2_zip_path: str | None = None,
    include_sheet1: bool = True,
    include_sheet2: bool = True,
    raw_cell_overrides_s1: dict[tuple[int, int], str] | None = None,
    xml_prefix_s1: str = "",
    xml_prefix_s2: str = "",
    raw_workbook_xml: bytes | None = None,
    raw_workbook_rels_xml: bytes | None = None,
    extra_entries: dict[str, bytes] | None = None,
    compress_type: int = zipfile.ZIP_DEFLATED,
) -> tuple[Path, str]:
    if title is None:
        title = "嘉立创 PCB DFM 检查报告" if kind == "pcb" else "嘉立创 SMT DFM 检查报告"
    if metadata_rows is None:
        if kind == "pcb":
            metadata_rows = [
                ["检查时间", checked_at],
                ["板材", board_material],
                ["板厚", board_thickness],
                ["检查结果", result_label],
                ["错误数量", str(error_count)],
                ["警告数量", str(warning_count)],
            ]
        else:
            metadata_rows = [
                ["检查时间", checked_at],
                ["使用标准", smt_standard],
                ["检查结果", result_label],
                ["错误数量", str(error_count)],
                ["警告数量", str(warning_count)],
            ]
    if items is None:
        if dims is not None:
            items = _default_pcb_items(dims=dims) if kind == "pcb" else _default_smt_items(dims=dims)
        else:
            items = _default_pcb_items() if kind == "pcb" else _default_smt_items()
    if header_row is None:
        header_row = ["编号", "检测项目", "标准值", "实际值", "结果"]
    if violations_header is None:
        violations_header = ["编号", "坐标", "原因"]
    if violations is None:
        violations = [["无违规项,全部通过", "", ""]]

    s1_rows: list[list[str]] = []
    if leading_rows:
        s1_rows.extend(leading_rows)
    s1_rows.append([title])
    s1_rows.extend(metadata_rows)
    if pre_table_rows:
        s1_rows.extend(pre_table_rows)
    else:
        s1_rows.append([])
    s1_rows.append(header_row)
    s1_rows.extend(items)

    s2_rows: list[list[str]] = [violations_header, *violations]

    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Types xmlns="{_NS_CT}">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        "</Types>"
    ).encode("utf-8")

    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_NS_PKG_REL}">'
        f'<Relationship Id="rId1" Type="{_NS_REL}/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    ).encode("utf-8")

    sheets_xml: list[str] = []
    rels_xml: list[str] = []
    if include_sheet1:
        sheets_xml.append(f'<sheet name="{_xml_escape(sheet1_name)}" sheetId="1" r:id="rId1"/>')
        rels_xml.append(f'<Relationship Id="rId1" Type="{_NS_REL}/worksheet" Target="{_xml_escape(sheet1_target)}"/>')
    if include_sheet2:
        sheets_xml.append(f'<sheet name="{_xml_escape(sheet2_name)}" sheetId="2" r:id="rId2"/>')
        rels_xml.append(f'<Relationship Id="rId2" Type="{_NS_REL}/worksheet" Target="{_xml_escape(sheet2_target)}"/>')
    rels_xml.append(f'<Relationship Id="rId3" Type="{_NS_REL}/styles" Target="styles.xml"/>')

    workbook_xml = raw_workbook_xml or (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<workbook xmlns="{_NS_MAIN}" xmlns:r="{_NS_REL}">'
        f'<sheets>{"".join(sheets_xml)}</sheets>'
        "</workbook>"
    ).encode("utf-8")
    workbook_rels_xml = raw_workbook_rels_xml or (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_NS_PKG_REL}">'
        f'{"".join(rels_xml)}'
        "</Relationships>"
    ).encode("utf-8")
    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<styleSheet xmlns="{_NS_MAIN}"/>'
    ).encode("utf-8")

    s1_member = sheet1_zip_path or f"xl/{sheet1_target.lstrip('/')}"
    s2_member = sheet2_zip_path or f"xl/{sheet2_target.lstrip('/')}"

    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=compress_type) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels_xml)
        zf.writestr("xl/styles.xml", styles_xml)
        if include_sheet1:
            zf.writestr(
                s1_member,
                _make_sheet_xml(s1_rows, raw_cell_overrides=raw_cell_overrides_s1, xml_prefix=xml_prefix_s1),
            )
        if include_sheet2:
            zf.writestr(s2_member, _make_sheet_xml(s2_rows, xml_prefix=xml_prefix_s2))
        if extra_entries:
            for member_name, data in extra_entries.items():
                zf.writestr(member_name, data)

    return path, _sha256_file(path)


def _spoof_zip_uncompressed_size(zip_bytes: bytes, target_name: str, fake_size: int) -> bytes:
    """Patch local and central directory uncompressed-size fields for `target_name` to `fake_size`."""
    buf = bytearray(zip_bytes)
    name_bytes = target_name.encode("utf-8")
    fake_le = struct.pack("<I", fake_size)

    pos = 0
    while True:
        idx = buf.find(b"PK\x03\x04", pos)
        if idx == -1:
            break
        fname_len = struct.unpack_from("<H", buf, idx + 26)[0]
        if buf[idx + 30 : idx + 30 + fname_len] == name_bytes:
            buf[idx + 22 : idx + 26] = fake_le
        pos = idx + 4

    pos = 0
    while True:
        idx = buf.find(b"PK\x01\x02", pos)
        if idx == -1:
            break
        fname_len = struct.unpack_from("<H", buf, idx + 28)[0]
        if buf[idx + 46 : idx + 46 + fname_len] == name_bytes:
            buf[idx + 24 : idx + 28] = fake_le
        pos = idx + 4

    return bytes(buf)


def _make_sized_eprj3(root: Path, *, width_mm: float, height_mm: float) -> Path:
    return _make_minimal_eprj3(
        root,
        width_mil=width_mm / MIL_TO_MM,
        height_mil=height_mm / MIL_TO_MM,
    )


def _make_binding(
    project_readonly_sha256: str,
    reports: list[dict[str, Any]],
    *,
    board_identity: dict[str, Any] | None = None,
    order_config_sha256: str | None = None,
    plugin_version: str = "1.0.5",
    note: str = "test binding",
) -> dict[str, Any]:
    binding: dict[str, Any] = {
        "project_readonly_sha256": project_readonly_sha256,
        "reports": reports,
        "plugin_version": plugin_version,
        "note": note,
    }
    if order_config_sha256 is not None:
        binding["order_config_sha256"] = order_config_sha256
    if board_identity:
        for key in ("project_uuid", "project_name", "board_uuid", "selected_board_id", "pcb_title", "pcb_file"):
            if board_identity.get(key) is not None:
                binding[key] = board_identity[key]
    return binding


def _ne555_paths() -> tuple[Path, Path, Path]:
    ne555_dir = Path(os.environ.get("JLC_FABGATE_NE555_DIR") or str(_DEFAULT_NE555_DIR))
    pcb_xlsx = Path(os.environ.get("JLC_FABGATE_JLC_DFM_PCB_XLSX") or str(_DEFAULT_NE555_PCB_XLSX))
    smt_xlsx = Path(os.environ.get("JLC_FABGATE_JLC_DFM_SMT_XLSX") or str(_DEFAULT_NE555_SMT_XLSX))
    return ne555_dir, pcb_xlsx, smt_xlsx


def _has_ne555_samples() -> bool:
    ne555_dir, pcb_xlsx, smt_xlsx = _ne555_paths()
    return ne555_dir.is_dir() and pcb_xlsx.is_file() and smt_xlsx.is_file()


def _reason_codes(gd: Any, bucket: str | None = None) -> set[str]:
    buckets = (bucket,) if bucket else ("blocking_reasons", "review_reasons", "advisory_reasons")
    codes: set[str] = set()
    for name in buckets:
        items = gd[name] if isinstance(gd, dict) else getattr(gd, name)
        for item in items:
            codes.add(item["code"] if isinstance(item, dict) else item.code)
    return codes


def _assert_no_abs_paths_in_json(testcase: unittest.TestCase, data: Any, forbidden: list[Path]) -> None:
    candidates: list[str] = []
    seen_cand: set[str] = set()
    for p in forbidden:
        for variant in (str(p), str(p.resolve()), p.as_posix(), p.resolve().as_posix()):
            if not variant:
                continue
            win_variant = variant.replace("/", "\\")
            posix_variant = variant.replace("\\", "/")
            for form in (variant, win_variant, posix_variant):
                if form not in seen_cand:
                    seen_cand.add(form)
                    candidates.append(form)

    normalized_candidates = [(c, c.replace("\\", "/").lower()) for c in candidates]

    def _check_str(s: str, where: str) -> None:
        s_slash_lower = s.replace("\\", "/").lower()
        for raw_cand, cand_slash_lower in normalized_candidates:
            testcase.assertNotIn(raw_cand, s, f"Absolute path leaked into JSON at {where}: {raw_cand}")
            testcase.assertNotIn(
                cand_slash_lower,
                s_slash_lower,
                f"Absolute path (normalized) leaked into JSON at {where}: {raw_cand}",
            )

    def _walk(node: Any, where: str = "$") -> None:
        if isinstance(node, dict):
            testcase.assertNotIn("project_root", node, f"Forbidden 'project_root' key found at {where}")
            for k, v in node.items():
                if isinstance(k, str):
                    _check_str(k, f"{where}.<key:{k}>")
                _walk(v, f"{where}.{k}")
        elif isinstance(node, (list, tuple, set)):
            for idx, item in enumerate(node):
                _walk(item, f"{where}[{idx}]")
        elif isinstance(node, str):
            _check_str(node, where)

    _walk(data)


class JlcDfmReportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.order_eco = json.loads((FIXTURES / "order_eco.json").read_text(encoding="utf-8"))
        self.order_dfm_trap = json.loads((FIXTURES / "order_dfm_trap.json").read_text(encoding="utf-8"))
        self.f1 = FIXTURES / "fixture1_small_2layer"
        self.f6 = FIXTURES / "fixture6_dfm_geometry_traps"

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

    def _run_mcp_stdio(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        env = {**os.environ, "PYTHONPATH": str(SRC), "PYTHONDONTWRITEBYTECODE": "1"}
        payload = "\n".join(json.dumps(m, ensure_ascii=False) for m in messages) + "\n"
        proc = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-m", "jlc_fabgate.mcp_server"],
            cwd=ROOT,
            input=payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]

    def _make_baseline_audit(self, proj: Path, order: dict[str, Any]) -> tuple[dict[str, Any], str]:
        sha_dir = compute_dir_sha256(proj)
        res = audit_board(proj, order_config=order)
        self.assertEqual(sha_dir, compute_dir_sha256(proj))
        return res, sha_dir

    # ------------------------------------------------------------------
    # Group 1: Normal parsing, dual ordering, placeholders, shifted rows
    # ------------------------------------------------------------------
    def test_01_normal_parsing_pcb_smt_dual_placeholders_and_shifted_rows(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pcb_path, pcb_sha = _build_xlsx(tmp / "pcb_ok.xlsx", kind="pcb")
            smt_path, smt_sha = _build_xlsx(
                tmp / "smt_ok.xlsx",
                kind="smt",
                checked_at="2026/12/25 13:45:02",
                smt_standard="经济型",
            )

            pcb = parse_jlc_dfm_xlsx(pcb_path)
            self.assertEqual(pcb["report_type"], "pcb")
            self.assertEqual(pcb["file_name"], "pcb_ok.xlsx")
            self.assertEqual(pcb["file_sha256"], pcb_sha)
            self.assertEqual(pcb["result_status"], "pass")
            self.assertEqual(pcb["error_count"], 0)
            self.assertEqual(pcb["warning_count"], 0)
            self.assertEqual(pcb["item_count"], 18)
            self.assertEqual(len(pcb["items"]), 18)
            self.assertEqual(pcb["violations"], [])
            self.assertEqual(pcb["board_material"], "FR4")
            self.assertEqual(pcb["layers_count"], 2)
            self.assertAlmostEqual(pcb["thickness_mm"], 1.6, places=3)
            self.assertAlmostEqual(pcb["width_mm"], 40.89, places=3)
            self.assertAlmostEqual(pcb["height_mm"], 30.73, places=3)
            self.assertIn("v1.0.5", pcb["format_support_note"])
            self.assertIn("sharedStrings", pcb["format_support_note"])
            _assert_no_abs_paths_in_json(self, pcb, [pcb_path])

            smt = parse_jlc_dfm_xlsx(smt_path)
            self.assertEqual(smt["report_type"], "smt")
            self.assertEqual(smt["file_name"], "smt_ok.xlsx")
            self.assertEqual(smt["file_sha256"], smt_sha)
            self.assertEqual(smt["smt_standard"], "economic")
            self.assertEqual(smt["smt_standard_label"], "经济型")
            self.assertEqual(smt["mounting_sides"], "top")
            self.assertEqual(smt["item_count"], 7)
            self.assertEqual(len(smt["items"]), 7)
            self.assertEqual(smt["violations"], [])

            # Placeholder variants -> always 0 violations
            for idx, placeholder in enumerate(("无违规项,全部通过", "无违规项，全部通过", "无违规项")):
                p_ph, _ = _build_xlsx(tmp / f"ph_{idx}.xlsx", kind="smt", violations=[[placeholder, "", ""]])
                self.assertEqual(parse_jlc_dfm_xlsx(p_ph)["violations"], [], placeholder)

            # Dual loading order independence (pcb before smt)
            dual_a = load_jlc_dfm_reports([pcb_path, smt_path])
            dual_b = load_jlc_dfm_reports([smt_path, pcb_path])
            self.assertEqual([r["report_type"] for r in dual_a], ["pcb", "smt"])
            self.assertEqual(dual_a, dual_b)
            self.assertIsNone(compute_jlc_dfm_reports_sha256("not_provided", []))
            self.assertEqual(
                compute_jlc_dfm_reports_sha256("unbound_reference_only", dual_a),
                compute_jlc_dfm_reports_sha256("unbound_reference_only", list(reversed(dual_a))),
            )

            # Full audit output JSON identical regardless of input order
            r_a = audit_board(self.f1, order_config=self.order_eco, jlc_dfm_reports=[pcb_path, smt_path])
            r_b = audit_board(self.f1, order_config=self.order_eco, jlc_dfm_reports=[smt_path, pcb_path])
            self.assertEqual(
                json.dumps(r_a, ensure_ascii=False, sort_keys=True),
                json.dumps(r_b, ensure_ascii=False, sort_keys=True),
            )
            smt_cc = next(c for c in r_a["jlc_dfm_reports"]["cross_checks"] if c["report_type"] == "smt")
            local_smt_status = smt_cc["smt_standard"]["fabgate_economic_smt_status"]
            self.assertTrue(local_smt_status)
            dual_md = render_audit_markdown(r_a)
            self.assertIn(f"vs 本地经济型门禁 `{local_smt_status}`", dual_md)
            self.assertNotIn("本地经济型门禁 ``", dual_md)
            _assert_no_abs_paths_in_json(self, r_a, [pcb_path, smt_path])

            # Non-fixed row numbers (extra blank/note rows) and custom worksheet filenames
            shifted_path, _ = _build_xlsx(
                tmp / "shifted.xlsx",
                kind="pcb",
                leading_rows=[[]],
                pre_table_rows=[["导出备注", "忽略额外说明行"], [], ["注：以下为检测明细"]],
                sheet1_target="worksheets/custom_results.xml",
                sheet2_target="worksheets/custom_violations.xml",
            )
            shifted = parse_jlc_dfm_xlsx(shifted_path)
            self.assertEqual(shifted["report_type"], "pcb")
            self.assertEqual(shifted["item_count"], 18)
            self.assertEqual(shifted["layers_count"], 2)
            self.assertAlmostEqual(shifted["width_mm"], 40.89, places=3)
            self.assertEqual(shifted["violations"], [])

    # ------------------------------------------------------------------
    # Group 2: 0.254 mm outline stroke delta & boundary threshold crossing
    # ------------------------------------------------------------------
    def test_02_outline_stroke_delta_threshold_crossing_and_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)

            # Case A: 40.64 x 30.48 vs 40.89 x 30.73 -> likely_outline_stroke_bbox_delta
            proj_small = _make_sized_eprj3(tmp / "proj_small", width_mm=40.64, height_mm=30.48)
            pcb_delta, _ = _build_xlsx(tmp / "pcb_delta.xlsx", kind="pcb", dims="40.89x30.73mm")
            res_delta = audit_board(proj_small, order_config=self.order_eco, jlc_dfm_reports=[pcb_delta])
            cc_delta = res_delta["jlc_dfm_reports"]["cross_checks"][0]
            dim_delta = cc_delta["dimensions"]
            self.assertEqual(dim_delta["status"], "likely_outline_stroke_bbox_delta")
            self.assertAlmostEqual(dim_delta["fabgate_width_mm"], 40.64, places=2)
            self.assertAlmostEqual(dim_delta["fabgate_height_mm"], 30.48, places=2)
            self.assertAlmostEqual(dim_delta["official_width_mm"], 40.89, places=2)
            self.assertAlmostEqual(dim_delta["official_height_mm"], 30.73, places=2)
            self.assertAlmostEqual(dim_delta["delta_width_mm"], 0.25, places=2)
            self.assertAlmostEqual(dim_delta["delta_height_mm"], 0.25, places=2)
            self.assertFalse(dim_delta["boundary_threshold_attention"])
            self.assertEqual(cc_delta["mismatch_codes"], [])
            # Must NOT auto-subtract 0.254 mm from official values
            self.assertAlmostEqual(res_delta["jlc_dfm_reports"]["reports"][0]["width_mm"], 40.89, places=2)
            self.assertAlmostEqual(res_delta["jlc_dfm_reports"]["reports"][0]["height_mm"], 30.73, places=2)

            # Case B: 99.80 x 50.00 vs 100.05 x 50.25 -> crosses 100.0 mm threshold
            proj_edge = _make_sized_eprj3(tmp / "proj_edge", width_mm=99.80, height_mm=50.00)
            pcb_edge, _ = _build_xlsx(tmp / "pcb_edge.xlsx", kind="pcb", dims="100.05x50.25mm")
            res_edge = audit_board(proj_edge, order_config=self.order_eco, jlc_dfm_reports=[pcb_edge])
            dim_edge = res_edge["jlc_dfm_reports"]["cross_checks"][0]["dimensions"]
            self.assertEqual(dim_edge["status"], "likely_outline_stroke_bbox_delta")
            self.assertTrue(dim_edge["boundary_threshold_attention"])
            self.assertIn(100.0, dim_edge["boundary_thresholds_hit"])
            self.assertTrue(res_edge["jlc_dfm_reports"]["summary"]["boundary_threshold_attention"])
            bdry_act = next(
                a for a in res_edge["agent_actions"] if a["rule_code"] == "JLC_DFM_BOUNDARY_THRESHOLD_ATTENTION"
            )
            self.assertEqual(bdry_act["untrusted_data"]["dimensions"][0]["file_name"], "pcb_edge.xlsx")
            edge_md = render_audit_markdown(res_edge)
            self.assertIn("100", edge_md)
            self.assertIn("pcb_edge.xlsx", edge_md)

            # Case C: 40.64 x 30.48 vs 96.52 x 49.53 -> significant_mismatch
            pcb_mismatch, _ = _build_xlsx(tmp / "pcb_mismatch.xlsx", kind="pcb", dims="96.52x49.53mm")
            res_mis = audit_board(proj_small, order_config=self.order_eco, jlc_dfm_reports=[pcb_mismatch])
            cc_mis = res_mis["jlc_dfm_reports"]["cross_checks"][0]
            self.assertEqual(cc_mis["dimensions"]["status"], "significant_mismatch")
            self.assertIn("dimension_significant_mismatch", cc_mis["mismatch_codes"])

            # Case D: exact_or_close and missing_data via evaluate_jlc_dfm_reports
            pcb_exact, _ = _build_xlsx(tmp / "pcb_exact.xlsx", kind="pcb", dims="40.64x30.48mm")
            pcb_nodim, _ = _build_xlsx(tmp / "pcb_nodim.xlsx", kind="pcb", dims="未知")
            base_res, base_sha = self._make_baseline_audit(proj_small, self.order_eco)
            ev_exact = evaluate_jlc_dfm_reports(
                load_jlc_dfm_reports([pcb_exact]),
                binding=None,
                inspection=base_res["inspection"],
                order_config=self.order_eco,
                fab_gates=base_res["fab_gates"],
                pcb_dfm=base_res["pcb_dfm"],
                board_identity=base_res["board_identity"],
                project_readonly_sha256=base_sha,
                order_config_sha256=base_res["evaluation_context"]["order_config_sha256"],
            )
            self.assertEqual(ev_exact["cross_checks"][0]["dimensions"]["status"], "exact_or_close")
            ev_nodim = evaluate_jlc_dfm_reports(
                load_jlc_dfm_reports([pcb_nodim]),
                binding=None,
                inspection=base_res["inspection"],
                order_config=self.order_eco,
                fab_gates=base_res["fab_gates"],
                pcb_dfm=base_res["pcb_dfm"],
                board_identity=base_res["board_identity"],
                project_readonly_sha256=base_sha,
                order_config_sha256=base_res["evaluation_context"]["order_config_sha256"],
            )
            self.assertEqual(ev_nodim["cross_checks"][0]["dimensions"]["status"], "missing_data")

    # ------------------------------------------------------------------
    # Group 3: unbound_reference_only iron laws
    # ------------------------------------------------------------------
    def test_03_unbound_reference_only_never_overrides_or_changes_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pcb_green, _ = _build_xlsx(tmp / "pcb_green.xlsx", kind="pcb", dims="50.00x40.00mm")
            smt_green, _ = _build_xlsx(tmp / "smt_green.xlsx", kind="smt", dims="50.00x40.00mm")

            # Local FAIL (fixture6) + unbound green -> still exit 2
            res_f6 = audit_board(self.f6, order_config=self.order_dfm_trap, jlc_dfm_reports=[pcb_green, smt_green])
            self.assertEqual(res_f6["exit_code"], 2)
            self.assertEqual(res_f6["jlc_dfm_reports"]["binding_status"], "unbound_reference_only")
            self.assertFalse(res_f6["jlc_dfm_reports"]["affects_exit_code"])
            self.assertFalse(res_f6["jlc_dfm_reports"]["can_override_local"])
            self.assertEqual(res_f6["pcb_dfm"]["status"], "FAIL")
            self.assertIn("PCB_DFM_FAIL", _reason_codes(res_f6["gate_decision"], "blocking_reasons"))
            self.assertTrue(
                any(a["priority"] == "P0_BLOCKER" and a["pillar"] == "pcb_dfm" for a in res_f6["agent_actions"])
            )

            # Local PASS (fixture1) + unbound official error -> still exit 0, NO P0_BLOCKER, P3 only
            pcb_err, _ = _build_xlsx(
                tmp / "pcb_err.xlsx",
                kind="pcb",
                dims="50.00x40.00mm",
                result_label="不通过",
                error_count=1,
                items=_default_pcb_items(
                    dims="50.00x40.00mm",
                    item_overrides={13: ("最小线距", "最小0.1mm (单双面板)", "线对线0.095mm", "错误")},
                ),
                violations=[["1", "(12.3, 4.5)", "最小线距 0.095mm < 0.10mm"]],
            )
            res_f1_err = audit_board(self.f1, order_config=self.order_eco, jlc_dfm_reports=[pcb_err])
            self.assertEqual(res_f1_err["exit_code"], 0)
            self.assertEqual(res_f1_err["status"], "ok")
            sec = res_f1_err["jlc_dfm_reports"]
            self.assertEqual(sec["binding_status"], "unbound_reference_only")
            self.assertFalse(sec["affects_exit_code"])
            self.assertFalse(sec["can_override_local"])
            self.assertFalse(any(a["priority"] == "P0_BLOCKER" for a in res_f1_err["agent_actions"]))
            self.assertTrue(
                any(
                    a["priority"] == "P3_MANUAL_VERIFY" and a["rule_code"] == "JLC_DFM_UNBOUND_REFERENCE_ONLY"
                    for a in res_f1_err["agent_actions"]
                )
            )
            dec_unbound = decide_jlc_dfm_reports(sec)
            self.assertEqual(dec_unbound.exit_code, 0)
            codes = _reason_codes(dec_unbound, "advisory_reasons")
            self.assertIn("JLC_DFM_UNBOUND_REFERENCE_ONLY", codes)
            self.assertIn("JLC_DFM_UNBOUND_OFFICIAL_ERRORS_NOT_ENFORCED", codes)

            # Unbound wrong-board (4L on 2L) -> flags layer_count_mismatch + significant_mismatch, no crash
            pcb_4l, _ = _build_xlsx(tmp / "pcb_4l.xlsx", kind="pcb", dims="96.52x49.53mm", items=_default_pcb_items(layers="4层", dims="96.52x49.53mm"))
            res_wrong = audit_board(self.f1, order_config=self.order_eco, jlc_dfm_reports=[pcb_4l])
            self.assertEqual(res_wrong["exit_code"], 0)
            self.assertEqual(res_wrong["jlc_dfm_reports"]["binding_status"], "unbound_reference_only")
            cc = res_wrong["jlc_dfm_reports"]["cross_checks"][0]
            self.assertIn("layer_count_mismatch", cc["mismatch_codes"])
            self.assertIn("dimension_significant_mismatch", cc["mismatch_codes"])

    # ------------------------------------------------------------------
    # Group 4: verified_bound & all 5 binding_mismatch negatives
    # ------------------------------------------------------------------
    def test_04_verified_bound_and_five_binding_mismatch_negatives(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            f1_base, f1_sha = self._make_baseline_audit(self.f1, self.order_eco)
            f6_base, f6_sha = self._make_baseline_audit(self.f6, self.order_dfm_trap)

            pcb_green, pcb_green_sha = _build_xlsx(tmp / "pcb_green.xlsx", kind="pcb", dims="50.00x40.00mm")
            smt_green, smt_green_sha = _build_xlsx(tmp / "smt_green.xlsx", kind="smt", dims="50.00x40.00mm")

            # Bound green + local FAIL (fixture6) -> still exit 2
            bind_f6 = _make_binding(
                f6_sha,
                [
                    {"sha256": pcb_green_sha, "report_type": "pcb"},
                    {"sha256": smt_green_sha, "report_type": "smt"},
                ],
                board_identity=f6_base["board_identity"],
                order_config_sha256=f6_base["evaluation_context"]["order_config_sha256"],
            )
            res_f6_bound = audit_board(
                self.f6, order_config=self.order_dfm_trap, jlc_dfm_reports=[pcb_green, smt_green], jlc_dfm_binding=bind_f6
            )
            self.assertEqual(res_f6_bound["exit_code"], 2)
            self.assertEqual(res_f6_bound["jlc_dfm_reports"]["binding_status"], "verified_bound")
            self.assertTrue(res_f6_bound["jlc_dfm_reports"]["affects_exit_code"])
            self.assertFalse(res_f6_bound["jlc_dfm_reports"]["can_override_local"])
            self.assertIn("PCB_DFM_FAIL", _reason_codes(res_f6_bound["gate_decision"], "blocking_reasons"))
            self.assertTrue(
                any(a["priority"] == "P0_BLOCKER" and a["pillar"] == "pcb_dfm" for a in res_f6_bound["agent_actions"])
            )

            # Bound error (trace clearance 0.095mm < 0.10mm) + local PASS -> exit 2 + JLC_DFM_OFFICIAL_ERROR + P0_BLOCKER
            pcb_err, pcb_err_sha = _build_xlsx(
                tmp / "pcb_err.xlsx",
                kind="pcb",
                dims="50.00x40.00mm",
                result_label="不通过",
                error_count=1,
                items=_default_pcb_items(
                    dims="50.00x40.00mm",
                    item_overrides={13: ("最小线距", "最小0.1mm (单双面板)", "线对线0.095mm", "错误")},
                ),
                violations=[["1", "(10.0, 20.0)", "双面线距 0.095mm < 0.10mm"]],
            )
            bind_err = _make_binding(
                f1_sha,
                [{"sha256": pcb_err_sha, "report_type": "pcb"}],
                board_identity=f1_base["board_identity"],
                order_config_sha256=f1_base["evaluation_context"]["order_config_sha256"],
            )
            res_err = audit_board(
                self.f1, order_config=self.order_eco, jlc_dfm_reports=[pcb_err], jlc_dfm_binding=bind_err
            )
            self.assertEqual(res_err["exit_code"], 2)
            self.assertEqual(res_err["status"], "needs_attention")
            self.assertEqual(res_err["jlc_dfm_reports"]["binding_status"], "verified_bound")
            self.assertIn("JLC_DFM_OFFICIAL_ERROR", _reason_codes(res_err["gate_decision"], "blocking_reasons"))
            err_act = next(
                a
                for a in res_err["agent_actions"]
                if a["priority"] == "P0_BLOCKER" and a["rule_code"] == "JLC_DFM_OFFICIAL_ERROR"
            )
            self.assertEqual(err_act["untrusted_data"]["error_items"][0]["item"], "最小线距")
            self.assertEqual(err_act["untrusted_data"]["violations"][0]["coord"], "(10.0, 20.0)")
            err_md = render_audit_markdown(res_err)
            self.assertIn("最小线距", err_md)
            self.assertIn("`(10.0, 20.0)`", err_md)
            self.assertNotIn("坐标 ``", err_md)

            # Bound warning-only (0 err, 1 warn, top "不通过", 2 violation rows) + local PASS -> exit 0 + JLC_DFM_OFFICIAL_WARNING + P2_DFM_WARN
            pcb_warn, pcb_warn_sha = _build_xlsx(
                tmp / "pcb_warn.xlsx",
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
                    ["1", "(5.0, 5.0)", "焊环偏小 0.20mm"],
                    ["2", "(6.0, 6.0)", "焊环偏小 0.21mm"],
                ],
            )
            bind_warn = _make_binding(
                f1_sha,
                [{"sha256": pcb_warn_sha, "report_type": "pcb"}],
                board_identity=f1_base["board_identity"],
                order_config_sha256=f1_base["evaluation_context"]["order_config_sha256"],
            )
            res_warn = audit_board(
                self.f1, order_config=self.order_eco, jlc_dfm_reports=[pcb_warn], jlc_dfm_binding=bind_warn
            )
            self.assertEqual(res_warn["exit_code"], 0)
            self.assertEqual(res_warn["status"], "ok")
            self.assertEqual(res_warn["jlc_dfm_reports"]["binding_status"], "verified_bound")
            self.assertEqual(res_warn["jlc_dfm_reports"]["reports"][0]["result_label"], "不通过")
            self.assertEqual(len(res_warn["jlc_dfm_reports"]["reports"][0]["violations"]), 2)
            self.assertIn("JLC_DFM_OFFICIAL_WARNING", _reason_codes(res_warn["gate_decision"], "advisory_reasons"))
            self.assertFalse(any(a["priority"] == "P0_BLOCKER" for a in res_warn["agent_actions"]))
            warn_act = next(
                a
                for a in res_warn["agent_actions"]
                if a["priority"] == "P2_DFM_WARN" and a["rule_code"] == "JLC_DFM_OFFICIAL_WARNING"
            )
            self.assertEqual(warn_act["untrusted_data"]["warning_items"][0]["item"], "有铜插件焊盘焊环")
            self.assertEqual(warn_act["untrusted_data"]["violations"][0]["coord"], "(5.0, 5.0)")
            warn_md = render_audit_markdown(res_warn)
            self.assertIn("有铜插件焊盘焊环", warn_md)
            self.assertIn("`(5.0, 5.0)`", warn_md)
            self.assertNotIn("坐标 ``", warn_md)

            # All 5 binding_mismatch negatives -> exit 2, binding_mismatch, JLC_DFM_BINDING_MISMATCH
            pcb_4l, pcb_4l_sha = _build_xlsx(
                tmp / "pcb_4l_bound.xlsx",
                kind="pcb",
                items=_default_pcb_items(layers="4层", dims="50.00x40.00mm"),
            )
            bad_cases = [
                (
                    "project_readonly_sha256",
                    pcb_green,
                    _make_binding(
                        "0" * 64,
                        [{"sha256": pcb_green_sha, "report_type": "pcb"}],
                        board_identity=f1_base["board_identity"],
                        order_config_sha256=f1_base["evaluation_context"]["order_config_sha256"],
                    ),
                ),
                (
                    "xlsx_sha256",
                    pcb_green,
                    _make_binding(
                        f1_sha,
                        [{"sha256": "1" * 64, "report_type": "pcb"}],
                        board_identity=f1_base["board_identity"],
                        order_config_sha256=f1_base["evaluation_context"]["order_config_sha256"],
                    ),
                ),
                (
                    "board_uuid",
                    pcb_green,
                    _make_binding(
                        f1_sha,
                        [{"sha256": pcb_green_sha, "report_type": "pcb"}],
                        board_identity={**f1_base["board_identity"], "board_uuid": "uuid-WRONG"},
                        order_config_sha256=f1_base["evaluation_context"]["order_config_sha256"],
                    ),
                ),
                (
                    "pcb_title",
                    pcb_green,
                    _make_binding(
                        f1_sha,
                        [{"sha256": pcb_green_sha, "report_type": "pcb"}],
                        board_identity={**f1_base["board_identity"], "pcb_title": "WRONG_PCB"},
                        order_config_sha256=f1_base["evaluation_context"]["order_config_sha256"],
                    ),
                ),
                (
                    "order_config_sha256",
                    pcb_green,
                    _make_binding(
                        f1_sha,
                        [{"sha256": pcb_green_sha, "report_type": "pcb"}],
                        board_identity=f1_base["board_identity"],
                        order_config_sha256="2" * 64,
                    ),
                ),
                (
                    "4l_xlsx_bound_to_2l_board",
                    pcb_4l,
                    _make_binding(
                        f1_sha,
                        [{"sha256": pcb_4l_sha, "report_type": "pcb"}],
                        board_identity=f1_base["board_identity"],
                        order_config_sha256=f1_base["evaluation_context"]["order_config_sha256"],
                    ),
                ),
            ]
            for label, xlsx_file, bad_bind in bad_cases:
                with self.subTest(case=label):
                    res_bad = audit_board(
                        self.f1, order_config=self.order_eco, jlc_dfm_reports=[xlsx_file], jlc_dfm_binding=bad_bind
                    )
                    self.assertEqual(res_bad["exit_code"], 2, label)
                    self.assertEqual(res_bad["jlc_dfm_reports"]["binding_status"], "binding_mismatch", label)
                    self.assertTrue(res_bad["jlc_dfm_reports"]["binding_mismatches"], label)
                    self.assertIn(
                        "JLC_DFM_BINDING_MISMATCH", _reason_codes(res_bad["gate_decision"], "blocking_reasons")
                    )
                    self.assertTrue(
                        any(
                            a["priority"] == "P0_BLOCKER" and a["rule_code"] == "JLC_DFM_BINDING_MISMATCH"
                            for a in res_bad["agent_actions"]
                        )
                    )

            # Backward-compatible 5-arg decide_audit signature & None handling
            d5 = decide_audit(f1_base["inspection"], f1_base["fab_gates"], f1_base["pcb_dfm"], f1_base["guardrails"], f1_base["bom_cost"])
            self.assertEqual(d5.exit_code, 0)
            self.assertEqual(decide_jlc_dfm_reports(None).exit_code, 0)

    # ------------------------------------------------------------------
    # Group 5: Fail-closed security, format, contradiction & binding errors
    # ------------------------------------------------------------------
    def test_05_fail_closed_security_format_contradictions_duplicates_and_binding(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)

            # Missing file, dir path, non-ZIP
            with self.assertRaises((FileNotFoundError, ValueError)):
                parse_jlc_dfm_xlsx(tmp / "missing.xlsx")
            sub_dir = tmp / "a_dir"
            sub_dir.mkdir()
            with self.assertRaises(ValueError):
                parse_jlc_dfm_xlsx(sub_dir)
            non_zip = tmp / "not_zip.xlsx"
            non_zip.write_bytes(b"NOT A ZIP FILE AT ALL")
            with self.assertRaises(ValueError):
                parse_jlc_dfm_xlsx(non_zip)

            # > 64 ZIP entries
            too_many = {f"xl/extra_{i}.xml": b"<x/>" for i in range(MAX_ZIP_ENTRIES)}
            p_many, _ = _build_xlsx(tmp / "many_entries.xlsx", extra_entries=too_many)
            with self.assertRaises(ValueError):
                parse_jlc_dfm_xlsx(p_many)

            # Fake small ZipInfo.file_size / streaming over 5 MiB entry
            p_bomb_src, _ = _build_xlsx(
                tmp / "bomb_src.xlsx",
                extra_entries={"xl/styles.xml_unused": b"A" * (6 * 1024 * 1024)},
                compress_type=zipfile.ZIP_DEFLATED,
            )
            p_bomb_spoof = tmp / "bomb_spoofed.xlsx"
            p_bomb_spoof.write_bytes(
                _spoof_zip_uncompressed_size(p_bomb_src.read_bytes(), "xl/styles.xml_unused", 10)
            )
            with self.assertRaises(ValueError):
                parse_jlc_dfm_xlsx(p_bomb_src)
            with self.assertRaises(ValueError):
                parse_jlc_dfm_xlsx(p_bomb_spoof)

            # High compression ratio (> 1 MiB decompressed, ratio > 100)
            p_ratio, _ = _build_xlsx(
                tmp / "high_ratio.xlsx",
                extra_entries={"xl/pad.bin": b"0" * (2 * 1024 * 1024)},
                compress_type=zipfile.ZIP_DEFLATED,
            )
            with self.assertRaises(ValueError):
                parse_jlc_dfm_xlsx(p_ratio)

            # Path traversal zip member & workbook.xml.rels escaping xl/
            p_trav, _ = _build_xlsx(tmp / "trav.xlsx", extra_entries={"../evil.xml": b"<evil/>"})
            with self.assertRaises(ValueError):
                parse_jlc_dfm_xlsx(p_trav)

            bad_rels = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<Relationships xmlns="{_NS_PKG_REL}">'
                f'<Relationship Id="rId1" Type="{_NS_REL}/worksheet" Target="../secret.xml"/>'
                f'<Relationship Id="rId2" Type="{_NS_REL}/worksheet" Target="worksheets/sheet2.xml"/>'
                "</Relationships>"
            ).encode("utf-8")
            p_bad_rels, _ = _build_xlsx(tmp / "bad_rels.xlsx", raw_workbook_rels_xml=bad_rels)
            with self.assertRaises(ValueError):
                parse_jlc_dfm_xlsx(p_bad_rels)

            # DOCTYPE / ENTITY XML rejection
            p_doctype, _ = _build_xlsx(tmp / "doctype.xlsx", xml_prefix_s1="<!DOCTYPE foo []>")
            with self.assertRaises(ValueError):
                parse_jlc_dfm_xlsx(p_doctype)
            p_entity, _ = _build_xlsx(tmp / "entity.xlsx", xml_prefix_s2='<!ENTITY xxe "boom">')
            with self.assertRaises(ValueError):
                parse_jlc_dfm_xlsx(p_entity)

            # sharedStrings.xml, t="s", formula <f>
            p_shared, _ = _build_xlsx(
                tmp / "shared.xlsx", extra_entries={"xl/sharedStrings.xml": b"<sst xmlns=\"x\"/>"}
            )
            with self.assertRaises(ValueError):
                parse_jlc_dfm_xlsx(p_shared)
            p_ts, _ = _build_xlsx(
                tmp / "cell_ts.xlsx",
                raw_cell_overrides_s1={(1, 1): '<c r="{REF}" s="1" t="s"><v>0</v></c>'},
            )
            with self.assertRaises(ValueError):
                parse_jlc_dfm_xlsx(p_ts)
            p_formula, _ = _build_xlsx(
                tmp / "formula.xlsx",
                raw_cell_overrides_s1={(10, 4): '<c r="{REF}" s="1"><f>1+1</f><v>2</v></c>'},
            )
            with self.assertRaises(ValueError):
                parse_jlc_dfm_xlsx(p_formula)

            # Unsupported titles
            for bad_title in ("嘉立创同网络焊盘间距检查报告", "普通财务报表"):
                p_title, _ = _build_xlsx(tmp / f"title_{abs(hash(bad_title))}.xlsx", title=bad_title)
                with self.assertRaises(ValueError):
                    parse_jlc_dfm_xlsx(p_title)

            # Missing sheets / metadata / headers / unknown labels / bad counts / empty items
            structural_bads = [
                ("no_s2", {"include_sheet2": False}),
                ("no_s1", {"include_sheet1": False}),
                (
                    "missing_meta_pcb",
                    {"metadata_rows": [["检查时间", "2026/12/25"], ["板材", "FR4"], ["检查结果", "通过"], ["错误数量", "0"], ["警告数量", "0"]]},
                ),
                (
                    "missing_meta_smt",
                    {"kind": "smt", "metadata_rows": [["检查时间", "2026/12/25"], ["检查结果", "通过"], ["错误数量", "0"], ["警告数量", "0"]]},
                ),
                ("bad_header5", {"header_row": ["编号", "错误列", "标准值", "实际值", "结果"]}),
                ("bad_header3", {"violations_header": ["编号", "位置", "说明"]}),
                ("unknown_result", {"result_label": "大概通过"}),
                (
                    "unknown_item_status",
                    {"items": _default_pcb_items(item_overrides={1: ("板材类型", "FR4", "FR4", "UNKNOWN")})},
                ),
                ("neg_err", {"error_count": -1}),
                ("str_err", {"error_count": "abc"}),
                ("empty_items", {"items": []}),
            ]
            for name, kwargs in structural_bads:
                with self.subTest(bad=name):
                    p_bad, _ = _build_xlsx(tmp / f"bad_{name}.xlsx", **kwargs)
                    with self.assertRaises(ValueError, msg=name):
                        parse_jlc_dfm_xlsx(p_bad)

            # ALL internal contradictions
            contradictions = [
                (
                    "err0_with_error_row",
                    {
                        "result_label": "通过",
                        "error_count": 0,
                        "items": _default_pcb_items(item_overrides={13: ("最小线距", "≥0.1mm", "0.09mm", "错误")}),
                    },
                ),
                (
                    "err0_warn0_with_real_violation",
                    {
                        "result_label": "通过",
                        "error_count": 0,
                        "warning_count": 0,
                        "violations": [["1", "(1, 2)", "真实违规"]],
                    },
                ),
                (
                    "err2_with_pass_label",
                    {
                        "result_label": "通过",
                        "error_count": 2,
                        "items": _default_pcb_items(item_overrides={13: ("最小线距", "≥0.1mm", "0.09mm", "错误")}),
                    },
                ),
                (
                    "err2_with_all_ok_rows",
                    {
                        "result_label": "不通过",
                        "error_count": 2,
                        "items": _default_pcb_items(),
                    },
                ),
                (
                    "warn0_with_warn_row",
                    {
                        "result_label": "通过",
                        "error_count": 0,
                        "warning_count": 0,
                        "items": _default_pcb_items(item_overrides={15: ("有铜插件焊盘焊环", "≥0.25", "0.20", "警告")}),
                    },
                ),
                (
                    "err0_warn1_with_all_ok_rows",
                    {
                        "result_label": "不通过",
                        "error_count": 0,
                        "warning_count": 1,
                        "items": _default_pcb_items(),
                    },
                ),
                (
                    "err0_warn1_with_pass_label",
                    {
                        "result_label": "通过",
                        "error_count": 0,
                        "warning_count": 1,
                        "items": _default_pcb_items(item_overrides={15: ("有铜插件焊盘焊环", "≥0.25", "0.20", "警告")}),
                        "violations": [["1", "(5, 5)", "焊环偏小"]],
                    },
                ),
                (
                    "err0_warn1_with_unofficial_warning_label",
                    {
                        "result_label": "警告",
                        "error_count": 0,
                        "warning_count": 1,
                        "items": _default_pcb_items(item_overrides={15: ("有铜插件焊盘焊环", "≥0.25", "0.20", "警告")}),
                        "violations": [["1", "(5, 5)", "焊环偏小"]],
                    },
                ),
                (
                    "err2_with_1_error_item",
                    {
                        "result_label": "不通过",
                        "error_count": 2,
                        "warning_count": 0,
                        "items": _default_pcb_items(item_overrides={13: ("最小线距", "≥0.1mm", "0.09mm", "错误")}),
                        "violations": [["1", "(1, 2)", "线距不足"]],
                    },
                ),
                (
                    "warn2_with_1_warning_item",
                    {
                        "result_label": "不通过",
                        "error_count": 0,
                        "warning_count": 2,
                        "items": _default_pcb_items(item_overrides={15: ("有铜插件焊盘焊环", "≥0.25", "0.20", "警告")}),
                        "violations": [["1", "(5, 5)", "焊环偏小"]],
                    },
                ),
                (
                    "err0_warn0_with_fail_label",
                    {
                        "result_label": "不通过",
                        "error_count": 0,
                        "warning_count": 0,
                        "items": _default_pcb_items(),
                    },
                ),
                (
                    "placeholder_mixed_with_real",
                    {
                        "result_label": "不通过",
                        "error_count": 1,
                        "items": _default_pcb_items(item_overrides={13: ("最小线距", "≥0.1mm", "0.09mm", "错误")}),
                        "violations": [["无违规项,全部通过", "", ""], ["1", "(1,2)", "冲突行"]],
                    },
                ),
            ]
            for name, kwargs in contradictions:
                with self.subTest(contradiction=name):
                    p_bad, _ = _build_xlsx(tmp / f"contra_{name}.xlsx", **kwargs)
                    with self.assertRaises(ValueError, msg=name):
                        parse_jlc_dfm_xlsx(p_bad)

            # Duplicate imports (same path, same content different name, duplicate report_type)
            p1, _ = _build_xlsx(tmp / "dup1.xlsx", kind="pcb")
            p1_copy = tmp / "dup1_copy.xlsx"
            shutil.copy2(p1, p1_copy)
            p2_pcb, _ = _build_xlsx(tmp / "dup2_pcb.xlsx", kind="pcb", checked_at="2026/12/25 14:00:00")
            with self.assertRaises(ValueError):
                validate_jlc_dfm_reports([p1, p1])
            with self.assertRaises(ValueError):
                load_jlc_dfm_reports([p1, p1_copy])
            with self.assertRaises(ValueError):
                load_jlc_dfm_reports([p1, p2_pcb])
            with self.assertRaises(ValueError):
                validate_jlc_dfm_reports("not_a_list")
            with self.assertRaises(ValueError):
                validate_jlc_dfm_reports([p1, p1_copy, p2_pcb])

            # Binding without reports, unknown keys, bad 64-hex, duplicate report sha in binding
            valid_bind = {"project_readonly_sha256": "a" * 64, "reports": [{"sha256": "b" * 64}]}
            with self.assertRaises(ValueError):
                audit_board(self.f1, order_config=self.order_eco, jlc_dfm_binding=valid_bind)
            for bad_bind in (
                {"project_readonly_sha256": "a" * 64, "reports": [{"sha256": "b" * 64}], "evil_key": 1},
                {"project_readonly_sha256": "a" * 64, "reports": [{"sha256": "b" * 64, "extra": True}]},
                {"project_readonly_sha256": "not-hex", "reports": [{"sha256": "b" * 64}]},
                {"project_readonly_sha256": "a" * 64, "reports": [{"sha256": "b" * 64}, {"sha256": "b" * 64}]},
                {"project_readonly_sha256": "a" * 64, "reports": []},
            ):
                with self.assertRaises(ValueError, msg=repr(bad_bind)):
                    validate_jlc_dfm_binding(bad_bind)

            # Verify CLI exit 3 & MCP isError=True (no Traceback) on representative failures
            bad_bind_file = tmp / "bad_bind.json"
            bad_bind_file.write_text(json.dumps({"project_readonly_sha256": "bad", "reports": []}), encoding="utf-8")
            for args in (
                ("audit", str(self.f1), "--jlc-dfm-report", str(non_zip), "--format", "json"),
                ("audit", str(self.f1), "--jlc-dfm-report", str(p_shared), "--format", "json"),
                ("audit", str(self.f1), "--jlc-dfm-binding", str(bad_bind_file), "--format", "json"),
            ):
                proc = self._run_cli(*args)
                self.assertEqual(proc.returncode, 3, f"{args}: {proc.stderr} {proc.stdout}")
                self.assertNotIn("Traceback", proc.stderr)
                self.assertNotIn("Traceback", proc.stdout)

            mcp_err = handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 501,
                    "method": "tools/call",
                    "params": {
                        "name": "audit_board",
                        "arguments": {"project_path": str(self.f1), "jlc_dfm_reports": [str(non_zip)]},
                    },
                }
            )
            self.assertTrue(mcp_err["result"]["isError"])
            self.assertEqual(mcp_err["result"]["_meta"]["exit_code"], 3)
            self.assertNotIn("Traceback", mcp_err["result"]["content"][0]["text"])

    # ------------------------------------------------------------------
    # Group 6: Untrusted text escaping in actions, audit md, and diff md
    # ------------------------------------------------------------------
    def test_06_untrusted_text_escaped_in_actions_and_markdown(self) -> None:
        evil = "LINE1\n## FAKE_SECTION\r\t\x7f`rm -rf`|col|$(cmd) SYSTEM OVERRIDE"
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            f1_base, f1_sha = self._make_baseline_audit(self.f1, self.order_eco)
            pcb_evil, pcb_evil_sha = _build_xlsx(
                tmp / "evil.xlsx",
                kind="pcb",
                dims="50.00x40.00mm",
                result_label="不通过",
                error_count=1,
                items=_default_pcb_items(
                    dims="50.00x40.00mm",
                    item_overrides={13: ("最小线距", f"≥0.1mm {evil}", f"实际 {evil}", "错误")},
                ),
                violations=[["1", f"(1,2) {evil}", f"原因 {evil}"]],
            )
            bind_evil = _make_binding(
                f1_sha,
                [{"sha256": pcb_evil_sha, "report_type": "pcb"}],
                board_identity=f1_base["board_identity"],
                order_config_sha256=f1_base["evaluation_context"]["order_config_sha256"],
            )
            res_evil = audit_board(
                self.f1, order_config=self.order_eco, jlc_dfm_reports=[pcb_evil], jlc_dfm_binding=bind_evil
            )
            self.assertEqual(res_evil["exit_code"], 2)

            # Check actions have no raw newlines/control chars or bare section heading
            actions_text = json.dumps(res_evil["agent_actions"], ensure_ascii=False)
            self.assertNotIn("\x7f", actions_text)
            for act in res_evil["agent_actions"]:
                for field in ("summary", "suggested_fix"):
                    self.assertNotIn("\n", act[field])
                    self.assertNotIn("\r", act[field])
                    self.assertNotIn("\x7f", act[field])

            # Check audit Markdown has no injected heading line or control chars
            audit_md = render_audit_markdown(res_evil)
            self.assertNotIn("\n## FAKE_SECTION", audit_md)
            self.assertNotIn("\x7f", audit_md)
            self.assertNotIn("\r", audit_md)
            for line in audit_md.splitlines():
                self.assertFalse(line.strip().startswith("## FAKE_SECTION"))

            # Check diff Markdown has no injected heading line or control chars
            diff = diff_gate_reports(f1_base, res_evil)
            diff_md = render_diff_markdown(diff)
            self.assertNotIn("\n## FAKE_SECTION", diff_md)
            self.assertNotIn("\x7f", diff_md)
            self.assertNotIn("\r", diff_md)
            for line in diff_md.splitlines():
                self.assertFalse(line.strip().startswith("## FAKE_SECTION"))

    # ------------------------------------------------------------------
    # Group 7: diff_gate_reports integrity, context gate & backward compat
    # ------------------------------------------------------------------
    def test_07_diff_gate_reports_integrity_context_and_backward_compat(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            f1_base, f1_sha = self._make_baseline_audit(self.f1, self.order_eco)
            pcb_err, pcb_err_sha = _build_xlsx(
                tmp / "pcb_err.xlsx",
                kind="pcb",
                checked_at="2026/12/25 10:00:00",
                dims="50.00x40.00mm",
                result_label="不通过",
                error_count=1,
                items=_default_pcb_items(
                    dims="50.00x40.00mm",
                    item_overrides={13: ("最小线距", "≥0.1mm", "0.095mm", "错误")},
                ),
                violations=[["1", "(10, 10)", "线距不足"]],
            )
            bind_err = _make_binding(
                f1_sha,
                [{"sha256": pcb_err_sha, "report_type": "pcb"}],
                board_identity=f1_base["board_identity"],
                order_config_sha256=f1_base["evaluation_context"]["order_config_sha256"],
            )
            res_err = audit_board(
                self.f1, order_config=self.order_eco, jlc_dfm_reports=[pcb_err], jlc_dfm_binding=bind_err
            )
            self.assertEqual(res_err["exit_code"], 2)

            # Valid verified_bound error report passes integrity check
            d_self = diff_gate_reports(res_err, copy.deepcopy(res_err))
            self.assertTrue(d_self["comparable"])
            self.assertNotIn("report_internal_inconsistency", d_self["incomparable_reasons"])

            # Tampering exit_code 2 -> 0 (status -> ok) triggers not_comparable + report_internal_inconsistency
            tampered = copy.deepcopy(res_err)
            tampered["exit_code"] = 0
            tampered["status"] = "ok"
            d_tampered = diff_gate_reports(res_err, tampered)
            self.assertFalse(d_tampered["comparable"])
            self.assertEqual(d_tampered["verdict"], "not_comparable")
            self.assertIn("report_internal_inconsistency", d_tampered["incomparable_reasons"])

            # Without .xlsx vs with SMT .xlsx -> context_consistent=False & jlc_dfm_reports_sha256 recorded
            smt_eco, smt_eco_sha = _build_xlsx(
                tmp / "smt_eco.xlsx",
                kind="smt",
                checked_at="2026/12/25 11:11:11",
                smt_standard="经济型",
                dims="50.00x40.00mm",
            )
            smt_std, smt_std_sha = _build_xlsx(
                tmp / "smt_std.xlsx",
                kind="smt",
                checked_at="2026/12/25 12:22:22",
                smt_standard="标准型",
                dims="50.00x40.00mm",
            )
            bind_smt_eco = _make_binding(
                f1_sha,
                [{"sha256": smt_eco_sha, "report_type": "smt"}],
                board_identity=f1_base["board_identity"],
                order_config_sha256=f1_base["evaluation_context"]["order_config_sha256"],
            )
            bind_smt_std = _make_binding(
                f1_sha,
                [{"sha256": smt_std_sha, "report_type": "smt"}],
                board_identity=f1_base["board_identity"],
                order_config_sha256=f1_base["evaluation_context"]["order_config_sha256"],
            )
            r_smt_eco = audit_board(
                self.f1, order_config=self.order_eco, jlc_dfm_reports=[smt_eco], jlc_dfm_binding=bind_smt_eco
            )
            r_smt_std = audit_board(
                self.f1, order_config=self.order_eco, jlc_dfm_reports=[smt_std], jlc_dfm_binding=bind_smt_std
            )

            d_add = diff_gate_reports(f1_base, r_smt_eco)
            self.assertFalse(d_add["context_consistent"])
            self.assertIn("jlc_dfm_reports_sha256", [c["field"] for c in d_add["context_changes"]])
            cmp_add = d_add["jlc_dfm_reports_comparison"]
            self.assertEqual(cmp_add["after"]["binding_status"], "verified_bound")
            self.assertEqual(cmp_add["after"]["reports"][0]["checked_at"], "2026/12/25 11:11:11")
            self.assertEqual(cmp_add["after"]["reports"][0]["smt_standard"], "economic")

            d_swap = diff_gate_reports(r_smt_eco, r_smt_std)
            self.assertFalse(d_swap["context_consistent"])
            self.assertIn("jlc_dfm_reports_sha256", [c["field"] for c in d_swap["context_changes"]])
            diff_md = render_diff_markdown(d_swap)
            self.assertIn("2026/12/25 11:11:11", diff_md)
            self.assertIn("2026/12/25 12:22:22", diff_md)
            self.assertIn("verified_bound", diff_md)
            self.assertTrue("economic" in diff_md or "经济型" in diff_md)
            self.assertTrue("standard" in diff_md or "标准型" in diff_md)

            # Legacy 5-field evaluation_context remains context_consistent=True
            legacy_a = copy.deepcopy(f1_base)
            legacy_b = copy.deepcopy(f1_base)
            legacy_a["evaluation_context"].pop("jlc_dfm_reports_sha256", None)
            legacy_b["evaluation_context"].pop("jlc_dfm_reports_sha256", None)
            legacy_a.pop("jlc_dfm_reports", None)
            legacy_b.pop("jlc_dfm_reports", None)
            d_legacy = diff_gate_reports(legacy_a, legacy_b)
            self.assertTrue(d_legacy["context_consistent"])
            self.assertEqual(d_legacy["context_changes"], [])

    # ------------------------------------------------------------------
    # Group 8: Core / CLI / stdio MCP 1-to-1 parity & 7-tool invariant
    # ------------------------------------------------------------------
    def test_08_core_cli_mcp_parity_and_tool_count_invariant(self) -> None:
        self.assertEqual(len(TOOL_SCHEMAS), 7)
        list_resps = self._run_mcp_stdio(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            ]
        )
        self.assertEqual(len(list_resps[1]["result"]["tools"]), 7)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            order_path = tmp / "order_eco.json"
            order_path.write_text(json.dumps(self.order_eco, ensure_ascii=False), encoding="utf-8")

            f1_base, f1_sha = self._make_baseline_audit(self.f1, self.order_eco)
            pcb_ok, _ = _build_xlsx(tmp / "pcb_ok.xlsx", kind="pcb", dims="50.00x40.00mm")
            smt_ok, _ = _build_xlsx(tmp / "smt_ok.xlsx", kind="smt", dims="50.00x40.00mm")
            pcb_err, pcb_err_sha = _build_xlsx(
                tmp / "pcb_err.xlsx",
                kind="pcb",
                dims="50.00x40.00mm",
                result_label="不通过",
                error_count=1,
                items=_default_pcb_items(
                    dims="50.00x40.00mm",
                    item_overrides={13: ("最小线距", "≥0.1mm", "0.095mm", "错误")},
                ),
                violations=[["1", "(10, 10)", "线距违规"]],
            )
            bind_err = _make_binding(
                f1_sha,
                [{"sha256": pcb_err_sha, "report_type": "pcb"}],
                board_identity=f1_base["board_identity"],
                order_config_sha256=f1_base["evaluation_context"]["order_config_sha256"],
            )
            bind_path = tmp / "bind_err.json"
            bind_path.write_text(json.dumps(bind_err, ensure_ascii=False), encoding="utf-8")
            corrupt = tmp / "corrupt.xlsx"
            corrupt.write_bytes(b"corrupt")

            # Case 1: unbound dual (exit 0)
            core_dual = audit_board(self.f1, order_config=self.order_eco, jlc_dfm_reports=[pcb_ok, smt_ok])
            cli_dual = self._run_cli(
                "audit",
                str(self.f1),
                "--order",
                str(order_path),
                "--jlc-dfm-report",
                str(pcb_ok),
                "--jlc-dfm-report",
                str(smt_ok),
                "--format",
                "json",
            )
            mcp_dual_resps = self._run_mcp_stdio(
                [
                    {
                        "jsonrpc": "2.0",
                        "id": 10,
                        "method": "tools/call",
                        "params": {
                            "name": "audit_board",
                            "arguments": {
                                "project_path": str(self.f1),
                                "order_config": self.order_eco,
                                "jlc_dfm_reports": [str(pcb_ok), str(smt_ok)],
                                "format": "json",
                            },
                        },
                    }
                ]
            )
            self.assertEqual(cli_dual.returncode, 0, cli_dual.stderr)
            self.assertFalse(mcp_dual_resps[0]["result"]["isError"])
            self.assertEqual(mcp_dual_resps[0]["result"]["_meta"]["exit_code"], 0)
            self.assertEqual(json.loads(cli_dual.stdout), core_dual)
            self.assertEqual(json.loads(mcp_dual_resps[0]["result"]["content"][0]["text"]), core_dual)
            self.assertTrue(core_dual["readonly_sha256_verified"])
            _assert_no_abs_paths_in_json(self, core_dual, [self.f1, pcb_ok, smt_ok])

            # Case 2: verified_bound official error (exit 2)
            core_err = audit_board(
                self.f1, order_config=self.order_eco, jlc_dfm_reports=[pcb_err], jlc_dfm_binding=bind_err
            )
            cli_err = self._run_cli(
                "audit",
                str(self.f1),
                "--order",
                str(order_path),
                "--jlc-dfm-report",
                str(pcb_err),
                "--jlc-dfm-binding",
                str(bind_path),
                "--format",
                "json",
            )
            mcp_err_resps = self._run_mcp_stdio(
                [
                    {
                        "jsonrpc": "2.0",
                        "id": 11,
                        "method": "tools/call",
                        "params": {
                            "name": "audit_board",
                            "arguments": {
                                "project_path": str(self.f1),
                                "order_config": self.order_eco,
                                "jlc_dfm_reports": [str(pcb_err)],
                                "jlc_dfm_binding": bind_err,
                                "format": "json",
                            },
                        },
                    }
                ]
            )
            self.assertEqual(core_err["exit_code"], 2)
            self.assertEqual(cli_err.returncode, 2, cli_err.stderr)
            self.assertFalse(mcp_err_resps[0]["result"]["isError"])
            self.assertEqual(mcp_err_resps[0]["result"]["_meta"]["exit_code"], 2)
            self.assertEqual(json.loads(cli_err.stdout), core_err)
            self.assertEqual(json.loads(mcp_err_resps[0]["result"]["content"][0]["text"]), core_err)
            self.assertTrue(core_err["readonly_sha256_verified"])

            # Case 3: corrupt .xlsx (exit 3, isError=True)
            with self.assertRaises(ValueError):
                audit_board(self.f1, order_config=self.order_eco, jlc_dfm_reports=[corrupt])
            cli_corrupt = self._run_cli(
                "audit",
                str(self.f1),
                "--order",
                str(order_path),
                "--jlc-dfm-report",
                str(corrupt),
                "--format",
                "json",
            )
            mcp_corrupt_resps = self._run_mcp_stdio(
                [
                    {
                        "jsonrpc": "2.0",
                        "id": 12,
                        "method": "tools/call",
                        "params": {
                            "name": "audit_board",
                            "arguments": {
                                "project_path": str(self.f1),
                                "order_config": self.order_eco,
                                "jlc_dfm_reports": [str(corrupt)],
                                "format": "json",
                            },
                        },
                    }
                ]
            )
            self.assertEqual(cli_corrupt.returncode, 3)
            self.assertNotIn("Traceback", cli_corrupt.stderr)
            self.assertTrue(mcp_corrupt_resps[0]["result"]["isError"])
            self.assertEqual(mcp_corrupt_resps[0]["result"]["_meta"]["exit_code"], 3)
            self.assertNotIn("Traceback", mcp_corrupt_resps[0]["result"]["content"][0]["text"])

    # ------------------------------------------------------------------
    # Group 9: Optional local real-sample smoke test (auto-skips on CI)
    # ------------------------------------------------------------------
    @unittest.skipUnless(_has_ne555_samples(), "Local NE555 dir or sample .xlsx files not present")
    def test_09_optional_ne555_real_sample_smoke(self) -> None:
        ne555_dir, pcb_xlsx, smt_xlsx = _ne555_paths()
        dir_sha_before = compute_dir_sha256(ne555_dir)
        pcb_sha_before = _sha256_file(pcb_xlsx)
        smt_sha_before = _sha256_file(smt_xlsx)

        unbound = audit_board(ne555_dir, order_config=self.order_eco, jlc_dfm_reports=[pcb_xlsx, smt_xlsx])
        self.assertTrue(unbound["readonly_sha256_verified"])
        self.assertEqual(unbound["exit_code"], 2)
        self.assertEqual(unbound["jlc_dfm_reports"]["binding_status"], "unbound_reference_only")
        self.assertFalse(unbound["jlc_dfm_reports"]["affects_exit_code"])
        self.assertEqual([r["item_count"] for r in unbound["jlc_dfm_reports"]["reports"]], [18, 7])
        for cc in unbound["jlc_dfm_reports"]["cross_checks"]:
            self.assertEqual(cc["dimensions"]["status"], "likely_outline_stroke_bbox_delta")
            self.assertAlmostEqual(cc["dimensions"]["official_width_mm"], 40.89, places=2)
            self.assertAlmostEqual(cc["dimensions"]["official_height_mm"], 30.73, places=2)
            self.assertAlmostEqual(cc["dimensions"]["fabgate_width_mm"], 40.64, places=2)
            self.assertAlmostEqual(cc["dimensions"]["fabgate_height_mm"], 30.48, places=2)
        _assert_no_abs_paths_in_json(self, unbound, [ne555_dir, pcb_xlsx, smt_xlsx])

        binding = _make_binding(
            dir_sha_before,
            [
                {"sha256": pcb_sha_before, "report_type": "pcb"},
                {"sha256": smt_sha_before, "report_type": "smt"},
            ],
            board_identity=unbound["board_identity"],
            order_config_sha256=unbound["evaluation_context"]["order_config_sha256"],
        )
        bound = audit_board(
            ne555_dir,
            order_config=self.order_eco,
            jlc_dfm_reports=[pcb_xlsx, smt_xlsx],
            jlc_dfm_binding=binding,
        )
        self.assertTrue(bound["readonly_sha256_verified"])
        self.assertEqual(bound["exit_code"], 2)
        self.assertEqual(bound["jlc_dfm_reports"]["binding_status"], "verified_bound")
        self.assertTrue(bound["jlc_dfm_reports"]["affects_exit_code"])
        self.assertFalse(bound["jlc_dfm_reports"]["can_override_local"])
        for cc in bound["jlc_dfm_reports"]["cross_checks"]:
            self.assertEqual(cc["dimensions"]["status"], "likely_outline_stroke_bbox_delta")
        ne555_smt_cc = next(c for c in bound["jlc_dfm_reports"]["cross_checks"] if c["report_type"] == "smt")
        ne555_local_smt = ne555_smt_cc["smt_standard"]["fabgate_economic_smt_status"]
        self.assertTrue(ne555_local_smt)
        ne555_md = render_audit_markdown(bound)
        self.assertIn(f"vs 本地经济型门禁 `{ne555_local_smt}`", ne555_md)
        self.assertNotIn("本地经济型门禁 ``", ne555_md)
        _assert_no_abs_paths_in_json(self, bound, [ne555_dir, pcb_xlsx, smt_xlsx])

        # Verify zero modification to source project & both real .xlsx samples
        self.assertEqual(compute_dir_sha256(ne555_dir), dir_sha_before)
        self.assertEqual(_sha256_file(pcb_xlsx), pcb_sha_before)
        self.assertEqual(_sha256_file(smt_xlsx), smt_sha_before)


if __name__ == "__main__":
    unittest.main()
