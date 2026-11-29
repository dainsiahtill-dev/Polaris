"""PM and Chief Engineer plan authoring through a finite loopback provider."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest
from polaris.cells.roles.runtime.internal.engineering_session import EngineeringSessionConflictError
from polaris.cells.roles.runtime.internal.engineering_work_planning import PlanAuthoringError, author_work_plan
from polaris.cells.roles.runtime.public.contracts.engineering_run import RunLimits
from polaris.cells.roles.runtime.public.engineering_service import EngineeringRunService
from polaris.cells.roles.runtime.tests.engineering_support import (
    ScriptedProvider,
    isolated_workspace as isolated_workspace,
    scripted_provider as scripted_provider,
)

GOAL = "把既有离线抄表记录转换成可复核的周报。"
MATERIALS = ["记录样本"]
CRITERIA = [{"id": "weekly", "statement": "使用者能根据周报逐项复核输入记录。"}]
PM = {"goal": GOAL, "materials": MATERIALS, "completion_criteria": CRITERIA}


def tasks() -> list[dict[str, Any]]:
    rows = [
        ("aggregate", "implementation", [], ["sums"], []),
        ("audit", "research", [], ["audit-rule"], []),
        ("compose", "integration", ["sums", "audit-rule"], ["report"], ["aggregate", "audit"]),
        ("review", "acceptance", ["report"], ["decision"], ["compose"]),
    ]
    result: list[dict[str, Any]] = [
        {
            "id": key,
            "kind": kind,
            "package": "report",
            "deliverable": key,
            "inputs": inputs,
            "outputs": outputs,
            "depends_on": deps,
            "write_boundary": key,
            "exclusive_resources": [],
            "completion_condition": key,
            "required_capability": kind,
            "estimate_basis": "1–3 小时，取决于样本种类。",
        }
        for key, kind, inputs, outputs, deps in rows
    ]
    result[1].update(question="缺行如何识别？", comparison="以冻结样本比较原始行数", end_condition="给出可复核的差异")
    result[-1]["covers"] = ["weekly"]
    return result


def reply(port: ScriptedProvider, value: object) -> None:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    port.enqueue_json({"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]})


def author(
    owner: EngineeringRunService,
    *,
    key: str = "two-roles",
    goal: str = GOAL,
    materials: list[str] | None = None,
    budget: int = 100000,
):
    return author_work_plan(
        owner,
        workspace=owner.workspace,
        request_key=key,
        project="weekly",
        goal=goal,
        materials=MATERIALS if materials is None else materials,
        limits=RunLimits(time.time() + 20, budget, 0),
    )


@pytest.mark.asyncio
async def test_complete_role_outputs_are_bound_to_their_actual_requests_and_replayed_without_calls(
    isolated_workspace: Path,
    scripted_provider: ScriptedProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = scripted_provider.client("openai", isolated_workspace, monkeypatch)
    owner = EngineeringRunService(isolated_workspace, client=client, require_qa=True)
    reply(scripted_provider, PM)
    reply(scripted_provider, {"tasks": tasks()})
    result = await author(owner)
    assert result["view"]["published"]
    assert {item["id"] for item in result["view"]["claimable"]} == {"aggregate", "audit"}
    assert result["planning"]["source"] == "pm_ce"
    stages = result["planning"]["roles"]
    assert [stage["role"] for stage in stages] == ["pm", "chief_engineer"]
    assert all(stage["model"] == "synthetic-model" and stage["provider_id"] == "synthetic" for stage in stages)
    assert all(len(stage["context_snapshot_ref"]) == 24 for stage in stages)
    assert stages[0]["context_snapshot_ref"] != stages[1]["context_snapshot_ref"]
    bodies = [item["body"] for item in scripted_provider.requests]
    assert "You are PM" in bodies[0]["messages"][0]["content"]
    assert "You are Chief Engineer" in bodies[1]["messages"][0]["content"]
    assert CRITERIA[0]["statement"] in bodies[1]["messages"][-1]["content"]
    assert all(not body.get("tools") for body in bodies)
    restored = EngineeringRunService(isolated_workspace, client=client)
    replay = await author(restored)
    assert replay["replayed"] and replay["planning"]["roles"] == stages
    with pytest.raises(EngineeringSessionConflictError):
        await author(restored, goal="改变了的目标")
    assert len(scripted_provider.requests) == 2
    with sqlite3.connect(owner.store.database_path) as db:
        assert db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("corruption", ["pm_rewrites_goal", "pm_duplicate_json", "ce_cycle", "ce_orphan", "budget"])
async def test_invalid_role_output_is_durable_without_publication_or_automatic_replay(
    isolated_workspace: Path,
    scripted_provider: ScriptedProvider,
    monkeypatch: pytest.MonkeyPatch,
    corruption: str,
) -> None:
    client = scripted_provider.client("openai", isolated_workspace, monkeypatch)
    owner = EngineeringRunService(isolated_workspace, client=client)
    pm: object = PM
    if corruption == "pm_rewrites_goal":
        pm = {**PM, "goal": "不同的目标"}
    if corruption == "pm_duplicate_json":
        pm = '{"goal":"discard",' + json.dumps(PM, ensure_ascii=False)[1:]
    reply(scripted_provider, pm)
    bad = tasks()
    if corruption == "ce_orphan":
        bad[2]["inputs"] = ["sums"]
        bad[2]["depends_on"] = ["aggregate"]
    else:
        bad[0]["depends_on"] = ["compose"]
    reply(scripted_provider, {"tasks": bad})
    with pytest.raises(PlanAuthoringError) as exc:
        await author(owner, budget=8 if corruption == "budget" else 100000)
    expected = "chief_engineer" if corruption.startswith("ce_") else "pm"
    assert exc.value.evidence["stage"] == expected
    assert exc.value.evidence["roles"][-1]["role"] == expected
    assert not owner.work_plan_view(workspace=isolated_workspace)["published"]
    with pytest.raises(PlanAuthoringError) as replay:
        await author(EngineeringRunService(isolated_workspace, client=client))
    assert replay.value.evidence == exc.value.evidence
    assert len(scripted_provider.requests) == (2 if corruption.startswith("ce_") else 1)


@pytest.mark.asyncio
async def test_concurrent_duplicate_does_not_dispatch_a_second_pair(
    isolated_workspace: Path,
    scripted_provider: ScriptedProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = scripted_provider.client("openai", isolated_workspace, monkeypatch)
    owner = EngineeringRunService(isolated_workspace, client=client)
    enter, release = asyncio.Event(), asyncio.Event()
    real = owner.chat_role

    async def gated(role: str, *args: Any, **kwargs: Any):
        if role == "pm":
            enter.set()
            await release.wait()
        return await real(role, *args, **kwargs)

    monkeypatch.setattr(owner, "chat_role", gated)
    reply(scripted_provider, PM)
    reply(scripted_provider, {"tasks": tasks()})
    first = asyncio.create_task(author(owner))
    try:
        await asyncio.wait_for(enter.wait(), 5)
        with pytest.raises(EngineeringSessionConflictError):
            await author(EngineeringRunService(isolated_workspace, client=client))
    finally:
        release.set()
    assert (await first)["view"]["published"]
    assert len(scripted_provider.requests) == 2


@pytest.mark.asyncio
async def test_http_from_goal_uses_real_role_calls_and_one_immutable_published_version(
    isolated_workspace: Path,
    scripted_provider: ScriptedProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polaris.delivery.http.tests.test_engineering_runs import _app, _client, _settings

    app = _app(_settings(isolated_workspace), scripted_provider, monkeypatch)
    reply(scripted_provider, PM)
    reply(scripted_provider, {"tasks": tasks()})
    request = {
        "workspace": str(isolated_workspace),
        "request_key": "from-http",
        "project": "weekly",
        "goal": GOAL,
        "materials": MATERIALS,
    }
    async with _client(app) as api:
        created = await api.post("/v2/engineering/work-plans/from-goal", json=request)
        assert created.status_code == 200, created.text
        data = created.json()
        assert data["planning"]["source"] == "pm_ce"
        assert [role["role"] for role in data["planning"]["roles"]] == ["pm", "chief_engineer"]
        duplicate = await api.post("/v2/engineering/work-plans/from-goal", json=request)
        assert duplicate.status_code == 200 and duplicate.json()["replayed"]
        snapshot = await api.get(
            "/v2/engineering/work-plans",
            params={
                "workspace": str(isolated_workspace),
                "request_key": "from-http",
            },
        )
        assert snapshot.json()["plan_sha256"] == data["plan_sha256"]
        assert snapshot.json()["planning"] == data["planning"]
        supplied = {**request, "request_key": "supplied"}
        supplied_plan = {"schema": "engineering.work-plan.v1", "project": "manual", "pm": PM, "tasks": tasks()}
        await api.post(
            "/v2/engineering/work-plans",
            json={
                "workspace": supplied["workspace"],
                "request_key": supplied["request_key"],
                "plan": supplied_plan,
            },
        )
        manual = await api.get(
            "/v2/engineering/work-plans",
            params={
                "workspace": str(isolated_workspace),
                "request_key": "supplied",
            },
        )
        assert manual.json()["planning"]["source"] == "unattested"
        assert len(scripted_provider.requests) == 2


@pytest.mark.asyncio
async def test_pm_must_account_for_each_explicit_customer_requirement_before_ce_dispatch(
    isolated_workspace: Path,
    scripted_provider: ScriptedProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    goal = "1. 导入离线抄表记录。\n2. 导出每周的误差表。"
    owner = EngineeringRunService(
        isolated_workspace, client=scripted_provider.client("openai", isolated_workspace, monkeypatch)
    )
    reply(scripted_provider, {**PM, "goal": goal})
    reply(scripted_provider, {"tasks": tasks()})
    with pytest.raises(PlanAuthoringError) as failure:
        await author(owner, goal=goal)
    assert failure.value.evidence["stage"] == "pm"
    assert len(scripted_provider.requests) == 1


@pytest.mark.asyncio
async def test_cancelled_remote_call_is_unknown_on_reopen(
    isolated_workspace: Path,
    scripted_provider: ScriptedProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = scripted_provider.client("openai", isolated_workspace, monkeypatch)
    owner = EngineeringRunService(isolated_workspace, client=client)
    called = asyncio.Event()

    async def cancelled(*args: Any, **kwargs: Any):
        called.set()
        await asyncio.Future()

    monkeypatch.setattr(owner, "chat_role", cancelled)
    job = asyncio.create_task(author(owner))
    await asyncio.wait_for(called.wait(), 5)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    with pytest.raises(PlanAuthoringError) as error:
        await author(EngineeringRunService(isolated_workspace, client=client))
    assert error.value.evidence["status"] == "unknown"
    assert scripted_provider.requests == []


@pytest.mark.asyncio
async def test_semantically_valid_unattested_role_text_cannot_publish(
    isolated_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polaris.kernelone.llm.contracts.core import AIResponse

    owner = EngineeringRunService(isolated_workspace)
    calls: list[str] = []

    async def unbound(role: str, *args: Any, **kwargs: Any) -> AIResponse:
        calls.append(role)
        return AIResponse(ok=True, output=json.dumps(PM), model="declared", provider_id="declared")

    monkeypatch.setattr(owner, "chat_role", unbound)
    with pytest.raises(PlanAuthoringError, match="final provider request snapshot"):
        await author(owner)
    assert calls == ["pm"]
    assert not owner.work_plan_view(workspace=isolated_workspace)["published"]


@pytest.mark.asyncio
async def test_physical_role_request_must_have_received_the_exact_planning_input(
    isolated_workspace: Path, scripted_provider: ScriptedProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = EngineeringRunService(
        isolated_workspace, client=scripted_provider.client("openai", isolated_workspace, monkeypatch)
    )
    real = owner.chat_role

    async def different_goal(role: str, message: str, *, limits: RunLimits):
        return await real(role, "an unrelated goal", limits=limits)

    monkeypatch.setattr(owner, "chat_role", different_goal)
    reply(scripted_provider, PM)
    reply(scripted_provider, {"tasks": tasks()})
    with pytest.raises(PlanAuthoringError, match="planning input"):
        await author(owner)
    assert len(scripted_provider.requests) == 1


@pytest.mark.asyncio
async def test_native_anthropic_role_contexts_can_publish_all_declared_requirements(
    isolated_workspace: Path, scripted_provider: ScriptedProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    clauses = ["导入离线抄表记录。", "导出每周的误差表。"]
    goal = "\n".join(f"{i}. {clause}" for i, clause in enumerate(clauses, 1))
    owner = EngineeringRunService(
        isolated_workspace, client=scripted_provider.client("anthropic", isolated_workspace, monkeypatch)
    )
    pm = {**PM, "goal": goal, "source_coverage": {clause: ["weekly"] for clause in clauses}}
    for value in (pm, {"tasks": tasks()}):
        scripted_provider.enqueue_json(
            {
                "id": "loopback-response",
                "type": "message",
                "role": "assistant",
                "model": "synthetic-model",
                "content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 1, "output_tokens": 1},
            }
        )
    result = await author(owner, goal=goal)
    assert result["planning"]["plan_sha256"] == result["plan_sha256"]
    assert [item["path"] for item in scripted_provider.requests] == ["/v1/messages"] * 2


REVERSE_FACTS = {
    "reference": "frozen-spore-creature-829",
    "input_domain": "同一只冻结生物的编辑、涂装、试演和重开",
    "comparison": "与只读参照逐项对照客户动作结果",
    "tolerance": "exact",
    "counterexamples": ["保存后重开丢失姿态"],
}


def _reverse_declaration(signal: str) -> tuple[str, list[str]]:
    if signal == "goal":
        return "逆向：从冻结产物还原骨架和涂装。", MATERIALS
    return GOAL, [*MATERIALS, "project_kind: reverse"]


@pytest.mark.asyncio
@pytest.mark.parametrize("signal", ["goal", "material"])
async def test_declared_reverse_authoring_rejects_three_fields(
    isolated_workspace: Path,
    scripted_provider: ScriptedProvider,
    monkeypatch: pytest.MonkeyPatch,
    signal: str,
) -> None:
    goal, materials = _reverse_declaration(signal)
    owner = EngineeringRunService(
        isolated_workspace, client=scripted_provider.client("openai", isolated_workspace, monkeypatch)
    )
    reply(scripted_provider, {"goal": goal, "materials": materials, "completion_criteria": CRITERIA})
    reply(scripted_provider, {"tasks": tasks()})
    with pytest.raises(PlanAuthoringError, match="counterexamples"):
        await author(owner, key=f"reverse-thin-{signal}", goal=goal, materials=materials)
    assert not owner.work_plan_view(workspace=isolated_workspace)["published"]
    prompt = scripted_provider.requests[0]["body"]["messages"][-1]["content"]
    for name in REVERSE_FACTS:
        assert name in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("signal", ["goal", "material"])
async def test_declared_reverse_authoring_freezes_five_facts_unchanged(
    isolated_workspace: Path,
    scripted_provider: ScriptedProvider,
    monkeypatch: pytest.MonkeyPatch,
    signal: str,
) -> None:
    goal, materials = _reverse_declaration(signal)
    owner = EngineeringRunService(
        isolated_workspace, client=scripted_provider.client("openai", isolated_workspace, monkeypatch)
    )
    reply(
        scripted_provider,
        {
            "kind": "reverse",
            "goal": goal,
            "materials": materials,
            "completion_criteria": CRITERIA,
            **REVERSE_FACTS,
        },
    )
    reply(scripted_provider, {"tasks": tasks()})
    published = await author(owner, key=f"reverse-five-{signal}", goal=goal, materials=materials)
    frozen = published["view"]["pm"]
    assert frozen["kind"] == "reverse"
    for name, value in REVERSE_FACTS.items():
        assert frozen[name] == value


@pytest.mark.asyncio
async def test_forward_authoring_still_rejects_reverse_fields(
    isolated_workspace: Path,
    scripted_provider: ScriptedProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = EngineeringRunService(
        isolated_workspace, client=scripted_provider.client("openai", isolated_workspace, monkeypatch)
    )
    reply(scripted_provider, {**PM, "kind": "reverse", **REVERSE_FACTS})
    with pytest.raises(PlanAuthoringError, match="goal, materials and completion_criteria"):
        await author(owner, key="forward-extra")
    prompt = scripted_provider.requests[0]["body"]["messages"][-1]["content"]
    assert "counterexamples" not in prompt


@pytest.mark.asyncio
async def test_incidental_reverse_mention_stays_a_forward_plan(
    isolated_workspace: Path,
    scripted_provider: ScriptedProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    goal = "客户要导入一份名单、校验错误行、导出结果，并在同一份结果上重新打开。逆向部分先查明皮肤对照。"
    owner = EngineeringRunService(
        isolated_workspace, client=scripted_provider.client("openai", isolated_workspace, monkeypatch)
    )
    reply(scripted_provider, {"goal": goal, "materials": MATERIALS, "completion_criteria": CRITERIA})
    reply(scripted_provider, {"tasks": tasks()})
    published = await author(owner, key="forward-mention", goal=goal)
    assert published["view"]["pm"].get("kind", "forward") == "forward"
    assert "counterexamples" not in published["view"]["pm"]
    prompt = scripted_provider.requests[0]["body"]["messages"][-1]["content"]
    assert "This goal declares a reverse project" not in prompt
