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

import contextlib
import json
import logging
import os
import re
import shlex
import signal
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path
from typing import Any, Callable

from ..config import Config, _read_dotenv
from ..core.habits import cut_short
from ..store import Store, parse_row_id, utc_now
from .connectors import command_here, names_a_place_here, needs_a_shell, wrap_untrusted_external
from . import google_mcp, mcp_access
from .web import (
    _NoRedirectHandler, _is_public_url, _read_bounded, contains_likely_secret, deadline_handlers, plain_http_refusal, proxy_handlers,
    redact_all_secrets, redact_known_secrets,
)

log = logging.getLogger("anima.mcp")

_NAME_RE = re.compile(r"^[a-zA-Z0-9._-]{1,60}$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,79}$")
_BEING_ID_RE = re.compile(r"^[a-zA-Z0-9._-]{1,80}$")
_EXTRA_SECRET_RE = re.compile(r"\bfjgst_[A-Za-z0-9_-]{12,}\b")
_PRIVATE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:/(?:home|Users|data/data|root)/[^\s\"'<>]{2,}|[A-Za-z]:\\Users\\[^\s\"'<>]{2,})"
    r"|(?:^|[\s\"'/`\\])(?:\.env|anima\.db|chatgpt_auth\.json)(?=$|[\s\"'.,:;!?)\]}])",
    re.IGNORECASE,
)
_HEADER_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_SAFE_BASE_ENV_KEYS = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TEMP", "TMP", "USER", "TERM", "SSL_CERT_FILE", "SSL_CERT_DIR")
MAX_MCP_RESPONSE_BYTES = 20_000_000  # a screenshot is sent as text
MAX_MCP_RESULT_CHARS = 200_000
MAX_MCP_TOOLS = 200
_NOT_SHOWN = "(It is not shown to you.)"  # said about a picture, a sound and a file alike


def json_as_text(value: Any, begins: str) -> Any:
    """What stands in it, if a model has sent a list or an object as text."""
    if isinstance(value, str) and value.strip().startswith(begins):
        with contextlib.suppress(ValueError):
            return json.loads(value)
    return value


def _typed(line: str) -> list[str]:
    """The words of a line as in a terminal. The path of something that exists is one word, also with a blank in it, and so is an option with such a path."""
    return [line] if os.path.exists(os.path.expanduser(re.sub(r"\A-[^\s=]+=", "", line))) else shlex.split(line)


def _clean_str_list(val: Any, what: str, *, max_items: int, max_len: int) -> list[str]:
    """A list as it is, or text with commas. Anything else and too much is refused: the creator must approve exactly what was proposed."""
    val = json_as_text(val, "[")
    if isinstance(val, str) and not val.strip().startswith("["):  # a list with a mistake in it is none
        items = [x.strip() for x in val.split(",") if x.strip()]
    elif isinstance(val, list):
        items = [str(x) for x in val]
    elif val:
        raise ValueError(f"MCP {what} must be a list.")
    else:
        items = []
    if len(items) > max_items or any(len(x) > max_len for x in items):
        raise ValueError(f"MCP {what}: at most {max_items} of up to {max_len} characters each.")
    return items


_SECRET_NAME_RE = re.compile(r"TOKEN|KEY|SECRET|PASS|PWD|AUTH(?!OR)|AUTHORI[SZ]ATION|CRED|COOKIE|SESSION|WEBHOOK|DSN|(?:^|_)PAT(?:_|$)", re.IGNORECASE)


def _is_secret(name: str, value: str) -> bool:
    """A port, an address or DEBUG=1 is none. Hidden in every answer, it would take numbers, links and words with it."""
    return len(value) >= 6 and bool(
        _SECRET_NAME_RE.search(name) or contains_likely_secret(value) or re.search(r"://[^/\s]*@", value))


def no_value(srv: dict[str, Any]) -> str:
    """Said about a server that has to do without a key. Its own answers often call the key wrong, although it has never got one."""
    names = ", ".join(srv["missing_keys"])
    return f" The home has no value for {names}, so this server works without it. It belongs in the file .env of the program or of the home." if names else ""


def _ask(send: Callable[[str, dict[str, Any]], dict[str, Any]], method: str, params: dict[str, Any]) -> dict[str, Any]:
    """One answer. A server may hand out its tools in pages."""
    answer = send(method, params)
    if method != "tools/list":
        return answer
    tools: dict[str, Any] = {}
    page, seen = answer, set()
    while True:
        if not isinstance(page.get("tools"), list):
            raise RuntimeError("MCP server did not return a tool list.")
        tools.update((str(t["name"]), t) for t in page["tools"] if isinstance(t, dict) and t.get("name"))
        cursor = page.get("nextCursor")
        if not cursor or str(cursor) in seen or len(tools) >= MAX_MCP_TOOLS:
            break
        seen.add(str(cursor))
        page = send(method, {**params, "cursor": cursor})  # a failure is reported: half a list would be saved as the whole
    return {**answer, "tools": list(tools.values())}


def _reason(error: Any) -> str:
    """What an error says. Many servers call it only `Invalid params` and name the reason in `data`."""
    if not isinstance(error, dict):
        return str(error)
    said, more = str(error.get("message") or ""), error.get("data")
    more = more if isinstance(more, str) else json.dumps(more, ensure_ascii=False) if more else ""
    return f"{said} ({more})" if more and more not in said else said  # not cut here, or half a key would be left that nobody knows again


_PROTOCOLS = "2025-06-18", "2025-03-26", "2024-11-05"  # GitLab and Basecamp no longer take the first one, and http came with the second


def _shake_hands(send: Callable[[str, dict[str, Any]], dict[str, Any]]) -> str:
    """The version of the protocol that both sides speak. A server may name another one than it was asked for, or refuse what it does not know."""
    refusal: Exception | None = None  # the first one names the reason. Then a server can have ended, or have enough of being asked
    for version in _PROTOCOLS:
        try:
            answer = send("initialize", {"protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "Anima", "version": "1.0"}})
            return str(answer.get("protocolVersion") or version)
        except Exception as exc:
            if not str(exc).startswith(("MCP error", "MCP HTTP 400")) and not re.search(r"protocol.{0,3}version", str(exc), re.IGNORECASE):
                raise refusal or exc  # what comes in another way is not about the version
            refusal = refusal or exc
    raise refusal or RuntimeError("no version")


def _unsure(method: str) -> str:
    """Said about a request that has gone out, but whose answer is lost. She must not simply repeat it."""
    return " The call may have been carried out." if method == "tools/call" else ""


def _says(parts: list[str], data: Any) -> bool:
    """Whether the text blocks hold these data. The Python SDK sends a plain value also as {"result": value}, and a list with a block for each entry."""
    def read(text: str) -> Any:
        try:
            return json.loads(text)
        except ValueError:
            return text

    said = [read(part) for part in parts]
    bare = data["result"] if isinstance(data, dict) and list(data) == ["result"] else data
    return data in said or bare in said or bare in parts or bool(parts) and bare in (said, parts)


def _format_mcp_result(result: dict[str, Any]) -> str:
    """Flatten MCP `tools/call` result blocks into concise readable text."""
    if not isinstance(result, dict):
        return str(result)
    is_err = bool(result.get("isError"))
    blocks = result.get("content")
    parts: list[str] = []
    if isinstance(blocks, list) or result.get("structuredContent") is not None:
        for item in blocks if isinstance(blocks, list) else ():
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
                unseen = f" {_NOT_SHOWN}" if res.get("blob") and not txt else ""
                parts.append(f"[Resource {uri}]{unseen}\n{txt}".strip())
            elif btype in ("image", "audio"):
                parts.append(f"[{btype.capitalize()} block: {item.get('mimeType') or btype}] {_NOT_SHOWN}")
            else:
                parts.append(json.dumps(item, ensure_ascii=False))
        data = result.get("structuredContent")
        if data is not None and not _says(parts, data):  # a server should repeat it as text, but need not
            parts.append(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        parts.append(json.dumps(result, ensure_ascii=False, indent=2))
    text = "\n\n".join(p for p in parts if p).strip() or "(empty response)"
    return f"[MCP tool reported error]\n{text}" if is_err else text


def _read_sse_answer(resp: Any, expected_id: int, reply: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    """The JSON-RPC answer from an event stream, without waiting for the end of the stream."""
    data: list[str] = []
    size = 0
    while True:
        raw = resp.readline(MAX_MCP_RESPONSE_BYTES + 1)
        size += len(raw)
        if size > MAX_MCP_RESPONSE_BYTES:
            raise ValueError("MCP HTTP server sent an answer that is too large.")
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
        elif not line and data:  # the end of an event
            try:
                msg = json.loads("\n".join(data))
            except ValueError:
                msg = None
            if isinstance(msg, dict) and msg.get("id") == expected_id and "method" not in msg:
                return msg
            if isinstance(msg, dict) and "method" in msg and msg.get("id") is not None:  # the server waits for that, as over stdio
                reply({"jsonrpc": "2.0", "id": msg["id"], **(
                    {"result": {}} if msg["method"] == "ping" else {"error": {"code": -32601, "message": "Not supported"}})})
            data = []
        if not raw:
            raise RuntimeError("MCP HTTP SSE stream ended without an answer.")  # progress notes are not one


class MCPManager:
    """Manage creator-approved MCP servers and execute JSON-RPC 2.0 tool calls."""

    def __init__(self, store: Store, config: Config) -> None:
        self.store = store
        self.config = config
        self.approvals = None
        self._challenge_lock = threading.Lock()
        self._challenges: dict[int, tuple[int, float, dict]] = {}
        self.on_change: Callable[[], None] = lambda: None

    def _decode_row(self, row: dict[str, Any]) -> dict[str, Any]:
        out = dict(row)
        if out.get("access_revision") is None:
            out.pop("access_revision", None)
            out.pop("access_service", None)
            out.pop("access_generation", None)
        for field, fallback in (("args", []), ("env_keys", []), ("headers", {}), ("tools_cache", []), ("allowed_beings", [])):
            try:
                val = json.loads(out.get(field) or "")
                out[field] = val if isinstance(val, type(fallback)) else fallback
            except Exception:
                out[field] = fallback
        out["allowed_beings"] = [str(b).strip() for b in out["allowed_beings"] if str(b).strip()]
        out["enabled"] = bool(out.get("enabled"))
        out["allow_private"] = bool(out.get("allow_private"))
        out["social"] = bool(out.get("social"))
        # Only the names. And if somebody has entered the key itself for its name, not even that.
        out["missing_keys"] = [redact_all_secrets(name) for name in dict.fromkeys(map(str, (*out["env_keys"], *out["headers"].values())))
                               if not self._resolve_secret(name)]
        return out

    @staticmethod
    def can_access(srv: dict[str, Any], being_id: str | None) -> bool:
        """Whether a resident may see or use this MCP server. Empty allowed_beings opens it to all residents."""
        allowed = srv.get("allowed_beings") or []
        if not allowed or not being_id:
            return True
        return str(being_id) in allowed

    def list_servers(self, *, enabled_only: bool = False, being_id: str | None = None) -> list[dict[str, Any]]:
        """All servers (or those accessible to `being_id`), with tool names only for lightweight polling."""
        if enabled_only:
            rows = self.store.query("SELECT * FROM mcp_servers WHERE enabled = 1 ORDER BY name ASC")
        else:
            rows = self.store.query("SELECT * FROM mcp_servers ORDER BY name ASC")
        return [
            {**s, "tools_cache": [{"name": tool.get("name")} for tool in s["tools_cache"]]}
            for s in map(self._decode_row, rows)
            if self.can_access(s, being_id)
        ]

    def get_server(self, ref: str | int, *, being_id: str | None = None) -> dict[str, Any] | None:
        s = str(ref or "").strip()
        if not s:
            return None
        # Tool calls normally carry names, including numeric ones. Stored
        # row IDs stay integers and must never fall back to another server.
        query = ("SELECT s.*, a.revision AS access_revision, a.service AS access_service, "
                 "a.generation AS access_generation FROM mcp_servers s "
                 "LEFT JOIN mcp_access a ON a.server_id=s.id WHERE ")
        if isinstance(ref, str):
            row = self.store.query_one(query + "lower(s.name) = lower(?) LIMIT 1", (s,))
            srv = self._decode_row(row) if row else None
        else:
            row_id = parse_row_id(s)
            if row_id is None:
                return None
            row = self.store.query_one(query + "s.id = ?", (row_id,))
            srv = self._decode_row(row) if row else None
        if srv and being_id and not self.can_access(srv, being_id):
            return None
        return srv

    @staticmethod
    def _clean_allowed_beings(allowed_beings: list[str] | str | None) -> list[str]:
        raw = _clean_str_list(allowed_beings, "allowed_beings", max_items=24, max_len=80)
        cleaned: list[str] = []
        for bid in raw:
            b = bid.strip()
            if not _BEING_ID_RE.match(b):
                raise ValueError(f"Invalid resident ID '{b[:80]}' in allowed_beings.")
            if b not in cleaned:
                cleaned.append(b)
        return cleaned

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
        social: bool = False,
        allowed_beings: list[str] | str | None = None,
        resolve_dns: bool = True,
    ) -> dict[str, Any]:
        clean_name = str(name or "").strip()
        if not _NAME_RE.match(clean_name):
            raise ValueError("MCP server name must be 1–60 chars of letters, digits, '.', '_', or '-'.")
        trans = str(transport or "stdio").strip().lower()
        if trans not in ("stdio", "http"):
            raise ValueError("MCP transport must be 'stdio' or 'http'.")
        clean_cmd = str(command or "").strip()
        if trans == "stdio":  # it may be written as in a terminal
            if isinstance(args, str) and "," not in args and not args.strip().startswith("["):
                args = _typed(args.strip()) or None
            # An empty list says that the line has been taken apart already. The creator may have approved it since, so it stays as it is.
            if args is None and "\n" not in clean_cmd:
                clean_cmd, *args = _typed(clean_cmd) or [""]
        clean_args = _clean_str_list(args, "arguments", max_items=40, max_len=1000)
        clean_url = str(url or "").strip()
        if len(clean_cmd) > 300 or len(clean_url) > 1000:
            raise ValueError("MCP command or URL is too long (at most 300 and 1000 characters).")
        clean_env = _clean_str_list(env_keys, "env_keys", max_items=24, max_len=80)
        clean_beings = self._clean_allowed_beings(allowed_beings)
        if (headers := json_as_text(headers, "{")) and not isinstance(headers, dict):
            raise ValueError("MCP headers must be an object, for example {\"X-Api-Key\": \"NOTES_KEY\"}.")
        clean_headers = {str(k).strip(): str(v).strip() for k, v in (headers or {}).items()}
        for name_ in (*clean_env, *clean_headers.values()):
            if not _ENV_KEY_RE.match(name_):
                raise ValueError(f"'{name_[:80]}' is not the name of an environment variable.")
        if len(clean_headers) > 12 or not all(_HEADER_RE.match(k) for k in clean_headers):
            raise ValueError("MCP headers: at most 12, each a plain header name with the name of an environment variable.")

        if trans == "stdio":
            if not clean_cmd:
                raise ValueError("stdio MCP server requires a non-empty 'command' (e.g. 'npx' or 'python3').")
            if any(ord(ch) < 32 for ch in clean_cmd) or any("\x00" in arg for arg in clean_args):
                raise ValueError("MCP command contains forbidden control characters.")
            if refusal := needs_a_shell([clean_cmd, *clean_args]):
                raise ValueError(refusal)
            clean_url = ""
        else:
            if not clean_url.startswith(("http://", "https://")) or any(ch in clean_url for ch in ("\r", "\n", "\x00")):
                raise ValueError("http MCP server requires a valid http:// or https:// URL.")
            if not allow_private:
                ok, reason = _is_public_url(clean_url, resolve_dns=resolve_dns, check_query_secrets=False)
                if not ok:
                    raise ValueError(f"MCP HTTP URL blocked by SSRF guard: {reason} (creator can enable allow_private for local/Tailscale servers).")
            if resolve_dns and (clean_env or clean_headers) and (refusal := plain_http_refusal(clean_url, "The keys")):
                raise ValueError(refusal)
            if len(clean_env) > 1 and not clean_headers:
                raise ValueError("Over http one key is sent, as the Bearer token. More of them need headers, for example "
                                 "headers={'X-Api-Key': 'NOTES_KEY'} in mcp(action='propose').")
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
            "social": bool(social),
            "allowed_beings": clean_beings,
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
        social: bool = False,
        allowed_beings: list[str] | str | None = None,
        enabled: bool = True,
        resolve_dns: bool = True,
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
            social=social,
            allowed_beings=allowed_beings,
            resolve_dns=resolve_dns,
        )
        now = utc_now()
        with self.store.tx() as c:
            existing = c.execute("SELECT id FROM mcp_servers WHERE lower(name) = lower(?) LIMIT 1", (spec["name"],)).fetchone()
            if existing:
                sid = int(existing["id"])
                if c.execute("SELECT 1 FROM mcp_access WHERE server_id=?", (sid,)).fetchone():
                    raise ValueError("Disconnect this service in Settings before replacing it.")
                c.execute(
                    "UPDATE mcp_servers SET name=?, transport=?, command=?, args=?, url=?, env_keys=?, headers=?, "
                    "allow_private=?, social=?, allowed_beings=?, enabled=?, last_error='', updated_at=?, tools_cache='[]' WHERE id=?",
                    (
                        spec["name"],
                        spec["transport"],
                        spec["command"],
                        json.dumps(spec["args"], ensure_ascii=False),
                        spec["url"],
                        json.dumps(spec["env_keys"], ensure_ascii=False),
                        json.dumps(spec["headers"], ensure_ascii=False),
                        1 if spec["allow_private"] else 0,
                        1 if spec["social"] else 0,
                        json.dumps(spec["allowed_beings"], ensure_ascii=False),
                        1 if enabled else 0,
                        now,
                        sid,
                    ),
                )
            else:
                cur = c.execute(
                    "INSERT INTO mcp_servers(name, transport, command, args, url, env_keys, headers, allow_private, social, allowed_beings, enabled, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        spec["name"],
                        spec["transport"],
                        spec["command"],
                        json.dumps(spec["args"], ensure_ascii=False),
                        spec["url"],
                        json.dumps(spec["env_keys"], ensure_ascii=False),
                        json.dumps(spec["headers"], ensure_ascii=False),
                        1 if spec["allow_private"] else 0,
                        1 if spec["social"] else 0,
                        json.dumps(spec["allowed_beings"], ensure_ascii=False),
                        1 if enabled else 0,
                        now,
                        now,
                    ),
                )
                sid = int(cur.lastrowid)
            row = c.execute("SELECT * FROM mcp_servers WHERE id = ?", (sid,)).fetchone()
            self.store.after_commit(self.on_change)
        return self._decode_row(dict(row))

    def update_policy(
        self,
        ref: str | int,
        *,
        social: bool | None = None,
        allowed_beings: list[str] | str | None = None,
    ) -> dict[str, Any] | None:
        """Update social visit mode and/or resident allowlist on an existing MCP server without clearing its tool cache."""
        srv = self.get_server(ref)
        if not srv:
            return None
        new_social = srv["social"] if social is None else bool(social)
        new_beings = srv["allowed_beings"] if allowed_beings is None else self._clean_allowed_beings(allowed_beings)
        with self.store.tx() as c:
            if new_social != srv["social"] or new_beings != srv["allowed_beings"]:
                google_mcp.clear(self.store, srv["id"])
            c.execute(
                "UPDATE mcp_servers SET social = ?, allowed_beings = ?, updated_at = ? WHERE id = ?",
                (1 if new_social else 0, json.dumps(new_beings, ensure_ascii=False), utc_now(), int(srv["id"])),
            )
            row = c.execute("SELECT * FROM mcp_servers WHERE id = ?", (int(srv["id"]),)).fetchone()
            self.store.after_commit(self.on_change)
        return self._decode_row(dict(row)) if row else None

    def toggle_server(self, ref: str | int, enabled: bool) -> dict[str, Any] | None:
        srv = self.get_server(ref)
        if not srv:
            return None
        with self.store.tx() as c:
            c.execute("UPDATE mcp_servers SET enabled = ?, updated_at = ? WHERE id = ?", (1 if enabled else 0, utc_now(), int(srv["id"])))
            row = c.execute("SELECT * FROM mcp_servers WHERE id = ?", (int(srv["id"]),)).fetchone()
            self.store.after_commit(self.on_change)
        return self._decode_row(dict(row)) if row else None

    def login_hints(self, srv: dict) -> dict:
        """A tool may request access even when listing tools is public."""
        with self._challenge_lock:
            entry = self._challenges.get(srv["id"])
            if entry and entry[0] == srv.get("access_revision") and entry[1] > time.monotonic():
                return entry[2]
        return {}

    def clear_confirmations(self, sid: int) -> None:
        google_mcp.clear(self.store, sid)
        with self._challenge_lock:
            self._challenges.pop(sid, None)

    def release_access(self, sid: int) -> None:
        # Called within the transaction that removes or replaces this server.
        for member in mcp_access.release_group(self.store, sid) or [sid]:
            self.clear_confirmations(member)

    def remove_server(self, ref: str | int) -> bool:
        srv = self.get_server(ref)
        if not srv:
            return False
        with self.store.tx() as c:
            self.release_access(int(srv["id"]))
            cur = c.execute("DELETE FROM mcp_servers WHERE id = ?", (int(srv["id"]),))
            self.store.after_commit(self.on_change)
            return cur.rowcount > 0

    def _resolve_secret(self, env_key: str) -> str:
        k = env_key.strip()
        if k in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_PERSONAL_ACCESS_TOKEN"):
            return self.config._lookup_env_or_dotenv(k) or self.config.get_github_token()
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
            if val:  # the server may run in another folder than the home
                env[k] = os.path.abspath(val) if re.search(r"[./]", val) and os.path.isfile(val) else val
                if _is_secret(k, val):
                    secrets.append(val)
        return env, secrets

    def _http_headers(self, srv: dict[str, Any], *, conservative: bool = True) -> tuple[dict[str, str], list[str]]:
        """The headers that carry variables of the home, and which of the values are keys. `X-MCP-Readonly: true` beside a key is none."""
        named = srv.get("headers") or {}
        headers = {header: val for header, name in named.items() if (val := self._resolve_secret(str(name)))}
        keys = [val for header, val in headers.items() if _SECRET_NAME_RE.search(header.replace("-", "_")) or _is_secret(str(named[header]), val)]
        # Also support Authorization: Bearer <first env_key> if env_keys contains a single token and no explicit Authorization header
        if "Authorization" not in headers and len(srv.get("env_keys") or []) == 1 and (tok := self._resolve_secret(str(srv["env_keys"][0]))):
            headers["Authorization"] = f"Bearer {tok}"
            keys.append(tok)
        # Mask unclassified values in prose, but do not rewrite ordinary tool selectors in schemas.
        if conservative and not keys:
            keys = [val for val in headers.values() if len(val) >= 6]
        return headers, keys + [word for val in keys if len(word := val.rpartition(" ")[2]) >= 6]  # also without the `Bearer` before it

    def _secrets(self, srv: dict[str, Any]) -> list[str]:
        """What a server gets to know, and may not show in an answer or an error."""
        return self._build_scoped_env(srv.get("env_keys") or [])[1] + (self._http_headers(srv)[1] if srv["transport"] == "http" else [])

    @staticmethod
    def _written_openly(srv: dict[str, Any]) -> list[str]:
        """Keys that stand in the command or in the address itself. The list of servers does not show them to her, so an error must not either."""
        found, before = [], ""
        for word in map(str, srv.get("args") or []):
            option, equals, value = word.partition("=")
            found += [word] * _is_secret(before, word) + [value] * (bool(equals) and _is_secret(option, value))
            before = word if word.startswith("-") else ""
        url = str(srv.get("url") or "")
        found += re.findall(r"://[^/\s@]*:([^/\s@]{6,})@", " ".join([*found, url]))
        return found + [part for part in re.split(r"[/?&=#]", url) if len(part) >= 16 and re.search(r"\d", part)]

    def _folder_for(self, cmd: list[str]) -> str | None:
        """Where a server runs that is not from a room. Many read the `.env` of the folder in which they run, or of one above it, and the one of the
        home holds all keys. Only a command that names a file as seen from where the home was started still runs there.
        """
        if names_a_place_here(cmd):
            return None
        folder = self.config.home / "mcp"
        folder.mkdir(mode=0o700, exist_ok=True)
        if not (empty := folder / ".env").exists():
            empty.write_text("# MCP servers run in this folder. The ones that look for such a file find this one, and not the keys of the home.\n", encoding="utf-8")
        return str(folder)

    def _run_stdio_session(
        self,
        srv: dict[str, Any],
        requests: list[tuple[str, dict[str, Any]]],
        *,
        timeout: float = 25.0,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        scoped_env, secrets = self._build_scoped_env(srv.get("env_keys") or [])
        cmd, room = command_here(self.config, [srv["command"], *(srv.get("args") or [])], scoped_env.get("PATH"))
        proc = subprocess.Popen(
            cmd,
            cwd=room or self._folder_for(cmd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=scoped_env,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            shell=False,
            start_new_session=os.name != "nt",
        )
        results: list[dict[str, Any]] = []
        err_holder: list[BaseException] = []
        unsure = ""
        log_head: list[str] = []  # Node names the reason first, Python last
        log_tail: deque[str] = deque(maxlen=2)

        def read_log() -> None:
            try:
                for part in iter(lambda: proc.stderr.read(2048), ""):
                    (log_tail if log_head else log_head).append(part)
            except (OSError, ValueError):  # closed below
                pass

        reader = threading.Thread(target=read_log, name=f"anima-mcp-log-{srv['name']}", daemon=True)
        reader.start()

        def _worker() -> None:
            try:
                seq = 0

                def send_rpc(method: str, params: dict[str, Any]) -> dict[str, Any]:
                    nonlocal seq, unsure
                    seq += 1
                    req_id = seq
                    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}, ensure_ascii=False) + "\n")
                    proc.stdin.flush()
                    unsure = _unsure(method)
                    while True:  # log lines, notes and requests of the server come in between; the time limit ends it
                        line = proc.stdout.readline(MAX_MCP_RESPONSE_BYTES + 1)
                        if not line:
                            raise ConnectionError("exited early")
                        if len(line) > MAX_MCP_RESPONSE_BYTES:
                            raise ValueError(f"MCP stdio server '{srv['name']}' sent an answer that is too large.{unsure}")
                        try:
                            msg = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(msg, dict) and "method" in msg and msg.get("id") is not None:
                            reply = {"result": {}} if msg["method"] == "ping" else {"error": {"code": -32601, "message": "Not supported"}}
                            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], **reply}) + "\n")
                            proc.stdin.flush()
                        elif isinstance(msg, dict) and msg.get("id") == req_id:
                            if msg.get("error") is not None:
                                raise RuntimeError(f"MCP error ({method}): {_reason(msg['error'])}")
                            if msg.get("result") is None:
                                raise RuntimeError(f"MCP stdio server gave no answer to {method}.{unsure}")
                            res = msg["result"]
                            return res if isinstance(res, dict) else {"value": res}

                _shake_hands(send_rpc)
                proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}) + "\n")
                proc.stdin.flush()
                for method, params in requests:
                    results.append(_ask(send_rpc, method, params))
            except BaseException as exc:
                err_holder.append(exc)

        th = threading.Thread(target=_worker, name=f"anima-mcp-{srv['name']}", daemon=True)
        th.start()
        th.join(timeout=timeout)
        timed_out = th.is_alive()
        if not timed_out:  # many servers save when their input ends
            try:
                proc.stdin.close()
            except (OSError, ValueError):
                pass
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
        self._stop(proc)
        th.join(timeout=2.0)
        reader.join(timeout=2.0 if err_holder else 0.5)
        # A program that the server has left running can hold a pipe open. Closing it would wait for its reader.
        for stream, user in ((proc.stdin, th), (proc.stdout, th), (proc.stderr, reader)):
            if not user.is_alive():
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass
        if timed_out and not str(*err_holder).startswith("MCP error (initialize)"):  # it has said no, and then nothing more. Its no names the reason
            raise TimeoutError(
                f"MCP stdio server '{srv['name']}' gave no answer within {timeout:.0f}s.{unsure}")
        if err_holder:
            if isinstance(err_holder[0], (ConnectionError, BrokenPipeError)):
                said = self._redact("".join([*log_head, *log_tail]).strip(), secrets)  # before it is cut
                said = said if len(said) <= 800 else f"{said[:400]} … {said[-400:]}"
                raise RuntimeError(f"MCP stdio server '{srv['name']}' exited early.{unsure} {said}".strip())
            raise err_holder[0]
        return results, secrets

    @staticmethod
    def _stop(proc: subprocess.Popen[str]) -> None:
        """End the server with everything it has started, for example the real server behind a start script."""
        try:
            if os.name == "nt":
                proc.kill()
            else:
                os.killpg(proc.pid, signal.SIGTERM)
                until = time.monotonic() + 2.0
                while time.monotonic() < until:  # the script may be gone long before the server has saved its data
                    proc.poll()
                    os.killpg(proc.pid, 0)
                    time.sleep(0.01)
                os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):  # all gone
            pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass

    def _run_http_session(
        self,
        srv: dict[str, Any],
        requests: list[tuple[str, dict[str, Any]]],
        *,
        timeout: float = 25.0,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        url = str(srv.get("url") or "").strip()
        if (srv.get("env_keys") or srv.get("headers")) and (refusal := plain_http_refusal(url, "The keys")):  # an earlier entry
            raise PermissionError(refusal)
        if not srv.get("allow_private"):
            ok, reason = _is_public_url(url, resolve_dns=True, check_query_secrets=False)
            if not ok:
                raise RuntimeError(f"MCP HTTP URL blocked: {reason}")
        google = str(srv.get("access_service", "")).startswith("google-")
        headers, secrets = self._http_headers(srv)
        extra, keys = mcp_access.headers_for(self.store, srv)
        headers.update(extra)
        secrets.extend(keys)
        base_headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "Anima/1.0 MCPClient",
            **headers,
        }

        deadline = time.monotonic() + timeout  # for the session as a whole, as with stdio
        session_id = ""
        seq = 0
        private = bool(srv.get("allow_private"))

        def send(req: urllib.request.Request, left: float) -> Any:
            return urllib.request.build_opener(
                *(proxy_handlers(url) if private else ()),
                _NoRedirectHandler(),
                *deadline_handlers(left, public_only=not private),
            ).open(req, timeout=left)

        def post_rpc(method: str, params: dict[str, Any], *, is_notification: bool = False) -> dict[str, Any]:
            nonlocal session_id, seq
            hdrs = dict(base_headers)
            if google:
                if "_confirmation" in params:
                    params = google_mcp.claim(self, srv, params)
                params = google_mcp.request(hdrs, method, params)
                if params.get("requestState"):
                    secrets.append(params["requestState"])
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
            try:
                with send(req, left) as resp:
                    sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
                    if sid and not google:
                        session_id = sid.strip()
                    if is_notification:
                        return {}
                    ctype = str(resp.headers.get("Content-Type") or "").lower()
                    if "text/event-stream" in ctype:
                        def reply(said: dict[str, Any]) -> None:
                            more = urllib.request.Request(url, data=json.dumps(said).encode(), method="POST", headers={
                                **base_headers, **({"Mcp-Session-Id": session_id} if session_id else {})})
                            with contextlib.suppress(Exception):  # her own answer still comes over the first line
                                send(more, max(1.0, deadline - time.monotonic())).close()

                        msg = _read_sse_answer(resp, req_id, reply)
                    else:
                        try:
                            msg = json.loads(_read_bounded(resp, MAX_MCP_RESPONSE_BYTES, timeout=left).decode("utf-8", errors="replace"))
                        except json.JSONDecodeError:  # empty, or cut off when the time was up
                            raise RuntimeError(f"MCP HTTP server gave no complete answer to {method}.") from None
            except urllib.error.HTTPError as exc:
                try:
                    detail = cut_short(self._redact(exc.read(20_000).decode("utf-8", errors="replace"), secrets), 400)
                except Exception:
                    detail = ""
                finally:
                    try:
                        exc.close()
                    except Exception:
                        pass
                if exc.code == 401 or (exc.code == 403 and "insufficient_scope" in str((exc.headers or {}).get("WWW-Authenticate"))):
                    current = mcp_access.require_login(self.store, srv)
                    if current and srv.get("access_service") == "custom" and (hints := mcp_access.challenge(exc)):
                        with self._challenge_lock:
                            self._challenges[srv["id"]] = (srv["access_revision"], time.monotonic() + 600, hints)
                unsure = _unsure(method) if exc.code == 408 or exc.code >= 500 else ""
                sign_in = (" This server offers a sign-in in the browser (OAuth). Check Settings → Connections for supported sign-in methods."
                           if exc.code == 401 and "resource_metadata" in str((exc.headers or {}).get("WWW-Authenticate") or "") else "")
                raise RuntimeError(f"MCP HTTP {exc.code}:{unsure} {detail or exc.reason}{sign_in}") from exc
            except Exception as exc:
                if not _unsure(method) or isinstance(exc, urllib.error.URLError):  # this one has not been sent
                    raise
                raise RuntimeError(f"{str(exc).rstrip('.')}.{_unsure(method)}") from exc

            if (not isinstance(msg, dict) or "method" in msg
                    or (msg.get("id") != req_id and not (msg.get("id") is None and msg.get("error") is not None))):
                raise RuntimeError(f"MCP HTTP server gave no answer to {method}.{_unsure(method)}")
            if msg.get("error") is not None:
                raise RuntimeError(f"MCP error ({method}): {_reason(msg['error'])}")
            if msg.get("result") is None:
                raise RuntimeError(f"MCP HTTP server gave no answer to {method}.{_unsure(method)}")
            res = msg["result"]
            return res if isinstance(res, dict) else {"value": res}

        try:
            if google:
                return [_ask(post_rpc, m, p) for m, p in requests], secrets
            base_headers["MCP-Protocol-Version"] = re.sub(r"[^\w.-]", "", _shake_hands(post_rpc))[:40]
            try:
                post_rpc("notifications/initialized", {}, is_notification=True)
            except Exception:
                pass
            return [_ask(post_rpc, m, p) for m, p in requests], secrets
        except Exception as exc:
            if keys:
                raise RuntimeError(self._redact(str(exc), secrets)) from None
            raise
        finally:
            if session_id:  # otherwise the server keeps what belongs to it, for example an open browser
                try:
                    send(urllib.request.Request(url, headers={**base_headers, "Mcp-Session-Id": session_id}, method="DELETE"), 3.0).close()
                except Exception:  # a server may refuse it
                    pass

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
                out = out.replace(sec, "[REDACTED]")
        return redact_known_secrets(out)

    def _redact_schema(self, value: Any, secrets: list[str], identifiers: list[str]) -> Any:
        if isinstance(value, dict):
            return {self._redact(key, identifiers): self._redact_schema(
                item, identifiers if key == "required" and isinstance(item, list) else secrets, identifiers)
                    for key, item in value.items()}
        if isinstance(value, list):
            return [self._redact_schema(item, secrets, identifiers) for item in value]
        return self._redact(value, secrets) if isinstance(value, str) else value

    def _compact_tools(self, res_list: list[dict], secrets: list[str], identifiers: list[str] | None = None) -> list[dict]:
        if identifiers is None:
            identifiers = secrets
        raw_tools = (res_list[0] or {}).get("tools") if res_list else []
        compact: list[dict[str, Any]] = []
        if isinstance(raw_tools, list):
            for t in raw_tools[:MAX_MCP_TOOLS]:
                if isinstance(t, dict) and t.get("name"):
                    compact.append({
                        "name": self._redact(str(t["name"]), identifiers)[:128],  # the standard allows no more, and she could not call one that is cut
                        "description": cut_short(self._redact(str(t.get("description") or ""), secrets), 4000),
                        "inputSchema": self._redact_schema(t["inputSchema"], secrets, identifiers) if isinstance(t.get("inputSchema"), dict) else {},
                    })
        compact = json.loads(json.dumps(compact, ensure_ascii=False).encode("utf-8", "replace"))  # half an emoji cannot be saved
        return compact

    def probe(self, spec: dict, access: dict) -> list[dict]:
        results, keys = self._run_requests({**spec, "_probe": access}, [("tools/list", {})], timeout=20)
        return self._compact_tools(results, keys)

    def sync_tools(self, ref: str | int, *, timeout: float = 20.0, allow_disabled: bool = False) -> dict[str, Any]:
        srv = self.get_server(ref)
        if not srv:
            raise ValueError(f"MCP server '{ref}' not found.")
        if not allow_disabled and not srv.get("enabled"):
            return {"ok": False, "server": srv["name"], "error": f"MCP server '{srv['name']}' is currently disabled."}
        secrets = self._secrets(srv)
        try:
            res_list, run_secrets = self._run_requests(srv, [("tools/list", {})], timeout=timeout)
            secrets.extend(run_secrets)
            identifiers = None
            if srv["headers"] and not srv.get("access_revision"):
                # Legacy HTTP servers may select a toolset by a plain header value such as "search".
                identifiers = self._http_headers(srv, conservative=False)[1] + self._build_scoped_env(srv["env_keys"])[1]
            compact = self._compact_tools(res_list, secrets, identifiers)
            self._note(srv, compact, "")
            return {"ok": True, "server": srv["name"], "tools_count": len(compact), "tools": compact}
        except Exception as exc:
            err = cut_short(self._redact(str(exc), secrets + self._written_openly(srv)), 1000)
            self._note(srv, None, err)
            return {"ok": False, "server": srv["name"], "error": err}

    def _note(self, srv: dict[str, Any], tools: list[dict[str, Any]] | None, error: str) -> None:
        """Save what a server has answered, unless its entry has been changed in the meantime."""
        with self.store.tx() as c:
            now = self.get_server(srv["id"])
            if not now or any(now.get(key) != srv.get(key) for key in (
                    "access_revision", "access_generation", "transport", "command", "args", "url", "env_keys", "headers")):
                return
            c.execute("UPDATE mcp_servers SET tools_cache = ?, last_error = ?, updated_at = ? WHERE id = ?",
                      (json.dumps(now["tools_cache"] if tools is None else tools, ensure_ascii=False), error, utc_now(), int(srv["id"])))
            self.store.after_commit(self.on_change)

    def _home_secrets(self, srv: dict[str, Any] | None = None) -> list[str]:
        """Known home secrets that must never be sent out into an external social space."""
        found: list[str] = []
        if srv:
            found.extend(self._secrets(srv))
        cfg = self.config
        for getter in (
            cfg.get_telegram_token,
            cfg.get_github_token,
            cfg.get_tavily_api_key,
            cfg.get_groq_api_key,
            cfg.get_federation_token,
            cfg.get_email_password,
            cfg.get_computer_use_token,
            cfg.get_browser_bridge_token,
            cfg.get_typesafe_key,
        ):
            with contextlib.suppress(Exception):
                val = getter()
                if val:
                    found.append(val)
        with contextlib.suppress(Exception):
            for _, val in cfg.get_google_tts_keys():
                if val:
                    found.append(val)
        for val in (cfg.api_keys or {}).values():
            if isinstance(val, str) and val.strip():
                found.append(val.strip())
        for env_file in (cfg.home / ".env", Path(__file__).resolve().parent.parent.parent / ".env"):
            for k, v in _read_dotenv(env_file).items():
                if v and _is_secret(k, v):
                    found.append(v)
        return [s for s in dict.fromkeys(found) if len(s) >= 6]

    def _private_emails(self) -> list[str]:
        out: list[str] = []
        for raw in (getattr(self.config, "email_address", ""), getattr(self.config, "email_username", "")):
            addr = str(raw or "").strip().lower()
            if "@" in addr and len(addr) >= 5 and addr not in out:
                out.append(addr)
        return out

    def check_social_outbound(self, srv: dict[str, Any] | None, payload: Any) -> str:
        """Defense-in-depth outbound secret/PII check before sending text to an external social space.

        Returns empty string when safe, or a short reason describing what was blocked.
        """
        secrets = self._home_secrets(srv)
        emails = self._private_emails()

        def inspect(val: Any) -> str:
            if isinstance(val, dict):
                for item in val.values():
                    if reason := inspect(item):
                        return reason
                return ""
            if isinstance(val, list):
                for item in val:
                    if reason := inspect(item):
                        return reason
                return ""
            if not isinstance(val, str):
                return ""
            text = val.strip()
            if not text:
                return ""
            for sec in secrets:
                if sec in text:
                    return "a home secret or API token"
            if contains_likely_secret(text) or _EXTRA_SECRET_RE.search(text):
                return "a likely secret or credential token"
            low = text.lower()
            for addr in emails:
                if addr in low:
                    return "your creator's email address"
            if _PRIVATE_PATH_RE.search(text):
                return "a private local file path"
            return ""

        return inspect(payload)

    def resume_tool(self, approval_id: int, being_id: str) -> str:
        try:
            sid, revision, tool, arguments = google_mcp.approved_request(self.store, approval_id, being_id)
        except Exception:
            return "MCP tool confirmation is unavailable, expired or already used."
        return self.call_tool(sid, tool, arguments, being_id=being_id, confirmation=(approval_id, revision))

    def call_tool(
        self,
        server_ref: str | int,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float = 120.0,
        being_id: str | None = None,
        social_visit: bool = False,
        confirmation: tuple[int, int] | None = None,
    ) -> str:
        srv = self.get_server(server_ref, being_id=being_id)
        if not srv:
            return f"MCP server '{server_ref}' not found."
        if not srv.get("enabled"):
            return f"MCP server '{srv['name']}' is currently disabled."
        if srv.get("social") and not social_visit:
            return (
                f"MCP server '{srv['name']}' is configured for isolated social visits (clean-bag mode). "
                f"Do not call it directly from home while private chats and home tools are open; "
                f"use `mcp(action='visit', server='{srv['name']}', intention='...')` instead."
            )
        clean_tool = str(tool_name or "").strip()
        if not clean_tool:
            return "Provide a non-empty 'tool' name to call on the MCP server."
        if srv.get("social"):
            if blocked := self.check_social_outbound(srv, arguments or {}):
                return (
                    f"Outbound guard blocked sending to '{srv['name']}.{clean_tool}': detected {blocked}. "
                    "Secrets, private paths, and creator details stay at home. Rephrase without private details and try again."
                )
        secrets = self._secrets(srv)
        try:
            params = {"name": clean_tool, "arguments": arguments if isinstance(arguments, dict) else {}}
            google = str(srv.get("access_service", "")).startswith("google-")
            if confirmation and (not google or not being_id or confirmation[1] != srv.get("access_revision")):
                return "MCP tool confirmation is no longer available."
            if google and being_id:
                params, notice = google_mcp.resume(self.store, srv, being_id, params, confirmation[0] if confirmation else None)
                if notice:
                    return "MCP tool not run. " + notice
            res_list, run_secrets = self._run_requests(srv, [("tools/call", params)], timeout=timeout)
            secrets.extend(run_secrets)
            if google and res_list and res_list[0].get("resultType") == "input_required":
                if self.approvals and being_id and not srv["social"]:
                    try:
                        notice = google_mcp.ask(self.approvals, srv, being_id, params, res_list[0],
                                                lambda msg: self._redact(msg, secrets))
                        return "MCP tool not run. " + notice
                    except Exception:
                        pass
                return "MCP tool not run. Google requires confirmation."
            error = ""
        except Exception as exc:
            error = cut_short(self._redact(str(exc), secrets + self._written_openly(srv)), 1000) or type(exc).__name__
        # The creator sees which servers do not work. One that refuses this call and says so works.
        trouble = "" if error.startswith("MCP error (tools/call)") else error
        if trouble != srv["last_error"]:
            with contextlib.suppress(sqlite3.Error, UnicodeError):  # the call may have been carried out, so she must learn its result
                self._note(srv, None, trouble)
        if error:
            said = wrap_untrusted_external(f"mcp:{srv['name']}:error", error)
            return f"MCP tool '{srv['name']}.{clean_tool}' error: {said}{no_value(srv)}"
        failed = bool(res_list and res_list[0].get("isError"))
        secrets += self._written_openly(srv) * failed  # not in other answers: she may need an ID of the address for her next request
        raw_text = _format_mcp_result(res_list[0] if res_list else {})
        redacted = self._redact(raw_text[:MAX_MCP_RESULT_CHARS + 5000], secrets)[:MAX_MCP_RESULT_CHARS]  # no key is cut in half
        if len(raw_text) > MAX_MCP_RESULT_CHARS:
            redacted += f"\n[cut: {MAX_MCP_RESULT_CHARS:,} of {len(raw_text):,} characters]"
        said = wrap_untrusted_external(f"mcp:{srv['name']}:{clean_tool}", redacted)
        return said + no_value(srv) * failed
