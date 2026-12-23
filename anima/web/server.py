"""Lightweight ThreadingHTTPServer REST API + SSE live stream + static Web UI."""

from __future__ import annotations

import base64
import json
import mimetypes
import queue
import threading
import urllib.parse
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ..channels.telegram import TelegramBridge
from ..core.being import BeingRoom
from ..core.world import World

STATIC_DIR = Path(__file__).with_name("static")
CSP = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; media-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'"


def _make_handler(world: World, telegram: TelegramBridge | None):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_headers(self, status: int, content_type: str, length: int | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            if length is not None:
                self.send_header("Content-Length", str(length))
            self.end_headers()

        def _send_json(self, data: Any, status: int = 200) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self._send_headers(status, "application/json; charset=utf-8", len(body))
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 15_000_000:
                return {}
            raw = self.rfile.read(length)
            try:
                val = json.loads(raw.decode("utf-8", errors="replace"))
                return val if isinstance(val, dict) else {}
            except json.JSONDecodeError:
                return {}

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

            if path == "/" or path == "/index.html":
                self._serve_static("index.html")
                return
            if path in ("/style.css", "/app.js"):
                self._serve_static(path.lstrip("/"))
                return

            if path == "/api/state":
                beings = world.list_beings()
                self._send_json({
                    "home": str(world.config.home),
                    "paused": world.is_paused(),
                    "ui_language": world.config.ui_language,
                    "default_model": world.config.default_model,
                    "background_model": world.config.background_model,
                    "fallback_model": world.config.fallback_model,
                    "web_enabled": world.config.web_enabled,
                    "server_mode": world.config.server_mode,
                    "computer_use_mode": world.config.computer_use_mode,
                    "computer_use_backend": world.config.computer_use_backend,
                    "computer_use_remote_url": world.config.computer_use_remote_url,
                    "computer_use": world.computer.status(),
                    "embedding_model": world.config.embedding_model,
                    "lora_base_model": world.config.lora_base_model,
                    "lora_auto_monthly": world.config.lora_auto_monthly,
                    "jev_configured": bool(world.config.get_typesafe_key()),
                    "tts": world.tts.status(),
                    "chatgpt": world.router.chatgpt.status(),
                    "telegram_configured": bool(world.config.get_telegram_token()),
                    "telegram_chat_id": world.config.telegram_chat_id,
                    "provider_urls": {
                        pname: str(world.config.provider_settings(pname).get("base_url") or "")
                        for pname in ("splash", "unsloth")
                    },
                    "beings": beings,
                    "animals": world.animals.list_animals(),
                })
                return

            if path.startswith("/api/media/"):
                fname = Path(urllib.parse.unquote(path[len("/api/media/"):])).name
                media_root = (world.config.home / "media").resolve()
                target = (media_root / fname).resolve()
                if not fname or media_root not in target.parents or not target.exists() or not target.is_file():
                    self._send_json({"error": "Media not found"}, 404)
                    return
                ctype, _ = mimetypes.guess_type(str(target))
                body = target.read_bytes()
                self._send_headers(200, ctype or "application/octet-stream", len(body))
                self.wfile.write(body)
                return

            if path == "/api/models":
                self._send_json(world.router.catalog())
                return

            if path == "/api/chatgpt/status":
                self._send_json(world.router.chatgpt.status())
                return

            if path.startswith("/api/tts/"):
                mid_str = path[len("/api/tts/"):].strip("/")
                if not mid_str.isdigit():
                    self._send_json({"error": "Invalid message ID"}, 400)
                    return
                row = world.store.query_one(
                    "SELECT m.id, m.content, b.identity AS sender_identity "
                    "FROM messages m LEFT JOIN beings b ON b.id = m.sender_id WHERE m.id = ?",
                    (int(mid_str),),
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
                if len(parts) == 4 and parts[3] == "room":
                    bid = urllib.parse.unquote(parts[2])
                    rel_file = (qs.get("path") or [""])[0]
                    room = BeingRoom(world.config.rooms_dir, bid)
                    try:
                        if rel_file:
                            self._send_json({"path": rel_file, "content": room.read_file(rel_file)})
                        else:
                            self._send_json({"files": room.list_files()})
                    except Exception as exc:
                        self._send_json({"error": str(exc)}, 400)
                    return

            if path == "/api/events":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                q = world.subscribe()
                try:
                    self.wfile.write(b": connected\n\n")
                    self.wfile.flush()
                    while True:
                        try:
                            evt = q.get(timeout=15.0)
                            chunk = f"event: {evt['type']}\ndata: {json.dumps(evt, ensure_ascii=False)}\n\n".encode("utf-8")
                            self.wfile.write(chunk)
                            self.wfile.flush()
                        except queue.Empty:
                            self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    world.unsubscribe(q)
                return

            self._send_json({"error": "Not found"}, 404)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            data = self._read_json()

            if path == "/api/message":
                text = str(data.get("text") or "")
                being_id = str(data.get("being_id") or "primary")
                wake_async = bool(data.get("async", True))
                attachments: list[dict[str, Any]] = []
                raw_imgs = data.get("images")
                if isinstance(raw_imgs, list) and raw_imgs:
                    media_dir = world.config.home / "media"
                    media_dir.mkdir(parents=True, exist_ok=True)
                    for item in raw_imgs[:4]:
                        if not isinstance(item, dict) or not item.get("data_b64"):
                            continue
                        b64 = str(item["data_b64"])
                        if "," in b64 and b64.startswith("data:"):
                            b64 = b64.split(",", 1)[1]
                        mime = str(item.get("mime_type") or "image/jpeg")
                        ext = ".png" if "png" in mime else (".webp" if "webp" in mime else ".jpg")
                        try:
                            raw = base64.b64decode(b64)
                        except Exception:
                            continue
                        if not raw or len(raw) > 8_000_000:
                            continue
                        fname = f"web_{uuid.uuid4().hex[:12]}{ext}"
                        out_path = media_dir / fname
                        out_path.write_bytes(raw)
                        attachments.append({"kind": "image", "mime_type": mime, "path": str(out_path), "filename": fname})
                res = world.handle_creator_input(
                    text,
                    being_id=being_id,
                    channel="web",
                    wake_async=wake_async,
                    attachments=attachments or None,
                )
                self._send_json(res, 200 if res.get("ok") else 400)
                return

            if path == "/api/model":
                model_spec = str(data.get("model") or "").strip()
                role = str(data.get("role") or "primary").strip().lower()
                being_id = data.get("being_id")
                apply_all = bool(data.get("apply_all", False))
                if role == "primary" and not model_spec:
                    self._send_json({"ok": False, "error": "Primary model is required"}, 400)
                    return
                try:
                    res = world.set_model(
                        model_spec,
                        being_id=None if apply_all else (str(being_id) if being_id else "primary"),
                        role=role,
                        set_default=True,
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
                mins = int(data.get("minutes") or 30)
                grant = world.computer.grant_access(mins, granted_by="web")
                st = world.computer.status()
                world.publish("computer_use_updated", st)
                self._send_json({"ok": True, "grant": grant, "computer_use": st})
                return

            if path == "/api/computer/revoke":
                world.computer.revoke_access()
                st = world.computer.status()
                world.publish("computer_use_updated", st)
                self._send_json({"ok": True, "computer_use": st})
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

            if path == "/api/chatgpt/disconnect":
                res = world.router.chatgpt.disconnect()
                cgpt = world.router.chatgpt.status()
                world.publish("settings_updated", {"chatgpt": cgpt})
                self._send_json({
                    "ok": True,
                    "revoked": bool(res.get("revoked")),
                    "revoke_error": str(res.get("revoke_error") or ""),
                    "chatgpt": cgpt,
                })
                return

            if path == "/api/settings":
                import copy
                changed = False
                urls_to_clear: list[str] = []
                with world.config.locked():
                    _cfg_snapshot = copy.deepcopy(world.config.to_dict())
                    if data.get("ui_language") in ("en", "uk"):
                        world.config.ui_language = data["ui_language"]
                        changed = True
                    if "web_enabled" in data:
                        world.config.web_enabled = bool(data["web_enabled"])
                        changed = True
                    if "server_mode" in data:
                        world.config.server_mode = bool(data["server_mode"])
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
                    if isinstance(data.get("api_keys"), dict):
                        for k, v in data["api_keys"].items():
                            if isinstance(v, str) and v.strip():
                                world.config.api_keys[str(k).strip().lower()] = v.strip()
                                changed = True
                    if isinstance(data.get("provider_url"), dict):
                        pname = str(data["provider_url"].get("provider") or "").strip().lower()
                        purl = str(data["provider_url"].get("base_url") or "").strip()
                        if pname and purl:
                            world.config.providers.setdefault(pname, {})["base_url"] = purl
                            urls_to_clear.append(pname)
                            changed = True
                    if isinstance(data.get("provider_urls"), dict):
                        for raw_name, raw_url in data["provider_urls"].items():
                            pname = str(raw_name or "").strip().lower()
                            purl = str(raw_url or "").strip() if isinstance(raw_url, str) else ""
                            if pname and purl:
                                world.config.providers.setdefault(pname, {})["base_url"] = purl
                                urls_to_clear.append(pname)
                                changed = True
                    if changed:
                        try:
                            world.config.save()
                        except OSError as exc:
                            for key, val in _cfg_snapshot.items():
                                setattr(world.config, key, val)
                            self._send_json({"ok": False, "error": f"Failed to persist settings: {exc}"}, 500)
                            return
                        for pname in urls_to_clear:
                            world.router._resolved_urls.pop(pname, None)
                if changed:
                    if telegram and telegram.enabled:
                        telegram.start()
                    world.publish("settings_updated", {"ui_language": world.config.ui_language})
                self._send_json({"ok": True, "ui_language": world.config.ui_language})
                return

            self._send_json({"error": "Not found"}, 404)

    return Handler


def create_server(world: World, *, host: str | None = None, port: int | None = None, telegram: TelegramBridge | None = None) -> ThreadingHTTPServer:
    bind_host = host or world.config.ui_host
    bind_port = world.config.ui_port if port is None else port
    return ThreadingHTTPServer((bind_host, bind_port), _make_handler(world, telegram))


def run_ui(world: World, *, host: str | None = None, port: int | None = None, open_browser: bool = True) -> None:
    world.ensure_initialized()
    world.start_background()
    tg = TelegramBridge(world)
    if tg.enabled:
        tg.start()
    server = create_server(world, host=host, port=port, telegram=tg)
    addr, actual_port = server.server_address
    url = f"http://{addr}:{actual_port}"
    print(f"Anima home is alive at {url}")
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
