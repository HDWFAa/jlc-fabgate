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
from .jlc_dfm_report import (
    CANONICAL_ITEM_NAMES,
    _EPS as _JLC_EPS,
    _EXPECTED_ITEM_COUNTS as _JLC_DFM_EXPECTED_ITEM_COUNTS,
    _ITEM_RESULT_MAP as _JLC_ITEM_RESULT_MAP,
    _REQUIRED_METADATA_KEYS as _JLC_REQUIRED_METADATA_KEYS,
    _RESULT_META_MAP as _JLC_RESULT_META_MAP,
    _SMT_STANDARD_MAP as _JLC_SMT_STANDARD_MAP,
    _THICKNESS_TOL_MM as _JLC_THICKNESS_TOL_MM,
    classify_dimensions_cross_check,
    compute_jlc_dfm_reports_sha256,
    is_valid_jlc_item_name,
    normalize_jlc_item_name,
    parse_jlc_dimensions_mm,
    parse_jlc_layers,
    parse_jlc_mounting_sides,
    parse_jlc_thickness_mm,
)
from .policy import GateDecision, decide_audit, decide_fab_gates
from .validation import (
    DATA_TRUST_NOTICE,
    ensure_markdown_escaped,
    normalize_rail_map,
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
_PRIORITY_SEVERITY: dict[str, int] = {
    "P0_BLOCKER": 3,
    "P1_COST": 2,
    "P2_DFM_WARN": 1,
    "P3_MANUAL_VERIFY": 0,
}
ALLOWED_EXIT_CODES: frozenset[int] = frozenset({0, 2, 3})
_EXIT_CODE_ALLOWED_STATUSES: dict[int, frozenset[str]] = {
    0: frozenset({"ok"}),
    2: frozenset({"needs_attention", "needs_board_selection"}),
    3: frozenset({"error", "readonly_violation"}),
}
_FATAL_AUDIT_STATUSES: frozenset[str] = frozenset({"error", "readonly_violation"})
_NORMAL_SINGLE_BOARD_STATUSES: frozenset[str] = frozenset({"ok", "needs_attention"})
ALLOWED_COMPARISON_MODES: frozenset[str] = frozenset({"revision", "cross_project"})
SUPPORTED_REPORT_SCHEMA_MAJORS: frozenset[str] = frozenset({"1"})
BOARD_IDENTITY_FIELDS: tuple[str, ...] = (
    "project_uuid",
    "project_name",
    "board_uuid",
    "selected_board_id",
    "board_name",
    "pcb_title",
    "pcb_file",
)
_WEAK_BOARD_KEY_FIELDS: tuple[str, ...] = (
    "board_uuid",
    "board_name",
    "pcb_title",
    "pcb_file",
)
EVALUATION_CONTEXT_FIELDS: tuple[str, ...] = (
    "rules_version",
    "rules_sha256",
    "catalog_snapshot_sha256",
    "order_config_sha256",
    "override_sha256",
)
_OPTIONAL_EVALUATION_CONTEXT_FIELDS: tuple[str, ...] = ("jlc_dfm_reports_sha256",)
_JLC_DFM_BINDING_STATUSES: frozenset[str] = frozenset(
    {"not_provided", "unbound_reference_only", "verified_bound", "binding_mismatch"}
)
_JLC_DFM_REPORT_TYPES: frozenset[str] = frozenset({"pcb", "smt"})
_JLC_DFM_RESULT_STATUSES: frozenset[str] = frozenset({"pass", "fail"})
_JLC_DFM_ITEM_STATUSES: frozenset[str] = frozenset({"ok", "warning", "error"})
_JLC_DFM_DIM_STATUSES: frozenset[str] = frozenset(
    {"exact_or_close", "likely_outline_stroke_bbox_delta", "significant_mismatch", "missing_data"}
)
_JLC_DFM_MATCH_STATUSES: frozenset[str] = frozenset({"match", "mismatch", "missing_data"})
_JLC_DFM_MS_STATUSES: frozenset[str] = frozenset({"match", "mismatch", "missing_data", "skipped_local_none"})
_JLC_DFM_POS_INT_STR_RE = re.compile(r"^[1-9][0-9]*$")
_JLC_DFM_NON_NEG_INT_STR_RE = re.compile(r"^[0-9]+$")
_ALLOWED_MOUNTING_SIDES_SET: frozenset[str] = frozenset({"top", "bottom", "both", "none"})
_GUARDRAIL_ITEM_STATES: frozenset[str] = frozenset({"CANDIDATE", "NEEDS_REVIEW", "BLOCKED", "ALREADY_BASIC"})
_BOM_COST_STATUSES: frozenset[str] = frozenset({"ok", "unknown"})
_BOM_NON_NEG_INT_FIELDS: tuple[str, ...] = (
    "eco_subtotal_fen",
    "eco_after_safe_swap_fen",
    "std_subtotal_fen",
    "std_start_for_sides_fen",
    "total_safe_saving_fen",
    "conditional_saving_fen",
    "eco_after_conditional_swap_fen",
    "eliminable_extended_parts",
    "conditional_eliminable_parts",
)
_DFM_STATUSES: frozenset[str] = frozenset({"PASS", "WARN", "FAIL"})
_DFM_FINDING_SEVERITIES: frozenset[str] = frozenset({"fail", "warn", "info"})
_FAB_GATE_STATUSES: frozenset[str] = frozenset({"eligible", "needs_review", "ineligible"})
_FAB_FINDING_SEVERITIES: frozenset[str] = frozenset({"error", "warning", "info"})
_REASON_BUCKET_SEVERITIES: tuple[tuple[str, str], ...] = (
    ("blocking_reasons", "blocker"),
    ("review_reasons", "review"),
    ("advisory_reasons", "advisory"),
)
_REVISION_ATTRIBUTION_LABELS: dict[str, str] = {
    "context_only_change": "源工程只读 SHA-256 未变更，属于纯评估上下文/证据变化",
    "core_context_changed": "核心 5 项评估上下文已变更，无法单独归因",
    "evidence_revoked_or_downgraded": "官方报告绑定证据被撤销、降级或遗漏原有报告类型",
    "context_changed_without_project_sha": "缺失有效源工程只读 SHA-256，无法确认内容变更",
    "unverified_context_same_project": "评估上下文无法核验且源工程只读 SHA-256 未变更",
}
_SCHEMA_VERSION_RE = re.compile(r"^(\d+)(?:\.\d+)*$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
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
_RES_OHM_SUFFIX_RE = re.compile(r"(?:Ω|OHMS|OHM)$", re.IGNORECASE)
_RES_VALUE_PREFIX_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)(m[rR]|[mrRkKM])?$")
_RES_VALUE_RSTYLE_RE = re.compile(r"^([0-9]+)([mrRkKM])([0-9]+)$")
_RES_DES_RE = re.compile(r"^R\d+", re.IGNORECASE)
_CAP_DES_RE = re.compile(r"^C\d+", re.IGNORECASE)
_POWER_IC_CATEGORIES: frozenset[str] = frozenset({"ic_ldo", "ic_dcdc", "ic_power", "ic_driver"})
_POWER_IC_RE = re.compile(
    r"(?:ME62\d\d|XC62\d\d|RT91\d\d|HT75\d\d|AP21\d\d|SPX38\d\d|LP59\d\d|"
    r"(?:AMS|LM|LD|AZ|AS|AP|NCP|TLV)1117|TPS\d+|MP\d{4}|SY8\d{3}|XL\d{4}|"
    r"LM25\d\d|LM26\d\d|LM317|LDO|BUCK|BOOST|DC[\-_ ]?DC|REGULATOR|稳压|电源芯片|降压|升压)",
    re.IGNORECASE,
)
_MCU_SOC_RE = re.compile(
    r"(?:MCU|SOC|ESP32|ESP8266|STM32|STM8|RP2040|RP2350|NRF5\d|RA\d[A-Z]\d|"
    r"GD32|CH32|ATMEGA|ATTINY|PIC\d|MSP430|SAMD\d|LPC\d|CORTEX|RISC[\-_ ]?V|"
    r"微控制器|单片机|主控)",
    re.IGNORECASE,
)

_CC_NOMINAL_OHMS = 5100.0
_CC_TOL_FRAC = 0.05  # Internal tighter margin warning (±5%: 4845–5355 Ω); Type-C R2.0 spec tolerance is ±10%.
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
    if "report_schema_version" in report:
        rsv = report["report_schema_version"]
        if not isinstance(rsv, str) or not rsv.strip():
            raise ValueError(f"{label}.report_schema_version 必须是非空字符串，当前值：{rsv!r}")
    if "board_identity" in report:
        bi = report["board_identity"]
        if bi is not None and not isinstance(bi, dict):
            raise ValueError(f"{label}.board_identity 必须是对象或 null，当前类型：{type(bi).__name__}")
    if "evaluation_context" in report:
        ec = report["evaluation_context"]
        if ec is not None and not isinstance(ec, dict):
            raise ValueError(f"{label}.evaluation_context 必须是对象或 null，当前类型：{type(ec).__name__}")
    if "exit_code" not in report or not _is_strict_int(report["exit_code"]) or report["exit_code"] not in ALLOWED_EXIT_CODES:
        raise ValueError(f"{label}.exit_code 必须是严格整数（0/2/3），禁止 bool 或非法码：{report.get('exit_code')!r}")
    if "status" not in report or not isinstance(report["status"], str) or not report["status"].strip():
        raise ValueError(f"{label}.status 必须是非空字符串")
    exit_code_val = int(report["exit_code"])
    status_val = report["status"].strip()
    allowed_statuses = _EXIT_CODE_ALLOWED_STATUSES[exit_code_val]
    if status_val not in allowed_statuses:
        raise ValueError(
            f"{label}.status ({status_val!r}) 与 exit_code ({exit_code_val}) 不一致；允许值：{sorted(allowed_statuses)}"
        )
    actions = report.get("agent_actions")
    if not isinstance(actions, list):
        raise ValueError(f"{label}.agent_actions 必须是列表")
    seen_action_ids: set[str] = set()
    for idx, act in enumerate(actions):
        if not isinstance(act, dict):
            raise ValueError(f"{label}.agent_actions[{idx}] 必须是对象")
        aid = act.get("action_id")
        prio = act.get("priority")
        if not isinstance(aid, str) or not aid.strip():
            raise ValueError(f"{label}.agent_actions[{idx}].action_id 必须是非空字符串")
        aid_s = aid.strip()
        if aid_s in seen_action_ids:
            raise ValueError(f"{label}.agent_actions 存在重复 action_id：{aid_s!r}")
        seen_action_ids.add(aid_s)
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
            for int_k in (
                "pass_count",
                "warn_count",
                "fail_count",
                "routed_net_count",
                "total_net_count",
                "cross_net_short_count",
                "cross_net_clearance_fail_count",
                "cross_net_clearance_warn_count",
                "raw_warn_pair_count",
                "grouped_warn_count",
                "raw_fail_pair_count",
            ):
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


def _clean_opt_str(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def _parse_report_schema_version(report: dict[str, Any]) -> tuple[str, str | None, bool]:
    """Return `(version_label, major_str_or_none, supported)` for report schema compatibility checks."""
    if "report_schema_version" not in report:
        return "legacy", "1", True
    raw = str(report["report_schema_version"]).strip()
    m = _SCHEMA_VERSION_RE.match(raw)
    if not m:
        return raw, None, False
    major = m.group(1)
    return raw, major, (major in SUPPORTED_REPORT_SCHEMA_MAJORS)


def _schema_version_tuple(report: dict[str, Any]) -> tuple[int, int] | None:
    """Parse declared `report_schema_version` into `(major, minor)` integer tuple, or `None` if absent/invalid."""
    if "report_schema_version" not in report:
        return None
    raw = str(report["report_schema_version"]).strip()
    if not _SCHEMA_VERSION_RE.match(raw):
        return None
    parts = [int(p) for p in raw.split(".")]
    return (parts[0], parts[1] if len(parts) > 1 else 0)


def _is_opt_nonneg_strict_int(val: Any) -> bool:
    return val is None or (_is_strict_int(val) and val >= 0)


def _reason_key_set(items: list[dict[str, Any]]) -> set[tuple[str, str, str]]:
    return {(it["code"].strip(), it["pillar"].strip(), it["severity"]) for it in items}


def _expected_reason_key_set(reasons: tuple[Any, ...]) -> set[tuple[str, str, str]]:
    return {(r.code.strip(), r.pillar.strip(), r.severity) for r in reasons}


def _validate_gate_decision_dict(
    gd: Any,
    *,
    expected: GateDecision | None = None,
    require_all_buckets: bool = False,
) -> bool:
    """Validate serialized ``GateDecision`` shape and optional parity with ``policy.py`` output."""
    if not isinstance(gd, dict):
        return False
    gd_exit = gd.get("exit_code")
    gd_status = gd.get("status")
    if not _is_strict_int(gd_exit) or gd_exit not in ALLOWED_EXIT_CODES:
        return False
    if not isinstance(gd_status, str) or not gd_status.strip():
        return False
    gd_status_s = gd_status.strip()
    if gd_status_s not in _EXIT_CODE_ALLOWED_STATUSES[gd_exit]:
        return False

    must_have_buckets = require_all_buckets or (expected is not None)
    for rk, expected_sev in _REASON_BUCKET_SEVERITIES:
        if must_have_buckets:
            if rk not in gd or not isinstance(gd[rk], list):
                return False
            rval = gd[rk]
        else:
            rval = gd.get(rk)
            if rval is None:
                continue
            if not isinstance(rval, list):
                return False
        for item in rval:
            if not isinstance(item, dict):
                return False
            code = item.get("code")
            pillar = item.get("pillar")
            sev = item.get("severity")
            msg = item.get("message")
            if not isinstance(code, str) or not code.strip():
                return False
            if not isinstance(pillar, str) or not pillar.strip():
                return False
            if not isinstance(sev, str) or sev != expected_sev:
                return False
            if not isinstance(msg, str):
                return False

    if gd_exit == 0 or gd_status_s == "ok":
        for rk in ("blocking_reasons", "review_reasons"):
            rval = gd.get(rk)
            if rval is not None and len(rval) > 0:
                return False

    if expected is not None:
        if gd_exit != expected.exit_code or gd_status_s != expected.status:
            return False
        if _reason_key_set(gd["blocking_reasons"]) != _expected_reason_key_set(expected.blocking_reasons):
            return False
        if _reason_key_set(gd["review_reasons"]) != _expected_reason_key_set(expected.review_reasons):
            return False
        if _reason_key_set(gd["advisory_reasons"]) != _expected_reason_key_set(expected.advisory_reasons):
            return False

    return True


def _validate_jlc_dfm_reports_section(
    report: dict[str, Any],
    *,
    is_v12_plus: bool,
) -> bool:
    """Strictly verify `jlc_dfm_reports` details, summaries, cross-checks, and context SHA-256."""
    jlc = report.get("jlc_dfm_reports")
    eval_ctx = report.get("evaluation_context")

    if jlc is None:
        if isinstance(eval_ctx, dict) and eval_ctx.get("jlc_dfm_reports_sha256") is not None:
            return False
        return True

    if not isinstance(jlc, dict):
        return False

    provided = jlc.get("provided")
    if type(provided) is not bool:
        return False

    binding_status = jlc.get("binding_status")
    if not isinstance(binding_status, str) or binding_status not in _JLC_DFM_BINDING_STATUSES:
        return False

    sec_status = jlc.get("status")
    affects_exit = jlc.get("affects_exit_code")
    can_override = jlc.get("can_override_local")
    if type(affects_exit) is not bool or type(can_override) is not bool or can_override is not False:
        return False

    if provided is False:
        if binding_status != "not_provided" or sec_status != "not_provided" or affects_exit is not False:
            return False
        for lk in ("reports", "cross_checks", "binding_mismatches"):
            if lk in jlc:
                lv = jlc[lk]
                if not isinstance(lv, list) or len(lv) != 0:
                    return False
        if "summary" in jlc:
            jsum = jlc["summary"]
            if not isinstance(jsum, dict):
                return False
            for ik in (
                "report_count",
                "total_error_count",
                "total_warning_count",
                "total_violation_count",
                "cross_check_mismatch_count",
            ):
                if ik not in jsum or not _is_strict_int(jsum[ik]) or jsum[ik] != 0:
                    return False
            for bk in ("pcb_included", "smt_included", "boundary_threshold_attention"):
                if bk not in jsum or type(jsum[bk]) is not bool or jsum[bk] is not False:
                    return False
        if isinstance(eval_ctx, dict) and "jlc_dfm_reports_sha256" in eval_ctx:
            if eval_ctx["jlc_dfm_reports_sha256"] is not None:
                return False
        return True

    # provided is True
    if binding_status == "not_provided":
        return False
    expected_affects = binding_status != "unbound_reference_only"
    if affects_exit is not expected_affects:
        return False

    reports = jlc.get("reports")
    if not isinstance(reports, list) or not (1 <= len(reports) <= 2):
        return False

    seen_types: set[str] = set()
    seen_shas: set[str] = set()
    rep_keys: set[tuple[str, str]] = set()
    rep_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    total_errors = 0
    total_warnings = 0
    total_violations = 0
    sha_entries: list[dict[str, str]] = []

    def _opt_float_close(a: Any, b: Any, tol: float = 1e-6) -> bool:
        if a is None and b is None:
            return True
        if _is_finite_real(a) and _is_finite_real(b):
            return abs(float(a) - float(b)) <= tol
        return False

    for rep in reports:
        if not isinstance(rep, dict):
            return False
        rtype = rep.get("report_type")
        if not isinstance(rtype, str) or rtype not in _JLC_DFM_REPORT_TYPES or rtype in seen_types:
            return False
        seen_types.add(rtype)

        fsha = rep.get("file_sha256")
        if not isinstance(fsha, str) or not _SHA256_HEX_RE.fullmatch(fsha):
            return False
        fsha_norm = fsha.lower()
        if fsha_norm in seen_shas:
            return False
        seen_shas.add(fsha_norm)
        rep_pair = (rtype, fsha_norm)
        rep_keys.add(rep_pair)
        rep_by_key[rep_pair] = rep
        sha_entries.append({"report_type": rtype, "file_sha256": fsha_norm})

        res_status = rep.get("result_status")
        if not isinstance(res_status, str) or res_status not in _JLC_DFM_RESULT_STATUSES:
            return False
        res_label = rep.get("result_label")
        if not isinstance(res_label, str) or _JLC_RESULT_META_MAP.get(res_label.strip()) != res_status:
            return False
        err_cnt = rep.get("error_count")
        warn_cnt = rep.get("warning_count")
        if not _is_strict_int(err_cnt) or err_cnt < 0 or not _is_strict_int(warn_cnt) or warn_cnt < 0:
            return False

        meta = rep.get("metadata")
        if not isinstance(meta, dict):
            return False
        req_meta_keys = _JLC_REQUIRED_METADATA_KEYS[rtype]
        for mk in req_meta_keys:
            mv = meta.get(mk)
            if not isinstance(mv, str) or not mv.strip():
                return False
        if _JLC_RESULT_META_MAP.get(meta["检查结果"].strip()) != res_status:
            return False
        meta_err_s = meta["错误数量"].strip()
        meta_warn_s = meta["警告数量"].strip()
        if not _JLC_DFM_NON_NEG_INT_STR_RE.fullmatch(meta_err_s) or int(meta_err_s) != err_cnt:
            return False
        if not _JLC_DFM_NON_NEG_INT_STR_RE.fullmatch(meta_warn_s) or int(meta_warn_s) != warn_cnt:
            return False

        if rtype == "pcb":
            meta_thick_mm = parse_jlc_thickness_mm(meta["板厚"].strip())
            rep_thick_mm = rep.get("thickness_mm")
            if meta_thick_mm is not None:
                if (
                    not _is_finite_real(rep_thick_mm)
                    or float(rep_thick_mm) <= 0.0
                    or abs(meta_thick_mm - float(rep_thick_mm)) > _JLC_THICKNESS_TOL_MM + _JLC_EPS
                ):
                    return False
            elif rep_thick_mm is not None:
                return False
            rep_mat = rep.get("board_material")
            if not isinstance(rep_mat, str) or rep_mat.strip().casefold() != meta["板材"].strip().casefold():
                return False
        elif rtype == "smt":
            meta_std = meta["使用标准"].strip()
            rep_std_lbl = rep.get("smt_standard_label")
            if not isinstance(rep_std_lbl, str) or rep_std_lbl.strip() != meta_std:
                return False
            mapped_std = _JLC_SMT_STANDARD_MAP.get(meta_std)
            if rep.get("smt_standard") != mapped_std:
                return False

        expected_item_count = _JLC_DFM_EXPECTED_ITEM_COUNTS[rtype]
        items = rep.get("items")
        if not isinstance(items, list) or len(items) != expected_item_count:
            return False
        actual_item_err = 0
        actual_item_warn = 0
        seen_item_indices: set[int] = set()
        for it in items:
            if not isinstance(it, dict):
                return False
            ist = it.get("status")
            if not isinstance(ist, str) or ist not in _JLC_DFM_ITEM_STATUSES:
                return False
            it_res_lbl = it.get("result_label")
            if not isinstance(it_res_lbl, str) or _JLC_ITEM_RESULT_MAP.get(it_res_lbl.strip()) != ist:
                return False
            if "index" not in it:
                return False
            raw_idx = it["index"]
            if _is_strict_int(raw_idx) and raw_idx > 0:
                idx_val = raw_idx
            elif isinstance(raw_idx, str) and _JLC_DFM_POS_INT_STR_RE.fullmatch(raw_idx.strip()):
                idx_val = int(raw_idx.strip())
            else:
                return False
            if idx_val in seen_item_indices or not (1 <= idx_val <= expected_item_count):
                return False
            seen_item_indices.add(idx_val)

            it_name = it.get("item")
            if not isinstance(it_name, str) or not is_valid_jlc_item_name(rtype, idx_val, it_name):
                return False
            it_actual = it.get("actual")
            if not isinstance(it_actual, str) or not it_actual.strip():
                return False
            it_actual_s = it_actual.strip()

            canon_name = normalize_jlc_item_name(CANONICAL_ITEM_NAMES[rtype][idx_val])
            if canon_name == "层数":
                parsed_layers = parse_jlc_layers(it_actual_s)
                if parsed_layers is None:
                    if rep.get("layers_count") is not None:
                        return False
                elif not _is_strict_int(rep.get("layers_count")) or rep.get("layers_count") != parsed_layers:
                    return False
            elif canon_name == "板厚":
                parsed_thick = parse_jlc_thickness_mm(it_actual_s)
                rep_thick = rep.get("thickness_mm")
                if parsed_thick is None:
                    if rep_thick is not None:
                        return False
                    if rtype == "pcb" and it_actual_s.casefold() != meta["板厚"].strip().casefold():
                        return False
                elif not _is_finite_real(rep_thick) or abs(parsed_thick - float(rep_thick)) > 1e-6:
                    return False
            elif canon_name == "纵横尺寸":
                parsed_w, parsed_h = parse_jlc_dimensions_mm(it_actual_s)
                rep_w, rep_h = rep.get("width_mm"), rep.get("height_mm")
                if parsed_w is None or parsed_h is None:
                    if rep_w is not None or rep_h is not None:
                        return False
                elif (
                    not _is_finite_real(rep_w)
                    or not _is_finite_real(rep_h)
                    or abs(parsed_w - float(rep_w)) > 1e-6
                    or abs(parsed_h - float(rep_h)) > 1e-6
                ):
                    return False
            elif canon_name == "焊接面" and rtype == "smt":
                if rep.get("mounting_sides") != parse_jlc_mounting_sides(it_actual_s):
                    return False
            elif canon_name == "板材类型" and rtype == "pcb":
                if it_actual_s.casefold() != meta["板材"].strip().casefold():
                    return False

            if ist == "error":
                actual_item_err += 1
            elif ist == "warning":
                actual_item_warn += 1

        if seen_item_indices != set(range(1, expected_item_count + 1)):
            return False

        if err_cnt != actual_item_err or warn_cnt != actual_item_warn:
            return False
        for opt_key, expected_val in (
            ("item_count", len(items)),
            ("item_error_count", actual_item_err),
            ("item_warning_count", actual_item_warn),
        ):
            if opt_key in rep and (not _is_strict_int(rep[opt_key]) or rep[opt_key] != expected_val):
                return False

        viols = rep.get("violations")
        if not isinstance(viols, list) or not all(isinstance(v, dict) for v in viols):
            return False
        if err_cnt == 0 and warn_cnt == 0:
            if res_status != "pass" or len(viols) != 0:
                return False
        else:
            if res_status != "fail":
                return False

        total_errors += err_cnt
        total_warnings += warn_cnt
        total_violations += len(viols)

    cross_checks = jlc.get("cross_checks")
    if not isinstance(cross_checks, list) or len(cross_checks) != len(reports):
        return False

    cc_keys: set[tuple[str, str]] = set()
    total_cc_mismatches = 0
    any_boundary_attention = False
    required_cc_mismatch_codes: set[str] = set()
    any_missing_required_cc = False

    for cc in cross_checks:
        if not isinstance(cc, dict):
            return False
        cc_rtype = cc.get("report_type")
        cc_sha = cc.get("file_sha256")
        if not isinstance(cc_rtype, str) or cc_rtype not in _JLC_DFM_REPORT_TYPES:
            return False
        if not isinstance(cc_sha, str) or not _SHA256_HEX_RE.fullmatch(cc_sha):
            return False
        cc_pair = (cc_rtype, cc_sha.lower())
        if cc_pair in cc_keys or cc_pair not in rep_by_key:
            return False
        cc_keys.add(cc_pair)
        rep_obj = rep_by_key[cc_pair]

        dim = cc.get("dimensions")
        ly = cc.get("layers")
        th = cc.get("thickness")
        if not isinstance(dim, dict) or not isinstance(ly, dict) or not isinstance(th, dict):
            return False
        dim_st = dim.get("status")
        dim_bta = dim.get("boundary_threshold_attention")
        ly_st = ly.get("status")
        th_st = th.get("status")
        if not isinstance(dim_st, str) or dim_st not in _JLC_DFM_DIM_STATUSES:
            return False
        if type(dim_bta) is not bool:
            return False
        if not isinstance(ly_st, str) or ly_st not in _JLC_DFM_MATCH_STATUSES:
            return False
        if not isinstance(th_st, str) or th_st not in _JLC_DFM_MATCH_STATUSES:
            return False

        # Cross-section physical value & status recomputation against matched report
        off_ly = ly.get("official_layers_count")
        fab_ly = ly.get("fabgate_declared_copper_count")
        if off_ly is not None and not _is_strict_int(off_ly):
            return False
        if fab_ly is not None and (not _is_strict_int(fab_ly) or fab_ly <= 0):
            return False
        if off_ly != rep_obj.get("layers_count"):
            return False
        exp_ly_st = (
            "missing_data"
            if (off_ly is None or fab_ly is None)
            else ("match" if off_ly == fab_ly else "mismatch")
        )
        if ly_st != exp_ly_st:
            return False

        off_th = th.get("official_thickness_mm")
        fab_th = th.get("fabgate_thickness_mm")
        if fab_th is not None and (not _is_finite_real(fab_th) or float(fab_th) <= 0.0):
            return False
        if not _opt_float_close(off_th, rep_obj.get("thickness_mm")):
            return False
        if off_th is None or fab_th is None:
            exp_th_st = "missing_data"
        elif abs(float(off_th) - float(fab_th)) <= _JLC_THICKNESS_TOL_MM + _JLC_EPS:
            exp_th_st = "match"
        else:
            exp_th_st = "mismatch"
        if th_st != exp_th_st:
            return False

        off_w = dim.get("official_width_mm")
        off_h = dim.get("official_height_mm")
        fab_w = dim.get("fabgate_width_mm")
        fab_h = dim.get("fabgate_height_mm")
        if (fab_w is not None and (not _is_finite_real(fab_w) or float(fab_w) <= 0.0)) or (
            fab_h is not None and (not _is_finite_real(fab_h) or float(fab_h) <= 0.0)
        ):
            return False
        if not _opt_float_close(off_w, rep_obj.get("width_mm")) or not _opt_float_close(
            off_h, rep_obj.get("height_mm")
        ):
            return False
        exp_dim_st, _dw, _dh, exp_bta, _hits = classify_dimensions_cross_check(
            float(fab_w) if fab_w is not None else None,
            float(fab_h) if fab_h is not None else None,
            float(off_w) if off_w is not None else None,
            float(off_h) if off_h is not None else None,
        )
        if dim_st != exp_dim_st or dim_bta is not exp_bta:
            return False

        expected_mc: set[str] = set()
        if dim_st == "significant_mismatch":
            expected_mc.add("dimension_significant_mismatch")
        if ly_st == "mismatch":
            expected_mc.add("layer_count_mismatch")
        if th_st == "mismatch":
            expected_mc.add("thickness_mismatch")
        if dim_st == "missing_data" or ly_st == "missing_data" or th_st == "missing_data":
            any_missing_required_cc = True

        if cc_rtype == "smt":
            ms = cc.get("mounting_sides")
            if not isinstance(ms, dict):
                return False
            ms_st = ms.get("status")
            if not isinstance(ms_st, str) or ms_st not in _JLC_DFM_MS_STATUSES:
                return False
            off_ms = ms.get("official_mounting_sides")
            fab_ms = ms.get("fabgate_mounting_sides")
            if fab_ms is not None and (not isinstance(fab_ms, str) or fab_ms not in _ALLOWED_MOUNTING_SIDES_SET):
                return False
            if off_ms != rep_obj.get("mounting_sides"):
                return False
            if off_ms is None or fab_ms is None:
                exp_ms_st = "missing_data"
            elif fab_ms == "none":
                exp_ms_st = "skipped_local_none"
            elif off_ms == fab_ms:
                exp_ms_st = "match"
            else:
                exp_ms_st = "mismatch"
            if ms_st != exp_ms_st:
                return False
            if ms_st == "mismatch":
                expected_mc.add("mounting_sides_mismatch")
            if ms_st == "missing_data":
                any_missing_required_cc = True

        raw_mc = cc.get("mismatch_codes")
        if not isinstance(raw_mc, list) or not all(isinstance(mc, str) for mc in raw_mc):
            return False
        if len(set(raw_mc)) != len(raw_mc) or set(raw_mc) != expected_mc:
            return False

        total_cc_mismatches += len(raw_mc)
        any_boundary_attention = any_boundary_attention or dim_bta
        for mc in expected_mc:
            required_cc_mismatch_codes.add(f"CROSS_CHECK_{mc.upper()}")

    if cc_keys != rep_keys:
        return False

    bm_list = jlc.get("binding_mismatches")
    if not isinstance(bm_list, list):
        return False
    bm_codes: set[str] = set()
    for bm in bm_list:
        if not isinstance(bm, dict):
            return False
        bcode = bm.get("code")
        bmsg = bm.get("message")
        if not isinstance(bcode, str) or not bcode.strip() or not isinstance(bmsg, str):
            return False
        bm_codes.add(bcode)

    if binding_status == "unbound_reference_only":
        if len(bm_list) != 0:
            return False
    elif binding_status == "verified_bound":
        if len(bm_list) != 0 or total_cc_mismatches != 0 or any_missing_required_cc:
            return False
    elif binding_status == "binding_mismatch":
        if len(bm_list) < 1 or not (required_cc_mismatch_codes <= bm_codes):
            return False

    jsum = jlc.get("summary")
    if not isinstance(jsum, dict):
        return False
    expected_int_sum = {
        "report_count": len(reports),
        "total_error_count": total_errors,
        "total_warning_count": total_warnings,
        "total_violation_count": total_violations,
        "cross_check_mismatch_count": total_cc_mismatches,
    }
    for ik, exp_v in expected_int_sum.items():
        if ik not in jsum or not _is_strict_int(jsum[ik]) or jsum[ik] != exp_v:
            return False
    expected_bool_sum = {
        "pcb_included": "pcb" in seen_types,
        "smt_included": "smt" in seen_types,
        "boundary_threshold_attention": any_boundary_attention,
    }
    for bk, exp_b in expected_bool_sum.items():
        if bk not in jsum or type(jsum[bk]) is not bool or jsum[bk] is not exp_b:
            return False

    if binding_status == "unbound_reference_only":
        expected_sec_status = "reference_only"
    elif binding_status == "binding_mismatch":
        expected_sec_status = "binding_mismatch"
    elif total_errors > 0:
        expected_sec_status = "error"
    elif total_warnings > 0:
        expected_sec_status = "warning"
    else:
        expected_sec_status = "pass"
    if sec_status != expected_sec_status:
        return False

    expected_jlc_sha = compute_jlc_dfm_reports_sha256(binding_status, sha_entries)
    if isinstance(eval_ctx, dict) or is_v12_plus:
        if not isinstance(eval_ctx, dict) or "jlc_dfm_reports_sha256" not in eval_ctx:
            return False
        ctx_jlc_sha = eval_ctx["jlc_dfm_reports_sha256"]
        if not isinstance(ctx_jlc_sha, str) or not _SHA256_HEX_RE.fullmatch(ctx_jlc_sha):
            return False
        if ctx_jlc_sha.lower() != expected_jlc_sha:
            return False

    return True


def _validate_guardrails_internals(guardrails: dict[str, Any], *, strict_required: bool) -> bool:
    if strict_required:
        gsum = guardrails.get("summary")
        items = guardrails.get("items")
        if not isinstance(gsum, dict) or not isinstance(items, list):
            return False
    else:
        if "items" not in guardrails or guardrails["items"] is None:
            return True
        items = guardrails["items"]
        if not isinstance(items, list):
            return False
        gsum = guardrails.get("summary")
        if gsum is not None and not isinstance(gsum, dict):
            return False

    needs_review_cnt = 0
    blocked_cnt = 0
    for it in items:
        if not isinstance(it, dict):
            return False
        st = it.get("state")
        if not isinstance(st, str) or st not in _GUARDRAIL_ITEM_STATES:
            return False
        if st == "NEEDS_REVIEW":
            needs_review_cnt += 1
        elif st == "BLOCKED":
            blocked_cnt += 1

    if isinstance(gsum, dict):
        if strict_required or "needs_review_count" in gsum:
            nrc = gsum.get("needs_review_count")
            if not _is_strict_int(nrc) or nrc < 0 or nrc != needs_review_cnt:
                return False
        if "blocked_count" in gsum:
            bc = gsum["blocked_count"]
            if not _is_strict_int(bc) or bc < 0 or bc != blocked_cnt:
                return False
        if "evaluated_rc_count" in gsum:
            erc = gsum["evaluated_rc_count"]
            if not _is_strict_int(erc) or erc < 0 or erc != len(items):
                return False
    return True


def _validate_bom_cost_internals(bom_cost: dict[str, Any]) -> bool:
    status = bom_cost.get("status")
    if not isinstance(status, str) or status not in _BOM_COST_STATUSES:
        return False
    unk_reasons = bom_cost.get("unknown_reasons")
    if not isinstance(unk_reasons, list) or not all(isinstance(r, str) and bool(r.strip()) for r in unk_reasons):
        return False
    if (status == "unknown") != (len(unk_reasons) > 0):
        return False

    parts = bom_cost.get("parts")
    if not isinstance(parts, list) or not all(isinstance(p, dict) for p in parts):
        return False

    bsum = bom_cost.get("summary")
    if not isinstance(bsum, dict):
        return False

    required_summary_keys = (
        "smd_unique_parts",
        "smd_basic_parts",
        "smd_extended_parts",
        "smd_unknown_parts",
        "full_reel_coupon_k",
        "eco_eligible",
        "eco_gate_status",
    )
    if any(k not in bsum for k in required_summary_keys):
        return False

    for cnt_key in ("smd_unique_parts", "smd_basic_parts", "smd_extended_parts", "smd_unknown_parts"):
        val = bsum[cnt_key]
        if not _is_strict_int(val) or val < 0:
            return False

    u_cnt = bsum["smd_unique_parts"]
    b_cnt = bsum["smd_basic_parts"]
    e_cnt = bsum["smd_extended_parts"]
    unk_cnt = bsum["smd_unknown_parts"]
    if len(parts) != u_cnt:
        return False
    if sum(1 for p in parts if p.get("library") == "basic") != b_cnt:
        return False
    if sum(1 for p in parts if p.get("library") == "extended") != e_cnt:
        return False
    if sum(1 for p in parts if p.get("library") == "unknown") != unk_cnt:
        return False
    if b_cnt + e_cnt + unk_cnt != u_cnt:
        return False

    coupon_k = bsum["full_reel_coupon_k"]
    if coupon_k is not None and (not _is_strict_int(coupon_k) or coupon_k < 0):
        return False

    eco_eligible = bsum["eco_eligible"]
    eco_gate_status = bsum["eco_gate_status"]
    if eco_eligible is not None and type(eco_eligible) is not bool:
        return False
    expected_eco_map = {"eligible": True, "ineligible": False, "needs_review": None}
    if not isinstance(eco_gate_status, str) or eco_gate_status not in expected_eco_map:
        return False
    if eco_eligible is not expected_eco_map[eco_gate_status]:
        return False

    if unk_cnt > 0 and status != "unknown":
        return False
    if eco_gate_status == "needs_review" and status != "unknown":
        return False
    if coupon_k is None and e_cnt > 0 and status != "unknown":
        return False
    if bsum.get("cross_tier_recommendation") == "not_applicable_until_panelized" and status != "unknown":
        return False

    for nn_key in _BOM_NON_NEG_INT_FIELDS:
        if nn_key in bsum and bsum[nn_key] is not None:
            val = bsum[nn_key]
            if not _is_strict_int(val) or val < 0:
                return False

    eco_sub = bsum.get("eco_subtotal_fen")
    safe_sav = bsum.get("total_safe_saving_fen")
    eco_after_safe = bsum.get("eco_after_safe_swap_fen")
    if _is_strict_int(eco_sub) and _is_strict_int(safe_sav) and _is_strict_int(eco_after_safe):
        if eco_after_safe != eco_sub - safe_sav:
            return False

    cond_sav = bsum.get("conditional_saving_fen")
    eco_after_cond = bsum.get("eco_after_conditional_swap_fen")
    if _is_strict_int(eco_after_safe) and _is_strict_int(cond_sav) and _is_strict_int(eco_after_cond):
        if eco_after_cond != eco_after_safe - cond_sav:
            return False

    return True


def _validate_pcb_dfm_internals(pcb_dfm: dict[str, Any]) -> bool:
    status = pcb_dfm.get("status")
    if not isinstance(status, str) or status not in _DFM_STATUSES:
        return False
    checks = pcb_dfm.get("checks")
    if not isinstance(checks, list) or len(checks) == 0:
        return False

    seen_rule_ids: set[str] = set()
    pass_cnt = 0
    warn_cnt = 0
    fail_cnt = 0
    for chk in checks:
        if not isinstance(chk, dict):
            return False
        rid = chk.get("rule_id")
        cst = chk.get("status")
        if not isinstance(rid, str) or not rid.strip() or rid in seen_rule_ids:
            return False
        if not isinstance(cst, str) or cst not in _DFM_STATUSES:
            return False
        findings = chk.get("findings")
        if not isinstance(findings, list):
            return False
        chk_fail = 0
        chk_warn = 0
        for f in findings:
            if not isinstance(f, dict):
                return False
            fsev = f.get("severity")
            if not isinstance(fsev, str) or fsev not in _DFM_FINDING_SEVERITIES:
                return False
            if fsev == "fail":
                chk_fail += 1
            elif fsev == "warn":
                chk_warn += 1
        expected_chk_status = "FAIL" if chk_fail > 0 else ("WARN" if chk_warn > 0 else "PASS")
        if cst != expected_chk_status:
            return False
        seen_rule_ids.add(rid)
        if cst == "PASS":
            pass_cnt += 1
        elif cst == "WARN":
            warn_cnt += 1
        else:
            fail_cnt += 1

    if not set(DFM_RULE_IDS).issubset(seen_rule_ids):
        return False

    dsum = pcb_dfm.get("summary")
    if not isinstance(dsum, dict):
        return False
    for key, expected_val in (("pass_count", pass_cnt), ("warn_count", warn_cnt), ("fail_count", fail_cnt)):
        val = dsum.get(key)
        if not _is_strict_int(val) or val < 0 or val != expected_val:
            return False

    expected_status = "FAIL" if fail_cnt > 0 else ("WARN" if warn_cnt > 0 else "PASS")
    if status != expected_status:
        return False

    ug = pcb_dfm.get("unverified_geometry")
    if not isinstance(ug, dict):
        return False
    uoc = ug.get("unverified_outline_count")
    if not _is_strict_int(uoc) or uoc < 0:
        return False
    return True


def _validate_fab_gates_internals(fab_gates: dict[str, Any]) -> bool:
    manuf = fab_gates.get("fab_manufacturability")
    if not isinstance(manuf, dict):
        return False
    manuf_st = manuf.get("manufacturable")
    if not isinstance(manuf_st, str) or manuf_st not in _FAB_GATE_STATUSES:
        return False

    for sec_key in ("free_pcb_coupon_2026", "economic_smt_2026"):
        sec = fab_gates.get(sec_key)
        if not isinstance(sec, dict):
            return False
        sec_st = sec.get("status")
        if not isinstance(sec_st, str) or sec_st not in _FAB_GATE_STATUSES:
            return False
        findings = sec.get("findings")
        if not isinstance(findings, list):
            return False
        actual_blk = 0
        actual_rev = 0
        for f in findings:
            if not isinstance(f, dict):
                return False
            fcode = f.get("code")
            fsev = f.get("severity")
            if not isinstance(fcode, str) or not fcode.strip():
                return False
            if not isinstance(fsev, str) or fsev not in _FAB_FINDING_SEVERITIES:
                return False
            if fsev == "error":
                actual_blk += 1
            elif fsev == "warning":
                actual_rev += 1
        bc = sec.get("blocker_count")
        rc = sec.get("review_count")
        if not _is_strict_int(bc) or bc < 0 or bc != actual_blk:
            return False
        if not _is_strict_int(rc) or rc < 0 or rc != actual_rev:
            return False
        expected_sec_st = "ineligible" if actual_blk > 0 else ("needs_review" if actual_rev > 0 else "eligible")
        if sec_st != expected_sec_st:
            return False
    return True


def _extract_valid_readonly_sha256(report: dict[str, Any]) -> str | None:
    raw = report.get("readonly_sha256")
    if isinstance(raw, str) and _SHA256_HEX_RE.fullmatch(raw):
        return raw.lower()
    return None


def _extract_jlc_evidence_signature(report: dict[str, Any]) -> tuple[str, set[str]]:
    raw = report.get("jlc_dfm_reports")
    if not isinstance(raw, dict) or raw.get("provided") is not True:
        return "not_provided", set()
    bs = str(raw.get("binding_status") or "not_provided")
    types: set[str] = set()
    for rep in raw.get("reports") or []:
        if isinstance(rep, dict):
            rt = rep.get("report_type")
            if isinstance(rt, str) and rt in _JLC_DFM_REPORT_TYPES:
                types.add(rt)
    return bs, types


def _validate_agent_actions_consistency(report: dict[str, Any]) -> bool:
    """Verify bidirectional consistency between `agent_actions`, pillar evidence, and `gate_decision` (v1.2+)."""
    actions = report.get("agent_actions")
    gd = report.get("gate_decision")
    pcb_dfm = report.get("pcb_dfm")
    fab_gates = report.get("fab_gates")
    guardrails = report.get("guardrails")
    jlc = report.get("jlc_dfm_reports")
    if not (
        isinstance(actions, list)
        and isinstance(gd, dict)
        and isinstance(gd.get("blocking_reasons"), list)
        and isinstance(pcb_dfm, dict)
        and isinstance(fab_gates, dict)
        and isinstance(guardrails, dict)
    ):
        return False

    all_p0 = [a for a in actions if a.get("priority") == "P0_BLOCKER"]

    # pcb_dfm: 1 P0_BLOCKER per fail finding across all checks
    expected_dfm_p0 = sum(
        1
        for chk in pcb_dfm["checks"]
        for f in chk["findings"]
        if f["severity"] == "fail"
    )
    p0_dfm = [a for a in all_p0 if a.get("pillar") == "pcb_dfm"]
    if len(p0_dfm) != expected_dfm_p0:
        return False

    # fab_gates: 1 P0_BLOCKER iff fab_manufacturability.manufacturable == "ineligible"
    manuf_ineligible = fab_gates["fab_manufacturability"]["manufacturable"] == "ineligible"
    p0_fab = [a for a in all_p0 if a.get("pillar") == "fab_gates"]
    if manuf_ineligible:
        if len(p0_fab) != 1 or p0_fab[0].get("rule_code") != "FAB_MANUFACTURABILITY_INELIGIBLE":
            return False
    elif len(p0_fab) != 0:
        return False

    # jlc_dfm_reports: binding_mismatch or verified_bound official error reports
    p0_jlc = [a for a in all_p0 if a.get("pillar") == "jlc_dfm_reports"]
    if isinstance(jlc, dict) and jlc.get("provided") is True:
        bs = jlc.get("binding_status")
        if bs == "binding_mismatch":
            expected_jlc_p0 = max(1, len(jlc.get("binding_mismatches") or []))
            if len(p0_jlc) != expected_jlc_p0 or any(
                a.get("rule_code") != "JLC_DFM_BINDING_MISMATCH" for a in p0_jlc
            ):
                return False
        elif bs == "verified_bound":
            expected_jlc_p0 = sum(
                1 for r in (jlc.get("reports") or []) if _is_strict_int(r.get("error_count")) and r["error_count"] > 0
            )
            if len(p0_jlc) != expected_jlc_p0 or any(
                a.get("rule_code") != "JLC_DFM_OFFICIAL_ERROR" for a in p0_jlc
            ):
                return False
        elif len(p0_jlc) != 0:
            return False
    elif len(p0_jlc) != 0:
        return False

    # Reject unknown-source P0_BLOCKER actions
    if len(all_p0) != len(p0_dfm) + len(p0_fab) + len(p0_jlc):
        return False

    if bool(gd["blocking_reasons"]) != (len(all_p0) > 0):
        return False

    # guardrails review & hard-lock action parity
    gr_items = guardrails.get("items") or []
    expected_gr_review = sum(1 for it in gr_items if it.get("state") == "NEEDS_REVIEW")
    expected_gr_blocked = sum(1 for it in gr_items if it.get("state") == "BLOCKED")
    gr_review_actions = [
        a for a in actions if a.get("pillar") == "guardrails" and a.get("rule_code") == "GUARDRAIL_NEEDS_REVIEW"
    ]
    gr_blocked_actions = [
        a for a in actions if a.get("pillar") == "guardrails" and a.get("rule_code") == "GUARDRAIL_BLOCKED"
    ]
    if len(gr_review_actions) != expected_gr_review or len(gr_blocked_actions) != expected_gr_blocked:
        return False

    return True


def _has_conflicting_same_input_results(before: dict[str, Any], after: dict[str, Any]) -> bool:
    """Return True if two same-version/same-board/same-input reports disagree on deterministic outcomes."""
    if int(before["exit_code"]) != int(after["exit_code"]):
        return True
    if str(before["status"]).strip() != str(after["status"]).strip():
        return True

    b_gd = before["gate_decision"]
    a_gd = after["gate_decision"]
    for rk, _sev in _REASON_BUCKET_SEVERITIES:
        if _reason_key_set(b_gd[rk]) != _reason_key_set(a_gd[rk]):
            return True

    b_ds = before["pcb_dfm"]["summary"]
    a_ds = after["pcb_dfm"]["summary"]
    if b_ds.get("fail_count") != a_ds.get("fail_count") or b_ds.get("warn_count") != a_ds.get("warn_count"):
        return True
    if _extract_dfm_checks_map(before) != _extract_dfm_checks_map(after):
        return True

    b_acts = {str(a["action_id"]).strip(): a for a in before["agent_actions"]}
    a_acts = {str(a["action_id"]).strip(): a for a in after["agent_actions"]}
    b_p0 = sum(1 for a in b_acts.values() if a["priority"] == "P0_BLOCKER")
    a_p0 = sum(1 for a in a_acts.values() if a["priority"] == "P0_BLOCKER")
    if b_p0 != a_p0:
        return True
    if set(b_acts) != set(a_acts):
        return True
    for aid, b_act in b_acts.items():
        a_act = a_acts[aid]
        if str(b_act.get("priority") or "") != str(a_act.get("priority") or ""):
            return True
        if str(b_act.get("rule_code") or "") != str(a_act.get("rule_code") or ""):
            return True

    b_bs = before["bom_cost"]["summary"]
    a_bs = after["bom_cost"]["summary"]
    for fk in ("eco_subtotal_fen", "eco_after_safe_swap_fen", "total_safe_saving_fen"):
        bv, av = b_bs.get(fk), a_bs.get(fk)
        if type(bv) is not type(av) or bv != av:
            return True

    return False


def _evaluate_revision_attribution(
    *,
    before: dict[str, Any],
    after: dict[str, Any],
    context_consistent: bool | None,
    context_changes: list[dict[str, Any]],
) -> tuple[bool | None, bool, str]:
    """Determine whether a same-board revision diff can be attributed to real project edits."""
    b_ro = _extract_valid_readonly_sha256(before)
    a_ro = _extract_valid_readonly_sha256(after)
    project_content_unchanged: bool | None = (b_ro == a_ro) if (b_ro is not None and a_ro is not None) else None

    if context_consistent is True:
        return project_content_unchanged, True, "same_context"

    if context_consistent is None:
        if project_content_unchanged is True:
            return project_content_unchanged, False, "unverified_context_same_project"
        return project_content_unchanged, True, "legacy_or_unverified_context"

    if project_content_unchanged is True:
        return project_content_unchanged, False, "context_only_change"

    if project_content_unchanged is None:
        return project_content_unchanged, False, "context_changed_without_project_sha"

    changed_fields = [c["field"] for c in context_changes]
    core_changed = [f for f in changed_fields if f in EVALUATION_CONTEXT_FIELDS]
    if core_changed:
        return project_content_unchanged, False, "core_context_changed"

    _b_bs, b_types = _extract_jlc_evidence_signature(before)
    a_bs, a_types = _extract_jlc_evidence_signature(after)
    if a_bs == "verified_bound" and b_types <= a_types:
        return project_content_unchanged, True, "reexported_bound_evidence"
    return project_content_unchanged, False, "evidence_revoked_or_downgraded"


def _has_corrupt_policy_inputs(
    *,
    insp: dict[str, Any] | None,
    fab_gates: Any,
    pcb_dfm: Any,
    guardrails: Any,
    bom_cost: Any,
    jlc_dfm_reports: Any = None,
) -> bool:
    """Safely verify pillar container types and non-negative strict-int counters read by ``policy.py``."""
    if insp is not None:
        if "canvas" in insp and insp["canvas"] is not None and not isinstance(insp["canvas"], dict):
            return True
        if "warnings" in insp and insp["warnings"] is not None and not isinstance(insp["warnings"], list):
            return True

    if fab_gates is not None:
        if not isinstance(fab_gates, dict):
            return True
        manuf = fab_gates.get("fab_manufacturability")
        if manuf is not None:
            if not isinstance(manuf, dict):
                return True
            notes = manuf.get("notes")
            if notes is not None and not isinstance(notes, list):
                return True
        for section_key in ("free_pcb_coupon_2026", "economic_smt_2026"):
            sec = fab_gates.get(section_key)
            if sec is not None:
                if not isinstance(sec, dict):
                    return True
                if not _is_opt_nonneg_strict_int(sec.get("review_count")):
                    return True
                findings = sec.get("findings")
                if findings is not None and not isinstance(findings, list):
                    return True

    if isinstance(pcb_dfm, dict):
        checks = pcb_dfm.get("checks")
        if checks is not None and not isinstance(checks, list):
            return True
        ug = pcb_dfm.get("unverified_geometry")
        if ug is not None:
            if not isinstance(ug, dict):
                return True
            if not _is_opt_nonneg_strict_int(ug.get("unverified_outline_count")):
                return True

    if guardrails is not None:
        if not isinstance(guardrails, dict):
            return True
        gsum = guardrails.get("summary")
        if gsum is not None:
            if not isinstance(gsum, dict):
                return True
            if not _is_opt_nonneg_strict_int(gsum.get("needs_review_count")):
                return True

    if isinstance(bom_cost, dict):
        unk_reasons = bom_cost.get("unknown_reasons")
        if unk_reasons is not None and not isinstance(unk_reasons, list):
            return True

    if jlc_dfm_reports is not None:
        if not isinstance(jlc_dfm_reports, dict):
            return True
        provided = jlc_dfm_reports.get("provided")
        if not isinstance(provided, bool):
            return True
        binding_status = jlc_dfm_reports.get("binding_status")
        if not isinstance(binding_status, str) or binding_status not in _JLC_DFM_BINDING_STATUSES:
            return True
        if provided is False and binding_status != "not_provided":
            return True
        if provided is True and binding_status == "not_provided":
            return True
        jlc_reports = jlc_dfm_reports.get("reports")
        if provided is True:
            if not isinstance(jlc_reports, list):
                return True
        elif "reports" in jlc_dfm_reports and jlc_reports is not None and not isinstance(jlc_reports, list):
            return True
        jlc_mismatches = jlc_dfm_reports.get("binding_mismatches")
        if "binding_mismatches" in jlc_dfm_reports and jlc_mismatches is not None and not isinstance(jlc_mismatches, list):
            return True
        jsum = jlc_dfm_reports.get("summary")
        if provided is True:
            if not isinstance(jsum, dict):
                return True
            for ck in ("total_error_count", "total_warning_count", "total_violation_count"):
                if ck not in jsum or not _is_strict_int(jsum[ck]) or jsum[ck] < 0:
                    return True
            for ok in ("report_count", "cross_check_mismatch_count"):
                if ok in jsum and (not _is_strict_int(jsum[ok]) or jsum[ok] < 0):
                    return True
        elif jsum is not None:
            if not isinstance(jsum, dict):
                return True
            for ck in ("total_error_count", "total_warning_count", "total_violation_count", "report_count", "cross_check_mismatch_count"):
                if ck in jsum and (not _is_strict_int(jsum[ck]) or jsum[ck] < 0):
                    return True

    return False


def _check_report_integrity(
    report: dict[str, Any],
    *,
    is_v12_plus: bool,
    exit_code: int,
    status: str,
) -> list[str]:
    """Validate identity-source completeness and internal decision/evidence consistency (P1-02, P1-03, P1-E, P1-F)."""
    reasons: list[str] = []

    def _add(code: str) -> None:
        if code not in reasons:
            reasons.append(code)

    raw_bi = report.get("board_identity")
    has_insp_key = "inspection" in report
    insp = report.get("inspection")
    has_non_empty_bi = isinstance(raw_bi, dict) and bool(raw_bi)
    is_normal_single_board = status in _NORMAL_SINGLE_BOARD_STATUSES

    # P1-02 & P1-E: identity source completeness, non-empty verifiable board identity & cross-check
    if has_insp_key and insp is not None and not isinstance(insp, dict):
        _add("missing_or_invalid_inspection")

    if is_v12_plus or has_non_empty_bi:
        if is_normal_single_board:
            if not isinstance(raw_bi, dict):
                _add("missing_board_identity")
            if not isinstance(insp, dict):
                _add("missing_or_invalid_inspection")
            elif not isinstance(insp.get("selected_board"), dict):
                _add("missing_or_invalid_selected_board")
            else:
                insp_ident = _extract_identity_from_inspection(insp)
                if not _has_board_identity(insp_ident):
                    _add("missing_or_invalid_selected_board")
                    _add("insufficient_board_identity")
                elif not _has_verifiable_board_identity(insp_ident) or not _has_project_identity(insp_ident):
                    _add("insufficient_board_identity")
        elif is_v12_plus and not isinstance(insp, dict):
            _add("missing_or_invalid_inspection")

    if isinstance(raw_bi, dict) and isinstance(insp, dict):
        bi_ident = {k: _clean_opt_str(raw_bi.get(k)) for k in BOARD_IDENTITY_FIELDS}
        insp_ident = _extract_identity_from_inspection(insp)
        if bi_ident != insp_ident:
            _add("board_identity_inspection_conflict")
        elif insp.get("status") == "needs_board_selection" and _has_board_identity(bi_ident):
            _add("board_identity_inspection_conflict")

    # P1-03 & P1-F: internal gate_decision structure and unified policy.py pillar verification
    is_pass = exit_code == 0 or status == "ok"
    has_gd_key = "gate_decision" in report
    gd = report.get("gate_decision")

    if is_v12_plus and not isinstance(gd, dict):
        _add("missing_or_invalid_gate_decision")
    elif has_gd_key and gd is not None:
        if (
            not _validate_gate_decision_dict(gd, require_all_buckets=is_v12_plus)
            or gd["exit_code"] != exit_code
            or gd["status"].strip() != status
        ):
            _add("report_internal_inconsistency")

    if report.get("readonly_sha256_verified") is False and (status != "readonly_violation" or exit_code != 3):
        _add("report_internal_inconsistency")

    fab_gates = report.get("fab_gates")
    pcb_dfm = report.get("pcb_dfm")
    guardrails = report.get("guardrails")
    bom_cost = report.get("bom_cost")
    jlc_dfm_reports = report.get("jlc_dfm_reports")

    if is_normal_single_board:
        if is_v12_plus:
            if not all(isinstance(p, dict) for p in (fab_gates, pcb_dfm, guardrails, bom_cost)):
                _add("report_internal_inconsistency")
            if (
                report.get("readonly_sha256_verified") is True
                and "readonly_sha256_before" in report
                and "readonly_sha256" in report
            ):
                ro_b = report.get("readonly_sha256_before")
                ro_a = report.get("readonly_sha256")
                if (
                    not isinstance(ro_b, str)
                    or not isinstance(ro_a, str)
                    or not _SHA256_HEX_RE.fullmatch(ro_b)
                    or not _SHA256_HEX_RE.fullmatch(ro_a)
                    or ro_b.lower() != ro_a.lower()
                ):
                    _add("report_internal_inconsistency")

        if not _validate_jlc_dfm_reports_section(report, is_v12_plus=is_v12_plus):
            _add("report_internal_inconsistency")

        if isinstance(guardrails, dict) and not _validate_guardrails_internals(
            guardrails, strict_required=is_v12_plus
        ):
            _add("report_internal_inconsistency")

        if is_v12_plus:
            if isinstance(bom_cost, dict) and not _validate_bom_cost_internals(bom_cost):
                _add("report_internal_inconsistency")
            if isinstance(pcb_dfm, dict) and not _validate_pcb_dfm_internals(pcb_dfm):
                _add("report_internal_inconsistency")
            if isinstance(fab_gates, dict) and not _validate_fab_gates_internals(fab_gates):
                _add("report_internal_inconsistency")

        insp_dict = insp if isinstance(insp, dict) else None
        if _has_corrupt_policy_inputs(
            insp=insp_dict,
            fab_gates=fab_gates,
            pcb_dfm=pcb_dfm,
            guardrails=guardrails,
            bom_cost=bom_cost,
            jlc_dfm_reports=jlc_dfm_reports,
        ):
            _add("report_internal_inconsistency")
        elif "report_internal_inconsistency" not in reasons:
            expected_dec = decide_audit(
                insp_dict,
                fab_gates if isinstance(fab_gates, dict) else None,
                pcb_dfm if isinstance(pcb_dfm, dict) else None,
                guardrails if isinstance(guardrails, dict) else None,
                bom_cost if isinstance(bom_cost, dict) else None,
                jlc_dfm_reports=jlc_dfm_reports if isinstance(jlc_dfm_reports, dict) else None,
            )
            has_all_four_pillars = all(
                isinstance(p, dict) for p in (fab_gates, pcb_dfm, guardrails, bom_cost)
            )
            if expected_dec.exit_code != 0 and (
                exit_code != expected_dec.exit_code or status != expected_dec.status
            ):
                _add("report_internal_inconsistency")
            if is_v12_plus and has_all_four_pillars and (
                exit_code != expected_dec.exit_code or status != expected_dec.status
            ):
                _add("report_internal_inconsistency")
            if isinstance(gd, dict):
                expected_gd = (
                    expected_dec
                    if (expected_dec.exit_code != 0 or (is_v12_plus and has_all_four_pillars))
                    else None
                )
                if expected_gd is not None and not _validate_gate_decision_dict(
                    gd, expected=expected_gd, require_all_buckets=is_v12_plus
                ):
                    _add("report_internal_inconsistency")
            if isinstance(fab_gates, dict):
                expected_fg_dec = decide_fab_gates(insp_dict, fab_gates)
                fg_gd = fab_gates.get("gate_decision")
                if is_v12_plus and not isinstance(fg_gd, dict):
                    _add("report_internal_inconsistency")
                elif "gate_decision" in fab_gates and fg_gd is not None:
                    if not _validate_gate_decision_dict(
                        fg_gd, expected=expected_fg_dec, require_all_buckets=is_v12_plus
                    ):
                        _add("report_internal_inconsistency")
            if is_v12_plus and "report_internal_inconsistency" not in reasons:
                if not _validate_agent_actions_consistency(report):
                    _add("report_internal_inconsistency")

    if is_pass:
        if isinstance(pcb_dfm, dict):
            dfm_st = pcb_dfm.get("status")
            if isinstance(dfm_st, str) and dfm_st.strip() == "FAIL":
                _add("report_internal_inconsistency")
            ds = pcb_dfm.get("summary")
            if isinstance(ds, dict):
                fc = ds.get("fail_count")
                if _is_strict_int(fc) and fc > 0:
                    _add("report_internal_inconsistency")
            checks = pcb_dfm.get("checks")
            if isinstance(checks, list):
                for chk in checks:
                    if isinstance(chk, dict):
                        chk_st = chk.get("status")
                        if isinstance(chk_st, str) and chk_st.strip() == "FAIL":
                            _add("report_internal_inconsistency")
                            break

        if isinstance(fab_gates, dict):
            manuf = fab_gates.get("fab_manufacturability")
            if isinstance(manuf, dict) and manuf.get("manufacturable") in ("ineligible", "needs_review"):
                _add("report_internal_inconsistency")
            fg_gd = fab_gates.get("gate_decision")
            if isinstance(fg_gd, dict):
                fg_exit = fg_gd.get("exit_code")
                if not _is_strict_int(fg_exit) or fg_exit != 0:
                    _add("report_internal_inconsistency")

        for act in report.get("agent_actions") or []:
            if isinstance(act, dict):
                prio = act.get("priority")
                if isinstance(prio, str) and prio.strip() == "P0_BLOCKER":
                    _add("report_internal_inconsistency")
                    break

        if isinstance(insp, dict) and insp.get("status") in ("error", "needs_board_selection", "warning"):
            _add("report_internal_inconsistency")

    return reasons


def _extract_identity_from_inspection(insp: dict[str, Any]) -> dict[str, str | None]:
    """Extract the 7 board identity fields from `inspection` matching `audit._build_board_identity`."""
    sb = insp.get("selected_board") if isinstance(insp.get("selected_board"), dict) else None
    project_uuid = _clean_opt_str(insp.get("project_uuid"))
    project_name = _clean_opt_str(insp.get("project_name"))
    if sb is None:
        return {
            "project_uuid": project_uuid,
            "project_name": project_name,
            "board_uuid": None,
            "selected_board_id": None,
            "board_name": None,
            "pcb_title": None,
            "pcb_file": None,
        }
    board_title = _clean_opt_str(sb.get("board_title"))
    pcb_title = _clean_opt_str(sb.get("pcb_title"))
    return {
        "project_uuid": project_uuid,
        "project_name": project_name,
        "board_uuid": _clean_opt_str(sb.get("pcb_uuid")),
        "selected_board_id": _clean_opt_str(sb.get("board_id")),
        "board_name": board_title or pcb_title,
        "pcb_title": pcb_title,
        "pcb_file": _clean_opt_str(sb.get("pcb_file")),
    }


def _extract_board_identity(report: dict[str, Any]) -> tuple[dict[str, str | None], str, bool]:
    """Extract normalized board identity and detect top-level `board_identity` vs `inspection` conflicts."""
    raw_bi = report.get("board_identity")
    insp = report.get("inspection")
    if isinstance(raw_bi, dict):
        bi_ident = {k: _clean_opt_str(raw_bi.get(k)) for k in BOARD_IDENTITY_FIELDS}
        internal_conflict = False
        if isinstance(insp, dict):
            insp_ident = _extract_identity_from_inspection(insp)
            if bi_ident != insp_ident:
                internal_conflict = True
            elif insp.get("status") == "needs_board_selection" and _has_board_identity(bi_ident):
                internal_conflict = True
        return bi_ident, "board_identity", internal_conflict
    if isinstance(insp, dict):
        return _extract_identity_from_inspection(insp), "inspection_fallback", False
    return {k: None for k in BOARD_IDENTITY_FIELDS}, "missing", False


def _has_project_identity(ident: dict[str, str | None]) -> bool:
    return bool(ident["project_uuid"] or ident["project_name"])


def _has_board_identity(ident: dict[str, str | None]) -> bool:
    return any(ident[k] for k in ("board_uuid", "selected_board_id", "board_name", "pcb_title", "pcb_file"))


def _has_verifiable_board_identity(ident: dict[str, str | None]) -> bool:
    """Require at least one non-empty key beyond ``selected_board_id`` (avoids shared ``b1`` collisions)."""
    return any(ident[k] for k in _WEAK_BOARD_KEY_FIELDS)


def _compare_board_identities(
    before_ident: dict[str, str | None],
    after_ident: dict[str, str | None],
) -> tuple[bool, str, list[str], list[str], bool]:
    """Compare two normalized board identities.

    Returns `(match, confidence, reasons, notes, explicit_conflict)`.
    Never compares filesystem paths (`project_root`).
    """
    reasons: list[str] = []
    notes: list[str] = []
    explicit_conflict = False

    def _add_reason(code: str, *, conflict: bool = False) -> None:
        if code not in reasons:
            reasons.append(code)
        nonlocal explicit_conflict
        if conflict:
            explicit_conflict = True

    b_pu, a_pu = before_ident["project_uuid"], after_ident["project_uuid"]
    b_pn, a_pn = before_ident["project_name"], after_ident["project_name"]
    b_bu, a_bu = before_ident["board_uuid"], after_ident["board_uuid"]
    b_bid, a_bid = before_ident["selected_board_id"], after_ident["selected_board_id"]
    has_strong_uuid = bool(b_pu and a_pu and b_pu == a_pu and b_bu and a_bu and b_bu == a_bu)

    # Detect explicit conflicts on fields present on both sides (used even when after enters fatal state).
    if b_pu and a_pu:
        if b_pu != a_pu:
            _add_reason("project_uuid_mismatch", conflict=True)
    else:
        if b_pn and a_pn:
            if b_pn != a_pn:
                _add_reason("project_name_mismatch", conflict=True)
        else:
            _add_reason("project_name_mismatch", conflict=False)

    if b_bu and a_bu and b_bu != a_bu:
        _add_reason("board_uuid_mismatch", conflict=True)

    if b_bid and a_bid and b_bid != a_bid:
        _add_reason("selected_board_id_mismatch", conflict=True)

    if not has_strong_uuid:
        for field_key, err_code in (
            ("board_name", "board_name_mismatch"),
            ("pcb_title", "pcb_title_mismatch"),
            ("pcb_file", "pcb_file_mismatch"),
        ):
            bv, av = before_ident[field_key], after_ident[field_key]
            if bv and av and bv != av:
                _add_reason(err_code, conflict=True)
        has_shared_weak_key = any(
            before_ident[k] and after_ident[k] and before_ident[k] == after_ident[k]
            for k in _WEAK_BOARD_KEY_FIELDS
        )
        has_one_sided_weak_key = any(
            bool(before_ident[k]) != bool(after_ident[k])
            for k in _WEAK_BOARD_KEY_FIELDS
        )
        if not has_shared_weak_key or has_one_sided_weak_key:
            _add_reason("insufficient_board_identity", conflict=False)

    sufficient = (
        _has_project_identity(before_ident)
        and _has_project_identity(after_ident)
        and _has_board_identity(before_ident)
        and _has_board_identity(after_ident)
    )
    if not sufficient:
        _add_reason("insufficient_board_identity", conflict=False)

    if reasons:
        return False, "none", reasons, [], explicit_conflict

    if has_strong_uuid:
        if b_pn and a_pn and b_pn != a_pn:
            notes.append(
                sanitize_untrusted_text(f"工程显示名变更（强 UUID 一致）：{b_pn} → {a_pn}", max_len=160)
            )
        for field_key, label in (
            ("board_name", "板卡显示名"),
            ("pcb_title", "PCB 标题"),
            ("pcb_file", "PCB 文件"),
        ):
            bv, av = before_ident[field_key], after_ident[field_key]
            if bv and av and bv != av:
                notes.append(
                    sanitize_untrusted_text(f"{label}变更（强 UUID 一致）：{bv} → {av}", max_len=160)
                )
        return True, "strong", [], notes, False

    if b_pu and a_pu and b_pu == a_pu and b_pn and a_pn and b_pn != a_pn:
        notes.append(
            sanitize_untrusted_text(
                f"工程显示名变更（仅 project_uuid 一致，当前为弱身份匹配）：{b_pn} → {a_pn}",
                max_len=160,
            )
        )
    return True, "weak", [], notes, False


def _fmt_ctx_value(value: Any) -> str:
    if value is None:
        return "null"
    s = sanitize_untrusted_text(value, max_len=80)
    if len(s) == 64 and all(ch in "0123456789abcdefABCDEF" for ch in s):
        return f"{s[:12]}…"
    return s


def _is_valid_context_field(field: str, value: Any) -> bool:
    if field == "rules_version":
        return isinstance(value, str) and bool(value.strip())
    if field in ("override_sha256", "jlc_dfm_reports_sha256"):
        return value is None or (isinstance(value, str) and bool(_SHA256_HEX_RE.fullmatch(value)))
    return isinstance(value, str) and bool(_SHA256_HEX_RE.fullmatch(value))


def _compare_evaluation_contexts(
    before: dict[str, Any],
    after: dict[str, Any],
) -> tuple[bool | None, list[dict[str, Any]], str, dict[str, dict[str, Any] | None]]:
    """Compare `evaluation_context` across the 5 deterministic fields without fabricating consistency."""
    raw_b = before.get("evaluation_context")
    raw_a = after.get("evaluation_context")
    b_ctx = dict(raw_b) if isinstance(raw_b, dict) else None
    a_ctx = dict(raw_a) if isinstance(raw_a, dict) else None
    comparison = {"before": b_ctx, "after": a_ctx}

    if b_ctx is None or a_ctx is None:
        missing_sides: list[str] = []
        if b_ctx is None:
            missing_sides.append("before_report")
        if a_ctx is None:
            missing_sides.append("after_report")
        notice = f"{'、'.join(missing_sides)} 缺失 evaluation_context，无法核验评估上下文一致性（不视为一致）"
        return None, [], notice, comparison

    changes: list[dict[str, Any]] = []
    missing_fields: list[str] = []
    invalid_fields: list[str] = []
    for field in EVALUATION_CONTEXT_FIELDS:
        b_has = field in b_ctx
        a_has = field in a_ctx
        if not b_has or not a_has:
            missing_fields.append(field)
        if b_has and not _is_valid_context_field(field, b_ctx[field]):
            if field not in invalid_fields:
                invalid_fields.append(field)
        if a_has and not _is_valid_context_field(field, a_ctx[field]):
            if field not in invalid_fields:
                invalid_fields.append(field)
        if b_has and a_has:
            bv = b_ctx[field]
            av = a_ctx[field]
            if type(bv) is not type(av) or bv != av:
                changes.append(
                    {
                        "field": field,
                        "before": bv,
                        "after": av,
                        "message": sanitize_untrusted_text(
                            f"评估上下文 {field} 已变更（{_fmt_ctx_value(bv)} → {_fmt_ctx_value(av)}）",
                            max_len=240,
                        ),
                    }
                )

    for field in _OPTIONAL_EVALUATION_CONTEXT_FIELDS:
        b_has = field in b_ctx
        a_has = field in a_ctx
        if not b_has and not a_has:
            continue
        b_valid = (not b_has) or _is_valid_context_field(field, b_ctx[field])
        a_valid = (not a_has) or _is_valid_context_field(field, a_ctx[field])
        if not b_valid or not a_valid:
            if field not in invalid_fields:
                invalid_fields.append(field)
            continue
        bv = b_ctx.get(field) if b_has else None
        av = a_ctx.get(field) if a_has else None
        norm_b = bv.lower() if isinstance(bv, str) else None
        norm_a = av.lower() if isinstance(av, str) else None
        if norm_b != norm_a:
            changes.append(
                {
                    "field": field,
                    "before": bv,
                    "after": av,
                    "message": sanitize_untrusted_text(
                        f"评估上下文 {field} 已变更（{_fmt_ctx_value(bv)} → {_fmt_ctx_value(av)}）",
                        max_len=240,
                    ),
                }
            )

    incomplete_parts: list[str] = []
    if missing_fields:
        incomplete_parts.append(f"缺失字段：{', '.join(missing_fields)}")
    if invalid_fields:
        incomplete_parts.append(f"无效字段：{', '.join(invalid_fields)}")
    incomplete_txt = "；".join(incomplete_parts)

    if changes:
        changed_names = ", ".join(c["field"] for c in changes)
        notice = f"评估上下文已变更（{changed_names}），差异可能来源于配置/规则/料库变化而非改板本身"
        if incomplete_txt:
            notice += f"；另存在无法核验项（{incomplete_txt}）"
        return False, changes, notice, comparison
    if missing_fields or invalid_fields:
        notice = f"evaluation_context 不完整或含无效字段，无法核验评估上下文一致性（{incomplete_txt}）"
        return None, [], notice, comparison
    return True, [], "", comparison


_INCOMPARABLE_REASON_LABELS: dict[str, str] = {
    "unsupported_report_schema_version": "报告 Schema 主版本不受支持或两侧不兼容",
    "missing_board_identity": "报告缺少有效的顶层 board_identity 对象",
    "missing_or_invalid_inspection": "报告缺少有效的 inspection 对象或字段类型损坏",
    "missing_or_invalid_selected_board": "正常单板报告的 inspection.selected_board 缺失、为空或类型损坏",
    "board_identity_inspection_conflict": "报告内 board_identity 与 inspection 关键身份字段冲突",
    "missing_or_invalid_gate_decision": "1.2+ 报告缺少有效的内部 gate_decision 对象",
    "report_internal_inconsistency": "报告顶层状态/退出码与内部决策、各支柱证据（policy.py 复核）或只读校验结果自相矛盾",
    "same_input_conflicting_reports": "同软件版本、同 Schema、同板卡、同源工程摘要与同评估上下文下出现互相矛盾的确定性审计结果",
    "unselected_board": "存在未选定目标板卡的多板报告（needs_board_selection）",
    "insufficient_board_identity": "工程或板卡身份标识不足，无法确认是否为同一块板",
    "project_uuid_mismatch": "工程 project_uuid 不一致",
    "project_name_mismatch": "工程 project_name 不一致或缺失",
    "board_uuid_mismatch": "板卡 board_uuid（pcb_uuid）不一致",
    "selected_board_id_mismatch": "板卡 selected_board_id 不一致",
    "board_name_mismatch": "板卡 board_name 不一致",
    "pcb_title_mismatch": "PCB 标题 pcb_title 不一致",
    "pcb_file_mismatch": "PCB 文件路径 pcb_file 不一致",
    "before_fatal_status": "基准报告处于异常或只读校验失败态",
    "after_fatal_status": "对照报告处于异常或只读校验失败态",
}


def _summarize_jlc_dfm_reports(report: dict[str, Any]) -> dict[str, Any]:
    raw = report.get("jlc_dfm_reports")
    if not isinstance(raw, dict):
        return {
            "provided": False,
            "binding_status": "not_provided",
            "status": "not_provided",
            "reports": [],
        }
    provided = bool(raw.get("provided"))
    binding_status = sanitize_untrusted_text(raw.get("binding_status") or "not_provided", max_len=32)
    status = sanitize_untrusted_text(
        raw.get("status") or ("not_provided" if not provided else "unknown"),
        max_len=32,
    )
    raw_reports = raw.get("reports")
    reports_out: list[dict[str, Any]] = []
    if isinstance(raw_reports, list):
        for item in raw_reports:
            if not isinstance(item, dict):
                continue
            err_cnt = item.get("error_count")
            warn_cnt = item.get("warning_count")
            reports_out.append(
                {
                    "report_type": sanitize_untrusted_text(item.get("report_type"), max_len=16),
                    "file_name": sanitize_untrusted_text(item.get("file_name"), max_len=160),
                    "file_sha256": sanitize_untrusted_text(item.get("file_sha256"), max_len=64),
                    "checked_at": (
                        sanitize_untrusted_text(item.get("checked_at"), max_len=64)
                        if item.get("checked_at") is not None
                        else None
                    ),
                    "smt_standard": (
                        sanitize_untrusted_text(item.get("smt_standard"), max_len=32)
                        if item.get("smt_standard") is not None
                        else None
                    ),
                    "smt_standard_label": (
                        sanitize_untrusted_text(item.get("smt_standard_label"), max_len=32)
                        if item.get("smt_standard_label") is not None
                        else None
                    ),
                    "error_count": err_cnt if _is_strict_int(err_cnt) and err_cnt >= 0 else None,
                    "warning_count": warn_cnt if _is_strict_int(warn_cnt) and warn_cnt >= 0 else None,
                    "result_status": (
                        sanitize_untrusted_text(item.get("result_status"), max_len=32)
                        if item.get("result_status") is not None
                        else None
                    ),
                }
            )
    reports_out.sort(key=lambda r: (r["report_type"], r["file_sha256"]))
    return {
        "provided": provided,
        "binding_status": binding_status,
        "status": status,
        "reports": reports_out,
    }


def _describe_incomparable_reasons(reasons: list[str]) -> str:
    return "；".join(_INCOMPARABLE_REASON_LABELS.get(r, sanitize_untrusted_text(r, max_len=64)) for r in reasons)


def _format_identity_pair_snippet(
    before_ident: dict[str, str | None],
    after_ident: dict[str, str | None],
) -> str:
    def _lbl(ident: dict[str, str | None]) -> str:
        proj = sanitize_untrusted_text(ident.get("project_name") or ident.get("project_uuid") or "未知工程", max_len=40)
        brd = sanitize_untrusted_text(
            ident.get("board_name")
            or ident.get("pcb_title")
            or ident.get("board_uuid")
            or ident.get("selected_board_id")
            or "未知板卡",
            max_len=40,
        )
        return f"{proj}/{brd}"

    return f"({_lbl(before_ident)} vs {_lbl(after_ident)})"


def diff_gate_reports(
    before_report: dict[str, Any],
    after_report: dict[str, Any],
    *,
    comparison_mode: str = "revision",
) -> dict[str, Any]:
    """Compare two `audit_board` JSON reports with identity/context gates and strict integer-fen deltas."""
    if not isinstance(comparison_mode, str) or comparison_mode not in ALLOWED_COMPARISON_MODES:
        raise ValueError(
            f"comparison_mode 必须是 {sorted(ALLOWED_COMPARISON_MODES)} 之一，当前值：{comparison_mode!r}"
        )
    mode = comparison_mode

    before = _validate_audit_report(before_report, label="before_report")
    after = _validate_audit_report(after_report, label="after_report")

    before_exit = int(before["exit_code"])
    after_exit = int(after["exit_code"])
    before_status = str(before["status"]).strip()
    after_status = str(after["status"]).strip()

    b_ver, b_major, b_ver_ok = _parse_report_schema_version(before)
    a_ver, a_major, a_ver_ok = _parse_report_schema_version(after)
    schema_incompatible = (not b_ver_ok) or (not a_ver_ok) or (b_major != a_major)
    b_ver_tuple = _schema_version_tuple(before)
    a_ver_tuple = _schema_version_tuple(after)
    b_is_v12_plus = b_ver_tuple is not None and b_ver_tuple >= (1, 2)
    a_is_v12_plus = a_ver_tuple is not None and a_ver_tuple >= (1, 2)

    before_fatal = before_exit == 3 or before_status in _FATAL_AUDIT_STATUSES
    after_fatal = after_exit == 3 or after_status in _FATAL_AUDIT_STATUSES
    after_entered_fatal = (after_exit == 3 and before_exit != 3) or (
        after_status in _FATAL_AUDIT_STATUSES and before_status not in _FATAL_AUDIT_STATUSES
    )
    any_unselected = before_status == "needs_board_selection" or after_status == "needs_board_selection"

    integrity_reasons: list[str] = []
    if not schema_incompatible:
        for rc in _check_report_integrity(
            before, is_v12_plus=b_is_v12_plus, exit_code=before_exit, status=before_status
        ):
            if rc not in integrity_reasons:
                integrity_reasons.append(rc)
        for rc in _check_report_integrity(
            after, is_v12_plus=a_is_v12_plus, exit_code=after_exit, status=after_status
        ):
            if rc not in integrity_reasons:
                integrity_reasons.append(rc)

    b_ident, b_ident_src, b_ident_conflict = _extract_board_identity(before)
    a_ident, a_ident_src, a_ident_conflict = _extract_board_identity(after)
    if (b_ident_conflict or a_ident_conflict) and "board_identity_inspection_conflict" not in integrity_reasons:
        integrity_reasons.append("board_identity_inspection_conflict")
    ident_match_raw, ident_conf_raw, ident_reasons, ident_notes, ident_explicit_conflict = (
        _compare_board_identities(b_ident, a_ident)
    )
    context_consistent, context_changes, context_notice, eval_ctx_cmp = _compare_evaluation_contexts(
        before, after
    )
    b_ro_pre = _extract_valid_readonly_sha256(before)
    a_ro_pre = _extract_valid_readonly_sha256(after)
    same_readonly_project = (b_ro_pre == a_ro_pre) if (b_ro_pre is not None and a_ro_pre is not None) else None
    b_sw_ver = _clean_opt_str(before.get("version"))
    a_sw_ver = _clean_opt_str(after.get("version"))
    same_input_conflict = (
        not schema_incompatible
        and not integrity_reasons
        and not any_unselected
        and not before_fatal
        and not after_fatal
        and b_is_v12_plus
        and a_is_v12_plus
        and before_status in _NORMAL_SINGLE_BOARD_STATUSES
        and after_status in _NORMAL_SINGLE_BOARD_STATUSES
        and ident_match_raw is True
        and b_sw_ver is not None
        and b_sw_ver == a_sw_ver
        and b_ver == a_ver
        and same_readonly_project is True
        and context_consistent is True
        and _has_conflicting_same_input_results(before, after)
    )

    before_actions_map: dict[str, dict[str, Any]] = {
        str(a["action_id"]).strip(): a for a in before["agent_actions"]
    }
    after_actions_map: dict[str, dict[str, Any]] = {
        str(a["action_id"]).strip(): a for a in after["agent_actions"]
    }
    before_ids = set(before_actions_map)
    after_ids = set(after_actions_map)

    # Decide gate outcome before computing any deltas.
    incomparable_reasons: list[str] = []
    identity_match = bool(ident_match_raw and not any_unselected)
    identity_confidence = ident_conf_raw if identity_match else "none"
    is_not_comparable = False
    is_cross_project = False
    is_fatal_e01_path = False

    if schema_incompatible:
        is_not_comparable = True
        comparable = False
        identity_match = False
        identity_confidence = "none"
        incomparable_reasons = ["unsupported_report_schema_version"]
    elif integrity_reasons:
        is_not_comparable = True
        comparable = False
        identity_match = False
        identity_confidence = "none"
        incomparable_reasons = list(integrity_reasons)
    elif same_input_conflict:
        is_not_comparable = True
        comparable = False
        identity_match = False
        identity_confidence = "none"
        incomparable_reasons = ["same_input_conflicting_reports"]
    elif mode == "cross_project":
        if before_fatal or after_fatal:
            is_not_comparable = True
            comparable = False
            if before_fatal:
                incomparable_reasons.append("before_fatal_status")
            if after_fatal:
                incomparable_reasons.append("after_fatal_status")
        elif any_unselected:
            is_not_comparable = True
            comparable = False
            identity_match = False
            identity_confidence = "none"
            incomparable_reasons = ["unselected_board"]
        elif (
            not _has_project_identity(b_ident)
            or not _has_verifiable_board_identity(b_ident)
            or not _has_project_identity(a_ident)
            or not _has_verifiable_board_identity(a_ident)
        ):
            is_not_comparable = True
            comparable = False
            identity_match = False
            identity_confidence = "none"
            incomparable_reasons = ["insufficient_board_identity"]
        else:
            is_cross_project = True
            comparable = True
    else:
        # revision mode (default)
        if any_unselected:
            is_not_comparable = True
            comparable = False
            identity_match = False
            identity_confidence = "none"
            incomparable_reasons = ["unselected_board"]
        elif after_entered_fatal:
            if ident_explicit_conflict:
                is_not_comparable = True
                comparable = False
                identity_match = False
                identity_confidence = "none"
                incomparable_reasons = list(ident_reasons)
            else:
                # Preserve E01 fatal regression semantics (never treat missing actions as resolved).
                is_fatal_e01_path = True
                comparable = False
                incomparable_reasons = ["after_fatal_status"]
        elif before_fatal and after_fatal:
            if ident_explicit_conflict:
                is_not_comparable = True
                comparable = False
                identity_match = False
                identity_confidence = "none"
                incomparable_reasons = list(ident_reasons)
            else:
                is_fatal_e01_path = True
                comparable = False
                incomparable_reasons = ["before_fatal_status", "after_fatal_status"]
        elif before_fatal and not after_fatal:
            if ident_explicit_conflict:
                is_not_comparable = True
                comparable = False
                identity_match = False
                identity_confidence = "none"
                incomparable_reasons = list(ident_reasons)
            else:
                is_fatal_e01_path = True
                comparable = False
                incomparable_reasons = ["before_fatal_status"]
        elif not ident_match_raw:
            is_not_comparable = True
            comparable = False
            identity_match = False
            identity_confidence = "none"
            incomparable_reasons = list(ident_reasons)
        else:
            comparable = True

    # Compute actions deltas respecting safe zeroing for not_comparable and disabled repair semantics for cross_project.
    if is_not_comparable or is_cross_project:
        resolved_ids: list[str] = []
        remaining_ids: list[str] = []
        new_ids: list[str] = []
    elif is_fatal_e01_path:
        # Never treat missing actions from an error / readonly_violation report as resolved!
        resolved_ids = []
        remaining_ids = sorted(before_ids & after_ids)
        new_ids = sorted(after_ids - before_ids)
    else:
        resolved_ids = sorted(before_ids - after_ids)
        remaining_ids = sorted(before_ids & after_ids)
        new_ids = sorted(after_ids - before_ids)

    by_priority: dict[str, dict[str, int | None]] = {}
    for prio in PRIORITIES:
        b_cnt = sum(1 for a in before_actions_map.values() if a["priority"] == prio)
        a_cnt = sum(1 for a in after_actions_map.values() if a["priority"] == prio)
        by_priority[prio] = {
            "before": b_cnt,
            "after": a_cnt,
            "delta": (a_cnt - b_cnt) if comparable else None,
        }

    new_p0_ids = [aid for aid in new_ids if after_actions_map[aid]["priority"] == "P0_BLOCKER"]

    escalated_actions: list[dict[str, Any]] = []
    escalated_to_p0_ids: list[str] = []
    rule_changed_actions: list[dict[str, Any]] = []
    for aid in remaining_ids:
        b_act = before_actions_map[aid]
        a_act = after_actions_map[aid]
        b_prio = str(b_act["priority"])
        a_prio = str(a_act["priority"])
        b_rule = str(b_act.get("rule_code") or "")
        a_rule = str(a_act.get("rule_code") or "")
        b_rank = _PRIORITY_SEVERITY.get(b_prio, -1)
        a_rank = _PRIORITY_SEVERITY.get(a_prio, -1)
        is_to_p0 = a_prio == "P0_BLOCKER" and b_prio != "P0_BLOCKER"
        is_prio_escalated = (a_rank > b_rank) or is_to_p0
        is_rule_changed = b_rule != a_rule
        if is_prio_escalated:
            entry = {
                "action_id": sanitize_untrusted_text(aid, max_len=64),
                "before_priority": sanitize_untrusted_text(b_prio, max_len=32),
                "after_priority": sanitize_untrusted_text(a_prio, max_len=32),
                "before_rule_code": sanitize_untrusted_text(b_rule, max_len=64),
                "after_rule_code": sanitize_untrusted_text(a_rule, max_len=64),
                "rule_code_changed": is_rule_changed,
                "escalated_to_p0": is_to_p0,
                "summary": sanitize_untrusted_text(a_act.get("summary"), max_len=180),
            }
            escalated_actions.append(entry)
            if is_to_p0:
                escalated_to_p0_ids.append(aid)
        if is_rule_changed:
            rule_changed_actions.append(
                {
                    "action_id": sanitize_untrusted_text(aid, max_len=64),
                    "before_priority": sanitize_untrusted_text(b_prio, max_len=32),
                    "after_priority": sanitize_untrusted_text(a_prio, max_len=32),
                    "before_rule_code": sanitize_untrusted_text(b_rule, max_len=64),
                    "after_rule_code": sanitize_untrusted_text(a_rule, max_len=64),
                }
            )

    # DFM delta (including DFM-05 pre-/post-aggregation fields)
    b_dfm = before.get("pcb_dfm") if isinstance(before.get("pcb_dfm"), dict) else None
    a_dfm = after.get("pcb_dfm") if isinstance(after.get("pcb_dfm"), dict) else None
    b_ds = (b_dfm.get("summary") or {}) if b_dfm else {}
    a_ds = (a_dfm.get("summary") or {}) if a_dfm else {}

    def _get_int(d: dict[str, Any], key: str) -> int | None:
        return d.get(key) if _is_strict_int(d.get(key)) else None

    def _maybe_int_delta(bv: int | None, av: int | None) -> int | None:
        return None if not comparable else _int_delta(bv, av)

    b_fail = _get_int(b_ds, "fail_count")
    a_fail = _get_int(a_ds, "fail_count")
    b_warn = _get_int(b_ds, "warn_count")
    a_warn = _get_int(a_ds, "warn_count")
    b_pass = _get_int(b_ds, "pass_count")
    a_pass = _get_int(a_ds, "pass_count")

    b_edge = float(b_ds["min_edge_clearance_mm"]) if _is_finite_real(b_ds.get("min_edge_clearance_mm")) else None
    a_edge = float(a_ds["min_edge_clearance_mm"]) if _is_finite_real(a_ds.get("min_edge_clearance_mm")) else None
    edge_delta = (
        round(a_edge - b_edge, 5)
        if (comparable and b_edge is not None and a_edge is not None)
        else None
    )

    b_xshort = _get_int(b_ds, "cross_net_short_count")
    a_xshort = _get_int(a_ds, "cross_net_short_count")
    b_xfail = _get_int(b_ds, "cross_net_clearance_fail_count")
    a_xfail = _get_int(a_ds, "cross_net_clearance_fail_count")
    b_xwarn = _get_int(b_ds, "cross_net_clearance_warn_count")
    a_xwarn = _get_int(a_ds, "cross_net_clearance_warn_count")
    b_xraw_warn = _get_int(b_ds, "raw_warn_pair_count")
    a_xraw_warn = _get_int(a_ds, "raw_warn_pair_count")
    b_xgrp_warn = _get_int(b_ds, "grouped_warn_count")
    a_xgrp_warn = _get_int(a_ds, "grouped_warn_count")
    b_xraw_fail = _get_int(b_ds, "raw_fail_pair_count")
    a_xraw_fail = _get_int(a_ds, "raw_fail_pair_count")
    b_xclr = float(b_ds["min_cross_net_clearance_mm"]) if _is_finite_real(b_ds.get("min_cross_net_clearance_mm")) else None
    a_xclr = float(a_ds["min_cross_net_clearance_mm"]) if _is_finite_real(a_ds.get("min_cross_net_clearance_mm")) else None
    xclr_delta = (
        round(a_xclr - b_xclr, 5)
        if (comparable and b_xclr is not None and a_xclr is not None)
        else None
    )

    b_routed = _get_int(b_ds, "routed_net_count")
    a_routed = _get_int(a_ds, "routed_net_count")
    b_total_net = _get_int(b_ds, "total_net_count")
    a_total_net = _get_int(a_ds, "total_net_count")

    b_checks = _extract_dfm_checks_map(before)
    a_checks = _extract_dfm_checks_map(after)
    all_rule_ids = sorted(set(b_checks) | set(a_checks))
    checks_delta = {
        rid: {
            "before": b_checks.get(rid),
            "after": a_checks.get(rid),
            "changed": None if not comparable else (b_checks.get(rid) != a_checks.get(rid)),
        }
        for rid in all_rule_ids
    }

    # Cost delta (100% strict integer fen; None if either side is None or not_comparable)
    b_bs = (before["bom_cost"].get("summary") or {}) if isinstance(before.get("bom_cost"), dict) else {}
    a_bs = (after["bom_cost"].get("summary") or {}) if isinstance(after.get("bom_cost"), dict) else {}

    b_eco = _get_int(b_bs, "eco_subtotal_fen")
    a_eco = _get_int(a_bs, "eco_subtotal_fen")
    b_eco_swap = _get_int(b_bs, "eco_after_safe_swap_fen")
    a_eco_swap = _get_int(a_bs, "eco_after_safe_swap_fen")
    b_saving = _get_int(b_bs, "total_safe_saving_fen")
    a_saving = _get_int(a_bs, "total_safe_saving_fen")

    cost_delta_fen: dict[str, int | None] = {
        "eco_subtotal_before_fen": b_eco,
        "eco_subtotal_after_fen": a_eco,
        "eco_subtotal_delta_fen": _maybe_int_delta(b_eco, a_eco),
        "eco_after_safe_swap_before_fen": b_eco_swap,
        "eco_after_safe_swap_after_fen": a_eco_swap,
        "eco_after_safe_swap_delta_fen": _maybe_int_delta(b_eco_swap, a_eco_swap),
        "total_safe_saving_before_fen": b_saving,
        "total_safe_saving_after_fen": a_saving,
        "total_safe_saving_delta_fen": _maybe_int_delta(b_saving, a_saving),
    }

    # Quality / physical metric regressions (kept strictly distinct from blocker state)
    quality_regressions: list[str] = []
    if comparable and not is_cross_project:
        if b_warn is not None and a_warn is not None and a_warn > b_warn:
            quality_regressions.append(f"DFM warn_count 由 {b_warn} 增至 {a_warn}")
        if b_edge is not None and a_edge is not None and a_edge < b_edge - 1e-6:
            quality_regressions.append(f"最小板边铜距由 {b_edge} mm 恶化至 {a_edge} mm（Δ {edge_delta:+.5f} mm）")
        if b_xclr is not None and a_xclr is not None and a_xclr < b_xclr - 1e-6:
            quality_regressions.append(f"最小跨网净铜距由 {b_xclr} mm 恶化至 {a_xclr} mm（Δ {xclr_delta:+.5f} mm）")
        if b_xwarn is not None and a_xwarn is not None and a_xwarn > b_xwarn:
            quality_regressions.append(f"DFM-05 异网紧距 warn_count 由 {b_xwarn} 增至 {a_xwarn}")
        if b_routed is not None and a_routed is not None and a_routed < b_routed:
            quality_regressions.append(f"已布通网络数由 {b_routed} 降至 {a_routed}")
        non_p0_esc = [e for e in escalated_actions if not e["escalated_to_p0"]]
        if non_p0_esc:
            quality_regressions.append(f"{len(non_p0_esc)} 项留存动作优先级升高")

    # Verdict & revision attribution logic
    project_content_unchanged, revision_attributable, revision_attribution_reason = _evaluate_revision_attribution(
        before=before,
        after=after,
        context_consistent=context_consistent,
        context_changes=context_changes,
    )
    p0_before = int(by_priority["P0_BLOCKER"]["before"] or 0)
    p0_after = int(by_priority["P0_BLOCKER"]["after"] or 0)
    dfm_fail_increased = comparable and not is_cross_project and b_fail is not None and a_fail is not None and a_fail > b_fail
    dfm_fail_decreased = comparable and not is_cross_project and b_fail is not None and a_fail is not None and a_fail < b_fail
    xshort_increased = comparable and not is_cross_project and b_xshort is not None and a_xshort is not None and a_xshort > b_xshort
    xfail_increased = comparable and not is_cross_project and b_xfail is not None and a_xfail is not None and a_xfail > b_xfail
    exit_regressed = after_exit > before_exit
    would_improve_to_pass = before_exit != 0 and after_exit == 0 and not new_p0_ids and not escalated_to_p0_ids
    would_improve_still_blocked = after_exit != 0 and (
        p0_after < p0_before
        or dfm_fail_decreased
        or (len(resolved_ids) > len(new_ids) and len(resolved_ids) > 0)
    )
    append_context_warning = True

    if is_not_comparable:
        verdict = "not_comparable"
        detail = _describe_incomparable_reasons(incomparable_reasons)
        pair_txt = _format_identity_pair_snippet(b_ident, a_ident)
        if schema_incompatible:
            safe_bv = sanitize_untrusted_text(b_ver, max_len=32)
            safe_av = sanitize_untrusted_text(a_ver, max_len=32)
            verdict_reason = f"报告不可比：{detail}（schema {safe_bv} vs {safe_av}）"
        else:
            verdict_reason = f"报告不可比：{detail} {pair_txt}"
            if (
                mode == "revision"
                and not integrity_reasons
                and not same_input_conflict
                and not any_unselected
                and not before_fatal
                and not after_fatal
                and "insufficient_board_identity" not in incomparable_reasons
            ):
                verdict_reason += "；若确需跨工程横向对照，请显式传入 comparison_mode='cross_project' / --mode cross_project"
    elif is_cross_project:
        verdict = "cross_project_comparison"
        pair_txt = _format_identity_pair_snippet(b_ident, a_ident)
        verdict_reason = (
            f"显式跨工程横向对照模式 {pair_txt}（identity_match={identity_match}）；"
            "已禁用修板进度语义，仅保留数量、DFM 指标与整数分成本横向差值"
        )
        if context_consistent is False:
            verdict_reason += f"；注意：{context_notice}"
        elif context_consistent is None and context_notice:
            verdict_reason += f"；说明：{context_notice}"
    elif (
        after_entered_fatal
        or exit_regressed
        or new_p0_ids
        or escalated_to_p0_ids
        or dfm_fail_increased
        or xshort_increased
        or xfail_increased
    ):
        verdict = "regressed"
        if comparable and not revision_attributable:
            resolved_ids = []
        reasons: list[str] = []
        if after_entered_fatal:
            reasons.append(f"修板后审计进入异常/只读失败态（exit_code {before_exit}→{after_exit}，status {before_status}→{after_status}），禁止将缺失动作视为已消除")
        elif exit_regressed:
            reasons.append(f"exit_code 由 {before_exit} 退化为 {after_exit}")
        if new_p0_ids:
            reasons.append(f"新增 {len(new_p0_ids)} 项 P0_BLOCKER")
        if escalated_to_p0_ids:
            reasons.append(f"{len(escalated_to_p0_ids)} 项既有动作升级为 P0_BLOCKER（{', '.join(escalated_to_p0_ids[:5])}）")
        if dfm_fail_increased:
            reasons.append(f"DFM fail_count 由 {b_fail} 增至 {a_fail}")
        if xshort_increased:
            reasons.append(f"DFM-05 跨网短路数由 {b_xshort} 增至 {a_xshort}")
        if xfail_increased:
            reasons.append(f"DFM-05 跨网净距 FAIL 数由 {b_xfail} 增至 {a_xfail}")
        if quality_regressions:
            reasons.append(f"另含质量/物理指标恶化：{'；'.join(quality_regressions)}")
        verdict_reason = "；".join(reasons)
    elif not comparable:
        verdict = "unchanged"
        if before_fatal and after_fatal:
            verdict_reason = f"两份报告均含审计异常或只读失败态（exit_code {before_exit}→{after_exit}，status {before_status}→{after_status}），不可比较阻断修复进度"
        else:
            verdict_reason = f"基准报告含审计异常或只读失败态（exit_code {before_exit}→{after_exit}，status {before_status}→{after_status}），基准结果不完整，不可比较阻断修复进度"
    elif not revision_attributable and context_consistent is False:
        verdict = "context_changed_not_attributed"
        resolved_ids = []
        append_context_warning = False
        changed_names = ", ".join(c["field"] for c in context_changes)
        attr_detail = _REVISION_ATTRIBUTION_LABELS.get(revision_attribution_reason, "评估上下文变化")
        verdict_reason = (
            f"评估上下文已变更（{changed_names}）：{attr_detail}，"
            f"不可归因为改板修复（exit_code {before_exit}→{after_exit}，"
            f"status {before_status}→{after_status}；resolved_count=0）"
        )
    elif not revision_attributable and (would_improve_to_pass or would_improve_still_blocked):
        verdict = "context_changed_not_attributed"
        resolved_ids = []
        append_context_warning = False
        verdict_reason = (
            f"评估上下文无法核验且源工程只读 SHA-256 未变更，"
            f"不可归因为改板修复（exit_code {before_exit}→{after_exit}，"
            f"status {before_status}→{after_status}；resolved_count=0）"
        )
    elif would_improve_to_pass:
        verdict = "improved_to_pass"
        verdict_reason = (
            f"exit_code 由 {before_exit} 修复为 0，无新增或升级 P0_BLOCKER"
            f"（消除 {len(resolved_ids)} 项动作，留存 {len(remaining_ids)} 项）"
        )
        if quality_regressions:
            verdict_reason += f"；但存在质量/物理指标恶化：{'；'.join(quality_regressions)}"
    elif would_improve_still_blocked:
        verdict = "improved_still_blocked"
        imp_parts: list[str] = []
        if p0_after < p0_before:
            imp_parts.append(f"P0_BLOCKER {p0_before}→{p0_after}")
        if dfm_fail_decreased:
            imp_parts.append(f"DFM fail_count {b_fail}→{a_fail}")
        if len(resolved_ids) > len(new_ids):
            imp_parts.append(f"消除 {len(resolved_ids)} 项（新增 {len(new_ids)} 项）")
        if quality_regressions:
            verdict_reason = (
                f"阻断指标改善但仍被阻断（exit_code={after_exit}）：{'，'.join(imp_parts)}"
                f"；但存在质量/物理指标恶化：{'；'.join(quality_regressions)}"
            )
        else:
            verdict_reason = f"阻断指标改善且未检出新增质量恶化，仍被阻断（exit_code={after_exit}）：" + "，".join(imp_parts)
    else:
        if not revision_attributable:
            resolved_ids = []
        verdict = "unchanged"
        if quality_regressions:
            verdict_reason = (
                f"阻断状态未变（exit_code {before_exit}→{after_exit}），但存在质量/物理指标恶化："
                + "；".join(quality_regressions)
            )
        elif resolved_ids or new_ids or rule_changed_actions or (b_warn is not None and a_warn is not None and b_warn != a_warn):
            verdict_reason = (
                f"无阻断级别净变化（exit_code {before_exit}→{after_exit}；"
                f"动作变动 +{len(new_ids)}/-{len(resolved_ids)}，规则变更 {len(rule_changed_actions)}，DFM warn {b_warn}→{a_warn}）"
            )
        else:
            verdict_reason = f"两份报告关键门禁指标一致（exit_code={after_exit}）"

    if comparable and not is_cross_project:
        if revision_attribution_reason == "reexported_bound_evidence":
            verdict_reason += "；已核验核心 5 项上下文一致且源工程变更后重导了覆盖原有类型的已绑定官方报告（jlc_dfm_reports_sha256 随新板更新）"
        elif append_context_warning and context_consistent is False:
            verdict_reason += f"；⚠ {context_notice}"
        elif append_context_warning and context_consistent is None and not revision_attributable and context_notice:
            verdict_reason += f"；⚠ {context_notice}"

    is_non_revision_attr = is_not_comparable or is_cross_project or is_fatal_e01_path

    return {
        "tool": "jlc-fabgate",
        "comparison_mode": mode,
        "comparable": comparable,
        "identity_match": identity_match,
        "identity_confidence": identity_confidence,
        "incomparable_reasons": incomparable_reasons,
        "board_identity_comparison": {
            "before": b_ident,
            "after": a_ident,
            "before_source": b_ident_src,
            "after_source": a_ident_src,
            "notes": ident_notes,
        },
        "context_consistent": context_consistent,
        "context_changes": context_changes,
        "context_notice": context_notice,
        "evaluation_context_comparison": eval_ctx_cmp,
        "project_content_unchanged": project_content_unchanged,
        "revision_attributable": None if is_non_revision_attr else revision_attributable,
        "revision_attribution_reason": None if is_non_revision_attr else revision_attribution_reason,
        "verdict": verdict,
        "verdict_reason": verdict_reason,
        "quality_regressions": quality_regressions,
        "exit_code_transition": {"before": before_exit, "after": after_exit},
        "status_transition": {"before": before_status, "after": after_status},
        "actions_delta": {
            "resolved": resolved_ids,
            "remaining": remaining_ids,
            "newly_introduced": new_ids,
            "escalated_actions": escalated_actions,
            "rule_changed_actions": rule_changed_actions,
            "resolved_count": len(resolved_ids),
            "remaining_count": len(remaining_ids),
            "newly_introduced_count": len(new_ids),
            "escalated_count": len(escalated_actions),
            "escalated_to_p0_count": len(escalated_to_p0_ids),
            "by_priority": by_priority,
            "resolved_details": [_compact_action(before_actions_map[aid]) for aid in resolved_ids],
            "newly_introduced_details": [_compact_action(after_actions_map[aid]) for aid in new_ids],
        },
        "dfm_delta": {
            "status_transition": {
                "before": b_dfm.get("status") if b_dfm else None,
                "after": a_dfm.get("status") if a_dfm else None,
            },
            "fail_count": {"before": b_fail, "after": a_fail, "delta": _maybe_int_delta(b_fail, a_fail)},
            "warn_count": {"before": b_warn, "after": a_warn, "delta": _maybe_int_delta(b_warn, a_warn)},
            "pass_count": {"before": b_pass, "after": a_pass, "delta": _maybe_int_delta(b_pass, a_pass)},
            "checks": checks_delta,
            "min_edge_clearance_mm": {
                "before": b_edge,
                "after": a_edge,
                "delta_mm": edge_delta,
            },
            "cross_net_short_count": {"before": b_xshort, "after": a_xshort, "delta": _maybe_int_delta(b_xshort, a_xshort)},
            "cross_net_clearance_fail_count": {"before": b_xfail, "after": a_xfail, "delta": _maybe_int_delta(b_xfail, a_xfail)},
            "cross_net_clearance_warn_count": {"before": b_xwarn, "after": a_xwarn, "delta": _maybe_int_delta(b_xwarn, a_xwarn)},
            "cross_net_raw_warn_pair_count": {"before": b_xraw_warn, "after": a_xraw_warn, "delta": _maybe_int_delta(b_xraw_warn, a_xraw_warn)},
            "cross_net_grouped_warn_count": {"before": b_xgrp_warn, "after": a_xgrp_warn, "delta": _maybe_int_delta(b_xgrp_warn, a_xgrp_warn)},
            "cross_net_raw_fail_pair_count": {"before": b_xraw_fail, "after": a_xraw_fail, "delta": _maybe_int_delta(b_xraw_fail, a_xraw_fail)},
            "min_cross_net_clearance_mm": {
                "before": b_xclr,
                "after": a_xclr,
                "delta_mm": xclr_delta,
            },
            "routed_net_count": {
                "before": b_routed,
                "after": a_routed,
                "delta": _maybe_int_delta(b_routed, a_routed),
            },
            "total_net_count": {
                "before": b_total_net,
                "after": a_total_net,
                "delta": _maybe_int_delta(b_total_net, a_total_net),
            },
        },
        "cost_delta_fen": cost_delta_fen,
        "jlc_dfm_reports_comparison": {
            "before": (b_jlc_dfm := _summarize_jlc_dfm_reports(before)),
            "after": (a_jlc_dfm := _summarize_jlc_dfm_reports(after)),
            "binding_changed": b_jlc_dfm["binding_status"] != a_jlc_dfm["binding_status"],
            "reports_changed": b_jlc_dfm["reports"] != a_jlc_dfm["reports"],
        },
        "data_trust_notice": DATA_TRUST_NOTICE,
    }


def _fmt_signed_fen(val: int | None) -> str:
    if val is None:
        return "未知（None）"
    if val > 0:
        return f"+{money(val)}"
    return money(val)


def _md_table_code(value: Any, max_len: int = 64) -> str:
    if value is None:
        return "—"
    cleaned = sanitize_markdown_code(value, max_len=max_len)
    if not cleaned:
        return "—"
    escaped = re.sub(r"(\\*)\|", lambda m: ("\\" * (len(m.group(1)) * 2 + 1)) + "|", cleaned)
    return "`" + escaped + "`"


def render_diff_markdown(diff_result: dict[str, Any]) -> str:
    """Render structured `diff_gate_reports` result as safe Chinese Markdown."""
    mode = str(diff_result.get("comparison_mode") or "revision")
    verdict = str(diff_result.get("verdict") or "")
    is_not_comparable = verdict == "not_comparable"
    not_comparable_deltas = not bool(diff_result.get("comparable", True))
    is_cross_project = mode == "cross_project" or verdict == "cross_project_comparison"
    is_ctx_not_attr = verdict == "context_changed_not_attributed"
    non_revision_wording = is_not_comparable or is_cross_project or is_ctx_not_attr

    if is_not_comparable:
        title = "# JLC FabGate 审计报告不可比说明（not_comparable）"
        col_before, col_after = "基准报告", "对照报告"
    elif is_ctx_not_attr:
        title = "# JLC FabGate 评估上下文变更对照说明（context_changed_not_attributed）"
        col_before, col_after = "基准报告", "对照报告"
    elif is_cross_project:
        title = "# JLC FabGate 跨工程横向对照报告（cross_project_comparison）"
        col_before, col_after = "工程 A", "工程 B"
    else:
        title = "# JLC FabGate 修板前后差异评估报告（diff_gate_reports）"
        col_before, col_after = "修板前", "修板后"

    et = diff_result["exit_code_transition"]
    ad = diff_result["actions_delta"]
    dd = diff_result["dfm_delta"]
    cd = diff_result["cost_delta_fen"]
    bic = diff_result.get("board_identity_comparison") or {}
    b_ident = bic.get("before") or {}
    a_ident = bic.get("after") or {}

    st_before = diff_result["status_transition"]["before"]
    st_after = diff_result["status_transition"]["after"]
    lines: list[str] = [
        title,
        "",
        f"> **{DATA_TRUST_NOTICE}**",
        "",
        f"- **比较模式（comparison_mode）**：`{sanitize_markdown_code(mode, 32)}`",
        f"- **综合结论（verdict）**：`{sanitize_markdown_code(verdict, 48)}` — {ensure_markdown_escaped(diff_result.get('verdict_reason', ''), 320)}",
        f"- **退出码对比**：`{et['before']}` → `{et['after']}`"
        f"（状态 `{sanitize_markdown_code('None' if st_before is None else st_before, 32)}` → "
        f"`{sanitize_markdown_code('None' if st_after is None else st_after, 32)}`）",
        f"- **身份匹配**：`identity_match={str(bool(diff_result.get('identity_match'))).lower()}`"
        f"（`identity_confidence={sanitize_markdown_code(diff_result.get('identity_confidence', 'none'), 16)}`）",
    ]
    inc_reasons = diff_result.get("incomparable_reasons") or []
    if inc_reasons:
        safe_reasons = ", ".join(f"`{sanitize_markdown_code(r, 48)}`" for r in inc_reasons)
        lines.append(f"- **不可比原因**：{safe_reasons}")

    ctx_consistent = diff_result.get("context_consistent")
    ctx_notice = str(diff_result.get("context_notice") or "")
    eval_ctx_cmp = diff_result.get("evaluation_context_comparison") or {}
    has_opt_jlc_ctx = any(
        isinstance(eval_ctx_cmp.get(side), dict) and eval_ctx_cmp[side].get("jlc_dfm_reports_sha256") is not None
        for side in ("before", "after")
    )
    if ctx_consistent is True:
        ctx_label = (
            "一致（5 项核心哈希与版本及官方报告哈希均相等）"
            if has_opt_jlc_ctx
            else "一致（5 项核心哈希与版本均相等）"
        )
    elif ctx_consistent is False:
        ctx_label = "已变更（差异可能来源于配置/规则/料库变化）"
    else:
        ctx_label = "无法核验（evaluation_context 缺失、不完整或含无效字段）"
    lines.append(f"- **评估上下文一致性**：`{ctx_consistent}` — {ctx_label}")
    if ctx_notice:
        lines.append(f"  - **上下文提醒**：{ensure_markdown_escaped(ctx_notice, 260)}")
    for chg in diff_result.get("context_changes") or []:
        lines.append(
            f"  - `{sanitize_markdown_code(chg.get('field', ''), 40)}`："
            f"{_md_table_code(chg.get('before'), 72)} → {_md_table_code(chg.get('after'), 72)}"
        )

    lines.extend(
        [
            "",
            "## 身份核对表（board_identity）",
            f"- 身份来源：{col_before} `{sanitize_markdown_code(bic.get('before_source', 'missing'), 32)}` · "
            f"{col_after} `{sanitize_markdown_code(bic.get('after_source', 'missing'), 32)}`",
            "",
            f"| 身份字段 | {col_before} | {col_after} |",
            "| --- | --- | --- |",
        ]
    )
    for fk in BOARD_IDENTITY_FIELDS:
        lines.append(f"| `{fk}` | {_md_table_code(b_ident.get(fk), 64)} | {_md_table_code(a_ident.get(fk), 64)} |")
    for note in bic.get("notes") or []:
        lines.append(f"- 备注：{ensure_markdown_escaped(note, 200)}")

    lines.extend(["", "## 一、agent_actions 统计"])
    if is_not_comparable:
        lines.append("- **不可比安全归零**：不计算消除、留存、新增动作及差值。")
    elif is_ctx_not_attr:
        lines.append("- **评估上下文/官方报告证据已变更**：禁止将动作减少计作改板修复完成（`resolved_count=0`）。")
    elif is_cross_project:
        lines.append("- **跨工程横向对照**：已禁用修板进度语义，不判定消除、留存、新增或升级动作；下表仅展示动作数量横向差值。")
    else:
        lines.append(f"- 已消除 `{ad['resolved_count']}` 项 · 留存 `{ad['remaining_count']}` 项 · 新增 `{ad['newly_introduced_count']}` 项")
    lines.extend(
        [
            "",
            f"| 优先级 | {col_before} | {col_after} | 变化 |",
            "| --- | :---: | :---: | :---: |",
        ]
    )
    for prio in PRIORITIES:
        row = ad["by_priority"][prio]
        delta_v = row["delta"]
        delta_s = "不可比" if delta_v is None else (f"+{delta_v}" if delta_v > 0 else str(delta_v))
        lines.append(f"| `{prio}` | {row['before']} | {row['after']} | `{delta_s}` |")

    if not non_revision_wording:
        if diff_result.get("quality_regressions"):
            lines.append("")
            lines.append("### 质量/物理指标恶化提示")
            for qr in diff_result["quality_regressions"]:
                lines.append(f"- {ensure_markdown_escaped(qr, 220)}")

        if ad.get("escalated_actions"):
            lines.append("")
            lines.append("### 优先级升级动作")
            for item in ad["escalated_actions"][:20]:
                lines.append(
                    f"- `{sanitize_markdown_code(item['action_id'], 48)}` "
                    f"`{item['before_priority']}` → `{item['after_priority']}` "
                    f"(`{sanitize_markdown_code(item['before_rule_code'], 32)}` → `{sanitize_markdown_code(item['after_rule_code'], 32)}`)"
                )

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

    edge_delta_s = (
        f"（Δ `{dd['min_edge_clearance_mm']['delta_mm']:+.5f}` mm）"
        if dd["min_edge_clearance_mm"]["delta_mm"] is not None
        else ("（不可比）" if not_comparable_deltas else "")
    )
    dfm_st_before = dd["status_transition"]["before"]
    dfm_st_after = dd["status_transition"]["after"]
    lines.extend(
        [
            "",
            "## 二、PCB DFM 状态对照",
            f"- **总体状态**：`{sanitize_markdown_code('None' if dfm_st_before is None else dfm_st_before, 32)}` → "
            f"`{sanitize_markdown_code('None' if dfm_st_after is None else dfm_st_after, 32)}`"
            f"（FAIL `{dd['fail_count']['before']}`→`{dd['fail_count']['after']}`，"
            f"WARN `{dd['warn_count']['before']}`→`{dd['warn_count']['after']}`）",
            f"- **最小板边铜距**：`{dd['min_edge_clearance_mm']['before']}` → `{dd['min_edge_clearance_mm']['after']}` mm"
            + edge_delta_s,
            f"- **DFM-05 跨网指标**：短路 `{dd['cross_net_short_count']['before']}`→`{dd['cross_net_short_count']['after']}`，"
            f"FAIL `{dd['cross_net_clearance_fail_count']['before']}`→`{dd['cross_net_clearance_fail_count']['after']}`，"
            f"WARN（聚合）`{dd['cross_net_clearance_warn_count']['before']}`→`{dd['cross_net_clearance_warn_count']['after']}`，"
            f"WARN（原始对）`{dd['cross_net_raw_warn_pair_count']['before']}`→`{dd['cross_net_raw_warn_pair_count']['after']}`，"
            f"最小跨网距 `{dd['min_cross_net_clearance_mm']['before']}`→`{dd['min_cross_net_clearance_mm']['after']}` mm",
            f"- **连通网络数**：`{dd['routed_net_count']['before']}` → `{dd['routed_net_count']['after']}`",
            "",
            f"| 规则 | {col_before} | {col_after} | 是否变化 |",
            "| --- | :---: | :---: | :---: |",
        ]
    )
    for rid, info in sorted(dd["checks"].items()):
        chg_s = "不可比" if info["changed"] is None else ("是" if info["changed"] else "否")
        lines.append(
            f"| {_md_table_code(rid, 32)} | {_md_table_code(info['before'], 32)} | {_md_table_code(info['after'], 32)} | `{chg_s}` |"
        )

    def _cost_line(val: int | None) -> str:
        return "不可比（None）" if (not_comparable_deltas and val is None) else _fmt_signed_fen(val)

    lines.extend(
        [
            "",
            "## 三、整数分成本变化（cost_delta_fen）",
            f"- 经济型起步+换料小计差值：`{_cost_line(cd['eco_subtotal_delta_fen'])}`",
            f"- 安全平替后小计差值：`{_cost_line(cd['eco_after_safe_swap_delta_fen'])}`",
            f"- 可安全省钱金额差值：`{_cost_line(cd['total_safe_saving_delta_fen'])}`",
        ]
    )

    jlc_cmp = diff_result.get("jlc_dfm_reports_comparison")
    if isinstance(jlc_cmp, dict):
        jb = jlc_cmp.get("before") or {}
        ja = jlc_cmp.get("after") or {}
        show_jlc = (
            bool(jb.get("provided"))
            or bool(ja.get("provided"))
            or str(jb.get("binding_status") or "not_provided") != "not_provided"
            or str(ja.get("binding_status") or "not_provided") != "not_provided"
        )
        if show_jlc:
            lines.extend(
                [
                    "",
                    "## 四、嘉立创官方下单检查报告对照（jlc_dfm_reports）",
                    f"- **绑定状态**：{col_before} {_md_table_code(jb.get('binding_status'), 32)}（`provided={str(bool(jb.get('provided'))).lower()}`）"
                    f" → {col_after} {_md_table_code(ja.get('binding_status'), 32)}（`provided={str(bool(ja.get('provided'))).lower()}`）",
                    f"- **变化标记**：`binding_changed={str(bool(jlc_cmp.get('binding_changed'))).lower()}` · "
                    f"`reports_changed={str(bool(jlc_cmp.get('reports_changed'))).lower()}`",
                    "",
                    "| 版本 | 类型 | 文件名 | SHA-256 前 12 位 | 导出时间 | 档位 | 结果 | 错误/警告 |",
                    "| --- | :---: | --- | :---: | --- | :---: | :---: | :---: |",
                ]
            )
            for side_label, side_obj in ((col_before, jb), (col_after, ja)):
                side_reports = side_obj.get("reports") or []
                if not side_reports:
                    lines.append(
                        f"| {_md_table_code(side_label, 16)} | — | — | — | — | — | "
                        f"{_md_table_code(side_obj.get('status') or 'not_provided', 24)} | — |"
                    )
                    continue
                for rep in side_reports:
                    if not isinstance(rep, dict):
                        continue
                    sha_raw = rep.get("file_sha256")
                    sha_short = str(sha_raw)[:12] if isinstance(sha_raw, str) and sha_raw else None
                    std_val = rep.get("smt_standard_label") or rep.get("smt_standard")
                    err_s = "—" if rep.get("error_count") is None else str(rep.get("error_count"))
                    warn_s = "—" if rep.get("warning_count") is None else str(rep.get("warning_count"))
                    lines.append(
                        f"| {_md_table_code(side_label, 16)} "
                        f"| {_md_table_code(rep.get('report_type'), 16)} "
                        f"| {_md_table_code(rep.get('file_name'), 64)} "
                        f"| {_md_table_code(sha_short, 16)} "
                        f"| {_md_table_code(rep.get('checked_at'), 40)} "
                        f"| {_md_table_code(std_val, 24)} "
                        f"| {_md_table_code(rep.get('result_status'), 24)} "
                        f"| {_md_table_code(f'{err_s}/{warn_s}', 24)} |"
                    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 2. compute_eval_metrics
# ---------------------------------------------------------------------------


def _compact_json_bytes(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def finalize_eval_metrics(cached_metrics: dict[str, Any], audit_result: dict[str, Any]) -> dict[str, Any]:
    """Recompute only in-memory JSON byte counts and compression ratios without touching the filesystem."""
    raw_project_bytes = int(cached_metrics.get("raw_project_bytes") or 0)
    selected_board_bytes = int(cached_metrics.get("selected_board_bytes") or 0)
    agent_actions_bytes = _compact_json_bytes(audit_result.get("agent_actions") or [])
    audit_json_bytes = _compact_json_bytes(audit_result)

    actions_estimated_tokens = math.ceil(agent_actions_bytes / 4)
    audit_estimated_tokens = math.ceil(audit_json_bytes / 4)

    out = dict(cached_metrics)
    out.update(
        {
            "agent_actions_bytes": agent_actions_bytes,
            "actions_estimated_tokens": actions_estimated_tokens,
            "audit_json_bytes": audit_json_bytes,
            "audit_estimated_tokens": audit_estimated_tokens,
            "actions_compression_ratio": round(raw_project_bytes / max(1, agent_actions_bytes), 1),
            "audit_compression_ratio": round(raw_project_bytes / max(1, audit_json_bytes), 1),
            "selected_board_actions_compression_ratio": round(selected_board_bytes / max(1, agent_actions_bytes), 1)
            if selected_board_bytes > 0
            else 0.0,
            "selected_board_audit_compression_ratio": round(selected_board_bytes / max(1, audit_json_bytes), 1)
            if selected_board_bytes > 0
            else 0.0,
        }
    )
    return out


def compute_eval_metrics(project_path: str | Path, audit_result: dict[str, Any]) -> dict[str, Any]:
    """Read-only measurement of raw `.eprj3` text size vs `agent_actions` / `audit` JSON bytes."""
    p = Path(project_path)
    root = p.parent if (p.exists() and p.is_file()) else p

    raw_project_bytes = 0
    raw_file_count = 0
    file_stat_errors = 0
    raw_files_by_ext: dict[str, int] = {}

    insp = audit_result.get("inspection") if isinstance(audit_result.get("inspection"), dict) else {}
    sb = insp.get("selected_board") if isinstance(insp.get("selected_board"), dict) else {}
    pcb_rel = str(sb.get("pcb_file") or "").strip().replace("\\", "/")
    selected_board_bytes = 0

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
                file_stat_errors += 1
                continue
            raw_project_bytes += sz
            raw_file_count += 1
            raw_files_by_ext[ext] = raw_files_by_ext.get(ext, 0) + sz
            if pcb_rel:
                try:
                    rel_posix = entry.relative_to(root).as_posix()
                except ValueError:
                    rel_posix = ""
                if rel_posix == pcb_rel:
                    selected_board_bytes = sz

    cached = {
        "raw_project_bytes": raw_project_bytes,
        "raw_file_count": raw_file_count,
        "raw_files_by_ext": dict(sorted(raw_files_by_ext.items())),
        "raw_estimated_tokens": math.ceil(raw_project_bytes / 4),
        "selected_board_bytes": selected_board_bytes,
        "selected_board_estimated_tokens": math.ceil(selected_board_bytes / 4),
        "file_stat_errors": file_stat_errors,
        "token_estimator_note": TOKEN_ESTIMATOR_NOTE,
        "serialization_note": SERIALIZATION_NOTE,
    }
    return finalize_eval_metrics(cached, audit_result)


# ---------------------------------------------------------------------------
# 3. evaluate_electrical_margins (Top 5 deterministic read-only checks)
# ---------------------------------------------------------------------------


def _parse_resistor_ohms_text(raw: Any) -> float | None:
    """Case-preserving resistor value parser supporting mΩ/MΩ, 0R/0R0/0Ω, k/K, and R-style notation."""
    if raw is None or isinstance(raw, bool):
        return None
    s = re.sub(r"\s+", "", str(raw).strip())
    if not s:
        return None
    # Strip trailing Ω / ohm / ohms case-insensitively while preserving unit prefix case (m vs M).
    s = _RES_OHM_SUFFIX_RE.sub("", s)
    if not s:
        return None
    unit_mult = {
        None: 1.0,
        "": 1.0,
        "m": 1e-3,
        "mr": 1e-3,
        "mR": 1e-3,
        "r": 1.0,
        "R": 1.0,
        "k": 1e3,
        "K": 1e3,
        "M": 1e6,
    }
    m_r = _RES_VALUE_RSTYLE_RE.fullmatch(s)
    if m_r:
        whole, unit, frac = m_r.groups()
        val = float(f"{whole}.{frac}") * unit_mult[unit]
        return val if (math.isfinite(val) and val >= 0.0) else None
    m = _RES_VALUE_PREFIX_RE.fullmatch(s)
    if m:
        num_s, unit = m.groups()
        val = float(num_s) * unit_mult[unit]
        return val if (math.isfinite(val) and val >= 0.0) else None
    return None


def _get_resistor_ohms(comp: dict[str, Any], cat_entry: dict[str, Any] | None) -> float | None:
    if cat_entry and _is_finite_real(cat_entry.get("value_ohms")) and float(cat_entry["value_ohms"]) >= 0.0:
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
                    zero_res = [r for r in res_list if r["ohms"] is not None and math.isfinite(r["ohms"]) and r["ohms"] == 0.0]
                    unknown_res = [r for r in res_list if r["ohms"] is None or not math.isfinite(r["ohms"])]
                    pos_vals = [r["ohms"] for r in res_list if r["ohms"] is not None and math.isfinite(r["ohms"]) and r["ohms"] > 0.0]
                    if zero_res:
                        c_bump("fail")
                        issues.append(
                            f"{label} 通过 0 Ω 电阻 {[r['designator'] for r in zero_res]} 直连/短接到地网，不符合 USB-C 5.1 kΩ 下拉规范"
                        )
                        pin_eff: float | None = 0.0
                    elif unknown_res:
                        c_bump("skipped_missing_input")
                        issues.append(
                            f"{label} 存在阻值未知的下拉电阻 {[r['designator'] for r in unknown_res]}，无法确定并联等效阻值，已诚实跳过"
                        )
                        pin_eff = None
                    else:
                        r_eff = 1.0 / sum(1.0 / v for v in pos_vals)
                        pin_eff = round(r_eff, 1)
                        if not (lo <= r_eff <= hi):
                            c_bump("warn")
                            issues.append(
                                f"{label} 等效下拉阻值 {r_eff:.1f} Ω 超出内部 ±5% 裕量预警区间（{lo:.0f}–{hi:.0f} Ω；"
                                "注：USB Type-C R2.0 规格容差为 5.1 kΩ ±10%，二手引用 Table 4-25）"
                            )
                    pin_report[label] = {"nets": nets, "resistors": res_list, "effective_ohms": pin_eff}
                    continue
            pin_report[label] = {"nets": nets, "resistors": res_list}

        connector_results.append(
            {"designator": des, "status": c_status, "pins": pin_report, "issues": issues}
        )
        bump(c_status)

    if not saw_evaluated:
        worst = "skipped_missing_input"

    if worst == "pass":
        summary = f"已核查 {len(connector_results)} 个 USB-C 器件，CC1/CC2 均各自接独立 5.1 kΩ 电阻到 GND（通过内部 ±5% 裕量预警；Type-C R2.0 规格容差为 ±10%）"
    elif worst == "skipped_missing_input":
        summary = "识别到 USB-C 器件但缺少 CC 引脚连接或下拉电阻阻值输入（含未知并联支路），已诚实跳过"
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
            zero_res = [r for r in pullups if r["ohms"] is not None and math.isfinite(r["ohms"]) and r["ohms"] == 0.0]
            unknown_res = [r for r in pullups if r["ohms"] is None or not math.isfinite(r["ohms"])]
            pos_vals = [r["ohms"] for r in pullups if r["ohms"] is not None and math.isfinite(r["ohms"]) and r["ohms"] > 0.0]
            if zero_res:
                saw_checked_res = True
                p_bump("fail")
                issues.append(
                    f"{role}（{net}）通过 0 Ω 电阻 {[r['designator'] for r in zero_res]} 直连/短接到电源轨，可能导致 I2C 总线锁死或过流"
                )
                line_info[role] = {"net": net, "pullups": pullups, "effective_ohms": 0.0}
                continue
            if unknown_res:
                p_bump("skipped_missing_input")
                issues.append(
                    f"{role}（{net}）存在阻值未知的上拉电阻 {[r['designator'] for r in unknown_res]}，无法确定并联等效阻值，已诚实跳过"
                )
                line_info[role] = {"net": net, "pullups": pullups, "effective_ohms": None}
                continue
            saw_checked_res = True
            r_eff = 1.0 / sum(1.0 / v for v in pos_vals)
            if r_eff < _I2C_MIN_OHMS or r_eff > _I2C_MAX_OHMS:
                p_bump("warn")
                issues.append(f"{role}（{net}）等效上拉阻值 {r_eff:.1f} Ω 超出 1 kΩ – 10 kΩ 常规区间")
            line_info[role] = {"net": net, "pullups": pullups, "effective_ohms": round(r_eff, 1)}

        pair_results.append({"sda": sda_net, "scl": scl_net, "status": p_status, "lines": line_info, "issues": issues})
        bump(p_status)

    if worst == "skipped_missing_input" and not saw_checked_res:
        summary = f"识别到 {len(pair_results)} 组 I2C 总线，但上拉电阻阻值缺失，已跳过"
    elif worst == "skipped_missing_input":
        summary = f"识别到 {len(pair_results)} 组 I2C 总线，部分并联支路或上拉阻值缺失，已诚实跳过"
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


def _is_mcu_or_soc(comp: dict[str, Any], cat_entry: dict[str, Any] | None) -> bool:
    """Confirm MCU/SoC identity while explicitly excluding LDO/DC-DC power ICs (ME6211/AMS1117/TPS*, etc.)."""
    cat_name = str((cat_entry or {}).get("category") or "").strip().lower()
    if cat_name == "ic_mcu":
        return True
    if cat_name in _POWER_IC_CATEGORIES:
        return False
    blob = " ".join(
        str(x or "")
        for x in (
            comp.get("device_name"),
            comp.get("value"),
            comp.get("description"),
            (cat_entry or {}).get("mpn"),
            (cat_entry or {}).get("description"),
        )
    )
    if _POWER_IC_RE.search(blob) and not _MCU_SOC_RE.search(blob):
        return False
    des = str(comp.get("designator") or "").strip().upper()
    return bool(_MCU_SOC_RE.search(blob) or des.startswith("MCU"))


def _check_em03_mcu_strap(
    components: list[dict[str, Any]],
    netlist: dict[str, list[dict[str, str]]],
    comp_by_des: dict[str, dict[str, Any]],
    cat_by_des: dict[str, dict[str, Any] | None],
    user_rails: dict[str, float],
) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    matched_nets: set[str] = set()

    # Case A: Check power / GND nets directly connected to confirmed MCU/SoC strap or reset pins.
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
            if not _is_mcu_or_soc(comp, ce):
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

    # Case B: Named strap/reset nets in netlist (skip bare `EN` if it only connects to power ICs).
    for net in sorted(netlist):
        s_net = net.strip()
        if not (_STRAP_NET_STRICT_RE.fullmatch(s_net) or _STRAP_NET_TOKEN_RE.search(s_net)):
            continue
        if s_net.upper() == "EN":
            has_mcu_peer = any(
                p.get("designator") in comp_by_des
                and comp_by_des[p["designator"]].get("fitted", True)
                and _is_mcu_or_soc(comp_by_des[p["designator"]], cat_by_des.get(p["designator"]))
                for p in netlist[net]
            )
            if not has_mcu_peer:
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
    upper = net_name.strip().upper()
    matched_key: str | None = None
    matched_val: float | None = None
    for k, v in user_currents.items():
        if not isinstance(k, str) or not k.strip():
            continue
        if k.strip().upper() == upper:
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
                raise ValueError(f"rail_currents_a[{k!r}] 必须是有限数值，当前值：{v!r}")
            val = float(v)
            if val < 0.0:
                raise ValueError(f"rail_currents_a[{k!r}] 必须是非负有限数值，当前值：{v!r}")
            norm_val = 0.0 if val == 0.0 else val
            if matched_val is not None and matched_val != norm_val:
                raise ValueError(
                    f"rail_currents_a 存在等价轨名异值冲突（规范化轨名 '{upper}'）："
                    f"{matched_key!r}={matched_val} 与 {k!r}={norm_val}"
                )
            if matched_val is None:
                matched_key = k
                matched_val = norm_val
    return matched_val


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
    skipped_items: list[dict[str, Any]] = []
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
        unknown_pin_nets: list[str] = []
        for pin in comp.get("pins") or []:
            net = str(pin.get("net") or "").strip()
            if not net:
                continue
            v = _extract_declared_rail_voltage(net, user_rails)
            if v is not None:
                pin_voltages.append((net, float(v)))
            else:
                unknown_pin_nets.append(net)

        if not pin_voltages:
            skipped_missing_rail += 1
            continue

        nonzero_rails = [(n, v) for n, v in pin_voltages if v != 0.0]
        if not nonzero_rails:
            skipped_missing_rail += 1
            continue

        # Strictly require BOTH end potentials to be known; never default an unknown signal net to 0V.
        if len(pin_voltages) < 2 or unknown_pin_nets:
            skipped_missing_voltage += 1
            skipped_items.append(
                {
                    "designator": des,
                    "known_pins": [f"{n}={v:g}V" for n, v in pin_voltages],
                    "unknown_nets": unknown_pin_nets,
                    "reason": "仅单端（或部分端）网络电位已知，另一端电位未知，不得默认按 0V 估算压差",
                }
            )
            continue

        vals = [v for _, v in pin_voltages]
        rail_v = max(vals) - min(vals)
        rail_label = "/".join(n for n, _ in pin_voltages[:2])
        if rail_v <= 0.0:
            skipped_missing_rail += 1
            continue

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
        skip_msg = "无同时具备已知额定耐压与双端已知电压电源轨的电容，已跳过"
        if skipped_items:
            skip_msg += f"（其中 {len(skipped_items)} 颗仅单端电位已知，未默认另一端为 0V）"
        return {
            "check_id": "EM-05",
            "title": "已知轨压电容耐压降额比",
            "status": "skipped_missing_input",
            "summary": skip_msg,
            "details": {
                "evaluated_count": 0,
                "skipped_missing_voltage_count": skipped_missing_voltage,
                "skipped_missing_rail_count": skipped_missing_rail,
                "skipped_items": skipped_items[:50],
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
        summary = f"已核查 {len(evaluated)} 颗已知双端轨压电容，最小耐压降额比 {min_ratio:.2f}x（均 ≥ 1.50x）"
    else:
        summary = (
            f"已核查 {len(evaluated)} 颗已知双端轨压电容，最小降额比 {min_ratio:.2f}x"
            f"（fail={fail_cnt} / warn={warn_cnt}）"
        )
    if skipped_items:
        summary += f"；另有 {len(skipped_items)} 颗仅单端电位已知已跳过"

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
            "skipped_items": skipped_items[:50],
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
    user_rails = normalize_rail_map(
        order.get("rail_voltages"),
        field_name="order_config.rail_voltages",
        non_negative=False,
    )
    user_currents = normalize_rail_map(
        order.get("rail_currents_a"),
        field_name="order_config.rail_currents_a",
        non_negative=True,
    )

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
