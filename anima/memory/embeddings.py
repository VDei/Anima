"""Semantic vector embeddings engine (pure stdlib).

Supports local Ollama (`ollama:bge-m3`, `ollama:nomic-embed-text`), OpenAI-compatible
servers (`unsloth:...`, `lmstudio:...`, `openai:text-embedding-3-small`), and Google
Gemini (`gemini:gemini-embedding-2`). Without an answer lexical + trigram recall
keeps working, the log says once what is wrong, and so does `anima doctor --live`.
"""

from __future__ import annotations

import json
import logging
import math
import time
import urllib.parse

from ..config import Config
from ..providers.base import http_json, parse_model_spec
from ..store import Store, utc_now

log = logging.getLogger("anima.embeddings")


def dense_cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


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

    def nearest(self, being_id: str, vector: list[float], limit: int = 100) -> list[int]:
        """The memories that are probably closest in meaning. To compare thousands of vectors in full would take seconds."""
        asked = int.from_bytes(_signs(vector), "big")
        rows = self.store.query(
            "SELECT s.memory_id, s.signs FROM memory_signs s JOIN memories m ON m.id = s.memory_id "
            "WHERE s.model = ? AND m.being_id = ? AND m.archived = 0", (self.model_spec, being_id),
        )
        rows.sort(key=lambda row: (asked ^ int.from_bytes(row["signs"], "big")).bit_count())
        return [row["memory_id"] for row in rows[:limit]]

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
