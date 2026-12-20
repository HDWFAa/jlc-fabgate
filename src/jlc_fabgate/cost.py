"""Integer-fen SMT cost engine & BOM ledger.

Migrated from the v0.1.0 integer-fen arithmetic baseline and extended for v3.0:
- Strict integer fen (分) arithmetic, no float drift, no arbitrary ¥800 cap.
- Explicit SMD / THT / DNP / NON_BOM separation (THT never incurs ¥20 SMT feeder fee).
- Whole-part elimination accounting (partial replacement saves ¥0).
- Official dynamic differential-fee ("差价费") awareness: never blindly recommends
  switching an eco-eligible single-sided board to Standard SMT without actual quotes.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Counts:
    """Billing counts for unique fitted SMD parts: N total, E extended, K discounted."""

    n: int
    e: int
    k: int | None

    def __post_init__(self) -> None:
        if any(type(v) is not int for v in (self.n, self.e)):
            raise ValueError("N、E 必须为整数")
        if self.n <= 0 or not 0 <= self.e <= self.n:
            raise ValueError("需要 N > 0 且 0 ≤ E ≤ N")
        if self.k is not None and (type(self.k) is not int or not 0 <= self.k <= self.e):
            raise ValueError("K 必须是 0 至 E 的整数，未知时留空")


@dataclass(frozen=True)
class Rates:
    """SMT fee rates in integer fen."""

    version: str
    eco_start: int
    std_start: int
    eco_extended: int
    std_per_type: int
    eco_discounted: int
    std_discounted: int

    def __post_init__(self) -> None:
        if not isinstance(self.version, str) or not self.version.strip():
            raise ValueError("缺少费率版本")
        for key, amount in vars(self).items():
            if key != "version" and (type(amount) is not int or amount < 0):
                raise ValueError(f"{key} 应为非负整数分")


EXAMPLE = Rates("2026-cn-v4.1", 5000, 20000, 2000, 800, 500, 500)


def load_rates_meta(rules_path: Path | None = None) -> dict[str, Any]:
    """Load supplementary CN SMT rate breakdown metadata from data/rules_2026_cn.json."""
    if rules_path is None:
        rules_path = Path(__file__).resolve().parents[2] / "data" / "rules_2026_cn.json"
    data = json.loads(rules_path.read_text(encoding="utf-8"))
    return dict(data.get("smt_rates_cn_meta") or {})


def load_rates(rules_path: Path | None = None) -> Rates:
    """Load SMT rates from data/rules_2026_cn.json."""
    if rules_path is None:
        rules_path = Path(__file__).resolve().parents[2] / "data" / "rules_2026_cn.json"
    data = json.loads(rules_path.read_text(encoding="utf-8"))
    raw = data["smt_rates_cn_fen"]
    return Rates(
        version=str(raw["version"]),
        eco_start=int(raw["eco_start"]),
        std_start=int(raw["std_start"]),
        eco_extended=int(raw["eco_extended"]),
        std_per_type=int(raw["std_per_type"]),
        eco_discounted=int(raw["eco_discounted"]),
        std_discounted=int(raw["std_discounted"]),
    )


@dataclass(frozen=True)
class Comparison:
    """Single-sided theoretical & quoted economic vs standard SMT comparison."""

    counts: Counts
    rates: Rates
    x_fen: int | None
    eco_fen: int | None
    std_fen: int | None
    threshold_fen: int | None
    net_fen: int | None
    result: str


def compare(counts: Counts, x_fen: int | None = None, rates: Rates = EXAMPLE) -> Comparison:
    """Compare equivalent, feasible orders. X = standard minus economic other costs (fen)."""
    if x_fen is not None and type(x_fen) is not int:
        raise ValueError("其他费用差额必须是整数分或未知")
    n, e, k = counts.n, counts.e, counts.k
    if k is None:
        if e:
            return Comparison(counts, rates, x_fen, None, None, None, None, "unknown")
        k = 0  # No extended parts exist to discount.
    eco = rates.eco_start + (e - k) * rates.eco_extended + k * rates.eco_discounted
    std = rates.std_start + (n - k) * rates.std_per_type + k * rates.std_discounted
    threshold = eco - std
    if x_fen is None:
        return Comparison(counts, rates, None, eco, std, threshold, None, "unknown")
    net = threshold - x_fen
    result = "std" if net > 0 else "eco" if net < 0 else "tie"
    return Comparison(counts, rates, x_fen, eco, std, threshold, net, result)


def parse_yuan(raw: str) -> int:
    """Parse exact decimal yuan string (at most 2 decimal places) into integer fen."""
    if not isinstance(raw, str):
        raise ValueError("金额必须是字符串形式的元")
    match = re.fullmatch(r"([+-]?)([0-9]+)(?:[.]([0-9]{1,2}))?", raw.strip())
    if not match:
        raise ValueError("请输入元，最多两位小数，可为负数")
    sign, yuan, fraction = match.groups()
    fen = int(yuan) * 100 + int((fraction or "").ljust(2, "0"))
    return -fen if sign == "-" else fen


def money(fen: int | None) -> str:
    """Format integer fen to human-readable Chinese yuan string."""
    if fen is None:
        return "未知"
    whole, fraction = divmod(abs(fen), 100)
    return f"{'-' if fen < 0 else ''}{whole}.{fraction:02d} 元"


def analyze_bom_cost(
    components: list[dict[str, Any]],
    catalog: Any,
    fab_gates: dict[str, Any] | None = None,
    guardrails: dict[str, Any] | None = None,
    order_config: dict[str, Any] | None = None,
    rates: Rates | None = None,
    overrides: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Analyze BOM SMT cost with SMD/THT/DNP split, catalog lookup, and diff-fee guard."""
    rates = rates or load_rates()
    order = order_config or {}
    overrides = {k.upper(): v.lower() for k, v in (overrides or {}).items()}

    # Partition components strictly by assembly role.
    smd_groups: dict[str, list[dict[str, Any]]] = {}
    tht_parts: list[dict[str, Any]] = []
    dnp_parts: list[dict[str, Any]] = []
    non_bom_parts: list[dict[str, Any]] = []
    missing_lcsc_smd: list[dict[str, Any]] = []

    for comp in components:
        role = comp.get("assembly_role", "SMD")
        if role == "NON_BOM":
            non_bom_parts.append(comp)
            continue
        if role == "DNP" or not comp.get("fitted", True):
            dnp_parts.append(comp)
            continue
        if role == "THT":
            tht_parts.append(comp)
            continue
        lcsc = (comp.get("lcsc") or "").strip().upper()
        if not lcsc:
            missing_lcsc_smd.append(comp)
            key = f"UNMAPPED::{comp.get('designator', 'UNKNOWN')}"
        else:
            key = lcsc
        smd_groups.setdefault(key, []).append(comp)

    # Index guardrail decisions by designator & part number.
    guardrail_by_ref: dict[str, dict[str, Any]] = {}
    part_elim_map: dict[str, dict[str, Any]] = {}
    if guardrails:
        for item in guardrails.get("items", []):
            guardrail_by_ref[item["designator"]] = item
        for pe in guardrails.get("part_eliminations", []):
            part_elim_map[pe["lcsc"]] = pe

    part_lines: list[dict[str, Any]] = []
    basic_count = 0
    extended_count = 0
    unknown_count = 0

    for part_key, refs in sorted(smd_groups.items()):
        designators = sorted(r.get("designator", "") for r in refs)
        sample = refs[0]
        is_unmapped = part_key.startswith("UNMAPPED::")
        lcsc = None if is_unmapped else part_key

        cat_entry = catalog.get_part(lcsc) if (lcsc and catalog is not None) else None
        lib_source = "missing_lcsc"
        library = "unknown"

        if lcsc and lcsc in overrides:
            library = overrides[lcsc]
            lib_source = "user_override"
        elif cat_entry is not None:
            library = cat_entry["library"]
            lib_source = "offline_snapshot"
        elif sample.get("library") in ("basic", "extended"):
            library = sample["library"]
            lib_source = "input_declared"
        elif lcsc:
            lib_source = "not_in_snapshot"

        if library == "basic":
            basic_count += 1
        elif library == "extended":
            extended_count += 1
        else:
            unknown_count += 1

        # Determine whole-part elimination savings.
        elim_info = part_elim_map.get(lcsc or "")
        elimination_status = "not_applicable"
        potential_saving_fen = 0
        replacement = None
        elimination_reason = ""

        if library == "extended":
            if elim_info is not None:
                elimination_status = elim_info["status"]
                potential_saving_fen = int(elim_info["saving_fen"])
                replacement = elim_info.get("replacement")
                elimination_reason = elim_info.get("reason", "")
            else:
                elimination_status = "no_candidate"
                elimination_reason = "离线快照中暂无同规格不降级基础库平替，或未执行护栏评估"

        part_lines.append(
            {
                "lcsc": lcsc,
                "designators": designators,
                "quantity": len(designators),
                "package": sample.get("package", ""),
                "value": sample.get("value", ""),
                "device_name": sample.get("device_name", ""),
                "library": library,
                "library_source": lib_source,
                "eco_feeder_fee_fen": (
                    0 if library == "basic" else rates.eco_extended if library == "extended" else None
                ),
                "elimination_status": elimination_status,
                "potential_saving_fen": potential_saving_fen,
                "replacement": replacement,
                "elimination_reason": elimination_reason,
            }
        )

    smd_unique_total = len(part_lines)
    coupon_k = order.get("full_reel_coupon_k", 0)
    if coupon_k is not None:
        if type(coupon_k) is not int or coupon_k < 0:
            raise ValueError("full_reel_coupon_k 必须为非负整数或 null")

    # Mounting sides awareness: std_start=20000 covers single-sided only (eng 150 + stencil 50).
    mounting_sides = order.get("mounting_sides") or (
        fab_gates.get("evaluated_params", {}).get("mounting_sides") if fab_gates else None
    )
    std_start_breakdown_note: str | None = None
    std_start_for_sides_fen: int | None = None
    std_start_effective = rates.std_start
    if mounting_sides == "both":
        std_start_effective = int(load_rates_meta().get("std_double_side_start_fen", 40000))
        std_start_for_sides_fen = std_start_effective
        std_start_breakdown_note = (
            "双面贴装须走标准型 SMT：双面起步费构成 = 工程费 ¥300.00（¥150/面 × 2）"
            " + 钢网费 ¥100.00（¥50/面 × 2）= ¥400.00（请勿误套单面 std_start=¥200.00 口径）"
        )
    elif mounting_sides in ("top", "bottom"):
        std_start_for_sides_fen = rates.std_start
        std_start_breakdown_note = (
            "单面标准型起步费构成：工程费 ¥150.00 + 钢网费 ¥50.00 = ¥200.00"
        )

    # Economic line eligibility from fab_gates (if provided) and mounting sides.
    eco_eligible = True
    eco_ineligible_reasons: list[str] = []
    if fab_gates:
        eco_gate = fab_gates.get("economic_smt_2026", {})
        if eco_gate.get("status") == "ineligible":
            eco_eligible = False
            eco_ineligible_reasons = [
                f["message"] for f in eco_gate.get("findings", []) if f.get("severity") == "error"
            ]
    if mounting_sides == "both" and eco_eligible:
        eco_eligible = False
        eco_ineligible_reasons.append("双面贴装须走标准型 SMT，经济型产线仅支持单面贴装")

    unknown_reasons: list[str] = []
    if unknown_count > 0:
        unknown_reasons.append(f"有 {unknown_count} 种贴片料号未命中离线库快照或缺失立创编号，禁止按基础库或零费用估算")
    if coupon_k is None and extended_count > 0:
        unknown_reasons.append("整盘购料换料减免券数量 K 未知，暂不合并估算优惠后换料费")

    # Compute exact integer-fen SMT subtotals only when all SMD libraries & K are known.
    eco_subtotal_fen: int | None = None
    eco_after_swap_fen: int | None = None
    std_subtotal_fen: int | None = None
    theoretical_threshold_fen: int | None = None
    total_safe_saving_fen = sum(p["potential_saving_fen"] for p in part_lines)
    eliminable_part_count = sum(1 for p in part_lines if p["elimination_status"] == "full_elimination_safe")

    if smd_unique_total > 0 and unknown_count == 0:
        if coupon_k is None and extended_count > 0:
            pass
        else:
            eff_k = 0 if (coupon_k is None) else min(coupon_k, extended_count)
            counts = Counts(smd_unique_total, extended_count, eff_k)
            if mounting_sides == "both":
                # Standard-only double-sided calculation: apply double-sided start fee directly;
                # single-sided economic subtotal & cross-tier threshold do not apply.
                std_rates = Rates(
                    version=rates.version,
                    eco_start=rates.eco_start,
                    std_start=std_start_effective,
                    eco_extended=rates.eco_extended,
                    std_per_type=rates.std_per_type,
                    eco_discounted=rates.eco_discounted,
                    std_discounted=rates.std_discounted,
                )
                std_subtotal_fen = compare(counts, None, std_rates).std_fen
            else:
                comp_base = compare(counts, None, rates)
                eco_subtotal_fen = comp_base.eco_fen
                std_subtotal_fen = comp_base.std_fen
                theoretical_threshold_fen = comp_base.threshold_fen

                # Compute post-swap economic subtotal (reducing extended count by fully eliminated parts).
                new_e = max(0, extended_count - eliminable_part_count)
                new_k = min(eff_k, new_e)
                new_counts = Counts(smd_unique_total, new_e, new_k)
                eco_after_swap_fen = compare(new_counts, None, rates).eco_fen
    elif smd_unique_total == 0:
        eco_subtotal_fen = 0 if mounting_sides != "both" else None
        eco_after_swap_fen = 0 if mounting_sides != "both" else None
        std_subtotal_fen = 0
        theoretical_threshold_fen = 0 if mounting_sides != "both" else None

    # Cross-tier comparison & official differential-fee ("差价费") policy.
    x_fen_input = order.get("std_minus_eco_other_fen")
    if x_fen_input is None and order.get("std_minus_eco_other_yuan") is not None:
        x_fen_input = parse_yuan(str(order["std_minus_eco_other_yuan"]))

    std_diff_fee_fen = order.get("std_diff_fee_fen")
    if std_diff_fee_fen is None and order.get("std_diff_fee_yuan") is not None:
        std_diff_fee_fen = parse_yuan(str(order["std_diff_fee_yuan"]))

    effective_x_fen: int | None = None
    if x_fen_input is not None and std_diff_fee_fen is not None:
        effective_x_fen = int(x_fen_input) + int(std_diff_fee_fen)
    elif x_fen_input is not None:
        effective_x_fen = int(x_fen_input)
    elif std_diff_fee_fen is not None:
        effective_x_fen = int(std_diff_fee_fen)

    cross_tier_recommendation: str
    cross_tier_net_fen: int | None = None
    diff_fee_warning: str | None = None

    if not eco_eligible:
        cross_tier_recommendation = "standard_required_by_process"
    elif eco_subtotal_fen is None or std_subtotal_fen is None:
        cross_tier_recommendation = "unknown"
    elif effective_x_fen is None:
        cross_tier_recommendation = "eco_default_pending_quote"
        diff_fee_warning = (
            "单面且满足经济型 SMT 准入时，嘉立创国内站可能对标准型订单叠加动态「差价费」"
            "（参考国内公开实单：阿莫论坛 polarbear 2023-09-21，tid-5784657.html，总加工费 ¥954.64 中含差价费 ¥135.42；"
            "触发逻辑为标准型加工费低于经济型口径时补足，无官方公开公式、被迫升级是否收费仍待登录核验）。"
            "在未录入本人 2026 官网实单差额（std_minus_eco_other_fen / std_diff_fee_fen）前，"
            "严禁按纸面公式盲切标准型；请优先采用经济型内部基础库平替降本。"
        )
        if theoretical_threshold_fen is not None and theoretical_threshold_fen > 0:
            unknown_reasons.append("缺少官网实单跨档其他费用/差价费数据，不输出单面切标准型建议")
    else:
        cross_tier_net_fen = (eco_subtotal_fen - std_subtotal_fen) - effective_x_fen
        if cross_tier_net_fen > 0:
            cross_tier_recommendation = "std_cheaper_with_verified_quote"
        elif cross_tier_net_fen < 0:
            cross_tier_recommendation = "eco_cheaper_with_verified_quote"
        else:
            cross_tier_recommendation = "tie_with_verified_quote"

    # Real order reconciliation (optional actual_quote block).
    reconciliation = None
    actual_quote = order.get("actual_quote")
    if isinstance(actual_quote, dict) and actual_quote:
        q_eco = actual_quote.get("eco_total_fen")
        q_std = actual_quote.get("std_total_fen")
        q_diff = actual_quote.get("std_diff_fee_fen")
        q_eco_fee = actual_quote.get("eco_feeder_and_start_fen")
        reconciliation = {
            "quote_date": actual_quote.get("date", "unknown"),
            "order_note": actual_quote.get("note", ""),
            "quoted_eco_total_fen": q_eco,
            "quoted_std_total_fen": q_std,
            "quoted_std_diff_fee_fen": q_diff,
            "quoted_eco_feeder_and_start_fen": q_eco_fee,
            "model_eco_feeder_and_start_fen": eco_subtotal_fen,
            "feeder_and_start_delta_fen": (
                (q_eco_fee - eco_subtotal_fen)
                if (isinstance(q_eco_fee, int) and isinstance(eco_subtotal_fen, int))
                else None
            ),
            "actual_std_minus_eco_fen": (
                (q_std - q_eco) if (isinstance(q_std, int) and isinstance(q_eco, int)) else None
            ),
        }

    status = "unknown" if unknown_reasons else "ok"

    return {
        "status": status,
        "rates": asdict(rates),
        "catalog_metadata": catalog.metadata() if catalog is not None else None,
        "summary": {
            "smd_unique_parts": smd_unique_total,
            "smd_basic_parts": basic_count,
            "smd_extended_parts": extended_count,
            "smd_unknown_parts": unknown_count,
            "tht_component_count": len(tht_parts),
            "tht_unique_parts": len({(p.get("lcsc") or p.get("device_name") or p.get("designator")) for p in tht_parts}),
            "dnp_component_count": len(dnp_parts),
            "non_bom_excluded_count": len(non_bom_parts),
            "full_reel_coupon_k": coupon_k,
            "eco_eligible": eco_eligible,
            "eco_ineligible_reasons": eco_ineligible_reasons,
            "eco_subtotal_fen": eco_subtotal_fen,
            "eco_after_safe_swap_fen": eco_after_swap_fen,
            "std_subtotal_fen": std_subtotal_fen,
            "std_start_for_sides_fen": std_start_for_sides_fen,
            "mounting_sides": mounting_sides,
            "theoretical_threshold_fen": theoretical_threshold_fen,
            "verified_x_fen": effective_x_fen,
            "cross_tier_net_fen": cross_tier_net_fen,
            "cross_tier_recommendation": cross_tier_recommendation,
            "eliminable_extended_parts": eliminable_part_count,
            "total_safe_saving_fen": total_safe_saving_fen,
        },
        "std_start_breakdown_note": std_start_breakdown_note,
        "diff_fee_warning": diff_fee_warning,
        "unknown_reasons": unknown_reasons,
        "tht_excluded_from_smt_feeder": [
            {
                "designator": p.get("designator"),
                "lcsc": p.get("lcsc"),
                "package": p.get("package"),
                "device_name": p.get("device_name"),
                "note": "插件（THT）不计入 SMT 经济型 ¥20/种 扩展料换料费，请另按手工焊/波峰焊核算",
            }
            for p in sorted(tht_parts, key=lambda x: x.get("designator", ""))
        ],
        "dnp_excluded": sorted(p.get("designator", "") for p in dnp_parts),
        "non_bom_excluded": [
            {"designator": p.get("designator"), "device_name": p.get("device_name"), "reason": p.get("role_reason", "")}
            for p in non_bom_parts
        ],
        "parts": part_lines,
        "reconciliation": reconciliation,
    }
