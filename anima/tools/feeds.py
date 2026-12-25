"""RSS & Atom feed subscriptions ('Windows to the World') — pure Python stdlib."""

from __future__ import annotations

import re
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any

from ..store import Store, utc_now
from .web import USER_AGENT, _is_public_url, _read_bounded, deadline_handlers, page_text, strip_tags, unescape

MAX_FEED_BYTES = 1_000_000


def _strip_tags(text: str) -> str:
    return " ".join(strip_tags(unescape(text or "")).split())


def _plain(node: ET.Element) -> str:
    return _strip_tags("".join(node.itertext()))  # a title or a summary can have markup of its own


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def parse_feed_xml(raw_xml: str | bytes, *, limit: int = 8) -> dict[str, Any]:
    root = ET.fromstring(raw_xml)
    kind = _local(root.tag)
    title = ""
    items: list[dict[str, str]] = []

    if kind == "rss" or any(_local(ch.tag) == "channel" for ch in root):
        chan = next((ch for ch in root if _local(ch.tag) == "channel"), root)
        for ch in (*chan, *(ch for ch in root if chan is not root and _local(ch.tag) == "item")):  # in RSS 1.0 they stand beside the channel
            tag = _local(ch.tag)
            if tag == "title" and not title:
                title = _plain(ch)
            elif tag == "item" and len(items) < limit:
                it: dict[str, str] = {"title": "", "link": "", "published": "", "summary": ""}
                for sub in ch:
                    st = _local(sub.tag)
                    if st == "title":
                        it["title"] = it["title"] or _plain(sub)
                    elif st == "link":
                        it["link"] = it["link"] or (sub.text or "").strip()
                    elif st in ("pubdate", "date", "published"):
                        it["published"] = (sub.text or "").strip()[:32]
                    elif st in ("description", "summary", "encoded"):
                        if not it["summary"]:
                            it["summary"] = _plain(sub)[:280]
                if it["title"] or it["link"]:
                    items.append(it)
    else:
        # Atom feed
        for ch in root:
            tag = _local(ch.tag)
            if tag == "title" and not title:
                title = _plain(ch)
            elif tag == "entry" and len(items) < limit:
                it = {"title": "", "link": "", "published": "", "summary": ""}
                links: dict[str, str] = {}  # to the page itself, to its comments, to this entry
                for sub in ch:
                    st = _local(sub.tag)
                    if st == "title":
                        it["title"] = _plain(sub)
                    elif st == "link":
                        href = sub.attrib.get("href") or (sub.text or "")
                        if href.strip():
                            links.setdefault(sub.attrib.get("rel", "alternate"), href.strip())
                    elif st in ("published", "updated"):
                        if not it["published"]:
                            it["published"] = (sub.text or "").strip()[:32]
                    elif st in ("summary", "content"):
                        if not it["summary"]:
                            it["summary"] = _plain(sub)[:280]
                it["link"] = links.get("alternate") or next(iter(links.values()), "")
                if it["title"] or it["link"]:
                    items.append(it)

    return {"title": title or "Untitled Feed", "items": items}


class _PublicHops(urllib.request.HTTPRedirectHandler):
    """Feeds often move, so redirects are followed, but not inside. A proxy connects by itself, so the address counts, not only the connection."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        ok, err = _is_public_url(newurl.partition("?")[0])
        if not ok:
            raise ValueError(err)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_feed(url: str, *, limit: int = 8, timeout: float = 15.0) -> dict[str, Any]:
    ok, err = _is_public_url(url)
    if not ok:
        return {"ok": False, "url": url, "error": err, "items": []}
    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml"},
    )
    try:
        with urllib.request.build_opener(_PublicHops(), *deadline_handlers(2 * timeout, public_only=True)).open(req, timeout=timeout) as resp:
            raw, charset = _read_bounded(resp, MAX_FEED_BYTES, 2 * timeout), resp.headers.get_content_charset()
        try:  # without a charset in the header, the one in the first line of the XML counts
            parsed = parse_feed_xml(raw if b"\0" in raw[:4] else page_text(raw, charset), limit=limit)  # the parser knows UTF-16 itself
        except ET.ParseError:  # the header may be wrong
            parsed = parse_feed_xml(page_text(raw, None), limit=limit)
        return {"ok": True, "url": url, **parsed}
    except Exception as exc:
        return {"ok": False, "url": url, "error": f"Feed error: {exc}", "items": []}


class FeedManager:
    """Manages RSS/Atom subscriptions chosen freely by each being."""

    MAX_FEEDS_PER_BEING = 20

    def __init__(self, store: Store) -> None:
        self.store = store

    def list_feeds(self, being_id: str) -> list[dict[str, Any]]:
        return self.store.query(
            "SELECT id, title, url, last_checked_at, created_at FROM feeds WHERE being_id = ? ORDER BY id ASC",
            (being_id,),
        )

    def subscribe(self, being_id: str, url: str, *, title: str = "") -> dict[str, Any]:
        existing = self.list_feeds(being_id)
        if len(existing) >= self.MAX_FEEDS_PER_BEING:
            return {"ok": False, "error": f"Feed limit reached ({self.MAX_FEEDS_PER_BEING})."}
        fetched = fetch_feed(url.strip(), limit=3)
        if not fetched["ok"]:
            return fetched
        final_title = title.strip()[:120] or fetched["title"][:120]
        now = utc_now()
        with self.store.tx() as c:
            c.execute(
                "INSERT INTO feeds(being_id, title, url, last_checked_at, created_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(being_id, url) DO UPDATE SET title = excluded.title, last_checked_at = excluded.last_checked_at",
                (being_id, final_title, url.strip(), now, now),
            )
        return {"ok": True, "title": final_title, "url": url.strip(), "sample_items": fetched["items"]}

    def unsubscribe(self, being_id: str, ref: str) -> str:
        cleaned = ref.strip()
        with self.store.tx() as c:
            # SQLite's built-in lower() only handles ASCII.
            found = [row["id"] for row in c.execute("SELECT id, url, title FROM feeds WHERE being_id = ?", (being_id,)).fetchall()
                     if cleaned in (row["url"], str(row["id"])) or cleaned and cleaned.casefold() == row["title"].casefold()]
            c.executemany("DELETE FROM feeds WHERE id = ?", [(one,) for one in found])
        return f"Unsubscribed from '{cleaned}'." if found else f"No subscription found matching '{cleaned}'."

    def read_feeds(self, being_id: str, *, url: str = "", limit_per_feed: int = 5) -> str:
        if url.strip():
            targets = [{"title": url.strip(), "url": url.strip()}]
        else:
            targets = self.list_feeds(being_id)
        if not targets:
            return "You are not subscribed to any RSS/Atom feeds yet. Use feeds(action='subscribe', url=...) to add one."

        now = utc_now()
        sections: list[str] = []
        for f in targets[:8]:
            res = fetch_feed(f["url"], limit=limit_per_feed)
            if not res["ok"]:
                sections.append(f"## {f['title']} — error: {res.get('error')}")
                continue
            with self.store.tx() as c:
                c.execute("UPDATE feeds SET last_checked_at = ? WHERE being_id = ? AND url = ?", (now, being_id, f["url"]))
            lines = [f"## {res['title']} ({f['url']})"]
            for it in res["items"]:
                pub = f" [{it['published']}]" if it.get("published") else ""
                lines.append(f"- **{it['title']}**{pub}\n  {it['link']}\n  {it['summary']}")
            sections.append("\n".join(lines))
        if len(targets) > 8:
            sections.append("Not read this time. Read them one by one with url: " + ", ".join(f["url"] for f in targets[8:]))
        return "\n\n".join(sections)
