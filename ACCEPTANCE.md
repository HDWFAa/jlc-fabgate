# JLC FabGate 量化验收表（ACCEPTANCE.md）

> 严格遵循项目计划书 v3.0 原则：**未完成自动化测试与实证核验的项目一律如实标为“待人工补录”，绝不虚报通过。**

## 四项加权量化目标（总权重 100%）

| 编号与目标 | 权重 | 量化验收断言（单条命令机检） | 验证入口 | 当前状态 |
| --- | --- | --- | --- | --- |
| **G1：`.eprj3` 真实工程只读解析** | **25%** | 解析 ≥2 块真实开源 `.eprj3` 工程（`prompt-badge-4layer` 4 层板 + `RA6E2` 多板），长宽误差 ≤ 0.1 mm（实测 ≤ 0.03 mm），有效铜层/空层/贴装面/SMD/THT/DNP/非 BOM 准确识别；多板提示选择、损坏行精确报行号、源工程 SHA-256 零变动 | `python -m unittest tests/test_parser.py tests/test_fixtures_e2e.py -v` | **机检已通过**（已含本地 2 块官方真实工程实证） |
| **G2：2026 工艺与免费券门禁** | **25%** | 逐边通过 `9.99 / 10 / 69.99 / 70 / 100 / 100.01 mm` 边界用例；准确检出 4 层 1.6 mm 绿油冲突、BGA ≤ 0.25 mm 强制沉金击穿 OSP 券、双面/0201/细间距踢出经济型、`<70×70` 小板拼板耦合、钻孔密度与 4 层细线宽加价，分开报告产线可行性与券资格 | `python -m unittest tests/test_fab_gates.py tests/test_fixtures_e2e.py -v` | **机检已通过** |
| **G3：离线库核价与实单对账** | **25%** | 离线只读 SQLite 快照自动识别基础/扩展库并排除 THT/DNP/非 BOM；176,850 组整数分算术与临界值 ±0.01 元全通过；支持实单对账模板与差价费防误导预警 | `python -m unittest tests/test_cost.py tests/test_fab_gates.py -v` | **机检已通过**；个人官网脱敏实单截图对账 **待人工补录**（已预留 `fixtures/real_order_reconciliation.example.json`） |
| **G4：安全护栏与 MCP/CLI 交付** | **25%** | 敏感引脚（FB/CC1/CC2/XTAL）、AMS1117 输出电容低 ESR 振荡、高压轨（+12V）小封装 Class II MLCC 偏置预警、部分替换零收益拦截与防诱导注释测试 100% 精准拦截；CLI 与 stdio MCP 同输入输出完全一致 | `python -m unittest tests/test_guardrails.py tests/test_mcp.py tests/test_fixtures_e2e.py -v` | **机检已通过**；150 秒 1080p 演示视频与 AI 客户端录屏 **待人工补录** |

## 仓库发布与赛程交付进展

| 里程碑 / 交付项 | 当前状态 | 核验记录 / 备注 |
| --- | --- | --- |
| 核心工程（Stage 0–5）与 40 项自动化回归 | **已完成** | `python scripts/run_acceptance.py` 40/40 通过；2 块官方真实 `.eprj3` 工程本地只读实证通过 |
| GitHub 公开仓库推送与双平台 CI | **已完成** | 已推送至 <https://github.com/HDWFAa/jlc-fabgate>；GitHub Actions（Ubuntu + Windows，Run `#50606320915`，commit `7da164c`）全绿通过 |
| 嘉立创国内站实单报价与差价费对账（闭环 G3） | **待人工补录** | 需上传 20–40 料单面板实测经济型 vs 标准型报价截图，回填 `fixtures/real_order_reconciliation.example.json` |
| 立创开源平台活动页提交选题 | **待人工提交** | 提交计划书第 5 节选题内容并附仓库链接 |
| `lceda-pro` CLI 555 呼吸灯前置热身 | **已完成** | 已在本地生成 `NE555 呼吸灯 (CLI)` 完整原理图 + 2 层 PCB（40.64 × 30.48 mm，8/8 网络全布线），并通过 `jlc-fabgate audit` 只读实测（SHA-256 零变动，免费券 + 经济型双通过） |
| AI 客户端 MCP 实测 + 150 秒 1080p 演示视频（闭环 G4） | **待人工补录** | 录屏完成后将视频链接补充至 `README.md` 与本表 |

## 一键复现验收命令

```bash
# 1. 重建离线 SQLite 快照并核验来源 SHA-256
python scripts/build_catalog_snapshot.py

# 2. 运行全部单元测试与机检验收汇总
python scripts/run_acceptance.py

# 3. 逐项检视 5 类受控测试夹具的 CLI 输出与退出码（0 / 2 / 3）
PYTHONPATH=src python -X utf8 -m jlc_fabgate.cli audit fixtures/fixture1_small_2layer --order fixtures/order_eco.json --format md
PYTHONPATH=src python -X utf8 -m jlc_fabgate.cli audit fixtures/fixture2_complex_4layer_multiboard --format md
PYTHONPATH=src python -X utf8 -m jlc_fabgate.cli audit fixtures/fixture3_fab_gate_traps --order fixtures/order_osp_trap.json --format md
PYTHONPATH=src python -X utf8 -m jlc_fabgate.cli audit fixtures/fixture4_safety_guardrails --order fixtures/order_eco.json --format md
PYTHONPATH=src python -X utf8 -m jlc_fabgate.cli audit fixtures/fixture5_fault_corrupt --format md
PYTHONPATH=src python -X utf8 -m jlc_fabgate.cli audit fixtures/fixture5_fault_unknown_injection --format md
```
