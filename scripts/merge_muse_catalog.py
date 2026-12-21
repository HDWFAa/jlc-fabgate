"""Reproducible merge script for Muse CN catalog audit (C.json) and expansion (D.json).

Zero third-party dependencies (stdlib `json` + `argparse` + `pathlib`).
Applies verified CN library/spec corrections, tags pending-login parts without deleting them,
normalizes & appends net-new verified CN extended parts, and keeps output deterministic.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SEED = ROOT / "data" / "catalog_seed_cn.json"

ALLOWED_CATEGORIES = {
    "resistor",
    "resistor_array",
    "capacitor",
    "inductor",
    "bead",
    "diode",
    "led",
    "transistor",
    "mosfet",
    "crystal",
    "ic",
    "ic_ldo",
    "ic_dcdc",
    "ic_power",
    "ic_driver",
    "ic_mcu",
    "ic_analog",
    "ic_interface",
    "ic_sensor",
    "optoisolators",
    "fuse",
    "connector",
    "connector_tht",
    "switch",
}


_LCSC_RE = re.compile(r"^C\d+$")
_ALLOWED_C_STATUSES = {"verified", "unverified", "pending_login", "pending_source"}


def _validate_lcsc(raw: Any, source: str) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"{source} 存在非字符串立创编号：{raw!r}")
    lcsc = raw.strip().upper()
    if not _LCSC_RE.fullmatch(lcsc):
        raise ValueError(f"{source} 存在非法立创编号：{raw!r}（须符合 ^C\\d+$）")
    return lcsc


def _validate_non_empty_str(raw: Any, field: str, lcsc: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{lcsc} 字段 {field} 必须是非空字符串：{raw!r}")
    return raw.strip()


def _validate_http_url(raw: Any, lcsc: str, *, required: bool = False) -> str:
    if raw is None:
        url = ""
    elif isinstance(raw, str):
        url = raw.strip()
    else:
        raise ValueError(f"{lcsc} source_url 必须是字符串：{raw!r}")
    if not url:
        if required:
            raise ValueError(f"{lcsc} 标记为 verified 但缺少合法 http(s):// source_url")
        return ""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or any(ch.isspace() for ch in url):
        raise ValueError(f"{lcsc} 存在非法 source_url：{raw!r}（仅允许 http(s):// URL）")
    return url


def _norm_float(val: Any, field: str = "value", lcsc: str = "", *, positive: bool = False) -> float | None:
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{lcsc} 字段 {field} 必须是数值或 null：{val!r}")
    num = float(val)
    if not math.isfinite(num):
        raise ValueError(f"{lcsc} 字段 {field} 非有限数值：{val!r}")
    if positive and num <= 0.0:
        raise ValueError(f"{lcsc} 字段 {field} 必须大于 0：{val!r}")
    if not positive and num < 0.0:
        raise ValueError(f"{lcsc} 字段 {field} 必须非负：{val!r}")
    return num


def merge_muse_catalog(
    seed_data: dict[str, Any],
    c_data: dict[str, Any],
    d_data: dict[str, Any],
    *,
    verified_date: str = "2026-12-20",
) -> tuple[dict[str, Any], dict[str, Any]]:
    by_lcsc: dict[str, dict[str, Any]] = {}
    for p in seed_data["parts"]:
        item = dict(p)
        lcsc = _validate_lcsc(item.get("lcsc"), "seed")
        if lcsc in by_lcsc:
            raise ValueError(f"seed 存在重复立创编号：{lcsc}")
        item["lcsc"] = lcsc
        item["category"] = str(item["category"]).strip().lower()
        item["package"] = _validate_non_empty_str(item.get("package"), "package", lcsc).upper()
        item["library"] = str(item["library"]).strip().lower()
        if item["library"] not in ("basic", "extended"):
            raise ValueError(f"seed 非法库别：{lcsc} library={item['library']!r}")
        by_lcsc[lcsc] = item

    d_map: dict[str, dict[str, Any]] = {}
    for r in d_data["records"]:
        lcsc = _validate_lcsc(r.get("lcsc"), "D.json")
        if lcsc in d_map:
            raise ValueError(f"D.json 存在重复立创编号：{lcsc}")
        d_map[lcsc] = r

    fixed_count = 0
    unverified_marked: list[str] = []
    verified_marked = 0
    seen_c_lcsc: set[str] = set()

    for entry in c_data["existing_audit"]:
        lcsc = _validate_lcsc(entry.get("lcsc"), "C.json")
        if lcsc in seen_c_lcsc:
            raise ValueError(f"C.json 存在重复立创编号：{lcsc}")
        seen_c_lcsc.add(lcsc)
        if lcsc not in by_lcsc:
            continue
        part = by_lcsc[lcsc]
        status = str(entry.get("status") or "").strip().lower()
        if status not in _ALLOWED_C_STATUSES:
            raise ValueError(f"C.json 存在非法 status：{lcsc} status={entry.get('status')!r}")
        checked = entry.get("checked_date") or verified_date
        src_url = _validate_http_url(entry.get("source_url"), lcsc, required=(status == "verified"))

        if status in ("unverified", "pending_login"):
            part["cn_verified_status"] = "pending_login"
            part["checked_date"] = checked
            if src_url:
                part["source_url"] = src_url
            unverified_marked.append(lcsc)
            continue
        if status == "pending_source":
            part["cn_verified_status"] = "pending_source"
            part["checked_date"] = checked
            unverified_marked.append(lcsc)
            continue

        if status == "verified":
            part["cn_verified_status"] = "verified"
            part["checked_date"] = checked
            part["source_url"] = src_url
            verified_marked += 1

        # Apply verified CN corrections explicitly called out in Plan v4.1 Stage 11
        if lcsc == "C82942":
            part["library"] = "extended"
            part["manufacturer"] = "MICRONE(南京微盟)"
            fixed_count += 1
        elif lcsc == "C7171":
            d_rec = d_map.get("C7171") or {}
            part["mpn"] = _validate_non_empty_str(d_rec.get("mpn") or "TAJA106K016RNJ", "mpn", lcsc)
            part["manufacturer"] = str(d_rec.get("manufacturer") or "Kyocera AVX")
            part["category"] = "capacitor"
            part["package"] = _validate_non_empty_str(d_rec.get("package") or "CASE-A-3216-18(mm)", "package", lcsc).upper()
            part["value_farads"] = _norm_float(d_rec.get("value_farads", 1e-05), "value_farads", lcsc, positive=True)
            part["tolerance_pct"] = _norm_float(d_rec.get("tolerance_pct", 10.0), "tolerance_pct", lcsc, positive=False)
            part["voltage_v"] = _norm_float(d_rec.get("voltage_v", 16.0), "voltage_v", lcsc, positive=True)
            part["power_mw"] = None
            part["dielectric"] = "TANTALUM"
            part["cap_type"] = "TANTALUM"
            part["esr_mohm"] = _norm_float(d_rec.get("esr_mohm", 3000.0), "esr_mohm", lcsc, positive=False)
            part["library"] = "basic"
            part["description"] = str(
                d_rec.get("description")
                or "10uF ±10% 16V 钽电容 CASE-A; ESR 3Ω@100kHz(立创国内站参数表); AMS1117输出候选"
            )
            fixed_count += 1
        elif lcsc == "C96446":
            part["library"] = "basic"
            fixed_count += 1
        elif lcsc == "C13585":
            part["library"] = "basic"
            fixed_count += 1
        elif lcsc == "C720477":
            part["library"] = "basic"
            part["manufacturer"] = "XUNPU(讯普)"
            part["description"] = "SMD,4x3mm 立贴轻触开关"
            fixed_count += 1
        elif lcsc == "C9002":
            upgrade_note = "国内页注：型号升级变更为 XL2EL89CSI-111YLC-12M"
            desc = str(part.get("description") or "")
            if upgrade_note not in desc:
                part["description"] = f"{desc}（12MHz/20pF；{upgrade_note}，下单前请确认是否接受升级型号）"

    added_count = 0
    for lcsc, rec in sorted(d_map.items()):
        cat = str(rec.get("category") or "").strip().lower()
        if cat not in ALLOWED_CATEGORIES:
            raise ValueError(f"非法器件分类：{lcsc} category={cat}")
        lib = str(rec.get("library") or "").strip().lower()
        if lib not in ("basic", "extended"):
            raise ValueError(f"非法库别：{lcsc} library={lib}")
        mpn = _validate_non_empty_str(rec.get("mpn"), "mpn", lcsc)
        pkg = _validate_non_empty_str(rec.get("package"), "package", lcsc).upper()
        val_ohms = _norm_float(rec.get("value_ohms"), "value_ohms", lcsc, positive=False)
        val_farads = _norm_float(rec.get("value_farads"), "value_farads", lcsc, positive=True)
        tol_pct = _norm_float(rec.get("tolerance_pct"), "tolerance_pct", lcsc, positive=False)
        volt_v = _norm_float(rec.get("voltage_v"), "voltage_v", lcsc, positive=True)
        pwr_mw = _norm_float(rec.get("power_mw"), "power_mw", lcsc, positive=True)
        esr_mohm = _norm_float(rec.get("esr_mohm"), "esr_mohm", lcsc, positive=False)
        src_url = _validate_http_url(rec.get("source_url"), lcsc, required=False)

        if cat == "resistor" and val_ohms is None:
            raise ValueError(f"电阻缺少 value_ohms：{lcsc}")
        if cat == "capacitor" and val_farads is None:
            raise ValueError(f"电容缺少 value_farads：{lcsc}")

        if lcsc in by_lcsc:
            # Verify zero unaddressed library conflicts with C.json corrections
            if by_lcsc[lcsc]["library"] != lib:
                raise ValueError(
                    f"未处理的库别冲突：{lcsc} seed={by_lcsc[lcsc]['library']} vs D={lib}"
                )
            continue

        cn_status = "verified" if src_url else "pending_source"
        new_part: dict[str, Any] = {
            "lcsc": lcsc,
            "mpn": mpn,
            "manufacturer": rec.get("manufacturer"),
            "category": cat,
            "package": pkg,
            "value_ohms": val_ohms,
            "value_farads": val_farads,
            "tolerance_pct": tol_pct,
            "voltage_v": volt_v,
            "power_mw": pwr_mw,
            "dielectric": rec.get("dielectric"),
            "cap_type": rec.get("cap_type"),
            "esr_mohm": esr_mohm,
            "library": lib,
            "description": str(rec.get("description") or ""),
            "cn_verified_status": cn_status,
            "source_url": src_url,
            "checked_date": str(rec.get("checked_date") or verified_date),
        }
        by_lcsc[lcsc] = new_part
        added_count += 1

    merged_parts = sorted(
        by_lcsc.values(),
        key=lambda p: (p["category"], p["package"], int(p["lcsc"][1:])),
    )
    basic_cnt = sum(1 for p in merged_parts if p["library"] == "basic")
    ext_cnt = sum(1 for p in merged_parts if p["library"] == "extended")

    out_seed = {
        "schema_version": "1.2",
        "source_name": "jlc-fabgate-curated-cn-v4.1-muse-2026-12-20",
        "verified_date": verified_date,
        "upstream_csv_sha256": seed_data.get("upstream_csv_sha256", ""),
        "disclaimer": (
            f"本离线快照共 {len(merged_parts)} 颗高频料（{basic_cnt} 基础 / {ext_cnt} 扩展），"
            "基于 v4.0 387 料基线经 Muse 2026-12-20 国内站（szlcsc.com）实采 C.json 纠偏（5 处库别反转 + C9002 升级注记）"
            "并增量合入 D.json 101 颗国内站实证扩展库构建；9 颗公开页未证实料号保留 cn_verified_status='pending_login' 待登录复核。"
            "国内贴片库归属可能随库存动态变化，下单前请以嘉立创国内 SMT 下单页为准，亦可通过 --override 或 scripts/import_catalog_csv.py 更新。"
        ),
        "parts": merged_parts,
    }
    stats = {
        "total_parts": len(merged_parts),
        "basic_count": basic_cnt,
        "extended_count": ext_cnt,
        "c_fixed_count": fixed_count,
        "c_verified_tagged": verified_marked,
        "c_pending_login": sorted(unverified_marked),
        "d_net_new_added": added_count,
    }
    return out_seed, stats


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="将 Muse C.json 纠偏与 D.json 扩充数据合入 catalog_seed_cn.json")
    parser.add_argument("--seed", type=Path, default=DEFAULT_SEED, help="输入种子 JSON 路径")
    parser.add_argument("--c-json", type=Path, required=True, help="Muse C.json 路径")
    parser.add_argument("--d-json", type=Path, required=True, help="Muse D.json 路径")
    parser.add_argument("--out-seed", type=Path, default=DEFAULT_SEED, help="输出种子 JSON 路径")
    parser.add_argument("--verified-date", default="2026-12-20", help="核验日期 YYYY-MM-DD")
    args = parser.parse_args()

    seed_data = json.loads(args.seed.read_text(encoding="utf-8"))
    c_data = json.loads(args.c_json.read_text(encoding="utf-8"))
    d_data = json.loads(args.d_json.read_text(encoding="utf-8"))

    out_seed, stats = merge_muse_catalog(seed_data, c_data, d_data, verified_date=args.verified_date)
    payload = json.dumps(out_seed, ensure_ascii=False, indent=2) + "\n"
    args.out_seed.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=args.out_seed.parent,
            prefix=f".{args.out_seed.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
        tmp_path.write_text(payload, encoding="utf-8", newline="\n")
        os.replace(tmp_path, args.out_seed)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
    stats["out_seed"] = str(args.out_seed)
    stats["out_seed_sha256"] = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
