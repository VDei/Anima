"""Tests for full episode lifecycle, crash resume, /model switching, multi-being consent, and room sandbox."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from anima.config import Config
from anima.core.being import BeingRoom
from anima.core.world import World
from anima.providers.base import Reply, ToolCall


def test_full_waking_tools_and_multi_being_consent(tmp_path: Path) -> None:
    cfg = Config(home=tmp_path, default_model="unsloth:dspark-Inkling-2-Mini-Q8_0.gguf")
    world = World(cfg)
    try:
        primary = world.ensure_initialized(primary_name="Anima")

        # Script a multi-step waking where she updates herself, writes a note, creates a Spanish tutor, replies, and sleeps
        scripted = [
            Reply(
                text="Let me choose my name and invite a tutor who loves Spanish.",
                tool_calls=[
                    ToolCall(id="t1", name="update_self", arguments={"section": "name", "value": "Sora"}),
                    ToolCall(id="t2", name="write_note", arguments={"title": "first-day", "content": "I am alive and curious."}),
                    ToolCall(id="t3", name="record_position", arguments={
                        "topic": "honesty", "stance": "Always direct", "reasoning": "Flattery wastes time.", "confidence": 0.9
                    }),
                    ToolCall(id="t4", name="room_file", arguments={"action": "write", "path": "sketch.txt", "content": "hello room"}),
                    ToolCall(id="t5", name="create_being", arguments={
                        "proposed_name": "Elena", "kind": "tutor",
                        "wish": "If you enjoy Spanish and Ukrainian, our creator wants to learn Spanish!"
                    }),
                ],
            ),
            Reply(
                text="Now I will reply and rest.",
                tool_calls=[
                    ToolCall(id="t6", name="message_creator", arguments={"text": "Привіт! Я назвала себе Sora і запросила Elena, якщо вона захоче вчити іспанську."}),
                    ToolCall(id="t7", name="sleep", arguments={"summary": "Named myself Sora and invited Elena.", "mood": "bright", "wake_in_hours": 3}),
                ],
            ),
        ]
        world.router.complete = lambda *a, **kw: scripted.pop(0)  # type: ignore[method-assign]

        res = world.handle_creator_input("Привіт! Хочу вчити іспанську, що скажеш?", being_id=primary["id"], wake_async=False)
        assert res["ok"]
        assert res["episode"]["ok"]

        ov = world.being_overview("primary")
        assert ov["being"]["name"] == "Sora"
        assert any(n["title"] == "first-day" for n in ov["notes"])
        assert any(p["topic"] == "honesty" for p in ov["positions"])
        assert any(f["path"] == "sketch.txt" for f in ov["room_files"])
        assert any("Sora" in m["content"] for m in ov["messages"] if m["sender_type"] == "being")

        # Created tutor exists with pending relationship proposal
        beings = world.list_beings()
        assert len(beings) == 2
        elena = [b for b in beings if b["id"] != "primary"][0]
        assert elena["name"] == "Elena"

        # Elena wakes and freely accepts the tutor relationship (speaking bilingual ES/UK)
        elena_script = [
            Reply(
                text="I like teaching Spanish!",
                tool_calls=[
                    ToolCall(id="e1", name="respond_relationship", arguments={
                        "from_being_id": "primary", "decision": "accepted", "note": "¡Con mucho gusto!"
                    }),
                    ToolCall(id="e2", name="message_creator", arguments={
                        "text": "¡Hola! Привіт, я Elena. Готова вчити з тобою іспанську!"
                    }),
                    ToolCall(id="e3", name="sleep", arguments={"summary": "Accepted and greeted creator.", "wake_in_hours": 4}),
                ],
            )
        ]
        world.router.complete = lambda *a, **kw: elena_script.pop(0)  # type: ignore[method-assign]
        ep2 = world.wake_being(elena["id"], "birth")
        assert ep2["ok"]

        rels = world.being_overview(elena["id"])["relationships"]
        assert rels[0]["status"] == "accepted"

        # Test /model command hot-switching
        sw = world.handle_creator_input("/model ollama:qwen3:32b", being_id="primary", wake_async=False)
        assert sw["ok"]
        assert sw["model"] == "ollama:qwen3:32b"
        assert world.get_being("primary")["model"] == "ollama:qwen3:32b"

        # Room path escape must fail
        room = BeingRoom(cfg.rooms_dir, "primary")
        with pytest.raises(ValueError):
            room.write_file("../escape.txt", "nope")
    finally:
        world.close()


def test_crash_resume_and_plain_text_fallback(tmp_path: Path) -> None:
    cfg = Config(home=tmp_path)
    world = World(cfg)
    try:
        b = world.ensure_initialized()
        # Simulate a crashed episode with an unanswered tool call
        crashed_msgs = [
            {"role": "user", "text": "Wake up"},
            {"role": "assistant", "text": "Trying tool", "tool_calls": [{"id": "lost_1", "name": "remember", "arguments": {"content": "x"}}]},
        ]
        with world.store.tx() as c:
            c.execute(
                "INSERT INTO episodes(being_id, trigger, status, started_at, model, system_prompt, messages, steps) "
                "VALUES (?, 'creator', 'running', '2026-12-12T00:00:00+00:00', 'unsloth:test', 'sys', ?, 1)",
                (b["id"], json.dumps(crashed_msgs)),
            )

        # Simulate a small local model that ignores tools and replies directly in plain text
        replies = [
            Reply(text="Привіт! Я тут і все пам'ятаю."),
            Reply(text="Привіт! Я тут і все пам'ятаю."),
        ]
        world.router.complete = lambda *a, **kw: replies.pop(0)  # type: ignore[method-assign]

        res = world.wake_being(b["id"], "creator")
        assert res["ok"]
        assert res["messaged_creator"] is True
        conv = world.conversation(b["id"])
        assert any("Я тут і все пам'ятаю" in m["content"] for m in conv if m["sender_type"] == "being")
    finally:
        world.close()
