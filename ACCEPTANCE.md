# JLC FabGate 量化验收表（ACCEPTANCE.md）

> 严格遵循项目计划书 v4.1 原则：**未完成自动化测试与实证核验的项目一律如实标为 `partial` 或“待人工补录”，绝不虚报通过。**
>
> 当前远端基线：[`af89f79`](https://github.com/HDWFAa/jlc-fabgate/commit/af89f79)（全量 `58/58` 单测；三平台 CI [Run `#50617370376`](https://github.com/HDWFAa/jlc-fabgate/actions/runs/50617370376) 全绿）。

## 五段加权量化目标（总权重 100%）

| 编号与目标 | 权重 | 量化验收断言（独立模块机检） | 验证入口 | 当前状态（`run_acceptance.py`） |
| --- | --- | --- | --- | --- |
| **G1：`.eprj3` 真实工程只读解析** | **20%** | 解析 ≥ 3 块真实 `.eprj3` 工程（本机 `run_acceptance.py` 仅检出并复核 `NE555 呼吸灯 (CLI)`；`prompt-badge-4layer`、`RA6E2` 为历史 v3.0 实证），长宽误差 ≤ 0.03 mm，多板提示、坏行精确定位、源工程 SHA-256 零变动 | `python -X utf8 -m unittest tests/test_parser.py tests/test_fixtures_e2e.py -v`（**`13/13`**） | **`partial`**（机检通过；缺 `prompt-badge-4layer`、`RA6E2-eprj3` 同版本复核） |
| **G2：2026 国内站工艺与免费打样券门禁** | **20%** | 落实 `2026-cn-v4.1`：单/四/六层仅绿油、单面板禁沉金免费、**2026-08 取消喷锡券并由 OSP 替代**、6 层沉金免晒图与 1–4 层沉金免考试提示、`9.99/10/69.99/70/100/100.01 mm` 边界、10 层+ `<3.5 mil` `+30%`、超 60 cm / `<15 mm` / 飞针 ≥8000 / 锣槽 / 潮敏等经济型踢出与隐性加价 | `python -X utf8 -m unittest tests/test_fab_gates.py tests/test_fixtures_e2e.py -v`（**`17/17`**） | **`partial`**（机检通过；尚未在线核验官网现行免费券/SMT 最新政策条款与图片表规则） |
| **G3：488 料国内校准离线库核价与实单对账** | **20%** | 内置 `488` 颗料离线 SQLite 快照（`353` 基础 / `135` 扩展，`139,264 B` / `136.0 KB < 500 KB`，含 `catalog_meta` 表与 `PRAGMA integrity_check = ok`）+ `scripts/merge_muse_catalog.py` + `scripts/import_catalog_csv.py`；23 组 `D.json` 替换对零降级通过；176,850 组整数分算术全通过 + 双面 ¥400 构成与 `polarbear` 2023-09-21 公开实单差价费（¥135.42）预警；差价费缺失退出码矩阵已锁定（缺实单差额永不补零，纸面倾向标准型返回 `2`、经济型纸面已更优返回 `0`） | `python -X utf8 -m unittest tests/test_cost.py -v`（**`16/16`**）及 `python -X utf8 scripts/run_acceptance.py` | **`partial`**（机检通过；2026-12 登录态实单报价截图、9 颗 `pending_login` 料号复核待人工补录；500 批 10 料逐条查询中位数 ~`0.34 ms`，受磁盘/OS 抖动影响尾延迟实测 P95 `0.50–2.57 ms`，未稳定满足 P95 < 1 ms） |
| **G4：PCB 物理级 DFM 几何门禁** | **20%** | `check_pcb_dfm`（`dfm.py`）校验板边安全距（0.30/0.50 mm 与越界，宽高不等椭圆/跑道焊盘采用 `rotated_rect_bbox_conservative` 外包保守近似）、板框闭合性（0.05 mm 容差与多环）、IPC-2221 电源载流温升（外层 `1 oz` / 内层 `0.5 oz`）、以及按层 Union-Find 电气连通性（**P0 铺铜修复**：仅单子路径简单闭合无弧/无挖空实心铜区参与桥接，多子路径/含弧/空路径/遗留格式铺铜阻断报 `POUR_GEOMETRY_UNKNOWN` 退出码 `2`）；`fixture6_dfm_geometry_traps` 全量命中；正常夹具 `fixture1`/`fixture3`/`fixture4` 零同层异网重叠回归通过 | `python -X utf8 -m unittest tests/test_dfm.py tests/test_fixtures_e2e.py -v`（**`14/14`**） | **`partial`**（机检通过，`NE555 呼吸灯 (CLI)` 复测 `4/4 PASS`、`8/8` 网络连通；缺 `prompt-badge-4layer`、`RA6E2-eprj3` 复测，且**跨网短路未纳入检查范围**） |
| **G5：安全护栏与 AI 生态闭环交付** | **20%** | 阻容安全护栏精确归因（TI `LM1117` SNOS412Q `0.3–22 Ω` vs `AMS1117` `22 µF solid tantalum on the output`；ST `CD00221665` 晶振公式；Type-C `CC1/CC2` 二手引用说明）+ 防注入通过；CLI 与 stdio MCP 6 工具 1-to-1 对齐；`agent_actions` 闭环协议上线（区分 `POUR_GEOMETRY_UNKNOWN` 与常规断路修复建议） | `python -X utf8 -m unittest tests/test_guardrails.py tests/test_mcp.py -v`（**`8/8`**） | **`partial`**（机检通过；150 秒 1080p 演示视频、AI 客户端连续修板录屏与立创开源平台提交待人工补录） |

> [!WARNING]
> **检查边界与 `run_acceptance.py` `partial` 输出说明**
> - **跨网短路未纳入检查边界**：当前 `DFM-01`–`DFM-04` **未覆盖同层异网铜距/走线重叠（跨网短路）**。退出码 `0` **不能**替代嘉立创 EDA 原生 DRC 与人工复核，投板前仍必须执行原生 DRC。
> - **`scripts/run_acceptance.py` 不复用单一布尔值**：G1–G5 各自运行独立测试模块，同时探测 3 块真实工程路径（支持 `--simulate-missing-board` 自检缺板分支）、执行 SQLite `PRAGMA integrity_check` 与预热 10 批后的 500 批 10 料查询基准。只要任一门禁存在未复测工程、未核验政策条款、待补录实单/视频或检查边界缺口，`all_automated_checks_passed` 可为 `true`，但对应门禁与顶层 **`full_acceptance_status` 一律输出 `"partial"`** 并列出 `missing_evidence`。

## 仓库发布与赛程交付进展

| 里程碑 / 交付项 | 当前状态 | 核验记录 / 备注 |
| --- | --- | --- |
| v3.0 / v4.0 核心工程（Stage 0–8）与双平台 CI | **已完成** | 已推送至 <https://github.com/HDWFAa/jlc-fabgate>（基线 `11ac79a`） |
| Stage 9：2026 国内站规则表与门禁升级（`B.json`） | **已完成** | `2026-cn-v4.1`；拆分 `layer_1`/`layer_2`、`HASL` 拒券、`OSP` 替代、10 层+ `+30%`、潮敏/沉板/夹板/超 60 cm/微割/飞针/锣槽预警 |
| Stage 10：费率拆解与差价费口径校准（`A.json`） | **已完成** | 清除 `one-less-reel` 与未核实 `¥200.53`；补充 `smt_rates_cn_meta`、双面起步 ¥400 提示、更新公开实单参考夹具（`polarbear` 2023-09-21） |
| Stage 11：离线库纠偏与扩容至 488 颗（`C.json` + `D.json`） | **已完成** | 修正 `C82942`/`C7171`/`C96446`/`C13585`/`C720477` + `C9002` 升级提示；增量合入 101 颗国内站实证扩展料（`353` 基础 / `135` 扩展，`136.0 KB`）；新增 23 组替换对回归 `tests/test_catalog_swaps.py` |
| Stage 12：Datasheet 归因精准化与文档更新（`E.json`） | **已完成** | `guardrails.py` 与 `mcp_server.py` 精确区分 TI `LM1117` 与 `AMS1117`，附注 ST `CD00221665` 与二手引用免责声明 |
| Codex 核查整改（`af89f79`） | **已完成** | **P0**：删除 `dfm.py` 见同名铺铜即跳过连通分析的捷径，在 `parser.py` 新增 `_extract_pour_geometry_mm` / `_polygon_from_single_path_mil`，未知/多子路径/含弧铺铜报 `POUR_GEOMETRY_UNKNOWN`（退出码 `2`）；**P1**：修复 `fixture1`/`fixture4` 异网重叠并补齐 `fixture3` 内层 15 `GND` 铺铜过孔，统一 `AGENTS.md` 差价费退出码契约并新增 4 场景矩阵测试，重写 `run_acceptance.py` 分项输出 `partial` 与 `missing_evidence`；**P2**：新增 `raw_pad_type` / `rotated_rect_bbox_conservative` 近似标注与 500 批预热查询基准；三平台 CI [Run `#50617370376`](https://github.com/HDWFAa/jlc-fabgate/actions/runs/50617370376) 全绿 |
| **P0 待人工补录**：国内站核心对照报价截图（闭环 G3） | **待人工补录** | 需登录嘉立创国内站，截取单面 20–40 种物料、扩展 >65%、`qty=5` 的经济型 vs 标准型明细（重点含**差价费**），回填 `fixtures/real_order_reconciliation.example.json` |
| **P1 待人工补录**：官网图片表规则 + 9 颗 `pending_login` 料号复核 | **待人工补录** | 核对 `server_guide_30669/53841` 图片表；登录 `jlc-smt.com` 复核 `C25776`、`C25111`、`C412944`、`C106258`、`C882568`、`C135339`、`C20353637`、`C20617584`、`C32713270`，并肉眼二次核对 `C7171`（`TAJA106K016RNJ`）及 `C307331`/`C19702` 现货状态 |
| **P2 待人工提交/补录**：立创开源平台投稿 + 150 秒演示视频（闭环 G5） | **待人工补录** | 投稿 `oshwhub.com/activities/ai-hardware-tool-ecosystem`（更新为 488 颗）并录屏回填 `README.md` |

## 一键复现验收命令

```bash
# 1. 重建离线 SQLite 快照并核验来源 SHA-256（或使用 scripts/merge_muse_catalog.py 复现 Muse 合入）
python scripts/build_catalog_snapshot.py

# 2. 运行全部单元测试（58 项）与 G1–G5 分项机检验收汇总（输出 full_acceptance_status 与 missing_evidence）
python -X utf8 -m unittest discover -s tests -v
python -X utf8 scripts/run_acceptance.py
# 验证缺失真实工程路径时的 partial 报告分支
python -X utf8 scripts/run_acceptance.py --simulate-missing-board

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
