// Dashboard chart keyboard scrubbing, live-readout, summary, and data-table
// tests run against the real inline script extracted from
// dashboard/static/index.html.
//
// Run: node dashboard/tests/dashboard_chart_a11y.mjs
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

function makeCanvasCtx() {
  return {
    setTransform() {},
    clearRect() {},
    beginPath() {},
    moveTo() {},
    lineTo() {},
    closePath() {},
    stroke() {},
    fill() {},
    arc() {},
    setLineDash() {},
  };
}

let innerHtmlWrites = 0;

function makeEl(tag, init = {}) {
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
    getContext() { return makeCanvasCtx(); },
  };
  let text = '';
  Object.defineProperty(el, 'textContent', {
    configurable: true,
    get() { return text; },
    set(v) { text = String(v); el.children.length = 0; },
  });
  Object.defineProperty(el, 'innerHTML', {
    configurable: true,
    get() { return ''; },
    set() { innerHtmlWrites += 1; },
  });
  return el;
}

const ids = [
  'beacon', 'headline', 'subline', 'economy', 'chart', 'tip', 'chart-panel',
  'chart-summary', 'chart-table-toggle', 'chart-table-wrap', 'chart-table',
  'chart-table-caption', 'chart-table-head', 'chart-table-body',
  'gval', 'gunit', 'glabel', 'links', 'home', 'uptime', 'version',
  'pid', 'cfghash', 'notice', 'live-polite', 'live-assertive',
];
let loadSeq = 0;
let byId = null;
let tabTraffic = null;
let tabLatency = null;
let tabLoss = null;
let tabs = null;
let tablist = null;
let pollFn = null;
let statusPayload = { mode: 'aggregate', primary: null, legs_carrying: 0, paths: [] };
let seriesPayload = null;

const html = fs.readFileSync(HTML_PATH, 'utf8');
const script = extractInlineScript(html);

async function bootDashboard(initialStatus, initialSeries) {
  byId = Object.fromEntries(ids.map((id) => [id, makeEl('div', { id })]));
  byId.tip.hidden = true;
  byId.tip.setAttribute('aria-live', 'off');
  byId['chart-table-wrap'].hidden = true;
  byId['chart-table-toggle'].setAttribute('aria-expanded', 'false');
  byId['chart-table-toggle'].textContent = 'View data table';
  byId['chart-panel'].setAttribute('role', 'tabpanel');
  byId['chart-panel'].setAttribute('aria-labelledby', 'tab-throughput');

  tabTraffic = makeTab('tab-throughput', 'throughput', true);
  tabLatency = makeTab('tab-rtt', 'rtt', false);
  tabLoss = makeTab('tab-loss', 'loss', false);
  tabs = [tabTraffic, tabLatency, tabLoss];
  tablist = makeEl('div', { className: 'tabs', attrs: { role: 'tablist' } });

  const body = makeEl('body');
  globalThis.window = { devicePixelRatio: 1 };
  globalThis.requestAnimationFrame = (fn) => { fn(); return 1; };
  globalThis.document = {
    body,
    activeElement: body,
    createElement: (tag) => makeEl(tag),
    getElementById: (id) => byId[id] || null,
    querySelectorAll: (sel) => {
      if (sel === '.tab') return tabs;
      if (sel === '.tabs') return [tablist];
      return [];
    },
  };

  statusPayload = initialStatus;
  seriesPayload = initialSeries;

  globalThis.fetch = async (url) => {
    if (url === 'api/series') {
      if (!seriesPayload) return { ok: false, status: 404, json: async () => ({}) };
      return { ok: true, status: 200, json: async () => seriesPayload };
    }
    return { ok: true, status: 200, json: async () => statusPayload };
  };

  pollFn = null;
  globalThis.setInterval = (fn) => { pollFn = fn; return 1; };

  loadSeq += 1;
  const tagged = script + `\n// load ${loadSeq}`;
  await import('data:text/javascript;base64,' + Buffer.from(tagged).toString('base64'));
  await new Promise((r) => setTimeout(r, 0));
}

const results = [];
function check(name, got, want) {
  results.push({ name, ok: JSON.stringify(got) === JSON.stringify(want), got, want });
}

function chartKey(key, mods = {}) {
  let prevented = false;
  byId.chart.dispatch('keydown', {
    key,
    shiftKey: Boolean(mods.shiftKey),
    altKey: Boolean(mods.altKey),
    ctrlKey: Boolean(mods.ctrlKey),
    metaKey: Boolean(mods.metaKey),
    preventDefault() { prevented = true; },
  });
  return prevented;
}

function tipValues() {
  const rows = byId.tip.children.slice(1);
  return rows.map((row) => [row.children[1].textContent, row.children[2].textContent]);
}

function makeSeedPoints(count) {
  const base = 1700000000000;
  const pts = [];
  for (let i = 0; i < count; i++) {
    pts.push({
      t: base + i * 1000,
      paths: {
        eth0: { tx_bps: (i + 1) * 1000000, rx_bps: 0, rtt_ms: 20 + i, loss_pct: 0 },
        wlan0: { tx_bps: 0, rx_bps: (i + 1) * 500000, rtt_ms: 40 + i, loss_pct: 1.5 },
      },
    });
  }
  return pts;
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

const XSS_LABEL = '<img src=x onerror=alert(1)>';

async function testEmptyAndSingleSample() {
  await bootDashboard({ mode: 'aggregate', primary: null, legs_carrying: 0, paths: [] }, null);
  byId.chart.focus();
  const prevEmpty = chartKey('ArrowLeft');
  check('empty series ArrowLeft prevents default without throwing', prevEmpty, true);
  check('empty series keeps tip hidden', byId.tip.hidden, true);
  check('empty series summary reports 0 links and 0 samples',
    byId['chart-summary'].textContent.startsWith('Traffic chart, 0 links, 0 samples.'), true);

  const toggle = byId['chart-table-toggle'];
  toggle.dispatch('click', {});
  const emptyCell = byId['chart-table-body'].children[0].children[0];
  check('empty series shows empty-state row while table is open',
    emptyCell.textContent, 'No samples recorded yet.');
  toggle.dispatch('click', {});

  statusPayload = {
    mode: 'aggregate',
    primary: 'eth0',
    legs_carrying: 1,
    paths: [
      { name: 'eth0', label: 'WAN A', state: 'up', effective_weight: 100, tx_bps: 2000000, rx_bps: 0, rtt_ms: 25, loss_pct: 0 },
    ],
  };
  await pollFn();
  byId.chart.focus();
  chartKey('ArrowLeft');
  check('single-sample series keeps tip hidden', byId.tip.hidden, true);
  check('single-sample summary reports 1 link and 1 sample',
    byId['chart-summary'].textContent.startsWith('Traffic chart, 1 link, 1 sample.'), true);
  byId.chart.blur();
}

async function testKeyboardScrubbingAndAriaLive() {
  const seededStatus = {
    mode: 'aggregate',
    primary: 'eth0',
    legs_carrying: 2,
    paths: [
      { name: 'eth0', label: 'WAN A', state: 'up', effective_weight: 60, tx_bps: 35000000, rx_bps: 0, rtt_ms: 54, loss_pct: 0 },
      { name: 'wlan0', label: XSS_LABEL, state: 'up', effective_weight: 40, tx_bps: 0, rx_bps: 17500000, rtt_ms: 74, loss_pct: 1.5 },
    ],
  };
  await bootDashboard(seededStatus, { points: makeSeedPoints(34) });

  byId.chart.focus();
  check('focus shows tip with aria-live polite', {
    hidden: byId.tip.hidden,
    live: byId.tip.getAttribute('aria-live'),
    values: tipValues(),
  }, {
    hidden: false,
    live: 'polite',
    values: [['WAN A', '35.00 Mbps'], [XSS_LABEL, '17.50 Mbps']],
  });

  const prevLeft = chartKey('ArrowLeft');
  check('ArrowLeft steps back 1 sample', { prev: prevLeft, values: tipValues() }, {
    prev: true,
    values: [['WAN A', '34.00 Mbps'], [XSS_LABEL, '17.00 Mbps']],
  });

  chartKey('ArrowLeft', { shiftKey: true });
  check('Shift+ArrowLeft jumps back 10 samples', tipValues(),
    [['WAN A', '24.00 Mbps'], [XSS_LABEL, '12.00 Mbps']]);

  chartKey('ArrowRight', { shiftKey: true });
  check('Shift+ArrowRight jumps forward 10 samples', tipValues(),
    [['WAN A', '34.00 Mbps'], [XSS_LABEL, '17.00 Mbps']]);

  chartKey('ArrowRight');
  check('ArrowRight steps forward 1 sample', tipValues(),
    [['WAN A', '35.00 Mbps'], [XSS_LABEL, '17.50 Mbps']]);

  chartKey('Home');
  check('Home jumps to oldest sample', tipValues(),
    [['WAN A', '1.00 Mbps'], [XSS_LABEL, '500.0 Kbps']]);

  chartKey('End');
  check('End jumps to newest sample', tipValues(),
    [['WAN A', '35.00 Mbps'], [XSS_LABEL, '17.50 Mbps']]);

  const prevTab = chartKey('Tab');
  const prevAlt = chartKey('ArrowLeft', { altKey: true });
  check('unrelated and Alt-modified keys are not prevented', [prevTab, prevAlt], [false, false]);
  check('ignored keys preserve active scrub sample', tipValues(),
    [['WAN A', '35.00 Mbps'], [XSS_LABEL, '17.50 Mbps']]);

  const prevEsc = chartKey('Escape');
  check('Escape hides tip and resets aria-live off', {
    prev: prevEsc,
    hidden: byId.tip.hidden,
    live: byId.tip.getAttribute('aria-live'),
  }, { prev: true, hidden: true, live: 'off' });

  byId.chart.focus();
  check('re-focus restores polite live tip', byId.tip.hidden, false);
  byId.chart.blur();
  check('blur hides tip and resets aria-live off', {
    hidden: byId.tip.hidden,
    live: byId.tip.getAttribute('aria-live'),
  }, { hidden: true, live: 'off' });
}

async function testPointerHoverAndTabSwitchReset() {
  byId.chart.focus();
  check('keyboard focus starts polite before pointer hover', byId.tip.getAttribute('aria-live'), 'polite');

  byId.chart.dispatch('mousemove', { clientX: 295 });
  check('pointer hover switches aria-live to off and shows tip', {
    hidden: byId.tip.hidden,
    live: byId.tip.getAttribute('aria-live'),
  }, { hidden: false, live: 'off' });

  byId.chart.dispatch('mouseleave', {});
  check('pointer mouseleave hides tip', byId.tip.hidden, true);

  byId.chart.focus();
  check('keyboard focus re-opens tip before tab switch', byId.tip.hidden, false);
  tabLatency.dispatch('click', {});
  check('switching metric tab hides tip and resets aria-live off', {
    hidden: byId.tip.hidden,
    live: byId.tip.getAttribute('aria-live'),
  }, { hidden: true, live: 'off' });
  check('switching metric tab updates chart summary to Latency with cached samples',
    byId['chart-summary'].textContent.startsWith('Latency chart, 2 links, 35 samples.'), true);
}

async function testDataTableToggleAndXssSafety() {
  tabTraffic.dispatch('click', {});

  const btn = byId['chart-table-toggle'];
  const wrap = byId['chart-table-wrap'];
  check('table starts collapsed', {
    expanded: btn.getAttribute('aria-expanded'),
    label: btn.textContent,
    hidden: wrap.hidden,
  }, { expanded: 'false', label: 'View data table', hidden: true });

  btn.dispatch('click', {});
  const headers = byId['chart-table-head'].children[0].children.map((th) => th.textContent);
  const rows = byId['chart-table-body'].children;
  const firstRow = rows[0].children.slice(1).map((td) => td.textContent);
  const lastRow = rows[rows.length - 1].children.slice(1).map((td) => td.textContent);
  check('clicking toggle opens table and updates aria-expanded', {
    expanded: btn.getAttribute('aria-expanded'),
    label: btn.textContent,
    hidden: wrap.hidden,
  }, { expanded: 'true', label: 'Hide data table', hidden: false });
  check('table headers include Time and literal link labels', headers, ['Time', 'WAN A', XSS_LABEL]);
  check('table caps rendered rows at 30 newest samples', rows.length, 30);
  check('newest row is first in table', firstRow, ['35.00 Mbps', '17.50 Mbps']);
  check('30th row matches oldest sample in 30-row window', lastRow, ['6.00 Mbps', '3.00 Mbps']);

  tabLoss.dispatch('click', {});
  const lossRows = byId['chart-table-body'].children;
  const firstLossRow = lossRows[0].children.slice(1).map((td) => td.textContent);
  check('switching to Loss renders cached Loss values while table is open',
    firstLossRow, ['0.0 %', '1.5 %']);

  btn.dispatch('click', {});
  check('clicking toggle again hides table', {
    expanded: btn.getAttribute('aria-expanded'),
    label: btn.textContent,
    hidden: wrap.hidden,
  }, { expanded: 'false', label: 'View data table', hidden: true });
  check('innerHTML is never written during chart and table rendering', innerHtmlWrites, 0);
}

await testEmptyAndSingleSample();
await testKeyboardScrubbingAndAriaLive();
await testPointerHoverAndTabSwitchReset();
await testDataTableToggleAndXssSafety();

for (const r of results) {
  console.log(`${r.ok ? 'pass' : 'FAIL'}  ${r.name}`
    + (r.ok ? '' : `\n        got ${JSON.stringify(r.got)}  want ${JSON.stringify(r.want)}`));
}
const failed = results.filter((r) => !r.ok).length;
console.log(`\n${results.length - failed}/${results.length} passed`);
process.exit(failed ? 1 : 0);
