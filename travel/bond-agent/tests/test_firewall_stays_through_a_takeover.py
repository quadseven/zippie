"""A new agent leaves a whole firewall alone, because clients are using it (#806).

Rebuilding it flushes each chain and fills it one program at a time. For that time a
running client has no rule, and a connection opened then can keep its LAN address for
its life.
"""

from __future__ import annotations

import subprocess

import pytest

from zippie import net

ONE = "00:00:5e:00:53:01"  # leak-guard-allow: RFC 7042 documentation MAC
OTHER = "00:00:5e:00:53:02"  # leak-guard-allow: RFC 7042 documentation MAC
SETTINGS = {"first": [ONE], "split_over": 1340}


class Kernel:
    """The three tables, driven by the iptables calls the agent makes."""

    def __init__(self) -> None:
        self.chains: dict[tuple[str, str], list[str]] = {}
        self.writes: list[list[str]] = []

    def run(self, args, **_kwargs):
        done = subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if args[0] != "iptables":
            return done
        table, verb, chain, *rest = args[2:]
        rules, rule = self.chains.setdefault((table, chain), []), " ".join(rest)
        if verb == "-C":
            done.returncode = int(rule not in rules)
        elif verb == "-S":
            done.stdout = "\n".join([f"-N {chain}", *(f"-A {chain} {r}" for r in rules)])
        else:
            self.writes.append(args)
            if verb == "-F":
                rules.clear()
            elif verb == "-A":
                rules.append(rule)
            elif verb == "-I":
                rules.insert(int(rest[0]) - 1, " ".join(rest[1:]))
            elif verb == "-D":
                rules.remove(rule)
        return done


@pytest.fixture
def reloads(monkeypatch):
    seen = []
    monkeypatch.setattr(net, "note_reload", seen.append)
    return seen


@pytest.fixture
def kernel(monkeypatch, reloads):
    """What an agent before this one left, and a new process that knows nothing of it."""
    kernel = Kernel()
    monkeypatch.setattr(net, "run_or_dry", kernel.run)
    monkeypatch.setattr(net, "_fw_applied", None)
    net.ensure_firewall(["pbz0"], **SETTINGS)
    monkeypatch.setattr(net, "_fw_applied", None)
    kernel.writes.clear()
    reloads.clear()
    return kernel


def test_a_whole_firewall_is_not_touched_and_no_resolver_hears_of_it(kernel, reloads):
    net.ensure_firewall(["pbz0"], force=True, adopt=True, **SETTINGS)
    assert kernel.writes == [] and reloads == []
    # And it is known from here on, so the next pass is no change either.
    net.ensure_firewall(["pbz0"], **SETTINGS)
    assert kernel.writes == [] and reloads == []


@pytest.mark.parametrize("damage", ["a rule is gone", "a rule too many", "no jump"])
@pytest.mark.parametrize("table", ["nat", "filter", "mangle"])
def test_a_firewall_that_is_not_whole_is_built_again(kernel, table, damage):
    whole = {key: list(rules) for key, rules in kernel.chains.items()}
    if damage == "a rule is gone":
        kernel.chains[table, "ZIPPIE"].pop()
    elif damage == "a rule too many":
        kernel.chains[table, "ZIPPIE"].append("-o pb1 -j ACCEPT")
    else:
        kernel.chains[table, "POSTROUTING" if table == "nat" else "FORWARD"].clear()
    net.ensure_firewall(["pbz0"], adopt=True, **SETTINGS)
    assert kernel.chains == whole


def test_other_settings_build_it_again(kernel):
    net.ensure_firewall(["pbz0"], adopt=True, first=[OTHER], split_over=1340)
    rules = " ".join(kernel.chains["mangle", "ZIPPIE"])
    assert OTHER in rules and ONE not in rules


def test_without_a_takeover_a_new_process_builds_it(kernel, reloads):
    net.ensure_firewall(["pbz0"], **SETTINGS)
    assert kernel.writes and reloads


def test_a_refusal_that_came_meanwhile_still_goes_above_the_jump(kernel):
    refusal = "-i br-guest -o pbz0 -j DROP"
    kernel.chains["filter", "FORWARD"].append(refusal)
    net.ensure_firewall(["pbz0"], adopt=True, **SETTINGS)
    assert kernel.chains["filter", "FORWARD"] == [refusal, "-j ZIPPIE"]
