# JLC FabGate（嘉立创投板闸门 v4.1）

[![CI](https://github.com/HDWFAa/jlc-fabgate/actions/workflows/ci.yml/badge.svg)](https://github.com/HDWFAa/jlc-fabgate/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB.svg)](pyproject.toml)

> **#嘉立创EDA AI生态热身赛** · 工具生态赛道 · MIT License · Python 3.12+ 纯标准库零依赖内核 + 标准 stdio MCP Server · 仓库地址：<https://github.com/HDWFAa/jlc-fabgate>

**JLC FabGate v4.1** 定位为 **「AI 驱动硬件开发流水线的最后一公里确定性投板闸门（Hardware CI Gate & Agent Critic）」**。面向嘉立创 EDA 专业版（`.eprj3` 文件夹工程），在手动导出 Gerber / BOM 前，或上游 AI Agent 通过 `lceda-pro` CLI 生成与修改工程后，用 100% 确定性的只读解析、几何 DFM、规则引擎与离线元器件库把关四道防线：

1. **支柱一：2026 工艺与免费券门禁（`rules.py`）**：分开判定产线可行性、**2026 PCB 免费打样券**与**2026 经济型 SMT 准入**，精准落实 **2026-08 喷锡券取消、OSP 全面替代**、**单/四/六层仅绿油与单面禁沉金免费**、10/70/100 mm 边界、10 层+ `<3.5 mil` `+30%` 与超 60 cm / `<15 mm` / 飞针 ≥8000 / 锣槽 / 潮敏等经济型踢出与隐性加价、空白内层假多层、BGA ≤ 0.25 mm 强制沉金击穿 OSP 券、以及 `< 70×70 mm` 小板被迫拼板反向失券耦合陷阱。
2. **支柱二：PCB 物理级 DFM 几何检查引擎（`dfm.py`）**：纯标准库数学几何实现四大制造级门禁——**DFM-01 板边安全距与越界**（`<0.30 mm` FAIL / `0.30–0.50 mm` WARN；宽高不等椭圆/跑道焊盘采用 `rotated_rect_bbox_conservative` 旋转矩形外包保守近似）、**DFM-02 板框闭合性**（`0.05 mm` 端点容差与多环提醒）、**DFM-03 电源线宽 IPC-2221 载流温升核算**（ΔT=10°C / 20°C）、**DFM-04 电气连通性与未布线/悬空/并查集断路核查**（按层校验单子路径简单闭合实心铜区连通性，采用 `GEOM_TOUCH_TOL_MM = 0.001 mm` 分离浮点误差与物理铜宽，嵌套及扁平 `M…Z M…Z` 多子路径/含弧/空路径/遗留格式铺铜保守阻断为 `POUR_GEOMETRY_UNKNOWN` 退出码 `2`）。*注：跨网短路（同层异网铜距/走线重叠）尚未纳入 DFM-01–DFM-04 范围。*
3. **支柱三：488 料国内校准离线库快照与整数分精算（`catalog.py` + `cost.py`）**：内置带构建日期、来源 SHA-256 与 `catalog_meta` 表的只读 SQLite 离线库（`488` 颗高频料：`353` 基础 / `135` 扩展，`136 KB`，经 Muse 国内站实采纠偏 5 处库别反转并增补 101 颗扩展料；附 `scripts/import_catalog_csv.py` 与 `scripts/merge_muse_catalog.py`）；自动排除 **DNP** 与 **非 BOM 图元**，拆分 **SMD / THT 插件**，全程使用**整数分**算术并注明双面标准型起步 ¥400 与国内公开实单「差价费」预警。
4. **支柱四：阻容级电气安全护栏与 `agent_actions` 闭环协议（`guardrails.py` + `audit.py`）**：硬锁敏感引脚与晶振负载回路（附 ST `CD00221665` 公式），拦截 **1117 输出低 ESR 振荡**（精确区分 TI `LM1117` SNOS412Q `0.3–22 Ω` 与 `AMS1117` `"22 µF solid tantalum on the output"`），预警高压轨小封装 Class II MLCC 直流偏置，执行**同料号全消除校验**，并输出优先级排序的机器可执行 **`agent_actions`** JSON 修复清单（`P0_BLOCKER` / `P1_COST` / `P2_DFM_WARN` / `P3_MANUAL_VERIFY`），贯通「`lceda-pro` CLI 造板 → FabGate 验板 → 迭代修板」生态闭环。

---

## 三分钟零依赖离线复现指南

> **第一次使用？** 请先阅读完整的 **[零基础使用教程与参数手册（docs/USAGE.md）](docs/USAGE.md)**：包含安装、命令输出示例、`order.json` / `my_overrides.csv` 全部字段说明与常见问题 FAQ。

### 环境要求
- Python 3.12+（**核心内核零第三方依赖**，仅用标准库与内置 `sqlite3`；跨平台支持 Windows / macOS / Linux）

### 1. 运行全套单元测试（66 项，含 176,850 组整数分算术、23 组替换对、底层 `R(θ)·M_y` 镜像与钻孔偏移隔离、封装回退与 DNP 焊盘、铺铜间隙/扁平子路径、双面小计、表面处理白名单与零重叠回归）

```bash
python -X utf8 -m unittest discover -s tests -v
python -X utf8 scripts/run_acceptance.py
# 可选：模拟缺失真实工程路径，验证 partial 与 missing_evidence 输出
python -X utf8 scripts/run_acceptance.py --simulate-missing-board
```

> `scripts/run_acceptance.py` 按 G1–G5 独立运行测试模块并探测真实工程路径、SQLite `PRAGMA integrity_check` 与 500 批 10 料查询基准；存在待补测工程、未核验政策条款、待补录实单/视频或检查边界缺口时，`full_acceptance_status` 如实输出 `"partial"` 并列出 `missing_evidence`。

### 2. 直接运行 CLI 命令行（或 `pip install -e .` 安装 `jlc-fabgate` 命令）

```bash
# Linux / macOS
PYTHONPATH=src python3 -X utf8 -m jlc_fabgate.cli audit fixtures/fixture1_small_2layer --order fixtures/order_eco.json --format md
PYTHONPATH=src python3 -X utf8 -m jlc_fabgate.cli dfm fixtures/fixture6_dfm_geometry_traps --order fixtures/order_dfm_trap.json
PYTHONPATH=src python3 -X utf8 -m jlc_fabgate.cli audit fixtures/fixture6_dfm_geometry_traps --order fixtures/order_dfm_trap.json --format json

# Windows PowerShell
$env:PYTHONPATH = "src"
python -X utf8 -m jlc_fabgate.cli audit fixtures/fixture1_small_2layer --order fixtures/order_eco.json --format md
python -X utf8 -m jlc_fabgate.cli dfm fixtures/fixture6_dfm_geometry_traps --order fixtures/order_dfm_trap.json
```

### 3. 可复现离线元器件库 CSV 增量同步

```bash
# 将嘉立创官方导出的贴片库 CSV 或开源 CDFER/jlcparts CSV 合并编译进 SQLite 快照
python -X utf8 scripts/import_catalog_csv.py path/to/jlcpcb-components-basic-preferred.csv --library-filter basic
# 或仅从已审核种子重建（零网络）
python -X utf8 scripts/build_catalog_snapshot.py
```

### 4. 启动标准 stdio MCP Server（配套跨宿主 `skills/jlc-fabgate/SKILL.md`）

MCP Server 与 CLI 复用同一套纯 Python 业务函数，提供完全一致的结构化输出，且内置零依赖 JSON-RPC 2.0 stdio 支持：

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

## 六大核心工具接口（CLI 与 MCP 1-to-1 严格对齐）

| 序号 | MCP 工具名 | CLI 子命令 | 职责与确定性约束 |
| --- | --- | --- | --- |
| 1 | `inspect_eprj3` | `jlc-fabgate inspect` | 只读解析 `.eprj3` 目录（V4 冲突裁决、`LAYER_PHYS` 缩放、`CANVAS.unit` 小写校验、多板提示、坏行精确行号定位、以及 `pcb_geometry` 版图几何摘要） |
| 2 | `check_fab_gates` | `jlc-fabgate fab-gates` | 分开报告产线可行性、2026 免费打样券、经济型 SMT 准入、`<70×70` 拼板耦合与隐性加价 |
| 3 | `check_pcb_dfm` | `jlc-fabgate dfm` | **v4.0 新增**：PCB 物理级 DFM 几何与连通性 4 大检查（DFM-01 板边距、DFM-02 板框闭合、DFM-03 IPC-2221 载流、DFM-04 按层并查集与实心铺铜连通性；模糊铺铜报 `POUR_GEOMETRY_UNKNOWN` 阻断；未覆盖跨网短路） |
| 4 | `analyze_bom_cost` | `jlc-fabgate bom-cost` | 488 料离线 SQLite 快照匹配、SMD/THT/DNP/非BOM 拆分、整数分精算、双面 ¥400 构成与差价费预警（未知返回 `null` 绝不补零；纸面倾向标准型却缺实单差额返回退出码 `2`，经济型纸面已更优返回 `0` 且禁荐切标准型） |
| 5 | `check_safety_guardrails` | `jlc-fabgate guardrails` | 敏感引脚硬锁、AMS1117 低 ESR 拦截、高压轨 MLCC 偏置预警与同料号全消除净收益复核 |
| 6 | `audit_board` | `jlc-fabgate audit` | 一键串联全部检查（含 `pcb_dfm`），输出 Markdown/JSON 报告、优先级排序 **`agent_actions`** 与 SHA-256 零变动校验（退出码 `0`=通过 / `2`=待确认或 DFM 阻断 / `3`=输入损坏） |

---

## 真实 `.eprj3` 工程本地验证结果

为严格遵守开源再分发许可，本 MIT 仓库仅内置 6 组原创受控测试夹具（`fixtures/fixture1_*` 至 `fixture6_*`），不提交第三方开源原工程。以下为本地真实 `.eprj3` 工程只读实证汇总（SHA-256 零变动均通过）：

| 工程名称 | 实测阶段 | 解析板框 / 有效层 / 贴装面 | 离线库命中与 DFM 结果 | 关键检出实证 |
| --- | --- | --- | --- | --- |
| `NE555 呼吸灯 (CLI)`（本地 `lceda-pro` CLI 生成） | **v4.1 本地实测** | `40.64 × 30.48 mm`，2 层 / 顶贴（10 SMD + 1 THT） | SMD 命中率 **`10/10 (100%)`**（`30% → 100%`）；DFM **`PASS`**（`4/4`，`29` 焊盘 / `2` 过孔，最小板边铜距 `2.402 mm`、`8/8` 网络连通）；退出码 **`0`** | `C1`（`C72475` 100uF 电解电容）被安全护栏准确硬锁（无同封装基础库平替）；`C7593` 按国际站 Preferred 口径保守标为扩展库 |
| [prompt-badge-4layer](https://github.com/easyeda/using-easyeda-cli-to-design-pcb-with-ai)（4 层 LED 徽章） | **v4.1 本地实测** | `96.52 × 49.53 mm` vs `96.5 × 49.5 mm`（误差 ≤ 0.03 mm），4 层 / 顶贴（293 SMD + 1 THT + 1 非 BOM） | SMD 命中率 **`17/17 (100%)`**；DFM **`WARN`**（`3 PASS / 1 WARN / 0 FAIL`，`719` 焊盘 / `380` 过孔，最小板边铜距 **`0.965 mm`**、`74/74` 网络连通）；退出码 **`0`** | 自动排除 `嘉立创二维码5x5`；`DFM-03` 合理检出 4 条 7–8 mil 细电源走线（`3V3`/`5V`/`GND`/`VBUS`）；修复 `relativeAngle` 误旋后 `J1.13`/`J1.14` 板边铜距由 `1.165 mm` 校准至 `0.965 mm` |
| [RA6E2-eprj3](https://github.com/easyeda/easyeda-viewer)（多板工程 `PCB1`） | **v4.1 本地实测** | `53.34 × 22.86 mm`，2 层 / 双面贴装（31 SMD + 1 THT + 3 DNP） | SMD 命中 **`17/19`**（2 未知：`C84263`/`C84266` 拒补零）；DFM **`WARN`**（`3 PASS / 1 WARN / 0 FAIL`，`175` 焊盘 / `113` 过孔，最小板边铜距 `0.664 mm`、`46/46` 网络连通）；退出码 **`2`**（仅因 2 颗未知料号） | 多板选择提示；检出双面踢出经济型与 `<70×70` 拼板耦合；修复 `R(θ)·M_y` 镜像、DNP 焊盘（`H1`–`H3` 计入 DFM 但排除计费）与空 `Footprint` 属性回退（`H1`/`H4`/`LED1`/`LED2` 恢复）后，误报断路 8→0、误报单端悬空 26→0；`DFM-03` 检出 `+5V`（8 mil）/ `GND`（7 mil）细电源线；4 组安全全消除平替可省 **`80.00 元`** |

---

## 目录结构

```text
jlc-fabgate/
├── src/jlc_fabgate/             # 纯标准库核心包（parser/rules/dfm/catalog/cost/guardrails/audit/cli/mcp_server）
├── data/                        # rules_2026_cn.json (v4.1) + catalog_seed_cn.json (488 料) + catalog_snapshot.sqlite (136 KB)
├── scripts/                     # build_catalog_snapshot.py + import_catalog_csv.py + merge_muse_catalog.py + generate_fixtures.py + run_acceptance.py
├── fixtures/                    # 6 类原创 MIT 受控夹具 + order_*.json + cost_cases.csv + 实单对账模板
├── tests/                       # unittest 全量回归（解析/镜像与回退/门禁/DFM/铺铜与零重叠/DNP/CSV导入/23组替换对/算账/护栏/MCP/6 夹具端到端，共 66 项）
├── skills/jlc-fabgate/SKILL.md  # 跨宿主 Agent Skill（含 agent_actions 自动修复循环协议）
├── docs/USAGE.md                # 零基础入门教程、order/override 字段说明与排错 FAQ
├── ACCEPTANCE.md                # 五段加权量化验收表（G1–G5）
└── AGENTS.md                    # 本地 Coding Agent 接续开发约定
```

---

## 明确边界与局限声明（Non-Goal）

- **绝不修改源工程**：只读解析 `.eprj3`，不做原工程写回或自动改板（改板交由上游 AI Agent 通过 `lceda-pro` CLI 消费 `agent_actions` 执行并复检）。
- **不自动领券/代下单**：仅提供下单前确定性核查，不操作任何外部账号。
- **离线库与实单动态偏差**：`data/catalog_snapshot.sqlite` 每次运行均强制输出构建日期与来源 SHA-256；对跨站有差异料号（如 `NE555DR C7593`）保守标为 `extended`，可用 `--override my_overrides.csv` 或 `scripts/import_catalog_csv.py` 校准。
- **跨网短路未纳入检查边界**：当前 `DFM-01`–`DFM-04` **未覆盖跨网短路（同层异网铜距/走线重叠）**；`DFM-04` 已修复同名铺铜误放行缺陷（多子路径/含弧/空路径/遗留格式铺铜保守阻断为 `POUR_GEOMETRY_UNKNOWN`，退出码 `2`），并对宽高不等椭圆/跑道焊盘采用旋转矩形外包保守近似。退出码 `0` **不能**作为跳过嘉立创 EDA 原生 DRC 的唯一放行条件，投板前仍必须保留原生 DRC 与人工复核。
- **分项验收输出口径（`partial`）**：`scripts/run_acceptance.py` 独立执行 G1–G5 对应测试并列出 `missing_evidence`；当任一真实工程未复测、政策条款或实单报价截图/演示视频待补录、或存在上述检查边界缺口时，`full_acceptance_status` 会如实输出 `"partial"`，绝不虚报整体验收通过。
- **差价费口径声明**：参考阿莫论坛 `polarbear`（2023-09-21，`tid-5784657.html`）国内公开实单，标准型加工费 ¥954.64 中含「差价费」¥135.42；目前无官方公开定义公式，未录入本人 2026 官网实单差额前 `verified_x_fen` 与 `cross_tier_net_fen` 始终返回 `null`（绝不补零）并产出 `P3_MANUAL_VERIFY` 警告，本工具绝不输出“单面切标准型省钱”建议。
- **前期算术原型说明**：`src/jlc_fabgate/cost.py` 中的整数分比较核心与 `fixtures/cost_cases.csv`（176,850 组算术校验）迁移自本赛期内前期算术验证原型 `v0.1.0`，在此基础上演进为 `JLC FabGate v4.1` 国内站校准工程体系。
