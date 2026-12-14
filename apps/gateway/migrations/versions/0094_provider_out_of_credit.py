"""Add ``providers.out_of_credit_at``, ``credit_probe_at`` and ``credit_notified_at``.

Revision ID: 0094
Revises: 0093
Create Date: 2026-12-14

An upstream that answers a billing refusal ("Insufficient Balance", 402,
"insufficient_quota") has no credit left for this deployment. The gateway marks
the provider, skips it as an alias target except for a periodic probe, shows it
in the console and tells the administrators once. Nullable timestamps: null is
"has credit", which is every existing row.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0094"
down_revision = "0093"
branch_labels = None
depends_on = None

_COLUMNS = ("out_of_credit_at", "credit_probe_at", "credit_notified_at")


def upgrade() -> None:
    for name in _COLUMNS:
        op.add_column("providers", sa.Column(name, sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("providers") as batch:
        for name in _COLUMNS:
            batch.drop_column(name)
