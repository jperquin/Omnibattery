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

Before device trials, the controller needs to carry the target across
restarts and replans and reconcile it with metered energy. It also needs to
publish the resulting plan to Daily Operation and enforce its holds and
energy quantities through the usual control path. This prototype excludes
solar, export and weekly full-charge scheduling. The repair step can discard
a slot with some profitable partial delivery, so it is conservative and
does not claim to find the best feasible plan.
