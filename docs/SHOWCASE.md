# JLC FabGate 展示页维护指南

直接用浏览器打开 [index.html](index.html)。页面使用原生 HTML、CSS 和 JavaScript，图片与检查结果都在本地。只有访问 GitHub 相关链接以及首次克隆仓库需要联网。

更新脚本、样式或数据后，发布新版时同步递增 `index.html` 头部引用的 `?v=7` 版本号，避免浏览器继续使用旧的缓存。单文件打包会自动去掉这些标记。

## 常改的内容在哪里

| 想改什么 | 编辑位置 |
| --- | --- |
| 首屏标题、简介、导航或版块顺序 | [index.html](index.html) |
| 检查项解读、工程问答、实板案例、复制命令 | [showcase/content.js](showcase/content.js) 中的 `checks`、`revised`、`methods`、`boards`、`commands` |
| 颜色、字体、布局和手机断点 | [showcase/style.css](showcase/style.css)，主色为 `--blue` |
| 首屏的 PCB 分层示意图和标志 | [layers.js](showcase/layers.js) 绘制三层 SVG，标注和引线在 `index.html` 的 `.assembly` 内。无脚本环境使用 [pcb.webp](showcase/pcb.webp)，标志见 [mark.svg](showcase/mark.svg) |
| 板层间距、断路光点和对比播放控件 | [motion.js](showcase/motion.js) 中的 `displayLayers`、`traceRenderer`、`createDfmPlayer` |
| 五项 DFM 的画面、时长和前后对比读数 | [scenes.js](showcase/scenes.js) 中的 `createDfmScenes`。每项的 `duration` 是单份样板的毫秒数，`reading` 从报告取值 |
| Agent 复检步骤、各步解读、换料试算交互 | [experiments.js](showcase/experiments.js) 的 `replayStages`、`displayReplay` 和 `displaySwaps`，样式见 [experiments.css](showcase/experiments.css) |
| 按钮、导航、报告下载和切换行为 | [showcase/app.js](showcase/app.js) |
| 测试数、料库条目数、MCP 工具数、版本、两份 DFM 报告、复检记录与试算金额 | 用下方命令刷新 [evidence.js](showcase/evidence.js) |

例如要加一块板，在 `content.js` 的 `boards` 内复制一条记录，改成已核实的工程名、尺寸、连通数、料号命中数、DFM 状态与人工复核原因。保存并刷新页面，桌面表格与手机布局会同步更新。记得同步修改 `index.html` 中提到板卡数量和整板退出码的句子。

## 分层图和检查演示怎么改

- 首屏加载时自动展开一次，耗时 2.4 秒。再次点击按钮用时 0.85 秒。拖动滑块可随时接管展开程度。修改 `layers.js` 的 `parts` 可调整元件位置，板面坐标范围为 424 × 229。调整投影或层间距后，检查展开时三处标注是否对齐。标注使用 640 × 520 的画面坐标。
- 检查演示默认选中 DFM-04。可以用 [板框闭合](index.html?check=DFM-02#demo) 这样的链接直达单项，把 `check` 改成对应编号即可。首次进入视口、手动选择样板或换项，只演示当前样板。
- 单份样板演示中点击「暂停」再「继续」，会停在该样板的结论。点击「播放对比」或回放图标可连续演示修正前后。进度条恰好停在中点时显示修正前的最后一帧，越过中点才切换报告。拖动后暂停，可选择半速继续。打开报告或滚出视口会暂停对比。画面、判定和下载共用 `app.js` 的 `samples` 切换逻辑。
- DFM-01、02、03、05 分别由 `drawEdge`、`drawOutline`、`drawPower`、`drawPairs` 在 `#plot` 中绘制，坐标范围为 720 × 420。DFM-03 的 10 °C 和 20 °C 分别使用报告里对应的载流估算和余量。切换温升只改变展示的数值，原始报告不变。
- DFM-05 按 J1、U1、R1 分区展示。每一对的示意位置和名称在 `candidates` 中手工对应第 6 组样板。报告只提供总数，更换样板时须重新核对候选配对。两份报告的全板最小铜距都没有数值，0.127 mm 是候选搜索半径。
- 断路局部图在 `index.html` 的 `#trace` 内，`#u1-r1` 和 `#r1-r2` 同时定义高亮轨迹与光点路径。图上位置按第 6 组样例手工示意，网络计数从报告读取。修改故障样例时要同步核对焊盘名、图形和文字。
- 系统开启「减少动态效果」时，页面直接显示展开状态和当前结论。仍可手动收放板层和播放两份静态结果的对比。

## Agent 回放与换料试算

- [Agent 复检](index.html#agent) 使用第 6 组样板。刷新脚本在本机直接调用 MCP 的 `tools/call` 处理函数，依次执行两次 `audit_board` 和一次 `diff_gate_reports`。第二步展开的是首次审查返回的 `agent_actions`，位号与修改说明对应 `comparison_board` 生成的对照板。引导语和逐步解读是演示文案，页面不连接模型或外部客户端。
- 回放首次进入视口时启动，前三步各停留 4 秒，最后停在两份报告的差异。修改 `displayReplay` 里的 `duration` 可改变单步毫秒数。点步骤、查看记录、离开画面均可暂停。减少动态效果时默认显示最后一步。
- [换料试算](index.html#bom) 从第 1 组样板和 `order_eco.json` 读取两组独立的扩展料替换方案。此订单整盘料券为 0，两个候选料号和原料号各自不同。脚本用 `cost.compare` 按选择 0、1、2 种分别生成整数分小计，校对全选结果与安全检查报告一致。页面只展示起步费和换料费。两组候选都需复核库别与参数，预计节省与已核实节省分开显示。
- 换料试算下方的电容案例单独取自第 4 组样板 `C_OUT`。更换样板、费率或接入新的候选组时，先核对 `scripts/refresh_showcase.py` 的 `swap_examples` 校验条件和页面解读。若存在整盘料券、同料号多个位号或重复候选，需按具体选择重新计费，不能直接沿用当前按选中数量查表的方式。
- 首屏的 BOM 标注直接跳到试算区。工程问答中相应的锚点是 `#bom-method` 和 `#agent-method`。

## 复测与导出

在仓库根目录用 Python 3.12+ 运行。只改文案或样式可以直接跳到第二条命令。

```powershell
# 重新核对料库，回放 MCP 调用，检查换料样例，运行全套单元测试，更新页面数据
python -B -X utf8 scripts/refresh_showcase.py

# 将当前页面连同图片和数据打包成单文件
python -B -X utf8 scripts/pack_showcase.py
```

导出文件是 `dist/JLC-FabGate.html`。可以直接复制到另一台电脑。每次打包会覆盖这个导出文件，请始终在 `docs/` 里修改源文件。打包后可断网打开，切换修正前后并逐个点选检查项，核对图上标注和下载的 JSON。

## 演示数据说明

- 首屏是独立绘制的分层示意图。交互检查图根据仓库自制样例绘制，为了便于定位而放大了部分图元，具体数值以报告为准。
- 修正前使用 `fixtures/fixture6_dfm_geometry_traps` 和 `fixtures/order_dfm_trap.json`。修正后使用相同订单，在临时目录独立生成对照样板。J1 内移 1 mm，补齐右侧板框，把 +5V 和 GND 加宽到 34 mil，并接通 R2.1。两次审查均核对只读 SHA-256，原工程不写回。
- 对照样板的 DFM 仍有一项警告，U1.2 是否应悬空需要核对。几何检查和整板结论分开报告，底层空铜还会让打样券资格待确认。浏览器只展示离线报告，不能上传工程或自动修板。
- 工程案例按 [ACCEPTANCE.md](../ACCEPTANCE.md) 的三板配置，基于基线 `v1.2.0`（核心代码与 `51e3a33` 零逻辑差异）只读复测口径展示（检查前后只读 SHA-256 零变动，默认省略本机 `inspection.project_root`）。更新时请核对表格、器件复核原因和表下注明的内核版本。刷新脚本不会复测第三方工程。当前全量独立单测为 `274` 项（26 个模块）。
- 如果修改了样例或规则，请核对两组检查解读、SVG 连线、实测值和退出码，再生成新版本。测试失败、出现跳过项或检查状态不符合预期时，刷新脚本会保留原有快照。

## 线上发布与本地导出

展示页已通过 GitHub Pages 公开部署在 [https://hdwfaa.github.io/jlc-fabgate/](https://hdwfaa.github.io/jlc-fabgate/)（发布源为仓库 `docs/` 目录下的 `index.html` 与 `showcase/`）。向 `docs/` 新增文档时请注意该目录内容会随 Pages 同步公开；所有站内资源均使用相对路径，支持仓库名子路径。

同时保留上方 `scripts/pack_showcase.py` 单文件离线导出流程（生成 `dist/JLC-FabGate.html`，**不提交至仓库**），用于断网或离线评审演示。
