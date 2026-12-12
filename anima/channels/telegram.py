"""Clean pure-stdlib Telegram Bot API channel (long-polling + delivery)."""

from __future__ import annotations

import json
import logging
import ssl
import threading
import urllib.error
import urllib.request
from typing import Any

from ..core.world import World

log = logging.getLogger("anima.telegram")


class TelegramBridge:
    """Two-way Telegram bridge for Anima.

    Supports normal messages, `@BeingName message` routing, and slash commands
    (`/model`, `/status`, `/pause`, `/resume`, `/dream`).
    """

    def __init__(self, world: World, *, api_base: str = "https://api.telegram.org") -> None:
        self.world = world
        self.api_base = api_base.rstrip("/")
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.world.config.get_telegram_token())

    def _call(self, method: str, payload: dict[str, Any] | None = None, timeout: float = 35.0) -> dict[str, Any]:
        token = self.world.config.get_telegram_token()
        if not token:
            raise RuntimeError("Telegram bot token is not configured")
        url = f"{self.api_base}/bot{token}/{method}"
        body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        handlers: list[Any] = []
        if "127.0.0.1" in url or "localhost" in url:
            handlers.append(urllib.request.ProxyHandler({}))
        if url.startswith("https://"):
            handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
        opener = urllib.request.build_opener(*handlers)
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    def send_voice(self, chat_id: str, ogg_bytes: bytes, *, filename: str = "voice.ogg") -> dict[str, Any]:
        """Upload an OGG_OPUS voice note via Telegram `sendVoice` (pure stdlib multipart/form-data)."""
        token = self.world.config.get_telegram_token()
        if not token:
            raise RuntimeError("Telegram bot token is not configured")
        boundary = f"----AnimaBoundary{id(ogg_bytes):x}"
        parts = [
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{chat_id}\r\n".encode("utf-8"),
            (
                f"--{boundary}\r\n"
                f"Content-Disposition: form-data; name=\"voice\"; filename=\"{filename}\"\r\n"
                f"Content-Type: audio/ogg\r\n\r\n"
            ).encode("utf-8") + ogg_bytes + b"\r\n",
            f"--{boundary}--\r\n".encode("utf-8"),
        ]
        body = b"".join(parts)
        url = f"{self.api_base}/bot{token}/sendVoice"
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        handlers: list[Any] = []
        if "127.0.0.1" in url or "localhost" in url:
            handlers.append(urllib.request.ProxyHandler({}))
        if url.startswith("https://"):
            handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
        opener = urllib.request.build_opener(*handlers)
        with opener.open(req, timeout=30.0) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    def verify_bot(self) -> dict[str, Any]:
        return self._call("getMe", timeout=10.0)

    def send_text(self, chat_id: str, text: str) -> None:
        # Telegram limit is 4096 chars per message
        for i in range(0, len(text), 4000):
            self._call("sendMessage", {"chat_id": chat_id, "text": text[i:i + 4000]}, timeout=15.0)

    def deliver_pending(self) -> int:
        chat_id = str(self.world.config.telegram_chat_id or "").strip()
        if not self.enabled or not chat_id:
            return 0
        rows = self.world.store.query(
            "SELECT m.id, m.sender_id, m.content, b.name AS sender_name, b.identity AS sender_identity "
            "FROM messages m LEFT JOIN beings b ON b.id = m.sender_id "
            "WHERE m.sender_type = 'being' AND m.recipient_type = 'creator' AND m.delivered_telegram = 0 "
            "ORDER BY m.id ASC LIMIT 10"
        )
        sent = 0
        for row in rows:
            prefix = f"[{row['sender_name'] or row['sender_id']}]\n" if row["sender_id"] != "primary" else ""
            try:
                self.send_text(chat_id, prefix + row["content"])
                if self.world.config.tts_telegram_voice and self.world.config.get_google_tts_keys():
                    try:
                        being_voice = None
                        if row.get("sender_identity"):
                            being_voice = json.loads(row["sender_identity"]).get("tts_voice")
                        synthesized = self.world.tts.synthesize(
                            row["content"],
                            voice_name=being_voice,
                            audio_encoding="OGG_OPUS",
                            cache_id=f"msg_{row['id']}",
                        )
                        self.send_voice(chat_id, synthesized["audio"], filename=f"anima_{row['id']}.ogg")
                    except Exception as vexc:
                        log.warning("Telegram voice synthesis skipped for #%s: %s", row["id"], vexc)
                with self.world.store.tx() as c:
                    c.execute("UPDATE messages SET delivered_telegram = 1 WHERE id = ?", (row["id"],))
                sent += 1
            except Exception as exc:
                log.warning("Telegram delivery failed for message #%s: %s", row["id"], exc)
                break
        return sent

    def poll_once(self) -> int:
        if not self.enabled:
            return 0
        offset = int(self.world.store.kv_get("telegram_offset", 0) or 0)
        data = self._call("getUpdates", {"offset": offset, "timeout": 10}, timeout=20.0)
        updates = data.get("result") or []
        handled = 0
        allowed_chat = str(self.world.config.telegram_chat_id or "").strip()

        for upd in updates:
            uid = int(upd.get("update_id") or 0)
            if uid >= offset:
                offset = uid + 1
                self.world.store.kv_set("telegram_offset", offset)
            msg = upd.get("message") or {}
            text = str(msg.get("text") or "").strip()
            chat_id = str((msg.get("chat") or {}).get("id") or "")
            if not text or not chat_id:
                continue
            # Auto-pair first chat if chat_id is not set yet
            if not allowed_chat:
                self.world.config.telegram_chat_id = chat_id
                self.world.config.save()
                allowed_chat = chat_id
                self.send_text(chat_id, "Paired with Anima home.")
            elif chat_id != allowed_chat:
                continue

            being_id = "primary"
            if text.startswith("@"):
                parts = text[1:].split(None, 1)
                if len(parts) == 2:
                    found = self.world.get_being(parts[0])
                    if found:
                        being_id = found["id"]
                        text = parts[1].strip()

            res = self.world.handle_creator_input(text, being_id=being_id, channel="telegram", wake_async=True)
            if res.get("reply"):
                self.send_text(chat_id, res["reply"])
            handled += 1
        return handled

    def start(self) -> None:
        if not self.enabled or (self._thread and self._thread.is_alive()):
            return
        self._stop.clear()

        def _loop() -> None:
            while not self._stop.is_set():
                try:
                    self.deliver_pending()
                    self.poll_once()
                except Exception as exc:
                    log.debug("Telegram poll error: %s", exc)
                    self._stop.wait(4.0)
                else:
                    self._stop.wait(1.0)

        self._thread = threading.Thread(target=_loop, name="anima-telegram", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)
