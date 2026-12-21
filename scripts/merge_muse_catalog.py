"""Reproducible merge script for Muse CN catalog audit/expansion (v1 C.json+D.json & v2 catalog_1000.json).

Zero third-party dependencies (stdlib `json` + `argparse` + `pathlib` + `re` + `urllib.parse`).
Applies verified CN library/spec corrections, tags pending-login parts without deleting them,
deterministically parses physical R/C parameters from Muse v2 text fields (strictly leaving
missing/ambiguous values as None), canonicalizes domestic `szlcsc.com` URLs, rejects non-domestic
domains, protects pending_login/pending_source records from being overwritten, and writes pure LF JSON.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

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
    "ic_opamp",
    "ic_logic",
    "ic_memory",
    "other_ic",
    "optoisolators",
    "buzzer",
    "fuse",
    "connector",
    "connector_tht",
    "switch",
}

_LCSC_RE = re.compile(r"^C\d+$")
_ALLOWED_C_STATUSES = {"verified", "unverified", "pending_login", "pending_source"}
_ALLOWED_FRESHNESS = {"fresh_<=6mo", "stale_or_unknown_crawl", "unknown_crawl_date"}
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_SZLCSC_TRACKING_PARAMS = frozenset({"spm", "lcsc_vid", "jlc_vid", "fromzone", "from", "ref"})
_SO_SZLCSC_KEEP_PARAMS = frozenset({"k", "page", "c"})
_LIST_SZLCSC_KEEP_PARAMS = frozenset({"page"})

# Pure deterministic physical-parameter regexes (strictly zero guessing).
_RES_UNIT_REQUIRED_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(mΩ|Ω|kΩ|KΩ|MΩ|mR|R|r|k|K|M|mohm|ohm|kohm|Mohm)$")
_RES_R_CODE_RE = re.compile(r"^(\d+)([rRkKM])(\d+)$")
_CAP_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([pnuµμm]?F)$")
_TOL_PCT_RE = re.compile(r"^(?:±|\+/-)\s*(\d+(?:\.\d+)?)\s*%$")
_VOLT_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(mV|V|kV|KV)$")
_POWER_RE = re.compile(
    r"(?:功率\s*|(?<![A-Za-z0-9.]))(\d+/\d+|\d+(?:\.\d+)?)\s*(mW|W)(?![A-Za-z0-9])"
)
_POWER_ANY_UNIT_RE = re.compile(r"(?<![A-Za-z])\d+\s*(?:mW|W)(?![A-Za-z0-9])")
_POWER_CHAIN_BEFORE_RE = re.compile(r"(?:\d+(?:\.\d+)?\s*(?:mW|W)?\s*/\s*)$")
_POWER_CHAIN_AFTER_RE = re.compile(r"^\s*/\s*\d+")
_DIELECTRIC_RE = re.compile(
    r"(?<![A-Za-z0-9])(C0G|NP0|X7R|X5R|X6S|Y5V|Z5U)(?![A-Za-z0-9])",
    re.IGNORECASE,
)


def _is_cn_szlcsc_host(host: str) -> bool:
    h = host.strip().lower().rstrip(".")
    return h == "szlcsc.com" or h.endswith(".szlcsc.com")


def canonicalize_szlcsc_url(raw: Any, lcsc: str, *, required: bool = False) -> str:
    """Validate domestic szlcsc.com URL, re-encode query params cleanly, and strip tracking params."""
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
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"{lcsc} 存在非法 source_url：{raw!r}（仅允许 http(s):// URL）")
    if any(ch.isspace() for ch in parsed.scheme + parsed.netloc + parsed.path):
        raise ValueError(f"{lcsc} source_url 协议/域名/路径包含非法空白字符：{raw!r}")
    host = (parsed.hostname or "").lower()
    if not _is_cn_szlcsc_host(host):
        raise ValueError(f"{lcsc} 拒绝非国内站域名 URL：{url!r}（仅允许 szlcsc.com 及子域名）")
    # Preserve valid https:// (upgrade http:// on szlcsc.com to https://).
    scheme = "https"
    raw_params = parse_qsl(parsed.query, keep_blank_values=False)
    if host == "so.szlcsc.com":
        kept = [(k, v) for k, v in raw_params if k.lower() in _SO_SZLCSC_KEEP_PARAMS]
    elif host == "list.szlcsc.com":
        kept = [(k, v) for k, v in raw_params if k.lower() in _LIST_SZLCSC_KEEP_PARAMS]
    elif host == "item.szlcsc.com":
        kept = [(k, v) for k, v in raw_params if k.lower() not in _SZLCSC_TRACKING_PARAMS]
    else:
        kept = [(k, v) for k, v in raw_params if k.lower() not in _SZLCSC_TRACKING_PARAMS]
    query = urlencode(kept, doseq=True)
    canon = urlunparse((scheme, parsed.netloc.lower(), parsed.path, parsed.params, query, ""))
    return _validate_http_url(canon, lcsc, required=required)


def normalize_crawl_date(raw: Any) -> str | None:
    """Accept strict ISO YYYY-MM-DD calendar date; normalize 'unknown'/empty/invalid to None."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or not _ISO_DATE_RE.fullmatch(text):
        return None
    try:
        dt.date.fromisoformat(text)
    except ValueError:
        return None
    return text


def normalize_freshness(raw: Any, lcsc: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError(f"{lcsc} 字段 freshness 必须是字符串或 null：{raw!r}")
    val = raw.strip()
    if not val:
        return None
    if val not in _ALLOWED_FRESHNESS:
        raise ValueError(f"{lcsc} 非法 freshness 值：{raw!r}（允许：{sorted(_ALLOWED_FRESHNESS)}）")
    return val


def parse_resistance_ohms(text: Any) -> float | None:
    """Deterministically parse single resistance value text (e.g. '1kΩ', '4.7kΩ', '0R', '10mΩ')."""
    if not isinstance(text, str):
        return None
    s = text.strip()
    if not s:
        return None
    m_code = _RES_R_CODE_RE.fullmatch(s)
    if m_code:
        whole, unit, frac = m_code.groups()
        mult = {"r": 1.0, "R": 1.0, "k": 1e3, "K": 1e3, "M": 1e6}[unit]
        return float(f"{whole}.{frac}") * mult
    m = _RES_UNIT_REQUIRED_RE.fullmatch(s)
    if not m:
        return None
    num_s, unit = m.groups()
    mult_map = {
        "mΩ": 1e-3,
        "mR": 1e-3,
        "mohm": 1e-3,
        "Ω": 1.0,
        "R": 1.0,
        "r": 1.0,
        "ohm": 1.0,
        "kΩ": 1e3,
        "KΩ": 1e3,
        "k": 1e3,
        "K": 1e3,
        "kohm": 1e3,
        "MΩ": 1e6,
        "M": 1e6,
        "Mohm": 1e6,
    }
    val = float(num_s) * mult_map[unit]
    return val if (math.isfinite(val) and val >= 0.0) else None


def parse_capacitance_farads(text: Any) -> float | None:
    """Deterministically parse single capacitance value text (e.g. '100nF', '22uF', '10pF')."""
    if not isinstance(text, str):
        return None
    s = text.strip()
    if not s:
        return None
    m = _CAP_RE.fullmatch(s)
    if not m:
        return None
    num_s, unit = m.groups()
    mult_map = {
        "pF": 1e-12,
        "nF": 1e-9,
        "uF": 1e-6,
        "µF": 1e-6,
        "μF": 1e-6,
        "mF": 1e-3,
        "F": 1.0,
    }
    val = float(num_s) * mult_map[unit]
    return val if (math.isfinite(val) and val > 0.0) else None


def parse_tolerance_pct(text: Any) -> float | None:
    """Deterministically parse symmetric percentage tolerance (e.g. '±1%', '±5%'); reject asymmetric."""
    if not isinstance(text, str):
        return None
    s = text.strip()
    if not s:
        return None
    m = _TOL_PCT_RE.fullmatch(s)
    if not m:
        return None
    val = float(m.group(1))
    return val if (math.isfinite(val) and val >= 0.0) else None


def parse_voltage_v(text: Any) -> float | None:
    """Deterministically parse rated voltage text (e.g. '50V', '6.3V', '1kV')."""
    if not isinstance(text, str):
        return None
    s = text.strip()
    if not s:
        return None
    m = _VOLT_RE.fullmatch(s)
    if not m:
        return None
    num_s, unit = m.groups()
    mult = {"mV": 1e-3, "V": 1.0, "kV": 1e3, "KV": 1e3}[unit]
    val = float(num_s) * mult
    return val if (math.isfinite(val) and val > 0.0) else None


def parse_power_mw(text: Any) -> float | None:
    """Deterministically parse resistor power rating in mW (e.g. '功率100mW', '1/8W', '0.25W').

    Distinguishes fractional ratings (`1/10W`, `1/4W`) from slash-separated multi-candidate
    expressions (`1/10W/1/4W`, `100mW/250mW`, `1/10/1/4W`), returning None whenever any
    unconsumed or ambiguous power candidate is present.
    """
    if not isinstance(text, str) or not text.strip():
        return None
    matches = list(_POWER_RE.finditer(text))
    if not matches:
        return None
    # Any extra unconsumed `<digits>W/mW` token (e.g. trailing `/1/4W`) invalidates the parse.
    all_unit_matches = list(_POWER_ANY_UNIT_RE.finditer(text))
    if len(all_unit_matches) != len(matches):
        return None
    found: set[float] = set()
    for m in matches:
        prefix = text[: m.start(1)]
        suffix = text[m.end(2) :]
        if _POWER_CHAIN_BEFORE_RE.search(prefix) or _POWER_CHAIN_AFTER_RE.match(suffix):
            return None
        raw_num, unit = m.groups()
        if "/" in raw_num:
            num_s, den_s = raw_num.split("/", 1)
            num_v = float(num_s)
            den_v = float(den_s)
            if den_v <= 0.0 or num_v <= 0.0:
                return None
            base = num_v / den_v
        else:
            base = float(raw_num)
            if base <= 0.0:
                return None
        mw = base * 1000.0 if unit == "W" else base
        if math.isfinite(mw) and mw > 0.0:
            found.add(round(mw, 6))
    return next(iter(found)) if len(found) == 1 else None


def parse_dielectric(text: Any) -> str | None:
    """Deterministically extract MLCC dielectric class (C0G/NP0/X7R/X5R/X6S/Y5V/Z5U)."""
    if not isinstance(text, str) or not text.strip():
        return None
    found = {m.group(1).upper() for m in _DIELECTRIC_RE.finditer(text)}
    return next(iter(found)) if len(found) == 1 else None


def parse_cap_type(text: Any) -> str | None:
    """Deterministically classify capacitor chemistry (MLCC / TANTALUM / ELECTROLYTIC)."""
    if not isinstance(text, str) or not text.strip():
        return None
    upper = text.upper()
    hits: set[str] = set()
    if "MLCC" in upper:
        hits.add("MLCC")
    if "钽电容" in text or "TANTALUM" in upper:
        hits.add("TANTALUM")
    if "电解电容" in text or "铝电解" in text or "ELECTROLYTIC" in upper:
        hits.add("ELECTROLYTIC")
    return next(iter(hits)) if len(hits) == 1 else None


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
        if str(item.get("cn_verified_status") or "").strip().lower() == "verified" and str(item.get("source_url") or "").strip():
            item["source_url"] = canonicalize_szlcsc_url(item["source_url"], lcsc, required=True)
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


def merge_muse_v2_catalog(
    seed_data: dict[str, Any],
    v2_data: dict[str, Any],
    *,
    verified_date: str = "2026-12-20",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Safely merge Muse v2 domestic `szlcsc.com` catalog (`catalog_1000.json`) into seed data."""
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
        if str(item.get("cn_verified_status") or "").strip().lower() == "verified" and str(item.get("source_url") or "").strip():
            item["source_url"] = canonicalize_szlcsc_url(item["source_url"], lcsc, required=True)
        by_lcsc[lcsc] = item

    records = v2_data.get("records")
    if not isinstance(records, list):
        raise ValueError("Muse v2 JSON 缺少 records 数组")

    v2_map: dict[str, dict[str, Any]] = {}
    for r in records:
        if not isinstance(r, dict):
            raise ValueError(f"Muse v2 records 存在非对象条目：{r!r}")
        lcsc = _validate_lcsc(r.get("lcsc"), "Muse v2")
        if lcsc in v2_map:
            raise ValueError(f"Muse v2 存在重复立创编号：{lcsc}")
        v2_map[lcsc] = r

    # Pre-check zero library conflicts across ALL overlapping parts before mutating.
    conflicts: list[str] = []
    for lcsc, rec in sorted(v2_map.items()):
        lib = str(rec.get("library") or "").strip().lower()
        if lib not in ("basic", "extended"):
            raise ValueError(f"Muse v2 非法库别：{lcsc} library={rec.get('library')!r}")
        if lcsc in by_lcsc and by_lcsc[lcsc]["library"] != lib:
            conflicts.append(f"{lcsc}: seed={by_lcsc[lcsc]['library']} vs v2={lib}")
    if conflicts:
        raise ValueError(f"Muse v2 与现有 seed 存在 {len(conflicts)} 处库别冲突：{conflicts[:10]}")

    overlap_count = 0
    upgraded_untagged = 0
    enriched_existing_verified = 0
    protected_pending: list[str] = []
    skipped_no_url: list[str] = []
    added_count = 0
    added_basic = 0
    added_extended = 0
    new_res_total = 0
    new_res_parsed_value = 0
    new_res_parsed_power = 0
    new_cap_total = 0
    new_cap_parsed_value = 0
    new_cap_parsed_diel = 0
    new_cap_parsed_type = 0
    urls_canonicalized = 0

    for lcsc, rec in sorted(v2_map.items()):
        cat = str(rec.get("category") or "").strip().lower()
        if cat not in ALLOWED_CATEGORIES:
            raise ValueError(f"Muse v2 非法器件分类：{lcsc} category={cat!r}")
        lib = str(rec.get("library") or "").strip().lower()
        if lib not in ("basic", "extended"):
            raise ValueError(f"Muse v2 非法库别：{lcsc} library={lib!r}")
        mpn = _validate_non_empty_str(rec.get("mpn"), "mpn", lcsc)
        pkg = _validate_non_empty_str(rec.get("package"), "package", lcsc).upper()
        freshness = normalize_freshness(rec.get("freshness"), lcsc)
        crawl_date = normalize_crawl_date(rec.get("page_crawl_date"))
        checked = str(rec.get("checked_date") or verified_date).strip() or verified_date
        raw_url = rec.get("source_url")
        raw_url_str = raw_url.strip() if isinstance(raw_url, str) else ("" if raw_url is None else str(raw_url))

        if not raw_url_str:
            skipped_no_url.append(lcsc)
            if lcsc in by_lcsc:
                overlap_count += 1
                st_existing = str(by_lcsc[lcsc].get("cn_verified_status") or "").strip().lower()
                if st_existing in ("pending_login", "pending_source"):
                    protected_pending.append(lcsc)
                # Strictly skip overwriting status/URL/metadata for URL-less records (e.g. C60490/C6637747/C82868).
                continue
            raise ValueError(f"Muse v2 净增记录缺少合法国内站 source_url：{lcsc}")

        canon_url = canonicalize_szlcsc_url(raw_url_str, lcsc, required=True)
        if canon_url != raw_url_str:
            urls_canonicalized += 1

        if lcsc in by_lcsc:
            overlap_count += 1
            existing = by_lcsc[lcsc]
            st_raw = existing.get("cn_verified_status")
            st = str(st_raw).strip().lower() if st_raw is not None and str(st_raw).strip() else None

            if st is None:
                existing["cn_verified_status"] = "verified"
                existing["source_url"] = canon_url
                existing["checked_date"] = checked
                if freshness is not None:
                    existing["freshness"] = freshness
                if crawl_date is not None:
                    existing["page_crawl_date"] = crawl_date
                upgraded_untagged += 1
            elif st in ("pending_login", "pending_source"):
                # Never overwrite pending status or existing source_url; only fill missing freshness metadata.
                protected_pending.append(lcsc)
                if not existing.get("freshness") and freshness is not None:
                    existing["freshness"] = freshness
                if not existing.get("page_crawl_date") and crawl_date is not None:
                    existing["page_crawl_date"] = crawl_date
            elif st == "verified":
                # Keep existing verified status & valid URL intact; only fill missing freshness/crawl metadata.
                if not existing.get("source_url"):
                    existing["source_url"] = canon_url
                if not existing.get("checked_date") and not existing.get("verified_date"):
                    existing["checked_date"] = checked
                if not existing.get("freshness") and freshness is not None:
                    existing["freshness"] = freshness
                if not existing.get("page_crawl_date") and crawl_date is not None:
                    existing["page_crawl_date"] = crawl_date
                enriched_existing_verified += 1
            else:
                raise ValueError(f"seed 存在未知 cn_verified_status：{lcsc} status={st_raw!r}")
            continue

        # Net-new domestic record: deterministically parse R/C parameters (strictly None if missing/ambiguous).
        desc_text = str(rec.get("description") or "").strip()
        excerpt_text = str(rec.get("verbatim_excerpt") or "").strip()
        combined_text = f"{desc_text} {excerpt_text}".strip()

        val_ohms = _norm_float(rec.get("value_ohms"), "value_ohms", lcsc, positive=False)
        val_farads = _norm_float(rec.get("value_farads"), "value_farads", lcsc, positive=True)
        tol_pct = _norm_float(rec.get("tolerance_pct"), "tolerance_pct", lcsc, positive=False)
        volt_v = _norm_float(rec.get("voltage_v"), "voltage_v", lcsc, positive=True)
        pwr_mw = _norm_float(rec.get("power_mw"), "power_mw", lcsc, positive=True)
        esr_mohm = _norm_float(rec.get("esr_mohm"), "esr_mohm", lcsc, positive=False)
        dielectric = str(rec["dielectric"]).strip().upper() if rec.get("dielectric") else None
        cap_type = str(rec["cap_type"]).strip().upper() if rec.get("cap_type") else None

        if cat == "resistor":
            new_res_total += 1
            if val_ohms is None:
                val_ohms = parse_resistance_ohms(rec.get("value_text"))
            if tol_pct is None:
                tol_pct = parse_tolerance_pct(rec.get("tolerance_text"))
            if volt_v is None:
                volt_v = parse_voltage_v(rec.get("voltage_text"))
            if pwr_mw is None:
                pwr_mw = parse_power_mw(desc_text) or parse_power_mw(excerpt_text)
            if val_ohms is not None:
                new_res_parsed_value += 1
            if pwr_mw is not None:
                new_res_parsed_power += 1
        elif cat == "capacitor":
            new_cap_total += 1
            if val_farads is None:
                val_farads = parse_capacitance_farads(rec.get("value_text"))
            if tol_pct is None:
                tol_pct = parse_tolerance_pct(rec.get("tolerance_text"))
            if volt_v is None:
                volt_v = parse_voltage_v(rec.get("voltage_text"))
            if dielectric is None:
                dielectric = parse_dielectric(desc_text) or parse_dielectric(excerpt_text)
            if cap_type is None:
                cap_type = parse_cap_type(desc_text) or parse_cap_type(combined_text)
            if val_farads is not None:
                new_cap_parsed_value += 1
            if dielectric is not None:
                new_cap_parsed_diel += 1
            if cap_type is not None:
                new_cap_parsed_type += 1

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
            "dielectric": dielectric,
            "cap_type": cap_type,
            "esr_mohm": esr_mohm,
            "library": lib,
            "description": desc_text,
            "cn_verified_status": "verified",
            "source_url": canon_url,
            "checked_date": checked,
            "freshness": freshness,
            "page_crawl_date": crawl_date,
        }
        by_lcsc[lcsc] = new_part
        added_count += 1
        if lib == "basic":
            added_basic += 1
        else:
            added_extended += 1

    # Stable numeric LCSC ascending sort for clean deterministic diffs.
    merged_parts = sorted(by_lcsc.values(), key=lambda p: int(p["lcsc"][1:]))
    basic_cnt = sum(1 for p in merged_parts if p["library"] == "basic")
    ext_cnt = sum(1 for p in merged_parts if p["library"] == "extended")
    verified_cnt = sum(1 for p in merged_parts if p.get("cn_verified_status") == "verified")
    pending_login_cnt = sum(1 for p in merged_parts if p.get("cn_verified_status") == "pending_login")
    pending_source_cnt = sum(1 for p in merged_parts if p.get("cn_verified_status") == "pending_source")
    untagged_cnt = sum(1 for p in merged_parts if p.get("cn_verified_status") is None)
    fresh_cnt = sum(
        1 for p in merged_parts if p.get("cn_verified_status") == "verified" and p.get("freshness") == "fresh_<=6mo"
    )
    stale_cnt = sum(1 for p in merged_parts if p.get("freshness") == "stale_or_unknown_crawl")
    unknown_crawl_cnt = sum(1 for p in merged_parts if p.get("freshness") == "unknown_crawl_date")

    out_seed = {
        "schema_version": "1.3",
        "source_name": "jlc-fabgate-curated-cn-v4.2-muse-v2-2026-12-20",
        "verified_date": verified_date,
        "upstream_csv_sha256": seed_data.get("upstream_csv_sha256", ""),
        "disclaimer": (
            f"本离线快照共 {len(merged_parts)} 颗高频料（{basic_cnt} 基础 / {ext_cnt} 扩展），"
            f"在 v4.1 488 料基线上经 Muse v2 纯国内站（szlcsc.com）实采 catalog_1000.json 零冲突扩充（净增 {added_count} 颗，"
            f"为 {upgraded_untagged} 颗旧料补充 szlcsc.com 来源，保留 {pending_login_cnt} 颗 pending_login 与 {pending_source_cnt} 颗 pending_source 待核实状态）。"
            f"证据分层：verified={verified_cnt}（fresh_<=6mo={fresh_cnt} / stale_or_unknown_crawl={stale_cnt} / unknown_crawl_date={unknown_crawl_cnt}），"
            f"未标注国内来源旧料={untagged_cnt}。抓取日期陈旧或缺失的记录建议下单前在立创商城页二次确认库别与参数，亦可通过 --override 更新。"
        ),
        "parts": merged_parts,
    }
    stats = {
        "mode": "v2",
        "total_parts": len(merged_parts),
        "basic_count": basic_cnt,
        "extended_count": ext_cnt,
        "verified_count": verified_cnt,
        "legacy_untagged_count": untagged_cnt,
        "pending_login_count": pending_login_cnt,
        "pending_source_count": pending_source_cnt,
        "fresh_verified_count": fresh_cnt,
        "stale_crawl_count": stale_cnt,
        "unknown_crawl_count": unknown_crawl_cnt,
        "v2_overlap_count": overlap_count,
        "v2_library_conflicts": 0,
        "v2_upgraded_untagged": upgraded_untagged,
        "v2_enriched_existing_verified": enriched_existing_verified,
        "v2_protected_pending": sorted(protected_pending),
        "v2_skipped_no_url": sorted(skipped_no_url),
        "v2_net_new_added": added_count,
        "v2_net_new_basic": added_basic,
        "v2_net_new_extended": added_extended,
        "v2_urls_canonicalized": urls_canonicalized,
        "v2_new_resistors": new_res_total,
        "v2_new_resistors_parsed_value": new_res_parsed_value,
        "v2_new_resistors_parsed_power": new_res_parsed_power,
        "v2_new_capacitors": new_cap_total,
        "v2_new_capacitors_parsed_value": new_cap_parsed_value,
        "v2_new_capacitors_parsed_dielectric": new_cap_parsed_diel,
        "v2_new_capacitors_parsed_cap_type": new_cap_parsed_type,
    }
    return out_seed, stats


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="将 Muse v1 (C+D) 或 v2 (catalog_1000.json) 合入 catalog_seed_cn.json")
    parser.add_argument("--seed", type=Path, default=DEFAULT_SEED, help="输入种子 JSON 路径")
    parser.add_argument("--c-json", type=Path, default=None, help="Muse v1 C.json 路径")
    parser.add_argument("--d-json", type=Path, default=None, help="Muse v1 D.json 路径")
    parser.add_argument("--v2", type=Path, default=None, help="Muse v2 catalog_1000.json 路径")
    parser.add_argument("--out-seed", type=Path, default=DEFAULT_SEED, help="输出种子 JSON 路径")
    parser.add_argument("--verified-date", default="2026-12-20", help="核验日期 YYYY-MM-DD")
    args = parser.parse_args()

    has_v2 = args.v2 is not None
    has_v1 = args.c_json is not None or args.d_json is not None
    if has_v2 and has_v1:
        parser.error("--v2 与 --c-json/--d-json 互斥，请仅选择一种模式")
    if not has_v2 and (args.c_json is None or args.d_json is None):
        parser.error("请提供 --v2 <catalog_1000.json> 或同时提供 --c-json 与 --d-json")

    seed_data = json.loads(args.seed.read_text(encoding="utf-8"))
    if has_v2:
        v2_data = json.loads(args.v2.read_text(encoding="utf-8"))
        out_seed, stats = merge_muse_v2_catalog(seed_data, v2_data, verified_date=args.verified_date)
    else:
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
