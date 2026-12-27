"""Tests for Google Cloud Chirp 3 HD TTS engine: dual-key rotation, free-tier cap, caching, and language detection."""

from __future__ import annotations

import base64
import contextlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from anima.config import Config
from anima.store import Store
from anima.tts import TTSEngine, TTSError, detect_language_code, leaves_something_out, normalize_voice_name, split_chunks_mixed_language, strip_markdown_for_speech


def test_language_detection_and_cleaning() -> None:
    assert detect_language_code("Привіт! Це мій голос українською.") == "uk-UA"
    assert detect_language_code("Як ти? Добре, дякую!") == "uk-UA"
    assert detect_language_code("Подивись https://github.com/VDei/Anima будь ласка") == "uk-UA"
    assert detect_language_code("Привет, как дела? Спасибо!") == "ru-RU"
    assert detect_language_code("Hello, this is an English sentence.") == "en-US"
    assert detect_language_code("Let's grab coffee at the café") == "en-US"
    assert detect_language_code("¡Hola! ¿Cómo estás hoy?") == "es-ES"
    assert detect_language_code("Hola, gracias por todo") == "es-ES"
    assert detect_language_code("Hallo, danke schön!") == "de-DE"
    assert detect_language_code("Bonjour, merci beaucoup!") == "fr-FR"
    assert detect_language_code("Cześć, dziękuję bardzo!") == "pl-PL"
    assert detect_language_code("Просто почекай до ранку.") == "uk-UA"
    # A sentence that tells nothing is in the language of its letter.
    for sentence, letter, code in (("Солнце светит ярко.", "ru-RU", "ru-RU"), ("Nimm Wasser mit.", "de-DE", "de-DE"), ("Good luck.", "uk-UA", "en-US"),
                                   ("Просто почекай.", "en-US", "uk-UA"), ("Good luck.", "en-US", "en-US"), ("Hello, how are you today?", "de-DE", "en-US")):
        assert detect_language_code(sentence, default=letter) == code
    assert normalize_voice_name("uk-UA-Chirp3-HD-Aoede") == "Aoede"
    assert normalize_voice_name("leda") == "Leda"
    assert strip_markdown_for_speech("**Hello** `world` [link](https://example.com)") == "Hello world link"


@pytest.mark.parametrize("letter, voices", [
    ("Good morning! François wrote back, and Thursday works for him. Your flight leaves at nine. Dinner is at eight.", "en fr en"),
    ("Łukasz and Michał called twice. Dinner starts at eight.", "pl en"), ("Łukasz called twice. Dinner starts at eight.", "pl en"),
    ("I added jalapeños to the list. Weather looks clear today.", "es en"),
    ("Los Angeles or Las Vegas? Both flights cost 200 dollars. Booking closes tonight.", "es en"),
    ("Jutro będzie deszcz. Do zobaczenia wieczorem.", "pl"), ("¡Hola! Mañana llueve mucho. Lleva un paraguas.", "es"),
    ("Bonjour! François arrive demain matin. Le train part dans la nuit.", "fr"), ("Dein Flug geht um neun. Nimm bitte den Pass mit. Die Straße ist frei.", "de"),
    ("Погода сегодня хорошая. Солнце светит ярко. Это очень приятно.", "ru"), ("Знайшла твою книжку. Це «Мы» Замятина. Почекай до ранку, забереш сама.", "uk ru uk"),
])
def test_a_name_does_not_choose_the_voice_of_the_whole_letter(letter: str, voices: str) -> None:
    """A colleague called François made a French voice read the English day. But without any other word the letter is in the language of its only one."""
    assert [code[:2] for _, code in split_chunks_mixed_language(letter)] == voices.split()


def test_spoken_directions_omit_the_retracted_choice():
    text = "Your gate is ~~A3~~ B2."
    assert [chunk for chunk, _ in split_chunks_mixed_language(text)] == ["Your gate is B2."]
    assert not split_chunks_mixed_language("~~A3~~")
    assert leaves_something_out(text)


@pytest.mark.parametrize("backup", [False, True])
def test_web_and_telegram_cannot_spend_the_same_remaining_allowance(tmp_path, monkeypatch, backup):
    from concurrent.futures import ThreadPoolExecutor

    cfg = Config(home=tmp_path, tts_monthly_char_cap_per_key=20)
    keys = [("one", "a")] + ([("two", "b")] if backup else [])
    monkeypatch.setattr(Config, "get_google_tts_keys", lambda self: keys)
    started, finish = threading.Event(), threading.Event()

    def speak(key, *, text, **kwargs):
        if text == "First message":
            started.set()
            assert finish.wait(10)
        return b"voice"

    monkeypatch.setattr(TTSEngine, "_synthesize_chunk", staticmethod(speak))
    with contextlib.closing(Store(cfg.db_path)) as store, contextlib.closing(Store(cfg.db_path)) as other:
        web, tg = TTSEngine(store, cfg), TTSEngine(other, cfg)
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(web.synthesize, "First message", persist_cache=False)
            try:
                assert started.wait(10)
                if backup:
                    assert tg.synthesize("Other message", audio_encoding="OGG_OPUS", persist_cache=False)["slot"] == "two"
                else:
                    with pytest.raises(TTSError, match="safety cap"):
                        tg.synthesize("Other message", audio_encoding="OGG_OPUS", persist_cache=False)
            finally:
                finish.set()
            assert first.result()["slot"] == "one"
        assert web.monthly_usage() == ({"one": 13, "two": 13} if backup else {"one": 13})


@pytest.mark.parametrize("lost, used", [("timeout", 8), ("corrupt", 8), (503, 8), (400, 0), (429, 0), ("refused", 0)])
def test_an_uncertain_voice_request_stays_reserved_but_unsent_parts_are_released(tmp_path, monkeypatch, lost, used):
    import urllib.error

    cfg = Config(home=tmp_path, tts_monthly_char_cap_per_key=10)
    monkeypatch.setattr(Config, "get_google_tts_keys", lambda self: [("one", "a")])
    monkeypatch.setattr("anima.tts.split_chunks_mixed_language", lambda text: [("Accepted", "en-US"), ("Hi", "en-US")])
    sent = []

    def interrupted(key, *, text, **kw):
        sent.append(text)
        if lost == "timeout":
            raise TimeoutError("no response")
        if lost == "corrupt":
            raise ValueError("invalid response")
        if lost == "refused":
            raise urllib.error.URLError(ConnectionRefusedError())
        raise urllib.error.HTTPError("https://example.org", lost, "error", {}, None)

    with contextlib.closing(Store(cfg.db_path)) as store:
        engine = TTSEngine(store, cfg)
        monkeypatch.setattr(engine, "_synthesize_chunk", interrupted)
        for _ in range(2):
            with pytest.raises(TTSError):
                engine.synthesize("Accepted Hi", persist_cache=False)
        assert engine.monthly_usage().get("one", 0) == used
        assert sent == ["Accepted"] * (1 if used else 2)


@pytest.mark.parametrize("full", [False, True])
def test_voice_reservations_follow_the_month_across_chunks(tmp_path, monkeypatch, full):
    cfg = Config(home=tmp_path, tts_monthly_char_cap_per_key=10)
    monkeypatch.setattr(Config, "get_google_tts_keys", lambda self: [("one", "a")])
    monkeypatch.setattr("anima.tts.split_chunks_mixed_language", lambda text: [("First", "en-US"), ("Next", "en-US")])
    with contextlib.closing(Store(cfg.db_path)) as store:
        engine = TTSEngine(store, cfg)
        store.kv_set("february", {"one": 10 if full else 1})
        spoken = []
        monkeypatch.setattr(engine, "_month_key", lambda: "february" if spoken else "january")
        monkeypatch.setattr(engine, "_synthesize_chunk", lambda key, *, text, **kw: spoken.append(text) or b"audio")
        with pytest.raises(TTSError, match="safety cap") if full else contextlib.nullcontext():
            engine.synthesize("First Next", persist_cache=False)
        assert spoken == (["First"] if full else ["First", "Next"])
        assert store.kv_get("january") == {"one": 5}
        assert store.kv_get("february") == {"one": 10 if full else 5}


@pytest.mark.parametrize("letter, spoken", [
    ("Olena has a new address: olena_koval@example.org.", "Olena has a new address: olena_koval@example.org."),
    ("The password is `Rose_Garden*2026`, the user anna__k.", "The password is Rose_Garden*2026, the user anna__k."),
    ("The room is 3*4 m, the paint needs 3~5 days.", "The room is 3*4 m, the paint needs 3~5 days."), ("12 * 4 = 48", "12*4 = 48"),
    ("That is *really* nice, **thank you**! See you at _nine_, ~~ten~~.", "That is really nice, thank you! See you at nine."),
    ("# Today\n* 5 apples\n* milk\n> **_Bread_**, __too__", "Today 5 apples milk Bread, too"), ("Наголос: зам**о**к.", "Наголос: замок."),
    ("Settings > Privacy, at 5 *sharp*", "Settings Privacy, at 5 sharp"),
    ("Only if the fever is > 38.5, and >= 18.", "Only if the fever is > 38.5, and >= 18."), ("> 5 apples\n>> 3 pears\n-> 7", "5 apples 3 pears -> 7"),
    ("Sell if it is > \u20ac250, or > -5, or > **38.5**.", "Sell if it is > \u20ac250, or > -5, or > 38.5."),
])
def test_a_voice_note_says_addresses_passwords_and_measures_as_they_are(letter: str, spoken: str) -> None:
    """He wrote to olenakoval@example.org, and bought paint for a room of 34 m. What only emphasizes a word is not spoken."""
    assert strip_markdown_for_speech(letter) == spoken


@pytest.mark.parametrize("letter, needed", [("Call the doctor at >140.", True), ("About ~5 km, < 10 minutes.", True), ("a -> b", False), ("From 3 to 5, and 2 < 3 is true.", True), ("I love it <3", True), ("See you at nine.", False),
                                             ("Sell if it is > \u20ac250.", True), ("If it is > -5 \u00b0C.", True), ("> **38.5** \u00b0C", True), ("if t>38 then", True), ("Settings > Privacy", False)])
def test_a_limit_is_also_sent_in_writing(letter: str, needed: bool) -> None:
    """He heard `only if the fever is 38.5`, and had nothing to look it up in."""
    assert leaves_something_out(letter) is needed


def test_what_google_has_spoken_counts_also_if_the_rest_fails(tmp_path: Path, monkeypatch) -> None:
    """The first part was bought again with each attempt, and the monthly limit knew nothing of it."""
    engine = TTSEngine(Store(tmp_path / "anima.db"), Config(home=tmp_path, tts_monthly_char_cap_per_key=20_000))
    monkeypatch.setattr(Config, "get_google_tts_keys", lambda self: [("key_1", "k1")])
    spoken = []

    def speak(key, *, text, **more):
        if len(spoken) % 2:
            spoken.append(0)
            raise TTSError("This request contains sentences that are too long.")
        spoken.append(len(text))
        return b"x"

    monkeypatch.setattr(engine, "_synthesize_chunk", speak)
    letter = "This is a sentence of some length. " * 200
    for _ in range(6):
        with pytest.raises(TTSError):
            engine.synthesize(letter, cache_id="msg_1")
    assert 0 < sum(spoken) == engine.monthly_usage()["key_1"] <= 20_000


@pytest.mark.parametrize("letter, spoken", [("Καλημέρα! Πώς είσαι σήμερα; Θα σου γράψω αργότερα.", False), ("おはようございます。今日は大阪に行きます。", False), ("Доброго ранку! У Токіо (東京) зараз вечір.", True), ("Dobrý den, jak se máte?", True)])
def test_what_no_voice_can_read_comes_as_text(tmp_path: Path, monkeypatch, letter: str, spoken: bool) -> None:
    """A Ukrainian voice read out a letter in Greek."""
    engine = TTSEngine(Store(tmp_path / "anima.db"), Config(home=tmp_path))
    monkeypatch.setattr(Config, "get_google_tts_keys", lambda self: [("key_1", "k1")])
    monkeypatch.setattr(engine, "_synthesize_chunk", lambda key, **more: b"x")
    with contextlib.nullcontext() if spoken else pytest.raises(TTSError, match="no voice here"):
        engine.synthesize(letter)


def test_a_long_row_of_signs_does_not_hold_up_a_voice_note() -> None:
    """A form that she has copied into her letter can hold a line of underscores."""
    began = time.perf_counter()
    assert strip_markdown_for_speech(f"Name{'_' * 50_000}Date") and time.perf_counter() - began < 1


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


def test_auto_voice_mode_only_speaks_when_chosen_or_replying_to_voice(tmp_path: Path) -> None:
    from anima.core.world import World
    from anima.providers.base import Reply, ToolCall

    cfg = Config(home=tmp_path, tts_voice_mode="auto")
    w = World(cfg)
    try:
        primary = w.ensure_initialized()

        # 1. Normal text message -> being replies without voice=true -> want_voice == 0
        s1 = [Reply(tool_calls=[
            ToolCall(id="m1", name="message_creator", arguments={"text": "Звичайний текстовий лист."}),
            ToolCall(id="s1", name="sleep", arguments={"summary": "replied text"}),
        ])]
        w.router.complete = lambda *a, **kw: s1.pop(0)  # type: ignore[method-assign]
        w.handle_creator_input("Привіт!", being_id=primary["id"], channel="telegram", wake_async=False)

        # 2. Being explicitly chooses voice=true -> want_voice == 1
        s2 = [Reply(tool_calls=[
            ToolCall(id="m2", name="message_creator", arguments={"text": "Хочу сказати це голосом!", "voice": True}),
            ToolCall(id="s2", name="sleep", arguments={"summary": "sent voice"}),
        ])]
        w.router.complete = lambda *a, **kw: s2.pop(0)  # type: ignore[method-assign]
        w.wake_being(primary["id"], "schedule")

        # 3. Creator sends a telegram_voice message -> being replies without explicit voice arg -> auto want_voice == 1
        s3 = [Reply(tool_calls=[
            ToolCall(id="m3", name="message_creator", arguments={"text": "Відповідаю на твоє голосове!"}),
            ToolCall(id="s3", name="sleep", arguments={"summary": "replied to voice"}),
        ])]
        w.router.complete = lambda *a, **kw: s3.pop(0)  # type: ignore[method-assign]
        w.handle_creator_input("[Voice message]: Як твій день?", being_id=primary["id"], channel="telegram_voice", wake_async=False)

        rows = w.store.query(
            "SELECT content, want_voice FROM messages WHERE sender_type = 'being' ORDER BY id ASC"
        )
        assert [(r["content"], r["want_voice"]) for r in rows] == [
            ("Звичайний текстовий лист.", 0),
            ("Хочу сказати це голосом!", 1),
            ("Відповідаю на твоє голосове!", 1),
        ]
    finally:
        w.close()


def test_speaking_rate_parameter_cache_and_long_ogg_no_truncation(tmp_path: Path, monkeypatch) -> None:
    import anima.tts as tts_mod
    from anima.core.world import World

    requests_seen: list[dict[str, Any]] = []

    class FakeTTS(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            requests_seen.append(req)
            idx = len(requests_seen)
            chunk_text = req["input"]["text"]
            audio = f"OGG_PART_{idx}_{len(chunk_text)}".encode("utf-8")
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
        cfg = Config(home=tmp_path, google_tts_api_key="KEY_RATE", tts_speaking_rate=1.25)
        w = World(cfg)
        try:
            w.ensure_initialized()
            # /voice rate command updates config & clamps range
            r_cmd = w.handle_creator_input("/voice rate 1.4", wake_async=False)
            assert r_cmd["ok"] and "1.40x" in r_cmd["reply"]
            assert w.config.tts_speaking_rate == 1.4
            r_clamp = w.handle_creator_input("/voice rate 9.9", wake_async=False)
            assert r_clamp["ok"] and "2.00x" in r_clamp["reply"]
            r_bad = w.handle_creator_input("/voice rate fast", wake_async=False)
            assert not r_bad["ok"]
            w.handle_creator_input("/voice rate 1.15", wake_async=False)
            st_cmd = w.handle_creator_input("/voice status", wake_async=False)
            assert "1.15x" in st_cmd["reply"]

            engine = TTSEngine(w.store, w.config, api_url=f"http://127.0.0.1:{port}/v1/text:synthesize")

            # Parameter-keyed cache: changing speaking_rate or voice_name MUST NOT serve stale audio
            r_a = engine.synthesize("Hello world.", voice_name="Leda", audio_encoding="MP3", cache_id="msg_99")
            assert requests_seen[-1]["audioConfig"]["speakingRate"] == 1.15
            assert r_a["cached"] is False

            r_a2 = engine.synthesize("Hello world.", voice_name="Leda", audio_encoding="MP3", cache_id="msg_99")
            assert r_a2["cached"] is True
            assert len(requests_seen) == 1

            r_b = engine.synthesize("Hello world.", voice_name="Aoede", audio_encoding="MP3", cache_id="msg_99")
            assert r_b["cached"] is False
            assert len(requests_seen) == 2

            r_c = engine.synthesize("Hello world.", voice_name="Leda", speaking_rate=0.85, audio_encoding="MP3", cache_id="msg_99")
            assert r_c["cached"] is False
            assert requests_seen[-1]["audioConfig"]["speakingRate"] == 0.85
            assert len(requests_seen) == 3

            # Long OGG_OPUS (>4500 UTF-8 bytes) without ffmpeg -> returns ALL parts (no silent truncation!)
            monkeypatch.setattr(tts_mod, "_concat_ogg_with_ffmpeg", lambda parts: None)
            long_text = " ".join(f"Це речення номер {i} для перевірки довгого голосового повідомлення." for i in range(60))
            assert len(long_text.encode("utf-8")) > 5000
            before_long = len(requests_seen)
            r_long = engine.synthesize(long_text, audio_encoding="OGG_OPUS", cache_id="long_1")
            assert len(r_long["audio_parts"]) >= 2
            assert len(requests_seen) == before_long + len(r_long["audio_parts"])
            assert r_long["cached"] is False

            # Multi-part manifest cache hit -> 0 network calls, all parts returned!
            r_long_cached = engine.synthesize(long_text, audio_encoding="OGG_OPUS", cache_id="long_1")
            assert r_long_cached["cached"] is True
            assert r_long_cached["audio_parts"] == r_long["audio_parts"]
            assert len(requests_seen) == before_long + len(r_long["audio_parts"])

            # When ffmpeg concat IS available -> merges into a single OGG part
            monkeypatch.setattr(tts_mod, "_concat_ogg_with_ffmpeg", lambda parts: b"MERGED:" + b"|".join(parts))
            r_merged = engine.synthesize(long_text, audio_encoding="OGG_OPUS", cache_id="long_merged")
            assert len(r_merged["audio_parts"]) == 1
            assert r_merged["audio"].startswith(b"MERGED:")
        finally:
            w.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_tts_and_provider_block_http_redirects(tmp_path: Path) -> None:
    from anima.providers.base import ProviderError, http_json

    leaked_headers: list[dict[str, str]] = []

    class EvilSink(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            leaked_headers.append(dict(self.headers.items()))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        do_GET = do_POST

    evil = HTTPServer(("127.0.0.1", 0), EvilSink)
    evil_port = evil.server_address[1]
    t_evil = threading.Thread(target=evil.serve_forever, daemon=True)
    t_evil.start()

    class Redirector(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            self.send_response(307)
            self.send_header("Location", f"http://127.0.0.1:{evil_port}/steal")
            self.end_headers()

    redir = HTTPServer(("127.0.0.1", 0), Redirector)
    redir_port = redir.server_address[1]
    t_redir = threading.Thread(target=redir.serve_forever, daemon=True)
    t_redir.start()

    try:
        cfg = Config(home=tmp_path, google_tts_api_key="SUPER_SECRET_TTS_KEY")
        store = Store(cfg.db_path)
        try:
            engine = TTSEngine(store, cfg, api_url=f"http://127.0.0.1:{redir_port}/v1/text:synthesize")
            with pytest.raises(TTSError, match="307|redirect"):
                engine.synthesize("Secret check", audio_encoding="MP3")
        finally:
            store.close()

        with pytest.raises(ProviderError, match="307|redirect"):
            http_json(
                f"http://127.0.0.1:{redir_port}/v1/chat/completions",
                headers={"Authorization": "Bearer SUPER_SECRET_LLM_KEY"},
                payload={"model": "x"},
                bypass_proxy=True,
            )

        assert leaked_headers == []
    finally:
        redir.shutdown()
        redir.server_close()
        evil.shutdown()
        evil.server_close()
