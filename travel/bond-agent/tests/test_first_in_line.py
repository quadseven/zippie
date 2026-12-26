"""Packets of the named devices go first inside the bond, in both directions (#816).

ECT(1) is 01 in the two low bits of the TOS byte (RFC 3168, section 5).
"""

from __future__ import annotations

import importlib.util
import socket
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from zippie import net
from zippie.config import parse_config
from zippie.datapath import FLAG_DUPLICATE, FLAG_FIRST, Frame, Reassembler
from zippie.transport import LinkEndpoint, Transport, _FirstLane

HOME_SCRIPT = Path(__file__).resolve().parents[3] / "home/bond-server/zippie_home.py"
DEVICE = "00:00:5e:00:53:01"  # leak-guard-allow: RFC 7042 documentation MAC
OTHER = "00:00:5e:00:53:02"  # leak-guard-allow: RFC 7042 documentation MAC
linux = pytest.mark.skipif(sys.platform != "linux", reason="reads the TOS byte as Linux gives it")


def test_too_much_closes_the_lane_until_the_device_is_clearly_under_the_rate():
    """800 kbit/s is 100 kB a second, and half a second of it may come at once."""
    now = [0.0]
    lane = _FirstLane(800, lambda: now[0])

    def admitted(packets: int, every: float) -> int:
        count = 0
        for _ in range(packets):
            now[0] += every
            count += lane.admit(1000)
        return count

    assert admitted(200, 0.02) == 200, "half the rate"
    # 1000 bytes in, 500 back each time, so 50 kB last 100 packets.
    assert 97 <= admitted(1000, 0.005) <= 101, "twice the rate, only the first go first"
    # From -50 kB to 25 kB at 50 kB a second: a second and a half, 75 packets.
    assert 120 <= admitted(200, 0.02) <= 127, "back at half the rate"


def test_a_marked_large_packet_does_not_wait_for_a_missing_one():
    r = Reassembler(reorder_deadline_ms=250, overtake_max_bytes=250)
    large = b"x" * 1200
    r.push(Frame(seq=0, path_id=0, payload=b"start"))
    time.sleep(0.3)  # the origin settles
    r.push(Frame(seq=1, path_id=0, payload=b"next"))
    assert r.push(Frame(seq=3, path_id=0, payload=large)) == []
    marked = Frame(seq=4, path_id=0, payload=large + b"!", flags=FLAG_FIRST)
    assert r.push(marked) == [large + b"!"]
    assert r.push(Frame(seq=2, path_id=0, payload=b"missing")) == [b"missing", large]


@pytest.fixture
def home_like():
    """A transport with one leg, and the two sockets around it."""
    wireguard = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    far = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    far.bind(("127.0.0.1", 0))
    far.settimeout(2)
    transports = []

    def build(kbps: int) -> Transport:
        t = Transport(("127.0.0.1", 0), first_max_kbps=kbps, overtake_max_bytes=250)
        t.add_link(LinkEndpoint(0, "leg", None, far.getsockname(), weight=1))
        wireguard.connect(t._local.getsockname())
        transports.append(t)
        return t

    yield SimpleNamespace(build=build, wireguard=wireguard, far=far)
    for t in transports:
        t.close()
    wireguard.close()
    far.close()


def _sent(far: socket.socket, count: int) -> list[Frame]:
    frames: list[Frame] = []
    while len(frames) < count:
        frame = Frame.unpack(far.recv(2048))
        if not frame.is_keepalive:
            frames.append(frame)
    return frames


@linux
@pytest.mark.parametrize(("kbps", "place"), [(2000, 0), (0, 80)])
def test_a_marked_packet_passes_everything_that_waits_at_home(home_like, kbps, place):
    t = home_like.build(kbps)
    for _ in range(80):
        home_like.wireguard.send(b"o" * 1200)
    home_like.wireguard.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0x01)
    home_like.wireguard.send(b"m" * 1200)
    for _ in range(10):
        t.run_once(0)
    frames = _sent(home_like.far, 81)
    assert [f.payload[:1] for f in frames].index(b"m") == place
    assert frames[place].flags == (FLAG_FIRST if kbps else 0)
    assert t.stats.sent_first == (1 if kbps else 0)
    assert t.waiting_bytes == 0


@linux
def test_what_waits_is_sent_without_a_new_packet_and_is_bounded(home_like, monkeypatch):
    monkeypatch.setattr("zippie.transport.WAITING_MAX", 50)
    t = home_like.build(2000)
    for number in range(120):
        home_like.wireguard.send(b"%03d" % number)
    t.run_once(0)
    assert len(t._waiting) == 50 - 32
    started = time.monotonic()
    for _ in range(3):
        t.run_once(1)
    assert time.monotonic() - started < 0.5, "the loop slept on packets it holds"
    assert [f.payload for f in _sent(home_like.far, 120)] == [b"%03d" % n for n in range(120)]


def test_a_second_leg_gets_the_mark_too(home_like):
    t = home_like.build(0)
    t.add_link(LinkEndpoint(1, "other", None, home_like.far.getsockname(), weight=1))
    t.send_payload(b"m" * 1200, first=True)
    assert [f.flags for f in _sent(home_like.far, 2)] == [FLAG_FIRST | FLAG_DUPLICATE] * 2


def _config(tmp_path, **policy):
    return parse_config(
        {
            "agent": {"state_dir": str(tmp_path)},
            "home": {"endpoint": "home.zippie.test"},
            "policy": policy,
            "paths": [],
        }
    )


def test_the_list_is_a_setting_and_a_typo_is_refused(tmp_path):
    assert _config(tmp_path).policy.first_devices == []
    assert _config(tmp_path, first_devices=[DEVICE.upper()]).policy.first_devices == [DEVICE]
    for wrong in (DEVICE, ["kitchen"], [DEVICE[:-3]]):
        with pytest.raises(ValueError, match="first_devices"):
            _config(tmp_path, first_devices=wrong)


def _tos_after(rules, *, way: str, tos: int, mac: str = "", mark: int = 0) -> tuple[int, int]:
    """Walk mangle rules for one packet: the TOS byte and connection mark it ends with."""
    for rule in rules:
        words = iter(rule)
        for word in words:
            if word in ("-i", "-o"):
                next(words)
                if word != way:
                    break
            elif word == "--tos":
                value, mask = (int(part, 16) for part in next(words).split("/"))
                if tos & mask != value:
                    break
            elif word == "--mac-source":
                if next(words) != mac:
                    break
            elif word == "--mark":
                value, mask = (int(part, 16) for part in next(words).split("/"))
                if mark & mask != value:
                    break
            elif word == "--set-tos":
                value, mask = (int(part, 16) for part in next(words).split("/"))
                tos = tos & ~mask | value
            elif word == "--set-xmark":
                value, mask = (int(part, 16) for part in next(words).split("/"))
                mark = mark & ~mask | value
            elif word not in ("-m", "-j", "tos", "mac", "connmark", "TOS", "CONNMARK"):
                raise AssertionError(rule)
    return tos, mark


# DSCP 46 (0xb8) must survive, and so must ECT(0) and CE of other devices.
@pytest.mark.parametrize(
    ("mac", "before", "after"),
    [
        (DEVICE, 0xB8, 0xB9),
        (DEVICE, 0x02, 0x01),
        (OTHER, 0xB9, 0xB8),
        (OTHER, 0x02, 0x02),
        (OTHER, 0x03, 0x03),
    ],
)
def test_the_router_marks_the_named_devices_alone(monkeypatch, mac, before, after):
    calls = []

    def run(cmd, check=False, **_kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(net, "run", run)
    net.ensure_firewall(["pbz0"], first=[DEVICE])
    marks = [c[5:] for c in calls if c[:4] == ["iptables", "-t", "mangle", "-A"] and "TOS" in c]
    assert _tos_after(marks, way="-o", tos=before, mac=mac)[0] == after
    done = len(calls)
    net.ensure_firewall(["pbz0"], first=[DEVICE])
    assert len(calls) == done, "nothing changed, so nothing is rebuilt"
    net.ensure_firewall(["pbz0"], first=[])
    assert not any("--mac-source" in c for c in calls[done:]) and len(calls) > done


@pytest.fixture
def home_script():
    spec = importlib.util.spec_from_file_location("zippie_home_first", HOME_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_home_marks_the_answers_of_a_marked_connection_alone(home_script):
    lines = home_script._FIRST_RULES.splitlines()
    rules = [ln.split()[2:] for ln in lines if ln.startswith("-A ")]
    tos, mark = _tos_after(rules, way="-i", tos=0xB9)
    assert tos == 0xB8, "the mark leaves the bond"
    assert _tos_after(rules, way="-o", tos=0x00, mark=mark)[0] == 0x01
    assert _tos_after(rules, way="-i", tos=0x02) == (0x02, 0)
    assert _tos_after(rules, way="-o", tos=0x01)[0] == 0x00, "a stranger's mark comes in"


def test_a_home_that_cannot_mark_still_comes_up(home_script, capsys):
    calls = []

    def run(cmd, check=True, input_text=None):
        calls.append(cmd)
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    home_script.run = run
    home_script._mark_first()
    assert calls == [["iptables-restore", "--noflush"]]
    assert "no answer goes first" in capsys.readouterr().err


def test_home_hooks_both_directions_and_takes_the_chain_away_again(home_script):
    calls = []

    def run(cmd, check=True, input_text=None):
        calls.append(cmd)
        return SimpleNamespace(returncode=int("-C" in cmd), stdout="", stderr="")

    home_script.run = run
    home_script._iface_up = lambda: False
    home_script._mark_first()
    home_script._drop_chains()
    hooks = [["FORWARD", way, "pb-home0", "-j", "ZIPPIE-FIRST"] for way in ("-i", "-o")]
    assert [c[4:] for c in calls if "-I" in c] == hooks
    assert [c[4:] for c in calls if "-D" in c and "ZIPPIE-FIRST" in c] == hooks
    assert ["iptables", "-t", "mangle", "-X", "ZIPPIE-FIRST"] in calls
