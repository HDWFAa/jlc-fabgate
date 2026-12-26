"""Read-only, zero-dependency parser & cross-checker for official JLC ordering check `.xlsx` reports.

Verified baseline: JLC ordering check plugin v1.0.5 (LCEDA Pro 4.1.128) PCB (18 items)
and SMT (7 items) inlineStr OpenXML exports. Strictly fail-closed on malformed, oversized,
unsupported (e.g. sharedStrings.xml, formulas, same-net pad spacing), or contradictory reports.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Sequence

from .validation import (
    sanitize_untrusted_text,
    validate_jlc_dfm_binding,
    validate_jlc_dfm_reports,
)

MAX_XLSX_FILE_BYTES = 10 * 1024 * 1024
MAX_ZIP_ENTRIES = 64
MAX_ENTRY_UNCOMPRESSED_BYTES = 5 * 1024 * 1024
MAX_TOTAL_UNCOMPRESSED_BYTES = 20 * 1024 * 1024
_MAX_COMPRESSION_RATIO = 100
_RATIO_CHECK_MIN_BYTES = 1 * 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024

BOUNDARY_THRESHOLDS_MM: tuple[float, ...] = (10.0, 70.0, 100.0, 470.0, 570.0, 600.0, 670.0)
VALID_BINDING_STATUSES: frozenset[str] = frozenset(
    {"not_provided", "unbound_reference_only", "verified_bound", "binding_mismatch"}
)
FORMAT_SUPPORT_NOTE = (
    "格式支持边界：当前仅在嘉立创下单检查 v1.0.5（LCEDA Pro 4.1.128）原生导出的 "
    "PCB（18 项）/ SMT（7 项）inlineStr .xlsx 实采通过样本上验证；尚无实采失败表样本；"
    "不支持同网络焊盘间距检查报告及含 xl/sharedStrings.xml 的改存表格；"
    "本适配器仅作辅助交叉核验，不可替代嘉立创 EDA 原生 DRC 或人工签核。"
)

_REPORT_TITLES: dict[str, str] = {
    "嘉立创 PCB DFM 检查报告": "pcb",
    "嘉立创 SMT DFM 检查报告": "smt",
}
_RESULT_SHEET_NAME = "检查结果"
_VIOLATION_SHEET_NAME = "违规明细"

_REQUIRED_METADATA_KEYS: dict[str, tuple[str, ...]] = {
    "pcb": ("检查时间", "板材", "板厚", "检查结果", "错误数量", "警告数量"),
    "smt": ("检查时间", "使用标准", "检查结果", "错误数量", "警告数量"),
}
_ITEMS_HEADER = ("编号", "检测项目", "标准值", "实际值", "结果")
_VIOLATIONS_HEADER = ("编号", "坐标", "原因")
_PLACEHOLDER_TEXTS: frozenset[str] = frozenset(
    {"无违规项,全部通过", "无违规项，全部通过", "无违规项"}
)

_RESULT_META_MAP: dict[str, str] = {
    "通过": "pass",
    "不通过": "fail",
}
_ITEM_RESULT_MAP: dict[str, str] = {
    "OK": "ok",
    "警告": "warning",
    "错误": "error",
}
_SMT_STANDARD_MAP: dict[str, str] = {
    "经济型": "economic",
    "标准型": "standard",
}

_EXPECTED_ITEM_COUNTS: dict[str, int] = {"pcb": 18, "smt": 7}
CANONICAL_ITEM_NAMES: dict[str, dict[int, str]] = {
    "pcb": {
        1: "板材类型",
        2: "层数",
        3: "纵横尺寸",
        4: "板厚",
        5: "外层铜厚",
        6: "内层铜厚",
        7: "过孔类型",
        8: "钻孔直径",
        9: "过孔/焊盘外径",
        10: "有铜槽孔",
        11: "无铜槽孔",
        12: "最小线宽",
        13: "最小线距",
        14: "焊盘/过孔到线间距",
        15: "有铜插件焊盘焊环",
        16: "无铜插件焊盘焊环",
        17: "BGA焊盘",
        18: "丝印字符",
    },
    "smt": {
        1: "焊接面",
        2: "层数",
        3: "板厚",
        4: "纵横尺寸",
        5: "最小封装",
        6: "最小IC引脚间距",
        7: "BGA球径间距",
    },
}
_ITEM_NAME_WS_RE = re.compile(r"\s+")
_REQUIRED_ITEM_NAMES: dict[str, frozenset[str]] = {
    "pcb": frozenset({"板材类型", "层数", "纵横尺寸", "板厚"}),
    "smt": frozenset({"焊接面", "层数", "板厚", "纵横尺寸"}),
}
_NON_NEG_INT_RE = re.compile(r"^[0-9]+$")
_POS_INT_RE = re.compile(r"^[1-9][0-9]*$")
_CELL_REF_RE = re.compile(r"^([A-Za-z]+)([1-9][0-9]*)$")
_LAYERS_RE = re.compile(r"^\s*([1-9][0-9]*)\s*层\s*$")
_THICKNESS_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*mm\s*$", re.I)
_DIMENSIONS_RE = re.compile(
    r"^\s*([0-9]+(?:\.[0-9]+)?)\s*[xX×]\s*([0-9]+(?:\.[0-9]+)?)\s*mm\s*$",
    re.I,
)
_XML_DANGEROUS_BYTES_RE = re.compile(rb"<\s*!\s*(?:doctype|entity)", re.I)
_XML_DANGEROUS_TEXT_RE = re.compile(r"<\s*!\s*(?:doctype|entity)", re.I)
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_ALLOWED_WORKSHEET_REL_TYPES: frozenset[str] = frozenset(
    {
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet",
        "http://purl.oclc.org/ooxml/officeDocument/relationships/worksheet",
    }
)
_ALLOWED_STYLES_REL_TYPES: frozenset[str] = frozenset(
    {
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles",
        "http://purl.oclc.org/ooxml/officeDocument/relationships/styles",
    }
)
_ALLOWED_WORKBOOK_REL_TYPES: frozenset[str] = (
    _ALLOWED_WORKSHEET_REL_TYPES | _ALLOWED_STYLES_REL_TYPES
)
_IDENTITY_ANCHOR_KEYS: tuple[str, ...] = (
    "project_uuid",
    "project_name",
    "board_uuid",
    "selected_board_id",
    "pcb_title",
    "pcb_file",
)
_REPORT_SORT_ORDER: dict[str, int] = {"pcb": 0, "smt": 1}

_DIM_CLOSE_TOL_MM = 0.05
_DIM_STROKE_MAX_MM = 0.60
_DIM_STROKE_MIN_DELTA_MM = -0.02
_DIM_STROKE_SYM_TOL_MM = 0.05
_THICKNESS_TOL_MM = 0.02
_BOUNDARY_NEAR_TOL_MM = 0.50
_EPS = 1e-9

_TEXT_META_MAX = 120
_TEXT_ITEM_MAX = 120
_TEXT_VALUE_MAX = 240


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _col_letters_to_index(letters: str) -> int:
    idx = 0
    for ch in letters.upper():
        if not ("A" <= ch <= "Z"):
            raise ValueError(f"非法单元格列标：{letters!r}")
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _validate_zip_entry_name(name: str) -> None:
    if "\x00" in name:
        raise ValueError("官方 .xlsx ZIP 条目名包含非法空字符（NUL）")
    if "\\" in name:
        raise ValueError(f"官方 .xlsx ZIP 条目名包含非法反斜杠：{name!r}")
    if name.startswith("/"):
        raise ValueError(f"官方 .xlsx ZIP 条目名禁止以 '/' 开头：{name!r}")
    if _URL_SCHEME_RE.match(name):
        raise ValueError(f"官方 .xlsx ZIP 条目名包含非法前缀：{name!r}")
    if ".." in name.split("/"):
        raise ValueError(f"官方 .xlsx ZIP 条目名包含路径穿越段 '..'：{name!r}")


def _read_xlsx_entries(raw_bytes: bytes) -> dict[str, bytes]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes), mode="r")
    except (zipfile.BadZipFile, OSError, ValueError, RuntimeError) as exc:
        raise ValueError(f"无法打开官方 .xlsx（非有效 ZIP 压缩包）：{exc}") from exc

    entries: dict[str, bytes] = {}
    seen_lower: set[str] = set()
    total_uncompressed = 0

    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise ValueError(
                f"官方 .xlsx ZIP 条目数超出上限（{len(infos)} > {MAX_ZIP_ENTRIES}）"
            )
        for info in infos:
            raw_name = getattr(info, "orig_filename", info.filename)
            norm_name = info.filename
            _validate_zip_entry_name(raw_name)
            _validate_zip_entry_name(norm_name)
            raw_folded = raw_name.lower()
            norm_folded = norm_name.lower()
            if raw_folded in seen_lower or norm_folded in seen_lower:
                raise ValueError(f"官方 .xlsx ZIP 存在重复条目名：{raw_name!r}")
            seen_lower.add(raw_folded)
            seen_lower.add(norm_folded)
            name = norm_name

            if norm_folded == "xl/sharedstrings.xml" or raw_folded == "xl/sharedstrings.xml":
                raise ValueError(
                    "不支持含 xl/sharedStrings.xml 的 .xlsx 报告；"
                    "当前仅支持嘉立创下单检查 v1.0.5 原生导出的 inlineStr .xlsx"
                )
            if info.flag_bits & 0x1:
                raise ValueError(f"不支持加密的 .xlsx ZIP 条目：{name!r}")
            if info.file_size < 0 or info.file_size > MAX_ENTRY_UNCOMPRESSED_BYTES:
                raise ValueError(
                    f"官方 .xlsx ZIP 条目声明解压体积超出上限：{name!r} ({info.file_size} bytes)"
                )
            if info.is_dir():
                continue

            entry_chunks: list[bytes] = []
            entry_read = 0
            try:
                with zf.open(info, mode="r") as stream:
                    while True:
                        remaining = min(
                            MAX_ENTRY_UNCOMPRESSED_BYTES - entry_read,
                            MAX_TOTAL_UNCOMPRESSED_BYTES - total_uncompressed,
                        )
                        to_read = min(_READ_CHUNK_BYTES, remaining + 1)
                        chunk = stream.read(to_read)
                        if not chunk:
                            break
                        entry_read += len(chunk)
                        total_uncompressed += len(chunk)
                        if entry_read > MAX_ENTRY_UNCOMPRESSED_BYTES:
                            raise ValueError(
                                f"官方 .xlsx ZIP 条目真实解压体积超出上限：{name!r}"
                            )
                        if total_uncompressed > MAX_TOTAL_UNCOMPRESSED_BYTES:
                            raise ValueError("官方 .xlsx ZIP 累计真实解压体积超出上限")
                        if entry_read > _RATIO_CHECK_MIN_BYTES:
                            if info.compress_size <= 0 or (
                                entry_read / info.compress_size > _MAX_COMPRESSION_RATIO
                            ):
                                raise ValueError(
                                    f"官方 .xlsx ZIP 条目压缩比异常（疑似炸弹）：{name!r}"
                                )
                        entry_chunks.append(chunk)
            except (zipfile.BadZipFile, OSError, RuntimeError, EOFError) as exc:
                raise ValueError(f"读取官方 .xlsx ZIP 条目失败：{name!r} ({exc})") from exc

            entries[name] = b"".join(entry_chunks)

    return entries


def _parse_xml_bytes(raw: bytes, entry_name: str) -> ET.Element:
    if _XML_DANGEROUS_BYTES_RE.search(raw):
        raise ValueError(f"官方 .xlsx XML 含禁止的 DOCTYPE/ENTITY 声明：{entry_name!r}")
    if b"\x00" in raw:
        raise ValueError(f"官方 .xlsx XML 包含非法空字节：{entry_name!r}")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"官方 .xlsx XML 不是有效 UTF-8 编码：{entry_name!r}") from exc
    if _XML_DANGEROUS_TEXT_RE.search(text):
        raise ValueError(f"官方 .xlsx XML 含禁止的 DOCTYPE/ENTITY 声明：{entry_name!r}")
    try:
        return ET.fromstring(text)
    except ET.ParseError as exc:
        raise ValueError(f"官方 .xlsx XML 解析失败：{entry_name!r} ({exc})") from exc


def _reject_formula_elements(root: ET.Element, entry_name: str) -> None:
    for elem in root.iter():
        if _local_name(elem.tag) == "f":
            raise ValueError(f"不支持含公式元素 <f> 的 .xlsx 部件：{entry_name!r}")


def _validate_rel_target_safe(target: str, context: str) -> None:
    if not target or "\x00" in target:
        raise ValueError(f"{context} 的 Target 为空或含 NUL")
    if "\\" in target:
        raise ValueError(f"{context} 的 Target 含非法反斜杠：{target!r}")
    if target.startswith("/"):
        raise ValueError(f"{context} 的 Target 禁止使用绝对路径：{target!r}")
    if _URL_SCHEME_RE.match(target) or ":" in target:
        raise ValueError(f"{context} 的 Target 含非法协议/盘符：{target!r}")
    if ".." in target.split("/"):
        raise ValueError(f"{context} 的 Target 含路径穿越 '..'：{target!r}")


def _resolve_worksheet_rel_target(target: str, rel_id: str) -> str:
    _validate_rel_target_safe(target, f"workbook.xml.rels 关系 {rel_id!r}")
    resolved = posixpath.normpath(posixpath.join("xl", target))
    if not resolved.startswith("xl/") or resolved == "xl/":
        raise ValueError(f"workbook.xml.rels 关系 {rel_id!r} 解析出 xl/ 目录之外：{resolved!r}")
    return resolved


def _resolve_sheet_paths(entries: dict[str, bytes]) -> dict[str, str]:
    wb_raw = entries.get("xl/workbook.xml")
    rels_raw = entries.get("xl/_rels/workbook.xml.rels")
    if wb_raw is None or rels_raw is None:
        raise ValueError("官方 .xlsx 缺失 xl/workbook.xml 或 xl/_rels/workbook.xml.rels")

    rels_root = _parse_xml_bytes(rels_raw, "xl/_rels/workbook.xml.rels")
    _reject_formula_elements(rels_root, "xl/_rels/workbook.xml.rels")
    rel_map: dict[str, tuple[str, str, str]] = {}
    for elem in rels_root.iter():
        if _local_name(elem.tag) != "Relationship":
            continue
        rid = elem.attrib.get("Id", "").strip()
        rel_type = elem.attrib.get("Type", "").strip()
        target = elem.attrib.get("Target", "").strip()
        target_mode = elem.attrib.get("TargetMode", "").strip()
        if not rid or not rel_type or not target:
            raise ValueError("workbook.xml.rels 存在缺少 Id/Type/Target 的 Relationship")
        if rid in rel_map:
            raise ValueError(f"workbook.xml.rels 存在重复 Id：{rid!r}")
        if target_mode and target_mode.lower() != "internal":
            raise ValueError(
                f"workbook.xml.rels 关系 {rid!r} 不允许非内部 TargetMode={target_mode!r}"
            )
        resolved_target = _resolve_worksheet_rel_target(target, rid)
        if rel_type not in _ALLOWED_WORKBOOK_REL_TYPES:
            raise ValueError(
                f"workbook.xml.rels 关系 {rid!r} 的关系类型不受支持：{rel_type!r}"
            )
        rel_map[rid] = (rel_type, resolved_target, target_mode)

    wb_root = _parse_xml_bytes(wb_raw, "xl/workbook.xml")
    _reject_formula_elements(wb_root, "xl/workbook.xml")
    sheet_paths: dict[str, str] = {}
    referenced_rids: set[str] = set()
    for elem in wb_root.iter():
        if _local_name(elem.tag) != "sheet":
            continue
        sheet_name = elem.attrib.get("name", "").strip()
        rid = ""
        for attr_name, attr_val in elem.attrib.items():
            if _local_name(attr_name) == "id":
                rid = attr_val.strip()
                break
        if not sheet_name or not rid:
            raise ValueError("xl/workbook.xml 存在缺少 name 或 r:id 的工作表定义")
        if sheet_name in sheet_paths:
            raise ValueError(f"xl/workbook.xml 存在重复工作表名：{sheet_name!r}")
        if rid not in rel_map:
            raise ValueError(f"工作表 {sheet_name!r} 引用的关系 {rid!r} 不存在")
        rel_type, resolved, target_mode = rel_map[rid]
        if target_mode and target_mode.lower() == "external":
            raise ValueError(f"工作表 {sheet_name!r} 不允许外部关系 TargetMode=External")
        if rel_type not in _ALLOWED_WORKSHEET_REL_TYPES:
            raise ValueError(f"工作表 {sheet_name!r} 的关系类型非法：{rel_type!r}")
        if resolved not in entries:
            raise ValueError(f"工作表 {sheet_name!r} 指向的 XML 文件缺失：{resolved!r}")
        sheet_paths[sheet_name] = resolved
        referenced_rids.add(rid)

    expected_sheets = {_RESULT_SHEET_NAME, _VIOLATION_SHEET_NAME}
    if _RESULT_SHEET_NAME not in sheet_paths:
        raise ValueError(f"官方 .xlsx 缺失必需工作表：{_RESULT_SHEET_NAME!r}")
    if _VIOLATION_SHEET_NAME not in sheet_paths:
        raise ValueError(f"官方 .xlsx 缺失必需工作表：{_VIOLATION_SHEET_NAME!r}")
    extra_sheets = sorted(set(sheet_paths) - expected_sheets)
    if extra_sheets:
        raise ValueError(
            f"官方 .xlsx 包含超出契约的额外工作表：{extra_sheets}（仅允许 {sorted(expected_sheets)}）"
        )

    for rid, (rel_type, resolved_target, _target_mode) in rel_map.items():
        if rel_type in _ALLOWED_WORKSHEET_REL_TYPES and rid not in referenced_rids:
            raise ValueError(
                f"workbook.xml.rels 存在未被工作簿引用的多余工作表关系：{rid!r} -> {resolved_target!r}"
            )

    consumed_sheet_paths_lower = {p.lower() for p in sheet_paths.values()}
    for entry_name in entries:
        folded = entry_name.lower()
        if folded.startswith("xl/worksheets/") and folded not in consumed_sheet_paths_lower:
            raise ValueError(
                f"官方 .xlsx 包内存在未被两张合法工作表引用的多余工作表条目：{entry_name!r}"
            )

    return sheet_paths


def _validate_package_parts(entries: dict[str, bytes], consumed_sheet_paths: set[str]) -> None:
    already_parsed = {"xl/workbook.xml", "xl/_rels/workbook.xml.rels"} | {
        p.lower() for p in consumed_sheet_paths
    }
    for entry_name, raw in entries.items():
        folded = entry_name.lower()
        if folded in already_parsed:
            continue
        if folded.endswith(".rels"):
            root = _parse_xml_bytes(raw, entry_name)
            _reject_formula_elements(root, entry_name)
            for elem in root.iter():
                if _local_name(elem.tag) != "Relationship":
                    continue
                target_mode = elem.attrib.get("TargetMode", "").strip()
                if target_mode and target_mode.lower() != "internal":
                    raise ValueError(
                        f"关系部件 {entry_name!r} 不允许非内部 TargetMode={target_mode!r}"
                    )
                target = elem.attrib.get("Target", "").strip()
                _validate_rel_target_safe(target, f"关系部件 {entry_name!r}")
        elif folded.endswith(".xml"):
            root = _parse_xml_bytes(raw, entry_name)
            _reject_formula_elements(root, entry_name)


def _extract_inline_str_text(cell: ET.Element, entry_name: str, cell_ref: str) -> str:
    parts: list[str] = []
    for child in cell:
        cname = _local_name(child.tag)
        if cname == "is":
            for sub in child:
                sname = _local_name(sub.tag)
                if sname == "t":
                    parts.append(sub.text or "")
                elif sname == "r":
                    for run_child in sub:
                        if _local_name(run_child.tag) == "t":
                            parts.append(run_child.text or "")
        elif cname == "v":
            if (child.text or "") != "":
                raise ValueError(
                    f"工作表 {entry_name!r} 单元格 {cell_ref} 同时包含 inlineStr 与非空 <v> 元素"
                )
    return "".join(parts)


def _parse_sheet_rows(raw_xml: bytes, entry_name: str) -> list[tuple[int, dict[int, str]]]:
    root = _parse_xml_bytes(raw_xml, entry_name)
    sheet_data = None
    for child in root:
        if _local_name(child.tag) == "sheetData":
            sheet_data = child
            break
    if sheet_data is None:
        raise ValueError(f"工作表 {entry_name!r} 缺失 <sheetData>")

    rows_by_num: dict[int, dict[int, str]] = {}
    fallback_row_num = 0
    for row_el in sheet_data:
        if _local_name(row_el.tag) != "row":
            continue
        r_attr = row_el.attrib.get("r", "").strip()
        if r_attr:
            if not _NON_NEG_INT_RE.fullmatch(r_attr) or int(r_attr) <= 0:
                raise ValueError(f"工作表 {entry_name!r} 含非法行号：{r_attr!r}")
            row_num = int(r_attr)
            fallback_row_num = max(fallback_row_num, row_num)
        else:
            fallback_row_num += 1
            row_num = fallback_row_num

        if row_num in rows_by_num:
            raise ValueError(f"工作表 {entry_name!r} 存在重复行号：{row_num}")

        cells: dict[int, str] = {}
        fallback_col_idx = 0
        for cell_el in row_el:
            if _local_name(cell_el.tag) != "c":
                continue
            ref_attr = cell_el.attrib.get("r", "").strip()
            if ref_attr:
                match = _CELL_REF_RE.fullmatch(ref_attr)
                if not match:
                    raise ValueError(f"工作表 {entry_name!r} 含非法单元格坐标：{ref_attr!r}")
                col_idx = _col_letters_to_index(match.group(1))
                ref_row = int(match.group(2))
                if ref_row != row_num:
                    raise ValueError(
                        f"工作表 {entry_name!r} 单元格 {ref_attr} 与所属行号 {row_num} 不一致"
                    )
                fallback_col_idx = col_idx + 1
                cell_ref = ref_attr
            else:
                col_idx = fallback_col_idx
                fallback_col_idx += 1
                cell_ref = f"R{row_num}C{col_idx + 1}"

            if col_idx in cells:
                raise ValueError(f"工作表 {entry_name!r} 存在重复单元格坐标：{cell_ref}")

            # Reject formulas anywhere inside cell
            for sub in cell_el.iter():
                if _local_name(sub.tag) == "f":
                    raise ValueError(
                        f"不支持含公式单元格 <f> 的 .xlsx 报告（{entry_name!r} {cell_ref}）"
                    )

            cell_type = cell_el.attrib.get("t")
            if cell_type == "s":
                raise ValueError(
                    f"不支持 sharedStrings 单元格 t='s'（{entry_name!r} {cell_ref}）；"
                    "当前仅支持嘉立创下单检查 v1.0.5 原生导出的 inlineStr .xlsx"
                )

            if cell_type == "inlineStr":
                text = _extract_inline_str_text(cell_el, entry_name, cell_ref)
            elif cell_type is None:
                # Allow strictly empty cells (e.g. <c r="B2" s="3"/>); reject any non-empty content.
                has_non_empty = False
                for sub in cell_el:
                    sname = _local_name(sub.tag)
                    if sname == "v" and (sub.text or "") != "":
                        has_non_empty = True
                    elif sname == "is":
                        if "".join(t.text or "" for t in sub.iter() if _local_name(t.tag) == "t") != "":
                            has_non_empty = True
                if has_non_empty:
                    raise ValueError(
                        f"工作表 {entry_name!r} 单元格 {cell_ref} 含非空内容但 t 属性不是 'inlineStr'"
                    )
                text = ""
            else:
                raise ValueError(
                    f"不支持的单元格类型 t={cell_type!r}（{entry_name!r} {cell_ref}）；"
                    "当前仅支持 t='inlineStr' 或空单元格"
                )
            cells[col_idx] = text

        rows_by_num[row_num] = cells

    _reject_formula_elements(root, entry_name)
    return sorted(rows_by_num.items(), key=lambda item: item[0])


def _row_is_non_empty(cells: dict[int, str]) -> bool:
    return any(val.strip() != "" for val in cells.values())


def _has_extra_content(cells: dict[int, str], max_cols: int) -> bool:
    return any(col_idx >= max_cols and val.strip() != "" for col_idx, val in cells.items())


def _row_tuple(cells: dict[int, str], width: int) -> tuple[str, ...]:
    return tuple(cells.get(i, "").strip() for i in range(width))


def _parse_positive_int_match(pattern: re.Pattern[str], text: str) -> int | None:
    match = pattern.fullmatch(text)
    if not match:
        return None
    val = int(match.group(1))
    return val if val > 0 else None


def _parse_positive_float_match(pattern: re.Pattern[str], text: str) -> float | None:
    match = pattern.fullmatch(text)
    if not match:
        return None
    val = float(match.group(1))
    if not math.isfinite(val) or val <= 0.0:
        return None
    return val


def _parse_dimensions(text: str) -> tuple[float | None, float | None]:
    match = _DIMENSIONS_RE.fullmatch(text)
    if not match:
        return None, None
    w = float(match.group(1))
    h = float(match.group(2))
    if not (math.isfinite(w) and math.isfinite(h) and w > 0.0 and h > 0.0):
        return None, None
    return w, h


def _parse_mounting_sides(text: str) -> str | None:
    upper = text.strip().upper()
    if not upper:
        return None
    if "双面" in upper or "BOTH" in upper:
        return "both"
    has_top = "TOP" in upper or "顶面" in upper or "正面" in upper
    has_bottom = "BOTTOM" in upper or "底面" in upper or "背面" in upper
    if has_top and has_bottom:
        return "both"
    if has_top:
        return "top"
    if has_bottom:
        return "bottom"
    return None


def normalize_jlc_item_name(raw: str) -> str:
    """Gently normalize whitespace and full-width slash/parens for v1.0.5 item names."""
    return _ITEM_NAME_WS_RE.sub("", raw).replace("／", "/").replace("（", "(").replace("）", ")")


def is_valid_jlc_item_name(report_type: str, item_id: int, raw_name: str) -> bool:
    """Return True iff `raw_name` matches the canonical v1.0.5 item name for `(report_type, item_id)`."""
    expected = CANONICAL_ITEM_NAMES.get(report_type, {}).get(item_id)
    if expected is None or not isinstance(raw_name, str) or not raw_name.strip():
        return False
    return normalize_jlc_item_name(raw_name) == normalize_jlc_item_name(expected)


def parse_jlc_layers(text: str) -> int | None:
    return _parse_positive_int_match(_LAYERS_RE, text)


def parse_jlc_thickness_mm(text: str) -> float | None:
    return _parse_positive_float_match(_THICKNESS_RE, text)


def parse_jlc_dimensions_mm(text: str) -> tuple[float | None, float | None]:
    return _parse_dimensions(text)


def parse_jlc_mounting_sides(text: str) -> str | None:
    return _parse_mounting_sides(text)


def classify_dimensions_cross_check(
    fab_w: float | None,
    fab_h: float | None,
    off_w: float | None,
    off_h: float | None,
) -> tuple[str, float | None, float | None, bool, list[float]]:
    """Classify local vs official outer dimensions and boundary threshold hits (single source of truth)."""
    thresholds_hit = _check_boundary_thresholds([(fab_w, off_w), (fab_h, off_h)])
    boundary_attention = bool(thresholds_hit)
    if fab_w is None or fab_h is None or off_w is None or off_h is None:
        return "missing_data", None, None, boundary_attention, thresholds_hit
    raw_dw = float(off_w) - float(fab_w)
    raw_dh = float(off_h) - float(fab_h)
    delta_w = round(raw_dw, 3)
    delta_h = round(raw_dh, 3)
    max_abs = max(abs(raw_dw), abs(raw_dh))
    if max_abs <= _DIM_CLOSE_TOL_MM + _EPS:
        return "exact_or_close", delta_w, delta_h, boundary_attention, thresholds_hit
    if (
        max_abs <= _DIM_STROKE_MAX_MM + _EPS
        and raw_dw >= _DIM_STROKE_MIN_DELTA_MM - _EPS
        and raw_dh >= _DIM_STROKE_MIN_DELTA_MM - _EPS
        and abs(raw_dw - raw_dh) <= _DIM_STROKE_SYM_TOL_MM + _EPS
    ):
        return "likely_outline_stroke_bbox_delta", delta_w, delta_h, boundary_attention, thresholds_hit
    return "significant_mismatch", delta_w, delta_h, boundary_attention, thresholds_hit


def _parse_strict_non_neg_int(raw: str, field_label: str) -> int:
    if not _NON_NEG_INT_RE.fullmatch(raw):
        raise ValueError(f"官方报告元数据 {field_label!r} 必须为非负整数，当前值：{raw!r}")
    return int(raw)


def _parse_violations_sheet(raw_xml: bytes, entry_name: str) -> tuple[list[dict[str, str]], bool]:
    rows = _parse_sheet_rows(raw_xml, entry_name)
    non_empty = [(rnum, cells) for rnum, cells in rows if _row_is_non_empty(cells)]
    if not non_empty:
        raise ValueError(f"工作表 {_VIOLATION_SHEET_NAME!r} 为空，缺失表头")
    header_row_num, header_cells = non_empty[0]
    if header_row_num != 1 or _has_extra_content(header_cells, 3) or _row_tuple(header_cells, 3) != _VIOLATIONS_HEADER:
        raise ValueError(
            f"工作表 {_VIOLATION_SHEET_NAME!r} 第 1 行表头必须精确为 {list(_VIOLATIONS_HEADER)}"
        )

    saw_placeholder = False
    violations: list[dict[str, str]] = []
    for rnum, cells in non_empty[1:]:
        if _has_extra_content(cells, 3):
            raise ValueError(f"工作表 {_VIOLATION_SHEET_NAME!r} 第 {rnum} 行包含超出 3 列的非空内容")
        col_a, col_b, col_c = _row_tuple(cells, 3)
        if col_a in _PLACEHOLDER_TEXTS and col_b == "" and col_c == "":
            saw_placeholder = True
            continue
        if col_b == "" and col_c == "":
            raise ValueError(
                f"工作表 {_VIOLATION_SHEET_NAME!r} 第 {rnum} 行不是有效违规记录也不是合法无违规占位行"
            )
        violations.append(
            {
                "index": sanitize_untrusted_text(col_a, max_len=24),
                "coord": sanitize_untrusted_text(col_b, max_len=_TEXT_VALUE_MAX),
                "reason": sanitize_untrusted_text(col_c, max_len=_TEXT_VALUE_MAX),
            }
        )

    if saw_placeholder and violations:
        raise ValueError(
            f"工作表 {_VIOLATION_SHEET_NAME!r} 同时包含无违规占位行与真实违规明细，报告内部矛盾"
        )
    return violations, saw_placeholder


def _parse_results_sheet(raw_xml: bytes, entry_name: str) -> dict[str, Any]:
    rows = _parse_sheet_rows(raw_xml, entry_name)
    non_empty = [(rnum, cells) for rnum, cells in rows if _row_is_non_empty(cells)]
    if not non_empty:
        raise ValueError(f"工作表 {_RESULT_SHEET_NAME!r} 为空，缺失报告标题")

    title_row_num, title_cells = non_empty[0]
    title_raw = title_cells.get(0, "").strip()
    if _has_extra_content(title_cells, 1):
        raise ValueError(
            f"工作表 {_RESULT_SHEET_NAME!r} 标题行（第 {title_row_num} 行）不应包含 A 列以外的非空内容"
        )
    report_type = _REPORT_TITLES.get(title_raw)
    if report_type is None:
        raise ValueError(
            f"不支持的官方报告标题：{sanitize_untrusted_text(title_raw, max_len=80)!r}；"
            "当前仅支持 '嘉立创 PCB DFM 检查报告' 与 '嘉立创 SMT DFM 检查报告'"
        )

    header_pos: int | None = None
    for idx in range(1, len(non_empty)):
        _, cells = non_empty[idx]
        if not _has_extra_content(cells, 5) and _row_tuple(cells, 5) == _ITEMS_HEADER:
            header_pos = idx
            break
    if header_pos is None:
        raise ValueError(
            f"工作表 {_RESULT_SHEET_NAME!r} 缺失明细表 5 列表头 {list(_ITEMS_HEADER)}"
        )

    raw_metadata: dict[str, str] = {}
    required_keys = _REQUIRED_METADATA_KEYS[report_type]
    for rnum, cells in non_empty[1:header_pos]:
        key = cells.get(0, "").strip()
        val = cells.get(1, "").strip()
        if not key:
            continue
        if key in required_keys and key in raw_metadata:
            raise ValueError(f"官方报告元数据存在重复键：{key!r}（第 {rnum} 行）")
        if key not in raw_metadata:
            raw_metadata[key] = val

    missing_keys = [k for k in required_keys if not raw_metadata.get(k)]
    if missing_keys:
        raise ValueError(f"官方 {report_type.upper()} 报告缺失必需元数据键：{missing_keys}")

    result_label_raw = raw_metadata["检查结果"]
    result_status = _RESULT_META_MAP.get(result_label_raw)
    if result_status is None:
        raise ValueError(
            f"无法识别的官方报告检查结果标签：{sanitize_untrusted_text(result_label_raw, max_len=40)!r}"
        )
    error_count = _parse_strict_non_neg_int(raw_metadata["错误数量"], "错误数量")
    warning_count = _parse_strict_non_neg_int(raw_metadata["警告数量"], "警告数量")

    items: list[dict[str, str]] = []
    seen_ids: set[int] = set()
    seen_names: set[str] = set()
    layers_count: int | None = None
    thickness_mm: float | None = None
    item_thickness_raw: str | None = None
    width_mm: float | None = None
    height_mm: float | None = None
    mounting_sides: str | None = None
    item_material_raw: str | None = None

    expected_count = _EXPECTED_ITEM_COUNTS[report_type]
    expected_name_map = CANONICAL_ITEM_NAMES[report_type]
    for rnum, cells in non_empty[header_pos + 1 :]:
        if _has_extra_content(cells, 5):
            raise ValueError(
                f"工作表 {_RESULT_SHEET_NAME!r} 第 {rnum} 行明细包含超出 5 列的非空内容"
            )
        id_raw, name_raw, std_raw, actual_raw, res_raw = _row_tuple(cells, 5)
        if not _POS_INT_RE.fullmatch(id_raw):
            raise ValueError(
                f"工作表 {_RESULT_SHEET_NAME!r} 第 {rnum} 行编号必须为严格正整数，当前值："
                f"{sanitize_untrusted_text(id_raw, max_len=24)!r}"
            )
        item_id = int(id_raw)
        if item_id in seen_ids:
            raise ValueError(f"工作表 {_RESULT_SHEET_NAME!r} 存在重复检测编号：{item_id}")
        seen_ids.add(item_id)

        if not name_raw:
            raise ValueError(f"工作表 {_RESULT_SHEET_NAME!r} 第 {rnum} 行检测项目为空")
        expected_item_name = expected_name_map.get(item_id)
        if expected_item_name is None:
            raise ValueError(
                f"官方 {report_type.upper()} 报告明细编号超出契约范围 1..{expected_count}：{item_id}"
            )
        norm_name = normalize_jlc_item_name(name_raw)
        if norm_name in seen_names:
            raise ValueError(
                f"工作表 {_RESULT_SHEET_NAME!r} 存在重复检测项目："
                f"{sanitize_untrusted_text(name_raw, max_len=_TEXT_ITEM_MAX)!r}"
            )
        if norm_name != normalize_jlc_item_name(expected_item_name):
            raise ValueError(
                f"官方 {report_type.upper()} 报告第 {rnum} 行（编号 {item_id}）检测项目名称不符合 v1.0.5 契约："
                f"期望 {expected_item_name!r}，实际 {sanitize_untrusted_text(name_raw, max_len=_TEXT_ITEM_MAX)!r}"
            )
        seen_names.add(norm_name)

        if not actual_raw:
            raise ValueError(
                f"官方 {report_type.upper()} 报告第 {rnum} 行（编号 {item_id} {expected_item_name!r}）实际值不得为空"
            )

        status = _ITEM_RESULT_MAP.get(res_raw)
        if status is None:
            raise ValueError(
                f"工作表 {_RESULT_SHEET_NAME!r} 第 {rnum} 行含未识别结果标签："
                f"{sanitize_untrusted_text(res_raw, max_len=40)!r}"
            )
        if expected_item_name == "层数" and layers_count is None:
            layers_count = _parse_positive_int_match(_LAYERS_RE, actual_raw)
        elif expected_item_name == "板厚" and thickness_mm is None:
            item_thickness_raw = actual_raw
            thickness_mm = _parse_positive_float_match(_THICKNESS_RE, actual_raw)
        elif expected_item_name == "纵横尺寸" and width_mm is None and height_mm is None:
            width_mm, height_mm = _parse_dimensions(actual_raw)
        elif expected_item_name == "焊接面" and report_type == "smt" and mounting_sides is None:
            mounting_sides = _parse_mounting_sides(actual_raw)
        elif expected_item_name == "板材类型" and item_material_raw is None:
            item_material_raw = actual_raw

        items.append(
            {
                "index": sanitize_untrusted_text(id_raw, max_len=24),
                "item": sanitize_untrusted_text(name_raw, max_len=_TEXT_ITEM_MAX),
                "standard": sanitize_untrusted_text(std_raw, max_len=_TEXT_VALUE_MAX),
                "actual": sanitize_untrusted_text(actual_raw, max_len=_TEXT_VALUE_MAX),
                "result_label": sanitize_untrusted_text(res_raw, max_len=24),
                "status": status,
            }
        )

    if not items:
        raise ValueError(f"工作表 {_RESULT_SHEET_NAME!r} 明细项为空")

    if len(items) != expected_count:
        raise ValueError(
            f"官方 {report_type.upper()} 报告明细项数量必须恰好为 {expected_count} 项（v1.0.5 契约），"
            f"当前解析为 {len(items)} 项"
        )
    expected_ids = set(range(1, expected_count + 1))
    if seen_ids != expected_ids:
        missing_ids = sorted(expected_ids - seen_ids)
        extra_ids = sorted(seen_ids - expected_ids)
        raise ValueError(
            f"官方 {report_type.upper()} 报告明细编号集合必须精确等于 1..{expected_count}"
            f"（缺失={missing_ids}，多余={extra_ids}）"
        )
    missing_item_names = sorted(_REQUIRED_ITEM_NAMES[report_type] - seen_names)
    if missing_item_names:
        raise ValueError(
            f"官方 {report_type.upper()} 报告缺失必需物理检测项目：{missing_item_names}"
        )

    if report_type == "pcb":
        meta_thickness_raw = raw_metadata.get("板厚", "").strip()
        meta_thickness_mm = (
            _parse_positive_float_match(_THICKNESS_RE, meta_thickness_raw)
            if meta_thickness_raw
            else None
        )
        item_thickness_mm = thickness_mm
        if meta_thickness_raw:
            if meta_thickness_mm is not None:
                if (
                    item_thickness_mm is None
                    or abs(meta_thickness_mm - item_thickness_mm) > _THICKNESS_TOL_MM + _EPS
                ):
                    raise ValueError(
                        f"官方 PCB 报告内部矛盾：顶部元数据板厚（{sanitize_untrusted_text(meta_thickness_raw, max_len=_TEXT_META_MAX)!r}）"
                        f"与明细行板厚（{sanitize_untrusted_text(item_thickness_raw or '', max_len=_TEXT_VALUE_MAX)!r}）不一致或不可解析"
                    )
            elif (
                item_thickness_mm is not None
                or not item_thickness_raw
                or meta_thickness_raw.casefold() != item_thickness_raw.strip().casefold()
            ):
                raise ValueError(
                    f"官方 PCB 报告内部矛盾：顶部元数据板厚（{sanitize_untrusted_text(meta_thickness_raw, max_len=_TEXT_META_MAX)!r}）"
                    f"与明细行板厚（{sanitize_untrusted_text(item_thickness_raw or '', max_len=_TEXT_VALUE_MAX)!r}）不一致或不可解析"
                )

        meta_material_raw = raw_metadata.get("板材", "").strip()
        if meta_material_raw:
            if not item_material_raw or meta_material_raw.casefold() != item_material_raw.strip().casefold():
                raise ValueError(
                    "官方 PCB 报告内部矛盾：顶部元数据板材"
                    f"（{sanitize_untrusted_text(meta_material_raw, max_len=_TEXT_META_MAX)!r}）"
                    "与明细行板材类型"
                    f"（{sanitize_untrusted_text(item_material_raw or '', max_len=_TEXT_VALUE_MAX)!r}）不一致"
                )

    board_material_raw = raw_metadata.get("板材") or item_material_raw
    board_material = (
        sanitize_untrusted_text(board_material_raw, max_len=_TEXT_META_MAX)
        if board_material_raw
        else None
    )
    smt_standard_raw = raw_metadata.get("使用标准") if report_type == "smt" else None
    smt_standard = _SMT_STANDARD_MAP.get(smt_standard_raw) if smt_standard_raw else None
    smt_standard_label = (
        sanitize_untrusted_text(smt_standard_raw, max_len=_TEXT_META_MAX)
        if smt_standard_raw
        else None
    )

    sanitized_metadata = {
        sanitize_untrusted_text(k, max_len=_TEXT_META_MAX): sanitize_untrusted_text(
            v, max_len=_TEXT_META_MAX
        )
        for k, v in raw_metadata.items()
    }

    return {
        "report_type": report_type,
        "title": sanitize_untrusted_text(title_raw, max_len=_TEXT_META_MAX),
        "checked_at": sanitize_untrusted_text(raw_metadata["检查时间"], max_len=_TEXT_META_MAX),
        "result_label": sanitize_untrusted_text(result_label_raw, max_len=24),
        "result_status": result_status,
        "error_count": error_count,
        "warning_count": warning_count,
        "metadata": sanitized_metadata,
        "board_material": board_material,
        "smt_standard": smt_standard,
        "smt_standard_label": smt_standard_label,
        "layers_count": layers_count,
        "thickness_mm": thickness_mm,
        "width_mm": width_mm,
        "height_mm": height_mm,
        "mounting_sides": mounting_sides,
        "items": items,
    }


def _check_internal_consistency(
    *,
    result_status: str,
    error_count: int,
    warning_count: int,
    item_error_count: int,
    item_warning_count: int,
    violation_count: int,
    saw_placeholder: bool = False,
) -> None:
    if error_count != item_error_count:
        raise ValueError(
            f"官方报告内部矛盾：顶部错误数量（{error_count}）与明细表错误项数量（{item_error_count}）不符"
        )
    if warning_count != item_warning_count:
        raise ValueError(
            f"官方报告内部矛盾：顶部警告数量（{warning_count}）与明细表警告项数量（{item_warning_count}）不符"
        )
    if error_count == 0 and warning_count == 0:
        if result_status != "pass" or violation_count != 0:
            raise ValueError(
                "官方报告内部矛盾：顶部错误/警告数量均为 0，但检查结果不是通过或违规明细非空"
            )
    else:
        if result_status != "fail":
            raise ValueError(
                "官方报告内部矛盾：存在错误或警告检查项，但顶部检查结果并非 '不通过'"
            )
        if saw_placeholder:
            raise ValueError(
                "官方报告内部矛盾：存在错误或警告检查项，但违规明细填写了无违规占位行"
            )


def parse_jlc_dfm_xlsx(path: str | Path) -> dict[str, Any]:
    """Read and strictly validate one official JLC v1.0.5 PCB or SMT `.xlsx` report."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"官方 .xlsx 报告文件不存在：{p.name}")
    if not p.is_file():
        raise ValueError(f"官方 .xlsx 报告路径不是常规文件：{p.name}")

    try:
        stat_size = p.stat().st_size
    except OSError as exc:
        raise ValueError(f"无法读取官方 .xlsx 文件元数据：{exc}") from exc
    if stat_size > MAX_XLSX_FILE_BYTES:
        raise ValueError(
            f"官方 .xlsx 文件体积超出上限（{stat_size} > {MAX_XLSX_FILE_BYTES} bytes）"
        )

    try:
        with p.open("rb") as fh:
            raw_bytes = fh.read(MAX_XLSX_FILE_BYTES + 1)
    except OSError as exc:
        raise ValueError(f"无法读取官方 .xlsx 文件：{exc}") from exc
    if len(raw_bytes) > MAX_XLSX_FILE_BYTES:
        raise ValueError(f"官方 .xlsx 文件体积超出上限（> {MAX_XLSX_FILE_BYTES} bytes）")

    file_sha256 = hashlib.sha256(raw_bytes).hexdigest().lower()
    entries = _read_xlsx_entries(raw_bytes)
    sheet_paths = _resolve_sheet_paths(entries)
    _validate_package_parts(entries, set(sheet_paths.values()))

    parsed_result = _parse_results_sheet(
        entries[sheet_paths[_RESULT_SHEET_NAME]],
        sheet_paths[_RESULT_SHEET_NAME],
    )
    violations, saw_placeholder = _parse_violations_sheet(
        entries[sheet_paths[_VIOLATION_SHEET_NAME]],
        sheet_paths[_VIOLATION_SHEET_NAME],
    )

    items = parsed_result["items"]
    item_error_count = sum(1 for it in items if it["status"] == "error")
    item_warning_count = sum(1 for it in items if it["status"] == "warning")

    _check_internal_consistency(
        result_status=parsed_result["result_status"],
        error_count=parsed_result["error_count"],
        warning_count=parsed_result["warning_count"],
        item_error_count=item_error_count,
        item_warning_count=item_warning_count,
        violation_count=len(violations),
        saw_placeholder=saw_placeholder,
    )

    return {
        "report_type": parsed_result["report_type"],
        "title": parsed_result["title"],
        "file_name": sanitize_untrusted_text(p.name, max_len=_TEXT_META_MAX),
        "file_sha256": file_sha256,
        "checked_at": parsed_result["checked_at"],
        "result_label": parsed_result["result_label"],
        "result_status": parsed_result["result_status"],
        "error_count": parsed_result["error_count"],
        "warning_count": parsed_result["warning_count"],
        "item_count": len(items),
        "item_error_count": item_error_count,
        "item_warning_count": item_warning_count,
        "metadata": parsed_result["metadata"],
        "board_material": parsed_result["board_material"],
        "smt_standard": parsed_result["smt_standard"],
        "smt_standard_label": parsed_result["smt_standard_label"],
        "layers_count": parsed_result["layers_count"],
        "thickness_mm": parsed_result["thickness_mm"],
        "width_mm": parsed_result["width_mm"],
        "height_mm": parsed_result["height_mm"],
        "mounting_sides": parsed_result["mounting_sides"],
        "items": items,
        "violations": violations,
        "format_support_note": FORMAT_SUPPORT_NOTE,
    }


def load_jlc_dfm_reports(paths: Sequence[str | Path] | None) -> list[dict[str, Any]]:
    """Validate, parse, deduplicate, and canonically sort 0..2 official `.xlsx` reports."""
    validated_paths = validate_jlc_dfm_reports(paths)
    if not validated_paths:
        return []

    parsed: list[dict[str, Any]] = []
    seen_sha: set[str] = set()
    seen_type: set[str] = set()
    for path in validated_paths:
        report = parse_jlc_dfm_xlsx(path)
        sha = report["file_sha256"]
        rtype = report["report_type"]
        if sha in seen_sha:
            raise ValueError(f"检测到重复内容的官方 .xlsx 报告（SHA-256 重复：{sha[:12]}）")
        if rtype in seen_type:
            raise ValueError(f"同一审计仅允许至多 1 份 {rtype.upper()} 官方报告，检测到重复类型")
        seen_sha.add(sha)
        seen_type.add(rtype)
        parsed.append(report)

    parsed.sort(key=lambda r: (_REPORT_SORT_ORDER.get(r["report_type"], 99), r["file_sha256"]))
    return parsed


def compute_jlc_dfm_reports_sha256(
    binding_status: str,
    parsed_reports: Sequence[dict[str, Any]],
) -> str | None:
    """Compute canonical SHA-256 over binding status and sorted official report hashes."""
    if not parsed_reports:
        return None
    payload = {
        "binding_status": binding_status,
        "reports": [
            {"report_type": r["report_type"], "file_sha256": r["file_sha256"]}
            for r in sorted(parsed_reports, key=lambda x: (x["report_type"], x["file_sha256"]))
        ],
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest().lower()


def build_not_provided_jlc_dfm_section() -> dict[str, Any]:
    """Return the canonical section when no official `.xlsx` report was supplied."""
    return {
        "provided": False,
        "status": "not_provided",
        "binding_status": "not_provided",
        "affects_exit_code": False,
        "can_override_local": False,
        "binding_mismatches": [],
        "reports": [],
        "cross_checks": [],
        "complementarity_notes": [],
        "summary": {
            "report_count": 0,
            "pcb_included": False,
            "smt_included": False,
            "total_error_count": 0,
            "total_warning_count": 0,
            "total_violation_count": 0,
            "cross_check_mismatch_count": 0,
            "boundary_threshold_attention": False,
        },
        "format_support_note": FORMAT_SUPPORT_NOTE,
        "note": "未提供嘉立创官方下单检查 .xlsx 报告；不影响本地独立审计结果。",
    }


def _resolve_fabgate_dim(order: dict[str, Any], geom: dict[str, Any], override_key: str, raw_key: str, disp_key: str) -> float | None:
    override_val = order.get(override_key)
    if override_val is not None:
        return float(override_val)
    raw_val = geom.get(raw_key)
    if raw_val is not None:
        return float(raw_val)
    disp_val = geom.get(disp_key)
    return float(disp_val) if disp_val is not None else None


def _check_boundary_thresholds(
    pairs: Sequence[tuple[float | None, float | None]],
) -> list[float]:
    hits: set[float] = set()
    for threshold in BOUNDARY_THRESHOLDS_MM:
        for fab_dim, off_dim in pairs:
            if fab_dim is not None and abs(fab_dim - threshold) <= _BOUNDARY_NEAR_TOL_MM + _EPS:
                hits.add(threshold)
            if off_dim is not None and abs(off_dim - threshold) <= _BOUNDARY_NEAR_TOL_MM + _EPS:
                hits.add(threshold)
            if fab_dim is not None and off_dim is not None:
                if (fab_dim < threshold <= off_dim) or (off_dim < threshold <= fab_dim):
                    hits.add(threshold)
                elif (fab_dim <= threshold < off_dim) or (off_dim <= threshold < fab_dim):
                    hits.add(threshold)
    return sorted(hits)


def _build_report_cross_check(
    report: dict[str, Any],
    *,
    insp: dict[str, Any],
    order: dict[str, Any],
    fg: dict[str, Any],
) -> dict[str, Any]:
    geom = insp.get("geometry") if isinstance(insp.get("geometry"), dict) else {}
    layers_sec = insp.get("layers") if isinstance(insp.get("layers"), dict) else {}
    asm = insp.get("assembly") if isinstance(insp.get("assembly"), dict) else {}

    mismatch_codes: list[str] = []

    fab_w = _resolve_fabgate_dim(order, geom, "override_width_mm", "raw_width_mm", "width_mm")
    fab_h = _resolve_fabgate_dim(order, geom, "override_height_mm", "raw_height_mm", "height_mm")
    off_w = report.get("width_mm")
    off_h = report.get("height_mm")

    dim_status, delta_w, delta_h, boundary_attention, thresholds_hit = classify_dimensions_cross_check(
        fab_w, fab_h, off_w, off_h
    )
    if dim_status == "missing_data":
        dim_note = "缺少本地或官方尺寸，无法执行尺寸跨源比对。"
    elif dim_status == "exact_or_close":
        dim_note = "本地与官方外廓尺寸一致或偏差在 0.05 mm 以内。"
    elif dim_status == "likely_outline_stroke_bbox_delta":
        dim_note = (
            "疑似外包框线宽口径差：嘉立创官方插件 getPrimitivesBBox 可能计入板框线宽"
            "（实测 NE555 10 mil 线宽对应约 +0.25 mm）；本工具不作自动扣减，请核对板框线宽与出货尺寸。"
        )
    else:
        dim_note = "本地与官方尺寸存在显著差异，疑似异板报告或旧版导出，请人工核对。"
        mismatch_codes.append("dimension_significant_mismatch")

    if boundary_attention:
        th_text = ", ".join(f"{t:g}mm" for t in thresholds_hit)
        dim_note += f" 注意：贴近或跨越工艺边界阈值（{th_text}），请以官网下单页实测口径为准。"

    dimensions_check: dict[str, Any] = {
        "status": dim_status,
        "fabgate_width_mm": round(fab_w, 3) if fab_w is not None else None,
        "fabgate_height_mm": round(fab_h, 3) if fab_h is not None else None,
        "official_width_mm": off_w,
        "official_height_mm": off_h,
        "delta_width_mm": delta_w,
        "delta_height_mm": delta_h,
        "boundary_threshold_attention": boundary_attention,
        "boundary_thresholds_hit": thresholds_hit,
        "note": dim_note,
    }

    declared_layers = layers_sec.get("declared_copper_count")
    effective_layers = layers_sec.get("effective_copper_count")
    off_layers = report.get("layers_count")
    if off_layers is None or declared_layers is None:
        layers_status = "missing_data"
    elif off_layers == declared_layers:
        layers_status = "match"
    else:
        layers_status = "mismatch"
        mismatch_codes.append("layer_count_mismatch")

    layers_check: dict[str, Any] = {
        "status": layers_status,
        "fabgate_declared_copper_count": declared_layers,
        "fabgate_effective_copper_count": effective_layers,
        "official_layers_count": off_layers,
    }

    order_thick = order.get("thickness_mm")
    fab_thick = float(order_thick) if order_thick is not None else geom.get("thickness_mm")
    off_thick = report.get("thickness_mm")
    if off_thick is None or fab_thick is None:
        thick_status = "missing_data"
        thick_delta = None
    else:
        thick_delta = round(off_thick - float(fab_thick), 3)
        if abs(off_thick - float(fab_thick)) <= _THICKNESS_TOL_MM + _EPS:
            thick_status = "match"
        else:
            thick_status = "mismatch"
            mismatch_codes.append("thickness_mismatch")

    thickness_check: dict[str, Any] = {
        "status": thick_status,
        "fabgate_thickness_mm": float(fab_thick) if fab_thick is not None else None,
        "official_thickness_mm": off_thick,
        "delta_mm": thick_delta,
    }

    entry: dict[str, Any] = {
        "report_type": report["report_type"],
        "file_sha256": report["file_sha256"],
        "dimensions": dimensions_check,
        "layers": layers_check,
        "thickness": thickness_check,
        "mismatch_codes": mismatch_codes,
    }

    if report["report_type"] == "smt":
        order_ms = order.get("mounting_sides")
        local_ms = order_ms if order_ms is not None else asm.get("mounting_sides")
        local_ms_norm = local_ms.strip().lower() if isinstance(local_ms, str) and local_ms.strip() else None
        off_ms = report.get("mounting_sides")
        if off_ms is None or local_ms_norm is None:
            ms_status = "missing_data"
        elif local_ms_norm == "none":
            ms_status = "skipped_local_none"
        elif off_ms == local_ms_norm:
            ms_status = "match"
        else:
            ms_status = "mismatch"
            mismatch_codes.append("mounting_sides_mismatch")
        entry["mounting_sides"] = {
            "status": ms_status,
            "fabgate_mounting_sides": local_ms_norm,
            "official_mounting_sides": off_ms,
        }

        eco = fg.get("economic_smt_2026") if isinstance(fg.get("economic_smt_2026"), dict) else {}
        entry["smt_standard"] = {
            "official_smt_standard": report.get("smt_standard"),
            "official_smt_standard_label": report.get("smt_standard_label"),
            "fabgate_economic_smt_status": eco.get("status"),
            "note": "仅参照展示，绝不覆盖本地经济型 SMT 门禁。",
        }

    return entry


def evaluate_jlc_dfm_reports(
    parsed_reports: Sequence[dict[str, Any]] | None,
    *,
    binding: dict[str, Any] | None,
    inspection: dict[str, Any] | None,
    order_config: dict[str, Any] | None,
    fab_gates: dict[str, Any] | None,
    pcb_dfm: dict[str, Any] | None,
    board_identity: dict[str, str | None] | None,
    project_readonly_sha256: str | None,
    order_config_sha256: str | None,
) -> dict[str, Any]:
    """Cross-check parsed official `.xlsx` reports against local audit results and optional binding."""
    reports = list(parsed_reports or [])
    validated_binding = validate_jlc_dfm_binding(binding)

    if not reports:
        if validated_binding is not None:
            raise ValueError("传入了 jlc_dfm_binding 但未提供任何 jlc_dfm_reports (.xlsx) 报告")
        return build_not_provided_jlc_dfm_section()

    insp = inspection if isinstance(inspection, dict) else {}
    order = order_config if isinstance(order_config, dict) else {}
    fg = fab_gates if isinstance(fab_gates, dict) else {}
    dfm = pcb_dfm if isinstance(pcb_dfm, dict) else {}
    bid = board_identity if isinstance(board_identity, dict) else {}

    cross_checks = [
        _build_report_cross_check(r, insp=insp, order=order, fg=fg)
        for r in reports
    ]

    total_error_count = sum(int(r["error_count"]) for r in reports)
    total_warning_count = sum(int(r["warning_count"]) for r in reports)
    total_violation_count = sum(len(r["violations"]) for r in reports)
    cross_check_mismatch_count = sum(len(cc["mismatch_codes"]) for cc in cross_checks)
    boundary_attention = any(
        bool(cc["dimensions"]["boundary_threshold_attention"]) for cc in cross_checks
    )

    binding_mismatches: list[dict[str, str]] = []
    if validated_binding is None:
        binding_status = "unbound_reference_only"
        status = "reference_only"
        affects_exit_code = False
        note = (
            "官方 .xlsx 不含板卡 UUID 或工程哈希，当前未提供显式外部绑定（jlc_dfm_binding），"
            "仅作参考展示，绝不改变本地 exit_code 或覆盖本地结论。"
        )
    else:
        # 1. project_readonly_sha256
        if not project_readonly_sha256:
            binding_mismatches.append(
                {
                    "code": "READONLY_SHA256_UNAVAILABLE",
                    "message": "无法校验 binding.project_readonly_sha256：当前审计未启用或缺失只读目录哈希。",
                }
            )
        elif validated_binding["project_readonly_sha256"].lower() != project_readonly_sha256.lower():
            binding_mismatches.append(
                {
                    "code": "PROJECT_READONLY_SHA256_MISMATCH",
                    "message": "binding.project_readonly_sha256 与当前源工程只读 SHA-256 不一致。",
                }
            )

        # 2. Board identity anchors (every non-None anchor must match strictly)
        for key in _IDENTITY_ANCHOR_KEYS:
            expected_val = validated_binding.get(key)
            if expected_val is not None:
                actual_val = bid.get(key)
                if actual_val != expected_val:
                    binding_mismatches.append(
                        {
                            "code": "BOARD_IDENTITY_MISMATCH",
                            "message": (
                                f"binding.{key} 与当前板卡身份不一致"
                                f"（expected={sanitize_untrusted_text(expected_val, max_len=64)!r}, "
                                f"actual={sanitize_untrusted_text(actual_val, max_len=64)!r}）。"
                            ),
                        }
                    )

        # 3. order_config_sha256 (when provided)
        expected_order_sha = validated_binding.get("order_config_sha256")
        if expected_order_sha is not None:
            if not order_config_sha256 or expected_order_sha.lower() != order_config_sha256.lower():
                binding_mismatches.append(
                    {
                        "code": "ORDER_CONFIG_SHA256_MISMATCH",
                        "message": "binding.order_config_sha256 与当前订单配置哈希不一致。",
                    }
                )

        # 4. Bidirectional exact set match between supplied reports and binding.reports
        binding_by_sha = {item["sha256"].lower(): item for item in validated_binding["reports"]}
        supplied_by_sha = {r["file_sha256"].lower(): r for r in reports}
        for r in reports:
            sha = r["file_sha256"].lower()
            b_entry = binding_by_sha.get(sha)
            if b_entry is None:
                binding_mismatches.append(
                    {
                        "code": "REPORT_SHA256_MISMATCH",
                        "message": (
                            f"{r['report_type'].upper()} 官方报告 SHA-256（{sha[:12]}）"
                            "未出现在 binding.reports 绑定清单中。"
                        ),
                    }
                )
            elif b_entry.get("report_type") is not None and b_entry["report_type"] != r["report_type"]:
                binding_mismatches.append(
                    {
                        "code": "REPORT_TYPE_MISMATCH",
                        "message": (
                            f"官方报告 SHA-256（{sha[:12]}）声明类型为 {b_entry['report_type']!r}，"
                            f"但实际解析为 {r['report_type']!r}。"
                        ),
                    }
                )

        for item in sorted(
            validated_binding["reports"],
            key=lambda x: (x.get("report_type") or "", x["sha256"].lower()),
        ):
            expected_sha = item["sha256"].lower()
            if expected_sha not in supplied_by_sha:
                declared_type = item.get("report_type")
                type_label = declared_type.upper() if declared_type else "未声明类型"
                binding_mismatches.append(
                    {
                        "code": "BINDING_MANIFEST_REPORT_MISSING",
                        "message": (
                            f"binding.reports 声明的 {type_label} 官方报告 SHA-256（{expected_sha[:12]}）"
                            "未在本次实传报告中提交。"
                        ),
                    }
                )

        # 5. Cross-check physical consistency hard checks & required evidence completeness
        for cc in cross_checks:
            rtype_upper = cc["report_type"].upper()
            for mc in cc["mismatch_codes"]:
                binding_mismatches.append(
                    {
                        "code": f"CROSS_CHECK_{mc.upper()}",
                        "message": (
                            f"{rtype_upper} 官方报告跨源物理一致性失配：{mc}"
                        ),
                    }
                )
            if cc["dimensions"]["status"] == "missing_data":
                binding_mismatches.append(
                    {
                        "code": "CROSS_CHECK_DIMENSIONS_MISSING_DATA",
                        "message": f"{rtype_upper} 官方报告缺少必需物理比对证据：纵横尺寸（missing_data）。",
                    }
                )
            if cc["layers"]["status"] == "missing_data":
                binding_mismatches.append(
                    {
                        "code": "CROSS_CHECK_LAYERS_MISSING_DATA",
                        "message": f"{rtype_upper} 官方报告缺少必需物理比对证据：层数（missing_data）。",
                    }
                )
            if cc["thickness"]["status"] == "missing_data":
                binding_mismatches.append(
                    {
                        "code": "CROSS_CHECK_THICKNESS_MISSING_DATA",
                        "message": f"{rtype_upper} 官方报告缺少必需物理比对证据：板厚（missing_data）。",
                    }
                )
            if (
                cc["report_type"] == "smt"
                and cc["mounting_sides"]["status"] == "missing_data"
            ):
                binding_mismatches.append(
                    {
                        "code": "CROSS_CHECK_MOUNTING_SIDES_MISSING_DATA",
                        "message": "SMT 官方报告缺少必需物理比对证据：焊接面（missing_data）。",
                    }
                )

        affects_exit_code = True
        if binding_mismatches:
            binding_status = "binding_mismatch"
            status = "binding_mismatch"
            note = "外部绑定校验或跨源物理一致性核对失败，已阻断放行，请核对板卡与导出报告是否匹配。"
        else:
            binding_status = "verified_bound"
            if total_error_count > 0:
                status = "error"
                note = "外部绑定校验通过；官方下单检查存在错误，保留 P0 阻断（exit_code=2）。"
            elif total_warning_count > 0:
                status = "warning"
                note = "外部绑定校验通过；官方下单检查无错误但含警告，已保留警告待办。"
            else:
                status = "pass"
                note = "外部绑定校验通过；官方下单检查全项通过，但不覆盖本地任何阻断/待确认/未知项。"

    complementarity_notes: list[str] = []
    manuf = fg.get("fab_manufacturability") if isinstance(fg.get("fab_manufacturability"), dict) else {}
    coupon = fg.get("free_pcb_coupon_2026") if isinstance(fg.get("free_pcb_coupon_2026"), dict) else {}
    eco = fg.get("economic_smt_2026") if isinstance(fg.get("economic_smt_2026"), dict) else {}
    dfm_status = dfm.get("status")
    local_has_non_pass = (
        manuf.get("manufacturable") not in (None, "eligible")
        or coupon.get("status") not in (None, "eligible")
        or eco.get("status") not in (None, "eligible")
        or dfm_status in ("FAIL", "WARN")
        or insp.get("status") == "warning"
    )
    if total_error_count == 0 and total_warning_count == 0 and local_has_non_pass:
        complementarity_notes.append(
            "官方下单检查全绿不代表免除本地券/差价费/安全护栏/DFM 复核；任何本地阻断或待确认项均保持不变。"
        )
    if total_error_count > 0 and dfm_status in ("PASS", "WARN"):
        complementarity_notes.append(
            "本地 DFM 通过或仅 WARN 绝不覆盖官方检查错误（例如不同线距阈值口径）；请结合官方违规明细复核。"
        )

    return {
        "provided": True,
        "status": status,
        "binding_status": binding_status,
        "affects_exit_code": affects_exit_code,
        "can_override_local": False,
        "binding_mismatches": binding_mismatches,
        "reports": reports,
        "cross_checks": cross_checks,
        "complementarity_notes": complementarity_notes,
        "summary": {
            "report_count": len(reports),
            "pcb_included": any(r["report_type"] == "pcb" for r in reports),
            "smt_included": any(r["report_type"] == "smt" for r in reports),
            "total_error_count": total_error_count,
            "total_warning_count": total_warning_count,
            "total_violation_count": total_violation_count,
            "cross_check_mismatch_count": cross_check_mismatch_count,
            "boundary_threshold_attention": boundary_attention,
        },
        "format_support_note": FORMAT_SUPPORT_NOTE,
        "note": note,
    }
