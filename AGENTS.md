# JLC FabGate（投板闸门）开发约定（AGENTS.md）

先阅读仓库根目录的 `README.md` 与 `ACCEPTANCE.md`，运行 `python -B -X utf8 -m unittest discover -s tests -v` 确认现有基线全部通过，并检查 `git log` 保持真实连续的提交历史（严禁伪造或倒填 Commit 日期）。

## 核心架构与工程铁律

1. **零第三方依赖内核**：`src/jlc_fabgate/` 核心包（`parser` / `rules` / `policy` / `resources` / `catalog` / `bom` / `cost` / `dfm` / `jlc_dfm_report` / `guardrails` / `validation` / `eval_harness` / `audit` / `cli`）严格仅使用 Python 3.12+ 标准库与内置 `sqlite3`（`jlc_dfm_report` 仅使用纯标准库 `zipfile` + `xml.etree.ElementTree` 只读解析原生 `inlineStr` `.xlsx`）；包内运行时规则配置使用 JSON（`src/jlc_fabgate/data/rules_2026_cn.json`），离线库快照位于 `src/jlc_fabgate/data/catalog_snapshot.sqlite`（安装后经 `importlib.resources` 只读加载；仓库根 `data/catalog_seed_cn.json` 仅作构建种子），测试使用标准库 `unittest`；MCP 适配层单独隔离在 `mcp_server.py`。
2. **100% 只读解析与默认路径脱敏**：严禁修改任何输入 `.eprj3` 工程文件；解析测试必须校验目录 SHA-256 零变动；完整 `audit` / `audit_board` JSON 默认省略本机 `inspection.project_root` 绝对路径。
3. **整数分算术与绝不补零**：所有金额内部一律使用整数分（`int`），禁止使用浮点运算；未知库归属、未知优惠券数量、未知轨压一律返回 `None` / `"unknown"` 并返回退出码 `2`，绝不按 `0` 或基础库估算。对于单面经济型准入订单的官网差价费（`std_diff_fee_fen` / `std_minus_eco_other_fen`）：未录入时 `verified_x_fen` 与 `cross_tier_net_fen` 始终返回 `None`（绝不按 `0` 补零）并输出 `diff_fee_warning`（`P3_MANUAL_VERIFY`）；当纸面公式倾向切标准型（`theoretical_threshold_fen > 0`）却缺少实单差额时，同时置 `bom_cost.status = "unknown"` 并返回退出码 `2`；当经济型纸面已更优或持平时，输出 `eco_default_pending_quote`（退出码 `0`，且禁止建议切换标准型）。
4. **防差价费误导**：对于单面且满足经济型 SMT 准入的订单，在未提供官网实单差额前，禁止按纸面公式推荐切换标准型。
5. **诚实汇报**：未执行的检查或需人工登录官网/录屏的外部证据必须如实标为待验证/待补录，绝不虚报通过。
6. **许可证合规**：绝不将无再分发许可的第三方 `.eprj3` 原工程提交入本 MIT 仓库；所有提交夹具均须为自制受控夹具。
7. **官方 `.xlsx` 双向绑定完整性**：`jlc_dfm_report.py` 强制核验绑定清单登记报告与实传报告集合双向一致（少交或多交均返回 `binding_mismatch` 退出码 `2`），拒绝残表与未消费工作簿部件，且 `diff` 在 `revision` 模式下绝不把纯上下文/撤绑变更归功于改板。
