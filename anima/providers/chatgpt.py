"""Sign in with ChatGPT (OpenAI OAuth PKCE + Responses API SSE) for Anima.

Allows beings to run on the creator's ChatGPT Plus/Pro/Codex subscription via
`chatgpt:<model>` with automatic browser verification and token refresh.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from .base import ProviderError, Reply, ToolCall, Usage, safe_json_loads

AUTHORIZE_URL = "https://auth.openai.com/api/accounts/authorize"
TOKEN_URL = "https://auth.openai.com/api/accounts/oauth/token"
REVOKE_URL = "https://auth.openai.com/api/accounts/oauth/revoke"
API_URL = "https://api.openai.com/v1"
RESOURCE = "https://api.openai.com/v1"
USAGE_URL = "https://chatgpt.com/settings/usage"

FIRST_CLIENT = "dynamic_agent_client"
AGENT_NAME = "Anima"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
SCOPES = ("openid", "profile", "email", "offline_access", "resource.invoke", PLAN_SCOPE)
CALLBACK_HOST = "127.0.0.1"
CALLBACK_PORT = 1455
CALLBACK_PATH = "/auth/callback"
USER_AGENT = "Anima/1.0"


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _pkce_pair() -> tuple[str, str]:
    verifier = _b64url(secrets.token_bytes(48))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def _decode_jwt_payload(jwt_str: str) -> dict[str, Any]:
    parts = jwt_str.split(".")
    if len(parts) < 2:
        return {}
    padded = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _form_post(url: str, form: dict[str, str], *, timeout: float = 20.0) -> tuple[int, dict[str, Any]]:
    body = urllib.parse.urlencode(form).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    handlers: list[Any] = []
    if "127.0.0.1" in url or "localhost" in url:
        handlers.append(urllib.request.ProxyHandler({}))
    if url.startswith("https://"):
        handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(1_000_000)
            return resp.status, json.loads(raw.decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        raw = b""
        try:
            raw = exc.read(65536)
        except Exception:
            pass
        try:
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            data = {"error": raw.decode("utf-8", errors="replace") or str(exc.reason)}
        return exc.code, data if isinstance(data, dict) else {"error": str(data)}
    except Exception as exc:
        raise ProviderError(f"ChatGPT OAuth network error ({url}): {exc}", retryable=True) from None


class ChatGPTAuth:
    """Manages Sign in with ChatGPT OAuth sessions for an Anima home."""

    def __init__(
        self,
        home: Path,
        *,
        authorize_url: str = AUTHORIZE_URL,
        token_url: str = TOKEN_URL,
        revoke_url: str = REVOKE_URL,
        api_url: str = API_URL,
    ) -> None:
        self.home = Path(home)
        self.auth_path = self.home / "chatgpt_auth.json"
        self.authorize_url = authorize_url
        self.token_url = token_url
        self.revoke_url = revoke_url
        self.api_url = api_url.rstrip("/")
        self._lock = threading.RLock()
        self._pending_lock = threading.Lock()
        self._pending_status: dict[str, Any] = {"state": "idle"}

    def _load(self) -> dict[str, Any]:
        if not self.auth_path.exists():
            return {}
        try:
            data = json.loads(self.auth_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save(self, data: dict[str, Any]) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        tmp = self.auth_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.auth_path)

    def status(self) -> dict[str, Any]:
        with self._lock:
            rec = self._load()
        connected = bool(rec.get("access_token") and rec.get("refresh_token"))
        with self._pending_lock:
            pending = dict(self._pending_status)
        return {
            "connected": connected,
            "email": rec.get("email") or "",
            "usage_url": USAGE_URL,
            "pending": pending,
        }

    def disconnect(self) -> None:
        with self._lock:
            rec = self._load()
            rt = rec.get("refresh_token")
            cid = rec.get("client_id")
            if rt and cid:
                try:
                    _form_post(self.revoke_url, {"token": rt, "client_id": cid}, timeout=8.0)
                except Exception:
                    pass
            # Keep host_id and client_id for future re-sign-in, strip all tokens
            cleaned = {k: rec[k] for k in ("host_id", "client_id") if rec.get(k)}
            self._save(cleaned)
        with self._pending_lock:
            self._pending_status = {"state": "idle"}

    def begin_oauth(self, *, open_browser: bool = True, timeout: float = 300.0) -> dict[str, Any]:
        """Start local callback server, build verification URL, and finish sign-in in background."""
        with self._lock:
            rec = self._load()
            if not rec.get("host_id"):
                rec["host_id"] = f"urn:uuid:{uuid.uuid4()}"
                self._save(rec)
            client_id = str(rec.get("client_id") or FIRST_CLIENT)
            host_id = str(rec["host_id"])

        verifier, challenge = _pkce_pair()
        state = _b64url(secrets.token_bytes(24))
        nonce = _b64url(secrets.token_bytes(24))
        result_box: dict[str, Any] = {}
        got_callback = threading.Event()

        class CallbackHandler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != CALLBACK_PATH:
                    self.send_response(404)
                    self.end_headers()
                    return
                qs = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items() if v}
                if qs.get("state") != state:
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b"Invalid OAuth state.")
                    return
                result_box["params"] = qs
                got_callback.set()
                html = (
                    "<!doctype html><html><body style='font-family:system-ui;padding:40px;text-align:center'>"
                    "<h2>Connected to Anima</h2>"
                    "<p>You can close this tab and return to Anima.</p>"
                    "</body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)

        class _ReusableHTTPServer(HTTPServer):
            allow_reuse_address = True

        try:
            srv = _ReusableHTTPServer((CALLBACK_HOST, CALLBACK_PORT), CallbackHandler)
        except OSError:
            srv = _ReusableHTTPServer((CALLBACK_HOST, 0), CallbackHandler)
        port = srv.server_address[1]
        redirect_uri = f"http://{CALLBACK_HOST}:{port}{CALLBACK_PATH}"

        def submit_callback_url(raw_url: str) -> bool:
            """Accept a pasted redirect URL (for headless VPS without SSH port forwarding)."""
            cleaned = str(raw_url or "").strip()
            if not cleaned:
                return False
            parsed = urllib.parse.urlparse(cleaned)
            qs = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items() if v}
            if not qs.get("code") and not qs.get("error"):
                return False
            if qs.get("state") and qs.get("state") != state:
                return False
            result_box["params"] = qs
            got_callback.set()
            return True

        params: dict[str, str] = {
            "client_id": client_id,
            "ext_agent_host_id": host_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "scope": " ".join(SCOPES),
            "resource": RESOURCE,
            "state": state,
            "nonce": nonce,
            "code_challenge_method": "S256",
            "code_challenge": challenge,
        }
        if client_id == FIRST_CLIENT:
            params["agent_name_hint"] = AGENT_NAME
        auth_url = self.authorize_url + "?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)

        with self._pending_lock:
            self._pending_status = {"state": "waiting", "url": auth_url}

        def _finish() -> None:
            srv.timeout = 1.0
            deadline = time.monotonic() + timeout
            try:
                while not got_callback.is_set() and time.monotonic() < deadline:
                    srv.handle_request()
            finally:
                srv.server_close()

            if not got_callback.is_set():
                with self._pending_lock:
                    self._pending_status = {"state": "error", "error": "Sign-in timed out."}
                return

            cb = result_box.get("params") or {}
            if cb.get("error"):
                with self._pending_lock:
                    self._pending_status = {"state": "error", "error": str(cb.get("error_description") or cb["error"])}
                return

            code = str(cb.get("code") or "")
            final_client = str(cb.get("client_id") or client_id)
            if not code:
                with self._pending_lock:
                    self._pending_status = {"state": "error", "error": "No authorization code returned."}
                return

            try:
                status, data = _form_post(self.token_url, {
                    "grant_type": "authorization_code",
                    "client_id": final_client,
                    "code": code,
                    "code_verifier": verifier,
                    "redirect_uri": redirect_uri,
                    "resource": RESOURCE,
                })
                if status != 200 or not data.get("access_token"):
                    raise ProviderError(f"Token exchange failed (HTTP {status}): {data.get('error', 'unknown')}")
                claims = _decode_jwt_payload(str(data.get("id_token") or ""))
                expires_in = float(data.get("expires_in") or 3600)
                with self._lock:
                    cur = self._load()
                    cur.update({
                        "host_id": host_id,
                        "client_id": final_client,
                        "access_token": str(data["access_token"]),
                        "refresh_token": str(data.get("refresh_token") or cur.get("refresh_token") or ""),
                        "expires_at": time.time() + min(expires_in, 86400.0),
                        "email": str(claims.get("email") or ""),
                        "subject": str(claims.get("sub") or ""),
                        "scope": str(data.get("scope") or ""),
                    })
                    self._save(cur)
                with self._pending_lock:
                    self._pending_status = {"state": "connected", "email": str(claims.get("email") or "")}
            except Exception as exc:
                with self._pending_lock:
                    self._pending_status = {"state": "error", "error": str(exc)}

        thread = threading.Thread(target=_finish, name="anima-chatgpt-oauth", daemon=True)
        thread.start()
        if open_browser:
            webbrowser.open(auth_url)
        return {
            "url": auth_url,
            "redirect_uri": redirect_uri,
            "thread": thread,
            "submit_callback_url": submit_callback_url,
        }

    def get_access_token(self, *, force_refresh: bool = False) -> str:
        with self._lock:
            rec = self._load()
            token = str(rec.get("access_token") or "")
            refresh = str(rec.get("refresh_token") or "")
            client_id = str(rec.get("client_id") or "")
            expires_at = float(rec.get("expires_at") or 0.0)
            if not token:
                raise ProviderError("ChatGPT subscription is not connected. Click 'Connect ChatGPT' in Settings or run `anima chatgpt connect`.")
            if not force_refresh and time.time() < expires_at - 180.0:
                return token
            if not refresh or not client_id:
                return token

            status, data = _form_post(self.token_url, {
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": refresh,
                "resource": RESOURCE,
            })
            if status != 200 or not data.get("access_token"):
                raise ProviderError(
                    f"ChatGPT token refresh failed (HTTP {status}). Please reconnect ChatGPT subscription.",
                    retryable=status in (429, 500, 502, 503, 504),
                    status=status,
                )
            rec["access_token"] = str(data["access_token"])
            if data.get("refresh_token"):
                rec["refresh_token"] = str(data["refresh_token"])
            rec["expires_at"] = time.time() + min(float(data.get("expires_in") or 3600), 86400.0)
            self._save(rec)
            return rec["access_token"]

    def list_models(self, *, timeout: float = 10.0) -> list[dict[str, Any]]:
        token = self.get_access_token()
        url = f"{self.api_url}/models"
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json", "User-Agent": USER_AGENT},
            method="GET",
        )
        handlers: list[Any] = []
        if "127.0.0.1" in url or "localhost" in url:
            handlers.append(urllib.request.ProxyHandler({}))
        if url.startswith("https://"):
            handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
        opener = urllib.request.build_opener(*handlers)
        try:
            with opener.open(req, timeout=timeout) as resp:
                data = json.loads(resp.read(1_000_000).decode("utf-8", errors="replace"))
        except Exception as exc:
            raise ProviderError(f"Failed to list ChatGPT models: {exc}", retryable=True) from None

        rows = data.get("data") or data.get("models") or []
        out: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            mid = str(row.get("slug") or row.get("id") or "").strip()
            if not mid:
                continue
            out.append({
                "id": mid,
                "context_length": row.get("context_window") or row.get("context_length"),
            })
        return out


def _to_responses_input(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role", "user")
        if role == "assistant":
            if msg.get("text"):
                items.append({
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": str(msg["text"])}],
                })
            for tc in msg.get("tool_calls") or []:
                items.append({
                    "type": "function_call",
                    "call_id": str(tc["id"]),
                    "name": str(tc["name"]),
                    "arguments": json.dumps(tc.get("arguments") or {}, ensure_ascii=False),
                })
        elif role == "tool":
            items.append({
                "type": "function_call_output",
                "call_id": str(msg.get("tool_call_id") or ""),
                "output": str(msg.get("content") or ""),
            })
        else:
            content_u: list[dict[str, Any]] = []
            text_val = str(msg.get("text") or msg.get("content") or "")
            if text_val:
                content_u.append({"type": "input_text", "text": text_val})
            for img in msg.get("images") or []:
                b64 = img.get("data_b64") or ""
                mime = img.get("mime_type") or "image/jpeg"
                if b64:
                    content_u.append({"type": "input_image", "image_url": f"data:{mime};base64,{b64}"})
            items.append({"type": "message", "role": "user", "content": content_u or [{"type": "input_text", "text": ""}]})
    return items


def complete_chatgpt(
    auth: ChatGPTAuth,
    *,
    model: str,
    system: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    timeout: float = 180.0,
) -> Reply:
    """Call OpenAI Responses API (/v1/responses, SSE stream) using the ChatGPT subscription token."""
    payload: dict[str, Any] = {
        "model": model,
        "instructions": system or "You are a helpful autonomous being.",
        "input": _to_responses_input(messages),
        "store": False,
        "stream": True,
    }
    if tools:
        payload["tools"] = [
            {
                "type": "function",
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("parameters") or {"type": "object", "properties": {}},
            }
            for t in tools
        ]

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    url = f"{auth.api_url}/responses"
    handlers: list[Any] = []
    if "127.0.0.1" in url or "localhost" in url:
        handlers.append(urllib.request.ProxyHandler({}))
    if url.startswith("https://"):
        handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    opener = urllib.request.build_opener(*handlers)

    for attempt in (0, 1):
        token = auth.get_access_token(force_refresh=(attempt == 1))
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "User-Agent": USER_AGENT,
            },
            method="POST",
        )
        try:
            with opener.open(req, timeout=timeout) as resp:
                return _read_sse_response(resp)
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and attempt == 0:
                continue
            err_text = ""
            try:
                err_text = exc.read(4096).decode("utf-8", errors="replace").strip()
            except Exception:
                pass
            retryable = exc.code in (408, 429, 500, 502, 503, 504)
            raise ProviderError(
                f"ChatGPT plan error HTTP {exc.code}: {err_text or exc.reason}",
                retryable=retryable,
                status=exc.code,
            ) from None
        except Exception as exc:
            raise ProviderError(f"ChatGPT plan request failed: {exc}", retryable=True) from None

    raise ProviderError("ChatGPT authentication failed after refresh.", status=401)


def _read_sse_response(resp: Any) -> Reply:
    completed: dict[str, Any] | None = None
    delta_text: list[str] = []
    event_name = ""

    for raw_line in resp:
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith("data:"):
            payload_str = line[5:].strip()
            if not payload_str or payload_str == "[DONE]":
                continue
            try:
                evt = json.loads(payload_str)
            except json.JSONDecodeError:
                continue
            etype = evt.get("type") or event_name
            if etype == "response.output_text.delta" and isinstance(evt.get("delta"), str):
                delta_text.append(evt["delta"])
            elif etype == "response.completed":
                completed = evt.get("response") if isinstance(evt.get("response"), dict) else evt
                break
            elif etype in ("response.failed", "error"):
                err = evt.get("error") or (evt.get("response") or {}).get("error") or {}
                code = str(err.get("code") or "") if isinstance(err, dict) else ""
                msg = str(err.get("message") or err) if isinstance(err, dict) else str(err)
                is_limit = "limit" in code.lower() or "rate" in code.lower()
                raise ProviderError(
                    f"ChatGPT stream error ({code or 'error'}): {msg}",
                    retryable=is_limit,
                    status=429 if is_limit else 400,
                )

    if completed is None:
        if delta_text:
            return Reply(text="".join(delta_text).strip())
        raise ProviderError("ChatGPT stream ended before response.completed", retryable=True)

    texts: list[str] = []
    thoughts: list[str] = []
    tool_calls: list[ToolCall] = []
    for item in completed.get("output") or []:
        if not isinstance(item, dict):
            continue
        itype = item.get("type")
        if itype == "reasoning":
            for part in item.get("summary") or []:
                if isinstance(part, dict) and part.get("text"):
                    thoughts.append(str(part["text"]))
        elif itype == "message":
            for part in item.get("content") or []:
                if isinstance(part, dict) and part.get("type") == "output_text" and part.get("text"):
                    texts.append(str(part["text"]))
        elif itype == "function_call":
            name = str(item.get("name") or "").strip()
            if name:
                tool_calls.append(ToolCall(
                    id=str(item.get("call_id") or f"cgpt_{uuid.uuid4().hex[:10]}"),
                    name=name,
                    arguments=safe_json_loads(item.get("arguments")),
                ))

    usage_raw = completed.get("usage") or {}
    return Reply(
        text="\n".join(texts).strip() or "".join(delta_text).strip(),
        thinking="\n\n".join(thoughts).strip(),
        tool_calls=tool_calls,
        stop_reason=str(completed.get("status") or "completed"),
        usage=Usage(
            input_tokens=int(usage_raw.get("input_tokens") or 0),
            output_tokens=int(usage_raw.get("output_tokens") or 0),
        ),
    )
