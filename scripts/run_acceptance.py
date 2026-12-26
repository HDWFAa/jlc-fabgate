"""Per-gate machine-checkable acceptance runner for JLC FabGate (software v1.1.0, rules 2026-cn-v4.1).

Key guarantees:
- Each gate (G1-G5) runs its own unittest modules, and `test_summary.unique_tests_total`
  reports the deduplicated total without double-counting shared modules (`test_fixtures_e2e.py`).
- Opens `src/jlc_fabgate/data/catalog_snapshot.sqlite` strictly read-only (`mode=ro`, `uri=True`), fails clearly
  if the snapshot is missing, verifies LF SHA-256 and row-by-row parity against `catalog_seed_cn.json`,
  and accumulates `total_hits / expected_total_hits` across all 500 benchmark batches.
- Checks real boards with a unified `0.03 mm` dimension tolerance plus `selected_board` identity
  (`project_name`, `pcb_title`, `pcb_file`, effective copper layers) and distinguishes
  `DFM PASS`, `DFM WARN（待人工复核，无 P0 阻断）`,
  `DFM FAIL-CLOSED（已知曲线铺铜边界 POUR_GEOMETRY_UNKNOWN，无其他阻断）`, and
  `DFM FAIL（含阻断或未知几何）`.
- Marks any missing real boards, manual evidence, or remaining uncovered checks (`pour_to_other_net_clearance`,
  `solder_mask_bridge`, `silkscreen_over_pad`) explicitly as `partial` rather than `pass`.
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

from build_catalog_snapshot import verify_snapshot_matches_seed
from jlc_fabgate import __version__
from jlc_fabgate.audit import audit_board
from jlc_fabgate.catalog import OfflineCatalog

CATALOG_DB = ROOT / "src" / "jlc_fabgate" / "data" / "catalog_snapshot.sqlite"
CATALOG_SEED = ROOT / "data" / "catalog_seed_cn.json"
DEFAULT_ORDER = ROOT / "fixtures" / "order_eco.json"
NE555_LCSCS = ["C14663", "C21190", "C2146", "C22775", "C2286", "C25804", "C31850", "C57112", "C72475", "C7593"]
UNIFIED_SIZE_TOL_MM = 0.03

CLI_EXIT_CODE_SEMANTICS = {
    "0": "确定性通过（允许 DFM WARN / P3 提示；仍须执行原生 DRC）",
    "2": "存在待确认/未知项或 DFM FAIL 阻断（含多板待选、未知料号、缺失差价费、POUR_GEOMETRY_UNKNOWN、CROSS_NET_SHORT / CROSS_NET_CLEARANCE_FAIL）",
    "3": "输入路径/参数/JSON 配置错误或源码行损坏",
}


def _collect_test_ids(suite: unittest.TestSuite) -> list[str]:
    ids: list[str] = []
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            ids.extend(_collect_test_ids(item))
        else:
            ids.append(item.id())
    return ids


def _run_modules(modules: list[str]) -> dict[str, Any]:
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    for mod in modules:
        suite.addTests(loader.discover(str(ROOT / "tests"), pattern=mod))
    test_ids = _collect_test_ids(suite)
    stream = io.StringIO()
    result = unittest.TextTestRunner(stream=stream, verbosity=1).run(suite)
    return {
        "modules": modules,
        "tests_run": result.testsRun,
        "test_ids": test_ids,
        "failures": len(result.failures),
        "errors": len(result.errors),
        "passed": result.wasSuccessful(),
        "output": stream.getvalue().strip() if not result.wasSuccessful() else "",
    }


def _catalog_stats_and_benchmark(
    db_path: Path | None = None,
    seed_path: Path | None = None,
) -> dict[str, Any]:
    target_db = db_path or CATALOG_DB
    target_seed = seed_path or CATALOG_SEED

    size_bytes = target_db.stat().st_size if target_db.exists() else 0
    raw_seed_bytes = target_seed.read_bytes() if target_seed.exists() else b""
    seed_has_crlf = b"\r\n" in raw_seed_bytes
    lf_seed_bytes = raw_seed_bytes.replace(b"\r\n", b"\n")
    seed_sha256 = hashlib.sha256(lf_seed_bytes).hexdigest() if lf_seed_bytes else ""
    seed_data = json.loads(lf_seed_bytes.decode("utf-8")) if lf_seed_bytes else {"parts": []}
    seed_parts = seed_data.get("parts") or []
    pending_login = sorted(p["lcsc"] for p in seed_parts if p.get("cn_verified_status") == "pending_login")
    pending_source = sorted(
        p["lcsc"]
        for p in seed_parts
        if p.get("cn_verified_status") == "pending_source"
        or (p.get("cn_verified_status") == "verified" and not str(p.get("source_url") or "").strip())
    )

    verify = verify_snapshot_matches_seed(target_seed, target_db, require_lf_on_disk=True)

    if not target_db.exists():
        return {
            "db_exists": False,
            "readonly_mode": "mode=ro",
            "part_count": 0,
            "basic_count": 0,
            "extended_count": 0,
            "built_at": "",
            "source_sha256": "",
            "expected_seed_lf_sha256": seed_sha256,
            "seed_has_crlf": seed_has_crlf,
            "seed_sha256_matches": False,
            "db_seed_exact_match": False,
            "db_seed_mismatch_count": len(seed_parts),
            "db_seed_errors": verify.get("errors", []),
            "seed_part_count": len(seed_parts),
            "pending_login_count": len(pending_login),
            "pending_login_parts": pending_login,
            "pending_source_count": len(pending_source),
            "pending_source_parts": pending_source,
            "size_bytes": 0,
            "integrity_check": "missing_database",
            "lookup_10_parts_bench": {
                "method": "single_connection_get_part_x10",
                "warmup_batches": 0,
                "total_batches": 0,
                "total_hits": 0,
                "expected_total_hits": 0,
                "all_batches_hit": False,
                "median_ms": None,
                "p95_ms": None,
                "max_ms": None,
                "under_1ms_batches": 0,
            },
        }

    # Strictly read-only URI connection (`mode=ro`, `uri=True`).
    uri = f"{target_db.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        row = conn.execute(
            "SELECT part_count, basic_count, extended_count, built_at, source_sha256 FROM catalog_meta LIMIT 1"
        ).fetchone()
        meta_kv = {str(k): str(v) for k, v in conn.execute("SELECT key, value FROM metadata").fetchall()}
    finally:
        conn.close()

    meta: dict[str, Any] = {
        "db_exists": True,
        "readonly_mode": "mode=ro",
        "part_count": int(row[0]) if row else 0,
        "basic_count": int(row[1]) if row else 0,
        "extended_count": int(row[2]) if row else 0,
        "verified_count": int(meta_kv.get("verified_count", 0)),
        "legacy_untagged_count": int(meta_kv.get("legacy_untagged_count", 0)),
        "fresh_verified_count": int(meta_kv.get("fresh_verified_count", 0)),
        "stale_crawl_count": int(meta_kv.get("stale_crawl_count", 0)),
        "unknown_crawl_count": int(meta_kv.get("unknown_crawl_count", 0)),
        "freshness_untagged_count": int(meta_kv.get("freshness_untagged_count", 0)),
        "built_at": str(row[3]) if row else "",
        "source_sha256": str(row[4]) if row else "",
        "expected_seed_lf_sha256": seed_sha256,
        "seed_has_crlf": seed_has_crlf,
        "seed_sha256_matches": bool(seed_sha256 and row and str(row[4]) == seed_sha256),
        "db_seed_exact_match": bool(verify.get("ok")),
        "db_seed_mismatch_count": int(verify.get("mismatch_count", 0)),
        "db_seed_mismatch_sample": verify.get("mismatch_sample", []),
        "db_seed_errors": verify.get("errors", []),
        "seed_part_count": len(seed_parts),
        "pending_login_count": len(pending_login),
        "pending_login_parts": pending_login,
        "pending_source_count": len(pending_source),
        "pending_source_parts": pending_source,
        "size_bytes": size_bytes,
        "integrity_check": integrity,
    }

    # Warmup 10 batches, then measure 500 consecutive 10-part lookup batches on one read-only connection.
    warmup_batches = 10
    total_batches = 500
    latencies_ms: list[float] = []
    total_hits = 0
    min_batch_hits = len(NE555_LCSCS)
    with OfflineCatalog(target_db) as cat:
        for _ in range(warmup_batches):
            [cat.get_part(lcsc) for lcsc in NE555_LCSCS]
        for _ in range(total_batches):
            t0 = time.perf_counter()
            found = [cat.get_part(lcsc) for lcsc in NE555_LCSCS]
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            batch_hits = sum(1 for item in found if item is not None)
            total_hits += batch_hits
            if batch_hits < min_batch_hits:
                min_batch_hits = batch_hits

    expected_total_hits = total_batches * len(NE555_LCSCS)
    latencies_ms.sort()
    p95_idx = min(len(latencies_ms) - 1, int(0.95 * len(latencies_ms)))
    meta["lookup_10_parts_bench"] = {
        "method": "single_connection_get_part_x10",
        "warmup_batches": warmup_batches,
        "total_batches": total_batches,
        "total_hits": total_hits,
        "expected_total_hits": expected_total_hits,
        "hits_per_batch_min": min_batch_hits,
        "all_batches_hit": total_hits == expected_total_hits,
        "median_ms": round(statistics.median(latencies_ms), 3),
        "p95_ms": round(latencies_ms[p95_idx], 3),
        "max_ms": round(latencies_ms[-1], 3),
        "under_1ms_batches": sum(1 for x in latencies_ms if x < 1.0),
    }
    return meta


def _classify_dfm_outcome(
    dfm_obj: dict[str, Any],
    allowed_dfm_statuses: tuple[str, ...],
    *,
    allow_known_pour_limit: bool = False,
) -> dict[str, Any]:
    """Classify a board's DFM result while keeping curve-pour fail-closed strictly separate from true failures."""
    dfm_status = dfm_obj.get("status")
    dfm_summary = dfm_obj.get("summary") or {}
    dfm_fail_count = int(dfm_summary["fail_count"]) if "fail_count" in dfm_summary else None
    dfm_warn_count = int(dfm_summary["warn_count"]) if "warn_count" in dfm_summary else None
    checks = dfm_obj.get("checks") or []
    fail_findings = [
        f
        for chk in checks
        for f in (chk.get("findings") or [])
        if f.get("severity") == "fail"
    ]
    fail_codes = {str(f.get("code") or "") for f in fail_findings}
    pour_unknown_nets = sorted(
        {str(f.get("target") or "") for f in fail_findings if f.get("code") == "POUR_GEOMETRY_UNKNOWN" and f.get("target")}
    )
    failed_checks_without_findings = [
        chk.get("rule_id")
        for chk in checks
        if chk.get("status") == "FAIL"
        and not any(f.get("severity") == "fail" for f in (chk.get("findings") or []))
    ]
    is_known_pour_limit = (
        allow_known_pour_limit
        and dfm_status == "FAIL"
        and bool(dfm_fail_count is not None and dfm_fail_count > 0)
        and not failed_checks_without_findings
        and fail_codes == {"POUR_GEOMETRY_UNKNOWN"}
    )

    if dfm_status == "PASS" and dfm_fail_count == 0 and dfm_warn_count == 0:
        dfm_outcome = "DFM PASS"
        dfm_ok = dfm_status in allowed_dfm_statuses
    elif dfm_status == "WARN" and dfm_fail_count == 0:
        dfm_outcome = "DFM WARN（待人工复核，无 P0 阻断）"
        dfm_ok = dfm_status in allowed_dfm_statuses
    elif is_known_pour_limit:
        dfm_outcome = "DFM FAIL-CLOSED（已知曲线铺铜边界 POUR_GEOMETRY_UNKNOWN，无其他阻断）"
        dfm_ok = True
    else:
        dfm_outcome = "DFM FAIL（含阻断或未知几何）"
        dfm_ok = False

    return {
        "dfm_status": dfm_status,
        "dfm_fail_count": dfm_fail_count,
        "dfm_warn_count": dfm_warn_count,
        "dfm_fail_codes": sorted(fail_codes),
        "pour_unknown_nets": pour_unknown_nets,
        "is_known_pour_limit": is_known_pour_limit,
        "dfm_outcome": dfm_outcome,
        "dfm_ok": dfm_ok,
    }


def _discover_real_boards(simulate_missing: bool = False) -> list[dict[str, Any]]:
    home = Path.home()
    specs = [
        {
            "name": "NE555 呼吸灯 (CLI)",
            "path": os.environ.get("JLC_FABGATE_NE555_DIR") or str(home / "Documents" / "LCEDA-Pro" / "projects" / "NE555 呼吸灯 (CLI)"),
            "board_id": None,
            "expected_project_name": "NE555 呼吸灯 (CLI)",
            "expected_pcb_title": "PCB1",
            "expected_pcb_file": "pcb/PCB1.epcb2",
            "expected_layers": 2,
            "expected_width_mm": 40.64,
            "expected_height_mm": 30.48,
            "size_tol_mm": UNIFIED_SIZE_TOL_MM,
            "expected_dfm_statuses": ("PASS",),
            "allow_known_pour_limit": False,
        },
        {
            "name": "prompt-badge-4layer",
            "path": os.environ.get("JLC_FABGATE_PROMPT_BADGE_DIR") or "",
            "board_id": None,
            "expected_project_name": "prompt-badge-4layer",
            "expected_pcb_title": "PCB1",
            "expected_pcb_file": "pcb/PCB1.epcb2",
            "expected_layers": 4,
            "expected_width_mm": 96.52,
            "expected_height_mm": 49.53,
            "size_tol_mm": UNIFIED_SIZE_TOL_MM,
            "expected_dfm_statuses": ("PASS", "WARN"),
            "allow_known_pour_limit": False,
        },
        {
            "name": "RA6E2-eprj3",
            "path": os.environ.get("JLC_FABGATE_RA6E2_DIR") or "",
            "board_id": "PCB1",
            "expected_project_name": "RA6E2",
            "expected_pcb_title": "PCB1",
            "expected_pcb_file": "pcb/PCB1.epcb2",
            "expected_layers": 2,
            "expected_width_mm": 53.34,
            "expected_height_mm": 22.86,
            "size_tol_mm": UNIFIED_SIZE_TOL_MM,
            "expected_dfm_statuses": ("PASS", "WARN"),
            "allow_known_pour_limit": False,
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
        sb = insp.get("selected_board") or {}
        geom = insp.get("geometry") or {}
        layers = insp.get("layers") or {}
        width_mm = geom.get("width_mm")
        height_mm = geom.get("height_mm")
        eff_layers = layers.get("effective_copper_count")
        proj_name = insp.get("project_name")
        pcb_title = sb.get("pcb_title")
        pcb_file = sb.get("pcb_file")

        readonly_ok = res.get("readonly_sha256_verified") is True
        parse_ok = res["exit_code"] != 3 and insp.get("status") != "error"
        size_ok = (
            isinstance(width_mm, (int, float))
            and isinstance(height_mm, (int, float))
            and abs(float(width_mm) - spec["expected_width_mm"]) <= spec["size_tol_mm"]
            and abs(float(height_mm) - spec["expected_height_mm"]) <= spec["size_tol_mm"]
        )
        layers_ok = eff_layers == spec["expected_layers"]
        board_id_ok = (
            proj_name == spec["expected_project_name"]
            and pcb_title == spec["expected_pcb_title"]
            and pcb_file == spec["expected_pcb_file"]
        )
        identity_ok = size_ok and layers_ok and board_id_ok

        dfm_obj = res.get("pcb_dfm") or {}
        allowed_dfm_statuses = spec["expected_dfm_statuses"]
        dfm_cls = _classify_dfm_outcome(
            dfm_obj,
            allowed_dfm_statuses,
            allow_known_pour_limit=bool(spec.get("allow_known_pour_limit")),
        )
        dfm_status = dfm_cls["dfm_status"]
        dfm_fail_count = dfm_cls["dfm_fail_count"]
        dfm_warn_count = dfm_cls["dfm_warn_count"]
        dfm_outcome = dfm_cls["dfm_outcome"]
        dfm_ok = dfm_cls["dfm_ok"]

        if not parse_ok:
            board_status = "parse_error"
        elif not readonly_ok:
            board_status = "readonly_violation"
        elif not identity_ok:
            board_status = "identity_mismatch"
        elif not dfm_ok:
            board_status = "dfm_failed"
        elif dfm_cls["is_known_pour_limit"]:
            board_status = "fail_closed_known_pour_limit"
        elif dfm_status == "WARN":
            board_status = "passed_with_warn"
        else:
            board_status = "passed"

        results.append(
            {
                "name": name,
                "status": "audited",
                "board_status": board_status,
                "exit_code": res["exit_code"],
                "exit_code_meaning": CLI_EXIT_CODE_SEMANTICS.get(str(res["exit_code"]), "other"),
                "parse_ok": parse_ok,
                "identity_ok": identity_ok,
                "identity_checks": {
                    "size_tol_mm": spec["size_tol_mm"],
                    "size_ok": size_ok,
                    "layers_ok": layers_ok,
                    "selected_board_ok": board_id_ok,
                },
                "selected_board": sb,
                "project_name": proj_name,
                "dfm_ok": dfm_ok,
                "dfm_status": dfm_status,
                "dfm_outcome": dfm_outcome,
                "dfm_fail_codes": dfm_cls["dfm_fail_codes"],
                "pour_unknown_nets": dfm_cls["pour_unknown_nets"],
                "expected_dfm_statuses": list(allowed_dfm_statuses),
                "dfm_warn_count": dfm_warn_count,
                "dfm_fail_count": dfm_fail_count,
                "readonly_sha256_verified": res.get("readonly_sha256_verified"),
                "readonly_sha256": res.get("readonly_sha256"),
                "effective_copper_layers": eff_layers,
                "width_mm": width_mm,
                "height_mm": height_mm,
                "smd_unique_parts": ((res.get("bom_cost") or {}).get("summary") or {}).get("smd_unique_parts"),
                "smd_unknown_parts": ((res.get("bom_cost") or {}).get("summary") or {}).get("smd_unknown_parts"),
                "dfm_summary": dfm_obj.get("summary"),
            }
        )
    return results


def _gate_status(auto_ok: bool, missing_items: list[str]) -> str:
    if not auto_ok:
        return "fail"
    return "partial" if missing_items else "pass"


def _strip_test_ids(block: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in block.items() if k != "test_ids"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="JLC FabGate per-gate acceptance runner (G1-G5)")
    parser.add_argument(
        "--simulate-missing-board",
        action="store_true",
        help="Simulate a missing real board path to verify gap reporting.",
    )
    args = parser.parse_args(argv)

    print(f"=== JLC FabGate v{__version__}（规则 2026-cn-v4.1）分项独立机检验收 (G1–G5) ===")
    g1_tests = _run_modules(["test_parser.py", "test_m2_fix1_contracts.py", "test_fixtures_e2e.py"])
    g2_tests = _run_modules(
        ["test_fab_gates.py", "test_order_config_validation.py", "test_policy.py", "test_fixtures_e2e.py"]
    )
    g3_tests = _run_modules(
        ["test_cost.py", "test_catalog_swaps.py", "test_packaging_and_cost_confidence.py", "test_m1_fix2_invariants.py"]
    )
    g4_tests = _run_modules(
        [
            "test_dfm.py",
            "test_dfm_v5.py",
            "test_dfm_track_boundary.py",
            "test_dfm_pour_and_arc_strict.py",
            "test_m1_fix3_geometry.py",
            "test_fixtures_e2e.py",
        ]
    )
    g5_tests = _run_modules(
        [
            "test_guardrails.py",
            "test_mcp.py",
            "test_eval_harness.py",
            "test_diff_identity_context.py",
            "test_m1_fix4_diff_policy.py",
            "test_cli_errors.py",
            "test_jlc_dfm_report.py",
            "test_m2_fix1b_contracts.py",
            "test_m2_fix2_diff_integrity.py",
            "test_m2_fix3a_contracts.py",
            "test_m2_fix4_r2_closure.py",
        ]
    )

    gate_test_blocks = [g1_tests, g2_tests, g3_tests, g4_tests, g5_tests]
    unique_test_ids: set[str] = set()
    module_gate_count: dict[str, int] = {}
    for blk in gate_test_blocks:
        unique_test_ids.update(blk["test_ids"])
        for mod in blk["modules"]:
            module_gate_count[mod] = module_gate_count.get(mod, 0) + 1
    shared_modules = sorted(m for m, cnt in module_gate_count.items() if cnt > 1)
    all_unique_modules = sorted(module_gate_count)
    discovered_test_modules = sorted(p.name for p in (ROOT / "tests").glob("test_*.py") if p.is_file())
    uncovered_test_modules = sorted(set(discovered_test_modules) - set(all_unique_modules))

    cat = _catalog_stats_and_benchmark()
    real_boards = _discover_real_boards(simulate_missing=args.simulate_missing_board)
    audited_boards = [b for b in real_boards if b["status"] == "audited"]
    missing_boards = [b["name"] for b in real_boards if b["status"] != "audited"]
    warn_boards = [b["name"] for b in audited_boards if b["board_status"] == "passed_with_warn"]
    pour_limit_boards = [b["name"] for b in audited_boards if b["board_status"] == "fail_closed_known_pour_limit"]

    g1_auto_ok = g1_tests["passed"] and all(
        b["readonly_sha256_verified"] is True and b["parse_ok"] and b["identity_ok"] for b in audited_boards
    )
    g2_auto_ok = g2_tests["passed"]
    g3_auto_ok = (
        g3_tests["passed"]
        and cat["db_exists"] is True
        and cat["integrity_check"] == "ok"
        and cat["part_count"] >= 1424
        and cat["part_count"] == cat["seed_part_count"]
        and cat["seed_sha256_matches"] is True
        and cat["db_seed_exact_match"] is True
        and cat["size_bytes"] < 500 * 1024
        and cat["lookup_10_parts_bench"]["all_batches_hit"] is True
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
    if cat.get("stale_crawl_count", 0) > 0 or cat.get("unknown_crawl_count", 0) > 0:
        g3_missing.append(
            f"Muse v2 分层披露：fresh_<=6mo 已核验 {cat.get('fresh_verified_count', 0)} 颗；"
            f"stale_or_unknown_crawl {cat.get('stale_crawl_count', 0)} 颗与 unknown_crawl_date {cat.get('unknown_crawl_count', 0)} 颗建议下单前在立创页二次确认"
        )
    bench = cat["lookup_10_parts_bench"]
    if bench["p95_ms"] is not None and bench["p95_ms"] >= 1.0:
        g3_missing.append(
            f"10 料逐条查询本次 P95={bench['p95_ms']} ms（中位数 {bench['median_ms']} ms；Windows 负载下波动可达 1.8–3.9 ms，不承诺稳定 < 1 ms）"
        )
    g4_missing = [f"未配置或未找到本地真实工程 DFM 复测路径：{name}" for name in missing_boards]
    if pour_limit_boards:
        g4_missing.append(
            f"以下板卡含曲线/多子路径铺铜，触发预期 fail-closed（POUR_GEOMETRY_UNKNOWN），待支持曲线铺铜离散化后闭环：{', '.join(pour_limit_boards)}"
        )
    if warn_boards:
        g4_missing.append(f"以下板卡存在 DFM WARN 待人工复核（无 P0 阻断）：{', '.join(warn_boards)}")
    g4_missing.append(
        "DFM-05 已覆盖走线/焊盘/过孔间跨网短路与最小铜距；仍未覆盖铺铜边界对异网间距（pour_to_other_net_clearance）、"
        "阻焊桥（solder_mask_bridge）与丝印压焊盘（silkscreen_over_pad），投板前须运行嘉立创 EDA 原生 DRC"
    )
    g5_missing = [
        "嘉立创官方下单检查 v1.0.5 真实导出失败表样本待实采复验",
        "2–3 名陌生目标用户独立实装试用记录待补录",
        "150 秒 1080p 中文字幕演示视频与真实 AI 客户端连续修板录屏待人工补录",
        "立创开源平台活动页正式提交选题待完成",
    ]

    all_auto_passed = (
        g1_auto_ok and g2_auto_ok and g3_auto_ok and g4_auto_ok and g5_auto_ok and not uncovered_test_modules
    )
    if uncovered_test_modules:
        print(
            f"[ERROR] 发现未纳入 G1–G5 映射的测试模块 ({len(uncovered_test_modules)}): "
            f"{', '.join(uncovered_test_modules)}",
            file=sys.stderr,
        )
    test_summary_note = (
        f"G1/G2/G4 共用 test_fixtures_e2e.py，各门禁 tests_run 不可简单相加；"
        f"请以 unique_tests_total 为去重后的独立单测总数（当前已覆盖全部 {len(discovered_test_modules)} 个已发现测试模块）。"
        if not uncovered_test_modules
        else (
            f"存在未纳入 G1–G5 映射的测试模块：{', '.join(uncovered_test_modules)}，"
            f"已将 all_automated_checks_passed 置为 false；G1/G2/G4 共用 test_fixtures_e2e.py，"
            f"各门禁 tests_run 不可简单相加，请以 unique_tests_total 为去重后的独立单测总数。"
        )
    )
    gates = {
        "G1_parser_and_readonly": {
            "status": _gate_status(g1_auto_ok, g1_missing),
            "automated_passed": g1_auto_ok,
            "tests": _strip_test_ids(g1_tests),
            "real_boards_audited": len(audited_boards),
            "real_boards_target": len(real_boards),
            "size_tol_mm": UNIFIED_SIZE_TOL_MM,
            "missing_evidence": g1_missing,
        },
        "G2_fab_gates_2026": {
            "status": _gate_status(g2_auto_ok, g2_missing),
            "automated_passed": g2_auto_ok,
            "tests": _strip_test_ids(g2_tests),
            "missing_evidence": g2_missing,
        },
        "G3_catalog_300plus_and_integer_fen_cost": {
            "status": _gate_status(g3_auto_ok, g3_missing),
            "automated_passed": g3_auto_ok,
            "tests": _strip_test_ids(g3_tests),
            "catalog_snapshot": cat,
            "missing_evidence": g3_missing,
        },
        "G4_pcb_physical_dfm_engine": {
            "status": _gate_status(g4_auto_ok, g4_missing),
            "automated_passed": g4_auto_ok,
            "tests": _strip_test_ids(g4_tests),
            "missing_evidence": g4_missing,
        },
        "G5_guardrails_cli_mcp6_and_agent_actions": {
            "status": _gate_status(g5_auto_ok, g5_missing),
            "automated_passed": g5_auto_ok,
            "mcp_tool_count": 7,
            "legacy_key_note": "保留 G5_guardrails_cli_mcp6_and_agent_actions 键名以兼容历史脚本；当前实际 MCP 工具数为 7（含 diff_gate_reports）。",
            "tests": _strip_test_ids(g5_tests),
            "missing_evidence": g5_missing,
        },
    }

    summary = {
        "software_version": __version__,
        "rules_version": "2026-cn-v4.1",
        "mcp_tool_count": 7,
        "all_automated_checks_passed": all_auto_passed,
        "full_acceptance_status": "pass" if all(g["status"] == "pass" for g in gates.values()) else ("partial" if all_auto_passed else "fail"),
        "cli_exit_code_semantics": CLI_EXIT_CODE_SEMANTICS,
        "test_summary": {
            "unique_tests_total": len(unique_test_ids),
            "discovered_test_modules_count": len(discovered_test_modules),
            "unique_modules": all_unique_modules,
            "uncovered_test_modules": uncovered_test_modules,
            "shared_modules_across_gates": shared_modules,
            "note": test_summary_note,
        },
        "real_boards": real_boards,
        "gates": gates,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if all_auto_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
