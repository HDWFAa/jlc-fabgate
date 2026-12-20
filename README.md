# JLC FabGate（嘉立创投板闸门）

[![CI](https://github.com/HDWFAa/jlc-fabgate/actions/workflows/ci.yml/badge.svg)](https://github.com/HDWFAa/jlc-fabgate/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB.svg)](pyproject.toml)

> **#嘉立创EDA AI生态热身赛** · 工具生态赛道 · MIT License · Python 3.12+ 纯标准库零依赖内核 + 标准 stdio MCP Server · 仓库地址：<https://github.com/HDWFAa/jlc-fabgate>

**JLC FabGate** 是一款面向嘉立创 EDA 专业版（`.eprj3` 文件夹工程）的**只读离线投板闸门**工具。在原理图与 PCB 完成、准备导出 Gerber / BOM 下单打样贴片前，用 100% 确定性的只读解析、规则引擎与离线元器件库回答三个核心问题：

1. **工艺与免费券门禁（支柱一）**：这块板能否核销 **2026 PCB 免费打样券**、能否准入 **2026 经济型 SMT**？精确指出哪项设计把板子踢出优惠档（10/70/100 mm 边界、4/6 层 1.6 mm 绿油限制、空白内层假多层、BGA ≤ 0.25 mm 强制沉金击穿 OSP 券、双面/0201/细间距、以及 `< 70×70 mm` 小板被迫拼板反向击穿免费券的耦合陷阱）。
2. **离线库账本与换料求解（支柱二）**：内置带构建日期与 SHA-256 哈希的只读 SQLite 离线库快照，零网络、免手填地判别基础库/扩展库，自动排除 **DNP**、**非 BOM 图元（如 PCB 二维码）** 并拆分 **SMD / THT 插件**（杜绝插件误按 ¥20/种计入 SMT 换料费）；内部全程使用**整数分**算术，显式提示官网单面切标准型动态「差价费」风险，绝不按纸面公式盲推切档。
3. **阻容级确定性电气安全护栏（支柱三）**：基于网表连接与严格不降级闸门，硬锁敏感引脚与晶振负载回路（`FB`、`VFB`、`ADJ`、`CC1/CC2`、`PROG`、`ISET`、`ISENSE`、`OSC`/`XTAL`），拦截 **AMS1117 / LM1117 输出电容低 ESR 振荡风险**，对**已明确声明轨压的高压轨（≥ 9V）小封装 Class II MLCC** 发出直流偏置预警，并执行**整单同料号全消除校验**（只要同料号有 1 处被锁，其余位号部分替换净省 ¥0，整组取消推荐）。

---

## 三分钟零依赖离线复现指南

> **第一次使用？** 请先阅读完整的 **[零基础使用教程与参数手册（docs/USAGE.md）](docs/USAGE.md)**：包含从安装 Python 到体检自己 `.eprj3` 工程的分步流程、真实命令输出示例、`order.json` / `my_overrides.csv` 全部字段说明，以及退出码与 Windows 编码排错 FAQ。

### 环境要求
- Python 3.12+（**核心内核零第三方依赖**，仅用标准库与内置 `sqlite3`；跨平台支持 Windows / macOS / Linux）

### 1. 运行全套单元测试与自动化验收（含 176,850 组整数分算术校验）

```bash
python -m unittest discover -s tests -v
python scripts/run_acceptance.py
```

### 2. 直接运行 CLI 命令行（无需 pip 安装即可运行，或 `pip install -e .` 安装 `jlc-fabgate` 命令）

```bash
# Linux / macOS
PYTHONPATH=src python3 -X utf8 -m jlc_fabgate.cli audit fixtures/fixture1_small_2layer --order fixtures/order_eco.json --format md
PYTHONPATH=src python3 -X utf8 -m jlc_fabgate.cli audit fixtures/fixture1_small_2layer --order fixtures/order_eco.json --format json

# Windows PowerShell
$env:PYTHONPATH = "src"
python -X utf8 -m jlc_fabgate.cli audit fixtures/fixture1_small_2layer --order fixtures/order_eco.json --format md
```

安装为命令行工具后可直接运行：

```bash
pip install -e .
jlc-fabgate audit fixtures/fixture1_small_2layer --order fixtures/order_eco.json --format md
jlc-fabgate audit fixtures/fixture4_safety_guardrails --order fixtures/order_eco.json --format md
```

### 3. 启动标准 stdio MCP Server（配套跨宿主 `skills/jlc-fabgate/SKILL.md`）

MCP Server 与 CLI 复用同一套纯 Python 业务函数，提供完全一致的结构化输出，且在无外网/未安装 `mcp` SDK 时内置零依赖 JSON-RPC 2.0 stdio 支持：

```json
{
  "mcpServers": {
    "jlc-fabgate": {
      "command": "python",
      "args": ["-X", "utf8", "-m", "jlc_fabgate.mcp_server"],
      "env": {
        "PYTHONPATH": "<仓库绝对路径>/src"
      }
    }
  }
}
```

---

## 五个核心工具接口（CLI 与 MCP 1-to-1 对齐）

| 工具名称（MCP） | CLI 子命令 | 职责与确定性约束 |
| --- | --- | --- |
| `inspect_eprj3` | `jlc-fabgate inspect` | 只读解析 `.eprj3` 目录（V4 冲突裁决、`LAYER_PHYS` 缩放校准、`CANVAS.unit` 小写校验、多板选择提示、坏行精确行号定位） |
| `check_fab_gates` | `jlc-fabgate fab-gates` | 分开报告产线可行性、2026 免费打样券、经济型 SMT 准入、`<70×70` 拼板耦合与隐性加价 |
| `analyze_bom_cost` | `jlc-fabgate bom-cost` | 离线 SQLite 库匹配、SMD/THT/DNP/非BOM 拆分、整数分精算与差价费口径预警（未知返回 `null` 绝不补零） |
| `check_safety_guardrails` | `jlc-fabgate guardrails` | 敏感引脚硬锁、AMS1117 低 ESR 拦截、高压轨 MLCC 偏置预警与同料号全消除净收益复核 |
| `audit_board` | `jlc-fabgate audit` | 一键串联前 4 步并输出 Markdown/JSON 报告与源工程 SHA-256 零变动校验（退出码 `0`=通过 / `2`=待确认 / `3`=输入损坏） |

---

## 真实开源 `.eprj3` 工程本地对照验证结果

为严格遵守开源再分发许可，本 MIT 仓库仅内置 5 组原创受控测试夹具（`fixtures/fixture1_*` 至 `fixture5_*`），不直接提交第三方开源原工程。我们已使用嘉立创官方公开的两个真实 `.eprj3` 工程在本地完成只读解析与对账（SHA-256 零变动校验均通过）：

| 官方公开对照工程 | 实测耗时 | 解析板框 vs 官方标注 | 有效层数 / 贴装面 | 关键检出实证 |
| --- | --- | --- | --- | --- |
| [prompt-badge-4layer](https://github.com/easyeda/using-easyeda-cli-to-design-pcb-with-ai)（4 层 LED 徽章） | ~338 ms | `96.52 × 49.53 mm` vs `96.5 × 49.5 mm`（误差 ≤ 0.03 mm） | 4 层 / 单面顶贴（293 SMD + 1 THT + 1 非 BOM） | 自动排除 0 焊盘 `嘉立创二维码5x5`；精准硬锁 `C7/C8`（12MHz 晶振 `OSC_IN/OUT`）与 `R1/R2`（Type-C `CC1/CC2`）；免费券与经济型双通过 |
| [RA6E2-eprj3](https://github.com/easyeda/easyeda-viewer)（多板工程 `PCB1`） | ~88 ms | `53.34 × 22.86 mm`，板厚 `1.600 mm` | 2 层 / 双面贴装（13 Top + 18 Bottom + 1 THT + 3 DNP） | 未指定 `--board` 时自动提示 4 块板卡选择；检出双面贴装踢出经济型并触发 `<70×70` 小板拼板耦合陷阱；精准锁定晶振电容 `C5/C6/C10/C11` 与 `CC1/CC2` 电阻 `R1/R6`；发现 3 组安全全消除平替立省 `60.00 元` |

---

## 目录结构

```text
jlc-fabgate/
├── src/jlc_fabgate/             # 纯标准库核心包（parser/rules/catalog/cost/guardrails/audit/cli/mcp_server）
├── data/                        # rules_2026_cn.json（带核验日期）+ catalog_seed_cn.json + catalog_snapshot.sqlite
├── scripts/                     # build_catalog_snapshot.py + generate_fixtures.py + run_acceptance.py
├── fixtures/                    # 5 类原创 MIT 受控测试夹具 + cost_cases.csv + 实单对账模板
├── tests/                       # unittest 全量回归测试（解析/门禁/算账/护栏/MCP/5 夹具端到端）
├── skills/jlc-fabgate/SKILL.md  # 跨宿主 Agent Skill（Antigravity / Claude Code / Codex）
├── docs/USAGE.md                # 零基础入门教程、order/override 字段说明与排错 FAQ
├── ACCEPTANCE.md                # 四项加权量化验收表（G1–G4）
└── AGENTS.md                    # 本地 Coding Agent 接续开发约定
```

---

## 明确边界与局限声明（Non-Goal）

- **绝不修改源工程**：只读解析 `.eprj3`，不做原工程写回或自动改板。
- **不自动领券/代下单**：仅提供下单前确定性核查，不操作任何外部账号。
- **离线库与实单动态偏差**：`data/catalog_snapshot.sqlite` 每次运行均强制输出构建日期与来源 SHA-256；若个别料号国内库归属变动，可用 `--override my_overrides.csv` 覆盖。
- **差价费口径声明**：2026-12 实单显示单面经济型订单切标准型可能触发官网动态「差价费」；未录入实单差额前本工具绝不输出“单面切标准型省钱”建议。
- **前期算术原型说明**：`src/jlc_fabgate/cost.py` 中的整数分比较核心与 `fixtures/cost_cases.csv`（176,850 组算术校验）迁移自本赛期内前期算术验证原型 `v0.1.0`，在此基础上全面重构为 `JLC FabGate` 完整工程体系。
