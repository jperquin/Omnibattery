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
