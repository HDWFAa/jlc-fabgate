"""Zero-dependency CLI entry point (`jlc-fabgate`) with 1-to-1 subcommands matching MCP tools."""

from __future__ import annotations

import argparse
import csv
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from . import EXIT_ERROR, EXIT_OK, EXIT_UNKNOWN, __version__
from .audit import audit_board, render_audit_markdown
from .bom import load_catalog_overrides, read_bom
from .catalog import OfflineCatalog
from .cost import Counts, analyze_bom_cost, compare, load_rates, money, parse_yuan
from .dfm import check_pcb_dfm
from .guardrails import check_safety_guardrails
from .parser import inspect_eprj3
from .rules import check_fab_gates


class _StrictArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.exit(EXIT_ERROR, f"参数错误：{message}\n")


def _load_order_json(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {}
    if not path.exists():
        raise FileNotFoundError(f"订单配置文件不存在：{path}")
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("订单配置文件顶层必须是 JSON 对象")
    return data


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _cmd_inspect(args: argparse.Namespace) -> int:
    res = inspect_eprj3(args.project, board_id=args.board)
    _print_json(res)
    if res["status"] == "error":
        return EXIT_ERROR
    if res["status"] in ("needs_board_selection", "warning"):
        return EXIT_UNKNOWN
    return EXIT_OK


def _cmd_fab_gates(args: argparse.Namespace) -> int:
    order = _load_order_json(args.order)
    insp = inspect_eprj3(args.project, board_id=args.board)
    if insp["status"] == "error":
        _print_json(insp)
        return EXIT_ERROR
    if insp["status"] == "needs_board_selection":
        _print_json(insp)
        return EXIT_UNKNOWN
    res = check_fab_gates(insp, order_config=order)
    _print_json(res)
    if (
        res["free_pcb_coupon_2026"]["status"] == "needs_review"
        or res["economic_smt_2026"]["status"] == "needs_review"
        or insp["status"] == "warning"
    ):
        return EXIT_UNKNOWN
    return EXIT_OK


def _cmd_dfm(args: argparse.Namespace) -> int:
    order = _load_order_json(args.order)
    insp = inspect_eprj3(args.project, board_id=args.board)
    if insp["status"] == "error":
        _print_json(insp)
        return EXIT_ERROR
    if insp["status"] == "needs_board_selection":
        _print_json(insp)
        return EXIT_UNKNOWN
    res = check_pcb_dfm(insp, order_config=order)
    _print_json(res)
    if res["status"] == "FAIL" or insp["status"] == "warning":
        return EXIT_UNKNOWN
    return EXIT_OK


def _cmd_bom_cost(args: argparse.Namespace) -> int:
    if args.counts is not None or args.bom is not None:
        # Preserved v0.1.0 integer-fen arithmetic / normalized CSV comparison mode.
        if args.bom is not None:
            if args.coupon is not None:
                print("参数错误：CSV 模式应逐料填写券状态", file=sys.stderr)
                return EXIT_ERROR
            counts = read_bom(args.bom)
        else:
            counts = Counts(args.counts[0], args.counts[1], args.coupon)
        x_fen = None if args.extra is None else parse_yuan(args.extra)
        comp = compare(counts, x_fen, load_rates())
        if args.format == "json":
            _print_json(asdict(comp))
        else:
            print(f"经济型起步+换料：{money(comp.eco_fen)} | 标准型起步+换料：{money(comp.std_fen)} | 结论：{comp.result}")
        return EXIT_UNKNOWN if comp.result == "unknown" else EXIT_OK

    if args.project is None:
        print("参数错误：请提供工程路径、--bom 或 --counts", file=sys.stderr)
        return EXIT_ERROR

    order = _load_order_json(args.order)
    overrides = load_catalog_overrides(args.override) if args.override else None
    insp = inspect_eprj3(args.project, board_id=args.board)
    if insp["status"] == "error":
        _print_json(insp)
        return EXIT_ERROR
    if insp["status"] == "needs_board_selection":
        _print_json(insp)
        return EXIT_UNKNOWN

    fg = check_fab_gates(insp, order_config=order)
    rates = load_rates()
    with OfflineCatalog() as cat:
        gr = check_safety_guardrails(insp, cat, order_config=order, overrides=overrides, eco_extended_fee_fen=rates.eco_extended)
        res = analyze_bom_cost(
            insp["components"],
            catalog=cat,
            fab_gates=fg,
            guardrails=gr,
            order_config=order,
            rates=rates,
            overrides=overrides,
        )
    _print_json(res)
    return EXIT_UNKNOWN if res["status"] == "unknown" else EXIT_OK


def _cmd_guardrails(args: argparse.Namespace) -> int:
    order = _load_order_json(args.order)
    overrides = load_catalog_overrides(args.override) if args.override else None
    insp = inspect_eprj3(args.project, board_id=args.board)
    if insp["status"] == "error":
        _print_json(insp)
        return EXIT_ERROR
    if insp["status"] == "needs_board_selection":
        _print_json(insp)
        return EXIT_UNKNOWN
    with OfflineCatalog() as cat:
        res = check_safety_guardrails(insp, cat, order_config=order, overrides=overrides)
    _print_json(res)
    return EXIT_UNKNOWN if res["summary"]["needs_review_count"] > 0 else EXIT_OK


def _cmd_audit(args: argparse.Namespace) -> int:
    order = _load_order_json(args.order)
    res = audit_board(
        args.project,
        order_config=order,
        board_id=args.board,
        override_path=args.override,
    )
    if args.format == "json":
        _print_json(res)
    else:
        print(render_audit_markdown(res))
    return int(res["exit_code"])


def _cmd_mcp(_: argparse.Namespace) -> int:
    from .mcp_server import run_stdio_server

    return run_stdio_server()


def build_parser() -> argparse.ArgumentParser:
    p = _StrictArgumentParser(
        prog="jlc-fabgate",
        description="JLC FabGate（嘉立创投板闸门）：.eprj3 离线工艺门禁、BOM 成本精算与阻容安全护栏",
    )
    p.add_argument("--version", action="version", version=f"jlc-fabgate {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    p_ins = sub.add_parser("inspect", help="只读解析 .eprj3 工程（对应 inspect_eprj3）")
    p_ins.add_argument("project", type=Path, help=".eprj3 工程目录或索引路径")
    p_ins.add_argument("--board", help="多板工程指定板卡 ID / PCB 标题 / UUID")
    p_ins.set_defaults(func=_cmd_inspect)

    p_fg = sub.add_parser("fab-gates", help="2026 免费打样券与经济型 SMT 工艺门禁（对应 check_fab_gates）")
    p_fg.add_argument("project", type=Path, help=".eprj3 工程目录")
    p_fg.add_argument("--board", help="多板工程指定板卡")
    p_fg.add_argument("--order", type=Path, help="订单条件 JSON 文件")
    p_fg.set_defaults(func=_cmd_fab_gates)

    p_dfm = sub.add_parser("dfm", help="PCB 物理级 DFM 几何与连通性检查（对应 check_pcb_dfm）")
    p_dfm.add_argument("project", type=Path, help=".eprj3 工程目录")
    p_dfm.add_argument("--board", help="多板工程指定板卡")
    p_dfm.add_argument("--order", type=Path, help="订单条件 JSON 文件（可含 rail_currents_a）")
    p_dfm.set_defaults(func=_cmd_dfm)

    p_bc = sub.add_parser("bom-cost", help="离线库 BOM 成本精算与跨档比较（对应 analyze_bom_cost）")
    p_bc.add_argument("project", nargs="?", type=Path, help=".eprj3 工程目录（可选，或用 --bom / --counts）")
    p_bc.add_argument("--board", help="多板工程指定板卡")
    p_bc.add_argument("--order", type=Path, help="订单条件 JSON 文件")
    p_bc.add_argument("--override", type=Path, help="自定义国内库校准 CSV/JSON")
    p_bc.add_argument("--bom", type=Path, help="规范化 CSV BOM 文件（兼容 v0.1.0 算术验证模式）")
    p_bc.add_argument("--counts", type=int, nargs=2, metavar=("N", "E"), help="手工指定计费总种类 N 与扩展料种类 E")
    p_bc.add_argument("--coupon", type=int, help="可选整盘换料减免券数量 K")
    p_bc.add_argument("--extra", help="标准型其他费用减经济型其他费用（元，支持负数与最多两位小数）")
    p_bc.add_argument("--format", choices=["json", "md"], default="json", help="输出格式")
    p_bc.set_defaults(func=_cmd_bom_cost)

    p_gr = sub.add_parser("guardrails", help="阻容级确定性电气安全护栏（对应 check_safety_guardrails）")
    p_gr.add_argument("project", type=Path, help=".eprj3 工程目录")
    p_gr.add_argument("--board", help="多板工程指定板卡")
    p_gr.add_argument("--order", type=Path, help="订单条件 JSON 文件（可含 rail_voltages）")
    p_gr.add_argument("--override", type=Path, help="自定义国内库校准 CSV/JSON")
    p_gr.set_defaults(func=_cmd_guardrails)

    p_au = sub.add_parser("audit", help="一键执行完整 5 步投板闸门审计并输出 agent_actions（对应 audit_board）")
    p_au.add_argument("project", type=Path, help=".eprj3 工程目录")
    p_au.add_argument("--board", help="多板工程指定板卡")
    p_au.add_argument("--order", type=Path, help="订单条件 JSON 文件")
    p_au.add_argument("--override", type=Path, help="自定义国内库校准 CSV/JSON")
    p_au.add_argument("--format", choices=["md", "json"], default="md", help="输出格式（默认 md）")
    p_au.set_defaults(func=_cmd_audit)

    p_mcp = sub.add_parser("mcp", help="启动标准 stdio MCP Server")
    p_mcp.set_defaults(func=_cmd_mcp)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (OSError, csv.Error, json.JSONDecodeError, ValueError) as exc:
        print(f"输入错误：{exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
