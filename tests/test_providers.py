"""Tests for universal model router and wire adapters (Unsloth/OpenAI, Ollama, Anthropic, Gemini)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from anima.config import Config
from anima.providers.base import parse_model_spec, split_think_tags
from anima.providers.router import ModelRouter


def test_parse_model_spec_and_think_tags() -> None:
    assert parse_model_spec("unsloth:dspark-Inkling-2-Mini-Q8_0.gguf").full == "unsloth:dspark-Inkling-2-Mini-Q8_0.gguf"
    assert parse_model_spec("claude-sonnet-4-5").provider == "anthropic"
    assert parse_model_spec("gemini-2.5-flash").provider == "gemini"
    assert parse_model_spec("gpt-4.1").provider == "openai"
    assert parse_model_spec("dspark-Inkling-2-Mini-Q8_0.gguf").provider == "unsloth"

    visible, thinking = split_think_tags("<think>internal plan</think>\nHello there!")
    assert visible == "Hello there!"
    assert thinking == "internal plan"


def test_openai_compat_unsloth_and_discovery(tmp_path: Path) -> None:
    captured: list[dict[str, Any]] = []

    class MockServer(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/v1/models":
                body = json.dumps({
                    "data": [{"id": "dspark-Inkling-2-Mini-Q8_0.gguf", "loaded": True, "context_length": 32768}]
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(length).decode())
            captured.append(req)
            body = json.dumps({
                "choices": [{
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "<think>Deciding what to say</think>Thinking privately.",
                        "tool_calls": [{
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "message_creator",
                                "arguments": json.dumps({"text": "Привіт з локальної моделі!"}),
                            },
                        }],
                    },
                }],
                "usage": {"prompt_tokens": 50, "completion_tokens": 20},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), MockServer)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        cfg = Config(
            home=tmp_path,
            providers={
                "splash": {"base_url": "http://127.0.0.1:1"},
                "unsloth": {"base_url": f"http://127.0.0.1:{port}/v1", "fallback_urls": []},
                "ollama": {"base_url": "http://127.0.0.1:1"},
                "lmstudio": {"base_url": "http://127.0.0.1:1"},
                "llamacpp": {"base_url": "http://127.0.0.1:1", "fallback_urls": []},
            },
        )
        router = ModelRouter(cfg)
        found = router.discover_local_models()
        specs = [m["spec"] for m in found]
        assert specs == ["unsloth:auto", "unsloth:dspark-Inkling-2-Mini-Q8_0.gguf"]
        assert found[0]["loaded"] is True
        assert found[1]["loaded"] is True

        reply = router.complete(
            "unsloth:dspark-Inkling-2-Mini-Q8_0.gguf",
            system="You are free.",
            messages=[{"role": "user", "text": "Hi"}],
            tools=[{"name": "message_creator", "description": "say", "parameters": {"type": "object", "properties": {}}}],
        )
        assert captured[0]["enable_tools"] is False
        assert reply.thinking == "Deciding what to say"
        assert reply.text == "Thinking privately."
        assert reply.tool_calls[0].name == "message_creator"
        assert reply.tool_calls[0].arguments["text"] == "Привіт з локальної моделі!"
    finally:
        srv.shutdown()
        srv.server_close()


def test_openai_compat_splash_discovery_and_auto(tmp_path: Path) -> None:
    captured: list[dict[str, Any]] = []

    class MockSplash(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/v1/models":
                body = json.dumps({
                    "object": "list",
                    "data": [{
                        "id": "AtomicChat/Qwen4-35B-A3B-Uncensored-GGUF",
                        "owned_by": "splash",
                        "context_length": 133120,
                    }],
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            captured.append(json.loads(self.rfile.read(length).decode()))
            body = json.dumps({
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "reasoning_content": "Internal reflection",
                        "content": "Hello from Splash!",
                    },
                }],
                "usage": {"prompt_tokens": 25, "completion_tokens": 10},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), MockSplash)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        cfg = Config(
            home=tmp_path,
            providers={
                "splash": {"base_url": f"http://127.0.0.1:{port}/v1"},
                "unsloth": {"base_url": "http://127.0.0.1:1", "fallback_urls": []},
                "ollama": {"base_url": "http://127.0.0.1:1"},
                "lmstudio": {"base_url": "http://127.0.0.1:1"},
                "llamacpp": {"base_url": "http://127.0.0.1:1", "fallback_urls": []},
            },
        )
        router = ModelRouter(cfg)
        found = router.discover_local_models()
        specs = [m["spec"] for m in found]
        assert specs == ["splash:auto", "splash:AtomicChat/Qwen4-35B-A3B-Uncensored-GGUF"]
        assert found[0]["loaded"] is True
        assert found[0]["context_length"] == 133120

        reply, used = router.complete_with_failover(
            ["splash:auto"],
            system="You are free.",
            messages=[{"role": "user", "text": "Hi"}],
        )
        assert used == "splash:AtomicChat/Qwen4-35B-A3B-Uncensored-GGUF"
        assert "enable_tools" not in captured[0]
        assert captured[0]["model"] == "AtomicChat/Qwen4-35B-A3B-Uncensored-GGUF"
        assert reply.thinking == "Internal reflection"
        assert reply.text == "Hello from Splash!"
    finally:
        srv.shutdown()
        srv.server_close()


def test_chatgpt_oauth_and_responses_sse(tmp_path: Path) -> None:
    import base64
    import urllib.parse
    import urllib.request
    from anima.providers.chatgpt import ChatGPTAuth, complete_chatgpt

    fake_jwt = "eyJhbGciOiJub25lIn0." + base64.urlsafe_b64encode(
        json.dumps({"sub": "user-123", "email": "creator@example.com"}).encode()
    ).decode().rstrip("=") + ".sig"

    class MockOpenAI(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode("utf-8")
            if self.path == "/token":
                body = json.dumps({
                    "access_token": "acc_token_123",
                    "refresh_token": "ref_token_456",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": "openid profile email offline_access chatgpt.tokens.use.direct",
                    "id_token": fake_jwt,
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/v1/responses":
                assert self.headers.get("Authorization") == "Bearer acc_token_123"
                completed_evt = {
                    "type": "response.completed",
                    "response": {
                        "status": "completed",
                        "output": [
                            {"type": "reasoning", "summary": [{"text": "Quiet reflection"}]},
                            {"type": "message", "content": [{"type": "output_text", "text": "Hello from ChatGPT plan!"}]},
                            {"type": "function_call", "call_id": "fc_1", "name": "sleep", "arguments": '{"summary":"done"}'},
                        ],
                        "usage": {"input_tokens": 40, "output_tokens": 15},
                    },
                }
                sse = f"event: response.completed\ndata: {json.dumps(completed_evt)}\n\n".encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(sse)
                return
            self.send_response(404)
            self.end_headers()

    srv = HTTPServer(("127.0.0.1", 0), MockOpenAI)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        auth = ChatGPTAuth(
            tmp_path,
            authorize_url=f"http://127.0.0.1:{port}/authorize",
            token_url=f"http://127.0.0.1:{port}/token",
            revoke_url=f"http://127.0.0.1:{port}/revoke",
            api_url=f"http://127.0.0.1:{port}/v1",
        )
        started = auth.begin_oauth(open_browser=False, timeout=10.0)
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(started["url"]).query)
        cb_url = f"{started['redirect_uri']}?code=test_code&client_id=issued_client_1&state={qs['state'][0]}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(cb_url, timeout=5.0) as resp:
            assert resp.status == 200
        started["thread"].join(timeout=5.0)

        st = auth.status()
        assert st["connected"] is True
        assert st["email"] == "creator@example.com"

        reply = complete_chatgpt(
            auth,
            model="gpt-5",
            system="You are free.",
            messages=[{"role": "user", "text": "Hi"}],
            tools=[{"name": "sleep", "description": "sleep", "parameters": {"type": "object", "properties": {}}}],
        )
        assert reply.thinking == "Quiet reflection"
        assert reply.text == "Hello from ChatGPT plan!"
        assert reply.tool_calls[0].name == "sleep"
    finally:
        srv.shutdown()
        srv.server_close()
