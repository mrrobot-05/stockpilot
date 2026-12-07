from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.models import Product, Supplier
from scripts import seed as seed_module


def test_seed_refreshes_only_its_own_terms_and_is_idempotent(
    tmp_path: Path, monkeypatch
) -> None:
    engine = create_engine(f"sqlite:///{(tmp_path / 'seed.db').as_posix()}")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)
    monkeypatch.setattr(seed_module, "SessionLocal", session_factory)

    with session_factory() as db:
        db.add_all(
            [
                Supplier(name="Acme Supply", lead_time_days=7),
                Supplier(name="User Supplier", lead_time_days=11),
                Product(sku="WIRELESS-MOUSE", name="Mouse", moq=1, pack_size=1),
                Product(sku="USER-1", name="User Widget", moq=3, pack_size=7),
            ]
        )
        db.commit()

    def snapshot() -> tuple[dict[str, int], dict[str, tuple[int, int]]]:
        with session_factory() as db:
            suppliers = {
                row.name: row.lead_time_days for row in db.scalars(select(Supplier))
            }
            products = {
                row.sku: (row.moq, row.pack_size) for row in db.scalars(select(Product))
            }
        return suppliers, products

    seed_module.seed()
    suppliers, products = snapshot()
    assert suppliers == {"Acme Supply": 3, "User Supplier": 11}
    assert products == {"WIRELESS-MOUSE": (6, 5), "USER-1": (3, 7)}

    seed_module.seed()
    assert snapshot() == (suppliers, products)
