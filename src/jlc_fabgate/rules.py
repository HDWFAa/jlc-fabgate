"""2026 JLC CN PCB free-coupon & Economic SMT process gate engine (Stage 2 / v0.3).

Strictly separates:
1. Process manufacturability (can the factory make it?)
2. 2026 PCB free-coupon eligibility (can the free proofing coupon be redeemed?)
3. 2026 Economic SMT eligibility (can it use the economic SMT line?)
4. Hidden surcharges & <70x70 mm small-board panelization coupling warnings.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DEFAULT_RULES_PATH = Path(__file__).resolve().parents[2] / "data" / "rules_2026_cn.json"


def load_rules(rules_path: Path | None = None) -> dict[str, Any]:
    path = rules_path or DEFAULT_RULES_PATH
    return json.loads(path.read_text(encoding="utf-8"))


def _approx_in(value: float | None, allowed: list[float], tol: float = 0.08) -> bool:
    if value is None:
        return False
    return any(abs(value - target) <= tol for target in allowed)


def _normalize_color(raw: str | None) -> str:
    val = (raw or "green").strip().lower()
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


def _normalize_finish(raw: str | None) -> str:
    val = (raw or "HASL").strip().upper()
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


def check_fab_gates(
    board_inspection: dict[str, Any],
    order_config: dict[str, Any] | None = None,
    rules_path: Path | None = None,
) -> dict[str, Any]:
    """Evaluate 2026 PCB free-coupon gate, Economic SMT gate, and hidden surcharges."""
    rules = load_rules(rules_path)
    order = order_config or {}
    pcb_r = rules["pcb_free_coupon_2026"]
    smt_r = rules["smt_economic_2026"]
    sur_r = rules["hidden_surcharges_2026"]

    geom = board_inspection.get("geometry", {})
    layers = board_inspection.get("layers", {})
    asm = board_inspection.get("assembly", {})
    feat = board_inspection.get("process_features", {})

    width_mm = order.get("override_width_mm", geom.get("width_mm"))
    height_mm = order.get("override_height_mm", geom.get("height_mm"))
    thickness_mm = order.get("thickness_mm", geom.get("thickness_mm"))
    declared_layers = order.get("copper_layers", layers.get("declared_copper_count"))
    effective_layers = layers.get("effective_copper_count", declared_layers)
    empty_layers = layers.get("empty_copper_layers", [])

    soldermask = _normalize_color(order.get("soldermask_color", "green"))
    surface_finish = _normalize_finish(order.get("surface_finish", "HASL"))
    quantity = int(order.get("pcb_quantity", 5))
    customer_panelize = bool(order.get("customer_panelize", asm.get("panelize_enabled", False)))
    factory_internal_panel = bool(order.get("factory_internal_panel", False))
    impedance_control = bool(order.get("impedance_control", False))
    enig_area_pct = order.get("enig_area_pct")
    material = str(order.get("material", "FR-4")).upper()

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
                f"板框尺寸 {width_mm} × {height_mm} mm 存在小于 {min_s} mm 的边，触发最小单片边长红线，无法使用免费打样券",
                {"width_mm": width_mm, "height_mm": height_mm, "min_side_mm": min_s},
            )
        if width_mm > max_s or height_mm > max_s:
            add_coupon(
                "SIZE_ABOVE_MAX_100MM",
                "error",
                f"板框尺寸 {width_mm} × {height_mm} mm 超出 {max_s} × {max_s} mm 免费券上限",
                {"width_mm": width_mm, "height_mm": height_mm, "max_side_mm": max_s},
            )

    # Thickness & soldermask color by layer tier
    if declared_layers in (1, 2):
        tier = pcb_r["layer_1_2"]
        if thickness_mm is None:
            add_coupon("UNKNOWN_THICKNESS", "warning", "板厚未知，需确认是否在 0.8 / 1.0 / 1.2 / 1.6 mm 免费档内")
        elif not _approx_in(thickness_mm, tier["allowed_thickness_mm"]):
            add_coupon(
                "THICKNESS_NOT_FREE_1_2L",
                "error",
                f"1–2 层板厚 {thickness_mm} mm 不在免费券支持范围 {tier['allowed_thickness_mm']} mm 内",
                {"thickness_mm": thickness_mm},
            )
        if soldermask not in tier["allowed_soldermask"]:
            add_coupon(
                "SOLDERMASK_NOT_FREE_1_2L",
                "error",
                f"阻焊色 '{soldermask}' 不在 1–2 层免费券标准色范围内",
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

    # BGA <= 0.25 mm pad forced ENIG vs OSP free coupon conflict + ENIG gold area rule
    bga_max_pad_trigger = float(pcb_r["bga_forced_enig_max_pad_mm"])
    forced_enig_by_bga = min_bga_pad_mm is not None and min_bga_pad_mm <= bga_max_pad_trigger
    effective_finish = "ENIG" if forced_enig_by_bga else surface_finish

    if forced_enig_by_bga:
        bga_refs = [b["designator"] for b in bga_components] or ["order_override"]
        if surface_finish in ("OSP", "HASL", "LEAD_FREE_HASL"):
            add_coupon(
                "BGA_FORCED_ENIG_CONFLICT",
                "error",
                f"检出 BGA 焊盘直径 {min_bga_pad_mm:.3f} mm ≤ {bga_max_pad_trigger} mm（位号：{', '.join(bga_refs)}），"
                f"工艺将强制升级为沉金（ENIG），直接击穿当前所选 {surface_finish} 免费打样券方案",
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

    if width_mm is None or height_mm is None:
        add_smt("UNKNOWN_DIMENSIONS", "warning", "缺少板框尺寸，无法核验经济型 SMT ≥ 10 × 10 mm 要求")
    elif width_mm < float(smt_r["min_side_mm"]) or height_mm < float(smt_r["min_side_mm"]):
        add_smt(
            "SMT_SIZE_BELOW_10MM",
            "error",
            f"板框 {width_mm} × {height_mm} mm 存在小于 {smt_r['min_side_mm']} mm 的边，不满足经济型 SMT 最小尺寸",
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

    if effective_finish not in smt_r["supported_surface_finish"]:
        add_smt(
            "SMT_FINISH_UNSUPPORTED",
            "error",
            f"表面处理 '{effective_finish}' 不在经济型 SMT 支持列表内，需走标准型",
            {"effective_finish": effective_finish},
        )

    eco_smt_status = "ineligible" if smt_blockers > 0 else "needs_review" if smt_reviews > 0 else "eligible"

    # ------------------------------------------------------------------
    # 3. Small-board < 70 x 70 mm + Standard SMT Panelization Coupling
    # ------------------------------------------------------------------
    std_min_s = float(smt_r["standard_smt_min_side_mm"])
    is_small_board_lt_70 = (
        width_mm is not None and height_mm is not None and (width_mm < std_min_s or height_mm < std_min_s)
    )
    coupling_alert: dict[str, Any] | None = None
    if is_small_board_lt_70:
        if eco_smt_status == "ineligible":
            coupling_alert = {
                "triggered": True,
                "severity": "error",
                "message": (
                    f"【小板拼板耦合陷阱】当前板框 {width_mm} × {height_mm} mm 存在边长 < {std_min_s:.0f} mm，"
                    "但因上述工艺原因已被踢出经济型 SMT，必须升级标准型 SMT（要求长宽均 ≥ 70 mm，可加工艺边或拼板）。"
                    "若采用客户拼板补足 70 × 70 mm，将同步击穿 2026 PCB 免费打样券“单片出货”条款！"
                ),
                "width_mm": width_mm,
                "height_mm": height_mm,
                "standard_smt_min_side_mm": std_min_s,
            }
        else:
            coupling_alert = {
                "triggered": True,
                "severity": "info",
                "message": (
                    f"【小板 70×70 边界提示】当前板框 {width_mm} × {height_mm} mm 小于标准型 SMT 最小边长 {std_min_s:.0f} mm。"
                    "当前满足经济型 SMT 无需拼板；若后续改为双面贴片或特殊工艺被迫升级标准型并采用客户拼板，将同步失去免费打样券资格。"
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
    if (
        declared_layers in sur_r["multilayer_surcharge_layers"]
        and min_trace_mil is not None
        and float(min_trace_mil) < float(sur_r["multilayer_min_trace_width_mil"])
    ):
        surcharges.append(
            {
                "code": "MULTILAYER_FINE_TRACE_LT_3_5MIL",
                "severity": "warning",
                "message": (
                    f"{declared_layers} 层板最小线宽 {min_trace_mil} mil < {sur_r['multilayer_min_trace_width_mil']} mil，"
                    f"触发 4–8 层细线宽加价约 +{sur_r['multilayer_fine_trace_surcharge_pct']}%"
                ),
                "evidence": {"layers": declared_layers, "min_trace_width_mil": min_trace_mil},
            }
        )
    if effective_finish == "ENIG" and enig_area_pct is not None:
        if float(enig_area_pct) > float(sur_r["enig_area_surcharge_pct_threshold"]):
            surcharges.append(
                {
                    "code": "ENIG_AREA_SURCHARGE_GT_30PCT",
                    "severity": "warning",
                    "message": (
                        f"沉金面积占比 {float(enig_area_pct):.1f}% > {sur_r['enig_area_surcharge_pct_threshold']:.0f}%，"
                        "将触发大面积沉金额外付费加价"
                    ),
                    "evidence": {"enig_area_pct": float(enig_area_pct)},
                }
            )

    # ------------------------------------------------------------------
    # 5. Manufacturability (distinct from coupon eligibility!)
    # ------------------------------------------------------------------
    manufacturable = True
    manuf_notes: list[str] = []
    if width_mm is not None and height_mm is not None and (width_mm < 10.0 or height_mm < 10.0):
        manuf_notes.append("单片边长 < 10 mm 需加工艺边或拼板方可上产线")
    if eco_smt_status == "ineligible":
        manuf_notes.append("经济型 SMT 不可接单，需改走标准型 SMT 产线")
    else:
        manuf_notes.append("经济型与标准型 SMT 产线均可生产")

    return {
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
            "recommended_smt_tier": "standard" if eco_smt_status == "ineligible" else "economic",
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
        "hidden_surcharges": surcharges,
    }
