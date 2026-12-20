"""A phone's goodbye may say why it left, and only a known reason is believed (zippie#522)."""

from zippie.dynamic import (
    DEFAULT_LEASE_S,
    MAX_WITHDRAWALS,
    WITHDRAW_REASONS,
    DynamicLegs,
    withdraw_reason,
)


def test_the_known_reason_passes_through():
    for reason in WITHDRAW_REASONS:
        assert withdraw_reason(reason) == reason


def test_anything_else_is_dropped_not_trusted():
    for value in ["", "OFF_BY_CHOICE", "off_by_choice ", "failed", None, 3, ["off_by_choice"]]:
        assert withdraw_reason(value) is None


def test_the_reasons_are_a_closed_list():
    assert WITHDRAW_REASONS == frozenset({"off_by_choice", "cellular_unbound", "budget_exhausted"})


def test_latest_report_expires_without_ever_creating_a_leg():
    now = 0.0
    legs = DynamicLegs(clock=lambda: now)
    assert not legs.withdraw("phone", "cellular_unbound")
    now += 10
    assert not legs.withdraw("phone", "budget_exhausted")
    now = DEFAULT_LEASE_S
    assert not legs.withdraw("phone", "unknown")
    assert legs.status().withdrawals["phone"].reason == "budget_exhausted"
    assert legs.live() == []
    assert legs.remaining("phone") is None
    now += 10
    assert legs.status().withdrawals == {}


def test_reports_are_bounded_and_require_valid_names():
    legs = DynamicLegs(clock=lambda: 0.0)
    for i in range(MAX_WITHDRAWALS + 1):
        legs.withdraw(f"phone-{i}", "cellular_unbound")
    legs.withdraw("bad name", "cellular_unbound")
    reports = legs.status().withdrawals
    assert len(reports) == MAX_WITHDRAWALS
    assert "phone-0" not in reports
    assert "phone-1" in reports
    assert "bad name" not in reports
