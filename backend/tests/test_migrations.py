from pathlib import Path

from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session

from alembic import command
from app.models import Category, MovementType, Product, StockMovement, Supplier

BACKEND_DIR = Path(__file__).resolve().parents[1]
ALEMBIC_INI = BACKEND_DIR / "alembic.ini"


def test_initial_migration_creates_full_schema(tmp_path: Path) -> None:
    db_path = tmp_path / "migration.db"
    url = f"sqlite:///{db_path.as_posix()}"

    config = Config(str(ALEMBIC_INI))
    config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "head")

    engine = create_engine(url)
    try:
        inspector = inspect(engine)
        assert set(inspector.get_table_names()) >= {
            "products",
            "categories",
            "suppliers",
            "stock_movements",
        }
        assert len(inspector.get_columns("products")) == 15

        # SQLAlchemy skips reflection of SQLite expression indexes, so read sqlite_master.
        with engine.connect() as connection:
            def index_sql(table: str) -> dict[str, str]:
                rows = connection.execute(
                    text(
                        "SELECT name, sql FROM sqlite_master "
                        "WHERE type='index' AND tbl_name=:table"
                    ),
                    {"table": table},
                ).all()
                return {name: sql or "" for name, sql in rows}

            products_indexes = index_sql("products")
            assert "ix_products_sku" in products_indexes
            assert "UNIQUE" in products_indexes["ix_products_sku"].upper()
            assert "ix_products_id" not in products_indexes
            assert "ix_products_category_id" in products_indexes
            assert "ix_products_supplier_id" in products_indexes
            assert "LOWER(" in products_indexes["uq_products_sku_lower"].upper()

            category_indexes = index_sql("categories")
            assert "UNIQUE" in category_indexes["ix_categories_name"].upper()
            assert "LOWER(" in category_indexes["uq_categories_name_lower"].upper()

            supplier_indexes = index_sql("suppliers")
            assert "UNIQUE" in supplier_indexes["ix_suppliers_name"].upper()
            assert "LOWER(" in supplier_indexes["uq_suppliers_name_lower"].upper()

        foreign_keys = {
            key["constrained_columns"][0]: key
            for key in inspector.get_foreign_keys("products")
        }
        assert foreign_keys["category_id"]["referred_table"] == "categories"
        assert foreign_keys["category_id"]["options"]["ondelete"] == "SET NULL"
        assert foreign_keys["supplier_id"]["referred_table"] == "suppliers"
        assert foreign_keys["supplier_id"]["options"]["ondelete"] == "SET NULL"

        movement_columns = inspector.get_columns("stock_movements")
        assert [column["name"] for column in movement_columns] == [
            "id",
            "product_id",
            "movement_type",
            "quantity",
            "quantity_change",
            "stock_after",
            "note",
            "created_at",
        ]
        movement_indexes = {
            index["name"] for index in inspector.get_indexes("stock_movements")
        }
        assert {
            "ix_stock_movements_product_id",
            "ix_stock_movements_movement_type",
            "ix_stock_movements_created_at",
        } <= movement_indexes
        movement_fks = inspector.get_foreign_keys("stock_movements")
        assert len(movement_fks) == 1
        assert movement_fks[0]["referred_table"] == "products"
        assert movement_fks[0]["constrained_columns"] == ["product_id"]
        assert movement_fks[0]["options"]["ondelete"] == "RESTRICT"

        with Session(engine) as db:
            category = Category(name="Tools")
            supplier = Supplier(name="Acme")
            db.add_all([category, supplier])
            db.flush()
            product = Product(
                sku="MIG-1",
                name="Referenced product",
                category=category,
                supplier=supplier,
            )
            db.add(product)
            db.commit()
            stored = db.get(Product, product.id)
            assert stored is not None
            assert stored.category.name == "Tools"
            assert stored.supplier.name == "Acme"

            movement = StockMovement(
                product=stored,
                movement_type=MovementType.IN,
                quantity=7,
                quantity_change=7,
                stock_after=7,
                note="opening delivery",
            )
            db.add(movement)
            db.commit()
            assert db.get(StockMovement, movement.id).movement_type == MovementType.IN
    finally:
        engine.dispose()


def test_reorder_terms_migration_up_down_up_with_existing_data(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "roundtrip.db"
    url = f"sqlite:///{db_path.as_posix()}"

    config = Config(str(ALEMBIC_INI))
    config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    config.set_main_option("sqlalchemy.url", url)

    command.upgrade(config, "head")

    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(
                text("INSERT INTO suppliers (name) VALUES ('Existing Supplier')")
            )
            connection.execute(
                text(
                    "INSERT INTO products "
                    "(sku, name, cost_price, sell_price, quantity, reorder_level, is_active) "
                    "VALUES ('EXIST-1', 'Existing Product', 0, 0, 4, 2, 1)"
                )
            )

        command.downgrade(config, "-1")
        downgraded = inspect(engine)
        assert "moq" not in {
            column["name"] for column in downgraded.get_columns("products")
        }
        assert "pack_size" not in {
            column["name"] for column in downgraded.get_columns("products")
        }
        assert "lead_time_days" not in {
            column["name"] for column in downgraded.get_columns("suppliers")
        }

        def expression_indexes() -> set[str]:
            with engine.connect() as connection:
                rows = connection.execute(
                    text(
                        "SELECT name FROM sqlite_master "
                        "WHERE type='index' AND name IN "
                        "('uq_products_sku_lower', 'uq_suppliers_name_lower')"
                    )
                )
                return {row[0] for row in rows}

        assert expression_indexes() == {
            "uq_products_sku_lower",
            "uq_suppliers_name_lower",
        }

        command.upgrade(config, "head")

        assert expression_indexes() == {
            "uq_products_sku_lower",
            "uq_suppliers_name_lower",
        }

        with engine.connect() as connection:
            product = connection.execute(
                text("SELECT moq, pack_size FROM products WHERE sku = 'EXIST-1'")
            ).one()
            supplier_lead_time = connection.execute(
                text(
                    "SELECT lead_time_days FROM suppliers "
                    "WHERE name = 'Existing Supplier'"
                )
            ).scalar_one()

        assert tuple(product) == (1, 1)
        assert supplier_lead_time == 7
    finally:
        engine.dispose()
