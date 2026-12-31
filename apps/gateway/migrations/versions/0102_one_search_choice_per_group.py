"""A group with one granted search backend searches with it.

Revision ID: 0102
Revises: 0101
Create Date: 2026-12-31

Data only. Granting a search backend and choosing it for a group were two
steps, so groups were left granted one backend and set to none: their chats and
their requests that name no backend could not search. A group in exactly that
position, one usable search model granted and no default, gets it as its
default. A group granted several stays Off and keeps its grants: nobody chose
which one it should spend on, and this cannot choose for them.

"Usable" is what the gateway would serve: an active search model, not held by
an administrator, that is an alias or sits behind an active, unheld provider.
The downgrade does nothing: a default set here cannot be told apart from one an
administrator set.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "0102"
down_revision: str | None = "0101"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    groups = sa.table("groups", sa.column("id", sa.Uuid), sa.column("search_model_id", sa.Uuid))
    access = sa.table(
        "group_model_access", sa.column("group_id", sa.Uuid), sa.column("model_id", sa.Uuid)
    )
    models = sa.table(
        "models",
        sa.column("id", sa.Uuid),
        sa.column("provider_id", sa.Uuid),
        sa.column("owner_id", sa.Uuid),
        sa.column("kind", sa.String),
        sa.column("is_alias", sa.Boolean),
        sa.column("is_active", sa.Boolean),
        sa.column("admin_disabled", sa.Boolean),
    )
    providers = sa.table(
        "providers",
        sa.column("id", sa.Uuid),
        sa.column("is_active", sa.Boolean),
        sa.column("admin_disabled", sa.Boolean),
    )
    bind = op.get_bind()
    rows = bind.execute(
        sa.select(access.c.group_id, access.c.model_id)
        .select_from(
            access.join(groups, groups.c.id == access.c.group_id)
            .join(models, models.c.id == access.c.model_id)
            .outerjoin(providers, providers.c.id == models.c.provider_id)
        )
        .where(
            groups.c.search_model_id.is_(None),
            models.c.kind == "search",
            models.c.owner_id.is_(None),
            models.c.is_active.is_(True),
            models.c.admin_disabled.is_(False),
            sa.or_(
                models.c.is_alias.is_(True),
                sa.and_(providers.c.is_active.is_(True), providers.c.admin_disabled.is_(False)),
            ),
        )
    ).all()
    # Counted here rather than with HAVING and min(): PostgreSQL has no min()
    # over uuid before 17.
    granted: dict[Any, list[Any]] = {}
    for group_id, model_id in rows:
        granted.setdefault(group_id, []).append(model_id)
    for group_id, model_ids in granted.items():
        if len(model_ids) == 1:
            bind.execute(
                groups.update()
                .where(groups.c.id == group_id)
                .values(search_model_id=model_ids[0])
            )


def downgrade() -> None:
    """Nothing to undo: see the note above."""
