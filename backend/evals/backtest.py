"""Backtest the reorder forecast on the real daily demand artifact.

Stdlib only, deterministic, no network. The artifact is the committed Online
Retail II daily series (see ``evals/DATA.md``); this module never re-parses it,
it reuses :func:`evals.realdata.load_daily_demand`.

The split is fixed and 12 months / 12 months, with the 9-day tail discarded::

    train    2009-12-01 .. 2010-11-30   365 days
    holdout  2010-12-01 .. 2011-11-30   365 days
    discard  2011-12-01 .. 2011-12-09     9 days

Model selection is a rolling-origin cross-validation *inside the training
window only*. The holdout is predicted once, after a model has been chosen.
"""

from __future__ import annotations

import json
import math
import statistics
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Protocol

from evals.realdata import DailyDemandRecord, load_daily_demand

# --- Fixed split -----------------------------------------------------------

TRAIN_START = date(2009, 12, 1)
TRAIN_END = date(2010, 11, 30)
HOLDOUT_START = date(2010, 12, 1)
HOLDOUT_END = date(2011, 11, 30)
DISCARD_START = date(2011, 12, 1)
DISCARD_END = date(2011, 12, 9)

TRAIN_DAYS = 365
HOLDOUT_DAYS = 365
DISCARD_DAYS = 9

CV_FOLDS = 4
CV_HORIZON = 28

REPORTS_DIR = Path(__file__).resolve().parent / "reports"
REPORT_PATH = REPORTS_DIR / "backtest.json"


# --- Data ------------------------------------------------------------------


@dataclass(frozen=True)
class DemandMatrix:
    """Per-SKU daily units on a contiguous date index, zero-filled."""

    dates: list[date]
    skus: list[str]
    series: dict[str, list[int]]


@dataclass(frozen=True)
class Split:
    """The three contiguous slices of the fixed train / holdout / discard split."""

    train: DemandMatrix
    holdout: DemandMatrix
    discarded: DemandMatrix


def demand_matrix(records: list[DailyDemandRecord] | None = None) -> DemandMatrix:
    """Return the zero-filled per-SKU matrix aligned on every day in range.

    Reuses :func:`evals.realdata.load_daily_demand`; the CSV is never parsed
    here. SKUs are sorted so iteration is deterministic.
    """
    data = load_daily_demand() if records is None else records
    if not data:
        raise ValueError("no demand records")
    day_min = min(record.day for record in data)
    day_max = max(record.day for record in data)
    span = (day_max - day_min).days
    dates = [day_min + timedelta(days=offset) for offset in range(span + 1)]
    position = {day: index for index, day in enumerate(dates)}
    skus = sorted({record.stock_code for record in data})
    series: dict[str, list[int]] = {sku: [0] * len(dates) for sku in skus}
    for record in data:
        series[record.stock_code][position[record.day]] += record.units
    return DemandMatrix(dates=dates, skus=skus, series=series)


def _slice(matrix: DemandMatrix, start: date, end: date) -> DemandMatrix:
    try:
        lo = matrix.dates.index(start)
        hi = matrix.dates.index(end)
    except ValueError as exc:  # pragma: no cover - guarded by split_demand
        raise ValueError(f"{start}..{end} is not inside the matrix") from exc
    if hi < lo:
        raise ValueError(f"reversed slice {start}..{end}")
    dates = matrix.dates[lo : hi + 1]
    series = {sku: values[lo : hi + 1] for sku, values in matrix.series.items()}
    return DemandMatrix(dates=dates, skus=list(matrix.skus), series=series)


def _check_contiguous(dates: list[date]) -> None:
    for earlier, later in zip(dates, dates[1:], strict=False):
        if (later - earlier).days != 1:
            raise AssertionError(f"gap between {earlier} and {later}")


def split_demand(matrix: DemandMatrix) -> Split:
    """Slice the matrix into the fixed split and assert its boundaries.

    Raises ``AssertionError`` when the dates are not the expected ones or a
    slice has the wrong number of days.
    """
    if not matrix.dates:
        raise AssertionError("empty demand matrix")
    if matrix.dates[0] != TRAIN_START or matrix.dates[-1] != DISCARD_END:
        raise AssertionError(
            f"unexpected date range {matrix.dates[0]}..{matrix.dates[-1]}"
        )
    _check_contiguous(matrix.dates)

    train = _slice(matrix, TRAIN_START, TRAIN_END)
    holdout = _slice(matrix, HOLDOUT_START, HOLDOUT_END)
    discarded = _slice(matrix, DISCARD_START, DISCARD_END)

    expected = (
        (train, TRAIN_DAYS),
        (holdout, HOLDOUT_DAYS),
        (discarded, DISCARD_DAYS),
    )
    for part, days in expected:
        if len(part.dates) != days:
            raise AssertionError(f"{part.dates[0]}..{part.dates[-1]} has {len(part.dates)} days")
        _check_contiguous(part.dates)

    if train.dates[-1] + timedelta(days=1) != holdout.dates[0]:
        raise AssertionError("train and holdout overlap or leave a gap")
    if holdout.dates[-1] + timedelta(days=1) != discarded.dates[0]:
        raise AssertionError("holdout and discard overlap or leave a gap")
    if len(train.dates) + len(holdout.dates) + len(discarded.dates) != len(matrix.dates):
        raise AssertionError("split does not cover the matrix exactly once")
    return Split(train=train, holdout=holdout, discarded=discarded)


# --- Forecasters -----------------------------------------------------------


class Forecaster(Protocol):
    """A univariate forecaster: fit one series, then predict a horizon."""

    def fit(self, train: list[float]) -> None:
        """Learn from the training series."""
        ...

    def predict(self, horizon: int) -> list[float]:
        """Return exactly ``horizon`` non-negative predictions."""
        ...


ForecasterFactory = Callable[[], Forecaster]


def _clip(value: float) -> float:
    return max(0.0, float(value))


class ZeroForecaster:
    """Predict zero everywhere: the WAPE = 1.0 anchor on non-zero actuals."""

    def fit(self, train: list[float]) -> None:
        """Nothing to learn."""

    def predict(self, horizon: int) -> list[float]:
        """Return ``horizon`` zeros."""
        return [0.0] * horizon


class SeasonalNaive:
    """Repeat the same weekday from the last week, iterating its own output."""

    def __init__(self, period: int = 7) -> None:
        self.period = period
        self._history: list[float] = []

    def fit(self, train: list[float]) -> None:
        """Store the training history."""
        self._history = [float(value) for value in train]

    def predict(self, horizon: int) -> list[float]:
        """Forecast one step at a time, appending each prediction to history."""
        history = list(self._history)
        output: list[float] = []
        for _ in range(horizon):
            if len(history) >= self.period:
                value = history[-self.period]
            elif history:
                value = sum(history) / len(history)
            else:
                value = 0.0
            value = _clip(value)
            output.append(value)
            history.append(value)
        return output


class MovingAverage:
    """Flat forecast: the mean of the last ``window`` training values."""

    def __init__(self, window: int = 56) -> None:
        self.window = window
        self._history: list[float] = []

    def fit(self, train: list[float]) -> None:
        """Store the training history."""
        self._history = [float(value) for value in train]

    def predict(self, horizon: int) -> list[float]:
        """Return the trailing mean, repeated."""
        tail = self._history[-self.window :] if self.window > 0 else self._history
        level = sum(tail) / len(tail) if tail else 0.0
        return [_clip(level)] * horizon


class SeasonalExponential:
    """Weekday factors times a level smoothed on the deseasonalised series."""

    def __init__(self, period: int = 7, alpha: float = 0.3) -> None:
        self.period = period
        self.alpha = alpha
        self._factors: list[float] = [1.0] * period
        self._level = 0.0
        self._length = 0

    def fit(self, train: list[float]) -> None:
        """Compute weekday factors, deseasonalise, then simple exponential smoothing."""
        values = [float(value) for value in train]
        self._length = len(values)
        sums = [0.0] * self.period
        counts = [0] * self.period
        for index, value in enumerate(values):
            slot = index % self.period
            sums[slot] += value
            counts[slot] += 1
        overall = sum(values) / len(values) if values else 0.0
        factors: list[float] = []
        for slot in range(self.period):
            if counts[slot] == 0 or overall <= 0:
                # No history for this weekday (or an all-zero series): neutral.
                factors.append(1.0)
            else:
                factors.append((sums[slot] / counts[slot]) / overall)
        self._factors = factors

        deseasonalised = [
            value / (factors[index % self.period] or 1.0)
            for index, value in enumerate(values)
        ]
        if deseasonalised:
            level = deseasonalised[0]
            for value in deseasonalised[1:]:
                level = self.alpha * value + (1.0 - self.alpha) * level
            self._level = level
        else:
            self._level = 0.0

    def predict(self, horizon: int) -> list[float]:
        """Multiply the level by each future weekday factor."""
        output: list[float] = []
        for step in range(horizon):
            slot = (self._length + step) % self.period
            output.append(_clip(self._level * self._factors[slot]))
        return output


class CrostonSBA:
    """Croston with the Syntetos-Boylan approximation for intermittent demand.

    Demand size and inter-arrival interval are smoothed only on periods with
    demand; the forecast is their ratio, shrunk by ``(1 - alpha / 2)``.
    """

    def __init__(self, alpha: float = 0.1) -> None:
        self.alpha = alpha
        self._forecast = 0.0

    def fit(self, train: list[float]) -> None:
        """Smooth size and interval over the non-zero demand occurrences."""
        self._forecast = 0.0
        occurrences = [(index, float(value)) for index, value in enumerate(train) if value > 0]
        if not occurrences:
            return
        first_index, first_value = occurrences[0]
        size = first_value
        interval = float(first_index + 1)
        last_index = first_index
        for index, value in occurrences[1:]:
            gap = float(index - last_index)
            last_index = index
            size = self.alpha * value + (1.0 - self.alpha) * size
            interval = self.alpha * gap + (1.0 - self.alpha) * interval
        if interval <= 0:
            return
        self._forecast = _clip((1.0 - self.alpha / 2.0) * size / interval)

    def predict(self, horizon: int) -> list[float]:
        """Return the flat Croston-SBA rate."""
        return [self._forecast] * horizon


DEFAULT_FACTORIES: dict[str, ForecasterFactory] = {
    "ZeroForecaster": ZeroForecaster,
    "SeasonalNaive": SeasonalNaive,
    "MovingAverage": MovingAverage,
    "SeasonalExponential": SeasonalExponential,
    "CrostonSBA": CrostonSBA,
}


# --- Metrics ---------------------------------------------------------------


def wape(actual: list[float], predicted: list[float]) -> float | None:
    """Weighted absolute percentage error, or ``None`` when actuals sum to 0."""
    if len(actual) != len(predicted):
        raise ValueError(f"length mismatch: {len(actual)} != {len(predicted)}")
    total = sum(float(value) for value in actual)
    if total <= 0:
        return None
    error = sum(abs(float(a) - float(p)) for a, p in zip(actual, predicted, strict=True))
    return error / total


def percentile(values: list[float], fraction: float) -> float | None:
    """Linear-interpolated percentile, deterministic and empty-safe."""
    if not values:
        return None
    if not 0.0 <= fraction <= 1.0:
        raise ValueError("fraction must be in [0, 1]")
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * fraction
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def per_sku_wape(
    actual: dict[str, list[float]], predicted: dict[str, list[float]]
) -> dict[str, float | None]:
    """WAPE for each SKU; ``None`` marks a zero-actual (undefined) series."""
    if set(actual) != set(predicted):
        raise ValueError("actual and predicted cover different SKUs")
    return {sku: wape(actual[sku], predicted[sku]) for sku in sorted(actual)}


@dataclass(frozen=True)
class ModelResult:
    """Aggregated holdout metrics for one forecaster."""

    name: str
    aggregate_wape: float | None
    median_wape: float | None
    p90_wape: float | None
    wins_vs_seasonal_naive: int
    scored_skus: int
    zero_actual_skus: tuple[str, ...]


def model_result(
    name: str,
    actual: dict[str, list[float]],
    predicted: dict[str, list[float]],
    baseline: dict[str, float | None] | None = None,
) -> ModelResult:
    """Summarise one forecaster on the holdout.

    Aggregate WAPE pools units over SKUs with a defined WAPE, so it is total
    absolute error / total actual units. Zero-actual SKUs are flagged, not
    silently dropped.
    """
    scores = per_sku_wape(actual, predicted)
    defined = {sku: value for sku, value in scores.items() if value is not None}
    zero_actual = tuple(sorted(sku for sku, value in scores.items() if value is None))

    total_actual = sum(sum(float(v) for v in actual[sku]) for sku in defined)
    total_error = sum(
        sum(abs(float(a) - float(p)) for a, p in zip(actual[sku], predicted[sku], strict=True))
        for sku in defined
    )
    aggregate = total_error / total_actual if total_actual > 0 else None
    values = list(defined.values())
    wins = 0
    if baseline is not None:
        wins = sum(
            1
            for sku, value in defined.items()
            if baseline.get(sku) is not None and value < baseline[sku]
        )
    return ModelResult(
        name=name,
        aggregate_wape=aggregate,
        median_wape=statistics.median(values) if values else None,
        p90_wape=percentile(values, 0.9),
        wins_vs_seasonal_naive=wins,
        scored_skus=len(defined),
        zero_actual_skus=zero_actual,
    )


# --- Selection (training window only) --------------------------------------


@dataclass(frozen=True)
class Fold:
    """One rolling-origin fold, expressed as indices into the training series."""

    train_end: int
    eval_start: int
    eval_end: int


def rolling_origin_splits(
    length: int, folds: int = CV_FOLDS, horizon: int = CV_HORIZON
) -> list[Fold]:
    """Expanding-window folds over a series of ``length`` observations."""
    if folds < 1 or horizon < 1:
        raise ValueError("folds and horizon must be positive")
    if length < folds * horizon + 1:
        raise ValueError(f"series of {length} is too short for {folds} x {horizon}")
    result: list[Fold] = []
    for index in range(folds):
        eval_end = length - (folds - 1 - index) * horizon
        eval_start = eval_end - horizon
        result.append(Fold(train_end=eval_start, eval_start=eval_start, eval_end=eval_end))
    return result


@dataclass(frozen=True)
class Selection:
    """The CV outcome: winner, per-fold medians and the model score."""

    best: str
    score: float
    scores: dict[str, float]
    fold_medians: dict[str, list[float]]
    folds: tuple[Fold, ...]


def select_forecaster(
    train_by_sku: dict[str, list[float]],
    factories: dict[str, ForecasterFactory] | None = None,
    *,
    folds: int = CV_FOLDS,
    horizon: int = CV_HORIZON,
    splitter: Callable[[int, int, int], list[Fold]] = rolling_origin_splits,
) -> Selection:
    """Pick a forecaster by rolling-origin CV on training data only.

    The function accepts nothing but the training series: the holdout cannot
    reach it. ``splitter`` receives only the training length, which is what the
    no-leakage test asserts.
    """
    candidates = DEFAULT_FACTORIES if factories is None else factories
    if not train_by_sku:
        raise ValueError("no training SKUs")
    lengths = {len(series) for series in train_by_sku.values()}
    if len(lengths) != 1:
        raise ValueError(f"SKUs have differing lengths: {sorted(lengths)}")
    length = lengths.pop()
    skus = sorted(train_by_sku)
    fold_list = splitter(length, folds, horizon)

    fold_medians: dict[str, list[float]] = {}
    scores: dict[str, float] = {}
    for name in sorted(candidates):
        medians: list[float] = []
        for fold in fold_list:
            span = fold.eval_end - fold.eval_start
            values: list[float] = []
            for sku in skus:
                series = train_by_sku[sku]
                model = candidates[name]()
                model.fit(series[: fold.train_end])
                predicted = model.predict(span)
                score = wape(series[fold.eval_start : fold.eval_end], predicted)
                if score is not None:
                    values.append(score)
            if values:
                medians.append(statistics.median(values))
        fold_medians[name] = medians
        scores[name] = statistics.median(medians) if medians else math.inf

    best = min(sorted(scores), key=lambda name: (scores[name], name))
    return Selection(
        best=best,
        score=scores[best],
        scores=scores,
        fold_medians=fold_medians,
        folds=tuple(fold_list),
    )


# --- Full backtest ---------------------------------------------------------


@dataclass(frozen=True)
class BacktestReport:
    """Everything the CLI prints and writes."""

    train_days: int
    holdout_days: int
    discarded_days: int
    sku_count: int
    selection: Selection
    results: dict[str, ModelResult]


def _predict_all(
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
            if any(value < 0 for value in forecast):
                raise AssertionError(f"{name} returned a negative prediction")
            per_sku[sku] = forecast
        predictions[name] = per_sku
    return predictions


def run_backtest(
    matrix: DemandMatrix | None = None,
    factories: dict[str, ForecasterFactory] | None = None,
) -> BacktestReport:
    """Select on the training window, then score every candidate on the holdout."""
    data = demand_matrix() if matrix is None else matrix
    candidates = DEFAULT_FACTORIES if factories is None else factories
    split = split_demand(data)

    train_by_sku = {sku: list(values) for sku, values in split.train.series.items()}
    holdout_by_sku = {sku: list(values) for sku, values in split.holdout.series.items()}
    horizon = len(split.holdout.dates)

    selection = select_forecaster(train_by_sku, candidates)
    predictions = _predict_all(candidates, train_by_sku, horizon)

    baseline = per_sku_wape(holdout_by_sku, predictions["SeasonalNaive"])
    results = {
        name: model_result(name, holdout_by_sku, predictions[name], baseline)
        for name in sorted(predictions)
    }
    return BacktestReport(
        train_days=len(split.train.dates),
        holdout_days=len(split.holdout.dates),
        discarded_days=len(split.discarded.dates),
        sku_count=len(split.train.skus),
        selection=selection,
        results=results,
    )


# --- CLI -------------------------------------------------------------------


def _format_metric(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.4f}"


def _print_report(report: BacktestReport) -> None:
    print(
        f"Split: train {report.train_days}d  holdout {report.holdout_days}d  "
        f"discard {report.discarded_days}d  SKUs {report.sku_count}"
    )
    print(f"CV-selected model: {report.selection.best}")
    print()
    print(f"{'Model':<22}{'AggWAPE':>10}{'Median':>10}{'P90':>10}{'Wins':>7}{'SKUs':>6}")
    print("-" * 65)
    for name in sorted(report.results):
        result = report.results[name]
        marker = " *" if name == report.selection.best else ""
        print(
            f"{(name + marker):<22}"
            f"{_format_metric(result.aggregate_wape):>10}"
            f"{_format_metric(result.median_wape):>10}"
            f"{_format_metric(result.p90_wape):>10}"
            f"{result.wins_vs_seasonal_naive:>7}"
            f"{result.scored_skus:>6}"
        )
    flagged = sorted(
        {sku for result in report.results.values() for sku in result.zero_actual_skus}
    )
    print()
    print(f"Zero-actual holdout SKUs (WAPE undefined): {len(flagged)}")
    if flagged:
        print("  " + ", ".join(flagged))
    print()
    print("CV median per-SKU WAPE by fold:")
    for name in sorted(report.selection.fold_medians):
        medians = "  ".join(f"{value:.4f}" for value in report.selection.fold_medians[name])
        print(f"  {name:<22}{medians}   -> {report.selection.scores[name]:.4f}")


def _report_to_dict(report: BacktestReport) -> dict[str, object]:
    return {
        "split": {
            "train_days": report.train_days,
            "holdout_days": report.holdout_days,
            "discarded_days": report.discarded_days,
            "sku_count": report.sku_count,
        },
        "selection": {
            "best": report.selection.best,
            "score": report.selection.score,
            "scores": report.selection.scores,
            "fold_medians": report.selection.fold_medians,
            "folds": [asdict(fold) for fold in report.selection.folds],
        },
        "results": {name: asdict(result) for name, result in report.results.items()},
    }


def main(argv: list[str] | None = None) -> int:
    """Run the backtest, print both tables and write ``reports/backtest.json``."""
    del argv  # no options yet; kept for symmetry with the other evals CLI
    # Imported here to keep the import graph acyclic: decision imports backtest.
    from evals import decision

    matrix = demand_matrix()
    report = run_backtest(matrix)
    _print_report(report)

    split = split_demand(matrix)
    decision_report = decision.evaluate_decision_loss(matrix, split)
    decision.print_decision_report(decision_report)

    cost_selection = decision.select_by_cost(matrix, split)
    decision.print_cost_selection(cost_selection, report.selection.best)

    sweep = decision.run_sensitivity_sweep(matrix, split)
    decision.print_sensitivity_sweep(sweep)

    payload = _report_to_dict(report)
    payload["decision"] = decision.decision_report_to_dict(decision_report)
    payload["cost_selection"] = decision.cost_selection_to_dict(cost_selection)
    payload["sensitivity"] = decision.sweep_report_to_dict(sweep)

    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(
        json.dumps(payload, indent=2, sort_keys=False),
        encoding="utf-8",
    )
    print()
    print(f"Wrote {REPORT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
