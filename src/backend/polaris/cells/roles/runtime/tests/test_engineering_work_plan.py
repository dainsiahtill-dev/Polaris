"""Project work plans stay inside the engineering session owner."""

from __future__ import annotations

import sqlite3
from threading import Barrier, Thread
from typing import Any

import pytest
from polaris.cells.roles.runtime.internal.engineering_session import EngineeringSessionConflictError, WorkspaceBusyError
from polaris.cells.roles.runtime.internal.engineering_work_plan import (
    compile_customer_goal,
    freeze_work_plan,
    judge_work,
)
from polaris.cells.roles.runtime.public.contracts.engineering_run import (
    PermissionScope,
    RoleRunCommand,
    RunLimits,
)
from polaris.cells.roles.runtime.public.engineering_service import EngineeringRunService
from polaris.cells.roles.runtime.tests.engineering_support import (
    isolated_workspace as isolated_workspace,
    scripted_provider as scripted_provider,
)

SHA_A = "a" * 64
SHA_B = "b" * 64
CRITERIA = (
    {"id": "edit", "statement": "客户能编辑这只生物"},
    {"id": "paint", "statement": "客户能涂装这只生物"},
    {"id": "rehearse", "statement": "客户能试演这只生物"},
    {"id": "reopen", "statement": "保存后重新打开仍是同一只生物"},
)
PROMPTS = (
    "整个产品还要做什么？",
    "哪些工作今天就能同时开工？",
    "再增加一个 Agent，能让客户更早拿到什么？",
)


def _task(
    task_id: str,
    kind: str,
    deliverable: str,
    *,
    outputs: tuple[str, ...] = (),
    inputs: tuple[str, ...] = (),
    depends: tuple[str, ...] = (),
    question: str | None = None,
    covers: tuple[str, ...] | None = None,
    resources: tuple[str, ...] = (),
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": task_id,
        "package": "creator",
        "kind": kind,
        "deliverable": deliverable,
        "inputs": list(inputs),
        "outputs": list(outputs),
        "depends_on": list(depends),
        "write_boundary": task_id,
        "exclusive_resources": list(resources),
    }
    if question is not None:
        body["question"] = question
        body["end_condition"] = "在固定输入上记录可复核的结论"
    if covers is not None:
        body["covers"] = list(covers)
    return body


def spore_plan() -> dict[str, Any]:
    """Three branches can start together. Integration waits for both results."""
    covers = tuple(item["id"] for item in CRITERIA)
    return {
        "schema": "engineering.work-plan.v1",
        "project": "spore-creator",
        "pm": {
            "goal": "同一只生物可以编辑、涂装、试演、保存并重新打开",
            "materials": ["冻结的生物设计", "骨架", "网格"],
            "completion_criteria": [dict(item) for item in CRITERIA],
        },
        "tasks": [
            _task(
                "skeleton-ik",
                "research",
                "骨骼与 IK 结论",
                outputs=("pose",),
                question="冻结设计下骨骼与 IK 如何驱动？",
            ),
            _task("frozen-skin", "verification", "冻结姿态上的蒙皮核对", outputs=("skin",)),
            _task("fixed-paint", "verification", "固定网格上的涂装核对", outputs=("paint",)),
            _task(
                "joint-pose",
                "verification",
                "新姿态下的联合核对",
                outputs=("joint",),
                inputs=("pose", "skin"),
                depends=("skeleton-ik", "frozen-skin"),
            ),
            _task(
                "integrate-creator",
                "integration",
                "同一版创造器",
                outputs=("product",),
                inputs=("joint", "paint"),
                depends=("joint-pose", "fixed-paint"),
            ),
            _task(
                "accept-product",
                "acceptance",
                "客户路径验收",
                outputs=("verdict",),
                inputs=("product",),
                depends=("integrate-creator",),
                covers=covers,
            ),
        ],
    }


def upstream_plan(branches: int = 97) -> dict[str, Any]:
    """One hundred cards, and every unfinished card still waits on one upstream."""
    tasks = [_task("upstream", "research", "唯一上游", outputs=("base",), question="上游结论是什么？")]
    mids: list[str] = []
    outputs: list[str] = []
    for index in range(branches):
        task_id = f"branch-{index:02d}"
        output = f"out-{index:02d}"
        mids.append(task_id)
        outputs.append(output)
        tasks.append(
            _task(task_id, "verification", f"支线 {index}", outputs=(output,), inputs=("base",), depends=("upstream",))
        )
    tasks.append(
        _task(
            "integrate-all",
            "integration",
            "集成",
            outputs=("product",),
            inputs=tuple(outputs),
            depends=tuple(mids),
        )
    )
    tasks.append(
        _task(
            "accept-all",
            "acceptance",
            "验收",
            outputs=("verdict",),
            inputs=("product",),
            depends=("integrate-all",),
            covers=tuple(item["id"] for item in CRITERIA),
        )
    )
    plan = spore_plan()
    plan["project"] = "upstream-only"
    plan["tasks"] = tasks
    return plan


def _service(workspace: Any) -> EngineeringRunService:
    return EngineeringRunService(workspace)


def _publish(service: EngineeringRunService, plan: dict[str, Any] | None = None, key: str = "plan-1") -> dict[str, Any]:
    return service.publish_work_plan(workspace=service.workspace, request_key=key, plan=plan or spore_plan())


def _view(service: EngineeringRunService, **identity: str | None) -> dict[str, Any]:
    return service.work_plan_view(workspace=service.workspace, **identity)


def _claim(
    service: EngineeringRunService,
    digest: str,
    task_id: str,
    attempt: str,
    *,
    slots: int = 4,
    agent: str = "director-a",
    pool: str = "pool-a",
) -> dict[str, Any]:
    return service.claim_work(
        workspace=service.workspace,
        plan_sha256=digest,
        task_id=task_id,
        agent_id=agent,
        pool_id=pool,
        slots=slots,
        attempt_id=attempt,
    )


def _submit(
    service: EngineeringRunService,
    digest: str,
    attempt: str,
    candidate: str = SHA_A,
    ref: str = "cmd:check",
) -> dict[str, Any]:
    return service.submit_work(
        workspace=service.workspace,
        plan_sha256=digest,
        attempt_id=attempt,
        candidate_sha256=candidate,
        evidence=[{"kind": "command", "ref": ref}],
    )


def _approve(service: EngineeringRunService, digest: str, attempt: str) -> dict[str, Any]:
    return service.judge_work(workspace=service.workspace, plan_sha256=digest, attempt_id=attempt, approved=True)


def _pass(service: EngineeringRunService, digest: str, task_id: str, attempt: str, candidate: str = SHA_A) -> None:
    _claim(service, digest, task_id, attempt)
    _submit(service, digest, attempt, candidate)
    _approve(service, digest, attempt)


def _tables(service: EngineeringRunService) -> set[str]:
    with sqlite3.connect(service.store.database_path) as connection:
        return {str(row[0]) for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _restore_legacy_task_tables(service: EngineeringRunService) -> None:
    """Construct the pre-snapshot database layout for upgrade and rollback tests."""
    import json

    schemas = {
        "tasks": "plan_sha256 task_id status candidate_sha256 holder attempt_id evidence_json failure_json updated_at",
        "attempts": "attempt_id plan_sha256 task_id agent_id pool_id slots status workspace candidate_sha256 evidence_json detail_json created_at updated_at",
    }
    with sqlite3.connect(service.store.database_path) as connection:
        if "state_json" not in {r[1] for r in connection.execute("PRAGMA table_info(engineering_work_plans)")}:
            return
        versions = [json.loads(row[0]) for row in connection.execute("SELECT state_json FROM engineering_work_plans")]
        for key, fields in schemas.items():
            columns = fields.split()
            table = "engineering_work_" + key
            connection.execute(f"CREATE TABLE {table} ({','.join(columns)})")
            for version in versions:
                for record in version[key].values():
                    connection.execute(f"INSERT INTO {table} VALUES ({','.join('?' for _ in columns)})",
                                       tuple(record[column] for column in columns))
        connection.execute("ALTER TABLE engineering_work_plans DROP COLUMN state_json")


def _status(service: EngineeringRunService, task_id: str) -> str:
    task = next(item for item in _view(service)["tasks"] if item["id"] == task_id)
    return str(task["status"])


def test_unpublished_plan_has_nothing_claimable_and_direct_run_stays_independent(isolated_workspace: Any) -> None:
    service = _service(isolated_workspace)
    assert _tables(service) == {"runs", "events", "tool_calls"}
    session_id = service.store.create_run(
        RoleRunCommand("direct-run", "director", "修一个函数", isolated_workspace, "direct"),
        scope=PermissionScope((isolated_workspace,), (isolated_workspace,), frozenset({"read_file"}), False),
        limits=RunLimits(1900000000.0, 1000, 1000),
        engine_version="engineering_v2",
        request_key="direct-request",
    )
    assert _tables(service) == {"runs", "events", "tool_calls"}
    view = _view(service)
    assert view["published"] is False
    assert view["claimable"] == []
    assert [item["prompt"] for item in view["questions"]] == list(PROMPTS)
    assert view["questions"][2]["answer"]["mode"] == "unpublished"
    assert service.store.load_run(session_id, workspace=service.workspace)["workflow"] == "direct"


def test_spore_branches_are_claimable_and_integration_waits(isolated_workspace: Any) -> None:
    service = _service(isolated_workspace)
    published = _publish(service)
    view = published["view"]
    assert published["replayed"] is False
    assert [item["id"] for item in view["claimable"]] == ["fixed-paint", "frozen-skin", "skeleton-ik"]
    integration = next(item for item in view["waiting"] if item["id"] == "integrate-creator")
    assert integration["status"] == "blocked"
    assert integration["waiting_on"] == ["joint-pose", "fixed-paint"]
    assert view["acceptance"]["owner"] == "qa"
    assert view["acceptance"]["task_id"] == "accept-product"
    assert view["product_outcome"] == "not_accepted"
    assert view["questions"][2]["answer"]["mode"] == "independent"
    assert view["questions"][0]["answer"]["goal"].startswith("同一只生物")
    restarted = _service(isolated_workspace)
    again = _view(restarted)
    assert again["plan_sha256"] == published["plan_sha256"]
    assert [item["id"] for item in again["claimable"]] == ["fixed-paint", "frozen-skin", "skeleton-ik"]


def test_publish_is_idempotent_and_conflicts_on_a_changed_body(isolated_workspace: Any) -> None:
    service = _service(isolated_workspace)
    first = _publish(service)
    second = _publish(service)
    assert second["replayed"] is True
    assert second["plan_sha256"] == first["plan_sha256"]
    changed = spore_plan()
    changed["pm"]["goal"] = "另一份目标"
    with pytest.raises(ValueError, match="different content"):
        _publish(service, changed)
    with pytest.raises(ValueError, match="different request key"):
        _publish(service, key="plan-2")
    assert _view(service)["plan_sha256"] == first["plan_sha256"]
    other = spore_plan()
    other["project"] = "spore-creator-b"
    _publish(service, other, key="plan-2")
    index = _view(service)
    assert index["claimable"] == []
    assert index["questions"][2]["answer"]["mode"] == "select"
    assert {item["request_key"] for item in index["plans"]} == {"plan-1", "plan-2"}
    chosen = _view(service, request_key="plan-2")
    assert chosen["project"] == "spore-creator-b"
    assert chosen["claimable"]


def test_plan_rejects_missing_criterion_cycle_bad_input_and_shared_boundary(isolated_workspace: Any) -> None:
    service = _service(isolated_workspace)
    missing = spore_plan()
    missing["tasks"][-1]["covers"] = ["edit"]
    cycle = spore_plan()
    cycle["tasks"][0]["depends_on"] = ["frozen-skin"]
    cycle["tasks"][1]["depends_on"] = ["skeleton-ik"]
    incompatible = spore_plan()
    incompatible["tasks"][3]["inputs"] = ["pose", "skin", "paint"]
    shared = spore_plan()
    shared["tasks"][0]["write_boundary"] = "mesh"
    shared["tasks"][1]["write_boundary"] = "mesh"
    exclusive = spore_plan()
    exclusive["tasks"][0]["exclusive_resources"] = ["gpu-a"]
    exclusive["tasks"][2]["exclusive_resources"] = ["gpu-a"]
    with pytest.raises(ValueError, match="every customer completion criterion"):
        _publish(service, missing, key="missing")
    with pytest.raises(ValueError, match="dependency cycle"):
        _publish(service, cycle, key="cycle")
    with pytest.raises(ValueError, match="incompatible input paint"):
        _publish(service, incompatible, key="input")
    with pytest.raises(ValueError, match="write boundary"):
        _publish(service, shared, key="boundary")
    with pytest.raises(ValueError, match="exclusive resource"):
        _publish(service, exclusive, key="resource")
    assert _view(service)["published"] is False


def test_configured_host_pool_rejects_caller_slots_without_admission(isolated_workspace: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KERNELONE_ENGINEERING_SHARED_CAPACITY_ROOT", "/host/shared-capacity")
    service = _service(isolated_workspace)
    digest = _publish(service)["plan_sha256"]
    with pytest.raises(PermissionError, match="caller slots are not authority"):
        _claim(service, digest, "skeleton-ik", "unmanaged")


def test_claims_bind_distinct_runtime_directories_and_replay_keeps_the_first(isolated_workspace: Any) -> None:
    from pathlib import Path

    service = _service(isolated_workspace)
    digest = _publish(service)["plan_sha256"]
    parent = Path(service.workspace).resolve()
    first = _claim(service, digest, "skeleton-ik", "claim-a")
    second = _claim(service, digest, "frozen-skin", "claim-b")
    runtime = parent / ".polaris" / "runtime"
    bound: list[Path] = []
    for result, attempt in ((first, "claim-a"), (second, "claim-b")):
        recorded = next(item for item in result["view"]["attempts"] if item["attempt_id"] == attempt)
        path = Path(result["isolated_workspace"]).resolve()
        assert path == Path(recorded["isolated_workspace"]).resolve()
        assert path != parent
        assert runtime in path.parents
        assert path.is_dir()
        marker = path / "CLAIM.json"
        assert marker.read_text(encoding="utf-8").endswith("\n")
        bound.append(path)
    assert bound[0] != bound[1]
    claims = runtime / "engineering" / "claims"
    assert {item.name for item in claims.iterdir()} == {"claim-a", "claim-b"}
    import json

    with sqlite3.connect(service.store.database_path) as connection:
        raw = connection.execute("SELECT state_json FROM engineering_work_plans WHERE plan_sha256=?", (digest,)).fetchone()[0]
    stored = json.loads(raw)["attempts"]
    assert {item["workspace"] for item in stored.values()} == {str(service.workspace)}
    assert stored["claim-a"]["workspace"] == str(service.workspace)
    marker_bytes = (bound[0] / "CLAIM.json").read_bytes()
    replay = _claim(service, digest, "skeleton-ik", "claim-a")
    assert replay["replayed"] is True
    assert Path(replay["isolated_workspace"]).resolve() == bound[0]
    assert (bound[0] / "CLAIM.json").read_bytes() == marker_bytes
    assert {item.name for item in claims.iterdir()} == {"claim-a", "claim-b"}


def test_one_task_has_one_winner_and_slots_limit_parallel_claims(isolated_workspace: Any) -> None:
    service = _service(isolated_workspace)
    digest = _publish(service)["plan_sha256"]
    barrier = Barrier(2)
    outcomes: list[tuple[str, str]] = []

    def claim(attempt: str) -> None:
        barrier.wait(timeout=5)
        try:
            _claim(service, digest, "skeleton-ik", attempt, slots=2)
        except (WorkspaceBusyError, ValueError) as error:
            outcomes.append(("err", str(error)))
        else:
            outcomes.append(("ok", attempt))

    threads = [Thread(target=claim, args=(f"attempt-{index}",)) for index in (1, 2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert sum(kind == "ok" for kind, _ in outcomes) == 1
    assert _status(service, "skeleton-ik") == "claimed"

    limited = _service(isolated_workspace)
    slots_plan = spore_plan()
    slots_plan["project"] = "slots"
    limited_digest = _publish(limited, slots_plan, key="slots")["plan_sha256"]
    _claim(limited, limited_digest, "skeleton-ik", "slot-1", slots=1, pool="pool-slots")
    with pytest.raises(ValueError, match="capacity exhausted"):
        _claim(limited, limited_digest, "frozen-skin", "slot-2", slots=1, pool="pool-slots")
    roomy = _service(isolated_workspace)
    room_plan = spore_plan()
    room_plan["project"] = "room"
    roomy_digest = _publish(roomy, room_plan, key="room")["plan_sha256"]
    _claim(roomy, roomy_digest, "skeleton-ik", "room-1", slots=2, pool="pool-room")
    second = _claim(roomy, roomy_digest, "frozen-skin", "room-2", slots=2, pool="pool-room")
    assert second["replayed"] is False
    with pytest.raises(ValueError, match="pool slots"):
        _claim(roomy, roomy_digest, "fixed-paint", "room-3", slots=True, pool="pool-room")



def test_one_more_agent_is_pointed_at_the_longest_unfinished_chain(isolated_workspace: Any) -> None:
    """One extra agent should take the ready task on the longest remaining chain, not the first card."""
    plan = {
        "schema": "engineering.work-plan.v1",
        "project": "critical-path",
        "pm": {
            "goal": "客户能编辑并保存",
            "materials": ["冻结设计"],
            "completion_criteria": [{"id": "edit", "statement": "客户能编辑这只生物"}],
        },
        "tasks": [
            _task("leaf", "verification", "短支线核对", outputs=("leaf-out",)),
            _task("spine", "research", "关键链起点", outputs=("spine-out",), question="关键链如何开始？"),
            _task("mid", "verification", "关键链中段", outputs=("mid-out",), inputs=("spine-out",), depends=("spine",)),
            _task("tail", "integration", "关键链集成", outputs=("product",), inputs=("mid-out",), depends=("mid",)),
            _task(
                "accept-product",
                "acceptance",
                "客户路径验收",
                outputs=("verdict",),
                inputs=("product",),
                depends=("tail",),
                covers=("edit",),
            ),
        ],
    }
    view = _publish(_service(isolated_workspace), plan, key="critical")["view"]
    marginal = view["questions"][2]["answer"]
    assert marginal["mode"] == "independent"
    assert marginal["useful"] is True
    assert marginal["task_ids"] == ["spine", "leaf"]
    assert marginal["earlier_delivery"].startswith("先领取「关键链起点」")
    assert "最长未完成依赖链" in marginal["earlier_delivery"]
    assert "短支线核对" in marginal["earlier_delivery"]


def test_hundred_cards_still_wait_on_one_upstream(isolated_workspace: Any) -> None:
    service = _service(isolated_workspace)
    view = _publish(service, upstream_plan(), key="hundred")["view"]
    assert len(view["pm"]["completion_criteria"]) == 4
    assert [item["id"] for item in view["claimable"]] == ["upstream"]
    marginal = view["questions"][2]["answer"]
    assert marginal["mode"] == "upstream"
    assert marginal["task_ids"] == ["upstream"]
    assert marginal["useful"] is True
    blocked = next(item for item in view["waiting"] if item["id"] == "integrate-all")
    assert blocked["status"] == "blocked"
    assert "branch-00" in blocked["waiting_on"]


def test_declaration_cannot_approve_and_acceptance_must_match_integration(isolated_workspace: Any) -> None:
    service = _service(isolated_workspace)
    digest = _publish(service)["plan_sha256"]
    _claim(service, digest, "skeleton-ik", "declare")
    with pytest.raises(ValueError, match="command, artifact or observation"):
        service.submit_work(
            workspace=service.workspace,
            plan_sha256=digest,
            attempt_id="declare",
            candidate_sha256=SHA_A,
            evidence=[{"kind": "declaration", "ref": "我做完了"}],
        )
    service.reconcile_work_attempt(
        workspace=service.workspace, plan_sha256=digest, attempt_id="declare", observation="no_effect"
    )
    _pass(service, digest, "skeleton-ik", "pass-skeleton")
    _pass(service, digest, "frozen-skin", "pass-skin")
    _pass(service, digest, "fixed-paint", "pass-paint")
    _pass(service, digest, "joint-pose", "pass-joint")
    _claim(service, digest, "integrate-creator", "integrate")
    _submit(service, digest, "integrate", SHA_A, "cmd:integrate")
    rejected = service.judge_work(
        workspace=service.workspace,
        plan_sha256=digest,
        attempt_id="integrate",
        approved=False,
        located_task_ids=["fixed-paint", "joint-pose"],
    )
    failure = next(item for item in rejected["view"]["waiting"] if item["id"] == "integrate-creator")
    assert failure["status"] == "rejected"
    assert failure["failure"]["located_task_ids"] == ["fixed-paint", "joint-pose"]
    assert _status(service, "fixed-paint") == "accepted"
    assert _status(service, "skeleton-ik") == "accepted"
    reopened = service.reopen_work_task(workspace=service.workspace, plan_sha256=digest, task_id="integrate-creator")
    assert any(item["id"] == "integrate-creator" for item in reopened["view"]["claimable"])
    assert _status(service, "integrate-creator") == "ready"
    _claim(service, digest, "integrate-creator", "integrate-2")
    _submit(service, digest, "integrate-2", SHA_A, "cmd:integrate-2")
    _approve(service, digest, "integrate-2")
    _claim(service, digest, "accept-product", "accept-wrong")
    _submit(service, digest, "accept-wrong", SHA_B, "cmd:accept")
    findings = [{"criterion_id": item["id"], "deed_ref": "cmd:accept"} for item in CRITERIA]
    with pytest.raises(ValueError, match="accepted integration candidate"):
        service.judge_work(
            workspace=service.workspace,
            plan_sha256=digest,
            attempt_id="accept-wrong",
            approved=True,
            findings=findings,
        )
    assert _status(service, "accept-product") == "submitted"
    with pytest.raises(PermissionError, match="plan operator"):
        judge_work(
            service.store,
            plan_sha256=digest,
            attempt_id="accept-wrong",
            actor="director",  # type: ignore[arg-type]
            approved=True,
            findings=tuple(findings),
        )
    service.judge_work(
        workspace=service.workspace,
        plan_sha256=digest,
        attempt_id="accept-wrong",
        approved=False,
    )
    service.reopen_work_task(workspace=service.workspace, plan_sha256=digest, task_id="accept-product")
    _claim(service, digest, "accept-product", "accept-ok")
    _submit(service, digest, "accept-ok", SHA_A, "cmd:accept-ok")
    matched = [{"criterion_id": item["id"], "deed_ref": "cmd:accept-ok"} for item in CRITERIA]
    accepted = service.judge_work(
        workspace=service.workspace,
        plan_sha256=digest,
        attempt_id="accept-ok",
        approved=True,
        findings=matched,
    )
    assert accepted["view"]["plan_outcome"] == "accepted"
    assert accepted["view"]["product_outcome"] == "unverified"
    assert accepted["view"]["acceptance"]["independent_qa"]["source"] == "operator"
    assert accepted["view"]["acceptance"]["independent_qa"]["status"] == "unverified"
    assert accepted["view"]["claimable"] == []
    assert accepted["view"]["questions"][2]["answer"]["mode"] == "complete"
    assert "客户完成标准已由当前候选满足" not in accepted["view"]["questions"][2]["answer"]["earlier_delivery"]
    _restore_legacy_task_tables(service)
    with sqlite3.connect(service.store.database_path) as connection:
        connection.execute("UPDATE engineering_work_attempts SET detail_json='{}' WHERE attempt_id='accept-ok'")
    historical = _view(service, plan_sha256=digest)
    assert historical["plan_outcome"] == "accepted" and historical["product_outcome"] == "unverified"
    assert historical["acceptance"]["independent_qa"]["source"] == "unknown"


def test_late_submit_and_unknown_attempt_do_not_invent_a_new_holder(isolated_workspace: Any) -> None:
    service = _service(isolated_workspace)
    digest = _publish(service)["plan_sha256"]
    _claim(service, digest, "skeleton-ik", "live")
    service.reconcile_work_attempt(
        workspace=service.workspace, plan_sha256=digest, attempt_id="live", observation="no_effect"
    )
    late = _submit(service, digest, "live")
    assert late["applied"] is False
    assert late["reason"] == "late_attempt"
    assert _status(service, "skeleton-ik") == "ready"
    _claim(service, digest, "skeleton-ik", "lost")
    service.reconcile_work_attempt(
        workspace=service.workspace, plan_sha256=digest, attempt_id="lost", observation="unknown"
    )
    with pytest.raises(ValueError, match="not claimable"):
        _claim(service, digest, "skeleton-ik", "replacement")
    assert _status(service, "skeleton-ik") == "unknown"
    service.reconcile_work_attempt(
        workspace=service.workspace, plan_sha256=digest, attempt_id="lost", observation="release_unknown"
    )
    released = _claim(service, digest, "skeleton-ik", "replacement")
    assert released["replayed"] is False
    assert _status(service, "skeleton-ik") == "claimed"


async def test_http_snapshot_publishes_without_starting_a_direct_run(
    isolated_workspace: Any, scripted_provider: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polaris.delivery.http.tests.test_engineering_runs import _app, _client, _settings

    app = _app(_settings(isolated_workspace), scripted_provider, monkeypatch)
    async with _client(app) as client:
        empty = await client.get("/v2/engineering/work-plans", params={"workspace": str(isolated_workspace)})
        assert empty.status_code == 200
        assert empty.json()["published"] is False
        assert empty.json()["claimable"] == []
        body = {"workspace": str(isolated_workspace), "request_key": "plan-http", "plan": spore_plan()}
        published = await client.post("/v2/engineering/work-plans", json=body)
        assert published.status_code == 200
        assert published.json()["replayed"] is False
        replay = await client.post("/v2/engineering/work-plans", json=body)
        assert replay.status_code == 200
        assert replay.json()["replayed"] is True
        changed = spore_plan()
        changed["pm"]["goal"] = "换一份目标"
        conflict = await client.post(
            "/v2/engineering/work-plans",
            json={"workspace": str(isolated_workspace), "request_key": "plan-http", "plan": changed},
        )
        assert conflict.status_code == 409
        invalid = await client.post(
            "/v2/engineering/work-plans",
            json={"workspace": str(isolated_workspace), "request_key": "bad", "plan": {"schema": "nope"}},
        )
        assert invalid.status_code == 422
        current = await client.get("/v2/engineering/runs/current", params={"workspace": str(isolated_workspace)})
        assert current.status_code == 200
        assert current.json() is None


async def test_published_plan_stays_readable_while_a_direct_run_holds_the_writer_lock(
    isolated_workspace: Any, scripted_provider: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polaris.delivery.http.tests.test_engineering_runs import _app, _client, _settings

    service = _service(isolated_workspace)
    digest = _publish(service)["plan_sha256"]
    expected = {"skeleton-ik", "frozen-skin", "fixed-paint"}
    app = _app(_settings(isolated_workspace), scripted_provider, monkeypatch)
    async with _client(app) as client:
        with service.store.acquire_workspace(service.workspace):
            with pytest.raises(WorkspaceBusyError), service.store.acquire_workspace(service.workspace):
                pass
            view = service.work_plan_view(workspace=service.workspace)
            response = await client.get("/v2/engineering/work-plans", params={"workspace": str(isolated_workspace)})
    assert response.status_code == 200
    body = response.json()
    assert view["published"] is True
    assert view["plan_sha256"] == digest
    assert body["plan_sha256"] == digest
    assert {item["id"] for item in view["claimable"]} == expected
    assert {item["id"] for item in body["claimable"]} == expected
    assert [item["prompt"] for item in body["questions"]] == list(PROMPTS)


def test_work_plan_snapshot_keeps_accepted_tasks_and_attempt_history(isolated_workspace: Any) -> None:
    service = _service(isolated_workspace)
    digest = _publish(service)["plan_sha256"]
    claimed = service.claim_work(
        workspace=service.workspace,
        plan_sha256=digest,
        task_id="skeleton-ik",
        agent_id="alpha",
        attempt_id="alpha-1",
        pool_id="shared",
        slots=4,
        subscription_observed=True,
        subscription_remainder=2,
    )["view"]
    assert claimed["capacity"]["reserved"] == 1
    assert claimed["capacity"]["occupied"] is None
    _submit(service, digest, "alpha-1")
    _approve(service, digest, "alpha-1")
    view = _view(service, request_key="plan-1", plan_sha256=digest)
    task = next(task for task in view["tasks"] if task["id"] == "skeleton-ik")
    assert {task["id"] for task in view["tasks"]} == {task["id"] for task in spore_plan()["tasks"]}
    assert (task["status"], task["holder"], task["attempt_id"], task["candidate_sha256"]) == (
        "accepted",
        "alpha",
        "alpha-1",
        SHA_A,
    )
    joint = next(task for task in view["tasks"] if task["id"] == "joint-pose")
    assert joint["depends_on"] == ["skeleton-ik", "frozen-skin"]
    assert joint["waiting_on"] == ["frozen-skin"]
    assert joint["package"] and joint["deliverable"]
    (attempt,) = view["attempts"]
    assert (attempt["attempt_id"], attempt["pool_id"], attempt["agent_id"]) == ("alpha-1", "shared", "alpha")
    assert [step["status"] for step in attempt["transitions"]] == ["reserved", "submitted", "accepted"]
    assert [step["from"] for step in attempt["transitions"]] == [None, "reserved", "submitted"]
    assert [step["task_status"] for step in attempt["transitions"]] == ["claimed", "submitted", "accepted"]
    assert [step["task_from"] for step in attempt["transitions"]] == [None, "claimed", "submitted"]
    assert [step["at"] for step in attempt["transitions"]] == sorted(step["at"] for step in attempt["transitions"])
    assert attempt["candidate_sha256"] == SHA_A
    (pool,) = view["capacity"]["pools"]
    assert (pool["reserved"], pool["offered_slots"], pool["effective_limit_at_claim"]) == (0, 4, 2)
    assert pool["subscription_remainder_at_claim"] == 2
    assert view["capacity"]["dispatchable"] is None
    assert view["starts"]["confirmed"] == 0
    assert view["starts"]["local_upper_bound"] == 0
    assert view["starts"]["unknown"][0]["source"] == "没有已授权的空闲执行者"
    assert view["workspace"] == str(service.workspace)
    assert view["revision"] == 4


def test_unreadable_worker_grant_keeps_start_count_unknown(
    isolated_workspace: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(isolated_workspace)
    _publish(service)

    def denied(_workspace: Any) -> list[Any]:
        raise PermissionError("host worker grant is unreadable")

    monkeypatch.setattr(
        "polaris.cells.roles.runtime.internal.engineering_work_worker_policy.auto_claim_grants_for_workspace",
        denied,
    )
    view = _view(service)
    assert view["starts"]["confirmed"] is None
    assert view["starts"]["pairs"] == []
    assert "PermissionError" in view["starts"]["unknown"][0]["source"]


def test_work_plan_selector_checks_both_version_identities_and_keeps_histories_separate(
    isolated_workspace: Any,
) -> None:
    service = _service(isolated_workspace)
    first = _publish(service)["plan_sha256"]
    _claim(service, first, "skeleton-ik", "only-first")
    another = spore_plan()
    another["project"] = "other-version"
    second = _publish(service, another, "plan-2")["plan_sha256"]
    with pytest.raises(KeyError):
        _view(service, plan_sha256=first, request_key="plan-2")
    index = _view(service)
    assert index["plan_sha256"] is None and index["tasks"] == [] and index["attempts"] == []
    assert index["catalog_revision"] == 2
    assert [item["request_key"] for item in index["plans"]] == ["plan-1", "plan-2"]
    selected = _view(service, plan_sha256=second, request_key="plan-2")
    assert selected["attempts"] == [] and selected["capacity"]["pools"] == []
    assert selected["plans"] == index["plans"]


def test_unknown_slot_stays_held_until_explicit_release(isolated_workspace: Any) -> None:
    service = _service(isolated_workspace)
    digest = _publish(service)["plan_sha256"]
    _claim(service, digest, "skeleton-ik", "lost-slot", slots=1)
    service.reconcile_work_attempt(
        workspace=service.workspace, plan_sha256=digest, attempt_id="lost-slot", observation="unknown"
    )
    with pytest.raises(ValueError, match="capacity exhausted"):
        _claim(service, digest, "fixed-paint", "other-task", slots=1)
    unknown = _view(service)["capacity"]["pools"][0]
    assert unknown["unknown_holds"] == 1
    assert unknown["subscription_remainder_at_claim"] is None
    service.reconcile_work_attempt(
        workspace=service.workspace, plan_sha256=digest, attempt_id="lost-slot", observation="release_unknown"
    )
    assert not _claim(service, digest, "fixed-paint", "other-task", slots=1)["replayed"]


async def test_work_plan_push_is_postcommit_versioned_and_bounded(isolated_workspace: Any) -> None:
    import asyncio

    from polaris.delivery.ws.engineering_events import engineering_event_envelope
    from polaris.delivery.ws.runtime_subjects import V2_CHANNEL_TO_SUBJECT

    events = []

    async def publish(event: dict[str, Any]) -> bool:
        events.append(engineering_event_envelope(event))
        return True

    service = EngineeringRunService(isolated_workspace, event_publisher=publish)
    digest = (await asyncio.to_thread(_publish, service))["plan_sha256"]
    await asyncio.to_thread(_publish, service)
    await asyncio.to_thread(_claim, service, digest, "skeleton-ik", "held")
    with pytest.raises(ValueError):
        await asyncio.to_thread(_claim, service, digest, "skeleton-ik", "loser")
    await service.flush_events()
    assert len(events) == 2
    subject, latest = events[-1]
    assert V2_CHANNEL_TO_SUBJECT["status.work_plan"] == "status.work_plan"
    assert subject == f"hp.runtime.{latest.workspace_key}.status.work_plan"
    assert (latest.channel, latest.kind, latest.run_id) == ("status.work_plan", "work_plan.changed", "")
    assert latest.payload["view"] == _view(service)
    assert latest.payload["requires_snapshot"] is False
    assert latest.payload["revision"] == 2
    assert latest.payload["request_key"] == "plan-1"
    assert latest.event_id != events[0][1].event_id
    assert service.current_session_id(workspace=service.workspace) is None

    large = spore_plan()
    large["pm"]["goal"] = "庞" * 180_000
    large_sha = _publish(service, large, "large")["plan_sha256"]
    await service.flush_events()
    import base64
    import gzip
    import json
    from hashlib import shake_256

    frame = events[-1][1].payload
    assert frame["plan_sha256"] == large_sha and frame["requires_snapshot"] is False
    assert frame["view_encoding"] == "gzip+base64" and "view" not in frame
    raw = gzip.decompress(base64.b64decode(frame["encoded_view"], validate=True))
    assert len(raw) == frame["view_bytes"] and json.loads(raw) == _view(service, plan_sha256=large_sha)

    large["pm"]["goal"] = shake_256(b"project-facts").hexdigest(262144)
    large_sha = _publish(service, large, "larger")["plan_sha256"]
    await service.flush_events()
    notice = events[-1][1]
    assert notice.payload["plan_sha256"] == large_sha
    assert notice.payload["catalog_revision"] == 3
    assert notice.payload["requires_snapshot"] is True
    assert notice.payload["reason"] == "projection_too_large" and "view" not in notice.payload
    assert _view(service, plan_sha256=large_sha)["pm"]["goal"] == large["pm"]["goal"]


def test_new_work_plan_versions_keep_single_durable_snapshot(isolated_workspace: Any) -> None:
    import json

    service = _service(isolated_workspace)
    digest = _publish(service)["plan_sha256"]
    _claim(service, digest, "skeleton-ik", "snapshot-attempt")
    assert not _tables(service) & {"engineering_work_attempts", "engineering_work_tasks"}
    with sqlite3.connect(service.store.database_path) as connection:
        raw, revision = connection.execute(
            "SELECT state_json,revision FROM engineering_work_plans WHERE plan_sha256=?", (digest,)
        ).fetchone()
    snapshot = json.loads(raw)
    assert snapshot["tasks"]["skeleton-ik"]["attempt_id"] == "snapshot-attempt"
    assert snapshot["attempts"]["snapshot-attempt"]["status"] == "reserved"
    assert _view(_service(isolated_workspace), plan_sha256=digest)["revision"] == revision == 2



def test_two_legacy_versions_keep_each_original_task_attempt_and_receipt(isolated_workspace: Any) -> None:
    import json

    owner = _service(isolated_workspace)
    first = _publish(owner)["plan_sha256"]
    second = _publish(owner, {**spore_plan(), "project": "next"}, key="second")["plan_sha256"]
    _pass(owner, first, "skeleton-ik", "approved-first")
    _claim(owner, second, "fixed-paint", "no-result", pool="old")
    owner.reconcile_work_attempt(workspace=isolated_workspace, plan_sha256=second, attempt_id="no-result", observation="unknown")
    _submit(owner, second, "no-result", ref="observation:迟到证据")
    _restore_legacy_task_tables(owner)
    with sqlite3.connect(owner.store.database_path) as connection:
        connection.row_factory = sqlite3.Row
        originals = {
            key: {
                kind: {row[id_field]: dict(row) for row in connection.execute(
                    f"SELECT * FROM engineering_work_{kind} WHERE plan_sha256=?", (key,)
                )} for kind, id_field in (("tasks", "task_id"), ("attempts", "attempt_id"))
            } for key in (first, second)
        }
    snapshot = _view(_service(isolated_workspace), plan_sha256=second)
    assert snapshot["attempts"][0]["status"] == "unknown"
    with sqlite3.connect(owner.store.database_path) as connection:
        for key, state in connection.execute("SELECT plan_sha256,state_json FROM engineering_work_plans"):
            assert json.loads(state) == originals[key]


def test_local_pool_capacity_and_attempt_identity_stay_workspace_wide_across_versions(isolated_workspace: Any) -> None:
    owner = _service(isolated_workspace)
    first = _publish(owner)["plan_sha256"]
    second = _publish(owner, {**spore_plan(), "project": "second"}, key="second")["plan_sha256"]
    _claim(owner, first, "skeleton-ik", "with.dot", slots=1)
    with pytest.raises(ValueError, match="capacity exhausted"):
        _claim(owner, second, "fixed-paint", "other", slots=1)
    with pytest.raises(EngineeringSessionConflictError):
        _claim(owner, second, "fixed-paint", "with.dot", pool="other-pool")
    _submit(owner, first, "with.dot")
    assert not _claim(owner, second, "fixed-paint", "other", slots=1)["replayed"]


def test_orphaned_legacy_attempt_aborts_migration_without_changing_evidence(isolated_workspace: Any) -> None:
    service = _service(isolated_workspace)
    digest = _publish(service)["plan_sha256"]
    _claim(service, digest, "skeleton-ik", "orphan")
    _restore_legacy_task_tables(service)
    with sqlite3.connect(service.store.database_path) as connection:
        connection.execute("UPDATE engineering_work_attempts SET plan_sha256='missing-version' WHERE attempt_id='orphan'")
    with pytest.raises(ValueError, match="orphan"):
        _view(service, plan_sha256=digest)
    with sqlite3.connect(service.store.database_path) as connection:
        assert "state_json" not in {r[1] for r in connection.execute("PRAGMA table_info(engineering_work_plans)")}
        assert connection.execute("SELECT plan_sha256 FROM engineering_work_attempts").fetchone()[0] == "missing-version"


def test_legacy_attempts_preserve_unknown_offer_and_history(isolated_workspace: Any) -> None:
    service = _service(isolated_workspace)
    digest = _publish(service)["plan_sha256"]
    _claim(service, digest, "skeleton-ik", "before-upgrade", slots=3)
    _restore_legacy_task_tables(service)
    with sqlite3.connect(service.store.database_path) as connection:
        connection.execute("ALTER TABLE engineering_work_plans DROP COLUMN revision")
        connection.execute("UPDATE engineering_work_attempts SET detail_json='{}'")
    reopened = _service(isolated_workspace)
    view = _view(reopened, plan_sha256=digest)
    (legacy,) = view["attempts"]
    assert legacy["status"] == "reserved" and legacy["effective_limit_at_claim"] == 3
    assert legacy["offered_slots"] is None and legacy["subscription_remainder_at_claim"] is None
    assert legacy["transitions"] == []
    submitted = _submit(reopened, digest, "before-upgrade")["view"]
    assert submitted["revision"] == view["revision"] + 1
    assert [row["kind"] for row in submitted["attempts"][0]["transitions"]] == ["submitted"]
    with sqlite3.connect(service.store.database_path) as connection:
        assert connection.execute("SELECT status FROM engineering_work_attempts WHERE attempt_id='before-upgrade'").fetchone()[0] == "reserved"
        with pytest.raises(sqlite3.IntegrityError, match="frozen"):
            connection.execute("UPDATE engineering_work_tasks SET holder='late-writer'")



async def test_failed_plan_publication_preserves_committed_state_and_next_revision(isolated_workspace: Any) -> None:
    revisions: list[int] = []

    async def publish(event: dict[str, Any]) -> bool:
        revisions.append(event["payload"]["revision"])
        return len(revisions) > 1

    service = EngineeringRunService(isolated_workspace, event_publisher=publish)
    digest = _publish(service)["plan_sha256"]
    await service.flush_events()
    assert service.event_delivery_error and digest in service.event_delivery_error
    assert _view(service)["revision"] == 1
    assert _publish(service)["replayed"]
    _claim(service, digest, "skeleton-ik", "only-once")
    await service.flush_events()
    assert revisions == [1, 2]
    assert len(_view(service)["attempts"]) == 1


def test_work_plan_bridge_rejects_a_foreign_nested_projection(isolated_workspace: Any) -> None:
    from polaris.delivery.ws.engineering_events import engineering_event_envelope

    service = _service(isolated_workspace)
    view = _publish(service)["view"]
    identity = {
        key: view[key] for key in ("workspace", "request_key", "plan_sha256", "revision", "project", "catalog_revision")
    }
    with pytest.raises(ValueError, match="identity"):
        engineering_event_envelope(
            {
                "kind": "work_plan.changed",
                "workspace": str(service.workspace),
                "created_at": 1.0,
                "payload": {**identity, "requires_snapshot": False, "view": {**view, "workspace": "/foreign"}},
            }
        )


async def test_http_plan_write_keeps_the_host_loop_free_and_publishes_from_worker(
    isolated_workspace: Any, scripted_provider: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    from threading import get_ident

    from polaris.delivery.http.tests.test_engineering_runs import _app, _client, _settings

    app = _app(_settings(isolated_workspace), scripted_provider, monkeypatch)
    frames: list[dict[str, Any]] = []

    async def collect(event: dict[str, Any]) -> bool:
        frames.append(event["payload"])
        return True

    service = await asyncio.to_thread(EngineeringRunService, isolated_workspace, event_publisher=collect)
    app.state.engineering_run_service = service
    write_threads = []
    original = service.publish_work_plan

    def publish(**arguments: Any) -> dict[str, Any]:
        write_threads.append(get_ident())
        return original(**arguments)

    monkeypatch.setattr(service, "publish_work_plan", publish)
    async with _client(app) as http:
        response = await http.post(
            "/v2/engineering/work-plans",
            json={"workspace": str(isolated_workspace), "request_key": "worker-plan", "plan": spore_plan()},
        )
    assert response.status_code == 200
    assert len(write_threads) == 1 and write_threads[0] != get_ident()
    await service.flush_events()
    assert [frame["view"] for frame in frames] == [response.json()["view"]]


def test_work_plan_snapshot_exposes_persisted_times_for_promoted_dependencies(isolated_workspace: Any) -> None:
    service = _service(isolated_workspace)
    digest = _publish(service)["plan_sha256"]
    _pass(service, digest, "skeleton-ik", "skeleton")
    _pass(service, digest, "frozen-skin", "skin")
    view = _view(service)
    promoted = next(task for task in view["tasks"] if task["id"] == "joint-pose")
    with sqlite3.connect(service.store.database_path) as connection:
        (published_at,) = connection.execute(
            "SELECT created_at FROM engineering_work_plans WHERE plan_sha256=?", (digest,)
        ).fetchone()
        (updated_at,) = connection.execute(
            "SELECT json_extract(state_json, '$.tasks.\"joint-pose\".updated_at') FROM engineering_work_plans WHERE plan_sha256=?", (digest,)
        ).fetchone()
    assert promoted["status"] == "ready"
    assert (view["published_at"], promoted["updated_at"]) == (published_at, updated_at)


def test_pure_work_plan_projection_keeps_existing_capacity_fields() -> None:
    from polaris.cells.roles.runtime.internal.engineering_work_plan import empty_work_view, project_work

    assert empty_work_view()["capacity"]["reserved"] == 0
    definition = spore_plan()
    states = {task["id"]: {"status": "blocked" if task["depends_on"] else "ready"} for task in definition["tasks"]}
    states["skeleton-ik"]["status"] = "claimed"
    view = project_work(definition, states, request_key="pure")
    assert view["capacity"]["reserved"] == 1
    assert view["capacity"]["occupied"] is None


@pytest.mark.parametrize("wrong_artifact", [False, True])
async def test_independent_plan_qa_binds_native_report_current_artifact_and_frozen_criteria(
    isolated_workspace: Any, scripted_provider: Any, monkeypatch: pytest.MonkeyPatch, wrong_artifact: bool
) -> None:
    import hashlib
    import time

    from polaris.cells.roles.runtime.tests.test_engineering_qa import _calls, _scope, _text
    from polaris.delivery.http.tests.test_engineering_runs import _app, _client, _settings

    (isolated_workspace / "value.txt").write_text("2", encoding="utf-8")
    candidate = hashlib.sha256(b"wrong bytes" if wrong_artifact else b"2").hexdigest()
    scripted_provider.client("openai", isolated_workspace, monkeypatch)
    plan_pushes: list[dict[str, Any]] = []

    async def observe_push(event: dict[str, Any]) -> bool:
        if event["kind"] == "work_plan.changed" and "view" in event["payload"]:
            plan_pushes.append(event["payload"]["view"])
        return True

    service = EngineeringRunService(
        isolated_workspace,
        require_qa=True,
        permission_resolver=lambda _row: _scope(isolated_workspace),
        event_publisher=observe_push,
    )
    definition = spore_plan()
    definition["pm"]["completion_criteria"] = [{"id": "value", "statement": "The artifact contains 2."}]
    definition["tasks"][-1]["covers"] = ["value"]
    digest = _publish(service, definition)["plan_sha256"]
    for task_id in ("skeleton-ik", "frozen-skin", "fixed-paint", "joint-pose"):
        _pass(service, digest, task_id, task_id)
    for task_id in ("integrate-creator", "accept-product"):
        _claim(service, digest, task_id, task_id)
        service.submit_work(
            workspace=isolated_workspace,
            plan_sha256=digest,
            attempt_id=task_id,
            candidate_sha256=candidate,
            evidence=[{"kind": "artifact", "ref": "workspace:value.txt"}],
        )
        if task_id == "integrate-creator":
            _approve(service, digest, task_id)
    app = _app(_settings(isolated_workspace), scripted_provider, monkeypatch)
    app.state.engineering_run_service = service
    url = f"/v2/engineering/work-plans/{digest}/attempts/accept-product"
    async with _client(app) as http:
        prepared = await http.get(url + "/qa-request")
        assert prepared.status_code == 200, prepared.text
        request = prepared.json()
        assert request["candidate_sha256"] == candidate
        assert request["candidate_artifacts"] == ["value.txt"]
        wrong = await http.post(
            url + "/independent-qa", json={"workspace": str(isolated_workspace), "session_id": "no-such-run"}
        )
        assert wrong.status_code in {404, 422}
        spoofed = await http.post(
            url + "/independent-qa",
            json={"workspace": str(isolated_workspace), "session_id": "no-such-run", "approved": True},
        )
        assert spoofed.status_code == 422
        scripted_provider.enqueue_json(_text("Ready for the independent reviewer."))
        scripted_provider.enqueue_json(_calls(("qa-read", "read_file", {"file": "value.txt"})))
        scripted_provider.enqueue_json(
            _calls(
                (
                    "qa-proof",
                    "report_review",
                    {
                        "approved": True,
                        "feedback": "Read the candidate file and checked the criterion.",
                        "clause_findings": [
                            {"clause": request["criteria"][0]["clause"], "status": "pass", "evidence": "qa-read"}
                        ],
                    },
                )
            )
        )
        command = RoleRunCommand(
            "real-plan-qa",
            "director",
            request["instruction"],
            isolated_workspace,
            required_checks=(
                "python3 -c \"from pathlib import Path; assert Path('value.txt').read_text(encoding='utf-8')=='2'\"",
            ),
        )
        await service.start(
            command,
            scope=_scope(isolated_workspace),
            limits=RunLimits(time.time() + 45, 1_000_000, 64_000),
            request_key=request["request_key"],
        )
        await service.wait("real-plan-qa", workspace=isolated_workspace)
        session = service.snapshot("real-plan-qa", workspace=isolated_workspace)
        assert session["qa_verdict"] == "approved", session
        result = await http.post(
            url + "/independent-qa", json={"workspace": str(isolated_workspace), "session_id": "real-plan-qa"}
        )
        if wrong_artifact:
            assert result.status_code == 422 and "candidate digest" in result.json()["detail"]
            assert _view(service, plan_sha256=digest)["product_outcome"] != "accepted"
            return
        assert result.status_code == 200, result.text
        accepted = result.json()["view"]
        qa = accepted["acceptance"]["independent_qa"]
        assert accepted["product_outcome"] == "accepted"
        assert (qa["status"], qa["source"], qa["candidate_sha256"], qa["session_id"]) == (
            "verified",
            "engineering_run",
            candidate,
            "real-plan-qa",
        )
        assert qa["review_event_seq"] > 0
        drilldown = await http.get(
            f"/v2/engineering/runs/{qa['session_id']}", params={"workspace": str(isolated_workspace)}
        )
        assert drilldown.status_code == 200 and drilldown.json()["session_id"] == qa["session_id"]
        assert drilldown.json()["qa_verdict"] == "approved"
        foreign_run = await http.get(
            f"/v2/engineering/runs/{qa['session_id']}", params={"workspace": str(isolated_workspace / "other")}
        )
        assert foreign_run.status_code == 403
        assert _view(service)["acceptance"]["independent_qa"] == qa
        await service.flush_events()
        assert plan_pushes[-1] == accepted
        other = {**definition, "project": "other-same-artifact"}
        other_sha = _publish(service, other, "another-native-plan")["plan_sha256"]
        for task_id in ("skeleton-ik", "frozen-skin", "fixed-paint", "joint-pose"):
            _pass(service, other_sha, task_id, "other-" + task_id)
        for task_id in ("integrate-creator", "accept-product"):
            attempt_id = "other-" + task_id
            _claim(service, other_sha, task_id, attempt_id)
            service.submit_work(
                workspace=isolated_workspace,
                plan_sha256=other_sha,
                attempt_id=attempt_id,
                candidate_sha256=candidate,
                evidence=[{"kind": "artifact", "ref": "workspace:value.txt"}],
            )
            if task_id == "integrate-creator":
                _approve(service, other_sha, attempt_id)
        unrelated = await http.post(
            f"/v2/engineering/work-plans/{other_sha}/attempts/other-accept-product/independent-qa",
            json={"workspace": str(isolated_workspace), "session_id": "real-plan-qa"},
        )
        assert unrelated.status_code == 422 and "not bound" in unrelated.json()["detail"]
        assert _view(service, plan_sha256=other_sha)["product_outcome"] != "accepted"
        replay = await http.post(
            url + "/independent-qa", json={"workspace": str(isolated_workspace), "session_id": "real-plan-qa"}
        )
        assert replay.json()["replayed"] and replay.json()["view"]["revision"] == accepted["revision"]
        (isolated_workspace / "value.txt").write_text("changed", encoding="utf-8")
        stale = _view(service, plan_sha256=digest)
        assert stale["plan_outcome"] == "accepted" and stale["product_outcome"] == "unverified"
        assert stale["acceptance"]["independent_qa"]["status"] == "stale"
        mismatch = await http.post(
            url + "/independent-qa", json={"workspace": str(isolated_workspace), "session_id": "real-plan-qa"}
        )
        assert mismatch.status_code in {409, 422}


async def test_from_goal_endpoint_restricts_client_input_and_passes_host_deadline(
    isolated_workspace: Any, scripted_provider: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polaris.delivery.http.tests.test_engineering_runs import _app, _client, _settings

    settings = _settings(isolated_workspace)
    app = _app(settings, scripted_provider, monkeypatch)
    owner = app.state.engineering_run_service
    seen = []

    async def author(**arguments: Any) -> dict[str, Any]:
        seen.append(arguments)
        return {"planning": {"source": "test-host"}}

    async with _client(app) as http:
        url = "/v2/engineering/work-plans/from-goal"
        body = {
            "workspace": str(isolated_workspace),
            "request_key": "authored",
            "project": "project",
            "goal": "按目标规划",
            "materials": ["提交说明"],
        }
        unknown = await http.post(url, json={**body, "model": "self-selected", "plan": {}})
        assert unknown.status_code == 422
        monkeypatch.setattr(owner, "author_work_plan", author)
        denied = await http.post(url, json={**body, "workspace": str(isolated_workspace / "other")})
        assert denied.status_code == 403 and not seen
        response = await http.post(url, json=body)
        assert response.status_code == 200 and len(seen) == 1
        command = seen[0]
        assert command["workspace"] == isolated_workspace and command["materials"] == ("提交说明",)
        assert command["limits"].max_output_bytes == settings.server.engineering_max_output_bytes
        assert command["limits"].max_tool_output_bytes == settings.server.engineering_max_tool_output_bytes


async def test_managed_pool_claim_uses_canonical_host_limit_and_pushes_settled_counts(isolated_workspace: Any) -> None:
    from pathlib import Path
    from tempfile import TemporaryDirectory

    from polaris.cells.roles.runtime.public import engineering_service
    from polaris.infrastructure.db.adapters.sqlite_adapter import SqliteAdapter
    from polaris.kernelone.resource.shared_capacity import SharedCapacityStore
    from polaris.kernelone.tests.test_shared_capacity import policy

    assert hasattr(engineering_service, "EngineeringCapacityAdmission"), (
        "workspace owner must use a configured shared pool"
    )
    with TemporaryDirectory(prefix="polaris-test-private-pool-") as temporary:
        root = Path(temporary)
        policy(root, limit=1)
        physical = SharedCapacityStore.provision(root, sqlite_adapter=SqliteAdapter())
        admission = engineering_service.EngineeringCapacityAdmission(physical)
        pushes: list[dict[str, Any]] = []

        async def collect(event: dict[str, Any]) -> bool:
            if event["kind"] == "work_plan.changed":
                pushes.append(event["payload"]["view"])
            return True

        service = EngineeringRunService(isolated_workspace, capacity_admission=admission, event_publisher=collect)
        digest = _publish(service)["plan_sha256"]
        _claim(service, digest, "skeleton-ik", "cpu-one", pool="coding", slots=256)
        with pytest.raises(ValueError, match="capacity exhausted"):
            _claim(service, digest, "fixed-paint", "cpu-blocked", pool="qa", slots=256)
        await service.flush_events()
        held = pushes[-1]
        assert held["attempts"][0]["pool_id"] == "gpu-physical"
        assert held["attempts"][0]["effective_limit_at_claim"] == 1
        assert held["capacity"]["local_upper_bound"] == 0
        _submit(service, digest, "cpu-one")
        await service.flush_events()
        assert pushes[-1]["capacity"]["local_upper_bound"] == 1
        assert _view(service)["capacity"]["local_upper_bound"] == 1
        assert not _claim(service, digest, "fixed-paint", "cpu-next", pool="qa")["replayed"]
        service.reconcile_work_attempt(
            workspace=isolated_workspace, plan_sha256=digest, attempt_id="cpu-next", observation="unknown"
        )
        with pytest.raises(ValueError, match="capacity exhausted"):
            _claim(service, digest, "frozen-skin", "too-soon", pool="coding")
        with pytest.raises(ValueError):
            service.reconcile_work_attempt(
                workspace=isolated_workspace, plan_sha256=digest, attempt_id="cpu-next", observation="release_unknown"
            )
        still_held = _view(service, plan_sha256=digest)
        assert still_held["capacity"]["scope"] == "host_shared_pool"
        assert still_held["capacity"]["local_upper_bound"] == 0
        (lease,) = physical.active_leases("gpu-physical")
        physical.release(lease.identity, evidence_ref="host:verified-worker-ended")
        service.reconcile_work_attempt(
            workspace=isolated_workspace, plan_sha256=digest, attempt_id="cpu-next", observation="release_unknown"
        )
        await service.flush_events()
        assert pushes[-1]["capacity"]["local_upper_bound"] == 1
        policy(root, limit=512)
        with pytest.raises(ValueError, match="capacity exhausted"):
            service.claim_work(
                workspace=isolated_workspace,
                plan_sha256=digest,
                task_id="frozen-skin",
                agent_id="managed",
                pool_id="coding",
                slots=1,
                attempt_id="account-empty",
                subscription_observed=True,
                subscription_remainder=0,
            )
        large_host = service.claim_work(
            workspace=isolated_workspace,
            plan_sha256=digest,
            task_id="frozen-skin",
            agent_id="managed",
            pool_id="coding",
            slots=1,
            attempt_id="larger-host",
        )["view"]
        current_attempt = next(item for item in large_host["attempts"] if item["attempt_id"] == "larger-host")
        assert current_attempt["offered_slots"] == 1 and current_attempt["effective_limit_at_claim"] == 512
        assert current_attempt["subscription_remainder_at_claim"] is None
        assert large_host["capacity"]["platform_limit"] == 512
        assert large_host["capacity"]["subscription_limit"] is None
        assert large_host["capacity"]["dispatchable"] is None
        assert any(item["field"] == "dispatchable" for item in large_host["capacity"]["unknown"])
        from polaris.delivery.http.routers.engineering_runs import WorkClaimRequest
        request = WorkClaimRequest.model_validate({
            "workspace": str(isolated_workspace), "task_id": "fixed-paint", "agent_id": "managed", "pool_id": "qa",
            "attempt_id": "no-operator-slots",
        })
        new_claim = service.claim_work(workspace=isolated_workspace, plan_sha256=digest, **request.model_dump(exclude={"workspace"}))
        managed = next(item for item in new_claim["view"]["attempts"] if item["attempt_id"] == "no-operator-slots")
        assert managed["offered_slots"] is None and managed["effective_limit_at_claim"] == 512
        await service.flush_events()


async def test_worker_run_cannot_use_injected_client_when_host_binding_is_revoked(
    isolated_workspace: Any, scripted_provider: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import time
    from dataclasses import replace

    from polaris.cells.roles.runtime.public import engineering_service

    client = scripted_provider.client("openai", isolated_workspace, monkeypatch)
    service = EngineeringRunService(isolated_workspace, client=client)
    pinned = (("worker-role-provider", "worker-role-model"),)
    monkeypatch.setattr(service, "_work_worker_bindings", lambda _id, _role: pinned, raising=False)
    selected: list[Any] = []

    def revoked(*args: Any, **kwargs: Any) -> Any:
        selected.append(kwargs.get("qualified_bindings"))
        raise ValueError("worker binding revoked")

    monkeypatch.setattr(engineering_service, "_native_client", revoked)
    command = RoleRunCommand("worker-host-binding", "director", "read the host-bound task", isolated_workspace)
    scope = PermissionScope((isolated_workspace,), (), frozenset(), False)
    limits = RunLimits(time.time() + 15, 100_000, 64_000)
    cancel = asyncio.Event()
    monkeypatch.setattr(service, "context_reference_owner_resolver", lambda _session: None)

    async def no_parent_fallback(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("registered worker silently reused another role's client")

    token = service._owner.set((command, scope, limits, cancel, client))
    try:
        with monkeypatch.context() as inner, pytest.raises(ValueError, match="worker binding revoked"):
            inner.setattr(service, "_run_current_role", no_parent_fallback)
            await service.run_role(replace(command, role="qa"), scope=scope, limits=limits, cancel=cancel)
    finally:
        service._owner.reset(token)
    assert selected == [pinned]
    scripted_provider.enqueue_json({"choices": [{"message": {"role": "assistant", "content": "unexpected"}, "finish_reason": "stop"}]})
    await service.start(command, scope=scope, limits=limits)
    await service.wait(command.session_id, workspace=isolated_workspace)
    assert selected == [pinned, pinned]
    assert not scripted_provider.requests


async def test_worker_http_commands_reject_client_chosen_issuer_profile_and_model(
    isolated_workspace: Any, scripted_provider: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polaris.delivery.http.tests.test_engineering_runs import _app, _client, _settings

    app = _app(_settings(isolated_workspace), scripted_provider, monkeypatch)
    async with _client(app) as http:
        base = f"/v2/engineering/work-plans/{'a' * 64}/attempts/one"
        for suffix in ("dispatch-worker", "observe-worker"):
            response = await http.post(base + "/" + suffix, json={"workspace": str(isolated_workspace),
                "parent_instance": "spoofed", "worker_instance": "allowed", "model": "untrusted", "token": "fake"})
            assert response.status_code == 422
        response = await http.post("/v2/engineering/runs/accept-worker", json={"workspace": str(isolated_workspace),
            "parent_instance": "allowed", "worker_instance": "spoofed", "plan_sha256": "a" * 64, "attempt_id": "one",
            "profile": "write-anywhere"})
        assert response.status_code == 422
    assert not scripted_provider.requests


async def test_adoption_routes_exclude_client_supplied_artifacts_and_parent_profiles(
    isolated_workspace: Any, scripted_provider: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polaris.delivery.http.tests.test_engineering_runs import _app, _client, _settings

    app = _app(_settings(isolated_workspace), scripted_provider, monkeypatch)
    base = f"/v2/engineering/work-plans/{'a' * 64}/attempts/one"
    async with _client(app) as http:
        for action, extra in (("submit-worker-candidate", {"file": "client-picked"}),
                              ("integrate", {"destination": "out", "profile": "untrusted", "candidate_sha256": "a" * 64})):
            response = await http.post(f"{base}/{action}", json={"workspace": str(isolated_workspace), **extra})
            assert response.status_code == 422
        missing = await http.get("/v2/engineering/runs/one/worker-artifacts", params={"workspace": str(isolated_workspace)})
        assert missing.status_code == 422
        bare = await http.post(f"{base}/submit-worker-candidate", json={"workspace": str(isolated_workspace)})
        assert bare.status_code != 200
        integrate = await http.post(f"{base}/integrate", json={"workspace": str(isolated_workspace)})
        assert integrate.status_code == 422
        assert "destination is not configured" in integrate.text
        specified = await http.get(
            f"/v2/engineering/runs/worker-{'ab' * 32}/worker-artifacts",
            params={
                "workspace": str(isolated_workspace),
                "parent_instance": "project",
                "verification_seq": 1,
                "checkpoint_sha256": "a" * 64,
            },
        )
        assert specified.status_code != 200
    assert not scripted_provider.requests



async def test_known_version_route_rejects_a_client_destination_and_an_unconfigured_host(
    isolated_workspace: Any, scripted_provider: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polaris.delivery.http.tests.test_engineering_runs import _app, _client, _settings

    app = _app(_settings(isolated_workspace), scripted_provider, monkeypatch)
    url = f"/v2/engineering/work-plans/{'ab' * 32}/attempts/merge-try/integrate-known-version"
    async with _client(app) as http:
        extra = await http.post(
            url,
            json={"workspace": str(isolated_workspace), "known_version": "ab" * 32, "destination": "client-picked"},
        )
        assert extra.status_code == 422
        missing = await http.post(url, json={"workspace": str(isolated_workspace), "known_version": "ab" * 32})
        assert missing.status_code == 422
        assert "destination is not configured" in missing.text


async def test_integrate_route_uses_only_the_configured_host_destination(
    isolated_workspace: Any, scripted_provider: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polaris.bootstrap.config import ServerConfig, Settings
    from polaris.cells.roles.runtime.public.engineering_service import EngineeringRunService
    from polaris.delivery.http.tests.test_engineering_runs import _app, _client

    captured: dict[str, Any] = {}

    async def capture(self: EngineeringRunService, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"applied": True, "destination": kwargs["destination"]}

    monkeypatch.setattr(EngineeringRunService, "integrate_adopted_workers", capture)
    monkeypatch.setattr(
        "polaris.delivery.engineering_worker_peer.local_worker_instance",
        lambda _workspace: "project",
    )
    settings = Settings(
        workspace=isolated_workspace,
        server=ServerConfig.model_validate({"engineering_integration_destination": "delivery"}),
    )
    app = _app(settings, scripted_provider, monkeypatch)
    url = f"/v2/engineering/work-plans/{'a' * 64}/attempts/merge/integrate"
    async with _client(app) as http:
        refused = await http.post(url, json={"workspace": str(isolated_workspace), "destination": "client-picked"})
        assert refused.status_code == 422
        assert not captured
        accepted = await http.post(url, json={"workspace": str(isolated_workspace)})
        assert accepted.status_code == 200, accepted.text
    assert captured["destination"] == "delivery"
    assert captured["parent_instance"] == "project"
    assert captured["plan_sha256"] == "a" * 64


async def test_dispatch_ready_requires_authored_plan_and_host_delegation(
    isolated_workspace: Any, scripted_provider: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polaris.delivery.http.tests.test_engineering_runs import _app, _client, _settings

    app = _app(_settings(isolated_workspace), scripted_provider, monkeypatch)
    service = app.state.engineering_run_service
    data = _publish(service)
    url = f"/v2/engineering/work-plans/{data['plan_sha256']}/dispatch-ready"
    async with _client(app) as http:
        refused = await http.post(url, json={"workspace": str(isolated_workspace), "agent_id": "spoofed"})
        assert refused.status_code == 422
        result = await http.post(url, json={"workspace": str(isolated_workspace)})
        assert result.status_code == 200, result.text
        assert result.json()["reason"] == "pm_ce_plan_required"
        assert not result.json()["view"]["attempts"]
    assert not scripted_provider.requests


async def test_dispatch_ready_concurrent_clicks_keep_one_real_attempt_per_delegated_worker(
    isolated_workspace: Any, scripted_provider: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import json
    import os
    import time

    from polaris.cells.roles.runtime.public.engineering_service import EngineeringCapacityAdmission
    from polaris.cells.roles.runtime.tests.test_engineering_work_planning import PM, author, reply, tasks
    from polaris.infrastructure.db.adapters.sqlite_adapter import SqliteAdapter
    from polaris.kernelone.resource.shared_capacity import SharedCapacityStore
    from polaris.kernelone.tests.test_shared_capacity import policy

    parent = isolated_workspace / "parent"
    parent.mkdir()
    host = isolated_workspace / "host"
    host.mkdir(mode=0o700)
    policy(host, limit=2)
    physical = SharedCapacityStore.provision(host, sqlite_adapter=SqliteAdapter())
    bridge = EngineeringCapacityAdmission(physical)
    client = scripted_provider.client("openai", parent, monkeypatch)
    owner = EngineeringRunService(parent, client=client, capacity_admission=bridge)
    reply(scripted_provider, PM)
    reply(scripted_provider, {"tasks": tasks()})
    digest = (await author(owner))["plan_sha256"]
    def scope(path: Any) -> PermissionScope:
        return PermissionScope((path,), (path,), frozenset({"read_file", "write_file", "execute_command"}), False)
    grants = []
    children = {}
    names = {"project": parent}
    for worker, capability, output in (("implementation", "implementation", "sums"), ("research", "research", "audit-rule")):
        child = isolated_workspace / worker
        child.mkdir()
        (child / "answer.txt").write_text("ok", encoding="utf-8")
        children[worker] = EngineeringRunService(
            child, capacity_admission=bridge, permission_resolver=lambda _row, ws=child: scope(ws)
        )
        names[worker] = child
        grants.append({
            "parent_instance": "project", "worker_instance": worker, "parent_workspace": str(parent),
            "worker_workspace": str(child), "agent_id": "agent-" + worker, "pool_id": "coding",
            "profile_id": "delegated", "models": {"director": ["synthetic", "synthetic-model"]},
            "max_seconds": 45, "max_output_bytes": 100000, "max_tool_output_bytes": 8000,
            "required_checks": ["python3 -c \"from pathlib import Path; assert Path('answer.txt').read_text(encoding='utf-8')=='ok'\""],
            "outputs": {output: "answer.txt"}, "auto_claim": True, "capabilities": [capability],
        })
    monkeypatch.setenv("KERNELONE_ENGINEERING_WORKER_PEERS", json.dumps(grants))
    limits = RunLimits(time.time() + 50, 100000, 8000)
    def resolve(instance: str) -> dict[str, Any]:
        return {"instance_id": instance, "workspace": str(names[instance]), "backend_pid": os.getpid(),
                "backend_url": "http://127.0.0.1:4099"}
    delivered = []
    reply(scripted_provider, "Result available to the host.")
    async def send(peer: dict[str, Any], issuer: str, version: str, attempt: str) -> None:
        target = peer["instance_id"]
        delivered.append((target, attempt))
        if target == "implementation":
            raise RuntimeError("transport outcome unavailable")
        child = children[target]
        await child.accept_work_worker(workspace=child.workspace, plan_sha256=version, attempt_id=attempt,
            parent_instance=issuer, worker_instance=target, scope=scope(child.workspace), limits=limits, resolve_peer=resolve)
    args = dict(workspace=parent, plan_sha256=digest, local_instance=lambda _workspace: "project",
                resolve_profile=lambda _profile: scope(parent), limits=limits, resolve_peer=resolve, send_to_worker=send)
    withheld = await owner.dispatch_ready_work(**args)
    assert withheld["view"]["attempts"] == []
    assert withheld["view"]["starts"]["confirmed"] is None
    assert {item["reason"] for item in withheld["results"]} >= {"start_not_confirmed"}
    physical.record_subscription_observation({
        "unit": "agent_slots",
        "limit": 8,
        "remainder": 2,
        "observed_at": time.time(),
        "source": "host:subscription-reading",
        "includes_local_commitments": False,
    })
    first, following = await asyncio.gather(owner.dispatch_ready_work(**args), owner.dispatch_ready_work(**args))
    view = following["view"]
    assert sorted(item["task_id"] for item in view["attempts"]) == ["aggregate", "audit"]
    assert len(delivered) == 2 and len({key for _, key in delivered}) == 2, (first["results"], following["results"])
    assert first["results"] and following["results"]
    assert all(item["pool_id"] == "gpu-physical" for item in view["attempts"])
    failed, = [item for item in view["attempts"] if item["task_id"] == "aggregate"]
    assert failed["worker"]["state"] == "unknown" and "run" not in failed
    working, = [item for item in view["attempts"] if item["task_id"] == "audit"]
    assert working["run"]["workspace"] == str(children["research"].workspace)
    assert all(task["status"] == "blocked" for task in view["tasks"] if task["kind"] in ("acceptance", "integration"))
    await children["research"].wait(working["run"]["run_id"], workspace=children["research"].workspace)
    await owner.dispatch_ready_work(**args)
    assert len(delivered) == 2
    assert len(_view(owner, plan_sha256=digest)["attempts"]) == 2


def test_upstream_version_rechecks_only_accepted_consumers(isolated_workspace: Any) -> None:
    service = _service(isolated_workspace)
    covers = tuple(item["id"] for item in CRITERIA)
    plan = {
        "schema": "engineering.work-plan.v1",
        "project": "version-cone",
        "pm": {
            "goal": "上游换版后只复核吃到旧版本的成果",
            "materials": ["冻结输入"],
            "completion_criteria": [dict(item) for item in CRITERIA],
        },
        "tasks": [
            _task("source", "research", "上游结论", outputs=("source",), question="上游版本是什么？"),
            _task("child", "verification", "下游核对", outputs=("child",), inputs=("source",), depends=("source",)),
            _task("busy", "verification", "进行中的下游", outputs=("busy",), inputs=("source",), depends=("source",)),
            _task("other", "verification", "无关支线", outputs=("other",)),
            _task(
                "integrate",
                "integration",
                "集成",
                outputs=("product",),
                inputs=("child", "busy", "other"),
                depends=("child", "busy", "other"),
            ),
            _task(
                "accept",
                "acceptance",
                "验收",
                outputs=("verdict",),
                inputs=("product",),
                depends=("integrate",),
                covers=covers,
            ),
        ],
    }
    digest = _publish(service, plan, key="version-cone")["plan_sha256"]
    _pass(service, digest, "source", "source-a", SHA_A)
    _pass(service, digest, "child", "child-a", SHA_A)
    _pass(service, digest, "other", "other-a", SHA_A)
    _claim(service, digest, "busy", "busy-live")
    revised = service.revise_accepted_task(workspace=service.workspace, plan_sha256=digest, task_id="source")
    assert _status(service, "source") == "ready"
    assert any(item["id"] == "source" for item in revised["view"]["claimable"])
    with pytest.raises(ValueError, match="accepted candidate"):
        service.revise_accepted_task(workspace=service.workspace, plan_sha256=digest, task_id="busy")
    _pass(service, digest, "source", "source-b", SHA_B)
    child = next(item for item in _view(service)["tasks"] if item["id"] == "child")
    assert child["status"] == "recheck"
    assert child["candidate_sha256"] == SHA_A
    assert child["attempt_id"] is None
    assert child["failure"]["recheck"] == {"upstream": "source", "from": SHA_A, "to": SHA_B}
    assert _status(service, "other") == "accepted"
    assert _status(service, "busy") == "claimed"
    assert _status(service, "integrate") == "blocked"
    assert any(item["id"] == "child" for item in _view(service)["claimable"])
    source = next(item for item in _view(service)["attempts"] if item["attempt_id"] == "source-b")
    assert source["transitions"][-1]["rechecked_tasks"] == ["child"]
    assert next(item for item in _view(service)["attempts"] if item["attempt_id"] == "source-a")["status"] == "accepted"
    claimed = _claim(service, digest, "child", "child-recheck")
    assert _status(service, "child") == "claimed"
    assert claimed["view"]["tasks"]


def test_stale_claimed_upstream_cannot_be_accepted_after_version_change(isolated_workspace: Any) -> None:
    service = _service(isolated_workspace)
    covers = tuple(item["id"] for item in CRITERIA)
    plan = {
        "schema": "engineering.work-plan.v1",
        "project": "stale-upstream",
        "pm": {
            "goal": "旧上游结论不能被当成当前成果接受",
            "materials": ["冻结输入"],
            "completion_criteria": [dict(item) for item in CRITERIA],
        },
        "tasks": [
            _task("source", "research", "上游结论", outputs=("source",), question="上游版本是什么？"),
            _task("child", "verification", "下游核对", outputs=("child",), inputs=("source",), depends=("source",)),
            _task("other", "verification", "无关支线", outputs=("other",)),
            _task(
                "integrate",
                "integration",
                "集成",
                outputs=("product",),
                inputs=("child", "other"),
                depends=("child", "other"),
            ),
            _task("accept", "acceptance", "验收", outputs=("verdict",), inputs=("product",), depends=("integrate",), covers=covers),
        ],
    }
    digest = _publish(service, plan, key="stale-upstream")["plan_sha256"]
    _pass(service, digest, "source", "source-a", SHA_A)
    _claim(service, digest, "child", "child-live")
    service.revise_accepted_task(workspace=service.workspace, plan_sha256=digest, task_id="source")
    _pass(service, digest, "source", "source-b", SHA_B)
    assert _status(service, "child") == "claimed"
    assert _submit(service, digest, "child-live", SHA_A)["applied"] is True
    judged = _approve(service, digest, "child-live")
    assert judged["applied"] is False
    assert judged["reason"] == "stale_upstream"
    assert _status(service, "child") == "ready"
    _pass(service, digest, "other", "other-a", SHA_A)
    assert _status(service, "other") == "accepted"
    _pass(service, digest, "child", "child-current", SHA_B)
    assert _status(service, "child") == "accepted"


def test_falsified_research_closes_only_that_question(isolated_workspace: Any) -> None:
    service = _service(isolated_workspace)
    digest = _publish(service)["plan_sha256"]
    _claim(service, digest, "skeleton-ik", "ik-false")
    _submit(service, digest, "ik-false", SHA_A, "cmd:compare-ik")
    closed = service.judge_work(
        workspace=service.workspace,
        plan_sha256=digest,
        attempt_id="ik-false",
        approved=False,
        research_outcome="falsified",
    )
    task = next(item for item in closed["view"]["tasks"] if item["id"] == "skeleton-ik")
    assert task["status"] == "falsified"
    assert task["candidate_sha256"] == SHA_A
    assert task["failure"]["falsified"]["end_condition"]
    assert all(item["id"] != "skeleton-ik" for item in closed["view"]["questions"][0]["answer"]["open_questions"])
    joint = next(item for item in closed["view"]["tasks"] if item["id"] == "joint-pose")
    assert joint["status"] == "blocked"
    assert "skeleton-ik" in joint["waiting_on"]
    assert any(item["id"] == "fixed-paint" for item in closed["view"]["claimable"])
    assert closed["view"]["acceptance"]["status"] != "accepted"
    assert closed["view"]["plan_outcome"] == "not_accepted"
    with pytest.raises(ValueError, match="not claimable"):
        _claim(service, digest, "skeleton-ik", "ik-again")
    _claim(service, digest, "frozen-skin", "skin-false")
    _submit(service, digest, "skin-false", SHA_B, "cmd:skin")
    with pytest.raises(ValueError, match="only a research task"):
        service.judge_work(
            workspace=service.workspace,
            plan_sha256=digest,
            attempt_id="skin-false",
            approved=False,
            research_outcome="falsified",
        )


def test_claim_freezes_upstream_conclusions(isolated_workspace: Any) -> None:
    import json

    from polaris.cells.roles.runtime.internal.engineering_work_plan import work_instruction

    service = _service(isolated_workspace)
    digest = _publish(service)["plan_sha256"]
    _pass(service, digest, "skeleton-ik", "ik-known", SHA_A)
    _pass(service, digest, "frozen-skin", "skin-known", SHA_B)
    claimed = _claim(service, digest, "joint-pose", "joint-claim")
    attempt = next(item for item in claimed["view"]["attempts"] if item["attempt_id"] == "joint-claim")
    packet = {item["id"]: item for item in attempt["consumed_upstream"]}
    assert set(packet) == {"skeleton-ik", "frozen-skin"}
    assert packet["skeleton-ik"]["status"] == "accepted"
    assert packet["skeleton-ik"]["candidate_sha256"] == SHA_A
    assert packet["skeleton-ik"]["evidence"] == [{"kind": "command", "ref": "cmd:check"}]
    assert packet["frozen-skin"]["candidate_sha256"] == SHA_B
    solo = _claim(service, digest, "fixed-paint", "paint-claim")
    paint = next(item for item in solo["view"]["attempts"] if item["attempt_id"] == "paint-claim")
    assert paint["consumed_upstream"] == []
    instruction = work_instruction(
        {"project": "spore-creator", "pm": {"goal": "同一只生物"}},
        {"id": "joint-pose"},
        {},
        attempt["consumed_upstream"],
    )
    assert "Do not treat a missing, falsified, or recheck upstream as an accepted current result." in instruction
    assert SHA_A in instruction and "falsified" not in json.loads(instruction.split("\n", 1)[1])["consumed_upstream"][0]
    missing = work_instruction({"project": "spore-creator", "pm": {"goal": "同一只生物"}}, {"id": "fixed-paint"}, {}, None)
    assert json.loads(missing.split("\n", 1)[1])["consumed_upstream"] is None


def _reverse_fields() -> dict[str, Any]:
    return {
        "kind": "reverse",
        "reference": "frozen-spore-creature-829",
        "input_domain": "同一只冻结生物的编辑、涂装、试演和重开",
        "comparison": "与只读参照逐项对照客户动作结果",
        "tolerance": "exact",
        "counterexamples": ["保存后重开丢失姿态"],
    }


def test_reverse_plan_must_fix_reference_domain_comparison_tolerance_and_counterexamples() -> None:
    complete = spore_plan()
    complete["pm"] = {**complete["pm"], **_reverse_fields()}
    frozen, _digest = freeze_work_plan(complete)
    assert frozen["pm"]["comparison"] == "与只读参照逐项对照客户动作结果"
    assert frozen["pm"]["counterexamples"] == ["保存后重开丢失姿态"]

    incomplete = spore_plan()
    fields = _reverse_fields()
    del fields["comparison"]
    incomplete["pm"] = {**incomplete["pm"], **fields}
    with pytest.raises(ValueError, match="comparison"):
        freeze_work_plan(incomplete)

    compiled = compile_customer_goal(
        project="spore-creator",
        goal="同一只生物可以编辑、涂装、试演、保存并重新打开",
        materials=["冻结的生物设计"],
        completion_criteria=CRITERIA,
        reverse=_reverse_fields(),
    )
    assert compiled["pm"]["kind"] == "reverse"
    assert compiled["pm"]["reference"] == "frozen-spore-creature-829"


def _submitted_acceptance_view(document: dict[str, Any], digest: str) -> dict[str, Any]:
    from polaris.cells.roles.runtime.internal.engineering_work_plan import project_work

    states = {
        task["id"]: {"status": "accepted", "attempt_id": task["id"], "candidate_sha256": SHA_A}
        for task in document["tasks"]
    }
    states["accept-product"]["status"] = "submitted"
    view = project_work(document, states, request_key="reverse-qa")
    view.update(
        workspace="/tmp/spore",
        plan_sha256=digest,
        attempts=[
            {"attempt_id": "integrate-creator", "candidate_artifacts": ["product.txt"], "pool_id": "fixture-pool"},
            {"attempt_id": "accept-product", "candidate_artifacts": ["product.txt"], "pool_id": "fixture-pool"},
        ],
    )
    return view


def test_reverse_acceptance_instruction_must_bind_the_five_fields() -> None:
    from polaris.cells.roles.runtime.internal.engineering_work_plan import work_instruction, work_qa_request

    document = spore_plan()
    document["pm"] = {**document["pm"], **_reverse_fields()}
    frozen, digest = freeze_work_plan(document)
    request = work_qa_request(_submitted_acceptance_view(frozen, digest), "accept-product")
    instruction = request["instruction"]
    fields = _reverse_fields()
    for key in ("reference", "input_domain", "comparison", "tolerance"):
        assert fields[key] in instruction
    assert fields["counterexamples"][0] in instruction
    worker = work_instruction(frozen, {"id": "frozen-skin"}, {}, None)
    for key in ("reference", "input_domain", "comparison", "tolerance"):
        assert fields[key] in worker
    assert fields["counterexamples"][0] in worker
    forward, forward_digest = freeze_work_plan(spore_plan())
    forward_request = work_qa_request(_submitted_acceptance_view(forward, forward_digest), "accept-product")
    assert "counterexamples" not in forward_request["instruction"]
    assert "reverse" not in work_instruction(forward, {"id": "fixed-paint"}, {}, None)


def test_uncited_reverse_verdict_cannot_close_the_current_product() -> None:
    from polaris.cells.roles.runtime.internal.engineering_work_plan import reverse_product_close_block, work_qa_request

    document = spore_plan()
    document["pm"] = {**document["pm"], **_reverse_fields()}
    frozen, digest = freeze_work_plan(document)
    request = work_qa_request(_submitted_acceptance_view(frozen, digest), "accept-product")
    fields = _reverse_fields()
    unbound = dict(request)
    unbound["instruction"] = "Independently verify the current submitted product against every frozen criterion."
    assert reverse_product_close_block(unbound, {"approved": True})
    uncited = reverse_product_close_block(request, {"approved": True, "clause_findings": []})
    assert uncited
    assert "comparison" in uncited and "counterexample" in uncited
    cited = reverse_product_close_block(
        request,
        {
            "approved": True,
            "reverse_citation": {
                "comparison": fields["comparison"],
                "counterexamples": list(fields["counterexamples"]),
            },
        },
    )
    assert cited is None
    forward, forward_digest = freeze_work_plan(spore_plan())
    forward_request = work_qa_request(_submitted_acceptance_view(forward, forward_digest), "accept-product")
    assert reverse_product_close_block(forward_request, {"approved": True}) is None


def test_recorded_zero_agent_remainder_rejects_claim_and_a_fresh_reading_confirms_the_view(isolated_workspace: Any) -> None:
    import time
    from pathlib import Path
    from tempfile import TemporaryDirectory

    from polaris.cells.roles.runtime.public import engineering_service
    from polaris.infrastructure.db.adapters.sqlite_adapter import SqliteAdapter
    from polaris.kernelone.resource.shared_capacity import SharedCapacityStore
    from polaris.kernelone.tests.test_shared_capacity import policy

    with TemporaryDirectory(prefix="polaris-test-private-pool-") as temporary:
        root = Path(temporary)
        policy(root, limit=6)
        physical = SharedCapacityStore.provision(root, sqlite_adapter=SqliteAdapter())
        reading = {
            "unit": "agent_slots",
            "limit": 8,
            "remainder": 0,
            "observed_at": time.time(),
            "source": "host:subscription-reading",
            "includes_local_commitments": False,
        }
        physical.record_subscription_observation(reading)
        admission = engineering_service.EngineeringCapacityAdmission(physical)
        service = EngineeringRunService(isolated_workspace, capacity_admission=admission)
        digest = _publish(service)["plan_sha256"]
        with pytest.raises(ValueError, match="capacity exhausted"):
            _claim(service, digest, "skeleton-ik", "account-empty", pool="coding", slots=1)
        assert physical.active_leases() == ()
        reading["remainder"] = 5
        reading["observed_at"] = time.time()
        physical.record_subscription_observation(reading)
        claimed = _claim(service, digest, "skeleton-ik", "account-open", pool="coding", slots=1)
        capacity = claimed["view"]["capacity"]
        assert capacity["subscription_limit"] == 8
        assert capacity["local_upper_bound"] == 5
        assert capacity["dispatchable"] == 4


def test_publish_goal_keeps_declared_reverse_facts(isolated_workspace: Any) -> None:
    service = _service(isolated_workspace)
    facts = _reverse_fields()
    with pytest.raises(ValueError, match="counterexamples"):
        service.publish_goal(
            workspace=service.workspace,
            request_key="reverse-missing",
            project="spore-creator",
            goal="同一只生物可以编辑、涂装、试演、保存并重新打开",
            materials=["冻结的生物设计", "project_kind: reverse"],
            completion_criteria=[{"id": "reopen", "statement": "保存后重新打开仍是同一只生物"}],
        )
    published = service.publish_goal(
        workspace=service.workspace,
        request_key="reverse-kept",
        project="spore-creator",
        goal="逆向：从冻结产物还原骨架和涂装。",
        materials=["冻结的生物设计"],
        completion_criteria=[{"id": "reopen", "statement": "保存后重新打开仍是同一只生物"}],
        reverse=facts,
    )
    frozen = service.work_plan_view(workspace=service.workspace, plan_sha256=published["plan_sha256"])["pm"]
    assert frozen["kind"] == "reverse"
    assert frozen["reference"] == facts["reference"]
    assert frozen["counterexamples"] == facts["counterexamples"]
