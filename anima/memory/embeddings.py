"""Semantic vector embeddings engine (pure stdlib).

Supports local Ollama (`ollama:bge-m3`, `ollama:nomic-embed-text`), OpenAI-compatible
servers (`unsloth:...`, `lmstudio:...`, `openai:text-embedding-3-small`), and Google
Gemini (`gemini:gemini-embedding-2`). Without an answer lexical + trigram recall
keeps working, the log says once what is wrong, and so does `anima doctor --live`.
"""

from __future__ import annotations

import heapq
import json
import logging
import math
import time
import urllib.parse

from ..config import Config
from ..providers.base import http_json, parse_model_spec
from ..store import Store, utc_now

log = logging.getLogger("anima.embeddings")


def _cosine_with_norm(a: list[float], norm_a: float, b: list[float]) -> float:
    """Fast cosine similarity when caller precomputes the query vector L2 norm."""
    if not a or not b or norm_a == 0.0 or len(a) != len(b):
        return 0.0
    dot = 0.0
    nb_sq = 0.0
    for x, y in zip(a, b):
        dot += x * y
        nb_sq += y * y
    if nb_sq == 0.0:
        return 0.0
    return dot / (norm_a * math.sqrt(nb_sq))


def dense_cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    na = math.sqrt(sum(x * x for x in a))
    return _cosine_with_norm(a, na, b)


def _signs(vector: list[float]) -> bytes:
    """One bit for each float. Vectors of a similar meaning differ in few of them."""
    return int("1" + "".join("1" if x > 0 else "0" for x in vector), 2).to_bytes(len(vector) // 8 + 1, "big")


class EmbeddingClient:
    """Computes and stores semantic dense vectors for memories."""

    def __init__(self, store: Store, config: Config) -> None:
        self.store = store
        self.config = config
        self.problem = ""  # why the last text got no vector
        self._away: tuple[Any, float] = (None, 0.0)  # a server that does not answer, and until when it is left alone

    @property
    def model_spec(self) -> str:
        return str(self.config.embedding_model or "").strip()

    @property
    def enabled(self) -> bool:
        return bool(self.model_spec)

    def embed(self, text: str) -> list[float] | None:
        spec_str = self.model_spec
        cleaned = text.strip()[:4000]
        if not spec_str or not cleaned:
            return None
        server = None
        try:
            server = spec_str, self.config.provider_settings(parse_model_spec(spec_str).provider).get("base_url")
            if self._away[0] == server and time.monotonic() < self._away[1]:
                return None
            vector = self._ask(spec_str, cleaned)
            problem = "" if vector else "the answer holds none"
        except Exception as exc:
            vector, problem = None, str(exc)
            if getattr(exc, "unreachable", False) or getattr(exc, "status", None) == 408:  # each text would wait as long for it
                self._away = server, time.monotonic() + 180
        if problem and problem != self.problem:
            log.warning("The embedding model %s gives no vector: %s", spec_str, problem)
        self.problem = problem
        return vector

    def _ask(self, spec_str: str, cleaned: str) -> list[float] | None:
        spec = parse_model_spec(spec_str)
        if spec.provider == "opencode_go":
            raise ValueError("The OpenCode Go connection is for chat models only.")
        settings = self.config.provider_settings(spec.provider)
        kind = str(settings.get("kind") or "openai")
        base_url = str(settings.get("base_url") or "").rstrip("/")
        api_key = self.config.get_api_key(spec.provider)
        local = bool(settings.get("local"))

        if kind == "ollama":
            data = http_json(  # the older /api/embeddings refuses a text that is too long for the model, this one shortens it
                f"{base_url}/api/embed",
                payload={"model": spec.model, "input": cleaned},
                timeout=15.0,
                bypass_proxy=True,
            )
            vec = (data.get("embeddings") or [None])[0]
            return [float(x) for x in vec] if isinstance(vec, list) and vec else None

        if kind == "gemini":
            if not api_key:
                raise ValueError("there is no key for Gemini")
            enc = urllib.parse.quote(spec.model, safe="")
            data = http_json(
                f"{base_url}/v1beta/models/{enc}:embedContent",
                headers={"x-goog-api-key": api_key},
                payload={"content": {"parts": [{"text": cleaned}]}},
                timeout=15.0,
            )
            vec = (data.get("embedding") or {}).get("values")
            return [float(x) for x in vec] if isinstance(vec, list) and vec else None

        # OpenAI-compatible /v1/embeddings
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        data = http_json(
            f"{base_url}/embeddings",
            headers=headers,
            payload={"model": spec.model, "input": cleaned},
            timeout=15.0,
            bypass_proxy=local,
        )
        rows = data.get("data") or []
        if rows and isinstance(rows[0], dict) and isinstance(rows[0].get("embedding"), list):
            return [float(x) for x in rows[0]["embedding"]]
        return None

    def index_memory(self, memory_id: int, content: str) -> bool:
        if not self.enabled:
            return False
        model = self.model_spec
        vec = self.load_vectors([memory_id]).get(memory_id) or self.embed(content)
        if not vec or model != self.model_spec:  # the owner has chosen another one meanwhile
            return False
        with self.store.tx() as c:
            c.execute(
                "INSERT INTO memory_embeddings(memory_id, model, vector, created_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(memory_id) DO UPDATE SET model = excluded.model, vector = excluded.vector, created_at = excluded.created_at",
                (memory_id, model, json.dumps([round(x, 5) for x in vec]), utc_now()),
            )
            c.execute(
                "INSERT INTO memory_signs(memory_id, model, signs) VALUES (?, ?, ?) "
                "ON CONFLICT(memory_id) DO UPDATE SET model = excluded.model, signs = excluded.signs", (memory_id, model, _signs(vec)),
            )
        return True

    def iter_signs_paginated(self, being_id: str, *, page_size: int = 500):
        """Yield `(memory_id, signs_bytes)` rows in bounded pages ordered by `memory_id`."""
        size = max(50, min(5000, int(page_size)))
        last_id = 0
        while True:
            rows = self.store.query(
                "SELECT s.memory_id, s.signs FROM memory_signs s JOIN memories m ON m.id = s.memory_id "
                "WHERE s.model = ? AND m.being_id = ? AND m.archived = 0 AND s.memory_id > ? "
                "ORDER BY s.memory_id ASC LIMIT ?",
                (self.model_spec, being_id, last_id, size),
            )
            if not rows:
                break
            for row in rows:
                yield int(row["memory_id"]), row["signs"]
            last_id = int(rows[-1]["memory_id"])
            if len(rows) < size:
                break

    def nearest(self, being_id: str, vector: list[float], limit: int = 100) -> list[int]:
        """The memories that are probably closest in meaning. Uses bounded paging and deterministic tie-breaks."""
        asked = int.from_bytes(_signs(vector), "big")
        scored = (
            ((asked ^ int.from_bytes(signs, "big")).bit_count(), mid)
            for mid, signs in self.iter_signs_paginated(being_id)
        )
        return [mid for _, mid in heapq.nsmallest(limit, scored)]

    def load_vectors(self, memory_ids: list[int]) -> dict[int, list[float]]:
        if not self.enabled or not memory_ids:
            return {}
        placeholders = ",".join("?" for _ in memory_ids)
        rows = self.store.query(
            f"SELECT memory_id, vector FROM memory_embeddings WHERE model = ? AND memory_id IN ({placeholders})",
            (self.model_spec, *memory_ids),
        )
        out: dict[int, list[float]] = {}
        for r in rows:
            try:
                vec = json.loads(r["vector"])
                if isinstance(vec, list) and vec:
                    out[int(r["memory_id"])] = vec
            except Exception:
                pass
        return out
