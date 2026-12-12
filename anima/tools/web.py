"""Lightweight, safe web search and HTML-to-text page reader (pure stdlib)."""

from __future__ import annotations

import html
import ipaddress
import json
import re
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from typing import Any

USER_AGENT = "Anima/1.0 (+autonomous-being; local-reader)"
MAX_PAGE_BYTES = 1_500_000
MAX_TEXT_CHARS = 16_000


def _is_public_url(url: str) -> tuple[bool, str]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False, "Only http:// and https:// URLs are allowed."
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        return False, "Local/loopback addresses cannot be fetched."
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except OSError as exc:
        return False, f"DNS resolution failed for {host}: {exc}"
    for info in infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False, f"Address {host} resolves to a non-public IP."
    return True, ""


class _HTMLTextExtractor(HTMLParser):
    _SKIP_TAGS = {"script", "style", "noscript", "svg", "iframe", "template"}
    _BLOCK_TAGS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "article", "section", "blockquote", "pre"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self.title = ""
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
        elif t == "title":
            self._in_title = True
        elif t in self._BLOCK_TAGS and self._skip_depth == 0:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif t == "title":
            self._in_title = False
        elif t in self._BLOCK_TAGS and self._skip_depth == 0:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title += data
        else:
            self._chunks.append(data)

    def get_text(self) -> str:
        raw = "".join(self._chunks)
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw.splitlines()]
        compact: list[str] = []
        blank_run = 0
        for line in lines:
            if not line:
                blank_run += 1
                if blank_run <= 1 and compact:
                    compact.append("")
            else:
                blank_run = 0
                compact.append(line)
        return "\n".join(compact).strip()


def read_webpage(url: str, *, timeout: float = 20.0, max_chars: int = MAX_TEXT_CHARS) -> dict[str, Any]:
    ok, reason = _is_public_url(url)
    if not ok:
        return {"ok": False, "url": url, "error": reason}

    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,text/plain;q=0.9,*/*;q=0.5"})
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            raw = resp.read(MAX_PAGE_BYTES)
            charset = resp.headers.get_content_charset() or "utf-8"
            final_url = resp.geturl()
    except Exception as exc:
        return {"ok": False, "url": url, "error": f"Failed to fetch page: {exc}"}

    decoded = raw.decode(charset, errors="replace")
    if "html" in ctype or "<html" in decoded[:500].lower():
        parser = _HTMLTextExtractor()
        parser.feed(decoded)
        text = parser.get_text()
        title = re.sub(r"\s+", " ", parser.title).strip()
    else:
        title = ""
        text = decoded.strip()

    truncated = len(text) > max_chars
    if truncated:
        text = text[:max_chars] + "\n...[truncated]"
    return {
        "ok": True,
        "url": final_url,
        "title": title,
        "text": text,
        "truncated": truncated,
    }


def _search_tavily(query: str, api_key: str, limit: int = 5) -> list[dict[str, str]]:
    payload = json.dumps({
        "api_key": api_key,
        "query": query,
        "max_results": limit,
        "search_depth": "basic",
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.tavily.com/search",
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20.0, context=ssl.create_default_context()) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    out: list[dict[str, str]] = []
    for item in data.get("results") or []:
        out.append({
            "title": str(item.get("title") or "").strip(),
            "url": str(item.get("url") or "").strip(),
            "snippet": str(item.get("content") or "").strip()[:400],
        })
    return out[:limit]


def _search_duckduckgo(query: str, limit: int = 5) -> list[dict[str, str]]:
    encoded = urllib.parse.urlencode({"q": query})
    url = f"https://html.duckduckgo.com/html/?{encoded}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9,uk;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=20.0, context=ssl.create_default_context()) as resp:
        body = resp.read(500_000).decode("utf-8", errors="replace")

    results: list[dict[str, str]] = []
    # Match result links and snippets from DDG HTML endpoint
    blocks = re.findall(r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>', body, re.DOTALL)
    snippets = re.findall(r'class="result__snippet"[^>]*>(.*?)</(?:a|div|span)>', body, re.DOTALL)

    for idx, (href, raw_title) in enumerate(blocks[:limit]):
        link = html.unescape(href)
        if "uddg=" in link:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(link).query)
            if qs.get("uddg"):
                link = qs["uddg"][0]
        title = re.sub(r"<[^>]+>", "", html.unescape(raw_title)).strip()
        snippet = ""
        if idx < len(snippets):
            snippet = re.sub(r"<[^>]+>", "", html.unescape(snippets[idx])).strip()
        if title and link.startswith(("http://", "https://")):
            results.append({"title": title, "url": link, "snippet": snippet[:350]})
    return results


def web_search(query: str, *, tavily_api_key: str = "", limit: int = 5) -> dict[str, Any]:
    q = query.strip()
    if not q:
        return {"ok": False, "error": "Search query cannot be empty", "results": []}
    try:
        if tavily_api_key:
            results = _search_tavily(q, tavily_api_key, limit=limit)
        else:
            results = _search_duckduckgo(q, limit=limit)
        return {"ok": True, "query": q, "results": results}
    except Exception as exc:
        return {"ok": False, "query": q, "error": f"Web search failed: {exc}", "results": []}
