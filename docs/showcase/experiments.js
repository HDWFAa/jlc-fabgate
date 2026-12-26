"use strict";

// Each entry corresponds to one tool result or a closer look at an existing result.
function replayStages() {
  const {before, after, order} = evidence.replay;
  const diff = evidence.comparison;
  const {actions_delta: actions, dfm_delta: dfm} = diff;
  const p0 = actions.by_priority.P0_BLOCKER;
  const change = metric => metric.before + " → " + metric.after;
  const auditRecord = (report, sample) => ({
    tool: "audit_board", sample, order_config: order, result_excerpt: report
  });
  return [
    {
      name: "只读初检", caption: "检查原始样板", tool: "audit_board",
      title: "发现 " + dfm.fail_count.before + " 项几何检查失败",
      rows: [
        ["已布通网络", dfm.routed_net_count.before + " / " + dfm.total_net_count.before],
        ["DFM 检查", dfm.fail_count.before + " 项失败 · " + dfm.pass_count.before + " 项通过", "bad"],
        ["工程 SHA-256", "检查前后一致", "ok"]
      ],
      note: "板边间距、板框、电源线和信号连通都没过。Agent 读取整板报告，按优先级整理修复任务。",
      source: "第 6 组原始样板。下方为订单参数及返回字段节选，已省略本机路径。",
      data: auditRecord(before, "原始样板")
    },
    {
      name: "交给工程师", caption: "按位号和网络修板", tool: "audit_board / agent_actions",
      title: p0.before + " 条优先修复任务",
      rows: [
        ["J1.1 · J1.2", "连接器向内移 1 mm"],
        ["板框 · 电源", "闭合缺口，走线加宽至 34 mil"],
        ["SIG_BROKEN", "补线至 R2.1"]
      ],
      note: "J1 的两个焊盘（0.15 mm）与相连的两段 GND 走线（0.252 mm）均低于 0.30 mm 红线，加上板框缺口、电源线过流与 SIG_BROKEN 断路共 7 条。FabGate 仅输出只读建议，不写回源工程。",
      source: "初检返回的 P0 任务原文。这里读取第一次调用的结果，改板由外部完成。",
      data: {agent_actions: before.agent_actions.filter(item => item.priority === "P0_BLOCKER")}
    },
    {
      name: "重新审查", caption: "用同一订单检查对照板", tool: "audit_board",
      title: "断路修好了，还剩 " + dfm.warn_count.after + " 项警告",
      rows: [
        ["已布通网络", dfm.routed_net_count.after + " / " + dfm.total_net_count.after],
        ["DFM 检查", dfm.fail_count.after + " 项失败 · " + dfm.warn_count.after + " 项警告", "caution"],
        ["工程 SHA-256", "检查前后一致", "ok"]
      ],
      note: "R2.1 已接通。另一条网络 NET_FLOAT 只有 U1.2 一个焊盘，需对照原理图确认是否刻意悬空。",
      source: "第 6 组对照样板。下方为订单参数及返回字段节选，已省略临时目录路径。",
      data: auditRecord(after, "对照样板")
    },
    {
      name: "对比报告", caption: "确认剩余问题", tool: "diff_gate_reports",
      title: "几何检查无失败，整板待复核",
      rows: [
        ["DFM 失败项", change(dfm.fail_count), "ok"],
        ["任务变化", "消除 " + actions.resolved_count + " · 剩余 " + actions.remaining_count + " · 新增 " + actions.newly_introduced_count],
        ["整板退出码", change(diff.exit_code_transition), "caution"]
      ],
      note: "先核对 U1.2 是否应当悬空、底层空铜是否影响用券。比较两档贴片费还需官网实单差额。",
      source: "输入为前后两份整板报告。下方为对比工具返回的 JSON，退出码 2 表示整板仍有待确认项。",
      data: diff
    }
  ];
}

function displayReplay(openRecord) {
  const stages = replayStages();
  const steps = find("#steps");
  const play = find("#run-flow");
  const result = find("#result");
  const last = stages.length - 1;
  const track = find(".run-track i");
  const duration = 4000;
  let current = 0, elapsed = 0, frame = null;
  let firstView = !reducedMotion.matches;
  const buttons = stages.map((stage, i) => {
    const button = add(steps, "button");
    button.type = "button";
    button.setAttribute("aria-controls", "record");
    add(button, "span", String(i + 1).padStart(2, "0"), "ordinal");
    const name = add(button, "span", stage.name);
    add(name, "small", stage.caption);
    button.onclick = () => {
      pause();
      render(i);
    };
    return button;
  });

  function controls() {
    play.classList.toggle("running", frame !== null);
    find("span", play).textContent = frame !== null ? "暂停回放" :
      current === last ? "重新播放" : current || elapsed ? "继续回放" : "播放流程";
  }

  function progress() {
    track.style.transform = "scaleX(" + ((current + elapsed / duration) / last) + ")";
  }

  function render(index) {
    current = index;
    elapsed = 0;
    const stage = stages[index];
    buttons.forEach((button, i) => {
      button.setAttribute("aria-pressed", i === current);
      button.classList.toggle("done", i < current);
    });
    find("#tool-name").textContent = stage.tool;
    result.replaceChildren();
    add(result, "h3", stage.title);
    const list = add(result, "div", "", "readings");
    for (const [key, value, color] of stage.rows) {
      const row = add(list, "div");
      add(row, "span", key);
      add(row, "b", value, color);
    }
    add(result, "p", stage.note);
    progress();
    controls();
  }

  function pause() {
    firstView = false;
    if (frame !== null) cancelAnimationFrame(frame);
    frame = null;
    controls();
  }

  function start(restart) {
    pause();
    if (restart || current === last) render(0);
    let previous = performance.now();
    function tick(now) {
      elapsed += Math.max(0, now - previous);
      previous = now;
      if (elapsed >= duration) render(current + 1);
      if (current === last) return pause();
      if (!reducedMotion.matches) progress();
      frame = requestAnimationFrame(tick);
    }
    frame = requestAnimationFrame(tick);
    controls();
  }

  play.onclick = () => frame === null ? start(false) : pause();
  find("#reset-flow").onclick = () => start(true);
  find("#show-call").onclick = () => {
    pause();
    const stage = stages[current];
    openRecord(stage.tool, stage.source, stage.data);
  };
  render(firstView ? 0 : last);
  // A fast scroll past the section should not start a hidden replay.
  let enterTimer;
  const observer = new IntersectionObserver(entries => {
    const entry = entries[entries.length - 1];
    clearTimeout(enterTimer);
    if (!entry.isIntersecting && frame !== null) pause();
    if (firstView && entry.intersectionRatio >= .65) {
      enterTimer = setTimeout(() => {
        if (firstView && !document.hidden) start(true);
      }, 350);
    }
  }, {threshold: [0, .65]});
  observer.observe(find(".replay"));
  document.addEventListener("visibilitychange", () => {
    if (document.hidden && frame !== null) pause();
  });
  reducedMotion.addEventListener("change", () => {
    if (reducedMotion.matches) {
      pause();
      render(last);
    }
  });
}

// Keep calculations in integer fen, including the final decimal formatting.
function displaySwaps(openRecord) {
  const {swaps, totals_fen: totals, verified_fen, rate_fen, version, blocked} = evidence.bom;
  const money = fen => {
    if (!Number.isSafeInteger(fen) || fen < 0) return "待核实";
    const digits = String(fen).padStart(3, "0");
    return "¥" + digits.slice(0, -2) + "." + digits.slice(-2);
  };
  const all = find("#toggle-parts");
  const choices = swaps.map(item => {
    const label = add(find("#parts"), "label");
    const input = add(label, "input");
    input.type = "checkbox";
    input.checked = true;
    input.value = item.ref;
    const pad = add(label, "span", "", "smd");
    pad.setAttribute("aria-hidden", "true");
    const spec = add(label, "span", "", "spec");
    add(spec, "b", item.ref);
    add(spec, "span", item.description.replace(" 厚膜电阻", ""));
    const codes = add(label, "span", "", "part-codes");
    add(codes, "code", item.original);
    add(codes, "span", "→");
    add(codes, "code", item.candidate);
    input.onchange = refresh;
    return input;
  });
  const selected = () => choices.filter(input => input.checked);
  function refresh() {
    const n = selected().length;
    const total = totals[n];
    all.textContent = n === choices.length ? "取消全选" : "全部选择";
    find("#estimate").textContent = money(totals[0] - total);
    find("#next-fee").textContent = money(total);
    find("#fee-bar").style.transform = "scaleX(" + total / totals[0] + ")";
    find("#fee-note").textContent = n ?
      "已选 " + n + " 种。候选料缺少抓取日期，请先核对库别和参数。核实前只计入预计节省。" :
      "沿用原方案。选择任一候选料，查看起步费和换料费的小计变化。";
  }
  all.onclick = () => {
    const check = selected().length !== choices.length;
    for (const input of choices) input.checked = check;
    refresh();
  };
  find("#original-fee").textContent = money(totals[0]);
  find("#verified").textContent = money(verified_fen);
  find("#rate-note").textContent = "扩展料每种 " + money(rate_fen) + "，同一料号需全部替换。";
  find("#show-bom").onclick = () => openRecord("换料试算依据 · 第 1 组样板",
    "按 " + version + " 规则快照计算，整盘料券为 0。金额单位为分，仅含经济型起步费与换料费，实际费用以下单页为准。",
    {selected: selected().map(input => input.value), swaps, eco_extended_fen: rate_fen,
      eco_subtotal_fen: totals[0], estimated_subtotal_fen: totals[selected().length],
      conditional_saving_fen: totals[0] - totals[selected().length], total_verified_saving_fen: verified_fen});
  find("#show-guard").onclick = () => openRecord("电容替换拦截 · 第 4 组样板",
    "以下是安全检查报告中 C_OUT 的拦截依据。", blocked);
  refresh();
}

function displayExperiments() {
  const dialog = find("#evidence-dialog");
  find("button", dialog).onclick = () => dialog.close();
  dialog.addEventListener("click", event => {
    if (event.target === dialog) dialog.close();
  });
  function openRecord(title, note, data) {
    find("#evidence-title").textContent = title;
    find("#evidence-note").textContent = note;
    find("#evidence-json").textContent = JSON.stringify(data, null, 2);
    dialog.showModal();
    find("pre", dialog).scrollTop = 0;
  }
  displayReplay(openRecord);
  displaySwaps(openRecord);
}
