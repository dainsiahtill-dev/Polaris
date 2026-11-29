"""QA cancellation is a linked role event, not the host event object."""

from __future__ import annotations

import asyncio

from polaris.cells.roles.runtime.public.engineering_service import link_role_cancellation


async def test_host_cancel_sets_the_linked_role_event() -> None:
    host = asyncio.Event()
    role, wait_host = link_role_cancellation(host)
    assert role is not host
    assert not role.is_set()
    waiter = asyncio.create_task(wait_host())
    await asyncio.sleep(0)
    assert not role.is_set()
    host.set()
    await waiter
    assert role.is_set()


async def test_already_cancelled_host_links_immediately() -> None:
    host = asyncio.Event()
    host.set()
    role, wait_host = link_role_cancellation(host)
    assert role.is_set()
    await wait_host()
    assert role.is_set()
