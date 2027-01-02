from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class PathState(str, Enum):
    DOWN = "down"
    PROBING = "probing"
    UP = "up"
    DEGRADED = "degraded"


class Datapath(str, Enum):
    """How packets actually cross the bond.

    ROUTE is the original: weighted ECMP in the kernel routing table. Each
    CONNECTION is pinned to one link, so a link dying kills the connections on
    it and the application has to notice and reconnect.

    PACKET is the per-packet transport (transport.py). Individual packets are
    sprayed or duplicated across links, so a link dying costs at most the
    packets in flight on it -- the connection itself never notices.

    ROUTE remains the default. PACKET moves every byte through a new code path
    and wants a supervised soak before it carries a working day.
    """

    ROUTE = "route"
    PACKET = "packet"


class BondMode(str, Enum):
    # Single best path - pick one link. Priority + cost + health.
    PREFER = "prefer"
    # Alias of prefer (kept for older configs)
    FAILOVER = "failover"
    # Weighted multipath across healthy paths (many flows share capacity)
    AGGREGATE = "aggregate"
    # Future: packet duplication; routing same as aggregate today
    REDUNDANT = "redundant"


class CostClass(str, Enum):
    """Rough preference among healthy paths (lower enum rank = prefer first)."""

    FREE = "free"  # home wifi, unlimited home, unmetered
    UNLIMITED = "unlimited"  # paid unlimited, prefer for bulk
    THROTTLE_OK = "throttle_ok"  # e.g. Verizon after 50GB still usable
    METERED = "metered"  # hard/soft monthly cap (Fi, Starlink roam packages)
    EXPENSIVE = "expensive"  # last resort / overage


COST_RANK = {
    CostClass.FREE: 0,
    CostClass.UNLIMITED: 1,
    CostClass.THROTTLE_OK: 2,
    CostClass.METERED: 3,
    CostClass.EXPENSIVE: 4,
}


@dataclass
class PathMatch:
    type: str  # ssid | interface | any
    ssid: str | None = None
    interface: str | None = None
    mac: str | None = None


@dataclass
class PathConfig:
    name: str
    match: PathMatch
    weight: int = 100
    # Lower number = preferred when health/cost equal (10 before 20)
    # Which pool this link belongs to. Only the LOWEST tier that still has a
    # healthy link is bonded; higher tiers sit in standby and carry nothing.
    #
    # This is what "don't use Co-operator's phone unless everything else is down"
    # means: give it tier 2 and it is untouched while any tier-1 link is alive,
    # then joins automatically when they all fail. `priority` orders links
    # WITHIN a tier; it never promotes one across tiers.
    #
    # Default 1 = one pool = every link bonds together, which is the previous
    # behaviour exactly, so existing configs are unaffected.
    # What YOU call this link, shown in the console. Free text, changeable at
    # any time, and used for nothing else.
    #
    # `name` is the stable IDENTIFIER: it keys the per-path WireGuard keys, the
    # usage counters and the retransmit state, so renaming it loses a link's
    # history and can invalidate its provisioned key. `label` exists so the
    # display string can change without any of that -- "wwan0" means nothing to
    # a human, and the agent genuinely cannot know it is Co-operator's phone.
    #
    # Empty falls back to `name`, so a config that never sets it is unchanged.
    label: str = ""

    tier: int = 1
    priority: int = 100
    mtu: int = 1280
    enabled: bool = True
    cost_class: CostClass = CostClass.METERED
    # Soft monthly budget for this path (GB). 0 = ignore budget.
    monthly_cap_gb: float = 0.0
    # A DELIBERATE THROUGHPUT CEILING, in kilobits per second. Zero means
    # uncapped.
    #
    # NOT THE SAME AS A LOW WEIGHT, which is the mistake this exists to avoid:
    # weight decides a link's SHARE of traffic, so a small weight on a busy
    # bond still moves real volume, and on a 5 GB plan a small share of a lot
    # is the whole month. This is an absolute ceiling enforced in the datapath
    # at the last point before bytes leave, so nothing routes around it.
    max_kbps: int = 0
    # When usage_gb/monthly_cap_gb >= this, demote path (still usable if nothing better)
    soft_limit_pct: float = 0.85
    # Per-path WireGuard identity (required for correct multipath return routing)
    private_key: str = ""
    public_key: str = ""
    address_cidr: str = ""
    port: int | None = None
    # COMPANION LEG. "host:port" of a relay that carries this leg onward -
    # in practice a phone on the LAN running the companion app, contributing
    # its cellular plan:
    #
    #     router --wifi--> [phone] --cellular--> home transport
    #
    # Empty means the ordinary thing: dial the shared home endpoint directly.
    # When set, this leg's socket points at the RELAY instead, because the
    # relay is the hop that owns the cellular. The relay forwards opaque bytes,
    # so the home end cannot tell this leg from any other and needs no changes.
    relay_endpoint: str = ""
    # SSIDs this leg's radio may associate to that are known, by the operator,
    # to be genuinely free (#25) - a house AP, a hotel network, anything not
    # metered. `cost_class` above is what the leg costs when nothing here
    # matches; it is a STATIC property of the config file, but the actual cost
    # is a property of what the radio is joined to right now, and the same
    # physical radio is a free house AP at one stop and a metered phone
    # hotspot at the next. Deliberately a small, explicit, operator-owned list
    # rather than a heuristic - nothing about an SSID string says whether it is
    # metered, so guessing would be as wrong as the static default it replaces.
    # Empty means "never derive `free`", which is the previous behaviour
    # exactly, so an existing config is unaffected until an operator opts a
    # leg in. See agent.py's apply_auto_cost_class for how this is read.
    free_ssids: list[str] = field(default_factory=list)
    # THE PLAN THIS LEG RIDES ON, as the operator typed it. No mobile OS hands
    # an app a plan name or a billing cycle, so these are entered rather than
    # detected. legs.json (written by the phone app) wins over them on the
    # console - see BondAgent._path_status. Empty / 0 means "not described".
    #
    # Descriptive only, never read by routing, except billing_day: the
    # carrier's cycle day, which decides which period usage counts against
    # (BondAgent._billing_days). 0 means the calendar month. The plan's cap is
    # monthly_cap_gb above.
    carrier: str = ""
    plan_name: str = ""
    plan_type: str = ""
    billing_day: int = 0
    # What the operator expects this line to carry, in kbit/s. NOT a cap and
    # not a measurement: it is what the console compares the measured rate to.
    expected_kbps: int = 0


@dataclass
class PolicyConfig:
    mode: BondMode = BondMode.PREFER
    min_paths: int = 1
    probe_interval_ms: int = 500
    # Packet mode's economy state starts after this long without a real
    # WireGuard data packet. Handshakes and empty keepalives do not reset it.
    idle_after_s: float = 60.0
    # WireGuard's own empty keepalive is also slowed while idle. Real traffic
    # still leaves immediately and restores the active value on the next tick.
    idle_persistent_keepalive: int = 25
    # KEEP A RELAY PHONE'S WI-FI AWAKE (#699). How long a relay phone on the
    # local network may go without a packet before the router sends it a small
    # one of its own, and how long after the last client traffic that stops, so
    # a phone on battery is not kept awake for a bond nobody uses. Zero in
    # either turns it off; anything else out of range is clamped. Read these
    # through relay_wake.wake_settings, never directly.
    relay_wake_interval_ms: int = 50
    relay_wake_idle_after_s: float = 30.0
    # Independent LAN echo for announced reserves, even when idle. Zero
    # disables standby grace. One to ten seconds between passes.
    relay_standby_interval_s: float = 3.0
    failover_loss_pct: float = 15.0
    failover_rtt_ms: float = 400.0
    degraded_loss_pct: float = 5.0
    degraded_rtt_ms: float = 200.0
    weight_floor: int = 5
    # Weights are rounded to this step before being installed. A 1-unit change
    # is a different nexthop set to the kernel, so without quantisation the
    # route is replaced (and flows re-hashed) for differences no traffic can
    # perceive. 8 is coarse enough to absorb smoothed-RTT drift and fine enough
    # to keep a 3-way split meaningful.
    weight_quantum: int = 8
    # ROLLING-WINDOW CAP ON WEIGHT RISES, in probe passes. 40 passes is 20 s at
    # the default 500 ms probe.
    #
    # ONLY RISES ARE COUNTED, and that is the whole design rather than a
    # simplification. A weight that falls is never held back - a leg that
    # collapses, starts losing packets or goes DOWN must lose its share on the
    # next pass, and a rate limit that could delay that would be blindness, not
    # damping. Oscillation is a CYCLE, and every cycle needs one up-move, so
    # capping up-moves caps oscillation while leaving every downward move
    # instant. Same asymmetry as classify_state's recovery_margin, the decaying
    # rtt_tail_ms and join_streak_min: falling is believed at once, climbing has
    # to be earned.
    #
    # Damping a rise is also close to free, because weight is a SHARE and not a
    # rate: a leg held at 40 instead of 72 still carries, and if its peers die it
    # carries everything whatever number it is holding. The only cost is a
    # suboptimal split for at most one window.
    #
    # Measured on the travel router 2026-08-09 (#81): replaying the episode's RTT profile at
    # probe cadence moves the weight 40 times in 60 s, with up to 8 rises inside
    # one 40-pass window. 2 rises per 20 s brings that to 11 changes, and costs a
    # leg that then recovers nothing worth having - it spends at most 6 passes,
    # 3 s, carrying less than an undamped leg would, and settles on the identical
    # weight.
    weight_rise_window_passes: int = 40
    # How many rises are allowed inside that window.
    #
    # ZERO OR NEGATIVE TURNS THE LIMITER OFF, as an explicit early return. Read
    # literally, "0 rises per window" would mean the weight may never climb
    # again - a permanent ratchet down to the floor, i.e. the most aggressive
    # setting possible and the exact opposite of what someone typing 0 wants.
    # Same trap, and the same answer, as bufferbloat_shed_ratio below. Every
    # out-of-range value degrades toward LESS damping, never more.
    weight_rises_per_window: int = 2
    # EWMA factor for the RTT used in weighting. 0.25 over a 500 ms probe is a
    # ~2 s time constant: fast enough to react to a real degradation, slow
    # enough that one unlucky ping does not move the routing table.
    rtt_ewma_alpha: float = 0.25
    # How fast rtt_tail_ms forgets a spike, applied per probe pass. 0.9 over a
    # 500 ms probe means a 500 ms spike is back under 100 ms in about 8 s.
    #
    # This decay IS the anti-flap gate for shedding: a leg cannot rejoin the
    # bond until its tail has decayed below the ratio, which takes a sustained
    # run of good samples and cannot be bought with one lucky probe. Raising it
    # makes a shed leg stay out longer; lowering it lets a spiky leg back in
    # between spikes, which is the oscillation this is meant to end.
    rtt_tail_decay: float = 0.9
    # How many times the best leg's tail latency a leg may reach before it is
    # dropped from the carrying set. RELATIVE, because a bond of two mediocre
    # cellular legs is an ordinary state on the road and an absolute bar would
    # strand it - the harm is being much worse than the leg NEXT to you, not
    # being slow. Paired with an absolute floor of degraded_rtt_ms in
    # policy.shed_bufferbloated so two very fast legs (10 ms beside 55 ms is
    # 5.5x) never trip it.
    #
    # ZERO OR NEGATIVE TURNS SHEDDING OFF, as an explicit early return - not by
    # falling through the comparison, which would shed every leg slower than the
    # best one, i.e. the opposite of what someone typing 0 wants.
    #
    # A value between 0 and 1 is meaningless (it would ask a leg to beat the
    # best leg) and clamps to 1.0. Only 0 and below disable.
    bufferbloat_shed_ratio: float = 5.0
    # HOW MANY TIMES A LEG'S OWN rtt_ewma_ms ITS OWN rtt_tail_ms MAY REACH
    # BEFORE THAT LEG'S TAIL IS TRUSTED AS BUFFERBLOAT (#82) - the other half
    # of the answer bufferbloat_shed_ratio's own comment gives ("the harm is
    # being much worse than the leg NEXT to you, not being slow"), because that
    # comment's fix protects two SIMILAR legs from shedding each other and does
    # nothing when the leg next to you is a satellite uplink.
    #
    # Measured live 2026-09-11 (#82): a cellular leg carrying normally with a
    # 266 ms tail sat shed beside a 38 ms Starlink leg - a cross-leg ratio of
    # 7x, past bufferbloat_shed_ratio's default of 5.0, every time the
    # satellite leg was merely healthy. Nothing about that leg's OWN behaviour
    # said bufferbloat; only its distance from a much faster neighbour did.
    #
    # THE DEFAULT IS 1.5, NOT A ROUNDER-LOOKING NUMBER, because both bounds it
    # sits between were COMPUTED, not estimated: replaying #81's own incident
    # profile through update_rtt_ewma/update_rtt_tail (test_bufferbloat_leg_is_
    # shed.py's BLOATED_PROFILE) never lets that leg's own spread drop below
    # 1.86x at any point in the run, transients included; replaying ordinary
    # steady-state cellular jitter (test_slow_but_healthy_leg_is_not_shed.py's
    # STEADY_CELLULAR_PROFILE) never lets it exceed 1.14x. 1.5 sits with
    # roughly a third of headroom on both sides of that gap - see those two
    # files for the numbers this was tuned against, and re-tune here rather
    # than trusting a number that looks more precise than it is.
    #
    # A cross-leg ratio alone cannot tell these apart - a slow leg beside a
    # fast one and a bufferbloating leg beside a fast one look identical on
    # that axis - so this is ANDED with the cross-leg ratio
    # deliberately, not swapped in for it: bufferbloat_shed_ratio still asks
    # "is this leg much worse than its neighbour", and this asks "is this
    # leg's tail much worse than the SAME leg's own recent typical latency".
    # A leg that is merely far from its neighbour (ordinary cellular beside a
    # satellite uplink) fails this second test and is spared; a leg actively
    # bufferbloating (#81's ethernet) fails both and is still shed.
    #
    # rtt_ewma_ms, NOT rtt_ms: rtt_ms is the single latest sample and would
    # make this test as noisy as the thing it exists to filter out;
    # rtt_ewma_ms is already this leg's smoothed baseline, computed for
    # weighting, reused here rather than adding a second smoothed value that
    # could drift out of step with it.
    #
    # ABSENT EWMA NEVER ADDS SHEDDING. A leg with no rtt_ewma_ms yet (just
    # joined, or between samples) is treated as passing this test - i.e. the
    # decision is left to bufferbloat_shed_ratio alone, exactly as it worked
    # before this field existed - because "we cannot tell if this is
    # bufferbloat" must never make shedding MORE aggressive than "we can tell
    # it is not". Same rule join_streak's has_ever_answered and the standdown
    # gate's None-is-never-bad already follow.
    #
    # Every out-of-range value degrades toward LESS shedding, never more, the
    # same rule bufferbloat_shed_ratio and probation_after_ms already follow:
    # 0 or below disables this test entirely (equivalent to "no leg is ever
    # bufferbloated by this measure"), which falls back to the cross-leg ratio
    # alone rather than the reverse.
    bufferbloat_spread_ratio: float = 1.5
    # HOW MANY SLOW KEEPALIVE ANSWERS, INSIDE HOW MANY CONTROL PASSES, SHED A
    # LEG (#697). The two ratios above judge the tail, and the tail rises to a
    # single sample at once, so on their own one slow answer is enough. Measured
    # 2026-12-22: single answers of 210 to 513 ms among 53 to 85 ms ones shed
    # two phone legs 22 times in about 150 s on an almost idle bond.
    #
    # 3 IN 12 sits between two bounds. A leg slow on one answer in five
    # (test_bufferbloat_leg_is_shed.py) must still be shed, and three of those
    # span 11 passes, 5 s at the default probe. The measured sheds came about
    # one per leg every 27 passes, so three stray answers rarely share a window.
    #
    # ANSWERS, NOT PASSES: the transport repeats its last answer until the next
    # one arrives. See policy._note_slow_probes.
    #
    # OUT-OF-RANGE VALUES CLAMP. A count below 1 means 1, the least evidence
    # there is. A window shorter than the count is widened to fit it, so a typo
    # cannot make shedding impossible; bufferbloat_shed_ratio = 0 is the off
    # switch. Neither field has any say in when a shed leg rejoins.
    shed_slow_probes: int = 3
    shed_window_passes: int = 12
    # How much better than the threshold a path must get before it is allowed
    # to climb back out of DEGRADED or DOWN. 0.8 = "20% clear of the line".
    # See policy.classify_state; without it a leg whose average sits near a
    # threshold changes state every few seconds forever.
    recovery_margin: float = 0.8
    sticky_primary_ms: int = 3000
    # In prefer mode: keep current primary unless worse by this much RTT or lost
    sticky_rtt_slack_ms: float = 40.0
    # What to do when NO bonded path is usable.
    #   "degrade"    - fall back to a plain physical WAN (unbonded, exits at the
    #                  carrier, NOT at home). Internet keeps working; the home
    #                  exit and its encryption are LOST until a tunnel recovers.
    #   "killswitch" - delete the default route. Clients go dark rather than
    #                  send anything outside the tunnel.
    # Default is degrade: this rides in a car, where losing connectivity
    # entirely is worse than temporarily losing the home exit (Operator, 2026-07-27).
    # Choose killswitch if never leaking outside the tunnel matters more.
    on_all_paths_down: str = "degrade"
    # A leg that FAILED must prove itself healthy for this many probe passes
    # before rejoining the bond (UP counts 1.0, degraded-but-carrying 0.5).
    # First join at startup is exempt - only RE-joins after a failure pay the
    # toll. Leaving is always instant. This is the anti-flap gate: every
    # membership change re-hashes client flows, so a yo-yoing leg breaks
    # long-lived connections over and over (2026-07-30: a flapping hotspot leg
    # made the bond unusable).
    join_streak_min: float = 8.0
    # WHAT A FAILED PASS COSTS A LEG THAT HAS BEEN ANSWERED, instead of
    # costing it everything.
    #
    # The streak used to be erased on any pass a leg read DOWN, which made it
    # a demand for eight CONSECUTIVE lucky passes rather than for eight passes
    # of evidence. A missed keepalive reads DOWN, so behind an obstructed
    # Starlink (2026-09-11: 17% loss, 578 outage events in 12 hours) a leg that
    # had carried all day could not reach 8 and was excluded indefinitely -
    # live, at 62.5% loss, the console read "held out of bond until proven
    # (1/8)" pass after pass while the fraction never climbed.
    #
    # One point per failed pass makes the streak a random walk whose drift IS
    # the flap discriminator: a leg up 5 passes in 6 climbs steadily and
    # finishes, a leg up half the time nets zero and never does. That is the
    # 2026-07-30 yo-yoing hotspot, still damped, by the same number.
    #
    # ONLY A LEG THE FAR END HAS ANSWERED gets this. A leg that has never
    # round-tripped once has proven nothing to be tolerant of, and keeps the
    # erase - see `has_ever_answered`.
    #
    # NEGATIVE CLAMPS TO ZERO, i.e. to "a miss costs nothing", which is the
    # most tolerant setting rather than the least: every out-of-range value
    # here degrades toward holding a proven leg out LESS, the same rule
    # weight_rises_per_window and bufferbloat_shed_ratio already follow.
    join_streak_miss_penalty: float = 1.0
    # THE LONGEST A LEG THE FAR END HAS ANSWERED MAY BE HELD AT ZERO before
    # the gate gives it a probation share. 30 s = 60 passes at the default
    # probe.
    #
    # A BOUND, BECAUSE THE ALTERNATIVE IS UNBOUNDED. The only escape the gate
    # had was the all-legs-held-out valve below it, and that fires by
    # definition only once the bond is ALREADY carrying nothing - an outage
    # guard, not a per-leg bound. Live on 2026-09-11 it was the thing holding
    # the household up while two proven legs sat at weight 0.
    #
    # The share granted is `weight_floor_for` - a real but minimal slice, the
    # same one the valve hands out - so this bounds the STARVATION without
    # restoring a leg that has not finished proving itself. Full weight still
    # needs the streak.
    #
    # ZERO OR NEGATIVE MEANS PROBATION AT ONCE, not "off". Read literally, a
    # maximum hold of zero is no hold, which is the less-damping direction
    # every other knob in this file degrades toward; a value that meant "hold
    # forever" would be the exact defect this exists to end. To lengthen the
    # hold, lengthen it - there is no value that removes the bound.
    probation_after_ms: int = 30_000
    # DEAD-LEG EVICTION. A leg the far end has answered before, whose wire loss
    # reads at least `evict_loss_pct` for `evict_after_ms` without a break, is
    # evicted: weight 0, no probation by timer, readmitted only through the
    # join streak or sustained packet progress. The probation timer above
    # stays the answer for a leg that is merely lossy. Read these through
    # policy.evict_after_ms_for / evict_loss_pct_for, never directly: both clamp
    # out-of-range values toward evicting SOONER, so a typo cannot switch the
    # guard off.
    evict_after_ms: int = 120_000
    evict_loss_pct: float = 100.0
    # ADAPTIVE CAKE RATE (#41). #42 put a shaper on the bond and had to guess
    # its rate, because nothing set it from what the legs actually carry.
    # `True` computes and applies a rate from each carrying leg's own
    # `rx_bps`/`tx_bps` (see shaper.py); `False` is #42's original behaviour
    # unchanged - cake stays wherever `uci`/the operator left it, and this
    # agent never touches its bandwidth.
    #
    # DEFAULT ON, same direction as bufferbloat_spread_ratio and
    # probation_after_ms when this session shipped them: a hardcoded rate is
    # already known-wrong everywhere except wherever it was measured (#41's
    # own "Why"), so the safer default is the one that adapts, not the one
    # frozen at a number nobody re-tuned for this trip. An operator who wants
    # a fixed rate sets this to false in the same file they already edit for
    # every other bond knob - this never writes uci, so their `sqm.pbz0`
    # values are exactly what a reboot falls back to either way.
    shaper_auto_rate: bool = True
    # What fraction of the estimated combined capacity to shape at.
    # Shaping AT capacity does nothing (#41's own point) - cake never sees a
    # queue to manage if the rate matches what the legs can move exactly, so
    # this must sit below 1.0 to do anything at all. 0.85 leaves headroom for
    # the estimate being a peak-hold lagging a genuine further improvement,
    # without giving away so much that the bond is capped well under what it
    # can carry. Reasoned, not measured against an incident - there is no
    # equivalent live episode to replay the way bufferbloat_spread_ratio's
    # 1.5 was tuned.
    shaper_capacity_fraction: float = 0.85
    # FLOORS, so a bond with no throughput history yet - just booted, still
    # idle - is not shaped down to the peak-hold's starting point of zero.
    # Deliberately conservative rather than measured: roughly a weak single
    # cellular leg's worst realistic floor, so the very first burst after a
    # cold start is still shaped rather than left to queue unmanaged, and low
    # enough that a genuinely poor link is not shaped as if it were healthy.
    # Both are IN KBIT, matching sqm's own uci units, and rise at once as
    # soon as any leg proves more.
    shaper_min_download_kbit: float = 1000.0
    shaper_min_upload_kbit: float = 500.0
    # DEBOUNCE: how far the estimated rate must move, as a percentage of the
    # last-applied one, before it is worth changing again. A shaper whose
    # rate moves on every tick's throughput noise is its own source of
    # latency, the same reason weight_quantum rounds path weights instead of
    # installing every EWMA wobble as a new route. Applied live via
    # `tc qdisc change`, not a config rewrite, so this bounds churn rather
    # than a real cost - see agent.py's _update_bond_shaper_rate.
    shaper_reapply_hysteresis_pct: float = 20.0
    # How fast a leg's capacity estimate falls toward what it carries, and only
    # while its round trip shows a queue (#756) - see shaper.py's own module
    # docstring. Idle time lowers nothing. Reasoned rather than measured.
    #
    # ZERO OR NEGATIVE DISABLES THE DECAY, i.e. the estimate always reads as
    # this pass's observed throughput with no memory of anything higher - the
    # least adaptive-in-the-generous-direction setting, same rule every other
    # knob in this file follows.
    shaper_capacity_decay_s: float = 30.0
    # Hold an upload back only while it makes the first hop slow (upload_hold.py).
    # Needs no cake, and stays out of the way when cake is on the bond.
    upload_hold: bool = False
    # THE ROUTER'S OWN RESOLVER, restarted whenever the default route MOVES
    # (#21). On 2026-08-02 installing `default dev pbz0` on the travel router killed the
    # router's DNS outright while the tunnel underneath it was perfectly
    # healthy - nextdns's DoH upstreams were still bound to the old egress
    # address. net.ResolverKicker carries the full incident.
    #
    # A PATH, not a service name: that is what OpenWrt gives you, and pointing
    # this at /etc/init.d/dnsmasq - or at nothing - has to be a config change
    # rather than a code change, because this agent also runs on boxes that are
    # not that router. AN EMPTY STRING DISABLES THE KICK ENTIRELY; a path that
    # simply is not there is announced once and then ignored.
    resolver_kick_service: str = "/etc/init.d/nextdns"
    # Floor between two kicks, in seconds. A restart is itself a brief DNS
    # outage and the control loop runs about twice a second, so a flapping bond
    # must not be able to turn this into a permanent one. 10 s caps it at six
    # restarts a minute in the worst case. Zero means every flip kicks - to
    # turn the mechanism off, empty the service path above rather than this.
    resolver_kick_min_interval_s: float = 10.0
    # The resolver watchdog's upstream probe: a real query through the client's
    # own local listener (the dnsmasq upstream), once a minute. The client wedged
    # three times on 2026-12-21 with its process up and port 53 answering, which
    # no other check saw. An empty name turns the probe off. See
    # net.resolver_query_answers.
    resolver_probe_port: int = 5342
    resolver_probe_name: str = "example.com"
    # Which datapath carries traffic. See Datapath. Default keeps the kernel
    # ECMP behaviour, so enabling the per-packet transport is a deliberate act.
    datapath: Datapath = Datapath.ROUTE
    # Loopback port the per-packet transport listens on. WireGuard's peer
    # endpoint is pointed here when datapath = packet.
    transport_port: int = 51830
    # The ONE public port at home that the transport sprays every leg to.
    #
    # Route mode deliberately gives each leg a DIFFERENT home port (_assign_ports
    # round-robins home.ports) so the per-tunnel fwmark/table scheme has distinct
    # endpoints to pin. Packet mode is the opposite: there is a single home
    # transport listening on a single port, so every leg must aim at the same
    # one. Leaving legs on their round-robin ports sends two of three sprays to
    # ports that reach the wg server instead, which discards them as malformed -
    # a silent 2/3 packet loss that looks like a flaky uplink.
    #
    # None = fall back to each path's own port (route-mode behaviour).
    home_port: int | None = None
    # How long the reassembler holds a gap open before delivering past it, in
    # ms. Sized to the SLOWEST link's RTT plus headroom: a VPN leg at ~200ms
    # and a hotspot at ~60ms means a packet can legitimately arrive 140ms
    # after its successor, and delivering past it too early forces a needless
    # retransmit. start_transport read this field before it existed - the
    # single reason packet mode crashed on start (pyright flagged it all along).
    reorder_deadline_ms: int = 250
    # THE CEILING adaptive recovery may widen reorder_deadline_ms to under
    # sustained loss or RTT pressure (#62) - a Starlink spike can outrun the
    # fixed windows above, and this bounds how far the bond may chase it.
    # None computes a default from reorder_deadline_ms itself; see
    # transport.py's ADAPT_MAX_DEADLINE_MULTIPLIER. A healthy bond never
    # reaches this value at all - it only matters once evidence says the
    # baseline window is too short for what the path is doing right now.
    max_reorder_deadline_ms: int | None = None
    # The largest tunnel packet the receiver hands up on arrival, without waiting
    # for older ones on a slower leg. Same size as duplicate_max_bytes, for the
    # same traffic. 0 holds every packet, as before.
    overtake_max_bytes: int = 250
    # #648. With exactly one leg carrying, a gap is a loss rather than a slow
    # leg, so the receiver may hand every packet up as it arrives and keep only
    # a marker where it was. Off unless written: the tunnel inside takes
    # packets out of order while this is on.
    deliver_at_once_on_one_leg: bool = False
    # When nothing at all has come back for this long, although packets went out and
    # the legs were asked, the Go engine lets the next reserve tier carry without
    # waiting for the agent (PACKET_LINK_STALE_S, 6 s). Longer on a slow leg. Until
    # then the reserve costs no data. 0 leaves the takeover to the agent.
    takeover_after_ms: int = 500
    # The MAC addresses of devices whose packets go first inside the bond, in both
    # directions: on the quickest leg, before what waits at home, and without waiting
    # for older ones, whatever their size. Together at most first_max_kbps. Above it
    # they are treated like any other device's.
    first_devices: list[str] = field(default_factory=list)
    first_max_kbps: int = 2000
    # Home-side transport roams each link's reply target to the last source it
    # heard from, so replies follow whichever ISP delivered last with zero
    # routing churn. Travel side keeps fixed remotes (it dials out), so this is
    # off there and on at home. Harmless in route mode.
    transport_roam: bool = False
    # Which adapter behind the datapath seam (datapath_port.py, #376) carries
    # packet mode: "python", the default, or "go", which runs zippie-datapath as
    # a child process and falls back to Python when it keeps failing (see
    # DECISIONS.md D38). Validated at load, like auth_level. Unused in route
    # mode.
    datapath_impl: str = "python"
    # The Go engine and the default route stay when the agent restarts, and the
    # next agent takes them over (#806). OFF until zippie.init on the router ends
    # the engine at a stop, and until it is read there that procd ends only the
    # agent's own process: see docs/setup-reference.md.
    engine_outlives_agent: bool = False
    # HEADER MAC (auth.py, #2172). Which rung of the rollout ladder this end
    # stands on, the file holding the shared secret, and the bond id both ends
    # put on the wire.
    #
    # "off" IS THE DEFAULT AND CHANGES NOTHING. A router that does not set
    # these emits and accepts exactly the bytes it always has, which is what
    # makes deploying this build safe while the home end is still on its own
    # old rung.
    #
    # WIRED END TO END ON PURPOSE. Transport has accepted a classifier
    # argument since it was written and nothing passed one, so no zippie.toml
    # key could reach it (#50). A security control that stops at PolicyConfig
    # is a control nobody can turn on, so these three are read by config.py and
    # passed by agent.start_transport, and a test asserts that they are.
    auth_level: str = "off"
    auth_key_file: str = ""
    auth_peer_id: int = 1
    # Classifier knobs. Held as scalars rather than a ClassifierConfig so that
    # models.py stays free of a classify -> datapath import chain; agent.py
    # assembles the real ClassifierConfig from these.
    #
    # These exist because they were UNREACHABLE. Transport has accepted a
    # `classifier` argument since it was written and the agent never passed
    # one, so the classifier always ran on constructor defaults and #22 called
    # "turn duplication off and measure" a cheap experiment when it required
    # editing a file on a live router (#50).
    #
    # Defaults deliberately equal ClassifierConfig's own, so wiring this
    # changes no behaviour on any router that does not ask for it.
    duplicate_enabled: bool = True
    duplicate_max_bytes: int = 250
    duplicate_all: bool = False
    # HOW MANY LEGS A DUPLICATED PACKET IS COPIED ONTO (#51). A scheduler knob,
    # not a classifier one - the classifier decides WHETHER to duplicate, the
    # scheduler decides where the copies go - so it is passed to Transport on
    # its own rather than folded into ClassifierConfig.
    #
    # Values below 2 are clamped by the scheduler rather than rejected here.
    # Same reason as bufferbloat_shed_ratio above: a knob an operator may have
    # to reach for on a router in a car, over a phone hotspot, must never be
    # able to stop the agent from starting. Default matches
    # datapath.DEFAULT_DUPLICATE_FANOUT; test_duplicate_fanout_is_bounded pins
    # them together so the two cannot drift.
    duplicate_fanout: int = 2
    adaptive_duplicate_loss_pct: float = 10.0

    # BOND STANDDOWN (#124). "A bond with one dying leg beats an idle
    # healthy WAN, and takes the LAN with it" - the travel router 2026-08-11, the
    # ethernet leg dropped, the bond carried on alone on the hotspot at
    # 661ms, and kept the metric-1 default while a healthy physical WAN sat
    # unused underneath it at metric 20. `on_all_paths_down` did not fire -
    # correctly, by its own definition: one leg was still alive, just badly.
    #
    # So this is a SEPARATE, absolute floor on the CARRYING SET's own
    # quality, not on any one leg's own bar. `failover_rtt_ms` already
    # answers "did an individual leg fail its own threshold", and an
    # operator may have raised that threshold deliberately to tolerate a
    # legitimately slow cellular leg - a bond of merely-DEGRADED legs is the
    # ordinary, on-the-road case #81 protects, and must keep carrying
    # normally. This fires only when even the BEST currently-alive leg is
    # bad enough that a plain, unbonded WAN is presumed better - see
    # BondAgent._install_default_route and BondStanddown.
    #
    # THE NUMBER IS rtt_tail_ms, DELIBERATELY, not loss_pct and not the
    # smoothed RTT that classify_state uses for PathState. loss_pct is only
    # ever 0.0 or 100.0 on the packet datapath today (#115), so a threshold
    # on it can never be crossed by a real reading. The smoothed RTT is
    # exactly the number #81 already proved hides a bufferbloated leg
    # (test_the_mean_hides_the_tail: a leg averaging 162ms with a 1297ms tail
    # classifies comfortably below `failover_rtt_ms`), which is the likely
    # reason the travel router's sole leg never reached PathState.DOWN despite 661ms. The
    # tail is a peak-hold that rises instantly and decays slowly
    # (`rtt_tail_decay`), so it is the one number that cannot hide a leg this
    # bad - the same reason #81's shedding is keyed on it.
    #
    # #107's phantom-RTT defect (a dropped keepalive reads as a ~500ms
    # spike that decays over a handful of passes) is NOT deployed to the travel router,
    # so a single probe pass cannot be trusted on its own either -
    # `standdown_enter_after_s` below is what tells a genuine, sustained
    # problem apart from one isolated spike.
    #
    # ZERO OR NEGATIVE DISABLES THE MECHANISM ENTIRELY, the same shape as
    # `bufferbloat_shed_ratio`: a knob reached for on a router in a car must
    # degrade toward LESS aggressive, never toward a bond that can never
    # keep its own route.
    standdown_rtt_ms: float = 500.0
    # How many consecutive seconds the carrying set's BEST leg must stay
    # above standdown_rtt_ms before the route is actually withdrawn. Long
    # enough that one phantom RTT spike (#107 - a single dropped keepalive,
    # ~500ms, decaying at rtt_tail_decay=0.9 per pass) cannot flip the
    # default route by itself; short enough that the LAN is not left behind
    # a dying leg for long. At the default 500ms probe interval this is
    # about 10 probe passes.
    standdown_enter_after_s: float = 5.0
    # How many consecutive seconds the carrying set's best leg must stay
    # BELOW standdown_rtt_ms * recovery_margin - the SAME asymmetric margin
    # policy.update_shed_state already uses for #81's rejoin bar - before
    # the bond re-takes the default route. Deliberately much longer than
    # standdown_enter_after_s: standing aside for a healthy WAN should be
    # prompt, but flapping the default route back and forth is its own
    # outage (#124, and the same shape as #81's shed/rejoin margins) - so
    # climbing back in has to be earned, the same way join_streak_min and
    # weight_rise_window_passes already make recovery earn its way back
    # while degradation is believed at once.
    standdown_recover_after_s: float = 30.0
    # Cold-start Android HTTP connectivity probe (#18). While zero legs are
    # carrying, answer http://connectivitycheck.gstatic.com/generate_204
    # locally with 204 so Android stays in PARTIAL_CONNECTIVITY instead of
    # marking the SSID NO_INTERNET and dropping Wi-Fi before the companion app
    # can announce its leg. Disarms automatically once any leg carries.
    bootstrap_connectivity_probe: bool = True


@dataclass(frozen=True)
class LanEndpoint:
    """A home address reachable only from inside one particular network.

    At home the travel router's WAN sits on the house LAN, while `endpoint`
    names the house's own PUBLIC address. That is a NAT hairpin the edge does
    not implement, so a leg dialling it never handshakes (#204: rx=0,
    loss=100%, never_handshaked). Pairing the network with the home server's
    LAN address lets that one leg dial around the hairpin.

    Applied ONLY when a leg's own address falls inside `network`. This is a
    travel router: hardcoding the LAN address would be wrong the moment eth0
    is plugged into hotel ethernet, so the pairing has to identify the site
    rather than be toggled for it.
    """

    network: str
    address: str
    # The LAN-side port, which is NOT the public one. `home_port` names the
    # port the edge router FORWARDS; inside the house that forward does not
    # apply, so the leg must dial the port the home transport actually binds.
    # Verified on the home server 2026-08-21: public 51902 is forwarded to
    # 51931, and nothing listens on 51902 internally. Defaults to the leg's
    # existing port when unset, which is right when no forward is involved.
    port: int | None = None


@dataclass
class HomeConfig:
    endpoint: str
    ports: list[int] = field(default_factory=lambda: [51820, 51821, 51822, 51823])
    server_public_key: str = ""
    address_cidr: str = "10.66.0.2/32"
    # The far end of the tunnel itself. Probing THIS rather than the public
    # endpoint is one hop inside the tunnel: it proves the tunnel carries
    # traffic without depending on the home side's own internet routing, and it
    # cannot be confused by the endpoint being reachable via a different link.
    tunnel_ip: str = "10.66.0.1"
    dns: list[str] = field(default_factory=lambda: ["1.1.1.1", "9.9.9.9"])
    allowed_ips: list[str] = field(default_factory=lambda: ["0.0.0.0/0", "::/0"])
    persistent_keepalive: int = 15
    # Per-site LAN addresses for home, used only from inside the matching
    # network. Empty everywhere except the site that needs it (#258).
    lan_endpoints: list[LanEndpoint] = field(default_factory=list)


@dataclass
class AgentConfig:
    home: HomeConfig
    policy: PolicyConfig
    paths: list[PathConfig]
    private_key: str = ""
    public_key: str = ""
    state_dir: str = "/var/lib/zippie"
    run_dir: str = "/run/zippie"
    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = 8787
    dashboard_tls_port: int | None = None
    dashboard_tls_cert: str = ""
    dashboard_tls_key: str = ""
    dashboard_client_ca: str = ""
    dashboard_device_records: str = ""
    table_base: int = 100
    fwmark_base: int = 0x6400
    interface_prefix: str = "pb"
    management_uplinks: tuple[str, ...] = ()


@dataclass
class PathRuntime:
    name: str
    config: PathConfig
    interface: str | None = None
    isp_name: str | None = None
    # This leg's OWN address on that interface. Evidence of WHICH network it
    # is attached to, which is how a site-specific home address is chosen
    # without a per-trip toggle (#258).
    local_ip: str | None = None
    wg_iface: str | None = None
    port: int | None = None
    state: PathState = PathState.DOWN
    rtt_ms: float | None = None
    # Smoothed RTT, used ONLY for deriving the routing weight. rtt_ms stays raw
    # so the console and classify_state still see reality. Weighting off the
    # raw value made a jittery-but-healthy link swing its weight ~5x between
    # consecutive 500 ms probes, and in route mode every weight change
    # re-hashes flows.
    rtt_ewma_ms: float | None = None
    # Loss needs independent confirmation because a short keepalive window
    # quantizes ordinary loss into readings that jump across the policy line.
    # The streaks and active verdict belong to this leg, like RTT smoothing.
    loss_degraded: bool = False
    loss_bad_streak: int = 0
    loss_good_streak: int = 0
    # TAIL latency: a peak-hold that decays. Deliberately NOT another average.
    #
    # rtt_ewma_ms exists to suppress variance, and that is right for weighting -
    # but bufferbloat IS variance, so the smoothed value is exactly the number
    # that cannot see it. Measured on the travel router 2026-08-09: an ethernet leg spiking to
    # 524 ms held a 159 ms EWMA and classified UP, beside a 55 ms leg, and kept
    # carrying while retransmits tripled (#81).
    #
    # A transport that reassembles in order is hurt by the WORST recent latency
    # on a leg, not the typical one - a packet striped onto a path that takes
    # 500 ms holds up everything behind it. So this rises instantly to a spike
    # and falls back slowly, and it is what leg-shedding compares.
    rtt_tail_ms: float | None = None
    # Whether this leg is currently held out of the bond for latency alone.
    # Carried as state because shedding is HYSTERETIC: the bar to come back is
    # not the bar to be dropped. Without it the tail decays smoothly across a
    # single threshold and the leg flips in and out every couple of probes,
    # which is worse than never shedding it - every membership change re-hashes
    # client flows. Same reasoning as classify_state's `previous` argument.
    shed_for_latency: bool = False
    # Which keepalive answer `rtt_ms` came from. None when the datapath does not
    # number them, as route mode's ping does not, and then every pass is a
    # measurement of its own.
    rtt_probe_id: int | None = None
    # The evidence for shedding (#697): the last answer judged, and how many
    # control passes ago each slow one arrived. policy._note_slow_probes writes both.
    judged_probe_id: int | None = None
    slow_probe_ages: list[int] = field(default_factory=list)
    # HAS THIS LEG EVER BEEN ANSWERED, ONCE, SINCE THE AGENT STARTED.
    #
    # Sticky on purpose. `rtt_ms` is the CURRENT measurement and goes back to
    # None the moment a leg stops replying, so it cannot distinguish "answered
    # a thousand times and just went quiet" from "has never been answered in
    # its life". Those two want opposite fixes - the first is a network
    # problem, the second is a configuration problem - and only the second is
    # worth waking someone for.
    has_ever_answered: bool = False
    # Transmitting into a void: bytes have gone out, none have ever come back,
    # and no keepalive has ever been answered.
    #
    # Derived rather than measured, and held here so `status_dict` can stay a
    # pure reporter instead of recomputing it per poll. Found live on the travel router
    # 2026-08-17: an ethernet leg sat at 403618 bytes out, 0 in, loss 100%, for
    # nine hours reading `degraded` - the same word used for a leg that works
    # and got worse. It had never worked at all.
    never_handshaked: bool = False
    # CONSECUTIVE control-loop passes this leg has been held out of the bond
    # by the anti-flap gate (agent._gate_flapped_paths) while it has NEVER
    # once been answered (#26). Deliberately a separate counter from the
    # gate's own `join_streak`, which the gate resets to zero on every pass
    # this leg reads DOWN - a leg that has genuinely never been answered
    # oscillates between DOWN and DEGRADED precisely because nothing ever
    # round-trips to hold a state steady, so `join_streak` can sit at a low
    # number for an entire session without ever crossing its own threshold.
    # This counter does not reset on that oscillation, so it is the number
    # that actually bounds how long "no reply YET" is allowed to keep saying
    # "yet". Reset only when the leg is finally answered or the gate lets it
    # go.
    no_reply_probes: int = 0
    # Wall-clock ms (time.time()*1000) of the first pass this session that
    # counted toward no_reply_probes above. Held so the console can report
    # elapsed time once the bound trips, rather than a bare pass count that
    # means nothing without knowing the probe interval.
    no_reply_since_ms: int | None = None
    # TRUE exactly while `last_error` currently holds a message
    # `_gate_flapped_paths` itself wrote (either wording - "healthy, held out
    # of bond until proven" or the no-reply variant), so the re-admission
    # branch can clear it on OWNERSHIP rather than by matching the message's
    # text (#26 regression). A live leg sat "no reply yet - nothing is
    # answering at this leg's address" for the rest of the process's life
    # after it started carrying real traffic (473 MB), because the clear only
    # matched the substring "held out of bond" - present in the healthy
    # wording, absent from the no-reply one. Two messages written in one
    # place and cleared by matching one of their literals breaks again the
    # moment a third is added or one is reworded; tracking who wrote the
    # field does not.
    held_out_message_active: bool = False
    # WALL-CLOCK MS THE CURRENT HOLD BEGAN, or None when this leg is not
    # being held out by the anti-flap gate at all (#61).
    #
    # DELIBERATELY NOT CLEARED BY A FAILED PASS, which is the whole point.
    # `join_streak` is the evidence counter and a failed pass debits it; this
    # is the elapsed time the leg has spent excluded, and a leg behind a lossy
    # uplink fails passes constantly. Restarting the clock on each one would
    # reproduce the defect this field exists to bound, one layer up: the leg
    # would never reach the bound for the same reason it never reached the
    # streak. Cleared only when the hold genuinely ends - the leg is
    # re-admitted, released by the all-legs valve, or was never gated.
    held_out_since_ms: int | None = None
    # TRUE while this leg is carrying a PROBATION share: a real but minimal
    # slice granted because the hold above hit `probation_after_ms`, not
    # because the leg finished its streak (#61).
    #
    # Published rather than inferred from "weight is small". A floor-weight
    # leg and a leg whose measurements merely earned a floor weight are
    # indistinguishable from the number alone, and they mean opposite things:
    # one is still being judged, the other has been judged.
    on_probation: bool = False
    # DEAD-LEG EVICTION. `evicted` is True from the moment the leg has read
    # total loss for the eviction window until it earns readmission on the
    # proving ladder; the probation timer cannot clear it. `evicted_since_ms`
    # dates the eviction; `dead_since_ms` is the start of the current unbroken
    # run of total loss (None while the leg is answering).
    evicted: bool = False
    evicted_since_ms: int | None = None
    dead_since_ms: int | None = None
    # THE LAST LEG (#781). True on a pass where this leg is DOWN for loss, still
    # answers probes, and carries because nothing else can. `state` stays DOWN, since
    # the tier gate must still bring a reserve in; readers see `shown_state`.
    last_leg: bool = False
    # When the newest answered probe was first seen, on the agent's clock.
    answered_at_ms: int | None = None
    # Wall clock and transport totals for this hold only.
    hold_sample: tuple[int, int, int, str] | None = None
    hold_reply: int | None = None
    hold_progress: int = 0
    # HOW MANY PASSES AGO each recent weight RISE happened, one entry per rise,
    # dropped once it ages past policy.weight_rise_window_passes. The list IS the
    # rolling window: its length is the budget spent, and ageing it one step per
    # probe pass is what makes the window roll rather than tumble.
    #
    # Held as ages rather than as timestamps or absolute pass numbers so it needs
    # no clock and no counter, and so it cannot drift against a probe interval
    # that changes underneath it.
    weight_rise_ages: list[int] = field(default_factory=list)
    # The weight this leg was carrying when the budget was last advanced.
    #
    # This is what makes the budget a per-PASS quantity rather than a per-CALL
    # one. policy.effective_weight is called more than once per pass in places
    # (both event-driven withdraw paths call recompute outside the loop), so a
    # limiter that debited itself from inside that function would drain at a rate
    # set by call count instead of by time - the identical mistake
    # update_rtt_ewma's docstring exists to record. So effective_weight only
    # READS this window, and update_weight_budget is the only writer.
    weight_at_last_pass: int = 0
    loss_pct: float = 100.0
    tx_bytes: int = 0
    rx_bytes: int = 0
    # Rates derived from the wg interface counters (zippie.counters). None
    # means "not measured yet" - first sample, or the tick after a failover
    # reset the counter. Deliberately NOT 0: the console showed a hard 0 bps
    # for months because unknown and idle were rendered the same way.
    tx_bps: float | None = None
    rx_bps: float | None = None
    effective_weight: int = 0
    last_ok_ms: int = 0
    last_error: str | None = None
    # WHY this leg could not bind to an interface, owned by match_interfaces
    # and rewritten every tick. Separate from last_error on purpose.
    #
    # These answer different questions. `last_error` is whatever the console
    # should show right now; `bind_error` is specifically the binding verdict.
    # Keeping one field for both is what produced #45: match_interfaces worked
    # out "another leg already relays through this phone", the probe overwrote
    # it with "no interface matched" on the same tick, and an operator went
    # looking at radios for a config collision.
    #
    # The overwrite could not simply be removed, because it was itself a fix -
    # a leg that lost its interface used to keep whatever message it was
    # carrying, including "healthy, held out of bond until proven", which then
    # described a state that had stopped being true. Two fields keep both
    # properties: the reason is specific AND it cannot go stale, because
    # match_interfaces rewrites it before every probe.
    bind_error: str | None = None
    # Live uplinks this leg's PATTERN also matched but did not take, and which
    # no other leg claimed either (#212).
    #
    # `interface = "apcli*"` matches BOTH station radios on this platform.
    # _match_by_interface takes cands[0] and drops the rest on the floor, so a
    # phone hotspot on 2.4 GHz beside the upstream AP on 5 GHz produced one leg and
    # one uplink that was working, usable, and absent from every surface - not
    # down, not degraded, just gone. A link that is working and invisible is
    # the worst shape a bond can be in, because nothing prompts anyone to look.
    #
    # Deliberately NOT bind_error: that field is this leg's own binding verdict
    # and this leg bound fine. This is a fact about a DIFFERENT link.
    shadowed_interfaces: list[str] = field(default_factory=list)
    ssid: str | None = None
    # THE LIVE, COMPUTED DISPLAY NAME for a repeater leg - "Wi-Fi Repeater -
    # the upstream AP" - owned entirely by agent.apply_auto_labels and re-derived every
    # tick from whatever `ssid` iwinfo reports right now (#153).
    #
    # Deliberately NOT written into config.label. That field already has an
    # owner - apply_leg_overrides, which restores it to the zippie.toml value
    # every tick an operator override is absent - and writing an automatic
    # label there would fight that restore exactly the way an announced
    # leg's name once fought legs.json (#80): one writer sets it, the other
    # puts it back, forever, once a tick. A second field sidesteps the fight
    # entirely rather than teaching the override machinery about a third
    # source of truth.
    #
    # None whenever there is nothing to show automatically - not a station
    # radio, not currently associated, or an operator has typed their own
    # label in legs.json - so `to_dict` falls back to `config.label` (the
    # override, or the configured default) exactly as it did before this
    # field existed.
    auto_label: str | None = None
    # THE LIVE, COMPUTED cost class for a repeater leg (#25) - owned entirely
    # by agent.apply_auto_cost_class and re-derived every tick from whatever
    # `ssid` iwinfo reports right now, exactly the same shape as auto_label
    # above and for the same reason: config.cost_class already has an owner
    # (apply_leg_overrides, restoring the zippie.toml value every tick an
    # operator override is absent), and a second writer racing it there is
    # #80's bug again. A second field sidesteps the fight.
    #
    # None whenever there is nothing to derive - not a station radio, not
    # currently associated, the live SSID is not in this leg's
    # `config.free_ssids`, or an operator has typed their own `cost_class` in
    # legs.json. Read through `effective_cost_class`, never directly: that is
    # what keeps every cost-ranking and accounting call site correct without
    # each one re-deriving the same precedence.
    auto_cost_class: CostClass | None = None
    # Usage estimate (GB) for the CURRENT billing period; loaded from state /
    # counters. It used to be "since the counter was first written", because
    # nothing ever rolled it over - and since over_soft_limit feeds the cost
    # ranking, a leg that crossed its cap was demoted for good.
    usage_gb: float = 0.0
    over_soft_limit: bool = False
    # WHICH period the number above covers (ISO date of its first day), and
    # what the one before it totalled. Empty/zero until the store has
    # established a period for this leg. Published rather than left in
    # usage.json because "why was this leg demoted last month" needs an answer
    # that outlives the counter being zeroed.
    usage_period_start: str = ""
    previous_usage_gb: float = 0.0

    @property
    def effective_cost_class(self) -> CostClass:
        """The cost class every policy and accounting call site must use.

        `auto_cost_class` - derived every tick from the live SSID against this
        leg's own `config.free_ssids` - outranks the static config value the
        same way `auto_label` outranks `config.label`, and for the same
        reason: the radio's real cost is a property of what it is joined to
        right now, not of the file the agent booted with (#25). None means
        nothing was derived (or an operator override already won), so the
        configured/overridden value passes straight through unchanged.
        """
        return self.auto_cost_class or self.config.cost_class

    @property
    def shown_state(self) -> PathState:
        """The state for a reader: a last leg that carries is degraded, not down."""
        return PathState.DEGRADED if self.last_leg and self.effective_weight else self.state

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "interface": self.interface,
            "isp_name": self.isp_name,
            "wg_iface": self.wg_iface,
            "port": self.port,
            "address": self.config.address_cidr,
            "state": self.shown_state.value,
            "rtt_ms": self.rtt_ms,
            # The tail and the shed verdict travel WITH the raw RTT, because a
            # leg held out for latency reads as an ordinary healthy row without
            # them - rtt_ms is a single sample and state says UP. That is the
            # shape of #67 all over again: a leg leaves the bond and nothing
            # anywhere says why (#81).
            "rtt_tail_ms": self.rtt_tail_ms,
            "shed_for_latency": self.shed_for_latency,
            "loss_pct": self.loss_pct,
            "tx_bytes": self.tx_bytes,
            "rx_bytes": self.rx_bytes,
            "tx_bps": self.tx_bps,
            "rx_bps": self.rx_bps,
            "effective_weight": self.effective_weight,
            # HOW MUCH OF THE RISE BUDGET IS SPENT, published for the same reason
            # rtt_tail_ms and shed_for_latency are: a weight that is deliberately
            # being held looks exactly like a weight with nothing to say. At the
            # cap, this leg's weight is pinned until the window rolls.
            "weight_rises_in_window": len(self.weight_rise_ages),
            # A SMALL WEIGHT AND A PROBATION WEIGHT LOOK IDENTICAL as numbers
            # and mean opposite things - one is a measurement, the other is a
            # leg still being judged (#61). Published for the same reason
            # weight_rises_in_window is: a weight that is deliberately being
            # held reads as a weight with nothing to say.
            "on_probation": self.on_probation,
            "evicted": self.evicted,
            "evicted_since_ms": self.evicted_since_ms,
            "config_weight": self.config.weight,
            # auto_label wins over the configured/overridden label -
            # see its own docstring on why it is a separate field - but only
            # when it has something to say; None falls straight through to
            # the label that was already correct here (#153).
            "label": self.auto_label or self.config.label or self.config.name,
            "tier": self.config.tier,
            "priority": self.config.priority,
            "cost_class": self.effective_cost_class.value,
            # DERIVED, NOT TYPED - distinguishable from the config/override
            # value the same way "overridden" already exposes a legs.json
            # override elsewhere (#25 acceptance: the operator can tell which
            # one they are looking at).
            "cost_class_auto": self.auto_cost_class is not None,
            "monthly_cap_gb": self.config.monthly_cap_gb,
            # The deliberate ceiling, so a dashboard can say "capped at 500
            # kbit/s" instead of leaving a slow leg looking broken.
            "max_kbps": self.config.max_kbps,
            # What the line IS, beside what it is doing. See PathConfig.carrier.
            "carrier": self.config.carrier,
            "plan_name": self.config.plan_name,
            "plan_type": self.config.plan_type,
            "billing_day": self.config.billing_day,
            "expected_kbps": self.config.expected_kbps,
            "usage_gb": round(self.usage_gb, 3),
            "usage_period_start": self.usage_period_start,
            "previous_period_usage_gb": round(self.previous_usage_gb, 3),
            "over_soft_limit": self.over_soft_limit,
            "ssid": self.ssid,
            "last_error": self.last_error,
        }


@dataclass
class BondStatus:
    mode: str
    primary: str | None
    active_paths: list[str]
    paths: list[dict[str, Any]]
    uptime_s: float
    version: str
