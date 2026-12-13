"""Opt-in confirmed-refill adapter for the Dynamic Pricing control planner."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime
from time import monotonic
import logging
import math

from homeassistant.helpers.storage import Store

from ..const import DOMAIN, CONF_FULL_CHARGE_VOLTAGE_TAPER_ENABLED, NORMAL_BALANCE_CHARGE_POWER_W
from .refill_charge_profile import RefillChargeProfile
from .chronological import ChronologicalDiagnostics, ChronologicalEvaluationResult, ChronologicalPlan
from .confirmed_refill import RefillTarget, evaluate_confirmed_refill, refill_diagnostics, refill_fleet

_LOGGER = logging.getLogger(__name__)
CONF_CONFIRMED_REFILL = "experimental_confirmed_refill"
CONF_REFILL_TOP_UP = "confirmed_refill_top_up"


class ConfirmedRefillControl:
    """Persist a fixed target before permitting any economic discharge."""

    def __init__(self, hass, entry) -> None:
        self._hass = hass
        self._top_up = entry.data.get(CONF_REFILL_TOP_UP) is True
        self._store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.confirmed_refill_control")
        self._lock = asyncio.Lock()
        self._profile_store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.refill_charge_profile")
        self._profile = None
        self._taper_w = 0
        self._last_save = -math.inf
        self._target: RefillTarget | None = None
        self._battery_id: str | None = None
        self._autoloaded = False
        self._release: tuple[tuple[datetime, datetime, float], ...] = ()
        self.diagnostics: dict = {"reason": "awaiting_prices"}
        self.projection = None

    def reserve_target(self, soc: float, ceiling: float) -> float | None:
        """Latch a small recovery when top-up is enabled and SOC falls below 12%."""
        target = min(15.0, ceiling)
        active = getattr(self, "reserve_active", False)
        self.reserve_active = self._top_up and soc < target and (active or soc < 12.0)
        return target if self.reserve_active else None

    async def async_attach_charge_profile(self, battery):
        """Observe fresh charge telemetry without changing its setpoints."""
        if not self._top_up or not battery.driver.supports_refill_charge_profile:
            return None
        key = str(getattr(battery.driver, "serial", None) or battery.device_key)
        saved = await self._profile_store.async_load() or {}
        profile = RefillChargeProfile(saved.get("bands") if saved.get("battery") == key else None)
        self._profile = profile

        def observe():
            now = monotonic()
            data = battery.data or {}
            self._taper_w = (
                NORMAL_BALANCE_CHARGE_POWER_W
                if getattr(battery, CONF_FULL_CHARGE_VOLTAGE_TAPER_ENABLED, False)
                else 0
            )
            delivered = battery.driver.ac_register_power_w(data)
            requested = battery.driver.net_power_from_data(data)
            if profile.observe(
                now, data.get("battery_soc"),
                delivered if battery.last_update_success else None,
                requested,
                battery.max_charge_power, self._taper_w,
            ) and now - self._last_save >= 60:
                self._last_save = now
                self._profile_store.async_delay_save(
                    lambda: {"battery": key, "bands": dict(profile.totals)}, 1
                )

        observe()
        return battery.async_add_listener(observe)

    def invalidate(self, reason: str) -> None:
        self._release = ()
        self.projection = None
        self.diagnostics = {"reason": reason}

    async def async_evaluate(self, request, battery_id: str) -> ChronologicalEvaluationResult:
        async with self._lock:
            self.invalidate("awaiting_prices")
            try:
                capacity, floor = refill_fleet(request)
                if not battery_id or not math.isfinite(request.usable_initial_kwh):
                    raise ValueError("Missing battery measurements")
                if not self._autoloaded:
                    saved = await self._store.async_load()
                    if saved is not None:
                        self._target = RefillTarget(**saved["target"])
                        self._battery_id = saved["battery_id"]
                    else:
                        target = RefillTarget(request.usable_initial_kwh, capacity, floor)
                        await self._store.async_save(
                            {"target": target.as_dict(), "battery_id": battery_id}
                        )
                        self._target = target
                        self._battery_id = battery_id
                    self._autoloaded = True
                target = self._target
                if (
                    target is None or self._battery_id != battery_id
                    or not math.isclose(capacity, target.capacity_kwh, abs_tol=1e-6)
                    or not math.isclose(floor, target.floor_kwh, abs_tol=1e-6)
                ):
                    raise ValueError("Stored target belongs to another battery or SOC floor")
            except (OSError, KeyError, TypeError, ValueError):
                _LOGGER.warning("Confirmed refill target unavailable", exc_info=True)
                return self.hold("refill_target_unavailable")
            # Below the operational floor, the model starts from the actual
            # energy so it also reserves time to charge through the missing
            # reserve. Keep the saved target in configured-floor coordinates.
            stored_kwh = capacity * request.fleet_soc_pct / 100
            if stored_kwh < floor:
                target = RefillTarget(target.target_kwh + floor - stored_kwh, capacity, stored_kwh)
                floor = stored_kwh
                request = replace(request, discharge_kw=0.0)

            if self._top_up:
                usable_ceiling = min(
                    request.usable_initial_kwh + request.headroom_kwh, capacity - floor
                )
                target = RefillTarget(usable_ceiling, capacity, floor)
                if self._profile is not None:
                    request = replace(request, refill_charge_bands=self._profile.bands(
                        capacity, floor, request.effective_power_kw * 1000, self._taper_w,
                    ))
            try:
                refill = await self._hass.async_add_executor_job(_evaluate, request, target)
            except ValueError:
                return self.hold("unsupported_refill_configuration")
            except Exception:
                _LOGGER.exception("Confirmed refill evaluation failed")
                return self.hold("refill_evaluation_failed")
            plan = refill.plan
            plan.planner = "optimizer"
            self.diagnostics = refill_diagnostics(request, refill, target)
            if self._top_up:
                self.diagnostics["top_up_enabled"] = True
                self.diagnostics["target_soc_pct"] = round(
                    100 * (target.floor_kwh + target.target_kwh) / target.capacity_kwh, 1
                )
            if request.refill_charge_bands:
                self.diagnostics["charge_profile"] = [
                    {"from_soc_pct": round(100 * (edge + floor) / capacity, 1), "power_w": round(power * 1000)}
                    for edge, power in request.refill_charge_bands
                ]
            plan.confirmed_refill_projection = (request, refill, target)
            return ChronologicalEvaluationResult(
                plan=plan,
                diagnostics=ChronologicalDiagnostics(
                    earliest_projected_depletion=plan.earliest_depletion_at,
                    minimum_projected_energy_kwh=plan.minimum_projected_energy_kwh,
                    deadline_required_kwh=plan.deadline_required_kwh,
                    flexible_required_kwh=plan.flexible_required_kwh,
                    deadline_shortfall_kwh=plan.deadline_shortfall_kwh,
                    total_shortfall_kwh=plan.total_shortfall_kwh,
                    energy_deadlines=tuple(plan.deadlines),
                    reason=refill.reason,
                ),
            )

    def hold(self, reason: str) -> ChronologicalEvaluationResult:
        self.invalidate(reason)
        plan = ChronologicalPlan(reason=reason)
        plan.planner = "optimizer"
        return ChronologicalEvaluationResult(
            plan=plan,
            diagnostics=ChronologicalDiagnostics(
                earliest_projected_depletion=None, minimum_projected_energy_kwh=0,
                deadline_required_kwh=0, flexible_required_kwh=0,
                deadline_shortfall_kwh=0, total_shortfall_kwh=0,
                energy_deadlines=(), reason=reason,
            ),
        )

    def publish(self, plan, selected_slots) -> None:
        """Authorize only matched discharge windows of the accepted control plan."""
        self._release = ()
        self.projection = getattr(plan, "confirmed_refill_projection", None)
        if self.projection is None:
            return
        _request, refill, target = self.projection
        matches = {match.discharge_end for match in refill.matches}
        booked = {slot.start for slot in selected_slots}
        trajectory = dict(refill.plan.trajectory)
        if any(allocation.slot.start not in booked for allocation in refill.plan.allocations):
            self.invalidate("replacement_not_scheduled")
            return
        self._release = tuple(
            (interval.start, interval.end, target.floor_kwh + trajectory[interval.end])
            for interval in refill.plan.intervals
            if interval.end in matches and interval.end in trajectory
        )

    def top_up_completion_slot(self):
        """Keep the last booked top-up quarter available to reach the ceiling."""
        if not self._top_up or self.projection is None:
            return None
        _request, refill, target = self.projection
        plan = refill.plan
        if plan.allocations and plan.trajectory and plan.trajectory[-1][1] >= target.target_kwh - 1e-6:
            return max((allocation.slot for allocation in plan.allocations), key=lambda slot: slot.start)
        return None

    def permits_discharge(self, now: datetime, stored_kwh: float) -> bool:
        """Expire each permission at the end of its slot or projected SOC budget."""
        return any(
            start <= (now if start.tzinfo else now.replace(tzinfo=None)) < end
            and math.isfinite(stored_kwh)
            and stored_kwh > minimum + 1e-6
            for start, end, minimum in self._release
        )


def _evaluate(request, target):
    return evaluate_confirmed_refill(
        request, target_kwh=target.target_kwh,
        margin_eur_kwh=request.import_value_margin,
    )
