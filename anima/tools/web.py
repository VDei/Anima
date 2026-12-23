"""Lightweight, safe web search and HTML-to-text page reader (pure stdlib)."""

from __future__ import annotations

import base64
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
BROWSER_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Safari/537.36"
MAX_PAGE_BYTES = 1_500_000
MAX_TEXT_CHARS = 16_000


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects when sending API keys so credentials never leak to another host."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"Blocked HTTP {code} redirect to protect API credentials",
            headers,
            fp,
        )


def _http_opener(url: str, *, block_redirects: bool = False) -> urllib.request.OpenerDirector:
    handlers: list[Any] = [_NoRedirectHandler()] if block_redirects else []
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if host in ("127.0.0.1", "localhost", "::1") or host.startswith(("100.", "192.168.", "10.")):
        handlers.append(urllib.request.ProxyHandler({}))
    if url.startswith("https://"):
        handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    return urllib.request.build_opener(*handlers)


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


def _extract_tavily(url: str, api_key: str, *, timeout: float = 25.0) -> dict[str, Any] | None:
    payload = json.dumps({"urls": [url]}).encode("utf-8")
    req = urllib.request.Request(
        "https://api.tavily.com/extract",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    with _http_opener("https://api.tavily.com/extract").open(req, timeout=timeout) as resp:
        data = json.loads(resp.read(MAX_PAGE_BYTES).decode("utf-8", errors="replace"))
    rows = data.get("results") or []
    if not rows or not isinstance(rows[0], dict):
        return None
    raw_content = str(rows[0].get("raw_content") or "").strip()
    if not raw_content:
        return None
    return {
        "url": str(rows[0].get("url") or url),
        "title": str(rows[0].get("title") or "").strip(),
        "text": raw_content,
    }


def read_webpage(
    url: str,
    *,
    timeout: float = 20.0,
    max_chars: int = MAX_TEXT_CHARS,
    tavily_api_key: str = "",
) -> dict[str, Any]:
    ok, reason = _is_public_url(url)
    if not ok:
        return {"ok": False, "url": url, "error": reason}

    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "text/html,text/plain;q=0.9,*/*;q=0.5"},
    )
    ctx = ssl.create_default_context()
    fetch_err = ""
    title = ""
    text = ""
    final_url = url
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            raw = resp.read(MAX_PAGE_BYTES)
            charset = resp.headers.get_content_charset() or "utf-8"
            final_url = resp.geturl()
        decoded = raw.decode(charset, errors="replace")
        if "html" in ctype or "<html" in decoded[:500].lower():
            parser = _HTMLTextExtractor()
            parser.feed(decoded)
            text = parser.get_text()
            title = re.sub(r"\s+", " ", parser.title).strip()
        else:
            text = decoded.strip()
    except Exception as exc:
        fetch_err = f"Failed to fetch page: {exc}"

    # Fallback to Tavily Extract if direct fetch failed or returned an empty JS shell
    if tavily_api_key and (fetch_err or len(text) < 80):
        try:
            extracted = _extract_tavily(url, tavily_api_key, timeout=max(timeout, 25.0))
            if extracted and len(extracted["text"]) > len(text):
                final_url = extracted["url"]
                title = extracted["title"] or title
                text = extracted["text"]
                fetch_err = ""
        except Exception:
            pass

    if fetch_err:
        return {"ok": False, "url": url, "error": fetch_err}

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


_NOISY_HOST_MARKERS = (
    "scribd.com",
    "facebook.com",
    "pinterest.",
    "instagram.com",
    "tiktok.com",
    "wikidoc.org",
    "alchetron.com",
    "studocu.com",
    "coursehero.com",
    "chegg.com",
    "quora.com",
)
_TRACKING_PARAMS = {"msockid", "fbclid", "gclid", "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content"}


def _is_valid_http_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except Exception:
        return False


def _clean_result_url(url: str) -> str:
    try:
        parsed = urllib.parse.urlparse(url)
        if not parsed.query:
            return url
        pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        filtered = [(k, v) for k, v in pairs if k.lower() not in _TRACKING_PARAMS]
        if len(filtered) == len(pairs):
            return url
        return urllib.parse.urlunparse(parsed._replace(query=urllib.parse.urlencode(filtered)))
    except Exception:
        return url


def _is_noisy_host(url: str, query: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if not host:
        return False
    q_low = query.lower()
    for marker in _NOISY_HOST_MARKERS:
        if marker in host:
            # Never demote if the being explicitly asked for that site/domain
            token = marker.split(".")[0]
            if token in q_low:
                return False
            return True
    return False


def _search_searxng(query: str, base_url: str, limit: int = 7) -> list[dict[str, str]]:
    base = base_url.strip().rstrip("/")
    if not base:
        return []
    encoded = urllib.parse.urlencode({"q": query, "format": "json"})
    url = f"{base}/search?{encoded}"
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": USER_AGENT},
        method="GET",
    )
    with _http_opener(url).open(req, timeout=15.0) as resp:
        data = json.loads(resp.read(1_000_000).decode("utf-8", errors="replace"))
    ranked: list[tuple[int, float, int, dict[str, str]]] = []
    seen: set[str] = set()
    for idx, item in enumerate(data.get("results") or []):
        if not isinstance(item, dict):
            continue
        link = _clean_result_url(str(item.get("url") or "").strip())
        title = str(item.get("title") or "").strip()
        snippet = str(item.get("content") or item.get("snippet") or "").strip()
        if not title or not _is_valid_http_url(link) or link in seen:
            continue
        seen.add(link)
        try:
            score = float(item.get("score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        noisy = 1 if _is_noisy_host(link, query) else 0
        ranked.append((noisy, -score, idx, {"title": title, "url": link, "snippet": snippet[:400]}))
    ranked.sort(key=lambda row: (row[0], row[1], row[2]))
    return [row[3] for row in ranked[:limit]]


def _search_tavily(query: str, api_key: str, limit: int = 5, *, search_depth: str = "basic") -> list[dict[str, str]]:
    depth = "advanced" if str(search_depth).lower() in ("advanced", "deep") else "basic"
    payload = json.dumps({
        "query": query,
        "max_results": limit,
        "search_depth": depth,
        "include_answer": False,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.tavily.com/search",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    with _http_opener("https://api.tavily.com/search", block_redirects=True).open(req, timeout=25.0) as resp:
        data = json.loads(resp.read(1_000_000).decode("utf-8", errors="replace"))
    out: list[dict[str, str]] = []
    for item in data.get("results") or []:
        if not isinstance(item, dict):
            continue
        link = str(item.get("url") or "").strip()
        title = str(item.get("title") or "").strip()
        if not title or not _is_valid_http_url(link):
            continue
        out.append({
            "title": title,
            "url": link,
            "snippet": str(item.get("content") or "").strip()[:450],
        })
    return out[:limit]


def _search_duckduckgo(query: str, limit: int = 5) -> list[dict[str, str]]:
    encoded = urllib.parse.urlencode({"q": query})
    url = f"https://html.duckduckgo.com/html/?{encoded}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": BROWSER_UA,
            "Accept-Language": "en-US,en;q=0.9,uk;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=20.0, context=ssl.create_default_context()) as resp:
        body = resp.read(500_000).decode("utf-8", errors="replace")

    # DDG answers bot challenges with HTTP 202 and an empty/challenge body
    if "result__a" not in body:
        return []

    results: list[dict[str, str]] = []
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
        if title and _is_valid_http_url(link):
            results.append({"title": title, "url": link, "snippet": snippet[:350]})
    return results


def _decode_bing_redirect(href: str) -> str:
    href = html.unescape(href)
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
    u = (qs.get("u") or [""])[0]
    if u.startswith("a1"):
        u = u[2:]
        u += "=" * (-len(u) % 4)
        try:
            return base64.urlsafe_b64decode(u).decode("utf-8", errors="replace")
        except Exception:
            return href
    return href


def _search_bing(query: str, limit: int = 5) -> list[dict[str, str]]:
    encoded = urllib.parse.urlencode({"q": query, "setlang": "en-US", "mkt": "en-US", "count": max(limit, 10)})
    url = f"https://www.bing.com/search?{encoded}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": BROWSER_UA,
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    with urllib.request.urlopen(req, timeout=20.0, context=ssl.create_default_context()) as resp:
        body = resp.read(1_000_000).decode("utf-8", errors="replace")

    results: list[dict[str, str]] = []
    for block in re.findall(r'<li class="b_algo".*?</li>', body, re.DOTALL):
        m = re.search(r'<h2[^>]*><a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', block, re.DOTALL)
        if not m:
            continue
        link = _decode_bing_redirect(m.group(1))
        title = re.sub(r"<[^>]+>", "", html.unescape(m.group(2))).strip()
        sn = re.search(r"<p[^>]*>(.*?)</p>", block, re.DOTALL)
        snippet = re.sub(r"<[^>]+>", "", html.unescape(sn.group(1))).strip() if sn else ""
        if title and _is_valid_http_url(link):
            results.append({"title": title, "url": link, "snippet": snippet[:350]})
        if len(results) >= limit:
            break
    return results


def web_search(
    query: str,
    *,
    searxng_url: str = "",
    tavily_api_key: str = "",
    search_provider: str = "auto",
    search_depth: str = "basic",
    limit: int = 7,
) -> dict[str, Any]:
    q = query.strip()
    if not q:
        return {"ok": False, "error": "Search query cannot be empty", "results": []}

    available: dict[str, Any] = {}
    if tavily_api_key.strip():
        available["tavily"] = lambda: _search_tavily(q, tavily_api_key.strip(), limit=limit, search_depth=search_depth)
    if searxng_url.strip():
        available["searxng"] = lambda: _search_searxng(q, searxng_url.strip(), limit=limit)
    available["bing"] = lambda: _search_bing(q, limit=limit)
    available["duckduckgo"] = lambda: _search_duckduckgo(q, limit=limit)

    pref = str(search_provider or "auto").strip().lower()
    if str(search_depth).lower() in ("advanced", "deep") and "tavily" in available:
        order = ["tavily", "searxng", "bing", "duckduckgo"]
    elif pref in available:
        order = [pref, "tavily", "searxng", "bing", "duckduckgo"]
    else:
        # Default cascade: Tavily AI Search (clean primary sources) -> private self-hosted SearXNG backup -> Bing -> DuckDuckGo
        order = ["tavily", "searxng", "bing", "duckduckgo"]

    attempts = [(name, available[name]) for name in dict.fromkeys(order) if name in available]
    errors: list[str] = []
    for name, fn in attempts:
        try:
            results = fn()
        except Exception as exc:
            errors.append(f"{name}: {exc}")
            continue
        if results:
            return {"ok": True, "query": q, "results": results, "backend": name}
        errors.append(f"{name}: no results")

    return {
        "ok": False,
        "query": q,
        "error": "All search backends returned nothing: " + "; ".join(errors),
        "results": [],
    }
