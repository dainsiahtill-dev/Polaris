"""One registered loopback destination for engineering worker admission, with no redirects or proxies."""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
from typing import Any

import httpx
from polaris.cells.instances.public.service import query_instance_records
from polaris.delivery.research_peer import registered_research_instance
from polaris.kernelone.concurrency import get_concurrency_manager


class WorkerAdmissionResponseError(RuntimeError):
    def __init__(self, status_code: int, category: str) -> None:
        self.status_code = status_code
        self.category = category
        super().__init__(f"worker endpoint returned HTTP {status_code} ({category})")


async def _failure(response:httpx.Response)->WorkerAdmissionResponseError:
    body=bytearray()
    if response.headers.get("content-encoding","identity")=="identity":
        async for chunk in response.aiter_raw():
            body.extend(chunk[:2049-len(body)])
            if len(body)>2048:
                break
    # Match only fixed diagnostic codes. Remote text may contain a URL or a credential.
    message=body.decode("utf-8",errors="replace").lower() if len(body)<=2048 else ""
    markers=(("workspace busy","workspace_busy"),("active writer","workspace_busy"),("locked","workspace_busy"),
             ("lease","shared_capacity"),("capacity","shared_capacity"),("scope","permission_scope"),("profile","permission_scope"),
             ("binding","worker_binding"),("grant","worker_grant"),("deadline","deadline"),("unavailable","dependency_unavailable"),
             ("no such table","storage_schema"),("cannot import","host_dependency"),("identity","peer_identity"))
    category=next((code for clue,code in markers if clue in message),"internal_error" if response.status_code>=500 else "request_rejected")
    return WorkerAdmissionResponseError(response.status_code,category)


def resolve_worker_peer(instance_id: str) -> dict[str, Any]:
    peer = registered_research_instance(instance_id)
    records = query_instance_records()
    if not isinstance(records, list):
        raise PermissionError("engineering worker registry is unavailable")
    matches = [r for r in records if r.get("instance_id") == instance_id and r.get("workspace") == peer["workspace"]]
    if len(matches) != 1 or type(matches[0].get("backend_pid")) is not int:
        raise PermissionError("engineering worker no longer has a unique registered backend")
    # Verify the listener again against the just-read PID in case registration changed.
    from urllib.parse import urlsplit

    from polaris.delivery.research_peer import _owns_listener

    origin = urlsplit(peer["backend_url"])
    if origin.port != matches[0].get("backend_port") or not _owns_listener(
        matches[0]["backend_pid"], origin.port or 0, origin.hostname or ""
    ):
        raise PermissionError("engineering worker registration changed during endpoint resolution")
    return {**peer, "backend_pid": matches[0]["backend_pid"]}


def local_worker_instance(workspace: Path) -> str:
    records = query_instance_records()
    if not isinstance(records, list):
        raise PermissionError("engineering worker registry is unavailable")
    candidates = [
        r["instance_id"]
        for r in records
        if r.get("backend_pid") == os.getpid() and r.get("workspace") == str(workspace.resolve(strict=True))
    ]
    if len(candidates) != 1 or resolve_worker_peer(candidates[0])["backend_pid"] != os.getpid():
        raise PermissionError("this backend has no unique registered worker identity")
    return str(candidates[0])


async def _headers(peer:dict[str,Any],parent_instance:str)->dict[str,str]:
    # Import the public owner policy via this host's configuration; credentials never
    # enter the model, journal, redirect chain, or response. The child rereads the intent.
    from polaris.cells.roles.runtime.public.engineering_service import EngineeringRunService

    remote = await asyncio.get_running_loop().run_in_executor(get_concurrency_manager().get_io_pool(), resolve_worker_peer, peer["instance_id"])
    if remote != peer:
        raise PermissionError("worker endpoint or process changed before dispatch")
    credential_env = EngineeringRunService.work_worker_credential_env(parent_instance, peer["instance_id"])
    headers = {"Accept-Encoding":"identity"}
    if credential_env:
        value = os.environ.get(credential_env, "")
        if not value or any(not 33 <= ord(c) <= 126 for c in value):
            raise PermissionError("host worker credential is unavailable")
        headers["Authorization"] = "Bearer " + value
    return headers


async def send_to_worker(peer: dict[str, Any], parent_instance: str, plan_sha256: str, attempt_id: str) -> None:
    headers=await _headers(peer,parent_instance)
    body = {
        "workspace": peer["workspace"],
        "parent_instance": parent_instance,
        "plan_sha256": plan_sha256,
        "attempt_id": attempt_id,
    }
    try:
        async with (
            httpx.AsyncClient(base_url=peer["backend_url"], trust_env=False, follow_redirects=False, timeout=15) as client,
            client.stream("POST", "/v2/engineering/runs/accept-worker", json=body, headers=headers) as response,
        ):
            if response.status_code not in {200, 201, 202}:
                raise await _failure(response)
    except httpx.HTTPError as exc:
        raise RuntimeError("worker admission transport did not confirm an outcome") from exc


async def fetch_worker_outputs(peer:dict[str,Any],parent_instance:str,session_id:str,verification_seq:int,checkpoint_sha256:str,include_contents:bool)->dict[str,Any]:
    if not re.fullmatch(r"worker-[0-9a-f]{64}",session_id) or not re.fullmatch(r"[0-9a-f]{64}",checkpoint_sha256) or verification_seq<1:
        raise ValueError("invalid immutable worker export identity")
    headers=await _headers(peer,parent_instance)
    limit=(96 if include_contents else 1)*1024*1024
    params={"workspace":peer["workspace"],"parent_instance":parent_instance,"verification_seq":verification_seq,
            "checkpoint_sha256":checkpoint_sha256,"include_contents":str(include_contents).lower()}
    async with (
        httpx.AsyncClient(base_url=peer["backend_url"],trust_env=False,follow_redirects=False,timeout=30) as client,
        client.stream("GET",f"/v2/engineering/runs/{session_id}/worker-artifacts",params=params,headers=headers) as response,
    ):
        if response.status_code!=200:
            raise await _failure(response)
        if response.headers.get("content-encoding","identity")!="identity":
            raise ValueError("worker export requires an identity byte stream")
        body=bytearray()
        async for chunk in response.aiter_raw():
            if len(body)+len(chunk)>limit:
                raise ValueError("worker export exceeds its byte bound")
            body.extend(chunk)
    document=json.loads(body.decode("utf-8"))
    if not isinstance(document,dict):
        raise ValueError("invalid worker export")
    return document
