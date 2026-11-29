"""Author an explicit project plan with the host's read-only PM and Chief Engineer discussions."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Sequence
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from polaris.cells.context.engine.public import QueryFinalProviderRequestAuditV1, query_final_provider_request_audit
from polaris.cells.roles.runtime.internal.engineering_acceptance import _goal_clause_candidates
from polaris.cells.roles.runtime.internal.engineering_io import run_owned_io
from polaris.cells.roles.runtime.internal.engineering_research_references import decode_research_json
from polaris.cells.roles.runtime.internal.engineering_session import (
    EngineeringSessionConflictError,
    EngineeringSessionStore,
)
from polaris.cells.roles.runtime.internal.engineering_work_plan import (
    _require_id,
    ensure_work_plan_schema,
    freeze_work_plan,
    reverse_project_declared,
)
from polaris.cells.roles.runtime.public.contracts.engineering_run import RunLimits
from polaris.kernelone.llm.contracts.core import AIResponse

if TYPE_CHECKING:
    from polaris.cells.roles.runtime.public.engineering_service import EngineeringRunService


_PM_INSTRUCTION = """Define the customer's project scope and observable completion criteria.
Return one JSON object with goal (the original string), materials (the original array of provided
references in order), and completion_criteria (nonempty array of {id, statement}). Give each distinct customer
requirement an ASCII identifier and a customer-observable statement. Preserve constraints and distinguish
unknowns from supplied facts. Do not inspect or claim to have inspected any files. Output JSON only.
Customer input:
"""
_CE_INSTRUCTION = """Propose the entire project's work breakdown against the approved PM document below.
Return one JSON object with exactly one field, tasks. Each task has id (unique ASCII identifier),
package, kind (research, implementation, verification, integration, or acceptance), deliverable,
completion_condition, required_capability, estimate_basis (range plus assumptions or explicit uncertainty),
inputs, outputs, depends_on, write_boundary, and exclusive_resources. The four list fields contain strings.
Give independent work disjoint write boundaries and exclusive resources. List uncertain questions as
research tasks with question, comparison and end_condition. Inputs are output names of ancestor tasks.
Use exactly one integration task downstream of every work branch and exactly one acceptance task that
depends on integration and covers all PM criterion IDs through its covers array. Preserve the PM scope.
Describe proposed work, never claim execution or acceptance. Output JSON only.
Project and PM document:
"""


_REVERSE_FACT_KEYS = ("reference", "input_domain", "comparison", "tolerance", "counterexamples")


def _reverse_declared(goal: str, materials: Sequence[str]) -> bool:
    return reverse_project_declared(goal, materials)


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


def _evidence(draft: dict[str, Any]) -> dict[str, Any]:
    return {
        "source": "pm_ce",
        "stage": draft["stage"],
        "status": draft["status"],
        "reason": draft.get("reason"),
        "plan_sha256": draft.get("plan_sha256"),
        "roles": [{k: v for k, v in role.items() if k != "output"} for role in draft["roles"]],
    }


class PlanAuthoringError(ValueError):
    """The original request and its retained role observations identify this failure."""

    def __init__(self, draft: dict[str, Any]) -> None:
        self.evidence = _evidence(draft)
        super().__init__(f"{draft['stage']}: {draft['reason']}")


def _reserve(store: EngineeringSessionStore, key: str, inputs: str, limits: RunLimits) -> tuple[bool, dict[str, Any]]:
    # One idempotent authoring operation in the workspace's engineering DB. Unpublished
    # drafts never appear in work-plan projections or grant execution authority.
    with store._transaction() as db:
        ensure_work_plan_schema(db)
        db.execute("""CREATE TABLE IF NOT EXISTS engineering_work_plan_drafts (
            request_key TEXT PRIMARY KEY, inputs TEXT NOT NULL, draft TEXT NOT NULL)""")
        row = db.execute("SELECT inputs,draft FROM engineering_work_plan_drafts WHERE request_key=?", (key,)).fetchone()
        if row:
            if row["inputs"] != inputs:
                raise EngineeringSessionConflictError("plan authoring request key already has different input")
            saved = json.loads(row["draft"])
            if saved["status"] in {"failed", "unknown"}:
                raise PlanAuthoringError(saved)
            if saved["status"] != "ready":
                raise EngineeringSessionConflictError("plan role call is in progress or has an unknown outcome")
            return False, saved
        if db.execute("SELECT 1 FROM engineering_work_plans WHERE request_key=?", (key,)).fetchone():
            raise EngineeringSessionConflictError("request key belongs to an explicitly supplied work plan")
        draft: dict[str, Any] = {"stage": "pm", "status": "calling", "deadline": limits.deadline, "roles": []}
        db.execute("INSERT INTO engineering_work_plan_drafts VALUES (?,?,?)", (key, inputs, _json(draft)))
        return True, draft


def _save(store: EngineeringSessionStore, key: str, draft: dict[str, Any]) -> None:
    with store._transaction() as db:
        db.execute("UPDATE engineering_work_plan_drafts SET draft=? WHERE request_key=?", (_json(draft), key))


def attach_plan_authoring(store: EngineeringSessionStore, view: dict[str, Any]) -> dict[str, Any]:
    """Project only the role evidence belonging to this selected immutable plan."""
    key, digest = view.get("request_key"), view.get("plan_sha256")
    if not view.get("published") or not key or not digest:
        return view
    view["planning"] = {"source": "unattested", "plan_sha256": digest, "roles": []}
    with store._connection() as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='engineering_work_plan_drafts'"
        ).fetchone():
            return view
        row = db.execute(
            """SELECT json_remove(draft,'$.roles[0].output','$.roles[1].output') AS evidence
               FROM engineering_work_plan_drafts WHERE request_key=?""",
            (key,),
        ).fetchone()
    if row:
        draft = json.loads(row["evidence"])
        if draft["status"] == "ready" and draft.get("plan_sha256") == digest:
            view["planning"] = _evidence({**draft, "status": "published"})
    return view


def _pm_document(text: str, goal: str, materials: list[str], clauses: list[str]) -> dict[str, Any]:
    pm = decode_research_json(text.encode("utf-8"))
    reverse = _reverse_declared(goal, materials)
    fields = {"goal", "materials", "completion_criteria"}
    if len(clauses) > 1:
        fields.add("source_coverage")
    if reverse:
        fields.update(_REVERSE_FACT_KEYS)
        fields.add("kind")
    if not isinstance(pm, dict) or set(pm) != fields:
        if reverse:
            raise ValueError(
                "reverse PM output must fix reference, input domain, comparison, tolerance and counterexamples"
            )
        raise ValueError("PM output must contain goal, materials and completion_criteria")
    if pm["goal"] != goal or pm["materials"] != materials:
        raise ValueError("PM output changed the supplied goal or materials")
    criteria = pm["completion_criteria"]
    if not isinstance(criteria, list) or not criteria:
        raise ValueError("PM supplied no completion criteria")
    ids: set[str] = set()
    for item in criteria:
        if not isinstance(item, dict) or set(item) != {"id", "statement"}:
            raise ValueError("invalid PM criterion")
        _require_id(item["id"], "PM criterion")
        if item["id"] in ids or not isinstance(item["statement"], str) or not item["statement"].strip():
            raise ValueError("invalid or duplicate PM criterion")
        ids.add(item["id"])
    if reverse:
        if pm.get("kind") != "reverse":
            raise ValueError(
                "reverse PM output must fix reference, input domain, comparison, tolerance and counterexamples"
            )
        for key in ("reference", "input_domain", "comparison", "tolerance"):
            value = pm.get(key)
            if not isinstance(value, str) or not value.strip() or "\0" in value:
                raise ValueError(
                    "reverse PM output must fix reference, input domain, comparison, tolerance and counterexamples"
                )
        examples = pm.get("counterexamples")
        if (
            not isinstance(examples, list)
            or not examples
            or any(not isinstance(item, str) or not item.strip() or "\0" in item for item in examples)
        ):
            raise ValueError(
                "reverse PM output must fix reference, input domain, comparison, tolerance and counterexamples"
            )
    if len(clauses) > 1:
        coverage = pm.pop("source_coverage")
        if (
            not isinstance(coverage, dict)
            or set(coverage) != set(clauses)
            or any(
                not isinstance(refs, list)
                or not refs
                or any(not isinstance(ref, str) or ref not in ids for ref in refs)
                for refs in coverage.values()
            )
        ):
            raise ValueError("PM must bind each explicit customer requirement to a known completion criterion")
    return pm


def _proposal(text: str, project: str, pm: dict[str, Any]) -> tuple[dict[str, Any], str]:
    ce = decode_research_json(text.encode("utf-8"))
    if not isinstance(ce, dict) or set(ce) != {"tasks"}:
        raise ValueError("Chief Engineer must return a tasks proposal for the approved PM document")
    plan, digest = freeze_work_plan(
        {"schema": "engineering.work-plan.v1", "project": project, "pm": pm, "tasks": ce["tasks"]}
    )
    for task in plan["tasks"]:
        required = ["completion_condition", "required_capability", "estimate_basis"]
        if task["kind"] == "research":
            required.append("comparison")
        if any(not task.get(field) for field in required):
            raise ValueError("Chief Engineer omitted a task's completion condition, capability, estimate or comparison")
    # With the validated acyclic graph, every work branch reaches integration iff
    # no work item is a leaf after removing the customer acceptance gate.
    work = {task["id"] for task in plan["tasks"] if task["kind"] not in {"integration", "acceptance"}}
    upstream = {dep for task in plan["tasks"] if task["kind"] != "acceptance" for dep in task["depends_on"]}
    if work - upstream:
        raise ValueError("Chief Engineer left a work branch outside the integration candidate")
    return plan, digest


def _message_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(part["text"] for part in value if isinstance(part, dict) and isinstance(part.get("text"), str))
    return ""


def _bind_call(workspace: Path, role: str, prompt: str, response: AIResponse, receipt: dict[str, Any]) -> None:
    ref = response.metadata.get("context_snapshot_ref")
    if not isinstance(ref, str):
        raise ValueError("role response has no final provider request snapshot")
    result = query_final_provider_request_audit(
        QueryFinalProviderRequestAuditV1(
            workspace=str(workspace),
            context_snapshot_ref=ref,
        )
    )
    facts = result.payload
    if not result.ok or not isinstance(facts.get("final_physical_request_body"), dict):
        raise ValueError("role response has no readable final physical request")
    if facts.get("role") != role or facts.get("tools") or not facts.get("model") or not facts.get("provider_id"):
        raise ValueError("final physical request does not match the expected read-only role or model")
    if not response.trace_id or facts.get("trace_id") != response.trace_id:
        raise ValueError("role response trace does not match its physical request")
    body = facts["final_physical_request_body"]
    messages = facts["messages"]
    system = _message_text(body.get("instructions")) or "".join(
        _message_text(item.get("content")) for item in messages if item.get("role") in {"system", "developer"}
    )
    identity = "PM" if role == "pm" else "Chief Engineer"
    if f"You are {identity}." not in system or not any(
        item.get("role") == "user" and _message_text(item.get("content")) == prompt for item in messages
    ):
        raise ValueError("physical request omitted the expected role identity or planning input")
    receipt.update(
        context_snapshot_ref=ref,
        trace_id=response.trace_id,
        provider_id=facts["provider_id"],
        model=body.get("model") or facts["model"],
    )


async def author_work_plan(
    owner: EngineeringRunService,
    *,
    workspace: Path,
    request_key: str,
    project: str,
    goal: str,
    materials: Sequence[str],
    limits: RunLimits,
) -> dict[str, Any]:
    """Publish only validated, actually authored role outputs; repeat publication without redispatch."""
    owner._assert_workspace(workspace)
    _require_id(request_key, "request key")
    _require_id(project, "project")
    if (
        not isinstance(goal, str)
        or not goal.strip()
        or isinstance(materials, (bytes, str))
        or not isinstance(materials, Sequence)
    ):
        raise ValueError("plan authoring requires a customer goal and a list of materials")
    references = list(materials)
    if any(not isinstance(item, str) or not item.strip() for item in references):
        raise ValueError("plan authoring materials must be nonempty text")
    inputs = _json({"project": project, "goal": goal, "materials": references})
    if len(inputs.encode("utf-8")) > 2 * 1024 * 1024:
        raise ValueError("plan authoring input exceeds 2 MiB")
    fresh, draft = await run_owned_io(partial(_reserve, owner.store, request_key, inputs, limits))
    clauses = _goal_clause_candidates(goal)
    if fresh:
        prompt = _PM_INSTRUCTION + inputs
        if len(clauses) > 1:
            prompt += (
                "\nAlso return source_coverage, an object mapping every exact source clause below to its "
                "nonempty list of completion criterion IDs:\n" + _json(clauses)
            )
        if _reverse_declared(goal, references):
            prompt += (
                "\nThis goal declares a reverse project. Also return kind as the string reverse, plus "
                "reference, input_domain, comparison, tolerance, and counterexamples. counterexamples is a "
                "nonempty array of strings. Do not omit or rewrite those five facts.\n"
            )
        remaining = min(limits.max_output_bytes, 2 * 1024 * 1024)
        try:
            for role in ("pm", "chief_engineer"):
                draft["stage"] = role
                if role == "chief_engineer":
                    await run_owned_io(partial(_save, owner.store, request_key, draft))
                receipt: dict[str, Any] = {"role": role, "status": "unknown"}
                draft["roles"].append(receipt)
                if remaining <= 0 or (limits.deadline is not None and time.time() >= limits.deadline):
                    receipt["status"] = "not_called"
                    raise ValueError("host planning budget exhausted")
                response = await owner.chat_role(role, prompt, limits=limits)
                raw = response.output.encode("utf-8")
                receipt.update(
                    response_sha256=hashlib.sha256(raw).hexdigest(), response_bytes=len(raw), trace_id=response.trace_id
                )
                if not response.ok:
                    receipt["status"] = "provider_failed"
                    if response.metadata.get("context_snapshot_ref"):
                        try:
                            await run_owned_io(partial(_bind_call, owner.workspace, role, prompt, response, receipt))
                        except ValueError:
                            receipt["request_evidence_status"] = "unverified"
                    else:
                        receipt["request_evidence_status"] = "unavailable"
                    raise ValueError(
                        "role provider failed: "
                        + (response.error_category.value if response.error_category else "unknown")
                    )
                receipt["status"] = "responded_unbound"
                await run_owned_io(partial(_bind_call, owner.workspace, role, prompt, response, receipt))
                receipt["status"] = "responded"
                if len(raw) > remaining:
                    raise ValueError("role response exceeds the host planning output budget")
                remaining -= len(raw)
                receipt["output"] = response.output
                if role == "pm":
                    pm = _pm_document(response.output, goal, references, clauses)
                    prompt = _CE_INSTRUCTION + _json({"project": project, "pm": pm})
            plan, digest = _proposal(draft["roles"][1]["output"], project, pm)
            draft.update(stage="publication", status="ready", plan_sha256=digest)
            await run_owned_io(partial(_save, owner.store, request_key, draft))
        except asyncio.CancelledError:
            if draft["status"] != "ready":
                draft.update(status="unknown", reason="planning cancelled with a possibly dispatched role call")
                await run_owned_io(partial(_save, owner.store, request_key, draft))
            raise
        except Exception as exc:
            reason = str(exc)[:400] if isinstance(exc, ValueError) else f"planning failed ({type(exc).__name__})"
            outcome = "unknown" if draft["roles"] and draft["roles"][-1]["status"] == "unknown" else "failed"
            draft.update(status=outcome, reason=reason)
            await run_owned_io(partial(_save, owner.store, request_key, draft))
            raise PlanAuthoringError(draft) from exc
    else:
        pm = _pm_document(draft["roles"][0]["output"], goal, references, clauses)
        plan, digest = _proposal(draft["roles"][1]["output"], project, pm)
        if digest != draft["plan_sha256"]:
            raise EngineeringSessionConflictError("saved plan proposal has changed")

    def publish() -> dict[str, Any]:
        if any(deadline is not None and time.time() >= deadline for deadline in (limits.deadline, draft["deadline"])):
            try:
                existing = owner.work_plan_view(workspace=workspace, request_key=request_key)
            except KeyError:
                existing = {}
            if existing.get("plan_sha256") != digest:
                raise PlanAuthoringError(
                    {**draft, "status": "failed", "reason": "planning deadline expired before publication"}
                )
        return owner.publish_work_plan(workspace=workspace, request_key=request_key, plan=plan)

    published = await run_owned_io(publish)
    if published["plan_sha256"] != digest:
        raise EngineeringSessionConflictError("published version differs from the authenticated proposal")
    return {**published, "planning": _evidence({**draft, "status": "published"})}
