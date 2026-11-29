"""Bounded dispatch of published, ready work to explicitly delegated managed workers."""

from __future__ import annotations

import hashlib
import json
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from polaris.cells.roles.runtime.internal.engineering_io import run_owned_io
from polaris.cells.roles.runtime.internal.engineering_research_exchange import FILE_LIMIT, eligible_path
from polaris.cells.roles.runtime.internal.engineering_session import existing_journal
from polaris.cells.roles.runtime.internal.engineering_work_worker import _bind_peers
from polaris.cells.roles.runtime.internal.engineering_work_worker_policy import (
    WorkerGrant, eligible_worker_grants, scope_contract, worker_grant,
)
from polaris.cells.roles.runtime.public.contracts.engineering_run import PermissionScope, RunLimits
from polaris.kernelone.fs import read_guarded_regular_file_snapshot

if TYPE_CHECKING:
    from polaris.cells.roles.runtime.public.engineering_service import EngineeringRunService

# A bounded user command may start distinct workers. Long histories and other
# blocked tasks stay in the selected plan snapshot.
_BATCH_LIMIT = 16
_RESULT_LIMIT = 32
_delegated_claim: ContextVar[WorkerGrant | None] = ContextVar("engineering_plan_delegated_claim", default=None)


def current_delegated_claim() -> WorkerGrant | None:
    return _delegated_claim.get()


def _claim(owner: EngineeringRunService, grant: WorkerGrant, task: dict[str, Any], plan: str, attempt: str) -> None:
    if not grant.auto_claim or worker_grant(grant.parent_instance, grant.worker_instance) != grant:
        raise PermissionError("current host no longer delegates this worker claim")
    token = _delegated_claim.set(grant)
    try:
        owner.claim_work(
            workspace=owner.workspace, plan_sha256=plan, task_id=task["id"], attempt_id=attempt,
            agent_id=grant.agent_id, pool_id=grant.pool_id, slots=None,
            capability=task.get("required_capability") or task["kind"],
            permission=task.get("required_permission"), device=task.get("required_device"),
        )
    finally:
        _delegated_claim.reset(token)


def _allowed(task: dict[str, Any], grant: WorkerGrant) -> bool:
    return (
        (task.get("required_capability") or task["kind"]) in grant.capabilities
        and (not task.get("required_permission") or task["required_permission"] in grant.permissions)
        and (not task.get("required_device") or task["required_device"] in grant.devices)
        and all(name in grant.inputs for name in task["inputs"])
        and all(name in grant.outputs for name in task["outputs"])
    )


def _preflight(
    owner: EngineeringRunService, grant: WorkerGrant, task: dict[str, Any], scope: PermissionScope,
    resolve_peer: Callable[[str], dict[str, Any]],
) -> None:
    _bind_peers(owner, owner.workspace, grant, resolve_peer, child=False)
    scope_contract(scope, owner.workspace)
    child = Path(grant.worker_workspace)
    with existing_journal(child, child / ".polaris" / "runtime" / "engineering" / "sessions.sqlite3") as (db, _):
        if db.execute("SELECT 1 FROM runs WHERE status IN ('pending','running','cancelling') LIMIT 1").fetchone():
            raise ValueError("worker has an active engineering run")
    for name in task["inputs"]:
        item = grant.inputs[name]
        if not eligible_path(owner.workspace, item.path, scope, write=False) or eligible_path(owner.workspace, item.path, scope, write=True):
            raise PermissionError("input is not covered by the host read-only grant")
        snapshot = read_guarded_regular_file_snapshot(child, item.path, FILE_LIMIT)
        if hashlib.sha256(snapshot.content).hexdigest() != item.sha256:
            raise ValueError("worker input digest differs from the frozen grant")
    if any(not eligible_path(owner.workspace, grant.outputs[name], scope, write=True) for name in task["outputs"]):
        raise PermissionError("worker output exceeds the host write grant")


def _attempt_key(plan: str, task: str, generation: int) -> str:
    raw = json.dumps([plan, task, generation], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return "dispatch-" + hashlib.sha256(raw).hexdigest()


async def dispatch_ready(
    owner: EngineeringRunService, *, workspace: Path, plan_sha256: str,
    local_instance: Callable[[Path], str], resolve_profile: Callable[[str], PermissionScope], limits: RunLimits,
    resolve_peer: Callable[[str], dict[str, Any]],
    send_to_worker: Callable[[dict[str, Any], str, str, str], Awaitable[None]],
) -> dict[str, Any]:
    owner._assert_workspace(workspace)
    load = partial(owner.work_plan_view, workspace=workspace, plan_sha256=plan_sha256)
    view = await run_owned_io(load)
    tasks = {task["id"]: task for task in view["tasks"]}
    ready = [task for task in tasks.values() if task["status"] == "ready" and task["kind"] not in {"integration", "acceptance"}]
    rows: list[dict[str, Any]] = []
    counts = {"ready": len(ready), "commands": 0, "observations": 0, "skipped": 0, "unknown": 0, "failed": 0, "omitted": 0}
    result = {"plan_sha256": plan_sha256, "request_key": view["request_key"], "results": rows, "counts": counts, "view": view}
    if view.get("planning", {}).get("source") != "pm_ce":
        return {**result, "status": "blocked", "reason": "pm_ce_plan_required"}
    if owner._capacity_admission is None:
        return {**result, "status": "blocked", "reason": "managed_capacity_required"}
    try:
        parent = await run_owned_io(partial(local_instance, workspace))
        grants = await run_owned_io(partial(eligible_worker_grants, parent, workspace))
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        return {**result, "status": "blocked", "reason": "worker_authority_unavailable", "detail": str(error)[:240]}
    by_worker = {grant.worker_instance: grant for grant in grants}
    used: set[str] = set()

    def record(task_id: str, status: str, reason: str | None = None, **facts: Any) -> None:
        if status in {"skipped", "unknown", "failed"}:
            counts[status] += 1
        if len(rows) < _RESULT_LIMIT:
            rows.append({"task_id": task_id, "status": status, "reason": reason, **facts})
        else:
            counts["omitted"] += 1

    async def act(task: dict[str, Any], grant: WorkerGrant, attempt: str, *, observe: bool, claim: bool) -> None:
        identity = {"attempt_id": attempt, "agent_id": grant.agent_id, "worker_instance": grant.worker_instance}
        named = dict(workspace=workspace, plan_sha256=plan_sha256, attempt_id=attempt,
                     parent_instance=parent, worker_instance=grant.worker_instance, resolve_peer=resolve_peer)
        stage = "observation" if observe else "preflight"
        try:
            if observe:
                counts["observations"] += 1
                reply = await owner.observe_work_worker(**named)
            else:
                scope = await run_owned_io(partial(resolve_profile, grant.profile_id))
                if claim:
                    await run_owned_io(partial(_preflight, owner, grant, task, scope, resolve_peer))
                    stage = "claim"
                    await run_owned_io(partial(_claim, owner, grant, task, plan_sha256, attempt))
                stage = "dispatch"
                counts["commands"] += 1
                reply = await owner.dispatch_work_worker(**named, scope=scope, limits=limits, send_to_worker=send_to_worker)
            evidence = reply["worker"]
            record(task["id"], str(evidence["state"]), evidence.get("reason"), **identity, run=evidence.get("run"),
                   action="observe" if observe else "dispatch")
        except (OSError, RuntimeError, ValueError, KeyError) as error:
            status = "unknown" if stage in {"dispatch", "observation"} else "skipped"
            record(task["id"], status, stage + "_unavailable", **identity, detail=str(error)[:240])

    generations = Counter(attempt["task_id"] for attempt in view["attempts"])
    for attempt in view["attempts"]:
        auto = attempt.get("auto_dispatch")
        if not auto or attempt["status"] not in {"reserved", "unknown"}:
            continue
        worker = auto["worker_instance"]
        used.add(worker)
        grant = by_worker.get(worker)
        if grant is None or grant.agent_id != attempt["agent_id"]:
            record(attempt["task_id"], "skipped", "worker_delegation_unavailable", attempt_id=attempt["attempt_id"])
            continue
        if attempt["status"] == "unknown" and not attempt.get("worker"):
            record(attempt["task_id"], "unknown", "prior_effect_unresolved", attempt_id=attempt["attempt_id"])
            continue
        if counts["observations"] + counts["commands"] >= _BATCH_LIMIT or (limits.deadline is not None and time.time() >= limits.deadline):
            record(attempt["task_id"], "skipped", "batch_limit_or_deadline")
            continue
        await act(tasks[attempt["task_id"]], grant, attempt["attempt_id"], observe=bool(attempt.get("worker")), claim=False)

    starts = view.get("starts") if isinstance(view.get("starts"), dict) else {}
    confirmed = starts.get("confirmed")
    paired = {
        str(item.get("task_id")): str(item.get("worker_instance"))
        for item in (starts.get("pairs") or [])
        if type(confirmed) is int and isinstance(item, dict) and item.get("task_id") and item.get("worker_instance")
    }
    active = [task for task in tasks.values() if task["status"] in {"claimed", "submitted", "unknown"}]
    for task in ready:
        if counts["observations"] + counts["commands"] >= _BATCH_LIMIT or (limits.deadline is not None and time.time() >= limits.deadline):
            record(task["id"], "skipped", "batch_limit_or_deadline")
            continue
        if task["waiting_on"] or any(task["write_boundary"] == other["write_boundary"] or
            set(task["exclusive_resources"]).intersection(other["exclusive_resources"]) for other in active):
            record(task["id"], "skipped", "dependency_or_write_boundary")
            continue
        worker = paired.get(task["id"])
        grant = by_worker.get(worker) if worker and worker not in used else None
        if type(confirmed) is not int:
            record(task["id"], "skipped", "start_not_confirmed")
            continue
        if grant is None or not _allowed(task, grant):
            record(task["id"], "skipped", "no_confirmed_start_pair")
            continue
        used.add(grant.worker_instance)
        attempt = _attempt_key(plan_sha256, task["id"], generations[task["id"]])
        await act(task, grant, attempt, observe=False, claim=True)
    result["view"] = await run_owned_io(load)
    if not grants and (ready or used):
        return {**result, "status": "blocked", "reason": "no_delegated_workers"}
    return {**result, "status": "partial" if counts["skipped"] or counts["unknown"] or counts["failed"] else ("processed" if rows else "idle"),
            "reason": None}
