"""Workspace-bound entry for the engineering loop and its single session store."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import subprocess
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from contextvars import ContextVar
from dataclasses import asdict, replace
from functools import partial
from pathlib import Path
from typing import Any, Literal, cast

from polaris.cells.roles.runtime.internal.engineering_acceptance import (
    bind_host_persistence_check,
    extract_goal_clauses,
)
from polaris.cells.roles.runtime.internal.engineering_capacity_admission import (
    EngineeringCapacityAdmission as EngineeringCapacityAdmission,
)
from polaris.cells.roles.runtime.internal.engineering_io import run_owned_io as _observe_in_io
from polaris.cells.roles.runtime.internal.engineering_lessons import (
    pinned_counterexamples,
    project_counterexamples,
)
from polaris.cells.roles.runtime.internal.engineering_qualified_routing import (
    choose_qualified_bindings,
    conditions_digest,
    load_routing_record,
)
from polaris.cells.roles.runtime.internal.engineering_session import (
    EngineeringSessionConflictError as EngineeringSessionConflictError,
    EngineeringSessionStore,
    WorkspaceBusyError,
)
from polaris.cells.roles.runtime.internal.engineering_web_probe import find_web_entry
from polaris.cells.roles.runtime.public.contracts.engineering_run import (
    ArtifactObservation,
    BrowserObservationConfig,
    PermissionScope,
    RoleRunCommand,
    RoleRunResult,
    RunLimits,
    ToolObservation,
)
from polaris.kernelone.concurrency import get_concurrency_manager
from polaris.kernelone.events.final_request_evidence import ContextSnapshotReferenceOwnerV1
from polaris.kernelone.exceptions import PathSecurityError
from polaris.kernelone.llm.engine import ContextSnapshotAuditPinRepository
from polaris.kernelone.llm.engine.client import ProviderConfig, ResilientLLMClient
from polaris.kernelone.llm.engine.contracts import AIRequest, AIResponse, TaskType
from polaris.kernelone.llm.engine.executor import AIExecutor, resolve_provider_model
from polaris.kernelone.llm.engine.invocation_budget import invoke_with_budget
from polaris.kernelone.llm.engine.resilience import RetryConfig, TimeoutConfig
from polaris.kernelone.llm.runtime_config import get_role_binding_candidates
from polaris.kernelone.process.process_tree import ProcessTreeDrainError
from polaris.kernelone.storage import resolve_workspace_runtime_identity

_TERMINAL = frozenset({"completed", "failed", "cancelled", "interrupted"})

#: The budget the independent review needs.  The Director and the review
#: share one run deadline, so the Director must not spend the last of it:
#: a review without time to answer leaves the run without a verdict even
#: though the candidate was verified.

#: Only the Director may run with a degraded provider binding set.  Every
#: other role, and every single-binding role, stays fail-closed.
_DEGRADABLE_ROLES = frozenset({"director"})
logger = logging.getLogger(__name__)


class _NativeEngineProvider(AIExecutor):
    """Name the existing native executor for the resilient client's protocol."""

    name = "kernelone_native"


class _PinnedNativeProvider(_NativeEngineProvider):
    """One configured role binding as a client provider entry.

    The resilient client owns provider failover, and each entry has to
    address exactly one configured endpoint.  The binding's provider and
    model are therefore pinned onto the request instead of being resolved
    per turn, so the failover chain really walks the configured bindings.
    """

    def __init__(self, provider_id: str, model: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._provider_id = provider_id
        self._model = model
        self.name = f"kernelone_native:{provider_id}"

    async def invoke(
        self,
        request: AIRequest,
        *,
        physical_dispatch_port: Any = None,
    ) -> AIResponse:
        pinned = replace(request, provider_id=self._provider_id, model=self._model)
        return await super().invoke(pinned, physical_dispatch_port=physical_dispatch_port)


def _native_bindings(role: str) -> tuple[tuple[str, str], ...]:
    """The endpoints this role may use, in failover order.

    Only the Director may run with a degraded binding set: every other role
    and every single-binding role stays fail-closed.  The endpoints are the
    ones the host already configured for the role, so the chain never
    invents an endpoint and never widens the authorization.
    """
    # 所有角色都解析宿主配置绑定。旧版只允许 director 解析，其他角色返回空 →
    # _native_client 无绑定可用 → 回退全局默认，于是 roles.qa 的配置形同虚设
    # （实测：把 QA 配成 LongCat-2.5，实际 20 次请求全是 MiniMax）。
    try:
        provider_id, model = resolve_provider_model(
            provider_id=None,
            model=None,
            role=role,
            logger_prefix="[engineering]",
        )
    except (RuntimeError, ValueError, TypeError):
        return ()
    provider_id = str(provider_id or "").strip()
    model = str(model or "").strip()
    if not provider_id or not model:
        return ()
    if role != "director":
        return ((provider_id, model),)
    bindings: list[tuple[str, str]] = [(provider_id, model)]
    try:
        candidates = get_role_binding_candidates(role)
    except (RuntimeError, ValueError, TypeError):
        candidates = ()
    for slot in candidates:
        candidate = (str(slot.provider_id or "").strip(), str(slot.model or "").strip())
        if not candidate[0] or not candidate[1] or candidate in bindings:
            continue
        bindings.append(candidate)
    return tuple(bindings)


def _qa_circuit_breaker_config() -> Any:
    """QA 用更宽容的熔断：它是唯一的独立验收环节。

    实测 L3-26/L3-27：QA 请求 LongCat 后半段出现少量失败 → QA 自己的 breaker
    打开 → 第二次 QA 帧 4 秒即死（circuit_open:26s_remaining）→ 没有裁决。
    验收被实现阶段的偶发失败连坐，是本轮首要失败模式。
    """

    from polaris.kernelone.llm.engine.resilience import CircuitBreakerConfig

    return CircuitBreakerConfig(failure_threshold=25, recovery_timeout=15.0)


def _native_client(
    workspace: Path,
    limits: RunLimits,
    role: str = "director",
    native_request_observer: Callable[[AIRequest, Mapping[str, Any]], None] | None = None,
    context_reference_owner: Callable[[AIRequest, str], ContextSnapshotReferenceOwnerV1] | None = None,
    *,
    qualified_bindings: tuple[tuple[str, str], ...] | None = None,
) -> ResilientLLMClient:
    # K1 owns model selection and provider timeouts. This wrapper adds no
    # fallback of its own and cannot shorten a provider's configured
    # deadline. The engineering loop also watches the actual run deadline.
    remaining = max(0.001, limits.deadline - time.time()) if limits.deadline is not None else float("inf")
    entries: list[tuple[Any, ProviderConfig]] = []
    bindings = _native_bindings(role)
    if role in {"qa", "pm", "chief_engineer"} and not bindings:
        label = {"qa": "QA", "pm": "PM", "chief_engineer": "Chief Engineer"}[role]
        raise ValueError(f"no current {label} provider and model binding")
    if qualified_bindings is not None:
        if not qualified_bindings or any(binding not in bindings for binding in qualified_bindings):
            raise ValueError("Qualified binding is outside the current configured role bindings")
        bindings = qualified_bindings
    for provider_id, model in bindings:
        entries.append(
            (
                _PinnedNativeProvider(
                    provider_id,
                    model,
                    workspace=str(workspace),
                    native_request_observer=native_request_observer,
                    context_reference_owner=context_reference_owner,
                ),
                ProviderConfig(
                    # breaker 按 provider_name 复用：同名会让 QA 连坐 Director 的
                    # 熔断状态（实测 L3-26/27/28：QA 被 circuit_open 挡死，
                    # 且 recovery 仍是 Director 的 45-60s）。QA 用独立名字。
                    provider_name=(
                        f"kernelone_native:{provider_id}:qa" if role == "qa" else f"kernelone_native:{provider_id}"
                    ),
                    circuit_breaker_config=_qa_circuit_breaker_config() if role == "qa" else None,
                ),
            )
        )
    if not entries:
        entries.append(
            (
                _NativeEngineProvider(
                    workspace=str(workspace),
                    native_request_observer=native_request_observer,
                    context_reference_owner=context_reference_owner,
                ),
                ProviderConfig(provider_name="kernelone_native"),
            )
        )
    return ResilientLLMClient(
        entries,
        default_retry_config=RetryConfig(max_attempts=1),
        default_timeout_config=TimeoutConfig(request_timeout=remaining, total_timeout=remaining),
    )


def read_only_write_targets(checks: tuple[ToolObservation, ...]) -> list[str]:
    """Aggregate the write targets of failed checks via the shared extractor."""
    from polaris.cells.roles.runtime.internal.engineering_verification import (
        read_only_write_targets as targets_for_content,
    )

    targets: list[str] = []
    for check in checks:
        for path in targets_for_content(str(check.content or "")):
            if path not in targets:
                targets.append(path)
    return targets[:3]


def is_read_only_failure(checks: tuple[ToolObservation, ...]) -> bool:
    """True when any failed check could not write/create in the read-only scope."""
    from polaris.cells.roles.runtime.internal.engineering_verification import (
        is_read_only_failure as failure_for_content,
    )

    return any(failure_for_content(str(check.content or "")) for check in checks)


# 2000-01-01。僵尸 run 判定用的下界：真实 run 的 created_at 是当代 epoch，
# 而测试夹具常用 1/0。没有下界会把夹具当成"陈旧"清掉。
_PLAUSIBLE_EPOCH = 946_684_800.0


def link_role_cancellation(host: asyncio.Event) -> tuple[asyncio.Event, Callable[[], Awaitable[None]]]:
    """Return a distinct role event that follows host cancellation."""
    role = asyncio.Event()
    if host.is_set():
        role.set()

    async def wait_host() -> None:
        if role.is_set():
            return
        await host.wait()
        role.set()

    return role, wait_host


class EngineeringRunService:
    """Own live handles; persistent facts belong only to EngineeringSessionStore.

    ``permission_resolver`` is host policy, never model input. Resume requires
    it so a saved scope cannot silently outlive current platform permissions.
    """

    engine_version = "engineering_v2"

    def __init__(
        self,
        workspace: Path,
        *,
        client: ResilientLLMClient | None = None,
        permission_resolver: Callable[[dict[str, Any]], PermissionScope] | None = None,
        writable_output_roots: tuple[Path, ...] = (),
        require_qa: bool = False,
        routing_record_file: str | None = None,
        routing_record_sha256: str | None = None,
        counterexample_refs: tuple[dict[str, Any], ...] = (),
        retain_verified_candidate: bool = False,
        event_publisher: Callable[[dict[str, Any]], Awaitable[bool]] | None = None,
        capacity_admission: EngineeringCapacityAdmission | None = None,
        host_persistence_check: str | None = None,
    ) -> None:
        self.workspace = Path(workspace).resolve(strict=True)
        if not self.workspace.is_dir():
            raise ValueError("workspace must be a directory")
        # Reject incompatible namespace claims before the session store can
        # create a database or lock in this workspace.
        resolve_workspace_runtime_identity(str(self.workspace))
        self._event_publisher = event_publisher
        self._dispatch_ready_lock = asyncio.Lock()
        self._capacity_admission = capacity_admission
        self._host_persistence_check = host_persistence_check
        self._publication_loop: asyncio.AbstractEventLoop | None = None
        self.bind_publication_loop()
        self._publication_tail: asyncio.Task[None] | None = None
        self._publication_error: str | None = None
        self._native_observation_error: str | None = None
        self._progress_at: dict[str, float] = {}
        self._filesystem_capability: dict[str, dict[str, Any]] = {}
        self._run_roles: dict[str, str] = {}
        self.store = EngineeringSessionStore(self.workspace, on_committed_events=self._note_committed)
        self._retain_verified_candidate = retain_verified_candidate
        self._routing_record = load_routing_record(routing_record_file, routing_record_sha256)
        self._counterexample_refs = pinned_counterexamples(counterexample_refs)
        self._client = client
        self._permission_resolver = permission_resolver
        from polaris.cells.roles.runtime.internal.engineering_verification import EngineeringVerification

        self._writable_output_roots = EngineeringVerification.validate_declarations(
            self.workspace, writable_output_roots
        )
        self._require_qa = require_qa
        self._tasks: dict[str, asyncio.Task[RoleRunResult]] = {}
        self._watchdogs: dict[str, asyncio.Task[None]] = {}
        self._cancellations: dict[str, asyncio.Event] = {}
        self._retained_locks: dict[str, AbstractContextManager[None]] = {}
        self._shutdown_error: BaseException | None = None
        # Ephemeral execution handles only. The single store owns all role facts.
        self._owner: ContextVar[
            tuple[RoleRunCommand, PermissionScope, RunLimits, asyncio.Event, ResilientLLMClient] | None
        ] = ContextVar("engineering_owner", default=None)
        self._active_role: ContextVar[str | None] = ContextVar("engineering_active_role", default=None)
        self._pending_ancestors: ContextVar[frozenset[tuple[int, str]]] = ContextVar(
            "engineering_pending_ancestors", default=frozenset()
        )
        self.context_reference_recovery: dict[str, Any] = {"status": "pending"}
        try:
            with self.store.acquire_workspace(self.workspace):
                self._sweep_orphaned_runs()
                self._reconcile_context_references()
        except WorkspaceBusyError:
            # A read observer must not steal an active owner's lock. Its next
            # execution reconciles after acquiring the original workspace lock.
            self.context_reference_recovery = {"status": "deferred_active_owner"}

    def _sweep_orphaned_runs(self) -> None:
        """收敛上一次进程留下的 pending/running run。

        实测 95 个 SQLite 里 20 个僵尸 run（age 最长 3.8 天）。全仓没有任何启动
        巡检，只有优雅停机才收敛 —— SIGKILL/崩溃即残留。后果：stop 栅栏看到
        active_runs 非空就直接返回 UNKNOWN 且不执行 stop → resources_closed=False
        → 整批 bench 中断；find_current_session_id 也会把僵尸当成"当前 run"。

        只在取得 workspace lock 之后执行，不会误杀并发的真实 owner。
        """

        # 只收敛"陈旧"的 run：僵尸都是上一次进程留下的（实测 age 672–5540 分钟），
        # 而正常在途 run 的 created_at 就在几秒内。没有这个阈值会误杀刚启动的 run
        # （既有的 loop 测试就会因此失败），也会给"workspace lock 按操作获取、
        # 并不覆盖 run 全生命周期"的并发 owner 带来风险。
        cutoff = time.time() - max(0.0, float(os.environ.get("KERNELONE_ORPHAN_RUN_SWEEP_AGE_SECONDS", "1800")))
        orphaned = [
            row
            for row in self.store.list_runs(workspace=self.workspace, limit=20)
            if str(row.get("status")) in {"pending", "running"}
            and isinstance(row.get("created_at"), (int, float))
            # 下界排除测试夹具的 created_at=1/0（epoch 1 并不是"陈旧"，是虚构）。
            and _PLAUSIBLE_EPOCH < float(row["created_at"]) < cutoff
        ]
        for row in orphaned:
            session_id = str(row["session_id"])
            self.store.update_run(
                session_id,
                status="interrupted",
                verification="unknown",
                checks=(),
            )
            self.store.append_event(
                session_id,
                kind="run_ended",
                role="host",
                payload={
                    "status": "interrupted",
                    "verification": "unknown",
                    "reason": "orphaned_run_swept_at_startup",
                },
            )

    def _reference_owner(
        self, session_id: str, role: str, turn_seq: int, provider_request_id: str, host_call_id: str
    ) -> ContextSnapshotReferenceOwnerV1:
        if role not in {"pm", "chief_engineer", "director", "qa"} or type(turn_seq) is not int or turn_seq < 1:
            raise ValueError("invalid host context reference role/turn")
        if (
            not isinstance(provider_request_id, str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", provider_request_id) is None
        ):
            raise ValueError("invalid host provider request identity")
        return ContextSnapshotReferenceOwnerV1(
            "engineering",
            session_id,
            json.dumps([role, turn_seq, provider_request_id, host_call_id], separators=(",", ":")),
            str(self.workspace),
        )

    def context_reference_owner_resolver(
        self, session_id: str
    ) -> Callable[[AIRequest, str], ContextSnapshotReferenceOwnerV1]:
        """Bind original host run; request fields can only narrow/deny authority."""
        saved = self.store.load_run(session_id, workspace=self.workspace)
        if saved["engine_version"] != self.engine_version:
            raise ValueError("context reference owner engine mismatch")

        def resolve(request: AIRequest, provider_request_id: str) -> ContextSnapshotReferenceOwnerV1:
            if self.context_reference_recovery.get("status") != "reconciled":
                raise RuntimeError("context reference cold reconciliation incomplete")
            # Derive role/turn from current host SQLite, never from AIRequest.context.
            turns = self.store.load_events(session_id, kinds=("turn_started",))
            if not turns:
                raise ValueError("context reference has no host turn")
            host = turns[-1]
            host_call_id = self.store.context_request_call_id(session_id, role=host["role"], turn_seq=host["seq"])
            context = request.context
            if (
                context.get("session_id") != session_id
                or context.get("workspace") != str(self.workspace)
                or context.get("engine_version") != self.engine_version
                or context.get("turn_seq") != host["seq"]
                or request.role != host["role"]
            ):
                raise PermissionError("context reference request differs from current host identity")
            if context.get("call_id") != host_call_id:
                raise PermissionError("context reference call identity mismatch")
            return self._reference_owner(session_id, host["role"], host["seq"], provider_request_id, host_call_id)

        return resolve

    def _reconcile_context_references(self) -> None:
        self.context_reference_recovery = {"status": "reconciling"}
        events = self.store.context_reference_events(engine_version=self.engine_version)
        references = []
        for event in events:
            if event["engine_version"] != self.engine_version:
                continue
            payload = event["payload"]
            references.append(
                (
                    payload["context_snapshot_ref"],
                    self._reference_owner(
                        event["session_id"],
                        event["role"],
                        payload["turn_seq"],
                        payload["provider_request_id"],
                        event["host_call_id"],
                    ),
                )
            )

        def validate(content: bytes, owner: ContextSnapshotReferenceOwnerV1) -> None:
            snapshot = json.loads(content.decode("utf-8"))
            provider = snapshot.get("provider_request", {})
            identity = provider.get("request_identity", {})
            role, turn, provider_id, host_call_id = json.loads(owner.reference_id)
            if snapshot.get("call_id") != host_call_id or identity.get("call_id") != host_call_id:
                raise PermissionError("cold context snapshot call identity mismatch; unresolved")
            if (
                identity.get("workspace") != str(self.workspace)
                or identity.get("session_id") != owner.owner_id
                or identity.get("engine_version") != self.engine_version
                or identity.get("turn_seq") != turn
                or provider.get("role") != role
                or provider.get("physical_attempt", {}).get("provider_request_id") != provider_id
            ):
                raise PermissionError("cold context snapshot host identity mismatch")

        self.context_reference_recovery = ContextSnapshotAuditPinRepository(
            workspace=str(self.workspace)
        ).reconcile_references(references, validate_snapshot=validate)

    def _assert_workspace(self, workspace: Path) -> None:
        if Path(workspace).resolve() != self.workspace:
            raise PermissionError("engineering service workspace mismatch")

    @property
    def event_delivery_error(self) -> str | None:
        """Report an observed transport gap, without changing execution facts."""
        return self._publication_error or self.store.event_delivery_error

    async def start_capacity_realtime(self) -> None:
        """Start this workspace's aggregate relay after the managed JetStream is ready."""
        self.bind_publication_loop()
        if self._capacity_admission is None:
            return
        try:
            self.reconcile_crashed_reservations(workspace=self.workspace)
        except (OSError, RuntimeError, ValueError) as exc:
            logger.error("host capacity crash reconciliation did not finish: %s", exc)
        if self._event_publisher is not None:
            await self._capacity_admission.start_realtime(workspace=self.workspace, publisher=self._event_publisher)

    def bind_publication_loop(self) -> None:
        """Bind a managed publisher to its host before synchronous commands enter the IO pool."""
        if self._event_publisher is not None and (self._publication_loop is None or self._publication_loop.is_closed()):
            with contextlib.suppress(RuntimeError):
                self._publication_loop = asyncio.get_running_loop()

    def _note_committed(self, events: tuple[dict[str, Any], ...]) -> None:
        now = time.time()
        for event in events:
            session_id = event.get("session_id")
            if not isinstance(session_id, str) or not session_id:
                continue
            self._progress_at[session_id] = now
            if event.get("kind") == "filesystem_capability_asserted" and isinstance(event.get("payload"), dict):
                self._filesystem_capability[session_id] = event["payload"]
        self._committed_events(events)

    def _committed_events(self, events: tuple[dict[str, Any], ...]) -> None:
        if self._event_publisher is None:
            return
        if self._capacity_admission is not None and self._capacity_admission.defer(
            lambda: self._committed_events(events)
        ):
            return
        self.bind_publication_loop()
        loop = self._publication_loop
        if loop is None or loop.is_closed():
            self._publication_error = "Engineering event publication unavailable: no active host event loop"
            logger.error(self._publication_error)
            return
        for event in events:
            if event["kind"] == "work_plan.changed" and "view" in event["payload"]:
                from polaris.cells.roles.runtime.internal.engineering_work_plan import work_plan_event_payload

                view = self._project_work_result(event["payload"]["view"])
                event["payload"] = work_plan_event_payload(view)
        loop.call_soon_threadsafe(self._queue_committed_events, events)

    def _queue_committed_events(self, events: tuple[dict[str, Any], ...]) -> None:
        previous = self._publication_tail

        async def publish() -> None:
            if previous is not None:
                await previous
            for event in events:
                try:
                    assert self._event_publisher is not None
                    if not await self._event_publisher(event):
                        raise RuntimeError("publisher did not acknowledge the committed event")
                except Exception as error:  # noqa: BLE001 - publication cannot replay a committed execution effect.
                    if event["kind"] == "work_plan.changed":
                        identity = f"{event['payload']['plan_sha256']}:{event['payload']['revision']}"
                    else:
                        identity = f"{event['session_id']}:{event['seq']}"
                    self._publication_error = f"Engineering event publication failed at {identity}: {error}"
                    logger.error(self._publication_error)

        self._publication_tail = asyncio.create_task(publish(), name="engineering-event-publication")

    async def flush_events(self) -> None:
        """Join ephemeral publication handles; never recreate or replay effects."""
        await asyncio.sleep(0)
        while self._publication_tail is not None:
            current = self._publication_tail
            await asyncio.shield(current)
            if current is self._publication_tail:
                break

    def record_native_request_observation(self, request: AIRequest, observation: Mapping[str, Any]) -> None:
        """Bind a host physical-capture observation to the same durable role turn."""
        context = request.context
        workspace = Path(str(context.get("workspace", "")))
        self._assert_workspace(workspace)
        session_id = str(context.get("session_id", ""))
        row = self.store.load_run(session_id, workspace=self.workspace)
        if context.get("engine_version") != self.engine_version or row["engine_version"] != self.engine_version:
            raise ValueError("native request observation engine mismatch")
        turn_seq = context.get("turn_seq")
        if type(turn_seq) is not int or not any(
            event["seq"] == turn_seq and event["kind"] == "turn_started" and event["role"] == request.role
            for event in self.store.load_events(session_id, kinds=("turn_started",), role=request.role)
        ):
            raise ValueError("native request observation has no matching host role turn")
        host_call_id = self.store.context_request_call_id(session_id, role=str(request.role), turn_seq=turn_seq)
        if context.get("call_id") != host_call_id:
            raise PermissionError("native request observation call identity mismatch")
        payload = dict(observation)
        reference = payload.get("context_snapshot_ref")
        if reference is not None and (
            not isinstance(reference, str) or re.fullmatch(r"[0-9a-f]{24}", reference) is None
        ):
            payload.pop("context_snapshot_ref", None)
            payload["snapshot_status"] = "invalid_reference"
        elif payload.get("snapshot_status") == "available":
            try:
                if not isinstance(reference, str):
                    raise ValueError("available native context has no snapshot reference")
                expected = self._reference_owner(
                    session_id, str(request.role), turn_seq, str(payload.get("provider_request_id") or ""), host_call_id
                )
                pins = ContextSnapshotAuditPinRepository(
                    workspace=str(self.workspace), read_only=True
                ).query_reference_pins(reference)
                if not any(pin.owner == expected for pin in pins):
                    raise ValueError("available native context has no matching durable host pin")
            except (OSError, RuntimeError, TypeError, ValueError) as error:
                payload["context_snapshot_ref"] = None
                payload["snapshot_status"] = "unavailable"
                payload["snapshot_error"] = {
                    "code": "context_reference_pin_unavailable",
                    "error_type": type(error).__name__,
                }
        payload.update({"turn_seq": turn_seq, "call_id": host_call_id, "role": request.role})
        self.store.append_event(session_id, kind="llm_request_observed", role=str(request.role), payload=payload)

    def _observe_native_request(self, request: AIRequest, observation: Mapping[str, Any]) -> None:
        try:
            self.record_native_request_observation(request, observation)
        except Exception as error:  # noqa: BLE001 - an observation error must not cause a second provider send.
            self._native_observation_error = f"Native request observation unavailable: {type(error).__name__}: {error}"
            logger.error(self._native_observation_error)

    def snapshot(self, session_id: str, *, workspace: Path) -> dict[str, Any]:
        """Expose one committed snapshot for initial and reconnect hydration."""
        self._assert_workspace(workspace)
        snapshot = self.store.load_snapshot(session_id, workspace=workspace)
        row = self._fresh_verification(snapshot["run"])
        return {
            **row,
            "events": snapshot["events"],
            "role_events": snapshot["role_events"],
            "last_seq": snapshot["last_seq"],
            "event_delivery_error": self.event_delivery_error,
            "native_observation_error": self._native_observation_error,
            "context_reference_recovery": self.context_reference_recovery,
        }

    def export_verified_candidate(
        self, session_id: str, *, destination: Path, verification_seq: int | None = None
    ) -> Path:
        """Host-only export of the most recent retained verified bytes under current grants."""
        from polaris.cells.roles.runtime.internal.engineering_checkpoint import export_checkpoint

        if not self._retain_verified_candidate:
            raise PermissionError("current host policy must enable verified candidate retention for export")
        if verification_seq is not None and (type(verification_seq) is not int or verification_seq < 1):
            raise ValueError("verification event sequence must be a positive integer")
        run = self.store.load_run(session_id, workspace=self.workspace)
        scope = self._revalidated_scope(run)
        if run["scope"].get("retain_verified_candidate") is not True:
            raise ValueError("this run did not opt into verified candidate retention")
        outputs = self._saved_outputs(run)
        roots = (*scope.read_roots, *outputs)
        verifier = self._verification(scope, self._limits(run), asyncio.Event(), output_roots=outputs)
        for event in reversed(self.store.load_events(session_id, kinds=("verification_completed",))):
            if verification_seq is not None and verification_seq != event["seq"]:
                continue
            payload = event["payload"]
            binding = payload.get("input_binding", {})
            ref = binding.get("verified_checkpoint")
            if (
                payload.get("verification") == "passed"
                and isinstance(ref, dict)
                and ref.get("status") == "available"
                and binding.get("workspace_revision") == payload.get("workspace_revision")
                and self.store.verification_completion_is_observed(session_id, payload)
            ):
                return export_checkpoint(
                    self.workspace,
                    self.store.control_root,
                    ref,
                    destination,
                    binding["result_manifest"],
                    roots,
                    verifier._host_runtime_roots(),
                )
        raise ValueError("no retained verified candidate for this engineering run")

    def current_snapshot(self, *, workspace: Path) -> dict[str, Any] | None:
        """Discover current identity, then apply the same read-only freshness checks."""
        self._assert_workspace(workspace)
        session_id = self.current_session_id(workspace=workspace)
        return self.snapshot(session_id, workspace=workspace) if session_id is not None else None

    def current_session_id(self, *, workspace: Path) -> str | None:
        """Resolve committed current identity without claiming fresh acceptance."""
        self._assert_workspace(workspace)
        return self.store.find_current_session_id(workspace=workspace, engine_version=self.engine_version)

    def publish_research(
        self,
        session_id: str,
        *,
        workspace: Path,
        experiment: str,
        files: list[str],
        verification_seq: int | None = None,
    ) -> dict[str, Any]:
        """Issue a portable version of selected files from this owner's actual verified candidate."""
        from polaris.cells.roles.runtime.internal.engineering_research_exchange import (
            eligible_path,
            publication_hash,
            seal_verified_files,
            source_paths,
            validate_descriptor,
        )

        self._assert_workspace(workspace)
        selected = source_paths(files)
        if verification_seq is not None and (type(verification_seq) is not int or verification_seq < 1):
            raise ValueError("invalid publication verification sequence")
        if verification_seq is not None:
            key = publication_hash({"experiment": experiment, "verification_seq": verification_seq, "files": selected})
            issued_before = self.store.publication_for_selection(session_id, key)
            if issued_before is not None:
                seq, digest = issued_before
                saved = self.research_publication(session_id, digest, workspace=workspace)
                return {"publication_sha256": digest, "issued_seq": seq, "descriptor": saved}
        with self.store.acquire_workspace(self.workspace):
            run = self.observe(session_id, workspace=workspace)
            research = run.get("research")
            if (
                not research
                or run["status"] != "completed"
                or run["verification"] != "passed"
                or run["project_outcome"] != "accepted"
            ):
                raise ValueError("publication needs an accepted, currently verified research run")
            scope = self._revalidated_scope(run)
            experiment_node = next(
                (n for n in research["plan"]["experiments"] if n["id"] == experiment and n["lab"] == research["lab"]),
                None,
            )
            if experiment_node is None:
                raise ValueError("experiment is outside the producing laboratory")
            events = self.store.load_events(session_id, kinds=("verification_completed",))
            event = next(
                (
                    e
                    for e in reversed(events)
                    if e["payload"].get("workspace_revision") == run["workspace_revision"]
                    and (verification_seq is None or e["seq"] == verification_seq)
                ),
                None,
            )
            if (
                event is None
                or event["payload"].get("verification") != "passed"
                or not self.store.verification_completion_is_observed(session_id, event["payload"])
            ):
                raise ValueError("no observed passed verification for this candidate")
            binding = event["payload"].get("input_binding") or {}
            manifest = binding.get("result_manifest")
            if not isinstance(manifest, dict) or binding.get("workspace_revision") != run["workspace_revision"]:
                raise ValueError("no verified file manifest for the selected revision")
            items = seal_verified_files(
                self.workspace,
                self.store.control_root,
                selected,
                manifest,
                lambda name: eligible_path(self.workspace, name, scope, write=False),
            )
            descriptor = {
                "schema": "engineering.research-publication.v1",
                "producer_workspace": str(self.workspace),
                "run_id": session_id,
                "project": research["plan"]["project"],
                "lab": research["lab"],
                "experiment": experiment,
                "scope": experiment_node["scope"],
                "plan_sha256": research["plan_sha256"],
                "verification_seq": event["seq"],
                "workspace_revision": run["workspace_revision"],
                "producer_acceptance_basis": run.get("acceptance_basis"),
                "depends_on": experiment_node.get("depends_on", []),
                "files": items,
            }
            digest = publication_hash(descriptor)
            validate_descriptor(descriptor, digest)
            self._revalidated_scope(run)
            key = publication_hash({"experiment": experiment, "verification_seq": event["seq"], "files": selected})
            issued = self.store.record_research_publication(session_id, key, digest, descriptor)
        return {"publication_sha256": digest, "issued_seq": issued, "descriptor": descriptor}

    def research_publication(self, session_id: str, digest: str, *, workspace: Path) -> dict[str, Any]:
        from polaris.cells.roles.runtime.internal.engineering_research_exchange import (
            eligible_path,
            valid_digest,
            validate_descriptor,
        )

        self._assert_workspace(workspace)
        if not valid_digest(digest):
            raise ValueError("invalid publication SHA-256")
        run = self.store.load_run(session_id, workspace=workspace)
        scope = self._revalidated_scope(run)
        descriptor = self.store.research_publication(session_id, digest)
        validate_descriptor(descriptor, digest)
        if descriptor["producer_workspace"] != str(self.workspace) or descriptor["run_id"] != session_id:
            raise PermissionError("publication origin mismatch")
        if not all(eligible_path(self.workspace, f["path"], scope, write=False) for f in descriptor["files"]):
            raise PermissionError("published files exceed the current host read grants")
        return descriptor

    def research_publication_file(self, session_id: str, digest: str, index: int, *, workspace: Path) -> bytes:
        from polaris.cells.roles.runtime.internal.engineering_research_exchange import read_publication_blob

        descriptor = self.research_publication(session_id, digest, workspace=workspace)
        if type(index) is not int or not 0 <= index < len(descriptor["files"]):
            raise KeyError("no such publication file")
        return read_publication_blob(self.store.control_root, descriptor["files"][index])

    def import_research_publication(
        self,
        *,
        workspace: Path,
        digest: str,
        descriptor: dict[str, Any],
        fetch: Callable[[int], bytes],
        scope: PermissionScope,
    ) -> dict[str, Any]:
        from polaris.cells.roles.runtime.internal.engineering_research_exchange import (
            eligible_path,
            install_publication,
        )

        self._assert_workspace(workspace)
        if descriptor.get("producer_workspace") == str(self.workspace):
            raise ValueError("research transfer requires two independent workspaces")
        with self.store.acquire_workspace(self.workspace):
            return install_publication(
                self.workspace,
                digest,
                descriptor,
                fetch,
                lambda name: eligible_path(self.workspace, name, scope, write=True),
            )

    def research_laboratories(
        self, project: str, *, workspace: Path, lab: str | None = None, offset: int = 0, limit: int = 50
    ) -> dict[str, Any]:
        self._assert_workspace(workspace)
        from polaris.cells.roles.runtime.internal.engineering_session import query_research_laboratories

        return query_research_laboratories(workspace, project, lab=lab, offset=offset, limit=limit)

    def research_plan(self, session_id: str, *, workspace: Path) -> dict[str, Any]:
        """Read the immutable plan for the exact run when explicitly requested."""
        self._assert_workspace(workspace)
        bound = self.store.load_run(session_id, workspace=workspace).get("research")
        if bound is None:
            raise KeyError("run has no research plan")
        from polaris.cells.roles.runtime.internal.engineering_research_labs import bind_research

        return {"session_id": session_id, "workspace": str(self.workspace), "research": bind_research(bound)}

    async def author_work_plan(
        self, *, workspace: Path, request_key: str, project: str, goal: str, materials: Sequence[str], limits: RunLimits
    ) -> dict[str, Any]:
        """Request bounded PM and Chief Engineer authoring with this workspace's host policy."""
        from polaris.cells.roles.runtime.internal.engineering_work_planning import author_work_plan

        self._assert_workspace(workspace)
        self.bind_publication_loop()
        return await author_work_plan(
            self,
            workspace=workspace,
            request_key=request_key,
            project=project,
            goal=goal,
            materials=materials,
            limits=limits,
        )

    def publish_work_plan(self, *, workspace: Path, request_key: str, plan: dict[str, Any]) -> dict[str, Any]:
        """Publish one CE plan into this workspace. Direct runs do not call this."""
        self._assert_workspace(workspace)
        from polaris.cells.roles.runtime.internal.engineering_work_plan import publish_work_plan

        with self.store.acquire_workspace(self.workspace):
            return self._project_work_result(publish_work_plan(self.store, request_key, plan))

    def publish_goal(
        self,
        *,
        workspace: Path,
        request_key: str,
        project: str,
        goal: str,
        materials: list[str],
        completion_criteria: list[dict[str, str]],
        unknowns: list[dict[str, Any]] | None = None,
        reverse: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Compile one natural-language goal into a version and publish that version."""
        self._assert_workspace(workspace)
        from polaris.cells.roles.runtime.internal.engineering_work_plan import (
            compile_customer_goal,
            publish_work_plan,
            reverse_project_declared,
        )

        if reverse_project_declared(goal, materials) and reverse is None:
            raise ValueError(
                "reverse project must fix reference, input domain, comparison, tolerance and counterexamples"
            )
        plan = compile_customer_goal(
            project=project,
            goal=goal,
            materials=materials,
            completion_criteria=completion_criteria,
            unknowns=tuple(unknowns or ()),
            reverse=reverse,
        )
        with self.store.acquire_workspace(self.workspace):
            return self._project_work_result(publish_work_plan(self.store, request_key, plan))

    def revise_work_plan(
        self,
        *,
        workspace: Path,
        base_plan_sha256: str,
        request_key: str,
        replacements: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Publish a new version that replaces only the named tasks."""
        self._assert_workspace(workspace)
        from polaris.cells.roles.runtime.internal.engineering_work_plan import (
            load_work_document,
            publish_work_plan,
            revise_affected_plan,
        )

        with self.store.acquire_workspace(self.workspace):
            document = load_work_document(self.store, base_plan_sha256)
            revised = revise_affected_plan(document, replacements)
            return self._project_work_result(publish_work_plan(self.store, request_key, revised))

    def work_plan_view(
        self, *, workspace: Path, plan_sha256: str | None = None, request_key: str | None = None
    ) -> dict[str, Any]:
        """Read which work is ready, which work waits, and which plan version says so.

        A direct run holds the writer flock until it ends. This snapshot must stay
        readable for the project console, the same way ``observe`` reads a run.
        """
        self._assert_workspace(workspace)
        from polaris.cells.roles.runtime.internal.engineering_work_plan import load_work_view

        return self._project_work_result(load_work_view(self.store, plan_sha256=plan_sha256, request_key=request_key))

    def claim_work(
        self,
        *,
        workspace: Path,
        plan_sha256: str,
        task_id: str,
        agent_id: str,
        pool_id: str,
        slots: int | None = None,
        attempt_id: str,
        capability: str | None = None,
        permission: str | None = None,
        device: str | None = None,
        subscription_remainder: int | None = None,
        subscription_observed: bool = False,
    ) -> dict[str, Any]:
        self._assert_workspace(workspace)
        from polaris.cells.roles.runtime.internal.engineering_ready_dispatch import current_delegated_claim
        from polaris.cells.roles.runtime.internal.engineering_work_plan import claim_work, work_attempt_status

        delegated = current_delegated_claim()
        auto = None
        if delegated is not None:
            if not delegated.auto_claim or delegated.parent_workspace != str(self.workspace) or delegated.agent_id != agent_id or delegated.pool_id != pool_id or self._capacity_admission is None:
                raise PermissionError("claim requires its original managed worker delegation")
            auto = {"parent_instance": delegated.parent_instance, "worker_instance": delegated.worker_instance}

        def apply(canonical_pool: str, host_limit: int | None) -> dict[str, Any]:
            return claim_work(
                self.store,
                plan_sha256=plan_sha256,
                task_id=task_id,
                agent_id=agent_id,
                pool_id=canonical_pool,
                slots=slots,
                attempt_id=attempt_id,
                workspace=str(self.workspace),
                capability=capability,
                permission=permission,
                device=device,
                subscription_remainder=subscription_remainder,
                subscription_observed=subscription_observed,
                host_limit=host_limit, auto_dispatch=auto,
            )

        with self.store.acquire_workspace(self.workspace):
            admission = self._capacity_admission
            shared_root = os.environ.get("KERNELONE_ENGINEERING_SHARED_CAPACITY_ROOT")
            if admission is None and shared_root:
                raise PermissionError(
                    "host shared capacity is configured; caller slots are not authority"
                )
            if admission is None:
                result = apply(pool_id, None)
            else:
                snapshot = admission._resources().snapshot(pool_id)
                if snapshot.disabled:
                    from polaris.kernelone.resource.shared_capacity import CapacityDisabledError

                    raise CapacityDisabledError(f"shared capacity disabled: {snapshot.pool_id}")
                if snapshot.rate_limited:
                    from polaris.kernelone.resource.shared_capacity import CapacityRateLimitedError

                    raise CapacityRateLimitedError(f"shared capacity rate limited: {snapshot.pool_id}")
                if delegated is not None:
                    admission.refuse_subject(workspace=self.workspace, grant=delegated)
                if admission.confirmed_dispatchable(workspace=self.workspace) == 0:
                    raise ValueError("capacity exhausted")
                if admission.confirmed_pool_dispatchable(workspace=self.workspace, pool_id=pool_id) == 0:
                    raise ValueError("capacity exhausted")
                observe = partial(work_attempt_status, self.store, plan_sha256=plan_sha256, attempt_id=attempt_id)
                result = admission.claim(
                    apply,
                    observe,
                    workspace=self.workspace,
                    plan_sha256=plan_sha256,
                    task_id=task_id,
                    agent_id=agent_id,
                    pool_id=pool_id,
                    attempt_id=attempt_id,
                    exclusive_worker=delegated.worker_workspace if delegated is not None else None,
                )
            return self._project_work_result(result)

    def submit_work(
        self, *, workspace: Path, plan_sha256: str, attempt_id: str, candidate_sha256: str, evidence: list[dict[str, str]]
    ) -> dict[str, Any]:
        self._assert_workspace(workspace)
        with self.store.acquire_workspace(self.workspace):
            return self._submit_work_locked(plan_sha256=plan_sha256, attempt_id=attempt_id,
                                            candidate_sha256=candidate_sha256, evidence=evidence)

    def _submit_work_locked(
        self, *, plan_sha256: str, attempt_id: str, candidate_sha256: str, evidence: list[dict[str, str]]
    ) -> dict[str, Any]:
        """Settle an exact submission while its caller owns the workspace writer."""
        from polaris.cells.roles.runtime.internal.engineering_work_plan import submit_work, work_attempt_status
        from polaris.cells.roles.runtime.internal.engineering_work_worker import require_worker_settled

        require_worker_settled(self.store, plan_sha256, attempt_id)
        apply = partial(submit_work, self.store, plan_sha256=plan_sha256, attempt_id=attempt_id,
                        candidate_sha256=candidate_sha256, evidence=evidence)
        admission = self._capacity_admission
        if admission is None:
            result = apply()
        else:
            observe = partial(work_attempt_status, self.store, plan_sha256=plan_sha256, attempt_id=attempt_id)
            result = admission.submit(apply, observe, workspace=self.workspace, plan_sha256=plan_sha256, attempt_id=attempt_id)
        return self._project_work_result(result)

    def judge_work(
        self,
        *,
        workspace: Path,
        plan_sha256: str,
        attempt_id: str,
        approved: bool,
        findings: list[dict[str, str]] | None = None,
        located_task_ids: list[str] | None = None,
        reviewed_candidate_sha256: str | None = None,
        research_outcome: str | None = None,
    ) -> dict[str, Any]:
        self._assert_workspace(workspace)
        from polaris.cells.roles.runtime.internal.engineering_work_plan import judge_work
        from polaris.cells.roles.runtime.internal.engineering_work_worker import require_worker_settled

        with self.store.acquire_workspace(self.workspace):
            require_worker_settled(self.store, plan_sha256, attempt_id)
            return self._project_work_result(
                judge_work(
                    self.store,
                    plan_sha256=plan_sha256,
                    attempt_id=attempt_id,
                    actor="operator",
                    approved=approved,
                    findings=tuple(findings or ()),
                    located_task_ids=tuple(located_task_ids or ()),
                    reviewed_candidate_sha256=reviewed_candidate_sha256,
                    research_outcome=research_outcome,
                )
            )

    def reconcile_work_attempt(
        self, *, workspace: Path, plan_sha256: str, attempt_id: str, observation: str
    ) -> dict[str, Any]:
        self._assert_workspace(workspace)
        from polaris.cells.roles.runtime.internal.engineering_work_plan import (
            Observation,
            reconcile_work_attempt,
            work_attempt_status,
        )

        if observation not in {"no_effect", "unknown", "release_unknown"}:
            raise ValueError("unsupported reconcile observation")
        observed = cast(Observation, observation)
        apply = partial(
            reconcile_work_attempt, self.store, plan_sha256=plan_sha256, attempt_id=attempt_id, observation=observed
        )
        from polaris.cells.roles.runtime.internal.engineering_work_worker import require_worker_settled

        with self.store.acquire_workspace(self.workspace):
            require_worker_settled(self.store, plan_sha256, attempt_id)
            admission = self._capacity_admission
            if admission is None:
                result = apply()
            else:
                observe = partial(work_attempt_status, self.store, plan_sha256=plan_sha256, attempt_id=attempt_id)
                result = admission.reconcile(
                    apply,
                    observe,
                    workspace=self.workspace,
                    plan_sha256=plan_sha256,
                    attempt_id=attempt_id,
                    observation=observed,
                )
            return self._project_work_result(result)


    def reconcile_crashed_reservations(self, *, workspace: Path) -> dict[str, Any]:
        """Account for reservations whose claimer process is gone. Does not start a process."""
        self._assert_workspace(workspace)
        from polaris.cells.roles.runtime.internal.engineering_work_plan import (
            claimer_process_alive,
            recorded_attempt_ids,
            reserved_work_attempts,
        )

        report: dict[str, Any] = {
            "released": [],
            "unknown": [],
            "held": [],
            "unreconciled": [],
            "orphan_released": [],
            "started_processes": 0,
        }
        for item in reserved_work_attempts(self.store):
            attempt_id = str(item["attempt_id"])
            alive = claimer_process_alive(item["detail"].get("claimer_pid"))
            if alive is None:
                report["unreconciled"].append(attempt_id)
                continue
            if alive:
                report["held"].append(attempt_id)
                continue
            if isinstance(item["detail"].get("worker"), dict):
                report["unknown"].append(attempt_id)
                continue
            try:
                self.reconcile_work_attempt(
                    workspace=workspace,
                    plan_sha256=str(item["plan_sha256"]),
                    attempt_id=attempt_id,
                    observation="no_effect",
                )
            except (OSError, RuntimeError, ValueError, PermissionError) as exc:
                report["unreconciled"].append({"attempt_id": attempt_id, "error": type(exc).__name__})
                logger.error("reserved attempt %s was not released after crash: %s", attempt_id, exc)
                continue
            report["released"].append(attempt_id)
        admission = self._capacity_admission
        if admission is not None:
            try:
                report["orphan_released"] = admission.release_unrecorded_reservations(
                    workspace=self.workspace, recorded_attempt_ids=recorded_attempt_ids(self.store)
                )
            except (OSError, RuntimeError, ValueError) as exc:
                report["unreconciled"].append({"orphan": type(exc).__name__})
                logger.error("unrecorded capacity reservation was not released: %s", exc)
        return report

    def revise_accepted_task(self, *, workspace: Path, plan_sha256: str, task_id: str) -> dict[str, Any]:
        """Start a new version of an accepted deliverable without erasing the old verdict."""
        self._assert_workspace(workspace)
        from polaris.cells.roles.runtime.internal.engineering_work_plan import revise_accepted_task

        with self.store.acquire_workspace(self.workspace):
            return self._project_work_result(
                revise_accepted_task(self.store, plan_sha256=plan_sha256, task_id=task_id)
            )

    def reopen_work_task(self, *, workspace: Path, plan_sha256: str, task_id: str) -> dict[str, Any]:
        self._assert_workspace(workspace)
        from polaris.cells.roles.runtime.internal.engineering_work_plan import current_work_attempt, reopen_work_task
        from polaris.cells.roles.runtime.internal.engineering_work_worker import require_worker_settled

        with self.store.acquire_workspace(self.workspace):
            current = current_work_attempt(self.store, plan_sha256, task_id)
            if current is not None:
                require_worker_settled(self.store, plan_sha256, current)
            return self._project_work_result(reopen_work_task(self.store, plan_sha256=plan_sha256, task_id=task_id))

    async def dispatch_ready_work(
        self, *, workspace: Path, plan_sha256: str, local_instance: Callable[[Path], str],
        resolve_profile: Callable[[str], PermissionScope], limits: RunLimits,
        resolve_peer: Callable[[str], dict[str, Any]], send_to_worker: Callable[[dict[str, Any], str, str, str], Awaitable[None]],
    ) -> dict[str, Any]:
        from polaris.cells.roles.runtime.internal.engineering_ready_dispatch import dispatch_ready

        async with self._dispatch_ready_lock:
            return await dispatch_ready(self, workspace=workspace, plan_sha256=plan_sha256, local_instance=local_instance,
                resolve_profile=resolve_profile, limits=limits, resolve_peer=resolve_peer, send_to_worker=send_to_worker)

    def work_worker_profile(self, parent_instance: str, worker_instance: str) -> str:
        from polaris.cells.roles.runtime.internal.engineering_work_worker import worker_grant

        return worker_grant(parent_instance, worker_instance).profile_id

    @staticmethod
    def work_worker_credential_env(parent_instance: str, worker_instance: str) -> str | None:
        from polaris.cells.roles.runtime.internal.engineering_work_worker import worker_grant

        return worker_grant(parent_instance, worker_instance).credential_env

    def _work_worker_bindings(self, session_id: str, role: str) -> tuple[tuple[str, str], ...] | None:
        from polaris.cells.roles.runtime.internal.engineering_work_worker import worker_model_bindings

        return worker_model_bindings(self, session_id, role)

    def _role_native_client(
        self, command: RoleRunCommand, limits: RunLimits, bindings: tuple[tuple[str, str], ...] | None
    ) -> ResilientLLMClient:
        options = {"qualified_bindings": bindings} if bindings is not None else {}
        return _native_client(
            self.workspace, limits, command.role, self._observe_native_request,
            self.context_reference_owner_resolver(command.session_id), **options,
        )

    async def dispatch_work_worker(
        self, *, workspace: Path, plan_sha256: str, attempt_id: str, parent_instance: str, worker_instance: str,
        scope: PermissionScope, limits: RunLimits, resolve_peer: Callable[[str], dict[str, Any]],
        send_to_worker: Callable[[dict[str, Any], str, str, str], Awaitable[None]],
    ) -> dict[str, Any]:
        from polaris.cells.roles.runtime.internal.engineering_work_worker import dispatch_worker

        self._assert_workspace(workspace)
        return await dispatch_worker(
            self, workspace=workspace, plan_sha256=plan_sha256, attempt_id=attempt_id, parent_instance=parent_instance,
            worker_instance=worker_instance, scope=scope, limits=limits, resolve_peer=resolve_peer, send_to_worker=send_to_worker,
        )

    async def accept_work_worker(
        self, *, workspace: Path, plan_sha256: str, attempt_id: str, parent_instance: str, worker_instance: str,
        scope: PermissionScope, limits: RunLimits, resolve_peer: Callable[[str], dict[str, Any]],
    ) -> dict[str, Any]:
        from polaris.cells.roles.runtime.internal.engineering_work_worker import accept_worker

        self._assert_workspace(workspace)
        return await accept_worker(
            self, workspace=workspace, plan_sha256=plan_sha256, attempt_id=attempt_id, parent_instance=parent_instance,
            worker_instance=worker_instance, scope=scope, limits=limits, resolve_peer=resolve_peer,
        )

    async def observe_work_worker(
        self, *, workspace: Path, plan_sha256: str, attempt_id: str, parent_instance: str, worker_instance: str,
        resolve_peer: Callable[[str], dict[str, Any]],
    ) -> dict[str, Any]:
        from polaris.cells.roles.runtime.internal.engineering_work_worker import observe_worker

        self._assert_workspace(workspace)
        return await observe_worker(
            self, workspace=workspace, plan_sha256=plan_sha256, attempt_id=attempt_id, parent_instance=parent_instance,
            worker_instance=worker_instance, resolve_peer=resolve_peer,
        )

    def work_plan_qa_request(self, *, workspace: Path, plan_sha256: str, attempt_id: str) -> dict[str, Any]:
        from polaris.cells.roles.runtime.internal.engineering_work_plan import load_work_view, work_qa_request

        self._assert_workspace(workspace)
        return work_qa_request(load_work_view(self.store, plan_sha256=plan_sha256), attempt_id)

    def _work_qa_evidence(self, request: dict[str, Any], session_id: str) -> dict[str, Any]:
        from polaris.cells.roles.runtime.internal.engineering_acceptance import (
            historical_candidate_close_block,
            match_clause_findings,
            normalize_clause_findings,
            require_observed_clause_evidence,
        )
        from polaris.cells.roles.runtime.internal.engineering_work_plan import reverse_product_close_block

        run = self.snapshot(session_id, workspace=self.workspace)
        if run.get("request_key") != request["request_key"] or run.get("instruction") != request["instruction"]:
            raise ValueError("engineering run is not bound to this plan, attempt and candidate")
        if not (
            run.get("require_qa") is True
            and run.get("status") == "completed"
            and run.get("verification") == "passed"
            and run.get("qa_verdict") == "approved"
            and run.get("acceptance_basis") == "independent_qa"
            and run.get("project_outcome") == "accepted"
        ):
            raise ValueError("current engineering verification and independent QA approval are required")
        events = self.store.load_events(session_id)
        decision = next((e for e in reversed(events) if e["kind"] == "qa_review_completed" and e["role"] == "qa"), None)
        if decision is None or decision["payload"].get("verdict") != "approved":
            raise ValueError("missing approved native QA decision")
        verdict = decision["payload"]
        by_seq = {e["seq"]: e for e in events}
        report = by_seq.get(verdict.get("report_event_seq"))
        frame = by_seq.get(verdict.get("frame_seq"))
        if not (
            frame
            and frame["role"] == "qa"
            and frame["kind"] == "role_started"
            and report
            and frame["seq"] < report["seq"] < decision["seq"]
            and report["role"] == "qa"
            and report["kind"] == "tool_observed"
        ):
            raise ValueError("missing independent QA report frame")
        observed = report["payload"]
        if not (
            observed.get("tool") == "report_review"
            and observed.get("ok") is True
            and not observed.get("interrupted")
            and observed.get("call_id")
            and observed["call_id"] == verdict.get("report_call_id")
            and observed.get("turn_seq") == verdict.get("report_turn_seq")
        ):
            raise ValueError("native QA report identity is unverified")
        content = observed.get("content")
        arguments = json.loads(content) if isinstance(content, str) else None
        if not isinstance(arguments, dict) or arguments.get("approved") is not True:
            raise ValueError("native QA report did not approve the candidate")
        reverse_block = reverse_product_close_block(request, arguments)
        if reverse_block:
            raise ValueError(reverse_block)
        findings = normalize_clause_findings(arguments.get("clause_findings"))
        clauses = [item["clause"] for item in request["criteria"]]
        coverage = match_clause_findings(clauses, findings)
        if any(coverage.matched.get(clause) != {"pass"} for clause in clauses):
            raise ValueError("independent QA has not passed every frozen plan criterion")
        require_observed_clause_evidence(
            findings,
            events=events,
            checks=run["checks"],
            frame_seq=frame["seq"],
            report_turn_seq=observed["turn_seq"],
            goal_clauses=clauses,
        )
        review = verdict.get("input_binding")
        if not isinstance(review, dict):
            raise ValueError("missing independent QA input binding")
        verified = by_seq.get(review.get("verification_seq"))
        if not verified or verified["kind"] != "verification_completed":
            raise ValueError("missing host verification for the reviewed candidate")
        binding = verified["payload"].get("input_binding")
        if not isinstance(binding, dict):
            raise ValueError("missing host verification binding")
        manifest = binding.get("result_manifest")
        if not isinstance(manifest, dict) or manifest != review.get("inputs"):
            raise ValueError("verification manifest does not match the QA input binding")
        digest = request["candidate_sha256"]
        checkpoint = binding.get("verified_checkpoint")
        checkpoint_matches = (
            isinstance(checkpoint, dict)
            and checkpoint.get("status") == "available"
            and checkpoint.get("sha256") == digest
        )
        artifact_matches = len(request["candidate_artifacts"]) == 1 and any(
            isinstance(entry := manifest.get(str(self.workspace / path)), dict) and entry.get("sha256") == digest
            for path in request["candidate_artifacts"]
        )
        if not checkpoint_matches and not artifact_matches:
            raise ValueError(
                "candidate digest requires the verified checkpoint or a shared workspace: artifact from both submissions"
            )
        reviewed_version = binding.get("candidate_version")
        if not isinstance(reviewed_version, str) or not reviewed_version:
            reviewed_version = None
        current_version = request.get("acceptance_attempt_id")
        if not isinstance(current_version, str) or not current_version:
            current_version = None
        block = historical_candidate_close_block(
            content_hash_matches=True,
            reviewed_version=reviewed_version if isinstance(reviewed_version, str) else None,
            current_version=current_version if isinstance(current_version, str) else None,
            historical_report=binding.get("historical_report") is True or review.get("historical_report") is True,
        )
        if block:
            raise ValueError(block)
        return {
            "source": "engineering_run",
            "session_id": session_id,
            "review_event_seq": decision["seq"],
            "candidate_sha256": digest,
            "report_call_id": observed["call_id"],
            "verification_seq": verified["seq"],
        }

    def _start_pairs(self, view: dict[str, Any]) -> dict[str, Any]:
        from polaris.cells.roles.runtime.internal.engineering_start_pairs import project_start_pairs, worker_run_busy
        from polaris.cells.roles.runtime.internal.engineering_work_worker_policy import auto_claim_grants_for_workspace

        preferred: list[str] = []
        for question in view.get("questions") or []:
            if isinstance(question, dict) and question.get("id") == "marginal_agent":
                ids = (question.get("answer") or {}).get("task_ids") or []
                preferred = [str(item) for item in ids]
        try:
            grants = auto_claim_grants_for_workspace(self.workspace)
            error = None
        except (OSError, ValueError, PermissionError, RuntimeError) as exc:
            grants = None
            error = type(exc).__name__
        return project_start_pairs(
            view.get("tasks") or [],
            view.get("attempts") or [],
            capacity=view.get("capacity"),
            grants=grants,
            preferred_task_ids=preferred,
            worker_busy=worker_run_busy,
            grant_error=error,
        )

    def _project_work_result(self, result: dict[str, Any]) -> dict[str, Any]:
        from polaris.cells.roles.runtime.internal.engineering_work_plan import work_qa_request
        from polaris.cells.roles.runtime.internal.engineering_work_planning import attach_plan_authoring
        from polaris.cells.roles.runtime.internal.engineering_work_worker import attach_worker_runs

        view = attach_plan_authoring(self.store, result.get("view", result))
        attach_worker_runs(self.store, view)
        if self._capacity_admission is not None:
            self._capacity_admission.project(view, workspace=self.workspace)
        view["starts"] = self._start_pairs(view)
        acceptance = view.get("acceptance") or {}
        qa = acceptance.get("independent_qa") or {}
        if qa.get("source") != "engineering_run" or not qa.get("session_id"):
            return result
        try:
            task = next(item for item in view["tasks"] if item["id"] == acceptance["task_id"])
            request = work_qa_request(view, task["attempt_id"])
            observed = self._work_qa_evidence(request, qa["session_id"])
            if any(qa.get(key) != value for key, value in observed.items()):
                raise ValueError("recorded independent QA reference is no longer current")
        except (KeyError, OSError, ValueError, RuntimeError, PermissionError) as error:
            qa.update(status="stale", reason=str(error))
            view["product_outcome"] = "unverified"
        else:
            qa.update(status="verified", reason=None)
            view["product_outcome"] = "accepted"
        return result

    async def review_integrated_candidate(
        self,
        *,
        workspace: Path,
        plan_sha256: str,
        attempt_id: str,
        scope: PermissionScope,
        limits: RunLimits,
    ) -> dict[str, Any]:
        """Run independent QA against the submitted integrated candidate and bind that run."""
        self._assert_workspace(workspace)
        if not self._require_qa:
            raise PermissionError("integrated candidate review requires independent QA")
        if "report_review" not in scope.enabled_tools:
            raise PermissionError("integrated candidate review requires report_review")
        request = self.work_plan_qa_request(workspace=workspace, plan_sha256=plan_sha256, attempt_id=attempt_id)
        artifacts = request["candidate_artifacts"]
        if len(artifacts) != 1:
            raise ValueError("integrated candidate review requires one shared workspace artifact")
        artifact = artifacts[0]
        digest = request["candidate_sha256"]
        admission = self._capacity_admission
        held_model_slot = False
        if admission is not None and self._qa_model_needs_slot(request["request_key"]):
            admission.reserve_model_use(
                workspace=self.workspace,
                plan_sha256=plan_sha256,
                attempt_id=attempt_id,
                pool_id=str(request["pool_id"]),
            )
            held_model_slot = True
        check = "python3 -c " + json.dumps(
            "import hashlib,pathlib; "
            f"p=pathlib.Path({artifact!r}); "
            f"assert hashlib.sha256(p.read_bytes()).hexdigest()=={digest!r}"
        )
        command = RoleRunCommand(
            request["request_key"],
            "director",
            request["instruction"],
            self.workspace,
            required_checks=(check,),
        )
        try:
            session_id = await self.start(
                command,
                scope=scope,
                limits=limits,
                request_key=request["request_key"],
                permission_profile_id=self._current_profile_id(scope),
            )
            await self.wait(session_id, workspace=self.workspace)
            return self.bind_work_plan_qa(
                workspace=workspace,
                plan_sha256=plan_sha256,
                attempt_id=attempt_id,
                session_id=session_id,
            )
        finally:
            if held_model_slot and admission is not None:
                admission.release_model_use(
                    workspace=self.workspace, plan_sha256=plan_sha256, attempt_id=attempt_id
                )

    def _qa_model_needs_slot(self, request_key: str) -> bool:
        existing = self.store.find_request(request_key)
        if existing is None:
            return True
        try:
            row = self.store.load_run(existing, workspace=self.workspace)
        except KeyError:
            return True
        return row.get("status") not in _TERMINAL

    async def adopt_worker_candidate(
        self,
        *,
        workspace: Path,
        plan_sha256: str,
        attempt_id: str,
        parent_instance: str,
        resolve_peer: Callable[[str], dict[str, Any]],
        fetch_outputs: Callable[..., Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        """Submit one worker candidate from the host's registered export, never a client path."""
        from polaris.cells.roles.runtime.internal.engineering_work_integration import submit_worker_candidate

        self._assert_workspace(workspace)
        return await submit_worker_candidate(
            self,
            workspace=workspace,
            plan_sha256=plan_sha256,
            attempt_id=attempt_id,
            parent_instance=parent_instance,
            resolve_peer=resolve_peer,
            fetch_outputs=fetch_outputs,
        )

    def export_worker_artifacts(
        self,
        *,
        workspace: Path,
        session_id: str,
        local_instance: str,
        parent_instance: str,
        verification_seq: int,
        checkpoint_sha256: str,
        include_contents: bool,
    ) -> dict[str, Any]:
        """Export only the frozen worker outputs. The caller does not choose files."""
        from polaris.cells.roles.runtime.internal.engineering_work_integration import export_worker_outputs

        self._assert_workspace(workspace)
        return export_worker_outputs(
            self,
            workspace=workspace,
            session_id=session_id,
            local_instance=local_instance,
            parent_instance=parent_instance,
            verification_seq=verification_seq,
            checkpoint_sha256=checkpoint_sha256,
            include_contents=include_contents,
        )

    async def integrate_adopted_workers(
        self,
        *,
        workspace: Path,
        plan_sha256: str,
        attempt_id: str,
        parent_instance: str,
        destination: str,
        scope: PermissionScope,
        limits: RunLimits,
        resolve_peer: Callable[[str], dict[str, Any]],
        fetch_outputs: Callable[..., Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        """Materialize accepted worker outputs at the host-selected destination."""
        from polaris.cells.roles.runtime.internal.engineering_work_integration import integrate_worker_candidates

        self._assert_workspace(workspace)
        return await integrate_worker_candidates(
            self,
            workspace=workspace,
            plan_sha256=plan_sha256,
            attempt_id=attempt_id,
            parent_instance=parent_instance,
            destination=destination,
            scope=scope,
            limits=limits,
            resolve_peer=resolve_peer,
            fetch_outputs=fetch_outputs,
        )

    async def retry_known_integration(
        self,
        *,
        workspace: Path,
        plan_sha256: str,
        attempt_id: str,
        parent_instance: str,
        destination: str,
        scope: PermissionScope,
        limits: RunLimits,
        resolve_peer: Callable[[str], dict[str, Any]],
        fetch_outputs: Callable[..., Awaitable[dict[str, Any]]],
        known_version: str,
    ) -> dict[str, Any]:
        """Retry a conflicting integration by adopting only the retained known file version."""
        from polaris.cells.roles.runtime.internal.engineering_work_integration import integrate_worker_candidates

        self._assert_workspace(workspace)
        return await integrate_worker_candidates(
            self,
            workspace=workspace,
            plan_sha256=plan_sha256,
            attempt_id=attempt_id,
            parent_instance=parent_instance,
            destination=destination,
            scope=scope,
            limits=limits,
            resolve_peer=resolve_peer,
            fetch_outputs=fetch_outputs,
            known_version=known_version,
        )

    def bind_work_plan_qa(
        self, *, workspace: Path, plan_sha256: str, attempt_id: str, session_id: str
    ) -> dict[str, Any]:
        from polaris.cells.roles.runtime.internal.engineering_work_plan import bind_work_qa

        self._assert_workspace(workspace)
        from polaris.cells.roles.runtime.internal.engineering_work_worker import require_worker_settled

        with self.store.acquire_workspace(self.workspace):
            require_worker_settled(self.store, plan_sha256, attempt_id)
            request = self.work_plan_qa_request(workspace=workspace, plan_sha256=plan_sha256, attempt_id=attempt_id)
            evidence = self._work_qa_evidence(request, session_id)
            return self._project_work_result(bind_work_qa(self.store, plan_sha256, attempt_id, evidence))

    def request_identity(self, request_key: str, *, workspace: Path) -> dict[str, Any] | None:
        """Read committed request identity only; it carries no current verdict."""
        self._assert_workspace(workspace)
        session_id = self.store.find_request(request_key)
        if session_id is None:
            return None
        row = self.store.load_run(session_id, workspace=self.workspace)
        return {
            "session_id": session_id,
            "request_key": row["request_key"],
            "instruction_sha256": hashlib.sha256(row["instruction"].encode("utf-8")).hexdigest(),
            "workflow": row["workflow"],
            "required_checks": row["required_checks"],
            "permission_profile_id": row.get("permission_profile_id"),
        }

    def find_request(self, request_key: str, *, workspace: Path) -> dict[str, Any] | None:
        """Read saved request identity through the same workspace owner."""
        self._assert_workspace(workspace)
        session_id = self.store.find_request(request_key)
        return self.observe(session_id, workspace=workspace) if session_id is not None else None

    async def chat_role(
        self,
        role: str,
        message: str,
        *,
        history: tuple[dict[str, str], ...] = (),
        limits: RunLimits | None = None,
    ) -> AIResponse:
        """Discuss through native K1 without engineering admission or action tools."""
        identities = {"pm": "PM", "chief_engineer": "Chief Engineer", "director": "Director", "qa": "QA"}
        if role not in identities or not message.strip():
            raise ValueError("a supported role and non-empty message are required")
        messages = [
            {
                "role": "system",
                "content": f"You are {identities[role]}. Discuss the user's question in ordinary "
                "text. This discussion has no action tools and creates no engineering task. "
                "Do not claim files changed, commands ran, or checks passed.",
            }
        ]
        for item in history:
            if (
                set(item) - {"role", "content"}
                or item.get("role") not in {"user", "assistant"}
                or not isinstance(item.get("content"), str)
            ):
                raise ValueError("discussion history accepts only user and assistant text")
            messages.append({"role": item["role"], "content": item["content"]})
        messages.append({"role": "user", "content": message})
        host_limits = limits if limits is not None else RunLimits(None, 1_000_000, 64_000)
        options: dict[str, Any] = {"messages": messages, "tools": [], "tool_choice": "none"}
        if host_limits.deadline is not None:
            remaining = host_limits.deadline - time.time()
            if remaining <= 0:
                raise TimeoutError("discussion provider deadline exceeded")
        request = AIRequest(
            task_type=TaskType.DIALOGUE,
            role=role,
            input=message,
            options=options,
            context={"workspace": str(self.workspace), "engine_version": self.engine_version},
        )
        client = self._client if self._client is not None and role != "qa" else _native_client(self.workspace, host_limits, role)
        if host_limits.deadline is None:
            response = await client.invoke(request)
        else:
            response = await invoke_with_budget(client.invoke(request), max(0.001, host_limits.deadline - time.time()))
        if response.ok:
            from polaris.cells.roles.runtime.internal.engineering_loop import _native_calls

            if _native_calls(response):
                raise ValueError("discussion provider returned action tool calls")
        return response

    def observe(self, session_id: str, *, workspace: Path) -> dict[str, Any]:
        self._assert_workspace(workspace)
        row = self.store.load_run(session_id, workspace=self.workspace)
        return self._fresh_verification(row)

    async def _observe_off_loop(self, session_id: str, *, workspace: Path) -> dict[str, Any]:
        """Read the run facts with the fresh-input observation off the event loop.

        The observation hashes every granted read root.  Running it on the
        event loop stalls the whole runtime: the provider request that is
        waiting for its answer loses its wall-clock budget, and the HTTP
        surface stops answering while the capture runs.
        """
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            get_concurrency_manager().get_io_pool(),
            partial(self.observe, session_id, workspace=workspace),
        )

    def _fresh_verification(self, row: dict[str, Any]) -> dict[str, Any]:
        needs_qa = row.get("require_qa") and row.get("qa_verdict") in {"approved", "rejected"}
        if row["verification"] == "passed" or needs_qa:
            try:
                scope = self._revalidated_scope(row) if self._permission_resolver is not None else self._scope(row)
                verifier = self._verification(
                    scope, self._limits(row), asyncio.Event(), output_roots=self._saved_outputs(row)
                )
                with verifier._observe_current_inputs():
                    return self._observed_verification(row, verifier=verifier, scope=scope)
            except (OSError, ValueError, RuntimeError, PathSecurityError) as error:
                if row["verification"] == "passed":
                    row["verification"] = "unknown"
                    row["verification_detail"] = f"Cannot observe current verification inputs: {error}"
                if needs_qa:
                    row["qa_verdict"] = "unknown"
        if row["verification"] == "unknown" or (row.get("require_qa") and row.get("qa_verdict") == "unknown"):
            row.update(project_outcome="unknown", acceptance_basis=None)
        return row

    def _observed_verification(self, row: dict[str, Any], *, verifier: Any, scope: PermissionScope) -> dict[str, Any]:
        """Apply existing verdict predicates to this query's actual KFS inputs."""
        session_id = str(row["session_id"])
        if row["verification"] == "passed":
            try:
                current = verifier.current_verification(session_id)
                if current == "passed" and not row.get("require_qa"):
                    self._require_visual_input(
                        session_id,
                        role="director",
                        scope=scope,
                        current_binding=lambda: verifier.review_binding(session_id),
                    )
            except (OSError, ValueError, RuntimeError, PathSecurityError) as error:
                current = "unknown"
                row["verification_detail"] = f"Cannot observe current verification inputs: {error}"
            if current != "passed":
                # A missing/replaced output grant cannot prove a current pass.
                # Preserve the historical binding and keep this query read-only.
                row["verification"] = "unknown"
        if row.get("require_qa") and row.get("qa_verdict") in {"approved", "rejected"}:
            try:
                scope = self._revalidated_scope(row)
                decisions = self.store.load_events(session_id, kinds=("qa_review_completed",))
                if (
                    (row["qa_verdict"] == "approved" and row["verification"] != "passed")
                    or not decisions
                    or decisions[-1]["payload"].get("input_binding") != verifier.review_binding(session_id)
                ):
                    row["qa_verdict"] = "unknown"
                elif row["qa_verdict"] == "approved":
                    decision = decisions[-1]["payload"]
                    reports = [
                        event
                        for event in self.store.load_events(session_id, kinds=("tool_observed",), role="qa")
                        if event["payload"].get("call_id") == decision.get("report_call_id")
                        and event["payload"].get("tool") == "report_review"
                    ]
                    if scope.browser is not None and scope.browser.require_visual_review:
                        if not reports:
                            raise ValueError("current visual QA report is unavailable")
                        self._require_visual_input(
                            session_id,
                            role="qa",
                            scope=scope,
                            current_binding=lambda: verifier.review_binding(session_id),
                            frame_seq=decision.get("frame_seq"),
                            turn_seq=reports[-1]["payload"].get("turn_seq"),
                        )
            except (OSError, ValueError, RuntimeError, PathSecurityError):
                row["qa_verdict"] = "unknown"
        if row["verification"] == "unknown" or (row.get("require_qa") and row.get("qa_verdict") == "unknown"):
            row.update(project_outcome="unknown", acceptance_basis=None)
        return row

    async def start(
        self,
        command: RoleRunCommand,
        *,
        scope: PermissionScope,
        limits: RunLimits,
        request_key: str | None = None,
        permission_profile_id: str | None = None,
    ) -> str:
        return await self._start(
            command,
            scope=scope,
            limits=limits,
            request_key=request_key,
            cancel=asyncio.Event(),
            # collaborative 由 workflow 派生：真门是 command.workflow，
            # 硬编码 True 会让 direct 也"允许"协作，参数语义分裂。
            collaborative=command.workflow == "collaborative",
            permission_profile_id=permission_profile_id,
        )

    async def _start(
        self,
        command: RoleRunCommand,
        *,
        scope: PermissionScope,
        limits: RunLimits,
        request_key: str | None,
        cancel: asyncio.Event,
        collaborative: bool = False,
        permission_profile_id: str | None = None,
    ) -> str:
        self._assert_workspace(command.workspace)
        bound_check = bind_host_persistence_check(
            command.instruction, command.required_checks, self._host_persistence_check
        )
        if command.persistence_check is not None and command.persistence_check != bound_check:
            raise ValueError("persistence check is host-declared and cannot be supplied by the request")
        if bound_check is not None and command.persistence_check != bound_check:
            command = replace(command, persistence_check=bound_check)
        self._publication_loop = asyncio.get_running_loop()
        from polaris.cells.roles.runtime.internal.engineering_verification import EngineeringVerification
        from polaris.kernelone.tool_execution.tool_spec_registry import ToolSpecRegistry

        if self._require_qa and (
            command.role != "director"
            or "report_review" not in {ToolSpecRegistry.get_canonical(name) for name in scope.enabled_tools}
        ):
            raise PermissionError("required QA needs Director ownership and explicit report_review permission")
        EngineeringVerification.validate_declarations(
            self.workspace, self._writable_output_roots, write_roots=scope.write_roots
        )
        declared_outputs: tuple[Path, ...] | None = self._writable_output_roots
        retain_candidate = self._retain_verified_candidate
        execution_policy: str | None = "bash_pipefail_v1"
        existing_id = self.store.find_request(request_key) if request_key is not None else command.session_id
        if existing_id is not None:
            try:
                existing = self.store.load_run(existing_id, workspace=self.workspace)
                execution_policy = existing.get("verification_execution_policy")
                retain_candidate = existing["scope"].get("retain_verified_candidate") is True
                if existing.get("verification_output_roots") is None and not self._writable_output_roots:
                    declared_outputs = None
            except KeyError:
                pass
        session_id = self.store.create_run(
            command,
            scope=scope,
            limits=limits,
            engine_version=self.engine_version,
            request_key=request_key,
            permission_profile_id=permission_profile_id,
            require_qa=self._require_qa,
            verification_output_roots=declared_outputs,
            verification_execution_policy=execution_policy,
            retain_verified_candidate=retain_candidate,
        )
        row = await self._observe_off_loop(session_id, workspace=self.workspace)
        if session_id in self._tasks or row["status"] in _TERMINAL or row["status"] == "running":
            return session_id
        command = self._command(row)
        if row.get("permission_profile_id") is not None:
            scope = self._revalidated_scope(row)
        lock = self.store.acquire_workspace(self.workspace)
        try:
            lock.__enter__()
        except WorkspaceBusyError:
            self.store.append_event(
                session_id,
                kind="admission_blocked",
                role=command.role,
                payload={"reason": "workspace_busy", "tools_dispatched": False},
            )
            self.store.update_run(
                session_id,
                status="interrupted",
                verification="not_run",
                text="engineering workspace already has an active writer",
            )
            raise
        try:
            self.store.update_run(session_id, status="running")
            self.store.append_event(
                session_id,
                kind="run_started",
                role=command.role,
                payload={"engine_version": self.engine_version},
            )
            from polaris.cells.roles.runtime.internal.engineering_filesystem_capability import (
                read_filesystem_capability,
            )

            self.store.append_event(
                session_id,
                kind="filesystem_capability_asserted",
                role=command.role,
                payload=read_filesystem_capability(self.workspace),
            )
            self._cancellations[session_id] = cancel
            self._progress_at.setdefault(session_id, time.time())
            self._run_roles[session_id] = command.role
            self._tasks[session_id] = asyncio.create_task(
                self._drive(command, scope=scope, limits=limits, cancel=cancel, lock=lock, collaborative=collaborative),
                name=f"engineering:{session_id}",
            )
            self._watchdogs[session_id] = asyncio.create_task(
                self._watch_run_liveness(session_id),
                name=f"engineering-watchdog:{session_id}",
            )
        except BaseException:
            self._cancellations.pop(session_id, None)
            lock.__exit__(None, None, None)
            raise
        return session_id

    async def run_role(
        self, command: RoleRunCommand, *, scope: PermissionScope, limits: RunLimits, cancel: asyncio.Event
    ) -> RoleRunResult:
        self._assert_workspace(command.workspace)
        owner = self._owner.get()
        if owner is not None:
            original, host_scope, host_limits, host_cancel, client = owner
            if command.session_id != original.session_id or not self._scope_within(scope, host_scope):
                raise PermissionError("nested role exceeds its active session owner")
            if limits != host_limits or cancel is not host_cancel:
                raise PermissionError("nested role cannot replace owner limits or cancellation")
            bindings = self._work_worker_bindings(command.session_id, command.role)
            if command.role != original.role:
                client = self._role_native_client(command, host_limits, bindings)
            return await self._run_current_role(command, scope=scope, limits=limits, cancel=cancel, client=client)
        session_id = await self._start(command, scope=scope, limits=limits, request_key=None, cancel=cancel)
        return await self._await_result(session_id, cancel)

    async def wait(self, session_id: str, *, workspace: Path) -> RoleRunResult:
        """Join the existing owner, including its physical cleanup, without a new run."""
        self._assert_workspace(workspace)
        await self._observe_off_loop(session_id, workspace=workspace)
        return await self._await_result(session_id, asyncio.Event())

    async def _await_result(self, session_id: str, cancel: asyncio.Event) -> RoleRunResult:
        task = self._tasks.get(session_id)
        if task is None:
            row = await self._observe_off_loop(session_id, workspace=self.workspace)
            if row["status"] not in _TERMINAL:
                raise WorkspaceBusyError("engineering run is owned by another live execution")
            return self._result(row)

        async def forward_cancel() -> None:
            await cancel.wait()
            owned_cancel = self._cancellations.get(session_id)
            if owned_cancel is not None:
                owned_cancel.set()

        # A second caller can join an existing run. Its cancellation signals the
        # same owner; it never interrupts that owner's physical cleanup await.
        forwarding = (
            asyncio.create_task(forward_cancel()) if self._cancellations.get(session_id) is not cancel else None
        )
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await self.cancel(session_id, workspace=self.workspace)
            raise
        finally:
            if forwarding is not None:
                forwarding.cancel()
                await asyncio.gather(forwarding, return_exceptions=True)

    def _director_route(
        self,
        command: RoleRunCommand,
        run: dict[str, Any],
        scope: PermissionScope,
        limits: RunLimits,
        default_client: ResilientLLMClient,
        selected_clients: dict[tuple[str, tuple[tuple[str, str], ...]], ResilientLLMClient],
        request: AIRequest,
        window: int,
    ) -> tuple[ResilientLLMClient, dict[str, Any]]:
        from polaris.cells.roles.runtime.internal.engineering_loop import _history_allowances
        from polaris.cells.roles.runtime.internal.engineering_roles import role_scope
        from polaris.kernelone.llm import config_store

        assert self._routing_record is not None
        record_sha, record = self._routing_record
        allowed = _native_bindings("director")
        cache_root = config_store.resolve_workspace_cache_root_for_workspace(str(self.workspace))
        config = config_store.load_llm_config(str(self.workspace), cache_root, settings=None)
        providers = config.get("providers", {})
        comparable: list[tuple[str, str]] = []
        provider_settings = []
        for provider_id, model in allowed:
            provider = providers.get(provider_id, {})
            if window > 0 and provider.get("max_context_tokens") == window:
                comparable.append((provider_id, model))
            provider_settings.append(
                {
                    key: provider.get(key)
                    for key in ("type", "base_url", "api_path", "max_context_tokens", "max_tokens", "max_output_tokens")
                }
            )

        effective = asdict(role_scope("director", scope))
        for key in ("read_roots", "write_roots", "toolchain_bin_dirs"):
            effective[key] = [
                {"workspace_relative": path.relative_to(self.workspace).as_posix()}
                if path.is_relative_to(self.workspace)
                else {"absolute": str(path)}
                for path in effective[key]
            ]
        effective["enabled_tools"] = sorted(effective["enabled_tools"])
        digest = conditions_digest(
            {
                "engine_version": self.engine_version,
                "workflow": command.workflow,
                "required_checks": run["required_checks"],
                "require_qa": run["require_qa"],
                "verification_execution_policy": run.get("verification_execution_policy"),
                "verification_output_roots": run.get("verification_output_roots"),
                "scope": effective,
                "tool_schemas": request.options.get("tools"),
                "bindings": allowed,
                "provider_settings": provider_settings,
                "context_window_tokens": window,
                "history_allowances": _history_allowances(window),
                "max_output_bytes": limits.max_output_bytes,
                "max_tool_output_bytes": limits.max_tool_output_bytes,
            }
        )
        order = choose_qualified_bindings(
            record,
            tuple(comparable),
            goal=run["instruction"],
            conditions_sha256=digest,
            seconds_left=limits.deadline - time.time() if limits.deadline is not None else float("inf"),
        )
        audit = {
            "qualification_record_sha256": record_sha,
            "conditions_sha256": digest,
            "task_class": record.get("task_class"),
            "qualified_order": order,
            "activated": bool(order),
        }
        if not order:
            return default_client, audit
        # Keep the native client's retry/circuit state between turns of this
        # role. A different configured scope or order gets its own client.
        cache_key = (digest, order)
        if cache_key not in selected_clients:
            selected_clients[cache_key] = _native_client(
                self.workspace,
                limits,
                "director",
                self._observe_native_request,
                self.context_reference_owner_resolver(command.session_id),
                qualified_bindings=order,
            )
        return selected_clients[cache_key], audit

    async def _run_current_role(
        self,
        command: RoleRunCommand,
        *,
        scope: PermissionScope,
        limits: RunLimits,
        cancel: asyncio.Event,
        client: ResilientLLMClient,
    ) -> RoleRunResult:
        from polaris.cells.roles.runtime.internal.engineering_loop import run_engineering_loop

        parent_role = self._active_role.get()
        owner = self._owner.get()
        purpose = (
            "consultation"
            if parent_role is not None
            else "workflow"
            if owner is not None and owner[0].workflow == "collaborative"
            else "role"
        )
        token = self._active_role.set(command.role)
        try:
            # Historical declarations are readable context, not current grants.
            # Keep current-host validation on the existing Verifier effect path.
            saved_run = (
                self.store.load_run(command.session_id, workspace=self.workspace) if command.role == "director" else {}
            )
            saved_outputs = saved_run.get("verification_output_roots")
            route_request = None
            if (
                self._routing_record is not None
                and self._client is None
                and command.role == "director"
                and command.workflow == "direct"
                and saved_run.get("status") == "running"
                and self._work_worker_bindings(command.session_id, command.role) is None
            ):
                route_request = partial(self._director_route, command, saved_run, scope, limits, client, {})
            if (
                command.role == "director"
                and self._counterexample_refs
                and not self.store.load_events(command.session_id, kinds=("counterexamples_projected",))
            ):
                self.store.append_event(
                    command.session_id,
                    kind="counterexamples_projected",
                    role="director",
                    payload=project_counterexamples(self.store, command.session_id, self._counterexample_refs),
                )
            # QA reviews the original goal, not the review instruction built for
            # it. Hand the acceptance clauses to the tool surface so a
            # multi-clause goal requires a complete structured clause matrix
            # instead of relying on the model to notice an optional argument.
            review_clauses: tuple[str, ...] = ()
            if command.role == "qa":
                goal = str(self.store.load_run(command.session_id, workspace=self.workspace).get("instruction") or "")
                review_clauses = tuple(extract_goal_clauses(goal))
            return await run_engineering_loop(
                command,
                scope=scope,
                limits=limits,
                cancel=cancel,
                store=self.store,
                client=client,
                route_request=route_request,
                consult=self._consult_dispatch,
                verify=self._verify_dispatch,
                verification_output_declarations=(
                    tuple(Path(root) for root in saved_outputs) if saved_outputs is not None else None
                ),
                observe=self._observe_dispatch if scope.browser is not None else None,
                artifact_binding=(
                    lambda: self._verification(
                        scope,
                        limits,
                        cancel,
                        output_roots=self._saved_outputs(
                            self.store.load_run(command.session_id, workspace=self.workspace)
                        ),
                    ).review_binding(command.session_id)
                ),
                visual_binding=(
                    lambda: self._verification(
                        scope,
                        limits,
                        cancel,
                        output_roots=self._saved_outputs(
                            self.store.load_run(command.session_id, workspace=self.workspace)
                        )
                        if scope.browser is not None
                        else None,
                    ).review_binding(command.session_id)
                )
                if scope.browser is not None
                else None,
                review_clauses=review_clauses,
                pending_ancestors=self._pending_ancestors.get(),
                # Only _drive owns run terminal state, including final checks.
                project_run=False,
                purpose=purpose,
                authorize=(lambda: self._authorize_tools(command.session_id))
                if self._permission_resolver is not None
                else None,
            )
        finally:
            self._active_role.reset(token)

    async def _consult_dispatch(self, role: str, question: str, turn_seq: int, call_id: str) -> str:
        token = self._pending_ancestors.set(self._pending_ancestors.get() | {(turn_seq, call_id)})
        try:
            owner = self._owner.get()
            if owner is None:
                raise ValueError("consultation requires an active session owner")
            return await self.consult_role(
                cast(Literal["pm", "chief_engineer"], role), question, session_id=owner[0].session_id
            )
        finally:
            self._pending_ancestors.reset(token)

    async def _verify_dispatch(self, commands: tuple[str, ...], turn_seq: int, call_id: str) -> ToolObservation:
        """Let the active Director request actual checks within unchanged host grants."""
        from polaris.cells.roles.runtime.internal.engineering_verification import verification_observation
        from polaris.kernelone.tool_execution.tool_spec_registry import ToolSpecRegistry

        owner = self._owner.get()
        if owner is None or self._active_role.get() != "director":
            raise ValueError("verify_project requires the active Director session owner")
        command, scope, limits, cancel, _client = owner
        row = self.store.load_run(command.session_id, workspace=self.workspace)
        if self._permission_resolver is not None:
            scope = self._revalidated_scope(row)
        enabled = {ToolSpecRegistry.get_canonical(name) for name in scope.enabled_tools}
        if not {"verify_project", "execute_command"} <= enabled:
            raise PermissionError("verify_project and execute_command must both be granted by the host")
        if cancel.is_set():
            raise asyncio.CancelledError
        if limits.deadline is not None and time.time() >= limits.deadline:
            raise ValueError("engineering run deadline exceeded")
        verifier = self._verification(scope, limits, cancel, output_roots=self._saved_outputs(row))
        requested_by = (turn_seq, call_id)
        await verifier.run_verification(
            commands,
            session_id=command.session_id,
            workspace_revision=int(row["workspace_revision"]),
            requested_by=requested_by,
        )
        completed = [
            event["payload"]
            for event in self.store.load_events(command.session_id)
            if event["kind"] == "verification_completed"
            and event["payload"].get("input_binding", {}).get("requested_by") == list(requested_by)
        ]
        if not completed:
            # Keep the already-journaled parent pending. Observed child exits
            # cannot replace a missing durable final input binding or permit replay.
            raise RuntimeError("verify_project has no matching durable verification completion")
        return verification_observation(call_id, completed[-1], limits.max_tool_output_bytes)

    def _saved_artifact(
        self, session_id: str, reference: object, binding: Mapping[str, Any], *, require_current: bool = True
    ) -> ArtifactObservation:
        """Resolve committed bytes against their original producer and current inputs."""
        import base64
        import hashlib

        from polaris.cells.roles.runtime.internal.engineering_artifacts import inputs_digest
        from polaris.kernelone.tool_execution.tool_spec_registry import ToolSpecRegistry

        if not isinstance(reference, str) or re.fullmatch(r"artifact_[0-9a-f]{32}", reference) is None:
            raise ValueError(
                "invalid artifact_ref; use an artifact_[0-9a-f]{32} reference returned by execute_command in this run"
            )
        artifact = self.store.artifact(session_id, reference)
        producer = self.store.artifact_producer(session_id, reference)
        if artifact is None or producer is None:
            raise ValueError("artifact_ref has no committed producer in this run")
        if ToolSpecRegistry.get_canonical(str(producer.get("tool"))) != "execute_command":
            raise ValueError("artifact_ref does not originate in a command observation")
        completed = [
            event
            for event in self.store.load_events(session_id, kinds=("tool_output_capture_completed",))
            if event["payload"].get("call_id") == producer["call_id"]
            and event["payload"].get("turn_seq") == producer["turn_seq"]
            and event["role"] == producer["role"]
            and reference in event["payload"].get("artifact_refs", [])
            and event["seq"] > producer["tool_observed_event_seq"]
        ]
        if len(completed) != 1:
            raise ValueError("artifact_ref capture has no unique durable completion")
        original = completed[0]["payload"].get("input_binding")
        if (
            not isinstance(original, dict)
            or artifact.source_digest is None
            or artifact.source_digest != inputs_digest(original)
        ):
            raise ValueError("artifact_ref original source binding is unknown")

        def comparable(value: Mapping[str, Any]) -> dict[str, Any]:
            return {key: item for key, item in value.items() if key != "verification_seq"}

        previous, current = comparable(original), comparable(binding)
        if not require_current:
            previous = {key: value for key, value in previous.items() if key not in {"workspace_revision", "inputs"}}
            current = {key: value for key, value in current.items() if key not in {"workspace_revision", "inputs"}}
        if previous != current:
            raise ValueError("artifact_ref is stale or current host authority changed")
        data = base64.b64decode(artifact.data_base64, validate=True)
        if hashlib.sha256(data).hexdigest() != artifact.sha256:
            raise ValueError("artifact_ref saved bytes failed integrity verification")
        return artifact

    async def _observe_dispatch(self, arguments: Mapping[str, Any], turn_seq: int, call_id: str) -> ToolObservation:
        """Bind an authorized read-only capture before its durable tool result."""
        from polaris.cells.roles.runtime.internal.engineering_browser import capture_browser_observation
        from polaris.cells.roles.runtime.internal.engineering_roles import role_scope
        from polaris.cells.roles.runtime.internal.engineering_tools import EngineeringTools
        from polaris.kernelone.tool_execution.tool_spec_registry import ToolSpecRegistry

        owner, role = self._owner.get(), self._active_role.get()
        if owner is None or role not in {"director", "qa"}:
            raise ValueError("browser_observe requires the active Director or QA session owner")
        command, scope, limits, cancel, _client = owner
        row = self.store.load_run(command.session_id, workspace=self.workspace)
        if self._permission_resolver is not None:
            scope = self._revalidated_scope(row)
        permitted = role_scope(role, scope)
        if permitted.browser is None or "browser_observe" not in {
            ToolSpecRegistry.get_canonical(name) for name in permitted.enabled_tools
        }:
            raise PermissionError("browser_observe requires unchanged explicit host permission")
        if cancel.is_set():
            raise asyncio.CancelledError
        if limits.deadline is not None and time.time() >= limits.deadline:
            raise ValueError("engineering run deadline exceeded")
        readonly = replace(
            permitted,
            write_roots=(),
            network_allowed=False,
            command_cache="disabled" if permitted.command_cache == "disabled" else "read_only",
        )
        if "revisit_call_ids" in arguments:
            if permitted.browser.observation_mode == "dom":
                raise ValueError("historical image revisit is unavailable in DOM-only browser mode")
            from polaris.cells.roles.runtime.internal.engineering_visual import original_visual_capture

            identities = arguments["revisit_call_ids"]
            if (
                set(arguments) != {"revisit_call_ids"}
                or not isinstance(identities, list)
                or not identities
                or any(not isinstance(identity, str) or not identity.strip() for identity in identities)
                or len(set(identities)) != len(identities)
            ):
                raise ValueError(
                    "revisit_call_ids must be distinct existing capture IDs, exclusive with capture arguments"
                )
            events = self.store.load_events(command.session_id, role=role)
            provenance = []
            tools = EngineeringTools(
                self.workspace,
                readonly,
                limits,
                cancel,
                observe=lambda args: self._observe_dispatch(args, turn_seq, call_id),
            )
            for identity in identities:
                original = original_visual_capture(events, role, identity)
                capture_arguments = original["dispatch"]["payload"]["arguments"]
                # Historical dispatch preserves native arguments. Reapply the
                # same registry normalization before current host authorization.
                _, authorized_arguments = tools.normalize("browser_observe", dict(capture_arguments))
                if "artifact_ref" in authorized_arguments:
                    verifier = self._verification(scope, limits, cancel, output_roots=self._saved_outputs(row))
                    self._saved_artifact(
                        command.session_id,
                        authorized_arguments["artifact_ref"],
                        verifier.review_binding(command.session_id),
                        require_current=False,
                    )
                    entry = None
                else:
                    entry = tools._path(str(authorized_arguments.get("entry", "index.html")), write=False)
                if "web_root" in authorized_arguments:
                    web_root = tools._path(str(authorized_arguments["web_root"]), write=False)
                    if entry is None or not entry.is_relative_to(web_root):
                        raise ValueError("saved browser web_root must contain entry")
                provenance.append(
                    {
                        "call_id": identity,
                        "role": role,
                        "original_turn_seq": original["observation"]["payload"]["turn_seq"],
                        "frame_count": len(original["images"]),
                        "capture_arguments": capture_arguments,
                        "image_sha256": [image.sha256 for image in original["images"]],
                        "freshness": "original_binding_only_not_a_new_capture",
                    }
                )
            # The existing tool journal stores references only. Projection reads
            # exact original pixels; no capture/binding/second byte store exists.
            return ToolObservation(
                call_id,
                "browser_observe",
                True,
                json.dumps({"revisit_call_ids": identities, "saved_captures": provenance}, ensure_ascii=False),
                None,
                False,
            )
        verifier = self._verification(scope, limits, cancel, output_roots=self._saved_outputs(row))
        binding: dict[str, Any] = {}
        try:
            binding = verifier.review_binding(command.session_id)
            tools = EngineeringTools(self.workspace, readonly, limits, cancel)

            async def run_process(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
                return await tools._process(argv, timeout=timeout, writes=())

            saved_artifact = (
                self._saved_artifact(command.session_id, arguments["artifact_ref"], binding)
                if "artifact_ref" in arguments
                else None
            )
            observed = await capture_browser_observation(
                call_id,
                dict(arguments),
                workspace=self.workspace,
                scope=readonly,
                run_process=run_process,
                **({"saved_artifact": saved_artifact} if saved_artifact is not None else {}),
            )
            if observed.call_id != call_id or observed.tool != "browser_observe":
                raise ValueError("browser observation identity mismatch")
            if binding != verifier.review_binding(command.session_id):
                observed = replace(
                    observed, ok=False, images=(), content="Current inputs changed during browser capture."
                )
            elif cancel.is_set():
                observed = replace(observed, ok=False, images=(), interrupted=True)
            elif (
                not observed.ok
                or observed.interrupted
                or (permitted.browser.observation_mode == "images" and not observed.images)
            ):
                observed = replace(observed, ok=False, images=())
        except subprocess.TimeoutExpired:
            observed = ToolObservation(
                call_id,
                "browser_observe",
                False,
                "Browser capture timed out after physical cleanup.",
                None,
                cancel.is_set(),
                timed_out=True,
            )
        except (OSError, ValueError, PathSecurityError) as error:
            observed = ToolObservation(
                call_id, "browser_observe", False, f"{type(error).__name__}: {error}", None, False
            )
        # Cancellation and unknown physical drains propagate; the already
        # dispatched tool remains pending until its original owner reconciles it.
        if permitted.browser.observation_mode == "images":
            self.store.append_event(
                command.session_id,
                kind="visual_observation_completed",
                role=role,
                payload={
                    "ok": observed.ok,
                    "requested_by": [turn_seq, call_id],
                    "input_binding": binding,
                    "image_sha256": [image.sha256 for image in observed.images],
                },
            )
        return observed

    def _require_visual_input(
        self,
        session_id: str,
        *,
        role: str,
        scope: PermissionScope,
        current_binding: Mapping[str, Any] | Callable[[], Mapping[str, Any]],
        turn_seq: int | None = None,
        frame_seq: int | None = None,
    ) -> None:
        """Apply the current-frame native-image condition at the service boundary."""
        if scope.browser is None or not scope.browser.require_visual_review:
            return
        from polaris.cells.roles.runtime.internal.engineering_visual import require_current_visual_input

        events = self.store.load_events(session_id, kinds=("role_started", "turn_started"), role=role)
        starts = [event for event in events if event["kind"] == "role_started" and event["role"] == role]
        if frame_seq is None:
            frame_seq = starts[-1]["seq"] if starts else 0
        if type(frame_seq) is not int or (turn_seq is not None and type(turn_seq) is not int):
            raise ValueError("current visual role identity is invalid")
        turns = [
            event["seq"]
            for event in events
            if event["kind"] == "turn_started" and event["role"] == role and event["seq"] > frame_seq
        ]
        if not frame_seq or not turns or (turn_seq is not None and turn_seq not in turns):
            raise ValueError("current visual evidence is required in an actual current role turn")
        require_current_visual_input(
            self.store,
            session_id,
            role=role,
            frame_seq=frame_seq,
            turn_seq=turns[-1] if turn_seq is None else turn_seq,
            current_binding=current_binding() if callable(current_binding) else current_binding,
        )

    async def consult_role(self, role: Literal["pm", "chief_engineer"], question: str, *, session_id: str) -> str:
        """Return one read-only answer within the current Director's owned run."""
        from polaris.cells.roles.runtime.internal.engineering_roles import consultation_instruction, role_scope
        from polaris.kernelone.tool_execution.tool_spec_registry import ToolSpecRegistry

        owner = self._owner.get()
        if owner is None or owner[0].session_id != session_id:
            raise ValueError("consultation requires the active bound session owner")
        command, scope, limits, cancel, _client = owner
        if self._active_role.get() != "director":
            raise ValueError("consultation is one level and only available to the active Director")
        if "consult_role" not in {ToolSpecRegistry.get_canonical(name) for name in scope.enabled_tools}:
            raise PermissionError("consult_role is disabled by host scope")
        if (
            role not in {"pm", "chief_engineer"}
            or not isinstance(question, str)
            or not question.strip()
            or "\0" in question
        ):
            raise ValueError("consult_role requires PM or Chief Engineer and a nonempty question")
        result = await self.run_role(
            replace(
                command,
                role=role,
                instruction=consultation_instruction(command.instruction, role, question),
                workflow="direct",
                required_checks=(),
            ),
            scope=role_scope(role, scope),
            limits=limits,
            cancel=cancel,
        )
        if result.status == "cancelled":
            raise asyncio.CancelledError
        if result.status != "completed":
            raise ValueError(f"{role} consultation {result.status}: {result.text}")
        return result.text

    async def run_collaborative(self, instruction: str, *, session_id: str) -> RoleRunResult:
        """Run actual PM, CE and Director loops once, retaining ordinary advice."""
        from polaris.cells.roles.runtime.internal.engineering_roles import collaborative_instruction

        row = await self._observe_off_loop(session_id, workspace=self.workspace)
        if instruction != row["instruction"]:
            raise ValueError("collaborative instruction must retain the original user goal")
        if row["workflow"] != "collaborative":
            raise ValueError("the saved run did not select collaborative workflow")
        owner = self._owner.get()
        if owner is None:
            cancel = asyncio.Event()
            if session_id in self._tasks:
                return await self._await_result(session_id, cancel)
            # A cold pending run would allocate a new writer using persisted
            # grants. Revalidate them exactly as resume does before admission.
            scope = self._revalidated_scope(row) if row["status"] == "pending" else self._scope(row)
            identity = await self._start(
                self._command(row),
                scope=scope,
                limits=self._limits(row),
                request_key=row["request_key"],
                cancel=cancel,
                collaborative=True,
            )
            return await self._await_result(identity, cancel)
        if owner[0].session_id != session_id or self._active_role.get() is not None:
            raise ValueError("collaboration requires the top-level bound session owner")
        command, scope, limits, cancel, _client = owner
        events = self.store.load_events(session_id)
        workflow_frames = {
            event["seq"]
            for event in events
            if event["kind"] == "role_started" and event["payload"].get("purpose") == "workflow"
        }
        finished = {
            event["role"]: event["payload"]
            for event in events
            if event["kind"] == "role_finished" and event["payload"].get("frame_seq") in workflow_frames
        }
        advice: dict[str, str] = {}
        planning_started = time.monotonic()
        # 规划层不能替换 owner 的 limits：run_role 会拒绝（嵌套角色不得改 owner
        # 预算/取消，engineering_service.py:1043）。规划开销因此只观测、不硬截；
        # 硬顶需要 loop 内建咨询层预算（ADR 级）。planning_cost 让这 8-22% 可见。
        for role in ("pm", "chief_engineer"):
            saved = finished.get(role)
            if saved is not None and saved.get("status") == "completed":
                advice[role] = str(saved["text"])
                continue
            result = await self.run_role(
                replace(
                    command,
                    role=role,
                    instruction=collaborative_instruction(
                        instruction, current_role=role, pm_advice=advice.get("pm", "")
                    ),
                    workflow="direct",
                    required_checks=(),
                ),
                scope=scope,
                limits=limits,
                cancel=cancel,
            )
            if result.status != "completed":
                return result
            advice[role] = result.text
            if not str(result.text or "").strip():
                # 空建议不该静默等于 direct：显式降级标记。
                self.store.append_event(
                    session_id,
                    kind="collaborative_advice_degraded",
                    role=role,
                    payload={"reason": "empty_advice"},
                )
        # 规划成本必须可观测：实测占 8.8%/22.3% 墙钟，此前 run 投影完全看不到。
        self.store.append_event(
            session_id,
            kind="collaborative_planning_cost",
            role="director",
            payload={
                "elapsed_s": round(time.monotonic() - planning_started, 1),
                "advice_bytes": {role: len(str(text).encode("utf-8")) for role, text in advice.items()},
            },
        )
        # 建议走 advice 通道（supplemental 尾消息），不拼进 instruction：
        # instruction 是首条 user，会被永久 pin；supplemental 受预算、可折叠、
        # 超预算时省略而不丢已写事实。角色标签保留，CE 修正优先规则在 _COMMON。
        # AGI 选工具：一次轻量选择轮（可配置，默认关）。宿主代问，避免把全部
        # MCP 工具塞给 LLM —— 目录里有什么、任务要什么，由 AGI 说。
        selected_categories: tuple[str, ...] = ()
        if os.environ.get("KERNELONE_MCP_AGI_SELECT", "0").strip().lower() in {"1", "true", "on"}:
            try:
                from polaris.infrastructure.mcp.engineering_bridge import workspace_catalog
                from polaris.infrastructure.mcp.selector import (
                    SELECT_SYSTEM,
                    select_categories,
                )

                catalog = workspace_catalog(self.workspace)
                categories = ", ".join(sorted({entry.category for entry in catalog.entries.values()}))
                answer = await _client.invoke(
                    AIRequest(
                        TaskType.DIALOGUE,
                        "director",
                        input=(
                            SELECT_SYSTEM
                            + "\n\nTask:\n"
                            + str(instruction)[:4000]
                            + "\n\nAvailable categories: "
                            + categories
                            + "\n\nWhich categories does this task need? JSON array only."
                        ),
                        options={"max_tokens": 128, "temperature": 0},
                    )
                )
                answer_text = answer.output if isinstance(answer.output, str) else ""
                _schemas, evidence = select_categories(catalog, task_text=str(instruction), agi_answer=answer_text)
                selected_categories = tuple(evidence.get("chosen_categories") or ())
                self.store.append_event(
                    session_id,
                    kind="mcp_categories_selected",
                    role="director",
                    payload={
                        "turn_seq": 0,
                        "source": evidence.get("source") or "fallback",
                        "chosen_categories": list(selected_categories),
                        "catalog_size": len(catalog.entries),
                    },
                )
            except Exception as exc:  # noqa: BLE001 - 选择失败退回确定性规则
                logger.warning("AGI MCP category selection failed: %s", exc)
        director_advice = tuple(
            f"{label} (ordinary guidance):\n{advice[role]}"
            for role, label in (("pm", "PM advice"), ("chief_engineer", "Chief Engineer advice"))
            if advice.get(role)
        )
        return await self.run_role(
            replace(
                command,
                role="director",
                instruction=collaborative_instruction(instruction),
                workflow="direct",
                advice=director_advice,
                mcp_categories=selected_categories,
            ),
            scope=scope,
            limits=limits,
            cancel=cancel,
        )

    async def shutdown(self) -> None:
        """Drain this host's actual owners; repeated successful shutdown is inert.

        Owner failures and unknown physical cleanup remain failures. A cancelled
        host waiter still waits for the existing cancellation path to finish.
        """
        try:
            owners = tuple(self._tasks.items())
            for session_id, _task in owners:
                self._cancellations[session_id].set()
            for session_id, task in owners:
                cleanup = asyncio.create_task(self.cancel(session_id, workspace=self.workspace))
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    await asyncio.shield(cleanup)
                    raise
                if task.cancelled():
                    raise asyncio.CancelledError
                failure = task.exception()
                if failure is not None:
                    self._shutdown_error = failure
            if self._retained_locks:
                self._shutdown_error = self._shutdown_error or RuntimeError(
                    "engineering shutdown has unresolved physical cleanup; writer locks retained"
                )
            await self.flush_events()
            if self._shutdown_error is not None:
                raise self._shutdown_error
        finally:
            if self._capacity_admission is not None:
                await self._capacity_admission.close_realtime()

    async def cancel(self, session_id: str, *, workspace: Path) -> None:
        # Stopping effects does not require certifying the candidate. In
        # particular, an unavailable or large input tree must not delay the
        # cancellation signal. Public reads still validate acceptance afresh.
        self._assert_workspace(workspace)
        row = self.store.load_run(session_id, workspace=self.workspace)
        task = self._tasks.get(session_id)
        if task is None:
            if row["status"] in _TERMINAL:
                return
            # 本进程没有该 run 的 owner ⇒ 它不是当前写者（排队或进程死亡后残留）。
            # 取消它不写源码，因此不需要 workspace 写锁 —— 要求写锁会让"排队中的
            # run 无法取消"（实测真实项目：误建的新 run 因 workspace_busy 取消不了，
            # 只能等它自己超时）。状态更新由 SQLite 事务保证原子。
            pending = self.store.pending_tool_calls(session_id)
            self.store.update_run(
                session_id,
                status="interrupted" if pending or row["status"] == "running" else "cancelled",
                verification="unknown" if pending else row["verification"],
                text="No local execution owner; retained tool history requires reconciliation."
                if pending
                else row["text"],
            )
            return
        self._cancellations[session_id].set()
        # The loop owns interruption and awaits its physical worker. Repeated
        # cancellation only sets the same signal, so cleanup cannot be cancelled.
        await asyncio.gather(task, return_exceptions=True)

    async def resume(self, session_id: str, *, workspace: Path) -> str:
        self._publication_loop = asyncio.get_running_loop()
        row = await _observe_in_io(partial(self.observe, session_id, workspace=workspace))
        if row["engine_version"] != self.engine_version:
            raise ValueError("engineering run cannot change engine version on resume")
        from polaris.cells.roles.runtime.internal.engineering_execution_policy import resolve_execution_policy

        resolve_execution_policy(row.get("verification_execution_policy"))
        original_scope = self._revalidated_scope(row)
        if session_id in self._tasks or (
            row["status"] == "completed" and row["verification"] != "unknown" and row.get("qa_verdict") != "unknown"
        ):
            return session_id
        lock = self.store.acquire_workspace(self.workspace)
        lock.__enter__()
        admitted = False
        try:
            # Acquiring the real OS lock first prevents a second interpreter
            # from reconciling effects while their physical owner is alive.
            # Another owner may have settled after the initial observation.
            # Revalidate inside the lock before recording any recovery effects.
            row = await _observe_in_io(partial(self.observe, session_id, workspace=workspace))
            original_scope = self._revalidated_scope(row)
            if row["status"] == "completed" and row["verification"] != "unknown" and row.get("qa_verdict") != "unknown":
                return session_id
            self.store.reconcile_verification_calls(
                session_id, max_output_bytes=self._limits(row).max_tool_output_bytes
            )
            await self._reconcile_writes(row, scope=original_scope)
            unresolved = self.store.pending_tool_calls(session_id)
            if unresolved:
                detail = "Dispatched tool effects remain unknown; no automatic replay: " + ", ".join(
                    f"{call['tool']} ({call['call_id']})" for call in unresolved
                )
                blocked_status = row["status"] if row["status"] in _TERMINAL else "interrupted"
                self.store.update_run(session_id, status=blocked_status, verification="unknown", text=detail)
                self.store.append_event(
                    session_id,
                    kind="resume_blocked",
                    role=row["role"],
                    payload={"reason": detail, "tools_dispatched": False},
                )
                raise RuntimeError("interrupted tool effect is unknown; reconcile it before resuming")
            events = self.store.load_events(session_id)
            frames = [
                event
                for event in events
                if event["kind"] == "role_started" and event["payload"].get("purpose") != "consultation"
            ]
            if frames:
                frame = frames[-1]
                finished = [
                    event
                    for event in events
                    if event["kind"] == "role_finished" and event["payload"].get("frame_seq") == frame["seq"]
                ]
                if (
                    frame["role"] == "qa"
                    and row.get("qa_verdict") == "unknown"
                    and self._pending_review(session_id) is None
                ):
                    self.store.continue_role(
                        session_id,
                        role="director",
                        feedback="The current candidate no longer has a valid QA approval. Inspect current inputs and retain committed prior observations; continue the same goal and revalidate before fresh independent review.",
                    )
                if (
                    finished
                    and frame["role"] != "qa"
                    and (frame["role"] == "director" or finished[-1]["payload"].get("status") != "completed")
                ):
                    self.store.continue_role(
                        session_id,
                        role=frame["role"],
                        feedback="Resume the same goal using the committed native tool observations. "
                        "Cancellation did not roll back prior effects; do not repeat prior actions blindly.\n"
                        + json.dumps(
                            {"verification": row["verification"], "checks": row["checks"]}, ensure_ascii=False
                        ),
                    )
            command, limits, cancel = self._command(row), self._limits(row), asyncio.Event()
            self.store.resume_run(session_id, expected_status=row["status"])
            self._cancellations[session_id] = cancel
            self._tasks[session_id] = asyncio.create_task(
                self._drive(command, scope=original_scope, limits=limits, cancel=cancel, lock=lock, collaborative=True),
                name=f"engineering:{session_id}",
            )
            admitted = True
            return session_id
        finally:
            if not admitted:
                lock.__exit__(None, None, None)

    async def _reconcile_writes(self, row: dict[str, Any], *, scope: PermissionScope) -> None:
        """Read back a bounded exact write; never reissue an unknown operation."""
        from polaris.cells.roles.runtime.internal.engineering_tools import EngineeringTools

        session_id = str(row["session_id"])
        tools = EngineeringTools(self.workspace, scope, self._limits(row), asyncio.Event())
        events = self.store.load_events(session_id)
        for pending in self.store.pending_tool_calls(session_id):
            try:
                name, arguments = tools.normalize(pending["tool"], pending["arguments"])
                if name != "write_file" or set(arguments) != {"file", "content"}:
                    continue
                expected = arguments["content"]
                if (
                    not isinstance(expected, str)
                    or len(expected.encode("utf-8")) > self._limits(row).max_tool_output_bytes
                ):
                    continue
                started = next(
                    event
                    for event in events
                    if event["kind"] == "tool_started"
                    and event["payload"]["turn_seq"] == pending["turn_seq"]
                    and event["payload"]["call_id"] == pending["call_id"]
                )
                role = started["role"]
                if role != "director":
                    continue
                history = self.store.load_message_history(session_id, role=role)
                assistant = next(message for message in reversed(history) if message["role"] == "assistant")
                if [call.get("id") for call in assistant.get("tool_calls", [])] != [pending["call_id"]]:
                    continue
                # normalize checks current write authority; read_file checks
                # current read authority and the actual safe KFS path again.
                read_arguments = {"file": arguments["file"], "max_bytes": self._limits(row).max_tool_output_bytes}
                turn, call_id = self.store.begin_write_readback(
                    session_id,
                    original_turn=pending["turn_seq"],
                    original_call=pending["call_id"],
                    arguments=read_arguments,
                )
                observed = await tools.execute(call_id, "read_file", read_arguments)
                self.store.record_tool_observation(session_id, turn_seq=turn, observation=observed, role=role)
                from polaris.cells.roles.runtime.internal.engineering_file_cards import card_from_observation

                card = card_from_observation(observed.content)
                actual = str(card.get("content_preview") or "") if card is not None else observed.content
                if observed.ok and not observed.interrupted and actual == expected:
                    self.store.record_write_reconciliation(
                        session_id,
                        turn_seq=pending["turn_seq"],
                        call_id=pending["call_id"],
                        role=role,
                        readback=observed,
                    )
            except (ValueError, OSError, StopIteration) as error:
                # Unsupported or ambiguous effects remain original unknowns.
                self.store.append_event(
                    session_id,
                    kind="reconciliation_unavailable",
                    role=row["role"],
                    payload={"turn_seq": pending["turn_seq"], "call_id": pending["call_id"], "reason": str(error)},
                )

    def _saved_outputs(self, row: dict[str, Any]) -> tuple[Path, ...]:
        saved = row.get("verification_output_roots")
        if saved is None:
            # Older rows can already carry an exact output declaration in their
            # durable verification binding. Never infer it from today's host.
            completed = self.store.load_events(str(row["session_id"]), kinds=("verification_completed",))
            saved = (
                completed[-1]["payload"].get("input_binding", {}).get("scope", {}).get("output_roots", [])
                if completed
                else []
            )
        roots = tuple(Path(root) for root in saved)
        if not set(roots) <= set(self._writable_output_roots):
            raise PermissionError("saved verification output declarations exceed current host policy")
        return roots

    def _verification(
        self,
        scope: PermissionScope,
        limits: RunLimits,
        cancel: asyncio.Event,
        *,
        output_roots: tuple[Path, ...] | None = None,
    ) -> Any:
        from polaris.cells.roles.runtime.internal.engineering_verification import EngineeringVerification

        owner = self._owner.get()
        return EngineeringVerification(
            self.workspace,
            store=self.store,
            scope=scope,
            limits=limits,
            cancel=cancel,
            writable_output_roots=self._writable_output_roots if output_roots is None else output_roots,
            retain_verified_candidate=self._retain_verified_candidate,
            authorize=(lambda: self._authorize_tools(owner[0].session_id))
            if owner is not None and self._permission_resolver is not None
            else None,
        )

    def _authorize_tools(self, session_id: str) -> None:
        """Recheck current host policy without expanding the saved execution ceiling."""
        self._revalidated_scope(self.store.load_run(session_id, workspace=self.workspace))

    async def _verify_director(
        self,
        command: RoleRunCommand,
        result: RoleRunResult,
        *,
        scope: PermissionScope,
        limits: RunLimits,
        cancel: asyncio.Event,
    ) -> RoleRunResult:
        """Use actual saved checks; failed checks return to this same Director."""
        if result.role != "director" or result.status != "completed":
            return result
        saved = self.store.load_run(command.session_id, workspace=self.workspace)
        commands = tuple(saved["verification_commands"])
        while not commands:
            from polaris.kernelone.tool_execution.tool_spec_registry import ToolSpecRegistry

            enabled = {ToolSpecRegistry.get_canonical(name) for name in scope.enabled_tools}
            if not {"verify_project", "execute_command"} <= enabled or cancel.is_set():
                return result
            if limits.deadline is not None and time.time() >= limits.deadline:
                return replace(result, status="failed")
            result = await self._continue_director(
                command,
                "No current project verification has been executed. Continue the original goal: "
                "choose meaningful actual project checks and call verify_project. "
                "Inspect and repair their actual failures; a text completion is not delivery evidence.",
                scope=scope,
                limits=limits,
                cancel=cancel,
            )
            if result.status != "completed":
                return result
            saved = self.store.load_run(command.session_id, workspace=self.workspace)
            commands = tuple(saved["verification_commands"])
        pending_review = self._pending_review(command.session_id)
        resume_review = False
        while result.status == "completed":
            current = self.store.load_run(command.session_id, workspace=self.workspace)
            # Ordinary Director preparation can materialize declared outputs.
            # A new attempt gets a fresh, then frozen effective write subset.
            verifier = self._verification(scope, limits, cancel, output_roots=self._saved_outputs(current))
            if pending_review is not None:
                resume_review = (
                    pending_review["payload"].get("input_binding")
                    == await _observe_in_io(partial(verifier.review_binding, command.session_id))
                    and await _observe_in_io(partial(verifier.current_verification, command.session_id)) == "passed"
                )
                pending_review = None
            commands = tuple(current["verification_commands"])
            revision = int(current["workspace_revision"])
            history = self.store.load_events(command.session_id)
            # A prior implicit attempt cannot turn an accepted native choice
            # into a host-owned recipe. Derive ownership from this same journal.
            model_selected = any(
                event["kind"] == "verification_started"
                and event["payload"].get("input_binding", {}).get("requested_by") is not None
                for event in history
            )
            completed = await _observe_in_io(partial(verifier.current_completed_result, command.session_id))
            if resume_review or completed is not None:
                checks = tuple(ToolObservation(**check) for check in current["checks"])
            else:
                previous = next(
                    (event["payload"] for event in reversed(history) if event["kind"] == "verification_completed"),
                    None,
                )
                uncertain = previous is not None and previous.get("verification") == "unknown"
                if current["verification"] == "unknown" or uncertain:
                    # A resumed text reply is not a new decision to repeat an
                    # uncertain check. Invalidating candidate evidence with a
                    # write/ordinary command does not erase that durable fact.
                    # Only a new explicit native verification can replace it.
                    return replace(
                        result,
                        status="interrupted",
                        verification="unknown",
                        checks=tuple(
                            ToolObservation(**check)
                            for check in (
                                previous["checks"] if uncertain and previous is not None else current["checks"]
                            )
                        ),
                    )
                if model_selected:
                    if limits.deadline is not None and time.time() >= limits.deadline:
                        return replace(result, status="failed", verification=current["verification"])
                    feedback = (
                        "There is no valid verification of the current candidate. Your previous check selection "
                        "will not be replayed automatically. Continue the original goal and explicitly call "
                        "verify_project with meaningful current checks. You may revise your choices; host-required "
                        "commands remain included. Prepare inputs with authorized ordinary tools first.\n"
                        + json.dumps(
                            {"required_checks": current["required_checks"], "verification_commands": commands},
                            ensure_ascii=False,
                        )
                    )
                    result = await self._continue_director(command, feedback, scope=scope, limits=limits, cancel=cancel)
                    if result.status != "completed":
                        current = self.store.load_run(command.session_id, workspace=self.workspace)
                        return replace(
                            result,
                            verification=current["verification"],
                            checks=tuple(ToolObservation(**check) for check in current["checks"]),
                        )
                    resume_review = False
                    continue
                checks = await verifier.run_verification(
                    commands, session_id=command.session_id, workspace_revision=revision
                )
            resume_review = False
            row = self.store.load_run(command.session_id, workspace=self.workspace)
            verification = row["verification"]
            if verification == "passed":
                verification = await _observe_in_io(partial(verifier.current_verification, command.session_id))
            if cancel.is_set() or verification == "unknown":
                return replace(
                    result,
                    status="cancelled" if cancel.is_set() else "interrupted",
                    verification="unknown",
                    checks=checks,
                )
            if verification != "failed":
                result = replace(result, verification=verification, checks=checks)
                if verification == "passed" and not saved["require_qa"]:
                    try:
                        self._require_visual_input(
                            command.session_id,
                            role="director",
                            scope=scope,
                            current_binding=partial(verifier.review_binding, command.session_id),
                        )
                    except ValueError as error:
                        if limits.deadline is not None and time.time() >= limits.deadline:
                            return replace(result, status="failed", text=str(error))
                        # Checks can rebuild declared outputs. Ask for their
                        # resulting pixels only after resolving durable checks;
                        # the next finalization reuses this current receipt.
                        result = await self._continue_director(
                            command,
                            "Current checks already passed. Capture the resulting current candidate with "
                            "browser_observe, inspect the returned images in a later model turn, then finish. "
                            "A new verification is not needed while this candidate and its checks remain current.\n"
                            + str(error),
                            scope=scope,
                            limits=limits,
                            cancel=cancel,
                        )
                        continue
                if not saved["require_qa"] or verification != "passed":
                    return result
                verdict, feedback = await self._review_qa(
                    command, scope=scope, limits=limits, cancel=cancel, verifier=verifier
                )
                if verdict == "unknown" and not cancel.is_set():
                    # 非裁决（全 unknown 的"探索轮"）不是终局：宿主点名问题，再问一次。
                    # 实测 83 run 审计里 22 个已验证 run 就是被这一下判成 interrupted，
                    # 其中 12 个 function=passed。
                    verdict, feedback = await self._review_qa(
                        command,
                        scope=scope,
                        limits=limits,
                        cancel=cancel,
                        verifier=verifier,
                        extra_guidance=(
                            "Your previous report did not rule on the clauses: every entry was unknown, "
                            "which is a progress report, not a verdict. This is a fresh frame, so read the "
                            "relevant source first, then rule on each clause with observed evidence "
                            "(pass/fail/unknown stating what you actually saw). A matrix with no pass and "
                            "no fail is rejected."
                            + (
                                "\n\n逐条填写下面这个模板（每条 clause 一行，status 必须是 "
                                "pass/fail/unknown 之一，evidence 写你实际看到的）：\n"
                                + "\n".join(
                                    f"- clause: {clause} | status: <pass|fail|unknown> | evidence: <你的观察>"
                                    for clause in extract_goal_clauses(str(row['instruction'] or ""))
                                )
                            )
                        ),
                        reuse_durable=False,
                    )
                if verdict == "approved":
                    return result
                if verdict != "rejected" or cancel.is_set():
                    return replace(result, status="cancelled" if cancel.is_set() else "interrupted")
                if not self._has_budget_for(limits, session_id=command.session_id):
                    # The remaining budget cannot cover another Director round
                    # and the independent re-review.  Continuing would spend it
                    # on the Director and leave the re-review without an
                    # answer, so the run keeps the verdict it actually has.
                    current = self.store.load_run(command.session_id, workspace=self.workspace)
                    return replace(
                        result,
                        verification=current["verification"],
                        checks=tuple(ToolObservation(**check) for check in current["checks"]),
                    )
                result = await self._continue_director(
                    command,
                    "Independent QA rejected the current candidate. Continue the same original goal using actual review findings:\n"
                    + feedback,
                    scope=scope,
                    limits=limits,
                    cancel=cancel,
                )
                if result.status != "completed":
                    current = self.store.load_run(command.session_id, workspace=self.workspace)
                    return replace(
                        result,
                        verification=current["verification"],
                        checks=tuple(ToolObservation(**check) for check in current["checks"]),
                    )
                continue
            if limits.deadline is not None and time.time() >= limits.deadline:
                return replace(result, status="failed", verification="failed", checks=checks)
            actual_results = [
                {
                    "command": actual,
                    "result": {"ok": check.ok, "exit_code": check.exit_code, "content": check.content},
                }
                for actual, check in zip(commands, checks, strict=False)
            ]
            read_only_failure = is_read_only_failure(checks)
            read_only_targets = read_only_write_targets(checks) if read_only_failure else []
            target_note = (
                " Your check tried to write " + ", ".join(read_only_targets) + "." if read_only_targets else ""
            )
            read_only_note = (
                "\nThe verification scope keeps workspace inputs (source, manifests, dependencies) read-only "
                "and writes only host-declared output roots." + target_note + " Run the build or preparation "
                "with execute_command first (ordinary authorized tools can write the workspace), then verify "
                "the prepared candidate with a read-only command. Do not repeat the build inside verify_project.\n"
                if read_only_failure
                else ""
            )
            feedback = (
                "Current selected checks failed. Continue the original goal using actual results. "
                "You may revise your selected recipe through verify_project; host-required commands remain "
                "included. Successful current preparation through ordinary authorized tools is preparation "
                "evidence and need not be repeated in read-only verification.\n" + read_only_note
                if model_selected
                else "Final required checks failed. Continue the same task using these actual results:\n"
                + read_only_note
            ) + json.dumps(
                {
                    "required_checks": current["required_checks"],
                    "verification_commands": commands,
                    "checks": actual_results,
                }
                if model_selected
                else actual_results,
                ensure_ascii=False,
            )
            if not self._has_budget_for(limits, session_id=command.session_id):
                # The remaining budget cannot cover another Director round and
                # the independent review of its result, so the run keeps the
                # verdict it actually has.
                current = self.store.load_run(command.session_id, workspace=self.workspace)
                return replace(
                    result,
                    verification=current["verification"],
                    checks=tuple(ToolObservation(**check) for check in current["checks"]),
                )
            result = await self._continue_director(command, feedback, scope=scope, limits=limits, cancel=cancel)
            if result.status != "completed":
                current = self.store.load_run(command.session_id, workspace=self.workspace)
                return replace(
                    result,
                    verification=current["verification"],
                    checks=tuple(ToolObservation(**check) for check in current["checks"]),
                )
        return result



    async def _observe_linked_cancel(
        self, session_id: str, host: asyncio.Event, wait_host: Callable[[], Awaitable[None]]
    ) -> None:
        await wait_host()
        if host.is_set():
            self.store.append_event(
                session_id,
                kind="role_cancellation_observed",
                role="qa",
                payload={"source": "host_cancel"},
            )

    async def _run_isolated_qa(
        self,
        command: RoleRunCommand,
        *,
        scope: PermissionScope,
        limits: RunLimits,
        cancel: asyncio.Event,
    ) -> RoleRunResult:
        """Run QA against its own deadline and a linked cancellation event."""
        qa_limits = self._qa_review_limits(limits, command.session_id)
        owner = self._owner.get()
        role_cancel, wait_host = link_role_cancellation(cancel)
        self.store.append_event(
            command.session_id,
            kind="role_cancellation_linked",
            role="qa",
            payload={"source": "host_cancel", "independent_event": True},
        )
        forwarder = asyncio.create_task(self._observe_linked_cancel(command.session_id, cancel, wait_host))
        token = None
        if owner is not None:
            token = self._owner.set((owner[0], owner[1], qa_limits, role_cancel, owner[4]))
        try:
            return await self.run_role(command, scope=scope, limits=qa_limits, cancel=role_cancel)
        finally:
            forwarder.cancel()
            await asyncio.gather(forwarder, return_exceptions=True)
            if token is not None:
                self._owner.reset(token)

    def _qa_review_limits(self, limits: RunLimits, session_id: str) -> RunLimits:
        """Open the reserved review clock when the Director already spent it.

        The returned object is the host limits when no extension is needed.
        A longer deadline is used only by the nested QA frame. The Director's
        owner limits are restored after that frame returns.
        """
        if limits.deadline is None:
            return limits
        from polaris.cells.roles.runtime.internal.engineering_roles import qa_execution_deadline

        prior = self.store.load_events(session_id, kinds=("qa_execution_window",))
        if prior:
            deadline = float(prior[0]["payload"]["qa_deadline"])
        else:
            now = time.time()
            try:
                created = float(self.store.load_run(session_id, workspace=self.workspace).get("created_at") or 0.0)
            except (KeyError, OSError, TypeError, ValueError):
                created = 0.0
            deadline = qa_execution_deadline(
                host_deadline=limits.deadline, created_at=created, observed_at=now
            )
            self.store.append_event(
                session_id,
                kind="qa_execution_window",
                role="qa",
                payload={
                    "host_deadline": limits.deadline,
                    "qa_deadline": deadline,
                    "created_at": created,
                    "observed_at": now,
                    "extended": deadline is not None and deadline > limits.deadline,
                },
            )
        if deadline is None or deadline == limits.deadline:
            return limits
        return replace(limits, deadline=deadline)

    def _has_budget_for(self, limits: RunLimits, *, session_id: str) -> bool:
        """Whether the remaining budget still covers a review round.

        The Director and the independent review share one run deadline.  A
        Director round that consumes the last of the budget leaves the review
        without an answer, and the run ends with an unknown verdict even
        though the candidate was verified.  The reserve keeps enough time for
        the review to answer, and it never exceeds a quarter of the run's own
        budget, so a short run keeps its own share.
        """
        if limits.deadline is None:
            return True
        from polaris.cells.roles.runtime.internal.engineering_roles import qa_review_reserve_seconds

        now = time.time()
        try:
            created = float(self.store.load_run(session_id, workspace=self.workspace).get("created_at") or 0.0)
        except (KeyError, OSError, TypeError, ValueError):
            created = 0.0
        return limits.deadline - now > qa_review_reserve_seconds(
            deadline=limits.deadline, created_at=created, observed_at=now
        )

    async def _continue_director(
        self,
        command: RoleRunCommand,
        feedback: str,
        *,
        scope: PermissionScope,
        limits: RunLimits,
        cancel: asyncio.Event,
    ) -> RoleRunResult:
        """Reopen the same task with its native history, advice and actual feedback."""
        self.store.continue_role(command.session_id, role="director", feedback=feedback)
        starts = [
            event
            for event in self.store.load_events(command.session_id)
            if event["kind"] == "role_started" and event["role"] == "director"
        ]
        return await self.run_role(
            replace(command, role="director", instruction=starts[-1]["payload"]["instruction"], workflow="direct"),
            scope=scope,
            limits=limits,
            cancel=cancel,
        )

    def _pending_review(self, session_id: str) -> dict[str, Any] | None:
        pending = None
        for event in self.store.load_events(session_id):
            if event["kind"] == "qa_review_started":
                pending = event
            elif event["kind"] == "qa_review_completed":
                pending = None
        return pending

    async def _review_qa(
        self,
        command: RoleRunCommand,
        *,
        scope: PermissionScope,
        limits: RunLimits,
        cancel: asyncio.Event,
        verifier: Any,
        extra_guidance: str = "",
        reuse_durable: bool = True,
    ) -> tuple[str, str]:
        """Consume only current-frame observed QA reports, independently bound by the host."""
        from polaris.cells.roles.runtime.internal.engineering_acceptance import (
            normalize_clause_findings,
            require_observed_clause_evidence,
        )
        from polaris.cells.roles.runtime.internal.engineering_roles import browser_review_gap, interpret_review_reports

        row = self.store.load_run(command.session_id, workspace=self.workspace)
        self._revalidated_scope(row)
        binding = await _observe_in_io(partial(verifier.review_binding, command.session_id))
        from polaris.kernelone.tool_execution.tool_spec_registry import ToolSpecRegistry

        browser_allowed = scope.browser is not None and "browser_observe" in {
            ToolSpecRegistry.get_canonical(name) for name in scope.enabled_tools
        }
        web_entry = find_web_entry(self.workspace) if browser_allowed else None
        # 把吞噬兽的"判别性检查"当成 QA 的工作单：它已经能产出
        # open_question + discriminating_check + 证据引用（实调 22KB 历史 → 2.8KB
        # 建议）。QA 的成本 90% 花在自己找证据上（实测 36–53 轮、29–35 次
        # browser_observe，每次数十秒），照建议只做一件，别自己反复渲染。
        # 裁决意愿：QA 读完源码后仍可能回"正在读源码/初步探针"这种非裁决
        # （实测 L1-03：读了 4 个核心文件、host 检查全绿，两份报告仍是占位）。
        # 读够了就必须裁 —— 把"探索够了"变成宿主的硬信号。
        source_reads = sum(
            1
            for event in self.store.load_events(command.session_id)
            if event["role"] == "qa"
            and event["kind"] == "tool_started"
            and event["payload"].get("tool") in {"read_file", "repo_rg", "repo_tree"}
        )
        decision_deadline = ""
        if source_reads >= 4 and row["verification"] == "passed":
            decision_deadline = (
                f"【必须现在裁决】你已经读过 {source_reads} 次源码/仓库，宿主检查也全绿 —— 这足以裁定。"
                "现在立即交 report_review，逐条给 status（pass/fail/unknown）："
                "能判的判 pass/fail（pass 要写你读过的文件与行或真实 call_id），"
                "判不了的标 unknown 并写明还缺什么观察。"
                "禁止再回「正在读源码」「初步探针」「placeholder」「interim」「provisional」"
                "「reconnaissance」「not the final ruling」等任何进度性文字 —— "
                "它们一律算非裁决，会被退回重问，且不会改变结论。\n\n"
            )
        advice_block = ""
        for event in reversed(self.store.load_events(command.session_id)):
            if event["kind"] != "epoch_card_completed":
                continue
            probe = event["payload"].get("exploration")
            if isinstance(probe, dict) and probe.get("discriminating_check"):
                advice_block = (
                    "未经验证的建议（吞噬兽，可能已过时 —— 用之前必须自己核对）:\n"
                    f"  开放问题: {probe.get('open_question')}\n"
                    f"  建议只做这一项判别性检查: {probe.get('discriminating_check')}\n"
                    "  证据引用: " + ", ".join(str(ref) for ref in (probe.get("evidence_refs") or [])) + "\n"
                    "未被这条建议覆盖的条款，才需要你自己再找证据。\n\n"
                )
                break
        instruction = (
            "Original user goal:\n"
            + row["instruction"]
            # 裁决要求必须前置：放在末尾会被条款表、建议与成本控制稀释，
            # 实测 L4-34 读够 60 次仍交 "placeholder"（= 未裁决 → interrupted）。
            + (("\n\n" + decision_deadline) if decision_deadline else "")
            + "\n\nCurrent actual required checks (these do not establish semantic correctness):\n"
            + json.dumps(
                [
                    {"command": name, "result": check}
                    for name, check in zip(row["verification_commands"], row["checks"], strict=False)
                ],
                ensure_ascii=False,
            )
            + "\n\nAcceptance clauses (rule on EVERY clause with report_review clause_findings; each needs status pass|fail|unknown plus evidence (for pass: the exact call ID of a current check or an earlier successful QA observation)):\n"
            + json.dumps(extract_goal_clauses(row["instruction"]), ensure_ascii=False, indent=1)
            + "\n\nRead the current relevant implementation using native read tools. Check the original requirements, behavior and actual artifacts, including incomplete or hollow implementations. "
            "Then submit report_review with a justified decision: approved, feedback, major_findings when rejecting, and clause_findings. "
            "clause_findings is REQUIRED: exactly one entry per acceptance clause listed above, each with status pass|fail|unknown and evidence. "
            "A report is rejected if any clause is missing, and a fail entry requires approved=false. Do not treat Director text as evidence."
            + (("\n\n" + extra_guidance) if extra_guidance.strip() else "")
            + ("\n\n" + advice_block if advice_block else "")
            + "\n\n成本控制：先用源码与已有回执判条款；browser_observe 最多 3 次，"
            "只在'没有渲染就无法判'的条款上使用。缺的条款宿主会补成 unknown 并点名，"
            "你只对点名那几条负责。"
        )
        if web_entry is not None:
            instruction = (
                f"This is a browser-page candidate. Your FIRST action MUST be browser_observe(entry={web_entry!r}) "
                "to render it and inspect for runtime errors. Do NOT review source before rendering; a browser "
                "page's actual runtime behavior, not only its source, decides acceptance.\n\n"
            ) + instruction
        pending = self._pending_review(command.session_id)
        # 重问时必须开一个新帧：否则复用上一次的持久报告，只会拿到同一个 unknown。
        reusable = reuse_durable and pending is not None and pending["payload"].get("input_binding") == binding
        review_start_seq = (
            pending["seq"]
            if pending is not None and reusable
            else self.store.append_event(
                command.session_id, kind="qa_review_started", role="qa", payload={"input_binding": binding}
            )
        )
        events = self.store.load_events(command.session_id)
        starts = [
            event
            for event in events
            if event["kind"] == "role_started" and event["role"] == "qa" and event["seq"] > review_start_seq
        ]
        # 主判据保持原语义：只折叠**当前 QA 帧**的报告（冷恢复复用同一裁决）。
        durable_reports = [
            event
            for event in events
            if reusable
            and starts
            and event["seq"] > starts[-1]["seq"]
            and event["kind"] == "tool_observed"
            and event["role"] == "qa"
            and event["payload"].get("tool") == "report_review"
            and event["payload"].get("ok") is True
            and not event["payload"].get("interrupted")
        ]
        if durable_reports and interpret_review_reports([e["payload"] for e in durable_reports])[0] == "unknown":
            # 回退：当前帧退化成占位（unknown）时，若**候选 revision 未变**，
            # 采信较早帧已经作出的实质裁决。实测 L1-03/05/10：QA 先交
            # 14 pass + 2 fail，后续帧变成 "Review in progress"，终态只取
            # 最后一帧 → 整轮 unknown。候选变了就不继承（旧裁决本就不适用）。
            current_revision = None
            try:
                current_revision = (binding or {}).get("workspace_revision")
            except AttributeError:
                current_revision = None
            _history = [
                event["payload"]
                for event in events
                if event["seq"] <= (starts[-1]["seq"] if starts else 0)
                and event["kind"] == "tool_observed"
                and event["role"] == "qa"
                and event["payload"].get("tool") == "report_review"
                and event["payload"].get("ok") is True
                and not event["payload"].get("interrupted")
                and (current_revision is None or event["payload"].get("workspace_revision") in {None, current_revision})
            ]
            if _history:
                _verdict, _feedback, _index = interpret_review_reports(_history)
                if _verdict != "unknown":
                    durable_reports = [_history[_index]] if _index is not None else _history[-1:]
        if durable_reports:
            _verdict, feedback, _index = interpret_review_reports([event["payload"] for event in durable_reports])
            result = RoleRunResult(command.session_id, "qa", feedback, "completed", "not_run", ())
            self.store.append_event(
                command.session_id,
                kind="role_finished",
                role="qa",
                payload={
                    "frame_seq": starts[-1]["seq"],
                    "status": "completed",
                    "text": result.text,
                    "continuation_basis": "durable_native_report",
                },
            )
        else:
            result = await self._run_isolated_qa(
                replace(command, role="qa", instruction=instruction, workflow="direct", required_checks=()),
                scope=scope,
                limits=limits,
                cancel=cancel,
            )
        events = self.store.load_events(command.session_id)
        frame = next(
            (
                event
                for event in reversed(events)
                if event["kind"] == "role_started" and event["role"] == "qa" and event["seq"] > review_start_seq
            ),
            None,
        )
        reports = [
            event
            for event in events
            if event["kind"] == "tool_observed"
            and event["role"] == "qa"
            and frame is not None
            and event["seq"] > frame["seq"]
            and event["payload"].get("tool") == "report_review"
            and event["payload"].get("ok") is True
            and not event["payload"].get("interrupted")
        ]
        verdict, feedback = "unknown", result.text
        report = None
        try:
            self._revalidated_scope(row)
            if (
                result.status == "completed"
                and reports
                and binding == await _observe_in_io(partial(verifier.review_binding, command.session_id))
                and await _observe_in_io(partial(verifier.current_verification, command.session_id)) == "passed"
            ):
                verdict, feedback, selected = interpret_review_reports([event["payload"] for event in reports])
                report = reports[selected] if selected is not None else None
                if verdict == "approved" and frame is not None:
                    from polaris.cells.roles.runtime.internal.engineering_roles import qa_execution_authorized

                    bound = next(
                        (
                            event
                            for event in reversed(events)
                            if event["kind"] == "role_execution_bound"
                            and event["role"] == "qa"
                            and event["payload"].get("frame_seq") == frame["seq"]
                        ),
                        None,
                    )
                    if bound is None or not qa_execution_authorized(bound["payload"]):
                        verdict, feedback = "unknown", "QA approval requires the current read-only execution binding."
                if verdict == "approved" and report is not None and frame is not None:
                    require_observed_clause_evidence(
                        normalize_clause_findings(json.loads(report["payload"]["content"]).get("clause_findings")),
                        events=events,
                        checks=row["checks"],
                        frame_seq=frame["seq"],
                        report_turn_seq=report["payload"]["turn_seq"],
                        goal_clauses=extract_goal_clauses(str(row.get("instruction") or "")),
                    )
                    if web_entry is not None:
                        gap = browser_review_gap(
                            events,
                            frame_seq=frame["seq"],
                            report_turn_seq=report["payload"]["turn_seq"],
                            entry=web_entry,
                        )
                        if gap:
                            verdict, feedback = "unknown", gap
                    if verdict == "approved":
                        self._require_visual_input(
                            command.session_id,
                            role="qa",
                            scope=scope,
                            current_binding=lambda: verifier.review_binding(command.session_id),
                            frame_seq=frame["seq"],
                            turn_seq=report["payload"]["turn_seq"],
                        )
        except (ValueError, OSError, RuntimeError, PathSecurityError) as error:
            verdict = "unknown"
            feedback = f"Current QA evidence cannot establish acceptance: {error}"
        self.store.append_event(
            command.session_id,
            kind="qa_review_completed",
            role="qa",
            payload={
                "verdict": verdict,
                "feedback": feedback,
                "frame_seq": frame["seq"] if frame is not None else None,
                "report_call_id": report["payload"]["call_id"] if report is not None else None,
                "report_turn_seq": report["payload"]["turn_seq"] if report is not None else None,
                "report_event_seq": report["seq"] if report is not None else None,
                "input_binding": binding,
            },
        )
        return verdict, feedback

    async def _watch_run_liveness(self, session_id: str) -> None:
        """Fail closed when a running owner stops producing events.

        A workspace on WSL2 9p/drvfs can leave a thread in uninterruptible
        IO. The watchdog records that breach and signals cancellation, but it
        does not join the waiter and does not try to interrupt it. Joining
        that waiter is what previously pinned the control plane.
        """

        timeout_s = float(os.environ.get("KERNELONE_RUN_STALL_TIMEOUT_S", "900"))
        poll_s = float(os.environ.get("KERNELONE_RUN_STALL_POLL_S", "30"))
        cancel_wait_s = float(os.environ.get("KERNELONE_RUN_STALL_CANCEL_WAIT_S", "5"))
        while True:
            await asyncio.sleep(poll_s)
            task = self._tasks.get(session_id)
            if task is None or task.done():
                return
            progress = self._progress_at.get(session_id)
            if progress is None:
                progress = await self._bounded_store_progress(session_id, cancel_wait_s)
            if progress is None:
                self._host_stall(
                    {
                        "session_id": session_id,
                        "workspace": str(self.workspace),
                        "breach": "workspace_journal_unreadable",
                        "hypothesis_breached": True,
                        "workspace_journal": "uninterruptible",
                        "interruption_attempted": False,
                    }
                )
                return
            idle = time.time() - progress
            if idle < timeout_s:
                continue
            logger.warning(
                "engineering run %s 卡死：%.0fs 无新事件，fail-closed（疑似 IO 阻塞）",
                session_id,
                idle,
            )
            from polaris.cells.roles.runtime.internal.engineering_filesystem_capability import (
                stall_breach_payload,
            )

            capability = self._filesystem_capability.get(session_id)
            role = self._run_roles.get(session_id) or "director"
            breach = stall_breach_payload(idle_seconds=idle, timeout_seconds=timeout_s, capability=capability)
            self._host_stall(
                {
                    **breach,
                    "session_id": session_id,
                    "workspace": str(self.workspace),
                    "phase": "detected",
                    "interruption_attempted": False,
                }
            )
            cancel_event = self._cancellations.get(session_id)
            if cancel_event is not None:
                cancel_event.set()
            owner_yielded = await self._owner_yielded(task, cancel_wait_s)
            observation = {
                "waiter_state": "yielded" if owner_yielded else "uninterruptible",
                "interruption_attempted": False,
                "owner_yielded": owner_yielded,
                "cancel_signaled": cancel_event is not None,
            }
            recorded = await self._bounded_store_stall(
                session_id, role, breach, observation, owner_yielded, cancel_wait_s
            )
            self._host_stall(
                {
                    **breach,
                    **observation,
                    "session_id": session_id,
                    "workspace": str(self.workspace),
                    "phase": "waiter",
                    "workspace_journal": "recorded" if recorded else "uninterruptible",
                }
            )
            if not owner_yielded or not recorded:
                return
            await self.cancel(session_id, workspace=self.workspace)
            if os.environ.get("KERNELONE_RUN_AUTO_RESUME", "0").strip().lower() in {"1", "true", "on"}:
                try:
                    await asyncio.sleep(float(os.environ.get("KERNELONE_RUN_AUTO_RESUME_DELAY_S", "5")))
                    await self.resume(session_id, workspace=self.workspace)
                except Exception as exc:  # noqa: BLE001 - 续跑失败保持 fail-closed
                    logger.warning("engineering run %s 自动续跑失败：%s", session_id, exc)
            return


    def _host_stall(self, record: dict[str, Any]) -> None:
        from polaris.cells.roles.runtime.internal.engineering_filesystem_capability import record_host_stall

        try:
            record_host_stall(record)
        except OSError as exc:
            logger.warning("host stall journal unavailable: %s", exc)

    async def _bounded_store_progress(self, session_id: str, wait_seconds: float) -> float | None:
        def read() -> float | None:
            events = self.store.load_events(session_id)
            if not events:
                return None
            return max(float(event["created_at"]) for event in events)

        worker = asyncio.create_task(asyncio.to_thread(read))
        try:
            return await asyncio.wait_for(asyncio.shield(worker), timeout=wait_seconds)
        except TimeoutError:
            return None

    async def _bounded_store_stall(
        self,
        session_id: str,
        role: str,
        breach: dict[str, Any],
        observation: dict[str, Any],
        owner_yielded: bool,
        wait_seconds: float,
    ) -> bool:
        def write() -> None:
            self.store.append_event(session_id, kind="run_stalled", role=role, payload=breach)
            self.store.append_event(session_id, kind="stall_waiter_observed", role=role, payload=observation)
            if not owner_yielded:
                self.store.update_run(
                    session_id,
                    status="interrupted",
                    verification="unknown",
                    text="Run stalled. The physical waiter did not yield. Interruption was not attempted.",
                )

        worker = asyncio.create_task(asyncio.to_thread(write))
        try:
            await asyncio.wait_for(asyncio.shield(worker), timeout=wait_seconds)
        except TimeoutError:
            return False
        return True

    async def _owner_yielded(self, task: asyncio.Task[RoleRunResult], wait_seconds: float) -> bool:
        """Return whether the owner stopped. Never cancel or kill the waiter."""
        if task.done():
            return True
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=wait_seconds)
        except TimeoutError:
            return False
        return task.done()

    def _current_profile_id(self, scope: PermissionScope) -> str | None:
        resolver = self._permission_resolver
        if resolver is None:
            return None
        for profile_id in ("workspace", "worker-only"):
            try:
                if resolver({"permission_profile_id": profile_id}) == scope:
                    return profile_id
            except (OSError, ValueError, RuntimeError, PermissionError):
                continue
        return None

    def _revalidated_scope(self, row: dict[str, Any]) -> PermissionScope:
        """Re-admit saved grants against current host policy; never infer authority."""
        if self._permission_resolver is None:
            raise PermissionError("saved execution requires current permission policy")
        self._saved_outputs(row)
        original_scope = self._scope(row)
        current_scope = self._permission_resolver(row)
        from polaris.kernelone.process import resolve_toolchain_bin_dirs

        saved_bins = resolve_toolchain_bin_dirs(
            original_scope.toolchain_bin_dirs,
            workspace=self.workspace,
            read_roots=original_scope.read_roots,
            write_roots=original_scope.write_roots,
        )
        if saved_bins != original_scope.toolchain_bin_dirs:
            raise PermissionError("saved toolchain directories changed canonical identity")
        current_scope = replace(
            current_scope,
            toolchain_bin_dirs=resolve_toolchain_bin_dirs(
                current_scope.toolchain_bin_dirs,
                workspace=self.workspace,
                read_roots=current_scope.read_roots,
                write_roots=current_scope.write_roots,
            ),
        )
        if not self._scope_within(original_scope, current_scope) or original_scope.browser != current_scope.browser:
            raise PermissionError("saved scope exceeds current permission policy")
        return original_scope

    def _uncommitted_final_checks(self, session_id: str) -> tuple[ToolObservation, ...] | None:
        """Retain actual final checks when their acceptance transaction did not commit.

        The explicit verification turn owns these durable observations. Ordinary
        Director commands and earlier completed attempts are not final checks.
        No command is repeated and no current-input acceptance binding is inferred.
        """
        events = self.store.load_events(session_id)
        attempts = [event for event in events if event["kind"] == "verification_started"]
        if not attempts:
            return None
        attempt = attempts[-1]
        later = [event for event in events if event["seq"] > attempt["seq"]]
        if any(event["kind"] in {"verification_completed", "role_started"} for event in later):
            return None
        checks = []
        for event in later:
            payload = event["payload"]
            if (
                event["kind"] == "tool_observed"
                and payload.get("turn_seq") == attempt["seq"]
                and payload.get("tool") == "execute_command"
            ):
                checks.append(
                    ToolObservation(
                        payload["call_id"],
                        payload["tool"],
                        payload["ok"],
                        payload["content"],
                        payload["exit_code"],
                        payload["interrupted"],
                        timed_out=payload.get("timed_out", False),
                    )
                )
        return tuple(checks)

    async def _drive(
        self,
        command: RoleRunCommand,
        *,
        scope: PermissionScope,
        limits: RunLimits,
        cancel: asyncio.Event,
        lock: AbstractContextManager[None],
        collaborative: bool = False,
    ) -> RoleRunResult:
        release_allowed = True
        drain_error: ProcessTreeDrainError | None = None
        drain_reporting_error: str | None = None
        try:
            self._reconcile_context_references()
            bindings = self._work_worker_bindings(command.session_id, command.role)
            client = (
                self._client if self._client is not None and bindings is None and command.role != "qa"
                else self._role_native_client(command, limits, bindings)
            )
            token = self._owner.set((command, scope, limits, cancel, client))
            try:
                saved = self.store.load_run(command.session_id, workspace=self.workspace)
                pending_review = self._pending_review(command.session_id)
                resume_review = False
                if saved["require_qa"] and pending_review is not None:
                    verifier = self._verification(scope, limits, cancel, output_roots=self._saved_outputs(saved))
                    resume_review = (
                        pending_review["payload"].get("input_binding")
                        == await _observe_in_io(partial(verifier.review_binding, command.session_id))
                        and await _observe_in_io(partial(verifier.current_verification, command.session_id)) == "passed"
                    )
                    if not resume_review:
                        self.store.append_event(
                            command.session_id,
                            kind="qa_review_completed",
                            role="qa",
                            payload={
                                "verdict": "unknown",
                                "feedback": "Saved QA inputs changed before review closure; historical observations cannot accept the current candidate.",
                                "input_binding": pending_review["payload"].get("input_binding"),
                                "report_call_id": None,
                            },
                        )
                        frames = [
                            event
                            for event in self.store.load_events(command.session_id)
                            if event["kind"] == "role_started" and event["role"] == "qa"
                        ]
                        if frames:
                            self.store.append_event(
                                command.session_id,
                                kind="role_finished",
                                role="qa",
                                payload={
                                    "frame_seq": frames[-1]["seq"],
                                    "status": "interrupted",
                                    "text": "Saved QA inputs changed.",
                                },
                            )
                        self.store.continue_role(
                            command.session_id,
                            role="director",
                            feedback="Current workspace or verification inputs changed after a saved QA attempt. Continue the same goal from committed observations, inspect current files, and revalidate; old QA reports do not apply.",
                        )
                if collaborative and command.workflow == "collaborative":
                    # 必须先于 resume_review：否则带 pending QA 的 collaborative run
                    # 恢复时会直接返回 saved，PM/CE 协作被静默跳过（违背 once 契约）。
                    result = await self.run_collaborative(command.instruction, session_id=command.session_id)
                elif resume_review:
                    result = RoleRunResult(
                        command.session_id,
                        "director",
                        saved["text"],
                        "completed",
                        saved["verification"],
                        tuple(ToolObservation(**check) for check in saved["checks"]),
                    )
                else:
                    result = await self.run_role(command, scope=scope, limits=limits, cancel=cancel)
                result = await self._verify_director(command, result, scope=scope, limits=limits, cancel=cancel)
            finally:
                self._owner.reset(token)
        except asyncio.CancelledError:
            pending = self.store.pending_tool_calls(command.session_id)
            result = RoleRunResult(
                command.session_id,
                command.role,
                "Run cancelled; committed observations retained.",
                "cancelled",
                "unknown" if pending else "not_run",
                (),
            )
        except ProcessTreeDrainError as exc:
            drain_error = exc
            release_allowed = False
            self._retained_locks[command.session_id] = lock
            result = RoleRunResult(command.session_id, command.role, str(exc), "interrupted", "unknown", ())
            try:
                # Record physical uncertainty before generic terminal reporting.
                # Its final projection below may retry this idempotent fact;
                # persistent journal failure still raises the original drain error.
                self.store.update_run(command.session_id, status="interrupted", verification="unknown")
            except Exception as journal_error:  # noqa: BLE001 - retain original physical failure and report journal error.
                drain_reporting_error = f"{type(journal_error).__name__}: {journal_error}"
        except Exception as exc:  # noqa: BLE001 - persist the public execution boundary without replaying effects.
            pending = self.store.pending_tool_calls(command.session_id)
            actual_checks = self._uncommitted_final_checks(command.session_id)
            result = RoleRunResult(
                command.session_id,
                command.role,
                f"{type(exc).__name__}: {exc}",
                "interrupted" if pending else "failed",
                "unknown" if pending or actual_checks is not None else "not_run",
                actual_checks or (),
            )
        try:
            if result.status != "completed":
                current = self.store.load_run(command.session_id, workspace=self.workspace)
                if current["verification"] != "not_run":
                    # Native verification can finish inside the role before a
                    # cancellation/provider error ends that role. Keep its real
                    # durable facts; the role reply does not own check results.
                    result = replace(
                        result,
                        verification=current["verification"],
                        checks=tuple(ToolObservation(**check) for check in current["checks"]),
                    )
            self.store.update_run(
                command.session_id,
                status=result.status,
                text=result.text,
                verification=result.verification,
                checks=result.checks,
            )
            try:
                from polaris.cells.roles.runtime.internal.engineering_effect_report import build_effect_report

                final_run = self.store.load_run(command.session_id, workspace=self.workspace)
                report = build_effect_report(final_run, self.store.load_events(command.session_id))
                report["role_status"] = result.status
                report["role_verification"] = result.verification
                from urllib.parse import quote

                from polaris.kernelone.fs import KernelFileSystem, get_default_adapter

                fs = KernelFileSystem(str(self.workspace), get_default_adapter())
                report_root = ".polaris/runtime/contextos/effect-reports"
                fs.workspace_mkdir(report_root, parents=True, exist_ok=True)
                fs.workspace_write_text(
                    f"{report_root}/{quote(command.session_id, safe='')}.json",
                    json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
            except (KeyError, OSError, ValueError) as error:
                logger.warning("Engineering effect report unavailable: %s", type(error).__name__)
            self.store.append_event(
                command.session_id,
                kind="run_ended",
                role=command.role,
                payload={
                    "status": result.status,
                    "verification": result.verification,
                    "release_allowed": release_allowed,
                    "drain_reporting_error": drain_reporting_error,
                },
            )
            return result
        except BaseException as journal_error:
            self._shutdown_error = journal_error
            if drain_error is not None:
                # Reporting cannot replace the unresolved physical failure.
                # The outer execution owner retains its workspace writer lock.
                raise drain_error from journal_error
            raise
        finally:
            if release_allowed:
                lock.__exit__(None, None, None)
            self._tasks.pop(command.session_id, None)
            watchdog = self._watchdogs.pop(command.session_id, None)
            if watchdog is not None:
                watchdog.cancel()
            self._cancellations.pop(command.session_id, None)

    @staticmethod
    def _command(row: dict[str, Any]) -> RoleRunCommand:
        return RoleRunCommand(
            row["session_id"],
            row["role"],
            row["instruction"],
            Path(row["workspace"]),
            workflow=row["workflow"],
            required_checks=tuple(row["required_checks"]),
            research=row.get("research"),
        )

    @staticmethod
    def _scope(row: dict[str, Any]) -> PermissionScope:
        scope = row["scope"]
        browser = scope.get("browser")
        if browser is not None:
            try:
                browser = BrowserObservationConfig(**{**browser, "python_paths": tuple(browser["python_paths"])})
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError("saved browser configuration is invalid") from error
        reads = tuple(Path(root) for root in scope["read_roots"])
        writes = tuple(Path(root) for root in scope["write_roots"])
        fixtures = scope.get("verification_fixture_sha256", {})
        if not isinstance(fixtures, dict):
            raise ValueError("saved verification fixture declarations must be a path-to-digest mapping")
        raw_bins = scope.get("toolchain_bin_dirs", ())
        if not isinstance(raw_bins, (list, tuple)):
            raise ValueError("saved toolchain directories must be an ordered path sequence")
        bins = []
        for value in raw_bins:
            if not isinstance(value, str) or not value or "\0" in value or ":" in value:
                raise ValueError("saved toolchain directory is invalid")
            path = Path(value)
            if not path.is_absolute() or str(path) != value or ".." in path.parts:
                raise ValueError("saved toolchain directory must be a canonical absolute path")
            # Decode the saved fact without following today's filesystem.
            # Recovery and every effect revalidate existence/mount authority.
            bins.append(path)
        return PermissionScope(
            reads,
            writes,
            frozenset(scope["enabled_tools"]),
            scope["network_allowed"],
            browser,
            toolchain_bin_dirs=tuple(bins),
            command_cache=scope.get("command_cache", "disabled"),
            verification_fixture_sha256=tuple(sorted(fixtures.items())),
        )

    @staticmethod
    def _limits(row: dict[str, Any]) -> RunLimits:
        limits = row["limits"]
        return RunLimits(limits["deadline"], limits["max_output_bytes"], limits["max_tool_output_bytes"])

    @staticmethod
    def _result(row: dict[str, Any]) -> RoleRunResult:
        return RoleRunResult(
            row["session_id"],
            row["role"],
            row["text"],
            row["status"],
            row["verification"],
            tuple(ToolObservation(**item) for item in row["checks"]),
        )

    @staticmethod
    def _scope_within(saved: PermissionScope, current: PermissionScope) -> bool:
        from polaris.kernelone.tool_execution.tool_spec_registry import ToolSpecRegistry

        def roots_within(roots: tuple[Path, ...], ceiling: tuple[Path, ...]) -> bool:
            return all(any(root.resolve().is_relative_to(parent.resolve()) for parent in ceiling) for root in roots)

        # PATH priority is an ordered authority. Retain original bins only;
        # a new profile may add directories but cannot reorder/revoke saved ones.
        remaining = iter(current.toolchain_bin_dirs)
        toolchains_within = all(any(path == granted for granted in remaining) for path in saved.toolchain_bin_dirs)
        cache_rank = {"disabled": 0, "read_only": 1, "read_write": 2}
        return (
            toolchains_within
            and dict(saved.verification_fixture_sha256) == dict(current.verification_fixture_sha256)
            and cache_rank[saved.command_cache] <= cache_rank[current.command_cache]
            and {ToolSpecRegistry.get_canonical(name) for name in saved.enabled_tools}
            <= {ToolSpecRegistry.get_canonical(name) for name in current.enabled_tools}
            and (not saved.network_allowed or current.network_allowed)
            and roots_within(saved.read_roots, current.read_roots)
            and roots_within(saved.write_roots, current.write_roots)
            and (saved.browser is None or saved.browser == current.browser)
        )
