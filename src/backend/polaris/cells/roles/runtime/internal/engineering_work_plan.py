"""Versioned project work plans inside the engineering session database.

A plan is not a second task owner. EngineeringRunService is the only writer.
Direct runs do not read or require a plan. Publishing a plan is an explicit
host action: the same request key replays one version, and a different body
conflicts. Claim, capacity and verdict updates use the session store transaction.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

from polaris.kernelone.fs.guarded_directory import guarded_create_directory
from typing import Any, Literal, cast

from polaris.cells.roles.runtime.internal.engineering_session import (
    EngineeringSessionConflictError,
    EngineeringSessionStore,
)

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}")
_SHA = re.compile(r"[0-9a-f]{64}")
_KINDS = frozenset({"research", "implementation", "verification", "integration", "acceptance"})
_WORK_KINDS = frozenset({"research", "implementation", "verification"})
_DEED_KINDS = frozenset({"command", "artifact", "observation"})
_PLAN_KEYS = frozenset({"schema", "project", "pm", "tasks"})
_PM_KEYS = frozenset({"goal", "materials", "completion_criteria"})
_PM_REVERSE_KEYS = frozenset({"reference", "input_domain", "comparison", "tolerance", "counterexamples"})
_CRITERION_KEYS = frozenset({"id", "statement"})
_TASK_KEYS = frozenset(
    {
        "id",
        "package",
        "kind",
        "deliverable",
        "question",
        "end_condition",
        "inputs",
        "outputs",
        "depends_on",
        "write_boundary",
        "exclusive_resources",
        "covers",
        "completion_condition",
        "required_capability",
        "estimate_basis",
        "comparison",
        "required_permission",
        "required_device",
        "package_statement",
    }
)
_PLAN_LIMIT = 2 * 1024 * 1024
_TASK_LIMIT = 4096
Actor = Literal["operator"]
Observation = Literal["no_effect", "unknown", "release_unknown"]


_PLAN_STATE_ROWS = (
    ("tasks", "engineering_work_tasks", "task_id", (
        "plan_sha256", "task_id", "status", "candidate_sha256", "holder", "attempt_id", "evidence_json", "failure_json", "updated_at",
    )),
    ("attempts", "engineering_work_attempts", "attempt_id", (
        "attempt_id", "plan_sha256", "task_id", "agent_id", "pool_id", "slots", "status", "workspace",
        "candidate_sha256", "evidence_json", "detail_json", "created_at", "updated_at",
    )),
)


def _persist_work_snapshot(
    connection: Any, plan_sha256: str, *, legacy: bool = False
) -> None:
    """Freeze the transaction's projection onto the same plan row as its revision."""
    plan = connection.execute(
        "SELECT document,state_json FROM main.engineering_work_plans WHERE plan_sha256=?", (plan_sha256,)
    ).fetchone()
    if plan is None:
        raise KeyError(f"unknown work plan: {plan_sha256}")
    previous = json.loads(plan["state_json"] or "{}")
    state: dict[str, dict[str, dict[str, Any]]] = {}
    schema = "main" if legacy else "temp"
    for kind, table, id_field, _columns in _PLAN_STATE_ROWS:
        previous_rows = previous.get(kind, {})
        rows: dict[str, dict[str, Any]] = {}
        for row in connection.execute(f"SELECT * FROM {schema}.{table} WHERE plan_sha256=? ORDER BY rowid", (plan_sha256,)):
            identity = row[id_field]
            if identity in rows:
                raise ValueError(f"duplicate {kind} in work plan snapshot")
            rows[identity] = {**previous_rows.get(identity, {}), **dict(row)}
        state[kind] = rows
    document = json.loads(plan["document"])
    if legacy and freeze_work_plan(document)[1] != plan_sha256:
        raise ValueError("legacy work plan definition digest mismatch")
    if set(state["tasks"]) != {task["id"] for task in document["tasks"]}:
        raise ValueError("incomplete task definitions in work plan snapshot")
    for attempt in state["attempts"].values():
        if attempt["task_id"] not in state["tasks"]:
            raise ValueError("orphan attempt in work plan snapshot")
    for task_id, task in state["tasks"].items():
        if task["attempt_id"] and state["attempts"].get(task["attempt_id"], {}).get("task_id") != task_id:
            raise ValueError("orphan task holder in work plan snapshot")
    # Object insertion order preserves historical insertion order for tied observation times.
    content = json.dumps(state, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    connection.execute("UPDATE main.engineering_work_plans SET state_json=? WHERE plan_sha256=?", (content, plan_sha256))


def _migrate_work_snapshots(connection: Any) -> None:
    """Retain both legacy tables and reject later writers in the same atomic upgrade."""
    tables = {
        row[0] for row in connection.execute(
            "SELECT name FROM main.sqlite_master WHERE type='table' AND name IN ('engineering_work_tasks','engineering_work_attempts')"
        )
    }
    versions = connection.execute("SELECT plan_sha256 FROM main.engineering_work_plans WHERE state_json IS NULL").fetchall()
    if (versions or tables) and len(tables) != len(_PLAN_STATE_ROWS):
        raise ValueError("incomplete legacy work plan storage; exact migration is unavailable")
    for _kind, table, _key, required in _PLAN_STATE_ROWS:
        if table not in tables:
            continue
        columns = {row[1] for row in connection.execute(f"PRAGMA main.table_info({table})")}
        if not set(required) <= columns:
            raise ValueError("incomplete legacy work plan columns")
        if connection.execute(
            f"SELECT 1 FROM main.{table} l LEFT JOIN main.engineering_work_plans p ON p.plan_sha256=l.plan_sha256 WHERE p.plan_sha256 IS NULL LIMIT 1"
        ).fetchone():
            raise ValueError("orphan legacy work plan rows; original evidence preserved")
    if tables and connection.execute(
        "SELECT 1 FROM main.engineering_work_attempts GROUP BY attempt_id HAVING count(*)>1 LIMIT 1"
    ).fetchone():
        raise ValueError("duplicate legacy work attempt identities")
    for version in versions:
        _persist_work_snapshot(connection, str(version[0]), legacy=True)
    for table in tables:
        for operation in ("INSERT", "UPDATE", "DELETE"):
            connection.execute(
                f"CREATE TRIGGER IF NOT EXISTS main.freeze_{table}_{operation.lower()} BEFORE {operation} ON {table} "
                "BEGIN SELECT RAISE(ABORT,'frozen engineering work history'); END"
            )


def ensure_work_plan_schema(connection: Any) -> None:
    """A published definition, revision, and current work state share one durable row."""
    connection.execute(
        """CREATE TABLE IF NOT EXISTS engineering_work_plans (
            plan_sha256 TEXT PRIMARY KEY,
            request_key TEXT NOT NULL UNIQUE,
            project TEXT NOT NULL,
            document TEXT NOT NULL,
            revision INTEGER NOT NULL DEFAULT 1,
            state_json TEXT NOT NULL DEFAULT '{"tasks":{},"attempts":{}}',
            created_at REAL NOT NULL
        )"""
    )
    columns = {row[1] for row in connection.execute("PRAGMA table_info(engineering_work_plans)")}
    if "revision" not in columns:
        connection.execute("ALTER TABLE engineering_work_plans ADD COLUMN revision INTEGER NOT NULL DEFAULT 1")
    if "state_json" not in columns:
        connection.execute("ALTER TABLE engineering_work_plans ADD COLUMN state_json TEXT")
        _migrate_work_snapshots(connection)
    elif connection.execute("SELECT 1 FROM engineering_work_plans WHERE state_json IS NULL LIMIT 1").fetchone():
        _migrate_work_snapshots(connection)


def _create_work_projection(connection: Any) -> None:
    """Only this SQLite connection can see or write these temporary transaction rows."""
    connection.execute(
        """CREATE TEMP TABLE IF NOT EXISTS engineering_work_tasks (
            plan_sha256 TEXT NOT NULL,
            task_id TEXT NOT NULL,
            status TEXT NOT NULL,
            candidate_sha256 TEXT,
            holder TEXT,
            attempt_id TEXT,
            evidence_json TEXT NOT NULL,
            failure_json TEXT,
            updated_at REAL NOT NULL,
            PRIMARY KEY (plan_sha256, task_id)
        )"""
    )
    connection.execute(
        """CREATE TEMP TABLE IF NOT EXISTS engineering_work_attempts (
            attempt_id TEXT PRIMARY KEY,
            plan_sha256 TEXT NOT NULL,
            task_id TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            pool_id TEXT NOT NULL,
            slots INTEGER NOT NULL,
            status TEXT NOT NULL,
            workspace TEXT NOT NULL,
            candidate_sha256 TEXT,
            evidence_json TEXT NOT NULL,
            detail_json TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )"""
    )
    connection.execute(
        """CREATE INDEX IF NOT EXISTS temp.engineering_work_attempts_pool
           ON engineering_work_attempts(pool_id, status)"""
    )


def _load_work_projection(connection: Any, plan_sha256: str) -> None:
    if connection.execute("SELECT 1 FROM temp.engineering_work_tasks WHERE plan_sha256=? LIMIT 1", (plan_sha256,)).fetchone():
        return
    for kind, table, _key, columns in _PLAN_STATE_ROWS:
        values = ", ".join(f"json_extract(item.value, '$.{column}')" for column in columns)
        connection.execute(
            f"INSERT INTO temp.{table} ({','.join(columns)}) "
            f"SELECT {values} FROM main.engineering_work_plans p, json_each(p.state_json, '$.{kind}') item WHERE p.plan_sha256=?",
            (plan_sha256,),
        )


@contextmanager
def _plan_transaction(store: EngineeringSessionStore, plan_sha256: str | None = None) -> Iterator[Any]:
    if plan_sha256 is not None:
        _require_id(plan_sha256, "plan")
    with store._transaction() as connection:
        ensure_work_plan_schema(connection)
        _create_work_projection(connection)
        if plan_sha256 is not None:
            _load_work_projection(connection, plan_sha256)
        yield connection


def freeze_work_plan(plan: object) -> tuple[dict[str, Any], str]:
    """Validate, canonicalize and hash one work plan. No I/O."""
    encoded = json.dumps(plan, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(
        "utf-8"
    )
    if len(encoded) > _PLAN_LIMIT:
        raise ValueError("work plan exceeds 2 MiB")
    frozen = json.loads(encoded)
    _validate_plan(frozen)
    digest = hashlib.sha256(encoded).hexdigest()
    return frozen, digest


def empty_work_view(*, workspace: str | None = None) -> dict[str, Any]:
    """Read model before any plan exists. Nothing is claimable."""
    return {
        "workspace": workspace,
        "published": False,
        "published_at": None,
        "plan_outcome": "not_accepted",
        "product_outcome": "not_accepted",
        "revision": None,
        "catalog_revision": 0,
        "plans": [],
        "tasks": [],
        "attempts": [],
        "plan_sha256": None,
        "request_key": None,
        "project": None,
        "claimable": [],
        "waiting": [],
        "acceptance": None,
        "capacity": _unknown_capacity(reserved=0),
        "questions": _questions(
            None,
            [],
            [],
            {
                "mode": "unpublished",
                "task_ids": [],
                "useful": False,
                "earlier_delivery": "还没有已发布的计划",
            },
        ),
    }


def project_work(
    document: Mapping[str, Any],
    states: Mapping[str, Mapping[str, Any]],
    *,
    request_key: str,
    capacity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Answer the three planning questions from one published version and its states."""
    tasks = document["tasks"]
    by_id = {task["id"]: task for task in tasks}
    deps = {task["id"]: list(task["depends_on"]) for task in tasks}
    claimable = [
        _public_task(by_id[task_id])
        for task_id, state in states.items()
        if state["status"] in {"ready", "recheck"}
    ]
    claimable.sort(key=lambda item: item["id"])
    waiting = []
    task_rows = []
    for task in tasks:
        state = states[task["id"]]
        unmet = [dep for dep in deps[task["id"]] if states[dep]["status"] != "accepted"]
        state_row = {
            "id": task["id"],
            "status": state["status"],
            "waiting_on": unmet,
            "holder": state.get("holder"),
            "attempt_id": state.get("attempt_id"),
            "candidate_sha256": state.get("candidate_sha256"),
            "failure": state.get("failure"),
        }
        task_rows.append({**task, **state_row, "updated_at": state.get("updated_at")})
        if state["status"] not in {"accepted", "falsified"}:
            waiting.append(state_row)
    assignment = _assignment(tasks, states, deps)
    acceptance = next(task for task in tasks if task["kind"] == "acceptance")
    acceptance_state = states[acceptance["id"]]
    return {
        "published": True,
        "plan_sha256": None,
        "request_key": request_key,
        "project": document["project"],
        "pm": document["pm"],
        "tasks": task_rows,
        "capacity": capacity
        if capacity is not None
        else _unknown_capacity(reserved=sum(state["status"] == "claimed" for state in states.values())),
        "claimable": claimable,
        "waiting": waiting,
        "acceptance": {
            "owner": "qa",
            "task_id": acceptance["id"],
            "status": acceptance_state["status"],
            "candidate_sha256": acceptance_state.get("candidate_sha256"),
            "criteria": list(document["pm"]["completion_criteria"]),
        },
        "plan_outcome": "accepted" if acceptance_state["status"] == "accepted" else "not_accepted",
        "product_outcome": "unverified" if acceptance_state["status"] == "accepted" else "not_accepted",
        "questions": _questions(document, claimable, waiting, assignment),
    }


def publish_work_plan(store: EngineeringSessionStore, request_key: str, plan: object) -> dict[str, Any]:
    """Insert one version or replay the identical request. A changed body conflicts."""
    _require_id(request_key, "request key")
    frozen, digest = freeze_work_plan(plan)
    with _plan_transaction(store, digest) as connection:
        existing = connection.execute(
            "SELECT plan_sha256 FROM engineering_work_plans WHERE request_key=?",
            (request_key,),
        ).fetchone()
        if existing is not None:
            if str(existing["plan_sha256"]) != digest:
                raise EngineeringSessionConflictError("work plan request key reused for different content")
            return {"plan_sha256": digest, "replayed": True, "view": _load_view(store, connection, digest)}
        other = connection.execute(
            "SELECT request_key FROM engineering_work_plans WHERE plan_sha256=?",
            (digest,),
        ).fetchone()
        if other is not None:
            raise EngineeringSessionConflictError("work plan content already published under a different request key")
        now = time.time()
        connection.execute(
            """INSERT INTO engineering_work_plans (plan_sha256, request_key, project, document, created_at, state_json)
               VALUES (?, ?, ?, ?, ?, '{"tasks":{},"attempts":{}}')""",
            (digest, request_key, frozen["project"], _dump(frozen), now),
        )
        for task in frozen["tasks"]:
            connection.execute(
                """INSERT INTO engineering_work_tasks (
                       plan_sha256, task_id, status, candidate_sha256, holder, attempt_id,
                       evidence_json, failure_json, updated_at
                   ) VALUES (?, ?, ?, NULL, NULL, NULL, '[]', NULL, ?)""",
                (digest, task["id"], "ready" if not task["depends_on"] else "blocked", now),
            )
        return {
            "plan_sha256": digest,
            "replayed": False,
            "view": _changed_view(store, connection, digest, published=True),
        }


def load_work_document(store: EngineeringSessionStore, plan_sha256: str) -> dict[str, Any]:
    """Read one published document without changing it."""
    _require_id(plan_sha256, "plan")
    with _plan_transaction(store, plan_sha256) as connection:
        return _document(connection, plan_sha256)


def load_work_view(
    store: EngineeringSessionStore, *, plan_sha256: str | None = None, request_key: str | None = None
) -> dict[str, Any]:
    """Read the catalog, selected definition, tasks and attempts in one transaction."""
    with _plan_transaction(store) as connection:
        if plan_sha256 is not None or request_key is not None:
            digest = _resolve_digest(connection, plan_sha256, request_key)
            return _load_view(store, connection, digest)
        plans = _plan_index(connection)
        if len(plans) == 1:
            return _load_view(store, connection, plans[0]["plan_sha256"], plans=plans)
        view = empty_work_view(workspace=str(store.workspace))
        if plans:
            view.update(
                published=True,
                catalog_revision=len(plans),
                plans=plans,
                capacity=_unknown_capacity(reserved=None),
                questions=_select_version_questions(),
            )
        return view


def reverse_project_declared(goal: str, materials: Sequence[str]) -> bool:
    """A reverse project is declared by a goal prefix or an exact material marker.

    A later mention of reverse research inside a forward goal is not a declaration.
    """
    stripped = goal.strip()
    if stripped.startswith("逆向：") or stripped.startswith("逆向:"):
        return True
    return any(item.strip() == "project_kind: reverse" for item in materials)


def compile_customer_goal(
    *,
    project: str,
    goal: str,
    materials: Sequence[str],
    completion_criteria: Sequence[Mapping[str, str]],
    unknowns: Sequence[Mapping[str, Any]] = (),
    reverse: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Turn one customer goal into a whole-project plan. No provider and no I/O."""
    if not isinstance(goal, str) or not goal.strip():
        raise ValueError("customer goal is required")
    research_tasks = [_research_task(item) for item in unknowns]
    criterion_ids = {criterion["id"] for criterion in completion_criteria}
    blocked_by: dict[str, str] = {}
    for task in research_tasks:
        for criterion_id in task.pop("_blocks"):
            if criterion_id not in criterion_ids:
                raise ValueError(f"unknown blocks a criterion that is not in the goal: {criterion_id}")
            if criterion_id in blocked_by:
                raise ValueError(f"criterion {criterion_id} is blocked by more than one unknown")
            blocked_by[criterion_id] = str(task["id"])
    work = [_criterion_task(criterion, goal, blocked_by) for criterion in completion_criteria]
    outputs = [name for task in (*research_tasks, *work) for name in task["outputs"]]
    depends = [task["id"] for task in (*research_tasks, *work)]
    integration = _plan_task(
        "integrate-product",
        "integration",
        "delivery",
        "同一版客户产品",
        "全部必要支线已经进入这一版",
        "integration",
        goal,
        outputs=(),
        inputs=tuple(outputs),
        depends=tuple(depends),
    )
    integration["outputs"] = ["product"]
    acceptance = _plan_task(
        "accept-product",
        "acceptance",
        "delivery",
        "客户路径验收",
        "独立 QA 按立项完成标准检查这一版",
        "qa",
        goal,
        outputs=("verdict",),
        inputs=("product",),
        depends=("integrate-product",),
    )
    acceptance["covers"] = [criterion["id"] for criterion in completion_criteria]
    pm = {
        "goal": goal.strip(),
        "materials": list(materials),
        "completion_criteria": [dict(item) for item in completion_criteria],
    }
    if reverse is not None:
        pm["kind"] = "reverse"
        for key in ("reference", "input_domain", "comparison", "tolerance"):
            value = reverse.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"reverse project {key.replace('_', ' ')} is required")
            pm[key] = value.strip()
        examples = reverse.get("counterexamples")
        if not isinstance(examples, Sequence) or isinstance(examples, str) or not examples:
            raise ValueError("reverse project counterexamples are required")
        pm["counterexamples"] = [str(item) for item in examples]
    plan = {
        "schema": "engineering.work-plan.v1",
        "project": project,
        "pm": pm,
        "tasks": [*research_tasks, *work, integration, acceptance],
    }
    freeze_work_plan(plan)
    return plan


def revise_affected_plan(document: Mapping[str, Any], replacements: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Replace only named tasks. Every other task stays on the published version."""
    if not replacements:
        raise ValueError("revision must name an affected task")
    tasks = [dict(task) for task in document["tasks"]]
    index = {str(task["id"]): position for position, task in enumerate(tasks)}
    seen: set[str] = set()
    for replacement in replacements:
        task_id = replacement.get("id")
        if not isinstance(task_id, str) or task_id not in index or task_id in seen:
            raise ValueError("revision target is outside the affected range")
        seen.add(task_id)
        tasks[index[task_id]] = dict(replacement)
    revised = {
        "schema": document["schema"],
        "project": document["project"],
        "pm": document["pm"],
        "tasks": tasks,
    }
    freeze_work_plan(revised)
    return revised


def _stored_work_attempt(connection: Any, attempt_id: str) -> dict[str, Any] | None:
    # The identifier is constrained by _require_id; quote dots in a JSON member name.
    _require_id(attempt_id, "attempt")
    path = "$.attempts." + json.dumps(attempt_id)
    row = connection.execute(
        "SELECT json_extract(state_json, ?) FROM main.engineering_work_plans WHERE json_type(state_json, ?)='object' LIMIT 1",
        (path, path),
    ).fetchone()
    if row is None:
        return None
    record = json.loads(row[0])
    if not isinstance(record, dict):
        raise ValueError("invalid stored work attempt")
    return record



def _bind_isolated_claim(
    workspace: str,
    *,
    attempt_id: str,
    plan_sha256: str,
    task_id: str,
    agent_id: str,
    pool_id: str,
) -> str:
    """Bind one claim directory under the owning workspace runtime root."""
    root = Path(workspace)
    if not root.is_dir():
        raise ValueError("claim workspace is not a directory")
    relative = f".polaris/runtime/engineering/claims/{attempt_id}"
    guarded_create_directory(str(root), relative, parents=True, exist_ok=True)
    bound = (root / relative).resolve()
    runtime = (root / ".polaris" / "runtime").resolve()
    if runtime != bound and runtime not in bound.parents:
        raise ValueError("claim directory escaped the runtime root")
    marker = bound / "CLAIM.json"
    identity = {
        "schema": "polaris.engineering.claim.v1",
        "attempt_id": attempt_id,
        "plan_sha256": plan_sha256,
        "task_id": task_id,
        "agent_id": agent_id,
        "pool_id": pool_id,
        "workspace": str(root.resolve()),
        "isolated_workspace": str(bound),
    }
    if marker.is_file():
        current = json.loads(marker.read_text(encoding="utf-8"))
        if not isinstance(current, dict) or any(current.get(key) != value for key, value in identity.items()):
            raise ValueError("claim directory already bound to different work")
        return str(current["isolated_workspace"])
    marker.write_text(json.dumps(identity, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return str(bound)


def _stored_isolated_workspace(existing: Mapping[str, Any]) -> str | None:
    detail = json.loads(existing["detail_json"])
    if not isinstance(detail, dict):
        raise ValueError("invalid stored work attempt")
    value = detail.get("isolated_workspace")
    if value is None:
        return None
    if type(value) is not str or not value:
        raise ValueError("stored claim workspace is invalid")
    return value



def _consumed_upstream(connection: Any, plan_sha256: str, document: Mapping[str, Any], task_id: str) -> list[dict[str, Any]]:
    """Freeze the dependency conclusions visible at claim. Do not copy file bytes."""
    task = _task_def(document, task_id)
    states = _states(connection, plan_sha256)
    packet: list[dict[str, Any]] = []
    for dep in task["depends_on"]:
        state = states[dep]
        evidence = []
        for item in state.get("evidence") or []:
            if isinstance(item, dict) and item.get("kind") and item.get("ref"):
                evidence.append({"kind": str(item["kind"]), "ref": str(item["ref"])})
        packet.append(
            {
                "id": dep,
                "status": state["status"],
                "candidate_sha256": state.get("candidate_sha256"),
                "evidence": evidence[:32],
                "failure": state.get("failure"),
            }
        )
    return packet


def _frozen_reverse(pm: object) -> dict[str, Any] | None:
    """The five reverse facts, or None for a forward plan."""
    if not isinstance(pm, Mapping) or pm.get("kind") != "reverse":
        return None
    examples = pm.get("counterexamples")
    return {
        "reference": pm.get("reference"),
        "input_domain": pm.get("input_domain"),
        "comparison": pm.get("comparison"),
        "tolerance": pm.get("tolerance"),
        "counterexamples": list(examples) if isinstance(examples, list) else examples,
    }


def work_instruction(
    document: Mapping[str, Any],
    task: Mapping[str, Any],
    materials: Mapping[str, Any],
    consumed_upstream: list[dict[str, Any]] | None,
) -> str:
    """The exact task request. Missing upstream stays null rather than becoming an accepted result."""
    body: dict[str, Any] = {
        "project": document["project"],
        "goal": document["pm"]["goal"],
        "task": task,
        "materials": materials,
        "consumed_upstream": consumed_upstream,
    }
    reverse = _frozen_reverse(document.get("pm"))
    if reverse is not None:
        body["reverse"] = reverse
    return (
        "Implement only this work-plan task in the bound worker workspace. "
        "Use the supplied frozen inputs and the recorded upstream conclusions. "
        "Do not treat a missing, falsified, or recheck upstream as an accepted current result.\n"
        + json.dumps(body, ensure_ascii=False, sort_keys=True)
    )


def claim_work(
    store: EngineeringSessionStore,
    *,
    plan_sha256: str,
    task_id: str,
    agent_id: str,
    pool_id: str,
    slots: int | None,
    attempt_id: str,
    workspace: str,
    capability: str | None = None,
    permission: str | None = None,
    device: str | None = None,
    subscription_remainder: int | None = None,
    subscription_observed: bool = False,
    host_limit: int | None = None,
    auto_dispatch: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Reserve one ready task and one pool slot. The same attempt replays."""
    _require_id(plan_sha256, "plan")
    _require_id(task_id, "task")
    _require_id(agent_id, "agent")
    _require_id(pool_id, "pool")
    _require_id(attempt_id, "attempt")
    if (slots is None and host_limit is None) or (slots is not None and (type(slots) is not int or not 1 <= slots <= 256)):
        raise ValueError("operator pool slots must be an integer from 1 to 256")
    with _plan_transaction(store, plan_sha256) as connection:
        document = _document(connection, plan_sha256)
        existing = _stored_work_attempt(connection, attempt_id)
        if existing is not None:
            if (
                existing["plan_sha256"] != plan_sha256
                or existing["task_id"] != task_id
                or existing["agent_id"] != agent_id
                or existing["pool_id"] != pool_id
                or (auto_dispatch is not None and json.loads(existing["detail_json"]).get("auto_dispatch") != auto_dispatch)
            ):
                raise EngineeringSessionConflictError("attempt identity reused for different work")
            return {
                "replayed": True,
                "attempt_id": attempt_id,
                "isolated_workspace": _stored_isolated_workspace(existing),
                "view": _load_view(store, connection, plan_sha256),
            }
        task_row = _task_row(connection, plan_sha256, task_id)
        if task_row["status"] not in {"ready", "recheck"}:
            task_def = _task_def(document, task_id)
            states = _states(connection, plan_sha256)
            unmet = [dep for dep in task_def["depends_on"] if states[dep]["status"] != "accepted"]
            target = ", ".join(unmet) if unmet else "its dependencies"
            raise ValueError(f"task is not claimable; advance {target}")
        task_def = _task_def(document, task_id)
        _match_offer(
            task_def,
            capability=capability,
            permission=permission,
            device=device,
            workspace=workspace,
            subscription_remainder=subscription_remainder,
            subscription_observed=subscription_observed,
        )
        offer = {"slots": slots, "subscription_remainder": subscription_remainder if subscription_observed else None}
        if host_limit is not None:
            if type(host_limit) is not int or host_limit < 1:
                raise ValueError("a managed claim requires an available host slot")
            slots = host_limit
        else:
            assert slots is not None
            if subscription_observed:
                assert subscription_remainder is not None
                slots = min(slots, subscription_remainder)
            held = connection.execute(
                """SELECT COUNT(*) AS held FROM main.engineering_work_plans p, json_each(p.state_json, '$.attempts') a
                   WHERE json_extract(a.value, '$.pool_id')=? AND json_extract(a.value, '$.status') IN ('reserved', 'unknown')""",
                (pool_id,),
            ).fetchone()
            if int(held["held"]) >= slots:
                raise ValueError("capacity exhausted")
        isolated_workspace = _bind_isolated_claim(
            workspace,
            attempt_id=attempt_id,
            plan_sha256=plan_sha256,
            task_id=task_id,
            agent_id=agent_id,
            pool_id=pool_id,
        )
        now = time.time()
        updated = connection.execute(
            """UPDATE engineering_work_tasks
               SET status='claimed', holder=?, attempt_id=?, updated_at=?
               WHERE plan_sha256=? AND task_id=? AND status IN ('ready', 'recheck')""",
            (agent_id, attempt_id, now, plan_sha256, task_id),
        )
        if updated.rowcount != 1:
            raise ValueError("task already claimed")
        detail = {
            "offer": offer,
            "isolated_workspace": isolated_workspace,
            "claimer_pid": os.getpid(),
            "consumed_upstream": _consumed_upstream(connection, plan_sha256, document, task_id),
        }
        if auto_dispatch:
            detail["auto_dispatch"] = auto_dispatch
        connection.execute(
            """INSERT INTO engineering_work_attempts (
                   attempt_id, plan_sha256, task_id, agent_id, pool_id, slots, status,
                   workspace, candidate_sha256, evidence_json, detail_json, created_at, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?, 'reserved', ?, NULL, '[]', ?, ?, ?)""",
            (attempt_id, plan_sha256, task_id, agent_id, pool_id, slots, workspace, _dump(detail), now, now),
        )
        return {
            "replayed": False,
            "attempt_id": attempt_id,
            "isolated_workspace": isolated_workspace,
            "view": _changed_view(store, connection, plan_sha256, attempt_id=attempt_id),
        }


def submit_work(
    store: EngineeringSessionStore,
    *,
    plan_sha256: str,
    attempt_id: str,
    candidate_sha256: str,
    evidence: Sequence[Mapping[str, str]],
) -> dict[str, Any]:
    """Bind deeds to the reserved attempt and release its pool slot."""
    deeds = _deeds(evidence)
    if not _SHA.fullmatch(candidate_sha256):
        raise ValueError("candidate digest must be 64 lowercase hex characters")
    with _plan_transaction(store, plan_sha256) as connection:
        attempt = _attempt(connection, attempt_id, plan_sha256)
        if attempt["status"] != "reserved":
            _note_late(connection, attempt_id, {"candidate_sha256": candidate_sha256, "evidence": deeds})
            return {
                "applied": False,
                "reason": "late_attempt",
                "view": _changed_view(
                    store, connection, plan_sha256, attempt_id=attempt_id, transition="late_submission"
                ),
            }
        now = time.time()
        connection.execute(
            """UPDATE engineering_work_attempts
               SET status='submitted', candidate_sha256=?, evidence_json=?, updated_at=?
               WHERE attempt_id=? AND status='reserved'""",
            (candidate_sha256, _dump(deeds), now, attempt_id),
        )
        connection.execute(
            """UPDATE engineering_work_tasks
               SET status='submitted', candidate_sha256=?, evidence_json=?, updated_at=?
               WHERE plan_sha256=? AND task_id=? AND attempt_id=? AND status='claimed'""",
            (candidate_sha256, _dump(deeds), now, plan_sha256, attempt["task_id"], attempt_id),
        )
        return {"applied": True, "view": _changed_view(store, connection, plan_sha256, attempt_id=attempt_id)}


def judge_work(
    store: EngineeringSessionStore,
    *,
    plan_sha256: str,
    attempt_id: str,
    actor: Actor,
    approved: bool,
    findings: Sequence[Mapping[str, str]] = (),
    located_task_ids: Sequence[str] = (),
    reviewed_candidate_sha256: str | None = None,
    research_outcome: str | None = None,
) -> dict[str, Any]:
    """Bind a QA verdict to the submitted candidate. Declarations cannot approve."""
    if actor != "operator":
        raise PermissionError("only the plan operator can record this verdict; independent QA requires a native review")
    if type(approved) is not bool:
        raise ValueError("approved must be a boolean")
    if research_outcome not in {None, "falsified"}:
        raise ValueError("unsupported research outcome")
    if research_outcome == "falsified" and approved:
        raise ValueError("a falsified hypothesis is not an acceptance")
    with _plan_transaction(store, plan_sha256) as connection:
        attempt = _attempt(connection, attempt_id, plan_sha256)
        if attempt["status"] != "submitted":
            raise ValueError("verdict requires a submitted attempt")
        document = _document(connection, plan_sha256)
        task = _task_def(document, str(attempt["task_id"]))
        task_row = _task_row(connection, plan_sha256, task["id"])
        if task_row["status"] != "submitted" or task_row["attempt_id"] != attempt_id:
            raise ValueError("verdict attempt is not the current submission")
        if task_row["candidate_sha256"] != attempt["candidate_sha256"]:
            raise ValueError("verdict candidate differs from the submission")
        deeds = json.loads(str(attempt["evidence_json"]))
        deed_refs = {item["ref"] for item in deeds}
        insufficient = any(str(ref) == "declaration" or str(ref).startswith("declaration:") for ref in deed_refs)
        mismatch = reviewed_candidate_sha256 is not None and reviewed_candidate_sha256 != attempt["candidate_sha256"]
        if research_outcome == "falsified":
            if task["kind"] != "research":
                raise ValueError("only a research task can close on a falsified hypothesis")
            if insufficient or mismatch or not deeds:
                raise ValueError("falsified research requires the checked evidence")
            now = time.time()
            failure = {
                "falsified": {
                    "question": task.get("question"),
                    "comparison": task.get("comparison"),
                    "end_condition": task.get("end_condition"),
                }
            }
            connection.execute(
                """UPDATE engineering_work_tasks
                   SET status='falsified', failure_json=?, updated_at=?
                   WHERE plan_sha256=? AND task_id=? AND attempt_id=?""",
                (_dump(failure), now, plan_sha256, task["id"], attempt_id),
            )
            connection.execute(
                """UPDATE engineering_work_attempts
                   SET status='falsified', detail_json=json_patch(detail_json, ?), updated_at=?
                   WHERE attempt_id=?""",
                (_dump({"failure": failure, "verdict_source": "operator"}), now, attempt_id),
            )
            return {"applied": True, "view": _changed_view(store, connection, plan_sha256, attempt_id=attempt_id)}
        if approved and _stale_consumed_upstream(connection, plan_sha256, document, attempt):
            return _release_stale_submission(
                store, connection, plan_sha256=plan_sha256, document=document, task=task, attempt_id=attempt_id,
            )
        if approved and (insufficient or mismatch):
            return _return_candidate(
                store,
                connection,
                plan_sha256=plan_sha256,
                document=document,
                task=task,
                attempt_id=attempt_id,
                reason="insufficient_evidence" if insufficient and not mismatch else "version_mismatch",
            )
        failure: dict[str, Any] | None = None
        if approved:
            if task["kind"] == "acceptance":
                _require_criteria(document, findings, deed_refs)
                integration = next(item for item in document["tasks"] if item["kind"] == "integration")
                integration_row = _task_row(connection, plan_sha256, integration["id"])
                if (
                    integration_row["status"] != "accepted"
                    or integration_row["candidate_sha256"] != attempt["candidate_sha256"]
                ):
                    raise ValueError("acceptance candidate differs from the accepted integration candidate")
            elif task["kind"] == "integration" and located_task_ids:
                raise ValueError("an accepted integration has no failed location")
            next_status = "accepted"
        else:
            if task["kind"] == "integration":
                failure = {"located_task_ids": _locations(document, located_task_ids)}
            else:
                failure = {"rejected": True}
            next_status = "rejected"
        now = time.time()
        final_status = next_status
        holder = task_row["holder"]
        bound_attempt: str | None = attempt_id
        if not approved and task["kind"] in _WORK_KINDS:
            final_status = "ready" if _deps_accepted(connection, plan_sha256, document, task) else "blocked"
            holder = None
            bound_attempt = None
        connection.execute(
            """UPDATE engineering_work_tasks
               SET status=?, holder=?, attempt_id=?, failure_json=?, updated_at=?
               WHERE plan_sha256=? AND task_id=?""",
            (
                final_status,
                holder,
                bound_attempt,
                None if failure is None else _dump(failure),
                now,
                plan_sha256,
                task["id"],
            ),
        )
        connection.execute(
            "UPDATE engineering_work_attempts SET status=?, detail_json=json_patch(detail_json, ?), updated_at=? WHERE attempt_id=?",
            (
                "accepted" if approved else "rejected",
                _dump({"failure": failure, "findings": list(findings), "verdict_source": "operator"}),
                now,
                attempt_id,
            ),
        )
        rechecked: list[str] = []
        if approved:
            previous = _prior_accepted_candidate(connection, plan_sha256, str(task["id"]), attempt_id)
            current = str(attempt["candidate_sha256"] or "")
            if previous and previous != current:
                rechecked = _recheck_accepted_consumers(
                    connection, plan_sha256, document, str(task["id"]), previous, current
                )
            _promote(connection, plan_sha256, document)
        return {
            "applied": True,
            "view": _changed_view(
                store,
                connection,
                plan_sha256,
                attempt_id=attempt_id,
                extra={"rechecked_tasks": rechecked} if rechecked else None,
            ),
        }



def claimer_process_alive(pid: object) -> bool | None:
    """None means the reservation has no usable process identity."""
    if type(pid) is not int or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    try:
        data = Path(f"/proc/{pid}/stat").read_bytes()
    except OSError:
        return True
    marker = data.rfind(b")")
    if marker < 0 or marker + 2 >= len(data):
        return True
    return data[marker + 2:marker + 3] != b"Z"


def _plan_states(store: EngineeringSessionStore) -> list[tuple[str, dict[str, Any]]]:
    """Read durable plan snapshots. Do not create the session's temporary projection."""
    with store._connection() as connection:
        columns = {row[1] for row in connection.execute("PRAGMA main.table_info(engineering_work_plans)")}
        if "state_json" not in columns:
            return []
        rows = connection.execute("SELECT plan_sha256, state_json FROM main.engineering_work_plans").fetchall()
    states: list[tuple[str, dict[str, Any]]] = []
    for row in rows:
        parsed = json.loads(row["state_json"] or "{}")
        states.append((str(row["plan_sha256"]), parsed if isinstance(parsed, dict) else {}))
    return states


def reserved_work_attempts(store: EngineeringSessionStore) -> list[dict[str, Any]]:
    """Read reserved attempts from the durable plan snapshot."""
    found: list[dict[str, Any]] = []
    for plan_sha256, state in _plan_states(store):
        attempts = state.get("attempts")
        if not isinstance(attempts, dict):
            continue
        for item in attempts.values():
            if not isinstance(item, dict) or item.get("status") != "reserved":
                continue
            detail = item.get("detail_json")
            if isinstance(detail, str):
                detail = json.loads(detail)
            found.append(
                {
                    "attempt_id": str(item["attempt_id"]),
                    "plan_sha256": plan_sha256,
                    "detail": detail if isinstance(detail, dict) else {},
                }
            )
    return found


def recorded_attempt_ids(store: EngineeringSessionStore) -> set[str]:
    found: set[str] = set()
    for _plan, state in _plan_states(store):
        attempts = state.get("attempts")
        if not isinstance(attempts, dict):
            continue
        found.update(str(item["attempt_id"]) for item in attempts.values() if isinstance(item, dict) and item.get("attempt_id"))
    return found


def reconcile_work_attempt(
    store: EngineeringSessionStore, *, plan_sha256: str, attempt_id: str, observation: Observation
) -> dict[str, Any]:
    """Record a crashed reservation as no-effect, unknown, or a later release."""
    with _plan_transaction(store, plan_sha256) as connection:
        attempt = _attempt(connection, attempt_id, plan_sha256)
        document = _document(connection, plan_sha256)
        task = _task_def(document, str(attempt["task_id"]))
        now = time.time()
        if observation == "no_effect":
            if attempt["status"] != "reserved":
                raise ValueError("no-effect reconcile requires a live reservation")
            status = "ready" if _deps_accepted(connection, plan_sha256, document, task) else "blocked"
            _release_task(connection, plan_sha256, task["id"], status, now)
            connection.execute(
                "UPDATE engineering_work_attempts SET status='released', updated_at=? WHERE attempt_id=?",
                (now, attempt_id),
            )
        elif observation == "unknown":
            if attempt["status"] != "reserved":
                raise ValueError("unknown reconcile requires a live reservation")
            connection.execute(
                """UPDATE engineering_work_tasks SET status='unknown', updated_at=?
                   WHERE plan_sha256=? AND task_id=? AND attempt_id=?""",
                (now, plan_sha256, task["id"], attempt_id),
            )
            connection.execute(
                "UPDATE engineering_work_attempts SET status='unknown', updated_at=? WHERE attempt_id=?",
                (now, attempt_id),
            )
        elif observation == "release_unknown":
            if attempt["status"] != "unknown":
                raise ValueError("release requires an unknown attempt")
            status = "ready" if _deps_accepted(connection, plan_sha256, document, task) else "blocked"
            _release_task(connection, plan_sha256, task["id"], status, now)
            connection.execute(
                "UPDATE engineering_work_attempts SET status='released', updated_at=? WHERE attempt_id=?",
                (now, attempt_id),
            )
        else:
            raise ValueError("unsupported reconcile observation")
        return {"applied": True, "view": _changed_view(store, connection, plan_sha256, attempt_id=attempt_id)}


def revise_accepted_task(store: EngineeringSessionStore, *, plan_sha256: str, task_id: str) -> dict[str, Any]:
    """Open a new attempt on an accepted deliverable. The old candidate and verdict stay."""
    _require_id(task_id, "task")
    with _plan_transaction(store, plan_sha256) as connection:
        document = _document(connection, plan_sha256)
        task = _task_def(document, task_id)
        if task["kind"] == "acceptance":
            raise ValueError("acceptance is closed by a new upstream candidate, not by revising the verdict task")
        row = _task_row(connection, plan_sha256, task_id)
        if row["status"] != "accepted" or not row["candidate_sha256"]:
            raise ValueError("revision requires an accepted candidate")
        status = "ready" if _deps_accepted(connection, plan_sha256, document, task) else "blocked"
        now = time.time()
        connection.execute(
            """UPDATE engineering_work_tasks
               SET status=?, holder=NULL, attempt_id=NULL, updated_at=?
               WHERE plan_sha256=? AND task_id=? AND status='accepted'""",
            (status, now, plan_sha256, task_id),
        )
        return {"applied": True, "view": _changed_view(store, connection, plan_sha256)}



def _prior_accepted_candidate(connection: Any, plan_sha256: str, task_id: str, attempt_id: str) -> str | None:
    row = connection.execute(
        """SELECT candidate_sha256 FROM engineering_work_attempts
           WHERE plan_sha256=? AND task_id=? AND status='accepted' AND attempt_id!=?
             AND candidate_sha256 IS NOT NULL
           ORDER BY updated_at DESC, rowid DESC LIMIT 1""",
        (plan_sha256, task_id, attempt_id),
    ).fetchone()
    return None if row is None else str(row["candidate_sha256"])


def _accepted_consumers(document: Mapping[str, Any], upstream_id: str) -> list[str]:
    children: dict[str, list[str]] = {}
    for task in document["tasks"]:
        for dep in task["depends_on"]:
            children.setdefault(str(dep), []).append(str(task["id"]))
    ordered: list[str] = []
    seen: set[str] = set()
    pending = list(children.get(upstream_id, []))
    while pending:
        current = pending.pop(0)
        if current in seen:
            continue
        seen.add(current)
        ordered.append(current)
        pending.extend(children.get(current, []))
    return ordered


def _recheck_accepted_consumers(
    connection: Any,
    plan_sha256: str,
    document: Mapping[str, Any],
    upstream_id: str,
    previous: str,
    current: str,
) -> list[str]:
    """Mark accepted outputs that consumed the old upstream version. Leave live attempts alone."""
    reason = _dump({"recheck": {"upstream": upstream_id, "from": previous, "to": current}})
    now = time.time()
    marked: list[str] = []
    for task_id in _accepted_consumers(document, upstream_id):
        row = _task_row(connection, plan_sha256, task_id)
        if row["status"] != "accepted":
            continue
        updated = connection.execute(
            """UPDATE engineering_work_tasks
               SET status='recheck', holder=NULL, attempt_id=NULL, failure_json=?, updated_at=?
               WHERE plan_sha256=? AND task_id=? AND status='accepted'""",
            (reason, now, plan_sha256, task_id),
        )
        if updated.rowcount == 1:
            marked.append(task_id)
    return marked


def reopen_work_task(store: EngineeringSessionStore, *, plan_sha256: str, task_id: str) -> dict[str, Any]:
    """Return a rejected task to the ready set without deleting its failure record."""
    _require_id(task_id, "task")
    with _plan_transaction(store, plan_sha256) as connection:
        document = _document(connection, plan_sha256)
        task = _task_def(document, task_id)
        row = _task_row(connection, plan_sha256, task_id)
        if row["status"] != "rejected":
            raise ValueError("only a rejected task can be reopened")
        status = "ready" if _deps_accepted(connection, plan_sha256, document, task) else "blocked"
        now = time.time()
        connection.execute(
            """UPDATE engineering_work_tasks
               SET status=?, holder=NULL, attempt_id=NULL, updated_at=?
               WHERE plan_sha256=? AND task_id=? AND status='rejected'""",
            (status, now, plan_sha256, task_id),
        )
        return {"applied": True, "view": _changed_view(store, connection, plan_sha256)}


def _unknown_capacity(*, reserved: int | None) -> dict[str, Any]:
    unknown = [
        {"field": "subscription_limit", "source": "共享订阅上限未接入"},
        {"field": "platform_limit", "source": "平台上限未接入"},
        {"field": "occupied", "source": "尚无执行槽位占用观测"},
        {"field": "dispatchable", "source": "尚无当前订阅余量及实际占用观测"},
    ]
    if reserved is None:
        unknown.append({"field": "reserved", "source": "未选定计划版本，不合并各版预留"})
    return {
        "scope": "workspace_operator",
        "observation_mode": "snapshot",
        "subscription_limit": None,
        "platform_limit": None,
        "reserved": reserved,
        "occupied": None,
        "dispatchable": None,
        "pools": [],
        "unknown": unknown,
    }


def _stale_consumed_upstream(
    connection: Any, plan_sha256: str, document: Mapping[str, Any], attempt: Any,
) -> str | None:
    """Refuse a verdict that still treats an older dependency version as current."""
    task = _task_def(document, str(attempt["task_id"]))
    deps = [str(dep) for dep in task["depends_on"]]
    if not deps:
        return None
    detail = json.loads(str(attempt["detail_json"] or "{}"))
    frozen = detail.get("consumed_upstream")
    if not isinstance(frozen, list):
        return "stale_upstream"
    recorded = {item.get("id"): item for item in frozen if isinstance(item, dict)}
    states = _states(connection, plan_sha256)
    for dep in deps:
        current = states[dep]
        item = recorded.get(dep)
        if (
            not isinstance(item, dict)
            or item.get("status") != "accepted"
            or current["status"] != "accepted"
            or item.get("candidate_sha256") != current.get("candidate_sha256")
        ):
            return "stale_upstream"
    return None


def _return_candidate(
    store: EngineeringSessionStore,
    connection: Any,
    *,
    plan_sha256: str,
    document: Mapping[str, Any],
    task: Mapping[str, Any],
    attempt_id: str,
    reason: str,
) -> dict[str, Any]:
    now = time.time()
    if task["kind"] in _WORK_KINDS:
        status = "ready" if _deps_accepted(connection, plan_sha256, document, task) else "blocked"
    else:
        status = "rejected"
    failure = {"reason": reason}
    connection.execute(
        """UPDATE engineering_work_tasks
           SET status=?, holder=NULL, attempt_id=NULL, failure_json=?, updated_at=?
           WHERE plan_sha256=? AND task_id=?""",
        (status, _dump(failure), now, plan_sha256, task["id"]),
    )
    connection.execute(
        "UPDATE engineering_work_attempts SET status='rejected', detail_json=json_patch(detail_json, ?), updated_at=? WHERE attempt_id=?",
        (_dump({"failure": failure, "verdict_source": "operator"}), now, attempt_id),
    )
    return {
        "applied": False,
        "reason": reason,
        "view": _changed_view(store, connection, plan_sha256, attempt_id=attempt_id),
    }


def _release_stale_submission(
    store: EngineeringSessionStore,
    connection: Any,
    *,
    plan_sha256: str,
    document: Mapping[str, Any],
    task: Mapping[str, Any],
    attempt_id: str,
) -> dict[str, Any]:
    """Drop a stale submission back to the ready set without treating it as current."""
    now = time.time()
    status = "ready" if _deps_accepted(connection, plan_sha256, document, task) else "blocked"
    failure = {"reason": "stale_upstream"}
    connection.execute(
        """UPDATE engineering_work_tasks
           SET status=?, holder=NULL, attempt_id=NULL, failure_json=?, updated_at=?
           WHERE plan_sha256=? AND task_id=?""",
        (status, _dump(failure), now, plan_sha256, task["id"]),
    )
    connection.execute(
        "UPDATE engineering_work_attempts SET status='rejected', detail_json=json_patch(detail_json, ?), updated_at=? WHERE attempt_id=?",
        (_dump({"failure": failure, "verdict_source": "operator"}), now, attempt_id),
    )
    return {
        "applied": False,
        "reason": "stale_upstream",
        "view": _changed_view(store, connection, plan_sha256, attempt_id=attempt_id),
    }


def _match_offer(
    task: Mapping[str, Any],
    *,
    capability: str | None,
    permission: str | None,
    device: str | None,
    workspace: str,
    subscription_remainder: int | None,
    subscription_observed: bool,
) -> None:
    required_capability = task.get("required_capability")
    if isinstance(required_capability, str) and required_capability and capability != required_capability:
        raise ValueError("agent capability does not match the task")
    required_permission = task.get("required_permission")
    if isinstance(required_permission, str) and required_permission and permission != required_permission:
        raise ValueError("agent permission does not match the task")
    required_device = task.get("required_device")
    if isinstance(required_device, str) and required_device and device != required_device:
        raise ValueError("agent device does not match the task")
    if not isinstance(workspace, str) or not workspace.strip():
        raise ValueError("agent workspace is required")
    if subscription_observed and type(subscription_remainder) is not int:
        raise ValueError("subscription remainder unknown")
    if subscription_observed and isinstance(subscription_remainder, int) and subscription_remainder < 1:
        raise ValueError("capacity exhausted")


def _plan_task(
    task_id: str,
    kind: str,
    package: str,
    deliverable: str,
    completion_condition: str,
    capability: str,
    goal: str,
    *,
    outputs: tuple[str, ...] = (),
    inputs: tuple[str, ...] = (),
    depends: tuple[str, ...] = (),
) -> dict[str, Any]:
    return {
        "id": task_id,
        "package": package,
        "kind": kind,
        "deliverable": deliverable,
        "completion_condition": completion_condition,
        "required_capability": capability,
        "estimate_basis": f"未测量工时。依据是「{deliverable}」和目标中的 {len(goal.strip())} 个字符。",
        "inputs": list(inputs),
        "outputs": list(outputs),
        "depends_on": list(depends),
        "write_boundary": task_id,
        "exclusive_resources": [],
    }


def _research_task(item: Mapping[str, Any]) -> dict[str, Any]:
    for key in ("id", "question", "comparison", "end_condition"):
        value = item.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"research unknown needs {key}")
    blocks = item.get("blocks", [])
    if not isinstance(blocks, list) or any(not isinstance(value, str) for value in blocks):
        raise ValueError("research unknown blocks must be criterion ids")
    task = _plan_task(
        str(item["id"]).strip(),
        "research",
        "research",
        str(item["question"]).strip(),
        str(item["end_condition"]).strip(),
        "research",
        str(item["question"]),
        outputs=(f"found-{str(item['id']).strip()}",),
    )
    task["question"] = str(item["question"]).strip()
    task["end_condition"] = str(item["end_condition"]).strip()
    task["comparison"] = str(item["comparison"]).strip()
    task["package_statement"] = "整个项目里尚未查明、需要对照才能继续的部分"
    task["_blocks"] = list(blocks)
    return task


def _criterion_task(
    criterion: Mapping[str, str],
    goal: str,
    blocked_by: Mapping[str, str],
) -> dict[str, Any]:
    criterion_id = criterion["id"]
    research_id = blocked_by.get(criterion_id)
    inputs: tuple[str, ...] = ()
    depends: tuple[str, ...] = ()
    if research_id is not None:
        inputs = (f"found-{research_id}",)
        depends = (research_id,)
    task = _plan_task(
        criterion_id,
        "verification",
        "delivery",
        criterion["statement"],
        criterion["statement"],
        "verification",
        goal,
        outputs=(f"done-{criterion_id}",),
        inputs=inputs,
        depends=depends,
    )
    task["package_statement"] = "整个项目要让客户做到的事"
    return task


def _validate_pm(pm: object) -> None:
    if not isinstance(pm, dict):
        raise ValueError("work plan PM section must contain goal, materials and completion criteria")
    kind = pm.get("kind", "forward")
    if kind not in {"forward", "reverse"}:
        raise ValueError("work plan kind must be forward or reverse")
    if kind == "forward":
        if set(pm) - {"kind"} != _PM_KEYS:
            raise ValueError("work plan PM section must contain goal, materials and completion criteria")
        return
    missing = sorted(_PM_REVERSE_KEYS - set(pm))
    extra = set(pm) - (_PM_KEYS | _PM_REVERSE_KEYS | {"kind"})
    if missing or extra or pm.get("kind") != "reverse":
        detail = ", ".join(missing) if missing else "unexpected fields"
        raise ValueError(
            "reverse project must fix reference, input domain, comparison, tolerance and counterexamples; "
            f"missing {detail}"
        )
    for key in ("reference", "input_domain", "comparison", "tolerance"):
        value = pm.get(key)
        if not isinstance(value, str) or not value.strip() or "\0" in value:
            raise ValueError(f"reverse project {key.replace('_', ' ')} is required")
    examples = pm.get("counterexamples")
    if (
        not isinstance(examples, list)
        or not examples
        or any(not isinstance(item, str) or not item.strip() or "\0" in item for item in examples)
    ):
        raise ValueError("reverse project counterexamples are required")


def _validate_plan(plan: object) -> None:
    if not isinstance(plan, dict) or set(plan) != _PLAN_KEYS or plan.get("schema") != "engineering.work-plan.v1":
        raise ValueError("unsupported work plan schema")
    project = plan.get("project")
    if not isinstance(project, str) or not _ID.fullmatch(project):
        raise ValueError("invalid work plan project")
    pm = plan.get("pm")
    _validate_pm(pm)
    if not isinstance(pm, dict) or not isinstance(pm.get("goal"), str) or not pm["goal"].strip():
        raise ValueError("work plan goal is required")
    materials = pm.get("materials")
    if not isinstance(materials, list) or any(not isinstance(item, str) or not item.strip() for item in materials):
        raise ValueError("work plan materials must be a list of text")
    criteria = pm.get("completion_criteria")
    if not isinstance(criteria, list) or not criteria:
        raise ValueError("work plan completion criteria are required")
    criterion_ids: set[str] = set()
    for criterion in criteria:
        if not isinstance(criterion, dict) or set(criterion) != _CRITERION_KEYS:
            raise ValueError("invalid completion criterion")
        if not isinstance(criterion.get("id"), str) or not _ID.fullmatch(criterion["id"]):
            raise ValueError("invalid completion criterion id")
        if not isinstance(criterion.get("statement"), str) or not criterion["statement"].strip():
            raise ValueError("invalid completion criterion statement")
        if criterion["id"] in criterion_ids:
            raise ValueError(f"duplicate completion criterion {criterion['id']}")
        criterion_ids.add(criterion["id"])
    tasks = plan.get("tasks")
    if not isinstance(tasks, list) or not 3 <= len(tasks) <= _TASK_LIMIT:
        raise ValueError("work plan requires 3–4096 tasks")
    catalog: dict[str, dict[str, Any]] = {}
    producers: dict[str, str] = {}
    for task in tasks:
        if (
            not isinstance(task, dict)
            or set(task) - _TASK_KEYS
            or not set(task)
            | {
                "question",
                "end_condition",
                "covers",
                "completion_condition",
                "required_capability",
                "estimate_basis",
                "comparison",
                "required_permission",
                "required_device",
                "package_statement",
            }
            >= _TASK_KEYS
        ):
            raise ValueError("invalid work plan task")
        if any(
            key not in task
            for key in (
                "id",
                "package",
                "kind",
                "deliverable",
                "inputs",
                "outputs",
                "depends_on",
                "write_boundary",
                "exclusive_resources",
            )
        ):
            raise ValueError("invalid work plan task")
        task_id = task.get("id")
        if not isinstance(task_id, str) or not _ID.fullmatch(task_id):
            raise ValueError("invalid work plan task id")
        if task_id in catalog:
            raise ValueError(f"duplicate task {task_id}")
        if task.get("kind") not in _KINDS:
            raise ValueError(f"invalid task kind for {task_id}")
        if not isinstance(task.get("package"), str) or not task["package"].strip():
            raise ValueError(f"invalid package for {task_id}")
        if not isinstance(task.get("deliverable"), str) or not task["deliverable"].strip():
            raise ValueError(f"invalid deliverable for {task_id}")
        for optional in (
            "completion_condition",
            "required_capability",
            "estimate_basis",
            "comparison",
            "required_permission",
            "required_device",
            "package_statement",
        ):
            if optional in task and (not isinstance(task[optional], str) or not str(task[optional]).strip()):
                raise ValueError(f"invalid {optional} for {task_id}")
        if not isinstance(task.get("write_boundary"), str) or not task["write_boundary"].strip():
            raise ValueError(f"invalid write boundary for {task_id}")
        _string_list(task.get("inputs"), f"inputs for {task_id}")
        _string_list(task.get("outputs"), f"outputs for {task_id}")
        _string_list(task.get("depends_on"), f"dependencies for {task_id}")
        _string_list(task.get("exclusive_resources"), f"exclusive resources for {task_id}")
        if task["kind"] == "research" and (
            not isinstance(task.get("question"), str)
            or not task["question"].strip()
            or not isinstance(task.get("end_condition"), str)
            or not task["end_condition"].strip()
        ):
            raise ValueError(f"research task {task_id} needs a question and an end condition")
        if task["kind"] == "acceptance":
            covers = task.get("covers")
            if (
                not isinstance(covers, list)
                or set(covers) != criterion_ids
                or any(not isinstance(item, str) for item in covers)
            ):
                raise ValueError("acceptance task must cover every customer completion criterion")
        elif "covers" in task:
            raise ValueError(f"only the acceptance task covers customer criteria: {task_id}")
        for output in task["outputs"]:
            if output in producers:
                raise ValueError(f"duplicate output {output}")
            producers[output] = task_id
        catalog[task_id] = task
    kinds = [task["kind"] for task in catalog.values()]
    if (
        kinds.count("integration") != 1
        or kinds.count("acceptance") != 1
        or not any(kind in _WORK_KINDS for kind in kinds)
    ):
        raise ValueError("work plan needs one integration, one acceptance and at least one work task")
    acceptance_id = next(task_id for task_id, task in catalog.items() if task["kind"] == "acceptance")
    integration_id = next(task_id for task_id, task in catalog.items() if task["kind"] == "integration")
    if integration_id not in catalog[acceptance_id]["depends_on"]:
        raise ValueError("acceptance must depend on integration")
    if acceptance_id in catalog[integration_id]["depends_on"]:
        raise ValueError("integration cannot depend on acceptance")
    for task_id, task in catalog.items():
        for dep in task["depends_on"]:
            if dep == task_id or dep not in catalog:
                raise ValueError(f"dangling dependency {dep} on {task_id}")
            if task["depends_on"].count(dep) > 1:
                raise ValueError(f"duplicate dependency {dep} on {task_id}")
    _acyclic(catalog)
    ancestors = _ancestors(catalog)
    for task_id, task in catalog.items():
        for name in task["inputs"]:
            producer = producers.get(name)
            if producer is None:
                raise ValueError(f"dangling input {name} on {task_id}")
            if producer not in ancestors[task_id]:
                raise ValueError(f"incompatible input {name} on {task_id}")
    for left_id, left in catalog.items():
        for right_id, right in catalog.items():
            if left_id >= right_id:
                continue
            if left_id in ancestors[right_id] or right_id in ancestors[left_id]:
                continue
            if left["write_boundary"] == right["write_boundary"]:
                raise ValueError(f"concurrent tasks share a write boundary: {left_id}, {right_id}")
            shared = set(left["exclusive_resources"]) & set(right["exclusive_resources"])
            if shared:
                raise ValueError(f"concurrent tasks share an exclusive resource: {left_id}, {right_id}")


def _ancestors(catalog: Mapping[str, Mapping[str, Any]]) -> dict[str, set[str]]:
    ancestors: dict[str, set[str]] = {}

    def walk(task_id: str, trail: set[str]) -> set[str]:
        if task_id in ancestors:
            return ancestors[task_id]
        if task_id in trail:
            return set()
        found: set[str] = set()
        for dep in catalog[task_id]["depends_on"]:
            found.add(dep)
            found.update(walk(dep, trail | {task_id}))
        ancestors[task_id] = found
        return found

    for task_id in catalog:
        walk(task_id, set())
    return ancestors


def _acyclic(catalog: Mapping[str, Mapping[str, Any]]) -> None:
    from graphlib import CycleError, TopologicalSorter

    graph = {task_id: list(task["depends_on"]) for task_id, task in catalog.items()}
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as error:
        raise ValueError("work plan dependency cycle") from error


def _assignment(
    tasks: Sequence[Mapping[str, Any]],
    states: Mapping[str, Mapping[str, Any]],
    deps: Mapping[str, Sequence[str]],
) -> dict[str, Any]:
    unfinished = [task for task in tasks if states[task["id"]]["status"] != "accepted"]
    ready = [task for task in unfinished if states[task["id"]]["status"] == "ready"]
    if not unfinished:
        return {
            "mode": "complete",
            "task_ids": [],
            "useful": False,
            "earlier_delivery": "计划内任务已全部审核，当前没有可领取的工作",
        }
    if len(ready) == 1:
        upstream = ready[0]["id"]
        others = [task for task in unfinished if task["id"] != upstream]
        if others and all(_reaches(upstream, task["id"], deps) for task in others):
            return {
                "mode": "upstream",
                "task_ids": [upstream],
                "useful": True,
                "earlier_delivery": f"先完成「{ready[0]['deliverable']}」，其余未完成工作都在等它",
            }
    if ready:
        from graphlib import TopologicalSorter

        children: dict[str, list[str]] = {task["id"]: [] for task in tasks}
        for task in tasks:
            for dep in deps.get(task["id"], ()):
                children.setdefault(str(dep), []).append(task["id"])
        order = {task["id"]: index for index, task in enumerate(tasks)}
        pending = {task["id"] for task in tasks if states[task["id"]]["status"] != "accepted"}
        graph = {
            task_id: [dep for dep in deps.get(task_id, ()) if dep in pending]
            for task_id in pending
        }
        lengths: dict[str, int] = {}
        for task_id in reversed(tuple(TopologicalSorter(graph).static_order())):
            kids = [child for child in children.get(task_id, ()) if child in pending]
            lengths[task_id] = 1 + (max(lengths[child] for child in kids) if kids else 0)

        def remaining_chain(task_id: str) -> int:
            return lengths.get(task_id, 1)

        ready.sort(key=lambda task: (-remaining_chain(task["id"]), order.get(task["id"], len(order))))
        first = ready[0]
        others = "、".join(task["deliverable"] for task in ready[1:])
        if others and remaining_chain(first["id"]) > remaining_chain(ready[1]["id"]):
            earlier = f"先领取「{first['deliverable']}」，它在当前最长未完成依赖链上；其余可同时领取：{others}"
        else:
            earlier = "还可同时领取：" + "、".join(task["deliverable"] for task in ready)
        return {
            "mode": "independent",
            "task_ids": [task["id"] for task in ready],
            "useful": True,
            "earlier_delivery": earlier,
        }
    return {"mode": "waiting", "task_ids": [], "useful": False, "earlier_delivery": "没有可领取的任务"}


def _reaches(upstream: str, task_id: str, deps: Mapping[str, Sequence[str]]) -> bool:
    seen: set[str] = set()
    stack = list(deps.get(task_id, ()))
    while stack:
        current = stack.pop()
        if current == upstream:
            return True
        if current in seen:
            continue
        seen.add(current)
        stack.extend(deps.get(current, ()))
    return False


def _select_version_questions() -> list[dict[str, Any]]:
    """Several versions exist. Do not merge them into one claimable set."""
    notice = "有多份已发布计划，请先选定一版"
    return [
        {
            "id": "remaining_work",
            "prompt": "整个产品还要做什么？",
            "answer": {
                "goal": None,
                "materials": [],
                "completion_criteria": [],
                "open_tasks": [],
                "open_questions": [],
                "notice": notice,
            },
        },
        {
            "id": "ready_today",
            "prompt": "哪些工作今天就能同时开工？",
            "answer": {"claimable": [], "waiting": [], "notice": notice},
        },
        {
            "id": "marginal_agent",
            "prompt": "再增加一个 Agent，能让客户更早拿到什么？",
            "answer": {"useful": False, "mode": "select", "task_ids": [], "earlier_delivery": notice},
        },
    ]


def _questions(
    document: Mapping[str, Any] | None,
    claimable: Sequence[Mapping[str, Any]],
    waiting: Sequence[Mapping[str, Any]],
    assignment: Mapping[str, Any],
) -> list[dict[str, Any]]:
    open_tasks: list[dict[str, Any]] = []
    open_questions: list[dict[str, str]] = []
    packages: list[dict[str, str]] = []
    goal = None
    materials: list[str] = []
    criteria: list[dict[str, str]] = []
    if document is not None:
        goal = document["pm"]["goal"]
        materials = list(document["pm"]["materials"])
        criteria = list(document["pm"]["completion_criteria"])
        waiting_ids = {item["id"] for item in waiting}
        seen_packages: set[str] = set()
        for task in document["tasks"]:
            package = str(task["package"])
            if package not in seen_packages and task["kind"] not in {"integration", "acceptance"}:
                seen_packages.add(package)
                statement = task.get("package_statement") or package
                packages.append({"id": package, "statement": str(statement)})
            if task["id"] not in waiting_ids:
                continue
            open_tasks.append(
                {
                    "id": task["id"],
                    "deliverable": task["deliverable"],
                    "kind": task["kind"],
                    "inputs": list(task["inputs"]),
                    "completion_condition": task.get("completion_condition") or "",
                    "required_capability": task.get("required_capability") or "",
                    "estimate_basis": task.get("estimate_basis") or "",
                }
            )
            if task["kind"] == "research":
                open_questions.append({"id": task["id"], "question": task["question"]})
    return [
        {
            "id": "remaining_work",
            "prompt": "整个产品还要做什么？",
            "answer": {
                "goal": goal,
                "materials": materials,
                "completion_criteria": criteria,
                "packages": packages,
                "open_tasks": open_tasks,
                "open_questions": open_questions,
            },
        },
        {
            "id": "ready_today",
            "prompt": "哪些工作今天就能同时开工？",
            "answer": {"claimable": list(claimable), "waiting": list(waiting)},
        },
        {
            "id": "marginal_agent",
            "prompt": "再增加一个 Agent，能让客户更早拿到什么？",
            "answer": {
                "useful": assignment["useful"],
                "mode": assignment["mode"],
                "task_ids": list(assignment["task_ids"]),
                "earlier_delivery": assignment["earlier_delivery"],
            },
        },
    ]


def _public_task(task: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": task["id"],
        "package": task["package"],
        "kind": task["kind"],
        "deliverable": task["deliverable"],
        "inputs": list(task["inputs"]),
        "completion_condition": task.get("completion_condition") or "",
        "required_capability": task.get("required_capability") or "",
        "estimate_basis": task.get("estimate_basis") or "",
        "comparison": task.get("comparison") or "",
        "outputs": list(task["outputs"]),
        "depends_on": list(task["depends_on"]),
        "write_boundary": task["write_boundary"],
        "exclusive_resources": list(task["exclusive_resources"]),
    }


def _plan_index(connection: Any) -> list[dict[str, Any]]:
    rows = connection.execute("SELECT request_key, plan_sha256, project FROM engineering_work_plans ORDER BY rowid")
    return [dict(row) for row in rows]


def _attempt_projection(connection: Any, plan_sha256: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    rows = connection.execute(
        """SELECT attempt_id, task_id, agent_id, pool_id, slots AS effective_limit_at_claim, status,
                  candidate_sha256, created_at, updated_at,
                  json_extract(detail_json, '$.offer.slots') AS offered_slots,
                  json_extract(detail_json, '$.offer.subscription_remainder') AS subscription_remainder_at_claim,
                  json_extract(detail_json, '$.transitions') AS transitions,
                  json_extract(detail_json, '$.consumed_upstream') AS consumed_upstream,
                  json_extract(detail_json, '$.verdict_source') AS verdict_source,
                  json_extract(detail_json, '$.qa_binding') AS qa_binding,
                  json_extract(detail_json, '$.auto_dispatch') AS auto_dispatch,
                  json_extract(detail_json, '$.integration_conflict.path') AS conflict_path,
                  json_extract(detail_json, '$.integration_conflict.retained_sha256') AS retained_version,
                  json_extract(detail_json, '$.integration_conflict.rejected_sha256') AS rejected_version,
                  json_extract(detail_json, '$.isolated_workspace') AS isolated_workspace,
                  (SELECT json_group_array(substr(json_extract(e.value, '$.ref'), 11))
                   FROM json_each(evidence_json) AS e
                   WHERE json_extract(e.value, '$.kind')='artifact'
                   AND substr(json_extract(e.value, '$.ref'), 1, 10)='workspace:') AS candidate_artifacts
           FROM engineering_work_attempts WHERE plan_sha256=? ORDER BY created_at, rowid""",
        (plan_sha256,),
    )
    attempts: list[dict[str, Any]] = []
    pools: dict[str, dict[str, Any]] = {}
    for row in rows:
        attempt = dict(row)
        attempt["transitions"] = json.loads(attempt["transitions"] or "[]")
        raw_upstream = attempt.get("consumed_upstream")
        attempt["consumed_upstream"] = None if raw_upstream is None else json.loads(raw_upstream)
        attempt["candidate_artifacts"] = json.loads(attempt["candidate_artifacts"])
        attempt["qa_binding"] = json.loads(attempt["qa_binding"]) if attempt["qa_binding"] else None
        attempt["auto_dispatch"] = json.loads(attempt["auto_dispatch"]) if attempt["auto_dispatch"] else None
        attempts.append(attempt)
        pool_id = attempt["pool_id"]
        pool = pools.setdefault(pool_id, {"pool_id": pool_id, "reserved": 0, "unknown_holds": 0})
        pool["reserved"] += int(attempt["status"] == "reserved")
        pool["unknown_holds"] += int(attempt["status"] == "unknown")
        pool.update(
            observed_at=attempt["created_at"],
            offered_slots=attempt["offered_slots"],
            effective_limit_at_claim=attempt["effective_limit_at_claim"],
            subscription_remainder_at_claim=attempt["subscription_remainder_at_claim"],
        )
    capacity = _unknown_capacity(reserved=sum(pool["reserved"] for pool in pools.values()))
    capacity["pools"] = list(pools.values())
    return attempts, capacity


def _load_view(
    store: EngineeringSessionStore, connection: Any, plan_sha256: str, *, plans: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    document_row = connection.execute(
        "SELECT request_key, revision, created_at, document FROM engineering_work_plans WHERE plan_sha256=?",
        (plan_sha256,),
    ).fetchone()
    if document_row is None:
        raise KeyError(f"unknown work plan: {plan_sha256}")
    document = json.loads(str(document_row["document"]))
    _load_work_projection(connection, plan_sha256)
    states = _states(connection, plan_sha256)
    attempts, capacity = _attempt_projection(connection, plan_sha256)
    view = project_work(document, states, request_key=str(document_row["request_key"]), capacity=capacity)
    final = view["acceptance"]
    final_attempt = states[final["task_id"]].get("attempt_id")
    current = next((item for item in attempts if item["attempt_id"] == final_attempt), {})
    receipt = current.get("qa_binding")
    final["independent_qa"] = {
        "status": "unverified",
        "source": current.get("verdict_source") or "unknown",
        "session_id": None,
        "review_event_seq": None,
        "candidate_sha256": None,
        "reason": "no_independent_review",
    }
    if receipt:
        final["independent_qa"].update(receipt, status="stale", reason="current_binding_requires_recheck")
    catalog = _plan_index(connection) if plans is None else plans
    view.update(
        workspace=str(store.workspace),
        plan_sha256=plan_sha256,
        published_at=document_row["created_at"],
        revision=document_row["revision"],
        catalog_revision=len(catalog),
        plans=catalog,
        attempts=attempts,
    )
    return view


def work_qa_request(view: Mapping[str, Any], attempt_id: str) -> dict[str, Any]:
    """Describe the exact native review request for this immutable definition and submitted candidate."""
    from polaris.cells.roles.runtime.internal.engineering_acceptance import (
        FROZEN_REQUIREMENTS_MARKER,
        extract_goal_clauses,
    )

    tasks = {task["kind"]: task for task in view["tasks"] if task["kind"] in {"integration", "acceptance"}}
    final, integrated = tasks["acceptance"], tasks["integration"]
    if final["attempt_id"] != attempt_id or final["status"] not in {"submitted", "accepted"}:
        raise ValueError("independent QA requires the current submitted acceptance attempt")
    candidate = final["candidate_sha256"]
    if not candidate or integrated["status"] != "accepted" or integrated["candidate_sha256"] != candidate:
        raise ValueError("independent QA requires the same accepted integration candidate")
    attempts = {item["attempt_id"]: item for item in view["attempts"]}
    artifacts = sorted(
        set(attempts[attempt_id]["candidate_artifacts"])
        & set(attempts[integrated["attempt_id"]]["candidate_artifacts"])
    )
    for relative in artifacts:
        if not relative or any(part in {"", ".", "..", ".polaris"} for part in relative.split("/")) or "\\" in relative:
            raise ValueError("independent QA artifact must be a workspace-relative product file")
    criteria = [
        {**item, "clause": f"{item['id']}: {json.dumps(item['statement'], ensure_ascii=False)}"}
        for item in view["pm"]["completion_criteria"]
    ]
    clauses = [item["clause"] for item in criteria]
    identity = {
        "workspace": view["workspace"],
        "plan_sha256": view["plan_sha256"],
        "request_key": view["request_key"],
        "acceptance_attempt_id": attempt_id,
        "integration_attempt_id": integrated["attempt_id"],
        "candidate_sha256": candidate,
        "candidate_artifacts": artifacts,
        "goal": view["pm"]["goal"],
        "materials": view["pm"]["materials"],
    }
    reverse = _frozen_reverse(view.get("pm"))
    if reverse is not None:
        identity["reverse"] = reverse
    instruction = "\n".join(
        [
            "Independently verify the current submitted product against every frozen criterion.",
            FROZEN_REQUIREMENTS_MARKER,
            "## Acceptance criteria",
            *("- " + clause for clause in clauses),
            "## Candidate and original goal",
            _dump(identity),
        ]
    )
    if len(instruction.encode("utf-8")) > _PLAN_LIMIT:
        raise ValueError("independent QA request exceeds the work plan size limit")
    if extract_goal_clauses(instruction) != clauses:
        raise ValueError("native reviewer cannot cover all frozen plan criteria in one run")
    request = {
        "request_key": "wpqa-" + hashlib.sha256(instruction.encode("utf-8")).hexdigest(),
        "instruction": instruction,
        "criteria": criteria,
        "candidate_sha256": candidate,
        "candidate_artifacts": artifacts,
        "acceptance_attempt_id": attempt_id,
        "pool_id": attempts[attempt_id]["pool_id"],
    }
    if reverse is not None:
        request["reverse"] = reverse
    return request


def reverse_product_close_block(request: Mapping[str, Any], verdict: object) -> str | None:
    """Keep a reverse product open until acceptance binds the five facts and the verdict cites them.

    Forward plans return None and keep their existing close path.
    """
    reverse = request.get("reverse")
    if not isinstance(reverse, Mapping):
        return None
    instruction = request.get("instruction")
    if not isinstance(instruction, str) or _dump(dict(reverse)) not in instruction:
        return (
            "reverse acceptance instruction is not bound to reference, input domain, "
            "comparison, tolerance and counterexamples"
        )
    citation = verdict.get("reverse_citation") if isinstance(verdict, Mapping) else None
    if (
        not isinstance(citation, Mapping)
        or citation.get("comparison") != reverse.get("comparison")
        or citation.get("counterexamples") != reverse.get("counterexamples")
    ):
        return "reverse verdict must cite the comparison method and counterexamples"
    return None


def bind_work_qa(
    store: EngineeringSessionStore, plan_sha256: str, attempt_id: str, evidence: dict[str, Any]
) -> dict[str, Any]:
    """Record only a host-verified reference on the current submission."""
    with _plan_transaction(store, plan_sha256) as connection:
        view = _load_view(store, connection, plan_sha256)
        request = work_qa_request(view, attempt_id)
        if request["candidate_sha256"] != evidence["candidate_sha256"]:
            raise ValueError("independent QA candidate changed")
        old = view["acceptance"]["independent_qa"]
        if old["session_id"] == evidence["session_id"] and old["review_event_seq"] == evidence["review_event_seq"]:
            return {"replayed": True, "view": view}
        now = time.time()
        connection.execute(
            """UPDATE engineering_work_tasks SET status='accepted', updated_at=?
               WHERE plan_sha256=? AND task_id=? AND attempt_id=?""",
            (now, plan_sha256, view["acceptance"]["task_id"], attempt_id),
        )
        connection.execute(
            """UPDATE engineering_work_attempts SET status='accepted', updated_at=?,
                      detail_json=json_patch(detail_json, ?) WHERE attempt_id=? AND plan_sha256=?""",
            (now, _dump({"qa_binding": evidence}), attempt_id, plan_sha256),
        )
        return {
            "replayed": False,
            "view": _changed_view(store, connection, plan_sha256, attempt_id=attempt_id, transition="independent_qa"),
        }


def work_plan_event_payload(view: dict[str, Any]) -> dict[str, Any]:
    payload = {
        key: view[key] for key in ("workspace", "request_key", "plan_sha256", "project", "revision", "catalog_revision")
    }
    # Freeze the exact committed projection before returning it to the caller.
    # Transport can compact a large graph only after checking its workspace identity.
    size = 0
    encoded: list[str] = []
    for part in json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":")).iterencode(view):
        size += len(part.encode("utf-8"))
        if size > 4 * 1024 * 1024:
            payload.update(requires_snapshot=True, reason="projection_too_large")
            break
        encoded.append(part)
    else:
        # A synchronous caller owns the returned view and may mutate it before publication.
        payload.update(requires_snapshot=False, view=json.loads("".join(encoded)))
    return payload


def read_work_attempts(owner: EngineeringSessionStore | Path, plan_sha256: str) -> list[dict[str, Any]]:
    """Read the exact version's attempt data without creating or upgrading a peer journal."""
    from polaris.cells.roles.runtime.internal.engineering_session import existing_journal

    _require_id(plan_sha256, "plan")
    workspace = owner.workspace if isinstance(owner, EngineeringSessionStore) else owner
    database = workspace / ".polaris" / "runtime" / "engineering" / "sessions.sqlite3"
    with existing_journal(workspace, database) as (connection, _identities):
        columns = {row[1] for row in connection.execute("PRAGMA main.table_info(engineering_work_plans)")}
        if not columns:
            return []
        if "state_json" in columns:
            row = connection.execute(
                "SELECT json_extract(state_json, '$.attempts') FROM main.engineering_work_plans WHERE plan_sha256=?", (plan_sha256,)
            ).fetchone()
            if row is None:
                return []
            if row[0] is not None:
                attempts = json.loads(row[0]).values()
                return [{**item, "detail_json": json.loads(item["detail_json"])} for item in attempts]
        rows = connection.execute(
            "SELECT * FROM main.engineering_work_attempts WHERE plan_sha256=? ORDER BY created_at,rowid", (plan_sha256,)
        )
        return [{**dict(item), "detail_json": json.loads(item["detail_json"])} for item in rows]


def current_work_attempt(store: EngineeringSessionStore, plan_sha256: str, task_id: str) -> str | None:
    with _plan_transaction(store, plan_sha256) as connection:
        current = _task_row(connection, plan_sha256, task_id)["attempt_id"]
        return str(current) if current is not None else None


def work_attempt_status(store: EngineeringSessionStore, *, plan_sha256: str, attempt_id: str) -> str | None:
    """A lease reconciliation may consult only the exact plan's durable attempt."""
    with _plan_transaction(store) as connection:
        row = _stored_work_attempt(connection, attempt_id)
        if row is None:
            return None
        if row["plan_sha256"] != plan_sha256:
            raise EngineeringSessionConflictError("attempt belongs to a different work plan")
        return str(row["status"])


def _changed_view(
    store: EngineeringSessionStore,
    connection: Any,
    plan_sha256: str,
    *,
    published: bool = False,
    attempt_id: str | None = None,
    transition: str | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Stage the projection on the store's ordered callback, which runs only after commit."""
    if not published:
        connection.execute("UPDATE engineering_work_plans SET revision=revision+1 WHERE plan_sha256=?", (plan_sha256,))
    if attempt_id is not None:
        attempt = _attempt(connection, attempt_id, plan_sha256)
        detail = json.loads(attempt["detail_json"])
        transitions = detail.setdefault("transitions", [])
        previous = transitions[-1] if transitions else {}
        task_row = connection.execute(
            "SELECT status FROM engineering_work_tasks WHERE plan_sha256=? AND task_id=?",
            (plan_sha256, attempt["task_id"]),
        ).fetchone()
        record = {
            "kind": transition or attempt["status"],
            "status": attempt["status"],
            "from": previous.get("status"),
            "task_status": None if task_row is None else str(task_row["status"]),
            "task_from": previous.get("task_status"),
            "at": attempt["updated_at"],
        }
        if extra:
            record.update(extra)
        transitions.append(record)
        connection.execute(
            "UPDATE engineering_work_attempts SET detail_json=? WHERE attempt_id=?", (_dump(detail), attempt_id)
        )
    _persist_work_snapshot(connection, plan_sha256)
    view = _load_view(store, connection, plan_sha256)
    # This object stays inside the transaction callback. The owner freezes and
    # bounds the completed public projection exactly once after commit.
    store._transaction_events[connection].append(
        {"kind": "work_plan.changed", "workspace": str(store.workspace), "created_at": time.time(), "payload": {"view": view}}
    )
    return view


def _states(connection: Any, plan_sha256: str) -> dict[str, dict[str, Any]]:
    rows = connection.execute(
        "SELECT * FROM engineering_work_tasks WHERE plan_sha256=?",
        (plan_sha256,),
    ).fetchall()
    states: dict[str, dict[str, Any]] = {}
    for row in rows:
        failure = json.loads(row["failure_json"]) if row["failure_json"] is not None else None
        states[str(row["task_id"])] = {
            "status": str(row["status"]),
            "candidate_sha256": row["candidate_sha256"],
            "holder": row["holder"],
            "updated_at": row["updated_at"],
            "attempt_id": row["attempt_id"],
            "evidence": json.loads(str(row["evidence_json"])),
            "failure": failure,
        }
    return states


def _document(connection: Any, plan_sha256: str) -> dict[str, Any]:
    row = connection.execute(
        "SELECT document FROM engineering_work_plans WHERE plan_sha256=?",
        (plan_sha256,),
    ).fetchone()
    if row is None:
        raise KeyError(f"unknown work plan: {plan_sha256}")
    loaded = json.loads(str(row["document"]))
    if not isinstance(loaded, dict):
        raise ValueError("stored work plan is not an object")
    return loaded


def _resolve_digest(connection: Any, plan_sha256: str | None, request_key: str | None) -> str:
    if plan_sha256 is not None:
        _require_id(plan_sha256, "plan")
    if request_key is None:
        if plan_sha256 is None:
            raise KeyError("work plan identity is required")
        return plan_sha256
    _require_id(request_key, "request key")
    row = connection.execute(
        "SELECT plan_sha256 FROM engineering_work_plans WHERE request_key=?", (request_key,)
    ).fetchone()
    if row is None or (plan_sha256 is not None and row["plan_sha256"] != plan_sha256):
        raise KeyError(f"unknown work plan for the supplied identity: {request_key}")
    return str(row["plan_sha256"])


def _task_row(connection: Any, plan_sha256: str, task_id: str) -> Any:
    row = connection.execute(
        "SELECT * FROM engineering_work_tasks WHERE plan_sha256=? AND task_id=?",
        (plan_sha256, task_id),
    ).fetchone()
    if row is None:
        raise KeyError(f"unknown work task: {task_id}")
    return row


def _attempt(connection: Any, attempt_id: str, plan_sha256: str) -> Any:
    _require_id(attempt_id, "attempt")
    row = connection.execute(
        "SELECT * FROM engineering_work_attempts WHERE attempt_id=?",
        (attempt_id,),
    ).fetchone()
    if row is None or row["plan_sha256"] != plan_sha256:
        raise KeyError(f"unknown work attempt: {attempt_id}")
    return row


def _task_def(document: Mapping[str, Any], task_id: str) -> dict[str, Any]:
    tasks = document["tasks"]
    if not isinstance(tasks, list):
        raise ValueError("stored work plan tasks are not a list")
    for task in tasks:
        if isinstance(task, dict) and task.get("id") == task_id:
            return cast(dict[str, Any], task)
    raise KeyError(f"unknown work task: {task_id}")


def _deps_accepted(connection: Any, plan_sha256: str, document: Mapping[str, Any], task: Mapping[str, Any]) -> bool:
    states = _states(connection, plan_sha256)
    return all(states[dep]["status"] == "accepted" for dep in task["depends_on"])


def _promote(connection: Any, plan_sha256: str, document: Mapping[str, Any]) -> None:
    states = _states(connection, plan_sha256)
    now = time.time()
    for task in document["tasks"]:
        if states[task["id"]]["status"] != "blocked":
            continue
        if all(states[dep]["status"] == "accepted" for dep in task["depends_on"]):
            connection.execute(
                """UPDATE engineering_work_tasks SET status='ready', updated_at=?
                   WHERE plan_sha256=? AND task_id=? AND status='blocked'""",
                (now, plan_sha256, task["id"]),
            )


def _release_task(connection: Any, plan_sha256: str, task_id: str, status: str, now: float) -> None:
    connection.execute(
        """UPDATE engineering_work_tasks
           SET status=?, holder=NULL, attempt_id=NULL, updated_at=?
           WHERE plan_sha256=? AND task_id=?""",
        (status, now, plan_sha256, task_id),
    )


def _note_late(connection: Any, attempt_id: str, body: Mapping[str, Any]) -> None:
    row = connection.execute(
        "SELECT detail_json FROM engineering_work_attempts WHERE attempt_id=?",
        (attempt_id,),
    ).fetchone()
    detail = json.loads(str(row["detail_json"])) if row is not None else {}
    late = detail.get("late_submissions", [])
    if isinstance(late, list):
        late.append(dict(body))
    detail["late_submissions"] = late
    connection.execute(
        "UPDATE engineering_work_attempts SET detail_json=?, updated_at=? WHERE attempt_id=?",
        (_dump(detail), time.time(), attempt_id),
    )


def _require_criteria(document: Mapping[str, Any], findings: Sequence[Mapping[str, str]], deed_refs: set[str]) -> None:
    found: dict[str, str] = {}
    for finding in findings:
        if set(finding) != {"criterion_id", "deed_ref"}:
            raise ValueError("acceptance finding must cite a criterion and a deed")
        criterion_id = finding.get("criterion_id")
        deed_ref = finding.get("deed_ref")
        if not isinstance(criterion_id, str) or not isinstance(deed_ref, str) or not deed_ref.strip():
            raise ValueError("acceptance finding must cite a criterion and a deed")
        if deed_ref not in deed_refs:
            raise ValueError("acceptance finding cites a deed that was not submitted")
        found[criterion_id] = deed_ref
    expected = {item["id"] for item in document["pm"]["completion_criteria"]}
    if set(found) != expected:
        raise ValueError("acceptance must cover every customer completion criterion with a deed")


def _locations(document: Mapping[str, Any], located_task_ids: object) -> list[str]:
    if not isinstance(located_task_ids, Sequence) or isinstance(located_task_ids, (str, bytes)) or not located_task_ids:
        raise ValueError("integration failure must locate at least one task")
    known = {task["id"] for task in document["tasks"] if task["kind"] != "integration"}
    located: list[str] = []
    for task_id in located_task_ids:
        if not isinstance(task_id, str) or task_id not in known or task_id in located:
            raise ValueError(f"integration failure location is invalid: {task_id}")
        located.append(task_id)
    return located


def _deeds(evidence: object) -> list[dict[str, str]]:
    if not isinstance(evidence, Sequence) or isinstance(evidence, (str, bytes)) or not evidence:
        raise ValueError("submission requires deed evidence")
    deeds: list[dict[str, str]] = []
    for item in evidence:
        if not isinstance(item, Mapping) or set(item) != {"kind", "ref"}:
            raise ValueError("evidence must contain kind and ref")
        kind = item.get("kind")
        ref = item.get("ref")
        if kind not in _DEED_KINDS or not isinstance(ref, str) or not ref.strip():
            raise ValueError("evidence must be a command, artifact or observation deed")
        deeds.append({"kind": str(kind), "ref": ref})
    return deeds


def _string_list(value: object, label: str) -> None:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError(f"invalid {label}")


def _require_id(value: str, label: str) -> None:
    if not isinstance(value, str) or (not _ID.fullmatch(value) and not _SHA.fullmatch(value)):
        raise ValueError(f"invalid {label}")


def _dump(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
