// Dashboard WAI-ARIA tabs and keyboard navigation tests run against the real
// inline script extracted from dashboard/static/index.html.
//
// Run: node dashboard/tests/dashboard_tabs.mjs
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

function makeEl(tag, init = {}) {
  const listeners = {};
  const attrs = { ...(init.attrs || {}) };
  const el = {
    tagName: tag,
    id: init.id || '',
    className: init.className || '',
    hidden: false,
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
    focus() { globalThis.document.activeElement = el; },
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
  return el;
}

const ids = [
  'beacon', 'headline', 'subline', 'economy', 'chart', 'tip', 'chart-panel',
  'gval', 'gunit', 'glabel', 'links', 'home', 'uptime', 'version',
  'pid', 'cfghash', 'notice', 'live-polite', 'live-assertive',
];
const byId = Object.fromEntries(ids.map((id) => [id, makeEl('div', { id })]));
byId['chart-panel'].setAttribute('role', 'tabpanel');
byId['chart-panel'].setAttribute('aria-labelledby', 'tab-throughput');

const tabTraffic = makeEl('button', {
  id: 'tab-throughput',
  className: 'tab',
  dataset: { metric: 'throughput' },
  attrs: {
    type: 'button',
    role: 'tab',
    'aria-selected': 'true',
    'aria-controls': 'chart-panel',
    tabindex: '0',
  },
});
const tabLatency = makeEl('button', {
  id: 'tab-rtt',
  className: 'tab',
  dataset: { metric: 'rtt' },
  attrs: {
    type: 'button',
    role: 'tab',
    'aria-selected': 'false',
    'aria-controls': 'chart-panel',
    tabindex: '-1',
  },
});
const tabLoss = makeEl('button', {
  id: 'tab-loss',
  className: 'tab',
  dataset: { metric: 'loss' },
  attrs: {
    type: 'button',
    role: 'tab',
    'aria-selected': 'false',
    'aria-controls': 'chart-panel',
    tabindex: '-1',
  },
});
const tabs = [tabTraffic, tabLatency, tabLoss];
const tablist = makeEl('div', { className: 'tabs', attrs: { role: 'tablist' } });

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

let seriesFetches = 0;
const statusPayload = {
  mode: 'aggregate',
  primary: 'eth0',
  legs_carrying: 1,
  paths: [
    { name: 'eth0', state: 'up', effective_weight: 100, tx_bps: 1000, rx_bps: 1000, rtt_ms: 24, loss_pct: 1.5 },
  ],
};

globalThis.fetch = async (url) => {
  if (url === 'api/series') {
    seriesFetches += 1;
    return { ok: false, status: 404, json: async () => ({}) };
  }
  return { ok: true, status: 200, json: async () => statusPayload };
};

let pollFn = null;
globalThis.setInterval = (fn) => { pollFn = fn; return 1; };

const html = fs.readFileSync(HTML_PATH, 'utf8');
const script = extractInlineScript(html);
await import('data:text/javascript;base64,' + Buffer.from(script).toString('base64'));
await new Promise((r) => setTimeout(r, 0));

const results = [];
function check(name, got, want) {
  results.push({ name, ok: JSON.stringify(got) === JSON.stringify(want), got, want });
}

function tabSnapshot() {
  return {
    selected: tabs.map((t) => t.getAttribute('aria-selected')),
    tabindex: tabs.map((t) => t.getAttribute('tabindex')),
    panelLabel: byId['chart-panel'].getAttribute('aria-labelledby'),
    focused: document.activeElement.id || document.activeElement.tagName,
    glabel: byId.glabel.textContent,
  };
}

function pressKey(target, key, mods = {}) {
  let prevented = false;
  tablist.dispatch('keydown', {
    key,
    target,
    altKey: Boolean(mods.altKey),
    ctrlKey: Boolean(mods.ctrlKey),
    metaKey: Boolean(mods.metaKey),
    preventDefault() { prevented = true; },
  });
  return prevented;
}

async function testArrowRightAndWrap() {
  tabTraffic.focus();
  const prev1 = pressKey(tabTraffic, 'ArrowRight');
  await pollFn();
  check('ArrowRight prevents default', prev1, true);
  check('ArrowRight moves Traffic -> Latency', tabSnapshot(), {
    selected: ['false', 'true', 'false'],
    tabindex: ['-1', '0', '-1'],
    panelLabel: 'tab-rtt',
    focused: 'tab-rtt',
    glabel: 'best link',
  });

  pressKey(tabLatency, 'ArrowRight');
  await pollFn();
  check('ArrowRight moves Latency -> Loss', tabSnapshot(), {
    selected: ['false', 'false', 'true'],
    tabindex: ['-1', '-1', '0'],
    panelLabel: 'tab-loss',
    focused: 'tab-loss',
    glabel: 'worst link',
  });

  pressKey(tabLoss, 'ArrowRight');
  await pollFn();
  check('ArrowRight wraps Loss -> Traffic', tabSnapshot(), {
    selected: ['true', 'false', 'false'],
    tabindex: ['0', '-1', '-1'],
    panelLabel: 'tab-throughput',
    focused: 'tab-throughput',
    glabel: 'combined',
  });
}

async function testArrowLeftHomeEnd() {
  const prevLeft = pressKey(tabTraffic, 'ArrowLeft');
  await pollFn();
  check('ArrowLeft prevents default', prevLeft, true);
  check('ArrowLeft wraps Traffic -> Loss', tabSnapshot(), {
    selected: ['false', 'false', 'true'],
    tabindex: ['-1', '-1', '0'],
    panelLabel: 'tab-loss',
    focused: 'tab-loss',
    glabel: 'worst link',
  });

  const prevHome = pressKey(tabLoss, 'Home');
  await pollFn();
  check('Home prevents default', prevHome, true);
  check('Home jumps to Traffic', tabSnapshot(), {
    selected: ['true', 'false', 'false'],
    tabindex: ['0', '-1', '-1'],
    panelLabel: 'tab-throughput',
    focused: 'tab-throughput',
    glabel: 'combined',
  });

  const prevEnd = pressKey(tabTraffic, 'End');
  await pollFn();
  check('End prevents default', prevEnd, true);
  check('End jumps to Loss', tabSnapshot(), {
    selected: ['false', 'false', 'true'],
    tabindex: ['-1', '-1', '0'],
    panelLabel: 'tab-loss',
    focused: 'tab-loss',
    glabel: 'worst link',
  });
}

async function testClickAndReselectNoop() {
  document.activeElement = body;
  byId.tip.hidden = false;
  const fetchesBeforeClick = seriesFetches;
  tabLatency.dispatch('click', {});
  check('click updates state and header without forcing focus or polling', tabSnapshot(), {
    selected: ['false', 'true', 'false'],
    tabindex: ['-1', '0', '-1'],
    panelLabel: 'tab-rtt',
    focused: 'body',
    glabel: 'best link',
  });
  check('click on new tab hides open tooltip', byId.tip.hidden, true);
  check('click on new tab does not refetch api/series', seriesFetches - fetchesBeforeClick, 0);

  byId.tip.hidden = false;
  const fetchesBeforeReselect = seriesFetches;
  tabLatency.dispatch('click', {});
  check('re-selecting active tab does not refetch api/series', seriesFetches - fetchesBeforeReselect, 0);
  check('re-selecting active tab preserves tooltip visibility', byId.tip.hidden, false);
}

async function testIgnoredKeys() {
  const prevTab = pressKey(tabLatency, 'Tab');
  const prevAlt = pressKey(tabLatency, 'ArrowLeft', { altKey: true });
  check('Tab key is not prevented', prevTab, false);
  check('Alt+ArrowLeft is not prevented', prevAlt, false);
  check('ignored keys keep Latency selected', tabSnapshot().panelLabel, 'tab-rtt');
}

await testArrowRightAndWrap();
await testArrowLeftHomeEnd();
await testClickAndReselectNoop();
await testIgnoredKeys();

for (const r of results) {
  console.log(`${r.ok ? 'pass' : 'FAIL'}  ${r.name}`
    + (r.ok ? '' : `\n        got ${JSON.stringify(r.got)}  want ${JSON.stringify(r.want)}`));
}
const failed = results.filter((r) => !r.ok).length;
console.log(`\n${results.length - failed}/${results.length} passed`);
process.exit(failed ? 1 : 0);
