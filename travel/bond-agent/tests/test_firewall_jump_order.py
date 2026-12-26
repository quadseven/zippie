"""The agent's accept chain goes below rules that refuse a tunnel, on every start.

The rule lists are OpenWrt 21.02's own FORWARD layout as `iptables -S` prints it
(system jumps first, then the rules fw3 marks with its `!fw3` comment). Expected
positions come from iptables' own semantics: the first match decides, so a
refusal works only above the jump to a chain that accepts.
"""

from __future__ import annotations

import subprocess

import pytest

from zippie import net

JUMP = "-j ZIPPIE"
GUEST = "-i br-guest -o pbz0 -m set --match-set private dst -j REJECT --reject-with icmp-port-unreachable"
IOT = "-i br-iot -o pbz0 -d 192.0.2.0/24 -j DROP"
VENDOR = ["-j vpn-forward", "-j parental_control"]
SYSTEM = [
    '-m conntrack --ctstate RELATED,ESTABLISHED -m comment --comment "!fw3" -j ACCEPT',
    '-m comment --comment "!fw3" -j reject',
]


class Forward:
    """filter FORWARD as a list, driven by the iptables calls the agent makes."""

    def __init__(self, rules: list[str]) -> None:
        self.rules = list(rules)
        self.readable = True
        self.without_jump = 0
        self.writes = 0

    def run(self, args, **_kwargs):
        table, verb, rest = args[2], args[3], args[4:]
        done = subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if table != "filter" or rest[:1] != ["FORWARD"]:
            return done
        rest = rest[1:]
        if verb == "-S":
            if not self.readable:
                done.returncode = 4
                return done
            done.stdout = "\n".join(["-P FORWARD DROP", *(f"-A FORWARD {r}" for r in self.rules)])
        elif verb == "-C":
            done.returncode = int(" ".join(rest) not in self.rules)
        elif verb == "-I":
            self.writes += 1
            self.rules.insert(int(rest[0]) - 1, " ".join(rest[1:]))
        elif verb == "-D":
            self.writes += 1
            rule = " ".join(rest)
            if rule not in self.rules:
                done.returncode = 1
            else:
                self.rules.remove(rule)
                self.without_jump += JUMP not in self.rules
        else:
            raise AssertionError(args)
        return done


@pytest.fixture()
def forward(monkeypatch):
    def make(*rules: str) -> Forward:
        chain = Forward(list(rules))
        monkeypatch.setattr(net, "run", chain.run)
        return chain

    return make


def test_a_start_puts_the_jump_below_the_refusals(forward):
    chain = forward(GUEST, IOT, *VENDOR, *SYSTEM)
    net.ensure_firewall(["pbz0"])
    assert chain.rules == [GUEST, IOT, JUMP, *VENDOR, *SYSTEM]


def test_a_restart_keeps_the_order(forward):
    chain = forward(*VENDOR, GUEST, IOT, *SYSTEM)
    for _ in range(2):
        net.ensure_firewall(["pbz0"])
        assert chain.rules == [*VENDOR, GUEST, IOT, JUMP, *SYSTEM]
        net.clear_firewall()
        assert chain.rules == [*VENDOR, GUEST, IOT, *SYSTEM]


def test_a_jump_already_above_a_refusal_moves_down_and_is_never_missing(forward):
    chain = forward(JUMP, *VENDOR, GUEST, *SYSTEM)
    net.ensure_firewall(["pbz0"], force=True)
    assert chain.rules == [*VENDOR, GUEST, JUMP, *SYSTEM]
    assert chain.without_jump == 0


@pytest.mark.parametrize("above", [[], [GUEST], [*VENDOR, GUEST, IOT]])
def test_a_rebuild_leaves_a_jump_in_its_place_alone(forward, caplog, above):
    # Right below the last refusal, or first without one, is the place it belongs.
    chain = forward(*above, JUMP, *SYSTEM)
    with caplog.at_level("INFO"):
        for _ in range(2):
            net.ensure_firewall(["pbz0"], force=True)
    assert chain.rules == [*above, JUMP, *SYSTEM]
    assert chain.writes == 0
    assert "moved our" not in caplog.text


def test_without_a_refusal_the_jump_stays_first(forward):
    chain = forward(*VENDOR, *SYSTEM)
    net.ensure_firewall(["pbz0"])
    assert chain.rules == [JUMP, *VENDOR, *SYSTEM]


@pytest.mark.parametrize(
    "other",
    [
        "-i br-guest -o eth0 -j REJECT",  # another way out
        "-i pbz0 -j DROP",  # traffic from the tunnel, not into it
        "! -o pbz0 -j DROP",  # everything but the tunnel
        "-i br-guest -o pbz0 -j LOG",  # refuses nothing
        "-m set --match-set BLOCKED src -j DROP",  # names no tunnel
    ],
)
def test_only_a_refusal_into_a_tunnel_moves_the_jump(forward, other):
    chain = forward(other, *SYSTEM)
    net.ensure_firewall(["pbz0"])
    assert chain.rules == [JUMP, other, *SYSTEM]


def test_the_jump_never_goes_below_the_systems_own_rules(forward):
    # fw3 ends FORWARD with a catch-all reject; a jump below it would be dead
    # and every client would lose the bond.
    chain = forward(*VENDOR, *SYSTEM, GUEST)
    net.ensure_firewall(["pbz0"])
    assert chain.rules == [JUMP, *VENDOR, *SYSTEM, GUEST]


def test_an_unreadable_chain_still_gets_its_jump(forward):
    chain = forward(*VENDOR, *SYSTEM)
    chain.readable = False
    net.ensure_firewall(["pbz0"])
    assert chain.rules[0] == JUMP
