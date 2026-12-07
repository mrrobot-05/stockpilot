# Forecast backtest on real demand

`evals/backtest.py` backtests the reorder forecast on the committed Online
Retail II daily demand artifact (see `DATA.md`). It is stdlib only,
deterministic and offline: no database, no network, no model call. The artifact
is loaded through `evals.realdata.load_daily_demand`; the CSV is never parsed a
second time.

```powershell
cd backend
.\.venv\Scripts\python.exe -m evals.backtest
```

The command prints both tables below (forecast WAPE and decision loss), writes
`evals/reports/backtest.json` (git-ignored) and always exits 0: it is a report,
not a gate.

## The split

| Slice | Dates | Days |
| --- | --- | --- |
| Train | 2009-12-01 .. 2010-11-30 | 365 |
| Holdout | 2010-12-01 .. 2011-11-30 | 365 |
| Discarded | 2011-12-01 .. 2011-12-09 | 9 |

The split is fixed and asserted in code (`split_demand`) and in the tests: the
three slices are contiguous, non-overlapping, cover the range exactly once and
sum to 739 days. It is a clean 12-months-in / 12-months-out comparison, so the
holdout sees the same seasonal cycle the training window saw. The 9-day tail is
dropped rather than folded into the holdout so both windows are exactly one
year; keeping it would make the holdout 374 days and give December a second
partial appearance.

## Methods

Every forecaster implements `fit(train) -> None` and
`predict(horizon) -> list[float]`, and every prediction is clipped to be
non-negative.

- **ZeroForecaster** predicts 0 everywhere. It is the anchor: on non-zero
  actuals its WAPE is exactly 1.0 by construction, which proves the metric is
  scaled correctly.
- **SeasonalNaive (period 7)** repeats the value from the same weekday one week
  earlier. Beyond the first week it feeds its own predictions back into the
  history, so it keeps iterating the last observed week.
- **MovingAverage (window 56)** forecasts a flat line: the mean of the last 8
  weeks. It is deliberately slow and smooth, the opposite of the data's
  day-to-day lumpiness.
- **SeasonalExponential (period 7, alpha 0.3)** computes a weekday factor for
  each day of the week from the training data, divides the series by those
  factors, runs simple exponential smoothing on the deseasonalised level, and
  multiplies the level back by the future weekday factor. A weekday with no
  training history gets a neutral factor of 1.0, so short series still work.
- **CrostonSBA (alpha 0.1)** exists for *intermittent* demand. When a SKU sells
  nothing on most days, averaging over all days, zeros included, drags the
  forecast toward zero and a single sale spike is diluted. Croston instead
  smooths two things only when demand occurs: the size of each demand and the
  interval between demands, then forecasts their ratio. The SBA variant
  multiplies by `(1 - alpha/2)` to correct Croston's known positive bias.
  Intervals of zero are guarded, and an all-zero series forecasts 0.

## Metrics

WAPE is `sum(|y - yhat|) / sum(y)`. It is scale-free and robust to the many zero
days, unlike MAPE (undefined on zeros) or RMSE (dominated by the rare large
days).

- **Aggregate WAPE** pools units over all SKUs with a defined WAPE: total
  absolute error / total actual units.
- **Median per-SKU WAPE** and **p90 per-SKU WAPE** describe the typical SKU and
  the bad tail.
- **Wins** counts SKUs where the model's WAPE is strictly below SeasonalNaive's.

Aggregate WAPE alone is misleading because a handful of large SKUs contribute
most of the units: a model can look good in aggregate while being poor on the
median product, or vice versa. That is why all three numbers are reported, and
why model selection uses the median per-SKU WAPE rather than the aggregate.

A SKU whose holdout actual total is 0 has an undefined WAPE. Such SKUs are
counted and listed explicitly, never silently dropped. There are none in this
split.

## Leakage guard

Model selection is a rolling-origin cross-validation **inside the training
window only**: 4 folds, 28-day horizons, expanding window (the last 112 training
days are the four evaluation blocks). A candidate's score is the median
per-SKU WAPE over the folds. `select_forecaster` accepts only training series,
and the splitter it calls receives only the training length, so holdout data
cannot reach it; `test_selection_only_receives_training_length` asserts exactly
that. After a model wins, it is fit on the full training window and the holdout
is predicted once.

**CV horizon limitation.** The rolling-origin CV uses a 28-day horizon
(`CV_HORIZON`), but the cost-based CV simulates the policy over a cover window
of `lead_time + review + safety`, which is 35 days for lead 21 and 44 days for
lead 30 (21 and 28 for leads 7 and 14). For the longer lead times the forecast
slice is therefore clamped to the 28-day horizon during cost cross-validation.
This applies equally to every model, so the comparison between them stays fair,
but it weakens cost CV at long lead times: the simulated policy sees less
forecast than it would in the full holdout run. The WAPE CV is unaffected
because it scores exactly the 28-day block.

## Results

Real run (`python -m evals.backtest`, ~1 s):

```text
Split: train 365d  holdout 365d  discard 9d  SKUs 150
CV-selected model: SeasonalExponential

Model                    AggWAPE    Median       P90   Wins  SKUs
-----------------------------------------------------------------
CrostonSBA                1.7329    1.5810    3.1403     98   150
MovingAverage             1.7636    1.4944    3.1971     90   150
SeasonalExponential *     1.7559    1.4940    3.8327    115   150
SeasonalNaive             2.0403    1.8026    3.8323      0   150
ZeroForecaster            1.0000    1.0000    1.0000    128   150

Zero-actual holdout SKUs (WAPE undefined): 0

CV median per-SKU WAPE by fold:
  CrostonSBA            1.0369  0.9603  0.9797  0.8600   -> 0.9700
  MovingAverage         1.0739  0.9611  0.9761  0.8730   -> 0.9686
  SeasonalExponential   0.9916  0.9145  0.9458  0.8071   -> 0.9301
  SeasonalNaive         1.0540  1.0416  1.1077  0.8941   -> 1.0478
  ZeroForecaster        1.0000  1.0000  1.0000  1.0000   -> 1.0000
```

`*` marks the CV-selected model; the arrow is the median of the four fold
medians, the score used for selection.

What the numbers say, plainly:

- **SeasonalExponential won the CV** (score 0.9301). It also has the best
  holdout median WAPE among the real forecasters (1.4940, 0.3086 below
  SeasonalNaive's 1.8026) and the best win count among them (115 of 150 SKUs
  beat SeasonalNaive).
- The **aggregate** tells a different story: CrostonSBA has the lowest
  aggregate WAPE (1.7329) and ZeroForecaster is 1.0000, better than every
  positive forecaster. This is not a bug. With roughly 40% zero days, a
  positive forecast pays an absolute error on every zero day it over-forecasts,
  while the zero forecast pays nothing on zero days and exactly the actual on
  the days that do sell. The zero anchor being hard to beat in aggregate is the
  honest shape of this data.
- Against SeasonalNaive specifically, every real forecaster wins: CrostonSBA
  98, MovingAverage 90, SeasonalExponential 115 SKUs. ZeroForecaster "wins"
  128, again because of the zero-day effect above. SeasonalNaive is the weakest
  real forecaster on decision cost (998,878 vs MovingAverage's 861,316), so
  these win counts measure against the weakest sensible baseline.
- No SKU had a zero holdout total, so all 150 SKUs are scored.

## Why WAPE is the wrong objective here

Around 40% of the holdout days are zero. WAPE is
`sum(|y - yhat|) / sum(y)`, so a positive forecast pays an absolute error on
every zero day it over-forecasts, while a zero forecast pays nothing on those
days and exactly the actual on the days that sell. That makes ZeroForecaster's
WAPE exactly 1.0 by construction, and it makes every positive forecaster lose
to it in aggregate (1.73+ vs 1.00). WAPE also cannot tell the two mistakes apart:
an underforecast that empties the shelf and an overforecast that fills the
warehouse are the same absolute error.

For a reorder decision that is backwards. The expensive mistake is a stockout;
dead stock is merely capital tied up. A zero forecast scores WAPE exactly 1.0000
by construction: it is the anchor, where 1.0 means no better than predicting
nothing and 0.0 is a perfect forecast. It is also the worst possible ordering
policy: it never orders, so it guarantees the shelf empties. Optimising WAPE
would therefore select a policy that deliberately leaves the shelves bare. The
forecast should be judged by the decisions it produces, not by how closely it
traces the daily numbers.

## Decision-loss method

`evals/decision.py` replays the 365-day holdout through a periodic-review,
order-up-to policy for every SKU and every forecaster:

- **Review every 7 days** (day 0, 7, 14, ...). The target cover is
  `lead_time_days + 7 (review) + 7 (safety)`.
- **Projected demand** over that cover window is the sum of the forecaster's
  predictions for the next `cover` days, clamped to the horizon.
- **Position** is stock on hand plus stock already on order. When it is below
  the projection, the shortfall is ordered, rounded up to a pack multiple and
  at least the MOQ (both 1 in the primary run, so the comparison isolates the
  forecast).
- **Orders arrive exactly `lead_time_days` later.** Demand is served after the
  review. Unmet demand is counted, never silently absorbed: a day with any
  unmet demand is one stockout day, and its unmet units are added to units
  short. Stock is floored at zero and never goes negative.
- **Holding unit-days** are the end-of-day stock summed over the year;
  `avg_on_hand` is that divided by 365.
- **Cost** is `stockout_days * 100 + holding_unit_days * 0.01`. The economics
  have a different scale from `evals/scoring.py` (there holding is leftover
  units in a short scenario; here it is unit-days over a year, thousands of
  times larger), so a flat 10/1 would make "order nothing" the cheapest policy.
  A stockout day is priced at 10,000 held unit-days. Only the ratio drives the
  ranking, and the table prints the raw components so a reader can re-price.
- **Opening stock is identical for every forecaster**: 14 days of the SKU's
  *training* mean daily demand, rounded up, at least 1. A difference in the
  results can therefore only come from the forecast, never from the starting
  shelf.

### Simulated supplier terms

The supplier terms are **simulated**, not real data. Each SKU's lead time is
drawn from `(7, 14, 21, 30)` days by a SHA-256 hash of its stock code, so it is
stable across runs and processes (Python's salted `hash()` is deliberately not
used). MOQ and pack size are 1 in the primary run.

## Decision-loss results

The table is printed by the same command, after the WAPE table:

```text
Model                  StockDays  UnitsShort  HoldUnitD   TotalCost  MeanCost   MedCost WinsSN   WkAgg   WkMed
--------------------------------------------------------------------------------------------------------------
CrostonSBA                  2768      226885   60733632      884136    5894.2    4208.8     98    1.25    1.08
MovingAverage               2351      188300   62621640      861316    5742.1    4190.0     95    1.26    1.01
SeasonalExponential         3258      291187   63683456      962635    6417.6    4745.4     70    1.38    1.00
SeasonalNaive               2603      222288   73857801      998878    6659.2    4974.0      0    1.48    1.19
ZeroForecaster             30013     1606686    1380568     3015106   20100.7   22377.9      7    1.00    1.00
```

`StockDays` is total stockout days, `UnitsShort` total unmet units,
`HoldUnitD` holding unit-days, `WinsSN` SKUs with a lower cost than
SeasonalNaive, and `WkAgg` / `WkMed` the weekly-WAPE diagnostic described below.

- **ZeroForecaster is catastrophic**, as it must be. It has 30,013 stockout
  days (about 200 per SKU, 55% of the year and essentially every selling day
  after the opening stock runs out; it sits at zero stock for the rest of the
  year) and 1,606,686 units short. The real forecasters have 2,351-3,258
  stockout days, an order of magnitude fewer. ZeroForecaster's cost, 3,015,106,
  is 3.5x the cheapest real policy.
- **MovingAverage has the lowest total cost**, 861,316. Versus ZeroForecaster
  (3,015,106) that is 2,153,790 less, a 71% reduction. Versus SeasonalNaive
  (998,878) it is 137,562 less, about 14%. CrostonSBA is close behind at
  884,136.
- The WAPE winner is **not** the cost winner: SeasonalExponential was
  CV-selected on WAPE but ranks third on cost (962,635), because WAPE does not
  see the difference between a stockout and idle stock. Conversely
  MovingAverage, with worse WAPE, has the fewest stockout days (2,351).
- The ranking among the real forecasters is close (861k-999k) next to the gap
  to ZeroForecaster (3.0M). The policy, its safety days and the lead-time
  assumptions matter as much as which model is plugged in.

### Weekly WAPE diagnostic

Pooling each SKU's actuals and predictions into 7-day blocks removes the
day-of-week noise and most of the zero-day effect, then recomputes aggregate
and median WAPE (`WkAgg` / `WkMed` above). Real forecasters move from 1.73-2.04
to 1.25-1.48, still above the 1.00 zero anchor; ZeroForecaster stays at 1.00 by
construction. Weekly pooling softens the sparsity problem but does not fix it:
even at weekly granularity WAPE prefers predicting nothing, which is why the
decision-loss table, not WAPE, is the one to read.

## Cost-based selection

The same four rolling-origin folds are also scored by decision cost instead of
WAPE (`evals.decision.select_by_cost`). Each fold fits on its training prefix,
simulates the policy on the fold's evaluation block and sums the cost across
SKUs; the holdout is simulated once, after the winner is picked.

```text
  CrostonSBA            96619  111482  124090  140553   -> 472745
  MovingAverage         93046  106293  120008  127538   -> 446886
  SeasonalExponential   110044  121442  122489  153224   -> 507199
  SeasonalNaive         111265  124892  121902  156352   -> 514410
  ZeroForecaster        149209  165563  195592  206911   -> 717275
Cost-selected model: MovingAverage  (holdout cost 861316)
WAPE-selected model: SeasonalExponential
Cost vs WAPE selection: differs
```

The two objectives disagree: WAPE prefers SeasonalExponential, cost prefers
MovingAverage. Both selections stay in the report; the WAPE path is unchanged.

## Sensitivity of the ranking

The single decision-loss table depends on three assumptions: lead time, the
stockout price and safety days. The sweep re-prices the holdout over
`lead_time_days in {7, 14, 21, 30}` (uniform, replacing the per-SKU hash),
`stockout_penalty in {50, 100, 200}` (holding stays 0.01 per unit-day) and
`safety_days in {3, 7, 14}`: 36 scenarios x 5 forecasters x 150 SKUs. The full
150-SKU grid runs in about 7 s (the whole CLI is about 9 s), well inside the
30-second budget, so no SKU subset was needed. Predictions are fit once and the
policy is simulated once per `(lead, safety, forecaster, SKU)`; the penalty only
re-prices the result, so the sweep is exact, not sampled.

| Question | Result |
| --- | --- |
| MovingAverage beats SeasonalNaive | 36 / 36 |
| Best real forecaster beats SeasonalNaive | 36 / 36 |
| MovingAverage is the winner | 29 / 36 |
| CrostonSBA is the winner | 7 / 36 |
| Improvement over SeasonalNaive (min / median / max) | 8.5% / 13.9% / 18.4% |
| Median improvement over ZeroForecaster | 69.4% |
| MovingAverage-vs-Croston ranking flips | yes (MA 29, Croston 7) |

A note on reading these summary numbers: the 8.5-18.4% bounds are the min and max
improvement across the 36 scenarios, not a per-SKU spread; 13.9% is the median
across scenarios; and the ~69% figure is a median improvement versus
ZeroForecaster, not a bound. The baseline is SeasonalNaive, which is the weakest
real forecaster on cost (998,878 vs MovingAverage 861,316), so the improvement is
measured against the weakest sensible baseline.

Because the top-two ranking flips, the defensible claim is about the family, not
a winner:

> Across the 36-scenario grid the best real forecaster beats seasonal-naive in
> every scenario, cutting decision cost by 8.5-18.4% (median 13.9%), and cuts
> cost by about 69% versus predicting nothing, while which of MovingAverage and
> CrostonSBA wins flips with the assumptions (29 vs 7), so the claim is the
> family effect, not a single winner.

Per scenario (`Best` is the best real forecaster):

| Lead | Penalty | Safety | Best | Best cost | SeasonalNaive | Improvement |
| ---: | ---: | ---: | --- | ---: | ---: | ---: |
| 7 | 50 | 3 | MovingAverage | 493552 | 580320 | 15.0% |
| 7 | 50 | 7 | MovingAverage | 562530 | 653622 | 13.9% |
| 7 | 50 | 14 | MovingAverage | 729770 | 845928 | 13.7% |
| 7 | 100 | 3 | MovingAverage | 627802 | 713270 | 12.0% |
| 7 | 100 | 7 | MovingAverage | 653380 | 756072 | 13.6% |
| 7 | 100 | 14 | MovingAverage | 787120 | 916028 | 14.1% |
| 7 | 200 | 3 | MovingAverage | 896302 | 979170 | 8.5% |
| 7 | 200 | 7 | MovingAverage | 835080 | 960972 | 13.1% |
| 7 | 200 | 14 | MovingAverage | 901820 | 1056228 | 14.6% |
| 14 | 50 | 3 | MovingAverage | 616004 | 733395 | 16.0% |
| 14 | 50 | 7 | MovingAverage | 693145 | 807172 | 14.1% |
| 14 | 50 | 14 | CrostonSBA | 854715 | 996240 | 14.2% |
| 14 | 100 | 3 | MovingAverage | 766604 | 888145 | 13.7% |
| 14 | 100 | 7 | MovingAverage | 811495 | 935272 | 13.2% |
| 14 | 100 | 14 | MovingAverage | 943752 | 1094640 | 13.8% |
| 14 | 200 | 3 | MovingAverage | 1067804 | 1197645 | 10.8% |
| 14 | 200 | 7 | MovingAverage | 1048195 | 1191472 | 12.0% |
| 14 | 200 | 14 | MovingAverage | 1117752 | 1291440 | 13.4% |
| 21 | 50 | 3 | CrostonSBA | 736480 | 879576 | 16.3% |
| 21 | 50 | 7 | CrostonSBA | 816095 | 958375 | 14.8% |
| 21 | 50 | 14 | CrostonSBA | 974257 | 1143499 | 14.8% |
| 21 | 100 | 3 | MovingAverage | 903579 | 1052026 | 14.1% |
| 21 | 100 | 7 | MovingAverage | 958538 | 1110975 | 13.7% |
| 21 | 100 | 14 | MovingAverage | 1097562 | 1268149 | 13.5% |
| 21 | 200 | 3 | MovingAverage | 1236479 | 1396926 | 11.5% |
| 21 | 200 | 7 | MovingAverage | 1239538 | 1416175 | 12.5% |
| 21 | 200 | 14 | MovingAverage | 1327362 | 1517449 | 12.5% |
| 30 | 50 | 3 | CrostonSBA | 848434 | 996601 | 14.9% |
| 30 | 50 | 7 | CrostonSBA | 930784 | 1140724 | 18.4% |
| 30 | 50 | 14 | CrostonSBA | 1088139 | 1328345 | 18.1% |
| 30 | 100 | 3 | MovingAverage | 1009371 | 1166251 | 13.5% |
| 30 | 100 | 7 | MovingAverage | 1077039 | 1290924 | 16.6% |
| 30 | 100 | 14 | MovingAverage | 1219160 | 1461095 | 16.6% |
| 30 | 200 | 3 | MovingAverage | 1324071 | 1505551 | 12.1% |
| 30 | 200 | 7 | MovingAverage | 1356139 | 1591324 | 14.8% |
| 30 | 200 | 14 | MovingAverage | 1456860 | 1726595 | 15.6% |

### What the sweep does not vary

The 36 scenarios vary only three knobs: lead time, stockout penalty and safety
days. Everything else in the policy is fixed, so the sweep does not test it:

- **Review period stays 7 days** (`REVIEW_PERIOD`): orders are only placed on
  day 0, 7, 14, ...
- **Opening stock stays 14 days of the SKU's training mean**, rounded up with a
  floor of 1 (`opening_stock`). Neither the 14-day cover nor the `ceil` and the
  `>= 1` floors are varied.
- **Holding cost stays 0.01 per unit-day** while the penalty is swept 50-200, so
  the cost ratio is only varied from 5000:1 to 20000:1, not the two weights
  independently.

The ranking could move under a longer review period or a different
opening-stock rule; this was not tested.

## What this means for the product

The reorder policy, not the forecaster, is what a business buys: the forecast
is one input to a decision about when and how much to order. Here the policy
turns a 1.73 WAPE model into a 71% cheaper outcome than ordering nothing, while
the model that looks best on WAPE is not the one that minimises cost. The
practical consequence is to select and ship on decision cost, keep the safety
days and lead-time terms explicit and configurable, and treat the forecast as a
component to be tuned against the policy rather than as the product itself.

## Honesty

**Demand is real; supplier terms are simulated.** The daily unit series comes
from real invoices, but the lead times, MOQ and pack sizes in the decision-loss
run are made up: lead times are hashed from the stock code into a documented
set, and MOQ/pack are fixed at 1. The cost weights are a modelling choice too,
and the policy is a simplification (no real open POs, expiry, prices or lost
sales). The numbers say how these forecasters behave under this policy, not
what a particular supplier will charge.

These are real, lumpy retail numbers, and WAPE above 1.0 is a legitimate
outcome, not a failure of the code. Textbook WAPE figures usually come from
smooth or aggregated series; daily SKU-level demand with many zero days is much
harder, and a model can easily be worse than predicting nothing in aggregate.
The results above are reported as printed, with no rounding up: the best
aggregate WAPE among real forecasters is 1.7329, worse than the 1.0 zero anchor.

## What to try next

Given these results, the most promising direction is a hierarchical or
intermittent-aware model: classify each SKU by how often it sells (Croston-style
for the sparse ones, seasonal smoothing for the steady ones) and only forecast a
positive rate when the recent non-zero evidence supports it, so the model stops
over-forecasting on zero days. The decision-cost selection now runs alongside
the WAPE selection (see above); the next step is choosing which assumptions to
fix in production so the cost ranking stops flipping.
