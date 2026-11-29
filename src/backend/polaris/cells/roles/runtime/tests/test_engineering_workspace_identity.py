"""Same-named work in two workspaces must not share cancel, recovery, or snapshots."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from polaris.cells.roles.runtime.public.contracts.engineering_run import PermissionScope, RoleRunCommand, RunLimits
from polaris.infrastructure.db.adapters.sqlite_adapter import SqliteAdapter
from polaris.kernelone.resource.shared_capacity import CapacityConflictError, LeaseIdentity, SharedCapacityStore


def _root() -> Path:
    owner = Path(__file__).resolve().parents[7]
    relative = ".polaris/test-workspaces"
    (owner / relative).mkdir(parents=True, exist_ok=True)
    return owner / relative


def _seed(workspace: Path, *, session_id: str, instruction: str) -> None:
    from polaris.cells.roles.runtime.public.engineering_service import EngineeringRunService

    service = EngineeringRunService(workspace)
    service.store.create_run(
        RoleRunCommand(session_id, "director", instruction, workspace),
        scope=PermissionScope((workspace,), (), frozenset(), False),
        limits=RunLimits(9_000_000_000.0, 1000, 1000),
        engine_version="engineering_v2",
        request_key=None,
    )


@pytest.fixture
def workspaces():
    base = TemporaryDirectory(prefix="engineering-identity-", dir=_root())
    root = Path(base.name)
    left, right = root / "left", root / "right"
    left.mkdir()
    right.mkdir()
    yield left, right
    base.cleanup()


async def test_cancel_snapshot_and_resume_hit_only_the_original_workspace(workspaces: tuple[Path, Path]) -> None:
    from polaris.cells.roles.runtime.public.engineering_service import EngineeringRunService

    left, right = workspaces
    _seed(left, session_id="same-task", instruction="同名任务-甲")
    _seed(right, session_id="same-task", instruction="同名任务-乙")
    alpha, beta = EngineeringRunService(left), EngineeringRunService(right)

    await alpha.cancel("same-task", workspace=left)
    original = alpha.snapshot("same-task", workspace=left)
    other = beta.snapshot("same-task", workspace=right)
    assert original["status"] == "cancelled"
    assert original["instruction"] == "同名任务-甲"
    assert original["workspace"] == str(left)
    assert other["status"] == "pending"
    assert other["instruction"] == "同名任务-乙"
    assert other["workspace"] == str(right)
    with pytest.raises(PermissionError, match="workspace"):
        await beta.cancel("same-task", workspace=left)
    with pytest.raises(PermissionError, match="workspace"):
        await beta.resume("same-task", workspace=left)
    with pytest.raises(PermissionError, match="workspace"):
        beta.snapshot("same-task", workspace=left)
    assert beta.observe("same-task", workspace=right)["status"] == "pending"
    assert alpha.observe("same-task", workspace=left)["status"] == "cancelled"

    # Recovery of the original run still cannot adopt the other workspace's row.
    with pytest.raises(PermissionError, match="current permission"):
        await alpha.resume("same-task", workspace=left)
    assert alpha.observe("same-task", workspace=left)["status"] == "cancelled"
    assert beta.observe("same-task", workspace=right)["instruction"] == "同名任务-乙"


def test_replaced_database_cannot_transfer_cancel_or_snapshot(workspaces: tuple[Path, Path]) -> None:
    from polaris.cells.roles.runtime.public.engineering_service import EngineeringRunService

    left, right = workspaces
    _seed(left, session_id="same-task", instruction="同名任务-甲")
    _seed(right, session_id="same-task", instruction="同名任务-乙")
    alpha, beta = EngineeringRunService(left), EngineeringRunService(right)
    with alpha.store._connection() as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    source = alpha.store.database_path.read_bytes()
    for suffix in ("-wal", "-shm"):
        extra = Path(str(beta.store.database_path) + suffix)
        if extra.exists():
            extra.unlink()
    with beta.store.database_path.open("r+b") as handle:
        handle.write(source)
        handle.truncate()

    with pytest.raises(PermissionError, match="workspace"):
        beta.snapshot("same-task", workspace=right)
    with pytest.raises(PermissionError, match="workspace"):
        beta.observe("same-task", workspace=right)


def test_same_attempt_release_does_not_recover_the_other_workspace(tmp_path: Path) -> None:
    root = tmp_path / "capacity"
    root.mkdir(mode=0o700)
    policy = root / "policy.json"
    policy.write_text(
        json.dumps({"pools": {"engineering": {"limit": 2, "source": "host:test"}}}),
        encoding="utf-8",
    )
    policy.chmod(0o600)
    store = SharedCapacityStore.provision(root, sqlite_adapter=SqliteAdapter())
    left, right = tmp_path / "left", tmp_path / "right"
    left.mkdir()
    right.mkdir()
    attempt = "same-task"
    first = store.reserve("engineering", LeaseIdentity(left.resolve(), attempt, "request-left"))
    second = store.reserve("engineering", LeaseIdentity(right.resolve(), attempt, "request-right"))
    store.release(first.identity, evidence_ref="host:cancel-left")
    assert store.lookup_attempt(left.resolve(), attempt).state == "released"
    assert store.lookup_attempt(right.resolve(), attempt).state == "reserved"
    assert second.identity.workspace == right.resolve()
    with pytest.raises(CapacityConflictError, match="another operation"):
        store.release(LeaseIdentity(left.resolve(), attempt, "request-right"), evidence_ref="host:wrong-key")
