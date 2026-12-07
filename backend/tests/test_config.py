import pytest
from pydantic import ValidationError

from app.core.config import Settings


def test_reorder_budget_default() -> None:
    assert Settings(_env_file=None).reorder_budget_usd == 1000.0


def test_reorder_budget_override_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REORDER_BUDGET_USD", "250.5")

    assert Settings(_env_file=None).reorder_budget_usd == 250.5


@pytest.mark.parametrize("value", [0, -1])
def test_reorder_budget_must_be_positive(value: float) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, reorder_budget_usd=value)
