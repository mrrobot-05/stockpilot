"""Tests for the decision-loss backtest (``evals.decision``)."""

import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest

from evals import backtest, decision
from evals.backtest import (
    DEFAULT_FACTORIES,
    DISCARD_END,
    TRAIN_DAYS,
    TRAIN_START,
    DemandMatrix,
    MovingAverage,
    SeasonalExponential,
    SeasonalNaive,
    ZeroForecaster,
    demand_matrix,
    split_demand,
)
from evals.decision import (
    LEAD_TIME_CHOICES,
    opening_stock,
    simulate_policy,
    supplier_terms,
)
from evals.types import SupplierTerms

BACKEND = Path(__file__).resolve().parents[1]


def _synthetic_split(skus: int = 3):
    dates = [
        TRAIN_START + timedelta(days=offset)
        for offset in range((DISCARD_END - TRAIN_START).days + 1)
    ]
    series = {
        f"SKU{index}": [
            (day * (index + 3) + index) % 13 if (day + index) % 3 else 0
            for day in range(len(dates))
        ]
        for index in range(skus)
    }
    matrix = DemandMatrix(dates=dates, skus=sorted(series), series=series)
    return matrix, split_demand(matrix)


def _terms(matrix: DemandMatrix, lead_time_days: int = 7) -> dict[str, SupplierTerms]:
    return {
        sku: SupplierTerms(lead_time_days=lead_time_days, moq=1, pack_size=1)
        for sku in matrix.skus
    }


# --- Hand-computed simulation ----------------------------------------------


def test_hand_computed_fourteen_day_simulation() -> None:
    # lead 2 + review 7 + safety 0 = 9-day cover; 2 units of flat demand a day.
    terms = SupplierTerms(lead_time_days=2, moq=1, pack_size=1)
    result = simulate_policy(
        [2] * 14, [2.0] * 14, terms, opening_stock=10, safety_days=0
    )

    # day 0: projected 9 * 2 = 18, position 10, order 8, arrives day 2.
    # day 7: projected only 7 remaining days * 2 = 14, position 4, order 10, arrives day 9.
    assert [(o.review_day, o.quantity, o.arrival_day) for o in result.orders] == [
        (0, 8, 2),
        (7, 10, 9),
    ]
    assert result.orders_placed == 2
    assert result.units_ordered == 18
    assert result.stockout_days == 0
    assert result.units_short == 0
    assert list(result.on_hand_path) == [8, 6, 12, 10, 8, 6, 4, 2, 0, 8, 6, 4, 2, 0]
    assert result.holding_unit_days == 76
    assert result.avg_on_hand == pytest.approx(76 / 14)
    assert result.min_on_hand == 0


def test_orders_never_arrive_before_the_lead_time() -> None:
    terms = SupplierTerms(lead_time_days=5, moq=1, pack_size=1)
    result = simulate_policy([3] * 30, [3.0] * 30, terms, opening_stock=0)
    assert result.orders
    for order in result.orders:
        assert order.arrival_day - order.review_day == terms.lead_time_days
        assert order.arrival_day >= terms.lead_time_days


def test_stock_never_goes_negative_and_shortfall_is_counted() -> None:
    # No forecast at all, so nothing is ordered and demand eats the shelf.
    terms = SupplierTerms(lead_time_days=7, moq=1, pack_size=1)
    actual = [5] * 10
    result = simulate_policy(actual, [0.0] * 10, terms, opening_stock=8)

    assert result.min_on_hand == 0
    assert all(on_hand >= 0 for on_hand in result.on_hand_path)
    # 8 units can be served in total, 50 - 8 = 42 are short.
    assert result.units_short == 42
    assert result.stockout_days == 9  # day 0 serves 5, day 1 serves 3 of 5, then 8 dry days
    assert result.orders_placed == 0


# --- MOQ and pack rounding --------------------------------------------------


def test_pack_rounding_rounds_up() -> None:
    terms = SupplierTerms(lead_time_days=1, moq=5, pack_size=4)
    result = simulate_policy([0] * 14, [0.5] * 14, terms, opening_stock=0)
    # projected = 14 * 0.5 = 7 -> max(7, 5) = 7 -> next multiple of 4 = 8.
    assert result.orders[0].quantity == 8


def test_moq_is_a_floor() -> None:
    terms = SupplierTerms(lead_time_days=1, moq=10, pack_size=1)
    result = simulate_policy([0] * 14, [0.1] * 14, terms, opening_stock=0)
    # projected = 1.4 -> ceil 2, but the MOQ is 10.
    assert result.orders[0].quantity == 10


def test_moq_that_is_not_a_pack_multiple_still_rounds_up() -> None:
    terms = SupplierTerms(lead_time_days=1, moq=5, pack_size=4)
    result = simulate_policy([0] * 14, [0.2] * 14, terms, opening_stock=0)
    # projected = 2.8 -> ceil 3 -> MOQ 5 -> next multiple of 4 = 8.
    assert result.orders[0].quantity == 8


# --- Real corpus -----------------------------------------------------------


@pytest.fixture(scope="module")
def real_data():
    matrix = demand_matrix()
    split = split_demand(matrix)
    report = decision.evaluate_decision_loss(matrix, split)
    return matrix, split, report


def test_zero_forecaster_is_catastrophic_on_stockouts(real_data) -> None:
    _, _, report = real_data
    zero = report.results["ZeroForecaster"]
    seasonal = report.results["SeasonalExponential"]
    assert zero.total_stockout_days > seasonal.total_stockout_days
    # "Near-continuous": with no orders the shelf empties after the opening
    # stock and almost every selling day is short. Require most of the year.
    skus = 150
    assert zero.total_stockout_days / skus > 180
    assert zero.total_cost > seasonal.total_cost


def test_opening_stock_is_identical_across_forecasters(real_data) -> None:
    matrix, split, _ = real_data
    sku = matrix.skus[0]
    train = [float(value) for value in split.train.series[sku]]
    actual = split.holdout.series[sku]
    horizon = len(split.holdout.dates)
    opening = opening_stock(train)
    for factory in DEFAULT_FACTORIES.values():
        model = factory()
        model.fit(train)
        result = simulate_policy(actual, model.predict(horizon), supplier_terms(sku), opening)
        assert result.opening_stock == opening


def test_cost_identity_holds(real_data) -> None:
    _, _, report = real_data
    result = report.results["MovingAverage"]
    assert result.total_cost == pytest.approx(
        result.total_stockout_days * decision.STOCKOUT_PENALTY
        + result.total_holding_unit_days * decision.HOLDING_COST,
        rel=1e-9,
    )


def test_decision_loss_is_deterministic() -> None:
    matrix = demand_matrix()
    split = split_demand(matrix)
    first = decision.evaluate_decision_loss(matrix, split)
    second = decision.evaluate_decision_loss(matrix, split)
    assert first == second


# --- Supplier terms --------------------------------------------------------


def test_supplier_terms_are_stable_literals() -> None:
    assert supplier_terms("16014") == SupplierTerms(lead_time_days=14, moq=1, pack_size=1)
    assert supplier_terms("16161P") == SupplierTerms(lead_time_days=21, moq=1, pack_size=1)
    assert supplier_terms("16156S") == SupplierTerms(lead_time_days=30, moq=1, pack_size=1)


def test_supplier_terms_do_not_depend_on_python_hash_seed() -> None:
    # Python's hash() is salted per process; a SHA-256 hash is not. Two fresh
    # interpreters with different PYTHONHASHSEED values must agree.
    script = "from evals.decision import supplier_terms; print(supplier_terms('16014').lead_time_days)"
    outputs = set()
    for seed in ("1", "2"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        outputs.add(
            subprocess.check_output(
                [sys.executable, "-c", script], cwd=BACKEND, env=env, text=True
            ).strip()
        )
    assert outputs == {"14"}


def test_supplier_terms_cover_every_documented_lead_time(real_data) -> None:
    matrix, _, _ = real_data
    seen = {supplier_terms(sku).lead_time_days for sku in matrix.skus}
    assert seen == set(LEAD_TIME_CHOICES)


def test_supplier_terms_respect_moq_and_pack_overrides() -> None:
    terms = supplier_terms("16014", moq=6, pack_size=8)
    assert terms.moq == 6
    assert terms.pack_size == 8
    assert terms.lead_time_days == 14


def test_zero_forecaster_orders_nothing() -> None:
    result = simulate_policy([1] * 20, ZeroForecaster().predict(20), SupplierTerms(7, 1, 1), 5)
    assert result.orders_placed == 0
    assert result.units_short > 0


def test_seasonal_exponential_is_not_zero() -> None:
    model = SeasonalExponential()
    model.fit([1.0] * 28)
    assert any(value > 0 for value in model.predict(14))


# --- Cost-based selection --------------------------------------------------


def test_cost_selection_only_receives_training_length() -> None:
    matrix, split = _synthetic_split()
    calls: list[tuple[int, int, int]] = []

    def spy(length: int, folds: int, horizon: int) -> list[backtest.Fold]:
        calls.append((length, folds, horizon))
        return backtest.rolling_origin_splits(length, folds, horizon)

    selection = decision.select_by_cost(
        matrix,
        split,
        _terms(matrix),
        {"SeasonalNaive": SeasonalNaive, "MovingAverage": MovingAverage},
        splitter=spy,
    )

    # The splitter is only ever asked to split the training window.
    assert calls == [(TRAIN_DAYS, backtest.CV_FOLDS, backtest.CV_HORIZON)]
    assert all(fold.eval_end <= TRAIN_DAYS for fold in selection.folds)
    assert all(fold.train_end <= TRAIN_DAYS for fold in selection.folds)


def test_cost_selection_picks_the_obviously_best_forecaster() -> None:
    # A level shift near the end of training: SeasonalNaive repeats the last
    # week and adapts at once, while MovingAverage's 56-day window lags.
    dates = [
        TRAIN_START + timedelta(days=offset)
        for offset in range((DISCARD_END - TRAIN_START).days + 1)
    ]
    values = [10] * 280 + [50] * (len(dates) - 280)
    matrix = DemandMatrix(dates=dates, skus=["SHIFT"], series={"SHIFT": values})
    split = split_demand(matrix)

    selection = decision.select_by_cost(
        matrix,
        split,
        _terms(matrix),
        {
            "SeasonalNaive": SeasonalNaive,
            "MovingAverage": MovingAverage,
            "ZeroForecaster": ZeroForecaster,
        },
    )
    assert selection.best == "SeasonalNaive"


# --- Sensitivity sweep -----------------------------------------------------


def test_sweep_respects_the_documented_grid_size() -> None:
    assert len(decision.SCENARIO_GRID) == 36 == 4 * 3 * 3
    assert {row[0] for row in decision.SCENARIO_GRID} == {7, 14, 21, 30}
    assert {row[1] for row in decision.SCENARIO_GRID} == {50.0, 100.0, 200.0}
    assert {row[2] for row in decision.SCENARIO_GRID} == {3, 7, 14}

    matrix, split = _synthetic_split(skus=2)
    report = decision.run_sensitivity_sweep(matrix, split)
    assert len(report.scenarios) == 36
    assert report.summary.scenarios == 36
    assert report.summary.skus == 2


@pytest.fixture(scope="module")
def real_sweep(real_data):
    matrix, split, _ = real_data
    return decision.run_sensitivity_sweep(matrix, split)


def test_sweep_summary_invariants(real_sweep) -> None:
    summary = real_sweep.summary
    assert summary.scenarios == 36
    assert summary.best_real_beats_seasonal_naive == summary.scenarios
    assert summary.moving_average_wins + summary.croston_sba_wins == summary.scenarios
    assert summary.improvement_min == pytest.approx(8.5, abs=0.1)
    assert summary.improvement_median == pytest.approx(13.9, abs=0.1)
    assert summary.improvement_max == pytest.approx(18.4, abs=0.1)
    assert summary.moving_average_wins == 29
    assert summary.croston_sba_wins == 7


@pytest.mark.parametrize("missing", ["SeasonalNaive", "ZeroForecaster"])
def test_sweep_names_a_missing_factory(missing) -> None:
    matrix, split = _synthetic_split(skus=2)
    factories = {
        name: factory
        for name, factory in DEFAULT_FACTORIES.items()
        if name != missing
    }
    with pytest.raises(ValueError, match=missing):
        decision.run_sensitivity_sweep(matrix, split, factories=factories)


def test_sweep_is_deterministic_across_two_runs() -> None:
    matrix, split = _synthetic_split()
    first = decision.run_sensitivity_sweep(matrix, split)
    second = decision.run_sensitivity_sweep(matrix, split)
    assert first == second


def test_switching_lead_time_changes_simulated_cost() -> None:
    actual = [3] * 60
    forecast = [3.0] * 60
    short = simulate_policy(actual, forecast, SupplierTerms(7, 1, 1), opening_stock=10)
    long = simulate_policy(actual, forecast, SupplierTerms(30, 1, 1), opening_stock=10)
    assert short.cost != long.cost
