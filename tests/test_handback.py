"""Offline end-to-end test for handback using a local OpenAI-compatible mock server."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
EXTENSION_PATH = REPO_ROOT / "plugins" / "handback" / "index.ts"
OMP_BIN = "omp"

# Reported on every response so omp treats each model's prompt cache as warm, as a
# caching provider would. omp only rebuilds a model's system prompt when its cache is cold.
USAGE = {"prompt_tokens": 10, "prompt_tokens_details": {"cached_tokens": 8}}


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
        "usage": {**USAGE, "completion_tokens": 2, "total_tokens": 12},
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
        "usage": {**USAGE, "completion_tokens": 5, "total_tokens": 15},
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


class RpcSession:
    """omp in RPC mode with a background reader that queues JSON frames."""

    def __init__(self, test: unittest.TestCase, cwd: Path, env: dict[str, str]) -> None:
        self._test = test
        self._process = subprocess.Popen(
            [
                OMP_BIN,
                "--mode",
                "rpc",
                "--no-session",
                "--no-lsp",
                "--no-pty",
                "--no-extensions",
                "-e",
                str(EXTENSION_PATH),
                "--model",
                "mock/executor",
                "--offline",
            ],
            cwd=str(cwd),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf8",
        )
        self._frames: queue.Queue[dict] = queue.Queue()
        self._deadline = time.monotonic() + 60
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self._process.stdout is not None
        for line in self._process.stdout:
            try:
                self._frames.put(json.loads(line))
            except json.JSONDecodeError:
                pass

    def _next_frame(self) -> dict:
        return self._frames.get(timeout=max(0.1, self._deadline - time.monotonic()))

    def __enter__(self) -> "RpcSession":
        while self._next_frame().get("type") != "ready":
            pass
        return self

    def send(self, cmd_id: str, payload: dict) -> None:
        assert self._process.stdin is not None
        self._process.stdin.write(json.dumps({**payload, "id": cmd_id}) + "\n")
        self._process.stdin.flush()

    def wait_for(self, cmd_id: str, frame_type: str) -> dict:
        while True:
            frame = self._next_frame()
            if frame.get("id") != cmd_id:
                continue
            if frame.get("type") == frame_type:
                return frame
            if frame.get("type") == "response" and not frame.get("success", False):
                self._test.fail(f"RPC command failed: {frame}")

    def prompt(self, cmd_id: str, message: str) -> None:
        self.send(cmd_id, {"type": "prompt", "message": message})
        self.wait_for(cmd_id, "prompt_result")

    def __exit__(self, *exc: object) -> None:
        process = self._process
        try:
            if process.stdin is not None:
                process.stdin.close()
            process.wait(timeout=10)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            for pipe in (process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()


class HandbackTests(unittest.TestCase):
    def assertCachePrefixPerModel(self, requests: list[dict]) -> None:
        """Each request must extend the same model's previous request unchanged, so its prompt cache hits."""
        previous: dict[str, dict] = {}
        for i, req in enumerate(requests):
            model = req.get("model", "")
            prior = previous.get(model)
            if prior is not None:
                self.assertEqual(req.get("tools"), prior.get("tools"), f"request {i}: {model} tool list changed")
                prior_messages = prior.get("messages", [])
                self.assertEqual(
                    req.get("messages", [])[: len(prior_messages)],
                    prior_messages,
                    f"request {i}: {model} prompt does not extend its previous request",
                )
            previous[model] = req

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

            # Each request opens with its own phase's instructions, at a fixed position.
            plan_header = "Handback \\u2014 Plan mode"
            exec_header = "Handback \\u2014 Execution mode"
            for req in server.requests:
                messages = req.get("messages", [])
                expected, other = (plan_header, exec_header) if req.get("model") == "planner" else (exec_header, plan_header)
                self.assertIn(expected, json.dumps(messages[1]))
                self.assertEqual(json.dumps(messages).count(expected), 1)
                self.assertNotIn(other, json.dumps(messages))

            self.assertCachePrefixPerModel(server.requests)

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

    def _setup_sandbox(self, root: Path, server_url: str, planner_role: str = "mock/planner") -> tuple[Path, dict[str, str]]:
        agent_dir = root / "agent"
        workspace = root / "workspace"
        agent_dir.mkdir()
        workspace.mkdir()
        (workspace / "a.txt").write_text("alpha\n", encoding="utf8")
        (workspace / "b.txt").write_text("beta\n", encoding="utf8")
        (agent_dir / "models.yml").write_text(
            f"""providers:
  mock:
    baseUrl: {server_url}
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
            f"""modelRoles:
  default: mock/executor
  slow: {planner_role}
""",
            encoding="utf8",
        )
        env = os.environ.copy()
        env["PI_CODING_AGENT_DIR"] = str(agent_dir)
        env.pop("OMP_PROFILE", None)
        return workspace, env

    def test_same_planner_and_executor_runs_single_agent(self) -> None:
        def respond(idx: int, body: dict) -> bytes:
            model = body.get("model", "")
            if idx == 0:
                return sse_tool_call("c_w", "write", {"path": "out.txt", "content": "direct"}, model)
            return sse_text("SINGLE_DONE", model)

        with MockLLMServer(respond) as server, tempfile.TemporaryDirectory(prefix="handback-test-") as tmp:
            workspace, env = self._setup_sandbox(Path(tmp), server.url, planner_role="mock/executor")
            proc = subprocess.run(
                [
                    OMP_BIN,
                    "-p",
                    "Write out.txt.",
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
            self.assertIn("SINGLE_DONE", proc.stdout)
            self.assertEqual([req.get("model") for req in server.requests], ["executor", "executor"])
            self.assertEqual((workspace / "out.txt").read_text(encoding="utf8"), "direct")
            for req in server.requests:
                tool_names = [t.get("function", {}).get("name") for t in req.get("tools", [])]
                self.assertNotIn("handback_execute", tool_names)
                self.assertNotIn("handback_replan", tool_names)
                self.assertNotIn("Handback \\u2014", json.dumps(req.get("messages", [])))

    def test_off_by_default_and_tools_inactive(self) -> None:
        def respond(_idx: int, body: dict) -> bytes:
            return sse_text("PLAIN_OK", body.get("model", ""))

        with MockLLMServer(respond) as server, tempfile.TemporaryDirectory(prefix="handback-test-") as tmp:
            workspace, env = self._setup_sandbox(Path(tmp), server.url)
            proc = subprocess.run(
                [
                    OMP_BIN,
                    "-p",
                    "Reply with PLAIN_OK.",
                    "--model",
                    "mock/executor",
                    "--no-session",
                    "--no-lsp",
                    "--no-pty",
                    "--no-extensions",
                    "-e",
                    str(EXTENSION_PATH),
                    "--offline",
                ],
                cwd=str(workspace),
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertIn("PLAIN_OK", proc.stdout)
            self.assertEqual([req.get("model") for req in server.requests], ["executor"])
            tool_names = [t.get("function", {}).get("name") for t in server.requests[0].get("tools", [])]
            self.assertNotIn("handback_execute", tool_names)
            self.assertNotIn("handback_replan", tool_names)

    def test_pure_question_stays_on_planner(self) -> None:
        def respond(_idx: int, body: dict) -> bytes:
            return sse_text("ANSWER_ONLY", body.get("model", ""))

        with MockLLMServer(respond) as server, tempfile.TemporaryDirectory(prefix="handback-test-") as tmp:
            workspace, env = self._setup_sandbox(Path(tmp), server.url)
            proc = subprocess.run(
                [
                    OMP_BIN,
                    "-p",
                    "Explain what a mutex is.",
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
            self.assertIn("ANSWER_ONLY", proc.stdout)
            self.assertEqual([req.get("model") for req in server.requests], ["planner"])
            tool_names = [t.get("function", {}).get("name") for t in server.requests[0].get("tools", [])]
            self.assertIn("handback_execute", tool_names)
            self.assertIn("handback_replan", tool_names)

    def test_scheduled_review_and_rpc_toggle(self) -> None:
        def respond(idx: int, body: dict) -> bytes:
            model = body.get("model", "")
            if idx == 0:
                return sse_tool_call("c_exec", "handback_execute", {"plan": "Read a.txt and b.txt."}, model)
            if idx == 1:
                return sse_tool_call("c_ra", "read", {"path": "a.txt"}, model)
            if idx == 2:
                return sse_tool_call("c_rb", "read", {"path": "b.txt"}, model)
            if idx == 3:
                # Scheduled review due after 2 exec steps: read must be blocked.
                return sse_tool_call("c_blk", "read", {"path": "a.txt"}, model)
            if idx == 4:
                return sse_tool_call("c_rep", "handback_replan", {"report": "Read both files."}, model)
            if idx == 5:
                return sse_text("REVIEW_DONE", model)
            return sse_text("AFTER_OFF", model)

        with MockLLMServer(respond) as server, tempfile.TemporaryDirectory(prefix="handback-test-") as tmp:
            workspace, env = self._setup_sandbox(Path(tmp), server.url)
            with RpcSession(self, workspace, env) as rpc:
                rpc.prompt("1", "/handback on")
                rpc.prompt("2", "/handback every 2")
                rpc.prompt("3", "Read the files.")
                rpc.prompt("4", "/handback off")
                rpc.prompt("5", "Now run off.")

            models = [req.get("model") for req in server.requests]
            self.assertEqual(
                models,
                ["planner", "executor", "executor", "executor", "executor", "planner", "executor"],
                f"unexpected sequence: {models}",
            )
            self.assertIn("Scheduled review reached after 2 execution steps", json.dumps(server.requests[4].get("messages", [])))
            self.assertIn("[plan review]", json.dumps(server.requests[5].get("messages", [])))
            # Off: no phase instructions. omp may keep the tools listed while the cache is warm.
            self.assertNotIn("Handback \\u2014", json.dumps(server.requests[6].get("messages", [])))

    def test_user_steer_mid_execution_hands_back_with_report(self) -> None:
        exec_started = threading.Event()
        release_exec = threading.Event()

        def respond(idx: int, body: dict) -> bytes:
            model = body.get("model", "")
            if idx == 0:
                return sse_tool_call("c_exec", "handback_execute", {"plan": "Read a.txt then b.txt."}, model)
            if idx == 1:
                # Hold the executor's first request until the user's steer is queued.
                exec_started.set()
                release_exec.wait(timeout=30)
                return sse_tool_call("c_ra", "read", {"path": "a.txt"}, model)
            if idx == 2:
                return sse_tool_call("c_rep", "handback_replan", {"report": "Read a.txt; b.txt not read yet."}, model)
            if idx == 3:
                return sse_tool_call("c_exec2", "handback_execute", {"plan": "Read b.txt only."}, model)
            if idx == 4:
                # Executor ends the run while still in the execution phase.
                return sse_text("EXEC_DONE", model)
            return sse_text("IDLE_PLANNED", model)

        with MockLLMServer(respond) as server, tempfile.TemporaryDirectory(prefix="handback-test-") as tmp:
            workspace, env = self._setup_sandbox(Path(tmp), server.url)
            with RpcSession(self, workspace, env) as rpc:
                rpc.prompt("1", "/handback on")
                rpc.send("2", {"type": "prompt", "message": "Read the files."})
                self.assertTrue(exec_started.wait(timeout=30), "executor request never arrived")
                rpc.send("3", {"type": "steer", "message": "Actually, only read b.txt."})
                rpc.wait_for("3", "response")
                release_exec.set()
                rpc.wait_for("2", "prompt_result")
                rpc.prompt("4", "Thanks, anything else?")

            models = [req.get("model") for req in server.requests]
            self.assertEqual(
                models,
                ["planner", "executor", "executor", "planner", "executor", "planner"],
                f"unexpected sequence: {models}",
            )
            # The in-flight read ran; the executor then saw the user message and the hand-back request.
            req2_text = json.dumps(server.requests[2].get("messages", []))
            self.assertIn("alpha", req2_text)
            self.assertIn("Actually, only read b.txt.", req2_text)
            self.assertIn("The user sent the message above while you were working", req2_text)
            # The planner reviews the executor's report.
            req3_text = json.dumps(server.requests[3].get("messages", []))
            self.assertIn("[plan review]", req3_text)
            self.assertIn("b.txt not read yet", req3_text)
            self.assertIn("The user sent a message while execution was running.", req3_text)
            self.assertCachePrefixPerModel(server.requests)


if __name__ == "__main__":
    unittest.main()
