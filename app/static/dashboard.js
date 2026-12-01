/* TenantGate dashboard. No framework, no CDN.
 * All user-supplied text (prompts, answers, names) goes into the DOM through
 * textContent via h(), never innerHTML, so stored prompts cannot inject markup. */
"use strict";

const $ = (sel) => document.querySelector(sel);
const SVG_NS = "http://www.w3.org/2000/svg";
const state = { token: sessionStorage.getItem("tg_token"), me: null, days: 1, tab: "overview", runPoll: null };

// ------------------------------------------------------------------ helpers

function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "style") el.style.cssText = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c == null || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

function s(tag, attrs = {}) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  return el;
}

const nf = new Intl.NumberFormat();
const compact = new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 });
const fmtInt = (n) => (n == null ? "–" : Math.abs(n) >= 10000 ? compact.format(n) : nf.format(Math.round(n)));
const fmtPct = (x) => (x == null ? "–" : `${(x * 100).toFixed(x >= 0.995 || x === 0 ? 0 : 1)}%`);
const fmtMs = (x) => (x == null ? "–" : x >= 1000 ? `${(x / 1000).toFixed(2)} s` : `${Math.round(x)} ms`);
const fmtUsd = (x) => {
  if (x == null) return "–";
  if (x === 0) return "$0";
  if (x < 0.01) return `$${x.toFixed(5)}`;
  return `$${x.toFixed(2)}`;
};
const fmtScore = (x) => (x == null ? "–" : Number(x).toFixed(2));
const fmtTime = (iso) => new Date(iso).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
const prettyMetric = (m) => ({ answer_relevancy: "Answer relevancy", correctness: "Correctness", faithfulness: "Faithfulness" }[m] || m);

async function api(path, opts = {}) {
  const res = await fetch(path, {
    ...opts,
    headers: {
      "Content-Type": "application/json",
      ...(state.token ? { Authorization: `Bearer ${state.token}` } : {}),
      ...(opts.headers || {}),
    },
  });
  if (res.status === 401 && state.token) {
    logout();
    throw new Error("Session expired, please sign in again");
  }
  const body = res.status === 204 ? null : await res.json().catch(() => null);
  if (!res.ok) {
    const detail = body && body.detail;
    throw new Error(typeof detail === "string" ? detail : `Request failed (${res.status})`);
  }
  return body;
}

function table(columns, rows, { onRowClick, selectedId, empty = "Nothing here yet." } = {}) {
  if (!rows.length) return h("div", { class: "empty" }, empty);
  const thead = h("thead", {}, h("tr", {}, columns.map((c) => h("th", { class: c.num ? "num" : "" }, c.label))));
  const tbody = h("tbody", {}, rows.map((r) =>
    h("tr", {
      class: [onRowClick ? "clickable" : "", selectedId && r.id === selectedId ? "selected" : ""].join(" ").trim(),
      onclick: onRowClick ? () => onRowClick(r) : null,
    }, columns.map((c) => {
      const v = c.render ? c.render(r) : r[c.key];
      return h("td", { class: [c.num ? "num" : "", c.cls || ""].join(" ").trim(), title: c.title ? c.title(r) : null }, v);
    }))));
  return h("div", { class: "table-wrap" }, h("table", {}, thead, tbody));
}

const STATUS = {
  ok: ["good", "✓ ok"],
  rate_limited: ["warning", "⏱ rate limited"],
  budget_exceeded: ["serious", "⊘ over budget"],
  error: ["critical", "✕ error"],
  completed: ["good", "✓ completed"],
  running: ["warning", "… running"],
  queued: ["neutral", "… queued"],
  failed: ["critical", "✕ failed"],
};
const badge = (status) => {
  const [cls, label] = STATUS[status] || ["neutral", status];
  return h("span", { class: "badge" }, h("i", { class: `dot ${cls}`, "aria-hidden": "true" }), label);
};
const passBadge = (passed) => (passed ? badge("ok") : h("span", { class: "badge" }, h("i", { class: "dot critical", "aria-hidden": "true" }), "✕ fail"));

function scoreCell(score) {
  if (score == null) return "–";
  return h("div", { class: "score-cell" }, fmtScore(score),
    h("div", { class: "meter thin", "aria-hidden": "true" }, h("span", { style: `width:${Math.round(score * 100)}%` })));
}

// ------------------------------------------------------------------ tooltip

const tooltip = $("#tooltip");
function showTooltip(evt, title, rows) {
  tooltip.replaceChildren(
    h("div", { class: "tt-title" }, title),
    ...rows.map(([label, value, dotCls]) =>
      h("div", { class: "tt-row" },
        h("span", {}, dotCls ? h("i", { class: `dot ${dotCls}` }) : null, label),
        h("b", {}, value))));
  tooltip.hidden = false;
  const pad = 14;
  const { innerWidth: W, innerHeight: H } = window;
  const r = tooltip.getBoundingClientRect();
  let x = evt.clientX + pad, y = evt.clientY + pad;
  if (x + r.width > W - 8) x = evt.clientX - r.width - pad;
  if (y + r.height > H - 8) y = evt.clientY - r.height - pad;
  tooltip.style.left = `${x}px`;
  tooltip.style.top = `${y}px`;
}
const hideTooltip = () => { tooltip.hidden = true; };

// ------------------------------------------------------------------- charts

/* Round axis: a 1/2/5 x 10^k step, so every tick is a clean number. */
function niceScale(maxValue, { integer = false, target = 4 } = {}) {
  const raw = Math.max(maxValue, integer ? 1 : 1e-9) / target;
  const exp = Math.pow(10, Math.floor(Math.log10(raw)));
  let step = [1, 2, 5, 10].map((m) => m * exp).find((x) => x >= raw);
  if (integer) step = Math.max(1, Math.round(step));
  const ticks = Math.max(1, Math.ceil(maxValue / step));
  return { max: step * ticks, ticks };
}

function axisFrame(svg, W, H, M, scale, fmt) {
  const { max: yMax, ticks } = scale;
  for (let i = 0; i <= ticks; i++) {
    const v = (yMax / ticks) * i;
    const y = M.t + (H - M.t - M.b) * (1 - i / ticks);
    svg.append(s("line", { x1: M.l, x2: W - M.r, y1: y, y2: y, stroke: i === 0 ? "var(--axis)" : "var(--grid)", "stroke-width": 1 }));
    const t = s("text", { x: M.l - 8, y: y + 4, "text-anchor": "end" });
    t.textContent = fmt(v);
    svg.append(t);
  }
}

function xLabels(svg, buckets, xOf, H, M, bucket) {
  const n = buckets.length;
  const every = Math.max(1, Math.ceil(n / 6));
  buckets.forEach((b, i) => {
    // Anchor on the newest bucket and step back evenly, so labels never collide.
    if ((n - 1 - i) % every !== 0) return;
    const t = s("text", { x: xOf(i), y: H - M.b + 16, "text-anchor": "middle" });
    t.textContent = bucket === "hour"
      ? new Date(b.t).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" })
      : new Date(b.t).toLocaleDateString(undefined, { month: "short", day: "numeric", timeZone: "UTC" });
    svg.append(t);
  });
}

/* Column with a 4px rounded data-end and a square base. */
function columnPath(x, y, w, hgt, r) {
  r = Math.min(r, hgt, w / 2);
  if (hgt <= 0) return "";
  return `M${x},${y + hgt}V${y + r}Q${x},${y} ${x + r},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + hgt}Z`;
}

function stackedColumns(el, buckets, series, bucket) {
  el.replaceChildren();
  const total = buckets.reduce((a, b) => a + series.reduce((x, sr) => x + b[sr.key], 0), 0);
  if (!total) { el.append(h("div", { class: "empty" }, "No traffic in this range yet.")); return; }
  const W = el.clientWidth || 600, H = 240, M = { t: 10, r: 8, b: 26, l: 40 };
  const svg = s("svg", { width: W, height: H, role: "img", "aria-label": "Requests over time, model calls and cache hits stacked" });
  const scale = niceScale(Math.max(...buckets.map((b) => series.reduce((x, sr) => x + b[sr.key], 0))), { integer: true });
  const yMax = scale.max;
  axisFrame(svg, W, H, M, scale, (v) => fmtInt(v));
  const band = (W - M.l - M.r) / buckets.length;
  const colW = Math.max(2, Math.min(24, band * 0.62));
  const xOf = (i) => M.l + band * i + band / 2;
  const yScale = (v) => ((H - M.t - M.b) * v) / yMax;
  const GAP = 2;

  buckets.forEach((b, i) => {
    let base = H - M.b;
    const parts = series.filter((sr) => b[sr.key] > 0);
    parts.forEach((sr, j) => {
      const hgt = yScale(b[sr.key]);
      const isTop = j === parts.length - 1;
      const gap = j > 0 ? GAP : 0;
      const y = base - hgt;
      const drawH = Math.max(0, hgt - gap);
      if (drawH > 0) {
        const d = isTop ? columnPath(xOf(i) - colW / 2, y, colW, drawH, 4)
                        : `M${xOf(i) - colW / 2},${y}h${colW}v${drawH}h${-colW}Z`;
        svg.append(s("path", { d, fill: `var(${sr.color})` }));
      }
      base = y;
    });
    // Hit target: the whole band, taller than the mark.
    const hit = s("rect", { x: M.l + band * i, y: M.t, width: band, height: H - M.t - M.b, fill: "transparent" });
    hit.addEventListener("mousemove", (e) => {
      const label = bucket === "hour" ? new Date(b.t).toLocaleString(undefined, { weekday: "short", hour: "2-digit", minute: "2-digit" })
                                      : new Date(b.t).toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric", timeZone: "UTC" });
      showTooltip(e, label, [
        ...series.map((sr) => [sr.label, fmtInt(b[sr.key]), sr.dot]),
        ["Rejected", fmtInt(b.rejected)],
      ]);
    });
    hit.addEventListener("mouseleave", hideTooltip);
    svg.append(hit);
  });
  xLabels(svg, buckets, xOf, H, M, bucket);
  el.append(svg);
}

function lineChart(el, buckets, key, bucket) {
  el.replaceChildren();
  const pts = buckets.map((b, i) => ({ i, t: b.t, v: b[key] })).filter((p) => p.v != null);
  if (!pts.length) { el.append(h("div", { class: "empty" }, "No answered requests in this range yet.")); return; }
  const W = el.clientWidth || 400, H = 240, M = { t: 14, r: 56, b: 26, l: 48 };
  const svg = s("svg", { width: W, height: H, role: "img", "aria-label": "Average latency over time" });
  const scale = niceScale(Math.max(...pts.map((p) => p.v)) * 1.1, { integer: true });
  const yMax = scale.max;
  axisFrame(svg, W, H, M, scale, (v) => fmtInt(v));
  const n = buckets.length;
  const xOf = (i) => (n === 1 ? (M.l + W - M.r) / 2 : M.l + ((W - M.l - M.r) * i) / (n - 1));
  const yOf = (v) => H - M.b - ((H - M.t - M.b) * v) / yMax;

  // Break the line where a bucket has no data instead of bridging the gap.
  let d = "", prev = null;
  for (const p of pts) {
    d += `${prev !== null && p.i === prev + 1 ? "L" : "M"}${xOf(p.i)},${yOf(p.v)}`;
    prev = p.i;
  }
  svg.append(s("path", { d, fill: "none", stroke: "var(--series-1)", "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round" }));
  // Isolated points would be invisible as zero-length paths: give them dots.
  pts.forEach((p, k) => {
    const lonely = (k === 0 || pts[k - 1].i !== p.i - 1) && (k === pts.length - 1 || pts[k + 1].i !== p.i + 1);
    if (lonely || k === pts.length - 1) {
      svg.append(s("circle", { cx: xOf(p.i), cy: yOf(p.v), r: 4, fill: "var(--series-1)", stroke: "var(--surface-1)", "stroke-width": 2 }));
    }
  });
  const last = pts[pts.length - 1];
  const lbl = s("text", { x: xOf(last.i) + 8, y: yOf(last.v) + 4, class: "end-label" });
  lbl.textContent = fmtMs(last.v);
  svg.append(lbl);

  // Crosshair
  const cross = s("line", { y1: M.t, y2: H - M.b, stroke: "var(--axis)", "stroke-width": 1, visibility: "hidden" });
  const focus = s("circle", { r: 4, fill: "var(--series-1)", stroke: "var(--surface-1)", "stroke-width": 2, visibility: "hidden" });
  svg.append(cross, focus);
  const overlay = s("rect", { x: M.l, y: M.t, width: W - M.l - M.r, height: H - M.t - M.b, fill: "transparent" });
  overlay.addEventListener("mousemove", (e) => {
    const rect = svg.getBoundingClientRect();
    const mx = e.clientX - rect.left;
    let best = pts[0];
    for (const p of pts) if (Math.abs(xOf(p.i) - mx) < Math.abs(xOf(best.i) - mx)) best = p;
    cross.setAttribute("x1", xOf(best.i)); cross.setAttribute("x2", xOf(best.i));
    focus.setAttribute("cx", xOf(best.i)); focus.setAttribute("cy", yOf(best.v));
    cross.setAttribute("visibility", "visible"); focus.setAttribute("visibility", "visible");
    const label = bucket === "hour" ? new Date(best.t).toLocaleString(undefined, { weekday: "short", hour: "2-digit", minute: "2-digit" })
                                    : new Date(best.t).toLocaleDateString(undefined, { month: "short", day: "numeric", timeZone: "UTC" });
    showTooltip(e, label, [["Average latency", fmtMs(best.v)]]);
  });
  overlay.addEventListener("mouseleave", () => {
    hideTooltip();
    cross.setAttribute("visibility", "hidden"); focus.setAttribute("visibility", "hidden");
  });
  svg.append(overlay);
  xLabels(svg, buckets, xOf, H, M, bucket);
  el.append(svg);
}

/* Fill empty buckets so the time axis is continuous. Buckets are UTC (server date_trunc). */
function fillBuckets(rows, days, bucket) {
  const step = bucket === "hour" ? 3600e3 : 86400e3;
  const now = Date.now();
  const end = Math.floor(now / step) * step;
  const count = bucket === "hour" ? days * 24 : days;
  const byT = new Map(rows.map((r) => [new Date(r.bucket).getTime(), r]));
  const out = [];
  for (let k = count - 1; k >= 0; k--) {
    const t = end - k * step;
    const r = byT.get(t);
    out.push({
      t,
      model_calls: r ? r.model_calls : 0,
      cache_hits: r ? r.cache_hits : 0,
      rejected: r ? r.rejected : 0,
      tokens: r ? r.tokens : 0,
      avg_latency_ms: r ? r.avg_latency_ms : null,
    });
  }
  return out;
}

// ----------------------------------------------------------------- overview

const TRAFFIC_SERIES = [
  { key: "model_calls", label: "Model calls", color: "--series-1", dot: "s1" },
  { key: "cache_hits", label: "Cache hits", color: "--series-2", dot: "s2" },
];

function tile(label, value, sub, extra) {
  return h("div", { class: "card tile" },
    h("div", { class: "tile-label" }, label),
    h("div", { class: "tile-value" }, value),
    extra || null,
    sub ? h("div", { class: "tile-sub" }, sub) : null);
}

async function loadOverview() {
  const days = state.days;
  const bucket = days === 1 ? "hour" : "day";
  const [sum, series, models] = await Promise.all([
    api(`/v1/metrics/summary?days=${days}`),
    api(`/v1/metrics/timeseries?days=${days}&bucket=${bucket}`),
    api(`/v1/metrics/models?days=${days}`),
  ]);

  const rejected = sum.rate_limited + sum.budget_exceeded + sum.errors;
  const b = sum.budget;
  const frac = b.used_fraction || 0;
  const meterCls = frac >= 1 ? "crit" : frac >= 0.8 ? "warn" : "";
  const budgetNote = frac >= 1 ? "✕ Budget used up · " : frac >= 0.8 ? "⚠ Near limit · " : "";
  $("#tiles").replaceChildren(
    tile("Requests", fmtInt(sum.requests),
      rejected ? `${fmtInt(sum.rate_limited)} rate limited · ${fmtInt(sum.budget_exceeded)} over budget · ${fmtInt(sum.errors)} errors`
               : "None rejected"),
    tile("Cache hit rate", fmtPct(sum.cache_hit_rate), `${fmtInt(sum.cache_hits)} hits · ${fmtInt(sum.tokens_saved)} tokens saved`),
    tile("Tokens this month", fmtInt(b.used_this_month),
      `${budgetNote}${fmtPct(frac)} of ${fmtInt(b.monthly_token_budget)}`,
      h("div", { class: `meter ${meterCls}`, role: "meter", "aria-valuemin": 0, "aria-valuemax": b.monthly_token_budget,
                 "aria-valuenow": b.used_this_month, "aria-label": "Monthly token budget used" },
        h("span", { style: `width:${Math.min(100, frac * 100).toFixed(1)}%` }))),
    tile("Cost", fmtUsd(sum.cost_usd), `${fmtInt(sum.tokens)} tokens in range`),
    tile("p95 latency", fmtMs(sum.p95_latency_ms), `Average ${fmtMs(sum.avg_latency_ms)}`),
    tile("Live answer checks", fmtPct(sum.live_evals.pass_rate),
      sum.live_evals.count ? `${fmtInt(sum.live_evals.count)} sampled · avg score ${fmtScore(sum.live_evals.avg_score)}` : "No answers sampled yet"),
  );

  const buckets = fillBuckets(series, days, bucket);
  state.lastCharts = { buckets, bucket };
  $("#traffic-legend").replaceChildren(...TRAFFIC_SERIES.map((sr) =>
    h("span", {}, h("i", { class: "swatch", style: `background:var(${sr.color})` }), sr.label)));
  renderCharts();

  const fmtBucket = (t) => bucket === "hour" ? new Date(t).toLocaleString() : new Date(t).toLocaleDateString(undefined, { timeZone: "UTC" });
  const nonEmpty = buckets.filter((x) => x.model_calls || x.cache_hits || x.rejected);
  $("#traffic-table").replaceChildren(table([
    { label: bucket === "hour" ? "Hour" : "Day", render: (r) => fmtBucket(r.t) },
    { label: "Model calls", num: true, render: (r) => fmtInt(r.model_calls) },
    { label: "Cache hits", num: true, render: (r) => fmtInt(r.cache_hits) },
    { label: "Rejected", num: true, render: (r) => fmtInt(r.rejected) },
    { label: "Tokens", num: true, render: (r) => fmtInt(r.tokens) },
  ], nonEmpty, { empty: "No traffic in this range." }));
  $("#latency-table").replaceChildren(table([
    { label: bucket === "hour" ? "Hour" : "Day", render: (r) => fmtBucket(r.t) },
    { label: "Avg latency", num: true, render: (r) => fmtMs(r.avg_latency_ms) },
  ], buckets.filter((x) => x.avg_latency_ms != null), { empty: "No data." }));

  $("#models-table").replaceChildren(table([
    { label: "Model", key: "model" },
    { label: "Requests", num: true, render: (r) => fmtInt(r.requests) },
    { label: "Cache hits", num: true, render: (r) => fmtInt(r.cache_hits) },
    { label: "Tokens", num: true, render: (r) => fmtInt(r.tokens) },
    { label: "Cost", num: true, render: (r) => fmtUsd(r.cost_usd) },
    { label: "Avg model latency", num: true, render: (r) => fmtMs(r.avg_model_latency_ms) },
    { label: "Live relevancy", num: true, render: (r) => scoreCell(r.live_eval_score) },
  ], models, { empty: "No requests in this range yet." }));
}

function renderCharts() {
  if (!state.lastCharts) return;
  const { buckets, bucket } = state.lastCharts;
  stackedColumns($("#traffic-chart"), buckets, TRAFFIC_SERIES, bucket);
  lineChart($("#latency-chart"), buckets, "avg_latency_ms", bucket);
}

// -------------------------------------------------------------------- evals

const SAMPLE_CASES = [
  {
    input: "What does RLS stand for in Postgres?",
    expected_output: "Row Level Security, which restricts which rows each role can see.",
    context: ["Row Level Security (RLS) in Postgres restricts which rows a role can see or modify, using policies."],
  },
  {
    input: "What is pgvector?",
    expected_output: "A Postgres extension for storing vectors and running similarity search.",
    context: ["pgvector is a Postgres extension that adds a vector type and nearest-neighbour similarity search."],
  },
];

async function loadEvals() {
  const [runs, live] = await Promise.all([api("/v1/evals/runs"), api("/v1/evals/live?limit=50")]);
  const metricCols = ["answer_relevancy", "correctness", "faithfulness"]
    .filter((m) => runs.some((r) => r.metrics.includes(m)))
    .map((m) => ({ label: prettyMetric(m), num: true,
                   render: (r) => scoreCell(r.summary?.metrics?.[m]?.avg_score) }));
  $("#runs-table").replaceChildren(table([
    { label: "Name", key: "name" },
    { label: "Model", key: "model" },
    { label: "Status", render: (r) => badge(r.status) },
    { label: "Cases", num: true, render: (r) => fmtInt(r.total_cases) },
    { label: "Pass rate", num: true, render: (r) => fmtPct(r.summary?.pass_rate) },
    ...metricCols,
    { label: "Tokens", num: true, render: (r) => fmtInt(r.summary?.total_tokens) },
    { label: "Cost", num: true, render: (r) => fmtUsd(r.summary?.cost_usd) },
    { label: "Scored by", render: (r) => r.evaluator === "deepeval" ? "DeepEval" : "Heuristic" },
    { label: "Started", render: (r) => fmtTime(r.created_at) },
  ], runs, {
    onRowClick: (r) => openRun(r.id),
    selectedId: state.openRunId,
    empty: "No eval runs yet. Start one below.",
  }));

  $("#live-table").replaceChildren(table([
    { label: "When", render: (r) => fmtTime(r.created_at) },
    { label: "Model", key: "model" },
    { label: "Question", cls: "truncate", render: (r) => r.input, title: (r) => r.input },
    { label: "Score", num: true, render: (r) => scoreCell(r.score) },
    { label: "Result", render: (r) => passBadge(r.passed) },
    { label: "Why", cls: "wrap", key: "reason" },
  ], live, { empty: "No live answers sampled yet. The sample rate is set per tenant." }));

  if (runs.some((r) => r.status === "queued" || r.status === "running")) scheduleRunPoll();
}

function scheduleRunPoll() {
  clearTimeout(state.runPoll);
  state.runPoll = setTimeout(() => { if (state.tab === "evals") loadEvals().catch(console.error); }, 2000);
}

async function openRun(id) {
  state.openRunId = id;
  const run = await api(`/v1/evals/runs/${id}`);
  const byCase = new Map();
  for (const r of run.results) {
    if (!byCase.has(r.case_index)) byCase.set(r.case_index, { ...r, metrics: [] });
    byCase.get(r.case_index).metrics.push(r);
  }
  const panel = $("#run-detail");
  panel.hidden = false;
  panel.replaceChildren(
    h("div", { class: "toolbar" },
      h("h2", {}, `${run.name} · ${run.model}`),
      h("button", { class: "btn small ghost", onclick: () => { panel.hidden = true; state.openRunId = null; loadEvals(); } }, "Close")),
    run.error ? h("p", { class: "error" }, run.error) : null,
    h("p", { class: "muted" },
      `${fmtInt(run.total_cases)} cases · threshold ${run.threshold} · ` +
      `${run.summary?.failed_calls ? `${run.summary.failed_calls} model calls failed · ` : ""}` +
      `scored by ${run.evaluator === "deepeval" ? "DeepEval (LLM judge)" : "the offline heuristic"}`),
    ...[...byCase.values()].map((c) =>
      h("div", { class: "case" },
        h("dl", { class: "case-grid" },
          h("dt", {}, "Input"), h("dd", {}, c.input),
          c.expected_output ? [h("dt", {}, "Expected"), h("dd", {}, c.expected_output)] : null,
          h("dt", {}, "Answer"), h("dd", {}, c.actual_output || "(no answer)")),
        ...c.metrics.map((m) =>
          h("div", { class: "metric-row" },
            h("span", {}, prettyMetric(m.metric)),
            h("span", {}, passBadge(m.passed), " ", fmtScore(m.score)),
            h("span", { class: "muted" }, m.reason || ""))))),
  );
  loadEvals();
  panel.scrollIntoView({ behavior: "smooth", block: "start" });
}

async function submitRun(evt) {
  evt.preventDefault();
  const f = evt.target;
  const msg = $("#run-form-msg");
  let cases;
  try {
    cases = JSON.parse(f.cases.value);
    if (!Array.isArray(cases)) throw new Error("must be a JSON array");
  } catch (e) {
    msg.textContent = `Test cases are not valid JSON: ${e.message}`;
    return;
  }
  const metrics = [...f.querySelectorAll("input[name=metric]:checked")].map((x) => x.value);
  msg.textContent = "Starting…";
  try {
    const res = await api("/v1/evals/runs", {
      method: "POST",
      body: JSON.stringify({ name: f.name.value, model: f.model.value, metrics, threshold: Number(f.threshold.value), cases }),
    });
    msg.textContent = `Run started on ${res.model}.`;
    await loadEvals();
  } catch (e) {
    msg.textContent = e.message;
  }
}

// ------------------------------------------------------------ requests/keys

async function loadRequests() {
  const rows = await api("/v1/requests?limit=100");
  $("#requests-table").replaceChildren(table([
    { label: "When", render: (r) => fmtTime(r.created_at) },
    { label: "Source", key: "source" },
    { label: "Model", render: (r) => r.model_used && r.model_used !== r.model_requested
        ? `${r.model_requested} → ${r.model_used}` : r.model_requested },
    { label: "Status", render: (r) => badge(r.status) },
    { label: "Cache", render: (r) => r.cache === "miss" ? "–" : r.cache },
    { label: "Question", cls: "truncate", render: (r) => r.question || "", title: (r) => r.error || r.question || "" },
    { label: "Tokens", num: true, render: (r) => fmtInt(r.prompt_tokens + r.completion_tokens) },
    { label: "Cost", num: true, render: (r) => fmtUsd(r.cost_usd) },
    { label: "Latency", num: true, render: (r) => fmtMs(r.latency_ms) },
  ], rows, { empty: "No requests yet. Send one to /v1/chat/completions." }));
}

async function loadKeys() {
  if (state.me.role !== "admin") {
    $("#key-form").hidden = true;
    $("#keys-table").replaceChildren(h("div", { class: "empty" }, "Only tenant admins can manage API keys."));
    return;
  }
  const keys = await api("/v1/api-keys");
  $("#keys-table").replaceChildren(table([
    { label: "Name", key: "name" },
    { label: "Key", render: (r) => h("code", {}, `${r.prefix}…`) },
    { label: "Created", render: (r) => fmtTime(r.created_at) },
    { label: "Status", render: (r) => r.revoked_at
        ? h("span", { class: "badge" }, h("i", { class: "dot neutral", "aria-hidden": "true" }), "⊘ revoked")
        : h("span", { class: "badge" }, h("i", { class: "dot good", "aria-hidden": "true" }), "✓ active") },
    { label: "", render: (r) => r.revoked_at ? "" : h("button", { class: "btn small", onclick: () => revokeKey(r) }, "Revoke") },
  ], keys, { empty: "No API keys yet." }));
}

async function revokeKey(key) {
  if (!confirm(`Revoke "${key.name}"? Apps using it will stop working immediately.`)) return;
  await api(`/v1/api-keys/${key.id}`, { method: "DELETE" });
  await loadKeys();
}

async function createKey(evt) {
  evt.preventDefault();
  const res = await api("/v1/api-keys", { method: "POST", body: JSON.stringify({ name: evt.target.name.value }) });
  evt.target.reset();
  const box = $("#new-key");
  const code = h("code", {}, res.key);
  box.replaceChildren(
    h("strong", {}, `Key "${res.name}" created. Copy it now: it will not be shown again.`),
    code,
    h("div", {}, h("button", { class: "btn small", type: "button", onclick: async (e) => {
      await navigator.clipboard.writeText(res.key);
      e.target.textContent = "Copied";
    } }, "Copy")));
  box.hidden = false;
  await loadKeys();
}

// ---------------------------------------------------------------- app shell

const LOADERS = { overview: loadOverview, evals: loadEvals, requests: loadRequests, keys: loadKeys };

function showTab(tab) {
  state.tab = tab;
  document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  document.querySelectorAll(".tab-panel").forEach((p) => { p.hidden = p.id !== `tab-${tab}`; });
  LOADERS[tab]().catch((e) => console.error(e));
}

async function startApp() {
  state.me = await api("/auth/me");
  $("#tenant-name").textContent = state.me.tenant.name;
  $("#user-email").textContent = state.me.email || "";
  const sel = $("#run-model");
  sel.replaceChildren(...state.me.tenant.allowed_models.map((m) => h("option", { value: m }, m)));
  if (!$("#run-cases").value) $("#run-cases").value = JSON.stringify(SAMPLE_CASES, null, 2);
  const health = await fetch("/healthz").then((r) => r.json()).catch(() => null);
  if (health) {
    $("#evaluator-note").textContent = health.evaluator === "deepeval"
      ? "Scores come from DeepEval with an LLM judge."
      : "Scores come from the offline heuristic. Set EVAL_JUDGE_MODEL to score with DeepEval.";
  }
  $("#login-view").hidden = true;
  $("#app-view").hidden = false;
  showTab(state.tab);
}

function logout() {
  state.token = null;
  sessionStorage.removeItem("tg_token");
  $("#app-view").hidden = true;
  $("#login-view").hidden = false;
}

$("#login-form").addEventListener("submit", async (evt) => {
  evt.preventDefault();
  const f = evt.target;
  const err = $("#login-error");
  err.hidden = true;
  try {
    const res = await api("/auth/login", {
      method: "POST",
      body: JSON.stringify({ tenant: f.tenant.value.trim(), email: f.email.value.trim(), password: f.password.value }),
    });
    state.token = res.access_token;
    sessionStorage.setItem("tg_token", state.token);
    f.password.value = "";
    await startApp();
  } catch (e) {
    err.textContent = e.message;
    err.hidden = false;
  }
});

$("#logout").addEventListener("click", logout);
document.querySelectorAll(".tab").forEach((b) => b.addEventListener("click", () => showTab(b.dataset.tab)));
document.querySelectorAll(".seg").forEach((b) => b.addEventListener("click", () => {
  state.days = Number(b.dataset.days);
  document.querySelectorAll(".seg").forEach((x) => x.classList.toggle("active", x === b));
  loadOverview().catch(console.error);
}));
$("#run-form").addEventListener("submit", submitRun);
$("#key-form").addEventListener("submit", (e) => createKey(e).catch((x) => alert(x.message)));

// Redraw when a chart's container changes width (window resize, layout settling, panes).
let resizeTimer;
const chartWidths = new Map();
const ro = new ResizeObserver((entries) => {
  const changed = entries.some((e) => {
    const w = Math.round(e.contentRect.width);
    const prev = chartWidths.get(e.target);
    chartWidths.set(e.target, w);
    return prev !== undefined && prev !== w;
  });
  if (changed) { clearTimeout(resizeTimer); resizeTimer = setTimeout(renderCharts, 120); }
});
ro.observe($("#traffic-chart"));
ro.observe($("#latency-chart"));
setInterval(() => { if (state.token && !document.hidden && state.tab === "overview") loadOverview().catch(() => {}); }, 30000);

if (state.token) startApp().catch(() => logout());
else $("#login-view").hidden = false;
