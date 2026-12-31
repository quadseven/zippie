from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import re
import secrets
import signal
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from zippie import (
    __version__,
    bootstrap_probe,
    build,
    console,
    isp,
    leg_verdict,
    net,
    policy,
    shaper,
    status_doc,
    telemetry,
    upload_queue,
    wifi,
    # Re-exported: tests patch station_info as agent.wifi_uci, and the roster's
    # real host adapter reads that same module at call time.
    wifi_uci,  # noqa: F401
)
from zippie.bearer_rollback import BearerRollback
from zippie.config import load_config
from zippie.counters import (
    DEFAULT_SERIES_MAX_RESPONSE_POINTS,
    CounterSampler,
    SeriesStore,
)
from zippie.console import encode_json_body as encode_json_body
from zippie.device_keys import DeviceKeys, DeviceKeyStoreError
from zippie.dynamic import (
    RELAY_BRIDGE,
    RELAY_FILE,
    STANDBY_TIMEOUT_S,
    DynamicLeg,
    DynamicLegs,
    is_private_v4,
    relay_bindings,
)
from zippie.leg_verdict import PACKET_LINK_STALE_S
from zippie.models import (
    AgentConfig,
    CostClass,
    Datapath,
    PathRuntime,
    PathState,
    PolicyConfig,
)
from zippie.pairing import PairingRequests
from zippie.relay_wake import ClientActivity, RelayWaker, WakeLeg, wake_settings
from zippie.route_tunnels import RouteTunnels
from zippie.tunnel_lifecycle import (
    PacketTunnelResult,
    PacketTunnelSpec,
    TunnelLifecycle,
    TunnelPass,
    Withdrawal,
)
from zippie.status_doc import projected_idle_mb_per_day as projected_idle_mb_per_day
from zippie.store import HomeAddressStore, LegStore, PinnedRoutesStore, UsageStore
from zippie.leg_roster import DynamicChange, LegRoster
from zippie.phone_presence import PhonePresence
from zippie.uplink_repair import UplinkRepair
from zippie.usage_ledger import TransportLinkCounters, UsageLedger

log = logging.getLogger("zippie.agent")


def _install_dashboard_listeners(
    agent: BondAgent,
    handler: type[BaseHTTPRequestHandler],
) -> None:
    # Through the module attribute, so a test patches the console's own
    # listener functions in one place.
    http, https = console._open_dashboard_listeners(agent.config, handler)
    agent._http, agent._https = http, https
    try:
        console._serve_dashboard_listeners(agent.config.dashboard_host, http, https)
    except Exception:
        agent._http = None
        agent._https = None
        raise


# The single virtual interface packet mode presents to clients. Deliberately
# NOT interface_prefix + an index: it must never collide with the per-leg
# pb0..pbN tunnels route mode creates, so that switching datapath cannot
# leave one mode holding an interface the other believes it owns.
PACKET_IFACE = "pbz0"
# Loss classification runs once per probe pass. Twelve consecutive readings
# confirm either side of the degraded threshold without changing RTT policy.
LOSS_STATE_STREAK = 12
# The operator's shaper on the bond. `sqm-scripts` puts cake on PACKET_IFACE
# from the uci section named after it (see scripts/deploy-openwrt.sh, which
# creates that section once and never re-pins the rate). The agent restarts
# the service rather than running `tc` itself so the rate the operator tuned
# at the roadside is the one that lands, and it does so only from the place
# that CREATES the interface - see BondAgent._ensure_bond_shaped for why the
# boot order cannot be made to do this.
SQM_INIT_SCRIPT = "/etc/init.d/sqm"
SQM_UCI_ENABLED = f"sqm.{PACKET_IFACE}.enabled"
# Ceiling on the restart. It runs inline on the control loop, under the
# agent's lock, immediately after the bond interface appears - so a hung init
# script has to cost one tunnel bring-up rather than the whole agent, for the
# same reason RESOLVER_KICK_TIMEOUT_S exists in net.py. On expiry the bond is
# left up and unshaped, which is the state it was in before this ran.
SQM_RESTART_TIMEOUT_S = 15.0
SHAPER_CHECK_INTERVAL_S = 30.0
# A failed start is tried again (#763), with a pause that doubles up to this.
# A restart that hung costs the loop SQM_RESTART_TIMEOUT_S each time, so it goes
# straight to the longest pause.
SHAPER_RETRY_MAX_S = 600.0
# sqm-scripts' OWN naming convention for the ingress redirect - confirmed live
# on the travel router (2026-09-12, `ip -o link show`), not assumed: `tc`
# cannot shape ingress on a real interface directly, so sqm mirrors PACKET_
# IFACE's inbound traffic onto this virtual device and puts cake's DOWNLOAD-
# direction qdisc there. PACKET_IFACE's own root qdisc is upload. Both are
# `tc qdisc change ... cake bandwidth`-able in place, confirmed live the same
# day: the handle number is unchanged and every other cake parameter
# (besteffort, triple-isolate, ...) survives untouched - the bandwidth alone
# moves, with no drop in an already-carrying tunnel (#41).
PACKET_IFACE_INGRESS = f"ifb4{PACKET_IFACE}"
# THE ROUTE MUST BE EARNED WITH BULK, NOT WITH HELLO. On 2026-08-02 the
# handshake exchange alone was enough to take the LAN onto a tunnel that then
# never moved a full-size frame - while the same night every hop was proven
# to carry 1340-byte packets when actually asked to. The gate asks that
# question directly now (#704): the prover's large ping, judged by its own
# answer. The route waits for one answered large ping and is withdrawn after
# PACKET_PROVE_BULK_MISS_STREAK in a row go unanswered - an answered large
# ping is a full-size frame round-tripped through leg, home transport and
# reorder, and no volume of small traffic can stand in for it.
# The prover pings that generate the evidence, tunnel-inside, off the control
# loop. 1184 bytes of ICMP payload makes a 1212-byte inner packet - just under
# the pbz0 MTU (min leg 1280 - 17 header = 1263) so the reply is a genuinely
# bulk-sized frame without ever fragmenting.
PACKET_PROVE_INTERVAL_S = 5.0
PACKET_PROVE_BULK_PAYLOAD = 1184
# Unanswered large pings in a row that withdraw the route. When only the
# large ping dies, a round takes the 5 s interval, so three of them is the
# 15 s a failing tunnel took to lose the route under the old byte-count gate
# with no client traffic; when both pings go unanswered a round takes up to
# 9 s, so the same streak can take up to 27 s. One lost ping on a lossy link
# costs nothing.
PACKET_PROVE_BULK_MISS_STREAK = 3
# An answer only vouches for the tunnel while it is RECENT. The miss ladder
# above moves only while a prover is alive to record one, so a prover whose
# thread ended (an error outside the ping's own faults, which the narrowed
# except lets fail loud) or one that hangs leaves the last answer standing
# for ever. The gate therefore also wants the last answered large ping to
# sit inside this window. The age comes from time.monotonic(), not the wall
# clock: the router has no battery clock, and the time it first gets from
# the network can jump after a cold boot, which must not end a route.
# Sized so it never arrives before the streak does:
# with a round taking up to 9 s when nothing is answered, three misses take
# up to 27 s, and 40 s leaves that race a clear margin (review of b6986ea).
PACKET_PROVE_ANSWER_STALE_S = 40.0
# While the route is still to be earned and a leg can carry, the rounds follow each
# other this quickly. The proof takes four rounds, so at the interval above a start
# spent 15 to 20 seconds without a route over a good leg (#785). Bounded in rounds,
# because a tunnel that never answers must not cost a metered leg ten times the data.
PACKET_PROVE_HURRY_S = 0.5
PACKET_PROVE_HURRY_ROUNDS = 20
# While the route is earned, the miss streak is clean and the bond is idle -
# no client packet for idle_after_s (#701's clock) - the check paces itself
# at this instead of PACKET_PROVE_INTERVAL_S (#704): an idle bond on a
# metered leg must not pay the working pace's five times for a question
# nobody is riding behind. The very next wait goes back to the working
# interval at the first missed large ping or the first client byte, and the
# idle pace stays well inside PACKET_PROVE_ANSWER_STALE_S, so no answer
# goes stale for pace reasons.
PACKET_PROVE_IDLE_S = 15.0
# WireGuard sends its first handshake when the tunnel is created and tries again only
# after 5 seconds. Created before any leg can send, that first one is always lost. So
# after a start the tunnel waits for a carrying leg, but never longer than this.
PACKET_TUNNEL_HOLD_S = 10.0
# How long the default route of the agent before this one stays after a takeover of
# its engine, while the prover asks for the first answer (#806). Three misses at the
# hurry pace take about as long, so a tunnel that carries nothing loses it either way.
ROUTE_HOLD_S = 12.0
# The legs are asked at the takeover, and have this long to be heard.
ROUTE_HOLD_ASK_S = 3.0
# A stopping agent waits this long for a running uplink repair. The router's service
# manager kills what is still there after five seconds.
UPLINK_REPAIR_STOP_S = 3.0
# The most one prover round can add to the transport's client byte count: a
# small and a bulk ping, each out and back. Each is its payload (56 by default)
# plus 28 bytes of IP and ICMP header, padded by WireGuard to a multiple of 16:
# 84 to 96 and 1212 to 1216.
PACKET_PROVE_ROUND_BYTES = 2 * (96 + 1216)
# How long a resolved home address is trusted. The endpoint is dynamic DNS, so
# it can move; five minutes bounds how long the bond dials a dead address while
# keeping resolution far away from the per-packet path.
_HOME_IP_TTL_S = 300.0
_HOME_IP_FAIL_BACKOFF_INITIAL_S = 15.0
_HOME_IP_FAIL_BACKOFF_MAX_S = 300.0

# MUST EQUAL `REARM_WINDOW` in travel/gl-mt3000/watchdog.sh. The watchdog owns
# the budget; this agent only REPORTS it, and reporting it with a different
# window would produce a number that disagrees with the thing it describes.
# `test_watchdog_rearm_window_matches_the_shell_script` parses the script and
# pins them equal, because two hand-maintained copies of a constant in two
# languages is exactly the shape that drifts silently.
WATCHDOG_REARM_WINDOW_S = 86400.0


def _command_output(proc) -> str:
    """Both streams of a finished command, for a log line about its failure.

    An init script may say why on either stream, and the WARNING this feeds
    is read later from `logread` on a router nobody can reach - so it quotes
    whatever was said rather than guessing which stream it went to.
    """
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    text = " | ".join(t for t in (out, err) if t)
    return text or "no output"


def _egress_desc(hops: list | None) -> str:
    """Where the router's own packets leave, for one line of a log/kick reason.

    Names the DEVICE rather than the weights: a weight change is not what
    breaks a bound socket, a change of egress interface is.
    """
    if not hops:
        return "physical WAN (bonded route withdrawn)"
    return " + ".join(dev for dev, _weight in hops)


# Bytes a leg must have SENT before "nothing has come back" is evidence of
# anything. Roughly a couple of minutes of keepalives - long enough that a leg
# still completing its first handshake is never accused, short enough that a
# permanently misconfigured leg is named while somebody is still looking at it.
NEVER_HANDSHAKED_MIN_TX_BYTES = 4096

# How many consecutive anti-flap-gate passes a leg may sit at "no reply yet"
# before the console stops implying an answer is imminent (#26). The control
# loop runs on the order of a probe per second, so this is on the order of
# tens of seconds - long enough that a leg genuinely mid-handshake is never
# mislabeled, short enough that a reader is not staring at "yet" for a whole
# session, which is exactly what prompted this. NOT a drop timer: crossing it
# only changes what the message SAYS, never whether the leg keeps trying or
# keeps its slot - see BondAgent._held_out_message.
NO_REPLY_PLAIN_AFTER_PROBES = 20


def _now_ms() -> int:
    """Wall clock in milliseconds, for the anti-flap gate's own bounds.

    A NAMED SEAM, not a tidy-up. The probation bound (#61) is measured in
    wall-clock time - a hold that lasts 30 s must last 30 s at the active
    probe cadence, idle or not since #701 - and a test that drives six
    hundred simulated passes cannot wait five real minutes for it. Patching
    `time.time` itself would move the clock under `logging` too, which
    timestamps every record this gate emits.

    Wall clock rather than monotonic because the values it produces are
    PUBLISHED (`held_out_since_ms`, `no_reply_since_ms`) alongside
    `last_ok_ms`, which has always been wall clock, and a console comparing
    two of those must not be comparing two different epochs.
    """
    return int(time.time() * 1000)


def _elapsed_s(since_ms: int | None) -> float | None:
    """Seconds since a published wall-clock mark, or None if there is no mark.

    NONE IS NOT ZERO, and that is the only reason this is a function rather
    than a subtraction at each call site. "This leg is not waiting for
    anything" and "this leg has been waiting for no time at all" are different
    facts, and a console that renders them the same way is the shape of defect
    both of its callers exist to fix (#26, #61).
    """
    if since_ms is None:
        return None
    return round((_now_ms() - since_ms) / 1000.0, 1)


class BondStanddown:
    """ "A bond with one dying leg beats an idle healthy WAN, and takes the
    LAN with it" (#124). Decides whether the CARRYING SET, as a whole, is
    materially worse than the idle physical WAN sitting underneath it - a
    question `on_all_paths_down` never asks, because by its own definition it
    only fires once every leg is DOWN.

    MEASURED LIVE ON THE TRAVEL ROUTER 2026-08-11: the ethernet leg dropped, the bond
    carried on the hotspot alone at 661ms, and kept the metric-1 default while
    a healthy physical WAN sat unused at metric 20. One leg was still alive,
    so `on_all_paths_down` correctly did not fire - and nothing else was
    watching whether that surviving leg was any good.

    WHY rtt_tail_ms/rtt_ms, AND NOT loss_pct OR THE SMOOTHED RTT. loss_pct is
    only ever 0.0 or 100.0 on the packet datapath today (#115), so a threshold
    on it can never be crossed by a real reading - building on it would build
    on a number that cannot mean what this needs. The smoothed RTT
    (`rtt_ewma_ms`, what PathState is classified on) is exactly the number
    #81 already proved hides a bad leg: a bufferbloated leg can average well
    under `failover_rtt_ms` while its TAIL is catastrophic
    (test_the_mean_hides_the_tail, test_bufferbloat_leg_is_shed.py) - the
    right story for a leg that BOUNCES. A SUSTAINED bad leg is different and
    turned out to be the actual the travel router mechanism, found only by driving the real
    control pass (see BondAgent._carrying_best_tail_ms's own docstring): a
    constant-bad sample pushes classify_state to DOWN almost immediately, and
    packet mode's route decision does not require a leg to be alive at all -
    policy.packet_mode_legs never truly empties, and policy.packet_nexthop
    gates the route on raw delivery, decoupled from PathState. So a leg RTT
    alone has already marked DOWN can still be the only thing holding the
    route up, at exactly the moment update_rtt_tail has cleared its tail
    (#81 - "a recovered link re-earns its place from fresh evidence").
    _carrying_best_tail_ms falls back to that leg's raw rtt_ms for this one
    case, which is what actually catches the incident.

    WHY A SUSTAIN WINDOW, NOT A SINGLE READING. #107's phantom-RTT defect (a
    dropped keepalive reads as one ~500ms spike, decaying over a handful of
    passes at `rtt_tail_decay`) is not deployed to the travel router, so a single bad probe
    pass cannot be trusted either. `standdown_enter_after_s` requires the
    carrying set's BEST leg to stay above the floor for a sustained run of
    passes - long enough that an isolated phantom spike (which self-heals
    within a few passes as the tail decays) cannot flip the default route by
    itself, short enough that the LAN is not left behind a genuinely dying
    leg for long.

    HYSTERESIS ON THE WAY BACK, the same shape as #81's shed/rejoin margins
    (policy.update_shed_state): recovery needs the SAME `recovery_margin`
    fraction of clear air below the floor, sustained for
    `standdown_recover_after_s` - deliberately much longer than the entry
    window, because flapping the default route between the bond and the WAN
    is its own outage (#124's own framing) and climbing back in has to be
    earned the way join_streak_min and weight_rise_window_passes already make
    every other recovery in this file earn its way back.

    WHICH WAN THIS STANDS ASIDE FOR IS NEVER DECIDED HERE, deliberately. The
    caller (BondAgent._install_default_route) does not install any
    alternative - it simply withdraws zippie's own metric-1 route, and
    netifd's physical-WAN defaults, which already sit in the kernel's routing
    table underneath it (see net.ZIPPIE_ROUTE_METRIC), take over unassisted.
    That is correct even when the alternative rides the exact same physical
    interface as the dying bond leg, which is what the travel router's own incident was:
    apclix0 carried both the tunnelled hotspot leg and netifd's own
    untunnelled default at metric 20.
    """

    def __init__(
        self,
        cfg: PolicyConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cfg = cfg
        self._clock = clock
        self.standing_down = False
        self._bad_since: float | None = None
        self._good_since: float | None = None
        # Cumulative, surfaced in status.json - the only evidence off the
        # device that this fired at all, or that a bond is flapping in and
        # out of standdown hard enough to matter (same spirit as
        # net.ResolverKicker.kicks).
        self.standdowns = 0
        self.recoveries = 0
        # #202: passes where the latency rule WANTED to withdraw and was
        # refused because nothing sits underneath.
        self.holds = 0
        self._held_logged = False
        self.reason: str | None = None

    def _hold_sole_uplink(self, best_tail_ms: float | None) -> bool:
        """Refuse to stand down, because there is nothing to stand aside for.

        Split out of `evaluate` on Grug Elder's finding: adding this branch took
        that function from cyclomatic 13 to 16, over the cap. The decision it
        expresses is genuinely separate from the latency state machine, so it
        reads better here anyway.

        Any standdown already in effect is ENDED, not merely left alone: the
        route must come back if the fallback disappeared underneath an active
        standdown, which is the sole-uplink case arriving late rather than at
        the start.
        """
        if self.standing_down:
            self.standing_down = False
            self.recoveries += 1
        self._bad_since = None
        self.holds += 1
        self.reason = None
        # LOGGED ON THE TRANSITION, not every pass. The hold lasts as long as
        # the leg is slow and this runs once per control pass, so an
        # unconditional line would bury the event it reports. A counter alone is
        # not enough either: it must be polled to be noticed, whereas a log line
        # reaches logread and Datadog where this bond's history already lives.
        if not self._held_logged:
            self._held_logged = True
            log.warning(
                "NOT standing down at %.0fms: zippie is the only uplink, so "
                "there is nothing to stand aside for - a slow path beats no path",
                best_tail_ms if best_tail_ms is not None else -1.0,
            )
        return False

    def _release_hold(self) -> None:
        """Announce that a fallback is back, or the log shows a bond entering a
        state it never leaves."""
        if self._held_logged:
            self._held_logged = False
            log.info("standdown hold released: a fallback uplink is present again")

    def evaluate(
        self,
        best_tail_ms: float | None,
        *,
        fallback_exists: bool = True,
    ) -> bool:
        """Fold in one probe pass' evidence; return the (possibly just
        updated) verdict. `best_tail_ms` is the lowest rtt_tail_ms among legs
        currently round-tripping at all - see BondAgent._carrying_best_tail_ms.

        `fallback_exists` is whether any default route that is NOT ours is
        installed. FALSE MEANS NEVER STAND DOWN (#202). This class exists to
        step aside for a healthier WAN sitting underneath; with a phone relay as
        the only uplink there is nothing underneath, and stepping aside removes
        the household's last path because a WORKING leg was slow.

        Taken here rather than at the call site because the verdict and the
        state must not disagree. The first version of this fix guarded only the
        route withdrawal, and the agent then logged "NOT standing down" and
        "bond standing down" in the same pass while reporting standing_down=True
        with its route still installed.

        None means no carrying leg has a usable reading yet, and is NEVER
        treated as bad - absence of evidence is not evidence of badness, the
        same rule policy._clear_and_collect already applies to #81's
        shedding. It also cannot count toward a recovery streak, for the same
        reason: "we could not measure" is not "it got better".
        """
        if not fallback_exists:
            return self._hold_sole_uplink(best_tail_ms)
        self._release_hold()
        floor = self._cfg.standdown_rtt_ms
        if floor <= 0:
            # THE OFF SWITCH IS EXPLICIT, and clamping instead would be the
            # worst possible default - the same trap bufferbloat_shed_ratio's
            # own docstring calls out. An out-of-range value must degrade
            # toward LESS aggressive, never toward a bond that can never keep
            # its own route.
            self.standing_down = False
            self._bad_since = self._good_since = None
            return False

        now = self._clock()
        if not self.standing_down:
            bad = best_tail_ms is not None and best_tail_ms > floor
            if not bad:
                self._bad_since = None
                return False
            if self._bad_since is None:
                self._bad_since = now
                return False
            enter_after = max(0.0, self._cfg.standdown_enter_after_s)
            if now - self._bad_since >= enter_after:
                self.standing_down = True
                self.standdowns += 1
                self.reason = (
                    f"carrying set's best leg ran at {best_tail_ms:.0f}ms "
                    f"tail, over standdown_rtt_ms={floor:.0f}ms for "
                    f"{enter_after:.0f}s"
                )
                self._good_since = None
            return self.standing_down

        # Standing down: recovery needs a MARGIN below the floor, not merely
        # under it - the same asymmetry policy.update_shed_state's rejoin bar
        # already uses, so a leg sitting right at the line cannot flap the
        # route back and forth across it.
        margin = min(1.0, max(0.1, self._cfg.recovery_margin))
        good = best_tail_ms is not None and best_tail_ms <= floor * margin
        if not good:
            self._good_since = None
            return True
        if self._good_since is None:
            self._good_since = now
            return True
        recover_after = max(0.0, self._cfg.standdown_recover_after_s)
        if now - self._good_since >= recover_after:
            self.standing_down = False
            self.recoveries += 1
            self.reason = None
            self._bad_since = None
        return self.standing_down


class BondAgent:
    def __init__(
        self,
        config: AgentConfig,
        *,
        wifi_secrets: dict[str, str] | None = None,
        config_meta: dict[str, str] | None = None,
    ):
        self.config = config
        # Which file this process actually loaded, cryptographically. The
        # 2026-07-30 incident (#2106) burned an hour because the running
        # agent's tiers contradicted the on-disk toml and nothing could say
        # which config - or even which process - was live.
        self.config_meta = config_meta or {}
        self.wifi_secrets = wifi_secrets or {}
        self.paths: list[PathRuntime] = [
            PathRuntime(name=p.name, config=p, port=p.port) for p in config.paths if p.enabled
        ]
        self._isp_name_resolver = isp.ISPNameResolver()
        self.primary: str | None = None
        # Liveness is judged on whether each tunnel's receive counter is still
        # MOVING. Handshake age and cumulative rx are both historical and stay
        # green for minutes after a link dies.
        self.activity = net.TunnelActivity()
        # Consecutive failed tunnel probes per interface. Reset on any success.
        self._probe_misses: dict[str, int] = {}
        self._stop = threading.Event()
        # Per-packet datapath state. Populated only when
        # policy.datapath = packet; harmless otherwise.
        self._transport = None
        self._transport_thread = None
        self._last_transport_probe_at = float("-inf")
        # Keeps relay phones' Wi-Fi awake (#699). None in route mode and when
        # the policy switches it off.
        self._relay_waker: RelayWaker | None = None
        self._standby: tuple[DynamicLeg, ...] = ()
        # Zero disables standby echoes and grace. Bound the wake rate and
        # the time an unanswered phone can remain in grace.
        interval = self.config.policy.relay_standby_interval_s
        self._standby_interval = min(10.0, max(1.0, interval)) if interval > 0 else 0.0
        self._prover_rounds = 0
        # The check-discounted client-activity clock behind _packet_is_idle
        # (#701): the delivery check's own bytes must not read as client use.
        self._packet_client_activity = ClientActivity(PACKET_PROVE_ROUND_BYTES)
        # The tunnel is created with this active value. Recording it here
        # avoids one `wg set` on every startup; transitions update it below.
        self._packet_keepalive_s = self.config.home.persistent_keepalive
        self._transport_ids: dict[str, int] = {}
        # pid -> the leg name that LAST held it, kept after the leg is gone.
        # This is what makes a recycled pid detectable, so the transport can be
        # told to drop the previous owner's retained keepalive history before a
        # new leg inherits it (#163). Bounded by the pid space itself (0..255),
        # so it cannot grow without limit however long the agent runs.
        self._pid_owner: dict[int, str] = {}
        # Durable per-leg state. usage.json is what we MEASURED; legs.json is
        # what the operator TOLD us and overrides the config file.
        # The usage ledger owns usage.json, the delta marks and the throughput
        # baselines (zippie/usage_ledger.py, #375).
        self.usage_ledger = UsageLedger(UsageStore(self.config.state_dir))
        # The leg roster owns legs.json, the announced legs and the zippie.toml
        # baseline, and is the one writer that adds and removes legs from
        # self.paths (zippie/leg_roster.py, #375).
        self._leg_roster = LegRoster(self.paths, leg_store=LegStore(self.config.state_dir))
        # Phones on ethernet asking for the console token before they can
        # announce. In memory only - see zippie/pairing.py.
        self.pairing = PairingRequests()
        # Bearer-token rollback during certificate migration (#344). Persisted
        # in the state directory so it survives a restart; bounded by a TTL so
        # it cannot be left on forever and forgotten.
        self.bearer_rollback = BearerRollback(self.config.state_dir)
        # Each paired phone's own discovery secret and stable client id.
        # Persisted, unlike the two above - see zippie/device_keys.py.
        self.device_keys = DeviceKeys(self.config.state_dir)
        self._transport_links: set[int] = set()
        # Last-logged packet-mode facts, so the control loop reports TRANSITIONS
        # rather than restating the steady state once a tick (#87). Declared
        # here rather than reached for with getattr defaults: a missing
        # attribute would silently mean "always different", i.e. the spam back.
        # The packet nexthop and the memo that lets an unchanged tick skip
        # rewriting pbz0.conf, re-replacing <tunnel_ip>/32 and re-pinning the
        # home endpoint /32 live in the tunnel lifecycle's PacketTunnel (#375).
        self._packet_identity_leg: str | None = None
        # Per-tick station_info cache shared between apply_auto_labels and
        # apply_auto_cost_class inside loop_once(); None outside a tick.
        self._tick_station_cache: dict[str, Any] | None = None
        # An unshaped bond is announced ONCE per agent run, not once per
        # tunnel rebuild: a wrecked pbz0 is rebuilt on every pass until it
        # holds, and the same INFO line on each of them is the #87 spam again.
        self._bond_unshaped_announced = False
        # Previous set of metered legs carrying while free leg is healthy, for
        # change detection and single warning log per transition (zippie#324).
        self._metered_while_free_last: set[str] = set()
        # Adaptive cake rate (#41). Constructed unconditionally - the fields
        # cost nothing idle - and consulted only when shaper_auto_rate is on,
        # same pattern config-gated features already follow in this class.
        self._shaper = shaper.ShaperRateController(
            capacity_fraction=self.config.policy.shaper_capacity_fraction,
            min_download_kbit=self.config.policy.shaper_min_download_kbit,
            min_upload_kbit=self.config.policy.shaper_min_upload_kbit,
            hysteresis_pct=self.config.policy.shaper_reapply_hysteresis_pct,
            decay_s=self.config.policy.shaper_capacity_decay_s,
        )
        self._next_shaper_check: float | None = None
        self._shaper_pause_s = SHAPER_CHECK_INTERVAL_S
        # What kept the shaper off at the last try, so it is said once.
        self._shaper_fault: str | None = None
        # Last rate this agent actually applied via `tc`, published in status
        # so "what did the shaper pick" is answerable without SSHing in and
        # running `tc qdisc show` by hand - the same reason path.weight and
        # every other live-computed number in this class is exported.
        self._shaper_applied_kbit: tuple[float, float] | None = None
        self._upload_queue = upload_queue.UploadQueue(PACKET_IFACE)
        # SEEDED FROM DISK so a cold boot has somewhere to send keepalives
        # before DNS works at all (#182). Without this the agent cannot resolve
        # home without internet, cannot get internet without a carrying leg, and
        # cannot carry without a home address to dial - a circle that only ever
        # broke because some earlier run had already resolved.
        self._home_store = HomeAddressStore(self.config.state_dir)
        self._home_ip: str | None = self._home_store.load()
        self._pinned_routes_store = PinnedRoutesStore(self.config.state_dir)
        loaded_routes = self._pinned_routes_store.load_or_none()
        if loaded_routes is not None:
            self._pinned_home_routes: list[str] = loaded_routes
        elif self._home_ip:
            self._pinned_home_routes = [self._home_ip]
        else:
            self._pinned_home_routes = []
        # -inf, NOT 0.0. time.monotonic() reads seconds-since-boot on Linux, so
        # at agent start it is a small number - and `now - 0.0` would land
        # INSIDE _HOME_IP_TTL_S, marking the seeded address fresh and
        # suppressing the first real lookup for five minutes. Stale-on-arrival
        # is the property wanted: good enough to dial immediately, never trusted
        # in place of a live resolve. The failure path already returns the last
        # known good address, so a dead resolver still gets the seeded one.
        self._home_ip_at = float("-inf")
        self._home_ip_retry_at = float("-inf")
        self._home_ip_fail_streak = 0
        # The route gate's evidence, written by the prover thread once per
        # round (see _record_bulk_ping) and reset by stop_transport so a new
        # transport stream re-earns the route from zero: whether a large ping
        # has ever been answered on this stream, and how many in a row have
        # gone unanswered since the last answer.
        self._bulk_ping_answered = False
        self._bulk_ping_miss_streak = 0
        # When that last answer landed, on time.monotonic() rather than the
        # wall clock: the router's clock jumps when the network first sets
        # it after a cold boot, and a jump must not cut the route. Recency
        # is part of the evidence: the streak only moves while a prover is
        # alive, so it cannot close the gate for a prover that ended or hung
        # (review of b6986ea).
        self._bulk_ping_answered_monotonic: float | None = None
        # One prover per stream (#704): the stop Event and the stream token of
        # the prover now live. stop_transport moves the token, which makes any
        # verdict the old prover still had in flight count for nothing, and
        # sets the Event, which ends the prover itself; start_transport binds
        # the next prover to a fresh pair (see _new_prover_binding).
        self._prover_stop = threading.Event()
        self._prover_stream = 0
        self._unpin_retry_at: dict[str, float] = {}
        self._unpin_fail_streak: dict[str, int] = {}
        # The gate's last answer, for the prover's pace.
        self._route_earned = False
        self._hold_tunnel_until = 0.0
        self._route_held_until = 0.0
        self._takeover_unproven = False
        # What each transport link is currently dialling and bound to, so a
        # changed home address or interface swap can be detected and the link
        # rebuilt.
        self._link_remotes: dict[int, tuple[str, int]] = {}
        self._link_devices: dict[int, str | None] = {}
        self._link_refused = False  # in this pass
        self._links_behind_since: float | None = None
        self._started = time.time()
        # Metrics ride the very links being measured, so this is
        # fire-and-forget UDP that can never block or fail the bond.
        # PATHBOND_TAGS is the pre-rename name and is still what the live
        # routers carry in /etc/zippie/env. Reading only ZIPPIE_TAGS meant every
        # metric and log shipped UNTAGGED - present in Datadog but unfindable,
        # with no device:travel-router to filter on. Accept both; the new name wins.
        _raw = os.environ.get("ZIPPIE_TAGS") or os.environ.get("PATHBOND_TAGS", "")
        _tags = [t for t in _raw.split(",") if t]
        # HTTP API preferred: a travel device cannot rely on reaching a home
        # agent, least of all while the bond is degraded.
        if os.environ.get("DD_API_KEY"):
            self.telemetry = telemetry.DatadogApiTelemetry(
                api_key=os.environ["DD_API_KEY"],
                site=os.environ.get("DD_SITE", "datadoghq.com"),
                extra_tags=_tags,
            )
            # Ship WARNING+ log records too. The router has no DD agent, so
            # without this every error the agent prints is readable only by
            # SSHing into the box -- the standing rule is that zippie errors
            # must be diagnosable from Datadog alone.
            telemetry.attach_dd_log_handler(extra_tags=_tags)
        else:
            self.telemetry = telemetry.Telemetry(
                host=os.environ.get("DD_AGENT_HOST", ""),
                port=int(os.environ.get("DD_DOGSTATSD_PORT", "8125")),
                extra_tags=_tags,
            )
        self._lock = threading.Lock()
        self._status_cache_lock = threading.Lock()
        self._published_status: tuple[float, dict[str, Any], bytes | None, bytes | None] | None = (
            None
        )
        self._http: ThreadingHTTPServer | None = None
        self._https: ThreadingHTTPServer | None = None
        # Event-driven withdraw: the kernel announces address deletion
        # immediately, where probes need seconds to infer the same loss --
        # and for that whole window the metric-1 bonded route outranks a
        # healthy physical WAN (the regression that parked the agent,
        # state-of-play.md item 1).
        self.addr_monitor = net.AddressLossMonitor(
            self._on_uplink_addr_loss,
            on_route_loss=self._on_uplink_route_loss,
        )
        # Route-loss recovery renews are cooldown-guarded per interface so a
        # flapping upstream cannot turn into a DHCP renew storm. The tick can
        # escalate to a bounce; its state is separate from the monitor
        # thread's renews. Both live in the tunnel lifecycle (#375).
        self._renew_cooldown_s = 30.0
        self._tunnels = TunnelLifecycle(self.config, renew_cooldown_s=self._renew_cooldown_s)
        # The tick can escalate to a bounce. Its state is separate from the
        # monitor thread's renews.
        self._uplink_repair = UplinkRepair(owed_file=Path(self.config.run_dir) / "uplink-owed.json")
        self._repair_thread: threading.Thread | None = None
        # Anti-flap membership gate (join_streak_min): paths that failed must
        # rebuild a healthy streak before rejoining; tracked here, not in the
        # pure policy layer, because it is stateful across loop passes.
        self._join_streak: dict[str, float] = {}
        self._flapped: set[str] = set()
        # Legs whose probation release has already been logged, so the line is
        # written ONCE PER HOLD rather than once per pass (#61). A leg on
        # probation behind a lossy uplink goes DOWN and comes back constantly,
        # and `on_probation` is a per-pass fact that follows it - it is False
        # while the leg is DOWN, because the leg is carrying nothing while it
        # is DOWN. Keying the log line off that would bury the transition it
        # reports under a line every couple of seconds. Cleared wherever the
        # hold itself ends - see _end_hold.
        self._probation_logged: set[str] = set()
        # apply_policy passes: every 30th forces a firewall rebuild (self-heal).
        self._fw_pass = 0
        self._adopt_firewall = False
        # Last nexthop set actually installed. Guards the route replace so an
        # unchanged bond stops re-hashing flows twice a second. None means "no
        # zippie default route is installed", which is a DIFFERENT state from
        # an empty list of hops and is what _install_default_route compares
        # against to decide whether the route really moved.
        self._last_hops: list | None = None
        self._management_gateway: tuple[str, str] | None = None
        # Router DNS must survive a route flip (#21). See
        # _install_default_route for where this fires and net.ResolverKicker
        # for the 2026-08-02 incident it exists for.
        self._resolver = net.ResolverKicker(
            self.config.policy.resolver_kick_service,
            min_interval_s=self.config.policy.resolver_kick_min_interval_s,
        )
        # Local resolver watchdog (#132). Runs on the control loop cadence but
        # only checks every 30s; a stopped nextdns or a silent port 53 for two
        # consecutive checks restarts it through _resolver above.
        self._resolver_watchdog = net.ResolverWatchdog(
            self._resolver,
            interval_s=30.0,
            query_timeout_s=2.0,
            cooldown_s=300.0,
            upstream_port=self.config.policy.resolver_probe_port,
            upstream_name=self.config.policy.resolver_probe_name,
        )
        # A bond with one dying leg beats an idle healthy WAN, and takes the
        # LAN with it (#124). See BondStanddown and _install_default_route.
        self._standdown = BondStanddown(self.config.policy)
        # Real per-path throughput. Before this, tx_bytes/rx_bytes were dataclass
        # defaults nothing assigned, so the console read 0 bps on every link and
        # the Datadog series were flat zeroes.
        self._counters = CounterSampler()
        self._series = SeriesStore()
        self._bootstrap_probe = bootstrap_probe.BootstrapConnectivityProbe(
            enabled=self.config.policy.bootstrap_connectivity_probe,
            console_port=self.config.dashboard_port,
            console_host=self.config.dashboard_host,
        )
        self._assign_ports()

    @property
    def _tunnels(self) -> TunnelLifecycle:
        """The tunnel lifecycle (#375): route and packet tunnels, the home pin
        and uplink loss, on one host seam. Built on first touch for an agent
        assembled with object.__new__, like leg_roster below."""
        tunnels = self.__dict__.get("_tunnel_lifecycle")
        if tunnels is None:
            tunnels = self.__dict__["_tunnel_lifecycle"] = TunnelLifecycle(
                self.__dict__.get("config"),
                renew_cooldown_s=self.__dict__.get("_renew_cooldown_s", 30.0),
            )
        return tunnels

    @_tunnels.setter
    def _tunnels(self, tunnels: TunnelLifecycle) -> None:
        self.__dict__["_tunnel_lifecycle"] = tunnels

    @property
    def _route_tunnels(self) -> RouteTunnels:
        return self._tunnels.route

    # The packet tunnel's memo, by the names the agent and its tests have
    # always used. One owner now: PacketTunnel.
    @property
    def _pinned_packet_endpoint(self) -> tuple[str, str, str | None] | None:
        return self._tunnels.packet.pinned

    @_pinned_packet_endpoint.setter
    def _pinned_packet_endpoint(self, value: tuple[str, str, str | None] | None) -> None:
        self._tunnels.packet.pinned = value

    @property
    def _packet_wg_params(self) -> tuple | None:
        return self._tunnels.packet.wg_params

    @_packet_wg_params.setter
    def _packet_wg_params(self, value: tuple | None) -> None:
        self._tunnels.packet.wg_params = value

    @property
    def _packet_tunnel_route(self) -> tuple[str, ...] | None:
        return self._tunnels.packet.prover_route

    @_packet_tunnel_route.setter
    def _packet_tunnel_route(self, value: tuple[str, ...] | None) -> None:
        self._tunnels.packet.prover_route = value

    @property
    def _packet_nexthop(self) -> tuple[str, int] | None:
        return self._tunnels.packet.nexthop

    @_packet_nexthop.setter
    def _packet_nexthop(self, value: tuple[str, int] | None) -> None:
        self._tunnels.packet.nexthop = value

    @property
    def _renew_last(self) -> dict[str, float]:
        return self._tunnels.uplink.renew_last

    @property
    def leg_roster(self) -> LegRoster:
        """The roster. An agent assembled with object.__new__, which several
        tests do to stand up one predicate, gets an empty one on first touch
        rather than an AttributeError from a field it never set."""
        roster = self.__dict__.get("_leg_roster")
        if roster is None:
            roster = self.__dict__["_leg_roster"] = LegRoster(leg_store=None)
        return roster

    @property
    def phone_presence(self) -> PhonePresence:
        """Known phones here with no relay running. Lazy, as leg_roster is."""
        presence = self.__dict__.get("_phone_presence")
        if presence is None:
            presence = self.__dict__["_phone_presence"] = PhonePresence()
        return presence

    @property
    def resolver_watchdog(self):
        """The local resolver watchdog. Lazily created so an agent built with
        object.__new__ (common in predicate tests) does not AttributeError."""
        wd = self.__dict__.get("_resolver_watchdog")
        if wd is None:
            wd = self.__dict__["_resolver_watchdog"] = net.ResolverWatchdog(None)
        return wd

    @resolver_watchdog.setter
    def resolver_watchdog(self, value):
        self.__dict__["_resolver_watchdog"] = value

    # The roster's state under the names the console seam, the status document
    # and the tests already use. Assigning one replaces the roster's.
    @property
    def _leg_store(self) -> LegStore:
        return self.leg_roster.leg_store

    @_leg_store.setter
    def _leg_store(self, store: LegStore) -> None:
        self.leg_roster.leg_store = store

    @property
    def dynamic(self) -> DynamicLegs:
        return self.leg_roster.dynamic

    @dynamic.setter
    def dynamic(self, legs: DynamicLegs) -> None:
        self.leg_roster.dynamic = legs

    @property
    def _dynamic_paths(self) -> dict[str, PathRuntime]:
        return self.leg_roster.dynamic_paths

    @_dynamic_paths.setter
    def _dynamic_paths(self, paths: dict[str, PathRuntime]) -> None:
        self.leg_roster.dynamic_paths = paths

    @property
    def _config_baseline(self) -> dict[str, dict[str, Any]]:
        return self.leg_roster.config_baseline

    @_config_baseline.setter
    def _config_baseline(self, baseline: dict[str, dict[str, Any]]) -> None:
        self.leg_roster.config_baseline = baseline

    def _assign_ports(self) -> None:
        ports = list(self.config.home.ports)
        for i, p in enumerate(self.paths):
            if p.port is None:
                p.port = ports[i % len(ports)]
            if p.config.port is None:
                p.config.port = p.port

    def _state_paths(self) -> tuple[Path, Path]:
        return Path(self.config.state_dir), Path(self.config.run_dir)

    def prepare_dirs(self) -> None:
        state, run = self._state_paths()
        if not net.dry_run():
            state.mkdir(parents=True, exist_ok=True)
            run.mkdir(parents=True, exist_ok=True)
            os.chmod(state, 0o700)

    # The pure matchers live in zippie/leg_roster.py (#375). These names stay
    # because tests and older notes call them on the agent.
    _best_candidate = staticmethod(LegRoster._best_candidate)
    _match_by_interface = staticmethod(LegRoster._match_by_interface)
    _match_by_any = staticmethod(LegRoster._match_by_any)

    def _flag_shadowed_uplinks(self, links: list, used: set) -> None:
        LegRoster._flag_shadowed_uplinks(self.paths, links, used)

    def match_interfaces(self) -> None:
        """Bind each leg to an uplink. See LegRoster.match."""
        self.leg_roster.match(self.paths, station_cache=getattr(self, "_tick_station_cache", None))

    def repair_uplinks(self) -> None:
        """Packet mode: bring back an uplink that lost its route. See UplinkRepair.

        In a thread of its own, one at a time. The router's network manager can hold a
        command for 30 s, and this pass is what hands a dying link over.
        """
        if self._repair_thread is not None and self._repair_thread.is_alive():
            return
        gateways = net.wan_gateways()
        # A relay's interface is the local network, which is not ours to restart.
        ours = [p for p in self.paths if p.config.enabled and not p.config.relay_endpoint]
        due = [p for p in ours if not self._uplink_settled(p, gateways)]
        if due:
            self._repair_thread = threading.Thread(
                target=self._check_uplinks, args=(due,), name="uplink-repair", daemon=True
            )
            self._repair_thread.start()

    def _uplink_facts(self, path: PathRuntime, gateways: dict[str, str]) -> dict[str, Any]:
        age = None
        if self._transport is not None:
            pid = self._transport_ids.get(path.name)
            age = None if pid is None else self._transport.link_rx_age_s(pid)
        return {
            "has_route": path.interface in gateways,
            "answering": age is not None and age < PACKET_LINK_STALE_S,
            "now": time.monotonic(),
        }

    def _uplink_settled(self, path: PathRuntime, gateways: dict[str, str]) -> bool:
        facts = self._uplink_facts(path, gateways)
        return self._uplink_repair.settled(path.name, path.interface, **facts)

    def _check_uplinks(self, due: list[PathRuntime]) -> None:
        for path in due:
            if self._stop.is_set():
                return
            try:
                # Read again: the repair before this one can have taken half a minute.
                facts = self._uplink_facts(path, net.wan_gateways())
                self._uplink_repair.check(path.name, path.interface, **facts)
            except net.NetError as exc:
                log.warning("uplink repair of %s failed: %s", path.name, exc)

    def finish_uplink_repair(self, timeout_s: float) -> bool:
        """Wait for a running repair. False when it is still not done."""
        if self._repair_thread is not None:
            self._repair_thread.join(timeout_s)
            return not self._repair_thread.is_alive()
        return True

    def apply_auto_labels(self) -> None:
        """Repeater legs label themselves from the live SSID (#153)."""
        self.leg_roster.apply_auto_labels(
            self.paths, station_cache=getattr(self, "_tick_station_cache", None)
        )

    def apply_auto_cost_class(self) -> None:
        """Repeater legs cost themselves from the live SSID (#25)."""
        self.leg_roster.apply_auto_cost_class(
            self.paths, station_cache=getattr(self, "_tick_station_cache", None)
        )

    def _wg_iface(self, path: PathRuntime) -> str:
        return f"{self.config.interface_prefix}{self.paths.index(path)}"

    def _conf_path(self, path: PathRuntime) -> Path:
        _, run = self._state_paths()
        return run / f"{self._wg_iface(path)}.conf"

    def _unpin_stale_home_routes(self, active_ip: str) -> None:
        now = time.monotonic()
        due = [
            ip
            for ip in self._pinned_home_routes
            if ip != active_ip and now >= self._unpin_retry_at.get(ip, float("-inf"))
        ]
        if not due:
            return
        removed: list[str] = []
        failed: list[str] = []
        newly_failed = False
        for old_ip in due:
            try:
                self._tunnels.host.unpin_host_route(old_ip)
            except (net.NetError, OSError) as exc:
                streak = self._unpin_fail_streak.get(old_ip, 0) + 1
                self._unpin_fail_streak[old_ip] = streak
                delay = min(
                    _HOME_IP_FAIL_BACKOFF_INITIAL_S * (2 ** (streak - 1)),
                    _HOME_IP_FAIL_BACKOFF_MAX_S,
                )
                self._unpin_retry_at[old_ip] = now + delay
                if streak == 1:
                    log.warning("could not unpin stale home route %s: %s", old_ip, exc)
                    newly_failed = True
                failed.append(old_ip)
                continue
            self._unpin_fail_streak.pop(old_ip, None)
            self._unpin_retry_at.pop(old_ip, None)
            removed.append(old_ip)
            if old_ip in self._pinned_home_routes:
                self._pinned_home_routes.remove(old_ip)
        if not net.dry_run() and (removed or newly_failed):
            try:
                self._pinned_routes_store.remove(removed, keep=failed)
            except OSError as exc:
                log.warning("could not persist pinned home routes: %s", exc)

    def _pin_packet_endpoint(self, allow_resolve: bool = True) -> None:
        """Keep the home address reachable off-tunnel while packet mode runs.

        Pinned to the highest-weight carrying leg. The transport's own sockets
        do not depend on this - they are bound with SO_BINDTODEVICE and resolve
        per leg - but everything else on the box uses the main table, and
        without the /32 that table sends the home endpoint into pbz0.

        The address is written to the state directory BEFORE the route is set,
        so a killed agent and `zippie down` find every route (#841). When that
        write fails, the route is set all the same: reaching home comes first.
        """
        home_ip = self._resolve_home_ip() if allow_resolve else self._home_ip
        if not home_ip:
            return
        legs = [p for p in policy.packet_mode_legs(self.paths) if p.interface]
        if not legs:
            return
        best = max(legs, key=lambda p: p.effective_weight)
        gw = self._default_gw(best.interface)
        target = (home_ip, best.interface, gw)
        packet = self._tunnels.packet
        if packet.pinned == target:
            self._unpin_stale_home_routes(home_ip)
            return
        dry = net.dry_run()
        with contextlib.nullcontext() if dry else self._pinned_routes_store.locked():
            # Written every time, also for an address this agent still remembers:
            # a `zippie down` in between has emptied the list.
            if not dry:
                try:
                    self._pinned_routes_store.add(home_ip, seed=self._pinned_home_routes)
                except OSError as exc:
                    log.warning(
                        "could not persist pinned home route %s (still pinning): %s", home_ip, exc
                    )
            was_tracked = home_ip in self._pinned_home_routes
            if packet.pin_host_route(home_ip, best.interface, gw):
                self._unpin_fail_streak.pop(home_ip, None)
                self._unpin_retry_at.pop(home_ip, None)
                if not was_tracked:
                    self._pinned_home_routes.append(home_ip)
                self._unpin_stale_home_routes(home_ip)
            elif not was_tracked and not dry:
                try:
                    self._pinned_routes_store.remove([home_ip])
                except OSError as exc:
                    log.warning("could not revert pinned home route %s: %s", home_ip, exc)

    def _packet_datapath_delivering(self) -> bool:
        """Is the datapath carrying BULK, right now?

        THE ROUTE GATE, and the reason packet mode used to take the internet
        down with it. It was gated on net.tunnel_is_carrying, which is satisfied
        by a recent handshake plus ANY receive - and a handshake RESPONSE alone
        makes WireGuard's rx counter non-zero. Live on the travel router 2026-08-02 that read
        as 188 bytes received, so a tunnel that had merely said hello was judged
        good enough to carry every client on the LAN. It was not, and the
        watchdog spent the afternoon tearing the bond down three minutes at a
        time.

        THE JUDGMENT IS THE LARGE PING'S OWN ANSWER (#704). Delivery counts
        were the first fix and they were still gameable: the gate summed
        delivered payloads and bytes, so 150 bytes a second of small client
        packets kept a failing bulk path's route in place for hours - the
        exact fault the check was built to catch. So the prover's large ping
        is judged by the answer net.ping_rtt_ms already returned and the
        prover used to throw away: an answer means one full-size frame
        round-tripped through leg, home transport and reorder, and nothing
        small can fake it. The route is earned only after a large ping was
        answered - recently, see _bulk_route_earned - and withdrawn after
        PACKET_PROVE_BULK_MISS_STREAK in a row go unanswered, so the check no
        longer has to fill a byte count.

        No deadlock, because the datapath does not need the default route to
        work. Its sockets dial out with SO_BINDTODEVICE, so they can carry
        frames and prove delivery while the default route is still absent.
        The prover's evidence traffic reaches the far tunnel address over the
        `<tunnel_ip>/32 dev pbz0` route that _ensure_packet_tunnel installs
        when the tunnel comes up. The home-address /32 is a different route:
        _pin_packet_endpoint installs it (net.pin_host_route, via the best
        carrying leg) just before the default route goes in, so other
        main-table traffic to the home address stays off the tunnel once that
        route exists; it is not what lets the transport sockets reach home.
        The default route follows the evidence rather than creating it.

        The failure mode this buys is the right one: a packet datapath that
        cannot deliver simply never gets the route, LAN clients keep using the
        physical WAN, and the bond can be debugged with the internet up.
        """
        if getattr(self, "_transport", None) is None:
            return False
        # The gate's last answer, kept for the prover's pace: hurry rounds run
        # only while the route is still to be earned (#785).
        self._route_earned = self._bulk_route_earned()
        return self._route_earned

    def _route_is_held(self) -> bool:
        """Whether the route of the agent before this one may stay without proof.

        A new agent has proven nothing, and withdrawing the route would throw every
        client off a tunnel that never stopped (#806). So for ROUTE_HOLD_S after a
        takeover the engine's word counts instead: one of its legs is heard. Not the
        agent's own legs, because a phone it does not know yet may be the only one.
        """
        if time.monotonic() >= self._route_held_until:
            return False
        if self._bulk_ping_miss_streak >= PACKET_PROVE_BULK_MISS_STREAK:
            return False
        if self._route_held_until - time.monotonic() > ROUTE_HOLD_S - ROUTE_HOLD_ASK_S:
            return True
        transport = getattr(self, "_transport", None)
        heard = None if transport is None else transport.last_heard_s()
        return heard is not None and heard < PACKET_LINK_STALE_S

    def _hold_route_after_takeover(self) -> None:
        """Keep the route that is there. One that is not there is not made."""
        if not self._transport.may_hold:
            log.warning("no answer since the last takeover: the default route is not held")
            return
        for route in net.default_routes() or []:
            if route.get("dev") == PACKET_IFACE and route.get("metric") == net.ZIPPIE_ROUTE_METRIC:
                self._route_held_until = time.monotonic() + ROUTE_HOLD_S
                # As installed: the same route is no move, so no resolver restart.
                self._last_hops = [(PACKET_IFACE, 1)]

    def _end_route_hold_without_a_leg(self) -> None:
        """An uplink is gone. With no other leg left, the hold is over at once."""
        if not any(p.interface and p.state is not PathState.DOWN for p in self.paths):
            self._route_held_until = 0.0

    def _bulk_route_earned(self) -> bool:
        """The route gate's whole evidence, as one boolean (#704): one large
        ping answered on this stream, not three misses in a row since, and
        the answer still recent.

        RECENCY IS THE THIRD LEG. The streak moves only while a prover is
        alive to record a miss, so a prover whose thread ended or one that
        hangs would leave the last answer counting for ever - the house
        would stay on a tunnel nobody is asking anything (review of
        b6986ea). An answer vouches only for as long as
        PACKET_PROVE_ANSWER_STALE_S, and the prover's hurry rounds re-ask
        long before that while anything can still carry."""
        if not self._bulk_ping_answered:
            return False
        if self._bulk_ping_miss_streak >= PACKET_PROVE_BULK_MISS_STREAK:
            return False
        stamp = self._bulk_ping_answered_monotonic
        return stamp is not None and (time.monotonic() - stamp) < PACKET_PROVE_ANSWER_STALE_S

    def _a_leg_carries(self) -> bool:
        """Can the datapath send a client's packet right now?"""
        return any(
            p.last_leg or (p.state is not PathState.DOWN and p.effective_weight > 0)
            for p in self.paths
        )

    def _nexthops(self) -> list[tuple[str, int]]:
        """The default route this datapath wants, right now.

        Every site that installs the route goes through here - apply_policy AND
        both event-driven withdraw paths. That matters: the withdraw paths fire
        from the kernel monitor thread when an uplink loses its address or its
        route, and if they computed nexthops the route-mode way they would slam
        a multipath route over packet mode's single virtual path the instant a
        leg dropped. Which is precisely the moment packet mode is supposed to
        be invisible.
        """
        if self.config.policy.datapath is Datapath.PACKET:
            # BEFORE the route, always - not only when hops are returned. In
            # the other order there is a window where `default dev pbz0` is
            # live and the home address already resolves into it, which is the
            # exact recursion the pin exists to prevent.
            self._pin_packet_endpoint(allow_resolve=False)
            delivering = self._packet_datapath_delivering()
            if not delivering and self._route_is_held():
                return [(PACKET_IFACE, 1)]
            # The route waits for the TUNNEL, not for the legs. Legs bootstrap
            # on physical availability so the transport can start at all (see
            # policy.packet_mode_legs); if the route trusted that same signal
            # it would point at a virtual interface whose tunnel had never
            # handshaked - the 2026-07-27 black hole with one extra hop.
            return policy.packet_nexthop(
                self.paths,
                PACKET_IFACE,
                tunnel_carrying=delivering,
            )
        return policy.multipath_nexthops(self.paths, self.config.policy.mode)

    def _packet_identity(self) -> tuple[str, str]:
        """The ONE (key, address) the single packet-mode tunnel presents.

        `zippie-home add-client` provisions a SEPARATE keypair and /32 per leg,
        because route mode needs each tunnel to be a distinct peer at home.
        There is often no top-level key at all - the travel router has none, which is why
        the first live cutover died with "re-import the client bundle" while
        the bundle was perfectly valid.

        Packet mode presents a single tunnel, so it adopts the first leg's
        identity: already a known peer at home with its own allowed IP, so
        nothing needs re-provisioning. Chosen by CONFIG ORDER rather than
        liveness - an identity that followed the healthy leg would change the
        tunnel's inner address whenever a leg dropped, which is exactly the
        client-visible churn packet mode exists to eliminate.

        AN IDENTITY IS A PAIR, NEVER TWO HALVES. This used to backfill each
        half independently (`priv or leg.priv, addr or leg.addr`), and
        home.address_cidr has a dataclass DEFAULT - so a router with no
        top-level key adopted the LEG'S key with the DEFAULT address. At home
        that is peer X speaking with peer Y's inner source, and WireGuard's
        cryptokey routing silently drops every such packet:

            wireguard: pb-home0: Packet has unallowed src IP (10.66.0.2)
            from peer 5278 (127.0.0.1:51831)     [live, 2026-08-02]

        Handshakes and keepalives carry no inner IP, so the tunnel LOOKED
        established while 100% of real traffic died in both directions (the
        reply route for the default address points at an endpoint-less peer).
        This was the stall behind every "handshakes then moves nothing"
        packet-mode attempt. The key and address must come from the SAME
        client bundle, or not at all.
        """
        priv = self.config.private_key
        if priv:
            return priv, self.config.home.address_cidr
        for p in self.paths:
            if p.config.private_key and p.config.address_cidr:
                # ON CHANGE ONLY. This runs every control tick, and WHICH leg
                # lends its key is a steady-state fact, not an event - it was
                # one of the two messages that made up 154 of 158 lines in
                # the travel router's log buffer (#87). The identity itself is still worth a
                # line when it moves: it decides the tunnel's inside address,
                # and a mismatch there is the "handshakes but moves nothing"
                # stall this method's docstring is about.
                if self._packet_identity_leg != p.name:
                    log.info(
                        "packet mode adopting %s's identity for %s (was %s)",
                        p.name,
                        PACKET_IFACE,
                        self._packet_identity_leg or "unset",
                    )
                    self._packet_identity_leg = p.name
                return p.config.private_key, p.config.address_cidr
        raise RuntimeError("packet mode needs a client key/address; re-import the client bundle")

    def _packet_mtu(self) -> int:
        """Tunnel MTU, leaving room for the transport's frame header.

        In route mode wg's datagram goes straight onto the link. Here the
        transport adds HEADER_LEN bytes to every one before it hits the wire,
        so a tunnel sized for the physical path emits frames that fragment or
        drop. The floor is the SMALLEST leg's MTU, because any packet may be
        sprayed down any leg - sizing to the largest would black-hole traffic
        the moment the scheduler picked the narrow one.
        """
        from zippie.datapath import HEADER_LEN

        legs = [p.config.mtu for p in self.paths if p.config.mtu]
        return (min(legs) if legs else 1280) - HEADER_LEN

    def _ensure_packet_tunnel(self) -> PacketTunnelResult:
        """Packet mode: ONE tunnel, pointed at the local transport.

        Route mode builds one tunnel per leg, each dialing the home endpoint
        over its own physical link, and then load-balances across them with a
        multipath route. Every membership change rewrites that route and
        re-hashes client flows. Packet mode inverts it: a single tunnel whose
        peer endpoint is 127.0.0.1:<transport_port>. WireGuard hands its
        encrypted datagrams to the transport, which sprays them across the legs
        per packet. Legs come and go underneath without the tunnel, the route,
        or any client flow noticing.

        NO FWMARK, NO PRIVATE TABLE, AND THAT IS THE POINT
        --------------------------------------------------
        Route mode needs _pin_endpoint_route() because every tunnel dials the
        same public endpoint over a different link, so without a per-tunnel
        fwmark and table they fight over one /32 and all but one never
        handshake (live failure, 2026-07-27). Here there is ONE virtual path,
        so nothing contends and the fwmark machinery is genuinely unnecessary.

        A PIN IS STILL REQUIRED, AND THIS DOCSTRING USED TO DENY IT. It claimed
        "the endpoint is LOOPBACK, it cannot recurse through the default
        route". True of pbz0's PEER; false of the TRANSPORT's remote, which is
        the public home address. Once `default dev pbz0` is installed the home
        endpoint resolves into the tunnel it is supposed to carry - measured on
        the travel router 2026-08-02 with packet mode live:

            ip route get 203.0.113.33              -> dev pbz0 src 10.66.0.2
            ip route get 203.0.113.33 oif apclix0  -> via 10.3.0.1 dev apclix0

        So a plain /32 goes in the main table (see _pin_packet_endpoint). No
        fwmark, no private table - just the one address kept off the tunnel.

        The per-leg tunnels are torn down first: leaving them up would keep
        stale pb0..pbN interfaces holding sockets on the same links the
        transport now wants, and a later switch back to route mode would find
        interfaces it did not create.
        """
        for path in self.paths:
            if path.wg_iface:
                self._teardown_path(path)

        priv, addr = self._packet_identity()
        _, run = self._state_paths()
        spec = PacketTunnelSpec(
            conf=run / f"{PACKET_IFACE}.conf",
            iface=PACKET_IFACE,
            private_key=priv,
            address=addr,
            mtu=self._packet_mtu(),
            endpoint=f"127.0.0.1:{self.config.policy.transport_port}",
            dns=self.config.home.dns,
            peer_public_key=self.config.home.server_public_key,
            allowed_ips=self.config.home.allowed_ips,
            keepalive=self.config.home.persistent_keepalive,
            # The prover must reach the far tunnel address BEFORE the default
            # route exists - that is the whole point of proving first. This
            # /32 via the tunnel device routes nothing a client uses.
            prover_route=(f"{self.config.home.tunnel_ip}/32", "dev", PACKET_IFACE),
        )
        # A new link has no shaper no matter what uci says, so the shaper goes
        # back on only when the interface was actually created. It never
        # raises - the bond coming up matters more than the queue on it.
        return self._tunnels.packet.ensure(
            spec, on_started=self._ensure_bond_shaped, held=self._tunnel_is_held
        )

    def _tunnel_is_held(self) -> bool:
        """True while a fresh start waits for a leg that carries, up to its limit."""
        if time.monotonic() < self._hold_tunnel_until and not self._a_leg_carries():
            return True
        self._hold_tunnel_until = 0.0
        return False

    def _ensure_bond_shaped(self) -> None:
        """Put the operator's cake qdisc back on pbz0 after creation or a flush.

        WHY THIS LIVES HERE AND NOT IN THE BOOT ORDER. Read on the travel
        router 2026-09-01, 9h33m after a cold boot: `uci` said
        `sqm.pbz0.enabled='1'` and `tc qdisc show dev pbz0` said `noqueue`.
        The shaper was configured and was not on the interface. `S50sqm` runs
        at boot before `S99zippie`, and pbz0 does not exist until this agent
        creates it, so sqm finds no interface and exits quietly. The hotplug
        hook that would normally catch a late interface
        (`/etc/hotplug.d/iface/11-sqm`) fires only for netifd interfaces, and
        pbz0 is not one - it is a WireGuard link the agent makes with `ip`.
        Reordering the init scripts cannot fix that: the interface is
        created by a long-running process, not at a point in the boot
        sequence, and it is re-created every time a wrecked tunnel is
        rebuilt. A qdisc is attached to the link, so every re-creation loses
        it. Check at creation and periodically, since an external flush also
        removes the qdisc without rebuilding the link, and since a start can
        fail: until #763 a first try that failed was the only one.

        THREE RULES, all from #41:

        - Gate on the qdisc, never on `uci get`. `uci` proves a file was
          written; only `tc` proves the shaper is on the interface. If the
          root qdisc already says cake there is nothing to do and nothing to
          log.
        - Restart the service rather than running `tc` directly, so the rate
          the operator tuned at the roadside (deploy-openwrt.sh deliberately
          never re-pins it) is the one that lands. The agent pins no rate.
        - A failed apply leaves things exactly as they were - an up, unshaped
          bond - and says so at WARNING with the command's output. It never
          raises: this runs inside the tunnel bring-up, and a bond without a
          shaper is a bad afternoon whereas a bond that will not come up is
          a stranded router.

        A router with no `sqm.pbz0` section at all (a fresh box before the
        deploy has run, or one the operator disabled) is ordinary, and is
        announced once at INFO so an unshaped bond is visible rather than
        silent - a shaper that is configured and not running looks identical
        to a working one until somebody starts a download.
        """
        try:
            self._start_bond_shaper()
        except net.NetError as exc:
            # Every call in there is check=False, so the only way here is a
            # timeout (net.run turns TimeoutExpired into NetError, 2026-08-02).
            # The bond stays up and the shaper stays off, which is where it was.
            self._shaper_pause_s = SHAPER_RETRY_MAX_S
            self._bond_shaper_failed("timeout", str(exc))
        self._next_shaper_check = time.monotonic() + self._shaper_pause_s

    def _start_bond_shaper(self) -> None:
        if self._bond_qdisc_is_cake():
            self._bond_shaper_settled()
            return
        proc = net.run_or_dry(["uci", "-q", "get", SQM_UCI_ENABLED], check=False)
        if proc.returncode != 0 or (proc.stdout or "").strip() != "1":
            self._bond_shaper_settled()
            if not self._bond_unshaped_announced:
                self._bond_unshaped_announced = True
                log.info(
                    "%s is unshaped: %s is not enabled in uci, so no "
                    "queue management is applied to the bond",
                    PACKET_IFACE,
                    SQM_UCI_ENABLED,
                )
            return
        proc = net.run_or_dry(
            [SQM_INIT_SCRIPT, "restart"], check=False, timeout=SQM_RESTART_TIMEOUT_S
        )
        if proc.returncode != 0:
            self._bond_shaper_failed(
                f"exit {proc.returncode}",
                f"{SQM_INIT_SCRIPT} restart exited {proc.returncode}: {_command_output(proc)}",
            )
            return
        # Read the qdisc back. A restart that exits 0 and applies nothing
        # is exactly the failure that was found on the router.
        if not self._bond_qdisc_is_cake():
            self._bond_shaper_failed(
                "no cake",
                f"{SQM_INIT_SCRIPT} restart exited 0 but {PACKET_IFACE} still has no "
                f"cake qdisc: {_command_output(proc)}",
            )
            return
        self._bond_shaper_settled()
        # SQM restored its configured rates, even if traffic is unchanged.
        self._shaper.force_reapply()
        log.info("%s shaped: cake re-applied by %s restart", PACKET_IFACE, SQM_INIT_SCRIPT)

    def _bond_shaper_settled(self) -> None:
        self._shaper_fault = None
        self._shaper_pause_s = SHAPER_CHECK_INTERVAL_S

    def _bond_shaper_failed(self, fault: str, reason: str) -> None:
        """Say why the bond is unshaped, once per reason, and wait longer each time."""
        if fault != self._shaper_fault:
            self._shaper_fault = fault
            log.warning(
                "%s is up and unshaped, trying queue management again later: %s",
                PACKET_IFACE,
                reason,
            )
        self._shaper_pause_s = min(self._shaper_pause_s * 2, SHAPER_RETRY_MAX_S)

    @staticmethod
    def _bond_qdisc_is_cake() -> bool:
        """Does pbz0's ROOT qdisc say cake?

        `tc qdisc show dev pbz0` lists the root first, and with sqm running it
        reads `qdisc cake 800b: root refcnt 2 bandwidth 1200Kbit ...`; sqm
        also attaches an `ingress` qdisc on a second line, so the word "cake"
        anywhere in the output is not the test - the root line is. Raises
        NetError only for a timeout; a missing `tc` returns a non-zero exit
        under check=False and reads as "not cake", which it is.
        """
        proc = net.run_or_dry(["tc", "qdisc", "show", "dev", PACKET_IFACE], check=False)
        if proc.returncode != 0:
            return False
        for line in (proc.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == "qdisc" and parts[1] == "cake" and "root" in parts:
                return True
        return False

    @staticmethod
    def _read_cake_bandwidth_kbit(iface: str) -> float | None:
        """The ROOT cake qdisc's actual `bandwidth`, in kbit, or `None`.

        Reads the live number back from `tc` rather than trusting anything
        this process last commanded - the same reason `_bond_qdisc_is_cake`
        exists at all: only `tc` proves what is really on the interface.
        `cake`'s own output uses `bit`/`Kbit`/`Mbit`/`Gbit`; sqm always
        configures in kbit, so this returns that unit regardless of which one
        `tc` chose to print.
        """
        proc = net.run_or_dry(["tc", "qdisc", "show", "dev", iface], check=False)
        if proc.returncode != 0:
            return None
        scale = {"bit": 0.001, "Kbit": 1.0, "Mbit": 1_000.0, "Gbit": 1_000_000.0}
        for line in (proc.stdout or "").splitlines():
            parts = line.split()
            if not (
                len(parts) >= 2 and parts[0] == "qdisc" and parts[1] == "cake" and "root" in parts
            ):
                continue
            match = re.search(r"bandwidth\s+([\d.]+)(bit|Kbit|Mbit|Gbit)\b", line)
            if not match:
                return None
            return float(match.group(1)) * scale[match.group(2)]
        return None

    def _update_bond_shaper_rate(self) -> None:
        """Recompute the bond's cake rate from what the legs are carrying,
        and apply it if the estimate moved enough to be worth it (#41).

        GATED ON PACKET MODE, same as the shaper itself - #42's own "Out of
        scope" note: route mode has no single interface both the flows and
        the whole bond are visible on for cake to shape.

        Only change rates on an existing root CAKE qdisc. Periodically let
        `_ensure_bond_shaped` check for a flush or a start that failed, and
        restore CAKE if SQM is enabled. Rate changes themselves use
        `tc qdisc change` in place and never write the operator's uci rates.

        BEST-EFFORT, LIKE `_ensure_bond_shaped`. A failed `tc` call leaves
        the rate exactly where it was, which is always a previously-applied
        (or the operator's original) number, never "unshaped" - and never
        raises: a queue that is shaped at the wrong rate is a worse commute,
        a bond that will not come up is a stranded router.
        """
        if self.config.policy.datapath is not Datapath.PACKET:
            return

        # Before the rate, and also with a fixed rate: a shaper that is missing
        # must come back either way. On a slow cadence, so ordinary steady ticks
        # still spawn no tc process.
        now = time.monotonic()
        if self._next_shaper_check is None:
            self._next_shaper_check = now + SHAPER_CHECK_INTERVAL_S
        elif now >= self._next_shaper_check:
            self._ensure_bond_shaped()

        if not self.config.policy.shaper_auto_rate:
            return

        carrying: dict[str, tuple[float | None, float | None]] = {}
        rtts: dict[str, float | None] = {}
        for path in self.paths:
            pid = self._transport_ids.get(path.name)
            if self._leg_activity_facts(path, pid)["contributing"]:
                carrying[path.name] = (path.rx_bps, path.tx_bps)
                rtts[path.name] = path.rtt_ms

        result = self._shaper.update(carrying, now=now, rtts=rtts)
        if result is None:
            return
        if not self._bond_qdisc_is_cake():
            self._shaper.force_reapply()
            return
        self._next_shaper_check = now + SHAPER_CHECK_INTERVAL_S
        download_kbit, upload_kbit = result
        self._apply_shaper_rate(download_kbit, upload_kbit)

    def _holds_uploads(self) -> bool:
        policy = self.config.policy
        return policy.upload_hold and policy.datapath is Datapath.PACKET

    def _tell_upload_queue(self) -> None:
        if not self._holds_uploads():
            return
        gateways = net.wan_gateways()
        legs = []
        for path in self.paths:
            pid = self._transport_ids.get(path.name)
            if not self._leg_activity_facts(path, pid)["contributing"]:
                continue
            ifname = path.interface or ""
            # A relay's interface is the local network, and its hop is not ours.
            gateway = "" if path.config.relay_endpoint else gateways.get(ifname, "")
            legs.append(upload_queue.Leg(ifname, gateway, path.ssid or "", path.tx_bps or 0.0))
        self._upload_queue.tell(legs)

    def _apply_shaper_rate(self, download_kbit: float, upload_kbit: float) -> None:
        try:
            up_proc = net.run_or_dry(
                [
                    "tc",
                    "qdisc",
                    "change",
                    "dev",
                    PACKET_IFACE,
                    "root",
                    "cake",
                    "bandwidth",
                    f"{upload_kbit:.0f}kbit",
                ],
                check=False,
            )
            down_proc = net.run_or_dry(
                [
                    "tc",
                    "qdisc",
                    "change",
                    "dev",
                    PACKET_IFACE_INGRESS,
                    "root",
                    "cake",
                    "bandwidth",
                    f"{download_kbit:.0f}kbit",
                ],
                check=False,
            )
        except net.NetError as exc:
            # Every call above is check=False; the only way here is a
            # timeout. The qdisc keeps whatever rate it already had.
            log.warning("could not apply adaptive shaper rate to %s: %s", PACKET_IFACE, exc)
            self._shaper.force_reapply()  # retry next tick, not on next drift
            return
        # READ BACK, not trust the exit code - the same lesson
        # _ensure_bond_shaped already learned from a restart that exited 0
        # and changed nothing.
        applied_down = self._read_cake_bandwidth_kbit(PACKET_IFACE_INGRESS)
        applied_up = self._read_cake_bandwidth_kbit(PACKET_IFACE)
        down_ok = applied_down is not None and abs(applied_down - download_kbit) < 1.0
        up_ok = applied_up is not None and abs(applied_up - upload_kbit) < 1.0
        if down_ok and up_ok:
            self._shaper_applied_kbit = (download_kbit, upload_kbit)
            log.info(
                "%s shaper: download %.0f kbit, upload %.0f kbit (estimated from carrying legs)",
                PACKET_IFACE,
                download_kbit,
                upload_kbit,
            )
        else:
            log.warning(
                "adaptive shaper rate did not take on %s: wanted down=%.0f "
                "up=%.0f kbit, tc now reads down=%s up=%s (down: %s, up: %s)",
                PACKET_IFACE,
                download_kbit,
                upload_kbit,
                applied_down,
                applied_up,
                _command_output(down_proc),
                _command_output(up_proc),
            )
            # So the next tick retries this rate rather than waiting for the
            # estimate to drift past the hysteresis band again.
            self._shaper.force_reapply()

    def ensure_tunnels(self) -> TunnelPass:
        """Bring the per-leg tunnels into line with the config, leg by leg.

        Runs on every control tick, so it has to be idempotent: a leg already
        carrying is left strictly alone, because re-upping a healthy tunnel
        drops its handshake and re-hashes every flow riding it, once a second.

        NO LEG MAY END THE PASS. Each one is reconciled independently and
        records its own failure on itself. Before bring-up failures were
        contained this way, a single `wg setconf` hanging in DNS killed the
        whole reconcile and took the healthy links down with it (2026-08-02).

        Returns what it did as a TunnelPass, which the tick hands to every
        later step that depends on it (#375).
        """
        if not self.config.home.server_public_key:
            raise RuntimeError("missing home server_public_key; import a client bundle first")

        datapath = self.config.policy.datapath
        if datapath is Datapath.PACKET:
            self.repair_uplinks()
            return TunnelPass(datapath=datapath, packet=self._ensure_packet_tunnel())

        # Route mode owns the box now: a later switch back to packet mode
        # re-asserts the packet tunnel's conf, prover route and pin.
        self._tunnels.packet.forget()
        host = self._route_endpoint_host()
        for idx, path in enumerate(self.paths):
            self._ensure_path_tunnel(idx, path, host)
        return TunnelPass(datapath=datapath, endpoint=host)

    def _route_endpoint_host(self) -> str:
        """The home address every leg dials, as an address and without a port.

        RESOLVED HERE, NEVER HANDED TO wg AS A HOSTNAME. `wg setconf` resolves
        Endpoint hostnames itself, synchronously, with no timeout of its own -
        and tunnels get rebuilt precisely when connectivity just changed, which
        is when DNS is most likely to hang. On 2026-08-02 that lookup blocked
        30s and the timeout tore down the whole loop pass. The bounded resolver
        already exists for packet mode; route mode uses it too, falling back to
        the configured hostname only when resolution has never once succeeded
        (a first boot with DNS down loses nothing by trying).

        The configured endpoint's own port is stripped because it is there for
        humans, while each leg appends the port IT was assigned. Left on, this
        would build `host:51900:51901`, which dials nothing.
        """
        host = self.config.home.endpoint
        if ":" in host and host.count(":") == 1:
            host = host.rsplit(":", 1)[0]
        return self._resolve_home_ip() or host

    def _ensure_path_tunnel(self, idx: int, path: PathRuntime, host: str) -> None:
        self._route_tunnels.reconcile_leg(
            idx,
            path,
            host,
            wg_iface=self._wg_iface(path),
            conf_path=self._conf_path,
            tear_down=self._teardown_path,
            pin_endpoint=self._pin_endpoint_route,
        )

    def _pin_endpoint_route(self, host: str, path: PathRuntime, idx: int) -> None:
        self._route_tunnels.pin_endpoint(host, path, idx)

    def _heal_uplink(self, ifname: str) -> None:
        self._route_tunnels.heal_uplink(ifname)

    @property
    def _heal_state(self) -> dict[str, dict]:
        return self._route_tunnels.heal_state

    def _default_gw(self, iface: str) -> str | None:
        """Delegates to net.link_gateway, which is scoped to the interface.

        This used to fall back to "any default route's gateway" when the
        interface had none of its own. On 2026-07-27 that handed the WiFi
        gateway to the LTE dongle, the kernel rejected the resulting route, and
        the dongle's tunnel died silently.
        """
        return net.link_gateway(iface)

    def _teardown_path(self, path: PathRuntime) -> None:
        self._route_tunnels.tear_down(self._conf_path(path), path.wg_iface)

    def _on_uplink_addr_loss(self, ifname: str) -> None:
        """A bonded uplink just lost its IPv4 address: withdraw it NOW.

        Called from the monitor thread. Marks every path riding `ifname` DOWN
        and reinstalls the multipath route without it, in one step, without
        waiting for a probe cycle. Clearing `interface` matters as much as the
        state: within ~7s of a link dying, the tunnel's receive counter still
        reads as advancing and its handshake is still fresh, so a concurrent
        probe_paths() pass would judge the tunnel DEGRADED-but-usable and put
        the dead nexthop straight back. An interface-less path cannot be
        resurrected by any probe; it rejoins only when match_interfaces() sees
        the interface hold an address again.

        Interfaces that are not a bonded uplink (the wg tunnels themselves,
        br-lan, tailscale0) are ignored.
        """
        with self._lock:
            withdrawal = self._tunnels.withdraw_uplink(self.paths, ifname, "address")
        self._reroute_after_withdrawal(withdrawal)

    def _on_uplink_route_loss(self, ifname: str) -> None:
        """A bonded uplink just lost its DEFAULT route: withdraw AND heal.

        The address is still valid, so no address event fires and netifd will
        never re-add the route on its own (lease not expired) - the tunnel
        black-holes until DHCP re-runs. Withdraw exactly like address loss,
        then request a cooldown-guarded netifd renew, which re-derives the
        route and lets the normal loop re-pin the path (#2106; three manual
        `ifup wan` recoveries on 2026-07-30).
        """
        with self._lock:
            withdrawal = self._tunnels.withdraw_uplink(self.paths, ifname, "route")
            # Without this, stale rx-counter movement keeps the re-bound path
            # DEGRADED-carrying for the activity grace window and masks the
            # dead route (gauntlet round 2, 2026-07-30).
            for wg_iface in withdrawal.forget_activity:
                self.activity.forget(wg_iface)
        self._reroute_after_withdrawal(withdrawal)

    # Per cause: the warning, the reroute error and the telemetry counter.
    _WITHDRAW_TEXT = {
        "address": (
            "uplink %s lost its address; withdrawing %s from the bond immediately",
            "failed to reroute after address loss: %s",
            "addr_loss_withdrawn",
        ),
        "route": (
            "uplink %s lost its default route; withdrawing %s and requesting renew",
            "failed to reroute after route loss: %s",
            "route_loss_withdrawn",
        ),
    }

    def _reroute_after_withdrawal(self, withdrawal: Withdrawal) -> None:
        """Put the default route back without the legs an uplink loss withdrew.

        Route-ONLY, deliberately not apply_policy(): survivors' firewall
        chains are guaranteed by apply_policy's standby pre-provisioning, and
        the firewall rebuild was 1.8s of the 2.3s first live withdraw
        (2026-07-30). Stale rules for the dead tunnel are harmless -- no route
        points at it -- and the next loop pass reconciles them.

        A route loss then asks for a cooldown-guarded renew, which re-derives
        the route and lets the normal loop re-pin the leg (#2106).
        """
        if not withdrawal:
            return
        warning, reroute_error, counter = self._WITHDRAW_TEXT[withdrawal.cause]
        log.warning(warning, withdrawal.interface, list(withdrawal.legs))
        with self._lock:
            self.primary = policy.recompute(
                self.paths,
                self.config.policy,
                current_primary=self.primary,
            )
            self._end_route_hold_without_a_leg()
            hops = self._nexthops()
            try:
                self._install_default_route(hops)
            except net.NetError as exc:
                log.error(reroute_error, exc)
        if withdrawal.cause == "route":
            self._tunnels.uplink.renew(withdrawal.interface)
        # Fired at the moment of the event, not the next status pass: when a
        # failover looks confusing later, this counter is how you see that the
        # fast path fired at all (and for which link).
        self.telemetry.emit_count(
            counter,
            1,
            [f"interface:{withdrawal.interface}"] + [f"path:{name}" for name in withdrawal.legs],
        )

    @staticmethod
    def _leg_loss_pct(transport, pid, degraded_pct: float | None = None) -> float:
        """Wire loss on one leg, resolved to a concrete number (#115).

        getattr rather than a bare call: plenty of tests stand a bare fake in
        for the transport that offers only the liveness reads _probe_packet_leg
        already needed, and a fake with nothing to say about loss must read
        exactly as it did before this existed - no evidence, not a fabricated
        number. None (no keepalive has resolved yet) becomes 0.0, the same
        honest default rtt_ms's own None case uses. See Transport.link_loss_pct
        for why this is WIRE loss and not payload-delivery loss.

        Split out of _probe_packet_leg (AI-REVIEW(grug-elder), same shape as
        _best_candidate above: three call sites for one getattr-plus-fallback
        pattern were three branches Elder's complexity check counted against
        that function, cyclomatic 14 -> 17 against a cap of 15).
        """
        loss = getattr(transport, "link_loss_pct", lambda _pid: None)(pid)
        if loss is None:
            return 0.0

        # A WINDOW TOO COARSE TO RESOLVE THE THRESHOLD IS NO EVIDENCE (#237).
        #
        # link_loss_pct divides by however many probes have resolved SO FAR,
        # and the window fills one per pass. At n=3 the smallest non-zero
        # reading is 33.3% and at n=9 it is 11.1% - both far above
        # degraded_loss_pct (5.0), so ONE lost keepalive took a healthy leg
        # DEGRADED, or DOWN past failover_loss_pct, for the ~10 s the window
        # needed to grow. Nothing about the leg had changed.
        #
        # ONE LOST PROBE, and only one. The suppression is deliberately
        # narrow: it fires when the resolution is at least the threshold AND
        # the reading is no larger than a single loss at that resolution -
        # which is exactly the case the arithmetic above describes, "one
        # unlucky packet is indistinguishable from a degraded leg".
        #
        # Suppressing on resolution ALONE was tried first and is wrong. It
        # throws away real evidence: 3 lost of 3 is a 100% reading at a coarse
        # window, and 2 of 3 is 66.7% - neither is a denominator artefact, and
        # a guard that swallowed them would hide a leg that answered almost
        # nothing. Caught by test_a_full_window_of_loss_still_downs_a_leg,
        # which failed against that first version.
        #
        # THIS CANNOT KEEP A DEAD LEG ALIVE, which is the obvious worry. A leg
        # answering nothing has no RTT, and classify_state returns DOWN on the
        # rtt_ms-is-None arm before loss is consulted at all. There is a test.
        if degraded_pct is not None and degraded_pct > 0:
            resolution = getattr(transport, "link_loss_resolution_pct", lambda _pid: None)(pid)
            one_probe = resolution is not None and loss <= resolution + 1e-9
            if one_probe and resolution >= degraded_pct:
                return 0.0
        return loss

    def _classify_path_state(
        self, path: PathRuntime, rtt_ms: float | None, loss_pct: float
    ) -> PathState:
        """Confirm loss-driven DEGRADED with a streak; preserve immediate failover."""
        policy_config = self.config.policy
        if loss_pct >= policy_config.failover_loss_pct:
            path.loss_bad_streak = 0
            path.loss_good_streak = 0
            path.loss_degraded = False
            judged_loss = loss_pct
        elif loss_pct >= policy_config.degraded_loss_pct:
            path.loss_bad_streak += 1
            path.loss_good_streak = 0
            if path.loss_bad_streak >= LOSS_STATE_STREAK:
                path.loss_degraded = True
            judged_loss = policy_config.degraded_loss_pct if path.loss_degraded else 0.0
        else:
            path.loss_bad_streak = 0
            if path.loss_degraded:
                path.loss_good_streak += 1
                if path.loss_good_streak >= LOSS_STATE_STREAK:
                    path.loss_degraded = False
                    path.loss_good_streak = 0
            judged_loss = policy_config.degraded_loss_pct if path.loss_degraded else 0.0
        return policy.classify_state(rtt_ms, judged_loss, policy_config, previous=path.state)

    def _probe_packet_leg(self, path: PathRuntime) -> None:
        """Judge one packet-mode leg on evidence from the FAR END.

        Packet mode has no per-leg tunnel, so route mode's "ping through the
        tunnel" has nothing to ping through - that is the deadlock this fixes.
        The substitute must not be a ping over the physical interface: that
        sits BENEATH the failure and stays green exactly when the leg is
        useless (see the comment in probe_paths for the outage it caused).

        The signal used instead is the transport's per-link receive clock. A
        keepalive is sent on every leg each tick and answered by the home end
        ON THE SAME LEG, so silence here means this specific leg stopped
        round-tripping - which is the thing worth knowing.
        """
        if not path.interface:
            path.state = PathState.DOWN
            path.rtt_ms = None
            path.loss_pct = 100.0
            path.effective_weight = 0
            # match_interfaces ran earlier this tick and knows WHY. Falling
            # back to the generic string still clears a stale message, which
            # is what this assignment was originally for.
            path.last_error = path.bind_error or "no interface matched"
            return

        transport = getattr(self, "_transport", None)
        pid = self._transport_ids.get(path.name)
        if transport is None or pid is None or pid not in self._transport_links:
            # The leg is physically fine but the transport has not adopted it
            # yet. DEGRADED, not DOWN: sync_transport only admits legs that are
            # not DOWN, so calling this DOWN would be self-fulfilling - the leg
            # would never be adopted, never be probed, and never recover.
            path.state = PathState.DEGRADED
            path.rtt_ms = None
            # PERSISTED HISTORY, NOT A HARDCODED 0.0 (#115). "Awaiting
            # transport" is frequently a BRIEF gap in the withdraw/re-adopt
            # cycle a chronically lossy leg is already stuck in - the tier
            # gate drops what classify_state judged DOWN, and DEGRADED
            # counts as alive so the same leg is re-admitted a pass or two
            # later (packet_mode_legs). Transport.link_loss_pct is keyed on
            # the stable per-leg id and deliberately survives a remove_link
            # (see that method), precisely so this snapshot does not read a
            # fresh 0% for a leg with a real, ongoing loss record. Measured
            # on the #104 harness: without this, a 30%-lossy leg oscillating
            # through ~13 withdrawals in 65 passes read loss_pct 0.0 far more
            # often than its real behaviour justified.
            path.loss_pct = self._leg_loss_pct(transport, pid, self.config.policy.degraded_loss_pct)
            path.last_error = "awaiting transport"
            return

        age = transport.link_rx_age_s(pid)
        rtt = transport.link_rtt_ms(pid)
        # WIRE LOSS ON THIS LEG, from the transport's own keepalive record
        # (#115). Resolved to a concrete number now, once, so the two "leg is
        # alive" branches below can just assign it. See _leg_loss_pct and
        # Transport.link_loss_pct for why this is wire loss and not
        # payload-delivery loss.
        loss_pct = self._leg_loss_pct(transport, pid, self.config.policy.degraded_loss_pct)

        if not leg_verdict.bytes_arriving(age):
            path.state = PathState.DOWN
            path.rtt_ms = None
            path.loss_pct = 100.0
            path.effective_weight = 0
            # NAME THE RELAY for a companion leg. This is the one case where the
            # agent knows the leg is a hop to a specific address, so it can
            # report the likely cause instead of the symptom.
            #
            # Diagnosed remotely 2026-08-05: both phones had simply left the
            # router's wifi. The console said "leg silent for 7s" and "healthy,
            # held out of bond until proven", which together read as a datapath
            # fault and were chased as one. The far end was not on the network.
            # Same lesson the route-mode branch below already records - a
            # message describing the symptom sends people hunting.
            relay = (path.config.relay_endpoint or "").strip()
            if relay:
                path.last_error = (
                    f"relay {relay} not answering"
                    if age is None
                    else f"relay {relay} silent for {age:.0f}s "
                    f"(stale after {PACKET_LINK_STALE_S:.0f}s)"
                )
            else:
                path.last_error = (
                    "leg silent: no frame received"
                    if age is None
                    else f"leg silent for {age:.0f}s (stale after {PACKET_LINK_STALE_S:.0f}s)"
                )
            return

        path.last_ok_ms = int(time.time() * 1000)
        path.last_error = None
        if rtt is None:
            # Receiving, but no keepalive has been answered yet - the leg works
            # and we cannot yet say how well. DEGRADED with rtt_ms left None
            # rather than a fabricated number, matching how route mode reports
            # a tunnel that carries bytes but filters ICMP.
            path.state = PathState.DEGRADED
            path.rtt_ms = None
            path.loss_pct = loss_pct
            return

        path.rtt_ms = rtt
        # The transport forgets the id, but not the round trip, when the peer
        # restarts. The id already held then still names this same answer.
        probe = self._matched_probe(path)
        if probe is not None:
            if probe != path.rtt_probe_id:
                path.answered_at_ms = _now_ms()
            path.rtt_probe_id = probe
        # THE ONE PLACE A ROUND TRIP IS PROVEN. rtt is only ever non-None here
        # because a keepalive came BACK, so this is the single honest moment to
        # record that the far end exists. Set once and never cleared: see the
        # field's comment for why the current rtt_ms cannot answer the same
        # question.
        path.has_ever_answered = True
        # THE FIX FOR #115: this used to be a hardcoded 0.0 regardless of what
        # the transport actually saw, which is why failover_loss_pct and
        # degraded_loss_pct could never fire on this datapath - nothing
        # between 0 and 100 was ever produced.
        path.loss_pct = loss_pct
        # SMOOTHED rtt, not this one probe - the same rule effective_weight
        # already follows, and for the same reason.
        #
        # Measured live 2026-08-04: the travel router's hotspot leg swings 57-311ms of
        # ordinary cellular jitter around a 250ms degraded threshold, so
        # classifying on the raw sample flipped its state 14 times in 90
        # seconds while its AVERAGE (206ms) sat comfortably healthy. Every flip
        # divides the weight by three (policy.effective_weight), and a 3x move
        # sails straight through the quantisation and deadband that exist to
        # stop exactly this. The smoothing was applied to the weight door and
        # not the state door, and state feeds back into weight, so the
        # oscillation walked back in through the gap.
        #
        # Falls back to the raw sample for the very first probe, when there is
        # no average yet.
        rtt_for_state = path.rtt_ewma_ms if path.rtt_ewma_ms is not None else rtt
        # Keep the raw reading on path.loss_pct for reporting and weighting;
        # only the state classifier applies the loss confirmation streak.
        path.state = self._classify_path_state(path, rtt_for_state, path.loss_pct)

    def _pass_datapath(self, tunnels: TunnelPass | None) -> Datapath:
        """The datapath this tick's tunnel pass ran in.

        A step called on its own, outside a tick, has no pass and reads the
        config, which is what the pass was built from.
        """
        if tunnels is not None:
            return tunnels.datapath
        return self.config.policy.datapath

    def probe_paths(self, tunnels: TunnelPass | None = None) -> None:
        host = self.config.home.endpoint
        if ":" in host and host.count(":") == 1:
            host = host.rsplit(":", 1)[0]
        packet_mode = self._pass_datapath(tunnels) is Datapath.PACKET
        for path in self.paths:
            if packet_mode:
                self._probe_packet_leg(path)
                continue
            if not path.interface or not path.wg_iface:
                path.state = PathState.DOWN
                path.rtt_ms = None
                path.loss_pct = 100.0
                path.effective_weight = 0
                # Every OTHER branch below either sets last_error or clears it.
                # This one used to do neither, so a path that lost its
                # interface kept whatever message it happened to be carrying -
                # including "healthy, held out of bond until proven", which
                # then sat on the console describing a state that had long
                # since stopped being true.
                path.last_error = (
                    (path.bind_error or "no interface matched")
                    if not path.interface
                    else "no tunnel interface"
                )
                continue
            # Probe the FAR END OF THE TUNNEL, not the public endpoint.
            #
            # One hop inside the tunnel: it proves this tunnel carries traffic
            # without depending on the home side's internet routing, and it
            # cannot be satisfied by the endpoint being reachable some other
            # way. Measured 2026-07-27, both are reachable but the tunnel IP is
            # consistently faster and never ambiguous.
            #
            # The timeout is generous because a weak LTE link legitimately runs
            # at ~900ms RTT; a 2s timeout was marginal for it and produced
            # intermittent rtt=None that read as "ICMP filtered" when the link
            # was merely slow.
            rtt, loss = net.ping_rtt_ms(
                self.config.home.tunnel_ip, interface=path.wg_iface, count=2, timeout_s=3
            )

            # Record the receive counter every pass so liveness can be judged on
            # MOVEMENT rather than on a cumulative total that never decreases.
            _age, rx_now = net.wg_tunnel_evidence(path.wg_iface)
            self.activity.observe(path.wg_iface, rx_now)
            still_moving = self.activity.is_advancing(path.wg_iface)

            # Consecutive probe misses, counted for DIAGNOSIS only: the count
            # goes into last_error when the path is marked DOWN. It does not
            # decide liveness (zippie#111): the receive counter does. A live
            # tunnel's counter moves with every WireGuard keepalive (3s while
            # active, zippie.toml), and TunnelActivity calls it frozen after
            # 7s - as fast as three ~2s probes, and not fooled by a carrier
            # that filters ICMP. So a weak LTE link dropping the odd probe at
            # ~900ms RTT never flaps out of the bond on misses alone.
            if rtt is None:
                self._probe_misses[path.wg_iface] = self._probe_misses.get(path.wg_iface, 0) + 1
            else:
                self._probe_misses[path.wg_iface] = 0

            # NOT an override: a tunnel that is demonstrably receiving bytes
            # stays usable even if every probe fails, because ICMP can be
            # filtered end to end and killing that link would be wrong. The
            # miss counter is recorded for diagnosis and speed, but liveness is
            # decided by whether the receive counter is still advancing.
            if rtt is None and not (net.tunnel_is_carrying(path.wg_iface) and still_moving):
                # The tunnel did not answer AND WireGuard has no evidence it
                # ever carried bytes. The path is DOWN, full stop.
                #
                # This used to fall back to pinging a public IP over the
                # PHYSICAL interface, which is a layer beneath the tunnel and
                # therefore stays green precisely when the tunnel is dead. On
                # 2026-07-27 both tunnels sat at 0 bytes received, the physical
                # links answered normally, both paths were promoted to UP, and
                # the agent installed a default route into a black hole. A
                # fallback that probes underneath the failure can only ever
                # report success.
                path.rtt_ms = None
                path.loss_pct = 100.0
                path.state = PathState.DOWN
                path.effective_weight = 0
                misses = self._probe_misses.get(path.wg_iface, 0)
                path.last_error = (
                    f"tunnel down: receive counter frozen after {misses} failed probes"
                    if not still_moving
                    else "tunnel down: no reply and no bytes received"
                )
                continue

            if rtt is None:
                # No ICMP reply, but WireGuard says the tunnel is handshaking
                # and receiving -- ICMP is filtered end to end on plenty of
                # carrier networks. Trust the byte counters over the ping.
                #
                # DEGRADED rather than UP, and rtt_ms stays None: the path is
                # genuinely usable but we cannot measure it, so it carries a
                # reduced share rather than a fabricated latency. Note this
                # cannot go through classify_state(), which maps rtt=None to
                # DOWN and would throw the evidence away.
                path.rtt_ms = None
                path.loss_pct = 0.0
                path.state = PathState.DEGRADED
                path.last_error = None
                path.last_ok_ms = int(time.time() * 1000)
                continue

            path.rtt_ms = rtt
            path.loss_pct = loss
            # THE ONE PLACE A ROUND TRIP IS PROVEN, route mode's half of the
            # #204 mechanism. rtt is only ever non-None here because the ping
            # through the tunnel actually came back, so this is the honest
            # moment to record that the far end exists - and until now route
            # mode never recorded it at all, leaving has_ever_answered
            # permanently False on this datapath regardless of how many real
            # replies a leg had. _gate_flapped_paths (#26) reads this sticky
            # flag rather than the current rtt_ms sample for exactly the
            # reason documented on the field itself in models.py.
            path.has_ever_answered = True
            path.state = self._classify_path_state(path, rtt, loss)
            if path.state != PathState.DOWN:
                path.last_ok_ms = int(time.time() * 1000)
                path.last_error = None
            else:
                path.last_error = path.last_error or "probe failed"

    def sample_counters(self, tunnels: TunnelPass | None = None) -> None:
        """Populate per-path bytes from the active datapath's counters.

        Runs AFTER ensure_tunnels so a path that just came up already has its
        interface, and after probe_paths so the series records the same view
        the console will render. Packet mode has no per-leg wg interface; its
        transport supplies byte totals while the usage ledger supplies rates.
        """
        if self.config and self._pass_datapath(tunnels) is Datapath.PACKET:
            counts = self._link_totals()
            if counts is not None:
                for path in self.paths:
                    pid = self._transport_ids.get(path.name)
                    # A removed link has no current proof of received bytes.
                    path.tx_bytes, path.rx_bytes = counts.get(pid, (0, 0))
        else:
            for path in self.paths:
                iface = path.wg_iface
                if not iface:
                    continue
                try:
                    s = self._counters.sample(iface)
                except Exception as exc:  # noqa: BLE001
                    # Telemetry must never take the bond down.
                    log.debug("counter sample %s: %s", iface, exc)
                    continue
                if s["tx_bytes"] is not None:
                    path.tx_bytes = s["tx_bytes"]
                if s["rx_bytes"] is not None:
                    path.rx_bytes = s["rx_bytes"]
                # Assigned even when None - that is the honest "not measured yet"
                # and stops a stale rate lingering across a failover.
                path.tx_bps = s["tx_bps"]
                path.rx_bps = s["rx_bps"]
        try:
            self._series.append(self.paths, contributing=self._history_verdicts())
        except Exception as exc:  # noqa: BLE001
            log.debug("series append: %s", exc)

    def _history_verdicts(self) -> dict[str, bool]:
        """The leg verdicts for this tick's history point (#369).

        Empty when nothing was judged: route mode has no link table, and a
        verdict that fails must not cost the point its measurements.
        """
        if getattr(self, "_transport", None) is None:
            return {}
        try:
            return {
                path.name: self._leg_activity_facts(path, self._transport_ids.get(path.name))[
                    "contributing"
                ]
                for path in self.paths
            }
        except Exception as exc:  # noqa: BLE001
            log.debug("history verdicts: %s", exc)
            return {}

    def load_usage_state(self) -> None:
        """Restore this period's usage, and apply the operator's overrides.

        Startup only; the rules, including the rollover that fires here for a
        router switched off across its boundary, live in UsageLedger.load.
        Overrides follow because legs.json is the operator's word and wins over
        the config file.
        """
        self.usage_ledger.load(self.paths, self._billing_days())
        self.apply_leg_overrides()

    def _billing_days(self) -> dict[str, Any]:
        """Each leg's carrier cycle day, from legs.json or else the config file.

        Read from the leg store and PASSED to the usage store rather than
        letting the usage store open legs.json itself. The two files are
        deliberately separate - one is measured, one is human input that cannot
        be recomputed - and the agent is the only thing allowed to hold both.

        legs.json wins, as it does for every other operator-entered field; a
        config file billing_day of 0 is "not set". Absent from both means the
        calendar month, which is the right default for a leg nobody has told us
        a billing date for.
        """
        out: dict[str, Any] = {
            p.name: p.config.billing_day for p in self.paths if p.config.billing_day
        }
        for name, entry in self._leg_store.load().items():
            if isinstance(entry, dict) and entry.get("billing_day") is not None:
                out[str(name)] = entry["billing_day"]
        return out

    def roll_usage_period(self) -> tuple[str, ...]:
        """Zero any counter whose billing period has ended. Every tick.

        Returns the legs that rolled; see UsageLedger.roll for the rules.
        """
        return self.usage_ledger.roll(self.paths, self._billing_days())

    def accumulate_usage(self) -> dict[str, int]:
        """Turn the transport's per-link byte counters into this period's usage.

        The counter source is the real transport adapter, built per tick so it
        sees this tick's pid mapping. Returns the bytes added per leg; see
        UsageLedger.accumulate for the rules.
        """
        counters = TransportLinkCounters(getattr(self, "_transport", None), self._transport_ids)
        return self.usage_ledger.accumulate(self.paths, counters, now=time.monotonic())

    def save_usage_state(self, *, force: bool = False) -> bool:
        """Persist measured usage. Rate-limited inside the store; forced on
        shutdown, which is the write that actually matters on a router that
        gets unplugged."""
        return self.usage_ledger.save(self.paths, force=force)

    def reconcile_dynamic_legs(self) -> DynamicChange:
        """Bring self.paths in line with what is announced, then drop the
        transport link of every leg that expired or moved.

        The roster decides which legs those are and says so in its result; the
        links are the transport's, so they are dropped here, before the next
        step reads the leg list (LegRoster.reconcile_dynamic).
        """
        if any(leg.managed for leg in self.dynamic.live()):
            self._repair_managed_legs()
        change = self.leg_roster.reconcile_dynamic(self.paths)
        for name in change.released:
            self._drop_transport_path(name)
        # absent() and live() each take the lease lock and release it. Do not
        # hold that lock across the presence update.
        live = self.dynamic.live()
        reasons, _reports, _leased = self.dynamic.absent()
        live_names = {leg.name for leg in live}
        by_choice = {
            name for name, reason in reasons if reason == "off_by_choice" and name not in live_names
        }
        self.phone_presence.observe(live, by_choice=by_choice)
        if not net.dry_run():
            self.phone_presence.start_check_if_due()
        self.invalidate_status_cache()
        return change

    def _repair_managed_legs(self) -> None:
        answered = {p.name for p in self.paths if p.rtt_ms is not None and p.rtt_ms > 0}
        paused = self._standdown.standing_down or self.config.policy.datapath is not Datapath.PACKET
        # The tier gate gives a reserve no link on which to answer.
        answered.update(leg.name for leg in self._standby)
        retry = self.dynamic.require_rejoin(answered, paused=paused)
        if retry and not net.dry_run():
            # The existing policy job does network I/O outside the control loop.
            try:
                state = Path(self.config.state_dir)
                state.mkdir(parents=True, exist_ok=True)
                (state / "relay-refresh.request").touch(mode=0o600)
            except OSError as exc:
                log.warning("could not schedule relay policy refresh: %s", exc)

    def _allocate_transport_pid(self, name: str) -> int:
        """The transport id for this leg, stable for as long as the leg exists.

        IDS COME FROM THE NAME, NOT FROM LIST POSITION (#163). The previous
        version read `self._transport_ids.setdefault(path.name, idx)`, so a leg
        joining later took its id from wherever it happened to sit in
        `self.paths` at that moment - and that list SHRINKS when a leg is
        removed. Two live legs could be handed the same integer:

            static, static, phone A, phone B   -> 0, 1, 2, 3
            phone A expires and is removed
            phone C joins, list is [static, static, B, C]
              B keeps its stored 3, C takes index 3   -> both on 3

        A collision cross-wires two phones inside the datapath: one link-table
        entry, one RTT, one rx-age, and - because `remove_link` deliberately
        preserves the keepalive loss ring (#115) - one loss history.

        LOWEST FREE ID, NOT A COUNTER. `path_id` is ONE BYTE on the wire
        (`datapath._HEADER` is "!2sBBBQI", and `Frame.pack` rejects anything
        outside 0..255), so a monotonically increasing id would eventually fail
        to pack every packet on a long-running agent whose phones come and go.
        Ids must therefore be recycled - just never while their holder is live,
        which is what scanning the live values guarantees.
        """
        # Imported here, not at module scope, matching how ensure_tunnels pulls
        # HEADER_LEN: the datapath is only meaningful in packet mode.
        from zippie.datapath import MAX_PATH_ID

        existing = self._transport_ids.get(name)
        if existing is not None:
            return existing

        taken = set(self._transport_ids.values())
        pid = next(i for i in range(MAX_PATH_ID + 2) if i not in taken)
        if pid > MAX_PATH_ID:
            # Every id in the wire field is held by a live leg. Refusing is the
            # honest failure: handing back a duplicate would silently cross-wire
            # two legs, which is the defect this function exists to prevent.
            raise RuntimeError(
                f"no free transport id for {name}: all {MAX_PATH_ID + 1} are held by live legs"
            )

        previous = self._pid_owner.get(pid)
        if previous is not None and previous != name:
            # The id is being recycled. Whatever the last owner left behind at
            # this key is about to be read as though it belonged to this leg.
            transport = getattr(self, "_transport", None)
            if transport is not None:
                try:
                    transport.forget_link(pid)
                except Exception as exc:  # noqa: BLE001
                    log.debug("forget_link %s: %s", pid, exc)
            log.info("transport id %d: %s -> %s (recycled)", pid, previous, name)
        self._pid_owner[pid] = name
        self._transport_ids[name] = pid
        return pid

    def _drop_transport_path(self, name: str) -> None:
        """Remove a path from the transport by name, if it is there."""
        pid = self._transport_ids.pop(name, None)
        transport = getattr(self, "_transport", None)
        if pid is None or transport is None:
            return
        if pid in self._transport_links:
            try:
                transport.remove_link(pid)
            except Exception as exc:  # noqa: BLE001
                log.debug("remove_link %s: %s", name, exc)
            self._transport_links.discard(pid)
        self._link_remotes.pop(pid, None)
        self._link_devices.pop(pid, None)

    def apply_leg_overrides(self) -> None:
        """Let legs.json win over zippie.toml. See LegRoster.apply_overrides."""
        self.leg_roster.apply_overrides(self.paths)
        self.invalidate_status_cache()

    def _carrying_best_tail_ms(self) -> float | None:
        """The best (lowest) latency reading among legs that could plausibly
        be what is holding the route up right now.

        TWO TIERS, not one, and the second tier is the whole reason #124
        needed a harness to catch rather than being reasoned about.

        TIER 1: rtt_tail_ms among legs that are round-tripping (`state is
        not DOWN`). This is the #81 number - a peak-hold that a bufferbloated
        leg cannot hide behind its own average (test_the_mean_hides_the_tail,
        test_bufferbloat_leg_is_shed.py) - and it is preferred whenever any
        alive leg has one.

        TIER 2, used only when tier 1 is empty: the raw rtt_ms of a leg
        `classify_state` has already marked DOWN by RTT alone. This exists
        because packet mode's OWN route decision does not require a leg to be
        alive at all: policy.packet_mode_legs() never truly empties (it falls
        back to every physically-present leg once none are alive, so the
        bootstrap and total-outage cases can still prove themselves - see its
        own docstring), and policy.packet_nexthop gates the ROUTE on
        tunnel_carrying alone, which is decoupled from PathState entirely.
        So a leg that RTT alone has already pushed to DOWN can still be the
        ONLY thing holding zippie's metric-1 route up - measured directly on
        the #112 harness with a leg fixed at 661ms and nothing else in the
        bond (test_the_112_harness_reproduces_the_incident_through_the_real_
        control_pass) - and by the time that happens, tier 1 has nothing to
        say: policy.update_rtt_tail (and update_rtt_ewma) CLEAR rtt_tail_ms
        to None the instant state becomes DOWN, by design (#81 - "a recovered
        link re-earns its place from fresh evidence rather than inheriting a
        stale one"). Nothing clears the RAW rtt_ms for THIS specific case,
        though - only the genuinely-gone cases (no interface, silent past
        PACKET_LINK_STALE_S, 100% loss) do, and those leave rtt_ms at None
        too. So a DOWN leg whose rtt_ms survives can only be "still
        receiving, RTT alone judged it unacceptable", which is exactly the
        evidence tier 2 needs, never a loss-based verdict wearing a
        low-latency mask.

        "Round-tripping at all" and "still has an interface" are
        deliberately not `effective_weight > 0`: packet mode's own route
        decision never looks at weight either - see _nexthops - so a
        badness signal keyed on weight could disagree with what actually
        governs whether hops is non-empty in the first place.

        Either tier reports the BEST leg, not the average or the worst,
        because a bond with even one genuinely fine leg is, at worst, as
        good as that leg alone - see BondStanddown and the #124 acceptance
        criterion that a single healthy leg must keep carrying normally.

        None when nothing has a usable reading yet, in EITHER tier. Absence
        of evidence is not evidence of badness - BondStanddown.evaluate
        never treats None as bad, the same rule policy._clear_and_collect
        already applies to #81's shedding.

        RESTRICTED TO policy.tier_legs(self.paths) - #124's own failure mode,
        found one layer deeper. A leg the tier gate has excluded is carrying
        NOTHING: sync_transport passes usable=False for it, _reconcile_link
        drops it from the transport, and _probe_packet_leg's "awaiting
        transport" branch then reports it DEGRADED (not DOWN) with
        rtt_ms=None on every subsequent pass - update_rtt_tail only clears
        rtt_tail_ms on DOWN, so a reserve leg that once proved itself with a
        good tail (during, say, a prior tier-1 outage) keeps that reading
        frozen forever once tier-1 recovers enough to reclaim the tier and
        exclude it again. Scanning ALL of self.paths let that stale,
        not-carrying number stand in for the tier-1 leg actually carrying the
        household's traffic - a sole tier-1 leg sustained at 900ms read as a
        healthy 40ms because an idle tier-2 leg happened to remember being
        fine once, and BondStanddown never fired
        (test_a_tier_gated_reserve_legs_stale_tail_cannot_mask_the_carrying_leg,
        test_an_idle_reserve_legs_stale_tail_does_not_stop_the_bond_standing_down).
        tier_legs already returns exactly "the pool that could plausibly be
        carrying right now" - alive-in-the-lowest-tier, or every leg in the
        lowest tier once none are alive, so bootstrap and total-outage still
        report - which is the same pool sync_transport gates the transport on
        (see its own "gated"/"gated_names" locals), so this can never
        disagree with what actually governs whether hops is non-empty.
        """
        carrying_pool = policy.tier_legs(self.paths)
        alive_tails = [
            p.rtt_tail_ms
            for p in carrying_pool
            if p.state is not PathState.DOWN and p.rtt_tail_ms is not None
        ]
        if alive_tails:
            return min(alive_tails)
        down_raw = [
            p.rtt_ms for p in carrying_pool if p.state is PathState.DOWN and p.rtt_ms is not None
        ]
        return min(down_raw) if down_raw else None

    def _install_default_route(self, hops: list, *, force: bool = False) -> bool:
        """Install, or withdraw, zippie's default route. True when it MOVED.

        THE ONE SEAM every route flip goes through - apply_policy and both
        kernel-monitor withdraw paths - because the resolver kick below has to
        fire on a flip and, just as importantly, on nothing else.

        `changed` is the honest question "does the router's traffic leave by a
        different door than it did a moment ago". A forced re-assert of an
        IDENTICAL route is not that (the loop does one every 60 passes, in case
        GL's multi-WAN daemon clobbered ours), and neither is withdrawing a
        route that was never installed - which is every pass of a router that
        booted with no usable leg. Both would restart the resolver twice a
        second, which on a box whose resolver serves the whole LAN is worse
        than the outage this fixes.

        The kick lands AFTER the route, never before: the point is to make the
        resolver's upstream sockets re-dial through the NEW egress.

        Callers must hold self._lock - the monitor thread and the control loop
        both reach this, and the memo below is what makes the flip detectable.

        STANDDOWN (#124), applied first and unconditionally, ABOVE `force`:
        a periodic forced reassert must never fight an active standdown by
        re-installing the very route it withdrew. `hops` is overridden to
        empty when `BondStanddown` judges the carrying set materially worse
        than the idle physical WAN sitting underneath it - see that class for
        why this is the one place that check belongs. Every caller of this
        method already recomputes `hops` fresh and passes it in here, so
        overriding it here means route mode, packet mode, and both
        event-driven withdraw paths get the rule for free without any of
        them knowing it exists.
        """
        was_standing_down = self._standdown.standing_down
        # STANDING ASIDE NEEDS SOMEWHERE TO STAND ASIDE FOR (#202).
        #
        # BondStanddown steps aside for "the idle physical WAN sitting
        # underneath" - and with a phone relay as the only uplink there is no
        # route underneath. The relay is reached over the LAN, so netifd has no
        # default via it, and withdrawing removes the household's last path
        # because a WORKING leg was slow.
        #
        # Measured 2026-08-17: 27 standdowns in one boot, every ~5 minutes, the
        # phone running 730-850ms against a 500ms floor. Ethernet was plugged in
        # so each fell back harmlessly; on the phone alone each would have been
        # a ~45s total outage. Same false assumption the watchdog carried until
        # #188 - ask whether anything is carrying AND whether anything is
        # underneath.
        #
        # The fact goes INTO evaluate rather than gating the withdrawal here, so
        # the verdict and the state cannot disagree.
        #
        # EXCLUDE OUR OWN LEGS' PHYSICAL INTERFACES (#70). Measured live
        # 2026-09-11: apclix0 carried both the tunnelled hotspot leg AND
        # netifd's own untunnelled default at metric 20 - foreign_default_
        # route_exists counted that as a fallback, so standing down dropped
        # two clean cellular legs and kept only that one, unbonded, which is
        # strictly worse than the bond it replaced. Every MATCHED leg
        # (path.interface set at all), not only ones currently carrying: a
        # leg held at weight 0 is still the same radio the fallback route
        # would ride.
        if hops and self._standdown.evaluate(
            self._carrying_best_tail_ms(),
            fallback_exists=net.foreign_default_route_exists(
                self.config.interface_prefix,
                exclude_interfaces=frozenset(p.interface for p in self.paths if p.interface),
            ),
        ):
            hops = []
        if self._standdown.standing_down != was_standing_down:
            if self._standdown.standing_down:
                log.warning("bond standing down: %s", self._standdown.reason)
                self.telemetry.emit_count("bond_standdown", 1, [])
            else:
                log.warning(
                    "bond re-taking the default route: recovered below "
                    "standdown_rtt_ms=%.0fms * recovery_margin for %.0fs",
                    self.config.policy.standdown_rtt_ms,
                    self.config.policy.standdown_recover_after_s,
                )
                self.telemetry.emit_count("bond_standdown_recovered", 1, [])

        previous = self._last_hops
        # An empty list and "nothing installed" are the same state; keeping
        # them distinct would make every all-paths-down pass look like a flip.
        target: list | None = list(hops) or None
        changed = target != previous
        if self.config.management_uplinks:
            try:
                self._management_gateway = net.sync_management_route(
                    self.config.management_uplinks,
                    previous=self._management_gateway,
                    force=force,
                )
            except net.NetError as exc:
                # Never let a failure here prevent withdrawal of a dead bond.
                self._management_gateway = None
                log.warning("management uplink reconciliation failed: %s", exc)
        if hops:
            if changed or force:
                net.ip_route_replace_multipath(hops)
                self._last_hops = target
        else:
            # Unconditional, unlike the install: after a crash-restart the memo
            # says None while a metric-1 route from the previous process may
            # still be pinning traffic into a dead tunnel, and only an
            # unconditional withdraw clears it. _apply_all_paths_down owns the
            # memo reset and the degrade/killswitch logging.
            self._apply_all_paths_down()
        # Router DNS does NOT survive this on its own - measured on the travel router
        # 2026-08-02, where the flip to `default dev pbz0` left the box with no
        # working resolver until a human restarted nextdns, and every LAN
        # client with none either (resolv.conf -> 127.0.0.1). Short-circuit, so
        # an unchanged route never even asks the kicker.
        if changed and self._resolver.kick(
            f"default route moved: {_egress_desc(previous)} -> {_egress_desc(target)}"
        ):
            self.telemetry.emit_count("resolver_kicked", 1, [])
        return changed

    def apply_policy(self, tunnels: TunnelPass | None = None) -> None:
        if self._pass_datapath(tunnels) is Datapath.PACKET:
            self._resolve_home_ip()
        with self._lock:
            self.primary = policy.recompute(
                self.paths,
                self.config.policy,
                current_primary=self.primary,
            )
            # Compute metered legs carrying while free leg is healthy (zippie#324).
            from zippie.policy import metered_legs_while_free

            metered_now = set(metered_legs_while_free(self.paths))
            if metered_now != self._metered_while_free_last:
                if metered_now:
                    # New or changed set - log warning with leg names
                    leg_names = ", ".join(sorted(metered_now))
                    free_leg_names = [
                        p.name
                        for p in self.paths
                        if p.effective_cost_class == CostClass.FREE
                        and p.state is PathState.UP
                        and not p.never_handshaked
                        and p.rx_bytes > 0
                    ]
                    free_names_str = ", ".join(sorted(free_leg_names)) or "none"
                    log.warning(
                        "metered leg(s) %s carrying while free leg %s is healthy",
                        leg_names,
                        free_names_str,
                    )
                self._metered_while_free_last = metered_now
            for _p in self.paths:
                policy.update_rtt_ewma(_p, self.config.policy)
                # The tail travels WITH the average, never instead of it. The
                # EWMA drives weighting and must keep suppressing jitter; the
                # tail drives shedding and must not (#81).
                policy.update_rtt_tail(_p, self.config.policy)
                # AFTER recompute, not before: this observes the weight that was
                # just installed and ages the rolling window by one pass. It is
                # the only thing that advances that window, so leaving it out
                # would leave the rise limiter permanently un-armed rather than
                # loudly broken (#81).
                policy.update_weight_budget(_p, self.config.policy)
            # THE ONLY PLACE shed_for_latency is written, once per pass, over
            # the tier-gated set. Everything downstream just reads the verdict,
            # so no query can change it as a side effect of being asked.
            policy.update_shed_state(self.paths, self.config.policy)
            self._gate_flapped_paths()
            # The gate may have zeroed the leg recompute picked; pick again so
            # the primary is never an evicted or just-held-out leg.
            self.primary = policy.select_primary(
                self.paths,
                self.config.policy.mode,
                current=self.primary,
                policy=self.config.policy,
            )
            hops = self._nexthops()
            try:
                if hops:
                    # Open the firewall BEFORE the route points at the tunnels.
                    # In the other order there is a window where the default
                    # route sends client traffic at interfaces that are still
                    # unmasqueraded and still hitting a DROP policy.
                    #
                    # ALL usable tunnels, standby tiers included -- not just
                    # the routed ones. Promoting a reserve must be a pure
                    # route replace: the firewall rebuild was 1.8s of the
                    # 2.3s first live withdraw-on-address-loss (2026-07-30),
                    # and a reserve whose chains only get built at promotion
                    # time pays it at the worst possible moment.
                    usable = self._masquerade_ifaces()
                    packet = self.config.policy.datapath is Datapath.PACKET
                    self._fw_pass += 1
                    # Periodic force: self-heal if GL's firewall machinery
                    # flushed our chains; the memo alone would never notice.
                    net.ensure_firewall(
                        usable,
                        force=self._fw_pass % 30 == 1,
                        first=self.config.policy.first_devices,
                        split_over=self._packet_mtu() if packet else None,
                        **({"adopt": True} if self._adopt_firewall else {}),
                    )
                    self._adopt_firewall = False
                    # ONLY replace the route when the nexthop set actually
                    # changed. This used to run unconditionally on every pass:
                    # at probe_interval_ms=500 that is a multipath route
                    # replace TWICE A SECOND, ~172k times a day, on a bond
                    # where nothing had changed. Each replace re-hashes live
                    # flows, which is the mechanism behind long-lived
                    # connections dying on an otherwise healthy bond.
                    #
                    # Still forced periodically, for the same reason the
                    # firewall is: GL's multi-WAN daemon owns the default
                    # route too and will happily overwrite ours. The memo
                    # alone would never notice it had been clobbered.
                    forced = self._fw_pass % 60 == 1
                    previous = self._last_hops
                    if self._install_default_route(hops, force=forced):
                        log.info("nexthops changed %s -> %s", previous, hops)
                        self.telemetry.emit_count("nexthops_changed", 1, [])
                else:
                    self._install_default_route(hops)
            except net.NetError as exc:
                log.error("failed to install multipath routes: %s", exc)
        self.invalidate_status_cache()

    def _gate_flapped_paths(self) -> None:
        """Hold a recovered leg out of the bond until its streak proves it.

        Every membership change re-hashes client flows (kernel multipath), so
        a yo-yoing leg breaks long-lived connections on every bounce - the
        2026-07-30 "unusable" incident. A path that has FAILED once may only
        rejoin after join_streak_min passes of healthy probes (UP=1.0,
        degraded-but-carrying=0.5). The first join at startup is exempt;
        leaving remains instant. Called with self._lock held.

        THE HOLD IS BOUNDED, AND FOR A PROVEN LEG IT IS LOSS-TOLERANT (#61).
        This used to erase the streak on any pass a leg read DOWN, which turns
        "eight passes of evidence" into "eight consecutive lucky passes" - and
        a MISSED KEEPALIVE READS DOWN. Measured on the travel router 2026-09-11 behind an
        obstructed Starlink (17% loss, 578 outage events in 12 hours): two legs
        that had carried all day sat at weight 0 reading "held out of bond
        until proven (1/8)" and "(0.5/8)" pass after pass, fractions that are a
        counter being reset rather than one climbing, while the all-legs valve
        below carried the household on a third leg.

        So a leg the far end has ANSWERED is treated differently from one that
        has never round-tripped at all, in the two ways #61 asks for:

          * a failed pass DEBITS its streak by `join_streak_miss_penalty`
            instead of erasing it, so intermittent loss slows recovery rather
            than preventing it - and a leg that is up only half the time still
            nets zero and still never finishes, which is the anti-flap gate
            doing its original job by the same number.
          * the hold itself expires. After `probation_after_ms` the leg is put
            on PROBATION - a real but minimal share, the same `weight_floor_for`
            slice the valve hands out - so exclusion cannot be indefinite. Full
            weight still has to be earned.

        A leg that has NEVER been answered keeps all of the old behaviour: no
        decay, no probation, no share. Force-admitting a leg that has never
        round-tripped is precisely the failure `has_ever_answered` exists to
        prevent - 10 MB sprayed at an address nothing is listening on.
        """
        threshold = self.config.policy.join_streak_min
        # CLAMPED, NOT REJECTED, and clamped toward TOLERANCE: a negative
        # penalty is nonsense, and "a miss costs nothing" is the harmless
        # reading of it. See the field's comment for why every out-of-range
        # value in this mechanism degrades toward holding a leg out less.
        penalty = max(0.0, self.config.policy.join_streak_miss_penalty)
        for p in self.paths:
            if self._evict_if_dead(p):
                continue
            if p.state is PathState.DOWN or p.effective_weight <= 0:
                self._note_failed_pass(p, penalty)
                continue
            streak = self._join_streak.get(p.name, 0.0)
            streak += 1.0 if p.state is PathState.UP else 0.5
            self._join_streak[p.name] = streak
            waits = threshold > 0 and (streak < threshold or self._proves_nothing(p))
            if p.name in self._flapped and waits:
                self._hold_out(p, min(streak, threshold), threshold)
            elif p.name in self._flapped:
                self._flapped.discard(p.name)
                p.no_reply_probes = 0
                p.no_reply_since_ms = None
                self._end_hold(p)
                self._readmit_evicted(p, "join streak")
                # SPENT, NOT BANKED. The streak is evidence gathered toward
                # THIS admission, and it has now bought it; carrying it
                # forward would let a leg accumulate credit while it is
                # perfectly healthy and then pay for the NEXT failure out of
                # savings. That is the anti-flap gate with its teeth pulled: a
                # leg sitting on eight banked points loses one to a failed
                # pass and is back at full weight two passes later, which is
                # the 2026-07-30 yo-yo exactly. The old code got this for free
                # from the erase-on-DOWN that #61 had to remove, so it has to
                # be said out loud now.
                self._join_streak[p.name] = 0.0
                # Clear the hold message on the tick that re-admits, ON
                # OWNERSHIP - NOT by matching its text (#26 REGRESSION,
                # confirmed live: a leg carrying 473 MB still read "no reply
                # yet - nothing is answering at this leg's address" for the
                # rest of the process's life, because this used to check for
                # the substring "held out of bond", which appears in the
                # healthy wording and NOT in the no-reply one - so only one of
                # the two messages this gate writes was ever actually
                # cleared). held_out_message_active is set exactly when THIS
                # gate last wrote last_error, so clearing on it is correct
                # regardless of which wording was there, and stays correct
                # the next time the wording changes or a third variant is
                # added - unlike a match against literal message text.
                #
                # Leaving a stale hold message in place meant a path could
                # carry real share while the console still said it was being
                # held OUT of the bond - two contradictory facts on the same
                # card.
                if p.held_out_message_active:
                    p.last_error = None
                    p.held_out_message_active = False
                log.warning(
                    "path %s re-admitted to the bond after healthy streak %g",
                    p.name,
                    streak,
                )
            else:
                # Neither branch: this leg is not currently gated (never
                # flapped, or already released). A stale True here would
                # wrongly claim ownership of whatever last_error probe_paths
                # wrote for it this tick, and a stale hold clock would date a
                # future hold from a hold that ended (#61).
                p.held_out_message_active = False
                self._end_hold(p)
                # THE ALL-LEGS FALLBACK ENDS HERE TOO. It releases an evicted
                # leg by taking it out of _flapped, so neither branch above
                # would ever clear the flag.
                self._readmit_evicted(p, "all-legs fallback")
                # A LEG THAT IS NOT BEING JUDGED HOLDS NO EVIDENCE, for the
                # same reason the re-admission branch spends it: a healthy leg
                # that quietly banks a point a pass would arrive at its next
                # failure pre-paid, and the wait this gate exists to impose
                # would never happen.
                self._join_streak[p.name] = 0.0

        self._never_starve_the_bond()

    def _proves_nothing(self, p: PathRuntime) -> bool:
        """No answer yet on the link this leg has now, while another leg does answer.

        A LINK THAT WAS JUST OPENED IS NOT DOWN: it counts as heard for six seconds
        without one answer. Taken as evidence, that let a stalled leg back in every few
        seconds, and each time it took the link from the reserve that worked. Some
        seconds of stall became 45 without internet. With no other leg to lose, the leg
        is judged as before.
        """
        return (
            self.config.policy.datapath is Datapath.PACKET
            and p.rtt_ms is None
            and any(
                q is not p
                and q.rtt_ms is not None
                and (q.effective_weight > 0 or self._still_delivers(q))
                for q in self.paths
            )
        )

    def _never_starve_the_bond(self) -> None:
        """THE GATE MUST NEVER STARVE THE BOND.

        Every leg held out at once is not caution, it is an outage: the route
        is withdrawn, no traffic flows, and a leg can only prove itself
        against traffic. Observed live 2026-08-06 - all four legs sat at 5.5/8,
        1/8, 1.5/8 and 1/8 while the bond carried nothing and the router
        itself became barely reachable.

        A run of agent restarts is enough to cause it: each one marks every
        leg flapped, and they then wait for evidence that the waiting itself
        prevents. Same shape as the bootstrap deadlock documented in
        policy.packet_mode_legs, arriving through a different door.

        So: if gating would leave NOTHING carrying, release the single best
        candidate anyway. One leg carrying is what lets the others prove
        themselves; holding the last one back protects nothing.
        """
        if any(p.effective_weight > 0 for p in self.paths):
            self._keep_last_leg([])
            return
        usable = [p for p in self.paths if p.config.enabled]
        candidates = [p for p in usable if p.state is not PathState.DOWN and p.interface]
        if all(self._proves_nothing(p) for p in candidates):
            self._keep_last_leg([p for p in self.paths if self._still_delivers(p)])
            return
        self._keep_last_leg([])
        # Lowest tier first, then a leg something has actually ANSWERED, then
        # most evidence, then lowest RTT.
        #
        # The tier gate is still decided first - releasing a reserve leg while
        # a tier-1 leg is merely unproven would defeat the reservation - but
        # between two legs in the same tier, one the far end has answered and
        # one it never has, only the first has any evidence behind it. Without
        # this the valve could hand the whole bond to a leg spraying into an
        # address nothing is listening on purely because its streak counter
        # happened to be higher (#61 AC2).
        best = min(
            candidates,
            key=lambda p: (
                p.config.tier,
                1 if p.evicted else 0,
                0 if p.has_ever_answered else 1,
                -self._join_streak.get(p.name, 0.0),
                p.rtt_ms if p.rtt_ms is not None else 9e9,
            ),
        )
        best.effective_weight = max(1, policy.weight_floor_for(best, self.config.policy))
        self._flapped.discard(best.name)
        self._join_streak[best.name] = float(self.config.policy.join_streak_min)
        best.no_reply_probes = 0
        best.no_reply_since_ms = None
        best.held_out_message_active = False
        self._end_hold(best)
        best.last_error = (
            "released to carry - every leg was held out at once, which starves the bond"
        )
        log.warning(
            "join gate released %s: all legs were held out and the bond was carrying nothing",
            best.name,
        )

    def _still_delivers(self, p: PathRuntime) -> bool:
        """Down for loss alone, while the far end still answers some probes (#781).

        A LEG THAT DIES MUST GO DOWN AS FAST AS IT ALWAYS DID. Loss reaches the limit
        once that share of the record is lost, 6 of 40 probes at the default, so a leg
        with no answer for that many probes is not kept. Bytes that still arrive are no
        proof: home's data can come in while nothing gets out.
        """
        cfg = self.config.policy
        if (
            cfg.datapath is not Datapath.PACKET
            or not p.config.enabled
            or not p.interface
            or p.answered_at_ms is None
            or not self._withdrawn_for_loss(p)
            or p.rtt_ms >= cfg.failover_rtt_ms
        ):
            return False
        read = getattr(self._transport, "link_loss_resolution_pct", None)
        per_probe = read(self._transport_ids.get(p.name)) if read is not None else None
        if not per_probe:
            return False
        misses = math.ceil(cfg.failover_loss_pct / per_probe)
        silent_ms = _now_ms() - p.answered_at_ms
        return silent_ms < misses * self._transport_probe_interval_s() * 1000

    def _keep_last_leg(self, delivering: list[PathRuntime]) -> None:
        """Let one lossy leg carry when nothing else can; an empty list ends that.

        The engine sends only on a healthy link, so without this a lone leg over the
        loss limit carried nothing at all, though most packets got through. The leg
        already doing it is kept, so two lossy legs do not take turns.
        """
        best = min(
            delivering,
            key=lambda p: (not p.last_leg, p.config.tier, p.loss_pct),
            default=None,
        )
        for p in self.paths:
            if p.last_leg and p is not best:
                p.last_leg = False
                log.warning("path %s is no longer kept as the only leg", p.name)
        if best is None:
            return
        best.effective_weight = policy.weight_floor_for(best, self.config.policy)
        best.last_error = f"kept with {best.loss_pct:.0f}% loss: the only leg that still answers"
        if not best.last_leg:
            best.last_leg = True
            log.warning(
                "path %s keeps carrying with %.0f%% loss: it is the only leg that still answers",
                best.name,
                best.loss_pct,
            )

    def _evict_if_dead(self, p: PathRuntime) -> bool:
        """Evict a leg at sustained total loss; True while it is dead and evicted.

        DEAD means a leg the far end has answered before whose wire loss reads
        at least `evict_loss_pct` this pass, on a leg that still has an
        interface (a vanished interface is the address-loss path, which already
        withdraws at once). A leg that has never answered keeps the existing
        never-answered behaviour. An unbroken run of dead passes lasting
        `evict_after_ms` evicts it: weight 0, probation cleared, ladder reset.

        Returns True only for a leg that is evicted AND dead this pass, so the
        caller skips the rest of the gate for it. An evicted leg that is
        answering again falls through to the normal gate, where the probation
        timer is switched off for it and only the join streak or sustained
        progress readmits it (see `_hold_out`). Called with self._lock held.
        """
        policy_cfg = self.config.policy
        dead = (
            p.has_ever_answered
            and bool(p.interface)
            and p.loss_pct >= policy.evict_loss_pct_for(policy_cfg)
        )
        if not dead:
            p.dead_since_ms = None
            return False
        now = _now_ms()
        if p.dead_since_ms is None:
            p.dead_since_ms = now
        dead_ms = now - p.dead_since_ms
        if not p.evicted:
            if dead_ms < policy.evict_after_ms_for(policy_cfg):
                return False
            p.evicted = True
            p.evicted_since_ms = now
            self._flapped.add(p.name)
            self._end_hold(p)
            log.warning(
                "path %s evicted from the bond: %.0f%% loss for %.0fs; it re-enters "
                "only by proving itself on the join ladder",
                p.name,
                p.loss_pct,
                dead_ms / 1000.0,
            )
            self.telemetry.emit_count("leg_evicted", 1, [f"path:{p.name}"])
        p.effective_weight = 0
        p.on_probation = False
        self._join_streak[p.name] = 0.0
        p.hold_sample = None
        p.hold_progress = 0
        p.hold_reply = None
        p.last_error = f"evicted: {p.loss_pct:.0f}% loss for {dead_ms / 1000:.0f} s"
        p.held_out_message_active = True
        return True

    def _readmit_evicted(self, p: PathRuntime, how: str) -> None:
        """An evicted leg has earned its way back: say so once and clear the flag."""
        if not p.evicted:
            return
        p.evicted = False
        p.evicted_since_ms = None
        p.dead_since_ms = None
        log.warning("path %s readmitted after eviction through %s", p.name, how)
        self.telemetry.emit_count("leg_readmitted", 1, [f"path:{p.name}", f"via:{how}"])

    def _note_failed_pass(self, p: PathRuntime, penalty: float) -> None:
        """This leg is DOWN or carrying nothing this pass. Record it (#61).

        DEBIT A PROVEN LEG, ERASE AN UNPROVEN ONE. The erase is what made the
        exclusion absorbing on a lossy uplink - a missed keepalive reads DOWN,
        so erasing here turned "eight passes of evidence" into "eight
        consecutive lucky passes". The debit keeps the counter meaning "how
        much evidence has this leg accumulated" rather than "how lucky has it
        been lately", and a leg that has never round-tripped once has nothing
        to be tolerant of, so it keeps the erase.

        `held_out_since_ms` IS DELIBERATELY UNTOUCHED. This runs on exactly
        the passes a lossy leg fails, so restarting the hold clock here would
        rebuild the same unreachable bar one layer up: the leg would never
        reach the bound for the same reason it never reached the streak.

        Split out of `_gate_flapped_paths` so that loop reads as the four
        states a leg can be in rather than as one of them inlined. Called with
        self._lock held, from that loop only.
        """
        if p.name in self._join_streak or p.state is PathState.DOWN:
            self._flapped.add(p.name)
        streak = self._join_streak.get(p.name, 0.0)
        # An evicted leg has no credit to be tolerant of: one lucky answer then
        # a miss puts it back at the bottom of the ladder.
        keeps_credit = p.has_ever_answered and not p.evicted
        self._join_streak[p.name] = max(0.0, streak - penalty) if keeps_credit else 0.0
        # This pass writes no hold message - the caller falls straight through
        # to the next leg - so a flag claiming last_error is still this gate's
        # from an EARLIER pass is now stale. The DOWN/zero-weight verdict
        # probe_paths wrote this tick is what a reader should see, not a
        # leftover ownership claim (#26).
        p.held_out_message_active = False
        # NEVER ON PROBATION WHILE DOWN. The bound says how long a leg may be
        # held out DESPITE looking usable; a leg that just read DOWN is not
        # looking usable, and a timer must not outvote a measurement.
        p.on_probation = False
        p.hold_sample = None
        p.hold_progress = 0
        p.hold_reply = None

    def _end_hold(self, p: PathRuntime) -> None:
        """This leg is no longer being held out by the gate (#61).

        ONE PLACE, THREE CALLERS - re-admission, the all-legs valve, and the
        not-gated branch. Every one of them has to retire the same three
        pieces of hold state, and the failure mode of forgetting one is
        silent: a stale `held_out_since_ms` would date the NEXT hold from a
        hold that already ended and put the leg straight onto probation the
        moment it failed again, skipping the anti-flap wait entirely.
        """
        p.held_out_since_ms = None
        p.hold_sample = None
        p.hold_progress = 0
        p.hold_reply = None
        p.on_probation = False
        self._probation_logged.discard(p.name)

    def _progress_source(self, p: PathRuntime) -> str | None:
        if (
            self.config.policy.datapath is not Datapath.PACKET
            or not p.interface
            or not p.has_ever_answered
        ):
            return None
        endpoint = p.config.relay_endpoint
        if endpoint and not self.dynamic.active_at(p.name, endpoint):
            return None
        return endpoint or p.interface

    def _matched_probe(self, p: PathRuntime) -> int | None:
        # link_rtt_ms caches the last answer. Seeing that number again
        # cannot establish a second successful round trip.
        pid = self._transport_ids.get(p.name)
        read = getattr(self._transport, "link_reply_id", None)
        return read(pid) if pid is not None and read is not None else None

    def _sustained_progress(self, p: PathRuntime, now: int) -> bool:
        """Earn only the floor after two intervals of sustained packet progress.

        A phone can keep renewing a lease even if forwarding is broken. In
        addition to fresh sends and payload, require one measured reply in
        each interval on the same leased endpoint. A single missed probe
        at the end of an interval need not erase a reply inside it.
        """
        source = self._progress_source(p)
        sample = p.hold_sample
        reply = self._matched_probe(p) if p.config.relay_endpoint else None
        if source is None or sample is None or sample[3] != source:
            p.hold_sample = (now, p.tx_bytes, p.rx_bytes, source) if source else None
            p.hold_progress = 0
            p.hold_reply = reply
            return False
        previous, tx, rx, _ = sample
        span = max(2000, 2 * self.config.policy.probe_interval_ms)
        elapsed = now - previous
        if 0 <= elapsed < span and p.tx_bytes >= tx and p.rx_bytes >= rx:
            return p.hold_progress >= 2
        advanced = p.tx_bytes > tx and p.rx_bytes - rx > p.config.mtu
        answered = not p.config.relay_endpoint or (reply is not None and reply != p.hold_reply)
        if span <= elapsed <= 2 * span and advanced and answered:
            p.hold_progress = min(2, p.hold_progress + 1)
        else:
            p.hold_progress = 0
        p.hold_sample = (now, p.tx_bytes, p.rx_bytes, source)
        p.hold_reply = reply
        return p.hold_progress >= 2

    def _hold_out(self, p: PathRuntime, streak: float, threshold: float) -> None:
        """Hold one leg out of the bond, or put it on probation (#61).

        Split out of `_gate_flapped_paths` rather than inlined: that function
        is already a loop with four branches and Elder caps this file's
        cyclomatic complexity at 15, and the decision here - "has this hold
        run long enough that continuing it costs more than it protects" - is
        genuinely a separate one from "which branch is this leg in".

        THE BOUND ONLY EXISTS FOR A LEG THE FAR END HAS ANSWERED, and the
        share it grants is the floor, not the leg's configured weight. Both
        halves matter. Probation says "carry a little while you finish proving
        yourself", which is a different sentence from "you are proven", and a
        leg that has never round-tripped has not started the sentence.

        Callers: the hold branch of `_gate_flapped_paths` only. This is
        reached exclusively on a pass where the leg is NOT down and arrived
        with a real weight, so probation can never point the route at a leg
        that has just told us it is gone.
        """
        now = _now_ms()
        if p.held_out_since_ms is None:
            p.held_out_since_ms = now
        held_ms = now - p.held_out_since_ms
        # "HEALTHY" ONLY IF IT HAS EVER ANSWERED. A companion leg whose phone
        # has left the network still has an interface (br-lan) and still
        # passes the shallow state check, so it sat on the console reading
        # "healthy, held out of bond until proven" while 100% of its
        # keepalives vanished into an address nothing was listening on - 10 MB
        # sprayed, zero bytes back, no RTT ever measured. Calling that healthy
        # is the exact lie this project exists to stop telling.
        #
        # Round-tripping is the evidence, but read the STICKY flag (#26), not
        # the current sample. rtt_ms is set only when a keepalive comes BACK
        # and goes back to None the instant one is missed, so reading it here
        # would brand a leg that worked for hours and just went quiet as
        # "never answered" - exactly the bug has_ever_answered exists to
        # prevent (see its own docstring). This gate had kept reading rtt_ms
        # anyway.
        ever_answered = p.has_ever_answered
        progress = self._sustained_progress(p, now)
        # THE TIMER DOES NOT READMIT AN EVICTED LEG: only evidence does.
        # Nor one that has not answered on the link it has now.
        timer_due = held_ms >= self.config.policy.probation_after_ms and not p.evicted
        timer_due = timer_due and not self._proves_nothing(p)
        if ever_answered and (progress or timer_due):
            if p.evicted:
                self._readmit_evicted(p, "sustained packet progress")
            # A REAL BUT MINIMAL SHARE, the same slice the all-legs valve
            # hands out, for the same reason: it is carrying because something
            # must, not because it has been judged fit. Full weight still
            # waits on the streak, which is what keeps a genuinely oscillating
            # leg capped here for as long as it keeps oscillating.
            p.effective_weight = max(1, policy.weight_floor_for(p, self.config.policy))
            # ONCE PER HOLD, not once per pass: a leg on probation behind a
            # lossy uplink drops in and out of DOWN constantly, and a line on
            # every re-entry would bury the transition it is reporting. Same
            # rule BondStanddown._hold_sole_uplink already follows.
            if p.name not in self._probation_logged:
                self._probation_logged.add(p.name)
                log.warning(
                    "path %s put on probation at weight %d after %.0fs held out "
                    "(streak %g/%g): a leg that has answered before must not be "
                    "excluded indefinitely",
                    p.name,
                    p.effective_weight,
                    held_ms / 1000.0,
                    streak,
                    threshold,
                )
            p.on_probation = True
            # The no-reply counters belong to a leg that has never answered;
            # this one has, so they are cleared for the same reason
            # _held_out_message clears them on its ever-answered path.
            p.no_reply_probes = 0
            p.no_reply_since_ms = None
            p.last_error = (
                "on probation after sustained packet progress "
                if progress
                else "on probation - carrying a small share while it proves itself "
            ) + f"({streak:g}/{threshold:g}, held out {held_ms / 1000:.0f}s)"
            p.held_out_message_active = True
            return
        p.effective_weight = 0
        p.on_probation = False
        if p.evicted:
            p.last_error = (
                f"evicted, answering again - climbing the proving ladder ({streak:g}/{threshold:g})"
            )
        else:
            p.last_error = self._held_out_message(p, streak, threshold, ever_answered)
        p.held_out_message_active = True

    @staticmethod
    def _held_out_message(
        p: PathRuntime, streak: float, threshold: float, ever_answered: bool
    ) -> str:
        """Word the anti-flap gate's hold message for one leg (#26).

        `degraded` already covers a leg carrying LESS than it should; this is
        what a reader sees for a leg carrying NOTHING while it proves itself,
        and that is one more situation than one word can hold. A leg that has
        answered before just needs its streak to catch up, and says so
        plainly. A leg that has NEVER answered starts the same way - "no
        reply YET" is true on the very first pass - but that promise cannot
        be kept forever (#26's live symptom: the identical message, unchanged,
        for a whole session). So once `no_reply_probes` crosses
        NO_REPLY_PLAIN_AFTER_PROBES the wording stops implying an imminent
        reply and states the plain fact instead, with the elapsed time a
        reader would otherwise have to infer from nothing.

        MUTATES p.no_reply_probes / p.no_reply_since_ms - this is the one
        place both are advanced, so the bound is exact regardless of how many
        other places read them.
        """
        if ever_answered:
            p.no_reply_probes = 0
            p.no_reply_since_ms = None
            return f"healthy, held out of bond until proven ({streak:g}/{threshold:g})"

        # THE GATE'S OWN CLOCK, not a second reading of time.time(). Both
        # bounds this gate keeps - the no-reply wording and the probation hold
        # - have to advance together, so they read the same seam (#61).
        now_ms = _now_ms()
        if p.no_reply_since_ms is None:
            p.no_reply_since_ms = now_ms
        p.no_reply_probes += 1
        if p.no_reply_probes < NO_REPLY_PLAIN_AFTER_PROBES:
            return (
                f"no reply yet - nothing is answering at this leg's address "
                f"({streak:g}/{threshold:g})"
            )
        elapsed_s = (now_ms - p.no_reply_since_ms) / 1000.0
        return (
            f"not answering - no reply for {elapsed_s:.0f}s across "
            f"{p.no_reply_probes} probes; still waiting, not dropped "
            f"({streak:g}/{threshold:g})"
        )

    def _apply_all_paths_down(self) -> None:
        """No tunnel is usable. Degrade to the physical WAN, or kill-switch.

        Called with self._lock already held by apply_policy().

        Both branches now do the same SAFE thing to the route table: withdraw
        zippie's own default (metric ZIPPIE_ROUTE_METRIC) and leave every
        other default alone. Because netifd's per-WAN routes sit underneath
        ours at higher metrics, that withdrawal IS the degrade -- the kernel
        falls back on its own, with no second route for us to install and get
        wrong.

        This replaces a `direct_fallback_candidates()` scan that picked an
        interface itself and installed an unmetriced `default dev <if>`. That
        route outranked the real ones and OUTLIVED the agent: it pinned all
        traffic to a metered 4G dongle, and in the kill-switch case a bare
        `ip route del default` removed netifd's route too and stranded the
        device entirely (infra#2065).
        """
        # Drop the memo: the route we remembered is gone, so the next install
        # must not be skipped as "unchanged".
        self._last_hops = None
        net.ip_route_replace_multipath([])

        if self.config.policy.on_all_paths_down == "killswitch":
            # A true kill switch needs a firewall DROP, not a missing route --
            # withdrawing the route only means traffic exits via the physical
            # WAN, which is the opposite of what a kill switch promises. That
            # is deliberate for now: silently stranding a moving vehicle is
            # worse than leaking the carrier IP, and the honest fix is a
            # firewall rule (tracked in infra#2065).
            log.error(
                "all bonded paths down and mode=killswitch, but only the bonded "
                "route was withdrawn - traffic will exit via the physical WAN, "
                "NOT be blocked. A real kill switch needs a firewall rule."
            )
            return

        log.warning(
            "all bonded paths down; DEGRADED - bonded route withdrawn, so traffic "
            "now falls back to the physical WAN. Internet works, but it exits at "
            "the carrier, NOT through home, and is no longer inside the tunnel."
        )

    def _leg_rx_age_s(self, pid: int | None) -> float | None:
        """Seconds since this leg's link heard anything; None when unknown."""
        transport = getattr(self, "_transport", None)
        if transport is None or pid is None:
            return None
        return transport.link_rx_age_s(pid)

    def _leg_activity_facts(self, path: PathRuntime, pid: int | None) -> dict[str, Any]:
        """Is this leg in the bond, is it doing any work, and for how long not.

        One block, lifted out of `_path_status` on Elder's complexity finding
        against PR #84. These fields are not merely adjacent - they are the
        answer to a single question a reader asks about a row, derived from
        each other in order, and every one of them exists because some surface
        got that answer wrong on its own.

        IN_BOND IS MEMBERSHIP, NOT WEIGHT, and conflating them is why the phone
        app showed four legs carrying while the transport held exactly one. A
        tier-gated leg keeps whatever weight the policy last computed - the
        weight is real, it is just not being used - so any reader deciding
        "carrying" from weight alone reports legs that are switched off.
        Membership is the transport's own link table, which is the only place
        that knows. ...AND NOT HELD OUT FOR LATENCY: link membership alone
        stopped being sufficient when shedding arrived (#81), because a shed
        leg deliberately STAYS a link so it keeps getting keepalives and can
        measure its way back - removing it freezes its tail and it never
        recovers. It carries nothing, though, so reporting it as in the bond is
        this module's own failure from the other side. Observed live
        2026-08-09: `ethernet degraded rtt=2847.9 shed=True in_bond=True`.

        CONTRIBUTING IS ITS OWN FACT, computed exactly once (#26). A leg can be
        `in_bond=True` and `state="degraded"` while moving zero traffic - held
        to weight 0 by the anti-flap gate, or shed for latency, or simply
        demoted - and "degraded" reads as "still helping, a bit" to a human
        scanning the row. It is not. Every consumer of this status (the
        dashboard, the fleet hub, a phone) was re-deriving that distinction
        independently and inconsistently; this is the one place it is decided.

        ACTIVITY IS THE SAME FACT IN ONE WORD, because a reader scanning a list
        of legs does not combine two booleans (#26). WORK, NOT HEALTH, and that
        is the whole distinction: `state` answers "how is this leg", and its
        vocabulary - up, degraded, down - has no word for "fine, present, and
        moving nothing", so a leg held at weight 0 came out as `degraded`. Live
        on 2026-08-29 that was a leg with a slot in the bond, no RTT and zero
        weight for an hour of streaming, listed among the legs while the
        console said "2 of 4 carrying". The two fields stay orthogonal and both
        are published: a leg can be `degraded` AND `carrying` (12% loss and
        doing the work, which is one row, not two), or `up` AND `idle` (healthy
        and held out), and collapsing either pair loses the half a reader
        needs.

        BYTES ARRIVING IS THE THIRD HALF (#369), per CONTEXT.md. Weight is
        recomputed once a tick, so between ticks it can outlive the bytes that
        earned it. Same window as the DOWN branch of the packet probe, so the
        idle keepalive cadence cannot read as silence.

            carrying - in the bond with a real weight, bytes arriving, probation included
            idle     - in the bond, holding a slot, contributing nothing
            out      - not in the bond at all; `state` says why

        AND HOW LONG, IN SECONDS, NOT IN PASSES. A reader should not have to
        know the probe interval to tell whether "no reply" means five seconds
        or an hour (#26), and the streak fraction in a hold message says how
        much evidence has been gathered but nothing about how long the
        gathering has been going on - on 2026-09-11 the answer was "all day"
        for a fraction that read 1/8 (#61). Both are None when the leg is not
        in that state at all, never 0, because "not waiting" and "waiting for
        no time" are different things.
        """
        verdict = leg_verdict.judge(
            leg_verdict.LegFacts(
                linked=pid is not None
                and pid in self._transport_links
                and (path.last_leg or not self._withdrawn_for_loss(path)),
                shed_for_latency=path.shed_for_latency,
                weight=path.effective_weight,
                rx_age_s=self._leg_rx_age_s(pid),
                evicted=path.evicted,
            )
        )
        return {
            "in_bond": verdict.in_bond,
            "contributing": verdict.contributing,
            "activity": verdict.activity,
            # NOT the same as `state`. A leg here is not having a bad day, it
            # has never had a good one - see _flag_never_handshaked.
            "never_handshaked": path.never_handshaked,
            "no_reply_probes": path.no_reply_probes,
            "no_reply_elapsed_s": _elapsed_s(path.no_reply_since_ms),
            "held_out_elapsed_s": _elapsed_s(path.held_out_since_ms),
        }

    def _leg_facts(
        self,
        path: PathRuntime,
        link_totals: dict | None,
        *,
        gateways: dict[str, str] | None = None,
        overrides_by_leg: dict[str, dict[str, Any]] | None = None,
        peer_endpoints: dict[str, str | None] | None = None,
    ) -> status_doc.LegFacts:
        """One leg's row inputs, read now so the document build reads nothing.

        The two net reads here (`wg show` and the gateway table) are the only
        subprocesses behind a status read, and they happen before the build,
        never inside it (#374). `dialled` is READ FROM THE DECISION
        (_leg_remote), not recomputed, so `home_via_lan` cannot contradict the
        socket (#258).
        """
        pid = self._transport_ids.get(path.name)
        lan = net.lan_home_endpoint(path.local_ip, self.config.home.lan_endpoints)
        link_bytes = None
        if link_totals is not None and pid is not None:
            link_bytes = tuple(link_totals.get(pid, (0, 0)))
        if path.wg_iface:
            peer_endpoint = (
                peer_endpoints.get(path.wg_iface)
                if peer_endpoints is not None
                else net.wg_peer_endpoint(path.wg_iface)
            )
        else:
            peer_endpoint = None
        if path.interface:
            active_gateways = gateways if gateways is not None else net.wan_gateways()
            has_gateway = path.interface in active_gateways
        else:
            has_gateway = False
        all_overrides = overrides_by_leg if overrides_by_leg is not None else self._leg_store.load()
        endpoint = (path.config.relay_endpoint or "").strip()
        lease_s, relay_stats = self.dynamic.lease_snapshot(path.name, endpoint)
        return status_doc.LegFacts(
            base=path.to_dict(),
            effective_weight=path.effective_weight,
            effective_cost_class=path.effective_cost_class,
            peer_endpoint=peer_endpoint,
            has_gateway=has_gateway,
            relay_endpoint=endpoint,
            dialled=self._leg_remote(path, ("", 0)),
            lan_home_address=lan.address if lan else None,
            local_ip=path.local_ip or "",
            activity=self._leg_activity_facts(path, pid),
            overrides=dict(all_overrides.get(path.name) or {}),
            lease_s=lease_s,
            relay_stats=relay_stats,
            leg_report=self.dynamic.report_snapshot(path.name, endpoint),
            announced_by_device=self.dynamic.device_snapshot(path.name, endpoint),
            shadowed_interfaces=tuple(path.shadowed_interfaces),
            link_id=pid,
            linked=pid is not None and pid in self._transport_links,
            link_bytes=link_bytes,
        )

    def leg_report(self, name: str, endpoint: str = "") -> dict | None:
        """What the relay behind a dynamic leg says its own state is.

        The control pass reads this so a decision about a leg (dead-leg
        eviction, row 45) can record the relay's reason beside the router's own
        loss evidence. Read-only and from the current lease: None when the
        relay sent no valid report. Never a reason to evict by itself.
        """
        return self.dynamic.report_snapshot(name, endpoint)

    def _link_totals(self) -> dict | None:
        """The transport's per-link byte counters, or None when unreadable."""
        tr = getattr(self, "_transport", None)
        link_bytes = getattr(tr, "link_bytes", None)
        if link_bytes is None:
            return None
        try:
            return link_bytes()
        except Exception:  # noqa: BLE001
            return None

    def _path_status(self, path: PathRuntime) -> dict[str, Any]:
        """One leg's published row. See status_doc.path_status."""
        return status_doc.path_status(self._leg_facts(path, self._link_totals()))

    def _watchdog_facts(self) -> status_doc.WatchdogFacts:
        """Read the files the watchdog script writes.

        A missing file is simply "not tripped", never an error, because
        telemetry must not invent state it cannot see.
        """
        base = Path("/etc/zippie")
        recorded, window_start = self._read_rearm_file(base / "watchdog.rearms")
        return status_doc.WatchdogFacts(
            tripped=(base / "watchdog.tripped").is_file(),
            rearms_recorded=recorded,
            rearm_window_started_at=window_start,
            capped=(base / "watchdog.rearms.capped").is_file(),
            now=time.time(),
            window_s=WATCHDOG_REARM_WINDOW_S,
        )

    def _watchdog_state(self) -> dict[str, Any]:
        """The watchdog block. See status_doc.watchdog_state."""
        return status_doc.watchdog_state(self._watchdog_facts())

    @staticmethod
    def _read_rearm_file(path: Path) -> tuple[int, float | None]:
        """`<count> <window_start>` from the watchdog's budget file.

        Returns (0, None) for anything unreadable. A missing file is the
        ordinary case on a router that has never tripped, and a malformed one
        must not take the status endpoint down over a file the agent does not
        own - telemetry must not invent state it cannot see, and it must not
        stop answering either.

        A count with no timestamp yields (count, None), which is treated as a
        window that has not expired: without a start time there is no evidence
        the budget has reset, and over-reporting available budget is the more
        dangerous error of the two.
        """
        try:
            fields = path.read_text().split()
            count = int(fields[0])
        except (OSError, ValueError, IndexError):
            return 0, None
        try:
            return count, float(fields[1])
        except (ValueError, IndexError):
            return count, None

    def _economy_facts(
        self, transport_stats: dict[str, Any] | None
    ) -> status_doc.EconomyFacts | None:
        """The economy block's inputs; None without a packet transport."""
        if transport_stats is None:
            return None
        return status_doc.EconomyFacts(
            client_payload_bytes=int(transport_stats.get("client_payload_bytes", 0) or 0),
            idle=self._packet_is_idle(),
            probe_interval_s=self._transport_probe_interval_s(),
            persistent_keepalive_s=self._packet_keepalive_s,
            idle_persistent_keepalive_s=self._idle_persistent_keepalive_s(),
            # The check's own idle pace, so the projection can bill it at
            # what it costs while the bond is idle, not at the working
            # pace it leaves behind (#704).
            delivery_check_idle_interval_s=PACKET_PROVE_IDLE_S,
        )

    def _resolver_watchdog_snapshot_fields(self) -> dict[str, Any]:
        """Read resolver watchdog counters under the agent lock."""
        rw = getattr(self, "resolver_watchdog", None)
        if rw is None:
            return {
                "resolver_watchdog_last_check": None,
                "resolver_watchdog_restarts": 0,
                "resolver_watchdog_consecutive_failures": 0,
                "resolver_watchdog_last_result": None,
                "resolver_watchdog_last_failure": None,
                "resolver_watchdog_names_ok": None,
            }
        return {
            "resolver_watchdog_last_check": rw.last_check,
            "resolver_watchdog_restarts": rw.restarts,
            "resolver_watchdog_consecutive_failures": rw.consecutive_failures,
            "resolver_watchdog_last_result": rw.last_result,
            "resolver_watchdog_last_failure": rw.last_failure,
            "resolver_watchdog_names_ok": rw.names_ok,
        }

    def _links_behind_s(self) -> float | None:
        since = self._links_behind_since
        return None if since is None else round(time.monotonic() - since, 1)

    def _capture_status_memory(
        self,
    ) -> tuple[dict[str, Any], tuple[tuple[str, str | None, str | None, status_doc.LegFacts], ...]]:
        """Copy in-memory agent and per-leg state under `self._lock` with no I/O."""
        # Before the lock: an announce reads the neighbour table while it holds the
        # lease store, and a dead uplink must not wait for that to be withdrawn.
        reasons, reports, leased = self.dynamic.absent()
        with self._lock:
            transport = getattr(self, "_transport", None)
            stats = transport.stats_dict() if transport is not None else None
            totals = self._link_totals()
            captured_legs = tuple(
                (
                    p.name,
                    p.interface,
                    p.wg_iface,
                    self._leg_facts(
                        p,
                        totals,
                        gateways={},
                        overrides_by_leg={},
                        peer_endpoints={},
                    ),
                )
                for p in self.paths
            )
            names = {p.name for p in self.paths}
            # A phone that has just announced has a lease before it has a path.
            present = names | leased
            fields: dict[str, Any] = {
                "mode": self.config.policy.mode.value,
                "withdrawn": tuple(reasons),
                "withdrawn_reports": tuple(
                    item for item in sorted(reports.items()) if item[0] not in names
                ),
                "idle_phones": tuple(
                    item for item in self.phone_presence.idle().items() if item[0] not in present
                ),
                "datapath": self.config.policy.datapath.value,
                "transport_stats": stats,
                "datapath_engine": getattr(transport, "engine", None),
                "links_behind_s": self._links_behind_s(),
                "economy": self._economy_facts(stats),
                "metered_while_free": tuple(self._metered_while_free_last),
                "primary": self.primary,
                "pairing_requests": self.pairing.pending(),
                "uptime_s": time.time() - self._started,
                "home": self.config.home.endpoint,
                "home_ip": self._home_ip,
                "addr_monitor_alive": self.addr_monitor.alive,
                "addr_monitor_restarts": self.addr_monitor.restarts,
                "resolver_kicks": self._resolver.kicks,
                **self._resolver_watchdog_snapshot_fields(),
                "standdown": self._standdown.standing_down,
                "standdowns": self._standdown.standdowns,
                "standdown_recoveries": self._standdown.recoveries,
                "standdown_holds": self._standdown.holds,
                "standdown_reason": self._standdown.reason,
                "shaper_auto_rate": self.config.policy.shaper_auto_rate,
                "shaper_applied_kbit": self._shaper_applied_kbit,
                "upload_hold": self._upload_queue.status() if self._holds_uploads() else None,
                "config_meta": dict(self.config_meta),
            }
            return fields, captured_legs

    def status_snapshot(self) -> status_doc.StatusSnapshot:
        """Everything the status document says, with I/O performed outside the lock.

        In-memory agent state, transport counters, and per-leg runtime fields are
        captured once under `self._lock`, so `transport` and `economy` cannot
        disagree within one document. Disk and subprocess reads (`build_info`,
        watchdog files, `legs.json`, `wan_gateways`, `wg_peer_endpoint`) run
        after releasing `self._lock` so status reads never block failover.
        """
        build_data = build.build_info(config_sha256=self.config_meta.get("sha256"))
        fields, captured_legs = self._capture_status_memory()
        fields["bearer_rollback"] = self.bearer_rollback.state()
        watchdog = self._watchdog_facts()
        overrides_by_leg = self._leg_store.load() if captured_legs else {}
        gateways = net.wan_gateways() if any(iface for _, iface, _, _ in captured_legs) else {}
        configured = {
            name for name, _, _, _ in captured_legs if not self.leg_roster.is_dynamic(name)
        }
        # A goodbye under a configured leg's name says nothing about that leg.
        fields["withdrawn"] = tuple(g for g in fields["withdrawn"] if g[0] not in configured)
        wg_ifaces = dict.fromkeys(wg for _, _, wg, _ in captured_legs if wg)
        peer_endpoints = {wg: net.wg_peer_endpoint(wg) for wg in wg_ifaces}
        legs = tuple(
            replace(
                facts,
                peer_endpoint=peer_endpoints.get(wg_iface) if wg_iface else None,
                has_gateway=bool(iface and iface in gateways),
                overrides=dict(overrides_by_leg.get(name) or {}),
            )
            for name, iface, wg_iface, facts in captured_legs
        )
        return status_doc.StatusSnapshot(
            version=__version__,
            build=build_data,
            legs=legs,
            watchdog=watchdog,
            pid=os.getpid(),
            **fields,
        )

    def status_dict(self) -> dict[str, Any]:
        """The published status document (#374: built by status_doc)."""
        status = status_doc.build(self.status_snapshot())
        roster = Path(self.config.state_dir) / RELAY_FILE
        try:
            names = sorted(relay_bindings(roster.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return status
        except (OSError, ValueError):
            log.warning("declared relay names unavailable")
            return status
        status["declared_relays"] = names
        return status

    def _status_cache_ttl_s(self) -> float:
        probe_interval_s = self.config.policy.probe_interval_ms / 1000.0
        return max(2.0, probe_interval_s * 2.0)

    def _publish_status(self, status: dict[str, Any]) -> None:
        """Store the latest tick status without encoding until an HTTP client polls."""
        lock = getattr(self, "_status_cache_lock", None)
        if lock is None:
            return
        now = time.monotonic()
        with lock:
            self._published_status = (now, status, None, None)

    def invalidate_status_cache(self) -> None:
        """Drop the cached tick status so the next /api/status poll computes live state."""
        lock = getattr(self, "_status_cache_lock", None)
        if lock is None:
            return
        with lock:
            self._published_status = None

    def status_response(self, accept_encoding: str | None) -> tuple[bytes, str | None]:
        """Return (body, content_encoding) for /api/status, reusing the tick cache.

        JSON serialization and level-1 gzip compression happen lazily on the first
        HTTP hit under `_status_cache_lock`, never holding `self._lock`. Falls back
        to a live `status_dict()` when no tick has published yet, after invalidation,
        or once the published entry ages past `max(2.0, probe_interval_s * 2)`.
        """
        lock = getattr(self, "_status_cache_lock", None)
        if lock is not None:
            want_gzip = bool(accept_encoding and "gzip" in accept_encoding.lower())
            now = time.monotonic()
            ttl_s = self._status_cache_ttl_s()
            with lock:
                entry = self._published_status
                if entry is not None and (now - entry[0]) <= ttl_s:
                    published_ts, status, raw_bytes, gz_bytes = entry
                    if raw_bytes is None:
                        raw_bytes = json.dumps(status).encode("utf-8")
                    if want_gzip and len(raw_bytes) >= console.GZIP_MIN_BYTES:
                        if gz_bytes is None:
                            gz_bytes, _ = console.encode_body(raw_bytes, "gzip")
                        self._published_status = (published_ts, status, raw_bytes, gz_bytes)
                        return gz_bytes, "gzip"
                    self._published_status = (published_ts, status, raw_bytes, gz_bytes)
                    return raw_bytes, None
        return console.encode_json_body(self.status_dict(), accept_encoding)

    def write_status_file(self, status: dict[str, Any] | None = None) -> None:
        _, run = self._state_paths()
        path = run / "status.json"
        payload = json.dumps(self.status_dict() if status is None else status, indent=2)
        if net.dry_run():
            log.info("[dry-run] status:\n%s", payload)
            return
        path.write_text(payload, encoding="utf-8")

    def start_transport(self) -> None:
        """Run the per-packet datapath in its own thread.

        It has to be concurrent with the control loop: the control loop wakes
        about once a second to probe and re-weight, while the transport must
        forward every packet as it arrives. Running the forwarder inside the
        control loop would add a poll interval of latency to everything.

        Only the control loop mutates link membership -- the transport thread
        reads it. That keeps the locking trivial, and there is no path where a
        probe result and a packet send race for the same state.
        """
        from zippie import go_datapath

        outlives = self.config.policy.engine_outlives_agent
        engine_socket = self._state_paths()[1] / "datapath.sock"
        packet = self.config.policy.datapath is Datapath.PACKET
        if not (packet and outlives and self.config.policy.datapath_impl == "go"):
            # With the setting off, or another datapath, one that was left behind
            # would hold the port for minutes.
            go_datapath.end_left_engine(engine_socket)
        if not packet:
            return
        from zippie.auth import build_identity, parse_auth_level
        from zippie.classify import ClassifierConfig
        from zippie.datapath_port import make_datapath
        from zippie.go_datapath import GoEngine

        # THE HEADER-MAC RUNG, read from zippie.toml and actually passed. A
        # knob that stops at PolicyConfig is a knob nobody can turn (#50), and
        # for a security control that is worse than not having it - the config
        # would say the bond was authenticated while the wire said otherwise.
        #
        # build_identity RAISES on a level/key-file mismatch or a key file
        # readable by others. Letting that stop the agent is deliberate: the
        # alternative is falling back to unauthenticated, which is precisely
        # the state the operator was trying to leave.
        auth_level = parse_auth_level(self.config.policy.auth_level)
        identity = build_identity(
            auth_level,
            self.config.policy.auth_key_file,
            self.config.policy.auth_peer_id,
        )

        # THE CLASSIFIER CONFIG IS PASSED HERE, and until 2026-08-08 it was
        # not. Transport has taken a `classifier` argument since it was
        # written, nothing supplied one, so every router ran the constructor
        # defaults and no zippie.toml key could change them (#50).
        #
        # THROUGH THE SEAM (#376). The agent holds a DatapathPort, never the
        # Python Transport itself, and policy.datapath_impl picks the adapter.
        # "python" is the default, and its adapter is pure delegation, so every
        # argument below reaches Transport unchanged. "go" runs the Go engine as
        # a child process, and builds the same Transport if that keeps failing.
        self._transport = make_datapath(
            self.config.policy.datapath_impl,
            ("127.0.0.1", self.config.policy.transport_port),
            reorder_deadline_ms=self.config.policy.reorder_deadline_ms,
            max_reorder_deadline_ms=self.config.policy.max_reorder_deadline_ms,
            overtake_max_bytes=self.config.policy.overtake_max_bytes,
            deliver_at_once_on_one_leg=self.config.policy.deliver_at_once_on_one_leg,
            first_max_kbps=(
                self.config.policy.first_max_kbps if self.config.policy.first_devices else 0
            ),
            roam=self.config.policy.transport_roam,
            classifier=ClassifierConfig(
                duplicate_enabled=self.config.policy.duplicate_enabled,
                duplicate_max_bytes=self.config.policy.duplicate_max_bytes,
                duplicate_all=self.config.policy.duplicate_all,
            ),
            # Alongside the classifier config, not inside it: this one bounds
            # how many legs a duplicated packet costs (#51), which is a
            # scheduling decision. Passed for the same reason the classifier
            # finally is - a knob that stops at PolicyConfig is a knob nobody
            # can turn (#50).
            duplicate_fanout=self.config.policy.duplicate_fanout,
            adaptive_duplicate_loss_pct=self.config.policy.adaptive_duplicate_loss_pct,
            auth_level=auth_level,
            identity=identity,
            go_engine=GoEngine(
                socket_path=engine_socket,
                auth_key_file=self.config.policy.auth_key_file,
                takeover_after_ms=self.config.policy.takeover_after_ms,
                outlive_agent=outlives,
            ),
        )
        # Before the first pass: a leg that got another number would be another leg.
        taken = self._transport.take_over() if outlives else {}
        self._takeover_unproven = self._adopt_firewall = bool(taken)
        for name, pid in taken.items():
            self._transport_ids[name] = pid
            self._pid_owner[pid] = name
        self._transport_thread = threading.Thread(
            target=self._transport.run, name="zippie-transport", daemon=True
        )
        self._transport_thread.start()
        self._hold_tunnel_until = time.monotonic() + PACKET_TUNNEL_HOLD_S
        self._route_held_until = 0.0
        if taken:
            self._hold_tunnel_until = 0.0  # it is up
            self._hold_route_after_takeover()
        log.info(
            "per-packet datapath ACTIVE on 127.0.0.1:%s - point WireGuard here",
            self.config.policy.transport_port,
        )
        # ONE PROVER PER STREAM (#704): the prover is bound to the stream this
        # transport begins, so stop_transport ends exactly it and a verdict
        # from any other stream counts for nothing (see _new_prover_binding).
        stop, stream = self._new_prover_binding()
        threading.Thread(
            target=self._packet_prover, args=(stop, stream), name="zippie-prover", daemon=True
        ).start()
        self._start_relay_waker()

    def _standby_loop(self) -> None:
        # A sleeping radio can take a second to reply. Never block the control
        # loop or the much faster active waker on it.
        while not self._stop.wait(self._standby_interval):
            self._probe_standby()

    def _probe_standby(self) -> None:
        for leg in self._standby:
            if self._stop.is_set() or not self.dynamic.active_at(leg.name, leg.relay_endpoint):
                continue
            try:
                _, loss = net.ping_rtt_ms(
                    leg.host, interface=RELAY_BRIDGE, count=1, timeout_s=STANDBY_TIMEOUT_S, size=0
                )
                replied = loss == 0
            except (OSError, net.NetError) as exc:
                log.debug("standby echo failed for %s: %s", leg.name, exc)
                replied = False
            if any(current is leg for current in self._standby):
                self.dynamic.confirm_standby(leg, replied, self._standby_interval)

    def _start_relay_waker(self) -> None:
        settings = wake_settings(self.config.policy)
        if settings is None:
            return
        interval_s, idle_after_s = settings
        self._relay_waker = RelayWaker(
            self._transport,
            interval_s=interval_s,
            idle_after_s=idle_after_s,
            check_rounds=lambda: self._prover_rounds,
            check_round_bytes=PACKET_PROVE_ROUND_BYTES,
        )
        threading.Thread(
            target=self._relay_waker.run, name="zippie-relay-wake", daemon=True
        ).start()

    def _new_prover_binding(self) -> tuple[threading.Event, int]:
        """Bind one prover to the stream now live (#704).

        A fresh stop Event and a fresh stream token, the pair a prover is
        started with and keeps for its whole life. The set() first ends any
        prover an earlier stream left running, for a start that arrives
        without the stop that should precede it; the token move makes that
        ended prover's verdicts count for nothing even before its thread
        notices (see _record_bulk_ping).
        """
        previous_stop = getattr(self, "_prover_stop", None)
        if previous_stop is not None:
            previous_stop.set()
        self._prover_stop = threading.Event()
        self._prover_stream = getattr(self, "_prover_stream", 0) + 1
        return self._prover_stop, self._prover_stream

    def _prove_wait_s(self) -> float:
        """Seconds the prover sleeps before its next round - the loop's whole
        pace, in one place so a test can read it back.

        The route still to be earned: the hurry interval, untouched (#785).
        Earned with a clean streak and the bond idle: the check's idle pace
        (#704) - the ticket's "every 15 s while idle". Anything else - the
        first missed large ping in the streak, or the first client byte -
        puts the very next wait back at the working interval. The idle pace
        asks for both conditions at once, so a tunnel that is losing its
        large pings never gets the quiet, however idle it looks.
        """
        if not self._route_earned:
            return PACKET_PROVE_HURRY_S
        if self._bulk_ping_miss_streak == 0 and self._packet_is_idle():
            return PACKET_PROVE_IDLE_S
        return PACKET_PROVE_INTERVAL_S

    def _packet_prover(self, stop: threading.Event, stream: int) -> None:
        """Ask the bulk question the route gate judges by.

        Without the route, no client traffic crosses the tunnel, so a gate
        that waits for bulk delivery would wait forever - unless someone asks
        the tunnel a bulk-sized question. Every interval, and quicker while the
        route is still to be earned over a carrying leg, this pings the home
        tunnel address through the packet interface twice: once small, once at
        PACKET_PROVE_BULK_PAYLOAD. The large ping's own answer is the gate's
        whole evidence (see _record_bulk_ping): an answer means a full-size
        frame round-tripped through leg, home transport and reorder, and three
        in a row unanswered withdraw the route (#704). The small ping still
        rides every round; the check no longer has to fill a byte count. The
        pace itself is _prove_wait_s: the working interval, quicker while the
        route is still to be earned, and - only while idle with a clean
        streak - the slower idle pace an idle bond on a metered leg is
        owed (#704).

        BOUND TO THE STREAM IT PROVES (#704). The prover runs until the stop
        Event it was handed is set - stop_transport sets it when the stream
        ends - and every verdict it records names the stream token it was
        started for, so a round it had in flight when the stream ended counts
        for nothing (see _record_bulk_ping). Until this the thread ended only
        at agent shutdown while start_transport started another, so one
        restart left two provers writing the same miss count and a late
        answer for the old stream marking the new one.

        Runs on its own thread for the same reason telemetry does (the
        2026-08-02 lesson): a subprocess with a timeout has NO place on the
        control loop, because it blocks longest exactly when the bond is at
        its sickest. Failures are ignored wholesale - an unanswered ping IS
        the prover working, reporting a tunnel that cannot carry bulk by
        simply not answering.
        """
        hurried = 0
        due = 0.0
        while not stop.wait(self._prove_wait_s()):
            if self._route_earned:
                hurried = 0
            hurry = (
                not self._route_earned
                and hurried < PACKET_PROVE_HURRY_ROUNDS
                and self._a_leg_carries()
            )
            if not hurry and time.monotonic() < due:
                continue
            if self.config.policy.datapath is not Datapath.PACKET:
                continue
            if getattr(self, "_transport", None) is None:
                continue
            if not Path(f"/sys/class/net/{PACKET_IFACE}").exists():
                continue
            # Counted BEFORE the pings leave, so their bytes are never on the
            # transport's total without the round that explains them (#699).
            self._prover_rounds += 1
            hurried += hurry
            due = time.monotonic() + PACKET_PROVE_INTERVAL_S
            for size in (None, PACKET_PROVE_BULK_PAYLOAD):
                try:
                    rtt, _loss = net.ping_rtt_ms(
                        self.config.home.tunnel_ip,
                        interface=PACKET_IFACE,
                        count=1,
                        timeout_s=2,
                        size=size,
                    )
                except (OSError, net.NetError) as exc:
                    # The faults the ping itself documents: an unanswered ping IS
                    # a verdict, so only these are kept quiet. Anything else -
                    # a changed return shape above all - must fail loud here
                    # rather than wear the mask of a tunnel fault and mark
                    # every round a miss (#704 review).
                    log.debug("prover ping failed: %s", exc)
                    rtt = None
                if size == PACKET_PROVE_BULK_PAYLOAD:
                    self._record_bulk_ping(rtt is not None, stream)

    def _record_bulk_ping(self, answered: bool, stream: int | None = None) -> None:
        """One large ping's verdict, into the state the route gate reads.

        Called from the prover thread once per round, with the stream token
        the prover was started for. A verdict from any other stream counts
        for nothing (#704): stop_transport ends the old prover, but the round
        it had in flight when the stream ended can land its answer after the
        next stream has begun, and an answer for the OLD stream must not
        mark the NEW one. No token means the stream now live, the write a
        real prover's answered round makes, for a harness that drives the
        gate without one.

        An answer marks this transport stream as having proven bulk and
        clears the miss streak; a miss grows it, and the gate withdraws the
        route at PACKET_PROVE_BULK_MISS_STREAK. Judging by the ping's own
        answer is what closes the 2026-08-02 gap: small client traffic can no
        longer fill a byte count and hide a bulk failure, because no count is
        read at all.
        """
        if stream is not None and stream != self._prover_stream:
            return
        if answered:
            transport = getattr(self, "_transport", None)
            if self._takeover_unproven and transport is not None:
                # Whether the route was held or not, or the count would never go
                # back and every later restart would throw the clients off.
                self._takeover_unproven = False
                transport.proven()
            self._route_held_until = 0.0
            self._bulk_ping_miss_streak = 0
            self._bulk_ping_answered = True
            # When it landed, on the monotonic clock (see the field): the
            # gate wants this recent, so a prover that later ends or hangs
            # cannot leave this answer standing for ever (review of
            # b6986ea).
            self._bulk_ping_answered_monotonic = time.monotonic()
        else:
            self._bulk_ping_miss_streak += 1
        # The verdict IS the gate's input, so the cached answer moves with it
        # here and the prover's pace reacts the same instant instead of at the
        # next control pass's gate read (#704).
        self._route_earned = self._bulk_route_earned()

    def stop_transport(self) -> None:
        self._standby = ()
        self._tunnels.packet.forget()
        # ONE PROVER PER STREAM (#704): the token moves first, so a verdict
        # the old prover still had in flight lands on a token nothing reads
        # again, and the Event set ends the prover itself. Until this the
        # thread ended only at agent shutdown while start_transport started
        # another, so one restart left two provers writing the same miss
        # count and a late answer for the old stream marking the new one.
        self._prover_stream += 1
        self._prover_stop.set()
        self._takeover_unproven = False
        # A stopped stream has proven nothing; the next one re-earns the route
        # from zero, the same restart rule the delivered counters used to give.
        self._bulk_ping_answered = False
        self._bulk_ping_miss_streak = 0
        self._bulk_ping_answered_monotonic = None
        # The pace cache goes with them. It is read by the next prover's first
        # wait, before any gate read of the new stream, and left earned it
        # would open on the 5 s interval instead of the 0.5 s hurry (review of
        # b6986ea).
        self._route_earned = False
        waker = getattr(self, "_relay_waker", None)
        if waker is not None:
            waker.stop()
            self._relay_waker = None
        if getattr(self, "_transport", None) is None:
            return
        self._transport.close()
        self._transport = None

    def _record_home_ip_failure(self) -> None:
        self._home_ip_fail_streak += 1
        delay = min(
            _HOME_IP_FAIL_BACKOFF_INITIAL_S * (2 ** (self._home_ip_fail_streak - 1)),
            _HOME_IP_FAIL_BACKOFF_MAX_S,
        )
        self._home_ip_retry_at = time.monotonic() + delay

    def _all_direct_links_silent(self) -> bool:
        """True when at least one direct link is in the transport and none is answering."""
        transport = getattr(self, "_transport", None)
        if transport is None:
            return False
        direct_pids = [
            pid
            for path in self.paths
            if not (path.config.relay_endpoint or "").strip()
            for pid in (self._transport_ids.get(path.name),)
            if pid is not None and pid in self._transport_links
        ]
        if not direct_pids:
            return False
        return all(
            not leg_verdict.bytes_arriving(transport.link_rx_age_s(pid)) for pid in direct_pids
        )

    def _resolve_home_ip(self) -> str | None:
        """The home endpoint as an ADDRESS, resolved here and cached.

        This exists because `_home_ip` was declared and never assigned, so
        every transport link was handed the raw hostname as its remote - and
        `socket.sendto` resolves a hostname on EVERY CALL. Measured on the travel router
        2026-08-02: 0.569ms per send to a hostname against 0.040ms to an
        address, a 14x cost paid per datagram with a WARM cache, inside the
        single-threaded packet loop.

        That is not merely slow. When the bond degrades, DNS goes with it, so
        each send blocks longer, which starves the receive half of the same
        loop, which marks every leg silent, which takes the bond further down.
        The first live packet-mode cutover died exactly this way: 3510 sent,
        22 received, every leg "silent", watchdog tripped at 3 minutes.

        Resolution happens HERE, in the control loop, never in the datapath.
        The address is cached for `_HOME_IP_TTL_S`, and a failed lookup keeps
        the last known good one rather than falling back to a hostname - the
        endpoint is dynamic DNS, so a stale address is worth retrying against,
        while a hostname is a per-packet tax with no upside. Failed lookups
        back off exponentially so a hanging resolver cannot stall every tick.
        When every direct link is silent, the question comes early, under the
        same backoff (#841). A private answer to that early question is a login
        page's, and never replaces a public address.
        """
        now = time.monotonic()
        all_silent = self._all_direct_links_silent()
        early = bool(self._home_ip and (now - self._home_ip_at) < _HOME_IP_TTL_S)
        if early:
            if not all_silent:
                self._home_ip_fail_streak = 0
                self._home_ip_retry_at = float("-inf")
                return self._home_ip
            if (now - self._home_ip_at) < _HOME_IP_FAIL_BACKOFF_INITIAL_S:
                return self._home_ip
        if now < self._home_ip_retry_at:
            return self._home_ip
        host = self.config.home.endpoint
        if ":" in host and host.count(":") == 1:
            host = host.rsplit(":", 1)[0]
        try:
            ip = net.resolve_host(host)
        except Exception as exc:  # noqa: BLE001
            log.debug("home endpoint %s did not resolve: %s", host, exc)
            self._record_home_ip_failure()
            return self._home_ip
        if ip:
            if (
                early
                and self._home_ip
                and not net.is_private_v4(self._home_ip)
                and net.is_private_v4(ip)
            ):
                log.warning(
                    "home endpoint %s resolved to private %s during early re-resolve - keeping %s",
                    host,
                    ip,
                    self._home_ip,
                )
                self._record_home_ip_failure()
                return self._home_ip
            changed = ip != self._home_ip
            if changed:
                log.info("home endpoint %s -> %s", host, ip)
            self._persist_home_ip(ip)
            self._home_ip = ip
            self._home_ip_at = now
            if all_silent and not changed:
                self._record_home_ip_failure()
            else:
                self._home_ip_fail_streak = 0
                self._home_ip_retry_at = float("-inf")
        else:
            log.debug("home endpoint %s resolved to empty address", host)
            self._record_home_ip_failure()
        return self._home_ip

    def _persist_home_ip(self, ip: str) -> None:
        """Keep the address across reboots, unless it is obviously a hijack.

        A PRIVATE ADDRESS IS NEVER PERSISTED. net.is_private_v4 records why a
        home endpoint that resolves private means the LOOKUP was hijacked - a
        captive portal, or the dead Fi dongle on 2026-08-02 that answered every
        query with a sequential fake. Dialing that for the current run is
        existing behaviour and deliberately unchanged here; writing it to flash
        is not, because it would become the router's permanent idea of home and
        be dialled FIRST on every cold boot from then on. A bad lookup should
        cost one run, not every future one.

        Never fatal. Failing to persist costs a slow cold boot later; raising
        here would cost the bond now.
        """
        if net.dry_run():
            return
        if net.is_private_v4(ip):
            log.warning("home endpoint resolved to private %s - dialing it, not persisting", ip)
            return
        try:
            if self._home_store.save(ip):
                log.info("home address %s persisted for cold boot", ip)
        except OSError as exc:  # noqa: BLE001
            log.warning("could not persist home address %s: %s", ip, exc)

    def _drop_link(self, pid: int) -> None:
        """Remove one link and forget everything remembered about it.

        LOGGED, because transport.add_link logs at INFO and this did not. One
        sided transition logging is worse than none: `logread` showed
        `link up: ethernet via eth0` every few seconds with no matching down,
        which reads as a link flapping hard when the truth may be far quieter.
        A reader cannot tell an add from a re-add without the other half.
        """
        log.info("link down: pid %d removed from the transport", pid)
        self._transport.remove_link(pid)
        self._transport_links.discard(pid)
        self._link_remotes.pop(pid, None)
        self._link_devices.pop(pid, None)

    def _masquerade_ifaces(self) -> list[str]:
        """Tunnel interfaces LAN client traffic must be source-NAT'd onto.

        PACKET MODE HAS EXACTLY ONE, AND IT IS NOT A wg_iface. This list used to
        be built from `p.wg_iface`, which packet mode sets to None on every leg
        because it deletes the per-leg tunnels by design - so the list was
        always empty and ensure_firewall() created, flushed and filled the
        chains with nothing, every pass, forever.

        Found live 2026-08-04: a phone on the travel router's wifi read "no internet
        connection" while the router itself pinged out fine. That asymmetry is
        the tell - the router's own traffic sources from pbz0's address and
        routes home cleanly, while a LAN client's leaves as 10.99.0.x, which
        home has no route back to. It is verbatim the outage ensure_firewall's
        docstring exists to prevent.

        Third time a helper keyed on wg_iface has come up empty in packet mode;
        paths_in_active_tier was the first (see policy.packet_mode_legs).
        """
        if self.config.policy.datapath is Datapath.PACKET:
            # One virtual interface carries every leg, so there is nothing to
            # filter on weight: if the bond is up at all, this is the interface.
            return [PACKET_IFACE]
        return [p.wg_iface for p in self.paths if p.effective_weight > 0 and p.wg_iface]

    def _leg_remote(self, path: PathRuntime, default: tuple[str, int]) -> tuple[str, int]:
        """Where this leg's socket sends: a companion relay, a LAN-side home, or home.

        ORDER MATTERS. A companion relay_endpoint wins outright: that leg dials
        the PHONE, which is the hop that owns the cellular, and pointing it at
        home would just be this router's own uplink under another name.

        Only then the LAN pairing (#258). At home the WAN sits on the house LAN
        while `endpoint` is the house's own PUBLIC address - a hairpin the edge
        does not implement, so that leg has never carried a byte and every byte
        leaves over metered cellular with a free wire plugged in. A leg whose
        own address is inside a paired network dials home's LAN address instead.

        A malformed relay_endpoint falls back to the default rather than
        raising. A typo in one leg's address must not take the whole bond down
        on the next reconcile - the leg simply behaves as an ordinary one and
        says so in the log.
        """
        raw = (path.config.relay_endpoint or "").strip()
        if not raw:
            lan = net.lan_home_endpoint(path.local_ip, self.config.home.lan_endpoints)
            if lan:
                # The pairing's own port when it has one: the public port is a
                # FORWARD that does not exist inside the house.
                return (lan.address, lan.port or default[1])
            return default
        host, sep, port = raw.rpartition(":")
        if not sep or not host:
            log.warning("path %s: relay_endpoint %r is not host:port; using home", path.name, raw)
            return default
        try:
            return (host, int(port))
        except ValueError:
            log.warning("path %s: relay_endpoint %r has a bad port; using home", path.name, raw)
            return default

    def _reconcile_link(
        self, path: PathRuntime, pid: int, *, usable: bool, carrying: bool, remote: tuple[str, int]
    ) -> None:
        """Bring ONE link in line with what the control loop wants.

        Split out of sync_transport because that function had grown three
        interleaved decisions - membership, address changes, and weight - and
        reading any one of them meant holding the other two in your head.

        USABLE AND CARRYING ARE DIFFERENT QUESTIONS, and conflating them makes
        shedding absorbing. `usable` is "may this be a transport link at all" -
        false for a leg with no interface or one the tier gate excluded, and
        those leave the transport entirely. `carrying` is "may payload go down
        it", which a leg shed for latency fails while remaining a link.

        A leg REMOVED from the transport gets no keepalives (send_keepalives
        walks the link table), so it stops being probed, so `path.rtt_ms` goes
        None, so `update_rtt_tail` returns early and its tail freezes at the
        value that got it shed - forever. It would never rejoin. The transport
        already solved this for its own health flag and says so: "Probing only
        healthy links would make unhealthy absorbing - a leg demoted once could
        never produce the evidence needed to come back."
        """
        from zippie.datapath_port import LinkEndpoint

        if usable and pid in self._transport_links:
            remote_changed = self._link_remotes.get(pid) != remote
            device_changed = self._link_devices.get(pid) != path.interface
            if remote_changed or device_changed:
                # Dynamic DNS moved the home endpoint or the path swapped
                # interfaces. A link cannot be re-pointed or re-bound in place,
                # so rebuild it.
                if remote_changed:
                    log.info("link %s: home moved to %s, rebuilding", path.name, remote[0])
                if device_changed:
                    log.info(
                        "link %s: interface changed %s -> %s, rebuilding",
                        path.name,
                        self._link_devices.get(pid),
                        path.interface,
                    )
                self._drop_link(pid)

        if not usable:
            if pid in self._transport_links:
                # A standby or dead link leaves the transport entirely, so it
                # cannot be selected even by a stale weight.
                self._drop_link(pid)
            return

        if pid not in self._transport_links:
            attached = self._transport.add_link(
                LinkEndpoint(
                    path_id=pid,
                    name=path.name,
                    device=path.interface,
                    remote=remote,
                    # NO FLOOR. max(1, ...) forced a leg the policy had
                    # deliberately held out of the bond - weight 0, "held out until
                    # proven" - into the transport with weight 1, where it took a
                    # share of real traffic and dropped all of it.
                    weight=path.effective_weight if carrying else 0,
                    max_kbps=path.config.max_kbps,
                )
            )
            if attached is False:
                self._link_refused = True
                return
            self._transport_links.add(pid)
            self._link_remotes[pid] = remote
            self._link_devices[pid] = path.interface

        # ALWAYS, INCLUDING THE PASS THAT ADDED THE LINK. This used to be the
        # `elif` arm of the add, so a newly added link never had its health set
        # until the NEXT pass - a leg admitted and shed on the same pass would
        # carry a full probe interval of real traffic before anything stopped
        # it. add_link takes a weight but has no opinion about health.
        #
        # Weight 0 AND health false for a shed leg. HEALTH IS THE ONE THAT
        # STOPS TRAFFIC - scheduler.healthy_paths is what send_payload picks
        # from, so an unhealthy link takes no sprayed copy and no duplicate.
        #
        # The weight is belt-and-braces, and until #92 it did not actually land:
        # Scheduler.set_weight floored it at 1, so this 0 arrived as a 1 on
        # every pass. Harmless for shedding, because health had already excluded
        # the leg - but it silently leaked ~1% of sprayed traffic to anything
        # held out on WEIGHT alone, which is how the join gate holds a flapping
        # leg. Fixed there; the claim is true now.
        self._transport.set_link_weight(pid, path.effective_weight if carrying else 0)
        alive = path.last_leg or path.state is not PathState.DOWN
        self._transport.set_link_health(pid, carrying and alive)

    def _log_leg_exclusions(self, gated: list[PathRuntime], active: set[str]) -> None:
        """Say WHY a leg is not carrying, naming the right gate.

        Two gates reach the same outcome and want different fixes: the tier gate
        means somebody set a tier, latency shedding means the link is bad. A leg
        dropped for latency reported as "tier gate excludes" sends the reader to
        legs.json hunting an override that does not exist.

        Edge-triggered - only when the set CHANGES - because this runs every
        pass and a steady state is not news. #67 was an hour of a household on
        one phone's cellular with nothing anywhere saying a leg had been
        dropped.
        """
        gated_names = {p.name for p in gated}
        # The join gate, not the tier gate, holds a better leg on trial.
        tier = min((p.config.tier for p in gated), default=0)
        eligible = {
            p.name
            for p in self.paths
            if p.interface
            and p.config.enabled
            and p.state is not PathState.DOWN
            and not (policy.on_trial(p) and p.config.tier < tier)
        }
        tier_excluded = eligible - gated_names
        bloat_excluded = gated_names - active
        excluded = (tier_excluded, bloat_excluded)
        if excluded == getattr(self, "_leg_exclusions", None):
            return
        self._leg_exclusions = excluded
        if tier_excluded:
            tiers = {p.name: p.config.tier for p in self.paths if p.name in tier_excluded}
            log.warning(
                "tier gate excludes %s (tiers %s) - carrying tier is %s",
                sorted(tier_excluded),
                tiers,
                min((p.config.tier for p in self.paths if p.name in active), default="none"),
            )
        if bloat_excluded:
            # The tail, not the average - the average is what made this
            # invisible in the first place. Over `gated`, not the carrying set:
            # that is what update_shed_state compared against, and a log quoting
            # a different denominator than the decision used is worse than none.
            tails = {
                p.name: round(p.rtt_tail_ms or 0.0) for p in self.paths if p.name in bloat_excluded
            }
            best = min((p.rtt_tail_ms for p in gated if p.rtt_tail_ms is not None), default=None)
            log.warning(
                "shed %s for latency: tail %s ms vs best tail %s ms in tier "
                "(loss is not the signal here - a bufferbloated leg loses "
                "nothing)",
                sorted(bloat_excluded),
                tails,
                round(best) if best is not None else "unknown",
            )

    def _flag_never_handshaked(self) -> None:
        """Name the leg that has transmitted and has never once been answered.

        This is a DIFFERENT FACT from PathState, deliberately kept beside it
        rather than folded into it. `degraded` is where a leg lands when it
        used to work and got worse; a leg that has never completed a round trip
        is not degraded, it is pointed somewhere nothing is listening. The two
        want opposite fixes - one is "the network is bad", the other is "this
        was never going to work" - and PathState cannot say both, because it is
        also the input to `_STATE_RANK`, the transition machine and the weight
        rules. Adding a member there would change how the bond BEHAVES in order
        to change what it SAYS, which is backwards.

        Found live on the travel router 2026-08-17 (#204): the ethernet leg had sent 403618
        bytes, received 0, loss 100%, for nine hours, reporting `degraded` the
        whole time. Nothing distinguished it from a leg having a bad afternoon.
        The cause was a NAT hairpin - the travel router was plugged into the
        same house it was trying to tunnel to, dialling that house's own public
        address - which is exactly the class of mistake this state can name and
        `degraded` never could.
        """
        transport = getattr(self, "_transport", None)
        if transport is None:
            return
        try:
            counts = transport.link_bytes()
        except Exception:  # noqa: BLE001
            # Telemetry must never take the control loop down, and an
            # unreadable counter is "unknown", not "zero" - leaving every flag
            # untouched is the only honest response.
            return
        for path in self.paths:
            pid = self._transport_ids.get(path.name)
            tx, rx = counts.get(pid, (0, 0)) if pid is not None else (0, 0)
            # A FAIR CHANCE FIRST. Flagging on the first datagram would accuse
            # every leg of being dead during the second between its first
            # keepalive going out and the reply arriving. The floor is bytes
            # rather than passes so it does not have to be re-tuned when the
            # probe interval changes.
            never = not path.has_ever_answered and tx >= NEVER_HANDSHAKED_MIN_TX_BYTES and rx == 0
            if never == path.never_handshaked:
                continue
            path.never_handshaked = never
            # EDGE-TRIGGERED. This runs every pass and the condition persists
            # for as long as the leg is misconfigured, so an unconditional line
            # would bury the event it reports under thousands of copies of
            # itself - the same reason _log_leg_exclusions is edge-triggered.
            if never:
                log.warning(
                    "leg %s has NEVER been answered: %d bytes sent, 0 received, "
                    "no keepalive ever returned. This is not a degraded leg, it "
                    "is a leg pointed at something that is not listening - check "
                    "the endpoint it dials rather than the quality of the link",
                    path.name,
                    tx,
                )
            else:
                log.info("leg %s completed its first round trip", path.name)

    def _packet_is_idle(self) -> bool:
        """No CLIENT packet for idle_after_s. The agent's own delivery check
        pings through the tunnel every few seconds and the transport counts
        those bytes as client data, because it cannot tell them apart - a
        plain client-idle clock would therefore never pass idle_after_s
        while the check runs. The clock here discounts what the check can
        account for, the same arithmetic the relay waker uses (#701)."""
        transport = getattr(self, "_transport", None)
        activity = getattr(self, "_packet_client_activity", None)
        stats_get = getattr(transport, "stats_dict", None)
        if transport is None or activity is None or stats_get is None:
            return False
        now = time.monotonic()
        stats = stats_get()
        activity.sample(
            now,
            int(stats.get("client_payload_bytes", 0) or 0),
            getattr(self, "_prover_rounds", 0),
        )
        return activity.idle_for_s(now) >= max(0.0, self.config.policy.idle_after_s)

    def _transport_probe_interval_s(self) -> float:
        # The active rate, idle or not (#701): a backed-off idle probe made
        # the route gate judge the tunnel on stale evidence, which is how a
        # dead route stayed cached on 2026-08-02. Idle spend is saved where
        # it is cheap, in _idle_persistent_keepalive_s.
        return max(0.2, self.config.policy.probe_interval_ms / 1000.0)

    def _idle_persistent_keepalive_s(self) -> int:
        active = max(0, self.config.home.persistent_keepalive)
        if active == 0:
            return 0
        return max(active, self.config.policy.idle_persistent_keepalive)

    def _sync_idle_cadence(self) -> None:
        transport = getattr(self, "_transport", None)
        if transport is None:
            return
        idle = self._packet_is_idle()
        desired_keepalive = (
            self._idle_persistent_keepalive_s() if idle else self.config.home.persistent_keepalive
        )
        if desired_keepalive != self._packet_keepalive_s:
            try:
                net.set_wg_persistent_keepalive(
                    PACKET_IFACE,
                    self.config.home.server_public_key,
                    desired_keepalive,
                )
            except net.NetError as exc:
                # Retry on the next tick. A failed economy transition must not
                # interrupt link reconciliation or probing.
                log.warning("could not change packet keepalive cadence: %s", exc)
            else:
                self._packet_keepalive_s = desired_keepalive

        now = time.monotonic()
        if not idle:
            transport.send_keepalives()
            self._last_transport_probe_at = now
            return
        if now - self._last_transport_probe_at < self._transport_probe_interval_s():
            return
        transport.send_keepalives()
        self._last_transport_probe_at = now

    def _withdrawn_for_loss(self, path: PathRuntime) -> bool:
        # A stale link has no measured RTT. Keep that withdrawal unchanged.
        return (
            path.state is PathState.DOWN
            and path.rtt_ms is not None
            and path.loss_pct >= self.config.policy.failover_loss_pct
        )

    def _keep_loss_probe(
        self, path: PathRuntime, pid: int, remote: tuple[str, int], tier: int | None
    ) -> bool:
        """Keep measuring a loss withdrawal without allowing payload.

        Closing an answering socket discards its RTT. The next pass then
        sees a new link awaiting transport and awards recovery credit even
        while the loss window is still over the failover threshold.
        """
        # An EVICTED leg stays a link so keepalives keep reaching it and it can
        # earn its way back; it is never carrying (weight 0, out of the bond).
        if not path.evicted and not self._withdrawn_for_loss(path):
            return False
        # Never a reserve while a better leg carries: it is the one with the data
        # limit. The other way round the socket has to stay, or the better leg
        # comes back unmeasured on the next pass and the two take turns (#775).
        if not path.evicted and tier is not None and path.config.tier > tier:
            return False
        if (
            not path.config.enabled
            or not path.interface
            or pid not in self._transport_links
            or self._link_devices.get(pid) != path.interface
            or self._link_remotes.get(pid) != remote
        ):
            return False
        endpoint = path.config.relay_endpoint
        if not endpoint:
            return True
        return any(
            leg.name == path.name and leg.relay_endpoint == endpoint for leg in self.dynamic.live()
        )

    def sync_transport(self, tunnels: TunnelPass | None = None) -> None:
        """Push the control loop's view of the links into the transport.

        Membership is reconciled rather than rebuilt: tearing down and
        recreating every socket each second would reset the retransmit ring and
        drop packets in flight, which is precisely what the bond exists to
        avoid. The per-link work lives in _reconcile_link.
        """
        if getattr(self, "_transport", None) is None:
            return

        self._flag_never_handshaked()

        # packet_mode_legs, NOT paths_in_active_tier: the latter requires a
        # per-leg wg_iface, which packet mode does not have by design. Using it
        # here added zero links on the first live cutover and the transport
        # reported `no_path: 13` - 13 datagrams accepted from WireGuard with
        # nowhere to send any of them.
        # TWO GATES, REPORTED SEPARATELY. Taken in the order the policy applies
        # them: the tier gate decides which legs are eligible at all, then
        # shedding drops any of those whose latency tail dwarfs its peers.
        #
        # They are computed apart ONLY so the log can name the real reason. A
        # leg dropped for bufferbloat that gets reported as "tier gate excludes"
        # sends the next reader to legs.json to look for an override that does
        # not exist - and #67 is precisely the issue where a leg left the bond
        # and nothing said why.
        gated = policy.tier_legs(self.paths)
        carrying = policy.carrying_legs(gated)
        gated_names = {p.name for p in gated}
        active = {p.name for p in carrying}
        tier = self._carrying_tier(carrying)
        self._log_leg_exclusions(gated, active)
        # Resolved ONCE per pass, not once per path: it is the same endpoint for
        # every leg, and the whole point of caching it is to keep name lookups
        # away from anything hot.
        home = self._resolve_home_ip() or self.config.home.endpoint
        # BEFORE the links, so that a leg which stops carrying keeps its socket. A phone
        # refuses a new port for five seconds (#734).
        self._sync_reserves(tier, home)
        self._link_refused = False

        for path in self.paths:
            # NOT enumerate(): the index is a seat in a list that shrinks when a
            # leg leaves, and handing that out collided two live legs (#163).
            pid = self._allocate_transport_pid(path.name)
            # Per PATH, not hoisted: the fallback chain ends in path.port, so a
            # leg with its own port keeps it.
            default_remote = (home, self.config.policy.home_port or path.port or 51820)
            # A phone leg dials its own LAN endpoint. The same destination
            # check applies to a link retained only for keepalives.
            remote = self._leg_remote(path, default_remote)
            member = path.name in gated_names and path.interface is not None
            # A better leg on trial is a link without payload: it can only prove
            # itself on probes, while the reserve carries (#775).
            better = tier is not None and path.config.tier < tier
            live = path.interface is not None and path.state is not PathState.DOWN
            live = live and path.config.enabled
            trial = better and live and policy.on_trial(path)
            self._reconcile_link(
                path,
                pid,
                usable=member or trial or self._keep_loss_probe(path, pid, remote, tier),
                carrying=path.name in active or path.last_leg,
                remote=remote,
            )

        if not self._link_refused and getattr(self._transport, "links_applied", True):
            self._links_behind_since = None
        elif self._links_behind_since is None:
            self._links_behind_since = time.monotonic()

        if self.config.policy.engine_outlives_agent:
            self._transport.pass_complete()

        # AFTER membership is reconciled, so a leg adopted this pass is probed
        # this pass instead of waiting a full tick to start proving itself.
        if self._pass_datapath(tunnels) is Datapath.PACKET:
            self._sync_idle_cadence()
            if self._standby_interval and gated:
                self._sync_standby(gated[0].config.tier)
            else:
                self._standby = ()
            self._sync_relay_waker()

    def _sync_reserves(self, tier: int | None, home: str) -> None:
        """Hand the engine the next tier, for the gap between silence and our verdict.

        They are not links here: the engine keeps them silent, so there is nothing to
        judge, and the tier rules above still decide who carries for good.
        """
        policy_config = self.config.policy
        if policy_config.datapath_impl != "go" or policy_config.takeover_after_ms <= 0:
            return
        from zippie.datapath_port import LinkEndpoint

        waiting = [
            p
            for p in self.paths
            if tier is not None
            and p.config.tier > tier
            and p.config.enabled
            and p.interface
            and p.state is not PathState.DOWN
            and not p.evicted
        ]
        following = min((p.config.tier for p in waiting), default=None)
        self._transport.set_reserves(
            [
                LinkEndpoint(
                    path_id=self._allocate_transport_pid(p.name),
                    name=p.name,
                    device=p.interface,
                    remote=self._leg_remote(p, (home, policy_config.home_port or p.port or 51820)),
                    weight=0,
                    max_kbps=p.config.max_kbps,
                )
                for p in waiting
                if p.config.tier == following
            ]
        )

    @staticmethod
    def _carrying_tier(carrying: list[PathRuntime]) -> int | None:
        """The tier that carries by right, or None.

        A last leg does not count: it carries for want of a better one, and must not
        take the probes away from the reserve that could replace it (#781).
        """
        return next(
            (p.config.tier for p in carrying if p.effective_weight > 0 and not p.last_leg), None
        )

    def _sync_standby(self, tier: int) -> None:
        standby = []
        for leg in self.dynamic.live():
            path = self._dynamic_paths.get(leg.name)
            if not path or path.interface != RELAY_BRIDGE or not path.config.enabled:
                continue
            if path.config.relay_endpoint != leg.relay_endpoint:
                continue
            pid = self._transport_ids.get(leg.name)
            if pid not in self._transport_links and path.config.tier > tier:
                standby.append(leg)
            elif leg.expires_at > leg.lease_until and pid in self._transport_links:
                # After promotion, only actual returns on this link may carry
                # existing grace forward. Never start grace on a primary.
                age = self._transport.link_rx_age_s(pid)
                if self._link_remotes.get(pid) != (leg.host, leg.port):
                    continue
                fresh = age is not None and age < PACKET_LINK_STALE_S
                self.dynamic.confirm_standby(leg, fresh, self._standby_interval, promoted=True)
        self._standby = tuple(standby)

    def _sync_relay_waker(self) -> None:
        """Tell the waker which transport links are phones on the local network.

        EVERY RELAY LINK, INCLUDING ONE SHED FOR LATENCY. A sleeping phone is
        slow because it sleeps, so waking only the legs that carry would hold a
        shed phone at the very latency that keeps it out. A leg the tier gate
        excludes gets slower local echoes from the standby loop instead.

        Only a leg that really dials its relay: a malformed relay_endpoint falls
        back to home (see _leg_remote), and home is not a phone.
        """
        waker = getattr(self, "_relay_waker", None)
        if waker is None:
            return
        legs = []
        for path in self.paths:
            relay_host = (path.config.relay_endpoint or "").strip().rpartition(":")[0]
            pid = self._transport_ids.get(path.name)
            if not is_private_v4(relay_host) or pid not in self._transport_links:
                continue
            device = self._link_devices.get(pid)
            if device and self._link_remotes[pid][0] == relay_host:
                legs.append(WakeLeg(pid, path.name, relay_host, device))
        waker.set_legs(legs)

    def console_token(self) -> str:
        """Shared secret for WRITES to the console.

        READS ARE OPEN and stay that way - the status page is the thing people
        actually look at, and putting a token in front of it would mean pasting
        one into a phone before you could see whether your internet works.

        WRITES ARE NOT. This endpoint changes tiers, weights and caps, so an
        unauthenticated one would let anything on the LAN - a guest, a smart
        TV, anything joining the travel router's wifi - silently re-route the
        household's traffic or switch a leg off.

        Generated on first use rather than configured, so the secure path is
        the one that happens by default. 0600 because it sits on a router whose
        filesystem is readable by anything that gets a shell.
        """
        path = Path(self.config.state_dir) / "console_token"
        try:
            token = path.read_text().strip()
            if token:
                return token
        except OSError:
            pass
        token = secrets.token_urlsafe(24)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(token + "\n")
            path.chmod(0o600)
            log.info("console write token generated at %s", path)
        except OSError as exc:
            log.warning("could not persist console token: %s", exc)
        return token

    def discovery_roster(self) -> list[dict[str, Any]]:
        """Each paired device's discovery key under its stored client id.

        One entry per device that completed pairing, each from that device's
        own secret (zippie/device_keys.py, #470). Never a secret, and never a
        key derived from the console token.
        """
        return self.device_keys.roster()

    def issue_device_key(self, name: str) -> dict[str, Any] | None:
        """A fresh discovery credential for the phone that just paired.

        None when the key store cannot be trusted. Pairing still hands back
        the console token, as it did before per-device keys existed, so a
        damaged file costs the phone its proofs and nothing else.
        """
        try:
            return self.device_keys.issue(name)
        except (DeviceKeyStoreError, OSError, ValueError) as exc:
            log.error("no discovery key issued name=%r: %s", name, exc)
            return None

    def set_leg_fields(self, name: str, fields: dict[str, Any]) -> dict[str, Any]:
        """Apply an operator edit and make it take effect immediately.

        Persisted BEFORE it is applied. If the process dies between the two,
        the edit survives and is applied at the next start - the other order
        would take effect once and vanish, which is the worse failure because
        it looks like it worked.
        """
        if not any(p.name == name for p in self.paths):
            raise KeyError(name)
        entry = self._leg_store.update(name, fields)
        self.apply_leg_overrides()
        # Otherwise a freshly-typed label (or a freshly-cleared one) would not
        # show until the next control tick - a repeater leg's auto_label is
        # computed independently of apply_leg_overrides (#153, see
        # apply_auto_labels's docstring) and nothing else re-derives it here.
        self.apply_auto_labels()
        # Same reasoning, same shape, for cost_class (#25): typing a
        # cost_class override (or clearing one) must win or hand control back
        # to the derivation immediately, not after the next tick.
        self.apply_auto_cost_class()
        self.invalidate_status_cache()
        return entry

    def series_payload(self, since: int | None) -> dict[str, Any]:
        """The /api/series document, newest points since `since` (epoch ms).

        CAPPED HERE AND NOWHERE ELSE. The store keeps its full resolution for
        internal readers; only the HTTP surface has to cross a WAN, and only it
        pays for the size.
        """
        return self._series.to_dict(since, max_points=DEFAULT_SERIES_MAX_RESPONSE_POINTS)

    def bootstrap_probe_active(self) -> bool:
        """Whether the local Android HTTP 204 bootstrap probe is currently armed."""
        probe = getattr(self, "_bootstrap_probe", None)
        return bool(probe and probe.active)

    def _any_leg_carrying(self) -> bool:
        if self.config.policy.datapath is Datapath.PACKET:
            for path in self.paths:
                pid = self._transport_ids.get(path.name)
                if self._leg_activity_facts(path, pid)["contributing"]:
                    return True
            return False
        return any(
            path.effective_weight > 0
            and path.state in {PathState.UP, PathState.DEGRADED}
            and not path.never_handshaked
            and (path.rx_bytes > 0 or (path.rx_bps or 0) > 0)
            for path in self.paths
        )

    def _sync_bootstrap_probe(self) -> None:
        probe = getattr(self, "_bootstrap_probe", None)
        if probe is None:
            return
        probe.sync(any_leg_carrying=self._any_leg_carrying())

    def start_dashboard(self) -> None:
        # Ensure <state_dir>/console_token exists with 0600 permissions before
        # any HTTP write request arrives so SSH setup can read it immediately.
        self.console_token()
        # The console reaches the agent only through console.ConsoleSeam, which
        # this class satisfies as it stands (#374).
        _install_dashboard_listeners(
            self,
            console.make_handler(
                self,
                device_records=self.config.dashboard_device_records,
                state_dir=self.config.state_dir,
            ),
        )

    def stop_dashboard(self) -> None:
        for server in (self._https, self._http):
            if server:
                server.shutdown()
                server.server_close()
        self._https = None
        self._http = None

    def loop_once(self) -> None:
        self._tick_station_cache = {}
        try:
            with net.default_route_snapshot(), net.iwinfo_snapshot():
                try:
                    wifi.auto_join_configured(self.config.paths, self.wifi_secrets)
                except Exception as exc:  # noqa: BLE001
                    log.debug("wifi join pass: %s", exc)
                # OVERRIDES ONLY. load_usage_state() used to be called here, once per
                # tick, and it assigns usage_gb from the file - so every tick threw away
                # whatever had accrued since the last flush, and only a single tick's
                # delta ever survived. A 30 MB transfer recorded as 100 KB.
                #
                # It was harmless for as long as the file never existed. Making the
                # accounting work is what turned it into a bug, which is the usual way
                # a latent one surfaces.
                # Reconcile first so new legs and their announcement baselines
                # exist before applying or clearing overrides on this tick.
                self.reconcile_dynamic_legs()
                self.apply_leg_overrides()
                # AFTER overrides and BEFORE policy, both deliberately. Overrides carry
                # the cycle day this reads, and apply_policy is what recomputes
                # over_soft_limit - so a leg whose period just ended is un-demoted on
                # the same tick rather than staying demoted until the next one.
                self.roll_usage_period()
                self.match_interfaces()
                # AFTER match_interfaces, same tick: needs this pass's path.interface
                # to know which radio to ask, and re-deriving every tick (rather than
                # once, on change) is what makes a repeater's label follow the live
                # association without an agent restart (#153).
                self.apply_auto_labels()
                # Same tick, same reason (#25): a repeater's cost has to follow the
                # live association exactly as promptly as its label does, and BEFORE
                # ensure_tunnels/apply_policy/sample_counters so the weighting they
                # compute and the usage they attribute this pass both see the
                # derived class rather than lagging it by one tick.
                self.apply_auto_cost_class()
                # EXPLICIT FROM HERE ON (#375): ensure_tunnels says what it did
                # as a TunnelPass, and each later step that depends on it is
                # handed that pass rather than re-deriving it from agent state.
                tunnels = self.ensure_tunnels()
                self.probe_paths(tunnels)
                router_paths = tuple(
                    p for p in self.paths if not self.leg_roster.is_dynamic(p.name)
                )
                names = self._isp_name_resolver.update(
                    (
                        path.name,
                        path.interface,
                        path.local_ip,
                        path.state in {PathState.UP, PathState.DEGRADED},
                    )
                    for path in router_paths
                )
                for path in self.paths:
                    if not self.leg_roster.is_dynamic(path.name):
                        path.isp_name = names.get(path.name)
                self.sample_counters(tunnels)
                self.apply_policy(tunnels)
                # AFTER apply_policy, same tick: needs this pass's contributing/
                # effective_weight facts to know which legs to sum, and AFTER
                # sample_counters so it sees this pass's rx_bps/tx_bps rather than
                # lagging them by one tick, the same ordering apply_auto_cost_class
                # above already follows for the same reason (#41).
                self._update_bond_shaper_rate()
                self._tell_upload_queue()
                self.sync_transport(tunnels)
                # In the TICK, not inside sync_transport, which returns early in route
                # mode. Resolution health is exactly as interesting there - route mode
                # is where the hijacked lookup was found - and gating it on the packet
                # datapath left home_endpoint_private reading 0 forever, which is the
                # same as no signal at all. Cached behind a TTL, so this is a dict
                # lookup on all but one tick in five minutes.
                self._resolve_home_ip()
                self._sync_bootstrap_probe()
                wd = getattr(self, "_resolver_watchdog", None)
                if wd is not None:
                    try:
                        if wd.run_once(force=False):
                            self.telemetry.emit_count("resolver_watchdog_restart", 1, [])
                    except Exception:  # noqa: BLE001
                        log.exception("resolver watchdog tick failed")
                status = self.status_dict()
                self._publish_status(status)
                self.write_status_file(status)
                self.telemetry.emit_status(status)
        finally:
            self._tick_station_cache = None

    def run(self, *, once: bool = False) -> None:
        self.prepare_dirs()
        self.load_usage_state()
        net.ensure_sysctl()
        self.start_dashboard()
        self.start_transport()
        if self._standby_interval and self.config.policy.datapath is Datapath.PACKET:
            threading.Thread(target=self._standby_loop, name="relay-standby", daemon=True).start()
        self.addr_monitor.start()
        if not net.dry_run():
            # Also when it is off: a former agent may have left one behind.
            if self._holds_uploads():
                self._upload_queue.start()
            else:
                self._upload_queue.clear_leftover()
        log.info(
            "zippie agent starting mode=%s paths=%s home=%s",
            self.config.policy.mode.value,
            [p.name for p in self.paths],
            self.config.home.endpoint,
        )
        try:
            while not self._stop.is_set():
                try:
                    self.loop_once()
                except Exception as exc:  # noqa: BLE001
                    log.exception("loop error: %s", exc)
                if once:
                    break
                # Rate-limited inside the store, so calling it every tick is
                # cheap and means a crash loses at most one interval of
                # accounting rather than the whole month.
                self.accumulate_usage()
                self.save_usage_state()
                interval = max(0.2, self.config.policy.probe_interval_ms / 1000.0)
                self._stop.wait(interval)
        finally:
            # THE WRITE THAT ACTUALLY MATTERS. A router in a car is unplugged,
            # not shut down politely, but a clean stop is the one chance to
            # record the full month - and skipping it here is exactly how the
            # counter came to be read-only in the first place.
            try:
                self.save_usage_state(force=True)
            except Exception as exc:  # noqa: BLE001
                log.warning("final usage flush failed: %s", exc)
            self.addr_monitor.stop()
            if self._holds_uploads():
                self._upload_queue.stop()
            probe = getattr(self, "_bootstrap_probe", None)
            if probe is not None:
                probe.disarm()
            # The Go engine is a process of its own: without this it would only
            # stop once this one is gone.
            self.stop_transport()
            self.stop_dashboard()
            # A restart ended between down and up leaves the interface down, and the
            # next agent never saw it with a route.
            if not self.finish_uplink_repair(UPLINK_REPAIR_STOP_S):
                log.warning("stopping while an uplink repair still runs")

    def request_stop(self) -> None:
        self._stop.set()


def config_fingerprint(config_path: str | None) -> dict[str, str]:
    """Resolve + hash the config file THIS process is about to run on."""

    from zippie.config import resolve_config_path
    from zippie import build

    try:
        path = resolve_config_path(config_path)
        return {
            "path": str(path),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "repo_sha256": build.normalized_config_fingerprint(path),
        }
    except FileNotFoundError:
        return {}


def load_wifi_secrets(path: str | Path | None) -> dict[str, str]:
    if not path:
        default = Path("/etc/zippie/wifi-secrets.json")
        path = default if default.is_file() else None
    if not path:
        return {}
    p = Path(path)
    if not p.is_file():
        return {}
    data = json.loads(p.read_text(encoding="utf-8"))
    return {str(k): str(v) for k, v in data.items()}


def run_agent(
    config_path: str | None = None,
    *,
    once: bool = False,
    wifi_secrets_path: str | None = None,
) -> BondAgent:
    cfg = load_config(config_path)
    secrets = load_wifi_secrets(wifi_secrets_path)
    agent = BondAgent(cfg, wifi_secrets=secrets, config_meta=config_fingerprint(config_path))

    def _sig(_signum: int, _frame: Any) -> None:
        log.info("signal received, stopping")
        agent.request_stop()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    agent.run(once=once)
    return agent
