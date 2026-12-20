# JLC FabGate 量化验收表（ACCEPTANCE.md）

> 严格遵循项目计划书 v4.1 原则：**未完成自动化测试与实证核验的项目一律如实标为“待人工补录”，绝不虚报通过。**

## 五段加权量化目标（总权重 100%）

| 编号与目标 | 权重 | 量化验收断言（单条命令机检） | 验证入口 | 当前状态 |
| --- | --- | --- | --- | --- |
| **G1：`.eprj3` 真实工程只读解析** | **20%** | 解析 ≥ 3 块真实 `.eprj3` 工程（v3.0 已本地实证 `prompt-badge-4layer`、`RA6E2`，v4.0 已本地复测 `NE555 呼吸灯 (CLI)`），长宽误差 ≤ 0.03 mm，多板提示、坏行精确定位、源工程 SHA-256 零变动 | `python -m unittest tests/test_parser.py tests/test_fixtures_e2e.py -v` | **机检已通过** |
| **G2：2026 国内站工艺与免费打样券门禁** | **20%** | 落实 `2026-cn-v4.1`：单/四/六层仅绿油、单面板禁沉金免费、**2026-08 取消喷锡券并由 OSP 替代**、6 层沉金免晒图与 1–4 层沉金免考试提示、`9.99/10/69.99/70/100/100.01 mm` 边界、10 层+ `<3.5 mil` `+30%`、超 60 cm / `<15 mm` / 飞针 ≥8000 / 锣槽 / 潮敏等经济型踢出与隐性加价 | `python -m unittest tests/test_fab_gates.py tests/test_fixtures_e2e.py -v` | **机检已通过**（官网图片表规则待登录核对） |
| **G3：488 料国内校准离线库核价与实单对账** | **20%** | 内置 `488` 颗料离线 SQLite 快照（`353` 基础 / `135` 扩展，`136.0 KB < 500 KB`，含 `catalog_meta` 表）+ `scripts/merge_muse_catalog.py` + `scripts/import_catalog_csv.py`；23 组 `D.json` 替换对零降级通过；176,850 组整数分算术全通过 + 双面 ¥400 构成与 `polarbear` 2023-09-21 公开实单差价费（¥135.42）预警 | `python scripts/run_acceptance.py` | **机检已通过**；2026-12 登录态核心对照报价截图与 9 颗 `pending_login` 料号复核 **待人工补录** |
| **G4：PCB 物理级 DFM 几何门禁** | **20%** | `check_pcb_dfm`（`dfm.py`）完整通过板边安全距（0.30/0.50 mm 与越界）、板框闭合性（0.05 mm 容差与多环）、IPC-2221 电源载流温升（外层 `1 oz` / 内层 `0.5 oz`）、未布线/单端悬空/并查集断路检查；`fixture6_dfm_geometry_traps` 全量命中 | `python -m unittest tests/test_dfm.py tests/test_fixtures_e2e.py -v` | **机检已通过**（注：`prompt-badge-4layer`、`RA6E2`、`NE555` v4.1 复测待本地备有原工程后补跑） |
| **G5：安全护栏与 AI 生态闭环交付** | **20%** | 阻容安全护栏精确归因（TI `LM1117` SNOS412Q `0.3–22 Ω` vs `AMS1117` `22 µF solid tantalum on the output`；ST `CD00221665` 晶振公式；Type-C `CC1/CC2` 二手引用说明）+ 防注入通过；CLI 与 stdio MCP 6 工具 1-to-1 对齐；`agent_actions` 闭环协议上线 | `python -m unittest tests/test_guardrails.py tests/test_mcp.py tests/test_dfm.py -v` | **机检已通过**；150 秒 1080p 演示视频与 AI 客户端录屏 **待人工补录** |

## 仓库发布与赛程交付进展

| 里程碑 / 交付项 | 当前状态 | 核验记录 / 备注 |
| --- | --- | --- |
| v3.0 / v4.0 核心工程（Stage 0–8）与双平台 CI | **已完成** | 已推送至 <https://github.com/HDWFAa/jlc-fabgate>（基线 `11ac79a`） |
| Stage 9：2026 国内站规则表与门禁升级（`B.json`） | **已完成** | `2026-cn-v4.1`；拆分 `layer_1`/`layer_2`、`HASL` 拒券、`OSP` 替代、10 层+ `+30%`、潮敏/沉板/夹板/超 60 cm/微割/飞针/锣槽预警 |
| Stage 10：费率拆解与差价费口径校准（`A.json`） | **已完成** | 清除 `one-less-reel` 与未核实 `¥200.53`；补充 `smt_rates_cn_meta`、双面起步 ¥400 提示、更新公开实单参考夹具（`polarbear` 2023-09-21） |
| Stage 11：离线库纠偏与扩容至 488 颗（`C.json` + `D.json`） | **已完成** | 修正 `C82942`/`C7171`/`C96446`/`C13585`/`C720477` + `C9002` 升级提示；增量合入 101 颗国内站实证扩展料（`353` 基础 / `135` 扩展，`136.0 KB`）；新增 23 组替换对回归 `tests/test_catalog_swaps.py` |
| Stage 12：Datasheet 归因精准化与文档更新（`E.json`） | **已完成** | `guardrails.py` 与 `mcp_server.py` 精确区分 TI `LM1117` 与 `AMS1117`，附注 ST `CD00221665` 与二手引用免责声明 |
| **P0 待人工补录**：国内站核心对照报价截图（闭环 G3） | **待人工补录** | 需登录嘉立创国内站，截取单面 20–40 种物料、扩展 >65%、`qty=5` 的经济型 vs 标准型明细（重点含**差价费**），回填 `fixtures/real_order_reconciliation.example.json` |
| **P1 待人工补录**：官网图片表规则 + 9 颗 `pending_login` 料号复核 | **待人工补录** | 核对 `server_guide_30669/53841` 图片表；登录 `jlc-smt.com` 复核 `C25776`、`C25111`、`C412944`、`C106258`、`C882568`、`C135339`、`C20353637`、`C20617584`、`C32713270`，并肉眼二次核对 `C7171`（`TAJA106K016RNJ`）及 `C307331`/`C19702` 现货状态 |
| **P2 待人工提交/补录**：立创开源平台投稿 + 150 秒演示视频（闭环 G5） | **待人工补录** | 投稿 `oshwhub.com/activities/ai-hardware-tool-ecosystem`（更新为 488 颗）并录屏回填 `README.md` |

## 一键复现验收命令

```bash
# 1. 重建离线 SQLite 快照并核验来源 SHA-256（或使用 scripts/merge_muse_catalog.py 复现 Muse 合入）
python scripts/build_catalog_snapshot.py

# 2. 运行全部单元测试（55 项）与 G1–G5 机检验收汇总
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
