"""The home end asks for a core and is never paused by a limit (#798)."""

from pathlib import Path

import yaml

MANIFEST = Path(__file__).resolve().parents[1] / "zippie-home" / "zippie-home.yaml"


def test_the_home_end_asks_for_a_core_and_has_no_cpu_limit():
    documents = [
        d for d in yaml.safe_load_all(MANIFEST.read_text(encoding="utf-8")) if d
    ]
    (deployment,) = [d for d in documents if d["kind"] == "Deployment"]
    (container,) = deployment["spec"]["template"]["spec"]["containers"]
    assert container["resources"]["requests"]["cpu"] == "1"
    assert "cpu" not in container["resources"]["limits"]
