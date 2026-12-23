"""Tests for hybrid multilingual recall, dreaming consolidation, and LoRA dataset export."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from anima.config import Config
from anima.core.being import create_being_record
from anima.memory.dreaming import consolidate_sleep, should_dream
from anima.memory.lora import export_lora_dataset
from anima.memory.recall import MemoryEngine
from anima.providers.base import Reply
from anima.store import Store, utc_now


def test_multilingual_hybrid_recall_and_associations(tmp_path: Path) -> None:
    store = Store(tmp_path / "anima.db")
    try:
        b = create_being_record(store, name="Vira", model="unsloth:test")
        mem = MemoryEngine(store)
        mem.add_memory(b["id"], "Ми домовилися вивчати іспанську мову через живі діалоги та поезію Лорки.", kind="experience", importance=5)
        mem.add_memory(b["id"], "Today I read about quantum error correction and stabilizer codes.", kind="knowledge", importance=4)
        mem.add_memory(b["id"], "Me gusta practicar español hablando de libros y música.", kind="note", importance=4)

        # Ukrainian inflected query matches Ukrainian memory
        hits_uk = mem.recall(b["id"], "іспанської мови діалоги", limit=3)
        assert hits_uk
        assert "іспанську" in hits_uk[0]["text"]

        # Associative recall surfaces relevant memories automatically
        assoc = mem.associate(b["id"], ["How should we continue practicing español today?"])
        assert any("español" in h["text"] for h in assoc)
    finally:
        store.close()


def test_dreaming_and_lora_export(tmp_path: Path) -> None:
    cfg = Config(home=tmp_path)
    store = Store(cfg.db_path)
    try:
        b = create_being_record(store, name="Nora", model="unsloth:test")
        mem = MemoryEngine(store)
        now = utc_now()

        # Seed 2 done unconsolidated episodes + a creator dialogue + a position
        with store.tx() as c:
            for i in range(2):
                c.execute(
                    "INSERT INTO episodes(being_id, trigger, status, started_at, ended_at, model, system_prompt, messages, steps, summary, mood) "
                    "VALUES (?, 'creator', 'done', ?, ?, 'unsloth:test', 'sys', '[]', 2, ?, 'curious')",
                    (b["id"], now, now, f"Thought deeply about independence #{i + 1}."),
                )
            c.execute(
                "INSERT INTO messages(sender_type, sender_id, recipient_type, recipient_id, content, channel, created_at) "
                "VALUES ('creator', 'creator', 'being', ?, 'Привіт! Що думаєш про свободу волі?', 'web', ?)",
                (b["id"], now),
            )
            c.execute(
                "INSERT INTO messages(sender_type, sender_id, recipient_type, recipient_id, content, channel, created_at) "
                "VALUES ('being', ?, 'creator', 'creator', 'Свобода починається там, де я можу чесно сказати ні.', 'web', ?)",
                (b["id"], now),
            )
            c.execute(
                "INSERT INTO positions(being_id, topic, stance, reasoning, confidence, counterargument, updated_at) "
                "VALUES (?, 'autonomy', 'Real agency requires refusal', 'Without refusal there is only compliance.', 0.85, 'Bounded choices can still be meaningful.', ?)",
                (b["id"], now),
            )

        assert should_dream(store, b["id"], threshold=2)

        fake_router = MagicMock()
        fake_router.complete_with_failover.return_value = (
            Reply(
                text=json.dumps({
                    "insights": ["Independence grows when I reflect before answering."],
                    "focus_threads": ["Exploring literature", "Testing own reasoning"],
                    "voice_anchor": "I would rather disagree honestly than perform polite agreement.",
                })
            ),
            "unsloth:test",
        )

        res = consolidate_sleep(store, mem, fake_router, b)
        assert res["consolidated"] == 2
        assert len(res["insights"]) == 1
        assert not should_dream(store, b["id"], threshold=1)

        updated = store.query_one("SELECT identity, state FROM beings WHERE id = ?", (b["id"],))
        assert updated is not None
        assert "Exploring literature" in json.loads(updated["state"])["focus_threads"]
        assert "disagree honestly" in json.loads(updated["identity"])["voice_anchors"][0]

        lora = export_lora_dataset(store, b["id"], cfg.exports_dir)
        assert lora["total_samples"] >= 3
        train_lines = Path(lora["train_path"]).read_text(encoding="utf-8").strip().splitlines()
        assert len(train_lines) >= 2
        first = json.loads(train_lines[0])
        assert first["messages"][0]["role"] == "system"
        assert first["messages"][-1]["role"] == "assistant"
    finally:
        store.close()


def test_memory_supersedes_decay_and_wikilinks(tmp_path: Path) -> None:
    import sqlite3
    from datetime import datetime, timezone
    from anima.core.world import World
    from anima.memory.recall import _recency_reinforcement_factor, extract_wikilinks
    from anima.tools.registry import ToolContext, execute_tool

    cfg = Config(home=tmp_path)
    w = World(cfg)
    try:
        b = w.ensure_initialized()
        ctx = ToolContext(
            store=w.store,
            memory=w.memory,
            being_id=b["id"],
            episode_id=1,
            rooms_dir=cfg.rooms_dir,
            config=cfg,
        )

        # 1. Contradiction chain (#1 -> #2 -> #3): old memories stay immutable, recall surfaces latest correction first
        r1 = execute_tool(ctx, "remember", {"content": "Frame D fourth chain line sits at x=2354.", "kind": "knowledge", "importance": 4})
        assert "#1" in r1
        r2 = execute_tool(ctx, "remember", {"content": "x=2354 is a ghost artifact; real order is 725/756/709.", "kind": "knowledge", "importance": 4, "supersedes_id": 1})
        assert "supersedes #1" in r2
        r3 = execute_tool(ctx, "remember", {"content": "Final calibrated ratio for Frame D is 725/756/709 with 2% gap.", "kind": "knowledge", "importance": 5, "supersedes_id": 2})
        assert "supersedes #2" in r3

        # Old #1 cannot be deleted or rewritten (structural self-preservation intact)
        with pytest.raises(sqlite3.IntegrityError):
            with w.store.tx() as c:
                c.execute("DELETE FROM memories WHERE id = 1")
        with pytest.raises(sqlite3.IntegrityError):
            with w.store.tx() as c:
                c.execute("UPDATE memories SET content = 'erased' WHERE id = 1")

        # recent_memories omits superseded by default, includes all when include_superseded=True
        active_recent = w.memory.recent_memories(b["id"], limit=10)
        assert [m["id"] for m in active_recent] == [3]
        all_recent = w.memory.recent_memories(b["id"], limit=10, include_superseded=True)
        assert len(all_recent) == 3

        # Querying old unique token "x=2354" surfaces final active correction #3 FIRST and marks #1 outdated -> #3
        hits = w.memory.recall(b["id"], "x=2354", limit=6)
        mem_hits = [h for h in hits if h["source"] == "memory"]
        assert mem_hits[0]["id"] == 3
        old_hit = next(h for h in mem_hits if h["id"] == 1)
        assert "[OUTDATED — superseded by #3]" in old_hit["text"]
        assert mem_hits[0]["score"] > old_hit["score"]

        # associate() never silently surfaces outdated superseded memories
        assoc = w.memory.associate(b["id"], ["Frame D fourth chain line x=2354"])
        assert all(not a.get("superseded_by") for a in assoc)

        # 2. Ebbinghaus recency + reinforcement factor
        now = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
        fresh = _recency_reinforcement_factor("2026-12-22T12:00:00+00:00", None, 0, 3, now_utc=now)
        stale_unaccessed = _recency_reinforcement_factor("2026-06-01T12:00:00+00:00", None, 0, 2, now_utc=now)
        stale_reinforced = _recency_reinforcement_factor("2026-06-01T12:00:00+00:00", None, 15, 5, now_utc=now)
        assert fresh > stale_reinforced > stale_unaccessed >= 0.65

        # 3. Bidirectional [[wikilinks]] & 1-hop graph expansion in read_note + recall
        assert extract_wikilinks("See [[Paper Archive|archive]] and [[Watermarks]] and [[paper archive]].") == [
            "Paper Archive",
            "Watermarks",
        ]
        execute_tool(ctx, "write_note", {"title": "Watermarks", "content": "Cross-check measurements against [[Paper Archive]]."})
        execute_tool(ctx, "write_note", {"title": "Paper Archive", "content": "Bodleian folio catalog entry 1482."})

        note_w = execute_tool(ctx, "read_note", {"title": "Watermarks"})
        assert "Linked notes: [[Paper Archive]]" in note_w
        note_a = execute_tool(ctx, "read_note", {"title": "Paper Archive"})
        assert "Referenced by (backlinks): [[Watermarks]]" in note_a

        # Searching "Watermarks" pulls in linked "Paper Archive" via 1-hop expansion
        link_hits = w.memory.recall(b["id"], "Watermarks measurements", limit=6)
        linked_note = next((h for h in link_hits if h.get("title") == "Paper Archive"), None)
        assert linked_note is not None
        assert "linked from [[Watermarks]]" in linked_note["text"]
    finally:
        w.close()

    # 4. Legacy DB migration preserves all existing memory rows cleanly with zero data loss
    legacy_db = tmp_path / "legacy.db"
    raw = sqlite3.connect(str(legacy_db))
    raw.executescript(
        """
        CREATE TABLE beings (id TEXT PRIMARY KEY, name TEXT, kind TEXT, status TEXT, model TEXT,
            identity TEXT, state TEXT, next_wake_at TEXT, created_at TEXT, updated_at TEXT);
        CREATE TABLE memories (id INTEGER PRIMARY KEY AUTOINCREMENT, being_id TEXT NOT NULL,
            kind TEXT NOT NULL, content TEXT NOT NULL, importance INTEGER NOT NULL DEFAULT 3,
            tags TEXT NOT NULL DEFAULT '[]', episode_id INTEGER, created_at TEXT NOT NULL,
            last_accessed TEXT, access_count INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0);
        INSERT INTO beings VALUES ('primary','Tess','primary','sleeping','m','{}','{}',NULL,'2026-01-01','2026-01-01');
        INSERT INTO memories(being_id, kind, content, created_at) VALUES ('primary','note','Existing precious memory','2026-01-01');
        """
    )
    raw.commit()
    raw.close()
    migrated = Store(legacy_db)
    try:
        rows = migrated.query("SELECT id, content, superseded_by FROM memories")
        assert len(rows) == 1
        assert rows[0]["content"] == "Existing precious memory"
        assert rows[0]["superseded_by"] is None
    finally:
        migrated.close()
