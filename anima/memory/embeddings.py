"""Semantic vector embeddings engine (pure stdlib).

Supports local Ollama (`ollama:bge-m3`, `ollama:nomic-embed-text`), OpenAI-compatible
servers (`unsloth:...`, `lmstudio:...`, `openai:text-embedding-3-small`), and Google
Gemini (`gemini:text-embedding-004`). Fails silently to None so lexical + trigram
recall always keeps working when no embedding server is configured.
"""

from __future__ import annotations

import json
import logging
import math
import urllib.parse
from typing import Any

from ..config import Config
from ..providers.base import ProviderError, http_json, parse_model_spec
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


class EmbeddingClient:
    """Computes and stores semantic dense vectors for memories."""

    def __init__(self, store: Store, config: Config) -> None:
        self.store = store
        self.config = config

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
        try:
            spec = parse_model_spec(spec_str)
            settings = self.config.provider_settings(spec.provider)
            kind = str(settings.get("kind") or "openai")
            base_url = str(settings.get("base_url") or "").rstrip("/")
            api_key = self.config.get_api_key(spec.provider)
            local = bool(settings.get("local"))

            if kind == "ollama":
                data = http_json(
                    f"{base_url}/api/embeddings",
                    payload={"model": spec.model, "prompt": cleaned},
                    timeout=15.0,
                    bypass_proxy=True,
                )
                vec = data.get("embedding")
                return [float(x) for x in vec] if isinstance(vec, list) and vec else None

            if kind == "gemini":
                if not api_key:
                    return None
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
        except (ProviderError, ValueError, Exception) as exc:
            log.debug("Embedding call skipped (%s): %s", spec_str, exc)
        return None

    def index_memory(self, memory_id: int, content: str) -> bool:
        if not self.enabled:
            return False
        vec = self.embed(content)
        if not vec:
            return False
        with self.store.tx() as c:
            c.execute(
                "INSERT INTO memory_embeddings(memory_id, model, vector, created_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(memory_id) DO UPDATE SET model = excluded.model, vector = excluded.vector, created_at = excluded.created_at",
                (memory_id, self.model_spec, json.dumps(vec), utc_now()),
            )
        return True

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
