"""Gates for plan publication, claim matching, and candidate return."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from threading import Barrier, Thread
from typing import Any

import pytest
from polaris.cells.roles.runtime.internal.engineering_session import WorkspaceBusyError
from polaris.cells.roles.runtime.public.contracts.engineering_run import PermissionScope, RoleRunCommand, RunLimits
from polaris.cells.roles.runtime.public.engineering_service import EngineeringRunService
from polaris.cells.roles.runtime.tests.engineering_support import (
    isolated_workspace as isolated_workspace,
    scripted_provider as scripted_provider,
)

SHA_A = "a" * 64
SHA_B = "b" * 64
PROMPTS = (
    "整个产品还要做什么？",
    "哪些工作今天就能同时开工？",
    "再增加一个 Agent，能让客户更早拿到什么？",
)


def _service(workspace: Path) -> EngineeringRunService:
    return EngineeringRunService(workspace)


def _goal(
    service: EngineeringRunService,
    *,
    blocks: list[str] | None = None,
    key: str = "goal-1",
    project: str = "forward-kit",
) -> dict[str, Any]:
    return service.publish_goal(
        workspace=service.workspace,
        request_key=key,
        project=project,
        goal="客户要导入一份名单、校验错误行、导出结果，并在同一份结果上重新打开。逆向部分先查明皮肤对照。",
        materials=["名单样例", "错误行样例"],
        completion_criteria=[
            {"id": "import-list", "statement": "客户能导入名单"},
            {"id": "reopen-result", "statement": "客户能重新打开同一份结果"},
        ],
        unknowns=[
            {
                "id": "skin-compare",
                "question": "固定网格上的涂装对照是什么？",
                "comparison": "与冻结的涂装样本对照",
                "end_condition": "在固定网格上记录可复核的涂装差异",
                "blocks": blocks or [],
            }
        ],
    )


def _status(service: EngineeringRunService, task_id: str, digest: str) -> str:
    view = service.work_plan_view(workspace=service.workspace, plan_sha256=digest)
    return str(next(item for item in view["tasks"] if item["id"] == task_id)["status"])


def _claim(service: EngineeringRunService, digest: str, task_id: str, attempt: str, **kwargs: Any) -> dict[str, Any]:
    return service.claim_work(
        workspace=service.workspace,
        plan_sha256=digest,
        task_id=task_id,
        agent_id=kwargs.pop("agent", "director-a"),
        pool_id=kwargs.pop("pool", "pool-a"),
        slots=kwargs.pop("slots", 4),
        attempt_id=attempt,
        **kwargs,
    )


async def _terminal(service: EngineeringRunService, session_id: str, workspace: Path) -> dict[str, Any]:
    async with asyncio.timeout(8):
        while True:
            row = service.observe(session_id, workspace=workspace)
            if row["status"] in {"completed", "failed", "cancelled", "interrupted"}:
                return row
            await asyncio.sleep(0.01)


async def test_rejected_second_director_does_not_hide_the_running_session(
    isolated_workspace: Path, scripted_provider: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripted_provider.enqueue_hang(30)
    service = EngineeringRunService(
        isolated_workspace, client=scripted_provider.client("openai", isolated_workspace, monkeypatch)
    )
    first = RoleRunCommand("forward-holder", "director", "保持第一个 Director。", isolated_workspace)
    second = RoleRunCommand("forward-second", "director", "第二个 Director 不应成为当前运行。", isolated_workspace)
    scope = PermissionScope((isolated_workspace,), (), frozenset(), False)
    limits = RunLimits(time.time() + 20, 1_000_000, 64_000)
    holder = await service.start(first, scope=scope, limits=limits, request_key="holder")
    with pytest.raises(WorkspaceBusyError):
        await service.start(second, scope=scope, limits=limits, request_key="second")
    assert service.current_session_id(workspace=service.workspace) == holder
    assert service.observe(second.session_id, workspace=service.workspace)["status"] == "interrupted"
    await service.shutdown()


async def test_direct_run_starts_without_a_plan_and_qa_returns_bad_candidates(
    isolated_workspace: Path, scripted_provider: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    (isolated_workspace / "artifact.txt").write_text("ready", encoding="utf-8")
    (isolated_workspace / "test_artifact.py").write_text(
        "from pathlib import Path\nimport unittest\n"
        "class ArtifactTest(unittest.TestCase):\n"
        "    def test_actual_artifact(self):\n"
        "        self.assertEqual(Path('artifact.txt').read_text(encoding='utf-8'), 'ready')\n",
        encoding="utf-8",
    )
    scripted_provider.enqueue_json(
        {"choices": [{"message": {"role": "assistant", "content": "直接运行完成。"}, "finish_reason": "stop"}]}
    )
    service = EngineeringRunService(
        isolated_workspace, client=scripted_provider.client("openai", isolated_workspace, monkeypatch)
    )
    before = service.work_plan_view(workspace=service.workspace)
    assert before["published"] is False
    assert before["claimable"] == []
    command = RoleRunCommand(
        "direct-no-plan",
        "director",
        "说明已完成的工作。",
        isolated_workspace,
        required_checks=("python3 -m unittest",),
    )
    session_id = await service.start(
        command,
        scope=PermissionScope((isolated_workspace,), (), frozenset({"execute_command"}), False),
        limits=RunLimits(time.time() + 30, 1_000_000, 64_000),
    )
    row = await _terminal(service, session_id, isolated_workspace)
    assert row["workflow"] == "direct"
    assert row["status"] == "completed"
    assert service.work_plan_view(workspace=service.workspace)["published"] is False

    published = _goal(service)
    digest = published["plan_sha256"]
    _claim(service, digest, "import-list", "qualified", capability="verification")
    service.submit_work(
        workspace=service.workspace,
        plan_sha256=digest,
        attempt_id="qualified",
        candidate_sha256=SHA_A,
        evidence=[{"kind": "command", "ref": SHA_A}],
    )
    accepted = service.judge_work(
        workspace=service.workspace,
        plan_sha256=digest,
        attempt_id="qualified",
        approved=True,
        reviewed_candidate_sha256=SHA_A,
    )
    assert accepted["applied"] is True
    assert _status(service, "import-list", digest) == "accepted"

    _claim(service, digest, "reopen-result", "thin", capability="verification")
    service.submit_work(
        workspace=service.workspace,
        plan_sha256=digest,
        attempt_id="thin",
        candidate_sha256=SHA_A,
        evidence=[{"kind": "command", "ref": "declaration:我做完了"}],
    )
    returned = service.judge_work(workspace=service.workspace, plan_sha256=digest, attempt_id="thin", approved=True)
    assert returned["applied"] is False
    assert returned["reason"] == "insufficient_evidence"
    assert _status(service, "reopen-result", digest) == "ready"

    _claim(service, digest, "reopen-result", "mismatch", capability="verification")
    service.submit_work(
        workspace=service.workspace,
        plan_sha256=digest,
        attempt_id="mismatch",
        candidate_sha256=SHA_B,
        evidence=[{"kind": "artifact", "ref": SHA_B}],
    )
    mismatched = service.judge_work(
        workspace=service.workspace,
        plan_sha256=digest,
        attempt_id="mismatch",
        approved=True,
        reviewed_candidate_sha256=SHA_A,
    )
    assert mismatched["applied"] is False
    assert mismatched["reason"] == "version_mismatch"
    assert _status(service, "reopen-result", digest) == "ready"


def test_natural_language_goal_publishes_revises_without_merging(isolated_workspace: Path) -> None:
    service = _service(isolated_workspace)
    published = _goal(service, blocks=["import-list"])
    view = published["view"]
    assert [item["prompt"] for item in view["questions"]] == list(PROMPTS)
    packages = {item["id"]: item["statement"] for item in view["questions"][0]["answer"]["packages"]}
    assert "整个项目" in packages["delivery"]
    assert "尚未查明" in packages["research"]
    research = next(item for item in view["questions"][0]["answer"]["open_tasks"] if item["id"] == "skin-compare")
    assert research["required_capability"] == "research"
    assert research["completion_condition"]
    assert research["estimate_basis"].startswith("未测量工时")
    assert "skin-compare" in {item["id"] for item in view["claimable"]}
    assert "import-list" not in {item["id"] for item in view["claimable"]}
    compared = next(item for item in view["claimable"] if item["id"] == "skin-compare")
    assert compared["comparison"] == "与冻结的涂装样本对照"
    original = next(task for task in view["questions"][0]["answer"]["open_tasks"] if task["id"] == "reopen-result")
    replacement = {
        "id": "reopen-result",
        "package": "delivery",
        "package_statement": "整个项目要让客户做到的事",
        "kind": "verification",
        "deliverable": "客户能重新打开并核对同一份结果",
        "completion_condition": "重新打开后仍是同一份结果",
        "required_capability": "verification",
        "estimate_basis": original["estimate_basis"],
        "inputs": [],
        "outputs": ["done-reopen-result"],
        "depends_on": [],
        "write_boundary": "reopen-result",
        "exclusive_resources": [],
    }
    revised = service.revise_work_plan(
        workspace=service.workspace,
        base_plan_sha256=published["plan_sha256"],
        request_key="goal-2",
        replacements=[replacement],
    )
    assert revised["plan_sha256"] != published["plan_sha256"]
    reopened = service.work_plan_view(workspace=service.workspace, plan_sha256=published["plan_sha256"])
    reopened_task = next(item for item in reopened["claimable"] if item["id"] == "reopen-result")
    assert reopened_task["deliverable"] == "客户能重新打开同一份结果"
    changed = service.work_plan_view(workspace=service.workspace, request_key="goal-2")
    changed_task = next(item for item in changed["claimable"] if item["id"] == "reopen-result")
    assert changed_task["deliverable"] == "客户能重新打开并核对同一份结果"
    combined = service.work_plan_view(workspace=service.workspace)
    assert combined["claimable"] == []
    assert combined["questions"][2]["answer"]["mode"] == "select"
    assert {item["plan_sha256"] for item in combined["plans"]} == {published["plan_sha256"], revised["plan_sha256"]}


def test_claim_matches_offer_and_unknown_remainder_does_not_invent_a_slot(isolated_workspace: Path) -> None:
    service = _service(isolated_workspace)
    published = _goal(service)
    digest = published["plan_sha256"]
    with pytest.raises(ValueError, match="capability"):
        _claim(service, digest, "skin-compare", "wrong-skill", capability="implementation")
    assert _status(service, "skin-compare", digest) == "ready"
    with pytest.raises(ValueError, match="subscription remainder unknown"):
        _claim(
            service,
            digest,
            "skin-compare",
            "unknown-slot",
            capability="research",
            subscription_observed=True,
            subscription_remainder=None,
        )
    assert _status(service, "skin-compare", digest) == "ready"
    claimed = _claim(
        service,
        digest,
        "skin-compare",
        "matched",
        capability="research",
        permission="read",
        device="local",
        subscription_observed=True,
        subscription_remainder=1,
        slots=4,
    )
    assert claimed["replayed"] is False
    assert _status(service, "skin-compare", digest) == "claimed"

    race = _service(isolated_workspace)
    race_digest = _goal(race, key="race", project="race-kit")["plan_sha256"]
    outcomes: list[tuple[str, str]] = []
    barrier = Barrier(2)

    def attempt(name: str) -> None:
        barrier.wait(timeout=5)
        try:
            _claim(race, race_digest, "import-list", name, slots=2, pool="race-pool", capability="verification")
        except (WorkspaceBusyError, ValueError) as error:
            outcomes.append(("err", str(error)))
        else:
            outcomes.append(("ok", name))

    threads = [Thread(target=attempt, args=(f"race-{index}",)) for index in (1, 2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert sum(kind == "ok" for kind, _ in outcomes) == 1

    limited = _service(isolated_workspace)
    limited_digest = _goal(limited, key="slots", project="slot-kit")["plan_sha256"]
    _claim(limited, limited_digest, "import-list", "only", slots=1, pool="last-slot", capability="verification")
    with pytest.raises(ValueError, match="capacity exhausted"):
        _claim(
            limited,
            limited_digest,
            "reopen-result",
            "also",
            slots=1,
            pool="last-slot",
            capability="verification",
        )

    parallel = _service(isolated_workspace)
    parallel_digest = _goal(parallel, key="parallel", project="parallel-kit")["plan_sha256"]
    first = _claim(
        parallel,
        parallel_digest,
        "import-list",
        "one",
        slots=2,
        pool="two-slots",
        agent="director-a",
        capability="verification",
    )
    second = _claim(
        parallel,
        parallel_digest,
        "reopen-result",
        "two",
        slots=2,
        pool="two-slots",
        agent="director-b",
        capability="verification",
    )
    assert first["replayed"] is False and second["replayed"] is False
    assert _status(parallel, "import-list", parallel_digest) == "claimed"
    assert _status(parallel, "reopen-result", parallel_digest) == "claimed"

    upstream = _service(isolated_workspace)
    blocked = _goal(upstream, blocks=["import-list", "reopen-result"], key="upstream", project="upstream-kit")
    assert [item["id"] for item in blocked["view"]["claimable"]] == ["skin-compare"]
    assert blocked["view"]["questions"][2]["answer"]["mode"] == "upstream"


def test_submit_review_rework_and_acceptance_follow_the_integration_candidate(isolated_workspace: Path) -> None:
    service = _service(isolated_workspace)
    digest = _goal(service)["plan_sha256"]
    _claim(service, digest, "import-list", "live", capability="verification")
    service.reconcile_work_attempt(
        workspace=service.workspace, plan_sha256=digest, attempt_id="live", observation="no_effect"
    )
    late = service.submit_work(
        workspace=service.workspace,
        plan_sha256=digest,
        attempt_id="live",
        candidate_sha256=SHA_A,
        evidence=[{"kind": "command", "ref": SHA_A}],
    )
    assert late["applied"] is False
    assert late["reason"] == "late_attempt"
    assert _status(service, "import-list", digest) == "ready"
    _claim(service, digest, "import-list", "unknown-attempt", capability="verification")
    service.reconcile_work_attempt(
        workspace=service.workspace, plan_sha256=digest, attempt_id="unknown-attempt", observation="unknown"
    )
    with pytest.raises(ValueError, match="not claimable"):
        _claim(service, digest, "import-list", "invented-holder", capability="verification")
    assert _status(service, "import-list", digest) == "unknown"
    service.reconcile_work_attempt(
        workspace=service.workspace, plan_sha256=digest, attempt_id="unknown-attempt", observation="release_unknown"
    )

    _claim(service, digest, "import-list", "reject-me", capability="verification")
    service.submit_work(
        workspace=service.workspace,
        plan_sha256=digest,
        attempt_id="reject-me",
        candidate_sha256=SHA_A,
        evidence=[{"kind": "command", "ref": SHA_A}],
    )
    rejected = service.judge_work(
        workspace=service.workspace, plan_sha256=digest, attempt_id="reject-me", approved=False
    )
    assert rejected["applied"] is True
    assert _status(service, "import-list", digest) == "ready"

    def _pass(task_id: str, attempt: str, candidate: str = SHA_A, capability: str = "verification") -> None:
        _claim(service, digest, task_id, attempt, capability=capability)
        service.submit_work(
            workspace=service.workspace,
            plan_sha256=digest,
            attempt_id=attempt,
            candidate_sha256=candidate,
            evidence=[{"kind": "command", "ref": candidate}],
        )
        result = service.judge_work(
            workspace=service.workspace,
            plan_sha256=digest,
            attempt_id=attempt,
            approved=True,
            reviewed_candidate_sha256=candidate,
        )
        assert result["applied"] is True

    _pass("import-list", "pass-import")
    _pass("reopen-result", "pass-reopen")
    _pass("skin-compare", "pass-skin", capability="research")
    _pass("integrate-product", "pass-integration", SHA_A, capability="integration")
    _claim(service, digest, "accept-product", "accept-bad", capability="qa")
    service.submit_work(
        workspace=service.workspace,
        plan_sha256=digest,
        attempt_id="accept-bad",
        candidate_sha256=SHA_B,
        evidence=[{"kind": "command", "ref": "cmd:accept"}],
    )
    with pytest.raises(ValueError, match="accepted integration candidate"):
        service.judge_work(
            workspace=service.workspace,
            plan_sha256=digest,
            attempt_id="accept-bad",
            approved=True,
            findings=[
                {"criterion_id": "import-list", "deed_ref": "cmd:accept"},
                {"criterion_id": "reopen-result", "deed_ref": "cmd:accept"},
            ],
        )
    assert _status(service, "accept-product", digest) == "submitted"
