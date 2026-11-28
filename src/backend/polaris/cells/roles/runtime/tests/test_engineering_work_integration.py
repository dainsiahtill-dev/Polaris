"""Frozen byte handoff from two actual branch runs to one parent-owned candidate."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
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
