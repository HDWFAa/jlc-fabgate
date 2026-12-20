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


def load_catalog_overrides(path: Path) -> dict[str, str]:
    """Load user-supplied LCSC domestic library overrides from JSON or CSV.

    JSON format: {"C1525": "basic", "C60490": "extended"}
    CSV format:  lcsc,library
                 C1525,basic
    """
    if not path.exists():
        raise FileNotFoundError(f"自定义校准文件不存在：{path}")
    suffix = path.suffix.lower()
    result: dict[str, str] = {}
    if suffix == ".json":
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            raise ValueError("JSON 校准文件应为 {LCSC料号: basic|extended} 对象")
        for key, val in raw.items():
            lcsc = str(key).strip().upper()
            lib = str(val).strip().lower()
            if lib not in {"basic", "extended"}:
                raise ValueError(f"料号 {lcsc} 的库分类必须为 basic 或 extended，当前为 {val}")
            result[lcsc] = lib
        return result
    if suffix == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            if not reader.fieldnames or not {"lcsc", "library"}.issubset(set(reader.fieldnames)):
                raise ValueError("CSV 校准文件至少包含 lcsc,library 两列")
            for row in reader:
                lcsc = (row["lcsc"] or "").strip().upper()
                lib = (row["library"] or "").strip().lower()
                if not lcsc:
                    continue
                if lib not in {"basic", "extended"}:
                    raise ValueError(f"第 {reader.line_num} 行：料号 {lcsc} 的库分类必须为 basic 或 extended")
                result[lcsc] = lib
        return result
    raise ValueError(f"不支持的校准文件格式：{suffix}（仅支持 .json 或 .csv）")
