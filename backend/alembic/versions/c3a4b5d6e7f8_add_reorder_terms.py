"""add supplier lead time and product order terms

Revision ID: c3a4b5d6e7f8
Revises: b2c3d4e5f6a7
Create Date: 2026-12-07 23:45:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c3a4b5d6e7f8"
down_revision: str | None = "b2c3d4e5f6a7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "suppliers",
        sa.Column(
            "lead_time_days",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("7"),
        ),
    )
    op.add_column(
        "products",
        sa.Column(
            "moq",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
    )
    op.add_column(
        "products",
        sa.Column(
            "pack_size",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
    )


def downgrade() -> None:
    op.drop_column("products", "pack_size")
    op.drop_column("products", "moq")
    op.drop_column("suppliers", "lead_time_days")
