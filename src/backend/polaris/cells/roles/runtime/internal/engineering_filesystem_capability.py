"""Explicit workspace IO hypothesis. Absence of a timeout is not assumed safe."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_HYPOTHESIS_ID = "workspace_io_bounded"
_CLAIM = "io_calls_return_or_fail_within_bound"
_UNBOUNDED_FSTYPES = frozenset({"9p"})


def _unescape(value: str) -> str:
    return (
        value.replace("\\040", " ")
        .replace("\\011", "\t")
        .replace("\\012", "\n")
        .replace("\\134", "\\")
    )


def _absolute(path: Path) -> str:
    text = str(path)
    if os.path.isabs(text):
        return os.path.normpath(text)
    return os.path.normpath(os.path.join(os.getcwd(), text))


def _mounts(mountinfo: str) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    for line in mountinfo.splitlines():
        if " - " not in line:
            continue
        left, right = line.split(" - ", 1)
        left_fields = left.split()
        right_fields = right.split()
        if len(left_fields) < 5 or not right_fields:
            continue
        found.append(
            {
                "mount_point": _unescape(left_fields[4]),
                "fstype": right_fields[0],
                "source": _unescape(right_fields[1]) if len(right_fields) > 1 else "",
                "options": left_fields[5] if len(left_fields) > 5 else "",
            }
        )
    return found


def _covers(mount_point: str, path: str) -> bool:
    if mount_point == "/":
        return path.startswith("/")
    return path == mount_point or path.startswith(mount_point.rstrip("/") + "/")


def classify_mountinfo(path: Path, mountinfo: str) -> dict[str, Any]:
    """Classify a path from already-read mountinfo. Do not stat the path."""
    target = _absolute(path)
    match = None
    for mount in _mounts(mountinfo):
        point = mount["mount_point"]
        if _covers(point, target) and (match is None or len(point) > len(match["mount_point"])):
            match = mount
    payload: dict[str, Any] = {
        "hypothesis_id": _HYPOTHESIS_ID,
        "claim": _CLAIM,
        "path": target,
    }
    if match is None:
        payload.update(status="unknown", io_timeout_enforced="unknown", fstype=None)
        return payload
    unbounded = match["fstype"] in _UNBOUNDED_FSTYPES or "drvfs" in match["source"].lower() or "drvfs" in match[
        "options"
    ].lower()
    payload.update(
        fstype=match["fstype"],
        mount_point=match["mount_point"],
        source=match["source"],
        io_timeout_enforced="false" if unbounded else "unknown",
        status="unsupported" if unbounded else "unverified",
    )
    return payload


def read_filesystem_capability(path: Path) -> dict[str, Any]:
    """Read procfs mountinfo only. A workspace stat can enter uninterruptible IO."""
    try:
        mountinfo = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
    except OSError as error:
        return {
            "hypothesis_id": _HYPOTHESIS_ID,
            "claim": _CLAIM,
            "path": _absolute(path),
            "status": "unknown",
            "io_timeout_enforced": "unknown",
            "fstype": None,
            "error": type(error).__name__,
        }
    return classify_mountinfo(path, mountinfo)


def stall_breach_payload(
    *, idle_seconds: float, timeout_seconds: float, capability: Mapping[str, Any] | None
) -> dict[str, Any]:
    recorded = dict(capability) if capability is not None else {"status": "not_asserted"}
    status = recorded.get("status")
    if capability is None or status == "not_asserted":
        breach = "capability_not_asserted"
    elif status == "unsupported":
        breach = "known_unbounded_io"
    else:
        breach = "progress_idle_without_proven_io_bound"
    return {
        "idle_seconds": round(idle_seconds, 1),
        "timeout_seconds": timeout_seconds,
        "hypothesis_id": _HYPOTHESIS_ID,
        "hypothesis_breached": True,
        "breach": breach,
        "capability": recorded,
    }


def record_host_stall(record: Mapping[str, Any]) -> Path:
    """Append one stall fact on the host ledger, outside the project workspace."""
    from polaris.bootstrap.engineering_runtime import host_shared_capacity_root

    root = host_shared_capacity_root()
    root.mkdir(parents=True, exist_ok=True)
    root.chmod(0o700)
    path = root / "stall-journal.jsonl"
    line = json.dumps(dict(record), ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    descriptor = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    try:
        os.write(descriptor, (line + "\n").encode("utf-8"))
    finally:
        os.close(descriptor)
    return path
