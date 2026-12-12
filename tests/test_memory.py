"""Tests for hybrid multilingual recall, dreaming consolidation, and LoRA dataset export."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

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
