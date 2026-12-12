"""Tests for Google Cloud Chirp 3 HD TTS engine: dual-key rotation, free-tier cap, caching, and language detection."""

from __future__ import annotations

import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from anima.config import Config
from anima.store import Store
from anima.tts import TTSEngine, TTSError, detect_language_code, normalize_voice_name, strip_markdown_for_speech


def test_language_detection_and_cleaning() -> None:
    assert detect_language_code("Привіт! Це мій голос українською.") == "uk-UA"
    assert detect_language_code("Hello, this is an English sentence.") == "en-US"
    assert detect_language_code("¡Hola! ¿Cómo estás hoy?") == "es-ES"
    assert normalize_voice_name("uk-UA-Chirp3-HD-Aoede") == "Aoede"
    assert normalize_voice_name("leda") == "Leda"
    assert strip_markdown_for_speech("**Hello** `world` [link](https://example.com)") == "Hello world link"


def test_dual_key_rotation_and_monthly_free_cap(tmp_path: Path) -> None:
    keys_seen: list[str] = []

    class FakeTTS(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            key = self.headers.get("X-Goog-Api-Key", "")
            keys_seen.append(key)
            length = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            audio = b"FAKE_OGG_AUDIO_" + req["voice"]["name"].encode("utf-8")
            body = json.dumps({"audioContent": base64.b64encode(audio).decode("ascii")}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), FakeTTS)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        cfg = Config(
            home=tmp_path,
            google_tts_api_key="KEY_A",
            google_tts_api_key_2="KEY_B",
            tts_monthly_char_cap_per_key=40,
        )
        store = Store(cfg.db_path)
        engine = TTSEngine(store, cfg, api_url=f"http://127.0.0.1:{port}/v1/text:synthesize")

        # First call fits inside KEY_A (30 chars <= 40 cap)
        r1 = engine.synthesize("Привіт, це перший тестовий рядок!", audio_encoding="OGG_OPUS", cache_id="m1")
        assert r1["slot"] == "key1"
        assert r1["voice"] == "uk-UA-Chirp3-HD-Leda"
        assert keys_seen[-1] == "KEY_A"

        # Second call exceeds KEY_A remaining cap -> automatically rotates to KEY_B!
        r2 = engine.synthesize("Привіт, це другий тестовий рядок!", voice_name="Aoede", audio_encoding="MP3", cache_id="m2")
        assert r2["slot"] == "key2"
        assert r2["voice"] == "uk-UA-Chirp3-HD-Aoede"
        assert keys_seen[-1] == "KEY_B"

        # Cache hit does not make a network call or burn quota
        before = len(keys_seen)
        r1_cached = engine.synthesize("Привіт, це перший тестовий рядок!", audio_encoding="OGG_OPUS", cache_id="m1")
        assert r1_cached["cached"] is True
        assert len(keys_seen) == before

        # Third call exceeds both keys' caps -> stops safely at $0
        with pytest.raises(TTSError, match="Monthly free-tier TTS safety cap"):
            engine.synthesize("Цей рядок уже перевищує ліміт обох ключів.", audio_encoding="MP3")
        store.close()
    finally:
        srv.shutdown()
        srv.server_close()
