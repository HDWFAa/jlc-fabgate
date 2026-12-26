"""Deterministic R/C physical safety guardrails (Stage 3 / v0.5).

Three-state output for every evaluated R/C component:
- BLOCKED: hard-locked, never recommend replacement
- NEEDS_REVIEW: manual engineering review required, never counted in savings
- CANDIDATE: safe non-downgrading Basic replacement candidate (subject to whole-part elimination)

Zero AI guessing: schematic/PCB comments are ignored as untrusted passive text.
"""

from __future__ import annotations

import math
import re
from typing import Any

from .catalog import describe_freshness_note, is_part_fresh_verified, is_part_verified
from .validation import normalize_rail_map, validate_order_config

SENSITIVE_PIN_TOKENS = {
    "FB",
    "VFB",
    "ADJ",
    "CC1",
    "CC2",
    "PROG",
    "ISET",
    "ISENSE",
    "CS",
    "OSC",
    "XTAL",
    "XI",
    "XO",
    "OSCIN",
    "OSCOUT",
    "XCIN",
    "XOUT",
    "COMP",
    "VREF",
    "SENSE",
}

SENSITIVE_NET_RE = re.compile(
    r"(?:^|[_\-\s/])(FB|VFB|ADJ|CC1|CC2|PROG|ISET|ISENSE|XTAL|OSC|OSCIN|OSCOUT|XCIN|XOUT|COMP|VREF)(?:$|[_\-\s/\d])",
    re.IGNORECASE,
)

LDO_1117_RE = re.compile(r"(?<![A-Z0-9])(AMS|LM|LD|AZ|AS|AP|NCP)[-\s]?1117(?!\d)", re.IGNORECASE)
CRYSTAL_DEV_RE = re.compile(r"(XTAL|晶振|谐振器|XL2SI|X3225|X3215|HC-?49|OSCILLATOR)", re.IGNORECASE)
GROUND_NET_RE = re.compile(r"^(GND|AGND|DGND|PGND|VSS|GND_.*|.*_GND)$", re.IGNORECASE)
POWER_RAIL_NET_RE = re.compile(r"^(\+?\d+(?:\.\d+)?V\d*|V(?:CC|DD|BUS|BAT|IN|SYS|RAW|MOT|OUT|CORE|REF|CL|CAP|EE|PP)\w*|\d+V\d+)$", re.IGNORECASE)
POWER_RAIL_HINT_RE = re.compile(
    r"(?:^|[+_\-\s/])(VIN|VOUT|VDD|VDDA|VDDD|VCC|AVCC|VBUS|VBAT|VSYS|VMOT|VRAW|VPP|VEE|VCL|VCAP|PWR|POWER|RAIL|SUPPLY|BATT|BAT|RAW)(?:$|[+_\-\s/\d])",
    re.IGNORECASE,
)
POWER_PEER_PIN_TOKENS = {
    "VIN",
    "VOUT",
    "VDD",
    "VDDA",
    "VDDD",
    "AVDD",
    "DVDD",
    "IOVDD",
    "VCC",
    "AVCC",
    "VBUS",
    "VBAT",
    "VSYS",
    "VCL",
    "VCAP",
    "PWR",
    "SUP",
}
UNLABELED_NET_RE = re.compile(r"^\$\d+N\d+$")
NEG_RAIL_FRAC_RE = re.compile(r"(?:^|[_\s/])-(\d+)V(\d+)(?:$|[_\-\s/])", re.IGNORECASE)
NEG_RAIL_VOLT_RE = re.compile(r"(?:^|[_\s/])-(\d{1,2}(?:\.\d+)?)\s*V(?:$|[_\-\sA-Z0-9])", re.IGNORECASE)
RAIL_VOLT_RE = re.compile(r"(?:^|[+_\-\s])(\d{1,2}(?:\.\d+)?)\s*V(?:$|[_\-\sA-Z0-9])", re.IGNORECASE)

CLASS2_DIELECTRICS = {"X5R", "X7R", "X6S", "Y5V", "Z5U"}
PACKAGE_SIZE_RANK = {"0201": 1, "0402": 2, "0603": 3, "0805": 4, "1206": 5, "1210": 6, "1812": 7, "2220": 8}


def _is_rc_component(comp: dict[str, Any], cat_entry: dict[str, Any] | None) -> str | None:
    """Return 'resistor' or 'capacitor' if component is an R/C part, else None."""
    if cat_entry and cat_entry.get("category") in ("resistor", "capacitor"):
        return str(cat_entry["category"])
    des = str(comp.get("designator") or "").strip().upper()
    if re.match(r"^R\d+", des):
        return "resistor"
    if re.match(r"^C\d+", des):
        return "capacitor"
    return None


def _extract_declared_rail_voltage(net_name: str, user_rails: dict[str, float]) -> float | None:
    """Extract explicitly declared signed potential (V) from net name or user rail map.

    Checks all keys equivalent to `net_name.strip().upper()` to reject conflicting values
    regardless of dictionary insertion order.
    Only treats `-` as a negative sign at the start of the net name or immediately after
    `_`, `/`, or whitespace (so names like `VCC-5V` remain positive +5.0 V).
    Never guesses unlabeled nets (returns None).
    """
    upper = net_name.strip().upper()
    matched_key: str | None = None
    matched_val: float | None = None
    for k, v in user_rails.items():
        if not isinstance(k, str) or not k.strip():
            continue
        if k.strip().upper() == upper:
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
                raise ValueError(f"rail_voltages[{k!r}] 必须是有限数值，当前值：{v!r}")
            val = float(v)
            norm_val = 0.0 if val == 0.0 else val
            if matched_val is not None and matched_val != norm_val:
                raise ValueError(
                    f"rail_voltages 存在等价轨名异值冲突（规范化轨名 '{upper}'）："
                    f"{matched_key!r}={matched_val} 与 {k!r}={norm_val}"
                )
            if matched_val is None:
                matched_key = k
                matched_val = norm_val
    if matched_val is not None:
        return matched_val
    if GROUND_NET_RE.match(upper):
        return 0.0
    # Handle explicit negative fractional rail notation (e.g. -3V3, -1V8, VEE_-3V3, PWR_-1V8)
    m_neg_frac = NEG_RAIL_FRAC_RE.search(upper)
    if m_neg_frac:
        val = -float(f"{m_neg_frac.group(1)}.{m_neg_frac.group(2)}")
        return 0.0 if val == 0.0 else val
    # Handle explicit negative integer/float rail notation (e.g. -5V, -12V, VEE_-5V, NEG_-12V_ANA)
    m_neg = NEG_RAIL_VOLT_RE.search(upper)
    if m_neg:
        try:
            val = -float(m_neg.group(1))
            return 0.0 if val == 0.0 else val
        except ValueError:
            return None
    # Handle 3V3 / 1V8 notation
    m_v = re.search(r"(?:^|[+_\-])(\d+)V(\d+)(?:$|[_\-])", upper)
    if m_v:
        return float(f"{m_v.group(1)}.{m_v.group(2)}")
    # Handle +12V / 12V / VBUS_20V / 24V / +5V
    m = RAIL_VOLT_RE.search(upper)
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            return None
    return None


def _pin_name_is_sensitive(pin_name: str) -> str | None:
    tokens = [t for t in re.split(r"[^A-Z0-9]+", pin_name.strip().upper()) if t]
    for tok in tokens:
        if tok in SENSITIVE_PIN_TOKENS:
            return tok
    return None


def _pin_name_is_power_rail(pin_name: str) -> str | None:
    tokens = [t for t in re.split(r"[^A-Z0-9]+", pin_name.strip().upper()) if t]
    for tok in tokens:
        if tok in POWER_PEER_PIN_TOKENS:
            return tok
    return None


def _net_looks_like_power_rail(
    net_name: str, netlist: dict[str, list[dict[str, str]]], self_des: str
) -> str | None:
    """Return a concise hint string if net name or peer pins indicate a power/bias rail."""
    if POWER_RAIL_HINT_RE.search(net_name):
        return f"net:{net_name}"
    for peer in netlist.get(net_name, []):
        if peer.get("designator") == self_des:
            continue
        ptok = _pin_name_is_power_rail(str(peer.get("pin_name") or ""))
        if ptok:
            return f"{peer.get('designator', '?')}.{peer.get('pin_name', ptok)}"
    return None


def _find_1117_output_nets(
    components: list[dict[str, Any]], netlist: dict[str, list[dict[str, str]]]
) -> dict[str, list[str]]:
    """Map net_name -> list of 1117 LDO designators whose output pin drives that net."""
    out_nets: dict[str, list[str]] = {}
    for comp in components:
        if not comp.get("fitted", True):
            continue
        dev = f"{comp.get('device_name', '')} {comp.get('value', '')} {comp.get('description', '')}"
        if not LDO_1117_RE.search(dev):
            continue
        ldo_des = comp.get("designator", "U?")
        for pin in comp.get("pins", []):
            net = str(pin.get("net") or "").strip()
            if not net or GROUND_NET_RE.match(net):
                continue
            pname = str(pin.get("pin_name") or "").strip().upper()
            pnum = str(pin.get("pin_number") or "").strip()
            # Standard 1117 SOT-223 pinout: 1=ADJ/GND, 2=VOUT, 3=VIN, 4=TAB(VOUT).
            if any(k in pname for k in ("OUT", "VOUT", "VO", "TAB")) or (pname == pnum and pnum in ("2", "4")):
                out_nets.setdefault(net, []).append(ldo_des)
    return out_nets


def _find_crystal_designators(components: list[dict[str, Any]]) -> set[str]:
    crystals: set[str] = set()
    for comp in components:
        des = str(comp.get("designator") or "").strip().upper()
        dev_name = str(comp.get("device_name") or "")
        desc = str(comp.get("description") or "")
        if "微控制器" in desc or "MCU" in desc.upper():
            continue
        if re.match(r"^[XY]\d+", des) or CRYSTAL_DEV_RE.search(dev_name) or "晶振" in desc or "谐振器" in desc:
            crystals.add(comp.get("designator", ""))
    return crystals


def check_safety_guardrails(
    board_inspection: dict[str, Any],
    catalog: Any,
    order_config: dict[str, Any] | None = None,
    overrides: dict[str, str] | None = None,
    eco_extended_fee_fen: int = 2000,
) -> dict[str, Any]:
    """Run deterministic R/C safety guardrails and whole-part elimination reconciliation.

    Note (P1-03): guardrails output safety states and technical replacement candidates only.
    Actual integer-fen savings MUST be recalculated by the cost engine (`analyze_bom_cost`)
    for the real SMT line, coupon count K, full pre/post-swap part set, and overrides.
    """
    if type(eco_extended_fee_fen) is not int or eco_extended_fee_fen < 0:
        raise ValueError(f"eco_extended_fee_fen 必须是非负整数（分），当前值：{eco_extended_fee_fen!r}")
    order = validate_order_config(order_config)
    user_rails = normalize_rail_map(
        order.get("rail_voltages"),
        field_name="order_config.rail_voltages",
        non_negative=False,
    )
    overrides = {k.strip().upper(): v.strip().lower() for k, v in (overrides or {}).items()}

    components = board_inspection.get("components", [])
    netlist: dict[str, list[dict[str, str]]] = board_inspection.get("netlist") or {}
    netlist_available = len(netlist) > 0

    ldo_1117_nets = _find_1117_output_nets(components, netlist)
    crystal_refs = _find_crystal_designators(components)

    items: list[dict[str, Any]] = []
    # Track per-LCSC extended parts to perform whole-part elimination reconciliation.
    extended_groups: dict[str, list[dict[str, Any]]] = {}

    for comp in components:
        if comp.get("assembly_role") != "SMD" or not comp.get("fitted", True):
            continue
        lcsc = (comp.get("lcsc") or "").strip().upper() or None
        cat_entry = catalog.get_part(lcsc) if (lcsc and catalog is not None) else None
        rc_kind = _is_rc_component(comp, cat_entry)
        if rc_kind is None:
            continue

        # Determine library status (with user override support).
        if lcsc and lcsc in overrides:
            library = overrides[lcsc]
        elif cat_entry is not None:
            library = cat_entry["library"]
        elif comp.get("library") in ("basic", "extended"):
            library = comp["library"]
        else:
            library = "unknown"

        des = comp.get("designator", "")
        comp_pins = comp.get("pins", [])
        connected_nets = sorted({str(p.get("net") or "").strip() for p in comp_pins if p.get("net")})

        reasons: list[dict[str, Any]] = []
        seen_reason_keys: set[tuple[str, str]] = set()
        state = "CANDIDATE"  # downgraded to NEEDS_REVIEW or BLOCKED by deterministic rules

        def mark(new_state: str, code: str, message: str, evidence: Any = None, dedupe_key: str = "") -> None:
            nonlocal state
            rk = (code, dedupe_key or message)
            if rk in seen_reason_keys:
                return
            seen_reason_keys.add(rk)
            rank = {"CANDIDATE": 0, "NEEDS_REVIEW": 1, "BLOCKED": 2}
            if rank[new_state] > rank[state]:
                state = new_state
            reasons.append({"state": new_state, "code": code, "message": message, "evidence": evidence})

        # ------------------------------------------------------------------
        # Check 0: Component Pin Coverage & Rail/Signal Classification (P0-07)
        # ------------------------------------------------------------------
        declared_potentials: dict[str, float] = {}
        unknown_rail_nets: list[str] = []
        unknown_rail_hints: dict[str, str] = {}
        unlabeled_nets: list[str] = []
        signal_nets: list[str] = []

        if not netlist_available:
            pin_coverage_status = "netlist_unavailable"
        elif not comp_pins or not connected_nets:
            pin_coverage_status = "missing"
            mark(
                "NEEDS_REVIEW",
                "MISSING_COMPONENT_PINS",
                "器件引脚或连接网络缺失，无法核验敏感引脚与供电轨压，强制转人工复核并禁止自动换料",
                {"designator": des, "pin_count": len(comp_pins), "connected_nets": connected_nets},
            )
        elif any(not str(p.get("net") or "").strip() for p in comp_pins):
            pin_coverage_status = "incomplete"
            mark(
                "NEEDS_REVIEW",
                "MISSING_COMPONENT_PINS",
                "器件存在未标注网络的引脚，引脚覆盖不完整，强制转人工复核并禁止自动换料",
                {"designator": des, "pin_count": len(comp_pins), "connected_nets": connected_nets},
            )
        else:
            pin_coverage_status = "complete"

        for net in connected_nets:
            v = _extract_declared_rail_voltage(net, user_rails)
            if v is not None:
                declared_potentials[net] = 0.0 if v == 0.0 else v
                continue
            if GROUND_NET_RE.match(net):
                declared_potentials[net] = 0.0
                continue
            is_unlabeled = bool(UNLABELED_NET_RE.match(net))
            rail_hint = _net_looks_like_power_rail(net, netlist, des)
            if is_unlabeled:
                unlabeled_nets.append(net)
            if rail_hint is not None:
                unknown_rail_nets.append(net)
                unknown_rail_hints[net] = rail_hint
            elif not is_unlabeled:
                signal_nets.append(net)

        pkg = (cat_entry.get("package") if cat_entry else comp.get("package") or "").strip().upper()
        dielectric = (cat_entry.get("dielectric") if cat_entry else None)
        cap_type = (cat_entry.get("cap_type") if cat_entry else None)
        rated_v = cat_entry.get("voltage_v") if cat_entry else None
        diel_upper = str(dielectric or "").upper()
        is_bias_sensitive_cap = rc_kind == "capacitor" and (
            diel_upper in CLASS2_DIELECTRICS
            or str(cap_type or "").upper() == "MLCC"
            or (not diel_upper and not cap_type and pkg in ("0201", "0402", "0603", "0805", "1206"))
        )

        terminal_potentials_v: dict[str, float | None] | None = None
        effective_rail_v: float | None = None
        if rc_kind == "capacitor":
            terminal_potentials_v = {net: declared_potentials.get(net) for net in connected_nets}
            if (
                pin_coverage_status == "complete"
                and len(connected_nets) >= 1
                and all(net in declared_potentials for net in connected_nets)
            ):
                if len(connected_nets) == 1:
                    effective_rail_v = 0.0
                else:
                    pot_vals = list(declared_potentials.values())
                    effective_rail_v = round(max(pot_vals) - min(pot_vals), 6)
                rail_voltage_status = "declared"
            else:
                effective_rail_v = None
                rail_voltage_status = "unknown"
        else:
            non_zero_rails = {n: v for n, v in declared_potentials.items() if v != 0.0}
            if non_zero_rails:
                effective_rail_v = round(max(abs(v) for v in non_zero_rails.values()), 6)
                rail_voltage_status = "declared"
            elif pin_coverage_status != "complete" or unknown_rail_nets or unlabeled_nets:
                effective_rail_v = None
                rail_voltage_status = "unknown"
            else:
                # Ordinary non-power signal nets on resistors are explicitly not_applicable (not forced unknown).
                effective_rail_v = None
                rail_voltage_status = "not_applicable"

        if unknown_rail_nets:
            mark(
                "NEEDS_REVIEW",
                "UNKNOWN_RAIL_VOLTAGE",
                f"器件连接至未声明电压的疑似电源/偏置轨（{', '.join(unknown_rail_nets)}），"
                "请补充 order_config.rail_voltages 确认轨压后再评估；禁止进入自动换料清单",
                {"unknown_rail_nets": unknown_rail_nets, "hints": unknown_rail_hints},
            )
        elif is_bias_sensitive_cap and rail_voltage_status == "unknown" and pin_coverage_status == "complete":
            undeclared_nets = [net for net in connected_nets if net not in declared_potentials]
            mark(
                "NEEDS_REVIEW",
                "UNKNOWN_RAIL_VOLTAGE_BIAS_CAP",
                f"偏置敏感电容（{pkg} {diel_upper or cap_type or 'MLCC'}）存在未声明电位的连接网络 {undeclared_nets}"
                f"（全部连接：{connected_nets}），无法核算两端压差 |V_a - V_b|、直流偏置容值衰减与耐压余量，"
                "转人工复核且禁止自动换料",
                {
                    "connected_nets": connected_nets,
                    "undeclared_nets": undeclared_nets,
                    "declared_rails": declared_potentials,
                    "package": pkg,
                    "dielectric": diel_upper or None,
                },
            )

        if unlabeled_nets and library == "extended" and not unknown_rail_nets:
            mark(
                "NEEDS_REVIEW",
                "UNLABELED_NET_REVIEW",
                f"扩展料候选连接至未命名自动网络（{', '.join(unlabeled_nets)}），无法确认电路功能与工作电压，转人工复核且禁止自动换料",
                {"unlabeled_nets": unlabeled_nets},
            )

        # ------------------------------------------------------------------
        # Check A: High-Voltage Rail Class II MLCC DC-Bias Warning (applies to ALL MLCCs, basic or extended!)
        # ------------------------------------------------------------------
        if rc_kind == "capacitor" and effective_rail_v is not None and effective_rail_v >= 9.0:
            if diel_upper in CLASS2_DIELECTRICS:
                small_pkg = pkg in ("0201", "0402", "0603")
                if small_pkg or (rated_v is not None and float(rated_v) < effective_rail_v * 2.0):
                    mark(
                        "NEEDS_REVIEW",
                        "HV_RAIL_CLASS2_MLCC_DC_BIAS",
                        f"高压轨两端压差（{effective_rail_v:g}V）上使用小封装 Class II MLCC（{pkg} {diel_upper}"
                        f"{f' {rated_v:g}V' if rated_v else ''}），直流偏置可能导致有效容值大幅衰减；"
                        "禁止向更小封装降容，请复核 Samsung Component Library / Murata SimSurfing 原厂直流偏置曲线与耐压余量"
                        "（若参考 CL10A106MA8NRN 3.3V≈73% / 12.5V≈15% 属二手引用曲线，非原厂直读数值）",
                        {
                            "declared_rails": declared_potentials,
                            "differential_voltage_v": effective_rail_v,
                            "package": pkg,
                            "dielectric": diel_upper,
                            "rated_voltage_v": rated_v,
                        },
                    )

        # ------------------------------------------------------------------
        # Check B: AMS1117 / LM1117 Output Capacitor Low-ESR Oscillation Guardrail
        # ------------------------------------------------------------------
        if rc_kind == "capacitor":
            matched_1117 = {net: ldo_1117_nets[net] for net in connected_nets if net in ldo_1117_nets}
            if matched_1117:
                is_tant_or_elec = str(cap_type or "").upper() in ("TANTALUM", "ELECTROLYTIC") or (
                    cat_entry is not None
                    and cat_entry.get("esr_mohm") is not None
                    and float(cat_entry["esr_mohm"]) >= 50.0
                )
                if is_tant_or_elec:
                    mark(
                        "BLOCKED",
                        "LDO_1117_LOW_ESR_OSCILLATION",
                        f"该电容挂接于 1117 稳压器输出端（{matched_1117}），原器件为高 ESR 钽/电解电容；"
                        "严禁在未确认具体厂商手册 ESR 稳定区的情况下平替为低 ESR（< 50 mΩ）贴片 MLCC，以防环路振荡"
                        "（依据区分：0.3–22 Ω 为 TI LM1117 SNOS412Q §9.2.2.1.3 实证窗口；"
                        "AMS 原厂 AMS1117 仅表述 \"22 µF solid tantalum on the output\" 未给出数字 ESR 区间；"
                        "UMW/SLKOR 等国产二供须查对应厂商 Datasheet）",
                        {
                            "ldo_1117_nets": matched_1117,
                            "cap_type": cap_type,
                            "esr_mohm": cat_entry.get("esr_mohm") if cat_entry else None,
                            "reference_notes": {
                                "TI_LM1117": "SNOS412Q §9.2.2.1.3: ESR 0.3–22 Ω, min 10 µF tantalum",
                                "AMS_AMS1117": "22 µF solid tantalum on the output (no numeric ESR window in retrieved text)",
                                "second_sources": "Check exact manufacturer datasheet (e.g. UMW/SLKOR)",
                            },
                        },
                    )
                else:
                    mark(
                        "NEEDS_REVIEW",
                        "LDO_1117_OUTPUT_CAP_ESR_REVIEW",
                        f"该电容挂接于 1117 稳压器输出端（{matched_1117}），缺少原厂手册 ESR 稳定区间确认，强制转人工复核且不计入省钱金额"
                        "（TI LM1117 SNOS412Q 为 0.3–22 Ω；AMS1117 仅写 \"22 µF solid tantalum on the output\"，国产二供须查各自 Datasheet）",
                        {
                            "ldo_1117_nets": matched_1117,
                            "cap_type": cap_type,
                            "reference_notes": {
                                "TI_LM1117": "SNOS412Q §9.2.2.1.3: ESR 0.3–22 Ω",
                                "AMS_AMS1117": "22 µF solid tantalum on the output",
                            },
                        },
                    )

        # ------------------------------------------------------------------
        # Check C: Sensitive Pin & Circuit Hard-Lock (BLOCKED)
        # ------------------------------------------------------------------
        if not netlist_available:
            mark(
                "NEEDS_REVIEW",
                "NETLIST_UNAVAILABLE",
                "工程未能提取有效网表，无法确认是否挂接敏感引脚，强制转人工复核（不计入安全省钱）",
            )
        else:
            for net in connected_nets:
                if GROUND_NET_RE.match(net):
                    continue
                m_net = SENSITIVE_NET_RE.search(net)
                if m_net:
                    tok_net = m_net.group(1).upper()
                    cc_hint = (
                        "（USB Type-C CC1/CC2 下拉 Rd 规格容差为每脚独立 5.1 kΩ ±10% 用于电流检测；"
                        "二手引用 Type-C R2.0 Table 4-25；注：EM-01 内部裕量预警使用更严的 ±5% 区间）"
                        if tok_net in ("CC1", "CC2")
                        else ""
                    )
                    mark(
                        "BLOCKED",
                        "SENSITIVE_NET_HARD_LOCK",
                        f"连接至敏感功能网络 '{net}'（命中 {tok_net}），硬锁禁止自动平替{cc_hint}",
                        {"net": net, "matched_token": tok_net},
                    )
                for peer in netlist.get(net, []):
                    p_des = peer.get("designator", "")
                    if p_des == des:
                        continue
                    tok = _pin_name_is_sensitive(str(peer.get("pin_name") or ""))
                    if tok:
                        cc_pin_hint = (
                            "（USB Type-C CC1/CC2 下拉 Rd 规格容差为每脚独立 5.1 kΩ ±10% 用于电流检测；"
                            "二手引用 Type-C R2.0 Table 4-25；注：EM-01 内部裕量预警使用更严的 ±5% 区间）"
                            if tok in ("CC1", "CC2")
                            else ""
                        )
                        mark(
                            "BLOCKED",
                            "SENSITIVE_PIN_HARD_LOCK",
                            f"通过网络 '{net}' 直接连接至 {p_des} 的敏感引脚 {peer.get('pin_name')}（命中 {tok}），硬锁禁止自动平替{cc_pin_hint}",
                            {"net": net, "peer_designator": p_des, "peer_pin": peer.get("pin_name"), "token": tok},
                        )
                    if p_des in crystal_refs and not POWER_RAIL_NET_RE.match(net):
                        mark(
                            "BLOCKED",
                            "CRYSTAL_LOAD_CIRCUIT_HARD_LOCK",
                            f"通过网络 '{net}' 直接挂接晶振/振荡器 {p_des}（{peer.get('device_name', '')}），晶振负载网络硬锁禁止自动平替"
                            "（ST CD00221665：CL=(CL1*CL2)/(CL1+CL2)+Cs，须同时输入晶振手册 CL 与板级/MCU 杂散电容 Cs，无通用 22pF 默认值）",
                            {"net": net, "crystal_designator": p_des, "formula": "CL=(CL1*CL2)/(CL1+CL2)+Cs", "source": "ST CD00221665"},
                            dedupe_key=f"{net}:{p_des}",
                        )

        # ------------------------------------------------------------------
        # Check D: Non-Downgrade Basic Replacement Search & Evidence Status (P1-03, P1-09)
        # ------------------------------------------------------------------
        best_candidate: dict[str, Any] | None = None
        parameter_matched_candidate: dict[str, Any] | None = None
        orig_is_overridden = bool(lcsc and lcsc in overrides)
        orig_verified = orig_is_overridden or (cat_entry is not None and is_part_verified(cat_entry))
        orig_fresh_verified = orig_is_overridden or (cat_entry is not None and is_part_fresh_verified(cat_entry))
        orig_freshness_note = None if orig_is_overridden else describe_freshness_note(cat_entry)
        cand_verified = False

        if library == "extended":
            if cat_entry is None:
                mark(
                    "NEEDS_REVIEW",
                    "MISSING_CATALOG_PARAMS",
                    f"扩展料号 {lcsc or '缺失'} 未命中离线库参数，无法验证不降级条件，转人工复核",
                )
            else:
                if not orig_verified:
                    ev_status = cat_entry.get("cn_verified_status") or "untagged"
                    mark(
                        "NEEDS_REVIEW",
                        "UNVERIFIED_PART_EVIDENCE",
                        f"原扩展料 {lcsc} 国内库证据状态为 '{ev_status}'（非 verified），须人工核实库归属与参数，排除出自动换料与已核实节省金额",
                        {
                            "lcsc": lcsc,
                            "cn_verified_status": cat_entry.get("cn_verified_status"),
                            "source_url": cat_entry.get("source_url"),
                        },
                    )
                cands = catalog.find_basic_rc_candidates(
                    cat_entry, allow_package_downsize=False, overrides=overrides
                )
                if cands:
                    top = cands[0]
                    top_lcsc = str(top["lcsc"]).strip().upper()
                    cand_is_overridden = top_lcsc in overrides
                    cand_verified = cand_is_overridden or is_part_verified(top)
                    cand_fresh_verified = cand_is_overridden or is_part_fresh_verified(top)
                    cand_freshness_note = None if cand_is_overridden else describe_freshness_note(top)
                    parameter_matched_candidate = {
                        "lcsc": top_lcsc,
                        "mpn": top["mpn"],
                        "package": top["package"],
                        "description": top["description"],
                        "cn_verified_status": top.get("cn_verified_status"),
                        "verified_date": top.get("verified_date"),
                        "source_url": top.get("source_url"),
                        "freshness": top.get("freshness"),
                        "page_crawl_date": top.get("page_crawl_date"),
                        "fresh_verified": cand_fresh_verified,
                        **({"freshness_note": cand_freshness_note} if cand_freshness_note else {}),
                    }
                    best_candidate = parameter_matched_candidate
                    if not cand_verified:
                        cand_ev = top.get("cn_verified_status") or "untagged"
                        mark(
                            "NEEDS_REVIEW",
                            "UNVERIFIED_CANDIDATE_EVIDENCE",
                            f"参数匹配候选 {top_lcsc} 国内库证据状态为 '{cand_ev}'（非 verified），仅作参数匹配参考展示，禁止自动换料与计入已核实节省金额",
                            {
                                "candidate_lcsc": top_lcsc,
                                "cn_verified_status": top.get("cn_verified_status"),
                                "source_url": top.get("source_url"),
                            },
                        )
                    elif cand_freshness_note and state == "CANDIDATE":
                        reasons.append(
                            {
                                "state": "INFO",
                                "code": "FRESHNESS_CONFIRM_ON_SZLCSC",
                                "message": f"候选料 {top_lcsc}：{cand_freshness_note}",
                                "evidence": {
                                    "lcsc": top_lcsc,
                                    "freshness": top.get("freshness"),
                                    "page_crawl_date": top.get("page_crawl_date"),
                                },
                            }
                        )
                else:
                    # Check if a smaller-package Basic exists — explicitly block downsizing on HV rails or generally!
                    mark(
                        "BLOCKED",
                        "NO_NON_DOWNGRADE_BASIC",
                        f"离线基础库中无同封装（{pkg}）且不降级（阻/容值、精度、耐压、功率、温漂）的基础库平替料号",
                        {"orig_lcsc": lcsc, "package": pkg},
                    )
        elif library == "unknown":
            mark(
                "NEEDS_REVIEW",
                "UNKNOWN_LIBRARY_STATUS",
                f"料号 {lcsc or '缺失'} 库归属未知，禁止推荐替换",
            )
        else:
            # Already basic: flag unverified evidence status (e.g. pending_login) too; else keep HV/1117 flags.
            if cat_entry is not None and not orig_verified:
                ev_status = cat_entry.get("cn_verified_status") or "untagged"
                mark(
                    "NEEDS_REVIEW",
                    "UNVERIFIED_PART_EVIDENCE",
                    f"基础库料号 {lcsc} 国内库证据状态为 '{ev_status}'（非 verified），须登录复核库归属",
                    {
                        "lcsc": lcsc,
                        "cn_verified_status": cat_entry.get("cn_verified_status"),
                        "source_url": cat_entry.get("source_url"),
                    },
                )
            elif not reasons:
                state = "ALREADY_BASIC"

        if orig_freshness_note and orig_verified and state == "CANDIDATE" and not orig_fresh_verified:
            reasons.append(
                {
                    "state": "INFO",
                    "code": "FRESHNESS_CONFIRM_ON_SZLCSC",
                    "message": f"原扩展料 {lcsc}：{orig_freshness_note}",
                    "evidence": {
                        "lcsc": lcsc,
                        "freshness": cat_entry.get("freshness") if cat_entry else None,
                        "page_crawl_date": cat_entry.get("page_crawl_date") if cat_entry else None,
                    },
                }
            )
        can_auto_recommend = (
            state == "CANDIDATE" and best_candidate is not None and orig_verified and cand_verified
        )
        item = {
            "designator": des,
            "lcsc": lcsc,
            "rc_kind": rc_kind,
            "package": pkg,
            "value": comp.get("value") or (cat_entry.get("description") if cat_entry else ""),
            "library": library,
            "cn_verified_status": cat_entry.get("cn_verified_status") if cat_entry else None,
            "verified_date": cat_entry.get("verified_date") if cat_entry else None,
            "source_url": cat_entry.get("source_url") if cat_entry else None,
            "freshness": cat_entry.get("freshness") if cat_entry else None,
            "page_crawl_date": cat_entry.get("page_crawl_date") if cat_entry else None,
            "fresh_verified": orig_fresh_verified,
            "pin_coverage_status": pin_coverage_status,
            "rail_voltage_v": effective_rail_v,
            "rail_voltage_status": rail_voltage_status,
            "terminal_potentials_v": terminal_potentials_v,
            "unknown_rail_nets": unknown_rail_nets,
            "unlabeled_nets": unlabeled_nets,
            "signal_nets": signal_nets,
            "state": state,
            "parameter_matched_candidate": parameter_matched_candidate,
            "recommended_replacement": best_candidate if can_auto_recommend else None,
            "whole_part_override": None,
            "reasons": reasons,
        }
        items.append(item)
        if library == "extended" and lcsc:
            extended_groups.setdefault(lcsc, []).append(item)

    # ------------------------------------------------------------------
    # Rule 4: Whole-Part Elimination Reconciliation across same LCSC part
    # ------------------------------------------------------------------
    part_eliminations: list[dict[str, Any]] = []
    for lcsc, group in sorted(extended_groups.items()):
        refs = [g["designator"] for g in group]
        blocked_refs = [g["designator"] for g in group if g["state"] == "BLOCKED"]
        review_refs = [g["designator"] for g in group if g["state"] == "NEEDS_REVIEW"]
        cand_refs = [g["designator"] for g in group if g["state"] == "CANDIDATE"]

        if len(cand_refs) == len(group) and group[0].get("recommended_replacement"):
            rep = group[0]["recommended_replacement"]
            orig_fresh_confirmed = bool(group[0].get("fresh_verified"))
            cand_fresh_confirmed = bool(rep.get("fresh_verified"))
            freshness_confirmed = orig_fresh_confirmed and cand_fresh_confirmed
            fresh_notes: list[str] = []
            if not orig_fresh_confirmed:
                orig_fr = group[0].get("freshness") or "missing_freshness"
                fresh_notes.append(f"原扩展料 {lcsc} 抓取状态={orig_fr}")
            if not cand_fresh_confirmed:
                rep_fr = rep.get("freshness") or "missing_freshness"
                fresh_notes.append(f"候选料 {rep['lcsc']} 抓取状态={rep_fr}")
            freshness_warning = (
                f"提示：{'；'.join(fresh_notes)}，下单前请在立创商城页二次确认库别与参数（仅计入 conditional_saving_fen，不计入 total_verified_saving_fen）"
                if fresh_notes
                else None
            )
            if freshness_confirmed:
                base_reason = (
                    f"全板 {len(refs)} 处位号（{', '.join(refs)}）均通过安全护栏且原/目标料鲜度已核实；"
                    "实际节省金额须由费用引擎按真实产线、券数 K 及替换前后整板料号重算"
                )
                part_eliminations.append(
                    {
                        "lcsc": lcsc,
                        "designators": refs,
                        "status": "full_elimination_safe",
                        "freshness_confirmed": True,
                        "saving_fen": None,
                        "conditional_saving_fen": 0,
                        "replacement": rep,
                        "parameter_matched_candidate": group[0].get("parameter_matched_candidate"),
                        "reason": base_reason,
                    }
                )
            else:
                base_reason = (
                    f"全板 {len(refs)} 处位号（{', '.join(refs)}）均通过安全护栏且参数匹配，"
                    "但原/目标料抓取鲜度未通过核实（或未通过 --override 确认），仅保留推荐候选并计入有条件估算节省"
                )
                part_eliminations.append(
                    {
                        "lcsc": lcsc,
                        "designators": refs,
                        "status": "conditional_freshness_review",
                        "freshness_confirmed": False,
                        "saving_fen": None,
                        "conditional_saving_fen": None,
                        "replacement": rep,
                        "parameter_matched_candidate": group[0].get("parameter_matched_candidate"),
                        "freshness_warning": freshness_warning,
                        "reason": f"{base_reason}（{freshness_warning}）",
                    }
                )
        elif blocked_refs:
            locked = blocked_refs + review_refs
            for g in group:
                if g["state"] == "CANDIDATE":
                    g["whole_part_override"] = "ZERO_SAVING_PARTIAL_ELIMINATION"
                    g["recommended_replacement"] = None
                    g["reasons"].append(
                        {
                            "state": "NEEDS_REVIEW",
                            "code": "PARTIAL_REPLACEMENT_ZERO_SAVING",
                            "message": (
                                f"同扩展料号 {lcsc} 共有 {len(refs)} 处位号，其中 {', '.join(locked)} 被安全护栏拦截/待复核；"
                                "原料号仍需保留在飞达中，替换本位号无法消除原料号换料费（净收益 ¥0），故不推荐部分替换"
                            ),
                            "evidence": {"lcsc": lcsc, "locked_refs": locked, "all_refs": refs},
                        }
                    )
            part_eliminations.append(
                {
                    "lcsc": lcsc,
                    "designators": refs,
                    "status": "partial_blocked_zero_saving" if cand_refs else "all_blocked",
                    "saving_fen": 0,
                    "replacement": None,
                    "parameter_matched_candidate": group[0].get("parameter_matched_candidate"),
                    "locked_designators": locked,
                    "reason": (
                        f"料号 {lcsc} 的位号 {', '.join(locked)} 未通过安全护栏，"
                        f"{'其余位号部分替换无法消除原料号，换料费降幅为 ¥0，整组取消推荐' if cand_refs else '全组锁定不可替换'}"
                    ),
                }
            )
        else:
            # NEEDS_REVIEW only (no hard BLOCKED): keep parameter match preview, exclude from auto-swap & verified savings.
            for g in group:
                if g["state"] == "CANDIDATE":
                    g["whole_part_override"] = "PENDING_REVIEW_GROUP"
                    g["recommended_replacement"] = None
                    g["reasons"].append(
                        {
                            "state": "NEEDS_REVIEW",
                            "code": "GROUP_PENDING_REVIEW",
                            "message": (
                                f"同扩展料号 {lcsc} 的位号 {', '.join(review_refs)} 仍待人工复核，"
                                "整组暂排除出自动换料清单与已核实节省金额"
                            ),
                            "evidence": {"lcsc": lcsc, "review_refs": review_refs, "all_refs": refs},
                        }
                    )
            part_eliminations.append(
                {
                    "lcsc": lcsc,
                    "designators": refs,
                    "status": "needs_review_pending",
                    "saving_fen": None,
                    "replacement": None,
                    "parameter_matched_candidate": group[0].get("parameter_matched_candidate"),
                    "locked_designators": review_refs,
                    "reason": (
                        f"料号 {lcsc} 的位号 {', '.join(review_refs)} 待人工复核（轨压/引脚/证据未核实），"
                        "仅保留参数匹配候选供核对，排除出自动换料与已核实节省金额"
                    ),
                }
            )

    blocked_count = sum(1 for i in items if i["state"] == "BLOCKED")
    review_count = sum(1 for i in items if i["state"] == "NEEDS_REVIEW")
    candidate_count = sum(1 for i in items if i["state"] == "CANDIDATE" and i["whole_part_override"] is None)
    full_elims = sum(1 for p in part_eliminations if p["status"] == "full_elimination_safe")
    cond_elims = sum(1 for p in part_eliminations if p["status"] == "conditional_freshness_review")
    review_groups = sum(1 for p in part_eliminations if p["status"] == "needs_review_pending")
    total_verified_saving_fen: int | None = 0 if (full_elims == 0 and review_groups == 0) else None
    conditional_saving_fen: int | None = 0 if cond_elims == 0 else None

    return {
        "netlist_available": netlist_available,
        "summary": {
            "evaluated_rc_count": len(items),
            "blocked_count": blocked_count,
            "needs_review_count": review_count,
            "safe_candidate_count": candidate_count,
            "full_eliminations": full_elims,
            "conditional_eliminations": cond_elims,
            "needs_review_groups": review_groups,
            "partial_zero_saving_groups": sum(
                1 for p in part_eliminations if p["status"] == "partial_blocked_zero_saving"
            ),
            "total_verified_saving_fen": total_verified_saving_fen,
            "conditional_saving_fen": conditional_saving_fen,
            "savings_reconciled_by_cost_engine": False,
        },
        "items": items,
        "part_eliminations": part_eliminations,
    }
