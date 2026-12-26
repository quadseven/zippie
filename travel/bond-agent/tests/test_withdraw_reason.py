"""A phone's goodbye may say why it left, and only a known reason is believed (zippie#522)."""

import re
from pathlib import Path

import pytest
from zippie.dynamic import WITHDRAW_REASONS, withdraw_reason


# The words the phone app may send (#777).
KNOWN = [
    "off_by_choice",
    "user_stop",
    "self_check",
    "service_stopped",
    "network_lost",
    "data_cap",
]


@pytest.mark.parametrize("reason", KNOWN)
def test_a_known_reason_passes_through(reason):
    assert withdraw_reason(reason) == reason


def test_anything_else_is_dropped_not_trusted():
    for value in ["", "OFF_BY_CHOICE", "off_by_choice ", "failed", None, 3, ["off_by_choice"]]:
        assert withdraw_reason(value) is None


def test_the_reasons_are_a_closed_list():
    assert WITHDRAW_REASONS == frozenset(KNOWN)


def test_the_app_sends_no_reason_the_router_drops():
    app = Path(__file__).parents[3] / "companion-android/app/src/main/java/app/zippie/companion"
    sent = re.findall(
        r'const val WITHDRAW_(?!PATH)\w+ = "(\w+)"', (app / "LegAnnouncer.kt").read_text()
    )
    assert sorted(sent) == sorted(KNOWN)
