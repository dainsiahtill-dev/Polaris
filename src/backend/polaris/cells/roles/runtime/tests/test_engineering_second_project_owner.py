"""A second project type adds materials only. Entry and recovery stay on one owner."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest
from polaris.cells.roles.runtime.public.contracts.engineering_run import PermissionScope, RoleRunCommand, RunLimits
from polaris.cells.roles.runtime.public.engineering_service import EngineeringRunService
from polaris.cells.roles.runtime.tests.engineering_support import (
    ScriptedProvider,
    scripted_provider as scripted_provider,
)


def _reply() -> dict[str, Any]:
    return {
        "choices": [{"message": {"role": "assistant", "content": "Inspected the repository."}, "finish_reason": "stop"}]
    }


async def _settled(service: EngineeringRunService, session_id: str, workspace: Path) -> dict[str, Any]:
    async with asyncio.timeout(20):
        while session_id in service._tasks:
            await asyncio.sleep(0.01)
    return service.observe(session_id, workspace=workspace)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "marker", "forbidden"),
    [
        ("reverse", "sample.idb", ("REA", "IDA")),
        ("web", "package.json", ("browser_observe",)),
    ],
)
async def test_second_project_type_keeps_one_owner_and_withholds_ungranted_adapters(
    tmp_path: Path,
    kind: str,
    marker: str,
    forbidden: tuple[str, ...],
    scripted_provider: ScriptedProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / kind
    workspace.mkdir()
    if marker.endswith(".json"):
        (workspace / marker).write_text("{}", encoding="utf-8")
    else:
        (workspace / marker).write_bytes(b"synthetic")
    scope = PermissionScope((workspace,), (), frozenset({"read_file"}), False)
    service = EngineeringRunService(
        workspace,
        client=scripted_provider.client("openai", workspace, monkeypatch),
        permission_resolver=lambda _row: scope,
    )
    assert type(service) is EngineeringRunService
    scripted_provider.enqueue_json(_reply())
    command = RoleRunCommand(f"second-{kind}", "director", "Inspect the repository and report facts.", workspace)
    await service.start(command, scope=scope, limits=RunLimits(time.time() + 60, 1_000_000, 64_000))
    observed = await _settled(service, command.session_id, workspace)
    assert observed["status"] == "completed", observed
    body = scripted_provider.requests[-1]["body"]
    assert {tool["function"]["name"] for tool in body["tools"]} == {"read_file"}
    text = json.dumps(body, ensure_ascii=False)
    for token in forbidden:
        assert token not in text
    assert "已装配的可用工具" not in text

    recovery = RoleRunCommand(f"recover-{kind}", "director", "Continue the same goal.", workspace)
    service.store.create_run(
        recovery,
        scope=scope,
        limits=RunLimits(time.time() + 60, 1_000_000, 64_000),
        engine_version=service.engine_version,
        request_key=None,
    )
    service.store.record_tool_dispatch(
        recovery.session_id,
        turn_seq=1,
        call_id="unknown-command",
        tool="execute_command",
        arguments={"command": "must-not-replay"},
        role="director",
    )
    service.store.update_run(recovery.session_id, status="interrupted", verification="unknown")
    with pytest.raises(RuntimeError, match="unknown"):
        await service.resume(recovery.session_id, workspace=workspace)
    row = service.observe(recovery.session_id, workspace=workspace)
    assert row["status"] == "interrupted" and row["verification"] == "unknown"
    assert service.store.pending_tool_calls(recovery.session_id)[0]["call_id"] == "unknown-command"
