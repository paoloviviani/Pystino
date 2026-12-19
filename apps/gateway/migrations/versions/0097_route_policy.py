"""Route policy: error handling, attempt limit and circuit-breaker settings.

Revision ID: 0097
Revises: 0096
Create Date: 2026-12-19

``routing_settings`` is a single row of deployment-wide defaults; the new nullable
columns on ``models`` override them per alias (all five) or per served model
(``route_error_mode`` only). Null everywhere inherits, and the row's defaults are
today's behaviour (standard error handling, 3 attempts, the breaker at 3
failures, 30 s and 300 s), so nothing changes until an administrator edits one.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0097"
down_revision: str | None = "0096"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = (
    ("route_error_mode", sa.String(length=16)),
    ("route_max_attempts", sa.Integer()),
    ("route_breaker_failures", sa.Integer()),
    ("route_breaker_cooldown_seconds", sa.Integer()),
    ("route_breaker_first_byte_seconds", sa.Integer()),
)


def upgrade() -> None:
    op.create_table(
        "routing_settings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("error_mode", sa.String(length=16), nullable=False, server_default="standard"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default=sa.text("3")),
        sa.Column("breaker_failures", sa.Integer(), nullable=False, server_default=sa.text("3")),
        sa.Column(
            "breaker_cooldown_seconds", sa.Integer(), nullable=False, server_default=sa.text("30")
        ),
        sa.Column(
            "breaker_first_byte_seconds",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("300"),
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    with op.batch_alter_table("models", schema=None) as batch_op:
        for name, type_ in _COLUMNS:
            batch_op.add_column(sa.Column(name, type_, nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("models", schema=None) as batch_op:
        for name, _ in reversed(_COLUMNS):
            batch_op.drop_column(name)
    op.drop_table("routing_settings")
