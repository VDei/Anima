"""Synthetic regression tests for the ANIMA upstream contribution patches (01..06).

Pure unittest + stdlib (uses cryptography/PyJWT only if available for JWKS OAuth tests).
Uses ONLY synthetic credentials, local mock HTTP servers, and temporary directories.
Zero external network calls, zero paid API calls, zero real OAuth or Telegram traffic.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from anima.channels.telegram import MAX_INCOMING_AUDIO_BYTES, TelegramBridge
from anima.config import Config
from anima.core.charter import build_system_prompt
from anima.core.episode import _scrub_web_tool_args
from anima.core.world import World
from anima.providers.base import ProviderError
from anima.providers.chatgpt import ChatGPTAuth, _SHA256_DER_PREFIX, _redact_text, complete_chatgpt
from anima.store import Store
from anima.tools import web
from anima.tools.output_buffer import OutputBuffer
from anima.tools.registry import ToolContext, execute_tool
from anima.tools.web import (
    UNTRUSTED_WEB_BANNER,
    _extract_tavily,
    _is_public_url,
    _read_bounded,
    contains_likely_secret,
    read_webpage,
    redact_all_secrets,
    scrub_url_credentials,
    web_search,
)
from anima.tts import (
    TTSEngine,
    clamp_speaking_rate,
    detect_language_code,
    split_chunks_mixed_language,
)
from anima.web.server import create_server

def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_int(n: int) -> str:
    return _b64u(n.to_bytes((n.bit_length() + 7) // 8, "big"))


def _make_stdlib_rsa_keypair() -> tuple[dict[str, str], int, int]:
    """Deterministic pure-stdlib RSA-1024 keypair for synthetic RS256 OAuth tests (zero external deps)."""
    def _is_prime(n: int) -> bool:
        if n < 2:
            return False
        for small in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37):
            if n == small:
                return True
            if n % small == 0:
                return False
        d, s = n - 1, 0
        while d % 2 == 0:
            d //= 2
            s += 1
        for a in (2, 3, 5, 7, 11, 13, 17):
            x = pow(a, d, n)
            if x in (1, n - 1):
                continue
            for _ in range(s - 1):
                x = pow(x, 2, n)
                if x == n - 1:
                    break
            else:
                return False
        return True

    def _next_prime(start: int) -> int:
        cand = start | 1
        while not _is_prime(cand):
            cand += 2
        return cand

    e = 65537
    p = _next_prime((3 << 510) + 0x123456789ABCDEF1)
    q = _next_prime((3 << 510) + 0xFEDCBA9876543213)
    n = p * q
    d = pow(e, -1, (p - 1) * (q - 1))
    jwk = {"kty": "RSA", "kid": "syn-kid-1", "use": "sig", "alg": "RS256", "n": _b64u_int(n), "e": _b64u_int(e)}
    return jwk, n, d


class _MockOAuthServer:
    def __init__(self) -> None:
        jwk, self._rsa_n, self._rsa_d = _make_stdlib_rsa_keypair()
        self.jwks = {"keys": [jwk]}
        self.token_counter = 0
        self.revoke_calls: list[dict[str, str]] = []
        self.revoke_status = 200
        self.token_scope = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
        self.exchange_gate: threading.Event | None = None
        self.exchange_entered: threading.Event | None = None
        self.lock = threading.Lock()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.port = self.srv.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def _mint_id_token(self, *, client_id: str, nonce: str | None) -> str:
        now = int(time.time())
        claims = {
            "iss": self.base,
            "aud": client_id,
            "sub": "syn-user-1",
            "email": "owner@example.test",
            "iat": now,
            "exp": now + 3600,
        }
        if nonce:
            claims["nonce"] = nonce
        header_b64 = _b64u(json.dumps({"alg": "RS256", "typ": "JWT", "kid": "syn-kid-1"}).encode("utf-8"))
        payload_b64 = _b64u(json.dumps(claims).encode("utf-8"))
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        k = (self._rsa_n.bit_length() + 7) // 8
        t = _SHA256_DER_PREFIX + hashlib.sha256(signing_input).digest()
        em = b"\x00\x01" + (b"\xff" * (k - len(t) - 3)) + b"\x00" + t
        sig = pow(int.from_bytes(em, "big"), self._rsa_d, self._rsa_n).to_bytes(k, "big")
        return f"{header_b64}.{payload_b64}.{_b64u(sig)}"

    def _make_handler(self):
        parent = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_GET(self):
                if self.path == "/jwks":
                    body = json.dumps(parent.jwks).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode("utf-8")
                form = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
                if self.path == "/token":
                    if parent.exchange_entered is not None:
                        parent.exchange_entered.set()
                    if parent.exchange_gate is not None:
                        parent.exchange_gate.wait(timeout=5.0)
                    with parent.lock:
                        parent.token_counter += 1
                        idx = parent.token_counter
                    cid = form.get("client_id", "oaiapp_syn_1")
                    payload = {
                        "access_token": f"syn_at_{idx}",
                        "refresh_token": f"syn_rt_{idx}",
                        "expires_in": 3600,
                        "scope": parent.token_scope,
                        "id_token": parent._mint_id_token(client_id=cid, nonce=None),
                    }
                    body = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/revoke":
                    with parent.lock:
                        parent.revoke_calls.append(form)
                        status = parent.revoke_status
                    body = b"" if status == 200 else json.dumps({"error": "server_error"}).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        return H

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class TestPatch01ChatGPTOAuth(unittest.TestCase):
    def test_cancel_old_attempt_does_not_clobber_newer_session(self):
        mock_srv = _MockOAuthServer()
        try:
            with tempfile.TemporaryDirectory() as td:
                home = Path(td)
                auth = ChatGPTAuth(
                    home,
                    issuer=mock_srv.base,
                    authorize_url=f"{mock_srv.base}/authorize",
                    token_url=f"{mock_srv.base}/token",
                    revoke_url=f"{mock_srv.base}/revoke",
                    jwks_url=f"{mock_srv.base}/jwks",
                    api_url=f"{mock_srv.base}/v1",
                )
                # Patch nonce verification on synthetic token helper by mocking _verify_id_token_with_jwks
                with mock.patch.object(
                    auth,
                    "_verify_id_token_with_jwks",
                    return_value={"sub": "syn-user-1", "email": "owner@example.test"},
                ):
                    att_a = auth.begin_oauth(open_browser=False, timeout=10.0)
                    qs_a = urllib.parse.parse_qs(urllib.parse.urlparse(att_a["url"]).query)
                    att_b = auth.begin_oauth(open_browser=False, timeout=10.0)
                    qs_b = urllib.parse.parse_qs(urllib.parse.urlparse(att_b["url"]).query)
                    self.assertTrue(att_b["submit_callback_url"](
                        f"{att_b['redirect_uri']}?code=code_b&client_id=oaiapp_syn_b&state={qs_b['state'][0]}"
                    ))
                    att_b["thread"].join(timeout=5.0)
                    self.assertTrue(auth.status()["connected"])
                    before_rec = auth._load()

                    # Now cancel older attempt A — MUST NOT touch session B or revoke anything!
                    att_a["cancel"]()
                    att_a["thread"].join(timeout=5.0)
                    after_rec = auth._load()
                    self.assertTrue(auth.status()["connected"])
                    self.assertEqual(before_rec["owner_attempt_id"], after_rec["owner_attempt_id"])
                    self.assertEqual(before_rec["access_token"], after_rec["access_token"])
                    self.assertEqual(mock_srv.revoke_calls, [])
                    # Also submitting A's callback must be rejected.
                    self.assertFalse(att_a["submit_callback_url"](
                        f"{att_a['redirect_uri']}?code=code_a&client_id=oaiapp_syn_a&state={qs_a['state'][0]}"
                    ))
        finally:
            mock_srv.close()

    def test_disconnect_failed_revoke_persists_warning(self):
        mock_srv = _MockOAuthServer()
        mock_srv.revoke_status = 500
        try:
            with tempfile.TemporaryDirectory() as td:
                home = Path(td)
                auth = ChatGPTAuth(
                    home,
                    issuer=mock_srv.base,
                    token_url=f"{mock_srv.base}/token",
                    revoke_url=f"{mock_srv.base}/revoke",
                    jwks_url=f"{mock_srv.base}/jwks",
                )
                auth._save({
                    "host_id": "urn:uuid:syn-host",
                    "client_id": "oaiapp_syn_1",
                    "access_token": "syn_at_old",
                    "refresh_token": "syn_rt_old",
                    "expires_at": time.time() + 3600,
                    "scope": "chatgpt.tokens.use.direct offline_access",
                    "subject": "syn-user-1",
                    "auth_epoch": 1,
                })
                res = auth.disconnect()
                self.assertTrue(res["ok"])
                self.assertFalse(res["revoked"])
                self.assertIn("500", res["revoke_error"])
                # Verify retry happened (1 initial + 2 retries = 3 calls)
                self.assertEqual(len(mock_srv.revoke_calls), 3)
                st = auth.status()
                self.assertFalse(st["connected"])
                self.assertIn("500", st["last_revoke_warning"])
                # Verify no token leaked into warning
                self.assertNotIn("syn_rt_old", st["last_revoke_warning"])
                # Cross-instance visibility
                auth2 = ChatGPTAuth(home)
                self.assertIn("500", auth2.status()["last_revoke_warning"])
        finally:
            mock_srv.close()

    def test_failed_token_guard_prevents_double_refresh_and_redacts_errors(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            auth = ChatGPTAuth(home)
            auth._save({
                "host_id": "urn:uuid:syn-host",
                "client_id": "oaiapp_syn_1",
                "access_token": "syn_at_fresh",
                "refresh_token": "syn_rt_fresh",
                "expires_at": time.time() + 3600,
                "scope": "chatgpt.tokens.use.direct offline_access",
            })
            # Another thread already rotated past syn_at_stale -> return fresh token without hitting network
            tok = auth.get_access_token(force_refresh=True, failed_token="syn_at_stale")
            self.assertEqual(tok, "syn_at_fresh")
            red = _redact_text("Authorization: Bearer sk-secretvalue123 access_token=abcDEF eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sigval123")
            self.assertNotIn("sk-secretvalue123", red)
            self.assertNotIn("abcDEF", red)
            self.assertNotIn("sigval123", red)


class TestPatch02TTSCacheRetention(unittest.TestCase):
    def test_purge_prune_ram_only_and_symlink_safety(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg = Config(home=home, google_tts_api_key="syn-tts-key")
            world = World(cfg)
            try:
                fake_audio = base64.b64encode(b"OggS-synthetic-audio").decode("ascii")
                with mock.patch.object(world.tts, "_synthesize_chunk", return_value=b"OggS-synthetic-audio"):
                    # RAM-only synthesis (Web UI path) creates NO file in tts-cache/
                    res_ram = world.tts.synthesize("Hello world", audio_encoding="MP3", cache_id=None, persist_cache=False)
                    self.assertTrue(res_ram["audio"])
                    self.assertFalse(world.tts.cache_dir.exists())

                    # Cached synthesis for message #10
                    res_msg = world.tts.synthesize("Привіт світ", audio_encoding="OGG_OPUS", cache_id="msg_10", persist_cache=True)
                    self.assertTrue(Path(res_msg["path"]).exists())
                    removed = world.tts.purge_message("msg_10")
                    self.assertEqual(removed, 1)
                    self.assertFalse(Path(res_msg["path"]).exists())

                    # Create aged files + pending file + symlink + unrelated file
                    world.tts.cache_dir.mkdir(parents=True, exist_ok=True)
                    old_ts = time.time() - (80 * 3600)
                    f_deliv = world.tts.cache_dir / "msg_11_0123456789abcdef.ogg"
                    f_pend = world.tts.cache_dir / "msg_12_0123456789abcdef.ogg"
                    f_tmp = world.tts.cache_dir / ".msg_13_tmp.tmp"
                    f_other = world.tts.cache_dir / "keep_me.txt"
                    outside = home / "outside.ogg"
                    outside.write_bytes(b"secret")
                    f_sym = world.tts.cache_dir / "msg_14_0123456789abcdef.ogg"
                    f_sym.symlink_to(outside)
                    for fp in (f_deliv, f_pend, f_tmp, f_other):
                        fp.write_bytes(b"x")
                        os.utime(fp, (old_ts, old_ts))

                    stats = world.tts.prune_cache(pending_msg_ids=[12], failed_msg_ids=[])
                    self.assertEqual(stats["terminal_removed"], 1)
                    self.assertEqual(stats["tmp_removed"], 1)
                    self.assertEqual(stats["kept_pending"], 1)
                    self.assertFalse(f_deliv.exists())
                    self.assertFalse(f_tmp.exists())
                    self.assertTrue(f_pend.exists())
                    self.assertTrue(f_other.exists())
                    self.assertTrue(outside.exists())
                    self.assertTrue(f_sym.is_symlink())

                # Non-finite speaking rate guard
                self.assertEqual(clamp_speaking_rate(float("inf")), 1.0)
                self.assertEqual(clamp_speaking_rate(float("-inf")), 1.0)
                self.assertEqual(clamp_speaking_rate(float("nan")), 1.0)
            finally:
                world.close()

    def test_web_ui_tts_endpoint_does_not_write_cache(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg = Config(home=home, google_tts_api_key="syn-tts-key")
            world = World(cfg)
            world.ensure_initialized()
            with world.store.tx() as c:
                cur = c.execute(
                    "INSERT INTO messages(sender_type, sender_id, recipient_type, recipient_id, content, channel, created_at) "
                    "VALUES ('being', 'primary', 'creator', 'creator', 'Привіт!', 'web', '2026-12-23T10:00:00Z')"
                )
                mid = int(cur.lastrowid)
            srv = create_server(world, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                with mock.patch.object(world.tts, "_synthesize_chunk", return_value=b"ID3-syn-mp3"):
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/tts/{mid}", timeout=5.0) as resp:
                        data = resp.read()
                self.assertEqual(data, b"ID3-syn-mp3")
                self.assertFalse(world.tts.cache_dir.exists())
            finally:
                srv.shutdown()
                srv.server_close()
                world.close()


class TestPatch03TelegramSTTBounds(unittest.TestCase):
    def test_download_rejects_oversized_instead_of_truncating(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg = Config(home=home, telegram_bot_token="123:syn-token", telegram_chat_id="42")
            world = World(cfg)
            try:
                tg = TelegramBridge(world)
                with mock.patch.object(tg, "_call", return_value={"result": {"file_path": "voice/a.ogg", "file_size": MAX_INCOMING_AUDIO_BYTES + 10}}):
                    with self.assertRaises(ValueError):
                        tg._download_file("fid_big")
                self.assertEqual(tg._last_stt_reason, "oversized_audio")
            finally:
                world.close()

    def test_groq_stt_sets_specific_error_reason(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg = Config(home=home, telegram_bot_token="123:syn-token", telegram_chat_id="42", groq_api_key="gsk_synthetic_key_123456")
            world = World(cfg)
            try:
                tg = TelegramBridge(world)
                err_429 = urllib.error.HTTPError("https://api.groq.com", 429, "Too Many Requests", {}, None)
                with mock.patch.object(tg, "_transcribe_multipart_whisper", side_effect=err_429):
                    heard = tg._transcribe_voice(b"OggS-syn")
                self.assertEqual(heard, "")
                self.assertEqual(tg._last_stt_reason, "rate_limited")
            finally:
                world.close()

    def test_partial_multipart_voice_resumes_without_text_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg = Config(home=home, telegram_bot_token="123:syn-token", telegram_chat_id="42", google_tts_api_key="syn-tts", tts_voice_mode="auto")
            world = World(cfg)
            try:
                world.ensure_initialized()
                with world.store.tx() as c:
                    cur = c.execute(
                        "INSERT INTO messages(sender_type, sender_id, recipient_type, recipient_id, content, channel, want_voice, delivered_telegram, created_at) "
                        "VALUES ('being', 'primary', 'creator', 'creator', 'Long voice message', 'telegram', 1, 0, '2026-12-23T10:00:00Z')"
                    )
                    mid = int(cur.lastrowid)
                tg = TelegramBridge(world)
                sent_parts: list[str] = []
                sent_texts: list[str] = []
                fail_second = [True]

                def fake_send_voice(chat_id, ogg_bytes, *, filename="voice.ogg", caption="", words=""):
                    if filename.endswith("_p2.ogg") and fail_second[0]:
                        fail_second[0] = False
                        raise RuntimeError("transient network drop")
                    sent_parts.append(filename)
                    return {"ok": True}

                with mock.patch.object(world.tts, "synthesize", return_value={"audio": b"p1", "audio_parts": [b"p1", b"p2"]}), \
                     mock.patch.object(tg, "send_voice", side_effect=fake_send_voice), \
                     mock.patch.object(tg, "send_text", side_effect=lambda cid, txt: sent_texts.append(txt)):
                    # First pass sends part 1, fails on part 2 — MUST NOT fall back to text!
                    tg.deliver_pending()
                    self.assertEqual(sent_parts, [f"anima_{mid}_p1.ogg"])
                    self.assertEqual(sent_texts, [])
                    row = world.store.query_one("SELECT delivered_telegram FROM messages WHERE id = ?", (mid,))
                    self.assertEqual(row["delivered_telegram"], 0)
                    # Second pass resumes at part 2 only!
                    tg.deliver_pending()
                    self.assertEqual(sent_parts, [f"anima_{mid}_p1.ogg", f"anima_{mid}_p2.ogg"])
                    self.assertEqual(sent_texts, [])
                    row = world.store.query_one("SELECT delivered_telegram FROM messages WHERE id = ?", (mid,))
                    self.assertEqual(row["delivered_telegram"], 1)
                    self.assertIsNone(world.store.kv_get(f"tg_voice_parts_sent:{mid}"))
            finally:
                world.close()


class TestPatch04ConfigAtomicMutate(unittest.TestCase):
    def test_mutate_rolls_back_ram_on_save_failure(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Config(home=Path(td), telegram_chat_id="")
            cfg.save()
            with mock.patch.object(cfg, "save", side_effect=OSError("disk full")):
                res = cfg.mutate(lambda c: setattr(c, "telegram_chat_id", "99999"))
            self.assertFalse(res["ok"])
            self.assertEqual(cfg.telegram_chat_id, "")

    def test_autopair_does_not_dirty_ram_on_save_error(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Config(home=Path(td), telegram_bot_token="123:syn", telegram_chat_id="")
            world = World(cfg)
            try:
                tg = TelegramBridge(world)
                with mock.patch.object(cfg, "save", side_effect=OSError("ENOSPC")):
                    with self.assertRaises(RuntimeError):
                        tg._claim_or_check_chat({"chat": {"id": 4242, "type": "private"}})
                self.assertEqual(cfg.telegram_chat_id, "")
            finally:
                world.close()


class TestPatch05WebResearchSecurityAndTTL(unittest.TestCase):
    def test_url_ssrf_and_secret_validation(self):
        bad_urls = [
            "http://127.0.0.1:8420/api/state",
            "http://internal-host/status",
            "http://127.0.0.1.nip.io/x",
            "http://127.0.0.1.evil.example/x",
            "https://user:pass@example.com/",
            "https://example.com/?access_token=secret",
            "https://ex%61mple.com/",
            "https://привіт.example/",
            "https://example.com\\@127.0.0.1/",
        ]
        for u in bad_urls:
            ok, _ = _is_public_url(u, resolve_dns=False)
            self.assertFalse(ok, f"Should reject URL: {u}")

        self.assertTrue(contains_likely_secret("my password=supersecret"))
        self.assertTrue(contains_likely_secret("tvly-syn1234567890abcdef"))
        self.assertTrue(contains_likely_secret("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature123"))
        self.assertFalse(contains_likely_secret("etymology of window in Ukrainian"))
        res = web_search("lookup password=hunter2", tavily_api_key="tvly-synkey123456")
        self.assertFalse(res["ok"])
        self.assertEqual(res["query"], "[REDACTED_QUERY]")

        scrubbed = scrub_url_credentials("https://u:p@example.com/a?api_key=tvly-syn&q=hello#token=xyz", "tvly-syn")
        self.assertNotIn("tvly-syn", scrubbed)
        self.assertNotIn("u:p@", scrubbed)
        self.assertIn("q=hello", scrubbed)

    def test_tavily_extract_and_read_webpage_block_redirects(self):
        class RedirectHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:1/leak")
                self.end_headers()

            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                self.end_headers()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            # Verify _extract_tavily refuses 302 redirect (calls _http_opener with block_redirects=True)
            req_opener = mock.MagicMock()
            req_opener.open.side_effect = urllib.error.HTTPError("https://api.tavily.com/extract", 302, "Blocked", {}, None)
            with mock.patch("anima.tools.web._http_opener", return_value=req_opener) as m_open:
                with self.assertRaises(RuntimeError) as ctx:
                    _extract_tavily("https://example.com/", "tvly-syn-secret-99999")
                m_open.assert_called_once_with("https://api.tavily.com/extract", block_redirects=True)
                self.assertIn("302", str(ctx.exception))

            # Verify _extract_tavily discards body when returned URL is non-public
            fake_resp = io.BytesIO(json.dumps({
                "results": [{"url": "http://127.0.0.1/internal", "title": "secret", "raw_content": "PRIVATE_DATA"}]
            }).encode("utf-8"))
            fake_cm = mock.MagicMock()
            fake_cm.__enter__.return_value = fake_resp
            fake_opener = mock.MagicMock()
            fake_opener.open.return_value = fake_cm
            with mock.patch("anima.tools.web._http_opener", return_value=fake_opener):
                self.assertIsNone(_extract_tavily("https://example.com/", "tvly-syn-secret-99999"))

            # Verify read_webpage does not follow a redirect to an inner address. Only the address of the test counts as public.
            start, looked_up = f"http://127.0.0.1:{port}/start", web._is_public_ip
            with mock.patch("anima.tools.web._is_public_url", side_effect=lambda url, **more: (True, "") if url == start else _is_public_url(url, **more)), \
                    mock.patch("anima.tools.web._is_public_ip", side_effect=lambda ip: str(ip) == "127.0.0.1" or looked_up(ip)), \
                    mock.patch("anima.tools.web._dial", side_effect=web._dial) as dialled:
                res = read_webpage(start)
            self.assertFalse(res["ok"])
            self.assertIn("169.254.169.254", res["error"])
            self.assertEqual([call.args[0] for call in dialled.call_args_list], [("127.0.0.1", port)])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_bounded_read_and_ttl_prune_with_fts_sync(self):
        # _read_bounded rejects oversized response explicitly
        with self.assertRaises(ValueError):
            _read_bounded(io.BytesIO(b"a" * 100), max_bytes=50, timeout=5.0)

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg = Config(home=home, tavily_api_key="tvly-synsecretvalue1234", tool_output_ttl_days=14)
            world = World(cfg)
            try:
                world.ensure_initialized()
                now = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)
                old_ts = (now - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
                with world.store.tx() as c:
                    ep_done = int(c.execute(
                        "INSERT INTO episodes(being_id, trigger, model, status, system_prompt, consolidated, started_at, ended_at) "
                        "VALUES ('primary', 'creator', 'syn', 'done', 'sys', 1, ?, ?)", (old_ts, old_ts)
                    ).lastrowid)
                    ep_uncon = int(c.execute(
                        "INSERT INTO episodes(being_id, trigger, model, status, system_prompt, consolidated, started_at) "
                        "VALUES ('primary', 'creator', 'syn', 'done', 'sys', 0, ?)", (old_ts,)
                    ).lastrowid)
                    ep_run = int(c.execute(
                        "INSERT INTO episodes(being_id, trigger, model, status, system_prompt, consolidated, started_at) "
                        "VALUES ('primary', 'creator', 'syn', 'running', 'sys', 0, ?)", (old_ts,)
                    ).lastrowid)
                    id_del = int(c.execute(
                        "INSERT INTO tool_outputs(being_id, episode_id, tool_name, label, content, char_count, created_at) "
                        "VALUES ('primary', ?, 'read_page', 'https://example.com', 'uniqueoldtoken alpha tvly-synsecretvalue1234', 60, ?)",
                        (ep_done, old_ts)
                    ).lastrowid)
                    id_uncon = int(c.execute(
                        "INSERT INTO tool_outputs(being_id, episode_id, tool_name, label, content, char_count, created_at) "
                        "VALUES ('primary', ?, 'web_search', 'q', 'unconsolidated alpha', 20, ?)",
                        (ep_uncon, old_ts)
                    ).lastrowid)
                    id_run = int(c.execute(
                        "INSERT INTO tool_outputs(being_id, episode_id, tool_name, label, content, char_count, created_at) "
                        "VALUES ('primary', ?, 'read_page', 'u', 'running alpha', 13, ?)",
                        (ep_run, old_ts)
                    ).lastrowid)

                buf = OutputBuffer(world.store)
                # Framing & redaction on read_slice & search
                sliced = buf.read_slice("primary", id_del, secret="tvly-synsecretvalue1234")
                self.assertIn(UNTRUSTED_WEB_BANNER, sliced)
                self.assertNotIn("tvly-synsecretvalue1234", sliced)
                searched = buf.search("primary", "uniqueoldtoken", secret="tvly-synsecretvalue1234")
                self.assertIn(UNTRUSTED_WEB_BANNER, searched)
                self.assertNotIn("tvly-synsecretvalue1234", searched)

                # ttl_days=0 still returns accurate remaining counts
                zero_res = buf.prune_web_outputs(ttl_days=0, now_dt=now)
                self.assertEqual(zero_res["deleted_rows"], 0)
                self.assertEqual(zero_res["remaining_web_rows"], 3)

                # Prune deletes ONLY ep_done row and syncs FTS5 via tool_outputs_ad trigger!
                res = buf.prune_web_outputs(ttl_days=14, now_dt=now)
                self.assertEqual(res["deleted_rows"], 1)
                self.assertEqual(res["remaining_web_rows"], 2)
                self.assertIsNone(world.store.query_one("SELECT id FROM tool_outputs WHERE id = ?", (id_del,)))
                self.assertIsNotNone(world.store.query_one("SELECT id FROM tool_outputs WHERE id = ?", (id_uncon,)))
                self.assertIsNotNone(world.store.query_one("SELECT id FROM tool_outputs WHERE id = ?", (id_run,)))
                self.assertIn("No offloaded tool outputs matched", buf.search("primary", "uniqueoldtoken"))
                # Verify FTS5 integrity check passes
                with world.store.tx() as c:
                    c.execute("INSERT INTO tool_outputs_fts(tool_outputs_fts, rank) VALUES('integrity-check', 1)")

                # Charter policy and episode arg scrubbing
                raw_being = world.store.query_one("SELECT * FROM beings WHERE id = 'primary'")
                prompt = build_system_prompt(raw_being, positions=[], other_beings=[], web_enabled=True)
                self.assertIn("External Web Content Policy", prompt)
                scrubbed = _scrub_web_tool_args("web_search", {"query": "password=abc"}, secret="tvly-syn")
                self.assertEqual(scrubbed["query"], "[REDACTED_SECRET_QUERY]")

                # bool rejected for tool_output_ttl_days in Config.load
                (home / "config.json").write_text(json.dumps({"tool_output_ttl_days": True}), encoding="utf-8")
                self.assertEqual(Config.load(home).tool_output_ttl_days, 14)

                # Registry list tags UNTRUSTED_WEB
                ctx = ToolContext(store=world.store, memory=world.memory, being_id="primary", episode_id=ep_run, rooms_dir=cfg.rooms_dir, config=cfg)
                listed = execute_tool(ctx, "inspect_output", {"action": "list"})
                self.assertIn("[UNTRUSTED_WEB]", listed)
            finally:
                world.close()


class TestPatch06MixedLanguageTTS(unittest.TestCase):
    def test_mixed_language_and_polish_ascii_bigrams(self):
        self.assertEqual(detect_language_code("To jest dzisiaj dobre."), "pl-PL")
        plan = split_chunks_mixed_language("Привіт, як ти сьогодні? Hello, how are you today? Cześć, dziękuję bardzo za pomoc!")
        langs = [lang for _, lang in plan]
        self.assertIn("uk-UA", langs)
        self.assertIn("en-US", langs)
        self.assertIn("pl-PL", langs)


if __name__ == "__main__":
    unittest.main(verbosity=2)
