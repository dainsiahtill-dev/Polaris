"""Compact committed engineering facts over the existing runtime.v2 transport."""

from __future__ import annotations

import asyncio
import base64
import gzip
import json
import re
from datetime import datetime, timezone
from typing import Any

from polaris.delivery.ws.runtime_subjects import resolve_v2_subject
from polaris.infrastructure.messaging.nats.client import get_default_client, get_default_client_snapshot
from polaris.infrastructure.messaging.nats.nats_types import (
    JetStreamConstants,
    RuntimeEventEnvelope,
    create_runtime_event,
)
from polaris.kernelone.storage import resolve_storage_roots
from polaris.kernelone.concurrency import get_concurrency_manager


def compact_engineering_payload(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Keep original full facts in SQLite; send explicit, bounded previews.

    Pixel bytes deliberately stay out of the stream: the console fetches a frame
    from the run's observation endpoint, so the transport stays bounded and the
    journal stays the single source of truth.
    """

    def without_pixels(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: without_pixels(item) for key, item in value.items() if key != "data_base64"}
        if isinstance(value, (list, tuple)):
            return [without_pixels(item) for item in value]
        return value

    # Includes nested check observations. The durable input remains untouched.
    selected = without_pixels(payload)
    if kind == "request_prepared":
        selected = {key: payload[key] for key in ("turn_seq", "evidence_kind") if key in payload}
        route = payload.get("binding_selection")
        if isinstance(route, dict):
            order = route.get("qualified_order")
            if (
                type(route.get("activated")) is bool
                and all(
                    isinstance(route.get(k), str) and re.fullmatch("[0-9a-f]{64}", route[k])
                    for k in ("qualification_record_sha256", "conditions_sha256")
                )
                and isinstance(order, (tuple, list))
                and len(order) <= 32
                and all(
                    isinstance(pair, (tuple, list))
                    and len(pair) == 2
                    and all(isinstance(part, str) and 0 < len(part) <= 256 for part in pair)
                    for pair in order
                )
            ):
                selected["binding_selection"] = {
                    "activated": route["activated"],
                    "qualification_record_sha256": route["qualification_record_sha256"],
                    "conditions_sha256": route["conditions_sha256"],
                    "qualified_order": [list(pair) for pair in order],
                }
        selected["payload_omitted"] = True
    elif kind == "provider_response":
        selected = {
            key: payload[key]
            for key in ("turn_seq", "ok", "error", "model", "provider_id", "trace_id")
            if key in payload
        }
        selected["payload_omitted"] = True
    elif kind == "message":
        selected = {"payload_omitted": True}
        # Surface a bounded human-readable excerpt so live consoles can
        # narrate what the role is doing; the full message stays in SQLite.
        message = payload.get("message")
        if isinstance(message, dict):
            content = message.get("content")
            text = ""
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                parts = [
                    str(block.get("text") or "")
                    for block in content
                    if isinstance(block, dict) and block.get("type") == "text"
                ]
                text = "\n".join(part for part in parts if part)
            if text:
                selected["text"] = text
            role_value = message.get("role")
            if isinstance(role_value, str) and role_value:
                selected["author_role"] = role_value
        if "native_turn_rejection" in payload:
            selected["native_turn_rejection"] = payload["native_turn_rejection"]
    elif kind == "tool_started":
        arguments = payload.get("arguments", {})
        if isinstance(arguments, dict):
            selected["arguments"] = {
                key: value for key, value in arguments.items() if key in {"file", "command", "pattern", "role", "entry"}
            }
            if len(selected["arguments"]) != len(arguments):
                selected["arguments_omitted"] = True
    truncated: list[str] = []

    def bounded(value: Any, path: str, depth: int = 0) -> Any:
        if isinstance(value, str) and len(value.encode("utf-8")) > 4096:
            truncated.append(path)
            return value.encode("utf-8")[:4096].decode("utf-8", errors="ignore")
        if isinstance(value, dict):
            if depth >= 6:
                truncated.append(path)
                return None
            if len(value) > 80:
                truncated.append(path)
            return {str(key): bounded(item, f"{path}.{key}", depth + 1) for key, item in list(value.items())[:80]}
        if isinstance(value, (tuple, list)):
            if len(value) > 50:
                truncated.append(path)
            return [bounded(item, f"{path}[{index}]", depth + 1) for index, item in enumerate(value[:50])]
        return value

    has_checks = "checks" in selected
    has_required_checks = "required_checks" in selected
    has_verification_commands = "verification_commands" in selected
    checks = selected.pop("checks", None)
    required_checks = selected.pop("required_checks", None)
    verification_commands = selected.pop("verification_commands", None)
    projected: dict[str, Any] = bounded(selected, "payload")
    if has_required_checks:
        # Commands and observation identities are evidence, not text previews.
        projected["required_checks"] = required_checks
    if has_verification_commands:
        projected["verification_commands"] = verification_commands

    def check_previews(maximum: int, *, essential_only: bool = False) -> Any:
        if not isinstance(checks, (tuple, list)):
            return checks
        previews: list[Any] = []
        for index, check in enumerate(checks):
            if not isinstance(check, dict):
                previews.append(check)
                continue
            preview = (
                {
                    key: check[key]
                    for key in ("call_id", "tool", "ok", "content", "exit_code", "interrupted")
                    if key in check
                }
                if essential_only
                else dict(check)
            )
            content = preview.get("content")
            if isinstance(content, str) and len(content.encode("utf-8")) > maximum:
                preview["content"] = content.encode("utf-8")[:maximum].decode("utf-8", errors="ignore")
                preview["content_truncated"] = True
                truncated.append(f"payload.checks[{index}].content")
            previews.append(preview)
        return previews

    if has_checks:
        projected["checks"] = check_previews(4096)
    if truncated:
        projected["truncated_fields"] = truncated[:80]
    if len(json.dumps(projected, ensure_ascii=False).encode("utf-8")) > 60_000:
        projected = {
            key: projected[key]
            for key in (
                "status",
                "role",
                "workflow",
                "text",
                "verification",
                "require_qa",
                "qa_verdict",
                "project_outcome",
                "acceptance_basis",
                "acceptance_dimensions",
                "acceptance_fidelity_missing",
                "workspace_revision",
                "roles",
                "active_roles",
                "turn_seq",
                "call_id",
                "tool",
                "ok",
                "exit_code",
                "interrupted",
                "content",
            )
            if key in projected
        }
        if has_required_checks:
            projected["required_checks"] = required_checks
        if has_verification_commands:
            projected["verification_commands"] = verification_commands
        projected["payload_omitted"] = True
        for maximum in (1024, 256, 64):
            if has_checks:
                projected["checks"] = check_previews(maximum, essential_only=True)
            if truncated:
                projected["truncated_fields"] = truncated[:80]
            if len(json.dumps(projected, ensure_ascii=False).encode("utf-8")) <= 60_000:
                return projected
        # No partial verdict/check list: the existing same-run HTTP snapshot
        # owns the complete required shape when it cannot fit this transport.
        return {
            "snapshot_required": True,
            "payload_omitted": True,
            "checks_count": len(checks) if isinstance(checks, (tuple, list)) else None,
            "required_checks_count": len(required_checks) if isinstance(required_checks, (tuple, list)) else None,
            "verification_commands_count": len(verification_commands)
            if isinstance(verification_commands, (tuple, list))
            else None,
            "reason": "required_projection_exceeds_transport_budget",
        }
    return projected



def _subject_rejected(row: object) -> bool:
    allowed = {"kind", "id", "source", "disabled", "rate_limited", "dispatchable", "dispatchable_source"}
    if not isinstance(row, dict) or set(row) - allowed or {"kind", "id", "source"} - set(row):
        return True
    kind, ident, source = row["kind"], row["id"], row["source"]
    if kind not in {"model", "role"} or type(ident) is not str or not ident or any(ch.isspace() for ch in ident) or len(ident) > 128:
        return True
    if kind == "model" and (ident.count("/") != 1 or ident.startswith("/") or ident.endswith("/")):
        return True
    if kind == "role" and ident not in {"director", "pm", "chief_engineer", "qa"}:
        return True
    if type(source) is not str or not source or len(source) > 1024:
        return True
    disabled, limited = row.get("disabled", False), row.get("rate_limited", False)
    if type(disabled) is not bool or type(limited) is not bool or not (disabled or limited):
        return True
    if "dispatchable" in row and row["dispatchable"] != 0:
        return True
    origin = row.get("dispatchable_source")
    return origin is not None and (type(origin) is not str or not origin or len(origin) > 1024)


def _capacity_event_body(workspace: str, body: Any) -> dict[str, Any]:
    """Allow only aggregate host capacity facts on a workspace's public channel."""
    if not isinstance(body, dict) or set(body) != {"workspace", "scope_id", "revision", "capacity"}:
        raise ValueError("invalid capacity event fields")
    scope_id, revision, capacity = body["scope_id"], body["revision"], body["capacity"]
    if (
        body["workspace"] != workspace or not isinstance(scope_id, str) or not re.fullmatch(r"[0-9a-f]{16,64}", scope_id)
        or type(revision) is not int or revision < 0 or not isinstance(capacity, dict)
        or capacity.get("scope") != "host_shared_pool" or capacity.get("scope_id") != scope_id
        or type(capacity.get("revision")) is not int or capacity["revision"] != revision
    ):
        raise ValueError("capacity event resource or workspace identity mismatch")
    totals = {"platform_limit", "subscription_limit", "reserved", "occupied", "unknown_holds", "local_upper_bound", "dispatchable", "external_holds"}
    meta = {"scope", "scope_id", "revision", "observed_at", "observation_mode", "pools", "unknown", "subjects"}
    if set(capacity) - (meta | totals) or any(
        count is not None and (type(count) is not int or count < 0)
        for count in (capacity.get(key) for key in totals)
    ):
        raise ValueError("invalid shared capacity totals")
    pool_fields = {
        "pool_id",
        "source",
        "limit",
        "reserved",
        "occupied",
        "unknown_holds",
        "local_upper_bound",
        "dispatchable",
        "dispatchable_source",
        "subscription_limit",
        "observed_at",
        "rate_limited",
        "disabled",
        "external_holds",
        "aliases",
    }

    def nested_rejected(row: object, allowed: set[str]) -> bool:
        if not isinstance(row, dict) or set(row) - allowed:
            return True
        for key, value in row.items():
            if value is None:
                continue
            if key in {"rate_limited", "disabled"}:
                if type(value) is not bool:
                    return True
                continue
            if key == "aliases":
                if type(value) is not list or any(type(item) is not str or not item or len(item) > 64 for item in value):
                    return True
                continue
            if type(value) is bool or type(value) not in (int, float, str):
                return True
        return False

    for name, allowed in (("pools", pool_fields), ("unknown", {"field", "source"})):
        rows = capacity.get(name)
        if not isinstance(rows, list) or any(nested_rejected(row, allowed) for row in rows):
            raise ValueError("capacity projection contains unsupported nested facts")
    subject_rows = capacity.get("subjects", [])
    if not isinstance(subject_rows, list) or any(_subject_rejected(row) for row in subject_rows):
        raise ValueError("capacity projection contains unsupported nested facts")
    if type(capacity.get("observed_at")) not in (int, float) or not isinstance(capacity.get("observation_mode"), str):
        raise ValueError("capacity projection is missing its observation")
    if len(json.dumps(body, ensure_ascii=True, allow_nan=False)) > 128 * 1024:
        raise ValueError("aggregate capacity event exceeds the runtime frame budget")
    return body


def engineering_event_envelope(event: dict[str, Any]) -> tuple[str, RuntimeEventEnvelope]:
    """SQL session sequence stays in payload; NATS owns envelope cursor."""
    workspace = str(event["workspace"])
    # The existing WS helper uses this same K1 resolver. Store events already
    # carry a validated absolute workspace; no legacy status facade is needed.
    workspace_key = str(resolve_storage_roots(workspace).workspace_key)
    if event["kind"] == "capacity.changed":
        body = _capacity_event_body(workspace, event["payload"])
        channel = "status.capacity"
        envelope = create_runtime_event(workspace_key, "", channel, "capacity.changed", body)
        envelope.event_id = f"capacity:{workspace_key}:{body['scope_id']}:{body['revision']}"
        envelope.ts = datetime.fromtimestamp(float(event["created_at"]), timezone.utc).isoformat()
        return resolve_v2_subject(workspace_key, channel), envelope
    if event["kind"] == "work_plan.changed":
        body = event["payload"]
        if body["workspace"] != workspace:
            raise ValueError("work plan event workspace mismatch")
        if any(key in body for key in ("view_encoding", "encoded_view", "view_bytes")):
            raise ValueError("work plan transport encoding is assigned by the publisher")
        view = body.get("view")
        if body["requires_snapshot"] is False:
            identity = ("workspace", "request_key", "plan_sha256", "revision", "catalog_revision", "project")
            if not isinstance(view, dict) or any(view.get(key) != body[key] for key in identity):
                raise ValueError("work plan projection identity mismatch")
            raw = json.dumps(view, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
            if len(raw) > 32 * 1024:
                body = {key: body[key] for key in identity}
                encoded = (
                    base64.b64encode(gzip.compress(raw, compresslevel=1, mtime=0))
                    if len(raw) <= 4 * 1024 * 1024 else b""
                )
                if encoded and len(encoded) <= 120 * 1024:
                    body.update(requires_snapshot=False, view_encoding="gzip+base64", view_bytes=len(raw),
                                encoded_view=encoded.decode("ascii"))
                else:
                    body.update(requires_snapshot=True, reason="projection_too_large")
        elif body["requires_snapshot"] is not True or "view" in body:
            raise ValueError("invalid work plan snapshot notice")
        channel = "status.work_plan"
        envelope = create_runtime_event(workspace_key, "", channel, "work_plan.changed", body)
        envelope.event_id = f"work-plan:{workspace_key}:{body['plan_sha256']}:{body['revision']}"
        envelope.ts = datetime.fromtimestamp(float(event["created_at"]), timezone.utc).isoformat()
        return resolve_v2_subject(workspace_key, channel), envelope
    session_id = str(event["session_id"])
    body = {
        "session_id": session_id,
        "seq": int(event["seq"]),
        "workspace": workspace,
        "role": str(event["role"]),
        "kind": str(event["kind"]),
        "payload": compact_engineering_payload(str(event["kind"]), event["payload"]),
    }
    envelope = create_runtime_event(
        workspace_key,
        session_id,
        "event.engineering",
        str(event["kind"]),
        body,
        meta={"engine_version": "engineering_v2"},
    )
    envelope.event_id = f"engineering:{workspace_key}:{session_id}:{event['seq']}"
    envelope.ts = datetime.fromtimestamp(float(event["created_at"]), timezone.utc).isoformat()
    return resolve_v2_subject(workspace_key, "event.engineering"), envelope


async def publish_engineering_event(event: dict[str, Any]) -> bool:
    """Use only an already managed connection; offline callers do not start one."""
    if not get_default_client_snapshot()["is_connected"]:
        raise RuntimeError("engineering realtime publication unavailable: managed NATS client is disconnected")
    if event["kind"] == "work_plan.changed":
        subject, envelope = await asyncio.get_running_loop().run_in_executor(
            get_concurrency_manager().get_io_pool(), engineering_event_envelope, event
        )
    else:
        subject, envelope = engineering_event_envelope(event)
    client = await get_default_client()
    return await client.publish_js(stream=JetStreamConstants.STREAM_NAME, subject=subject, payload=envelope.to_dict())
