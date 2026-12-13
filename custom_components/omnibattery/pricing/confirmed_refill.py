"""Experimental, pure Dynamic Pricing evaluator for matched discharge and refill."""

from dataclasses import dataclass, replace
from datetime import datetime
import math

from . import PriceSlot
from .chronological import ChronologicalEvaluationRequest, ChronologicalPlan
from .optimizer import optimize_charge

_EPSILON = 1e-6


@dataclass(frozen=True)
class RefillMatch:
    discharge_end: datetime
    charge_start: datetime
    delivered_kwh: float
    replacement_grid_kwh: float


@dataclass(frozen=True)
class ConfirmedRefillPlan:
    plan: ChronologicalPlan
    matches: tuple[RefillMatch, ...]
    confirmed_until: datetime
    reason: str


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


def refill_fleet(request: ChronologicalEvaluationRequest) -> tuple[float, float]:
    capacity = request.fleet_capacity_kwh
    soc = request.fleet_soc_pct
    if capacity is None or soc is None:
        raise ValueError("The preview needs measured fleet capacity and SOC")
    floor = request.refill_configured_floor_kwh
    if floor is None:
        floor = capacity * soc / 100 - request.usable_initial_kwh
    if abs(floor) <= _EPSILON:
        floor = 0.0
    return capacity, floor


def refill_diagnostics(request, result, target) -> dict:
    """JSON-safe diagnostics shared by the preview and control plan."""
    return {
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


def _priced_prefix(request: ChronologicalEvaluationRequest):
    slots = sorted(
        (slot for slot in (request.price_curve or request.price_slots)
         if math.isfinite(slot.price)),
        key=lambda slot: slot.start,
    )
    intervals = []
    used_slots = []
    end = request.now
    index = 0
    for interval in sorted(request.intervals, key=lambda value: value.start):
        if interval.start < request.now:
            continue
        if interval.start != end or interval.end > request.horizon_end:
            break
        while index < len(slots) and slots[index].end <= interval.start:
            index += 1
        if index == len(slots):
            break
        slot = slots[index]
        # An overlap is ambiguous, including one starting inside a quarter.
        if (slot.start > interval.start or slot.end < interval.end
                or (index + 1 < len(slots) and slots[index + 1].start < interval.end)):
            break
        intervals.append(interval)
        if not used_slots or used_slots[-1] != slot:
            used_slots.append(slot)
        end = interval.end
    return tuple(intervals), tuple(used_slots), end


def _match_refills(plan, efficiency, margin):
    """Match only booked future charges, never reuse the same stored kWh."""
    pending = []
    matches = []
    deliveries = iter(plan.house_delivery)
    delivery = next(deliveries, None)
    for charge_start, _end, action, price, stored in plan.quarter_actions:
        if action != "charge":
            continue
        while delivery is not None and delivery[0] <= charge_start:
            end, delivered, avoided = delivery
            pending.append((avoided, end, delivered))
            delivery = next(deliveries, None)
        # Match the most price-constrained deliveries first. A cheaper charge
        # can fill more claims; each kWh may be assigned only once.
        pending.sort()
        remaining = stored * efficiency
        for index, (avoided, end, delivered) in enumerate(pending):
            if remaining <= _EPSILON:
                break
            if price / (efficiency * efficiency) + margin > avoided + _EPSILON:
                continue
            matched = min(remaining, delivered)
            if matched > _EPSILON:
                matches.append(RefillMatch(
                    end, charge_start, matched, matched / (efficiency * efficiency)
                ))
                pending[index] = (avoided, end, delivered - matched)
                remaining -= matched
    unmatched = {end for _price, end, kwh in pending if kwh > _EPSILON}
    if delivery is not None:
        unmatched.add(delivery[0])
        unmatched.update(end for end, _kwh, _price in deliveries)
    return tuple(matches), unmatched


def evaluate_confirmed_refill(
    request: ChronologicalEvaluationRequest,
    *,
    target_kwh: float,
    margin_eur_kwh: float,
) -> ConfirmedRefillPlan:
    """Return mutually consistent booked grid charges and household discharge.

    The caller supplies a fixed stored-energy target, rather than resetting
    the target to live SOC after every dispatch. This evaluator does not write
    that target or send commands. Manual operation and energy exported to the
    grid are outside this first version.
    """
    efficiency = request.import_value_efficiency
    cap = request.usable_initial_kwh + request.headroom_kwh
    if (efficiency is None or not 0 < efficiency <= 1
            or not math.isfinite(cap) or not 0 <= target_kwh <= cap
            or not math.isfinite(margin_eur_kwh) or margin_eur_kwh < 0):
        raise ValueError("Invalid confirmed-refill limits")
    if (request.sell_allowed or request.room_threshold is not None
            or request.full_by is not None or request.floor_kwh > 0
            or request.export_choice_allowed or request.solar_delay_margin_h is not None
            or any(interval.solar_kwh > _EPSILON for interval in request.intervals)):
        raise ValueError("Confirmed refill currently supports grid-only self-consumption")
    intervals, slots, end = _priced_prefix(request)
    if not intervals:
        return ConfirmedRefillPlan(
            ChronologicalPlan(reason="awaiting_prices"), (), end, "awaiting_prices"
        )
    blocked = set()
    limited = replace(
        request, intervals=intervals, price_curve=slots, horizon_end=end,
        refill_target_kwh=target_kwh, hold_allowed=True,
    )
    while True:
        plan = optimize_charge(replace(limited, refill_blocked_slots=frozenset(blocked))).plan
        matches, unmatched = _match_refills(plan, math.sqrt(efficiency), margin_eur_kwh)
        target_reached = plan.trajectory[-1][1] >= target_kwh - _EPSILON
        if not target_reached:
            unmatched.update(item[0] for item in plan.house_delivery)
        if not unmatched:
            reason = "confirmed_refill" if matches else "no_profitable_confirmed_refill"
            if not target_reached:
                reason = "refill_target_unreachable"
            return ConfirmedRefillPlan(plan, matches, end, reason)
        newly_blocked = {
            slot.start for slot in slots
            if any(slot.start < delivery_end <= slot.end for delivery_end in unmatched)
        } - blocked
        if not newly_blocked:
            raise RuntimeError("Unmatched delivery is outside the confirmed plan")
        blocked.update(newly_blocked)
