"""Physical host quotas serialize distinct project processes and survive loss of a worker."""

from __future__ import annotations

import json
import multiprocessing
import os
from pathlib import Path

import pytest
from polaris.infrastructure.db.adapters.sqlite_adapter import SqliteAdapter
from polaris.kernelone.resource import shared_capacity as capacity


def policy(root: Path, limit: int = 1) -> None:
    path = root / "policy.json"
    path.write_text(
        json.dumps(
            {"pools": {"gpu-physical": {"limit": limit, "source": "host:allocation", "aliases": ["coding", "qa"]}}}
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)


@pytest.fixture
def facility(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # pytest importlib mode names this module under backend.*; spawn must be able to import it.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4]))
    root = tmp_path / "host"
    root.mkdir(mode=0o700)
    policy(root)
    for name in ("first", "second"):
        (tmp_path / name).mkdir()
    return root


def identity(workspace: Path, attempt: str = "attempt-a", request: str = "request-a"):
    return capacity.LeaseIdentity(workspace=workspace, attempt_id=attempt, request_key=request)


def child_reserve(root: Path, workspace: Path, barrier, results, abrupt: bool = False) -> None:
    store = capacity.SharedCapacityStore(root, sqlite_adapter=SqliteAdapter())
    if barrier is not None:
        barrier.wait(8)
    try:
        lease = store.reserve("qa", identity(workspace, "worker", "first"))
    except capacity.CapacityExhaustedError:
        results.put("full")
        return
    if abrupt:
        os._exit(23)
    results.put(lease.state)


def test_process_race_for_last_physical_slot_across_workspaces(facility: Path) -> None:
    store = capacity.SharedCapacityStore.provision(facility, sqlite_adapter=SqliteAdapter())
    ctx = multiprocessing.get_context("spawn")
    start = ctx.Barrier(2)
    results = ctx.Queue()
    workers = [
        ctx.Process(target=child_reserve, args=(facility, facility.parent / name, start, results))
        for name in ("first", "second")
    ]
    for p in workers:
        p.start()
    for p in workers:
        p.join(15)
        assert p.exitcode == 0
    assert sorted(results.get(timeout=2) for _ in workers) == ["full", "reserved"]
    snap = store.snapshot("coding")
    assert (snap.pool_id, snap.limit, snap.reserved, snap.available, snap.source) == (
        "gpu-physical",
        1,
        1,
        0,
        "host:allocation",
    )


def test_reserve_and_lifecycle_idempotency_cannot_revive_a_terminal_attempt(facility: Path) -> None:
    store = capacity.SharedCapacityStore.provision(facility, sqlite_adapter=SqliteAdapter())
    key = identity(facility.parent / "first")
    first = store.reserve("coding", key)
    assert store.reserve("qa", key) == first
    with pytest.raises(capacity.CapacityConflictError):
        store.reserve("coding", identity(key.workspace, key.attempt_id, "different"))
    with pytest.raises(capacity.CapacityConflictError):
        store.reserve("coding", identity(key.workspace, "other", key.request_key))
    busy = store.occupy(key, evidence_ref="command:started")
    assert busy.state == "occupied"
    assert store.occupy(key, evidence_ref="command:started") == busy
    assert store.snapshot("coding").occupied == 1
    done = store.release(key, evidence_ref="command:joined")
    assert done.state == "released" and done.evidence_ref == "command:joined"
    assert store.release(key, evidence_ref="command:joined") == done
    assert store.reserve("gpu-physical", key) == done
    with pytest.raises(capacity.CapacityConflictError):
        store.occupy(key, evidence_ref="delayed:started")
    assert store.snapshot("qa").available == 1


def test_crash_and_unknown_remain_held_until_host_reconciles(facility: Path) -> None:
    capacity.SharedCapacityStore.provision(facility, sqlite_adapter=SqliteAdapter())
    first, second = facility.parent / "first", facility.parent / "second"
    ctx = multiprocessing.get_context("spawn")
    worker = ctx.Process(target=child_reserve, args=(facility, first, None, None, True))
    worker.start()
    worker.join(15)
    assert worker.exitcode == 23
    reopened = capacity.SharedCapacityStore(facility, sqlite_adapter=SqliteAdapter())
    old = identity(first, "worker", "first")
    fresh = identity(second, "new-worker", "new")
    assert reopened.lookup(old).state == "reserved"
    assert reopened.mark_unknown(old, evidence_ref="operator:process-exited").state == "unknown"
    assert reopened.snapshot("coding").unknown == 1
    with pytest.raises(capacity.CapacityExhaustedError):
        reopened.reserve("coding", fresh)
    with pytest.raises(ValueError):
        reopened.release(old, evidence_ref="")
    assert reopened.snapshot("coding").available == 0
    reopened.release(old, evidence_ref="host:verified-no-consumer")
    assert reopened.reserve("coding", fresh).state == "reserved"


def test_host_policy_is_sole_capacity_source_and_live_decrease_retains_holds(facility: Path) -> None:
    policy(facility, 2)
    store = capacity.SharedCapacityStore.provision(facility, sqlite_adapter=SqliteAdapter())
    first, second = facility.parent / "first", facility.parent / "second"
    assert store.reserve("coding", identity(first)).state == "reserved"
    assert store.reserve("qa", identity(second)).state == "reserved"
    policy(facility, 0)
    current = store.snapshot("gpu-physical")
    assert (current.reserved, current.limit, current.available) == (2, 0, 0)
    with pytest.raises(capacity.CapacityExhaustedError):
        store.reserve("gpu-physical", identity(first, "another", "new"))
    with pytest.raises(capacity.CapacityPolicyError):
        store.reserve("caller-created-pool", identity(first, "third", "newer"))
    with pytest.raises(capacity.CapacityPolicyError):
        store.reserve("coding", identity(facility.parent, "host-root-covered", "bad"))


def test_replaced_policy_and_missing_ledger_cannot_issue_fresh_capacity(facility: Path) -> None:
    with pytest.raises(capacity.CapacityPolicyError):
        capacity.SharedCapacityStore(facility, sqlite_adapter=SqliteAdapter())
    store = capacity.SharedCapacityStore.provision(facility, sqlite_adapter=SqliteAdapter())
    store.reserve("coding", identity(facility.parent / "first"))
    p = facility / "policy.json"
    p.chmod(0o666)
    with pytest.raises(capacity.CapacityPolicyError):
        store.snapshot("coding")
    p.chmod(0o600)
    replacement = facility.parent / "foreign-policy"
    p.rename(replacement)
    p.symlink_to(replacement)
    with pytest.raises(capacity.CapacityPolicyError):
        store.snapshot("coding")
    p.unlink()
    replacement.rename(p)
    ledger = facility / "capacity.sqlite3"
    ledger.rename(facility / "offline-copy")
    with pytest.raises(capacity.CapacityPolicyError):
        store.reserve("qa", identity(facility.parent / "second"))
    assert not ledger.exists()


def test_host_can_reconcile_orphan_leases_after_alias_is_removed(facility: Path) -> None:
    store = capacity.SharedCapacityStore.provision(facility, sqlite_adapter=SqliteAdapter())
    key = identity(facility.parent / "first")
    held = store.reserve("coding", key)
    (facility / "policy.json").write_text('{"pools":{}}', encoding="utf-8")
    assert store.active_leases() == (held,)
    assert store.lookup(key) == held
    store.release(key, evidence_ref="host:orphan-reconciled")
    assert store.active_leases() == ()


def test_a_replayed_observation_does_not_overwrite_later_unknown(facility: Path) -> None:
    store = capacity.SharedCapacityStore.provision(facility, sqlite_adapter=SqliteAdapter())
    key = identity(facility.parent / "first")
    store.reserve("coding", key)
    store.occupy(key, evidence_ref="host:start")
    store.occupy(key, evidence_ref="host:another-confirmation")
    unknown = store.mark_unknown(key, evidence_ref="host:disconnected")
    assert store.occupy(key, evidence_ref="host:another-confirmation") == unknown
    assert store.snapshot("qa").unknown == 1


def test_linked_database_sidecar_is_rejected_before_open(facility: Path) -> None:
    store = capacity.SharedCapacityStore.provision(facility, sqlite_adapter=SqliteAdapter())
    foreign = facility.parent / "unrelated"
    foreign.write_bytes(b"")
    foreign.chmod(0o600)
    (facility / "capacity.sqlite3-journal").hardlink_to(foreign)
    with pytest.raises(capacity.CapacityPolicyError):
        store.snapshot("coding")
    assert foreign.read_bytes() == b""


def test_shared_revision_and_scope_come_from_commits_and_host_only(facility: Path) -> None:
    store = capacity.SharedCapacityStore.provision(facility, sqlite_adapter=SqliteAdapter())
    first = facility.parent / "first"
    empty = store.projection(first, [])
    assert empty.revision == 0 and empty.realtime is None
    manifest = json.loads((facility / "policy.json").read_text(encoding="utf-8"))
    manifest["realtime"] = {"broker_url": "nats://127.0.0.1:41222", "scope": "lab"}
    (facility / "policy.json").write_text(json.dumps(manifest), encoding="utf-8")
    lease = store.reserve("qa", identity(first))
    store.reserve("coding", lease.identity)
    held = store.projection(first, [])
    assert held.revision == 1 and len(held.realtime.scope_id) == 64
    assert held.realtime.broker_url == "nats://127.0.0.1:41222"
    store.release_reservation(lease.identity, evidence_ref="owner:submitted")
    assert store.projection(first, []).revision == 2


def test_managed_nats_connection_reports_verified_endpoint_without_userinfo() -> None:
    from urllib.parse import urlparse

    from polaris.infrastructure.messaging.nats.client import _sanitize_server_url

    endpoint = urlparse("nats://operator:example@127.0.0.1:41222")
    assert _sanitize_server_url(endpoint) == "nats://127.0.0.1:41222"


def test_different_physical_jetstream_behind_same_endpoint_cannot_join(facility: Path) -> None:
    store = capacity.SharedCapacityStore.provision(facility, sqlite_adapter=SqliteAdapter())
    policy_path = facility / "policy.json"
    data = json.loads(policy_path.read_text(encoding="utf-8"))
    data["realtime"] = {"broker_url": "nats://127.0.0.1:41222", "scope": "local"}
    policy_path.write_text(json.dumps(data), encoding="utf-8")
    binding = store.projection(facility.parent / "first", []).realtime
    assert binding is not None
    assert store.bind_realtime_stream(binding, "a" * 64)
    other = capacity.SharedCapacityStore(facility, sqlite_adapter=SqliteAdapter())
    assert other.bind_realtime_stream(binding, "a" * 64)
    assert not other.bind_realtime_stream(binding, "b" * 64)


def child_worker_reserve(root: Path, project: Path, worker: Path, gate, queue) -> None:
    store = capacity.SharedCapacityStore(root, sqlite_adapter=SqliteAdapter())
    gate.wait(8)
    try:
        lease = store.reserve("qa", identity(project), exclusive_worker=worker)
    except capacity.CapacityExhaustedError:
        queue.put("busy")
    else:
        queue.put(lease.state)


def test_independent_parents_cannot_consume_same_worker_even_with_two_slots(facility: Path) -> None:
    policy(facility, 2)
    store = capacity.SharedCapacityStore.provision(facility, sqlite_adapter=SqliteAdapter())
    first, second = facility.parent / "first", facility.parent / "second"
    worker = facility.parent / "worker"
    worker.mkdir()
    another = facility.parent / "worker-b"
    another.mkdir()
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    q = ctx.Queue()
    processes = [
        ctx.Process(target=child_worker_reserve, args=(facility, ws, worker, barrier, q)) for ws in (first, second)
    ]
    for proc in processes:
        proc.start()
    for proc in processes:
        proc.join(15)
        assert proc.exitcode == 0
    assert sorted(q.get(timeout=2) for _ in processes) == ["busy", "reserved"]
    held = store.active_leases()[0]
    assert held.exclusive_worker == worker
    other = identity(second if held.identity.workspace == first else first)
    assert store.reserve("coding", other, exclusive_worker=another).state == "reserved"
    assert store.reserve("coding", held.identity, exclusive_worker=worker) == held
    with pytest.raises(capacity.CapacityConflictError):
        store.reserve("coding", held.identity, exclusive_worker=another)
    store.release(other, evidence_ref="host:never-launched")
    store.mark_unknown(held.identity, evidence_ref="host:lost-worker")
    with pytest.raises(capacity.CapacityExhaustedError):
        store.reserve("coding", identity(other.workspace, "different", "fresh"), exclusive_worker=worker)
    store.release(held.identity, evidence_ref="host:worker-stopped")
    assert (
        store.reserve(
            "coding", identity(other.workspace, "different", "fresh"), exclusive_worker=worker
        ).exclusive_worker
        == worker
    )


def test_manual_reservations_are_bound_once_to_registered_worker(host_legacy_capacity) -> None:
    store, first, second, worker = host_legacy_capacity
    p1, p2 = identity(first), identity(second)
    assert store.reserve("coding", p1).exclusive_worker is None
    store.reserve("coding", p2)
    bound = store.bind_worker(p1, worker)
    assert bound.exclusive_worker == worker and store.bind_worker(p1, worker) == bound
    with pytest.raises(capacity.CapacityExhaustedError):
        store.bind_worker(p2, worker)
    store.release(p1, evidence_ref="host:observed-no-worker")
    assert store.bind_worker(p2, worker).exclusive_worker == worker


@pytest.fixture
def host_legacy_capacity(facility: Path):
    policy(facility, 2)
    store = capacity.SharedCapacityStore.provision(facility, sqlite_adapter=SqliteAdapter())
    worker = facility.parent / "worker"
    worker.mkdir()
    return store, facility.parent / "first", facility.parent / "second", worker
