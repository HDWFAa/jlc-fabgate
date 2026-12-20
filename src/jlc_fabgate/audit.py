"""One-shot board pre-fab audit pipeline (`audit_board`) & Chinese Markdown report renderer."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import EXIT_ERROR, EXIT_OK, EXIT_UNKNOWN, __version__
from .bom import load_catalog_overrides
from .catalog import OfflineCatalog
from .cost import analyze_bom_cost, load_rates, money
from .guardrails import check_safety_guardrails
from .parser import compute_dir_sha256, inspect_eprj3
from .rules import check_fab_gates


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
            "guardrails": None,
            "bom_cost": None,
        }

    if inspection["status"] == "needs_board_selection":
        return {
            "tool": "jlc-fabgate",
            "version": __version__,
            "exit_code": EXIT_UNKNOWN,
            "status": "needs_board_selection",
            "readonly_sha256_verified": sha_before == compute_dir_sha256(p) if sha_before else None,
            "inspection": inspection,
            "fab_gates": None,
            "guardrails": None,
            "bom_cost": None,
        }

    overrides = load_catalog_overrides(override_path) if override_path else None
    rates = load_rates(rules_path)
    fab_gates = check_fab_gates(inspection, order_config=order_config, rules_path=rules_path)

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

    # Exit code determination:
    # 3 = parse error / unreadable
    # 2 = any unknown unit, unknown library/quote, or pending manual review in gates/guardrails
    # 0 = clean complete deterministic pass
    has_unknown_or_review = (
        inspection["status"] == "warning"
        or not inspection["canvas"]["unit_valid"]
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
        "guardrails": guardrails,
        "bom_cost": bom_cost,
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

    # Section 3: BOM Cost Ledger
    bs = bc["summary"]
    lines.append("## 三、离线库 BOM 成本精算账本（整数分口径）")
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

    # Section 4: Safety Guardrails
    gs = gr["summary"]
    lines.append("## 四、阻容级确定性电气安全护栏")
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

    lines.append("")
    lines.append(f"---\n*退出码：`{result['exit_code']}`（0=完整通过，2=存在待确认/未知项，3=输入损坏）*")
    return "\n".join(lines)
