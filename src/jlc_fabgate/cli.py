"""Zero-dependency CLI entry point (`jlc-fabgate`) with 1-to-1 subcommands matching MCP tools.

Consistency contract:
- CLI and MCP share the exact same core engines, `order_config` validation (`validation.py`),
  and business `exit_code` semantics (0=pass, 2=needs_review/unknown/DFM FAIL, 3=input/parse error)
  when invoked with identical `.eprj3` project arguments and explicit JSON output (`--format json`).
- `--counts` and `--bom` on `bom-cost` are CLI-only v0.1.0 standalone integer-fen arithmetic modes
  that bypass `.eprj3` inspection, fab gates, and PCB DFM checks.
"""

from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import sys
import traceback
from dataclasses import asdict
from pathlib import Path
from typing import Any

from . import EXIT_ERROR, EXIT_OK, EXIT_UNKNOWN, __version__
from .audit import audit_board, render_audit_markdown
from .bom import load_catalog_overrides, read_bom
from .catalog import OfflineCatalog
from .cost import Counts, analyze_bom_cost, compare, load_rates, money, parse_yuan
from .dfm import check_pcb_dfm
from .eval_harness import (
    diff_gate_reports,
    emit_lceda_advisory_script,
    load_gate_report_input,
    render_diff_markdown,
)
from .guardrails import check_safety_guardrails
from .parser import inspect_eprj3
from .policy import (
    decide_bom_cost,
    decide_dfm,
    decide_fab_gates,
    decide_guardrails,
    decide_inspection,
)
from .resources import _resolve_custom_file
from .rules import check_fab_gates
from .validation import (
    validate_catalog_path,
    validate_jlc_dfm_binding,
    validate_order_config,
    validate_rules_path,
)


class _StrictArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.exit(EXIT_ERROR, f"参数错误：{message}\n")


def _non_empty_path(raw: str) -> Path:
    if "\x00" in raw or not raw.strip():
        raise argparse.ArgumentTypeError("路径参数不能为空字符串或包含非法空字符（NUL）")
    return Path(raw.strip())


def _load_order_json(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {}
    if not path.exists():
        raise FileNotFoundError(f"订单配置文件不存在：{path}")
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    return validate_order_config(data)


def _load_jlc_dfm_binding_json(path: Path | None) -> dict[str, Any] | None:
    if path is None:
        return None
    if not path.exists():
        raise FileNotFoundError(f"嘉立创官方报告绑定文件不存在：{path}")
    if not path.is_file():
        raise ValueError(f"嘉立创官方报告绑定路径不是文件：{path}")
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"jlc_dfm_binding 必须是 JSON 对象，当前类型：{type(data).__name__}")
    return validate_jlc_dfm_binding(data)


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _cmd_inspect(args: argparse.Namespace) -> int:
    res = inspect_eprj3(args.project, board_id=args.board)
    _print_json(res)
    return decide_inspection(res).exit_code


def _prepare_rules_path(raw: str | None) -> Path | None:
    path = validate_rules_path(raw)
    if path is not None:
        _resolve_custom_file(path, "规则文件")
    return path


def _prepare_catalog_path(raw: str | None) -> Path | None:
    path = validate_catalog_path(raw)
    if path is not None:
        _resolve_custom_file(path, "离线库快照")
    return path


def _cmd_fab_gates(args: argparse.Namespace) -> int:
    rules_path = _prepare_rules_path(args.rules)
    order = _load_order_json(args.order)
    insp = inspect_eprj3(args.project, board_id=args.board)
    insp_dec = decide_inspection(insp)
    if insp_dec.exit_code == EXIT_ERROR or insp_dec.status == "needs_board_selection":
        _print_json(insp)
        return insp_dec.exit_code
    res = check_fab_gates(insp, order_config=order, rules_path=rules_path)
    _print_json(res)
    return decide_fab_gates(insp, res).exit_code


def _cmd_dfm(args: argparse.Namespace) -> int:
    order = _load_order_json(args.order)
    insp = inspect_eprj3(args.project, board_id=args.board)
    insp_dec = decide_inspection(insp)
    if insp_dec.exit_code == EXIT_ERROR or insp_dec.status == "needs_board_selection":
        _print_json(insp)
        return insp_dec.exit_code
    res = check_pcb_dfm(insp, order_config=order)
    _print_json(res)
    return decide_dfm(insp, res).exit_code


def _cmd_bom_cost(args: argparse.Namespace) -> int:
    if args.counts is not None or args.bom is not None:
        if args.project is not None:
            print("参数错误：--counts/--bom 独立算术模式不可同时传入 .eprj3 工程路径", file=sys.stderr)
            return EXIT_ERROR
        if args.catalog is not None:
            print("参数错误：--counts/--bom 独立算术模式不使用离线库快照，请勿同时传入 --catalog", file=sys.stderr)
            return EXIT_ERROR
        rules_path = _prepare_rules_path(args.rules)
        # Preserved CLI-only v0.1.0 integer-fen arithmetic / normalized CSV comparison mode.
        # Note: this legacy mode bypasses .eprj3 inspection, fab gates, and PCB DFM checks.
        if args.bom is not None:
            if args.counts is not None:
                print("参数错误：--bom 与 --counts 不可同时使用", file=sys.stderr)
                return EXIT_ERROR
            if args.coupon is not None:
                print("参数错误：CSV 模式应逐料填写券状态", file=sys.stderr)
                return EXIT_ERROR
            counts = read_bom(args.bom)
        else:
            counts = Counts(args.counts[0], args.counts[1], args.coupon)
        x_fen = None if args.extra is None else parse_yuan(args.extra)
        comp = compare(counts, x_fen, load_rates(rules_path))
        if args.format == "json":
            payload = asdict(comp)
            payload["mode"] = "cli_legacy_arithmetic"
            payload["note"] = "仅 CLI 独有 v0.1.0 纯算术模式（不走工程准入与 DFM 分支）；未提供 --extra 时 result 为 unknown（退出码 2）"
            _print_json(payload)
        else:
            print(
                f"[仅 CLI 纯算术模式，未走工程准入/DFM] 经济型起步+换料：{money(comp.eco_fen)} | "
                f"标准型起步+换料：{money(comp.std_fen)} | 结论：{comp.result}"
            )
        return EXIT_UNKNOWN if comp.result == "unknown" else EXIT_OK

    if args.project is None:
        print("参数错误：请提供工程路径、--bom 或 --counts", file=sys.stderr)
        return EXIT_ERROR

    rules_path = _prepare_rules_path(args.rules)
    catalog_path = _prepare_catalog_path(args.catalog)
    order = _load_order_json(args.order)
    overrides = load_catalog_overrides(args.override) if args.override else None
    insp = inspect_eprj3(args.project, board_id=args.board)
    insp_dec = decide_inspection(insp)
    if insp_dec.exit_code == EXIT_ERROR or insp_dec.status == "needs_board_selection":
        _print_json(insp)
        return insp_dec.exit_code

    fg = check_fab_gates(insp, order_config=order, rules_path=rules_path)
    rates = load_rates(rules_path)
    with OfflineCatalog(catalog_path) as cat:
        gr = check_safety_guardrails(insp, cat, order_config=order, overrides=overrides, eco_extended_fee_fen=rates.eco_extended)
        res = analyze_bom_cost(
            insp["components"],
            catalog=cat,
            fab_gates=fg,
            guardrails=gr,
            order_config=order,
            rates=rates,
            overrides=overrides,
            rules_path=rules_path,
        )
    _print_json(res)
    return decide_bom_cost(res).exit_code


def _cmd_guardrails(args: argparse.Namespace) -> int:
    catalog_path = _prepare_catalog_path(args.catalog)
    order = _load_order_json(args.order)
    overrides = load_catalog_overrides(args.override) if args.override else None
    insp = inspect_eprj3(args.project, board_id=args.board)
    insp_dec = decide_inspection(insp)
    if insp_dec.exit_code == EXIT_ERROR or insp_dec.status == "needs_board_selection":
        _print_json(insp)
        return insp_dec.exit_code
    with OfflineCatalog(catalog_path) as cat:
        res = check_safety_guardrails(insp, cat, order_config=order, overrides=overrides)
    _print_json(res)
    return decide_guardrails(res).exit_code


def _cmd_audit(args: argparse.Namespace) -> int:
    rules_path = _prepare_rules_path(args.rules)
    catalog_path = _prepare_catalog_path(args.catalog)
    order = _load_order_json(args.order)
    jlc_binding = _load_jlc_dfm_binding_json(args.jlc_dfm_binding)
    res = audit_board(
        args.project,
        order_config=order,
        board_id=args.board,
        catalog_path=catalog_path,
        rules_path=rules_path,
        override_path=args.override,
        jlc_dfm_reports=args.jlc_dfm_report,
        jlc_dfm_binding=jlc_binding,
    )
    if args.format == "json":
        _print_json(res)
    else:
        print(render_audit_markdown(res))
    return int(res["exit_code"])


def _cmd_diff(args: argparse.Namespace) -> int:
    before = load_gate_report_input(args.before, label="before_report")
    after = load_gate_report_input(args.after, label="after_report")
    diff_res = diff_gate_reports(before, after, comparison_mode=args.mode)
    if args.format == "md":
        print(render_diff_markdown(diff_res))
    else:
        _print_json(diff_res)
    return EXIT_OK


def _is_path_inside_dir(candidate: Path, base_dir: Path) -> bool:
    cand_r = candidate.resolve()
    base_r = base_dir.resolve()
    try:
        cand_r.relative_to(base_r)
        return True
    except ValueError:
        return False


def _cmd_emit_lceda_script(args: argparse.Namespace) -> int:
    rules_path = _prepare_rules_path(args.rules)
    catalog_path = _prepare_catalog_path(args.catalog)
    order = _load_order_json(args.order)
    proj_path: Path = args.project
    proj_root = proj_path.parent if (proj_path.exists() and proj_path.is_file()) else proj_path
    if args.out is not None and _is_path_inside_dir(args.out, proj_root):
        raise ValueError(f"安全拦截：--out 严禁写入源 .eprj3 工程目录内部（{args.out}）")

    res = audit_board(
        proj_path,
        order_config=order,
        board_id=args.board,
        catalog_path=catalog_path,
        rules_path=rules_path,
        override_path=args.override,
    )
    if res.get("status") in ("error", "readonly_violation") or res.get("exit_code") == EXIT_ERROR:
        _print_json(res)
        return EXIT_ERROR
    if res.get("status") == "needs_board_selection":
        _print_json(res)
        return EXIT_UNKNOWN

    emitted = emit_lceda_advisory_script(res)
    output_text = (
        json.dumps(emitted, ensure_ascii=False, indent=2)
        if args.format == "json"
        else emitted["script_text"]
    )
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(output_text + "\n", encoding="utf-8")
    else:
        print(output_text)
    return EXIT_OK


def _cmd_mcp(_: argparse.Namespace) -> int:
    from .mcp_server import run_stdio_server

    return run_stdio_server()


def build_parser() -> argparse.ArgumentParser:
    p = _StrictArgumentParser(
        prog="jlc-fabgate",
        description=(
            "JLC FabGate（嘉立创投板闸门）：.eprj3 离线工艺门禁、BOM 成本精算与阻容安全护栏。\n"
            "CLI/MCP 一致性口径：仅针对相同工程参数（.eprj3 + --board + --order + --override）及显式 JSON 输出；"
            "退出码 0=通过，2=待确认/未知项或 DFM FAIL 阻断，3=输入/参数/JSON 配置错误或源码损坏。"
        ),
    )
    p.add_argument("--version", action="version", version=f"jlc-fabgate {__version__}")
    p.add_argument(
        "--debug",
        action="store_true",
        default=False,
        help="遇到未预期内部异常时输出完整堆栈跟踪（stderr）",
    )
    debug_parent = argparse.ArgumentParser(add_help=False)
    debug_parent.add_argument(
        "--debug",
        action="store_true",
        default=argparse.SUPPRESS,
        help="遇到未预期内部异常时输出完整堆栈跟踪（stderr）",
    )
    sub = p.add_subparsers(dest="command", required=True)

    p_ins = sub.add_parser("inspect", parents=[debug_parent], help="只读解析 .eprj3 工程（对应 inspect_eprj3）")
    p_ins.add_argument("project", type=_non_empty_path, help=".eprj3 工程目录或索引路径")
    p_ins.add_argument("--board", help="多板工程指定板卡 ID / PCB 标题 / UUID")
    p_ins.add_argument("--format", choices=["json"], default="json", help="输出格式（固定 json）")
    p_ins.set_defaults(func=_cmd_inspect)

    p_fg = sub.add_parser("fab-gates", parents=[debug_parent], help="2026 免费打样券与经济型 SMT 工艺门禁（对应 check_fab_gates）")
    p_fg.add_argument("project", type=_non_empty_path, help=".eprj3 工程目录")
    p_fg.add_argument("--board", help="多板工程指定板卡")
    p_fg.add_argument("--order", type=_non_empty_path, help="订单条件 JSON 文件")
    p_fg.add_argument("--rules", type=str, default=None, help="可选：自定义规则 JSON 路径（默认使用包内 rules_2026_cn.json）")
    p_fg.add_argument("--format", choices=["json"], default="json", help="输出格式（固定 json）")
    p_fg.set_defaults(func=_cmd_fab_gates)

    p_dfm = sub.add_parser("dfm", parents=[debug_parent], help="PCB 物理级 DFM 几何与连通性检查（DFM-01–DFM-05，仍未覆盖铺铜异网间距/阻焊桥/丝印压焊盘；对应 check_pcb_dfm）")
    p_dfm.add_argument("project", type=_non_empty_path, help=".eprj3 工程目录")
    p_dfm.add_argument("--board", help="多板工程指定板卡")
    p_dfm.add_argument("--order", type=_non_empty_path, help="订单条件 JSON 文件（可含 rail_currents_a）")
    p_dfm.add_argument("--format", choices=["json"], default="json", help="输出格式（固定 json）")
    p_dfm.set_defaults(func=_cmd_dfm)

    p_bc = sub.add_parser(
        "bom-cost",
        parents=[debug_parent],
        help="离线库 BOM 成本精算与跨档比较（工程模式对应 analyze_bom_cost；--bom/--counts 为仅 CLI 独有算术模式）",
    )
    p_bc.add_argument("project", nargs="?", type=_non_empty_path, help=".eprj3 工程目录（与 MCP 一致模式）")
    p_bc.add_argument("--board", help="多板工程指定板卡")
    p_bc.add_argument("--order", type=_non_empty_path, help="订单条件 JSON 文件")
    p_bc.add_argument("--override", type=_non_empty_path, help="自定义国内库校准 CSV/JSON")
    p_bc.add_argument("--rules", type=str, default=None, help="可选：自定义规则 JSON 路径（默认使用包内 rules_2026_cn.json）")
    p_bc.add_argument("--catalog", type=str, default=None, help="可选：自定义离线 SQLite 快照路径（仅工程模式有效）")
    p_bc.add_argument("--bom", type=_non_empty_path, help="[仅 CLI 独有] 规范化 CSV BOM 文件（v0.1.0 算术模式，不走工程准入/DFM）")
    p_bc.add_argument("--counts", type=int, nargs=2, metavar=("N", "E"), help="[仅 CLI 独有] 手工指定 N/E（v0.1.0 纯算术 compare 模式，不走工程准入/DFM，缺 --extra 返回 unknown/2）")
    p_bc.add_argument("--coupon", type=int, help="[仅 CLI 独有] 搭配 --counts 的整盘换料减免券数量 K")
    p_bc.add_argument("--extra", help="[仅 CLI 独有] 搭配 --counts/--bom 的标准型减经济型其他费用（元，最多两位小数）")
    p_bc.add_argument("--format", choices=["json", "md"], default="json", help="输出格式（--counts/--bom 模式下支持 json/md；工程模式固定输出 JSON）")
    p_bc.set_defaults(func=_cmd_bom_cost)

    p_gr = sub.add_parser("guardrails", parents=[debug_parent], help="阻容级确定性电气安全护栏（对应 check_safety_guardrails）")
    p_gr.add_argument("project", type=_non_empty_path, help=".eprj3 工程目录")
    p_gr.add_argument("--board", help="多板工程指定板卡")
    p_gr.add_argument("--order", type=_non_empty_path, help="订单条件 JSON 文件（可含 rail_voltages）")
    p_gr.add_argument("--override", type=_non_empty_path, help="自定义国内库校准 CSV/JSON")
    p_gr.add_argument("--catalog", type=str, default=None, help="可选：自定义离线 SQLite 快照路径（默认使用包内 catalog_snapshot.sqlite）")
    p_gr.add_argument("--format", choices=["json"], default="json", help="输出格式（固定 json）")
    p_gr.set_defaults(func=_cmd_guardrails)

    p_au = sub.add_parser("audit", parents=[debug_parent], help="一键执行完整投板闸门审计并输出 agent_actions（DFM-01–DFM-05，仍需原生 DRC；对应 audit_board）")
    p_au.add_argument("project", type=_non_empty_path, help=".eprj3 工程目录")
    p_au.add_argument("--board", help="多板工程指定板卡")
    p_au.add_argument("--order", type=_non_empty_path, help="订单条件 JSON 文件")
    p_au.add_argument("--override", type=_non_empty_path, help="自定义国内库校准 CSV/JSON")
    p_au.add_argument("--rules", type=str, default=None, help="可选：自定义规则 JSON 路径（默认使用包内 rules_2026_cn.json）")
    p_au.add_argument("--catalog", type=str, default=None, help="可选：自定义离线 SQLite 快照路径（默认使用包内 catalog_snapshot.sqlite）")
    p_au.add_argument(
        "--jlc-dfm-report",
        action="append",
        type=_non_empty_path,
        default=None,
        help="可选：嘉立创下单检查 v1.0.5 导出的 PCB / SMT .xlsx 报告路径（可重复传入，最多 2 份）",
    )
    p_au.add_argument(
        "--jlc-dfm-binding",
        type=_non_empty_path,
        default=None,
        help="可选：显式外部绑定 JSON 文件路径（project_readonly_sha256 + reports[].sha256 等）；省略时官方表仅作参考",
    )
    p_au.add_argument("--format", choices=["md", "json"], default="md", help="输出格式（默认 md；与 MCP 对齐时请显式传 json）")
    p_au.set_defaults(func=_cmd_audit)

    p_diff = sub.add_parser(
        "diff",
        parents=[debug_parent],
        help="对比修板前后两份 audit JSON 报告（对应 diff_gate_reports）",
    )
    p_diff.add_argument("before", type=_non_empty_path, help="修板前 audit JSON 报告路径")
    p_diff.add_argument("after", type=_non_empty_path, help="修板后 audit JSON 报告路径")
    p_diff.add_argument(
        "--mode",
        choices=["revision", "cross_project"],
        default="revision",
        help="比较模式：revision（默认，校验同工程同板身份与上下文）或 cross_project（显式跨工程横向对照）",
    )
    p_diff.add_argument("--format", choices=["json", "md"], default="json", help="输出格式（默认 json，与 MCP 对齐）")
    p_diff.set_defaults(func=_cmd_diff)

    p_emit = sub.add_parser(
        "emit-lceda-script",
        parents=[debug_parent],
        help="100%% 只读安全地从 agent_actions 生成可人工审查的修复建议清单（绝不修改源 .eprj3）",
    )
    p_emit.add_argument("project", type=_non_empty_path, help=".eprj3 工程目录")
    p_emit.add_argument("--board", help="多板工程指定板卡")
    p_emit.add_argument("--order", type=_non_empty_path, help="订单条件 JSON 文件")
    p_emit.add_argument("--override", type=_non_empty_path, help="自定义国内库校准 CSV/JSON")
    p_emit.add_argument("--rules", type=str, default=None, help="可选：自定义规则 JSON 路径（默认使用包内 rules_2026_cn.json）")
    p_emit.add_argument("--catalog", type=str, default=None, help="可选：自定义离线 SQLite 快照路径（默认使用包内 catalog_snapshot.sqlite）")
    p_emit.add_argument("--format", choices=["text", "json"], default="text", help="输出格式（默认 text）")
    p_emit.add_argument("--out", type=_non_empty_path, help="可选：写入独立的建议脚本文件（严禁位于源 .eprj3 目录内）")
    p_emit.set_defaults(func=_cmd_emit_lceda_script)

    p_mcp = sub.add_parser("mcp", parents=[debug_parent], help="启动标准 stdio MCP Server")
    p_mcp.set_defaults(func=_cmd_mcp)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (OSError, csv.Error, json.JSONDecodeError, sqlite3.Error, ValueError) as exc:
        print(f"输入错误：{exc}", file=sys.stderr)
        return EXIT_ERROR
    except Exception as exc:
        if getattr(args, "debug", False):
            traceback.print_exc(file=sys.stderr)
        else:
            print(
                f"内部错误（{type(exc).__name__}）：{exc}（可附加 --debug 查看完整堆栈）",
                file=sys.stderr,
            )
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
