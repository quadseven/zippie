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
    setAttribute() {},
    getBoundingClientRect() { return { left: 0, width: 300 }; },
    getContext() { return makeCanvasCtx(); },
  };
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

await runPoliteTransitions();
await runAssertiveEscalations();

for (const r of results) {
  console.log(`${r.ok ? 'pass' : 'FAIL'}  ${r.name}`
    + (r.ok ? '' : `\n        got ${JSON.stringify(r.got)}  want ${JSON.stringify(r.want)}`));
}
const failed = results.filter((r) => !r.ok).length;
console.log(`\n${results.length - failed}/${results.length} passed`);
process.exit(failed ? 1 : 0);
