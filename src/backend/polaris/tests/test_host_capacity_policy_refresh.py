"""Auto host capacity policy follows provider concurrency without inventing an account remainder."""

from __future__ import annotations

import json
from pathlib import Path

from polaris.bootstrap.engineering_runtime import open_host_shared_capacity
from polaris.kernelone.resource.shared_capacity import LeaseIdentity


class _Config:
    def __init__(self, providers: dict) -> None:
        self.providers = providers

    def _load_config(self) -> dict:
        return {"providers": self.providers}


def _patch(monkeypatch, providers: dict, limits: dict[str, int]) -> None:
    monkeypatch.setattr(
        "polaris.kernelone.llm.runtime_config.get_runtime_config_manager",
        lambda: _Config(providers),
    )
    monkeypatch.setattr(
        "polaris.kernelone.llm.runtime_config.get_provider_max_concurrency",
        lambda name: limits[name],
    )


def test_auto_policy_follows_provider_concurrency_without_an_account_reading(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "capacity"
    _patch(monkeypatch, {}, {})
    open_host_shared_capacity(root)
    first = json.loads((root / "policy.json").read_text(encoding="utf-8"))
    assert first == {"pools": {"engineering": {"limit": 1, "source": "host:no-provider-concurrency"}}}

    _patch(monkeypatch, {"kimi": {"type": "kimi"}}, {"kimi": 4})
    store = open_host_shared_capacity(root)
    refreshed = json.loads((root / "policy.json").read_text(encoding="utf-8"))
    assert refreshed == {"pools": {"kimi": {"limit": 4, "source": "host:llm-config"}}}
    assert not (root / "subscription-inbox.json").exists()
    assert not (root / "subscription-observation.json").exists()
    snapshot = store.snapshot("kimi")
    assert snapshot.limit == 4
    assert snapshot.source == "host:llm-config"
    assert snapshot.available == 4


def test_operator_capacity_policy_is_left_unchanged(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "capacity"
    root.mkdir()
    policy = root / "policy.json"
    original = {"pools": {"lab": {"limit": 2, "source": "host:operator"}}}
    policy.write_text(json.dumps(original), encoding="utf-8")
    policy.chmod(0o600)
    _patch(monkeypatch, {"kimi": {"type": "kimi"}}, {"kimi": 9})
    open_host_shared_capacity(root)
    assert json.loads(policy.read_text(encoding="utf-8")) == original


def test_removed_provider_pool_stays_while_its_lease_is_active(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "capacity"
    workspace = tmp_path / "project"
    workspace.mkdir()
    _patch(monkeypatch, {"kimi": {"type": "kimi"}}, {"kimi": 2})
    store = open_host_shared_capacity(root)
    store.reserve("kimi", LeaseIdentity(workspace.resolve(), "attempt-1", "work-plan:" + ("a" * 64) + ":attempt-1"))
    _patch(monkeypatch, {}, {})
    open_host_shared_capacity(root)
    pools = json.loads((root / "policy.json").read_text(encoding="utf-8"))["pools"]
    assert pools["kimi"] == {"limit": 2, "source": "host:llm-config"}
    assert pools["engineering"]["source"] == "host:no-provider-concurrency"
