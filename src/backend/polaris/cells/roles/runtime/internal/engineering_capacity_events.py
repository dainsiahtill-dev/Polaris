"""Event-driven projection of a host-authorized shared resource scope into one workspace."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from polaris.kernelone.resource.shared_capacity import CapacityProjection, CapacityRealtimeBinding

logger = logging.getLogger(__name__)
Publisher = Callable[[dict[str, Any]], Awaitable[bool]]


class CapacitySubscription(Protocol):
    async def unsubscribe(self) -> None: ...


class CapacityTransport(Protocol):
    async def identity(self, binding: CapacityRealtimeBinding) -> str: ...
    def matches(self, broker_url: str) -> bool: ...
    async def subscribe(
        self, binding: CapacityRealtimeBinding, consume: Callable[[int], Awaitable[None]]
    ) -> CapacitySubscription: ...
    async def publish(self, binding: CapacityRealtimeBinding, revision: int) -> None: ...


class CapacityEvents:
    def __init__(self, transport: CapacityTransport) -> None:
        self.transport = transport
        self.error: str | None = None
        self._binding: CapacityRealtimeBinding | None = None
        self._subscription: CapacitySubscription | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._workspace = ""
        self._publisher: Publisher | None = None
        self._observe: Callable[[], CapacityProjection] | None = None
        self._aggregate: Callable[[CapacityProjection], dict[str, Any]] | None = None
        self._last_forwarded = -1
        self._last_announced = -1
        self._announcer: asyncio.Task[None] | None = None
        self._pending_change = False
        self._forward_lock = asyncio.Lock()
        self._announce_lock = asyncio.Lock()

    def active(self, binding: CapacityRealtimeBinding | None) -> bool:
        return bool(
            binding
            and binding == self._binding
            and self._subscription
            and not self.error
            and self.transport.matches(binding.broker_url)
        )

    async def start(
        self,
        workspace: str,
        publisher: Publisher | None,
        observe: Callable[[], CapacityProjection],
        aggregate: Callable[[CapacityProjection], dict[str, Any]],
        pin: Callable[[CapacityRealtimeBinding, str], bool],
    ) -> None:
        if publisher is None or self._subscription is not None:
            return
        try:
            current = await asyncio.to_thread(observe)
            binding = current.realtime
            if not binding or not self.transport.matches(binding.broker_url):
                return
            broker = await self.transport.identity(binding)
            if not await asyncio.to_thread(pin, binding, broker):
                self.error = "shared_broker_identity_mismatch"
                return
            self._binding, self._workspace, self._publisher = binding, workspace, publisher
            self._observe, self._aggregate = observe, aggregate
            self._loop = asyncio.get_running_loop()
            self._subscription = await self.transport.subscribe(binding, self._forward)
            self.error = None
            await self._announce()
            await self._forward(current.revision)
        except Exception as exc:  # noqa: BLE001 - independent direct runs keep their host authority.
            self._failed(exc)

    def _failed(self, exc: Exception) -> None:
        self.error = type(exc).__name__
        logger.warning("Shared capacity live projection unavailable: %s", self.error)

    def changed(self) -> None:
        if self._loop is None or self._loop.is_closed() or self._subscription is None:
            return
        self._loop.call_soon_threadsafe(self._schedule)

    def _schedule(self) -> None:
        if self._subscription is None:
            return
        self._pending_change = True
        if self._announcer is None or self._announcer.done():
            self._announcer = asyncio.create_task(self._drain_changes(), name="engineering-capacity-invalidation")

    async def _drain_changes(self) -> None:
        while self._pending_change:
            self._pending_change = False
            await self._announce()

    async def _announce(self) -> None:
        async with self._announce_lock:
            try:
                if self._observe is None:
                    return
                snapshot = await asyncio.to_thread(self._observe)
                binding = snapshot.realtime
                if binding is None or binding != self._binding or not self.transport.matches(binding.broker_url):
                    return
                if snapshot.revision <= self._last_announced:
                    return
                await self.transport.publish(binding, snapshot.revision)
                self._last_announced = snapshot.revision
                self.error = None
            except Exception as exc:  # noqa: BLE001 - the durable quotas committed independently of broker delivery.
                self._failed(exc)

    async def _forward(self, revision: int) -> None:
        async with self._forward_lock:
            if self._subscription is None or not self._observe or not self._aggregate or not self._publisher:
                return
            current = await asyncio.to_thread(self._observe)
            binding = current.realtime
            if not binding or binding != self._binding or not self.transport.matches(binding.broker_url):
                return
            if revision > current.revision or current.revision <= self._last_forwarded:
                return
            self.error = None
            capacity = self._aggregate(current)
            payload = {
                "workspace": self._workspace,
                "scope_id": binding.scope_id,
                "revision": current.revision,
                "capacity": capacity,
            }
            try:
                if not await self._publisher(
                    {
                        "workspace": self._workspace,
                        "created_at": time.time(),
                        "kind": "capacity.changed",
                        "payload": payload,
                    }
                ):
                    raise RuntimeError("workspace publisher did not acknowledge capacity")
            except Exception as exc:
                self._failed(exc)
                raise
            self._last_forwarded = current.revision

    async def close(self) -> None:
        self._loop = None
        if self._announcer is not None:
            await self._announcer
        sub, self._subscription = self._subscription, None
        if sub is not None:
            await sub.unsubscribe()
