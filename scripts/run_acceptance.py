"""Machine-checkable acceptance runner for JLC FabGate (G1-G4 automated verification)."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    print("=== JLC FabGate 自动化验收检查 (G1–G4) ===")
    loader = unittest.TestLoader()
    suite = loader.discover(str(ROOT / "tests"), pattern="test_*.py")
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)

    summary = {
        "tests_run": result.testsRun,
        "failures": len(result.failures),
        "errors": len(result.errors),
        "passed": result.wasSuccessful(),
        "automated_gates": {
            "G1_parser_and_readonly": result.wasSuccessful(),
            "G2_fab_gates_2026": result.wasSuccessful(),
            "G3_catalog_and_integer_fen_cost": result.wasSuccessful(),
            "G4_guardrails_cli_and_mcp_parity": result.wasSuccessful(),
        },
        "manual_evidence_pending": [
            "Day-1 嘉立创国内 SMT 官网脱敏实单截图（含差价费明细）",
            "150 秒 1080p 中文字幕演示视频与 AI 客户端宿主实测录屏",
        ],
    }
    print("\n=== 机检验收汇总 ===")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
