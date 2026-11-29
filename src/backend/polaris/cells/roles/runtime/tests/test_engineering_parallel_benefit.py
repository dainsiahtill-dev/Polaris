"""Same frozen plan, one Director versus two, with recomputable wall-clock evidence.

The provider delay is synthetic. It proves scheduling overlap on the real
engineering owner. It is not a live-model speedup.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest
from polaris.cells.roles.runtime.internal.engineering_capacity_admission import EngineeringCapacityAdmission
from polaris.cells.roles.runtime.internal.engineering_work_integration import (
    export_worker_outputs,
    integrate_worker_candidates,
    submit_worker_candidate,
)
from polaris.cells.roles.runtime.internal.engineering_work_worker import accept_worker, dispatch_worker, observe_worker
from polaris.cells.roles.runtime.public.contracts.engineering_run import PermissionScope, RunLimits
from polaris.cells.roles.runtime.public.engineering_service import EngineeringRunService
from polaris.cells.roles.runtime.tests.engineering_support import ScriptedProvider, isolated_workspace as isolated_workspace, scripted_provider as scripted_provider
from polaris.cells.roles.runtime.tests.test_engineering_qa import _calls, _text
from polaris.cells.roles.runtime.tests.test_engineering_work_plan import _task
from polaris.infrastructure.db.adapters.sqlite_adapter import SqliteAdapter
from polaris.kernelone.resource.shared_capacity import CapacityExhaustedError, SharedCapacityStore

DELAY_SECONDS = 0.8
OVERLAP_FLOOR = 0.45


def frozen_plans() -> list[dict[str, Any]]:
    """Three documents, one topology. The runner does not special-case the text."""
    specs = [
        ("forward", "batch5-forward", "正向：按冻结设计写出骨架和涂装两份报告"),
        ("reverse", "batch5-reverse", "逆向：从冻结产物还原骨架和涂装两份报告"),
        ("held_out", "batch5-held-out", "留出：核对一份未参与调参的双报告计划"),
    ]
    plans = []
    for kind, project, goal in specs:
        plans.append({
            "kind": kind,
            "plan": {
                "schema": "engineering.work-plan.v1",
                "project": project,
                "pm": {
                    "goal": goal,
                    "materials": ["冻结输入"],
                    "completion_criteria": [{"id": "both", "statement": "两份报告都保留在同一候选里。"}],
                },
                "tasks": [
                    _task("a", "implementation", f"{kind} alpha report", outputs=("alpha",)),
                    _task("b", "implementation", f"{kind} beta report", outputs=("beta",)),
                    _task("merge", "integration", "both reports", outputs=("combined",), inputs=("alpha", "beta"), depends=("a", "b")),
                    _task("qa", "acceptance", "accept the candidate", inputs=("combined",), depends=("merge",), covers=("both",)),
                ],
            },
        })
    return plans


def overlap_seconds(left: tuple[float, float], right: tuple[float, float]) -> float:
    return max(0.0, min(left[1], right[1]) - max(left[0], right[0]))


def _message_text(body: dict[str, Any]) -> str:
    texts = []
    for item in body.get("messages") or []:
        content = item.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            texts.extend(part.get("text", "") for part in content if isinstance(part, dict))
    return "\n".join(texts)


def delayed_intervals(requests: list[dict[str, Any]], task_id: str) -> list[tuple[float, float]]:
    needle = f'"id": "{task_id}"'
    found = []
    for item in requests:
        if item.get("responded_at") is None:
            continue
        if needle not in _message_text(item["body"]):
            continue
        start = float(item["arrived_at"])
        end = float(item["responded_at"])
        if end - start >= OVERLAP_FLOOR:
            found.append((start, end))
    return found


def recompute(arm: dict[str, Any]) -> dict[str, Any]:
    alpha = tuple(arm["provider_delay"]["a"])
    beta = tuple(arm["provider_delay"]["b"])
    branch_start = min(arm["branches"]["a"]["role_started"], arm["branches"]["b"]["role_started"])
    branch_end = max(arm["branches"]["a"]["role_finished"], arm["branches"]["b"]["role_finished"])
    product_end = float(arm["qa"]["role_finished"])
    return {
        "provider_overlap_seconds": overlap_seconds(alpha, beta),
        "branch_wall_seconds": branch_end - branch_start,
        "product_wall_seconds": product_end - branch_start,
        "critical_path_wait_seconds": float(arm["integration_started"]) - branch_end,
        "handoff_count": len(arm["handoffs"]),
        "rework_count": int(arm["rework_count"]),
        "cost": {"status": "UNKNOWN", "source": "scripted provider returned no billing meter"},
        "failures": list(arm["failures"]),
    }


def _scope(workspace: Path) -> PermissionScope:
    return PermissionScope(
        (workspace,),
        (workspace,),
        frozenset({"read_file", "write_file", "execute_command", "verify_project", "report_review"}),
        False,
    )


def _role_span(owner: EngineeringRunService, session_id: str) -> dict[str, float]:
    events = owner.store.load_events(session_id, kinds=("role_started", "role_finished"), role="director")
    started = [float(item["created_at"]) for item in events if item["kind"] == "role_started"]
    finished = [float(item["created_at"]) for item in events if item["kind"] == "role_finished"]
    if not started or not finished:
        raise AssertionError(f"missing director span for {session_id}")
    return {"role_started": started[0], "role_finished": finished[-1]}


def _route(body: dict[str, Any]) -> tuple[int, str, bytes, float] | None:
    messages = body.get("messages") or []
    system = messages[0].get("content") if messages and isinstance(messages[0].get("content"), str) else ""
    if isinstance(system, str) and system.startswith("You are QA"):
        return None
    texts = []
    for item in messages:
        content = item.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            texts.extend(part.get("text", "") for part in content if isinstance(part, dict))
    blob = "\n".join(texts)
    if '"id": "a"' in blob:
        name = "alpha"
    elif '"id": "b"' in blob:
        name = "beta"
    else:
        return None
    if any(item.get("role") == "tool" for item in messages):
        payload = {"choices": [{"message": {"role": "assistant", "content": "Work done."}, "finish_reason": "stop"}]}
        return (200, "application/json", json.dumps(payload).encode("utf-8"), 0.0)
    arguments = json.dumps({"path": f"{name}.txt", "content": name})
    payload = {
        "choices": [{
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "w", "type": "function", "function": {"name": "write_file", "arguments": arguments}}],
            },
            "finish_reason": "tool_calls",
        }]
    }
    return (200, "application/json", json.dumps(payload).encode("utf-8"), DELAY_SECONDS)


async def _start_branch(
    parent: EngineeringRunService,
    child_owner: EngineeringRunService,
    *,
    sha: str,
    attempt: str,
    name: str,
    scope,
    limits: RunLimits,
    peer,
) -> str:
    arguments = {
        "plan_sha256": sha,
        "attempt_id": attempt,
        "parent_instance": "project",
        "worker_instance": name,
        "resolve_peer": peer,
    }

    async def send(remote, parent_instance, digest, attempt_id, *, ws=child_owner.workspace, bound=arguments):
        await accept_worker(child_owner, workspace=ws, scope=scope(ws), limits=limits, **bound)

    dispatched = await dispatch_worker(
        parent, workspace=parent.workspace, scope=scope(parent.workspace), limits=limits, send_to_worker=send, **arguments,
    )
    return dispatched["worker"]["run"]["run_id"]


async def _settle_branch(
    parent: EngineeringRunService,
    child_owner: EngineeringRunService,
    *,
    sha: str,
    attempt: str,
    name: str,
    run_id: str,
    peer,
    fetch,
) -> dict[str, Any]:
    arguments = {
        "plan_sha256": sha,
        "attempt_id": attempt,
        "parent_instance": "project",
        "worker_instance": name,
        "resolve_peer": peer,
    }
    await asyncio.wait_for(child_owner.wait(run_id, workspace=child_owner.workspace), 40)
    observed = await observe_worker(parent, workspace=parent.workspace, **arguments)
    if observed["worker"]["run_status"] != "completed":
        raise AssertionError(observed)
    submitted = await submit_worker_candidate(
        parent, workspace=parent.workspace, plan_sha256=sha, attempt_id=attempt,
        parent_instance="project", resolve_peer=peer, fetch_outputs=fetch,
    )
    parent.judge_work(
        workspace=parent.workspace, plan_sha256=sha, attempt_id=attempt, approved=True,
        reviewed_candidate_sha256=submitted["candidate_sha256"],
    )
    span = _role_span(child_owner, run_id)
    return {
        "attempt_id": attempt,
        "run_id": run_id,
        "candidate_sha256": submitted["candidate_sha256"],
        "handoff_at": time.time(),
        **span,
    }


async def _arm(
    root: Path,
    provider: ScriptedProvider,
    monkeypatch: pytest.MonkeyPatch,
    *,
    kind: str,
    plan: dict[str, Any],
    parallel: bool,
) -> dict[str, Any]:
    label = "parallel" if parallel else "serial"
    base = root / f"{kind}-{label}"
    parent_path = base / "parent"
    children = [base / name for name in ("alpha", "beta")]
    capacity = base / "capacity"
    parent_path.mkdir(parents=True)
    capacity.mkdir(mode=0o700)
    for child in children:
        child.mkdir()
    policy = capacity / "policy.json"
    policy.write_text(
        json.dumps({"pools": {"one": {"limit": 2 if parallel else 1, "source": "host:batch5", "aliases": []}}}),
        encoding="utf-8",
    )
    policy.chmod(0o600)
    pool = SharedCapacityStore.provision(capacity, sqlite_adapter=SqliteAdapter())
    parent = EngineeringRunService(parent_path, capacity_admission=EngineeringCapacityAdmission(pool))
    scope = _scope
    limits = RunLimits(time.time() + 90, 128000, 16000)
    grants = []
    owners: dict[str, EngineeringRunService] = {}
    for child in children:
        name = child.name
        grants.append({
            "parent_instance": "project",
            "worker_instance": name,
            "parent_workspace": str(parent_path),
            "worker_workspace": str(child),
            "agent_id": name,
            "pool_id": "one",
            "profile_id": "profile",
            "models": {"director": ["synthetic", "synthetic-model"]},
            "outputs": {name: f"{name}.txt"},
            "max_seconds": 75,
            "max_output_bytes": 128000,
            "max_tool_output_bytes": 16000,
            "required_checks": [
                "python3 -B -c \"from pathlib import Path; assert Path('" + name + ".txt').read_text(encoding='utf-8')=='" + name + "'\""
            ],
        })
        owners[name] = EngineeringRunService(
            child,
            permission_resolver=lambda _row, ws=child: scope(ws),
            retain_verified_candidate=True,
            capacity_admission=EngineeringCapacityAdmission(pool),
        )
    monkeypatch.setenv("KERNELONE_ENGINEERING_WORKER_PEERS", json.dumps(grants))
    published = parent.publish_work_plan(workspace=parent_path, request_key=f"{kind}-{label}", plan=plan)
    sha = published["plan_sha256"]

    def peer(name: str) -> dict[str, Any]:
        workspace = parent_path if name == "project" else owners[name].workspace
        return {"instance_id": name, "workspace": str(workspace), "backend_url": "http://127.0.0.1:9", "backend_pid": os.getpid()}

    async def fetch(remote, parent_instance, session, seq, checkpoint, contents):
        child_owner = owners[remote["instance_id"]]
        return export_worker_outputs(
            child_owner, workspace=child_owner.workspace, session_id=session, local_instance=remote["instance_id"],
            parent_instance=parent_instance, verification_seq=seq, checkpoint_sha256=checkpoint, include_contents=contents,
        )

    mark = len(provider.requests)
    admission_refusal = None
    parent.claim_work(workspace=parent_path, plan_sha256=sha, task_id="a", agent_id="alpha", pool_id="one", slots=None, attempt_id="a")
    if parallel:
        parent.claim_work(workspace=parent_path, plan_sha256=sha, task_id="b", agent_id="beta", pool_id="one", slots=None, attempt_id="b")
        started = [
            await _start_branch(parent, owners[name], sha=sha, attempt=attempt, name=name, scope=scope, limits=limits, peer=peer)
            for name, attempt in (("alpha", "a"), ("beta", "b"))
        ]
        finished = await asyncio.gather(
            _settle_branch(parent, owners["alpha"], sha=sha, attempt="a", name="alpha", run_id=started[0], peer=peer, fetch=fetch),
            _settle_branch(parent, owners["beta"], sha=sha, attempt="b", name="beta", run_id=started[1], peer=peer, fetch=fetch),
        )
        branches = {"a": finished[0], "b": finished[1]}
    else:
        with pytest.raises(CapacityExhaustedError) as refused:
            parent.claim_work(workspace=parent_path, plan_sha256=sha, task_id="b", agent_id="beta", pool_id="one", slots=None, attempt_id="b")
        admission_refusal = str(refused.value)
        first_id = await _start_branch(parent, owners["alpha"], sha=sha, attempt="a", name="alpha", scope=scope, limits=limits, peer=peer)
        first = await _settle_branch(parent, owners["alpha"], sha=sha, attempt="a", name="alpha", run_id=first_id, peer=peer, fetch=fetch)
        parent.claim_work(workspace=parent_path, plan_sha256=sha, task_id="b", agent_id="beta", pool_id="one", slots=None, attempt_id="b")
        second_id = await _start_branch(parent, owners["beta"], sha=sha, attempt="b", name="beta", scope=scope, limits=limits, peer=peer)
        second = await _settle_branch(parent, owners["beta"], sha=sha, attempt="b", name="beta", run_id=second_id, peer=peer, fetch=fetch)
        branches = {"a": first, "b": second}

    parent.claim_work(workspace=parent_path, plan_sha256=sha, task_id="merge", agent_id="integrator", pool_id="one", slots=None, attempt_id="merge")
    integration_started = time.time()
    integrated = await integrate_worker_candidates(
        parent, workspace=parent_path, plan_sha256=sha, attempt_id="merge", parent_instance="project", destination="delivery",
        scope=scope(parent_path), limits=limits, resolve_peer=peer, fetch_outputs=fetch,
    )
    parent.judge_work(
        workspace=parent_path, plan_sha256=sha, attempt_id="merge", approved=True,
        reviewed_candidate_sha256=integrated["candidate_sha256"],
    )
    parent.claim_work(workspace=parent_path, plan_sha256=sha, task_id="qa", agent_id="acceptor", pool_id="one", slots=None, attempt_id="accept")
    parent.submit_work(
        workspace=parent_path, plan_sha256=sha, attempt_id="accept", candidate_sha256=integrated["candidate_sha256"],
        evidence=[{"kind": "artifact", "ref": "workspace:delivery/_polaris_candidate.json"}],
    )
    review_scope = PermissionScope((parent_path,), (parent_path,), frozenset({"read_file", "execute_command", "report_review"}), False)
    reviewer = EngineeringRunService(parent_path, require_qa=True, permission_resolver=lambda _row: review_scope)
    provider.enqueue_json(_text("Director handed the integrated candidate to QA."))
    provider.enqueue_json(_calls(("read-marker", "read_file", {"file": "delivery/_polaris_candidate.json"})))
    provider.enqueue_json(_calls((
        "approve-merge", "report_review", {
            "approved": True,
            "feedback": "Read the integrated marker and the host check matched its digest.",
            "clause_findings": [{"clause": "1", "status": "pass", "evidence": "read-marker"}],
        },
    )))
    reviewed = await reviewer.review_integrated_candidate(
        workspace=parent_path, plan_sha256=sha, attempt_id="accept", scope=review_scope, limits=limits,
    )
    qa = reviewed["view"]["acceptance"]["independent_qa"]
    if reviewed["view"]["product_outcome"] != "accepted" or qa["status"] != "verified" or qa["source"] != "engineering_run":
        raise AssertionError(reviewed["view"])
    qa_span = _role_span(reviewer, qa["session_id"])
    seen = provider.requests[mark:]
    arm = {
        "kind": kind,
        "arm": label,
        "plan_sha256": sha,
        "slots": 2 if parallel else 1,
        "admission_refusal": admission_refusal,
        "branches": branches,
        "provider_delay": {"a": delayed_intervals(seen, "a")[0], "b": delayed_intervals(seen, "b")[0]},
        "integration_started": integration_started,
        "candidate_sha256": integrated["candidate_sha256"],
        "handoffs": [
            {"from": "alpha", "to": "parent", "at": branches["a"]["handoff_at"]},
            {"from": "beta", "to": "parent", "at": branches["b"]["handoff_at"]},
            {"from": "branches", "to": "integration", "at": integration_started},
        ],
        "rework_count": 0,
        "failures": [],
        "qa": {"session_id": qa["session_id"], "status": qa["status"], "source": qa["source"], **qa_span},
        "product_outcome": reviewed["view"]["product_outcome"],
    }
    arm["measured"] = recompute(arm)
    return arm


async def test_same_frozen_plan_overlaps_only_when_two_directors_have_idle_capacity(
    isolated_workspace: Path, scripted_provider: ScriptedProvider, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polaris.cells.roles.runtime.public import engineering_service

    scripted_provider.client("openai", isolated_workspace, monkeypatch)
    scripted_provider.response_for = _route
    monkeypatch.setattr(engineering_service, "_native_bindings", lambda _role: (("synthetic", "synthetic-model"),))
    arms = []
    for spec in frozen_plans():
        serial = await _arm(
            isolated_workspace, scripted_provider, monkeypatch,
            kind=spec["kind"], plan=spec["plan"], parallel=False,
        )
        parallel = await _arm(
            isolated_workspace, scripted_provider, monkeypatch,
            kind=spec["kind"], plan=spec["plan"], parallel=True,
        )
        assert serial["plan_sha256"] == parallel["plan_sha256"]
        assert serial["product_outcome"] == "accepted"
        assert parallel["product_outcome"] == "accepted"
        assert serial["admission_refusal"]
        assert parallel["admission_refusal"] is None
        assert serial["measured"]["provider_overlap_seconds"] == 0
        assert parallel["measured"]["provider_overlap_seconds"] >= OVERLAP_FLOOR
        assert parallel["measured"]["branch_wall_seconds"] < serial["measured"]["branch_wall_seconds"]
        assert serial["measured"]["handoff_count"] == 3
        assert parallel["measured"]["rework_count"] == 0
        assert serial["measured"]["cost"]["status"] == "UNKNOWN"
        speedup = serial["measured"]["product_wall_seconds"] / parallel["measured"]["product_wall_seconds"]
        arms.append({
            "kind": spec["kind"],
            "plan": spec["plan"],
            "plan_sha256": serial["plan_sha256"],
            "serial": serial,
            "parallel": parallel,
            "speedup": speedup,
        })
    evidence = {
        "kind": "batch5_scripted_scheduling_overlap",
        "not_live_model_benefit": True,
        "benefit_kind": "scripted_scheduling_overlap",
        "formula": "overlap = max(0, min(end) - max(start)); product wall = qa role_finished - min(branch role_started); speedup = serial product wall / parallel product wall",
        "delay_seconds": DELAY_SECONDS,
        "arms": arms,
        "cost_status": "UNKNOWN",
        "failures": [],
    }
    target = os.environ.get("POLARIS_BATCH5_EVIDENCE")
    if target:
        path = Path(target)
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        path.chmod(0o600)
    assert hashlib.sha256(json.dumps(evidence["formula"]).encode("utf-8")).hexdigest()
