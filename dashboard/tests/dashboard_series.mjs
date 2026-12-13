// Dashboard multi-metric series caching, prepend-merge history, and local tab
// switching tests run against the real inline script extracted from
// dashboard/static/index.html.
//
// Run: node dashboard/tests/dashboard_series.mjs
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const HTML_PATH = path.join(HERE, '..', 'static', 'index.html');

function extractInlineScript(html) {
  const openTag = '<script>';
  const closeTag = '</script>';
  const start = html.indexOf(openTag);
  const end = start === -1 ? -1 : html.indexOf(closeTag, start + openTag.length);
  if (start === -1 || end === -1) {
    throw new Error('Could not find inline <script> in dashboard/static/index.html');
  }
  return html.slice(start + openTag.length, end);
}

function makeCanvasCtx(counters) {
  return {
    setTransform() {},
    clearRect() { counters.clears += 1; },
    beginPath() {},
    moveTo() {},
    lineTo() {},
    closePath() {},
    stroke() { counters.strokes += 1; },
    fill() {},
    arc() { counters.arcs += 1; },
    setLineDash() {},
  };
}

function makeEl(tag, init = {}, canvasCounters = null) {
  const listeners = {};
  const attrs = { ...(init.attrs || {}) };
  const el = {
    tagName: tag,
    id: init.id || '',
    className: init.className || '',
    hidden: Boolean(init.hidden),
    dataset: { ...(init.dataset || {}) },
    style: { setProperty() {} },
    classList: { add() {} },
    children: [],
    width: 300,
    height: 96,
    clientWidth: 300,
    clientHeight: 96,
    offsetWidth: 180,
    append(...kids) { this.children.push(...kids); },
    appendChild(kid) { this.children.push(kid); return kid; },
    addEventListener(type, fn) {
      if (!listeners[type]) listeners[type] = [];
      listeners[type].push(fn);
    },
    dispatch(type, event) {
      for (const fn of listeners[type] || []) fn(event);
    },
    focus() { globalThis.document.activeElement = el; el.dispatch('focus', {}); },
    blur() { globalThis.document.activeElement = globalThis.document.body; el.dispatch('blur', {}); },
    setAttribute(name, value) { attrs[name] = String(value); },
    getAttribute(name) { return name in attrs ? attrs[name] : null; },
    getBoundingClientRect() { return { left: 0, width: 300 }; },
    getContext() { return makeCanvasCtx(canvasCounters || { clears: 0, strokes: 0, arcs: 0 }); },
  };
  let text = '';
  Object.defineProperty(el, 'textContent', {
    configurable: true,
    get() { return text; },
    set(v) { text = String(v); el.children.length = 0; },
  });
  return el;
}

function makeTab(id, metric, selected) {
  return makeEl('button', {
    id,
    className: 'tab',
    dataset: { metric },
    attrs: {
      type: 'button',
      role: 'tab',
      'aria-selected': String(selected),
      'aria-controls': 'chart-panel',
      tabindex: selected ? '0' : '-1',
    },
  });
}

const ELEMENT_IDS = [
  'beacon', 'headline', 'subline', 'economy', 'chart', 'tip', 'chart-panel',
  'chart-summary', 'chart-table-toggle', 'chart-table-wrap', 'chart-table',
  'chart-table-caption', 'chart-table-head', 'chart-table-body',
  'gval', 'gunit', 'glabel', 'links', 'home', 'uptime', 'version',
  'pid', 'cfghash', 'notice', 'live-polite', 'live-assertive',
];

const SCRIPT = extractInlineScript(fs.readFileSync(HTML_PATH, 'utf8'));
let runSeq = 0;

async function bootHarness(fetchImpl) {
  const canvasCounters = { clears: 0, strokes: 0, arcs: 0 };
  const byId = Object.fromEntries(
    ELEMENT_IDS.map((id) => [id, makeEl('div', { id }, canvasCounters)]),
  );
  byId.tip.hidden = true;
  byId.tip.setAttribute('aria-live', 'off');
  byId['chart-table-wrap'].hidden = true;
  byId['chart-table-toggle'].setAttribute('aria-expanded', 'false');
  byId['chart-panel'].setAttribute('role', 'tabpanel');
  byId['chart-panel'].setAttribute('aria-labelledby', 'tab-throughput');

  const tabTraffic = makeTab('tab-throughput', 'throughput', true);
  const tabLatency = makeTab('tab-rtt', 'rtt', false);
  const tabLoss = makeTab('tab-loss', 'loss', false);
  const tabs = [tabTraffic, tabLatency, tabLoss];
  const tablist = makeEl('div', { className: 'tabs', attrs: { role: 'tablist' } });
  const body = makeEl('body');

  globalThis.window = { devicePixelRatio: 1 };
  globalThis.requestAnimationFrame = (fn) => { fn(); return 1; };
  globalThis.document = {
    body,
    activeElement: body,
    createElement: (tag) => makeEl(tag, {}, canvasCounters),
    getElementById: (id) => byId[id] || null,
    querySelectorAll: (sel) => {
      if (sel === '.tab') return tabs;
      if (sel === '.tabs') return [tablist];
      return [];
    },
  };
  globalThis.fetch = fetchImpl;

  let pollFn = null;
  globalThis.setInterval = (fn) => { pollFn = fn; return 1; };

  runSeq += 1;
  const tagged = SCRIPT + `\n// series-test-${runSeq}`;
  await import('data:text/javascript;base64,' + Buffer.from(tagged).toString('base64'));
  await new Promise((r) => setTimeout(r, 0));

  return { byId, tabs: { traffic: tabTraffic, latency: tabLatency, loss: tabLoss }, pollFn, canvasCounters };
}

function headerSnapshot(byId) {
  return [byId.gval.textContent, byId.gunit.textContent, byId.glabel.textContent];
}

function tipValues(byId) {
  return byId.tip.children.slice(1).map((row) => [
    row.children[1].textContent,
    row.children[2].textContent,
  ]);
}

function tableRows(byId) {
  return byId['chart-table-body'].children.map((tr) =>
    tr.children.slice(1).map((td) => td.textContent),
  );
}

const results = [];
function check(name, got, want) {
  results.push({ name, ok: JSON.stringify(got) === JSON.stringify(want), got, want });
}

async function testMultiMetricCacheAndZeroRefetch() {
  let seriesFetches = 0;
  const base = 1700000000000;
  const seriesData = {
    points: [
      {
        t: base,
        paths: {
          eth0: { tx_bps: 1000000, rx_bps: 500000, rtt_ms: 21, loss_pct: 0.2 },
          wlan0: { tx_bps: 200000, rx_bps: 300000, rtt_ms: 48, loss_pct: 1.4 },
        },
      },
      {
        t: base + 1000,
        paths: {
          eth0: { tx_bps: 2000000, rx_bps: 1000000, rtt_ms: 24, loss_pct: 0.4 },
          wlan0: { tx_bps: 400000, rx_bps: 600000, rtt_ms: 52, loss_pct: 2.0 },
        },
      },
    ],
  };
  const statusData = {
    mode: 'aggregate',
    primary: 'eth0',
    legs_carrying: 2,
    paths: [
      { name: 'eth0', label: 'WAN A', state: 'up', effective_weight: 60, tx_bps: 3000000, rx_bps: 1000000, rtt_ms: 19, loss_pct: 0.5 },
      { name: 'wlan0', label: 'WAN B', state: 'up', effective_weight: 40, tx_bps: 500000, rx_bps: 500000, rtt_ms: 45, loss_pct: 3.2 },
    ],
  };

  const h = await bootHarness(async (url) => {
    if (url === 'api/series') {
      seriesFetches += 1;
      return { ok: true, status: 200, json: async () => seriesData };
    }
    return { ok: true, status: 200, json: async () => statusData };
  });

  h.byId['chart-table-toggle'].dispatch('click', {});
  check('initial load fetches api/series once', seriesFetches, 1);
  check('Traffic header shows combined throughput', headerSnapshot(h.byId), ['5.00', 'Mbps', 'combined']);
  check('Traffic table shows 3 cached rows newest first', tableRows(h.byId), [
    ['4.00 Mbps', '1.00 Mbps'],
    ['3.00 Mbps', '1.00 Mbps'],
    ['1.50 Mbps', '500.0 Kbps'],
  ]);

  const strokesBefore = h.canvasCounters.strokes;
  h.tabs.latency.dispatch('click', {});
  check('Latency switch updates header locally without poll', headerSnapshot(h.byId), ['19', 'ms', 'best link']);
  check('Latency switch redraws canvas locally', h.canvasCounters.strokes > strokesBefore, true);
  check('Latency table shows cached rtt history + live sample', tableRows(h.byId), [
    ['19 ms', '45 ms'],
    ['24 ms', '52 ms'],
    ['21 ms', '48 ms'],
  ]);
  h.byId.chart.focus();
  check('Latency tooltip reads cached rtt from sample', tipValues(h.byId), [
    ['WAN A', '19 ms'],
    ['WAN B', '45 ms'],
  ]);

  h.tabs.loss.dispatch('click', {});
  check('Loss switch updates header locally without poll', headerSnapshot(h.byId), ['3.2', '%', 'worst link']);
  check('Loss table shows cached loss history + live sample', tableRows(h.byId), [
    ['0.5 %', '3.2 %'],
    ['0.4 %', '2.0 %'],
    ['0.2 %', '1.4 %'],
  ]);
  h.byId.chart.focus();
  check('Loss tooltip reads cached loss from sample', tipValues(h.byId), [
    ['WAN A', '0.5 %'],
    ['WAN B', '3.2 %'],
  ]);

  // Rapid switches back and forth must never refetch api/series.
  h.tabs.traffic.dispatch('click', {});
  h.tabs.latency.dispatch('click', {});
  h.tabs.loss.dispatch('click', {});
  h.tabs.traffic.dispatch('click', {});
  check('zero extra api/series fetches across rapid tab switches', seriesFetches, 1);
  check('switching back to Traffic restores combined header immediately',
    headerSnapshot(h.byId), ['5.00', 'Mbps', 'combined']);
}

async function testPrependMergeWhenPollFinishesFirst() {
  let resolveSeries = null;
  const seriesPromise = new Promise((resolve) => { resolveSeries = resolve; });
  const liveNow = Date.now();
  const statusData = {
    mode: 'aggregate',
    primary: 'eth0',
    legs_carrying: 1,
    paths: [
      { name: 'eth0', label: 'WAN A', state: 'up', effective_weight: 100, tx_bps: 4000000, rx_bps: 0, rtt_ms: 30, loss_pct: 1.0 },
    ],
  };

  const h = await bootHarness((url) => {
    if (url === 'api/series') return seriesPromise;
    return Promise.resolve({ ok: true, status: 200, json: async () => statusData });
  });

  // poll() has already completed while api/series is still in flight.
  h.byId['chart-table-toggle'].dispatch('click', {});
  check('before seedSeries resolves, only live sample exists', tableRows(h.byId), [['4.00 Mbps']]);

  const strokesBeforeSeed = h.canvasCounters.strokes;
  resolveSeries({
    ok: true,
    status: 200,
    json: async () => ({
      points: [
        { t: liveNow - 3000, paths: { eth0: { tx_bps: 1000000, rx_bps: 0, rtt_ms: 15, loss_pct: 0.1 } } },
        { t: liveNow - 2000, paths: { eth0: { tx_bps: 2000000, rx_bps: 0, rtt_ms: 18, loss_pct: 0.2 } } },
        // Clock-skewed point newer than live[0].t must be excluded to prevent duplicates/non-monotonicity.
        { t: liveNow + 60000, paths: { eth0: { tx_bps: 99000000, rx_bps: 0, rtt_ms: 999, loss_pct: 99.0 } } },
      ],
    }),
  });
  await new Promise((r) => setTimeout(r, 0));

  check('seedSeries redraws canvas after merging behind live poll',
    h.canvasCounters.strokes > strokesBeforeSeed, true);
  check('seedSeries prepends older history ahead of live sample and drops future skew',
    tableRows(h.byId), [['4.00 Mbps'], ['2.00 Mbps'], ['1.00 Mbps']]);
  check('chart summary reflects 3 merged samples',
    h.byId['chart-summary'].textContent.startsWith('Traffic chart, 1 link, 3 samples.'), true);

  h.tabs.latency.dispatch('click', {});
  check('merged history preserves rtt for Latency tab',
    tableRows(h.byId), [['30 ms'], ['18 ms'], ['15 ms']]);
  h.tabs.loss.dispatch('click', {});
  check('merged history preserves loss for Loss tab',
    tableRows(h.byId), [['1.0 %'], ['0.2 %'], ['0.1 %']]);
}

async function testHistoryCapTrimming() {
  let resolveSeries = null;
  const seriesPromise = new Promise((resolve) => { resolveSeries = resolve; });
  const liveNow = Date.now();
  const statusData = {
    mode: 'aggregate',
    primary: 'eth0',
    legs_carrying: 1,
    paths: [
      { name: 'eth0', label: 'WAN A', state: 'up', effective_weight: 100, tx_bps: 500000000, rx_bps: 0, rtt_ms: 12, loss_pct: 0 },
    ],
  };

  const h = await bootHarness((url) => {
    if (url === 'api/series') return seriesPromise;
    return Promise.resolve({ ok: true, status: 200, json: async () => statusData });
  });

  // 245 historical points + 1 live sample = 246 -> trimmed to newest 240.
  const pts = [];
  for (let i = 0; i < 245; i++) {
    pts.push({
      t: liveNow - (245 - i) * 1000,
      paths: { eth0: { tx_bps: (i + 1) * 1000000, rx_bps: 0, rtt_ms: 10 + i, loss_pct: 0 } },
    });
  }
  resolveSeries({ ok: true, status: 200, json: async () => ({ points: pts }) });
  await new Promise((r) => setTimeout(r, 0));

  check('merged series is trimmed to HISTORY=240 samples',
    h.byId['chart-summary'].textContent.startsWith('Traffic chart, 1 link, 240 samples.'), true);

  h.byId.chart.focus();
  h.byId.chart.dispatch('keydown', { key: 'Home', preventDefault() {} });
  // 245 historical + 1 live = 246 total; dropping oldest 6 leaves index 6 (7.00 Mbps) as oldest.
  check('oldest retained sample after trimming 246 -> 240 is 7.00 Mbps',
    tipValues(h.byId), [['WAN A', '7.00 Mbps']]);
  h.byId.chart.dispatch('keydown', { key: 'End', preventDefault() {} });
  check('newest retained sample after trimming is live 500.00 Mbps',
    tipValues(h.byId), [['WAN A', '500.00 Mbps']]);
}

async function testGracefulFallbackOn429() {
  let seriesFetches = 0;
  let tick = 0;
  const payloads = [
    {
      mode: 'aggregate',
      primary: 'eth0',
      legs_carrying: 1,
      paths: [
        { name: 'eth0', label: 'WAN A', state: 'up', effective_weight: 100, tx_bps: 1000000, rx_bps: 0, rtt_ms: 22, loss_pct: 0.3 },
      ],
    },
    {
      mode: 'aggregate',
      primary: 'eth0',
      legs_carrying: 1,
      paths: [
        { name: 'eth0', label: 'WAN A', state: 'up', effective_weight: 100, tx_bps: 2000000, rx_bps: 0, rtt_ms: 33, loss_pct: 1.7 },
      ],
    },
  ];

  const h = await bootHarness(async (url) => {
    if (url === 'api/series') {
      seriesFetches += 1;
      return { ok: false, status: 429, json: async () => ({ error: 'rate_limited' }) };
    }
    const p = payloads[Math.min(tick, payloads.length - 1)];
    tick += 1;
    return { ok: true, status: 200, json: async () => p };
  });

  await h.pollFn();
  h.byId['chart-table-toggle'].dispatch('click', {});
  h.tabs.latency.dispatch('click', {});
  check('HTTP 429 on api/series still caches live Latency samples',
    tableRows(h.byId), [['33 ms'], ['22 ms']]);
  h.tabs.loss.dispatch('click', {});
  check('HTTP 429 on api/series still caches live Loss samples',
    tableRows(h.byId), [['1.7 %'], ['0.3 %']]);
  check('HTTP 429 fallback does not refetch api/series on tab switch', seriesFetches, 1);
}

await testMultiMetricCacheAndZeroRefetch();
await testPrependMergeWhenPollFinishesFirst();
await testHistoryCapTrimming();
await testGracefulFallbackOn429();

for (const r of results) {
  console.log(`${r.ok ? 'pass' : 'FAIL'}  ${r.name}`
    + (r.ok ? '' : `\n        got ${JSON.stringify(r.got)}  want ${JSON.stringify(r.want)}`));
}
const failed = results.filter((r) => !r.ok).length;
console.log(`\n${results.length - failed}/${results.length} passed`);
process.exit(failed ? 1 : 0);
