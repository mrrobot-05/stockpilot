"""Plain data types shared by the evaluation harness."""

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class SupplierTerms:
    """The commercial terms attached to a product's supplier."""

    lead_time_days: int
    moq: int
    pack_size: int


@dataclass(frozen=True)
class ProductSnapshot:
    """A product as the recommender sees it at decision time."""

    sku: str
    name: str
    quantity: int
    reorder_level: int
    cost_price: Decimal
    is_active: bool
    supplier_id: int | None


@dataclass(frozen=True)
class DailyDemand:
    """One historical day of demand, used as context only."""

    day: int
    units: int


@dataclass(frozen=True)
class Scenario:
    """A self-contained reorder problem with a fixed seed and horizon."""

    id: str
    archetype: str
    product: ProductSnapshot
    supplier: SupplierTerms
    history: list[DailyDemand]
    future_demand: list[int]
    horizon_days: int
    budget_cap: Decimal
    open_po_qty: int
    seed: int


@dataclass(frozen=True)
class Recommendation:
    """One proposed purchase order for one product."""

    sku: str
    quantity: int
    supplier_id: int | None
    order_by_day: int
    reason: str


@dataclass(frozen=True)
class MetricResult:
    """A single scored metric with its target and pass/fail outcome.

    ``applicable`` is False for metrics a deterministic recommender cannot
    meaningfully produce (hallucinated figures, API cost). Such metrics are
    reported as N/A and carry no weight in the aggregate score.
    """

    name: str
    value: float
    target: float
    direction: str
    passed: bool
    applicable: bool = True


@dataclass
class CaseResult:
    """The simulated outcome of one scenario under a set of recommendations."""

    scenario_id: str
    recommendations: list[Recommendation]
    violations: list[str]
    stockout_days_before: int
    stockout_days_after: int
    leftover_units: int


@dataclass
class Report:
    """The full machine-readable output of one evaluation run."""

    cases: list[CaseResult]
    metrics: list[MetricResult]
    score: float
    config: dict[str, object]
