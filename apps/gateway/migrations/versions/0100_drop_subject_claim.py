"""Identity providers lose the unused subject claim.

Revision ID: 0100
Revises: 0099
Create Date: 2026-12-23

``subject_claim`` came with 0044. Nothing reads it, since users are matched by
``sub``, and nothing can set it any more: a value left by the old edit route had no
effect. The downgrade adds the column back with its old default.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0100"
down_revision: str | None = "0099"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("identity_providers") as batch:
        batch.drop_column("subject_claim")


def downgrade() -> None:
    with op.batch_alter_table("identity_providers") as batch:
        batch.add_column(
            sa.Column("subject_claim", sa.String(64), nullable=False, server_default="sub")
        )
