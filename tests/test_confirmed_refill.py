"""Experimental refill planner tests using the real OmniBattery optimizer."""

from dataclasses import replace

import pytest

from custom_components.omnibattery.pricing.confirmed_refill import evaluate_confirmed_refill
from tests.test_optimizer import T0, Q, _request


def evaluate(request, target=None, margin=0.01):
    return evaluate_confirmed_refill(
        request,
        target_kwh=request.usable_initial_kwh if target is None else target,
        margin_eur_kwh=margin,
    )


def test_confirmed_cheap_charge_is_booked_with_earlier_discharge():
    request = _request([0.42, 0.18, 0.18], house=[0.35, 0.0, 0.0], usable=2, discharge=2.5)
    result = evaluate(request)
    assert result.reason == "confirmed_refill"
    assert result.plan.house_delivery == ((T0 + Q, pytest.approx(0.35), 0.42),)
    assert sum(match.delivered_kwh for match in result.matches) == pytest.approx(0.35)
    booked_starts = {allocation.slot.start for allocation in result.plan.allocations}
    assert {match.charge_start for match in result.matches} <= booked_starts
    assert all(match.charge_start >= match.discharge_end for match in result.matches)
    assert result.plan.trajectory[-1][1] >= 2


def test_daily_average_is_not_a_valid_replacement_price():
    request = _request([0.3728, 0.3311, 0.367], house=[0.45, 0, 0], usable=2, discharge=2.5)
    result = evaluate(request)
    assert result.reason == "no_profitable_confirmed_refill"
    assert not result.plan.allocations
    assert not result.plan.house_delivery
    assert request.price_slots[0] in result.plan.holds


def test_missing_quarter_blocks_using_later_cheap_price():
    request = _request([0.42, 0.20, 0.15], house=[0.35, 0.0, 0.0], usable=2)
    result = evaluate(replace(request, price_slots=(request.price_slots[0], request.price_slots[2])))
    assert result.confirmed_until == T0 + Q
    assert not result.matches
    assert not result.plan.house_delivery


def test_refill_capacity_cannot_be_allocated_to_two_discharges():
    request = _request([0.60, 0.58, 0.12], house=[0.4, 0.4, 0], usable=2,
                       power=2.0, discharge=2.5)
    result = evaluate(request)
    assert sum(match.replacement_grid_kwh for match in result.matches) <= 0.5
    assert sum(energy for _end, energy, _price in result.plan.house_delivery) == pytest.approx(
        sum(match.delivered_kwh for match in result.matches)
    )


def test_remaining_refill_target_survives_replanning_at_lower_soc():
    original = _request([0.42, 0.15, 0.15], house=[0.35, 0.0, 0.0], usable=2, discharge=2.5)
    first = evaluate(original)
    remaining = replace(
        original, now=T0 + Q, usable_initial_kwh=first.plan.trajectory[0][1],
        headroom_kwh=original.usable_initial_kwh + original.headroom_kwh - first.plan.trajectory[0][1],
    )
    result = evaluate(remaining, target=original.usable_initial_kwh)
    assert result.plan.allocations
    assert result.plan.trajectory[-1][1] >= original.usable_initial_kwh


def test_unreachable_existing_refill_does_not_authorize_more_discharge():
    request = _request([0.60, 0.12], house=[0.35, 0], usable=2, power=1.0, discharge=2.5)
    result = evaluate(request, target=3)
    assert result.reason == "refill_target_unreachable"
    assert not result.matches
    assert not result.plan.house_delivery
    assert result.plan.allocations  # Still recover as much of the target as possible.


def test_current_price_without_a_later_feasible_charge_cannot_release():
    request = _request([0.60, 0.10], house=[0.35, 2.0], usable=2, discharge=2.5)
    result = evaluate(replace(request, grid_ceiling_kw=2.0))
    assert not result.matches
    assert not result.plan.house_delivery


def test_a_refill_before_discharge_does_not_count_as_replacement():
    request = _request([0.10, 0.55], house=[0, 0.35], usable=2, discharge=2.5)
    result = evaluate(request)
    assert not result.matches
    assert not result.plan.house_delivery
