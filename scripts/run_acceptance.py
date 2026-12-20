"""Machine-checkable acceptance runner for JLC FabGate v4.0 (G1-G5 automated verification)."""

from __future__ import annotations

import json
import sqlite3
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CATALOG_DB = ROOT / "data" / "catalog_snapshot.sqlite"


def _catalog_stats() -> dict[str, int | str]:
    size_bytes = CATALOG_DB.stat().st_size if CATALOG_DB.exists() else 0
    conn = sqlite3.connect(CATALOG_DB)
    try:
        row = conn.execute(
            "SELECT part_count, basic_count, extended_count, built_at FROM catalog_meta LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return {"part_count": 0, "basic_count": 0, "extended_count": 0, "built_at": "", "size_bytes": size_bytes}
    return {
        "part_count": int(row[0]),
        "basic_count": int(row[1]),
        "extended_count": int(row[2]),
        "built_at": str(row[3]),
        "size_bytes": size_bytes,
    }


def main() -> int:
    print("=== JLC FabGate v4.0 自动化验收检查 (G1–G5) ===")
    loader = unittest.TestLoader()
    suite = loader.discover(str(ROOT / "tests"), pattern="test_*.py")
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    cat = _catalog_stats()
    g3_ok = result.wasSuccessful() and cat["part_count"] >= 300 and cat["size_bytes"] < 500 * 1024

    summary = {
        "tests_run": result.testsRun,
        "failures": len(result.failures),
        "errors": len(result.errors),
        "passed": result.wasSuccessful(),
        "catalog_snapshot": cat,
        "automated_gates": {
            "G1_parser_and_readonly": result.wasSuccessful(),
            "G2_fab_gates_2026": result.wasSuccessful(),
            "G3_catalog_300plus_and_integer_fen_cost": g3_ok,
            "G4_pcb_physical_dfm_engine": result.wasSuccessful(),
            "G5_guardrails_cli_mcp6_and_agent_actions": result.wasSuccessful(),
        },
        "manual_evidence_pending": [
            "嘉立创国内 SMT 官网脱敏实单报价截图（含差价费明细，闭环 G3）",
            "150 秒 1080p 中文字幕演示视频与 AI 客户端宿主实测录屏（闭环 G5）",
            "立创开源平台活动页正式提交选题",
        ],
    }
    print("\n=== 机检验收汇总 ===")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if (result.wasSuccessful() and g3_ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())
