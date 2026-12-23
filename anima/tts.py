"""Google Cloud Text-to-Speech (Chirp 3 HD) engine for Anima.

Pure stdlib implementation supporting:
- Multi-key automatic failover & rotation (`GOOGLE_TTS_API_KEY`, `GOOGLE_TTS_API_KEY_2`, ...)
- Hard monthly free-tier character cap per key (default 900,000 chars/key/month, safely under
  Google's 1,000,000 free Chirp 3 HD monthly allowance — guaranteed $0/month)
- Improved script + stopword language matching (`uk-UA`, `ru-RU`, `en-US`, `es-ES`, `de-DE`,
  `fr-FR`, `pl-PL`) paired with each being's chosen Chirp 3 HD voice persona (30 voices)
- Configurable speaking rate (`tts_speaking_rate`, 0.25..2.0)
- Full-length synthesis for both MP3 (Web UI) and OGG_OPUS (Telegram `sendVoice` — merges
  multi-chunk OGG via ffmpeg when available or returns sequential `audio_parts` so long
  messages are never silently truncated)
- Atomic content+parameter-hashed caching and strict no-redirect HTTP protection for API keys
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import shutil
import ssl
import subprocess
import tempfile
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

_UK_WORDS = frozenset({
    "що", "це", "але", "вже", "дуже", "дякую", "привіт", "мене", "тебе", "зараз",
    "тут", "може", "трохи", "також", "якщо", "щоб", "вона", "вони", "будь", "ласка",
    "добре", "так", "ні", "коли", "чому", "треба", "буде", "має", "його", "її",
})
_RU_WORDS = frozenset({
    "что", "это", "очень", "привет", "спасибо", "сейчас", "может", "также", "если",
    "чтобы", "она", "они", "здесь", "хорошо", "когда", "почему", "нужно", "будет",
    "его", "пожалуйста", "тоже", "просто", "можно", "дела",
})
_ES_WORDS = frozenset({
    "hola", "gracias", "como", "cómo", "estás", "esta", "está", "esto", "para", "pero",
    "porque", "por", "con", "una", "uno", "los", "las", "del", "que", "qué", "hoy",
    "muy", "bien", "todo", "quiero", "puedo", "también", "buenos", "días",
})
_FR_WORDS = frozenset({
    "bonjour", "merci", "beaucoup", "salut", "avec", "pour", "dans", "mais", "pas",
    "une", "les", "des", "est", "sont", "cette", "tout", "bien", "très", "aussi",
    "vous", "nous",
})
_DE_WORDS = frozenset({
    "hallo", "danke", "schön", "bitte", "und", "oder", "nicht", "ich", "du", "wir",
    "sie", "das", "der", "die", "ein", "eine", "ist", "sind", "mit", "für", "auch", "wie",
})
_PL_WORDS = frozenset({
    "cześć", "dziękuję", "proszę", "jest", "nie", "tak", "jak", "się", "że", "dla",
    "ale", "już", "bardzo", "też", "może", "tutaj", "dobrze",
})


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so X-Goog-Api-Key is never leaked to a redirected host."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"Blocked HTTP {code} redirect to protect TTS API credentials",
            headers,
            fp,
        )


def normalize_voice_name(raw: str | None, default: str = "Leda") -> str:
    if not raw:
        return default
    cleaned = raw.strip()
    # Allow full Google voice name like "uk-UA-Chirp3-HD-Leda"
    if "-Chirp3-HD-" in cleaned:
        cleaned = cleaned.split("-Chirp3-HD-", 1)[1].strip()
    return _VOICE_LOOKUP.get(cleaned.lower(), default)


def clamp_speaking_rate(raw: Any, default: float = 1.0) -> float:
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    if val != val:  # NaN guard
        return default
    return round(max(0.25, min(2.0, val)), 2)


def strip_markdown_for_speech(text: str) -> str:
    """Clean Markdown symbols and raw URLs so TTS reads natural speech instead of punctuation."""
    s = re.sub(r"```.*?```", " ", text, flags=re.DOTALL)
    s = re.sub(r"`([^`]+)`", r"\1", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"https?://\S+", " ", s)
    s = re.sub(r"[*_~#>]+", "", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def detect_language_code(text: str, default: str = "uk-UA") -> str:
    """Detect Google Chirp 3 HD language code accurately from script, diacritics, and stopwords."""
    if not text:
        return default
    cleaned = strip_markdown_for_speech(text)
    if not cleaned:
        return default
    low = cleaned.lower()
    cyr = sum(1 for ch in low if "\u0400" <= ch <= "\u04ff")
    lat = sum(1 for ch in low if ("a" <= ch <= "z") or ch in "áéíóúüñ¿¡äöüßçœêèàâîôûłąęśćżźń")
    words = set(re.findall(r"[^\W\d_]+", low, flags=re.UNICODE))

    if cyr >= lat and cyr > 0:
        uk_chars = sum(1 for ch in low if ch in "іїєґ")
        ru_chars = sum(1 for ch in low if ch in "ыэъё")
        if uk_chars > ru_chars:
            return "uk-UA"
        if ru_chars > uk_chars:
            return "ru-RU"
        uk_hits = len(words & _UK_WORDS)
        ru_hits = len(words & _RU_WORDS)
        if ru_hits > uk_hits:
            return "ru-RU"
        return "uk-UA"

    if lat > 0:
        if any(ch in low for ch in "łąęśćżźń"):
            return "pl-PL"
        if "ß" in low:
            return "de-DE"
        if any(ch in low for ch in "¿¡ñ"):
            return "es-ES"
        if any(ch in low for ch in "çœ"):
            return "fr-FR"
        scores = {
            "pl-PL": len(words & _PL_WORDS),
            "de-DE": len(words & _DE_WORDS) + (1 if any(ch in low for ch in "äöü") and len(words & _DE_WORDS) >= 1 else 0),
            "es-ES": len(words & _ES_WORDS) + (1 if any(ch in low for ch in "áéíóú") and len(words & _ES_WORDS) >= 1 else 0),
            "fr-FR": len(words & _FR_WORDS) + (1 if any(ch in low for ch in "àâèêîôûé") and len(words & _FR_WORDS) >= 1 else 0),
        }
        best_lang, best_score = max(scores.items(), key=lambda kv: kv[1])
        if best_score >= 2:
            return best_lang
        return "en-US"

    return default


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
                # Hard-wrap extra-long sentence on word boundaries (or bytes if a single token exceeds max_bytes)
                buf = ""
                for word in sent.split():
                    cand2 = f"{buf} {word}".strip() if buf else word
                    if len(cand2.encode("utf-8")) <= max_bytes:
                        buf = cand2
                    else:
                        if buf:
                            chunks.append(buf)
                        if len(word.encode("utf-8")) <= max_bytes:
                            buf = word
                        else:
                            # Slice oversized unbroken token safely on char boundary
                            piece = ""
                            for ch in word:
                                if len((piece + ch).encode("utf-8")) > max_bytes:
                                    if piece:
                                        chunks.append(piece)
                                    piece = ch
                                else:
                                    piece += ch
                            buf = piece
                cur = buf
    if cur:
        chunks.append(cur)
    return chunks


def _concat_ogg_with_ffmpeg(parts: list[bytes]) -> bytes | None:
    """Remux multiple OGG_OPUS chunks into one valid OGG container if ffmpeg is installed."""
    if len(parts) <= 1:
        return parts[0] if parts else b""
    ffmpeg_exe = shutil.which("ffmpeg")
    if not ffmpeg_exe:
        try:
            import imageio_ffmpeg  # type: ignore[import-not-found]
            ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            ffmpeg_exe = None
    if not ffmpeg_exe:
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="anima-ogg-") as td:
            td_path = Path(td)
            list_lines: list[str] = []
            for idx, chunk in enumerate(parts):
                p = td_path / f"part_{idx:03d}.ogg"
                p.write_bytes(chunk)
                list_lines.append(f"file '{p.name}'")
            (td_path / "list.txt").write_text("\n".join(list_lines) + "\n", encoding="utf-8")
            out_path = td_path / "merged.ogg"
            proc = subprocess.run(
                [ffmpeg_exe, "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", "list.txt", "-c", "copy", str(out_path)],
                cwd=str(td_path),
                capture_output=True,
                timeout=30,
            )
            if proc.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0:
                return out_path.read_bytes()
    except Exception as exc:
        log.debug("ffmpeg OGG concat unavailable or failed: %s", exc)
    return None


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
        os.replace(tmp_path, dest)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


class TTSError(RuntimeError):
    pass


class TTSEngine:
    """Manages Chirp 3 HD synthesis with dual-key failover, free-tier caps, and parameter-safe audio cache."""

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
        for label, _ in keys:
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
            "voice_mode": self.config.tts_voice_mode,
            "speaking_rate": clamp_speaking_rate(getattr(self.config, "tts_speaking_rate", 1.0)),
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
        speaking_rate: float = 1.0,
        timeout: float = 25.0,
    ) -> bytes:
        full_voice = f"{language_code}-Chirp3-HD-{voice_name}"
        audio_cfg: dict[str, Any] = {"audioEncoding": audio_encoding}
        rate = clamp_speaking_rate(speaking_rate)
        if rate != 1.0:
            audio_cfg["speakingRate"] = rate
        payload = json.dumps({
            "input": {"text": text},
            "voice": {"languageCode": language_code, "name": full_voice},
            "audioConfig": audio_cfg,
        }, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.api_url,
            data=payload,
            headers={"X-Goog-Api-Key": api_key, "Content-Type": "application/json"},
            method="POST",
        )
        handlers: list[Any] = [_NoRedirectHandler()]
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

    def _cache_stem(
        self,
        cache_id: str | None,
        *,
        voice_name: str,
        language_code: str,
        speaking_rate: float,
        audio_encoding: str,
        cleaned_text: str,
    ) -> str:
        sig = f"{voice_name}|{language_code}|{speaking_rate:.2f}|{audio_encoding}|{cleaned_text}"
        digest = hashlib.sha256(sig.encode("utf-8")).hexdigest()[:16]
        if cache_id:
            safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(cache_id).strip())[:48]
            return f"{safe_id}_{digest}"
        return f"tts_{digest}"

    def synthesize(
        self,
        text: str,
        *,
        voice_name: str | None = None,
        audio_encoding: str = "MP3",
        language_code: str | None = None,
        speaking_rate: float | None = None,
        cache_id: str | None = None,
    ) -> dict[str, Any]:
        """Synthesize text to audio bytes (MP3 or OGG_OPUS), rotating keys within free caps.

        For multi-chunk OGG_OPUS messages, merges chunks via ffmpeg when available or returns
        `audio_parts` (list[bytes]) so callers can deliver every part sequentially without truncation.
        """
        chunks = split_chunks(text)
        if not chunks:
            raise TTSError("Nothing to speak after cleaning text.")

        ext = "ogg" if audio_encoding == "OGG_OPUS" else "mp3"
        vname = normalize_voice_name(voice_name, default=self.config.tts_voice)
        lang = language_code or detect_language_code(" ".join(chunks))
        rate = clamp_speaking_rate(
            self.config.tts_speaking_rate if speaking_rate is None else speaking_rate
        )
        cleaned_full = " ".join(chunks)
        stem = self._cache_stem(
            cache_id,
            voice_name=vname,
            language_code=lang,
            speaking_rate=rate,
            audio_encoding=audio_encoding,
            cleaned_text=cleaned_full,
        )

        # Check parameter-keyed cache (supports single file or multi-part manifest)
        cached_single = self.cache_dir / f"{stem}.{ext}"
        cached_manifest = self.cache_dir / f"{stem}.parts.json"
        if cached_single.exists() and cached_single.stat().st_size > 0:
            raw_bytes = cached_single.read_bytes()
            return {
                "audio": raw_bytes,
                "audio_parts": [raw_bytes],
                "encoding": audio_encoding,
                "voice": f"{lang}-Chirp3-HD-{vname}",
                "speaking_rate": rate,
                "cached": True,
                "path": str(cached_single),
            }
        if cached_manifest.exists():
            try:
                part_names = json.loads(cached_manifest.read_text(encoding="utf-8"))
                if isinstance(part_names, list) and part_names:
                    loaded_parts = [(self.cache_dir / p).read_bytes() for p in part_names]
                    if all(loaded_parts):
                        return {
                            "audio": loaded_parts[0],
                            "audio_parts": loaded_parts,
                            "encoding": audio_encoding,
                            "voice": f"{lang}-Chirp3-HD-{vname}",
                            "speaking_rate": rate,
                            "cached": True,
                            "path": str(cached_manifest),
                        }
            except Exception:
                pass

        keys = self.config.get_google_tts_keys()
        if not keys:
            raise TTSError("No Google Cloud TTS key configured (set GOOGLE_TTS_API_KEY in .env or Settings).")

        total_chars = sum(len(c) for c in chunks)
        cap = int(self.config.tts_monthly_char_cap_per_key)
        usage = self.monthly_usage()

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
                        speaking_rate=rate,
                    ))

                audio_parts: list[bytes]
                if audio_encoding == "OGG_OPUS" and len(parts) > 1:
                    merged = _concat_ogg_with_ffmpeg(parts)
                    if merged:
                        audio = merged
                        audio_parts = [merged]
                    else:
                        audio = parts[0]
                        audio_parts = parts
                else:
                    audio = b"".join(parts)
                    audio_parts = [audio]

                self._record_usage(slot, total_chars)
                saved_path = ""
                if len(audio_parts) == 1:
                    _atomic_write_bytes(cached_single, audio_parts[0])
                    saved_path = str(cached_single)
                else:
                    part_names = []
                    for idx, pbytes in enumerate(audio_parts):
                        pname = f"{stem}_p{idx:02d}.{ext}"
                        _atomic_write_bytes(self.cache_dir / pname, pbytes)
                        part_names.append(pname)
                    _atomic_write_bytes(cached_manifest, json.dumps(part_names).encode("utf-8"))
                    saved_path = str(cached_manifest)

                return {
                    "audio": audio,
                    "audio_parts": audio_parts,
                    "encoding": audio_encoding,
                    "voice": f"{lang}-Chirp3-HD-{vname}",
                    "speaking_rate": rate,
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
