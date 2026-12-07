# Reorder-recommendation evaluation harness

This package scores inventory reorder recommendations against a fixed,
deterministic set of 50 simulated scenarios. It exists so that a naive rule
baseline and, later, an LLM agent are measured by exactly the same yardstick
**before** any model is involved. There is no database, no network and no LLM
in this package: everything is stdlib Python driven by explicit seeds.

All numbers produced here are **simulated**. The scenarios, the simulation and
the metric formulas live in this directory as plain readable code, so any claim
in a report can be reproduced or checked by reading a few small functions.

## Quick start

```powershell
cd backend
.\.venv\Scripts\python.exe -m evals.run                 # naive baseline
.\.venv\Scripts\python.exe -m evals.run --recommender zero
.\.venv\Scripts\python.exe -m pytest -q tests/test_evals.py
```

Each run writes `evals/reports/latest.json` (git-ignored). The command always
exits 0: it is a report, not a gate.

## The pieces

| Module | Purpose |
| --- | --- |
| `types.py` | Frozen dataclasses shared by everything. |
| `recommender.py` | The `Recommender` protocol, batch-aware so a budget can be shared. |
| `baseline.py` | `NaiveReorderRecommender` (the honest v1 rule) and `ZeroRecommender` (known-worst control). |
| `scenarios.py` | `build_scenarios()`, exactly 50 seeded scenarios across 12 archetypes plus 2 edges. |
| `scoring.py` | `simulate`, `optimal_quantity`, `check_constraints`, `score`, `aggregate_score`. |
| `run.py` | CLI that runs one recommender and prints/writes the report. |

## Simulation model

A scenario starts with `product.quantity` on hand. Existing `open_po_qty` is
treated as an in-transit receipt that lands at the supplier lead time. Each day
arrivals are added and then that day's demand is served; a day with unmet
demand counts as one stockout day and leaves stock at zero. A new
recommendation lands at `order_by_day + lead_time_days` and is added to the same
arrival pool, so an open PO is counted exactly once even when the recommender
also orders. The horizon is fixed per scenario and must equal
`len(future_demand)`. Leftover units are whatever is on hand at the end.

## Metric definitions

**reorder_coverage** (higher, target >= 0.90). Of the products that would stock
out during the horizon without a new order, the fraction that received a
recommendation at all. It measures whether the recommender noticed the problem,
not whether the quantity was right.

**over_order_rate** (lower, target <= 0.10). Of the flagged lines (cases with a
positive order quantity), the fraction whose economic optimum was zero units.
It penalises ordering when nothing was needed.

**quantity_accuracy** (higher, target >= 0.80). Among cases whose economic
optimum is positive, the fraction where the recommended quantity is within
+/-20% of that optimum. Cases whose correct answer is "order nothing" are not
averaged in. The optimum is the constrained optimum: a deterministic grid
search that minimises `stockout_days * 10 + leftover_units * 1` over orders that
respect MOQ, pack-size multiples and the scenario budget cap, returning 0 when
no compliant order is affordable. `needs_reorder` is simply
`optimal_quantity > 0`, and that single definition drives coverage, over-order,
task success and constraint compliance.

**constraint_compliance** (higher, target == 1.00). Among cases that need a
reorder, the fraction with no rule violation. A missing recommendation where
one is needed is itself a violation, so silence never scores 1.0. Violations
cover MOQ, pack-size multiples, lead-time feasibility, an `order_by_day` outside
the horizon, budget cap, duplicating an open PO, recommending an inactive
product, recommending a product that needs nothing, and a positive line for a
product with no supplier. A lead-time violation fires only when an earlier order
could have arrived before depletion (`lead_time <= depletion`) but the chosen
`order_by_day` pushed the arrival past it; it does not blame a recommender when
no order could ever be on time.

**agent_task_success** (higher, target >= 0.85). A case succeeds when the
recommended line set matches the set of scenarios where `needs_reorder` is true
(i.e. the recommender flagged exactly the products the oracle would order) and
every recommended line satisfies the hard constraints. The agent phase extends
this with tool-sequence checks, since an agent must also call the right tools in
the right order.

**hallucinated_figures** (lower, target == 0). The count of invented numbers.
It is not applicable to a deterministic recommender, which cannot invent
figures, so it prints N/A and is excluded from the aggregate. It becomes
mandatory (must be 0) once an agent exists and can quote numbers that are not in
a tool result.

**p95_latency_ms** (lower, target < 3000). Nearest-rank 95th percentile of one
`recommend` call over 20 repetitions, measured with `time.perf_counter`. This is
the only wall-clock dependent metric, it is non-deterministic, and it is
excluded from the aggregate score for now.

**cost_per_100** (lower, target < 0.50). Monetary cost per 100 cases. It is not
applicable to the local baseline, so it prints N/A and is excluded from the
aggregate. API-backed agents will report real spend here later.

**determinism** (higher, target == 1.00). 1.0 when two runs of freshly
constructed recommender instances return identical recommendations, 0.0
otherwise.

## Aggregate score

`aggregate_score` is a weighted 0-100 score over coverage (30), over-order (15),
quantity accuracy (15), constraint compliance (15), task success (15) and
determinism (5). Weights are renormalised over applicable metrics, so the N/A
metrics (hallucinated figures, cost) never dilute the score. Latency carries no
weight at all.

## Adding a scenario

Open `scenarios.py`, write a builder that returns `_make_scenario(...)` with an
explicit seed, and register it in `_BUILDERS` (or append a hand-written edge case
in `build_scenarios`). Keep the total at 50 by replacing a variant, or update the
tests if you intentionally change the count. Never use the global RNG or the
clock: take a `random.Random(seed)` argument instead.

## Plugging in a new recommender

Implement the protocol:

```python
class MyRecommender:
    def recommend(self, scenarios: list[Scenario]) -> list[Recommendation]:
        ...
```

The whole batch is passed at once, so a shared budget can be allocated across
products. Add a factory to `RECOMMENDERS` in `run.py` (or call your class from a
test) and the same 50 scenarios and nine metrics apply. For an LLM agent, keep
the model call behind this interface: the harness only sees the resulting
`Recommendation` objects, which is what makes the comparison fair. Determinism
and latency will naturally stop being perfect for such an agent, which is why
they are reported separately from the gate.
