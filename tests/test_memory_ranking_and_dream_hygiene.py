"""Tests for deterministic recall ranking, embedding norm/pagination helpers, dream hygiene, and image dedup.

All test data is synthetic.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

from anima.config import Config
from anima.core.episode import _inspected_message_image_ids
from anima.memory.dreaming import (
    _apply_supersede_link,
    _dream_in_cooldown,
    _merge_ongoing_projects,
    _parse_supersede_links,
    _set_dream_cooldown,
    should_dream,
)
from anima.memory.embeddings import EmbeddingClient, _cosine_with_norm, _signs, dense_cosine
from anima.memory.recall import MemoryEngine
from anima.store import Store, utc_now


def _make_store(tmp_path: Path) -> Store:
    store = Store(tmp_path / "anima.db")
    with store.tx() as c:
        c.execute(
            "INSERT INTO beings (id, name, status, created_at, model, identity, state) "
            "VALUES ('primary', 'Mira', 'sleeping', ?, 'test:mock', '{}', '{}')",
            (utc_now(),),
        )
    return store


def test_cosine_with_norm_matches_dense_cosine() -> None:
    a = [1.0, 2.0, -3.0, 0.5]
    b = [0.5, 1.5, -2.0, 1.0]
    na = math.sqrt(sum(x * x for x in a))
    assert math.isclose(_cosine_with_norm(a, na, b), dense_cosine(a, b), rel_tol=1e-9)
    assert _cosine_with_norm(a, 0.0, b) == 0.0


def test_embeddings_paginated_nearest_deterministic(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    cfg = Config(home=tmp_path, user_timezone="UTC", embedding_model="ollama:fake-embed")
    client = EmbeddingClient(store, cfg)
    eng = MemoryEngine(store, client)
    vec = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0]
    mids = [eng.add_memory("primary", f"synthetic memory {i}", importance=5) for i in range(6)]
    with store.tx() as c:
        for mid in mids:
            c.execute(
                "INSERT INTO memory_signs(memory_id, model, signs) VALUES (?, ?, ?)",
                (mid, "ollama:fake-embed", _signs(vec)),
            )
    # Identical Hamming distances tie-break deterministically by ascending memory_id
    assert client.nearest("primary", vec, limit=4) == sorted(mids)[:4]


def test_recall_tie_break_is_deterministic(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    eng = MemoryEngine(store, None)
    eng.add_memory("primary", "alpha beta gamma report", importance=5, tags="work")
    eng.add_memory("primary", "alpha beta gamma report", importance=5, tags="work")
    r1 = eng.recall("primary", "alpha beta gamma", limit=2)
    r2 = eng.recall("primary", "alpha beta gamma", limit=2)
    assert [x["id"] for x in r1] == [x["id"] for x in r2]
    assert len(r1) == 2 and r1[0]["id"] < r1[1]["id"]


def test_dream_cooldown_supersede_and_ongoing_projects(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    with store.tx() as c:
        for i in range(5):
            c.execute(
                "INSERT INTO episodes (being_id, trigger, status, started_at, ended_at, model, system_prompt, messages, steps, summary, consolidated) "
                "VALUES ('primary', 'creator', 'done', ?, ?, 'test:mock', '', '[]', 1, ?, 0)",
                (utc_now(), utc_now(), f"ep {i}"),
            )

    assert should_dream(store, "primary", threshold=5) is True
    _set_dream_cooldown(store, "primary", seconds=600, now_ts=1000.0)
    assert _dream_in_cooldown(store, "primary", now_ts=1200.0) is True
    assert should_dream(store, "primary", threshold=5, respect_cooldown=True, now_ts=1200.0) is False
    assert should_dream(store, "primary", threshold=5, respect_cooldown=True, now_ts=1700.0) is True

    # Supersede link parsing & atomic apply
    links = _parse_supersede_links([
        {"old_id": 1, "new_id": 2},
        {"old_id": 1, "new_id": 2},  # duplicate
        {"old_id": 3, "new_id": 3},  # self-link ignored
        {"old_id": "bad", "new_id": 4},
    ])
    assert links == [(1, 2)]

    eng = MemoryEngine(store, None)
    m_old = eng.add_memory("primary", "Old synthetic preference", importance=5)
    m_new = eng.add_memory("primary", "Updated synthetic preference", importance=5)
    with store.tx() as c:
        assert _apply_supersede_link(c, "primary", m_old, m_new) is True
        assert _apply_supersede_link(c, "primary", m_old, m_new) is False  # already superseded

    merged = _merge_ongoing_projects(["Project Alpha", "Project Beta"], ["project alpha", "Project Gamma"])
    assert merged == ["project alpha", "Project Gamma", "Project Beta"]


def test_inspected_message_image_ids_dedup(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    msgs = [
        {"role": "assistant", "tool_calls": [{"name": "view_message_image", "arguments": {"message_id": 42}}]},
        {"role": "assistant", "tool_calls": [{"name": "read_note", "arguments": {"title": "x"}}]},
    ]
    with store.tx() as c:
        c.execute(
            "INSERT INTO episodes (being_id, trigger, status, started_at, ended_at, model, system_prompt, messages, steps, summary) "
            "VALUES ('primary', 'creator', 'done', ?, ?, 'test:mock', '', ?, 1, 'img')",
            (utc_now(), utc_now(), json.dumps(msgs)),
        )
    assert _inspected_message_image_ids(store, "primary") == {42}
