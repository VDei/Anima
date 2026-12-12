"""Google Cloud Text-to-Speech (Chirp 3 HD) engine for Anima.

Pure stdlib implementation supporting:
- Multi-key automatic failover & rotation (`GOOGLE_TTS_API_KEY`, `GOOGLE_TTS_API_KEY_2`, ...)
- Hard monthly free-tier character cap per key (default 900,000 chars/key/month, safely under
  Google's 1,000,000 free Chirp 3 HD monthly allowance — guaranteed $0/month)
- Automatic language matching (`uk-UA`, `en-US`, `es-ES`, etc.) paired with each being's
  chosen Chirp 3 HD voice persona (30 voices available)
- Both MP3 (Web UI playback) and OGG_OPUS (native Telegram `sendVoice` bubbles)
"""

from __future__ import annotations

import base64
import json
import logging
import re
import ssl
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import Config
from .store import Store

log = logging.getLogger("anima.tts")

TTS_URL = "https://texttospeech.googleapis.com/v1/text:synthesize"
MAX_CHUNK_BYTES = 4500

CHIRP3_VOICES = (
    "Achernar", "Achird", "Algenib", "Algieba", "Alnilam", "Aoede", "Autonoe",
    "Callirrhoe", "Charon", "Despina", "Enceladus", "Erinome", "Fenrir", "Gacrux",
    "Iapetus", "Kore", "Laomedeia", "Leda", "Orus", "Puck", "Pulcherrima",
    "Rasalgethi", "Sadachbia", "Sadaltager", "Schedar", "Sulafat", "Umbriel",
    "Vindemiatrix", "Zephyr", "Zubenelgenubi",
)

_VOICE_LOOKUP = {v.lower(): v for v in CHIRP3_VOICES}


def normalize_voice_name(raw: str | None, default: str = "Leda") -> str:
    if not raw:
        return default
    cleaned = raw.strip()
    # Allow full Google voice name like "uk-UA-Chirp3-HD-Leda"
    if "-Chirp3-HD-" in cleaned:
        cleaned = cleaned.split("-Chirp3-HD-", 1)[1].strip()
    return _VOICE_LOOKUP.get(cleaned.lower(), default)


def detect_language_code(text: str, default: str = "uk-UA") -> str:
    """Detect speech language code from text script/diacritics."""
    if not text:
        return default
    cyr = sum(1 for ch in text if "\u0400" <= ch <= "\u04ff")
    lat = sum(1 for ch in text if ("a" <= ch.lower() <= "z") or ch in "áéíóúüñ¿¡")
    if cyr > lat:
        # Distinguish Ukrainian-specific letters vs general Cyrillic
        if any(ch in text.lower() for ch in ("і", "ї", "є", "ґ")):
            return "uk-UA"
        if any(ch in text.lower() for ch in ("ы", "э", "ъ", "ё")):
            return "ru-RU"
        return "uk-UA"
    if lat > 0:
        if any(ch in text.lower() for ch in ("¿", "¡", "ñ", "á", "é", "í", "ó", "ú")):
            return "es-ES"
        return "en-US"
    return default


def strip_markdown_for_speech(text: str) -> str:
    """Clean Markdown symbols so TTS reads natural speech instead of punctuation."""
    s = re.sub(r"```.*?```", " ", text, flags=re.DOTALL)
    s = re.sub(r"`([^`]+)`", r"\1", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"[*_~#>]+", "", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def split_chunks(text: str, max_bytes: int = MAX_CHUNK_BYTES) -> list[str]:
    cleaned = strip_markdown_for_speech(text)
    if not cleaned:
        return []
    if len(cleaned.encode("utf-8")) <= max_bytes:
        return [cleaned]
    chunks: list[str] = []
    cur = ""
    for sent in re.split(r"(?<=[.!?…])\s+", cleaned):
        if not sent:
            continue
        candidate = f"{cur} {sent}".strip() if cur else sent
        if len(candidate.encode("utf-8")) <= max_bytes:
            cur = candidate
        else:
            if cur:
                chunks.append(cur)
            if len(sent.encode("utf-8")) <= max_bytes:
                cur = sent
            else:
                # Hard-wrap extra-long sentence on word boundaries
                buf = ""
                for word in sent.split():
                    cand2 = f"{buf} {word}".strip() if buf else word
                    if len(cand2.encode("utf-8")) <= max_bytes:
                        buf = cand2
                    else:
                        if buf:
                            chunks.append(buf)
                        buf = word
                cur = buf
    if cur:
        chunks.append(cur)
    return chunks


class TTSError(RuntimeError):
    pass


class TTSEngine:
    """Manages Chirp 3 HD synthesis with dual-key failover, free-tier caps, and local audio cache."""

    def __init__(self, store: Store, config: Config, *, api_url: str = TTS_URL) -> None:
        self.store = store
        self.config = config
        self.api_url = api_url
        self.cache_dir = config.home / "tts-cache"

    def _month_key(self) -> str:
        return f"tts_usage:{datetime.now(timezone.utc).strftime('%Y-%m')}"

    def monthly_usage(self) -> dict[str, int]:
        raw = self.store.kv_get(self._month_key(), {})
        if not isinstance(raw, dict):
            return {}
        return {str(k): int(v) for k, v in raw.items() if isinstance(v, (int, float))}

    def _record_usage(self, slot: str, chars: int) -> None:
        key = self._month_key()
        usage = self.monthly_usage()
        usage[slot] = int(usage.get(slot, 0)) + int(chars)
        self.store.kv_set(key, usage)

    def status(self) -> dict[str, Any]:
        keys = self.config.get_google_tts_keys()
        usage = self.monthly_usage()
        cap = int(self.config.tts_monthly_char_cap_per_key)
        slots = []
        for idx, (label, _) in enumerate(keys):
            used = int(usage.get(label, 0))
            slots.append({
                "slot": label,
                "used_chars": used,
                "cap_chars": cap,
                "remaining_chars": max(0, cap - used),
            })
        return {
            "configured": bool(keys),
            "keys_count": len(keys),
            "voice_default": self.config.tts_voice,
            "telegram_voice": bool(self.config.tts_telegram_voice),
            "slots": slots,
            "total_remaining_chars": sum(s["remaining_chars"] for s in slots),
        }

    def _synthesize_chunk(
        self,
        api_key: str,
        *,
        text: str,
        language_code: str,
        voice_name: str,
        audio_encoding: str,
        timeout: float = 25.0,
    ) -> bytes:
        full_voice = f"{language_code}-Chirp3-HD-{voice_name}"
        payload = json.dumps({
            "input": {"text": text},
            "voice": {"languageCode": language_code, "name": full_voice},
            "audioConfig": {"audioEncoding": audio_encoding},
        }, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.api_url,
            data=payload,
            headers={"X-Goog-Api-Key": api_key, "Content-Type": "application/json"},
            method="POST",
        )
        handlers: list[Any] = []
        if "127.0.0.1" in self.api_url or "localhost" in self.api_url:
            handlers.append(urllib.request.ProxyHandler({}))
        if self.api_url.startswith("https://"):
            handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
        opener = urllib.request.build_opener(*handlers)
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        b64 = data.get("audioContent")
        if not b64:
            raise TTSError("Google TTS returned empty audioContent")
        return base64.b64decode(b64)

    def synthesize(
        self,
        text: str,
        *,
        voice_name: str | None = None,
        audio_encoding: str = "MP3",
        language_code: str | None = None,
        cache_id: str | None = None,
    ) -> dict[str, Any]:
        """Synthesize text to audio bytes (MP3 or OGG_OPUS), rotating keys within free caps."""
        ext = "ogg" if audio_encoding == "OGG_OPUS" else "mp3"
        if cache_id:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            cached = self.cache_dir / f"{cache_id}.{ext}"
            if cached.exists() and cached.stat().st_size > 0:
                return {"audio": cached.read_bytes(), "encoding": audio_encoding, "cached": True, "path": str(cached)}

        keys = self.config.get_google_tts_keys()
        if not keys:
            raise TTSError("No Google Cloud TTS key configured (set GOOGLE_TTS_API_KEY in .env or Settings).")

        chunks = split_chunks(text)
        if not chunks:
            raise TTSError("Nothing to speak after cleaning text.")
        # For OGG_OPUS (Telegram voice notes), keep single-container synthesis cleanly within limit
        if audio_encoding == "OGG_OPUS" and len(chunks) > 1:
            chunks = [chunks[0]]

        total_chars = sum(len(c) for c in chunks)
        cap = int(self.config.tts_monthly_char_cap_per_key)
        usage = self.monthly_usage()
        vname = normalize_voice_name(voice_name, default=self.config.tts_voice)
        lang = language_code or detect_language_code(chunks[0])

        # Select eligible keys still inside their guaranteed-free monthly cap
        eligible = [(slot, k) for slot, k in keys if int(usage.get(slot, 0)) + total_chars <= cap]
        if not eligible:
            raise TTSError(
                f"Monthly free-tier TTS safety cap reached ({cap:,} chars/key). "
                "Voice paused until next month to guarantee $0 cost."
            )

        last_err: Exception | None = None
        for slot, api_key in eligible:
            try:
                parts: list[bytes] = []
                for chunk in chunks:
                    parts.append(self._synthesize_chunk(
                        api_key,
                        text=chunk,
                        language_code=lang,
                        voice_name=vname,
                        audio_encoding=audio_encoding,
                    ))
                audio = b"".join(parts)
                self._record_usage(slot, total_chars)
                saved_path = ""
                if cache_id:
                    self.cache_dir.mkdir(parents=True, exist_ok=True)
                    dest = self.cache_dir / f"{cache_id}.{ext}"
                    dest.write_bytes(audio)
                    saved_path = str(dest)
                return {
                    "audio": audio,
                    "encoding": audio_encoding,
                    "voice": f"{lang}-Chirp3-HD-{vname}",
                    "slot": slot,
                    "chars": total_chars,
                    "cached": False,
                    "path": saved_path,
                }
            except urllib.error.HTTPError as exc:
                err_body = ""
                try:
                    err_body = exc.read(1024).decode("utf-8", errors="replace").strip()
                except Exception:
                    pass
                last_err = TTSError(f"Google TTS HTTP {exc.code} on {slot}: {err_body or exc.reason}")
                log.warning("%s — trying next key if available", last_err)
                continue
            except Exception as exc:
                last_err = TTSError(f"Google TTS error on {slot}: {exc}")
                log.warning("%s — trying next key if available", last_err)
                continue

        raise last_err or TTSError("Google TTS synthesis failed.")
