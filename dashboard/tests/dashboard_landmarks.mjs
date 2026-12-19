// Dashboard landmark and link card heading behavioral tests run against
// the real inline script extracted from dashboard/static/index.html.
//
// Run: node dashboard/tests/dashboard_landmarks.mjs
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
    id: '',
    className: '',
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

const ids = [
  'beacon', 'headline', 'subline', 'economy', 'chart', 'tip',
  'gval', 'gunit', 'glabel', 'links', 'home', 'uptime', 'version',
  'pid', 'cfghash', 'notice', 'live-polite', 'live-assertive',
];
const byId = Object.fromEntries(ids.map((id) => [id, makeEl('div')]));

globalThis.requestAnimationFrame = (fn) => { fn(); return 1; };
globalThis.window = { devicePixelRatio: 1 };
globalThis.document = {
  body: makeEl('body'),
  createElement: makeEl,
  getElementById: (id) => byId[id] || null,
  querySelectorAll: () => [],
};

let statusPayload = { mode: 'aggregate', primary: 'eth0', legs_carrying: 0, paths: [] };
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

const results = [];
function check(name, got, want) {
  results.push({ name, ok: JSON.stringify(got) === JSON.stringify(want), got, want });
}

function summarizeCards(cards) {
  return cards.map((card) => {
    const top = card.children[0];
    const heading = top && top.children ? top.children[0] : null;
    return {
      sectionTag: card.tagName,
      labelledBy: card.getAttribute('aria-labelledby'),
      headingTag: heading ? heading.tagName : null,
      headingId: heading ? heading.id : null,
      headingClass: heading ? heading.className : null,
      headingText: heading ? heading.textContent : null,
    };
  });
}

async function checkEmptyStateCard() {
  failStatus = false;
  statusPayload = { mode: 'aggregate', primary: null, legs_carrying: 0, paths: [] };
  await pollFn();
  const cards = byId.links.children;
  check('empty paths renders one section card', cards.length, 1);
  check('empty card has no aria-labelledby and no h2', {
    tag: cards[0].tagName,
    className: cards[0].className,
    labelledBy: cards[0].getAttribute('aria-labelledby'),
    text: cards[0].textContent,
    childCount: cards[0].children.length,
  }, {
    tag: 'section',
    className: 'link',
    labelledBy: null,
    text: 'No links configured',
    childCount: 0,
  });
}

async function checkLabeledAndFallbackHeadings() {
  failStatus = false;
  statusPayload = {
    mode: 'aggregate',
    primary: 'wan0',
    legs_carrying: 2,
    paths: [
      { name: 'wan0', label: 'Primary Fiber', state: 'up', effective_weight: 60, tx_bps: 1000, rx_bps: 1000 },
      { name: 'wwan0', state: 'up', effective_weight: 40, tx_bps: 1000, rx_bps: 1000 },
    ],
  };
  await pollFn();
  check('renderLinks pairs each section aria-labelledby with sequential h2 id',
        summarizeCards(byId.links.children), [
          {
            sectionTag: 'section',
            labelledBy: 'link-heading-0',
            headingTag: 'h2',
            headingId: 'link-heading-0',
            headingClass: 'link-name',
            headingText: 'Primary Fiber',
          },
          {
            sectionTag: 'section',
            labelledBy: 'link-heading-1',
            headingTag: 'h2',
            headingId: 'link-heading-1',
            headingClass: 'link-name',
            headingText: 'wwan0',
          },
        ]);
}

async function checkDuplicateAndSpecialCharLabels() {
  failStatus = false;
  statusPayload = {
    mode: 'aggregate',
    primary: 'wifi0',
    legs_carrying: 3,
    paths: [
      { name: 'wifi0', label: 'Hotel Wi-Fi', state: 'up', effective_weight: 34, tx_bps: 500, rx_bps: 500 },
      { name: 'wifi1', label: 'Hotel Wi-Fi', state: 'up', effective_weight: 33, tx_bps: 500, rx_bps: 500 },
      { name: 'wifi2', label: '<img src=x onerror=alert(1)>', state: 'up', effective_weight: 33, tx_bps: 500, rx_bps: 500 },
    ],
  };
  await pollFn();
  check('duplicate and special-char labels get unique index IDs and safe textContent',
        summarizeCards(byId.links.children), [
          {
            sectionTag: 'section',
            labelledBy: 'link-heading-0',
            headingTag: 'h2',
            headingId: 'link-heading-0',
            headingClass: 'link-name',
            headingText: 'Hotel Wi-Fi',
          },
          {
            sectionTag: 'section',
            labelledBy: 'link-heading-1',
            headingTag: 'h2',
            headingId: 'link-heading-1',
            headingClass: 'link-name',
            headingText: 'Hotel Wi-Fi',
          },
          {
            sectionTag: 'section',
            labelledBy: 'link-heading-2',
            headingTag: 'h2',
            headingId: 'link-heading-2',
            headingClass: 'link-name',
            headingText: '<img src=x onerror=alert(1)>',
          },
        ]);
}

async function checkNoticeShownOnStatusFailure() {
  failStatus = true;
  await pollFn();
  check('status failure reveals notice element', byId.notice.hidden, false);
}

await checkEmptyStateCard();
await checkLabeledAndFallbackHeadings();
await checkDuplicateAndSpecialCharLabels();
await checkNoticeShownOnStatusFailure();

for (const r of results) {
  console.log(`${r.ok ? 'pass' : 'FAIL'}  ${r.name}`
    + (r.ok ? '' : `\n        got ${JSON.stringify(r.got)}  want ${JSON.stringify(r.want)}`));
}
const failed = results.filter((r) => !r.ok).length;
console.log(`\n${results.length - failed}/${results.length} passed`);
process.exit(failed ? 1 : 0);
