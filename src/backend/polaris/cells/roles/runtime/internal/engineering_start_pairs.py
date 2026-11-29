"""Pair ready tasks with idle authorized workers and confirmed slots.

A local slot ceiling is not a confirmed start. Budget is not inferred from text.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from polaris.cells.roles.runtime.internal.engineering_ready_dispatch import _allowed

_ACTIVE = frozenset({"claimed", "submitted", "unknown"})
_READY = frozenset({"ready", "recheck"})
_BUSY_ATTEMPT = frozenset({"reserved", "unknown"})
_BUDGET = "任务没有数值预算字段，配对不按预算裁剪"



def _model_ids(grant: Any) -> set[str]:
    found: set[str] = set()
    raw = getattr(grant, "models", None)
    if isinstance(raw, dict):
        for value in raw.values():
            if (
                isinstance(value, (tuple, list))
                and len(value) == 2
                and all(isinstance(part, str) and part.strip() for part in value)
            ):
                found.add(f"{value[0]}/{value[1]}")
            elif isinstance(value, str) and value.strip():
                found.add(value)
    model = getattr(grant, "model", None)
    if isinstance(model, str) and model.strip():
        found.add(model)
    return found


def _role_ids(grant: Any) -> set[str]:
    explicit = getattr(grant, "role", None)
    if isinstance(explicit, str) and explicit.strip():
        return {explicit}
    raw = getattr(grant, "models", None)
    if isinstance(raw, dict) and "director" in raw:
        return {"director"}
    return set()


def subject_hold(grant: Any, subjects: Sequence[Mapping[str, Any]] | None) -> str | None:
    """Return the host reason that blocks new work for this grant, if any."""
    models, roles = _model_ids(grant), _role_ids(grant)
    for row in subjects or ():
        if not isinstance(row, Mapping):
            continue
        if row.get("disabled") is not True and row.get("rate_limited") is not True:
            continue
        kind, ident = row.get("kind"), str(row.get("id") or "")
        if kind == "model" and ident in models or kind == "role" and ident in roles:
            source = row.get("dispatchable_source")
            if isinstance(source, str) and source:
                return source
            label = "模型" if kind == "model" else "角色"
            state = "已停用" if row.get("disabled") is True else "限流"
            return f"该{label}{state}，新增可派数为 0"
    return None


def subject_refusal(grant: Any | None, subjects: Sequence[Mapping[str, Any]] | None, *, role: str | None = None):
    """Refuse a new reservation when the host has disabled or throttled this model or role."""
    from polaris.kernelone.resource.shared_capacity import CapacityDisabledError, CapacityRateLimitedError

    probe = grant
    if probe is None and role:
        probe = type("RoleProbe", (), {"role": role, "models": {}})()
    if probe is None:
        return None
    reason = subject_hold(probe, subjects)
    if reason is None:
        return None
    models, roles = _model_ids(probe), _role_ids(probe)
    for row in subjects or ():
        if not isinstance(row, Mapping):
            continue
        kind, ident = row.get("kind"), str(row.get("id") or "")
        if not (kind == "model" and ident in models or kind == "role" and ident in roles):
            continue
        if row.get("disabled") is not True and row.get("rate_limited") is not True:
            continue
        label = f"{kind}:{ident}"
        if row.get("disabled") is True:
            return CapacityDisabledError(f"shared capacity disabled: {label}")
        return CapacityRateLimitedError(f"shared capacity rate limited: {label}")
    return None


def worker_run_busy(grant: Any) -> bool | None:
    """True when the worker cannot start, False when no active run is recorded, None when unread."""
    from polaris.cells.roles.runtime.internal.engineering_session import existing_journal

    child = Path(grant.worker_workspace)
    database = child / ".polaris" / "runtime" / "engineering" / "sessions.sqlite3"
    try:
        if not child.is_dir():
            return True
        if not database.is_file():
            return False
        with existing_journal(child, database) as (db, _identities):
            row = db.execute(
                "SELECT 1 FROM runs WHERE status IN ('pending','running','cancelling') LIMIT 1"
            ).fetchone()
            return bool(row)
    except (FileNotFoundError, OSError, PermissionError, sqlite3.Error, RuntimeError):
        return None


def project_start_pairs(
    tasks: Sequence[Mapping[str, Any]],
    attempts: Sequence[Mapping[str, Any]],
    *,
    capacity: Mapping[str, Any] | None,
    grants: Sequence[Any] | None,
    preferred_task_ids: Sequence[str] = (),
    worker_busy: Callable[[Any], bool | None] | None = None,
    grant_error: str | None = None,
) -> dict[str, Any]:
    """Return confirmed starts, or unknown when the account or a needed worker cannot be read."""
    unknown: list[dict[str, str]] = []
    if grant_error:
        return _unknown(f"执行者授权无法读取（{grant_error}）")
    if grants is None:
        return _unknown("执行者授权无法读取")
    eligible, blocked = _eligible(tasks)
    busy = {
        str(attempt["auto_dispatch"]["worker_instance"])
        for attempt in attempts
        if attempt.get("status") in _BUSY_ATTEMPT and isinstance(attempt.get("auto_dispatch"), dict)
        and attempt["auto_dispatch"].get("worker_instance")
    }
    pools = {str(pool.get("pool_id")): pool for pool in (capacity or {}).get("pools") or [] if isinstance(pool, dict)}
    idle: list[Any] = []
    unknown_workers = 0
    for grant in grants:
        worker = str(grant.worker_instance)
        if worker in busy:
            continue
        pool = _pool_for(str(grant.pool_id), pools)
        if pools and pool is None:
            continue
        if pool is not None and (
            pool.get("disabled") is True or pool.get("rate_limited") is True or pool.get("dispatchable") == 0
        ):
            continue
        if subject_hold(grant, (capacity or {}).get("subjects")):
            continue
        state = False if worker_busy is None else worker_busy(grant)
        if state is None:
            unknown_workers += 1
            continue
        if state:
            continue
        idle.append(grant)
    order = {task_id: index for index, task_id in enumerate(preferred_task_ids)}
    eligible.sort(key=lambda task: (order.get(str(task["id"]), len(order)), str(task["id"])))
    matches: list[tuple[Mapping[str, Any], Any]] = []
    unmatched = list(blocked)
    used: set[str] = set()
    for task in eligible:
        fits = sorted(
            (grant for grant in idle if str(grant.worker_instance) not in used and _allowed(task, grant)),
            key=lambda grant: (len(grant.capabilities), str(grant.worker_instance)),
        )
        if not fits:
            unmatched.append({"task_id": task["id"], "reason": _held_reason(task, grants or [], capacity)})
            continue
        grant = fits[0]
        used.add(str(grant.worker_instance))
        matches.append((task, grant))
    local_slots = None if capacity is None else capacity.get("local_upper_bound")
    dispatchable = None if capacity is None else capacity.get("dispatchable")
    local_count = len(matches) if type(local_slots) is not int else min(len(matches), local_slots)
    if not grants and unknown_workers == 0:
        return {
            "confirmed": 0,
            "local_upper_bound": 0,
            "pairs": [],
            "unmatched": unmatched,
            "idle_workers": 0,
            "unknown": [{"field": "confirmed", "source": "没有已授权的空闲执行者"}],
            "budget": _BUDGET,
        }
    if pools:
        chosen, held = _clip_pools(matches, pools, local_slots)
        ceilings = [pool.get("dispatchable") for pool in pools.values()]
        known_ceiling = sum(ceilings) if ceilings and all(type(item) is int for item in ceilings) else None
        could_increase = unknown_workers > 0 and (known_ceiling is None or len(chosen) < known_ceiling)
        held_rows = [{"task_id": task["id"], "reason": reason} for task, reason in held]
        if chosen and not could_increase:
            return {
                "confirmed": len(chosen),
                "local_upper_bound": local_count,
                "pairs": [_pair(task, grant) for task, grant in chosen],
                "unmatched": unmatched + held_rows,
                "idle_workers": len(idle),
                "unknown": [],
                "budget": _BUDGET,
            }
        if not chosen and not could_increase and known_ceiling is not None:
            return {
                "confirmed": 0,
                "local_upper_bound": local_count,
                "pairs": [],
                "unmatched": unmatched + held_rows,
                "idle_workers": len(idle),
                "unknown": [],
                "budget": _BUDGET,
            }
        source = _dispatch_source(capacity) if known_ceiling is None else "有执行者状态未知，不能确认还能多开工几份"
        return {
            "confirmed": None,
            "local_upper_bound": local_count if type(local_slots) is int else None,
            "pairs": [_pair(task, grant) for task, grant in matches[:local_count]],
            "unmatched": unmatched + held_rows,
            "idle_workers": len(idle),
            "unknown": [{"field": "confirmed", "source": source}],
            "budget": _BUDGET,
        }
    slot_cap = dispatchable if type(dispatchable) is int else None
    could_increase = unknown_workers > 0 and (slot_cap is None or len(matches) < slot_cap)
    if slot_cap is None or could_increase:
        source = _dispatch_source(capacity) if slot_cap is None else "有执行者状态未知，不能确认还能多开工几份"
        return {
            "confirmed": None,
            "local_upper_bound": local_count if type(local_slots) is int else None,
            "pairs": [_pair(task, grant) for task, grant in matches[:local_count]],
            "unmatched": unmatched,
            "idle_workers": len(idle),
            "unknown": [{"field": "confirmed", "source": source}],
            "budget": _BUDGET,
        }
    chosen = matches[: min(len(matches), slot_cap)]
    if type(local_slots) is int:
        chosen = chosen[:local_slots]
    return {
        "confirmed": len(chosen),
        "local_upper_bound": local_count,
        "pairs": [_pair(task, grant) for task, grant in chosen],
        "unmatched": unmatched + [
            {"task_id": task["id"], "reason": "已确认名额不足以同时开工"} for task, _grant in matches[len(chosen):]
        ],
        "idle_workers": len(idle),
        "unknown": [],
        "budget": _BUDGET,
    }




def _clip_pools(
    matches: Sequence[tuple[Mapping[str, Any], Any]],
    pools: Mapping[str, Mapping[str, Any]],
    local_slots: object,
) -> tuple[list[tuple[Mapping[str, Any], Any]], list[tuple[Mapping[str, Any], str]]]:
    chosen: list[tuple[Mapping[str, Any], Any]] = []
    held: list[tuple[Mapping[str, Any], str]] = []
    taken: dict[str, int] = {}
    for task, grant in matches:
        pool = _pool_for(str(grant.pool_id), pools)
        cap = None if pool is None else pool.get("dispatchable")
        if type(cap) is not int:
            held.append((task, "该资源池账户余量未确认，不能开工"))
            continue
        key = str(pool.get("pool_id"))
        if taken.get(key, 0) >= cap:
            held.append((task, "已确认名额不足以同时开工"))
            continue
        taken[key] = taken.get(key, 0) + 1
        chosen.append((task, grant))
    if type(local_slots) is int and len(chosen) > local_slots:
        held.extend((task, "已确认名额不足以同时开工") for task, _grant in chosen[local_slots:])
        chosen = chosen[:local_slots]
    return chosen, held



def _held_reason(task: Mapping[str, Any], grants: Sequence[Any], capacity: Mapping[str, Any] | None) -> str:
    """Name a held model or role only when it is what keeps an otherwise fitting worker from starting."""
    subjects = (capacity or {}).get("subjects")
    annotated = [(grant, subject_hold(grant, subjects)) for grant in grants]
    free = [grant for grant, reason in annotated if reason is None]
    if any(_allowed(task, grant) for grant in free):
        return "没有匹配的空闲执行者"
    held_fit = [reason for grant, reason in annotated if reason and _allowed(task, grant)]
    if held_fit:
        return held_fit[0]
    return _block_reason(task, [grant for grant, _reason in annotated])


def _block_reason(task: Mapping[str, Any], idle: Sequence[Any]) -> str:
    """Name the constraint that keeps idle agents from starting this task."""
    device = str(task.get("required_device") or "")
    if device and idle and all(device not in getattr(grant, "devices", ()) for grant in idle):
        return f"等待{device}"
    capability = str(task.get("required_capability") or task.get("kind") or "")
    if capability and idle and all(capability not in getattr(grant, "capabilities", ()) for grant in idle):
        return f"等待能力 {capability}"
    permission = str(task.get("required_permission") or "")
    if permission and idle and all(permission not in getattr(grant, "permissions", ()) for grant in idle):
        return f"等待权限 {permission}"
    return "没有匹配的空闲执行者"


def _pool_for(pool_id: str, pools: Mapping[str, Mapping[str, Any]]) -> Mapping[str, Any] | None:
    direct = pools.get(pool_id)
    if direct is not None:
        return direct
    matches = [pool for pool in pools.values() if pool_id in (pool.get("aliases") or ())]
    return matches[0] if len(matches) == 1 else None


def _eligible(tasks: Sequence[Mapping[str, Any]]) -> tuple[list[Mapping[str, Any]], list[dict[str, str]]]:
    active = [task for task in tasks if task.get("status") in _ACTIVE]
    ready: list[Mapping[str, Any]] = []
    blocked: list[dict[str, str]] = []
    for task in tasks:
        if task.get("status") not in _READY:
            continue
        if task.get("waiting_on"):
            blocked.append({"task_id": task["id"], "reason": "还在等依赖"})
            continue
        if any(_conflicts(task, other) for other in active):
            blocked.append({"task_id": task["id"], "reason": "与进行中的任务争用写入边界或独占资源"})
            continue
        ready.append(task)
    return ready, blocked


def _conflicts(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    if left.get("id") == right.get("id"):
        return False
    if left.get("write_boundary") and left.get("write_boundary") == right.get("write_boundary"):
        return True
    return bool(set(left.get("exclusive_resources") or ()) & set(right.get("exclusive_resources") or ()))


def _pair(task: Mapping[str, Any], grant: Any) -> dict[str, str]:
    return {"task_id": str(task["id"]), "worker_instance": str(grant.worker_instance), "pool_id": str(grant.pool_id)}


def _dispatch_source(capacity: Mapping[str, Any] | None) -> str:
    for item in (capacity or {}).get("unknown") or []:
        if isinstance(item, dict) and item.get("field") == "dispatchable" and item.get("source"):
            return str(item["source"])
    return "账户余量未披露，不能确认可开工数"


def _unknown(source: str) -> dict[str, Any]:
    return {
        "confirmed": None,
        "local_upper_bound": None,
        "pairs": [],
        "unmatched": [],
        "idle_workers": None,
        "unknown": [{"field": "confirmed", "source": source}],
        "budget": _BUDGET,
    }
