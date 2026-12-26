"""What an idle packet bond does and says about itself (#260, #701)."""

from __future__ import annotations

import inspect
import re
from pathlib import Path

import pytest

from zippie import agent as agent_mod
from zippie import net
from zippie.agent import BondAgent, projected_idle_mb_per_day
from zippie.config import load_toml, parse_config
from zippie.datapath import FLAG_KEEPALIVE, FLAG_KEEPALIVE_REPLY, HEADER_LEN, Frame
from zippie.models import PathState
from zippie.transport import LinkEndpoint, Transport


class _IdleTransport:
    def __init__(self, idle_s: float = 120.0) -> None:
        self.idle_s = idle_s
        self.link_age_s = 0.0
        self.probes = 0
        self.links = set()
        self.payload_bytes = 0
        self.totals = {}

    def client_idle_for_s(self):
        return self.idle_s

    def send_keepalives(self):
        self.probes += 1

    def add_link(self, endpoint):
        self.links.add(endpoint.path_id)

    def remove_link(self, path_id):
        self.links.discard(path_id)

    def forget_link(self, path_id):
        pass

    def set_link_weight(self, path_id, weight):
        pass

    def set_link_health(self, path_id, healthy):
        pass

    def link_rx_age_s(self, path_id):
        return self.link_age_s

    def link_rtt_ms(self, path_id):
        return None

    def link_loss_pct(self, path_id):
        return None

    def link_bytes(self):
        return self.totals

    def stats_dict(self):
        return {"client_payload_bytes": self.payload_bytes, "client_idle_s": self.idle_s}


def _agent(tmp_path):
    cfg = parse_config(
        {
            "agent": {"state_dir": str(tmp_path), "run_dir": str(tmp_path / "run")},
            "home": {
                "endpoint": "home.example",
                "server_public_key": "server-key",
                "persistent_keepalive": 3,
            },
            "policy": {
                "datapath": "packet",
                "mode": "aggregate",
                "probe_interval_ms": 1000,
                "idle_after_s": 60,
                "idle_persistent_keepalive": 25,
            },
            "paths": [
                {"name": "cell", "interface": "eth0", "cost_class": "metered"},
                {"name": "wan", "interface": "eth1", "cost_class": "free"},
            ],
        }
    )
    bond = BondAgent(cfg)
    bond.prepare_dirs()
    bond._resolve_home_ip = lambda: "203.0.113.9"
    for path in bond.paths:
        path.interface = path.config.match.interface
        path.state = PathState.UP
        path.effective_weight = 100
    return bond


class _Clock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _drive(bond, clock, seconds, client_bytes_per_s=0, checks=True):
    """Control passes one second apart, as on the router, with the agent's own
    delivery check every PACKET_PROVE_INTERVAL_S beside any client traffic."""
    for _ in range(seconds):
        clock.t += 1.0
        if checks and clock.t % agent_mod.PACKET_PROVE_INTERVAL_S == 0:
            bond._prover_rounds += 1
            bond._transport.payload_bytes += agent_mod.PACKET_PROVE_ROUND_BYTES
            bond._transport.idle_s = 0.0
        if client_bytes_per_s:
            bond._transport.payload_bytes += client_bytes_per_s
            bond._transport.idle_s = 0.0
        bond.sync_transport()


@pytest.fixture
def driven(tmp_path, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(agent_mod.time, "monotonic", clock)
    keepalives = []
    monkeypatch.setattr(
        net,
        "set_wg_persistent_keepalive",
        lambda _iface, _peer, seconds: keepalives.append(seconds),
    )
    bond = _agent(tmp_path)
    bond._transport = _IdleTransport()
    return bond, clock, keepalives


def test_an_idle_bond_is_probed_at_the_active_rate(driven):
    """#701: slower idle probes throw a healthy leg out on a lossy link and
    blind the shed rule, so every control pass probes, idle or not."""
    bond, clock, _ = driven
    _drive(bond, clock, 120)
    assert bond.status_dict()["economy"]["idle"] is True

    before = bond._transport.probes
    _drive(bond, clock, 30)

    assert bond._transport.probes - before == 30
    assert bond.status_dict()["economy"]["probe_interval_ms"] == 1000


def test_the_delivery_check_does_not_count_as_client_use(driven):
    bond, clock, _ = driven
    _drive(bond, clock, 120)
    assert bond._transport.idle_s == 0.0, "the transport's own clock is reset by the check"
    assert bond.status_dict()["economy"]["idle"] is True

    _drive(bond, clock, 5, client_bytes_per_s=20_000)
    assert bond.status_dict()["economy"]["idle"] is False

    _drive(bond, clock, 50)
    assert bond.status_dict()["economy"]["idle"] is False, "idle before idle_after_s was up"
    _drive(bond, clock, 30)
    assert bond.status_dict()["economy"]["idle"] is True


def test_light_client_traffic_beside_the_delivery_check_is_not_idle(driven):
    bond, clock, _ = driven
    _drive(bond, clock, 120, client_bytes_per_s=600)
    assert bond.status_dict()["economy"]["idle"] is False


def test_a_bond_is_not_called_idle_before_it_was_watched_that_long(driven):
    bond, clock, _ = driven
    assert bond.status_dict()["economy"]["idle"] is False
    _drive(bond, clock, 59)
    assert bond.status_dict()["economy"]["idle"] is False
    _drive(bond, clock, 5)
    assert bond.status_dict()["economy"]["idle"] is True


def test_a_restarted_transport_does_not_hide_client_traffic(driven):
    """Its byte total starts again from zero, below the last one seen."""
    bond, clock, _ = driven
    _drive(bond, clock, 120, client_bytes_per_s=20_000)
    bond._transport.payload_bytes = 0
    _drive(bond, clock, 120, client_bytes_per_s=2_000)
    assert bond.status_dict()["economy"]["idle"] is False


def test_only_the_wireguard_keepalive_slows_while_idle(driven):
    bond, clock, keepalives = driven
    _drive(bond, clock, 120)
    assert keepalives == [25]

    _drive(bond, clock, 5, client_bytes_per_s=20_000)
    assert keepalives == [25, 3], "real traffic did not restore active keepalive cadence"


def test_console_reports_client_payload_to_metered_spend_ratio(tmp_path):
    bond = _agent(tmp_path)
    transport = _IdleTransport()
    transport.payload_bytes = 200
    bond._transport = transport
    bond._transport_ids = {"cell": 0, "wan": 1}
    bond._transport_links = {0, 1}
    transport.totals = {0: (700, 300), 1: (9000, 1000)}

    economy = bond.status_dict()["economy"]

    assert economy["client_payload_bytes"] == 200
    assert economy["client_payload_estimated"] is True
    assert economy["metered_bytes"] == 1000
    assert economy["metered_amplification"] == 5.0


def test_console_states_which_bytes_definition_it_reports(tmp_path):
    """#183 AC4: a future comparison of metered_bytes against a carrier bill
    must know whether the IPv4+UDP headers are in the number."""
    from zippie.transport import LINK_BYTES_DEFINITION

    bond = _agent(tmp_path)
    transport = _IdleTransport()
    bond._transport = transport
    bond._transport_ids = {"cell": 0, "wan": 1}
    bond._transport_links = {0, 1}

    assert bond.status_dict()["economy"]["bytes_definition"] == (LINK_BYTES_DEFINITION)


def _console_economy_keys() -> set[str]:
    """Every `e.<key>` the console's economy line reads from the status JSON.

    The console is dashboard/static/index.html, served by the agent itself;
    it is the only reader of status_dict()["economy"] outside the tests."""
    import re
    from pathlib import Path

    html = (Path(__file__).resolve().parents[3] / "dashboard" / "static" / "index.html").read_text()
    start = html.index("if (s.economy) {")
    end = html.index("economy.hidden = false;", start)
    return set(re.findall(r"\be\.([a-z_]+)", html[start:end]))


def test_console_page_renders_the_bytes_definition(tmp_path):
    """#183 AC4, end to end: the field existing in the status JSON is not the
    console stating it. The page must actually render it, and every key the
    page reads must still exist (a renamed key reads `undefined` silently)."""
    bond = _agent(tmp_path)
    bond._transport = _IdleTransport()
    bond._transport_ids = {"cell": 0, "wan": 1}
    bond._transport_links = {0, 1}
    served = set(bond.status_dict()["economy"])

    read = _console_economy_keys()

    assert "bytes_definition" in read
    assert read <= served, f"console reads keys the agent no longer serves: {sorted(read - served)}"


def test_three_metered_idle_legs_project_below_100_mb_per_day():
    achieved = projected_idle_mb_per_day(metered_legs=3, probe_interval_s=1.0, keepalive_s=25)
    assert round(achieved, 2) == 24.11
    assert achieved < 100


def test_idle_projection_docstring_matches_accounted_packet_bytes():
    documentation = inspect.getdoc(projected_idle_mb_per_day)

    assert documentation is not None
    assert "RTT-hint bytes" in documentation
    assert "2 * (HEADER_LEN + _IPV4_UDP_HEADER_BYTES) + 2" in documentation
    assert "accounted separately" in documentation


_ROUTER_TOML = Path(__file__).resolve().parents[2] / "gl-mt3000" / "zippie.toml"


def test_router_toml_idle_floor_comment_matches_the_projection():
    """#235: the deployed config's idle comment is arithmetic about
    the projection above. Every number in it must follow from the code and
    from the settings right below it, or it drifts the way "about 51 B/s"
    once did (3 legs x (19 + 17) B / 2 s was 54 B/s)."""
    text = _ROUTER_TOML.read_text(encoding="utf-8")
    comment = " ".join(
        line.lstrip("# ").strip() for line in text.splitlines() if line.startswith("#")
    )
    claim = re.search(
        r"about (\d+) transport bytes/s \((\d+) legs x a (\d+) B request and "
        r"(\d+) B reply every (\d+) s\), or ([\d.]+) MB/day including IPv4/UDP "
        r"headers and one (\d+) s WireGuard keepalive",
        comment,
    )
    assert claim, "the idle comment in zippie.toml no longer states the floor"
    rate, legs, request, reply, every_s, mb_day, keepalive_s = claim.groups()
    legs, request, reply, every_s = int(legs), int(request), int(reply), int(every_s)

    policy = parse_config(load_toml(_ROUTER_TOML)).policy
    assert every_s * 1000 == policy.probe_interval_ms
    assert int(keepalive_s) == policy.idle_persistent_keepalive
    assert request == HEADER_LEN + 2  # framed probe plus the 2-byte RTT hint
    assert reply == HEADER_LEN
    assert int(rate) == legs * (request + reply) // every_s
    projected = projected_idle_mb_per_day(legs, float(every_s), int(keepalive_s))
    assert mb_day == f"{projected:.2f}"


def test_live_wireguard_keepalive_is_changed_without_rebuilding(monkeypatch):
    commands = []
    monkeypatch.setattr(net, "run_or_dry", lambda args, **kw: commands.append(args))

    net.set_wg_persistent_keepalive("pbz0", "server-key", 25)

    assert commands == [
        [
            "wg",
            "set",
            "pbz0",
            "peer",
            "server-key",
            "persistent-keepalive",
            "25",
        ]
    ]


def test_the_idle_setting_can_never_increase_keepalive_traffic(tmp_path):
    bond = _agent(tmp_path)
    bond._transport = _IdleTransport()
    bond.config.home.persistent_keepalive = 30
    bond.config.policy.idle_persistent_keepalive = 10

    assert bond._idle_persistent_keepalive_s() == 30


# ---------------------------------------------------------------------------
# #183: the idle floor is proven against MEASURED bytes, not the formula.
#
# The old test pinned projected_idle_mb_per_day()'s arithmetic. That cannot
# see the wire change shape, the header accounting change, or the cadence
# change - which is exactly how a 13.62 MB/day saving went unnoticed against
# a 3,920 MB/day burn. This harness drives the REAL emission path
# (send_keepalives -> _pack -> _send_on -> link_bytes) over fake sockets at
# the idle cadence for a simulated day, answers every probe so the rx
# accounting in _credit_leg is measured too, and pins the total.


class _FakeSocket:
    """Records datagrams; can be fed inbound ones, like a real UDP socket."""

    def __init__(self, device=None, bind=None):
        self.device = device
        self.bind = bind
        self.sent: list[tuple[bytes, tuple]] = []
        self._inbox: list[tuple[bytes, tuple]] = []

    def sendto(self, data, addr):
        self.sent.append((data, addr))
        return len(data)

    def recvfrom(self, _n):
        if not self._inbox:
            raise BlockingIOError()
        return self._inbox.pop(0)

    def deliver(self, data, addr):
        self._inbox.append((data, addr))

    def setblocking(self, _):
        pass

    def setsockopt(self, *_a):
        pass

    def close(self):
        pass

    def fileno(self):
        return -1

    def getsockname(self):
        return self.bind or ("127.0.0.1", 0)


class _Key:
    def __init__(self, fileobj, data):
        self.fileobj = fileobj
        self.data = data


class _FakeSelector:
    def __init__(self):
        self._registered = {}

    def register(self, fileobj, _events, data):
        self._registered[id(fileobj)] = (fileobj, data)

    def unregister(self, fileobj):
        self._registered.pop(id(fileobj), None)

    def select(self, _timeout=0):
        return [(_Key(f, d), 1) for f, d in self._registered.values() if getattr(f, "_inbox", None)]

    def close(self):
        self._registered.clear()


_IDLE_LEGS = 3
# The router's control pass, which is what schedules probes, idle or not. Read
# from its config, so a cadence change there shows up here as a wrong total.
_IDLE_PROBE_S = parse_config(load_toml(_ROUTER_TOML)).policy.probe_interval_ms / 1000.0


def _idle_transport():
    """A real Transport over fake sockets: what it emits is real framing."""
    created = []

    def factory(device=None, bind=None):
        sock = _FakeSocket(device, bind)
        created.append(sock)
        return sock

    return Transport(
        ("127.0.0.1", 51820),
        socket_factory=factory,
        selector_factory=_FakeSelector,
        _clock=_Clock(),
        epoch=0x183,
    )


def _run_idle_tick(t, socks, remote):
    """Execute one keepalive probe-and-reply round across all legs."""
    t.send_keepalives()
    for pid, sock in enumerate(socks):
        for data, _addr in sock.sent:
            probe = Frame.unpack(data)
            # Fail loud, not weird: if send_keepalives() ever emits
            # anything but a probe, say so here rather than letting an
            # unpack of garbage blow up the harness somewhere obscure.
            assert probe.flags & FLAG_KEEPALIVE, (
                f"send_keepalives emitted a non-probe datagram: flags={probe.flags:#x}"
            )
            reply = t._pack(
                Frame(
                    seq=probe.seq,
                    path_id=pid,
                    payload=b"",
                    flags=FLAG_KEEPALIVE | FLAG_KEEPALIVE_REPLY,
                    epoch=t._epoch,
                )
            )
            sock.deliver(reply, (remote[0], remote[1] + pid))
        del sock.sent[:]
    t.run_once()


def _leg_byte_deltas(before, after):
    return {pid: (tx - before[pid][0], rx - before[pid][1]) for pid, (tx, rx) in after.items()}


def _simulate_idle_day(t, probe_interval_s=_IDLE_PROBE_S):
    """Emit a simulated idle day through the real transport; return the
    measured metered bytes from link_bytes().

    Every probe is answered by the fake far end, so both the tx accounting in
    _send_on and the rx accounting in _credit_leg are exercised - the same
    two counters whose meaning changed under legacy no. 261.

    Tick 0 runs cold-start (before any leg has an RTT sample). Subsequent
    post-RTT ticks are verified to add an identical per-leg (tx, rx) byte
    delta and probe count across a steady-state window, then scaled across
    the remaining ticks of the 86,400 s day.
    """
    remote = ("203.0.113.10", 51900)
    for pid in range(_IDLE_LEGS):
        t.add_link(LinkEndpoint(pid, f"leg{pid}", None, (remote[0], remote[1] + pid)))
    socks = [t._socks[pid] for pid in range(_IDLE_LEGS)]
    ticks = int(86400 / probe_interval_s)
    steady_window = 5
    measured_ticks = min(ticks, 1 + steady_window)

    # Cold-start tick (tick 0, no RTT sample yet).
    _run_idle_tick(t, socks, remote)
    cumulative_totals = dict(t.link_bytes())
    cumulative_sent = t.stats.sent

    # Ticks 1..steady_window: verify post-RTT per-tick deltas are constant.
    steady_deltas = None
    steady_sent_delta = 0
    for _ in range(measured_ticks - 1):
        _run_idle_tick(t, socks, remote)
        cur_totals = dict(t.link_bytes())
        deltas = _leg_byte_deltas(cumulative_totals, cur_totals)
        sent_delta = t.stats.sent - cumulative_sent
        if steady_deltas is None:
            steady_deltas = deltas
            steady_sent_delta = sent_delta
        else:
            assert deltas == steady_deltas, (
                f"steady-state per-leg byte delta drifted: {deltas} != {steady_deltas}"
            )
            assert sent_delta == steady_sent_delta, (
                f"steady-state probe count drifted: {sent_delta} != {steady_sent_delta}"
            )
        cumulative_totals = cur_totals
        cumulative_sent = t.stats.sent

    # cumulative_totals and cumulative_sent already include all `measured_ticks`
    # executed ticks (1 cold-start tick + `measured_ticks - 1` steady ticks).
    remaining_steady_ticks = ticks - measured_ticks
    measured_bytes = sum(tx + rx for tx, rx in cumulative_totals.values())
    per_tick_bytes = sum(tx + rx for tx, rx in steady_deltas.values()) if steady_deltas else 0
    total_bytes = measured_bytes + remaining_steady_ticks * per_tick_bytes
    total_probes = cumulative_sent + remaining_steady_ticks * steady_sent_delta
    return total_bytes, total_probes


def test_idle_day_measures_emitted_wire_bytes():
    """#183 AC1: the idle floor is proven against bytes the transport actually
    emitted and accounted, not the projection formula's return value.

    The pinned total breaks if the probe wire format changes, if the
    IPv4+UDP header accounting changes, or if the cadence changes - the three
    things the old formula-only test could not see move. Update the pin
    deliberately when any of those changes on purpose; do not "fix" the test
    by recomputing it from the formula.
    """
    t = _idle_transport()
    measured, probes_sent = _simulate_idle_day(t)
    assert probes_sent == _IDLE_LEGS * int(86400 / _IDLE_PROBE_S)
    # 11.66 MB/day until #232 (skew-aware NACK delay) began carrying the
    # leg's 2-byte RTT in every probe once that leg has an RTT sample:
    # 3 legs x 43,200 probes x 2 bytes = 0.26 MB/day. 11.92 until #701 retired
    # the 2 s idle cadence. Both re-pinned on
    # purpose - the case this test exists to surface.
    assert round(measured / 1_000_000, 2) == 23.85
