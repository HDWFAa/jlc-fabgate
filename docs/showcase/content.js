// 检查编号对应 evidence.js 的报告和 scenes.js 的局部示意。
const showcase = {
  checks: {
    "DFM-01": ["焊盘与走线离板边太近", "J1 的两个焊盘距板边仅 0.15 mm，相连的两段 GND 走线铜边距板边 0.252 mm，均低于 0.30 mm 红线；另有一段 +5V 走线处于 0.328 mm 警戒区。把 J1 向板内移，再测一次间距。"],
    "DFM-02": ["板框没有闭合", "右下角两条轮廓线的端点相距 2.00 mm，超过 0.05 mm 的容差。补齐缺口，确认板框形成闭合轮廓。"],
    "DFM-03": ["电源线太细", "+5V 走线最窄处仅 6 mil。按 IPC-2221 估算，即使允许温升 20 °C，也达不到 2 A。切换温升，看看离目标还差多少。"],
    "DFM-04": ["信号线没有接通", "SIG_BROKEN 应当连通三个焊盘。走线从 U1.1 到了 R1.1，没接到 R2.1。橙色虚线标出缺线的位置，核对网表后再补线。"],
    "DFM-05": ["跨网短路与铜距", "从 16 个铜图元中筛出 6 对异网候选，均未发现短路或间距不足。0.127 mm 是搜索半径，报告未给出全板最小铜距。"]
  },
  revised: {
    "DFM-01": ["板边间距已留足", "J1 向板内移动 1.00 mm 后，焊盘距板边 1.15 mm，加宽至 34 mil 的电源走线铜边距板边 0.972 mm；全部 8 个焊盘与 10 段走线均满足 ≥ 0.50 mm。"],
    "DFM-02": ["板框已闭合", "将右侧轮廓线延伸到下边缘。重新检查后，4 条边的端点首尾相接，恰好形成 1 个闭合环。"],
    "DFM-03": ["电源线已加宽", "+5V 和 GND 都加宽到 34 mil。在两种允许温升下，+5V 的估算载流能力都超过了 2 A。切换温升可比较载流余量。"],
    "DFM-04": ["断路已修，仍有悬空脚", "补线后 R2.1 接通了。另一个网络 NET_FLOAT 仍然只有 U1.2 一个焊盘，需要对照原理图确认它是否应当悬空。"],
    "DFM-05": ["跨网短路与铜距", "加宽电源线并补线后，R1 附近多了两对需要核查的组合。18 个铜图元中共筛出 8 对异网候选，均未发现短路或间距不足。"]
  },
  // id 同时是首屏标注可跳转的锚点，需要和页面已有 id 区分。
  methods: [
    {
      id: "parse", tag: "READ", file: "parser.py", title: "检查会改动我的工程吗？",
      detail: "解析器读取板框、铜层、封装和网络。整板审查在开始和结束时分别计算工程目录的 SHA-256，发现变化就报错。修板建议单独输出，由工程师决定是否采用。"
    },
    {
      id: "fab", tag: "FAB", file: "rules.py", title: "能生产，就一定能用免费券吗？",
      detail: "产线能力、打样券和经济型贴片分别判定。例如一块小板改成双面贴片后，可能需要切到标准型并拼板。按项目规则快照，客户自行拼板会影响用券资格。实际资格以下单页为准。"
    },
    {
      id: "bom-method", tag: "BOM", file: "cost.py", title: "同一料号只换一半，换料费会少吗？",
      detail: "换料费按不同料号的种数计算。同一扩展料只要还留着一个贴片位号，原料号就仍需上机。程序逐个核对同料号的全部位号，确认都能替换才计算节省额。单面经济型跨档比价也会标出报价置信度分级：未给实单差额不盲推切标准型。"
    },
    {
      id: "safety", tag: "SAFE", file: "guardrails.py", title: "容量相同的电容能直接换吗？",
      detail: "贴片费更低也得先看电路。比如稳压器输出端的电容还要满足等效串联电阻要求。程序先识别敏感引脚和器件型号，拦下不合适的替换，再计算能节省多少。"
    },
    {
      id: "agent-method", tag: "MCP", file: "eval_harness.py", title: "怎样知道 Agent 修好了板子？",
      detail: "audit_board 给出带位号和优先级的修复清单。外部工具改板后，再跑一次审查，用 diff_gate_reports 对比两次报告，逐项检查失败项是否消失、费用是否变化、有没有新增问题。默认 revision 模式强校验同工程/同板卡身份与一致评估上下文；仅改变订单或官方报告绑定条件不计作改板改善（返回 context_changed_not_attributed）。"
    },
    {
      id: "official", tag: "XLSX", file: "jlc_dfm_report.py", title: "如何与嘉立创官方下单检查插件互补？",
      detail: "可选通过 --jlc-dfm-report（或 MCP audit_board 的 jlc_dfm_reports）只读导入官方下单检查 v1.0.5 原生 inlineStr PCB/SMT .xlsx。采用三态绑定防错板与双向绑定清单完整性校验（少交或多交清单登记报告均强制阻断），原生支持 v1.0.5 仅警告导出并拒绝残表与未消费工作簿部件：无绑定仅作参考、绝不改变本地退出码，官方全绿绝不覆盖本地告警或待确认项，0.254 mm 外包框线宽口径差并排展示且不自动扣减。"
    }
  ],
  // 按 ACCEPTANCE.md 的三板配置只读复测。每条记录会生成一行。
  boards: [
    { name: "NE555 呼吸灯", size: "40.64 × 30.48 mm · 2 层", nets: "8/8", parts: "10/10", dfm: "PASS", review: "官方下单检查 18+7 全绿时，FabGate 仍拦截 C1 无合格基础库平替、提示 C2 缺工作电压待复核，并并排保留 0.25 mm 官方外包框线宽口径差。" },
    { name: "prompt-badge-4layer", size: "96.52 × 49.53 mm · 4 层", nets: "74/74", parts: "17/17", dfm: "WARN", review: "精确圆角板框检出 4 条铺铜边距 0.358 mm WARN 与 4 条细电源线 WARN；另有 4 项阻容硬锁与 1 项待复核。" },
    { name: "RA6E2 · PCB1", size: "53.34 × 22.86 mm · 2 层", nets: "46/46", parts: "17/19", dfm: "WARN", review: "DFM-01 铺铜 0.358 mm / 走线 0.444 mm WARN、DFM-03 2 条细电源线、DFM-05 180 对紧铜距聚簇为 10 组（最小 0.10159 mm）；C84263/C84266 离线库未知拒补零，另有 5 项护栏复核。" }
  ],
  // 命令支持独立安装后零 PYTHONPATH 运行。
  commands: [
    {
      name: "PowerShell",
      code: `git clone https://github.com/HDWFAa/jlc-fabgate.git
cd jlc-fabgate
pip install .
jlc-fabgate dfm fixtures/fixture6_dfm_geometry_traps --order fixtures/order_dfm_trap.json --format json
$LASTEXITCODE`,
      note: "推荐 pip install . 独立安装，安装后任意目录均可零 PYTHONPATH 运行。预期结果为 4 项 FAIL、1 项 PASS，$LASTEXITCODE 输出业务退出码 2（不安装也可用 $env:PYTHONPATH=\"src\" 后运行 python -B -X utf8 -m jlc_fabgate.cli）。"
    },
    {
      name: "macOS / Linux",
      code: `git clone https://github.com/HDWFAa/jlc-fabgate.git
cd jlc-fabgate
pip install .
jlc-fabgate dfm fixtures/fixture6_dfm_geometry_traps --order fixtures/order_dfm_trap.json --format json
echo $?`,
      note: "推荐 pip install . 独立安装，安装后任意目录均可零 PYTHONPATH 运行。预期结果为 4 项 FAIL、1 项 PASS，echo $? 输出业务退出码 2（不安装也可用 PYTHONPATH=src python3 -B -X utf8 -m jlc_fabgate.cli 源码运行）。"
    },
    {
      name: "MCP",
      code: JSON.stringify({
        mcpServers: {
          "jlc-fabgate": {
            command: "jlc-fabgate-mcp",
            args: []
          }
        }
      }, null, 2),
      note: "先执行 pip install .（或 pip install -e .），无需设置 PYTHONPATH。jlc-fabgate-mcp 已在协议层内置 UTF-8 二进制 stdio 编解码，Windows 默认终端无需额外设置 PYTHONUTF8 环境变量即可直接接入；接入后调用 check_pcb_dfm 并传入相同的工程路径和订单参数（不安装也可用 PYTHONPATH=src 启动 python -B -X utf8 -m jlc_fabgate.mcp_server）。"
    }
  ]
};
