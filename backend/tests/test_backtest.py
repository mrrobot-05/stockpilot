"""Tests for the real-data forecast backtest (``evals.backtest``)."""

from datetime import date, timedelta

import pytest

from evals import backtest
from evals.backtest import (
    DISCARD_END,
    DISCARD_START,
    HOLDOUT_DAYS,
    HOLDOUT_END,
    HOLDOUT_START,
    TRAIN_DAYS,
    TRAIN_END,
    TRAIN_START,
    CrostonSBA,
    DemandMatrix,
    MovingAverage,
    SeasonalExponential,
    SeasonalNaive,
    ZeroForecaster,
    demand_matrix,
    run_backtest,
    split_demand,
    wape,
)
from evals.realdata import DailyDemandRecord

ALL_FACTORIES = [
    ZeroForecaster,
    SeasonalNaive,
    MovingAverage,
    SeasonalExponential,
    CrostonSBA,
]

FULL_DATES = [
    TRAIN_START + timedelta(days=offset)
    for offset in range((DISCARD_END - TRAIN_START).days + 1)
]


def _synthetic_matrix(skus: int = 3) -> DemandMatrix:
    series = {}
    for index in range(skus):
        series[f"SKU{index}"] = [
            (day * (index + 3) + index) % 13 if (day + index) % 3 else 0
            for day in range(len(FULL_DATES))
        ]
    return DemandMatrix(dates=list(FULL_DATES), skus=sorted(series), series=series)


# --- WAPE ------------------------------------------------------------------


def test_wape_matches_hand_computation() -> None:
    # |10-8| + |0-2| + |5-5| = 4 over 15 actual units.
    assert wape([10, 0, 5], [8, 2, 5]) == pytest.approx(4 / 15)
    assert wape([10, 0, 5], [8, 2, 5]) == 4 / 15


def test_wape_is_one_for_zero_predictions_on_nonzero_actuals() -> None:
    assert wape([3, 0, 4], ZeroForecaster().predict(3)) == 1.0


def test_wape_is_undefined_for_all_zero_actuals() -> None:
    assert wape([0, 0, 0], [1, 2, 3]) is None


def test_wape_rejects_length_mismatch() -> None:
    with pytest.raises(ValueError):
        wape([1, 2], [1])


# --- SeasonalNaive ---------------------------------------------------------


def test_seasonal_naive_repeats_a_perfect_weekly_cycle() -> None:
    cycle = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0]
    model = SeasonalNaive(period=7)
    model.fit(cycle * 4)
    forecast = model.predict(14)
    expected = cycle * 2
    assert forecast == expected
    assert wape(expected, forecast) == 0.0


def test_seasonal_naive_short_history_does_not_raise() -> None:
    model = SeasonalNaive(period=7)
    model.fit([2.0, 4.0])
    assert len(model.predict(5)) == 5


# --- CrostonSBA ------------------------------------------------------------


def test_croston_sba_all_zero_series_predicts_zero() -> None:
    model = CrostonSBA()
    model.fit([0, 0, 0, 0])
    assert model.predict(5) == [0.0] * 5


def test_croston_sba_intermittent_series_is_non_negative() -> None:
    model = CrostonSBA()
    model.fit([0, 0, 5, 0, 0, 0, 3, 0, 0, 2])
    forecast = model.predict(4)
    assert len(forecast) == 4
    assert all(value >= 0 for value in forecast)


# --- SeasonalExponential ---------------------------------------------------


def test_seasonal_exponential_handles_missing_weekday_history() -> None:
    model = SeasonalExponential(period=7, alpha=0.3)
    model.fit([3.0, 1.0, 2.0])  # fewer than 7 days: four weekdays have no history
    forecast = model.predict(7)
    assert len(forecast) == 7
    assert all(value >= 0 for value in forecast)


# --- Matrix and split ------------------------------------------------------


def test_demand_matrix_zero_fills_and_aligns() -> None:
    records = [
        DailyDemandRecord(day=date(2020, 1, 1), stock_code="A", units=2),
        DailyDemandRecord(day=date(2020, 1, 3), stock_code="A", units=5),
        DailyDemandRecord(day=date(2020, 1, 2), stock_code="B", units=7),
    ]
    matrix = demand_matrix(records)
    assert matrix.dates == [date(2020, 1, 1), date(2020, 1, 2), date(2020, 1, 3)]
    assert matrix.skus == ["A", "B"]
    assert matrix.series["A"] == [2, 0, 5]
    assert matrix.series["B"] == [0, 7, 0]


def test_split_boundaries_and_day_counts() -> None:
    split = split_demand(_synthetic_matrix())

    assert len(split.train.dates) == TRAIN_DAYS == 365
    assert len(split.holdout.dates) == HOLDOUT_DAYS == 365
    assert len(split.discarded.dates) == 9
    assert split.train.dates[0] == TRAIN_START
    assert split.train.dates[-1] == TRAIN_END
    assert split.holdout.dates[0] == HOLDOUT_START
    assert split.holdout.dates[-1] == HOLDOUT_END
    assert split.discarded.dates[0] == DISCARD_START
    assert split.discarded.dates[-1] == DISCARD_END

    # No overlap, no gap, and the three slices cover every day exactly once.
    assert split.train.dates[-1] + timedelta(days=1) == split.holdout.dates[0]
    assert split.holdout.dates[-1] + timedelta(days=1) == split.discarded.dates[0]
    combined = split.train.dates + split.holdout.dates + split.discarded.dates
    assert combined == FULL_DATES
    assert len(set(combined)) == len(combined) == 739
    for earlier, later in zip(combined, combined[1:], strict=False):
        assert (later - earlier).days == 1

    # Values line up with the original contiguous series.
    assert split.train.series["SKU0"][0] == _synthetic_matrix().series["SKU0"][0]
    assert split.holdout.series["SKU0"][0] == _synthetic_matrix().series["SKU0"][365]
    assert split.discarded.series["SKU0"][0] == _synthetic_matrix().series["SKU0"][730]


# --- Leakage guard ---------------------------------------------------------


def test_selection_only_receives_training_length() -> None:
    train_by_sku = {
        "SKU0": [float((day * 2) % 9) for day in range(TRAIN_DAYS)],
        "SKU1": [float((day * 5 + 1) % 11) for day in range(TRAIN_DAYS)],
    }
    calls: list[tuple[int, int, int]] = []

    def spy(length: int, folds: int, horizon: int) -> list[backtest.Fold]:
        calls.append((length, folds, horizon))
        return backtest.rolling_origin_splits(length, folds, horizon)

    selection = backtest.select_forecaster(
        train_by_sku,
        {"SeasonalNaive": SeasonalNaive, "MovingAverage": MovingAverage},
        splitter=spy,
    )

    # The splitter is only ever asked to split the training window.
    assert calls == [(TRAIN_DAYS, backtest.CV_FOLDS, backtest.CV_HORIZON)]
    assert all(fold.eval_end <= TRAIN_DAYS for fold in selection.folds)
    assert all(fold.train_end <= TRAIN_DAYS for fold in selection.folds)


def test_folds_are_expanding_and_ordered() -> None:
    folds = backtest.rolling_origin_splits(TRAIN_DAYS, folds=4, horizon=28)
    assert len(folds) == 4
    assert [fold.train_end for fold in folds] == sorted(fold.train_end for fold in folds)
    assert folds[-1].eval_end == TRAIN_DAYS
    for earlier, later in zip(folds, folds[1:], strict=False):
        assert earlier.eval_end == later.eval_start
        assert later.train_end > earlier.train_end


# --- Prediction contract ---------------------------------------------------


@pytest.mark.parametrize("factory", ALL_FACTORIES)
@pytest.mark.parametrize("horizon", [0, 1, 7, 28, 365])
def test_prediction_length_and_sign(factory: type, horizon: int) -> None:
    model = factory()
    model.fit([0.0, 3.0, 0.0, 1.0, 4.0, 0.0, 2.0, 5.0])
    forecast = model.predict(horizon)
    assert len(forecast) == horizon
    assert all(value >= 0 for value in forecast)


# --- Determinism -----------------------------------------------------------


def test_two_full_runs_are_identical() -> None:
    matrix = _synthetic_matrix()
    first = run_backtest(matrix)
    second = run_backtest(matrix)
    assert first == second
