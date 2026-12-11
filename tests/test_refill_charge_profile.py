"""Regression for the measured 10 Dec 2026 Marstek Venus E V3 top-up."""
from dataclasses import replace

import pytest

from custom_components.omnibattery.pricing.confirmed_refill import evaluate_confirmed_refill
from custom_components.omnibattery.pricing.refill_charge_profile import RefillChargeProfile
from tests.test_optimizer import _request


def test_measured_marstek_top_up_reserves_enough_quarters():
    # Time-weighted AC observations from the overnight charge, in (s, W*s).
    profile = RefillChargeProfile({
        "0": (995, 2479520),
        "80": (925, 2119540),
        "90": (980, 1062385),
        "95": (195, 213515),
        "96": (495, 274595),
    })
    prices = [
        .3110643, .3118265, .3133753, .3075674, .308124, .3009003, .3057766,
        .3108707, .3075674, .31732, .3166061, .3275808, .3213009, .3301701,
        .3386281, .3520833,
    ]
    capacity = 5.12
    floor = capacity * .12
    target = capacity - floor
    request = _request(
        prices, cap=capacity, soc=68, usable=capacity * .68 - floor, room=target,
        house=.10, power=2.5, discharge=2.5, margin=.10,
    )
    flat = evaluate_confirmed_refill(request, target_kwh=target, margin_eur_kwh=.10)
    learned_request = replace(request, refill_charge_bands=profile.bands(capacity, floor, 2500, 200))
    learned = evaluate_confirmed_refill(learned_request, target_kwh=target, margin_eur_kwh=.10)

    assert learned.plan.trajectory[-1][1] == pytest.approx(target)
    assert len(flat.plan.allocations) == 3
    assert len(learned.plan.allocations) == 7


def test_charge_learning_excludes_low_setpoints_and_telemetry_gaps():
    profile = RefillChargeProfile()
    assert not profile.observe(0, 91, 1000, 1100, 2500, 200)
    assert not profile.observe(5, 91, 1100, 2500, 2500, 200)
    assert not profile.observe(45, 91, 1100, 2500, 2500, 200)
    assert profile.observe(50, 91, 1100, 2500, 2500, 200)
    assert profile.totals == {"90": (5, 5500)}
