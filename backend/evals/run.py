"""Run the evaluation harness: ``python -m evals.run`` from ``backend/``."""

import argparse
import json
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from evals.baseline import NaiveReorderRecommender, ZeroRecommender
from evals.recommender import Recommender
from evals.scenarios import build_scenarios
from evals.scoring import aggregate_score, score, simulate
from evals.types import CaseResult, MetricResult, Report, Scenario

REPORTS_DIR = Path(__file__).resolve().parent / "reports"
REPORT_PATH = REPORTS_DIR / "latest.json"

RECOMMENDERS: dict[str, Callable[[], Recommender]] = {
    "naive": NaiveReorderRecommender,
    "zero": ZeroRecommender,
}


def _format_target(metric: MetricResult) -> str:
    operator = ">=" if metric.direction == "higher" else "<="
    return f"{operator}{metric.target:g}"


def _print_metrics(metrics: list[MetricResult]) -> None:
    print(f"{'Metric':<26}{'Value':>10}{'Target':>10}{'Dir':>8}  Result")
    print("-" * 64)
    for metric in metrics:
        if not metric.applicable:
            print(f"{metric.name:<26}{'N/A':>10}{'N/A':>10}{metric.direction:>8}  N/A")
            continue
        result = "PASS" if metric.passed else "FAIL"
        print(
            f"{metric.name:<26}{metric.value:>10.3f}{_format_target(metric):>10}"
            f"{metric.direction:>8}  {result}"
        )


def _print_archetypes(cases: list[CaseResult], scenarios: list[Scenario]) -> None:
    totals: dict[str, list[int]] = {}
    for case, scenario in zip(cases, scenarios, strict=True):
        bucket = totals.setdefault(scenario.archetype, [0, 0, 0])
        bucket[0] += 1
        bucket[1] += case.stockout_days_before
        bucket[2] += case.stockout_days_after

    print()
    print(f"{'Archetype':<28}{'Cases':>6}{'Before':>8}{'After':>8}{'Avoided':>8}")
    print("-" * 58)
    for archetype, (count, before, after) in totals.items():
        print(f"{archetype:<28}{count:>6}{before:>8}{after:>8}{before - after:>8}")


def _write_report(cases: list[CaseResult], metrics: list[MetricResult], config: dict) -> None:
    report = Report(cases=cases, metrics=metrics, score=aggregate_score(metrics), config=config)
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(asdict(report), indent=2), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    """Build scenarios, score one recommender and print the report."""
    parser = argparse.ArgumentParser(description="Score a reorder recommender.")
    parser.add_argument(
        "--recommender",
        choices=sorted(RECOMMENDERS),
        default="naive",
        help="which recommender to evaluate (default: naive)",
    )
    args = parser.parse_args(argv)

    scenarios = build_scenarios()
    factory = RECOMMENDERS[args.recommender]
    recommender = factory()
    recommendations = recommender.recommend(scenarios)
    cases = [simulate(scenario, recommendations) for scenario in scenarios]
    metrics = score(
        cases,
        scenarios,
        recommender=recommender,
        recommender_factory=factory,
    )

    print(f"Recommender: {args.recommender}  Scenarios: {len(scenarios)}")
    print()
    _print_metrics(metrics)
    print()
    print(f"Aggregate score: {aggregate_score(metrics):.2f} / 100")
    _print_archetypes(cases, scenarios)

    config: dict = {
        "recommender": args.recommender,
        "scenario_count": len(scenarios),
        "simulated": True,
        "seeds": "explicit per scenario",
        "gate_excludes": ["p95_latency_ms", "cost_per_100"],
    }
    _write_report(cases, metrics, config)
    print()
    print(f"Wrote {REPORT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
