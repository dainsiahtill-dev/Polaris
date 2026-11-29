"""Ready work starts only when a task, an idle worker, and a confirmed slot all fit."""

from __future__ import annotations

from types import SimpleNamespace

from polaris.cells.roles.runtime.internal.engineering_start_pairs import project_start_pairs


def grant(worker: str, *, capabilities=("research",), devices=(), pool="physical", models=None, role="director"):
    return SimpleNamespace(
        worker_instance=worker,
        pool_id=pool,
        capabilities=capabilities,
        permissions=(),
        devices=devices,
        inputs={},
        outputs={},
        models=models or {},
        role=role,
    )


def task(task_id: str, *, status="ready", capability="research", device="", boundary="own", resources=()):
    return {
        "id": task_id,
        "kind": "research",
        "status": status,
        "waiting_on": [],
        "required_capability": capability,
        "required_device": device,
        "required_permission": "",
        "inputs": [],
        "outputs": [],
        "write_boundary": boundary,
        "exclusive_resources": list(resources),
    }


def capacity(*, dispatchable, local=4, rate_limited=False):
    return {
        "dispatchable": dispatchable,
        "local_upper_bound": local,
        "pools": [{"pool_id": "physical", "dispatchable": dispatchable, "rate_limited": rate_limited}],
        "unknown": [] if dispatchable is not None else [{"field": "dispatchable", "source": "账户余量未披露，不能确认可派数"}],
    }


def test_one_idle_worker_confirms_one_start_even_when_three_slots_remain() -> None:
    result = project_start_pairs(
        [task("skeleton"), task("paint")],
        [],
        capacity=capacity(dispatchable=3),
        grants=[grant("alpha")],
        worker_busy=lambda _grant: False,
    )
    assert result["confirmed"] == 1
    assert result["pairs"] == [{"task_id": "paint", "worker_instance": "alpha", "pool_id": "physical"}]
    assert result["budget"].startswith("任务没有数值预算")


def test_unknown_account_remainder_does_not_confirm_the_local_pair_ceiling() -> None:
    result = project_start_pairs(
        [task("skeleton"), task("paint")],
        [],
        capacity=capacity(dispatchable=None),
        grants=[grant("alpha"), grant("beta")],
        worker_busy=lambda _grant: False,
    )
    assert result["confirmed"] is None
    assert result["local_upper_bound"] == 2
    assert result["unknown"][0]["source"] == "账户余量未披露，不能确认可派数"


def test_last_confirmed_slot_prefers_the_critical_task() -> None:
    result = project_start_pairs(
        [task("paint"), task("skeleton")],
        [],
        capacity=capacity(dispatchable=1),
        grants=[grant("alpha"), grant("beta")],
        preferred_task_ids=["skeleton"],
        worker_busy=lambda _grant: False,
    )
    assert result["confirmed"] == 1
    assert result["pairs"][0]["task_id"] == "skeleton"
    assert result["unmatched"][-1] == {"task_id": "paint", "reason": "已确认名额不足以同时开工"}


def test_device_mismatch_and_live_write_conflict_do_not_count_as_starts() -> None:
    result = project_start_pairs(
        [task("gpu", device="gpu"), task("shared", boundary="same"), task("live", status="claimed", boundary="same")],
        [],
        capacity=capacity(dispatchable=3),
        grants=[grant("alpha", devices=("cpu",))],
        worker_busy=lambda _grant: False,
    )
    assert result["confirmed"] == 0
    assert {item["task_id"] for item in result["unmatched"]} == {"gpu", "shared"}


def test_no_authorized_worker_is_a_known_zero_not_an_unknown_account() -> None:
    result = project_start_pairs(
        [task("skeleton")],
        [],
        capacity=capacity(dispatchable=None),
        grants=[],
        worker_busy=lambda _grant: False,
    )
    assert result["confirmed"] == 0
    assert result["unknown"][0]["source"] == "没有已授权的空闲执行者"


def test_idle_agents_without_the_required_device_leave_the_task_waiting_for_that_device() -> None:
    """Three idle agents do not make a sampling task startable."""
    result = project_start_pairs(
        [task("sample", device="取样设备")],
        [],
        capacity=capacity(dispatchable=3),
        grants=[grant("a"), grant("b"), grant("c")],
        worker_busy=lambda _grant: False,
    )
    assert result["confirmed"] == 0
    assert result["idle_workers"] == 3
    assert result["pairs"] == []
    assert result["unmatched"] == [{"task_id": "sample", "reason": "等待取样设备"}]


def test_disabled_pool_cannot_fill_a_confirmed_slot() -> None:
    result = project_start_pairs(
        [task("skeleton")],
        [],
        capacity={
            "dispatchable": 2,
            "local_upper_bound": 4,
            "pools": [{"pool_id": "physical", "dispatchable": 2, "disabled": True}],
            "unknown": [],
        },
        grants=[grant("alpha")],
        worker_busy=lambda _grant: False,
    )
    assert result["confirmed"] == 0
    assert result["pairs"] == []


def test_disabled_model_confirms_zero_starts_and_leaves_another_model_claimable() -> None:
    """A disabled model adds no new starts. A worker on another model still can."""
    result = project_start_pairs(
        [task("skeleton"), task("paint")],
        [],
        capacity={
            "dispatchable": 2,
            "local_upper_bound": 2,
            "pools": [{"pool_id": "physical", "dispatchable": 2}],
            "subjects": [
                {
                    "kind": "model",
                    "id": "acme/slow",
                    "disabled": True,
                    "rate_limited": False,
                    "dispatchable": 0,
                    "dispatchable_source": "该模型已停用，新增可派数为 0",
                }
            ],
            "unknown": [],
        },
        grants=[
            grant("slow", models={"director": ("acme", "slow")}),
            grant("fast", models={"director": ("acme", "fast")}),
        ],
        worker_busy=lambda _grant: False,
    )
    assert result["confirmed"] == 1
    assert result["pairs"] == [{"task_id": "paint", "worker_instance": "fast", "pool_id": "physical"}]
    assert {"task_id": "skeleton", "reason": "没有匹配的空闲执行者"} in result["unmatched"]
    assert all("解除" not in item["reason"] for item in result["unmatched"])


def test_only_disabled_model_names_the_hold_instead_of_a_missing_worker() -> None:
    result = project_start_pairs(
        [task("skeleton")],
        [],
        capacity={
            "dispatchable": 1,
            "local_upper_bound": 1,
            "pools": [{"pool_id": "physical", "dispatchable": 1}],
            "subjects": [
                {
                    "kind": "model",
                    "id": "acme/slow",
                    "disabled": True,
                    "dispatchable_source": "该模型已停用，新增可派数为 0",
                }
            ],
            "unknown": [],
        },
        grants=[grant("slow", models={"director": ("acme", "slow")})],
        worker_busy=lambda _grant: False,
    )
    assert result["confirmed"] == 0
    assert result["pairs"] == []
    assert result["unmatched"] == [{"task_id": "skeleton", "reason": "该模型已停用，新增可派数为 0"}]


def test_rate_limited_role_confirms_zero_new_director_starts() -> None:
    result = project_start_pairs(
        [task("skeleton")],
        [],
        capacity={
            "dispatchable": 2,
            "local_upper_bound": 2,
            "pools": [{"pool_id": "physical", "dispatchable": 2}],
            "subjects": [
                {
                    "kind": "role",
                    "id": "director",
                    "rate_limited": True,
                    "dispatchable_source": "该角色限流，新增可派数为 0",
                }
            ],
            "unknown": [],
        },
        grants=[grant("alpha"), grant("beta")],
        worker_busy=lambda _grant: False,
    )
    assert result["confirmed"] == 0
    assert result["pairs"] == []
    assert result["unmatched"] == [{"task_id": "skeleton", "reason": "该角色限流，新增可派数为 0"}]


def test_rate_limited_pool_cannot_fill_a_confirmed_slot() -> None:
    result = project_start_pairs(
        [task("skeleton")],
        [],
        capacity=capacity(dispatchable=2, rate_limited=True),
        grants=[grant("alpha")],
        worker_busy=lambda _grant: False,
    )
    assert result["confirmed"] == 0
    assert result["pairs"] == []


def test_pool_alias_confirms_the_same_physical_slot() -> None:
    result = project_start_pairs(
        [task("skeleton")],
        [],
        capacity={
            "dispatchable": 1,
            "local_upper_bound": 1,
            "pools": [{"pool_id": "gpu-physical", "dispatchable": 1, "aliases": ["coding"]}],
            "unknown": [],
        },
        grants=[grant("alpha", pool="coding")],
        worker_busy=lambda _grant: False,
    )
    assert result["confirmed"] == 1
    assert result["pairs"] == [{"task_id": "skeleton", "worker_instance": "alpha", "pool_id": "coding"}]


def test_known_pool_slots_do_not_confirm_a_worker_on_an_unconfirmed_pool() -> None:
    result = project_start_pairs(
        [task("alpha-task", boundary="alpha"), task("beta-task", boundary="beta")],
        [],
        capacity={
            "dispatchable": None,
            "local_upper_bound": 2,
            "pools": [
                {"pool_id": "alpha", "dispatchable": 1},
                {
                    "pool_id": "beta",
                    "dispatchable": None,
                    "dispatchable_source": "账户余量未覆盖该资源池，不能确认该池可派数",
                },
            ],
            "unknown": [{"field": "dispatchable", "source": "账户余量未覆盖全部资源池，不能确认可派数"}],
        },
        grants=[grant("alpha-worker", pool="alpha"), grant("beta-worker", pool="beta")],
        worker_busy=lambda _grant: False,
    )
    assert result["confirmed"] == 1
    assert result["pairs"] == [{"task_id": "alpha-task", "worker_instance": "alpha-worker", "pool_id": "alpha"}]
    assert {"task_id": "beta-task", "reason": "该资源池账户余量未确认，不能开工"} in result["unmatched"]


def test_missing_journal_is_idle_and_missing_workspace_cannot_start(tmp_path) -> None:
    from polaris.cells.roles.runtime.internal.engineering_start_pairs import worker_run_busy

    assert worker_run_busy(SimpleNamespace(worker_workspace=str(tmp_path / "gone"))) is True
    idle = tmp_path / "idle"
    idle.mkdir()
    assert worker_run_busy(SimpleNamespace(worker_workspace=str(idle))) is False
