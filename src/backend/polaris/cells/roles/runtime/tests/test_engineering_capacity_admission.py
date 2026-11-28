"""Cross-store admission keeps physical holds when the project effect is uncertain."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from polaris.cells.roles.runtime.internal.engineering_capacity_admission import EngineeringCapacityAdmission
from polaris.infrastructure.db.adapters.sqlite_adapter import SqliteAdapter
from polaris.kernelone.resource.shared_capacity import (
    CapacityConflictError,
    CapacityExhaustedError,
    SharedCapacityStore,
)


@pytest.fixture
def host(tmp_path: Path):
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    file = root / "policy.json"
    file.write_text(
        json.dumps({"pools": {"physical": {"limit": 1, "source": "host:lab", "aliases": ["model-a", "model-b"]}}}),
        encoding="utf-8",
    )
    file.chmod(0o600)
    store = SharedCapacityStore.provision(root, sqlite_adapter=SqliteAdapter())
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    return store, first, second


def offer(bridge, ws, apply, observe, *, attempt="a", task="part", pool="model-a"):
    return bridge.claim(
        apply,
        observe,
        workspace=ws,
        plan_sha256="a" * 64,
        task_id=task,
        agent_id="director",
        pool_id=pool,
        attempt_id=attempt,
    )


def test_two_project_owners_compete_for_one_host_slot_and_one_can_settle(host):
    store, first, second = host
    a, b = EngineeringCapacityAdmission(store), EngineeringCapacityAdmission(store)
    assert a.canonical_pool("model-b") == "physical"
    state = {"value": None}

    def claim(pool, limit):
        assert (pool, limit) == ("physical", 1)
        state["value"] = "reserved"
        return {"applied": True}

    offer(a, first, claim, lambda: state["value"])
    with pytest.raises(CapacityExhaustedError):
        offer(b, second, claim, lambda: None, pool="model-b")
    notifications = []

    def submit():
        state["value"] = "submitted"
        assert a.defer(lambda: notifications.append(store.snapshot("model-a").available))
        return {"applied": True}

    a.submit(submit, lambda: state["value"], workspace=first, plan_sha256="a" * 64, attempt_id="a")
    assert notifications == [1]
    assert not a.defer(lambda: None)
    assert a.project({}, workspace=first)["capacity"]["scope"] == "host_shared_pool"
    assert b.project({}, workspace=second)["capacity"]["dispatchable"] == 1


def test_failed_claim_compensates_only_confirmed_absence(host):
    store, first, second = host
    b = EngineeringCapacityAdmission(store)

    def fail(*args):
        raise ValueError("local validation rejected the offer")

    first_read = iter([None])

    def uncertain():
        try:
            return next(first_read)
        except StopIteration:
            raise RuntimeError("local receipt unavailable") from None

    with pytest.raises(ValueError, match="local validation"):
        offer(b, first, fail, lambda: None)
    assert store.snapshot("model-a").available == 1
    with pytest.raises(ValueError, match="local validation"):
        offer(b, first, fail, uncertain, attempt="pending")
    assert store.snapshot("model-b").unknown == 1
    with pytest.raises(CapacityExhaustedError):
        offer(b, second, lambda *_: {"applied": True}, lambda: None)


def test_mismatched_replay_and_ordinary_submit_cannot_free_an_occupied_worker(host):
    store, first, _ = host
    b = EngineeringCapacityAdmission(store)
    states = iter([None, "reserved"])
    offer(b, first, lambda *_: {"applied": True}, lambda: next(states))
    with pytest.raises(CapacityConflictError):
        offer(b, first, lambda *_: pytest.fail("wrong local admission"), lambda: "reserved", task="other")
    lease = store.active_leases()[0]
    store.occupy(lease.identity, evidence_ref="host:pid-observed")
    b.submit(lambda: {"applied": True}, lambda: "submitted", workspace=first, plan_sha256="a" * 64, attempt_id="a")
    assert store.snapshot("model-a").occupied == 1
    with pytest.raises(CapacityConflictError):
        b.reconcile(
            lambda: pytest.fail("operator cannot settle physical worker"),
            lambda: "reserved",
            workspace=first,
            plan_sha256="a" * 64,
            attempt_id="a",
            observation="no_effect",
        )
    store.release(lease.identity, evidence_ref="host:pid-joined")
    assert store.snapshot("model-b").available == 1


def test_operator_history_replays_without_creating_a_physical_lease(host):
    store, first, _ = host
    bridge = EngineeringCapacityAdmission(store)
    result = offer(bridge, first, lambda *_: {"replayed": True}, lambda: "submitted")
    assert result["replayed"] is True
    assert store.lookup_attempt(first, "a") is None
    view = {"attempts": [{"attempt_id": "a"}]}
    assert bridge.project(view, workspace=first)["attempts"][0]["capacity_scope"] == "workspace_operator"


async def test_sibling_capacity_push_reloads_only_authorized_aggregate(host):
    import asyncio

    store, first, second = host
    p = store.root / "policy.json"
    data = json.loads(p.read_text(encoding="utf-8"))
    data["realtime"] = {"broker_url": "nats://127.0.0.1:4222", "scope": "shared"}
    p.write_text(json.dumps(data), encoding="utf-8")
    callbacks = []

    class Transport:
        proof = "a" * 64

        def matches(self, broker):
            return broker == "nats://127.0.0.1:4222"

        async def identity(self, binding):
            return self.proof

        async def subscribe(self, binding, receive):
            callbacks.append(receive)

            class Subscription:
                async def unsubscribe(self):
                    callbacks.remove(receive)

            return Subscription()

        async def publish(self, binding, revision):
            for receive in tuple(callbacks):
                await receive(revision)

    transport = Transport()
    left = EngineeringCapacityAdmission(store, transport=transport)
    right = EngineeringCapacityAdmission(store, transport=transport)
    foreign_frames = asyncio.Queue()

    async def discard(_):
        return True

    async def collect(event):
        await foreign_frames.put(event)
        return True

    await left.start_realtime(workspace=first, publisher=discard)
    await right.start_realtime(workspace=second, publisher=collect)
    try:
        initial = await asyncio.wait_for(foreign_frames.get(), 2)
        assert initial["payload"]["revision"] == 0
        stages = iter([None, "reserved"])
        offer(left, first, lambda *_: {"applied": True}, lambda: next(stages), attempt="private-attempt")
        event = await asyncio.wait_for(foreign_frames.get(), 2)
        assert event["workspace"] == str(second) and event["payload"]["capacity"]["reserved"] == 1
        assert event["payload"]["revision"] == 1 and event["payload"]["capacity"]["observation_mode"] == "runtime.v2"
        assert str(first) not in json.dumps(event) and "private-attempt" not in json.dumps(event)
        await transport.publish(store.projection(first, []).realtime, 999)
        assert foreign_frames.empty()
        outside = Transport()
        outside.proof = "b" * 64
        unbound = EngineeringCapacityAdmission(store, transport=outside)
        await unbound.start_realtime(workspace=second, publisher=collect)
        assert unbound.project({}, workspace=second)["capacity"]["observation_mode"] == "snapshot"
        await unbound.close_realtime()
    finally:
        await left.close_realtime()
        await right.close_realtime()
    assert not callbacks


def test_view_only_exposes_physical_pool_for_exact_project_intent(host):
    store, first, _ = host
    bridge = EngineeringCapacityAdmission(store)
    stages = iter([None, "reserved"])
    offer(bridge, first, lambda *_: {"applied": True}, lambda: next(stages))

    def project(task):
        view = {
            "plan_sha256": "a" * 64,
            "attempts": [{"attempt_id": "a", "task_id": task, "agent_id": "director", "pool_id": "coding-alias"}],
        }
        return bridge.project(view, workspace=first)["attempts"][0]

    assert project("part")["pool_id"] == "physical"
    assert project("part")["capacity_scope"] == "host_shared_pool"
    other = project("different-task")
    assert other["capacity_scope"] == "workspace_operator" and "lease_state" not in other
