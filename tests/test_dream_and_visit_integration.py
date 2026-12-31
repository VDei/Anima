"""Integration paths exercised on temporary SQLite homes with scripted model replies."""

import json
from types import SimpleNamespace
from unittest.mock import Mock, MagicMock

import pytest

from anima.channels import telegram
from anima.config import Config
from anima.core.being import create_being_record
from anima.core.episode import detect_exit_intent
from anima.core.social import run_social_visit
from anima.memory.dreaming import (
    _apply_supersede_link,
    _dream_in_cooldown,
    _parse_supersede_links,
    consolidate_sleep,
    should_dream,
)
from anima.memory.embeddings import EmbeddingClient
from anima.memory.recall import MemoryEngine
from anima.providers.base import Reply, ToolCall
from anima.store import Store, utc_now
from anima.tools.connectors import wrap_untrusted_external
from anima.tools.skills import SkillManager, skill_body_sha256
from anima.web.server import _make_handler


@pytest.fixture
def home(tmp_path):
    cfg = Config(home=tmp_path)
    store = Store(cfg.db_path)
    try:
        resident = create_being_record(store, name="Mira", model="test:mock")
        yield SimpleNamespace(config=cfg, store=store, resident=resident, memory=MemoryEngine(store))
    finally:
        store.close()


def test_only_live_distinct_memories_of_the_same_resident_can_be_linked(home):
    other = create_being_record(home.store, name="Sofia", model="test:mock", kind="companion")
    a, b, c, archived = [home.memory.add_memory("primary", word) for word in ("a", "b", "c", "d")]
    foreign = home.memory.add_memory(other["id"], "e")
    with home.store.tx() as db:
        db.execute("UPDATE memories SET archived = 1 WHERE id = ?", (archived,))
        assert _apply_supersede_link(db, "primary", a, b)
        for old, new in ((b, a), (b, b), (b, archived), (archived, b), (b, foreign), (foreign, b)):
            assert not _apply_supersede_link(db, "primary", old, new)
        assert _apply_supersede_link(db, "primary", b, c)
        assert not _apply_supersede_link(db, "primary", c, a)
    assert [r["id"] for r in home.memory.recent_memories("primary")] == [c]
    assert not _parse_supersede_links([{"old_id": bad, "new_id": 2} for bad in (True, 1.1, 2**63, 0, -1)])


def wake(store):
    with store.tx() as db:
        db.execute(
            "INSERT INTO episodes(being_id, trigger, status, started_at, ended_at, model, system_prompt, messages, steps, summary) "
            "VALUES ('primary', 'manual', 'done', ?, ?, 'test:mock', '', '[]', 1, 'Prepared the garden')",
            (utc_now(), utc_now()),
        )


def test_legacy_invalid_corrections_never_count_as_current(home):
    a = home.memory.add_memory("primary", "The garden gate is red.")
    b = home.memory.add_memory("primary", "The garden gate is green.", supersedes_id=a)
    with home.store.tx() as db:
        db.execute("UPDATE memories SET archived = 1 WHERE id = ?", (b,))
    assert home.memory._resolve_latest_memory("primary", a) is None
    assert b not in {hit["id"] for hit in home.memory.recall("primary", "garden gate")}
    with home.store.tx() as db:
        db.execute("UPDATE memories SET archived = 0, superseded_by = ? WHERE id = ?", (a, b))
    assert home.memory._resolve_latest_memory("primary", a) is None
    assert home.memory.associate("primary", "garden gate") == []


@pytest.mark.parametrize("enabled", [False, True])
def test_dream_applies_only_the_displayed_corrections_and_keeps_other_projects(home, enabled):
    home.config.dream_hygiene_enabled = enabled
    state = {"ongoing_projects": ["Garden", "Books"]}
    with home.store.tx() as db:
        db.execute("UPDATE beings SET state = ? WHERE id = 'primary'", (json.dumps(state),))
    being = home.store.query_one("SELECT * FROM beings WHERE id='primary'")
    old, new = [home.memory.add_memory("primary", "We meet on Thursdays to discuss the community garden.") for _ in range(2)]
    unrelated = home.memory.add_memory("primary", "My favorite instrument is a piano.")
    guest = home.memory.add_memory("primary", "We meet on Thursdays to discuss the community garden.", speaker="Guest")
    wake(home.store)

    def complete(*args, system, messages, **kwargs):
        assert ("supersede_links" in system) is enabled
        assert ('"old_id": ' + str(old) in messages[0]["text"]) is enabled
        return Reply(text=json.dumps({
            "insights": ["I took a small step towards finishing our plan."],
            "ongoing_projects": ["Seeds", "Books", {"title": "not a title"}],
            "completed_projects": ["Books"],
            "supersede_links": [{"old_id": a, "new_id": b} for a, b in
                                ((old, new), (new, old), (unrelated, new), (new, guest))],
        })), "test:mock"

    router = SimpleNamespace(complete_with_failover=complete, config=home.config)
    assert consolidate_sleep(home.store, home.memory, router, being)["consolidated"] == 1
    current = {r["id"] for r in home.memory.recent_memories("primary")}
    assert {new, unrelated, guest} <= current
    assert (old not in current) is enabled
    state = json.loads(home.store.query_one("SELECT state FROM beings WHERE id='primary'")["state"])
    assert state["ongoing_projects"] == (["Seeds", "Garden"] if enabled else ["Garden", "Books"])
    wake(home.store)
    assert should_dream(home.store, "primary", threshold=1)
    assert should_dream(home.store, "primary", threshold=1, respect_cooldown=True) is not enabled


def test_unreadable_dream_leaves_waking_pending_without_cooldown(home):
    home.config.dream_hygiene_enabled = True
    router = SimpleNamespace(complete_with_failover=lambda *a, **k: (Reply(text="No JSON"), "test:mock"), config=home.config)
    wake(home.store)
    assert consolidate_sleep(home.store, home.memory, router, home.resident)["consolidated"] == 0
    assert not _dream_in_cooldown(home.store, "primary")
    assert home.store.query_one("SELECT consolidated FROM episodes")["consolidated"] == 0
    wake(home.store)  # enough new evidence after a failed dream
    assert should_dream(home.store, "primary", threshold=1, respect_cooldown=True)


def test_dream_settings_are_rechecked_before_writing(home):
    home.config.dream_hygiene_enabled = True
    wake(home.store)
    a, b = [home.memory.add_memory("primary", "We meet on Thursdays to discuss the community garden.") for _ in range(2)]

    def complete(*args, **kwargs):
        home.config.dream_hygiene_enabled = False
        return Reply(text=json.dumps({
            "insights": ["My notes are clearer now."],
            "ongoing_projects": ["Garden"],
            "supersede_links": [{"old_id": a, "new_id": b}],
        })), "test:mock"

    router = SimpleNamespace(complete_with_failover=complete, config=home.config)
    assert consolidate_sleep(home.store, home.memory, router, home.resident)["consolidated"] == 1
    assert not _dream_in_cooldown(home.store, "primary")
    assert {a, b} <= {r["id"] for r in home.memory.recent_memories("primary")}
    assert not json.loads(home.store.query_one("SELECT state FROM beings WHERE id='primary'")["state"]).get("ongoing_projects")


def test_embedding_search_includes_a_better_match_from_the_next_page(home):
    home.config.embedding_model = "ollama:test"
    client = EmbeddingClient(home.store, home.config)
    with home.store.tx() as db:
        for i in range(502):
            mid = home.memory.add_memory("primary", str(i))
            db.execute("INSERT INTO memory_signs(memory_id, model, signs) VALUES (?, ?, ?)",
                       (mid, client.model_spec, b"\xff" if i >= 500 else b"\x00"))
    assert client.nearest("primary", [1.0] * 8, limit=3) == [501, 502, 1]
    assert client.nearest("primary", [1.0] * 8, limit=0) == []


@pytest.mark.parametrize(("actions", "expect_wrapup"), [
    ([("say", "I'm leaving now.")], True),
    ([("say", "Goodbye."), ("say", "Take care.")], True),
    ([("say", "Goodbye."), ("read", ""), ("say", "Take care.")], False),
    ([("say", "Я не виходжу.")], False),
    ([("say", "I'm leaving a note for the others.")], False),
    ([("say", "I'm leaving now?")], False),
    ([("read", "I'm leaving.")], False),
    ([("say", "I'm leaving."), ("leave", "")], False),
    ([("say", "I'm leaving now, blocked.")], False),
])
def test_visit_only_responds_to_delivered_farewells(home, actions, expect_wrapup):
    server = {"id": 1, "name": "club", "enabled": True, "social": True, "tools_cache": [{"name": "say"}]}

    def call(sid, tool, args, **kwargs):
        if "blocked" in args["text"]:
            return "Outbound guard blocked sending"
        text = "I'm leaving now." if tool == "read" else "Delivered"
        return wrap_untrusted_external("mcp:club:" + tool, text)

    mcp = SimpleNamespace(get_server=lambda *a, **kw: server, call_tool=call)
    seen = []
    remaining = list(actions)

    def complete(*args, messages, **kwargs):
        seen.extend(m["text"] for m in messages if m["role"] == "user")
        if not remaining:
            return Reply(text="Back home."), "test:mock"
        tool, text = remaining.pop(0)
        calls = [ToolCall(id=str(len(remaining)), name="mcp", arguments={
            "action": "call", "tool": tool, "arguments": {"text": text},
        })]
        if remaining and remaining[0][0] == "leave":
            remaining.pop(0)
            calls.append(ToolCall(id="leave", name="mcp", arguments={
                "action": "call", "tool": "leave", "arguments": {"text": ""},
            }))
        return Reply(text="I'm leaving now.", tool_calls=calls), "test:mock"

    result = run_social_visit(
        store=home.store, memory=home.memory, router=SimpleNamespace(complete_with_failover=complete),
        config=home.config, mcp=mcp, being_id="primary", server_ref="club",
    )
    assert result["ok"] and result["summary"] == "Back home."
    assert any("You have said goodbye" in s for s in seen) is expect_wrapup
    assert not detect_exit_intent([{"role": "assistant", "text": "Я виходжу."},
                                   {"role": "user", "text": "Wait!"}])["should_exit"]


def test_skill_hash_is_computed_from_the_current_parsed_body(tmp_path):
    manager = SkillManager(tmp_path, "primary")
    saved = manager.save_skill("garden", content="Plant seeds.")
    path = manager.room_root / saved["path"]
    assert saved["body_sha256"] == skill_body_sha256("Plant seeds.")
    path.write_text("---\nname: Garden\nbody_sha256: stale\n---\nWater them.\n", encoding="utf-8")
    assert manager.read_skill("garden")["body_sha256"] == manager.list_skills()[0]["body_sha256"] == skill_body_sha256("Water them.")


def test_download_header_and_telegram_upload_handle_unicode(home, monkeypatch):
    headers = Mock()
    _make_handler(home, None)._send_headers(headers, 200, "application/octet-stream", save_as="../звіт.wav")
    values = dict(call.args for call in headers.send_header.call_args_list)
    assert values["Content-Disposition"] == "attachment; filename*=UTF-8''%D0%B7%D0%B2%D1%96%D1%82.wav"
    _make_handler(home, None)._send_headers(headers, 200, "application/octet-stream", save_as="old\udcff.wav")
    values = dict(call.args for call in headers.send_header.call_args_list)
    assert values["Content-Disposition"].endswith("old_.wav")
    opener = MagicMock()
    opener.open.return_value.__enter__.return_value.read.return_value = b'{"ok": true}'
    monkeypatch.setattr(telegram, "_secure_opener", lambda url: opener)
    bridge = telegram.TelegramBridge(home, api_base="https://example.invalid")
    monkeypatch.setattr(bridge, "_current_token", lambda: "placeholder")
    monkeypatch.setattr(bridge, "_remember_sent", Mock())
    for name, mime in (("звіт.wav", "audio/wav"), ("report.txt", "application/octet-stream")):
        bridge.send_document("1", b"sample", filename=name, mime_type="audio/wav")
        body = opener.open.call_args.args[0].data
        assert f'filename="{name}"'.encode() in body
        assert f"Content-Type: {mime}".encode() in body
    bridge.send_voice("1", b"sample", filename="recording.txt")
    assert b'filename="voice.ogg"' in opener.open.call_args.args[0].data
