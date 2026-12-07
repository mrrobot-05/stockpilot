"""Decision-loss evaluation for the reorder forecast.

WAPE answers "how close is the number?"; a reorder policy answers "do we run
out?". This module replays the 365-day holdout through a periodic-review,
order-up-to policy driven by each forecaster's predictions, so the forecasters
are compared by the cost of the decisions they imply rather than by point
accuracy.

Stdlib only, deterministic, no network. Demand is the real committed corpus;
the supplier terms are **simulated** (see :func:`supplier_terms`).
"""

from __future__ import annotations

import hashlib
import math
import statistics
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass

from evals.backtest import (
    CV_FOLDS,
    CV_HORIZON,
    DEFAULT_FACTORIES,
    DemandMatrix,
    Fold,
    ForecasterFactory,
    Split,
    rolling_origin_splits,
    wape,
)
from evals.types import SupplierTerms

# --- Policy constants ------------------------------------------------------

REVIEW_PERIOD = 7
"""Days between reviews: orders can only be placed on day 0, 7, 14, ..."""

SAFETY_DAYS = 7
"""Extra cover on top of lead time and the review period."""

LEAD_TIME_CHOICES = (7, 14, 21, 30)
"""The simulated supplier lead times, one per SKU, chosen by a stable hash."""

PRIMARY_MOQ = 1
PRIMARY_PACK_SIZE = 1
"""The primary run isolates the forecast: no MOQ or pack rounding."""

OPENING_COVER_DAYS = 14
"""Opening stock is this many days of the SKU's *training* mean demand."""

# The economics have a different scale from evals.scoring: there a stockout is
# counted over a short scenario and holding is leftover *units*, here holding is
# accumulated unit-days over a year, which is thousands of times larger. A flat
# 10/1 would make "order nothing" the cheapest policy, so the ratio is set
# explicitly: a stockout day is rare and expensive, a held unit-day is common
# and cheap. At 100 / 0.01 one stockout day is worth 10_000 unit-days. Only the
# ratio drives the ranking; the table prints the raw components so the reader
# can re-price without re-running.
STOCKOUT_PENALTY = 100.0
HOLDING_COST = 0.01


# --- Supplier terms --------------------------------------------------------


def supplier_terms(
    stock_code: str,
    *,
    moq: int = PRIMARY_MOQ,
    pack_size: int = PRIMARY_PACK_SIZE,
) -> SupplierTerms:
    """Simulated terms for one SKU, stable across runs and processes.

    The lead time is drawn from :data:`LEAD_TIME_CHOICES` with a SHA-256 hash of
    the stock code. Python's built-in ``hash()`` is deliberately not used: it is
    salted per process and would give different terms on every run.
    """
    if moq < 1 or pack_size < 1:
        raise ValueError("moq and pack_size must be at least 1")
    digest = hashlib.sha256(stock_code.encode("utf-8")).digest()
    lead_time = LEAD_TIME_CHOICES[int.from_bytes(digest[:4], "big") % len(LEAD_TIME_CHOICES)]
    return SupplierTerms(lead_time_days=lead_time, moq=moq, pack_size=pack_size)


def opening_stock(train_daily: list[float]) -> int:
    """14 days of the training mean, rounded up, at least 1.

    Every forecaster starts a SKU from this same number, so a difference in the
    results can only come from the forecast, never from the starting shelf.
    """
    if not train_daily:
        return 1
    mean = sum(float(value) for value in train_daily) / len(train_daily)
    return max(1, math.ceil(mean * OPENING_COVER_DAYS))


# --- Simulation ------------------------------------------------------------


@dataclass(frozen=True)
class Order:
    """One placed purchase order."""

    review_day: int
    quantity: int
    arrival_day: int


@dataclass(frozen=True)
class PolicyResult:
    """Outcome of one policy run over one SKU."""

    days: int
    opening_stock: int
    stockout_days: int
    units_short: int
    orders_placed: int
    units_ordered: int
    avg_on_hand: float
    holding_unit_days: int
    cost: float
    min_on_hand: int
    orders: tuple[Order, ...]
    on_hand_path: tuple[int, ...]


def _order_quantity(shortfall: float, terms: SupplierTerms) -> int:
    """Round a shortfall up to a pack multiple and at least the MOQ."""
    if shortfall <= 0:
        return 0
    pack = max(terms.pack_size, 1)
    quantity = max(math.ceil(shortfall), terms.moq)
    remainder = quantity % pack
    if remainder:
        quantity += pack - remainder
    return quantity


def simulate_policy(
    actual_daily: list[int] | list[float],
    forecast_daily: list[float],
    terms: SupplierTerms,
    opening_stock: int,
    *,
    review_period: int = REVIEW_PERIOD,
    safety_days: int = SAFETY_DAYS,
    stockout_penalty: float = STOCKOUT_PENALTY,
    holding_cost: float = HOLDING_COST,
) -> PolicyResult:
    """Run an order-up-to policy over ``actual_daily`` and score it.

    Each review day (``day % REVIEW_PERIOD == 0``) the policy projects demand
    over ``lead_time + REVIEW_PERIOD + SAFETY_DAYS`` days by summing the
    forecaster's predictions for that window (clamped to the horizon), compares
    it with stock on hand plus stock already on order, and orders the shortfall
    rounded up to a pack multiple and to at least the MOQ. Orders arrive at the
    start of ``review_day + lead_time_days``.

    Demand is served after the review. A day with unmet demand counts once as a
    stockout day and its unmet units are added to ``units_short``; stock is
    floored at zero, never negative. Holding unit-days are the end-of-day stock
    summed over the horizon.
    """
    if len(actual_daily) != len(forecast_daily):
        raise ValueError(
            f"length mismatch: {len(actual_daily)} != {len(forecast_daily)}"
        )
    if opening_stock < 0:
        raise ValueError("opening_stock must be non-negative")
    if terms.lead_time_days < 1:
        raise ValueError("lead_time_days must be at least 1")
    if review_period < 1 or safety_days < 0:
        raise ValueError("review_period must be positive and safety_days non-negative")
    if stockout_penalty < 0 or holding_cost < 0:
        raise ValueError("cost weights must be non-negative")

    horizon = len(actual_daily)
    cover = terms.lead_time_days + review_period + safety_days

    stock = int(opening_stock)
    arrivals: dict[int, int] = {}
    on_order = 0
    orders: list[Order] = []

    stockout_days = 0
    units_short = 0
    holding_unit_days = 0
    min_on_hand = stock
    path: list[int] = []

    for day in range(horizon):
        arriving = arrivals.pop(day, 0)
        stock += arriving
        on_order -= arriving

        if day % review_period == 0:
            window = forecast_daily[day : day + cover]
            projected = sum(max(0.0, float(value)) for value in window)
            position = stock + on_order
            if position < projected:
                quantity = _order_quantity(projected - position, terms)
                if quantity > 0:
                    arrival_day = day + terms.lead_time_days
                    arrivals[arrival_day] = arrivals.get(arrival_day, 0) + quantity
                    on_order += quantity
                    orders.append(
                        Order(
                            review_day=day,
                            quantity=quantity,
                            arrival_day=arrival_day,
                        )
                    )

        demand = max(0, int(actual_daily[day]))
        served = min(stock, demand)
        stock -= served
        unmet = demand - served
        if unmet > 0:
            stockout_days += 1
            units_short += unmet

        holding_unit_days += stock
        min_on_hand = min(min_on_hand, stock)
        path.append(stock)

    avg_on_hand = holding_unit_days / horizon if horizon else 0.0
    cost = stockout_days * stockout_penalty + holding_unit_days * holding_cost
    return PolicyResult(
        days=horizon,
        opening_stock=int(opening_stock),
        stockout_days=stockout_days,
        units_short=units_short,
        orders_placed=len(orders),
        units_ordered=sum(order.quantity for order in orders),
        avg_on_hand=avg_on_hand,
        holding_unit_days=holding_unit_days,
        cost=cost,
        min_on_hand=min_on_hand,
        orders=tuple(orders),
        on_hand_path=tuple(path),
    )


# --- Aggregation -----------------------------------------------------------


@dataclass(frozen=True)
class DecisionSummary:
    """Aggregated decision loss for one forecaster over every SKU."""

    name: str
    total_stockout_days: int
    total_units_short: int
    total_holding_unit_days: int
    total_cost: float
    mean_cost: float
    median_cost: float
    wins_vs_seasonal_naive: int
    weekly_aggregate_wape: float | None
    weekly_median_wape: float | None


@dataclass(frozen=True)
class DecisionReport:
    """The whole decision-loss run: one row per forecaster."""

    results: dict[str, DecisionSummary]


def _weekly_blocks(values: list[float], period: int = 7) -> list[float]:
    return [sum(values[start : start + period]) for start in range(0, len(values), period)]


def weekly_wape(
    actual: dict[str, list[float]], predicted: dict[str, list[float]]
) -> tuple[float | None, float | None]:
    """Aggregate and median WAPE after pooling each SKU into 7-day blocks.

    Weekly pooling is a diagnostic: it removes the day-of-week noise that makes
    daily WAPE so harsh, while keeping the sparsity of the underlying series.
    """
    if set(actual) != set(predicted):
        raise ValueError("actual and predicted cover different SKUs")
    block_actual = {sku: _weekly_blocks(actual[sku]) for sku in actual}
    block_pred = {sku: _weekly_blocks(predicted[sku]) for sku in predicted}
    scores = {
        sku: wape(block_actual[sku], block_pred[sku])
        for sku in sorted(block_actual)
        if len(block_actual[sku]) == len(block_pred[sku])
    }
    defined = {sku: value for sku, value in scores.items() if value is not None}
    total_actual = sum(sum(block_actual[sku]) for sku in defined)
    total_error = sum(
        abs(a - p)
        for sku in defined
        for a, p in zip(block_actual[sku], block_pred[sku], strict=True)
    )
    aggregate = total_error / total_actual if total_actual > 0 else None
    median = statistics.median(defined.values()) if defined else None
    return aggregate, median


def _predictions(
    factories: dict[str, ForecasterFactory],
    train_by_sku: dict[str, list[float]],
    horizon: int,
) -> dict[str, dict[str, list[float]]]:
    predictions: dict[str, dict[str, list[float]]] = {}
    for name in sorted(factories):
        per_sku: dict[str, list[float]] = {}
        for sku in sorted(train_by_sku):
            model = factories[name]()
            model.fit(train_by_sku[sku])
            forecast = model.predict(horizon)
            if len(forecast) != horizon:
                raise AssertionError(f"{name} returned {len(forecast)} for horizon {horizon}")
            per_sku[sku] = forecast
        predictions[name] = per_sku
    return predictions


def evaluate_decision_loss(
    matrix: DemandMatrix,
    split: Split,
    factories: dict[str, ForecasterFactory] | None = None,
) -> DecisionReport:
    """Simulate every forecaster on every SKU and aggregate the decision loss.

    ``matrix`` supplies the SKU order; ``split`` supplies the training series
    (for the opening stock) and the holdout actuals. All forecasters see the
    same supplier terms and the same opening stock for a SKU.
    """
    candidates = DEFAULT_FACTORIES if factories is None else factories
    skus = list(matrix.skus)
    if sorted(skus) != sorted(split.train.skus):
        raise ValueError("matrix and split cover different SKUs")

    train_by_sku = {
        sku: [float(value) for value in split.train.series[sku]] for sku in skus
    }
    actual_by_sku = {
        sku: [float(value) for value in split.holdout.series[sku]] for sku in skus
    }
    horizon = len(split.holdout.dates)

    terms_by_sku = {sku: supplier_terms(sku) for sku in skus}
    opening_by_sku = {sku: opening_stock(train_by_sku[sku]) for sku in skus}

    predictions = _predictions(candidates, train_by_sku, horizon)

    policy_results: dict[str, dict[str, PolicyResult]] = {}
    for name in sorted(predictions):
        policy_results[name] = {
            sku: simulate_policy(
                actual_by_sku[sku],
                predictions[name][sku],
                terms_by_sku[sku],
                opening_by_sku[sku],
            )
            for sku in skus
        }

    per_sku_cost = {
        name: {sku: result.cost for sku, result in by_sku.items()}
        for name, by_sku in policy_results.items()
    }
    baseline = per_sku_cost.get("SeasonalNaive", {})
    results: dict[str, DecisionSummary] = {}
    for name in sorted(predictions):
        costs = per_sku_cost[name]
        summaries = [policy_results[name][sku] for sku in skus]
        cost_values = list(costs.values())
        wins = sum(
            1
            for sku in skus
            if sku in baseline and costs[sku] < baseline[sku]
        )
        weekly_aggregate, weekly_median = weekly_wape(actual_by_sku, predictions[name])
        results[name] = DecisionSummary(
            name=name,
            total_stockout_days=sum(item.stockout_days for item in summaries),
            total_units_short=sum(item.units_short for item in summaries),
            total_holding_unit_days=sum(item.holding_unit_days for item in summaries),
            total_cost=sum(item.cost for item in summaries),
            mean_cost=statistics.mean(cost_values) if cost_values else 0.0,
            median_cost=statistics.median(cost_values) if cost_values else 0.0,
            wins_vs_seasonal_naive=wins,
            weekly_aggregate_wape=weekly_aggregate,
            weekly_median_wape=weekly_median,
        )
    return DecisionReport(results=results)


# --- Cost-based selection (training window only) ---------------------------


@dataclass(frozen=True)
class CostSelection:
    """Rolling-origin CV scored by simulated decision cost.

    ``scores`` sum each fold's total cost across SKUs; lower is better. The
    holdout fields are filled only after the winner is picked, by one
    simulation of that winner fit on the full training window.
    """

    best: str
    score: float
    scores: dict[str, float]
    fold_totals: dict[str, list[float]]
    folds: tuple[Fold, ...]
    holdout_total_cost: float
    holdout_stockout_days: int
    holdout_holding_unit_days: int


def _terms_for(
    skus: Sequence[str], terms: Mapping[str, SupplierTerms] | None
) -> dict[str, SupplierTerms]:
    if terms is None:
        return {sku: supplier_terms(sku) for sku in skus}
    missing = [sku for sku in skus if sku not in terms]
    if missing:
        raise ValueError(f"missing supplier terms for {missing[:3]}")
    return {sku: terms[sku] for sku in skus}


def select_by_cost(
    matrix: DemandMatrix,
    split: Split,
    terms: Mapping[str, SupplierTerms] | None = None,
    factories: dict[str, ForecasterFactory] | None = None,
    *,
    folds: int = CV_FOLDS,
    horizon: int = CV_HORIZON,
    splitter: Callable[[int, int, int], list[Fold]] = rolling_origin_splits,
    safety_days: int = SAFETY_DAYS,
    stockout_penalty: float = STOCKOUT_PENALTY,
    holding_cost: float = HOLDING_COST,
) -> CostSelection:
    """Pick a forecaster by rolling-origin CV on decision cost, not WAPE.

    The folds are exactly the ones the WAPE selection uses
    (:func:`evals.backtest.rolling_origin_splits` over the training length) and
    the CV sees training series only: ``split.train``. ``split.holdout`` is used
    once, after the winner is chosen, to report its out-of-sample cost.
    """
    candidates = DEFAULT_FACTORIES if factories is None else factories
    skus = list(matrix.skus)
    if sorted(skus) != sorted(split.train.skus):
        raise ValueError("matrix and split cover different SKUs")
    if not candidates:
        raise ValueError("no candidate forecasters")

    train_by_sku = {
        sku: [float(value) for value in split.train.series[sku]] for sku in skus
    }
    lengths = {len(series) for series in train_by_sku.values()}
    if len(lengths) != 1:
        raise ValueError(f"SKUs have differing lengths: {sorted(lengths)}")
    length = lengths.pop()
    terms_by_sku = _terms_for(skus, terms)
    fold_list = splitter(length, folds, horizon)
    if any(fold.eval_end > length for fold in fold_list):
        raise AssertionError("a CV fold reaches beyond the training window")

    fold_totals: dict[str, list[float]] = {}
    scores: dict[str, float] = {}
    for name in sorted(candidates):
        totals: list[float] = []
        for fold in fold_list:
            span = fold.eval_end - fold.eval_start
            total = 0.0
            for sku in skus:
                series = train_by_sku[sku]
                model = candidates[name]()
                model.fit(series[: fold.train_end])
                predicted = model.predict(span)
                result = simulate_policy(
                    series[fold.eval_start : fold.eval_end],
                    predicted,
                    terms_by_sku[sku],
                    opening_stock(series[: fold.train_end]),
                    safety_days=safety_days,
                    stockout_penalty=stockout_penalty,
                    holding_cost=holding_cost,
                )
                total += result.cost
            totals.append(total)
        fold_totals[name] = totals
        scores[name] = sum(totals)

    best = min(sorted(scores), key=lambda name: (scores[name], name))

    # The holdout is touched exactly once, and only for the winner.
    holdout_horizon = len(split.holdout.dates)
    holdout_cost = 0.0
    holdout_stockout_days = 0
    holdout_holding_unit_days = 0
    for sku in skus:
        series = train_by_sku[sku]
        model = candidates[best]()
        model.fit(series)
        result = simulate_policy(
            [float(value) for value in split.holdout.series[sku]],
            model.predict(holdout_horizon),
            terms_by_sku[sku],
            opening_stock(series),
            safety_days=safety_days,
            stockout_penalty=stockout_penalty,
            holding_cost=holding_cost,
        )
        holdout_cost += result.cost
        holdout_stockout_days += result.stockout_days
        holdout_holding_unit_days += result.holding_unit_days

    return CostSelection(
        best=best,
        score=scores[best],
        scores=scores,
        fold_totals=fold_totals,
        folds=tuple(fold_list),
        holdout_total_cost=holdout_cost,
        holdout_stockout_days=holdout_stockout_days,
        holdout_holding_unit_days=holdout_holding_unit_days,
    )


# --- Sensitivity sweep -----------------------------------------------------

LEAD_TIME_GRID = (7, 14, 21, 30)
"""Uniform lead times for the sweep, replacing the per-SKU hash."""

STOCKOUT_PENALTY_GRID = (50.0, 100.0, 200.0)
"""Stockout-day prices; holding stays at :data:`HOLDING_COST`."""

SAFETY_DAYS_GRID = (3, 7, 14)


def scenario_grid() -> tuple[tuple[int, float, int], ...]:
    """The documented grid as ``(lead_time_days, stockout_penalty, safety_days)``."""
    return tuple(
        (lead, penalty, safety)
        for lead in LEAD_TIME_GRID
        for penalty in STOCKOUT_PENALTY_GRID
        for safety in SAFETY_DAYS_GRID
    )


SCENARIO_GRID = scenario_grid()
"""All 36 scenarios: 4 lead times x 3 penalties x 3 safety levels."""


@dataclass(frozen=True)
class SweepScenario:
    """One point of the sweep and the costs it produced."""

    lead_time_days: int
    stockout_penalty: float
    safety_days: int
    costs: dict[str, float]
    best: str
    best_cost: float
    best_real: str
    best_real_cost: float
    seasonal_naive_cost: float
    improvement_pct: float


@dataclass(frozen=True)
class SweepSummary:
    """The claims the sweep can support, aggregated over its scenarios."""

    scenarios: int
    skus: int
    moving_average_beats_seasonal_naive: int
    best_real_beats_seasonal_naive: int
    moving_average_wins: int
    croston_sba_wins: int
    improvement_min: float
    improvement_median: float
    improvement_max: float
    best_real_vs_zero_median: float
    moving_average_beats_croston: int
    croston_beats_moving_average: int
    moving_average_vs_croston_flips: bool


@dataclass(frozen=True)
class SweepReport:
    """Every scenario plus its summary."""

    scenarios: tuple[SweepScenario, ...]
    summary: SweepSummary


def run_sensitivity_sweep(
    matrix: DemandMatrix,
    split: Split,
    *,
    skus: Sequence[str] | None = None,
    scenarios: Sequence[tuple[int, float, int]] | None = None,
    factories: dict[str, ForecasterFactory] | None = None,
    holding_cost: float = HOLDING_COST,
) -> SweepReport:
    """Re-price the holdout over the documented assumption grid.

    Predictions are fit once per forecaster and SKU; the policy outcome
    ``(stockout_days, holding_unit_days)`` is simulated once per
    ``(lead, safety, forecaster, SKU)`` and then re-priced for each penalty.
    That is exact, not an approximation, because the penalty enters only the
    final cost line.
    """
    candidates = DEFAULT_FACTORIES if factories is None else factories
    required = ("SeasonalNaive", "ZeroForecaster")
    missing = [name for name in required if name not in candidates]
    if missing:
        raise ValueError(f"missing required factory for the sweep: {', '.join(missing)}")
    available = sorted(split.train.skus)
    selected = available if skus is None else sorted(skus)
    if not selected:
        raise ValueError("no SKUs to sweep")
    if not set(selected) <= set(available):
        raise ValueError("sweep SKUs must be training SKUs")
    scenario_list = list(SCENARIO_GRID if scenarios is None else scenarios)
    if not scenario_list:
        raise ValueError("no scenarios to sweep")
    horizon = len(split.holdout.dates)

    train_by_sku = {
        sku: [float(value) for value in split.train.series[sku]] for sku in selected
    }
    actual_by_sku = {
        sku: [float(value) for value in split.holdout.series[sku]] for sku in selected
    }
    opening_by_sku = {sku: opening_stock(train_by_sku[sku]) for sku in selected}

    predictions: dict[str, dict[str, list[float]]] = {}
    for name in sorted(candidates):
        predictions[name] = {}
        for sku in selected:
            model = candidates[name]()
            model.fit(train_by_sku[sku])
            predictions[name][sku] = model.predict(horizon)

    policy_cache: dict[tuple[int, int, str, str], tuple[int, int]] = {}
    for lead in sorted({item[0] for item in scenario_list}):
        for safety in sorted({item[2] for item in scenario_list}):
            for name in sorted(candidates):
                for sku in selected:
                    result = simulate_policy(
                        actual_by_sku[sku],
                        predictions[name][sku],
                        SupplierTerms(
                            lead_time_days=lead,
                            moq=PRIMARY_MOQ,
                            pack_size=PRIMARY_PACK_SIZE,
                        ),
                        opening_by_sku[sku],
                        safety_days=safety,
                    )
                    policy_cache[(lead, safety, name, sku)] = (
                        result.stockout_days,
                        result.holding_unit_days,
                    )

    rows: list[SweepScenario] = []
    for lead, penalty, safety in scenario_list:
        costs: dict[str, float] = {}
        for name in sorted(candidates):
            costs[name] = sum(
                policy_cache[(lead, safety, name, sku)][0] * penalty
                + policy_cache[(lead, safety, name, sku)][1] * holding_cost
                for sku in selected
            )
        best = min(sorted(costs), key=lambda name: (costs[name], name))
        real = [name for name in sorted(costs) if name != "ZeroForecaster"]
        best_real = min(real, key=lambda name: (costs[name], name))
        seasonal_naive = costs["SeasonalNaive"]
        rows.append(
            SweepScenario(
                lead_time_days=lead,
                stockout_penalty=penalty,
                safety_days=safety,
                costs=costs,
                best=best,
                best_cost=costs[best],
                best_real=best_real,
                best_real_cost=costs[best_real],
                seasonal_naive_cost=seasonal_naive,
                improvement_pct=(
                    (seasonal_naive - costs[best_real]) / seasonal_naive * 100.0
                    if seasonal_naive > 0
                    else 0.0
                ),
            )
        )

    improvements = [row.improvement_pct for row in rows]
    vs_zero = [
        (row.costs["ZeroForecaster"] - row.best_real_cost)
        / row.costs["ZeroForecaster"]
        * 100.0
        for row in rows
        if row.costs["ZeroForecaster"] > 0
    ]
    ma_beats_croston = sum(
        1 for row in rows if row.costs["MovingAverage"] < row.costs["CrostonSBA"]
    )
    croston_beats_ma = sum(
        1 for row in rows if row.costs["CrostonSBA"] < row.costs["MovingAverage"]
    )
    summary = SweepSummary(
        scenarios=len(rows),
        skus=len(selected),
        moving_average_beats_seasonal_naive=sum(
            1 for row in rows if row.costs["MovingAverage"] < row.seasonal_naive_cost
        ),
        best_real_beats_seasonal_naive=sum(
            1 for row in rows if row.best_real_cost < row.seasonal_naive_cost
        ),
        moving_average_wins=sum(1 for row in rows if row.best_real == "MovingAverage"),
        croston_sba_wins=sum(1 for row in rows if row.best_real == "CrostonSBA"),
        improvement_min=min(improvements),
        improvement_median=statistics.median(improvements),
        improvement_max=max(improvements),
        best_real_vs_zero_median=statistics.median(vs_zero) if vs_zero else 0.0,
        moving_average_beats_croston=ma_beats_croston,
        croston_beats_moving_average=croston_beats_ma,
        moving_average_vs_croston_flips=ma_beats_croston > 0 and croston_beats_ma > 0,
    )
    return SweepReport(scenarios=tuple(rows), summary=summary)


# --- CLI -------------------------------------------------------------------


def _number(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.2f}"


def format_decision_table(report: DecisionReport) -> list[str]:
    """Render the decision-loss table as fixed-width lines."""
    header = (
        f"{'Model':<22}{'StockDays':>10}{'UnitsShort':>12}{'HoldUnitD':>11}"
        f"{'TotalCost':>12}{'MeanCost':>10}{'MedCost':>10}{'WinsSN':>7}"
        f"{'WkAgg':>8}{'WkMed':>8}"
    )
    lines = [header, "-" * len(header)]
    for name in sorted(report.results):
        row = report.results[name]
        lines.append(
            f"{name:<22}"
            f"{row.total_stockout_days:>10}"
            f"{row.total_units_short:>12}"
            f"{row.total_holding_unit_days:>11}"
            f"{row.total_cost:>12.0f}"
            f"{row.mean_cost:>10.1f}"
            f"{row.median_cost:>10.1f}"
            f"{row.wins_vs_seasonal_naive:>7}"
            f"{_number(row.weekly_aggregate_wape):>8}"
            f"{_number(row.weekly_median_wape):>8}"
        )
    return lines


def print_decision_report(report: DecisionReport) -> None:
    """Print the decision-loss section."""
    print()
    print("Decision loss (periodic review, 7-day review, 7-day safety, order-up-to)")
    print("Supplier terms simulated: lead time from SHA-256(stock_code); MOQ 1, pack 1")
    print(
        f"Cost = stockout_days * {STOCKOUT_PENALTY:g} + "
        f"holding_unit_days * {HOLDING_COST:g}"
    )
    for line in format_decision_table(report):
        print(line)


def decision_report_to_dict(report: DecisionReport) -> dict[str, object]:
    """JSON-ready form of the decision report."""
    return {
        "policy": {
            "review_period": REVIEW_PERIOD,
            "safety_days": SAFETY_DAYS,
            "lead_time_choices": list(LEAD_TIME_CHOICES),
            "primary_moq": PRIMARY_MOQ,
            "primary_pack_size": PRIMARY_PACK_SIZE,
            "opening_cover_days": OPENING_COVER_DAYS,
            "stockout_penalty": STOCKOUT_PENALTY,
            "holding_cost": HOLDING_COST,
        },
        "results": {
            name: {
                "total_stockout_days": row.total_stockout_days,
                "total_units_short": row.total_units_short,
                "total_holding_unit_days": row.total_holding_unit_days,
                "total_cost": row.total_cost,
                "mean_cost": row.mean_cost,
                "median_cost": row.median_cost,
                "wins_vs_seasonal_naive": row.wins_vs_seasonal_naive,
                "weekly_aggregate_wape": row.weekly_aggregate_wape,
                "weekly_median_wape": row.weekly_median_wape,
            }
            for name, row in report.results.items()
        },
    }


def print_cost_selection(selection: CostSelection, wape_best: str) -> None:
    """Print both selections so the WAPE and cost choices stay visible."""
    print()
    print("Cost-based CV selection (same folds as WAPE, scored by decision cost)")
    for name in sorted(selection.scores):
        totals = "  ".join(f"{value:.0f}" for value in selection.fold_totals[name])
        print(f"  {name:<22}{totals}   -> {selection.scores[name]:.0f}")
    print(
        f"Cost-selected model: {selection.best}  "
        f"(holdout cost {selection.holdout_total_cost:.0f})"
    )
    print(f"WAPE-selected model: {wape_best}")
    verdict = "differs" if selection.best != wape_best else "agrees"
    print(f"Cost vs WAPE selection: {verdict}")


def cost_selection_to_dict(selection: CostSelection) -> dict[str, object]:
    """JSON-ready form of the cost selection."""
    return asdict(selection)


def format_sweep_table(report: SweepReport) -> list[str]:
    """Render the per-scenario sweep table as fixed-width lines."""
    header = (
        f"{'Lead':>5}{'Pen':>6}{'Safe':>6}  {'Best':<20}"
        f"{'BestCost':>12}{'SNaive':>12}{'Impr%':>8}"
    )
    lines = [header, "-" * len(header)]
    for row in report.scenarios:
        lines.append(
            f"{row.lead_time_days:>5}{row.stockout_penalty:>6.0f}{row.safety_days:>6}  "
            f"{row.best_real:<20}{row.best_real_cost:>12.0f}"
            f"{row.seasonal_naive_cost:>12.0f}{row.improvement_pct:>8.1f}"
        )
    return lines


def print_sensitivity_sweep(report: SweepReport) -> None:
    """Print the sweep table and the summary it supports."""
    summary = report.summary
    print()
    print(
        f"Sensitivity sweep: {summary.scenarios} scenarios x {summary.skus} SKUs "
        "(uniform lead time, holding 0.01)"
    )
    for line in format_sweep_table(report):
        print(line)
    print()
    print(
        f"MovingAverage beats SeasonalNaive: "
        f"{summary.moving_average_beats_seasonal_naive}/{summary.scenarios}"
    )
    print(
        f"Best real forecaster beats SeasonalNaive: "
        f"{summary.best_real_beats_seasonal_naive}/{summary.scenarios}"
    )
    print(
        f"Winner counts: MovingAverage {summary.moving_average_wins}, "
        f"CrostonSBA {summary.croston_sba_wins}"
    )
    print(
        f"Improvement vs SeasonalNaive: min {summary.improvement_min:.1f}%  "
        f"median {summary.improvement_median:.1f}%  max {summary.improvement_max:.1f}%"
    )
    print(
        f"Median improvement vs ZeroForecaster: "
        f"{summary.best_real_vs_zero_median:.1f}%"
    )
    print(
        f"MovingAverage vs CrostonSBA flips: "
        f"{summary.moving_average_vs_croston_flips} "
        f"(MA {summary.moving_average_beats_croston}, "
        f"Croston {summary.croston_beats_moving_average})"
    )


def sweep_report_to_dict(report: SweepReport) -> dict[str, object]:
    """JSON-ready form of the sweep."""
    return {
        "grid": {
            "lead_time_days": list(LEAD_TIME_GRID),
            "stockout_penalty": list(STOCKOUT_PENALTY_GRID),
            "safety_days": list(SAFETY_DAYS_GRID),
            "scenarios": len(SCENARIO_GRID),
        },
        "summary": asdict(report.summary),
        "scenarios": [asdict(row) for row in report.scenarios],
    }


__all__ = [
    "CostSelection",
    "DecisionReport",
    "DecisionSummary",
    "LEAD_TIME_GRID",
    "Order",
    "PolicyResult",
    "SAFETY_DAYS_GRID",
    "SCENARIO_GRID",
    "STOCKOUT_PENALTY_GRID",
    "SweepReport",
    "SweepScenario",
    "SweepSummary",
    "cost_selection_to_dict",
    "evaluate_decision_loss",
    "format_decision_table",
    "format_sweep_table",
    "opening_stock",
    "print_cost_selection",
    "print_decision_report",
    "print_sensitivity_sweep",
    "run_sensitivity_sweep",
    "scenario_grid",
    "select_by_cost",
    "simulate_policy",
    "supplier_terms",
    "sweep_report_to_dict",
    "weekly_wape",
]
