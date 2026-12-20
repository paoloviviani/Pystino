"""The error mode is set on aliases only.

Revision ID: 0099
Revises: 0098
Create Date: 2026-12-20

Aliases and served models are rows of the same ``models`` table, so the column
``route_error_mode`` stays: aliases use it. What goes is the model-level setting,
so every row that is not an alias has its value cleared and the gateway no longer
reads it. The downgrade does nothing: the cleared values are not restored, which
is acceptable because the setting they belonged to no longer exists.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0099"
down_revision: str | None = "0098"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    models = sa.table(
        "models",
        sa.column("is_alias", sa.Boolean),
        sa.column("route_error_mode", sa.String),
    )
    op.execute(
        models.update()
        .where(models.c.is_alias.is_(False), models.c.route_error_mode.is_not(None))
        .values(route_error_mode=None)
    )


def downgrade() -> None:
    """Nothing to undo: the cleared values are not restored."""
