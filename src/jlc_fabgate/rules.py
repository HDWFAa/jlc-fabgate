"""2026 JLC CN PCB free-coupon & Economic SMT process gate engine (Stage 2 / v0.3).

Strictly separates:
1. Process manufacturability (can the factory make it?)
2. 2026 PCB free-coupon eligibility (can the free proofing coupon be redeemed?)
3. 2026 Economic SMT eligibility (can it use the economic SMT line?)
4. Hidden surcharges & <70x70 mm small-board panelization coupling warnings.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .policy import decide_fab_gates
from .resources import default_rules_path, read_rules_json
from .validation import validate_order_config

DEFAULT_RULES_PATH = default_rules_path()
_REQUIRED_RULE_SECTIONS = (
    "pcb_free_coupon_2026",
    "smt_economic_2026",
    "hidden_surcharges_2026",
)


def load_rules(rules_path: Path | None = None) -> dict[str, Any]:
    data = read_rules_json(rules_path)
    for section in _REQUIRED_RULE_SECTIONS:
        if not isinstance(data.get(section), dict):
            raise ValueError(f"规则文件缺少必需对象段：{section}")
    return data


def _approx_in(value: float | None, allowed: list[float], tol: float = 0.08) -> bool:
    if value is None:
        return False
    return any(abs(value - target) <= tol for target in allowed)


def _normalize_color(raw: str) -> str:
    val = raw.strip().lower()
    aliases = {
        "绿": "green",
        "绿色": "green",
        "绿油": "green",
        "红": "red",
        "红色": "red",
        "蓝": "blue",
        "蓝色": "blue",
        "黑": "black",
        "黑色": "black",
        "白": "white",
        "白色": "white",
        "黄": "yellow",
        "黄色": "yellow",
        "紫": "purple",
        "紫色": "purple",
        "哑黑": "matte_black",
    }
    return aliases.get(val, val)


def _normalize_finish(raw: Any) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError(f"surface_finish 必须是字符串或 null，当前类型：{type(raw).__name__}")
    val = raw.strip().upper()
    if not val:
        return ""
    aliases = {
        "喷锡": "HASL",
        "有铅喷锡": "HASL",
        "无铅喷锡": "LEAD_FREE_HASL",
        "沉金": "ENIG",
        "OSP": "OSP",
        "HASL": "HASL",
        "LEAD_FREE_HASL": "LEAD_FREE_HASL",
        "ENIG": "ENIG",
    }
    return aliases.get(val, val)


def _resolve_dim_mm(
    order: dict[str, Any],
    geom: dict[str, Any],
    override_key: str,
    raw_key: str,
    display_key: str,
) -> float | None:
    """Resolve exact unrounded board dimension in mm (override > raw > display fallback)."""
    override_val = order.get(override_key)
    if override_val is not None:
        return float(override_val)
    raw_val = geom.get(raw_key)
    if raw_val is not None:
        return float(raw_val)
    disp_val = geom.get(display_key)
    return float(disp_val) if disp_val is not None else None


def _fmt_dim_mm(val: float, threshold: float | None = None) -> str:
    """Format a board dimension in mm without contradicting comparisons against `threshold`."""
    rounded = round(val, 3)
    if rounded == 0.0:
        rounded = 0.0
    if threshold is not None and val != threshold:
        crosses_or_hits = (
            rounded == threshold
            or (val < threshold and rounded > threshold)
            or (val > threshold and rounded < threshold)
        )
        if crosses_or_hits:
            for fmt_spec in (".6f", ".9f", ".12f", ".15g"):
                s = f"{val:{fmt_spec}}"
                if "." in s and "e" not in s and "E" not in s:
                    s = s.rstrip("0").rstrip(".")
                try:
                    parsed = float(s)
                except ValueError:
                    continue
                if parsed != threshold and ((val < threshold) == (parsed < threshold)):
                    return s
            return repr(val)
    if abs(rounded - round(rounded)) < 1e-12:
        return f"{rounded:.1f}"
    return f"{rounded:.3f}".rstrip("0").rstrip(".")


def check_fab_gates(
    board_inspection: dict[str, Any],
    order_config: dict[str, Any] | None = None,
    rules_path: Path | None = None,
) -> dict[str, Any]:
    """Evaluate 2026 PCB free-coupon gate, Economic SMT gate, and hidden surcharges."""
    rules = load_rules(rules_path)
    order = validate_order_config(order_config)
    pcb_r = rules["pcb_free_coupon_2026"]
    smt_r = rules["smt_economic_2026"]
    sur_r = rules["hidden_surcharges_2026"]

    geom = board_inspection.get("geometry", {})
    layers = board_inspection.get("layers", {})
    asm = board_inspection.get("assembly", {})
    feat = board_inspection.get("process_features", {})

    width_mm = _resolve_dim_mm(order, geom, "override_width_mm", "raw_width_mm", "width_mm")
    height_mm = _resolve_dim_mm(order, geom, "override_height_mm", "raw_height_mm", "height_mm")
    thickness_mm = order.get("thickness_mm", geom.get("thickness_mm"))
    declared_layers = order.get("copper_layers", layers.get("declared_copper_count"))
    effective_layers = layers.get("effective_copper_count", declared_layers)
    empty_layers = layers.get("empty_copper_layers", [])

    # Default values apply ONLY when keys are absent from order_config (explicit null/"" is validated!).
    soldermask = _normalize_color(order["soldermask_color"]) if "soldermask_color" in order else "green"
    surface_finish = _normalize_finish(order["surface_finish"]) if "surface_finish" in order else "OSP"
    surface_finish_source = "explicit" if "surface_finish" in order else "default_omitted_OSP"
    quantity = order["pcb_quantity"] if "pcb_quantity" in order else 5
    if type(quantity) is not int or quantity <= 0:
        raise ValueError(f"pcb_quantity 必须是正整数，当前值：{quantity!r}")
    customer_panelize = bool(order.get("customer_panelize", asm.get("panelize_enabled", False)))
    factory_internal_panel = bool(order.get("factory_internal_panel", False))
    impedance_control = bool(order.get("impedance_control", False))
    enig_area_pct = order.get("enig_area_pct")
    material = order["material"].strip().upper() if "material" in order else "FR-4"

    mounting_sides = order.get("mounting_sides", asm.get("mounting_sides", "none"))
    tiny_packages = feat.get("tiny_packages", [])
    fine_pitch_ics = feat.get("fine_pitch_ics", [])
    bga_components = feat.get("bga_components", [])
    min_ic_pitch_mm = order.get("min_ic_pitch_mm", feat.get("min_ic_pitch_mm"))
    min_bga_pitch_mm = order.get("min_bga_pitch_mm", feat.get("min_bga_pitch_mm"))
    min_bga_pad_mm = order.get("min_bga_pad_mm", feat.get("min_bga_pad_mm"))
    drill_density = order.get("drill_density_per_m2", feat.get("drill_density_per_m2"))
    min_trace_mil = order.get("min_trace_width_mil", feat.get("min_trace_width_mil"))

    # ------------------------------------------------------------------
    # 1. 2026 PCB Free Proofing Coupon Gate
    # ------------------------------------------------------------------
    coupon_findings: list[dict[str, Any]] = []
    coupon_blockers = 0
    coupon_reviews = 0

    def add_coupon(code: str, severity: str, message: str, evidence: Any = None) -> None:
        nonlocal coupon_blockers, coupon_reviews
        if severity == "error":
            coupon_blockers += 1
        elif severity == "warning":
            coupon_reviews += 1
        coupon_findings.append({"code": code, "severity": severity, "message": message, "evidence": evidence})

    # Material & layer count
    if material != "FR-4":
        add_coupon("NON_FR4_MATERIAL", "error", f"基材为 {material}，2026 免费打样券仅限 FR-4 工艺", {"material": material})

    if declared_layers is None:
        add_coupon("UNKNOWN_LAYERS", "warning", "未能识别有效铜层数，无法确认免费券档位")
    elif declared_layers not in pcb_r["allowed_copper_layers"]:
        add_coupon(
            "LAYER_COUNT_OUT_OF_RANGE",
            "error",
            f"申报铜层数为 {declared_layers} 层，超出 2026 免费打样券支持的 {pcb_r['allowed_copper_layers']} 层范围",
            {"declared_copper_layers": declared_layers},
        )

    if empty_layers:
        add_coupon(
            "EMPTY_INNER_COPPER_LAYER",
            "warning",
            f"检出 {len(empty_layers)} 个空白铜层（声明 {declared_layers} 层，实际仅 {effective_layers} 层有铜），请核实是否存在假多层配置",
            {"empty_layers": [e.get("layer_name") for e in empty_layers]},
        )

    # Board dimensions: 10 <= L, W <= 100 mm
    min_s = float(pcb_r["min_side_mm"])
    max_s = float(pcb_r["max_side_mm"])
    if width_mm is None or height_mm is None:
        add_coupon("UNKNOWN_DIMENSIONS", "warning", "缺少板框长宽尺寸，无法判定 10×10–100×100 mm 免费券边界")
    else:
        if width_mm < min_s or height_mm < min_s:
            add_coupon(
                "SIZE_BELOW_MIN_10MM",
                "error",
                f"板框尺寸 {_fmt_dim_mm(width_mm, min_s)} × {_fmt_dim_mm(height_mm, min_s)} mm 存在小于 {min_s} mm 的边，触发最小单片边长红线，无法使用免费打样券",
                {"width_mm": width_mm, "height_mm": height_mm, "min_side_mm": min_s},
            )
        if width_mm > max_s or height_mm > max_s:
            add_coupon(
                "SIZE_ABOVE_MAX_100MM",
                "error",
                f"板框尺寸 {_fmt_dim_mm(width_mm, max_s)} × {_fmt_dim_mm(height_mm, max_s)} mm 超出 {max_s} × {max_s} mm 免费券上限",
                {"width_mm": width_mm, "height_mm": height_mm, "max_side_mm": max_s},
            )

    # Thickness & soldermask color by layer tier (2026-11-17: 1L/4L/6L green-only, 2L mixed color ok)
    tier_1 = pcb_r.get("layer_1") or pcb_r["layer_1_2"]
    tier_2 = pcb_r.get("layer_2") or pcb_r["layer_1_2"]
    if declared_layers == 1:
        if thickness_mm is None:
            add_coupon("UNKNOWN_THICKNESS", "warning", "板厚未知，需确认是否在 0.8 / 1.0 / 1.2 / 1.6 mm 免费档内")
        elif not _approx_in(thickness_mm, tier_1["allowed_thickness_mm"]):
            add_coupon(
                "THICKNESS_NOT_FREE_1_2L",
                "error",
                f"1 层板厚 {thickness_mm} mm 不在免费券支持范围 {tier_1['allowed_thickness_mm']} mm 内",
                {"thickness_mm": thickness_mm},
            )
        if soldermask not in tier_1["allowed_soldermask"]:
            add_coupon(
                "SOLDERMASK_NOT_GREEN_1L",
                "error",
                f"单面板免费打样券仅支持绿油（green），当前阻焊色为 '{soldermask}'（server_guide_65083.html 2026-11-17）",
                {"soldermask_color": soldermask, "required": "green"},
            )
    elif declared_layers == 2:
        if thickness_mm is None:
            add_coupon("UNKNOWN_THICKNESS", "warning", "板厚未知，需确认是否在 0.8 / 1.0 / 1.2 / 1.6 mm 免费档内")
        elif not _approx_in(thickness_mm, tier_2["allowed_thickness_mm"]):
            add_coupon(
                "THICKNESS_NOT_FREE_1_2L",
                "error",
                f"2 层板厚 {thickness_mm} mm 不在免费券支持范围 {tier_2['allowed_thickness_mm']} mm 内",
                {"thickness_mm": thickness_mm},
            )
        if soldermask not in tier_2["allowed_soldermask"]:
            add_coupon(
                "SOLDERMASK_NOT_FREE_1_2L",
                "error",
                f"阻焊色 '{soldermask}' 不在双面板免费券标准色范围内",
                {"soldermask_color": soldermask},
            )
    elif declared_layers in (4, 6):
        tier = pcb_r["layer_4_6"]
        if thickness_mm is None:
            add_coupon("UNKNOWN_THICKNESS", "warning", "4/6 层板厚未知，免费券强制要求 1.6 mm")
        elif not _approx_in(thickness_mm, tier["allowed_thickness_mm"]):
            add_coupon(
                "THICKNESS_NOT_FREE_4_6L",
                "error",
                f"4/6 层板厚 {thickness_mm} mm 不满足免费券强制 1.6 mm 要求",
                {"thickness_mm": thickness_mm, "required_mm": 1.6},
            )
        if soldermask not in tier["allowed_soldermask"]:
            add_coupon(
                "SOLDERMASK_NOT_GREEN_4_6L",
                "error",
                f"4/6 层免费打样券强制要求绿油（green），当前阻焊色为 '{soldermask}'",
                {"soldermask_color": soldermask, "required": "green"},
            )

    # Single-piece 5 pcs / panelization / impedance control
    if quantity != int(pcb_r["free_quantity"]):
        add_coupon(
            "QUANTITY_NOT_5",
            "error",
            f"下单片数为 {quantity} 片，2026 免费打样券仅支持单片 5 片出货",
            {"pcb_quantity": quantity},
        )
    if customer_panelize:
        add_coupon(
            "CUSTOMER_PANELIZE_BREAKS_COUPON",
            "error",
            "启用了客户拼板出货，直接击穿 2026 免费打样券“仅限单片出货”条款（注：工厂内部拼板不影响，客户拼板不可用券）",
            {"customer_panelize": True, "factory_internal_panel": factory_internal_panel},
        )
    elif factory_internal_panel:
        add_coupon(
            "FACTORY_INTERNAL_PANEL_OK",
            "info",
            "已声明为工厂内部拼板而非客户拼板出货，不触发客户拼板拒券条款",
            {"factory_internal_panel": True},
        )
    if impedance_control:
        add_coupon(
            "IMPEDANCE_CONTROL_BREAKS_COUPON",
            "error",
            "勾选了阻抗控制，2026 免费打样券不支持阻抗控制",
            {"impedance_control": True},
        )

    # P1-01: validate user-requested surface_finish FIRST, before BGA forced ENIG override!
    allowed_free_finishes = {
        str(f).strip().upper() for f in pcb_r.get("allowed_free_surface_finish", ["OSP", "ENIG"])
    }
    known_unsupported_finishes = {
        str(f).strip().upper()
        for f in pcb_r.get(
            "known_unsupported_free_surface_finish",
            ["HASL", "LEAD_FREE_HASL", "IMMERSION_SILVER", "IMMERSION_TIN", "HARD_GOLD", "GOLD_FINGER"],
        )
    }

    if surface_finish is None or surface_finish == "":
        requested_finish_status = "unknown"
        req_finish_display = "<null>" if surface_finish is None else "<empty>"
    elif surface_finish in allowed_free_finishes:
        requested_finish_status = "allowed_free"
        req_finish_display = surface_finish
    elif surface_finish in known_unsupported_finishes:
        requested_finish_status = "known_unsupported"
        req_finish_display = surface_finish
    else:
        requested_finish_status = "unknown"
        req_finish_display = surface_finish

    if requested_finish_status == "unknown":
        add_coupon(
            "SURFACE_FINISH_UNKNOWN",
            "warning",
            f"请求的表面处理 '{req_finish_display}' 为空或未识别，不在 2026 免费打样券白名单"
            f"（{', '.join(sorted(allowed_free_finishes))}）内，需人工确认",
            {
                "requested_surface_finish": surface_finish,
                "surface_finish_source": surface_finish_source,
                "allowed_free_surface_finish": sorted(allowed_free_finishes),
            },
        )
    elif surface_finish in ("HASL", "LEAD_FREE_HASL"):
        cancel_date = pcb_r.get("hasl_coupon_cancelled_date", "2026-08-07")
        add_coupon(
            "HASL_FREE_COUPON_CANCELLED",
            "error",
            f"表面处理为 {surface_finish}：产线仍可付费制造，但自 {cancel_date} 起国内站喷锡免费打样券已全面取消，"
            "由 OSP 全面替代（q7i62511.html）；请改选 OSP 以使用免费打样券",
            {"requested_surface_finish": surface_finish, "cancelled_date": cancel_date},
        )
    elif requested_finish_status == "known_unsupported":
        add_coupon(
            "SURFACE_FINISH_NOT_FREE_COUPON",
            "error",
            f"表面处理为 {surface_finish}：不在 2026 免费打样券允许白名单"
            f"（{', '.join(sorted(allowed_free_finishes))}）内，无法核销免费券",
            {
                "requested_surface_finish": surface_finish,
                "allowed_free_surface_finish": sorted(allowed_free_finishes),
            },
        )

    # BGA <= 0.25 mm pad forced ENIG (never masks invalid/unsupported requested_surface_finish!)
    bga_max_pad_trigger = float(pcb_r["bga_forced_enig_max_pad_mm"])
    forced_enig_by_bga = min_bga_pad_mm is not None and min_bga_pad_mm <= bga_max_pad_trigger
    effective_finish = "ENIG" if forced_enig_by_bga else surface_finish

    if forced_enig_by_bga:
        bga_refs = [b["designator"] for b in bga_components] or ["order_override"]
        if requested_finish_status == "unknown":
            add_coupon(
                "BGA_FORCED_ENIG_REQUIRES_CONFIRMATION",
                "warning",
                f"检出 BGA 焊盘直径 {min_bga_pad_mm:.3f} mm ≤ {bga_max_pad_trigger} mm（位号：{', '.join(bga_refs)}），"
                f"工艺需强制升级为沉金（ENIG）；但原始请求表面处理 '{req_finish_display}' 为空或未识别，禁止掩盖原输入错误，请先修正并明确确认切 ENIG",
                {
                    "min_bga_pad_mm": min_bga_pad_mm,
                    "requested_surface_finish": surface_finish,
                    "bga_refs": bga_refs,
                },
            )
        elif surface_finish in ("OSP", "HASL", "LEAD_FREE_HASL") or requested_finish_status == "known_unsupported":
            add_coupon(
                "BGA_FORCED_ENIG_CONFLICT",
                "error",
                f"检出 BGA 焊盘直径 {min_bga_pad_mm:.3f} mm ≤ {bga_max_pad_trigger} mm（位号：{', '.join(bga_refs)}），"
                f"工艺将强制升级为沉金（ENIG），与原始请求表面处理 {req_finish_display} 冲突且需明确确认切 ENIG",
                {"min_bga_pad_mm": min_bga_pad_mm, "selected_finish": surface_finish, "bga_refs": bga_refs},
            )
        else:
            add_coupon(
                "BGA_REQUIRES_ENIG_CONFIRMED",
                "info",
                f"检出 BGA 焊盘 ≤ {bga_max_pad_trigger} mm，已按沉金（ENIG）工艺评估",
                {"min_bga_pad_mm": min_bga_pad_mm, "bga_refs": bga_refs},
            )

    if effective_finish == "ENIG":
        if declared_layers == 1 and not tier_1.get("allow_enig_free", False):
            add_coupon(
                "ENIG_NOT_FREE_1L",
                "error",
                "单面板不支持沉金免费打样券（server_guide_65083.html 2026-11-17）；产线仍可付费制造，或改用双面板沉金券/OSP 免费券",
                {"declared_copper_layers": 1, "effective_finish": "ENIG"},
            )
        if enig_area_pct is None:
            add_coupon(
                "ENIG_AREA_UNKNOWN",
                "warning",
                "工艺为沉金（ENIG）但未提供沉金面积占比（enig_area_pct）：≤ 20% 可用沉金免费券，> 20% 失券，> 30% 触发付费加价",
                {"effective_finish": "ENIG"},
            )
        else:
            area_val = float(enig_area_pct)
            if area_val > float(pcb_r["enig_free_max_area_pct"]):
                add_coupon(
                    "ENIG_AREA_EXCEEDS_FREE_20PCT",
                    "error",
                    f"沉金面积占比 {area_val:.1f}% 超过免费门槛 {pcb_r['enig_free_max_area_pct']:.0f}%，无法使用沉金免费券",
                    {"enig_area_pct": area_val},
                )

    # 2026-12-16 non-blocking coupon policy notices
    if declared_layers == 6 and not pcb_r.get("layer_6_requires_photo", False):
        add_coupon(
            "LAYER_6_NO_PHOTO_REQUIRED",
            "info",
            "2026-12-16 起已取消 6 层板（沉金+盘中孔）免费打样强制晒图要求；6 层券每月限 1 张（与 FR-4/铝基板/FPC 共享每月 2 张总额度）",
            {"layer_6_requires_photo": False, "monthly_coupon_quota": pcb_r.get("monthly_coupon_quota", 2)},
        )
    if effective_finish == "ENIG" and declared_layers in (1, 2, 4) and not pcb_r.get("enig_1_4l_requires_exam", False):
        add_coupon(
            "ENIG_1_4L_NO_EXAM_REQUIRED",
            "info",
            "2026-12-16 起已取消 1–4 层板领取沉金券需完成题库考试的要求；沉金券每月限 1 张（与 FR-4/铝基板/FPC 共享每月 2 张总额度）",
            {"enig_1_4l_requires_exam": False, "monthly_coupon_quota": pcb_r.get("monthly_coupon_quota", 2)},
        )

    coupon_status = "ineligible" if coupon_blockers > 0 else "needs_review" if coupon_reviews > 0 else "eligible"

    # ------------------------------------------------------------------
    # 2. 2026 Economic SMT Admission Gate
    # ------------------------------------------------------------------
    smt_findings: list[dict[str, Any]] = []
    smt_blockers = 0
    smt_reviews = 0

    def add_smt(code: str, severity: str, message: str, evidence: Any = None) -> None:
        nonlocal smt_blockers, smt_reviews
        if severity == "error":
            smt_blockers += 1
        elif severity == "warning":
            smt_reviews += 1
        smt_findings.append({"code": code, "severity": severity, "message": message, "evidence": evidence})

    if mounting_sides == "both":
        add_smt(
            "DOUBLE_SIDED_SMD",
            "error",
            f"检测到双面贴片（顶层 {asm.get('top_smd_count', '?')} 颗 + 底层 {asm.get('bottom_smd_count', '?')} 颗），被踢出经济型 SMT，必须升级标准型 SMT",
            {"mounting_sides": mounting_sides},
        )

    smt_min_s = float(smt_r["min_side_mm"])
    if width_mm is None or height_mm is None:
        add_smt("UNKNOWN_DIMENSIONS", "warning", "缺少板框尺寸，无法核验经济型 SMT ≥ 10 × 10 mm 要求")
    elif width_mm < smt_min_s or height_mm < smt_min_s:
        add_smt(
            "SMT_SIZE_BELOW_10MM",
            "error",
            f"板框 {_fmt_dim_mm(width_mm, smt_min_s)} × {_fmt_dim_mm(height_mm, smt_min_s)} mm 存在小于 {smt_min_s} mm 的边，不满足经济型 SMT 最小尺寸",
            {"width_mm": width_mm, "height_mm": height_mm},
        )

    if thickness_mm is None:
        add_smt("UNKNOWN_THICKNESS", "warning", "板厚未知，经济型 SMT 仅支持 0.8 / 1.0 / 1.2 / 1.6 mm")
    elif not _approx_in(thickness_mm, smt_r["allowed_thickness_mm"]):
        add_smt(
            "SMT_THICKNESS_UNSUPPORTED",
            "error",
            f"板厚 {thickness_mm} mm 偏离经济型 SMT 支持档位 {smt_r['allowed_thickness_mm']} mm，需走标准型",
            {"thickness_mm": thickness_mm},
        )

    if tiny_packages:
        refs = [p["designator"] for p in tiny_packages]
        add_smt(
            "TINY_PACKAGE_0201_OR_BELOW",
            "error",
            f"检出 0201 及以下超小封装器件（{', '.join(refs)}），被踢出经济型 SMT，须走标准型",
            {"tiny_packages": tiny_packages},
        )

    if min_ic_pitch_mm is not None and min_ic_pitch_mm <= float(smt_r["min_ic_pitch_mm"]):
        refs = [x["designator"] for x in fine_pitch_ics if (x.get("min_pitch_mm") or 99) <= float(smt_r["min_ic_pitch_mm"])]
        add_smt(
            "FINE_PITCH_IC_LE_035MM",
            "error",
            f"检出细间距芯片引脚间距 {min_ic_pitch_mm:.3f} mm ≤ {smt_r['min_ic_pitch_mm']} mm（位号：{', '.join(refs) or 'override'}），被踢出经济型 SMT",
            {"min_ic_pitch_mm": min_ic_pitch_mm, "refs": refs},
        )

    if min_bga_pitch_mm is not None and min_bga_pitch_mm <= float(smt_r["min_bga_pitch_mm"]):
        refs = [x["designator"] for x in bga_components if (x.get("min_pitch_mm") or 99) <= float(smt_r["min_bga_pitch_mm"])]
        add_smt(
            "FINE_PITCH_BGA_LE_040MM",
            "error",
            f"检出 BGA 球间距 {min_bga_pitch_mm:.3f} mm ≤ {smt_r['min_bga_pitch_mm']} mm（位号：{', '.join(refs) or 'override'}），被踢出经济型 SMT",
            {"min_bga_pitch_mm": min_bga_pitch_mm, "refs": refs},
        )

    if soldermask not in smt_r["supported_soldermask"]:
        add_smt(
            "SMT_SOLDERMASK_UNSUPPORTED",
            "error",
            f"阻焊色 '{soldermask}' 不在经济型 SMT 支持列表内，需走标准型",
            {"soldermask_color": soldermask},
        )

    if requested_finish_status == "unknown":
        add_smt(
            "SMT_SURFACE_FINISH_UNKNOWN",
            "warning",
            f"请求的表面处理 '{req_finish_display}' 为空或未识别，无法核验经济型 SMT 表面处理支持情况",
            {"requested_surface_finish": surface_finish},
        )
    elif effective_finish not in smt_r["supported_surface_finish"]:
        add_smt(
            "SMT_FINISH_UNSUPPORTED",
            "error",
            f"表面处理 '{effective_finish}' 不在经济型 SMT 支持列表内，需走标准型",
            {"effective_finish": effective_finish},
        )

    special_process_labels = {
        "moisture_sensitive": "潮敏器件",
        "low_mid_temp_reflow": "中低温回流焊",
        "sink_board": "沉板结构",
        "clip_board": "夹板式结构",
    }
    triggered_special = [key for key in special_process_labels if bool(order.get(key, False))]
    if triggered_special:
        labels = "、".join(special_process_labels[k] for k in triggered_special)
        reflow_c = smt_r.get("reflow_temp_c", 255)
        reflow_tol = smt_r.get("reflow_temp_tol_c", 5)
        add_smt(
            "ECO_SPECIAL_PROCESS_UNSUPPORTED",
            "error",
            f"检出经济型 SMT 不支持的特殊工艺（{labels}）；经济型回流焊固定 {reflow_c}±{reflow_tol}℃，必须升级标准型 SMT（server_guide_30669.html 2026-08-31）",
            {"triggered_processes": triggered_special, "reflow_temp_c": reflow_c, "reflow_temp_tol_c": reflow_tol},
        )

    eco_smt_status = "ineligible" if smt_blockers > 0 else "needs_review" if smt_reviews > 0 else "eligible"

    # ------------------------------------------------------------------
    # 3. Small-board < 70 x 70 mm + Standard SMT Panelization Coupling & 70mm Operator Conflict
    # ------------------------------------------------------------------
    std_min_s = float(smt_r["standard_smt_min_side_mm"])
    std_op_conflict = smt_r.get("standard_smt_min_side_operator_conflict")
    std_min_note = smt_r.get("standard_smt_min_side_note")
    min_board_side = (
        min(float(width_mm), float(height_mm)) if (width_mm is not None and height_mm is not None) else None
    )
    hit_exact_70 = min_board_side is not None and min_board_side == std_min_s
    boundary_70_notice: dict[str, Any] | None = None
    if std_op_conflict:
        boundary_70_notice = {
            "threshold_mm": std_min_s,
            "operator_conflict": list(std_op_conflict),
            "hit_exact_boundary": hit_exact_70,
            "note": std_min_note
            or f"标准型 SMT 最小边长 {std_min_s:g} mm 存在 {std_op_conflict} 口径冲突，边界尺寸需登录下单页或客服确认",
        }
        if hit_exact_70:
            add_smt(
                "STANDARD_SMT_70MM_BOUNDARY_CONFLICT",
                "warning" if eco_smt_status == "ineligible" else "info",
                f"【{std_min_s:g} mm 边界口径冲突】当前最小边长恰好 {min_board_side:g} mm，"
                f"官方规则存在 {std_op_conflict} 冲突（{boundary_70_notice['note']}），请登录下单页核实是否须拼板",
                boundary_70_notice,
            )
            if eco_smt_status == "ineligible":
                # Keep eco_smt_status ineligible while recording smt_reviews > 0 for exit code 2.
                pass

    is_small_board_lt_70 = min_board_side is not None and min_board_side < std_min_s
    coupling_alert: dict[str, Any] | None = None
    conflict_suffix = f"（注意：规则对 {std_min_s:g} mm 边界存在 {std_op_conflict} 口径冲突：{std_min_note}）" if std_op_conflict else ""
    if is_small_board_lt_70:
        if eco_smt_status == "ineligible":
            coupling_alert = {
                "triggered": True,
                "severity": "error",
                "message": (
                    f"【小板拼板耦合陷阱】当前板框 {_fmt_dim_mm(width_mm, std_min_s)} × {_fmt_dim_mm(height_mm, std_min_s)} mm 存在边长 < {std_min_s:.0f} mm，"
                    "但因上述工艺原因已被踢出经济型 SMT，必须升级标准型 SMT（要求长宽均 ≥ 70 mm，可加工艺边或拼板）。"
                    f"若采用客户拼板补足 70 × 70 mm，将同步击穿 2026 PCB 免费打样券“单片出货”条款！{conflict_suffix}"
                ),
                "width_mm": width_mm,
                "height_mm": height_mm,
                "standard_smt_min_side_mm": std_min_s,
            }
        elif eco_smt_status == "eligible":
            coupling_alert = {
                "triggered": True,
                "severity": "info",
                "message": (
                    f"【小板 70×70 边界提示】当前板框 {_fmt_dim_mm(width_mm, std_min_s)} × {_fmt_dim_mm(height_mm, std_min_s)} mm 小于标准型 SMT 最小边长 {std_min_s:.0f} mm。"
                    "当前满足经济型 SMT 无需拼板；若后续改为双面贴片或特殊工艺被迫升级标准型并采用客户拼板，"
                    f"将同步失去免费打样券资格。{conflict_suffix}"
                ),
                "width_mm": width_mm,
                "height_mm": height_mm,
                "standard_smt_min_side_mm": std_min_s,
            }
        else:
            coupling_alert = {
                "triggered": True,
                "severity": "warning",
                "message": (
                    f"【小板 70×70 边界待核实】当前板框 {_fmt_dim_mm(width_mm, std_min_s)} × {_fmt_dim_mm(height_mm, std_min_s)} mm 小于标准型 SMT 最小边长 {std_min_s:.0f} mm，"
                    "且经济型 SMT 准入尚未确认，不能承诺免拼板或经济型放行；"
                    "请先核实表面处理/板厚等缺失或未识别参数后，再判断是否须升级标准型、加工艺边或拼板。"
                    f"{conflict_suffix}"
                ),
                "width_mm": width_mm,
                "height_mm": height_mm,
                "standard_smt_min_side_mm": std_min_s,
            }

    # ------------------------------------------------------------------
    # 4. Hidden Surcharges
    # ------------------------------------------------------------------
    surcharges: list[dict[str, Any]] = []
    if drill_density is not None and float(drill_density) > float(sur_r["max_drill_density_per_m2"]):
        surcharges.append(
            {
                "code": "HIGH_DRILL_DENSITY",
                "severity": "warning",
                "message": (
                    f"钻孔密度 {drill_density:,.1f} 孔/m² 超过 {sur_r['max_drill_density_per_m2']:,} 孔/m² 阈值，"
                    "可能触发高密钻孔隐性加价"
                ),
                "evidence": {"drill_density_per_m2": drill_density},
            }
        )
    if min_trace_mil is not None and float(min_trace_mil) < float(sur_r["multilayer_min_trace_width_mil"]):
        min_10p = int(sur_r.get("multilayer_10p_min_layers", 10))
        if declared_layers in sur_r["multilayer_surcharge_layers"]:
            surcharges.append(
                {
                    "code": "MULTILAYER_FINE_TRACE_LT_3_5MIL",
                    "severity": "warning",
                    "message": (
                        f"{declared_layers} 层板最小线宽 {min_trace_mil} mil < {sur_r['multilayer_min_trace_width_mil']} mil，"
                        f"触发 4–8 层细线宽加价约 +{sur_r['multilayer_fine_trace_surcharge_pct']}%（server_guide_53841.html 2026-09-15）"
                    ),
                    "evidence": {"layers": declared_layers, "min_trace_width_mil": min_trace_mil, "surcharge_pct": sur_r["multilayer_fine_trace_surcharge_pct"]},
                }
            )
        elif declared_layers is not None and int(declared_layers) >= min_10p:
            pct_10p = int(sur_r.get("multilayer_10p_fine_trace_surcharge_pct", 30))
            surcharges.append(
                {
                    "code": "MULTILAYER_10P_FINE_TRACE_LT_3_5MIL",
                    "severity": "warning",
                    "message": (
                        f"{declared_layers} 层板最小线宽 {min_trace_mil} mil < {sur_r['multilayer_min_trace_width_mil']} mil，"
                        f"触发 10 层及以上细线宽加价约 +{pct_10p}%（server_guide_53841.html 2026-09-15）"
                    ),
                    "evidence": {"layers": declared_layers, "min_trace_width_mil": min_trace_mil, "surcharge_pct": pct_10p},
                }
            )
    if width_mm is not None and height_mm is not None:
        max_dim = max(float(width_mm), float(height_mm))
        min_dim = min(float(width_mm), float(height_mm))
        oversize_mm = float(sur_r.get("oversize_board_length_mm", 600.0))
        if max_dim >= oversize_mm:
            surcharges.append(
                {
                    "code": "OVERSIZE_BOARD_GE_600MM",
                    "severity": "warning",
                    "message": (
                        f"板长 {_fmt_dim_mm(max_dim, oversize_mm)} mm ≥ {oversize_mm:g} mm，样板每款加收 ¥200 超大工程费（server_guide_53841.html 2026-09-15）"
                    ),
                    "evidence": {"max_side_mm": max_dim, "sample_surcharge_fen": sur_r.get("oversize_sample_surcharge_fen", 20000)},
                }
            )
        micro_mm = float(sur_r.get("micro_vcut_min_side_mm", 15.0))
        if min_dim < micro_mm:
            surcharges.append(
                {
                    "code": "MICRO_VCUT_LT_15MM",
                    "severity": "warning",
                    "message": (
                        f"单边尺寸 {_fmt_dim_mm(min_dim, micro_mm)} mm < {micro_mm:g} mm，触发微割费条件（具体费表属官网图片表，待登录核实）"
                    ),
                    "evidence": {"min_side_mm": min_dim, "threshold_mm": micro_mm},
                }
            )
        small_ship_mm = float(sur_r.get("small_board_single_ship_max_side_mm", 30.0))
        if quantity != int(pcb_r["free_quantity"]) and max_dim <= small_ship_mm:
            surcharges.append(
                {
                    "code": "SMALL_BOARD_SINGLE_SHIP_LE_30MM",
                    "severity": "warning",
                    "message": (
                        f"非 5 片订单且单片最大边 {_fmt_dim_mm(max_dim, small_ship_mm)} mm ≤ {small_ship_mm:g} mm，批量单片出货可能触发小板出货加价"
                    ),
                    "evidence": {"max_side_mm": max_dim, "pcb_quantity": quantity, "threshold_mm": small_ship_mm},
                }
            )
    flying_probe_pts = order.get("flying_probe_test_points", feat.get("flying_probe_test_points"))
    fp_threshold = int(sur_r.get("flying_probe_over_points_threshold", 8000))
    if flying_probe_pts is not None and int(flying_probe_pts) >= fp_threshold:
        surcharges.append(
            {
                "code": "FLYING_PROBE_GE_8000_PTS",
                "severity": "warning",
                "message": (
                    f"飞针测试点 {int(flying_probe_pts):,} 点 ≥ {fp_threshold:,} 点，触发超点飞针测试费（具体费表属官网图片表，待登录核实）"
                ),
                "evidence": {"flying_probe_test_points": int(flying_probe_pts), "threshold": fp_threshold},
            }
        )
    slot_08 = order.get("slot_milling_0_8_1_0_m_per_m2")
    slot_10 = order.get("slot_milling_gt_1_0_m_per_m2")
    thr_08 = float(sur_r.get("slot_milling_0_8_1_0_m_per_m2", 80.0))
    thr_10 = float(sur_r.get("slot_milling_gt_1_0_m_per_m2", 120.0))
    if (slot_08 is not None and float(slot_08) >= thr_08) or (slot_10 is not None and float(slot_10) >= thr_10):
        surcharges.append(
            {
                "code": "HIGH_SLOT_MILLING_DENSITY",
                "severity": "warning",
                "message": (
                    f"锣槽密度达到铣边费触发门槛（0.8–1.0 mm ≥ {thr_08:g} m/㎡ 或 >1.0 mm ≥ {thr_10:g} m/㎡），具体费表待登录核实"
                ),
                "evidence": {
                    "slot_milling_0_8_1_0_m_per_m2": slot_08,
                    "slot_milling_gt_1_0_m_per_m2": slot_10,
                },
            }
        )
    if effective_finish == "ENIG" and enig_area_pct is not None:
        if float(enig_area_pct) > float(sur_r["enig_area_surcharge_pct_threshold"]):
            enig_ref = sur_r.get("enig_area_paid_reference")
            ref_hint = (
                "（参考基准 q7i58163.html：1U 140元/㎡ + 5.6元/%·㎡，2U 240元/㎡ + 11.2元/%·㎡，金价 1000 元/克基准动态调整，不自动写入整数分总额）"
                if enig_ref
                else ""
            )
            surcharges.append(
                {
                    "code": "ENIG_AREA_SURCHARGE_GT_30PCT",
                    "severity": "warning",
                    "message": (
                        f"沉金面积占比 {float(enig_area_pct):.1f}% > {sur_r['enig_area_surcharge_pct_threshold']:.0f}%，"
                        f"将触发大面积沉金额外付费加价{ref_hint}"
                    ),
                    "evidence": {"enig_area_pct": float(enig_area_pct), "paid_reference": enig_ref},
                }
            )

    # ------------------------------------------------------------------
    # 5. Three-state Manufacturability (distinct from coupon eligibility!)
    # ------------------------------------------------------------------
    manuf_notes: list[str] = []
    below_min_10 = width_mm is not None and height_mm is not None and (width_mm < 10.0 or height_mm < 10.0)
    has_missing_manuf_inputs = (
        width_mm is None
        or height_mm is None
        or thickness_mm is None
        or declared_layers is None
        or requested_finish_status == "unknown"
        or eco_smt_status == "needs_review"
    )
    if below_min_10:
        manufacturable = "ineligible"
        manuf_notes.append("单片边长 < 10 mm，不可直接单片上产线，需加工艺边或拼板后方可生产")
    elif has_missing_manuf_inputs:
        manufacturable = "needs_review"
        manuf_notes.append("尺寸、板厚、铜层或表面处理等关键参数未确认，暂无法承诺可生产或经济型产线准入")
    else:
        manufacturable = "eligible"

    if effective_finish in ("HASL", "LEAD_FREE_HASL"):
        manuf_notes.append("喷锡（HASL/LEAD_FREE_HASL）产线仍可付费制造，仅 2026 免费打样券已取消并由 OSP 替代")
    if below_min_10:
        recommended_smt_tier = "needs_panelization"
    elif eco_smt_status == "ineligible":
        recommended_smt_tier = "standard"
        manuf_notes.append("经济型 SMT 不可接单，需改走标准型 SMT 产线")
    elif manufacturable == "needs_review":
        recommended_smt_tier = "needs_review"
    else:
        recommended_smt_tier = "economic"
        if is_small_board_lt_70:
            manuf_notes.append(
                f"当前满足已核验的经济型 SMT 规则；当前板框小于标准型 SMT 最小边长 {std_min_s:g} mm，"
                "若改走标准型须核实工艺边/拼板及对应订单条件"
            )
        elif hit_exact_70:
            manuf_notes.append(
                f"当前满足已核验的经济型 SMT 规则；最小边长恰好命中标准型 SMT {std_min_s:g} mm 最小边长 `>` / `≥` 口径冲突边界，"
                "是否须拼板需以下单页或客服确认为准"
            )
        else:
            manuf_notes.append(
                f"当前满足已核验的经济型 SMT 规则；尺寸已高于标准型 SMT {std_min_s:g} mm 最小边长阈值，"
                "若改走标准型仍须以对应工艺与订单条件为准"
            )

    if boundary_70_notice and boundary_70_notice["hit_exact_boundary"]:
        manuf_notes.append(boundary_70_notice["note"])

    result = {
        "rules_version": rules["version"],
        "rules_verified_date": rules["verified_date"],
        "region": rules["region"],
        "disclaimer": rules["disclaimer"],
        "evaluated_params": {
            "width_mm": width_mm,
            "height_mm": height_mm,
            "thickness_mm": thickness_mm,
            "declared_copper_layers": declared_layers,
            "effective_copper_layers": effective_layers,
            "soldermask_color": soldermask,
            "requested_surface_finish": surface_finish,
            "surface_finish_source": surface_finish_source,
            "effective_surface_finish": effective_finish,
            "pcb_quantity": quantity,
            "customer_panelize": customer_panelize,
            "factory_internal_panel": factory_internal_panel,
            "impedance_control": impedance_control,
            "enig_area_pct": enig_area_pct,
            "mounting_sides": mounting_sides,
        },
        "fab_manufacturability": {
            "manufacturable": manufacturable,
            "recommended_smt_tier": recommended_smt_tier,
            "notes": manuf_notes,
        },
        "free_pcb_coupon_2026": {
            "status": coupon_status,
            "blocker_count": coupon_blockers,
            "review_count": coupon_reviews,
            "findings": coupon_findings,
        },
        "economic_smt_2026": {
            "status": eco_smt_status,
            "blocker_count": smt_blockers,
            "review_count": smt_reviews,
            "findings": smt_findings,
        },
        "small_board_panel_coupling": coupling_alert,
        "standard_smt_70mm_boundary_notice": boundary_70_notice,
        "hidden_surcharges": surcharges,
    }
    result["gate_decision"] = decide_fab_gates(board_inspection, result).to_dict()
    return result
