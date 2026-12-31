"""The upload hold on the interface: put on, taken off, and never left behind."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from zippie import net
from zippie import upload_hold as uh
from zippie import upload_queue as uq

ROUTER = Path(__file__).resolve().parents[2] / "gl-mt3000"
OURS = "qdisc htb 7a: root refcnt 2 r2q 10 default 0x1\nqdisc fq_codel 8001: parent 7a:1 limit 10240p\n"
FREE = "qdisc noqueue 0: root refcnt 2 \n"
CAKE = "qdisc cake 800b: root refcnt 2 bandwidth 12Mbit\n"
TRIAL = "qdisc htb 7: root refcnt 2 r2q 10 default 0x1\n"


class FakeTc:
    """Enough of tc: one root queue, and what was asked."""

    def __init__(self, shown: str = FREE) -> None:
        self.shown, self.asked = shown, []
        self.fail: str | None = None
        self.deaf = False

    def __call__(self, args: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        line = " ".join(args[1:])
        self.asked.append(line)
        if self.fail is not None and self.fail in line:
            raise net.NetError(f"refused: {line}")
        if line.startswith("qdisc add") and "root handle 7a:" in line:
            self.shown = OURS
        elif line.startswith("qdisc del"):
            assert "handle 7a:" in line, "took away a queue that is not ours"
            self.shown = self.shown if self.deaf else FREE
        return subprocess.CompletedProcess(args, 0, stdout=self.shown, stderr="")


class FakeHold(uh.UploadHold):
    """Says what the test wants; `foreign` keeps what the loop reported."""

    want: float | None = None
    foreign = False

    def step(self, r: uh.Reading) -> float | None:
        self.foreign = r.foreign_queue
        self.limit_kbit = None if r.foreign_queue else self.want
        return self.limit_kbit

    def lost(self) -> None:
        super().lost()


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        self.now += 0.1
        return self.now


@pytest.fixture
def tc(monkeypatch: pytest.MonkeyPatch) -> FakeTc:
    fake = FakeTc()
    monkeypatch.setattr(uq.net, "run", fake)
    return fake


@pytest.fixture
def loop(tc: FakeTc, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> uq.UploadQueue:
    # `lo` is there on every Linux, with counters to read.
    made = uq.UploadQueue("lo", clock=Clock(), beat=tmp_path / "beat")
    made.hold = FakeHold()
    monkeypatch.setattr(uq, "PASS_S", 0.0)
    monkeypatch.setattr(uq, "IDLE_PASS_S", 0.0)
    return made


def test_a_hold_goes_on_changes_and_comes_off(loop: uq.UploadQueue, tc: FakeTc) -> None:
    loop.hold.want = 14_000.0
    loop.one_pass()
    assert tc.shown == OURS
    assert loop.status()["limit_kbit"] == 14_000
    loop.hold.want = 9_800.0
    loop.one_pass()
    assert any(line.startswith("class change") and "rate 9800kbit" in line for line in tc.asked)
    loop.hold.want = None
    loop.one_pass()
    assert tc.shown == FREE
    assert loop.status()["limit_kbit"] is None
    assert loop.status()["holds"] == 1


def test_calm_asks_tc_nothing(loop: uq.UploadQueue, tc: FakeTc) -> None:
    loop.one_pass()  # the first one makes sure that nothing of ours is left
    tc.asked.clear()
    for _ in range(50):
        loop.one_pass()
    assert tc.asked == []


@pytest.mark.parametrize("other", [CAKE, TRIAL])
def test_somebody_elses_queue_is_left_alone(loop: uq.UploadQueue, tc: FakeTc, other: str) -> None:
    tc.shown = other
    loop.clear_leftover()
    loop.hold.want = 14_000.0
    for _ in range(5):
        loop.one_pass()
    assert tc.shown == other
    assert not any("add" in line or "del" in line for line in tc.asked)
    assert loop.hold.foreign
    # It is looked at again, and when it is gone the hold may come.
    tc.shown = FREE
    loop._clock.now += uq.FOREIGN_CHECK_S
    for _ in range(3):
        loop.one_pass()
    assert tc.shown == OURS


def test_a_rebuilt_interface_has_no_hold(loop: uq.UploadQueue, tc: FakeTc) -> None:
    loop.hold.want = 14_000.0
    loop.one_pass()
    tc.shown = FREE
    loop._clock.now += uq.CHECK_S
    loop.hold.want = None
    loop.one_pass()
    assert loop.status()["limit_kbit"] is None


@pytest.mark.parametrize("step", ["class add", "fq_codel"])
def test_a_half_put_queue_is_taken_away(loop: uq.UploadQueue, tc: FakeTc, step: str) -> None:
    tc.fail = step
    loop.hold.want = 14_000.0
    with pytest.raises(net.NetError):
        loop.one_pass()
    assert tc.shown == FREE


def test_no_beat_when_the_queue_does_not_come_off(loop: uq.UploadQueue, tc: FakeTc) -> None:
    loop.hold.want = 14_000.0
    loop.one_pass()
    loop.beat.unlink()
    tc.fail = "qdisc del"
    loop.hold.want = None
    with pytest.raises(net.NetError):
        loop.one_pass()
    loop._give_up(net.NetError("refused"))
    assert not loop.beat.exists()
    assert tc.shown == OURS, "the watchdog has to find it"


def test_the_beat_is_the_uptime(loop: uq.UploadQueue) -> None:
    loop.one_pass()
    up = float(Path("/proc/uptime").read_text().split()[0])
    assert 0 <= up - int(loop.beat.read_text()) < 5


def test_a_start_clears_a_leftover_and_a_stop_clears_a_hold(
    loop: uq.UploadQueue, tc: FakeTc
) -> None:
    tc.shown = OURS
    loop.clear_leftover()
    assert tc.shown == FREE
    loop.hold.want = 14_000.0
    loop.one_pass()
    loop.stop()
    assert tc.shown == FREE


def test_the_leg_with_nearly_all_of_the_upload_is_watched(loop: uq.UploadQueue) -> None:
    now = loop._clock()
    loop.tell([uq.Leg("a0", "192.0.2.1", "one", 9.5e6), uq.Leg("b0", "192.0.2.2", "two", 0.5e6)])
    leg, share = loop._leg(now)
    assert leg is not None
    assert (leg.ifname, share) == ("a0", pytest.approx(0.95))
    assert loop._leg(now + uq.FACTS_OLD_S + 1) == (None, 0.0)


def pinger() -> uq.Pinger:
    made = uq.Pinger.__new__(uq.Pinger)
    made.gateway, made._ident, made._next = "192.0.2.1", 7, 0
    made.sent = uq.deque(maxlen=60)
    made._sock = type("S", (), {"sendto": lambda *_: 0})()
    return made


def answer(ident: int, seq: int) -> bytes:
    return bytes([0x45]) + bytes(19) + bytes([0, 0, 0, 0]) + ident.to_bytes(2, "big") + (
        seq & 0xFFFF
    ).to_bytes(2, "big")  # fmt: skip


@pytest.mark.parametrize("before", [0, 100, 0xFFFF - 3])
def test_an_answer_finds_its_ping_also_when_the_number_wraps(before: int) -> None:
    ping = pinger()
    ping._next = before
    for i in range(70):
        ping.send(float(i))
    ping.take(answer(7, before + 68), "192.0.2.1", 68.05)
    assert ping.sent[-2].answer_ms == pytest.approx(50)
    ping.take(answer(8, before + 69), "192.0.2.1", 69.05)
    ping.take(answer(7, before + 69), "192.0.2.9", 69.05)
    ping.take(answer(7, before + 2), "192.0.2.1", 69.05)
    ping.take(b"", "192.0.2.1", 69.05)
    assert [p.answer_ms is not None for p in ping.sent].count(True) == 1


def test_a_ping_is_a_valid_echo_request() -> None:
    packet = uq.Pinger.packet(0xBEEF, 0xFFFE)
    total = sum(int.from_bytes(packet[i : i + 2], "big") for i in range(0, 8, 2))
    assert (total & 0xFFFF) + (total >> 16) == 0xFFFF


def shell(tmp_path: Path, shown: str, beat: str | None, up: str) -> str:
    """The watchdog's own function against a made-up tc; what stands afterwards."""
    state = tmp_path / "state"
    state.write_text(shown)
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "tc").write_text(f'#!/bin/sh\n[ "$2" = show ] && cat {state} || echo gone > {state}\n')
    (fake / "logger").write_text("#!/bin/sh\n")
    for tool in fake.iterdir():
        tool.chmod(0o755)
    (tmp_path / "uptime").write_text(f"{up}.12 1.0\n")
    if beat is not None:
        (tmp_path / "beat").write_text(f"{beat}\n")
    (tmp_path / "safe-mode").touch()  # ends the watchdog right after this part
    subprocess.run(
        ["sh", str(ROUTER / "watchdog.sh")],
        env={
            **os.environ,
            "PATH": f"{fake}:{os.environ['PATH']}",
            "ZIPPIE_UPLOAD_HOLD_BEAT": str(tmp_path / "beat"),
            "ZIPPIE_UPTIME_FILE": str(tmp_path / "uptime"),
            "ZIPPIE_WATCHDOG_PERSIST_DIR": str(tmp_path),
            "ZIPPIE_WATCHDOG_TMP_DIR": str(tmp_path),
        },
        check=True,
        timeout=30,
    )
    return state.read_text().strip()


@pytest.mark.parametrize(
    ("beat", "up", "stays"),
    [("990", "1000", True), ("984", "1000", False), ("5000", "1000", False), (None, "1000", False), ("x", "1000", False)],
)  # fmt: skip
def test_the_watchdog_clears_a_hold_nobody_looks_after(
    tmp_path: Path, beat: str | None, up: str, stays: bool
) -> None:
    assert (shell(tmp_path, OURS, beat, up) != "gone") is stays


@pytest.mark.parametrize("other", [CAKE, TRIAL, FREE])
def test_the_watchdog_leaves_other_queues(tmp_path: Path, other: str) -> None:
    assert shell(tmp_path, other, None, "1000") == other.strip()


def test_every_shell_part_knows_the_same_handle_and_file() -> None:
    texts = {name: (ROUTER / name).read_text() for name in ("watchdog.sh", "zippie.init", "deploy-rollback.sh")}  # fmt: skip
    for name, text in texts.items():
        assert f"^qdisc htb {uq.HANDLE} root" in text, name
        assert f"root handle {uq.HANDLE}" in text, name
    assert str(uq.BEAT) in texts["watchdog.sh"]


def test_the_way_back_clears_between_the_old_agents_stop_and_start() -> None:
    text = (ROUTER / "deploy-rollback.sh").read_text()
    stop = text.index("/etc/init.d/zippie stop")
    clear = text.index("root handle 7a:")
    assert stop < clear < text.index("/etc/init.d/zippie start", stop)


def turn(loop: uq.UploadQueue) -> None:
    """One turn of the thread's loop, without its pauses."""
    try:
        loop.one_pass()
        loop._works()
    except Exception as exc:
        loop._give_up(exc)


@pytest.mark.parametrize("failures", [1, 2, 7])
def test_a_failed_clear_at_the_start_is_tried_again_and_writes_no_beat(
    loop: uq.UploadQueue, tc: FakeTc, failures: int
) -> None:
    tc.shown, tc.fail = OURS, "qdisc del"
    for _ in range(failures):
        turn(loop)
        assert tc.shown == OURS
        assert not loop.beat.exists(), "the watchdog must see that nobody looks after it"
        assert loop.status()["fault"] is not None
    tc.fail = None
    turn(loop)
    assert tc.shown == FREE
    assert loop.beat.exists()
    assert loop.status()["fault"] is None


@pytest.mark.parametrize("broken", ["qdisc del", "qdisc"])
def test_failed_clears_while_it_holds_leave_no_fresh_beat(
    loop: uq.UploadQueue, tc: FakeTc, broken: str
) -> None:
    loop.hold.want = 14_000.0
    turn(loop)
    assert tc.shown == OURS
    loop.beat.unlink()
    loop.hold.want = None
    tc.fail = broken
    for _ in range(4):
        turn(loop)
        assert tc.shown == OURS
        assert not loop.beat.exists()
        assert loop.status()["fault"] is not None
    tc.fail = None
    turn(loop)
    assert tc.shown == FREE
    assert loop.beat.exists()


def test_a_clear_that_changes_nothing_is_not_believed(loop: uq.UploadQueue, tc: FakeTc) -> None:
    tc.shown = OURS
    tc.deaf = True  # exits well and does nothing
    turn(loop)
    assert not loop.beat.exists()
    tc.deaf = False
    turn(loop)
    assert tc.shown == FREE
    assert loop.beat.exists()


def test_pings_are_few_until_the_bond_uploads(
    loop: uq.UploadQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[float] = []

    class Quiet:
        now = 0.0
        sent: tuple[uh.Ping, ...] = ()

        def send(self, now: float) -> None: ...

        def wait(self, until: float, clock: object) -> None:
            waits.append(until - self.now)

        def close(self) -> None: ...

    quiet = Quiet()
    loop._new_pinger = lambda *_: quiet
    monkeypatch.setattr(uq, "PASS_S", 0.2)
    monkeypatch.setattr(uq, "IDLE_PASS_S", 1.0)
    loop.tell([uq.Leg("a0", "192.0.2.1", "one", 1e6)])
    for up in (100.0, 499.0, 501.0, 20_000.0):
        monkeypatch.setattr(loop, "_rates", lambda _now, up=up: (up, 0.0))
        loop.one_pass()
        quiet.now = 0.0
        waits.clear()
        monkeypatch.setattr(quiet, "send", lambda now: setattr(quiet, "now", now))
        loop.one_pass()
        assert waits == [pytest.approx(1.0 if up < 500 else 0.2)]
    monkeypatch.setattr(loop, "_rates", lambda _now: (100.0, 0.0))
    loop.hold.want = 14_000.0
    loop.one_pass()
    waits.clear()
    loop.one_pass()
    assert waits == [pytest.approx(0.2)], "while it holds it looks closely"


def test_another_fault_takes_the_hold_away_at_once(
    loop: uq.UploadQueue, tc: FakeTc, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop.hold.want = 14_000.0
    turn(loop)
    assert tc.shown == OURS

    def broken(_now: float) -> tuple[float, float]:
        raise OSError("no counters")

    monkeypatch.setattr(loop, "_rates", broken)
    turn(loop)
    assert tc.shown == FREE
    assert loop.status()["limit_kbit"] is None
