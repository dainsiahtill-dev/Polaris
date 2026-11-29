from __future__ import annotations

import json
from pathlib import Path

from polaris.cells.roles.runtime.internal.engineering_project_profile import (
    authorize_project_materials,
    detect_project_profile,
    profile_fingerprint,
    prompt_additions,
)


def test_detects_web_project_from_package_json(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(json.dumps({"name": "app"}), encoding="utf-8")
    profile = detect_project_profile(tmp_path)
    assert profile["schema_version"] == "project_profile.v1"
    assert profile["project_type"] == "web"
    assert "browser_observe" in profile["capabilities"]
    assert "browser_observe" in prompt_additions(profile)[0]["content"]


def test_detects_rust_project(tmp_path: Path) -> None:
    (tmp_path / "Cargo.toml").write_text("[package]\nname='x'", encoding="utf-8")
    assert detect_project_profile(tmp_path)["project_type"] == "rust"


def test_generic_project_has_no_capabilities(tmp_path: Path) -> None:
    profile = detect_project_profile(tmp_path)
    assert profile["project_type"] == "generic"
    assert profile["capabilities"] == []


def test_fingerprint_changes_with_type() -> None:
    one = {"project_type": "web", "signals": ["package.json"]}
    two = {"project_type": "rust", "signals": ["Cargo.toml"]}
    assert profile_fingerprint(one) != profile_fingerprint(two)


def test_binary_artifacts_are_signals(tmp_path: Path) -> None:
    binary = tmp_path / "target" / "release" / "app"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"\x7fELF")
    profile = detect_project_profile(tmp_path)
    assert "target/release/app" in profile["signals"]


def test_authorized_adapter_stays_and_ungranted_adapter_is_withheld(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    profile = detect_project_profile(tmp_path)
    withheld = authorize_project_materials(profile, ["read_file"])
    assert withheld["capabilities"] == []
    assert "browser_observe" not in withheld["guidance"]
    kept = authorize_project_materials(profile, ["browser_observe"])
    assert kept["capabilities"] == ["browser_observe"]
    assert "browser_observe" in kept["guidance"]
    reverse = {
        "project_type": "reverse_engineering",
        "capabilities": [],
        "mcp_hints": ["REA"],
        "guidance": "优先使用 REA",
    }
    assert authorize_project_materials(reverse, ["mcp__rea__disasm"])["mcp_hints"] == ["REA"]
