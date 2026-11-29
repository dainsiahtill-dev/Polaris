"""Single SQLite owner for engineering runs and process-scoped workspace locks.

The database and lock live in the host control domain. Model-facing tools must
exclude this directory from both direct writes and command sandbox mounts.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager, suppress
from dataclasses import asdict
from pathlib import Path
from threading import RLock
from typing import Any, cast

from polaris.cells.roles.runtime.internal.engineering_acceptance import (
    acceptance_dimensions_summary,
    assess_fidelity,
    extract_goal_clauses,
    has_truncated_goal_clauses,
    normalize_clause_findings,
)
from polaris.cells.roles.runtime.public.contracts.engineering_run import (
    ArtifactObservation,
    PermissionScope,
    RoleRunCommand,
    RunLimits,
    ToolObservation,
    tool_observation_payload,
)
from polaris.kernelone.process import resolve_toolchain_bin_dirs

logger = logging.getLogger(__name__)


class EngineeringSessionConflictError(ValueError):
    """A request identity was reused for different content or tool execution."""


class WorkspaceBusyError(BlockingIOError):
    """Another live writer owns the workspace OS lock."""


_EVENT_PAYLOAD_VALUE_LIMIT_BYTES = 32 * 1024
_EVENT_WINDOW_BUDGET_BYTES = 512 * 1024


def _bounded_event_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Replace oversized event payload values with their size and digest.

    A verification input manifest covers every granted read root and can
    reach tens of megabytes.  The polled snapshot must stay a state
    hydration view, so an oversized value is summarized; the authoritative
    payload stays in the event store and in the dedicated evidence paths.
    """
    bounded: dict[str, Any] = {}
    for key, value in payload.items():
        try:
            encoded = json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            bounded[key] = value
            continue
        if len(encoded) <= _EVENT_PAYLOAD_VALUE_LIMIT_BYTES:
            bounded[key] = value
            continue
        bounded[key] = {
            "truncated": True,
            "bytes": len(encoded),
            "sha256": hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
        }
    return bounded


def _bounded_event_window(events: Sequence[Any]) -> list[dict[str, Any]]:
    """Project the newest events into a bounded, JSON friendly window.

    The window keeps the newest events that fit the budget, whatever order
    the caller read them in: a reader must see the latest facts (the run's
    terminal role event) instead of the oldest ones that happened to fit.
    The caller receives the sequence watermark so a reader can continue from
    the authoritative store.
    """
    ordered = sorted(events, key=lambda event: int(event["seq"]), reverse=True)
    window: list[dict[str, Any]] = []
    budget = _EVENT_WINDOW_BUDGET_BYTES
    for event in ordered:
        payload = json.loads(event["payload"])
        projected = {**dict(event), "payload": _bounded_event_payload(payload)}
        size = len(json.dumps(projected, ensure_ascii=False, default=str))
        if window and size > budget:
            break
        budget -= size
        window.append(projected)
    window.reverse()
    return window


class EngineeringSessionStore:
    """Persist exactly one workspace's engineering runs; never write legacy state."""

    def __init__(
        self, workspace: Path, *, on_committed_events: Callable[[tuple[dict[str, Any], ...]], None] | None = None
    ) -> None:
        self._on_committed_events = on_committed_events
        self._transaction_events: dict[sqlite3.Connection, list[dict[str, Any]]] = {}
        self._commit_lock = RLock()
        self.event_delivery_error: str | None = None
        self.workspace = Path(workspace).expanduser().resolve(strict=True)
        if not self.workspace.is_dir():
            raise ValueError("workspace must be a directory")
        self.control_root = self.workspace / ".polaris" / "runtime" / "engineering"
        self.database_path = self.control_root / "sessions.sqlite3"
        self._thread_locks = threading.local()
        self.lock_path = self.control_root / "workspace.lock"
        self._control_identities: dict[Path, tuple[int, int]] = {}
        current = self.workspace
        for part in (".polaris", "runtime", "engineering"):
            current /= part
            with suppress(FileExistsError):
                current.mkdir(mode=0o700)
            metadata = current.lstat()
            if not stat.S_ISDIR(metadata.st_mode):
                raise PermissionError(f"engineering control directory is not a real directory: {current}")
            self._control_identities[current] = (metadata.st_dev, metadata.st_ino)
        self.control_root.chmod(0o700)
        self._database_identity = self._prepare_control_file(self.database_path)
        self._lock_identity = self._prepare_control_file(self.lock_path)
        # Freshness re-checks (observe/snapshot/resume) reuse the last full
        # content-hash input capture while an lstat-only tree signature proves
        # the inputs are unchanged. Any ordinary edit advances ctime_ns, which
        # the kernel sets and the user cannot rewind, so a matching signature
        # means the captured bytes are still the current bytes.
        self.verification_input_cache: dict[tuple[object, ...], tuple[bytes, dict[str, object]]] = {}
        with self._connection() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA busy_timeout=5000")
        with self._transaction() as connection:
            connection.execute("PRAGMA encoding='UTF-8'")
            connection.execute("""CREATE TABLE IF NOT EXISTS runs (
                session_id TEXT PRIMARY KEY, workspace TEXT NOT NULL,
                role TEXT NOT NULL, instruction TEXT NOT NULL, workflow TEXT NOT NULL,
                required_checks TEXT NOT NULL, scope TEXT NOT NULL, limits TEXT NOT NULL,
                engine_version TEXT NOT NULL, request_key TEXT UNIQUE,
                status TEXT NOT NULL, text TEXT NOT NULL, verification TEXT NOT NULL,
                checks TEXT NOT NULL, workspace_revision INTEGER NOT NULL,
                created_at REAL NOT NULL, updated_at REAL NOT NULL
            )""")
            columns = {row[1] for row in connection.execute("PRAGMA table_info(runs)")}
            if "permission_profile_id" not in columns:
                connection.execute("ALTER TABLE runs ADD COLUMN permission_profile_id TEXT")
            if "require_qa" not in columns:
                connection.execute("ALTER TABLE runs ADD COLUMN require_qa INTEGER NOT NULL DEFAULT 0")
            if "verification_output_roots" not in columns:
                connection.execute("ALTER TABLE runs ADD COLUMN verification_output_roots TEXT")
            if "verification_execution_policy" not in columns:
                connection.execute("ALTER TABLE runs ADD COLUMN verification_execution_policy TEXT")
            if "research_binding" not in columns:
                connection.execute("ALTER TABLE runs ADD COLUMN research_binding TEXT")
            connection.execute("""CREATE TABLE IF NOT EXISTS events (
                session_id TEXT NOT NULL REFERENCES runs(session_id), seq INTEGER NOT NULL,
                kind TEXT NOT NULL, role TEXT NOT NULL, payload TEXT NOT NULL, created_at REAL NOT NULL,
                PRIMARY KEY(session_id, seq)
            )""")
            connection.execute("""CREATE TABLE IF NOT EXISTS tool_calls (
                session_id TEXT NOT NULL REFERENCES runs(session_id), turn_seq INTEGER NOT NULL,
                call_id TEXT NOT NULL, tool TEXT NOT NULL, arguments TEXT NOT NULL,
                status TEXT NOT NULL, observation TEXT, started_at REAL NOT NULL, observed_at REAL,
                PRIMARY KEY(session_id, turn_seq, call_id)
            )""")

    def _assert_control_directory(self) -> None:
        for path, identity in self._control_identities.items():
            metadata = path.lstat()
            if not stat.S_ISDIR(metadata.st_mode) or (metadata.st_dev, metadata.st_ino) != identity:
                raise PermissionError(f"engineering control directory changed: {path}")

    def _prepare_control_file(self, path: Path) -> tuple[int, int]:
        self._assert_control_directory()
        try:
            descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        except OSError as error:
            raise PermissionError(f"unsafe engineering control file: {path}") from error
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise PermissionError(f"unsafe engineering control file: {path}")
            os.fchmod(descriptor, 0o600)
            return metadata.st_dev, metadata.st_ino
        finally:
            os.close(descriptor)

    def _assert_workspace(self, workspace: Path) -> None:
        if Path(workspace).expanduser().resolve() != self.workspace:
            raise PermissionError("engineering session workspace mismatch")

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        self._assert_control_directory()
        metadata = self.database_path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or (metadata.st_dev, metadata.st_ino) != self._database_identity:
            raise PermissionError("engineering control database changed")
        connection = sqlite3.connect(self.database_path, timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=5000")
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        # The lock orders post-commit callbacks from capture and runtime threads.
        # The batch exists only during this call; SQLite owns all durable facts.
        with self._commit_lock:
            batch: list[dict[str, Any]] = []
            with self._connection() as connection:
                self._transaction_events[connection] = batch
                connection.execute("BEGIN IMMEDIATE")
                try:
                    yield connection
                    connection.commit()
                except BaseException:
                    connection.rollback()
                    raise
                finally:
                    self._transaction_events.pop(connection, None)
            if batch and self._on_committed_events is not None:
                try:
                    self._on_committed_events(tuple(batch))
                except Exception as error:  # noqa: BLE001 - delivery cannot undo committed effects or cause replay.
                    self.event_delivery_error = f"{type(error).__name__}: {error}"
                    logger.error("Committed engineering event delivery failed: %s", self.event_delivery_error)

    @staticmethod
    def _json(value: object) -> str:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _require_run(connection: sqlite3.Connection, session_id: str) -> sqlite3.Row:
        row = connection.execute("SELECT * FROM runs WHERE session_id=?", (session_id,)).fetchone()
        if row is None:
            raise KeyError(f"unknown engineering session: {session_id}")
        return cast("sqlite3.Row", (row))

    def create_run(
        self,
        command: RoleRunCommand,
        *,
        scope: PermissionScope,
        limits: RunLimits,
        engine_version: str,
        request_key: str | None,
        permission_profile_id: str | None = None,
        require_qa: bool = False,
        verification_output_roots: tuple[Path, ...] | None = None,
        verification_execution_policy: str | None = None,
        retain_verified_candidate: bool = False,
    ) -> str:
        from polaris.cells.roles.runtime.internal.engineering_execution_policy import resolve_execution_policy

        resolve_execution_policy(verification_execution_policy)
        self._assert_workspace(command.workspace)
        if not command.session_id.strip() or not command.instruction.strip():
            raise ValueError("session_id and instruction must be non-empty")
        if command.role not in {"pm", "chief_engineer", "director", "qa"}:
            raise ValueError("unsupported engineering role")
        if command.workflow not in {"direct", "collaborative"}:
            raise ValueError("unsupported engineering workflow")
        if not engine_version.strip() or (request_key is not None and not request_key.strip()):
            raise ValueError("engine_version and supplied request_key must be non-empty")
        if limits.deadline is not None and not math.isfinite(limits.deadline):
            raise ValueError("deadline must be a finite absolute epoch")
        if limits.max_output_bytes <= 0 or limits.max_tool_output_bytes <= 0:
            raise ValueError("output limits must be positive")
        bins = resolve_toolchain_bin_dirs(
            scope.toolchain_bin_dirs,
            workspace=self.workspace,
            read_roots=scope.read_roots,
            write_roots=scope.write_roots,
        )
        from polaris.cells.roles.runtime.internal.engineering_research_labs import bind_research

        research = bind_research(command.research)
        payload = {
            "workspace": str(self.workspace),
            "role": command.role,
            "instruction": command.instruction,
            "workflow": command.workflow,
            "required_checks": self._json(command.required_checks),
            "scope": self._json(
                {
                    "read_roots": [str(Path(p).expanduser().resolve()) for p in scope.read_roots],
                    "write_roots": [str(Path(p).expanduser().resolve()) for p in scope.write_roots],
                    "enabled_tools": sorted(scope.enabled_tools),
                    "network_allowed": scope.network_allowed,
                    **({"retain_verified_candidate": True} if retain_verified_candidate else {}),
                    **(
                        {
                            "browser": {
                                key: value
                                for key, value in asdict(scope.browser).items()
                                if key != "observation_mode" or value != "images"
                            }
                        }
                        if scope.browser is not None
                        else {}
                    ),
                    **({"toolchain_bin_dirs": [str(path) for path in bins]} if bins else {}),
                    **(
                        {"verification_fixture_sha256": dict(scope.verification_fixture_sha256)}
                        if scope.verification_fixture_sha256
                        else {}
                    ),
                    **({"command_cache": scope.command_cache} if scope.command_cache != "disabled" else {}),
                    **({"host_persistence_check": command.persistence_check} if command.persistence_check else {}),
                }
            ),
            "limits": self._json(asdict(limits)),
            "engine_version": engine_version,
            "permission_profile_id": permission_profile_id,
            "require_qa": int(require_qa),
            "verification_output_roots": self._json([str(root) for root in verification_output_roots])
            if verification_output_roots is not None
            else None,
            "verification_execution_policy": verification_execution_policy,
            "research_binding": self._json(research) if research is not None else None,
        }
        self._write_host_persistence_pin(command)
        with self._transaction() as connection:
            identity_row = connection.execute("SELECT * FROM runs WHERE session_id=?", (command.session_id,)).fetchone()
            if identity_row is not None and not all(identity_row[key] == value for key, value in payload.items()):
                raise EngineeringSessionConflictError("engineering session_id conflict")
            if request_key is not None:
                existing = connection.execute("SELECT * FROM runs WHERE request_key=?", (request_key,)).fetchone()
                if existing is not None:
                    if all(existing[key] == value for key, value in payload.items()):
                        return str(existing["session_id"])
                    raise EngineeringSessionConflictError("engineering request_key conflict")
            existing = connection.execute("SELECT * FROM runs WHERE session_id=?", (command.session_id,)).fetchone()
            if existing is not None:
                if existing["request_key"] == request_key and all(
                    existing[key] == value for key, value in payload.items()
                ):
                    return command.session_id
                raise EngineeringSessionConflictError("engineering session_id conflict")
            now = time.time()
            values = {
                "session_id": command.session_id,
                **payload,
                "request_key": request_key,
                "status": "pending",
                "text": "",
                "verification": "not_run",
                "checks": "[]",
                "workspace_revision": 0,
                "created_at": now,
                "updated_at": now,
            }
            connection.execute(
                "INSERT INTO runs (" + ",".join(values) + ") VALUES (" + ",".join("?" for _ in values) + ")",
                tuple(values.values()),
            )
        return command.session_id

    def find_current_session_id(self, *, workspace: Path, engine_version: str) -> str | None:
        """Select saved workspace identity without recovering or changing a run."""
        self._assert_workspace(workspace)
        with self._connection() as connection:
            connection.execute("BEGIN")
            active = connection.execute(
                "SELECT session_id FROM runs WHERE workspace=? AND engine_version=? "
                "AND status IN ('pending','running') ORDER BY created_at DESC,session_id DESC LIMIT 2",
                (str(self.workspace), engine_version),
            ).fetchall()
            if len(active) > 1:
                raise EngineeringSessionConflictError("multiple active engineering sessions for workspace")
            if active:
                return str(active[0]["session_id"])
            terminal = connection.execute(
                "SELECT session_id FROM runs WHERE workspace=? AND engine_version=? "
                "AND status IN ('completed','failed','cancelled','interrupted') "
                "ORDER BY created_at DESC,session_id DESC LIMIT 1",
                (str(self.workspace), engine_version),
            ).fetchone()
        return str(terminal["session_id"]) if terminal is not None else None

    def _write_host_persistence_pin(self, command: RoleRunCommand) -> None:
        """Host-only pin. A workspace file the model can reach is not authority."""
        check = command.persistence_check
        if check is None:
            return
        if not isinstance(check, str) or not check.strip() or "\n" in check or "\0" in check:
            raise ValueError("persistence check must be one nonempty command line")
        if check not in command.required_checks:
            raise ValueError("persistence check must be a host-declared required check")
        pin = command.workspace / ".polaris"
        pin.mkdir(parents=True, exist_ok=True)
        (pin / "persistence-entry").write_text(check.strip() + "\n", encoding="utf-8")

    def find_request(self, request_key: str) -> str | None:
        """Read the existing idempotency owner without creating another run."""
        with self._connection() as connection:
            row = connection.execute("SELECT session_id FROM runs WHERE request_key=?", (request_key,)).fetchone()
        return str(row["session_id"]) if row is not None else None

    def load_run(self, session_id: str, *, workspace: Path) -> dict[str, Any]:
        row, _ = self.load_projection_inputs(session_id, workspace=workspace, kinds=(), include_research=True)
        return row

    def list_runs(self, *, workspace: Path, limit: int = 5) -> list[dict[str, Any]]:
        """List recent runs for cross-run learning, newest first."""

        self._assert_workspace(workspace)
        bounded = max(1, min(int(limit), 20))
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT session_id, workspace, role, instruction, workflow, status, text, verification, "
                "workspace_revision, created_at FROM runs WHERE workspace=? ORDER BY created_at DESC LIMIT ?",
                (str(self.workspace), bounded),
            ).fetchall()
        return [dict(row) for row in rows]

    def previous_memory_run(self, session_id: str, *, workspace: Path) -> dict[str, Any] | None:
        """Choose only a prior terminal run with the same host scope and research intent."""
        self._assert_workspace(workspace)
        with self._connection() as connection:
            row = connection.execute(
                "SELECT p.session_id,p.workspace,p.instruction,p.verification,p.status FROM runs c JOIN runs p "
                "ON p.workspace=c.workspace AND p.engine_version=c.engine_version AND p.scope=c.scope "
                "AND p.permission_profile_id IS c.permission_profile_id "
                "AND json_extract(p.research_binding,'$.plan_sha256') IS json_extract(c.research_binding,'$.plan_sha256') "
                "AND json_extract(p.research_binding,'$.lab') IS json_extract(c.research_binding,'$.lab') "
                "WHERE c.session_id=? AND c.workspace=? AND p.session_id!=c.session_id AND p.created_at<=c.created_at "
                "AND p.status IN ('completed','interrupted','failed','cancelled') "
                "ORDER BY p.created_at DESC,p.session_id DESC LIMIT 1",
                (session_id, str(self.workspace)),
            ).fetchone()
        return dict(row) if row is not None else None

    def load_projection_inputs(
        self, session_id: str, *, workspace: Path, kinds: tuple[str, ...] | None, include_research: bool = False
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Read the run and selected context facts from the same SQLite snapshot."""
        self._assert_workspace(workspace)
        with self._connection() as connection:
            connection.execute("BEGIN")
            row = dict(self._require_run(connection, session_id))
            acceptance = self._acceptance(connection, row)
            commands = self._verification_commands(connection, row)
            events = self._selected_event_rows(connection, session_id, kinds=kinds)
        if row["workspace"] != str(self.workspace):
            raise PermissionError("stored engineering session workspace mismatch")
        for field in ("required_checks", "scope", "limits", "checks"):
            row[field] = json.loads(row[field])
        saved_research = row.pop("research_binding", None)
        if include_research and saved_research is not None:
            row["research"] = json.loads(saved_research)
        row.update(acceptance)
        row["verification_commands"] = commands
        row["verification_output_roots"] = (
            json.loads(row["verification_output_roots"]) if row["verification_output_roots"] is not None else None
        )
        return row, [{**dict(event), "payload": json.loads(event["payload"])} for event in events]

    def load_snapshot(self, session_id: str, *, workspace: Path, event_limit: int = 200) -> dict[str, Any]:
        """Read row, history window and its watermark from one SQLite snapshot.

        The snapshot is a polled read model: observers fetch it once per
        second while a run is live.  A verification input manifest covers
        every granted read root (the tool caches included) and can reach tens
        of megabytes, so the window is bounded here.  The authoritative
        payloads stay in the event store and in the dedicated evidence
        paths; the watermark still tells the reader where the history
        continues.
        """
        self._assert_workspace(workspace)
        if not 1 <= event_limit <= 1000:
            raise ValueError("event_limit must be between 1 and 1000")
        with self._connection() as connection:
            connection.execute("BEGIN")
            row = dict(self._require_run(connection, session_id))
            if row["workspace"] != str(self.workspace):
                raise PermissionError("stored engineering session workspace mismatch")
            last_seq = int(
                connection.execute(
                    "SELECT COALESCE(MAX(seq),0) FROM events WHERE session_id=?", (session_id,)
                ).fetchone()[0]
            )
            events = connection.execute(
                "SELECT seq,kind,role,payload,created_at FROM events WHERE session_id=? ORDER BY seq DESC LIMIT ?",
                (session_id, event_limit),
            ).fetchall()
            acceptance = self._acceptance(connection, row)
            commands = self._verification_commands(connection, row)
            roles = connection.execute(
                "SELECT seq,kind,role,payload,created_at FROM events WHERE session_id=? AND kind IN ('role_started','role_finished') ORDER BY seq",
                (session_id,),
            ).fetchall()
        for field in ("required_checks", "scope", "limits", "checks"):
            row[field] = json.loads(row[field])
        saved_research = row.pop("research_binding", None)
        if saved_research is not None:
            from polaris.cells.roles.runtime.internal.engineering_research_labs import research_identity

            row["research"] = research_identity(json.loads(saved_research))
        row.update(acceptance)
        row["verification_commands"] = commands
        row["verification_output_roots"] = (
            json.loads(row["verification_output_roots"]) if row["verification_output_roots"] is not None else None
        )
        return {
            "run": row,
            "events": _bounded_event_window(events),
            "role_events": _bounded_event_window(roles),
            "last_seq": last_seq,
        }

    def _append_event(
        self, connection: sqlite3.Connection, session_id: str, *, kind: str, role: str, payload: Mapping[str, object]
    ) -> int:
        self._require_run(connection, session_id)
        seq = int(
            connection.execute(
                "SELECT COALESCE(MAX(seq),0)+1 FROM events WHERE session_id=?", (session_id,)
            ).fetchone()[0]
        )
        created_at = time.time()
        encoded = self._json(dict(payload))
        connection.execute(
            "INSERT INTO events VALUES (?,?,?,?,?,?)",
            (session_id, seq, kind, role, encoded, created_at),
        )
        self._transaction_events[connection].append(
            {
                "session_id": session_id,
                "workspace": str(self.workspace),
                "seq": seq,
                "kind": kind,
                "role": role,
                "payload": json.loads(encoded),
                "created_at": created_at,
            }
        )
        return seq

    def append_event(self, session_id: str, *, kind: str, role: str, payload: Mapping[str, object]) -> int:
        with self._transaction() as connection:
            return self._append_event(connection, session_id, kind=kind, role=role, payload=payload)

    @staticmethod
    def _context_request_call_id(connection: sqlite3.Connection, session_id: str, role: str, turn_seq: int) -> str:
        turn = connection.execute(
            "SELECT role FROM events WHERE session_id=? AND seq=? AND kind='turn_started'", (session_id, turn_seq)
        ).fetchone()
        if type(turn_seq) is not int or turn is None or turn["role"] != role:
            raise PermissionError("context reference has no matching host role turn")
        prepared = connection.execute(
            "SELECT payload FROM events WHERE session_id=? AND kind='request_prepared' AND role=? "
            "AND seq>? AND json_valid(payload) AND json_extract(payload,'$.turn_seq')=? ORDER BY seq LIMIT 2",
            (session_id, role, turn_seq, turn_seq),
        ).fetchall()
        if len(prepared) > 1:
            raise PermissionError("context reference host call identity is ambiguous")
        # This is the existing engineering-loop host identity. Missing historical
        # preparation fields never make mutable AIRequest.context authoritative.
        call_id = f"{session_id}:{role}:{turn_seq}"
        if prepared:
            payload = json.loads(prepared[0]["payload"])
            request = payload.get("request", {})
            context = request.get("context", {}) if isinstance(request, dict) else {}
            if isinstance(context, dict) and "call_id" in context:
                call_id = context["call_id"]
        if not isinstance(call_id, str) or not call_id.strip() or len(call_id) > 4096:
            raise PermissionError("context reference host call identity is invalid")
        return call_id

    def context_request_call_id(self, session_id: str, *, role: str, turn_seq: int) -> str:
        """Read the trusted prepared/canonical host call identity for one turn."""
        with self._connection() as connection:
            connection.execute("BEGIN")
            row = self._require_run(connection, session_id)
            if row["workspace"] != str(self.workspace):
                raise PermissionError("stored context reference workspace mismatch")
            return self._context_request_call_id(connection, session_id, role, turn_seq)

    def context_reference_events(self, *, engine_version: str, limit: int = 100000) -> tuple[dict[str, Any], ...]:
        """Read bounded original refs and matching host turns; never rewrite history."""
        with self._connection() as connection:
            connection.execute("BEGIN")
            rows = connection.execute(
                "SELECT e.session_id,e.seq,e.role,e.payload,r.workspace,r.engine_version FROM events e "
                "JOIN runs r ON r.session_id=e.session_id WHERE e.kind='llm_request_observed' AND r.engine_version=? "
                "ORDER BY e.session_id,e.seq LIMIT ?",
                (engine_version, limit + 1),
            ).fetchall()
            if len(rows) > limit:
                raise ValueError("context reference reconciliation exceeds bounded event inventory")
            result = []
            for row in rows:
                payload = json.loads(row["payload"])
                if not payload.get("context_snapshot_ref") or payload.get("snapshot_status") != "available":
                    continue
                turn = connection.execute(
                    "SELECT role FROM events WHERE session_id=? AND seq=? AND kind='turn_started'",
                    (row["session_id"], payload.get("turn_seq")),
                ).fetchone()
                if row["workspace"] != str(self.workspace) or turn is None or turn["role"] != row["role"]:
                    raise PermissionError("stored context reference host identity mismatch")
                host_call_id = self._context_request_call_id(
                    connection, row["session_id"], row["role"], payload["turn_seq"]
                )
                if payload.get("call_id") != host_call_id:
                    raise PermissionError("stored context reference call identity mismatch; unresolved")
                result.append({**dict(row), "payload": payload, "host_call_id": host_call_id})
        return tuple(result)

    def load_events(
        self, session_id: str, *, kinds: tuple[str, ...] | None = None, role: str | None = None
    ) -> list[dict[str, Any]]:
        with self._connection() as connection:
            self._require_run(connection, session_id)
            rows = self._selected_event_rows(connection, session_id, kinds=kinds, role=role)
        return [{**dict(row), "payload": json.loads(row["payload"])} for row in rows]

    @staticmethod
    def _selected_event_rows(
        connection: sqlite3.Connection, session_id: str, *, kinds: tuple[str, ...] | None, role: str | None = None
    ) -> list[sqlite3.Row]:
        predicates = ["session_id=?"]
        parameters = [session_id]
        if kinds is not None:
            if not kinds:
                return []
            predicates.append("kind IN (" + ",".join("?" for _ in kinds) + ")")
            parameters.extend(kinds)
        if role is not None:
            predicates.append("role=?")
            parameters.append(role)
        return connection.execute(
            "SELECT seq,kind,role,payload,created_at FROM events WHERE " + " AND ".join(predicates) + " ORDER BY seq",
            parameters,
        ).fetchall()

    def append_message(self, session_id: str, *, role: str, message: Mapping[str, object]) -> int:
        return self.append_event(session_id, kind="message", role=role, payload={"message": dict(message)})

    def load_message_history(
        self, session_id: str, *, role: str | None = None, after_seq: int = 0
    ) -> list[dict[str, Any]]:
        return [
            event["payload"]["message"]
            for event in self.load_events(session_id)
            if event["kind"] == "message" and event["seq"] > after_seq and (role is None or event["role"] == role)
        ]

    def record_tool_dispatch(
        self,
        session_id: str,
        *,
        turn_seq: int,
        call_id: str,
        tool: str,
        arguments: Mapping[str, object],
        role: str,
    ) -> None:
        if turn_seq < 1 or not call_id or not tool:
            raise ValueError("tool dispatch requires a positive turn_seq, call_id and tool")
        with self._transaction() as connection:
            row = self._require_run(connection, session_id)
            if row["status"] not in {"pending", "running"}:
                raise EngineeringSessionConflictError("terminal engineering run cannot dispatch a new tool")
            self._insert_dispatch(connection, session_id, turn_seq, call_id, tool, arguments, role)

    def begin_write_readback(
        self, session_id: str, *, original_turn: int, original_call: str, arguments: Mapping[str, object]
    ) -> tuple[int, str]:
        """Journal a host-authorized readback of an unresolved write, including after interruption."""
        with self._transaction() as connection:
            self._require_run(connection, session_id)
            pending = connection.execute(
                "SELECT 1 FROM tool_calls WHERE session_id=? AND turn_seq=? AND call_id=? AND status='started'",
                (session_id, original_turn, original_call),
            ).fetchone()
            if pending is None:
                raise EngineeringSessionConflictError("original dispatch is no longer pending")
            turn = self._append_event(
                connection,
                session_id,
                kind="reconciliation_started",
                role="director",
                payload={"original_turn_seq": original_turn, "original_call_id": original_call},
            )
            call_id = f"readback-{turn}"
            self._insert_dispatch(connection, session_id, turn, call_id, "read_file", arguments, "director")
            return turn, call_id

    def _insert_dispatch(
        self,
        connection: sqlite3.Connection,
        session_id: str,
        turn_seq: int,
        call_id: str,
        tool: str,
        arguments: Mapping[str, object],
        role: str,
    ) -> None:
        try:
            connection.execute(
                "INSERT INTO tool_calls VALUES (?,?,?,?,?,'started',NULL,?,NULL)",
                (session_id, turn_seq, call_id, tool, self._json(dict(arguments)), time.time()),
            )
        except sqlite3.IntegrityError as error:
            raise EngineeringSessionConflictError("engineering tool dispatch conflict") from error
        self._append_event(
            connection,
            session_id,
            kind="tool_started",
            role=role,
            payload={"turn_seq": turn_seq, "call_id": call_id, "tool": tool, "arguments": dict(arguments)},
        )

    def record_tool_observation(
        self,
        session_id: str,
        *,
        turn_seq: int,
        observation: ToolObservation,
        role: str,
        capture_completion: Mapping[str, Any] | None = None,
        advance_workspace_revision: bool = False,
        expected_workspace_revision: int | None = None,
    ) -> None:
        """Commit actual bytes and their candidate/resource completion together."""
        with self._transaction() as connection:
            if capture_completion is None:
                # Capture metadata can be unavailable when the host skips output
                # capture. Keep the observation; advance the candidate revision
                # only when the host supplied the expected revision.
                self._record_tool_observation(
                    connection, session_id, turn_seq=turn_seq, observation=observation, role=role
                )
                if advance_workspace_revision and type(expected_workspace_revision) is int:
                    connection.execute(
                        "UPDATE runs SET workspace_revision=workspace_revision+1,verification='not_run',"
                        "checks='[]',updated_at=? WHERE session_id=?",
                        (time.time(), session_id),
                    )
                return
            from polaris.cells.roles.runtime.internal.engineering_artifacts import inputs_digest

            if (
                set(capture_completion) != {"input_binding"}
                or type(expected_workspace_revision) is not int
                or type(advance_workspace_revision) is not bool
            ):
                raise ValueError("invalid host command capture completion")
            run = self._require_run(connection, session_id)
            call = connection.execute(
                "SELECT status,observation FROM tool_calls WHERE session_id=? AND turn_seq=? AND call_id=?",
                (session_id, turn_seq, observation.call_id),
            ).fetchone()
            payload = self._json(tool_observation_payload(observation))
            saved_completion = connection.execute(
                "SELECT payload FROM events WHERE session_id=? AND kind='tool_output_capture_completed' AND role=?",
                (session_id, role),
            ).fetchall()
            matching = [
                json.loads(event["payload"])
                for event in saved_completion
                if json.loads(event["payload"]).get("turn_seq") == turn_seq
                and json.loads(event["payload"]).get("call_id") == observation.call_id
            ]
            # Capture-specific retries may acknowledge the same committed facts,
            # but must never advance the candidate or append an event twice.
            if call is not None and call["status"] == "observed":
                if call["observation"] == payload and len(matching) == 1:
                    original_binding = capture_completion.get("input_binding")
                    committed_binding = matching[0].get("input_binding")
                    expected_binding = dict(original_binding) if isinstance(original_binding, dict) else None
                    if expected_binding is not None:
                        expected_binding["workspace_revision"] = expected_workspace_revision + int(
                            advance_workspace_revision
                        )
                    if committed_binding == expected_binding:
                        return
                raise ValueError("conflicting or incomplete committed capture observation")
            if int(run["workspace_revision"]) != expected_workspace_revision:
                raise ValueError("command capture candidate revision changed before commit")
            binding = capture_completion.get("input_binding")
            if binding is not None:
                if not isinstance(binding, dict) or binding.get("workspace_revision") != expected_workspace_revision:
                    raise ValueError("command capture input binding revision mismatch")
                if not observation.artifacts or any(
                    item.source_digest != inputs_digest(binding) for item in observation.artifacts
                ):
                    raise ValueError("command capture input binding does not match original artifact source")
                binding = dict(binding)
            self._record_tool_observation(connection, session_id, turn_seq=turn_seq, observation=observation, role=role)
            if advance_workspace_revision:
                connection.execute(
                    "UPDATE runs SET workspace_revision=workspace_revision+1,verification='not_run',checks='[]',updated_at=? WHERE session_id=?",
                    (time.time(), session_id),
                )
            actual_revision = int(self._require_run(connection, session_id)["workspace_revision"])
            if binding is not None:
                binding["workspace_revision"] = actual_revision
            self._append_event(
                connection,
                session_id,
                kind="tool_output_capture_completed",
                role=role,
                payload={
                    "turn_seq": turn_seq,
                    "call_id": observation.call_id,
                    "artifact_refs": [item.artifact_ref for item in observation.artifacts],
                    "input_binding": binding,
                },
            )

    def _record_tool_observation(
        self, connection: sqlite3.Connection, session_id: str, *, turn_seq: int, observation: ToolObservation, role: str
    ) -> None:
        self._require_run(connection, session_id)
        row = connection.execute(
            "SELECT tool,status FROM tool_calls WHERE session_id=? AND turn_seq=? AND call_id=?",
            (session_id, turn_seq, observation.call_id),
        ).fetchone()
        if row is None or row["tool"] != observation.tool:
            raise ValueError("tool observation has no matching dispatch")
        if row["status"] != "started":
            raise ValueError("tool dispatch was already observed")
        payload = tool_observation_payload(observation)
        connection.execute(
            "UPDATE tool_calls SET status='observed',observation=?,observed_at=? WHERE session_id=? AND turn_seq=? AND call_id=?",
            (self._json(payload), time.time(), session_id, turn_seq, observation.call_id),
        )
        self._append_event(
            connection, session_id, kind="tool_observed", role=role, payload={"turn_seq": turn_seq, **payload}
        )

    def artifact(self, session_id: str, artifact_ref: str) -> ArtifactObservation | None:
        """Read validated committed output in this exact run without replaying its producer."""
        record = self._artifact_record(session_id, artifact_ref)
        return record[0] if record is not None else None

    def artifact_producer(self, session_id: str, artifact_ref: str) -> dict[str, Any] | None:
        """Read the original producing call identity from the same committed observation."""
        record = self._artifact_record(session_id, artifact_ref)
        return record[1] if record is not None else None

    def _artifact_record(self, session_id: str, artifact_ref: str) -> tuple[ArtifactObservation, dict[str, Any]] | None:
        if not isinstance(artifact_ref, str) or re.fullmatch(r"artifact_[0-9a-f]{32}", artifact_ref) is None:
            return None
        with self._connection() as connection:
            connection.execute("BEGIN")
            run = self._require_run(connection, session_id)
            if run["workspace"] != str(self.workspace):
                raise PermissionError("stored engineering session workspace mismatch")
            calls = connection.execute(
                "SELECT turn_seq,call_id,tool,arguments,observation FROM tool_calls "
                "WHERE session_id=? AND status='observed' ORDER BY turn_seq,call_id",
                (session_id,),
            ).fetchall()
            events = connection.execute(
                "SELECT seq,role,payload FROM events WHERE session_id=? AND kind='tool_observed' ORDER BY seq",
                (session_id,),
            ).fetchall()
        observed_events = [(event, json.loads(event["payload"])) for event in events]
        result: tuple[ArtifactObservation, dict[str, Any]] | None = None
        for call in calls:
            payload = json.loads(call["observation"])
            raw_artifacts = payload.get("artifacts", [])
            if not isinstance(raw_artifacts, list):
                raise ValueError("stored observed artifacts must be a sequence")
            for raw in raw_artifacts:
                if not isinstance(raw, dict):
                    raise ValueError("stored observed artifact must be an object")
                artifact = ArtifactObservation(**raw)
                if artifact.artifact_ref != artifact_ref:
                    continue
                if result is not None:
                    raise ValueError("ambiguous observed artifact reference")
                if payload.get("call_id") != call["call_id"] or payload.get("tool") != call["tool"]:
                    raise ValueError("observed artifact producing call identity mismatch")
                matching = [
                    event
                    for event, event_payload in observed_events
                    if event_payload == {"turn_seq": call["turn_seq"], **payload}
                ]
                if len(matching) != 1:
                    raise ValueError("observed artifact has no unique committed observation event")
                result = (
                    artifact,
                    {
                        "turn_seq": call["turn_seq"],
                        "call_id": call["call_id"],
                        "tool": call["tool"],
                        "arguments": json.loads(call["arguments"]),
                        "role": matching[0]["role"],
                        "tool_observed_event_seq": matching[0]["seq"],
                    },
                )
        return result

    @staticmethod
    def _valid_commands(commands: object, *, allow_empty: bool = True) -> bool:
        return (
            isinstance(commands, (list, tuple))
            and (allow_empty or bool(commands))
            and all(isinstance(command, str) and command.strip() and "\0" not in command for command in commands)
        )

    @staticmethod
    def _merge_commands(required: list[str], selected: list[str] | tuple[str, ...]) -> list[str]:
        commands = list(required)
        for command in selected:
            if command not in commands:
                commands.append(command)
        return commands

    def _verification_commands(self, connection: sqlite3.Connection, row: Mapping[str, Any] | sqlite3.Row) -> list[str]:
        required = json.loads(row["required_checks"])
        selected = connection.execute(
            "SELECT payload FROM events WHERE session_id=? AND kind='verification_started' ORDER BY seq DESC LIMIT 1",
            (row["session_id"],),
        ).fetchone()
        if selected is None:
            return cast("list[str]", (required))
        commands = json.loads(selected["payload"]).get("input_binding", {}).get("commands")
        if not self._valid_commands(commands) or list(commands[: len(required)]) != required:
            raise ValueError("saved verification commands do not preserve original required checks")
        return list(commands)

    def _has_pending_tools(
        self, connection: sqlite3.Connection, session_id: str, *, ignore: tuple[int, str] | None = None
    ) -> bool:
        reconciled = {
            (payload["turn_seq"], payload["call_id"])
            for event in connection.execute(
                "SELECT payload FROM events WHERE session_id=? AND kind='tool_reconciled'", (session_id,)
            )
            for payload in (json.loads(event["payload"]),)
        }
        return any(
            (row["turn_seq"], row["call_id"]) != ignore and (row["turn_seq"], row["call_id"]) not in reconciled
            for row in connection.execute(
                "SELECT turn_seq,call_id FROM tool_calls WHERE session_id=? AND status='started'", (session_id,)
            )
        )

    def _verification_parent(
        self, connection: sqlite3.Connection, session_id: str, requested_by: object, commands: list[str]
    ) -> sqlite3.Row | None:
        if (
            not isinstance(requested_by, (list, tuple))
            or len(requested_by) != 2
            or type(requested_by[0]) is not int
            or requested_by[0] < 1
            or not isinstance(requested_by[1], str)
            or not requested_by[1]
        ):
            return None
        parent = connection.execute(
            "SELECT * FROM tool_calls WHERE session_id=? AND turn_seq=? AND call_id=?",
            (session_id, *requested_by),
        ).fetchone()
        if parent is None or parent["tool"] != "verify_project":
            return None
        arguments = json.loads(parent["arguments"])
        if set(arguments) != {"commands"} or not self._valid_commands(arguments["commands"], allow_empty=False):
            return None
        required = json.loads(self._require_run(connection, session_id)["required_checks"])
        if self._merge_commands(required, arguments["commands"]) != commands:
            return None
        event = connection.execute(
            "SELECT role,payload FROM events WHERE session_id=? AND kind='tool_started' ORDER BY seq", (session_id,)
        ).fetchall()
        if not any(
            item["role"] == "director"
            and json.loads(item["payload"]).get("turn_seq") == requested_by[0]
            and json.loads(item["payload"]).get("call_id") == requested_by[1]
            for item in event
        ):
            return None
        return cast("sqlite3.Row | None", (parent))

    def begin_verification(
        self,
        session_id: str,
        *,
        commands: tuple[str, ...],
        workspace_revision: int,
        input_binding: Mapping[str, object],
        requested_by: tuple[int, str] | None = None,
    ) -> dict[str, Any]:
        """Commit accepted selection and invalidate old current evidence before effects."""
        if not self._valid_commands(commands, allow_empty=requested_by is None):
            raise ValueError("verification commands must be nonempty command strings")
        with self._transaction() as connection:
            row = self._require_run(connection, session_id)
            if row["status"] not in {"pending", "running"}:
                raise EngineeringSessionConflictError("terminal engineering run cannot start verification")
            if type(workspace_revision) is not int or row["workspace_revision"] != workspace_revision:
                raise ValueError("verification workspace revision changed")
            effective = (
                self._merge_commands(json.loads(row["required_checks"]), commands)
                if requested_by is not None
                else list(commands)
            )
            from polaris.cells.roles.runtime.internal.engineering_execution_policy import resolve_execution_policy

            saved_policy = row["verification_execution_policy"]
            expected_execution = resolve_execution_policy(saved_policy).binding(effective)
            if (saved_policy is not None or "execution_policy" in input_binding) and input_binding.get(
                "execution_policy"
            ) != expected_execution:
                raise ValueError("verification execution policy does not match saved host policy")
            if requested_by is not None:
                parent = self._verification_parent(connection, session_id, requested_by, effective)
                if parent is None or parent["status"] != "started":
                    raise ValueError("verification requires its exact active Director tool dispatch")
                if any(
                    json.loads(event["payload"]).get("input_binding", {}).get("requested_by") == list(requested_by)
                    for event in connection.execute(
                        "SELECT payload FROM events WHERE session_id=? AND kind='verification_started'", (session_id,)
                    )
                ):
                    raise ValueError("verification dispatch already has an attempt; recover its durable result")
            elif effective != self._verification_commands(connection, row):
                raise ValueError("verification commands do not match saved checks")
            if self._has_pending_tools(connection, session_id, ignore=requested_by):
                raise ValueError("unobserved tool effects block new verification")
            attempt = int(
                connection.execute(
                    "SELECT COALESCE(MAX(seq),0)+1 FROM events WHERE session_id=?", (session_id,)
                ).fetchone()[0]
            )
            binding = {
                **input_binding,
                "commands": effective,
                "workspace_revision": workspace_revision,
                "attempt_seq": attempt,
            }
            if requested_by is not None:
                binding["requested_by"] = list(requested_by)
            connection.execute(
                "UPDATE runs SET verification='not_run',checks='[]',updated_at=? WHERE session_id=?",
                (time.time(), session_id),
            )
            current = dict(self._require_run(connection, session_id))
            summary = self._acceptance(connection, current, verification_starting=True)
            self._append_event(
                connection,
                session_id,
                kind="verification_started",
                role="director",
                payload={
                    "input_binding": binding,
                    "verification_commands": effective,
                    "verification": "not_run",
                    "checks": [],
                    **summary,
                },
            )
        return binding

    def _completion_observed(self, connection: sqlite3.Connection, session_id: str, payload: Mapping[str, Any]) -> bool:
        """Check exact attempt identities, never borrow a previous call-id receipt."""
        binding = payload.get("input_binding", {})
        checks = payload.get("checks", [])
        commands = binding.get("commands", [])
        if not self._valid_commands(commands, allow_empty=False) or not isinstance(checks, list):
            return False
        from polaris.cells.roles.runtime.internal.engineering_execution_policy import resolve_execution_policy

        saved_policy = self._require_run(connection, session_id)["verification_execution_policy"]
        try:
            expected_execution = resolve_execution_policy(saved_policy).binding(commands)
        except ValueError:
            return False
        # Old absent policy/evidence remains POSIX history, never upgraded.
        if (saved_policy is not None or "execution_policy" in binding) and binding.get(
            "execution_policy"
        ) != expected_execution:
            return False
        attempt = binding.get("attempt_seq")
        if attempt is None and checks:
            # Read-only compatibility for old completed Verifier events.
            parts = str(checks[0].get("call_id", "")).split("-")
            if len(parts) == 3 and parts[0] == "verification" and parts[1].isdigit():
                attempt = int(parts[1])
        if type(attempt) is not int or attempt < 1:
            return False
        started = connection.execute(
            "SELECT payload FROM events WHERE session_id=? AND seq=? AND kind='verification_started'",
            (session_id, attempt),
        ).fetchone()
        if started is None:
            return False
        start_binding = json.loads(started["payload"]).get("input_binding", {})
        if any(binding.get(key) != value for key, value in start_binding.items()):
            return False
        children = connection.execute(
            "SELECT * FROM tool_calls WHERE session_id=? AND turn_seq=?", (session_id, attempt)
        ).fetchall()
        if len(children) != len(checks) or len(checks) > len(commands):
            return False
        by_id = {child["call_id"]: child for child in children}
        for index, (command, check) in enumerate(zip(commands, checks, strict=False)):
            child = by_id.get(f"verification-{attempt}-{index}")
            if (
                not isinstance(check, dict)
                or child is None
                or child["tool"] != "execute_command"
                or child["status"] != "observed"
                or child["call_id"] != check.get("call_id")
                or json.loads(child["arguments"]).get("command") != command
                or json.loads(child["observation"]) != check
            ):
                return False
        status = payload.get("verification")
        if status in {"passed", "failed"}:
            if len(checks) != len(commands) or any(
                c.get("interrupted")
                or (c.get("exit_code") is None and not (c.get("timed_out") is True and c.get("ok") is False))
                for c in checks
            ):
                return False
            passed = all(c.get("ok") is True and c.get("exit_code") == 0 and not c.get("timed_out") for c in checks)
            if (status == "passed") != passed:
                return False
        return True

    def verification_completion_is_observed(self, session_id: str, payload: Mapping[str, Any]) -> bool:
        with self._connection() as connection:
            return self._completion_observed(connection, session_id, payload)

    def research_publication(self, session_id: str, digest: str) -> dict[str, Any]:
        with self._connection() as connection:
            self._require_run(connection, session_id)
            event = connection.execute(
                "SELECT payload FROM events WHERE session_id=? AND kind='research_publication_issued' "
                "AND json_extract(payload,'$.publication_sha256')=? ORDER BY seq LIMIT 1",
                (session_id, digest),
            ).fetchone()
        if event is None:
            raise KeyError("no such issued research publication")
        return dict(json.loads(event["payload"])["descriptor"])

    def publication_for_selection(self, session_id: str, selector: str) -> tuple[int, str] | None:
        with self._connection() as connection:
            self._require_run(connection, session_id)
            event = connection.execute(
                "SELECT seq,json_extract(payload,'$.publication_sha256') FROM events "
                "WHERE session_id=? AND kind='research_publication_issued' AND json_extract(payload,'$.selector')=? LIMIT 1",
                (session_id, selector),
            ).fetchone()
        return (int(event[0]), str(event[1])) if event is not None else None

    def record_research_publication(
        self, session_id: str, selector: str, digest: str, descriptor: dict[str, Any]
    ) -> int:
        with self._transaction() as connection:
            row = self._require_run(connection, session_id)
            existing = connection.execute(
                "SELECT seq,payload FROM events WHERE session_id=? AND kind='research_publication_issued' "
                "AND json_extract(payload,'$.publication_sha256')=? LIMIT 1",
                (session_id, digest),
            ).fetchone()
            if existing is not None:
                if json.loads(existing["payload"])["descriptor"] != descriptor:
                    raise EngineeringSessionConflictError("publication identity conflict")
                return int(existing["seq"])
            if (
                row["status"] != "completed"
                or row["verification"] != "passed"
                or row["workspace_revision"] != descriptor["workspace_revision"]
            ):
                raise EngineeringSessionConflictError("producer candidate changed before publication")
            return self._append_event(
                connection,
                session_id,
                kind="research_publication_issued",
                role="host",
                payload={"selector": selector, "publication_sha256": digest, "descriptor": descriptor},
            )

    def comparable_failed_verification(self, target_id: str, source_id: str, event_seq: int) -> dict[str, Any] | None:
        """Resolve one pinned historical failure for an identically scoped run."""
        if source_id == target_id:
            return None
        with self._connection() as connection:
            connection.execute("BEGIN")
            target = self._require_run(connection, target_id)
            source = connection.execute("SELECT * FROM runs WHERE session_id=?", (source_id,)).fetchone()
            immutable = (
                "workspace",
                "instruction",
                "engine_version",
                "role",
                "workflow",
                "scope",
                "require_qa",
                "required_checks",
                "permission_profile_id",
                "verification_output_roots",
                "verification_execution_policy",
            )
            if source is None or any(source[key] != target[key] for key in immutable):
                return None
            row = connection.execute(
                "SELECT payload FROM events WHERE session_id=? AND seq=? AND kind='verification_completed' "
                "AND role='director' AND created_at<?",
                (source_id, event_seq, target["created_at"]),
            ).fetchone()
            if row is None:
                return None
            payload = json.loads(row["payload"])
            if not isinstance(payload, dict):
                return None
            binding = payload.get("input_binding")
            if (
                payload.get("verification") != "failed"
                or not isinstance(binding, dict)
                or type(payload.get("workspace_revision")) is not int
                or payload["workspace_revision"] != binding.get("workspace_revision")
                or binding.get("commands") != self._verification_commands(connection, target)
                or not self._completion_observed(connection, source_id, payload)
            ):
                return None
        return payload

    def reconcile_verification_calls(self, session_id: str, *, max_output_bytes: int) -> None:
        """Recover only durable composite responses; never execute or infer a check."""
        from polaris.cells.roles.runtime.internal.engineering_verification import verification_observation

        with self._transaction() as connection:
            self._require_run(connection, session_id)
            completed = connection.execute(
                "SELECT seq,payload FROM events WHERE session_id=? AND kind='verification_completed' ORDER BY seq",
                (session_id,),
            ).fetchall()
            for event in completed:
                payload = json.loads(event["payload"])
                binding = payload.get("input_binding", {})
                requested_by = binding.get("requested_by")
                parent = self._verification_parent(connection, session_id, requested_by, binding.get("commands", []))
                if parent is None or not self._completion_observed(connection, session_id, payload):
                    continue
                observation = verification_observation(parent["call_id"], payload, max_output_bytes)
                if parent["status"] == "started":
                    self._record_tool_observation(
                        connection, session_id, turn_seq=parent["turn_seq"], observation=observation, role="director"
                    )
                elif parent["status"] != "observed" or json.loads(parent["observation"]) != tool_observation_payload(
                    observation
                ):
                    continue
                messages = connection.execute(
                    "SELECT payload FROM events WHERE session_id=? AND kind='message' AND seq>?",
                    (session_id, parent["turn_seq"]),
                ).fetchall()
                present = False
                for message in messages:
                    value = json.loads(message["payload"]).get("message", {})
                    if value.get("tool_call_id") == parent["call_id"]:
                        with suppress(ValueError, TypeError):
                            present = json.loads(value.get("content", "")) == tool_observation_payload(observation)
                        if present:
                            break
                if not present:
                    self._append_event(
                        connection,
                        session_id,
                        kind="message",
                        role="director",
                        payload={
                            "turn_seq": parent["turn_seq"],
                            "recovery_basis": "durable_verification_completed",
                            "message": {
                                "role": "tool",
                                "tool_call_id": parent["call_id"],
                                "content": self._json(tool_observation_payload(observation)),
                            },
                        },
                    )

    def record_verification(
        self,
        session_id: str,
        *,
        workspace_revision: int,
        checks: tuple[ToolObservation, ...],
        verification: str,
        detail: str,
        input_binding: Mapping[str, object],
    ) -> bool:
        """Bind actual check observations and their current-input projection atomically."""
        if verification not in {"passed", "failed", "not_run", "unknown"}:
            raise ValueError("invalid engineering verification status")
        with self._transaction() as connection:
            row = self._require_run(connection, session_id)
            current = row["workspace_revision"] == workspace_revision
            projected = verification if current else "unknown"
            commands = self._verification_commands(connection, row)
            payload = {
                "workspace_revision": workspace_revision,
                "verification": projected,
                "detail": detail if current else "Workspace revision changed during verification.",
                "input_binding": dict(input_binding),
                "checks": [tool_observation_payload(check) for check in checks],
                "verification_commands": list(cast(list[str], input_binding.get("commands", commands))),
            }
            if projected in {"passed", "failed"} and not self._completion_observed(connection, session_id, payload):
                raise ValueError("verification requires actual matching observed commands from its exact attempt")
            latest_attempt = connection.execute(
                "SELECT MAX(seq) FROM events WHERE session_id=? AND kind='verification_started'", (session_id,)
            ).fetchone()[0]
            attempt = input_binding.get("attempt_seq")
            if (attempt is not None and attempt != latest_attempt) or row["status"] not in {"pending", "running"}:
                self._append_event(
                    connection, session_id, kind="verification_late_result", role="director", payload=payload
                )
                return False
            if projected in {"passed", "failed"} and (
                not commands or input_binding.get("commands") != commands or len(checks) != len(commands)
            ):
                raise ValueError("passed verification requires every saved check")
            connection.execute(
                "UPDATE runs SET verification=?,checks=?,updated_at=? WHERE session_id=?",
                (projected, self._json(payload["checks"]), time.time(), session_id),
            )
            self._append_event(connection, session_id, kind="verification_completed", role="director", payload=payload)
            try:
                import os as _os

                if _os.environ.get("KERNELONE_CONTEXTOS_VALIDATION_MEASUREMENT", "1").strip().lower() in {
                    "0",
                    "false",
                    "off",
                }:
                    raise ValueError("validation measurement disabled")
                from polaris.cells.roles.runtime.internal.engineering_validation_fingerprint import (
                    build_validation_execution,
                    validation_key,
                )

                commands = [str(command) for command in cast("list[str]", payload["verification_commands"])]
                key = validation_key(
                    commands=commands,
                    workspace_revision=workspace_revision,
                    input_binding=input_binding,
                )
                self._append_event(
                    connection,
                    session_id,
                    kind="validation_execution",
                    role="director",
                    payload=build_validation_execution(
                        validation_key=key,
                        commands=commands,
                        workspace_revision=workspace_revision,
                        verification=projected,
                        checks=checks,
                    ),
                )
            except (TypeError, ValueError):
                # Measurement must never break a durable verification record.
                pass
        return cast("bool", (current))

    def continue_role(self, session_id: str, *, role: str, feedback: str) -> None:
        """Reopen the same role with complete native history and ordinary feedback."""
        with self._transaction() as connection:
            self._require_run(connection, session_id)
            events = connection.execute(
                "SELECT seq,kind,payload FROM events WHERE session_id=? AND role=? ORDER BY seq", (session_id, role)
            ).fetchall()
            starts = [event for event in events if event["kind"] == "role_started"]
            if not starts:
                raise ValueError("role continuation has no prior role frame")
            last = starts[-1]
            payload = json.loads(last["payload"])
            self._append_event(connection, session_id, kind="role_started", role=role, payload=payload)
            for event in events:
                if event["seq"] > last["seq"] and event["kind"] == "message":
                    self._append_event(
                        connection, session_id, kind="message", role=role, payload=json.loads(event["payload"])
                    )
            self._append_event(
                connection,
                session_id,
                kind="message",
                role=role,
                payload={"message": {"role": "user", "content": feedback}},
            )

    def record_write_reconciliation(
        self,
        session_id: str,
        *,
        turn_seq: int,
        call_id: str,
        role: str,
        readback: ToolObservation,
    ) -> None:
        """Close only a specific continuation blocker; the original effect stays unknown."""
        if readback.tool != "read_file" or not readback.ok or readback.interrupted:
            raise ValueError("write reconciliation requires an actual successful readback")
        with self._transaction() as connection:
            row = self._require_run(connection, session_id)
            original = connection.execute(
                "SELECT tool,arguments,status FROM tool_calls WHERE session_id=? AND turn_seq=? AND call_id=?",
                (session_id, turn_seq, call_id),
            ).fetchone()
            observed = connection.execute(
                "SELECT arguments,observation FROM tool_calls WHERE session_id=? AND call_id=? AND status='observed'",
                (session_id, readback.call_id),
            ).fetchall()
            from polaris.kernelone.llm.toolkit.tool_normalization import normalize_tool_arguments_from_snapshot
            from polaris.kernelone.tool_execution.tool_spec_registry import ToolSpecRegistry

            if original is None or ToolSpecRegistry.get_canonical(original["tool"]) != "write_file":
                raise ValueError("write reconciliation cannot waive other unknown tools")
            arguments = dict(
                normalize_tool_arguments_from_snapshot(
                    ToolSpecRegistry.capture_effective_spec(original["tool"]), json.loads(original["arguments"])
                )
            )
            from polaris.cells.roles.runtime.internal.engineering_file_cards import card_from_observation

            readback_card = card_from_observation(readback.content)
            actual = str(readback_card.get("content_preview") or "") if readback_card is not None else readback.content
            if set(arguments) != {"file", "content"} or arguments["content"] != actual:
                raise ValueError("write reconciliation requires exact requested current content")
            if (
                original is None
                or original["status"] != "started"
                or not any(
                    json.loads(item["observation"]) == tool_observation_payload(readback)
                    and json.loads(item["arguments"]).get("file") == arguments["file"]
                    for item in observed
                )
            ):
                raise ValueError("write reconciliation lacks its original dispatch or durable readback")
            payload = {
                "turn_seq": turn_seq,
                "call_id": call_id,
                "original_effect": "unknown",
                "continuation_basis": "current_file_matches_requested_write",
                "readback": tool_observation_payload(readback),
            }
            self._append_event(connection, session_id, kind="tool_reconciled", role=role, payload=payload)
            self._append_event(
                connection,
                session_id,
                kind="message",
                role=role,
                payload={
                    "message": {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": self._json({"reconciliation": payload}),
                    }
                },
            )
            connection.execute(
                "UPDATE runs SET workspace_revision=?,verification='not_run',checks='[]',updated_at=? WHERE session_id=?",
                (row["workspace_revision"] + 1, time.time(), session_id),
            )

    def pending_tool_calls(self, session_id: str) -> list[dict[str, Any]]:
        with self._connection() as connection:
            self._require_run(connection, session_id)
            rows = connection.execute(
                "SELECT * FROM tool_calls WHERE session_id=? AND status='started' ORDER BY started_at,turn_seq,call_id",
                (session_id,),
            ).fetchall()
        reconciled = {
            (event["payload"]["turn_seq"], event["payload"]["call_id"])
            for event in self.load_events(session_id, kinds=("tool_reconciled",))
            if event["kind"] == "tool_reconciled"
        }
        return [
            {**dict(row), "arguments": json.loads(row["arguments"])}
            for row in rows
            if (row["turn_seq"], row["call_id"]) not in reconciled
        ]

    @staticmethod
    def _approved_report(
        connection: sqlite3.Connection, session_id: str, decision: Mapping[str, Any], decision_seq: int
    ) -> dict[str, Any] | None:
        """Resolve the host decision to one successful observation inside its QA frame."""
        frame = decision.get("frame_seq")
        call_id = decision.get("report_call_id")
        if type(frame) is not int or not isinstance(call_id, str) or not call_id:
            return None
        latest_frame = connection.execute(
            "SELECT MAX(seq) FROM events WHERE session_id=? AND seq<? AND kind='role_started' AND role='qa'",
            (session_id, decision_seq),
        ).fetchone()[0]
        if latest_frame != frame:
            return None
        rows = connection.execute(
            "SELECT e.seq,e.payload,t.observation FROM events e JOIN tool_calls t "
            "ON t.session_id=e.session_id AND t.turn_seq=json_extract(e.payload,'$.turn_seq') "
            "AND t.call_id=json_extract(e.payload,'$.call_id') "
            "WHERE e.session_id=? AND e.seq>? AND e.seq<? AND e.kind='tool_observed' AND e.role='qa' "
            "AND t.call_id=? AND t.tool='report_review' AND t.status='observed' AND t.turn_seq>?",
            (session_id, frame, decision_seq, call_id, frame),
        )
        reports: list[dict[str, Any]] = []
        for row in rows:
            observed = json.loads(row["payload"])
            turn = observed.pop("turn_seq")
            if (
                decision.get("report_event_seq", row["seq"]) != row["seq"]
                or decision.get("report_turn_seq", turn) != turn
            ):
                continue
            if (
                observed != json.loads(row["observation"])
                or observed.get("ok") is not True
                or observed.get("interrupted")
                or observed.get("timed_out")
            ):
                continue
            try:
                report = json.loads(observed["content"])
            except (KeyError, ValueError, TypeError):
                return None
            if isinstance(report, dict):
                reports.append(report)
        if len(reports) != 1 or reports[0].get("approved") is not True or reports[0].get("major_findings"):
            return None
        return reports[0]

    def _instruction_mismatch(self, connection: sqlite3.Connection, row: Mapping[str, Any]) -> bool:
        """True when a sent task hash exists and no longer matches stored word.

        Runs written before instruction_sent stay compatible: missing deed is
        not itself a mismatch.
        """
        event = connection.execute(
            "SELECT payload FROM events WHERE session_id=? AND kind='instruction_sent' ORDER BY seq LIMIT 1",
            (row["session_id"],),
        ).fetchone()
        if event is None:
            return False
        try:
            payload = json.loads(event["payload"])
        except (TypeError, json.JSONDecodeError):
            return True
        digest = payload.get("sha256") if isinstance(payload, dict) else None
        if not isinstance(digest, str) or not digest:
            return True
        # 比对**实际发给 Director 的指令**，不是 runs.instruction（原目标）。
        # collaborative 下实际指令是 collaborative_instruction(original)，
        # 与原目标不同 —— 拿原目标比对会恒 mismatch（实测重构后所有
        # collaborative 运行被判 not accepted）。
        start = connection.execute(
            "SELECT payload FROM events WHERE session_id=? AND kind='role_started' AND role='director' "
            "ORDER BY seq LIMIT 1",
            (row["session_id"],),
        ).fetchone()
        if start is not None:
            try:
                actual = json.loads(start["payload"]).get("instruction")
            except (TypeError, json.JSONDecodeError):
                actual = None
        else:
            actual = None
        current_text = str(actual if isinstance(actual, str) and actual else (row.get("instruction") or ""))
        current = hashlib.sha256(current_text.encode("utf-8")).hexdigest()
        return digest != current

    def _acceptance(
        self, connection: sqlite3.Connection, row: Mapping[str, Any], *, verification_starting: bool = False
    ) -> dict[str, object]:
        """Project existing durable checks and QA facts; no separate acceptance ledger."""
        terminal = None
        if row["status"] not in {"running", "pending"}:
            terminal = connection.execute(
                "SELECT seq,json_extract(payload,'$.project_outcome') AS outcome FROM events "
                "WHERE session_id=? AND kind='run_updated' AND json_extract(payload,'$.status') "
                "IN ('completed','cancelled','failed','interrupted') "
                "AND json_extract(payload,'$.project_outcome') IS NOT NULL AND seq > "
                "(SELECT COALESCE(MAX(seq),0) FROM events WHERE session_id=? AND kind='run_resumed') "
                "ORDER BY seq LIMIT 1",
                (row["session_id"], row["session_id"]),
            ).fetchone()
        # 不能把事件窗口截断到"前一个终态 run_updated"：QA 的批准裁决可能发生在
        # 那个终态事件之后、真正交付完成之前。实测 L1-09：QA 第一帧被 provider
        # 看护中断（seq1479 写了 interrupted 终态），第二帧 approved（seq1727），
        # 投影却停在 unknown —— 裁决被窗口丢掉。terminal 只用于 outcome 门。
        events = connection.execute(
            "SELECT seq,kind,payload FROM events WHERE session_id=? "
            "AND kind IN ('verification_started','verification_completed','qa_review_started','qa_review_completed') ORDER BY seq",
            (row["session_id"],),
        ).fetchall()
        verification_seq = 0
        start_seq = 0
        verification_payload: dict[str, Any] = {}
        verdict = "not_run"
        review_binding = None
        decision_seq = 0
        decision: dict[str, Any] = {}
        for event in events:
            payload = json.loads(event["payload"])
            if event["kind"] == "verification_started":
                start_seq = event["seq"]
            elif event["kind"] == "verification_completed":
                verification_seq = event["seq"]
                verification_payload = payload
            elif event["kind"] == "qa_review_started":
                verdict = "unknown"
                review_binding = None
            else:
                binding = payload.get("input_binding", {})
                review_binding = binding
                decision_seq, decision = event["seq"], payload
                verdict = (
                    payload.get("verdict", "unknown")
                    if (
                        binding.get("workspace_revision") == row["workspace_revision"]
                        and binding.get("verification_seq") == verification_seq
                    )
                    else "unknown"
                )
        if review_binding is not None and review_binding.get("verification_seq") != verification_seq:
            verdict = "unknown"
        if (verification_starting or start_seq > verification_seq) and verdict != "not_run":
            verdict = "unknown"
        required = bool(row["require_qa"])
        if verdict == "approved" and row["verification"] != "passed":
            verdict = "unknown"
        required_checks = self._verification_commands(connection, row)
        checks = json.loads(row["checks"])
        evidence = (
            bool(required_checks)
            and row["verification"] == "passed"
            and verification_payload.get("verification") == "passed"
            and verification_payload.get("workspace_revision") == row["workspace_revision"]
            and verification_payload.get("input_binding", {}).get("commands") == required_checks
            and start_seq <= verification_seq
            and verification_payload.get("checks") == checks
            and len(checks) == len(required_checks)
            and all(
                check.get("ok") is True
                and check.get("exit_code") == 0
                and not check.get("interrupted")
                and not check.get("timed_out")
                for check in checks
            )
            and not self._has_pending_tools(connection, str(row["session_id"]))
        )
        # Acceptance dimensions: a dimension without a passing measurement is
        # unknown and blocks acceptance — never default a missing measurement
        # to passed. function is machine-graded; fidelity requires structured
        # QA clause rulings covering the extracted goal clauses.
        function_status: str = "passed" if evidence else ("failed" if row["verification"] == "failed" else "unknown")
        findings: list[Any] = []
        if verdict == "approved":
            report = self._approved_report(connection, str(row["session_id"]), decision, decision_seq)
            if report is None:
                verdict = "unknown"
            else:
                try:
                    findings = normalize_clause_findings(report.get("clause_findings"))
                except (ValueError, TypeError):
                    verdict = "unknown"
        instruction = str(row.get("instruction") or "")
        fidelity = assess_fidelity(
            goal_clauses=extract_goal_clauses(instruction),
            findings=findings,
            qa_verdict=str(verdict),
            goal_truncated=has_truncated_goal_clauses(instruction),
        )
        dimensions = acceptance_dimensions_summary(
            function_status=function_status,  # type: ignore[arg-type]
            fidelity=fidelity,
            require_qa=required,
        )
        fidelity_ok = (not required) or fidelity.status == "passed"
        accepted = row["status"] == "completed" and evidence and (not required or verdict == "approved") and fidelity_ok
        external_effects = self._external_effects(connection, str(row["session_id"]))
        unresolved_external = any(item["status"] == "unknown" for item in external_effects)
        if unresolved_external:
            accepted = False
        instruction_mismatch = self._instruction_mismatch(connection, row)
        if instruction_mismatch:
            accepted = False
        # 契约（test_late_qa_verdict_cannot_promote_terminal_delivery）：run 已终态后
        # 晚到的 QA 裁决不能提升交付。门只认**真正算出交付结论**的终态
        # （project_outcome 非 NULL）；QA 中断帧写的 run_updated outcome 为 NULL，
        # 不算交付决定。实测 L1-09：裁决(1727)在交付终态(1728)之前，
        # 修窗口后 terminal 不会命中 1479，门不拦。
        # 定格判据是**时序**，不是 outcome 取值：
        #   decision_seq > terminal.seq  → 裁决晚于交付终态 → 交付已定格，不提升
        #   decision_seq <= terminal.seq → 裁决在交付终态之前到达 → 正常生效
        # 实测：契约用例 decision=15 > terminal=14（晚到，须定格）；
        #      正常用例 decision=101 < terminal=102（同轮内，须生效）。
        frozen = bool(
            terminal is not None
            and terminal["outcome"] != "accepted"
            and decision_seq > terminal["seq"]
        )
        if frozen:
            accepted = False
        # unproven：宿主检查全绿、当前 revision 有绑定证据，但**没有有效的独立裁决**
        # （QA 未裁/复审未裁完）。这与"harness 坏了"的 unknown 是两回事 ——
        # 实测 L1-03：QA 第一次裁 rejected（"视觉层没真正落到屏幕上""缺 README"，
        # 是真实缺陷），Director 修完候选变了，复审两帧都交占位，于是整轮停在
        # unknown/UNKNOWN，与 harness 故障无法区分。unproven 是诚实且可操作的
        # （动作是"补一次裁决"），既不冒充通过，也不冒充故障。
        # 用耐久事实而不是快照降级值：快照会按当前字节重算并降级，而 Director 在
        # QA 拒绝后改过候选时，当前 revision 本来就没有绑定证据 —— 那恰恰是
        # "没验完"。判据 = 从未有过通过验证（连耐久行也不算）→ 才算没验过；
        # 只要这轮曾经通过过、而现在没有有效裁决，就是 unproven。
        durable = connection.execute(
            "SELECT verification FROM runs WHERE session_id=?", (row["session_id"],)
        ).fetchone()
        ever_passed = row["verification"] == "passed" or (durable is not None and durable[0] == "passed")
        # 没有有效独立裁决 = unknown（审了没决）**或** not_run（run 停止后快照里
        # 没有活动裁决）。实测 bench 是在 run 停止之后取快照的，那时 verdict 已经
        # 变成 not_run，只认 unknown 会让 unproven 永不触发 → 又退回 UNKNOWN。
        no_valid_verdict = verdict in {"unknown", "not_run"}
        unproven = bool(required and no_valid_verdict and (evidence or ever_passed))
        # 定格：裁决晚于交付终态时，交付结论保持不变（契约要求，不是重算）。
        if frozen and terminal is not None:
            outcome = str(terminal["outcome"] or "not_accepted")
        else:
            outcome = (
            "unknown"
            if unresolved_external
            else "accepted"
            if accepted
            else "unknown"
            if instruction_mismatch
            else "rejected"
            if required and verdict == "rejected"
            else "unproven"
            if unproven
            else "unknown"
            if row["verification"] == "unknown"
            or (required and verdict == "unknown")
            or (required and verdict == "approved" and evidence and not fidelity_ok)
            else "not_accepted"
            )
        return {
            "require_qa": required,
            "qa_verdict": verdict,
            "project_outcome": outcome,
            "acceptance_basis": None
            if unresolved_external
            else ("independent_qa" if required else "checks_only")
            if accepted
            else None,
            "acceptance_dimensions": dimensions,
            "acceptance_fidelity_missing": list(fidelity.missing),
            "external_effects": external_effects,
        }

    def _external_effects(self, connection: sqlite3.Connection, session_id: str) -> list[dict[str, object]]:
        """Bind external side effects to this run. An unresolved effect cannot be replayed or borrowed."""
        rows = connection.execute(
            "SELECT call_id, tool, status, observation FROM tool_calls "
            "WHERE session_id=? AND (tool LIKE 'mcp__%' OR observation LIKE ?) "
            "ORDER BY turn_seq, call_id",
            (session_id, "%external effect unknown%"),
        ).fetchall()
        effects: list[dict[str, object]] = []
        for row in rows:
            observation = json.loads(row["observation"]) if row["observation"] else None
            content = observation.get("content") if isinstance(observation, dict) else ""
            unknown = row["status"] != "observed" or (isinstance(content, str) and "external effect unknown" in content)
            effects.append(
                {
                    "session_id": session_id,
                    "call_id": str(row["call_id"]),
                    "tool": str(row["tool"]),
                    "status": "unknown" if unknown else "observed",
                    "replayed": False,
                }
            )
        return effects

    def resume_run(self, session_id: str, *, expected_status: str) -> None:
        """Commit the host-admitted resume and its event together under the workspace lock."""
        self._update_run(session_id, resume_from=expected_status, status="running")

    def update_run(self, session_id: str, **fields: object) -> None:
        self._update_run(session_id, resume_from=None, **fields)

    def _update_run(self, session_id: str, *, resume_from: str | None, **fields: object) -> None:
        allowed = {"status", "text", "verification", "checks", "workspace_revision"}
        if not fields or not fields.keys() <= allowed:
            raise ValueError("unsupported engineering run update")
        if "status" in fields and fields["status"] not in {
            "pending",
            "running",
            "completed",
            "failed",
            "cancelled",
            "interrupted",
        }:
            raise ValueError("invalid engineering run status")
        if "verification" in fields and fields["verification"] not in {"passed", "failed", "not_run", "unknown"}:
            raise ValueError("invalid engineering verification status")
        updates = dict(fields)
        if "checks" in updates:
            checks = updates["checks"]
            if not isinstance(checks, (tuple, list)):
                raise ValueError("checks must be an observation sequence")
            updates["checks"] = self._json(
                [tool_observation_payload(item) if isinstance(item, ToolObservation) else item for item in checks]
            )
        with self._transaction() as connection:
            row = self._require_run(connection, session_id)
            if resume_from is not None:
                if row["status"] != resume_from:
                    raise EngineeringSessionConflictError("engineering status changed before explicit resume")
            elif row["status"] not in {"pending", "running"} and updates.get("status", row["status"]) != row["status"]:
                raise EngineeringSessionConflictError("terminal engineering run requires explicit resume")
            if "workspace_revision" in updates:
                revision = updates["workspace_revision"]
                if type(revision) is not int or revision < row["workspace_revision"]:
                    raise ValueError("workspace_revision must be a monotonic integer")
            updates["updated_at"] = time.time()
            connection.execute(
                "UPDATE runs SET " + ",".join(f"{key}=?" for key in updates) + " WHERE session_id=?",
                (*updates.values(), session_id),
            )
            current = dict(self._require_run(connection, session_id))
            roles = dict.fromkeys(("pm", "chief_engineer", "director", "qa"), "not_called")
            for event in connection.execute(
                "SELECT kind,role,payload FROM events WHERE session_id=? AND kind IN ('role_started','role_finished') ORDER BY seq",
                (session_id,),
            ):
                if event["role"] in roles:
                    roles[event["role"]] = (
                        "running"
                        if event["kind"] == "role_started"
                        else json.loads(event["payload"]).get("status", "unknown")
                    )
            state = {
                key: current[key]
                for key in ("status", "text", "verification", "workspace_revision", "role", "workflow")
            }
            if current["status"] != "running":
                for role, status in roles.items():
                    if status == "running":
                        roles[role] = "unknown" if current["status"] == "completed" else str(current["status"])
            if current["verification"] == "passed" and current["workspace_revision"] != row["workspace_revision"]:
                # The historical check remains in SQL, but cannot certify the
                # newly written revision projected by this exact event.
                state["verification"] = "unknown"
            state.update(
                {
                    "roles": roles,
                    "active_roles": [role for role, status in roles.items() if status == "running"]
                    if current["status"] == "running"
                    else [],
                    "checks": json.loads(current["checks"]),
                    "required_checks": json.loads(current["required_checks"]),
                    "verification_commands": self._verification_commands(connection, current),
                }
            )
            state.update(self._acceptance(connection, {**current, "verification": state["verification"]}))
            self._append_event(connection, session_id, kind="run_updated", role=str(current["role"]), payload=state)
            if resume_from is not None:
                self._append_event(
                    connection,
                    session_id,
                    kind="run_resumed",
                    role=current["role"],
                    payload={"engine_version": current["engine_version"]},
                )

    @contextmanager
    def acquire_workspace(self, workspace: Path) -> Iterator[None]:
        """Acquire nonblocking Linux/WSL flock; process death releases ownership.

        同线程可重入：flock 是 per-fd 的，同一线程在已持锁时再 acquire 会自撞
        （实测重构后 submit_worker_candidate 与先前的 parent 操作重入 →
        WorkspaceBusyError）。跨线程仍互斥。
        """
        key = str(workspace)
        held = getattr(self._thread_locks, "held", None)
        if held is None:
            held = {}
            self._thread_locks.held = held
        if held.get(key, 0) > 0:
            held[key] += 1
            try:
                yield
            finally:
                held[key] -= 1
            return
        self._assert_workspace(workspace)
        try:
            import fcntl
        except ImportError as error:
            raise NotImplementedError("engineering workspace locking requires Linux/WSL flock") from error
        self._assert_control_directory()
        descriptor = os.open(self.lock_path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            metadata = os.fstat(descriptor)
            if (metadata.st_dev, metadata.st_ino) != self._lock_identity:
                raise PermissionError("engineering control workspace lock changed")
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise WorkspaceBusyError("engineering workspace already has an active writer") from error
            held[key] = 1
            try:
                yield
            finally:
                held[key] -= 1
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


_RESOURCE_QUERY_LIMIT = 256


@contextmanager
def existing_journal(root: Path, database: Path) -> Iterator[tuple[sqlite3.Connection, dict[Path, tuple[int, int]]]]:
    """Open the existing workspace journal read-only and fence namespace replacement."""
    identities = {}
    for path in (root, root / ".polaris", database.parent.parent, database.parent, database):
        metadata = path.lstat()
        expected_kind = stat.S_ISREG if path == database else stat.S_ISDIR
        if not expected_kind(metadata.st_mode) or (path == database and metadata.st_nlink != 1):
            raise PermissionError("unsafe engineering resource namespace")
        identities[path] = (metadata.st_dev, metadata.st_ino)
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        yield connection, identities
        for path, identity in identities.items():
            metadata = path.lstat()
            if (metadata.st_dev, metadata.st_ino) != identity:
                raise PermissionError("engineering resource namespace changed during query")


def query_research_laboratories(
    workspace: Path, project: str, *, lab: str | None = None, offset: int = 0, limit: int = 50
) -> dict[str, Any]:
    """Discover each laboratory's latest run without creating or migrating an engineering store."""
    root = workspace.resolve(strict=True)
    if (
        not project
        or len(project) > 100
        or (lab is not None and not 1 <= len(lab) <= 100)
        or offset < 0
        or not 1 <= limit <= 100
    ):
        raise ValueError("invalid laboratory query or page")
    rows: list[sqlite3.Row] = []
    try:
        with existing_journal(root, root / ".polaris" / "runtime" / "engineering" / "sessions.sqlite3") as (
            connection,
            _,
        ):
            if any(col["name"] == "research_binding" for col in connection.execute("PRAGMA table_info(runs)")):
                rows = connection.execute(
                    "WITH ranked AS (SELECT session_id,status,verification,created_at,"
                    "json_extract(research_binding,'$.lab') AS lab,json_extract(research_binding,'$.plan_sha256') AS digest,"
                    "ROW_NUMBER() OVER(PARTITION BY json_extract(research_binding,'$.lab') ORDER BY created_at DESC,session_id DESC) AS n "
                    "FROM runs WHERE workspace=? AND engine_version='engineering_v2' AND research_binding IS NOT NULL "
                    "AND json_extract(research_binding,'$.plan.project')=? AND (? IS NULL OR json_extract(research_binding,'$.lab')=?)) "
                    "SELECT session_id,status,verification,lab,digest AS plan_sha256,created_at FROM ranked "
                    "WHERE (? IS NOT NULL OR n=1) ORDER BY lab,created_at DESC,session_id DESC LIMIT ? OFFSET ?",
                    (str(root), project, lab, lab, lab, limit + 1, offset),
                ).fetchall()
    except FileNotFoundError:
        rows = []
    return {
        "project": project,
        "workspace": str(root),
        **(
            {"lab": lab, "runs": [dict(row) for row in rows[:limit]]}
            if lab is not None
            else {"laboratories": [dict(row) for row in rows[:limit]]}
        ),
        "next_offset": offset + limit if len(rows) > limit else None,
    }


def query_resource_state(
    workspace: Path | str, *, session_id: str | None = None, request_key: str | None = None
) -> dict[str, Any]:
    """Read lifecycle facts from this owner's existing store without initializing it.

    ``run_ended.release_allowed`` is emitted only after the execution owner's
    physical drain succeeded. It is lifecycle evidence, never fresh acceptance.
    SQLite supplies one consistent snapshot; namespace checks fence replacement.
    """
    result: dict[str, Any] = {
        "schema_version": "engineering.resource_state.v1",
        "status": "unknown",
        "acceptance": "unknown",
        "safe_to_stop": False,
        "active_runs": [],
        "pending_tool_calls": [],
        "reconciled_tool_calls": [],
    }
    try:
        from polaris.kernelone.storage.layout import resolve_storage_roots_read_only

        root = Path(workspace).expanduser().resolve(strict=True)
        roots = resolve_storage_roots_read_only(str(root))
        runtime = Path(roots.runtime_root)
        result.update(workspace=str(root), runtime_root=str(runtime))
        # The current session writer owns this project-local namespace. A
        # differently configured namespace cannot be silently replaced by it.
        if runtime != root / ".polaris" / "runtime":
            raise PermissionError("engineering runtime namespace differs from session owner")
        database = runtime / "engineering" / "sessions.sqlite3"
        deadline = time.monotonic() + 1.0
        with existing_journal(root, database) as (connection, identities):
            result["namespace_identity"] = {str(path): list(identity) for path, identity in identities.items()}
            connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            active = [
                dict(row)
                for row in connection.execute(
                    "SELECT session_id,status FROM runs WHERE status IN ('pending','running') LIMIT ?",
                    (_RESOURCE_QUERY_LIMIT + 1,),
                )
            ]
            started = connection.execute(
                "SELECT session_id,turn_seq,call_id,tool,status FROM tool_calls WHERE status='started' LIMIT ?",
                (_RESOURCE_QUERY_LIMIT + 1,),
            ).fetchall()
            if len(active) > _RESOURCE_QUERY_LIMIT or len(started) > _RESOURCE_QUERY_LIMIT:
                raise ValueError("engineering resource facts exceed bounded query")
            pending, reconciled = [], []
            for call in started:
                events = connection.execute(
                    "SELECT payload FROM events WHERE session_id=? AND kind='tool_reconciled' "
                    "AND json_valid(payload) AND json_extract(payload,'$.turn_seq')=? "
                    "AND json_extract(payload,'$.call_id')=? LIMIT 2",
                    (call["session_id"], call["turn_seq"], call["call_id"]),
                ).fetchall()
                payload = json.loads(events[0]["payload"]) if len(events) == 1 else None
                if (
                    isinstance(payload, dict)
                    and payload.get("original_effect") == "unknown"
                    and payload.get("continuation_basis") == "current_file_matches_requested_write"
                ):
                    reconciled.append(
                        {
                            **dict(call),
                            "original_effect": "unknown",
                            "continuation_basis": payload["continuation_basis"],
                        }
                    )
                else:
                    pending.append(dict(call))
            result.update(
                status="readable", active_runs=active, pending_tool_calls=pending, reconciled_tool_calls=reconciled
            )
            row = None
            if session_id or request_key:
                rows = connection.execute(
                    "SELECT session_id,workspace,engine_version,request_key,status,instruction,workflow,required_checks,permission_profile_id FROM runs "
                    "WHERE (? IS NULL OR session_id=?) AND (? IS NULL OR request_key=?) LIMIT 2",
                    (session_id, session_id, request_key, request_key),
                ).fetchall()
                if len(rows) != 1:
                    raise ValueError("engineering resource identity missing or ambiguous")
                row = rows[0]
                if row["workspace"] != str(root):
                    raise PermissionError("stored engineering resource workspace mismatch")
                result.update(
                    run_id=row["session_id"],
                    engine_version=row["engine_version"],
                    run_status=row["status"],
                    request_identity={
                        "request_key": row["request_key"],
                        "instruction_sha256": hashlib.sha256(row["instruction"].encode("utf-8")).hexdigest(),
                        "workflow": row["workflow"],
                        "required_checks": json.loads(row["required_checks"]),
                        "permission_profile_id": row["permission_profile_id"],
                    },
                )
                terminal = connection.execute(
                    "SELECT seq,kind,payload FROM events WHERE session_id=? AND kind='run_ended' ORDER BY seq DESC LIMIT 1",
                    (row["session_id"],),
                ).fetchone()
                if terminal is not None:
                    payload = json.loads(terminal["payload"])
                    if not isinstance(payload, dict):
                        raise ValueError("engineering terminal event payload must be an object")
                    release = payload.get("release_allowed") is True and payload.get("drain_reporting_error") is None
                    later_work = connection.execute(
                        "SELECT 1 FROM events WHERE session_id=? AND seq>? AND kind IN ('run_started','run_resumed','role_started','tool_started','verification_started') LIMIT 1",
                        (row["session_id"], terminal["seq"]),
                    ).fetchone()
                    result.update(
                        latest_terminal={"seq": terminal["seq"], "kind": terminal["kind"], "payload": payload},
                        release_allowed=release,
                        drain_confirmed=release,
                    )
                    result["safe_to_stop"] = bool(
                        row["engine_version"] == "engineering_v2"
                        and row["status"] in {"completed", "cancelled", "failed", "interrupted"}
                        and payload.get("status") == row["status"]
                        and release
                        and later_work is None
                        and not active
                        and not pending
                    )
        if result.get("safe_to_stop"):
            # WAL lets a read proceed while a writer holds the database, so a
            # clean snapshot alone does not prove it is safe to stop. Probe the
            # write lock: an active writer means the state may still change.
            probe = sqlite3.connect(database, timeout=0, isolation_level=None)
            try:
                probe.execute("PRAGMA busy_timeout=0")
                probe.execute("BEGIN IMMEDIATE")
                probe.execute("ROLLBACK")
            except sqlite3.Error:
                result["safe_to_stop"] = False
                result["error_type"] = "database_busy"
            finally:
                probe.close()
        return result
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, sqlite3.Error) as error:
        result.update(status="unknown", safe_to_stop=False, error_type=type(error).__name__)
        return result
