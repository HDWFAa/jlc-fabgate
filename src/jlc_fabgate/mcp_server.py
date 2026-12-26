"""Standard stdio MCP Server exposing the 7 deterministic JLC FabGate tools.

Layering contract (v4.1):
- Reuses the exact same pure-stdlib core functions and strict `validation.py` checks
  as `cli.py`, guaranteeing identical structured JSON results between CLI and MCP callers
  for identical project arguments and explicit JSON output (`format="json"`).
- Clearly distinguishes protocol-level `isError` (tool/input/parse errors, exit_code=3)
  from business-level `_meta.exit_code` (0=pass, 2=needs_review/unknown/DFM FAIL).
  Note: `isError=false` does NOT imply `exit_code=0`.
"""

from __future__ import annotations

import csv
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

from . import EXIT_ERROR, EXIT_OK, EXIT_UNKNOWN, __version__
from .audit import audit_board as _audit_board
from .audit import render_audit_markdown
from .bom import load_catalog_overrides
from .catalog import OfflineCatalog
from .cost import analyze_bom_cost as _analyze_bom_cost
from .cost import load_rates
from .dfm import check_pcb_dfm as _check_pcb_dfm
from .eval_harness import diff_gate_reports as _diff_gate_reports
from .eval_harness import load_gate_report_input, render_diff_markdown
from .guardrails import check_safety_guardrails as _check_safety_guardrails
from .parser import inspect_eprj3 as _inspect_eprj3
from .policy import (
    decide_bom_cost,
    decide_dfm,
    decide_fab_gates,
    decide_guardrails,
    decide_inspection,
)
from .resources import _resolve_custom_file
from .rules import check_fab_gates as _check_fab_gates
from .validation import (
    validate_board_id,
    validate_catalog_path,
    validate_format,
    validate_jlc_dfm_binding,
    validate_jlc_dfm_reports,
    validate_order_config,
    validate_override_path,
    validate_project_path,
    validate_rules_path,
)

MCP_PROTOCOL_VERSION = "2024-11-05"
_PROTOCOL_BUSINESS_NOTE = (
    "isError 仅表示协议/调用异常或输入损坏（exit_code=3）；"
    "isError=false 时仍须检查业务层 _meta.exit_code（或 audit_board 顶层 exit_code）：0=确定性通过，2=待确认/未知项或 DFM FAIL 阻断。"
)

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "inspect_eprj3",
        "description": (
            "只读解析嘉立创 EDA 专业版 .eprj3 文件夹工程，提取板框尺寸（mm）、有效铜层与空层、板厚、贴装面、"
            "SMD/THT/DNP/非BOM 拆分、基础网表与 pcb_geometry 几何摘要。多板未指定 board_id 时返回业务 exit_code=2（isError=false）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string", "description": ".eprj3 工程目录路径或索引文件路径"},
                "board_id": {"type": "string", "description": "可选：多板工程目标板卡 ID / PCB 标题 / UUID"},
                "format": {"type": "string", "enum": ["json"], "default": "json", "description": "输出格式（固定为 json）"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "check_fab_gates",
        "description": (
            "基于 2026 嘉立创国内规则（2026-cn-v4.1）分别判定 PCB 免费打样券资格、经济型 SMT 准入资格、"
            "小板 70x70 拼板耦合与隐性加价项。注意：isError=false 仍可能对应业务层 _meta.exit_code=2（待确认）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string", "description": ".eprj3 工程目录路径"},
                "board_id": {"type": "string", "description": "可选：多板工程目标板卡"},
                "order_config": {"type": "object", "description": "可选：下单工艺条件（soldermask_color, surface_finish, pcb_quantity 须为正整数, customer_panelize, factory_internal_panel, impedance_control, enig_area_pct 等）"},
                "rules_path": {"type": "string", "description": "可选：自定义规则 JSON 路径（默认使用包内 rules_2026_cn.json）"},
                "format": {"type": "string", "enum": ["json"], "default": "json", "description": "输出格式（固定为 json）"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "check_pcb_dfm",
        "description": (
            "执行 PCB 物理级 DFM 几何与电气连通性 5 大确定性检查：板边安全距与器件越界（DFM-01）、板框闭合性（DFM-02）、"
            "电源线宽 IPC-2221 载流温升（DFM-03）、未布线/悬空/断路核查（DFM-04，支持含弧与带洞实铜铺铜）与"
            "同层异网短路及最小铜距检查（DFM-05，覆盖走线/焊盘/过孔）。"
            "【边界警告】仍未覆盖铺铜边界对异网间距、阻焊桥与丝印压焊盘检查，投板前必须执行嘉立创 EDA 原生 DRC！"
            "注意：isError=false 仍可能对应业务层 _meta.exit_code=2（DFM FAIL 或待确认）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string", "description": ".eprj3 工程目录路径"},
                "board_id": {"type": "string", "description": "可选：多板工程目标板卡"},
                "order_config": {"type": "object", "description": "可选：可传入 rail_currents_a（对象）、outer_copper_oz、inner_copper_oz"},
                "format": {"type": "string", "enum": ["json"], "default": "json", "description": "输出格式（固定为 json）"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "analyze_bom_cost",
        "description": (
            "结合离线 SQLite 库快照与安全护栏，按整数分计算 SMD/THT/DNP 拆分后的经济型换料账本、全消除换料收益与官网差价费预警"
            "（未知项返回 null 绝不补零）。注意：isError=false 仍可能对应业务层 _meta.exit_code=2（存在未知料号或缺失实单差价费）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string", "description": ".eprj3 工程目录路径"},
                "board_id": {"type": "string", "description": "可选：多板工程目标板卡"},
                "order_config": {"type": "object", "description": "可选：订单配置与实单报价参数"},
                "override_path": {"type": "string", "description": "可选：用户自定义国内库分类校准 CSV/JSON 路径"},
                "rules_path": {"type": "string", "description": "可选：自定义规则 JSON 路径（默认使用包内 rules_2026_cn.json）"},
                "catalog_path": {"type": "string", "description": "可选：自定义离线 SQLite 快照路径（默认使用包内 catalog_snapshot.sqlite）"},
                "format": {"type": "string", "enum": ["json"], "default": "json", "description": "输出格式（固定为 json）"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "check_safety_guardrails",
        "description": (
            "执行阻容级确定性电气安全护栏：敏感引脚硬锁（FB/CC1/CC2/XTAL 等，含 ST CD00221665 负载公式提示）、"
            "1117 输出电容低 ESR 振荡拦截（区分 TI LM1117 SNOS412Q 0.3–22 Ω 与 AMS1117 22 µF 钽电容口径）、"
            "已声明高压轨小封装 Class II MLCC 直流偏置预警及同料号全消除净收益复核。"
            "注意：isError=false 仍可能对应业务层 _meta.exit_code=2（存在 NEEDS_REVIEW）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string", "description": ".eprj3 工程目录路径"},
                "board_id": {"type": "string", "description": "可选：多板工程目标板卡"},
                "order_config": {"type": "object", "description": "可选：可传入 rail_voltages（对象）显式声明轨压"},
                "override_path": {"type": "string", "description": "可选：自定义国内库校准 CSV/JSON 路径"},
                "catalog_path": {"type": "string", "description": "可选：自定义离线 SQLite 快照路径（默认使用包内 catalog_snapshot.sqlite）"},
                "format": {"type": "string", "enum": ["json"], "default": "json", "description": "输出格式（固定为 json）"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "audit_board",
        "description": (
            "一键串联只读解析、2026 工艺门禁、PCB 物理级 DFM 检查（DFM-01–DFM-05）、阻容安全护栏与 BOM 精算账本，"
            "输出结构化 JSON（含 agent_actions 修复指令与不可信数据标识）或中文 Markdown 投板报告及源工程 SHA-256 零变动校验。"
            "【边界警告】仍未覆盖铺铜边界对异网间距、阻焊桥与丝印压焊盘检查，投板前必须执行嘉立创 EDA 原生 DRC！"
            "注意：协议层 isError=false 仅表示工具正常返回，仍须检查业务层 exit_code（0=通过，2=待确认/DFM FAIL）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string", "description": ".eprj3 工程目录路径"},
                "board_id": {"type": "string", "description": "可选：多板工程目标板卡"},
                "order_config": {"type": "object", "description": "可选：订单条件 JSON 对象"},
                "override_path": {"type": "string", "description": "可选：自定义国内库校准 CSV/JSON 路径"},
                "rules_path": {"type": "string", "description": "可选：自定义规则 JSON 路径（默认使用包内 rules_2026_cn.json）"},
                "catalog_path": {"type": "string", "description": "可选：自定义离线 SQLite 快照路径（默认使用包内 catalog_snapshot.sqlite）"},
                "jlc_dfm_reports": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选：嘉立创下单检查 v1.0.5 导出的 PCB / SMT .xlsx 报告路径列表（最多 2 份）",
                },
                "jlc_dfm_binding": {
                    "type": "object",
                    "description": "可选：显式外部绑定对象（project_readonly_sha256 + reports[].sha256 等）；省略时官方表仅作参考绝不覆盖本地判定",
                },
                "format": {"type": "string", "enum": ["json", "md"], "default": "json", "description": "输出格式：json 或 md"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "diff_gate_reports",
        "description": (
            "对比两份 audit_board JSON 报告（JSON 对象或本地 JSON 文件路径），"
            "默认 comparison_mode='revision' 强制校验同一工程与同一板卡身份并核验评估上下文变更（异工程/异板返回 not_comparable）；"
            "如需跨工程横向对照请显式传入 comparison_mode='cross_project'（禁用修板语义，仅保留数量、DFM 指标与整数分成本横向差值）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "before_report": {
                    "oneOf": [{"type": "object"}, {"type": "string"}],
                    "description": "修板前的 audit_board 报告 JSON 对象或本地 JSON 文件路径",
                },
                "after_report": {
                    "oneOf": [{"type": "object"}, {"type": "string"}],
                    "description": "修板后的 audit_board 报告 JSON 对象或本地 JSON 文件路径",
                },
                "comparison_mode": {
                    "type": "string",
                    "enum": ["revision", "cross_project"],
                    "default": "revision",
                    "description": "比较模式：revision（默认，同工程同板修订校验）或 cross_project（显式跨工程横向对照，禁用修板语义）",
                },
                "format": {
                    "type": "string",
                    "enum": ["json", "md"],
                    "default": "json",
                    "description": "输出格式：json 或 md",
                },
            },
            "required": ["before_report", "after_report"],
        },
    },
]


_TOOL_ALLOWED_FORMATS: dict[str, tuple[tuple[str, ...], str]] = {
    "inspect_eprj3": (("json",), "json"),
    "check_fab_gates": (("json",), "json"),
    "check_pcb_dfm": (("json",), "json"),
    "analyze_bom_cost": (("json",), "json"),
    "check_safety_guardrails": (("json",), "json"),
    "audit_board": (("json", "md"), "json"),
    "diff_gate_reports": (("json", "md"), "json"),
}


def _dispatch_with_exit_code(name: str, arguments: Any) -> tuple[Any, bool, int]:
    """Invoke one of the 7 deterministic tools and return (payload, is_error, business_exit_code)."""
    if arguments is None:
        args: dict[str, Any] = {}
    elif isinstance(arguments, dict):
        args = arguments
    else:
        raise ValueError(f"arguments 必须是 JSON 对象，当前类型：{type(arguments).__name__}")

    if name not in _TOOL_ALLOWED_FORMATS:
        return {"error": f"未知工具：{name}", "exit_code": EXIT_ERROR}, True, EXIT_ERROR

    allowed_fmts, default_fmt = _TOOL_ALLOWED_FORMATS[name]
    fmt = validate_format(args.get("format"), allowed_fmts, default_fmt)

    if name == "diff_gate_reports":
        if "before_report" not in args:
            raise ValueError("缺少必填参数：before_report")
        if "after_report" not in args:
            raise ValueError("缺少必填参数：after_report")
        before = load_gate_report_input(args["before_report"], label="before_report")
        after = load_gate_report_input(args["after_report"], label="after_report")
        raw_mode = args.get("comparison_mode")
        comparison_mode = "revision" if raw_mode is None else raw_mode
        res = _diff_gate_reports(before, after, comparison_mode=comparison_mode)
        if fmt == "md":
            return render_diff_markdown(res), False, EXIT_OK
        return res, False, EXIT_OK

    if "project_path" not in args:
        raise ValueError("缺少必填参数：project_path")
    project_path = validate_project_path(args["project_path"])
    board_id = validate_board_id(args.get("board_id"))

    if name == "inspect_eprj3":
        res = _inspect_eprj3(project_path, board_id=board_id)
        dec = decide_inspection(res)
        return res, dec.exit_code == EXIT_ERROR, dec.exit_code

    order = validate_order_config(args.get("order_config"))

    if name == "check_fab_gates":
        rules_path = validate_rules_path(args.get("rules_path"))
        if rules_path is not None:
            _resolve_custom_file(rules_path, "规则文件")
        insp = _inspect_eprj3(project_path, board_id=board_id)
        insp_dec = decide_inspection(insp)
        if insp_dec.exit_code == EXIT_ERROR:
            return insp, True, EXIT_ERROR
        if insp_dec.status == "needs_board_selection":
            return insp, False, EXIT_UNKNOWN
        res = _check_fab_gates(insp, order_config=order, rules_path=rules_path)
        return res, False, decide_fab_gates(insp, res).exit_code

    if name == "check_pcb_dfm":
        insp = _inspect_eprj3(project_path, board_id=board_id)
        insp_dec = decide_inspection(insp)
        if insp_dec.exit_code == EXIT_ERROR:
            return insp, True, EXIT_ERROR
        if insp_dec.status == "needs_board_selection":
            return insp, False, EXIT_UNKNOWN
        res = _check_pcb_dfm(insp, order_config=order)
        return res, False, decide_dfm(insp, res).exit_code

    override_path = validate_override_path(args.get("override_path"))
    catalog_path = validate_catalog_path(args.get("catalog_path"))

    if name == "check_safety_guardrails":
        if catalog_path is not None:
            _resolve_custom_file(catalog_path, "离线库快照")
        insp = _inspect_eprj3(project_path, board_id=board_id)
        insp_dec = decide_inspection(insp)
        if insp_dec.exit_code == EXIT_ERROR:
            return insp, True, EXIT_ERROR
        if insp_dec.status == "needs_board_selection":
            return insp, False, EXIT_UNKNOWN
        ov = load_catalog_overrides(override_path) if override_path else None
        with OfflineCatalog(catalog_path) as cat:
            res = _check_safety_guardrails(insp, cat, order_config=order, overrides=ov)
        return res, False, decide_guardrails(res).exit_code

    rules_path = validate_rules_path(args.get("rules_path"))

    if name == "analyze_bom_cost":
        if rules_path is not None:
            _resolve_custom_file(rules_path, "规则文件")
        if catalog_path is not None:
            _resolve_custom_file(catalog_path, "离线库快照")
        insp = _inspect_eprj3(project_path, board_id=board_id)
        insp_dec = decide_inspection(insp)
        if insp_dec.exit_code == EXIT_ERROR:
            return insp, True, EXIT_ERROR
        if insp_dec.status == "needs_board_selection":
            return insp, False, EXIT_UNKNOWN
        ov = load_catalog_overrides(override_path) if override_path else None
        fg = _check_fab_gates(insp, order_config=order, rules_path=rules_path)
        rates = load_rates(rules_path)
        with OfflineCatalog(catalog_path) as cat:
            gr = _check_safety_guardrails(insp, cat, order_config=order, overrides=ov, eco_extended_fee_fen=rates.eco_extended)
            res = _analyze_bom_cost(
                insp["components"],
                catalog=cat,
                fab_gates=fg,
                guardrails=gr,
                order_config=order,
                rates=rates,
                overrides=ov,
                rules_path=rules_path,
            )
        return res, False, decide_bom_cost(res).exit_code

    # audit_board
    jlc_dfm_reports = validate_jlc_dfm_reports(args.get("jlc_dfm_reports"))
    jlc_dfm_binding = validate_jlc_dfm_binding(args.get("jlc_dfm_binding"))
    res = _audit_board(
        project_path,
        order_config=order,
        board_id=board_id,
        catalog_path=catalog_path,
        rules_path=rules_path,
        override_path=override_path,
        jlc_dfm_reports=jlc_dfm_reports or None,
        jlc_dfm_binding=jlc_dfm_binding,
    )
    code = int(res["exit_code"])
    is_err = res.get("status") in ("error", "readonly_violation") or code == EXIT_ERROR
    if fmt == "md":
        return render_audit_markdown(res), is_err, code
    return res, is_err, code


def dispatch_tool(name: str, arguments: dict[str, Any] | None) -> tuple[Any, bool]:
    """Invoke one of the 7 deterministic tools and return (payload, is_error)."""
    payload, is_err, _ = _dispatch_with_exit_code(name, arguments)
    return payload, is_err


def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    safe_id = req_id if isinstance(req_id, (str, int)) and not isinstance(req_id, bool) else None
    return {
        "jsonrpc": "2.0",
        "id": safe_id,
        "error": {"code": code, "message": message},
    }


def handle_jsonrpc_message(msg: Any) -> dict[str, Any] | None:
    """Process a single MCP JSON-RPC 2.0 request and return a response dict (or None for notifications)."""
    if not isinstance(msg, dict):
        return _rpc_error(None, -32600, "Invalid Request: expected JSON object")

    req_id = msg.get("id")
    if "jsonrpc" in msg and msg["jsonrpc"] != "2.0":
        return _rpc_error(req_id, -32600, "Invalid Request: jsonrpc must be '2.0'")

    method = msg.get("method")
    if not isinstance(method, str) or not method.strip():
        return _rpc_error(req_id, -32600, "Invalid Request: method must be a non-empty string")

    # Valid JSON-RPC notifications omit `id` (or set `id` to None).
    if "id" not in msg or req_id is None:
        return None

    raw_params = msg.get("params")
    if raw_params is None:
        params: dict[str, Any] = {}
    elif isinstance(raw_params, dict):
        params = raw_params
    else:
        return _rpc_error(req_id, -32602, "Invalid params: expected JSON object")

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
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name.strip():
            return _rpc_error(req_id, -32602, "Invalid params: tool name must be a non-empty string")
        tool_args = params.get("arguments")
        if tool_args is not None and not isinstance(tool_args, dict):
            return _rpc_error(req_id, -32602, "Invalid params: arguments must be a JSON object")
        try:
            payload, is_err, exit_code = _dispatch_with_exit_code(tool_name, tool_args)
            text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, indent=2)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": text}],
                    "isError": is_err,
                    "_meta": {
                        "exit_code": exit_code,
                        "protocol_vs_business_note": _PROTOCOL_BUSINESS_NOTE,
                    },
                },
            }
        except (OSError, csv.Error, json.JSONDecodeError, sqlite3.Error, ValueError, TypeError) as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"error": str(exc), "exit_code": EXIT_ERROR}, ensure_ascii=False)}],
                    "isError": True,
                    "_meta": {
                        "exit_code": EXIT_ERROR,
                        "protocol_vs_business_note": _PROTOCOL_BUSINESS_NOTE,
                    },
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"error": f"内部错误：{exc}", "exit_code": EXIT_ERROR}, ensure_ascii=False)}],
                    "isError": True,
                    "_meta": {
                        "exit_code": EXIT_ERROR,
                        "protocol_vs_business_note": _PROTOCOL_BUSINESS_NOTE,
                    },
                },
            }

    return _rpc_error(req_id, -32601, f"Method not found: {method}")


def run_stdio_server() -> int:
    """Run MCP stdio server (UTF-8 line-delimited JSON-RPC 2.0 over stdin/stdout)."""
    stdin_buf = getattr(sys.stdin, "buffer", None)
    stdout_buf = getattr(sys.stdout, "buffer", None)

    if stdin_buf is not None and stdout_buf is not None:
        def _write_utf8(payload: dict[str, Any]) -> None:
            stdout_buf.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            stdout_buf.flush()

        for raw_bytes in stdin_buf:
            if not raw_bytes.strip():
                continue
            try:
                line = raw_bytes.decode("utf-8").strip()
            except UnicodeDecodeError as exc:
                _write_utf8(_rpc_error(None, -32700, f"Parse error: invalid UTF-8 ({exc.reason})"))
                continue
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                _write_utf8(_rpc_error(None, -32700, f"Parse error: {exc.msg}"))
                continue
            try:
                response = handle_jsonrpc_message(msg)
            except Exception as exc:
                response = _rpc_error(None, -32603, f"Internal error: {exc}")
            if response is not None:
                _write_utf8(response)
        return 0

    for stream in (sys.stdin, sys.stdout):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8")
            except (OSError, ValueError):
                pass

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = _rpc_error(None, -32700, f"Parse error: {exc.msg}")
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        try:
            response = handle_jsonrpc_message(msg)
        except Exception as exc:
            response = _rpc_error(None, -32603, f"Internal error: {exc}")
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


def main() -> int:
    return run_stdio_server()


if __name__ == "__main__":
    raise SystemExit(main())
