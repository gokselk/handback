"""Offline end-to-end test for handback using a local OpenAI-compatible mock server."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
EXTENSION_PATH = REPO_ROOT / "plugins" / "handback" / "index.ts"
OMP_BIN = "omp"


def sse_text(text: str, model: str) -> bytes:
    chunk1 = {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": model,
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}],
    }
    chunk2 = {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
    }
    return (
        f"data: {json.dumps(chunk1)}\n\n"
        f"data: {json.dumps(chunk2)}\n\n"
        "data: [DONE]\n\n"
    ).encode("utf8")


def sse_tool_call(call_id: str, name: str, arguments: dict, model: str) -> bytes:
    chunk1 = {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": call_id,
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(arguments)},
                        }
                    ],
                },
                "finish_reason": None,
            }
        ],
    }
    chunk2 = {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }
    return (
        f"data: {json.dumps(chunk1)}\n\n"
        f"data: {json.dumps(chunk2)}\n\n"
        "data: [DONE]\n\n"
    ).encode("utf8")


class MockLLMServer:
    def __init__(self, handler_fn) -> None:
        self.requests: list[dict] = []
        self._handler_fn = handler_fn
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address
        return f"http://{host}:{port}/v1"

    def __enter__(self) -> "MockLLMServer":
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                body = json.loads(raw.decode("utf8"))
                with outer._lock:
                    idx = len(outer.requests)
                    outer.requests.append(body)
                payload = outer._handler_fn(idx, body)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


class HandbackTests(unittest.TestCase):
    def test_ping_pong_and_forced_replan(self) -> None:
        """Verifies plan->exec->2 failures->forced replan->plan->done on one trajectory."""

        def respond(idx: int, body: dict) -> bytes:
            model = body.get("model", "")
            if idx == 0:
                # Plan phase: try a blocked write first.
                return sse_tool_call("call_write", "write", {"path": "x.txt", "content": "nope"}, model)
            if idx == 1:
                # Plan phase: hand off to executor.
                return sse_tool_call(
                    "call_exec",
                    "handback_execute",
                    {"plan": "Read missing.txt then verify.", "replanIf": "missing.txt absent"},
                    model,
                )
            if idx == 2:
                # Exec phase: failure #1 (read missing file).
                return sse_tool_call("call_r1", "read", {"path": "missing_one.txt"}, model)
            if idx == 3:
                # Exec phase: failure #2 (triggers [plan review due]).
                return sse_tool_call("call_r2", "read", {"path": "missing_two.txt"}, model)
            if idx == 4:
                # Exec phase with reviewDue: non-replan tool must be blocked!
                return sse_tool_call("call_r3", "read", {"path": "should_be_blocked.txt"}, model)
            if idx == 5:
                # Exec phase: hand back to planner.
                return sse_tool_call(
                    "call_replan",
                    "handback_replan",
                    {"report": "Two reads failed; both files missing."},
                    model,
                )
            return sse_text("HANDBACK_DONE", model)

        with MockLLMServer(respond) as server, tempfile.TemporaryDirectory(prefix="handback-test-") as tmp:
            root = Path(tmp)
            agent_dir = root / "agent"
            workspace = root / "workspace"
            agent_dir.mkdir()
            workspace.mkdir()
            (agent_dir / "models.yml").write_text(
                f"""providers:
  mock:
    baseUrl: {server.url}
    apiKey: mock-key
    api: openai-completions
    models:
      - id: planner
        name: Mock Planner
        reasoning: false
        input: [text]
        contextWindow: 64000
        maxTokens: 4096
        cost: {{ input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }}
      - id: executor
        name: Mock Executor
        reasoning: false
        input: [text]
        contextWindow: 64000
        maxTokens: 4096
        cost: {{ input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }}
""",
                encoding="utf8",
            )
            (agent_dir / "config.yml").write_text(
                """modelRoles:
  default: mock/executor
  slow: mock/planner
""",
                encoding="utf8",
            )
            env = os.environ.copy()
            env["PI_CODING_AGENT_DIR"] = str(agent_dir)
            env.pop("OMP_PROFILE", None)

            proc = subprocess.run(
                [
                    OMP_BIN,
                    "-p",
                    "Test handback flow.",
                    "--model",
                    "mock/executor",
                    "--no-session",
                    "--no-lsp",
                    "--no-pty",
                    "--no-extensions",
                    "-e",
                    str(EXTENSION_PATH),
                    "--handback",
                    "--offline",
                ],
                cwd=str(workspace),
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertIn("HANDBACK_DONE", proc.stdout)

            models = [req.get("model") for req in server.requests]
            self.assertEqual(
                models,
                ["planner", "planner", "executor", "executor", "executor", "executor", "planner"],
                f"unexpected model sequence: {models}\nstdout={proc.stdout}\nstderr={proc.stderr}",
            )

            # Confirm write was blocked in plan phase.
            req1_text = json.dumps(server.requests[1].get("messages", []))
            self.assertIn("Handback plan phase is read-only", req1_text)

            # Confirm tool call was blocked when [plan review due].
            req5_text = json.dumps(server.requests[5].get("messages", []))
            self.assertIn("[plan review due]", req5_text)

            # Confirm planner received [plan review] report.
            req6_text = json.dumps(server.requests[6].get("messages", []))
            self.assertIn("[plan review]", req6_text)
            self.assertIn("Two reads failed", req6_text)


if __name__ == "__main__":
    unittest.main()
