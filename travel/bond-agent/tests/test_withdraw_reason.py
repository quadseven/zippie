"""A phone's goodbye may say why it left, and only a known reason is believed (zippie#522)."""

from zippie.dynamic import WITHDRAW_REASONS, withdraw_reason


def test_the_known_reason_passes_through():
    assert withdraw_reason("off_by_choice") == "off_by_choice"


def test_anything_else_is_dropped_not_trusted():
    for value in ["", "OFF_BY_CHOICE", "off_by_choice ", "failed", None, 3, ["off_by_choice"]]:
        assert withdraw_reason(value) is None


def test_the_reasons_are_a_closed_list():
    assert WITHDRAW_REASONS == frozenset({"off_by_choice"})
