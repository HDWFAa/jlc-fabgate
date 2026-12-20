# JLC FabGate 量化验收表（ACCEPTANCE.md）

> 严格遵循项目计划书 v4.0 原则：**未完成自动化测试与实证核验的项目一律如实标为“待人工补录”，绝不虚报通过。**

## 五段加权量化目标（总权重 100%）

| 编号与目标 | 权重 | 量化验收断言（单条命令机检） | 验证入口 | 当前状态 |
| --- | --- | --- | --- | --- |
| **G1：`.eprj3` 真实工程只读解析** | **20%** | 解析 ≥ 3 块真实 `.eprj3` 工程（v3.0 已本地实证 `prompt-badge-4layer`、`RA6E2`，v4.0 已本地复测 `NE555 呼吸灯 (CLI)`），长宽误差 ≤ 0.03 mm，多板提示、坏行精确定位、源工程 SHA-256 零变动 | `python -m unittest tests/test_parser.py tests/test_fixtures_e2e.py -v` | **机检已通过** |
| **G2：2026 工艺与免费打样券门禁** | **20%** | 逐边通过 `9.99 / 10 / 69.99 / 70 / 100 / 100.01 mm` 边界；检出 4 层 1.6 mm 绿油冲突、BGA ≤ 0.25 mm 强制沉金击穿 OSP 券、双面/0201/细间距、`<70×70` 拼板耦合与钻孔/线宽加价 | `python -m unittest tests/test_fab_gates.py tests/test_fixtures_e2e.py -v` | **机检已通过** |
| **G3：扩容离线库核价与实单对账** | **20%** | 内置 `387` 颗料离线 SQLite 快照（`120.0 KB < 500 KB`，含 `catalog_meta` 表）+ `scripts/import_catalog_csv.py`；`NE555 呼吸灯 (CLI)` SMD 命中率 `10/10 (100%)`（查询耗时 `< 1 ms`）；176,850 组整数分算术全通过 + 差价费防误导预警 | `python scripts/run_acceptance.py` | **机检已通过**；个人官网脱敏实单截图对账 **待人工补录**（已预留 `fixtures/real_order_reconciliation.example.json`） |
| **G4：PCB 物理级 DFM 几何门禁** | **20%** | 新增 `check_pcb_dfm`（`dfm.py`）完整通过板边安全距（0.30/0.50 mm 与越界）、板框闭合性（0.05 mm 容差与多环）、IPC-2221 电源载流温升（外层 `1 oz` / 内层 `0.5 oz`）、未布线/单端悬空/并查集断路检查；`fixture6_dfm_geometry_traps` 全量命中，`NE555 呼吸灯 (CLI)` 4/4 `PASS` 零误报 | `python -m unittest tests/test_dfm.py tests/test_fixtures_e2e.py -v` | **机检已通过**（`prompt-badge-4layer` 与 `RA6E2` v4.0 复测待本地备有原工程后补跑） |
| **G5：安全护栏与 AI 生态闭环交付** | **20%** | 阻容安全护栏精准拦截 + 防注入通过；CLI 与 stdio MCP 6 工具 1-to-1 输出完全一致；`agent_actions` 闭环协议上线；`SKILL.md` 升级支持 `lceda-pro` CLI → FabGate 裁判循环 | `python -m unittest tests/test_guardrails.py tests/test_mcp.py tests/test_dfm.py -v` | **机检已通过**；150 秒 1080p 演示视频与 AI 客户端录屏 **待人工补录** |

## 仓库发布与赛程交付进展

| 里程碑 / 交付项 | 当前状态 | 核验记录 / 备注 |
| --- | --- | --- |
| v3.0 核心工程（Stage 0–5）与双平台 CI | **已完成** | 已推送至 <https://github.com/HDWFAa/jlc-fabgate>（Ubuntu + Windows CI 绿灯） |
| Stage 6：离线器件库扩容至 387 颗与 CSV 同步器 | **已完成** | `data/catalog_seed_cn.json`（350 基础 / 37 扩展）、`scripts/import_catalog_csv.py`、`catalog_meta` 表；`NE555 呼吸灯 (CLI)` 命中率 `30% → 100%` |
| Stage 7：PCB 物理级 DFM 几何引擎 | **已完成** | 扩展 `parser.py`（`pcb_geometry`），新增 `dfm.py`、`fixtures/fixture6_dfm_geometry_traps`、`fixtures/order_dfm_trap.json`、`tests/test_dfm.py`；`NE555` 实测 4/4 `PASS` 退出码 `0` |
| Stage 8：AI 闭环 `agent_actions` 协议与 6 工具对齐 | **已完成** | `audit.py` 输出优先级排序的 `agent_actions`；CLI 新增 `dfm`、MCP 新增 `check_pcb_dfm`；`SKILL.md` / `README.md` / `run_acceptance.py` 已更新 |
| `lceda-pro` CLI 555 呼吸灯前置热身与 v4.0 复测 | **已完成** | 40.64 × 30.48 mm、2 层、免费券 + 经济型双通过、DFM 4/4 `PASS`（最小板边铜距 2.402 mm、8/8 网络连通）、10/10 料号命中、SHA-256 零变动、退出码 `0` |
| 嘉立创国内站实单报价与差价费对账（闭环 G3） | **待人工补录** | 需上传 20–40 料单面板经济型 vs 标准型报价截图，回填 `fixtures/real_order_reconciliation.example.json` |
| 立创开源平台活动页提交选题 | **待人工提交** | 提交计划书第 5 节选题内容并附仓库链接 |
| AI 客户端 MCP 实测 + 150 秒 1080p 演示视频（闭环 G5） | **待人工补录** | 按 v4.0 分镜录屏完成后将视频链接补充至 `README.md` 与本表 |

## 一键复现验收命令

```bash
# 1. 重建离线 SQLite 快照并核验来源 SHA-256（或使用 scripts/import_catalog_csv.py 合并外部 CSV）
python scripts/build_catalog_snapshot.py

# 2. 运行全部单元测试（47 项）与 G1–G5 机检验收汇总
python scripts/run_acceptance.py

# 3. 逐项检视 6 类受控测试夹具的 CLI 输出与退出码（0 / 2 / 3）
PYTHONPATH=src python -X utf8 -m jlc_fabgate.cli audit fixtures/fixture1_small_2layer --order fixtures/order_eco.json --format md
PYTHONPATH=src python -X utf8 -m jlc_fabgate.cli audit fixtures/fixture2_complex_4layer_multiboard --format md
PYTHONPATH=src python -X utf8 -m jlc_fabgate.cli audit fixtures/fixture3_fab_gate_traps --order fixtures/order_osp_trap.json --format md
PYTHONPATH=src python -X utf8 -m jlc_fabgate.cli audit fixtures/fixture4_safety_guardrails --order fixtures/order_eco.json --format md
PYTHONPATH=src python -X utf8 -m jlc_fabgate.cli audit fixtures/fixture5_fault_corrupt --format md
PYTHONPATH=src python -X utf8 -m jlc_fabgate.cli audit fixtures/fixture5_fault_unknown_injection --format md
PYTHONPATH=src python -X utf8 -m jlc_fabgate.cli audit fixtures/fixture6_dfm_geometry_traps --order fixtures/order_dfm_trap.json --format md
PYTHONPATH=src python -X utf8 -m jlc_fabgate.cli dfm fixtures/fixture6_dfm_geometry_traps --order fixtures/order_dfm_trap.json
```
