"""Host grant gate for external MCP assembly.

An empty or non-MCP permission set must not load server configs or start
server processes. Keyword selection cannot add a tool the host did not name.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any


def host_mcp_kwargs(
    enabled_tools: Iterable[str],
    *,
    task_text: str,
    extra_categories: tuple[str, ...] = (),
    workspace: str | Path | None = None,
    loader: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return MCP call wiring only for tools named by the host."""
    granted = {str(name) for name in enabled_tools if str(name).startswith("mcp__")}
    if not granted:
        return {}
    if workspace is None or not str(workspace).strip():
        raise ValueError("MCP host grant requires a workspace scope")
    if loader is None:
        from polaris.infrastructure.mcp.engineering_bridge import engineering_mcp_kwargs

        loader = engineering_mcp_kwargs
    selected = loader(task_text=task_text, extra_categories=extra_categories, workspace=workspace)
    if not isinstance(selected, Mapping):
        return {}
    tools = selected.get("mcp_tools") or {}
    if not isinstance(tools, Mapping) or selected.get("mcp_call") is None:
        return {}
    kept = {name: schema for name, schema in tools.items() if name in granted}
    if not kept:
        return {}
    return {"mcp_tools": kept, "mcp_call": selected["mcp_call"]}
