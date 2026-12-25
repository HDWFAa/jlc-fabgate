"""Refresh the offline Pages demo from the public fixture, catalog and unit tests."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from build_catalog_snapshot import verify_snapshot_matches_seed
from generate_fixtures import _rec, _track, _write_project

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from jlc_fabgate.audit import audit_board
from jlc_fabgate.cost import Counts, compare, load_rates
from jlc_fabgate.mcp_server import TOOL_SCHEMAS, handle_jsonrpc_message


def call_tool(seq: int, name: str, **arguments) -> dict:
    """Run the local MCP handler. A successful tools/call can still block a board."""
    reply = handle_jsonrpc_message({
        "jsonrpc": "2.0", "id": seq, "method": "tools/call",
        "params": {"name": name, "arguments": {**arguments, "format": "json"}},
    })
    result = (reply or {}).get("result", {})
    if result.get("isError") is not False:
        raise SystemExit(f"MCP call failed: {name}")
    payload = json.loads(result["content"][0]["text"])
    if result["_meta"]["exit_code"] != (payload["exit_code"] if name == "audit_board" else 0):
        raise SystemExit(f"Unexpected MCP exit code: {name}")
    return payload


def audit_excerpt(report: dict) -> dict:
    """Keep the fields used in the replay. The inspection contains local paths."""
    return {
        **{k: report[k] for k in (
            "exit_code", "status", "readonly_sha256_before", "readonly_sha256",
            "readonly_sha256_verified", "agent_actions",
        )},
        "pcb_dfm": {"status": report["pcb_dfm"]["status"], "summary": report["pcb_dfm"]["summary"]},
        "fab_gates": {"free_pcb_coupon_2026": report["fab_gates"]["free_pcb_coupon_2026"]},
    }


def swap_examples(fixtures: Path) -> dict:
    """Precompute each reachable subtotal with the same fee engine as the CLI."""
    order = json.loads((fixtures / "order_eco.json").read_text(encoding="utf-8"))
    board = audit_board(fixtures / "fixture1_small_2layer", order_config=order)
    safety = audit_board(fixtures / "fixture4_safety_guardrails", order_config=order)
    if not all(r["readonly_sha256_verified"] is True for r in (board, safety)):
        raise SystemExit("Swap example failed the read-only check.")
    cost = board["bom_cost"]["summary"]
    guard = board["guardrails"]
    rates = load_rates()
    swaps = []
    for group in guard["part_eliminations"]:
        if (group["status"] != "conditional_freshness_review" or len(group["designators"]) != 1
                or group["conditional_saving_fen"] != rates.eco_extended
                or group["replacement"]["freshness"] != "unknown_crawl_date"):
            raise SystemExit("Recheck the assumptions for the interactive swaps.")
        swaps.append({
            "ref": group["designators"][0], "original": group["lcsc"],
            "candidate": group["replacement"]["lcsc"],
            "description": group["replacement"]["description"],
        })
    if (not cost["eco_eligible"] or cost["smd_unknown_parts"] != 0 or cost["full_reel_coupon_k"] != 0
            or cost["smd_extended_parts"] != len(swaps) or {s["ref"] for s in swaps} != {"R1", "R2"}
            or len({s["original"] for s in swaps}) != 2 or len({s["candidate"] for s in swaps}) != 2
            or guard["summary"]["total_verified_saving_fen"] != 0):
        raise SystemExit("Fixture 1 changed. Review the two independent resistor groups.")
    totals = []
    for selected in range(len(swaps) + 1):
        counts = Counts(cost["smd_unique_parts"], cost["smd_extended_parts"] - selected, 0)
        totals.append(compare(counts, rates=rates).eco_fen)
    if (any(type(v) is not int for v in totals) or totals[0] != cost["eco_subtotal_fen"]
            or totals[-1] != cost["eco_after_conditional_swap_fen"]
            or totals[0] - totals[-1] != guard["summary"]["conditional_saving_fen"]):
        raise SystemExit("BOM totals no longer reconcile with the safety report.")
    cap = next(i for i in safety["guardrails"]["items"] if i["designator"] == "C_OUT")
    if (cap["state"] != "BLOCKED" or cap["lcsc"] != "C7198"
            or not any(r["code"] == "LDO_1117_LOW_ESR_OSCILLATION" for r in cap["reasons"])):
        raise SystemExit("Review the regulated output capacitor example.")
    return {
        "swaps": sorted(swaps, key=lambda s: s["ref"]), "totals_fen": totals,
        "verified_fen": guard["summary"]["total_verified_saving_fen"],
        "rate_fen": rates.eco_extended, "version": rates.version,
        "blocked": {k: cap[k] for k in ("designator", "lcsc", "state", "reasons")},
    }


def comparison_board(original: Path, order: dict) -> dict:
    """Build a second synthetic fixture in isolation. Never write to the source project."""
    records = []
    j1_y = round((1.15 + 0.254) / 0.0254, 4)  # mil, accounting for half of the pad
    for line in (original / "pcb/PCB1.epcb2").read_text(encoding="utf-8").splitlines():
        header, body = map(json.loads, line.removesuffix("|").split("||", 1))
        key = header.get("id")
        if key == "j1":
            body["y"] = j1_y
        if key == "ol_right":
            body["startY"] = 0
        if key in ("f6_5v_1", "f6_gnd_1", "f6_gnd_2"):
            body["startY"] = j1_y
        if key == "f6_gnd_1":
            body["endY"] = j1_y
        if header["type"] == "LINE" and body.get("netName") in ("+5V", "GND"):
            body["width"] = 34
        records.append(_rec(header, body))
    records.extend([
        _track("demo1", 1, 880, 700, 1280, 700, 10, "SIG_BROKEN"),
        _track("demo2", 1, 1280, 700, 1280, 600, 10, "SIG_BROKEN"),
    ])
    with TemporaryDirectory() as temp:
        _write_project(Path(temp), "dfm_traps", {"PCB1": records}, {"b1": "DfmTrapBoard"})
        return call_tool(2, "audit_board", project_path=temp, order_config=order)


def main() -> None:
    fixtures = ROOT / "fixtures"
    order = json.loads((fixtures / "order_dfm_trap.json").read_text(encoding="utf-8"))
    original = fixtures / "fixture6_dfm_geometry_traps"
    audit = call_tool(1, "audit_board", project_path=str(original), order_config=order)
    if audit["exit_code"] != 2 or audit["readonly_sha256_verified"] is not True:
        raise SystemExit("Unexpected audit outcome or source change. Review fixture 6.")
    dfm = audit["pcb_dfm"]
    expected = {
        "DFM-01": "FAIL", "DFM-02": "FAIL", "DFM-03": "FAIL",
        "DFM-04": "FAIL", "DFM-05": "PASS",
    }
    if {c["rule_id"]: c["status"] for c in dfm["checks"]} != expected:
        raise SystemExit("DFM results changed. Review the annotations before publishing.")
    revised = comparison_board(original, order)
    if revised["readonly_sha256_verified"] is not True or revised["pcb_dfm"] is None:
        raise SystemExit("Comparison board audit failed.")
    after = revised["pcb_dfm"]
    states = {c["rule_id"]: c["status"] for c in after["checks"]}
    if states != {key: "WARN" if key == "DFM-04" else "PASS" for key in expected}:
        raise SystemExit(f"Comparison results changed. Review the annotations. {states}")
    diff = call_tool(3, "diff_gate_reports", before_report=audit, after_report=revised)
    if (diff["verdict"] != "improved_still_blocked" or revised["exit_code"] != 2
            or revised["fab_gates"]["free_pcb_coupon_2026"]["status"] != "needs_review"
            or {a["rule_code"] for a in revised["agent_actions"]} != {
                "SINGLE_PAD_FLOATING_NET", "EMPTY_INNER_COPPER_LAYER", "DIFF_FEE_PENDING_QUOTE"
            }):
        raise SystemExit("Review the remaining actions before updating the replay.")
    bom = swap_examples(fixtures)
    print(diff["verdict_reason"])
    catalog = verify_snapshot_matches_seed(
        ROOT / "data/catalog_seed_cn.json", ROOT / "src/jlc_fabgate/data/catalog_snapshot.sqlite"
    )
    if not catalog["ok"]:
        raise SystemExit(catalog["errors"])

    suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"))
    result = unittest.TextTestRunner().run(suite)
    if not result.wasSuccessful() or result.skipped or not result.testsRun:
        raise SystemExit("Incomplete test run, keeping previous snapshot.")

    # Only export public fixture data. Never embed local paths or third-party boards.
    data = {
        "version": audit["version"],
        "catalog": catalog["db_part_count"],
        "tests": result.testsRun,
        "tools": [tool["name"] for tool in TOOL_SCHEMAS],
        "dfm": dfm,
        "revised": after,
        "comparison": diff,
        "replay": {"order": order, "before": audit_excerpt(audit), "after": audit_excerpt(revised)},
        "bom": bom,
    }
    encoded = json.dumps(data, ensure_ascii=False, indent=2)
    if "project_root" in encoded or json.dumps(str(ROOT))[1:-1] in encoded:
        raise SystemExit("Refusing to embed local paths in the showcase.")
    output = ROOT / "docs/showcase/evidence.js"
    output.write_text(
        "// Generated by scripts/refresh_showcase.py. Do not edit.\n"
        "const evidence = " + encoded + ";\n",
        encoding="utf-8", newline="\n",
    )
    print(f"Updated {output.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
