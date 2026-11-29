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
    projected = b.project({}, workspace=second)["capacity"]
    assert projected["local_upper_bound"] == 1 and projected["dispatchable"] is None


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

def test_rate_limited_pool_leaves_an_independent_pool_claimable(tmp_path: Path) -> None:
    """A throttled subscription cannot consume or block a separate physical pool."""
    from polaris.kernelone.resource.shared_capacity import CapacityRateLimitedError

    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    policy = root / "policy.json"
    policy.write_text(
        json.dumps(
            {
                "pools": {
                    "throttled": {
                        "limit": 2,
                        "source": "host:throttled",
                        "aliases": ["alias-a"],
                        "rate_limited": True,
                    },
                    "other": {"limit": 1, "source": "host:other"},
                }
            }
        ),
        encoding="utf-8",
    )
    policy.chmod(0o600)
    store = SharedCapacityStore.provision(root, sqlite_adapter=SqliteAdapter())
    first = tmp_path / "first"
    first.mkdir()
    bridge = EngineeringCapacityAdmission(store)
    with pytest.raises(CapacityRateLimitedError):
        offer(bridge, first, lambda *_: {"applied": True}, lambda: None, pool="alias-a")
    recorded = {"value": None}

    def claim(*_args):
        recorded["value"] = "reserved"
        return {"applied": True}

    offer(bridge, first, claim, lambda: recorded["value"], attempt="other-slot", task="other-task", pool="other")
    assert store.snapshot("throttled").available == 2
    assert store.snapshot("other").available == 0
    assert store.lookup_attempt(first, "a") is None
    projected = bridge.project({"attempts": []}, workspace=first)["capacity"]
    assert projected["dispatchable"] is None
    pools = {item["pool_id"]: item for item in projected["pools"]}
    assert pools["throttled"]["rate_limited"] is True
    assert pools["throttled"]["local_upper_bound"] == 2
    assert pools["other"]["local_upper_bound"] == 0
    existing = store.active_leases("other")
    assert len(existing) == 1
    replayed = store.reserve("other", existing[0].identity)
    assert replayed.state == "reserved"
    assert store.snapshot("other").available == 0


def test_rate_limited_pool_confirms_zero_new_slots_without_an_account_reading(tmp_path: Path) -> None:
    """A known throttle makes new slots zero. It does not invent a number for another pool."""
    from polaris.kernelone.resource.shared_capacity import LeaseIdentity

    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    policy = root / "policy.json"
    policy.write_text(
        json.dumps(
            {
                "pools": {
                    "throttled": {"limit": 2, "source": "host:throttled"},
                    "other": {"limit": 1, "source": "host:other"},
                }
            }
        ),
        encoding="utf-8",
    )
    policy.chmod(0o600)
    store = SharedCapacityStore.provision(root, sqlite_adapter=SqliteAdapter())
    workspace = tmp_path / "project"
    workspace.mkdir()
    held = store.reserve("throttled", LeaseIdentity(workspace, "still-running", "work-plan:" + "ab" * 32))
    store.occupy(held.identity, evidence_ref="host:still-running")
    policy.write_text(
        json.dumps(
            {
                "pools": {
                    "throttled": {"limit": 2, "source": "host:throttled", "rate_limited": True},
                    "other": {"limit": 1, "source": "host:other"},
                }
            }
        ),
        encoding="utf-8",
    )
    policy.chmod(0o600)
    projected = EngineeringCapacityAdmission(store).project({"attempts": []}, workspace=workspace)["capacity"]
    pools = {item["pool_id"]: item for item in projected["pools"]}
    assert pools["throttled"]["dispatchable"] == 0
    assert "限流" in pools["throttled"]["dispatchable_source"]
    assert pools["throttled"]["occupied"] == 1
    assert pools["throttled"]["local_upper_bound"] == 1
    assert pools["other"]["dispatchable"] is None
    assert projected["dispatchable"] is None
    assert projected["occupied"] == 1


def test_disabled_pool_confirms_zero_new_slots_and_keeps_the_running_hold(tmp_path: Path) -> None:
    """A disabled pool adds no new slots. An already running hold stays visible."""
    from polaris.kernelone.resource.shared_capacity import LeaseIdentity

    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    policy = root / "policy.json"
    policy.write_text(
        json.dumps(
            {
                "pools": {
                    "retired": {"limit": 2, "source": "host:retired"},
                    "other": {"limit": 1, "source": "host:other"},
                }
            }
        ),
        encoding="utf-8",
    )
    policy.chmod(0o600)
    store = SharedCapacityStore.provision(root, sqlite_adapter=SqliteAdapter())
    workspace = tmp_path / "project"
    workspace.mkdir()
    held = store.reserve("retired", LeaseIdentity(workspace, "still-running", "work-plan:" + "cd" * 32))
    store.occupy(held.identity, evidence_ref="host:still-running")
    policy.write_text(
        json.dumps(
            {
                "pools": {
                    "retired": {"limit": 2, "source": "host:retired", "disabled": True},
                    "other": {"limit": 1, "source": "host:other"},
                }
            }
        ),
        encoding="utf-8",
    )
    policy.chmod(0o600)
    projected = EngineeringCapacityAdmission(store).project({"attempts": []}, workspace=workspace)["capacity"]
    pools = {item["pool_id"]: item for item in projected["pools"]}
    assert pools["retired"]["disabled"] is True
    assert pools["retired"]["dispatchable"] == 0
    assert "停用" in pools["retired"]["dispatchable_source"]
    assert pools["retired"]["occupied"] == 1
    assert "limited_until" not in pools["retired"]
    assert pools["other"]["dispatchable"] is None
    assert projected["dispatchable"] is None


def test_other_workspace_hold_is_counted_without_naming_its_project(tmp_path: Path) -> None:
    """Another workspace's active hold reduces the shared pool without exposing its path or attempt."""
    from polaris.kernelone.resource.shared_capacity import LeaseIdentity

    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    policy = root / "policy.json"
    policy.write_text(
        json.dumps({"pools": {"physical": {"limit": 2, "source": "host:physical"}}}),
        encoding="utf-8",
    )
    policy.chmod(0o600)
    store = SharedCapacityStore.provision(root, sqlite_adapter=SqliteAdapter())
    other = tmp_path / "other-project"
    current = tmp_path / "current-project"
    other.mkdir()
    current.mkdir()
    held = store.reserve("physical", LeaseIdentity(other, "foreign-attempt", "work-plan:" + "ab" * 32))
    store.occupy(held.identity, evidence_ref="host:foreign")
    local = store.reserve("physical", LeaseIdentity(current, "local-attempt", "work-plan:" + "cd" * 32))
    store.occupy(local.identity, evidence_ref="host:local")
    projected = EngineeringCapacityAdmission(store).project({"attempts": []}, workspace=current)["capacity"]
    pools = {item["pool_id"]: item for item in projected["pools"]}
    assert projected["external_holds"] == 1
    assert pools["physical"]["external_holds"] == 1
    assert pools["physical"]["occupied"] == 2
    encoded = json.dumps(projected, ensure_ascii=False)
    assert str(other) not in encoded
    assert "foreign-attempt" not in encoded


def test_disabled_model_confirms_zero_new_slots_and_keeps_the_running_hold(tmp_path: Path) -> None:
    """A disabled model confirms zero new slots for that model. A running pool hold stays visible."""
    from polaris.kernelone.resource.shared_capacity import LeaseIdentity

    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    policy = root / "policy.json"
    policy.write_text(
        json.dumps({"pools": {"physical": {"limit": 2, "source": "host:physical"}, "other": {"limit": 1, "source": "host:other"}}}),
        encoding="utf-8",
    )
    policy.chmod(0o600)
    store = SharedCapacityStore.provision(root, sqlite_adapter=SqliteAdapter())
    workspace = tmp_path / "project"
    workspace.mkdir()
    held = store.reserve("physical", LeaseIdentity(workspace, "still-running", "work-plan:" + "cd" * 32))
    store.occupy(held.identity, evidence_ref="host:still-running")
    policy.write_text(
        json.dumps(
            {
                "pools": {
                    "physical": {"limit": 2, "source": "host:physical"},
                    "other": {"limit": 1, "source": "host:other"},
                },
                "subjects": [{"kind": "model", "id": "acme/slow", "source": "host:model", "disabled": True}],
            }
        ),
        encoding="utf-8",
    )
    policy.chmod(0o600)
    projected = EngineeringCapacityAdmission(store).project({"attempts": []}, workspace=workspace)["capacity"]
    subjects = {item["id"]: item for item in projected["subjects"]}
    slow = subjects["acme/slow"]
    assert slow["kind"] == "model"
    assert slow["disabled"] is True
    assert slow["dispatchable"] == 0
    assert "停用" in slow["dispatchable_source"]
    assert "limited_until" not in slow
    assert projected["occupied"] == 1
    pools = {item["pool_id"]: item for item in projected["pools"]}
    assert pools["physical"]["occupied"] == 1
    assert "acme/fast" not in subjects


def test_only_rate_limited_pool_confirms_zero_new_slots(tmp_path: Path) -> None:
    """Host throttle confirms zero new slots even when the account reading is absent."""
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    policy = root / "policy.json"
    policy.write_text(
        json.dumps({"pools": {"throttled": {"limit": 2, "source": "host:throttled", "rate_limited": True}}}),
        encoding="utf-8",
    )
    policy.chmod(0o600)
    store = SharedCapacityStore.provision(root, sqlite_adapter=SqliteAdapter())
    workspace = tmp_path / "project"
    workspace.mkdir()
    projected = EngineeringCapacityAdmission(store).project({"attempts": []}, workspace=workspace)["capacity"]
    assert projected["dispatchable"] == 0
    assert all(item["field"] != "dispatchable" for item in projected["unknown"])
    assert projected["pools"][0]["dispatchable"] == 0
    assert projected["pools"][0]["local_upper_bound"] == 2


def _host_pool(tmp_path: Path, *, limit: int):
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    policy = root / "policy.json"
    policy.write_text(
        json.dumps({"pools": {"physical": {"limit": limit, "source": "host:lab"}}}),
        encoding="utf-8",
    )
    policy.chmod(0o600)
    store = SharedCapacityStore.provision(root, sqlite_adapter=SqliteAdapter())
    workspace = tmp_path / "project"
    workspace.mkdir()
    return store, workspace


def _hold(store: SharedCapacityStore, workspace: Path, attempt: str, *, occupy: bool) -> None:
    from polaris.kernelone.resource.shared_capacity import LeaseIdentity

    identity = LeaseIdentity(workspace, attempt, "work-plan:" + ("a" * 64) + ":" + attempt)
    lease = store.reserve("physical", identity)
    if occupy:
        store.occupy(lease.identity, evidence_ref=f"host:{attempt}")


def test_fresh_agent_remainder_confirms_dispatchable_after_uncounted_commitments(tmp_path: Path) -> None:
    """Subscription 8, host 6, two occupied and one reserved: local bound is 3.

    A fresh same-unit remainder confirms dispatchable only after commitments the
    reading did not already include are removed. Request or token readings stay
    undisclosed. A missing reading stays unknown.
    """
    store, workspace = _host_pool(tmp_path, limit=6)
    bridge = EngineeringCapacityAdmission(store)
    for attempt, occupy in (("held-1", True), ("held-2", True), ("held-3", False)):
        _hold(store, workspace, attempt, occupy=occupy)
    before = bridge.project({"attempts": []}, workspace=workspace)["capacity"]
    assert before["local_upper_bound"] == 3
    assert before["platform_limit"] == 6
    assert before["occupied"] == 2 and before["reserved"] == 1
    assert before["dispatchable"] is None
    assert before["subscription_limit"] is None

    now = __import__("time").time()
    store.record_subscription_observation(
        {
            "unit": "agent_slots",
            "limit": 8,
            "remainder": 5,
            "observed_at": now,
            "source": "host:subscription-reading",
            "includes_local_commitments": True,
            "counted_attempt_ids": ["held-1", "held-2", "held-3"],
        }
    )
    confirmed = bridge.project({"attempts": []}, workspace=workspace)["capacity"]
    assert confirmed["subscription_limit"] == 8
    assert confirmed["local_upper_bound"] == 3
    assert confirmed["dispatchable"] == 3
    assert all(item["field"] != "dispatchable" for item in confirmed["unknown"])
    assert confirmed["pools"][0]["dispatchable"] == 3

    store.record_subscription_observation(
        {
            "unit": "agent_slots",
            "limit": 8,
            "remainder": 8,
            "observed_at": now,
            "source": "host:subscription-reading",
            "includes_local_commitments": False,
        }
    )
    deducted = bridge.project({"attempts": []}, workspace=workspace)["capacity"]
    assert deducted["dispatchable"] == 3

    store.record_subscription_observation(
        {
            "unit": "requests",
            "remainder": 100,
            "observed_at": now,
            "source": "provider:request-quota",
        }
    )
    requests = bridge.project({"attempts": []}, workspace=workspace)["capacity"]
    assert requests["dispatchable"] is None and requests["subscription_limit"] is None
    assert any("未披露" in item["source"] for item in requests["unknown"] if item["field"] == "subscription_limit")

    store.record_subscription_observation(
        {
            "unit": "agent_slots",
            "limit": 8,
            "remainder": 5,
            "observed_at": now - 61,
            "source": "host:subscription-reading",
            "includes_local_commitments": True,
            "counted_attempt_ids": ["held-1", "held-2", "held-3"],
        }
    )
    stale = bridge.project({"attempts": []}, workspace=workspace)["capacity"]
    assert stale["dispatchable"] is None
    assert any("过期" in item["source"] for item in stale["unknown"] if item["field"] == "dispatchable")

    store.record_subscription_observation(
        {
            "unit": "agent_slots",
            "limit": 8,
            "remainder": 0,
            "observed_at": now,
            "source": "host:subscription-reading",
            "includes_local_commitments": True,
            "counted_attempt_ids": ["held-1", "held-2", "held-3"],
        }
    )
    empty = bridge.project({"attempts": []}, workspace=workspace)["capacity"]
    assert empty["dispatchable"] == 0
    assert bridge.confirmed_dispatchable(workspace=workspace) == 0
    observation = store.root / "subscription-observation.json"
    observation.write_bytes(b"{")
    observation.chmod(0o600)
    broken = bridge.project({"attempts": []}, workspace=workspace)["capacity"]
    assert broken["local_upper_bound"] == 3 and broken["dispatchable"] is None
    assert any("无法读取" in item["source"] for item in broken["unknown"] if item["field"] == "dispatchable")


def _host_pools(tmp_path: Path, limits: dict[str, int]):
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    policy = root / "policy.json"
    policy.write_text(
        json.dumps({"pools": {name: {"limit": limit, "source": "host:" + name} for name, limit in limits.items()}}),
        encoding="utf-8",
    )
    policy.chmod(0o600)
    store = SharedCapacityStore.provision(root, sqlite_adapter=SqliteAdapter())
    workspace = tmp_path / "project"
    workspace.mkdir()
    return store, workspace


def test_unscoped_agent_remainder_does_not_confirm_dispatchable_across_pools(tmp_path: Path) -> None:
    """One account reading without a pool cannot confirm every provider pool."""
    store, workspace = _host_pools(tmp_path, {"alpha": 2, "beta": 3})
    bridge = EngineeringCapacityAdmission(store)
    store.record_subscription_observation(
        {
            "unit": "agent_slots",
            "limit": 8,
            "remainder": 8,
            "observed_at": __import__("time").time(),
            "source": "host:subscription-reading",
            "includes_local_commitments": False,
        }
    )
    projected = bridge.project({"attempts": []}, workspace=workspace)["capacity"]
    assert projected["local_upper_bound"] == 5
    assert projected["dispatchable"] is None
    assert any("未按资源池拆分" in item["source"] for item in projected["unknown"] if item["field"] == "dispatchable")
    assert {pool["pool_id"]: pool["dispatchable"] for pool in projected["pools"]} == {"alpha": None, "beta": None}
    assert bridge.confirmed_dispatchable(workspace=workspace) is None


def test_pool_readings_confirm_only_their_pool_and_sum_when_every_pool_is_known(tmp_path: Path) -> None:
    """A provider reading confirms its own pool. The total waits until every pool is fresh."""
    store, workspace = _host_pools(tmp_path, {"alpha": 2, "beta": 3})
    bridge = EngineeringCapacityAdmission(store)
    now = __import__("time").time()

    def reading(pool: str, remainder: int, *, observed_at: float | None = None) -> dict[str, object]:
        return {
            "unit": "agent_slots",
            "limit": 4,
            "remainder": remainder,
            "observed_at": now if observed_at is None else observed_at,
            "source": "host:subscription-reading",
            "includes_local_commitments": False,
            "pool_id": pool,
        }

    store.record_subscription_observation(reading("alpha", 1))
    partial = bridge.project({"attempts": []}, workspace=workspace)["capacity"]
    partial_pools = {pool["pool_id"]: pool["dispatchable"] for pool in partial["pools"]}
    assert partial_pools == {"alpha": 1, "beta": None}
    assert partial["dispatchable"] is None
    assert any("未覆盖" in item["source"] for item in partial["unknown"] if item["field"] == "dispatchable")

    store.record_subscription_observation(reading("beta", 4))
    complete = bridge.project({"attempts": []}, workspace=workspace)["capacity"]
    complete_pools = {pool["pool_id"]: pool["dispatchable"] for pool in complete["pools"]}
    assert complete_pools == {"alpha": 1, "beta": 3}
    assert complete["dispatchable"] == 4
    assert all(item["field"] != "dispatchable" for item in complete["unknown"])

    store.record_subscription_observation(reading("beta", 4, observed_at=now - 61))
    stale = bridge.project({"attempts": []}, workspace=workspace)["capacity"]
    stale_pools = {pool["pool_id"]: pool["dispatchable"] for pool in stale["pools"]}
    assert stale_pools["alpha"] == 1 and stale_pools["beta"] is None
    assert stale["dispatchable"] is None


def test_alias_reading_confirms_the_physical_pool_and_refuses_a_zero_remainder(tmp_path: Path) -> None:
    """A reading named by a pool alias belongs to that physical pool, not a second account."""
    from polaris.kernelone.resource.shared_capacity import CapacityExhaustedError, LeaseIdentity

    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    policy = root / "policy.json"
    policy.write_text(
        json.dumps(
            {
                "pools": {
                    "gpu-physical": {"limit": 2, "source": "host:gpu", "aliases": ["coding"]},
                    "beta": {"limit": 2, "source": "host:beta"},
                }
            }
        ),
        encoding="utf-8",
    )
    policy.chmod(0o600)
    store = SharedCapacityStore.provision(root, sqlite_adapter=SqliteAdapter())
    workspace = tmp_path / "project"
    workspace.mkdir()
    now = __import__("time").time()
    store.record_subscription_observation(
        {
            "unit": "agent_slots",
            "limit": 2,
            "remainder": 0,
            "observed_at": now,
            "source": "host:subscription-reading",
            "includes_local_commitments": False,
            "pool_id": "coding",
        }
    )
    store.record_subscription_observation(
        {
            "unit": "agent_slots",
            "limit": 2,
            "remainder": 2,
            "observed_at": now,
            "source": "host:subscription-reading",
            "includes_local_commitments": False,
            "pool_id": "beta",
        }
    )
    projected = EngineeringCapacityAdmission(store).project({"attempts": []}, workspace=workspace)["capacity"]
    pools = {pool["pool_id"]: pool["dispatchable"] for pool in projected["pools"]}
    assert pools == {"gpu-physical": 0, "beta": 2}
    with pytest.raises(CapacityExhaustedError):
        store.reserve("coding", LeaseIdentity(workspace, "alias-try", "work-plan:" + ("d" * 64) + ":alias-try"))
    reserved = store.reserve("beta", LeaseIdentity(workspace, "beta-try", "work-plan:" + ("d" * 64) + ":beta-try"))
    assert reserved.pool_id == "beta"



def test_canonical_and_alias_readings_leave_that_pool_unknown(tmp_path: Path) -> None:
    """Two fresh readings for one physical pool do not confirm a remainder, including zero."""
    from polaris.kernelone.resource.shared_capacity import LeaseIdentity

    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    policy = root / "policy.json"
    policy.write_text(
        json.dumps(
            {
                "pools": {
                    "gpu-physical": {"limit": 2, "source": "host:gpu", "aliases": ["coding"]},
                    "beta": {"limit": 2, "source": "host:beta"},
                }
            }
        ),
        encoding="utf-8",
    )
    policy.chmod(0o600)
    store = SharedCapacityStore.provision(root, sqlite_adapter=SqliteAdapter())
    workspace = tmp_path / "project"
    workspace.mkdir()
    now = __import__("time").time()
    for pool, remainder in (("gpu-physical", 1), ("coding", 0), ("beta", 2)):
        store.record_subscription_observation(
            {
                "unit": "agent_slots",
                "limit": 2,
                "remainder": remainder,
                "observed_at": now,
                "source": "host:subscription-reading",
                "includes_local_commitments": False,
                "pool_id": pool,
            }
        )
    projected = EngineeringCapacityAdmission(store).project({"attempts": []}, workspace=workspace)["capacity"]
    pools = {pool["pool_id"]: pool for pool in projected["pools"]}
    assert pools["gpu-physical"]["dispatchable"] is None
    assert "同一物理池" in pools["gpu-physical"]["dispatchable_source"]
    assert pools["beta"]["dispatchable"] == 2
    assert projected["dispatchable"] is None
    reserved = store.reserve(
        "coding", LeaseIdentity(workspace, "ambiguous-try", "work-plan:" + ("e" * 64) + ":ambiguous-try")
    )
    assert reserved.pool_id == "gpu-physical"
    assert reserved.state == "reserved"


def test_confirmed_zero_pool_is_refused_while_another_pool_still_has_slots(tmp_path: Path) -> None:
    """A pool whose own remainder is zero cannot borrow slots confirmed for another pool."""
    from polaris.kernelone.resource.shared_capacity import CapacityExhaustedError, LeaseIdentity

    store, workspace = _host_pools(tmp_path, {"alpha": 2, "beta": 2})
    now = __import__("time").time()
    for pool, remainder in (("alpha", 0), ("beta", 2)):
        store.record_subscription_observation(
            {
                "unit": "agent_slots",
                "limit": 2,
                "remainder": remainder,
                "observed_at": now,
                "source": "host:subscription-reading",
                "includes_local_commitments": False,
                "pool_id": pool,
            }
        )
    with pytest.raises(CapacityExhaustedError):
        store.reserve("alpha", LeaseIdentity(workspace, "alpha-try", "work-plan:" + ("c" * 64) + ":alpha-try"))
    reserved = store.reserve("beta", LeaseIdentity(workspace, "beta-try", "work-plan:" + ("c" * 64) + ":beta-try"))
    assert reserved.pool_id == "beta"
    assert reserved.state == "reserved"


def test_last_account_slot_is_reserved_once_inside_the_shared_ledger(tmp_path: Path) -> None:
    """Two reservations that both see one account slot must not both commit."""
    from threading import Barrier, Thread

    from polaris.kernelone.resource.shared_capacity import CapacityExhaustedError, LeaseIdentity

    store, first = _host_pool(tmp_path, limit=2)
    second = tmp_path / "other"
    second.mkdir()
    store.record_subscription_observation(
        {
            "unit": "agent_slots",
            "limit": 8,
            "remainder": 1,
            "observed_at": __import__("time").time(),
            "source": "host:subscription-reading",
            "includes_local_commitments": False,
        }
    )
    barrier = Barrier(2)
    results: list[str] = []

    def reserve(workspace: Path, attempt: str) -> None:
        barrier.wait()
        try:
            store.reserve("physical", LeaseIdentity(workspace, attempt, "work-plan:" + ("b" * 64) + ":" + attempt))
        except CapacityExhaustedError:
            results.append("rejected")
        else:
            results.append("reserved")

    threads = [Thread(target=reserve, args=(workspace, attempt)) for workspace, attempt in ((first, "one"), (second, "two"))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == ["rejected", "reserved"]
    assert len(store.active_leases()) == 1


def _inbox(store: SharedCapacityStore, payload: dict) -> None:
    path = store.root / "subscription-inbox.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    path.chmod(0o600)


def test_projection_promotes_a_host_inbox_without_copying_allocation(tmp_path: Path) -> None:
    store, workspace = _host_pool(tmp_path, limit=6)
    bridge = EngineeringCapacityAdmission(store)
    absent = bridge.project({"attempts": []}, workspace=workspace)["capacity"]
    assert absent["dispatchable"] is None
    assert not (store.root / "subscription-observation.json").exists()

    now = __import__("time").time()
    _inbox(
        store,
        {
            "unit": "agent_slots",
            "limit": 8,
            "remainder": 5,
            "observed_at": now,
            "source": "host:subscription-reading",
            "includes_local_commitments": False,
        },
    )
    promoted = bridge.project({"attempts": []}, workspace=workspace)["capacity"]
    assert promoted["dispatchable"] == 5
    assert promoted["subscription_limit"] == 8
    assert (store.root / "subscription-observation.json").is_file()
    pool = promoted["pools"][0]
    assert pool["source"] == "host:lab"
    assert pool["limit"] == 6
    assert pool["subscription_limit"] == 8
    assert pool["dispatchable_source"] == "host:subscription-reading"

    _inbox(
        store,
        {
            "unit": "requests",
            "remainder": 100,
            "observed_at": now,
            "source": "host:subscription-reading",
        },
    )
    requests = bridge.project({"attempts": []}, workspace=workspace)["capacity"]
    assert requests["dispatchable"] is None
    assert any("未披露" in item["source"] for item in requests["unknown"] if item["field"] == "subscription_limit")


def test_allocation_source_inbox_does_not_become_an_account_remainder(tmp_path: Path) -> None:
    store, workspace = _host_pool(tmp_path, limit=6)
    _inbox(
        store,
        {
            "unit": "agent_slots",
            "limit": 6,
            "remainder": 6,
            "observed_at": __import__("time").time(),
            "source": "host:lab",
            "includes_local_commitments": False,
        },
    )
    projected = EngineeringCapacityAdmission(store).project({"attempts": []}, workspace=workspace)["capacity"]
    assert projected["dispatchable"] is None
    assert not (store.root / "subscription-observation.json").exists()


def test_zero_inbox_remainder_exhausts_before_a_new_lease(tmp_path: Path) -> None:
    from polaris.kernelone.resource.shared_capacity import LeaseIdentity

    store, workspace = _host_pool(tmp_path, limit=2)
    _inbox(
        store,
        {
            "unit": "agent_slots",
            "limit": 8,
            "remainder": 0,
            "observed_at": __import__("time").time(),
            "source": "host:subscription-reading",
            "includes_local_commitments": True,
            "counted_attempt_ids": [],
        },
    )
    with pytest.raises(CapacityExhaustedError, match="capacity exhausted"):
        store.reserve("physical", LeaseIdentity(workspace, "attempt-a", "request-a"))
    assert store.active_leases() == ()
