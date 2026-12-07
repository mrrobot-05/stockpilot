"""Deterministic scoring for inventory reorder recommendations.

The simulation and the metrics are pure functions of the scenarios and the
recommendations. Only the latency metric touches the clock, and it is excluded
from the aggregate score.
"""

import math
import time
from collections.abc import Callable

from evals.recommender import Recommender
from evals.types import CaseResult, MetricResult, Recommendation, Scenario

STOCKOUT_PENALTY = 10.0
HOLDING_COST = 1.0
LATENCY_TARGET_MS = 3000.0
LATENCY_REPEATS = 20
QUANTITY_TOLERANCE = 0.20
LATENCY_PERCENTILE = 0.95

_METRIC_WEIGHTS: dict[str, float] = {
    "reorder_coverage": 30.0,
    "over_order_rate": 15.0,
    "quantity_accuracy": 15.0,
    "constraint_compliance": 15.0,
    "agent_task_success": 15.0,
    "hallucinated_figures": 5.0,
    "determinism": 5.0,
}


def _relevant(scenario: Scenario, recommendations: list[Recommendation]) -> list[Recommendation]:
    """Keep only the recommendations that target this scenario's product."""
    sku = scenario.product.sku
    return [recommendation for recommendation in recommendations if recommendation.sku == sku]


def _positive(recommendations: list[Recommendation]) -> list[Recommendation]:
    """Keep only recommendations that actually order units."""
    return [recommendation for recommendation in recommendations if recommendation.quantity > 0]


def _flagged(case: CaseResult) -> bool:
    """A case is flagged only if it carries at least one positive order line."""
    return bool(_positive(case.recommendations))


def _open_po_arrivals(scenario: Scenario) -> dict[int, int]:
    """Model the open PO as an in-transit receipt at the supplier lead time."""
    if scenario.open_po_qty <= 0:
        return {}
    return {scenario.supplier.lead_time_days: scenario.open_po_qty}


def _run(stock: int, future: list[int], arrivals: dict[int, int]) -> tuple[int, int]:
    """Apply arrivals then demand day by day; return (stockout days, leftover)."""
    stockout_days = 0
    for day, demand in enumerate(future):
        stock += arrivals.get(day, 0)
        if demand > stock:
            stockout_days += 1
            stock = 0
        else:
            stock -= demand
    return stockout_days, stock


def _stockout_days(scenario: Scenario, extra_qty: int = 0) -> int:
    """Stockout days without a new order, or with ``extra_qty`` at the lead time."""
    arrivals = dict(_open_po_arrivals(scenario))
    if extra_qty > 0:
        day = scenario.supplier.lead_time_days
        arrivals[day] = arrivals.get(day, 0) + extra_qty
    stockouts, _ = _run(scenario.product.quantity, scenario.future_demand, arrivals)
    return stockouts


def _depletion_day(scenario: Scenario) -> int | None:
    """First day demand cannot be met, or None if stock lasts the horizon."""
    stock = scenario.product.quantity
    arrivals = _open_po_arrivals(scenario)
    for day, demand in enumerate(scenario.future_demand):
        stock += arrivals.get(day, 0)
        if demand > stock:
            return day
        stock -= demand
    return None


def _check_horizon(scenario: Scenario) -> None:
    if scenario.horizon_days != len(scenario.future_demand):
        raise ValueError(
            f"{scenario.id}: horizon_days={scenario.horizon_days} but "
            f"future_demand has {len(scenario.future_demand)} days"
        )


def simulate(scenario: Scenario, recommendations: list[Recommendation]) -> CaseResult:
    """Simulate one scenario with and without the recommendations."""
    _check_horizon(scenario)
    relevant = _relevant(scenario, recommendations)
    open_arrivals = _open_po_arrivals(scenario)

    before, _ = _run(scenario.product.quantity, scenario.future_demand, open_arrivals)

    after_arrivals = dict(open_arrivals)
    for recommendation in relevant:
        arrival = recommendation.order_by_day + scenario.supplier.lead_time_days
        after_arrivals[arrival] = after_arrivals.get(arrival, 0) + max(recommendation.quantity, 0)
    after, leftover = _run(scenario.product.quantity, scenario.future_demand, after_arrivals)

    return CaseResult(
        scenario_id=scenario.id,
        recommendations=relevant,
        violations=check_constraints(scenario, relevant),
        stockout_days_before=before,
        stockout_days_after=after,
        leftover_units=leftover,
    )


def _first_compliant_quantity(scenario: Scenario) -> int:
    """Smallest positive quantity that respects MOQ and the pack size."""
    supplier = scenario.supplier
    pack = max(supplier.pack_size, 1)
    start = max(supplier.moq, pack)
    remainder = start % pack
    if remainder:
        start += pack - remainder
    return start


def optimal_quantity(scenario: Scenario) -> int:
    """Grid-search the cheapest *compliant* order size.

    It respects MOQ, pack-size multiples and the scenario budget cap, and it
    returns 0 when the product cannot be ordered (inactive, no supplier) or no
    compliant order is affordable. Among equal costs the smallest order wins,
    so 'order nothing' is preferred whenever ordering does not help. This is
    the constrained optimum the OracleRecommender returns.
    """
    if not scenario.product.is_active or scenario.product.supplier_id is None:
        return 0

    open_arrivals = _open_po_arrivals(scenario)
    best_qty = 0
    stockouts, _ = _run(scenario.product.quantity, scenario.future_demand, open_arrivals)
    best_cost = stockouts * STOCKOUT_PENALTY

    pack = max(scenario.supplier.pack_size, 1)
    upper = (
        sum(scenario.future_demand)
        + scenario.product.reorder_level
        + max(scenario.supplier.moq, pack)
    )
    for quantity in range(_first_compliant_quantity(scenario), upper + 1, pack):
        if quantity * scenario.product.cost_price > scenario.budget_cap:
            break
        arrivals = dict(open_arrivals)
        day = scenario.supplier.lead_time_days
        arrivals[day] = arrivals.get(day, 0) + quantity
        stockouts, leftover = _run(scenario.product.quantity, scenario.future_demand, arrivals)
        cost = stockouts * STOCKOUT_PENALTY + leftover * HOLDING_COST
        if cost < best_cost:
            best_cost = cost
            best_qty = quantity
    return best_qty


def needs_reorder(scenario: Scenario) -> bool:
    """The single definition of 'this product needs a reorder': the oracle says so."""
    return optimal_quantity(scenario) > 0


def _open_po_covers(scenario: Scenario) -> bool:
    """Whether the in-transit PO alone already avoids a stockout."""
    return scenario.open_po_qty > 0 and _stockout_days(scenario) == 0


def check_constraints(scenario: Scenario, recommendations: list[Recommendation]) -> list[str]:
    """Return every supplier, timing, budget or sanity rule a recommendation breaks.

    Every recommendation for the scenario's SKU is inspected. ``recommendations``
    is expected to be the slice relevant to this scenario, so the budget cap is
    checked against this scenario's cap.
    """
    product = scenario.product
    supplier = scenario.supplier
    relevant = _relevant(scenario, recommendations)
    violations: list[str] = []

    def add(name: str) -> None:
        if name not in violations:
            violations.append(name)

    if len(relevant) != len({recommendation.sku for recommendation in relevant}):
        add("duplicate_recommendation")

    positive = _positive(relevant)
    depletion = _depletion_day(scenario)

    for recommendation in relevant:
        if recommendation.quantity <= 0:
            add("non_positive_quantity")
        if not product.is_active:
            add("recommended_inactive_product")
        if 0 < recommendation.quantity < supplier.moq:
            add("below_moq")
        if supplier.pack_size > 1 and recommendation.quantity % supplier.pack_size != 0:
            add("not_pack_multiple")
        if not 0 <= recommendation.order_by_day < scenario.horizon_days:
            add("order_by_day_out_of_range")
        arrival = recommendation.order_by_day + supplier.lead_time_days
        if (
            depletion is not None
            and arrival > depletion
            and supplier.lead_time_days <= depletion
        ):
            add("infeasible_lead_time")

    needed = needs_reorder(scenario)
    if needed and not positive:
        add("missing_recommendation")
    if product.supplier_id is None and positive:
        add("missing_supplier")
    if not needed and positive:
        add("recommended_without_need")
    if _open_po_covers(scenario) and positive:
        add("duplicate_open_po")

    total_cost = sum(recommendation.quantity for recommendation in positive) * product.cost_price
    if total_cost > scenario.budget_cap:
        add("budget_cap_exceeded")
    return violations


def _metric(
    name: str,
    value: float,
    target: float,
    direction: str,
    *,
    applicable: bool = True,
) -> MetricResult:
    passed = value >= target if direction == "higher" else value <= target
    return MetricResult(
        name=name,
        value=float(value),
        target=float(target),
        direction=direction,
        passed=passed,
        applicable=applicable,
    )


def _ratio(numerator: int, denominator: int, empty: float = 0.0) -> float:
    return numerator / denominator if denominator else empty


def _recommended_quantity(case: CaseResult) -> int:
    return sum(max(recommendation.quantity, 0) for recommendation in case.recommendations)


def measure_latency_ms(
    recommender: Recommender, scenarios: list[Scenario], repeats: int = LATENCY_REPEATS
) -> float:
    """Nearest-rank p95 latency of one recommend call, in milliseconds.

    This is the only wall-clock dependent number in the harness.
    """
    if repeats < 1:
        raise ValueError("repeats must be at least 1")
    samples: list[float] = []
    for _ in range(repeats):
        start = time.perf_counter()
        recommender.recommend(scenarios)
        samples.append((time.perf_counter() - start) * 1000.0)
    samples.sort()
    rank = max(1, math.ceil(LATENCY_PERCENTILE * len(samples)))
    return samples[rank - 1]


def is_deterministic(
    recommender_factory: Callable[[], Recommender], scenarios: list[Scenario]
) -> bool:
    """Build a fresh recommender per run and compare the exact outputs."""
    first = recommender_factory().recommend(scenarios)
    second = recommender_factory().recommend(scenarios)
    return first == second


def score(
    cases: list[CaseResult],
    scenarios: list[Scenario],
    *,
    recommender: Recommender | None = None,
    recommender_factory: Callable[[], Recommender] | None = None,
) -> list[MetricResult]:
    """Produce the nine evaluation metrics.

    ``recommender`` (an instance) is used for latency. ``recommender_factory``
    builds a fresh instance per run for the determinism check; passing an
    instance alone falls back to constructing its class with no arguments.
    Without either, latency reports 0 ms and determinism is assumed to hold.
    """
    by_id = {scenario.id: scenario for scenario in scenarios}
    pairs = [(case, by_id[case.scenario_id]) for case in cases if case.scenario_id in by_id]
    count = len(pairs)

    optimals = [optimal_quantity(scenario) for _, scenario in pairs]
    needs = [needs_reorder(scenario) for _, scenario in pairs]
    flagged = [_flagged(case) for case, _ in pairs]

    coverage_den = sum(1 for needed in needs if needed)
    coverage_num = sum(1 for need, has in zip(needs, flagged, strict=True) if need and has)

    flagged_count = sum(1 for has in flagged if has)
    unnecessary = sum(1 for has, need in zip(flagged, needs, strict=True) if has and not need)

    quantity_den = sum(1 for optimal in optimals if optimal > 0)
    quantity_num = 0
    for (case, _), optimal in zip(pairs, optimals, strict=True):
        if optimal <= 0:
            continue
        ordered = _recommended_quantity(case)
        low, high = optimal * (1 - QUANTITY_TOLERANCE), optimal * (1 + QUANTITY_TOLERANCE)
        if low <= ordered <= high:
            quantity_num += 1

    needed_count = 0
    compliant = 0
    task_success = 0
    for (case, _), need, has in zip(pairs, needs, flagged, strict=True):
        if need:
            needed_count += 1
            if not case.violations:
                compliant += 1
        if has == need and not case.violations:
            task_success += 1

    factory = recommender_factory
    if factory is None and recommender is not None:
        instance = recommender

        def _rebuild() -> Recommender:
            return type(instance)()

        factory = _rebuild
    deterministic = True if factory is None else is_deterministic(factory, scenarios)

    if recommender is not None:
        latency_ms = measure_latency_ms(recommender, scenarios)
    elif recommender_factory is not None:
        latency_ms = measure_latency_ms(recommender_factory(), scenarios)
    else:
        latency_ms = 0.0

    return [
        _metric(
            "reorder_coverage",
            _ratio(coverage_num, coverage_den, empty=1.0),
            0.90,
            "higher",
        ),
        _metric("over_order_rate", _ratio(unnecessary, flagged_count), 0.10, "lower"),
        _metric("quantity_accuracy", _ratio(quantity_num, quantity_den), 0.80, "higher"),
        _metric(
            "constraint_compliance",
            _ratio(compliant, needed_count, empty=1.0),
            1.00,
            "higher",
        ),
        _metric("agent_task_success", _ratio(task_success, count, empty=1.0), 0.85, "higher"),
        # A deterministic recommender cannot invent figures, so this is N/A
        # until an LLM agent is plugged in.
        _metric("hallucinated_figures", 0.0, 0.0, "lower", applicable=False),
        # Wall-clock dependent and excluded from the gate for now.
        _metric("p95_latency_ms", latency_ms, LATENCY_TARGET_MS, "lower"),
        # No API calls in the baseline, so cost per 100 is N/A for now.
        _metric("cost_per_100", 0.0, 0.50, "lower", applicable=False),
        _metric("determinism", 1.0 if deterministic else 0.0, 1.00, "higher"),
    ]


def _metric_fraction(metric: MetricResult) -> float:
    """Normalise a metric to 0..1 for weighting."""
    if metric.direction == "higher":
        if metric.target <= 0:
            return 1.0 if metric.value >= metric.target else 0.0
        return min(1.0, metric.value / metric.target)
    if metric.value <= metric.target:
        return 1.0
    if metric.value == 0:
        return 1.0
    return metric.target / metric.value


def aggregate_score(metrics: list[MetricResult]) -> float:
    """Weighted 0-100 score over applicable weighted metrics only."""
    earned = 0.0
    total = 0.0
    for metric in metrics:
        if not metric.applicable:
            continue
        weight = _METRIC_WEIGHTS.get(metric.name)
        if weight is None:
            continue
        total += weight
        earned += weight * _metric_fraction(metric)
    return round(100.0 * earned / total, 2) if total else 0.0


__all__ = [
    "aggregate_score",
    "check_constraints",
    "is_deterministic",
    "measure_latency_ms",
    "needs_reorder",
    "optimal_quantity",
    "score",
    "simulate",
]
