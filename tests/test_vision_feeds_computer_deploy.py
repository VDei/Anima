"""Tests for Vision, Semantic Embeddings, RSS Feeds, Computer Use, Service Installer, and Auto-LoRA."""

from __future__ import annotations

import base64
import io
import json
import re
import threading
import urllib.request
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from anima.config import Config
from anima.core.world import World
from anima.deploy import install_service
from anima.memory.embeddings import EmbeddingClient, dense_cosine
from anima.memory.lora import run_lora_training
from anima.providers import anthropic as p_anthropic
from anima.providers import chatgpt as p_chatgpt
from anima.providers import gemini as p_gemini
from anima.providers import ollama as p_ollama
from anima.providers import openai_compat as p_oai
from anima.providers.base import Reply, ToolCall
from anima.store import Store
from anima.tools.computer import ComputerController
from anima.tools.feeds import FeedManager, parse_feed_xml
from anima.tools.registry import available_tools
from anima.web.server import create_server

# Minimal valid 1x1 PNG
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
TINY_PNG_B64 = base64.b64encode(TINY_PNG).decode("ascii")


def test_multimodal_payload_encoding_all_providers(monkeypatch):
    msgs = [{
        "role": "user",
        "text": "What is in this photo?",
        "images": [{"mime_type": "image/png", "data_b64": TINY_PNG_B64}],
    }]

    # 1. OpenAI-compatible
    oai = p_oai._convert_messages("sys", msgs)
    assert isinstance(oai[1]["content"], list)
    assert oai[1]["content"][1]["type"] == "image_url"
    assert oai[1]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")

    # 2. Ollama
    seen_oll: dict[str, Any] = {}
    monkeypatch.setattr(p_ollama, "http_json", lambda url, payload=None, **kw: (seen_oll.update(payload or {}), {"message": {"content": "ok"}})[1])
    p_ollama.complete_ollama(base_url="http://localhost:11434", model="llava", system="sys", messages=msgs, tools=[])
    assert seen_oll["messages"][1]["images"] == [TINY_PNG_B64]

    # 3. Anthropic (image blocks placed before text per Anthropic recommendation)
    seen_ant: dict[str, Any] = {}
    monkeypatch.setattr(p_anthropic, "http_json", lambda url, payload=None, **kw: (seen_ant.update(payload or {}), {"content": [{"type": "text", "text": "ok"}]})[1])
    p_anthropic.complete_anthropic(base_url="https://api.anthropic.com", model="claude", system="sys", messages=msgs, tools=[], api_key="k")
    ant_blocks = seen_ant["messages"][0]["content"]
    assert any(b.get("type") == "image" and b["source"]["data"] == TINY_PNG_B64 for b in ant_blocks)

    # 4. Gemini
    seen_gem: dict[str, Any] = {}
    monkeypatch.setattr(p_gemini, "http_json", lambda url, payload=None, **kw: (seen_gem.update(payload or {}), {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})[1])
    p_gemini.complete_gemini(base_url="https://generativelanguage.googleapis.com", model="gemini-2.5-flash", system="sys", messages=msgs, tools=[], api_key="k")
    gem_parts = seen_gem["contents"][0]["parts"]
    assert any(
        isinstance(p, dict) and p.get("inlineData", {}).get("mimeType") == "image/png" and p["inlineData"]["data"] == TINY_PNG_B64
        for p in gem_parts
    )

    # 5. ChatGPT Responses API
    cgpt = p_chatgpt._to_responses_input(msgs)
    assert cgpt[0]["content"][1]["type"] == "input_image"
    assert cgpt[0]["content"][1]["image_url"].startswith("data:image/png;base64,")


def test_vision_upload_and_episode_injection(tmp_path: Path):
    cfg = Config.load(tmp_path)
    w = World(cfg)
    w.ensure_initialized(model="mock:vision")

    captured: list[list[dict[str, Any]]] = []

    def fake_complete(spec, *, system, messages, tools, temperature=0.8, max_tokens=2048):
        captured.append(messages)
        return Reply(
            text="I see the image clearly.",
            tool_calls=[
                ToolCall(id="t1", name="message_creator", arguments={"content": "Got your photo!"}),
                ToolCall(id="t2", name="sleep", arguments={"summary": "Saw photo", "mood": "curious", "wake_in_hours": 1}),
            ],
        )

    w.router.complete = fake_complete  # type: ignore[method-assign]

    server = create_server(w, host="127.0.0.1", port=0)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        payload = json.dumps({
            "text": "Look at this!",
            "being_id": "primary",
            "async": False,
            "images": [{"mime_type": "image/png", "data_b64": TINY_PNG_B64}],
        }).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/message",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req, timeout=10) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        assert res["ok"] is True
        # Confirm episode sent images to provider
        assert captured and captured[0][0].get("images")
        assert captured[0][0]["images"][0]["data_b64"] == TINY_PNG_B64

        # Confirm conversation returns parsed attachment and /api/media serves it
        convo = w.conversation("primary")
        creator_msg = [m for m in convo if m["sender_type"] == "creator"][0]
        fname = creator_msg["attachments"][0]["filename"]
        with opener.open(f"http://127.0.0.1:{port}/api/media/{fname}", timeout=5) as mresp:
            assert mresp.read() == TINY_PNG

        # Path traversal rejected
        try:
            opener.open(f"http://127.0.0.1:{port}/api/media/..%2Fconfig.json", timeout=5)
            assert False, "Path traversal should have returned 404"
        except urllib.error.HTTPError as herr:
            assert herr.code == 404
    finally:
        server.shutdown()
        server.server_close()
        w.close()


def test_semantic_embeddings_blending(tmp_path: Path):
    # Spin up a tiny mock OpenAI-compatible /v1/embeddings endpoint
    class EmbHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_POST(self):
            ln = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(ln).decode("utf-8"))
            txt = str(body.get("input") or "").lower()
            # Vector axis 0 = astronomy, axis 1 = cooking
            if any(w in txt for w in ("star", "galaxy", "cosmos", "nebula", "telescope")):
                vec = [0.99, 0.05]
            elif any(w in txt for w in ("soup", "garlic", "pasta", "kitchen")):
                vec = [0.05, 0.99]
            else:
                vec = [0.5, 0.5]
            out = json.dumps({"data": [{"embedding": vec}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    srv = HTTPServer(("127.0.0.1", 0), EmbHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        cfg = Config.load(tmp_path)
        cfg.embedding_model = "unsloth:mock-embed"
        cfg.providers.setdefault("unsloth", {})["base_url"] = f"http://127.0.0.1:{port}/v1"
        cfg.save()
        w = World(cfg)
        w.ensure_initialized()
        w.memory.add_memory("primary", "I watched a distant nebula through the telescope.", importance=6)
        w.memory.add_memory("primary", "Simmered garlic pasta in the kitchen.", importance=6)

        # Query uses zero overlapping keywords ("cosmos star") — dense semantic embedding must rank nebula #1
        hits = w.memory.recall("primary", "cosmos star", limit=2)
        assert hits
        assert "nebula" in str(hits[0].get("text") or hits[0].get("content") or "").lower()
        assert dense_cosine([1.0, 0.0], [1.0, 0.0]) > 0.99
        w.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_rss_and_atom_feed_parsing_and_manager(tmp_path: Path, monkeypatch):
    from anima.tools import feeds as feeds_mod

    rss_xml = """<?xml version="1.0"?>
    <rss version="2.0"><channel>
      <title>Quiet Science</title>
      <item><title>First Post</title><link>https://example.com/1</link><pubDate>Mon, 01 Jan 2026</pubDate><description>&lt;p&gt;Hello world&lt;/p&gt;</description></item>
    </channel></rss>"""
    parsed_rss = parse_feed_xml(rss_xml)
    assert parsed_rss["title"] == "Quiet Science"
    assert len(parsed_rss["items"]) == 1
    assert parsed_rss["items"][0]["summary"] == "Hello world"

    atom_xml = """<?xml version="1.0" encoding="utf-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <title>Atom Journal</title>
      <entry><title>Note One</title><link href="https://example.com/a1"/><updated>2026-02-02</updated><summary>Atom body</summary></entry>
    </feed>"""
    parsed_atom = parse_feed_xml(atom_xml)
    assert parsed_atom["title"] == "Atom Journal"
    assert parsed_atom["items"][0]["link"] == "https://example.com/a1"

    monkeypatch.setattr(feeds_mod, "fetch_feed", lambda url, limit=8: {"ok": True, "url": url, **parsed_rss})

    cfg = Config.load(tmp_path)
    w = World(cfg)
    w.ensure_initialized()
    fm = w.feeds
    sub = fm.subscribe("primary", "https://example.com/rss", title="Example")
    assert sub["ok"] is True
    assert len(fm.list_feeds("primary")) == 1
    assert "Unsubscribed" in fm.unsubscribe("primary", "https://example.com/rss")
    assert len(fm.list_feeds("primary")) == 0
    w.close()


@pytest.mark.parametrize("newest_first, dated", [(True, True), (False, True), (True, False)])
def test_she_reads_the_newest_entries_and_how_many_more_there_are(tmp_path: Path, monkeypatch, newest_first: bool, dated: bool) -> None:
    """The news of the school had thirty entries. She saw five, nobody said that there are more, and of a feed that begins with its oldest one she never saw a new one."""
    from anima.tools import feeds as feeds_mod
    order = range(30, 0, -1) if newest_first else range(1, 31)
    entries = "".join(f"<item><title>News {n}</title>" + (f"<pubDate>{format_datetime(datetime(2026, 12, 1, tzinfo=timezone.utc) + timedelta(hours=n))}</pubDate>" if dated else "") + "</item>" for n in order)
    monkeypatch.setattr(feeds_mod, "fetch_feed", lambda url, **more: {"ok": True, "url": url, **parse_feed_xml(f"<rss><channel><title>School</title>{entries}</channel></rss>", **more)})
    with closing(World(Config(home=tmp_path))) as w:
        w.ensure_initialized()
        w.feeds.subscribe("primary", "https://example.org/rss")
        seen = w.feeds.read_feeds("primary")
        assert re.findall(r"News (\d+)", seen) == [str(n) for n in range(30, 22, -1)] and "(22 more entries. The next ones: feeds(action='read', url='https://example.org/rss', offset=8))" in seen
        rest = w.feeds.read_feeds("primary", url="https://example.org/rss", offset=8)
        assert re.findall(r"News (\d+)", rest) == [str(n) for n in range(22, 0, -1)] and "more entries" not in rest


@pytest.mark.parametrize("bing, duck, status, said", [
    ("<html>Please solve this riddle</html>", "<form>Select all squares</form>", 202, "perhaps a check for robots"), ("<p>x</p>", "", 200, "perhaps a check for robots"),
    ('<li class="b_no">There are no results for this</li>', '<div class="no-results">No results.</div>', 200, "bing: no results; duckduckgo: no results"),
])
def test_a_check_for_robots_is_no_empty_list(monkeypatch, bing: str, duck: str, status: int, said: str) -> None:
    """Both services had stopped the home with a riddle, and she told him that there is nothing about it on the web."""
    from anima.tools import web as web_mod

    class Opener:
        def open(self, request, timeout=0):
            answer = io.BytesIO((bing if "bing" in request.full_url else duck).encode())
            answer.status, answer.headers, answer.length = status, {}, None
            return answer

    monkeypatch.setattr(web_mod, "_http_opener", lambda *a, **k: Opener())
    found = web_mod.web_search("vaccination on Saturday in Lviv")
    assert not found["ok"] and said in found["error"] and found["error"].count("robots") == 2 * ("robots" in said)


def test_the_words_below_a_result_belong_to_it(monkeypatch) -> None:
    """One result had none, and all others got those of their neighbour: the dentist who had closed for good was open until 20:00."""
    from anima.tools import web as web_mod
    shown = "".join(f'<div><h2><a rel="nofollow" class="result__a" href="https://{name}.example/">Dr. {name}</a></h2>' + (f'<a class="result__snippet" href="x">{words}</a>' if words else "") + "</div>"
                    for name, words in (("Koval", ""), ("Melnyk", "Closed <b>for good</b>."), ("Bondar", "Open until 20:00.")))
    answer = io.BytesIO(shown.encode())
    answer.status, answer.headers, answer.length = 200, {}, None
    monkeypatch.setattr(web_mod, "_http_opener", lambda *a, **k: Mock(open=lambda *a, **k: answer))
    assert [(one["title"], one["snippet"]) for one in web_mod._search_duckduckgo("dentist")] == [("Dr. Koval", ""), ("Dr. Melnyk", "Closed for good."), ("Dr. Bondar", "Open until 20:00.")]


def test_feeds_of_other_forms_are_read() -> None:
    # RSS 1.0, as Nature and Slashdot send it: the entries stand beside the channel.
    rdf = parse_feed_xml("""<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns="http://purl.org/rss/1.0/" xmlns:dc="http://purl.org/dc/elements/1.1/">
        <channel rdf:about="x"><title>Nature</title><items><rdf:Seq><rdf:li resource="a"/></rdf:Seq></items></channel>
        <item rdf:about="a"><title>Bees</title><link>https://example.org/a</link><dc:date>2026-12-25</dc:date></item></rdf:RDF>""")
    assert rdf == {"title": "Nature", "items": [{"title": "Bees", "link": "https://example.org/a", "published": "2026-12-25", "summary": ""}], "more": 0}
    # Blogger names the comments first, and a title can hold markup.
    atom = parse_feed_xml("""<feed xmlns="http://www.w3.org/2005/Atom"><title type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml">My <b>blog</b></div></title>
        <entry><title>Spring</title><link rel="replies" href="https://example.org/comments"/><link rel="edit" href="https://example.org/edit"/>
        <link rel="alternate" href="https://example.org/spring"/><content type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml"><p>Snow <i>melts</i>.</p><p>Rain<br/>soon.</p>
        <table><tr><td>2</td><td>15.00</td></tr></table></div></content></entry>
        <entry><title>Winter</title><link href="https://example.org/winter"/></entry></feed>""")
    assert atom["title"] == "My blog" and atom["items"][0]["summary"] == "Snow melts. Rain soon. 2 15.00"
    assert [item["link"] for item in atom["items"]] == ["https://example.org/spring", "https://example.org/winter"]
    # The names of other formats must not replace those of the entry.
    rss = parse_feed_xml("""<rss xmlns:media="http://search.yahoo.com/mrss/" xmlns:atom="http://www.w3.org/2005/Atom"><channel><title>News</title><item><title>Storm</title>
        <link>https://example.org/storm</link><atom:link rel="replies" href="https://example.org/comments"/><media:title>Photo 7</media:title>
        <description>Trees <b>fell</b>.</description></item></channel></rss>""")
    assert rss["items"] == [{"title": "Storm", "link": "https://example.org/storm", "published": "", "summary": "Trees fell."}]


def test_computer_use_permission_lifecycle_and_api(tmp_path: Path):
    cfg = Config.load(tmp_path)
    cfg.computer_use_mode = "ask"
    cfg.save()
    w = World(cfg)
    w.ensure_initialized()

    # Tool visible in ask mode, hidden in off mode
    names = {t["name"] for t in available_tools(cfg)}
    assert "computer_use" in names
    cfg_off = Config.load(tmp_path)
    cfg_off.computer_use_mode = "off"
    names_off = {t["name"] for t in available_tools(cfg_off)}
    assert "computer_use" not in names_off

    # Initially blocked in ask mode
    blocked = w.computer.execute("primary", "active_window", {})
    assert blocked["ok"] is False and blocked.get("needs_approval") is True

    # Being requests access -> creator approves via slash command -> active -> revokes
    req = w.computer.request_access("primary", "Need to check browser tab", minutes=15)
    assert req["minutes"] == 15
    assert w.computer.status()["pending"]["reason"] == "Need to check browser tab"

    res_allow = w.handle_creator_input("/allow_computer 20", being_id="primary", channel="telegram", wake_async=False)
    assert res_allow["ok"] is True
    st = w.computer.status()
    assert st["active"] is True and st["pending"] is None

    res_revoke = w.handle_creator_input("/revoke_computer", being_id="primary", channel="telegram", wake_async=False)
    assert res_revoke["ok"] is True
    assert w.computer.status()["active"] is False
    w.close()


def test_service_installer_dry_run_and_lora_validation(tmp_path: Path):
    cfg = Config.load(tmp_path)
    res = install_service(cfg, mode="ui", dry_run=True)
    assert res["ok"] is True
    assert res["loaded"] is False
    assert "HF_HUB_DISABLE_XET" in res["content"]
    assert str(cfg.home) in res["content"]

    w = World(cfg)
    w.ensure_initialized()
    # Missing base_model returns clean error without crashing
    lora_res = run_lora_training(
        w.store,
        being_id="primary",
        exports_dir=cfg.exports_dir,
        adapters_dir=cfg.home / "adapters",
        base_model="",
    )
    assert lora_res["ok"] is False
    assert "base_model" in lora_res["error"]
    w.close()


def test_web_search_searxng_tavily_and_fallback(tmp_path: Path, monkeypatch):
    import json as _json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import anima.tools.web as web_mod

    # 1. Local mock SearXNG JSON endpoint
    class MockSearXNG(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            if self.path.startswith("/search") and "format=json" in self.path:
                body = _json.dumps({
                    "results": [
                        {"title": "Noisy Scribd", "url": "https://www.scribd.com/doc/123", "content": "Login wall", "score": 2.0},
                        {"title": "Low Score SEO", "url": "https://example.org/low?msockid=abc", "content": "Low score", "score": 0.2},
                        {"title": "Wiki Mirror", "url": "https://www.wikidoc.org/index.php/Test", "content": "Mirror", "score": 1.8},
                        {"title": "Primary Museum", "url": "https://paper.gatech.edu/watermarks?msockid=xyz", "content": "Real primary source", "score": 1.5},
                        {"title": "Malformed Redirect", "url": "http:///go/v1/Acsd0bY", "content": "Hostless relative redirect", "score": 3.0},
                        {"title": "Primary Dup", "url": "https://paper.gatech.edu/watermarks", "content": "Duplicate URL ignored", "score": 0.5},
                    ]
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    srv = HTTPServer(("127.0.0.1", 0), MockSearXNG)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # Config reads SEARXNG_URL and TAVILY_API_KEY from .env
        (tmp_path / ".env").write_text(
            f"SEARXNG_URL=http://127.0.0.1:{port}\nTAVILY_API_KEY=tvly-test-key\n",
            encoding="utf-8",
        )
        cfg = Config(home=tmp_path)
        assert cfg.get_searxng_url() == f"http://127.0.0.1:{port}"
        assert cfg.get_tavily_api_key() == "tvly-test-key"

        # 1. Default auto prefers Tavily first when configured
        tavily_state = {"fail": False, "calls": []}

        def fake_tavily(query: str, api_key: str, limit: int = 7, *, search_depth: str = "basic"):
            tavily_state["calls"].append({"query": query, "api_key": api_key, "depth": search_depth})
            if tavily_state["fail"]:
                raise RuntimeError("HTTP 429: monthly limit exceeded")
            return [{"title": "Tavily Clean", "url": "https://example.com/clean", "snippet": "Clean snippet"}]

        monkeypatch.setattr(web_mod, "_search_tavily", fake_tavily)
        res_primary = web_mod.web_search(
            "watermarks",
            searxng_url=cfg.get_searxng_url(),
            tavily_api_key=cfg.get_tavily_api_key(),
            search_provider="auto",
        )
        assert res_primary["ok"] is True
        assert res_primary["backend"] == "tavily"

        # 2. If Tavily hits monthly quota (429), auto falls back seamlessly to private SearXNG,
        # sorting by score descending, stripping msockid, deduplicating URLs, and demoting noisy mirrors/Scribd!
        tavily_state["fail"] = True
        res_fb = web_mod.web_search(
            "watermarks history",
            searxng_url=cfg.get_searxng_url(),
            tavily_api_key=cfg.get_tavily_api_key(),
            search_provider="auto",
            limit=5,
        )
        assert res_fb["ok"] is True
        assert res_fb["backend"] == "searxng"
        assert len(res_fb["results"]) == 4  # deduplicated
        assert res_fb["results"][0]["title"] == "Primary Museum"
        assert "msockid" not in res_fb["results"][0]["url"]
        assert res_fb["results"][1]["title"] == "Low Score SEO"
        # Scribd & wikidoc demoted below clean results despite higher raw SearXNG scores
        assert res_fb["results"][2]["title"] in ("Noisy Scribd", "Wiki Mirror")

        # 3. If the query explicitly asks for scribd, it is NOT demoted
        res_explicit = web_mod.web_search(
            "scribd document",
            searxng_url=cfg.get_searxng_url(),
            search_provider="searxng",
            limit=5,
        )
        assert res_explicit["results"][0]["title"] == "Noisy Scribd"

        # 4. When all backends fail/empty, returns honest ok=False error instead of silent empty success
        monkeypatch.setattr(web_mod, "_search_bing", lambda q, limit=7: [])
        monkeypatch.setattr(web_mod, "_search_duckduckgo", lambda q, limit=7: [])
        res_empty = web_mod.web_search("nothing here")
        assert res_empty["ok"] is False
        assert "All search backends returned nothing" in res_empty["error"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_browser_bridge_auth_isolation_ssrf_and_screenshot(tmp_path: Path):
    import threading
    from anima.tools.browser import (
        RemoteBrowserClient,
        _is_private_host_fast,
        create_browser_bridge_server,
    )
    from anima.tools.registry import ToolContext, available_tools, execute_tool

    # 1. SSRF route guard blocks loopback, Tailnet, LAN, file://, javascript://; allows public HTTPS
    assert _is_private_host_fast("http://127.0.0.1:8880/search") is True
    assert _is_private_host_fast("http://100.100.88.62:8880/search") is True
    assert _is_private_host_fast("http://192.168.0.1/") is True
    assert _is_private_host_fast("file:///etc/passwd") is True
    assert _is_private_host_fast("https://example.org/docs") is False

    # 2. Authenticated browser bridge routes actions with per-session isolation and attaches screenshots
    seen_calls: list[tuple[str, str, dict]] = []

    class FakeController:
        def execute(self, session_id: str, action: str, args: dict):
            seen_calls.append((session_id, action, args))
            if action == "open":
                return {"ok": True, "summary": f"# Example\nURL: {args.get('url')}\n  #1 [link] Docs"}
            if action == "screenshot":
                return {
                    "ok": True,
                    "summary": "Captured browser screenshot.",
                    "image": {"mime_type": "image/jpeg", "data_b64": TINY_PNG_B64},
                }
            return {"ok": True, "summary": f"Ran {action}"}

    secret = "browser-bridge-secret-token-123"
    srv = create_browser_bridge_server(FakeController(), token=secret, host="127.0.0.1", port=0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # Wrong token rejected with 401
        bad = RemoteBrowserClient(f"http://127.0.0.1:{port}", "wrong").execute("s1", "open", {"url": "https://example.org"})
        assert bad["ok"] is False and "401" in bad["error"]

        # Unreachable bridge fails fast with offline=True
        off = RemoteBrowserClient("http://127.0.0.1:1", secret).execute("s1", "open", {"url": "https://example.org"})
        assert off["ok"] is False and off.get("offline") is True

        # Tool visibility & execution through World + ToolContext
        cfg = Config(
            home=tmp_path,
            browser_bridge_url=f"http://127.0.0.1:{port}",
            browser_bridge_token=secret,
        )
        tool_names = [tdef["name"] for tdef in available_tools(cfg)]
        assert "browser" in tool_names

        w = World(cfg)
        try:
            b = w.ensure_initialized()
            ctx = ToolContext(
                store=w.store,
                memory=w.memory,
                being_id=b["id"],
                episode_id=1,
                rooms_dir=cfg.rooms_dir,
                config=cfg,
                browser=w.browser,
            )
            out1 = execute_tool(ctx, "browser", {"action": "open", "url": "https://example.org"})
            assert "https://example.org" in out1 and "#1 [link] Docs" in out1

            out2 = execute_tool(ctx, "browser", {"action": "screenshot"})
            assert "screenshot" in out2.lower()
            assert ctx.pending_images and ctx.pending_images[0]["data_b64"] == TINY_PNG_B64
            assert len(seen_calls) == 2
            assert seen_calls[0][0].endswith(f":{b['id']}")
        finally:
            w.close()
    finally:
        srv.shutdown()
        srv.server_close()
