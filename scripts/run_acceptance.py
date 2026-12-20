"""Per-gate machine-checkable acceptance runner for JLC FabGate v4.1 (G1-G5).

Unlike an all-in-one boolean summary, each gate executes its own unittest modules,
checks its own concrete evidence on disk (including real-board identity, dimensions,
readonly SHA-256, and DFM status for every configured board), reports median/P95
query latency statistics across 500 batches after warmup, and marks any missing
real boards or manual evidence explicitly as `partial` rather than `true`.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import sqlite3
import statistics
import sys
import time
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from jlc_fabgate.audit import audit_board
from jlc_fabgate.catalog import OfflineCatalog

CATALOG_DB = ROOT / "data" / "catalog_snapshot.sqlite"
CATALOG_SEED = ROOT / "data" / "catalog_seed_cn.json"
DEFAULT_ORDER = ROOT / "fixtures" / "order_eco.json"
NE555_LCSCS = ["C14663", "C21190", "C2146", "C22775", "C2286", "C25804", "C31850", "C57112", "C72475", "C7593"]


def _run_modules(modules: list[str]) -> dict[str, Any]:
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    for mod in modules:
        suite.addTests(loader.discover(str(ROOT / "tests"), pattern=mod))
    stream = io.StringIO()
    result = unittest.TextTestRunner(stream=stream, verbosity=1).run(suite)
    return {
        "modules": modules,
        "tests_run": result.testsRun,
        "failures": len(result.failures),
        "errors": len(result.errors),
        "passed": result.wasSuccessful(),
        "output": stream.getvalue().strip() if not result.wasSuccessful() else "",
    }


def _catalog_stats_and_benchmark() -> dict[str, Any]:
    size_bytes = CATALOG_DB.stat().st_size if CATALOG_DB.exists() else 0
    seed_bytes = CATALOG_SEED.read_bytes() if CATALOG_SEED.exists() else b""
    seed_sha256 = hashlib.sha256(seed_bytes).hexdigest() if seed_bytes else ""
    seed_data = json.loads(seed_bytes.decode("utf-8")) if seed_bytes else {"parts": []}
    seed_parts = seed_data.get("parts") or []
    pending_login = sorted(p["lcsc"] for p in seed_parts if p.get("cn_verified_status") == "pending_login")
    pending_source = sorted(
        p["lcsc"]
        for p in seed_parts
        if p.get("cn_verified_status") == "pending_source"
        or (p.get("cn_verified_status") == "verified" and not str(p.get("source_url") or "").strip())
    )

    conn = sqlite3.connect(CATALOG_DB)
    try:
        integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        row = conn.execute(
            "SELECT part_count, basic_count, extended_count, built_at, source_sha256 FROM catalog_meta LIMIT 1"
        ).fetchone()
    finally:
        conn.close()

    meta = (
        {
            "part_count": int(row[0]),
            "basic_count": int(row[1]),
            "extended_count": int(row[2]),
            "built_at": str(row[3]),
            "source_sha256": str(row[4]),
            "seed_sha256_matches": bool(seed_sha256 and str(row[4]) == seed_sha256),
            "seed_part_count": len(seed_parts),
            "pending_login_count": len(pending_login),
            "pending_login_parts": pending_login,
            "pending_source_count": len(pending_source),
            "pending_source_parts": pending_source,
            "size_bytes": size_bytes,
            "integrity_check": integrity,
        }
        if row
        else {
            "part_count": 0,
            "basic_count": 0,
            "extended_count": 0,
            "built_at": "",
            "source_sha256": "",
            "seed_sha256_matches": False,
            "seed_part_count": len(seed_parts),
            "pending_login_count": len(pending_login),
            "pending_login_parts": pending_login,
            "pending_source_count": len(pending_source),
            "pending_source_parts": pending_source,
            "size_bytes": size_bytes,
            "integrity_check": integrity,
        }
    )

    # Warmup 10 batches, then measure 500 consecutive 10-part lookup batches on one connection.
    warmup_batches = 10
    total_batches = 500
    latencies_ms: list[float] = []
    hits = 0
    with OfflineCatalog(CATALOG_DB) as cat:
        for _ in range(warmup_batches):
            [cat.get_part(lcsc) for lcsc in NE555_LCSCS]
        for _ in range(total_batches):
            t0 = time.perf_counter()
            found = [cat.get_part(lcsc) for lcsc in NE555_LCSCS]
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            hits = sum(1 for item in found if item is not None)

    latencies_ms.sort()
    p95_idx = min(len(latencies_ms) - 1, int(0.95 * len(latencies_ms)))
    meta["lookup_10_parts_bench"] = {
        "method": "single_connection_get_part_x10",
        "warmup_batches": warmup_batches,
        "total_batches": total_batches,
        "hits_per_batch": hits,
        "median_ms": round(statistics.median(latencies_ms), 3),
        "p95_ms": round(latencies_ms[p95_idx], 3),
        "max_ms": round(latencies_ms[-1], 3),
        "under_1ms_batches": sum(1 for x in latencies_ms if x < 1.0),
    }
    return meta


def _discover_real_boards(simulate_missing: bool = False) -> list[dict[str, Any]]:
    home = Path.home()
    specs = [
        {
            "name": "NE555 呼吸灯 (CLI)",
            "path": os.environ.get("JLC_FABGATE_NE555_DIR") or str(home / "Documents" / "LCEDA-Pro" / "projects" / "NE555 呼吸灯 (CLI)"),
            "board_id": None,
            "expected_layers": 2,
            "expected_width_mm": 40.64,
            "expected_height_mm": 30.48,
            "size_tol_mm": 0.03,
            "expected_dfm_statuses": ("PASS",),
        },
        {
            "name": "prompt-badge-4layer",
            "path": os.environ.get("JLC_FABGATE_PROMPT_BADGE_DIR") or "",
            "board_id": None,
            "expected_layers": 4,
            "expected_width_mm": 96.52,
            "expected_height_mm": 49.53,
            "size_tol_mm": 0.10,
            "expected_dfm_statuses": ("PASS", "WARN"),
        },
        {
            "name": "RA6E2-eprj3",
            "path": os.environ.get("JLC_FABGATE_RA6E2_DIR") or "",
            "board_id": "PCB1",
            "expected_layers": 2,
            "expected_width_mm": 53.34,
            "expected_height_mm": 22.86,
            "size_tol_mm": 0.10,
            "expected_dfm_statuses": ("PASS", "WARN"),
        },
    ]
    if simulate_missing:
        specs[1]["path"] = str(ROOT / "__missing_simulated_board__")
    results: list[dict[str, Any]] = []
    order = json.loads(DEFAULT_ORDER.read_text(encoding="utf-8"))
    for spec in specs:
        name = spec["name"]
        raw_path = spec["path"]
        path = Path(raw_path) if raw_path else None
        if not path or not path.exists():
            results.append({"name": name, "status": "missing", "board_status": "missing", "path": raw_path or None})
            continue
        res = audit_board(path, order_config=order, board_id=spec["board_id"])
        insp = res.get("inspection") or {}
        geom = insp.get("geometry") or {}
        layers = insp.get("layers") or {}
        width_mm = geom.get("width_mm")
        height_mm = geom.get("height_mm")
        eff_layers = layers.get("effective_copper_count")
        readonly_ok = res.get("readonly_sha256_verified") is True
        parse_ok = res["exit_code"] != 3 and insp.get("status") != "error"
        identity_ok = (
            isinstance(width_mm, (int, float))
            and isinstance(height_mm, (int, float))
            and abs(float(width_mm) - spec["expected_width_mm"]) <= spec["size_tol_mm"]
            and abs(float(height_mm) - spec["expected_height_mm"]) <= spec["size_tol_mm"]
            and eff_layers == spec["expected_layers"]
        )
        dfm_obj = res.get("pcb_dfm") or {}
        dfm_status = dfm_obj.get("status")
        dfm_summary = dfm_obj.get("summary") or {}
        dfm_fail_count = int(dfm_summary["fail_count"]) if "fail_count" in dfm_summary else None
        dfm_warn_count = int(dfm_summary["warn_count"]) if "warn_count" in dfm_summary else None
        allowed_dfm_statuses = spec["expected_dfm_statuses"]
        dfm_ok = dfm_status in allowed_dfm_statuses and dfm_fail_count == 0
        if not parse_ok:
            board_status = "parse_error"
        elif not readonly_ok:
            board_status = "readonly_violation"
        elif not identity_ok:
            board_status = "identity_mismatch"
        elif not dfm_ok:
            board_status = "dfm_failed"
        else:
            board_status = "passed"
        results.append(
            {
                "name": name,
                "status": "audited",
                "board_status": board_status,
                "exit_code": res["exit_code"],
                "parse_ok": parse_ok,
                "identity_ok": identity_ok,
                "dfm_ok": dfm_ok,
                "readonly_sha256_verified": res.get("readonly_sha256_verified"),
                "readonly_sha256": res.get("readonly_sha256"),
                "effective_copper_layers": eff_layers,
                "width_mm": width_mm,
                "height_mm": height_mm,
                "smd_unique_parts": ((res.get("bom_cost") or {}).get("summary") or {}).get("smd_unique_parts"),
                "smd_unknown_parts": ((res.get("bom_cost") or {}).get("summary") or {}).get("smd_unknown_parts"),
                "dfm_status": dfm_status,
                "expected_dfm_statuses": list(allowed_dfm_statuses),
                "dfm_warn_count": dfm_warn_count,
                "dfm_fail_count": dfm_fail_count,
                "dfm_summary": dfm_obj.get("summary"),
            }
        )
    return results


def _gate_status(auto_ok: bool, missing_items: list[str]) -> str:
    if not auto_ok:
        return "fail"
    return "partial" if missing_items else "pass"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="JLC FabGate v4.1 per-gate acceptance runner (G1-G5)")
    parser.add_argument(
        "--simulate-missing-board",
        action="store_true",
        help="Simulate a missing real board path to verify gap reporting.",
    )
    args = parser.parse_args(argv)

    print("=== JLC FabGate v4.1 分项独立机检验收 (G1–G5) ===")
    g1_tests = _run_modules(["test_parser.py", "test_fixtures_e2e.py"])
    g2_tests = _run_modules(["test_fab_gates.py", "test_fixtures_e2e.py"])
    g3_tests = _run_modules(["test_cost.py", "test_catalog_swaps.py"])
    g4_tests = _run_modules(["test_dfm.py", "test_fixtures_e2e.py"])
    g5_tests = _run_modules(["test_guardrails.py", "test_mcp.py"])

    cat = _catalog_stats_and_benchmark()
    real_boards = _discover_real_boards(simulate_missing=args.simulate_missing_board)
    audited_boards = [b for b in real_boards if b["status"] == "audited"]
    missing_boards = [b["name"] for b in real_boards if b["status"] != "audited"]

    g1_auto_ok = g1_tests["passed"] and all(
        b["readonly_sha256_verified"] is True and b["parse_ok"] and b["identity_ok"] for b in audited_boards
    )
    g2_auto_ok = g2_tests["passed"]
    g3_auto_ok = (
        g3_tests["passed"]
        and cat["integrity_check"] == "ok"
        and cat["part_count"] >= 488
        and cat["part_count"] == cat["seed_part_count"]
        and cat["seed_sha256_matches"] is True
        and cat["size_bytes"] < 500 * 1024
        and cat["lookup_10_parts_bench"]["hits_per_batch"] == len(NE555_LCSCS)
    )
    g4_auto_ok = g4_tests["passed"] and all(b["dfm_ok"] for b in audited_boards)
    g5_auto_ok = g5_tests["passed"]

    g1_missing = [f"未配置或未找到本地真实工程复核路径：{name}" for name in missing_boards]
    g2_missing = ["尚未在线核验嘉立创官网现行免费券/SMT 最新政策条款与图片表规则"]
    g3_missing = ["嘉立创国内 SMT 官网脱敏实单报价截图（含差价费明细）待人工补录"]
    if cat["pending_login_count"] > 0:
        g3_missing.append(f"{cat['pending_login_count']} 颗料号标记为 pending_login，待登录 jlc-smt.com 复核")
    if cat["pending_source_count"] > 0:
        g3_missing.append(f"{cat['pending_source_count']} 颗料号缺少 source_url（{', '.join(cat['pending_source_parts'])}），待补录来源")
    if cat["lookup_10_parts_bench"]["p95_ms"] >= 1.0:
        g3_missing.append(
            f"10 料逐条查询 P95={cat['lookup_10_parts_bench']['p95_ms']} ms（中位数 {cat['lookup_10_parts_bench']['median_ms']} ms），未满足 P95 < 1 ms"
        )
    g4_missing = [f"未配置或未找到本地真实工程 v4.1 DFM 复测路径：{name}" for name in missing_boards]
    g4_missing.append("跨网短路（同层异网铜距/重叠）未纳入 v4.1 DFM-01–DFM-04 检查范围")
    g5_missing = [
        "150 秒 1080p 中文字幕演示视频与真实 AI 客户端连续修板录屏待人工补录",
        "立创开源平台活动页正式提交选题待完成",
    ]

    all_auto_passed = g1_auto_ok and g2_auto_ok and g3_auto_ok and g4_auto_ok and g5_auto_ok
    gates = {
        "G1_parser_and_readonly": {
            "status": _gate_status(g1_auto_ok, g1_missing),
            "automated_passed": g1_auto_ok,
            "tests": g1_tests,
            "real_boards_audited": len(audited_boards),
            "real_boards_target": len(real_boards),
            "missing_evidence": g1_missing,
        },
        "G2_fab_gates_2026": {
            "status": _gate_status(g2_auto_ok, g2_missing),
            "automated_passed": g2_auto_ok,
            "tests": g2_tests,
            "missing_evidence": g2_missing,
        },
        "G3_catalog_300plus_and_integer_fen_cost": {
            "status": _gate_status(g3_auto_ok, g3_missing),
            "automated_passed": g3_auto_ok,
            "tests": g3_tests,
            "catalog_snapshot": cat,
            "missing_evidence": g3_missing,
        },
        "G4_pcb_physical_dfm_engine": {
            "status": _gate_status(g4_auto_ok, g4_missing),
            "automated_passed": g4_auto_ok,
            "tests": g4_tests,
            "missing_evidence": g4_missing,
        },
        "G5_guardrails_cli_mcp6_and_agent_actions": {
            "status": _gate_status(g5_auto_ok, g5_missing),
            "automated_passed": g5_auto_ok,
            "tests": g5_tests,
            "missing_evidence": g5_missing,
        },
    }

    summary = {
        "all_automated_checks_passed": all_auto_passed,
        "full_acceptance_status": "pass" if all(g["status"] == "pass" for g in gates.values()) else ("partial" if all_auto_passed else "fail"),
        "real_boards": real_boards,
        "gates": gates,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if all_auto_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
