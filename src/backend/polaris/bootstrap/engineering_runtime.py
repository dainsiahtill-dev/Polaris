"""Host composition shared by HTTP and CLI engineering entry adapters.

The service owns runs. Settings owns current policy. This module only binds the
two and maps ordinary entry arguments; it has no task store or execution loop.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from polaris.bootstrap.config import Settings
from polaris.cells.roles.runtime.public.contracts.engineering_run import (
    BrowserObservationConfig,
    PermissionScope,
    RoleRunCommand,
    RunLimits,
)
from polaris.cells.roles.runtime.public.engineering_service import (
    EngineeringRunService,
    EngineeringSessionConflictError,
)
from polaris.kernelone.process import resolve_toolchain_bin_dirs


def _roots(workspace: Path, configured: tuple[str, ...], *, future_outputs: bool = False) -> tuple[Path, ...]:
    roots: list[Path] = []
    for raw in configured:
        if not raw.strip():
            raise ValueError("engineering profile roots must be non-empty directory paths")
        path = Path(raw).expanduser()
        if future_outputs:
            # The public service validates these exact host declarations. It
            # never creates them; Director must materialize them with tools.
            roots.append((workspace / path).absolute() if not path.is_absolute() else path.absolute())
            continue
        path = (workspace / path).resolve(strict=True) if not path.is_absolute() else path.resolve(strict=True)
        if not path.is_dir():
            raise ValueError(f"engineering profile root is not a directory: {path}")
        roots.append(path)
    return tuple(roots)


def resolve_engineering_profile(settings: Settings, workspace: Path, profile_id: str) -> PermissionScope:
    """Resolve only an exact currently configured host profile; preserve empties."""
    from polaris.kernelone.tool_execution.tool_spec_registry import ToolSpecRegistry

    profile = settings.server.engineering_permission_profiles.get(profile_id)
    if profile is None:
        raise PermissionError(f"engineering permission profile is unavailable: {profile_id}")
    advertised_browser = "browser_observe" in {ToolSpecRegistry.get_canonical(name) for name in profile.enabled_tools}
    browser = profile.browser
    if browser is None and advertised_browser:
        # The persisted settings pipeline can drop the nested server section, so a
        # host that explicitly advertised browser_observe must still resolve a
        # usable Chromium. Autodetection is gated on that explicit advertisement:
        # recovering a browser for a host that never asked for one would silently
        # re-grant a tool the host cleared, so an empty tool set stays empty.
        import os
        import shutil
        import sys

        executable = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
        if executable and os.environ.get("KERNELONE_ENGINEERING_BROWSER_AUTODETECT", "1").strip().lower() not in {
            "0",
            "false",
            "off",
        }:
            from polaris.bootstrap.config import EngineeringBrowserObservationConfig

            # Resolve the browser without widening the host's filesystem grant.
            # The helper interpreter locates its own packages through
            # python_paths; silently adding /opt, /usr/lib, /usr/share and
            # site-packages to read_roots would make the resolved scope differ
            # from the configured one and would persist into cold recovery.
            browser = EngineeringBrowserObservationConfig(
                executable=executable,
                python_executable=sys.executable,
                python_paths=(str(Path(__import__("site").getsitepackages()[0])),),
                require_visual_review=False,
                observation_mode="images",
            )
    supported = {
        "read_file",
        "read_command_result",
        "repo_tree",
        "repo_rg",
        "write_file",
        "edit_file",
        "execute_command",
        "consult_role",
        "report_review",
        "verify_project",
        "browser_observe",
    }
    tools = frozenset(ToolSpecRegistry.get_canonical(name) for name in profile.enabled_tools)
    if tools - supported:
        raise ValueError("engineering profile contains unsupported tools: " + ", ".join(sorted(tools - supported)))
    read_roots = _roots(workspace, profile.read_roots)
    write_roots = _roots(workspace, profile.write_roots)
    bins = resolve_toolchain_bin_dirs(
        profile.toolchain_bin_dirs, workspace=workspace, read_roots=read_roots, write_roots=write_roots
    )
    return PermissionScope(
        read_roots,
        write_roots,
        tools,
        profile.network_allowed,
        browser=BrowserObservationConfig(
            browser.executable,
            browser.python_executable,
            browser.python_paths,
            browser.require_visual_review,
            observation_mode=browser.observation_mode,
        )
        if browser is not None
        else None,
        toolchain_bin_dirs=bins,
        toolchain_env=tuple(sorted(profile.toolchain_env.items())),
        command_cache=profile.command_cache,
        verification_fixture_sha256=tuple(sorted(profile.verification_fixture_sha256.items())),
    )


def engineering_limits(settings: Settings) -> RunLimits:
    """Convert host duration once at admission; models cannot select limits."""
    server = settings.server
    deadline = time.time() + server.engineering_run_timeout_seconds if server.engineering_run_timeout_seconds else None
    return RunLimits(deadline, server.engineering_max_output_bytes, server.engineering_max_tool_output_bytes)


def _prepare_model_runtime(settings: Settings, workspace: Path) -> None:
    """Reuse existing global K1 binding/config owners without full legacy DI."""
    from polaris.infrastructure.llm.provider_bootstrap import inject_kernelone_provider_runtime
    from polaris.infrastructure.llm.providers.provider_registry import provider_manager
    from polaris.kernelone.llm.config_store import load_llm_config
    from polaris.kernelone.llm.providers.provider_injection import set_provider_manager_port

    inject_kernelone_provider_runtime()
    set_provider_manager_port(provider_manager)
    # Existing config_store/runtime_config choose KERNELONE_LLM_CONFIG or the
    # same global config. No workspace model map or role-readiness fanout.
    load_llm_config(str(workspace), str(workspace / ".polaris" / "runtime"), settings=settings)


def create_engineering_service(
    settings: Settings, *, current_settings: Callable[[], Settings] | None = None
) -> EngineeringRunService:
    """Create one process owner bound to the trusted workspace at construction."""
    workspace = Path(settings.workspace).expanduser().resolve(strict=True)
    _prepare_model_runtime(settings, workspace)
    from polaris.delivery.ws.engineering_events import publish_engineering_event

    capacity_root = os.environ.get("KERNELONE_ENGINEERING_SHARED_CAPACITY_ROOT")
    capacity_admission = None
    if capacity_root is not None:
        from polaris.cells.roles.runtime.public.engineering_service import EngineeringCapacityAdmission
        from polaris.infrastructure.db.adapters.sqlite_adapter import SqliteAdapter
        from polaris.infrastructure.messaging.nats.shared_capacity import CapacityJetStreamTransport

        capacity_admission = EngineeringCapacityAdmission.from_host(
            Path(capacity_root),
            sqlite_adapter=SqliteAdapter(),
            transport=CapacityJetStreamTransport() if settings.nats.enabled else None,
        )

    def current_profile(row: dict[str, Any]) -> PermissionScope:
        profile_id = row.get("permission_profile_id")
        if not isinstance(profile_id, str) or not profile_id:
            raise PermissionError("saved engineering run has no selected host permission profile")
        policy = current_settings() if current_settings is not None else settings
        return resolve_engineering_profile(policy, workspace, profile_id)

    return EngineeringRunService(
        workspace,
        capacity_admission=capacity_admission,
        permission_resolver=current_profile,
        writable_output_roots=_roots(
            workspace, settings.server.engineering_verification_output_roots, future_outputs=True
        ),
        require_qa=settings.server.engineering_require_qa,
        routing_record_file=settings.server.engineering_routing_record_file,
        routing_record_sha256=settings.server.engineering_routing_record_sha256,
        counterexample_refs=settings.server.engineering_counterexample_refs,
        retain_verified_candidate=settings.server.engineering_retain_verified_candidate,
        event_publisher=publish_engineering_event if settings.nats.enabled else None,
    )


def get_engineering_service(owner: Any, *, settings: Settings | None = None) -> EngineeringRunService:
    """Return the process/app owner; subsequent settings changes cannot rebind it."""
    service = getattr(owner, "engineering_run_service", None)
    if service is None:
        configured = settings if settings is not None else getattr(owner, "settings", None)
        if not isinstance(configured, Settings):
            raise RuntimeError("engineering host settings are unavailable")

        def current_settings() -> Settings:
            state = getattr(owner, "app_state", None)
            current = getattr(state, "settings", None) or getattr(owner, "settings", None)
            if not isinstance(current, Settings):
                raise PermissionError("current engineering host policy is unavailable")
            return current

        service = create_engineering_service(configured, current_settings=current_settings)
        owner.engineering_run_service = service
    if not isinstance(service, EngineeringRunService):
        raise RuntimeError("invalid engineering service owner")
    return service


def observe_engineering_run(service: EngineeringRunService, session_id: str, workspace: Path) -> dict[str, Any]:
    """Project saved facts and fresh checks; untouched roles stay not_called."""
    from polaris.delivery.ws.engineering_events import compact_engineering_payload

    row = service.snapshot(session_id, workspace=workspace)
    roles = dict.fromkeys(("pm", "chief_engineer", "director", "qa"), "not_called")
    active_roles: list[str] = []
    for event in row["role_events"]:
        role = event["role"]
        if role not in roles:
            continue
        if event["kind"] == "role_started":
            roles[role] = "running"
            if role not in active_roles:
                active_roles.append(role)
        elif event["kind"] == "role_finished":
            roles[role] = str(event["payload"].get("status", "unknown"))
            if role in active_roles:
                active_roles.remove(role)
    if row["status"] != "running":
        active_roles = []
        for role, status in roles.items():
            if status == "running":
                roles[role] = "unknown" if row["status"] == "completed" else str(row["status"])
    return {
        "session_id": row["session_id"],
        "run_id": row["session_id"],
        "engine_version": row["engine_version"],
        "workspace": row["workspace"],
        "workflow": row["workflow"],
        **({"research": row["research"]} if row.get("research") is not None else {}),
        "role": row["role"],
        "status": row["status"],
        "active_roles": active_roles,
        "roles": roles,
        "text": row["text"],
        "verification": row["verification"],
        "require_qa": row["require_qa"],
        "qa_verdict": row["qa_verdict"],
        "project_outcome": row["project_outcome"],
        "acceptance_basis": row["acceptance_basis"],
        "acceptance_dimensions": row.get("acceptance_dimensions"),
        "acceptance_fidelity_missing": row.get("acceptance_fidelity_missing"),
        "checks": row["checks"],
        "required_checks": row["required_checks"],
        "verification_commands": row["verification_commands"],
        "permission_profile_id": row.get("permission_profile_id"),
        "resource_url": f"/v2/engineering/runs/{session_id}",
        "last_seq": row["last_seq"],
        "events": [
            {**event, "payload": compact_engineering_payload(event["kind"], event["payload"])}
            for event in row["events"]
        ],
        "event_delivery_error": row["event_delivery_error"],
        "native_observation_error": row["native_observation_error"],
    }


async def start_engineering_run(
    service: EngineeringRunService,
    settings: Settings,
    *,
    instruction: str,
    workspace: str | Path,
    workflow: Literal["direct", "collaborative"] = "direct",
    role: Literal["pm", "chief_engineer", "director", "qa"] = "director",
    permission_profile_id: str | None = None,
    required_checks: tuple[str, ...] = (),
    research: dict[str, Any] | None = None,
    request_key: str | None = None,
) -> dict[str, Any]:
    """Map explicit user intent and host policy into the same service command."""
    bound = Path(workspace).expanduser().resolve()
    if bound != service.workspace:
        raise PermissionError("engineering service workspace mismatch")
    if role not in {"pm", "chief_engineer", "director", "qa"} or workflow not in {"direct", "collaborative"}:
        raise ValueError("unsupported engineering role or workflow")
    if workflow == "collaborative" and role != "director":
        raise ValueError("collaborative execution requires the director owner role")
    if not instruction.strip() or any(not check.strip() for check in required_checks):
        raise ValueError("instruction and supplied required checks must be non-empty")
    selected = (
        permission_profile_id
        if permission_profile_id is not None
        else settings.server.engineering_default_permission_profile_id
    )
    scope = resolve_engineering_profile(settings, service.workspace, selected)
    limits = engineering_limits(settings)
    if request_key is not None:
        existing = service.find_request(request_key, workspace=bound)
        if existing is not None:
            # Absolute admission time is not a new user command. Preserve the
            # original deadline while still comparing current scope and limits.
            limits = RunLimits(existing["limits"]["deadline"], limits.max_output_bytes, limits.max_tool_output_bytes)
    command = RoleRunCommand(uuid4().hex, role, instruction, bound, workflow, tuple(required_checks), research)
    session_id = await service.start(
        command, scope=scope, limits=limits, request_key=request_key, permission_profile_id=selected
    )
    return observe_engineering_run(service, session_id, bound)


def engineering_error_status(error: Exception) -> int:
    """Shared explicit error mapping for thin HTTP/chat entry adapters."""
    if isinstance(error, PermissionError):
        return 403
    if isinstance(error, KeyError):
        return 404
    if isinstance(error, (EngineeringSessionConflictError, BlockingIOError, RuntimeError)):
        return 409
    return 422
