"""Dispatch one reserved attempt to its authorized child. Only the child owns its engineering run."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from polaris.cells.roles.runtime.internal.engineering_io import run_owned_io
from polaris.cells.roles.runtime.internal.engineering_research_exchange import FILE_LIMIT, eligible_path
from polaris.cells.roles.runtime.internal.engineering_session import (
    EngineeringSessionConflictError,
    EngineeringSessionStore,
    existing_journal,
)
from polaris.cells.roles.runtime.internal.engineering_work_plan import (
    _changed_view,
    _document,
    _plan_transaction,
    _require_id,
    read_work_attempts,
)
from polaris.cells.roles.runtime.internal.engineering_work_worker_policy import (
    WorkerGrant as WorkerGrant,
    digest,
    restrict_child_scope,
    scope_contract,
    worker_grant as worker_grant,
)
from polaris.cells.roles.runtime.public.contracts.engineering_run import PermissionScope, RoleRunCommand, RunLimits
from polaris.cells.roles.runtime.public.engineering_resource_state import query_engineering_resource_state
from polaris.kernelone.fs import read_guarded_regular_file_snapshot

if TYPE_CHECKING:
    from polaris.cells.roles.runtime.public.engineering_service import EngineeringRunService

Resolver = Callable[[str], dict[str, Any]]
Sender = Callable[[dict[str, Any], str, str, str], Awaitable[None]]


def _bind_peers(
    owner: EngineeringRunService, workspace: Path, grant: WorkerGrant, resolve: Resolver, *, child: bool
) -> dict[str, Any]:
    owner._assert_workspace(workspace)
    caller = grant.worker_instance if child else grant.parent_instance
    remote: dict[str, Any] = {}
    for instance, ws in (
        (grant.parent_instance, grant.parent_workspace),
        (grant.worker_instance, grant.worker_workspace),
    ):
        peer = resolve(instance)
        if peer.get("instance_id") != instance or peer.get("workspace") != ws:
            raise PermissionError("registered instance differs from its host worker grant")
        if instance == caller:
            if Path(ws) != owner.workspace or peer.get("backend_pid") != os.getpid():
                raise PermissionError("worker request is not bound to this registered backend process and workspace")
        else:
            remote = peer
    return remote


def _journal(workspace: Path) -> Path:
    return workspace / ".polaris" / "runtime" / "engineering" / "sessions.sqlite3"


def _detail(db: sqlite3.Connection, plan: str, attempt: str) -> tuple[sqlite3.Row, dict[str, Any]]:
    row = db.execute(
        "SELECT task_id,agent_id,status,detail_json FROM engineering_work_attempts WHERE plan_sha256=? AND attempt_id=?",
        (plan, attempt),
    ).fetchone()
    if row is None:
        raise KeyError("worker attempt does not belong to this plan")
    return row, json.loads(row["detail_json"])


def require_worker_settled(store: EngineeringSessionStore, plan_sha256: str, attempt_id: str) -> None:
    row = next((r for r in read_work_attempts(store, plan_sha256) if r["attempt_id"] == attempt_id), {})
    state = row.get("detail_json", {}).get("worker", {}).get("state")
    if state and state != "settled":
        raise EngineeringSessionConflictError("reconcile the physical worker before changing the project attempt")


def _public(state: dict[str, Any]) -> dict[str, Any]:
    return {
        key: state.get(key)
        for key in ("state", "run", "run_status", "models", "observed_tools", "reason", "terminal_seq", "delivery_failure")
    }


def attach_worker_runs(store: EngineeringSessionStore, view: dict[str, Any]) -> dict[str, Any]:
    if not view.get("plan_sha256") or not view.get("attempts"):
        return view
    indexed = {r["attempt_id"]: w for r in read_work_attempts(store,view["plan_sha256"]) if (w:=r["detail_json"].get("worker"))}
    for attempt in view["attempts"]:
        attempt["worker_binding"]=None
        if worker := indexed.get(attempt["attempt_id"]):
            intent=worker["intent"]
            policy=intent.get("peer_policy",{})
            if policy and digest(policy)==intent["grant_sha256"] and policy.get("parent_workspace")==str(store.workspace):
                attempt["worker_binding"]={**{k:policy[k] for k in ("parent_instance","worker_instance","worker_workspace","agent_id")},"pool_id":attempt["pool_id"]}
            state={**worker["observation"],"state":worker["state"]}
            attempt["worker"] = _public(state)
            if state.get("run"):
                attempt["run"] = state["run"]
    return view


def _request_key(grant: WorkerGrant, plan: str, attempt: str) -> str:
    namespace = digest([grant.parent_workspace, _directory_identity(grant.parent_workspace),
                        grant.worker_workspace, _directory_identity(grant.worker_workspace)])
    return "~".join(("work-worker-v1", grant.parent_instance, grant.worker_instance, plan, attempt, namespace))


def _session(key: str) -> str:
    return "worker-" + hashlib.sha256(key.encode("utf-8")).hexdigest()


def _directory_identity(path: str) -> list[int]:
    stat = Path(path).stat()
    return [stat.st_dev, stat.st_ino]


def _parent_worker(grant: WorkerGrant, plan: str, attempt: str) -> dict[str, Any]:
    parent = Path(grant.parent_workspace)
    row = next((r for r in read_work_attempts(parent, plan) if r["attempt_id"] == attempt), {})
    worker = row.get("detail_json", {}).get("worker")
    if (
        not isinstance(worker, dict)
        or row.get("agent_id") != grant.agent_id
        or worker["intent"]["grant_sha256"] != digest(grant.frozen_record())
        or worker["intent"]["parent_directory"] != _directory_identity(grant.parent_workspace)
        or worker["intent"]["worker_directory"] != _directory_identity(grant.worker_workspace)
    ):
        raise PermissionError("worker intent is missing or the host's peer grant has changed")
    return worker


def worker_model_bindings(
    owner: EngineeringRunService, session_id: str, role: str
) -> tuple[tuple[str, str], ...] | None:
    """Recover the pin from the child run's persistent key, including a cold owner."""
    if not re.fullmatch(r"worker-[0-9a-f]{64}", session_id):
        return None
    key = owner.store.load_run(session_id, workspace=owner.workspace).get("request_key", "")
    parts = str(key).split("~")
    if len(parts) != 6 or parts[0] != "work-worker-v1" or _session(str(key)) != session_id:
        raise PermissionError("invalid persisted worker run identity")
    _, parent, child, plan, attempt, _namespace = parts
    grant = worker_grant(parent, child)
    worker = _parent_worker(grant, plan, attempt)
    if (
        Path(grant.worker_workspace) != owner.workspace
        or _request_key(grant,plan,attempt) != key
        or worker["intent"]["key"] != key
        or role not in grant.models
        or worker["state"] == "settled"
        or time.time() >= worker["intent"]["deadline"]
    ):
        raise PermissionError("this role/model has no active frozen worker grant")
    _check_lease(owner,grant,plan,attempt,{"reserved","occupied","unknown"})
    return (grant.models[role],)


def _check_lease(owner: EngineeringRunService, grant: WorkerGrant, plan: str, attempt: str, states: set[str], *, bound: bool = True) -> None:
    bridge = owner._capacity_admission
    if bridge is None:
        raise PermissionError("worker execution requires a host-managed shared capacity lease")
    lease = bridge.worker_lease(workspace=Path(grant.parent_workspace), plan_sha256=plan, attempt_id=attempt)
    if lease is None or lease.pool_id != bridge.canonical_pool(grant.pool_id) or lease.state not in states or (bound and str(lease.exclusive_worker)!=grant.worker_workspace):
        raise PermissionError("worker does not hold the required shared capacity lease")


def _reserve_intent(
    owner: EngineeringRunService, grant: WorkerGrant, plan: str, attempt: str, scope: PermissionScope, limits: RunLimits
) -> bool:
    _require_id(plan, "plan")
    _require_id(attempt, "attempt")
    with owner.store.acquire_workspace(owner.workspace), _plan_transaction(owner.store, plan) as db:
        row, detail = _detail(db, plan, attempt)
        if "worker" in detail:
            if detail["worker"]["intent"]["grant_sha256"] != digest(grant.frozen_record()):
                raise EngineeringSessionConflictError("attempt belongs to a different frozen worker grant")
            return False
        _check_lease(owner, grant, plan, attempt, {"reserved"}, bound=False)
        if row["status"] != "reserved" or row["agent_id"] != grant.agent_id:
            raise PermissionError("worker requires its own current reserved attempt")
        document = _document(db, plan)
        task = next(t for t in document["tasks"] if t["id"] == row["task_id"])
        if task["kind"] == "acceptance":
            raise PermissionError("an acceptance task belongs to independent QA")
        missing = [name for name in task["inputs"] if name not in grant.inputs]
        if missing:
            raise PermissionError("worker has no host-approved frozen inputs for this task")
        key = _request_key(grant, plan, attempt)
        deadline = min(
            limits.deadline if limits.deadline is not None else float("inf"), time.time() + grant.max_seconds
        )
        if deadline <= time.time():
            raise PermissionError("worker dispatch deadline expired")
        materials = {name: grant.inputs[name].model_dump() for name in task["inputs"]}
        instruction = (
            "Implement only this work-plan task in the bound worker workspace. Use the supplied frozen inputs and satisfy the stated completion condition.\n"
            + json.dumps(
                {"project": document["project"], "goal": document["pm"]["goal"], "task": task, "materials": materials},
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        intent = {
            "key": key,
            "parent_instance": grant.parent_instance,
            "worker_instance": grant.worker_instance,
            "parent_directory": _directory_identity(grant.parent_workspace),
            "worker_directory": _directory_identity(grant.worker_workspace),
            "workspace": grant.worker_workspace,
            "task_id": row["task_id"],
            "grant_sha256": digest(grant.frozen_record()),
            "peer_policy": grant.frozen_record(),
            "instruction": instruction,
            "inputs": materials,
            "scope": scope_contract(scope, owner.workspace),
            "deadline": deadline,
            "output": min(limits.max_output_bytes, grant.max_output_bytes),
            "tool_output": min(limits.max_tool_output_bytes, grant.max_tool_output_bytes),
            "outputs": task["outputs"],
        }
        bridge=owner._capacity_admission
        assert bridge is not None
        bridge.bind_worker(workspace=owner.workspace,plan_sha256=plan,attempt_id=attempt,worker_workspace=Path(grant.worker_workspace))
        detail["worker"] = {"intent": intent, "state": "dispatching", "observation": {}}
        db.execute(
            "UPDATE engineering_work_attempts SET detail_json=? WHERE attempt_id=?",
            (json.dumps(detail, ensure_ascii=False), attempt),
        )
        _changed_view(owner.store, db, plan, attempt_id=attempt, transition="worker_dispatch_intent")
        return True


async def accept_worker(
    owner: EngineeringRunService,
    *,
    workspace: Path,
    plan_sha256: str,
    attempt_id: str,
    parent_instance: str,
    worker_instance: str,
    scope: PermissionScope,
    limits: RunLimits,
    resolve_peer: Resolver,
) -> dict[str, Any]:
    grant = worker_grant(parent_instance, worker_instance)
    await run_owned_io(partial(_bind_peers, owner, workspace, grant, resolve_peer, child=True))
    worker = await run_owned_io(partial(_parent_worker, grant, plan_sha256, attempt_id))
    intent = worker["intent"]
    key = _request_key(grant, plan_sha256, attempt_id)
    if intent["key"] != key or intent["workspace"] != str(owner.workspace):
        raise PermissionError("worker intent does not authorize this child")
    existing = await run_owned_io(partial(owner.find_request, key, workspace=workspace))
    if existing is not None:
        if existing["session_id"] != _session(key):
            raise EngineeringSessionConflictError("worker request key was used by another session")
        return {"session_id": existing["session_id"], "replayed": True}
    if worker["state"] != "dispatching":
        raise EngineeringSessionConflictError("a settled or uncertain dispatch cannot start a new run")
    await run_owned_io(partial(_check_lease, owner, grant, plan_sha256, attempt_id, {"reserved"}))
    effective = restrict_child_scope(scope, workspace, intent["scope"])
    if owner._require_qa and "qa" not in grant.models:
        raise PermissionError("the worker requires an independently authorized QA binding")
    for item in intent["inputs"].values():
        path = item["path"]
        if not eligible_path(workspace, path, effective, write=False) or eligible_path(
            workspace, path, effective, write=True
        ):
            raise PermissionError("worker input is not inside its read-only scope")
        snap = await run_owned_io(partial(read_guarded_regular_file_snapshot, workspace, path, FILE_LIMIT))
        if hashlib.sha256(snap.content).hexdigest() != item["sha256"]:
            raise PermissionError("worker input differs from its frozen manifest")
    deadline = min(float(intent["deadline"]), limits.deadline if limits.deadline is not None else float("inf"))
    if time.time() >= deadline:
        raise PermissionError("worker deadline expired before launch")
    child_limits = RunLimits(
        deadline,
        min(limits.max_output_bytes, intent["output"]),
        min(limits.max_tool_output_bytes, intent["tool_output"]),
    )
    session = await owner.start(
        RoleRunCommand(_session(key), "director", intent["instruction"], workspace, "direct", grant.required_checks),
        scope=effective,
        limits=child_limits,
        request_key=key,
        permission_profile_id=grant.profile_id,
    )
    return {"session_id": session, "replayed": False}


def _observation(grant: WorkerGrant, intent: dict[str, Any]) -> dict[str, Any]:
    child = Path(grant.worker_workspace)
    key = intent["key"]
    observed = query_engineering_resource_state(child, request_key=key)
    if observed.get("status") != "readable" or observed.get("run_id") != _session(key):
        return {"state": "unknown", "reason": "child run has not been independently confirmed"}
    session = _session(key)
    with existing_journal(child, _journal(child)) as (db, _):
        row = db.execute(
            """SELECT workspace,role,instruction,workflow,required_checks,permission_profile_id,status
            FROM runs WHERE session_id=? AND request_key=? AND engine_version='engineering_v2'""",
            (session, key),
        ).fetchone()
        if (
            row is None
            or row["workspace"] != str(child)
            or row["role"] != "director"
            or row["workflow"] != "direct"
            or row["instruction"] != intent["instruction"]
            or row["permission_profile_id"] != grant.profile_id
            or json.loads(row["required_checks"]) != list(grant.required_checks)
        ):
            return {"state": "unknown", "reason": "child run identity differs from its frozen dispatch"}
        started = db.execute(
            "SELECT seq FROM events WHERE session_id=? AND kind='run_started' ORDER BY seq LIMIT 1", (session,)
        ).fetchone()
        if not started:
            return {"state": "unknown", "reason": "child has not recorded run_started"}
        actual = db.execute(
            """SELECT DISTINCT role,json_extract(payload,'$.provider_id'),json_extract(payload,'$.model')
                FROM events WHERE session_id=? AND kind='llm_request_observed' AND json_extract(payload,'$.snapshot_status')='available'""",
            (session,),
        ).fetchall()
        models = [{"role": r, "provider_id": p, "model": m} for r, p, m in actual if p and m]
        tools = db.execute(
            "SELECT COUNT(*) FROM events WHERE session_id=? AND kind='tool_observed' AND role='director' AND json_extract(payload,'$.ok')=1",
            (session,),
        ).fetchone()[0]
        status = row["status"]
    terminal = observed.get("latest_terminal") or {}
    settled = bool(observed.get("safe_to_stop") and terminal.get("payload", {}).get("status") == status)
    return {
        "state": "settled" if settled else "running" if status == "running" else "unknown",
        "run": {"instance": grant.worker_instance, "workspace": str(child), "run_id": session},
        "run_status": status,
        "models": models,
        "observed_tools": tools,
        "terminal_seq": terminal.get("seq") if settled else None,
    }


def _reconcile(
    owner: EngineeringRunService,
    grant: WorkerGrant,
    plan: str,
    attempt: str,
    *,
    finished_send: bool = False,
    child_live: bool = True,
    delivery_failure: str | None = None,
) -> dict[str, Any]:
    with owner.store.acquire_workspace(owner.workspace):
        worker = _parent_worker(grant, plan, attempt)
        if worker["state"] == "settled":
            return {"attempt_id": attempt, "worker": _public({**worker["observation"], "state": "settled"})}
        report = _observation(grant, worker["intent"])
        if note := delivery_failure or worker["observation"].get("delivery_failure"):
            report["delivery_failure"] = note
        if (
            not report.get("run")
            and worker["state"] == "dispatching"
            and not finished_send
            and time.time() < worker["intent"]["deadline"]
        ):
            return {"attempt_id": attempt, "worker": _public({"state": "dispatching"})}
        if report["state"] == "running" and not child_live:
            report.update(state="unknown", reason="the child has no live registered listener")
        bridge = owner._capacity_admission
        if bridge is None:
            raise PermissionError("physical worker reconciliation requires the shared capacity store")
        ref = f"worker:{_session(worker['intent']['key'])}:{report['state']}:{report.get('terminal_seq') or 0}"
        if report["state"] == "settled":
            transition = bridge.release_worker
        elif report["state"] == "running":
            transition = bridge.occupy_worker
        else:
            transition = bridge.unknown_worker
        transition(workspace=owner.workspace, plan_sha256=plan, attempt_id=attempt, evidence_ref=ref)
        if worker["state"] != report["state"] or worker.get("observation") != report:
            with _plan_transaction(owner.store, plan) as db:
                _, detail = _detail(db, plan, attempt)
                detail["worker"].update(state=report["state"], observation=report)
                db.execute(
                    "UPDATE engineering_work_attempts SET detail_json=? WHERE attempt_id=?",
                    (json.dumps(detail, ensure_ascii=False), attempt),
                )
                _changed_view(owner.store, db, plan, attempt_id=attempt, transition="worker_" + report["state"])
        return {"attempt_id": attempt, "worker": _public(report)}


async def observe_worker(
    owner: EngineeringRunService,
    *,
    workspace: Path,
    plan_sha256: str,
    attempt_id: str,
    parent_instance: str,
    worker_instance: str,
    resolve_peer: Resolver,
) -> dict[str, Any]:
    owner._assert_workspace(workspace)
    rows=await run_owned_io(partial(read_work_attempts,owner.store,plan_sha256))
    row=next((r for r in rows if r["attempt_id"]==attempt_id),{})
    intent=row.get("detail_json",{}).get("worker",{}).get("intent",{})
    if (intent.get("parent_instance")!=parent_instance or intent.get("worker_instance")!=worker_instance
        or not isinstance(intent.get("peer_policy"),dict)):
        raise PermissionError("there is no frozen worker dispatch for this target")
    # Revocation blocks further model calls. Reconciliation of an already authorized
    # effect still uses its original registered workspace and directory identity.
    grant=WorkerGrant.model_validate(intent["peer_policy"])
    parent = await run_owned_io(partial(resolve_peer, parent_instance))
    if (
        parent.get("backend_pid") != os.getpid()
        or parent.get("workspace") != str(workspace)
        or str(workspace) != grant.parent_workspace
    ):
        raise PermissionError("observation is outside the registered parent")
    try:
        peer = await run_owned_io(partial(resolve_peer, worker_instance))
        live = peer.get("workspace") == grant.worker_workspace
    except (OSError, KeyError, ValueError, RuntimeError):
        live = False
    return await run_owned_io(partial(_reconcile, owner, grant, plan_sha256, attempt_id, child_live=live))


async def dispatch_worker(
    owner: EngineeringRunService,
    *,
    workspace: Path,
    plan_sha256: str,
    attempt_id: str,
    parent_instance: str,
    worker_instance: str,
    scope: PermissionScope,
    limits: RunLimits,
    resolve_peer: Resolver,
    send_to_worker: Sender,
) -> dict[str, Any]:
    grant = worker_grant(parent_instance, worker_instance)
    peer = await run_owned_io(partial(_bind_peers, owner, workspace, grant, resolve_peer, child=False))
    fresh = await run_owned_io(partial(_reserve_intent, owner, grant, plan_sha256, attempt_id, scope, limits))
    delivery_failure = None
    if fresh:
        try:
            await send_to_worker(peer, parent_instance, plan_sha256, attempt_id)
        except asyncio.CancelledError:
            await run_owned_io(partial(_reconcile, owner, grant, plan_sha256, attempt_id, finished_send=True, delivery_failure="cancelled"))
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            # A transport error cannot establish whether the child started. Only
            # the child journal may turn this persisted intent into a run binding.
            status = getattr(exc, "status_code", None)
            code = getattr(exc,"category","")
            delivery_failure = f"HTTP {status} ({code})" if type(status) is int and re.fullmatch(r"[a-z_]{1,32}", str(code)) else f"HTTP {status}" if type(status) is int else type(exc).__name__
    return await run_owned_io(partial(_reconcile, owner, grant, plan_sha256, attempt_id, finished_send=fresh, delivery_failure=delivery_failure))
