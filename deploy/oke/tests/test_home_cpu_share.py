"""What the two home ends ask of their node: a core, a place, and never a pause (#798)."""

import re
from pathlib import Path

OKE = Path(__file__).resolve().parents[1]
HOME = OKE / "zippie-home" / "zippie-home.yaml"
CLIENTHOME = OKE / "zippie-clienthome" / "zippie-clienthome.yaml"


def _all(pattern: str, path: Path) -> list[str]:
    return re.findall(pattern, path.read_text(encoding="utf-8"), re.M)


def test_the_home_end_asks_for_a_core_and_has_no_cpu_limit():
    assert _all(r"^ +requests: \{(.*)\}$", HOME) == ['cpu: "1", memory: 256Mi']
    assert _all(r"^ +limits: \{(.*)\}$", HOME) == ["memory: 256Mi"]


def test_no_home_end_can_use_more_memory_than_it_asked_for():
    """A pod over its request is among the first to be put out, whatever its class."""
    assert _all(r"^ +requests: \{(.*)\}$", CLIENTHOME) == ["cpu: 50m, memory: 256Mi"]
    assert _all(r"^ +limits: \{(.*)\}$", CLIENTHOME) == ["memory: 256Mi"]


def test_both_home_ends_name_their_class():
    """Without one they have priority 0, below every build that shares the node."""
    for path in (HOME, CLIENTHOME):
        assert _all(r"^      priorityClassName: (.*)$", path) == ["zippie-home"], (
            path.name
        )
