"""Small program interfaces for the engineering runtime, independent of legacy runs."""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from dataclasses import asdict, dataclass
from pathlib import Path, PureWindowsPath
from typing import Any, Literal


@dataclass(frozen=True)
class RoleRunCommand:
    session_id: str
    role: Literal["pm", "chief_engineer", "director", "qa"]
    instruction: str
    workspace: Path
    workflow: Literal["direct", "collaborative"] = "direct"
    required_checks: tuple[str, ...] = ()
    research: dict[str, Any] | None = None
    # collaborative 的 PM/CE 建议。走 supplemental 通道（最后一条 user turn），
    # 不拼进 instruction：instruction 是首条 user，会被 prompt_budget 永久 pin。
    advice: tuple[str, ...] = ()
    # AGI 选中的 MCP 工具类别（由宿主代问一次轻量选择轮得到，缺省退回确定性规则）。
    mcp_categories: tuple[str, ...] = ()
    persistence_check: str | None = None


@dataclass(frozen=True)
class BrowserObservationConfig:
    """Host-selected read-only browser runtime, never a model-supplied grant."""

    executable: str
    python_executable: str
    python_paths: tuple[str, ...]
    require_visual_review: bool = False
    observation_mode: Literal["images", "dom"] = "images"

    def __post_init__(self) -> None:
        for value in (self.executable, self.python_executable, *self.python_paths):
            if not isinstance(value, str) or not value or "\0" in value or not Path(value).is_absolute():
                raise ValueError("browser runtime paths must be absolute non-empty strings")
        if type(self.require_visual_review) is not bool:
            raise ValueError("visual review requirement must be a boolean")
        if self.observation_mode not in ("images", "dom"):
            raise ValueError("browser observation mode must be images or dom")
        if self.observation_mode == "dom" and self.require_visual_review:
            raise ValueError("DOM-only browser observation cannot satisfy required visual review")


@dataclass(frozen=True)
class PermissionScope:
    read_roots: tuple[Path, ...]
    write_roots: tuple[Path, ...]
    enabled_tools: frozenset[str]
    network_allowed: bool
    browser: BrowserObservationConfig | None = None
    toolchain_bin_dirs: tuple[Path, ...] = ()
    toolchain_env: tuple[tuple[str, str], ...] = ()
    command_cache: Literal["disabled", "read_only", "read_write"] = "disabled"

    verification_fixture_sha256: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        fixture_paths: set[str] = set()
        for path, digest in self.verification_fixture_sha256:
            if (
                not isinstance(path, str)
                or not Path(path).is_absolute()
                or str(Path(path)) != path
                or ".." in Path(path).parts
                or "\0" in path
            ):
                raise ValueError("verification fixture must be a canonical absolute path")
            if path in fixture_paths or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
                raise ValueError("verification fixtures require distinct paths with lowercase SHA-256 digests")
            fixture_paths.add(path)
        cache_mode: object = self.command_cache
        if type(cache_mode) is not str or cache_mode not in ("disabled", "read_only", "read_write"):
            raise ValueError("command cache mode must be disabled, read_only or read_write")


@dataclass(frozen=True)
class RunLimits:
    deadline: float | None
    max_output_bytes: int
    max_tool_output_bytes: int


@dataclass(frozen=True)
class ImageObservation:
    """Bounded original image bytes produced by a trusted observation tool."""

    media_type: str
    data_base64: str
    width: int
    height: int
    sha256: str
    label: str

    def __post_init__(self) -> None:
        if self.media_type not in {"image/png", "image/jpeg"}:
            raise ValueError("unsupported observed image type")
        if any(type(value) is not int or not 1 <= value <= 4096 for value in (self.width, self.height)):
            raise ValueError("observed image dimensions are invalid")
        if not isinstance(self.label, str) or not self.label or len(self.label) > 256:
            raise ValueError("observed image label is invalid")
        if not isinstance(self.data_base64, str) or len(self.data_base64) > 1_400_000:
            raise ValueError("observed image bytes exceed the supported bound")
        try:
            raw = base64.b64decode(self.data_base64, validate=True)
        except (ValueError, binascii.Error) as error:
            raise ValueError("observed image is not valid base64") from error
        if not raw or len(raw) > 1_000_000 or hashlib.sha256(raw).hexdigest() != self.sha256:
            raise ValueError("observed image bytes do not match their integrity evidence")


@dataclass(frozen=True)
class ArtifactObservation:
    """Bounded original command output, identified and bound by the host."""

    artifact_ref: str
    name: str
    media_type: str
    data_base64: str
    sha256: str
    source_digest: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.artifact_ref, str) or re.fullmatch(r"artifact_[0-9a-f]{32}", self.artifact_ref) is None:
            raise ValueError("observed artifact reference is invalid")
        if (
            not isinstance(self.name, str)
            or not self.name
            or len(self.name) > 4096
            or "\\" in self.name
            or "\0" in self.name
            or self.name.startswith("/")
            or PureWindowsPath(self.name).drive
            or any(part in {"", ".", ".."} for part in self.name.split("/"))
        ):
            raise ValueError("observed artifact name must be a canonical relative file path")
        if self.media_type not in {"image/svg+xml", "text/html", "image/png", "image/jpeg"}:
            raise ValueError("unsupported observed artifact type")
        if self.source_digest is not None and (
            not isinstance(self.source_digest, str) or re.fullmatch(r"[0-9a-f]{64}", self.source_digest) is None
        ):
            raise ValueError("observed artifact source digest is invalid")
        if not isinstance(self.data_base64, str) or len(self.data_base64) > 1_333_336:
            raise ValueError("observed artifact bytes exceed the supported bound")
        try:
            raw = base64.b64decode(self.data_base64, validate=True)
        except (ValueError, binascii.Error) as error:
            raise ValueError("observed artifact is not valid base64") from error
        if len(raw) > 1_000_000 or hashlib.sha256(raw).hexdigest() != self.sha256:
            raise ValueError("observed artifact bytes do not match their integrity evidence")


@dataclass(frozen=True)
class ToolObservation:
    call_id: str
    tool: str
    ok: bool
    content: str
    exit_code: int | None
    interrupted: bool
    # A physically drained command deadline is a failed observation, not a
    # cancelled run or an unobserved effect. Missing historical values stay false.
    timed_out: bool = False
    images: tuple[ImageObservation, ...] = ()
    artifacts: tuple[ArtifactObservation, ...] = ()


def tool_observation_payload(observation: ToolObservation) -> dict[str, Any]:
    """Preserve historical nonvisual payloads while persisting real attachments."""
    payload = asdict(observation)
    if not observation.images:
        payload.pop("images")
    if not observation.artifacts:
        payload.pop("artifacts")
    return payload


@dataclass(frozen=True)
class RoleRunResult:
    session_id: str
    role: str
    text: str
    status: Literal["completed", "failed", "cancelled", "interrupted"]
    verification: Literal["passed", "failed", "not_run", "unknown"]
    checks: tuple[ToolObservation, ...]
