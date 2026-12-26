"""tools/engine_comparison.py measures the engine it names (#733).

No speed is asserted: a shared CI runner cannot hold one. What has to be true is
that both engines carry the whole load, in both directions, and that the
processor time of each is seen.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from go_engine import go_binary  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from engine_comparison import measure

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")


@pytest.mark.parametrize("direction", ["up", "down"])
@pytest.mark.parametrize("impl", ["python", "go"])
def test_the_comparison_measures_each_engine(go_binary, impl, direction):  # noqa: F811
    row = measure(impl, direction, 0.5, str(go_binary))
    assert row["engine"] == impl
    assert row["frames"] > 0
    # The load waits for each burst, so a frame that is missing was lost inside.
    assert row["frames"] == row["frames_sent"]
    assert row["cpu_us_per_frame"] > 0
