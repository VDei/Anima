"""Hybrid associative memory engine.

Combines SQLite FTS5 lexical matching with multilingual character 3-gram + word
TF-IDF cosine similarity (works across Ukrainian, English, Spanish, Russian, and
mixed-language conversations with zero external dependencies).
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from datetime import datetime, timezone
from typing import Any

from ..store import Store, utc_now
from .embeddings import EmbeddingClient, dense_cosine

_WORD_RE = re.compile(r"[^\W_]{2,}", re.UNICODE)
_WIKILINK_RE = re.compile(r"\[\[([^\]|]+?)(?:\|[^\]]+?)?\]\]")
_FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")


def extract_wikilinks(text: str) -> list[str]:
    """Extract unique [[Note Title]] targets (supporting [[Note Title|alias]]), ignoring code spans."""
    cleaned = _INLINE_CODE_RE.sub(" ", _FENCED_CODE_RE.sub(" ", str(text or "")))
    seen: set[str] = set()
    out: list[str] = []
    for raw in _WIKILINK_RE.findall(cleaned):
        title = raw.strip()
        low = title.lower()
        if title and low not in seen:
            seen.add(low)
            out.append(title)
    return out


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _recency_reinforcement_factor(
    created_at: str | None,
    last_accessed: str | None,
    access_count: int,
    importance: int,
    now_utc: datetime | None = None,
) -> float:
    """Zero-LLM Ebbinghaus-style recency + reinforcement factor in [0.65, 1.00].

    Frequently accessed and higher-importance memories decay much slower;
    the 0.65 floor guarantees exact older matches remain findable when queried.
    """
    now = now_utc or datetime.now(timezone.utc)
    dt_c = _parse_iso(created_at)
    dt_a = _parse_iso(last_accessed)
    ref = max([d for d in (dt_c, dt_a) if d is not None], default=None)
    if ref is None:
        return 1.0
    age_days = max(0.0, (now - ref).total_seconds() / 86400.0)
    imp = max(1, min(5, int(importance or 3)))
    acc = max(0, int(access_count or 0))
    half_life = (21.0 + 14.0 * imp) * (1.0 + 0.35 * math.log1p(acc))
    return 0.65 + 0.35 * (0.5 ** (age_days / half_life))


def _tokenize_hybrid(text: str) -> Counter[str]:
    """Produce a weighted bag of lowercased words + character 3-grams for inflection tolerance."""
    low = text.lower()
    words = _WORD_RE.findall(low)
    counts: Counter[str] = Counter()
    for w in words:
        counts[f"w:{w}"] += 2
        if len(w) >= 4:
            for i in range(len(w) - 2):
                counts[f"g:{w[i:i + 3]}"] += 1
    return counts


def _cosine(a: Counter[str], b: Counter[str]) -> float:
    if not a or not b:
        return 0.0
    shared = set(a.keys()) & set(b.keys())
    if not shared:
        return 0.0
    dot = sum(a[k] * b[k] for k in shared)
    norm_a = math.sqrt(sum(v * v for v in a.values()))
    norm_b = math.sqrt(sum(v * v for v in b.values()))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def _fts_query(query: str) -> str:
    words = _WORD_RE.findall(query.lower())
    if not words:
        return ""
    # Prefix-match each token with OR so partial inflections still match in FTS5
    unique = list(dict.fromkeys(words[:12]))
    return " OR ".join(f'"{w}"*' for w in unique)


class MemoryEngine:
    def __init__(self, store: Store, embeddings: EmbeddingClient | None = None) -> None:
        self.store = store
        self.embeddings = embeddings

    def add_memory(
        self,
        being_id: str,
        content: str,
        *,
        kind: str = "note",
        importance: int = 3,
        tags: list[str] | None = None,
        episode_id: int | None = None,
        supersedes_id: int | None = None,
    ) -> int:
        text = content.strip()
        if not text:
            raise ValueError("Memory content cannot be empty")
        imp = max(1, min(5, int(importance)))
        clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()][:10]
        now = utc_now()
        sup_target = int(supersedes_id) if supersedes_id else None
        with self.store.tx() as c:
            if sup_target is not None:
                old_row = c.execute(
                    "SELECT id FROM memories WHERE id = ? AND being_id = ?",
                    (sup_target, being_id),
                ).fetchone()
                if old_row is None:
                    sup_target = None
            cur = c.execute(
                "INSERT INTO memories(being_id, kind, content, importance, tags, episode_id, created_at, last_accessed) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (being_id, kind, text, imp, json.dumps(clean_tags, ensure_ascii=False), episode_id, now, now),
            )
            mid = int(cur.lastrowid)
            if sup_target is not None and sup_target != mid:
                c.execute(
                    "UPDATE memories SET superseded_by = ? WHERE id = ? AND being_id = ?",
                    (mid, sup_target, being_id),
                )
        if self.embeddings and self.embeddings.enabled:
            self.embeddings.index_memory(mid, text)
        return mid

    def recent_memories(self, being_id: str, limit: int = 8, *, include_superseded: bool = False) -> list[dict[str, Any]]:
        where_sup = "" if include_superseded else "AND superseded_by IS NULL "
        rows = self.store.query(
            f"SELECT id, kind, content, importance, tags, episode_id, created_at, last_accessed, access_count, superseded_by "
            f"FROM memories WHERE being_id = ? AND archived = 0 {where_sup}ORDER BY id DESC LIMIT ?",
            (being_id, limit),
        )
        for r in rows:
            try:
                r["tags"] = json.loads(r["tags"])
            except Exception:
                r["tags"] = []
        return rows

    def note_links(self, being_id: str, title: str, content: str) -> dict[str, list[str]]:
        """Return existing outgoing [[wikilink]] targets and incoming backlinks for a note."""
        all_notes = self.store.query(
            "SELECT title, content FROM notes WHERE being_id = ?",
            (being_id,),
        )
        title_map = {str(n["title"]).strip().lower(): str(n["title"]) for n in all_notes}
        self_low = title.strip().lower()
        outgoing: list[str] = []
        for target in extract_wikilinks(content):
            t_low = target.lower()
            if t_low != self_low and t_low in title_map and title_map[t_low] not in outgoing:
                outgoing.append(title_map[t_low])
        backlinks: list[str] = []
        for n in all_notes:
            nt = str(n["title"])
            if nt.strip().lower() == self_low:
                continue
            refs = {r.lower() for r in extract_wikilinks(str(n.get("content") or ""))}
            if self_low in refs and nt not in backlinks:
                backlinks.append(nt)
        return {"outgoing": outgoing, "backlinks": backlinks}

    def _resolve_latest_memory(self, being_id: str, start_id: int) -> dict[str, Any] | None:
        """Follow `superseded_by` chain safely (cycle-guarded) to the active correction."""
        visited: set[int] = set()
        cur_id: int | None = int(start_id)
        latest: dict[str, Any] | None = None
        for _ in range(10):
            if cur_id is None or cur_id in visited:
                break
            visited.add(cur_id)
            row = self.store.query_one(
                "SELECT id, kind, content, importance, tags, created_at, last_accessed, access_count, superseded_by "
                "FROM memories WHERE id = ? AND being_id = ?",
                (cur_id, being_id),
            )
            if row is None:
                break
            latest = row
            nxt = row.get("superseded_by")
            if not nxt:
                break
            cur_id = int(nxt)
        return latest

    def recall(
        self,
        being_id: str,
        query: str,
        *,
        limit: int = 8,
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Hybrid search across memories, notes (with 1-hop [[wikilinks]]), positions, and living mental models."""
        q = query.strip()
        if not q:
            return [
                {"source": "memory", "id": r["id"], "kind": r["kind"], "text": r["content"],
                 "importance": r["importance"], "created_at": r["created_at"], "score": 1.0}
                for r in self.recent_memories(being_id, limit=limit)
            ]

        q_vec = _tokenize_hybrid(q)
        fts_hits: dict[int, float] = {}
        ftsq = _fts_query(q)
        if ftsq:
            try:
                for row in self.store.query(
                    "SELECT m.id, bm25(memories_fts) AS rank "
                    "FROM memories_fts JOIN memories m ON m.id = memories_fts.rowid "
                    "WHERE memories_fts MATCH ? AND m.being_id = ? AND m.archived = 0 "
                    "ORDER BY rank LIMIT 30",
                    (ftsq, being_id),
                ):
                    # bm25 returns negative values (more negative = better)
                    fts_hits[int(row["id"])] = 1.0 / (1.0 + max(0.0, 10.0 + float(row["rank"])))
            except Exception:
                pass

        # Pull candidate pool: recent 250 active memories + any FTS hits
        pool = self.store.query(
            "SELECT id, kind, content, importance, tags, created_at, last_accessed, access_count, superseded_by "
            "FROM memories WHERE being_id = ? AND archived = 0 ORDER BY id DESC LIMIT 250",
            (being_id,),
        )
        seen_ids = {int(r["id"]) for r in pool}
        missing = [mid for mid in fts_hits if mid not in seen_ids]
        if missing:
            placeholders = ",".join("?" for _ in missing)
            pool.extend(self.store.query(
                f"SELECT id, kind, content, importance, tags, created_at, last_accessed, access_count, superseded_by "
                f"FROM memories WHERE being_id = ? AND id IN ({placeholders})",
                (being_id, *missing),
            ))

        q_dense = self.embeddings.embed(q) if (self.embeddings and self.embeddings.enabled) else None
        dense_map = self.embeddings.load_vectors([int(r["id"]) for r in pool]) if q_dense else {}

        results: list[dict[str, Any]] = []
        mem_result_by_id: dict[int, dict[str, Any]] = {}
        superseded_hits: list[tuple[int, int, float]] = []  # (old_id, sup_target_id, base_score)

        for row in pool:
            mid = int(row["id"])
            sim = _cosine(q_vec, _tokenize_hybrid(f"{row['content']} {row['tags']}"))
            fts_score = fts_hits.get(mid, 0.0)
            sem_score = max(0.0, dense_cosine(q_dense, dense_map[mid])) if (q_dense and mid in dense_map) else 0.0
            has_match = sim > 0.05 or fts_score > 0.0 or sem_score > 0.0
            imp_boost = 0.04 * int(row["importance"]) if has_match else 0.0
            acc_count = int(row.get("access_count") or 0)
            acc_boost = min(0.06, 0.015 * math.log1p(acc_count)) if has_match else 0.0
            if sem_score > 0.0:
                base_score = sem_score * 0.50 + sim * 0.30 + fts_score * 0.20 + imp_boost + acc_boost
            else:
                base_score = sim * 0.72 + fts_score * 0.28 + imp_boost + acc_boost
            decay = _recency_reinforcement_factor(
                row.get("created_at"), row.get("last_accessed"), acc_count, int(row["importance"]), now_utc=now_utc
            )
            score = base_score * decay
            if score > 0.06:
                sup_by = row.get("superseded_by")
                if sup_by:
                    superseded_hits.append((mid, int(sup_by), score))
                    entry = {
                        "source": "memory",
                        "id": mid,
                        "kind": row["kind"],
                        "text": f"[OUTDATED — superseded by #{int(sup_by)}] {row['content']}",
                        "importance": row["importance"],
                        "created_at": row["created_at"],
                        "superseded_by": int(sup_by),
                        "score": round(score * 0.35, 4),
                    }
                else:
                    entry = {
                        "source": "memory",
                        "id": mid,
                        "kind": row["kind"],
                        "text": row["content"],
                        "importance": row["importance"],
                        "created_at": row["created_at"],
                        "score": round(score, 4),
                    }
                results.append(entry)
                mem_result_by_id[mid] = entry

        # Follow contradiction chains: if an outdated memory matched, surface its latest active correction first!
        for old_id, sup_target_id, old_score in superseded_hits:
            latest = self._resolve_latest_memory(being_id, sup_target_id)
            if not latest:
                continue
            lid = int(latest["id"])
            if old_id in mem_result_by_id and lid != sup_target_id:
                mem_result_by_id[old_id]["superseded_by"] = lid
                mem_result_by_id[old_id]["text"] = mem_result_by_id[old_id]["text"].replace(
                    f"#{sup_target_id}]", f"#{lid}]", 1
                )
            boosted = round(min(1.5, max(old_score * 1.05, 0.12)), 4)
            if lid in mem_result_by_id:
                if boosted > mem_result_by_id[lid]["score"]:
                    mem_result_by_id[lid]["score"] = boosted
            else:
                corr_entry = {
                    "source": "memory",
                    "id": lid,
                    "kind": latest["kind"],
                    "text": f"{latest['content']} (updates outdated memory #{old_id})",
                    "importance": latest["importance"],
                    "created_at": latest["created_at"],
                    "score": boosted,
                }
                results.append(corr_entry)
                mem_result_by_id[lid] = corr_entry

        # Also check notes + 1-hop [[wikilink]] graph expansion
        all_notes = self.store.query(
            "SELECT id, title, content, updated_at FROM notes WHERE being_id = ? ORDER BY updated_at DESC LIMIT 80",
            (being_id,),
        )
        notes_by_title = {str(n["title"]).strip().lower(): n for n in all_notes}
        note_result_ids: set[int] = set()
        strong_note_hits: list[tuple[dict[str, Any], float]] = []
        for nrow in all_notes:
            sim = _cosine(q_vec, _tokenize_hybrid(f"{nrow['title']} {nrow['content'][:2000]}"))
            if sim > 0.08:
                snippet = nrow["content"][:400] + ("..." if len(nrow["content"]) > 400 else "")
                nscore = round(sim * 0.85, 4)
                results.append({
                    "source": "note",
                    "id": int(nrow["id"]),
                    "title": nrow["title"],
                    "text": f"[{nrow['title']}] {snippet}",
                    "created_at": nrow["updated_at"],
                    "score": nscore,
                })
                note_result_ids.add(int(nrow["id"]))
                if sim > 0.14:
                    strong_note_hits.append((nrow, nscore))

        for parent_note, parent_score in strong_note_hits[:3]:
            for target in extract_wikilinks(str(parent_note.get("content") or ""))[:4]:
                linked = notes_by_title.get(target.lower())
                if linked is None or int(linked["id"]) in note_result_ids:
                    continue
                snippet = linked["content"][:360] + ("..." if len(linked["content"]) > 360 else "")
                results.append({
                    "source": "note",
                    "id": int(linked["id"]),
                    "title": linked["title"],
                    "text": f"[{linked['title']}] (linked from [[{parent_note['title']}]]) {snippet}",
                    "created_at": linked["updated_at"],
                    "score": round(parent_score * 0.78, 4),
                })
                note_result_ids.add(int(linked["id"]))

        # Also check positions
        for prow in self.store.query(
            "SELECT id, topic, stance, reasoning, confidence, updated_at FROM positions WHERE being_id = ?",
            (being_id,),
        ):
            sim = _cosine(q_vec, _tokenize_hybrid(f"{prow['topic']} {prow['stance']} {prow['reasoning']}"))
            if sim > 0.08:
                results.append({
                    "source": "position",
                    "id": int(prow["id"]),
                    "topic": prow["topic"],
                    "text": f"Position on '{prow['topic']}' (confidence {prow['confidence']:.2f}): {prow['stance']} — {prow['reasoning']}",
                    "created_at": prow["updated_at"],
                    "score": round(sim * 0.9, 4),
                })

        # Also check Living Mental Models (full untruncated summary + caveat)
        for mrow in self.store.query(
            "SELECT id, subject, summary, caveat, confidence, evidence_count, updated_at FROM mental_models WHERE being_id = ?",
            (being_id,),
        ):
            caveat_txt = (mrow.get("caveat") or "").strip()
            sim = _cosine(q_vec, _tokenize_hybrid(f"{mrow['subject']} {mrow['summary']} {caveat_txt}"))
            if sim > 0.08:
                full_txt = (
                    f"Mental model '{mrow['subject']}' (confidence {float(mrow['confidence']):.0%}, "
                    f"refined {mrow['evidence_count']}x): {mrow['summary']}"
                )
                if caveat_txt:
                    full_txt += f" | Open check / caveat: {caveat_txt}"
                results.append({
                    "source": "mental_model",
                    "id": int(mrow["id"]),
                    "subject": mrow["subject"],
                    "text": full_txt,
                    "created_at": mrow["updated_at"],
                    "score": round(sim * 0.92, 4),
                })

        results.sort(key=lambda item: item["score"], reverse=True)
        top = results[:limit]

        # Touch access counters for returned memories
        mem_ids = [r["id"] for r in top if r["source"] == "memory"]
        if mem_ids:
            now = utc_now()
            with self.store.tx() as c:
                for mid in mem_ids:
                    c.execute(
                        "UPDATE memories SET last_accessed = ?, access_count = access_count + 1 WHERE id = ?",
                        (now, mid),
                    )
        return top

    def associate(self, being_id: str, cues: list[str], *, limit: int = 3) -> list[dict[str, Any]]:
        """Silently surface a few active associative memories triggered by incoming messages or intentions."""
        joined = " ".join(c.strip() for c in cues if c and c.strip())
        if len(joined) < 4:
            return []
        hits = self.recall(being_id, joined, limit=limit + 4)
        return [h for h in hits if h["score"] >= 0.14 and not h.get("superseded_by")][:limit]
