"""One-shot board pre-fab audit pipeline (`audit_board`) & Chinese Markdown report renderer."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import EXIT_ERROR, EXIT_OK, EXIT_UNKNOWN, __version__
from .bom import load_catalog_overrides
from .catalog import OfflineCatalog
from .cost import analyze_bom_cost, load_rates, money
from .dfm import check_pcb_dfm
from .guardrails import check_safety_guardrails
from .parser import compute_dir_sha256, inspect_eprj3
from .rules import check_fab_gates

_PRIORITY_RANK = {
    "P0_BLOCKER": 0,
    "P1_COST": 1,
    "P2_DFM_WARN": 2,
    "P3_MANUAL_VERIFY": 3,
}

_READONLY_CONSTRAINT = "本工具严格只读，改板后需重新运行 jlc-fabgate audit 复检至 P0_BLOCKER 归零"


def _build_agent_actions(
    inspection: dict[str, Any],
    fab_gates: dict[str, Any] | None,
    pcb_dfm: dict[str, Any] | None,
    guardrails: dict[str, Any] | None,
    bom_cost: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Build deterministic priority-sorted machine-readable repair instructions for upstream AI agents."""
    actions: list[dict[str, Any]] = []
    counters: dict[str, int] = {}

    def next_id(prefix: str) -> str:
        n = counters.get(prefix, 0) + 1
        counters[prefix] = n
        return f"ACT-{prefix}-{n:03d}"

    def add(
        prefix: str,
        priority: str,
        pillar: str,
        target_scope: str,
        targets: list[str],
        summary: str,
        suggested_fix: str,
        safety_constraint: str = _READONLY_CONSTRAINT,
    ) -> None:
        actions.append(
            {
                "action_id": next_id(prefix),
                "priority": priority,
                "pillar": pillar,
                "target_scope": target_scope,
                "targets": targets,
                "summary": summary,
                "suggested_fix": suggested_fix,
                "safety_constraint": safety_constraint,
            }
        )

    # 0. Inspection errors / board selection / canvas unit warnings
    if inspection.get("status") == "error":
        errs = inspection.get("parse_errors") or []
        if errs:
            for e in errs:
                add(
                    "PARSE-ERR",
                    "P0_BLOCKER",
                    "inspection",
                    "board",
                    [f"{e.get('file', '')}:{e.get('line_no', '?')}"],
                    f"源码文件 {e.get('file')} 第 {e.get('line_no')} 行解析失败：{e.get('reason')}",
                    "检查并修复损坏的 JSON 记录行或重新从嘉立创 EDA 导出完整 .eprj3 工程目录",
                )
        else:
            add(
                "PARSE-ERR",
                "P0_BLOCKER",
                "inspection",
                "board",
                [str(inspection.get("project_name") or "project")],
                str(inspection.get("error") or "工程解析失败"),
                "确认传入的是包含 pcb/ 与 sch/ 源码的完整 .eprj3 工程目录",
            )
        return actions

    if inspection.get("status") == "needs_board_selection":
        boards = [str(b.get("pcb_title") or b.get("board_id")) for b in inspection.get("available_boards") or []]
        add(
            "BOARD-SEL",
            "P3_MANUAL_VERIFY",
            "inspection",
            "order_config",
            boards,
            f"多板工程包含 {len(boards)} 块 PCB，需显式指定目标板卡",
            "向用户展示可选板卡列表，并使用 --board / board_id 参数重新调用 audit_board",
        )
        return actions

    if not (inspection.get("canvas") or {}).get("unit_valid", True):
        unit = (inspection.get("canvas") or {}).get("unit")
        add(
            "UNIT-REV",
            "P3_MANUAL_VERIFY",
            "inspection",
            "board",
            ["CANVAS.unit"],
            f"CANVAS.unit='{unit}' 非规范小写值（mil/mm/inch）",
            "在嘉立创 EDA 中重新保存 PCB 或核实尺寸单位与实物长宽一致",
        )

    # 1. PCB physical DFM checks
    if pcb_dfm:
        for chk in pcb_dfm.get("checks", []):
            cid = chk["rule_id"]
            for f in chk.get("findings", []):
                sev = f.get("severity")
                code = f.get("code", "")
                if sev == "info":
                    continue
                target = str(f.get("target") or "board")
                if cid == "DFM-01":
                    if sev == "fail":
                        scope = "board" if code == "EDGE_CLEARANCE_NO_OUTLINE" else "component"
                        add(
                            "DFM-EDGE",
                            "P0_BLOCKER",
                            "pcb_dfm",
                            scope,
                            [target],
                            f["message"],
                            (
                                "在 PCB 中补齐闭合 Layer 11 板框轮廓"
                                if code == "EDGE_CLEARANCE_NO_OUTLINE"
                                else f"在 PCB 中将 {target} 对应器件/过孔向板内平移至少 0.35 mm（推荐留足 ≥ 0.50 mm）或适当扩大板框"
                            ),
                        )
                    elif sev == "warn":
                        add(
                            "DFM-EDGE",
                            "P2_DFM_WARN",
                            "pcb_dfm",
                            "component",
                            [target],
                            f["message"],
                            f"若采用 V-Cut 拼板出货，建议将 {target} 距板边留足 ≥ 0.50 mm",
                        )
                elif cid == "DFM-02":
                    if sev == "fail":
                        add(
                            "DFM-OUTLINE",
                            "P0_BLOCKER",
                            "pcb_dfm",
                            "board",
                            ["Layer11"],
                            f["message"],
                            "在 Layer 11（Board Outline 层）补齐/吸附悬挂端点，确保板框形成完整闭合轮廓",
                        )
                    elif sev == "warn":
                        add(
                            "DFM-OUTLINE",
                            "P2_DFM_WARN",
                            "pcb_dfm",
                            "board",
                            ["Layer11"],
                            f["message"],
                            "核对 Layer 11 多余闭合环是否为合法内槽或安装开孔，以免铣边误判",
                        )
                elif cid == "DFM-03":
                    if sev == "fail":
                        add(
                            "DFM-PWR",
                            "P0_BLOCKER",
                            "pcb_dfm",
                            "net",
                            [target],
                            f["message"],
                            f"加宽电源网络 {target} 的最窄铜走线、改用整片铺铜或升厚铜箔（2 oz）以满足声明载流",
                        )
                    elif sev == "warn":
                        add(
                            "DFM-PWR",
                            "P2_DFM_WARN",
                            "pcb_dfm",
                            "net",
                            [target],
                            f["message"],
                            f"建议将电源干线 {target} 加宽至 ≥ 10 mil（或按实际工作电流核算温升）",
                        )
                elif cid == "DFM-04":
                    if sev == "fail":
                        fix_msg = (
                            f"网络 {target} 存在无法验证拓扑的同名铺铜，请人工在 EDA 中复核连通性或补齐简单闭合铺铜/走线后复检（禁止自动放行）"
                            if f.get("code") == "POUR_GEOMETRY_UNKNOWN"
                            else f"在 PCB 中补全网络 {target} 的缺失铜走线/过孔或可验证的实心铺铜连接，直至所有焊盘处于同一连通簇"
                        )
                        add(
                            "DFM-NET",
                            "P0_BLOCKER",
                            "pcb_dfm",
                            "net",
                            [target],
                            f["message"],
                            fix_msg,
                        )
                    elif sev == "warn":
                        add(
                            "DFM-NET",
                            "P2_DFM_WARN",
                            "pcb_dfm",
                            "net",
                            [target],
                            f["message"],
                            f"核对单端网络 {target} 是否存在原理图错标/漏接；若确为悬空脚，可改名为 NC_*",
                        )

    # 2. Fab gates (2026 coupon / Economic SMT / surcharges)
    if fab_gates:
        for f in fab_gates["free_pcb_coupon_2026"].get("findings", []):
            sev = f.get("severity")
            if sev == "error":
                add(
                    "FAB-COUPON",
                    "P1_COST",
                    "fab_gates",
                    "order_config" if f["code"] in ("QUANTITY_NOT_5", "CUSTOMER_PANELIZE_BREAKS_COUPON", "SOLDERMASK_NOT_GREEN_4_6L", "SOLDERMASK_NOT_GREEN_1L", "SOLDERMASK_NOT_FREE_1_2L", "THICKNESS_NOT_FREE_4_6L", "THICKNESS_NOT_FREE_1_2L", "HASL_FREE_COUPON_CANCELLED", "SURFACE_FINISH_NOT_FREE_COUPON", "ENIG_NOT_FREE_1L") else "board",
                    [f["code"]],
                    f["message"],
                    "若需核销 2026 免费打样券，请按门禁提示调整板框/阻焊色/板厚/表面处理或单片 5 片出货配置",
                )
            elif sev == "warning":
                add(
                    "FAB-REV",
                    "P3_MANUAL_VERIFY",
                    "fab_gates",
                    "order_config",
                    [f["code"]],
                    f["message"],
                    "在嘉立创下单页或 order_config 中补充该项工艺参数后复检",
                )
        for f in fab_gates["economic_smt_2026"].get("findings", []):
            sev = f.get("severity")
            if sev == "error":
                add(
                    "FAB-SMT",
                    "P1_COST",
                    "fab_gates",
                    "board",
                    [f["code"]],
                    f["message"],
                    "评估是否合并至单面贴装、替换 0201/细间距器件，否则需按标准型 SMT 产线预算下单",
                )
            elif sev == "warning":
                add(
                    "FAB-REV",
                    "P3_MANUAL_VERIFY",
                    "fab_gates",
                    "order_config",
                    [f["code"]],
                    f["message"],
                    "在 order_config 中确认板框尺寸与板厚参数后复检",
                )
        coupling = fab_gates.get("small_board_panel_coupling")
        if coupling and coupling.get("severity") == "error":
            add(
                "FAB-PANEL",
                "P1_COST",
                "fab_gates",
                "board",
                ["panel_coupling"],
                coupling["message"],
                "优先消除迫使升级标准型 SMT 的工艺触发项（如改回单面贴装），或将拼板成本计入总预算",
            )
        for sur in fab_gates.get("hidden_surcharges", []):
            add(
                "FAB-SUR",
                "P1_COST",
                "fab_gates",
                "board",
                [sur["code"]],
                sur["message"],
                "核对下单页实时计价并评估减少过孔密度、加宽线宽或控制沉金面积比例",
            )

    # 3. BOM cost ledger (safe swaps & unknown items)
    if bom_cost:
        for pe in (guardrails or {}).get("part_eliminations", []):
            if pe.get("status") == "full_elimination_safe" and pe.get("replacement"):
                rep = pe["replacement"]
                add(
                    "BOM-SWAP",
                    "P1_COST",
                    "bom_cost",
                    "component",
                    list(pe["designators"]),
                    pe["reason"],
                    f"将全板 {', '.join(pe['designators'])}（{pe['lcsc']}）统一替换为同封装不降级基础库 {rep['lcsc']}（{rep['mpn']}）",
                    safety_constraint="必须整组全部替换才能消除 ¥20 换料费；改板后需重新运行 jlc-fabgate audit 复检",
                )
        for reason in bom_cost.get("unknown_reasons", []):
            add(
                "BOM-UNK",
                "P3_MANUAL_VERIFY",
                "bom_cost",
                "order_config",
                ["bom_cost"],
                reason,
                "使用 --override my_overrides.csv 补充未知料号库归属，或运行 scripts/import_catalog_csv.py 同步最新贴片库 CSV",
                safety_constraint="严禁将未知料号按基础库或 ¥0 补齐",
            )
        if bom_cost.get("diff_fee_warning") and bom_cost["summary"].get("cross_tier_net_fen") is None:
            add(
                "BOM-DIFF",
                "P3_MANUAL_VERIFY",
                "bom_cost",
                "order_config",
                ["std_diff_fee_fen"],
                bom_cost["diff_fee_warning"],
                "若计划对比标准型 SMT，请在嘉立创官网导出两档实单报价差额后传入 order_config.std_diff_fee_fen",
                safety_constraint="未核实官网差价费前，禁止建议单面经济型订单切换至标准型",
            )

    # 4. Electrical safety guardrails
    if guardrails:
        for item in guardrails.get("items", []):
            state = item.get("state")
            des = str(item.get("designator") or "")
            if state == "BLOCKED":
                msg = "；".join(r["message"] for r in item.get("reasons", []))
                add(
                    "GR-LOCK",
                    "P3_MANUAL_VERIFY",
                    "guardrails",
                    "component",
                    [des],
                    f"{des}（{item.get('lcsc') or '无料号'}）已被安全护栏硬锁：{msg}",
                    "保留原器件选型，禁止自动化 Agent 执行基础库平替",
                    safety_constraint="硬锁约束：不得因降低换料费或工程注释诱导而绕过该安全锁",
                )
            elif state == "NEEDS_REVIEW":
                # Skip duplicate UNKNOWN_LIBRARY_STATUS already surfaced if we still want visibility? Keep explicit per component.
                msg = "；".join(r["message"] for r in item.get("reasons", []))
                add(
                    "GR-REV",
                    "P3_MANUAL_VERIFY",
                    "guardrails",
                    "component",
                    [des],
                    f"{des}（{item.get('lcsc') or '无料号'}）需人工工程复核：{msg}",
                    "请硬件工程师按原厂手册核算偏置曲线/ESR/库归属后再决定是否保留或更换",
                    safety_constraint="未通过人工复核前，不得计入安全省钱金额",
                )

    actions.sort(key=lambda a: (_PRIORITY_RANK.get(a["priority"], 99), a["action_id"]))
    return actions


def audit_board(
    project_path: str | Path,
    order_config: dict[str, Any] | None = None,
    board_id: str | None = None,
    catalog_path: Path | None = None,
    rules_path: Path | None = None,
    override_path: Path | None = None,
    verify_readonly_sha256: bool = True,
) -> dict[str, Any]:
    """Run full 4-stage read-only pre-fab audit on an .eprj3 project."""
    p = Path(project_path)
    sha_before = compute_dir_sha256(p) if (verify_readonly_sha256 and p.exists()) else None

    inspection = inspect_eprj3(p, board_id=board_id)

    if inspection["status"] == "error":
        actions = _build_agent_actions(inspection, None, None, None, None)
        return {
            "tool": "jlc-fabgate",
            "version": __version__,
            "exit_code": EXIT_ERROR,
            "status": "error",
            "readonly_sha256_verified": (
                sha_before == compute_dir_sha256(p) if (sha_before is not None and p.exists()) else None
            ),
            "inspection": inspection,
            "fab_gates": None,
            "pcb_dfm": None,
            "guardrails": None,
            "bom_cost": None,
            "agent_actions": actions,
        }

    if inspection["status"] == "needs_board_selection":
        actions = _build_agent_actions(inspection, None, None, None, None)
        return {
            "tool": "jlc-fabgate",
            "version": __version__,
            "exit_code": EXIT_UNKNOWN,
            "status": "needs_board_selection",
            "readonly_sha256_verified": sha_before == compute_dir_sha256(p) if sha_before else None,
            "inspection": inspection,
            "fab_gates": None,
            "pcb_dfm": None,
            "guardrails": None,
            "bom_cost": None,
            "agent_actions": actions,
        }

    overrides = load_catalog_overrides(override_path) if override_path else None
    rates = load_rates(rules_path)
    fab_gates = check_fab_gates(inspection, order_config=order_config, rules_path=rules_path)
    pcb_dfm = check_pcb_dfm(inspection, order_config=order_config)

    with OfflineCatalog(catalog_path) as catalog:
        guardrails = check_safety_guardrails(
            inspection,
            catalog=catalog,
            order_config=order_config,
            overrides=overrides,
            eco_extended_fee_fen=rates.eco_extended,
        )
        bom_cost = analyze_bom_cost(
            components=inspection["components"],
            catalog=catalog,
            fab_gates=fab_gates,
            guardrails=guardrails,
            order_config=order_config,
            rates=rates,
            overrides=overrides,
        )

    sha_after = compute_dir_sha256(p) if (verify_readonly_sha256 and p.exists()) else None
    readonly_ok = (sha_before == sha_after) if sha_before is not None else None
    agent_actions = _build_agent_actions(inspection, fab_gates, pcb_dfm, guardrails, bom_cost)

    # Exit code determination:
    # 3 = parse error / unreadable
    # 2 = any unknown unit, unknown library/quote, DFM FAIL blocker, or pending manual review
    # 0 = clean complete deterministic pass (DFM WARN still exits 0 with P2_DFM_WARN actions)
    has_unknown_or_review = (
        inspection["status"] == "warning"
        or not inspection["canvas"]["unit_valid"]
        or pcb_dfm["status"] == "FAIL"
        or bom_cost["status"] == "unknown"
        or fab_gates["free_pcb_coupon_2026"]["status"] == "needs_review"
        or fab_gates["economic_smt_2026"]["status"] == "needs_review"
        or guardrails["summary"]["needs_review_count"] > 0
    )
    exit_code = EXIT_UNKNOWN if has_unknown_or_review else EXIT_OK

    return {
        "tool": "jlc-fabgate",
        "version": __version__,
        "exit_code": exit_code,
        "status": "needs_attention" if exit_code == EXIT_UNKNOWN else "ok",
        "readonly_sha256": sha_after,
        "readonly_sha256_verified": readonly_ok,
        "inspection": inspection,
        "fab_gates": fab_gates,
        "pcb_dfm": pcb_dfm,
        "guardrails": guardrails,
        "bom_cost": bom_cost,
        "agent_actions": agent_actions,
    }


def render_audit_markdown(result: dict[str, Any]) -> str:
    """Render structured audit_board result as a clear Chinese Markdown report."""
    lines: list[str] = []
    status = result["status"]
    insp = result["inspection"]

    lines.append("# JLC FabGate（嘉立创投板闸门）离线体检报告")
    lines.append("")

    if status == "error":
        lines.append(f"**状态：输入错误（退出码 {result['exit_code']}）**")
        if insp.get("error"):
            lines.append(f"- 错误说明：{insp['error']}")
        for err in insp.get("parse_errors", []):
            lines.append(f"- 损坏记录：`{err['file']}` 第 {err['line_no']} 行 — {err['reason']}")
        return "\n".join(lines)

    if status == "needs_board_selection":
        lines.append(f"**状态：多板工程需指定板卡（退出码 {result['exit_code']}）**")
        lines.append(f"- {insp['message']}")
        lines.append("")
        lines.append("| 板卡名称 | PCB 标题 | PCB UUID | 源码路径 |")
        lines.append("| --- | --- | --- | --- |")
        for b in insp.get("available_boards", []):
            lines.append(f"| {b['board_title']} | {b['pcb_title']} | `{b['pcb_uuid']}` | `{b['pcb_file']}` |")
        lines.append("")
        lines.append("请使用 `--board <PCB 标题或 UUID>` 重新运行。")
        return "\n".join(lines)

    fg = result["fab_gates"]
    gr = result["guardrails"]
    bc = result["bom_cost"]
    cat_meta = bc.get("catalog_metadata") or {}

    lines.append(
        f"> 规则版本：`{fg['rules_version']}`（核验日 {fg['rules_verified_date']}） · "
        f"离线库快照：`{cat_meta.get('built_at', 'N/A')}`（SHA-256 前 12 位 `{str(cat_meta.get('source_sha256', ''))[:12]}`） · "
        f"源工程只读 SHA-256 零变动：`{'通过' if result.get('readonly_sha256_verified') else '未校验'}`"
    )
    lines.append(f"> 免责口径：{fg['disclaimer']}")
    lines.append("")

    # Section 1: Inspection Summary
    geom = insp["geometry"]
    ly = insp["layers"]
    asm = insp["assembly"]
    sb = insp["selected_board"]
    lines.append("## 一、工程只读解析摘要")
    lines.append(f"- **工程 / 板卡**：`{insp['project_name']}` / `{sb['board_title']}`（`{sb['pcb_file']}`）")
    lines.append(
        f"- **板框尺寸与板厚**：`{geom['width_mm']} × {geom['height_mm']} mm`，板厚 `{geom['thickness_mm']} mm`（{geom['thickness_source']}）"
    )
    lines.append(
        f"- **有效铜层**：声明 `{ly['declared_copper_count']}` 层 / 实际有铜 `{ly['effective_copper_count']}` 层"
        + (f"（空铜层：{[e['layer_name'] for e in ly['empty_copper_layers']]}）" if ly["empty_copper_layers"] else "")
    )
    lines.append(
        f"- **贴装与物料拆分**：贴装面 `{asm['mounting_sides']}`（Top SMD {asm['top_smd_count']} / Bottom SMD {asm['bottom_smd_count']}），"
        f"共 SMD `{asm['smd_count']}` 颗、THT 插件 `{asm['tht_count']}` 颗、DNP 不贴 `{asm['dnp_count']}` 颗、非 BOM 图元 `{asm['non_bom_count']}` 个"
    )
    if insp.get("warnings"):
        for w in insp["warnings"]:
            lines.append(f"- **解析提醒**：{w}")
    lines.append("")

    # Section 2: Fab Gates
    c_gate = fg["free_pcb_coupon_2026"]
    s_gate = fg["economic_smt_2026"]
    status_cn = {"eligible": "通过", "ineligible": "不满足", "needs_review": "待人工确认"}
    lines.append("## 二、2026 工艺门禁与免费打样券判定")
    lines.append(f"- **产线可行性**：{'可生产' if fg['fab_manufacturability']['manufacturable'] else '受限'}（建议 SMT 产线：`{fg['fab_manufacturability']['recommended_smt_tier']}`）")
    lines.append(f"- **2026 PCB 免费打样券**：**{status_cn.get(c_gate['status'], c_gate['status'])}**")
    for f in c_gate["findings"]:
        lines.append(f"  - [{f['severity'].upper()}] `{f['code']}`：{f['message']}")
    lines.append(f"- **2026 经济型 SMT 准入**：**{status_cn.get(s_gate['status'], s_gate['status'])}**")
    for f in s_gate["findings"]:
        lines.append(f"  - [{f['severity'].upper()}] `{f['code']}`：{f['message']}")
    if fg.get("small_board_panel_coupling"):
        lines.append(f"- **{fg['small_board_panel_coupling']['message']}**")
    if fg.get("hidden_surcharges"):
        lines.append("- **隐性加价预警**：")
        for s in fg["hidden_surcharges"]:
            lines.append(f"  - `{s['code']}`：{s['message']}")
    lines.append("")

    # Section 3: Physical PCB DFM
    dfm = result.get("pcb_dfm")
    if dfm:
        ds = dfm["summary"]
        lines.append("## 三、PCB 物理级 DFM 几何检查（DFM-01–DFM-04）")
        lines.append(
            f"- **总体状态**：`{dfm['status']}`（PASS `{ds['pass_count']}` / WARN `{ds['warn_count']}` / FAIL `{ds['fail_count']}`） · "
            f"核查焊盘 `{ds['checked_pads']}` 个、过孔 `{ds['checked_vias']}` 个、"
            f"连通网络 `{ds['routed_net_count']}/{ds['total_net_count']}`"
        )
        for chk in dfm["checks"]:
            lines.append(f"- **{chk['rule_id']} {chk['title']}**：`{chk['status']}`")
            for f in chk["findings"]:
                lines.append(f"  - [{f['severity'].upper()}] `{f['code']}`：{f['message']}")
        lines.append("")

    # Section 4: BOM Cost Ledger
    bs = bc["summary"]
    lines.append("## 四、离线库 BOM 成本精算账本（整数分口径）")
    lines.append(
        f"- **SMD 计费料号去重统计**：总计 `{bs['smd_unique_parts']}` 种（基础库 `{bs['smd_basic_parts']}` 种 / 扩展库 `{bs['smd_extended_parts']}` 种 / 未知 `{bs['smd_unknown_parts']}` 种）"
    )
    lines.append(
        f"- **已排除项**：THT 插件 `{bs['tht_component_count']}` 颗（不计入 ¥20 SMT 换料费）、DNP `{bs['dnp_component_count']}` 颗、非 BOM 图元 `{bs['non_bom_excluded_count']}` 个"
    )
    lines.append(f"- **经济型起步 + 换料小计**：`{money(bs['eco_subtotal_fen'])}`")
    lines.append(
        f"- **安全全消除换料降本**：可完全消除 `{bs['eliminable_extended_parts']}` 种扩展料，立省 `{money(bs['total_safe_saving_fen'])}` → 优化后小计 `{money(bs['eco_after_safe_swap_fen'])}`"
    )
    if bc.get("std_start_breakdown_note"):
        lines.append(f"- **标准型起步费构成**：{bc['std_start_breakdown_note']}")
    if bc.get("diff_fee_warning"):
        lines.append(f"- **官网「差价费」防误导提醒**：{bc['diff_fee_warning']}")
    if bs["cross_tier_net_fen"] is not None:
        lines.append(
            f"- **已录入实单差额的跨档对比**：标准型小计 `{money(bs['std_subtotal_fen'])}`，其他费用差额 `{money(bs['verified_x_fen'])}`，"
            f"结论 `{bs['cross_tier_recommendation']}`（净差额 `{money(bs['cross_tier_net_fen'])}`）"
        )
    if bc.get("unknown_reasons"):
        for u in bc["unknown_reasons"]:
            lines.append(f"- **待确认项（绝不补零）**：{u}")
    lines.append("")

    # Section 5: Safety Guardrails
    gs = gr["summary"]
    lines.append("## 五、阻容级确定性电气安全护栏")
    lines.append(
        f"- **评估阻容总数**：`{gs['evaluated_rc_count']}` 颗 · "
        f"硬锁禁止（BLOCKED）`{gs['blocked_count']}` · "
        f"人工复核（NEEDS_REVIEW）`{gs['needs_review_count']}` · "
        f"安全候选（CANDIDATE）`{gs['safe_candidate_count']}` · "
        f"部分替换零收益拦截组 `{gs['partial_zero_saving_groups']}`"
    )
    if gr["part_eliminations"]:
        lines.append("")
        lines.append("| 扩展料号 | 位号列表 | 全消除结论 | 可省换料费 | 推荐基础库平替 | 说明 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for pe in gr["part_eliminations"]:
            rep = pe.get("replacement")
            rep_str = f"`{rep['lcsc']}` ({rep['mpn']})" if rep else "—"
            lines.append(
                f"| `{pe['lcsc']}` | {', '.join(pe['designators'])} | `{pe['status']}` | {money(pe['saving_fen'])} | {rep_str} | {pe['reason']} |"
            )

    flagged = [i for i in gr["items"] if i["state"] in ("BLOCKED", "NEEDS_REVIEW") or i["whole_part_override"]]
    if flagged:
        lines.append("")
        lines.append("### 护栏拦截与复核明细")
        for item in flagged:
            r_msgs = "；".join(r["message"] for r in item["reasons"])
            tag = item["whole_part_override"] or item["state"]
            lines.append(f"- **{item['designator']}**（`{item['lcsc'] or '无料号'}`，`{tag}`）：{r_msgs}")

    # Section 6: Agent Actions
    actions = result.get("agent_actions") or []
    lines.append("")
    lines.append("## 六、AI Agent 结构化修复指令（agent_actions）")
    if not actions:
        lines.append("- 无待处理项（可直接进入投板导出流程）。")
    else:
        p_counts = {p: sum(1 for a in actions if a["priority"] == p) for p in ("P0_BLOCKER", "P1_COST", "P2_DFM_WARN", "P3_MANUAL_VERIFY")}
        lines.append(
            f"- 共 `{len(actions)}` 条：`P0_BLOCKER` `{p_counts['P0_BLOCKER']}` · "
            f"`P1_COST` `{p_counts['P1_COST']}` · `P2_DFM_WARN` `{p_counts['P2_DFM_WARN']}` · "
            f"`P3_MANUAL_VERIFY` `{p_counts['P3_MANUAL_VERIFY']}`"
        )
        for a in actions[:20]:
            lines.append(f"- **[{a['priority']}]** `{a['action_id']}` ({a['pillar']} / {a['target_scope']}): {a['summary']} → 建议：{a['suggested_fix']}")
        if len(actions) > 20:
            lines.append(f"- ...（其余 {len(actions) - 20} 条详见 JSON 输出 `agent_actions` 字段）")

    lines.append("")
    lines.append(f"---\n*退出码：`{result['exit_code']}`（0=完整通过，2=存在待确认/未知项或 DFM 阻断，3=输入损坏）*")
    return "\n".join(lines)
