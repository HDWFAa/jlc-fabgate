"""Integer-fen SMT cost engine & BOM ledger.

Migrated from the v0.1.0 integer-fen arithmetic baseline and extended for v3.0:
- Strict integer fen (分) arithmetic, no float drift, no arbitrary ¥800 cap.
- Explicit SMD / THT / DNP / NON_BOM separation (THT never incurs ¥20 SMT feeder fee).
- Whole-part elimination accounting (partial replacement saves ¥0).
- Official dynamic differential-fee ("差价费") awareness: never blindly recommends
  switching an eco-eligible single-sided board to Standard SMT without actual quotes.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from .catalog import is_part_fresh_verified, is_part_verified
from .resources import read_rules_json
from .validation import parse_yuan_to_fen, validate_order_config


def _require_int_fen(val: Any, field: str, *, allow_none: bool = False, non_negative: bool = False) -> int | None:
    if val is None and allow_none:
        return None
    if type(val) is not int:
        raise ValueError(f"{field} 必须是严格整数（分），禁止 bool/float/str，当前值：{val!r}")
    if non_negative and val < 0:
        raise ValueError(f"{field} 必须是非负整数（分），当前值：{val!r}")
    return val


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


_REQUIRED_RATE_KEYS = (
    "version",
    "eco_start",
    "std_start",
    "eco_extended",
    "std_per_type",
    "eco_discounted",
    "std_discounted",
)


def load_rates_meta(rules_path: Path | None = None) -> dict[str, Any]:
    """Load supplementary CN SMT rate breakdown metadata from packaged or custom rules JSON."""
    data = read_rules_json(rules_path)
    meta = data.get("smt_rates_cn_meta")
    if meta is None:
        return {}
    if not isinstance(meta, dict):
        raise ValueError("规则文件字段 smt_rates_cn_meta 必须是 JSON 对象")
    return dict(meta)


def load_rates(rules_path: Path | None = None) -> Rates:
    """Load SMT rates from packaged or custom rules JSON."""
    data = read_rules_json(rules_path)
    raw = data.get("smt_rates_cn_fen")
    if not isinstance(raw, dict):
        raise ValueError("规则文件缺少必需对象段：smt_rates_cn_fen")
    missing = [key for key in _REQUIRED_RATE_KEYS if key not in raw]
    if missing:
        raise ValueError(f"规则文件 smt_rates_cn_fen 缺少必需费率键：{', '.join(missing)}")
    if not isinstance(raw["version"], str) or not raw["version"].strip():
        raise ValueError("smt_rates_cn_fen.version 必须是非空字符串")
    return Rates(
        version=raw["version"],
        eco_start=_require_int_fen(raw["eco_start"], "smt_rates_cn_fen.eco_start", non_negative=True),  # type: ignore[arg-type]
        std_start=_require_int_fen(raw["std_start"], "smt_rates_cn_fen.std_start", non_negative=True),  # type: ignore[arg-type]
        eco_extended=_require_int_fen(raw["eco_extended"], "smt_rates_cn_fen.eco_extended", non_negative=True),  # type: ignore[arg-type]
        std_per_type=_require_int_fen(raw["std_per_type"], "smt_rates_cn_fen.std_per_type", non_negative=True),  # type: ignore[arg-type]
        eco_discounted=_require_int_fen(raw["eco_discounted"], "smt_rates_cn_fen.eco_discounted", non_negative=True),  # type: ignore[arg-type]
        std_discounted=_require_int_fen(raw["std_discounted"], "smt_rates_cn_fen.std_discounted", non_negative=True),  # type: ignore[arg-type]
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


def parse_yuan(raw: str | Decimal) -> int:
    """Parse exact decimal yuan string or finite Decimal (<= 2 decimal places) into integer fen."""
    return parse_yuan_to_fen(raw, allow_negative=True, field="金额")


def money(fen: int | None) -> str:
    """Format integer fen to human-readable Chinese yuan string."""
    if fen is None:
        return "未知"
    whole, fraction = divmod(abs(fen), 100)
    return f"{'-' if fen < 0 else ''}{whole}.{fraction:02d} 元"


def _fmt_rmb(fen: int) -> str:
    """Format integer fen with leading ¥ symbol and two decimal places."""
    whole, fraction = divmod(abs(fen), 100)
    return f"{'-' if fen < 0 else ''}¥{whole}.{fraction:02d}"


def analyze_bom_cost(
    components: list[dict[str, Any]],
    catalog: Any,
    fab_gates: dict[str, Any] | None = None,
    guardrails: dict[str, Any] | None = None,
    order_config: dict[str, Any] | None = None,
    rates: Rates | None = None,
    overrides: dict[str, str] | None = None,
    rules_path: Path | None = None,
) -> dict[str, Any]:
    """Analyze BOM SMT cost with SMD/THT/DNP split, catalog lookup, and diff-fee guard.

    Coupon K contract:
    - Omitted `full_reel_coupon_k` defaults to `0` (`default_omitted_0`).
    - Explicit `null` means unknown (`explicit_unknown`) and blocks subtotal when `extended_count > 0`
      (when `extended_count == 0`, no extended parts exist to discount so subtotal is unaffected).
    - When `unknown_count == 0`, `full_reel_coupon_k > extended_count` raises `ValueError` (never clamped).

    Mutual exclusion contract:
    - `std_minus_eco_other_fen` vs `std_minus_eco_other_yuan`, `std_diff_fee_fen` vs `std_diff_fee_yuan`,
      and `std_minus_eco_other_*` vs `std_diff_fee_*` are mutually exclusive (no double counting).
    """
    rates = rates or load_rates(rules_path)
    order = validate_order_config(order_config)
    overrides = {k.strip().upper(): v.strip().lower() for k, v in (overrides or {}).items()}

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
    effective_part_lib: dict[str, str] = {}
    eliminable_swaps: dict[str, str] = {}  # orig_lcsc -> fresh-verified basic_rep_lcsc
    conditional_swaps: dict[str, str] = {}  # orig_lcsc -> verified-but-stale/missing-freshness basic_rep_lcsc

    def _effective_library_for(lcsc_code: str) -> tuple[str, dict[str, Any] | None, str]:
        if lcsc_code in overrides:
            return overrides[lcsc_code], (catalog.get_part(lcsc_code) if catalog is not None else None), "user_override"
        entry = catalog.get_part(lcsc_code) if catalog is not None else None
        if entry is not None:
            return str(entry["library"]).strip().lower(), entry, "offline_snapshot"
        return "unknown", None, "not_in_snapshot"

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
            library = str(cat_entry["library"]).strip().lower()
            lib_source = "offline_snapshot"
        elif sample.get("library") in ("basic", "extended"):
            library = sample["library"]
            lib_source = "input_declared"
        elif lcsc:
            lib_source = "not_in_snapshot"

        effective_part_lib[part_key] = library
        if library == "basic":
            basic_count += 1
        elif library == "extended":
            extended_count += 1
        else:
            unknown_count += 1

        # Determine whole-part elimination candidate eligibility (savings recalculated below by cost engine!).
        elim_info = part_elim_map.get(lcsc or "")
        elimination_status = "not_applicable"
        replacement = None
        elimination_reason = ""
        freshness_confirmed = False
        freshness_warning: str | None = None

        if library == "extended":
            if elim_info is not None:
                elimination_status = elim_info["status"]
                replacement = elim_info.get("replacement")
                elimination_reason = elim_info.get("reason", "")
                freshness_warning = elim_info.get("freshness_warning")
                if elimination_status in ("full_elimination_safe", "conditional_freshness_review") and replacement and replacement.get("lcsc"):
                    rep_lcsc = str(replacement["lcsc"]).strip().upper()
                    rep_lib, rep_entry, rep_src = _effective_library_for(rep_lcsc)
                    orig_verified = (lib_source == "user_override") or (
                        cat_entry is not None and is_part_verified(cat_entry)
                    )
                    rep_verified = (rep_src == "user_override") or (
                        rep_entry is not None and is_part_verified(rep_entry)
                    )
                    orig_fresh_ok = (lib_source == "user_override") or (
                        cat_entry is not None and is_part_fresh_verified(cat_entry)
                    )
                    rep_fresh_ok = (rep_src == "user_override") or (
                        rep_entry is not None and is_part_fresh_verified(rep_entry)
                    )
                    if rep_lib != "basic":
                        elimination_status = "blocked_by_override_or_library"
                        replacement = None
                        freshness_warning = None
                        elimination_reason = (
                            f"替换目标 {rep_lcsc} 当前有效库归属为 '{rep_lib}'（非基础库），已取消自动换料与收益计算"
                        )
                    elif not orig_verified or not rep_verified:
                        elimination_status = "needs_review_unverified"
                        replacement = None
                        freshness_warning = None
                        elimination_reason = (
                            f"原器件 {lcsc} 或目标料 {rep_lcsc} 证据状态非 verified，已排除出自动换料与已核实节省金额"
                        )
                    elif orig_fresh_ok and rep_fresh_ok and elimination_status == "full_elimination_safe":
                        freshness_confirmed = True
                        freshness_warning = None
                        eliminable_swaps[part_key] = rep_lcsc
                    else:
                        elimination_status = "conditional_freshness_review"
                        freshness_confirmed = False
                        if not freshness_warning:
                            notes: list[str] = []
                            if not orig_fresh_ok:
                                orig_fr = (cat_entry.get("freshness") if cat_entry else None) or "missing_freshness"
                                notes.append(f"原扩展料 {lcsc} 抓取状态={orig_fr}")
                            if not rep_fresh_ok:
                                rep_fr = (rep_entry.get("freshness") if rep_entry else None) or "missing_freshness"
                                notes.append(f"候选料 {rep_lcsc} 抓取状态={rep_fr}")
                            freshness_warning = (
                                f"提示：{'；'.join(notes)}，下单前请在立创商城页二次确认库别与参数"
                                "（仅计入 conditional_saving_fen，不计入 total_safe_saving_fen / total_verified_saving_fen）"
                            )
                        conditional_swaps[part_key] = rep_lcsc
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
                "cn_verified_status": cat_entry.get("cn_verified_status") if cat_entry else None,
                "verified_date": cat_entry.get("verified_date") if cat_entry else None,
                "freshness": cat_entry.get("freshness") if cat_entry else None,
                "freshness_confirmed": freshness_confirmed,
                "source_url": cat_entry.get("source_url") if cat_entry else None,
                "eco_feeder_fee_fen": (
                    0 if library == "basic" else rates.eco_extended if library == "extended" else None
                ),
                "elimination_status": elimination_status,
                "potential_saving_fen": None,
                "conditional_saving_fen": None,
                "replacement": replacement,
                **({"freshness_warning": freshness_warning} if freshness_warning else {}),
                "elimination_reason": elimination_reason,
            }
        )

    smd_unique_total = len(part_lines)
    if "full_reel_coupon_k" in order:
        coupon_k = order["full_reel_coupon_k"]
        if coupon_k is None:
            coupon_k_source = "explicit_unknown"
        else:
            if type(coupon_k) is not int or coupon_k < 0:
                raise ValueError("full_reel_coupon_k 必须为非负整数或 null")
            coupon_k_source = "explicit"
    else:
        coupon_k = 0
        coupon_k_source = "default_omitted_0"

    if coupon_k is not None and unknown_count == 0 and coupon_k > extended_count:
        raise ValueError(
            f"full_reel_coupon_k ({coupon_k}) 大于实际扩展料种数 ({extended_count})，禁止静默截断"
        )

    # Mounting sides awareness: std_start=20000 covers single-sided only (eng 150 + stencil 50).
    mounting_sides = order.get("mounting_sides") or (
        fab_gates.get("evaluated_params", {}).get("mounting_sides") if fab_gates else None
    )
    std_start_breakdown_note: str | None = None
    std_start_for_sides_fen: int | None = None
    std_start_effective = rates.std_start
    if mounting_sides == "both":
        raw_double_start = load_rates_meta(rules_path).get("std_double_side_start_fen", 40000)
        std_start_effective = _require_int_fen(
            raw_double_start, "smt_rates_cn_meta.std_double_side_start_fen", non_negative=True
        )  # type: ignore[assignment]
        std_start_for_sides_fen = std_start_effective
        if std_start_effective == 40000 and rates.std_start == 20000:
            std_start_breakdown_note = (
                "双面贴装须走标准型 SMT：双面起步费构成 = 工程费 ¥300.00（¥150/面 × 2）"
                " + 钢网费 ¥100.00（¥50/面 × 2）= ¥400.00（请勿误套单面 std_start=¥200.00 口径）"
            )
        else:
            std_start_breakdown_note = (
                f"双面贴装须走标准型 SMT：当前生效双面起步费 {_fmt_rmb(std_start_effective)}"
                f"（来自自定义规则 smt_rates_cn_meta.std_double_side_start_fen，未套用单面 std_start={_fmt_rmb(rates.std_start)} 口径）"
            )
    elif mounting_sides in ("top", "bottom"):
        std_start_for_sides_fen = rates.std_start
        if rates.std_start == 20000:
            std_start_breakdown_note = (
                "单面标准型起步费构成：工程费 ¥150.00 + 钢网费 ¥50.00 = ¥200.00"
            )
        else:
            std_start_breakdown_note = (
                f"单面标准型当前生效起步费：{_fmt_rmb(rates.std_start)}（来自自定义规则 smt_rates_cn_fen.std_start）"
            )

    # Three-state economic line eligibility from fab_gates (if provided) and mounting sides.
    manuf_state = (fab_gates.get("fab_manufacturability") or {}).get("manufacturable") if fab_gates else None
    eco_eligible: bool | None = True
    eco_gate_status = "eligible"
    eco_ineligible_reasons: list[str] = []
    if fab_gates:
        eco_gate = fab_gates.get("economic_smt_2026", {})
        if eco_gate.get("status") == "ineligible":
            eco_eligible = False
            eco_gate_status = "ineligible"
            eco_ineligible_reasons = [
                f["message"] for f in eco_gate.get("findings", []) if f.get("severity") == "error"
            ]
        elif eco_gate.get("status") == "needs_review" or manuf_state == "needs_review":
            eco_eligible = None
            eco_gate_status = "needs_review"
            eco_ineligible_reasons = [
                f["message"] for f in eco_gate.get("findings", []) if f.get("severity") == "warning"
            ] or ["经济型 SMT 产线准入关键参数待确认"]
        if manuf_state == "ineligible":
            eco_eligible = False
            eco_gate_status = "ineligible"
            for note in (fab_gates.get("fab_manufacturability") or {}).get("notes") or []:
                if note and note not in eco_ineligible_reasons:
                    eco_ineligible_reasons.append(str(note))
    if mounting_sides == "both":
        eco_eligible = False
        eco_gate_status = "ineligible"
        if "双面贴装须走标准型 SMT，经济型产线仅支持单面贴装" not in eco_ineligible_reasons:
            eco_ineligible_reasons.append("双面贴装须走标准型 SMT，经济型产线仅支持单面贴装")

    unknown_reasons: list[str] = []
    if manuf_state == "ineligible":
        unknown_reasons.append(
            "板框尺寸低于单片最小生产门槛（< 10 mm，需先拼板或加工艺边），在完成拼板/加边前不输出可生产档位报价（not_applicable_until_panelized）"
        )
    if eco_eligible is None:
        unknown_reasons.append("经济型 SMT 产线准入待确认（needs_review），暂不承诺可生产、已准入跨档对比或节省金额")
    if unknown_count > 0:
        unknown_reasons.append(f"有 {unknown_count} 种贴片料号未命中离线库快照或缺失立创编号，禁止按基础库或零费用估算")
    if coupon_k is None and extended_count > 0:
        unknown_reasons.append("整盘购料换料减免券数量 K 未知，暂不合并估算优惠后换料费")

    # Compute exact integer-fen SMT subtotals only when manufacturable and all SMD libraries & K are known.
    eco_subtotal_fen: int | None = None
    eco_after_swap_fen: int | None = None
    eco_after_conditional_swap_fen: int | None = None
    std_subtotal_fen: int | None = None
    theoretical_threshold_fen: int | None = None
    total_safe_saving_fen: int | None = None
    conditional_saving_fen: int | None = None
    eliminable_part_count = len(eliminable_swaps) if eco_eligible is True else 0
    conditional_part_count = len(conditional_swaps) if eco_eligible is True else 0
    eff_k_used: int | None = None

    if manuf_state != "ineligible" and smd_unique_total > 0 and unknown_count == 0:
        if coupon_k is None and extended_count > 0:
            pass
        else:
            eff_k_used = 0 if coupon_k is None else coupon_k
            counts = Counts(smd_unique_total, extended_count, eff_k_used)
            if mounting_sides == "both":
                # Standard-only double-sided calculation: apply double-sided start fee directly;
                # all eco & cross-tier fields remain None.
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
            elif eco_eligible is False:
                # Forced single-sided standard SMT: standard subtotal only; eco swap saving does not apply.
                std_subtotal_fen = compare(counts, None, rates).std_fen
            elif eco_eligible is True:
                comp_base = compare(counts, None, rates)
                eco_subtotal_fen = comp_base.eco_fen
                std_subtotal_fen = comp_base.std_fen
                theoretical_threshold_fen = comp_base.threshold_fen
                # P1-03 & C01: calculate verified savings ONLY from fresh-verified / overridden swaps.
                post_swap_map: dict[str, str] = {}
                for pk, lib in effective_part_lib.items():
                    if pk in eliminable_swaps:
                        post_swap_map[eliminable_swaps[pk]] = "basic"
                    else:
                        post_swap_map[pk] = lib
                new_n = len(post_swap_map)
                new_e = sum(1 for lib in post_swap_map.values() if lib == "extended")
                new_k = min(eff_k_used, new_e)
                eco_after_swap_fen = compare(Counts(new_n, new_e, new_k), None, rates).eco_fen
                if eco_subtotal_fen is not None and eco_after_swap_fen is not None:
                    total_safe_saving_fen = eco_subtotal_fen - eco_after_swap_fen

                # C01: incremental savings from verified-but-stale/missing-freshness candidates (strictly separate).
                all_swaps = {**eliminable_swaps, **conditional_swaps}
                post_cond_map: dict[str, str] = {}
                for pk, lib in effective_part_lib.items():
                    if pk in all_swaps:
                        post_cond_map[all_swaps[pk]] = "basic"
                    else:
                        post_cond_map[pk] = lib
                cond_n = len(post_cond_map)
                cond_e = sum(1 for lib in post_cond_map.values() if lib == "extended")
                cond_k = min(eff_k_used, cond_e)
                eco_after_conditional_swap_fen = compare(Counts(cond_n, cond_e, cond_k), None, rates).eco_fen
                if eco_after_swap_fen is not None and eco_after_conditional_swap_fen is not None:
                    conditional_saving_fen = eco_after_swap_fen - eco_after_conditional_swap_fen
    elif manuf_state != "ineligible" and smd_unique_total == 0:
        if eco_eligible is True:
            eco_subtotal_fen = 0
            eco_after_swap_fen = 0
            eco_after_conditional_swap_fen = 0
            std_subtotal_fen = 0
            theoretical_threshold_fen = 0
            total_safe_saving_fen = 0
            conditional_saving_fen = 0
        elif eco_eligible is False:
            std_subtotal_fen = 0

    # Backfill per-group potential_saving_fen (verified only) and conditional_saving_fen separately.
    for p in part_lines:
        pk = p["lcsc"] or ""
        if eco_eligible is not True or eco_subtotal_fen is None or eco_after_swap_fen is None:
            p["potential_saving_fen"] = None
            p["conditional_saving_fen"] = None
        elif pk in eliminable_swaps:
            p["conditional_saving_fen"] = 0
            if eff_k_used == 0:
                p["potential_saving_fen"] = rates.eco_extended
            elif eliminable_part_count == 1 and conditional_part_count == 0:
                p["potential_saving_fen"] = total_safe_saving_fen
            elif eliminable_part_count == 1 and eff_k_used is not None and (extended_count - eliminable_part_count - conditional_part_count) >= eff_k_used:
                p["potential_saving_fen"] = total_safe_saving_fen
            else:
                # Multiple eliminable groups share unattributed full-reel coupons K > 0.
                p["potential_saving_fen"] = None
        elif pk in conditional_swaps:
            p["potential_saving_fen"] = None
            if eff_k_used == 0:
                p["conditional_saving_fen"] = rates.eco_extended
            elif conditional_part_count == 1 and eliminable_part_count == 0:
                p["conditional_saving_fen"] = conditional_saving_fen
            else:
                p["conditional_saving_fen"] = None
        elif p["elimination_status"] in ("partial_blocked_zero_saving", "all_blocked", "blocked_by_override_or_library"):
            p["potential_saving_fen"] = 0
            p["conditional_saving_fen"] = 0
        else:
            p["potential_saving_fen"] = None
            p["conditional_saving_fen"] = None

    # Cross-tier comparison & official differential-fee ("差价费") policy.
    x_fen_input = _require_int_fen(order.get("std_minus_eco_other_fen"), "std_minus_eco_other_fen", allow_none=True)
    if x_fen_input is None and order.get("std_minus_eco_other_yuan") is not None:
        x_fen_input = parse_yuan(order["std_minus_eco_other_yuan"])

    std_diff_fee_fen = _require_int_fen(
        order.get("std_diff_fee_fen"),
        "std_diff_fee_fen",
        allow_none=True,
        non_negative=True,
    )
    if std_diff_fee_fen is None and order.get("std_diff_fee_yuan") is not None:
        std_diff_fee_fen = parse_yuan(order["std_diff_fee_yuan"])
        if std_diff_fee_fen < 0:
            raise ValueError(f"std_diff_fee_yuan 必须是非负金额（禁止负数），当前值：{order['std_diff_fee_yuan']!r}")

    if x_fen_input is not None and std_diff_fee_fen is not None:
        raise ValueError("std_minus_eco_other_* 与 std_diff_fee_* 互斥，禁止重复相加；请仅提供其一")

    raw_effective_x_fen = x_fen_input if x_fen_input is not None else std_diff_fee_fen
    verified_x_fen: int | None = None

    cross_tier_recommendation: str
    cross_tier_net_fen: int | None = None
    cross_tier_quote_basis = "none"
    cross_tier_confidence = "not_applicable"
    cross_tier_confidence_note: str | None = None
    diff_fee_warning: str | None = None

    if manuf_state == "ineligible":
        cross_tier_recommendation = "not_applicable_until_panelized"
        verified_x_fen = None
        cross_tier_net_fen = None
        cross_tier_quote_basis = "none"
        cross_tier_confidence = "not_applicable"
        cross_tier_confidence_note = None
        diff_fee_warning = None
        eco_subtotal_fen = None
        std_subtotal_fen = None
        eco_after_swap_fen = None
        eco_after_conditional_swap_fen = None
        theoretical_threshold_fen = None
        total_safe_saving_fen = None
        conditional_saving_fen = None
        eliminable_part_count = 0
        conditional_part_count = 0
    elif eco_eligible is False:
        cross_tier_recommendation = "standard_required_by_process"
        verified_x_fen = None
        theoretical_threshold_fen = None
        eco_subtotal_fen = None
        eco_after_swap_fen = None
        eco_after_conditional_swap_fen = None
        total_safe_saving_fen = None
        conditional_saving_fen = None
        eliminable_part_count = 0
        conditional_part_count = 0
    elif eco_eligible is None:
        cross_tier_recommendation = "unknown"
        verified_x_fen = None
        cross_tier_net_fen = None
        diff_fee_warning = None
        eco_subtotal_fen = None
        std_subtotal_fen = None
        eco_after_swap_fen = None
        eco_after_conditional_swap_fen = None
        theoretical_threshold_fen = None
        total_safe_saving_fen = None
        conditional_saving_fen = None
        eliminable_part_count = 0
        conditional_part_count = 0
    elif eco_subtotal_fen is None or std_subtotal_fen is None:
        cross_tier_recommendation = "unknown"
        verified_x_fen = raw_effective_x_fen
    elif raw_effective_x_fen is None:
        verified_x_fen = None
        cross_tier_recommendation = "eco_default_pending_quote"
        cross_tier_confidence = "unverified_pending_quote"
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
        verified_x_fen = raw_effective_x_fen
        cross_tier_net_fen = (eco_subtotal_fen - std_subtotal_fen) - verified_x_fen
        if x_fen_input is not None:
            cross_tier_quote_basis = "all_other_fees_reconciled"
            cross_tier_confidence = "full_other_fees_reconciled"
            cross_tier_confidence_note = (
                "全口径跨档核对：已录入标准型与经济型全部其他费用净差额（std_minus_eco_other_*），"
                "两档除起步与换料外其余费用已核齐。"
            )
        else:
            cross_tier_quote_basis = "diff_fee_only"
            cross_tier_confidence = "conditional_diff_fee_only"
            cross_tier_confidence_note = (
                "有条件跨档比较（仅填官网动态差价费 std_diff_fee_*）：当前默认两档其余板费/器件/焊点等费用持平；"
                "若实单两档其余费用存在差额，请改填全口径净差额 std_minus_eco_other_fen / std_minus_eco_other_yuan。"
            )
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
        q_eco = _require_int_fen(
            actual_quote.get("eco_total_fen"),
            "actual_quote.eco_total_fen",
            allow_none=True,
            non_negative=True,
        )
        q_std = _require_int_fen(
            actual_quote.get("std_total_fen"),
            "actual_quote.std_total_fen",
            allow_none=True,
            non_negative=True,
        )
        q_diff = _require_int_fen(
            actual_quote.get("std_diff_fee_fen"),
            "actual_quote.std_diff_fee_fen",
            allow_none=True,
            non_negative=True,
        )
        q_eco_fee = _require_int_fen(
            actual_quote.get("eco_feeder_and_start_fen"),
            "actual_quote.eco_feeder_and_start_fen",
            allow_none=True,
            non_negative=True,
        )
        reconciliation = {
            "quote_date": actual_quote.get("date", "unknown"),
            "order_note": actual_quote.get("note", ""),
            "evidence_level": actual_quote.get("evidence_level"),
            "source_url": actual_quote.get("source_url"),
            "metadata_note": "evidence_level 与 source_url 仅用于实单对账溯源披露并计入 order_config_sha256，不直接改变整数分费用计算结果。",
            "quoted_eco_total_fen": q_eco,
            "quoted_std_total_fen": q_std,
            "quoted_std_diff_fee_fen": q_diff,
            "quoted_eco_feeder_and_start_fen": q_eco_fee,
            "model_eco_feeder_and_start_fen": eco_subtotal_fen,
            "feeder_and_start_delta_fen": (
                (q_eco_fee - eco_subtotal_fen)
                if (q_eco_fee is not None and eco_subtotal_fen is not None)
                else None
            ),
            "actual_std_minus_eco_fen": (
                (q_std - q_eco) if (q_std is not None and q_eco is not None) else None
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
            "full_reel_coupon_k_source": coupon_k_source,
            "eco_eligible": eco_eligible,
            "eco_gate_status": eco_gate_status,
            "eco_ineligible_reasons": eco_ineligible_reasons,
            "eco_subtotal_fen": eco_subtotal_fen,
            "eco_after_safe_swap_fen": eco_after_swap_fen,
            "std_subtotal_fen": std_subtotal_fen,
            "std_start_for_sides_fen": std_start_for_sides_fen,
            "mounting_sides": mounting_sides,
            "theoretical_threshold_fen": theoretical_threshold_fen,
            "verified_x_fen": verified_x_fen,
            "cross_tier_net_fen": cross_tier_net_fen,
            "cross_tier_recommendation": cross_tier_recommendation,
            "cross_tier_quote_basis": cross_tier_quote_basis,
            "cross_tier_confidence": cross_tier_confidence,
            "eliminable_extended_parts": eliminable_part_count,
            "total_safe_saving_fen": total_safe_saving_fen,
            "conditional_eliminable_parts": conditional_part_count,
            "conditional_saving_fen": conditional_saving_fen,
            "eco_after_conditional_swap_fen": eco_after_conditional_swap_fen,
        },
        "std_start_breakdown_note": std_start_breakdown_note,
        "cross_tier_confidence_note": cross_tier_confidence_note,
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
