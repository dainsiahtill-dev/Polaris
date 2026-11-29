"""把配置里的 MCP server 接成**可选工具集**（目录 + 选择）。

缓存键是 name、command、url、cwd、env、timeout 与工作区。同配置同工作区复用一条
子进程；不同工作区不共用。不可用即抛错（fail-closed）。
工具不是一次性全注入：`select_tools` 按任务文本与类别选子集，只有选中的进请求，
未选中的不进 —— 这是"低上下文 + 增强"的关键（全塞进去只会稀释注意力）。
"""

from __future__ import annotations

import atexit
import contextlib
import json
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from polaris.infrastructure.mcp.catalog import McpToolCatalog
from polaris.infrastructure.mcp.client import McpClient, McpServerError, load_server_configs
from polaris.infrastructure.mcp.selection import select_tools

_CLIENTS: dict[str, McpClient] = {}
_LOCK = threading.Lock()
_CLOSED = False


def engineering_mcp_kwargs(
    *,
    task_text: str = "",
    max_tools: int | None = None,
    extra_categories: Sequence[str] = (),
    workspace: str | Path,
) -> dict[str, Any]:
    """无配置返回 {}；有配置则返回 mcp_tools / mcp_call（已按任务选择子集）。"""

    scope = _workspace_scope(workspace)
    catalog = workspace_catalog(workspace)
    if not catalog.servers:
        return {}
    configs = catalog.servers
    schemas, _evidence = select_tools(
        catalog, task_text=task_text, max_tools=max_tools or 12, extra_categories=extra_categories
    )

    async def _call(server: str, tool: str, arguments: Mapping[str, Any]) -> Any:
        config = next((item for item in configs if str(item["name"]) == server), None)
        if config is None:
            raise McpServerError(f"MCP server {server!r} 未配置")
        allowed = config.get("enabled_tools")
        if isinstance(allowed, list) and tool not in allowed:
            raise McpServerError(f"MCP server {server!r} 的 enabled_tools 未包含 {tool!r}")
        return _client_for(config, workspace=scope).call_tool(tool, arguments)

    return {"mcp_tools": schemas, "mcp_call": _call}


def workspace_catalog(workspace: str | Path) -> McpToolCatalog:
    """List tools through the workspace-scoped client. Same scope does not start another process."""

    scope = _workspace_scope(workspace)
    configs = load_server_configs()
    catalog = McpToolCatalog.from_configs(configs)
    if not configs:
        return catalog
    return catalog.refresh(open_client=lambda config: _client_for(config, workspace=scope))


def catalog() -> McpToolCatalog:
    raise McpServerError("MCP catalog requires a workspace scope")


def _workspace_scope(workspace: str | Path) -> str:
    text = str(workspace).strip()
    if not text:
        raise McpServerError("MCP 客户端必须绑定工作区，拒绝无主进程")
    return str(Path(text).expanduser().resolve())


def _client_key(config: Mapping[str, Any], workspace: str) -> str:
    command = config.get("command")
    env = config.get("env") if isinstance(config.get("env"), Mapping) else {}
    payload = {
        "workspace": workspace,
        "name": str(config["name"]),
        "command": [str(part) for part in command] if command else None,
        "url": None if not config.get("url") else str(config.get("url")),
        "cwd": None if not config.get("cwd") else str(config.get("cwd")),
        "env": {str(key): str(env[key]) for key in sorted(env)},
        "timeout": float(config.get("timeout", 60.0)),
    }
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _client_for(config: Mapping[str, Any], *, workspace: str | Path) -> McpClient:
    key = _client_key(config, _workspace_scope(workspace))
    with _LOCK:
        client = _CLIENTS.get(key)
        if client is None:
            client = McpClient(
                str(config["name"]),
                command=config.get("command"),
                url=config.get("url"),
                timeout=float(config.get("timeout", 60.0)),
                cwd=config.get("cwd"),
                env=config.get("env"),
            )
            client.initialize()
            _CLIENTS[key] = client
        return client


@atexit.register
def _close_all() -> None:
    global _CLOSED
    with _LOCK:
        if _CLOSED:
            return
        _CLOSED = True
        clients = list(_CLIENTS.values())
        _CLIENTS.clear()
    for client in clients:
        with contextlib.suppress(Exception):  # 退出清理不抛
            client.close()
