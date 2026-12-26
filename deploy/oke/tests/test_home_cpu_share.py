"""The home end asks for a core and is never paused by a limit (#798)."""

import re
from pathlib import Path

MANIFEST = Path(__file__).resolve().parents[1] / "zippie-home" / "zippie-home.yaml"


def test_the_home_end_asks_for_a_core_and_has_no_cpu_limit():
    text = MANIFEST.read_text(encoding="utf-8")
    assert re.findall(r"^ +requests: \{(.*)\}$", text, re.M) == [
        'cpu: "1", memory: 64Mi'
    ]
    assert re.findall(r"^ +limits: \{(.*)\}$", text, re.M) == ["memory: 256Mi"]
