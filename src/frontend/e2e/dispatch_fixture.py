"""Loopback OpenAI-compatible fixture for the isolated dispatch acceptance stack."""
from __future__ import annotations

import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

port = int(sys.argv[1])
token = sys.argv[2]
clauses_path = Path(sys.argv[3])
call_dir = Path(sys.argv[4])
call_dir.mkdir(parents=True, mode=0o700, exist_ok=True)


def clauses() -> list[dict[str, str]]:
    payload = json.loads(clauses_path.read_text(encoding="utf-8"))
    rows = payload.get("clauses") or []
    return [row for row in rows if isinstance(row, dict) and isinstance(row.get("clause"), str)]


def completion(message: dict, finish: str, stamp: str, stream: bool) -> bytes:
    if not stream:
        body = {
            "id": "fixture-" + stamp,
            "object": "chat.completion",
            "created": int(time.time()),
            "model": "fixture-model",
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        }
        return json.dumps(body, ensure_ascii=False).encode("utf-8")
    delta = dict(message)
    if "tool_calls" in delta:
        delta["tool_calls"] = [{"index": index, **item} for index, item in enumerate(delta["tool_calls"])]
    def chunk(delta_message, reason):
        return (
            "data: "
            + json.dumps(
                {
                    "id": "fixture-" + stamp,
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": "fixture-model",
                    "choices": [{"index": 0, "delta": delta_message, "finish_reason": reason}],
                },
                ensure_ascii=False,
            )
            + "\n\n"
        )
    return (chunk(delta, None) + chunk({}, finish) + "data: [DONE]\n\n").encode("utf-8")


def answer(body: dict) -> tuple[dict, str]:
    messages = body.get("messages") or []
    system = ""
    if messages and isinstance(messages[0].get("content"), str):
        system = messages[0]["content"]
    tool_choice = body.get("tool_choice") or {}
    forced = ""
    if isinstance(tool_choice, dict):
        forced = str((tool_choice.get("function") or {}).get("name") or "")
    saw_tool = any(item.get("role") == "tool" for item in messages)
    if "You are QA" in system or forced == "report_review":
        if not saw_tool and forced != "report_review":
            return (
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "qa-read",
                            "type": "function",
                            "function": {"name": "read_file", "arguments": json.dumps({"file": "value.txt"})},
                        }
                    ],
                },
                "tool_calls",
            )
        findings = [
            {"clause": item["clause"], "status": "pass", "evidence": "qa-read"} for item in clauses()
        ]
        return (
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "qa-proof",
                        "type": "function",
                        "function": {
                            "name": "report_review",
                            "arguments": json.dumps(
                                {
                                    "approved": True,
                                    "feedback": "Read value.txt and checked the frozen criterion.",
                                    "clause_findings": findings,
                                },
                                ensure_ascii=False,
                            ),
                        },
                    }
                ],
            },
            "tool_calls",
        )
    return ({"role": "assistant", "content": "Ready for the independent reviewer."}, "stop")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, _format: str, *_args) -> None:
        return

    def reply(self, status: int, raw: bytes, content_type: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        if self.path in {"/v1/models", "/models"}:
            self.reply(200, json.dumps({"data": [{"id": "fixture-model", "object": "model"}]}).encode("utf-8"))
        else:
            self.reply(404, b"{}")

    def do_POST(self) -> None:  # noqa: N802
        if self.headers.get("Authorization") != "Bearer " + token:
            self.reply(401, b'{"error":"fixture authorization missing"}')
            return
        raw = self.rfile.read(int(self.headers.get("Content-Length") or "0"))
        body = json.loads(raw.decode("utf-8"))
        stamp = str(time.time_ns())
        record = call_dir / f"{stamp}.json"
        record.write_text(json.dumps({"path": self.path, "body": body}, ensure_ascii=False) + "\n", encoding="utf-8")
        record.chmod(0o600)
        message, finish = answer(body)
        streamed = bool(body.get("stream"))
        payload = completion(message, finish, stamp, streamed)
        self.reply(200, payload, "text/event-stream" if streamed else "application/json")


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
