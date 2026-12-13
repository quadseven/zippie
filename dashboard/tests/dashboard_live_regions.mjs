// Dashboard live-region announcement tests run against the real inline script
// extracted from dashboard/static/index.html.
//
// Run: node dashboard/tests/dashboard_live_regions.mjs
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

function makeEl(tag) {
  const el = {
    tagName: tag,
    className: '',
    textContent: '',
    hidden: false,
    dataset: {},
    _attrs: {},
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
    addEventListener() {},
    setAttribute(name, value) { this._attrs[name] = String(value); },
    getAttribute(name) { return name in this._attrs ? this._attrs[name] : null; },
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

function trackWrites(el) {
  const writes = [];
  let text = el.textContent;
  Object.defineProperty(el, 'textContent', {
    get() { return text; },
    set(v) { text = String(v); writes.push(text); },
  });
  return writes;
}

const ids = [
  'beacon', 'headline', 'subline', 'economy', 'chart', 'tip',
  'gval', 'gunit', 'glabel', 'links', 'home', 'uptime', 'version',
  'pid', 'cfghash', 'notice', 'live-polite', 'live-assertive',
];
const byId = Object.fromEntries(ids.map((id) => [id, makeEl('div')]));
const politeWrites = trackWrites(byId['live-polite']);
const assertiveWrites = trackWrites(byId['live-assertive']);

const pendingFrames = [];
globalThis.requestAnimationFrame = (fn) => { pendingFrames.push(fn); return pendingFrames.length; };
function flushFrames() {
  while (pendingFrames.length) pendingFrames.shift()();
}

const body = makeEl('body');
globalThis.window = { devicePixelRatio: 1 };
globalThis.document = {
  body,
  activeElement: body,
  createElement: makeEl,
  getElementById: (id) => byId[id] || null,
  querySelectorAll: () => [],
};

let statusPayload = {
  mode: 'aggregate',
  primary: 'eth0',
  legs_carrying: 2,
  paths: [
    { name: 'eth0', state: 'up', effective_weight: 50, tx_bps: 1000, rx_bps: 1000, rtt_ms: 20, loss_pct: 0 },
    { name: 'wlan0', state: 'up', effective_weight: 50, tx_bps: 1000, rx_bps: 1000, rtt_ms: 25, loss_pct: 0 },
  ],
};
let failStatus = false;

globalThis.fetch = async (url) => {
  if (url === 'api/series') return { ok: false, status: 404, json: async () => ({}) };
  if (failStatus) throw new Error('connection refused');
  return { ok: true, status: 200, json: async () => statusPayload };
};

let pollFn = null;
globalThis.setInterval = (fn) => { pollFn = fn; return 1; };

const html = fs.readFileSync(HTML_PATH, 'utf8');
const script = extractInlineScript(html);
await import('data:text/javascript;base64,' + Buffer.from(script).toString('base64'));
await new Promise((r) => setTimeout(r, 0));
flushFrames();

const results = [];
function check(name, got, want) {
  results.push({ name, ok: JSON.stringify(got) === JSON.stringify(want), got, want });
}

function makeStatus(overrides) {
  return {
    mode: 'aggregate',
    primary: 'eth0',
    legs_carrying: 2,
    paths: [
      { name: 'eth0', state: 'up', effective_weight: 50, tx_bps: 1000, rx_bps: 1000, rtt_ms: 20, loss_pct: 0 },
      { name: 'wlan0', state: 'up', effective_weight: 50, tx_bps: 1000, rx_bps: 1000, rtt_ms: 25, loss_pct: 0 },
    ],
    ...overrides,
  };
}

async function runPoliteTransitions() {
  check('initial up poll writes one polite announcement',
        politeWrites.slice(), ['Bonded across 2 links. Primary eth0.']);
  check('initial up poll writes no assertive alert', assertiveWrites.slice(), []);

  politeWrites.length = 0;
  await pollFn();
  await pollFn();
  flushFrames();
  check('identical 1-second up polls stay silent', politeWrites.slice(), []);

  // Transition up -> degraded announces once politely and stays silent on repeat polls.
  statusPayload = makeStatus({
    legs_carrying: 1,
    paths: [
      { name: 'eth0', state: 'up', effective_weight: 50, tx_bps: 1000, rx_bps: 1000, rtt_ms: 20, loss_pct: 0 },
      { name: 'wlan0', state: 'degraded', effective_weight: 0, tx_bps: 0, rx_bps: 0, rtt_ms: 120, loss_pct: 5 },
    ],
  });
  await pollFn();
  await pollFn();
  flushFrames();
  check('up to degraded writes one polite announcement',
        politeWrites.slice(), ['Degraded — 1 of 2 carrying. Primary eth0.']);

  // Primary link change announces politely.
  politeWrites.length = 0;
  statusPayload = makeStatus({ primary: 'wlan0' });
  await pollFn();
  await pollFn();
  flushFrames();
  check('primary link change writes one polite announcement',
        politeWrites.slice(), ['Bonded across 2 links. Primary wlan0.']);
}

async function runAssertiveEscalations() {
  politeWrites.length = 0;
  assertiveWrites.length = 0;

  // All links down escalates assertively once.
  statusPayload = makeStatus({
    primary: null,
    legs_carrying: 0,
    paths: [
      { name: 'eth0', state: 'down', effective_weight: 0, loss_pct: 100 },
      { name: 'wlan0', state: 'down', effective_weight: 0, loss_pct: 100 },
    ],
  });
  await pollFn();
  await pollFn();
  flushFrames();
  check('state down writes one assertive alert',
        assertiveWrites.slice(), ['No link carrying traffic']);

  // Return to up before simulating /api/status failure.
  statusPayload = makeStatus({ primary: 'eth0' });
  await pollFn();
  flushFrames();
  politeWrites.length = 0;
  assertiveWrites.length = 0;

  // /api/status failure emits one assertive Agent unreachable alert across repeated polls.
  document.activeElement = document.body;
  failStatus = true;
  await pollFn();
  await pollFn();
  flushFrames();
  check('api failure writes one assertive Agent unreachable alert',
        assertiveWrites.slice(), ['Agent unreachable. Showing nothing rather than stale numbers.']);
  check('assertive alert does not move focus', document.activeElement === document.body, true);

  // Recovery back to the same prior up phrase clears first, then writes on next animation frame.
  politeWrites.length = 0;
  assertiveWrites.length = 0;
  failStatus = false;
  await pollFn();
  check('recovery clears polite region before animation frame when repeating phrase',
        byId['live-polite'].textContent, '');
  flushFrames();
  check('recovery writes polite phrase after animation frame',
        byId['live-polite'].textContent, 'Bonded across 2 links. Primary eth0.');
  check('recovery clears assertive region', assertiveWrites.slice(), ['']);
}

function findAllByClass(root, cls, out = []) {
  if (root.className.split(/\s+/).includes(cls)) out.push(root);
  for (const child of root.children || []) findAllByClass(child, cls, out);
  return out;
}

function metricByLabel(card, label) {
  return findAllByClass(card, 'metric').find((m) => m.children[0]?.textContent === label);
}

async function checkMetricWarningCues() {
  failStatus = false;
  statusPayload = makeStatus({
    legs_carrying: 2,
    paths: [
      {
        name: 'starlink', label: 'Starlink', state: 'up', effective_weight: 65,
        tx_bps: 1000, rx_bps: 1000, rtt_ms: 34, loss_pct: 0,
      },
      {
        name: 'hotel-wifi', label: 'Hotel Wi-Fi', state: 'degraded', effective_weight: 35,
        tx_bps: 1000, rx_bps: 1000, rtt_ms: 183, loss_pct: 6.4,
      },
      {
        name: 'cell-sim', label: 'Cell SIM', state: 'degraded', effective_weight: 0,
        tx_bps: 1000, rx_bps: 1000, rtt_ms: 80, loss_pct: 2.4,
      },
    ],
  });
  await pollFn();
  flushFrames();

  const [starlinkCard, hotelCard, cellCard] = byId.links.children;
  const okLatencyV = metricByLabel(starlinkCard, 'Latency').children[1];
  check('healthy latency has no warning cue', findAllByClass(okLatencyV, 'metric-cue').length, 0);
  check('healthy latency has no sr-only severity text', findAllByClass(okLatencyV, 'sr-only').length, 0);

  const warnLatencyV = metricByLabel(hotelCard, 'Latency').children[1];
  const warnLatCue = findAllByClass(warnLatencyV, 'metric-cue')[0];
  check('high latency sets data-warn', warnLatencyV.dataset.warn, 'true');
  check('high latency renders amber warning triangle', warnLatCue?.textContent, '\u25b2');
  check('warning triangle is aria-hidden', warnLatCue?.getAttribute('aria-hidden'), 'true');
  check('high latency appends sr-only warning text',
        findAllByClass(warnLatencyV, 'sr-only').map((n) => n.textContent), [' warning']);

  const warnLossV = metricByLabel(cellCard, 'Loss').children[1];
  check('moderate loss renders warning triangle',
        findAllByClass(warnLossV, 'metric-cue').map((n) => n.textContent), ['\u25b2']);
  check('moderate loss appends sr-only warning text',
        findAllByClass(warnLossV, 'sr-only').map((n) => n.textContent), [' warning']);

  const badLossV = metricByLabel(hotelCard, 'Loss').children[1];
  const badLossCues = findAllByClass(badLossV, 'metric-cue');
  check('critical loss sets data-bad', badLossV.dataset.bad, 'true');
  check('critical loss renders only critical cross glyph',
        badLossCues.map((n) => n.textContent), ['\u2715']);
  check('critical cross is aria-hidden', badLossCues[0]?.getAttribute('aria-hidden'), 'true');
  check('critical loss appends only sr-only critical text',
        findAllByClass(badLossV, 'sr-only').map((n) => n.textContent), [' critical']);
}

async function checkProgressbarAttributes() {
  failStatus = false;
  statusPayload = makeStatus({
    legs_carrying: 2,
    paths: [
      {
        name: 'starlink', label: 'Starlink', state: 'up', effective_weight: 65,
        tx_bps: 1000, rx_bps: 1000, rtt_ms: 34, loss_pct: 0,
      },
      {
        name: 'hotel-wifi', label: 'Hotel Wi-Fi', state: 'degraded', effective_weight: 35,
        tx_bps: 1000, rx_bps: 1000, rtt_ms: 183, loss_pct: 6.4,
        usage_gb: 41.2, monthly_cap_gb: 50,
      },
    ],
  });
  await pollFn();
  flushFrames();

  const [starlinkCard, hotelCard] = byId.links.children;
  const starlinkShare = findAllByClass(starlinkCard, 'share-track')[0];
  const hotelShare = findAllByClass(hotelCard, 'share-track')[0];
  const hotelCap = findAllByClass(hotelCard, 'cap-track')[0];

  check('starlink share-track ARIA attributes', {
    role: starlinkShare.getAttribute('role'),
    min: starlinkShare.getAttribute('aria-valuemin'),
    max: starlinkShare.getAttribute('aria-valuemax'),
    now: starlinkShare.getAttribute('aria-valuenow'),
    label: starlinkShare.getAttribute('aria-label'),
  }, {
    role: 'progressbar', min: '0', max: '100', now: '65', label: 'Starlink traffic share',
  });

  check('hotel share-track ARIA attributes', {
    role: hotelShare.getAttribute('role'),
    min: hotelShare.getAttribute('aria-valuemin'),
    max: hotelShare.getAttribute('aria-valuemax'),
    now: hotelShare.getAttribute('aria-valuenow'),
    label: hotelShare.getAttribute('aria-label'),
  }, {
    role: 'progressbar', min: '0', max: '100', now: '35', label: 'Hotel Wi-Fi traffic share',
  });

  check('hotel cap-track ARIA attributes', {
    role: hotelCap.getAttribute('role'),
    min: hotelCap.getAttribute('aria-valuemin'),
    max: hotelCap.getAttribute('aria-valuemax'),
    now: hotelCap.getAttribute('aria-valuenow'),
    label: hotelCap.getAttribute('aria-label'),
  }, {
    role: 'progressbar', min: '0', max: '100', now: '82.4', label: 'Hotel Wi-Fi monthly data cap',
  });
}

await runPoliteTransitions();
await runAssertiveEscalations();
await checkMetricWarningCues();
await checkProgressbarAttributes();

for (const r of results) {
  console.log(`${r.ok ? 'pass' : 'FAIL'}  ${r.name}`
    + (r.ok ? '' : `\n        got ${JSON.stringify(r.got)}  want ${JSON.stringify(r.want)}`));
}
const failed = results.filter((r) => !r.ok).length;
console.log(`\n${results.length - failed}/${results.length} passed`);
process.exit(failed ? 1 : 0);
