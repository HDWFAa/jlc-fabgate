# JLC FabGate 量化验收表（ACCEPTANCE.md）

> 严格遵循项目原则：**未完成自动化测试、存在检查边界缺口或待人工补录的项目一律如实标为 `partial`，绝不虚报通过。**
>
> - **软件版本**：`v1.1.0`（`src/jlc_fabgate/__init__.py`、`pyproject.toml`）
> - **规则版本**：`2026-cn-v4.1`（`data/rules_2026_cn.json`，核验日 `2026-12-20`）
> - **当前本地基线**：在 [`6d0ed36`](https://github.com/HDWFAa/jlc-fabgate/commit/6d0ed36) 基线上完成 T1.0 工程卫生改动（`.gitattributes` 锁定 LF、`pyproject.toml` 移除未用 `mcp` 可选依赖、`cli.py` 收紧异常边界并新增 `--debug`、校准当前测试基线口径）；当前全量 `unittest discover` **`152/152`** 通过（`run_acceptance.py` `test_summary.unique_tests_total = 145`，不含新增 `tests/test_cli_errors.py` `7` 项）。

## 五段加权量化目标（总权重 100%）

> [!NOTE]
> **独立单测统计口径**：G1（`29`）、G2（`26`）、G4（`48`）共用 `tests/test_fixtures_e2e.py`（`10` 项），因此**各门禁 `tests_run` 不可直接相加**；`run_acceptance.py` 去重后的 `test_summary.unique_tests_total` 为 **`145`**（另 `tests/test_cli_errors.py` `7` 项未纳入门禁列表，全量 `unittest discover` 共 **`152`** 项）。

| 编号与目标 | 权重 | 量化验收断言（独立模块机检） | 验证入口 | 当前状态（`run_acceptance.py`） |
| --- | --- | --- | --- | --- |
| **G1：`.eprj3` 真实工程只读解析** | **20%** | 解析 ≥ 3 块真实 `.eprj3` 工程（通过环境变量注入本地路径复核 `NE555 呼吸灯 (CLI)`、`prompt-badge-4layer`、`RA6E2-eprj3` `PCB1`），**三板统一尺寸误差 ≤ `0.03 mm`**，逐板校验 `project_name`/`pcb_title`/`pcb_file`/有效铜层身份、空 `Footprint` 属性回退 `DEVICE.attributes.Footprint`、坏行精确定位与源工程 SHA-256 零变动 | `python -B -X utf8 -m unittest tests/test_parser.py tests/test_fixtures_e2e.py -v`（**`29/29`**） | **`pass`（三板全接入）/ `partial`（缺省路径）**（三板均 `readonly_sha256_verified = true`、`identity_ok = true`；`--simulate-missing-board` 如实报 `partial`） |
| **G2：2026 国内站工艺与免费打样券门禁** | **20%** | 落实 `2026-cn-v4.1`：单/四/六层仅绿油、单面板禁沉金免费、**2026-08 取消喷锡券并由 OSP 替代**、**`allowed_free_surface_finish` 白名单拦截**（未知值如 `OSPP` 标 `SURFACE_FINISH_UNKNOWN` 退出码 `2`；已知不支持值如 `IMMERSION_SILVER` 拒券）、6 层沉金免晒图与 1–4 层沉金免考试提示、`9.99/10/69.99/70/100/100.01 mm` 边界、10 层+ `<3.5 mil` `+30%`、超 60 cm / `<15 mm` / 飞针 ≥8000 / 锣槽 / 潮敏等经济型踢出与隐性加价 | `python -B -X utf8 -m unittest tests/test_fab_gates.py tests/test_fixtures_e2e.py -v`（**`26/26`**） | **`partial`**（机检通过；尚未在线核验官网现行免费券/SMT 最新政策条款与图片表规则） |
| **G3：1,424 料国内校准离线库核价与实单对账** | **20%** | 内置 `1,424` 颗料离线 SQLite 快照（`353` 基础 / `1,071` 扩展，`417,792 B` / `408.0 KB < 500 KB`，URL 追踪参数已规范化去参；**`catalog_seed_cn.json` 锁定 LF 行尾**，`source_sha256 = 48b8fceda3bcfe07325e6280b042a3c94081987233a4974d07c0292f31be61b3`）；`freshness` 分层：`verified = 1,211`（`fresh_<=6mo = 499` / `stale_or_unknown_crawl = 485` / `unknown_crawl_date = 210` / `freshness_untagged = 230` 含旧未标注 `202`、待核实 `11` 及未补抓取日期旧 verified `17`），`pending_login = 9` 与 `pending_source = 2`（`C6637747`/`C82868`）及 `C60490` 原状态严守不覆盖；`run_acceptance.py` 以 `file:...?mode=ro` 只读校验全表零差异并累计 500 批 `total_hits = 5000 / 5000`；23 组替换对零降级 + 176,850 组整数分算术全通过 + 合入 2026 官方 `wiki.lckfb.com` 公开实单参考（`lckfb-tspi3-20260209-1170`、`lckfb-fdb-1000`） | `python -B -X utf8 -m unittest tests/test_cost.py tests/test_catalog_swaps.py -v`（**`27/27`**）及 `python -B -X utf8 scripts/build_catalog_snapshot.py --check` | **`partial`**（机检通过；仍缺本人登录 `jlc-smt.com` 同板经济型 vs 标准型对照截图含差价费明细、9 颗 `pending_login` 与 2 颗 `pending_source` 核验；`stale_or_unknown_crawl`/`unknown_crawl_date` 自动推荐排在 `fresh_<=6mo` 之后并附二次确认提示；10 料逐条查询本次三板模式中位数 `0.574 ms` / P95 `1.058 ms` / 最大 `3.942 ms`（`463/500 < 1 ms`），**不承诺稳定 P95 `< 1 ms`**） |
| **G4：PCB 物理级 DFM 几何门禁** | **20%** | `check_pcb_dfm` 校验 `DFM-01`–`DFM-05`：板边安全距（0.30/0.50 mm；`circle`/`rect`/`oval` 均采用 `exact` 解析几何）、板框闭合性（0.05 mm 容差）、IPC-2221 电源载流温升、按层 Union-Find 连通性（含 `POURED.pourFill` 自适应弦高 `<= 0.005 mm` 圆弧离散化、奇偶规则多子路径挖空洞与热焊盘辐条；未闭合/自交/未知指令/空 `pourFill` 仍 fail-closed 报 `POUR_GEOMETRY_UNKNOWN` 退出码 `2`；修正内嵌封装 `CANVAS.originX/originY`）、以及 `DFM-05` 跨网短路与最小铜距（空间哈希网格 `1.0 mm` + 4 类精确基元，阈值 `0.001 / 0.0889 / 0.127 mm`）；JSON/Markdown/MCP/SKILL 全部显式声明 `uncovered_checks: ["pour_to_other_net_clearance", "solder_mask_bridge", "silkscreen_over_pad"]` 与 `requires_native_drc: true` | `python -B -X utf8 -m unittest tests/test_dfm.py tests/test_dfm_v5.py tests/test_fixtures_e2e.py -v`（**`48/48`**） | **`partial`（三种验收模式均退出码 `0`）**（三板均无 `POUR_GEOMETRY_UNKNOWN`、无 `CROSS_NET_SHORT`/`CROSS_NET_CLEARANCE_FAIL`；`prompt-badge-4layer` 与 `RA6E2` 为 `passed_with_warn`，且仍余 3 项未覆盖 DRC 边界） |
| **G5：安全护栏、CLI/MCP 7 工具、Eval Harness 与 AI 生态闭环** | **20%** | 阻容安全护栏精确归因（TI `LM1117` SNOS412Q `0.3–22 Ω` vs `AMS1117` `22 µF solid tantalum`；ST `CD00221665` 晶振公式；Type-C `CC1/CC2` 二手引用说明）；CLI 与 MCP 7 工具（新增第 7 工具 `diff_gate_reports` ↔ `jlc-fabgate diff`）共用 `validation.py` 严格校验，显式区分 `isError` 与 `_meta.exit_code`；`eval_metrics` 量化上下文压缩比；Top 5 `electrical_margins` 缺参严格标 `skipped_missing_input` 且不改变退出码；`emit-lceda-script` 100% 只读防 shell 注入且拒写源目录内；`agent_actions` 防换行/Markdown 标题注入 | `python -B -X utf8 -m unittest tests/test_guardrails.py tests/test_mcp.py tests/test_eval_harness.py -v`（**`35/35`**） | **`partial`**（机检通过；150 秒 1080p 演示视频、AI 客户端连续修板录屏与立创开源平台提交待人工补录） |

> [!WARNING]
> **检查边界、退出码与 `partial` 输出说明**
> - **剩余未覆盖 DRC 边界**：`DFM-05` 已覆盖走线/焊盘/过孔间的跨网短路与最小铜距；运行时 JSON 仍诚实返回 `uncovered_checks: ["pour_to_other_net_clearance", "solder_mask_bridge", "silkscreen_over_pad"]` 与 `requires_native_drc: true`，即使退出码为 `0` 也**不能**替代嘉立创 EDA 原生 DRC 与人工复核。
> - **CLI / MCP 一致性口径与退出码语义**：仅在**相同 `.eprj3` 工程参数（`project` + `--board` + `--order` + `--override`）及显式 JSON 输出（`--format json` / `format="json"`）**下保证 1-to-1 结构化一致；`bom-cost --counts` 与 `--bom` 为仅 CLI 独有的 v0.1.0 离线纯算术模式（不走工程准入与 DFM 分支）。退出码：`0`=确定性通过（允许 DFM WARN / P3 提示）、`2`=存在待确认/未知项或 DFM `FAIL` 阻断、`3`=输入路径/参数/`order_config` 错误或源码行损坏。MCP 协议层 `isError=false` 仍可能对应业务层 `_meta.exit_code=2`。
> - **性能披露**：Windows 不同负载下，预热 10 批后 500 批 10 料逐条查询 P95 实测可达 **`0.5–3.9 ms`**（Muse v2 1,424 料复测：默认模式中位数 `0.316 ms` / P95 `0.589 ms` / 最大 `11.611 ms`；模拟缺板中位数 `0.296 ms` / P95 `0.499 ms` / 最大 `0.906 ms`；三板全接入中位数 `0.574 ms` / P95 `1.058 ms` / 最大 `3.942 ms`；均 `5000/5000` 命中），如实披露，**不承诺稳定 P95 `< 1 ms`**。

> [!NOTE]
> **已保留的严格解析/硬化改动与三板验收口径**：
> - 工作区已保留全部硬化改动并完成最终 6 项收口（含 `P1-NEW-01` `std_diff_fee_*` 非负与 `rail_*` 对称校验、`P2-NEW-01` `POWER_TRACE_OVERCURRENT` 双坐标、`P2-NEW-02` 宽≠高 `ELLIPSE` 映射跑道形 `oval`、`P2-NEW-03` `bom_cost.summary` 非经济型/待确认分支清理、`P2-NEW-04` 文档与示例快照同步，以及 `run_acceptance.py` `G4` 区分已知曲线铺铜 fail-closed 与真阻断），合计 **`103/103`** 独立单测通过。
> - `parser.py` / `dfm.py` 对非法/未闭合/自交/未知指令/空 `pourFill` 铺铜仍严格 fail-closed 报 `POUR_GEOMETRY_UNKNOWN`（退出码 `2`）；对真实合法的含弧/带洞 `POURED.pourFill` 与热焊盘辐条已实现精确拓扑判定。
> - `scripts/run_acceptance.py` 三种模式（默认 / `--simulate-missing-board` / 三板全接入）均返回退出码 `0`、`all_automated_checks_passed = true`、`full_acceptance_status = "partial"`；三板全接入模式中 `G1 = pass`、`G2/G3/G4/G5 = partial`（`G4` 明确列出 `prompt-badge-4layer, RA6E2-eprj3` 的 `WARN` 复核与 3 项剩余未覆盖 DRC 检查）。当前 `run_acceptance.py` 去重单测为 **`145/145`**（全量 `unittest discover` 含 `tests/test_cli_errors.py` 为 **`152/152`**）；10 料查询历史三板模式中位数 `0.300 ms` / P95 `0.490 ms` / 最大 `1.384 ms`（默认模式中位数 `0.315 ms` / P95 `0.534 ms` / 最大 `1.237 ms`，均 `5000/5000` 命中）。

## 三块真实 `.eprj3` 工程本地只读复测汇总（统一误差门槛 `≤ 0.03 mm`）

| 工程名称 | 板卡身份校验（`selected_board`） | 实测尺寸 / 有效层 | 当前 `pcb_dfm` 状态与 `run_acceptance.py` 分类 | `dfm_summary` 关键指标 | `exit_code`（CLI 实测） | 只读 SHA-256 零变动 |
| --- | --- | --- | --- | --- | --- | --- |
| `NE555 呼吸灯 (CLI)` | `NE555 呼吸灯 (CLI)` / `PCB1` (`pcb/PCB1.epcb2`) ✓ | `40.64 × 30.48 mm` / 2 层 | **`DFM PASS`**（`board_status = passed`） | `5 PASS / 0 WARN / 0 FAIL`，`8/8` 连通，`DFM-05` 最小 `0.15615 mm`（120 对），`parse=19.4 ms / dfm=8.8 ms` | **`2`**（护栏 `needs_review=1`；DFM 本身 PASS） | `true` |
| `prompt-badge-4layer` | `prompt-badge-4layer` / `PCB1` (`pcb/PCB1.epcb2`) ✓ | `96.52 × 49.53 mm` / 4 层（误差 ≤ 0.03 mm） | **`DFM WARN（待人工复核，无 P0 阻断）`**（`board_status = passed_with_warn`） | `4 PASS / 1 WARN / 0 FAIL`，**`74/74` 连通**，`DFM-05 PASS` 最小 `0.15748 mm`（7,315 对），`dfm=858.9 ms` / `DFM-05=29.5 ms` | **`2`**（护栏 `needs_review=1`；DFM 无阻断） | `true` |
| `RA6E2-eprj3`（`PCB1`） | `RA6E2` / `PCB1` (`pcb/PCB1.epcb2`) ✓ | `53.34 × 22.86 mm` / 2 层 | **`DFM WARN（待人工复核，无 P0 阻断）`**（`board_status = passed_with_warn`） | `3 PASS / 2 WARN / 0 FAIL`，**`46/46` 连通**，`DFM-05 WARN` 0 短路/0 FAIL/1,017 WARN 最小 `0.10151 mm`（32,927 对），`dfm=407.3 ms` / `DFM-05=55.4 ms` | **`2`**（未知料号 `C84263`/`C84266` 与护栏 `needs_review=5`；DFM 无阻断） | `true` |

## 仓库发布与三阶段整改记录

| 阶段 / 里程碑 | 当前状态 | 核验记录 / 备注 |
| --- | --- | --- |
| v3.0 / v4.0–v4.1 基线（Stage 0–12）及 Codex 审计（`af89f79`、`4f1f2e7`） | **已完成** | 规则 `2026-cn-v4.1`、488 料国内站校准快照、铺铜几何容差 `GEOM_TOUCH_TOL_MM = 0.001 mm`、扁平多子路径拒绝、双面起步 ¥400、表面处理白名单 |
| **3 阶段整改 — 第 1–2 阶段**（解析器/DFM/规则/计费/护栏/离线库，`4005cf0`） | **已完成** | 对照 `easyeda-viewer` 修复底层镜像 `R(θ)·M_y` 并移除误叠加钻孔偏移（`prompt-badge-4layer` 最小板边 `1.165 → 0.965 mm`、`RA6E2` 断路 `8 → 0`）；DNP 物理铜焊盘计入 DFM-01/DFM-04；空 `ATTR Footprint` 回退 `DEVICE.attributes.Footprint`（`RA6E2` 悬空 `26 → 0`） |
| **3 阶段整改 — 第 3/3 阶段及最终收口（`541feea`）** | **已完成（人工/边界项维持 `partial`）** | 完成 `P1-06`/`P1-NEW-01`/`P1-07`/`P2-03`–`P2-05`/`P2-NEW-01`–`04` 全部整改与 G4 已知曲线铺铜 fail-closed 分类（`103/103`） |
| **Muse v2 国内库扩充与 2026 公开实单合入（`e5fea82`）** | **已完成（G3 维持 `partial`）** | 零冲突合入 `catalog_1000.json` 纯国内 `szlcsc.com` 1,197 条记录（`488 → 1,424`）；`NE555` 已核验料从 `3/10` 升至 `8/10`；独立单测升至 `106/106` |
| **v5.0 阶段 A：物理几何 DFM 攻坚（`6a48fc5`）** | **已完成（G4 维持 `partial`）** | 纯标准库实现含弧/带洞 `POURED.pourFill` 离散化（弦高 `<= 0.005 mm`、奇偶规则、`fill: false` 热焊盘辐条）、修正内嵌封装 `CANVAS.originX/originY`（`RA6E2 C0402` 消除 10 处误报短路与 23 处误报 FAIL）、新增 `DFM-05` 跨网短路与最小铜距检查（空间哈希 `1.0 mm` + 4 类精确基元，4 层板 29.5 ms）；清理 `fixture3/4/6` 合成走线短路；三板连通率 `8/8`、`74/74`、`46/46`，零误报短路；独立单测升至 `117/117` |
| **v5.0 阶段 B：AI-Native Hardware Eval Harness（本次提交）** | **已完成（G5 维持 `partial`）** | 新增 `eval_harness.py`（纯标准库零 `/100` 浮点）：`diff_gate_reports`（CLI `diff` + MCP 第 7 工具）、`eval_metrics`（三板压缩比实测 `NE555 279.9×` / `prompt-badge-4layer 1,433.1×` / `RA6E2 7.8×`）、Top 5 `electrical_margins`（只读建议不改退出码，缺参严格 `skipped_missing_input`）、`emit-lceda-script`（100% 只读防 shell 注入并拦截目录内 `--out`）；AST 扫描零第三方依赖与零 `/100` 浮点；独立单测升至 **`128/128`** |
| **P0 待人工补录**：国内站实单对照报价截图（闭环 G3） | **待人工补录（`partial`）** | 需登录嘉立创国内站，截取单面 20–40 种物料、扩展 >65%、`qty=5` 的经济型 vs 标准型明细（重点含**差价费**），回填 `fixtures/real_order_reconciliation.example.json` |
| **P1 待人工补录**：官网图片表规则 + 9 颗 `pending_login` + 2 颗 `pending_source` 复核 | **待人工补录（`partial`）** | 核对 `server_guide_30669/53841` 图片表；登录 `jlc-smt.com` 复核 9 颗 `pending_login`（`C106258`、`C135339`、`C20353637`、`C20617584`、`C25111`、`C25776`、`C32713270`、`C412944`、`C882568`），补录 `C6637747`/`C82868` 官方 `szlcsc.com` URL |
| **P2 待人工提交/补录**：立创开源平台投稿 + 150 秒演示视频（闭环 G5） | **待人工补录（`partial`）** | 投稿 `oshwhub.com/activities/ai-hardware-tool-ecosystem` 并录屏回填 `README.md` |

## 一键复现验收命令

```powershell
# 1. 只读校验已提交快照与种子 LF SHA-256 及逐条记录一致（不修改文件）
python -B -X utf8 scripts/build_catalog_snapshot.py --check

# 2. 全量独立单元测试（当前 discover 共 152 项；以实际运行输出为准）
$env:PYTHONDONTWRITEBYTECODE = "1"
python -B -X utf8 -m unittest discover -s tests -v

# 3. 验收脚本三种模式（缺省 / 模拟缺板 / 三板全接入）
python -B -X utf8 scripts/run_acceptance.py
python -B -X utf8 scripts/run_acceptance.py --simulate-missing-board

# 4. 检视 6 类受控夹具 CLI 输出与退出码（0 / 2 / 3）
$env:PYTHONPATH = "src"
python -X utf8 -m jlc_fabgate.cli audit fixtures/fixture1_small_2layer --order fixtures/order_eco.json --format md
python -X utf8 -m jlc_fabgate.cli audit fixtures/fixture2_complex_4layer_multiboard --format md
python -X utf8 -m jlc_fabgate.cli audit fixtures/fixture3_fab_gate_traps --order fixtures/order_osp_trap.json --format md
python -X utf8 -m jlc_fabgate.cli audit fixtures/fixture4_safety_guardrails --order fixtures/order_eco.json --format md
python -X utf8 -m jlc_fabgate.cli audit fixtures/fixture5_fault_corrupt --format md
python -X utf8 -m jlc_fabgate.cli audit fixtures/fixture5_fault_unknown_injection --format md
python -X utf8 -m jlc_fabgate.cli audit fixtures/fixture6_dfm_geometry_traps --order fixtures/order_dfm_trap.json --format md
```
