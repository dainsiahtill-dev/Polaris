"""Host-owned, durable admission to physical capacity shared by project processes."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import time
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from polaris.kernelone.db import KernelSQLiteAdapterPort, SQLiteConnectOptions
from polaris.kernelone.fs.guarded_regular_file_snapshot import (
    GuardedRegularFileSnapshotError,
    guarded_compare_and_create_regular_file,
    read_guarded_regular_file_snapshot,
)

LeaseState = Literal["reserved", "occupied", "unknown", "released"]
_POLICY = "policy.json"
_DATABASE = "capacity.sqlite3"
_SCHEMA = """
PRAGMA user_version=2;
CREATE TABLE leases (
    workspace TEXT NOT NULL, attempt_id TEXT NOT NULL, request_key TEXT NOT NULL,
    pool_id TEXT NOT NULL, limit_at_reservation INTEGER NOT NULL, source TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('reserved','occupied','unknown','released')),
    evidence_ref TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL, exclusive_worker TEXT,
    PRIMARY KEY(workspace, attempt_id), UNIQUE(workspace, request_key)
);
CREATE INDEX active_capacity ON leases(pool_id, state);
CREATE UNIQUE INDEX leased_worker ON leases(exclusive_worker) WHERE exclusive_worker IS NOT NULL AND state!='released';
CREATE TABLE transitions (
    workspace TEXT NOT NULL, attempt_id TEXT NOT NULL, state TEXT NOT NULL,
    evidence_ref TEXT NOT NULL, observed_at REAL NOT NULL,
    UNIQUE(workspace, attempt_id, state, evidence_ref),
    FOREIGN KEY(workspace, attempt_id) REFERENCES leases(workspace, attempt_id)
);
"""


class CapacityPolicyError(ValueError):
    """The host authority, policy, or physical store cannot be established."""


class CapacityConflictError(ValueError):
    """An identity was reused or a transition conflicts with durable state."""


class CapacityExhaustedError(ValueError):
    """All slots in this physical pool are already held."""


def _text(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or not value.isprintable()
        or len(value) > 1024
    ):
        raise ValueError("expected a nonempty capacity identity or evidence reference of at most 1024 characters")
    return value


@dataclass(frozen=True, slots=True)
class LeaseIdentity:
    workspace: Path
    attempt_id: str
    request_key: str

    def __post_init__(self) -> None:
        path = Path(self.workspace)
        if not path.is_absolute() or path != path.resolve():
            raise CapacityPolicyError("lease workspace must be a canonical absolute path")
        object.__setattr__(self, "workspace", path)
        _text(self.attempt_id)
        _text(self.request_key)


@dataclass(frozen=True, slots=True)
class CapacityLease:
    identity: LeaseIdentity
    pool_id: str
    limit_at_reservation: int
    source: str
    state: LeaseState
    evidence_ref: str
    created_at: float
    updated_at: float
    exclusive_worker: Path | None


@dataclass(frozen=True, slots=True)
class CapacitySnapshot:
    pool_id: str
    limit: int
    source: str
    reserved: int
    occupied: int
    unknown: int
    available: int


@dataclass(frozen=True, slots=True)
class CapacityRealtimeBinding:
    scope_id: str
    broker_url: str


@dataclass(frozen=True, slots=True)
class CapacityProjection:
    pools: list[CapacitySnapshot]
    leases: dict[str, CapacityLease]
    revision: int
    realtime: CapacityRealtimeBinding | None


def _private(path: Path, *, directory: bool = False) -> os.stat_result:
    try:
        entry = path.lstat()
    except OSError as exc:
        raise CapacityPolicyError(f"cannot establish host capacity authority at {path}") from exc
    expected_type = stat.S_ISDIR(entry.st_mode) if directory else stat.S_ISREG(entry.st_mode) and entry.st_nlink == 1
    if (
        not expected_type
        or not hasattr(os, "geteuid")
        or entry.st_uid != os.geteuid()
        or entry.st_mode & 0o077
        or path != path.resolve(strict=True)
    ):
        raise CapacityPolicyError(
            f"host capacity requires a private, owned physical {'directory' if directory else 'file'}: {path}"
        )
    return entry


def _file_id(entry: os.stat_result) -> tuple[int, int]:
    return entry.st_dev, entry.st_ino


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise CapacityPolicyError("duplicate host capacity policy key")
    return value


def _policy(root: Path) -> tuple[dict[str, tuple[str, int, str]], tuple[str, str] | None]:
    before = _private(root / _POLICY)
    try:
        snapshot = read_guarded_regular_file_snapshot(root, _POLICY, 128 * 1024)
        if (snapshot.device, snapshot.inode) != _file_id(before) or _file_id(_private(root / _POLICY)) != _file_id(
            before
        ):
            raise CapacityPolicyError("host capacity policy changed while reading")
        document = json.loads(snapshot.content.decode("utf-8"), object_pairs_hook=_unique_object)
        if (
            not isinstance(document, dict)
            or set(document) - {"pools", "realtime"}
            or not isinstance(document.get("pools"), dict)
        ):
            raise ValueError("expected pools mapping")
        binding = None
        if "realtime" in document:
            declared = document["realtime"]
            if not isinstance(declared, dict) or set(declared) != {"broker_url", "scope"}:
                raise ValueError("invalid host capacity realtime policy")
            broker, label = _text(declared["broker_url"]), _text(declared["scope"])
            url = urlsplit(broker)
            if (
                url.scheme not in {"nats", "tls", "ws", "wss"}
                or not url.hostname
                or url.username
                or url.password
                or url.query
                or url.fragment
                or url.path not in {"", "/"}
            ):
                raise ValueError("invalid host capacity broker identity")
            binding = (label, broker.rstrip("/"))
        pools: dict[str, tuple[str, int, str]] = {}
        for name, spec in document["pools"].items():
            if (
                not isinstance(spec, dict)
                or {"limit", "source"} - spec.keys()
                or spec.keys() - {"limit", "source", "aliases"}
            ):
                raise ValueError("invalid host pool")
            limit, source, aliases = spec["limit"], _text(spec["source"]), spec.get("aliases", [])
            if type(limit) is not int or not 0 <= limit <= 2**31 - 1 or not isinstance(aliases, list):
                raise ValueError("invalid host limit or aliases")
            record = (_text(name), limit, source)
            for label in (name, *aliases):
                if _text(label) in pools:
                    raise ValueError("ambiguous physical pool or alias")
                pools[label] = record
        return pools, binding
    except (OSError, GuardedRegularFileSnapshotError, ValueError) as exc:
        raise CapacityPolicyError(f"invalid host capacity policy: {exc}") from exc


def _lease(row: sqlite3.Row) -> CapacityLease:
    identity = LeaseIdentity(Path(row["workspace"]), row["attempt_id"], row["request_key"])
    try:
        worker = row["exclusive_worker"]
    except IndexError:
        # A v1 ledger stays readable before its first v2 reservation.
        worker = None
    return CapacityLease(
        identity,
        row["pool_id"],
        row["limit_at_reservation"],
        row["source"],
        row["state"],
        row["evidence_ref"],
        row["created_at"],
        row["updated_at"],
        Path(worker) if worker is not None else None,
    )


class SharedCapacityStore:
    """Only privileged host composition supplies this private root and DB adapter.

    Ordinary opens require an already-provisioned database. Losing the ledger
    cannot silently replenish a pool. Each command opens a short SQLite
    transaction across all instances sharing the same physical host root.
    """

    def __init__(self, root: Path, *, sqlite_adapter: KernelSQLiteAdapterPort) -> None:
        self.root = Path(root)
        self._root_id = _file_id(_private(self.root, directory=True))
        self._database = self.root / _DATABASE
        self._database_id = _file_id(_private(self._database))
        self._adapter = sqlite_adapter
        with self._transaction(write=False) as db:
            if db.execute("PRAGMA user_version").fetchone()[0] not in (1, 2):
                raise CapacityPolicyError("unrecognized shared capacity ledger")
            db.execute("SELECT workspace, attempt_id, request_key, state FROM leases LIMIT 0")

    @classmethod
    def provision(cls, root: Path, *, sqlite_adapter: KernelSQLiteAdapterPort) -> SharedCapacityStore:
        """Operator-only initialization. Publish a fully initialized database atomically."""
        root = Path(root)
        _private(root, directory=True)
        _policy(root)
        if not (root / _DATABASE).exists():
            with closing(sqlite_adapter.connect(":memory:", SQLiteConnectOptions())) as db:
                db.executescript(_SCHEMA)
                content = db.serialize()
            try:
                guarded_compare_and_create_regular_file(root, _DATABASE, content, max_bytes=128 * 1024)
            except GuardedRegularFileSnapshotError as exc:
                # A racing provision can create the same valid schema. The
                # constructor rechecks physical identity, privacy and schema.
                if exc.code != "guarded_create_expected_mismatch":
                    raise
        return cls(root, sqlite_adapter=sqlite_adapter)

    @contextmanager
    def _transaction(self, *, write: bool) -> Iterator[sqlite3.Connection]:
        if (
            _file_id(_private(self.root, directory=True)) != self._root_id
            or _file_id(_private(self._database)) != self._database_id
        ):
            raise CapacityPolicyError("shared capacity host root or database identity changed")
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = self.root / (_DATABASE + suffix)
            try:
                entry = sidecar.lstat()
            except FileNotFoundError:
                continue
            if (
                not stat.S_ISREG(entry.st_mode)
                or entry.st_nlink != 1
                or entry.st_uid != os.geteuid()
                or entry.st_mode & 0o077
            ):
                raise CapacityPolicyError("invalid shared capacity database sidecar")
        options = SQLiteConnectOptions(uri=True, timeout_seconds=10, pragmas={"foreign_keys": 1, "synchronous": "FULL"})
        with closing(self._adapter.connect(self._database.as_uri() + "?mode=rw", options)) as db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            with db:
                yield db

    def _pool(self, name: str) -> tuple[str, int, str]:
        try:
            return _policy(self.root)[0][_text(name)]
        except KeyError as exc:
            raise CapacityPolicyError("shared capacity pool is not declared by the host") from exc

    @staticmethod
    def _find(db: sqlite3.Connection, identity: LeaseIdentity) -> sqlite3.Row | None:
        row = db.execute(
            "SELECT * FROM leases WHERE workspace=? AND (attempt_id=? OR request_key=?)",
            (str(identity.workspace), identity.attempt_id, identity.request_key),
        ).fetchone()
        if row is not None and (row["attempt_id"] != identity.attempt_id or row["request_key"] != identity.request_key):
            raise CapacityConflictError("shared lease attempt or reservation request belongs to another operation")
        return row

    def lookup(self, identity: LeaseIdentity) -> CapacityLease | None:
        with self._transaction(write=False) as db:
            row = self._find(db, identity)
            return _lease(row) if row is not None else None

    def lookup_attempt(self, workspace: Path, attempt_id: str) -> CapacityLease | None:
        """Read the immutable reservation identity for a project settlement."""
        with self._transaction(write=False) as db:
            row = db.execute(
                "SELECT * FROM leases WHERE workspace=? AND attempt_id=?", (str(workspace), _text(attempt_id))
            ).fetchone()
            return _lease(row) if row is not None else None

    def bind_realtime_stream(self, binding: CapacityRealtimeBinding, stream_id: str) -> bool:
        """Pin the physical broker/stream observed for this explicitly authorized host scope."""
        if len(stream_id) != 64 or any(ch not in "0123456789abcdef" for ch in stream_id):
            raise CapacityPolicyError("invalid physical capacity stream identity")
        with self._transaction(write=True) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS capacity_stream_bindings(scope_id TEXT PRIMARY KEY, stream_id TEXT NOT NULL)"
            )
            db.execute("INSERT OR IGNORE INTO capacity_stream_bindings VALUES(?,?)", (binding.scope_id, stream_id))
            row = db.execute(
                "SELECT stream_id FROM capacity_stream_bindings WHERE scope_id=?", (binding.scope_id,)
            ).fetchone()
            return row[0] == stream_id

    @staticmethod
    def _worker_schema(db: sqlite3.Connection) -> None:
        if db.execute("PRAGMA user_version").fetchone()[0] == 1:
            db.execute("ALTER TABLE leases ADD COLUMN exclusive_worker TEXT")
            db.execute(
                "CREATE UNIQUE INDEX leased_worker ON leases(exclusive_worker) WHERE exclusive_worker IS NOT NULL AND state!='released'"
            )
            db.execute("PRAGMA user_version=2")

    def _worker_key(self, identity: LeaseIdentity, worker: str | Path) -> str:
        path = Path(worker)
        if (
            not path.is_absolute()
            or path != path.resolve(strict=True)
            or not path.is_dir()
            or any(
                path.is_relative_to(other) or other.is_relative_to(path) for other in (self.root, identity.workspace)
            )
        ):
            raise CapacityPolicyError("an exclusive worker requires a separate canonical workspace")
        return str(path)

    @staticmethod
    def _require_free_worker(db: sqlite3.Connection, key: str) -> None:
        if db.execute("SELECT 1 FROM leases WHERE exclusive_worker=? AND state!='released'", (key,)).fetchone():
            raise CapacityExhaustedError("registered worker already has an active reservation")

    def bind_worker(self, identity: LeaseIdentity, worker_workspace: str | Path) -> CapacityLease:
        key = self._worker_key(identity, worker_workspace)
        with self._transaction(write=True) as db:
            self._worker_schema(db)
            row = self._find(db, identity)
            if row is None:
                raise CapacityConflictError("worker binding requires an existing reservation")
            lease = _lease(row)
            if lease.exclusive_worker == Path(key):
                return lease
            if lease.exclusive_worker is not None or lease.state != "reserved":
                raise CapacityConflictError("cannot reassign worker or bind a non-reserved lease")
            self._require_free_worker(db, key)
            now = time.time()
            updated = db.execute(
                "UPDATE leases SET exclusive_worker=?, updated_at=? WHERE workspace=? AND attempt_id=? RETURNING *",
                (key, now, str(identity.workspace), identity.attempt_id),
            ).fetchone()
            proof = "host:worker-bound:" + hashlib.sha256(key.encode("utf-8")).hexdigest()
            db.execute(
                "INSERT INTO transitions VALUES(?,?,'reserved',?,?)",
                (str(identity.workspace), identity.attempt_id, proof, now),
            )
            return _lease(updated)

    def reserve(
        self, pool: str, identity: LeaseIdentity, *, exclusive_worker: str | Path | None = None
    ) -> CapacityLease:
        with self._transaction(write=True) as db:
            self._worker_schema(db)
            worker_key = self._worker_key(identity, exclusive_worker) if exclusive_worker is not None else None
            canonical, limit, source = self._pool(pool)
            previous = self._find(db, identity)
            if previous is not None:
                if previous["pool_id"] != canonical:
                    raise CapacityConflictError("shared lease belongs to a different physical pool")
                if worker_key is not None and previous["exclusive_worker"] != worker_key:
                    raise CapacityConflictError("shared lease belongs to a different worker binding")
                return _lease(previous)
            if worker_key is not None:
                self._require_free_worker(db, worker_key)
            if (
                not identity.workspace.is_dir()
                or self.root.is_relative_to(identity.workspace)
                or identity.workspace.is_relative_to(self.root)
            ):
                raise CapacityPolicyError("project workspace and private host capacity root must be separate")
            held = db.execute(
                "SELECT COUNT(*) FROM leases WHERE pool_id=? AND state!='released'", (canonical,)
            ).fetchone()[0]
            if held >= limit:
                raise CapacityExhaustedError(f"shared capacity exhausted: {canonical}")
            now = time.time()
            row = db.execute(
                "INSERT INTO leases(workspace,attempt_id,request_key,pool_id,limit_at_reservation,source,state,evidence_ref,created_at,updated_at,exclusive_worker) VALUES(?,?,?,?,?,?,'reserved',?,?,?,?) RETURNING *",
                (
                    str(identity.workspace),
                    identity.attempt_id,
                    identity.request_key,
                    canonical,
                    limit,
                    source,
                    source,
                    now,
                    now,
                    worker_key,
                ),
            ).fetchone()
            db.execute(
                "INSERT INTO transitions VALUES(?,?,'reserved',?,?)",
                (str(identity.workspace), identity.attempt_id, source, now),
            )
            return _lease(row)

    def _transition(
        self, identity: LeaseIdentity, state: LeaseState, evidence_ref: str, *, reserved_only: bool = False
    ) -> CapacityLease:
        evidence_ref = _text(evidence_ref)
        with self._transaction(write=True) as db:
            row = self._find(db, identity)
            if row is None:
                raise CapacityConflictError("unknown shared capacity lease")
            lease = _lease(row)
            if reserved_only and lease.state != "reserved":
                return lease
            key = (str(identity.workspace), identity.attempt_id)
            seen = db.execute(
                "SELECT 1 FROM transitions WHERE workspace=? AND attempt_id=? AND state=? AND evidence_ref=?",
                (*key, state, evidence_ref),
            ).fetchone()
            if seen or (lease.state == state == "released"):
                return lease
            if lease.state == "released":
                raise CapacityConflictError("released capacity lease is terminal")
            now = time.time()
            db.execute("INSERT INTO transitions VALUES(?,?,?,?,?)", (*key, state, evidence_ref, now))
            updated = db.execute(
                "UPDATE leases SET state=?,evidence_ref=?,updated_at=? WHERE workspace=? AND attempt_id=? RETURNING *",
                (state, evidence_ref, now, *key),
            ).fetchone()
            return _lease(updated)

    def occupy(self, identity: LeaseIdentity, *, evidence_ref: str) -> CapacityLease:
        return self._transition(identity, "occupied", evidence_ref)

    def mark_unknown(self, identity: LeaseIdentity, *, evidence_ref: str) -> CapacityLease:
        return self._transition(identity, "unknown", evidence_ref)

    def release(self, identity: LeaseIdentity, *, evidence_ref: str) -> CapacityLease:
        """Only the host that reconciled physical settlement supplies this proof."""
        return self._transition(identity, "released", evidence_ref)

    def release_reservation(self, identity: LeaseIdentity, *, evidence_ref: str) -> CapacityLease:
        """Project-only settlement cannot release a physical or uncertain consumer."""
        return self._transition(identity, "released", evidence_ref, reserved_only=True)

    def active_leases(self, pool: str | None = None) -> tuple[CapacityLease, ...]:
        """Host reconciliation also covers holds whose pool was removed from policy."""
        with self._transaction(write=False) as db:
            canonical = self._pool(pool)[0] if pool is not None else None
            rows = db.execute(
                "SELECT * FROM leases WHERE (? IS NULL OR pool_id=?) AND state!='released' ORDER BY workspace,attempt_id",
                (canonical, canonical),
            )
            return tuple(_lease(row) for row in rows)

    def snapshot(self, pool: str) -> CapacitySnapshot:
        with self._transaction(write=False) as db:
            canonical, limit, source = self._pool(pool)
            counts = dict(
                db.execute(
                    "SELECT state,COUNT(*) FROM leases WHERE pool_id=? AND state!='released' GROUP BY state",
                    (canonical,),
                )
            )
            return CapacitySnapshot(
                canonical,
                limit,
                source,
                counts.get("reserved", 0),
                counts.get("occupied", 0),
                counts.get("unknown", 0),
                max(0, limit - sum(counts.values())),
            )

    def projection(self, workspace: Path, attempt_ids: Sequence[str]) -> CapacityProjection:
        """Return shared counts and only the caller workspace's selected lease identities."""
        with self._transaction(write=False) as db:
            counts = {
                (pool, state): number
                for pool, state, number in db.execute(
                    "SELECT pool_id,state,COUNT(*) FROM leases WHERE state!='released' GROUP BY pool_id,state"
                )
            }
            pools = []
            configured, authority = _policy(self.root)
            for pool, limit, source in sorted(set(configured.values())):
                reserved, occupied, unknown = (
                    counts.get((pool, state), 0) for state in ("reserved", "occupied", "unknown")
                )
                pools.append(
                    CapacitySnapshot(
                        pool, limit, source, reserved, occupied, unknown, max(0, limit - reserved - occupied - unknown)
                    )
                )
            leases = {}
            for start in range(0, len(attempt_ids), 128):
                group = attempt_ids[start : start + 128]
                placeholders = ",".join("?" for _ in group)
                rows = db.execute(
                    f"SELECT * FROM leases WHERE workspace=? AND attempt_id IN ({placeholders})",
                    (str(workspace), *group),
                )
                leases.update((row["attempt_id"], _lease(row)) for row in rows)
            revision = db.execute("SELECT COALESCE(MAX(rowid),0) FROM transitions").fetchone()[0]
            realtime = None
            if authority:
                label, broker = authority
                binding = json.dumps([label, broker, self._root_id, self._database_id], separators=(",", ":")).encode(
                    "utf-8"
                )
                realtime = CapacityRealtimeBinding(hashlib.sha256(binding).hexdigest(), broker)
            return CapacityProjection(pools, leases, revision, realtime)
