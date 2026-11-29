"""Synthetic loopback provider fixtures; exercise real HTTP and native codecs only."""

from __future__ import annotations

import json
import time
from collections import deque
from collections.abc import AsyncGenerator, Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock, Thread
from typing import Any

import pytest
from polaris.kernelone.fs import guarded_create_directory
from polaris.kernelone.llm.engine.client import ProviderConfig, ResilientLLMClient
from polaris.kernelone.llm.engine.contracts import AIRequest, AIResponse, AIStreamEvent
from polaris.kernelone.llm.engine.executor import AIExecutor
from polaris.kernelone.llm.engine.resilience import RetryConfig, TimeoutConfig
from polaris.kernelone.llm.engine.stream import StreamExecutor


@dataclass
class _EngineProvider:
    """Test-only configuration bridge; execution and provider transports stay real."""

    name: str
    executor: AIExecutor
    stream_executor: StreamExecutor

    async def invoke(self, request: AIRequest) -> AIResponse:
        return await self.executor.invoke(request)

    async def invoke_stream(self, request: AIRequest) -> AsyncGenerator[AIStreamEvent, None]:
        async for event in self.stream_executor.invoke_stream(request):
            yield event


@dataclass
class ScriptedProvider:
    """Finite synthetic responses served over a real loopback HTTP connection."""

    base_url: str = ""
    requests: list[dict[str, Any]] = field(default_factory=list)
    responses: deque[tuple[int, str, bytes]] = field(default_factory=deque)
    hang_seconds: float = 4.0
    response_for: Callable[[dict[str, Any]], tuple[int, str, bytes, float] | None] | None = None
    _gate: Lock = field(default_factory=Lock)

    def enqueue_json(self, payload: dict[str, Any], *, status: int = 200) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        with self._gate:
            self.responses.append((status, "application/json", encoded, 0.0))

    def enqueue_hang(self, delay_seconds: float) -> None:
        """Serve no answer until the provider's own timeout fires."""
        with self._gate:
            self.responses.append((0, "application/json", b"", 0.0))

    def enqueue_stream(self, events: list[dict[str, Any] | str]) -> None:
        body = "".join(
            "data: " + (event if isinstance(event, str) else json.dumps(event, ensure_ascii=False)) + "\n\n"
            for event in events
        )
        with self._gate:
            self.responses.append((200, "text/event-stream", body.encode("utf-8"), 0.0))

    def client(self, protocol: str, workspace: Path, monkeypatch: pytest.MonkeyPatch) -> ResilientLLMClient:
        # Replace only configuration for this synthetic model port. Without an
        # explicit binding, tests can accidentally consume the developer's
        # configured model or fail under an isolated KernelOne home.
        from polaris.kernelone.llm.engine import _executor_base

        monkeypatch.setattr(_executor_base, "get_role_model", lambda _role: ("synthetic", "synthetic-model"))
        provider_type = "anthropic_compat" if protocol == "anthropic" else "openai_compat"
        config = {
            "type": provider_type,
            "base_url": self.base_url,
            "api_path": "/v1/messages" if protocol == "anthropic" else "/v1/chat/completions",
            "api_key": "synthetic-loopback-only",
            "max_context_tokens": 32768,
            "max_output_tokens": 1024,
            "max_tokens": 512,
            "timeout": 3,
            "retries": 0,
        }
        # Finite scripts consume one response per call; K1 owns aggregate retries.
        monkeypatch.setenv("KERNELONE_PLATFORM_RETRY_MAX", "0")
        # The engineering client walks the role's configured provider bindings
        # as its failover chain.  A synthetic provider is the only endpoint
        # this fixture owns, so the chain must not reach the ambient host
        # configuration (a real provider would answer the scripted request).
        from polaris.cells.roles.runtime.public import engineering_service as engineering_service_module
        from polaris.kernelone.llm.runtime_config import RoleBindingSlot

        monkeypatch.setattr(
            engineering_service_module,
            "get_role_binding_candidates",
            lambda _role: (
                RoleBindingSlot(
                    role_id=_role,
                    provider_id="synthetic",
                    model="synthetic-model",
                    binding_id=f"{_role}:0:synthetic:synthetic-model",
                    binding_index=0,
                ),
            ),
        )
        executor = AIExecutor(workspace=str(workspace))
        stream_executor = StreamExecutor(workspace=str(workspace))
        monkeypatch.setattr(AIExecutor, "_get_provider_config", lambda _self, _provider_id: dict(config))
        monkeypatch.setattr(StreamExecutor, "_get_provider_config", lambda _self, _provider_id: dict(config))
        provider = _EngineProvider(provider_type, executor, stream_executor)
        return ResilientLLMClient(
            [(provider, ProviderConfig(provider_name=provider_type))],
            default_retry_config=RetryConfig(max_attempts=1),
            default_timeout_config=TimeoutConfig(request_timeout=5, total_timeout=6),
        )


@pytest.fixture
def isolated_workspace() -> Iterator[Path]:
    """All disposable test workspaces live under the authorized Polaris root."""
    # /tmp is masked by the command sandbox's private tmpfs. Keep physical
    # workspaces below the repository owner regardless of pytest's basetemp.
    owner = Path(__file__).resolve().parents[7]
    relative_root = ".polaris/test-workspaces"
    guarded_create_directory(str(owner), relative_root, parents=True, exist_ok=True)
    root = owner / relative_root
    with TemporaryDirectory(prefix="engineering-native-", dir=root) as directory:
        yield Path(directory)


@pytest.fixture
def scripted_provider(monkeypatch: pytest.MonkeyPatch) -> Iterator[ScriptedProvider]:
    """Synthetic provider, never evidence of real-model or Bench capability."""
    monkeypatch.setenv("KERNELONE_LIGHTWEIGHT_STREAM_SESSIONS", "0")
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")
    script = ScriptedProvider()
    yield from _serve_script(script)


def _serve_script(script: ScriptedProvider) -> Iterator[ScriptedProvider]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            parsed = json.loads(raw.decode("utf-8"))
            arrived = time.time()
            with script._gate:
                record = {"path": self.path, "body": parsed, "arrived_at": arrived, "responded_at": None}
                script.requests.append(record)
                routed = script.response_for(parsed) if script.response_for is not None else None
                if routed is None:
                    item = script.responses.popleft() if script.responses else (500, "application/json", b'{"error":"script exhausted"}')
                else:
                    item = routed
            status, content_type, response, *rest = item
            delay = float(rest[0]) if rest else 0.0
            if status == 0:
                # No answer at all: the provider's own timeout has to fire.
                time.sleep(script.hang_seconds)
                record["responded_at"] = time.time()
                return
            if delay > 0:
                time.sleep(delay)
            record["responded_at"] = time.time()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, _format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    script.base_url = f"http://127.0.0.1:{server.server_port}"
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield script
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.fixture
def private_sandbox(isolated_workspace: Path) -> Callable[[list[str]], list[str]]:
    """Explicit full grant for this private fixture, with real namespace isolation."""
    from polaris.kernelone.process.sandbox import build_workspace_sandbox_argv

    def prepare(argv: list[str]) -> list[str]:
        return build_workspace_sandbox_argv(
            argv,
            workspace=isolated_workspace,
            cwd=isolated_workspace,
            read_roots=(isolated_workspace,),
            write_roots=(isolated_workspace,),
            network_allowed=False,
        )

    return prepare
