"""Regression tests for cross-episode conversation context, image re-inspection, and DREAM capture."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

from anima.config import Config
from anima.core.being import create_being_record
from anima.core.charter import (
    RECENT_CONVERSATION_CHAR_BUDGET,
    RECENT_CONVERSATION_LIMIT,
    build_wake_message,
)
from anima.core.world import World
from anima.memory.dreaming import consolidate_sleep
from anima.providers.base import Reply, ToolCall
from anima.tools.registry import ToolContext, available_tools, execute_tool

# Minimal valid 1x1 PNG (synthetic test fixture).
TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
    "/w8AAwMCAO+X2ZkAAAAASUVORK5CYII="
)
TINY_PNG_BYTES = base64.b64decode(TINY_PNG_B64)


def _make_world(tmp_path: Path) -> World:
    cfg = Config(home=tmp_path, default_model="openai:test-model", dream_every_episodes=99)
    world = World(cfg)
    world.ensure_initialized(primary_name="SyntheticBeing")
    return world


def _write_media_png(home: Path, name: str = "sample.png") -> Path:
    media_dir = home / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    path = media_dir / name
    path.write_bytes(TINY_PNG_BYTES)
    return path


def test_cross_episode_dialogue_continuity_and_no_duplicates(tmp_path: Path) -> None:
    world = _make_world(tmp_path)
    try:
        captured_prompts: list[str] = []

        def fake_ep1(model_spec: str, system: str, messages: list[dict[str, Any]], **kw: Any) -> Reply:
            captured_prompts.append(messages[0]["text"])
            if len(messages) == 1:
                return Reply(
                    text="",
                    tool_calls=[ToolCall(id="c1", name="message_creator", arguments={"text": "First reply about blue lantern."})],
                )
            return Reply(text="")

        world.router.complete = fake_ep1  # type: ignore[method-assign]
        r1 = world.handle_creator_input("Hello from Telegram about the blue lantern.", channel="telegram", wake_async=False)
        assert r1["ok"]

        def fake_ep2(model_spec: str, system: str, messages: list[dict[str, Any]], **kw: Any) -> Reply:
            captured_prompts.append(messages[0]["text"])
            if len(messages) == 1:
                return Reply(
                    text="",
                    tool_calls=[ToolCall(id="c2", name="message_creator", arguments={"text": "Follow-up from web."})],
                )
            return Reply(text="")

        world.router.complete = fake_ep2  # type: ignore[method-assign]
        r2 = world.handle_creator_input("Follow-up from Web UI.", channel="web", wake_async=False)
        assert r2["ok"]

        ep1_prompt = captured_prompts[0]
        assert "## Recent Conversation" not in ep1_prompt

        ep2_prompt = captured_prompts[-1]
        assert "## Recent Conversation" in ep2_prompt
        recent_block = ep2_prompt.split("## Recent Conversation\n", 1)[1].split("\n\n## Unread Messages", 1)[0]
        unread_block = ep2_prompt.split("\n\n## Unread Messages", 1)[1]

        # Both prior turns appear in chronological order inside Recent Conversation.
        idx_creator = recent_block.find("Hello from Telegram about the blue lantern.")
        idx_being = recent_block.find("First reply about blue lantern.")
        assert idx_creator != -1 and idx_being != -1 and idx_creator < idx_being

        # Unread message must NOT be duplicated into Recent Conversation.
        assert "Follow-up from Web UI." not in recent_block
        assert "Follow-up from Web UI." in unread_block
        assert ep2_prompt.count("Follow-up from Web UI.") == 1
    finally:
        world.store.close()


def test_image_not_reattached_automatically_and_viewable_on_demand(tmp_path: Path) -> None:
    world = _make_world(tmp_path)
    try:
        assert "view_message_image" in {t["name"] for t in available_tools(world.config)}
        img_path = _write_media_png(tmp_path, "tg_9001.png")
        atts = [{"kind": "image", "mime_type": "image/png", "path": str(img_path), "filename": "tg_9001.png"}]

        ep1_seen_images: list[int] = []

        def fake_ep1(model_spec: str, system: str, messages: list[dict[str, Any]], **kw: Any) -> Reply:
            if len(messages) == 1:
                ep1_seen_images.append(len(messages[0].get("images") or []))
                return Reply(
                    text="",
                    tool_calls=[
                        ToolCall(
                            id="i1",
                            name="message_creator",
                            arguments={"text": "I see a synthetic 1x1 PNG square attached."},
                        )
                    ],
                )
            return Reply(text="")

        world.router.complete = fake_ep1  # type: ignore[method-assign]
        r1 = world.handle_creator_input("Look at this image", channel="telegram", attachments=atts, wake_async=False)
        assert r1["ok"]
        assert ep1_seen_images == [1]

        img_msg = world.store.query_one(
            "SELECT id FROM messages WHERE sender_type = 'creator' AND content = 'Look at this image' ORDER BY id DESC LIMIT 1"
        )
        assert img_msg is not None
        img_mid = int(img_msg["id"])

        ep2_first_msg_images: list[int] = []
        ep2_reattached_b64: list[str] = []
        ep2_prompt_holder: list[str] = []

        def fake_ep2(model_spec: str, system: str, messages: list[dict[str, Any]], **kw: Any) -> Reply:
            if len(messages) == 1:
                ep2_prompt_holder.append(messages[0]["text"])
                ep2_first_msg_images.append(len(messages[0].get("images") or []))
                return Reply(
                    text="",
                    tool_calls=[ToolCall(id="v1", name="view_message_image", arguments={"message_id": img_mid})],
                )
            if not ep2_reattached_b64 and any(m.get("images") for m in messages[1:]):
                for m in messages[1:]:
                    for im in m.get("images") or []:
                        ep2_reattached_b64.append(im["data_b64"])
                return Reply(
                    text="",
                    tool_calls=[ToolCall(id="m2", name="message_creator", arguments={"text": "I checked the stored image again."})],
                )
            return Reply(text="")

        world.router.complete = fake_ep2  # type: ignore[method-assign]
        r2 = world.handle_creator_input("Can you inspect that image again?", channel="telegram", wake_async=False)
        assert r2["ok"]

        # Images are NOT resent automatically on wake.
        assert ep2_first_msg_images == [0]
        # Recent Conversation includes a pointer hint with message_id.
        assert f"view_message_image(message_id={img_mid})" in ep2_prompt_holder[0]
        assert "tg_9001.png" in ep2_prompt_holder[0]
        # On-demand tool attached the exact image bytes on the next turn.
        assert ep2_reattached_b64 == [TINY_PNG_B64]
    finally:
        world.store.close()


def test_message_creator_preserved_in_summary_and_dream(tmp_path: Path) -> None:
    world = _make_world(tmp_path)
    try:
        long_reply = (
            "Detailed synthetic observation about a geometric sketch with concentric circles, "
            "a dashed outer ring, warm ochre shading along the lower arc, crisp grid ticks "
            "numbered zero through eight across the horizontal axis, and a small compass rose "
            "drawn neatly in the upper-right margin beside thin pencil notes. "
            "Unique tail marker: TAIL-MARKER-42."
        )
        assert len(long_reply) > 280

        def fake_ep(model_spec: str, system: str, messages: list[dict[str, Any]], **kw: Any) -> Reply:
            if len(messages) == 1:
                return Reply(
                    text="",
                    tool_calls=[ToolCall(id="mc1", name="message_creator", arguments={"text": long_reply})],
                )
            return Reply(text="")

        world.router.complete = fake_ep  # type: ignore[method-assign]
        r1 = world.handle_creator_input("Describe the sketch.", channel="telegram", wake_async=False)
        assert r1["ok"]

        ep_row = world.store.query_one("SELECT id, summary FROM episodes ORDER BY id DESC LIMIT 1")
        assert ep_row is not None
        assert ep_row["summary"] != "Quiet waking."
        assert ep_row["summary"].startswith("Detailed synthetic observation about a geometric sketch")

        # Also simulate a legacy episode whose DB summary was "Quiet waking." despite a persisted message_creator row.
        with world.store.tx() as c:
            cur_leg = c.execute(
                "INSERT INTO episodes(being_id, trigger, status, started_at, ended_at, model, system_prompt, messages, steps, summary, mood, intention, consolidated) "
                "VALUES ('primary', 'creator', 'done', '2026-01-01T10:00:00+00:00', '2026-01-01T10:01:00+00:00', 'openai:test-model', '', '[]', 1, 'Quiet waking.', 'calm', '', 0)"
            )
            leg_ep_id = int(cur_leg.lastrowid)
            c.execute(
                "INSERT INTO messages(sender_type, sender_id, recipient_type, recipient_id, content, channel, episode_id, created_at) "
                "VALUES ('being', 'primary', 'creator', 'creator', 'Legacy reply preserved: LEGACY-REPLY-99.', 'web', ?, '2026-01-01T10:00:30+00:00')",
                (leg_ep_id,),
            )

        # Short reply already verbatim in summary should NOT be duplicated as Creator replies.
        short_reply = "Short verbatim reply."
        with world.store.tx() as c:
            cur_sh = c.execute(
                "INSERT INTO episodes(being_id, trigger, status, started_at, ended_at, model, system_prompt, messages, steps, summary, mood, intention, consolidated) "
                "VALUES ('primary', 'creator', 'done', '2026-01-01T10:02:00+00:00', '2026-01-01T10:03:00+00:00', 'openai:test-model', '', '[]', 1, ?, 'calm', '', 0)",
                (short_reply,),
            )
            sh_ep_id = int(cur_sh.lastrowid)
            c.execute(
                "INSERT INTO messages(sender_type, sender_id, recipient_type, recipient_id, content, channel, episode_id, created_at) "
                "VALUES ('being', 'primary', 'creator', 'creator', ?, 'web', ?, '2026-01-01T10:02:30+00:00')",
                (short_reply, sh_ep_id),
            )

        dream_prompts: list[str] = []

        def fake_dream(model_spec: str, system: str, messages: list[dict[str, Any]], **kw: Any) -> Reply:
            dream_prompts.append(messages[0]["text"])
            return Reply(text='{"insights": ["Kept reply content."], "focus_threads": [], "mental_models": []}')

        world.router.complete = fake_dream  # type: ignore[method-assign]
        being_row = world.store.query_one("SELECT * FROM beings WHERE id = 'primary'")
        assert being_row is not None
        dres = consolidate_sleep(world.store, world.memory, world.router, being_row)
        assert dres["consolidated"] == 3
        prompt = dream_prompts[0]
        assert "TAIL-MARKER-42" in prompt
        assert "LEGACY-REPLY-99" in prompt
        assert prompt.count(short_reply) == 1
    finally:
        world.store.close()


def test_recent_conversation_limit_and_budget(tmp_path: Path) -> None:
    world = _make_world(tmp_path)
    try:
        recent = [
            {
                "id": i,
                "sender_type": "creator" if i % 2 == 1 else "being",
                "channel": "telegram",
                "created_at": f"2026-01-01T12:{i:02d}:00+00:00",
                "content": f"TURN-{i:02d} " + ("x" * 600),
                "attachments": "[]",
            }
            for i in range(1, 16)
        ]
        being = world.store.query_one("SELECT * FROM beings WHERE id = 'primary'")
        assert being is not None
        text = build_wake_message(
            being=being,
            trigger="creator",
            unread_messages=[
                {
                    "id": 99,
                    "sender_type": "creator",
                    "sender_id": "creator",
                    "channel": "telegram",
                    "created_at": "2026-01-01T12:30:00+00:00",
                    "content": "Fresh question",
                    "attachments": "[]",
                }
            ],
            pending_relationships=[],
            recent_memories=[],
            associative_memories=[],
            last_episode=None,
            recent_conversation=recent,
        )
        section = text.split("## Recent Conversation\n", 1)[1].split("\n\n## Unread Messages", 1)[0]
        full_section = "\n## Recent Conversation\n" + section
        lines = [ln for ln in section.splitlines() if ln.startswith("- **")]
        assert 1 <= len(lines) <= RECENT_CONVERSATION_LIMIT
        assert len(full_section) <= RECENT_CONVERSATION_CHAR_BUDGET
        # Oldest turns dropped; newest turn retained last (chronological order).
        assert "TURN-01" not in section
        assert "TURN-15" in lines[-1]
    finally:
        world.store.close()


def test_recent_conversation_strict_budget_with_many_attachments(tmp_path: Path) -> None:
    world = _make_world(tmp_path)
    try:
        many_atts = [
            {
                "kind": "image",
                "mime_type": "image/png",
                "path": f"/media/synthetic_very_long_filename_{i:02d}_{'a' * 120}.png",
                "filename": f"synthetic_very_long_filename_{i:02d}_{'a' * 120}.png",
            }
            for i in range(40)
        ]
        recent = [
            {
                "id": 200,
                "sender_type": "creator",
                "channel": "telegram",
                "created_at": "2026-01-01T12:00:00+00:00",
                "content": "Single message with huge attachment list " + ("z" * 400),
                "attachments": json.dumps(many_atts),
            }
        ]
        being = world.store.query_one("SELECT * FROM beings WHERE id = 'primary'")
        assert being is not None
        text = build_wake_message(
            being=being,
            trigger="creator",
            unread_messages=[],
            pending_relationships=[],
            recent_memories=[],
            associative_memories=[],
            last_episode=None,
            recent_conversation=recent,
        )
        section = text.split("## Recent Conversation\n", 1)[1]
        full_section = "\n## Recent Conversation\n" + section
        assert len(full_section) <= RECENT_CONVERSATION_CHAR_BUDGET
        assert "Single message with huge attachment list" in section
        assert "[+40 image attachment(s)]" in section
    finally:
        world.store.close()


def test_failed_and_unconfirmed_message_creator_excluded_from_summary_and_dream(tmp_path: Path) -> None:
    world = _make_world(tmp_path)
    try:
        # 1. Live episode where message_creator fails due to DB error -> the summary must not hold it
        orig_tx = world.store.tx

        class _FailingMessagesConn:
            def __init__(self, conn: Any) -> None:
                self._conn = conn

            def execute(self, sql: str, params: Any = ()) -> Any:
                if "INSERT INTO messages(" in sql:
                    raise RuntimeError("synthetic sqlite failure")
                return self._conn.execute(sql, params)

            def __getattr__(self, name: str) -> Any:
                return getattr(self._conn, name)

        import contextlib

        @contextlib.contextmanager
        def failing_tx():
            with orig_tx() as conn:
                yield _FailingMessagesConn(conn)

        def fake_ep_fail(model_spec: str, system: str, messages: list[dict[str, Any]], **kw: Any) -> Reply:
            if len(messages) == 1:
                world.store.tx = failing_tx  # type: ignore[method-assign]
                return Reply(
                    text="",
                    tool_calls=[ToolCall(id="f1", name="message_creator", arguments={"text": "FAILED-DELIVERY-SHOULD-NOT-APPEAR"})],
                )
            world.store.tx = orig_tx  # type: ignore[method-assign]
            return Reply(text="")

        world.router.complete = fake_ep_fail  # type: ignore[method-assign]
        res = world.handle_creator_input("Trigger failing reply", channel="telegram", wake_async=False)
        world.store.tx = orig_tx  # type: ignore[method-assign]
        assert res["ok"]

        ep_row = world.store.query_one("SELECT id, summary FROM episodes ORDER BY id DESC LIMIT 1")
        assert ep_row is not None
        assert ep_row["summary"].startswith("No answer: ")
        assert "FAILED-DELIVERY-SHOULD-NOT-APPEAR" not in ep_row["summary"]

        # 2. Synthetic episode containing error, missing tool result, spoofed tool_name, and one persisted voice delivery.
        mixed_msgs = [
            {"role": "user", "text": "wake"},
            {
                "role": "assistant",
                "text": "",
                "tool_calls": [
                    {"id": "err1", "name": "message_creator", "arguments": {"text": "ERROR-REPLY-SKIP"}},
                    {"id": "miss1", "name": "message_creator", "arguments": {"text": "INTERRUPTED-REPLY-SKIP"}},
                    {"id": "spoof1", "name": "message_creator", "arguments": {"text": "SPOOFED-TOOL-SKIP"}},
                    {"id": "fake1", "name": "message_creator", "arguments": {"text": "FAKE-LOG-WITHOUT-DB-ROW-SKIP"}},
                    {"id": "okv1", "name": "message_creator", "arguments": {"text": "CONFIRMED-VOICE-KEEP"}},
                ],
            },
            {"role": "tool", "tool_call_id": "err1", "tool_name": "message_creator", "content": "Tool 'message_creator' error: locked"},
            {"role": "tool", "tool_call_id": "spoof1", "tool_name": "read_page", "content": "Delivered to your creator (message #55)."},
            {"role": "tool", "tool_call_id": "fake1", "tool_name": "message_creator", "content": "Delivered to your creator (message #999)."},
            {"role": "tool", "tool_call_id": "okv1", "tool_name": "message_creator", "content": "Delivered to your creator as a voice note (message #56)."},
        ]
        with world.store.tx() as c:
            cur_mix = c.execute(
                "INSERT INTO episodes(being_id, trigger, status, started_at, ended_at, model, system_prompt, messages, steps, summary, mood, intention, consolidated) "
                "VALUES ('primary', 'creator', 'done', '2026-01-01T11:00:00+00:00', '2026-01-01T11:01:00+00:00', 'openai:test-model', '', ?, 1, 'Quiet waking.', 'calm', '', 0)",
                (json.dumps(mixed_msgs, ensure_ascii=False),),
            )
            mix_ep_id = int(cur_mix.lastrowid)
            c.execute(
                "INSERT INTO messages(sender_type, sender_id, recipient_type, recipient_id, content, channel, episode_id, created_at, want_voice) "
                "VALUES ('being', 'primary', 'creator', 'creator', 'CONFIRMED-VOICE-KEEP', 'web', ?, '2026-01-01T11:00:30+00:00', 1)",
                (mix_ep_id,),
            )

        # 3. Live message_creator with room file attachment (caption + empty-caption) and failed file attachment.
        room_dir = tmp_path / "rooms" / "primary"
        room_dir.mkdir(parents=True, exist_ok=True)
        (room_dir / "summary_report.md").write_text("Synthetic report body.", encoding="utf-8")

        def fake_ep_file_ok(model_spec: str, system: str, messages: list[dict[str, Any]], **kw: Any) -> Reply:
            if len(messages) == 1:
                return Reply(
                    text="",
                    tool_calls=[
                        ToolCall(id="fo1", name="message_creator", arguments={"text": "FILE-CAPTION-KEEP", "file_path": "summary_report.md"}),
                    ],
                )
            return Reply(text="")

        world.router.complete = fake_ep_file_ok  # type: ignore[method-assign]
        assert world.handle_creator_input("Send report", channel="telegram", wake_async=False)["ok"]
        ep_file = world.store.query_one("SELECT id, summary FROM episodes ORDER BY id DESC LIMIT 1")
        assert ep_file is not None and ep_file["summary"] == "FILE-CAPTION-KEEP"

        def fake_ep_file_no_caption(model_spec: str, system: str, messages: list[dict[str, Any]], **kw: Any) -> Reply:
            if len(messages) == 1:
                return Reply(
                    text="",
                    tool_calls=[
                        ToolCall(id="fo2", name="message_creator", arguments={"text": "", "file_path": "summary_report.md"}),
                    ],
                )
            return Reply(text="")

        world.router.complete = fake_ep_file_no_caption  # type: ignore[method-assign]
        assert world.handle_creator_input("Send report without caption", channel="telegram", wake_async=False)["ok"]
        ep_file2 = world.store.query_one("SELECT id, summary FROM episodes ORDER BY id DESC LIMIT 1")
        assert ep_file2 is not None and "[Sent file: summary_report.md]" in ep_file2["summary"]

        def fake_ep_file_fail(model_spec: str, system: str, messages: list[dict[str, Any]], **kw: Any) -> Reply:
            if len(messages) == 1:
                return Reply(
                    text="",
                    tool_calls=[
                        ToolCall(id="ff1", name="message_creator", arguments={"text": "FAILED-FILE-SKIP", "file_path": "../missing.md"}),
                    ],
                )
            return Reply(text="")

        world.router.complete = fake_ep_file_fail  # type: ignore[method-assign]
        assert world.handle_creator_input("Send bad file", channel="telegram", wake_async=False)["ok"]
        ep_fail = world.store.query_one("SELECT id, summary FROM episodes ORDER BY id DESC LIMIT 1")
        assert ep_fail is not None and ep_fail["summary"].startswith("No answer: ")

        dream_prompts: list[str] = []

        def fake_dream(model_spec: str, system: str, messages: list[dict[str, Any]], **kw: Any) -> Reply:
            dream_prompts.append(messages[0]["text"])
            return Reply(text='{"insights": ["Only confirmed replies kept."], "focus_threads": [], "mental_models": []}')

        world.router.complete = fake_dream  # type: ignore[method-assign]
        being_row = world.store.query_one("SELECT * FROM beings WHERE id = 'primary'")
        assert being_row is not None
        consolidate_sleep(world.store, world.memory, world.router, being_row)
        prompt = dream_prompts[0]
        assert "FAILED-DELIVERY-SHOULD-NOT-APPEAR" not in prompt
        assert "ERROR-REPLY-SKIP" not in prompt
        assert "INTERRUPTED-REPLY-SKIP" not in prompt
        assert "SPOOFED-TOOL-SKIP" not in prompt
        assert "FAKE-LOG-WITHOUT-DB-ROW-SKIP" not in prompt
        assert "FAILED-FILE-SKIP" not in prompt
        assert "CONFIRMED-VOICE-KEEP" in prompt
        assert "FILE-CAPTION-KEEP" in prompt
        assert "[Sent file: summary_report.md]" in prompt
    finally:
        world.store.close()


def test_being_isolation_for_context_and_images(tmp_path: Path) -> None:
    world = _make_world(tmp_path)
    try:
        beta = create_being_record(world.store, name="Beta", kind="companion", model="openai:test-model")
        img_path = _write_media_png(tmp_path, "alpha_secret.png")
        atts = [{"kind": "image", "mime_type": "image/png", "path": str(img_path), "filename": "alpha_secret.png"}]

        def noop_ep(model_spec: str, system: str, messages: list[dict[str, Any]], **kw: Any) -> Reply:
            if len(messages) == 1:
                return Reply(text="", tool_calls=[ToolCall(id="a1", name="message_creator", arguments={"text": "ALPHA-REPLY-ONLY"})])
            return Reply(text="")

        world.router.complete = noop_ep  # type: ignore[method-assign]
        world.handle_creator_input("ALPHA-SECRET-TEXT", being_id="primary", channel="telegram", attachments=atts, wake_async=False)

        alpha_msg = world.store.query_one("SELECT id FROM messages WHERE content = 'ALPHA-SECRET-TEXT' LIMIT 1")
        assert alpha_msg is not None
        alpha_mid = int(alpha_msg["id"])

        beta_prompts: list[str] = []

        def beta_ep(model_spec: str, system: str, messages: list[dict[str, Any]], **kw: Any) -> Reply:
            if len(messages) == 1:
                beta_prompts.append(messages[0]["text"])
                return Reply(text="", tool_calls=[ToolCall(id="b1", name="message_creator", arguments={"text": "Beta ok."})])
            return Reply(text="")

        world.router.complete = beta_ep  # type: ignore[method-assign]
        world.handle_creator_input("Hello Beta", being_id=beta["id"], channel="web", wake_async=False)

        assert beta_prompts
        assert "ALPHA-SECRET-TEXT" not in beta_prompts[0]
        assert "ALPHA-REPLY-ONLY" not in beta_prompts[0]
        assert "alpha_secret.png" not in beta_prompts[0]

        ctx_beta = ToolContext(
            store=world.store,
            memory=world.memory,
            being_id=beta["id"],
            episode_id=1,
            rooms_dir=world.config.rooms_dir,
            config=world.config,
            pending_images=[],
        )
        res = execute_tool(ctx_beta, "view_message_image", {"message_id": alpha_mid})
        assert "No image attachment found" in res
        assert ctx_beta.pending_images == []
    finally:
        world.store.close()


def test_view_message_image_security_checks(tmp_path: Path) -> None:
    world = _make_world(tmp_path)
    try:
        media_dir = tmp_path / "media"
        media_dir.mkdir(parents=True, exist_ok=True)
        real_png = _write_media_png(tmp_path, "valid.png")

        # 1. Symlink inside media/
        sym_png = media_dir / "sym.png"
        sym_png.symlink_to(real_png)

        # 2. Path outside media/
        outside = tmp_path / "outside.png"
        outside.write_bytes(TINY_PNG_BYTES)

        # 3. Spoofed SVG disguised as PNG
        spoof = media_dir / "spoof.png"
        spoof.write_bytes(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>")

        bad_cases = [
            ("sym", sym_png, "invalid file type"),
            ("outside", outside, "path outside media directory"),
            ("spoof", spoof, "Active/scriptable markup"),
        ]
        ctx = ToolContext(
            store=world.store,
            memory=world.memory,
            being_id="primary",
            episode_id=1,
            rooms_dir=world.config.rooms_dir,
            config=world.config,
            pending_images=[],
        )
        for label, fpath, expected_err in bad_cases:
            atts = json.dumps([{"kind": "image", "mime_type": "image/png", "path": str(fpath), "filename": f"{label}.png"}])
            with world.store.tx() as c:
                cur = c.execute(
                    "INSERT INTO messages(sender_type, sender_id, recipient_type, recipient_id, content, channel, created_at, read_at, attachments) "
                    "VALUES ('creator', 'creator', 'being', 'primary', ?, 'telegram', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', ?)",
                    (label, atts),
                )
                mid = int(cur.lastrowid)
            out = execute_tool(ctx, "view_message_image", {"message_id": mid})
            assert expected_err in out, (label, out)
            assert ctx.pending_images == []

        # Valid message + out-of-range index + invalid message_id
        with world.store.tx() as c:
            cur = c.execute(
                "INSERT INTO messages(sender_type, sender_id, recipient_type, recipient_id, content, channel, created_at, read_at, attachments) "
                "VALUES ('creator', 'creator', 'being', 'primary', 'ok', 'telegram', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', ?)",
                (json.dumps([{"kind": "image", "mime_type": "image/png", "path": str(real_png), "filename": "valid.png"}]),),
            )
            good_mid = int(cur.lastrowid)
        assert "positive integer" in execute_tool(ctx, "view_message_image", {"message_id": 0})
        assert "out of range" in execute_tool(ctx, "view_message_image", {"message_id": good_mid, "index": 3})
        ok_out = execute_tool(ctx, "view_message_image", {"message_id": good_mid})
        assert "Attached image(s)" in ok_out and "untrusted data" in ok_out
        assert len(ctx.pending_images) == 1 and ctx.pending_images[0]["data_b64"] == TINY_PNG_B64
    finally:
        world.store.close()


def test_birth_waking_with_no_history_omits_recent_conversation(tmp_path: Path) -> None:
    world = _make_world(tmp_path)
    try:
        being = world.store.query_one("SELECT * FROM beings WHERE id = 'primary'")
        assert being is not None
        text = build_wake_message(
            being=being,
            trigger="birth",
            unread_messages=[],
            pending_relationships=[],
            recent_memories=[],
            associative_memories=[],
            last_episode=None,
            recent_conversation=[],
        )
        assert "## Recent Conversation" not in text
    finally:
        world.store.close()


def test_outgoing_room_file_image_hint_and_mid_episode_id(tmp_path: Path) -> None:
    from anima.core.episode import _format_mid_episode_inbox

    world = _make_world(tmp_path)
    try:
        room_dir = tmp_path / "rooms" / "primary"
        room_dir.mkdir(parents=True, exist_ok=True)
        (room_dir / "chart.png").write_bytes(TINY_PNG_BYTES)

        def fake_ep1(model_spec: str, system: str, messages: list[dict[str, Any]], **kw: Any) -> Reply:
            if len(messages) == 1:
                return Reply(
                    text="",
                    tool_calls=[
                        ToolCall(
                            id="rf1",
                            name="message_creator",
                            arguments={"text": "Here is the chart.", "file_path": "chart.png"},
                        )
                    ],
                )
            return Reply(text="")

        world.router.complete = fake_ep1  # type: ignore[method-assign]
        assert world.handle_creator_input("Send me the chart", channel="telegram", wake_async=False)["ok"]

        captured: list[str] = []

        def fake_ep2(model_spec: str, system: str, messages: list[dict[str, Any]], **kw: Any) -> Reply:
            captured.append(messages[0]["text"])
            return Reply(text="")

        world.router.complete = fake_ep2  # type: ignore[method-assign]
        assert world.handle_creator_input("Got it, thanks!", channel="telegram", wake_async=False)["ok"]

        assert captured
        prompt = captured[0]
        assert "## Recent Conversation" in prompt
        # Outgoing room_file PNG must NOT emit a broken view_message_image() hint
        assert "view_message_image(" not in prompt
        assert "[sent room image: chart.png" in prompt
        assert "room_file" in prompt

        # Mid-episode incoming message with image includes message #ID just like Unread Messages
        mid_text = _format_mid_episode_inbox([
            {
                "id": 77,
                "sender_type": "creator",
                "sender_id": "creator",
                "channel": "telegram",
                "created_at": "2026-01-01T12:00:00+00:00",
                "content": "Another photo",
                "attachments": json.dumps([{"kind": "image", "mime_type": "image/png", "filename": "pic.png"}]),
            }
        ])
        assert "message #77" in mid_text
    finally:
        world.store.close()
