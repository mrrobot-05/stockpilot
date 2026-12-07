"""Honest, rule-based baselines for the evaluation harness."""

from evals.types import Recommendation, Scenario


class ZeroRecommender:
    """Never recommends anything: a known-worst control for the scorer."""

    def recommend(self, scenarios: list[Scenario]) -> list[Recommendation]:
        """Return no recommendations at all."""
        return []


class NaiveReorderRecommender:
    """The v1 rule: top stock back up to the reorder level when it dips.

    ``quantity <= reorder_level`` mirrors the app's low_stock OR out_of_stock
    behaviour, so zero stock is flagged too. It deliberately ignores lead time,
    MOQ, pack size, budget and open purchase orders. That ignorance is exactly
    what the harness measures.
    """

    def recommend(self, scenarios: list[Scenario]) -> list[Recommendation]:
        """Flag active products at or below their reorder level."""
        recommendations: list[Recommendation] = []
        for scenario in scenarios:
            product = scenario.product
            if not product.is_active:
                continue
            if product.quantity <= product.reorder_level:
                quantity = max(product.reorder_level - product.quantity, 1)
                recommendations.append(
                    Recommendation(
                        sku=product.sku,
                        quantity=quantity,
                        supplier_id=product.supplier_id,
                        order_by_day=0,
                        reason="stock at or below reorder level",
                    )
                )
        return recommendations


__all__ = ["NaiveReorderRecommender", "ZeroRecommender"]
