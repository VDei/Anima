"""Lightweight ThreadingHTTPServer REST API + SSE live stream + static Web UI."""

from __future__ import annotations

import base64
import errno
import hashlib
import ipaddress
import json
import mimetypes
import queue
import re
import socket
import sqlite3
import sys
import threading
import time
import urllib.parse
import uuid
from contextlib import suppress
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ..channels.email_channel import addresses_in
from ..channels.telegram import TelegramBridge, wrong_setting
from ..config import PROVIDER_PRESETS, ZONES
from ..core.being import BeingRoom
from ..core.cli_agents import AGENTS
from ..core.world import DuplicateCommand, HomeInUse, World, is_creator_command
from ..providers.base import parse_model_spec
from ..store import parse_row_id
from ..timezones import find_zone
from ..tools.connectors import needs_a_shell
from ..tools.documents import MAX_STATIC_IMAGE_BYTES, encode_rfc5987_header_value, resolve_safe_room_attachment, validate_static_image_bytes
from ..tools.web import _LOCAL_SUFFIXES
from . import catalog, connections
from .agent_setup import AgentSetup, SetupError

STATIC_DIR = Path(__file__).with_name("static")
CSP = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; media-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'"


_SETTING_LIMITS = {
    "calendar_ics_paths": 20, "calendar_ics_urls": 20, "calendar_cli_cmd": 1000, "email_allowed_senders": 30, "email_imap_host": 200,
    "email_smtp_host": 200, "email_address": 200, "email_username": 200, "email_maildir_path": 1000, "federation_instance_name": 60,
    "federation_token": 200, "federation_listen_host": 100,
}


def _would_do_nothing(data: dict[str, Any], world: World) -> str:
    """Which setting could be saved, but would never work, and nobody would hear of it."""
    config = world.config
    token, chat_id = (value.strip() if isinstance(value := data.get(key), str) else "" for key in ("telegram_bot_token", "telegram_chat_id"))
    if problem := wrong_setting(token, chat_id):
        return problem
    senders = data.get("email_allowed_senders")
    if odd := next((text for one in (senders if isinstance(senders, list) else ()) if (text := str(one).strip()) and not addresses_in(text)), ""):
        return f"Your addresses for letters to the home: '{odd[:80]}' holds no email address."
    if isinstance(clis := data.get("cli_agents"), list) and (odd := next((str(one) for one in clis if str(one) not in AGENTS), "")):
        return f"There is no agent CLI '{odd[:40]}' here, only {', '.join(AGENTS)}."
    urls = data["provider_urls"].values() if isinstance(data.get("provider_urls"), dict) else ()
    single = data["provider_url"].get("base_url") if isinstance(data.get("provider_url"), dict) else ""
    if odd := next((text for one in (*urls, single) if (text := str(one or "").strip()) and not re.match(r"https?://", text, re.IGNORECASE)), ""):
        return "The address of a model server begins with http:// or https://."
    if isinstance(command := data.get("calendar_cli_cmd"), str) and command.strip() != config.calendar_cli_cmd and (problem := needs_a_shell(command)):
        return problem
    for key, kind in (("email_imap_host", "IMAP"), ("email_smtp_host", "SMTP")):
        if isinstance(server := data.get(key), str) and server.strip() and not re.fullmatch(r"(?:\[[0-9A-Fa-f:]+\]|[^\s:/]+)(?::\d{1,5})?", server.strip()):
            return f"The {kind} host is the name of a server, as imap.gmail.com, or with its port, as smtp.ukr.net:465. '{server.strip()[:80]}' is none."
    monthly, model = data.get("lora_auto_monthly", config.lora_auto_monthly), data.get("lora_base_model", config.lora_base_model)
    if monthly and not str(model or "").strip() and {"lora_auto_monthly", "lora_base_model"} & set(data):
        return "The monthly training needs a base model."
    embedder = value.strip() if isinstance(value := data.get("embedding_model"), str) else ""
    if embedder not in ("", world.embeddings.model_spec):
        found: Any = None
        with suppress(Exception):  # no model behind the colon, or what the server says
            provider = parse_model_spec(embedder).provider
            if provider == "opencode_go":
                return "The OpenCode Go connection is for chat models only."
            # Without a provider that is known here it is looked for on Unsloth Studio, and only that can tell whether he means it. But it cannot be asked yet
            # if its address or its key comes with this very save.
            sure = ":" in embedder or provider != "unsloth" or provider in {**(data.get("provider_urls") or {}), **(data.get("api_keys") or {})}
            found = provider in {**PROVIDER_PRESETS, **config.providers} and sure or world.embeddings._ask(embedder, "test")
        if not found:
            return f"The embedding model is written with its provider, as ollama:nomic-embed-text or openai:text-embedding-3-small. '{embedder[:80]}' gives no vector."
    return ""


def _make_handler(world: World, telegram: TelegramBridge | None):
    directory = catalog.Catalog(world)
    setup_agents = AgentSetup(world)

    class Handler(BaseHTTPRequestHandler):
        agent_setup = setup_agents
        protocol_version = "HTTP/1.1"
        timeout = 60  # a phone that has gone out of reach never closes its connections, and each of them takes one of the files that the home may open

        def setup(self) -> None:
            super().setup()
            send = self.wfile.write  # its time limit holds for all that it gets at once, and a file needs longer than that on a slow line
            self.wfile.write = lambda data: sum(send(data[at:at + 65_536]) for at in range(0, len(data), 65_536))

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_headers(self, status: int, content_type: str, length: int | None = None, *, save_as: str = "") -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            if save_as:
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{encode_rfc5987_header_value(save_as)}")
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            if length is not None:
                self.send_header("Content-Length", str(length))
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()

        def _send_json(self, data: Any, status: int = 200) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8", errors="replace")  # Linux allows any bytes in the name of a file
            self._send_headers(status, "application/json; charset=utf-8", len(body))
            self.wfile.write(body)

        def _send_sent_file(self, message_id: int, number: int) -> None:
            """A file that a resident has sent with a letter. Pictures are shown, everything else is only saved."""
            row = world.store.query_one(
                "SELECT sender_id, attachments FROM messages WHERE id = ? AND sender_type = 'being' AND recipient_type = 'creator'", (message_id,))
            files = json.loads(row["attachments"] or "[]") if row else []
            sent = files[number] if number < len(files) else {}
            if sent.get("kind") != "room_file":
                self._send_json({"error": "File not found"}, 404)
                return
            ok, file, reason = resolve_safe_room_attachment(BeingRoom(world.config.rooms_dir, row["sender_id"]).root, str(sent.get("room_path") or ""))
            data = file.read_bytes() if ok and file else b""
            if not ok or sent.get("content_sha256") and hashlib.sha256(data).hexdigest() != sent["content_sha256"]:  # earlier builds have not noted it
                self._send_json({"error": reason or "The file has been changed since it was sent. Look for it in the room."}, 410)
                return
            is_picture, mime, _, _ = validate_static_image_bytes(data, max_bytes=len(data) + 1)
            self._send_headers(200, mime if is_picture else "application/octet-stream", len(data), save_as="" if is_picture else str(sent["filename"]))
            self.wfile.write(data)

        def _turn_away(self, error: str, status: int) -> None:
            """Answer and hang up: the unread body must not be taken for another request."""
            self.close_connection = True
            self._send_json({"ok": False, "error": error}, status)
            # Closing at once would reset the connection of a client that is still sending, and lose the answer.
            until = time.monotonic() + 10
            try:
                self.connection.shutdown(socket.SHUT_WR)
                self.connection.settimeout(1)
                while self.rfile.read1(65_536) and time.monotonic() < until:
                    pass
            except OSError:
                pass

        def _read_raw_body(self) -> tuple[bytes | None, int, str]:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None or str(raw_len).strip() == "":
                return b"", 200, ""
            try:
                length = int(raw_len)
            except (TypeError, ValueError):
                return None, 400, "Invalid Content-Length header."
            if length < 0:
                return None, 400, "Negative Content-Length header."
            if length > 15_000_000:
                return None, 413, "Request payload exceeds 15 MB limit."
            return (self.rfile.read(length) if length > 0 else b""), 200, ""

        def parse_request(self) -> bool:
            if not super().parse_request():
                return False
            if self._known_host():
                return True
            self._turn_away("Unknown host name. To open the home under this name, add it to config.json, for example \"ui_allowed_hosts\": [\"anima.example.org\"].", 421)
            return False

        @staticmethod
        def _host_of(text: Any) -> str | None:
            """Without a port, and in the settings also without https://."""
            text = str(text or "").strip().lower()
            try:
                return (urllib.parse.urlsplit(text if "//" in text else f"//{text}").hostname or "").rstrip(".")
            except ValueError:
                return None

        def _own_names(self) -> list[str]:
            own = world.config.ui_allowed_hosts
            own = own if isinstance(own, list) else [own]  # written by hand as a single text
            return [name for name in map(self._host_of, own) if name]

        def _known_host(self) -> bool:
            """A page of another site can make its own name lead to this computer, but it cannot take one of these."""
            return self._opens_under(self._host_of(self.headers.get("Host")))

        def _opens_under(self, name: str | None) -> bool:
            if name is None:
                return False
            try:
                ipaddress.ip_address(name)
                return True
            except ValueError:
                pass
            if "." not in name or name.endswith((*_LOCAL_SUFFIXES, ".ts.net")):
                return True
            return name in (self._host_of(world.config.ui_host), *self._own_names())

        def _check_csrf(self) -> tuple[bool, int, str]:
            """Block cross-origin and simple-form/text-plain CSRF POSTs against the local Web UI."""
            sec_site = str(self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_site == "cross-site":
                return False, 403, "Cross-site POST requests are blocked."
            origin = str(self.headers.get("Origin") or "").strip()
            if origin:
                if origin.lower() == "null":
                    return False, 403, "Null-origin POST requests are blocked."
                try:
                    parsed_origin = urllib.parse.urlparse(origin)
                except Exception:
                    return False, 403, "Invalid Origin header."
                req_host = str(self.headers.get("Host") or "").strip().lower()
                origin_host = str(parsed_origin.netloc or "").strip().lower()
                # A reverse proxy may put its own address into Host. The browser itself then says that the page has sent it, or he has entered the name.
                if not req_host or origin_host != req_host and sec_site != "same-origin" and self._host_of(origin) not in self._own_names() and not (
                        not sec_site and str(self.headers.get("Content-Type") or "").startswith("application/json") and self._opens_under(self._host_of(origin))):
                    return False, 403, "Cross-origin POST requests are blocked."
            ctype = str(self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            raw_len = str(self.headers.get("Content-Length") or "0").strip()
            has_body = raw_len.isdigit() and int(raw_len) > 0
            if (has_body or ctype) and ctype != "application/json":
                return False, 415, "POST requests require Content-Type: application/json."
            return True, 200, ""

        def _read_json(self) -> tuple[dict[str, Any] | None, int, str]:
            raw, code, err = self._read_raw_body()
            if raw is None:
                return None, code, err
            if not raw:
                return {}, 200, ""
            try:
                val = json.loads(raw.decode("utf-8", errors="replace"))
                return (val if isinstance(val, dict) else {}), 200, ""
            except ValueError:  # also a number of thousands of digits
                return None, 400, "Invalid JSON body."

        def _serve_static(self, rel: str) -> None:
            safe = rel.lstrip("/") or "index.html"
            target = (STATIC_DIR / safe).resolve()
            if STATIC_DIR.resolve() not in target.parents and target != STATIC_DIR.resolve():
                self._send_json({"error": "Not found"}, 404)
                return
            if not target.exists() or not target.is_file():
                self._send_json({"error": "Not found"}, 404)
                return
            ctype, _ = mimetypes.guess_type(str(target))
            if not ctype:
                ctype = "application/octet-stream"
            if ctype.startswith(("text/", "application/javascript")):
                ctype += "; charset=utf-8"
            body = target.read_bytes()
            self._send_headers(200, ctype, len(body))
            self.wfile.write(body)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path.startswith(catalog.CALLBACK):
                query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                accepted = directory.callback(path.removeprefix(catalog.CALLBACK), query)
                message = ("Повернись до Аніми, щоб завершити підключення. / Return to Anima to finish connecting."
                           if accepted else "Вхід не завершено. Повернись до Аніми. / Sign-in incomplete. Return to Anima.")
                body = message.encode()
                self._send_headers(200 if accepted else 400, "text/plain; charset=utf-8", len(body))
                self.wfile.write(body)
                return
            if path == "/" or path == "/index.html":
                self._serve_static("index.html")
                return
            if path in ("/style.css", "/app.js", "/favicon.svg"):
                self._serve_static(path.lstrip("/"))
                return
            if path == "/favicon.ico":
                self._send_headers(204, "image/x-icon", 0)
                return
            # Another site cannot read an answer, but as the address of a picture it could still order speech or fill the log.
            if str(self.headers.get("Sec-Fetch-Site") or "").strip().lower() in ("cross-site", "same-site"):
                self._send_json({"error": "Requests from other sites are blocked."}, 403)
                return
            # Under http://pi.local no browser sends that header, but the page itself names where it stands.
            host = self._host_of(self.headers.get("Host"))
            if (path.startswith("/api/tts/") and not self.headers.get("Sec-Fetch-Site") and host not in ("localhost", "127.0.0.1", "::1")
                    and self._host_of(self.headers.get("Referer")) != host):
                self._send_json({"error": "Requests from other sites are blocked."}, 403)
                return

            if path == "/api/connections":
                self._send_json({**connections.overview(world.config), **directory.overview()})
                return

            if path == "/api/state":
                world.config.refresh()
                beings = world.list_beings()
                for being in beings:
                    being["display_status"] = world.display_status(being)
                    being["newest_letter"] = world.store.query_one(
                        "SELECT MAX(id) AS id FROM messages WHERE sender_id = ? AND recipient_id = 'creator'", (being["id"],))["id"]
                self._send_json({
                    "home": str(world.config.home),
                    "paused": world.is_paused(),
                    "ui_language": world.config.ui_language,
                    "default_model": world.config.default_model,
                    "background_model": world.config.background_model,
                    "fallback_model": world.config.fallback_model,
                    "web_enabled": world.config.web_enabled,
                    "server_mode": world.config.server_mode,
                    "cli_agents": list(world.config.cli_agents),
                    "computer_use_mode": world.config.computer_use_mode,
                    "computer_use_backend": world.config.computer_use_backend,
                    **connections.address_state(world.config),
                    "computer_use": world.computer.status(),
                    "embedding_model": world.config.embedding_model,
                    "lora_base_model": world.config.lora_base_model,
                    "lora_auto_monthly": world.config.lora_auto_monthly,
                    "jev_configured": bool(world.config.get_typesafe_key()),
                    "github_configured": bool(world.config.get_github_token()),
                    "tavily_configured": bool(world.config.get_tavily_api_key()),
                    "groq_configured": bool(world.config.get_groq_api_key()),
                    "federation_token_configured": bool(world.config.get_federation_token()),
                    "tts": world.tts.status(),
                    "chatgpt": world.router.chatgpt.status(),
                    "telegram_configured": bool(world.config.get_telegram_token()),
                    "telegram_chat_id": world.config.telegram_chat_id,
                    "telegram_problem": telegram.problem if telegram else "",
                    "telegram_stranger": telegram.stranger if telegram else "",
                    "beings": beings,
                    "animals": world.animals.list_animals(),
                    "task_routing_enabled": world.config.task_routing_enabled,
                    "dream_hygiene_enabled": world.config.dream_hygiene_enabled,
                    "life_partner_mode": bool(world.config.life_partner_mode),
                    "user_timezone": str(world.config.user_timezone or ""),
                    "morning_briefing_enabled": bool(world.config.morning_briefing_enabled),
                    "morning_briefing_time": world.config.morning_briefing_time,
                    "quiet_hours_start": int(world.config.quiet_hours_start),
                    "quiet_hours_end": int(world.config.quiet_hours_end),
                    "life_checkin_enabled": bool(world.config.life_checkin_enabled),
                    "life_checkin_min_hours": float(world.config.life_checkin_min_hours),
                    "connectors_enabled": bool(world.config.connectors_enabled),
                    "calendar_ics_paths": list(world.config.calendar_ics_paths or []),
                    "calendar_ics_urls": list(world.config.calendar_ics_urls or []),
                    "calendar_cli_cmd": str(world.config.calendar_cli_cmd or ""),
                    "email_channel_enabled": bool(world.config.email_channel_enabled),
                    **connections.mail_state(world.config),
                    "email_allowed_senders": list(world.config.email_allowed_senders or []),
                    "email_triage_enabled": bool(world.config.email_triage_enabled),
                    "federation_enabled": bool(world.config.federation_enabled),
                    "federation_instance_name": str(world.config.federation_instance_name or ""),
                    "federation_listen_host": str(world.config.federation_listen_host or "127.0.0.1"),
                    "federation_listen_port": int(world.config.federation_listen_port or 8427),
                    "federation_listener": world.federation.listener_state(),
                    "connectors": world.connectors.status(),
                    "peers": world.federation.list_peers(),
                    "mcp_servers": world.mcp.list_servers(),
                    "pending_approvals": world.approvals.list(status="pending", limit=10),
                })
                return

            if path == "/api/mcp":
                self._send_json({"servers": world.mcp.list_servers()})
                return

            if path == "/api/activity":
                bid = (qs.get("being") or ["primary"])[0]
                self._send_json(world.activity_snapshot(bid))
                return

            if path == "/api/monitors":
                bid = (qs.get("being") or [None])[0]
                self._send_json({"monitors": world.monitors.list_monitors(bid)})
                return

            if path == "/api/peers":
                self._send_json({
                    "peers": world.federation.list_peers(),
                    "enabled": bool(world.config.federation_enabled),
                    "listen": f"{world.config.federation_listen_host}:{world.config.federation_listen_port}",
                })
                return

            if path.startswith("/api/media/"):
                fname = Path(urllib.parse.unquote(path[len("/api/media/"):])).name
                media_root = (world.config.home / "media").resolve()
                target = (media_root / fname).resolve()
                if not fname or media_root not in target.parents or not target.exists() or not target.is_file():
                    self._send_json({"error": "Media not found"}, 404)
                    return
                body = target.read_bytes()
                is_picture, mime, _, _ = validate_static_image_bytes(body, max_bytes=len(body) + 1)
                self._send_headers(200, mime if is_picture else "application/octet-stream", len(body), save_as="" if is_picture else fname)
                self.wfile.write(body)
                return

            if sent := re.fullmatch(r"/api/messages/([0-9]{1,18})/files/([0-9]{1,3})", path):
                self._send_sent_file(int(sent[1]), int(sent[2]))
                return

            if path == "/api/models":
                self._send_json(world.router.catalog())
                return

            if path == "/api/chatgpt/status":
                self._send_json(world.router.chatgpt.status())
                return

            if path.startswith("/api/tts/"):
                mid = parse_row_id(path[len("/api/tts/"):].strip("/"))
                if mid is None:
                    self._send_json({"error": "Invalid message ID"}, 400)
                    return
                row = world.store.query_one(
                    "SELECT m.id, m.content, b.identity AS sender_identity "
                    "FROM messages m LEFT JOIN beings b ON b.id = m.sender_id WHERE m.id = ?",
                    (mid,),
                )
                if not row:
                    self._send_json({"error": "Message not found"}, 404)
                    return
                try:
                    being_voice = None
                    if row.get("sender_identity"):
                        being_voice = json.loads(row["sender_identity"]).get("tts_voice")
                    res = world.tts.synthesize(
                        row["content"],
                        voice_name=being_voice,
                        audio_encoding="MP3",
                        cache_id=None,
                        persist_cache=False,
                    )
                    audio = res["audio"]
                    self._send_headers(200, "audio/mpeg", len(audio))
                    self.wfile.write(audio)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, 400)
                return

            if path.startswith("/api/beings/"):
                parts = [p for p in path.split("/") if p]
                # /api/beings/<id> or /api/beings/<id>/room?path=...
                if len(parts) == 3:
                    bid = urllib.parse.unquote(parts[2])
                    try:
                        self._send_json(world.being_overview(bid))
                    except ValueError as exc:
                        self._send_json({"error": str(exc)}, 404)
                    return
                if len(parts) == 5 and parts[3] == "notes":
                    self._send_json(world.whole_note(urllib.parse.unquote(parts[2]), parse_row_id(parts[4]) or 0))
                    return
                if len(parts) == 5 and parts[3] == "wakings":
                    self._send_json({"steps": world.waking_steps(urllib.parse.unquote(parts[2]), parse_row_id(parts[4]) or 0)})
                    return
                if len(parts) == 4 and parts[3] == "letters":
                    before = parse_row_id((qs.get("before") or [""])[0]) or 0
                    self._send_json({"messages": world.conversation(urllib.parse.unquote(parts[2]), before=before)})
                    return
                if len(parts) == 4 and parts[3] == "room":
                    being = world.get_being(urllib.parse.unquote(parts[2]))
                    if not being:  # ".." is a folder, too
                        self._send_json({"error": "Being not found"}, 404)
                        return
                    rel_file = (qs.get("path") or [""])[0]
                    room = BeingRoom(world.config.rooms_dir, being["id"])
                    try:
                        if rel_file:
                            file = room._safe_path(rel_file)
                            data = file.read_bytes() if file.is_file() and file.stat().st_size <= MAX_STATIC_IMAGE_BYTES else b""
                            is_picture, mime, _, _ = validate_static_image_bytes(data)
                            if is_picture:
                                self._send_json({"path": rel_file, "picture": f"data:{mime};base64,{base64.b64encode(data).decode()}"})
                                return
                            cut, content = {}, room.read_file(rel_file, part=room.MAX_FILE_BYTES)
                            if content.startswith("[Bytes 0..") and (size := file.stat().st_size) > room.MAX_FILE_BYTES:  # that line is for her
                                cut, content = {"shown": room.MAX_FILE_BYTES, "size": size}, content.partition("\n")[2]
                            self._send_json({"path": rel_file, "content": content, **cut})
                        else:
                            self._send_json({"files": room.list_files()})
                    except Exception as exc:
                        self._send_json({"error": str(exc)}, 400)
                    return

            if path == "/api/events":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Accel-Buffering", "no")  # else nginx keeps the news until 4 KB have come together
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                q = world.subscribe()
                try:
                    # The in-memory bus cannot see CLI/other daemon writes.
                    # data_version changes only for commits on other connections.
                    def now() -> tuple[Any, ...]:
                        world.config.refresh()  # `anima computer mode off` changes only config.json
                        return world.store.query_one("PRAGMA data_version"), world.config._disk_stamp
                    revision = now()
                    self.wfile.write(b": connected\n\n")
                    self.wfile.flush()
                    while not world.closing.is_set():
                        try:
                            evt = q.get(timeout=5.0)
                            chunk = f"event: {evt['type']}\ndata: {json.dumps(evt, ensure_ascii=False)}\n\n".encode("utf-8")
                            self.wfile.write(chunk)
                            self.wfile.flush()
                        except queue.Empty:
                            if world.closing.is_set():
                                break
                            current = now()
                            if current != revision:
                                revision = current
                                self.wfile.write(b"event: home_status\ndata: {}\n\n")
                            else:
                                self.wfile.write(b"event: ping\ndata: {}\n\n")  # an event, so that the page hears it
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                except sqlite3.ProgrammingError:
                    if not world.closing.is_set():
                        raise
                finally:
                    world.unsubscribe(q)
                return

            self._send_json({"error": "Not found"}, 404)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            ok_csrf, csrf_code, csrf_err = self._check_csrf()
            if not ok_csrf:
                self._turn_away(csrf_err, csrf_code)
                return

            data, read_code, read_err = self._read_json()
            if data is None:
                self._turn_away(read_err, read_code)
                return

            # Reject malformed flags before applying any part of an edit.
            # In particular the JSON string "false" is truthy in Python.
            flags = {"enabled", "async", "paused", "apply_all", "open_browser", "require_all_images", "allow_private", "sync"}
            if path == "/api/settings":
                flags.update({"task_routing_enabled", "dream_hygiene_enabled", "web_enabled", "server_mode", "lora_auto_monthly", "life_partner_mode",
                              "morning_briefing_enabled", "life_checkin_enabled", "connectors_enabled",
                              "email_channel_enabled", "email_triage_enabled", "federation_enabled"})
            if any(not isinstance(data[key], bool) for key in flags & data.keys()):
                self._send_json({"ok": False, "error": "Expected a JSON boolean."}, 400)
                return

            if path.startswith(("/api/approvals/", "/api/tasks/", "/api/monitors/")):
                parts = [p for p in path.split("/") if p]
                if len(parts) == 4 and parse_row_id(parts[2]) is None:
                    self._send_json({"ok": False, "error": "Invalid record ID."}, 400)
                    return

            if path.startswith("/api/approvals/"):
                parts = [p for p in path.split("/") if p]
                if len(parts) == 4 and parts[2].isdigit() and parts[3] in ("approve", "reject"):
                    res = world.approvals.decide(
                        int(parts[2]),
                        approve=(parts[3] == "approve"),
                        decided_by="web",
                        note=str(data.get("note") or ""),
                    )
                    self._send_json(res, 200 if res.get("ok") else 400)
                    return

            if path.startswith("/api/tasks/"):
                parts = [p for p in path.split("/") if p]
                if len(parts) == 4 and parts[2].isdigit() and parts[3] == "cancel":
                    res = world.subagents.cancel(int(parts[2]))
                    self._send_json(res, 200 if res.get("ok") else 400)
                    return

            if path == "/api/monitors":
                try:
                    if not isinstance(data.get("config", {}), dict):
                        raise ValueError("Monitor config must be a JSON object.")
                    mon = world.monitors.add_monitor(
                        being_id=str(data.get("being_id") or "primary"),
                        name=str(data.get("name") or ""),
                        kind=str(data.get("kind") or ""),
                        config=data.get("config", {}),
                        interval_minutes=int(data.get("interval_minutes") or 15),
                        cooldown_minutes=int(data.get("cooldown_minutes") or 60),
                        enabled=data.get("enabled"),
                    )
                    self._send_json({"ok": True, "monitor": mon})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                return

            if path.startswith("/api/monitors/"):
                parts = [p for p in path.split("/") if p]
                if len(parts) == 4 and parts[2].isdigit():
                    mid = int(parts[2])
                    if parts[3] == "toggle":
                        if "enabled" not in data:
                            self._send_json({"ok": False, "error": "Missing enabled flag."}, 400)
                            return
                        mon = world.monitors.toggle_monitor(mid, data["enabled"])
                        self._send_json({"ok": bool(mon), "monitor": mon}, 200 if mon else 404)
                        return
                    if parts[3] == "check":
                        try:
                            res = world.monitors.run_monitor_by_id(mid)
                            self._send_json({"ok": True, **res})
                        except Exception as exc:
                            self._send_json({"ok": False, "error": str(exc)}, 400)
                        return
                    if parts[3] == "delete":
                        ok_del = world.monitors.remove_monitor(mid)
                        self._send_json({"ok": ok_del}, 200 if ok_del else 404)
                        return

            if path == "/api/mcp":
                try:
                    srv = world.mcp.add_server(
                        name=str(data.get("name") or ""),
                        transport=str(data.get("transport") or "stdio"),
                        command=str(data.get("command") or ""),
                        args=data.get("args") or None,
                        url=str(data.get("url") or ""),
                        env_keys=data.get("env_keys"),
                        headers=data.get("headers") if isinstance(data.get("headers"), dict) else None,
                        allow_private=bool(data.get("allow_private", False)),
                        social=bool(data.get("social", False)),
                        allowed_beings=data.get("allowed_beings"),
                        enabled=bool(data.get("enabled", True)),
                    )
                    sync = world.mcp.sync_tools(srv["id"]) if (data.get("sync", True) and srv.get("enabled")) else None
                    srv_now = world.mcp.get_server(srv["id"]) or srv
                    self._send_json({"ok": True, "server": srv_now, "sync": sync})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                return

            if path.startswith("/api/mcp/"):
                parts = [p for p in path.split("/") if p]
                if len(parts) == 4:
                    key = urllib.parse.unquote(parts[2])
                    ref = parse_row_id(key) or key
                    act = parts[3]
                    if act == "toggle":
                        if "enabled" not in data:
                            self._send_json({"ok": False, "error": "Missing enabled flag."}, 400)
                            return
                        srv = world.mcp.toggle_server(ref, data["enabled"])
                        self._send_json({"ok": bool(srv), "server": srv}, 200 if srv else 404)
                        return
                    if act == "policy":
                        if "social" not in data and "allowed_beings" not in data:
                            self._send_json({"ok": False, "error": "Provide social and/or allowed_beings."}, 400)
                            return
                        try:
                            srv = world.mcp.update_policy(
                                ref,
                                social=bool(data["social"]) if "social" in data else None,
                                allowed_beings=data["allowed_beings"] if "allowed_beings" in data else None,
                            )
                            self._send_json({"ok": bool(srv), "server": srv}, 200 if srv else 404)
                        except ValueError as exc:
                            self._send_json({"ok": False, "error": str(exc)}, 400)
                        return
                    if act == "sync":
                        try:
                            res = world.mcp.sync_tools(ref, allow_disabled=True)
                            self._send_json(res, 200 if res.get("ok") else 400)
                        except Exception as exc:
                            self._send_json({"ok": False, "error": str(exc)}, 404)
                        return
                    if act == "delete":
                        ok_del = world.mcp.remove_server(ref)
                        self._send_json({"ok": ok_del}, 200 if ok_del else 404)
                        return

            if path == "/api/peers":
                try:
                    peer = world.federation.add_peer(
                        name=str(data.get("name") or ""),
                        url=str(data.get("url") or ""),
                        token_env=str(data.get("token_env") or ""),
                        enabled=data.get("enabled"),
                    )
                    self._send_json({"ok": True, "peer": peer})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                return

            if path.startswith("/api/peers/"):
                parts = [p for p in path.split("/") if p]
                if len(parts) == 4:
                    pname = urllib.parse.unquote(parts[2])
                    act = parts[3]
                    if act == "ping":
                        res = world.federation.ping_peer(pname)
                        self._send_json(res, 200 if res.get("ok") else 400)
                        return
                    if act == "delete":
                        ok_del = world.federation.remove_peer(pname)
                        self._send_json({"ok": ok_del}, 200 if ok_del else 404)
                        return

            if path == "/api/briefing":
                bid = str(data.get("being_id") or "primary")
                wake_async = bool(data.get("async", True))
                try:
                    res = world.proactive.trigger_briefing(bid, wake_now=True, manual=True)
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 404)
                    return
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                    return
                if wake_async and not world.is_paused():
                    world.wake_being_async(str(res.get("being_id") or bid), "pending", signal_id=res["signal"]["id"])
                self._send_json(res)
                return

            if path == "/api/message":
                text = str(data.get("text") or "")
                idem = None
                if (header := getattr(self, "headers", {}).get("Idempotency-Key")) is not None:
                    if not header.strip() or len(header) > 256 or is_creator_command(text.strip()):
                        self._send_json({"ok": False, "error": "A valid key applies only to ordinary messages."}, 400)
                        return
                    from ..core.tasks import IdempotencyLedger

                    idem = (hashlib.sha256(header.strip().encode()).hexdigest(), IdempotencyLedger.payload_sha256(data))
                being_id = str(data.get("being_id", "primary"))
                if not world.get_being(being_id):
                    self._send_json({"ok": False, "error": "Target being not found."}, 404)
                    return
                wake_async = bool(data.get("async", True))
                attachments: list[dict[str, Any]] = []
                pending: dict[Path, bytes] = {}
                raw_imgs = data.get("images")
                if isinstance(raw_imgs, list) and raw_imgs:
                    if is_creator_command(text):
                        error = ("Надішли команду й зображення окремо." if world.config.ui_language == "uk"
                                 else "Send the command and images separately.")
                        self._send_json({"ok": False, "error": error}, 400)
                        return
                    media_dir = world.config.home / "media"
                    valid_images = []
                    for item in raw_imgs[:4]:
                        if not isinstance(item, dict) or not item.get("data_b64"):
                            continue
                        b64 = str(item["data_b64"])
                        if "," in b64 and b64.startswith("data:"):
                            b64 = b64.split(",", 1)[1]
                        try:
                            raw = base64.b64decode(b64, validate=True)
                        except Exception:
                            continue
                        img_ok, canon_mime, canon_ext, _ = validate_static_image_bytes(raw)
                        if not img_ok:
                            continue
                        valid_images.append((raw, canon_mime, canon_ext))
                    # The composer retains the full draft on a rejected upload.
                    # Older clients may still request partial batch delivery.
                    if not valid_images or (data.get("require_all_images") and len(valid_images) != len(raw_imgs)):
                        error = ("Вибери до чотирьох зображень JPEG, PNG або WebP." if world.config.ui_language == "uk"
                                 else "Choose up to four valid JPEG, PNG or WebP images.")
                        self._send_json({"ok": False, "error": error}, 400)
                        return
                    for raw, canon_mime, canon_ext in valid_images:
                        fname = f"web_{uuid.uuid4().hex[:12]}{canon_ext}"
                        out_path = media_dir / fname
                        pending[out_path] = raw
                        attachments.append({"kind": "image", "mime_type": canon_mime, "path": str(out_path), "filename": fname})
                try:
                    res = world.handle_creator_input(
                        text,
                        being_id=being_id,
                        channel="web",
                        wake_async=wake_async,
                        attachments=attachments or None,
                        pending_downloads=pending or None,
                        idempotency=idem,
                        seen_keys=(f"web_sent:{str(data['sent_id'])[:80]}",) if data.get("sent_id") else (),
                    )
                except DuplicateCommand:
                    res = {"ok": True, "duplicate": True, "being_id": being_id}
                self._send_json(res, 200 if res.get("ok") else res.get("http_status", 400))
                return

            if path == "/api/model":
                model_spec = str(data.get("model") or "").strip()
                role = str(data.get("role") or "primary").strip().lower()
                being_id = data.get("being_id")
                apply_all = data.get("apply_all") is True
                if role == "primary" and not model_spec:
                    self._send_json({"ok": False, "error": "Primary model is required"}, 400)
                    return
                try:
                    res = world.set_model(
                        model_spec,
                        being_id=None if apply_all else (str(being_id) if being_id else "primary"),
                        role=role,
                        set_default=apply_all,
                    )
                    self._send_json({"ok": True, **res})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                return

            if path == "/api/wake":
                being_id = str(data.get("being_id") or "primary")
                threading.Thread(target=world.wake_being, args=(being_id, "manual"), daemon=True).start()
                self._send_json({"ok": True, "being_id": being_id, "waking": True})
                return

            if path == "/api/dream":
                being_id = str(data.get("being_id") or "primary")
                try:
                    res = world.dream_being(being_id)
                    self._send_json({"ok": True, **res})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                return

            if path == "/api/export-lora":
                being_id = str(data.get("being_id") or "primary")
                try:
                    res = world.export_lora(being_id)
                    self._send_json({"ok": True, **res})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                return

            if path == "/api/train-lora":
                being_id = str(data.get("being_id") or "primary")
                base_model = str(data.get("base_model") or "").strip()
                iters = int(data.get("iters") or 120)
                try:
                    res = world.train_lora(being_id, base_model=base_model, iters=iters)
                    self._send_json(res, 200 if res.get("ok") else 400)
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                return

            if path == "/api/computer/allow":
                try:
                    shown = data.get("request")
                    grant = world.computer.grant_access(data.get("minutes", 30), granted_by="web", shown=shown if isinstance(shown, dict) else None)
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                    return
                st = world.computer.status()
                world.publish("computer_use_updated", st)
                self._send_json({"ok": True, "grant": grant, "computer_use": st})
                return

            if path == "/api/computer/revoke":
                try:
                    if isinstance(data.get("request"), dict):  # the button "Deny" under this request
                        world.computer.deny_access(shown=data["request"])
                    else:
                        world.computer.revoke_access(keep_requests=True)  # they stand below, each with a button of its own
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                    return
                st = world.computer.status()
                world.publish("computer_use_updated", st)
                self._send_json({"ok": True, "computer_use": st})
                return

            if path == "/api/connections/agents":
                # Never turn the unauthenticated public listener into an installer.
                # A local tunnel or a trusted reverse proxy on loopback works on a remote home.
                origin = self.headers.get("Origin", "")
                host = self.headers.get("Host", "").lower()
                if (self.headers.get("X-Anima-Setup") != "1" or not ipaddress.ip_address(self.client_address[0]).is_loopback
                        or (origin and urllib.parse.urlsplit(origin).netloc.lower() != host and
                            self.headers.get("Sec-Fetch-Site") != "same-origin")):
                    self._send_json({"result": "local_only"}, 403)
                    return
                try:
                    self._send_json(self.agent_setup.handle(data))
                except SetupError as exc:
                    self._send_json({"result": str(exc)})
                except Exception:
                    self._send_json({"result": "unavailable"}, 400)
                return

            if path.startswith("/api/connections/catalog/"):
                action = path.removeprefix("/api/connections/catalog/")
                origin = self.headers.get("Origin") or f"http://127.0.0.1:{self.server.server_port}"
                try:
                    self._send_json(directory.handle(action, data, origin))
                except catalog.CatalogError as exc:
                    self._send_json({"error": str(exc)}, 400)
                except Exception:
                    # Do not expose response bodies, headers or URLs from upstream services.
                    self._send_json({"error": "registry" if action == "search" else "invalid"}, 400)
                return

            if path == "/api/connections/check":
                self._send_json({"result": connections.check(world.config, data)})
                return

            if path == "/api/pause":
                world.set_paused(bool(data.get("paused", not world.is_paused())))
                self._send_json({"ok": True, "paused": world.is_paused()})
                return

            if path == "/api/chatgpt/connect":
                try:
                    started = world.router.chatgpt.begin_oauth(open_browser=bool(data.get("open_browser", True)))
                    self._send_json({"ok": True, "url": started["url"]})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                return

            if path == "/api/chatgpt/redirect":
                accepted = world.router.chatgpt.complete_browser_redirect(data.get("url"))
                self._send_json({"accepted": accepted})
                return

            if path == "/api/chatgpt/disconnect":
                res = world.router.chatgpt.disconnect()
                cgpt = world.router.chatgpt.status()
                world.publish("settings_updated", {"chatgpt": cgpt})
                self._send_json({
                    "ok": True,
                    "revoked": bool(res.get("revoked") or res.get("signed_out")),
                    "revoke_error": str(res.get("revoke_error") or ""),
                    "chatgpt": cgpt,
                })
                return

            if path == "/api/settings":
                if "morning_briefing_time" in data:
                    clock = data["morning_briefing_time"]
                    if not isinstance(clock, str) or not re.fullmatch(r"(?:[01]?[0-9]|2[0-3]):[0-5][0-9]", clock.strip()):
                        self._send_json({"ok": False, "error": "Use a briefing time from 00:00 to 23:59."}, 400)
                        return
                if "user_timezone" in data:
                    zone = data["user_timezone"]
                    if not isinstance(zone, str) or zone.strip() and not find_zone(zone.strip()):
                        self._send_json({"ok": False, "error": f"Use a valid IANA time zone or leave it blank. {ZONES}"}, 400)
                        return
                for key, limit in _SETTING_LIMITS.items():  # cut in half, a command or path would look saved
                    given = data.get(key)
                    given = [x for x in given if str(x).strip()] if isinstance(given, list) else given.strip() if isinstance(given, str) else ""
                    if len(given) > limit:
                        self._send_json({"ok": False, "error": f"{key}: at most {limit} {'entries' if isinstance(given, list) else 'characters'}."}, 400)
                        return
                if problem := _would_do_nothing(data, world):
                    self._send_json({"ok": False, "error": problem}, 400)
                    return
                changed = False
                urls_to_clear: list[str] = []
                with world.config.locked(), world.config._file_lock():
                    world.config.refresh()
                    if connections.stale_mail(world.config, data):
                        self._send_json({"ok": False, "error": "stale_mail"}, 409)
                        return
                    if problem := connections.validate_edit(world.config, data):
                        self._send_json({"ok": False, "error": problem}, 400)
                        return
                    _cfg_snapshot = world.config.mutation_snapshot()
                    changed = connections.apply_edit(world.config, data)
                    first_calendar = not world.connectors.calendar_source_ids()
                    if data.get("ui_language") in ("en", "uk"):
                        world.config.ui_language = data["ui_language"]
                        changed = True
                    if "web_enabled" in data:
                        world.config.web_enabled = bool(data["web_enabled"])
                        changed = True
                    if "server_mode" in data:
                        world.config.server_mode = bool(data["server_mode"])
                        changed = True
                    if isinstance(data.get("cli_agents"), list):
                        world.config.cli_agents = list(dict.fromkeys(data["cli_agents"]))
                        world.config.cli_agents_full_access = [one for one in world.config.cli_agents_full_access if one in data["cli_agents"]]
                        changed = True
                    if data.get("computer_use_mode") in ("ask", "always", "off"):
                        world.config.computer_use_mode = data["computer_use_mode"]
                        changed = True
                    if data.get("computer_use_backend") in ("auto", "deskdive", "native"):
                        world.config.computer_use_backend = data["computer_use_backend"]
                        changed = True
                    if isinstance(data.get("computer_use_remote_url"), str):
                        world.config.computer_use_remote_url = data["computer_use_remote_url"].strip()
                        changed = True
                    if isinstance(data.get("computer_use_token"), str) and data["computer_use_token"].strip():
                        world.config.computer_use_token = data["computer_use_token"].strip()
                        changed = True
                    if isinstance(data.get("embedding_model"), str):
                        world.config.embedding_model = data["embedding_model"].strip()
                        changed = True
                    if isinstance(data.get("lora_base_model"), str):
                        world.config.lora_base_model = data["lora_base_model"].strip()
                        changed = True
                    if "lora_auto_monthly" in data:
                        world.config.lora_auto_monthly = bool(data["lora_auto_monthly"])
                        changed = True
                    if isinstance(data.get("search_provider"), str) and data["search_provider"].strip():
                        world.config.search_provider = data["search_provider"].strip().lower()
                        changed = True
                    if isinstance(data.get("searxng_url"), str):
                        world.config.searxng_url = data["searxng_url"].strip()
                        changed = True
                    if isinstance(data.get("tavily_api_key"), str):
                        world.config.tavily_api_key = data["tavily_api_key"].strip()
                        changed = True
                    if isinstance(data.get("groq_api_key"), str):
                        world.config.groq_api_key = data["groq_api_key"].strip()
                        changed = True
                    if isinstance(data.get("github_token"), str) and data["github_token"].strip():
                        world.config.github_token = data["github_token"].strip()
                        changed = True
                    if isinstance(data.get("typesafe_api_key"), str):
                        world.config.typesafe_api_key = data["typesafe_api_key"].strip()
                        changed = True
                    if data.get("tts_voice_mode") in ("auto", "always", "off"):
                        world.config.tts_voice_mode = data["tts_voice_mode"]
                        changed = True
                    if isinstance(data.get("tts_voice"), str) and data["tts_voice"].strip():
                        world.config.tts_voice = data["tts_voice"].strip()
                        changed = True
                    if "tts_speaking_rate" in data and data["tts_speaking_rate"] is not None:
                        try:
                            world.config.tts_speaking_rate = round(max(0.25, min(2.0, float(data["tts_speaking_rate"]))), 2)
                            changed = True
                        except (TypeError, ValueError):
                            pass
                    if isinstance(data.get("telegram_bot_token"), str):
                        world.config.telegram_bot_token = data["telegram_bot_token"].strip()
                        changed = True
                    if isinstance(data.get("telegram_chat_id"), str):
                        world.config.telegram_chat_id = data["telegram_chat_id"].strip()
                        changed = True
                    if "task_routing_enabled" in data:
                        world.config.task_routing_enabled = data["task_routing_enabled"]
                        changed = True
                    if "dream_hygiene_enabled" in data:
                        world.config.dream_hygiene_enabled = data["dream_hygiene_enabled"]
                        changed = True
                    if "life_partner_mode" in data:
                        world.config.life_partner_mode = bool(data["life_partner_mode"])
                        changed = True
                    if isinstance(data.get("user_timezone"), str):
                        world.config.user_timezone = data["user_timezone"].strip()
                        changed = True
                    if "morning_briefing_enabled" in data:
                        world.config.morning_briefing_enabled = bool(data["morning_briefing_enabled"])
                        changed = True
                    if "morning_briefing_time" in data:
                        world.config.morning_briefing_time = data["morning_briefing_time"].strip().zfill(5)
                        changed = True
                    if "life_checkin_enabled" in data:
                        world.config.life_checkin_enabled = bool(data["life_checkin_enabled"])
                        changed = True
                    if "life_checkin_min_hours" in data and data["life_checkin_min_hours"] is not None:
                        try:
                            world.config.life_checkin_min_hours = max(4.0, min(168.0, float(data["life_checkin_min_hours"])))
                            changed = True
                        except (TypeError, ValueError):
                            pass
                    if "quiet_hours_start" in data and data["quiet_hours_start"] is not None:
                        try:
                            world.config.quiet_hours_start = int(data["quiet_hours_start"]) % 24
                            changed = True
                        except (TypeError, ValueError):
                            pass
                    if "quiet_hours_end" in data and data["quiet_hours_end"] is not None:
                        try:
                            world.config.quiet_hours_end = int(data["quiet_hours_end"]) % 24
                            changed = True
                        except (TypeError, ValueError):
                            pass
                    if "connectors_enabled" in data:
                        world.config.connectors_enabled = bool(data["connectors_enabled"])
                        changed = True
                    if isinstance(data.get("calendar_ics_paths"), list):
                        world.config.calendar_ics_paths = [str(x).strip() for x in data["calendar_ics_paths"] if str(x).strip()]
                        changed = True
                    if isinstance(data.get("calendar_ics_urls"), list):
                        world.config.calendar_ics_urls = [str(x).strip() for x in data["calendar_ics_urls"] if str(x).strip()]
                        changed = True
                    if isinstance(data.get("calendar_cli_cmd"), str):
                        world.config.calendar_cli_cmd = data["calendar_cli_cmd"].strip()
                        changed = True
                    if "email_channel_enabled" in data:
                        world.config.email_channel_enabled = bool(data["email_channel_enabled"])
                        changed = True
                    if isinstance(data.get("email_imap_host"), str):
                        world.config.email_imap_host = data["email_imap_host"].strip()
                        changed = True
                    if "email_imap_port" in data and data["email_imap_port"] is not None:
                        try:
                            world.config.email_imap_port = max(1, min(65535, int(data["email_imap_port"])))
                            changed = True
                        except (TypeError, ValueError):
                            pass
                    if isinstance(data.get("email_smtp_host"), str):
                        world.config.email_smtp_host = data["email_smtp_host"].strip()
                        changed = True
                    if "email_smtp_port" in data and data["email_smtp_port"] is not None:
                        try:
                            world.config.email_smtp_port = max(1, min(65535, int(data["email_smtp_port"])))
                            changed = True
                        except (TypeError, ValueError):
                            pass
                    if isinstance(data.get("email_address"), str):
                        world.config.email_address = data["email_address"].strip()
                        changed = True
                    if isinstance(data.get("email_username"), str):
                        world.config.email_username = data["email_username"].strip()
                        changed = True
                    if isinstance(data.get("email_allowed_senders"), list):
                        world.config.email_allowed_senders = [str(x).strip() for x in data["email_allowed_senders"] if str(x).strip()]
                        changed = True
                    if isinstance(data.get("email_maildir_path"), str):
                        world.config.email_maildir_path = data["email_maildir_path"].strip()
                        changed = True
                    if "email_triage_enabled" in data:
                        world.config.email_triage_enabled = bool(data["email_triage_enabled"])
                        changed = True
                    if "federation_enabled" in data:
                        world.config.federation_enabled = bool(data["federation_enabled"])
                        changed = True
                    if isinstance(data.get("federation_instance_name"), str):
                        world.config.federation_instance_name = data["federation_instance_name"].strip()
                        changed = True
                    if isinstance(data.get("federation_token"), str) and data["federation_token"].strip():
                        world.config.federation_token = data["federation_token"].strip()
                        changed = True
                    if isinstance(data.get("federation_listen_host"), str) and data["federation_listen_host"].strip():
                        world.config.federation_listen_host = data["federation_listen_host"].strip()
                        changed = True
                    if "federation_listen_port" in data and data["federation_listen_port"] is not None:
                        try:
                            world.config.federation_listen_port = max(1, min(65535, int(data["federation_listen_port"])))
                            changed = True
                        except (TypeError, ValueError):
                            pass
                    if isinstance(data.get("api_keys"), dict):
                        for k, v in data["api_keys"].items():
                            if isinstance(v, str) and v.strip():
                                world.config.api_keys = {**world.config.api_keys, str(k).strip().lower(): v.strip()}
                                changed = True
                    if isinstance(data.get("provider_url"), dict):
                        pname = str(data["provider_url"].get("provider") or "").strip().lower()
                        purl = str(data["provider_url"].get("base_url") or "").strip()
                        if pname and purl:
                            world.config.providers[pname] = {**(world.config.providers.get(pname) or {}), "base_url": purl}
                            urls_to_clear.append(pname)
                            changed = True
                    if isinstance(data.get("provider_urls"), dict):
                        for raw_name, raw_url in data["provider_urls"].items():
                            pname = str(raw_name or "").strip().lower()
                            if not pname or not isinstance(raw_url, str):
                                continue
                            if raw_url.strip():
                                world.config.providers[pname] = {**(world.config.providers.get(pname) or {}), "base_url": raw_url.strip()}
                            else:  # emptied: back to the usual address
                                (world.config.providers.get(pname) or {}).pop("base_url", None)
                            urls_to_clear.append(pname)
                            changed = True
                    if changed:
                        try:
                            world.config.save()
                        except OSError as exc:
                            vars(world.config).update(_cfg_snapshot)
                            self._send_json({"ok": False, "error": f"Failed to persist settings: {exc}"}, 500)
                            return
                        for pname in urls_to_clear:
                            world.router.clear_resolved_url(pname)
                # The dialog posts only what was changed, but Save also means: look for the local servers again,
                # and retry a listener that could not start.
                for pname in ("splash", "unsloth", "llamacpp", "lmstudio", "ollama"):
                    world.router.clear_resolved_url(pname)
                world.follow_federation_settings(retry=True)
                if changed:
                    # Another mode ends a permission for some minutes. This asks the database, and must not be done above: a waking that holds the lock of
                    # the database waits for that of the settings, and the two would wait for each other for ever.
                    world.computer.status()
                    if {"life_partner_mode", "morning_briefing_enabled", "life_checkin_enabled",
                        "connectors_enabled", "email_triage_enabled"} & data.keys():
                        world.monitors.dismiss_disabled_prompts()
                    if {"calendar_ics_paths", "calendar_ics_urls", "calendar_cli_cmd"} & data.keys():
                        world.monitors.watch_first_calendar(first=first_calendar)
                    if telegram and telegram.enabled:
                        telegram.start()
                    world.publish("settings_updated", {"ui_language": world.config.ui_language})
                self._send_json({"ok": True, "ui_language": world.config.ui_language})
                return

            self._send_json({"error": "Not found"}, 404)

    return Handler


class _WebHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def server_close(self) -> None:
        self.RequestHandlerClass.agent_setup.close()
        super().server_close()

    def handle_error(self, request: Any, client_address: Any) -> None:
        if not isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionAbortedError, ConnectionResetError)):  # a browser that closes or reloads the page hangs up
            super().handle_error(request, client_address)


def create_server(world: World, *, host: str | None = None, port: int | None = None, telegram: TelegramBridge | None = None) -> ThreadingHTTPServer:
    bind_host = host or world.config.ui_host or "127.0.0.1"  # without a host it would be open to the whole network
    bind_port = world.config.ui_port if port is None else port
    return _WebHTTPServer((bind_host, bind_port), _make_handler(world, telegram))


def run_ui(world: World, *, host: str | None = None, port: int | None = None, open_browser: bool = True) -> None:
    world.ensure_initialized()
    tg = TelegramBridge(world)
    try:
        server = create_server(world, host=host, port=port, telegram=tg)
    except (OSError, OverflowError) as exc:  # OverflowError: there is no port 99999
        hint = ("Maybe the home is open there already, or that of another user of this computer. `--port` takes another one, or for a service "
                f"`ui_port` in {world.config.config_path}." if getattr(exc, "errno", 0) == errno.EADDRINUSE
                else "`--host` takes an IPv4 address of this computer, and `--port` a number from 1024 to 65535.")
        raise SystemExit(f"The page cannot use {host or world.config.ui_host}, port {world.config.ui_port if port is None else port}: "
                         f"{str(getattr(exc, 'strerror', '') or exc).rstrip('.')}. {hint}") from None
    try:
        world.start_background()
    except HomeInUse as exc:
        server.server_close()
        raise SystemExit(f"{exc} Maybe it runs as a service with `anima run`, which has no page. Then stop the service, and "
                         "start `anima ui --no-browser` in its place: it does the same, and has one.") from None
    tg.start()
    addr, actual_port = server.server_address
    url = f"http://{addr}:{actual_port}"
    print(f"Anima home is alive at {url}")
    if not ipaddress.ip_address(addr).is_loopback:
        print("Everybody who reaches this address can read and decide everything: the page has no password.")
    print(f"Home directory: {world.config.home}")
    print("Press Ctrl+C to put everyone safely to sleep and stop.")
    if open_browser:
        import webbrowser
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Anima safely...")
    finally:
        tg.stop()
        server.shutdown()
        server.server_close()
        world.close()
