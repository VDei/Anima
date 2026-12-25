"""Universal pure-stdlib Model Context Protocol (MCP) client & registry for Anima.

Supports connecting to ANY external or self-built MCP server (GitHub, Notion, Linear,
Google Calendar, Slack, custom Python MCP scripts written by a being in `room/`) over:
- `stdio` (JSON-RPC 2.0 over newline-delimited stdin/stdout, `shell=False`)
- `http` (Streamable HTTP JSON-RPC 2.0 with both `application/json` and `text/event-stream`)

Security guarantees:
- New MCP servers proposed by a being ALWAYS require explicit creator approval (`register_mcp`)
- `stdio` processes receive ONLY safe base env + explicitly allowlisted `env_keys` (never leaks other secrets)
- `http` endpoints enforce SSRF public-IP guards unless creator explicitly approves `allow_private=True`
- All tool responses are secret-redacted and framed in `<untrusted_external_content>`
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from typing import Any

from ..config import Config
from ..store import Store, parse_row_id, utc_now
from .connectors import wrap_untrusted_external
from .web import _NoRedirectHandler, _is_public_url, _read_bounded, deadline_handlers, redact_all_secrets

log = logging.getLogger("anima.mcp")

_NAME_RE = re.compile(r"^[a-zA-Z0-9._-]{1,60}$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,79}$")
_SAFE_BASE_ENV_KEYS = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TEMP", "TMP", "USER", "TERM", "SSL_CERT_FILE", "SSL_CERT_DIR")
MAX_MCP_RESPONSE_BYTES = 1_000_000


def _clean_str_list(val: Any, *, max_items: int = 32, max_len: int = 300) -> list[str]:
    if not val:
        return []
    if isinstance(val, str):
        items = [x.strip() for x in val.split(",") if x.strip()]
    elif isinstance(val, list):
        items = [str(x).strip() for x in val if str(x).strip()]
    else:
        return []
    return [x[:max_len] for x in items[:max_items]]


def _format_mcp_result(result: dict[str, Any]) -> str:
    """Flatten MCP `tools/call` result blocks into concise readable text."""
    if not isinstance(result, dict):
        return str(result)
    is_err = bool(result.get("isError"))
    blocks = result.get("content")
    parts: list[str] = []
    if isinstance(blocks, list):
        for item in blocks:
            if not isinstance(item, dict):
                parts.append(str(item))
                continue
            btype = str(item.get("type") or "text")
            if btype == "text" and item.get("text") is not None:
                parts.append(str(item["text"]))
            elif btype == "resource" and isinstance(item.get("resource"), dict):
                res = item["resource"]
                uri = res.get("uri") or ""
                txt = res.get("text") or ""
                parts.append(f"[Resource {uri}]\n{txt}".strip())
            elif btype == "image":
                parts.append(f"[Image block: {item.get('mimeType') or 'image'}]")
            else:
                parts.append(json.dumps(item, ensure_ascii=False))
    elif result.get("structuredContent") is not None:
        parts.append(json.dumps(result["structuredContent"], ensure_ascii=False, indent=2))
    else:
        parts.append(json.dumps(result, ensure_ascii=False, indent=2))
    text = "\n\n".join(p for p in parts if p).strip() or "(empty response)"
    return f"[MCP tool reported error]\n{text}" if is_err else text


def _parse_sse_jsonrpc(raw_text: str, expected_id: int) -> dict[str, Any]:
    """Extract the matching JSON-RPC response object from a Streamable HTTP SSE body."""
    for line in raw_text.splitlines():
        s = line.strip()
        if not s.startswith("data:"):
            continue
        payload = s[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("id") == expected_id:
            return obj
    raise RuntimeError("MCP HTTP SSE stream ended without an answer.")  # progress notes are not one


class MCPManager:
    """Manage creator-approved MCP servers and execute JSON-RPC 2.0 tool calls."""

    def __init__(self, store: Store, config: Config) -> None:
        self.store = store
        self.config = config

    def _decode_row(self, row: dict[str, Any]) -> dict[str, Any]:
        out = dict(row)
        for field, fallback in (("args", []), ("env_keys", []), ("headers", {}), ("tools_cache", [])):
            try:
                val = json.loads(out.get(field) or "")
                out[field] = val if isinstance(val, type(fallback)) else fallback
            except Exception:
                out[field] = fallback
        out["enabled"] = bool(out.get("enabled"))
        out["allow_private"] = bool(out.get("allow_private"))
        return out

    def list_servers(self, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        if enabled_only:
            rows = self.store.query("SELECT * FROM mcp_servers WHERE enabled = 1 ORDER BY name ASC")
        else:
            rows = self.store.query("SELECT * FROM mcp_servers ORDER BY name ASC")
        return [self._decode_row(r) for r in rows]

    def get_server(self, ref: str | int) -> dict[str, Any] | None:
        s = str(ref or "").strip()
        if not s:
            return None
        row_id = parse_row_id(s)
        if row_id is not None:
            row = self.store.query_one("SELECT * FROM mcp_servers WHERE id = ?", (row_id,))
            if row:
                return self._decode_row(row)
        row = self.store.query_one("SELECT * FROM mcp_servers WHERE lower(name) = lower(?) LIMIT 1", (s,))
        return self._decode_row(row) if row else None

    def validate_spec(
        self,
        *,
        name: str,
        transport: str = "stdio",
        command: str = "",
        args: list[str] | str | None = None,
        url: str = "",
        env_keys: list[str] | str | None = None,
        headers: dict[str, str] | None = None,
        allow_private: bool = False,
    ) -> dict[str, Any]:
        clean_name = str(name or "").strip()
        if not _NAME_RE.match(clean_name):
            raise ValueError("MCP server name must be 1–60 chars of letters, digits, '.', '_', or '-'.")
        trans = str(transport or "stdio").strip().lower()
        if trans not in ("stdio", "http"):
            raise ValueError("MCP transport must be 'stdio' or 'http'.")
        clean_cmd = str(command or "").strip()[:300]
        clean_args = _clean_str_list(args, max_items=40, max_len=400)
        clean_url = str(url or "").strip()[:1000]
        clean_env = [k for k in _clean_str_list(env_keys, max_items=24, max_len=80) if _ENV_KEY_RE.match(k)]
        clean_headers: dict[str, str] = {}
        if isinstance(headers, dict):
            for hk, hv in list(headers.items())[:12]:
                k = re.sub(r"[\r\n:]+", "", str(hk or "").strip())[:80]
                v = str(hv or "").strip()[:80]
                if k and _ENV_KEY_RE.match(v):
                    clean_headers[k] = v

        if trans == "stdio":
            if not clean_cmd:
                raise ValueError("stdio MCP server requires a non-empty 'command' (e.g. 'npx' or 'python3').")
            if any(ch in clean_cmd for ch in ("\r", "\n", "\x00")):
                raise ValueError("MCP command contains forbidden control characters.")
            clean_url = ""
        else:
            if not clean_url.startswith(("http://", "https://")) or any(ch in clean_url for ch in ("\r", "\n", "\x00")):
                raise ValueError("http MCP server requires a valid http:// or https:// URL.")
            if not allow_private:
                ok, reason = _is_public_url(clean_url, resolve_dns=True, check_query_secrets=False)
                if not ok:
                    raise ValueError(f"MCP HTTP URL blocked by SSRF guard: {reason} (creator can enable allow_private for local/Tailscale servers).")
            clean_cmd = ""
            clean_args = []

        return {
            "name": clean_name,
            "transport": trans,
            "command": clean_cmd,
            "args": clean_args,
            "url": clean_url,
            "env_keys": clean_env,
            "headers": clean_headers,
            "allow_private": bool(allow_private),
        }

    def add_server(
        self,
        *,
        name: str,
        transport: str = "stdio",
        command: str = "",
        args: list[str] | str | None = None,
        url: str = "",
        env_keys: list[str] | str | None = None,
        headers: dict[str, str] | None = None,
        allow_private: bool = False,
        enabled: bool = True,
    ) -> dict[str, Any]:
        spec = self.validate_spec(
            name=name,
            transport=transport,
            command=command,
            args=args,
            url=url,
            env_keys=env_keys,
            headers=headers,
            allow_private=allow_private,
        )
        now = utc_now()
        with self.store.tx() as c:
            existing = c.execute("SELECT id FROM mcp_servers WHERE lower(name) = lower(?) LIMIT 1", (spec["name"],)).fetchone()
            if existing:
                sid = int(existing["id"])
                c.execute(
                    "UPDATE mcp_servers SET name=?, transport=?, command=?, args=?, url=?, env_keys=?, headers=?, "
                    "allow_private=?, enabled=?, last_error='', updated_at=? WHERE id=?",
                    (
                        spec["name"],
                        spec["transport"],
                        spec["command"],
                        json.dumps(spec["args"], ensure_ascii=False),
                        spec["url"],
                        json.dumps(spec["env_keys"], ensure_ascii=False),
                        json.dumps(spec["headers"], ensure_ascii=False),
                        1 if spec["allow_private"] else 0,
                        1 if enabled else 0,
                        now,
                        sid,
                    ),
                )
            else:
                cur = c.execute(
                    "INSERT INTO mcp_servers(name, transport, command, args, url, env_keys, headers, allow_private, enabled, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        spec["name"],
                        spec["transport"],
                        spec["command"],
                        json.dumps(spec["args"], ensure_ascii=False),
                        spec["url"],
                        json.dumps(spec["env_keys"], ensure_ascii=False),
                        json.dumps(spec["headers"], ensure_ascii=False),
                        1 if spec["allow_private"] else 0,
                        1 if enabled else 0,
                        now,
                        now,
                    ),
                )
                sid = int(cur.lastrowid)
            row = c.execute("SELECT * FROM mcp_servers WHERE id = ?", (sid,)).fetchone()
        return self._decode_row(dict(row))

    def toggle_server(self, ref: str | int, enabled: bool) -> dict[str, Any] | None:
        srv = self.get_server(ref)
        if not srv:
            return None
        with self.store.tx() as c:
            c.execute("UPDATE mcp_servers SET enabled = ?, updated_at = ? WHERE id = ?", (1 if enabled else 0, utc_now(), int(srv["id"])))
            row = c.execute("SELECT * FROM mcp_servers WHERE id = ?", (int(srv["id"]),)).fetchone()
        return self._decode_row(dict(row)) if row else None

    def remove_server(self, ref: str | int) -> bool:
        srv = self.get_server(ref)
        if not srv:
            return False
        with self.store.tx() as c:
            cur = c.execute("DELETE FROM mcp_servers WHERE id = ?", (int(srv["id"]),))
            return cur.rowcount > 0

    def _resolve_secret(self, env_key: str) -> str:
        k = env_key.strip()
        if k in ("GITHUB_TOKEN", "GH_TOKEN"):
            return self.config.get_github_token()
        if k == "TAVILY_API_KEY":
            return self.config.get_tavily_api_key()
        if k == "GROQ_API_KEY":
            return self.config.get_groq_api_key()
        if k == "FEDERATION_TOKEN":
            return self.config.get_federation_token()
        return self.config._lookup_env_or_dotenv(k)

    def _build_scoped_env(self, env_keys: list[str]) -> tuple[dict[str, str], list[str]]:
        env: dict[str, str] = {}
        for k in _SAFE_BASE_ENV_KEYS:
            if k in os.environ:
                env[k] = os.environ[k]
        secrets: list[str] = []
        for k in env_keys:
            if not _ENV_KEY_RE.match(k):
                continue
            val = self._resolve_secret(k)
            if val:
                env[k] = val
                secrets.append(val)
        return env, secrets

    def _run_stdio_session(
        self,
        srv: dict[str, Any],
        requests: list[tuple[str, dict[str, Any]]],
        *,
        timeout: float = 25.0,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        cmd = [srv["command"], *(srv.get("args") or [])]
        scoped_env, secrets = self._build_scoped_env(srv.get("env_keys") or [])
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=scoped_env,
            text=True,
            bufsize=1,
            shell=False,
        )
        results: list[dict[str, Any]] = []
        err_holder: list[BaseException] = []

        def _worker() -> None:
            try:
                assert proc.stdin and proc.stdout
                seq = 0

                def send_rpc(method: str, params: dict[str, Any]) -> dict[str, Any]:
                    nonlocal seq
                    seq += 1
                    req_id = seq
                    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}, ensure_ascii=False) + "\n")
                    proc.stdin.flush()
                    for _ in range(100):
                        line = proc.stdout.readline()
                        if not line:
                            err_tail = ""
                            try:
                                if proc.stderr:
                                    err_tail = proc.stderr.read(400).strip()
                            except Exception:
                                pass
                            raise RuntimeError(f"MCP stdio server '{srv['name']}' exited early. {err_tail}".strip())
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            msg = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(msg, dict) and msg.get("id") == req_id:
                            if msg.get("error") is not None:
                                e = msg["error"]
                                emsg = e.get("message") if isinstance(e, dict) else str(e)
                                raise RuntimeError(f"MCP error ({method}): {emsg}")
                            res = msg.get("result")
                            return res if isinstance(res, dict) else {"value": res}
                    raise RuntimeError(f"MCP stdio server '{srv['name']}' did not respond to {method}.")

                send_rpc("initialize", {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "Anima", "version": "1.0"},
                })
                proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}) + "\n")
                proc.stdin.flush()
                for method, params in requests:
                    results.append(send_rpc(method, params))
            except BaseException as exc:
                err_holder.append(exc)

        th = threading.Thread(target=_worker, name=f"anima-mcp-{srv['name']}", daemon=True)
        th.start()
        th.join(timeout=timeout)
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except Exception:
            pass
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass
        if th.is_alive():
            raise TimeoutError(f"MCP stdio server '{srv['name']}' timed out after {int(timeout)}s.")
        if err_holder:
            raise err_holder[0]
        return results, secrets

    def _run_http_session(
        self,
        srv: dict[str, Any],
        requests: list[tuple[str, dict[str, Any]]],
        *,
        timeout: float = 25.0,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        url = str(srv.get("url") or "").strip()
        if not srv.get("allow_private"):
            ok, reason = _is_public_url(url, resolve_dns=True, check_query_secrets=False)
            if not ok:
                raise RuntimeError(f"MCP HTTP URL blocked: {reason}")
        secrets: list[str] = []
        base_headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "Anima/1.0 MCPClient",
        }
        for hk, env_name in (srv.get("headers") or {}).items():
            val = self._resolve_secret(str(env_name))
            if val:
                base_headers[str(hk)] = val
                secrets.append(val)
        # Also support Authorization: Bearer <first env_key> if env_keys contains a single token and no explicit Authorization header
        if "Authorization" not in base_headers and len(srv.get("env_keys") or []) == 1:
            tok = self._resolve_secret(str(srv["env_keys"][0]))
            if tok:
                base_headers["Authorization"] = f"Bearer {tok}"
                secrets.append(tok)

        deadline = time.monotonic() + timeout  # for the session as a whole, as with stdio
        session_id = ""
        seq = 0

        def post_rpc(method: str, params: dict[str, Any], *, is_notification: bool = False) -> dict[str, Any]:
            nonlocal session_id, seq
            hdrs = dict(base_headers)
            if session_id:
                hdrs["Mcp-Session-Id"] = session_id
            if is_notification:
                body_obj: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
                req_id = 0
            else:
                seq += 1
                req_id = seq
                body_obj = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
            req = urllib.request.Request(
                url,
                data=json.dumps(body_obj, ensure_ascii=False).encode("utf-8"),
                headers=hdrs,
                method="POST",
            )
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"MCP HTTP server '{srv['name']}' timed out after {int(timeout)}s.")
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                _NoRedirectHandler(),
                *deadline_handlers(left),
            )
            try:
                with opener.open(req, timeout=left) as resp:
                    sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
                    if sid:
                        session_id = sid.strip()
                    if is_notification or resp.status == 202:
                        return {}
                    ctype = str(resp.headers.get("Content-Type") or "").lower()
                    raw = _read_bounded(resp, MAX_MCP_RESPONSE_BYTES, timeout=left).decode("utf-8", errors="replace")
            except urllib.error.HTTPError as exc:
                try:
                    detail = exc.read(400).decode("utf-8", errors="replace")
                except Exception:
                    detail = ""
                finally:
                    try:
                        exc.close()
                    except Exception:
                        pass
                raise RuntimeError(f"MCP HTTP {exc.code}: {detail or exc.reason}") from exc

            if "text/event-stream" in ctype:
                msg = _parse_sse_jsonrpc(raw, req_id)
            else:
                try:
                    msg = json.loads(raw)
                except ValueError:  # empty, or cut off when the time was up
                    raise RuntimeError(f"MCP HTTP server gave no complete answer to {method}.") from None
            if not isinstance(msg, dict):
                raise RuntimeError("MCP HTTP server returned non-object JSON.")
            if msg.get("error") is not None:
                e = msg["error"]
                emsg = e.get("message") if isinstance(e, dict) else str(e)
                raise RuntimeError(f"MCP error ({method}): {emsg}")
            res = msg.get("result")
            return res if isinstance(res, dict) else {"value": res}

        post_rpc("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "Anima", "version": "1.0"},
        })
        try:
            post_rpc("notifications/initialized", {}, is_notification=True)
        except Exception:
            pass
        results = [post_rpc(m, p) for m, p in requests]
        return results, secrets

    def _run_requests(
        self, srv: dict[str, Any], requests: list[tuple[str, dict[str, Any]]], *, timeout: float = 25.0
    ) -> tuple[list[dict[str, Any]], list[str]]:
        if srv["transport"] == "http":
            return self._run_http_session(srv, requests, timeout=timeout)
        return self._run_stdio_session(srv, requests, timeout=timeout)

    def _redact(self, text: str, secrets: list[str] | None = None) -> str:
        out = str(text or "")
        for sec in secrets or []:
            if sec:
                out = redact_all_secrets(out, sec)
        return redact_all_secrets(out)

    def sync_tools(self, ref: str | int, *, timeout: float = 20.0, allow_disabled: bool = False) -> dict[str, Any]:
        srv = self.get_server(ref)
        if not srv:
            raise ValueError(f"MCP server '{ref}' not found.")
        if not allow_disabled and not srv.get("enabled"):
            return {"ok": False, "server": srv["name"], "error": f"MCP server '{srv['name']}' is currently disabled."}
        _, secrets = self._build_scoped_env(srv.get("env_keys") or [])
        for env_name in (srv.get("headers") or {}).values():
            val = self._resolve_secret(str(env_name))
            if val:
                secrets.append(val)
        try:
            res_list, run_secrets = self._run_requests(srv, [("tools/list", {})], timeout=timeout)
            secrets.extend(run_secrets)
            raw_tools = (res_list[0] or {}).get("tools") if res_list else []
            compact: list[dict[str, Any]] = []
            if isinstance(raw_tools, list):
                for t in raw_tools[:60]:
                    if isinstance(t, dict) and t.get("name"):
                        compact.append({
                            "name": str(t["name"])[:100],
                            "description": self._redact(str(t.get("description") or ""), secrets)[:240],
                            "inputSchema": t.get("inputSchema") if isinstance(t.get("inputSchema"), dict) else {},
                        })
            now = utc_now()
            with self.store.tx() as c:
                c.execute(
                    "UPDATE mcp_servers SET tools_cache = ?, last_error = '', updated_at = ? WHERE id = ?",
                    (json.dumps(compact, ensure_ascii=False), now, int(srv["id"])),
                )
            return {"ok": True, "server": srv["name"], "tools_count": len(compact), "tools": compact}
        except Exception as exc:
            err = self._redact(str(exc), secrets)[:300]
            with self.store.tx() as c:
                c.execute(
                    "UPDATE mcp_servers SET last_error = ?, updated_at = ? WHERE id = ?",
                    (err, utc_now(), int(srv["id"])),
                )
            return {"ok": False, "server": srv["name"], "error": err}

    def call_tool(
        self,
        server_ref: str | int,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
    ) -> str:
        srv = self.get_server(server_ref)
        if not srv:
            return f"MCP server '{server_ref}' not found."
        if not srv.get("enabled"):
            return f"MCP server '{srv['name']}' is currently disabled."
        clean_tool = str(tool_name or "").strip()
        if not clean_tool:
            return "Provide a non-empty 'tool' name to call on the MCP server."
        _, secrets = self._build_scoped_env(srv.get("env_keys") or [])
        for env_name in (srv.get("headers") or {}).values():
            val = self._resolve_secret(str(env_name))
            if val:
                secrets.append(val)
        try:
            res_list, run_secrets = self._run_requests(
                srv,
                [("tools/call", {"name": clean_tool, "arguments": arguments if isinstance(arguments, dict) else {}})],
                timeout=timeout,
            )
            secrets.extend(run_secrets)
        except Exception as exc:
            return f"MCP tool '{srv['name']}.{clean_tool}' error: {self._redact(str(exc), secrets)[:500]}"
        raw_text = _format_mcp_result(res_list[0] if res_list else {})
        redacted = self._redact(raw_text, secrets)
        return wrap_untrusted_external(f"mcp:{srv['name']}:{clean_tool}", redacted[:20_000])
