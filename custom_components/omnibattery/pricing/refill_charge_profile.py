"""Time-weighted AC charge power by measured SOC for the optional full top-up."""
from __future__ import annotations

from bisect import bisect_right
from math import isfinite

SOC_BANDS = (0, 80, 90, 95, 96, 98)
MIN_SAMPLE_SECONDS = 120
MAX_SAMPLE_GAP_SECONDS = 35
_CHARGE_HISTORY_SECONDS = 7200


class RefillChargeProfile:
    """Learn delivered watts while the battery is commanded to charge."""

    def __init__(self, totals=None):
        self.totals = totals if totals is not None else {}
        self._previous = None

    def observe(self, at, soc, delivered_w, requested_w, rated_w, taper_w):
        """Integrate the preceding sample through the next telemetry poll."""
        previous, self._previous = self._previous, None
        values = (at, soc, delivered_w, requested_w, rated_w, taper_w)
        if not all(isinstance(value, (int, float)) and isfinite(value) for value in values):
            return False
        if not 0 <= soc < 100 or not 0 <= delivered_w <= rated_w * 1.15 or rated_w <= 0:
            return False
        minimum_request = min(rated_w * 0.9, taper_w * 0.95) if soc >= 95 and taper_w else rated_w * 0.9
        if requested_w < minimum_request:
            return False
        band = SOC_BANDS[bisect_right(SOC_BANDS, soc) - 1]
        self._previous = (at, band, delivered_w)
        if previous is None:
            return False
        last_at, last_band, last_power = previous
        duration = at - last_at
        if not 0 < duration <= MAX_SAMPLE_GAP_SECONDS:
            return False
        seconds, watt_seconds = self.totals.get(str(last_band), (0.0, 0.0))
        keep = min(1.0, (_CHARGE_HISTORY_SECONDS - duration) / seconds) if seconds else 1.0
        self.totals[str(last_band)] = (
            seconds * keep + duration, watt_seconds * keep + last_power * duration,
        )
        return True

    def bands(self, capacity_kwh, floor_kwh, ceiling_w, taper_w):
        """Translate SOC edges to usable kWh and give the plan a 10% time margin."""
        bands = {}
        watts = ceiling_w
        for soc in SOC_BANDS:
            seconds, watt_seconds = self.totals.get(str(soc), (0.0, 0.0))
            if seconds >= MIN_SAMPLE_SECONDS and watt_seconds > 0:
                watts = min(watts, watt_seconds / seconds * 0.90)
            if soc == 98 and taper_w and seconds < MIN_SAMPLE_SECONDS:
                watts = min(watts, taper_w * 0.90)
            edge = max(0.0, capacity_kwh * soc / 100 - floor_kwh)
            previous_power = next(reversed(bands.values()), ceiling_w / 1000)
            if watts / 1000 != previous_power:
                bands[edge] = watts / 1000
        return tuple(sorted(bands.items()))
