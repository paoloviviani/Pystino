"""A group's search choice and its grants, changed by two requests at once.

PostgreSQL only: SQLite has no row locks, so ``FOR UPDATE`` is a no-op there.
Each test holds the group's row from a third session, lets the requests queue
behind it, and only then lets go, so the overlap does not depend on timing luck.
The administrator is a member of the group on purpose: their own request has
the group loaded before it takes the lock.
"""

from __future__ import annotations

import asyncio
import os

import httpx
import pytest
from conftest import Seeded
from gateway.models import Group, ModelDef
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_oidc_policy import admin_session as admin_session
from test_search_surface import add_backend
from test_unified_search import choose, search_state, set_policy

pytestmark = pytest.mark.skipif(
    not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL is not set"
)

#: Long enough for a request to reach the lock it queues on.
SETTLE = 0.5


async def lock_group(session: AsyncSession, seeded: Seeded) -> Group:
    return (
        await session.execute(select(Group).where(Group.id == seeded.group.id).with_for_update())
    ).scalar_one()


async def test_two_overlapping_choices_leave_one_grant(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    admin_session: dict[str, str],
) -> None:
    linkup = await add_backend(session, seeded, granted=False)
    jina = await add_backend(session, seeded, plugin="jina", granted=False)

    async with session_factory() as blocker:
        await lock_group(blocker, seeded)
        first = asyncio.create_task(choose(client, seeded, linkup, admin_session))
        await asyncio.sleep(SETTLE)
        second = asyncio.create_task(choose(client, seeded, jina, admin_session))
        await asyncio.sleep(SETTLE)
        assert not first.done() and not second.done()
        await blocker.commit()
    responses = await asyncio.gather(first, second)

    assert [r.status_code for r in responses] == [204, 204], [r.text for r in responses]
    default, granted = await search_state(session_factory, seeded)
    assert default in {"linkup", "jina"}
    assert granted == {default}


async def test_a_revoke_waits_for_the_choice_in_flight(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    admin_session: dict[str, str],
) -> None:
    """The group already holds jina, and is about to search with it: revoking
    it now must see that, not the choice from before."""
    linkup = await add_backend(session, seeded)
    jina = await add_backend(session, seeded, plugin="jina")
    await set_policy(session, seeded.group.id, linkup)

    async with session_factory() as blocker:
        group = await lock_group(blocker, seeded)
        chosen = await blocker.get(ModelDef, jina.id)
        assert chosen is not None
        group.search_model_id = chosen.id
        await blocker.flush()
        revoke = asyncio.create_task(
            client.delete(
                f"/api/admin/groups/{seeded.group.id}/models/{jina.id}", headers=admin_session
            )
        )
        await asyncio.sleep(SETTLE)
        await blocker.commit()
    response = await revoke

    assert response.status_code == 409, response.text
    assert await search_state(session_factory, seeded) == ("jina", {"linkup", "jina"})


async def test_a_choice_sees_what_changed_while_it_waited(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    admin_session: dict[str, str],
) -> None:
    """The group's choice changes after the request has loaded the group and
    before it gets the lock: the grant it replaces is the new one."""
    linkup = await add_backend(session, seeded)
    jina = await add_backend(session, seeded, plugin="jina", granted=False)

    async with session_factory() as blocker:
        group = await lock_group(blocker, seeded)
        task = asyncio.create_task(choose(client, seeded, jina, admin_session))
        await asyncio.sleep(SETTLE)
        group.search_model_id = linkup.id
        await blocker.commit()
    response = await task

    assert response.status_code == 204, response.text
    assert await search_state(session_factory, seeded) == ("jina", {"jina"})
