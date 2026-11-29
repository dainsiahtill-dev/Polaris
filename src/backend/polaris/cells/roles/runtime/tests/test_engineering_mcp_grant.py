"""Empty host grants must not load or start external MCP servers."""

from __future__ import annotations


def test_empty_grant_does_not_load_mcp_servers() -> None:
    from polaris.cells.roles.runtime.internal.engineering_mcp_grant import host_mcp_kwargs

    def loader(**_kwargs: object) -> dict[str, object]:
        raise AssertionError("empty grant loaded MCP servers")

    assert host_mcp_kwargs(frozenset(), task_text="disassemble the binary", extra_categories=("rea",), loader=loader) == {}


def test_keyword_selection_cannot_add_an_ungranted_mcp_tool() -> None:
    from polaris.cells.roles.runtime.internal.engineering_mcp_grant import host_mcp_kwargs

    seen: dict[str, object] = {}

    def loader(**kwargs: object) -> dict[str, object]:
        seen.update(kwargs)
        return {
            "mcp_tools": {
                "mcp__srv__echo": {"name": "mcp__srv__echo"},
                "mcp__srv__write": {"name": "mcp__srv__write"},
            },
            "mcp_call": object(),
        }

    selected = host_mcp_kwargs(
        frozenset({"read_file", "mcp__srv__echo"}),
        task_text="write and echo",
        extra_categories=("write",),
        workspace="/work/alpha",
        loader=loader,
    )
    assert set(selected["mcp_tools"]) == {"mcp__srv__echo"}
    assert seen["workspace"] == "/work/alpha"


def test_granted_mcp_without_workspace_does_not_load() -> None:
    from polaris.cells.roles.runtime.internal.engineering_mcp_grant import host_mcp_kwargs

    def loader(**_kwargs: object) -> dict[str, object]:
        raise AssertionError("loaded MCP without a workspace scope")

    try:
        host_mcp_kwargs(frozenset({"mcp__srv__echo"}), task_text="echo", loader=loader)
    except ValueError as exc:
        assert "workspace" in str(exc)
    else:
        raise AssertionError("missing workspace loaded MCP")
