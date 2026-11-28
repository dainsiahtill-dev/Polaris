"""Carry shared host revision notices on the already-managed runtime JetStream."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from typing import Any

from nats.js.api import AckPolicy, ConsumerConfig, DeliverPolicy
from polaris.infrastructure.messaging.nats.client import get_default_client, get_default_client_snapshot
from polaris.infrastructure.messaging.nats.nats_types import JetStreamConstants
from polaris.kernelone.resource.shared_capacity import CapacityRealtimeBinding


class CapacityJetStreamTransport:
    def __init__(self) -> None:
        self._broker_identity: str | None = None

    def matches(self, broker_url: str) -> bool:
        observed = get_default_client_snapshot()
        info = observed.get("server_info") or {}
        current = info.get("cluster") or info.get("server_id")
        return bool(
            observed["is_connected"]
            and current
            and (self._broker_identity is None or self._broker_identity == current)
            and str(info.get("server_url") or "").rstrip("/") == broker_url.rstrip("/")
        )

    async def identity(self, binding: CapacityRealtimeBinding) -> str:
        if not self.matches(binding.broker_url):
            raise RuntimeError("capacity broker is not confirmed")
        client = await get_default_client()
        if client.jetstream is None:
            raise RuntimeError("capacity JetStream unavailable")
        stream = await client.jetstream.stream_info(JetStreamConstants.STREAM_NAME)
        server = client.get_server_info() or {}
        physical = server.get("cluster") or server.get("server_id")
        if not physical or not stream.created:
            raise RuntimeError("capacity stream identity unavailable")
        self._broker_identity = physical
        material = json.dumps([physical, stream.config.name, stream.created.isoformat()], separators=(",", ":")).encode(
            "utf-8"
        )
        return hashlib.sha256(material).hexdigest()

    @staticmethod
    def _subject(binding: CapacityRealtimeBinding) -> str:
        # Outside every workspace namespace; the WS endpoint will only relay
        # aggregates re-read by its bound workspace's engineering owner.
        return f"hp.runtime.host_capacity_{binding.scope_id}.internal.capacity"

    async def subscribe(self, binding: CapacityRealtimeBinding, consume: Callable[[int], Awaitable[None]]) -> Any:
        if not self.matches(binding.broker_url):
            raise RuntimeError("capacity broker binding unavailable")
        client = await get_default_client()
        js = client.jetstream
        if js is None:
            raise RuntimeError("capacity JetStream unavailable")

        async def receive(message: Any) -> None:
            try:
                value = json.loads(message.data.decode("utf-8"))
                if (
                    not isinstance(value, dict)
                    or set(value) != {"scope_id", "revision"}
                    or value["scope_id"] != binding.scope_id
                    or type(value["revision"]) is not int
                    or value["revision"] < 0
                ):
                    raise ValueError("invalid shared capacity revision")
            except (UnicodeError, ValueError):
                await message.term()
                return
            await consume(value["revision"])
            await message.ack()

        return await js.subscribe(
            self._subject(binding),
            stream=JetStreamConstants.STREAM_NAME,
            cb=receive,
            manual_ack=True,
            config=ConsumerConfig(deliver_policy=DeliverPolicy.LAST, ack_policy=AckPolicy.EXPLICIT, max_deliver=3),
        )

    async def publish(self, binding: CapacityRealtimeBinding, revision: int) -> None:
        if not self.matches(binding.broker_url):
            raise RuntimeError("capacity broker binding unavailable")
        client = await get_default_client()
        ok = await client.publish_js(
            stream=JetStreamConstants.STREAM_NAME,
            subject=self._subject(binding),
            payload={"scope_id": binding.scope_id, "revision": revision},
        )
        if not ok:
            raise RuntimeError("shared capacity JetStream did not acknowledge revision")
