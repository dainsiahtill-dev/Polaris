"""Authoritative ContextOS projection manifest for one stored provider request."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from polaris.cells.roles.runtime.internal.engineering_file_cards import card_from_observation
from polaris.cells.roles.runtime.internal.engineering_memory_cards import FILE_FACTS_HEADER, build_memory_cards
from polaris.cells.roles.runtime.internal.engineering_session import EngineeringSessionStore, existing_journal


def _text(value: object, limit: int = 180) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:limit]


def _tokens(value: object) -> int:
    return max(1, (len(value) + 3) // 4) if isinstance(value, str) and value else 0


def _ref(event: Mapping[str, Any], card: Mapping[str, Any] | None, command: Mapping[str, Any] | None) -> str | None:
    if command is not None:
        reference = command.get("content_ref")
        if isinstance(reference, str):
            return reference
    if card is not None:
        reference = card.get("content_ref")
        if isinstance(reference, str):
            return reference
    payload = event["payload"]
    for key in ("call_id", "context_snapshot_ref", "provider_request_id"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _command_card(event: Mapping[str, Any]) -> dict[str, Any] | None:
    if event["kind"] != "tool_observed" or event["payload"].get("tool") != "execute_command":
        return None
    try:
        payload = json.loads(str(event["payload"].get("content") or "{}"))
    except json.JSONDecodeError:
        return None
    card = payload.get("command_card") if isinstance(payload, dict) else None
    return card if isinstance(card, dict) and card.get("schema_version") == "engineering.command_card.v1" else None


def _file_card(event: Mapping[str, Any]) -> dict[str, Any] | None:
    if event["kind"] != "tool_observed" or event["payload"].get("tool") != "read_file":
        return None
    return card_from_observation(event["payload"].get("content", ""))


def _kind(event: Mapping[str, Any], card: Mapping[str, Any] | None, command: Mapping[str, Any] | None) -> str:
    if card is not None:
        return "file_card"
    if command is not None:
        return "command_card"
    kind = event["kind"]
    if kind == "tool_started":
        return "tool_call"
    if kind == "tool_observed":
        return "tool_log"
    if kind == "verification_completed":
        return "verification"
    if kind in {"run_updated", "request_prepared", "turn_started"}:
        return "run_card"
    if kind == "tool_output_capture_completed":
        return "artifact"
    return "message"


def _title(event: Mapping[str, Any], card: Mapping[str, Any] | None, command: Mapping[str, Any] | None) -> str:
    if command is not None:
        return str(command.get("command") or "execute_command")[:100]
    if card is not None:
        path = card.get("path")
        return path if isinstance(path, str) else ""
    payload = event["payload"]
    tool = payload.get("tool")
    if isinstance(tool, str) and tool:
        return tool
    if event["kind"] == "run_updated":
        return "RunCard / run_updated"
    if event["kind"] == "request_prepared":
        return "RunCard / provider request"
    if event["kind"] == "turn_started":
        return "RunCard / turn"
    return str(event["kind"])


def _summary(event: Mapping[str, Any], card: Mapping[str, Any] | None, command: Mapping[str, Any] | None) -> str:
    if command is not None:
        return f"{command.get('summary', '')} · exit={command.get('exit_code')}"
    if card is not None:
        return f"{card.get('summary', '')} · stale={card.get('stale', False)}"
    payload = event["payload"]
    if event["kind"] == "run_updated":
        return f"rev={payload.get('workspace_revision', '—')} · {payload.get('verification', 'unknown')} · {payload.get('status', '')}"
    if event["kind"] == "request_prepared":
        request = payload.get("request") or {}
        if not isinstance(request, dict):
            request = {}
        context = request.get("context") or {}
        if not isinstance(context, dict):
            context = {}
        return f"phase={context.get('phase', 'unknown')} · {payload.get('evidence_kind', '')}"
    if event["kind"] == "verification_completed":
        return f"{payload.get('verification', 'unknown')} · {_text(payload.get('feedback'), 90)}"
    return _text(payload.get("content") or payload.get("feedback") or payload.get("error") or payload.get("message"))


def _request_index(messages: Sequence[str], ref: str | None) -> int | None:
    if not ref:
        return None
    for index, message in enumerate(messages):
        if ref in message:
            return index
    return None


def query_projection_manifest(workspace: Path, reference: str, snapshot: Mapping[str, Any]) -> dict[str, Any] | None:
    """Read one capture and its historical input watermark in a single read transaction."""
    call_id = snapshot.get("call_id")
    if not isinstance(call_id, str) or not call_id:
        return None
    root = workspace.resolve(strict=True)
    database = root / ".polaris" / "runtime" / "engineering" / "sessions.sqlite3"
    try:
        with existing_journal(root, database) as (connection, _identities):
            matches = connection.execute(
                "SELECT DISTINCT r.session_id, r.workspace, r.instruction, e.role, "
                "json_extract(e.payload,'$.turn_seq') AS turn_seq FROM events e JOIN runs r USING(session_id) "
                "WHERE e.kind='llm_request_observed' AND r.engine_version='engineering_v2' AND r.workspace=? "
                "AND json_extract(e.payload,'$.context_snapshot_ref')=? AND json_extract(e.payload,'$.call_id')=? "
                "AND json_extract(e.payload,'$.snapshot_status')='available' LIMIT 2",
                (str(root), reference, call_id),
            ).fetchall()
            if len(matches) != 1:
                return None
            run = dict(matches[0])
            session, turn = run["session_id"], run["turn_seq"]
            if EngineeringSessionStore._context_request_call_id(connection, session, run["role"], turn) != call_id:
                return None
            prepared = connection.execute(
                "SELECT seq, json_extract(payload,'$.context_input_seq') AS cutoff FROM events "
                "WHERE session_id=? AND kind='request_prepared' AND role=? AND seq>? "
                "AND json_extract(payload,'$.turn_seq')=? ORDER BY seq LIMIT 1",
                (session, run["role"], turn, turn),
            ).fetchone()
            if prepared is None:
                return None
            # Old captures lack a precise input watermark. Only the physical
            # messages can establish what was present in such a request.
            cutoff = prepared["cutoff"]
            if cutoff is None:
                cutoff = turn - 1
            if type(cutoff) is not int or cutoff < 0 or cutoff >= prepared["seq"]:
                return None
            events = [
                {**dict(row), "payload": json.loads(row["payload"])}
                for row in connection.execute(
                    "SELECT seq, kind, role, payload FROM events WHERE session_id=? AND seq<=? ORDER BY seq",
                    (session, cutoff),
                )
            ]
    except FileNotFoundError:
        return None
    state: Mapping[str, Any] = next(
        (event["payload"] for event in reversed(events) if event["kind"] == "run_updated"), {}
    )
    run.update(workspace_revision=state.get("workspace_revision"), verification=state.get("verification", "unknown"))
    result = build_projection_manifest(run, events, snapshot, context_snapshot_ref=reference)
    result["journal_input_seq"] = cutoff
    result["journal_input_scope"] = "captured" if prepared["cutoff"] is not None else "legacy_lower_bound"
    return result



_REQUIRED_TOOL = re.compile(r"(?m)^Required tool: ([A-Za-z_][A-Za-z0-9_.-]{0,64})$")
_CURRENT_CANDIDATE = re.compile(r"Current candidate: (\S+)")


def _message_rows(body: Mapping[str, Any]) -> list[tuple[int, str, str]]:
    messages = body.get("messages")
    if not isinstance(messages, list):
        return []
    rows: list[tuple[int, str, str]] = []
    for index, message in enumerate(messages):
        if not isinstance(message, Mapping):
            continue
        content = message.get("content")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = "\n".join(
                part.get("text", "")
                for part in content
                if isinstance(part, Mapping) and isinstance(part.get("text"), str)
            )
        else:
            text = ""
        rows.append((index, str(message.get("role") or ""), text))
    return rows


def _physical_tool_names(body: Mapping[str, Any]) -> set[str]:
    tools = body.get("tools")
    if not isinstance(tools, list):
        return set()
    names: set[str] = set()
    for item in tools:
        if not isinstance(item, Mapping):
            continue
        function = item.get("function")
        if isinstance(function, Mapping) and isinstance(function.get("name"), str):
            names.add(function["name"])
        elif isinstance(item.get("name"), str):
            names.add(item["name"])
    return names


def prior_conclusions_from_events(events: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    """Host-stamped conclusions only. Generic verification detail is not a conclusion."""
    found: list[dict[str, str]] = []
    for event in events:
        if event.get("kind") != "verification_completed":
            continue
        payload = event.get("payload")
        binding = payload.get("input_binding") if isinstance(payload, Mapping) else None
        seq = event.get("seq")
        if not isinstance(binding, Mapping) or not isinstance(seq, int):
            continue
        version = binding.get("candidate_version")
        conclusion = binding.get("conclusion")
        if (
            isinstance(version, str)
            and version
            and isinstance(conclusion, str)
            and len(conclusion) >= 12
            and "\n" not in conclusion
            and "\r" not in conclusion
        ):
            found.append({"source_ref": f"event:{seq}", "old_candidate": version, "conclusion": conclusion})
    return found


def locate_physical_request_gaps(
    body: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]] = (),
    *,
    instruction: str = "",
    summary: str | None = None,
    prior_conclusions: Sequence[Mapping[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Point at a prompt-required tool missing from the final request, or a summary reusing an old conclusion."""
    rows = _message_rows(body)
    present = _physical_tool_names(body)
    gaps: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    def add_missing(tool: str, source_ref: str) -> None:
        key = ("required_tool_missing", tool, source_ref)
        if tool in present or key in seen:
            return
        seen.add(key)
        gaps.append(
            {
                "kind": "required_tool_missing",
                "tool": tool,
                "source_ref": source_ref,
                "request_location": "tools",
            }
        )

    for index, role, text in rows:
        if role not in {"system", "developer"}:
            continue
        for tool in _REQUIRED_TOOL.findall(text):
            add_missing(tool, f"message:{index}")
    for tool in _REQUIRED_TOOL.findall(instruction):
        add_missing(tool, "instruction")

    user_text = "\n".join(text for _index, role, text in rows if role == "user")
    current = _CURRENT_CANDIDATE.search(user_text)
    current_candidate = current.group(1) if current else ""
    if summary is None:
        summaries = [(index, text) for index, role, text in rows if role == "assistant" and text]
    else:
        summaries = [(-1, summary)]
    conclusions = list(prior_conclusions or ()) + prior_conclusions_from_events(events)
    for item in conclusions:
        conclusion = item.get("conclusion")
        old = item.get("old_candidate")
        source_ref = item.get("source_ref")
        if not isinstance(conclusion, str) or not isinstance(old, str) or not isinstance(source_ref, str):
            continue
        if conclusion in user_text and (not current_candidate or current_candidate == old):
            continue
        for index, text in summaries:
            if conclusion not in text:
                continue
            key = ("stale_conclusion", source_ref, str(index))
            if key in seen:
                continue
            seen.add(key)
            gaps.append(
                {
                    "kind": "stale_conclusion",
                    "old_candidate": old,
                    "current_candidate": current_candidate or None,
                    "source_ref": source_ref,
                    "request_location": "summary" if index < 0 else f"message:{index}",
                }
            )
            break
    return gaps


def build_projection_manifest(
    run: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
    snapshot: Mapping[str, Any],
    *,
    context_snapshot_ref: str | None = None,
) -> dict[str, Any]:
    """Derive fold provenance from journal facts and the actual request snapshot."""

    provider = snapshot.get("provider_request")
    physical = provider.get("final_physical_request") if isinstance(provider, Mapping) else None
    body = physical.get("body") if isinstance(physical, Mapping) else None
    raw_messages = (
        body.get("messages") if isinstance(body, Mapping) and "messages" in body else snapshot.get("messages")
    )
    messages: list[Mapping[str, Any]] = (
        [message for message in raw_messages if isinstance(message, Mapping)] if isinstance(raw_messages, list) else []
    )
    message_texts = [json.dumps(message, ensure_ascii=False) for message in messages]
    current_revision = run.get("workspace_revision")
    current_ref = context_snapshot_ref or next(
        (
            event["payload"].get("context_snapshot_ref")
            for event in events
            if event["kind"] == "llm_request_observed" and event["payload"].get("call_id") == snapshot.get("call_id")
        ),
        None,
    )
    file_cards = {event["seq"]: card for event in events if (card := _file_card(event)) is not None}
    latest_by_path = {card["path"]: (seq, card) for seq, card in file_cards.items() if not card.get("recovered_from")}
    nodes: list[dict[str, Any]] = []
    evidence_recoveries = 0
    for event in events:
        kind = event["kind"]
        if kind == "llm_request_observed":
            continue
        payload = event["payload"]
        card = file_cards.get(event["seq"])
        command = _command_card(event)
        if (
            kind == "tool_observed"
            and payload.get("ok") is True
            and not (payload.get("interrupted") or payload.get("timed_out"))
            and (payload.get("tool") == "read_command_result" or (card and card.get("recovered_from")))
        ):
            evidence_recoveries += 1
        ref = _ref(event, card, command)
        index = _request_index(message_texts, ref)
        reason_code = "CURRENT_REQUEST"
        if index is not None:
            state, reason, projection_ref = "ACTIVE", "当前最终请求仍包含该节点或证据引用", f"request:{index}"
            projected = _tokens(payload.get("content") or payload.get("feedback") or payload.get("message"))
        elif kind == "run_updated":
            if payload.get("workspace_revision") == current_revision:
                state, reason, projection_ref = (
                    "FOLDED",
                    "已折叠为当前 WorkingState / RunCard 状态投影",
                    f"working-state:{current_revision}",
                )
                reason_code = "CHECKPOINT_REPLACEMENT"
                projected = 24
            else:
                state, reason, projection_ref = (
                    "EVICTED",
                    "该历史 RunCard 已被后续 revision 取代",
                    f"journal:{run['session_id']}:{event['seq']}",
                )
                projected = 0
        elif kind == "request_prepared":
            state, reason, projection_ref = (
                "REFERENCE",
                "该轮请求已退出当前窗口，快照引用仍保留",
                f"journal:{run['session_id']}:{event['seq']}",
            )
            projected = 8
        elif kind in {"tool_observed", "verification_completed", "tool_output_capture_completed"}:
            state, reason, projection_ref = (
                "REFERENCE",
                "原始观察已退出当前请求，但 observation / artifact 引用仍保留",
                f"journal:{run['session_id']}:{event['seq']}",
            )
            projected = 8
        else:
            content = payload.get("content") or payload.get("message")
            if isinstance(content, str) and content and any(content[:160] in message for message in message_texts):
                state, reason, projection_ref = "ACTIVE", "节点正文仍存在于当前请求", "request:text"
                projected = _tokens(content)
            else:
                state, reason, projection_ref = (
                    "EVICTED",
                    "该历史节点不在当前最终请求中",
                    f"journal:{run['session_id']}:{event['seq']}",
                )
                projected = 0
        node_pin = None
        if card is not None:
            path = str(card["path"])
            pin_reason = (
                "current_edit"
                if any(
                    event["kind"] == "tool_started"
                    and event["payload"].get("tool") in {"write_file", "edit_file"}
                    and event["payload"].get("arguments", {}).get("file") == path
                    for event in events[-12:]
                )
                else "acceptance_clause"
                if path in str(run.get("instruction") or "")
                else None
            )
            node_pin = pin_reason
            if state == "ACTIVE":
                projected = max(1, _tokens(str(card.get("content_preview") or "")))
            elif pin_reason:
                state = "FOLDED"
                reason = f"FileCard pinned by {pin_reason}; full source remains recoverable"
                reason_code = pin_reason
                projection_ref = str(card["content_ref"])
                projected = 24
            elif state == "REFERENCE":
                projection_ref = str(card["content_ref"])
                projected = 24
            latest_seq, latest_card = latest_by_path.get(path, (event["seq"], card))
            if state != "ACTIVE" and latest_seq > event["seq"]:
                state = "FOLDED"
                reason = "superseded by a newer FileCard for the same path"
                reason_code = "DUPLICATE_PAYLOAD"
                projection_ref = str(latest_card["content_ref"])
                projected = 24
        if state in {"REFERENCE", "EVICTED"}:
            reason_code = "INACTIVE_PAYLOAD"
        original_tokens = _tokens(payload.get("content") or payload.get("feedback") or payload.get("message"))
        if command is not None:
            original_tokens = max(
                1, (int(command.get("stdout_bytes", 0)) + int(command.get("stderr_bytes", 0)) + 3) // 4
            )
            if state == "ACTIVE":
                projected = max(
                    1,
                    _tokens(str(command.get("stdout_preview") or ""))
                    + _tokens(str(command.get("stderr_preview") or "")),
                )
            elif state == "REFERENCE":
                projection_ref = str(command["content_ref"])
                projected = 24
        original_tokens = max(1, (int(card["size_bytes"]) + 3) // 4) if card is not None else original_tokens
        nodes.append(
            {
                "id": f"event-{event['seq']}",
                "parent_id": None,
                "seq": event["seq"],
                "turn": payload.get("turn_seq") if isinstance(payload.get("turn_seq"), int) else None,
                "kind": _kind(event, card, command),
                "title": _title(event, card, command),
                "summary": _summary(event, card, command),
                "role": event["role"],
                "fold_state": state,
                "fold_reason": reason,
                "fold_reason_code": reason_code,
                "evidence_ref": ref,
                "projection_ref": projection_ref,
                "request_message_index": index,
                "phase": None,
                "pin_reason": node_pin,
                "superseded_by": projection_ref
                if card is not None and reason == "superseded by a newer FileCard for the same path"
                else None,
                "ok": payload.get("ok") if isinstance(payload.get("ok"), bool) else None,
                "original_tokens": original_tokens,
                "projected_tokens": projected,
            }
        )

    by_turn: dict[int, list[dict[str, Any]]] = defaultdict(list)
    preparations: dict[int, Mapping[str, Any]] = {}
    turns = []
    turn_seq = None
    node_by_seq = {node["seq"]: node for node in nodes}
    for event in events:
        if event["kind"] == "turn_started":
            turn_seq = event["seq"]
            turns.append(event)
        if turn_seq is not None:
            if event["seq"] in node_by_seq:
                by_turn[turn_seq].append(node_by_seq[event["seq"]])
            if event["kind"] == "request_prepared":
                preparations.setdefault(turn_seq, event)
    cards: list[dict[str, Any]] = []
    for turn in turns:
        children = by_turn[turn["seq"]]
        prepared = preparations.get(turn["seq"])
        phase = None
        if prepared:
            request = prepared["payload"].get("request") or {}
            if not isinstance(request, dict):
                request = {}
            context = request.get("context") or {}
            if not isinstance(context, dict):
                context = {}
            phase = str(context.get("phase") or "unknown")
        card = {
            "id": f"turn-{turn['seq']}",
            "seq": turn["seq"],
            "role": turn["role"],
            "phase": phase,
            "verification": run.get("verification"),
            "workspace_revision": current_revision,
            "child_ids": [node["id"] for node in children],
        }
        cards.append(card)
        for node in children:
            node["parent_id"] = card["id"]
            if phase and node["kind"] == "run_card":
                node["phase"] = phase

    for index, message in enumerate(messages):
        content = message.get("content") if isinstance(message.get("content"), str) else ""
        nodes.append(
            {
                "id": f"request-{index}",
                "parent_id": cards[-1]["id"] if cards else None,
                "seq": None,
                "turn": None,
                "kind": "request",
                "title": f"{message.get('role', 'message')} · 当前请求",
                "summary": _text(content, 150),
                "role": str(message.get("role") or "unknown"),
                "fold_state": "ACTIVE",
                "fold_reason": "该消息存在于当前最终请求快照",
                "evidence_ref": None,
                "projection_ref": f"request:{index}",
                "request_message_index": index,
                "phase": None,
                "ok": None,
                "original_tokens": _tokens(content),
                "projected_tokens": _tokens(content),
            }
        )
        if cards:
            cards[-1]["child_ids"].append(f"request-{index}")

    fold_counts = Counter(node["fold_state"] for node in nodes)
    kind_counts = Counter(node["kind"] for node in nodes)
    total_nodes = len(nodes)
    unknown_nodes = sum(1 for node in nodes if node["fold_state"] == "UNKNOWN")
    memory_cards = build_memory_cards(run, events)
    for memory in memory_cards:
        if memory["kind"] != "known_facts":
            continue
        count = None
        if isinstance(body, Mapping) and isinstance(body.get("messages", body.get("input")), list):
            from polaris.kernelone.llm.engine.evidence_sections import user_json_arrays

            visible = [entry for rows in user_json_arrays(body, FILE_FACTS_HEADER) for entry in rows]
            count = sum(entry in visible for entry in memory["entries"])
        memory["wire_entry_count"] = count
    original = sum(node["original_tokens"] for node in nodes)
    projected = sum(node["projected_tokens"] for node in nodes)
    physical_gaps = locate_physical_request_gaps(
        body if isinstance(body, Mapping) else {},
        events,
        instruction=str(run.get("instruction") or ""),
    )
    return {
        "schema_version": "context.projection_manifest.v1",
        "physical_gaps": physical_gaps,
        "context_snapshot_ref": current_ref,
        "workspace": run["workspace"],
        "run_id": run["session_id"],
        "call_id": snapshot.get("call_id"),
        "nodes": nodes,
        "run_cards": cards,
        "memory_cards": memory_cards,
        "summary": {
            "original_tokens": original,
            "projected_tokens": projected,
            "compression_ratio": (projected / original) if original else None,
            "fold_counts": dict(fold_counts),
            "kind_counts": dict(kind_counts),
            "run_card_count": len(cards),
            "context_health": {
                "fold_rate": (fold_counts.get("FOLDED", 0) / total_nodes) if total_nodes else None,
                "unknown_ratio": (unknown_nodes / total_nodes) if total_nodes else None,
                "evidence_recoveries": evidence_recoveries,
                "memory_card_count": len(memory_cards),
                "epoch_card_count": sum(1 for card in memory_cards if card.get("kind") == "epoch_card"),
                "verification_contract_count": sum(
                    1 for card in memory_cards if card.get("kind") == "verification_contract"
                ),
            },
            "scope": "Token values are approximate character/4 estimates; fold provenance is derived from the same journal and current snapshot, never inferred from node color.",
        },
    }
