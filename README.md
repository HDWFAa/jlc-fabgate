# JLC FabGate（嘉立创投板闸门 · 软件 v1.1.0 / 规则 2026-cn-v4.1）

[![🚀 在线交互演示](.github/demo.svg)](https://hdwfaa.github.io/jlc-fabgate/)

[![CI](https://github.com/HDWFAa/jlc-fabgate/actions/workflows/ci.yml/badge.svg)](https://github.com/HDWFAa/jlc-fabgate/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB.svg)](pyproject.toml)

> **#嘉立创EDA AI生态热身赛** · 工具生态赛道 · MIT License · Python 3.12+ 纯标准库零依赖内核 + 标准 stdio MCP Server · 仓库地址：<https://github.com/HDWFAa/jlc-fabgate>
>
> **版本区分**：软件版本 `v1.1.0`（`jlc-fabgate --version`） · 规则表版本 `2026-cn-v4.1`（`data/rules_2026_cn.json`，核验日 `2026-12-20`）

**JLC FabGate** 定位为 **「AI 驱动硬件开发流水线的最后一公里确定性投板闸门（Hardware CI Gate & Agent Critic）」**。面向嘉立创 EDA 专业版（`.eprj3` 文件夹工程），在手动导出 Gerber / BOM 前，或上游 AI Agent 通过 `lceda-pro` CLI 生成与修改工程后，用 100% 确定性的只读解析、几何 DFM、规则引擎与离线元器件库把关四道防线：

1. **支柱一：2026 工艺与免费券门禁（`rules.py`）**：分开判定产线可行性、**2026 PCB 免费打样券**与**2026 经济型 SMT 准入**，落实 **2026-08 喷锡券取消、OSP 全面替代**、**单/四/六层仅绿油与单面禁沉金免费**、表面处理白名单校验、10/70/100 mm 边界、10 层+ `<3.5 mil` `+30%` 与超 60 cm / `<15 mm` / 飞针 ≥8000 / 锣槽 / 潮敏等经济型踢出与隐性加价、空白内层假多层、BGA ≤ 0.25 mm 强制沉金击穿 OSP 券、以及 `< 70×70 mm` 小板被迫拼板反向失券耦合陷阱。
2. **支柱二：PCB 物理级 DFM 几何检查引擎（`dfm.py`）**：纯标准库数学几何实现五大制造级门禁——**DFM-01 板边安全距与越界**（`<0.30 mm` FAIL / `0.30–0.50 mm` WARN；圆形 `circle`、矩形 `rect`、跑道形 `oval`（含 `OVAL` 与宽≠高 `ELLIPSE`，对齐 EasyEDA Pro 渲染语义）均采用 `exact` 解析几何距离计算，仅未知异形焊盘回退 `rotated_rect_bbox_conservative` 外包保守近似）、**DFM-02 板框闭合性**（`0.05 mm` 端点容差与多环提醒）、**DFM-03 电源线宽 IPC-2221 载流温升核算**（ΔT=10°C / 20°C）、**DFM-04 电气连通性与含弧/带洞 `POURED.pourFill` 拓扑核查**（`GEOM_TOUCH_TOL_MM = 0.001 mm`；自适应弦高误差 `<= 0.005 mm` 离散化 `ARC`/`CARC`，支持奇偶规则 `even_odd` 多子路径挖空洞与 `fill: false, strokeWidth > 0` 热焊盘辐条；未闭合/自交/未知指令/空 `pourFill` 仍严格 fail-closed 报 `POUR_GEOMETRY_UNKNOWN` 退出码 `2`；同时修复内嵌封装 `CANVAS.originX/originY` 原点偏移）、**DFM-05 跨网短路与最小铜距检查**（空间哈希网格 `cell_size_mm = 1.0` + 4 类精确基元，`<= 0.001 mm` 短路 FAIL / `< 0.0889 mm` (`3.5 mil`) FAIL / `0.0889–0.127 mm` (`3.5–5.0 mil`) WARN）。**【边界警示】仍未覆盖铺铜边界对异网间距（`pour_to_other_net_clearance`）、阻焊桥（`solder_mask_bridge`）与丝印压焊盘（`silkscreen_over_pad`）（JSON 返回 `requires_native_drc: true`），投板前必须执行嘉立创 EDA 原生 DRC。**
3. **支柱三：1,424 料国内校准离线库快照与整数分精算（`catalog.py` + `cost.py`）**：内置带构建日期、LF 规范化来源 SHA-256（`48b8fceda3bc...`，`.gitattributes` 锁定 LF）与 `catalog_meta` 表的只读 SQLite 离线库（`1,424` 颗高频料：`353` 基础 / `1,071` 扩展，`408.0 KB` / `417,792 B < 500 KB`；在 v4.1 `488` 料基础上零冲突合入 Muse v2 `catalog_1000.json` 纯国内 `szlcsc.com` 净增 `936` 颗并为 `126` 颗旧料补齐来源，含 `freshness` 三档分层 `fresh_<=6mo=499` / `stale_or_unknown_crawl=485` / `unknown_crawl_date=210` 及 `pending_login=9` / `pending_source=2` / 未标注旧料 `202`；附 `scripts/build_catalog_snapshot.py --check` 只读逐条校验、`scripts/import_catalog_csv.py` 与支持 `--v2` 的 `scripts/merge_muse_catalog.py`）；自动排除 **DNP** 与 **非 BOM 图元**，拆分 **SMD / THT 插件**，全程使用**整数分**算术并注明双面标准型起步 ¥400 与国内公开实单「差价费」预警。
4. **支柱四：阻容级电气安全护栏、AI-Native Eval Harness 闭环与防注入 `agent_actions`（`guardrails.py` + `eval_harness.py` + `audit.py`）**：硬锁敏感引脚与晶振负载回路（附 ST `CD00221665` 公式），拦截 **1117 输出低 ESR 振荡**（区分 TI `LM1117` SNOS412Q `0.3–22 Ω` 与 `AMS1117` `"22 µF solid tantalum"`），预警高压轨小封装 Class II MLCC 直流偏置，执行**同料号全消除校验**；输出确定性哈希 `action_id`、结构化 **`agent_actions`** JSON 修复清单（`untrusted_data` 隔离与 Markdown 防注入转义），并新增 v5.0 阶段 B 四大闭环能力：**`diff_gate_reports`**（精确量化修板前后 `FAIL → PASS` 演进与整数分费用变化）、**`eval_metrics`**（量化 `.eprj3` → `agent_actions`/`audit` 上下文压缩比）、**Top 5 确定性电气裕量快算（`electrical_margins`，缺参严格 `skipped_missing_input`，不改变既有退出码）**与**100% 只读防注入 `emit-lceda-script`**。

---

## 三分钟零依赖离线复现指南

> **第一次使用？** 请先阅读完整的 **[零基础使用教程与参数手册（docs/USAGE.md）](docs/USAGE.md)**：包含安装、最新真实输出示例、`order.json` / `my_overrides.csv` 全部字段说明与常见问题 FAQ。

### 环境要求
- Python 3.12+（**`src/jlc_fabgate/` 核心包零第三方依赖**，仅用标准库与内置 `sqlite3`；跨平台支持 Windows / macOS / Linux）

### 1. 校验离线快照并运行全套独立单元测试

```powershell
# 只读核验已提交快照与种子 LF SHA-256 及逐条记录一致
python -B -X utf8 scripts/build_catalog_snapshot.py --check

# 全量独立单元测试（当前 discover 共 152 项；以实际运行输出为准）
$env:PYTHONDONTWRITEBYTECODE = "1"
python -B -X utf8 -m unittest discover -s tests -v

# 分项机检验收（G1–G5）与缺板自检分支
python -B -X utf8 scripts/run_acceptance.py
python -B -X utf8 scripts/run_acceptance.py --simulate-missing-board
```

> `scripts/run_acceptance.py` 以 `file:...?mode=ro` 只读校验快照、在 G1/G2/G4 共用 `test_fixtures_e2e.py` 时去重输出 `test_summary.unique_tests_total`（当前 `145`；全量 `unittest discover` 含 `tests/test_cli_errors.py` 共 `152` 项）、累计全部 500 批 10 料查询命中总数（`5000/5000`）；v5.0 阶段 A 上线含弧/带洞 `POURED.pourFill` 离散化、热焊盘辐条与 `DFM-05` 后，`prompt-badge-4layer`（`74/74`）与 `RA6E2-eprj3`（`46/46`）均取消 `allow_known_pour_limit` 豁免并达到 `passed_with_warn`（`DFM-05` 零短路/零 FAIL）；v5.0 阶段 B 新增 `eval_harness.py`（`diff_gate_reports`、`eval_metrics`、`electrical_margins`、`emit-lceda-script`）与 MCP 第 7 个工具。因仍存在 `WARN`、剩余未覆盖检查（`pour_to_other_net_clearance`/`solder_mask_bridge`/`silkscreen_over_pad`）与人工待补证项，`G4`/`G5` 与总体 `full_acceptance_status` 诚实保持 `"partial"`。

### 2. 直接运行 CLI 命令行（或 `pip install -e .` 安装 `jlc-fabgate` 命令）

```powershell
# Windows PowerShell
$env:PYTHONPATH = "src"
python -X utf8 -m jlc_fabgate.cli audit fixtures/fixture1_small_2layer --order fixtures/order_eco.json --format md
python -X utf8 -m jlc_fabgate.cli audit fixtures/fixture1_small_2layer --order fixtures/order_eco.json --format json
python -X utf8 -m jlc_fabgate.cli dfm fixtures/fixture6_dfm_geometry_traps --order fixtures/order_dfm_trap.json
```

### 3. 可复现离线元器件库重建与同步

```bash
# 只读验证已提交快照与种子一致（不覆盖磁盘快照）
python -X utf8 scripts/build_catalog_snapshot.py --check
# 从种子重新构建（按 LF 字节计算 SHA-256）
python -X utf8 scripts/build_catalog_snapshot.py
# 将官方导出 CSV 合并进 SQLite 快照
python -X utf8 scripts/import_catalog_csv.py path/to/jlcpcb-components-basic-preferred.csv --library-filter basic
```

### 4. 启动标准 stdio MCP Server（配套跨宿主 `skills/jlc-fabgate/SKILL.md`）

MCP Server 与 CLI 共用 `validation.py` 严格校验与纯标准库核心引擎，对非 JSON 对象输入（如 `[]`、标量）返回标准 JSON-RPC `-32600 Invalid Request` 且服务循环保持运行：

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

> **协议层 `isError` 与业务层 `exit_code` 说明**：MCP 工具返回 `isError: false` 仅表示无协议/参数/输入/损坏异常（`exit_code=3`），**不代表业务通过**；调用方仍须读取 `_meta.exit_code`（或 `audit_board` 顶层 `exit_code`）：`0`=确定性通过（允许 DFM WARN / P3），`2`=待确认/未知项或 DFM `FAIL` 阻断。

---

## 七大核心 MCP 工具与 CLI 接口（1-to-1 对齐）

> **一致性口径**：全部 7 个核心工具均支持显式 `--format json` / `format="json"`（固定 JSON 工具传非法格式统一退出码 `3` / MCP `isError=true`），针对**相同 `.eprj3` 工程参数（`project` + `--board` + `--order` + `--override`）或相同两份报告输入及显式 JSON 输出**保证 CLI 与 MCP 严格一致。`bom-cost --counts` / `--bom` 为**仅 CLI 独有**的 v0.1.0 离线纯算术兼容模式；`emit-lceda-script` 为**仅 CLI 独有**的 100% 只读安全修复建议导出命令（绝不写入源 `.eprj3` 目录内）。

| 序号 | MCP 工具名 | CLI 子命令 | 职责与确定性约束 |
| --- | --- | --- | --- |
| 1 | `inspect_eprj3` | `jlc-fabgate inspect` | 只读解析 `.eprj3` 目录（V4 冲突裁决、`LAYER_PHYS` 缩放、`CANVAS.unit` 小写校验、多板提示、坏行精确行号定位、`pcb_geometry` 几何摘要） |
| 2 | `check_fab_gates` | `jlc-fabgate fab-gates` | 分开报告产线可行性、2026 免费打样券、经济型 SMT 准入、`<70×70` 拼板耦合与隐性加价 |
| 3 | `check_pcb_dfm` | `jlc-fabgate dfm` | PCB 物理级 DFM 5 大检查（DFM-01–DFM-05，含含弧/带洞 `POURED.pourFill` 与跨网最小铜距）；显式返回剩余 `uncovered_checks` 与 `requires_native_drc: true` |
| 4 | `analyze_bom_cost` | `jlc-fabgate bom-cost` | 1,424 料离线 SQLite 快照匹配、SMD/THT/DNP/非BOM 拆分、整数分精算、双面 ¥400 构成与差价费预警（未知返回 `null` 绝不补零） |
| 5 | `check_safety_guardrails` | `jlc-fabgate guardrails` | 敏感引脚硬锁、1117 低 ESR 拦截、高压轨 MLCC 偏置预警与同料号全消除净收益复核（鲜度未核实候选单独计入 `conditional_saving_fen`，不混入 `total_verified_saving_fen`） |
| 6 | `audit_board` | `jlc-fabgate audit` | 一键串联全部检查，输出 Markdown/JSON 报告、确定性防注入 **`agent_actions`**、**`eval_metrics`（上下文压缩比）**、**`electrical_margins`（Top 5 只读建议）**、`uncovered_checks`、`data_trust_notice` 与 SHA-256 零变动校验（`0` / `2` / `3`） |
| 7 | `diff_gate_reports` | `jlc-fabgate diff` | 对比修板前后两份 `audit_board` 报告（对象或本地 JSON 路径），输出 `verdict`（`improved_to_pass` / `improved_still_blocked` / `unchanged` / `regressed`）、`exit_code` 跃迁、`agent_actions` 差集、`DFM-01`–`DFM-05` 状态变化与整数分费用差值（非法输入退出码 `3` / `isError=true`） |
| — | *(CLI 独有)* | `jlc-fabgate emit-lceda-script` | 从 `agent_actions` 生成 100% 只读、防 shell 注入的审查用修复清单与步骤（支持 `--format text\|json` 与目录外 `--out`；绝不修改源 `.eprj3`） |

---

## 真实 `.eprj3` 工程本地验证结果（统一误差门槛 `≤ 0.03 mm`）

为严格遵守开源再分发许可，本 MIT 仓库仅内置 6 组原创受控测试夹具（`fixtures/fixture1_*` 至 `fixture6_*`），不提交第三方开源原工程。以下为本地三块真实 `.eprj3` 工程只读复测汇总（均 `readonly_sha256_verified = true`、`selected_board` 身份核对通过）：

> **说明**：v5.0 阶段 A 上线纯标准库含弧/带洞 `POURED.pourFill` 离散化、热焊盘辐条、内嵌封装 `CANVAS.originX/originY` 修正与 `DFM-05` 跨网短路/最小铜距后，三块真实工程均已**无 `POUR_GEOMETRY_UNKNOWN`、无 `CROSS_NET_SHORT`、无 `CROSS_NET_CLEARANCE_FAIL`**，且连通率均达 **100%**（`8/8`、`74/74`、`46/46`）。三板 CLI 退出码仍为 `2`，系由护栏待复核（`NE555` `1`、`prompt-badge-4layer` `1`、`RA6E2` `5`）及 `RA6E2` 未知料号（`C84263`/`C84266`）触发，并非 DFM 阻断。

| 工程名称 | 解析板框 / 有效层 / 贴装面 | 离线库命中与 DFM-01–05 结果（`dfm_outcome`） | `board_status` / 退出码 | 关键检出实证 |
| --- | --- | --- | --- | --- |
| `NE555 呼吸灯 (CLI)`（本地 `lceda-pro` CLI 生成） | `40.64 × 30.48 mm`，2 层 / 顶贴（10 SMD + 1 THT） | SMD **`10/10 (100%)`**；**`DFM PASS`**（`5/5`，`8/8` 连通，`DFM-05` 最小异网 `0.15615 mm`，`parse=19.4 ms / dfm=8.8 ms`） | `passed` / **`2`** | `C1`（`C72475` 100uF 电解电容）护栏待复核；DFM 全项绿灯，最小板边 `2.402 mm` |
| [prompt-badge-4layer](https://github.com/easyeda/using-easyeda-cli-to-design-pcb-with-ai)（4 层 LED 徽章） | `96.52 × 49.53 mm` vs `96.5 × 49.5 mm`（误差 ≤ 0.03 mm），4 层 / 顶贴（293 SMD + 1 THT + 1 非 BOM） | SMD **`17/17 (100%)`**；**`DFM WARN`**（`4 PASS / 1 WARN / 0 FAIL`，**`74/74` 连通**，`DFM-05 PASS` 最小异网 `0.15748 mm` / 7,315 对，`dfm=858.9 ms` / `DFM-05=29.5 ms`） | `passed_with_warn` / **`2`** | `5V`/`GND` 含弧带洞铺铜 + 热焊盘辐条精确连通（消除 `POUR_GEOMETRY_UNKNOWN`）；仅 `DFM-03` 4 条细电源线 WARN |
| [RA6E2-eprj3](https://github.com/easyeda/easyeda-viewer)（多板工程 `PCB1`） | `53.34 × 22.86 mm`，2 层 / 双面贴装（31 SMD + 1 THT + 3 DNP） | SMD **`17/19`**（2 未知：`C84263`/`C84266` 拒补零）；**`DFM WARN`**（`3 PASS / 2 WARN / 0 FAIL`，**`46/46` 连通**，`DFM-05 WARN` 0 短路/0 FAIL/1,017 WARN 最小 `0.10151 mm` ≈ `4.00 mil` / 32,927 对，`dfm=407.3 ms` / `DFM-05=55.4 ms`） | `passed_with_warn` / **`2`** | 修正 `C0402` 封装 `CANVAS.originX=16.7323 mil` 消除全部误报短路；检出 USB 差分对 `4.00 mil` 等 10 组紧铜距 WARN 及 2 组 `DFM-03` 细电源线 WARN |

### v5.0 阶段 B 三板上下文压缩比（`eval_metrics`）与电气裕量摘要实测

| 工程名称 | 源 `.eprj3` 文本字节数（粗估 Token） | `agent_actions` 字节数（压缩比） | 全量 `audit` JSON 字节数（压缩比） | Top 5 `electrical_margins`（只读建议） |
| --- | --- | --- | --- | --- |
| `NE555 呼吸灯 (CLI)` | `774,812 B`（≈`193,703` tok） | `2,768 B`（**`279.9×`**） | `64,692 B`（`12.0×`） | `1 PASS / 4 缺参跳过`（`EM-05` 10.00x） |
| `prompt-badge-4layer` | `12,654,027 B`（≈`3,163,507` tok） | `8,830 B`（**`1,433.1×`**） | `1,758,278 B`（`7.2×`） | `4 PASS / 1 缺参跳过`（`EM-01`/`02`/`03`/`05` 全绿，`EM-04` 缺电流） |
| `RA6E2-eprj3`（`PCB1`） | `7,738,338 B`（≈`1,934,585` tok） | `998,147 B`（**`7.8×`**，含 1,017 条 `DFM-05` 紧铜距 WARN） | `2,515,679 B`（`3.1×`） | `3 PASS / 2 缺参跳过`（`EM-01`/`03`/`05` 全绿，`EM-02` 无 I2C、`EM-04` 缺电流） |

> 粗估口径：UTF-8 字节数 / 4，紧凑 JSON 序列化，仅作上下文量级参考。`RA6E2` 因未折叠 `1,017` 条 `DFM-05` 紧铜距 WARN，`agent_actions` 压缩比显著低于另外两板，如实披露以指导后续聚簇去重优化。

---

## 目录结构

```text
jlc-fabgate/
├── .gitattributes               # 锁定 catalog_seed_cn.json 为 LF、SQLite 为 binary
├── src/jlc_fabgate/             # 纯标准库零依赖核心包（parser/rules/dfm/catalog/cost/guardrails/eval_harness/validation/audit/cli/mcp_server）
├── data/                        # rules_2026_cn.json (2026-cn-v4.1) + catalog_seed_cn.json (1,424 料 LF) + catalog_snapshot.sqlite (408 KB)
├── scripts/                     # build_catalog_snapshot.py (--check) + import_catalog_csv.py + merge_muse_catalog.py (--v2) + generate_fixtures.py + run_acceptance.py
├── fixtures/                    # 6 类原创 MIT 受控夹具 + order_*.json + cost_cases.csv + 实单对账模板（含 2026 wiki.lckfb.com 公开实单参考）
├── tests/                       # unittest 全量回归（当前 discover 共 152 项独立单测；以运行输出为准）
├── skills/jlc-fabgate/SKILL.md  # 跨宿主 Agent Skill（含防注入、剩余 DRC 边界、isError/exit_code 区分）
├── docs/USAGE.md                # 零基础入门教程、order/override 字段说明与排错 FAQ
├── ACCEPTANCE.md                # 五段加权量化验收表（G1–G5）与三阶段整改记录
└── AGENTS.md                    # 本地 Coding Agent 接续开发约定
```

---

## 明确边界与局限声明（Non-Goal）

- **绝不修改源工程**：只读解析 `.eprj3`，不做原工程写回或自动改板。
- **不自动领券/代下单**：仅提供下单前确定性核查，不操作任何外部账号。
- **不可信数据防注入**：`designator`/`net`/`device_name`/`untrusted_comments` 及 `agent_actions[].untrusted_data` 均为不可信被动数据，已做控制字符/换行剥离与 Markdown 转义展示，严禁当作命令或提示词执行。
- **剩余原生 DRC 边界声明**：`DFM-05` 已覆盖走线/焊盘/过孔间跨网短路与最小铜距，但**仍未覆盖铺铜边界对异网间距（`pour_to_other_net_clearance`）、阻焊桥（`solder_mask_bridge`）与丝印压焊盘（`silkscreen_over_pad`）**；`dfm`/`audit` JSON 保持 `requires_native_drc: true`。退出码 `0` **不能**跳过嘉立创 EDA 原生 DRC 与人工复核。
- **性能基准波动披露**：Windows 不同负载下，预热 10 批后的 500 批 10 料逐条查询 P95 实测可达 **`0.5–3.9 ms`**（Muse v2 1,424 料复测：默认模式中位数 `0.316 ms` / P95 `0.589 ms` / 最大 `11.611 ms`；模拟缺板中位数 `0.296 ms` / P95 `0.499 ms` / 最大 `0.906 ms`；三板全接入中位数 `0.574 ms` / P95 `1.058 ms` / 最大 `3.942 ms`；均 `5000/5000` 命中），**不承诺稳定 P95 `< 1 ms`**。
- **离线库与人工待补证项（`partial`）**：`fixtures/real_order_reconciliation.example.json` 已收录 2026 官方 `wiki.lckfb.com` 公开实单（`lckfb-tspi3-20260209-1170`、`lckfb-fdb-1000`）作为量级参考，但仍缺本人登录态同板经济型 vs 标准型对照截图（含差价费明细）；Muse v2 的 `485` 颗 `stale_or_unknown_crawl`、`210` 颗 `unknown_crawl_date` 建议下单前在立创页二次确认（自动推荐排序置于 `fresh_<=6mo` 之后）；9 颗 `pending_login`、2 颗 `pending_source`（`C6637747`/`C82868`）、150 秒演示视频与立创开源平台投稿均维持 `partial` 待人工补录。
- **前期算术原型说明**：`src/jlc_fabgate/cost.py` 中的整数分比较核心与 `fixtures/cost_cases.csv`（176,850 组算术校验）迁移自前期算术验证原型 `v0.1.0`，在此基础上演进为当前 `JLC FabGate v1.1.0`（规则 `2026-cn-v4.1`）国内站校准工程体系。
