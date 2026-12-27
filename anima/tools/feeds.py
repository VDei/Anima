"""RSS & Atom feed subscriptions ('Windows to the World') — pure Python stdlib."""

from __future__ import annotations

import re
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

from ..core.habits import cut_short
from ..store import Store, utc_now
from .web import _BLOCK_RE, USER_AGENT, PublicHops, _is_public_url, _read_bounded, ascii_url, deadline_handlers, page_text, shown_markup, unescape, unpacked

MAX_FEED_BYTES = 1_000_000


# What stands in feeds as markup, also without an end. Between the same signs she reads `Vec<T>`, `the new <dialog> element` and `p <0.05, in patients aged >65`.
_MARKUP_RE = re.compile(
    r"</?(?:a|abbr|address|article|aside|audio|b|big|blockquote|br|button|caption|center|cite|code|col|colgroup|dd|del|details|div|dl|dt|em|embed|figcaption|figure|font|footer|form"
    r"|h[1-6]|header|hr|i|iframe|img|input|ins|kbd|label|li|link|main|mark|meta|nav|noscript|object|ol|p|param|path|picture|pre|q|s|samp|section|small|source|span|strike|strong|sub"
    r"|summary|sup|svg|table|tbody|td|tfoot|th|thead|time|tr|tt|u|ul|var|video|wbr)(?:\s[^<>]*|/)?>", re.IGNORECASE)


_ANY_TAG_RE = re.compile(r"<!doctype\b[^<>]*>|<\?xml\b[^<>]*>|</?([a-z][\w:.-]*)(?:\s[^<>]*|/)?>", re.IGNORECASE)
_WITHOUT_END = {"html", "head", "body", "p", "li", "br", "hr", "wbr", "td", "th", "tr", "dt", "dd", "thead", "tbody", "tfoot", "col"}  # as the standard allows


def _strip_tags(text: str) -> str:
    """The markup of the feed first, and then the signs that are written as `&lt;`. Some feeds write their markup so, too. A tag that has no end is a word:
    `Styling <audio> with CSS`, `Why the <script> tag still blocks your page`. So is `<Image src={photo} />`, as markup is written in small letters."""
    text = text or ""
    for _ in range(2):
        ends = {name.lower() for name in re.findall(r"</([a-zA-Z][\w:.-]*)\s*>", text)}
        bare = _ANY_TAG_RE.sub(lambda tag: " " if not tag[1] or tag[1].lower() in ends | _WITHOUT_END or "=" in tag[0] and (  # noqa: B023
            tag[0].endswith("/>") and tag[1][0].islower() or _MARKUP_RE.fullmatch(tag[0])) else tag[0], shown_markup(text, lone=True))
        had, text = bare != text, unescape(bare)
        if had or not _ANY_TAG_RE.search(text):  # beside markup, `&lt;img&gt;` is meant to be read
            break
    return " ".join(text.split())


def _plain(node: ET.Element) -> str:
    """A title or a summary can have markup of its own, which is a part of the feed. Without a blank, 2 and 15.00 in two cells were 215.00."""
    for one in node.iter():
        if _BLOCK_RE.fullmatch(f"<{_local(one.tag)}>"):
            one.text, one.tail = f" {one.text or ''}", f" {one.tail or ''}"
    return _strip_tags("".join(node.itertext()))


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


class _Builder(ET.TreeBuilder):
    """A feed can define entities that stand for others, and a short one then unfolds to a hundred times its size."""

    size = 0

    def _count(self, *texts: str) -> None:
        self.size += sum(map(len, texts))
        if self.size > MAX_FEED_BYTES:
            raise ValueError(f"The text of the feed has more than {MAX_FEED_BYTES:,} characters.")

    def start(self, tag: str, attrs: dict[str, str]) -> ET.Element:
        self._count("<x/>", *attrs.values())  # an entity can stand for elements too, and each takes at least so much of a feed
        return super().start(tag, attrs)

    def data(self, data: str) -> None:
        self._count(data)
        super().data(data)


def _when(said: str) -> float:
    try:
        date = parsedate_to_datetime(said) if re.match(r"\s*(?:[A-Za-z]{3,9},\s*)?\d{1,2}\s+[A-Za-z]", said) else datetime.fromisoformat(said.strip().replace("Z", "+00:00"))
        return (date if date.tzinfo else date.replace(tzinfo=timezone.utc)).timestamp()
    except (TypeError, ValueError, OverflowError):
        return 0.0


def parse_feed_xml(raw_xml: str | bytes, *, limit: int = 8, offset: int = 0) -> dict[str, Any]:
    """The title of a feed and some of its entries. If all of them have a date, the newest come first, whatever their order is."""
    parsed = _parse_feed(raw_xml)
    items = parsed["items"]
    dates = [_when(it["published"]) for it in items]
    if items and all(dates):
        items = [it for _, _, it in sorted(((-date, n, it) for n, (date, it) in enumerate(zip(dates, items))), key=lambda one: one[:2])]
    return {**parsed, "items": items[offset:offset + limit], "more": max(0, len(items) - offset - limit)}


def _parse_feed(raw_xml: str | bytes, *, limit: int = 1000) -> dict[str, Any]:
    root = ET.fromstring(raw_xml, parser=ET.XMLParser(target=_Builder()))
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
                            it["summary"] = cut_short(_plain(sub), 280)
                if it["title"] or it["link"]:
                    items.append(it)
    elif kind != "feed":  # a sitemap, for example, or a page
        raise ValueError(f"This is no RSS or Atom feed, but <{kind[:40]}>.")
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
                            it["summary"] = cut_short(_plain(sub), 280)
                it["link"] = links.get("alternate") or next(iter(links.values()), "")
                if it["title"] or it["link"]:
                    items.append(it)

    return {"title": title or "Untitled Feed", "items": items}


def fetch_feed(url: str, *, limit: int = 8, offset: int = 0, timeout: float = 15.0) -> dict[str, Any]:
    ok, err = _is_public_url(url)
    if not ok:
        return {"ok": False, "url": url, "error": err, "items": []}
    req = urllib.request.Request(
        ascii_url(url),
        headers={"User-Agent": USER_AGENT, "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml"},
    )
    try:
        with urllib.request.build_opener(PublicHops(), *deadline_handlers(2 * timeout, public_only=True)).open(req, timeout=timeout) as resp:
            raw, charset = unpacked(_read_bounded(resp, MAX_FEED_BYTES, 2 * timeout), resp, MAX_FEED_BYTES), resp.headers.get_content_charset()
        text = page_text(raw, charset)  # without a charset in the header, the one in the first line of the XML counts
        if "\ufffd" in text and "\ufffd" not in (other := page_text(raw, None)):  # and also if the header is wrong: PHP writes UTF-8 for everything
            text = other
        try:
            parsed = parse_feed_xml(raw if b"\0" in raw[:4] else text.lstrip(), limit=limit, offset=offset)  # the parser knows UTF-16 itself
        except ET.ParseError:  # the header may be wrong
            parsed = parse_feed_xml(page_text(raw, None).lstrip(), limit=limit, offset=offset)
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

    def read_feeds(self, being_id: str, *, url: str = "", offset: int = 0, limit_per_feed: int = 8) -> str:
        return self.read_with_status(being_id, url=url, offset=offset, limit_per_feed=limit_per_feed)[0]

    def read_with_status(self, being_id: str, *, url: str = "", offset: int = 0,
                         limit_per_feed: int = 8) -> tuple[str, bool]:
        """Report whether at least one source was fetched, even if it had no entries."""
        if url.strip():
            targets = [{"title": url.strip(), "url": url.strip()}]
        else:
            targets = self.list_feeds(being_id)
        if not targets:
            return "You are not subscribed to any RSS/Atom feeds yet. Use feeds(action='subscribe', url=...) to add one.", False

        now = utc_now()
        sections: list[str] = []
        fetched_any = False
        for f in targets[:8]:
            res = fetch_feed(f["url"], limit=25 if url.strip() else limit_per_feed, offset=offset if url.strip() else 0)
            if not res["ok"]:
                sections.append(f"## {f['title']} — error: {res.get('error')}")
                continue
            fetched_any = True
            with self.store.tx() as c:
                c.execute("UPDATE feeds SET last_checked_at = ? WHERE being_id = ? AND url = ?", (now, being_id, f["url"]))
            lines = [f"## {res['title']} ({f['url']})"]
            for it in res["items"]:
                pub = f" [{it['published']}]" if it.get("published") else ""
                lines.append(f"- **{it['title']}**{pub}\n  {it['link']}\n  {it['summary']}")
            if res.get("more"):
                lines.append(f"({res['more']} more entries. The next ones: feeds(action='read', url='{f['url']}', offset={(offset if url.strip() else 0) + len(res['items'])}))")
            sections.append("\n".join(lines))
        if len(targets) > 8:
            sections.append("Not read this time. Read them one by one with url: " + ", ".join(f["url"] for f in targets[8:]))
        return "\n\n".join(sections), fetched_any
