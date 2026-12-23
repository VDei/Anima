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


def test_memory_and_notes_linter_edge_cases_dreaming_and_cli(tmp_path: Path, capsys) -> None:
    import argparse
    from datetime import datetime, timedelta, timezone
    from anima.cli import cmd_lint
    from anima.core.world import World
    from anima.memory.lint import format_lint_report, lint_memory_graph
    from anima.memory.recall import extract_wikilinks
    from anima.tools.registry import ToolContext, execute_tool

    # Code spans (inline & fenced) must NOT be extracted as wikilinks
    sample = "Use `[[Inline Example]]` or:\n```\n[[Fenced Example]]\n```\nReal link: [[Real Note|alias]]."
    assert extract_wikilinks(sample) == ["Real Note"]

    cfg = Config(home=tmp_path)
    w = World(cfg)
    try:
        primary = w.ensure_initialized(primary_name="Mica")
        other = create_being_record(w.store, name="Other", model="unsloth:test", kind="companion")
        bid = primary["id"]
        now = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)
        old_30d = (now - timedelta(days=30)).isoformat()
        old_10d = (now - timedelta(days=10)).isoformat()
        old_50d = (now - timedelta(days=50)).isoformat()
        fresh_1d = (now - timedelta(days=1)).isoformat()

        # 1. Empty being is completely clean (compact format == "")
        empty_rep = lint_memory_graph(w.store, bid, now_utc=now)
        assert empty_rep["issue_count"] == 0
        assert format_lint_report(empty_rep, compact=True) == ""
        assert "clean" in format_lint_report(empty_rep, compact=False).lower()

        # 2. Single note is NOT flagged as an orphan
        ctx = ToolContext(store=w.store, memory=w.memory, being_id=bid, episode_id=1, rooms_dir=cfg.rooms_dir, config=cfg)
        execute_tool(ctx, "write_note", {"title": "Paper Archive", "content": "Bodleian folio catalog entry."})
        single_rep = lint_memory_graph(w.store, bid, now_utc=now)
        assert single_rep["orphan_notes"] == []
        assert single_rep["issue_count"] == 0

        # 3. Multi-note graph: valid alias link, typo broken link with suggestion, code-span immunity, self-link orphan
        execute_tool(ctx, "write_note", {
            "title": "Watermarks",
            "content": "Matches [[paper archive|archive]] and typo [[Paper Archiv]]. Example: `[[Ignored Code]]`.",
        })
        execute_tool(ctx, "write_note", {
            "title": "Diary",
            "content": "Only self-references [[Diary]] and nothing else.",
        })
        # Age Diary to 30 days so it's both orphan and stale
        with w.store.tx() as c:
            c.execute("UPDATE notes SET updated_at = ? WHERE being_id = ? AND title = 'Diary'", (old_30d, bid))

        # 4. Near-duplicate active memories (Ukrainian) + short non-duplicate + separate being isolation
        m1 = w.memory.add_memory(bid, "Міка домовилася зберігати спогади про пошук джерел без скорочення деталей.", kind="insight", importance=4)
        m2 = w.memory.add_memory(bid, "Міка домовилася зберігати спогади про пошук джерел без скорочення деталей і фактів.", kind="insight", importance=4)
        # Short strings must NOT trigger duplicate false positives
        w.memory.add_memory(bid, "Дякую за відповідь!", kind="note", importance=2)
        w.memory.add_memory(bid, "Дякую за відповідь!", kind="note", importance=2)
        # Other being's broken links / duplicates must NEVER leak into primary's report
        with w.store.tx() as c:
            c.execute(
                "INSERT INTO notes(being_id, title, content, created_at, updated_at) VALUES (?, 'Secret', '[[MissingOther]]', ?, ?)",
                (other["id"], old_30d, old_30d),
            )
            # Mental models: one stale open caveat (10d >= 7d), one fresh caveat (1d < 7d), one low-conf stale (30d)
            c.execute(
                "INSERT INTO mental_models(being_id, subject, summary, caveat, confidence, evidence_count, created_at, updated_at) "
                "VALUES (?, 'OCR pipeline', 'Works on clean scans.', 'Need to verify on curved pages.', 0.75, 2, ?, ?)",
                (bid, old_10d, old_10d),
            )
            c.execute(
                "INSERT INTO mental_models(being_id, subject, summary, caveat, confidence, evidence_count, created_at, updated_at) "
                "VALUES (?, 'Fresh idea', 'Just started.', 'Still checking.', 0.6, 1, ?, ?)",
                (bid, fresh_1d, fresh_1d),
            )
            c.execute(
                "INSERT INTO mental_models(being_id, subject, summary, caveat, confidence, evidence_count, created_at, updated_at) "
                "VALUES (?, 'Old guess', 'Uncertain hypothesis.', '', 0.4, 1, ?, ?)",
                (bid, old_30d, old_30d),
            )
            # Aging position (50d >= 45d)
            c.execute(
                "INSERT INTO positions(being_id, topic, stance, reasoning, confidence, counterargument, updated_at) "
                "VALUES (?, 'Voice cadence', 'Keep pauses short.', 'Feels natural.', 0.8, 'Long pauses add weight.', ?)",
                (bid, old_50d),
            )

        rep = lint_memory_graph(w.store, bid, now_utc=now)
        assert rep["stats"]["total_notes"] == 3
        assert rep["stats"]["connected_notes"] == 2
        assert len(rep["broken_links"]) == 1
        assert rep["broken_links"][0]["target"] == "Paper Archiv"
        assert rep["broken_links"][0]["suggestion"] == "Paper Archive"
        assert [o["title"] for o in rep["orphan_notes"]] == ["Diary"]
        assert [s["title"] for s in rep["stale_notes"]] == ["Diary"]
        assert len(rep["duplicate_memories"]) == 1
        assert (rep["duplicate_memories"][0]["older_id"], rep["duplicate_memories"][0]["newer_id"]) == (m1, m2)
        assert {c["subject"] for c in rep["stale_caveats"]} == {"OCR pipeline", "Old guess"}
        assert "Fresh idea" not in {c["subject"] for c in rep["stale_caveats"]}
        assert [p["topic"] for p in rep["stale_positions"]] == ["Voice cadence"]
        # Ensure other being's data did not leak
        assert all(b["target"] != "MissingOther" for b in rep["broken_links"])

        # 5. Superseding older duplicate clears it immediately from lint report!
        w.memory.add_memory(
            bid,
            "Уточнене правило: фіксувати першоджерела та перевірені цитати з посиланнями.",
            kind="insight",
            importance=5,
            supersedes_id=m1,
        )
        rep_after_sup = lint_memory_graph(w.store, bid, now_utc=now)
        assert rep_after_sup["duplicate_memories"] == []
        assert rep_after_sup["stats"]["superseded_memories"] == 1

        # 6. list_notes() gives compact 1-line hint; list_notes(audit=True) gives full hygiene report
        plain_list = execute_tool(ctx, "list_notes", {})
        assert "Memory hygiene:" in plain_list
        assert "list_notes(audit=true)" in plain_list
        audit_list = execute_tool(ctx, "list_notes", {"audit": True})
        assert "Paper Archiv" in audit_list
        assert "did you mean [[Paper Archive]]" in audit_list
        assert "OCR pipeline" in audit_list

        # list_notes(audit=True) still reports memory/caveat issues even when a being has 0 notes
        ctx_other = ToolContext(store=w.store, memory=w.memory, being_id=other["id"], episode_id=1, rooms_dir=cfg.rooms_dir, config=cfg)
        with w.store.tx() as c:
            c.execute("UPDATE notes SET content = 'clean' WHERE being_id = ?", (other["id"],))
        zero_notes_being = create_being_record(w.store, name="ZeroNotes", model="unsloth:test", kind="companion")
        w.memory.add_memory(zero_notes_being["id"], "Repeated analytical insight about memory graph health checks.", kind="insight")
        w.memory.add_memory(zero_notes_being["id"], "Repeated analytical insight about memory graph health checks!", kind="insight")
        ctx_zero = ToolContext(store=w.store, memory=w.memory, being_id=zero_notes_being["id"], episode_id=1, rooms_dir=cfg.rooms_dir, config=cfg)
        zero_audit = execute_tool(ctx_zero, "list_notes", {"audit": True})
        assert "You have no notes yet." in zero_audit
        assert "Near-duplicate active memories" in zero_audit

        # 7. consolidate_sleep() injects compact lint block into dreaming prompt & records lint_issues
        with w.store.tx() as c:
            c.execute(
                "INSERT INTO episodes(being_id, trigger, status, started_at, ended_at, model, system_prompt, messages, steps, summary, mood) "
                "VALUES (?, 'creator', 'done', ?, ?, 'unsloth:test', 'sys', '[]', 2, 'Reviewed notes.', 'focused')",
                (bid, fresh_1d, fresh_1d),
            )
        captured_prompts: list[str] = []
        fake_router = MagicMock()

        def fake_complete(candidates, *, system, messages, **kw):
            captured_prompts.append(messages[0]["text"])
            return (
                Reply(text=json.dumps({
                    "insights": ["Linking notes keeps memory coherent."],
                    "focus_threads": ["Fix Paper Archiv link"],
                    "mental_models": [{"subject": "OCR pipeline", "summary": "Verified on curved pages.", "caveat": "", "confidence": 0.9}],
                })),
                "unsloth:test",
            )

        fake_router.complete_with_failover.side_effect = fake_complete
        dream_res = consolidate_sleep(w.store, w.memory, fake_router, w.store.query_one("SELECT * FROM beings WHERE id = ?", (bid,)))
        assert dream_res["consolidated"] == 1
        assert dream_res["lint_issues"] >= 4
        assert captured_prompts
        assert "Memory & notes graph hygiene" in captured_prompts[0]
        assert "Paper Archiv" in captured_prompts[0]
        assert "OCR pipeline" in captured_prompts[0]

        # 8. CLI `anima lint` works in both text and --json modes
        capsys.readouterr()
        rc = cmd_lint(argparse.Namespace(home=str(tmp_path), being="primary", json=True))
        assert rc == 0
        parsed_cli = json.loads(capsys.readouterr().out)
        assert parsed_cli["being_id"] == bid
        assert parsed_cli["stats"]["total_notes"] == 3
    finally:
        w.close()
