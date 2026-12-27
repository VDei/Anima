"""SQLite FTS5 tool-output offload buffer (inspired by context-mode).

Keeps large outputs from `read_page`, `run_shell`, `web_search`, and `feeds` out of the
LLM context window while keeping 100% of the raw text searchable via SQLite FTS5.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

from ..memory.recall import _UNCUT, Question, cut_out, foreign_words
from ..store import Store, utc_now
from .connectors import wrap_untrusted_external
from .documents import UNTRUSTED_DOC_BANNER, wrap_untrusted_document
from .web import UNTRUSTED_WEB_BANNER, redact_all_secrets, wrap_untrusted_web

OFFLOAD_THRESHOLD = 4000
PREVIEW_HEAD = 1400
PREVIEW_TAIL = 300
OFFLOAD_TOOLS = {"read_page", "run_shell", "web_search", "feeds", "browser", "mcp"}
WEB_UNTRUSTED_TOOLS = frozenset({"read_page", "web_search", "feeds"})
_CUT_RE = re.compile(r"\.\.\.\[truncated|characters of the output were kept")  # so the tools say it at the end of what they give
MARKED = "instr(content, '<untrusted_') > 0 AS marked"  # words of others stand in it between marks of their own, as in a letter that she has kept


_NOT_DONE_RE = re.compile(
    r"Error\b|Tool '|Could not |Home limit |Not added|Subscribe failed|Shell refused|exit=(?!0\b)|Browser error|Unknown |\{\s*\"ok\": false|\(Interrupted by restart"
    r"|MCP (?:server|tool|client) |<untrusted_external_content source=\"mcp:[^>]*>\s*\[MCP tool reported error\]"
    r"|(?:Please p|P)rovide |No (?:unique being|animal|relationship proposal|subscription) |\w[\w #]{1,40} (?:not found|must be )"
    r"|\w[\w ]{2,40} (?:is|are) (?:currently |not )?(?:disabled|available|initialized|active)\b")


def not_done(result: str) -> bool:
    """Whether a tool says that it has not done what was asked, or may not have."""
    return bool(_NOT_DONE_RE.match(result) or (
        result.startswith(UNTRUSTED_WEB_BANNER)
        and re.search(r'<untrusted_web_content tool="(?:read_page|web_search)"[^>]*>\s*(?:Search|Page) error:', result[:1500])
    ))


def _framed(row: dict[str, Any], label: str, text: str, secret: str, *, kind: str = "") -> str:
    """A part of a long answer, marked as foreign if the whole answer was."""
    tool = str(row["tool_name"])
    if tool in WEB_UNTRUSTED_TOOLS:
        return wrap_untrusted_web(tool + kind, text, source_url=label, secret=secret)
    if tool in ("mcp", "browser"):
        return wrap_untrusted_external(f"{tool}:{label}", text)
    if tool == "room_file" and UNTRUSTED_DOC_BANNER in str(row["start"]):  # a document of somebody else, not her own notes
        return wrap_untrusted_document(label, text)
    if row["marked"]:
        return wrap_untrusted_external(f"{tool}:{label}", text)
    return text


def _safe_fts_query(store: Store, raw: str) -> str:
    question = Question(raw)
    tokens = re.findall(r"[\w]{2,}", raw, flags=re.UNICODE) or question.words
    if not tokens:
        return ""
    # What begins with fewer letters is a form of the word only if its end fits, as in `ціна` and `ціни`. In Chinese a word stands within a whole sentence.
    forms: set[str] = set()
    for word in question.words[:8]:
        if word[0] >= _UNCUT:
            forms.update(row["term"] for row in store.query("SELECT term FROM tool_outputs_words WHERE term >= ? AND instr(term, ?) LIMIT 200", (_UNCUT, word)))
        for start in (one for one in question.beginnings(word) if len(one) < 4 and word[0] < _UNCUT):
            forms.update(row["term"] for row in store.query("SELECT term FROM tool_outputs_words WHERE term >= ? AND term < ?", (start, start + "\U0010ffff"))
                         if question.word_for(row["term"]) == word)
    # Also `Заставу` if she asks for `застава`. With fewer letters it would be the beginning of too many other words.
    starts = [(not word.startswith(start), start) for word in question.words[:8] if word[0] < _UNCUT for start in question.beginnings(word) if len(start) > 3]
    return " OR ".join([*(f'"{t}"' for t in [*tokens[:8], *sorted(forms, key=lambda form: (len(form), form))[:200]]), *(f'"{start}"*' for _, start in sorted(starts)[:60])])


_AROUND_WORDS = "\"'`*.,;:!?()[]{}<>\u00ab\u00bb\u201c\u201d\u201e\u2018\u2019\u201a\u2026"  # she writes "deposit", (deposit) or deposit?


def _places(content: str, query: str, limit: int) -> list[tuple[str, int, int]]:
    """The places of an answer that hold words of a query, also in another form, those with most of them first, each with its beginning and end.

    One line can be the whole answer, as in minified JSON, so a long one is shown only around the match.
    """
    asked = query.lower().strip(_AROUND_WORDS) or query.lower()
    bare = [word.strip(_AROUND_WORDS) or word for word in asked.split()]
    terms = [part for word in bare for part in (word, *re.split(r"[/|+=&\u2013\u2014]", word)) if len(part) >= 2] or [" ".join(bare)]
    # As she has written them they count, too, so that `.env` comes before `environment`.
    terms = list(dict.fromkeys(terms + [word for word in query.lower().split() if len(word) >= 2]))[:12]
    pattern, question = re.compile("|".join(map(re.escape, terms)), re.IGNORECASE), Question(query)
    found, lines, starts, start = [], [], [], 0
    for n, raw in enumerate(content.splitlines(keepends=True)):
        line, end = raw.rstrip("\r\n"), 0
        for first, last, *_ in sorted([match.span() for match in pattern.finditer(line)] + question.forms_in(line)):
            if last > end:
                at = max(0, first - 250) if len(line) > 600 else 0
                end = at + 600
                part = line[at:end].lower()
                words = {word for _, _, word in question.forms_in(line[at:end])}
                found.append((max(sum(t in part for t in terms), len(words)) + (asked in part), n, at, start + at))
        lines.append(line)
        starts.append(start)
        start += len(raw)
    places = []
    for _, n, at, offset in sorted(found, key=lambda place: -place[0])[:limit]:
        rows = []
        for i in range(max(0, n - 1), min(len(lines), n + 2)):
            line = lines[i]
            if i != n and re.fullmatch(r"</?untrusted_[a-z_]+[^<>]*>", line):
                continue  # what stands between such marks gets some of its own
            if i != n:
                rows.append(f"L{i + 1}: {line[:300]}{'…' * (len(line) > 300)}")
            elif len(line) <= 600:
                rows.append(f"L{i + 1}: {line}")
            else:
                rows.append(f"L{i + 1}, offset {offset}: {'…' * (at > 0)}{line[at:at + 600]}{'…' * (at + 600 < len(line))}")
        last = min(len(lines), n + 2) - 1
        places.append(("\n".join(rows), starts[max(0, n - 1)], starts[last] + len(lines[last])))
    return places


class OutputBuffer:
    """Stores bulky tool outputs in SQLite FTS5 and serves targeted search/slices."""

    def __init__(self, store: Store) -> None:
        self.store = store
        # Whether the last read/search actually returned evidence. Error
        # diagnostics stay inspectable, including slices far past the heading.
        self.lookup_verified = False

    @staticmethod
    def _verified(row: dict[str, Any]) -> bool:
        if row["lookup_verified"] is not None:
            return bool(row["lookup_verified"])
        # Older homes kept the outcome only in the full output header.
        # A file, in contrast, can itself begin with diagnostic text.
        if row["tool_name"] == "feeds":
            # A single export could contain up to eight successes and
            # errors. The last success may be well past the preview.
            feed = row.get("content") or row["start"]
            headers = re.findall(r"^## (.+)$", feed, re.MULTILINE)
            if headers:
                return any(" — error: " not in header for header in headers)
        if row["tool_name"] in OFFLOAD_TOOLS and not_done(row["start"]):
            return False
        return not (row["tool_name"] in ("read_page", "web_search") and
                    re.search(r"<untrusted_web_content[^>]*>\s*(?:Search|Page) error:", row["start"]))

    def maybe_offload(
        self,
        *,
        being_id: str,
        episode_id: int | None,
        tool_name: str,
        label: str,
        content: str,
        threshold: int = OFFLOAD_THRESHOLD,
        force: bool = False,
        lookup_verified: bool | None = None,
    ) -> str:
        if (not force and tool_name not in OFFLOAD_TOOLS) or len(content) <= threshold:
            return content

        now = utc_now()
        # The label, often an address, stands inside the mark of the answer and must not close it.
        clean_label = re.sub(r"<(?=[\s/]*untrusted_)", "&lt;", str(label or tool_name).strip()[:200])
        ep_id = None if not episode_id or int(episode_id) <= 0 else int(episode_id)
        with self.store.tx() as c:
            # Her own notes and files are read again and again.
            same = c.execute(
                "SELECT id FROM tool_outputs WHERE being_id = ? AND tool_name = ? AND label = ? AND char_count = ? AND content = ? "
                "ORDER BY id DESC LIMIT 1", (being_id, tool_name, clean_label, len(content), content),
            ).fetchone() if force else None
            if same:  # she has it in her hands again, so it stays for another two weeks
                c.execute("UPDATE tool_outputs SET created_at = ?, episode_id = ?, lookup_verified = ? WHERE id = ?",
                          (now, ep_id, lookup_verified, same["id"]))
            elif force:  # a diary has a new line each time. Its earlier copies made the database a hundred times as large as the diary
                c.execute("DELETE FROM tool_outputs WHERE being_id = ? AND tool_name = ? AND label = ? AND episode_id IS NOT ?", (being_id, tool_name, clean_label, ep_id))
            out_id = same["id"] if same else int(c.execute(
                "INSERT INTO tool_outputs(being_id, episode_id, tool_name, label, content, char_count, created_at, lookup_verified) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (being_id, ep_id, tool_name, clean_label, content, len(content), now, lookup_verified),
            ).lastrowid)

        lines = content.count("\n") + 1
        head = content[:PREVIEW_HEAD].rstrip()
        tail = content[-PREVIEW_TAIL:].lstrip() if len(content) > PREVIEW_HEAD + PREVIEW_TAIL else ""
        if force and "<untrusted_" in content:
            head, tail = cut_out(content, 0, PREVIEW_HEAD), tail and cut_out(content, len(content) - PREVIEW_TAIL, len(content))
        parts = [
            head,
            f"\n... [{len(content):,} chars / {lines} lines offloaded to SQLite FTS5 as output #{out_id} ({clean_label})] ...",
        ]
        if tail:
            parts.append(f"... tail ...\n{tail}")
        parts.append(
            f"\nUse `inspect_output(action='search', output_id={out_id}, query='...')` or "
            f"`inspect_output(action='read', output_id={out_id}, offset=0, limit=3000)` to inspect details without bloating context."
        )
        return "\n".join(parts)

    def list_recent(self, being_id: str, *, limit: int = 10) -> list[dict[str, Any]]:
        return self.store.query(
            "SELECT id, episode_id, tool_name, label, char_count, created_at "
            "FROM tool_outputs WHERE being_id = ? ORDER BY id DESC LIMIT ?",
            (being_id, max(1, min(30, int(limit or 10)))),
        )

    def prune_web_outputs(self, *, ttl_days: int = 14, now_dt: datetime | None = None) -> dict[str, int]:
        """Delete aged offloaded web_search/read_page/browser rows whose episodes are done & consolidated, and copies of her own notes and files.

        Protects running, failed, unconsolidated, and orphaned-episode outputs.
        Relies on `tool_outputs_ad` AFTER DELETE trigger to keep `tool_outputs_fts` synchronized.
        """
        days = int(ttl_days)
        if days <= 0:
            rem = self.store.query_one(
                "SELECT COUNT(*) AS cnt, COALESCE(SUM(char_count), 0) AS bytes "
                "FROM tool_outputs WHERE tool_name IN ('web_search', 'read_page')"
            ) or {"cnt": 0, "bytes": 0}
            return {
                "deleted_rows": 0,
                "deleted_bytes": 0,
                "remaining_web_rows": int(rem["cnt"]),
                "remaining_web_bytes": int(rem["bytes"]),
            }
        cutoff = ((now_dt or datetime.now(timezone.utc)) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self.store.tx() as c:
            stats = c.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(SUM(o.char_count), 0) AS bytes "
                "FROM tool_outputs o LEFT JOIN episodes e ON e.id = o.episode_id "
                "WHERE o.created_at < ? "
                "AND (o.episode_id IS NULL OR (e.status = 'done' AND e.consolidated = 1))",
                (cutoff,),
            ).fetchone()
            deleted_rows = int(stats["cnt"] or 0) if stats else 0
            deleted_bytes = int(stats["bytes"] or 0) if stats else 0
            if deleted_rows > 0:
                c.execute(
                    "DELETE FROM tool_outputs WHERE id IN ("
                    "  SELECT o.id FROM tool_outputs o LEFT JOIN episodes e ON e.id = o.episode_id "
                    "  WHERE o.created_at < ? "
                    "  AND (o.episode_id IS NULL OR (e.status = 'done' AND e.consolidated = 1))"
                    ")",
                    (cutoff,),
                )
        rem = self.store.query_one(
            "SELECT COUNT(*) AS cnt, COALESCE(SUM(char_count), 0) AS bytes "
            "FROM tool_outputs WHERE tool_name IN ('web_search', 'read_page')"
        ) or {"cnt": 0, "bytes": 0}
        return {
            "deleted_rows": deleted_rows,
            "deleted_bytes": deleted_bytes,
            "remaining_web_rows": int(rem["cnt"]),
            "remaining_web_bytes": int(rem["bytes"]),
        }

    def read_slice(self, being_id: str, output_id: int, *, offset: int = 0, limit: int = 3000, secret: str = "") -> str:
        self.lookup_verified = False
        row = self.store.query_one(
            f"SELECT id, tool_name, label, content, lookup_verified, substr(content, 1, 1500) AS start, char_count, {MARKED} FROM tool_outputs WHERE id = ? AND being_id = ?",
            (int(output_id), being_id),
        )
        if not row:
            return f"Output #{output_id} not found."
        start = max(0, int(offset or 0))
        size = max(200, min(6000, int(limit or 3000)))
        text = str(row["content"])
        chunk = text[start:start + size]
        end = start + len(chunk)
        safe_label = redact_all_secrets(str(row["label"]), secret)
        header = f"[Output #{row['id']} · {row['tool_name']} · {safe_label} · chars {start}..{end} of {row['char_count']}]\n"
        if not chunk:
            return header + "(end of output)"
        self.lookup_verified = self._verified(row)
        framed = _framed(dict(row, marked=0), safe_label, chunk, secret)
        return header + (cut_out(text, start, end) if row["marked"] and framed == chunk and foreign_words(text, start, end) else framed)

    def search(self, being_id: str, query: str, *, output_id: int | None = None, limit: int = 5, secret: str = "") -> str:
        self.lookup_verified = False
        q = str(query or "").strip()
        if not q:
            return "Provide a non-empty 'query' to search offloaded outputs."

        if output_id is not None:
            row = self.store.query_one(
                f"SELECT id, tool_name, label, content, lookup_verified, substr(content, 1, 1500) AS start, {MARKED} FROM tool_outputs WHERE id = ? AND being_id = ?",
                (int(output_id), being_id),
            )
            if not row:
                return f"Output #{output_id} not found."
            text = str(row["content"])
            hits = _places(text, q, max(1, min(12, int(limit or 5))))
            if not hits:
                cut = " Only its beginning is kept here, so it may stand in the rest." if _CUT_RE.search(text[-300:]) else ""
                return f"No matches for '{q}' in output #{output_id}.{cut}"
            safe_label = redact_all_secrets(str(row["label"]), secret)
            self.lookup_verified = self._verified(row)
            joined = "\n---\n".join(hit for hit, _, _ in hits)
            framed = _framed(dict(row, marked=0), safe_label, joined, secret)
            if row["marked"] and framed == joined:  # the marks stand around what others have written, and not around her own words beside it
                framed = "\n---\n".join(_framed(dict(row, marked=foreign_words(text, start, end)), safe_label, hit, secret) for hit, start, end in hits)
            return f"Matches in output #{output_id} ({safe_label}):\n\n{framed}"

        fts_q = _safe_fts_query(self.store, q)
        if not fts_q:
            return f"No searchable terms in query '{q}'."
        # The best are chosen first. To cut a piece out of every answer that has one of the words takes much longer than to find them.
        rows = self.store.query(
            f"SELECT o.id, o.tool_name, o.label, o.char_count, o.lookup_verified, substr(o.content, 1, 1500) AS start, {MARKED.replace('content', 'o.content')}, "
            "       CASE WHEN o.tool_name='feeds' AND o.lookup_verified IS NULL THEN o.content END AS content, "
            "       snippet(tool_outputs_fts, 1, '>>', '<<', '...', 24) AS snip "
            "FROM tool_outputs_fts f "
            "JOIN tool_outputs o ON o.id = f.rowid "
            "WHERE tool_outputs_fts MATCH ? AND f.rowid IN ("
            "    SELECT o.id FROM tool_outputs_fts f JOIN tool_outputs o ON o.id = f.rowid "
            "    WHERE tool_outputs_fts MATCH ? AND o.being_id = ? ORDER BY bm25(tool_outputs_fts) LIMIT ?) "
            "ORDER BY bm25(tool_outputs_fts)",
            (fts_q, fts_q, being_id, max(1, min(10, int(limit or 5)))),
        )
        if not rows:
            cut = [f"#{row['id']}" for row in self.store.query("SELECT id, substr(content, -300) AS tail FROM tool_outputs WHERE being_id = ? ORDER BY id DESC LIMIT 30", (being_id,))
                   if _CUT_RE.search(row["tail"])]
            return f"No offloaded tool outputs matched '{q}'." + f" Of {', '.join(cut[:5])} only the beginning is kept here, so it may stand in the rest." * bool(cut)
        self.lookup_verified = any(self._verified(row) for row in rows)
        out_lines = [f"Matches for '{q}' across offloaded outputs:"]
        for r in rows:
            safe_label = redact_all_secrets(str(r["label"]), secret)
            snip = str(r["snip"])
            if len(snip) > 600:  # a single word can be very long, for example encoded data
                at = max(0, snip.find(">>") - 250)
                snip = snip[at:at + 600]
            safe_snip = redact_all_secrets(snip, secret)
            shown = _framed(r, safe_label, safe_snip, secret, kind="_fts")
            out_lines.append(f"- #{r['id']} [{r['tool_name']} · {safe_label} ({r['char_count']} chars)]:"
                             + (" " if shown == safe_snip else "\n") + shown)
        return "\n".join(out_lines)
