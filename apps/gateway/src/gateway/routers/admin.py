"""Administration: the catalogue, prices, group access, limits and users.

Every route here requires ``is_admin``. Until these existed the only ways to
change any of it were ``gateway seed``, the pricing importer, or SQL — which is
fine for a demo and not fine for an operator.

There is no HTML admin panel; the React console is the UI. That is a deliberate stop
short of Phase 2: the frontend owns presentation, and shipping a second UI here
would be a thing to migrate away from later.

Two rules the endpoints enforce rather than trust:

* **Prices are append-only.** There is no price edit, only a new effective-dated
  row, so the cost already recorded against past requests can never be rewritten.
* **Models are deactivated, never deleted.** Usage rows reference them, and
  ``ON DELETE SET NULL`` would silently turn historical spend into an
  unattributable row.

The routes live in one module per section (``admin_providers``,
``admin_models``, ``admin_groups``, ``admin_quotas``, ``admin_users``,
``admin_identity``, ``admin_reports``, ``admin_redaction``), with what several
of them share in ``admin_common``. This module assembles them, in the order the
routes were once declared in one file: the order is visible in the generated
OpenAPI document and decides which of two overlapping paths matches first.
"""

from __future__ import annotations

from fastapi import APIRouter

from gateway.routers import (
    admin_catalogue,
    admin_groups,
    admin_identity,
    admin_models,
    admin_providers,
    admin_quotas,
    admin_redaction,
    admin_reports,
    admin_users,
)
from gateway.routers.admin_common import ConflictError, NotFoundError

__all__ = ["ConflictError", "NotFoundError", "me_router", "router"]

_SECTIONS = (
    admin_providers,
    admin_catalogue,
    admin_models,
    admin_groups,
    admin_quotas,
    admin_users,
    admin_identity,
    admin_reports,
    admin_redaction,
)

router = APIRouter()
for _section in _SECTIONS:
    router.include_router(_section.router)

#: The same provider, model, catalogue and price operations for a member who holds
#: the bring-your-own-key capability, acting on their own rows (`gateway.byok`).
#: Each handler in `admin_providers` and `admin_models` that carries
#: `scope: CatalogueScopeDep` is registered on both routers, so there is one
#: implementation and the two cannot drift.
me_router = APIRouter()
me_router.include_router(admin_providers.me_router)
me_router.include_router(admin_models.me_router)
