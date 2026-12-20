// The hub's only job is ORDERING. Everything else is the zippie system applied.
//
// A fleet dashboard is where "absence of bad news is good news" is easiest to
// get wrong: one stale card among twenty green ones is invisible. So a node
// that has not reported sorts to the TOP with the failures, never into the
// quiet tail.

const STALE_AFTER_MS = 30_000;

// WHICH NODES THE READER HAS OPENED, kept OUTSIDE the DOM on purpose.
//
// render() reconciles rows in place keyed on node.name so existing <details>
// and <summary> elements stay mounted across polls (preserving keyboard focus).
// Keeping the open set outside the DOM still handles departed/returning nodes
// and ensures a node changing worry rank keeps its own open state rather than
// handing it to whichever node takes its slot.
const expanded = new Set();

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
  if (node.carrying === 0) return 2;            // present and carrying nothing
  if (node.degraded) return 8;                  // holding on - notable, not urgent
  return 9;                                     // fine, and quiet about it
}

/** What the headline counts. Deliberately narrower than the sort order. */
const NEEDS_ATTENTION = 3;

function node_bad(n) { return worry(n) < NEEDS_ATTENTION; }

function stateWord(node) {
  // #17: a bad hub config and a genuinely dead router used to read as the
  // identical "not answering" banner. This is a claim about THE HUB, not the
  // router, so it gets its own word rather than borrowing the router's.
  if (node.configError) return 'hub misconfigured';
  if (node.unreachable) return 'not answering';
  if (node.staleMs > STALE_AFTER_MS) return 'stopped reporting';
  if (node.carrying === 0) return 'carrying nothing';
  if (node.degraded) return 'carrying, degraded';
  return 'carrying';
}

/** A leg's tick class. Weight alone is NOT membership - a tier-gated leg keeps
 *  whatever weight it last had and carries nothing. */
function legClass(leg) {
  const carrying = (leg.effective_weight || 0) > 0 && (leg.in_bond !== false);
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

  const headlineText = needing === 0 ? 'All quiet' : `${needing} needing attention`;
  document.getElementById('headline').textContent = headlineText;
  const stateKey = needing === 0 ? 'quiet' : `needing:${needing}`;
  announceStatus(stateKey, headlineText, 'polite');
  const degraded = ordered.filter((n) => !node_bad(n) && n.degraded).length;
  document.getElementById('subhead').textContent =
    needing > 0
      ? 'Sorted by how much attention each one needs.'
      : degraded > 0
        ? `${ordered.length} node${ordered.length === 1 ? '' : 's'} carrying. `
          + `${degraded} holding on, which is normal for a wireless uplink.`
        : `${ordered.length} node${ordered.length === 1 ? '' : 's'} carrying.`;

  // Forget nodes that have left the fleet, or the set grows forever on a box
  // that has been up for months and has seen phones come and go.
  const present = new Set(ordered.map((n) => n.name));
  for (const name of expanded) if (!present.has(name)) expanded.delete(name);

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
  s.querySelector('.kind').textContent = node.kind === 'client' ? 'phone' : 'router';
  const wordEl = s.querySelector('.word');
  wordEl.className = word === 'carrying' ? 'word carrying' : 'word';
  wordEl.textContent = word;
  s.querySelector('.age').textContent = age(node.staleMs);
  updateTicks(s.querySelector('.legs'), node.legs || []);

  const detail = d.querySelector('.detail');
  // Keep recent goodbyes in the details only. They have no live leg to count.
  const withdrawn = (node.withdrawnLegs || [])
    .filter((w) => w && typeof w.name === 'string' && withdrawalNote(w.withdraw_reason))
    .map((w) => legRow({
      name: w.name, label: w.label, withdraw_reason: w.withdraw_reason,
      withdrawn: true, in_bond: false,
    }));
  detail.replaceChildren(...(node.legs || []).map(legRow), ...withdrawn);
}

function withdrawalNote(reason) {
  switch (reason) {
    case 'cellular_unbound': return 'The phone relay is waiting to bind its cellular socket.';
    case 'budget_exhausted': return 'The phone has used its relay data budget.';
    case 'off_by_choice': return 'The phone relay was switched off.';
    default: return '';
  }
}

function legRow(leg) {
  const row = document.createElement('div');
  row.className = 'leg';
  const carrying = (leg.effective_weight || 0) > 0 && (leg.in_bond !== false);
  row.innerHTML = `<span class="name"></span><span class="word"></span><span class="age"></span>`;
  row.querySelector('.name').textContent = leg.label || leg.name;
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
  row.querySelector('.word').textContent =
    carrying ? (leg.state === 'degraded' ? 'carrying, degraded' : 'carrying')
    : neverAnswered ? 'not connected'
    : leg.in_bond === false ? 'not in the bond'
    : leg.state === 'down' ? 'down' : 'up, not carrying';
  // ABSENT, not a dash. An unmeasured round trip is not a zero.
  row.querySelector('.age').textContent =
    leg.rtt_ms == null ? '' : `${Math.round(leg.rtt_ms)} ms`;
  const reason = !carrying && (leg.relay_endpoint || leg.withdrawn)
    ? withdrawalNote(leg.withdraw_reason) : '';
  const note = reason || leg.last_error;
  if (note) {
    const n = document.createElement('p');
    n.className = 'note' + (leg.in_bond === false ? '' : ' bad');
    n.textContent = note;
    row.append(n);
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
  render((await res.json()).nodes || []);
}

tick();
setInterval(tick, 5000);
