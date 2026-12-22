"use strict";

const find = (selector, root = document) => root.querySelector(selector);
const add = (parent, tag, text = "", className = "") => {
  const el = document.createElement(tag);
  el.textContent = text;
  if (className) el.className = className;
  parent.append(el);
  return el;
};

function displayNumbers() {
  const counts = {
    checks: evidence.dfm.checks.length,
    catalog: evidence.catalog,
    tools: evidence.tools.length,
    tests: evidence.tests,
  };
  for (const [name, count] of Object.entries(counts)) {
    find("#" + name + "-count").textContent = count.toLocaleString("en-US");
  }
  find("#version").textContent = "v" + evidence.version;
}

function displayChecks() {
  const checks = find("#checks");
  const viewer = find(".viewer");
  const report = find("#report");
  const originalTitle = find("#demo-title").textContent;
  const requested = new URLSearchParams(location.search).get("check");
  if (evidence.dfm.checks.some(rule => rule.rule_id === requested)) viewer.dataset.rule = requested;
  const samples = {};
  const player = createDfmPlayer(viewer, key => samples[key]());
  for (const rule of evidence.dfm.checks) {
    const button = add(checks, "button", "", "check");
    button.type = "button";
    button.dataset.id = rule.rule_id;
    const row = add(button, "span", "", "check-title");
    add(row, "code", rule.rule_id);
    add(row, "span");
    add(row, "span", "", "status");
    add(button, "span", "", "check-body");
    add(button, "span", "", "metric");
    button.setAttribute("aria-pressed", rule.rule_id === viewer.dataset.rule);
    button.addEventListener("click", () => {
      find('[aria-pressed="true"]', checks).setAttribute("aria-pressed", "false");
      button.setAttribute("aria-pressed", "true");
      viewer.dataset.rule = rule.rule_id;
      player.select();
      // Prioritize the drawing when a short screen cannot fit the full list.
      const stacked = window.matchMedia("(max-width: 740px)").matches;
      if (stacked || window.innerHeight <= 520) {
        const rect = viewer.getBoundingClientRect();
        const top = rect.top - find("header").offsetHeight;
        const bottom = stacked ? button.getBoundingClientRect().bottom : rect.bottom;
        if (top < 0 || bottom > window.innerHeight) window.scrollBy(0, top);
      }
    });
  }

  const modes = document.querySelectorAll(".switch button");
  for (const mode of modes) {
    const {view} = mode.dataset;
    const revised = view === "revised";
    const data = evidence[view];
    const json = JSON.stringify(data, null, 2);
    const file = URL.createObjectURL(new Blob([json], {type: "application/json"}));
    const rules = new Map(data.checks.map(rule => [rule.rule_id, rule]));
    samples[view] = () => {
      for (const item of modes) item.setAttribute("aria-pressed", item === mode);
      viewer.classList.toggle("revised", revised);
      find("#demo-title").textContent = revised ? "四项修正后，还剩一处警告" : originalTitle;
      const {fail_count, warn_count, pass_count} = data.summary;
      find("#summary").textContent = fail_count + " 项失败　" + warn_count + " 项警告　" + pass_count + " 项通过";
      const verdict = find("#verdict");
      verdict.hidden = !revised;
      verdict.textContent = "整板复查仍返回退出码 " + evidence.comparison.exit_code_transition.after +
        "。几何检查已无失败项，但底层没有铜，打样券资格还需确认。FabGate 只读检查两份样板，不会自动改板。";
      for (const button of checks.children) {
        const id = button.dataset.id;
        const {status} = rules.get(id);
        const [title, note] = (revised ? showcase.revised : showcase.checks)[id];
        find(".check-title span", button).textContent = title;
        find(".check-body", button).textContent = note;
        const indicator = find(".status", button);
        indicator.className = "status " + status.toLowerCase();
        indicator.textContent = status;
      }
      find("#report-label").textContent = "DFM 原始报告 · " + mode.textContent;
      find("#report-source").textContent = revised ? "Fixture 6 · 修正对照样板" : "Fixture 6 · 原始样板";
      find("#report-json").textContent = json;
      find("#download").href = file;
      find("#download").download = revised ? "fixture6-revised-dfm.json" : "fixture6-dfm.json";
    };
    mode.onclick = () => player.select(view);
  }
  modes[0].click();
  find("#show-report").onclick = () => {
    player.suspend();
    report.showModal();
    find("pre", report).scrollTop = 0;
  };
  find("#close").onclick = () => report.close();
  report.addEventListener("click", event => {
    if (event.target === report) report.close();
  });
}

function displayMethods() {
  const repo = "https://github.com/HDWFAa/jlc-fabgate/blob/main/src/jlc_fabgate/";
  for (const item of showcase.methods) {
    const details = add(find("#methods"), "details");
    details.id = item.id;
    details.name = "method";
    const summary = add(details, "summary");
    add(summary, "code", item.tag);
    add(summary, "span", item.title);
    summary.insertAdjacentHTML("beforeend", '<svg class="icon" aria-hidden="true"><use href="#plus"/></svg>');
    const link = add(add(details, "p", item.detail), "a", item.file + " ↗");
    link.href = repo + item.file;
    link.target = "_blank";
    link.rel = "noopener";
  }
  find("#methods details").open = true;
  function reveal(hash) {
    const item = document.getElementById(hash.slice(1));
    if (item instanceof HTMLDetailsElement) item.open = true;
  }
  document.querySelectorAll(".callout").forEach(link => {
    link.addEventListener("click", () => reveal(link.hash));
  });
  reveal(location.hash);
  window.addEventListener("hashchange", () => reveal(location.hash));
}

function displayBoards() {
  const headers = Array.from(document.querySelectorAll("thead th"), th => th.textContent);
  for (const board of showcase.boards) {
    const row = add(find("#boards"), "tr");
    const name = add(row, "th", board.name);
    name.scope = "row";
    add(name, "span", board.size);
    add(row, "td", board.nets);
    add(row, "td", board.parts);
    add(add(row, "td"), "span", board.dfm, "status " + board.dfm.toLowerCase());
    add(row, "td", board.review);
    Array.from(row.cells).forEach((cell, i) => cell.dataset.label = headers[i]);
  }
}

function displayCommands() {
  const platforms = find("#platforms");
  const command = find("#command");
  const copy = find("#copy-btn");
  const label = find("span", copy);
  let reset;
  for (const item of showcase.commands) {
    const tab = add(platforms, "button", item.name);
    tab.type = "button";
    tab.onclick = () => {
      for (const btn of platforms.children) btn.setAttribute("aria-pressed", btn === tab);
      command.textContent = item.code;
      find("#expect").textContent = item.note;
      label.textContent = "复制";
    };
  }
  platforms.firstElementChild.click();
  copy.onclick = async () => {
    clearTimeout(reset);
    try {
      await navigator.clipboard.writeText(command.textContent);
      label.textContent = "已复制";
    } catch {
      const range = document.createRange();
      range.selectNodeContents(command);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      label.textContent = "已选中";
    }
    reset = setTimeout(() => label.textContent = "复制", 2400);
  };
}

function navigation() {
  const menu = find(".menu");
  const nav = find("nav");
  const sections = Array.from(nav.children, link => [link, find(link.hash)]);
  const toggle = open => {
    nav.classList.toggle("open", open);
    menu.setAttribute("aria-expanded", open);
  };
  menu.onclick = () => toggle(!nav.classList.contains("open"));
  document.addEventListener("click", e => { if (!menu.contains(e.target)) toggle(false); });
  document.addEventListener("keydown", e => {
    if (e.key === "Escape" && nav.classList.contains("open")) {
      toggle(false);
      menu.focus();
    }
  });
  const update = () => {
    const atEnd = window.scrollY + window.innerHeight >= document.documentElement.scrollHeight - 4;
    let current = sections[0][0];
    for (const [link, section] of sections) {
      if (atEnd || section.getBoundingClientRect().top <= find("header").offsetHeight + 60) current = link;
    }
    for (const [link] of sections) {
      if (link === current) link.setAttribute("aria-current", "location");
      else link.removeAttribute("aria-current");
    }
  };
  window.addEventListener("scroll", update, {passive: true});
  window.addEventListener("resize", update);
  update();
}

displayNumbers();
displayChecks();
displayMethods();
displayBoards();
displayCommands();
navigation();
displayLayers();
displayExperiments();
