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
from typing import Any

from ..store import Store, utc_now
from .embeddings import EmbeddingClient, dense_cosine

_WORD_RE = re.compile(r"[^\W_]{2,}", re.UNICODE)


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
    ) -> int:
        text = content.strip()
        if not text:
            raise ValueError("Memory content cannot be empty")
        imp = max(1, min(5, int(importance)))
        clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()][:10]
        now = utc_now()
        with self.store.tx() as c:
            cur = c.execute(
                "INSERT INTO memories(being_id, kind, content, importance, tags, episode_id, created_at, last_accessed) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (being_id, kind, text, imp, json.dumps(clean_tags, ensure_ascii=False), episode_id, now, now),
            )
            mid = int(cur.lastrowid)
        if self.embeddings and self.embeddings.enabled:
            self.embeddings.index_memory(mid, text)
        return mid

    def recent_memories(self, being_id: str, limit: int = 8) -> list[dict[str, Any]]:
        rows = self.store.query(
            "SELECT id, kind, content, importance, tags, episode_id, created_at, access_count "
            "FROM memories WHERE being_id = ? AND archived = 0 ORDER BY id DESC LIMIT ?",
            (being_id, limit),
        )
        for r in rows:
            try:
                r["tags"] = json.loads(r["tags"])
            except Exception:
                r["tags"] = []
        return rows

    def recall(self, being_id: str, query: str, *, limit: int = 8) -> list[dict[str, Any]]:
        """Hybrid search across memories, notes, and positions for this being."""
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
            "SELECT id, kind, content, importance, tags, created_at FROM memories "
            "WHERE being_id = ? AND archived = 0 ORDER BY id DESC LIMIT 250",
            (being_id,),
        )
        seen_ids = {int(r["id"]) for r in pool}
        missing = [mid for mid in fts_hits if mid not in seen_ids]
        if missing:
            placeholders = ",".join("?" for _ in missing)
            pool.extend(self.store.query(
                f"SELECT id, kind, content, importance, tags, created_at FROM memories "
                f"WHERE being_id = ? AND id IN ({placeholders})",
                (being_id, *missing),
            ))

        q_dense = self.embeddings.embed(q) if (self.embeddings and self.embeddings.enabled) else None
        dense_map = self.embeddings.load_vectors([int(r["id"]) for r in pool]) if q_dense else {}

        results: list[dict[str, Any]] = []
        for row in pool:
            mid = int(row["id"])
            sim = _cosine(q_vec, _tokenize_hybrid(f"{row['content']} {row['tags']}"))
            fts_score = fts_hits.get(mid, 0.0)
            sem_score = max(0.0, dense_cosine(q_dense, dense_map[mid])) if (q_dense and mid in dense_map) else 0.0
            imp_boost = 0.04 * int(row["importance"])
            if sem_score > 0.0:
                score = sem_score * 0.50 + sim * 0.30 + fts_score * 0.20 + imp_boost
            else:
                score = sim * 0.72 + fts_score * 0.28 + (imp_boost if (sim > 0.05 or fts_score > 0) else 0.0)
            if score > 0.06:
                results.append({
                    "source": "memory",
                    "id": mid,
                    "kind": row["kind"],
                    "text": row["content"],
                    "importance": row["importance"],
                    "created_at": row["created_at"],
                    "score": round(score, 4),
                })

        # Also check notes
        for nrow in self.store.query(
            "SELECT id, title, content, updated_at FROM notes WHERE being_id = ? ORDER BY updated_at DESC LIMIT 80",
            (being_id,),
        ):
            sim = _cosine(q_vec, _tokenize_hybrid(f"{nrow['title']} {nrow['content'][:2000]}"))
            if sim > 0.08:
                snippet = nrow["content"][:400] + ("..." if len(nrow["content"]) > 400 else "")
                results.append({
                    "source": "note",
                    "id": int(nrow["id"]),
                    "title": nrow["title"],
                    "text": f"[{nrow['title']}] {snippet}",
                    "created_at": nrow["updated_at"],
                    "score": round(sim * 0.85, 4),
                })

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
        """Silently surface a few associative memories triggered by incoming messages or intentions."""
        joined = " ".join(c.strip() for c in cues if c and c.strip())
        if len(joined) < 4:
            return []
        hits = self.recall(being_id, joined, limit=limit + 2)
        return [h for h in hits if h["score"] >= 0.14][:limit]
