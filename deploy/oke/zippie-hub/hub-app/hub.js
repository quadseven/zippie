// The hub's only job is ORDERING. Everything else is the zippie system applied.
//
// A fleet dashboard is where "absence of bad news is good news" is easiest to
// get wrong: one stale card among twenty green ones is invisible. So a node
// that has not reported sorts to the TOP with the failures, never into the
// quiet tail.

const STALE_AFTER_MS = 30_000;

// A LEG THAT HAS STOPPED ANSWERING IS NEWS, even when the node still carries.
//
// On 2026-12-20 the page read "All quiet" for two hours while a phone leg had
// not answered a single probe, because the headline counted only nodes and a
// router with one dead leg still carries on the others. The reader looking at
// the page was the operator, travelling on that router, and the one thing he
// wanted to know was the thing the headline left out.
//
// Two minutes, not the first missed probe: a wireless leg drops a reply or two
// routinely, and naming that in the headline is the crying-wolf failure the
// degraded rule below exists to avoid. The router publishes how long a leg has
// gone without a reply (`no_reply_elapsed_s`); the page reads that number and
// never parses the router's error sentence.
const SILENT_AFTER_S = 120;

// WHAT A RELAY SAYS ABOUT ITS OWN LEG. The phone knows why it is not carrying;
// the router can only count missed replies. The words are defined once in
// docs/leg-report/schema.json (x-hub-words) and hub_js.mjs tests this table
// against that file, so the hub cannot drift from the apps.
const REPORT_WORDS = {
  carrying: 'carrying',
  ready_idle: 'ready, nothing to carry',
  cellular_not_ready: 'cellular not ready',
  dropped_upstream: 'dropped upstream',
  listener_not_ready: 'listener not ready',
  paused: 'paused',
  stopped: 'relay stopped',
};
// Four missed 15 s renewals: older than this, the report is shown with its age
// and never allowed to replace what the router measured.
const REPORT_FRESH_S = 60;
// A relay that stopped says so once and then nothing more. The router keeps
// that for a day, and it stays true until the phone announces again.
const STOPPED_REPORT_S = 24 * 3600;

/** The leg's relay report if its state is a word we know, else null. The hub
 *  server already validates it; this only refuses to print what it cannot name. */
const STOP_REASONS = ['stopped_by_owner', 'other_vpn_active', 'wifi_changed',
  'configuration_changed', 'relay_failed', 'stopped_by_system'];
const REPORT_REASONS = ['cellular_unusable', 'cellular_lost', 'dropped_upstream',
  'listener_failed', 'budget_spent', 'roaming', 'other', ...STOP_REASONS];

function legReport(leg) {
  const r = leg && leg.leg_report;
  if (!r || typeof r !== 'object' || Array.isArray(r) || r.v !== 1) return null;
  if (Object.keys(r).some((k) => !['v', 'state', 'reason', 'age_s'].includes(k))) return null;
  if (typeof r.state !== 'string' || !Object.hasOwn(REPORT_WORDS, r.state)) return null;
  if ('reason' in r && (!REPORT_REASONS.includes(r.reason)
      || r.state === 'carrying' || r.state === 'ready_idle'
      || (r.reason !== 'other'
          && STOP_REASONS.includes(r.reason) !== (r.state === 'stopped')))) return null;
  if (typeof r.age_s !== 'number' || !Number.isFinite(r.age_s) || r.age_s < 0) return null;
  return r;
}

/** The relay's own fault word, only when it is fresh, names a fault, and the
 *  router measured no reply. Otherwise null and the router's word stands. */
function reportedFault(leg) {
  const r = legReport(leg);
  const limit = r && r.state === 'stopped' ? STOPPED_REPORT_S : REPORT_FRESH_S;
  if (!r || r.age_s > limit || leg.rtt_ms != null) return null;
  return r.state === 'carrying' || r.state === 'ready_idle' ? null : REPORT_WORDS[r.state];
}

// WHICH NODES THE READER HAS OPENED, kept OUTSIDE the DOM on purpose.
//
// render() reconciles rows in place keyed on node.name so existing <details>
// and <summary> elements stay mounted across polls (preserving keyboard focus).
// Keeping the open set outside the DOM still handles departed/returning nodes
// and ensures a node changing worry rank keeps its own open state rather than
// handing it to whichever node takes its slot.
const expanded = new Set();
// The same for the closed lines inside a node: "Not connected" and "Details".
const openParts = new Set();

function scheduleFrame(fn) {
  if (typeof requestAnimationFrame === 'function') requestAnimationFrame(fn);
  else setTimeout(fn, 0);
}

function createAnnouncer() {
  let lastKey = null;
  let lastLevel = null;
  const lastText = { polite: '', assertive: '' };
  let pendingId = 0;

  return (key, message, level) => {
    if (key === lastKey && level === lastLevel) return false;
    lastKey = key;
    lastLevel = level;
    const target = document.getElementById(level === 'assertive' ? 'live-assertive' : 'live-polite');
    if (!target) return false;
    const other = document.getElementById(level === 'assertive' ? 'live-polite' : 'live-assertive');
    if (other && other.textContent) other.textContent = '';
    const token = ++pendingId;
    const repeat = lastText[level] === message;
    lastText[level] = message;
    if (repeat) {
      target.textContent = '';
      scheduleFrame(() => {
        if (token === pendingId) target.textContent = message;
      });
    } else {
      target.textContent = message;
    }
    return true;
  };
}

const announceStatus = createAnnouncer();

/** A phone that reported relaying was switched off. Not a failed path (#522). */
function absentByChoice(leg) {
  return !!(leg && (
    leg.by_choice === true
    || leg.last_error === 'off_by_choice'
    || leg.relay_state === 'off_by_choice'
  ));
}

/** An empty slot: never there since the hub started, and nothing said about it.
 *  The hub decides it; the page only keeps it out of the counts. */
const neverSeen = (leg) => !!(leg && leg.missing && leg.never_seen === true);

/** A network the repeater left for another one. The hub decides it, and drops it
 *  after a day. It keeps a quiet row and is not a fault. */
const leftNetwork = (leg) => !!(leg && leg.missing && leg.left_network === true);

/** A path that was there and left, or gave a reason. That one is a fault. */
const leftUs = (leg) => leg.missing && !neverSeen(leg) && !leftNetwork(leg) && !absentByChoice(leg);

const realLegs = (node) => (node.legs || []).filter((leg) => !neverSeen(leg));

/** Worry, high first. The whole design is this function.
 *
 * DEGRADED-BUT-CARRYING IS NOT WORRY. Legs on this bond read degraded
 * routinely - it is the anti-flap gate and a wireless uplink doing its job -
 * so counting it as needing attention made the headline permanently alarming.
 * That is the crying-wolf failure the design system forbids by name: a person
 * who sees "3 needing attention" every time they look stops reading the
 * number. It still sorts ABOVE the fully quiet, because it is the first thing
 * to look at when something does go wrong.
 */
function worry(node) {
  // configError sorts with unreachable, not above it: both mean "this row has
  // nothing carrying", and the reader needs to see the row before the reason.
  if (node.configError) return 0;               // the hub never asked - its own bug
  if (node.unreachable) return 0;               // cannot be seen at all
  if (node.staleMs > STALE_AFTER_MS) return 1;  // reporting stopped
  if ((node.legs || []).some(leftUs)) return 2;
  if (node.carrying === 0) return 2;            // present and carrying nothing
  if (node.degraded) return 8;                  // holding on - notable, not urgent
  return 9;                                     // fine, and quiet about it
}

/** What the headline counts. Deliberately narrower than the sort order. */
const NEEDS_ATTENTION = 3;

function node_bad(n) { return worry(n) < NEEDS_ATTENTION; }

/** Seconds a leg has gone without a reply, or null while it is answering. */
function legSilentS(leg) {
  const s = leg && leg.no_reply_elapsed_s;
  return typeof s === 'number' && Number.isFinite(s) && s >= SILENT_AFTER_S ? s : null;
}

/** "2 h 8 min", "14 min", "95 s": a person's duration, not a probe count. */
function duration(s) {
  if (s < 90) return `${Math.round(s)} s`;
  const m = Math.round(s / 60);
  if (m < 90) return `${m} min`;
  const h = Math.floor(m / 60);
  const rest = m % 60;
  return rest ? `${h} h ${rest} min` : `${h} h`;
}

/** Every silent leg in the fleet, longest silence first. */
function silentLegs(nodes) {
  const out = [];
  for (const node of nodes) {
    for (const leg of node.legs || []) {
      if (absentByChoice(leg)) continue;
      const s = legSilentS(leg);
      if (s != null) out.push({ node, leg, s });
    }
  }
  return out.sort((a, b) => b.s - a.s);
}

/** Does another leg of this node carry AND answer? Then nobody has to act on the
 *  silent one now, and it takes no headline. legClass never calls a silent leg
 *  carrying, so a leg cannot stand in for itself. */
const stillCarries = (node) => (node.legs || []).some(
  (leg) => ['carrying', 'degraded'].includes(legClass(leg)));

function lastSeen(value) {
  return value ? 'last seen ' + age(Date.now() - Date.parse(value)) : 'never seen';
}

function stateWord(node) {
  // #707: the home end's traffic separates a blind hub from a dead bond.
  // Checked before node.state === 'down' so a blind hub does not print DOWN.
  if (node.unreachable && !node.configError && !node.reachable) {
    if (node.bond === 'cannot_see_router') return 'cannot see the router';
    if (node.bond === 'down') return 'the bond is down';
  }
  if (node.state === 'down') return 'DOWN · ' + (node.reason || 'not answering');
  const missing = (node.legs || []).filter(leftUs).length;
  if (missing) return (node.carrying ? 'carrying' : 'carrying nothing') + ' · ' + missing + ' DOWN';
  // #17: a bad hub config and a genuinely dead router used to read as the
  // identical "not answering" banner. This is a claim about THE HUB, not the
  // router, so it gets its own word rather than borrowing the router's.
  if (node.configError) return 'hub misconfigured';
  // SOMETHING ANSWERED, the agent did not. The router is on the network and
  // its agent is stopped: parked at home, or put in safe mode on purpose.
  // "Not answering" said the router was gone when it was sitting right there.
  if (node.unreachable && node.reachable) return 'agent stopped';
  if (node.unreachable) return 'not answering';
  if (node.staleMs > STALE_AFTER_MS) return 'stopped reporting';
  if (node.carrying === 0) return 'carrying nothing';
  if (node.degraded) return 'carrying, degraded';
  return 'carrying';
}

/** The agent's verdict on a leg, read the way every other reader does. The
 *  fallback serves an agent too old to publish it, and there a missing in_bond
 *  reads false. Pinned by leg_verdict_vectors.json. */
function readsCarrying(leg) {
  if (typeof leg.contributing === 'boolean') return leg.contributing;
  const weight = leg.effective_weight;
  return typeof weight === 'number' && weight > 0 && leg.in_bond === true;
}

/** A leg's tick class. Weight alone is NOT membership - a tier-gated leg keeps
 *  whatever weight it last had and carries nothing. */
function legClass(leg) {
  // Switched off on purpose is not a down tick.
  if (absentByChoice(leg)) return '';
  // A silent leg is drawn as down: dashed reads as "idle by choice", and a leg
  // that has not answered for minutes did not choose anything.
  if (legSilentS(leg) != null) return 'down';
  const carrying = readsCarrying(leg);
  if (carrying) return leg.state === 'degraded' ? 'degraded' : 'carrying';
  if (leg.state === 'down') return 'down';
  return '';
}

function age(ms) {
  if (ms == null) return 'never';
  const s = Math.round(ms / 1000);
  if (s < 2) return 'just now';
  if (s < 90) return `${s}s ago`;
  return `${Math.round(s / 60)}m ago`;
}

function render(nodes) {
  const ordered = [...nodes].sort((a, b) => worry(a) - worry(b) || a.name.localeCompare(b.name));
  const needing = ordered.filter((n) => worry(n) < NEEDS_ATTENTION).length;

  const allSilent = silentLegs(ordered);
  const silent = allSilent.filter((x) => !stillCarries(x.node));
  const legName = (x) => x.leg.label || x.leg.name;
  const named = (list) => list.map(
    (x) => `${legName(x)} (${reportedFault(x.leg) || duration(x.s)})`).join(', ');

  // A node that cannot be seen outranks a leg that cannot be heard. Below
  // that, a silent leg is named in the headline, by name and for how long, when
  // no other leg of its node carries. When one does, the line below names it.
  // "All quiet" over a leg that has not answered for two hours is the page
  // telling the reader the one thing that is not true, so it never says that.
  let headlineText;
  let stateKey;
  if (needing > 0) {
    headlineText = `${needing} needing attention`;
    stateKey = `needing:${needing}`;
  } else if (silent.length === 1) {
    // The relay's own reason replaces "silent" when it has told us (freshly).
    const why = reportedFault(silent[0].leg);
    headlineText = why ? `${legName(silent[0])} ${why}`
      : `${legName(silent[0])} silent for ${duration(silent[0].s)}`;
    stateKey = `silent:${silent[0].node.name}/${silent[0].leg.name}`;
  } else if (silent.length > 1) {
    headlineText = `${silent.length} legs silent`;
    stateKey = `silent:${silent.map((x) => `${x.node.name}/${x.leg.name}`).join(',')}`;
  } else if (allSilent.length) {
    headlineText = 'Carrying';
    stateKey = `carrying, silent:${allSilent.map((x) => `${x.node.name}/${x.leg.name}`).sort().join(',')}`;
  } else {
    headlineText = 'All quiet';
    stateKey = 'quiet';
  }
  document.getElementById('headline').textContent = headlineText;
  // The key names WHICH legs are silent, never for how long: the duration
  // changes on every poll, and re-announcing it every five seconds would turn
  // a screen reader into a ticking clock.
  announceStatus(stateKey, headlineText, 'polite');

  const carryingNodes = ordered.filter((n) => !node_bad(n)).length;
  const nodesWord = `${carryingNodes} node${carryingNodes === 1 ? '' : 's'} carrying`;
  let subhead;
  if (needing > 0) {
    const missing = ordered.flatMap((n) => (n.legs || []).filter(leftUs));
    subhead = missing.length ? 'DOWN · ' + missing.map((leg) => leg.label || leg.name).join(', ')
      : 'Sorted by how much attention each one needs.';
  } else if (silent.length === 1) {
    subhead = `No other leg carries. The router keeps sending to `
      + `${legName(silent[0])} and nothing comes back.`;
  } else if (silent.length > 1) {
    subhead = `No other leg carries. Not answering: ${named(silent)}.`;
  } else if (allSilent.length) {
    subhead = `${nodesWord}. Not answering: ${named(allSilent)}.`;
  } else {
    const degraded = ordered.filter((n) => !node_bad(n) && n.degraded).length;
    subhead = degraded > 0
      ? `${nodesWord}. ${degraded} holding on, which is normal for a wireless uplink.`
      : `${nodesWord}.`;
  }
  document.getElementById('subhead').textContent = subhead;

  // Forget nodes that have left the fleet, or the set grows forever on a box
  // that has been up for months and has seen phones come and go.
  const present = new Set(ordered.map((n) => n.name));
  for (const name of expanded) if (!present.has(name)) expanded.delete(name);
  for (const key of openParts) if (!present.has(key.split('\n')[0])) openParts.delete(key);

  const list = document.getElementById('nodes');
  reconcileList(list, ordered);
  document.getElementById('stamp').textContent = `Updated ${age(0)}`;
}

function focusedRowState(list) {
  const active = document.activeElement;
  if (!active || active === list) return null;
  const rows = Array.from(list.children);
  for (let i = 0; i < rows.length; i += 1) {
    if (rows[i].contains(active)) {
      return { name: rows[i].dataset.node, index: i };
    }
  }
  return null;
}

function restoreFocus(list, focusState, nextRows) {
  if (!focusState) return;
  const matched = nextRows.find((li) => li.dataset.node === focusState.name);
  if (matched) {
    // A line inside the row kept its own focus, see updateNodeRow.
    if (matched.contains(document.activeElement)) return;
    const summary = matched.querySelector('summary');
    if (summary && document.activeElement !== summary) {
      summary.focus({ preventScroll: true });
    }
    return;
  }
  if (nextRows.length > 0) {
    const fallbackIndex = Math.min(focusState.index, nextRows.length - 1);
    const summary = nextRows[fallbackIndex].querySelector('summary');
    if (summary) summary.focus({ preventScroll: true });
    return;
  }
  list.tabIndex = -1;
  list.focus({ preventScroll: true });
}

function reconcileList(list, ordered) {
  const focusState = focusedRowState(list);
  const existing = new Map();
  for (const li of Array.from(list.children)) {
    const key = li.dataset?.node;
    if (key) existing.set(key, li);
  }

  const nextRows = ordered.map((node) => {
    const li = existing.get(node.name);
    if (li) {
      existing.delete(node.name);
      updateNodeRow(li, node);
      return li;
    }
    return createNodeRow(node);
  });

  for (const li of existing.values()) li.remove();

  nextRows.forEach((li, index) => {
    const current = list.children[index];
    if (current !== li) list.insertBefore(li, current || null);
  });

  restoreFocus(list, focusState, nextRows);
}

function legTickStateLabel(cls) {
  if (cls === 'carrying') return 'carrying';
  if (cls === 'degraded') return 'degraded';
  if (cls === 'down') return 'down';
  return 'inactive';
}

function summarizeLegs(legs) {
  if (!legs.length) return 'No legs';
  const counts = { carrying: 0, degraded: 0, down: 0, inactive: 0 };
  for (const leg of legs) {
    counts[legTickStateLabel(legClass(leg))] += 1;
  }
  const parts = [];
  for (const state of ['carrying', 'degraded', 'down', 'inactive']) {
    if (counts[state] > 0) parts.push(`${counts[state]} ${state}`);
  }
  const noun = legs.length === 1 ? 'leg' : 'legs';
  return `${legs.length} ${noun}: ${parts.join(', ')}`;
}

function updateTicks(legsEl, legs) {
  legsEl.setAttribute('role', 'group');
  legsEl.setAttribute('aria-label', summarizeLegs(legs));
  const ticks = legs.map((leg) => {
    const cls = legClass(leg);
    const t = document.createElement('span');
    t.className = `tick ${cls}`.trim();
    const sr = document.createElement('span');
    sr.className = 'sr-only';
    sr.textContent = `${leg.label || leg.name}: ${legTickStateLabel(cls)}`;
    t.append(sr);
    return t;
  });
  legsEl.replaceChildren(...ticks);
}

function createNodeRow(node) {
  const li = document.createElement('li');
  li.dataset.node = node.name;
  const d = document.createElement('details');
  d.className = 'node';
  // Re-apply what the reader chose, BEFORE the element is in the document, so
  // the row never renders closed for a frame and then pops open.
  d.open = expanded.has(node.name);
  // `toggle` fires for both directions, so collapsing persists too - without
  // the delete, a node closed by the reader would spring back open on the next
  // poll, which is the same bug wearing the opposite sign.
  d.addEventListener('toggle', () => {
    if (d.open) expanded.add(node.name);
    else expanded.delete(node.name);
  });

  const s = document.createElement('summary');
  const title = document.createElement('span');
  const nameEl = document.createElement('span');
  nameEl.className = 'name';
  const kindEl = document.createElement('span');
  kindEl.className = 'kind';
  title.append(nameEl, kindEl);

  const wordEl = document.createElement('span');
  wordEl.className = 'word';
  const ageEl = document.createElement('span');
  ageEl.className = 'age';
  const legsEl = document.createElement('span');
  legsEl.className = 'legs';
  s.append(title, wordEl, ageEl, legsEl);
  d.append(s);

  const detail = document.createElement('div');
  detail.className = 'detail';
  d.append(detail);

  li.append(d);
  updateNodeRow(li, node);
  return li;
}

function updateNodeRow(li, node) {
  const d = li.querySelector('details');
  const shouldOpen = expanded.has(node.name);
  if (d.open !== shouldOpen) d.open = shouldOpen;

  const s = d.querySelector('summary');
  const word = stateWord(node);
  s.querySelector('.name').textContent = node.label || node.name;
  // A router is a PLACE, a client is a PERSON. Naming the kind is what stops
  // the two being read as the same thing at different sizes.
  const kind = node.kind === 'client' ? 'phone' : 'router';
  s.querySelector('.kind').textContent = (node.label || '').toLowerCase().includes(kind) ? '' : kind;
  const wordEl = s.querySelector('.word');
  wordEl.className = word === 'carrying' ? 'word carrying' : 'word';
  wordEl.textContent = word;
  s.querySelector('.age').textContent = node.state === 'down' ? lastSeen(node.lastSeen) : age(node.staleMs);
  const real = realLegs(node);
  updateTicks(s.querySelector('.legs'), real.filter((leg) => !leftNetwork(leg)));

  const detail = d.querySelector('.detail');
  const focused = partIn(detail, (part) => part.contains(document.activeElement))?.dataset.part;
  const absent = (node.legs || []).filter(neverSeen);
  detail.replaceChildren(...real.map((leg) => legRow(leg, node.name)),
    ...(absent.length ? [absentLine(absent, node.name)] : []));
  // The lines are built anew on every poll, so the focus has to be handed on.
  if (focused) partIn(detail, (part) => part.dataset.part === focused)?.querySelector('summary').focus({ preventScroll: true });
}

/** A closed line that opens in place and stays as the reader left it. */
function closedPart(key, className, title, body) {
  const d = document.createElement('details');
  d.className = `part ${className}`;
  d.dataset.part = key;
  d.open = openParts.has(key);
  d.addEventListener('toggle', () => {
    if (d.open) openParts.add(key);
    else openParts.delete(key);
  });
  const s = document.createElement('summary');
  s.textContent = title;
  d.append(s, body);
  return d;
}

function partIn(detail, test) {
  for (const row of Array.from(detail.children)) {
    for (const el of [row, ...Array.from(row.children)]) {
      if (el.dataset.part && test(el)) return el;
    }
  }
  return null;
}

/** What could be plugged in and never was: one quiet line, not a row of alarms. */
function absentLine(legs, nodeName) {
  const names = document.createElement('p');
  names.className = 'note';
  names.textContent = legs.map((leg) => leg.label || leg.name).join(', ');
  return closedPart(`${nodeName}\nabsent`, 'absent', `Not connected (${legs.length})`, names);
}

// Why a phone took its leg away, as its goodbye said it (#651).
const GOODBYE = new Map([
  ['off_by_choice', 'Relaying was turned off on the phone.'],
  ['user_stop', 'Relaying was stopped on the phone.'],
  ['self_check', 'The app on the phone stopped a relay that had hung.'],
  ['service_stopped', 'The app on the phone stopped relaying.'],
  ['network_lost', 'The phone lost its mobile data connection.'],
  ['data_cap', 'The phone has used up its relay data limit.'],
  ['roaming', 'The phone is roaming, so its mobile data is not used.'],
  ['cellular_unbound', 'The phone has no mobile data connection to relay over.'],
  ['budget_exhausted', 'The phone has used up its relay data limit.'],
  // The hub's own word for a leg that left without one.
  ['absent from report', 'The router no longer lists it.'],
]);
const inWords = (reason) => GOODBYE.get(reason) || reason;

/** The relay's own state, reason and age, as a line under its row. */
function appendReport(row, leg) {
  const report = legReport(leg);
  if (!report) return;
  const note = document.createElement('p');
  note.className = 'note relay-report';
  const reason = typeof report.reason === 'string'
    ? ` (${report.reason.replaceAll('_', ' ')})` : '';
  note.textContent = `Relay reports: ${REPORT_WORDS[report.state]}${reason} · ${duration(report.age_s)} ago`;
  row.append(note);
}

/** What the router sees for itself: the phone is here and its relay is not. */
function appendIdle(row, leg) {
  if (typeof leg.idle_on_wifi_s !== 'number') return;
  const note = document.createElement('p');
  note.className = 'note relay-idle';
  note.textContent = `The router sees this phone with its relay port closed · ${duration(leg.idle_on_wifi_s)}`;
  row.append(note);
}

function legRow(leg, nodeName = '') {
  const row = document.createElement('div');
  row.className = 'leg';
  const carrying = readsCarrying(leg);
  row.innerHTML = `<span class="name"></span><span class="word"></span><span class="age"></span>`;
  row.querySelector('.name').textContent = leg.label || leg.name;
  if (absentByChoice(leg)) {
    row.querySelector('.word').textContent = inWords(
      leg.relay_state === 'roaming' ? 'roaming' : 'off_by_choice');
    row.querySelector('.age').textContent = leg.missing ? lastSeen(leg.lastSeen) : '';
    return row;
  }
  if (leftNetwork(leg)) {
    row.querySelector('.word').textContent = 'network left';
    row.querySelector('.age').textContent = lastSeen(leg.lastSeen);
    return row;
  }
  if (leg.missing) {
    // A HELD PHONE SAYS WHY IT IS ABSENT. With no bound cellular it does not
    // announce, so there is no leg, but its withdraw carries its own reason.
    // The router can also see a phone on its LAN with no relay running. That is
    // where it is now, so it comes first; the phone's own reason is the note.
    const why = typeof leg.idle_on_wifi_s === 'number'
      ? 'on Wi-Fi, relay not running' : reportedFault(leg);
    row.querySelector('.word').textContent = why || 'DOWN';
    if (!why) row.querySelector('.word').className = 'word fault';
    row.querySelector('.age').textContent = lastSeen(leg.lastSeen);
    if (!why || GOODBYE.has(leg.last_error)) {
      const note = document.createElement('p');
      note.className = 'note bad';
      note.textContent = inWords(leg.last_error)
        || (leg.lastSeen == null ? 'awaiting first report' : inWords('absent from report'));
      row.append(note);
    }
    appendIdle(row, leg);
    appendReport(row, leg);
    return row;
  }
  // A LEG WITH NOTHING AT ITS ADDRESS IS NOT "UP". A companion leg whose
  // phone has left still has an interface and still passes the shallow state
  // check, so the page read "up, not carrying" directly above the router's own
  // "nothing is answering at this leg's address" - two lines contradicting
  // each other about the same leg. The iOS app already made this distinction;
  // the hub did not, which is exactly the drift the shared vocabulary exists
  // to stop.
  const neverAnswered = !!leg.relay_endpoint
    && (leg.link_rx_bytes ?? leg.rx_bytes ?? 0) === 0
    && leg.rtt_ms == null;
  // SILENCE FIRST, because it is the most specific thing the router knows: it
  // has been sending to this leg and counting the seconds. A leg that is
  // silent also has no round trip, and "not connected" beside the router's
  // own "not answering" was two names for one fact.
  //
  // STANDBY IS A CHOICE, NOT A FAULT. A leg held out for latency, or placed
  // on a later tier, is the bond deciding not to use it while something
  // better carries. "Not in the bond" read as a failure on a leg that was
  // passing traffic at 0% loss.
  const silentS = legSilentS(leg);
  const tier = typeof leg.tier === 'number' ? leg.tier : 1;
  const fault = reportedFault(leg);
  row.querySelector('.word').textContent =
    fault ? fault
    : silentS != null ? `silent for ${duration(silentS)}`
    : carrying ? (leg.state === 'degraded' ? 'carrying, degraded' : 'carrying')
    : neverAnswered ? 'not connected'
    : leg.shed_for_latency ? 'standby, slower than the others'
    : leg.in_bond === false && tier > 1 ? 'standby, used if the others fail'
    : leg.in_bond === false ? 'not in the bond'
    : leg.state === 'down' ? 'down' : 'up, not carrying';
  // ABSENT, not a dash. An unmeasured round trip is not a zero.
  row.querySelector('.age').textContent =
    leg.rtt_ms == null ? '' : `${Math.round(leg.rtt_ms)} ms`;
  const n = document.createElement('p');
  if (leg.withdraw_reason) {
    n.className = 'note';
    n.textContent = inWords(leg.withdraw_reason);
    row.append(n);
  } else if (silentS != null) {
    // The router's own sentence counts probes and checks ("6060 probes;
    // still waiting, not dropped (3/8)"). That is for the router's log; the
    // reader needs what it means.
    n.className = 'note';
    n.textContent = 'The router keeps trying.';
    row.querySelector('.word').className = 'word fault';
    row.append(n);
  } else if (leg.last_error) {
    n.className = 'note' + (leg.in_bond === false ? '' : ' bad');
    n.textContent = leg.last_error;
    row.append(n);
  }
  appendReport(row, leg);
  const stats = leg.relay_stats;
  if (stats && typeof stats.listener === 'string' && Number.isSafeInteger(stats.from_router)) {
    const note = document.createElement('p');
    note.className = 'note relay-stats';
    const fields = [`Listener ${stats.listener}`, `From router ${stats.from_router}`];
    for (const [label, ms] of [['First', stats.first_ms], ['Last', stats.last_ms]]) {
      if (Number.isSafeInteger(ms) && ms >= 0 && ms <= 8640000000000000) {
        fields.push(`${label} ${new Date(ms).toISOString()}`);
      }
    }
    fields.push(`Refused senders ${stats.refused}` + (stats.refused_source ? ` (${stats.refused_source})` : ''));
    fields.push(`Errors ${stats.errors}` + (stats.last_error ? ` (${stats.last_error})` : ''));
    note.textContent = fields.join(' · ');
    row.append(closedPart(`${nodeName}\nraw\n${leg.name}`, 'raw', 'Details', note));
  }
  return row;
}

/** Poll every node this hub knows about. */
async function tick() {
  const res = await fetch('/api/nodes', { cache: 'no-store' }).catch(() => null);
  if (!res || !res.ok) {
    document.getElementById('headline').textContent = 'Hub not answering';
    document.getElementById('subhead').textContent =
      'The hub itself could not be reached, so nothing below can be trusted.';
    announceStatus('hub-unreachable', 'Hub not answering', 'assertive');
    return;
  }
  let nodes = null;
  try {
    nodes = (await res.json()).nodes;
  } catch {
    // A body cut short or not JSON at all: there is no list to show.
  }
  if (!Array.isArray(nodes)) {
    document.getElementById('headline').textContent = "Cannot read the hub's list";
    document.getElementById('subhead').textContent =
      'The hub answered with something this page could not read, so nothing below can be trusted.';
    announceStatus('hub-unreadable', "Cannot read the hub's list", 'assertive');
    return;
  }
  render(nodes);
}

tick();
setInterval(tick, 5000);
