"""Small engineering tool surface over KFS and physically owned command execution."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import inspect
import json
import mimetypes
import os
import re
import shlex
import subprocess
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from polaris.cells.roles.runtime.internal.engineering_acceptance import (
    ClauseFinding,
    ClauseMatchResult,
    match_clause_findings,
    normalize_clause_findings,
)
from polaris.cells.roles.runtime.internal.engineering_execution_policy import (
    CommandExecutionPolicy,
    resolve_execution_policy,
)
from polaris.cells.roles.runtime.public.contracts.engineering_run import PermissionScope, RunLimits, ToolObservation
from polaris.infrastructure.storage.local_fs_adapter import LocalFileSystemAdapter
from polaris.kernelone.exceptions import PathSecurityError
from polaris.kernelone.fs import GuardedRegularFileSnapshotError
from polaris.kernelone.fs.runtime import KernelFileSystem
from polaris.kernelone.llm.toolkit.tool_normalization import normalize_tool_arguments_from_snapshot
from polaris.kernelone.process import (
    CommandCacheUnavailableError,
    CommandOutputCapture,
    resolve_command_cache,
    resolve_toolchain_bin_dirs,
)
from polaris.kernelone.process.process_tree import (
    ProcessTreeCancelledError,
    ProcessTreeDrainError,
    ProcessTreeRunControl,
    run_process_tree_safe,
)
from polaris.kernelone.process.sandbox import WorkspaceSandboxUnavailableError, build_workspace_sandbox_argv
from polaris.kernelone.tool_execution.contracts import frozen_node_to_value
from polaris.kernelone.tool_execution.tool_spec_registry import ToolSpecRegistry

ENGINEERING_TOOLS = frozenset(
    {"read_file", "read_command_result", "repo_tree", "repo_rg", "write_file", "edit_file", "execute_command"}
)
COMMAND_TIMEOUT_DEFAULT = 30
COMMAND_TIMEOUT_MINIMUM = 1
COMMAND_TIMEOUT_MAXIMUM = 120
_REPO_RG_KEYS = frozenset({"pattern", "paths", "path", "max_results", "glob", "context_lines", "case_sensitive"})
_EXIT_MASKING_SUFFIX = re.compile(r"(?:;|\|\|)\s*(?:true|/bin/true|echo\b.*|printf\b.*|exit\s+0)\s*$")
# A decomposed goal is ruled on through its clause matrix, so a partial matrix
# is sent back. Real runs showed the small reviewer being rejected 86% of the
# time and looping until the QA budget ran out; two corrective attempts are
# enough to teach the numbered form, and a later partial matrix is then graded
# honestly as unknown instead of burning the whole frame.
_MAX_COVERAGE_REJECTS = 2


_PLACEHOLDER_EVIDENCE = {
    "review not started",
    "review not yet performed",
    "placeholder",
    "placeholder - review not yet performed",
    "not reviewed",
    "pending review",
    "pending source review",
    "todo",
    "n/a",
    "none",
    "unknown",
}

# 明确声明"还没查完"的措辞。下表来自 83 个真实 run 里被宿主接受、却让整轮停在
# unknown 的 QA 报告原文（全量审计 2026-11-25），不是凭感觉列的。
# 这类文字必须退回继续取证，不能作为裁决。
_NON_DECISION_MARKERS = (
    "no approval decision",
    "no decision yet",
    "no verdict yet",
    "not yet ruled",
    "not yet read",
    "investigation in progress",
    "review in progress",
    "no evidence collected",
    "no verification performed yet",
    "exploration turn",
    "starting qa review",
    "starting review",
    "beginning qa review",
    "beginning review",
    "initial probe",
    "initial orientation",
    "provisional placeholder",
    "provisional ruling",
    "orientation only",
    "initial placeholder",
    "interim placeholder",
    "interim ruling",
    "interim: ",
    "provisional qa pass",
    "probing available",
    "re-establishing workspace",
    "i have not yet",
    "need to read",
    "will read",
    "pending evidence",
    "pending browser verification",
    "pending source and browser verification",
    "pending verification",
    # L1-03 实测新增：QA 读完源码后仍回"正在读/初步探针/裁决前"
    "reading source",
    "before ruling",
    "preliminary observation",
    "continuing review",
    "reading artifacts",
    "provisional: reading",
    "reading source next",
    "pending review of",
    "source reads pending",
)


def _is_placeholder_evidence(text: str) -> bool:
    """A stock placeholder is not an observation.

    Real runs show the small reviewer handing back ``Review not started.`` for
    every clause after having read the source and run the checks, which ends the
    run on a canned rejection instead of a finding.
    """

    stripped = text.strip()
    lowered = stripped.lower().rstrip(".")
    if lowered in _PLACEHOLDER_EVIDENCE:
        return True
    # 裸回执（整个字符串就是一个 call/verification 引用）永远是证据，先判它，
    # 否则"已读 src/app.ts：pending 未清空（call_xxx）"会被下面的措辞表误伤。
    if re.fullmatch(r"(?:call_|verif(?:y|ication)-|command:|filecard:|event-)[A-Za-z0-9_.:-]+", stripped):
        return False
    if any(marker in lowered for marker in _NON_DECISION_MARKERS):
        return True
    ideographs = sum(1 for char in stripped if ord(char) > 0x2E80)
    letters = sum(1 for char in stripped if char.isascii() and char.isalpha())
    if ideographs < 4 and letters < 8:
        return True
    # Short text that merely opens with a stock marker is still a placeholder.
    return len(stripped.split()) <= 4 and any(lowered.startswith(item) for item in _PLACEHOLDER_EVIDENCE)


def bounded_output(content: str, maximum: int) -> str:
    """Bound UTF-8 output and preserve explicit evidence that bytes were omitted."""
    encoded = content.encode("utf-8")
    if len(encoded) <= maximum:
        return content
    return (
        encoded[:maximum].decode("utf-8", errors="ignore")
        + f"\n[output truncated: {len(encoded) - maximum} bytes omitted]"
    )


def _shell_file_read(command: str) -> dict[str, Any] | None:
    """Normalize only unambiguous read-only cat/sed forms into FileCard reads."""

    try:
        parts = shlex.split(command, posix=True)
    except ValueError:
        return None
    while len(parts) >= 4 and parts[0] in {"cd", "echo"} and parts[2] in {"&&", ";"}:
        parts = parts[3:]
    if (
        not parts
        or any(token in parts for token in (">", ">>", "<", "`", "$("))
        or any("$" in token for token in parts)
    ):
        return None
    if len(parts) == 2 and parts[0] == "cat":
        return {"file": parts[1], "_normalized_from": "execute_command"}
    if len(parts) == 3 and parts[:2] == ["cat", "-n"]:
        return {"file": parts[2], "_normalized_from": "execute_command"}
    if len(parts) == 4 and parts[:2] == ["sed", "-n"]:
        match = re.fullmatch(r"(\d+),(\d+)p", parts[2])
        if match:
            return {
                "file": parts[3],
                "start_line": int(match.group(1)),
                "end_line": int(match.group(2)),
                "_normalized_from": "execute_command",
            }
    if len(parts) == 5 and parts[0] == "cat" and parts[2] == "|" and parts[3] == "head" and parts[4].isdigit():
        return {"file": parts[1], "end_line": int(parts[4]), "_normalized_from": "execute_command"}
    return None


class EngineeringTools:
    """Session authority is explicit; arguments and model text cannot expand it."""

    def __init__(
        self,
        workspace: Path,
        scope: PermissionScope,
        limits: RunLimits,
        cancel: asyncio.Event,
        *,
        consult: Callable[[str, str], Awaitable[str]] | None = None,
        review: Callable[[bool, list[ClauseFinding]], None] | None = None,
        verify: Callable[[tuple[str, ...]], Awaitable[ToolObservation]] | None = None,
        observe: Callable[[dict[str, Any]], Awaitable[ToolObservation]] | None = None,
        authorize: Callable[[], None] | None = None,
        artifact_binding: Callable[[], dict[str, Any]] | None = None,
        review_clauses: tuple[str, ...] = (),
        run_id: str | None = None,
        file_card_resolver: Callable[[str, str | None], dict[str, Any]] | None = None,
        revision_provider: Callable[[], int] | None = None,
        mcp_call: Callable[[str, str, Mapping[str, Any]], Awaitable[Any]] | None = None,
        mcp_tools: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        self.workspace = workspace.resolve(strict=True)
        # Acceptance clauses of the original goal, when this session is a QA
        # review. They make the structured clause matrix a dispatch-boundary
        # requirement for multi-clause goals instead of an optional argument a
        # weak model can silently omit.
        self.review_clauses = tuple(review_clauses)
        self._coverage_rejections = 0
        # MCP 工具（配置驱动）：工具名形如 mcp__<server>__<tool>。
        # 授权不外扩：MCP 工具与 repo_rg/read_file 一样是普通工具，
        # 由 host 配置决定可用性；server 不可用时工具不可用（fail-closed）。
        granted = {str(name) for name in scope.enabled_tools}
        # External MCP effects stay outside the request unless the host named them.
        self.mcp_tools = {name: schema for name, schema in dict(mcp_tools or {}).items() if name in granted}
        self._mcp_call = mcp_call
        self.scope = replace(
            scope,
            toolchain_bin_dirs=resolve_toolchain_bin_dirs(
                scope.toolchain_bin_dirs,
                workspace=self.workspace,
                read_roots=scope.read_roots,
                write_roots=scope.write_roots,
            ),
        )
        self.limits = limits
        self.cancel = cancel
        self.consult = consult
        self.review = review
        self.verify = verify
        self.observe = observe
        self.authorize = authorize
        self.artifact_binding = artifact_binding
        self.file_card_resolver = file_card_resolver
        self.revision_provider = revision_provider
        safe_run_id = re.sub(r"[^A-Za-z0-9_.-]", "_", run_id or "shared")[:96]
        self.run_output_root = self.workspace / ".polaris" / "runtime" / "run-output" / safe_run_id
        self.filesystem = KernelFileSystem(str(self.workspace), LocalFileSystemAdapter())
        self.enabled = frozenset(ToolSpecRegistry.get_canonical(name) for name in scope.enabled_tools) & (
            ENGINEERING_TOOLS
            | ({"consult_role"} if consult is not None else set())
            | ({"report_review"} if review is not None else set())
            | ({"browser_observe"} if observe is not None and scope.browser is not None else set())
            | (
                {"verify_project"}
                if verify is not None
                and "execute_command" in {ToolSpecRegistry.get_canonical(name) for name in scope.enabled_tools}
                else set()
            )
        )
        if limits.max_output_bytes <= 0 or limits.max_tool_output_bytes <= 0:
            raise ValueError("engineering output limits must be positive")
        if not self.workspace.is_dir():
            raise ValueError("engineering workspace must be a directory")
        for root in (*scope.read_roots, *scope.write_roots):
            candidate = Path(root)
            # Writes are workspace-local. Explicit external dependency reads
            # are supported by the command sandbox, not by workspace file tools.
            if candidate.is_relative_to(self.workspace):
                self.filesystem.resolve_workspace_path(str(candidate))
            if candidate.resolve().is_relative_to(self.workspace / ".polaris"):
                raise ValueError("engineering grants cannot enter the control root")
        if any(not Path(root).resolve().is_relative_to(self.workspace) for root in scope.write_roots):
            raise ValueError("engineering write roots must stay inside workspace")

    def schemas(self) -> list[dict[str, Any]]:
        """Derive session-specific contracts without mutating the registry."""
        schemas: list[dict[str, Any]] = []
        for name in sorted(self.mcp_tools):
            schema = self.mcp_tools[name]
            raw = schema.get("function")
            mcp_function: Mapping[str, Any] = raw if isinstance(raw, Mapping) else dict(schema)
            schemas.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": str(mcp_function.get("description") or name),
                        "parameters": mcp_function.get("parameters") or {"type": "object", "properties": {}},
                    },
                }
            )
        for name in sorted(self.enabled):
            spec = ToolSpecRegistry.get_llm_schema(name)
            if spec is None:
                raise ValueError(f"missing engineering tool schema: {name}")
            # deepcopy：edit_file/write_file/report_review 的 schema 按 session 定制。
            # 浅拷贝不够 —— spec["function"] 是嵌套引用，直接改会漏进全局 registry
            # （docstring 说"不污染 registry"，旧实现其实污染了）。
            spec = copy.deepcopy(spec)
            if name == "edit_file":
                function = spec["function"]
                parameters = function["parameters"]
                parameters["properties"] = {
                    key: value
                    for key, value in parameters["properties"].items()
                    if key in {"file", "search", "replace"}
                }
                parameters["required"] = ["file", "search", "replace"]
                parameters.pop("anyOf", None)
                function["description"] = "Replace one unique exact occurrence of search with replace in a UTF-8 file."
            if name == "execute_command":
                function = spec["function"]
                if self.artifact_binding is None:
                    function["parameters"]["properties"].pop("artifacts", None)
                persistence = (
                    (
                        "For persistence, save files only within authorized workspace write roots: "
                        if self.scope.command_cache == "disabled"
                        else "Workspace files may persist only within authorized workspace write roots: "
                    )
                    + json.dumps([str(root) for root in self.scope.write_roots], ensure_ascii=False)
                    + ". Path/security checks still apply; .polaris control files are inaccessible. "
                    if self.scope.write_roots
                    else "No workspace writes are authorized. "
                )
                function["description"] = (
                    "Prefer read_file with start_line/end_line for source slices and repo_rg for search; "
                    "use execute_command for builds, tests and shell operations rather than cat/sed file reads. "
                    f"Run /bin/sh -c with initial cwd {self.workspace}. Each call starts a fresh shell and sandbox. "
                    "/tmp, HOME, cache (XDG_CACHE_HOME), and output (POLARIS_SANDBOX_OUTPUT) are private and "
                    "discarded after that call. Shell variables, cd, and files in those private directories do not "
                    "persist across calls. POLARIS_RUN_OUTPUT is writable scratch shared by calls in this run; "
                    "use it for build/test intermediates instead of /tmp. "
                    + persistence
                    + (
                        "Host persistent command cache is available at POLARIS_COMMAND_CACHE "
                        "(/polaris-command-cache); its contents persist across calls. "
                        + (
                            "Cache writes are authorized. "
                            if self.scope.command_cache == "read_write"
                            else "Cache is read-only. "
                        )
                        if self.scope.command_cache != "disabled"
                        else ""
                    )
                    + (
                        "Network access is allowed by host. "
                        if self.scope.network_allowed
                        else "Network access is disabled. "
                    )
                    + "Command execution is also bounded by the remaining run deadline."
                    + (
                        " Select artifacts as relative .svg/.html/.png/.jpg file names generated under this call's "
                        "POLARIS_SANDBOX_OUTPUT for later browser_observe(artifact_ref). Do not select workspace or /tmp "
                        "files; private files from earlier calls no longer exist."
                        if self.artifact_binding is not None
                        else ""
                    )
                )
                function["parameters"]["properties"]["timeout"].update(
                    default=COMMAND_TIMEOUT_DEFAULT,
                    minimum=COMMAND_TIMEOUT_MINIMUM,
                    maximum=COMMAND_TIMEOUT_MAXIMUM,
                )
            if name == "write_file":
                function = spec["function"]
                function["description"] = (
                    str(function.get("description") or "")
                    + " file is one relative path only; put the complete document body in content, never in file."
                )
            if name == "report_review" and len(self.review_clauses) >= 2:
                # The clause matrix is the fidelity measurement for a
                # decomposed goal. Expose it as required so a function-calling
                # model is told the argument exists and must be filled, and so
                # the dispatch boundary can reject an incomplete report.
                function = spec["function"]
                parameters = function["parameters"]
                properties = parameters.setdefault("properties", {})
                clause_property = properties.get("clause_findings")
                if isinstance(clause_property, dict):
                    clause_property["description"] = (
                        "Required for this multi-clause goal: one entry per acceptance clause "
                        f"({len(self.review_clauses)} clauses), in the same order as the numbered "
                        "acceptance-clause list in the current QA instruction. Set clause to that clause's "
                        "1-based number (a range or list such as 1-5 or 1,2,3 covers several at once); copying "
                        "the clause text verbatim also works. Each entry needs clause, status "
                        "pass|fail|unknown, and evidence. For pass, use the exact call ID of a current check or "
                        "earlier successful QA observation."
                    )
                required = [item for item in (parameters.get("required") or []) if item != "clause_findings"]
                required.append("clause_findings")
                parameters["required"] = required
            schemas.append(dict(spec))
        return schemas

    def normalize(
        self, tool: str, arguments: dict[str, Any], *, ignored: list[str] | None = None
    ) -> tuple[str, dict[str, Any]]:
        """Normalize one native call through the sole registry owner."""
        # MCP 工具由配置注入（名字形如 mcp__<server>__<tool>），不在工具注册表里；
        # 只有本 session 确实配置了才放行，否则照旧拒绝（fail-closed）。
        # 它们没有 registry schema，直接原样透传参数。
        if str(tool).startswith("mcp__"):
            if str(tool) not in self.mcp_tools:
                raise ValueError(f"{tool} 未配置 MCP server（未注入或未启用）")
            return str(tool), dict(arguments)
        snapshot = ToolSpecRegistry.capture_effective_spec(tool)
        if not snapshot.registered:
            raise ValueError(f"unknown engineering tool: {tool}")
        name = snapshot.canonical_tool_name
        specification = frozen_node_to_value(snapshot.canonical_effective_spec)
        aliases = specification.get("arg_aliases", {}) if isinstance(specification, dict) else {}
        if name == "repo_rg":
            # Read-only search can safely ignore hallucinated metadata fields
            # (observed context_labels) without changing the query semantics.
            allowed_keys = _REPO_RG_KEYS | set(aliases)
            unknown = sorted(arguments.keys() - allowed_keys)
            if ignored is not None:
                ignored.extend(unknown)
            arguments = {key: value for key, value in arguments.items() if key in allowed_keys}
        # A transport synonym cannot choose between two different destinations
        # or payloads. Edit dialect disambiguation belongs to the K1 normalizer.
        if name != "edit_file" and isinstance(aliases, dict):
            operands: dict[str, list[Any]] = {}
            for key, value in arguments.items():
                canonical = aliases.get(key, key)
                operands.setdefault(canonical, []).append(value)
            if any(any(value != values[0] for value in values[1:]) for values in operands.values()):
                raise ValueError("conflicting engineering tool argument aliases")
        # The schema normalizer coerces a bare string into a one-element list,
        # which would turn ``commands="true"`` into a real check and let a
        # malformed request overwrite a completed verification. Refuse the
        # non-list shape here, before coercion, so the raw request stays invalid.
        if (
            name == "verify_project"
            and "commands" in arguments
            and not isinstance(arguments.get("commands"), (list, tuple))
        ):
            raise ValueError("verify_project commands must be a list of shell commands")
        normalized = dict(normalize_tool_arguments_from_snapshot(snapshot, arguments))
        timeout = normalized.get("timeout")
        if name == "execute_command" and type(timeout) is int:
            # Weak providers sometimes ignore the advertised maximum (observed
            # timeout=180 in a real QA frame). Clamping to the host ceiling is
            # semantics-preserving; lower bounds and non-integers still fail.
            normalized["timeout"] = min(timeout, COMMAND_TIMEOUT_MAXIMUM)
        if name == "execute_command" and "read_file" in self.enabled:
            read_request = _shell_file_read(str(normalized.get("command") or ""))
            if read_request is not None:
                name = "read_file"
                normalized = read_request
        if name not in self.enabled:
            raise ValueError(f"engineering tool disabled: {name}")
        return name, normalized

    async def execute(
        self,
        call_id: str,
        tool: str,
        arguments: dict[str, Any],
        *,
        execution_policy: CommandExecutionPolicy | None = None,
        output_capture: CommandOutputCapture | None = None,
        extra_write_roots: tuple[Path, ...] = (),
    ) -> ToolObservation:
        """Execute one call in source order; errors remain explicit observations."""
        name = tool
        ignored_arguments: list[str] = []
        try:
            name, args = self.normalize(tool, arguments, ignored=ignored_arguments)
            normalized_from = args.pop("_normalized_from", None)
            if self.authorize is not None:
                self.authorize()
            if self.cancel.is_set():
                return ToolObservation(call_id, name, False, "Execution cancelled before dispatch.", None, True)
            self._remaining()
            if name.startswith("mcp__"):
                if self._mcp_call is None:
                    raise ValueError(f"{name} 需要 MCP 客户端（本 session 未配置 MCP server）")
                server, _, tool_name = name[len("mcp__") :].partition("__")
                try:
                    outcome = await self._mcp_call(server, tool_name or name, args)
                except Exception as exc:
                    return self._observation(
                        call_id,
                        name,
                        False,
                        f"{type(exc).__name__}: {exc}\n"
                        "external effect unknown: the MCP call may have reached the server before it failed. "
                        "Inspect current state before retrying; the call was not replayed.",
                    )
                text = outcome if isinstance(outcome, str) else json.dumps(outcome, ensure_ascii=False, default=str)
                return ToolObservation(call_id, name, True, text, None, False)
            if name == "browser_observe":
                if self.observe is None:
                    raise ValueError("browser_observe requires the active session owner")
                return await self.observe(args)
            if name == "verify_project":
                self._keys(args, {"commands"})
                commands = args.get("commands")
                if not isinstance(commands, list) or any(
                    not isinstance(command, str) or not command.strip() or "\0" in command for command in commands
                ):
                    raise ValueError("verify_project commands must be a list of nonempty command strings without NUL")
                if not commands:
                    from polaris.cells.roles.runtime.internal.engineering_verification_plan import (
                        default_verification_commands,
                    )

                    commands = list(default_verification_commands(self.workspace))
                    if not commands:
                        raise ValueError(
                            "verify_project received no commands and the host could not detect a supported toolchain"
                        )
                masked = [command for command in commands if _EXIT_MASKING_SUFFIX.search(command.strip())]
                if masked:
                    cleaned = [_EXIT_MASKING_SUFFIX.sub("", command.strip()).strip(" ;&|") for command in masked]
                    raise ValueError(
                        "verify_project rejects exit-status masking (for example '; true', '|| true', '; echo' or '|| exit 0'). "
                        "Remove the masking suffix; the exit code must reflect the real check. Suggested command(s): "
                        + json.dumps([item for item in cleaned if item], ensure_ascii=False)
                    )
                if self.verify is None:
                    raise ValueError("verify_project requires the active Director session owner")
                return await self.verify(tuple(commands))
            if name == "report_review":
                self._keys(args, {"approved", "feedback", "major_findings", "clause_findings"})
                if self.review is None or type(args.get("approved")) is not bool:
                    raise ValueError("report_review requires an actual QA frame and boolean approved")
                feedback = self._text(args, "feedback")
                findings = args.get("major_findings", [])
                if not isinstance(findings, list) or any(
                    not isinstance(item, str) or not item.strip() for item in findings
                ):
                    raise ValueError("major_findings must contain nonempty text")
                clause_findings = normalize_clause_findings(args.get("clause_findings"))
                if self.review_clauses and not clause_findings:
                    # 实测 L5-43..50：QA 做 83 turns、读 34 次源码、report_review 3 次
                    # 全交白卷（模型层拒绝裁决）。fail-closed 拒绝，宿主再要一次。
                    raise ValueError("report_review 必须逐条填写条款；交白卷算未裁决")
                approved = args["approved"]
                if approved and any(f.status == "fail" for f in clause_findings):
                    # A fail finding means the candidate is not acceptable, so the
                    # model's approved=true contradicts itself. Treat it as a
                    # rejection instead of rejecting the call and burning a QA turn
                    # on a retry (measured 17 such retries in real runs).
                    approved = False
                match = match_clause_findings(self.review_clauses, clause_findings)
                gap = (
                    [clause for clause in self.review_clauses if clause not in match.matched]
                    if len(self.review_clauses) >= 2
                    else []
                )
                host_completed: list[ClauseFinding] = []
                if gap:
                    # 覆盖前移：缺的条款由宿主补成 unknown 并**点名**，QA 只对点名
                    # 那几条负责。旧版是"拒回 → QA 重数 → 再拒"，实测 9 次
                    # report_review 里 7 次被拒，QA 53 轮仍交不出裁决。
                    host_completed = [
                        ClauseFinding(
                            clause=clause,
                            status="unknown",
                            evidence="宿主补全：本条款未被你的矩阵覆盖，需要你实际检查后再判。",
                        )
                        for clause in gap
                    ]
                    clause_findings = [*clause_findings, *host_completed]
                    match = ClauseMatchResult(match.matched, "partial")
                if not approved and self.review_clauses:
                    # A rejection without a reviewed clause matrix is an
                    # unstarted review, not an engineering finding. Send the QA
                    # role back to inspect the current candidate instead of
                    # rejecting the run on a placeholder.
                    if not clause_findings:
                        raise ValueError(
                            "report_review cannot reject the candidate before reviewing it: "
                            "inspect the current candidate and submit clause_findings with evidence."
                        )
                    if all(not str(item.evidence or "").strip() for item in clause_findings):
                        raise ValueError(
                            "report_review rejection requires per-clause evidence from the current "
                            "candidate; continue inspecting before ruling."
                        )
                    placeholder = [
                        item.clause for item in clause_findings if _is_placeholder_evidence(str(item.evidence or ""))
                    ]
                    if placeholder:
                        # "Review not started." is an unstarted review, not an
                        # engineering finding. Without this floor the small model
                        # can end the run on a canned rejection after doing real
                        # observations.
                        raise ValueError(
                            "report_review rejection evidence must describe what was observed; "
                            "stock placeholder text is not a finding. Redo the review for: "
                            + json.dumps(placeholder, ensure_ascii=False)
                        )
                    canned = [item for item in findings if _is_placeholder_evidence(item)]
                    if canned:
                        raise ValueError(
                            "report_review major_findings must describe a concrete defect; "
                            "stock placeholder text is not a finding: " + json.dumps(canned, ensure_ascii=False)
                        )
                self.review(
                    approved and not findings and all(item.status == "pass" for item in clause_findings),
                    clause_findings,
                )
                # The structured clause matrix is part of the durable review
                # judgment, not only the call arguments, so an auditor can read
                # the ruling from the observation alone.
                return self._observation(
                    call_id,
                    name,
                    True,
                    json.dumps(
                        {
                            "approved": approved,
                            "feedback": feedback,
                            "major_findings": findings,
                            "clause_match": match.mode,
                            # 裁决绑定提交时的候选 revision：QA 帧退化成交替占位时，
                            # 宿主仍能识别"同一个候选已经有人裁过"，不会用最后一帧的
                            # 进度汇报覆盖前面的实质裁决（实测 L1-03/05/10 三次）。
                            "workspace_revision": (
                                self.revision_provider() if self.revision_provider is not None else None
                            ),
                            # 宿主补全了哪几条：下一轮 QA 只对这些负责，不用重数全部。
                            "host_completed_clauses": [
                                {"clause": item.clause, "status": item.status, "evidence": item.evidence}
                                for item in host_completed
                            ],
                            "clause_findings": [
                                {"clause": item.clause, "status": item.status, "evidence": item.evidence}
                                for item in clause_findings
                            ],
                        },
                        ensure_ascii=False,
                    ),
                )
            if name == "consult_role":
                self._keys(args, {"role", "question"})
                role, question = self._text(args, "role"), self._text(args, "question")
                if role not in {"pm", "chief_engineer"} or self.consult is None:
                    raise ValueError("consult_role requires PM or Chief Engineer and an active session owner")
                return self._observation(call_id, name, True, await self.consult(role, question))
            if name == "execute_command":
                self._keys(args, {"command", "timeout", "artifacts"})
                from polaris.cells.roles.runtime.internal.engineering_artifacts import (
                    capture_artifacts,
                    requested_artifacts,
                )

                names = requested_artifacts(args["artifacts"]) if "artifacts" in args else ()
                if names and (output_capture is None or self.artifact_binding is None):
                    raise ValueError("artifact capture requires the active host output binding")
                before = self.artifact_binding() if names and self.artifact_binding is not None else {}
                command = self._text(args, "command")
                timeout = self._integer(
                    args,
                    "timeout",
                    COMMAND_TIMEOUT_DEFAULT,
                    minimum=COMMAND_TIMEOUT_MINIMUM,
                    maximum=COMMAND_TIMEOUT_MAXIMUM,
                )
                process_parameters = inspect.signature(self._process).parameters
                supports_capture = "capture_output_root" in process_parameters or any(
                    parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in process_parameters.values()
                )
                completed = await self._process(
                    (execution_policy or resolve_execution_policy(None)).argv(command),
                    timeout=timeout,
                    writes=(*self.scope.write_roots, *extra_write_roots),
                    command_cache_write=True,
                    **(
                        {"capture_output_root": output_capture.root}
                        if output_capture is not None and supports_capture
                        else {}
                    ),
                )
                from polaris.cells.roles.runtime.internal.engineering_command_cards import (
                    build_command_card,
                    persist_command_result,
                )

                snapshot_ref = persist_command_result(
                    self.workspace, command, completed.stdout, completed.stderr, completed.returncode
                )
                card = build_command_card(
                    command, completed.stdout, completed.stderr, completed.returncode, snapshot_ref
                )
                content = json.dumps({"command_card": card}, ensure_ascii=False)
                observation = self._observation(call_id, name, completed.returncode == 0, content, completed.returncode)
                from polaris.cells.roles.runtime.internal.engineering_verification import (
                    is_read_only_failure,
                    read_only_write_targets,
                )

                if is_read_only_failure(content):
                    targets = read_only_write_targets(content)
                    observation = replace(
                        observation,
                        content=observation.content
                        + "\nRead-only scope rejected the write"
                        + (f" to {', '.join(targets)}" if targets else "")
                        + ". Do not copy/build into the candidate workspace. Write only to this call's "
                        + "POLARIS_SANDBOX_OUTPUT; /tmp and HOME are discarded when the call ends, so later calls "
                        + "must recreate any files they need.",
                    )
                if output_capture is not None and self.artifact_binding is not None:
                    capture_names = names
                    if not capture_names:
                        capture_names = tuple(
                            name
                            for name in output_capture.list()
                            if mimetypes.guess_type(name)[0]
                            in {"image/svg+xml", "text/html", "image/png", "image/jpeg"}
                        )
                    try:
                        try:
                            after = self.artifact_binding()
                        except (ValueError, OSError):
                            if names:
                                raise
                            after = {}
                        artifacts = capture_artifacts(output_capture, capture_names, before, after)
                        observation = replace(observation, artifacts=artifacts)
                    except (ValueError, OSError, PathSecurityError, GuardedRegularFileSnapshotError) as error:
                        try:
                            payload = json.loads(observation.content)
                            card = payload.get("command_card")
                            if isinstance(card, dict):
                                card["artifact_error"] = f"{type(error).__name__}: {error}"
                                content = (
                                    json.dumps(payload, ensure_ascii=False)
                                    + f"\nArtifact capture failed: {type(error).__name__}: {error}"
                                )
                            else:
                                content = (
                                    observation.content + f"\nArtifact capture failed: {type(error).__name__}: {error}"
                                )
                        except json.JSONDecodeError:
                            content = (
                                observation.content + f"\nArtifact capture failed: {type(error).__name__}: {error}"
                            )
                        observation = replace(observation, ok=False, content=content)
                return observation
            if name == "read_command_result":
                self._keys(args, {"content_ref", "max_bytes"})
                from polaris.cells.roles.runtime.internal.engineering_command_cards import read_command_result

                payload = read_command_result(self.workspace, self._text(args, "content_ref"))
                maximum = self._integer(args, "max_bytes", self.limits.max_tool_output_bytes, minimum=1)
                payload["stdout"] = str(payload.get("stdout") or "")[:maximum]
                payload["stderr"] = str(payload.get("stderr") or "")[:maximum]
                return self._observation(
                    call_id, name, True, json.dumps({"command_result": payload}, ensure_ascii=False)
                )
            if name == "repo_rg":
                self._keys(args, set(_REPO_RG_KEYS))
                pattern = self._text(args, "pattern")
                maximum = self._integer(args, "max_results", 50, minimum=1, maximum=10000)
                context = self._integer(args, "context_lines", 0, minimum=0, maximum=100)
                paths = args.get("paths", [args.get("path", ".")])
                if not isinstance(paths, list) or not paths or not all(isinstance(path, str) for path in paths):
                    raise ValueError("repo_rg paths must be a nonempty string list")
                argv = [
                    "rg",
                    "--line-number",
                    "--no-heading",
                    "--color",
                    "never",
                    "--max-count",
                    str(maximum),
                    "--context",
                    str(context),
                ]
                if args.get("case_sensitive", False) is False:
                    argv.append("--ignore-case")
                elif args["case_sensitive"] is not True:
                    raise ValueError("case_sensitive must be boolean")
                if "glob" in args:
                    argv.extend(("--glob", self._text(args, "glob")))
                argv.extend(("--", pattern, *(str(self._path(path, write=False)) for path in paths)))
                completed = await self._process(argv, timeout=30, writes=())
                content = completed.stdout.replace(str(self.workspace) + "/", "")
                if completed.stderr:
                    content += "\nstderr:\n" + completed.stderr
                if ignored_arguments:
                    content = (
                        "Normalized read-only search: ignored unsupported arguments "
                        + ", ".join(ignored_arguments)
                        + ".\n"
                        + content
                    )
                return self._observation(call_id, name, completed.returncode in {0, 1}, content, completed.returncode)
            if name == "repo_tree":
                self._keys(args, {"path", "depth", "max_entries", "recursive", "include_hidden"})
                root = self._path(self._text(args, "path", "."), write=False)
                depth = self._integer(args, "depth", 3, minimum=0, maximum=30)
                maximum = self._integer(args, "max_entries", 1000, minimum=1, maximum=10000)
                if (
                    type(args.get("include_hidden", False)) is not bool
                    or type(args.get("recursive", False)) is not bool
                ):
                    raise ValueError("tree options must be boolean")
                include_hidden = args.get("include_hidden", False)
                entries: list[str] = []
                for current, directories, files in os.walk(root, followlinks=False):
                    directories[:] = sorted(
                        entry
                        for entry in directories
                        if entry != ".polaris"
                        and not Path(current, entry).is_symlink()
                        and (include_hidden or not entry.startswith("."))
                    )
                    relative = Path(current).relative_to(root)
                    if len(relative.parts) >= depth:
                        directories[:] = []
                    for entry in sorted([*directories, *files]):
                        target = Path(current, entry)
                        if entry == ".polaris" or target.is_symlink() or (not include_hidden and entry.startswith(".")):
                            continue
                        self._path(str(target), write=False)
                        entries.append(str(target.relative_to(root)) + ("/" if target.is_dir() else ""))
                        if len(entries) >= maximum:
                            return self._observation(
                                call_id, name, True, "\n".join(entries) + "\n[tree truncated: max_entries reached]"
                            )
                return self._observation(call_id, name, True, "\n".join(entries))
            if name == "read_file":
                result = self._read_file_card(self._alias_path(args))
                if normalized_from:
                    result["normalization"] = {"from": normalized_from, "reason": "shell_file_read"}
                return self._observation(call_id, name, True, json.dumps(result, ensure_ascii=False))
            if name == "write_file":
                args = self._alias_path(args)
                self._keys(args, {"file", "content"})
                raw_file = args.get("file")
                if not isinstance(raw_file, str) or not raw_file.strip():
                    raise ValueError(
                        "write_file requires a nonempty relative file path; provide the target path and full content"
                    )
                file_argument = self._text(args, "file")
                target = self._path(file_argument, write=True)
                body_omitted = "content" not in args or args.get("content") is None
                if args.get("content") is None:
                    args = {**args, "content": ""}
                if body_omitted and target.is_file():
                    raise ValueError(
                        f"write_file requires a content field with the complete file body for {file_argument}; "
                        "do not send only file. Provide full content in every write_file call."
                    )
                if "\n" in file_argument or "\r" in file_argument:
                    raise ValueError(
                        "write_file file must be one relative path; put the document body in content, not in file"
                    )
                receipt = self.filesystem.workspace_write_text_atomic(
                    str(target), self._text(args, "content", default="", allow_empty=True), encoding="utf-8"
                )
                if body_omitted:
                    return self._observation(
                        call_id,
                        name,
                        True,
                        f"Created an empty file because content was omitted for {target.relative_to(self.workspace)}; "
                        "provide the full body next time if this file is meant to be implemented.",
                    )
                return self._observation(
                    call_id,
                    name,
                    True,
                    f"Wrote {receipt.bytes_written} UTF-8 bytes to {target.relative_to(self.workspace)}.",
                )
            if name == "edit_file":
                args = self._alias_path(args)
                self._keys(args, {"file", "search", "replace", "regex", "replace_all"})
                if args.get("regex", False) is not False or args.get("replace_all", False) is not False:
                    raise ValueError("edit_file supports one unique exact replacement only")
                target = self._path(self._text(args, "file"), write=True)
                self._path(str(target), write=False)
                if not target.is_file():
                    return self._observation(
                        call_id,
                        name,
                        False,
                        "文件不存在，无法编辑："
                        f"{target.relative_to(self.workspace)}。"
                        "如需创建该文件，请用 write_file 写入完整内容。",
                        None,
                    )
                old, new = self._text(args, "search"), self._text(args, "replace", allow_empty=True)
                content = self.filesystem.workspace_read_text(str(target), encoding="utf-8")
                count = content.count(old)
                if count != 1:
                    if count == 0:
                        raise ValueError(self._edit_search_hint(content, old))
                    raise ValueError(f"edit_file requires one exact search occurrence; observed {count}")
                self.filesystem.workspace_write_text_atomic(str(target), content.replace(old, new, 1), encoding="utf-8")
                return self._observation(
                    call_id, name, True, f"Replaced one exact occurrence in {target.relative_to(self.workspace)}."
                )
            raise ValueError(f"unsupported engineering tool: {name}")
        except ProcessTreeDrainError:
            # A missing drain proof must escape to the execution owner. It is
            # not an ordinary failed command or authority to release a writer.
            raise
        except ProcessTreeCancelledError as exc:
            return self._observation(call_id, name, False, str(exc), interrupted=True)
        except subprocess.TimeoutExpired as exc:
            stdout = exc.output.decode("utf-8", "replace") if isinstance(exc.output, bytes) else (exc.output or "")
            stderr = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return self._observation(
                call_id,
                name,
                False,
                f"Command timed out after {exc.timeout}s; physical cleanup completed. "
                "It may have partially changed allowed files. Inspect current state before deciding the next action; "
                f"the command was not replayed.\nstdout:\n{stdout}\nstderr:\n{stderr}",
                interrupted=self.cancel.is_set(),
                timed_out=True,
            )
        except CommandCacheUnavailableError as exc:
            return self._observation(
                call_id, name, False, f"{type(exc).__name__}: {exc}", interrupted=self.cancel.is_set()
            )
        except (ValueError, OSError, UnicodeError, PathSecurityError, WorkspaceSandboxUnavailableError) as exc:
            return self._observation(call_id, name, False, f"{type(exc).__name__}: {exc}")

    async def _process(
        self,
        argv: list[str],
        *,
        timeout: float,
        writes: tuple[Path, ...],
        capture_output_root: Path | None = None,
        command_cache_write: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        self._remaining()
        # Fixed source-reader helpers do not consume persistent command inputs.
        # Only ordinary execute_command uses the explicit host cache grant.
        cache_mode = self.scope.command_cache if command_cache_write else "disabled"
        parameters = inspect.signature(self._process).parameters
        var_keyword = any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values())
        capture_root = capture_output_root if "capture_output_root" in parameters or var_keyword else None
        # Validate containment before allocating run-output or a command cache.
        # Unsupported platforms and grants outside the workspace must leave both absent.
        containment = {
            "workspace": self.workspace,
            "cwd": self.workspace,
            "read_roots": self.scope.read_roots,
            "write_roots": writes,
            "network_allowed": self.scope.network_allowed,
            "toolchain_bin_dirs": self.scope.toolchain_bin_dirs,
            "toolchain_env": dict(self.scope.toolchain_env),
            "capture_output_root": capture_root,
        }
        build_workspace_sandbox_argv(argv, **containment)
        self.run_output_root.mkdir(parents=True, exist_ok=True)
        run_output = self.run_output_root
        prepared = build_workspace_sandbox_argv(argv, run_output_root=run_output, **containment)
        command_cache = resolve_command_cache(
            self.workspace, cache_mode, create=command_cache_write and cache_mode == "read_write"
        )
        if command_cache is not None:
            prepared = build_workspace_sandbox_argv(
                argv,
                workspace=self.workspace,
                cwd=self.workspace,
                read_roots=self.scope.read_roots,
                write_roots=writes,
                network_allowed=self.scope.network_allowed,
                toolchain_bin_dirs=self.scope.toolchain_bin_dirs,
                toolchain_env=dict(self.scope.toolchain_env),
                command_cache=command_cache,
                capture_output_root=capture_root,
                run_output_root=run_output,
            )
        control = ProcessTreeRunControl()
        worker = asyncio.create_task(
            asyncio.to_thread(
                run_process_tree_safe,
                prepared,
                cwd=self.workspace,
                timeout=min(timeout, self._remaining()),
                encoding="utf-8",
                cancel_control=control,
            )
        )
        cancellation = asyncio.create_task(self.cancel.wait())
        try:
            done, _pending = await asyncio.wait({worker, cancellation}, return_when=asyncio.FIRST_COMPLETED)
            if cancellation in done:
                control.cancel()
            try:
                result = await asyncio.shield(worker)
            except (ProcessTreeCancelledError, subprocess.TimeoutExpired):
                if command_cache is not None:
                    command_cache.validate()
                raise
            if command_cache is not None:
                command_cache.validate()
            return result
        except asyncio.CancelledError:
            self.cancel.set()
            control.cancel()
            with contextlib.suppress(ProcessTreeCancelledError, subprocess.TimeoutExpired):
                await asyncio.shield(worker)
            if command_cache is not None:
                command_cache.validate()
            raise
        finally:
            cancellation.cancel()
            await asyncio.gather(cancellation, return_exceptions=True)

    def can_read_file(self, path: str) -> bool:
        """Apply the same current read scope before including a path in a request."""
        try:
            self._path(path, write=False)
        except (ValueError, OSError, PathSecurityError):
            return False
        return True

    def _read_file_card(self, args: dict[str, Any]) -> dict[str, Any]:
        from polaris.cells.roles.runtime.internal.engineering_file_cards import (
            build_file_card,
            persist_file_snapshot,
            read_file_snapshot,
        )

        self._keys(args, {"file", "content_ref", "max_bytes", "start_line", "end_line", "range_required"})
        reference = args.get("content_ref")
        result: dict[str, Any] = {}
        revision = self.revision_provider() if self.revision_provider else None
        current_digest: str | None = None
        snapshot_ref: str | None
        if isinstance(reference, str) and reference.startswith("filecard:"):
            if self.file_card_resolver is None:
                raise ValueError("file_card reference resolution requires the active run journal")
            requested = None
            if "file" in args:
                requested = self._path(self._text(args, "file"), write=False).relative_to(self.workspace).as_posix()
            original_card = self.file_card_resolver(reference, requested)
            path = str(original_card["path"])
            if requested is not None and requested != path:
                raise ValueError("file and content_ref must identify the same source path")
            target = self._path(path, write=False)
            content = str(read_file_snapshot(self.workspace, reference)["content"])
            if target.is_file():
                current = self.filesystem.workspace_read_text(str(target), encoding="utf-8")
                current_digest = hashlib.sha256(current.encode("utf-8")).hexdigest()
            revision = original_card.get("revision")
            snapshot_ref = reference
        else:
            if reference is not None:
                if not isinstance(args.get("file"), str) or not args["file"].strip():
                    raise ValueError("content_ref must be a filecard:<sha256> reference")
                result["ignored_content_ref"] = str(reference)
            target = self._path(self._text(args, "file"), write=False)
            if not target.is_file():
                raise ValueError(self._missing_path_message(target))
            path = target.relative_to(self.workspace).as_posix()
            content = self.filesystem.workspace_read_text(str(target), encoding="utf-8")
            snapshot_ref = persist_file_snapshot(self.workspace, path, content)

        lines = content.splitlines(keepends=True)
        start = self._integer(args, "start_line", 1, minimum=1)
        end = self._integer(args, "end_line", max(1, len(lines)), minimum=start)
        selected = "".join(lines[start - 1 : end])
        default = min(8000, self.limits.max_tool_output_bytes)
        maximum = (
            default
            if args.get("max_bytes") in (200000, 200001)
            else self._integer(args, "max_bytes", default, minimum=1)
        )
        preview = bounded_output(selected, max(1, min(maximum, self.limits.max_tool_output_bytes) - 64))
        card = build_file_card(
            path,
            content,
            revision=revision,
            preview=preview,
            truncated=start > 1 or end < len(lines) or preview != selected,
            start_line=start,
            end_line=end,
            snapshot_ref=snapshot_ref,
        )
        if snapshot_ref is not None and snapshot_ref == reference:
            card.update(recovered_from=reference, stale=current_digest != card["sha256"], current_sha256=current_digest)
            result["served_from_snapshot"] = True
        result["file_card"] = card
        return result

    def _path(self, value: str, *, write: bool) -> Path:
        target = self.filesystem.resolve_workspace_path(value)
        control = self.workspace / ".polaris"
        if (write and target == self.workspace) or target.is_relative_to(control):
            raise ValueError("engineering tools cannot modify workspace root or access control files")
        roots = self.scope.write_roots if write else self.scope.read_roots
        if not any(target.is_relative_to(Path(root).resolve()) for root in roots):
            raise ValueError(f"engineering {'write' if write else 'read'} path outside permission scope: {value}")
        return target

    def _remaining(self) -> float:
        remaining = self.limits.deadline - time.time() if self.limits.deadline is not None else 120.0
        if remaining <= 0:
            raise ValueError("engineering run deadline exceeded")
        return remaining

    # A path miss must never scan a dependency tree, so the fallback listing is
    # bounded and skips the directories that only ever contain third-party code.
    _SCAN_EXCLUDED_DIRS = {
        ".git",
        "node_modules",
        ".polaris",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
    }
    _SCAN_FILE_LIMIT = 4000

    def _workspace_files(self) -> list[Path]:
        collected: list[Path] = []
        stack = [self.workspace]
        while stack and len(collected) < self._SCAN_FILE_LIMIT:
            current = stack.pop()
            try:
                entries = list(current.iterdir())
            except OSError:
                continue
            for entry in entries:
                if entry.name in self._SCAN_EXCLUDED_DIRS:
                    continue
                if entry.is_dir():
                    stack.append(entry)
                elif entry.is_file():
                    collected.append(entry)
        return collected

    def _closest_existing_paths(self, target: Path) -> list[str]:
        """Rank the files a miss most likely meant, cheapest checks first.

        ``read_file tools/serve.js`` on a TypeScript project is a real miss, but
        a bare "not found" makes the model guess again. Naming the near misses
        lets it recover in the same turn.
        """

        try:
            relative = target.relative_to(self.workspace)
        except ValueError:
            return []
        mine = relative.as_posix()
        candidates: list[str] = []

        def add(path: Path) -> None:
            if not path.is_file():
                return
            try:
                text = path.relative_to(self.workspace).as_posix()
            except ValueError:
                return
            if text != mine and text not in candidates:
                candidates.append(text)

        stem = target.stem
        parent = target.parent
        if parent.is_dir():
            for sibling in sorted(parent.glob(f"{stem}.*")):
                if sibling.is_file():
                    add(sibling)
        parts = relative.parts
        if parts and parts[0] == "dist":
            # dist/tools/serve.js was meant as the compiled tools/serve.ts
            add(self.workspace.joinpath(*parts[1:]))
        else:
            # tools/serve.ts compiled to dist/tools/serve.js
            add(self.workspace / "dist" / relative)
        if not candidates:
            for path in self._workspace_files():
                if path.stem == stem and path.is_file():
                    add(path)
                    if len(candidates) >= 3:
                        break
        return candidates[:3]

    def _missing_path_message(self, target: Path) -> str:
        base = f"文件不存在（尚未创建）：{target.relative_to(self.workspace)}。"
        try:
            candidates = self._closest_existing_paths(target)
        except OSError:
            candidates = []
        if not candidates:
            return base + "如需创建该文件，请用 write_file 写入完整内容。"
        return f"{base}相近现有文件：{'、'.join(candidates)}。如需新建该路径，请用 write_file 写入完整内容。"

    def _observation(
        self,
        call_id: str,
        name: str,
        ok: bool,
        content: str,
        exit_code: int | None = None,
        interrupted: bool = False,
        timed_out: bool = False,
    ) -> ToolObservation:
        return ToolObservation(
            call_id,
            name,
            ok,
            bounded_output(content, self.limits.max_tool_output_bytes),
            exit_code,
            interrupted,
            timed_out,
        )

    @staticmethod
    def _keys(arguments: dict[str, Any], allowed: set[str]) -> None:
        unknown = arguments.keys() - allowed
        if unknown:
            raise ValueError(f"unsupported engineering tool arguments: {', '.join(sorted(unknown))}")

    @staticmethod
    def _alias_path(arguments: dict[str, Any]) -> dict[str, Any]:
        """Fold common path-key synonyms onto the canonical ``file`` key.

        Weak providers routinely name the target ``path``/``file_path``. The
        synonym only selects a destination; it cannot widen authority, so the
        subsequent path check still applies to the canonical value.
        """

        if "file" in arguments:
            return arguments
        for key in ("path", "file_path", "filepath", "filename"):
            if key in arguments:
                return {**arguments, "file": arguments[key]}
        return arguments

    @staticmethod
    def _edit_search_hint(content: str, old: str) -> str:
        """Nearest current lines for a zero-hit edit, so the model can requote."""

        message = "edit_file requires one exact search occurrence; observed 0"
        wanted = [token for token in re.split(r"\s+", old) if len(token) >= 2]
        scored: list[tuple[int, str]] = []
        for number, line in enumerate(content.splitlines(), start=1):
            score = sum(1 for token in wanted if token in line)
            if score:
                scored.append((score, f"{number}: {line[:200]}"))
        best = sorted(scored, key=lambda item: -item[0])[:3]
        if not best:
            return message
        return (
            message
            + ". The file does not contain that text; closest current lines:\n"
            + "\n".join(line for _score, line in best)
        )

    @staticmethod
    def _text(arguments: dict[str, Any], name: str, default: str | None = None, *, allow_empty: bool = False) -> str:
        value = arguments.get(name, default)
        if isinstance(value, str) and "\0" in value:
            raise ValueError(f"{name} contains NUL; remove the NUL byte and resend valid UTF-8 text")
        if not isinstance(value, str) or (not allow_empty and not value.strip()):
            raise ValueError(f"{name} must be a {'possibly empty ' if allow_empty else 'nonempty '}string without NUL")
        return value

    @staticmethod
    def _integer(
        arguments: dict[str, Any], name: str, default: int, *, minimum: int, maximum: int | None = None
    ) -> int:
        value = arguments.get(name, default)
        if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
            raise ValueError(f"{name} must be an integer in [{minimum}, {maximum}]")
        return value
