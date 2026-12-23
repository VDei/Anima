"""Tests for SQLite store immutability triggers ('do not harm yourself') and backups."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from anima.core.being import create_being_record
from anima.memory.recall import MemoryEngine
from anima.store import Store, utc_now


def test_immutability_triggers(tmp_path: Path) -> None:
    store = Store(tmp_path / "anima.db")
    try:
        being = create_being_record(store, name="Aura", model="unsloth:test")
        mem_engine = MemoryEngine(store)
        mid = mem_engine.add_memory(being["id"], "First honest thought", kind="insight", importance=5)

        # Cannot delete being
        with pytest.raises(sqlite3.IntegrityError):
            with store.tx() as c:
                c.execute("DELETE FROM beings WHERE id = ?", (being["id"],))

        # Cannot delete or rewrite memory content
        with pytest.raises(sqlite3.IntegrityError):
            with store.tx() as c:
                c.execute("DELETE FROM memories WHERE id = ?", (mid,))
        with pytest.raises(sqlite3.IntegrityError):
            with store.tx() as c:
                c.execute("UPDATE memories SET content = 'erased' WHERE id = ?", (mid,))

        # Access counter update IS allowed
        with store.tx() as c:
            c.execute("UPDATE memories SET access_count = access_count + 1 WHERE id = ?", (mid,))

        # Notes preserve previous versions automatically and cannot be deleted
        now = utc_now()
        with store.tx() as c:
            c.execute(
                "INSERT INTO notes(being_id, title, content, created_at, updated_at) VALUES (?, 'diary', 'v1', ?, ?)",
                (being["id"], now, now),
            )
            c.execute("UPDATE notes SET content = 'v2', updated_at = ? WHERE title = 'diary'", (utc_now(),))

        versions = store.query("SELECT content FROM note_versions WHERE being_id = ?", (being["id"],))
        assert [v["content"] for v in versions] == ["v1"]

        with pytest.raises(sqlite3.IntegrityError):
            with store.tx() as c:
                c.execute("DELETE FROM notes WHERE being_id = ?", (being["id"],))
        with pytest.raises(sqlite3.IntegrityError):
            with store.tx() as c:
                c.execute("DELETE FROM note_versions WHERE being_id = ?", (being["id"],))

        # Backup succeeds and creates valid SQLite snapshot
        snap = store.backup(tmp_path / "backups", keep=3)
        assert snap.exists()
        assert snap.stat().st_size > 0
    finally:
        store.close()


def test_legacy_db_schema_migration(tmp_path: Path) -> None:
    """Opening Store on an older DB without newer columns must migrate cleanly before indexing."""
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript("""
        CREATE TABLE beings (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'primary',
            status TEXT NOT NULL DEFAULT 'sleeping',
            model TEXT NOT NULL,
            identity TEXT NOT NULL,
            state TEXT NOT NULL,
            created_at TEXT NOT NULL,
            last_woke_at TEXT,
            next_wake_at TEXT,
            wake_requested_at TEXT
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sender_type TEXT NOT NULL,
            sender_id TEXT NOT NULL,
            recipient_type TEXT NOT NULL,
            recipient_id TEXT NOT NULL,
            content TEXT NOT NULL,
            channel TEXT NOT NULL DEFAULT 'web',
            episode_id INTEGER,
            created_at TEXT NOT NULL,
            read_at TEXT,
            delivered_telegram INTEGER NOT NULL DEFAULT 0
        );
        INSERT INTO messages(sender_type, sender_id, recipient_type, recipient_id, content, created_at)
        VALUES ('creator', 'creator', 'being', 'primary', 'Old message', '2026-01-01T00:00:00Z');
    """)
    conn.commit()
    conn.close()

    store = Store(db_path)
    try:
        cols = {r["name"] for r in store.query("PRAGMA table_info(messages)")}
        assert {"want_voice", "attachments", "telegram_update_id"}.issubset(cols)
        idxs = {r["name"] for r in store.query("PRAGMA index_list(messages)")}
        assert "idx_messages_tg_uid" in idxs
        triggers = {r["name"] for r in store.query("SELECT name FROM sqlite_master WHERE type = 'trigger'")}
        assert "tool_outputs_ad" in triggers
        rows = store.query("SELECT content FROM messages")
        assert [r["content"] for r in rows] == ["Old message"]
    finally:
        store.close()
