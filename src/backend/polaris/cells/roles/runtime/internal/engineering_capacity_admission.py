"""Reconcile shared host capacity with the existing project owner and its committed facts."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Literal

from polaris.cells.roles.runtime.internal.engineering_capacity_events import (
    CapacityEvents,
    CapacityTransport,
    Publisher,
)
from polaris.kernelone.db import KernelSQLiteAdapterPort
from polaris.kernelone.resource.shared_capacity import (
    CapacityConflictError,
    CapacityLease,
    CapacityPolicyError,
    CapacityProjection,
    LeaseIdentity,
    SharedCapacityStore,
)

Apply = Callable[[], dict[str, Any]]
Observe = Callable[[], str | None]
_TERMINAL = {"submitted", "accepted", "rejected", "released"}


class EngineeringCapacityAdmission:
    """Reserve before project commit; settle from its readback under the owner's workspace lock."""

    def __init__(
        self,
        store: SharedCapacityStore | Callable[[], SharedCapacityStore],
        *,
        transport: CapacityTransport | None = None,
    ) -> None:
        self._events = CapacityEvents(transport) if transport is not None else None
        self._store = store
        self._initialization = threading.Lock()
        self._pending: ContextVar[list[Callable[[], None]] | None] = ContextVar(
            "engineering_capacity_events", default=None
        )

    @classmethod
    def from_host(
        cls, root: Path, *, sqlite_adapter: KernelSQLiteAdapterPort, transport: CapacityTransport | None = None
    ) -> EngineeringCapacityAdmission:
        # Configuration is frozen at process composition; absence/corruption of
        # a resource ledger must not keep unrelated direct work from starting.
        return cls(lambda: SharedCapacityStore(root, sqlite_adapter=sqlite_adapter), transport=transport)

    def _resources(self) -> SharedCapacityStore:
        with self._initialization:
            if callable(self._store):
                self._store = self._store()
            return self._store

    @property
    def realtime_error(self) -> str | None:
        return self._events.error if self._events else None

    async def start_realtime(self, *, workspace: Path, publisher: Publisher | None) -> None:
        if self._events:
            await self._events.start(
                str(workspace),
                publisher,
                lambda: self._resources().projection(workspace, ()),
                self._aggregate,
                lambda binding, stream: self._resources().bind_realtime_stream(binding, stream),
            )

    async def close_realtime(self) -> None:
        if self._events:
            await self._events.close()

    def _notify_resources(self) -> None:
        if self._events:
            self._events.changed()

    def defer(self, callback: Callable[[], None]) -> bool:
        pending = self._pending.get()
        if pending is None:
            return False
        pending.append(callback)
        return True

    @contextmanager
    def _settlement(self) -> Iterator[None]:
        pending: list[Callable[[], None]] = []
        token = self._pending.set(pending)
        try:
            yield
        finally:
            self._pending.reset(token)
            self._notify_resources()
            for notify in pending:
                notify()

    @staticmethod
    def _prefix(plan_sha256: str) -> str:
        if not re.fullmatch(r"[0-9a-f]{64}", plan_sha256):
            raise ValueError("invalid engineering capacity plan digest")
        return f"work-plan:{plan_sha256}:"

    def _bound(
        self, store: SharedCapacityStore, workspace: Path, plan_sha256: str, attempt_id: str
    ) -> CapacityLease | None:
        prefix = self._prefix(plan_sha256)
        lease = store.lookup_attempt(workspace, attempt_id)
        if lease and not lease.identity.request_key.startswith(prefix):
            raise CapacityConflictError("attempt is reserved for a different engineering plan")
        return lease

    def _identity(
        self, workspace: Path, plan_sha256: str, task_id: str, agent_id: str, attempt_id: str
    ) -> LeaseIdentity:
        body = json.dumps([task_id, agent_id, attempt_id], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return LeaseIdentity(workspace, attempt_id, self._prefix(plan_sha256) + hashlib.sha256(body).hexdigest())

    @staticmethod
    def _note(lease: CapacityLease, status: str) -> str:
        return f"engineering:{lease.identity.request_key}:{status}"

    def _observe(self, store: SharedCapacityStore, lease: CapacityLease, observe: Observe) -> str | None:
        try:
            return observe()
        except Exception:
            # No readback can establish whether the project effect committed.
            if lease.state != "released":
                store.mark_unknown(lease.identity, evidence_ref=self._note(lease, "unreadable-project-state"))
            raise

    def claim(
        self,
        apply: Callable[[str, int], dict[str, Any]],
        observe: Observe,
        *,
        workspace: Path,
        plan_sha256: str,
        task_id: str,
        agent_id: str,
        pool_id: str,
        attempt_id: str,
        exclusive_worker: str | Path | None = None,
    ) -> dict[str, Any]:
        store = self._resources()
        key = self._identity(workspace, plan_sha256, task_id, agent_id, attempt_id)
        with self._settlement():
            # The lease identity includes the task and agent even if an earlier
            # process died before the project transaction could record them.
            if store.lookup_attempt(workspace, attempt_id) is None and observe() is not None:
                # The project lock makes this read stable until the local
                # replay. Existing operator records never obtain a host lease.
                return apply(pool_id, 1)
            lease = store.reserve(pool_id, key, exclusive_worker=exclusive_worker)
            if lease.state in {"released", "unknown"} and observe() is None:
                raise CapacityConflictError("a terminal or uncertain reservation cannot start a new project effect")
            try:
                result = apply(lease.pool_id, lease.limit_at_reservation)
            except Exception as failure:
                try:
                    status = self._observe(store, lease, observe)
                except Exception as reconciliation_failure:
                    raise failure from reconciliation_failure
                if status is None:
                    store.release_reservation(key, evidence_ref=self._note(lease, "claim-no-project-effect"))
                elif status in _TERMINAL:
                    store.release_reservation(key, evidence_ref=self._note(lease, status))
                raise
            # An idempotent project replay can expose a committed submission
            # whose process died before releasing its purely reserved slot.
            status = self._observe(store, lease, observe)
            if status is None:
                store.mark_unknown(key, evidence_ref=self._note(lease, "missing-claim-after-success"))
                raise CapacityConflictError("project did not record the successful capacity claim")
            if status in _TERMINAL:
                store.release_reservation(key, evidence_ref=self._note(lease, status))
            return result

    def _finish(
        self, apply: Apply, observe: Observe, *, workspace: Path, plan_sha256: str, attempt_id: str, operation: str
    ) -> dict[str, Any]:
        store = self._resources()
        lease = self._bound(store, workspace, plan_sha256, attempt_id)
        if lease is None:
            # Existing attempts keep their operator-only provenance. No
            # physical slot can be retroactively assigned by a late submission.
            return apply()
        if operation in {"no_effect", "release_unknown"} and lease.state in {"occupied", "unknown"}:
            raise CapacityConflictError(
                "host physical reconciliation is required before releasing this shared capacity lease"
            )
        with self._settlement():
            try:
                return apply()
            finally:
                status = self._observe(store, lease, observe)
                if status in _TERMINAL or (status is None and operation == "no_effect"):
                    store.release_reservation(
                        lease.identity, evidence_ref=self._note(lease, status or "no-project-effect")
                    )
                elif status == "unknown" and lease.state != "released":
                    store.mark_unknown(lease.identity, evidence_ref=self._note(lease, status))

    def submit(
        self, apply: Apply, observe: Observe, *, workspace: Path, plan_sha256: str, attempt_id: str
    ) -> dict[str, Any]:
        return self._finish(
            apply, observe, workspace=workspace, plan_sha256=plan_sha256, attempt_id=attempt_id, operation="submit"
        )

    def reconcile(
        self,
        apply: Apply,
        observe: Observe,
        *,
        workspace: Path,
        plan_sha256: str,
        attempt_id: str,
        observation: Literal["no_effect", "unknown", "release_unknown"],
    ) -> dict[str, Any]:
        return self._finish(
            apply, observe, workspace=workspace, plan_sha256=plan_sha256, attempt_id=attempt_id, operation=observation
        )

    def worker_lease(self, *, workspace: Path, plan_sha256: str, attempt_id: str) -> CapacityLease | None:
        return self._bound(self._resources(), workspace, plan_sha256, attempt_id)

    def bind_worker(
        self, *, workspace: Path, plan_sha256: str, attempt_id: str, worker_workspace: Path
    ) -> CapacityLease:
        store = self._resources()
        lease = self._bound(store, workspace, plan_sha256, attempt_id)
        if lease is None:
            raise CapacityConflictError("worker has no authenticated host lease")
        bound = store.bind_worker(lease.identity, worker_workspace)
        self._notify_resources()
        return bound

    def _worker(
        self, action: str, workspace: Path, plan_sha256: str, attempt_id: str, evidence_ref: str
    ) -> CapacityLease:
        store = self._resources()
        lease = self._bound(store, workspace, plan_sha256, attempt_id)
        if lease is None:
            raise CapacityConflictError("physical worker lacks a host capacity lease")
        transition = {"occupy": store.occupy, "unknown": store.mark_unknown, "release": store.release}[action]
        result = transition(lease.identity, evidence_ref=evidence_ref)
        self._notify_resources()
        return result

    def occupy_worker(self, *, workspace: Path, plan_sha256: str, attempt_id: str, evidence_ref: str) -> CapacityLease:
        return self._worker("occupy", workspace, plan_sha256, attempt_id, evidence_ref)

    def unknown_worker(self, *, workspace: Path, plan_sha256: str, attempt_id: str, evidence_ref: str) -> CapacityLease:
        return self._worker("unknown", workspace, plan_sha256, attempt_id, evidence_ref)

    def release_worker(self, *, workspace: Path, plan_sha256: str, attempt_id: str, evidence_ref: str) -> CapacityLease:
        return self._worker("release", workspace, plan_sha256, attempt_id, evidence_ref)

    def _aggregate(self, observation: CapacityProjection | None) -> dict[str, Any]:
        result: dict[str, Any] = {
            "scope": "host_shared_pool",
            "observation_mode": "snapshot",
            "observed_at": time.time(),
            "subscription_limit": None,
            "platform_limit": None,
            "reserved": None,
            "occupied": None,
            "unknown_holds": None,
            "dispatchable": None,
            "pools": [],
        }
        if observation is None:
            return result
        pools = observation.pools
        result["revision"] = observation.revision
        if observation.realtime:
            result["scope_id"] = observation.realtime.scope_id
            if self._events and self._events.active(observation.realtime):
                result["observation_mode"] = "runtime.v2"
        result.update(
            platform_limit=sum(p.limit for p in pools),
            reserved=sum(p.reserved for p in pools),
            occupied=sum(p.occupied for p in pools),
            unknown_holds=sum(p.unknown for p in pools),
            dispatchable=sum(p.available for p in pools),
            unknown=[{"field": "subscription_limit", "source": "宿主资源上限不提供订阅账户余额"}],
            pools=[
                {
                    "pool_id": p.pool_id,
                    "limit": p.limit,
                    "source": p.source,
                    "reserved": p.reserved,
                    "occupied": p.occupied,
                    "unknown_holds": p.unknown,
                    "dispatchable": p.available,
                    "observed_at": result["observed_at"],
                }
                for p in pools
            ],
        )
        return result

    def project(self, view: dict[str, Any], *, workspace: Path) -> dict[str, Any]:
        attempts = view.get("attempts") or []
        try:
            observation = self._resources().projection(workspace, [item["attempt_id"] for item in attempts])
        except (CapacityPolicyError, sqlite3.Error, OSError, RuntimeError) as exc:
            result = self._aggregate(None)
            result["unknown"] = [
                {"field": field, "source": f"共享宿主配额无法读取（{type(exc).__name__}）"}
                for field in ("subscription_limit", "platform_limit", "reserved", "occupied", "dispatchable")
            ]
            view["capacity"] = result
            return view
        view["capacity"] = self._aggregate(observation)
        for item in attempts:
            lease = observation.leases.get(item["attempt_id"])
            exact = bool(
                lease
                and view.get("plan_sha256")
                and item.get("task_id")
                and item.get("agent_id")
                and lease.identity
                == self._identity(workspace, view["plan_sha256"], item["task_id"], item["agent_id"], item["attempt_id"])
            )
            item["capacity_scope"] = "host_shared_pool" if exact else "workspace_operator"
            if exact and lease:
                item["pool_id"] = lease.pool_id
                item["lease_state"] = lease.state
            else:
                item.pop("lease_state", None)
        return view
