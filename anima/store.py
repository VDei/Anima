"""SQLite WAL store for Anima.

The single rule — "do not harm yourself" — is enforced structurally at the database
level via triggers: memories, messages, identity history, position history, note
versions, episodes, and events can never be deleted, and past content cannot be
overwritten. Every note edit preserves its previous version automatically.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator


def parse_row_id(value: Any) -> int | None:
    """Parse a positive SQLite row ID before opening a file or binding a query."""
    raw = str(value)
    if len(raw) > 19 or not raw.isascii() or not raw.isdecimal():
        return None
    numeric = int(raw)
    return numeric if 0 < numeric <= 2**63 - 1 else None


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA synchronous = FULL;  -- a letter that Telegram has handed over is there after a power cut, too
PRAGMA fullfsync = ON;  -- without it a Mac leaves the last seconds in the cache of its disk

CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS beings (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'primary',        -- primary | companion | partner | tutor | other
    parent_id TEXT,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',       -- active | sleeping | awake | dreaming | paused
    model TEXT NOT NULL,
    background_model TEXT NOT NULL DEFAULT '',   -- optional model for autonomous scheduled wakes & dreaming
    fallback_model TEXT NOT NULL DEFAULT '',     -- optional automatic failover model if primary/bg is offline or rate-limited
    identity TEXT NOT NULL,                      -- JSON: self-description, voice, rules, values, inclinations, languages
    state TEXT NOT NULL,                         -- JSON: mood, intention, focus_threads, active_episode_id
    next_wake_at TEXT,
    last_wake_at TEXT,
    wake_requested_at TEXT
);

CREATE TRIGGER IF NOT EXISTS beings_no_delete BEFORE DELETE ON beings BEGIN
    SELECT RAISE(ABORT, 'A being cannot be deleted');
END;

CREATE TABLE IF NOT EXISTS identity_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    being_id TEXT NOT NULL REFERENCES beings(id),
    episode_id INTEGER,
    section TEXT NOT NULL,
    identity_snapshot TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_id_hist_being ON identity_history(being_id, id DESC);

CREATE TRIGGER IF NOT EXISTS id_hist_no_delete BEFORE DELETE ON identity_history BEGIN
    SELECT RAISE(ABORT, 'Identity history is immutable');
END;
CREATE TRIGGER IF NOT EXISTS id_hist_no_update BEFORE UPDATE ON identity_history BEGIN
    SELECT RAISE(ABORT, 'Identity history is immutable');
END;

CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    being_id TEXT NOT NULL REFERENCES beings(id),
    trigger TEXT NOT NULL,                       -- birth | schedule | creator | being | manual | dream
    status TEXT NOT NULL DEFAULT 'running',      -- running | done | failed
    started_at TEXT NOT NULL,
    ended_at TEXT,
    model TEXT NOT NULL,
    system_prompt TEXT NOT NULL,
    messages TEXT NOT NULL DEFAULT '[]',         -- JSON array of conversation turns, persisted every step
    steps INTEGER NOT NULL DEFAULT 0,
    resume_state TEXT NOT NULL DEFAULT '{}',
    summary TEXT,
    mood TEXT,
    intention TEXT,
    habit_eligible INTEGER NOT NULL DEFAULT 1,
    consolidated INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_episodes_being ON episodes(being_id, id DESC);

CREATE TRIGGER IF NOT EXISTS episodes_no_delete BEFORE DELETE ON episodes BEGIN
    SELECT RAISE(ABORT, 'Episodes cannot be deleted');
END;

CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    being_id TEXT NOT NULL REFERENCES beings(id),
    kind TEXT NOT NULL DEFAULT 'note',           -- insight | experience | knowledge | dream | note
    content TEXT NOT NULL,
    importance INTEGER NOT NULL DEFAULT 3,       -- 1..5
    tags TEXT NOT NULL DEFAULT '[]',             -- JSON list of strings
    episode_id INTEGER,
    created_at TEXT NOT NULL,
    last_accessed TEXT NOT NULL,
    access_count INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0,
    superseded_by INTEGER REFERENCES memories(id),
    source TEXT NOT NULL DEFAULT '',             -- optional origin e.g. 'social:community'
    speaker TEXT NOT NULL DEFAULT '',            -- optional speaker name
    authority TEXT NOT NULL DEFAULT 'self'       -- self | creator | guest | peer | external
);
CREATE INDEX IF NOT EXISTS idx_memories_being ON memories(being_id, archived, id DESC);

CREATE TRIGGER IF NOT EXISTS memories_no_delete BEFORE DELETE ON memories BEGIN
    SELECT RAISE(ABORT, 'Memories cannot be deleted');
END;
CREATE TRIGGER IF NOT EXISTS memories_no_rewrite BEFORE UPDATE ON memories
WHEN NEW.content != OLD.content OR NEW.being_id != OLD.being_id OR NEW.created_at != OLD.created_at
  OR NEW.source != OLD.source OR NEW.speaker != OLD.speaker OR NEW.authority != OLD.authority BEGIN
    SELECT RAISE(ABORT, 'Memory content is immutable');
END;

CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    content, tags,
    content='memories', content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, content, tags) VALUES (NEW.id, NEW.content, NEW.tags);
END;
CREATE VIRTUAL TABLE IF NOT EXISTS memories_words USING fts5vocab(memories_fts, row);

CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    being_id TEXT NOT NULL REFERENCES beings(id),
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    episode_id INTEGER,
    UNIQUE(being_id, title)
);
CREATE INDEX IF NOT EXISTS idx_notes_being ON notes(being_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS note_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    note_id INTEGER NOT NULL REFERENCES notes(id),
    being_id TEXT NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    saved_at TEXT NOT NULL,
    episode_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_note_versions_note ON note_versions(note_id, id DESC);

CREATE TRIGGER IF NOT EXISTS notes_no_delete BEFORE DELETE ON notes BEGIN
    SELECT RAISE(ABORT, 'Notes cannot be deleted');
END;
CREATE TRIGGER IF NOT EXISTS note_versions_no_delete BEFORE DELETE ON note_versions BEGIN
    SELECT RAISE(ABORT, 'Note versions are immutable');
END;
CREATE TRIGGER IF NOT EXISTS note_versions_no_update BEFORE UPDATE ON note_versions BEGIN
    SELECT RAISE(ABORT, 'Note versions are immutable');
END;

CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
    title, content,
    content='notes', content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);
CREATE VIRTUAL TABLE IF NOT EXISTS notes_words USING fts5vocab(notes_fts, row);
CREATE TRIGGER IF NOT EXISTS notes_ai AFTER INSERT ON notes BEGIN
    INSERT INTO notes_fts(rowid, title, content) VALUES (NEW.id, NEW.title, NEW.content);
END;

CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    being_id TEXT NOT NULL REFERENCES beings(id),
    topic TEXT NOT NULL,
    stance TEXT NOT NULL,
    reasoning TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.6,        -- 0.0..1.0
    counterargument TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    episode_id INTEGER,
    UNIQUE(being_id, topic)
);
CREATE INDEX IF NOT EXISTS idx_positions_being ON positions(being_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS position_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    position_id INTEGER NOT NULL REFERENCES positions(id),
    being_id TEXT NOT NULL,
    topic TEXT NOT NULL,
    stance TEXT NOT NULL,
    reasoning TEXT NOT NULL,
    confidence REAL NOT NULL,
    counterargument TEXT NOT NULL,
    change_reason TEXT NOT NULL DEFAULT '',
    saved_at TEXT NOT NULL,
    episode_id INTEGER
);

CREATE TRIGGER IF NOT EXISTS positions_no_delete BEFORE DELETE ON positions BEGIN
    SELECT RAISE(ABORT, 'Positions cannot be deleted');
END;
CREATE TRIGGER IF NOT EXISTS pos_hist_no_delete BEFORE DELETE ON position_history BEGIN
    SELECT RAISE(ABORT, 'Position history is immutable');
END;
CREATE TRIGGER IF NOT EXISTS pos_hist_no_update BEFORE UPDATE ON position_history BEGIN
    SELECT RAISE(ABORT, 'Position history is immutable');
END;

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sender_type TEXT NOT NULL,                   -- creator | being | system
    sender_id TEXT NOT NULL,                     -- 'creator' | being_id | 'system'
    recipient_type TEXT NOT NULL,                -- creator | being
    recipient_id TEXT NOT NULL,                  -- 'creator' | being_id
    content TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT 'web',         -- web | cli | telegram | internal
    episode_id INTEGER,
    created_at TEXT NOT NULL,
    read_at TEXT,
    read_episode_id INTEGER,                    -- pending receipt until the next persisted reply
    requests_wake INTEGER NOT NULL DEFAULT 1,
    habit_eligible INTEGER NOT NULL DEFAULT 1,
    delivered_telegram INTEGER NOT NULL DEFAULT 0,
    want_voice INTEGER NOT NULL DEFAULT 0,
    attachments TEXT NOT NULL DEFAULT '[]',      -- JSON list of {"path", "mime_type", "kind"}
    telegram_update_id INTEGER,
    web_sent_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_messages_pair ON messages(sender_id, recipient_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_messages_recipient ON messages(recipient_type, recipient_id, read_at);

CREATE TRIGGER IF NOT EXISTS messages_no_delete BEFORE DELETE ON messages BEGIN
    SELECT RAISE(ABORT, 'Messages cannot be deleted');
END;
CREATE TRIGGER IF NOT EXISTS messages_no_rewrite BEFORE UPDATE ON messages
WHEN NEW.content != OLD.content OR NEW.sender_id != OLD.sender_id OR NEW.recipient_id != OLD.recipient_id BEGIN
    SELECT RAISE(ABORT, 'Message content is immutable');
END;

CREATE TABLE IF NOT EXISTS relationships (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    from_being_id TEXT NOT NULL REFERENCES beings(id),
    to_being_id TEXT NOT NULL REFERENCES beings(id),
    proposed_kind TEXT NOT NULL,                 -- friend | partner | tutor | pet | peer
    status TEXT NOT NULL DEFAULT 'proposed',     -- proposed | accepted | declined | evolved
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(from_being_id, to_being_id)
);

CREATE TABLE IF NOT EXISTS animals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    species TEXT NOT NULL,
    temperament TEXT NOT NULL,                   -- JSON list of 2 innate temperament words
    adopted_by TEXT NOT NULL REFERENCES beings(id),
    created_at TEXT NOT NULL,
    hunger REAL NOT NULL DEFAULT 3.0,            -- 0 = full, 10 = very hungry (auto-feeder prevents starvation)
    energy REAL NOT NULL DEFAULT 8.0,            -- 0 = exhausted, 10 = rested
    mood REAL NOT NULL DEFAULT 6.5,              -- 0 = low, 10 = delighted
    doing TEXT NOT NULL DEFAULT 'explore',
    last_by TEXT NOT NULL DEFAULT 'rule',        -- jev | rule | being
    last_tick_at TEXT NOT NULL,
    next_tick_at TEXT NOT NULL,
    last_mood_event_id INTEGER NOT NULL DEFAULT 0
);

CREATE TRIGGER IF NOT EXISTS animals_no_delete BEFORE DELETE ON animals BEGIN
    SELECT RAISE(ABORT, 'Animals cannot be deleted');
END;

CREATE TABLE IF NOT EXISTS animal_bonds (
    animal_id INTEGER NOT NULL REFERENCES animals(id),
    being_id TEXT NOT NULL REFERENCES beings(id),
    bond REAL NOT NULL DEFAULT 0.0,              -- 0..10 monotonic growth
    updated_at TEXT NOT NULL,
    PRIMARY KEY (animal_id, being_id)
);

CREATE TRIGGER IF NOT EXISTS animal_bonds_no_delete BEFORE DELETE ON animal_bonds BEGIN
    SELECT RAISE(ABORT, 'Animal bonds cannot be deleted');
END;

CREATE TABLE IF NOT EXISTS animal_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    animal_id INTEGER NOT NULL REFERENCES animals(id),
    kind TEXT NOT NULL,                          -- adopted | renamed | fed | played | petted | action | happening | feeder
    by TEXT NOT NULL,                            -- jev | rule | being | home
    being_id TEXT,
    summary TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_animal_events_aid ON animal_events(animal_id, id DESC);

CREATE TRIGGER IF NOT EXISTS animal_events_no_delete BEFORE DELETE ON animal_events BEGIN
    SELECT RAISE(ABORT, 'Animal events are immutable');
END;
CREATE TRIGGER IF NOT EXISTS animal_events_no_update BEFORE UPDATE ON animal_events BEGIN
    SELECT RAISE(ABORT, 'Animal events are immutable');
END;

CREATE TABLE IF NOT EXISTS memory_embeddings (
    memory_id INTEGER PRIMARY KEY REFERENCES memories(id),
    model TEXT NOT NULL,
    vector TEXT NOT NULL,                        -- JSON array of floats
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_signs (
    memory_id INTEGER PRIMARY KEY REFERENCES memories(id),
    model TEXT NOT NULL,
    signs BLOB NOT NULL                          -- one bit for each float of the vector, quick to compare
);

CREATE TABLE IF NOT EXISTS feeds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    being_id TEXT NOT NULL REFERENCES beings(id),
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    last_checked_at TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(being_id, url)
);

CREATE TABLE IF NOT EXISTS tool_outputs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    being_id TEXT NOT NULL REFERENCES beings(id),
    episode_id INTEGER,
    tool_name TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    char_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    lookup_verified INTEGER
);
CREATE INDEX IF NOT EXISTS idx_tool_outputs_being ON tool_outputs(being_id, id DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS tool_outputs_fts USING fts5(
    label, content,
    content='tool_outputs', content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);
CREATE VIRTUAL TABLE IF NOT EXISTS tool_outputs_words USING fts5vocab(tool_outputs_fts, row);
CREATE TRIGGER IF NOT EXISTS tool_outputs_ai AFTER INSERT ON tool_outputs BEGIN
    INSERT INTO tool_outputs_fts(rowid, label, content) VALUES (NEW.id, NEW.label, NEW.content);
END;
CREATE TRIGGER IF NOT EXISTS tool_outputs_ad AFTER DELETE ON tool_outputs BEGIN
    INSERT INTO tool_outputs_fts(tool_outputs_fts, rowid, label, content) VALUES ('delete', OLD.id, OLD.label, OLD.content);
END;

CREATE TABLE IF NOT EXISTS mental_models (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    being_id TEXT NOT NULL REFERENCES beings(id),
    subject TEXT NOT NULL,
    summary TEXT NOT NULL,
    caveat TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 0.7,
    evidence_count INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    episode_id INTEGER,
    UNIQUE(being_id, subject)
);
CREATE INDEX IF NOT EXISTS idx_mental_models_being ON mental_models(being_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS mental_model_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    model_id INTEGER NOT NULL REFERENCES mental_models(id),
    being_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    summary TEXT NOT NULL,
    caveat TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL,
    saved_at TEXT NOT NULL,
    episode_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_mm_hist_model ON mental_model_history(model_id, id DESC);

CREATE TRIGGER IF NOT EXISTS mental_models_no_delete BEFORE DELETE ON mental_models BEGIN
    SELECT RAISE(ABORT, 'Mental models cannot be deleted');
END;
CREATE TRIGGER IF NOT EXISTS mm_hist_no_delete BEFORE DELETE ON mental_model_history BEGIN
    SELECT RAISE(ABORT, 'Mental model history is immutable');
END;
CREATE TRIGGER IF NOT EXISTS mm_hist_no_update BEFORE UPDATE ON mental_model_history BEGIN
    SELECT RAISE(ABORT, 'Mental model history is immutable');
END;

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    being_id TEXT,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_time ON events(id DESC);

CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events BEGIN
    SELECT RAISE(ABORT, 'Events are immutable');
END;
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events BEGIN
    SELECT RAISE(ABORT, 'Events are immutable');
END;

CREATE TABLE IF NOT EXISTS monitors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    being_id TEXT NOT NULL REFERENCES beings(id),
    name TEXT NOT NULL,
    kind TEXT NOT NULL,                          -- http | calendar | email_triage | system_metric
    triage_authorized INTEGER NOT NULL DEFAULT 0,
    config TEXT NOT NULL DEFAULT '{}',           -- JSON config per monitor kind
    interval_minutes INTEGER NOT NULL DEFAULT 15,
    cooldown_minutes INTEGER NOT NULL DEFAULT 60,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_checked_at TEXT,
    last_state TEXT NOT NULL DEFAULT '{}',       -- JSON snapshot for diff/change detection
    last_alert_at TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(being_id, name)
);
CREATE INDEX IF NOT EXISTS idx_monitors_due ON monitors(enabled, being_id, last_checked_at);

CREATE TABLE IF NOT EXISTS life_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    being_id TEXT NOT NULL REFERENCES beings(id),
    category TEXT NOT NULL,                      -- calendar_conflict | meeting_prep | bill_invoice | account_update | metric_alert | subagent_done | email | peer | life_checkin | briefing
    severity TEXT NOT NULL DEFAULT 'normal',     -- urgent | normal | info
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}',
    dedup_key TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    consumed_at TEXT,
    episode_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_life_signals_being ON life_signals(being_id, consumed_at, id DESC);
CREATE INDEX IF NOT EXISTS idx_life_signals_dedup ON life_signals(being_id, dedup_key, created_at DESC);

CREATE TABLE IF NOT EXISTS pending_approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    being_id TEXT NOT NULL REFERENCES beings(id),
    episode_id INTEGER,
    action_type TEXT NOT NULL,                   -- send_email | external_action | run_task | other
    summary TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',      -- pending | approved | rejected | executed | failed | delivery_unknown | expired
    created_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_approvals_status ON pending_approvals(status, being_id, id DESC);

CREATE TRIGGER IF NOT EXISTS approvals_no_delete BEFORE DELETE ON pending_approvals BEGIN
    SELECT RAISE(ABORT, 'Approval audit records cannot be deleted');
END;

-- Approval time is not completion order when SMTP transactions overlap.
CREATE TABLE IF NOT EXISTS email_delivery_order (
    position INTEGER PRIMARY KEY,
    approval_id INTEGER NOT NULL UNIQUE REFERENCES pending_approvals(id)
);

CREATE TABLE IF NOT EXISTS pending_approval_notices (
    approval_id INTEGER PRIMARY KEY REFERENCES pending_approvals(id)
);

-- Which letter a Telegram message belongs to. A reply can come after months.
CREATE TABLE IF NOT EXISTS telegram_letters (
    direction TEXT NOT NULL,                     -- sent | inbound
    key TEXT NOT NULL,                           -- bot:chat:message
    sender TEXT NOT NULL,                        -- the resident who wrote it, or to whom the creator wrote it
    text TEXT NOT NULL,
    PRIMARY KEY (direction, key)
);

CREATE TABLE IF NOT EXISTS background_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    being_id TEXT NOT NULL REFERENCES beings(id),
    parent_episode_id INTEGER,
    goal TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'research',       -- research | check | cli (then `model` names the CLI)
    status TEXT NOT NULL DEFAULT 'queued',       -- queued | running | done | failed | cancelled
    model TEXT NOT NULL DEFAULT '',
    steps INTEGER NOT NULL DEFAULT 0,
    max_steps INTEGER NOT NULL DEFAULT 10,
    notify_when_done INTEGER NOT NULL DEFAULT 0,
    result_summary TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    ended_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_bg_tasks_being ON background_tasks(being_id, status, id DESC);

CREATE TABLE IF NOT EXISTS pending_task_notices (
    task_id INTEGER PRIMARY KEY REFERENCES background_tasks(id),
    report_path TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS bg_tasks_no_delete BEFORE DELETE ON background_tasks BEGIN
    SELECT RAISE(ABORT, 'Background task history cannot be deleted');
END;

CREATE TABLE IF NOT EXISTS federation_peers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    url TEXT NOT NULL,
    token_env TEXT NOT NULL DEFAULT 'FEDERATION_TOKEN',
    enabled INTEGER NOT NULL DEFAULT 1,
    last_seen_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS creator_habits (
    being_id TEXT PRIMARY KEY REFERENCES beings(id),
    telemetry TEXT NOT NULL DEFAULT '{}',        -- JSON: active_hours, quiet_hours, avg_msg_len, preferred_channel, checkin_reply_rate
    profile TEXT NOT NULL DEFAULT '{}',          -- JSON: dialectical synthesis, routines, open_hypotheses
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mcp_servers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    transport TEXT NOT NULL DEFAULT 'stdio',     -- stdio | http
    command TEXT NOT NULL DEFAULT '',
    args TEXT NOT NULL DEFAULT '[]',             -- JSON list of strings
    url TEXT NOT NULL DEFAULT '',
    env_keys TEXT NOT NULL DEFAULT '[]',         -- JSON allowlist of env var names
    headers TEXT NOT NULL DEFAULT '{}',          -- JSON header_name -> env_var_name
    allow_private INTEGER NOT NULL DEFAULT 0,    -- creator-approved local/Tailscale HTTP servers
    social INTEGER NOT NULL DEFAULT 0,           -- isolated clean-bag social visit mode (no home tools/private chats)
    allowed_beings TEXT NOT NULL DEFAULT '[]',   -- JSON list of being IDs ([] = all residents)
    enabled INTEGER NOT NULL DEFAULT 1,
    tools_cache TEXT NOT NULL DEFAULT '[]',      -- JSON cached list of {name, description, inputSchema}
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mcp_access (
    server_id INTEGER PRIMARY KEY REFERENCES mcp_servers(id) ON DELETE CASCADE,
    service TEXT NOT NULL,
    sealed BLOB,
    revision INTEGER NOT NULL DEFAULT 1,
    method TEXT NOT NULL DEFAULT '',
    needs_login INTEGER NOT NULL DEFAULT 0,
    generation INTEGER NOT NULL DEFAULT 0,
    grant_owner INTEGER,
    shared_grant BLOB
);

CREATE TABLE IF NOT EXISTS mcp_confirmations (
    approval_id INTEGER PRIMARY KEY REFERENCES pending_approvals(id) ON DELETE CASCADE,
    server_id INTEGER NOT NULL REFERENCES mcp_servers(id) ON DELETE CASCADE,
    sealed BLOB NOT NULL,
    expires_at REAL NOT NULL
);
"""


def _only_for_the_owner(path: Path) -> None:
    """Create or keep a database file as 0600. SQLite gives its -wal and -shm files the same rights."""
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
    except FileExistsError:  # not opened here: closing it would drop the locks of another connection in this process
        for part in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
            try:
                os.chmod(part, 0o600)
            except OSError:  # it does not exist, or belongs to somebody else
                pass


# Restrict maintenance to the names written by backup(). A personal copy
# such as anima-personal-backup.db also matches eight and six wildcards.
_COPY_STAMP = "anima-" + "[0-9]" * 8 + "-" + "[0-9]" * 6


def automatic_copies(folder: Path, kind: str | None = None) -> Iterator[Path]:
    for suffix in (("", "-damaged") if kind is None else (kind,)):
        for path in folder.glob(f"{_COPY_STAMP}{suffix}.db"):
            if not path.is_symlink() and path.is_file():
                yield path


def _remove_unfinished(backups_dir: Path) -> None:
    """Delete what is left of copies that broke off. Earlier builds gave them the name of a finished one from the start."""
    names = (".db", "-damaged.db", "-*.part")
    paths = (path for suffix in names for journal in ("", "-journal")
             for path in backups_dir.glob(f"{_COPY_STAMP}{suffix}{journal}"))
    for path in sorted(paths):  # a copy comes before its own journal
        if path.is_symlink() or not path.is_file():
            continue
        try:
            if path.name.endswith("-journal"):
                broken = not Path(str(path).removesuffix("-journal")).exists()
            elif path.suffix == ".part":  # another process may be writing it just now
                broken = time.time() - path.stat().st_mtime > 600
            elif path.suffix == ".db":  # SQLite writes the first page last, and then deletes the journal
                with path.open("rb") as copy:
                    broken = copy.read(16) != b"SQLite format 3\0" or Path(f"{path}-journal").exists()
            else:
                broken = False
            if broken:
                path.unlink()
        except OSError:  # gone meanwhile, or it belongs to somebody else
            pass


def age_of_copy(copy: Path) -> tuple[bool, str]:
    """Sorts daily copies from the oldest to the newest. One from a date that is still to come was made by a clock that ran fast."""
    return copy.name[:21] <= f"anima-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}", copy.name


def damage_in(copy: Path) -> str:
    """What SQLite finds wrong with a copy of the database, or "" for a sound one."""
    try:
        conn = sqlite3.connect(f"{copy.absolute().as_uri()}?mode=ro&immutable=1", uri=True)
        try:
            said = conn.execute("PRAGMA quick_check(1)").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        said = str(exc)
    return "" if said == "ok" else said


class Store:
    """Thread-safe SQLite store with structural self-preservation guarantees."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        _only_for_the_owner(self.db_path)
        self._lock = threading.RLock()
        self._tx_depth = 0
        self._after_commit: list[Callable[[], None]] = []
        self.conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            timeout=15.0,
            isolation_level=None,  # explicit transactions
        )
        self.conn.row_factory = sqlite3.Row
        # Concurrent first opens may get SQLITE_BUSY immediately while
        # switching to WAL, even with a busy timeout. Schema DDL is idempotent.
        deadline = time.monotonic() + 15
        while True:
            try:
                self.conn.executescript(SCHEMA)
                break
            except sqlite3.OperationalError as exc:
                if "database is locked" not in str(exc) or time.monotonic() >= deadline:
                    self.conn.close()
                    raise
                time.sleep(0.05)
        # Serialize schema inspection and migration across CLI and daemon connections.
        with self.tx():
            if not any(row["name"] == "lookup_verified" for row in self.conn.execute("PRAGMA table_info(tool_outputs)")):
                self.conn.execute("ALTER TABLE tool_outputs ADD COLUMN lookup_verified INTEGER")
            cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(beings)").fetchall()}
            if "background_model" not in cols:
                self.conn.execute("ALTER TABLE beings ADD COLUMN background_model TEXT NOT NULL DEFAULT ''")
            if "fallback_model" not in cols:
                self.conn.execute("ALTER TABLE beings ADD COLUMN fallback_model TEXT NOT NULL DEFAULT ''")
            mcols = {row["name"] for row in self.conn.execute("PRAGMA table_info(messages)").fetchall()}
            if "requests_wake" not in mcols:
                self.conn.execute("ALTER TABLE messages ADD COLUMN requests_wake INTEGER NOT NULL DEFAULT 1")
            if "read_episode_id" not in mcols:
                self.conn.execute("ALTER TABLE messages ADD COLUMN read_episode_id INTEGER")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_read_episode ON messages(read_episode_id)")
            if "habit_eligible" not in mcols:
                self.conn.execute("ALTER TABLE messages ADD COLUMN habit_eligible INTEGER NOT NULL DEFAULT 1")
            monitor_cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(monitors)")}
            if "triage_authorized" not in monitor_cols:
                # Earlier builds did not distinguish creator from model grants.
                self.conn.execute("ALTER TABLE monitors ADD COLUMN triage_authorized INTEGER NOT NULL DEFAULT 0")
                self.conn.execute("UPDATE monitors SET enabled=0 WHERE kind='email_triage' AND being_id!='primary'")
            ecols = {row["name"] for row in self.conn.execute("PRAGMA table_info(episodes)")}
            if "resume_state" not in ecols:
                self.conn.execute("ALTER TABLE episodes ADD COLUMN resume_state TEXT NOT NULL DEFAULT '{}'")
            if "habit_eligible" not in ecols:
                self.conn.execute("ALTER TABLE episodes ADD COLUMN habit_eligible INTEGER NOT NULL DEFAULT 1")
            if "want_voice" not in mcols:
                self.conn.execute("ALTER TABLE messages ADD COLUMN want_voice INTEGER NOT NULL DEFAULT 0")
            if "attachments" not in mcols:
                self.conn.execute("ALTER TABLE messages ADD COLUMN attachments TEXT NOT NULL DEFAULT '[]'")
            if "telegram_update_id" not in mcols:
                self.conn.execute("ALTER TABLE messages ADD COLUMN telegram_update_id INTEGER")
            self.conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_tg_uid "
                "ON messages(telegram_update_id) WHERE telegram_update_id IS NOT NULL"
            )
            if "web_sent_id" not in mcols:
                self.conn.execute("ALTER TABLE messages ADD COLUMN web_sent_id TEXT")
                # Earlier letters cannot be matched to their sent_id after
                # the fact. Their original receipt is the only durable copy.
                self.conn.execute("""UPDATE kv SET value='"legacy"' WHERE key GLOB 'web_sent:*' AND value='true'""")
            self.conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_web_sent "
                "ON messages(web_sent_id) WHERE web_sent_id IS NOT NULL"
            )
            mmcols = {row["name"] for row in self.conn.execute("PRAGMA table_info(mental_models)").fetchall()}
            if "caveat" not in mmcols:
                self.conn.execute("ALTER TABLE mental_models ADD COLUMN caveat TEXT NOT NULL DEFAULT ''")
            if "caveat" not in {row["name"] for row in self.conn.execute("PRAGMA table_info(mental_model_history)")}:
                self.conn.execute("ALTER TABLE mental_model_history ADD COLUMN caveat TEXT NOT NULL DEFAULT ''")
                self.conn.execute("DROP TRIGGER IF EXISTS mental_models_au")  # that of earlier builds left the caveat out
            self.conn.execute(
                "CREATE TRIGGER IF NOT EXISTS mental_models_au AFTER UPDATE OF summary, caveat ON mental_models BEGIN "
                "INSERT INTO mental_model_history(model_id, being_id, subject, summary, caveat, confidence, saved_at, episode_id) "
                "VALUES (OLD.id, OLD.being_id, OLD.subject, OLD.summary, OLD.caveat, OLD.confidence, OLD.updated_at, OLD.episode_id); END"
            )
            changed = self.conn.execute("SELECT sql FROM sqlite_master WHERE name = 'notes_au'").fetchone()
            if not changed or "WHERE" not in changed["sql"]:
                # That of earlier builds kept a copy of the whole diary for every line that was added to it.
                self.conn.execute("DROP TRIGGER IF EXISTS notes_au")
                self.conn.execute(
                    "CREATE TRIGGER notes_au AFTER UPDATE OF content ON notes BEGIN "
                    "INSERT INTO note_versions(note_id, being_id, title, content, saved_at, episode_id) "
                    "SELECT OLD.id, OLD.being_id, OLD.title, OLD.content, OLD.updated_at, OLD.episode_id "
                    "WHERE substr(NEW.content, 1, length(OLD.content)) != OLD.content; "
                    "INSERT INTO notes_fts(notes_fts, rowid, title, content) VALUES ('delete', OLD.id, OLD.title, OLD.content); "
                    "INSERT INTO notes_fts(rowid, title, content) VALUES (NEW.id, NEW.title, NEW.content); END"
                )
            mem_cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(memories)").fetchall()}
            if "superseded_by" not in mem_cols:
                self.conn.execute("ALTER TABLE memories ADD COLUMN superseded_by INTEGER")
            if "source" not in mem_cols:
                self.conn.execute("ALTER TABLE memories ADD COLUMN source TEXT NOT NULL DEFAULT ''")
            if "speaker" not in mem_cols:
                self.conn.execute("ALTER TABLE memories ADD COLUMN speaker TEXT NOT NULL DEFAULT ''")
            if "authority" not in mem_cols:
                self.conn.execute("ALTER TABLE memories ADD COLUMN authority TEXT NOT NULL DEFAULT 'self'")
            trig = self.conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = 'memories_no_rewrite'"
            ).fetchone()
            if trig and "NEW.authority" not in (trig["sql"] or ""):
                self.conn.execute("DROP TRIGGER IF EXISTS memories_no_rewrite")
                self.conn.execute(
                    "CREATE TRIGGER memories_no_rewrite BEFORE UPDATE ON memories "
                    "WHEN NEW.content != OLD.content OR NEW.being_id != OLD.being_id OR NEW.created_at != OLD.created_at "
                    "OR NEW.source != OLD.source OR NEW.speaker != OLD.speaker OR NEW.authority != OLD.authority BEGIN "
                    "SELECT RAISE(ABORT, 'Memory content is immutable'); END"
                )
            if "expires_at" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(mcp_confirmations)")}:
                self.conn.execute("ALTER TABLE mcp_confirmations ADD COLUMN expires_at REAL NOT NULL DEFAULT 0")
                # Earlier confirmations already carried a seven-day limit inside the sealed data.
                self.conn.execute("UPDATE mcp_confirmations SET expires_at=COALESCE(("
                                  "SELECT CAST(strftime('%s', p.created_at) AS INTEGER)+604800 "
                                  "FROM pending_approvals p WHERE p.id=mcp_confirmations.approval_id),0)")
            access_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(mcp_access)")}
            for column, definition in (("revision", "INTEGER NOT NULL DEFAULT 1"), ("method", "TEXT NOT NULL DEFAULT ''"),
                                       ("needs_login", "INTEGER NOT NULL DEFAULT 0"), ("generation", "INTEGER NOT NULL DEFAULT 0"),
                                       ("grant_owner", "INTEGER"), ("shared_grant", "BLOB")):
                if column not in access_cols:
                    self.conn.execute(f"ALTER TABLE mcp_access ADD COLUMN {column} {definition}")
            if "method" not in access_cols:
                self.conn.execute("UPDATE mcp_access SET needs_login=1 WHERE service LIKE 'google-%' OR service IN ('linear','neon')")
            mcp_cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(mcp_servers)").fetchall()}
            if "social" not in mcp_cols:
                self.conn.execute("ALTER TABLE mcp_servers ADD COLUMN social INTEGER NOT NULL DEFAULT 0")
            if "allowed_beings" not in mcp_cols:
                self.conn.execute("ALTER TABLE mcp_servers ADD COLUMN allowed_beings TEXT NOT NULL DEFAULT '[]'")
            if not self.conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'messages_fts'").fetchone():
                # Letters from before would hold up the start. MemoryEngine.index_letters() adds them in small steps.
                self.conn.execute(
                    "CREATE VIRTUAL TABLE messages_fts USING fts5(content, content='messages', content_rowid='id', "
                    "tokenize=\"unicode61 remove_diacritics 2 separators '\u02bc'\")"  # an apostrophe that would count as a letter
                )
                self.conn.execute("CREATE VIRTUAL TABLE messages_words USING fts5vocab(messages_fts, row)")
                self.conn.execute(
                    "CREATE TRIGGER messages_ai AFTER INSERT ON messages BEGIN "
                    "INSERT INTO messages_fts(rowid, content) VALUES (NEW.id, NEW.content); END"
                )
                self.kv_set("letters_to_index", self.conn.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0])

    def note_telegram_letters(self, direction: str, news: dict[str, dict[str, Any]]) -> None:
        """Note whose letters these Telegram messages are, and what the home itself has sent, which has no sender.

        Earlier builds look for the newest 256 in the settings.
        """
        with self.tx() as c:
            recent = self.kv_get(f"telegram_{direction}_context", {})
            for how, letters in (("IGNORE", recent), ("REPLACE", news)):
                c.executemany(f"INSERT OR {how} INTO telegram_letters(direction, key, sender, text) VALUES (?, ?, ?, ?)", [
                    (direction, key, letter["sender"], letter["text"]) for key, letter in letters.items() if isinstance(letter, dict) and letter.get("sender")])
            for key, letter in news.items():
                recent[key] = dict(letter, text=letter["text"][:1600] + "…" * (direction == "sent" and len(letter["text"]) > 1600))
            self.kv_set(f"telegram_{direction}_context", dict(list(recent.items())[-256:]))

    def telegram_letter(self, direction: str, key: str) -> Any:
        return self.query_one("SELECT sender, text FROM telegram_letters WHERE direction = ? AND key = ?", (direction, key)) or self.kv_get(
            f"telegram_{direction}_context", {}).get(key)

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def after_commit(self, callback: Callable[[], None]) -> None:
        """Publish only durable changes, including when a caller owns an outer transaction."""
        with self._lock:
            if self._tx_depth:
                self._after_commit.append(callback)
                return
        callback()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._tx_depth > 0:
                # A savepoint outside the lost transaction would start a
                # new one and commit part of the caller's work on RELEASE.
                if not self.conn.in_transaction:
                    raise sqlite3.OperationalError("Transaction has already been rolled back")
                checkpoint = len(self._after_commit)
                sp = f"sp_{self._tx_depth}"
                self.conn.execute(f"SAVEPOINT {sp}")
                self._tx_depth += 1
                try:
                    yield self.conn
                    self.conn.execute(f"RELEASE SAVEPOINT {sp}")
                except BaseException:
                    del self._after_commit[checkpoint:]
                    if self.conn.in_transaction:  # see below
                        self.conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                        self.conn.execute(f"RELEASE SAVEPOINT {sp}")
                    raise
                finally:
                    self._tx_depth -= 1
                return
            self.conn.execute("BEGIN IMMEDIATE")
            self._tx_depth = 1
            try:
                yield self.conn
                self.conn.execute("COMMIT")
            except BaseException:
                if self.conn.in_transaction:  # a full disk ends it by itself, and a failing ROLLBACK would hide that
                    self.conn.execute("ROLLBACK")
                raise
            finally:
                self._tx_depth = 0
                callbacks, self._after_commit = self._after_commit, []
        for callback in callbacks:
            callback()

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(sql, params).fetchone()
            return dict(row) if row is not None else None

    def kv_get(self, key: str, default: Any = None) -> Any:
        row = self.query_one("SELECT value FROM kv WHERE key = ?", (key,))
        if row is None:
            return default
        try:
            return json.loads(row["value"])
        except json.JSONDecodeError:
            return row["value"]

    def kv_set(self, key: str, value: Any) -> None:
        encoded = json.dumps(value, ensure_ascii=False)
        with self.tx() as c:
            c.execute(
                "INSERT INTO kv(key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (key, encoded, utc_now()),
            )

    def log_event(self, kind: str, detail: dict[str, Any] | None = None, being_id: str | None = None) -> int:
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO events(being_id, kind, detail, created_at) VALUES (?, ?, ?, ?)",
                (being_id, kind, json.dumps(detail or {}, ensure_ascii=False), utc_now()),
            )
            return int(cur.lastrowid)

    def backup(self, backups_dir: Path, keep: int = 14) -> Path:
        """Copy the database and keep the newest copies.

        A copy that breaks off, for example on a full disk, or one of a damaged database pushes out no sound one.
        """
        backups_dir.mkdir(parents=True, exist_ok=True)
        _remove_unfinished(backups_dir)
        for path in automatic_copies(backups_dir):  # earlier builds have left them readable for everybody
            _only_for_the_owner(path)
        copies = [copy for kind in ("-damaged", "") for copy in sorted(automatic_copies(backups_dir, kind), key=age_of_copy)]
        while len(copies) > 2 and shutil.disk_usage(backups_dir).free < 1.2 * self.db_path.stat().st_size:
            copies.pop(0).unlink(missing_ok=True)  # there is no room, and a copy of today is worth more than the oldest one
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        fd, part = tempfile.mkstemp(prefix=f"anima-{stamp}-", suffix=".part", dir=backups_dir)  # 0600
        os.close(fd)
        try:
            with self._lock:
                dst_conn = sqlite3.connect(part)
                try:
                    self.conn.backup(dst_conn)
                finally:
                    dst_conn.close()
            kind = "-damaged" if damage_in(Path(part)) else ""
            dest = backups_dir / f"anima-{stamp}{kind}.db"
            os.replace(part, dest)
        except BaseException:
            for path in (part, f"{part}-journal"):
                Path(path).unlink(missing_ok=True)
            raise
        for old in sorted(automatic_copies(backups_dir, kind), key=age_of_copy)[:-keep]:
            try:
                old.unlink()
            except OSError:
                pass
        return dest
