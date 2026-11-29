"""Host grants reject before an engineering tool produces an effect."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from polaris.cells.roles.runtime.internal import engineering_tools as tools_module
from polaris.cells.roles.runtime.internal.engineering_tools import EngineeringTools
from polaris.cells.roles.runtime.public.contracts.engineering_run import PermissionScope, RunLimits
from polaris.kernelone.process import sandbox as sandbox_module


def _tools(workspace: Path, scope: PermissionScope) -> EngineeringTools:
    return EngineeringTools(workspace, scope, RunLimits(None, 64_000, 32_000), asyncio.Event())


def _refuse_process(*_args, **_kwargs):
    raise AssertionError("engineering command started before the grant was rejected")


@pytest.mark.asyncio
async def test_explicit_empty_permission_rejects_before_any_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tools_module, "run_process_tree_safe", _refuse_process)
    scope = PermissionScope((), (), frozenset(), False)
    tools = _tools(tmp_path, scope)
    target = tmp_path / "must-not-exist.txt"

    write = await tools.execute("empty-write", "write_file", {"file": "must-not-exist.txt", "content": "leaked"})
    command = await tools.execute("empty-command", "execute_command", {"command": "printf leaked > must-not-exist.txt"})

    assert not write.ok and "tool disabled" in write.content
    assert not command.ok and "tool disabled" in command.content
    assert not target.exists()
    assert not (tmp_path / ".polaris" / "runtime" / "run-output").exists()
    assert not (tmp_path / ".polaris" / "runtime" / "command-cache").exists()


@pytest.mark.asyncio
async def test_path_outside_authorized_root_is_rejected_before_it_changes_bytes(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    sibling = tmp_path / "secret" / "keep.txt"
    sibling.parent.mkdir()
    sibling.write_text("keep\n", encoding="utf-8")
    host = tmp_path.parent / f"{tmp_path.name}-host-leak.txt"
    host.write_text("host\n", encoding="utf-8")
    scope = PermissionScope((allowed,), (allowed,), frozenset({"read_file", "write_file"}), False)
    tools = _tools(tmp_path, scope)

    write = await tools.execute("outside-write", "write_file", {"file": "secret/keep.txt", "content": "changed\n"})
    escape = await tools.execute("escape-write", "write_file", {"file": f"../{host.name}", "content": "changed\n"})
    read = await tools.execute("outside-read", "read_file", {"file": "secret/keep.txt"})

    assert not write.ok and "outside permission scope" in write.content
    assert not escape.ok
    assert not read.ok and "outside permission scope" in read.content
    assert sibling.read_text(encoding="utf-8") == "keep\n"
    assert host.read_text(encoding="utf-8") == "host\n"
    host.unlink()


@pytest.mark.asyncio
async def test_non_isolatable_command_is_rejected_before_persistent_allocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tools_module, "run_process_tree_safe", _refuse_process)
    real_which = sandbox_module.shutil.which

    def hide_bubblewrap(name: str, *args, **kwargs):
        if name == "bwrap":
            return None
        return real_which(name, *args, **kwargs)

    monkeypatch.setattr(sandbox_module.shutil, "which", hide_bubblewrap)
    scope = PermissionScope(
        (tmp_path,),
        (tmp_path,),
        frozenset({"execute_command"}),
        False,
        command_cache="read_write",
    )
    tools = _tools(tmp_path, scope)
    marker = tmp_path / "escaped.txt"

    observed = await tools.execute("no-sandbox", "execute_command", {"command": "printf leaked > escaped.txt"})

    assert not observed.ok and "WorkspaceSandboxUnavailableError" in observed.content
    assert not marker.exists()
    assert not tools.run_output_root.exists()
    assert not (tmp_path / ".polaris" / "runtime" / "command-cache").exists()


@pytest.mark.asyncio
async def test_command_write_root_outside_workspace_is_rejected_before_allocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tools_module, "run_process_tree_safe", _refuse_process)
    outside = tmp_path.parent
    host = outside / f"{tmp_path.name}-command-leak.txt"
    host.write_text("host\n", encoding="utf-8")
    scope = PermissionScope((tmp_path,), (tmp_path,), frozenset({"execute_command"}), False)
    tools = _tools(tmp_path, scope)

    observed = await tools.execute(
        "outside-root",
        "execute_command",
        {"command": "printf changed > leaked.txt"},
        extra_write_roots=(outside,),
    )

    assert not observed.ok and "sandbox" in observed.content
    assert not tools.run_output_root.exists()
    assert not (tmp_path / ".polaris" / "runtime" / "command-cache").exists()
    assert host.read_text(encoding="utf-8") == "host\n"
    assert not (outside / "leaked.txt").exists()
    host.unlink()
