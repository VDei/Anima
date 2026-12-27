"""DeskDive MCP client (`deskdive mcp` stdio JSON-RPC) + authenticated Remote Mac Computer Use bridge.

Allows Anima to:
1. Drive a local desktop through DeskDive's <6 ms Rust ScreenCaptureKit + HUD + safety-gate
   MCP server whenever `deskdive` is installed (falling back cleanly to pure-stdlib OS control).
2. Run a tiny authenticated bridge on a creator's Mac (`anima computer-bridge`, bound to
   127.0.0.1:8425 and optionally exposed strictly inside Tailscale) so a headless VPS or Android
   Anima instance can request creator-gated GUI control on the Mac safely.
"""

from __future__ import annotations

import base64
import hmac
import json
import logging
import os
import platform
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .web import plain_http_refusal, proxy_handlers

log = logging.getLogger("anima.deskdive")

# It answers within a second or two, also while it asks the person at the Mac to confirm something. This is less than
# RemoteComputerClient waits, so that a resident far away still hears what has become of her action.
ANSWER_SECONDS = 20.0


class NotAgain(RuntimeError):
    """DeskDive has declined an action, or may have done it all the same. The home must not do it in its own way."""


def find_deskdive_binary() -> str | None:
    """Locate the native `deskdive` binary if installed."""
    found = shutil.which("deskdive")
    if found:
        return found
    candidate = Path(os.path.expanduser("~")) / ".local" / "bin" / "deskdive"  # Path.home() fails for a user without a folder
    if candidate.exists() and os.access(candidate, os.X_OK):
        return str(candidate)
    return None


def _picture_size(raw: bytes) -> tuple[int, int]:
    """Width and height of a PNG, or of a JPEG, which DeskDive sends since version 0.4.0."""
    if raw.startswith(b"\x89PNG"):
        return struct.unpack(">II", raw[16:24])
    at = 2 if raw.startswith(b"\xff\xd8") else len(raw)
    while raw[at:at + 1] == b"\xff":  # from one part of the JPEG to the next, up to the one that describes the picture
        kind, length = struct.unpack(">BH", raw[at + 1:at + 4])
        if 0xC0 <= kind <= 0xCF and kind not in (0xC4, 0xC8, 0xCC):
            height, width = struct.unpack(">HH", raw[at + 5:at + 9])
            return width, height
        at += 2 + length
    raise ValueError("the size of its picture cannot be read")


def _tcp_reachable(url: str, timeout: float = 1.5) -> bool:
    try:
        p = urllib.parse.urlparse(url)
        host = p.hostname
        if not host:
            return False
        port = p.port or (443 if p.scheme == "https" else 80)
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class DeskDiveMCPClient:
    """Pure-stdlib JSON-RPC 2.0 stdio client for `deskdive mcp`."""

    def __init__(self, *, command: list[str] | None = None, headless: bool = False) -> None:
        self._custom_command = command
        self.headless = headless
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.RLock()
        self._seq = 0
        self._last_envelope: dict[str, Any] | None = None
        self._picture: tuple[int, ...] | None = None  # the size of the last one, in which she names places. Empty if the home took it

    def _resolve_command(self) -> list[str]:
        if self._custom_command:
            return list(self._custom_command)
        exe = find_deskdive_binary()
        if not exe:
            raise RuntimeError("DeskDive binary not found in PATH or ~/.local/bin/deskdive")
        cmd = [exe, "mcp"]
        if self.headless:
            cmd.append("--headless")
        return cmd

    def _ensure_started(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        cmd = self._resolve_command()
        # Its log goes where that of the home goes. A pipe for it that nobody empties would bring it to a stop one day.
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._last_envelope = None  # of another session
        # Perform standard MCP initialize handshake
        self._rpc("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "Anima", "version": "1.0"},
        })
        self._notify("notifications/initialized", {})

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        assert self._proc and self._proc.stdin
        line = json.dumps({"jsonrpc": "2.0", "method": method, "params": params}, ensure_ascii=False)
        self._proc.stdin.write(line + "\n")
        self._proc.stdin.flush()

    def _rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """What it answers, be it a result or an error. Raises if there is no answer."""
        assert self._proc and self._proc.stdin and self._proc.stdout
        self._seq += 1
        req_id = self._seq
        payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        limit = threading.Timer(ANSWER_SECONDS, self._proc.kill)  # which also ends the waiting below
        limit.daemon = True
        limit.start()
        try:
            self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self._proc.stdin.flush()
            for line in self._proc.stdout:  # notifications of the server come in between
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict) and msg.get("id") == req_id:
                    return msg
        except BrokenPipeError:
            pass
        finally:
            limit.cancel()
        self.close()  # nothing may happen later, and the next action starts it anew
        raise RuntimeError(f"DeskDive has ended, or gave no answer within {ANSWER_SECONDS:.0f} seconds")

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        hint = "It may be done all the same, so take a screenshot before you repeat it."
        with self._lock:
            self._ensure_started()
            try:
                answer = self._rpc("tools/call", {"name": name, "arguments": arguments or {}})
            except Exception as exc:
                if name != "desktop_observe":
                    raise NotAgain(f"{exc}. {hint}") from exc
                self._picture = ()  # looking twice does no harm. But who shows her the screen also acts on it
                raise
        error = answer.get("error")
        if error is None:
            return answer["result"] if isinstance(answer.get("result"), dict) else {}
        error = error if isinstance(error, dict) else {"message": error}
        if error.get("code") == -32001:  # paused, stopped or asking
            hint = ("The person at the computer has taken over, or is asked to confirm something. Ask them. A pause ends when they press Resume on the display "
                    "of DeskDive. Only before its version 0.4.0 does action='session_resume' end it.")
        elif name == "desktop_observe":
            hint = "If DeskDive cannot see this screen, `anima computer backend native` goes without it."
        raise NotAgain(f"{str(error.get('message')).rstrip('.')}. {hint}")  # version 0.3.0 has pressed some keys before such an answer

    def execute_action(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        """Map Anima computer_use actions onto DeskDive's MCP tools."""
        act = action.lower().strip()
        if act == "screenshot":
            res = self.call_tool("desktop_observe", {"max_size": [1372, 896]})  # 49 x 32 squares of 28 pixels, see ComputerController._longest_side()
            sc = res.get("structuredContent") or {}
            if isinstance(sc, dict) and isinstance(sc.get("envelope"), dict):
                self._last_envelope = sc["envelope"]
            b64_img = ""
            mime = "image/png"
            for item in (res.get("content") or []):
                if isinstance(item, dict) and item.get("type") == "image" and item.get("data"):
                    b64_img = str(item["data"])
                    mime = str(item.get("mimeType") or "image/png")
                    break
            if not b64_img and isinstance(sc, dict) and sc.get("png_base64"):
                b64_img = str(sc["png_base64"])
            if not b64_img:
                return {"ok": False, "error": "DeskDive desktop_observe returned no image data."}
            self._picture = ()  # if its size cannot be read, the home takes a picture itself, and also acts on that
            self._picture = _picture_size(base64.b64decode(b64_img))
            return {
                "ok": True,
                "backend": "deskdive",
                "message": "Captured desktop screenshot via DeskDive (<6 ms ScreenCaptureKit).",
                "image": {"mime_type": mime, "data_b64": b64_img},
                "geometry": sc.get("geometry") or sc.get("display") or {},
            }

        if act == "session_stop":
            res = self.call_tool("session_stop", {})
            return {"ok": True, "backend": "deskdive", "message": "DeskDive session stopped.", "data": res.get("structuredContent")}

        if act == "session_resume":
            res = self.call_tool("session_resume", {})
            return {"ok": True, "backend": "deskdive", "message": "DeskDive session resumed.", "data": res.get("structuredContent")}

        if act not in ("click", "double_click", "right_click", "move", "scroll", "type_text", "hotkey", "open_app"):
            return {"ok": False, "fallback_native": True, "error": f"Action '{act}' not mapped to DeskDive."}
        if self._picture is None:
            self.execute_action("screenshot", {})
        if not self._picture:
            raise RuntimeError("the last picture of the screen is not from DeskDive")

        # Map input/semantic actions to desktop_act
        act_payload: dict[str, Any] = {}
        if self._last_envelope:
            act_payload["envelope"] = self._last_envelope

        def target() -> dict[str, Any]:
            """DeskDive counts in fractions of the screen. The wheel turns in the middle if she does not say where."""
            start = 0.5 if act == "scroll" else 0
            return {"point": {key: float(args.get(key, start * size)) / size for key, size in zip("xy", self._picture)}}

        if act in ("click", "double_click", "right_click"):
            btn = "right" if act == "right_click" else "left"
            cnt = 2 if act == "double_click" else 1
            act_payload["action"] = {"click": {"target": target(), "button": btn, "count": cnt}}
        elif act == "move":
            act_payload["action"] = {"move": {"target": target()}}
        elif act == "scroll":
            delta = next((int(args[key]) for key in ("dy", "delta") if args.get(key) is not None), 0 if args.get("dx") else -4)
            if not delta:
                return {"ok": False, "backend": "deskdive", "error": "Nothing was done: DeskDive scrolls up and down only."}
            act_payload["action"] = {"scroll": {"target": target(), "delta": delta}}
        elif act == "type_text":
            text = str(args.get("text") or "")
            if not text:
                return {"ok": False, "error": "Provide 'text' to type."}
            act_payload["action"] = {"text": text}
        elif act == "hotkey":
            keys = [str(k).strip() for k in (args.get("keys") or []) if str(k).strip()]
            if not keys:
                return {"ok": False, "error": "Provide 'keys' list for hotkey."}
            act_payload["action"] = {"key": {"chord": keys}}
        else:
            app = str(args.get("app") or args.get("text") or "").strip()
            if not app:
                return {"ok": False, "error": "Provide 'app' name to open."}
            act_payload["update"] = {
                "semantic_action": {
                    "intent": "open_url" if app.startswith(("http://", "https://")) else "launch_app",
                    "target": app,
                    "expected_effect": f"Launch {app}",
                }
            }

        res = self.call_tool("desktop_act", act_payload)
        sc = res.get("structuredContent") or {}
        if isinstance(sc, dict) and isinstance(sc.get("envelope"), dict):
            self._last_envelope = sc["envelope"]
        if res.get("isError") or sc.get("status") == "reviewing":  # it only asks the person to confirm it
            return {"ok": False, "backend": "deskdive", "error": json.dumps(sc or res.get("content"), ensure_ascii=False)}
        aside = " It scrolls up and down only, so nothing has moved to the side." if act == "scroll" and args.get("dx") else ""
        return {"ok": True, "backend": "deskdive", "message": f"DeskDive executed '{act}'.{aside}", "data": sc}

    def close(self) -> None:
        with self._lock:
            if self._proc is not None:
                try:
                    self._proc.terminate()
                    self._proc.wait(timeout=3.0)
                except Exception:
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
                self._proc = None


class RemoteComputerClient:
    """Authenticated HTTP client to invoke a creator's Mac Computer Use Bridge over Tailscale."""

    def __init__(self, base_url: str, token: str, *, timeout: float = 30.0) -> None:
        self.base_url = (base_url if "://" in base_url else f"http://{base_url}").rstrip("/")  # 100.64.0.7:8425, as in a browser
        self.token = token.strip()
        self.timeout = timeout

    def _opener(self, url: str) -> urllib.request.OpenerDirector:
        handlers: list[Any] = proxy_handlers(url)  # a local or Tailscale host is asked directly
        if url.startswith("https://"):
            handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
        return urllib.request.build_opener(*handlers)

    def _refusal(self) -> str:
        return plain_http_refusal(self.base_url, "The token, her text and the pictures of the screen")

    def health(self) -> dict[str, Any]:
        """What the other computer is. Empty if it does not say so at once."""
        url = f"{self.base_url}/health"
        try:
            if self._refusal():
                return {}
            with self._opener(url).open(urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token}"}), timeout=3.0) as resp:
                said = json.loads(resp.read(10_000))
            return {key: said[key] for key in ("platform", "deskdive_installed")}
        except Exception:
            return {}

    def execute_action(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        if not self.token:
            return {"ok": False, "error": "Remote Computer Use bridge requires COMPUTER_USE_TOKEN."}
        if refusal := self._refusal():
            return {"ok": False, "error": refusal}
        if not _tcp_reachable(self.base_url, timeout=1.5):
            return {
                "ok": False,
                "offline": True,
                "error": f"Remote desktop bridge at {self.base_url} is offline or sleeping right now.",
            }
        url = f"{self.base_url}/action"
        body = json.dumps({"action": action, "args": args}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
            },
            method="POST",
        )
        try:
            with self._opener(url).open(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read(15_000_000).decode("utf-8", errors="replace"))
                if isinstance(data, dict):
                    data.setdefault("remote", True)
                    return data
                return {"ok": False, "error": "Invalid response from remote bridge."}
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read(1024).decode("utf-8", errors="replace").strip()
            except Exception:
                pass
            return {"ok": False, "error": f"Remote bridge HTTP {exc.code}: {detail or exc.reason}"}
        except Exception as exc:
            hint = "" if action == "screenshot" else ". It may be done all the same, so take a screenshot before you repeat it."
            return {"ok": False, "error": f"Remote bridge error: {exc}{hint}"}


class BridgeHTTPServer(ThreadingHTTPServer):
    def handle_error(self, request: Any, client_address: Any) -> None:
        if not isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionAbortedError, ConnectionResetError)):  # a home that is stopped hangs up
            super().handle_error(request, client_address)


def create_bridge_server(
    executor: Any,
    *,
    token: str,
    host: str = "127.0.0.1",
    port: int = 8425,
) -> ThreadingHTTPServer:
    """Create a token-authenticated local HTTP bridge exposing DeskDive/native desktop actions.

    `executor` must provide `.execute_local_action(action: str, args: dict) -> dict`
    and `.active_local_backend() -> str`.
    """
    expected_token = token.strip()
    if not expected_token:
        raise ValueError("Computer Use bridge requires a non-empty bearer token.")

    class BridgeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 60  # whoever connects and says nothing must not use up all connections. A picture needs its time on a slow line

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, data: dict[str, Any], status: int = 200) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _authorized(self) -> bool:
            auth = str(self.headers.get("Authorization") or "")
            if not auth.startswith("Bearer "):
                return False
            supplied = auth[len("Bearer "):].strip()
            return hmac.compare_digest(supplied, expected_token)

        def do_GET(self) -> None:
            if not self._authorized():
                self._send_json({"ok": False, "error": "Unauthorized"}, 401)
                return
            if self.path == "/health":
                self._send_json({
                    "ok": True,
                    "platform": platform.system(),
                    "backend": executor.active_local_backend(),
                    "deskdive_installed": bool(find_deskdive_binary()),
                })
                return
            self._send_json({"ok": False, "error": "Not found"}, 404)

        def do_POST(self) -> None:
            if not self._authorized():
                self._send_json({"ok": False, "error": "Unauthorized"}, 401)
                return
            if self.path != "/action":
                self._send_json({"ok": False, "error": "Not found"}, 404)
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 2_000_000:
                self._send_json({"ok": False, "error": "Invalid payload size"}, 400)
                return
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                self._send_json({"ok": False, "error": "Invalid JSON"}, 400)
                return
            action = str(body.get("action") or "").strip()
            args = body.get("args") if isinstance(body.get("args"), dict) else {}
            if not action:
                self._send_json({"ok": False, "error": "Missing action"}, 400)
                return
            res = executor.execute_local_action(action, args)
            self._send_json(res, 200 if res.get("ok") else 400)

    return BridgeHTTPServer((host, port), BridgeHandler)
