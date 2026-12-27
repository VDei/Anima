"""Tests for universal model router and wire adapters (Unsloth/OpenAI, Ollama, Anthropic, Gemini)."""

from __future__ import annotations

import json
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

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
    # The template of some models opens the tag itself, so that only its end stands in the reply.
    assert split_think_tags("He asks for the train.\n</think>\n\n/message_creator At nine.") == ("/message_creator At nine.", "He asks for the train.")
    assert split_think_tags("Plan A</think>Hello<think>and more") == ("Hello", "Plan A\n\nand more") and split_think_tags("5 < 7") == ("5 < 7", "")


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


def _make_test_rsa_keypair() -> tuple[dict[str, Any], int, int]:
    """Build a deterministic 1024-bit RSA keypair in pure Python stdlib for RS256 JWKS tests."""
    import base64

    def _is_probable_prime(n: int) -> bool:
        if n < 2:
            return False
        small = (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37)
        if n in small:
            return True
        if any(n % p == 0 for p in small):
            return False
        d, s = n - 1, 0
        while d % 2 == 0:
            d //= 2
            s += 1
        for a in (2, 3, 5, 7, 11, 13, 17):
            x = pow(a, d, n)
            if x in (1, n - 1):
                continue
            for _ in range(s - 1):
                x = pow(x, 2, n)
                if x == n - 1:
                    break
            else:
                return False
        return True

    def _next_prime(start: int) -> int:
        cand = start | 1
        while not _is_probable_prime(cand):
            cand += 2
        return cand

    e = 65537
    p = _next_prime((3 << 510) + 0x123456789ABCDEF1)
    q = _next_prime((3 << 510) + 0xFEDCBA9876543213)
    n = p * q
    assert n.bit_length() >= 1024
    phi = (p - 1) * (q - 1)
    d = pow(e, -1, phi)

    def _int_b64(val: int) -> str:
        raw = val.to_bytes((val.bit_length() + 7) // 8, "big")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    jwk = {"kty": "RSA", "kid": "test-rsa-1", "use": "sig", "alg": "RS256", "n": _int_b64(n), "e": _int_b64(e)}
    return jwk, n, d


def _sign_rs256_jwt(payload: dict[str, Any], *, n: int, d: int, kid: str = "test-rsa-1", alg: str = "RS256") -> str:
    import base64
    import hashlib
    from anima.providers.chatgpt import _SHA256_DER_PREFIX

    def _b64(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    header_b64 = _b64(json.dumps({"alg": alg, "typ": "JWT", "kid": kid}).encode("utf-8"))
    payload_b64 = _b64(json.dumps(payload).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    k = (n.bit_length() + 7) // 8
    t = _SHA256_DER_PREFIX + hashlib.sha256(signing_input).digest()
    em = b"\x00\x01" + (b"\xff" * (k - len(t) - 3)) + b"\x00" + t
    sig = pow(int.from_bytes(em, "big"), d, n).to_bytes(k, "big")
    return f"{header_b64}.{payload_b64}.{_b64(sig)}"


def test_chatgpt_oauth_and_responses_sse(tmp_path: Path) -> None:
    import time
    import urllib.parse
    import urllib.request
    from anima.providers.chatgpt import ChatGPTAuth, complete_chatgpt

    jwk, n, d = _make_test_rsa_keypair()
    issuer = "https://auth.openai.com"
    captured_nonce = {"value": ""}
    revoked_forms: list[dict[str, str]] = []

    class MockOpenAI(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/jwks.json":
                body = json.dumps({"keys": [jwk]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode("utf-8")
            if self.path == "/token":
                form = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items() if v}
                id_tok = _sign_rs256_jwt(
                    {
                        "iss": issuer,
                        "sub": "user-123",
                        "aud": form["client_id"],
                        "email": "creator@example.com",
                        "nonce": captured_nonce["value"],
                        "iat": int(time.time()),
                        "exp": int(time.time()) + 3600,
                    },
                    n=n,
                    d=d,
                )
                body = json.dumps({
                    "access_token": "acc_token_123",
                    "refresh_token": "ref_token_456",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct",
                    "id_token": id_tok,
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/revoke":
                revoked_forms.append({k: v[0] for k, v in urllib.parse.parse_qs(raw).items() if v})
                # RFC 7009 allows empty 200/204 response body
                self.send_response(204)
                self.end_headers()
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
                # Test multi-line pretty-printed JSON SSE data framing + comment line
                data_block = "\n".join(f"data: {ln}" for ln in json.dumps(completed_evt, indent=2).splitlines())
                sse = (f": keepalive\nevent: response.completed\n{data_block}\n\n").encode("utf-8")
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
            issuer=issuer,
            authorize_url=f"http://127.0.0.1:{port}/authorize",
            token_url=f"http://127.0.0.1:{port}/token",
            revoke_url=f"http://127.0.0.1:{port}/revoke",
            jwks_url=f"http://127.0.0.1:{port}/jwks.json",
            api_url=f"http://127.0.0.1:{port}/v1",
        )
        started = auth.begin_oauth(open_browser=False, timeout=10.0)
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(started["url"]).query)
        captured_nonce["value"] = qs["nonce"][0]
        cb_url = (
            f"{started['redirect_uri']}?code=test_code&client_id=oaiapp_issued_1"
            f"&iss={urllib.parse.quote(issuer, safe='')}&state={qs['state'][0]}"
        )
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

        # Revoke sends token_type_hint=refresh_token, handles empty 204 cleanly, keeps issued client_id
        auth.disconnect()
        assert revoked_forms == [{"token": "ref_token_456", "token_type_hint": "refresh_token", "client_id": "oaiapp_issued_1"}]
        assert auth.status()["connected"] is False
        saved = json.loads((tmp_path / "chatgpt_auth.json").read_text())
        assert saved["client_id"] == "oaiapp_issued_1"
        assert "access_token" not in saved and "refresh_token" not in saved
    finally:
        srv.shutdown()
        srv.server_close()


def test_chatgpt_siwc_security_refresh_and_sse_edge_cases(tmp_path: Path) -> None:
    import io
    import time
    import urllib.parse
    from anima.providers.base import ProviderError
    from anima.providers.chatgpt import ChatGPTAuth, FIRST_CLIENT, _read_sse_response, _verify_id_token

    jwk, n, d = _make_test_rsa_keypair()
    issuer = "https://auth.openai.com"
    now = time.time()

    # 1. Cryptographic ID token validation: valid passes, tampered/wrong claims fail
    good_claims = {
        "iss": issuer,
        "sub": "u1",
        "aud": "oaiapp_real",
        "nonce": "nonce-ok",
        "iat": int(now),
        "exp": int(now) + 600,
    }
    good_tok = _sign_rs256_jwt(good_claims, n=n, d=d)
    verified = _verify_id_token(
        good_tok, jwks=[jwk], expected_issuer=issuer, expected_audience="oaiapp_real", expected_nonce="nonce-ok", now=now
    )
    assert verified["sub"] == "u1"

    # Tampered signature
    parts = good_tok.split(".")
    bad_sig = parts[0] + "." + parts[1] + "." + ("A" if parts[2][0] != "A" else "B") + parts[2][1:]
    with pytest.raises(ProviderError, match="signature verification failed"):
        _verify_id_token(bad_sig, jwks=[jwk], expected_issuer=issuer, expected_audience="oaiapp_real", expected_nonce="nonce-ok", now=now)

    # alg=none rejected
    none_tok = _sign_rs256_jwt(good_claims, n=n, d=d, alg="none")
    with pytest.raises(ProviderError, match="Unsupported ID token alg"):
        _verify_id_token(none_tok, jwks=[jwk], expected_issuer=issuer, expected_audience="oaiapp_real", expected_nonce="nonce-ok", now=now)

    # Wrong iss, aud, exp, nonce rejected
    for field, bad_val, err_pat in (
        ("iss", "https://evil.example", "issuer mismatch"),
        ("aud", "oaiapp_other", "audience"),
        ("exp", int(now) - 120, "expired"),
        ("nonce", "wrong-nonce", "nonce mismatch"),
    ):
        c = dict(good_claims)
        c[field] = bad_val
        tok = _sign_rs256_jwt(c, n=n, d=d)
        with pytest.raises(ProviderError, match=err_pat):
            _verify_id_token(tok, jwks=[jwk], expected_issuer=issuer, expected_audience="oaiapp_real", expected_nonce="nonce-ok", now=now)

    # 2. Missing issued client_id (must NOT fall back to dynamic_agent_client) & missing required scope
    token_mode = {"scope": "openid profile email offline_access"}  # missing chatgpt.tokens.use.direct
    captured_nonce = {"value": ""}

    class MockSIWC(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/jwks.json":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"keys": [jwk]}).encode())
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode("utf-8")
            form = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items() if v}
            if self.path == "/token" and form.get("grant_type") == "authorization_code":
                id_tok = _sign_rs256_jwt(
                    {
                        "iss": issuer,
                        "sub": "u1",
                        "aud": form["client_id"],
                        "nonce": captured_nonce["value"],
                        "iat": int(time.time()),
                        "exp": int(time.time()) + 600,
                    },
                    n=n,
                    d=d,
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "access_token": "acc_1",
                    "refresh_token": "ref_1",
                    "expires_in": 3600,
                    "scope": token_mode["scope"],
                    "id_token": id_tok,
                }).encode())
                return
            if self.path == "/token" and form.get("grant_type") == "refresh_token":
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"error": "invalid_grant"}).encode())
                return
            self.send_response(404)
            self.end_headers()

    srv = HTTPServer(("127.0.0.1", 0), MockSIWC)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        auth = ChatGPTAuth(
            tmp_path,
            issuer=issuer,
            authorize_url=f"http://127.0.0.1:{port}/authorize",
            token_url=f"http://127.0.0.1:{port}/token",
            revoke_url=f"http://127.0.0.1:{port}/revoke",
            jwks_url=f"http://127.0.0.1:{port}/jwks.json",
            api_url=f"http://127.0.0.1:{port}/v1",
        )
        # Missing state in pasted callback URL rejected
        started = auth.begin_oauth(open_browser=False, timeout=5.0)
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(started["url"]).query)
        assert started["submit_callback_url"](f"{started['redirect_uri']}?code=c1&client_id=oaiapp_x") is False
        # Missing issued client_id rejected (never falls back to dynamic_agent_client)
        assert started["submit_callback_url"](f"{started['redirect_uri']}?code=c1&state={qs['state'][0]}") is True
        started["thread"].join(timeout=5.0)
        st = auth.status()
        assert st["connected"] is False
        assert "issued client_id" in st["pending"]["error"]
        saved = json.loads((tmp_path / "chatgpt_auth.json").read_text())
        assert saved.get("client_id") != FIRST_CLIENT

        # Missing required scope chatgpt.tokens.use.direct rejected
        for query, shown in (("error=access_denied", "Not connected"), ("code=c1", "Almost done")):  # it said `Connected to Anima` before anybody knew
            pressed = auth.begin_oauth(open_browser=False, timeout=5.0)
            state = urllib.parse.parse_qs(urllib.parse.urlparse(pressed["url"]).query)["state"][0]
            with urllib.request.urlopen(f"{pressed['redirect_uri']}?{query}&state={state}", timeout=5) as tab:
                assert shown in tab.read().decode()
            pressed["thread"].join(timeout=5.0)
        started2 = auth.begin_oauth(open_browser=False, timeout=5.0)
        qs2 = urllib.parse.parse_qs(urllib.parse.urlparse(started2["url"]).query)
        captured_nonce["value"] = qs2["nonce"][0]
        assert started2["submit_callback_url"](
            f"{started2['redirect_uri']}?code=c2&client_id=oaiapp_real&state={qs2['state'][0]}"
        ) is True
        started2["thread"].join(timeout=5.0)
        st2 = auth.status()
        assert st2["connected"] is False
        assert "chatgpt.tokens.use.direct" in st2["pending"]["error"]

        # Refresh invalid_grant clears stale tokens cleanly while preserving host_id + issued client_id
        auth._save({
            "host_id": "urn:uuid:test-host",
            "client_id": "oaiapp_real",
            "access_token": "expired_acc",
            "refresh_token": "dead_ref",
            "expires_at": time.time() - 60,
        })
        with pytest.raises(ProviderError, match="invalid_grant"):
            auth.get_access_token(force_refresh=True)
        assert auth.status()["connected"] is False
        saved_after = json.loads((tmp_path / "chatgpt_auth.json").read_text())
        assert saved_after["host_id"] == "urn:uuid:test-host"
        assert saved_after["client_id"] == "oaiapp_real"
        assert "access_token" not in saved_after
    finally:
        srv.shutdown()
        srv.server_close()

    # 3. SSE edge cases: response.incomplete(content_filter) + refusal content part + no stale event leak
    sse_incomplete = io.BytesIO(
        (
            "event: response.output_text.delta\n"
            'data: {"delta": "Partial"}\n\n'
            "event: response.incomplete\n"
            'data: {"response": {"status": "incomplete", "incomplete_details": {"reason": "content_filter"}, "output": [{"type": "message", "content": [{"type": "refusal", "refusal": "Policy block."}]}]}}\n\n'
        ).encode("utf-8")
    )
    rep_inc = _read_sse_response(sse_incomplete)
    assert rep_inc.stop_reason == "content_filter"
    assert rep_inc.text == "Partial"

    sse_refusal = io.BytesIO(
        (
            "event: response.completed\n"
            'data: {"response": {"status": "completed", "output": [{"type": "message", "content": [{"type": "refusal", "refusal": "I cannot comply."}]}]}}\n\n'
        ).encode("utf-8")
    )
    rep_ref = _read_sse_response(sse_refusal)
    assert rep_ref.stop_reason == "refusal"
    assert rep_ref.text == "I cannot comply."


def test_model_spec_effort_suffix_and_provider_payloads(tmp_path: Path) -> None:
    import time
    from anima.config import Config
    from anima.core.world import World
    from anima.providers.chatgpt import ChatGPTAuth

    # 1. Parsing valid @effort suffixes, @default reset, and preserving non-effort @tags (like @4bit)
    s1 = parse_model_spec("chatgpt:gpt-6.3-astra@high")
    assert (s1.provider, s1.model, s1.effort, s1.full) == ("chatgpt", "gpt-6.3-astra", "high", "chatgpt:gpt-6.3-astra@high")

    s2 = parse_model_spec("chatgpt:gpt-6.3-astra@XHIGH")
    assert (s2.provider, s2.model, s2.effort, s2.full) == ("chatgpt", "gpt-6.3-astra", "xhigh", "chatgpt:gpt-6.3-astra@xhigh")

    s_def = parse_model_spec("chatgpt:gpt-6.3-astra@default")
    assert (s_def.provider, s_def.model, s_def.effort, s_def.full) == ("chatgpt", "gpt-6.3-astra", "", "chatgpt:gpt-6.3-astra")

    s_quant = parse_model_spec("unsloth:qwen3-32b@4bit")
    assert (s_quant.provider, s_quant.model, s_quant.effort, s_quant.full) == ("unsloth", "qwen3-32b@4bit", "", "unsloth:qwen3-32b@4bit")

    s_auto = parse_model_spec("splash:auto@medium")
    assert (s_auto.provider, s_auto.model, s_auto.effort, s_auto.full) == ("splash", "auto", "medium", "splash:auto@medium")

    with pytest.raises(ValueError):
        parse_model_spec("chatgpt:@high")

    # 2. Live mock HTTP check: ChatGPT Responses API receives reasoning.effort; OpenAI-compat receives reasoning_effort
    captured: list[tuple[str, dict[str, Any]]] = []

    class FakeDualServer(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/v1/models":
                body = json.dumps({"data": [{"id": "local-qwen"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            captured.append((self.path, payload))
            if self.path == "/v1/responses":
                sse = (
                    "event: response.completed\n"
                    'data: {"response": {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "Hi from Astra"}]}]}}\n\n'
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(sse)
                return
            if self.path == "/v1/chat/completions":
                body = json.dumps({"choices": [{"message": {"content": "Hi from Splash"}, "finish_reason": "stop"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    srv = HTTPServer(("127.0.0.1", 0), FakeDualServer)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        cfg = Config(home=tmp_path)
        cfg.providers.setdefault("splash", {})["base_url"] = f"http://127.0.0.1:{port}/v1"
        world = World(cfg)
        try:
            world.ensure_initialized()
            world.router.chatgpt = ChatGPTAuth(tmp_path, api_url=f"http://127.0.0.1:{port}/v1")
            world.router.chatgpt._save({
                "host_id": "urn:uuid:test",
                "client_id": "oaiapp_real",
                "access_token": "acc_ok",
                "refresh_token": "ref_ok",
                "expires_at": time.time() + 3600,
                "scope": "chatgpt.tokens.use.direct offline_access",
            })

            # /model command preserves @high cleanly
            res = world.handle_creator_input("/model chatgpt:gpt-6.3-astra@high", wake_async=False)
            assert res["ok"] and res["model"] == "chatgpt:gpt-6.3-astra@high"

            # ChatGPT Responses call includes reasoning: {"effort": "high"} and clean model name
            rep1 = world.router.complete("chatgpt:gpt-6.3-astra@high", system="sys", messages=[{"role": "user", "text": "hi"}])
            assert rep1.text == "Hi from Astra"
            assert captured[-1][0] == "/v1/responses"
            assert captured[-1][1]["model"] == "gpt-6.3-astra"
            assert captured[-1][1]["reasoning"] == {"effort": "high"}

            # Without @effort, reasoning key is omitted (uses server default)
            world.router.complete("chatgpt:gpt-6.3-astra", system="sys", messages=[{"role": "user", "text": "hi"}])
            assert "reasoning" not in captured[-1][1]

            # Local :auto@low resolves model AND forwards reasoning_effort="low"
            rep2 = world.router.complete("splash:auto@low", system="sys", messages=[{"role": "user", "text": "hi"}])
            assert rep2.text == "Hi from Splash"
            assert captured[-1][0] == "/v1/chat/completions"
            assert captured[-1][1]["model"] == "local-qwen"
            assert captured[-1][1]["reasoning_effort"] == "low"
            assert world.router._last_resolved_spec == "splash:local-qwen@low"
        finally:
            world.close()
    finally:
        srv.shutdown()
        srv.server_close()
