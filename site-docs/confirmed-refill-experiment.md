# Confirmed refill experiment

This fork has a side-effect-free experimental evaluator for grid-only
self-consumption. It uses the existing Dynamic Pricing optimizer to
produce a single plan containing holds, household discharge and booked
grid charges. The experiment is entered explicitly through
`evaluate_confirmed_refill()`. Home Assistant continues to use the standard
planner.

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

The production controller does not yet create this preview. Before a
physical trial it needs an opt-in execution path and must reconcile the
stored target with metered battery flows while honoring existing availability,
power, manual ownership and other safety limits. The preview excludes
solar, export and weekly full-charge scheduling. The repair step can discard
a slot with some profitable partial delivery, so it is conservative and
does not claim to find the best feasible plan.
