"""Physical worker dispatch from a claimed project task into a distinct engineering owner."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest
from polaris.cells.roles.runtime.internal.engineering_capacity_admission import EngineeringCapacityAdmission
from polaris.cells.roles.runtime.internal.engineering_work_worker import (
    accept_worker,
    attach_worker_runs,
    dispatch_worker,
    observe_worker,
    worker_grant,
    worker_model_bindings,
)
from polaris.cells.roles.runtime.public.contracts.engineering_run import PermissionScope, RunLimits
from polaris.cells.roles.runtime.public.engineering_service import EngineeringRunService
from polaris.cells.roles.runtime.tests.engineering_support import (
    ScriptedProvider,
    isolated_workspace as isolated_workspace,
    scripted_provider as scripted_provider,
)
from polaris.infrastructure.db.adapters.sqlite_adapter import SqliteAdapter
from polaris.kernelone.resource.shared_capacity import SharedCapacityStore


@pytest.fixture
def peers(isolated_workspace: Path, monkeypatch: pytest.MonkeyPatch):
    parent = isolated_workspace / "parent"
    child = isolated_workspace / "child"
    parent.mkdir()
    child.mkdir()
    grant = {
        "parent_instance": "project",
        "worker_instance": "laboratory",
        "parent_workspace": str(parent),
        "worker_workspace": str(child),
        "agent_id": "director-a",
        "pool_id": "physical",
        "profile_id": "worker-only",
        "models": {"director": ["synthetic", "synthetic-model"]},
        "max_seconds": 90,
        "max_output_bytes": 64000,
        "max_tool_output_bytes": 8000,
        "required_checks": [
            "python3 -c \"from pathlib import Path; assert Path('answer.txt').read_text(encoding='utf-8') == 'ready'\""
        ],
    }
    monkeypatch.setenv("KERNELONE_ENGINEERING_WORKER_PEERS", json.dumps([grant]))
    root = isolated_workspace / "capacity"
    root.mkdir(mode=0o700)
    policy = root / "policy.json"
    policy.write_text(
        json.dumps({"pools": {"physical": {"limit": 1, "source": "host:test", "aliases": []}}}), encoding="utf-8"
    )
    policy.chmod(0o600)
    store = SharedCapacityStore.provision(root, sqlite_adapter=SqliteAdapter())
    bridge = EngineeringCapacityAdmission(store)
    owner = EngineeringRunService(parent, capacity_admission=bridge)
    result = owner.publish_goal(
        workspace=parent,
        request_key="work",
        project="worker",
        goal="Create a reviewed output",
        materials=[],
        completion_criteria=[{"id": "file", "statement": "The output contains the approved value."}],
    )
    sha = result["plan_sha256"]
    owner.claim_work(
        workspace=parent,
        plan_sha256=sha,
        task_id="file",
        agent_id="director-a",
        pool_id="physical",
        slots=9,
        attempt_id="attempt-a",
        capability="verification",
    )
    parent_scope = PermissionScope(
        (parent,),
        (parent,),
        frozenset({"read_file", "write_file", "repo_tree", "execute_command", "verify_project"}),
        False,
    )
    child_scope = PermissionScope((child,), (child,), parent_scope.enabled_tools | {"edit_file"}, False)
    limits = RunLimits(time.time() + 55, 80000, 16000)

    def resolve(peer: str) -> dict[str, Any]:
        ws = {"project": parent, "laboratory": child}[peer]
        return {
            "instance_id": peer,
            "workspace": str(ws),
            "backend_url": "http://127.0.0.1:" + ("38191" if peer == "project" else "38192"),
            "backend_pid": os.getpid(),
        }

    args = {
        "plan_sha256": sha,
        "attempt_id": "attempt-a",
        "parent_instance": "project",
        "worker_instance": "laboratory",
        "resolve_peer": resolve,
    }
    return owner, child, child_scope, parent_scope, limits, args, store, grant


async def test_preflight_enforces_host_peer_and_true_shared_lease(peers, monkeypatch: pytest.MonkeyPatch):
    owner, _, _, _, _, _, store, grant = peers
    monkeypatch.delenv("KERNELONE_ENGINEERING_WORKER_PEERS")
    with pytest.raises(PermissionError):
        worker_grant("project", "laboratory")
    monkeypatch.setenv(
        "KERNELONE_ENGINEERING_WORKER_PEERS", json.dumps([{**grant, "worker_workspace": str(owner.workspace)}])
    )
    with pytest.raises((PermissionError, ValueError)):
        worker_grant("project", "laboratory")
    assert store.lookup_attempt(owner.workspace, "attempt-a").state == "reserved"


async def test_no_unknown_transport_replay_or_invented_run(peers):
    owner, _, _, parent_scope, limits, args, store, _ = peers
    count = 0

    async def lost(*unused):
        nonlocal count
        count += 1
        raise TimeoutError("loopback response unavailable")

    result = await dispatch_worker(
        owner, workspace=owner.workspace, scope=parent_scope, limits=limits, send_to_worker=lost, **args
    )
    assert result["worker"]["state"] == "unknown" and result["worker"]["run"] is None
    assert store.lookup_attempt(owner.workspace, "attempt-a").state == "unknown"
    replay = await dispatch_worker(
        owner, workspace=owner.workspace, scope=parent_scope, limits=limits, send_to_worker=lost, **args
    )
    assert replay["worker"]["run"] is None and count == 1
    projected = attach_worker_runs(
        owner.store, owner.work_plan_view(workspace=owner.workspace, plan_sha256=args["plan_sha256"])
    )
    assert projected["attempts"][0]["worker"]["run"] is None


async def test_duplicate_or_manual_observation_during_inflight_admission_does_not_cancel_the_first(peers):
    owner, _, _, parent_scope, limits, args, store, _ = peers
    entered, finish = asyncio.Event(), asyncio.Event()
    count = 0

    async def pending(*unused):
        nonlocal count
        count += 1
        entered.set()
        await finish.wait()
        raise TimeoutError("receiver unavailable")

    first = asyncio.create_task(
        dispatch_worker(
            owner, workspace=owner.workspace, scope=parent_scope, limits=limits, send_to_worker=pending, **args
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 3)
        duplicate = await dispatch_worker(
            owner, workspace=owner.workspace, scope=parent_scope, limits=limits, send_to_worker=pending, **args
        )
        assert duplicate["worker"]["state"] == "dispatching" and duplicate["worker"]["run"] is None
        status = await observe_worker(owner, workspace=owner.workspace, **args)
        assert status["worker"]["state"] == "dispatching"
        assert store.lookup_attempt(owner.workspace, "attempt-a").state == "reserved" and count == 1
    finally:
        finish.set()
    assert (await first)["worker"]["state"] == "unknown"


async def test_real_director_in_the_child_keeps_parent_policy_and_is_joined_from_its_journal(
    peers,
    scripted_provider: ScriptedProvider,
    monkeypatch: pytest.MonkeyPatch,
):
    from polaris.cells.roles.runtime.public import engineering_service

    owner, child, child_scope, parent_scope, limits, args, store, _ = peers
    # Only the finite loopback transport is available to the native K1 client.
    scripted_provider.client("openai", child, monkeypatch)
    monkeypatch.setattr(engineering_service, "_native_bindings", lambda role: (("synthetic", "synthetic-model"),))
    child_owner = EngineeringRunService(
        child, permission_resolver=lambda _: child_scope, capacity_admission=EngineeringCapacityAdmission(store)
    )
    scripted_provider.enqueue_json(
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "file1",
                                "type": "function",
                                "function": {
                                    "name": "write_file",
                                    "arguments": json.dumps({"path": "answer.txt", "content": "ready"}),
                                },
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        }
    )
    scripted_provider.enqueue_json(
        {
            "choices": [
                {"message": {"role": "assistant", "content": "The requested file is ready."}, "finish_reason": "stop"}
            ]
        }
    )
    sent = 0

    async def deliver(peer, parent_instance, plan_sha256, attempt_id):
        nonlocal sent
        sent += 1
        await accept_worker(
            child_owner, workspace=child, scope=child_scope, limits=RunLimits(time.time() + 999, 500000, 30000), **args
        )

    first = await dispatch_worker(
        owner, workspace=owner.workspace, scope=parent_scope, limits=limits, send_to_worker=deliver, **args
    )
    run = first["worker"]["run"]
    assert (run["instance"], run["workspace"]) == ("laboratory", str(child))
    if first["worker"]["state"] != "settled":
        assert worker_model_bindings(child_owner, run["run_id"], "director") == (("synthetic", "synthetic-model"),)
    await asyncio.wait_for(child_owner.wait(run["run_id"], workspace=child), 35)
    final = await observe_worker(owner, workspace=owner.workspace, **args)
    assert final["worker"]["state"] == "settled"
    assert final["worker"]["run_status"] == "completed"
    assert final["worker"]["run"] == run
    assert store.lookup_attempt(owner.workspace, "attempt-a").state == "released"
    assert (child / "answer.txt").read_text(encoding="utf-8") == "ready" and not (
        owner.workspace / "answer.txt"
    ).exists()
    saved = child_owner.store.load_run(run["run_id"], workspace=child)
    assert saved["limits"]["deadline"] <= limits.deadline
    assert saved["scope"]["write_roots"] == [str(child)] and "edit_file" not in saved["scope"]["enabled_tools"]
    assert saved["limits"]["max_output_bytes"] == 64000 and saved["limits"]["max_tool_output_bytes"] == 8000
    with pytest.raises(PermissionError):
        worker_model_bindings(child_owner, run["run_id"], "director")
    with pytest.raises(PermissionError):
        worker_model_bindings(child_owner, run["run_id"], "qa")
    replay = await dispatch_worker(
        owner, workspace=owner.workspace, scope=parent_scope, limits=limits, send_to_worker=deliver, **args
    )
    assert replay["worker"]["run"] == run and sent == 1
