"""Single source of truth for JLC FabGate release/exit-code decisions.

Pure Python standard library (zero third-party dependencies).

Separates three reason severities strictly:
- ``blocker``: hard stop preventing safe release/fabrication (e.g., physical unmanufacturable
  single-piece < 10 mm, DFM FAIL, parse error, read-only violation).
- ``review``: missing/ambiguous/unverified parameters requiring human or upstream review
  (e.g., ``needs_review``, ``unknown`` BOM cost, canvas unit warning, board selection).
- ``advisory``: non-blocking business/tier notices that MUST NOT force exit code 2
  (e.g., 2026 free PCB coupon ineligible when still paid-manufacturable, Economic SMT
  ineligible when standard SMT is viable, DFM WARN).

Exit code contract:
- ``EXIT_OK (0)``: no ``blocker`` and no ``review`` reasons (``advisory`` allowed).
- ``EXIT_UNKNOWN (2)``: any business ``blocker``, ``review`` reason, or board selection needed.
- ``EXIT_ERROR (3)``: fatal inspection/parse/config error or read-only SHA-256 violation.

Note: ``electrical_margins`` is strictly advisory-only and MUST NEVER influence ``exit_code``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from . import EXIT_ERROR, EXIT_OK, EXIT_UNKNOWN

_VALID_SEVERITIES: frozenset[str] = frozenset({"blocker", "review", "advisory"})


@dataclass(frozen=True)
class GateReason:
    """Immutable structured explanation attached to a ``GateDecision``."""

    code: str
    pillar: str
    severity: str
    message: str

    def __post_init__(self) -> None:
        if self.severity not in _VALID_SEVERITIES:
            raise ValueError(
                f"GateReason.severity 必须是 {sorted(_VALID_SEVERITIES)} 之一，当前值：{self.severity!r}"
            )

    def to_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "pillar": self.pillar,
            "severity": self.severity,
            "message": self.message,
        }


@dataclass(frozen=True)
class GateDecision:
    """Immutable unified release decision across Core, CLI, and MCP entry points."""

    exit_code: int
    status: str
    blocking_reasons: tuple[GateReason, ...] = ()
    review_reasons: tuple[GateReason, ...] = ()
    advisory_reasons: tuple[GateReason, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "exit_code": self.exit_code,
            "status": self.status,
            "blocking_reasons": [r.to_dict() for r in self.blocking_reasons],
            "review_reasons": [r.to_dict() for r in self.review_reasons],
            "advisory_reasons": [r.to_dict() for r in self.advisory_reasons],
        }


def _dedupe(reasons: Iterable[GateReason]) -> tuple[GateReason, ...]:
    seen: set[tuple[str, str, str, str]] = set()
    out: list[GateReason] = []
    for r in reasons:
        key = (r.code, r.pillar, r.severity, r.message)
        if key not in seen:
            seen.add(key)
            out.append(r)
    return tuple(out)


def _finding_codes(section: dict[str, Any], severity: str) -> list[str]:
    codes: list[str] = []
    for f in section.get("findings") or []:
        if isinstance(f, dict) and f.get("severity") == severity and f.get("code"):
            codes.append(str(f["code"]))
    return codes


def decide_inspection(inspection: dict[str, Any] | None) -> GateDecision:
    """Evaluate release decision from an ``inspect_eprj3`` result (tolerates minimal test dicts)."""
    if not isinstance(inspection, dict):
        return GateDecision(exit_code=EXIT_OK, status="ok")

    status = inspection.get("status")
    if status == "error":
        err_msg = str(inspection.get("error") or "工程解析失败")
        return GateDecision(
            exit_code=EXIT_ERROR,
            status="error",
            blocking_reasons=(
                GateReason(
                    code="INSPECTION_ERROR",
                    pillar="inspection",
                    severity="blocker",
                    message=err_msg,
                ),
            ),
        )

    if status == "needs_board_selection":
        sel_msg = str(inspection.get("message") or "多板工程包含多块 PCB，需显式指定目标板卡")
        return GateDecision(
            exit_code=EXIT_UNKNOWN,
            status="needs_board_selection",
            review_reasons=(
                GateReason(
                    code="NEEDS_BOARD_SELECTION",
                    pillar="inspection",
                    severity="review",
                    message=sel_msg,
                ),
            ),
        )

    review: list[GateReason] = []
    canvas = inspection.get("canvas")
    if isinstance(canvas, dict) and canvas.get("unit_valid") is False:
        unit_raw = str(canvas.get("unit") or "")
        review.append(
            GateReason(
                code="INVALID_CANVAS_UNIT",
                pillar="inspection",
                severity="review",
                message=f"CANVAS.unit='{unit_raw}' 非规范小写值（mil/mm/inch），需核实尺寸单位",
            )
        )

    if status == "warning":
        warnings = [str(w) for w in (inspection.get("warnings") or []) if w]
        warn_msg = "；".join(warnings[:3]) if warnings else "工程解析存在警告，需人工复核"
        review.append(
            GateReason(
                code="INSPECTION_WARNING",
                pillar="inspection",
                severity="review",
                message=warn_msg,
            )
        )

    if review:
        return GateDecision(
            exit_code=EXIT_UNKNOWN,
            status="needs_attention",
            review_reasons=_dedupe(review),
        )

    return GateDecision(exit_code=EXIT_OK, status="ok")


def decide_fab_gates(
    inspection: dict[str, Any] | None,
    fab_gates: dict[str, Any],
) -> GateDecision:
    """Evaluate release decision from inspection + ``check_fab_gates`` output.

    Key semantics (F02 fix):
    - ``fab_manufacturability.manufacturable == "ineligible"`` -> ``blocker`` (``EXIT_UNKNOWN``).
    - ``fab_manufacturability.manufacturable == "needs_review"`` -> ``review`` (``EXIT_UNKNOWN``).
    - Coupon or Economic SMT ``needs_review`` / ``review_count > 0`` -> ``review`` (``EXIT_UNKNOWN``).
    - Coupon ``ineligible`` alone (e.g., HASL, 100.01 mm, 1L red) -> ``advisory`` (stays ``EXIT_OK``).
    - Economic SMT ``ineligible`` alone with ``standard`` tier viable -> ``advisory`` (stays ``EXIT_OK``).
    """
    insp_dec = decide_inspection(inspection)
    if insp_dec.exit_code == EXIT_ERROR or insp_dec.status == "needs_board_selection":
        return insp_dec

    blocking: list[GateReason] = list(insp_dec.blocking_reasons)
    review: list[GateReason] = list(insp_dec.review_reasons)
    advisory: list[GateReason] = list(insp_dec.advisory_reasons)

    manuf = fab_gates.get("fab_manufacturability") if isinstance(fab_gates.get("fab_manufacturability"), dict) else {}
    manuf_status = manuf.get("manufacturable")
    recommended_tier = manuf.get("recommended_smt_tier")
    manuf_notes = [str(n) for n in (manuf.get("notes") or []) if n]

    if manuf_status == "ineligible":
        notes_text = (
            "；".join(manuf_notes)
            if manuf_notes
            else "单片尺寸不满足产线最小边长要求，需加工艺边或拼板后方可生产"
        )
        tier_text = str(recommended_tier or "needs_panelization")
        blocking.append(
            GateReason(
                code="FAB_MANUFACTURABILITY_INELIGIBLE",
                pillar="fab_gates",
                severity="blocker",
                message=f"{notes_text}（recommended_smt_tier={tier_text}）",
            )
        )
    elif manuf_status == "needs_review":
        notes_text = (
            "；".join(manuf_notes)
            if manuf_notes
            else "尺寸、板厚、铜层或表面处理等关键参数未确认，暂无法承诺可生产"
        )
        review.append(
            GateReason(
                code="FAB_MANUFACTURABILITY_NEEDS_REVIEW",
                pillar="fab_gates",
                severity="review",
                message=notes_text,
            )
        )

    coupon = fab_gates.get("free_pcb_coupon_2026") if isinstance(fab_gates.get("free_pcb_coupon_2026"), dict) else {}
    coupon_status = coupon.get("status")
    coupon_reviews = int(coupon.get("review_count") or 0)
    if coupon_status == "needs_review" or coupon_reviews > 0:
        codes = _finding_codes(coupon, "warning")
        suffix = f"（{', '.join(codes)}）" if codes else ""
        review.append(
            GateReason(
                code="FREE_PCB_COUPON_NEEDS_REVIEW",
                pillar="fab_gates",
                severity="review",
                message=f"2026 PCB 免费打样券存在待复核项{suffix}",
            )
        )
    if coupon_status == "ineligible":
        codes = _finding_codes(coupon, "error")
        suffix = f"（{', '.join(codes)}）" if codes else ""
        advisory.append(
            GateReason(
                code="FREE_PCB_COUPON_INELIGIBLE",
                pillar="fab_gates",
                severity="advisory",
                message=f"不满足 2026 PCB 免费打样券条件{suffix}，仅失去免费券资格，不阻断付费生产",
            )
        )

    eco = fab_gates.get("economic_smt_2026") if isinstance(fab_gates.get("economic_smt_2026"), dict) else {}
    eco_status = eco.get("status")
    eco_reviews = int(eco.get("review_count") or 0)
    if eco_status == "needs_review" or eco_reviews > 0:
        codes = _finding_codes(eco, "warning")
        suffix = f"（{', '.join(codes)}）" if codes else ""
        review.append(
            GateReason(
                code="ECONOMIC_SMT_NEEDS_REVIEW",
                pillar="fab_gates",
                severity="review",
                message=f"2026 经济型 SMT 准入存在待复核项{suffix}",
            )
        )
    if eco_status == "ineligible" and manuf_status != "ineligible" and (
        recommended_tier == "standard" or manuf_status == "eligible"
    ):
        codes = _finding_codes(eco, "error")
        suffix = f"（{', '.join(codes)}）" if codes else ""
        advisory.append(
            GateReason(
                code="ECONOMIC_SMT_INELIGIBLE_USE_STANDARD",
                pillar="fab_gates",
                severity="advisory",
                message=f"不满足 2026 经济型 SMT 准入条件{suffix}，可切换至标准型 SMT 产线生产",
            )
        )

    blocking_t = _dedupe(blocking)
    review_t = _dedupe(review)
    advisory_t = _dedupe(advisory)
    if blocking_t or review_t:
        return GateDecision(
            exit_code=EXIT_UNKNOWN,
            status="needs_attention",
            blocking_reasons=blocking_t,
            review_reasons=review_t,
            advisory_reasons=advisory_t,
        )
    return GateDecision(
        exit_code=EXIT_OK,
        status="ok",
        advisory_reasons=advisory_t,
    )


def decide_dfm(
    inspection: dict[str, Any] | None,
    pcb_dfm: dict[str, Any],
) -> GateDecision:
    """Evaluate release decision from inspection + ``check_pcb_dfm`` output."""
    insp_dec = decide_inspection(inspection)
    if insp_dec.exit_code == EXIT_ERROR or insp_dec.status == "needs_board_selection":
        return insp_dec

    blocking: list[GateReason] = list(insp_dec.blocking_reasons)
    review: list[GateReason] = list(insp_dec.review_reasons)
    advisory: list[GateReason] = list(insp_dec.advisory_reasons)

    dfm_status = pcb_dfm.get("status")
    checks = pcb_dfm.get("checks") or []
    if dfm_status == "FAIL":
        failed_ids = [
            str(chk["rule_id"])
            for chk in checks
            if isinstance(chk, dict) and chk.get("status") == "FAIL" and chk.get("rule_id")
        ]
        suffix = f"（{', '.join(failed_ids)}）" if failed_ids else ""
        blocking.append(
            GateReason(
                code="PCB_DFM_FAIL",
                pillar="pcb_dfm",
                severity="blocker",
                message=f"PCB 物理级 DFM 检查存在 FAIL 阻断项{suffix}",
            )
        )
    elif dfm_status == "WARN":
        warn_ids = [
            str(chk["rule_id"])
            for chk in checks
            if isinstance(chk, dict) and chk.get("status") == "WARN" and chk.get("rule_id")
        ]
        suffix = f"（{', '.join(warn_ids)}）" if warn_ids else ""
        advisory.append(
            GateReason(
                code="PCB_DFM_WARN",
                pillar="pcb_dfm",
                severity="advisory",
                message=f"PCB 物理级 DFM 检查存在 WARN 提醒项{suffix}，不阻断放行",
            )
        )

    ug = pcb_dfm.get("unverified_geometry") if isinstance(pcb_dfm.get("unverified_geometry"), dict) else {}
    unv_outline_count = int(ug.get("unverified_outline_count") or 0)
    if unv_outline_count > 0:
        review.append(
            GateReason(
                code="DFM_OUTLINE_PRIMITIVES_UNVERIFIED",
                pillar="pcb_dfm",
                severity="review",
                message=f"Layer 11 存在 {unv_outline_count} 条损坏或无法验证的板框/内槽图元，几何覆盖不完整，需修复或人工复核",
            )
        )

    blocking_t = _dedupe(blocking)
    review_t = _dedupe(review)
    advisory_t = _dedupe(advisory)
    if blocking_t or review_t:
        return GateDecision(
            exit_code=EXIT_UNKNOWN,
            status="needs_attention",
            blocking_reasons=blocking_t,
            review_reasons=review_t,
            advisory_reasons=advisory_t,
        )
    return GateDecision(
        exit_code=EXIT_OK,
        status="ok",
        advisory_reasons=advisory_t,
    )


def decide_guardrails(guardrails: dict[str, Any]) -> GateDecision:
    """Evaluate release decision from ``check_safety_guardrails`` output."""
    summary = guardrails.get("summary") if isinstance(guardrails.get("summary"), dict) else {}
    review_count = int(summary.get("needs_review_count") or 0)
    if review_count > 0:
        return GateDecision(
            exit_code=EXIT_UNKNOWN,
            status="needs_attention",
            review_reasons=(
                GateReason(
                    code="GUARDRAILS_NEEDS_REVIEW",
                    pillar="guardrails",
                    severity="review",
                    message=f"安全护栏存在 {review_count} 项待人工复核器件",
                ),
            ),
        )
    return GateDecision(exit_code=EXIT_OK, status="ok")


def decide_bom_cost(bom_cost: dict[str, Any]) -> GateDecision:
    """Evaluate release decision from ``analyze_bom_cost`` output."""
    if bom_cost.get("status") == "unknown":
        unknown_reasons = [str(r) for r in (bom_cost.get("unknown_reasons") or []) if r]
        msg = "；".join(unknown_reasons[:3]) if unknown_reasons else "BOM 成本账本存在未知料号、未知券数或缺失实单差价费"
        return GateDecision(
            exit_code=EXIT_UNKNOWN,
            status="needs_attention",
            review_reasons=(
                GateReason(
                    code="BOM_COST_UNKNOWN",
                    pillar="bom_cost",
                    severity="review",
                    message=msg,
                ),
            ),
        )
    return GateDecision(exit_code=EXIT_OK, status="ok")


def decide_jlc_dfm_reports(jlc_dfm_reports: dict[str, Any] | None) -> GateDecision:
    """Evaluate release decision from optional official JLC ordering check `.xlsx` section."""
    if not isinstance(jlc_dfm_reports, dict):
        return GateDecision(exit_code=EXIT_OK, status="ok")
    if jlc_dfm_reports.get("provided") is False:
        return GateDecision(exit_code=EXIT_OK, status="ok")

    binding_status = jlc_dfm_reports.get("binding_status")
    if binding_status == "not_provided":
        return GateDecision(exit_code=EXIT_OK, status="ok")

    summary = jlc_dfm_reports.get("summary") if isinstance(jlc_dfm_reports.get("summary"), dict) else {}
    raw_err_count = summary.get("total_error_count", 0)
    raw_warn_count = summary.get("total_warning_count", 0)
    if (
        type(raw_err_count) is not int
        or raw_err_count < 0
        or type(raw_warn_count) is not int
        or raw_warn_count < 0
    ):
        return GateDecision(
            exit_code=EXIT_UNKNOWN,
            status="needs_attention",
            review_reasons=(
                GateReason(
                    code="JLC_DFM_INVALID_BINDING_STATUS",
                    pillar="jlc_dfm_reports",
                    severity="review",
                    message="官方下单检查报告 summary 计数非法，无法安全放行",
                ),
            ),
        )

    if binding_status == "unbound_reference_only":
        advisory = [
            GateReason(
                code="JLC_DFM_UNBOUND_REFERENCE_ONLY",
                pillar="jlc_dfm_reports",
                severity="advisory",
                message="官方下单检查 .xlsx 未提供显式外部绑定，仅作参考，不影响本地 exit_code",
            )
        ]
        if raw_err_count > 0:
            advisory.append(
                GateReason(
                    code="JLC_DFM_UNBOUND_OFFICIAL_ERRORS_NOT_ENFORCED",
                    pillar="jlc_dfm_reports",
                    severity="advisory",
                    message=(
                        f"无绑定官方报告含 {raw_err_count} 项错误，因未绑定当前工程，"
                        "未作为阻断强制执行；请人工核对报告归属或提供 jlc_dfm_binding"
                    ),
                )
            )
        return GateDecision(
            exit_code=EXIT_OK,
            status="ok",
            advisory_reasons=tuple(advisory),
        )

    if binding_status == "binding_mismatch":
        mismatches = jlc_dfm_reports.get("binding_mismatches") or []
        codes = [
            str(m.get("code"))
            for m in mismatches
            if isinstance(m, dict) and m.get("code")
        ]
        suffix = f"（{', '.join(codes[:4])}）" if codes else ""
        return GateDecision(
            exit_code=EXIT_UNKNOWN,
            status="needs_attention",
            blocking_reasons=(
                GateReason(
                    code="JLC_DFM_BINDING_MISMATCH",
                    pillar="jlc_dfm_reports",
                    severity="blocker",
                    message=f"官方下单检查报告外部绑定校验或跨源物理一致性核对失败{suffix}",
                ),
            ),
        )

    if binding_status == "verified_bound":
        blocking: list[GateReason] = []
        advisory: list[GateReason] = []
        if raw_err_count > 0:
            blocking.append(
                GateReason(
                    code="JLC_DFM_OFFICIAL_ERROR",
                    pillar="jlc_dfm_reports",
                    severity="blocker",
                    message=f"已绑定官方下单检查报告存在 {raw_err_count} 项错误，阻断放行",
                )
            )
        if raw_warn_count > 0:
            advisory.append(
                GateReason(
                    code="JLC_DFM_OFFICIAL_WARNING",
                    pillar="jlc_dfm_reports",
                    severity="advisory",
                    message=f"已绑定官方下单检查报告存在 {raw_warn_count} 项警告，请结合明细复核",
                )
            )
        if blocking:
            return GateDecision(
                exit_code=EXIT_UNKNOWN,
                status="needs_attention",
                blocking_reasons=tuple(blocking),
                advisory_reasons=tuple(advisory),
            )
        return GateDecision(
            exit_code=EXIT_OK,
            status="ok",
            advisory_reasons=tuple(advisory),
        )

    return GateDecision(
        exit_code=EXIT_UNKNOWN,
        status="needs_attention",
        review_reasons=(
            GateReason(
                code="JLC_DFM_INVALID_BINDING_STATUS",
                pillar="jlc_dfm_reports",
                severity="review",
                message=f"官方下单检查报告 binding_status 非法：{binding_status!r}",
            ),
        ),
    )


def decide_audit(
    inspection: dict[str, Any] | None,
    fab_gates: dict[str, Any] | None,
    pcb_dfm: dict[str, Any] | None,
    guardrails: dict[str, Any] | None,
    bom_cost: dict[str, Any] | None,
    jlc_dfm_reports: dict[str, Any] | None = None,
) -> GateDecision:
    """Aggregate all 5 pillar decisions (plus optional official JLC DFM report) into a unified ``GateDecision``.

    Explicit invariant: ``electrical_margins`` is advisory-only and is NOT an input to
    release decision evaluation.
    """
    insp_dec = decide_inspection(inspection)
    if insp_dec.exit_code == EXIT_ERROR or insp_dec.status == "needs_board_selection":
        return insp_dec

    sub_decisions: list[GateDecision] = [insp_dec]
    if fab_gates is not None:
        sub_decisions.append(decide_fab_gates(inspection, fab_gates))
    if pcb_dfm is not None:
        sub_decisions.append(decide_dfm(inspection, pcb_dfm))
    if guardrails is not None:
        sub_decisions.append(decide_guardrails(guardrails))
    if bom_cost is not None:
        sub_decisions.append(decide_bom_cost(bom_cost))
    if jlc_dfm_reports is not None:
        sub_decisions.append(decide_jlc_dfm_reports(jlc_dfm_reports))

    blocking: list[GateReason] = []
    review: list[GateReason] = []
    advisory: list[GateReason] = []
    any_unknown = False
    for dec in sub_decisions:
        blocking.extend(dec.blocking_reasons)
        review.extend(dec.review_reasons)
        advisory.extend(dec.advisory_reasons)
        if dec.exit_code == EXIT_UNKNOWN:
            any_unknown = True

    blocking_t = _dedupe(blocking)
    review_t = _dedupe(review)
    advisory_t = _dedupe(advisory)
    if blocking_t or review_t or any_unknown:
        return GateDecision(
            exit_code=EXIT_UNKNOWN,
            status="needs_attention",
            blocking_reasons=blocking_t,
            review_reasons=review_t,
            advisory_reasons=advisory_t,
        )
    return GateDecision(
        exit_code=EXIT_OK,
        status="ok",
        advisory_reasons=advisory_t,
    )
