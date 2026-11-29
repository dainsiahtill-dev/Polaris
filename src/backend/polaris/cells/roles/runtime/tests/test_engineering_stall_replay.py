"""Replay an uninterruptible waiter. This is not a kernel D-state."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path

import pytest
from polaris.cells.roles.runtime.public.contracts.engineering_run import PermissionScope, RoleRunCommand, RunLimits
from polaris.cells.roles.runtime.public.engineering_service import EngineeringRunService
from polaris.cells.roles.runtime.tests.engineering_support import isolated_workspace as isolated_workspace


def _scope(workspace: Path) -> PermissionScope:
    return PermissionScope((workspace,), (workspace,), frozenset(), False)


async def test_uninterruptible_waiter_is_recorded_without_being_joined(
    isolated_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KERNELONE_RUN_STALL_TIMEOUT_S", "-1")
    monkeypatch.setenv("KERNELONE_RUN_STALL_CANCEL_WAIT_S", "0.05")
    monkeypatch.setenv("KERNELONE_RUN_AUTO_RESUME", "0")
    journal = isolated_workspace / "host-journal"
    monkeypatch.setenv("KERNELONE_ENGINEERING_SHARED_CAPACITY_ROOT", str(journal))
    import polaris.cells.roles.runtime.public.engineering_service as service_module

    async def instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr(service_module.asyncio, "sleep", instant)
    service = EngineeringRunService(isolated_workspace, permission_resolver=lambda _row: _scope(isolated_workspace))
    command = RoleRunCommand("stall-replay", "director", "Read a file on an unbounded mount.", isolated_workspace)
    service.store.create_run(
        command, scope=_scope(isolated_workspace), limits=RunLimits(time.time() + 30, 1000, 1000), engine_version="engineering_v2", request_key=None
    )
    service.store.update_run(command.session_id, status="running", verification="unknown")
    service.store.append_event(
        command.session_id,
        kind="filesystem_capability_asserted",
        role="director",
        payload={"hypothesis_id": "workspace_io_bounded", "status": "unsupported", "io_timeout_enforced": "false", "fstype": "9p"},
    )
    release = threading.Event()
    entered = asyncio.Event()

    async def owner() -> None:
        entered.set()
        await asyncio.to_thread(release.wait)

    task = asyncio.create_task(owner())
    await entered.wait()
    service._tasks[command.session_id] = task
    service._cancellations[command.session_id] = asyncio.Event()
    try:
        await asyncio.wait_for(service._watch_run_liveness(command.session_id), timeout=1)
        events = service.store.load_events(command.session_id)
        observed = [event for event in events if event["kind"] == "stall_waiter_observed"]
        assert observed, [event["kind"] for event in events]
        payload = observed[-1]["payload"]
        assert payload["waiter_state"] == "uninterruptible"
        assert payload["interruption_attempted"] is False
        assert payload["owner_yielded"] is False
        stalled = [event for event in events if event["kind"] == "run_stalled"]
        assert stalled[-1]["payload"]["breach"] == "known_unbounded_io"
        assert stalled[-1]["payload"]["hypothesis_breached"] is True
        row = service.observe(command.session_id, workspace=isolated_workspace)
        assert row["status"] == "interrupted"
        assert row["verification"] == "unknown"
        assert not task.done()
        assert not release.is_set()
    finally:
        release.set()
        await asyncio.wait_for(task, timeout=2)


async def test_yielded_owner_is_not_recorded_as_uninterruptible(
    isolated_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KERNELONE_RUN_STALL_TIMEOUT_S", "-1")
    monkeypatch.setenv("KERNELONE_RUN_STALL_CANCEL_WAIT_S", "1")
    monkeypatch.setenv("KERNELONE_RUN_AUTO_RESUME", "0")
    journal = isolated_workspace / "host-journal"
    monkeypatch.setenv("KERNELONE_ENGINEERING_SHARED_CAPACITY_ROOT", str(journal))
    import polaris.cells.roles.runtime.public.engineering_service as service_module

    async def instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr(service_module.asyncio, "sleep", instant)
    service = EngineeringRunService(isolated_workspace, permission_resolver=lambda _row: _scope(isolated_workspace))
    command = RoleRunCommand("stall-yield", "director", "Stop when cancellation is signaled.", isolated_workspace)
    service.store.create_run(
        command,
        scope=_scope(isolated_workspace),
        limits=RunLimits(time.time() + 30, 1000, 1000),
        engine_version="engineering_v2",
        request_key=None,
    )
    service.store.update_run(command.session_id, status="running", verification="unknown")
    service.store.append_event(
        command.session_id,
        kind="run_started",
        role="director",
        payload={"engine_version": "engineering_v2"},
    )
    cancel = asyncio.Event()
    entered = asyncio.Event()

    async def owner() -> None:
        entered.set()
        await cancel.wait()

    task = asyncio.create_task(owner())
    service._tasks[command.session_id] = task
    service._cancellations[command.session_id] = cancel
    await entered.wait()
    await asyncio.wait_for(service._watch_run_liveness(command.session_id), timeout=1)
    observed = [event for event in service.store.load_events(command.session_id) if event["kind"] == "stall_waiter_observed"]
    assert observed[-1]["payload"] == {
        "waiter_state": "yielded",
        "interruption_attempted": False,
        "owner_yielded": True,
        "cancel_signaled": True,
    }
    assert task.done()


async def test_blocked_workspace_journal_is_recorded_on_the_host(
    isolated_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KERNELONE_RUN_STALL_TIMEOUT_S", "-1")
    monkeypatch.setenv("KERNELONE_RUN_STALL_CANCEL_WAIT_S", "0.05")
    monkeypatch.setenv("KERNELONE_RUN_AUTO_RESUME", "0")
    journal = isolated_workspace / "host-journal"
    monkeypatch.setenv("KERNELONE_ENGINEERING_SHARED_CAPACITY_ROOT", str(journal))
    import polaris.cells.roles.runtime.public.engineering_service as service_module

    async def instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr(service_module.asyncio, "sleep", instant)
    service = EngineeringRunService(isolated_workspace, permission_resolver=lambda _row: _scope(isolated_workspace))
    command = RoleRunCommand("stall-host", "director", "Workspace journal does not return.", isolated_workspace)
    service.store.create_run(
        command,
        scope=_scope(isolated_workspace),
        limits=RunLimits(time.time() + 30, 1000, 1000),
        engine_version="engineering_v2",
        request_key=None,
    )
    service.store.update_run(command.session_id, status="running", verification="unknown")
    service.store.append_event(
        command.session_id,
        kind="filesystem_capability_asserted",
        role="director",
        payload={"hypothesis_id": "workspace_io_bounded", "status": "unsupported", "io_timeout_enforced": "false", "fstype": "9p"},
    )
    blocked = threading.Event()

    def hang(*_args, **_kwargs):
        blocked.wait()
        return 0

    monkeypatch.setattr(service.store, "append_event", hang)
    monkeypatch.setattr(service.store, "update_run", hang)
    monkeypatch.setattr(service.store, "load_events", hang)
    release = threading.Event()
    entered = asyncio.Event()

    async def owner() -> None:
        entered.set()
        await asyncio.to_thread(release.wait)

    task = asyncio.create_task(owner())
    await entered.wait()
    service._tasks[command.session_id] = task
    service._cancellations[command.session_id] = asyncio.Event()
    try:
        await asyncio.wait_for(service._watch_run_liveness(command.session_id), timeout=1)
        lines = (journal / "stall-journal.jsonl").read_text(encoding="utf-8").splitlines()
        facts = [json.loads(line) for line in lines]
        assert any(item.get("breach") == "known_unbounded_io" and item.get("phase") == "detected" for item in facts)
        waiter = [item for item in facts if item.get("phase") == "waiter"]
        assert waiter[-1]["workspace_journal"] == "uninterruptible"
        assert waiter[-1]["interruption_attempted"] is False
        assert waiter[-1]["owner_yielded"] is False
        assert not task.done()
        assert not release.is_set()
    finally:
        blocked.set()
        release.set()
        await asyncio.wait_for(task, timeout=2)
