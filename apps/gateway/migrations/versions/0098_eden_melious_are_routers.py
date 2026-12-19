"""Eden AI and Melious providers are routers.

Revision ID: 0098
Revises: 0097
Create Date: 2026-12-19

Both choose the serving endpoint per request, which is what ``kind = router``
records, but their plugins did not say so and every row created from them was
stored as ``provider``. Only rows still marked ``provider`` are changed; a row an
administrator set to something else is left alone. The downgrade puts the same
rows back, which is exact for every row this upgrade touched.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0098"
down_revision: str | None = "0097"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PLUGINS = ("edenai", "melious")


def _set_kind(old: str, new: str) -> None:
    providers = sa.table("providers", sa.column("plugin", sa.String), sa.column("kind", sa.String))
    op.execute(
        providers.update()
        .where(providers.c.plugin.in_(_PLUGINS), providers.c.kind == old)
        .values(kind=new)
    )


def upgrade() -> None:
    _set_kind("provider", "router")


def downgrade() -> None:
    _set_kind("router", "provider")
