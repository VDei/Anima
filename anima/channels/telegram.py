"""Clean pure-stdlib Telegram Bot API channel (long-polling, voice STT/TTS, vision, reactions).

Hardened against:
- API key / bot-token leakage via HTTP redirects (strict _NoRedirectHandler)
- Outbound queue wedging on permanent per-message errors (falls back voice->text, skips after 3 permanent 4xx)
- Lost or duplicate incoming messages (atomic message insert + telegram_offset advance + update_id dedup, one offset per bot)
- Inbound queue wedging on a bad update (retries transient errors, then gives up on it and tells the creator)
- Auto-pairing race conditions & group-chat hijacking (serialized via Config.locked(), private chats only)
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import sqlite3
import ssl
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextvars import ContextVar, copy_context
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Any

from ..config import PROVIDER_PRESETS
from ..core.being import BeingRoom, one_apostrophe, one_key
from ..core.charter import written_earlier
from ..core.habits import cut_short
from ..core.world import HOME_COMMANDS, ApprovalBusy, World, command_in, is_creator_command
from ..tools.connectors import wrap_untrusted_external
from ..tools.documents import (
    MAX_DOC_BYTES,
    extract_document_text,
    find_pdf_visual_pages,
    guess_mime_type,
    render_pdf_pages,
    resolve_safe_room_attachment,
    sanitize_filename,
    storage_basename,
    media_transfer_type,
    validate_static_image_bytes,
    wrap_untrusted_document,
    same_download,
    with_ending,
    save_download,
    inspect_download,
)
from ..tools.web import redact_all_secrets
from ..tts import TTSError, leaves_something_out

log = logging.getLogger("anima.telegram")

GROQ_STT_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GEMINI_STT_URL = "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"
OPENAI_STT_URL = "https://api.openai.com/v1/audio/transcriptions"
_MAX_PERMANENT_DELIVERY_FAILURES = 3
_MAX_UPDATE_ATTEMPTS = 3
REST_WITHIN = 1.5  # seconds. The app sends an album, a long text, or a comment and what is forwarded with it as several messages right behind each other
OUT_OF_REACH_AFTER = 600.0  # seconds without an answer of Telegram. A shorter interruption is no news
_ATTACHMENTS = {"photo": "photo", "voice": "voice message", "animation": "GIF", "document": "file"}
_UNSEEN_KINDS = {"video": "a video", "video_note": "a round video", "audio": "an audio file", "story": "a story", "poll": "a poll", "dice": "a dice",
                 "rich_message": "a message without words", "paid_media": "paid media", "game": "a game", "widget": "a widget", "invoice": "an invoice",
                 "giveaway": "a giveaway", "gift": "a gift", "unique_gift": "a gift"}
MAX_INCOMING_AUDIO_BYTES = 20 * 1024 * 1024  # Telegram Bot API getFile download limit (20 MB)
MAX_THUMB_BYTES = 1 * 1024 * 1024
_STATIC_IMAGE_MIMES = frozenset({"image/jpeg", "image/jpg", "image/png", "image/webp"})
# The end of a name behind the @, with the comma after it. What is joined to a name belongs to it: @Nora's, @nora.k and @Nora-Lee are not Nora.
_NAME_ENDS_RE = re.compile(r"(?!['.@-]*\w)(?:[,.:;!?\u2026\u2013\u2014-]+(?=[\s\w/]))?\s*")


class _CommandReplay(Exception):
    """The command is already committed or belongs to an ambiguous legacy batch."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so bot tokens and STT API keys can never leak to another host."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"Blocked HTTP {code} redirect to protect Telegram/STT credentials",
            headers,
            fp,
        )


def _secure_opener(url: str) -> urllib.request.OpenerDirector:
    handlers: list[Any] = [_NoRedirectHandler()]
    if "127.0.0.1" in url or "localhost" in url:
        handlers.append(urllib.request.ProxyHandler({}))
    if url.startswith("https://"):
        handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    return urllib.request.build_opener(*handlers)


def _is_permanent(exc: Exception) -> bool:
    """True if handling the same update again is bound to fail the same way."""
    if isinstance(exc, urllib.error.HTTPError):
        return 400 <= exc.code < 500 and exc.code not in (408, 429)
    if isinstance(exc, json.JSONDecodeError):
        return False  # a garbled answer from Telegram, not a malformed update
    return isinstance(exc, (ValueError, LookupError, TypeError, AttributeError))


class _PairingChanged(RuntimeError):
    """Stop processing a batch without acknowledging another bot's update."""


def _rich_text(part: Any) -> str:
    """The words of a formatted text, which Telegram sends as a tree (Bot API 10.1)."""
    if isinstance(part, list):
        return "".join(map(_rich_text, part))
    if not isinstance(part, dict):
        return part if isinstance(part, str) else ""
    words = _rich_text(part.get("text")) or str(part.get("expression") or part.get("alternative_text") or (part.get("button") or {}).get("text") or "")
    url = str(part.get("url") or "")
    return f"{words} ({url})" if url and url.rstrip("/") != words.rstrip("/") else words


def _rich_lines(blocks: Any) -> list[str]:
    """The lines of a message with lists, headings, tables or quotes. It has no `text`."""
    lines: list[str] = []
    for block in blocks or ():
        lines += [_rich_text(block.get("summary")), _rich_text(block)]
        for item in block.get("items") or ():
            first, *more = _rich_lines(item.get("blocks")) or [""]
            box = f"[{'x' if item.get('is_checked') else ' '}] " if item.get("has_checkbox") else ""
            lines += [f"{item.get('label') or '•'} {box}{first}", *(f"  {line}" for line in more)]
        quoted = "> " if "quote" in str(block.get("type")) else ""
        lines += [quoted + line for line in _rich_lines(block.get("blocks"))]
        lines += [" | ".join(_rich_text(cell) for cell in row) for row in block.get("cells") or ()]
        if block.get("type") in ("photo", "video", "animation", "audio", "document", "voice_note", "map"):
            lines.append(f"[{block['type'].replace('_', ' ')}, not shown to you]")
        lines += [_rich_text(block.get("caption")), _rich_text((block.get("caption") or {}).get("credit") if isinstance(block.get("caption"), dict) else ""),
                  _rich_text(block.get("credit")), *(_rich_text(button) for button in block.get("buttons") or ())]
    return [line for line in lines if line.strip()]


def _message_parts(text: str) -> list[str]:
    """Telegram takes 4096 characters at once and counts most emoji as two."""
    parts, start, room = [], 0, 4000
    for at, char in enumerate(text):
        size = 1 + (char > "\uffff")
        if size > room:  # not inside a word or a link, if there is a better place in the second half
            cut = next((place + 1 for end in "\n " if (place := text.rfind(end, start + 2000, at)) >= 0), at)
            parts.append(text[start:cut])
            start, room = cut, 4000 - sum(1 + (one > "\uffff") for one in text[cut:at])
        room -= size
    return [part for part in (*parts, text[start:]) if part.strip()]


def wrong_setting(token: str, chat_id: str) -> str:
    """Why the bot can never work with these. An empty one is not set yet."""
    if token and not re.fullmatch(r"\d+:[\w-]+", token, re.ASCII):
        return "The token is not that of a Telegram bot. BotFather gives one like 123456:ABC-def, without a blank."
    if chat_id and not re.fullmatch(r"-?\d+", chat_id, re.ASCII):
        return "The chat ID is a number, like 123456789, and not a name. Leave it empty, and whoever writes to the bot first is taken for you."
    return ""


class TelegramBridge:
    """Two-way Telegram bridge for Anima.

    Supports messages, voice notes (Groq Whisper / mlx_whisper / faster-whisper / Gemini / OpenAI STT
    and multi-part Chirp 3 HD OGG_OPUS TTS), photos, reactions in the paired private chat,
    `@BeingName` routing, and slash commands (`/model`, `/voice`, `/status`, `/pause`, `/resume`, `/dream`).
    """

    def __init__(
        self,
        world: World,
        *,
        api_base: str = "https://api.telegram.org",
        groq_stt_url: str = GROQ_STT_URL,
        gemini_stt_url: str = GEMINI_STT_URL,
        openai_stt_url: str = OPENAI_STT_URL,
    ) -> None:
        self.world = world
        self.api_base = api_base.rstrip("/")
        self.groq_stt_url = groq_stt_url
        self.gemini_stt_url = gemini_stt_url
        self.openai_stt_url = openai_stt_url
        self._stop = threading.Event()
        self._approval_cursor = 0
        self._destination: ContextVar[str | None] = ContextVar("telegram_destination", default=None)
        # All parts of one delivery (text, voice and files) have the same owner.
        # Service notifications have no conversational owner, and their words are not kept.
        self._sender: ContextVar[str | None] = ContextVar("telegram_sender", default="primary")
        self._thread: threading.Thread | None = None
        self._last_stt_reason = "not_configured"
        self._refusal = ""
        self._last_poll = "", ""  # with which token, and why Telegram has handed out no messages
        self._told_problems: set[tuple[str, str]] = set()
        self._refused_album = ""
        self._strangers: tuple[str, dict[str, str]] = "", {}  # who has written from another chat than this one
        self._heard = ""  # the chat of the creator, once he has written from it
        self._unsaved: dict[tuple[str | None, str], Any] = {}  # what Telegram has taken, as long as the database cannot save that
        self._unsaved_context: dict[str, Any] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.world.config.get_telegram_token())

    @property
    def problem(self) -> str:
        """Why Telegram hands out no messages. What it has said about a token that was corrected since does not count."""
        token, problem = self._last_poll
        return problem if token == self.world.config.get_telegram_token() else ""

    @property
    def stranger(self) -> str:
        """The chats from which somebody has written to the bot, as long as nobody has from the one that is set. With a wrong digit there, the bot is silent
        to him. Everybody can find a bot, so he must see which of them is his."""
        current = str(self.world.config.telegram_chat_id or "").strip()
        others = [f"{chat} ({name})" for chat, name in self._strangers[1].items() if not chat.startswith("-")]
        if not others or current != self._strangers[0] or current == self._heard or self.world.store.query_one(
                "SELECT 1 FROM messages WHERE sender_type = 'creator' AND channel LIKE 'telegram%' LIMIT 1"):
            return ""
        return ", ".join(others[-5:])

    def _current_token(self) -> str:
        # Recheck the pairing per request, including multipart uploads and
        # chunks after a slow send. Never hold a config lock across network I/O.
        cfg = self.world.config
        with cfg.locked():
            cfg.refresh()
            token = cfg.get_telegram_token()
            expected = self._destination.get()
            current = f"{token.rpartition(':')[0]}:{str(cfg.telegram_chat_id or '').strip()}"
            if expected and (not token or current != expected):
                raise _PairingChanged("Telegram destination changed during delivery")
            return token

    def _delivery_current(self) -> bool:
        self._current_token()  # raises _PairingChanged to stop this batch without advancing its offset
        return True

    def _call(self, method: str, payload: dict[str, Any] | None = None, timeout: float = 35.0) -> dict[str, Any]:
        token = self._current_token()
        if not token:
            raise RuntimeError("Telegram bot token is not configured")
        url = f"{self.api_base}/bot{token}/{method}"
        body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        with _secure_opener(url).open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    def _send_multipart_media(
        self,
        method: str,
        field_name: str,
        chat_id: str,
        raw_bytes: bytes,
        *,
        filename: str,
        mime_type: str,
        caption: str = "",
    ) -> dict[str, Any]:
        token = self._current_token()
        if not token:
            raise RuntimeError("Telegram bot token is not configured")
        safe_fn = sanitize_filename(filename).replace('"', "_").replace("\r", "").replace("\n", "")
        safe_mime = media_transfer_type(safe_fn, mime_type)
        boundary = f"----AnimaMedia{id(raw_bytes):x}"
        parts = [
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{chat_id}\r\n".encode("utf-8"),
        ]
        if caption:
            parts.append(
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n{caption[:1024]}\r\n".encode("utf-8")
            )
        parts.append(
            (
                f"--{boundary}\r\n"
                f"Content-Disposition: form-data; name=\"{field_name}\"; filename=\"{safe_fn}\"\r\n"
                f"Content-Type: {safe_mime}\r\n\r\n"
            ).encode("utf-8") + raw_bytes + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(parts)
        url = f"{self.api_base}/bot{token}/{method}"
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        with _secure_opener(url).open(req, timeout=60.0 + len(body) / 100_000) as resp:  # 100 kB per second at least
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        self._remember_sent(chat_id, data, caption or f"(file: {safe_fn})", token.rpartition(":")[0])
        return data

    def send_document(
        self,
        chat_id: str,
        file_bytes: bytes,
        *,
        filename: str,
        mime_type: str = "application/octet-stream",
        caption: str = "",
    ) -> dict[str, Any]:
        """Upload any allowed room file via Telegram `sendDocument` (pure stdlib multipart)."""
        return self._send_multipart_media(
            "sendDocument", "document", chat_id, file_bytes, filename=filename, mime_type=mime_type, caption=caption
        )

    def send_photo(
        self,
        chat_id: str,
        img_bytes: bytes,
        *,
        filename: str = "image.jpg",
        mime_type: str = "image/jpeg",
        caption: str = "",
    ) -> dict[str, Any]:
        """Upload a validated static image via Telegram `sendPhoto` (pure stdlib multipart)."""
        return self._send_multipart_media(
            "sendPhoto", "photo", chat_id, img_bytes, filename=filename, mime_type=mime_type, caption=caption
        )

    def send_voice(self, chat_id: str, ogg_bytes: bytes, *, filename: str = "voice.ogg", caption: str = "", words: str = "") -> dict[str, Any]:
        """Upload an OGG_OPUS voice note via Telegram `sendVoice` (pure stdlib multipart/form-data). `words` are what she reads if he replies to it."""
        token = self._current_token()
        if not token:
            raise RuntimeError("Telegram bot token is not configured")
        filename = sanitize_filename(filename)
        if not filename.lower().endswith((".ogg", ".opus")):
            filename = "voice.ogg"
        boundary = f"----AnimaBoundary{id(ogg_bytes):x}"
        parts = [
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{chat_id}\r\n".encode("utf-8"),
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n{caption}\r\n".encode("utf-8") if caption else b"",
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
        with _secure_opener(url).open(req, timeout=30.0) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        self._remember_sent(chat_id, data, f"(voice message) {words[:1600]}".strip(), token.rpartition(":")[0])
        return data

    def verify_bot(self) -> dict[str, Any]:
        return self._call("getMe", timeout=10.0)

    def send_text(self, chat_id: str, text: str) -> int:
        """Returns the number of the last message. Those of the creator count on from it."""
        data: dict[str, Any] = {}
        for chunk in _message_parts(text):
            bot_id = self._current_token().rpartition(":")[0]
            data = self._call("sendMessage", {"chat_id": chat_id, "text": chunk}, timeout=15.0)
            self._remember_sent(chat_id, data, chunk, bot_id)
        return (data.get("result") or {}).get("message_id") or 0

    def _sent_key(self, chat_id: str, message_id: int, bot_id: str | None = None) -> str:
        if bot_id is None:
            bot_id = self.world.config.get_telegram_token().rpartition(":")[0]
        return f"{bot_id}:{chat_id}:{message_id}"

    def _remember_sent(self, chat_id: str, data: dict[str, Any], text: str, bot_id: str | None = None) -> None:
        message_id = (data.get("result") or {}).get("message_id")
        if not isinstance(message_id, int) or message_id <= 0:
            return
        sender = self._sender.get()
        self._unsaved_context[self._sent_key(chat_id, message_id, bot_id)] = {"sender": sender, "text": text if sender else ""}
        news = dict(self._unsaved_context)
        try:
            self.world.store.note_telegram_letters("sent", news)
            for key in news:
                self._unsaved_context.pop(key, None)
        except sqlite3.Error as exc:  # the message has arrived all the same, and only a reply to it needs this
            log.warning("Telegram message %s could not be noted yet: %s", message_id, exc)

    def _note(self, key: str, value: Any) -> bool:
        """Save what Telegram has taken. While the disk is full or the database locked only the bridge knows it, or it would be sent again and again."""
        place = self._destination.get(), key
        try:
            self.world.store.kv_set(key, value)
            self._unsaved.pop(place, None)
            return True
        except sqlite3.Error as exc:
            if place not in self._unsaved:  # it is tried again all the time
                log.warning("What Telegram has taken could not be saved yet: %s", exc)
            self._unsaved[place] = value
            return False

    def _noted(self, key: str, default: Any = None) -> Any:
        place = self._destination.get(), key
        return self._unsaved[place] if place in self._unsaved else self.world.store.kv_get(key, default)

    def _send_notice(self, chat_id: str, text: str, sender: str | None = None) -> int:
        token = self._sender.set(sender)
        try:
            return self.send_text(chat_id, text)
        finally:
            self._sender.reset(token)

    def _refuse(self, uid: int, chat_id: str, why: str) -> None:
        """He has to know that a message has reached nobody. If Telegram does not take the answer at this moment, the message waits there for the next attempt."""
        self._send_notice(chat_id, why)
        self._advance_offset(uid + 1)

    @staticmethod
    def _quote(text: Any) -> str:
        if not isinstance(text, str) or not text.strip():
            return "(original message has no text or caption)"
        text = text.strip()
        text = text[:1600] + ("…" if len(text) > 1600 else "")
        if "[Forwarded. Written by " in text[:200]:  # in quotation marks alone the words of a stranger became his own wherever his letter is cut
            return wrap_untrusted_external("telegram:forwarded", text)
        return json.dumps(text, ensure_ascii=False)

    def _reply_target(self, chat_id: str, message_id: int, *, include_creator: bool = False) -> tuple[str | None, str]:
        key = self._sent_key(chat_id, message_id)
        entry = self._unsaved_context.get(key) or self.world.store.telegram_letter("sent", key)
        if entry is None and include_creator:
            entry = self.world.store.telegram_letter("inbound", key)
        if isinstance(entry, dict):
            sender = entry.get("sender")
            if sender and self.world.store.query_one("SELECT id FROM beings WHERE id=?", (sender,)):
                return sender, entry["text"]
            return (None if sender else ""), ""  # "" is the home itself
        # Older caches only contained strings, and also what the home itself had sent. Only the words of a letter lead to a resident.
        old = re.fullmatch(r"(\[[^\]\n]*\]\n)?(.+?)…?", str(self.world.store.kv_get("telegram_sent_context", {}).get(f"{chat_id}:{message_id}") or "").strip(), re.S)
        writers = [row["id"] for row in self.world.store.query(
            "SELECT DISTINCT b.id, b.name FROM messages m JOIN beings b ON b.id = m.sender_id WHERE m.sender_type='being' AND m.recipient_type='creator' "
            "AND (b.id != 'primary') = ? AND instr(m.content, ?) > 0", (bool(old[1]), old[2]))
            if not old[1] or old[1][1:-2] in (row["id"], row["name"], *(json.loads(past["identity_snapshot"]).get("name") for past in self.world.store.query(
                "SELECT identity_snapshot FROM identity_history WHERE being_id = ?", (row["id"],))))] if old else []
        if len(writers) == 1:  # otherwise it is not clear who has written it
            return writers[0], old[2]
        return (None if self._has_company() else "primary"), ""

    def _has_company(self) -> bool:
        return bool(self.world.store.query_one("SELECT id FROM beings WHERE id!='primary' LIMIT 1"))

    def _addressed(self, text: str) -> tuple[str | None, str]:
        """Whom he means with the name behind the @, and the words after it. "" if nobody or several have this name, None if the text is no address."""
        if not text.startswith("@"):
            return None, text
        behind = text[1:].lstrip()
        name, words = [*behind.split(None, 1), "", ""][:2]
        known = [row["name"] for row in self.world.store.query("SELECT name FROM beings UNION SELECT id FROM beings")]
        for one in sorted(known, key=len, reverse=True):  # a name can have several words, and begin with that of somebody else
            if one_key(behind[:len(one)]) == one_key(one) and (end := _NAME_ENDS_RE.match(one_apostrophe(behind[len(one):]))):
                name, words = behind[:len(one)], behind[len(one) + end.end():]
                break
        found = self.world.get_being(name) if name else None
        # He can also begin with the name that somebody else has in Telegram. Where there is only one resident, such a letter is meant for her.
        # But a command behind a wrong name would pass for words then, and nobody would tell him.
        if name and not found and not self._has_company() and not is_creator_command(words):
            return None, text
        return (found or {}).get("id", ""), words

    def _advance_offset(self, next_offset: int) -> None:
        if next_offset <= 0:
            return
        with self.world.store.tx():
            scope = self._destination.get()
            if scope and self.world.store.kv_get("telegram_offset_bot", scope.partition(":")[0]) != scope.partition(":")[0]:
                raise _PairingChanged("Telegram bot changed during delivery")
            cur = int(self.world.store.kv_get("telegram_offset", 0) or 0)
            if next_offset > cur:
                self.world.store.kv_set("telegram_offset", next_offset)

    def _claim_or_check_chat(self, msg: dict[str, Any]) -> tuple[bool, bool, str]:
        """Atomically verify owner chat_id or auto-pair first private chat without race conditions.

        Returns (allowed, newly_paired, chat_id).
        """
        chat = msg.get("chat") or {}
        chat_id = str(chat.get("id") or "").strip()
        chat_type = str(chat.get("type") or "").strip().lower()
        if not chat_id:
            return False, False, ""
        with self.world.config.locked():
            current = str(self.world.config.telegram_chat_id or "").strip()
            if current:
                return (chat_id == current), False, chat_id
            # Only allow auto-pairing from a private DM (never a group/supergroup/channel or negative ID)
            if (chat_type and chat_type != "private") or chat_id.startswith("-"):
                return False, False, chat_id
            scope = self._destination.get()
            bot = scope.partition(":")[0] if scope else self.world.config.get_telegram_token().rpartition(":")[0]

            def claim(cfg):
                if cfg.get_telegram_token().rpartition(":")[0] != bot or str(cfg.telegram_chat_id or "").strip():
                    raise _PairingChanged("Pairing was already changed")
                cfg.telegram_chat_id = chat_id

            res = self.world.config.mutate(claim)
            if not res.get("ok"):
                cfg = self.world.config
                if cfg.get_telegram_token().rpartition(":")[0] != bot or str(cfg.telegram_chat_id or "").strip():
                    raise _PairingChanged("Pairing was already changed")
                raise RuntimeError(f"Failed to persist auto-paired chat_id: {res.get('error')}")
            return True, True, chat_id

    @staticmethod
    def _reaction_labels(reactions: list[dict[str, Any]]) -> list[str]:
        labels = []
        for reaction in reactions:
            kind = reaction.get("type")
            if kind == "emoji" and reaction.get("emoji"):
                labels.append(str(reaction["emoji"]))
            elif kind == "custom_emoji":
                labels.append(f"custom emoji #{reaction.get('custom_emoji_id', '?')}")
            elif kind == "paid":
                labels.append("paid reaction")
        return labels

    def _handle_reaction(self, reaction: dict[str, Any], allowed_chat: str, *, update_id: int) -> bool:
        chat = reaction.get("chat") or {}
        user = reaction.get("user") or {}
        chat_id = str(chat.get("id") or "")
        if (not allowed_chat or chat_id != allowed_chat or chat.get("type") != "private"
                or str(user.get("id") or "") != chat_id or user.get("is_bot")):
            return False
        message_id = reaction.get("message_id")
        if not isinstance(message_id, int) or message_id <= 0:
            return False
        old = self._reaction_labels(reaction.get("old_reaction") or [])
        new = self._reaction_labels(reaction.get("new_reaction") or [])
        if set(old) == set(new):
            return False
        old_label = json.dumps(old, ensure_ascii=False) if old else "none"
        new_label = json.dumps(new, ensure_ascii=False) if new else "none"
        sender, quoted = self._reply_target(chat_id, message_id, include_creator=True)
        if not sender:
            return False
        his = self.world.store.telegram_letter("inbound", self._sent_key(chat_id, message_id))  # the number of Telegram would lead her to another letter
        context = self._quote(quoted) if quoted else None
        previous = self.world.store.kv_get("telegram_sent_context", {}).get(f"{chat_id}:{message_id}")
        legacy_quote = json.dumps(previous, ensure_ascii=False) if isinstance(previous, str) and previous else None
        res = self.world.handle_creator_input(
            self._dated(f"[Creator changed their Telegram reaction on {'their own message' if his else f'message #{message_id}'}: {old_label} → {new_label}]", reaction),
            reply_context=context, owner_text="",
            legacy_reply_context=legacy_quote,
            being_id=sender,
            channel="telegram_reaction",
            delivery_current=self._delivery_current,
            wake_async=True,
            telegram_update_id=update_id,
            advance_telegram_offset=update_id + 1,
        )
        return not bool(res.get("duplicate"))

    def _legacy_media_replay(self, uid: int, bid: str, data: bytes, caption: str, *, filename: str = "") -> bool:
        """Check ambiguous pre-upgrade IDs before saving a second room copy."""
        store = self.world.store
        cutoff = store.kv_get("telegram_unscoped_through", 0)
        if not cutoff:
            return False
        previous = store.query_one(
            "SELECT content, attachments FROM messages WHERE telegram_update_id=? AND id<=? AND recipient_id=?",
            (uid, cutoff, bid),
        )
        if not previous:
            return False
        try:
            first = json.loads(previous["attachments"])[0]
            # Compare the complete caption before matching generated notes.
            # A quoted example of a note in the caption is ordinary user text.
            text = previous["content"]
            if filename:
                prefix = (caption + "\n\n" if caption else "") + "[Document attached:"
                if first.get("filename") != filename or not text.startswith(prefix):
                    return False
            else:
                expected = caption or "[Image attached]"
                if first.get("kind") != "image" or (
                    text != expected and not text.startswith(expected + "\n\n[Telegram reply context —")
                ):
                    return False
            path = Path(first["path"]).resolve()
            if path.parent != (self.world.config.home / "media").resolve() or path.stat().st_size != len(data):
                return False
            return path.read_bytes() == data
        except (IndexError, ValueError, OSError, TypeError, KeyError):
            return False

    def _paired_download(self, file_id: str, **kwargs: Any) -> bytes | None:
        self._current_token()
        data = self._download_file(file_id, **kwargs)
        self._current_token()
        return data

    def _download_file(self, file_id: str, *, max_bytes: int = MAX_INCOMING_AUDIO_BYTES) -> bytes | None:
        token = self.world.config.get_telegram_token()
        if not token:
            return None
        info = self._call("getFile", {"file_id": file_id}, timeout=15.0)
        result = info.get("result") or {}
        fpath = result.get("file_path")
        if not fpath:
            return None
        declared_size = result.get("file_size")
        if isinstance(declared_size, int) and declared_size > max_bytes:
            self._last_stt_reason = "oversized_audio"
            raise ValueError(f"Incoming file exceeds {max_bytes} byte limit")
        url = f"{self.api_base}/file/bot{token}/{urllib.parse.quote(fpath)}"  # it ends as the name of his file does, maybe with й or a blank
        with _secure_opener(url).open(url, timeout=30.0) as resp:
            raw = resp.read(max_bytes + 1)
            missing = resp.length
        if len(raw) > max_bytes:
            self._last_stt_reason = "oversized_audio"
            raise ValueError(f"Incoming file exceeds {max_bytes} byte limit")
        if missing:  # read(n) does not report a download cut off half way
            raise http.client.IncompleteRead(raw, missing)
        return raw

    def _transcribe_multipart_whisper(self, url: str, api_key: str, model: str, ogg_bytes: bytes) -> str:
        boundary = f"----AnimaSTT{id(ogg_bytes):x}"
        body = b"".join([
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n{model}\r\n".encode("utf-8"),
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"response_format\"\r\n\r\njson\r\n".encode("utf-8"),
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"voice.ogg\"\r\nContent-Type: audio/ogg\r\n\r\n".encode("utf-8"),
            ogg_bytes,
            f"\r\n--{boundary}--\r\n".encode("utf-8"),
        ])
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Accept": "application/json",
                "User-Agent": "Anima/1.0",  # Groq turns away the usual name of urllib with 403
            },
            method="POST",
        )
        with _secure_opener(url).open(req, timeout=30.0) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        return str(data.get("text") or "").strip()

    @staticmethod
    def _why_unheard(exc: Exception) -> str:
        if isinstance(exc, urllib.error.HTTPError):
            with contextlib.suppress(Exception):  # Gemini says 400 to a wrong key, and says so in words. And 403 can also mean his country or his VPN
                said = exc.read(20_000).decode("utf-8", errors="replace") if exc.code in (400, 403) else ""
                if exc.code == 401 or exc.code == 400 and "API key" in said or exc.code == 403 and not re.search(r"country|region|territory|network", said, re.IGNORECASE):
                    return "key_refused"
            return "redirect_blocked" if exc.code in (301, 302, 303, 307, 308) else "rate_limited" if exc.code == 429 else "http_error"
        return "network_error" if isinstance(exc, OSError) else "bad_response"

    def _key_of_the_service(self, provider: str) -> str:
        """Under this name can stand a server of his own. Neither its key nor his voice is meant for the usual one."""
        config = self.world.config
        usual, his = (urllib.parse.urlsplit(str(one["base_url"])).hostname for one in (PROVIDER_PRESETS[provider], config.provider_settings(provider)))
        return config.get_api_key(provider) if usual == his else ""

    def _transcribe_voice(self, ogg_bytes: bytes) -> str:
        """Transcribe incoming Telegram OGG voice: mlx_whisper -> Groq Whisper v3 Turbo -> faster-whisper -> CLI -> Gemini -> OpenAI."""
        # 1. In-process mlx_whisper (fast native Apple Silicon GPU, free & private)
        try:
            os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
            import mlx_whisper  # type: ignore[import-not-found]

            if not shutil.which("ffmpeg"):
                try:
                    import imageio_ffmpeg  # type: ignore[import-not-found]
                    ff_exe = Path(imageio_ffmpeg.get_ffmpeg_exe())
                    shim_dir = self.world.config.home / ".bin"
                    shim_dir.mkdir(parents=True, exist_ok=True)
                    shim = shim_dir / "ffmpeg"
                    if not shim.exists():
                        shim.unlink(missing_ok=True)  # it can lead to an environment that is gone
                        shim.symlink_to(ff_exe)
                    os.environ["PATH"] = f"{shim_dir}:{os.environ.get('PATH', '')}"
                except Exception:
                    pass

            with tempfile.TemporaryDirectory() as td:
                in_path = Path(td) / "voice.ogg"
                in_path.write_bytes(ogg_bytes)
                result = mlx_whisper.transcribe(
                    str(in_path),
                    path_or_hf_repo="mlx-community/whisper-large-v3-turbo",
                )
                heard = str((result or {}).get("text") or "").strip()
                if heard:
                    return heard
                self._last_stt_reason = "empty_transcript"
        except ImportError:
            pass
        except Exception as exc:
            self._last_stt_reason = "local_error"
            log.warning("mlx_whisper transcription failed: %s", exc)

        # 2. Groq Whisper Large V3 Turbo (sub-second, free tier, zero VPS CPU/RAM load)
        groq_key = self.world.config.get_groq_api_key()
        if groq_key:
            try:
                heard = self._transcribe_multipart_whisper(
                    self.groq_stt_url, groq_key, "whisper-large-v3-turbo", ogg_bytes
                )
                if heard:
                    self._last_stt_reason = "ok"
                    return heard
                self._last_stt_reason = "empty_transcript"
            except Exception as exc:
                self._last_stt_reason = self._why_unheard(exc)
                log.warning("Groq Whisper has failed: %s (%s)", self._last_stt_reason, getattr(exc, "code", type(exc).__name__))

        # 3. In-process faster-whisper (fast local CPU STT for Linux VPS, free & private)
        try:
            from faster_whisper import WhisperModel  # type: ignore[import-not-found]

            with tempfile.TemporaryDirectory() as td:
                in_path = Path(td) / "voice.ogg"
                in_path.write_bytes(ogg_bytes)
                model = WhisperModel("small", device="cpu", compute_type="int8")
                segments, _ = model.transcribe(str(in_path))
                heard = " ".join(seg.text.strip() for seg in segments if seg.text.strip()).strip()
                if heard:
                    return heard
                self._last_stt_reason = "empty_transcript"
        except ImportError:
            pass
        except Exception as exc:
            self._last_stt_reason = "local_error"
            log.warning("faster-whisper transcription failed: %s", exc)

        # 4. Local CLI fallback (mlx_whisper / whisper)
        for cli in ("mlx_whisper", "whisper"):
            exe = shutil.which(cli)
            if exe:
                self._last_stt_reason = "local_error"  # also if it takes too long, or has skipped the recording, for which it ends with 0
                try:
                    with tempfile.TemporaryDirectory() as td:
                        in_path = Path(td) / "voice.ogg"
                        in_path.write_bytes(ogg_bytes)
                        proc = subprocess.run(
                            [exe, str(in_path), "--output_dir", td, "--output_format", "txt"],
                            capture_output=True, text=True, timeout=60,
                        )
                        txt_path = Path(td) / "voice.txt"
                        if proc.returncode == 0 and txt_path.exists():
                            heard = txt_path.read_text(encoding="utf-8", errors="replace").strip()
                            if heard:
                                return heard
                            self._last_stt_reason = "empty_transcript"
                except Exception as exc:
                    log.debug("Local %s transcription failed: %s", cli, exc)

        # 5. Gemini API native audio transcription (if GEMINI_API_KEY configured)
        gkey = self._key_of_the_service("gemini")
        if gkey:
            try:
                payload = json.dumps({
                    "contents": [{
                        "parts": [
                            {"text": "Transcribe this voice message verbatim in its original language. Return only the transcription text."},
                            {"inlineData": {"mimeType": "audio/ogg", "data": base64.b64encode(ogg_bytes).decode("ascii")}},
                        ]
                    }]
                }).encode("utf-8")
                req = urllib.request.Request(
                    self.gemini_stt_url,
                    data=payload,
                    headers={"x-goog-api-key": gkey, "Content-Type": "application/json"},
                    method="POST",
                )
                with _secure_opener(self.gemini_stt_url).open(req, timeout=30.0) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                parts = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
                heard = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
                if heard:
                    return heard
                self._last_stt_reason = "empty_transcript"
            except Exception as exc:
                self._last_stt_reason = self._why_unheard(exc)
                log.debug("Gemini audio transcription failed: %s", exc)

        # 6. OpenAI (if OPENAI_API_KEY configured). Whisper goes away in February 2027.
        okey = self._key_of_the_service("openai")
        for model in ("gpt-transcribe", "whisper-1") if okey else ():
            try:
                heard = self._transcribe_multipart_whisper(self.openai_stt_url, okey, model, ogg_bytes)
                if heard:
                    return heard
                self._last_stt_reason = "empty_transcript"
            except Exception as exc:
                self._last_stt_reason = self._why_unheard(exc)
                log.debug("OpenAI transcription with %s failed: %s", model, exc)

        return ""

    def _send_text_once(self, chat_id: str, text: str, key: str, *, prefix: str = "", late: str = "") -> None:
        """Resume from the original split even if the resident was renamed."""
        sent = self._noted(key, 0)
        if sent is True:  # earlier builds saved only that the whole letter arrived
            return
        saved_date = ""
        if isinstance(sent, dict):
            if sent.get("complete"):
                return  # only files or voice are still in the queue
            prefix, saved_date, sent = sent["prefix"], sent["late"], sent["count"]
        elif sent and late:
            # Numeric receipts predate the saved split. A delayed letter
            # already included its date before it was split, which can move
            # a whole paragraph into the next part.
            receipt = self.world.store.query_one(
                "SELECT m.created_at, k.updated_at FROM messages m JOIN kv k ON k.key=? WHERE m.id=?",
                (key, key.rpartition(":")[2]),
            )
            if receipt:
                with contextlib.suppress(ValueError):
                    created, delivered = (datetime.fromisoformat(receipt[k].replace("Z", "+00:00")).timestamp()
                                          for k in ("created_at", "updated_at"))
                    saved_date = written_earlier(created, self.world.config.get_timezone(), delivered)
        whole = prefix + text
        # Older receipts recorded only a part count. If the letter was
        # complete before the delay, a new date could split its last
        # part again and resend the tail along with a pending file.
        if sent and late and not saved_date and int(sent) >= len(_message_parts(whole)):
            return
        late = saved_date or late
        parts = _message_parts(f"{whole}\n\n{late}".rstrip() if late else whole)
        for number in range(int(sent), len(parts)):
            self.send_text(chat_id, parts[number])
            self._note(key, {"count": number + 1, "prefix": prefix, "late": late, "complete": number + 1 == len(parts)})

    def _send_voice_parts(
        self, chat_id: str, synthesized: dict[str, Any], msg_id: int, words: str, sender: str = "", late: str = "",
    ) -> int:
        """Resume only when the audio and part boundaries still agree."""
        parts = synthesized.get("audio_parts") or [synthesized["audio"]]
        part_key = f"tg_voice_parts_sent:{msg_id}"
        saved = self._noted(part_key, 0)
        signature = hashlib.sha256(b"".join(hashlib.sha256(p).digest() for p in parts)).hexdigest()
        dated = False
        if isinstance(saved, dict):
            if saved["complete"]:
                return saved["count"]
            if saved["signature"] != signature:
                raise TTSError("The remaining voice parts have changed.")
            already, dated = saved["count"], saved["dated"]
        else:
            already = int(saved or 0)
            # Legacy receipts have no fingerprint. Only a cache hit can
            # preserve the old split. After regeneration, finish in text.
            if already and (not synthesized.get("cached") or already > len(parts)):
                raise TTSError("The original voice parts are unavailable.")
        for idx in range(already, len(parts)):
            suffix = f"_p{idx + 1}" if len(parts) > 1 else ""
            caption = f"{sender} {late}".strip() if not idx else (late if not dated else "")
            self.send_voice(chat_id, parts[idx], filename=f"anima_{msg_id}{suffix}.ogg", words=words,
                            **({"caption": caption} if caption else {}))
            dated = dated or bool(late)
            self._note(part_key, {"count": idx + 1, "signature": signature, "dated": dated, "complete": idx + 1 == len(parts)})
        return len(parts)

    def _send_outgoing_attachments(
        self,
        chat_id: str,
        being_id: str,
        raw_attachments: str | None,
        msg_id: int,
    ) -> int:
        """Deliver validated room_file attachments for an outgoing message with partial-resume safety."""
        if not raw_attachments:
            return 0
        try:
            items = json.loads(raw_attachments)
        except Exception:
            return 0
        if not isinstance(items, list) or not items:
            return 0
        att_key = f"tg_att_sent:{msg_id}"
        already = int(self._noted(att_key, 0) or 0)
        room = BeingRoom(self.world.config.rooms_dir, being_id)
        delivered = 0
        for idx in range(already, len(items)):
            att = items[idx]
            if not isinstance(att, dict) or att.get("kind") != "room_file":
                self._note(att_key, idx + 1)
                continue
            rel = str(att.get("room_path") or "")
            ok_f, resolved, err_f = resolve_safe_room_attachment(room.root, rel, max_bytes=MAX_DOC_BYTES)
            if not ok_f or resolved is None:
                log.warning("Skipping unsafe or missing outgoing attachment for #%s (%s): %s", msg_id, rel, err_f)
                self._send_notice(chat_id, f"⚠️ The file '{sanitize_filename(str(att.get('filename') or rel))}' could not be sent, "
                                           "because it was moved, deleted or changed after it was queued.")
                self._note(att_key, idx + 1)
                continue
            raw_bytes = resolved.read_bytes()
            if att.get("content_sha256") and hashlib.sha256(raw_bytes).hexdigest() != att["content_sha256"]:
                self._send_notice(chat_id, "Attachment skipped because the file changed after it was queued.")
                self._note(att_key, idx + 1)
                continue
            fname = sanitize_filename(str(att.get("filename") or resolved.name))
            mime = str(att.get("mime_type") or guess_mime_type(resolved))
            img_ok, canon_mime, _, _ = validate_static_image_bytes(raw_bytes, max_bytes=10 * 1024 * 1024)
            try:
                if img_ok:
                    try:
                        self.send_photo(chat_id, raw_bytes, filename=fname, mime_type=canon_mime)
                    except urllib.error.HTTPError as pexc:
                        if pexc.code == 400:
                            log.warning("sendPhoto HTTP 400 for #%s (%s); falling back to sendDocument", msg_id, fname)
                            self.send_document(chat_id, raw_bytes, filename=fname, mime_type=canon_mime)
                        else:
                            raise
                else:
                    self.send_document(chat_id, raw_bytes, filename=fname, mime_type=mime)
            except _PairingChanged:
                raise
            except Exception as exc:
                if not self._give_up_on_file(chat_id, msg_id, idx, fname, exc):
                    raise
            self._note(att_key, idx + 1)
            delivered += 1
        return delivered

    def deliver_pending(self) -> int:
        with self.world.config.locked():
            self.world.config.refresh()
            chat_id = str(self.world.config.telegram_chat_id or "").strip()
            mode = str(self.world.config.tts_voice_mode or "auto").lower()
            if not self.enabled or not chat_id:
                return 0
            destination = f"{self.world.config.get_telegram_token().rpartition(':')[0]}:{chat_id}"
        scope = self._destination.set(destination)
        try:
            return self._deliver_to(chat_id, mode, destination)
        finally:
            self._destination.reset(scope)

    def _deliver_to(self, chat_id: str, mode: str, destination: str) -> int:
        for place, key in list(self._unsaved):
            if place == destination and not self._note(key, self._unsaved[place, key]):
                break  # there is still no room
        damaged = bool(self.world.store.kv_get("database_damaged"))
        if damaged != self._noted("telegram_told_of_damage", False):
            if damaged:  # she may be unable to say it: a single damaged letter ends each of her wakings
                self._send_notice(chat_id, "The database of this home is damaged, and it does not get well by itself. "
                                           "Run `anima doctor` on its computer soon: it names the newest sound copy.")
            self._note("telegram_told_of_damage", damaged)
        rows = self.world.store.query(
            "SELECT m.id, m.sender_id, m.content, m.want_voice, m.attachments, m.created_at, b.name AS sender_name, b.identity AS sender_identity "
            "FROM messages m LEFT JOIN beings b ON b.id = m.sender_id "
            "WHERE m.sender_type = 'being' AND m.recipient_type = 'creator' AND m.delivered_telegram = 0 "
            "ORDER BY m.id ASC LIMIT 10"
        )
        has_tts = bool(self.world.config.get_google_tts_keys())
        sent = 0
        for row in rows:
            mid = int(row["id"])
            prefix = f"[{row['sender_name'] or row['sender_id']}]\n" if row["sender_id"] != "primary" else ""
            late = ""
            if row["content"].strip():  # with the bot blocked for three days, `The plumber comes tomorrow` read like news of today
                with contextlib.suppress(ValueError):
                    late = written_earlier(datetime.fromisoformat(row["created_at"].replace("Z", "+00:00")).timestamp(), self.world.config.get_timezone())
            want_voice = bool(row.get("want_voice"))
            being_voice = None
            if row.get("sender_identity"):
                try:
                    being_voice = json.loads(row["sender_identity"]).get("tts_voice")
                except Exception:
                    pass
            sender_token = self._sender.set(str(row["sender_id"]))
            try:
                part_key = f"tg_voice_parts_sent:{mid}"
                text_key = f"tg_text_sent:{mid}"
                att_key = f"tg_att_sent:{mid}"
                pair_key = f"tg_delivery_pair:{mid}"
                fail_key = f"tg_deliver_fail:{mid}"
                files_key = f"tg_att_fail:{mid}"
                mute_key = f"tg_voice_failed:{mid}"
                with self.world.store.tx() as c:
                    if self.world.store.kv_get(pair_key, destination) != destination:
                        c.execute("DELETE FROM kv WHERE key IN (?, ?, ?, ?, ?)", (part_key, text_key, att_key, fail_key, files_key))
                    self.world.store.kv_set(pair_key, destination)
                speaks = has_tts and not re.fullmatch(r"\[Sent file: [^\n]*\]", row["content"])  # else there is nothing to be spoken
                voice = self._noted(part_key)
                voice_complete = isinstance(voice, dict) and voice["complete"]
                if mode == "auto" and want_voice and voice_complete:
                    pass  # only files are still pending
                elif mode == "auto" and want_voice and speaks and not self._noted(mute_key):
                    if leaves_something_out(row["content"]):
                        self._send_text_once(chat_id, row["content"], text_key, prefix=prefix, late=late)
                    # Retry a transport failure with the identical audio.
                    # If it cannot be regenerated, finish in writing.
                    synthesized = None
                    try:
                        synthesized = self.world.tts.synthesize(
                            row["content"],
                            voice_name=being_voice,
                            audio_encoding="OGG_OPUS",
                            cache_id=f"msg_{mid}",
                        )
                        self._send_voice_parts(chat_id, synthesized, mid, row["content"], prefix.strip(), late)
                    except Exception as vexc:
                        refused_media = (isinstance(vexc, urllib.error.HTTPError) and _is_permanent(vexc)
                                         and not self._about_the_chat(vexc, self._error_text(vexc)))
                        if self._noted(part_key) and synthesized is not None and not isinstance(vexc, TTSError) and not refused_media:
                            log.warning("Partial voice delivery interrupted for #%s; will resume remaining parts: %s", mid, vexc)
                            raise
                        log.warning("Voice delivery failed for #%s (falling back to text): %s", mid, vexc)
                        if isinstance(vexc, TTSError) or refused_media:  # while Telegram takes no letters, each round would buy the first parts of it again
                            self._note(mute_key, True)
                        try:
                            self._send_text_once(chat_id, row["content"], text_key, prefix=prefix, late=late)
                        finally:
                            if self._noted(text_key, 0):  # what he has begun to read comes in writing to its end
                                self._note(mute_key, True)
                elif mode == "always" and speaks and not voice_complete:
                    self._send_text_once(chat_id, row["content"], text_key, prefix=prefix, late=late)
                    try:
                        synthesized = self.world.tts.synthesize(
                            row["content"],
                            voice_name=being_voice,
                            audio_encoding="OGG_OPUS",
                            cache_id=f"msg_{mid}",
                        )
                        self._send_voice_parts(chat_id, synthesized, mid, row["content"])
                    except Exception as vexc:
                        log.warning("Telegram voice attachment skipped for #%s: %s", mid, vexc)
                else:
                    self._send_text_once(chat_id, row["content"], text_key, prefix=prefix, late=late)

                self._send_outgoing_attachments(chat_id, str(row["sender_id"]), row.get("attachments"), mid)

                with self.world.store.tx() as c:
                    c.execute("UPDATE messages SET delivered_telegram = 1 WHERE id = ?", (mid,))
                    c.execute("DELETE FROM kv WHERE key IN (?, ?, ?, ?, ?, ?, ?)", (part_key, text_key, att_key, pair_key, fail_key, files_key, mute_key))
                for key in (part_key, text_key, att_key, mute_key):
                    self._unsaved.pop((destination, key), None)
                # Best-effort cache cleanup strictly AFTER DB commit so unlink errors never re-send.
                try:
                    self.world.tts.purge_message(f"msg_{mid}")
                except Exception as pexc:
                    log.warning("TTS cache purge failed for #%s: %s", mid, type(pexc).__name__)
                sent += 1
                self._refusal = ""
            except urllib.error.HTTPError as exc:
                error = self._error_text(exc)
                if self._about_the_chat(exc, error):
                    if error != self._refusal:  # it is tried again all the time
                        log.warning("Telegram takes no letters at the moment, so they wait: %s", error)
                    self._refusal = error
                    break
                if _is_permanent(exc):
                    # Permanent per-message client error (e.g. HTTP 400) — never wedge the entire queue forever
                    fails = int(self.world.store.kv_get(fail_key, 0) or 0) + 1
                    self.world.store.kv_set(fail_key, fails)
                    log.warning("Telegram HTTP %s for message #%s (attempt %s/%s): %s", exc.code, mid, fails, _MAX_PERMANENT_DELIVERY_FAILURES, exc)
                    if fails >= _MAX_PERMANENT_DELIVERY_FAILURES:
                        with self.world.store.tx() as c:
                            c.execute("UPDATE messages SET delivered_telegram = -1 WHERE id = ?", (mid,))
                    continue
                log.warning("Telegram transient HTTP %s for message #%s: %s", exc.code, mid, exc)
                break
            except Exception as exc:
                log.warning("Telegram delivery failed for message #%s: %s", mid, exc)
                break
            finally:
                self._sender.reset(sender_token)

        # Also alert the creator in Telegram if a being requested Computer Use access
        cu = self.world.computer.status()
        cu_pending, others = cu["pending"], cu["waiting"] - 1
        if cu_pending and cu_pending.get("requested_at"):
            # Asked one after another. But a request that he has left unanswered must not hide the next one.
            req_ts = f"{destination}:{cu_pending['requested_at']}" + (f"|{others}" if others else "")
            last_sent = str(self._noted("telegram_last_cu_req", "") or "")
            if req_ts != last_sent:
                mins = int(cu_pending.get("minutes") or 30)
                reason = cu_pending.get("reason") or ""
                try:
                    number = self._send_notice(
                        chat_id,
                        f"🖥️ {self.world.names_of([str(cu_pending.get('being_id') or 'primary')])} is asking for Computer Use access ({mins} min):\n"
                        f"\"{reason}\"\n\n"
                        f"Reply /allow_computer {mins} to approve, or /deny_computer to deny."
                        + (f"\n{others} more waiting after this." if others else ""),
                        sender=str(cu_pending.get("being_id") or "primary"),  # so an answer to it means her, as one to a letter of hers does
                    )
                    if last_sent.partition("|")[0] != req_ts.partition("|")[0]:  # not only once more
                        self._note("telegram_last_cu_message", [destination, number])
                    self._note("telegram_last_cu_req", req_ts)
                except Exception as exc:
                    log.debug("Failed to send Computer Use alert to Telegram: %s", exc)

        # Also alert the creator in Telegram for any pending Human-in-the-Loop approvals
        try:
            pending_apps = self.world.approvals.list(
                status="pending", limit=5, telegram_after=self._approval_cursor, telegram_destination=destination,
            )
            for app in pending_apps:
                aid = int(app["id"])
                self._approval_cursor = aid
                notified_k = f"tg_approval_notified:{aid}"
                if self._noted(notified_k) == destination:
                    continue
                b = self.world.get_being(str(app.get("being_id") or "primary"))
                bname = b["name"] if b else str(app.get("being_id") or "Anima")
                preview = self.world.approvals.format_payload_preview(app, max_body=280)
                preview_block = f"\n\nPreview:\n{preview}\nFull action: /approval {aid}" if preview else ""
                try:
                    self._send_notice(
                        chat_id,
                        f"🛡️ {bname} ({app['being_id']}) is asking for approval (#{aid}, {app['action_type']}):\n"
                        f"{app['summary']}{preview_block}\n\n"
                        f"Reply /approve {aid} to approve, or /reject {aid} to decline.",
                    )
                    self._note(notified_k, destination)
                except Exception as exc:
                    log.debug("Failed to deliver approval #%s to Telegram: %s", aid, exc)
        except Exception as exc:
            log.debug("Failed to send approval alert to Telegram: %s", exc)
        return sent

    def poll_once(self) -> int:
        cfg = self.world.config
        with cfg.locked():
            cfg.refresh()
            if not self.enabled:
                return 0
            bot = cfg.get_telegram_token().rpartition(":")[0]
            destination = f"{bot}:{str(cfg.telegram_chat_id or '').strip()}"
        # getUpdates acknowledges every earlier update. Bind the offset
        # and the actual HTTP request to the same bot before sending it.
        scope = self._destination.set(destination)
        try:
            offset, done = self._update_offset(bot)
            # Her letters go out between two polls. So those are short while somebody is awake, or about to be.
            busy = not self.world.is_paused() and self.world.store.query_one(
                "SELECT 1 FROM beings WHERE status != 'sleeping' OR wake_requested_at IS NOT NULL LIMIT 1")
            data = self._call(
                "getUpdates", {"offset": offset, "timeout": 1 if busy else 10, "allowed_updates": ["message", "edited_message", "message_reaction"]},
                timeout=20.0,
            )
        except _PairingChanged:
            return 0
        finally:
            self._destination.reset(scope)
        self.world.config.refresh()
        if self.world.config.get_telegram_token().rpartition(":")[0] != bot:
            return 0  # The old bot still owns this unacknowledged batch.
        updates = data.get("result") or []
        self._tell_of_a_gap(bot, news=bool(updates))
        handled = 0
        if not updates:
            legacy_key = f"telegram_legacy_cutoff:{bot}"
            if self.world.store.kv_get(legacy_key):
                with self.world.store.tx() as c:
                    c.execute("DELETE FROM kv WHERE key=?", (legacy_key,))
            return handled
        # A stale offset alone cannot distinguish a clock change from a
        # restarted Telegram counter. Match the actual unacknowledged
        # updates, including gaps, retaining only fingerprints per bot.
        batch_key = f"telegram_batch:{bot}"
        fingerprints = {str(u["update_id"]): hashlib.sha256(
            json.dumps(u, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest() for u in updates}
        with self.world.store.tx() as c:
            if self.world.store.kv_get("telegram_offset_bot") != bot:
                return 0
            if int(updates[-1]["update_id"]) < offset - 10:
                prior = self.world.store.kv_get(batch_key, {})
                if (self.world.store.kv_get("telegram_offset") != offset
                        or all(prior.get(k) == v for k, v in fingerprints.items())):
                    return 0  # late response from a batch already handled
                self.world.store.kv_set("telegram_offset", 0)
            if done:
                prior = self.world.store.kv_get(batch_key, {})
                earlier = [key for key in fingerprints if int(key) < done]
                if earlier and all(prior.get(key) == fingerprints[key] for key in earlier):
                    self._advance_offset(done)
                    updates = [u for u in updates if int(u["update_id"]) >= done]
                # Never match a retry of the new batch against the old counter.
                c.execute("DELETE FROM kv WHERE key=?", (f"telegram_offset:{bot}",))
            # A pre-upgrade cursor has no bot ID. Inspect the letters, but
            # never replay a potentially committed command. Pin the exact
            # candidates so a genuinely fresh request can follow immediately.
            legacy_key = f"telegram_legacy_cutoff:{bot}"
            cutoff = self.world.store.kv_get(legacy_key, 0)
            if cutoff:
                self.world.store.kv_set(f"telegram_legacy_batch:{bot}", {
                    k: v for k, v in fingerprints.items() if int(k) < cutoff
                })
                c.execute("DELETE FROM kv WHERE key=?", (legacy_key,))
            self.world.store.kv_set(batch_key, fingerprints)
        own = any(f"{bot}:{((upd.get('message') or {}).get('chat') or {}).get('id')}" == destination for upd in updates)
        for upd in updates:
            uid = int(upd.get("update_id") or 0)
            scope = self._destination.set(destination)
            if own:
                self.world.expect_letters(30.0)  # it can take its time to fetch a photo or to write down a voice message
            try:
                self.world.config.refresh()  # e.g. `anima telegram --chat-id` while this poll was waiting
                if self.world.config.get_telegram_token().rpartition(":")[0] != bot:
                    break
                if (upd.get("message") or {}).get("media_group_id"):
                    handled += self._handle_updates([upd], batch=updates)
                else:
                    handled += self._handle_updates([upd])
            except (_PairingChanged, ApprovalBusy):
                # Another poller can hold the approval lock before claiming
                # this update. Do not advance past its uncommitted command.
                break
            except sqlite3.OperationalError:
                # A short retry-counter write may succeed while the actual
                # message transaction cannot. Never count that as bad input.
                raise
            except Exception as exc:
                try:
                    self._give_up_on_update(upd, exc)
                except (_PairingChanged, ApprovalBusy):
                    # Falling back to the caption can hit the same locked
                    # decision or changed pairing as the original update.
                    break
            finally:
                self._destination.reset(scope)
                if own:
                    self.world.expect_letters(REST_WITHIN)
        return handled

    def _update_offset(self, bot: str | None = None) -> tuple[int, int]:
        """Where to go on reading, as (offset, done).

        Every bot counts its own updates, and after a quiet week the count starts again at a random number. An offset
        from another count must not be used: if it lies in the future, Telegram ignores it and returns the same updates
        at every poll, so that commands are carried out again and again. In doubt the offset is 0, which means whatever
        is waiting; a matching previous batch below `done` has been handled before.
        """
        store = self.world.store
        if bot is None:
            bot = self.world.config.get_telegram_token().rpartition(":")[0]
        with store.tx() as c:
            known = store.kv_get("telegram_offset_bot")
            if known is None:
                # A legacy cursor may belong to a different bot. Asking for
                # pending updates at zero cannot acknowledge unseen letters.
                old = c.execute("SELECT MAX(id) AS last FROM messages WHERE telegram_update_id IS NOT NULL").fetchone()
                if old["last"] is not None:
                    store.kv_set("telegram_unscoped_through", old["last"])
                legacy = int(store.kv_get("telegram_offset", 0) or 0)
                if legacy:
                    store.kv_set(f"telegram_legacy_cutoff:{bot}", legacy)
                c.execute("DELETE FROM kv WHERE key IN ('telegram_offset', 'telegram_failed_update')")
                store.kv_set("telegram_offset_bot", bot)
                known = bot
            row = store.query_one("SELECT updated_at FROM kv WHERE key = 'telegram_offset'")
            since = row["updated_at"] if row else ""
            # Updates wait for 24 hours only: after two days without any, there is nothing left that an offset could confirm.
            two_days_ago = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(timespec="seconds")
            if known != bot or (since and since < two_days_ago):
                c.execute("DELETE FROM kv WHERE key='telegram_failed_update'")
                c.execute("UPDATE OR REPLACE kv SET key = ? WHERE key = 'telegram_offset'", (f"telegram_offset:{known}",))
                c.execute("UPDATE kv SET value = ? WHERE key = 'telegram_offset_bot'", (json.dumps(bot),))
                # On a quick switch back, resume the exact recent cursor.
                # A batch of 100 updates can span much more than 100 IDs.
                if known != bot:
                    c.execute("UPDATE OR REPLACE kv SET key='telegram_offset' WHERE key=? AND updated_at>=?",
                              (f"telegram_offset:{bot}", two_days_ago))
                # A new letter may get a number that an old one had, and is no duplicate then.
                c.execute(
                    "UPDATE messages SET telegram_update_id = NULL WHERE telegram_update_id IS NOT NULL AND created_at <= ?",
                    (since,),
                )
            offset = int(store.kv_get("telegram_offset", 0) or 0)
            return offset, 0 if offset else int(store.kv_get(f"telegram_offset:{bot}", 0) or 0)

    def _give_up_on_update(self, upd: dict[str, Any], exc: Exception) -> None:
        """Get an update that cannot be handled out of the way of those behind it, e.g. `/revoke_computer`.

        Raises `exc` again while another attempt may help; the update then stays in Telegram's queue.
        After that a letter arrives without its attachment, anything else is skipped, and the creator is told.
        """
        store = self.world.store
        uid = int(upd.get("update_id") or 0)
        error = self._error_text(exc)
        if int(store.kv_get("telegram_offset", 0) or 0) > uid:
            log.warning("Telegram update %s was handled, but the reply was not sent: %s", uid, error)
            return
        failed_uid, attempts = store.kv_get("telegram_failed_update") or (0, 0)
        attempts = attempts + 1 if failed_uid == uid else 1
        # Raises, and so does not count, while the database is locked: that is not the fault of this update.
        store.kv_set("telegram_failed_update", [uid, attempts])
        # A file that Telegram itself cannot get at for a moment is a 400, too.
        if attempts < _MAX_UPDATE_ATTEMPTS and (not _is_permanent(exc) or "temporarily unavailable" in error):
            log.warning("Telegram update %s failed (attempt %s/%s): %s", uid, attempts, _MAX_UPDATE_ATTEMPTS, error)
            raise exc

        log.warning("Giving up on Telegram update %s: %s", uid, error)
        missing = self._deliver_without_attachment(upd, error)
        self._advance_offset(uid + 1)
        chat = (upd.get("message") or upd.get("edited_message") or upd.get("message_reaction") or {}).get("chat") or {}
        paired_chat = str(self.world.config.telegram_chat_id or "").strip()
        if paired_chat and str(chat.get("id") or "") == paired_chat:
            what = f"The {missing} you sent could not be received" if missing else "Your message could not be processed and was skipped"
            try:
                self._send_notice(paired_chat, f"⚠️ {what}: {error}")
            except Exception as note_exc:
                log.warning("Could not tell the creator about it: %s", type(note_exc).__name__)

    @staticmethod
    def _about_the_chat(exc: Exception, text: str) -> bool:
        """The token, the pairing or a block is the reason. Another letter would fare no better, and this one waits."""
        return isinstance(exc, urllib.error.HTTPError) and (
            exc.code in (401, 403, 404, 409) or exc.code == 400 and ("chat not found" in text or "deactivated" in text))

    def _give_up_on_file(self, chat_id: str, msg_id: int, idx: int, filename: str, exc: Exception) -> bool:
        """True if a file has failed too often. It must not hold back every later letter."""
        error = self._error_text(exc)
        if isinstance(exc, urllib.error.HTTPError):
            if self._about_the_chat(exc, error) or not _is_permanent(exc):
                return False
        else:  # is it the size of the file, or is there no connection at all?
            try:
                self.verify_bot()
            except Exception:
                return False
        key = f"tg_att_fail:{msg_id}"
        failed = (self.world.store.kv_get(key) or {}).get(str(idx), 0) + 1
        self.world.store.kv_set(key, {str(idx): failed})
        log.warning("Telegram did not take the file '%s' of message #%s (attempt %s/%s): %s", filename, msg_id, failed, _MAX_PERMANENT_DELIVERY_FAILURES, error)
        if failed < _MAX_PERMANENT_DELIVERY_FAILURES:
            return False
        self._send_notice(chat_id, f"⚠️ The file '{filename}' could not be sent here ({error}). It is in the room of the one who has sent it, on the page.")
        return True

    def _error_text(self, exc: Exception) -> str:
        text = f"{type(exc).__name__}: {exc}"
        if isinstance(exc, urllib.error.HTTPError):
            try:
                # Files and voice parts can pass the same error to the
                # queue. Read the one-shot response body only once.
                if not hasattr(exc, "telegram_description"):
                    exc.telegram_description = json.loads(exc.read(2000))["description"]
                text = f"HTTP {exc.code}: {exc.telegram_description}"
            except Exception:
                text = f"HTTP {exc.code}: {exc.reason}"
        return redact_all_secrets(text, self.world.config.get_telegram_token())[:300]

    def _deliver_without_attachment(self, upd: dict[str, Any], error: str) -> str:
        """Deliver the text of a message whose attachment cannot be had; returns what is missing, or "" if nothing went."""
        msg = upd.get("message") or {}
        kind = next((label for key, label in _ATTACHMENTS.items() if msg.get(key)), "")
        if not kind:
            return ""
        text = str(msg.get("text") or msg.get("caption") or "").strip()
        if self._forwarded_author(msg) or not self._addressed(text)[1].startswith("/"):  # nothing may be added to a command
            text = f"{text}\n\n[Creator sent a {kind}, but it could not be received: {error}]".strip()
        rest = {k: v for k, v in msg.items() if k not in _ATTACHMENTS}
        try:
            self._handle_updates([{**upd, "message": {**rest, "text": text}}], original=upd)
        except (sqlite3.OperationalError, _PairingChanged, ApprovalBusy):
            raise  # Keep the whole batch until the caption can be committed.
        except Exception as exc:
            log.warning("Telegram update %s failed without its %s, too: %s", upd.get("update_id"), kind, type(exc).__name__)
            if int(self.world.store.kv_get("telegram_offset", 0) or 0) <= int(upd["update_id"]):
                return ""  # else it was handled, and only the reply was not sent
        return kind

    @staticmethod
    def _text_of(msg: dict[str, Any]) -> str:
        """The text or the caption. An address that Telegram hides behind some words is written out, as she sees only the words. What he has crossed out
        stands between `~~`, and behind `>` what he quotes."""
        if rich := msg.get("rich_message"):
            return "\n".join(_rich_lines(rich.get("blocks"))).strip()
        if tasks := msg.get("checklist"):
            return "\n".join([str(tasks.get("title") or ""), *(f"[{'x' if 'completion_date' in one else ' '}] {one.get('text')}" for one in tasks.get("tasks") or ())]).strip()
        data = str(msg.get("text") or msg.get("caption") or "").encode("utf-16-le", "surrogatepass")  # so Telegram counts
        added: list[tuple[int, str]] = []
        for one in msg.get("entities") or msg.get("caption_entities") or []:
            start, end = 2 * one["offset"], 2 * (one["offset"] + one["length"])
            words = data[start:end].decode("utf-16-le", "replace")
            if one.get("type") == "text_link" and words.rstrip("/") != one["url"].rstrip("/"):
                added.append((end, f" ({one['url']})"))
            elif one.get("type") == "strikethrough" and words.strip():
                added += [(start + 2 * (len(words) - len(words.lstrip())), "~~"), (end - 2 * (len(words) - len(words.rstrip())), "~~")]
            elif one.get("type") in ("blockquote", "expandable_blockquote"):
                added += [(start + at, "> ") for at in range(0, end - start, 2) if not at or data[start + at - 2:start + at] == b"\n\0"]
        for at, sign in sorted(added, key=lambda one: one[0], reverse=True):
            data = data[:at] + sign.encode("utf-16-le", "replace") + data[at:]
        return data.decode("utf-16-le", "replace").strip()

    @staticmethod
    def _described(msg: dict[str, Any]) -> str:
        """In words what cannot be shown to a resident. Nobody would answer it otherwise."""
        sticker, place, contact = (msg.get(key) or {} for key in ("sticker", "location", "contact"))
        if sticker:
            return f"[Creator sent a sticker: {sticker.get('emoji') or 'without an emoji'}]"
        if place:
            title = " ".join(str((msg.get("venue") or {}).get(key) or "") for key in ("title", "address")).strip()
            return f"[Creator sent a location: {place.get('latitude')}, {place.get('longitude')}{f' ({title})' if title else ''}]"
        if contact:
            name = " ".join(str(contact.get(key) or "") for key in ("first_name", "last_name")).strip()
            return f"[Creator sent a contact: {name}, {contact.get('phone_number')}]"
        kind = next((label for key, label in _UNSEEN_KINDS.items() if msg.get(key)), "")
        return f"[Creator sent {kind}, which you cannot open. Tell them if it matters.]" if kind else ""

    @staticmethod
    def _forwarded_author(msg: dict[str, Any]) -> str:
        """Who wrote the message, if the creator only forwards it, or has let a bot write it."""
        def named(who: dict[str, Any]) -> str:
            name = " ".join(str(who[key]) for key in ("first_name", "last_name", "title") if who.get(key))
            return f"{name} (@{who['username']})" if who.get("username") else name

        origin, bot = msg.get("forward_origin") or {}, (named(msg["via_bot"]) or "unknown") if msg.get("via_bot") else ""
        if not origin and not msg.get("forward_date"):
            return bot
        who = origin.get("sender_user") or origin.get("sender_chat") or origin.get("chat") or {}
        return (named(who) or f"{origin.get('sender_user_name') or 'somebody'} (account hidden)") + (f" with the bot {bot}" if bot else "")

    def _letter_before(self, msg: dict[str, Any], chat_id: str, key: str = "telegram_last_letter") -> str | None:
        """Who has got the letter right behind which the app has sent this message: "" if it has reached nobody, None if there is no such letter."""
        before, number, date = self.world.store.kv_get(key), msg.get("message_id"), msg.get("date")
        if not before or not isinstance(number, int) or not isinstance(date, int) or before[:2] != [self._current_token().rpartition(":")[0], chat_id]:
            return None
        # Right behind it, or this very message once more, after a download that failed. What the bot has said meanwhile, for example of a wrong name, does not count.
        near = 0 <= date - before[3] <= 2 and 0 <= number - before[2] <= 5
        return before[4] if near and all(self.world.store.telegram_letter("sent", self._sent_key(chat_id, one)) for one in range(before[2] + 1, number)) else None

    def _rest_of_a_long_letter(self, msg: dict[str, Any], chat_id: str, being_id: str, *, addressed: bool, together: bool) -> str:
        """The Telegram app cuts a letter of more than 4096 characters, at a paragraph if there is one in the second half. Only the first part says
        to whom it goes. The same is true of a comment, behind which the app sends what is forwarded with it, or several files."""
        store = self.world.store
        before = None if addressed else self._letter_before(msg, chat_id, "telegram_last_letter" if together else "telegram_long_letter")
        being_id = being_id if before is None else before
        letter = [self._current_token().rpartition(":")[0], chat_id, msg.get("message_id"), msg.get("date"), being_id]
        if isinstance(letter[2], int) and isinstance(letter[3], int) and self._has_company():
            store.kv_set("telegram_last_letter", letter)
            if not together and len(str(msg.get("text") or "")) >= 2000:
                store.kv_set("telegram_long_letter", letter)
        return being_id

    def _album_recipient(
        self, chat_id: str, album: str, batch: list[dict[str, Any]],
    ) -> str | None:
        """Pin the whole group before its first download, even across polls and restarts."""
        store = self.world.store
        with store.tx():
            bot = self._current_token().rpartition(":")[0]
            key = json.dumps([bot, chat_id, album])
            albums = store.kv_get("telegram_albums", {})
            owners, answered, behind = {albums[key]} if key in albums else set(), set(), set()
            bindings = store.kv_get("telegram_recipients", {})
            routes = []
            for item in batch:
                message = item.get("message") or {}
                if (message.get("media_group_id") != album
                        or str((message.get("chat") or {}).get("id")) != chat_id):
                    continue
                route = hashlib.sha256(json.dumps([bot, chat_id, item], sort_keys=True).encode()).hexdigest()
                routes.append(route)
                caption = str(message.get("text") or message.get("caption") or "").strip()
                reply = message.get("reply_to_message")
                if route in bindings:
                    owners.add(bindings[route])
                elif self._forwarded_author(message):  # its caption is no address
                    before = self._letter_before(message, chat_id)
                    owners = owners or {"primary" if before is None else before}
                elif (named := self._addressed(caption)[0]) is not None:
                    owners.add(named)
                elif isinstance(reply, dict):
                    recipient, _ = self._reply_target(chat_id, reply.get("message_id", 0), include_creator=True)
                    answered.add(recipient or "")
                elif not caption and (before := self._letter_before(message, chat_id)):
                    behind.add(before)
            owners = (owners or answered or behind) if self._has_company() else {"primary"}  # whom he names comes before whom he answers
            # An ambiguous first batch must not fall through to primary
            # when Telegram supplies the caption only on a later update.
            owner = owners.pop() if len(owners) == 1 else ""
            albums[key] = owner
            store.kv_set("telegram_albums", dict(list(albums.items())[-256:]))
            if owner:
                bindings.update(dict.fromkeys(routes, owner))
                store.kv_set("telegram_recipients", dict(list(bindings.items())[-256:]))
            return owner or None

    def _tell_of_a_gap(self, bot: str, *, news: bool) -> None:
        """Telegram keeps what he writes for 24 hours, and shows it as sent all the same."""
        key, now = f"telegram_last_look:{bot}", time.time()
        saved = self._noted(key)
        last = float(saved or now)
        if saved and abs(now - last) < 600 and not news:  # the last look is saved now and then, but what has arrived must not count as lost
            return
        chat = str(self.world.config.telegram_chat_id or "").strip()
        # Who goes back to a daily copy puts the damaged database aside, see section 9a of DEPLOY_VPS.md. All letters since then had been fetched already.
        aside = max((one.name for one in self.world.config.home.glob("damaged-*") if re.fullmatch(r"damaged-\d{8}-\d{6}", one.name)), default="")
        went_back = aside > f"damaged-{datetime.fromtimestamp(last):%Y%m%d-%H%M%S}" and aside != self._noted("telegram_damage_told")
        if chat and (went_back or now - last > 86_400):
            off, gone = (f"{datetime.fromtimestamp(at, self.world.config.get_timezone()):%Y-%m-%d %H:%M}" for at in (last, now - 86_400))
            lost = (f"This home has gone back to its copy of {off}. What you have written here since then is lost." if went_back else
                    f"This home has had no connection to Telegram since {off}. Telegram keeps messages for 24 hours only, so what you wrote here before {gone} has not arrived.")
            # A name in what he forwards may be that of somebody else in another chat, and he may only want to show it.
            how = f" What you forward goes to {self.world.names_of(['primary'])}, unless you write @ and another name as a comment on it." * self._has_company()
            try:
                self._send_notice(chat, f"{lost} Please send it again if it still matters.{how}")
            except Exception as exc:  # it is tried again with the next look, and what has arrived is not held up by it
                log.debug("Could not tell the creator of the break: %s", exc)
                return
        if went_back:
            self._note("telegram_damage_told", aside)
        self._note(key, now)  # only now, or he would never be told

    def _handle_edit(self, uid: int, msg: dict[str, Any]) -> bool:
        """The creator has changed a message. What she has read cannot be taken back, so the new text comes as a letter of its own."""
        text, chat_id = self._text_of(msg), str((msg.get("chat") or {}).get("id") or "")
        author = self._forwarded_author(msg)  # a bot can change what it has written for him
        key = self._sent_key(chat_id, msg.get("message_id") or 0)
        paired = chat_id == str(self.world.config.telegram_chat_id or "").strip()
        before = self.world.store.telegram_letter("inbound", key) if paired else None  # not of a command, nor of what was refused or has never arrived
        if before and re.match(r"\[message #\d+\] ", before["text"]):
            before = {**before, "text": ""}  # it had no words
        named, text = (None, text) if author else self._addressed(text)
        elsewhere = named is not None and named != (before or {}).get("sender")
        shows = any(msg.get(kind) for kind in _ATTACHMENTS)  # with the same words it is another picture
        unsupported = shows and (not text or before["text"] == text) if before else text or shows
        if paired and not author and (elsewhere or is_creator_command(text) or unsupported):
            self._refuse(uid, chat_id, "This change has not reached anybody. A changed message is not carried out as a command, does not go to another "
                                       "resident, and brings no new picture or file. Please send it as a new one.")
            return False
        res: dict[str, Any] = {}
        known_as = f"[Forwarded. Written by {author}] {text}" if author else text
        if before and text and before["text"] not in (text, known_as):  # it also comes if only the picture of a link or a button has changed
            shown = wrap_untrusted_external("telegram:forwarded", f"Written by {author}\n\n{text}") if author else text
            shown += "\n[A new picture or file does not come with a change. If they mean one, ask them to send it as a new message.]" * shows
            who = "A bot has changed what it had written for your creator" if author else "Your creator has changed an earlier message"
            res = self.world.handle_creator_input(
                self._dated(f"[{who}. It says now:]\n{shown}", msg), being_id=before["sender"], channel="telegram",
                telegram_update_id=uid, telegram_context=(key, known_as), owner_text="", delivery_current=self._delivery_current, advance_telegram_offset=uid + 1)
        self._advance_offset(uid + 1)
        return bool(res.get("ok")) and not res.get("duplicate")

    def _dated(self, text: str, msg: dict[str, Any]) -> str:
        """With the day on which it was written, if that is not now. What he forwards may be older than his message."""
        at = msg.get("edit_date") or (msg.get("forward_origin") or {}).get("date") or msg.get("date")
        with contextlib.suppress(TypeError, ValueError, OverflowError, OSError):
            return f"{text}\n\n{written_earlier(at, self.world.config.get_timezone())}".strip()
        return text

    def _handle_updates(
        self, updates: list[dict[str, Any]], *, original: dict[str, Any] | None = None,
        batch: list[dict[str, Any]] | None = None,
    ) -> int:
        handled = 0

        for upd in updates:
            uid = int(upd.get("update_id") or 0)
            if uid <= 0:
                continue

            reaction = upd.get("message_reaction")
            if isinstance(reaction, dict):
                with self.world.config.locked():
                    allowed_chat = str(self.world.config.telegram_chat_id or "").strip()
                did_handle = self._handle_reaction(reaction, allowed_chat, update_id=uid)
                if did_handle:
                    handled += 1
                else:
                    self._advance_offset(uid + 1)
                continue

            if upd.get("edited_message"):
                handled += self._handle_edit(uid, upd["edited_message"])
                continue

            msg = upd.get("message") or {}
            text = self._text_of(msg)
            author = self._forwarded_author(msg)  # what somebody else wrote is neither a command nor an address
            voice_obj = msg.get("voice")
            photos = msg.get("photo")
            anim_obj = msg.get("animation")
            has_anim = isinstance(anim_obj, dict) and bool(anim_obj.get("file_id"))
            doc_obj = msg.get("document")
            has_doc = isinstance(doc_obj, dict) and bool(doc_obj.get("file_id"))
            doc_mime = str((doc_obj or {}).get("mime_type") or "").strip().lower() if has_doc else ""
            is_gif_doc = has_doc and (
                doc_mime == "image/gif"
                or str((doc_obj or {}).get("file_name") or "").lower().endswith(".gif")
            )
            is_static_img_doc = has_doc and (doc_mime in _STATIC_IMAGE_MIMES) and not is_gif_doc
            described = "" if voice_obj or photos or has_doc or has_anim or text and msg.get("rich_message") else self._described(msg)
            if not (msg.get("chat") or {}).get("id") or not (text or voice_obj or photos or has_doc or has_anim or described):
                self._advance_offset(uid + 1)
                continue

            allowed, newly_paired, chat_id = self._claim_or_check_chat(msg)
            if not allowed:
                if chat_id:
                    writer = msg.get("from") or {}
                    name = cut_short(" ".join(" ".join(str(writer.get(part) or "") for part in ("first_name", "last_name")).split()), 40) or "no name"
                    current = str(self.world.config.telegram_chat_id or "").strip()
                    known = self._strangers[1] if self._strangers[0] == current else {}
                    if chat_id not in known and len(known) < 20:
                        log.warning("%r has written to the bot from chat %s, and it answers only to chat %s. If that was you, enter %s as your chat ID.", name, chat_id, current, chat_id)
                    known = {chat: who for chat, who in known.items() if chat != chat_id}
                    self._strangers = current, {**dict([*known.items()][-19:]), chat_id: name}  # who has written last stands last
                self._advance_offset(uid + 1)
                continue
            self._heard = chat_id
            scope = self._destination.get()
            if scope is not None:
                self._destination.set(f"{scope.partition(':')[0]}:{chat_id}")
            self._current_token()
            if newly_paired:
                try:
                    self._send_notice(chat_id, "Paired with Anima home.")
                except Exception as exc:
                    log.debug("Pairing greeting failed: %s", exc)

            # Resolve @BeingName target early so attached documents land in the right being's room/inbox
            being_id = "primary"
            replied = msg.get("reply_to_message")
            reply_target, quoted = None, ""
            if isinstance(replied, dict):
                reply_target, quoted = self._reply_target(chat_id, replied.get("message_id", 0), include_creator=True)
                if reply_target == "":  # the home has not kept its own words, but Telegram sends them along
                    quoted = str(replied.get("text") or "")
            # A temporary download or storage error may outlive a rename.
            # Bind retries and text-only fallbacks to the first recipient.
            named, words = (None, text) if author else self._addressed(text)
            address = named is not None
            route = [self._current_token().rpartition(":")[0], chat_id, original or upd]
            route_id = hashlib.sha256(json.dumps(route, sort_keys=True).encode()).hexdigest()
            store = self.world.store
            pinned = store.kv_get("telegram_recipients", {}).get(route_id)
            album = msg.get("media_group_id")
            home_command = not author and command_in(text) in HOME_COMMANDS
            if album and not home_command:
                pinned = self._album_recipient(chat_id, album, batch or ([original] if original else updates))
                if not pinned:
                    self._rest_of_a_long_letter(msg, chat_id, "", addressed=True, together=True)  # nor does what comes with it go to somebody else
                    if album != self._refused_album:  # each of its photos comes as a message of its own
                        self._refuse(uid, chat_id, "Cannot identify one album recipient. Please resend using @<being-id>.")
                        self._refused_album = album
                    self._advance_offset(uid + 1)
                    continue
                being_id = pinned
            if address:
                found = self.world.get_being(pinned or named) if pinned or named else None
                if not found:
                    # Reject before downloading any media. A missing or ambiguous
                    # address never grants permission to deliver to primary.
                    self._rest_of_a_long_letter(msg, chat_id, "", addressed=True, together=False)  # what comes right behind it was meant for the same one
                    self._refuse(uid, chat_id, "Unknown or ambiguous recipient. Please resend using @<being-id>.")
                    continue
                being_id = found["id"]
                text = words
            elif isinstance(replied, dict):
                if pinned or reply_target:
                    being_id = pinned or reply_target
                elif not home_command and self._has_company():
                    self._refuse(uid, chat_id, "Cannot identify a conversation. Use @<being-id> or the requested command.")
                    continue

            if not home_command:
                sent = (original or upd)["message"]  # a file that could not be fetched has words by now, and they are not his
                files = any(sent.get(kind) for kind in ("photo", "document", "animation", "video", "audio")) and not self._text_of(sent)
                being_id = self._rest_of_a_long_letter(msg, chat_id, being_id, addressed=bool(address or album or isinstance(replied, dict)), together=bool(author or files))
                if not being_id:  # its beginning, or the comment on it, has named nobody
                    self._refuse(uid, chat_id, "What you sent with it has not reached anybody either. Please send it again, too.")
                    continue
            if not home_command and (address or album or being_id != "primary" or isinstance(replied, dict)):
                with store.tx():
                    bindings = store.kv_get("telegram_recipients", {})
                    being_id = bindings.setdefault(route_id, being_id)
                    store.kv_set("telegram_recipients", dict(list(bindings.items())[-256:]))
                if not store.query_one("SELECT id FROM beings WHERE id=?", (being_id,)):
                    self._refuse(uid, chat_id, "The original recipient is unavailable. Please resend using @<being-id>.")
                    continue
            if (((msg.get("forward_origin") or {}).get("sender_user") or {}).get("id") == msg["chat"]["id"] and not msg.get("via_bot")
                    and not is_creator_command(text)):
                author = ""  # his own words from another chat. But a command has to be given here
            telegram_context = None
            if isinstance(msg.get("message_id"), int) and msg["message_id"] > 0:
                bot_id = self._current_token().rpartition(":")[0]
                telegram_context = (self._sent_key(chat_id, msg["message_id"], bot_id), f"[Forwarded. Written by {author}] {text}" if author and text else text)

            # Keep commands separate from generated file notes and extracted content.
            caption_command = text if not author and is_creator_command(text) and (voice_obj or photos or has_doc or has_anim or described) else ""
            if described and not caption_command:
                text = f"{text}\n\n{described}".strip()
            caption = text
            if author:
                shown = wrap_untrusted_external("telegram:forwarded", f"Written by {author}\n\n{text}".strip())
                text = f"[Creator forwarded this message to show it to you]\n{shown}"

            # Update numbers can repeat across bots and after idle periods.
            identity = [self._current_token().rpartition(":")[0], chat_id, being_id, upd]
            digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
            receipt = f"tg_{uid}_{digest[:24]}"
            channel = "telegram"
            pending: dict[Path, bytes] = {}
            attachments: list[dict[str, Any]] = []
            if voice_obj and not caption_command:
                before_voice = text
                channel = "telegram" if author else "telegram_voice"  # the creator's own voice she may answer with hers
                self._last_stt_reason = "not_configured"
                fsize = voice_obj.get("file_size")
                raw_audio: bytes | None = None
                if isinstance(fsize, int) and fsize > MAX_INCOMING_AUDIO_BYTES:
                    self._last_stt_reason = "oversized_audio"
                else:
                    try:
                        raw_audio = self._paired_download(str(voice_obj.get("file_id") or ""))
                    except ValueError:
                        self._last_stt_reason = "oversized_audio"
                heard = self._transcribe_voice(raw_audio) if raw_audio else ""
                if heard:
                    text = f"[Voice message]: {wrap_untrusted_external('telegram:forwarded', heard) if author else heard}"
                elif self._last_stt_reason in ("rate_limited", "http_error", "network_error", "redirect_blocked", "bad_response", "download_error", "local_error"):
                    text = f"[Creator sent a voice message, but speech-to-text is temporarily unavailable ({self._last_stt_reason}).]"
                elif self._last_stt_reason == "key_refused":
                    text = "[Creator sent a voice message, but the speech-to-text service refuses the key of this home. That does not pass by itself. Tell them to correct the key in the settings.]"
                elif self._last_stt_reason in ("oversized_audio", "empty_transcript"):
                    text = f"[Creator sent a voice message, but the audio could not be transcribed ({self._last_stt_reason}).]"
                else:
                    text = "[Creator sent a voice message, but no speech-to-text backend (mlx_whisper / Groq / faster-whisper / Gemini / OpenAI key) is configured yet to transcribe it.]"
                text = f"{before_voice}\n\n{text}".strip()
                if heard and telegram_context:
                    known = telegram_context[1] or f"[Forwarded. Written by {author}]" * bool(author)  # it says so also without a caption
                    telegram_context = (telegram_context[0], f"{known}\n\n[Voice message]: {heard}".strip())

            if caption_command and (isinstance(replied, dict) or album):
                # Global commands can reply to service notices. No resident
                # is authorized to receive the accompanying file that way.
                pass
            elif photos and isinstance(photos, list):
                best = photos[-1]
                fid = str((best or {}).get("file_id") or "")
                raw_img = self._paired_download(fid) if fid else None
                if raw_img:
                    img_ok, canon_mime, canon_ext, img_reason = validate_static_image_bytes(raw_img)
                    if img_ok:
                        if self._legacy_media_replay(uid, being_id, raw_img, caption):
                            self._advance_offset(uid + 1)
                            continue
                        media_dir = self.world.config.home / "media"
                        out_path = save_download(media_dir, f"{receipt}{canon_ext}", raw_img, pending=pending)
                        attachments.append({"kind": "image", "mime_type": canon_mime, "path": str(out_path), "filename": out_path.name})
                        if not text:
                            text = "[Image attached]"
                    else:
                        note = f"[Image rejected by security policy: {img_reason}]"
                        text = f"{text}\n\n{note}".strip() if text else note
            elif has_anim or is_gif_doc:
                # Security hardening: NEVER download or locally decode raw GIF/MP4 animations (prevents parser CVEs & GIF bombs).
                # Use only Telegram's pre-transcoded static JPEG thumbnail, validated by magic bytes.
                src_obj = anim_obj if has_anim else doc_obj
                thumb = (src_obj or {}).get("thumbnail") or (src_obj or {}).get("thumb")
                thumb_fid = str((thumb or {}).get("file_id") or "") if isinstance(thumb, dict) else ""
                raw_thumb: bytes | None = None
                if thumb_fid:
                    try:
                        raw_thumb = self._paired_download(thumb_fid, max_bytes=MAX_THUMB_BYTES)
                    except ValueError:
                        raw_thumb = None
                if raw_thumb:
                    img_ok, canon_mime, canon_ext, _ = validate_static_image_bytes(raw_thumb, max_bytes=MAX_THUMB_BYTES)
                    if img_ok:
                        note = "[GIF/Animation attached — showing static Telegram preview frame only; raw animation was not decoded locally for security]"
                        if self._legacy_media_replay(uid, being_id, raw_thumb, f"{caption}\n\n{note}".strip()):
                            self._advance_offset(uid + 1)
                            continue
                        media_dir = self.world.config.home / "media"
                        out_path = save_download(media_dir, f"{receipt}_gif_preview{canon_ext}", raw_thumb, pending=pending)
                        attachments.append({"kind": "image", "mime_type": canon_mime, "path": str(out_path), "filename": out_path.name})
                    else:
                        note = "[GIF/Animation skipped: preview frame failed static image validation]"
                else:
                    note = "[GIF/Animation skipped for security (no static preview thumbnail provided; raw GIF/MP4 decoding is disabled)]"
                text = f"{text}\n\n{note}".strip() if text else note
            elif is_static_img_doc and isinstance(doc_obj, dict):
                fid = str(doc_obj.get("file_id") or "")
                raw_img = self._paired_download(fid) if fid else None
                if raw_img:
                    img_ok, canon_mime, canon_ext, img_reason = validate_static_image_bytes(raw_img)
                    if img_ok:
                        if self._legacy_media_replay(uid, being_id, raw_img, caption):
                            self._advance_offset(uid + 1)
                            continue
                        media_dir = self.world.config.home / "media"
                        out_path = save_download(media_dir, f"{receipt}{canon_ext}", raw_img, pending=pending)
                        attachments.append({"kind": "image", "mime_type": canon_mime, "path": str(out_path), "filename": out_path.name})
                        if not text:
                            text = "[Image attached]"
                    else:
                        note = f"[Image document rejected by security policy: {img_reason}]"
                        text = f"{text}\n\n{note}".strip() if text else note
            elif has_doc and isinstance(doc_obj, dict):
                fid = str(doc_obj.get("file_id") or "")
                mime = str(doc_obj.get("mime_type") or "").partition(";")[0].strip()
                if not re.fullmatch(r"[A-Za-z-]{1,20}/[\w.+-]{1,80}", mime, re.ASCII):
                    mime = "application/octet-stream"  # what else a stranger has written there would stand among the creator's own words
                low_mime = mime.lower()
                default_ext = (
                    ".pdf" if "pdf" in low_mime
                    else ".docx" if "wordprocessingml" in low_mime
                    else ".odt" if "opendocument.text" in low_mime
                    else ".json" if "json" in low_mime
                    else ".csv" if "csv" in low_mime
                    else ".md" if "markdown" in low_mime
                    else ".txt" if low_mime.startswith("text/")
                    else ""
                )
                safe_name = sanitize_filename(doc_obj.get("file_name"), default_ext=default_ext)
                fsize = doc_obj.get("file_size")
                raw_doc: bytes | None = None
                doc_oversized = False
                if isinstance(fsize, int) and fsize > MAX_DOC_BYTES:
                    doc_oversized = True
                else:
                    try:
                        raw_doc = self._paired_download(fid, max_bytes=MAX_DOC_BYTES)
                    except ValueError:
                        doc_oversized = True
                if doc_oversized:
                    note = f"[Document '{safe_name}' ({mime}) exceeded the {MAX_DOC_BYTES // (1024 * 1024)} MB download limit and could not be downloaded.]"
                    text = f"{text}\n\n{note}".strip() if text else note
                elif raw_doc is None:
                    note = f"[Document '{safe_name}' ({mime}) could not be downloaded from Telegram.]"
                    text = f"{text}\n\n{note}".strip() if text else note
                else:
                    media_dir = self.world.config.home / "media"
                    if self._legacy_media_replay(uid, being_id, raw_doc, caption, filename=safe_name):
                        self._advance_offset(uid + 1)
                        continue
                    safe_name = with_ending(safe_name, mime, raw_doc)
                    media_name = storage_basename(f"{receipt}_{safe_name}")
                    retry = same_download(media_dir / media_name, raw_doc)
                    media_path = save_download(media_dir, media_name, raw_doc, pending=pending)

                    # Copy into the target being's personal room/inbox so she can inspect it via room_file
                    room = BeingRoom(self.world.config.rooms_dir, being_id)
                    inbox_dir = room.root / "inbox"
                    room_name = save_download(
                        inbox_dir, safe_name, raw_doc, receipt=receipt, retry=retry, pending=pending,
                    ).name
                    rel_room_path = f"inbox/{room_name}"

                    with inspect_download(media_path, raw_doc) as source:
                        extracted = extract_document_text(source, mime_type=mime, max_chars=500_000)  # as much as `room_file` reads
                        rendered_pages = []
                        if extracted.get("kind") == "pdf" or media_path.suffix.lower() == ".pdf":
                            vis_info = find_pdf_visual_pages(source, max_pages=4)
                            sel_pages = vis_info.get("selected_pages") or []
                            rendered_pages = render_pdf_pages(source, sel_pages) if sel_pages else []
                    extracted_text = str(extracted.get("text") or "")
                    extracted_rel = ""
                    doc_lines = [
                        f"[Document attached: '{safe_name}' ({mime}, {len(raw_doc):,} bytes) — saved in your room at `{rel_room_path}`]"
                    ]
                    if extracted.get("ok") and extracted_text:
                        pages_info = f", {extracted['pages']} pages" if extracted.get("pages") else ""
                        unread = "\n\n...[truncated, the rest could not be read here]" if extracted.get("truncated") else ""
                        if len(extracted_text) <= 3200:
                            doc_lines.append(
                                f"Extracted content ({len(extracted_text):,} chars{pages_info}):\n"
                                f"{wrap_untrusted_document(safe_name, extracted_text + unread)}"
                            )
                        else:
                            # Save full extracted UTF-8 text alongside so she can read/search the entire document
                            copy = extracted_text.encode("utf-8")
                            cut = extracted.get("truncated") or len(copy) > BeingRoom.MAX_FILE_BYTES
                            if cut:  # a larger file could be read only in parts. The search in it knows the mark at the end
                                begin = copy[:BeingRoom.MAX_FILE_BYTES - 500].decode("utf-8", errors="ignore")
                                copy = (f"{begin}\n\n...[truncated, only the first {len(begin):,} characters are kept here. "
                                        f"The original is `{rel_room_path}`]").encode("utf-8")
                            txt_name = save_download(
                                inbox_dir, f"{Path(safe_name).stem}.extracted.txt", copy, receipt=receipt, retry=retry, pending=pending,
                            ).name
                            extracted_rel = f"inbox/{txt_name}"
                            saved = "partial extraction" if cut else "full text"
                            doc_lines.append(
                                f"Extracted preview ({len(extracted_text):,} chars extracted{pages_info}; "
                                f"{saved} saved at `{extracted_rel}` — use `room_file(action='read', path='{extracted_rel}')` "
                                f"or `room_file(action='read', path='{rel_room_path}')` to read more):\n"
                                f"{wrap_untrusted_document(safe_name, extracted_text[:3200] + chr(10) + '...[preview truncated]')}"
                            )
                    elif extracted.get("note"):
                        doc_lines.append(f"Note: {extracted['note']}")

                    attachments.append({
                        "kind": "document",
                        "mime_type": mime,
                        "path": str(media_path),
                        "room_path": rel_room_path,
                        "extracted_room_path": extracted_rel,
                        "filename": safe_name,
                        "size_bytes": len(raw_doc),
                        "extracted_chars": len(extracted_text),
                    })

                    # For PDFs, also attach visual page previews (prioritizing pages with images/diagrams/scans)
                    if extracted.get("kind") == "pdf" or media_path.suffix.lower() == ".pdf":
                        if rendered_pages:
                            shown_nums: list[str] = []
                            for rpage in rendered_pages[:4]:
                                pno = int(rpage["page"])
                                img_out = save_download(media_dir, f"{receipt}_pdf_p{pno}{rpage['ext']}", rpage["bytes"], pending=pending)
                                attachments.append({
                                    "kind": "image",
                                    "mime_type": rpage["mime_type"],
                                    "path": str(img_out),
                                    "filename": img_out.name,
                                    "pdf_page": pno,
                                })
                                shown_nums.append(str(pno))
                            tot = vis_info.get("total_pages") or extracted.get("pages")
                            tot_s = f" of {tot}" if tot else ""
                            all_vis = vis_info.get("visual_pages") or []
                            extra_vis = [str(p) for p in all_vis if str(p) not in shown_nums]
                            extra_hint = f" (additional pages with images/diagrams: {', '.join(extra_vis[:12])})" if extra_vis else ""
                            doc_lines.append(
                                f"Visual page previews attached as images: page(s) {', '.join(shown_nums)}{tot_s}{extra_hint}. "
                                f"To inspect any other page visually, call `room_file(action='view_page', path='{rel_room_path}', page=N)`."
                            )
                        else:
                            doc_lines.append(
                                f"Tip: call `room_file(action='view_page', path='{rel_room_path}', page=N)` if visual page rendering is installed."
                            )
                    doc_block = "\n".join(doc_lines)
                    text = f"{text}\n\n{doc_block}".strip() if text else doc_block

            reply_context = legacy_quote = None
            if isinstance(replied, dict):
                # Before bot-scoped caches, a reply was always rendered from
                # Telegram's quote, even when it included a message ID.
                legacy_quote = self._quote(replied.get("text") or replied.get("caption"))
                if address or reply_target in (being_id, ""):  # whom he names, he shows it himself, also if it stands between him and somebody else
                    part = msg.get("quote") or {}  # he has marked a part of a long letter
                    if part.get("is_manual") and part.get("text") and not quoted.startswith("[Forwarded. "):
                        quoted = part["text"]
                    if reply_target and reply_target != being_id:
                        name = self.world.names_of([reply_target])
                        his = store.telegram_letter("inbound", self._sent_key(chat_id, replied.get("message_id", 0)))
                        quoted = f"[{'Your creator to ' * bool(his)}{name}]\n" + (
                            re.sub(r"^\[message #\d+\] ", "", quoted.removeprefix(f"[{name}]\n")) or "(a message without words)")  # a number that she cannot look up
                        quoted = quoted.replace("saved in your room", f"saved in the room of {name}")
                    reply_context = self._quote(quoted) if replied.get("message_id") else legacy_quote
                    if replied.get("message_id") and not quoted and (replied.get("text") or replied.get("caption")):
                        reply_context = "(an older message, whose words are not at hand here)"
            elif (beside := msg.get("external_reply")) and not is_creator_command(text):  # he asks her about a message of another chat
                part, origin = msg.get("quote") or {}, beside.get("origin") or {"type": "hidden_user"}
                words = _rich_text(part.get("rich_texts") or part.get("text")) or "(a message without words, which you cannot see)"
                shown = words if (origin.get("sender_user") or {}).get("id") == msg["chat"]["id"] else wrap_untrusted_external(
                    "telegram:quoted", f"Written by {self._forwarded_author({'forward_origin': origin})}\n\n{words}")
                text = f"{text}\n\n[Creator answers this message from another chat]\n{self._dated(shown, origin)}".strip()

            if address and not text and not attachments:
                if not reply_context:
                    self._refuse(uid, chat_id, f"This message holds only a name. What you forward together with it goes to {self.world.names_of([being_id])}. "
                                               "Your own words have to stand in the same message as the name.")
                    continue
                text = "[Creator shows you this message]"

            bot = self._current_token().rpartition(":")[0]

            def claim_command() -> str:
                if store.kv_get("telegram_offset_bot", bot) != bot:
                    raise _PairingChanged("Telegram bot changed during command")
                if (int(store.kv_get("telegram_offset", 0) or 0) > uid
                        or self.world.config.telegram_voice_receipt == route_id):
                    raise _CommandReplay()
                old = store.kv_get(f"telegram_legacy_batch:{bot}", {}).get(str(uid))
                if old and old == hashlib.sha256(
                    json.dumps(original or upd, sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest():
                    raise _CommandReplay("This command may have run before the upgrade. Please send it again if needed.")
                # For example the second half of a double tap. It must not answer what has come in between.
                chat, number = store.kv_get("telegram_last_cu_message") or ("", 0)
                if (command_in(text) in ("/allow_computer", "/approve_computer", "/deny_computer")
                        and chat == f"{bot}:{chat_id}" and (msg.get("message_id") or 0) < number):
                    raise _CommandReplay("You sent this before you could read the last question about Computer Use, so it changes nothing.")
                waited = time.time() - (msg.get("date") or time.time())
                if command_in(text) in ("/allow_computer", "/approve_computer") and waited > 900:  # somebody else may sit there by now
                    raise _CommandReplay(f"You sent this {waited / 3600:.1f} hours ago, and it has reached this home only now. So nobody has got access to the computer. "
                                         "Send it again if you want to allow it now.")
                self._advance_offset(uid + 1)
                return route_id

            # An earlier build may have read it and not told Telegram so. Then it is recognized by its words.
            known = store.query_one("SELECT 1 FROM messages WHERE telegram_update_id=? AND substr(content, 1, length(?))=?", (uid, text, text))
            try:
                res = self.world.handle_creator_input(
                    caption_command or (text if known or is_creator_command(text) else self._dated(text, msg)),
                    reply_context=reply_context,
                    legacy_reply_context=legacy_quote,
                    being_id=being_id,
                    channel=channel,
                    wake_async=True,
                    attachments=attachments or None,
                    telegram_update_id=uid,
                    telegram_context=telegram_context,
                    owner_text=text if (msg.get("text") and not author and not msg.get("via_bot")
                                        and not msg.get("forward_date") and not msg.get("forward_origin") and not attachments) else "",
                    claim_telegram_command=claim_command,
                    pending_downloads=pending,
                    delivery_current=self._delivery_current,
                    advance_telegram_offset=uid + 1,
                    reply_later=partial(copy_context().run, self._send_notice, chat_id),
                    addressed=bool(address or reply_target),
                )
            except _CommandReplay as replay:
                if str(replay):
                    self._refuse(uid, chat_id, str(replay))
                self._advance_offset(uid + 1)
                continue
            if res.get("task_receipt"):
                self._send_notice(chat_id, res["task_receipt"]["ack"])
            if (res.get("command") or not res.get("ok")) and int(store.kv_get("telegram_offset", 0) or 0) <= uid:
                self._advance_offset(uid + 1)
            if caption_command and res.get("command") and not res.get("reply"):  # `/dream` answers only when it is done
                self._send_notice(chat_id, "Attachment not delivered. Send it separately.")
            if res.get("reply"):
                note = "\nAttachment not delivered. Send it separately." if caption_command else ""
                number = self._send_notice(chat_id, res["reply"] + note)
                if res.get("asks_again"):
                    store.kv_set("telegram_last_cu_message", [f"{bot}:{chat_id}", number])
            if not res.get("duplicate"):
                handled += 1
        return handled

    def _report(self, token: str, problem: str, meaning: str = "", *, kind: str = "") -> None:
        """For the page, and once for the log: it is tried again all the time. The words of one `kind` can change from one attempt to the next."""
        self._last_poll = token, problem
        if (token, kind or problem) not in self._told_problems:
            self._told_problems.add((token, kind or problem))
            log.warning("Telegram hands out no messages: %s%s", problem, meaning)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()

        def _loop() -> None:
            token, failing_since = "", None
            while not self._stop.is_set():
                pause = 4.0  # after an error, or without a token: one may still be set later
                try:
                    self.world.config.refresh()  # the heartbeat may be busy with a waking for minutes
                    token = self.world.config.get_telegram_token()
                    if problem := wrong_setting(token, str(self.world.config.telegram_chat_id or "").strip()):
                        self._report(token, problem)
                    else:
                        self.deliver_pending()
                        more = self.poll_once()
                        if token and self._last_poll[1]:
                            log.warning("Telegram hands out messages again.")
                        self._last_poll = token, ""
                        self._told_problems.clear()  # if one of them comes back, that is news
                        if self.enabled:
                            pause = 0.0 if more else 1.0
                    failing_since = None
                except Exception as exc:
                    log.debug("Telegram poll error: %s", exc)
                    failing_since = failing_since or time.monotonic()  # which stands still while the computer sleeps
                    if isinstance(exc, urllib.error.HTTPError) and _is_permanent(exc):
                        self._report(token, self._error_text(exc), ". 401 and 404 mean that it does not know the token of the bot.")
                        failing_since = None
                    elif time.monotonic() - failing_since > OUT_OF_REACH_AFTER:
                        self._report(token, f"Every attempt of the last ten minutes has failed: {self._error_text(exc)}",
                                     ". Is this computer online? Behind a proxy the home needs HTTPS_PROXY in its environment.", kind="out of reach")
                self._stop.wait(pause)

        self._thread = threading.Thread(target=_loop, name="anima-telegram", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)
