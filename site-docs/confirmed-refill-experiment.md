# Confirmed refill experiment

This fork has a side-effect-free experimental evaluator for grid-only
self-consumption. It uses the existing Dynamic Pricing optimizer to
produce a single plan containing holds, household discharge and booked
grid charges. The experiment is entered explicitly through
`evaluate_confirmed_refill()`. Home Assistant uses the standard planner by
default. The experimental setting uses the same evaluator for Dynamic Pricing.

Feed it a timestamped consumption forecast, confirmed contiguous price
intervals, the battery limits and efficiency, a stored-energy target above
the discharge floor, and a margin per delivered kWh. A gap ends the usable
price horizon. Every planned household discharge is matched to enough
affordable **later** booked charge. The same charge is never allocated twice.
The battery model sizes charge using its power, headroom and the site's grid
import limit. If a candidate discharge fails the match, the evaluator holds
that slot and replans.

Run the simulation and regression cases from the repository root:

```sh
python3.14 -m venv .venv-test
.venv-test/bin/python -m pip install -r requirements-test.txt numpy
.venv-test/bin/python -m pytest -q tests/test_confirmed_refill.py tests/test_optimizer{,_engine,_rules,_house_delivery}.py
```

The cases use synthetic forecasts and include a weak spread, a gap in
confirmed prices, a constrained charge window and a lower measured SOC
after an earlier discharge. The last case passes the original target into
the next evaluation so the plan still books the replacement.

## Isolated Home Assistant preview

Run the Core and panel smoke tests with the Home Assistant test plugin
enabled and Node.js installed:

```sh
.venv-test/bin/python -m pytest -q -o addopts="" tests/test_confirmed_refill_home_assistant.py
```

The test creates two successive Home Assistant Core instances with one
temporary configuration directory. It uses synthetic battery SOC and a
cross-midnight price calendar, never a Modbus connection. The first instance
publishes the preview through the standard Daily Operation entity contract.
The shipped JavaScript panel renders the hold or booked charge from that
entity's actual payload. The second instance restores the stored target
from Home Assistant's disk storage, receives a lower SOC, and independently
shows the outstanding booked charge. The missing-target test checks that
the preview cannot replace an absent target with a lower measured SOC.

## Dynamic Pricing execution trial

In the integration's Dynamic Pricing setup, enable **Confirmed replacement
charging**. Use one automatically controlled battery. The target starts at
the first valid measured usable SOC and is saved before the first discharge
permission. Reloading or restarting Home Assistant preserves the target.
Every new plan uses the latest measured SOC to calculate the remaining
energy gap. SOC resolution and the control loop's sampling interval limit
the precision of the discharge budget.

A matched delivery can run only after the replacement allocations enter
the native charging schedule. Daily Operation uses that accepted plan and
shows the reason when no replacement is booked. The schedule can include
tomorrow's slots when the existing planning horizon extends far enough.
The experiment supports grid-only self-consumption. Solar, export,
guaranteed-floor and weekly full-charge plans are outside this trial.
Existing manual ownership and protection overrides still apply.

The automated test exercises the actual Dynamic Pricing calendar assembly
with a scripted load-and-price request, including an after-midnight
reservation and a second Home Assistant Core reading the stored target.
A hardware trial still needs to verify the driver's commands and the
battery telemetry during both planned slots.

Enable **Top up to maximum SOC in the cheapest confirmed quarters** in
the same Dynamic Pricing setup to request a top-up even before any battery
energy has been delivered. This uses the battery's configured charge
ceiling and the confirmed prices inside the control horizon. The manual
price ceiling, when set, still applies. The additional arbitrage margin
continues to govern discharge permissions. Turning the option off restores
the original persisted usable-energy target.

For a directly connected Marstek, top-up learns delivered AC power in SOC
bands from fresh charge telemetry. It excludes low manual power requests
except in the voltage-taper range, and ignores gaps between polls. The
time-weighted profile is saved locally, keyed to the battery. The scheduler
uses 90% of the learned power for headroom and assumes the configured
voltage taper in the last 2% until those readings are available. It still
respects the configured power and price limits. The last booked slot can
continue toward the SOC ceiling if earlier slots delivered less than
projected.

The 10 December 2026 replay used the Venus E V3's measured AC watts,
commanded watts and SOC from 04:00–05:00 and the confirmed Zonneplan prices
from 03:00–07:00. Starting at the observed 68% SOC, the model booked seven
quarters from 04:00 to 05:45 instead of three. It projected 100% in those
quarters with the learned curve. The replay uses the same charge session
to learn and evaluate the curve, so it tests schedule sizing rather than
repeatability on future nights. The final 98–100% band was unobserved in
that overnight session and used the configured-taper fallback.

With the optional top-up enabled, below 12% SOC a single automatically
controlled battery can charge immediately up to 15% (or its configured
charge ceiling, if lower). This small reserve recovery bypasses price
selection while keeping the existing meter, demand and charge protections.
Dynamic Pricing replans once the reserve is recovered. A network connection
and usable grid telemetry are still required.
