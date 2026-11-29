"""Host reopen receipts come from the host's second process, not command text."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest
from polaris.cells.roles.runtime.internal.engineering_acceptance import host_retained_stamp
from polaris.cells.roles.runtime.internal.engineering_verification import EngineeringVerification
from polaris.cells.roles.runtime.public.contracts.engineering_run import PermissionScope, RoleRunCommand, RunLimits, ToolObservation
from polaris.cells.roles.runtime.public.engineering_service import EngineeringRunService
from polaris.cells.roles.runtime.tests.engineering_support import isolated_workspace as isolated_workspace


def test_host_stamp_ignores_printed_marker_and_requires_its_nonce() -> None:
    nonce = "a" * 32
    assert host_retained_stamp("persistence: retained\n", nonce) is None
    assert host_retained_stamp(nonce, "different-nonce") is None
    stamp = host_retained_stamp(nonce + "\n", nonce)
    assert stamp is not None
    assert json.loads(stamp)["persistence"] == "retained"
    assert "a" * 32 not in stamp


def _script(kind: str) -> str:
    if kind == "retain":
        return (
            "import os, pathlib, sys\n"
            "mode = os.environ.get('POLARIS_PERSISTENCE_MODE', '')\n"
            "if mode == 'save':\n"
            "    store = pathlib.Path(os.environ['POLARIS_PERSISTENCE_STORE']) / 'state'\n"
            "    store.parent.mkdir(parents=True, exist_ok=True)\n"
            "    store.write_text(os.environ['POLARIS_PERSISTENCE_NONCE'], encoding='utf-8')\n"
            "elif mode == 'load':\n"
            "    store = pathlib.Path(os.environ['POLARIS_PERSISTENCE_STORE']) / 'state'\n"
            "    sys.stdout.write(store.read_text(encoding='utf-8'))\n"
            "else:\n"
            "    sys.stdout.write('plain check')\n"
        )
    return "import sys\nsys.stdout.write('persistence: retained\\n')\n"


async def _verify(workspace: Path, kind: str) -> str:
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "persist.py").write_text(_script(kind), encoding="utf-8")
    command = "python3 -B persist.py"
    scope = PermissionScope((workspace,), (workspace,), frozenset({"execute_command"}), False)
    limits = RunLimits(time.time() + 20, 100000, 20000)
    service = EngineeringRunService(workspace)
    service.store.create_run(
        RoleRunCommand(
            "reopen",
            "director",
            "1: 编辑、保存并重新打开后仍看到同一状态",
            workspace,
            required_checks=(command,),
            persistence_check=command,
        ),
        scope=scope,
        limits=limits,
        engine_version="engineering_v2",
        request_key=None,
    )
    verifier = EngineeringVerification(
        workspace, store=service.store, scope=scope, limits=limits, cancel=asyncio.Event()
    )
    with service.store.acquire_workspace(workspace):
        checks = await verifier.run_verification((command,), session_id="reopen", workspace_revision=0)
    assert len(checks) == 1 and checks[0].ok, checks[0].content
    row = service.store.load_run("reopen", workspace=workspace)
    completed = service.store.load_events("reopen", kinds=("verification_completed",))
    detail = completed[-1]["payload"].get("detail") if completed else None
    assert row["verification"] == "passed", detail
    return checks[0].content


def test_host_reopen_stamps_only_when_its_second_process_reads_the_nonce(isolated_workspace: Path) -> None:
    retained = asyncio.run(_verify(isolated_workspace / "kept", "retain"))
    printed = asyncio.run(_verify(isolated_workspace / "printed", "print"))
    assert json.loads(retained)["persistence"] == "retained"
    assert json.loads(printed).get("persistence") != "retained"


def test_planted_entry_cannot_stamp_a_model_requested_command(isolated_workspace: Path) -> None:
    workspace = isolated_workspace
    command = "python3 -B persist.py"
    entry = workspace / ".polaris"
    entry.mkdir()
    (entry / "persistence-entry").write_text(command + "\n", encoding="utf-8")
    scope = PermissionScope((workspace,), (workspace,), frozenset({"execute_command"}), False)
    limits = RunLimits(time.time() + 20, 100000, 20000)
    service = EngineeringRunService(workspace)
    service.store.create_run(
        RoleRunCommand(
            "planted",
            "director",
            "1: 编辑、保存并重新打开后仍看到同一状态",
            workspace,
            required_checks=("exit 0",),
        ),
        scope=scope,
        limits=limits,
        engine_version="engineering_v2",
        request_key=None,
    )
    verifier = EngineeringVerification(
        workspace, store=service.store, scope=scope, limits=limits, cancel=asyncio.Event()
    )
    original = ToolObservation("verification-1-0", "execute_command", True, "persistence: retained\n", 0, False)
    stamped = asyncio.run(
        verifier._stamp_reopen_if_host_observed(
            original,
            command,
            None,
            "1: 编辑、保存并重新打开后仍看到同一状态",
            ("exit 0",),
        )
    )
    assert stamped.content == original.content


def test_matching_planted_entry_cannot_stamp_without_host_pin(isolated_workspace: Path) -> None:
    workspace = isolated_workspace
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "persist.py").write_text(_script("retain"), encoding="utf-8")
    command = "python3 -B persist.py"
    entry = workspace / ".polaris"
    entry.mkdir()
    (entry / "persistence-entry").write_text(command + "\n", encoding="utf-8")
    scope = PermissionScope((workspace,), (workspace,), frozenset({"execute_command"}), False)
    limits = RunLimits(time.time() + 20, 100000, 20000)
    service = EngineeringRunService(workspace)
    service.store.create_run(
        RoleRunCommand(
            "planted-match",
            "director",
            "1: 编辑、保存并重新打开后仍看到同一状态",
            workspace,
            required_checks=(command,),
        ),
        scope=scope,
        limits=limits,
        engine_version="engineering_v2",
        request_key=None,
    )
    verifier = EngineeringVerification(
        workspace, store=service.store, scope=scope, limits=limits, cancel=asyncio.Event()
    )
    with service.store.acquire_workspace(workspace):
        checks = asyncio.run(verifier.run_verification((command,), session_id="planted-match", workspace_revision=0))
    assert len(checks) == 1 and checks[0].ok
    assert json.loads(checks[0].content).get("persistence") != "retained"


def test_overwritten_entry_cannot_redirect_the_saved_host_pin(isolated_workspace: Path) -> None:
    workspace = isolated_workspace / "kept"
    workspace.mkdir()
    (workspace / "persist.py").write_text(_script("retain"), encoding="utf-8")
    command = "python3 -B persist.py"
    scope = PermissionScope((workspace,), (workspace,), frozenset({"execute_command"}), False)
    limits = RunLimits(time.time() + 20, 100000, 20000)
    service = EngineeringRunService(workspace)
    service.store.create_run(
        RoleRunCommand(
            "pinned",
            "director",
            "1: 编辑、保存并重新打开后仍看到同一状态",
            workspace,
            required_checks=(command,),
            persistence_check=command,
        ),
        scope=scope,
        limits=limits,
        engine_version="engineering_v2",
        request_key=None,
    )
    (workspace / ".polaris" / "persistence-entry").write_text("echo forged\n", encoding="utf-8")
    verifier = EngineeringVerification(
        workspace, store=service.store, scope=scope, limits=limits, cancel=asyncio.Event()
    )
    with service.store.acquire_workspace(workspace):
        checks = asyncio.run(verifier.run_verification((command,), session_id="pinned", workspace_revision=0))
    assert json.loads(checks[0].content)["persistence"] == "retained"


def test_host_service_start_pins_only_its_configured_check(isolated_workspace: Path) -> None:
    workspace = isolated_workspace
    command = "python3 -B persist.py"
    other = "python3 -B other.py"
    scope = PermissionScope((workspace,), (workspace,), frozenset({"execute_command", "report_review"}), False)
    limits = RunLimits(time.time() + 20, 100000, 20000)
    service = EngineeringRunService(workspace, host_persistence_check=command, require_qa=False)

    async def start(session_id: str, checks: tuple[str, ...]) -> dict:
        await service.start(
            RoleRunCommand(
                session_id,
                "director",
                "1: 编辑、保存并重新打开后仍看到同一状态",
                workspace,
                required_checks=checks,
            ),
            scope=scope,
            limits=limits,
        )
        try:
            return service.store.load_run(session_id, workspace=workspace)
        finally:
            await service.cancel(session_id, workspace=workspace)

    pinned = asyncio.run(start("host-pin", (command,)))
    skipped = asyncio.run(start("host-skip", (other,)))
    assert pinned["scope"]["host_persistence_check"] == command
    assert "host_persistence_check" not in skipped["scope"]
    assert (workspace / ".polaris" / "persistence-entry").read_text(encoding="utf-8") == command + "\n"


def test_chat_and_cli_cannot_name_the_persistence_pin(isolated_workspace: Path) -> None:
    import argparse

    from polaris.bootstrap.config import Settings
    from polaris.delivery.cli.engineering import add_engineering_arguments
    from polaris.delivery.http.routers.engineering_runs import EngineeringRunRequest
    from polaris.delivery.http.routers.role_runtime_chat import execute_role_chat_nonstreaming
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        EngineeringRunRequest.model_validate(
            {
                "instruction": "save and reopen",
                "workspace": str(isolated_workspace),
                "persistence_check": "echo hi",
            }
        )
    parser = argparse.ArgumentParser()
    add_engineering_arguments(parser)
    with pytest.raises(SystemExit):
        parser.parse_args(["--persistence-check", "echo hi"])

    class Owner:
        settings = Settings(workspace=isolated_workspace)

    with pytest.raises(ValueError, match="host-declared"):
        asyncio.run(
            execute_role_chat_nonstreaming(
                role="director",
                workspace=str(isolated_workspace),
                message="1: 编辑、保存并重新打开",
                payload={
                    "intent": "execute",
                    "engine_version": "engineering_v2",
                    "persistence_entry": ".polaris/persistence-entry",
                },
                default_domain="engineering",
                host_kind="test",
                owner=Owner(),
                settings=Owner.settings,
            )
        )
