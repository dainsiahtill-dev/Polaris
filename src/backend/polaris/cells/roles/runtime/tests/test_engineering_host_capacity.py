"""Host shared capacity is the default claim authority. Claims do not start processes."""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
import subprocess
from pathlib import Path

import pytest
from polaris.bootstrap.config import ServerConfig, Settings
from polaris.bootstrap.engineering_runtime import create_engineering_service, host_shared_capacity_root
from polaris.config.nats_config import NATSConfig
from polaris.cells.roles.runtime.public.engineering_service import EngineeringRunService
from polaris.cells.roles.runtime.tests.engineering_support import isolated_workspace as isolated_workspace
from polaris.cells.roles.runtime.tests.test_engineering_work_plan import _claim, _publish
from polaris.kernelone.resource.shared_capacity import LeaseIdentity, SharedCapacityStore
from polaris.infrastructure.db.adapters.sqlite_adapter import SqliteAdapter


def _settings(workspace: Path) -> Settings:
    return Settings(
        workspace=workspace,
        server=ServerConfig(),
        nats=NATSConfig(enabled=False, required=False),
    )


def _root(workspace: Path, name: str) -> Path:
    path = workspace.parent / f"{name}-{uuid.uuid4().hex}"
    path.mkdir(mode=0o700)
    path.chmod(0o700)
    return path


def _policy(root: Path, limit: int) -> None:
    root.mkdir(mode=0o700, exist_ok=True)
    root.chmod(0o700)
    path = root / "policy.json"
    path.write_text(
        json.dumps({"pools": {"gpu-physical": {"limit": limit, "source": "host:test", "aliases": ["coding"]}}}),
        encoding="utf-8",
    )
    path.chmod(0o600)


def _kill_claimer(service: EngineeringRunService, attempt_id: str) -> None:
    with sqlite3.connect(service.store.database_path) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute("SELECT plan_sha256, state_json FROM engineering_work_plans").fetchall()
        for row in rows:
            state = json.loads(row["state_json"])
            attempts = state.get("attempts") or {}
            item = attempts.get(attempt_id)
            if not isinstance(item, dict):
                continue
            detail = json.loads(item["detail_json"])
            assert type(detail["claimer_pid"]) is int and detail["claimer_pid"] > 0
            detail["claimer_pid"] = 2_147_000_001
            item["detail_json"] = json.dumps(detail, ensure_ascii=False)
            connection.execute(
                "UPDATE engineering_work_plans SET state_json=? WHERE plan_sha256=?",
                (json.dumps(state, ensure_ascii=False, separators=(",", ":")), row["plan_sha256"]),
            )
            return
    raise AssertionError("reserved attempt was not stored")


def test_default_capacity_root_follows_the_host_not_a_project(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("KERNELONE_ENGINEERING_SHARED_CAPACITY_ROOT", raising=False)
    monkeypatch.delenv("KERNELONE_INSTANCE_HOME", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert host_shared_capacity_root() == tmp_path / ".polaris" / "engineering-shared-capacity"
    monkeypatch.setenv("KERNELONE_INSTANCE_HOME", str(tmp_path / "instances"))
    assert host_shared_capacity_root() == tmp_path / "engineering-shared-capacity"


def test_composed_host_ignores_caller_slots_and_reconciles_a_dead_reservation_without_a_process(
    isolated_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(isolated_workspace, "host-capacity-limit")
    _policy(root, 1)
    monkeypatch.setenv("KERNELONE_ENGINEERING_SHARED_CAPACITY_ROOT", str(root))
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("claim started a process")))
    service = create_engineering_service(_settings(isolated_workspace))
    assert service._capacity_admission is not None
    digest = _publish(service)["plan_sha256"]
    first = _claim(service, digest, "skeleton-ik", "held", pool="coding", slots=256)
    attempt = next(item for item in first["view"]["attempts"] if item["attempt_id"] == "held")
    assert attempt["effective_limit_at_claim"] == 1
    with pytest.raises(ValueError, match="capacity exhausted"):
        _claim(service, digest, "frozen-skin", "blocked", pool="coding", slots=256)
    _kill_claimer(service, "held")
    report = service.reconcile_crashed_reservations(workspace=service.workspace)
    assert report["released"] == ["held"]
    assert report["started_processes"] == 0
    ready = service.work_plan_view(workspace=service.workspace, plan_sha256=digest)
    assert any(item["id"] == "skeleton-ik" for item in ready["claimable"])
    assert not _claim(service, digest, "frozen-skin", "after-crash", pool="coding", slots=256)["replayed"]


def test_published_plan_view_follows_a_later_provider_concurrency_change(
    isolated_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cached host ledger must still project the refreshed allocation. It is not an account remainder."""
    root = _root(isolated_workspace, "host-capacity-refresh")
    monkeypatch.setenv("KERNELONE_ENGINEERING_SHARED_CAPACITY_ROOT", str(root))

    class _Config:
        def __init__(self, providers: dict[str, dict[str, str]]) -> None:
            self.providers = providers

        def _load_config(self) -> dict[str, object]:
            return {"providers": self.providers}

    providers = {"kimi": {"type": "kimi"}}
    limits = {"kimi": 2}
    monkeypatch.setattr(
        "polaris.kernelone.llm.runtime_config.get_runtime_config_manager",
        lambda: _Config(providers),
    )
    monkeypatch.setattr(
        "polaris.kernelone.llm.runtime_config.get_provider_max_concurrency",
        lambda name: limits[name],
    )
    service = create_engineering_service(_settings(isolated_workspace))
    digest = _publish(service)["plan_sha256"]
    opened = service.work_plan_view(workspace=service.workspace, plan_sha256=digest)
    assert opened["capacity"]["pools"][0]["pool_id"] == "kimi"
    assert opened["capacity"]["pools"][0]["limit"] == 2
    assert opened["capacity"]["local_upper_bound"] == 2
    assert opened["capacity"]["dispatchable"] is None
    assert not (root / "subscription-inbox.json").exists()

    limits["kimi"] = 7
    refreshed = service.work_plan_view(workspace=service.workspace, plan_sha256=digest)
    pool = refreshed["capacity"]["pools"][0]
    assert pool["pool_id"] == "kimi"
    assert pool["limit"] == 7
    assert pool["source"] == "host:llm-config"
    assert pool["local_upper_bound"] == 7
    assert refreshed["capacity"]["local_upper_bound"] == 7
    assert refreshed["capacity"]["dispatchable"] is None
    assert any(item["field"] == "dispatchable" for item in refreshed["capacity"]["unknown"])
    assert not (root / "subscription-inbox.json").exists()
    assert not (root / "subscription-observation.json").exists()


def test_two_host_slots_admit_two_tasks_and_a_third_loses(
    isolated_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(isolated_workspace, "host-capacity-two")
    _policy(root, 2)
    monkeypatch.setenv("KERNELONE_ENGINEERING_SHARED_CAPACITY_ROOT", str(root))
    service = create_engineering_service(_settings(isolated_workspace))
    digest = _publish(service)["plan_sha256"]
    _claim(service, digest, "skeleton-ik", "one", pool="coding", slots=1)
    second = _claim(service, digest, "frozen-skin", "two", pool="coding", slots=1)
    assert not second["replayed"]
    with pytest.raises(ValueError, match="capacity exhausted"):
        _claim(service, digest, "fixed-paint", "three", pool="coding", slots=9)


def test_last_host_slot_has_one_winner_across_workspaces(
    isolated_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(isolated_workspace, "host-capacity-race")
    other = _root(isolated_workspace, "other-project")
    _policy(root, 1)
    monkeypatch.setenv("KERNELONE_ENGINEERING_SHARED_CAPACITY_ROOT", str(root))
    first = create_engineering_service(_settings(isolated_workspace))
    second = create_engineering_service(_settings(other))
    left = _publish(first, key="left")["plan_sha256"]
    right = _publish(second, key="right")["plan_sha256"]
    _claim(first, left, "skeleton-ik", "winner", pool="coding", slots=4)
    with pytest.raises(ValueError, match="capacity exhausted"):
        _claim(second, right, "skeleton-ik", "loser", pool="coding", slots=4)


def test_orphan_reservation_is_released_without_starting_a_process(
    isolated_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(isolated_workspace, "host-capacity-orphan")
    _policy(root, 1)
    monkeypatch.setenv("KERNELONE_ENGINEERING_SHARED_CAPACITY_ROOT", str(root))
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("reconcile started a process")))
    service = create_engineering_service(_settings(isolated_workspace))
    store = SharedCapacityStore.provision(root, sqlite_adapter=SqliteAdapter())
    key = LeaseIdentity(service.workspace, "orphan-attempt", "work-plan:" + "ab" * 32)
    assert store.reserve("coding", key).state == "reserved"
    report = service.reconcile_crashed_reservations(workspace=service.workspace)
    assert report["orphan_released"] == ["orphan-attempt"]
    assert report["started_processes"] == 0
    assert store.lookup(key).state == "released"
    assert os.getpid() > 0


def _split_policy(root: Path) -> None:
    root.mkdir(mode=0o700, exist_ok=True)
    root.chmod(0o700)
    path = root / "policy.json"
    path.write_text(
        json.dumps(
            {
                "pools": {
                    "gpu-physical": {"limit": 2, "source": "host:gpu", "aliases": ["coding"]},
                    "beta": {"limit": 2, "source": "host:beta"},
                }
            }
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)


def _slot_reading(pool: str, remainder: int) -> dict[str, object]:
    return {
        "unit": "agent_slots",
        "limit": 2,
        "remainder": remainder,
        "observed_at": __import__("time").time(),
        "source": "host:subscription-reading",
        "includes_local_commitments": False,
        "pool_id": pool,
    }


def test_zero_pool_claim_refuses_alias_and_canonical_names_before_the_ledger(
    isolated_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A confirmed zero pool cannot borrow another pool, and the claim entry refuses before the ledger."""
    root = _root(isolated_workspace, "host-capacity-zero-pool")
    _split_policy(root)
    monkeypatch.setenv("KERNELONE_ENGINEERING_SHARED_CAPACITY_ROOT", str(root))
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("claim started a process")))
    service = create_engineering_service(_settings(isolated_workspace))
    store = SharedCapacityStore.provision(root, sqlite_adapter=SqliteAdapter())
    store.record_subscription_observation(_slot_reading("coding", 0))
    store.record_subscription_observation(_slot_reading("beta", 2))
    digest = _publish(service)["plan_sha256"]
    calls: list[str] = []
    real = SharedCapacityStore.reserve

    def spy(self: SharedCapacityStore, pool: str, identity: LeaseIdentity, **kwargs: object) -> object:
        calls.append(pool)
        return real(self, pool, identity, **kwargs)

    monkeypatch.setattr(SharedCapacityStore, "reserve", spy)
    for task, pool, attempt in (
        ("skeleton-ik", "coding", "alias-zero"),
        ("frozen-skin", "gpu-physical", "canonical-zero"),
    ):
        with pytest.raises(ValueError, match="^capacity exhausted$") as refused:
            _claim(service, digest, task, attempt, pool=pool, slots=4)
        assert type(refused.value) is ValueError
    assert calls == []
    view = service.work_plan_view(workspace=service.workspace, plan_sha256=digest)
    assert view["attempts"] == []
    assert {item["id"] for item in view["claimable"]} >= {"skeleton-ik", "frozen-skin", "fixed-paint"}
    claimed = _claim(service, digest, "fixed-paint", "beta-ok", pool="beta", slots=1)
    assert calls == ["beta"]
    assert claimed["replayed"] is False


def test_rate_limited_pool_claim_refuses_before_the_ledger(
    isolated_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A throttled pool is refused before reserve. The refusal is not a confirmed zero."""
    from polaris.kernelone.resource.shared_capacity import CapacityRateLimitedError

    root = _root(isolated_workspace, "host-capacity-rate-limit")
    _split_policy(root)
    (root / "policy.json").write_text(
        json.dumps(
            {
                "pools": {
                    "gpu-physical": {
                        "limit": 2,
                        "source": "host:gpu",
                        "aliases": ["coding"],
                        "rate_limited": True,
                    },
                    "beta": {"limit": 2, "source": "host:beta"},
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("KERNELONE_ENGINEERING_SHARED_CAPACITY_ROOT", str(root))
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("claim started a process")),
    )
    service = create_engineering_service(_settings(isolated_workspace))
    digest = _publish(service)["plan_sha256"]
    calls: list[str] = []
    real = SharedCapacityStore.reserve

    def spy(self: SharedCapacityStore, pool: str, identity: LeaseIdentity, **kwargs: object) -> object:
        calls.append(pool)
        return real(self, pool, identity, **kwargs)

    monkeypatch.setattr(SharedCapacityStore, "reserve", spy)
    with pytest.raises(CapacityRateLimitedError, match="shared capacity rate limited: gpu-physical"):
        _claim(service, digest, "skeleton-ik", "throttled", pool="coding", slots=1)
    assert calls == []
    view = service.work_plan_view(workspace=service.workspace, plan_sha256=digest)
    assert view["attempts"] == []
    claimed = _claim(service, digest, "fixed-paint", "beta-open", pool="beta", slots=1)
    assert calls == ["beta"]
    assert claimed["replayed"] is False


def test_disabled_pool_claim_refuses_before_the_ledger(
    isolated_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A disabled pool is refused before reserve. An existing hold is not a new claim."""
    from polaris.kernelone.resource.shared_capacity import CapacityDisabledError

    root = _root(isolated_workspace, "host-capacity-disabled")
    _split_policy(root)
    (root / "policy.json").write_text(
        json.dumps(
            {
                "pools": {
                    "gpu-physical": {
                        "limit": 2,
                        "source": "host:gpu",
                        "aliases": ["coding"],
                        "disabled": True,
                    },
                    "beta": {"limit": 2, "source": "host:beta"},
                }
            }
        ),
        encoding="utf-8",
    )
    (root / "policy.json").chmod(0o600)
    monkeypatch.setenv("KERNELONE_ENGINEERING_SHARED_CAPACITY_ROOT", str(root))
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("claim started a process")),
    )
    service = create_engineering_service(_settings(isolated_workspace))
    digest = _publish(service)["plan_sha256"]
    calls: list[str] = []
    real = SharedCapacityStore.reserve

    def spy(self: SharedCapacityStore, pool: str, identity: LeaseIdentity, **kwargs: object) -> object:
        calls.append(pool)
        return real(self, pool, identity, **kwargs)

    monkeypatch.setattr(SharedCapacityStore, "reserve", spy)
    with pytest.raises(CapacityDisabledError, match="shared capacity disabled: gpu-physical"):
        _claim(service, digest, "skeleton-ik", "retired-claim", pool="coding", slots=1)
    assert calls == []
    view = service.work_plan_view(workspace=service.workspace, plan_sha256=digest)
    assert view["attempts"] == []
    claimed = _claim(service, digest, "fixed-paint", "beta-open", pool="beta", slots=1)
    assert calls == ["beta"]
    assert claimed["replayed"] is False


def test_disabled_model_claim_refuses_before_the_ledger(
    isolated_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delegated claim on a disabled model is refused before reserve. Another model can still claim."""
    from types import SimpleNamespace
    from polaris.kernelone.resource.shared_capacity import CapacityDisabledError

    root = _root(isolated_workspace, "host-capacity-disabled-model")
    _split_policy(root)
    policy = root / "policy.json"
    body = json.loads(policy.read_text(encoding="utf-8"))
    body["subjects"] = [{"kind": "model", "id": "acme/slow", "source": "host:model", "disabled": True}]
    policy.write_text(json.dumps(body), encoding="utf-8")
    policy.chmod(0o600)
    monkeypatch.setenv("KERNELONE_ENGINEERING_SHARED_CAPACITY_ROOT", str(root))
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("claim started a process")),
    )
    service = create_engineering_service(_settings(isolated_workspace))
    digest = _publish(service)["plan_sha256"]
    selected = {"grant": None}

    def current():
        return selected["grant"]

    monkeypatch.setattr(
        "polaris.cells.roles.runtime.internal.engineering_ready_dispatch.current_delegated_claim",
        current,
    )
    calls: list[str] = []
    real = SharedCapacityStore.reserve

    def spy(self: SharedCapacityStore, pool: str, identity: LeaseIdentity, **kwargs: object) -> object:
        calls.append(pool)
        return real(self, pool, identity, **kwargs)

    monkeypatch.setattr(SharedCapacityStore, "reserve", spy)
    selected["grant"] = SimpleNamespace(
        auto_claim=True,
        parent_workspace=str(service.workspace),
        parent_instance="parent",
        worker_instance="slow-worker",
        worker_workspace=None,
        agent_id="director-a",
        pool_id="coding",
        role="director",
        models={"director": ("acme", "slow")},
    )
    with pytest.raises(CapacityDisabledError, match="shared capacity disabled: model:acme/slow"):
        _claim(service, digest, "skeleton-ik", "retired-model", pool="coding", slots=1)
    assert calls == []
    assert service.work_plan_view(workspace=service.workspace, plan_sha256=digest)["attempts"] == []
    selected["grant"] = SimpleNamespace(
        auto_claim=True,
        parent_workspace=str(service.workspace),
        parent_instance="parent",
        worker_instance="fast-worker",
        worker_workspace=None,
        agent_id="director-a",
        pool_id="beta",
        role="director",
        models={"director": ("acme", "fast")},
    )
    claimed = _claim(service, digest, "fixed-paint", "beta-open", pool="beta", slots=1)
    assert calls == ["beta"]
    assert claimed["replayed"] is False


def test_unconfirmed_pool_claim_is_not_refused_as_zero(
    isolated_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pool with no fresh reading stays unknown. Unknown is not a confirmed zero."""
    root = _root(isolated_workspace, "host-capacity-unknown-pool")
    _split_policy(root)
    monkeypatch.setenv("KERNELONE_ENGINEERING_SHARED_CAPACITY_ROOT", str(root))
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("claim started a process")))
    service = create_engineering_service(_settings(isolated_workspace))
    store = SharedCapacityStore.provision(root, sqlite_adapter=SqliteAdapter())
    store.record_subscription_observation(_slot_reading("beta", 2))
    digest = _publish(service)["plan_sha256"]
    claimed = _claim(service, digest, "skeleton-ik", "unknown-pool", pool="coding", slots=1)
    assert claimed["replayed"] is False
    attempt = next(item for item in claimed["view"]["attempts"] if item["attempt_id"] == "unknown-pool")
    assert attempt["status"] == "reserved"


async def test_disabled_pool_refuses_model_review_before_a_hold(isolated_workspace: Path) -> None:
    """A disabled pool cannot start a model review, even when the account reading still has slots."""
    from polaris.cells.roles.runtime.internal.engineering_capacity_admission import EngineeringCapacityAdmission
    from polaris.cells.roles.runtime.public.contracts.engineering_run import PermissionScope, RunLimits
    from polaris.kernelone.resource.shared_capacity import CapacityDisabledError

    root = _root(isolated_workspace, "qa-model-disabled")
    _split_policy(root)
    policy = root / "policy.json"
    policy.write_text(
        json.dumps(
            {
                "pools": {
                    "gpu-physical": {
                        "limit": 2,
                        "source": "host:gpu",
                        "aliases": ["coding"],
                        "disabled": True,
                    },
                    "beta": {"limit": 2, "source": "host:beta"},
                }
            }
        ),
        encoding="utf-8",
    )
    policy.chmod(0o600)
    store = SharedCapacityStore.provision(root, sqlite_adapter=SqliteAdapter())
    now = __import__("time").time()
    store.record_subscription_observation({**_slot_reading("coding", 2), "observed_at": now})
    service = EngineeringRunService(
        isolated_workspace,
        require_qa=True,
        capacity_admission=EngineeringCapacityAdmission(store),
    )
    started: list[str] = []

    async def start(*_args, **_kwargs):
        started.append("start")
        raise AssertionError("qa model review started on a disabled pool")

    service.work_plan_qa_request = lambda **_kwargs: {  # type: ignore[method-assign]
        "request_key": "wpqa-" + "ef" * 32,
        "instruction": "Independently verify the current submitted product.",
        "candidate_sha256": "e" * 64,
        "candidate_artifacts": ["delivery/marker.json"],
        "pool_id": "coding",
    }
    service.start = start  # type: ignore[method-assign]
    scope = PermissionScope((isolated_workspace,), (isolated_workspace,), frozenset({"report_review"}), False)
    with pytest.raises(CapacityDisabledError, match="shared capacity disabled: gpu-physical"):
        await service.review_integrated_candidate(
            workspace=isolated_workspace,
            plan_sha256="c" * 64,
            attempt_id="accept-try",
            scope=scope,
            limits=RunLimits(now + 30, 1000, 1000),
        )
    assert started == []
    assert store.lookup_attempt(isolated_workspace, "qa-model:accept-try") is None


async def test_rate_limited_qa_role_refuses_model_review_before_a_hold(isolated_workspace: Path) -> None:
    """A rate-limited QA role cannot start a model review. The refusal happens before a hold."""
    from polaris.cells.roles.runtime.internal.engineering_capacity_admission import EngineeringCapacityAdmission
    from polaris.cells.roles.runtime.public.contracts.engineering_run import PermissionScope, RunLimits
    from polaris.kernelone.resource.shared_capacity import CapacityRateLimitedError

    root = _root(isolated_workspace, "qa-role-limited")
    _split_policy(root)
    policy = root / "policy.json"
    body = json.loads(policy.read_text(encoding="utf-8"))
    body["subjects"] = [{"kind": "role", "id": "qa", "source": "host:role", "rate_limited": True}]
    policy.write_text(json.dumps(body), encoding="utf-8")
    policy.chmod(0o600)
    store = SharedCapacityStore.provision(root, sqlite_adapter=SqliteAdapter())
    now = __import__("time").time()
    store.record_subscription_observation({**_slot_reading("coding", 2), "observed_at": now})
    service = EngineeringRunService(
        isolated_workspace,
        require_qa=True,
        capacity_admission=EngineeringCapacityAdmission(store),
    )
    started: list[str] = []

    async def start(*_args, **_kwargs):
        started.append("start")
        raise AssertionError("qa model review started while the qa role is rate limited")

    service.work_plan_qa_request = lambda **_kwargs: {  # type: ignore[method-assign]
        "request_key": "wpqa-" + "ab" * 32,
        "instruction": "Independently verify the current submitted product.",
        "candidate_sha256": "a" * 64,
        "candidate_artifacts": ["delivery/marker.json"],
        "pool_id": "coding",
    }
    service.start = start  # type: ignore[method-assign]
    scope = PermissionScope((isolated_workspace,), (isolated_workspace,), frozenset({"report_review"}), False)
    with pytest.raises(CapacityRateLimitedError, match="shared capacity rate limited: role:qa"):
        await service.review_integrated_candidate(
            workspace=isolated_workspace,
            plan_sha256="c" * 64,
            attempt_id="accept-try",
            scope=scope,
            limits=RunLimits(now + 30, 1000, 1000),
        )
    assert started == []
    assert store.lookup_attempt(isolated_workspace, "qa-model:accept-try") is None


async def test_qa_model_review_does_not_start_when_its_pool_has_no_confirmed_slot(
    isolated_workspace: Path,
) -> None:
    """A model review occupies its own pool. A confirmed zero remainder must not start the run."""
    from polaris.cells.roles.runtime.internal.engineering_capacity_admission import EngineeringCapacityAdmission
    from polaris.cells.roles.runtime.public.contracts.engineering_run import PermissionScope, RunLimits

    root = _root(isolated_workspace, "qa-model-slot")
    _split_policy(root)
    store = SharedCapacityStore.provision(root, sqlite_adapter=SqliteAdapter())
    now = __import__("time").time()
    store.record_subscription_observation({**_slot_reading("coding", 0), "observed_at": now})
    store.record_subscription_observation({**_slot_reading("beta", 2), "observed_at": now})
    service = EngineeringRunService(
        isolated_workspace,
        require_qa=True,
        capacity_admission=EngineeringCapacityAdmission(store),
    )
    started: list[str] = []

    async def start(*_args, **_kwargs):
        started.append("start")
        raise AssertionError("qa model review started without a confirmed slot")

    service.work_plan_qa_request = lambda **_kwargs: {  # type: ignore[method-assign]
        "request_key": "wpqa-" + "ab" * 32,
        "instruction": "Independently verify the current submitted product.",
        "candidate_sha256": "a" * 64,
        "candidate_artifacts": ["delivery/marker.json"],
        "pool_id": "coding",
    }
    service.start = start  # type: ignore[method-assign]
    scope = PermissionScope((isolated_workspace,), (isolated_workspace,), frozenset({"report_review"}), False)
    with pytest.raises(ValueError, match="^capacity exhausted$") as refused:
        await service.review_integrated_candidate(
            workspace=isolated_workspace,
            plan_sha256="c" * 64,
            attempt_id="accept-try",
            scope=scope,
            limits=RunLimits(now + 30, 1000, 1000),
        )
    assert type(refused.value) is ValueError
    assert started == []
    assert store.lookup_attempt(isolated_workspace, "qa-model:accept-try") is None
    reserved = store.reserve(
        "beta", LeaseIdentity(isolated_workspace, "beta-still-open", "work-plan:" + "d" * 64 + ":beta-still-open")
    )
    assert reserved.pool_id == "beta"


async def test_qa_model_review_holds_its_slot_until_the_run_ends(isolated_workspace: Path) -> None:
    """The review slot is separate from the work attempt and is released when the run stops."""
    from polaris.cells.roles.runtime.internal.engineering_capacity_admission import EngineeringCapacityAdmission
    from polaris.cells.roles.runtime.public.contracts.engineering_run import PermissionScope, RunLimits
    root = _root(isolated_workspace, "qa-model-hold")
    _split_policy(root)
    store = SharedCapacityStore.provision(root, sqlite_adapter=SqliteAdapter())
    now = __import__("time").time()
    store.record_subscription_observation({**_slot_reading("coding", 1), "observed_at": now})
    service = EngineeringRunService(
        isolated_workspace,
        require_qa=True,
        capacity_admission=EngineeringCapacityAdmission(store),
    )
    service.work_plan_qa_request = lambda **_kwargs: {  # type: ignore[method-assign]
        "request_key": "wpqa-" + "cd" * 32,
        "instruction": "Independently verify the current submitted product.",
        "candidate_sha256": "b" * 64,
        "candidate_artifacts": ["delivery/marker.json"],
        "pool_id": "coding",
    }

    async def start(*_args, **_kwargs):
        held = store.lookup_attempt(isolated_workspace, "qa-model:accept-try")
        assert held is not None and held.state == "reserved" and held.pool_id == "gpu-physical"
        with pytest.raises(ValueError, match="^capacity exhausted$"):
            service._capacity_admission.reserve_model_use(
                workspace=isolated_workspace,
                plan_sha256="c" * 64,
                attempt_id="other-review",
                pool_id="coding",
            )
        raise RuntimeError("review stopped after the hold")

    service.start = start  # type: ignore[method-assign]
    scope = PermissionScope((isolated_workspace,), (isolated_workspace,), frozenset({"report_review"}), False)
    with pytest.raises(RuntimeError, match="review stopped after the hold"):
        await service.review_integrated_candidate(
            workspace=isolated_workspace,
            plan_sha256="c" * 64,
            attempt_id="accept-try",
            scope=scope,
            limits=RunLimits(now + 30, 1000, 1000),
        )
    released = store.lookup_attempt(isolated_workspace, "qa-model:accept-try")
    assert released is not None and released.state == "released"
    again = service._capacity_admission.reserve_model_use(
        workspace=isolated_workspace,
        plan_sha256="c" * 64,
        attempt_id="other-review",
        pool_id="coding",
    )
    assert again.state == "reserved"
