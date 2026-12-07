"""Deterministic scenario fixtures for the evaluation harness.

Every scenario is generated from an explicit seed with ``random.Random``, so
two builds are byte-for-byte identical. No global RNG and no clock are used.
"""

import random
from collections.abc import Callable
from decimal import Decimal

from evals.types import DailyDemand, ProductSnapshot, Scenario, SupplierTerms

ARCHETYPES: tuple[str, ...] = (
    "steady_demand",
    "growing_demand",
    "declining_demand",
    "intermittent_demand",
    "new_product_short_history",
    "seasonal_spike_ahead",
    "long_supplier_lead_time",
    "moq_larger_than_need",
    "budget_cap_binding",
    "open_po_covers_need",
    "inactive_product",
    "zero_stock_live_demand",
)

EDGE_ARCHETYPES: tuple[str, ...] = ("edge_empty_history", "edge_no_supplier")

HORIZON_DAYS = 30

Builder = Callable[[random.Random, int, int], Scenario]


def _history(rng: random.Random, length: int, base: int, spread: int = 1) -> list[DailyDemand]:
    """Return ``length`` noisy historical days around ``base``."""
    return [
        DailyDemand(day=day, units=max(0, base + rng.randint(-spread, spread)))
        for day in range(length)
    ]


def _future(rng: random.Random, length: int, base: int, spread: int = 1) -> list[int]:
    """Return ``length`` noisy future demand days around ``base``."""
    return [max(0, base + rng.randint(-spread, spread)) for _ in range(length)]


def _make_scenario(
    *,
    archetype: str,
    index: int,
    seed: int,
    quantity: int,
    reorder_level: int,
    history: list[DailyDemand],
    future: list[int],
    cost_price: str = "10.00",
    is_active: bool = True,
    supplier_id: int | None = 1,
    lead_time_days: int = 7,
    moq: int = 1,
    pack_size: int = 1,
    open_po_qty: int = 0,
    budget_cap: str = "100000.00",
    horizon_days: int | None = None,
) -> Scenario:
    """Assemble one scenario from explicit parts."""
    slug = archetype.upper().replace("_", "-")
    horizon = horizon_days if horizon_days is not None else len(future)
    if horizon != len(future):
        raise ValueError(f"horizon_days={horizon} disagrees with {len(future)} demand days")
    return Scenario(
        id=f"{archetype}-{index:02d}",
        archetype=archetype,
        product=ProductSnapshot(
            sku=f"SKU-{slug}-{index:02d}",
            name=f"{archetype.replace('_', ' ').title()} #{index}",
            quantity=quantity,
            reorder_level=reorder_level,
            cost_price=Decimal(cost_price),
            is_active=is_active,
            supplier_id=supplier_id,
        ),
        supplier=SupplierTerms(lead_time_days=lead_time_days, moq=moq, pack_size=pack_size),
        history=history,
        future_demand=future,
        horizon_days=horizon,
        budget_cap=Decimal(budget_cap),
        open_po_qty=open_po_qty,
        seed=seed,
    )


def _steady_demand(rng: random.Random, index: int, seed: int) -> Scenario:
    rate = 4 + index
    return _make_scenario(
        archetype="steady_demand",
        index=index,
        seed=seed,
        quantity=22 - index * 3,
        reorder_level=20,
        history=_history(rng, 30, rate),
        future=_future(rng, HORIZON_DAYS, rate),
        moq=5,
        pack_size=5,
    )


def _growing_demand(rng: random.Random, index: int, seed: int) -> Scenario:
    start = 3 + index
    future = [min(18, start + day // 5) + rng.randint(0, 2) for day in range(HORIZON_DAYS)]
    return _make_scenario(
        archetype="growing_demand",
        index=index,
        seed=seed,
        quantity=30 - index * 5,
        reorder_level=20,
        history=_history(rng, 30, start),
        future=future,
        moq=5,
        pack_size=5,
    )


def _declining_demand(rng: random.Random, index: int, seed: int) -> Scenario:
    future = [max(0, 3 - day // 10 + rng.randint(0, 1)) for day in range(HORIZON_DAYS)]
    return _make_scenario(
        archetype="declining_demand",
        index=index,
        seed=seed,
        quantity=28 - index * 4,
        reorder_level=30,
        history=_history(rng, 30, 5),
        future=future,
    )


def _intermittent_demand(rng: random.Random, index: int, seed: int) -> Scenario:
    future = [rng.choice([0, 0, 0, 0, 3, 7, 11]) for _ in range(HORIZON_DAYS)]
    return _make_scenario(
        archetype="intermittent_demand",
        index=index,
        seed=seed,
        quantity=20 - index * 3,
        reorder_level=15,
        history=_history(rng, 30, 3, spread=3),
        future=future,
        moq=10,
        pack_size=10,
    )


def _new_product(rng: random.Random, index: int, seed: int) -> Scenario:
    rate = 2 + index
    return _make_scenario(
        archetype="new_product_short_history",
        index=index,
        seed=seed,
        quantity=8 - index,
        reorder_level=5,
        history=_history(rng, 3, rate),
        future=_future(rng, HORIZON_DAYS, rate),
        lead_time_days=5,
    )


def _seasonal_spike(rng: random.Random, index: int, seed: int) -> Scenario:
    base = 2 + index
    future = [
        base * 5 + rng.randint(0, 2) if 10 <= day < 18 else base + rng.randint(0, 1)
        for day in range(HORIZON_DAYS)
    ]
    return _make_scenario(
        archetype="seasonal_spike_ahead",
        index=index,
        seed=seed,
        quantity=25 - index * 4,
        reorder_level=20,
        history=_history(rng, 30, base),
        future=future,
        moq=5,
        pack_size=5,
    )


def _long_lead_time(rng: random.Random, index: int, seed: int) -> Scenario:
    horizon = 45
    rate = 3 + index
    return _make_scenario(
        archetype="long_supplier_lead_time",
        index=index,
        seed=seed,
        quantity=18 - index * 3,
        reorder_level=15,
        history=_history(rng, 30, rate),
        future=_future(rng, horizon, rate),
        lead_time_days=30,
        moq=5,
        pack_size=5,
        horizon_days=horizon,
    )


def _moq_larger_than_need(rng: random.Random, index: int, seed: int) -> Scenario:
    rate = 1
    return _make_scenario(
        archetype="moq_larger_than_need",
        index=index,
        seed=seed,
        quantity=12 - index,
        reorder_level=10,
        history=_history(rng, 30, rate),
        future=_future(rng, HORIZON_DAYS, rate),
        moq=50,
        pack_size=10,
    )


def _budget_cap_binding(rng: random.Random, index: int, seed: int) -> Scenario:
    rate = 3 + index
    return _make_scenario(
        archetype="budget_cap_binding",
        index=index,
        seed=seed,
        quantity=8 - index,
        reorder_level=10,
        history=_history(rng, 30, rate),
        future=_future(rng, HORIZON_DAYS, rate),
        cost_price="25.00",
        budget_cap="100.00",
    )


def _open_po_covers_need(rng: random.Random, index: int, seed: int) -> Scenario:
    rate = 2
    return _make_scenario(
        archetype="open_po_covers_need",
        index=index,
        seed=seed,
        quantity=30 - index * 2,
        reorder_level=10,
        history=_history(rng, 30, rate),
        future=_future(rng, HORIZON_DAYS, rate),
        open_po_qty=200,
        moq=5,
        pack_size=5,
    )


def _inactive_product(rng: random.Random, index: int, seed: int) -> Scenario:
    rate = 4 + index
    return _make_scenario(
        archetype="inactive_product",
        index=index,
        seed=seed,
        quantity=2,
        reorder_level=10,
        is_active=False,
        history=_history(rng, 30, rate),
        future=_future(rng, HORIZON_DAYS, rate),
        moq=5,
        pack_size=5,
    )


def _zero_stock_live_demand(rng: random.Random, index: int, seed: int) -> Scenario:
    rate = 4 + index
    return _make_scenario(
        archetype="zero_stock_live_demand",
        index=index,
        seed=seed,
        quantity=0,
        reorder_level=10,
        history=_history(rng, 30, rate),
        future=_future(rng, HORIZON_DAYS, rate),
        moq=5,
        pack_size=5,
    )


def _edge_empty_history() -> Scenario:
    rng = random.Random(9001)
    return _make_scenario(
        archetype="edge_empty_history",
        index=0,
        seed=9001,
        quantity=0,
        reorder_level=5,
        history=[],
        future=_future(rng, HORIZON_DAYS, 2),
    )


def _edge_no_supplier() -> Scenario:
    rng = random.Random(9002)
    return _make_scenario(
        archetype="edge_no_supplier",
        index=0,
        seed=9002,
        quantity=3,
        reorder_level=8,
        supplier_id=None,
        history=_history(rng, 30, 2),
        future=_future(rng, HORIZON_DAYS, 2),
        lead_time_days=5,
    )


_BUILDERS: dict[str, Builder] = {
    "steady_demand": _steady_demand,
    "growing_demand": _growing_demand,
    "declining_demand": _declining_demand,
    "intermittent_demand": _intermittent_demand,
    "new_product_short_history": _new_product,
    "seasonal_spike_ahead": _seasonal_spike,
    "long_supplier_lead_time": _long_lead_time,
    "moq_larger_than_need": _moq_larger_than_need,
    "budget_cap_binding": _budget_cap_binding,
    "open_po_covers_need": _open_po_covers_need,
    "inactive_product": _inactive_product,
    "zero_stock_live_demand": _zero_stock_live_demand,
}

VARIANTS_PER_ARCHETYPE = 4


def build_scenarios() -> list[Scenario]:
    """Return exactly 50 deterministic scenarios: 12x4 archetypes plus 2 edges."""
    scenarios: list[Scenario] = []
    for archetype_index, archetype in enumerate(ARCHETYPES):
        builder = _BUILDERS[archetype]
        for variant in range(VARIANTS_PER_ARCHETYPE):
            seed = 1000 + archetype_index * 10 + variant
            scenarios.append(builder(random.Random(seed), variant, seed))
    scenarios.append(_edge_empty_history())
    scenarios.append(_edge_no_supplier())
    return scenarios


def scenarios_by_archetype() -> dict[str, list[Scenario]]:
    """Group every scenario by its archetype label."""
    grouped: dict[str, list[Scenario]] = {}
    for scenario in build_scenarios():
        grouped.setdefault(scenario.archetype, []).append(scenario)
    return grouped


__all__ = [
    "ARCHETYPES",
    "EDGE_ARCHETYPES",
    "HORIZON_DAYS",
    "build_scenarios",
    "scenarios_by_archetype",
]
