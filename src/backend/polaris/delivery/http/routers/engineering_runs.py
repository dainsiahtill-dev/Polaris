"""Thin authenticated HTTP facade for the workspace's engineering owner."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from polaris.bootstrap.config import Settings
from polaris.bootstrap.engineering_runtime import (
    engineering_error_status,
    engineering_limits,
    get_engineering_service,
    observe_engineering_run,
    resolve_engineering_profile,
    start_engineering_run,
)
from polaris.cells.roles.runtime.internal.engineering_session import EngineeringSessionStore
from polaris.cells.roles.runtime.public.engineering_service import EngineeringRunService
from polaris.delivery.http.dependencies import require_auth
from polaris.delivery.http.routers.engineering_research_exchange import router as research_exchange_router
from polaris.kernelone.concurrency import get_concurrency_manager
from pydantic import BaseModel, Field

router = APIRouter(prefix="/v2/engineering", tags=["engineering"], dependencies=[Depends(require_auth)])


class EngineeringRunRequest(BaseModel):
    """User intent and profile selection; raw grants are never accepted."""

    model_config = {"extra": "forbid"}
    instruction: str = Field(min_length=1)
    workspace: str = Field(min_length=1)
    workflow: Literal["direct", "collaborative"] = "direct"
    role: Literal["pm", "chief_engineer", "director", "qa"] = "director"
    permission_profile_id: str | None = None
    required_checks: tuple[str, ...] = ()
    research: dict[str, Any] | None = None
    request_key: str | None = None


class EngineeringRunActionRequest(BaseModel):
    """Optional workspace assertion; action bodies cannot replace saved policy."""

    model_config = {"extra": "forbid"}
    workspace: str | None = None


class WorkPlanFromGoalRequest(BaseModel):
    model_config = {"extra": "forbid"}
    workspace: str = Field(min_length=1)
    request_key: str = Field(min_length=1)
    project: str = Field(min_length=1)
    goal: str = Field(min_length=1)
    materials: tuple[str, ...] = ()


class WorkPlanPublishRequest(BaseModel):
    """Explicit project plan. This body does not start a direct engineering run."""

    model_config = {"extra": "forbid"}
    workspace: str = Field(min_length=1)
    request_key: str = Field(min_length=1)
    plan: dict[str, Any]


class WorkClaimRequest(BaseModel):
    model_config = {"extra": "forbid"}
    workspace: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    agent_id: str = Field(min_length=1)
    pool_id: str = Field(min_length=1)
    slots: int | None = Field(default=None, ge=1, le=256)
    attempt_id: str = Field(min_length=1)
    capability: str | None = None
    permission: str | None = None
    device: str | None = None
    subscription_remainder: int | None = None
    subscription_observed: bool = False


class WorkEvidenceItem(BaseModel):
    model_config = {"extra": "forbid"}
    kind: Literal["command", "artifact", "observation"]
    ref: str = Field(min_length=1)


class WorkSubmitRequest(BaseModel):
    model_config = {"extra": "forbid"}
    workspace: str = Field(min_length=1)
    candidate_sha256: str = Field(min_length=64, max_length=64)
    evidence: tuple[WorkEvidenceItem, ...] = Field(min_length=1)


class WorkFindingItem(BaseModel):
    model_config = {"extra": "forbid"}
    criterion_id: str = Field(min_length=1)
    deed_ref: str = Field(min_length=1)


class WorkVerdictRequest(BaseModel):
    model_config = {"extra": "forbid"}
    workspace: str = Field(min_length=1)
    approved: bool
    findings: tuple[WorkFindingItem, ...] = ()
    located_task_ids: tuple[str, ...] = ()
    reviewed_candidate_sha256: str | None = None
    research_outcome: Literal["falsified"] | None = None


class WorkReconcileRequest(BaseModel):
    model_config = {"extra": "forbid"}
    workspace: str = Field(min_length=1)
    observation: Literal["no_effect", "unknown", "release_unknown"]


class WorkReopenRequest(BaseModel):
    model_config = {"extra": "forbid"}
    workspace: str = Field(min_length=1)


class WorkReviseRequest(BaseModel):
    model_config = {"extra": "forbid"}
    workspace: str = Field(min_length=1)


class WorkDispatchReadyRequest(BaseModel):
    model_config = {"extra": "forbid"}
    workspace: str = Field(min_length=1)


class WorkWorkerTargetRequest(BaseModel):
    model_config = {"extra": "forbid"}
    workspace: str = Field(min_length=1)
    worker_instance: str = Field(min_length=1)


class WorkWorkerAcceptRequest(BaseModel):
    model_config = {"extra": "forbid"}
    workspace: str = Field(min_length=1)
    parent_instance: str = Field(min_length=1)
    plan_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    attempt_id: str = Field(min_length=1)


class WorkIndependentQARequest(BaseModel):
    model_config = {"extra": "forbid"}
    workspace: str = Field(min_length=1)
    session_id: str = Field(min_length=1)



class WorkAdoptionRequest(BaseModel):
    """Host-derived adoption. Client artifact paths and parent profiles are rejected."""

    model_config = {"extra": "forbid"}
    workspace: str = Field(min_length=1)


class WorkKnownVersionRequest(BaseModel):
    """Retry one recorded conflict by naming the retained file version. The host still chooses the destination."""

    model_config = {"extra": "forbid"}
    workspace: str = Field(min_length=1)
    known_version: str = Field(pattern=r"^[0-9a-f]{64}$")


def _bound(request: Request, body_workspace: str | None = None) -> tuple[EngineeringRunService, Settings, Path]:
    service = get_engineering_service(request.app.state)
    state = getattr(request.app.state, "app_state", None)
    settings = getattr(state, "settings", None) or request.app.state.settings
    workspace = Path(request.query_params.get("workspace", str(service.workspace))).expanduser().resolve()
    if workspace != service.workspace:
        raise PermissionError("engineering service workspace mismatch")
    if body_workspace is not None and Path(body_workspace).expanduser().resolve() != service.workspace:
        raise PermissionError("engineering service workspace mismatch")
    return service, settings, workspace


def _error(error: Exception) -> HTTPException:
    return HTTPException(status_code=engineering_error_status(error), detail=str(error))


async def _read_response(request: Request, read: Callable[[EngineeringRunService, Path], object]) -> JSONResponse:
    """Keep workspace resolution, KFS/SQL reads and JSON encoding off ASGI.

    Reuse K1's bounded IO pool. A cancelled request may finish its read there;
    the worker owns no execution/cancellation handles or persistent cache.
    """

    def response() -> JSONResponse:
        service, _settings, workspace = _bound(request)
        return JSONResponse(read(service, workspace))

    return await asyncio.get_running_loop().run_in_executor(get_concurrency_manager().get_io_pool(), response)


@router.post("/runs")
async def create_run(payload: EngineeringRunRequest, request: Request) -> dict[str, Any]:
    try:
        service, settings, _workspace = _bound(request)
        return await start_engineering_run(service, settings, **payload.model_dump())
    except (KeyError, OSError, ValueError, RuntimeError) as error:
        raise _error(error) from error


@router.get("/requests/{request_key}")
async def find_request(request_key: str, request: Request) -> JSONResponse:
    """Find a committed request; absence cannot resolve an in-flight effect."""

    def read(service: EngineeringRunService, workspace: Path) -> dict[str, Any]:
        identity = service.request_identity(request_key, workspace=workspace)
        if identity is None:
            raise KeyError(f"no committed engineering request found: {request_key}")
        return {
            **observe_engineering_run(service, identity["session_id"], workspace),
            "request_identity": {key: value for key, value in identity.items() if key != "session_id"},
        }

    try:
        return await _read_response(request, read)
    except (KeyError, OSError, ValueError, RuntimeError) as error:
        raise _error(error) from error


@router.get("/research/{project}/laboratories")
async def get_research_laboratories(
    project: str, request: Request, lab: str | None = None, offset: int = 0, limit: int = 50
) -> JSONResponse:
    def read(service: EngineeringRunService, workspace: Path) -> dict[str, Any]:
        return service.research_laboratories(project, workspace=workspace, lab=lab, offset=offset, limit=limit)

    try:
        return await _read_response(request, read)
    except (KeyError, OSError, ValueError, RuntimeError) as error:
        raise _error(error) from error


@router.get("/runs/{session_id}/research-plan")
async def get_run_research_plan(session_id: str, request: Request) -> JSONResponse:
    try:
        return await _read_response(
            request, lambda service, workspace: service.research_plan(session_id, workspace=workspace)
        )
    except (KeyError, OSError, ValueError, RuntimeError) as error:
        raise _error(error) from error


@router.get("/runs/current")
async def get_current_run(request: Request) -> JSONResponse:
    """Read current workspace facts through the injected engineering owner."""

    def read(service: EngineeringRunService, workspace: Path) -> dict[str, Any] | None:
        session_id = service.current_session_id(workspace=workspace)
        return observe_engineering_run(service, session_id, workspace) if session_id is not None else None

    try:
        return await _read_response(request, read)
    except (KeyError, OSError, ValueError, RuntimeError) as error:
        raise _error(error) from error


def observation_image(store: EngineeringSessionStore, session_id: str, call_id: str, index: int) -> tuple[bytes, str]:
    """Read one stored frame and verify it against the recorded digest."""

    if index < 0:
        raise ValueError("image index must be nonnegative")
    for event in store.load_events(session_id):
        payload = event["payload"]
        if payload.get("tool") != "browser_observe" or payload.get("call_id") != call_id:
            continue
        if payload.get("ok") is not True:
            raise ValueError("observation did not succeed")
        images = payload.get("images")
        if not isinstance(images, list) or index >= len(images):
            raise ValueError("image index out of range")
        image = images[index]
        if not isinstance(image, dict):
            raise ValueError("image entry is malformed")
        try:
            raw = base64.b64decode(str(image.get("data_base64") or ""), validate=True)
        except (binascii.Error, ValueError) as error:
            raise ValueError("stored image bytes are not valid base64") from error
        if hashlib.sha256(raw).hexdigest() != image.get("sha256"):
            raise ValueError("stored image bytes failed integrity verification")
        return raw, str(image.get("media_type") or "image/jpeg")
    raise KeyError(f"no such browser observation: {call_id}")


@router.get("/runs/{session_id}/observations/{call_id}/images/{index}")
async def get_observation_image(session_id: str, call_id: str, index: int, request: Request) -> Response:
    """Serve one captured frame's bytes.

    The live event stream deliberately carries image metadata only, so the
    transport stays bounded and SQLite stays the single source of truth. The
    console fetches the frame here instead of receiving an unusable placeholder.
    """

    def read() -> tuple[bytes, str]:
        service, _settings, _workspace = _bound(request)
        return observation_image(service.store, session_id, call_id, index)

    try:
        raw, media_type = await asyncio.get_running_loop().run_in_executor(
            get_concurrency_manager().get_io_pool(), read
        )
    except (KeyError, OSError, ValueError, RuntimeError) as error:
        raise _error(error) from error
    return Response(content=raw, media_type=media_type)


@router.get("/runs/{session_id}")
async def get_run(session_id: str, request: Request) -> JSONResponse:
    try:
        return await _read_response(
            request, lambda service, workspace: observe_engineering_run(service, session_id, workspace)
        )
    except (KeyError, OSError, ValueError, RuntimeError) as error:
        raise _error(error) from error


@router.post("/runs/{session_id}/cancel")
async def cancel_run(
    session_id: str, request: Request, payload: EngineeringRunActionRequest | None = None
) -> JSONResponse:
    try:
        service, _settings, workspace = _bound(request, payload.workspace if payload is not None else None)
        await service.cancel(session_id, workspace=workspace)
        return await _read_response(request, lambda owner, bound: observe_engineering_run(owner, session_id, bound))
    except (KeyError, OSError, ValueError, RuntimeError) as error:
        raise _error(error) from error


@router.post("/runs/{session_id}/resume")
async def resume_run(
    session_id: str, request: Request, payload: EngineeringRunActionRequest | None = None
) -> JSONResponse:
    try:
        service, _settings, workspace = _bound(request, payload.workspace if payload is not None else None)
        await service.resume(session_id, workspace=workspace)
        return await _read_response(request, lambda owner, bound: observe_engineering_run(owner, session_id, bound))
    except (KeyError, OSError, ValueError, RuntimeError) as error:
        raise _error(error) from error


@router.get("/work-plans")
async def get_work_plan(
    request: Request, plan_sha256: str | None = None, request_key: str | None = None
) -> JSONResponse:
    """Initial project snapshot. Live updates stay on the engineering event rail."""

    def read(service: EngineeringRunService, workspace: Path) -> dict[str, Any]:
        return service.work_plan_view(workspace=workspace, plan_sha256=plan_sha256, request_key=request_key)

    try:
        return await _read_response(request, read)
    except (KeyError, OSError, ValueError, RuntimeError, PermissionError) as error:
        raise _error(error) from error


@router.post("/work-plans/from-goal")
async def post_work_plan_from_goal(payload: WorkPlanFromGoalRequest, request: Request) -> JSONResponse:
    try:
        owner, settings, workspace = _bound(request, payload.workspace)
        result = await owner.author_work_plan(
            workspace=workspace,
            request_key=payload.request_key,
            project=payload.project,
            goal=payload.goal,
            materials=payload.materials,
            limits=engineering_limits(settings),
        )
        return JSONResponse(result)
    except (KeyError, OSError, ValueError, RuntimeError, PermissionError) as error:
        evidence = getattr(error, "evidence", None)
        if isinstance(error, ValueError) and isinstance(evidence, dict):
            raise HTTPException(status_code=422, detail=evidence) from error
        raise _error(error) from error


async def _work_plan_command(
    request: Request,
    payload: WorkPlanPublishRequest
    | WorkClaimRequest
    | WorkSubmitRequest
    | WorkVerdictRequest
    | WorkReconcileRequest
    | WorkReopenRequest
    | WorkReviseRequest
    | WorkIndependentQARequest,
    select: Callable[[EngineeringRunService], Callable[..., dict[str, Any]]],
    **identity: str,
) -> JSONResponse:
    """Validate the host binding, then execute and encode once on the bounded IO pool."""
    try:
        service, _settings, workspace = _bound(request, payload.workspace)
        service.bind_publication_loop()

        def execute() -> JSONResponse:
            arguments = payload.model_dump(mode="json", exclude={"workspace"})
            result = select(service)(workspace=workspace, **identity, **arguments)
            return JSONResponse(result)

        return await asyncio.get_running_loop().run_in_executor(get_concurrency_manager().get_io_pool(), execute)
    except (KeyError, OSError, ValueError, RuntimeError, PermissionError) as error:
        raise _error(error) from error


@router.post("/work-plans")
async def post_work_plan(payload: WorkPlanPublishRequest, request: Request) -> JSONResponse:
    return await _work_plan_command(request, payload, lambda owner: owner.publish_work_plan)


@router.post("/work-plans/{plan_sha256}/claims")
async def post_work_claim(plan_sha256: str, payload: WorkClaimRequest, request: Request) -> JSONResponse:
    return await _work_plan_command(request, payload, lambda owner: owner.claim_work, plan_sha256=plan_sha256)


@router.post("/work-plans/{plan_sha256}/attempts/{attempt_id}/submission")
async def post_work_submission(
    plan_sha256: str, attempt_id: str, payload: WorkSubmitRequest, request: Request
) -> JSONResponse:
    return await _work_plan_command(
        request, payload, lambda owner: owner.submit_work, plan_sha256=plan_sha256, attempt_id=attempt_id
    )


@router.post("/work-plans/{plan_sha256}/attempts/{attempt_id}/verdict")
async def post_work_verdict(
    plan_sha256: str, attempt_id: str, payload: WorkVerdictRequest, request: Request
) -> JSONResponse:
    return await _work_plan_command(
        request, payload, lambda owner: owner.judge_work, plan_sha256=plan_sha256, attempt_id=attempt_id
    )


@router.post("/work-plans/{plan_sha256}/attempts/{attempt_id}/reconcile")
async def post_work_reconcile(
    plan_sha256: str, attempt_id: str, payload: WorkReconcileRequest, request: Request
) -> JSONResponse:
    return await _work_plan_command(
        request, payload, lambda owner: owner.reconcile_work_attempt, plan_sha256=plan_sha256, attempt_id=attempt_id
    )


@router.post("/work-plans/{plan_sha256}/dispatch-ready")
async def post_dispatch_ready(plan_sha256: str, payload: WorkDispatchReadyRequest, request: Request) -> JSONResponse:
    from polaris.delivery.engineering_worker_peer import local_worker_instance, resolve_worker_peer, send_to_worker

    try:
        owner, settings, workspace = _bound(request, payload.workspace)
        result = await owner.dispatch_ready_work(
            workspace=workspace, plan_sha256=plan_sha256, local_instance=local_worker_instance,
            resolve_profile=lambda profile: resolve_engineering_profile(settings, workspace, profile),
            limits=engineering_limits(settings), resolve_peer=resolve_worker_peer, send_to_worker=send_to_worker,
        )
        return JSONResponse(result)
    except (KeyError, OSError, ValueError, RuntimeError, PermissionError) as error:
        raise _error(error) from error


async def _work_worker_response(
    request: Request, workspace_name: str, plan_sha256: str, attempt_id: str, peer_instance: str,
    action: Literal["dispatch", "accept", "observe"],
) -> JSONResponse:
    try:
        owner, settings, workspace = _bound(request, workspace_name)
        from polaris.delivery.engineering_worker_peer import local_worker_instance, resolve_worker_peer, send_to_worker

        local = await asyncio.get_running_loop().run_in_executor(
            get_concurrency_manager().get_io_pool(), local_worker_instance, workspace
        )
        parent, worker = (peer_instance, local) if action == "accept" else (local, peer_instance)
        if action == "observe":
            result = await owner.observe_work_worker(
                workspace=workspace, parent_instance=parent, worker_instance=worker,
                plan_sha256=plan_sha256, attempt_id=attempt_id, resolve_peer=resolve_worker_peer,
            )
        else:
            profile = owner.work_worker_profile(parent, worker)
            scope = resolve_engineering_profile(settings, workspace, profile)
            limits = engineering_limits(settings)
            if action == "accept":
                result = await owner.accept_work_worker(
                    workspace=workspace, parent_instance=parent, worker_instance=worker, plan_sha256=plan_sha256,
                    attempt_id=attempt_id, resolve_peer=resolve_worker_peer, scope=scope, limits=limits,
                )
            else:
                result = await owner.dispatch_work_worker(
                    workspace=workspace, parent_instance=parent, worker_instance=worker, plan_sha256=plan_sha256,
                    attempt_id=attempt_id, resolve_peer=resolve_worker_peer, scope=scope, limits=limits, send_to_worker=send_to_worker,
                )
        return JSONResponse(result)
    except (KeyError, OSError, ValueError, RuntimeError, PermissionError) as error:
        raise _error(error) from error


@router.post("/work-plans/{plan_sha256}/attempts/{attempt_id}/dispatch-worker")
async def post_dispatch_worker(
    plan_sha256: str, attempt_id: str, payload: WorkWorkerTargetRequest, request: Request
) -> JSONResponse:
    return await _work_worker_response(request, payload.workspace, plan_sha256, attempt_id, payload.worker_instance, "dispatch")


@router.post("/work-plans/{plan_sha256}/attempts/{attempt_id}/observe-worker")
async def post_observe_worker(
    plan_sha256: str, attempt_id: str, payload: WorkWorkerTargetRequest, request: Request
) -> JSONResponse:
    return await _work_worker_response(request, payload.workspace, plan_sha256, attempt_id, payload.worker_instance, "observe")



@router.post("/work-plans/{plan_sha256}/attempts/{attempt_id}/submit-worker-candidate")
async def post_submit_worker_candidate(
    plan_sha256: str, attempt_id: str, payload: WorkAdoptionRequest, request: Request
) -> JSONResponse:
    try:
        owner, _settings, workspace = _bound(request, payload.workspace)
        from polaris.delivery.engineering_worker_peer import (
            fetch_worker_outputs,
            local_worker_instance,
            resolve_worker_peer,
        )

        parent = await asyncio.get_running_loop().run_in_executor(
            get_concurrency_manager().get_io_pool(), local_worker_instance, workspace
        )
        result = await owner.adopt_worker_candidate(
            workspace=workspace,
            plan_sha256=plan_sha256,
            attempt_id=attempt_id,
            parent_instance=parent,
            resolve_peer=resolve_worker_peer,
            fetch_outputs=fetch_worker_outputs,
        )
        return JSONResponse(result)
    except (KeyError, OSError, ValueError, RuntimeError, PermissionError) as error:
        raise _error(error) from error


@router.post("/work-plans/{plan_sha256}/attempts/{attempt_id}/integrate")
async def post_integrate_worker_candidates(
    plan_sha256: str, attempt_id: str, payload: WorkAdoptionRequest, request: Request
) -> JSONResponse:
    try:
        owner, settings, workspace = _bound(request, payload.workspace)
        destination = settings.server.engineering_integration_destination
        if not destination:
            raise ValueError("host integration destination is not configured")
        from polaris.delivery.engineering_worker_peer import (
            fetch_worker_outputs,
            local_worker_instance,
            resolve_worker_peer,
        )

        parent = await asyncio.get_running_loop().run_in_executor(
            get_concurrency_manager().get_io_pool(), local_worker_instance, workspace
        )
        scope = resolve_engineering_profile(
            settings, workspace, settings.server.engineering_default_permission_profile_id
        )
        result = await owner.integrate_adopted_workers(
            workspace=workspace,
            plan_sha256=plan_sha256,
            attempt_id=attempt_id,
            parent_instance=parent,
            destination=destination,
            scope=scope,
            limits=engineering_limits(settings),
            resolve_peer=resolve_worker_peer,
            fetch_outputs=fetch_worker_outputs,
        )
        return JSONResponse(result)
    except (KeyError, OSError, ValueError, RuntimeError, PermissionError) as error:
        raise _error(error) from error


@router.post("/work-plans/{plan_sha256}/attempts/{attempt_id}/integrate-known-version")
async def post_retry_known_integration(
    plan_sha256: str, attempt_id: str, payload: WorkKnownVersionRequest, request: Request
) -> JSONResponse:
    try:
        owner, settings, workspace = _bound(request, payload.workspace)
        destination = settings.server.engineering_integration_destination
        if not destination:
            raise ValueError("host integration destination is not configured")
        from polaris.delivery.engineering_worker_peer import (
            fetch_worker_outputs,
            local_worker_instance,
            resolve_worker_peer,
        )

        parent = await asyncio.get_running_loop().run_in_executor(
            get_concurrency_manager().get_io_pool(), local_worker_instance, workspace
        )
        scope = resolve_engineering_profile(
            settings, workspace, settings.server.engineering_default_permission_profile_id
        )
        result = await owner.retry_known_integration(
            workspace=workspace,
            plan_sha256=plan_sha256,
            attempt_id=attempt_id,
            parent_instance=parent,
            destination=destination,
            scope=scope,
            limits=engineering_limits(settings),
            resolve_peer=resolve_worker_peer,
            fetch_outputs=fetch_worker_outputs,
            known_version=payload.known_version,
        )
        return JSONResponse(result)
    except (KeyError, OSError, ValueError, RuntimeError, PermissionError) as error:
        raise _error(error) from error


@router.get("/runs/{session_id}/worker-artifacts")
async def get_worker_artifacts(
    session_id: str,
    request: Request,
    workspace: str,
    parent_instance: str,
    verification_seq: int,
    checkpoint_sha256: str,
    include_contents: bool = False,
) -> JSONResponse:
    try:
        owner, _settings, bound = _bound(request, workspace)
        from polaris.delivery.engineering_worker_peer import local_worker_instance

        local = await asyncio.get_running_loop().run_in_executor(
            get_concurrency_manager().get_io_pool(), local_worker_instance, bound
        )
        result = await asyncio.get_running_loop().run_in_executor(
            get_concurrency_manager().get_io_pool(),
            lambda: owner.export_worker_artifacts(
                workspace=bound,
                session_id=session_id,
                local_instance=local,
                parent_instance=parent_instance,
                verification_seq=verification_seq,
                checkpoint_sha256=checkpoint_sha256,
                include_contents=include_contents,
            ),
        )
        return JSONResponse(result)
    except (KeyError, OSError, ValueError, RuntimeError, PermissionError) as error:
        raise _error(error) from error

@router.post("/runs/accept-worker")
async def post_accept_worker(payload: WorkWorkerAcceptRequest, request: Request) -> JSONResponse:
    return await _work_worker_response(request, payload.workspace, payload.plan_sha256, payload.attempt_id, payload.parent_instance, "accept")


@router.get("/work-plans/{plan_sha256}/attempts/{attempt_id}/qa-request")
async def get_independent_qa_request(plan_sha256: str, attempt_id: str, request: Request) -> JSONResponse:
    try:
        return await _read_response(
            request,
            lambda owner, workspace: owner.work_plan_qa_request(
                workspace=workspace, plan_sha256=plan_sha256, attempt_id=attempt_id
            ),
        )
    except (KeyError, OSError, ValueError, RuntimeError, PermissionError) as error:
        raise _error(error) from error


@router.post("/work-plans/{plan_sha256}/attempts/{attempt_id}/review-integrated")
async def post_review_integrated_candidate(
    plan_sha256: str, attempt_id: str, payload: WorkAdoptionRequest, request: Request
) -> JSONResponse:
    try:
        owner, settings, workspace = _bound(request, payload.workspace)
        scope = resolve_engineering_profile(
            settings, workspace, settings.server.engineering_default_permission_profile_id
        )
        result = await owner.review_integrated_candidate(
            workspace=workspace,
            plan_sha256=plan_sha256,
            attempt_id=attempt_id,
            scope=scope,
            limits=engineering_limits(settings),
        )
        return JSONResponse(result)
    except (KeyError, OSError, ValueError, RuntimeError, PermissionError) as error:
        raise _error(error) from error


@router.post("/work-plans/{plan_sha256}/attempts/{attempt_id}/independent-qa")
async def post_independent_work_qa(
    plan_sha256: str, attempt_id: str, payload: WorkIndependentQARequest, request: Request
) -> JSONResponse:
    return await _work_plan_command(
        request, payload, lambda owner: owner.bind_work_plan_qa, plan_sha256=plan_sha256, attempt_id=attempt_id
    )


@router.post("/work-plans/{plan_sha256}/tasks/{task_id}/revise")
async def post_work_revise(
    plan_sha256: str, task_id: str, payload: WorkReviseRequest, request: Request
) -> JSONResponse:
    return await _work_plan_command(
        request, payload, lambda owner: owner.revise_accepted_task, plan_sha256=plan_sha256, task_id=task_id
    )


@router.post("/work-plans/{plan_sha256}/tasks/{task_id}/reopen")
async def post_work_reopen(
    plan_sha256: str, task_id: str, payload: WorkReopenRequest, request: Request
) -> JSONResponse:
    return await _work_plan_command(
        request, payload, lambda owner: owner.reopen_work_task, plan_sha256=plan_sha256, task_id=task_id
    )


router.include_router(research_exchange_router)
