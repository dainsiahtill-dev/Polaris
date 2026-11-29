"""Host-owned, durable admission to physical capacity shared by project processes."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from polaris.kernelone.db import KernelSQLiteAdapterPort, SQLiteConnectOptions
from polaris.kernelone.fs.guarded_regular_file_snapshot import (
    GuardedRegularFileSnapshotError,
    guarded_compare_and_create_regular_file,
    guarded_compare_and_replace_regular_file,
    read_guarded_regular_file_snapshot,
)

LeaseState = Literal["reserved", "occupied", "unknown", "released"]
_POLICY = "policy.json"
_DATABASE = "capacity.sqlite3"
_OBSERVATION = "subscription-observation.json"
_INBOX = "subscription-inbox.json"
_OBSERVATION_BYTES = 16 * 1024
_UNITS = frozenset({"agent_slots", "requests", "tokens"})
SUBSCRIPTION_OBSERVATION_FRESH_SECONDS = 60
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


class CapacityRateLimitedError(ValueError):
    """This physical pool is throttled. Other pools keep their own slots."""


class CapacityDisabledError(ValueError):
    """This physical pool is disabled. Existing holds stay visible. Other pools keep their slots."""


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
class CapacitySubject:
    """A host hold on one model or role. Existing work stays visible. New reservations do not."""

    kind: Literal["model", "role"]
    subject_id: str
    source: str
    rate_limited: bool = False
    disabled: bool = False


@dataclass(frozen=True, slots=True)
class CapacitySnapshot:
    pool_id: str
    limit: int
    source: str
    reserved: int
    occupied: int
    unknown: int
    available: int
    rate_limited: bool = False
    aliases: tuple[str, ...] = ()
    disabled: bool = False
    external_holds: int = 0


@dataclass(frozen=True, slots=True)
class CapacityRealtimeBinding:
    scope_id: str
    broker_url: str


@dataclass(frozen=True, slots=True)
class SubscriptionObservation:
    """Host-recorded account remainder. This is not a live provider balance call."""

    unit: Literal["agent_slots", "requests", "tokens"]
    remainder: int
    observed_at: float
    source: str
    limit: int | None = None
    includes_local_commitments: bool = False
    counted_attempt_ids: tuple[str, ...] = ()
    pool_id: str | None = None


@dataclass(frozen=True, slots=True)
class CapacityProjection:
    pools: list[CapacitySnapshot]
    leases: dict[str, CapacityLease]
    revision: int
    realtime: CapacityRealtimeBinding | None
    subscription: SubscriptionObservation | None = None
    subscription_error: str | None = None
    commitments: tuple[tuple[str, str, float], ...] = ()
    subscriptions: tuple[SubscriptionObservation, ...] = ()
    subjects: tuple[CapacitySubject, ...] = ()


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


def _policy(root: Path) -> tuple[dict[str, tuple[str, int, str, bool, bool]], tuple[str, str] | None]:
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
            or set(document) - {"pools", "realtime", "subjects"}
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
        pools: dict[str, tuple[str, int, str, bool, bool]] = {}
        for name, spec in document["pools"].items():
            if (
                not isinstance(spec, dict)
                or {"limit", "source"} - spec.keys()
                or spec.keys() - {"limit", "source", "aliases", "rate_limited", "disabled"}
            ):
                raise ValueError("invalid host pool")
            limit, source, aliases = spec["limit"], _text(spec["source"]), spec.get("aliases", [])
            rate_limited = spec.get("rate_limited", False)
            disabled = spec.get("disabled", False)
            if (
                type(limit) is not int
                or not 0 <= limit <= 2**31 - 1
                or not isinstance(aliases, list)
                or type(rate_limited) is not bool
                or type(disabled) is not bool
            ):
                raise ValueError("invalid host limit, aliases, or rate limit")
            record = (_text(name), limit, source, rate_limited, disabled)
            for label in (name, *aliases):
                if _text(label) in pools:
                    raise ValueError("ambiguous physical pool or alias")
                pools[label] = record
        return pools, binding, _subjects(document.get("subjects", []))
    except (OSError, GuardedRegularFileSnapshotError, ValueError) as exc:
        raise CapacityPolicyError(f"invalid host capacity policy: {exc}") from exc




def _subjects(raw: object) -> tuple[CapacitySubject, ...]:
    if type(raw) is not list or len(raw) > 64:
        raise ValueError("invalid host capacity subjects")
    seen: set[tuple[str, str]] = set()
    parsed: list[CapacitySubject] = []
    allowed_roles = {"director", "pm", "chief_engineer", "qa"}
    for item in raw:
        if (
            not isinstance(item, dict)
            or {"kind", "id", "source"} - item.keys()
            or item.keys() - {"kind", "id", "source", "disabled", "rate_limited"}
        ):
            raise ValueError("invalid host capacity subject")
        kind, subject_id, source = item["kind"], _text(item["id"]), _text(item["source"])
        disabled = item.get("disabled", False)
        rate_limited = item.get("rate_limited", False)
        if (
            kind not in {"model", "role"}
            or type(disabled) is not bool
            or type(rate_limited) is not bool
            or not (disabled or rate_limited)
            or len(subject_id) > 128
            or any(ch.isspace() for ch in subject_id)
            or (kind == "role" and subject_id not in allowed_roles)
            or (kind == "model" and (subject_id.count("/") != 1 or subject_id.startswith("/") or subject_id.endswith("/")))
        ):
            raise ValueError("invalid host capacity subject")
        key = (kind, subject_id)
        if key in seen:
            raise ValueError("duplicate host capacity subject")
        seen.add(key)
        parsed.append(CapacitySubject(kind, subject_id, source, rate_limited, disabled))
    return tuple(parsed)


def subject_row(subject: CapacitySubject) -> dict[str, Any]:
    """Public projection. A release time is omitted unless a future host field actually provides one."""
    label = "模型" if subject.kind == "model" else "角色"
    state = "已停用" if subject.disabled else "限流"
    return {
        "kind": subject.kind,
        "id": subject.subject_id,
        "source": subject.source,
        "disabled": subject.disabled,
        "rate_limited": subject.rate_limited,
        "dispatchable": 0,
        "dispatchable_source": f"该{label}{state}，新增可派数为 0",
    }


def _alias_labels(configured: dict[str, tuple[str, int, str, bool, bool]], canonical: str) -> tuple[str, ...]:
    return tuple(sorted(label for label, record in configured.items() if record[0] == canonical and label != canonical))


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


def _count(value: object, *, name: str) -> int:
    if type(value) is not int or value < 0 or value > 2**31 - 1:
        raise ValueError(f"invalid subscription {name}")
    return value


def _parse_subscription(payload: Mapping[str, Any]) -> SubscriptionObservation:
    allowed = {
        "unit",
        "remainder",
        "observed_at",
        "source",
        "limit",
        "includes_local_commitments",
        "counted_attempt_ids",
        "pool_id",
    }
    if not isinstance(payload, dict) or set(payload) - allowed or {"unit", "remainder", "observed_at", "source"} - set(payload):
        raise ValueError("invalid subscription observation")
    raw_unit = payload["unit"]
    if raw_unit == "agent_slots":
        unit: Literal["agent_slots", "requests", "tokens"] = "agent_slots"
    elif raw_unit == "requests":
        unit = "requests"
    elif raw_unit == "tokens":
        unit = "tokens"
    else:
        raise ValueError("invalid subscription unit")
    observed = payload["observed_at"]
    if type(observed) not in (int, float) or type(observed) is bool or not (observed == observed) or observed in (float("inf"), float("-inf")):
        raise ValueError("invalid subscription observation time")
    includes = payload.get("includes_local_commitments", False)
    counted = payload.get("counted_attempt_ids", [])
    if type(includes) is not bool or not isinstance(counted, list) or len(counted) > 256:
        raise ValueError("invalid subscription commitment record")
    identities = tuple(_text(item) for item in counted)
    if len(set(identities)) != len(identities):
        raise ValueError("duplicate counted subscription commitment")
    limit = payload.get("limit")
    pool = payload.get("pool_id")
    return SubscriptionObservation(
        unit,
        _count(payload["remainder"], name="remainder"),
        float(observed),
        _text(payload["source"]),
        None if limit is None else _count(limit, name="limit"),
        includes,
        identities,
        None if pool is None else _text(pool),
    )


def _subscription_readings(observation: CapacityProjection) -> tuple[SubscriptionObservation, ...]:
    if observation.subscriptions:
        return observation.subscriptions
    if observation.subscription is not None:
        return (observation.subscription,)
    return ()


def subscription_dispatchable(
    observation: CapacityProjection,
    now: float,
    *,
    fresh_seconds: float = SUBSCRIPTION_OBSERVATION_FRESH_SECONDS,
) -> tuple[int | None, int | None, list[dict[str, str]], dict[str, int], dict[str, str], dict[str, str]]:
    """Confirm agent slots from host readings. A reading confirms only its own pool."""
    readings = _subscription_readings(observation)
    if len(observation.pools) > 1 or len(readings) > 1:
        return _dispatchable_by_pool(observation, readings, now, fresh_seconds=fresh_seconds)
    reading = readings[0] if readings else observation.subscription
    if observation.subscription_error:
        reason = observation.subscription_error
        return None, None, [
            {"field": "subscription_limit", "source": reason},
            {"field": "dispatchable", "source": reason},
        ], {}, {}, {}
    if reading is None:
        return None, None, [
            {"field": "subscription_limit", "source": "宿主资源上限不提供订阅账户余额"},
            {"field": "dispatchable", "source": "账户余量未披露，不能确认可派数"},
        ], {}, {}, {}
    if reading.unit != "agent_slots":
        return None, None, [
            {"field": "subscription_limit", "source": "供应商只报告请求数或 token 额度，Agent 上限未披露"},
            {"field": "dispatchable", "source": "账户余量单位不是 Agent 名额，不能确认可派数"},
        ], {}, {}, {}
    age_known = reading.observed_at == reading.observed_at and reading.observed_at not in (float("inf"), float("-inf"))
    if not age_known or reading.observed_at > now + 2 or now - reading.observed_at > fresh_seconds:
        reason = "订阅余量观测已过期，不能确认可派数"
        return None, None, [
            {"field": "subscription_limit", "source": reason},
            {"field": "dispatchable", "source": reason},
        ], {}, {}, {}
    scoped = _canonical_pool_id(reading.pool_id, observation.pools)
    pools = [pool for pool in observation.pools if scoped is None or pool.pool_id == scoped]
    rows = [row for row in observation.commitments if scoped is None or row[1] == scoped]
    holds = sum(pool.reserved + pool.occupied + pool.unknown for pool in pools)
    if scoped is not None and not pools:
        reason = "订阅观测指向未声明的资源池，不能确认可派数"
    elif len(rows) != holds:
        reason = "本地承诺时点无法核对，不能确认可派数"
    elif reading.limit is not None and reading.remainder > reading.limit:
        reason = "订阅余量与 Agent 上限不一致，不能确认可派数"
    else:
        reason = ""
    if reason:
        return None, None, [
            {"field": "subscription_limit", "source": reason},
            {"field": "dispatchable", "source": reason},
        ], {}, {}, {}
    assert reading is not None
    counted = set(reading.counted_attempt_ids)
    uncounted = sum(
        1
        for attempt_id, _pool, created_at in rows
        if attempt_id not in counted and not (reading.includes_local_commitments and created_at <= reading.observed_at)
    )
    adjusted = max(0, reading.remainder - uncounted)
    dispatchable = min(sum(pool.available for pool in pools), adjusted)
    unknown: list[dict[str, str]] = []
    limit = reading.limit
    if limit is None:
        unknown.append({"field": "subscription_limit", "source": "账户观测没有给出 Agent 上限"})
    numbers = (
        {pool.pool_id: min(pool.available, adjusted) for pool in pools}
        if scoped is not None or len(observation.pools) == 1
        else {}
    )
    reasons: dict[str, str] = {}
    sources: dict[str, str] = {}
    if scoped is None and len(observation.pools) > 1:
        reasons = {pool.pool_id: "账户余量未按资源池拆分，不能确认该池可派数" for pool in observation.pools}
        unknown.append({"field": "dispatchable", "source": "账户余量未按资源池拆分，不能确认可派数"})
        dispatchable = None
    elif scoped is not None:
        dispatchable = numbers[scoped]
        sources[scoped] = reading.source
        reasons = {
            pool.pool_id: "账户余量未覆盖该资源池，不能确认该池可派数"
            for pool in observation.pools
            if pool.pool_id != scoped
        }
        if reasons:
            unknown.append({"field": "dispatchable", "source": "账户余量未覆盖全部资源池，不能确认可派数"})
            dispatchable = None
    elif len(observation.pools) == 1 and observation.pools[0].pool_id in numbers:
        sources[observation.pools[0].pool_id] = reading.source
    return limit, dispatchable, unknown, numbers, reasons, sources


def _canonical_pool_id(name: str | None, pools: Sequence[CapacitySnapshot]) -> str | None:
    if name is None:
        return None
    matches = [pool.pool_id for pool in pools if pool.pool_id == name or name in pool.aliases]
    return matches[0] if len(matches) == 1 else name


def _reading_block(reading: SubscriptionObservation, now: float, fresh_seconds: float) -> str:
    if reading.unit != "agent_slots":
        return "账户余量单位不是 Agent 名额，不能确认可派数"
    age_known = reading.observed_at == reading.observed_at and reading.observed_at not in (float("inf"), float("-inf"))
    if not age_known or reading.observed_at > now + 2 or now - reading.observed_at > fresh_seconds:
        return "订阅余量观测已过期，不能确认可派数"
    if reading.limit is not None and reading.remainder > reading.limit:
        return "订阅余量与 Agent 上限不一致，不能确认可派数"
    return ""


def _adjusted_slots(
    reading: SubscriptionObservation, pools: list[CapacitySnapshot], rows: list[tuple[str, str, float]]
) -> tuple[int, str]:
    holds = sum(pool.reserved + pool.occupied + pool.unknown for pool in pools)
    if reading.pool_id is not None and not pools:
        return 0, "订阅观测指向未声明的资源池，不能确认可派数"
    if len(rows) != holds:
        return 0, "本地承诺时点无法核对，不能确认可派数"
    counted = set(reading.counted_attempt_ids)
    uncounted = sum(
        1
        for attempt_id, _pool, created_at in rows
        if attempt_id not in counted and not (reading.includes_local_commitments and created_at <= reading.observed_at)
    )
    return max(0, reading.remainder - uncounted), ""


def _dispatchable_by_pool(
    observation: CapacityProjection,
    readings: tuple[SubscriptionObservation, ...],
    now: float,
    *,
    fresh_seconds: float,
) -> tuple[int | None, int | None, list[dict[str, str]], dict[str, int], dict[str, str], dict[str, str]]:
    """Each pool consumes only a fresh agent-slot reading named for that pool."""
    if observation.subscription_error:
        reason = observation.subscription_error
        return None, None, [
            {"field": "subscription_limit", "source": reason},
            {"field": "dispatchable", "source": reason},
        ], {}, {}, {}
    if not readings:
        return None, None, [
            {"field": "subscription_limit", "source": "宿主资源上限不提供订阅账户余额"},
            {"field": "dispatchable", "source": "账户余量未披露，不能确认可派数"},
        ], {}, {}, {}
    declared = {pool.pool_id: pool for pool in observation.pools}
    fresh: dict[str | None, SubscriptionObservation] = {}
    blocked: dict[str, str] = {}
    ambiguous: set[str] = set()
    for reading in readings:
        block = _reading_block(reading, now, fresh_seconds)
        key = _canonical_pool_id(reading.pool_id, observation.pools)
        if block:
            if key is not None:
                blocked[key] = block
            continue
        if key in fresh:
            ambiguous.add(key)
            fresh.pop(key, None)
            continue
        if key in ambiguous:
            continue
        fresh[key] = reading
    unscoped = fresh.get(None)
    if len(declared) == 1 and unscoped is not None and next(iter(declared)) not in fresh:
        fresh[next(iter(declared))] = unscoped
        unscoped = None
    if len(declared) > 1 and unscoped is not None and all(pool_id not in fresh for pool_id in declared):
        reasons = {pool_id: "账户余量未按资源池拆分，不能确认该池可派数" for pool_id in declared}
        unknown = [{"field": "dispatchable", "source": "账户余量未按资源池拆分，不能确认可派数"}]
        if unscoped.limit is None:
            unknown.append({"field": "subscription_limit", "source": "账户观测没有给出 Agent 上限"})
        return unscoped.limit, None, unknown, {}, reasons, {}
    numbers: dict[str, int] = {}
    reasons: dict[str, str] = {}
    for pool_id, pool in declared.items():
        if pool_id in ambiguous:
            reasons[pool_id] = "同一物理池有多份账户读数，不能确认该池可派数"
            continue
        if pool_id in blocked and pool_id not in fresh:
            reasons[pool_id] = blocked[pool_id]
            continue
        reading = fresh.get(pool_id)
        if reading is None:
            reasons[pool_id] = (
                "账户余量未按资源池拆分，不能确认该池可派数"
                if unscoped is not None
                else "账户余量未覆盖该资源池，不能确认该池可派数"
            )
            continue
        rows = [row for row in observation.commitments if reading.pool_id is None or row[1] == pool_id]
        adjusted, block = _adjusted_slots(reading, [pool], rows)
        if block:
            reasons[pool_id] = block
            continue
        numbers[pool_id] = min(pool.available, adjusted)
    sources = {pool_id: fresh[pool_id].source for pool_id in numbers}
    if declared and len(numbers) == len(declared):
        limits = [fresh[pool_id].limit for pool_id in declared]
        limit = None if any(item is None for item in limits) else sum(item for item in limits if item is not None)
        unknown = []
        if limit is None:
            unknown.append({"field": "subscription_limit", "source": "账户观测没有给出 Agent 上限"})
        return limit, sum(numbers.values()), unknown, numbers, {}, sources
    source = (
        "账户余量未按资源池拆分，不能确认可派数"
        if unscoped is not None and not numbers
        else "账户余量未覆盖全部资源池，不能确认可派数"
    )
    return None, None, [{"field": "dispatchable", "source": source}], numbers, reasons, sources


def _subscription_document(observation: SubscriptionObservation) -> dict[str, Any]:
    document: dict[str, Any] = {
        "unit": observation.unit,
        "remainder": observation.remainder,
        "observed_at": observation.observed_at,
        "source": observation.source,
        "includes_local_commitments": observation.includes_local_commitments,
        "counted_attempt_ids": list(observation.counted_attempt_ids),
    }
    if observation.limit is not None:
        document["limit"] = observation.limit
    if observation.pool_id is not None:
        document["pool_id"] = observation.pool_id
    return document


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

    def _pool(self, name: str) -> tuple[str, int, str, bool, bool]:
        try:
            return _policy(self.root)[0][_text(name)]
        except KeyError as exc:
            raise CapacityPolicyError("shared capacity pool is not declared by the host") from exc

    def canonical_pool(self, name: str) -> str:
        return self._pool(name)[0]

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
        self.ingest_subscription_inbox()
        with self._transaction(write=True) as db:
            self._worker_schema(db)
            worker_key = self._worker_key(identity, exclusive_worker) if exclusive_worker is not None else None
            canonical, limit, source, rate_limited, disabled = self._pool(pool)
            previous = self._find(db, identity)
            if previous is not None:
                if previous["pool_id"] != canonical:
                    raise CapacityConflictError("shared lease belongs to a different physical pool")
                if worker_key is not None and previous["exclusive_worker"] != worker_key:
                    raise CapacityConflictError("shared lease belongs to a different worker binding")
                return _lease(previous)
            if disabled:
                raise CapacityDisabledError(f"shared capacity disabled: {canonical}")
            if rate_limited:
                raise CapacityRateLimitedError(f"shared capacity rate limited: {canonical}")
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
            _limit, dispatchable, _unknown, numbers, _reasons, _sources = subscription_dispatchable(
                self._account_projection(db), time.time()
            )
            pool_slots = numbers.get(canonical)
            if pool_slots == 0 or (canonical not in numbers and dispatchable == 0):
                raise CapacityExhaustedError("capacity exhausted")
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
            canonical, limit, source, rate_limited, disabled = self._pool(pool)
            counts = dict(
                db.execute(
                    "SELECT state,COUNT(*) FROM leases WHERE pool_id=? AND state!='released' GROUP BY state",
                    (canonical,),
                )
            )
            configured, _authority, subjects = _policy(self.root)
            return CapacitySnapshot(
                canonical,
                limit,
                source,
                counts.get("reserved", 0),
                counts.get("occupied", 0),
                counts.get("unknown", 0),
                max(0, limit - sum(counts.values())),
                rate_limited,
                _alias_labels(configured, canonical),
                disabled,
            )

    def ingest_subscription_inbox(self) -> str:
        """Promote a host-supplied reading into the guarded observation.

        A missing inbox writes nothing. A host allocation source is not an account
        remainder. This method does not call a provider balance API.
        """
        inbox = self.root / _INBOX
        if not inbox.exists():
            return "absent"
        try:
            raw = inbox.read_bytes()
            if len(raw) > _OBSERVATION_BYTES:
                raise ValueError("subscription inbox exceeds the observation limit")
            document = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
            if isinstance(document, dict) and set(document) == {"readings"}:
                items = document["readings"]
            else:
                items = [document]
            if not isinstance(items, list) or not items or len(items) > 64:
                raise ValueError("invalid subscription inbox")
            configured, _authority, _subjects = _policy(self.root)
            allocation_sources = {record[2] for record in configured.values()}
            parsed = [_parse_subscription(item) for item in items]
            if any(item.source in allocation_sources for item in parsed):
                raise ValueError("host allocation is not an account reading")
            for item in items:
                self.record_subscription_observation(item)
            return "recorded"
        except (OSError, CapacityPolicyError, GuardedRegularFileSnapshotError, ValueError, UnicodeError, json.JSONDecodeError):
            return "unreadable"

    def record_subscription_observation(self, payload: Mapping[str, Any]) -> SubscriptionObservation:
        """Record one host reading. A pool reading does not erase another pool's reading."""
        observation = _parse_subscription(payload)
        current, error = self._read_subscriptions()
        kept = [] if error else [item for item in current if item.pool_id != observation.pool_id]
        kept.append(observation)
        kept.sort(key=lambda item: (item.pool_id is not None, item.pool_id or ""))
        if len(kept) == 1 and kept[0].pool_id is None:
            body = _subscription_document(kept[0])
        else:
            body = {"readings": [_subscription_document(item) for item in kept]}
        content = json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")
        path = self.root / _OBSERVATION
        if path.exists():
            expected = read_guarded_regular_file_snapshot(self.root, _OBSERVATION, _OBSERVATION_BYTES)
            guarded_compare_and_replace_regular_file(self.root, expected, content, max_bytes=_OBSERVATION_BYTES)
        else:
            guarded_compare_and_create_regular_file(self.root, _OBSERVATION, content, max_bytes=_OBSERVATION_BYTES)
        os.chmod(path, 0o600)
        _private(path)
        return observation

    def _read_subscriptions(self) -> tuple[tuple[SubscriptionObservation, ...], str | None]:
        path = self.root / _OBSERVATION
        if not path.exists():
            return (), None
        try:
            _private(path)
            snapshot = read_guarded_regular_file_snapshot(self.root, _OBSERVATION, _OBSERVATION_BYTES)
            document = json.loads(snapshot.content.decode("utf-8"), object_pairs_hook=_unique_object)
            if isinstance(document, dict) and set(document) == {"readings"}:
                raw = document["readings"]
                if not isinstance(raw, list) or not raw or len(raw) > 64:
                    raise ValueError("invalid subscription observation")
                parsed = tuple(_parse_subscription(item) for item in raw)
                if len({item.pool_id for item in parsed}) != len(parsed):
                    raise ValueError("duplicate subscription pool")
                return parsed, None
            return (_parse_subscription(document),), None
        except (OSError, CapacityPolicyError, GuardedRegularFileSnapshotError, ValueError, UnicodeError, json.JSONDecodeError):
            return (), "订阅余量观测无法读取，不能确认可派数"

    def _account_projection(self, db: sqlite3.Connection) -> CapacityProjection:
        """Build the account reading from the caller's already open transaction."""
        counts = {
            (pool, state): number
            for pool, state, number in db.execute(
                "SELECT pool_id,state,COUNT(*) FROM leases WHERE state!='released' GROUP BY pool_id,state"
            )
        }
        configured, _authority, subjects = _policy(self.root)
        pools = []
        for pool, limit, source, rate_limited, disabled in sorted(set(configured.values())):
            reserved, occupied, unknown = (counts.get((pool, state), 0) for state in ("reserved", "occupied", "unknown"))
            pools.append(
                CapacitySnapshot(
                    pool, limit, source, reserved, occupied, unknown,
                    max(0, limit - reserved - occupied - unknown), rate_limited,
                    _alias_labels(configured, pool),
                    disabled,
                )
            )
        commitments = tuple(
            (row["attempt_id"], row["pool_id"], float(row["created_at"]))
            for row in db.execute(
                "SELECT attempt_id, pool_id, created_at FROM leases WHERE state!='released' ORDER BY attempt_id"
            )
        )
        readings, subscription_error = self._read_subscriptions()
        subscription = readings[0] if len(readings) == 1 else None
        return CapacityProjection(pools, {}, 0, None, subscription, subscription_error, commitments, readings, subjects)

    def projection(self, workspace: Path, attempt_ids: Sequence[str]) -> CapacityProjection:
        """Return shared counts and only the caller workspace's selected lease identities."""
        self.ingest_subscription_inbox()
        readings, subscription_error = self._read_subscriptions()
        subscription = readings[0] if len(readings) == 1 else None
        with self._transaction(write=False) as db:
            counts = {
                (pool, state): number
                for pool, state, number in db.execute(
                    "SELECT pool_id,state,COUNT(*) FROM leases WHERE state!='released' GROUP BY pool_id,state"
                )
            }
            pools = []
            configured, authority, subjects = _policy(self.root)
            external_holds = {
                pool_id: number
                for pool_id, number in db.execute(
                    "SELECT pool_id, COUNT(*) FROM leases WHERE state!='released' AND workspace!=? GROUP BY pool_id",
                    (str(workspace),),
                )
            }
            for pool, limit, source, rate_limited, disabled in sorted(set(configured.values())):
                reserved, occupied, unknown = (
                    counts.get((pool, state), 0) for state in ("reserved", "occupied", "unknown")
                )
                pools.append(
                    CapacitySnapshot(
                        pool,
                        limit,
                        source,
                        reserved,
                        occupied,
                        unknown,
                        max(0, limit - reserved - occupied - unknown),
                        rate_limited,
                        _alias_labels(configured, pool),
                        disabled,
                        external_holds.get(pool, 0),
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
            commitments = tuple(
                (row["attempt_id"], row["pool_id"], float(row["created_at"]))
                for row in db.execute(
                    "SELECT attempt_id, pool_id, created_at FROM leases WHERE state!='released' ORDER BY attempt_id"
                )
            )
            return CapacityProjection(
                pools, leases, revision, realtime, subscription, subscription_error, commitments, readings, subjects
            )
