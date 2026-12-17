from __future__ import annotations

import json
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from analystagent.eval.dataset import EvalItem
from analystagent.ops.stub_gemini import handle_gemini

DECLINE_TEXT = "The stub model only knows the benchmark questions, so it declines this one."
CONFIG_PATH = "/__stub/config"


class StubState:
    def __init__(self, items: list[EvalItem], latency_ms: float, error_rate: float) -> None:
        self.items = items
        self.latency_ms = latency_ms
        self.error_rate = error_rate
        self.requests = 0
        self.failures = 0
        self.require_signature = True
        self.quota_mode: str | None = None
        self.valid_key: str | None = None
        self.issued: set[str] = set()
        self.counter = 0
        self.lock = threading.Lock()
        self.random = random.Random(7)

    def should_fail(self) -> bool:
        with self.lock:
            self.requests += 1
            fail = self.error_rate > 0 and self.random.random() < self.error_rate
            if fail:
                self.failures += 1
            return fail

    def match(self, text: str) -> EvalItem | None:
        for item in self.items:
            if item.question in text:
                return item
        return None


def _tool_payload(name: str, arguments: dict[str, Any], prompt_tokens: int) -> dict[str, Any]:
    return {
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_stub",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(arguments)},
                        }
                    ],
                },
            }
        ],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 24},
    }


def build_reply(state: StubState, messages: list[dict[str, Any]]) -> dict[str, Any]:
    prompt_tokens = max(1, len(json.dumps(messages, ensure_ascii=False)) // 4)
    first_user = next((m["content"] for m in messages if m.get("role") == "user"), "")
    item = state.match(str(first_user))
    if item is None:
        return _tool_payload("final_answer", {"answer": DECLINE_TEXT, "sql": ""}, prompt_tokens)
    if messages and messages[-1].get("role") == "tool":
        return _tool_payload(
            "final_answer", {"answer": "Done.", "sql": item.golden_sql or ""}, prompt_tokens
        )
    if item.expect == "decline" or not item.golden_sql:
        return _tool_payload(
            "final_answer", {"answer": "The database cannot answer this.", "sql": ""}, prompt_tokens
        )
    return _tool_payload("run_sql", {"sql": item.golden_sql}, prompt_tokens)


def make_handler(state: StubState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any) -> None:
            return

        def _send(self, status: int, payload: dict[str, Any]) -> None:
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _body(self) -> dict[str, Any]:
            length = int(self.headers.get("content-length", "0"))
            try:
                parsed = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                return {}
            return parsed if isinstance(parsed, dict) else {}

        def _gemini(self, method: str, body: dict[str, Any]) -> bool:
            headers = {k.lower(): v for k, v in self.headers.items()}
            with state.lock:
                handled = handle_gemini(state, method, self.path, headers, body)
            if handled is None:
                return False
            self._send(*handled)
            return True

        def do_GET(self) -> None:
            if self._gemini("GET", {}):
                return
            if self.path == CONFIG_PATH:
                self._send(
                    200,
                    {
                        "latency_ms": state.latency_ms,
                        "error_rate": state.error_rate,
                        "requests": state.requests,
                        "failures": state.failures,
                        "require_signature": state.require_signature,
                        "quota_mode": state.quota_mode,
                    },
                )
                return
            self._send(404, {"error": "not found"})

        def do_POST(self) -> None:
            body = self._body()
            if self.path == CONFIG_PATH:
                if "latency_ms" in body:
                    state.latency_ms = max(0.0, float(body["latency_ms"]))
                if "error_rate" in body:
                    state.error_rate = min(1.0, max(0.0, float(body["error_rate"])))
                if "require_signature" in body:
                    state.require_signature = bool(body["require_signature"])
                if "quota_mode" in body:
                    state.quota_mode = body["quota_mode"] or None
                if "valid_key" in body:
                    state.valid_key = body["valid_key"] or None
                self._send(200, {"latency_ms": state.latency_ms, "error_rate": state.error_rate})
                return
            if state.latency_ms:
                time.sleep(state.latency_ms / 1000.0)
            if state.should_fail():
                self._send(503, {"error": {"message": "stub outage"}})
                return
            if self._gemini("POST", body):
                return
            messages = body.get("messages") or []
            self._send(200, build_reply(state, messages))

    return Handler


class StubLLMServer:
    def __init__(
        self,
        items: list[EvalItem],
        host: str = "127.0.0.1",
        port: int = 0,
        latency_ms: float = 0.0,
        error_rate: float = 0.0,
    ) -> None:
        self.state = StubState(items, latency_ms, error_rate)
        self._server = ThreadingHTTPServer((host, port), make_handler(self.state))
        self._server.daemon_threads = True
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return int(self._server.server_port)

    @property
    def base_url(self) -> str:
        return f"http://{self._server.server_address[0]}:{self.port}/v1"

    @property
    def gemini_url(self) -> str:
        return f"http://{self._server.server_address[0]}:{self.port}/v1beta"

    def start(self) -> StubLLMServer:
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def serve_forever(self) -> None:
        self._server.serve_forever()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
