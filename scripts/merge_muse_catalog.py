"""Reproducible merge script for Muse CN catalog audit (C.json) and expansion (D.json).

Zero third-party dependencies (stdlib `json` + `argparse` + `pathlib`).
Applies verified CN library/spec corrections, tags pending-login parts without deleting them,
normalizes & appends net-new verified CN extended parts, and keeps output deterministic.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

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


def _norm_float(val: Any) -> float | None:
    if val is None:
        return None
    return float(val)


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
        lcsc = str(item["lcsc"]).strip().upper()
        item["lcsc"] = lcsc
        item["category"] = str(item["category"]).strip().lower()
        item["package"] = str(item["package"]).strip().upper()
        item["library"] = str(item["library"]).strip().lower()
        by_lcsc[lcsc] = item

    d_map: dict[str, dict[str, Any]] = {
        str(r["lcsc"]).strip().upper(): r for r in d_data["records"]
    }

    fixed_count = 0
    unverified_marked: list[str] = []
    verified_marked = 0

    for entry in c_data["existing_audit"]:
        lcsc = str(entry["lcsc"]).strip().upper()
        if lcsc not in by_lcsc:
            continue
        part = by_lcsc[lcsc]
        status = entry.get("status")
        checked = entry.get("checked_date") or verified_date
        src_url = entry.get("source_url") or ""

        if status == "unverified":
            part["cn_verified_status"] = "pending_login"
            part["checked_date"] = checked
            unverified_marked.append(lcsc)
            continue

        if status == "verified":
            part["cn_verified_status"] = "verified"
            part["checked_date"] = checked
            if src_url:
                part["source_url"] = src_url
            verified_marked += 1

        # Apply verified CN corrections explicitly called out in Plan v4.1 Stage 11
        if lcsc == "C82942":
            part["library"] = "extended"
            part["manufacturer"] = "MICRONE(南京微盟)"
            fixed_count += 1
        elif lcsc == "C7171":
            d_rec = d_map.get("C7171") or {}
            part["mpn"] = str(d_rec.get("mpn") or "TAJA106K016RNJ")
            part["manufacturer"] = str(d_rec.get("manufacturer") or "Kyocera AVX")
            part["category"] = "capacitor"
            part["package"] = str(d_rec.get("package") or "CASE-A-3216-18(mm)").upper()
            part["value_farads"] = _norm_float(d_rec.get("value_farads", 1e-05))
            part["tolerance_pct"] = _norm_float(d_rec.get("tolerance_pct", 10.0))
            part["voltage_v"] = _norm_float(d_rec.get("voltage_v", 16.0))
            part["power_mw"] = None
            part["dielectric"] = "TANTALUM"
            part["cap_type"] = "TANTALUM"
            part["esr_mohm"] = _norm_float(d_rec.get("esr_mohm", 3000.0))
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
        if lcsc in by_lcsc:
            # Verify zero unaddressed library conflicts with C.json corrections
            if by_lcsc[lcsc]["library"] != str(rec["library"]).strip().lower():
                raise ValueError(
                    f"未处理的库别冲突：{lcsc} seed={by_lcsc[lcsc]['library']} vs D={rec['library']}"
                )
            continue
        cat = str(rec["category"]).strip().lower()
        if cat not in ALLOWED_CATEGORIES:
            raise ValueError(f"非法器件分类：{lcsc} category={cat}")
        lib = str(rec["library"]).strip().lower()
        if lib not in ("basic", "extended"):
            raise ValueError(f"非法库别：{lcsc} library={lib}")
        if cat == "resistor" and rec.get("value_ohms") is None:
            raise ValueError(f"电阻缺少 value_ohms：{lcsc}")
        if cat == "capacitor" and rec.get("value_farads") is None:
            raise ValueError(f"电容缺少 value_farads：{lcsc}")

        src_url = str(rec.get("source_url") or "").strip()
        cn_status = "verified" if src_url else "pending_source"
        new_part: dict[str, Any] = {
            "lcsc": lcsc,
            "mpn": str(rec["mpn"]),
            "manufacturer": rec.get("manufacturer"),
            "category": cat,
            "package": str(rec["package"]).strip().upper(),
            "value_ohms": _norm_float(rec.get("value_ohms")),
            "value_farads": _norm_float(rec.get("value_farads")),
            "tolerance_pct": _norm_float(rec.get("tolerance_pct")),
            "voltage_v": _norm_float(rec.get("voltage_v")),
            "power_mw": _norm_float(rec.get("power_mw")),
            "dielectric": rec.get("dielectric"),
            "cap_type": rec.get("cap_type"),
            "esr_mohm": _norm_float(rec.get("esr_mohm")),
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
    args.out_seed.write_text(payload, encoding="utf-8")
    stats["out_seed"] = str(args.out_seed)
    stats["out_seed_sha256"] = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
