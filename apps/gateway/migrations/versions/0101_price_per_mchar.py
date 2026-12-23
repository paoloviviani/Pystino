"""Text to speech: a price per million characters.

Revision ID: 0101
Revises: 0100
Create Date: 2026-12-23

Additive, one nullable column. ``model_prices.per_mchar`` is what most speech
providers charge by. Nullable, like ``per_minute``, because a zero would read as
"characters are free" rather than "this model is not priced by the character".
No usage column: the charge is in ``cost``, and nothing reports characters.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0101"
down_revision: str | None = "0100"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("model_prices", schema=None) as batch_op:
        batch_op.add_column(sa.Column("per_mchar", sa.Numeric(24, 12), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("model_prices", schema=None) as batch_op:
        batch_op.drop_column("per_mchar")
