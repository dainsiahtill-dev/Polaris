"""Host composition shared by HTTP and CLI engineering entry adapters.

The service owns runs. Settings owns current policy. This module only binds the
two and maps ordinary entry arguments; it has no task store or execution loop.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import time
from contextlib import closing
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



_CAPACITY_ENV = "KERNELONE_ENGINEERING_SHARED_CAPACITY_ROOT"


def host_shared_capacity_root() -> Path:
    """Host ledger location. A project workspace is never the capacity authority."""
    raw = os.environ.get(_CAPACITY_ENV, "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    instance_home = os.environ.get("KERNELONE_INSTANCE_HOME", "").strip()
    base = Path(instance_home).expanduser() if instance_home else Path.home() / ".polaris" / "instances"
    return base.parent / "engineering-shared-capacity"


def _default_capacity_policy() -> dict[str, Any]:
    pools: dict[str, dict[str, Any]] = {}
    try:
        from polaris.kernelone.llm.runtime_config import get_provider_max_concurrency, get_runtime_config_manager

        config = get_runtime_config_manager()._load_config()
        providers = config.get("providers")
        names: list[str] = []
        if isinstance(providers, dict):
            names = [str(name).strip() for name in providers]
        elif isinstance(providers, list):
            for item in providers:
                if isinstance(item, dict):
                    names.append(str(item.get("id") or item.get("provider_id") or "").strip())
        for name in names:
            if not name or not name.isprintable() or len(name) > 80:
                continue
            limit = int(get_provider_max_concurrency(name))
            if limit < 1:
                continue
            pools[name] = {"limit": limit, "source": "host:llm-config"}
    except (ImportError, OSError, RuntimeError, TypeError, ValueError):
        pools = {}
    if not pools:
        pools = {"engineering": {"limit": 1, "source": "host:no-provider-concurrency"}}
    return {"pools": pools}


_AUTO_CAPACITY_SOURCES = frozenset({"host:llm-config", "host:no-provider-concurrency"})


def _auto_capacity_policy(document: object) -> bool:
    if not isinstance(document, dict) or set(document) != {"pools"}:
        return False
    pools = document.get("pools")
    if not isinstance(pools, dict) or not pools:
        return False
    for spec in pools.values():
        if not isinstance(spec, dict) or set(spec) != {"limit", "source"}:
            return False
        if spec.get("source") not in _AUTO_CAPACITY_SOURCES or type(spec.get("limit")) is not int:
            return False
    return True


def _active_capacity_pools(root: Path) -> set[str] | None:
    database = root / "capacity.sqlite3"
    if not database.exists():
        return set()
    try:
        entry = database.lstat()
        if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
            return None
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            return {row[0] for row in db.execute("SELECT DISTINCT pool_id FROM leases WHERE state!='released'")}
    except (OSError, sqlite3.Error):
        return None


def _refresh_auto_capacity_policy(root: Path) -> None:
    """Follow current provider concurrency for an untouched host policy.

    This records a host allocation. It does not write an account remainder.
    """
    policy = root / "policy.json"
    try:
        entry = policy.lstat()
        if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1 or entry.st_uid != os.geteuid():
            return
        current = json.loads(policy.read_text(encoding="utf-8"))
        if not _auto_capacity_policy(current):
            return
        desired = _default_capacity_policy()
        retained = _active_capacity_pools(root)
        if retained is None:
            retained = set(current["pools"])
        for name, spec in current["pools"].items():
            if name in retained and name not in desired["pools"]:
                desired["pools"][name] = spec
        if desired == current:
            return
        temporary = policy.with_name("policy.json.refresh")
        if temporary.exists():
            temporary.unlink()
        descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(desired, ensure_ascii=False) + "\n")
        os.replace(temporary, policy)
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return


def open_host_shared_capacity(root: Path) -> Any:
    """Open the host ledger. An auto policy follows provider concurrency; caller slots are not used."""
    from polaris.infrastructure.db.adapters.sqlite_adapter import SqliteAdapter
    from polaris.kernelone.resource.shared_capacity import SharedCapacityStore

    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    root.chmod(0o700)
    policy = root / "policy.json"
    if not policy.exists():
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        try:
            descriptor = os.open(policy, flags, 0o600)
        except FileExistsError:
            descriptor = None
        if descriptor is not None:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(_default_capacity_policy(), ensure_ascii=False) + "\n")
    else:
        _refresh_auto_capacity_policy(root)
    adapter = SqliteAdapter()
    if not (root / "capacity.sqlite3").exists():
        return SharedCapacityStore.provision(root, sqlite_adapter=adapter)
    return SharedCapacityStore(root, sqlite_adapter=adapter)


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

    from polaris.cells.roles.runtime.public.engineering_service import EngineeringCapacityAdmission

    transport = None
    if settings.nats.enabled:
        from polaris.infrastructure.messaging.nats.shared_capacity import CapacityJetStreamTransport

        transport = CapacityJetStreamTransport()
    capacity_root = host_shared_capacity_root()
    capacity_admission = EngineeringCapacityAdmission(
        lambda: open_host_shared_capacity(capacity_root),
        transport=transport,
        refresh=lambda: _refresh_auto_capacity_policy(capacity_root),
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
        host_persistence_check=settings.server.engineering_persistence_check,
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
