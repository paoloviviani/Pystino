"""Add ``models.reasoning_efforts``.

Revision ID: 0092
Revises: 0091
Create Date: 2026-12-10

The reasoning efforts an operator declares a model accepts. No upstream
advertises them (vLLM does not), and a client that offers a level the model
rejects gets a 400. Nullable JSON list: null is "unknown", which clients treat
as "offer what you always did".
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0092"
down_revision = "0091"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("models", sa.Column("reasoning_efforts", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("models") as batch:
        batch.drop_column("reasoning_efforts")
