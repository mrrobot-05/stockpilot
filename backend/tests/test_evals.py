"""Behavioural tests for the deterministic reorder evaluation harness."""

import ast
import importlib
import inspect
import json
from collections.abc import Callable
from dataclasses import asdict, replace
from decimal import Decimal

from evals.baseline import NaiveReorderRecommender, ZeroRecommender
from evals.recommender import Recommender
from evals.scenarios import ARCHETYPES, build_scenarios
from evals.scoring import (
    aggregate_score,
    check_constraints,
    needs_reorder,
    optimal_quantity,
    score,
    simulate,
)
from evals.types import (
    DailyDemand,
    MetricResult,
    ProductSnapshot,
    Recommendation,
    Report,
    Scenario,
    SupplierTerms,
)

EVAL_MODULES = (
    "evals.types",
    "evals.recommender",
    "evals.baseline",
    "evals.scenarios",
    "evals.scoring",
    "evals.run",
)

FORBIDDEN_ROOTS = {"app", "requests", "httpx", "openai", "anthropic"}


class OracleRecommender:
    """Orders exactly the unconstrained optimum, whenever one is needed."""

    def recommend(self, scenarios: list[Scenario]) -> list[Recommendation]:
        lines: list[Recommendation] = []
        for scenario in scenarios:
            quantity = optimal_quantity(scenario)
            if quantity > 0:
                lines.append(
                    Recommendation(
                        sku=scenario.product.sku,
                        quantity=quantity,
                        supplier_id=scenario.product.supplier_id,
                        order_by_day=0,
                        reason="oracle optimum",
                    )
                )
        return lines


def _tiny_scenario() -> Scenario:
    return Scenario(
        id="tiny-00",
        archetype="steady_demand",
        product=ProductSnapshot(
            sku="TINY-1",
            name="Tiny",
            quantity=5,
            reorder_level=5,
            cost_price=Decimal("1.00"),
            is_active=True,
            supplier_id=1,
        ),
        supplier=SupplierTerms(lead_time_days=2, moq=1, pack_size=1),
        history=[DailyDemand(day=0, units=1)],
        future_demand=[1] * 10,
        horizon_days=10,
        budget_cap=Decimal("100.00"),
        open_po_qty=0,
        seed=1,
    )


def _base_scenario(**overrides: object) -> Scenario:
    values: dict[str, object] = {
        "id": "case-00",
        "archetype": "steady_demand",
        "product": ProductSnapshot(
            sku="CASE-1",
            name="Case",
            quantity=5,
            reorder_level=5,
            cost_price=Decimal("1.00"),
            is_active=True,
            supplier_id=1,
        ),
        "supplier": SupplierTerms(lead_time_days=2, moq=1, pack_size=1),
        "history": [],
        "future_demand": [1] * 10,
        "horizon_days": 10,
        "budget_cap": Decimal("1000.00"),
        "open_po_qty": 0,
        "seed": 7,
    }
    values.update(overrides)
    return Scenario(**values)  # type: ignore[arg-type]


def _product(scenario: Scenario, **changes: object) -> Scenario:
    return replace(scenario, product=replace(scenario.product, **changes))  # type: ignore[arg-type]


def _line(quantity: int = 5, order_by_day: int = 0) -> Recommendation:
    return Recommendation(
        sku="CASE-1",
        quantity=quantity,
        supplier_id=1,
        order_by_day=order_by_day,
        reason="test",
    )


def _metrics_for(factory: Callable[[], Recommender]) -> dict[str, MetricResult]:
    scenarios = build_scenarios()
    recommender = factory()
    recommendations = recommender.recommend(scenarios)
    cases = [simulate(scenario, recommendations) for scenario in scenarios]
    metrics = score(
        cases,
        scenarios,
        recommender=recommender,
        recommender_factory=factory,
    )
    return {metric.name: metric for metric in metrics}


def _aggregate(factory: Callable[[], Recommender]) -> float:
    return aggregate_score(list(_metrics_for(factory).values()))


def test_scenarios_are_fifty_deterministic_and_cover_archetypes() -> None:
    first = build_scenarios()
    second = build_scenarios()

    assert len(first) == 50
    assert first == second
    assert len({scenario.id for scenario in first}) == 50
    assert set(ARCHETYPES) <= {scenario.archetype for scenario in first}
    assert all(scenario.horizon_days == len(scenario.future_demand) for scenario in first)


def test_tiny_scenario_has_obvious_numbers() -> None:
    scenario = _tiny_scenario()
    recommendation = NaiveReorderRecommender().recommend([scenario])[0]
    case = simulate(scenario, [recommendation])

    assert recommendation.quantity == 1
    assert case.stockout_days_before == 5
    assert case.stockout_days_after == 4
    assert case.leftover_units == 0
    assert case.violations == []
    assert optimal_quantity(scenario) == 5
    assert needs_reorder(scenario)

    metrics = {metric.name: metric for metric in score([case], [scenario])}
    assert metrics["reorder_coverage"].value == 1.0
    assert metrics["over_order_rate"].value == 0.0
    assert metrics["quantity_accuracy"].value == 0.0
    assert metrics["constraint_compliance"].value == 1.0
    assert metrics["agent_task_success"].value == 1.0
    assert metrics["hallucinated_figures"].applicable is False


def test_zero_scores_worse_than_naive_on_coverage() -> None:
    zero = _metrics_for(ZeroRecommender)
    naive = _metrics_for(NaiveReorderRecommender)

    assert zero["reorder_coverage"].value == 0.0
    assert naive["reorder_coverage"].value > zero["reorder_coverage"].value


def test_zero_fails_constraint_compliance_when_reorder_needed() -> None:
    metrics = _metrics_for(ZeroRecommender)

    assert metrics["constraint_compliance"].value == 0.0
    assert not metrics["constraint_compliance"].passed


def test_oracle_quantity_accuracy_and_beats_naive() -> None:
    metrics = _metrics_for(OracleRecommender)

    assert metrics["quantity_accuracy"].value == 1.0
    assert _aggregate(OracleRecommender) > _aggregate(NaiveReorderRecommender)


def test_baseline_runs_all_scenarios() -> None:
    scenarios = build_scenarios()
    recommendations = NaiveReorderRecommender().recommend(scenarios)
    cases = [simulate(scenario, recommendations) for scenario in scenarios]

    assert len(cases) == 50
    assert all(case.scenario_id for case in cases)


def test_baseline_is_deterministic() -> None:
    metrics = _metrics_for(NaiveReorderRecommender)

    assert metrics["determinism"].value == 1.0
    assert metrics["determinism"].passed


def test_constraint_below_moq() -> None:
    scenario = _base_scenario(supplier=SupplierTerms(2, 10, 1))

    assert "below_moq" in check_constraints(scenario, [_line(5)])


def test_constraint_not_pack_multiple() -> None:
    scenario = _base_scenario(supplier=SupplierTerms(2, 1, 4))

    assert "not_pack_multiple" in check_constraints(scenario, [_line(5)])


def test_constraint_infeasible_order_by_day() -> None:
    scenario = _base_scenario()

    assert "infeasible_lead_time" in check_constraints(scenario, [_line(5, order_by_day=9)])


def test_constraint_order_by_day_out_of_range() -> None:
    scenario = _base_scenario()

    assert "order_by_day_out_of_range" in check_constraints(
        scenario, [_line(5, order_by_day=10)]
    )


def test_constraint_budget_cap() -> None:
    scenario = _base_scenario(budget_cap=Decimal("1.00"))

    assert "budget_cap_exceeded" in check_constraints(scenario, [_line(5)])


def test_constraint_duplicate_open_po() -> None:
    scenario = _base_scenario(open_po_qty=100)
    violations = check_constraints(scenario, [_line(5)])

    assert "duplicate_open_po" in violations
    assert "recommended_without_need" in violations


def test_constraint_recommended_without_need() -> None:
    scenario = _product(_base_scenario(), quantity=100)

    assert "recommended_without_need" in check_constraints(scenario, [_line(5)])


def test_constraint_missing_supplier() -> None:
    scenario = _product(_base_scenario(), supplier_id=None)
    violations = check_constraints(scenario, [_line(5)])

    assert "missing_supplier" in violations


def test_oracle_is_a_perfect_score() -> None:
    metrics = _metrics_for(OracleRecommender)

    assert metrics["reorder_coverage"].value == 1.0
    assert metrics["over_order_rate"].value == 0.0
    assert metrics["quantity_accuracy"].value == 1.0
    assert metrics["constraint_compliance"].value == 1.0
    assert metrics["agent_task_success"].value == 1.0
    assert metrics["determinism"].value == 1.0


def test_constraint_duplicate_recommendation() -> None:
    scenario = _base_scenario()

    assert "duplicate_recommendation" in check_constraints(scenario, [_line(5), _line(5)])


def test_simulation_order_after_horizon_has_no_effect() -> None:
    scenario = _base_scenario(
        supplier=SupplierTerms(lead_time_days=20, moq=1, pack_size=1),
        future_demand=[1] * 5,
        horizon_days=5,
    )
    case = simulate(scenario, [_line(10)])

    assert case.stockout_days_after == case.stockout_days_before
    assert case.leftover_units == 0


def test_simulation_clamps_stock_at_zero() -> None:
    scenario = _base_scenario(
        product=replace(_base_scenario().product, quantity=3),
        future_demand=[10],
        horizon_days=1,
    )
    case = simulate(scenario, [])

    assert case.stockout_days_before == 1
    assert case.leftover_units == 0


def test_simulation_counts_open_po_once_when_also_ordering() -> None:
    scenario = _base_scenario(
        product=replace(_base_scenario().product, quantity=0),
        supplier=SupplierTerms(lead_time_days=2, moq=1, pack_size=1),
        future_demand=[1] * 4,
        horizon_days=4,
        open_po_qty=5,
    )
    case = simulate(scenario, [_line(3)])

    assert case.stockout_days_after == 2
    assert case.leftover_units == 6


def test_report_json_round_trips() -> None:
    scenario = _tiny_scenario()
    recommendation = NaiveReorderRecommender().recommend([scenario])[0]
    case = simulate(scenario, [recommendation])
    metrics = score([case], [scenario])
    report = Report(
        cases=[case],
        metrics=metrics,
        score=aggregate_score(metrics),
        config={"recommender": "naive", "scenario_count": 1},
    )

    payload = json.dumps(asdict(report))
    restored = json.loads(payload)

    assert restored["config"] == {"recommender": "naive", "scenario_count": 1}
    assert restored["score"] == report.score
    assert restored["cases"][0]["scenario_id"] == "tiny-00"


def _imported_roots(tree: ast.AST) -> set[str]:
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    return roots


def test_evals_import_graph_has_no_app_network_or_llm() -> None:
    for module_name in EVAL_MODULES:
        module = importlib.import_module(module_name)
        tree = ast.parse(inspect.getsource(module))

        assert not (_imported_roots(tree) & FORBIDDEN_ROOTS), module_name
