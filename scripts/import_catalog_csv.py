"""Merge official JLC CN / CDFER / jlcparts CSV into JLC FabGate offline SQLite snapshot.

Zero third-party dependencies (stdlib `csv` + `json` + `sqlite3` + `re` + `hashlib`).

Supported CSV schemas:
1. `CDFER/jlcpcb-parts-database` (`lcsc`, `mfr`, `manufacturer`, `package`, `library_type`, `preferred`, `description`, `attributes`).
2. Official JLCPCB / LCSC CN exports (headers like `LCSC Part`/`商品编号`/`立创商城编号`,
   `MFR.Part`/`型号`, `Manufacturer`/`品牌`, `Package`/`封装`, `Library Type`/`库类型`, `Description`/`描述`).

Conservative library classification rule:
- Only rows explicitly marked `base` / `basic` / `基础库` (and not `preferred`-only) become `basic`.
- `expand` / `extended` / `preferred` / `扩展库` / `促销扩展库` conservatively become `extended`.
- Existing curated seed entries are preserved by default (`--preserve-seed`) so verified CN calibrations
  are never silently downgraded or overwritten.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from build_catalog_snapshot import DEFAULT_OUT, DEFAULT_SEED, create_schema

OHM_MULT = {
    "mΩ": 1e-3,
    "m": 1e-3,
    "Ω": 1.0,
    "ohm": 1.0,
    "kΩ": 1e3,
    "k": 1e3,
    "MΩ": 1e6,
    "M": 1e6,
    "GΩ": 1e9,
}

FARAD_MULT = {
    "pF": 1e-12,
    "nF": 1e-9,
    "uF": 1e-6,
    "µF": 1e-6,
    "μF": 1e-6,
    "mF": 1e-3,
    "F": 1.0,
}

RES_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(GΩ|MΩ|kΩ|mΩ|Ω|ohm|k|M|m)?\s*$", re.IGNORECASE)
CAP_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(pF|nF|uF|µF|μF|mF|F)\b", re.IGNORECASE)
VOLT_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(kV|V)\b", re.IGNORECASE)
TOL_RE = re.compile(r"±?\s*([0-9]+(?:\.[0-9]+)?)\s*%")
PWR_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*/\s*([0-9]+(?:\.[0-9]+)?)\s*W\b|([0-9]+(?:\.[0-9]+)?)\s*(mW|W)\b", re.IGNORECASE)
ESR_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(mΩ|Ω|ohm)", re.IGNORECASE)
DIELECTRIC_RE = re.compile(r"\b(C0G|NP0|X7R|X6S|X5R|Y5V|Z5U)\b", re.IGNORECASE)


def _norm_lcsc(raw: str | None) -> str | None:
    if not raw:
        return None
    s = raw.strip().upper()
    if re.fullmatch(r"\d{3,}", s):
        return f"C{s}"
    m = re.search(r"\b(C\d{3,})\b", s)
    return m.group(1) if m else None


def _pick(row: dict[str, str], *names: str) -> str:
    lower_map = {k.strip().lower(): v for k, v in row.items() if k is not None}
    for n in names:
        val = lower_map.get(n.lower())
        if val is not None and str(val).strip() != "":
            return str(val).strip()
    return ""


def _parse_ohms(raw: str) -> float | None:
    t = raw.strip().replace("ω", "Ω").replace("R", "Ω") if raw.strip().endswith("R") else raw.strip().replace("ω", "Ω")
    m = RES_RE.match(t)
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2) or "Ω"
    for k, mult in OHM_MULT.items():
        if k.lower() == unit.lower():
            # Preserve exact case for mΩ vs MΩ
            if unit == "MΩ" or unit == "M":
                return val * 1e6
            if unit == "mΩ" or unit == "m":
                return val * 1e-3
            return val * mult
    return val


def _parse_farads(raw: str) -> float | None:
    m = CAP_RE.search(raw.strip())
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2)
    for k, mult in FARAD_MULT.items():
        if k.lower() == unit.lower():
            if unit == "mF":
                return val * 1e-3
            return val * mult
    return None


def _parse_voltage(raw: str) -> float | None:
    m = VOLT_RE.search(raw.strip())
    if not m:
        return None
    val = float(m.group(1))
    return val * 1000.0 if m.group(2).lower() == "kv" else val


def _parse_tolerance(raw: str) -> float | None:
    m = TOL_RE.search(raw.strip())
    return float(m.group(1)) if m else None


def _parse_power_mw(raw: str) -> float | None:
    m = PWR_RE.search(raw.strip())
    if not m:
        return None
    if m.group(1) and m.group(2):
        denom = float(m.group(2))
        return round((float(m.group(1)) / denom) * 1000.0, 3) if denom else None
    val = float(m.group(3))
    return val if m.group(4).lower() == "mw" else val * 1000.0


def _parse_esr_mohm(raw: str) -> float | None:
    m = ESR_RE.search(raw.strip())
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2).lower()
    if unit == "mω":
        return val
    return val * 1000.0


def _classify_library(raw_lib: str, raw_basic_flag: str, raw_preferred: str) -> str:
    lib = raw_lib.strip().lower()
    if lib in ("base", "basic", "基础库"):
        return "basic"
    if lib in ("expand", "extended", "扩展库", "促销扩展库", "preferred"):
        return "extended"
    if raw_basic_flag.strip() in ("1", "true", "yes"):
        return "basic"
    if raw_preferred.strip() in ("1", "true", "yes"):
        return "extended"
    # Conservative fallback: unknown defaults to extended, never silently basic.
    return "extended"


def _infer_category(mpn: str, pkg: str, desc: str, attrs: dict[str, Any], raw_cat: str) -> str:
    rc = raw_cat.strip().lower()
    if "Resistance" in attrs or rc in ("resistor", "resistors"):
        return "resistor"
    if "Capacitance" in attrs or rc in ("capacitor", "capacitors"):
        return "capacitor"
    blob = f"{mpn} {pkg} {desc} {rc}".upper()
    if "THT" in pkg.upper() or "HDR" in blob or "PZ2.54" in blob or "PH2.0" in blob or "直插" in desc:
        return "connector_tht"
    if any(k in blob for k in ("FERRITE BEAD", "GZ1608", "GZ2012", "BLM18", "SDFL", "MULTILAYER INDUCTOR", "INDUCTORS", "INDUCTOR", "磁珠", "电感")):
        return "inductor"
    if any(k in blob for k in ("S8050", "S8550", "SS8050", "SS8550", "S9012", "S9013", "MMBT", "D882", "2N7002", "AO3400", "AO3401", "SI2301", "MOSFET", " NPN ", " PNP ")):
        return "transistor"
    if any(k in blob for k in ("X3225", "X3215", "X5032", "X49SM", "Q13FC", "XTAL", "CRYSTAL OSCILLATOR", "CRYSTAL", "晶振", "谐振器")):
        return "crystal"
    if any(k in blob for k in ("AMS1117", "LM1117", "XC6206", "ME6211", "HT7533", "78L05", "L78M05", "LDO")):
        return "ic_ldo"
    if any(k in blob for k in ("TPS5430", "XL4015", "XL1509", "MP1584", "LM2596", "BUCK")):
        return "ic_power"
    if any(k in blob for k in ("NE555", "LM358", "LM393", "LM324", "TL072", "NE5532", "OP07", "74HC", "ULN2003", "SP485", "SP3485", "SP3232", "CH340", "W25Q", "LTV-817", "PC817", "CJ431", "TL431")):
        return "ic_analog" if any(x in blob for x in ("LM358", "LM393", "LM324", "TL072", "NE5532", "OP07", "CJ431", "TL431")) else "ic"
    if any(k in blob for k in ("STM32", "ESP32", "CH32", "R7FA", "ATMEGA")):
        return "ic_mcu"
    if any(k in blob for k in ("KT-0603", "KT-0805", "NCD0402", "NCD0805", "LED")):
        return "led"
    if any(k in blob for k in ("1N4148", "SS14", "SS34", "SS54", "SS210", "B5819", "1N5819", "US1M", "SM4007", "BAV99", "BAV70", "BAT54", "SMBJ", "P6SMB", "PSM712", "SRV05", "MB10S", "DIODE", "M7")):
        return "diode"
    if any(k in blob for k in ("TS-1088", "TS-1187", "SWITCH")):
        return "switch"
    return rc or "other"


def _row_to_part(row: dict[str, str]) -> dict[str, Any] | None:
    lcsc = _norm_lcsc(_pick(row, "lcsc", "LCSC Part", "Supplier Part", "商品编号", "立创商城编号"))
    if not lcsc:
        return None
    mpn = _pick(row, "mfr", "MFR.Part", "MPN", "Part Number", "型号") or lcsc
    manufacturer = _pick(row, "manufacturer", "品牌", "Brand") or None
    package = (_pick(row, "package", "Package", "Footprint", "封装") or "UNKNOWN").strip()
    description = _pick(row, "description", "Description", "描述", "LCSC Part Name")
    raw_lib = _pick(row, "library_type", "Library Type", "库类型", "Library")
    raw_basic = _pick(row, "basic")
    raw_pref = _pick(row, "preferred")
    library = _classify_library(raw_lib, raw_basic, raw_pref)

    attrs: dict[str, Any] = {}
    raw_attrs = _pick(row, "attributes", "Attributes")
    if raw_attrs:
        try:
            parsed = json.loads(raw_attrs)
            if isinstance(parsed, dict):
                attrs = parsed
        except json.JSONDecodeError:
            attrs = {}

    raw_cat = _pick(row, "category", "First Category", "Category", "类别")
    category = _infer_category(mpn, package, description, attrs, raw_cat)

    # Normalize standard SMD package casing while keeping case-sensitive dims readable.
    pkg_norm = package.upper()
    if pkg_norm == "0603X4":
        pkg_norm = "0603X4"

    value_ohms: float | None = None
    value_farads: float | None = None
    tolerance_pct: float | None = None
    voltage_v: float | None = None
    power_mw: float | None = None
    dielectric: str | None = None
    cap_type: str | None = None
    esr_mohm: float | None = None

    if category == "resistor":
        raw_r = str(attrs.get("Resistance") or "")
        if raw_r:
            value_ohms = _parse_ohms(raw_r)
        if attrs.get("Tolerance"):
            tolerance_pct = _parse_tolerance(str(attrs["Tolerance"]))
        if attrs.get("Power(Watts)"):
            power_mw = _parse_power_mw(str(attrs["Power(Watts)"]))
        if attrs.get("Voltage-Supply(Max)"):
            voltage_v = _parse_voltage(str(attrs["Voltage-Supply(Max)"]))
        if not description:
            parts_d = []
            if raw_r:
                parts_d.append(raw_r)
            if attrs.get("Tolerance"):
                parts_d.append(str(attrs["Tolerance"]))
            if attrs.get("Power(Watts)"):
                parts_d.append(str(attrs["Power(Watts)"]))
            parts_d.append(pkg_norm)
            parts_d.append(str(attrs.get("Type") or "电阻"))
            description = " ".join(parts_d)
        # Do not leave unparsed resistor values pretending to be resistors.
        if value_ohms is None and "0603X4" in pkg_norm:
            category = "resistor_array"

    elif category == "capacitor":
        raw_c = str(attrs.get("Capacitance") or "")
        if raw_c:
            value_farads = _parse_farads(raw_c)
        if attrs.get("Tolerance"):
            tolerance_pct = _parse_tolerance(str(attrs["Tolerance"]))
        if attrs.get("Voltage Rating"):
            voltage_v = _parse_voltage(str(attrs["Voltage Rating"]))
        tc = str(attrs.get("Temperature Coefficient") or "")
        m_diel = DIELECTRIC_RE.search(tc)
        if m_diel:
            d = m_diel.group(1).upper()
            dielectric = "C0G" if d == "NP0" else d
            cap_type = "MLCC"
        elif "CASE-" in pkg_norm or "TANTALUM" in f"{description} {attrs}".upper():
            dielectric = "TANTALUM"
            cap_type = "TANTALUM"
        elif any(k in f"{description} {pkg_norm}".upper() for k in ("ELECTROLYTIC", "电解", "CAP-SMD_BD", "RVT")):
            dielectric = "ELECTROLYTIC"
            cap_type = "ELECTROLYTIC"
        else:
            cap_type = "MLCC" if pkg_norm in ("0201", "0402", "0603", "0805", "1206", "1210") else None
        for ek in ("Equivalent Series Resistance(ESR)", "ESR"):
            if attrs.get(ek):
                esr_mohm = _parse_esr_mohm(str(attrs[ek]))
                break
        if not description:
            parts_d = []
            if raw_c:
                parts_d.append(raw_c)
            if attrs.get("Tolerance"):
                parts_d.append(str(attrs["Tolerance"]))
            if attrs.get("Voltage Rating"):
                parts_d.append(str(attrs["Voltage Rating"]))
            if dielectric:
                parts_d.append(dielectric)
            parts_d.append(pkg_norm)
            parts_d.append(cap_type or "电容")
            description = " ".join(parts_d)
    else:
        if not description:
            brief = []
            for k in (
                "Illumination Color",
                "Frequency",
                "Collector - Emitter Voltage VCEO",
                "Current - Collector(Ic)",
                "Output Voltage",
                "Output Current",
                "Voltage - DC Reverse(Vr)",
                "Current - Rectified",
                "Resistance",
                "Impedance @ Frequency",
                "Inductance",
            ):
                if attrs.get(k):
                    brief.append(str(attrs[k]))
            description = f"{mpn} {pkg_norm}" + (f" ({', '.join(brief[:3])})" if brief else "")

    return {
        "lcsc": lcsc,
        "mpn": mpn,
        "manufacturer": manufacturer,
        "category": category,
        "package": pkg_norm,
        "value_ohms": value_ohms,
        "value_farads": value_farads,
        "tolerance_pct": tolerance_pct,
        "voltage_v": voltage_v,
        "power_mw": power_mw,
        "dielectric": dielectric,
        "cap_type": cap_type,
        "esr_mohm": esr_mohm,
        "library": library,
        "description": description,
    }


def merge_csv_into_parts(
    csv_path: Path,
    base_parts: list[dict[str, Any]],
    *,
    library_filter: str = "all",
    include_lcsc: set[str] | None = None,
    preserve_seed: bool = True,
) -> tuple[list[dict[str, Any]], str]:
    raw_bytes = csv_path.read_bytes()
    csv_sha = hashlib.sha256(raw_bytes).hexdigest()
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(text.splitlines())

    by_lcsc: dict[str, dict[str, Any]] = {
        str(p["lcsc"]).strip().upper(): dict(p) for p in base_parts
    }
    include_norm = {c.strip().upper() for c in include_lcsc} if include_lcsc else None

    for row in reader:
        part = _row_to_part(row)
        if part is None:
            continue
        lcsc = part["lcsc"]
        is_forced = include_norm is not None and lcsc in include_norm
        if library_filter == "basic" and part["library"] != "basic" and not is_forced:
            continue
        if preserve_seed and lcsc in by_lcsc:
            continue
        by_lcsc[lcsc] = part

    merged = sorted(by_lcsc.values(), key=lambda p: (p["category"], p["package"], int(p["lcsc"][1:])))
    return merged, csv_sha


def write_sqlite_snapshot(
    parts: list[dict[str, Any]],
    out_path: Path,
    *,
    source_name: str,
    source_sha256: str,
    built_at: str,
    schema_version: str = "1.1",
    disclaimer: str = "",
) -> dict[str, str]:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.exists():
        out_path.unlink()
    conn = sqlite3.connect(out_path)
    try:
        create_schema(conn)
        for p in parts:
            conn.execute(
                """
                INSERT INTO parts (
                    lcsc, mpn, manufacturer, category, package,
                    value_ohms, value_farads, tolerance_pct, voltage_v,
                    power_mw, dielectric, cap_type, esr_mohm, library, description
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(p["lcsc"]).strip().upper(),
                    str(p["mpn"]),
                    p.get("manufacturer"),
                    str(p["category"]).lower(),
                    str(p["package"]).upper(),
                    p.get("value_ohms"),
                    p.get("value_farads"),
                    p.get("tolerance_pct"),
                    p.get("voltage_v"),
                    p.get("power_mw"),
                    p.get("dielectric"),
                    p.get("cap_type"),
                    p.get("esr_mohm"),
                    str(p["library"]).lower(),
                    p.get("description", ""),
                ),
            )
        meta = {
            "schema_version": schema_version,
            "built_at": built_at,
            "source_name": source_name,
            "source_sha256": source_sha256,
            "part_count": str(len(parts)),
            "basic_count": str(sum(1 for p in parts if str(p["library"]).lower() == "basic")),
            "extended_count": str(sum(1 for p in parts if str(p["library"]).lower() == "extended")),
            "disclaimer": disclaimer,
        }
        conn.executemany("INSERT INTO metadata (key, value) VALUES (?, ?)", list(meta.items()))
        conn.execute(
            """
            INSERT INTO catalog_meta (
                source_name, built_at, part_count, basic_count,
                extended_count, source_sha256, schema_version, disclaimer
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                meta["source_name"],
                meta["built_at"],
                int(meta["part_count"]),
                int(meta["basic_count"]),
                int(meta["extended_count"]),
                meta["source_sha256"],
                meta["schema_version"],
                meta["disclaimer"],
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return meta


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="合并官方/jlcparts CSV 到 JLC FabGate 离线 SQLite 快照")
    parser.add_argument("csv_file", type=Path, help="输入的嘉立创官方或 CDFER/jlcparts CSV 文件")
    parser.add_argument("--base-seed", type=Path, default=DEFAULT_SEED, help="基础种子 JSON（可选）")
    parser.add_argument("--no-base-seed", action="store_true", help="忽略基础种子 JSON，仅从 CSV 构建")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="输出 SQLite 快照路径")
    parser.add_argument("--write-seed", type=Path, help="可选：同时导出合并后的种子 JSON 文件")
    parser.add_argument("--library-filter", choices=["all", "basic"], default="all", help="导入全部或仅基础库（basic）")
    parser.add_argument("--include-lcsc", help="逗号分隔的额外强制包含料号列表（如 C7593,C8734）")
    parser.add_argument("--no-preserve-seed", action="store_true", help="允许 CSV 覆盖基础种子中的同料号条目")
    parser.add_argument("--source-name", help="自定义来源标识（默认使用 CSV 文件名）")
    parser.add_argument("--built-at", help="构建日期（YYYY-MM-DD，默认当天 UTC）")
    args = parser.parse_args()

    if not args.csv_file.exists():
        print(f"错误：CSV 文件不存在：{args.csv_file}", file=sys.stderr)
        return 1

    base_parts: list[dict[str, Any]] = []
    disclaimer = (
        "本离线快照基于 curated 种子与外部 CSV 合并构建；国内贴片库归属可能随库存动态变化，"
        "下单前请以嘉立创国内 SMT 下单页为准，亦可通过 --override 传入自定义校准 CSV/JSON。"
    )
    if not args.no_base_seed and args.base_seed and args.base_seed.exists():
        seed_obj = json.loads(args.base_seed.read_text(encoding="utf-8"))
        base_parts = list(seed_obj.get("parts") or [])
        if seed_obj.get("disclaimer"):
            disclaimer = str(seed_obj["disclaimer"])

    include_set = (
        {x.strip().upper() for x in args.include_lcsc.split(",") if x.strip()}
        if args.include_lcsc
        else None
    )
    merged, csv_sha = merge_csv_into_parts(
        args.csv_file,
        base_parts,
        library_filter=args.library_filter,
        include_lcsc=include_set,
        preserve_seed=not args.no_preserve_seed,
    )
    built_at = args.built_at or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    source_name = args.source_name or f"csv-import:{args.csv_file.name}"

    if args.write_seed:
        seed_out = {
            "schema_version": "1.1",
            "source_name": source_name,
            "verified_date": built_at,
            "upstream_csv_sha256": csv_sha,
            "disclaimer": disclaimer,
            "parts": merged,
        }
        args.write_seed.parent.mkdir(parents=True, exist_ok=True)
        args.write_seed.write_text(json.dumps(seed_out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    out_sha_src = csv_sha if not args.write_seed else hashlib.sha256(args.write_seed.read_bytes()).hexdigest()
    meta = write_sqlite_snapshot(
        merged,
        args.out,
        source_name=source_name,
        source_sha256=out_sha_src,
        built_at=built_at,
        schema_version="1.1",
        disclaimer=disclaimer,
    )
    print(json.dumps({"output": str(args.out), "sqlite_size_bytes": args.out.stat().st_size, "metadata": meta}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
