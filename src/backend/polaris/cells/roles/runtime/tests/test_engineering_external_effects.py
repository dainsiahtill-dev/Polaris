"""Current run identity must account for external side effects before acceptance."""

from __future__ import annotations

from pathlib import Path

from polaris.cells.roles.runtime.internal.engineering_session import EngineeringSessionStore
from polaris.cells.roles.runtime.public.contracts.engineering_run import (
    PermissionScope,
    RoleRunCommand,
    RunLimits,
    ToolObservation,
)


def _open_run(store: EngineeringSessionStore, session_id: str) -> None:
    command = RoleRunCommand(
        session_id,
        "director",
        "Deliver the checked artifact.",
        store.workspace,
        required_checks=("run checks",),
    )
    store.create_run(
        command,
        scope=PermissionScope((store.workspace,), (store.workspace,), frozenset({"execute_command"}), False),
        limits=RunLimits(None, 10000, 2000),
        engine_version="engineering_v2",
        request_key="request-" + session_id,
        require_qa=False,
    )
    store.update_run(session_id, status="running")


def _close_run(store: EngineeringSessionStore, session_id: str) -> None:
    checks = [{"command": "run checks", "ok": True, "exit_code": 0}]
    store.append_event(
        session_id,
        kind="verification_started",
        role="director",
        payload={"input_binding": {"commands": ["run checks"]}},
    )
    store.append_event(
        session_id,
        kind="verification_completed",
        role="director",
        payload={
            "verification": "passed",
            "workspace_revision": 0,
            "input_binding": {"commands": ["run checks"]},
            "checks": checks,
        },
    )
    store.update_run(session_id, status="completed", verification="passed", checks=checks)


def test_unknown_external_effect_cannot_close_its_run_and_stays_readable(tmp_path: Path) -> None:
    store = EngineeringSessionStore(tmp_path)
    _open_run(store, "run-a")
    _open_run(store, "run-b")
    store.record_tool_dispatch(
        "run-a",
        turn_seq=1,
        call_id="mcp-1",
        tool="mcp__lab__disasm",
        arguments={"target": "bone"},
        role="director",
    )
    store.record_tool_observation(
        "run-a",
        turn_seq=1,
        observation=ToolObservation(
            "mcp-1",
            "mcp__lab__disasm",
            False,
            "ConnectionError: dropped\nexternal effect unknown: the MCP call may have reached the server before it failed.",
            None,
            False,
        ),
        role="director",
    )
    _close_run(store, "run-a")
    _close_run(store, "run-b")

    current = store.load_run("run-a", workspace=tmp_path)
    other = store.load_run("run-b", workspace=tmp_path)

    assert current["project_outcome"] == "unknown"
    assert current["acceptance_basis"] is None
    assert current["external_effects"] == [
        {
            "session_id": "run-a",
            "call_id": "mcp-1",
            "tool": "mcp__lab__disasm",
            "status": "unknown",
            "replayed": False,
        }
    ]
    assert other["project_outcome"] == "accepted"
    assert other["external_effects"] == []
    history = store.load_events("run-a", kinds=("tool_observed",))
    assert history[0]["payload"]["call_id"] == "mcp-1"


def test_unknown_command_effect_is_accounted_like_an_external_adapter(tmp_path: Path) -> None:
    store = EngineeringSessionStore(tmp_path)
    _open_run(store, "run-c")
    store.record_tool_dispatch(
        "run-c",
        turn_seq=1,
        call_id="cmd-1",
        tool="execute_command",
        arguments={"command": "installer --apply"},
        role="director",
    )
    store.record_tool_observation(
        "run-c",
        turn_seq=1,
        observation=ToolObservation(
            "cmd-1",
            "execute_command",
            False,
            "Command left the workspace boundary.\nexternal effect unknown: the process may have changed an external system.",
            None,
            False,
        ),
        role="director",
    )
    _close_run(store, "run-c")
    current = store.load_run("run-c", workspace=tmp_path)
    assert current["project_outcome"] == "unknown"
    assert current["acceptance_basis"] is None
    assert current["external_effects"] == [
        {
            "session_id": "run-c",
            "call_id": "cmd-1",
            "tool": "execute_command",
            "status": "unknown",
            "replayed": False,
        }
    ]
