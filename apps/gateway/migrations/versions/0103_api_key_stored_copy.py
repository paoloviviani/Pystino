"""An encrypted copy of an API key, for showing it again.

Revision ID: 0103
Revises: 0102
Create Date: 2026-12-31

Additive, one nullable column: ``api_keys.secret_encrypted``. It is filled only
with ``GATEWAY_SHOW_API_KEYS`` on, so existing keys have none and cannot be
shown. The downgrade drops the column and the copies with it; the keys keep
working, since only ``key_hash`` authenticates.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0103"
down_revision: str | None = "0102"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("api_keys", schema=None) as batch_op:
        batch_op.add_column(sa.Column("secret_encrypted", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("api_keys", schema=None) as batch_op:
        batch_op.drop_column("secret_encrypted")
