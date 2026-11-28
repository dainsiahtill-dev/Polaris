"""Two separate registered ASGI processes execute one physical Director through the production routes."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import socket
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from polaris.cells.roles.runtime.tests.engineering_support import (
    ScriptedProvider,
    isolated_workspace as isolated_workspace,
    scripted_provider as scripted_provider,
)
from polaris.cells.roles.runtime.tests.test_engineering_work_worker import peers as peers


def _serve(workspace: Path, provider_url: str, fd: int) -> None:
    """Use the normal router/owner/K1 client; only model routing is redirected to the test's loopback port."""
    import uvicorn
    from fastapi import FastAPI
    from polaris.bootstrap.config import EngineeringPermissionProfile, ServerConfig, Settings
    from polaris.cells.roles.runtime.public import engineering_service
    from polaris.cells.runtime.state_owner.public.service import Auth
    from polaris.delivery.http.routers.engineering_runs import router

    def loopback_only(event: str, args: tuple) -> None:
        if event == "socket.connect" and isinstance(args[1],tuple) and not ipaddress.ip_address(args[1][0]).is_loopback:
            raise PermissionError("the isolated worker test permits loopback connections only")

    sys.addaudithook(loopback_only)
    patch=pytest.MonkeyPatch()
    ScriptedProvider(base_url=provider_url).client("openai",workspace,patch)
    patch.setattr(engineering_service,"_native_bindings",lambda _: (("synthetic","synthetic-model"),))
    profile=EngineeringPermissionProfile(enabled_tools=frozenset({"read_file","write_file","repo_tree","execute_command","verify_project"}))
    settings=Settings(workspace=workspace,server=ServerConfig(engineering_permission_profiles={"worker-only":profile},
                     engineering_default_permission_profile_id="worker-only",engineering_require_qa=False,
                     engineering_run_timeout_seconds=50))
    app=FastAPI()
    app.state.settings=settings
    app.state.app_state=SimpleNamespace(settings=settings)
    app.state.auth=Auth("loopback-worker-test")
    app.include_router(router)
    uvicorn.Server(uvicorn.Config(app,log_level="warning",access_log=False)).run(sockets=[socket.socket(fileno=fd)])


async def test_two_registered_processes_start_reconcile_and_link_the_exact_child_run(peers,scripted_provider:ScriptedProvider):
    from polaris.cells.instances.internal.service import InstanceRecord
    from polaris.cells.instances.public.service import InstanceRegistry

    owner,child,_,_,_,identity,capacity,grant=peers
    parent=owner.workspace
    root=parent.parent
    home=root/"registry"
    registry=InstanceRegistry(home,publish_events=False,runtime_owner_workspace=root)
    grant={**grant,"credential_env":"KERNELONE_ENGINEERING_WORKER_BEARER_TEST"}
    env={**os.environ,"KERNELONE_INSTANCE_HOME":str(home),"KERNELONE_ENGINEERING_SHARED_CAPACITY_ROOT":str(root/"capacity"),
         "KERNELONE_ENGINEERING_WORKER_PEERS":json.dumps([grant]),"KERNELONE_ENGINEERING_WORKER_BEARER_TEST":"loopback-worker-test"}
    scripted_provider.enqueue_json({"choices":[{"message":{"role":"assistant","tool_calls":[{"id":"file-1","type":"function",
        "function":{"name":"write_file","arguments":json.dumps({"path":"answer.txt","content":"ready"})}}]},"finish_reason":"tool_calls"}]})
    scripted_provider.enqueue_json({"choices":[{"message":{"role":"assistant","content":"Completed the child file."},"finish_reason":"stop"}]})
    processes=[]
    urls={}
    try:
        for instance,workspace in (("project",parent),("laboratory",child)):
            with socket.socket() as sock:
                sock.bind(("127.0.0.1",0))
                sock.listen()
                port=sock.getsockname()[1]
                origin=f"http://127.0.0.1:{port}"
                urls[instance]=origin
                log=(root/f"{instance}.log").open("w",encoding="utf-8")
                try:
                    proc=subprocess.Popen([sys.executable,str(Path(__file__).resolve()),str(workspace),scripted_provider.base_url,str(sock.fileno())],
                        env={**env,"KERNELONE_LLM_CONFIG":str(workspace/".polaris/runtime/llm-tests.json")},pass_fds=(sock.fileno(),),
                        stdout=log,stderr=subprocess.STDOUT)
                finally:
                    log.close()
                processes.append(proc)
            registry.save(InstanceRecord(instance_id=instance,name=instance,kind="project",polaris_root=str(root),
                workspace=str(workspace),runtime_root=str(workspace/".polaris/runtime"),backend_port=port,
                frontend_port=0,backend_url=origin,frontend_url="",token="",backend_pid=proc.pid,status="running",
                metadata={"backend_binding":"isolated_backend_instance","backend_process_identity":{"workspace":str(workspace),"pid":proc.pid,"instance_id":instance}}))
        assert processes[0].pid!=processes[1].pid
        async with httpx.AsyncClient(headers={"Authorization":"Bearer loopback-worker-test"},trust_env=False,timeout=4) as api:
            for instance,workspace in (("project",parent),("laboratory",child)):
                async with asyncio.timeout(35):
                    while True:
                        assert all(p.poll() is None for p in processes)
                        try:
                            response=await api.get(urls[instance]+"/v2/engineering/work-plans",params={"workspace":str(workspace)})
                            if response.status_code==200:
                                break
                        except httpx.HTTPError:
                            pass
                        await asyncio.sleep(0.1)
            path=(urls["project"]+"/v2/engineering/work-plans/"+identity["plan_sha256"]+"/attempts/attempt-a/")
            command={"workspace":str(parent),"worker_instance":"laboratory"}
            start=await api.post(path+"dispatch-worker",json=command,timeout=20)
            assert start.status_code==200,start.text
            run=start.json()["worker"]["run"]
            assert run["workspace"]==str(child) and run["instance"]=="laboratory"
            async with asyncio.timeout(40):
                while True:
                    observed=await api.post(path+"observe-worker",json=command)
                    assert observed.status_code==200,observed.text
                    result=observed.json()["worker"]
                    if result["state"]=="settled":
                        break
                    await asyncio.sleep(0.1)
            with sqlite3.connect(child/".polaris/runtime/engineering/sessions.sqlite3") as db:
                diagnostic=db.execute("SELECT status,verification,checks FROM runs WHERE session_id=?",(run["run_id"],)).fetchone()
            assert result["run"]==run
            if result["run_status"]!="completed":
                feedback=[m.get("content") for m in scripted_provider.requests[-1]["body"].get("messages",[]) if m.get("role")=="user"][-1:]
                pytest.fail(f"Child outcome {diagnostic!s:.1800}; latest engine feedback {str(feedback)[-1400:]}")
            assert result["observed_tools"]>=1
            assert {"role":"director","provider_id":"synthetic","model":"synthetic-model"} in result["models"]
            snapshot=await api.get(urls["project"]+"/v2/engineering/work-plans",params={"workspace":str(parent),"plan_sha256":identity["plan_sha256"]})
            assert snapshot.json()["attempts"][0]["run"]==run
            assert (child/"answer.txt").read_text(encoding="utf-8")=="ready"
            assert not (parent/"answer.txt").exists()
            assert capacity.lookup_attempt(parent,"attempt-a").state=="released"
            before=len(scripted_provider.requests)
            assert (await api.post(path+"dispatch-worker",json=command)).json()["worker"]["run"]==run
            assert before>=2 and len(scripted_provider.requests)==before
    finally:
        for proc in processes:
            proc.terminate()
        for proc in processes:
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)


if __name__=="__main__":
    _serve(Path(sys.argv[1]),sys.argv[2],int(sys.argv[3]))
