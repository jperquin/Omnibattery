"""Home Assistant adapter for the confirmed-refill preview.

The adapter publishes the standard Daily Operation entity contract and has no
path to a device driver. It is exercised in a dedicated Home Assistant test
instance; the production controller does not create it.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import math

from homeassistant.helpers.storage import Store

from ..const import DOMAIN
from ..pricing.chronological import ChronologicalEvaluationRequest
from ..pricing.confirmed_refill import ConfirmedRefillPlan, evaluate_confirmed_refill
from ..pricing.daily_timeline import BatteryProjectionInput, compose_action_mask
from ..sensor import DailyOperationTimelineSensor
from .daily_projection import (
    DailyOperationProjectionRequest,
    build_daily_operation_projection,
    overlay_plan_rows,
)
from .daily_timeline import DailyOperationTimelineManager, GRID_CHARGE_NOT_NEEDED, GRID_CHARGE_SCHEDULED

_SOURCE = "confirmed_refill_preview"
_TOL = 1e-6


@dataclass(frozen=True)
class RefillTarget:
    """An inspectable energy commitment tied to one unchanged fleet."""

    target_kwh: float
    capacity_kwh: float
    floor_kwh: float

    def __post_init__(self) -> None:
        if not (
            all(math.isfinite(x) for x in (self.target_kwh, self.capacity_kwh, self.floor_kwh))
            and 0 <= self.floor_kwh < self.capacity_kwh
            and 0 <= self.target_kwh <= self.capacity_kwh - self.floor_kwh
        ):
            raise ValueError("Invalid stored refill target")

    def as_dict(self) -> dict[str, float]:
        return {
            "target_kwh": self.target_kwh,
            "capacity_kwh": self.capacity_kwh,
            "floor_kwh": self.floor_kwh,
        }


def _fleet(request: ChronologicalEvaluationRequest) -> tuple[float, float]:
    capacity = request.fleet_capacity_kwh
    soc = request.fleet_soc_pct
    if capacity is None or soc is None:
        raise ValueError("The preview needs measured fleet capacity and SOC")
    floor = capacity * soc / 100 - request.usable_initial_kwh
    if abs(floor) <= _TOL:
        floor = 0.0
    return capacity, floor


def _projection(
    request: ChronologicalEvaluationRequest,
    result: ConfirmedRefillPlan,
    target: RefillTarget,
) -> dict:
    plan = result.plan
    now = request.now
    sources = {"operation_plan": _SOURCE}
    if not plan.trajectory:
        return {"intervals": [], "mode": "dynamic_pricing", "sources": sources,
                "plan_evaluated_at": now, "stale": True, "stale_reason": result.reason}

    capacity, floor = target.capacity_kwh, target.floor_kwh
    top = floor + request.usable_initial_kwh + request.headroom_kwh
    start = floor + request.usable_initial_kwh
    efficiency = plan.charge_efficiency
    assert efficiency is not None
    battery = BatteryProjectionInput(
        "refill_preview", start, capacity, 100 * floor / capacity, 100 * top / capacity,
        1000 * request.effective_power_kw, 1000 * (request.discharge_kw or 0),
    )

    def reserve(at, usable, _headroom):
        return usable if any(slot.start <= at < slot.end for slot in plan.holds) else None

    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    extension_hours = max(12, min(24, math.ceil((result.confirmed_until - midnight).total_seconds() / 3600)))
    dto = build_daily_operation_projection(DailyOperationProjectionRequest(
        now=now, plan_intervals=plan.intervals, allocations=plan.allocations,
        battery_inputs=[battery], mode="dynamic_pricing",
        decision_data={"should_charge": bool(plan.allocations)},
        predictive_charging_enabled=True, has_selected_schedule=bool(plan.allocations),
        operation_plan_source=_SOURCE, extension_hours=extension_hours, reserve_floor=reserve,
    ))
    assert dto is not None
    trajectory = dict(plan.trajectory)
    rows = [
        (interval.start, interval.end, 0.0, interval.grid_load_kwh,
         trajectory[interval.end] - request.usable_initial_kwh, 0.0)
        for interval in plan.intervals if interval.end in trajectory
    ]
    dto = overlay_plan_rows(
        dto, rows, start_kwh=start, capacity_kwh=capacity, efficiency=efficiency,
        now=now, floor_kwh=floor, top_kwh=top,
    )
    # The generic overlay derives net flows from the change in stored energy.
    # A charge can finish early and serve the house in the same quarter; use
    # the planner's two gross flows so both events and their energy are shown.
    charged = {
        end: stored / efficiency
        for _start, end, action, _price, stored in plan.quarter_actions
        if action == "charge"
    }
    delivered = {end: kwh for end, kwh, _price in plan.house_delivery}
    for item in (*dto["intervals"], *dto["extended_intervals"]):
        end = item["end"]
        hours = (end - max(item["start"], now)).total_seconds() / 3600
        bought = charged.get(end, 0.0)
        used = delivered.get(end, 0.0)
        item.update(
            grid_to_battery_kwh=bought, charge_to_battery_kwh=bought,
            battery_to_home_kwh=used, discharge_from_battery_kwh=used,
            grid_to_home_kwh=max(0.0, item["consumption_kwh"] - used),
            charge_power_w=1000 * bought / hours if hours > 0 else 0,
            discharge_power_w=1000 * used / hours if hours > 0 else 0,
            action_mask=compose_action_mask(grid_charge=bought > _TOL, discharge=used > _TOL),
            grid_charge_decision=GRID_CHARGE_SCHEDULED if bought > _TOL else GRID_CHARGE_NOT_NEEDED,
        )
    return dto


class ConfirmedRefillPreview:
    """Persist the target before publishing a read-only scheduling preview."""

    def __init__(self, hass, entry, *, now_provider=None) -> None:
        self._hass = hass
        self._store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.confirmed_refill_target")
        self.target: RefillTarget | None = None
        self.diagnostics: dict = {}
        self.daily_operation_timeline = DailyOperationTimelineManager(
            hass, entry, now_provider=now_provider,
        )

    async def async_load(self) -> None:
        saved = await self._store.async_load()
        self.target = RefillTarget(**saved) if saved is not None else None
        await self.daily_operation_timeline.async_load()

    async def async_set_target(
        self, request: ChronologicalEvaluationRequest, target_kwh: float
    ) -> None:
        capacity, floor = _fleet(request)
        target = RefillTarget(target_kwh, capacity, floor)
        await self._store.async_save(target.as_dict())
        self.target = target

    async def async_update(
        self, request: ChronologicalEvaluationRequest, *, margin_eur_kwh: float
    ) -> ConfirmedRefillPlan:
        target = self.target
        capacity, floor = _fleet(request)
        if target is None or not (
            math.isclose(capacity, target.capacity_kwh, abs_tol=_TOL)
            and math.isclose(floor, target.floor_kwh, abs_tol=_TOL)
        ):
            self.diagnostics = {"reason": "refill_target_unavailable"}
            self.daily_operation_timeline.rebuild_future_projection(
                None, now=request.now, mode="dynamic_pricing", stale=True,
                stale_reason="refill_target_unavailable",
            )
            raise ValueError("The preview needs an explicit target for the measured fleet")
        result = await self._hass.async_add_executor_job(
            _evaluate, request, target, margin_eur_kwh,
        )
        self.diagnostics = {
            "reason": result.reason,
            "target_usable_kwh": target.target_kwh,
            "measured_usable_kwh": request.usable_initial_kwh,
            "refill_gap_kwh": max(0.0, target.target_kwh - request.usable_initial_kwh),
            "booked_charge_quarters": [
                allocation.slot.start.isoformat() for allocation in result.plan.allocations
            ],
            "confirmed_until": result.confirmed_until.isoformat(),
            "price_coverage_complete": result.confirmed_until >= request.horizon_end,
            "replacement_quarters": sorted({
                match.charge_start.isoformat() for match in result.matches
            }),
        }
        self.daily_operation_timeline.rebuild_future_projection(
            _projection(request, result, target), now=request.now,
        )
        self.daily_operation_timeline.update_prices(request.price_curve or request.price_slots)
        return result


def _evaluate(request, target, margin):
    return evaluate_confirmed_refill(request, target_kwh=target.target_kwh, margin_eur_kwh=margin)


class ConfirmedRefillTimelineSensor(DailyOperationTimelineSensor):
    """The normal dashboard sensor contract with preview diagnostics."""

    @property
    def device_info(self) -> None:
        # A simulated sensor never claims to belong to a real device.
        return None

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        return {**super().extra_state_attributes, "confirmed_refill": self._controller.diagnostics}
