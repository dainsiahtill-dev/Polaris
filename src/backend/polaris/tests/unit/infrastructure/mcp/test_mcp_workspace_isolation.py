"""Same-named MCP servers must not share a process across workspaces.

The counterexample stubs process startup. A shared client object is the
isolation failure; spawning a real server is not required to prove it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from polaris.cells.roles.runtime.internal.engineering_mcp_grant import host_mcp_kwargs
from polaris.infrastructure.mcp.client import McpClient, McpServerError
from polaris.infrastructure.mcp.engineering_bridge import _CLIENTS, _client_for, engineering_mcp_kwargs


def _config(*, cwd: str, env: dict[str, str] | None = None) -> dict[str, object]:
    return {
        "name": "rea",
        "command": ["echo", "mcp"],
        "url": None,
        "cwd": cwd,
        "env": env or {},
        "timeout": 60.0,
    }


@pytest.fixture
def no_mcp_process(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse_start(self: McpClient) -> None:
        raise AssertionError("MCP process started")

    monkeypatch.setattr(McpClient, "_ensure_process", refuse_start)
    monkeypatch.setattr(McpClient, "initialize", lambda self: {})
    monkeypatch.setattr(
        McpClient,
        "list_tools",
        lambda self, refresh=False: [{"name": "disasm", "description": "disassemble", "inputSchema": {}}],
    )
    monkeypatch.setattr(McpClient, "call_tool", lambda self, name, arguments=None: [{"client": id(self)}])
    _CLIENTS.clear()
    yield
    _CLIENTS.clear()


def test_same_name_and_config_do_not_share_a_client_across_workspaces(no_mcp_process: None) -> None:
    config = _config(cwd="/opt/rea")
    first = _client_for(config, workspace="/work/alpha")
    second = _client_for(config, workspace="/work/beta")
    again = _client_for(config, workspace="/work/alpha")
    assert first is not second
    assert again is first


def test_same_workspace_does_not_reuse_a_client_when_cwd_or_env_changes(no_mcp_process: None) -> None:
    workspace = "/work/alpha"
    original = _client_for(_config(cwd="/opt/rea", env={"ROOT": "a"}), workspace=workspace)
    other_cwd = _client_for(_config(cwd="/opt/other", env={"ROOT": "a"}), workspace=workspace)
    other_env = _client_for(_config(cwd="/opt/rea", env={"ROOT": "b"}), workspace=workspace)
    assert original is not other_cwd
    assert original is not other_env


def test_listing_and_calling_start_one_client_per_workspace(
    no_mcp_process: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[McpClient] = []
    original_init = McpClient.__init__

    def counting_init(self: McpClient, *args: object, **kwargs: object) -> None:
        created.append(self)
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(McpClient, "__init__", counting_init)
    monkeypatch.setenv(
        "KERNELONE_MCP_SERVERS",
        json.dumps([{"name": "rea", "command": ["echo", "mcp"], "cwd": "/opt/rea", "category": "rea"}]),
    )
    alpha = engineering_mcp_kwargs(task_text="reverse the binary", workspace="/work/alpha")
    import asyncio

    asyncio.run(alpha["mcp_call"]("rea", "disasm", {}))
    asyncio.run(alpha["mcp_call"]("rea", "disasm", {}))
    assert len(created) == 1
    engineering_mcp_kwargs(task_text="reverse the binary", workspace="/work/beta")
    assert len(created) == 2


def test_configured_category_reaches_the_granted_request(
    no_mcp_process: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "KERNELONE_MCP_SERVERS",
        json.dumps([{"name": "rea", "command": ["echo", "mcp"], "category": "rea"}]),
    )
    selected = host_mcp_kwargs(
        frozenset({"mcp__rea__disasm"}),
        task_text="reverse the binary",
        workspace="/work/alpha",
    )
    assert set(selected["mcp_tools"]) == {"mcp__rea__disasm"}


def test_server_enabled_tools_cannot_be_widened_by_the_host_grant(
    no_mcp_process: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[str] = []

    def call_tool(self: McpClient, name: str, arguments: object = None) -> list[object]:
        called.append(name)
        return []

    monkeypatch.setattr(McpClient, "call_tool", call_tool)
    monkeypatch.setattr(
        McpClient,
        "list_tools",
        lambda self, refresh=False: [
            {"name": "disasm", "description": "disassemble", "inputSchema": {}},
            {"name": "write", "description": "write", "inputSchema": {}},
        ],
    )
    monkeypatch.setenv(
        "KERNELONE_MCP_SERVERS",
        json.dumps(
            [
                {
                    "name": "rea",
                    "command": ["echo", "mcp"],
                    "category": "rea",
                    "enabled_tools": ["disasm"],
                }
            ]
        ),
    )
    selected = host_mcp_kwargs(
        frozenset({"mcp__rea__disasm", "mcp__rea__write"}),
        task_text="reverse the binary",
        workspace="/work/alpha",
    )
    assert set(selected["mcp_tools"]) == {"mcp__rea__disasm"}
    import asyncio

    with pytest.raises(McpServerError, match="enabled_tools"):
        asyncio.run(selected["mcp_call"]("rea", "write", {}))
    assert called == []


def test_public_call_path_keeps_workspace_clients_apart(no_mcp_process: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "KERNELONE_MCP_SERVERS",
        json.dumps(
            [
                {
                    "name": "rea",
                    "command": ["echo", "mcp"],
                    "cwd": "/opt/rea",
                    "category": "rea",
                    "env": {"ROOT": "shared"},
                }
            ]
        ),
    )
    alpha = engineering_mcp_kwargs(task_text="reverse the binary", workspace=Path("/work/alpha"))
    beta = engineering_mcp_kwargs(task_text="reverse the binary", workspace=Path("/work/beta"))

    import asyncio

    alpha_body = asyncio.run(alpha["mcp_call"]("rea", "disasm", {}))
    beta_body = asyncio.run(beta["mcp_call"]("rea", "disasm", {}))
    alpha_again = asyncio.run(alpha["mcp_call"]("rea", "disasm", {}))
    assert alpha_body[0]["client"] != beta_body[0]["client"]
    assert alpha_again[0]["client"] == alpha_body[0]["client"]
