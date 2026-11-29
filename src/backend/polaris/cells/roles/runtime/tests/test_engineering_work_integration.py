"""Frozen byte handoff from two actual branch runs to one parent-owned candidate."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path

import pytest
from polaris.cells.roles.runtime.internal.engineering_capacity_admission import EngineeringCapacityAdmission
from polaris.cells.roles.runtime.internal.engineering_work_integration import (
    export_worker_outputs,
    integrate_worker_candidates,
    submit_worker_candidate,
    verify_adopted_candidate,
)
from polaris.cells.roles.runtime.internal.engineering_work_worker import accept_worker, dispatch_worker, observe_worker
from polaris.cells.roles.runtime.public.contracts.engineering_run import PermissionScope, RunLimits
from polaris.cells.roles.runtime.public.engineering_service import EngineeringRunService
from polaris.cells.roles.runtime.tests.engineering_support import (
    ScriptedProvider,
    isolated_workspace as isolated_workspace,
    scripted_provider as scripted_provider,
)
from polaris.cells.roles.runtime.tests.test_engineering_work_plan import _task
from polaris.infrastructure.db.adapters.sqlite_adapter import SqliteAdapter
from polaris.kernelone.resource.shared_capacity import SharedCapacityStore


async def test_two_verified_checkpoints_materialize_and_submit_the_exact_parent_candidate(
    isolated_workspace:Path,scripted_provider:ScriptedProvider,monkeypatch:pytest.MonkeyPatch,
):
    from polaris.cells.roles.runtime.public import engineering_service
    parent=isolated_workspace/"parent"
    children=[isolated_workspace/name for name in ("alpha","beta")]
    root=isolated_workspace/"capacity"
    parent.mkdir()
    root.mkdir(mode=0o700)
    for child in children: child.mkdir()
    policy=root/"policy.json"
    policy.write_text(json.dumps({"pools":{"one":{"limit":2,"source":"host:test","aliases":[]}}}),encoding="utf-8")
    policy.chmod(0o600)
    pool=SharedCapacityStore.provision(root,sqlite_adapter=SqliteAdapter())
    parent_owner=EngineeringRunService(parent,capacity_admission=EngineeringCapacityAdmission(pool))
    grants=[]
    branch_owners={}
    scope=lambda ws:PermissionScope((ws,),(ws,),frozenset({"read_file","write_file","execute_command","verify_project"}),False)
    limits=RunLimits(time.time()+90,128000,16000)
    for child in children:
        name=child.name
        grants.append({"parent_instance":"project","worker_instance":name,"parent_workspace":str(parent),"worker_workspace":str(child),
            "agent_id":name,"pool_id":"one","profile_id":"profile","models":{"director":["synthetic","synthetic-model"]},
            "outputs":{name:f"{name}.txt"},"max_seconds":75,"max_output_bytes":128000,"max_tool_output_bytes":16000,
            "required_checks":[f"python3 -B -c \"from pathlib import Path; assert Path('{name}.txt').read_text(encoding='utf-8')=='{name}'\""]})
        branch_owners[name]=EngineeringRunService(child,permission_resolver=lambda row,ws=child:scope(ws),
            retain_verified_candidate=True,capacity_admission=EngineeringCapacityAdmission(pool))
    monkeypatch.setenv("KERNELONE_ENGINEERING_WORKER_PEERS",json.dumps(grants))
    scripted_provider.client("openai",parent,monkeypatch)
    monkeypatch.setattr(engineering_service,"_native_bindings",lambda _:(("synthetic","synthetic-model"),))
    plan={"schema":"engineering.work-plan.v1","project":"pair","pm":{"goal":"Deliver both reports","materials":[],
              "completion_criteria":[{"id":"both","statement":"Both reports are preserved."}]},"tasks":[
        _task("a","implementation","alpha",outputs=("alpha",)),_task("b","implementation","beta",outputs=("beta",)),
        _task("merge","integration","both",outputs=("combined",),inputs=("alpha","beta"),depends=("a","b")),
        _task("qa","acceptance","accept",inputs=("combined",),depends=("merge",),covers=("both",))]}
    sha=parent_owner.publish_work_plan(workspace=parent,request_key="integrate",plan=plan)["plan_sha256"]
    def peer(name):
        ws=parent if name=="project" else branch_owners[name].workspace
        return {"instance_id":name,"workspace":str(ws),"backend_url":"http://127.0.0.1:39333","backend_pid":os.getpid()}
    async def fetch(remote,parent_instance,session,seq,checkpoint,contents):
        child_owner=branch_owners[remote["instance_id"]]
        return export_worker_outputs(child_owner,workspace=child_owner.workspace,session_id=session,local_instance=remote["instance_id"],
                                     parent_instance=parent_instance,verification_seq=seq,checkpoint_sha256=checkpoint,include_contents=contents)
    for task,child in zip(("a","b"),children,strict=True):
        name=child.name
        parent_owner.claim_work(workspace=parent,plan_sha256=sha,task_id=task,agent_id=name,pool_id="one",slots=2,attempt_id=name)
        scripted_provider.enqueue_json({"choices":[{"message":{"role":"assistant","tool_calls":[{"id":"w","type":"function","function":{
            "name":"write_file","arguments":json.dumps({"path":name+".txt","content":name})}}]},"finish_reason":"tool_calls"}]})
        scripted_provider.enqueue_json({"choices":[{"message":{"role":"assistant","content":"Work done."},"finish_reason":"stop"}]})
        wargs={"plan_sha256":sha,"attempt_id":name,"parent_instance":"project","worker_instance":name,"resolve_peer":peer}
        async def send(remote,parent_instance,digest,attempt,*,ws=child,arguments=wargs):
            await accept_worker(branch_owners[remote["instance_id"]],workspace=ws,scope=scope(ws),limits=limits,**arguments)
        result=await dispatch_worker(parent_owner,workspace=parent,scope=scope(parent),limits=limits,send_to_worker=send,**wargs)
        run=result["worker"]["run"]["run_id"]
        await asyncio.wait_for(branch_owners[name].wait(run,workspace=child),25)
        assert (await observe_worker(parent_owner,workspace=parent,**wargs))["worker"]["run_status"]=="completed"
        submitted=await submit_worker_candidate(parent_owner,workspace=parent,plan_sha256=sha,attempt_id=name,parent_instance="project",resolve_peer=peer,fetch_outputs=fetch)
        parent_owner.judge_work(workspace=parent,plan_sha256=sha,attempt_id=name,approved=True,reviewed_candidate_sha256=submitted["candidate_sha256"])
        # Drift in the live child tree must never replace the retained verified bytes.
        (child/(name+".txt")).write_text("later",encoding="utf-8")
    parent_owner.claim_work(workspace=parent,plan_sha256=sha,task_id="merge",agent_id="integrator",pool_id="one",slots=1,attempt_id="merge-try")
    kwargs={"workspace":parent,"plan_sha256":sha,"attempt_id":"merge-try","parent_instance":"project","destination":"delivery","scope":scope(parent),
            "limits":limits,"resolve_peer":peer,"fetch_outputs":fetch}
    first=await integrate_worker_candidates(parent_owner,**kwargs)
    marker=parent/"delivery"/"_polaris_candidate.json"
    assert first["candidate_sha256"]==hashlib.sha256(marker.read_bytes()).hexdigest()
    assert [(parent/"delivery"/(child.name+".txt")).read_text(encoding="utf-8") for child in children]==["alpha","beta"]
    manifest=json.loads(marker.read_text(encoding="utf-8"))
    assert {source["instance"] for source in manifest["sources"]}=={"alpha","beta"}
    assert (await integrate_worker_candidates(parent_owner,**kwargs))["replayed"]
    with pytest.raises((ValueError,RuntimeError)):
        await integrate_worker_candidates(parent_owner,**{**kwargs,"destination":"occupied-other"})
    physical={str(f):{"sha256":hashlib.sha256(f.read_bytes()).hexdigest()} for f in marker.parent.iterdir()}
    verify_adopted_candidate(parent_owner,sha,first["candidate_sha256"],physical)
    physical[str(marker.parent/"alpha.txt")]["sha256"]="0"*64
    with pytest.raises(ValueError,match="candidate"):
        verify_adopted_candidate(parent_owner,sha,first["candidate_sha256"],physical)
    parent_owner.judge_work(
        workspace=parent, plan_sha256=sha, attempt_id="merge-try", approved=True,
        reviewed_candidate_sha256=first["candidate_sha256"],
    )
    parent_owner.claim_work(
        workspace=parent, plan_sha256=sha, task_id="qa", agent_id="acceptor", pool_id="one", slots=1, attempt_id="accept-try",
    )
    parent_owner.submit_work(
        workspace=parent, plan_sha256=sha, attempt_id="accept-try", candidate_sha256=first["candidate_sha256"],
        evidence=[{"kind": "artifact", "ref": "workspace:delivery/_polaris_candidate.json"}],
    )
    before = parent_owner.work_plan_view(workspace=parent, plan_sha256=sha)
    assert before["acceptance"]["independent_qa"]["status"] == "unverified"
    from polaris.cells.roles.runtime.tests.test_engineering_qa import _calls, _text

    review_scope = PermissionScope(
        (parent,), (parent,), frozenset({"read_file", "execute_command", "report_review"}), False,
    )
    reviewer = EngineeringRunService(parent, require_qa=True, permission_resolver=lambda _row: review_scope)
    scripted_provider.enqueue_json(_text("Director handed the integrated candidate to QA."))
    scripted_provider.enqueue_json(_calls(("read-marker", "read_file", {"file": "delivery/_polaris_candidate.json"})))
    scripted_provider.enqueue_json(_calls((
        "approve-merge", "report_review", {
            "approved": True,
            "feedback": "Read the integrated marker and the host check matched its digest.",
            "clause_findings": [{"clause": "1", "status": "pass", "evidence": "read-marker"}],
        },
    )))
    prior = len(scripted_provider.requests)
    reviewed = await reviewer.review_integrated_candidate(
        workspace=parent, plan_sha256=sha, attempt_id="accept-try", scope=review_scope,
        limits=RunLimits(time.time() + 90, 128000, 16000),
    )
    qa = reviewed["view"]["acceptance"]["independent_qa"]
    assert reviewed["view"]["product_outcome"] == "accepted"
    assert qa["status"] == "verified" and qa["source"] == "engineering_run"
    assert qa["candidate_sha256"] == first["candidate_sha256"]
    systems = []
    for item in scripted_provider.requests[prior:]:
        messages = item["body"].get("messages") or []
        content = next((message.get("content") for message in messages if message.get("role") == "system"), "")
        if isinstance(content, str):
            systems.append(content)
    assert any(item.startswith("You are QA,") for item in systems)
    assert any(item.startswith("You are Director,") for item in systems)
    session_id = qa["session_id"]
    completed = reviewer.store.load_events(session_id, kinds=("verification_completed",))
    assert completed[-1]["payload"]["input_binding"]["candidate_version"] == "accept-try"
    with sqlite3.connect(reviewer.store.database_path) as connection:
        rows = connection.execute(
            "SELECT seq, payload FROM events WHERE session_id=? AND kind IN ('verification_started','verification_completed')",
            (session_id,),
        ).fetchall()
        for seq, encoded in rows:
            payload = json.loads(encoded)
            payload.get("input_binding", {}).pop("candidate_version", None)
            connection.execute(
                "UPDATE events SET payload=? WHERE session_id=? AND seq=?",
                (json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")), session_id, seq),
            )
    reopened = reviewer.work_plan_view(workspace=parent, plan_sha256=sha)
    assert reopened["product_outcome"] == "unverified"
    assert "not bound" in reopened["acceptance"]["independent_qa"]["reason"]


async def test_unknown_integration_effect_is_not_rewritten_or_submitted(
    isolated_workspace: Path, scripted_provider: ScriptedProvider, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lost adoption receipt must not keep writing or submit until the bytes match."""
    from polaris.cells.roles.runtime.internal import engineering_work_integration as integration
    from polaris.cells.roles.runtime.internal.engineering_work_plan import read_work_attempts
    from polaris.cells.roles.runtime.public import engineering_service

    parent = isolated_workspace / "parent"
    children = [isolated_workspace / name for name in ("alpha", "beta")]
    root = isolated_workspace / "capacity"
    parent.mkdir()
    root.mkdir(mode=0o700)
    for child in children:
        child.mkdir()
    policy = root / "policy.json"
    policy.write_text(json.dumps({"pools": {"one": {"limit": 2, "source": "host:test", "aliases": []}}}), encoding="utf-8")
    policy.chmod(0o600)
    pool = SharedCapacityStore.provision(root, sqlite_adapter=SqliteAdapter())
    parent_owner = EngineeringRunService(parent, capacity_admission=EngineeringCapacityAdmission(pool))
    grants = []
    branch_owners = {}
    def scope(ws: Path) -> PermissionScope:
        return PermissionScope((ws,), (ws,), frozenset({"read_file", "write_file", "execute_command", "verify_project"}), False)

    limits = RunLimits(time.time() + 90, 128000, 16000)
    for child in children:
        name = child.name
        grants.append({
            "parent_instance": "project", "worker_instance": name, "parent_workspace": str(parent),
            "worker_workspace": str(child), "agent_id": name, "pool_id": "one", "profile_id": "profile",
            "models": {"director": ["synthetic", "synthetic-model"]}, "outputs": {name: f"{name}.txt"},
            "max_seconds": 75, "max_output_bytes": 128000, "max_tool_output_bytes": 16000,
            "required_checks": [f"python3 -B -c \"from pathlib import Path; assert Path('{name}.txt').read_text(encoding='utf-8')=='{name}'\""],
        })
        branch_owners[name] = EngineeringRunService(
            child, permission_resolver=lambda row, ws=child: scope(ws), retain_verified_candidate=True,
            capacity_admission=EngineeringCapacityAdmission(pool),
        )
    monkeypatch.setenv("KERNELONE_ENGINEERING_WORKER_PEERS", json.dumps(grants))
    scripted_provider.client("openai", parent, monkeypatch)
    monkeypatch.setattr(engineering_service, "_native_bindings", lambda _: (("synthetic", "synthetic-model"),))
    plan = {
        "schema": "engineering.work-plan.v1", "project": "pair",
        "pm": {"goal": "Deliver both reports", "materials": [], "completion_criteria": [{"id": "both", "statement": "Both reports are preserved."}]},
        "tasks": [
            _task("a", "implementation", "alpha", outputs=("alpha",)),
            _task("b", "implementation", "beta", outputs=("beta",)),
            _task("merge", "integration", "both", outputs=("combined",), inputs=("alpha", "beta"), depends=("a", "b")),
            _task("qa", "acceptance", "accept", inputs=("combined",), depends=("merge",), covers=("both",)),
        ],
    }
    sha = parent_owner.publish_work_plan(workspace=parent, request_key="integrate", plan=plan)["plan_sha256"]

    def peer(name):
        ws = parent if name == "project" else branch_owners[name].workspace
        return {"instance_id": name, "workspace": str(ws), "backend_url": "http://127.0.0.1:39333", "backend_pid": os.getpid()}

    async def fetch(remote, parent_instance, session, seq, checkpoint, contents):
        child_owner = branch_owners[remote["instance_id"]]
        return export_worker_outputs(
            child_owner, workspace=child_owner.workspace, session_id=session, local_instance=remote["instance_id"],
            parent_instance=parent_instance, verification_seq=seq, checkpoint_sha256=checkpoint, include_contents=contents,
        )

    for task, child in zip(("a", "b"), children, strict=True):
        name = child.name
        parent_owner.claim_work(workspace=parent, plan_sha256=sha, task_id=task, agent_id=name, pool_id="one", slots=2, attempt_id=name)
        scripted_provider.enqueue_json({"choices": [{"message": {"role": "assistant", "tool_calls": [{"id": "w", "type": "function", "function": {
            "name": "write_file", "arguments": json.dumps({"path": name + ".txt", "content": name})}}]}, "finish_reason": "tool_calls"}]})
        scripted_provider.enqueue_json({"choices": [{"message": {"role": "assistant", "content": "Work done."}, "finish_reason": "stop"}]})
        wargs = {"plan_sha256": sha, "attempt_id": name, "parent_instance": "project", "worker_instance": name, "resolve_peer": peer}

        async def send(remote, parent_instance, digest, attempt, *, ws=child, arguments=wargs):
            await accept_worker(branch_owners[remote["instance_id"]], workspace=ws, scope=scope(ws), limits=limits, **arguments)

        result = await dispatch_worker(parent_owner, workspace=parent, scope=scope(parent), limits=limits, send_to_worker=send, **wargs)
        run = result["worker"]["run"]["run_id"]
        await asyncio.wait_for(branch_owners[name].wait(run, workspace=child), 25)
        assert (await observe_worker(parent_owner, workspace=parent, **wargs))["worker"]["run_status"] == "completed"
        submitted = await submit_worker_candidate(
            parent_owner, workspace=parent, plan_sha256=sha, attempt_id=name, parent_instance="project",
            resolve_peer=peer, fetch_outputs=fetch,
        )
        parent_owner.judge_work(
            workspace=parent, plan_sha256=sha, attempt_id=name, approved=True, reviewed_candidate_sha256=submitted["candidate_sha256"],
        )
    parent_owner.claim_work(workspace=parent, plan_sha256=sha, task_id="merge", agent_id="integrator", pool_id="one", slots=1, attempt_id="merge-try")
    kwargs = {
        "workspace": parent, "plan_sha256": sha, "attempt_id": "merge-try", "parent_instance": "project",
        "destination": "delivery", "scope": scope(parent), "limits": limits, "resolve_peer": peer, "fetch_outputs": fetch,
    }
    real = integration._create_once
    writes = {"count": 0}

    def lose_receipt(root, path, data):
        writes["count"] += 1
        if writes["count"] > 1:
            raise AssertionError(f"unknown adoption wrote again: {path}")
        real(root, path, data)
        raise OSError("receipt lost")

    monkeypatch.setattr(integration, "_create_once", lose_receipt)
    with pytest.raises(OSError, match="receipt lost"):
        await integrate_worker_candidates(parent_owner, **kwargs)
    assert writes["count"] == 1
    assert (parent / "delivery" / "alpha.txt").read_bytes() == b"alpha"
    assert not (parent / "delivery" / "beta.txt").exists()
    with pytest.raises(ValueError, match="unconfirmed"):
        await integrate_worker_candidates(parent_owner, **kwargs)
    assert writes["count"] == 1
    assert not (parent / "delivery" / "beta.txt").exists()
    attempt = next(row for row in read_work_attempts(parent_owner.store, sha) if row["attempt_id"] == "merge-try")
    assert attempt["status"] == "reserved"
    assert attempt["detail_json"]["adoption"]["phase"] == "unknown"
    import sqlite3
    with sqlite3.connect(parent_owner.store.database_path) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            "SELECT state_json FROM engineering_work_plans WHERE plan_sha256=?",
            (sha,),
        ).fetchone()
        state = json.loads(row["state_json"])
        detail = json.loads(state["attempts"]["merge-try"]["detail_json"])
        detail["adoption"]["phase"] = "staging"
        state["attempts"]["merge-try"]["detail_json"] = json.dumps(detail, ensure_ascii=False)
        connection.execute(
            "UPDATE engineering_work_plans SET state_json=? WHERE plan_sha256=?",
            (json.dumps(state, ensure_ascii=False), sha),
        )
    (parent / "delivery" / "extra.txt").write_bytes(b"extra")
    monkeypatch.setattr(integration, "_create_once", real)
    with pytest.raises(ValueError, match="unconfirmed"):
        await integrate_worker_candidates(parent_owner, **kwargs)
    assert not (parent / "delivery" / "beta.txt").exists()
    (parent / "delivery" / "extra.txt").unlink()
    monkeypatch.setattr(integration, "_create_once", lose_receipt)
    manifest = next(row for row in read_work_attempts(parent_owner.store, sha) if row["attempt_id"] == "merge-try")["detail_json"]["adoption"]["manifest"]
    for item in manifest["files"]:
        data = Path(item["path"]).stem.encode()
        assert hashlib.sha256(data).hexdigest() == item["sha256"]
        target = parent / "delivery" / item["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    (parent / "delivery" / integration.MARKER).write_bytes(integration._wire(manifest))
    settled = await integrate_worker_candidates(parent_owner, **kwargs)
    assert writes["count"] == 1
    assert settled["replayed"] is False
    assert settled["applied"] is True
    closed = next(row for row in read_work_attempts(parent_owner.store, sha) if row["attempt_id"] == "merge-try")
    assert closed["status"] == "submitted"
    assert closed["detail_json"]["adoption"]["phase"] == "materialized"


async def test_incompatible_worker_files_are_retained_and_the_conflict_names_the_path(
    isolated_workspace: Path, scripted_provider: ScriptedProvider, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polaris.cells.roles.runtime.internal.engineering_work_plan import read_work_attempts
    from polaris.cells.roles.runtime.public import engineering_service

    parent = isolated_workspace / "parent"
    children = [isolated_workspace / name for name in ("alpha", "beta")]
    root = isolated_workspace / "capacity"
    parent.mkdir()
    root.mkdir(mode=0o700)
    for child in children:
        child.mkdir()
    policy = root / "policy.json"
    policy.write_text(json.dumps({"pools": {"one": {"limit": 2, "source": "host:test", "aliases": []}}}), encoding="utf-8")
    policy.chmod(0o600)
    pool = SharedCapacityStore.provision(root, sqlite_adapter=SqliteAdapter())
    parent_owner = EngineeringRunService(parent, capacity_admission=EngineeringCapacityAdmission(pool))
    grants = []
    branch_owners = {}
    scope = lambda ws: PermissionScope((ws,), (ws,), frozenset({"read_file", "write_file", "execute_command", "verify_project"}), False)
    limits = RunLimits(time.time() + 90, 128000, 16000)
    for child in children:
        name = child.name
        grants.append({
            "parent_instance": "project", "worker_instance": name, "parent_workspace": str(parent), "worker_workspace": str(child),
            "agent_id": name, "pool_id": "one", "profile_id": "profile", "models": {"director": ["synthetic", "synthetic-model"]},
            "outputs": {name + "-report": "shared.txt"}, "max_seconds": 75, "max_output_bytes": 128000, "max_tool_output_bytes": 16000,
            "required_checks": [f"python3 -B -c \"from pathlib import Path; assert Path('shared.txt').read_text(encoding='utf-8')=='{name}'\""],
        })
        branch_owners[name] = EngineeringRunService(
            child, permission_resolver=lambda row, ws=child: scope(ws), retain_verified_candidate=True,
            capacity_admission=EngineeringCapacityAdmission(pool),
        )
    monkeypatch.setenv("KERNELONE_ENGINEERING_WORKER_PEERS", json.dumps(grants))
    scripted_provider.client("openai", parent, monkeypatch)
    monkeypatch.setattr(engineering_service, "_native_bindings", lambda _: (("synthetic", "synthetic-model"),))
    plan = {
        "schema": "engineering.work-plan.v1", "project": "pair",
        "pm": {"goal": "Deliver both reports", "materials": [], "completion_criteria": [{"id": "both", "statement": "Both reports are preserved."}]},
        "tasks": [
            _task("a", "implementation", "alpha", outputs=("alpha-report",)),
            _task("b", "implementation", "beta", outputs=("beta-report",)),
            _task("merge", "integration", "both", outputs=("combined",), inputs=("alpha-report", "beta-report"), depends=("a", "b")),
            _task("qa", "acceptance", "accept", inputs=("combined",), depends=("merge",), covers=("both",)),
        ],
    }
    sha = parent_owner.publish_work_plan(workspace=parent, request_key="conflict", plan=plan)["plan_sha256"]

    def peer(name):
        ws = parent if name == "project" else branch_owners[name].workspace
        return {"instance_id": name, "workspace": str(ws), "backend_url": "http://127.0.0.1:39333", "backend_pid": os.getpid()}

    async def fetch(remote, parent_instance, session, seq, checkpoint, contents):
        child_owner = branch_owners[remote["instance_id"]]
        return export_worker_outputs(
            child_owner, workspace=child_owner.workspace, session_id=session, local_instance=remote["instance_id"],
            parent_instance=parent_instance, verification_seq=seq, checkpoint_sha256=checkpoint, include_contents=contents,
        )

    for task, child in zip(("a", "b"), children, strict=True):
        name = child.name
        parent_owner.claim_work(workspace=parent, plan_sha256=sha, task_id=task, agent_id=name, pool_id="one", slots=2, attempt_id=name)
        scripted_provider.enqueue_json({"choices": [{"message": {"role": "assistant", "tool_calls": [{"id": "w", "type": "function", "function": {
            "name": "write_file", "arguments": json.dumps({"path": "shared.txt", "content": name})}}]}, "finish_reason": "tool_calls"}]})
        scripted_provider.enqueue_json({"choices": [{"message": {"role": "assistant", "content": "Work done."}, "finish_reason": "stop"}]})
        arguments = {"plan_sha256": sha, "attempt_id": name, "parent_instance": "project", "worker_instance": name, "resolve_peer": peer}

        async def send(remote, parent_instance, digest, attempt, *, ws=child, arguments=arguments):
            await accept_worker(branch_owners[remote["instance_id"]], workspace=ws, scope=scope(ws), limits=limits, **arguments)

        result = await dispatch_worker(parent_owner, workspace=parent, scope=scope(parent), limits=limits, send_to_worker=send, **arguments)
        await asyncio.wait_for(branch_owners[name].wait(result["worker"]["run"]["run_id"], workspace=child), 25)
        assert (await observe_worker(parent_owner, workspace=parent, **arguments))["worker"]["run_status"] == "completed"
        submitted = await submit_worker_candidate(
            parent_owner, workspace=parent, plan_sha256=sha, attempt_id=name, parent_instance="project", resolve_peer=peer, fetch_outputs=fetch,
        )
        parent_owner.judge_work(workspace=parent, plan_sha256=sha, attempt_id=name, approved=True, reviewed_candidate_sha256=submitted["candidate_sha256"])
        (child / "shared.txt").write_text("later", encoding="utf-8")

    parent_owner.claim_work(workspace=parent, plan_sha256=sha, task_id="merge", agent_id="integrator", pool_id="one", slots=1, attempt_id="merge-try")
    with pytest.raises(ValueError, match="incompatible worker files for candidate path shared.txt"):
        await integrate_worker_candidates(
            parent_owner, workspace=parent, plan_sha256=sha, attempt_id="merge-try", parent_instance="project", destination="delivery",
            scope=scope(parent), limits=limits, resolve_peer=peer, fetch_outputs=fetch,
        )
    assert not (parent / "delivery").exists()
    assert [(child / "shared.txt").read_text(encoding="utf-8") for child in children] == ["later", "later"]
    attempts = {row["attempt_id"]: row for row in read_work_attempts(parent_owner.store, sha)}
    assert attempts["alpha"]["status"] == "accepted" and attempts["beta"]["status"] == "accepted"
    assert attempts["merge-try"]["status"] == "reserved"
    assert attempts["merge-try"]["detail_json"]["integration_conflict"]["path"] == "shared.txt"
    assert attempts["merge-try"]["detail_json"]["integration_conflict"]["retained_sha256"] != attempts["merge-try"]["detail_json"]["integration_conflict"]["rejected_sha256"]

    conflict = attempts["merge-try"]["detail_json"]["integration_conflict"]
    from types import SimpleNamespace

    from fastapi import FastAPI
    from polaris.bootstrap.config import ServerConfig, Settings
    from polaris.cells.runtime.state_owner.public.service import Auth
    from polaris.delivery.http.routers.engineering_runs import router
    from polaris.delivery.http.tests.test_engineering_runs import _client

    monkeypatch.setattr("polaris.delivery.engineering_worker_peer.local_worker_instance", lambda _workspace: "project")
    monkeypatch.setattr("polaris.delivery.engineering_worker_peer.resolve_worker_peer", peer)
    monkeypatch.setattr("polaris.delivery.engineering_worker_peer.fetch_worker_outputs", fetch)
    settings = Settings(
        workspace=parent,
        server=ServerConfig.model_validate({"engineering_integration_destination": "delivery"}),
    )
    app = FastAPI()
    app.state.settings = settings
    app.state.app_state = SimpleNamespace(settings=settings)
    app.state.auth = Auth("test-engineering-token")
    app.state.engineering_run_service = parent_owner
    app.include_router(router)
    url = f"/v2/engineering/work-plans/{sha}/attempts/merge-try/integrate-known-version"
    async with _client(app) as http:
        snapshot = await http.get("/v2/engineering/work-plans", params={"workspace": str(parent), "plan_sha256": sha})
        assert snapshot.status_code == 200, snapshot.text
        visible = next(item for item in snapshot.json()["attempts"] if item["attempt_id"] == "merge-try")
        assert visible["retained_version"] == conflict["retained_sha256"]
        assert visible["rejected_version"] == conflict["rejected_sha256"]
        refused = await http.post(
            url,
            json={"workspace": str(parent), "known_version": visible["rejected_version"], "destination": "client-picked"},
        )
        assert refused.status_code == 422
        assert not (parent / "delivery").exists()
        rejected = await http.post(url, json={"workspace": str(parent), "known_version": visible["rejected_version"]})
        assert rejected.status_code == 422 and "retained known version" in rejected.text
        assert not (parent / "delivery").exists()
        retried_response = await http.post(
            url, json={"workspace": str(parent), "known_version": visible["retained_version"]}
        )
        assert retried_response.status_code == 200, retried_response.text
        retried = retried_response.json()
    marker = parent / "delivery" / "_polaris_candidate.json"
    selected = parent / "delivery" / "shared.txt"
    assert hashlib.sha256(selected.read_bytes()).hexdigest() == conflict["retained_sha256"]
    assert retried["candidate_sha256"] == hashlib.sha256(marker.read_bytes()).hexdigest()
    manifest = json.loads(marker.read_text(encoding="utf-8"))
    assert manifest["known_version"] == {"path": "shared.txt", "sha256": conflict["retained_sha256"]}
    again = {row["attempt_id"]: row for row in read_work_attempts(parent_owner.store, sha)}
    assert again["alpha"]["status"] == "accepted" and again["beta"]["status"] == "accepted"
    assert again["merge-try"]["status"] == "submitted"
    assert again["merge-try"]["detail_json"]["integration_conflict"]["path"] == "shared.txt"
    assert again["merge-try"]["detail_json"]["adoption"]["known_version"]["sha256"] == conflict["retained_sha256"]
    assert [(child / "shared.txt").read_text(encoding="utf-8") for child in children] == ["later", "later"]
