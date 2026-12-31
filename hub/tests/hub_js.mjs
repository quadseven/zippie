// The fleet page's expanded-state and ordering logic, run against the REAL
// hub/static/hub.js.
//
// WHY THIS EXISTS. hub.js is 189 lines of the only thing an operator looks at
// when something is wrong, and until this file nothing in the repository
// executed a single line of it. `worry()` alone decides the whole page - which
// node sorts to the top, and whether the headline says "All quiet" - and a
// silent change to it would be invisible until the day it mattered. That is the
// same shape as every other gap this repo has closed: the Go datapath, the
// bond-agent suite and the hub's own Python all appeared in no workflow at all
// until somebody checked.
//
// WHAT IT DOES NOT DO. It does not render HTML, and it is not a browser. The
// shim below implements only what render() and nodeRow() touch. Anything that
// depends on real layout, real CSS or real <details> semantics beyond the
// `open` property and its `toggle` event is out of reach here and needs a
// browser.
//
// WHY TESTING hub/static/hub.js IS TESTING WHAT SHIPS. The file is copied into
// the zippie-hub ConfigMap at deploy/oke/zippie-hub/hub-app/hub.js, and
// test_hub_app_copy_in_sync.py compares the two by sha and fails if they
// diverge. Without that guard this would be testing a file the cluster never
// serves.
//
// CALIBRATED AGAINST THE LIVE PAGE, 2026-08-10 (#56). The first six checks
// below assert behaviour that was measured in Chrome against the running hub
// before this file was written - expanding `the travel router` and sampling across four poll
// cycles gave open=true at t=5.3/11.3/17.3/23.3s, each time with
// sameNode=false. The shim reproduces that, which is the reason to believe it
// about the last three, where a browser cannot reach: `expanded` is module
// scope in an ES module, and an extension's injected JavaScript runs in an
// isolated world where patching window.fetch does not touch the page at all.
//
// Run: node hub/tests/hub_js.mjs   (exit 0 = pass; the CI job is `hub js`)
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SRC = path.join(HERE, '..', 'static', 'hub.js');

function detach(child) {
  if (!child.parentNode) return;
  const siblings = child.parentNode.children;
  const idx = siblings.indexOf(child);
  if (idx !== -1) siblings.splice(idx, 1);
  child.parentNode = null;
}

function matchesSelector(el, sel) {
  if (sel.startsWith('.')) {
    return el.className.split(/\s+/).includes(sel.slice(1));
  }
  return el.tagName.toLowerCase() === sel.toLowerCase();
}

/** The smallest element that render() and reconciliation can tell from a real one. */
function makeEl(tag) {
  const el = {
    tagName: tag, className: '', title: '', textContent: '',
    dataset: {}, _attrs: {}, parentNode: null, tabIndex: undefined,
    children: [], _l: {}, _open: false, _focusOpts: null,
    setAttribute(name, value) { this._attrs[name] = String(value); },
    getAttribute(name) { return name in this._attrs ? this._attrs[name] : null; },
    contains(target) {
      return this === target || this.children.some((c) => c.contains(target));
    },
    append(...kids) {
      for (const k of kids) {
        detach(k);
        k.parentNode = this;
        this.children.push(k);
      }
    },
    insertBefore(child, ref) {
      if (child.contains(document.activeElement)) {
        // Model browser reorder blur when moving a focused element's ancestor.
        document.activeElement = document.body;
      }
      detach(child);
      child.parentNode = this;
      const idx = ref ? this.children.indexOf(ref) : -1;
      if (idx === -1) this.children.push(child);
      else this.children.splice(idx, 0, child);
      return child;
    },
    remove() {
      if (this.contains(document.activeElement)) {
        document.activeElement = document.body;
      }
      detach(this);
    },
    replaceChildren(...kids) {
      for (const old of [...this.children]) old.remove();
      this.append(...kids);
    },
    focus(opts) {
      this._focusOpts = opts ?? null;
      document.activeElement = this;
    },
    addEventListener(type, fn) { (this._l[type] ||= []).push(fn); },
    querySelector(sel) {
      for (const c of this.children) {
        if (matchesSelector(c, sel)) return c;
        const found = c.querySelector(sel);
        if (found) return found;
      }
      return null;
    },
    set innerHTML(v) {
      this.replaceChildren();
      for (const [, t, cls] of String(v).matchAll(/<(\w+)(?:\s+class="([^"]*)")?><\/\1>/g)) {
        const c = makeEl(t);
        c.className = cls || '';
        this.append(c);
      }
    },
    get innerHTML() { return ''; },
  };
  Object.defineProperty(el, 'open', {
    get() { return this._open; },
    // A real <details> fires `toggle` only when the property CHANGES, and fires
    // it ASYNCHRONOUSLY. Both matter: hub.js assigns .open and attaches its
    // listener on the next line, so a synchronous shim would never deliver the
    // event and would hide the difference between "re-applied from the set" and
    // "never registered at all".
    set(v) {
      const changed = this._open !== !!v;
      this._open = !!v;
      if (changed) queueMicrotask(() => (this._l.toggle || []).forEach((f) => f()));
    },
  });
  return el;
}

const byId = {};
for (const id of ['headline', 'subhead', 'nodes', 'stamp', 'live-polite', 'live-assertive']) {
  byId[id] = makeEl('div');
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
const politeWrites = trackWrites(byId['live-polite']);
const assertiveWrites = trackWrites(byId['live-assertive']);
const pendingFrames = [];
globalThis.requestAnimationFrame = (fn) => { pendingFrames.push(fn); return pendingFrames.length; };
function flushFrames() {
  while (pendingFrames.length) pendingFrames.shift()();
}
const body = makeEl('body');
globalThis.document = {
  body,
  activeElement: body,
  createElement: makeEl,
  getElementById: (id) => byId[id],
};
// hub.js calls tick() at import time and then every 5 s. Neither is under test
// here, and a live interval would keep the process alive forever.
globalThis.fetch = async () => ({ ok: true, json: async () => ({ nodes: [] }) });
globalThis.setInterval = () => 0;

// The source is imported UNMODIFIED, with one line appended to reach the module
// scope. Rewriting it to add exports would mean testing a file that is not the
// one the hub serves.
const src = fs.readFileSync(SRC, 'utf8');
const probe = '\nglobalThis.__probe = { render, tick, expanded, worry, stateWord, legClass, readsCarrying, legRow, duration };\n';
await import('data:text/javascript;base64,'
  + Buffer.from(src + probe).toString('base64'));
const { render, tick, expanded, worry, stateWord, legClass, readsCarrying, legRow, duration } = globalThis.__probe;

const settle = () => new Promise((r) => setTimeout(r, 0));
const node = (name, extra = {}) => ({
  name, label: name, kind: 'router', staleMs: 0, carrying: 1,
  degraded: false, unreachable: false, legs: [], ...extra,
});
const rows = () => byId.nodes.children.map((li) => li.children[0]);
const openNames = () => [...expanded].sort();

const results = [];
function check(name, got, want) {
  results.push({ name, ok: JSON.stringify(got) === JSON.stringify(want), got, want });
}

// ---------------------------------------------------- expanded state (#56)
render([node('travel-router')]);
await settle();
check('a row starts collapsed', rows()[0].open, false);

rows()[0].open = true;
await settle();
check('a click registers in the set', openNames(), ['travel-router']);

render([node('travel-router')]);
render([node('travel-router')]);
render([node('travel-router')]);
await settle();
check('it survives three polls (live: open=true at 23.3 s)', rows()[0].open, true);

rows()[0].open = false;
await settle();
render([node('travel-router')]);
await settle();
check('a collapse persists too, which is the same bug with the opposite sign',
      rows()[0].open, false);

// `ordered` sorts by worry, so a node changing state MOVES. Keying the set on
// position instead of name would hand one node's open state to whatever took
// its slot.
render([node('alpha'), node('beta')]);
await settle();
rows()[1].open = true;
await settle();
check('opening the second row opens only that one', openNames(), ['beta']);
render([node('alpha', { carrying: 0 }), node('beta')]);
await settle();
check('after a reorder the state stays with its own node',
      rows().map((d) => d.open), [false, true]);

// Departure. Without the prune the set grows forever on a hub that has been up
// for months and seen phones come and go - and a returning name springs open on
// its own.
rows()[0].open = true;
await settle();
check('both rows open before the departure', openNames(), ['alpha', 'beta']);
render([node('beta')]);
await settle();
check('a departed node is pruned from the set', openNames(), ['beta']);

render([]);
await settle();
check('an empty fleet empties the set', openNames(), []);

render([node('beta')]);
await settle();
check('a returning node comes back collapsed', rows()[0].open, false);

// --------------------------------------------------------- ordering (#41)
// worry() IS the design: it decides what an operator sees first. Lower sorts
// higher. Degraded-but-carrying is deliberately NOT urgent - legs on this bond
// read degraded routinely, and counting that as needing attention made the
// headline permanently alarming, which is how a number stops being read.
check('a node that cannot be seen sorts first', worry(node('x', { unreachable: true })), 0);
check('one that stopped reporting is next', worry(node('x', { staleMs: 60_000 })), 1);
check('carrying nothing is next', worry(node('x', { carrying: 0 })), 2);
check('degraded but carrying is NOT urgent', worry(node('x', { degraded: true })), 8);
check('quiet and fine sorts last', worry(node('x')), 9);
check('unreachable beats stale', worry(node('x', { unreachable: true, staleMs: 60_000 })), 0);

// #17: a misconfigured hub and a genuinely dead router used to be one banner.
check('a config error sorts with the rest of "cannot be seen"',
      worry(node('x', { configError: 'status_url is reserved for documentation' })), 0);
check('a config error gets its own word, not the router\'s',
      stateWord(node('x', { configError: 'bad address', unreachable: true })),
      'hub misconfigured');
check('no config error falls through to the router-not-answering word',
      stateWord(node('x', { configError: null, unreachable: true })),
      'not answering');

render([node('quiet'), node('dead', { unreachable: true }), node('degraded', { degraded: true })]);
await settle();
check('the headline counts only what needs attention',
      byId.headline.textContent, '1 needing attention');
render([node('quiet'), node('degraded', { degraded: true })]);
await settle();
check('degraded alone does not raise the headline', byId.headline.textContent, 'All quiet');

// 2026-12-20: "All quiet" sat over a phone leg that had not answered for two
// hours. The page never says that over a silent leg. While another leg carries
// and answers, the line under the headline names the silent one; when none does,
// the headline does.
const fiSilent = { name: 'phone-b', label: 'Phone B', relay_endpoint: '192.0.2.36:51999',
  state: 'degraded', in_bond: true, effective_weight: 0, rtt_ms: null, rx_bytes: 0, no_reply_elapsed_s: 7668 };
const starlink = { name: 'hotspot', label: 'Wi-Fi Repeater', state: 'up', in_bond: true, effective_weight: 160, rtt_ms: 27 };
render([node('travel-router', { degraded: true, legs: [starlink, fiSilent] })]);
await settle();
check('a silent leg beside one that answers takes no headline, and it is not all quiet',
      byId.headline.textContent, 'Carrying');
check('the line below names it, with how long',
      byId.subhead.textContent, '1 node carrying. Not answering: Phone B (2 h 8 min).');
render([node('travel-router', { degraded: true, legs: [{ ...fiSilent, effective_weight: 160 }] })]);
await settle();
check('a silent leg with no other leg to carry is named in the headline, with how long',
      byId.headline.textContent, 'Phone B silent for 2 h 8 min');
check('the subhead says what the router does',
      byId.subhead.textContent, 'No other leg carries. The router keeps sending to Phone B and nothing comes back.');
render([node('travel-router', { legs: [{ ...starlink, in_bond: false }, fiSilent] })]);
await settle();
check('a leg held out of the bond does not carry for it',
      byId.headline.textContent, 'Phone B silent for 2 h 8 min');
render([node('home', { legs: [starlink] }), node('travel-router', { legs: [fiSilent] })]);
await settle();
check('a leg of another node does not carry for it either',
      byId.headline.textContent, 'Phone B silent for 2 h 8 min');
render([node('travel-router', { legs: [starlink, { ...fiSilent, no_reply_elapsed_s: 30 }] })]);
await settle();
check('a leg that missed a few replies does not raise the headline', byId.headline.textContent, 'All quiet');
render([node('travel-router', { legs: [starlink, fiSilent, { ...fiSilent, name: 'p2', label: 'P2', no_reply_elapsed_s: 600 }] })]);
await settle();
check('two silent legs beside one that answers take no headline', byId.headline.textContent, 'Carrying');
check('both are named below, longest first',
      byId.subhead.textContent, '1 node carrying. Not answering: Phone B (2 h 8 min), P2 (10 min).');
render([node('travel-router', { legs: [fiSilent, { ...fiSilent, name: 'p2', label: 'P2', no_reply_elapsed_s: 600 }] })]);
await settle();
check('two silent legs and no other are counted', byId.headline.textContent, '2 legs silent');
render([node('dead', { unreachable: true }), node('travel-router', { legs: [starlink, fiSilent] })]);
await settle();
check('a node that cannot be seen outranks a silent leg', byId.headline.textContent, '1 needing attention');
check('a silent leg is drawn as down, not idle', legClass(fiSilent), 'down');
check('a silent leg says so, with the duration',
      legRow(fiSilent).querySelector('.word').textContent, 'silent for 2 h 8 min');
const silentStats = { listener: 'ready', from_router: 0, refused: 0, errors: 0 };
check('legacy legs have no phone counters', !!legRow(fiSilent).querySelector('.relay-stats'), false);
check('show zero without inventing a receive time',
      legRow({ ...fiSilent, relay_stats: silentStats }).querySelector('.relay-stats')?.textContent,
      'Listener ready · From router 0 · Refused senders 0 · Errors 0');
const received = { ...silentStats, from_router: 3, first_ms: 1000, last_ms: 2000,
  refused: 1, refused_source: 'ipv6-mapped', errors: 1, last_error: 'up' };
check('phone counters remain distinct from router counters',
      legRow({ ...fiSilent, relay_stats: received }).querySelector('.relay-stats')?.textContent,
      'Listener ready · From router 3 · First 1970-01-01T00:00:01.000Z · Last 1970-01-01T00:00:02.000Z · Refused senders 1 (ipv6-mapped) · Errors 1 (up)');
// THE RELAY'S OWN ACCOUNT, from the shared vocabulary in docs/leg-report/. The
// words and the fixtures are read from the same files the router, the hub's
// Python and both apps test against.
const SHARED = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..', 'docs', 'leg-report');
const reportSchema = JSON.parse(fs.readFileSync(path.join(SHARED, 'schema.json'), 'utf8'));
const reportFixtures = JSON.parse(fs.readFileSync(path.join(SHARED, 'fixtures.json'), 'utf8'));
const wordOf = (leg) => legRow(leg).querySelector('.word').textContent;
const reportNote = (leg) => legRow(leg).querySelector('.relay-report')?.textContent;
const unanswered = { ...fiSilent, no_reply_elapsed_s: 30 };
for (const { name, report } of reportFixtures.valid) {
  const leg = { ...unanswered, leg_report: { ...report, age_s: 12 } };
  const word = reportSchema['x-hub-words'][report.state];
  const faulty = !['carrying', 'ready_idle'].includes(report.state);
  check(`fixture ${name}: the leg row says what the relay says`,
        wordOf(leg), faulty ? word : wordOf(unanswered));
  check(`fixture ${name}: the report and its age are shown`,
        reportNote(leg)?.startsWith(`Relay reports: ${word}`) && reportNote(leg)?.endsWith('12 s ago'), true);
}
for (const { name, report } of reportFixtures.invalid) {
  check(`fixture ${name}: an unusable report is not shown`,
        reportNote({ ...unanswered, leg_report: typeof report === 'object' ? { ...report, age_s: 1 } : report }), undefined);
}
const cellularDown = { v: 1, state: 'cellular_not_ready', reason: 'cellular_lost', age_s: 5 };
check('silence is replaced by the relay\'s reason when it has told us',
      wordOf({ ...fiSilent, leg_report: cellularDown }), 'cellular not ready');
check('the reason is shown beside the state',
      reportNote({ ...fiSilent, leg_report: cellularDown }), 'Relay reports: cellular not ready (cellular lost) · 5 s ago');
check('a leg with no report at all still reads silent',
      wordOf(fiSilent), 'silent for 2 h 8 min');
check('a stale report is shown with its age but does not replace the router\'s word',
      [wordOf({ ...fiSilent, leg_report: { ...cellularDown, age_s: 300 } }),
       reportNote({ ...fiSilent, leg_report: { ...cellularDown, age_s: 300 } })],
      ['silent for 2 h 8 min', 'Relay reports: cellular not ready (cellular lost) · 5 min ago']);
check('a measured reply is not overridden by the relay\'s account',
      wordOf({ name: 'p', state: 'up', in_bond: true, effective_weight: 60, rtt_ms: 30,
        relay_endpoint: '192.0.2.8:51999', rx_bytes: 5, leg_report: cellularDown }), 'carrying');
check('a relay claiming to carry does not hide router silence',
      wordOf({ ...fiSilent, leg_report: { v: 1, state: 'carrying', age_s: 2 } }), 'silent for 2 h 8 min');
render([node('travel-router', { degraded: true, legs: [starlink, { ...fiSilent, leg_report: cellularDown }] })]);
await settle();
check('the line below gives the relay\'s reason instead of the time',
      byId.subhead.textContent, '1 node carrying. Not answering: Phone B (cellular not ready).');
render([node('travel-router', { degraded: true, legs: [{ ...fiSilent, leg_report: cellularDown }] })]);
await settle();
check('the headline names the relay\'s reason instead of silence',
      byId.headline.textContent, 'Phone B cellular not ready');
// A HELD PHONE (#603) is not a leg: the row is there because the hub knows the
// phone, and it says what the phone said on its withdraw.
const heldLeg = (published) => ({ name: 'phone', missing: true, state: 'down', in_bond: false,
  effective_weight: 0, lastSeen: null, last_error: null, leg_report: { ...published, age_s: 4 } });
for (const { name, published } of reportFixtures.withdraw.filter((c) => c.published)) {
  const row = legRow(heldLeg(published));
  check(`withdraw fixture ${name}: the row says why the phone is absent`,
        [row.querySelector('.word').textContent, row.querySelector('.relay-report')?.textContent,
         !!row.querySelector('.bad')],
        ['cellular not ready', `Relay reports: cellular not ready (${published.reason.replaceAll('_', ' ')}) · 4 s ago`, false]);
}
// A STOPPED RELAY (#691) says why once and then nothing more, so its report
// still explains the row hours later.
for (const { name, report } of reportFixtures.stopped) {
  const row = legRow(heldLeg({ ...report }));
  const old = legRow({ ...heldLeg({}), leg_report: { ...report, age_s: 3 * 3600 } });
  check(`stopped fixture ${name}: the row says the relay stopped, and why`,
        [row.querySelector('.word').textContent, old.querySelector('.word').textContent,
         old.querySelector('.relay-report')?.textContent],
        ['relay stopped', 'relay stopped',
         `Relay reports: relay stopped (${report.reason.replaceAll('_', ' ')}) · 3 h ago`]);
}
const idlePhone = { ...heldLeg({}), idle_on_wifi_s: 40,
  leg_report: { v: 1, state: 'stopped', reason: 'stopped_by_owner', age_s: 7200 } };
check('a phone on the LAN with no relay is named so, with its own reason below',
      [legRow(idlePhone).querySelector('.word').textContent,
       legRow(idlePhone).querySelector('.relay-idle')?.textContent,
       legRow(idlePhone).querySelector('.relay-report')?.textContent],
      ['on Wi-Fi, relay not running', 'The router sees this phone with its relay port closed · 40 s',
       'Relay reports: relay stopped (stopped by owner) · 2 h ago']);
check('an older app that says nothing is covered by the router alone',
      legRow({ ...idlePhone, leg_report: undefined }).querySelector('.word').textContent,
      'on Wi-Fi, relay not running');
check('an idle phone that sent only a short reason still says why',
      legRow({ ...idlePhone, leg_report: undefined, last_error: 'user_stop' }).querySelector('.bad')?.textContent,
      'Relaying was stopped on the phone.');
check('an idle phone with no reason gets no guessed one',
      legRow({ ...idlePhone, leg_report: undefined, last_error: null }).querySelector('.bad'), null);
const absent = legRow({ ...heldLeg({}), leg_report: undefined });
check('an absent phone with no report still reads DOWN',
      [absent.querySelector('.word').textContent, absent.querySelector('.bad').textContent],
      ['DOWN', 'awaiting first report']);
const lapsed = legRow({ ...heldLeg({ v: 1, state: 'cellular_not_ready' }),
  leg_report: { v: 1, state: 'cellular_not_ready', age_s: 300 }, last_error: 'absent from report' });
check('a stale report on an absent phone is shown and does not replace DOWN',
      [lapsed.querySelector('.word').textContent, lapsed.querySelector('.relay-report')?.textContent],
      ['DOWN', 'Relay reports: cellular not ready · 5 min ago']);
check('a held phone is drawn as down', legClass(heldLeg({ v: 1, state: 'cellular_not_ready' })), 'down');
check('a leg held out for latency reads as standby, not a failure',
      legRow({ name: 'p', state: 'up', in_bond: false, effective_weight: 24, shed_for_latency: true, rtt_ms: 337,
        relay_endpoint: '192.0.2.8:51999', rx_bytes: 5 }).querySelector('.word').textContent,
      'standby, slower than the others');
check('a leg on a later tier reads as failover standby',
      legRow({ name: 'p', state: 'up', in_bond: false, effective_weight: 0, tier: 2, rtt_ms: 300,
        relay_endpoint: '192.0.2.8:51999', rx_bytes: 5 }).querySelector('.word').textContent,
      'standby, used if the others fail');
check('a stopped agent on a reachable router is not "not answering"',
      stateWord(node('x', { unreachable: true, reachable: true })), 'agent stopped');
// #707 part 2: home witness separates a blind hub from a dead bond on the page.
check('blind hub with home receiving says "cannot see the router" and not down',
      stateWord(node('x', {
        state: 'down', unreachable: true, reachable: false,
        bond: 'cannot_see_router', reason: 'cannot see the router',
      })), 'cannot see the router');
check('unanswered router with home silent says "the bond is down"',
      stateWord(node('x', {
        state: 'down', unreachable: true, reachable: false,
        bond: 'down', reason: 'the bond is down',
      })), 'the bond is down');
check('unanswered router with stale or missing witness says neither',
      stateWord(node('x', {
        state: 'down', unreachable: true, reachable: false,
        bond: 'unknown', reason: 'not answering',
      })), 'DOWN · not answering');
check('parked router stays "agent stopped" even with bond=parked',
      stateWord(node('x', {
        state: 'down', unreachable: true, reachable: true,
        bond: 'parked', reason: 'agent stopped',
      })), 'DOWN · agent stopped');
check('durations read as a person would say them', [duration(75), duration(840), duration(7668), duration(7200)],
      ['75 s', '14 min', '2 h 8 min', '2 h']);

// A leg with weight but ejected from the bond is NOT carrying. Weight alone is
// not membership: a tier-gated leg keeps whatever weight it last had.
check('a weighted leg in the bond carries',
      legClass({ effective_weight: 5, state: 'up', in_bond: true }), 'carrying');
check('a weighted leg OUT of the bond does not',
      legClass({ effective_weight: 5, state: 'up', in_bond: false }), '');
check('a shed leg that is down still reads down',
      legClass({ effective_weight: 0, state: 'down', in_bond: false }), 'down');

// ----------------------------------------------------- keyboard focus stability
const summaryFor = (name) => {
  const li = byId.nodes.children.find((el) => el.dataset.node === name);
  return li ? li.querySelector('summary') : null;
};

render([
  node('alpha', { staleMs: 0, legs: [{ name: 'eth0', effective_weight: 5, state: 'up', in_bond: true }] }),
  node('beta', { staleMs: 5_000, legs: [{ name: 'wlan0', effective_weight: 3, state: 'up', in_bond: true }] }),
]);
await settle();
const betaLiBefore = byId.nodes.children[1];
const betaSummaryBefore = summaryFor('beta');
betaSummaryBefore.focus();

// Steady-state poll: same order, updated telemetry and legs.
render([
  node('alpha', { staleMs: 1_000, legs: [{ name: 'eth0', effective_weight: 5, state: 'up', in_bond: true }] }),
  node('beta', { staleMs: 12_000, legs: [{ name: 'wlan0', effective_weight: 3, state: 'degraded', in_bond: true }] }),
]);
await settle();
check('steady-state poll reuses the same <li> element', byId.nodes.children[1] === betaLiBefore, true);
check('steady-state poll reuses the same <summary> element', summaryFor('beta') === betaSummaryBefore, true);
check('steady-state poll keeps focus on the active <summary>', document.activeElement === betaSummaryBefore, true);
check('steady-state poll patches age text in place', betaSummaryBefore.querySelector('.age').textContent, '12s ago');
check('steady-state poll patches leg tick class in place',
      betaSummaryBefore.querySelector('.legs').children[0].className, 'tick degraded');
check('steady-state poll attaches only one toggle listener', rows()[1]._l.toggle.length, 1);

// Reorder via worry(): focused node moves from index 1 to index 0.
render([
  node('alpha', { staleMs: 1_000 }),
  node('beta', { unreachable: true }),
]);
await settle();
check('worry() reorder moves beta to the top',
      byId.nodes.children.map((li) => li.dataset.node), ['beta', 'alpha']);
check('worry() reorder preserves focus on the moved node <summary>',
      document.activeElement === betaSummaryBefore, true);
check('focus restoration passes preventScroll: true',
      betaSummaryBefore._focusOpts, { preventScroll: true });

// Reorder where another node moves ahead of the focused node.
const alphaSummary = summaryFor('alpha');
alphaSummary.focus();
render([
  node('alpha', { staleMs: 0 }),
  node('beta', { staleMs: 0 }),
]);
await settle();
check('focus stays on alpha when beta returns to quiet order',
      document.activeElement === alphaSummary, true);

// Departed focused node: middle row leaves -> focus moves to adjacent row at clamped index.
render([node('alpha'), node('beta'), node('gamma')]);
await settle();
summaryFor('beta').focus();
render([node('alpha'), node('gamma')]);
await settle();
check('when middle focused node departs, focus moves to adjacent row at same index',
      document.activeElement === summaryFor('gamma'), true);

// Departed focused node: last row leaves -> focus clamps to previous row.
summaryFor('gamma').focus();
render([node('alpha')]);
await settle();
check('when last focused node departs, focus clamps to remaining adjacent row',
      document.activeElement === summaryFor('alpha'), true);

// Fleet empties while a row is focused -> focus falls back to #nodes with tabIndex = -1.
summaryFor('alpha').focus();
render([]);
await settle();
check('when fleet empties, #nodes gets tabIndex = -1', byId.nodes.tabIndex, -1);
check('when fleet empties, focus falls back to #nodes', document.activeElement === byId.nodes, true);

// Focus outside #nodes is never stolen during polls or reorders.
document.activeElement = document.body;
render([node('alpha'), node('beta')]);
render([node('alpha'), node('beta', { unreachable: true })]);
await settle();
check('polls do not steal focus when activeElement is outside #nodes',
      document.activeElement === document.body, true);

// -------------------------------------------------- live region announcements
async function checkHubLiveTransitions() {
  render([node('alpha'), node('beta')]);
  flushFrames();
  politeWrites.length = 0;
  assertiveWrites.length = 0;

  // Unchanged polls and routine degraded fluctuations stay silent while needing === 0.
  render([node('alpha'), node('beta')]);
  render([node('alpha', { degraded: true }), node('beta')]);
  render([node('alpha', { degraded: true }), node('beta', { degraded: true })]);
  flushFrames();
  check('unchanged quiet polls and degraded fluctuations emit no polite writes',
        politeWrites.slice(), []);
  check('unchanged quiet polls and degraded fluctuations emit no assertive writes',
        assertiveWrites.slice(), []);

  // Fleet transition from All quiet to 1 needing attention announces once politely.
  document.activeElement = document.body;
  render([node('alpha', { unreachable: true }), node('beta')]);
  render([node('alpha', { unreachable: true }), node('beta')]);
  flushFrames();
  check('transition to 1 needing attention writes one polite announcement',
        politeWrites.slice(), ['1 needing attention']);
  check('polite announcement does not move focus', document.activeElement === document.body, true);

  // Escalation to 2 needing attention announces once politely.
  politeWrites.length = 0;
  render([node('alpha', { unreachable: true }), node('beta', { staleMs: 60_000 })]);
  render([node('alpha', { unreachable: true }), node('beta', { staleMs: 60_000 })]);
  flushFrames();
  check('transition to 2 needing attention writes one polite announcement',
        politeWrites.slice(), ['2 needing attention']);

  // Recovery to All quiet announces once politely.
  politeWrites.length = 0;
  render([node('alpha'), node('beta')]);
  flushFrames();
  check('recovery to All quiet writes one polite announcement',
        politeWrites.slice(), ['All quiet']);
}

async function checkHubOutageAndRecovery() {
  politeWrites.length = 0;
  assertiveWrites.length = 0;

  // Repeated /api/nodes failures emit one assertive Hub not answering alert.
  globalThis.fetch = async () => { throw new Error('network down'); };
  await tick();
  await tick();
  flushFrames();
  check('hub outage writes one assertive alert across repeated failures',
        assertiveWrites.slice(), ['Hub not answering']);
  check('hub outage clears polite live region', politeWrites.slice(), ['']);

  // Recovery back to the same prior phrase clears first, then writes on next animation frame.
  politeWrites.length = 0;
  assertiveWrites.length = 0;
  globalThis.fetch = async () => ({
    ok: true,
    json: async () => ({ nodes: [node('alpha'), node('beta')] }),
  });
  await tick();
  check('hub recovery clears polite region before animation frame when repeating phrase',
        byId['live-polite'].textContent, '');
  flushFrames();
  check('hub recovery writes polite phrase after animation frame',
        byId['live-polite'].textContent, 'All quiet');
  check('hub recovery clears assertive region', assertiveWrites.slice(), ['']);
}

// The hub answered, but its list could not be read: a body cut short, or one
// whose nodes are not a list. The page must not leave "All quiet" standing.
async function checkUnreadableNodeList() {
  let seen = 0;
  for (const [name, answer] of [
    ['a body cut short', async () => { throw new Error('cut short'); }],
    ['nodes that are not a list', async () => ({ nodes: {} })],
  ]) {
    globalThis.fetch = async () => ({
      ok: true,
      json: async () => ({ nodes: [node('alpha')] }),
    });
    await tick();
    check(`${name}: a readable list renders first`, byId.headline.textContent, 'All quiet');

    politeWrites.length = 0;
    assertiveWrites.length = 0;
    globalThis.fetch = async () => ({ ok: true, json: answer });
    const settled = await tick().then(() => true, () => false);
    flushFrames();
    check(`${name} is handled inside the poll`, settled, true);
    check(`${name} does not leave All quiet standing`,
          byId.headline.textContent, "Cannot read the hub's list");
    check(`${name} says nothing below can be trusted`,
          byId.subhead.textContent,
          'The hub answered with something this page could not read, so nothing below can be trusted.');
    // createAnnouncer writes a message it has already used as '' first and
    // the message one frame later, so a screen reader says it again.
    const alert = "Cannot read the hub's list";
    check(`${name} alerts assertively`, assertiveWrites.slice(), seen++ ? ['', alert] : [alert]);
  }
}

function checkLegTickAccessibility() {
  render([
    node('router-a', {
      legs: [
        { name: 'eth0', label: 'Starlink', effective_weight: 5, state: 'up', in_bond: true },
        { name: 'wlan0', label: 'Hotel Wi-Fi', effective_weight: 2, state: 'degraded', in_bond: true },
        { name: 'wwan0', label: 'LTE', effective_weight: 0, state: 'down', in_bond: false },
        { name: 'usb0', label: 'Backup', effective_weight: 3, state: 'up', in_bond: false },
      ],
    }),
    node('router-empty', { legs: [] }),
  ]);

  const legsA = summaryFor('router-a').querySelector('.legs');
  check('legs container exposes role="group"', legsA.getAttribute('role'), 'group');
  check('legs container summarizes all leg states in aria-label',
        legsA.getAttribute('aria-label'),
        '4 legs: 1 carrying, 1 degraded, 1 down, 1 inactive');

  const ticks = legsA.children;
  check('tick classes match all four states',
        ticks.map((t) => t.className),
        ['tick carrying', 'tick degraded', 'tick down', 'tick']);
  check('ticks do not rely on title attribute',
        ticks.map((t) => t.title),
        ['', '', '', '']);
  check('each tick exposes a visually hidden leg summary',
        ticks.map((t) => t.querySelector('.sr-only')?.textContent),
        ['Starlink: carrying', 'Hotel Wi-Fi: degraded', 'LTE: down', 'Backup: inactive']);

  const legsEmpty = summaryFor('router-empty').querySelector('.legs');
  check('empty legs container uses "No legs" aria-label',
        legsEmpty.getAttribute('aria-label'), 'No legs');
}

const missing = { name: 'backup', missing: true, state: 'down', lastSeen: null, last_error: 'no signal' };
const sibling = { name: 'main', state: 'up', effective_weight: 1, in_bond: true };
render([node('partial', { legs: [sibling, missing], carrying: 1 })]);
check('working sibling still carries', summaryFor('partial').querySelector('.word').textContent, 'carrying · 1 DOWN');
check('missing leg needs attention', document.getElementById('headline').textContent, '1 needing attention');
check('missing leg is DOWN', legRow(missing).querySelector('.word').textContent, 'DOWN');
check('never reported is explicit', legRow(missing).querySelector('.age').textContent, 'never seen');
check('missing leg keeps the reported reason', legRow(missing).querySelector('.note').textContent, 'no signal');
// A router with one uplink plugged in stood under a red "4 DOWN" for four
// slots that had never been plugged in. What was never there is
// not a fault: it is one closed line. What was there and left stays DOWN.
const never = (name, label) => ({ name, label, missing: true, never_seen: true, state: 'down', in_bond: false,
  effective_weight: 0, lastSeen: null, last_error: 'awaiting first report' });
const spares = [never('wan', 'Ethernet'), never('phone-1', 'Android phone')];
const detailOf = (name) => byId.nodes.children.find((li) => li.dataset.node === name).querySelector('.detail');
render([node('one-uplink', { legs: [sibling, ...spares], carrying: 1 })]);
check('a path never seen does not raise the headline', byId.headline.textContent, 'All quiet');
check('a path never seen is not counted DOWN', summaryFor('one-uplink').querySelector('.word').textContent, 'carrying');
check('a path never seen has no segment in the bar', summaryFor('one-uplink').querySelector('.legs').children.length, 1);
check('only the real leg and one closed line are listed', detailOf('one-uplink').children.length, 2);
const spareLine = () => detailOf('one-uplink').querySelector('.absent');
check('the closed line counts what is not connected',
      [spareLine().open, spareLine().querySelector('summary').textContent, spareLine().querySelector('.note').textContent],
      [false, 'Not connected (2)', 'Ethernet, Android phone']);
check('nothing on that line is drawn as bad', spareLine().querySelector('.bad'), null);
spareLine().open = true;
await settle();
spareLine().querySelector('summary').focus();
render([node('one-uplink', { legs: [sibling, ...spares], carrying: 1 })]);
await settle();
check('the line stays open and keeps the focus over a poll',
      [spareLine().open, document.activeElement === spareLine().querySelector('summary')], [true, true]);
render([node('one-uplink', { legs: [sibling, missing, ...spares], carrying: 1 })]);
check('a leg that left is still DOWN beside them', summaryFor('one-uplink').querySelector('.word').textContent, 'carrying · 1 DOWN');
check('and it alone is named', byId.subhead.textContent, 'DOWN · backup');
// The router moved to another upstream network. The old one is not a fault: no red,
// no count, and its row says so in plain words. The hub drops it after a day.
const leftNetwork = { name: 'radio', label: 'Hotel Wi-Fi', missing: true, left_network: true, state: 'absent',
  in_bond: false, effective_weight: 0, lastSeen: new Date().toISOString(), last_error: null };
render([node('moved', { legs: [sibling, leftNetwork], carrying: 1 })]);
check('a left network does not raise the headline', byId.headline.textContent, 'All quiet');
check('a left network is not counted DOWN', summaryFor('moved').querySelector('.word').textContent, 'carrying');
check('a left network has no segment in the bar', summaryFor('moved').querySelector('.legs').children.length, 1);
check('a left network keeps its row, without red and without a note',
      [legRow(leftNetwork).querySelector('.word').textContent, legRow(leftNetwork).querySelector('.word').className,
       legRow(leftNetwork).querySelector('.note'), legRow(leftNetwork).querySelector('.age').textContent],
      ['network left', 'word', null, 'last seen just now']);
render([node('moved', { legs: [sibling, leftNetwork, missing], carrying: 1 })]);
check('a real fault beside a left network is counted and named alone',
      [summaryFor('moved').querySelector('.word').textContent, byId.subhead.textContent],
      ['carrying · 1 DOWN', 'DOWN · backup']);
check('a leg that left is drawn as a fault', legRow(missing).querySelector('.word').className, 'word fault');
check('a silent leg is a fault, and its note says what the router does',
      [legRow(fiSilent).querySelector('.word').className, legRow(fiSilent).querySelector('.note').textContent],
      ['word fault', 'The router keeps trying.']);
render([node('one-uplink', { legs: [sibling], carrying: 1 })]);
check('no line when nothing is missing', spareLine(), null);
render([node('one-uplink', { legs: spares, carrying: 0 })]);
check('a router with nothing but empty slots still needs attention', byId.headline.textContent, '1 needing attention');
check('and its bar says so', summaryFor('one-uplink').querySelector('.legs').getAttribute('aria-label'), 'No legs');
render([node('named', { label: 'Travel router', legs: [sibling] }), node('other', { label: 'Van', legs: [sibling] })]);
check('the kind is not said twice',
      [summaryFor('named').querySelector('.kind').textContent, summaryFor('other').querySelector('.kind').textContent], ['', 'router']);
const counters = legRow({ ...fiSilent, relay_stats: received });
check('raw counters stand behind a closed "Details"',
      [counters.querySelector('.raw').open, counters.querySelector('.raw').querySelector('summary').textContent,
       !!counters.querySelector('.raw').querySelector('.relay-stats')], [false, 'Details', true]);
document.body.focus();
render([]);
await settle();

const optedOut = {
  name: 'phone', missing: true, state: 'down', last_error: 'off_by_choice',
  relay_state: 'off_by_choice',
};
render([node('choice', { legs: [sibling, optedOut], carrying: 1 })]);
check('off by choice does not need attention',
  document.getElementById('headline').textContent, 'All quiet');
check('off by choice is not counted down',
  summaryFor('choice').querySelector('.word').textContent, 'carrying');
const classified = {
  name: 'phone', missing: false, state: 'absent', by_choice: true,
  relay_state: 'off_by_choice', last_error: 'off_by_choice',
  in_bond: false, effective_weight: 0,
};
check('classified off by choice names the choice',
  legRow(classified).querySelector('.word').textContent,
  'Relaying was turned off on the phone.');
check('classified off by choice is not a bad note',
  legRow(classified).querySelector('.note.bad'), null);
const away = { ...classified, relay_state: 'roaming', last_error: 'roaming' };
check('a phone that roams says so',
  legRow(away).querySelector('.word').textContent,
  'The phone is roaming, so its mobile data is not used.');
render([node('away', { legs: [sibling, away], carrying: 1 })]);
check('a phone that roams needs no attention',
  document.getElementById('headline').textContent, 'All quiet');
check('a phone that roams is not counted down',
  summaryFor('away').querySelector('.word').textContent, 'carrying');
for (const [reason, words] of [
  ['off_by_choice', 'Relaying was turned off on the phone.'],
  ['user_stop', 'Relaying was stopped on the phone.'],
  ['self_check', 'The app on the phone stopped a relay that had hung.'],
  ['service_stopped', 'The app on the phone stopped relaying.'],
  ['network_lost', 'The phone lost its mobile data connection.'],
  ['data_cap', 'The phone has used up its relay data limit.'],
  ['roaming', 'The phone is roaming, so its mobile data is not used.'],
  ['cellular_unbound', 'The phone has no mobile data connection to relay over.'],
  ['budget_exhausted', 'The phone has used up its relay data limit.'],
  ['constructor', 'constructor'],
]) {
  const gone = legRow({ ...missing, last_error: reason });
  if (reason === 'off_by_choice') {
    check('a gone leg off by choice is not DOWN', gone.querySelector('.word').textContent, words);
    check('a gone leg off by choice is not a bad note', gone.querySelector('.note.bad'), null);
  } else {
    check(`a gone leg says why: ${reason}`, gone.querySelector('.note').textContent, words);
  }
  check(`a leg still listed says why: ${reason}`,
        legRow({ ...sibling, in_bond: false, withdraw_reason: reason, last_error: 'leg silent' })
          .querySelector('.note').textContent, words);
}
check('blank reason on a missing leg', legRow({ ...missing, last_error: '' }).querySelector('.note').textContent,
      'awaiting first report');
check('unknown reason before first report', legRow({ ...missing, last_error: null }).querySelector('.note').textContent,
      'awaiting first report');
check('a leg the router stopped listing says so in plain words',
      legRow({ ...missing, lastSeen: '2026-01-01T00:00:00Z', last_error: undefined }).querySelector('.note').textContent,
      'The router no longer lists it.');
check('the hub\'s own word for that is put in plain words too',
      legRow({ ...missing, lastSeen: '2026-01-01T00:00:00Z', last_error: 'absent from report' }).querySelector('.note').textContent,
      'The router no longer lists it.');
check('lost node is DOWN', stateWord({state: 'down', unreachable: true}), 'DOWN · not answering');
render([node('cold', { state: 'down', reason: 'not answering', unreachable: true,
  lastSeen: null, staleMs: null, carrying: 0, legs: [missing] })]);
check('leg reason stays visible under the router reason',
      byId.nodes.children[0].querySelector('.detail').querySelector('.note').textContent, 'no signal');
check('cold router has no observation', summaryFor('cold').querySelector('.age').textContent, 'never seen');
check('cold router reason', summaryFor('cold').querySelector('.word').textContent, 'DOWN · not answering');
render([node('first', { kind: 'client', state: 'reporting', reason: null,
  staleMs: 0, carrying: 0, legs: [] })]);
check('first client report has an age', summaryFor('first').querySelector('.age').textContent, 'just now');
check('first report can have no paths', summaryFor('first').querySelector('.word').textContent, 'carrying nothing');
// The table every reader of Carrying runs, in every language (#369).
const VECTORS = JSON.parse(fs.readFileSync(path.join(
  HERE, '..', '..', 'travel', 'bond-agent', 'tests', 'fixtures', 'leg_verdict_vectors.json'), 'utf8'));
for (const v of VECTORS) {
  check(`leg verdict: ${v.why}`, readsCarrying(v.leg), v.carrying);
  check(`leg tick: ${v.why}`, legClass({ state: 'up', ...v.leg }), v.carrying ? 'carrying' : '');
}
await checkHubLiveTransitions();
await checkHubOutageAndRecovery();
await checkUnreadableNodeList();
checkLegTickAccessibility();

for (const r of results) {
  console.log(`${r.ok ? 'pass' : 'FAIL'}  ${r.name}`
    + (r.ok ? '' : `\n        got ${JSON.stringify(r.got)}  want ${JSON.stringify(r.want)}`));
}
const failed = results.filter((r) => !r.ok).length;
console.log(`\n${results.length - failed}/${results.length} passed`);
process.exit(failed ? 1 : 0);
