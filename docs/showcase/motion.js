"use strict";

const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
const step = (x, from, to) => Math.max(0, Math.min(1, (x - from) / (to - from)));
const ease = x => x * x * (3 - 2 * x);

// The range represents separation, independent of animation timing.
function displayLayers() {
  const figure = find(".assembly");
  const svg = find("#stack");
  drawLayers(svg);
  const levels = [0, 1, 2].map(i => find("#level" + i, svg));
  const shadow = find(".shadow", figure);
  const gap = find("#gap");
  const fold = find("#fold");
  const tags = Array.from(figure.querySelectorAll(".leaders > g"), (g, i) => ({
    line: find("path", g), pin: find("use", g), ring: find("circle", g),
    label: figure.querySelectorAll(".callout")[i]
  }));
  let frame, separation = 0, destination = 1, revealProgress = 0;
  levels[1].setAttribute("transform", "translate(0 81)");

  function draw(open, reveal) {
    separation = open;
    revealProgress = reveal;
    gap.value = Math.round(100 * open);
    gap.setAttribute("aria-valuetext", "展开 " + gap.value + "%");
    gap.style.setProperty("--fill", gap.value + "%");
    // All three boards share the same projection and vertical centre.
    const offset = 9 + 72 * open;
    levels[0].setAttribute("transform", "translate(0 " + (81 - offset) + ")");
    levels[2].setAttribute("transform", "translate(0 " + (81 + offset) + ")");
    shadow.style.transform = "translateY(" + ((open - 1) * 68) + "%) rotate(-13deg)";
    tags.forEach(({line, pin, ring, label}, i) => {
      const p = step(reveal, i * .2, .6 + i * .2);
      const alpha = ease(step(p, .45, 1));
      line.setAttribute("stroke-dashoffset", 1 - ease(step(p, .08, .8)));
      pin.setAttribute("opacity", step(p, 0, .2));
      ring.setAttribute("r", 10 + 22 * p);
      ring.setAttribute("opacity", .8 * Math.sin(Math.PI * Math.pow(p, .63)));
      label.style.opacity = alpha;
      label.style.transform = "translateY(" + (1 - alpha) * 6 + "px)";
      label.style.visibility = alpha ? "visible" : "hidden";
    });
  }

  function setGoal(target) {
    destination = target;
    find("span", fold).textContent = target ? "合起板层" : "展开板层";
  }

  function animate(target, intro = false) {
    cancelAnimationFrame(frame);
    setGoal(target);
    const start = separation;
    const initialReveal = revealProgress;
    const since = performance.now();
    const duration = intro ? 2400 : 850;
    function tick(now) {
      const t = step(now - since, 0, duration);
      const open = start + (target - start) * ease(step(t, 0, target ? .72 : 1));
      const reveal = target ? initialReveal + (1 - initialReveal) * step(t, .6, 1)
                            : initialReveal * (1 - step(t, 0, .25));
      draw(open, reveal);
      if (t < 1) frame = requestAnimationFrame(tick);
      else frame = null;
    }
    if (reducedMotion.matches) {
      frame = null;
      draw(target, target);
    }
    else tick(since);
  }

  fold.onclick = () => animate(1 - destination);
  gap.oninput = () => {
    cancelAnimationFrame(frame);
    frame = null;
    const open = Number(gap.value) / 100;
    setGoal(open >= .98 ? 1 : 0);
    draw(open, step(open, .75, .98));
  };
  reducedMotion.addEventListener("change", () => {
    if (reducedMotion.matches && frame) {
      cancelAnimationFrame(frame);
      frame = null;
      draw(destination, destination);
    }
  });
  find(".layer-controls").hidden = false;
  animate(1, true);
}

// DFM-04 follows two paths in the static SVG, using the actual pin names.
function traceRenderer(viewer) {
  const legs = [find("#u1-r1"), find("#r1-r2")].map(path => ({
    path, length: path.getTotalLength()
  }));
  const first = find("#first-leg"), last = find("#last-leg");
  const probe = find("#probe"), gap = find("#break"), connected = find("#connected");
  const marker = find("#locator"), ring = find("#halo"), reading = find("#reading");

  return function draw(t) {
    const revised = viewer.classList.contains("revised");
    const a = step(t, .025, revised ? .265 : .36);
    const b = revised ? step(t, .265, .51) : 0;
    const focus = ease(step(t, revised ? .55 : .38, revised ? .77 : .6));
    const note = step(t, revised ? .66 : .48, revised ? .85 : .7);
    first.setAttribute("stroke-dashoffset", 1 - a);
    last.setAttribute("stroke-dashoffset", 1 - b);
    gap.setAttribute("opacity", .25 + focus * .75);
    gap.setAttribute("stroke-dashoffset", -.16 * (1 - focus));
    connected.setAttribute("opacity", step(b, .75, 1));
    const {path, length} = legs[b > 0 ? 1 : 0];
    const progress = b > 0 ? b : a;
    const moving = progress > 0 && progress < 1;
    if (moving) {
      const point = path.getPointAtLength(progress * length);
      probe.setAttribute("transform", "translate(" + point.x + " " + point.y + ")");
    }
    probe.setAttribute("opacity", moving ? 1 : 0);
    marker.setAttribute("opacity", focus);
    marker.setAttribute("transform", "translate(" + (revised ? 154 : 502) + " 177) scale(" + (1.6 - .6 * focus) + ")");
    ring.setAttribute("transform", "rotate(" + 90 * focus + ")");
    reading.setAttribute("opacity", note);
  };
}

// Auto-play only the selected sample. An explicit comparison or seek also
// changes the report and the download, at the midpoint of the same timeline.
function createDfmPlayer(viewer, showSample) {
  const scenes = createDfmScenes(viewer);
  const button = find("#play-comparison");
  const label = find("span", button);
  const progress = find("#progress");
  const elapsed = find("#elapsed");
  const rate = find("#rate");
  const tempControls = find("#temperature");
  const plot = find("#plot"), drawing = find("#drawing");
  const phase = find("#phase");
  let scene, records, metric;
  let pending = false, comparing = false, paused = false;
  let frame = null, last = 0, temp = 10, speed = 1;
  let sample = -1, position = 0;

  function setSample(index) {
    if (index !== sample) showSample(index ? "revised" : "dfm");
    sample = index;
    const rule = records[index];
    const note = (index ? showcase.revised : showcase.checks)[rule.rule_id][1];
    phase.textContent = index ? "修正后 " : "修正前 ";
    add(phase, "b", rule.status, rule.status.toLowerCase());
    if (rule.rule_id === "DFM-04") find("#trace-description").textContent = note;
    else plot.setAttribute("aria-label", scene.name + "。" + note);
    metric.replaceChildren();
    add(metric, "span", scene.metric);
    add(metric, "b", scene.reading(records[0], temp), index ? "" : "current");
    add(metric, "span", "→");
    add(metric, "b", scene.reading(records[1], temp), index ? "current" : "");
  }

  // The midpoint belongs to the final frame of the original report.
  function render(value, index) {
    position = value;
    if (index !== sample) setSample(index);
    const local = position - index;
    const t = reducedMotion.matches ? 1 : local;
    const svg = scene.draw(t, !!index, {before: records[0], current: records[index], temp});
    if (svg !== undefined) drawing.innerHTML = svg;
    progress.value = Math.max(index ? 501 : 0, Math.round(position * 500));
    progress.style.setProperty("--fill", position * 50 + "%");
    progress.setAttribute("aria-valuetext", (index ? "修正后 " : "修正前 ") + Math.round(local * 100) + "%");
    elapsed.textContent = (position * scene.duration / 1000).toFixed(1) + " / " +
      (scene.duration / 500).toFixed(1) + " s";
  }

  function pause(resumable = false) {
    cancelAnimationFrame(frame);
    frame = null;
    pending = false;
    paused = resumable;
    button.classList.remove("playing");
    label.textContent = paused ? (comparing ? "继续对比" : "继续") : "播放对比";
  }

  function tick(now) {
    const end = comparing ? 2 : sample + 1;
    const next = Math.min(end, position + speed * Math.max(0, Math.min(80, now - last)) / scene.duration);
    last = now;
    render(next, comparing ? Number(next > 1) : sample);
    if (next < end) frame = requestAnimationFrame(tick);
    else {
      comparing = false;
      pause();
    }
  }

  function play() {
    pending = false;
    paused = false;
    button.classList.add("playing");
    label.textContent = comparing ? "暂停对比" : "暂停";
    last = performance.now();
    frame = requestAnimationFrame(tick);
  }

  function select(view) {
    comparing = false;
    pause();
    const rule = viewer.dataset.rule;
    scene = scenes[rule];
    records = [evidence.dfm, evidence.revised].map(data => data.checks.find(r => r.rule_id === rule));
    metric = find('[data-id="' + rule + '"] .metric');
    find("#rule-id").textContent = rule;
    find("#scene-name").textContent = scene.name;
    tempControls.hidden = rule !== "DFM-03";
    setSample(view ? Number(view === "revised") : sample);
    pending = !reducedMotion.matches && !find("#report").open;
    if (pending && inView() && !document.hidden) {
      render(sample, sample);
      play();
    } else render(sample + 1, sample);
  }

  function restart() {
    pause();
    comparing = true;
    render(0, 0);
    play();
  }

  button.onclick = () => {
    if (frame !== null) pause(true);
    else if (paused) play();
    else restart();
  };
  find("#restart").onclick = restart;
  progress.oninput = () => {
    const value = Number(progress.value) / 500;
    comparing = value < 2;
    pause(comparing);
    render(value, Number(value > 1));
  };
  rate.onclick = () => {
    speed = speed === 1 ? .5 : 1;
    rate.textContent = speed + "×";
    rate.setAttribute("aria-pressed", speed === .5);
  };
  for (const option of tempControls.children) {
    option.onclick = () => {
      temp = Number(option.dataset.temp);
      for (const item of tempControls.children) item.setAttribute("aria-pressed", item === option);
      setSample(sample);
      render(position, sample);
    };
  }

  // Freeze the report while the dialog is open, or the scene isn't visible.
  function suspend() {
    if (frame !== null) {
      pause(comparing);
      if (!comparing) render(sample + 1, sample);
    }
  }
  // Scrolling to a check can move the viewer before the observer catches up.
  const threshold = .35;
  function inView() {
    const rect = viewer.getBoundingClientRect();
    return Math.min(innerHeight, rect.bottom) - Math.max(0, rect.top) >= threshold * rect.height;
  }
  function visibility() {
    if (document.hidden || !inView()) suspend();
    else if (pending && !find("#report").open) {
      render(sample, sample);
      play();
    }
  }
  new IntersectionObserver(visibility, {threshold}).observe(viewer);
  document.addEventListener("visibilitychange", visibility);
  reducedMotion.addEventListener("change", () => select());
  return {select, suspend};
}
