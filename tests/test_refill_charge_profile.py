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


def test_backup_reserve_recovers_to_15_and_respects_the_ceiling():
    from custom_components.omnibattery.pricing.refill_control import ConfirmedRefillControl

    controller = ConfirmedRefillControl.__new__(ConfirmedRefillControl)
    controller._top_up = True
    assert controller.reserve_target(12, 100) is None
    assert controller.reserve_target(11, 100) == 15
    assert controller.reserve_target(13, 100) == 15
    assert controller.reserve_target(15, 100) is None
    assert controller.reserve_target(14, 100) is None
    assert controller.reserve_target(11, 14) == 14


@pytest.mark.asyncio
async def test_reserve_uses_guarded_grid_charger_then_replans():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from custom_components.omnibattery.pricing.engine import DynamicPricingEvaluationHorizon, PricingManager
    from custom_components.omnibattery.pricing.refill_control import ConfirmedRefillControl

    battery = Mock(is_available=True, data={"battery_soc": 11})
    controller = SimpleNamespace(
        coordinators=[battery], predictive_charging_overridden=False,
        _is_manual_slot_owned=lambda _: False, _is_backup_function_active=lambda _: False,
        _charge_ceiling_soc=lambda _: 100, _current_price_slot_active=False,
        _handle_predictive_grid_charging=AsyncMock(), _set_battery_power=AsyncMock(),
    )
    manager = PricingManager(None, controller)
    manager.confirmed_refill = ConfirmedRefillControl.__new__(ConfirmedRefillControl)
    manager.confirmed_refill._top_up = True
    manager._planning_coordinators = lambda: [battery]
    manager._reset_predictive_demand_runtime = Mock()
    manager._evaluate_dynamic_pricing = AsyncMock()

    assert await manager._handle_refill_reserve()
    assert controller._refill_reserve_targets == {battery: 15}
    battery.data["battery_soc"] = 13
    assert await manager._handle_refill_reserve()
    assert controller._handle_predictive_grid_charging.await_count == 2

    battery.data["battery_soc"] = 15
    assert not await manager._handle_refill_reserve()
    assert controller._refill_reserve_targets is None
    controller._set_battery_power.assert_awaited_once_with(battery, 0, 0)
    manager._evaluate_dynamic_pricing.assert_awaited_once_with(
        horizon=DynamicPricingEvaluationHorizon.REMAINING,
    )
