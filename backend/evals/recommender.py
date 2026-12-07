"""The pluggable interface that every recommender implements."""

from typing import Protocol

from evals.types import Recommendation, Scenario


class Recommender(Protocol):
    """A batch-aware reorder recommender.

    The whole batch is handed over at once so an implementation can spread a
    shared budget across products instead of deciding each one in isolation.
    """

    def recommend(self, scenarios: list[Scenario]) -> list[Recommendation]:
        """Return one recommendation per product that should be reordered."""
        ...


__all__ = ["Recommender"]
