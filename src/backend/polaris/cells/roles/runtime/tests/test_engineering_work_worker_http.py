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
    profile=EngineeringPermissionProfile(enabled_tools=frozenset({"read_file","write_file","repo_tree","execute_command","verify_project","report_review"}))
    retain=os.environ.get("KERNELONE_ENGINEERING_RETAIN_VERIFIED_CANDIDATE") == "1"
    destination=os.environ.get("KERNELONE_ENGINEERING_INTEGRATION_DESTINATION") or None
    require_qa=os.environ.get("KERNELONE_ENGINEERING_REQUIRE_QA") == "1"
    settings=Settings(workspace=workspace,server=ServerConfig(engineering_permission_profiles={"worker-only":profile},
                     engineering_default_permission_profile_id="worker-only",engineering_require_qa=require_qa,
                     engineering_retain_verified_candidate=retain,
                     engineering_integration_destination=destination,
                     engineering_run_timeout_seconds=50),nats={"enabled":False,"required":False})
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
    grant={**grant,"credential_env":"KERNELONE_ENGINEERING_WORKER_BEARER_TEST","outputs":{"done-file":"answer.txt"}}
    env={**os.environ,"KERNELONE_INSTANCE_HOME":str(home),"KERNELONE_ENGINEERING_SHARED_CAPACITY_ROOT":str(root/"capacity"),
         "KERNELONE_ENGINEERING_WORKER_PEERS":json.dumps([grant]),"KERNELONE_ENGINEERING_WORKER_BEARER_TEST":"loopback-worker-test",
         "KERNELONE_ENGINEERING_RETAIN_VERIFIED_CANDIDATE":"1","KERNELONE_ENGINEERING_INTEGRATION_DESTINATION":"delivery"}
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
                        env={**env,"PYTHONPATH":os.pathsep.join(sys.path),"KERNELONE_LLM_CONFIG":str(workspace/".polaris/runtime/llm-tests.json")},pass_fds=(sock.fileno(),),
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
            with sqlite3.connect(child/".polaris/runtime/engineering/sessions.sqlite3") as db:
                verified = db.execute(
                    "SELECT seq,payload FROM events WHERE session_id=? AND kind='verification_completed' ORDER BY seq DESC LIMIT 1",
                    (run["run_id"],),
                ).fetchone()
            payload = json.loads(verified[1])
            checkpoint = payload["input_binding"]["verified_checkpoint"]["sha256"]
            exported = await api.get(
                urls["laboratory"] + f"/v2/engineering/runs/{run['run_id']}/worker-artifacts",
                params={
                    "workspace": str(child),
                    "parent_instance": "project",
                    "verification_seq": verified[0],
                    "checkpoint_sha256": checkpoint,
                    "include_contents": "true",
                },
            )
            assert exported.status_code == 200, exported.text
            body = exported.json()
            assert body["schema"] == "engineering.worker-outputs.v1"
            assert body["source"]["checkpoint_sha256"] == checkpoint
            assert body["files"][0]["path"] == "answer.txt"
            assert body["files"][0]["content"]
            submitted = await api.post(
                urls["project"] + f"/v2/engineering/work-plans/{identity['plan_sha256']}/attempts/attempt-a/submit-worker-candidate",
                json={"workspace": str(parent)},
                timeout=20,
            )
            assert submitted.status_code == 200, submitted.text
            assert submitted.json()["candidate_sha256"] == checkpoint
            verdict = await api.post(
                urls["project"] + f"/v2/engineering/work-plans/{identity['plan_sha256']}/attempts/attempt-a/verdict",
                json={"workspace": str(parent), "approved": True, "reviewed_candidate_sha256": checkpoint},
            )
            assert verdict.status_code == 200, verdict.text
            claimed = await api.post(
                urls["project"] + f"/v2/engineering/work-plans/{identity['plan_sha256']}/claims",
                json={
                    "workspace": str(parent),
                    "task_id": "integrate-product",
                    "agent_id": "integrator",
                    "pool_id": "physical",
                    "slots": 1,
                    "attempt_id": "merge-a",
                    "capability": "integration",
                },
            )
            assert claimed.status_code == 200, claimed.text
            merged = await api.post(
                urls["project"] + f"/v2/engineering/work-plans/{identity['plan_sha256']}/attempts/merge-a/integrate",
                json={"workspace": str(parent)},
                timeout=20,
            )
            assert merged.status_code == 200, merged.text
            assert (parent / "delivery" / "answer.txt").read_text(encoding="utf-8") == "ready"
            assert (parent / "delivery" / "_polaris_candidate.json").is_file()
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



async def test_two_registered_workers_retry_the_retained_version_through_the_customer_entry(
    isolated_workspace: Path, scripted_provider: ScriptedProvider
) -> None:
    """Conflict and known-version retry use registered backends, not an in-process peer adapter."""
    import hashlib

    from polaris.cells.instances.internal.service import InstanceRecord
    from polaris.cells.instances.public.service import InstanceRegistry
    from polaris.cells.roles.runtime.public.engineering_service import EngineeringRunService
    from polaris.cells.roles.runtime.tests.test_engineering_work_plan import _task
    from polaris.infrastructure.db.adapters.sqlite_adapter import SqliteAdapter
    from polaris.kernelone.resource.shared_capacity import SharedCapacityStore

    root = isolated_workspace.resolve()
    parent, alpha, beta = (root / name for name in ("parent", "alpha", "beta"))
    for workspace in (parent, alpha, beta):
        workspace.mkdir()
    capacity = root / "capacity"
    capacity.mkdir(mode=0o700)
    policy = capacity / "policy.json"
    policy.write_text(
        json.dumps({"pools": {"physical": {"limit": 3, "source": "host:test"}}}),
        encoding="utf-8",
    )
    policy.chmod(0o600)
    SharedCapacityStore.provision(capacity, sqlite_adapter=SqliteAdapter())
    publisher = EngineeringRunService(parent)
    published = publisher.publish_work_plan(
        workspace=parent,
        request_key="registered-conflict",
        plan={
            "schema": "engineering.work-plan.v1",
            "project": "registered-pair",
            "pm": {
                "goal": "Keep one retained report",
                "materials": [],
                "completion_criteria": [{"id": "both", "statement": "Both reports stay available."}],
            },
            "tasks": [
                _task("a", "implementation", "alpha report", outputs=("alpha-report",)),
                _task("b", "implementation", "beta report", outputs=("beta-report",)),
                _task(
                    "merge",
                    "integration",
                    "combined",
                    outputs=("combined",),
                    inputs=("alpha-report", "beta-report"),
                    depends=("a", "b"),
                ),
                _task("qa", "acceptance", "accept", inputs=("combined",), depends=("merge",), covers=("both",)),
            ],
        },
    )
    sha = published["plan_sha256"]
    grants = []
    for instance, content in (("alpha", "alpha"), ("beta", "beta")):
        grants.append({
            "parent_instance": "project",
            "worker_instance": instance,
            "parent_workspace": str(parent),
            "worker_workspace": str(root / instance),
            "agent_id": instance + "-agent",
            "pool_id": "physical",
            "profile_id": "worker-only",
            "models": {"director": ["synthetic", "synthetic-model"]},
            "max_seconds": 75,
            "max_output_bytes": 64000,
            "max_tool_output_bytes": 8000,
            "required_checks": [
                "python3 -c \"from pathlib import Path; assert Path('shared.txt').read_text(encoding='utf-8') == '%s'\"" % content
            ],
            "outputs": {instance + "-report": "shared.txt"},
            "credential_env": "KERNELONE_ENGINEERING_WORKER_BEARER_TEST",
        })
        scripted_provider.enqueue_json({"choices": [{"message": {"role": "assistant", "tool_calls": [{
            "id": "file-" + instance,
            "type": "function",
            "function": {"name": "write_file", "arguments": json.dumps({"path": "shared.txt", "content": content})},
        }]}, "finish_reason": "tool_calls"}]})
        scripted_provider.enqueue_json({"choices": [{"message": {"role": "assistant", "content": "Work done."}, "finish_reason": "stop"}]})
    env = {
        **os.environ,
        "KERNELONE_INSTANCE_HOME": str(root / "registry"),
        "KERNELONE_ENGINEERING_SHARED_CAPACITY_ROOT": str(capacity),
        "KERNELONE_ENGINEERING_WORKER_PEERS": json.dumps(grants),
        "KERNELONE_ENGINEERING_WORKER_BEARER_TEST": "loopback-worker-test",
        "KERNELONE_ENGINEERING_RETAIN_VERIFIED_CANDIDATE": "1",
        "KERNELONE_ENGINEERING_INTEGRATION_DESTINATION": "delivery",
        "KERNELONE_ENGINEERING_REQUIRE_QA": "0",
        "KERNELONE_ENGINEERING_PARENT_REQUIRE_QA": "1",
    }
    registry = InstanceRegistry(root / "registry", publish_events=False, runtime_owner_workspace=root)
    processes = []
    urls = {}
    try:
        for instance, workspace in (("project", parent), ("alpha", alpha), ("beta", beta)):
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                sock.listen()
                port = sock.getsockname()[1]
                origin = f"http://127.0.0.1:{port}"
                urls[instance] = origin
                log = (root / f"{instance}.log").open("w", encoding="utf-8")
                try:
                    proc = subprocess.Popen(
                        [sys.executable, str(Path(__file__).resolve()), str(workspace), scripted_provider.base_url, str(sock.fileno())],
                        env={**env, "PYTHONPATH": os.pathsep.join(sys.path), "KERNELONE_LLM_CONFIG": str(workspace / ".polaris" / "runtime" / "llm-tests.json"), "KERNELONE_ENGINEERING_REQUIRE_QA": "1" if instance == "project" else "0"},
                        pass_fds=(sock.fileno(),),
                        stdout=log,
                        stderr=subprocess.STDOUT,
                    )
                finally:
                    log.close()
                processes.append(proc)
            registry.save(InstanceRecord(
                instance_id=instance, name=instance, kind="project", polaris_root=str(root),
                workspace=str(workspace), runtime_root=str(workspace / ".polaris" / "runtime"),
                backend_port=port, frontend_port=0, backend_url=origin, frontend_url="", token="",
                backend_pid=proc.pid, status="running",
                metadata={"backend_binding": "isolated_backend_instance", "backend_process_identity": {
                    "workspace": str(workspace), "pid": proc.pid, "instance_id": instance,
                }},
            ))
        async with httpx.AsyncClient(headers={"Authorization": "Bearer loopback-worker-test"}, trust_env=False, timeout=8) as api:
            for instance, workspace in (("project", parent), ("alpha", alpha), ("beta", beta)):
                async with asyncio.timeout(35):
                    while True:
                        assert all(proc.poll() is None for proc in processes), (root / f"{instance}.log").read_text(encoding="utf-8")[-1200:]
                        try:
                            ready = await api.get(urls[instance] + "/v2/engineering/work-plans", params={"workspace": str(workspace)})
                            if ready.status_code == 200:
                                break
                        except httpx.HTTPError:
                            pass
                        await asyncio.sleep(0.1)
            for instance, task_id in (("alpha", "a"), ("beta", "b")):
                claim = await api.post(
                    urls["project"] + f"/v2/engineering/work-plans/{sha}/claims",
                    json={
                        "workspace": str(parent),
                        "task_id": task_id,
                        "agent_id": instance + "-agent",
                        "pool_id": "physical",
                        "slots": 3,
                        "attempt_id": instance,
                        "capability": "implementation",
                    },
                )
                assert claim.status_code == 200, claim.text
                command = {"workspace": str(parent), "worker_instance": instance}
                path = urls["project"] + f"/v2/engineering/work-plans/{sha}/attempts/{instance}/"
                started = await api.post(path + "dispatch-worker", json=command, timeout=20)
                assert started.status_code == 200, started.text
                run = started.json()["worker"]["run"]
                async with asyncio.timeout(40):
                    while True:
                        observed = await api.post(path + "observe-worker", json=command)
                        assert observed.status_code == 200, observed.text
                        worker = observed.json()["worker"]
                        if worker["state"] == "settled":
                            break
                        await asyncio.sleep(0.1)
                assert worker["run_status"] == "completed", (root / f"{instance}.log").read_text(encoding="utf-8")[-1600:]
                submitted = await api.post(
                    urls["project"] + f"/v2/engineering/work-plans/{sha}/attempts/{instance}/submit-worker-candidate",
                    json={"workspace": str(parent)},
                    timeout=20,
                )
                assert submitted.status_code == 200, submitted.text
                verdict = await api.post(
                    urls["project"] + f"/v2/engineering/work-plans/{sha}/attempts/{instance}/verdict",
                    json={"workspace": str(parent), "approved": True, "reviewed_candidate_sha256": submitted.json()["candidate_sha256"]},
                )
                assert verdict.status_code == 200, verdict.text
                (root / instance / "shared.txt").write_text("later", encoding="utf-8")
            merge = await api.post(
                urls["project"] + f"/v2/engineering/work-plans/{sha}/claims",
                json={
                    "workspace": str(parent),
                    "task_id": "merge",
                    "agent_id": "integrator",
                    "pool_id": "physical",
                    "slots": 1,
                    "attempt_id": "merge-try",
                    "capability": "integration",
                },
            )
            assert merge.status_code == 200, merge.text
            conflicted = await api.post(
                urls["project"] + f"/v2/engineering/work-plans/{sha}/attempts/merge-try/integrate",
                json={"workspace": str(parent)},
                timeout=20,
            )
            assert conflicted.status_code == 422, conflicted.text
            assert "incompatible worker files" in conflicted.text
            assert not (parent / "delivery").exists()
            snapshot = await api.get(
                urls["project"] + "/v2/engineering/work-plans",
                params={"workspace": str(parent), "plan_sha256": sha},
            )
            assert snapshot.status_code == 200, snapshot.text
            visible = next(item for item in snapshot.json()["attempts"] if item["attempt_id"] == "merge-try")
            assert visible["conflict_path"] == "shared.txt"
            assert visible["retained_version"] and visible["retained_version"] != visible["rejected_version"]
            retry = urls["project"] + f"/v2/engineering/work-plans/{sha}/attempts/merge-try/integrate-known-version"
            refused = await api.post(retry, json={"workspace": str(parent), "known_version": visible["rejected_version"]}, timeout=20)
            assert refused.status_code == 422, refused.text
            assert not (parent / "delivery").exists()
            adopted = await api.post(retry, json={"workspace": str(parent), "known_version": visible["retained_version"]}, timeout=20)
            assert adopted.status_code == 200, adopted.text
            selected = parent / "delivery" / "shared.txt"
            assert hashlib.sha256(selected.read_bytes()).hexdigest() == visible["retained_version"]
            assert selected.read_text(encoding="utf-8") in {"alpha", "beta"}
            assert [ (root / name / "shared.txt").read_text(encoding="utf-8") for name in ("alpha", "beta") ] == ["later", "later"]
            merge_candidate = adopted.json()["candidate_sha256"]
            judged = await api.post(
                urls["project"] + f"/v2/engineering/work-plans/{sha}/attempts/merge-try/verdict",
                json={"workspace": str(parent), "approved": True, "reviewed_candidate_sha256": merge_candidate},
            )
            assert judged.status_code == 200, judged.text
            old_claim = await api.post(
                urls["project"] + f"/v2/engineering/work-plans/{sha}/claims",
                json={
                    "workspace": str(parent),
                    "task_id": "qa",
                    "agent_id": "acceptor",
                    "pool_id": "physical",
                    "slots": 1,
                    "attempt_id": "accept-old",
                    "capability": "acceptance",
                },
            )
            assert old_claim.status_code == 200, old_claim.text
            old_submit = await api.post(
                urls["project"] + f"/v2/engineering/work-plans/{sha}/attempts/accept-old/submission",
                json={
                    "workspace": str(parent),
                    "candidate_sha256": visible["rejected_version"],
                    "evidence": [{"kind": "observation", "ref": "declaration:placeholder"}],
                },
            )
            assert old_submit.status_code == 200, old_submit.text
            runs_db = parent / ".polaris" / "runtime" / "engineering" / "sessions.sqlite3"

            def parent_runs() -> int:
                if not runs_db.exists():
                    return 0
                with sqlite3.connect(f"file:{runs_db}?mode=ro", uri=True, timeout=2) as connection:
                    found = connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='runs'"
                    ).fetchone()
                    if found is None:
                        return 0
                    return int(connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0])

            before_runs = parent_runs()
            blocked = await api.post(
                urls["project"] + f"/v2/engineering/work-plans/{sha}/attempts/accept-old/review-integrated",
                json={"workspace": str(parent)},
                timeout=20,
            )
            assert blocked.status_code == 422, blocked.text
            assert "accepted integration candidate" in blocked.text
            assert parent_runs() == before_runs
            held = await api.get(
                urls["project"] + "/v2/engineering/work-plans",
                params={"workspace": str(parent), "plan_sha256": sha},
            )
            assert held.status_code == 200 and held.json()["product_outcome"] != "accepted", held.text
            placeholder = await api.post(
                urls["project"] + f"/v2/engineering/work-plans/{sha}/attempts/accept-old/verdict",
                json={
                    "workspace": str(parent),
                    "approved": True,
                    "reviewed_candidate_sha256": visible["rejected_version"],
                },
            )
            assert placeholder.status_code == 200, placeholder.text
            assert placeholder.json()["applied"] is False
            assert placeholder.json()["reason"] == "insufficient_evidence"
            assert placeholder.json()["view"]["product_outcome"] != "accepted"
            reopened = await api.post(
                urls["project"] + f"/v2/engineering/work-plans/{sha}/tasks/qa/reopen",
                json={"workspace": str(parent)},
            )
            assert reopened.status_code == 200, reopened.text
            assert reopened.json()["view"]["product_outcome"] != "accepted"
            claimed = await api.post(
                urls["project"] + f"/v2/engineering/work-plans/{sha}/claims",
                json={
                    "workspace": str(parent),
                    "task_id": "qa",
                    "agent_id": "acceptor",
                    "pool_id": "physical",
                    "slots": 1,
                    "attempt_id": "accept-try",
                    "capability": "acceptance",
                },
            )
            assert claimed.status_code == 200, claimed.text
            submitted = await api.post(
                urls["project"] + f"/v2/engineering/work-plans/{sha}/attempts/accept-try/submission",
                json={
                    "workspace": str(parent),
                    "candidate_sha256": merge_candidate,
                    "evidence": [{"kind": "artifact", "ref": "workspace:delivery/_polaris_candidate.json"}],
                },
            )
            assert submitted.status_code == 200, submitted.text
            clause = "both: \"Both reports stay available.\""
            for response in (
                {"choices": [{"message": {"role": "assistant", "content": "Ready for the independent reviewer."}, "finish_reason": "stop"}]},
                {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": [{"id": "qa-read", "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"file": "delivery/_polaris_candidate.json"})}}]}, "finish_reason": "tool_calls"}]},
                {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": [{"id": "qa-proof", "type": "function", "function": {"name": "report_review", "arguments": json.dumps({"approved": True, "feedback": "Read the current integrated marker and checked the frozen criterion.", "clause_findings": [{"clause": clause, "status": "pass", "evidence": "qa-read"}]})}}]}, "finish_reason": "tool_calls"}]},
            ):
                scripted_provider.enqueue_json(response)
            bound = await api.post(
                urls["project"] + f"/v2/engineering/work-plans/{sha}/attempts/accept-try/review-integrated",
                json={"workspace": str(parent)},
                timeout=45,
            )
            assert bound.status_code == 200, bound.text
            accepted = bound.json()["view"]
            qa = accepted["acceptance"]["independent_qa"]
            assert accepted["product_outcome"] == "accepted"
            assert (qa["status"], qa["source"], qa["candidate_sha256"]) == (
                "verified", "engineering_run", merge_candidate,
            )
            replay = await api.post(
                urls["project"] + f"/v2/engineering/work-plans/{sha}/attempts/accept-try/independent-qa",
                json={"workspace": str(parent), "session_id": qa["session_id"]},
            )
            assert replay.status_code == 200 and replay.json()["replayed"], replay.text
            assert replay.json()["view"]["product_outcome"] == "accepted"
    finally:
        import shutil
        kept = Path("/tmp/polaris-registered-qa-workspace")
        if kept.exists():
            shutil.rmtree(kept)
        shutil.copytree(root, kept, dirs_exist_ok=True)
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
