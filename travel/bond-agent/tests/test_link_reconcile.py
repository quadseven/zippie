"""The link reconciler: the control loop's link table, pushed into the transport (#375).

Two halves.

The characterization half drives the PUBLIC BondAgent calls a tick makes
(sync_transport, reconcile_dynamic_legs, _allocate_transport_pid through the
agent) against a real constructor and a recording transport. It was written
against the behavior before the link table moved into zippie/link_reconcile.py
and pins the behavior the move had to keep.

The interface half drives zippie.link_reconcile.LinkReconciler directly through
the in-memory host adapter, with no agent and no transport.
"""

from __future__ import annotations

from zippie.config import parse_config
from zippie.datapath_port import LinkEndpoint
from zippie.models import PathState


LAN_IP = "10.99.0.1"  # leak-guard-allow
PHONE_A = "10.99.0.151"  # leak-guard-allow
PHONE_A_MOVED = "10.99.0.188"  # leak-guard-allow
TUNNEL_CIDR = "10.66.0.10/24"  # leak-guard-allow


class _Reasm:
    stats = type("S", (), {"held": 0, "max_held": 0})()


class _RecordingTransport:
    def __init__(self):
        self.links = {}
        self.weights = {}
        self.health = {}
        self.removed = []
        self.forgotten = []
        self.reassembler = _Reasm()

    def add_link(self, ep: LinkEndpoint):
        self.links[ep.path_id] = ep
        self.weights[ep.path_id] = ep.weight

    def remove_link(self, pid):
        self.links.pop(pid, None)
        self.removed.append(pid)

    def forget_link(self, pid):
        self.forgotten.append(pid)

    def set_link_weight(self, pid, weight):
        self.weights[pid] = weight

    def set_link_health(self, pid, healthy):
        self.health[pid] = healthy

    def send_keepalives(self):
        pass


def _agent(tmp_path):
    from zippie.agent import BondAgent

    return BondAgent(
        parse_config(
            {
                "agent": {
                    "private_key": "cGtleQ==",
                    "state_dir": str(tmp_path),
                    "run_dir": str(tmp_path / "run"),
                },
                "home": {
                    "endpoint": "203.0.113.1:51900",
                    "server_public_key": "c2VydmVy",
                    "address_cidr": TUNNEL_CIDR,
                    "ports": [51900],
                },
                "policy": {"datapath": "packet", "transport_port": 51830, "mode": "aggregate"},
                "paths": [
                    {"name": "ethernet", "interface": "eth0", "tier": 1},
                    {"name": "hotspot", "interface": "wlan0", "tier": 1},
                ],
            }
        )
    )


def _wired(tmp_path, monkeypatch):
    a = _agent(tmp_path)
    t = _RecordingTransport()
    a._transport = t
    monkeypatch.setattr(a, "_resolve_home_ip", lambda: "203.0.113.1")
    for p, iface in zip(a.paths, ("eth0", "wlan0")):  # noqa: B905 - py39 has no strict=
        p.interface = iface
        p.state = PathState.UP
        p.loss_pct = 0.0
        p.effective_weight = 100
    return a, t


# ============================================================ characterization


def test_sync_transport_adds_carrying_links_and_reports_change(tmp_path, monkeypatch):
    a, t = _wired(tmp_path, monkeypatch)
    change = a.sync_transport()
    assert set(change.added) == {0, 1}
    assert change.removed == ()
    assert set(t.links) == {0, 1}
    assert t.health[0] is True and t.health[1] is True
    assert t.weights[0] == 100 and t.weights[1] == 100


def test_sync_transport_removes_unusable_and_keeps_shed_as_unhealthy(tmp_path, monkeypatch):
    a, t = _wired(tmp_path, monkeypatch)
    a.sync_transport()
    bad = a.paths[0]
    bad.state = PathState.DOWN
    bad.shed_for_latency = True
    bad.effective_weight = 0
    # A shed leg stays in transport but unhealthy/weight 0; a leg with no
    # interface is removed entirely.
    a.paths[1].interface = None
    change = a.sync_transport()
    bad_pid = a._transport_ids["ethernet"]
    good_pid = a._transport_ids["hotspot"]
    assert good_pid in change.removed
    assert bad_pid in t.links
    assert t.health[bad_pid] is False
    assert t.weights[bad_pid] == 0
    assert good_pid not in t.links


class _Link:
    def __init__(self, ifname, ipv4="192.0.2.10"):
        self.ifname = ifname
        self.has_v4 = True
        self.ssid = None
        self.operstate = "UP"
        self.ipv4 = ipv4


def test_reconcile_dynamic_legs_drops_moved_transport_link(tmp_path, monkeypatch):
    a, t = _wired(tmp_path, monkeypatch)
    from zippie import agent as agent_mod

    monkeypatch.setattr(
        agent_mod.net,
        "list_links",
        lambda: [_Link("eth0"), _Link("wlan0"), _Link("br-lan", LAN_IP)],
    )
    monkeypatch.setattr(agent_mod.net, "wan_gateways", lambda: {})
    a.dynamic.announce(name="phone", host=PHONE_A, port=51999, lease_s=45)
    a.reconcile_dynamic_legs()
    a.match_interfaces()
    phone = next(p for p in a.paths if p.name == "phone")
    phone.state = PathState.UP
    phone.loss_pct = 0.0
    phone.effective_weight = 100
    a.sync_transport()
    pid = a._transport_ids["phone"]
    assert pid in t.links

    a.dynamic.announce(name="phone", host=PHONE_A_MOVED, port=51999, lease_s=45)
    a.reconcile_dynamic_legs()
    assert "phone" not in a._transport_ids
    assert pid not in t.links


def test_allocate_transport_pid_is_stable_and_recycles_with_forget(tmp_path, monkeypatch):
    a, t = _wired(tmp_path, monkeypatch)
    pid0 = a._allocate_transport_pid("ethernet")
    assert a._allocate_transport_pid("ethernet") == pid0

    # Free pid0 by dropping ethernet, then allocate for a new name.
    a._transport_ids.pop("ethernet")
    a._transport_links.discard(pid0)
    pid_new = a._allocate_transport_pid("newleg")
    assert pid_new == pid0
    assert t.forgotten == [pid0]


def test_sync_transport_returns_empty_without_transport(tmp_path):
    a = _agent(tmp_path)
    a._transport = None
    change = a.sync_transport()
    assert change.added == () and change.removed == () and change.updated == ()


# ============================================================ interface


def _reconciler():
    from zippie.link_reconcile import LinkReconciler, MemoryLinkHost

    host = MemoryLinkHost()
    return LinkReconciler(host), host


def _path(name, iface="eth0", weight=100, state=PathState.UP):
    from zippie.config import parse_config

    cfg = parse_config(
        {
            "agent": {"private_key": "cGtleQ=="},
            "home": {
                "endpoint": "203.0.113.1:51900",
                "server_public_key": "c2VydmVy",
                "address_cidr": TUNNEL_CIDR,
                "ports": [51900],
            },
            "paths": [{"name": name, "interface": iface}],
        }
    )
    p = __import__("zippie.models", fromlist=["PathRuntime"]).PathRuntime(
        name=name, config=cfg.paths[0]
    )
    p.interface = iface
    p.effective_weight = weight
    p.state = state
    return p


def test_reconciler_adds_updates_and_removes_through_memory_host(tmp_path):
    rec, host = _reconciler()
    paths = [_path("a"), _path("b", iface="eth1")]
    change = rec.sync(
        paths,
        gated_names={"a", "b"},
        carrying_names={"a", "b"},
        home="203.0.113.1",
        remote_for=lambda p: ("203.0.113.1", 51900),
    )
    assert set(change.added) == {0, 1}
    assert host.health[0] is True and host.weights[1] == 100

    paths[1].interface = None
    change = rec.sync(
        paths,
        gated_names={"a", "b"},
        carrying_names={"a", "b"},
        home="203.0.113.1",
        remote_for=lambda p: ("203.0.113.1", 51900),
    )
    assert 1 in change.removed
    assert 1 not in host.links


def test_reconciler_rebuilds_link_when_remote_changes(tmp_path):
    rec, host = _reconciler()
    paths = [_path("a")]
    remote = [("203.0.113.1", 51900)]
    rec.sync(
        paths,
        gated_names={"a"},
        carrying_names={"a"},
        home="203.0.113.1",
        remote_for=lambda p: remote[0],
    )
    remote[0] = ("203.0.113.2", 51900)
    change = rec.sync(
        paths,
        gated_names={"a"},
        carrying_names={"a"},
        home="203.0.113.2",
        remote_for=lambda p: remote[0],
    )
    assert 0 in change.removed and 0 in change.added
    assert host.links[0].remote == ("203.0.113.2", 51900)


def test_reconciler_pid_stable_across_removal_and_recycle(tmp_path):
    rec, host = _reconciler()
    paths = [_path("a"), _path("b", iface="eth1")]
    rec.sync(
        paths,
        gated_names={"a", "b"},
        carrying_names={"a", "b"},
        home="203.0.113.1",
        remote_for=lambda p: ("203.0.113.1", 51900),
    )
    pid_a = rec._transport_ids.get("a")
    rec.drop_path("a")
    assert rec._transport_ids.get("a") is None
    # New leg takes recycled pid and forgets old owner.
    paths2 = [_path("c", iface="eth2"), _path("b", iface="eth1")]
    rec.sync(
        paths2,
        gated_names={"b", "c"},
        carrying_names={"b", "c"},
        home="203.0.113.1",
        remote_for=lambda p: ("203.0.113.1", 51900),
    )
    assert rec._transport_ids.get("c") == pid_a
    assert pid_a in host.forgotten


def test_reconciler_carrying_false_sets_unhealthy_weight_zero(tmp_path):
    rec, host = _reconciler()
    paths = [_path("a", weight=50)]
    rec.sync(
        paths,
        gated_names={"a"},
        carrying_names=set(),
        home="203.0.113.1",
        remote_for=lambda p: ("203.0.113.1", 51900),
    )
    assert host.health[0] is False
    assert host.weights[0] == 0


def test_net_link_host_looks_up_transport_at_call_time(monkeypatch):
    from zippie.link_reconcile import NetLinkHost

    calls = []

    class T:
        def add_link(self, ep):
            calls.append(("add", ep.path_id))

    holder = {"t": None}
    host = NetLinkHost(lambda: holder["t"])
    host.add_link(
        LinkEndpoint(
            path_id=1, name="a", device="eth0", remote=("203.0.113.1", 1), weight=1, max_kbps=0
        )
    )
    assert calls == []
    holder["t"] = T()
    host.add_link(
        LinkEndpoint(
            path_id=2, name="b", device="eth1", remote=("203.0.113.1", 1), weight=1, max_kbps=0
        )
    )
    assert calls == [("add", 2)]
