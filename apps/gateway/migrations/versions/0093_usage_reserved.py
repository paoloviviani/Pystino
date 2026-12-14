"""Record what admission reserved on each usage row.

Revision ID: 0093
Revises: 0092
Create Date: 2026-12-14

The quota counter includes the worst-case amount a running request has
reserved; the ledger cannot, because an ``in_progress`` row has no usage yet.
Recording the reservation on the row makes "reserved by running requests" an
exact sum instead of a counter-minus-ledger guess that also contains drift, and
gives the stale-row sweep what it must hand back. ``estimated_prompt_tokens``
lets a request that never reported usage be estimated from its row alone.

All four are nullable: rows from before this migration, and requests that
reserved nothing, carry null, which every reader treats as "unknown".
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0093"
down_revision = "0092"
branch_labels = None
depends_on = None

_COLUMNS = (
    ("reserved_tokens", sa.Integer()),
    ("reserved_cost", sa.Numeric(24, 12)),
    ("reserved_own_searches", sa.Integer()),
    ("estimated_prompt_tokens", sa.Integer()),
)


def upgrade() -> None:
    for name, kind in _COLUMNS:
        op.add_column("usage_records", sa.Column(name, kind, nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("usage_records") as batch:
        for name, _ in _COLUMNS:
            batch.drop_column(name)
