"""Standard stdio MCP Server exposing the 6 deterministic JLC FabGate tools.

Layering contract (Plan v4.0):
- Reuses the exact same pure-stdlib core functions as `cli.py`, guaranteeing
  identical structured JSON results between CLI and MCP callers.
- Uses the official `mcp` Python SDK when installed via `pip install -e ".[mcp]"`,
  and provides a spec-compliant zero-dependency JSON-RPC 2.0 stdio fallback so
  clean offline environments can run and verify the full MCP protocol out-of-the-box.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .audit import audit_board as _audit_board
from .audit import render_audit_markdown
from .bom import load_catalog_overrides
from .catalog import OfflineCatalog
from .cost import analyze_bom_cost as _analyze_bom_cost
from .cost import load_rates
from .dfm import check_pcb_dfm as _check_pcb_dfm
from .guardrails import check_safety_guardrails as _check_safety_guardrails
from .parser import inspect_eprj3 as _inspect_eprj3
from .rules import check_fab_gates as _check_fab_gates

MCP_PROTOCOL_VERSION = "2024-11-05"

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "inspect_eprj3",
        "description": "只读解析嘉立创 EDA 专业版 .eprj3 文件夹工程，提取板框尺寸（mm）、有效铜层与空层、板厚、贴装面、SMD/THT/DNP/非BOM 拆分、基础网表与 pcb_geometry 几何摘要。多板未指定 board_id 时提示选择。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string", "description": ".eprj3 工程目录路径或索引文件路径"},
                "board_id": {"type": "string", "description": "可选：多板工程目标板卡 ID / PCB 标题 / UUID"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "check_fab_gates",
        "description": "基于 2026 嘉立创国内规则分别判定 PCB 免费打样券资格、经济型 SMT 准入资格、小板 70x70 拼板耦合与隐性加价项。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string", "description": ".eprj3 工程目录路径"},
                "board_id": {"type": "string", "description": "可选：多板工程目标板卡"},
                "order_config": {"type": "object", "description": "可选：下单工艺条件（soldermask_color, surface_finish, pcb_quantity, customer_panelize, factory_internal_panel, impedance_control, enig_area_pct 等）"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "check_pcb_dfm",
        "description": "执行 PCB 物理级 DFM 几何与电气连通性 4 大确定性检查：板边安全距与器件越界（DFM-01）、板框闭合性（DFM-02）、电源线宽 IPC-2221 载流温升（DFM-03）与未布线/悬空/断路核查（DFM-04）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string", "description": ".eprj3 工程目录路径"},
                "board_id": {"type": "string", "description": "可选：多板工程目标板卡"},
                "order_config": {"type": "object", "description": "可选：可传入 rail_currents_a、outer_copper_oz、inner_copper_oz"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "analyze_bom_cost",
        "description": "结合离线 SQLite 库快照与安全护栏，按整数分计算 SMD/THT/DNP 拆分后的经济型换料账本、全消除换料收益与官网差价费预警（未知项返回 null 绝不补零）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string", "description": ".eprj3 工程目录路径"},
                "board_id": {"type": "string", "description": "可选：多板工程目标板卡"},
                "order_config": {"type": "object", "description": "可选：订单配置与实单报价参数"},
                "override_path": {"type": "string", "description": "可选：用户自定义国内库分类校准 CSV/JSON 路径"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "check_safety_guardrails",
        "description": "执行阻容级确定性电气安全护栏：敏感引脚硬锁（FB/CC1/CC2/XTAL 等，含 ST CD00221665 负载公式提示）、1117 输出电容低 ESR 振荡拦截（区分 TI LM1117 SNOS412Q 0.3–22 Ω 与 AMS1117 22 µF 钽电容口径）、已声明高压轨小封装 Class II MLCC 直流偏置预警及同料号全消除净收益复核。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string", "description": ".eprj3 工程目录路径"},
                "board_id": {"type": "string", "description": "可选：多板工程目标板卡"},
                "order_config": {"type": "object", "description": "可选：可传入 rail_voltages 显式声明轨压"},
                "override_path": {"type": "string", "description": "可选：自定义国内库校准 CSV/JSON 路径"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "audit_board",
        "description": "一键串联只读解析、2026 工艺门禁、PCB 物理级 DFM 检查、阻容安全护栏与 BOM 精算账本，输出结构化 JSON（含机器可执行 agent_actions 修复指令）或中文 Markdown 投板报告及源工程 SHA-256 零变动校验。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string", "description": ".eprj3 工程目录路径"},
                "board_id": {"type": "string", "description": "可选：多板工程目标板卡"},
                "order_config": {"type": "object", "description": "可选：订单条件 JSON 对象"},
                "override_path": {"type": "string", "description": "可选：自定义国内库校准 CSV/JSON 路径"},
                "format": {"type": "string", "enum": ["json", "md"], "default": "json", "description": "输出格式：json 或 md"},
            },
            "required": ["project_path"],
        },
    },
]


def dispatch_tool(name: str, arguments: dict[str, Any] | None) -> tuple[Any, bool]:
    """Invoke one of the 6 deterministic tools and return (payload, is_error)."""
    args = arguments or {}
    if name == "inspect_eprj3":
        res = _inspect_eprj3(args["project_path"], board_id=args.get("board_id"))
        return res, res.get("status") == "error"

    if name == "check_fab_gates":
        insp = _inspect_eprj3(args["project_path"], board_id=args.get("board_id"))
        if insp.get("status") in ("error", "needs_board_selection"):
            return insp, insp.get("status") == "error"
        return _check_fab_gates(insp, order_config=args.get("order_config")), False

    if name == "check_pcb_dfm":
        insp = _inspect_eprj3(args["project_path"], board_id=args.get("board_id"))
        if insp.get("status") in ("error", "needs_board_selection"):
            return insp, insp.get("status") == "error"
        return _check_pcb_dfm(insp, order_config=args.get("order_config")), False

    if name == "check_safety_guardrails":
        insp = _inspect_eprj3(args["project_path"], board_id=args.get("board_id"))
        if insp.get("status") in ("error", "needs_board_selection"):
            return insp, insp.get("status") == "error"
        ov = load_catalog_overrides(Path(args["override_path"])) if args.get("override_path") else None
        with OfflineCatalog() as cat:
            return _check_safety_guardrails(insp, cat, order_config=args.get("order_config"), overrides=ov), False

    if name == "analyze_bom_cost":
        insp = _inspect_eprj3(args["project_path"], board_id=args.get("board_id"))
        if insp.get("status") in ("error", "needs_board_selection"):
            return insp, insp.get("status") == "error"
        order = args.get("order_config")
        ov = load_catalog_overrides(Path(args["override_path"])) if args.get("override_path") else None
        fg = _check_fab_gates(insp, order_config=order)
        rates = load_rates()
        with OfflineCatalog() as cat:
            gr = _check_safety_guardrails(insp, cat, order_config=order, overrides=ov, eco_extended_fee_fen=rates.eco_extended)
            res = _analyze_bom_cost(
                insp["components"],
                catalog=cat,
                fab_gates=fg,
                guardrails=gr,
                order_config=order,
                rates=rates,
                overrides=ov,
            )
        return res, False

    if name == "audit_board":
        ov_path = Path(args["override_path"]) if args.get("override_path") else None
        res = _audit_board(
            args["project_path"],
            order_config=args.get("order_config"),
            board_id=args.get("board_id"),
            override_path=ov_path,
        )
        fmt = str(args.get("format") or "json").lower()
        if fmt == "md":
            return render_audit_markdown(res), res.get("status") == "error"
        return res, res.get("status") == "error"

    return {"error": f"未知工具：{name}"}, True


def handle_jsonrpc_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Process a single MCP JSON-RPC 2.0 request and return a response dict (or None for notifications)."""
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    # Notifications have no id -> no response.
    if req_id is None:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "jlc-fabgate", "version": __version__},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOL_SCHEMAS}}
    if method == "tools/call":
        tool_name = params.get("name", "")
        tool_args = params.get("arguments") or {}
        try:
            payload, is_err = dispatch_tool(tool_name, tool_args)
            text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, indent=2)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": text}],
                    "isError": is_err,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def run_stdio_server() -> int:
    """Run MCP stdio server (line-delimited JSON-RPC 2.0 over stdin/stdout)."""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc.msg}"},
            }
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        response = handle_jsonrpc_message(msg)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


def main() -> int:
    return run_stdio_server()


if __name__ == "__main__":
    raise SystemExit(main())
