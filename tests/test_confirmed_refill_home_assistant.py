"""Phase 2: real Home Assistant Core, simulated telemetry, no battery driver."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta
import json
import logging
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from homeassistant.helpers import frame
from homeassistant.helpers.entity_component import EntityComponent
from pytest_homeassistant_custom_component.common import async_test_home_assistant

from custom_components.omnibattery.pricing import PriceSlot
from custom_components.omnibattery.pricing.chronological import EnergyInterval
from custom_components.omnibattery.tracking.confirmed_refill_preview import (
    ConfirmedRefillPreview, ConfirmedRefillTimelineSensor,
)
from custom_components.omnibattery.tracking.daily_timeline import ACTION_DISCHARGE
from tests.test_optimizer import Q, _request
from tests.test_frontend_daily_operation_runtime import _run as render_daily_operation

ZONE = ZoneInfo("Europe/Amsterdam")
START = datetime(2026, 12, 9, 23, 45, tzinfo=ZONE)
ENTRY = SimpleNamespace(entry_id="phase2_test", data={}, options={})
TIMELINE = "sensor.omnibattery_daily_operation_timeline"
BATTERY_SOC = "sensor.phase2_simulated_battery_soc"


def _scenario():
    intervals = tuple(
        EnergyInterval(START + i * Q, START + (i + 1) * Q, house, 0)
        for i, house in enumerate((0.35, 0.0, 0.0))
    )
    slots = tuple(
        PriceSlot(interval.start, interval.end, price)
        for interval, price in zip(intervals, (0.42, 0.18, 0.18), strict=True)
    )
    return replace(
        _request([0.42, 0.18, 0.18], usable=2, soc=32, discharge=2.5),
        now=START, horizon_end=intervals[-1].end, intervals=intervals, price_slots=slots,
    )


async def _preview(hass, now):
    await hass.config.async_set_time_zone(ZONE.key)
    frame.async_setup(hass)
    component = EntityComponent(logging.getLogger(__name__), "sensor", hass)
    component.register_shutdown()
    preview = ConfirmedRefillPreview(hass, ENTRY, now_provider=now)
    await preview.async_load()
    sensor = ConfirmedRefillTimelineSensor(preview)
    await component.async_add_entities([sensor])
    return preview


@asynccontextmanager
async def _core(config_dir, now):
    async with async_test_home_assistant(config_dir=str(config_dir)) as hass:
        preview = await _preview(hass, now)
        try:
            yield hass, preview
        finally:
            await preview.daily_operation_timeline.async_shutdown()
            await hass.async_stop(force=True)


def _request_with_soc(hass, request):
    soc = float(hass.states.get(BATTERY_SOC).state)
    capacity = request.fleet_capacity_kwh
    usable = capacity * (soc - 12) / 100
    return replace(
        request, fleet_soc_pct=soc, usable_initial_kwh=usable,
        headroom_kwh=request.usable_initial_kwh + request.headroom_kwh - usable,
    )


@pytest.fixture
def isolated_core(pytestconfig, monkeypatch):
    if not pytestconfig.pluginmanager.has_plugin("homeassistant"):
        pytest.skip('Use -o addopts="" for the isolated Home Assistant test')
    # The regular sensor coalesces routine renders for a minute.
    monkeypatch.setattr("custom_components.omnibattery.sensor._DAILY_OPERATION_EVENT_THROTTLE_S", 0)


@pytest.mark.asyncio
async def test_daily_operation_and_refill_target_survive_core_restart(
    tmp_path, isolated_core,
):
    request = _scenario()
    async with _core(tmp_path, START) as (hass, preview):
        hass.states.async_set(BATTERY_SOC, "32")
        request = _request_with_soc(hass, request)
        await preview.async_set_target(request, request.usable_initial_kwh)

        no_tomorrow = replace(request, price_slots=request.price_slots[:1])
        await preview.async_update(no_tomorrow, margin_eur_kwh=0.01)
        await hass.async_block_till_done()
        attrs = hass.states.get(TIMELINE).attributes
        assert attrs["operations"]["planned_discharge_from_battery_kwh"][95] == 0
        assert attrs["confirmed_refill"]["replacement_quarters"] == []
        waiting = await asyncio.to_thread(render_daily_operation, dict(attrs), indexes=[95])
        assert "waiting for confirmed prices" in waiting["notice"]

        plan = await preview.async_update(request, margin_eur_kwh=0.01)
        await hass.async_block_till_done()
        attrs = hass.states.get(TIMELINE).attributes
        assert attrs["operations"]["planned_action_mask"][95] & ACTION_DISCHARGE
        assert attrs["operations"]["planned_discharge_from_battery_kwh"][95] == pytest.approx(0.35)
        assert attrs["sources"]["operation_plan"] == "confirmed_refill_preview"
        planned_charges = [
            row for row in attrs["extended_projection"] if row["grid_to_battery_kwh"] > 0
        ]
        assert planned_charges
        assert all(row["grid_charge_decision"] == "scheduled" for row in planned_charges)
        assert sum(row["grid_to_battery_kwh"] for row in planned_charges) == pytest.approx(
            0.35 / 0.85, abs=0.02,
        )
        charge_index = 96 + planned_charges[0]["extension_index"]
        rendering = await asyncio.to_thread(
            render_daily_operation, dict(attrs), indexes=[charge_index]
        )
        assert rendering["items"][0]["actions"] == ["grid"]
        assert rendering["items"][0]["decision"] == "scheduled"
        assert rendering["paths"]["socForecast"]
        assert "replacement charging is booked" in rendering["notice"]
        stored_after_discharge = plan.plan.trajectory[0][1]

    # A new Core object reads its target from the same real disk-backed HA
    # storage. The new battery reading is lower than the original start-SOC.
    saved = tmp_path / ".storage" / "omnibattery.phase2_test.confirmed_refill_target"
    assert json.loads(saved.read_text())["data"]["target_kwh"] == 2
    midnight = START + Q
    async with _core(tmp_path, midnight) as (restarted, preview):
        assert preview.target.target_kwh == 2
        restarted.states.async_set(BATTERY_SOC, str(12 + stored_after_discharge * 10))
        after = _request_with_soc(restarted, replace(request, now=midnight))
        result = await preview.async_update(after, margin_eur_kwh=0.01)
        await restarted.async_block_till_done()
        state = restarted.states.get(TIMELINE)
        attrs = state.attributes
        assert state.state == "2026-12-10"
        assert attrs["confirmed_refill"]["target_usable_kwh"] == 2
        assert attrs["confirmed_refill"]["refill_gap_kwh"] > 0
        assert attrs["confirmed_refill"]["booked_charge_quarters"]
        assert result.plan.allocations  # There is no new discharge to motivate charging.
        assert result.plan.trajectory[-1][1] == pytest.approx(2, abs=0.02)
        assert sum(x or 0 for x in attrs["operations"]["grid_to_battery_kwh"]) > 0
        recovered = await asyncio.to_thread(render_daily_operation, dict(attrs), indexes=[0, 1])
        assert "restoring stored-energy target" in recovered["notice"]


@pytest.mark.asyncio
async def test_missing_target_does_not_create_a_new_commitment(tmp_path, isolated_core):
    async with _core(tmp_path, START) as (hass, preview):
        assert preview.target is None
        with pytest.raises(ValueError, match="explicit target"):
            await preview.async_update(_scenario(), margin_eur_kwh=0.01)
        await hass.async_block_till_done()
        attrs = hass.states.get(TIMELINE).attributes
        assert attrs["stale"] is True
        assert attrs["confirmed_refill"]["reason"] == "refill_target_unavailable"
        assert not any(attrs["operations"]["planned_action_mask"])
        assert attrs["extended_projection"] == []


@pytest.mark.asyncio
async def test_dynamic_pricing_adapter_requires_accepted_booking_and_restores_target(
    tmp_path, isolated_core,
):
    from custom_components.omnibattery.pricing import CurtailmentPlan
    from custom_components.omnibattery.pricing.engine import DynamicPricingEvaluationHorizon, PricingManager
    from tests.test_pricing_engine import _controller
    from custom_components.omnibattery.pricing.refill_control import CONF_CONFIRMED_REFILL

    entry = SimpleNamespace(entry_id="phase3_test", data={CONF_CONFIRMED_REFILL: True})
    battery = SimpleNamespace(host="test-marstek", data={"battery_soc": 32})
    async def no_op(*args, **kwargs):
        return None

    async def balance():
        return {
            "should_charge": False, "avg_soc": 32, "avg_consumption_kwh": 0.35,
            "energy_deficit_kwh": 0,
        }

    controller = _controller(
        config_entry=entry, coordinators=[battery],
        _should_activate_grid_charging=balance, _dp_eval_retry_count=0,
    )
    request = replace(_scenario(), import_value_margin=0.01)

    def manager_for(hass, current_request):
        manager = PricingManager(hass, controller)
        manager._planning_coordinators = lambda: [battery]
        manager._now = lambda: current_request.now
        manager.energy_horizon_end = lambda now: now.replace(
            hour=0, minute=0, second=0, microsecond=0,
        ) + timedelta(days=1)
        manager._parse_price_data = lambda horizon_end=None, **kw: [
            slot for slot in current_request.price_slots
            if horizon_end is None or slot.start < horizon_end
        ]
        manager._extended_planning_end = lambda _now: current_request.horizon_end
        manager._evaluate_remaining_grid_charging = lambda **kw: balance()
        manager._maybe_refresh_service_prices = no_op
        manager._send_dynamic_pricing_notification = no_op
        manager._build_curtailment_plan = lambda *a, **kw: CurtailmentPlan()
        manager._whole_day_average_price = lambda now: 0.35

        def plan_steps(**_kwargs):
            result = yield current_request
            return result.plan

        manager._build_chronological_plan = plan_steps
        return manager

    async with _core(tmp_path, START) as (hass, _preview_controller):
        manager = manager_for(hass, request)
        adapter = manager.confirmed_refill
        plan = await manager._async_build_dp_plan()
        assert plan.planner == "optimizer"
        assert plan.allocations
        assert not adapter.permits_discharge(START, 3.2)
        adapter.publish(plan, ())
        assert adapter.diagnostics["reason"] == "replacement_not_scheduled"
        assert not adapter.permits_discharge(START, 3.2)
        await manager._evaluate_dynamic_pricing(horizon=DynamicPricingEvaluationHorizon.REMAINING)
        schedule = controller._dynamic_pricing_schedule
        assert schedule.deficit_charging_needed
        assert schedule.selected_slots == [allocation.slot for allocation in plan.allocations]
        assert all(slot.start.date() > START.date() for slot in schedule.selected_slots)
        assert schedule.slot_energy_targets_kwh
        assert adapter.permits_discharge(START, 3.2)
        usable_after = plan.trajectory[0][1]
        assert not adapter.permits_discharge(START, 1.2 + usable_after)
        assert not adapter.permits_discharge(START + Q, 3.2)

        manager._parse_price_data = lambda **kwargs: []
        await manager._evaluate_dynamic_pricing(horizon=DynamicPricingEvaluationHorizon.REMAINING)
        assert controller._dynamic_pricing_schedule is None
        assert adapter.diagnostics["reason"] == "awaiting_prices"
        assert not adapter.permits_discharge(START, 3.2)

    midnight = START + Q
    async with _core(tmp_path, midnight) as (hass, _preview_controller):
        battery.data["battery_soc"] = 12 + usable_after * 10
        after = replace(
            request, now=midnight, fleet_soc_pct=battery.data["battery_soc"],
            usable_initial_kwh=usable_after, headroom_kwh=9.0 - usable_after,
        )
        manager = manager_for(hass, after)
        recovered = await manager._async_build_dp_plan()
        assert recovered.allocations
        assert not recovered.house_delivery
        assert manager.confirmed_refill.diagnostics["target_usable_kwh"] == 2
        assert manager.confirmed_refill.diagnostics["refill_gap_kwh"] > 0


@pytest.mark.asyncio
async def test_optional_top_up_uses_cheapest_confirmed_quarters(tmp_path, isolated_core):
    from custom_components.omnibattery.pricing.refill_control import (
        CONF_REFILL_TOP_UP,
        ConfirmedRefillControl,
    )

    entry = SimpleNamespace(entry_id="top_up_test", data={CONF_REFILL_TOP_UP: True})
    request = _scenario()
    request = replace(
        request, fleet_capacity_kwh=5.12, fleet_soc_pct=90,
        usable_initial_kwh=5.12 * 0.78, headroom_kwh=5.12 * 0.10,
        import_value_margin=0.10,
        price_slots=(
            request.price_slots[0],
            *(PriceSlot(slot.start, slot.end, 0.29) for slot in request.price_slots[1:]),
        ),
    )
    async with _core(tmp_path, START) as (hass, _preview_controller):
        adapter = ConfirmedRefillControl(hass, entry)
        evaluation = await adapter.async_evaluate(request, "test-marstek")
        plan = evaluation.plan
        assert plan.allocations
        assert all(item.slot.price == 0.29 for item in plan.allocations)
        assert not plan.house_delivery
        assert plan.trajectory[-1][1] == pytest.approx(5.12 * 0.88, abs=0.02)
        adapter.publish(plan, [allocation.slot for allocation in plan.allocations])
        assert adapter.top_up_completion_slot() == plan.allocations[-1].slot
        assert adapter.diagnostics["target_soc_pct"] == 100
        assert adapter.diagnostics["refill_gap_kwh"] == pytest.approx(0.512)

        ordinary = ConfirmedRefillControl(
            hass, SimpleNamespace(entry_id=entry.entry_id, data={}),
        )
        result = await ordinary.async_evaluate(request, "test-marstek")
        assert not result.plan.allocations
        assert ordinary.diagnostics["refill_gap_kwh"] == 0


@pytest.mark.asyncio
async def test_top_up_recharges_below_unchanged_discharge_floor(tmp_path, isolated_core):
    from custom_components.omnibattery.pricing.refill_control import (
        CONF_REFILL_TOP_UP,
        ConfirmedRefillControl,
    )

    entry = SimpleNamespace(entry_id="below_floor", data={CONF_REFILL_TOP_UP: True})
    request = replace(_scenario(), refill_configured_floor_kwh=1.2, import_value_margin=0.10)
    async with _core(tmp_path, START) as (hass, _preview_controller):
        adapter = ConfirmedRefillControl(hass, entry)
        await adapter.async_evaluate(request, "test-marstek")
        below = replace(request, fleet_soc_pct=11, usable_initial_kwh=0, headroom_kwh=8.9)
        result = await adapter.async_evaluate(below, "test-marstek")
        assert result.plan.allocations
        assert not result.plan.house_delivery
        assert adapter.diagnostics["target_soc_pct"] == 100
        assert adapter.diagnostics["refill_gap_kwh"] == pytest.approx(8.9)
