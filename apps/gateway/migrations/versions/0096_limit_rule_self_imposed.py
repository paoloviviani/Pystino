"""Add ``limit_rules.self_imposed`` (ADR 0148).

Revision ID: 0096
Revises: 0095
Create Date: 2026-12-18

A quota a user set on themselves or on one of their own API keys. The engine
treats it like any other rule; the flag only says who may edit it. It joins the
identity index, so a user's own rule and an administrator's rule of the same
metric and window do not collide.

The downgrade refuses while a self-imposed rule exists: dropping the column would
turn each into a rule an administrator made, which the user could no longer remove.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0096"
down_revision = "0095"
branch_labels = None
depends_on = None

_INDEX = "uq_limit_rules_identity"
_NIL = "'00000000-0000-0000-0000-000000000000'"


def _create_identity_index(*, with_self: bool) -> None:
    columns: list[object] = [
        "scope",
        sa.text(f"coalesce(scope_id, {_NIL})"),
        "metric",
        sa.text("coalesce(window_seconds, -1)"),
        sa.text("coalesce(period, '')"),
        "applies_to",
        "overrides_each_user",
        sa.text(f"coalesce(provider_id, {_NIL})"),
        sa.text(f"coalesce(model_id, {_NIL})"),
    ]
    if with_self:
        columns.append("self_imposed")
    op.create_index(_INDEX, "limit_rules", columns, unique=True)


def upgrade() -> None:
    op.drop_index(_INDEX, table_name="limit_rules")
    with op.batch_alter_table("limit_rules", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "self_imposed", sa.Boolean(), nullable=False, server_default=sa.text("false")
            )
        )
    _create_identity_index(with_self=True)


def downgrade() -> None:
    bind = op.get_bind()
    count = bind.execute(
        sa.text("SELECT count(*) FROM limit_rules WHERE self_imposed")
    ).scalar_one()
    if count:
        raise RuntimeError(
            f"{count} self-imposed quota(s) exist; delete them before downgrading, since the "
            "older schema would make each an administrator's rule the user cannot remove"
        )
    op.drop_index(_INDEX, table_name="limit_rules")
    with op.batch_alter_table("limit_rules", schema=None) as batch_op:
        batch_op.drop_column("self_imposed")
    _create_identity_index(with_self=False)
