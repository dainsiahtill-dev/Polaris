"""A role frame's authority is a recorded grant, not a call-time assumption."""

from __future__ import annotations

from polaris.cells.roles.runtime.internal.engineering_roles import qa_execution_authorized


def test_read_only_qa_binding_is_authorized() -> None:
    assert qa_execution_authorized(
        {
            "role": "qa",
            "enabled_tools": ["read_file", "report_review", "execute_command"],
            "write_roots": [],
            "network_allowed": False,
            "deadline": 100.0,
            "max_output_bytes": 64_000,
            "max_tool_output_bytes": 64_000,
        }
    )


def test_write_tool_or_network_cannot_authorize_qa() -> None:
    base = {
        "role": "qa",
        "enabled_tools": ["read_file", "report_review"],
        "write_roots": [],
        "network_allowed": False,
        "deadline": 100.0,
        "max_output_bytes": 1,
        "max_tool_output_bytes": 1,
    }
    assert not qa_execution_authorized({**base, "enabled_tools": ["write_file", "report_review"]})
    assert not qa_execution_authorized({**base, "network_allowed": True})
    assert not qa_execution_authorized({**base, "write_roots": ["/tmp/out"]})
    assert not qa_execution_authorized({**base, "role": "director"})
    assert not qa_execution_authorized({})
