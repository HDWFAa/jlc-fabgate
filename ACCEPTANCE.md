# JLC FabGate 量化验收表（ACCEPTANCE.md）

> 严格遵循项目原则：**未完成自动化测试、存在检查边界缺口或待人工补录的项目一律如实标为 `partial`，绝不虚报通过。**
>
> - **立项对齐确认**：已由项目作者确认，立创活动页获批立项表的核心目标与权重**与本表 `G1–G5`（各 20%，合计 100%）逐条完全一致**。
> - **软件版本**：`v1.2.0`（`src/jlc_fabgate/__init__.py`、`pyproject.toml`）
> - **规则与快照路径（包内只读资源）**：规则版本 `2026-cn-v4.1`（`src/jlc_fabgate/data/rules_2026_cn.json`，核验日 `2026-12-20`）；离线库快照 `src/jlc_fabgate/data/catalog_snapshot.sqlite`（由根构建种子 `data/catalog_seed_cn.json` 生成，安装后经 `importlib.resources` 只读加载）。
> - **当前本地基线**：基于 [`b150ab3`](https://github.com/HDWFAa/jlc-fabgate/commit/b150ab3) 完成 `M2-release`（`v1.1.0 → v1.2.0` 独立升版冻结，衔接 `51e3a33` `M2-fix4a`、`6cfcc7b` `M2-fix3b` 与 `M2-GATE (R2)` 复测）；此前已合入 `b8db990`（`T2.2`）、`6643ffc`（`T2.3`）、`4db4f36`（`M2-fix1`）、`18f2d56`（`M2-fix1b`）、`62f7f0a`（`M2-fix2`）与 `c412ea7`（`M2-fix3a`）。全量 `unittest discover` **`274/274`** 通过，`run_acceptance.py` 去重 `test_summary.unique_tests_total = 274`（动态扫描全部 `26` 个 `tests/test_*.py` 模块，`uncovered_test_modules = []`）。

## 五段加权量化目标（总权重 100%）

> [!NOTE]
> **独立单测统计口径**：`scripts/run_acceptance.py` 已将仓库全部 **`26` 个** `tests/test_*.py` 模块完整归入 `G1–G5`；其中 `G1`（`34`）、`G2`（`42`）、`G4`（`76`）共用 `tests/test_fixtures_e2e.py`（`10` 项），因此**各门禁 `tests_run`（`34+42+43+76+99=294`）不可直接相加**，扣除 `2` 次重复（`20` 项）后应以去重后的 `test_summary.unique_tests_total = 274` 为准（与全量 `unittest discover` **`274`** 项完全一致，`uncovered_test_modules = []`）。

| 编号与目标 | 权重 | 量化验收断言（独立模块机检） | 验证入口 | 当前状态（`run_acceptance.py`） |
| --- | --- | --- | --- | --- |
| **G1：`.eprj3` 真实工程只读解析** | **20%** | 解析 ≥ 3 块真实 `.eprj3` 工程（通过环境变量注入本地路径复核 `NE555 呼吸灯 (CLI)`、`prompt-badge-4layer`、`RA6E2-eprj3` `PCB1`），**三板统一尺寸误差 ≤ `0.03 mm`**，逐板校验 `project_name`/`pcb_title`/`pcb_file`/有效铜层身份、同名 `board_id` 唯一身份消歧（退出码 `2` 并列 `pcb_uuid`）、跨板原理图隔离、空 `Footprint` 属性回退 `DEVICE.attributes.Footprint`、坏行精确定位、默认省略 `inspection.project_root` 与源工程 SHA-256 零变动 | `python -B -X utf8 -m unittest tests/test_parser.py tests/test_m2_fix1_contracts.py tests/test_fixtures_e2e.py -v`（**`34/34`**） | **`pass`（三板全接入）/ `partial`（缺省路径或模拟缺板）**（三板均 `readonly_sha256_verified = true`、`identity_ok = true`；缺省路径或 `--simulate-missing-board` 如实报 `partial`） |
| **G2：2026 国内站工艺与免费打样券门禁** | **20%** | 落实 `2026-cn-v4.1`（`policy.py` 统一判定与不可制造阻断、`validation.py` 严格白名单与 `difflib` 拼写建议、未舍入尺寸门禁）：单/四/六层仅绿油、单面板禁沉金免费、**2026-08 取消喷锡券并由 OSP 替代**、**`allowed_free_surface_finish` 白名单拦截**（未知值如 `OSPP` 标 `SURFACE_FINISH_UNKNOWN` 退出码 `2`；已知不支持值如 `IMMERSION_SILVER` 拒券）、6 层沉金免晒图与 1–4 层沉金免考试提示、`9.99/10/69.99/70/100/100.01 mm` 边界、10 层+ `<3.5 mil` `+30%`、超 60 cm / `<15 mm` / 飞针 ≥8000 / 锣槽 / 潮敏等经济型踢出与隐性加价 | `python -B -X utf8 -m unittest tests/test_fab_gates.py tests/test_order_config_validation.py tests/test_policy.py tests/test_fixtures_e2e.py -v`（**`42/42`**） | **`partial`**（机检通过；尚未在线核验官网现行免费券/SMT 最新政策条款与图片表规则） |
| **G3：1,424 料国内校准离线库核价与实单对账** | **20%** | 内置 `1,424` 颗料离线 SQLite 快照（`src/jlc_fabgate/data/catalog_snapshot.sqlite`，`353` 基础 / `1,071` 扩展，`417,792 B` / `408.0 KB < 500 KB`，URL 追踪参数已规范化去参；**根构建种子 `data/catalog_seed_cn.json` 锁定 LF 行尾**，`source_sha256 = 48b8fceda3bcfe07325e6280b042a3c94081987233a4974d07c0292f31be61b3`）；`freshness` 分层以快照构建日（`2026-12-20`）为静态参照基准：`verified = 1,211`（`fresh_<=6mo = 499` / `stale_or_unknown_crawl = 485` / `unknown_crawl_date = 210` / `freshness_untagged = 230` 含旧未标注 `202`、待核实 `11` 及未补抓取日期旧 verified `17`），`pending_login = 9` 与 `pending_source = 2`（`C6637747`/`C82868`）及 `C60490` 原状态严守不覆盖；`T2.1` 完成 `importlib.resources` 入包加载、`--rules`/`--catalog`（MCP `rules_path`/`catalog_path`）覆写与 `cross_tier_quote_basis` / `cross_tier_confidence` / `cross_tier_confidence_note` 分级；`< 10 mm` 未拼板返回 `not_applicable_until_panelized`（退出码 `2`）；`run_acceptance.py` 以 `file:...?mode=ro` 只读校验全表零差异并累计 500 批 `total_hits = 5000 / 5000`；23 组替换对零降级 + 176,850 组整数分算术全通过 + 合入 2026 官方 `wiki.lckfb.com` 公开实单参考（`lckfb-tspi3-20260209-1170`、`lckfb-fdb-1000`） | `python -B -X utf8 -m unittest tests/test_cost.py tests/test_catalog_swaps.py tests/test_packaging_and_cost_confidence.py tests/test_m1_fix2_invariants.py -v`（**`43/43`**）及 `python -B -X utf8 scripts/build_catalog_snapshot.py --check` | **`partial`**（机检通过；仍缺本人登录 `jlc-smt.com` 同板经济型 vs 标准型双档实单对账截图含差价费明细、9 颗 `pending_login` 与 2 颗 `pending_source` 核验；`stale_or_unknown_crawl`/`unknown_crawl_date` 自动推荐排在 `fresh_<=6mo` 之后并附二次确认提示；Windows 负载下 10 料逐条查询 P95 波动，**不承诺稳定 P95 `< 1 ms`**） |
| **G4：PCB 物理级 DFM 几何门禁** | **20%** | `check_pcb_dfm` 校验 `DFM-01`–`DFM-05`：精确圆角板框与板边安全距（0.30/0.50 mm；`circle`/`rect`/`oval` 解析几何、走线实体宽板边距与圆弧极值）、板框闭合性（0.05 mm 容差）、IPC-2221 电源载流温升、按层 Union-Find 连通性（含 `POURED.pourFill` 自适应弦高 `<= 0.005 mm` 圆弧离散化、奇偶规则多子路径挖空洞、热焊盘辐条与板框裁剪；板外路径排除出连通性；未闭合/自交/未知指令/空 `pourFill` 仍 fail-closed 报 `POUR_GEOMETRY_UNKNOWN` 退出码 `2`；修正内嵌封装 `CANVAS.originX/originY`）、以及 `DFM-05` 跨网短路与最小铜距（空间哈希网格 `1.0 mm` + 4 类精确基元，阈值 `0.001 / 0.0889 / 0.127 mm`，按 `(layer_id, net_lo, net_hi)` 聚簇 WARN 且绝不折叠/吞掉 FAIL，并由 `T2.0` 新增 3 项计数守恒回归单测锁死）；JSON/Markdown/MCP/SKILL 全部显式声明 `uncovered_checks: ["pour_to_other_net_clearance", "solder_mask_bridge", "silkscreen_over_pad"]` 与 `requires_native_drc: true` | `python -B -X utf8 -m unittest tests/test_dfm.py tests/test_dfm_v5.py tests/test_dfm_track_boundary.py tests/test_dfm_pour_and_arc_strict.py tests/test_m1_fix3_geometry.py tests/test_fixtures_e2e.py -v`（**`76/76`**） | **`partial`（三种验收模式均退出码 `0`）**（三板均无 `POUR_GEOMETRY_UNKNOWN`、无 `CROSS_NET_SHORT`/`CROSS_NET_CLEARANCE_FAIL`；`prompt-badge-4layer` 与 `RA6E2` 为 `passed_with_warn`，且仍余 3 项未覆盖 DRC 边界） |
| **G5：安全护栏、CLI/MCP 7 工具、官方 `.xlsx` 适配器、Eval Harness 与 AI 生态闭环** | **20%** | 阻容安全护栏精确归因（TI `LM1117` SNOS412Q `0.3–22 Ω` vs `AMS1117` `22 µF solid tantalum`；ST `CD00221665` 晶振公式；Type-C `CC1/CC2` 二手引用说明；`LDO_1117_RE` 右侧数字边界；支持有符号 `rail_voltages`、`EM-05` 负轨对地压差核算与电容两端压差）、`rail_voltages` / `rail_currents_a` 轨名规范化与异值冲突报错（退出码 `3`）、严格 CSV/JSON `--override` 冲突报错（CSV 表头第 1 行与 JSON 1-based 行号诊断）；CLI 与 MCP 7 工具（内置协议层 UTF-8 二进制 stdio、含 `diff_gate_reports` ↔ `jlc-fabgate diff`、`revision` 归因门禁阻断纯上下文/撤绑变更返回 `context_changed_not_attributed`、四支柱与官方报告一致性校验、`eval_harness` 官检原文标签/元数据/编号/交叉核对一致性 + DFM 明细/动作/同输入决定性核验 + BOM 费用非负一致性）共用 `validation.py` 严格校验，显式区分 `isError` 与 `_meta.exit_code`；`jlc_dfm_report.py` 落实双向绑定清单完整性校验、原生支持 `v1.0.5` 仅警告导出、完整 18 PCB / 7 SMT 检测项目名称表与非空实际值校验及严格 ZIP/工作表校验（暂缺实采失败表样本，不支持 `sharedStrings.xml`/公式/同网络焊盘间距且严格 fail-closed 退出码 `3`；无绑定绝不改本地退出码、官方全绿绝不覆盖本地告警）；Markdown 首屏新增 4 行 `## 放行决策速览`；`eval_metrics` 量化上下文压缩比；Top 5 `electrical_margins` 缺参严格标 `skipped_missing_input`；`emit-lceda-script` 100% 只读防 shell 注入且拒写源目录内；`agent_actions` 防换行/Markdown 标题注入 | `python -B -X utf8 -m unittest tests/test_guardrails.py tests/test_mcp.py tests/test_eval_harness.py tests/test_diff_identity_context.py tests/test_m1_fix4_diff_policy.py tests/test_cli_errors.py tests/test_jlc_dfm_report.py tests/test_m2_fix1b_contracts.py tests/test_m2_fix2_diff_integrity.py tests/test_m2_fix3a_contracts.py tests/test_m2_fix4_r2_closure.py -v`（**`99/99`**） | **`partial`**（机检通过；4 项机读 `missing_evidence`：① 嘉立创官方下单检查 `v1.0.5` 真实导出失败表样本待实采复验；② 2–3 名陌生目标用户独立实装试用记录待补录；③ 150 秒 1080p 中文字幕演示视频与真实 AI 客户端连续修板录屏待人工补录；④ 立创开源平台活动页正式提交选题待完成） |

> [!WARNING]
> **检查边界、退出码与 `partial` 输出说明**
> - **剩余未覆盖 DRC 边界**：`DFM-05` 已覆盖走线/焊盘/过孔间的跨网短路与最小铜距；运行时 JSON 仍诚实返回 `uncovered_checks: ["pour_to_other_net_clearance", "solder_mask_bridge", "silkscreen_over_pad"]` 与 `requires_native_drc: true`，即使退出码为 `0` 也**不能**替代嘉立创 EDA 原生 DRC 与人工复核。
> - **CLI / MCP 一致性口径与退出码语义**：仅在**相同 `.eprj3` 工程参数（`project` + `--board` + `--order` + `--override`）及显式 JSON 输出（`--format json` / `format="json"`）**下保证 1-to-1 结构化一致；`bom-cost --counts` 与 `--bom` 为仅 CLI 独有的 v0.1.0 离线纯算术模式（不走工程准入与 DFM 分支）。退出码：`0`=确定性通过（允许 DFM WARN / P3 提示）、`2`=存在待确认/未知项或 DFM `FAIL` 阻断、`3`=输入路径/参数/`order_config` 错误或源码行损坏。MCP 协议层 `isError=false` 仍可能对应业务层 `_meta.exit_code=2`。
> - **性能披露**：Windows 不同负载下，预热 10 批后 500 批 10 料逐条查询 P95 实测可达 **`0.5–3.9 ms`**（Muse v2 1,424 料复测：默认模式中位数 `0.316 ms` / P95 `0.589 ms` / 最大 `11.611 ms`；模拟缺板中位数 `0.296 ms` / P95 `0.499 ms` / 最大 `0.906 ms`；三板全接入中位数 `0.574 ms` / P95 `1.058 ms` / 最大 `3.942 ms`；均 `5000/5000` 命中），如实披露，**不承诺稳定 P95 `< 1 ms`**。

> [!NOTE]
> **已保留的严格解析/硬化改动与三板验收口径**：
> - 仓库已保留全部硬化改动与 Milestone 1（`T1.0`–`M1-fix4`）及 `T2.1`（`4e85c03`）收口：运行时数据经 `importlib.resources` 入包加载、支持 `--rules`/`--catalog`（MCP `rules_path`/`catalog_path`）、增加 `cross_tier_quote_basis` / `cross_tier_confidence` / `cross_tier_confidence_note` 分级、`wheel-isolated` CI，并保留严格 `pourFill`/圆角板框/走线实体宽板边距与身份门禁。
> - `parser.py` / `dfm.py` 对非法/未闭合/自交/未知指令/空 `pourFill` 铺铜仍严格 fail-closed 报 `POUR_GEOMETRY_UNKNOWN`（退出码 `2`）；对真实合法的含弧/带洞 `POURED.pourFill` 与热焊盘辐条已实现精确拓扑判定。
> - `scripts/run_acceptance.py` 三种模式（默认 / `--simulate-missing-board` / 三板全接入）均返回退出码 `0`、`all_automated_checks_passed = true`、`full_acceptance_status = "partial"`（且 `uncovered_test_modules = []`）；三板全接入模式中 `G1 = pass`、`G2/G3/G4/G5 = partial`（缺省路径与 `--simulate-missing-board` 下 `G1 = partial`；`G4` 明确列出 `prompt-badge-4layer, RA6E2-eprj3` 的 `WARN` 复核与 3 项剩余未覆盖 DRC 检查）。当前 `run_acceptance.py` 去重单测为 **`274/274`**（与全量 `unittest discover` **`274/274`** 完全一致，覆盖全部 `26` 个模块）。

## 三块真实 `.eprj3` 工程本地只读复测汇总（统一误差门槛 `≤ 0.03 mm`）

> 注：以下三板字节数与压缩比按 **`51e3a33`** 紧凑 UTF-8 JSON（`order_eco.json`，默认省略 `inspection.project_root`）实测；`audit_json_bytes` 与压缩比会随规则/报告 schema、输出字段变更与序列化换行设置变化，自动化验收请以结构化业务字段与退出码为准。受控夹具 `fixture1_small_2layer`（`order_eco.json`）对照：`8,697 B` → `agent_actions = 4,785 B`（`1.8×`）/ `audit JSON = 44,838 B`（`0.2×`）。

| 工程名称 | 板卡身份校验（`selected_board`） | 实测尺寸 / 有效层 | 当前 `pcb_dfm` 状态与 `run_acceptance.py` 分类 | `dfm_summary` 与上下文压缩比关键指标（`51e3a33` 口径实测） | `exit_code`（CLI 实测） | 只读 SHA-256 零变动 |
| --- | --- | --- | --- | --- | --- | --- |
| `NE555 呼吸灯 (CLI)` | `NE555 呼吸灯 (CLI)` / `PCB1` (`pcb/PCB1.epcb2`) ✓ | `40.64 × 30.48 mm` / 2 层 | **`DFM PASS`**（`board_status = passed`） | `5 PASS / 0 WARN / 0 FAIL`，`8/8` 连通，最小板边 `2.402 mm`，`DFM-05 PASS` 最小 `0.15615 mm`（120 对）；`agent_actions = 2,841 B`（`272.7×`），`audit JSON = 80,929 B`（`9.6×`） | **`2`**（护栏 `needs_review=1`；DFM 本身 PASS） | `true` |
| `prompt-badge-4layer` | `prompt-badge-4layer` / `PCB1` (`pcb/PCB1.epcb2`) ✓ | `96.52 × 49.53 mm` / 4 层（误差 ≤ 0.03 mm） | **`DFM WARN（待人工复核，无 P0 阻断）`**（`board_status = passed_with_warn`） | `3 PASS / 2 WARN / 0 FAIL`（`DFM-01` 精确圆角板框 4 条铺铜边距 `0.358 mm` WARN + `DFM-03` 4 条细电源线 WARN），**`74/74` 连通**，`DFM-05 PASS` 最小 `0.15748 mm`（7,315 对）；`agent_actions = 12,845 B`（`985.1×`），`audit JSON = 1,868,293 B`（`6.8×`） | **`2`**（护栏 `needs_review=1`；DFM 无阻断） | `true` |
| `RA6E2-eprj3`（`PCB1`） | `RA6E2` / `PCB1` (`pcb/PCB1.epcb2`) ✓ | `53.34 × 22.86 mm` / 2 层 | **`DFM WARN（待人工复核，无 P0 阻断）`**（`board_status = passed_with_warn`） | `2 PASS / 3 WARN / 0 FAIL`（`DFM-01` 精确圆角板框 2 条走线 `0.444 mm` + 2 条铺铜 `0.358 mm` WARN + `DFM-03` 2 条细电源线 WARN + **`DFM-05 WARN` 0 短路 / 0 FAIL / 原始 `180` 对已按 `(层, 网络对)` 聚簇为 `10` 组、最小 `0.10159 mm`**，共 `8,083` 对），**`46/46` 连通**；`agent_actions = 29,683 B`（`260.7×`），`audit JSON = 763,680 B`（`10.1×`） | **`2`**（未知料号 `C84263`/`C84266` 与护栏 `needs_review=5`；DFM 无阻断） | `true` |

## 仓库发布与整改记录

| 阶段 / 里程碑 | 当前状态 | 核验记录 / 备注 |
| --- | --- | --- |
| v3.0 / v4.0–v4.1 基线（Stage 0–12）及 Codex 审计（`af89f79`、`4f1f2e7`） | **已完成** | 规则 `2026-cn-v4.1`、488 料国内站校准快照、铺铜几何容差 `GEOM_TOUCH_TOL_MM = 0.001 mm`、扁平多子路径拒绝、双面起步 ¥400、表面处理白名单 |
| **3 阶段整改 — 第 1–2 阶段**（解析器/DFM/规则/计费/护栏/离线库，`4005cf0`） | **已完成** | 对照 `easyeda-viewer` 修复底层镜像 `R(θ)·M_y` 并移除误叠加钻孔偏移（`prompt-badge-4layer` 最小板边 `1.165 → 0.965 mm`、`RA6E2` 断路 `8 → 0`）；DNP 物理铜焊盘计入 DFM-01/DFM-04；空 `ATTR Footprint` 回退 `DEVICE.attributes.Footprint`（`RA6E2` 悬空 `26 → 0`） |
| **3 阶段整改 — 第 3/3 阶段及最终收口（`541feea`）** | **已完成（人工/边界项维持 `partial`）** | 完成 `P1-06`/`P1-NEW-01`/`P1-07`/`P2-03`–`P2-05`/`P2-NEW-01`–`04` 全部整改与 G4 已知曲线铺铜 fail-closed 分类（`103/103`） |
| **Muse v2 国内库扩充与 2026 公开实单合入（`e5fea82`）** | **已完成（G3 维持 `partial`）** | 零冲突合入 `catalog_1000.json` 纯国内 `szlcsc.com` 1,197 条记录（`488 → 1,424`）；`NE555` 已核验料从 `3/10` 升至 `8/10`；独立单测升至 `106/106` |
| **v5.0 阶段 A：物理几何 DFM 攻坚（`6a48fc5`）** | **已完成（G4 维持 `partial`）** | 纯标准库实现含弧/带洞 `POURED.pourFill` 离散化（弦高 `<= 0.005 mm`、奇偶规则、`fill: false` 热焊盘辐条）、修正内嵌封装 `CANVAS.originX/originY`（`RA6E2 C0402` 消除 10 处误报短路与 23 处误报 FAIL）、新增 `DFM-05` 跨网短路与最小铜距检查（空间哈希 `1.0 mm` + 4 类精确基元）；清理 `fixture3/4/6` 合成走线短路；三板连通率 `8/8`、`74/74`、`46/46`，零误报短路；独立单测升至 `117/117` |
| **v5.0 阶段 B：AI-Native Hardware Eval Harness（`60cbead`、`f6c0d3f`、`3510210`）** | **已完成（G5 维持 `partial`）** | 新增 `eval_harness.py`（纯标准库零 `/100` 浮点）：`diff_gate_reports`（CLI `diff` + MCP 第 7 工具）、`eval_metrics`（当前压缩比见上方三板实测表）、Top 5 `electrical_margins`、`emit-lceda-script`（100% 只读防 shell 注入）；`f6c0d3f` 补充铺铜孤岛拆分、自适应 `ARC` 走线与 `DFM-05` 按 `(层, 网络对)` WARN 聚簇；`3510210` 硬化 `diff`/裕量与有条件节省拆分 |
| **Milestone 1 · `T1.0` 工程卫生收口（`6bb17ee`，2026-12-22）** | **已完成** | `.gitattributes` 锁定 LF、`pyproject.toml` 移除未用 `mcp` 可选依赖、`cli.py` 收紧异常边界并新增 `--debug` |
| **Milestone 1 · `F02` 统一门禁策略层（`e8e44ea`，2026-12-22）** | **已完成** | 新增 `policy.py`，统一核心/CLI/MCP 门禁判定并阻断不可制造场景 |
| **Milestone 1 · `F04` 订单配置严格白名单（`b2f8072`，2026-12-23）** | **已完成** | `validation.py` 强制 `order_config` 白名单校验并附 `difflib` 拼写建议 |
| **Milestone 1 · `F03` `diff` 身份与上下文门禁（`9420ae1`，2026-12-23）** | **已完成** | `diff_gate_reports` 强制工程/板卡身份与评估上下文校验，支持 `revision` 与 `cross_project` 模式 |
| **Milestone 1 · `M1-fix1` 铺铜裁剪与严格弧解析（`01f94df`，2026-12-23）** | **已完成** | 修复 `P0-01`/`P0-02`/`P2-01`：强制铺铜板框裁剪与严格走线/圆弧解析 |
| **Milestone 1 · `M1-fix2` 尺寸/金额/报告完整性硬化（`0bcbfb9`，2026-12-23）** | **已完成** | 修复 `P1-01`–`P1-05`：未舍入尺寸门禁、精确 `Decimal` 转分与 `diff` 报告完整性校验 |
| **Milestone 1 · `F01` 走线实体宽板边距与板外连通过滤（`b026237`，2026-12-24）** | **已完成** | `DFM-01` 核查走线实体宽板边安全距（如 `fixture1` `4.928 mm`），`DFM-04` 将板外路径排除出连通性 |
| **Milestone 1 · `M1-fix3` 精确圆角板框与 Layer 11 账本（`66fc7ac`，2026-12-25）** | **已完成** | 修复 `P0-A/B/C`、`P1-D`：精确圆角板框（`badge`/`RA6E2` `0.358 mm`）、严格 `pourFill`、Layer 11 账本与圆弧极值 |
| **Milestone 1 · `M1-fix4` 空身份拦截与支柱复核（`91db099`，2026-12-25）** | **已完成** | 修复 `P1-E`、`P1-F`：跨工程 `diff` 拦截空板卡身份并经 `policy.py` 复核五段支柱 |
| **Milestone 2 · `T2.1` 运行时资源入包与报价置信度（`4e85c03`，2026-12-25）** | **已完成（G3 维持 `partial`）** | 运行时 `rules_2026_cn.json` 与 `catalog_snapshot.sqlite` 迁入 `src/jlc_fabgate/data/` 经 `importlib.resources` 加载；新增 `--rules`/`--catalog`（MCP `rules_path`/`catalog_path`）、`wheel-isolated` CI 及 `cross_tier_quote_basis` / `cross_tier_confidence` / `cross_tier_confidence_note` 分级 |
| **Milestone 2 · `T2.0` 文档对齐、20 模块覆盖与 `DFM-05` 守恒回归（`3c97901`，2026-12-25）** | **已完成（人工/边界项维持 `partial`）** | 对齐立项表 `G1–G5`、`README.md` 副标题与 3 条离线案例、补齐 `run_acceptance.py` 全部 20 模块覆盖与 `uncovered_test_modules` 检查、新增 `DFM-05` 3 项聚簇计数守恒回归单测并同步全部文档实测数字（`231/231`） |
| **Milestone 2 · `T2.2` 官方下单检查 `.xlsx` 只读适配器（`b8db990`，2026-12-26）** | **已完成（G5 维持 `partial`）** | 新增纯标准库 `jlc_dfm_report.py`（仅验证 `v1.0.5` 原生 `inlineStr` PCB/SMT `.xlsx` 通过样本，暂缺实采失败表样本；其余格式严格 fail-closed 退出码 `3`），接入 `audit` / MCP `audit_board`（保持 7 工具不变）与三态绑定、`0.254 mm` 外包框口径差并排标注、`policy.py` 单一裁决及 `tests/test_jlc_dfm_report.py` 9 项回归（**`240/240`**，21 模块） |
| **Milestone 2 · `T2.3` 三平台 CI 与展示页同步（`6643ffc`，2026-12-26）** | **已完成（人工/边界项维持 `partial`）** | `.github/workflows/ci.yml` 扩展 `test` 与 `wheel-isolated` 为三平台 × Python `3.12`/`3.13` 全矩阵并新增仓外合成 `.xlsx` CLI/MCP 1-to-1 与 `diff` 校验；`pyproject.toml` 增补 Python `3.13` classifier（版本保持 `1.1.0`）；刷新展示页 `evidence.js` 与差异化副标题并同步 `README.md` / `ACCEPTANCE.md` / `SKILL.md` / `AGENTS.md` |
| **Milestone 2 · `M2-fix1` 多板消歧、UTF-8 stdio 与警告报告（`4db4f36`，2026-12-26）** | **已完成（G1/G5 维持 `partial`）** | 同名 `board_id` 唯一身份消歧与跨板原理图隔离、协议层 UTF-8 二进制 stdio、原生支持官方 `v1.0.5` 仅警告导出与 `Add into BOM` 严格解析，新增 `tests/test_m2_fix1_contracts.py` |
| **Milestone 2 · `M2-fix1b` 双向绑定完整性与路径脱敏（`18f2d56`，2026-12-26）** | **已完成（G5 维持 `partial`）** | `jlc_dfm_report.py` 强制双向绑定清单完整性校验与严格工作表/ZIP 容器校验（拒绝残表与未消费部件），默认省略 `inspection.project_root`，新增 `tests/test_m2_fix1b_contracts.py` |
| **Milestone 2 · `M2-fix2` 四支柱一致性与修订归因门禁（`62f7f0a`，2026-12-26）** | **已完成（G5 维持 `partial`）** | `eval_harness.py` 校验四支柱与官方报告细项/摘要及 `jlc_dfm_reports_sha256` 一致性，`revision` 模式阻断纯上下文/撤绑变更归功（返回 `context_changed_not_attributed`），新增 `tests/test_m2_fix2_diff_integrity.py` |
| **Milestone 2 · `M2-fix3a` 输入契约、双极轨压、决策卡与 G5 证据清单（`c412ea7`，2026-12-26）** | **已完成（G5 维持 `partial`）** | 严格 CSV/JSON `--override` 冲突校验、`actual_quote` 非负分与溯源字段、有符号 `rail_voltages` 与电容两端压差、`< 10 mm` 未拼板 `not_applicable_until_panelized`、离线快照鲜度静态参照构建日、Markdown 顶部 4 行 `## 放行决策速览` 与 G5 4 项 `missing_evidence`，新增 `tests/test_m2_fix3a_contracts.py`（**`266/266`**，25 模块） |
| **Milestone 2 · `M2-fix3b` CI 隔离强化、展示页升级与文档零漂移收口（`6cfcc7b`，2026-12-26）** | **已完成（Pages 3/3；CI 9/12 + 3 项 `macos-latest` 取消）** | `.github/workflows/ci.yml` `wheel-isolated` 增补精确版本号、绑定正反例与撤绑 `diff`、无 `PYTHONUTF8` 裸二进制 MCP 冒烟及 `7/7` CLI ↔ MCP 对等校验；展示页 Hero CTA 提级、事实纠偏、`?v=5` 与 `evidence.js` 刷新；当时文档对齐 `c412ea7` / `266` / `25` 模块基线（软件版本保持 `v1.1.0`）。远端留痕：**GitHub Pages（run `51929522892`）3/3 `success` 且 12/12 逐字节一致；GitHub Actions CI（run `51929524132`）9/12 `success` + 3 项 `macos-latest` 因公共运行器池容量超时被取消，总结论 `failure`（历史取消不补算为通过）** |
| **M2-GATE (R2) 联合复测（`6cfcc7b`，2026-12-26）** | **`FIX_BEFORE_M3`（暂维持 `v1.1.0`）** | 原 R1 阻断与附录 A 全部 `CLOSED`（0×P0）；新检出 4×P1（`N1–N4`）+ 5×P2（`N5–N9`）及 3 项 `macos-latest` 运行器容量缺口 |
| **Milestone 2 · `M2-fix4a`（`51e3a33`，2026-12-26）** | **已完成（G5 维持 `partial`）** | 闭环 R2 `N1–N8`（`N9` 维持已发布结构错误退出码 `3`），新增 `tests/test_m2_fix4_r2_closure.py`（**`274/274`**，26 模块） |
| **Milestone 2 · `M2-fix4b`（`b150ab3`，2026-12-26）** | **已完成（CI 12/12；Pages 3/3）** | 刷新 `evidence.js`、`docs/index.html` `?v=6` 与全套文档基线至 `51e3a33` / `274` / `26` 模块（软件版本仍维持 `v1.1.0`）；远端 GitHub Actions CI Run `51945119291`（Attempt #2）**12/12 `success`**、GitHub Pages Run `51945118020` **3/3 `success`** 且线上 12/12 逐字节一致 |
| **Milestone 2 · `M2-release` 独立升版冻结（`v1.2.0`，2026-12-26）** | **本地机检通过（待推送验证远端 12/12 CI 与 Pages；Codex `M2-GATE R3` 因额度耗尽暂挂待补）** | 仅变更软件版本号（`1.1.0 → 1.2.0`）、重生成 `evidence.js`、递增 `?v=7` 与同步文档，核心代码与 `dfm.py` 零逻辑改动（规则 `2026-cn-v4.1`、报告 schema `1.2`、快照 schema `1.3` 与 7 MCP 工具不变）；`M2-fix4a`/`M2-fix4b` 已通过独立只读审查及 `b150ab3` 远端 12/12 CI，Codex `M2-GATE R3` 待额度恢复后在 `v1.2.0` 或后续终审补复核 |
| **P0 待人工补录**：国内站双档实单对照报价截图（闭环 G3） | **待人工补录（`partial`）** | 需登录嘉立创国内站，截取单面 20–40 种物料、扩展 >65%、`qty=5` 的经济型 vs 标准型明细（重点含**差价费**与全部其他费用差额），回填 `fixtures/real_order_reconciliation.example.json` |
| **P1 待人工补录**：官网图片表规则 + 9 颗 `pending_login` + 2 颗 `pending_source` 复核（G2/G3） | **待人工补录（`partial`）** | 核对 `server_guide_30669/53841` 图片表；登录 `jlc-smt.com` 复核 9 颗 `pending_login`（`C106258`、`C135339`、`C20353637`、`C20617584`、`C25111`、`C25776`、`C32713270`、`C412944`、`C882568`），补录 `C6637747`/`C82868` 官方 `szlcsc.com` URL |
| **P2 待人工提交/补录**：2–3 名外部用户独立试用 + 150 秒演示视频 + 立创开源平台正式投稿（闭环 G5） | **待人工补录（`partial`）** | 完成外部用户试用记录、150 秒演示视频录屏（回填 `README.md` 时间码）并提交 `oshwhub.com/activities/ai-hardware-tool-ecosystem` |

## 一键复现验收命令

```powershell
# 1. 只读校验已提交快照与种子 LF SHA-256 及逐条记录一致（不修改文件）
python -B -X utf8 scripts/build_catalog_snapshot.py --check

# 2. 全量独立单元测试（当前 discover 共 274 项，26 个模块；以实际运行输出为准）
$env:PYTHONDONTWRITEBYTECODE = "1"
$env:PYTHONUTF8 = "1"
python -B -X utf8 -m unittest discover -s tests -q

# 3. 验收脚本三种模式（缺省 / 模拟缺板 / 三板全接入）
python -B -X utf8 scripts/run_acceptance.py
python -B -X utf8 scripts/run_acceptance.py --simulate-missing-board
$env:JLC_FABGATE_PROMPT_BADGE_DIR = "<prompt-badge-4layer/board/rev3-4layer 路径>"
$env:JLC_FABGATE_RA6E2_DIR = "<RA6E2-eprj3 路径>"
python -B -X utf8 scripts/run_acceptance.py

# 4. 检视 6 类受控夹具 CLI 输出与退出码（0 / 2 / 3；pip install . / pip install -e . 后免 PYTHONPATH）
jlc-fabgate audit fixtures/fixture1_small_2layer --order fixtures/order_eco.json --format md
jlc-fabgate audit fixtures/fixture2_complex_4layer_multiboard --format md
jlc-fabgate audit fixtures/fixture3_fab_gate_traps --order fixtures/order_osp_trap.json --format md
jlc-fabgate audit fixtures/fixture4_safety_guardrails --order fixtures/order_eco.json --format md
jlc-fabgate audit fixtures/fixture5_fault_corrupt --format md
jlc-fabgate audit fixtures/fixture5_fault_unknown_injection --format md
jlc-fabgate audit fixtures/fixture6_dfm_geometry_traps --order fixtures/order_dfm_trap.json --format md
```
