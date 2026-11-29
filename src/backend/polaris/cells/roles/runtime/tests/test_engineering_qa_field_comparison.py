"""Same-candidate QA identity, evidence, and verdict comparison.

Scripted provider only. This is the 1' field check: a qualified review can
accept the current candidate, while a placeholder report and an unqualified
review are sent back.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from polaris.cells.roles.runtime.tests.engineering_support import (
    ScriptedProvider,
    isolated_workspace as isolated_workspace,
    scripted_provider as scripted_provider,
)
from polaris.cells.roles.runtime.tests.test_engineering_qa import _calls, _run, _service, _text


def _systems(requests: list[dict[str, Any]]) -> list[str]:
    systems: list[str] = []
    for request in requests:
        messages = request["body"].get("messages") or []
        content = next((item.get("content") for item in messages if item.get("role") == "system"), "")
        systems.append(content if isinstance(content, str) else "")
    return systems


def _assert_role_identity(requests: list[dict[str, Any]]) -> None:
    systems = _systems(requests)
    qa = [item for item in systems if item.startswith("You are QA,")]
    director = [item for item in systems if item.startswith("You are Director,")]
    assert qa, systems
    assert director, systems
    assert all("You are Director," not in item for item in qa)
    assert all("You are QA," not in item for item in director)


@pytest.mark.asyncio
async def test_same_candidate_accepts_qualified_review_and_returns_placeholder_and_unqualified(
    isolated_workspace: Path,
    scripted_provider: ScriptedProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = isolated_workspace / "value.txt"
    artifact.write_text("1", encoding="utf-8")
    service = _service(isolated_workspace, scripted_provider, monkeypatch)
    for reply in (
        _text("Director handed over the current candidate."),
        _calls(("read-before-ruling", "read_file", {"file": "value.txt"})),
        _calls(
            (
                "placeholder",
                "report_review",
                {
                    "approved": False,
                    "feedback": "Initial placeholder pending source review and runtime verification.",
                    "major_findings": ["Placeholder - review not yet performed"],
                    "clause_findings": [
                        {
                            "clause": "1",
                            "status": "unknown",
                            "evidence": "Review not started.",
                        }
                    ],
                },
            )
        ),
        _calls(
            (
                "reject-current",
                "report_review",
                {
                    "approved": False,
                    "feedback": "Current source value1 does not satisfy the required value2.",
                    "major_findings": ["value.txt is still 1"],
                    "clause_findings": [
                        {
                            "clause": "1",
                            "status": "fail",
                            "evidence": "read_file value.txt returned 1 but the goal requires value2",
                        }
                    ],
                },
            )
        ),
        _calls(("repair", "write_file", {"file": "value.txt", "content": "2"})),
        _text("Repaired the current candidate."),
        _calls(("read-current", "read_file", {"file": "value.txt"})),
        _calls(
            (
                "approve-current",
                "report_review",
                {
                    "approved": True,
                    "feedback": "Read current value2 and the required check passed.",
                },
            )
        ),
    ):
        scripted_provider.enqueue_json(reply)

    row, _limits = await _run(service)
    assert artifact.read_text(encoding="utf-8") == "2"
    assert row["status"] == "completed" and row["verification"] == "passed", row
    assert row["qa_verdict"] == "approved" and row["project_outcome"] == "accepted", row
    assert row["acceptance_basis"] == "independent_qa"

    events = service.store.load_events("qa-task")
    _assert_role_identity(scripted_provider.requests)
    assert {event["role"] for event in events if event["kind"] == "request_prepared"} == {"director", "qa"}

    observed = [event for event in events if event["kind"] == "tool_observed"]
    placeholder = next(event for event in observed if event["payload"]["call_id"] == "placeholder")
    assert placeholder["role"] == "qa"
    assert placeholder["payload"]["ok"] is False
    assert "placeholder" in placeholder["payload"]["content"]

    decisions = [event for event in events if event["kind"] == "qa_review_completed"]
    assert [event["payload"]["verdict"] for event in decisions] == ["rejected", "approved"]
    assert decisions[0]["role"] == "qa" and decisions[1]["role"] == "qa"
    assert decisions[0]["seq"] > placeholder["seq"]
    rejection = json.dumps(decisions[0]["payload"], ensure_ascii=False)
    assert "value.txt" in rejection or "value1" in rejection or "read_file" in rejection
    approval_feedback = json.dumps(decisions[1]["payload"], ensure_ascii=False)
    assert "value2" in approval_feedback
    assert not any(event["seq"] < decisions[0]["seq"] and event["kind"] == "qa_review_completed" for event in events)
