"""Filesystem capability is an explicit hypothesis, not a default."""

from __future__ import annotations

from pathlib import Path

from polaris.cells.roles.runtime.internal.engineering_filesystem_capability import (
    classify_mountinfo,
    stall_breach_payload,
)

_MOUNTINFO = """\
60 44 8:48 / / rw,relatime - ext4 /dev/sdd rw,data=ordered
78 60 0:49 / /mnt/c rw,noatime - 9p C:\\134 rw,aname=drvfs;path=C:\\;uid=1000
55 60 0:32 / /mnt/wsl rw,relatime - tmpfs none rw
"""


def test_drvfs_ninep_is_an_unsupported_timeout_claim() -> None:
    claim = classify_mountinfo(Path("/mnt/c/Users/project"), _MOUNTINFO)
    assert claim["hypothesis_id"] == "workspace_io_bounded"
    assert claim["claim"] == "io_calls_return_or_fail_within_bound"
    assert claim["fstype"] == "9p"
    assert claim["mount_point"] == "/mnt/c"
    assert claim["io_timeout_enforced"] == "false"
    assert claim["status"] == "unsupported"


def test_local_filesystem_is_unverified_not_assumed_bounded() -> None:
    claim = classify_mountinfo(Path("/home/dains/Documents/polaris"), _MOUNTINFO)
    assert claim["fstype"] == "ext4"
    assert claim["mount_point"] == "/"
    assert claim["io_timeout_enforced"] == "unknown"
    assert claim["status"] == "unverified"
    assert claim["status"] != "supported"


def test_missing_mount_stays_unknown() -> None:
    claim = classify_mountinfo(Path("/home/dains/Documents/polaris"), "")
    assert claim["status"] == "unknown"
    assert claim["io_timeout_enforced"] == "unknown"
    assert "fstype" not in claim or claim["fstype"] is None


def test_stall_on_unbounded_filesystem_names_the_known_breach() -> None:
    capability = classify_mountinfo(Path("/mnt/c/Spore"), _MOUNTINFO)
    payload = stall_breach_payload(idle_seconds=901.2, timeout_seconds=900, capability=capability)
    assert payload["hypothesis_breached"] is True
    assert payload["breach"] == "known_unbounded_io"
    assert payload["capability"]["status"] == "unsupported"


def test_stall_without_assertion_is_visible() -> None:
    payload = stall_breach_payload(idle_seconds=30, timeout_seconds=10, capability=None)
    assert payload["breach"] == "capability_not_asserted"
    assert payload["capability"] == {"status": "not_asserted"}
