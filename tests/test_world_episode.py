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
    cfg = Config(home=tmp_path, user_timezone="UTC", default_model="unsloth:dspark-Inkling-2-Mini-Q8_0.gguf")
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

        # A small local model opts in to speaking via the text command after the nudge.
        replies = [
            Reply(text="A private thought before I answer."),
            Reply(text="/message_creator Привіт! Я тут і все пам'ятаю."),
        ]
        world.router.complete = lambda *a, **kw: replies.pop(0)  # type: ignore[method-assign]

        res = world.wake_being(b["id"], "creator")
        assert res["ok"]
        assert res["messaged_creator"] is True
        conv = world.conversation(b["id"])
        assert [m["content"] for m in conv if m["sender_type"] == "being"] == ["Привіт! Я тут і все пам'ятаю."]
    finally:
        world.close()


def test_time_sense_and_one_shot_release_note(tmp_path: Path) -> None:
    from datetime import datetime, timedelta, timezone

    cfg = Config(home=tmp_path)
    world = World(cfg)
    try:
        b = world.ensure_initialized()
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=17)).isoformat(timespec="seconds")
        with world.store.tx() as c:
            c.execute(
                "INSERT INTO messages(sender_type, sender_id, recipient_type, recipient_id, content, channel, created_at, read_at) "
                "VALUES ('being', ?, 'creator', 'creator', 'Good night!', 'telegram', ?, ?)",
                (b["id"], old_ts, old_ts),
            )
            c.execute(
                "INSERT INTO episodes(being_id, trigger, status, started_at, ended_at, model, system_prompt, messages, steps, summary) "
                "VALUES (?, 'schedule', 'done', ?, ?, 'unsloth:test', 'sys', '[]', 1, 'Quiet rest.')",
                (b["id"], old_ts, (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat(timespec="seconds")),
            )
            st = json.loads(b["state"]) if isinstance(b["state"], str) else dict(b["state"])
            st["birth_done"] = True
            c.execute("UPDATE beings SET last_wake_at = ?, state = ? WHERE id = ?", (old_ts, json.dumps(st), b["id"]))

        world.store.kv_set("release_note:all", "Added natural time sense on waking.")
        seen_prompts: list[str] = []

        def fake_complete(spec, *, system, messages, tools, temperature=0.8, max_tokens=2048):
            seen_prompts.append(messages[0]["text"])
            return Reply(
                text="Waking up.",
                tool_calls=[ToolCall(id="s1", name="sleep", arguments={"summary": "Done.", "wake_in_hours": 4})],
            )

        world.router.complete = fake_complete  # type: ignore[method-assign]

        # First natural wake sees BOTH time sense AND the one-shot release note
        r1 = world.wake_being(b["id"], "schedule")
        assert r1["ok"]
        assert "Time sense:" in seen_prompts[0]
        assert "17 hours ago" in seen_prompts[0]
        assert "you wrote last" in seen_prompts[0]
        assert "Updated While You Slept" in seen_prompts[0]
        assert "Added natural time sense on waking." in seen_prompts[0]

        # Second wake does NOT repeat the already-seen release note
        r2 = world.wake_being(b["id"], "schedule")
        assert r2["ok"]
        assert "Updated While You Slept" not in seen_prompts[1]
    finally:
        world.close()


def test_wrapup_steps_buffer_on_soft_limit(tmp_path: Path) -> None:
    cfg = Config(home=tmp_path, user_timezone="UTC", max_steps_per_wake=2, wrapup_steps_per_wake=2)  # where no change of the clocks is asked about
    world = World(cfg)
    try:
        b = world.ensure_initialized()
        seen_wrapup = False
        calls = 0

        def fake_complete(spec, *, system, messages, tools, temperature=0.8, max_tokens=2048):
            nonlocal seen_wrapup, calls
            calls += 1
            if any("wrap-up steps left" in str(m.get("text") or "") for m in messages):
                seen_wrapup = True
                return Reply(
                    text="Saving my note and going to sleep.",
                    tool_calls=[
                        ToolCall(id=f"n{calls}", name="write_note", arguments={"title": "Wrap-up", "content": "Saved cleanly."}),
                        ToolCall(id=f"s{calls}", name="sleep", arguments={"summary": "Wrapped up after notice.", "wake_in_hours": 4}),
                    ],
                )
            return Reply(
                text=f"Step {calls}",
                tool_calls=[ToolCall(id=f"r{calls}", name="list_notes", arguments={})],
            )

        world.router.complete = fake_complete  # type: ignore[method-assign]
        res = world.wake_being(b["id"], "schedule")
        assert res["ok"] is True
        assert seen_wrapup is True
        assert res["steps"] == 4  # 2 soft steps, 1 wrap-up step, and 1 more, as her creator would hear nothing of her first day
        assert "Wrapped up after notice" in res["summary"]
    finally:
        world.close()


def test_mid_episode_live_creator_message_injection_and_sleep_safety(tmp_path: Path) -> None:
    cfg = Config(home=tmp_path, max_steps_per_wake=6, wrapup_steps_per_wake=0)
    world = World(cfg)
    try:
        b = world.ensure_initialized()
        seen_live_msg = False
        calls = 0

        def fake_complete(spec, *, system, messages, tools, temperature=0.8, max_tokens=2048):
            nonlocal seen_live_msg, calls
            calls += 1
            if calls == 1:
                # While being is mid-episode executing step 1, creator sends a 2nd voice message!
                world.handle_creator_input(
                    "[Voice message]: До речі, ще перевір другий пункт!",
                    being_id=b["id"],
                    channel="telegram_voice",
                    wake_async=False,  # lock is held, returns skipped=already_awake, leaves message in DB
                )
                return Reply(
                    text="Checking notes first.",
                    tool_calls=[ToolCall(id="t1", name="list_notes", arguments={})],
                )
            if any("До речі, ще перевір другий пункт!" in str(m.get("text") or "") for m in messages):
                seen_live_msg = True
                # While she finishes and calls sleep, a 3rd message arrives — must NOT be lost!
                world.handle_creator_input(
                    "Окреме третє повідомлення після сну",
                    being_id=b["id"],
                    channel="telegram",
                    wake_async=False,
                )
                return Reply(
                    text="Saw your live update!",
                    tool_calls=[
                        ToolCall(id="m2", name="message_creator", arguments={"text": "Побачила обидва повідомлення одразу!"}),
                        ToolCall(id="s2", name="sleep", arguments={"summary": "Handled live update cleanly."}),
                    ],
                )
            return Reply(text="Done", tool_calls=[ToolCall(id="s_end", name="sleep", arguments={"summary": "Done"})])

        world.router.complete = fake_complete  # type: ignore[method-assign]
        world.handle_creator_input("Перше повідомлення", being_id=b["id"], channel="telegram", wake_async=False)

        assert seen_live_msg is True
        # Because message #2 was telegram_voice, being's auto reply got want_voice = 1!
        replies = world.store.query("SELECT content, want_voice FROM messages WHERE sender_type = 'being'")
        assert len(replies) == 1
        assert replies[0]["content"] == "Побачила обидва повідомлення одразу!"
        assert replies[0]["want_voice"] == 1

        # Message #1 and #2 were read; message #3 (arrived while calling sleep) stays unread & wake_requested_at is STILL set!
        unread = world.store.query("SELECT content FROM messages WHERE sender_type = 'creator' AND read_at IS NULL")
        assert [r["content"] for r in unread] == ["Окреме третє повідомлення після сну"]
        being_after = world.get_being(b["id"])
        assert being_after is not None and being_after["wake_requested_at"] is not None
    finally:
        world.close()
