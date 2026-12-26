"""Normalized CSV BOM importer (from v0.1.0 baseline) and user catalog override loader.

Strictly read-only: never modifies source files.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

from .cost import Counts


def read_bom(path: Path) -> Counts:
    """Import a normalized, one-reference-per-row CSV into exact Counts."""
    fields = {"ref", "part", "fitted", "library", "coupon"}
    refs: set[str] = set()
    parts: dict[str, tuple[str, str]] = {}
    with path.open(encoding="utf-8-sig", newline="") as source:
        rows = csv.DictReader(source, strict=True)
        if set(rows.fieldnames or []) != fields or len(rows.fieldnames or []) != len(fields):
            raise ValueError("CSV 表头应为 ref,part,fitted,library,coupon")
        for row in rows:
            line = f"CSV 第 {rows.line_num} 行"
            if None in row or None in row.values():
                raise ValueError(f"{line} 列数不符")
            ref, part, fitted, library, coupon = (
                row[key].strip().upper() for key in ("ref", "part", "fitted", "library", "coupon")
            )
            if not ref or ref in refs or any(c in ref for c in ",，;； \t\n"):
                raise ValueError(f"{line} 应只有一个非空且不重复的位号")
            refs.add(ref)
            if fitted == "0":
                continue
            if fitted != "1" or not part:
                raise ValueError(f"{line} 检查装配标记 0/1 和计费料号")
            if library not in {"BASIC", "EXTENDED"}:
                raise ValueError(f"{line} 需确认国内库分类 basic 或 extended")
            if coupon not in {"0", "1", "?", ""}:
                raise ValueError(f"{line} 券状态应为 0、1 或 ?")
            if library == "BASIC":
                if coupon == "1":
                    raise ValueError(f"{line} 基础料不能使用扩展料减免")
                coupon = "0"
            state = (library, coupon or "?")
            if part in parts and parts[part] != state:
                raise ValueError(f"{line} 同料号 {part} 的库分类或券状态冲突")
            parts[part] = state
    extended = [c for lib, c in parts.values() if lib == "EXTENDED"]
    k = None if "?" in extended else extended.count("1")
    return Counts(len(parts), len(extended), k)


class _JsonObjectPairs(list):
    """Sentinel list produced by json.loads(object_pairs_hook=...) to keep duplicate keys."""


def _parse_json_object_with_lines(text: str) -> list[tuple[str, int, Any]]:
    """Parse a top-level JSON object strictly while recording 1-based line numbers for each key."""
    # First validate complete JSON syntax with standard json.loads semantics.
    parsed = json.loads(text, object_pairs_hook=_JsonObjectPairs)
    if not isinstance(parsed, _JsonObjectPairs):
        raise ValueError("JSON 校准文件应为 {LCSC料号: basic|extended} 对象")

    decoder = json.JSONDecoder()
    n = len(text)
    ws = " \t\n\r"

    def skip_ws(pos: int) -> int:
        while pos < n and text[pos] in ws:
            pos += 1
        return pos

    def line_at(pos: int) -> int:
        return text[:pos].count("\n") + 1

    pos = skip_ws(0)
    if pos >= n or text[pos] != "{":
        raise ValueError("JSON 校准文件应为 {LCSC料号: basic|extended} 对象")
    pos = skip_ws(pos + 1)
    pairs: list[tuple[str, int, Any]] = []
    if pos < n and text[pos] == "}":
        return pairs

    while True:
        if pos >= n or text[pos] != '"':
            raise ValueError(f"JSON 第 {line_at(pos)} 行期望字符串键")
        key_line = line_at(pos)
        key, pos = json.decoder.scanstring(text, pos + 1)
        pos = skip_ws(pos)
        if pos >= n or text[pos] != ":":
            raise ValueError(f"JSON 第 {key_line} 行键后缺少冒号 ':'")
        pos = skip_ws(pos + 1)
        val, pos = decoder.raw_decode(text, pos)
        pairs.append((key, key_line, val))
        pos = skip_ws(pos)
        if pos >= n:
            raise ValueError("JSON 校准文件意外结束")
        ch = text[pos]
        if ch == "}":
            pos = skip_ws(pos + 1)
            if pos != n:
                raise ValueError(f"JSON 第 {line_at(pos)} 行存在多余内容")
            break
        if ch != ",":
            raise ValueError(f"JSON 第 {line_at(pos)} 行期望 ',' 或 '}}'")
        pos = skip_ws(pos + 1)
    return pairs


def load_catalog_overrides(path: Path) -> dict[str, str]:
    """Load user-supplied LCSC domestic library overrides from JSON or CSV.

    JSON format: {"C1525": "basic", "C60490": "extended"}
    CSV format:  lcsc,library
                 C1525,basic

    Strict contract:
    - Rejects non-existent paths and non-file paths (e.g. directories).
    - Detects duplicate keys/rows that collide after normalization (case/whitespace).
      Identical normalized classifications are deduplicated; conflicting ones raise ValueError.
    - CSV strictly validates normalized headers (no empty/duplicate/missing columns),
      rejects empty LCSC rows and rows with extra/missing columns, reporting exact line numbers.
    """
    if not path.exists():
        raise FileNotFoundError(f"自定义校准文件不存在：{path}")
    if not path.is_file():
        raise ValueError(f"自定义校准路径不是文件：{path}")
    suffix = path.suffix.lower()
    result: dict[str, str] = {}
    if suffix == ".json":
        text = path.read_text(encoding="utf-8-sig")
        raw_pairs = _parse_json_object_with_lines(text)
        seen_line: dict[str, int] = {}
        for key, line_no, val in raw_pairs:
            if not isinstance(key, str):
                raise ValueError(f"JSON 第 {line_no} 行校准文件键必须是字符串，当前类型：{type(key).__name__}")
            if not isinstance(val, str):
                raise ValueError(
                    f"JSON 第 {line_no} 行：料号 {key!r} 的库分类必须是字符串 'basic' 或 'extended'，当前类型：{type(val).__name__}"
                )
            lcsc = key.strip().upper()
            if not lcsc:
                raise ValueError(f"JSON 第 {line_no} 行存在空或纯空白 LCSC 料号键")
            lib = val.strip().lower()
            if lib not in {"basic", "extended"}:
                raise ValueError(
                    f"JSON 第 {line_no} 行：料号 {lcsc} 的库分类必须为 basic 或 extended，当前为 {val!r}"
                )
            if lcsc in result:
                if result[lcsc] != lib:
                    raise ValueError(
                        f"JSON 第 {seen_line[lcsc]} 行与第 {line_no} 行对料号 {lcsc} 的库分类冲突"
                        f"（{result[lcsc]} vs {lib}）"
                    )
                continue
            result[lcsc] = lib
            seen_line[lcsc] = line_no
        return result
    if suffix == ".csv":
        seen_line: dict[str, int] = {}
        with path.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f, strict=True)
            raw_fields = reader.fieldnames
            if not raw_fields:
                raise ValueError("CSV 第 1 行表头缺失（必需表头：lcsc,library）")
            norm_fields = [col.strip().lower() for col in raw_fields]
            if any(not col for col in norm_fields):
                raise ValueError(f"CSV 第 1 行表头包含空列名：{raw_fields!r}（必需表头：lcsc,library）")
            seen_cols: set[str] = set()
            dup_cols: list[str] = []
            for col in norm_fields:
                if col in seen_cols:
                    if col not in dup_cols:
                        dup_cols.append(col)
                else:
                    seen_cols.add(col)
            if dup_cols:
                raise ValueError(
                    f"CSV 第 1 行表头存在重复列名（规范化后）：{dup_cols}（原始表头：{raw_fields!r}）"
                )
            missing_cols = sorted({"lcsc", "library"} - seen_cols)
            if missing_cols:
                raise ValueError(
                    f"CSV 第 1 行表头缺少必需列 {missing_cols}；实际表头：{raw_fields!r}（必需表头：lcsc,library）"
                )
            reader.fieldnames = norm_fields
            for row in reader:
                if None in row or None in row.values():
                    raise ValueError(f"CSV 第 {reader.line_num} 行列数与表头不符")
                lcsc = row["lcsc"].strip().upper()
                lib = row["library"].strip().lower()
                if not lcsc:
                    raise ValueError(f"CSV 第 {reader.line_num} 行缺少有效 LCSC 料号")
                if lib not in {"basic", "extended"}:
                    raise ValueError(
                        f"CSV 第 {reader.line_num} 行：料号 {lcsc} 的库分类必须为 basic 或 extended，当前为 {row['library']!r}"
                    )
                if lcsc in result:
                    if result[lcsc] != lib:
                        raise ValueError(
                            f"CSV 第 {seen_line[lcsc]} 行与第 {reader.line_num} 行对料号 {lcsc} 的库分类冲突"
                            f"（{result[lcsc]} vs {lib}）"
                        )
                    continue
                result[lcsc] = lib
                seen_line[lcsc] = reader.line_num
        return result
    raise ValueError(f"不支持的校准文件格式：{suffix}（仅支持 .json 或 .csv）")
