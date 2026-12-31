# Zippie hub: the surface brief

Scope: `zippie.ts.example-home.invalid`, the control plane for every zippie node.
Visitor mode: **Operate**.

## What changed about the product

Until now zippie was one router. The hub was a Caddy ingress to that router's
own console, so "the hub" and "the router" were the same page. Operator is planning
more routers, and phones running client mode bond their own wifi and cellular
from wherever they are - a coffee shop, a hotel, a car that is not his.

So there are now two KINDS of node, and the hub's whole job is that they are
different:

- **A router** is a place. It has legs of its own, other people's devices
  behind it, and it stays put for hours.
- **A client** is a person. It has exactly two legs, it moves, and it is the
  only node that reports from outside any network zippie controls.

## The structure, and the four it beat

The obvious structure is a grid of device cards. It is what every fleet
dashboard ships and it is wrong here: cards give a router with five legs and a
phone with two the same visual weight, and the question is never "how many
nodes" but "is anyone having a bad time right now".

Considered and rejected:

1. **Device grid.** The category default. Equal weight to unequal things.
2. **Map.** Clients move and have coordinates, so a map is tempting. But the
   answer to "is it working" is never geographic, and a map of four dots is a
   decoration that costs a tile provider and a location permission.
3. **Single merged leg table.** Every leg from every node in one list. Honest,
   and it destroys the one distinction that matters: whose leg it is.
4. **Timeline.** Events over time. Right for a post-mortem, wrong for a glance -
   it answers "what happened" when the question is "what is happening".

**Chosen: a worry-ordered list of nodes, each collapsing to one sentence.**

The list is sorted by how much attention the node needs, not by name, not by
type, and not by when it was added. A node that is fine is one quiet line. A
node in trouble expands to show why, in place, without navigation. With four
nodes it reads as a short list; with forty it still reads as a short list of
problems followed by a long tail of quiet.

That ordering is the design. Everything else is the iOS system applied.

## Same system, different density

The tokens, the state vocabulary, and the honesty rules are generated from
`design/tokens.json` and are identical on all three surfaces.
What differs is density, and only density:

- **Phone** answers in one glance from a dashboard: one node, big sentence.
- **Hub** answers for the fleet at a desk: many nodes, one line each, expanding.

The hub may show transport internals (NACKs, retransmits, reassembly) that
would ruin the phone screen. That is a density decision, not a different design.

## Missing nodes and legs

A missing leg stays in its own node's list as DOWN with zero weight, its last observation and any known reason. A failed poll marks the node DOWN without advancing its last observation. The node and its legs can have different reasons. A router can stop answering after a relay has already withdrawn. The router supplies withdrawal notices. A client reports its own current paths.

Within a node, use the path name first, then `link-<link_id>`, then the interface, then the relay endpoint. An unnamed path with link ID 4 on interface A that moves to interface B still has one history row, `link-4`. Ignore entries without an interface or relay endpoint.

**A path never seen is not a fault.** With one uplink plugged in, the page stood under a red "4 DOWN" for four slots that had never been plugged in. The hub now marks a missing path `never_seen` when it has no observation, no report, no goodbye and no sighting on the Wi-Fi. The page keeps those out of the headline, the counts and the bar, and names them behind one closed line, "Not connected (4)". A path that was seen and left, or that gave a reason, stays DOWN as described above.

**A network the repeater left is not a fault.** The router has one leg per station radio, so joining another upstream network on the other radio left the old leg DOWN and "needing attention" for as long as the hub ran. A router's leg that reported an SSID is a repeater leg. When it is gone from the report, or listed without an interface, while another repeater leg carries, the hub marks it `left_network`. The page gives it a quiet row, "network left", keeps it out of the headline, the counts and the bar, and drops it a day after it was last there. It stays a left network when the next one fails, because then the next one is the fault. With no other repeater leg carrying, also with a cable or a phone carrying, a repeater leg that is gone is DOWN as before.

**A phone that roams is not a fault.** It holds itself back and says so, and it comes back by itself. Its row says that in words and is in no count. When it falls silent, it is DOWN like any other.

**One source of names.** The app shows the legs that are present, in the router's order, under the `label` the router sends. The page shows the same legs under the same words, and below them the ones that left. `leg_names` in the deployed `hub.json` gives a plain name to a path only while the router has sent none, so a private relay pin or an internal key such as a radio's band never reaches the reader. To change what a connected leg is called, change the router's label, and the app and the page change together.

**Raw figures stand behind "Details".** The relay's counters and times are for a diagnosis. The hub's lines "Details" and "Not connected" keep their open state and the keyboard focus over a poll, as the nodes do.

The hub has no durable state. After a restart the declared paths and relay slots begin with no observation, so a path that left before the restart reads as not connected until it is seen again. A private relay pin must match the announcement name rules and occupy only its own slot. A blank, invalid or conflicting pin leaves the original slot visible.

### Roster examples

A pin uses 2 to 32 lowercase ASCII letters or digits with hyphens allowed inside. Each comma-separated position belongs to the corresponding slot. An empty position leaves the slot available for a matching announcement.

1. Start with slots `primary`, `phone-1`, `phone-2` and pins `fixed,`. Only the first name changes. The cold rows are `fixed`, `phone-1` and `phone-2`. A new phone takes the first free phone slot and retains it after an omission.
2. Start with static path `wan` and slots `phone-1`, `phone-2`, `phone-3`. With `fixed` in position one, a malformed or conflicting pin in position two leaves `wan`, `fixed`, `phone-2` and `phone-3`. A pin may reserve its own slot by name. It cannot claim another position, a static path or an already pinned name.

### Omission example

Three relays report at 100 seconds after the Unix epoch. At 165 seconds only the first reports. The node and first relay advance to `1970-01-01T00:02:45+00:00`. The two omitted relays stay at `1970-01-01T00:01:40+00:00`. If a reporting node gives no reason for an omission and the leg has no recorded error, the leg reads `absent from report`. A leg with no observation reads `awaiting first report`.

## A silent leg is always named above the list

Degraded-but-carrying still does not raise the headline: a wireless leg that drops a reply or two is normal, and a headline that always alarms stops being read. A leg that has not answered for two minutes is different. On 2026-12-20 the page said "All quiet" for two hours while a phone leg on the travel router had answered nothing, because the headline counted nodes and that router still carried on its other legs. The operator was travelling on that router and reading this page.

So the page never says "All quiet" over a silent leg. While another leg of the same router carries and answers, nobody has to act: the headline says "Carrying", and the line under it names the silent leg and for how long ("Not answering: Phone B (2 h 8 min)"). When no other leg does, the headline itself names it ("Phone B silent for 2 h 8 min"), or counts them when there are several. The duration comes from the router's published `no_reply_elapsed_s`, never from parsing its error sentence. The leg's own row says "silent for ...", its bar segment is drawn as down, and its note says that the router keeps trying, not the router's probe counter.

Two more words changed for the same reason. A leg the bond holds out for latency, or on a later tier, reads "standby", because it is the bond's choice and not a fault. A router whose address answers while its agent does not reads "agent stopped", not "not answering", because the router is there.

## The rule that outranks the aesthetics, restated for the fleet

A node that has not reported is NOT a node that is fine. Absence of bad news is
not good news, and a fleet dashboard is where that error is easiest to make -
one stale card among twenty green ones is invisible. Every node carries the age
of its own last report, and a node past its deadline is sorted to the top with
the failures, never left sitting quietly in the tail.

## And the same rule, for the thing that pages at 3am

The page above is only read by somebody already looking at it. The hub is also
the only component in this system that can WATCH A ROUTER DIE, and for a long
time it said nothing about that to anyone.

Every other monitor asks the router to report its own death. The agent's
telemetry rides the bond, so "no leg is carrying" and "the agent cannot tell
anyone" are one condition - the outage and the inability to report it are the
same event. The bond went down three times in a week and nothing alerted, any
of the three times. On 2026-08-22 the router sat for 598 minutes with zero
carrying legs and was, from outside, simply gone.

The hub is at home, on mains power and wired internet, outside the thing that
fails, and it has polled every router every five seconds since it existed. So
it now says what it sees, per router, on every cycle:

| metric | means |
| --- | --- |
| `custom.zippie.hub.router.reachable` | anything answered at the router's address at all |
| `custom.zippie.hub.router.answering` | the agent returned a usable status document |
| `custom.zippie.hub.router.carrying_legs` | how many legs are carrying, or `unknown` when the router did not answer |
| `custom.zippie.hub.router.config_error` | the hub had no usable address to poll THIS cycle |
| `bond` (on `router_health` and `/api/nodes`) | combined verdict with the home end's received-packet witness (`carrying`, `cannot_see_router`, `down`, `parked`, or `unknown`) (#707) |

**The values are always explicit, and zero is a measurement.** So a leg
count the hub could not take is logged as `unknown`, never as 0 and never left
out (#707). When the router does not answer (`reachable=0 answering=0`), the
home end's received-packet witness (`POST /api/home-witness`) separates a blind
hub (`cannot_see_router` / "cannot see the router") from a dead bond (`down` /
"the bond is down"); a stale or missing witness leaves `bond=unknown` and says
neither, and a parked router (`reachable=1 answering=0`) stays `parked` /
"agent stopped" regardless of the witness. A metric that merely stops arriving cannot be told from a hub that is itself down or a router
correctly parked in its own driveway - which is precisely why the one existing
monitor that fired on silence had to be defanged into a status indicator that
notifies nobody. Nothing here is ever omitted to mean "bad".

`reachable` is what keeps the alarm honest. The agent is stopped on purpose
whenever the router parks on home wifi, so a failed poll is its normal resting
state - but a parked router REFUSES the connection, instantly, because the box
is on the network with nothing listening, while an islanded one produces no
evidence anybody is there at all. Same rule as the page: a router that is quiet
because it is home and a router that is quiet because it is gone are not the
same node, and they must never be shown, or alarmed on, as though they were.

## A fourth state nobody had a name for (#17)

The four states above still miss one thing, and it bit: `zippie-hub.yaml`
shipped `status_url` pointed at 192.0.2.30, RFC 5737 documentation space that
is guaranteed by standard to never answer. Every poll timed out. `reachable`
read 0, exactly as it does for a router that is genuinely gone - because from
the wire, a doomed address and an islanded router are the same event. The
fleet page said "not answering / never" while the operator's own phone was
proving the router fine over the tailnet the hub could have used instead.

The distinction `reachable` cannot make, `config_error` can, because it is not
a fact about the network at all - it is a fact about the hub's own
configuration, checked before any packet is sent. A reserved-for-documentation
address, or an environment variable the address depends on being unset, is
provably unusable; saying so does not require waiting on a timeout. A router in
this state is never dialled - there is nothing to learn from trying - and every
surface that would otherwise say "not answering" says "hub misconfigured"
instead, because the fault is here, not at the router.

This is also why the router's address is no longer a literal in the manifest
at all. A committed value is wrong the moment the router moves, and fixing a
wrong value with another value would only delay the next occurrence - see
AGENTS.md, this is the third reserved-placeholder incident in this estate.
`status_url` now carries `${TRAVEL_ROUTER_HOST}`, expanded from an environment
variable sourced from a Secret this repo does not define, the same pattern
`ZIPPIE_HUB_TOKEN` already uses. The value the operator sets there is the
router's tailnet name - "a router sits on the tailnet at a known name" is
already this file's own premise for how polling routers works at all - so it
stays current as the router moves without a redeploy, and it never has to be
scrubbed before a commit because it never reaches one.
