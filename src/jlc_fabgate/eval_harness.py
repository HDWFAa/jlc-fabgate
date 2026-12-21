"""v5.0 Stage B AI-Native Hardware Eval Harness (100% pure Python stdlib, read-only).

Four deterministic capabilities:
1. `diff_gate_reports` (+ `render_diff_markdown`): exact before/after audit report delta
   with integer-fen cost deltas and deterministic verdict classification.
2. `compute_eval_metrics`: read-only raw `.eprj3` text-byte vs `agent_actions` / `audit`
   JSON context compression metrics (coarse UTF-8 bytes / 4 token estimate).
3. `evaluate_electrical_margins`: Top-5 deterministic read-only electrical margin checks
   (EM-01 USB-C CC, EM-02 I2C pull-ups, EM-03 MCU strap/reset hard-shorts, EM-04 LDO
   dropout & power dissipation, EM-05 capacitor voltage derating). Never guesses missing
   inputs (`skipped_missing_input`) and never alters existing `exit_code` contracts.
4. `emit_lceda_advisory_script`: strictly read-only, injection-hardened advisory repair
   checklist and step-by-step instructions derived from `agent_actions`.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

from .cost import money
from .guardrails import (
    GROUND_NET_RE,
    LDO_1117_RE,
    _extract_declared_rail_voltage,
    _net_looks_like_power_rail,
)
from .validation import (
    DATA_TRUST_NOTICE,
    ensure_markdown_escaped,
    sanitize_markdown_code,
    sanitize_untrusted_text,
    validate_order_config,
)

PRIORITIES: tuple[str, ...] = (
    "P0_BLOCKER",
    "P1_COST",
    "P2_DFM_WARN",
    "P3_MANUAL_VERIFY",
)
DFM_RULE_IDS: tuple[str, ...] = ("DFM-01", "DFM-02", "DFM-03", "DFM-04", "DFM-05")

PROJECT_TEXT_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".eprj3",
        ".epro",
        ".epcb2",
        ".esch2",
        ".epan2",
        ".efoo2",
        ".esym2",
        ".elib2",
        ".ecfg",
    }
)
SKIP_DIR_NAMES: frozenset[str] = frozenset({".git", "__pycache__", ".pytest_cache", ".mypy_cache"})

TOKEN_ESTIMATOR_NOTE = "粗估口径：UTF-8 字节数 / 4，仅作上下文量级参考"
SERIALIZATION_NOTE = "JSON 字节数按 UTF-8 紧凑序列化（ensure_ascii=False, separators=(',', ':')）统计"
ADVISORY_HEADER = "# DRY-RUN ADVISORY ONLY: JLC FabGate 仅生成审查用修复清单，绝不直接修改任何源 .eprj3 文件。"

_SHELL_META_RE = re.compile(r"[`$;|&><\\'\"{}*?!~]+")
_USBC_HINT_RE = re.compile(r"(?:TYPE[\-_ ]?C|USB[\-_ ]?C)", re.IGNORECASE)
_LDO_KNOWN_RE = re.compile(
    r"(?:(?:AMS|LM|LD|AZ|AS|AP|NCP|TLV)1117|ME6211|ME6209|XC6206|RT9193|HT75\d\d|AP2112|SPX3819|LP5907|TPS7\d+)",
    re.IGNORECASE,
)
_I2C_NET_RE = re.compile(r"^(.*?)(SDA|SCL)(\d*)(.*)$", re.IGNORECASE)
_STRAP_NET_STRICT_RE = re.compile(
    r"^(?:NRST|BOOT0|BOOT1|GPIO0|CHIP_PU|EN|MCU_EN|ESP_EN|CHIP_EN)$",
    re.IGNORECASE,
)
_STRAP_NET_TOKEN_RE = re.compile(
    r"(?:^|[_\-\s/])(NRST|BOOT0|BOOT1|GPIO0|CHIP_PU)(?:$|[_\-\s/])",
    re.IGNORECASE,
)
_STRAP_PIN_TOKENS: frozenset[str] = frozenset({"EN", "NRST", "BOOT0", "GPIO0", "CHIP_PU"})
_RES_VALUE_PREFIX_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*(M|K|R)?\s*(?:Ω|OHM|OHMS)?$", re.IGNORECASE)
_RES_VALUE_RSTYLE_RE = re.compile(r"^([0-9]+)(M|K|R)([0-9]+)$", re.IGNORECASE)
_RES_DES_RE = re.compile(r"^R\d+", re.IGNORECASE)
_CAP_DES_RE = re.compile(r"^C\d+", re.IGNORECASE)
_IC_DES_RE = re.compile(r"^(?:U|IC|MCU)\d*", re.IGNORECASE)

_CC_NOMINAL_OHMS = 5100.0
_CC_TOL_FRAC = 0.05  # ±5% around nominal 5.1 kΩ (4845 Ω – 5355 Ω)
_I2C_MIN_OHMS = 1000.0
_I2C_MAX_OHMS = 10000.0
_LDO_MAX_POWER_W = 0.5
_LDO_1117_MIN_DROP_V = 1.0
_LDO_GENERIC_MIN_DROP_V = 0.2
_CAP_DERATE_FAIL = 1.25
_CAP_DERATE_WARN = 1.50


def _is_strict_int(val: Any) -> bool:
    return type(val) is int


def _is_finite_real(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _pin_tokens(pin_name: str) -> set[str]:
    return {tok for tok in re.split(r"[^A-Z0-9]+", str(pin_name or "").strip().upper()) if tok}


def _sanitize_shell_advisory_value(value: Any, max_len: int = 64) -> str:
    """Clean untrusted engineering identifier for safe plain-text / script advisory output.

    Strips control characters and newlines, collapses whitespace, neutralizes shell
    metacharacters (`$`, `` ` ``, `;`, `|`, `&`, `>`, `<`, `\\`, quotes, globs),
    and truncates length.
    """
    cleaned = sanitize_untrusted_text(value, max_len=max_len)
    if not cleaned:
        return "empty"
    cleaned = cleaned.replace("<->", " -- ")
    cleaned = cleaned.replace("$(", "_(").replace("${", "_{")
    cleaned = _SHELL_META_RE.sub("_", cleaned)
    return cleaned.strip() or "empty"


def _quote_advisory_token(value: Any, max_len: int = 64) -> str:
    """Return a single-quoted, metacharacter-free passive identifier token."""
    return f"'{_sanitize_shell_advisory_value(value, max_len=max_len)}'"


def _sanitize_advisory_prose(value: Any, max_len: int = 240) -> str:
    """Sanitize prose lines that may contain embedded untrusted labels (no shell injection tokens)."""
    cleaned = sanitize_untrusted_text(value, max_len=max_len)
    cleaned = cleaned.replace("<->", " -- ")
    cleaned = cleaned.replace("$(", "_(").replace("${", "_{")
    cleaned = _SHELL_META_RE.sub("_", cleaned)
    return cleaned


# ---------------------------------------------------------------------------
# 1. diff_gate_reports
# ---------------------------------------------------------------------------


def load_gate_report_input(raw: Any, label: str = "report") -> dict[str, Any]:
    """Load an audit report from either a JSON object dict or a local JSON file path."""
    if isinstance(raw, dict):
        return _validate_audit_report(raw, label=label)
    if isinstance(raw, Path):
        p = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise ValueError(f"{label} 不能为空路径字符串")
        p = Path(text)
    else:
        raise ValueError(f"{label} 必须是 audit 报告 JSON 对象或本地 JSON 文件路径，当前类型：{type(raw).__name__}")
    if not p.exists():
        raise FileNotFoundError(f"{label} 文件不存在：{p}")
    if not p.is_file():
        raise ValueError(f"{label} 不是有效文件：{p}")
    data = json.loads(p.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"{label} 文件顶层必须是 JSON 对象，当前类型：{type(data).__name__}")
    return _validate_audit_report(data, label=label)


def _validate_audit_report(report: Any, label: str = "report") -> dict[str, Any]:
    if not isinstance(report, dict):
        raise ValueError(f"{label} 必须是 JSON 对象，当前类型：{type(report).__name__}")
    if "tool" in report and report["tool"] != "jlc-fabgate":
        raise ValueError(f"{label}.tool 必须为 'jlc-fabgate'，当前值：{report['tool']!r}")
    if "exit_code" not in report or not _is_strict_int(report["exit_code"]):
        raise ValueError(f"{label}.exit_code 必须是严格整数（0/2/3）")
    if "status" not in report or not isinstance(report["status"], str) or not report["status"].strip():
        raise ValueError(f"{label}.status 必须是非空字符串")
    actions = report.get("agent_actions")
    if not isinstance(actions, list):
        raise ValueError(f"{label}.agent_actions 必须是列表")
    for idx, act in enumerate(actions):
        if not isinstance(act, dict):
            raise ValueError(f"{label}.agent_actions[{idx}] 必须是对象")
        aid = act.get("action_id")
        prio = act.get("priority")
        if not isinstance(aid, str) or not aid.strip():
            raise ValueError(f"{label}.agent_actions[{idx}].action_id 必须是非空字符串")
        if not isinstance(prio, str) or not prio.strip():
            raise ValueError(f"{label}.agent_actions[{idx}].priority 必须是非空字符串")

    pcb_dfm = report.get("pcb_dfm")
    if pcb_dfm is not None:
        if not isinstance(pcb_dfm, dict):
            raise ValueError(f"{label}.pcb_dfm 必须是对象或 null")
        ds = pcb_dfm.get("summary")
        if ds is not None and not isinstance(ds, dict):
            raise ValueError(f"{label}.pcb_dfm.summary 必须是对象或 null")
        if isinstance(ds, dict):
            for int_k in ("pass_count", "warn_count", "fail_count", "routed_net_count", "total_net_count"):
                if int_k in ds and ds[int_k] is not None and not _is_strict_int(ds[int_k]):
                    raise ValueError(f"{label}.pcb_dfm.summary.{int_k} 必须是整数或 null")

    bom_cost = report.get("bom_cost")
    if bom_cost is not None:
        if not isinstance(bom_cost, dict):
            raise ValueError(f"{label}.bom_cost 必须是对象或 null")
        bs = bom_cost.get("summary")
        if bs is not None and not isinstance(bs, dict):
            raise ValueError(f"{label}.bom_cost.summary 必须是对象或 null")
        if isinstance(bs, dict):
            for fen_k in ("eco_subtotal_fen", "eco_after_safe_swap_fen", "total_safe_saving_fen"):
                if fen_k in bs and bs[fen_k] is not None and not _is_strict_int(bs[fen_k]):
                    raise ValueError(f"{label}.bom_cost.summary.{fen_k} 必须是整数（分）或 null")

    return report


def _int_delta(before: int | None, after: int | None) -> int | None:
    if _is_strict_int(before) and _is_strict_int(after):
        return after - before  # type: ignore[operator]
    return None


def _compact_action(act: dict[str, Any]) -> dict[str, Any]:
    return {
        "action_id": sanitize_untrusted_text(act.get("action_id"), max_len=64),
        "priority": sanitize_untrusted_text(act.get("priority"), max_len=32),
        "rule_code": sanitize_untrusted_text(act.get("rule_code"), max_len=64),
        "pillar": sanitize_untrusted_text(act.get("pillar"), max_len=32),
        "summary": sanitize_untrusted_text(act.get("summary"), max_len=180),
    }


def _extract_dfm_checks_map(report: dict[str, Any]) -> dict[str, str | None]:
    out: dict[str, str | None] = {rid: None for rid in DFM_RULE_IDS}
    dfm = report.get("pcb_dfm")
    if not isinstance(dfm, dict):
        return out
    for chk in dfm.get("checks") or []:
        if isinstance(chk, dict) and isinstance(chk.get("rule_id"), str):
            st = chk.get("status")
            out[chk["rule_id"]] = str(st) if st is not None else None
    return out


def diff_gate_reports(before_report: dict[str, Any], after_report: dict[str, Any]) -> dict[str, Any]:
    """Compare two `audit_board` JSON reports and produce a deterministic integer-fen diff."""
    before = _validate_audit_report(before_report, label="before_report")
    after = _validate_audit_report(after_report, label="after_report")

    before_exit = int(before["exit_code"])
    after_exit = int(after["exit_code"])

    before_actions_map: dict[str, dict[str, Any]] = {}
    for a in before["agent_actions"]:
        before_actions_map.setdefault(str(a["action_id"]), a)
    after_actions_map: dict[str, dict[str, Any]] = {}
    for a in after["agent_actions"]:
        after_actions_map.setdefault(str(a["action_id"]), a)

    before_ids = set(before_actions_map)
    after_ids = set(after_actions_map)
    resolved_ids = sorted(before_ids - after_ids)
    remaining_ids = sorted(before_ids & after_ids)
    new_ids = sorted(after_ids - before_ids)

    by_priority: dict[str, dict[str, int]] = {}
    for prio in PRIORITIES:
        b_cnt = sum(1 for a in before["agent_actions"] if a["priority"] == prio)
        a_cnt = sum(1 for a in after["agent_actions"] if a["priority"] == prio)
        by_priority[prio] = {"before": b_cnt, "after": a_cnt, "delta": a_cnt - b_cnt}

    new_p0_ids = [aid for aid in new_ids if after_actions_map[aid]["priority"] == "P0_BLOCKER"]

    # DFM delta
    b_dfm = before.get("pcb_dfm") if isinstance(before.get("pcb_dfm"), dict) else None
    a_dfm = after.get("pcb_dfm") if isinstance(after.get("pcb_dfm"), dict) else None
    b_ds = (b_dfm.get("summary") or {}) if b_dfm else {}
    a_ds = (a_dfm.get("summary") or {}) if a_dfm else {}

    b_fail = b_ds.get("fail_count") if _is_strict_int(b_ds.get("fail_count")) else None
    a_fail = a_ds.get("fail_count") if _is_strict_int(a_ds.get("fail_count")) else None
    b_warn = b_ds.get("warn_count") if _is_strict_int(b_ds.get("warn_count")) else None
    a_warn = a_ds.get("warn_count") if _is_strict_int(a_ds.get("warn_count")) else None
    b_pass = b_ds.get("pass_count") if _is_strict_int(b_ds.get("pass_count")) else None
    a_pass = a_ds.get("pass_count") if _is_strict_int(a_ds.get("pass_count")) else None

    b_edge = float(b_ds["min_edge_clearance_mm"]) if _is_finite_real(b_ds.get("min_edge_clearance_mm")) else None
    a_edge = float(a_ds["min_edge_clearance_mm"]) if _is_finite_real(a_ds.get("min_edge_clearance_mm")) else None
    edge_delta = round(a_edge - b_edge, 5) if (b_edge is not None and a_edge is not None) else None

    b_routed = b_ds.get("routed_net_count") if _is_strict_int(b_ds.get("routed_net_count")) else None
    a_routed = a_ds.get("routed_net_count") if _is_strict_int(a_ds.get("routed_net_count")) else None
    b_total_net = b_ds.get("total_net_count") if _is_strict_int(b_ds.get("total_net_count")) else None
    a_total_net = a_ds.get("total_net_count") if _is_strict_int(a_ds.get("total_net_count")) else None

    b_checks = _extract_dfm_checks_map(before)
    a_checks = _extract_dfm_checks_map(after)
    all_rule_ids = sorted(set(b_checks) | set(a_checks))
    checks_delta = {
        rid: {
            "before": b_checks.get(rid),
            "after": a_checks.get(rid),
            "changed": b_checks.get(rid) != a_checks.get(rid),
        }
        for rid in all_rule_ids
    }

    # Cost delta (100% strict integer fen; None if either side is None)
    b_bs = (before["bom_cost"].get("summary") or {}) if isinstance(before.get("bom_cost"), dict) else {}
    a_bs = (after["bom_cost"].get("summary") or {}) if isinstance(after.get("bom_cost"), dict) else {}

    b_eco = b_bs.get("eco_subtotal_fen") if _is_strict_int(b_bs.get("eco_subtotal_fen")) else None
    a_eco = a_bs.get("eco_subtotal_fen") if _is_strict_int(a_bs.get("eco_subtotal_fen")) else None
    b_eco_swap = b_bs.get("eco_after_safe_swap_fen") if _is_strict_int(b_bs.get("eco_after_safe_swap_fen")) else None
    a_eco_swap = a_bs.get("eco_after_safe_swap_fen") if _is_strict_int(a_bs.get("eco_after_safe_swap_fen")) else None
    b_saving = b_bs.get("total_safe_saving_fen") if _is_strict_int(b_bs.get("total_safe_saving_fen")) else None
    a_saving = a_bs.get("total_safe_saving_fen") if _is_strict_int(a_bs.get("total_safe_saving_fen")) else None

    cost_delta_fen: dict[str, int | None] = {
        "eco_subtotal_before_fen": b_eco,
        "eco_subtotal_after_fen": a_eco,
        "eco_subtotal_delta_fen": _int_delta(b_eco, a_eco),
        "eco_after_safe_swap_before_fen": b_eco_swap,
        "eco_after_safe_swap_after_fen": a_eco_swap,
        "eco_after_safe_swap_delta_fen": _int_delta(b_eco_swap, a_eco_swap),
        "total_safe_saving_before_fen": b_saving,
        "total_safe_saving_after_fen": a_saving,
        "total_safe_saving_delta_fen": _int_delta(b_saving, a_saving),
    }

    # Verdict logic
    p0_before = by_priority["P0_BLOCKER"]["before"]
    p0_after = by_priority["P0_BLOCKER"]["after"]
    dfm_fail_increased = b_fail is not None and a_fail is not None and a_fail > b_fail
    dfm_fail_decreased = b_fail is not None and a_fail is not None and a_fail < b_fail

    if new_p0_ids or (before_exit == 0 and after_exit != 0) or dfm_fail_increased:
        verdict = "regressed"
        reasons: list[str] = []
        if new_p0_ids:
            reasons.append(f"新增 {len(new_p0_ids)} 项 P0_BLOCKER")
        if before_exit == 0 and after_exit != 0:
            reasons.append(f"exit_code 由 0 退化为 {after_exit}")
        if dfm_fail_increased:
            reasons.append(f"DFM fail_count 由 {b_fail} 增至 {a_fail}")
        verdict_reason = "；".join(reasons)
    elif before_exit != 0 and after_exit == 0 and not new_p0_ids:
        verdict = "improved_to_pass"
        verdict_reason = (
            f"exit_code 由 {before_exit} 修复为 0，无新增 P0_BLOCKER"
            f"（消除 {len(resolved_ids)} 项动作，留存 {len(remaining_ids)} 项）"
        )
    elif after_exit != 0 and (
        p0_after < p0_before
        or dfm_fail_decreased
        or (len(resolved_ids) > len(new_ids) and len(resolved_ids) > 0)
    ):
        verdict = "improved_still_blocked"
        imp_parts: list[str] = []
        if p0_after < p0_before:
            imp_parts.append(f"P0_BLOCKER {p0_before}→{p0_after}")
        if dfm_fail_decreased:
            imp_parts.append(f"DFM fail_count {b_fail}→{a_fail}")
        if len(resolved_ids) > len(new_ids):
            imp_parts.append(f"消除 {len(resolved_ids)} 项（新增 {len(new_ids)} 项）")
        verdict_reason = f"无回归但仍被阻断（exit_code={after_exit}）：" + "，".join(imp_parts)
    else:
        verdict = "unchanged"
        if resolved_ids or new_ids or (b_warn is not None and a_warn is not None and b_warn != a_warn):
            verdict_reason = (
                f"无阻断级别净变化（exit_code {before_exit}→{after_exit}；"
                f"动作变动 +{len(new_ids)}/-{len(resolved_ids)}，DFM warn {b_warn}→{a_warn}）"
            )
        else:
            verdict_reason = f"两份报告关键门禁指标一致（exit_code={after_exit}）"

    return {
        "tool": "jlc-fabgate",
        "verdict": verdict,
        "verdict_reason": verdict_reason,
        "exit_code_transition": {"before": before_exit, "after": after_exit},
        "status_transition": {"before": str(before["status"]), "after": str(after["status"])},
        "actions_delta": {
            "resolved": resolved_ids,
            "remaining": remaining_ids,
            "newly_introduced": new_ids,
            "resolved_count": len(resolved_ids),
            "remaining_count": len(remaining_ids),
            "newly_introduced_count": len(new_ids),
            "by_priority": by_priority,
            "resolved_details": [_compact_action(before_actions_map[aid]) for aid in resolved_ids],
            "newly_introduced_details": [_compact_action(after_actions_map[aid]) for aid in new_ids],
        },
        "dfm_delta": {
            "status_transition": {
                "before": b_dfm.get("status") if b_dfm else None,
                "after": a_dfm.get("status") if a_dfm else None,
            },
            "fail_count": {"before": b_fail, "after": a_fail, "delta": _int_delta(b_fail, a_fail)},
            "warn_count": {"before": b_warn, "after": a_warn, "delta": _int_delta(b_warn, a_warn)},
            "pass_count": {"before": b_pass, "after": a_pass, "delta": _int_delta(b_pass, a_pass)},
            "checks": checks_delta,
            "min_edge_clearance_mm": {
                "before": b_edge,
                "after": a_edge,
                "delta_mm": edge_delta,
            },
            "routed_net_count": {
                "before": b_routed,
                "after": a_routed,
                "delta": _int_delta(b_routed, a_routed),
            },
            "total_net_count": {
                "before": b_total_net,
                "after": a_total_net,
                "delta": _int_delta(b_total_net, a_total_net),
            },
        },
        "cost_delta_fen": cost_delta_fen,
        "data_trust_notice": DATA_TRUST_NOTICE,
    }


def _fmt_signed_fen(val: int | None) -> str:
    if val is None:
        return "未知（None）"
    if val > 0:
        return f"+{money(val)}"
    return money(val)


def render_diff_markdown(diff_result: dict[str, Any]) -> str:
    """Render structured `diff_gate_reports` result as safe Chinese Markdown."""
    et = diff_result["exit_code_transition"]
    ad = diff_result["actions_delta"]
    dd = diff_result["dfm_delta"]
    cd = diff_result["cost_delta_fen"]
    lines: list[str] = [
        "# JLC FabGate 修板前后差异评估报告（diff_gate_reports）",
        "",
        f"> **{DATA_TRUST_NOTICE}**",
        "",
        f"- **综合结论（verdict）**：`{diff_result['verdict']}` — {ensure_markdown_escaped(diff_result.get('verdict_reason', ''), 240)}",
        f"- **退出码跃迁**：`{et['before']}` → `{et['after']}`（状态 `{diff_result['status_transition']['before']}` → `{diff_result['status_transition']['after']}`）",
        "",
        "## 一、agent_actions 演进统计",
        f"- 已消除 `{ad['resolved_count']}` 项 · 留存 `{ad['remaining_count']}` 项 · 新增 `{ad['newly_introduced_count']}` 项",
        "",
        "| 优先级 | 修板前 | 修板后 | 变化 |",
        "| --- | :---: | :---: | :---: |",
    ]
    for prio in PRIORITIES:
        row = ad["by_priority"][prio]
        delta_s = f"+{row['delta']}" if row["delta"] > 0 else str(row["delta"])
        lines.append(f"| `{prio}` | {row['before']} | {row['after']} | `{delta_s}` |")

    if ad.get("resolved_details"):
        lines.append("")
        lines.append("### 已消除动作")
        for item in ad["resolved_details"][:20]:
            lines.append(
                f"- [{item['priority']}] `{sanitize_markdown_code(item['action_id'], 48)}` "
                f"(`{sanitize_markdown_code(item['rule_code'], 48)}`): {ensure_markdown_escaped(item['summary'], 220)}"
            )
    if ad.get("newly_introduced_details"):
        lines.append("")
        lines.append("### 新增动作")
        for item in ad["newly_introduced_details"][:20]:
            lines.append(
                f"- [{item['priority']}] `{sanitize_markdown_code(item['action_id'], 48)}` "
                f"(`{sanitize_markdown_code(item['rule_code'], 48)}`): {ensure_markdown_escaped(item['summary'], 220)}"
            )

    lines.extend(
        [
            "",
            "## 二、PCB DFM 状态跃迁",
            f"- **总体状态**：`{dd['status_transition']['before']}` → `{dd['status_transition']['after']}`"
            f"（FAIL `{dd['fail_count']['before']}`→`{dd['fail_count']['after']}`，"
            f"WARN `{dd['warn_count']['before']}`→`{dd['warn_count']['after']}`）",
            f"- **最小板边铜距**：`{dd['min_edge_clearance_mm']['before']}` → `{dd['min_edge_clearance_mm']['after']}` mm"
            + (
                f"（Δ `{dd['min_edge_clearance_mm']['delta_mm']:+.5f}` mm）"
                if dd["min_edge_clearance_mm"]["delta_mm"] is not None
                else ""
            ),
            f"- **连通网络数**：`{dd['routed_net_count']['before']}` → `{dd['routed_net_count']['after']}`",
            "",
            "| 规则 | 修板前 | 修板后 | 是否变化 |",
            "| --- | :---: | :---: | :---: |",
        ]
    )
    for rid, info in sorted(dd["checks"].items()):
        lines.append(f"| `{rid}` | `{info['before']}` | `{info['after']}` | `{'是' if info['changed'] else '否'}` |")

    lines.extend(
        [
            "",
            "## 三、整数分成本变化（cost_delta_fen）",
            f"- 经济型起步+换料小计变化：`{_fmt_signed_fen(cd['eco_subtotal_delta_fen'])}`",
            f"- 安全平替后小计变化：`{_fmt_signed_fen(cd['eco_after_safe_swap_delta_fen'])}`",
            f"- 可安全省钱金额变化：`{_fmt_signed_fen(cd['total_safe_saving_delta_fen'])}`",
        ]
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 2. compute_eval_metrics
# ---------------------------------------------------------------------------


def _compact_json_bytes(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def compute_eval_metrics(project_path: str | Path, audit_result: dict[str, Any]) -> dict[str, Any]:
    """Read-only measurement of raw `.eprj3` text size vs `agent_actions` / `audit` JSON bytes."""
    p = Path(project_path)
    root = p.parent if (p.exists() and p.is_file()) else p

    raw_project_bytes = 0
    raw_file_count = 0
    raw_files_by_ext: dict[str, int] = {}

    if root.exists() and root.is_dir():
        for entry in sorted(root.rglob("*")):
            if any(part in SKIP_DIR_NAMES for part in entry.parts):
                continue
            if not entry.is_file():
                continue
            ext = entry.suffix.lower()
            if ext not in PROJECT_TEXT_EXTENSIONS:
                continue
            try:
                sz = entry.stat().st_size
            except OSError:
                continue
            raw_project_bytes += sz
            raw_file_count += 1
            raw_files_by_ext[ext] = raw_files_by_ext.get(ext, 0) + sz

    agent_actions_bytes = _compact_json_bytes(audit_result.get("agent_actions") or [])
    audit_json_bytes = _compact_json_bytes(audit_result)

    raw_estimated_tokens = math.ceil(raw_project_bytes / 4)
    actions_estimated_tokens = math.ceil(agent_actions_bytes / 4)
    audit_estimated_tokens = math.ceil(audit_json_bytes / 4)

    actions_compression_ratio = round(raw_project_bytes / max(1, agent_actions_bytes), 1)
    audit_compression_ratio = round(raw_project_bytes / max(1, audit_json_bytes), 1)

    return {
        "raw_project_bytes": raw_project_bytes,
        "raw_file_count": raw_file_count,
        "raw_files_by_ext": dict(sorted(raw_files_by_ext.items())),
        "raw_estimated_tokens": raw_estimated_tokens,
        "agent_actions_bytes": agent_actions_bytes,
        "actions_estimated_tokens": actions_estimated_tokens,
        "audit_json_bytes": audit_json_bytes,
        "audit_estimated_tokens": audit_estimated_tokens,
        "actions_compression_ratio": actions_compression_ratio,
        "audit_compression_ratio": audit_compression_ratio,
        "token_estimator_note": TOKEN_ESTIMATOR_NOTE,
        "serialization_note": SERIALIZATION_NOTE,
    }


# ---------------------------------------------------------------------------
# 3. evaluate_electrical_margins (Top 5 deterministic read-only checks)
# ---------------------------------------------------------------------------


def _parse_resistor_ohms_text(raw: Any) -> float | None:
    if not raw:
        return None
    s = str(raw).strip().upper()
    s = s.replace("OHMS", "").replace("OHM", "").replace("Ω", "").replace(" ", "")
    if not s:
        return None
    m_r = _RES_VALUE_RSTYLE_RE.fullmatch(s)
    if m_r:
        whole, unit, frac = m_r.groups()
        mult = {"R": 1.0, "K": 1e3, "M": 1e6}[unit]
        return float(f"{whole}.{frac}") * mult
    m = _RES_VALUE_PREFIX_RE.fullmatch(s)
    if m:
        num_s, unit = m.groups()
        val = float(num_s)
        if not math.isfinite(val) or val <= 0.0:
            return None
        mult = {None: 1.0, "": 1.0, "R": 1.0, "K": 1e3, "M": 1e6}[unit]
        return val * mult
    return None


def _get_resistor_ohms(comp: dict[str, Any], cat_entry: dict[str, Any] | None) -> float | None:
    if cat_entry and _is_finite_real(cat_entry.get("value_ohms")) and float(cat_entry["value_ohms"]) > 0.0:
        return float(cat_entry["value_ohms"])
    return _parse_resistor_ohms_text(comp.get("value"))


def _is_resistor_comp(comp: dict[str, Any], cat_entry: dict[str, Any] | None) -> bool:
    if cat_entry and cat_entry.get("category") == "resistor":
        return True
    return bool(_RES_DES_RE.match(str(comp.get("designator") or "")))


def _is_capacitor_comp(comp: dict[str, Any], cat_entry: dict[str, Any] | None) -> bool:
    if cat_entry and cat_entry.get("category") == "capacitor":
        return True
    return bool(_CAP_DES_RE.match(str(comp.get("designator") or "")))


def _comp_lookup_catalog(comp: dict[str, Any], catalog: Any) -> dict[str, Any] | None:
    lcsc = str(comp.get("lcsc") or "").strip().upper()
    if not lcsc or catalog is None:
        return None
    return catalog.get_part(lcsc)


def _find_ground_resistors_on_net(
    net_name: str,
    netlist: dict[str, list[dict[str, str]]],
    comp_by_des: dict[str, dict[str, Any]],
    cat_by_des: dict[str, dict[str, Any] | None],
) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    seen: set[str] = set()
    for peer in netlist.get(net_name, []):
        des = str(peer.get("designator") or "")
        if not des or des in seen:
            continue
        comp = comp_by_des.get(des)
        if not comp or not comp.get("fitted", True):
            continue
        ce = cat_by_des.get(des)
        if not _is_resistor_comp(comp, ce):
            continue
        other_nets = {
            str(p.get("net") or "").strip()
            for p in comp.get("pins") or []
            if str(p.get("net") or "").strip() and str(p.get("net") or "").strip() != net_name
        }
        if any(GROUND_NET_RE.match(on) for on in other_nets):
            seen.add(des)
            hits.append(
                {
                    "designator": des,
                    "ohms": _get_resistor_ohms(comp, ce),
                    "gnd_nets": sorted(on for on in other_nets if GROUND_NET_RE.match(on)),
                }
            )
    return hits


def _find_pullup_resistors_on_net(
    net_name: str,
    netlist: dict[str, list[dict[str, str]]],
    comp_by_des: dict[str, dict[str, Any]],
    cat_by_des: dict[str, dict[str, Any] | None],
    user_rails: dict[str, float],
) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    seen: set[str] = set()
    for peer in netlist.get(net_name, []):
        des = str(peer.get("designator") or "")
        if not des or des in seen:
            continue
        comp = comp_by_des.get(des)
        if not comp or not comp.get("fitted", True):
            continue
        ce = cat_by_des.get(des)
        if not _is_resistor_comp(comp, ce):
            continue
        other_nets = {
            str(p.get("net") or "").strip()
            for p in comp.get("pins") or []
            if str(p.get("net") or "").strip() and str(p.get("net") or "").strip() != net_name
        }
        pwr_nets: list[str] = []
        for on in sorted(other_nets):
            if GROUND_NET_RE.match(on):
                continue
            v = _extract_declared_rail_voltage(on, user_rails)
            if (v is not None and v > 0.0) or _net_looks_like_power_rail(on, netlist, des) is not None:
                pwr_nets.append(on)
        if pwr_nets:
            seen.add(des)
            hits.append(
                {
                    "designator": des,
                    "ohms": _get_resistor_ohms(comp, ce),
                    "rail_nets": pwr_nets,
                }
            )
    return hits


def _check_em01_usbc_cc(
    components: list[dict[str, Any]],
    netlist: dict[str, list[dict[str, str]]],
    comp_by_des: dict[str, dict[str, Any]],
    cat_by_des: dict[str, dict[str, Any] | None],
    user_rails: dict[str, float],
) -> dict[str, Any]:
    usbc_parts: list[tuple[dict[str, Any], list[str], list[str]]] = []
    for comp in components:
        if not comp.get("fitted", True):
            continue
        blob = " ".join(
            str(comp.get(k) or "") for k in ("device_name", "value", "description", "footprint")
        )
        cc1_nets: list[str] = []
        cc2_nets: list[str] = []
        for pin in comp.get("pins") or []:
            toks = _pin_tokens(str(pin.get("pin_name") or ""))
            net = str(pin.get("net") or "").strip()
            if not net:
                continue
            if "CC1" in toks and net not in cc1_nets:
                cc1_nets.append(net)
            if "CC2" in toks and net not in cc2_nets:
                cc2_nets.append(net)
        if _USBC_HINT_RE.search(blob) or (cc1_nets and cc2_nets):
            usbc_parts.append((comp, cc1_nets, cc2_nets))

    if not usbc_parts:
        return {
            "check_id": "EM-01",
            "title": "USB-C CC 下拉检查",
            "status": "skipped_missing_input",
            "summary": "未在网表中识别到 USB-C / Type-C 器件或 CC1/CC2 引脚",
            "details": {"connectors": []},
        }

    connector_results: list[dict[str, Any]] = []
    overall_rank = {"pass": 0, "skipped_missing_input": 1, "warn": 2, "fail": 3}
    worst = "pass"
    saw_evaluated = False

    def bump(st: str) -> None:
        nonlocal worst
        if overall_rank[st] > overall_rank[worst]:
            worst = st

    for comp, cc1_nets, cc2_nets in usbc_parts:
        des = str(comp.get("designator") or "?")
        if not cc1_nets and not cc2_nets:
            connector_results.append(
                {"designator": des, "status": "skipped_missing_input", "issues": ["未提取到 CC1/CC2 引脚网络"]}
            )
            bump("skipped_missing_input")
            continue

        saw_evaluated = True
        issues: list[str] = []
        c_status = "pass"

        def c_bump(st: str) -> None:
            nonlocal c_status
            if overall_rank[st] > overall_rank[c_status]:
                c_status = st

        shared_cc = sorted(set(cc1_nets) & set(cc2_nets))
        if shared_cc:
            c_bump("fail")
            issues.append(f"CC1 与 CC2 短接到同一网络 {shared_cc}，共用单下拉不符合 USB-C 独立 5.1 kΩ 规范")

        cc1_res = [r for n in cc1_nets for r in _find_ground_resistors_on_net(n, netlist, comp_by_des, cat_by_des)]
        cc2_res = [r for n in cc2_nets for r in _find_ground_resistors_on_net(n, netlist, comp_by_des, cat_by_des)]
        shared_res = sorted({r["designator"] for r in cc1_res} & {r["designator"] for r in cc2_res})
        if shared_res:
            c_bump("fail")
            issues.append(f"CC1 与 CC2 共用同一接地电阻 {shared_res}")

        lo = _CC_NOMINAL_OHMS * (1.0 - _CC_TOL_FRAC)
        hi = _CC_NOMINAL_OHMS * (1.0 + _CC_TOL_FRAC)

        pin_report: dict[str, Any] = {}
        for label, nets, res_list in (("CC1", cc1_nets, cc1_res), ("CC2", cc2_nets, cc2_res)):
            if not nets:
                c_bump("fail")
                issues.append(f"缺少 {label} 引脚网络连接")
                pin_report[label] = {"nets": [], "resistors": []}
                continue
            bad_direct = False
            for n in nets:
                if GROUND_NET_RE.match(n):
                    c_bump("fail")
                    issues.append(f"{label} 直接短接到地网 {n}")
                    bad_direct = True
                else:
                    v = _extract_declared_rail_voltage(n, user_rails)
                    if v is not None and v > 0.0:
                        c_bump("fail")
                        issues.append(f"{label} 直接短接到电源轨 {n}（{v:g}V）")
                        bad_direct = True
            if not bad_direct:
                if not res_list:
                    c_bump("fail")
                    issues.append(f"{label}（网络 {nets}）未检测到接地的独立 5.1 kΩ 下拉电阻")
                else:
                    known_vals = [r["ohms"] for r in res_list if r["ohms"] is not None]
                    if not known_vals:
                        c_bump("skipped_missing_input")
                        issues.append(f"{label} 下拉电阻 {[r['designator'] for r in res_list]} 阻值缺失，无法核对 5.1 kΩ")
                    else:
                        if len(known_vals) == len(res_list):
                            r_eff = 1.0 / sum(1.0 / v for v in known_vals)
                        else:
                            r_eff = known_vals[0]
                        if not (lo <= r_eff <= hi):
                            c_bump("warn")
                            issues.append(
                                f"{label} 等效下拉阻值 {r_eff:.1f} Ω 超出 5.1 kΩ ±5% 区间（{lo:.0f}–{hi:.0f} Ω）"
                            )
            pin_report[label] = {"nets": nets, "resistors": res_list}

        connector_results.append(
            {"designator": des, "status": c_status, "pins": pin_report, "issues": issues}
        )
        bump(c_status)

    if not saw_evaluated:
        worst = "skipped_missing_input"

    if worst == "pass":
        summary = f"已核查 {len(connector_results)} 个 USB-C 器件，CC1/CC2 均各自接独立 5.1 kΩ（±5%）电阻到 GND"
    elif worst == "skipped_missing_input":
        summary = "识别到 USB-C 器件但缺少 CC 引脚连接或下拉电阻阻值输入，已诚实跳过"
    else:
        summary = f"USB-C CC 下拉检查检出 {sum(1 for c in connector_results if c['status'] in ('warn', 'fail'))} 个器件异常"

    return {
        "check_id": "EM-01",
        "title": "USB-C CC 下拉检查",
        "status": worst,
        "summary": summary,
        "details": {"connectors": connector_results},
    }


def _find_i2c_pairs(netlist: dict[str, list[dict[str, str]]]) -> list[tuple[str, str]]:
    by_key: dict[tuple[str, str, str], dict[str, str]] = {}
    for net in sorted(netlist):
        m = _I2C_NET_RE.fullmatch(net.strip())
        if not m:
            continue
        prefix, role, num, suffix = m.groups()
        # Avoid matching unrelated words that merely contain SDA/SCL inside a word.
        if prefix and prefix[-1].isalnum():
            continue
        if suffix and suffix[0].isalnum():
            continue
        key = (prefix.upper(), num, suffix.upper())
        by_key.setdefault(key, {})[role.upper()] = net
    pairs: list[tuple[str, str]] = []
    for key in sorted(by_key):
        grp = by_key[key]
        if "SDA" in grp and "SCL" in grp:
            pairs.append((grp["SDA"], grp["SCL"]))
    return pairs


def _check_em02_i2c_pullups(
    netlist: dict[str, list[dict[str, str]]],
    comp_by_des: dict[str, dict[str, Any]],
    cat_by_des: dict[str, dict[str, Any] | None],
    user_rails: dict[str, float],
) -> dict[str, Any]:
    pairs = _find_i2c_pairs(netlist)
    if not pairs:
        return {
            "check_id": "EM-02",
            "title": "I2C 上拉阻值检查",
            "status": "skipped_missing_input",
            "summary": "未在网表中识别到成对 SDA/SCL 网络",
            "details": {"pairs": []},
        }

    pair_results: list[dict[str, Any]] = []
    rank = {"pass": 0, "skipped_missing_input": 1, "warn": 2, "fail": 3}
    worst = "pass"
    saw_checked_res = False

    def bump(st: str) -> None:
        nonlocal worst
        if rank[st] > rank[worst]:
            worst = st

    for sda_net, scl_net in pairs:
        p_status = "pass"
        issues: list[str] = []
        line_info: dict[str, Any] = {}

        def p_bump(st: str) -> None:
            nonlocal p_status
            if rank[st] > rank[p_status]:
                p_status = st

        for role, net in (("SDA", sda_net), ("SCL", scl_net)):
            pullups = _find_pullup_resistors_on_net(net, netlist, comp_by_des, cat_by_des, user_rails)
            if not pullups:
                p_bump("warn")
                issues.append(f"{role}（{net}）未检测到接向电源轨的上拉电阻")
                line_info[role] = {"net": net, "pullups": [], "effective_ohms": None}
                continue
            known = [r["ohms"] for r in pullups if r["ohms"] is not None]
            if not known:
                p_bump("skipped_missing_input")
                issues.append(f"{role}（{net}）上拉电阻 {[r['designator'] for r in pullups]} 阻值未知")
                line_info[role] = {"net": net, "pullups": pullups, "effective_ohms": None}
                continue
            saw_checked_res = True
            r_eff = (1.0 / sum(1.0 / v for v in known)) if len(known) == len(pullups) else known[0]
            if r_eff < _I2C_MIN_OHMS or r_eff > _I2C_MAX_OHMS:
                p_bump("warn")
                issues.append(f"{role}（{net}）等效上拉阻值 {r_eff:.1f} Ω 超出 1 kΩ – 10 kΩ 常规区间")
            line_info[role] = {"net": net, "pullups": pullups, "effective_ohms": round(r_eff, 1)}

        pair_results.append({"sda": sda_net, "scl": scl_net, "status": p_status, "lines": line_info, "issues": issues})
        bump(p_status)

    if worst == "skipped_missing_input" and not saw_checked_res:
        summary = f"识别到 {len(pair_results)} 组 I2C 总线，但上拉电阻阻值缺失，已跳过"
    elif worst == "pass":
        summary = f"已核查 {len(pair_results)} 组 I2C 总线，SDA/SCL 上拉阻值均位于 1 kΩ – 10 kΩ 区间"
    else:
        summary = f"已核查 {len(pair_results)} 组 I2C 总线，检出 {sum(1 for x in pair_results if x['status'] != 'pass')} 组需复核"

    return {
        "check_id": "EM-02",
        "title": "I2C 上拉阻值检查",
        "status": worst,
        "summary": summary,
        "details": {"pairs": pair_results},
    }


def _check_em03_mcu_strap(
    components: list[dict[str, Any]],
    netlist: dict[str, list[dict[str, str]]],
    comp_by_des: dict[str, dict[str, Any]],
    cat_by_des: dict[str, dict[str, Any] | None],
    user_rails: dict[str, float],
) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    matched_nets: set[str] = set()

    # Case A: Check power / GND nets directly connected to MCU/IC strap or reset pins.
    for net in sorted(netlist):
        is_gnd = bool(GROUND_NET_RE.match(net))
        v = _extract_declared_rail_voltage(net, user_rails)
        is_pwr = v is not None and v > 0.0
        if not (is_gnd or is_pwr):
            continue
        for peer in netlist[net]:
            des = str(peer.get("designator") or "")
            comp = comp_by_des.get(des)
            if not comp or not comp.get("fitted", True):
                continue
            ce = cat_by_des.get(des)
            is_ic = (ce is not None and str(ce.get("category") or "").startswith("ic")) or bool(_IC_DES_RE.match(des))
            if not is_ic:
                continue
            toks = _pin_tokens(str(peer.get("pin_name") or "")) & _STRAP_PIN_TOKENS
            if not toks:
                continue
            tok = sorted(toks)[0]
            matched_nets.add(f"{des}.{peer.get('pin_name')}={net}")
            if tok in ("NRST", "EN", "CHIP_PU") and is_gnd:
                findings.append(
                    {
                        "target": f"{des}.{peer.get('pin_name')}",
                        "net": net,
                        "status": "warn",
                        "message": f"启动/复位脚 {des}.{peer.get('pin_name')} 直接硬短接到地网 {net} 且无上/下拉电阻，可能导致芯片锁死复位或无法使能",
                    }
                )
            else:
                rail_desc = f"地网 {net}" if is_gnd else f"电源轨 {net}（{v:g}V）"
                findings.append(
                    {
                        "target": f"{des}.{peer.get('pin_name')}",
                        "net": net,
                        "status": "warn",
                        "message": f"启动/复位脚 {des}.{peer.get('pin_name')} 直接硬短接到{rail_desc}且无电阻隔离，请确认启动模式与调试烧录安全性",
                    }
                )

    # Case B: Named strap/reset nets in netlist.
    for net in sorted(netlist):
        s_net = net.strip()
        if not (_STRAP_NET_STRICT_RE.fullmatch(s_net) or _STRAP_NET_TOKEN_RE.search(s_net)):
            continue
        matched_nets.add(net)
        has_res = any(
            _is_resistor_comp(comp_by_des[p["designator"]], cat_by_des.get(p["designator"]))
            for p in netlist[net]
            if p.get("designator") in comp_by_des and comp_by_des[p["designator"]].get("fitted", True)
        )
        findings.append(
            {
                "target": net,
                "net": net,
                "status": "pass",
                "has_resistor": has_res,
                "message": (
                    f"网络 {net} 已连接电阻，未发现直接硬短接到电源/地"
                    if has_res
                    else f"网络 {net} 未发现直接硬短接到电源/地（未检测到外置上/下拉电阻，请确认是否依赖内部上下拉）"
                ),
            }
        )

    if not matched_nets:
        return {
            "check_id": "EM-03",
            "title": "MCU 启动/复位脚提示",
            "status": "skipped_missing_input",
            "summary": "未识别到 EN / NRST / BOOT0 / GPIO0 等典型启动或复位网络",
            "details": {"items": []},
        }

    warn_cnt = sum(1 for f in findings if f["status"] == "warn")
    status = "warn" if warn_cnt > 0 else "pass"
    summary = (
        f"检出 {warn_cnt} 处启动/复位脚直接硬短接到电源或地（无电阻隔离）"
        if warn_cnt > 0
        else f"已核查 {len(matched_nets)} 项典型启动/复位网络，未发现硬短接冲突"
    )
    return {
        "check_id": "EM-03",
        "title": "MCU 启动/复位脚提示",
        "status": status,
        "summary": summary,
        "details": {"items": findings},
    }


def _lookup_rail_current(net_name: str, user_currents: dict[str, float]) -> float | None:
    if net_name in user_currents:
        return float(user_currents[net_name])
    upper = net_name.strip().upper()
    for k, v in user_currents.items():
        if k.strip().upper() == upper:
            return float(v)
    return None


def _check_em04_ldo_thermal(
    components: list[dict[str, Any]],
    cat_by_des: dict[str, dict[str, Any] | None],
    user_rails: dict[str, float],
    user_currents: dict[str, float],
) -> dict[str, Any]:
    ldo_parts: list[dict[str, Any]] = []
    for comp in components:
        if not comp.get("fitted", True):
            continue
        des = str(comp.get("designator") or "")
        ce = cat_by_des.get(des)
        blob = " ".join(str(comp.get(k) or "") for k in ("device_name", "value", "description"))
        if (ce and ce.get("category") == "ic_ldo") or _LDO_KNOWN_RE.search(blob):
            ldo_parts.append(comp)

    if not ldo_parts:
        return {
            "check_id": "EM-04",
            "title": "LDO 压差与估算功耗",
            "status": "skipped_missing_input",
            "summary": "未在工程中识别到已知 LDO 器件",
            "details": {"ldos": []},
        }

    ldo_results: list[dict[str, Any]] = []
    evaluated_statuses: list[str] = []

    for comp in ldo_parts:
        des = str(comp.get("designator") or "?")
        blob = " ".join(str(comp.get(k) or "") for k in ("device_name", "value", "description"))
        is_1117 = bool(LDO_1117_RE.search(blob))

        vin_net: str | None = None
        vout_net: str | None = None
        for pin in comp.get("pins") or []:
            net = str(pin.get("net") or "").strip()
            if not net or GROUND_NET_RE.match(net):
                continue
            toks = _pin_tokens(str(pin.get("pin_name") or ""))
            pnum = str(pin.get("pin_number") or "").strip()
            if vin_net is None and (("VIN" in toks or "IN" in toks) or (is_1117 and pnum == "3")):
                vin_net = net
            elif vout_net is None and (
                ("VOUT" in toks or "OUT" in toks or "VO" in toks) or (is_1117 and pnum in ("2", "4"))
            ):
                vout_net = net

        vin_v = _extract_declared_rail_voltage(vin_net, user_rails) if vin_net else None
        vout_v = _extract_declared_rail_voltage(vout_net, user_rails) if vout_net else None
        i_out = _lookup_rail_current(vout_net, user_currents) if vout_net else None

        missing: list[str] = []
        if not vin_net:
            missing.append("vin_net")
        elif vin_v is None:
            missing.append(f"rail_voltages['{vin_net}']")
        if not vout_net:
            missing.append("vout_net")
        else:
            if vout_v is None:
                missing.append(f"rail_voltages['{vout_net}']")
            if i_out is None:
                missing.append(f"rail_currents_a['{vout_net}']")

        if missing:
            ldo_results.append(
                {
                    "designator": des,
                    "device_name": str(comp.get("device_name") or ""),
                    "vin_net": vin_net,
                    "vout_net": vout_net,
                    "status": "skipped_missing_input",
                    "missing_inputs": missing,
                }
            )
            continue

        assert vin_v is not None and vout_v is not None and i_out is not None
        v_drop = round(vin_v - vout_v, 4)
        power_w = round(v_drop * i_out, 4)
        issues: list[str] = []
        st = "pass"
        if v_drop < 0.0:
            st = "fail"
            issues.append(f"输出轨电压 {vout_v:g}V 高于输入轨 {vin_v:g}V，疑似轨压反接或配置错误")
        else:
            if power_w > _LDO_MAX_POWER_W:
                st = "warn"
                issues.append(f"估算功耗 {power_w:.3f} W > {_LDO_MAX_POWER_W:.1f} W，请核实封装热阻 θJA 与散热铜箔")
            if is_1117 and v_drop < _LDO_1117_MIN_DROP_V:
                st = "warn"
                issues.append(f"1117 系列压差 {v_drop:.2f} V < {_LDO_1117_MIN_DROP_V:.1f} V，存在跌落失稳风险")
            elif not is_1117 and v_drop < _LDO_GENERIC_MIN_DROP_V:
                st = "warn"
                issues.append(f"压差 {v_drop:.2f} V < {_LDO_GENERIC_MIN_DROP_V:.1f} V，请核对型号最大压差规格")

        evaluated_statuses.append(st)
        ldo_results.append(
            {
                "designator": des,
                "device_name": str(comp.get("device_name") or ""),
                "vin_net": vin_net,
                "vout_net": vout_net,
                "vin_v": vin_v,
                "vout_v": vout_v,
                "current_a": i_out,
                "v_drop_v": v_drop,
                "power_w": power_w,
                "status": st,
                "issues": issues,
            }
        )

    if not evaluated_statuses:
        return {
            "check_id": "EM-04",
            "title": "LDO 压差与估算功耗",
            "status": "skipped_missing_input",
            "summary": f"识别到 {len(ldo_results)} 个 LDO，但缺少明确的轨压或 order_config.rail_currents_a 输出电流，已诚实跳过",
            "details": {"ldos": ldo_results},
        }

    if "fail" in evaluated_statuses:
        overall = "fail"
    elif "warn" in evaluated_statuses:
        overall = "warn"
    else:
        overall = "pass"

    summary = f"已核算 {len(evaluated_statuses)}/{len(ldo_results)} 个 LDO 压差与功耗"
    if overall == "warn":
        summary += "，存在热耗散或低压差预警"
    elif overall == "fail":
        summary += "，检出输入/输出电压异常"
    return {
        "check_id": "EM-04",
        "title": "LDO 压差与估算功耗",
        "status": overall,
        "summary": summary,
        "details": {"ldos": ldo_results},
    }


def _check_em05_cap_derating(
    components: list[dict[str, Any]],
    cat_by_des: dict[str, dict[str, Any] | None],
    user_rails: dict[str, float],
) -> dict[str, Any]:
    evaluated: list[dict[str, Any]] = []
    skipped_missing_voltage = 0
    skipped_missing_rail = 0

    for comp in components:
        if not comp.get("fitted", True):
            continue
        des = str(comp.get("designator") or "?")
        ce = cat_by_des.get(des)
        if not _is_capacitor_comp(comp, ce):
            continue
        rated_v = ce.get("voltage_v") if ce else None
        if not _is_finite_real(rated_v) or float(rated_v) <= 0.0:
            skipped_missing_voltage += 1
            continue
        rated_v_f = float(rated_v)

        pin_voltages: list[tuple[str, float]] = []
        for pin in comp.get("pins") or []:
            net = str(pin.get("net") or "").strip()
            if not net:
                continue
            v = _extract_declared_rail_voltage(net, user_rails)
            if v is not None:
                pin_voltages.append((net, float(v)))

        if not pin_voltages:
            skipped_missing_rail += 1
            continue

        pos_rails = [(n, v) for n, v in pin_voltages if v > 0.0]
        if not pos_rails:
            skipped_missing_rail += 1
            continue

        if len(pin_voltages) >= 2:
            vals = [v for _, v in pin_voltages]
            rail_v = max(vals) - min(vals)
            rail_label = "/".join(n for n, _ in pin_voltages[:2])
            if rail_v <= 0.0:
                skipped_missing_rail += 1
                continue
        else:
            rail_label, rail_v = max(pos_rails, key=lambda kv: kv[1])

        ratio = round(rated_v_f / rail_v, 3)
        if ratio < _CAP_DERATE_FAIL:
            st = "fail"
        elif ratio < _CAP_DERATE_WARN:
            st = "warn"
        else:
            st = "pass"

        evaluated.append(
            {
                "designator": des,
                "lcsc": str(comp.get("lcsc") or ""),
                "rail": rail_label,
                "rail_v": round(rail_v, 3),
                "rated_v": rated_v_f,
                "derating_ratio": ratio,
                "status": st,
            }
        )

    if not evaluated:
        return {
            "check_id": "EM-05",
            "title": "已知轨压电容耐压降额比",
            "status": "skipped_missing_input",
            "summary": "无同时具备已知额定耐压与已知电压电源轨的电容，已跳过",
            "details": {
                "evaluated_count": 0,
                "skipped_missing_voltage_count": skipped_missing_voltage,
                "skipped_missing_rail_count": skipped_missing_rail,
                "items": [],
            },
        }

    # Sort worst ratio first for fast review.
    evaluated.sort(key=lambda x: (x["derating_ratio"], x["designator"]))
    min_ratio = evaluated[0]["derating_ratio"]
    fail_cnt = sum(1 for x in evaluated if x["status"] == "fail")
    warn_cnt = sum(1 for x in evaluated if x["status"] == "warn")
    overall = "fail" if fail_cnt > 0 else "warn" if warn_cnt > 0 else "pass"

    if overall == "pass":
        summary = f"已核查 {len(evaluated)} 颗已知轨压电容，最小耐压降额比 {min_ratio:.2f}x（均 ≥ 1.50x）"
    else:
        summary = (
            f"已核查 {len(evaluated)} 颗已知轨压电容，最小降额比 {min_ratio:.2f}x"
            f"（fail={fail_cnt} / warn={warn_cnt}）"
        )

    return {
        "check_id": "EM-05",
        "title": "已知轨压电容耐压降额比",
        "status": overall,
        "summary": summary,
        "details": {
            "evaluated_count": len(evaluated),
            "min_derating_ratio": min_ratio,
            "fail_count": fail_cnt,
            "warn_count": warn_cnt,
            "skipped_missing_voltage_count": skipped_missing_voltage,
            "skipped_missing_rail_count": skipped_missing_rail,
            "items": evaluated,
        },
    }


def evaluate_electrical_margins(
    inspection: dict[str, Any],
    order_config: dict[str, Any] | None = None,
    catalog: Any = None,
) -> dict[str, Any]:
    """Run Top 5 deterministic read-only electrical margin checks without guessing missing inputs."""
    order = validate_order_config(order_config)
    user_rails = {str(k): float(v) for k, v in (order.get("rail_voltages") or {}).items()}
    user_currents = {str(k): float(v) for k, v in (order.get("rail_currents_a") or {}).items()}

    components: list[dict[str, Any]] = list(inspection.get("components") or [])
    netlist: dict[str, list[dict[str, str]]] = dict(inspection.get("netlist") or {})

    comp_by_des: dict[str, dict[str, Any]] = {}
    cat_by_des: dict[str, dict[str, Any] | None] = {}
    for comp in components:
        des = str(comp.get("designator") or "")
        if not des:
            continue
        comp_by_des[des] = comp
        cat_by_des[des] = _comp_lookup_catalog(comp, catalog)

    checks = [
        _check_em01_usbc_cc(components, netlist, comp_by_des, cat_by_des, user_rails),
        _check_em02_i2c_pullups(netlist, comp_by_des, cat_by_des, user_rails),
        _check_em03_mcu_strap(components, netlist, comp_by_des, cat_by_des, user_rails),
        _check_em04_ldo_thermal(components, cat_by_des, user_rails, user_currents),
        _check_em05_cap_derating(components, cat_by_des, user_rails),
    ]

    summary = {
        "total_checks": len(checks),
        "pass_count": sum(1 for c in checks if c["status"] == "pass"),
        "warn_count": sum(1 for c in checks if c["status"] == "warn"),
        "fail_count": sum(1 for c in checks if c["status"] == "fail"),
        "skipped_count": sum(1 for c in checks if c["status"] == "skipped_missing_input"),
    }

    return {
        "advisory_only": True,
        "note": "确定性只读电气裕量快算，缺任意关键输入严格标 skipped_missing_input 绝不猜测；不改变既有退出码契约",
        "summary": summary,
        "checks": checks,
    }


# ---------------------------------------------------------------------------
# 4. emit_lceda_advisory_script (100% read-only, injection-safe)
# ---------------------------------------------------------------------------


def emit_lceda_advisory_script(audit_result: dict[str, Any]) -> dict[str, Any]:
    """Generate a strictly read-only, shell-injection-safe advisory repair checklist from `audit_board`."""
    res = _validate_audit_report(audit_result, label="audit_result")
    insp = res.get("inspection") if isinstance(res.get("inspection"), dict) else {}
    raw_proj = str(insp.get("project_name") or "project")
    safe_proj = _sanitize_shell_advisory_value(raw_proj, max_len=64)
    actions = list(res.get("agent_actions") or [])

    lines: list[str] = [
        ADVISORY_HEADER,
        "# 安全声明：所有来自 .eprj3 的位号/网络/器件名均已剥离控制字符与 shell 元字符并单引号封装，严禁当作可执行命令。",
        f"# 工程：{safe_proj} | audit_exit_code={res['exit_code']} | readonly_sha256_verified={res.get('readonly_sha256_verified')}",
        "",
    ]

    if res.get("status") == "readonly_violation":
        lines.append("# [P0_BLOCKER] 检测到源工程只读 SHA-256 校验失败，已中止生成任何修复/换料建议。")
        return {
            "tool": "jlc-fabgate",
            "mode": "dry_run_advisory_only",
            "modifies_source_project": False,
            "audit_exit_code": int(res["exit_code"]),
            "readonly_sha256_verified": res.get("readonly_sha256_verified"),
            "project_name": safe_proj,
            "summary": {
                "total_actions": len(actions),
                "p0_blocker_count": sum(1 for a in actions if a["priority"] == "P0_BLOCKER"),
                "p1_cost_count": 0,
                "p2_dfm_warn_count": 0,
                "p3_manual_verify_count": 0,
                "basic_swap_groups": 0,
            },
            "swap_table": [],
            "geometry_tasks": [],
            "order_config_checks": [],
            "script_text": "\n".join(lines),
        }

    p0 = [a for a in actions if a["priority"] == "P0_BLOCKER"]
    p1 = [a for a in actions if a["priority"] == "P1_COST"]
    p2 = [a for a in actions if a["priority"] == "P2_DFM_WARN"]
    p3 = [a for a in actions if a["priority"] == "P3_MANUAL_VERIFY"]

    swap_table: list[dict[str, Any]] = []
    geometry_tasks: list[dict[str, Any]] = []
    order_config_checks: list[dict[str, Any]] = []

    for a in actions:
        ud = a.get("untrusted_data") if isinstance(a.get("untrusted_data"), dict) else {}
        atype = str(a.get("action_type") or "")
        scope = str(a.get("target_scope") or "")
        if atype == "replace_extended_part_whole_group":
            des_list = [_sanitize_shell_advisory_value(d, 32) for d in (ud.get("designators") or a.get("targets") or [])]
            lcsc_list = [_sanitize_shell_advisory_value(x, 24) for x in (ud.get("lcsc") or [])]
            rep_lcsc = _sanitize_shell_advisory_value(ud.get("replacement_lcsc") or "", 24)
            dev_names = [_sanitize_shell_advisory_value(dn, 48) for dn in (ud.get("device_names") or [])]
            swap_table.append(
                {
                    "action_id": _sanitize_shell_advisory_value(a["action_id"], 48),
                    "designators": des_list,
                    "from_lcsc": lcsc_list[0] if lcsc_list else "",
                    "to_basic_lcsc": rep_lcsc,
                    "device_names": dev_names,
                }
            )
        if a.get("pillar") == "pcb_dfm":
            geometry_tasks.append(
                {
                    "action_id": _sanitize_shell_advisory_value(a["action_id"], 48),
                    "priority": a["priority"],
                    "rule_code": _sanitize_shell_advisory_value(a.get("rule_code"), 48),
                    "targets": [_sanitize_shell_advisory_value(t, 48) for t in (a.get("targets") or [])],
                    "layer_id": ud.get("layer_id"),
                    "clearance_mm": ud.get("clearance_mm"),
                    "suggested_fix": _sanitize_advisory_prose(a.get("suggested_fix"), 220),
                }
            )
        if scope == "order_config":
            order_config_checks.append(
                {
                    "action_id": _sanitize_shell_advisory_value(a["action_id"], 48),
                    "rule_code": _sanitize_shell_advisory_value(a.get("rule_code"), 48),
                    "targets": [_sanitize_shell_advisory_value(t, 48) for t in (a.get("targets") or [])],
                    "suggested_fix": _sanitize_advisory_prose(a.get("suggested_fix"), 220),
                }
            )

    def _emit_section(title: str, group: list[dict[str, Any]]) -> None:
        lines.append(f"## {title}（{len(group)} 项）")
        if not group:
            lines.append("# （无）")
            lines.append("")
            return
        for idx, act in enumerate(group, start=1):
            aid = _sanitize_shell_advisory_value(act["action_id"], 48)
            rcode = _sanitize_shell_advisory_value(act.get("rule_code"), 48)
            targets_q = ", ".join(_quote_advisory_token(t, 48) for t in (act.get("targets") or []))
            summary = _sanitize_advisory_prose(act.get("summary"), 220)
            fix = _sanitize_advisory_prose(act.get("suggested_fix"), 220)
            lines.append(f"# [{idx}] {aid} ({rcode}) 目标: {targets_q or 'none'}")
            lines.append(f"#     问题: {summary}")
            lines.append(f"#     建议: {fix}")
            ud = act.get("untrusted_data") if isinstance(act.get("untrusted_data"), dict) else {}
            if act.get("action_type") == "replace_extended_part_whole_group":
                des_q = " ".join(_quote_advisory_token(d, 32) for d in (ud.get("designators") or []))
                from_lcsc = _quote_advisory_token((ud.get("lcsc") or [""])[0], 24)
                to_lcsc = _quote_advisory_token(ud.get("replacement_lcsc") or "", 24)
                lines.append(f"#     整组替换映射（人工在 EDA 中确认执行）: from={from_lcsc} to={to_lcsc} refs=[{des_q}]")
        lines.append("")

    _emit_section("P0_BLOCKER 必须修复阻断项", p0)
    _emit_section("P1_COST 成本优化与工艺门禁项", p1)
    _emit_section("P2_DFM_WARN DFM 警示复核项", p2)

    if swap_table:
        lines.append("## 基础库整组替换映射表")
        for row in swap_table:
            refs_q = ", ".join(_quote_advisory_token(r, 32) for r in row["designators"])
            lines.append(
                f"# {row['action_id']}: {_quote_advisory_token(row['from_lcsc'], 24)} → "
                f"{_quote_advisory_token(row['to_basic_lcsc'], 24)} | refs: {refs_q}"
            )
        lines.append("")

    if order_config_checks:
        lines.append(f"## 需人工复核的 order_config / 输入项（{len(order_config_checks)} 项）")
        for oc in order_config_checks:
            tq = ", ".join(_quote_advisory_token(t, 48) for t in oc["targets"])
            lines.append(f"# {oc['action_id']} ({oc['rule_code']}) 字段: {tq} — {oc['suggested_fix']}")
        lines.append("")

    lines.append("## 复检建议命令（仅读取，绝不修改源工程）")
    lines.append(f"# jlc-fabgate audit {_quote_advisory_token(safe_proj, 64)} --format json")
    lines.append("# jlc-fabgate diff before_audit.json after_audit.json --format md")
    if p3:
        lines.append(f"# （另有 {len(p3)} 项 P3_MANUAL_VERIFY 护栏/人工确认项，详见 audit JSON agent_actions）")

    return {
        "tool": "jlc-fabgate",
        "mode": "dry_run_advisory_only",
        "modifies_source_project": False,
        "audit_exit_code": int(res["exit_code"]),
        "readonly_sha256_verified": res.get("readonly_sha256_verified"),
        "project_name": safe_proj,
        "summary": {
            "total_actions": len(actions),
            "p0_blocker_count": len(p0),
            "p1_cost_count": len(p1),
            "p2_dfm_warn_count": len(p2),
            "p3_manual_verify_count": len(p3),
            "basic_swap_groups": len(swap_table),
        },
        "swap_table": swap_table,
        "geometry_tasks": geometry_tasks,
        "order_config_checks": order_config_checks,
        "script_text": "\n".join(lines),
    }
