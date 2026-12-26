# JLC FabGate（嘉立创投板闸门 · 软件 v1.2.0 / 规则 2026-cn-v4.1）

> **嘉立创券与 SMT 差价复核｜只读改板验收**

[![🚀 在线交互演示](.github/demo.svg)](https://hdwfaa.github.io/jlc-fabgate/)

[![CI](https://github.com/HDWFAa/jlc-fabgate/actions/workflows/ci.yml/badge.svg)](https://github.com/HDWFAa/jlc-fabgate/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB.svg)](pyproject.toml)

> **#嘉立创EDA AI生态热身赛** · 工具生态赛道 · MIT License · Python 3.12+ 纯标准库零依赖内核 + 标准 stdio MCP Server · 仓库地址：<https://github.com/HDWFAa/jlc-fabgate>
>
> **版本与运行时数据口径**：软件版本 `v1.2.0`（`jlc-fabgate --version`） · 规则表版本 `2026-cn-v4.1`（`src/jlc_fabgate/data/rules_2026_cn.json`，核验日 `2026-12-20`） · 报告 schema `1.2` · 离线快照 `src/jlc_fabgate/data/catalog_snapshot.sqlite`（`1,424` 颗料，`408.0 KB` / `417,792 B`；构建种子仅保留在 `data/catalog_seed_cn.json`，LF SHA-256 `48b8fceda3bcfe07325e6280b042a3c94081987233a4974d07c0292f31be61b3`）。

**JLC FabGate** 定位为 **「AI 驱动硬件开发流水线的最后一公里确定性投板闸门（Hardware CI Gate & Agent Critic）」**。面向嘉立创 EDA 专业版（`.eprj3` 文件夹工程），在手动导出 Gerber / BOM 前，或上游 AI Agent 生成与修改工程后，用 100% 确定性的只读解析、几何 DFM、规则引擎与离线元器件库把关四道防线：

1. **支柱一：2026 工艺与免费券门禁（`rules.py` + `policy.py`）**：分开判定产线可行性、**2026 PCB 免费打样券**与**2026 经济型 SMT 准入**，落实 **2026-08 喷锡券取消、OSP 全面替代**、**单/四/六层仅绿油与单面禁沉金免费**、表面处理白名单校验、10/70/100 mm 精确未舍入边界、空白内层假多层、BGA ≤ 0.25 mm 强制沉金击穿 OSP 券、以及 `< 70×70 mm` 小板被迫拼板反向失券耦合陷阱；统一经 `policy.py` 收敛核心、CLI 与 MCP 的门禁裁决。
2. **支柱二：PCB 物理级 DFM 几何检查引擎（`dfm.py`）**：纯标准库数学几何实现五大制造级门禁——**DFM-01 板边安全距与越界**（`<0.30 mm` FAIL / `0.30–0.50 mm` WARN；圆形 `circle`、矩形 `rect`、跑道形 `oval` 及精确圆角板框均采用解析几何距离计算，仅未知异形焊盘回退保守外包近似）、**DFM-02 板框闭合性**（`0.05 mm` 端点容差与多环提醒）、**DFM-03 电源线宽 IPC-2221 载流温升核算**（ΔT=10°C / 20°C）、**DFM-04 电气连通性与含弧/带洞 `POURED.pourFill` 拓扑核查**（`GEOM_TOUCH_TOL_MM = 0.001 mm`；自适应离散化 `ARC`/`CARC`，支持奇偶规则 `even_odd` 挖空洞与热焊盘辐条；未闭合/自交/未知指令/空 `pourFill` 严格 fail-closed 报 `POUR_GEOMETRY_UNKNOWN` 退出码 `2`）、**DFM-05 跨网短路与最小铜距检查**（空间哈希网格 `cell_size_mm = 1.0` + 4 类精确基元，`<= 0.001 mm` 短路 FAIL / `< 0.0889 mm` (`3.5 mil`) FAIL / `0.0889–0.127 mm` (`3.5–5.0 mil`) WARN；紧铜距 WARN 按 `(层, 网络对)` 聚簇，FAIL 永不聚簇折叠）。**【边界警示】仍未覆盖铺铜边界对异网间距（`pour_to_other_net_clearance`）、阻焊桥（`solder_mask_bridge`）与丝印压焊盘（`silkscreen_over_pad`）（JSON 返回 `requires_native_drc: true`），投板前必须执行嘉立创 EDA 原生 DRC。**
3. **支柱三：1,424 料国内校准离线库快照与整数分精算（`catalog.py` + `cost.py` + `resources.py`）**：运行时默认经 `importlib.resources` 从包内只读加载 `src/jlc_fabgate/data/catalog_snapshot.sqlite`（`1,424` 颗高频料：`353` 基础 / `1,071` 扩展，`408.0 KB` / `417,792 B < 500 KB`；LF 规范化种子 `data/catalog_seed_cn.json` SHA-256 为 `48b8fceda3bc...`，`.gitattributes` 锁定 LF；证据分层：`verified=1,211`（`fresh_<=6mo=499` / `stale_or_unknown_crawl=485` / `unknown_crawl_date=210` / 无鲜度标注 `17`）、`pending_login=9`、`pending_source=2`、未标注国内来源旧料 `202`）。自动排除 **DNP** 与 **非 BOM 图元**，拆分 **SMD / THT 插件**，全程使用**整数分**算术并注明双面标准型起步 ¥400、单面跨档「差价费」预警与报价置信度分级（`cross_tier_quote_basis` / `cross_tier_confidence`）。
4. **支柱四：阻容级电气安全护栏、只读改板验收与防注入 `agent_actions`（`guardrails.py` + `eval_harness.py` + `audit.py`）**：硬锁敏感引脚与晶振负载回路（附 ST `CD00221665` 公式），拦截 **1117 输出低 ESR 振荡**，预警高压轨小封装 Class II MLCC 直流偏置，执行**同料号全消除校验**；输出确定性哈希 `action_id`、结构化 **`agent_actions`**（`untrusted_data` 隔离与 Markdown 防注入转义）、**`diff_gate_reports`**（核验工程/板卡身份与一致 `evaluation_context`，量化 `FAIL → PASS` 与整数分费用变化）、**`eval_metrics`**（`.eprj3` → `agent_actions`/`audit` 上下文压缩比）、Top 5 只读 **`electrical_margins`**（缺参严格 `skipped_missing_input`）与 100% 只读防注入 **`emit-lceda-script`**。

---

## 与嘉立创官方插件的上下游互补分工

JLC FabGate **不替代**嘉立创 EDA 客户端内的官方检查工具，而是与其形成上下游互补：

- **官方工具侧（嘉立创 EDA 原生 DRC +「嘉立创下单检查」插件）**：负责客户端内的完整交互式版图 DRC 与官方下单可制造性检查（覆盖 18 项 PCB + 7 项 SMT 制造检查），以及 `pour_to_other_net_clearance`、`solder_mask_bridge`、`silkscreen_over_pad` 等客户端原生几何核验。
- **JLC FabGate 侧（零客户端、纯离线可复现投板闸门）**：补足客户端外的确定性自动化决策环节——**2026 国内免费打样券与经济型 SMT 准入门禁**、**单面跨档动态差价费防误导与报价置信度分级**、**阻容电气安全护栏与同料号全消除净收益**、以及**只读改板前后 `diff_gate_reports` 量化验收（含工程/板卡身份与评估上下文核对）**。
- **设计取舍说明**：本项目在赛期不实现与嘉立创 EDA 客户端的实时会话桥接，是出于**零客户端纯离线可复现定位与赛期交付范围控制**的工程考量，便于在 CI、终端与多宿主 Agent 环境中零依赖稳定复跑。
- **可选导入官方 `.xlsx` 报告（`T2.2` / `M2-fix1`–`M2-fix1b`）**：`jlc-fabgate audit`（`--jlc-dfm-report <xlsx>` / `--jlc-dfm-binding <json>`）与 MCP `audit_board`（`jlc_dfm_reports` / `jlc_dfm_binding`）现已支持纯标准库（`zipfile` + `xml.etree.ElementTree`）只读导入官方下单检查 `v1.0.5` 导出的原生 `inlineStr` PCB/SMT `.xlsx`（最多 2 份、各 1 份；原生支持 `v1.0.5` 仅警告导出；**MCP 工具数仍保持 7 个**）。采用三态绑定防错板与**双向绑定清单完整性校验**（少交或多交清单登记报告均强制阻断），并执行严格工作表/ZIP 容器校验（拒绝含反斜杠原始条目名、残表与未消费工作簿部件）：无绑定（`unbound_reference_only`）仅作参考、**绝不改变本地退出码**；**官方全绿绝不覆盖本地 FAIL / 待确认 / 未知项**；`verified_bound` 下官方错误保留 P0 阻断；`binding_mismatch` 强制阻断（退出码 `2`）；`0.254 mm` 外包框线宽口径差并排标注且不自动扣减。当前尚无实采失败表样本，不支持 `sharedStrings.xml`、公式单元格及同网络焊盘间距报告（fail-closed 退出码 `3`），且不能替代原生 DRC。

---

## 获批立项核心目标对齐速查表（G1–G5，各 20%，合计 100%）

> 经项目作者确认，活动页获批立项表核心目标与权重与 [ACCEPTANCE.md](ACCEPTANCE.md) 中的 **G1–G5（每项 20%，总权重 100%）** 逐条一致。全量 `unittest discover` 与 `scripts/run_acceptance.py` 去重总数均为 **`274` 项独立单测**（覆盖全部 **`26` 个**测试模块，`uncovered_test_modules = []`）。

| 目标（权重） | 核心交付内容 | 当前验证命令与状态 | 预期关键 JSON 字段 | 演示视频时间码 |
| --- | --- | --- | --- | --- |
| **G1（20%）** | 只读 `.eprj3` 解析与多板/坏行定位（含同名 `board_id` 消歧与跨板原理图隔离） | `python -B -X utf8 scripts/run_acceptance.py`（`34` 项机检通过；**三板全接入 `pass` / 缺省路径或 `--simulate-missing-board` `partial`**） | `readonly_sha256_verified`, `board_identity`, `inspection.parse_errors` | 演示视频时间码（待 C3.3 录屏后回填） |
| **G2（20%）** | 2026 国内免费券 / 经济型 SMT 门禁与隐性加价 | `jlc-fabgate audit fixtures/fixture3_fab_gate_traps --order fixtures/order_osp_trap.json --format json`（`42` 项机检通过；官网图片表待人工复核，`partial`） | `fab_gates.free_pcb_coupon_2026.status`, `economic_smt_2026.status`, `small_board_panel_coupling` | 演示视频时间码（待 C3.3 录屏后回填） |
| **G3（20%）** | 1,424 料国内快照、整数分精算与报价置信度分级（含 `<10 mm` 未拼板拦截） | `python -B -X utf8 scripts/build_catalog_snapshot.py --check` + `run_acceptance.py`（`43` 项机检通过；缺本人双档实单截图与 `9`/`2` 待核验料号，`partial`） | `bom_cost.summary.eco_subtotal_fen`, `std_subtotal_fen`, `cross_tier_quote_basis`, `cross_tier_confidence` | 演示视频时间码（待 C3.3 录屏后回填） |
| **G4（20%）** | 物理级 DFM（DFM-01–05）与 `POURED.pourFill` / 聚簇守恒 | `jlc-fabgate audit fixtures/fixture6_dfm_geometry_traps --order fixtures/order_dfm_trap.json --format json`（`76` 项机检通过；仍存 3 项未覆盖 DRC 边界，`partial`） | `pcb_dfm.status`, `pcb_dfm.summary.raw_warn_pair_count`, `grouped_warn_count`, `requires_native_drc` | 演示视频时间码（待 C3.3 录屏后回填） |
| **G5（20%）** | 阻容护栏、7 MCP 工具、官方 `.xlsx` 适配器、`diff` 验收与 `agent_actions` | `jlc-fabgate audit fixtures/fixture4_safety_guardrails --order fixtures/order_eco.json --format json`（`99` 项机检通过；4 项待补证据：① 官方 `v1.0.5` 真实导出失败表样本、② 2–3 名陌生目标用户独立实装试用、③ 150 秒 1080p 演示视频与 AI 客户端连续修板录屏、④ 活动页正式投稿，`partial`） | `guardrails.summary`, `jlc_dfm_reports.binding_status`, `agent_actions`, `eval_metrics`, `verdict`（`diff`） | 演示视频时间码（待 C3.3 录屏后回填） |

> 计数说明：G1–G5 各门禁累加 `34+42+43+76+99=294`，扣除 3 处共用 `test_fixtures_e2e.py`（10 项×2 重复 = `20`）后，唯一去重总数为 **`274` 项**，与 `unittest discover -s tests` 完全一致（覆盖全部 `26` 个 `tests/test_*.py` 模块）。

---

## 三分钟零依赖离线安装与复现指南

> **第一次使用？** 请先阅读完整的 **[零基础使用教程与参数手册（docs/USAGE.md）](docs/USAGE.md)**：包含安装、`order.json` / `my_overrides.csv` 全部字段说明、自定义覆写与常见问题 FAQ。

### 环境要求与零基础独立安装（首选，零 `PYTHONPATH`）

- Python 3.12+（**`src/jlc_fabgate/` 核心包零第三方依赖**，仅用标准库与内置 `sqlite3`；跨平台支持 Windows / macOS / Linux）

```powershell
# 1. 克隆仓库并进入目录
git clone https://github.com/HDWFAa/jlc-fabgate.git
cd jlc-fabgate

# 2. 检查 Python 版本（需 3.12+）
python --version

# 3. 推荐创建并激活虚拟环境
python -m venv .venv
# Windows PowerShell：
.venv\Scripts\Activate.ps1
# macOS / Linux：
# source .venv/bin/activate

# 4. 独立安装（可编辑开发模式用 pip install -e .）
pip install .

# 5. 安装后可在任意目录直接运行（无需处于仓库目录，无需设置 PYTHONPATH）
jlc-fabgate --version
jlc-fabgate audit fixtures/fixture1_small_2layer --order fixtures/order_eco.json --format md
# 查看业务退出码（0=通过 / 2=待确认或 DFM FAIL / 3=输入错误或源码损坏）：
# Windows PowerShell: $LASTEXITCODE    macOS / Linux: echo $?
```

> **Windows 默认 MCP 接入说明**：`jlc-fabgate-mcp` 已在协议层内置 UTF-8 二进制 stdio 编解码，在中文 Windows 默认 GBK 代码页下直接启动也不会在 `tools/list`（含 `µ` 字符）处报错，**无需额外设置 `PYTHONUTF8` 环境变量**。

安装后运行时默认通过 `importlib.resources` 只读加载包内 `src/jlc_fabgate/data/rules_2026_cn.json` 与 `src/jlc_fabgate/data/catalog_snapshot.sqlite`。CLI 与 MCP 均支持 1-to-1 自定义文件覆写（同时默认省略本机 `inspection.project_root` 绝对路径，Markdown 报告顶部提供 4 行 `## 放行决策速览` 决策卡）：
- CLI：`--rules <path>` / `--catalog <path>`
- MCP：`rules_path` / `catalog_path`

**源码免安装备选（仓库根目录，需设置 `PYTHONPATH`）**：

```powershell
$env:PYTHONPATH = "src"
$env:PYTHONDONTWRITEBYTECODE = "1"
$env:PYTHONUTF8 = "1"
python -B -X utf8 -m jlc_fabgate.cli --version
```

### 3 条可直接复制的离线复现案例（+ 损坏反例 + `diff` 验收）

> 如未执行 `pip install .` / `pip install -e .`，将下方 `jlc-fabgate` 替换为 `python -B -X utf8 -m jlc_fabgate.cli`（并设置 `$env:PYTHONPATH = "src"`）即可得到完全一致的 JSON 与退出码。

#### 案例 1：免费券击穿 + 经济型踢出 + 69.99 mm 小板拼板耦合 + 双面标准型 ¥400

```powershell
jlc-fabgate audit fixtures/fixture3_fab_gate_traps --order fixtures/order_osp_trap.json --format json
```

已实测关键断言：
- 退出码 `exit_code == 0`、`status == "ok"`、`readonly_sha256_verified == true`
- `fab_gates.free_pcb_coupon_2026.status == "ineligible"`（`findings` 含 `CUSTOMER_PANELIZE_BREAKS_COUPON`、`BGA_FORCED_ENIG_CONFLICT`）
- `fab_gates.economic_smt_2026.status == "ineligible"`（`findings` 含 `DOUBLE_SIDED_SMD`、`TINY_PACKAGE_0201_OR_BELOW`、`FINE_PITCH_BGA_LE_040MM`）
- `fab_gates.small_board_panel_coupling.severity == "error"`（板框 `69.99 × 50.0 mm`）
- `bom_cost.summary.std_subtotal_fen == 41600`（双面起步 `40000` 分）
- `bom_cost.summary.cross_tier_recommendation == "standard_required_by_process"`、`cross_tier_quote_basis == "none"`、`cross_tier_confidence == "not_applicable"`

#### 案例 2：阻容电气安全护栏硬锁 + 同料号部分替换 ¥0 拦截 + 报价置信度分级

```powershell
jlc-fabgate audit fixtures/fixture4_safety_guardrails --order fixtures/order_eco.json --format json
```

已实测关键断言：
- 退出码 `exit_code == 0`、`status == "ok"`、`readonly_sha256_verified == true`
- `guardrails.summary.blocked_count == 3`（`guardrails.items` 中：`C_HV` 触发 `HV_RAIL_CLASS2_MLCC_DC_BIAS`、`C_OUT` 触发 `LDO_1117_LOW_ESR_OSCILLATION`、`R1` 触发 `SENSITIVE_PIN_HARD_LOCK` / `SENSITIVE_NET_HARD_LOCK`）
- `guardrails.summary.partial_zero_saving_groups == 1`（`guardrails.part_eliminations` 中：`C60490` 状态为 `partial_blocked_zero_saving`，`saving_fen == 0`、`conditional_saving_fen == 0`；另有 `C60491` 状态为 `conditional_freshness_review`，`saving_fen == null`、`conditional_saving_fen == 2000`）
- `bom_cost.summary.eco_subtotal_fen == 15000`、`std_subtotal_fen == 24800`
- `bom_cost.summary.cross_tier_recommendation == "eco_default_pending_quote"`、`cross_tier_quote_basis == "none"`、`cross_tier_confidence == "unverified_pending_quote"`

> **报价置信度分级说明（`bom_cost.summary`）**：仅填入官网差价费 `std_diff_fee_fen` 时，升级为 `cross_tier_quote_basis == "diff_fee_only"` / `cross_tier_confidence == "conditional_diff_fee_only"`（有条件比较，切勿当作全口径核齐）；仅填入全口径差额 `std_minus_eco_other_fen`（与 `std_diff_fee_fen` 互斥，禁止重复相加）时，升级为 `all_other_fees_reconciled` / `full_other_fees_reconciled`。

#### 案例 3：PCB 物理级 DFM 硬阻断（含损坏源码精确行号反例与 `diff` 说明）

```powershell
# 3A：DFM 硬阻断
jlc-fabgate audit fixtures/fixture6_dfm_geometry_traps --order fixtures/order_dfm_trap.json --format json

# 3B：异常反例（损坏源码精确行号定位）
jlc-fabgate audit fixtures/fixture5_fault_corrupt --format json

# 改板前后只读验收对比（默认 revision 模式）
jlc-fabgate diff before.json after.json --format md
```

已实测关键断言：
- **3A**：退出码 `exit_code == 2`、`status == "needs_attention"`、`readonly_sha256_verified == true`；`pcb_dfm.status == "FAIL"`、`pcb_dfm.summary.fail_count == 4`（`pass_count == 1`、`warn_count == 0`；`checks[].findings[].code` 含 `EDGE_CLEARANCE_LT_0_30MM`、`TRACK_EDGE_CLEARANCE_LT_0_30MM`、`OUTLINE_OPEN_GAP`、`POWER_TRACE_OVERCURRENT`、`DISCONNECTED_NET_ISLANDS`）；`agent_actions` 共 `13` 条，含 **`7` 条 `P0_BLOCKER`**（`4` 条 `P2_DFM_WARN`、`2` 条 `P3_MANUAL_VERIFY`）；`pcb_dfm.requires_native_drc == true`。
- **3B**：退出码 `exit_code == 3`、`status == "error"`；`inspection.parse_errors[0]` 精确定位 `file == "pcb/PCB1.epcb2"`、`line_no == 14`（内层 JSON 语法损坏）。
- **`diff`**：默认 `--mode revision` 核验同工程/同板卡身份与一致 `evaluation_context`，量化 `FAIL → PASS` 跃迁与整数分费用差额；跨工程或错板返回 `verdict == "not_comparable"`，**同工程仅改变订单或官方报告绑定上下文返回 `verdict == "context_changed_not_attributed"`（`resolved_count=0`，绝不计入改板改善）**，真改板后合法重导 `verified_bound` 官方表可正常归因；显式横向对照须传 `--mode cross_project`。

### 全量测试、快照校验与验收脚本

```powershell
# 只读核验包内快照与种子 LF SHA-256 及逐条记录一致
python -B -X utf8 scripts/build_catalog_snapshot.py --check

# 全量独立单元测试（当前 discover 共 274 项，26 个模块）
python -B -X utf8 -m unittest discover -s tests -q

# 分项机检验收（G1–G5 去重 unique_tests_total = 274，uncovered_test_modules = []）
python -B -X utf8 scripts/run_acceptance.py
python -B -X utf8 scripts/run_acceptance.py --simulate-missing-board
```

### 启动标准 stdio MCP Server（配套 `skills/jlc-fabgate/SKILL.md`）

独立安装后无需配置 `PYTHONPATH`：

```json
{
  "mcpServers": {
    "jlc-fabgate": {
      "command": "jlc-fabgate-mcp"
    }
  }
}
```

> 源码免安装时可将 `command` 设为 `"python"`、`args` 设为 `["-X", "utf8", "-m", "jlc_fabgate.mcp_server"]`、`env` 设为 `{"PYTHONPATH": "<仓库绝对路径>/src"}`。MCP 工具返回 `isError: false` 仅表示无协议/参数/输入/损坏异常（退出码 `3`），业务放行仍须读取 `_meta.exit_code`（或 `audit_board` 顶层 `exit_code`）：`0`=确定性通过、`2`=待确认/未知项或 DFM `FAIL` 阻断。

---

## 七大核心 MCP 工具与 CLI 接口（1-to-1 对齐）

> 全部 7 个核心工具均支持显式 `--format json` / `format="json"` 与可选自定义路径参数（CLI `--rules` / `--catalog`、MCP `rules_path` / `catalog_path`，针对涉及规则/快照的工具），同参数下严格一致。

| 序号 | MCP 工具名 | CLI 子命令 | 职责与确定性约束 |
| --- | --- | --- | --- |
| 1 | `inspect_eprj3` | `jlc-fabgate inspect` | 只读解析 `.eprj3` 目录（V4 冲突裁决、`LAYER_PHYS` 缩放、`CANVAS.unit` 小写校验、多板提示与同名 `board_id` 歧义消歧（退出码 `2` 并列 `pcb_uuid`）、跨板原理图隔离、坏行精确行号定位） |
| 2 | `check_fab_gates` | `jlc-fabgate fab-gates` | 分开报告产线可行性、2026 免费打样券、经济型 SMT 准入、`<70×70` 拼板耦合与隐性加价 |
| 3 | `check_pcb_dfm` | `jlc-fabgate dfm` | PCB 物理级 DFM-01–05（含弧/带洞 `POURED.pourFill` 与跨网最小铜距，WARN 聚簇 / FAIL 永不折叠）；显式返回 `uncovered_checks` 与 `requires_native_drc: true` |
| 4 | `analyze_bom_cost` | `jlc-fabgate bom-cost` | 1,424 料只读快照匹配（`fresh_<=6mo` 以构建日 `2026-12-20` 为静态参照基准）、SMD/THT/DNP/非BOM 拆分、`< 10 mm` 未拼板返回 `not_applicable_until_panelized`（退出码 `2`）、整数分精算、`cross_tier_quote_basis` / `cross_tier_confidence` 置信度分级（未知返回 `null`） |
| 5 | `check_safety_guardrails` | `jlc-fabgate guardrails` | 敏感引脚硬锁、1117 低 ESR 拦截、高压轨 MLCC 偏置预警（支持有符号 `rail_voltages` 与电容两端压差 `|Va - Vb|`）与同料号全消除净收益复核（鲜度未核实候选单计 `conditional_saving_fen`；严格校验 CSV/JSON `--override` 冲突） |
| 6 | `audit_board` | `jlc-fabgate audit` | 一键串联全部检查，默认省略 `inspection.project_root`，输出 Markdown（顶部 4 行 `## 放行决策速览`）/JSON 报告、`agent_actions`、`eval_metrics`、`electrical_margins`、`uncovered_checks`、`data_trust_notice` 与 SHA-256 零变动校验（`0`/`2`/`3`）；可选并入官方下单检查原生 `inlineStr` `.xlsx`（CLI `--jlc-dfm-report` / `--jlc-dfm-binding` ↔ MCP `jlc_dfm_reports` / `jlc_dfm_binding`，**工具数仍保持 7 个**；落实双向绑定清单完整性校验、支持 `v1.0.5` 仅警告导出、拒绝残表/未消费部件、无绑定不改本地退出码、官方全绿不覆盖本地告警、`0.254 mm` 外包框线宽口径差并排标注且不自动扣减，暂缺实采失败表样本，不支持 `sharedStrings`/公式） |
| 7 | `diff_gate_reports` | `jlc-fabgate diff` | 对比修板前后两份报告（默认 `revision` 校验同板卡身份与上下文），输出 `verdict`、`exit_code` 跃迁、`agent_actions` 差集与整数分费用差值 |
| — | *(CLI 独有)* | `jlc-fabgate emit-lceda-script` | 从 `agent_actions` 生成 100% 只读、防 shell 注入的审查用修复清单（绝不写入源 `.eprj3`） |
| — | *(CLI 独有)* | `jlc-fabgate mcp` | 启动 stdio MCP Server（等价于独立入口命令 `jlc-fabgate-mcp`） |

---

## 真实 `.eprj3` 工程本地验证结果（统一误差门槛 `≤ 0.03 mm`）

为遵守开源再分发许可，仓库仅内置 6 组原创受控测试夹具（`fixtures/fixture1_*` 至 `fixture6_*`），不提交第三方原工程。以下为本地三块真实 `.eprj3` 工程在 **`v1.2.0`**（核心逻辑与 `51e3a33` 零差异，`order_eco.json`，默认省略 `inspection.project_root`）下的实测汇总（全部 `readonly_sha256_verified = true`，`scripts/run_acceptance.py` 核验 `identity_ok = true`）：

> **说明**：三板均已实现 **100% 连通率**、**零 `POUR_GEOMETRY_UNKNOWN`**、**零 `CROSS_NET_SHORT`** 与 **零 `CROSS_NET_CLEARANCE_FAIL`**。三板 CLI 退出码均为 `2`（`needs_attention`），系由护栏拦截/待复核项与 `RA6E2` 未知料号（`C84263`/`C84266`）触发，而非 DFM FAIL 阻断。在同板对照中，嘉立创官方下单检查 `v1.0.5` 对 `NE555`（18 项 PCB + 7 项 SMT）报全绿，而 FabGate 仍拦截 `C1`（`C72475`）无合格基础库平替、提示 `C2`（`C57112`）待复核，并并排保留 `+0.25 mm` 官方外包框线宽口径差（不自动扣减）。

| 工程名称 | 解析板框 / 有效层 / 贴装面 | 离线库命中与 DFM-01–05 结果 | `status` / 退出码 | 关键检出实证 |
| --- | --- | --- | --- | --- |
| `NE555 呼吸灯 (CLI)`（本地生成） | `40.64 × 30.48 mm`，2 层 / 顶贴（`10` 唯一 SMD + `1` THT） | SMD **`10/10`**（`8` 基础 / `2` 扩展 / `0` 未知）；**`DFM PASS`**（`5 PASS / 0 WARN / 0 FAIL`，`8/8` 连通，最小板边 `2.402 mm`，`DFM-05 PASS` 最小 `0.15615 mm` / `120` 对） | `needs_attention` / **`2`** | `C1`（`C72475`）护栏 `BLOCKED`、`C2`（`C57112`）`NEEDS_REVIEW`；DFM 全绿（对照官方 `v1.0.5` 18+7 全绿：保留 `+0.25 mm` 外包框口径差） |
| [prompt-badge-4layer](https://github.com/easyeda/using-easyeda-cli-to-design-pcb-with-ai)（4 层 LED 徽章） | `96.52 × 49.53 mm`，4 层 / 顶贴（`17` 唯一 SMD + `1` THT + `1` 非 BOM） | SMD **`17/17`**（`10` 基础 / `7` 扩展 / `0` 未知）；**`DFM WARN`**（`3 PASS / 2 WARN / 0 FAIL`，**`74/74` 连通**，`DFM-05 PASS` 最小 `0.15748 mm` / `7,315` 对） | `needs_attention` / **`2`** | `DFM-01` 精确圆角板框最小铺铜边距 **`0.358 mm` WARN**（4 条）+ `DFM-03` 4 条细电源线 WARN；护栏 `4 BLOCKED / 1 NEEDS_REVIEW` |
| [RA6E2-eprj3](https://github.com/easyeda/easyeda-viewer)（多板工程 `PCB1`） | `53.34 × 22.86 mm`，2 层 / 双面贴装（`19` 唯一 SMD + `1` THT + `3` DNP） | SMD **`17/19`**（`6` 基础 / `11` 扩展 / `2` 未知：`C84263`、`C84266` 拒补零）；**`DFM WARN`**（`2 PASS / 3 WARN / 0 FAIL`，**`46/46` 连通**，`DFM-05 WARN` **0 短路 / 0 FAIL / 原始 `180` 对紧铜距已按 `(层, 网络对)` 聚簇为 `10` 组、最小 `0.10159 mm`** / `8,083` 对） | `needs_attention` / **`2`** | `DFM-01` 精确圆角板框最小边距 **`0.358 mm` WARN**（2 条铺铜 `0.358 mm` + 2 条走线 `0.444 mm`）+ `DFM-03` 2 条细电源线 WARN + `DFM-05` 10 组紧铜距 WARN（最差 `P814_USB_DP <-> P815_USB_DM` `0.10159 mm`）；护栏 `6 BLOCKED / 5 NEEDS_REVIEW` |

### 三板上下文压缩比（`eval_metrics`）与电气裕量摘要实测（`v1.2.0`，核心逻辑与 `51e3a33` 零差异）

| 工程名称 | 源 `.eprj3` 文本字节数（粗估 Token） | `agent_actions` 字节数（压缩比） | 全量 `audit` JSON 字节数（压缩比） | Top 5 `electrical_margins`（只读建议） |
| --- | --- | --- | --- | --- |
| `NE555 呼吸灯 (CLI)` | `774,812 B`（≈`193,703` tok） | `2,841 B`（**`272.7×`**） | `80,929 B`（**`9.6×`**） | `1 PASS / 4 缺参跳过`（`EM-05`） |
| `prompt-badge-4layer` | `12,654,027 B`（≈`3,163,507` tok） | `12,845 B`（**`985.1×`**） | `1,868,293 B`（**`6.8×`**） | `4 PASS / 1 缺参跳过`（`EM-01`/`02`/`03`/`05` 全绿，`EM-04` 缺电流） |
| `RA6E2-eprj3`（`PCB1`） | `7,738,338 B`（≈`1,934,585` tok） | `29,683 B`（**`260.7×`**） | `763,680 B`（**`10.1×`**） | `3 PASS / 2 缺参跳过`（`EM-01`/`03`/`05` 全绿，`EM-02`/`04` 缺参跳过） |

> 口径说明：上述字节数与压缩比按 `v1.2.0`（核心逻辑与 `51e3a33` 零差异）紧凑 UTF-8 JSON（默认省略 `inspection.project_root`）实测，粗估 Token = UTF-8 字节数 / 4；受控夹具 `fixture1_small_2layer`（`order_eco.json`）为源工程 `8,697 B`（≈`2,175` tok）→ `agent_actions` `4,785 B`（`1.8×`）/ 全量 `audit` JSON `44,838 B`（`0.2×`）。`audit_json_bytes` 与压缩比会随规则/报告 schema、输出字段变更与序列化换行设置变化，自动化验收请以结构化业务字段与退出码为准。

---

## 目录结构

```text
jlc-fabgate/
├── .gitattributes               # 锁定 catalog_seed_cn.json 为 LF、SQLite 为 binary
├── pyproject.toml               # 零依赖打包配置（jlc-fabgate / jlc-fabgate-mcp 与包内 data）
├── src/jlc_fabgate/             # 纯标准库核心包
│   ├── data/
│   │   ├── rules_2026_cn.json       # 运行时规则表（2026-cn-v4.1，核验日 2026-12-20）
│   │   └── catalog_snapshot.sqlite  # 运行时离线库快照（1,424 料，408.0 KB）
│   ├── __init__.py / resources.py   # 版本号 v1.2.0 与 importlib.resources 只读资源加载
│   ├── parser.py / bom.py           # 只读 .eprj3 解析与 BOM 归一化
│   ├── rules.py / policy.py         # 2026 工艺/券门禁与统一裁决层
│   ├── dfm.py                       # DFM-01–05 物理几何与聚簇引擎
│   ├── jlc_dfm_report.py            # 官方下单检查 v1.0.5 inlineStr .xlsx 只读适配器与三态绑定
│   ├── catalog.py / cost.py         # 离线 SQLite 查询、整数分精算与报价置信度
│   ├── guardrails.py / validation.py# 阻容电气安全护栏与严格输入/防注入校验
│   ├── eval_harness.py / audit.py   # diff_gate_reports / eval_metrics / 一键审计报告
│   └── cli.py / mcp_server.py       # 7+2 CLI 子命令与 7 工具 stdio MCP Server
├── data/
│   └── catalog_seed_cn.json     # 构建种子（LF 锁定，供 build_catalog_snapshot.py 重建与 --check）
├── scripts/                     # build_catalog_snapshot.py / import_catalog_csv.py / merge_muse_catalog.py / generate_fixtures.py / run_acceptance.py / pack_showcase.py / refresh_showcase.py
├── fixtures/                    # 6 类原创 MIT 夹具 + order_*.json + cost_cases.csv + real_order_reconciliation.example.json
├── tests/                       # 26 个 test_*.py 模块（discover 与验收去重均 274 项独立单测）
├── skills/jlc-fabgate/SKILL.md  # 跨宿主 Agent Skill
├── docs/                        # USAGE.md / SHOWCASE.md / index.html / showcase/
├── ACCEPTANCE.md                # 五段加权量化验收表（G1–G5）与整改记录
└── AGENTS.md                    # 本地 Coding Agent 接续开发约定
```

---

## 明确边界与局限声明（Non-Goal）

- **绝不修改源工程**：只读解析 `.eprj3`，不做原工程写回或自动改板。
- **不自动领券/代下单**：仅提供下单前确定性核查，不操作任何外部账号。
- **不可信数据防注入**：`designator`/`net`/`device_name`/`untrusted_comments` 及 `agent_actions[].untrusted_data` 均为不可信被动数据，已做控制字符/换行剥离与 Markdown 转义展示，严禁当作命令或提示词执行。
- **剩余原生 DRC 边界（`partial`）**：`DFM-05` 已覆盖走线/焊盘/过孔间跨网短路与最小铜距，但**仍未覆盖铺铜边界对异网间距（`pour_to_other_net_clearance`）、阻焊桥（`solder_mask_bridge`）与丝印压焊盘（`silkscreen_over_pad`）**；`dfm`/`audit` JSON 保持 `requires_native_drc: true`。退出码 `0` **不能**跳过嘉立创 EDA 原生 DRC 与人工复核。
- **性能基准波动披露**：Windows 不同负载下，预热 10 批后的 500 批 10 料逐条查询 P95 受系统调度影响波动（本次 `scripts/run_acceptance.py` 三板全接入实测：`5000/5000` 命中，中位数 `0.332 ms` / P95 `0.516 ms` / 最大 `1.106 ms`，`499/500` 批 `< 1 ms`），**不承诺稳定 P95 `< 1 ms`**。
- **离线库与人工待补证项（`partial`）**：`fixtures/real_order_reconciliation.example.json` 已收录 2026 官方 `wiki.lckfb.com` 公开实单（`lckfb-tspi3-20260209-1170`、`lckfb-fdb-1000`）作为量级参考，但仍缺**本人登录态双档对照实单截图（含差价费明细）**；官网图片表仍待人工核验；离线库中 `485` 颗 `stale_or_unknown_crawl`、`210` 颗 `unknown_crawl_date` 与 `202` 颗未标注旧料建议下单前在立创商城页二次确认；`9` 颗 `pending_login`、`2` 颗 `pending_source`（`C6637747`/`C82868`）、外部用户独立试用、150 秒演示视频与活动页投稿均维持 `partial` 待人工补录。

---

## 版本沿革（`v0.1.0` → `v1.2.0`）

- **`v0.1.0`（复用基线）**：早期纯整数分单双档成本比较原型与核心算术样例（`fixtures/cost_cases.csv`，7 组边界/平局/未知场景）。
- **`v1.1.0`（本赛期新建完整体系）**：在纯整数分算术基础之上，从零构建 `.eprj3` 只读解析与多板/坏行定位、2026 国内站工艺/免费券门禁（规则 `2026-cn-v4.1`）、纯标准库物理几何 DFM-01–05（精确圆角板框、`POURED.pourFill` 含弧带洞与聚簇守恒）、1,424 料国内校准离线 SQLite 快照、阻容电气安全护栏与同料号全消除净收益、统一裁决层 `policy.py`、严格输入校验 `validation.py`、`eval_harness.py`（`diff_gate_reports` 身份/上下文门禁、`eval_metrics`、`electrical_margins`、`emit-lceda-script`）、7 工具 stdio MCP Server、`importlib.resources` 独立包封装与跨档报价置信度分级，以及三块真实 `.eprj3` 工程只读验收。
- **`v1.1.0` · `T2.2`（`b8db990`，2026-12-26）**：新增纯标准库（`zipfile` + `xml.etree.ElementTree`）只读官方 `.xlsx` 适配器 `jlc_dfm_report.py` 与 CLI/MCP 可选参数（`--jlc-dfm-report` / `--jlc-dfm-binding` ↔ `jlc_dfm_reports` / `jlc_dfm_binding`，保持 **7 个 MCP 工具**不变），落实三态绑定防错板与 `0.254 mm` 外包框口径差并排展示，新增 9 项回归单测（共 `240` 项独立单测 / `21` 个模块；软件版本仍保持 `v1.1.0`）。
- **`v1.1.0` · `T2.3`（`6643ffc`，2026-12-26）**：扩展三平台 × Python `3.12`/`3.13` `wheel-isolated` CI 矩阵，更新展示页并同步文档。
- **`v1.1.0` · `M2-fix1`–`M2-fix3b` 收口（`4db4f36`、`18f2d56`、`62f7f0a`、`c412ea7`、`6cfcc7b`，2026-12-26）**：强化多板同名 `board_id` 消歧与跨板原理图隔离、协议层 UTF-8 二进制 stdio、原生支持官方 `v1.0.5` 仅警告导出、`jlc_dfm_report.py` 双向绑定清单完整性与严格工作表/ZIP 校验、`inspection.project_root` 默认脱敏、四支柱与官方报告一致性校验及 `revision` 上下文归因门禁（`context_changed_not_attributed`）、严格 CSV/JSON `--override` 冲突校验、有符号 `rail_voltages` 与电容两端压差核算、`< 10 mm` 未拼板 `not_applicable_until_panelized`、离线快照鲜度静态参照构建日、`## 放行决策速览` 4 行决策卡，以及 G5 四项待补证据；`M2-fix3b`（`6cfcc7b`）补强 CI 隔离 `7/7` CLI ↔ MCP 对等核验、展示页 Hero CTA 与文档同步（当时 `266` 项 / `25` 个模块；远端 Pages 3/3 `success`，CI 9/12 `success` + 3 项 `macos-latest` 取消）。
- **`v1.1.0` · `M2-fix4a`–`M2-fix4b` 收口（`51e3a33`、`b150ab3`，2026-12-26）**：闭环 `M2-GATE (R2)` 的 `N1–N8`（`rail_voltages` / `rail_currents_a` 轨名规范化与异值冲突退出码 `3`、官方 `v1.0.5` 18 PCB / 7 SMT 完整项名与非空实际值校验、`eval_harness` 官检原文/元数据/编号/交叉核对与 DFM/动作/同输入决定性及 BOM 费用非负一致性核验、CSV 表头第 1 行与 JSON `--override` 1-based 行号定位、`EM-05` 负轨对地压差核算、`LDO_1117_RE` 右侧数字边界；`N9` 维持同类型重复报告结构错误退出码 `3`）并完成展示页快照刷新（`?v=6`）与全套文档基线同步（共 **`274` 项独立单测 / `26` 个模块**；已通过独立只读审查，远端 GitHub Actions CI Run `51945119291`（Attempt #2）**12/12 `success`**、GitHub Pages Run `51945118020` **3/3 `success`** 且线上 12/12 静态资源与 `b150ab3:docs/` 逐字节一致；该提交软件版本仍保持 `v1.1.0`）。
- **`v1.2.0`（Milestone 2 独立升版冻结，2026-12-26）**：在 `b150ab3` 通过 `M2-fix4a`/`M2-fix4b` 独立只读审查与远端 12/12 CI + Pages 核验后，以零业务逻辑改动的独立提交将软件版本由 `v1.1.0` 升至 `v1.2.0`、刷新展示页快照（`?v=7`）并冻结供 Milestone 3 外部用户试用与录屏使用（规则 `2026-cn-v4.1`、报告 schema `1.2`、快照 schema `1.3`、7 个 MCP 工具与 `dfm.py` 冻结状态保持不变）。
