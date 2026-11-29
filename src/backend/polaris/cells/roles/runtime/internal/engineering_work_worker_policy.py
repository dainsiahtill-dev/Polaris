"""Host-only grants for dispatch between independently registered engineering workspaces."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, replace
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from polaris.cells.roles.runtime.internal.engineering_research_references import decode_research_json
from polaris.cells.roles.runtime.public.contracts.engineering_run import PermissionScope
from pydantic import BaseModel, ConfigDict, Field, model_validator

Identifier = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,80}$")]
Role = Literal["director", "pm", "chief_engineer", "qa"]


class WorkerInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    path: str
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


def digest(value: object) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class WorkerGrant(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    parent_instance: Identifier
    worker_instance: Identifier
    parent_workspace: str
    worker_workspace: str
    agent_id: Identifier
    pool_id: Identifier
    profile_id: Identifier
    models: dict[Role, tuple[str, str]]
    max_seconds: float = Field(gt=0, le=31_536_000, allow_inf_nan=False)
    max_output_bytes: int = Field(strict=True, gt=0)
    max_tool_output_bytes: int = Field(strict=True, gt=0)
    required_checks: tuple[str, ...] = ()
    inputs: dict[str, WorkerInput] = Field(default_factory=dict)
    credential_env: Annotated[str, Field(pattern=r"^KERNELONE_ENGINEERING_WORKER_BEARER_[A-Z0-9_]+$")] | None = None
    auto_claim: bool = Field(default=False,strict=True)
    capabilities: tuple[str,...] = ()
    permissions: tuple[str,...] = ()
    devices: tuple[str,...] = ()
    outputs: dict[str,str] = Field(default_factory=dict)

    def frozen_record(self)->dict[str,Any]:
        fields=self.model_dump(mode="json")
        # The original dispatch grant predates automatic claiming and outbound files.
        # An absent new authority retains the digest of that older grant.
        for key in ("auto_claim","capabilities","permissions","devices","outputs"):
            if not fields[key]:
                fields.pop(key)
        return fields

    @model_validator(mode="after")
    def validate_peer(self) -> Self:
        parent, child = Path(self.parent_workspace), Path(self.worker_workspace)
        for root in (parent, child):
            if not root.is_absolute() or str(root.resolve(strict=True)) != str(root) or not root.is_dir():
                raise ValueError("worker grants require canonical workspace directories")
        if self.parent_instance == self.worker_instance or parent.is_relative_to(child) or child.is_relative_to(parent):
            raise ValueError("worker and parent must have disjoint workspaces and distinct registered identities")
        if "director" not in self.models or any(
            not s.strip() or len(s) > 256 for pair in self.models.values() for s in pair
        ):
            raise ValueError("worker grant requires concrete role/provider/model identities")
        if any(not cmd.strip() or "\0" in cmd for cmd in self.required_checks):
            raise ValueError("worker grant contains an invalid required check")
        if any(not text.strip() for text in (*self.capabilities,*self.permissions,*self.devices,*self.outputs)):
            raise ValueError("worker capabilities and output names must be nonempty")
        for value in [*(item.path for item in self.inputs.values()),*self.outputs.values()]:
            path = Path(value)
            if (
                path.is_absolute()
                or not path.parts
                or ".." in path.parts
                or ".polaris" in path.parts
                or "\\" in value
                or path.as_posix() != value
            ):
                raise ValueError("worker inputs must be canonical relative product paths")
        return self


def _configured_peers()->list[Any]:
    raw = os.environ.get("KERNELONE_ENGINEERING_WORKER_PEERS", "")
    if not raw:
        return []
    if len(raw.encode("utf-8")) > 262144:
        raise PermissionError("host engineering peer configuration exceeds its size bound")
    grants = decode_research_json(raw.encode("utf-8"))
    if not isinstance(grants, list):
        raise ValueError("host worker peers must be an array")
    return grants


def worker_grant(parent_instance: str, worker_instance: str) -> WorkerGrant:
    choices = [
        WorkerGrant.model_validate(item)
        for item in _configured_peers()
        if isinstance(item, dict)
        and item.get("parent_instance") == parent_instance
        and item.get("worker_instance") == worker_instance
    ]
    if len(choices) != 1:
        raise PermissionError("host has no unique grant for this engineering worker pair")
    return choices[0]


def auto_claim_grants_for_workspace(workspace: Path) -> list[WorkerGrant]:
    pairs = [
        WorkerGrant.model_validate(item)
        for item in _configured_peers()
        if isinstance(item, dict) and item.get("parent_workspace") == str(workspace) and item.get("auto_claim") is True
    ]
    if len({grant.worker_instance for grant in pairs}) != len(pairs) or len({grant.worker_workspace for grant in pairs}) != len(pairs):
        raise PermissionError("host worker auto-claim targets are ambiguous")
    return pairs


def eligible_worker_grants(parent_instance:str,workspace:Path)->list[WorkerGrant]:
    pairs=[WorkerGrant.model_validate(item) for item in _configured_peers() if isinstance(item,dict)
           and item.get("parent_instance")==parent_instance and item.get("parent_workspace")==str(workspace)
           and item.get("auto_claim") is True]
    if len({g.worker_instance for g in pairs})!=len(pairs) or len({g.worker_workspace for g in pairs})!=len(pairs):
        raise PermissionError("host worker auto-claim targets are ambiguous")
    return pairs


def _portable(path: Path, workspace: Path) -> str:
    resolved = path.resolve()
    return resolved.relative_to(workspace).as_posix() if resolved.is_relative_to(workspace) else str(resolved)


def scope_contract(scope: PermissionScope, workspace: Path) -> dict[str, Any]:
    roots = {kind: [_portable(p, workspace) for p in getattr(scope, kind)] for kind in ("read_roots", "write_roots")}
    if any(Path(path).is_absolute() for paths in roots.values() for path in paths):
        raise PermissionError("worker dispatch cannot transfer an external filesystem grant")
    return {
        **roots,
        "enabled_tools": sorted(scope.enabled_tools),
        "network": scope.network_allowed,
        "browser": digest(asdict(scope.browser)) if scope.browser else None,
        "cache": scope.command_cache,
        "bins": [_portable(p, workspace) for p in scope.toolchain_bin_dirs],
        "environment": {k: digest(v) for k, v in scope.toolchain_env},
        "fixtures": {_portable(Path(k), workspace): v for k, v in scope.verification_fixture_sha256},
    }


def restrict_child_scope(scope: PermissionScope, workspace: Path, ceiling: dict[str, Any]) -> PermissionScope:
    current = scope_contract(scope, workspace)

    def intersect_roots(field: str) -> tuple[Path, ...]:
        paths: set[Path] = set()
        for original in ceiling[field]:
            parent = (workspace / original).resolve()
            if not parent.is_relative_to(workspace):
                raise PermissionError("worker scope escaped its workspace")
            for allowed in getattr(scope, field):
                if allowed.is_relative_to(parent):
                    paths.add(allowed)
                elif parent.is_relative_to(allowed):
                    paths.add(parent)
        return tuple(sorted(paths))

    if current["fixtures"] != ceiling["fixtures"] or (
        scope.browser and scope.browser.require_visual_review and current["browser"] != ceiling["browser"]
    ):
        raise PermissionError("child verification policy differs from the frozen parent policy")
    allowed_bins = ceiling["bins"]
    retained = []
    cursor = 0
    for index, name in enumerate(current["bins"]):
        if name in allowed_bins[cursor:]:
            cursor = allowed_bins.index(name, cursor) + 1
            retained.append(scope.toolchain_bin_dirs[index])
    cache_order = ("disabled", "read_only", "read_write")
    cache = min((scope.command_cache, ceiling["cache"]), key=cache_order.index)
    return replace(
        scope,
        read_roots=intersect_roots("read_roots"),
        write_roots=intersect_roots("write_roots"),
        enabled_tools=scope.enabled_tools & frozenset(ceiling["enabled_tools"]),
        network_allowed=scope.network_allowed and ceiling["network"],
        browser=scope.browser if current["browser"] == ceiling["browser"] else None,
        command_cache=cache,
        toolchain_bin_dirs=tuple(retained),
        toolchain_env=tuple((k, v) for k, v in scope.toolchain_env if ceiling["environment"].get(k) == digest(v)),
    )
