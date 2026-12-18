"""Add ``usage_records.provider_request_id``.

Revision ID: 0095
Revises: 0094
Create Date: 2026-12-18

The provider's own id for each call (the response ``id``, or a response header
where the body has none), stored so a ledger row can later be matched to the
provider's bill or logs. First step of spend reconciliation (P52). Nullable:
null is "the provider sent none", and every existing row.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0095"
down_revision = "0094"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "usage_records", sa.Column("provider_request_id", sa.String(length=255), nullable=True)
    )


def downgrade() -> None:
    with op.batch_alter_table("usage_records") as batch:
        batch.drop_column("provider_request_id")
