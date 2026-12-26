"""Tests for Hermes-style room/skills/ playbooks and built-in dialectical creator habit modeling."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from anima.config import Config
from anima.core.world import World
from anima.memory.dreaming import consolidate_sleep
from anima.providers.base import Reply, ToolCall
from anima.tools.registry import ToolContext, execute_tool
from anima.tools.skills import SkillManager


def test_skill_manager_versioning_relevance_and_symlink_guard(tmp_path: Path) -> None:
    sm = SkillManager(tmp_path / "rooms", "primary")
    saved = sm.save_skill(
        "vps-health",
        name="VPS Health Inspection",
        summary="How to inspect Contabo VPS disk, RAM, and systemd logs safely",
        triggers=["vps", "сервер", "systemd", "диск"],
        tags=["ops"],
        content="1. Check `df -h`\n2. Inspect `journalctl -u anima -n 50`\n",
    )
    assert saved["slug"] == "vps-health"
    assert (tmp_path / "rooms" / "primary" / "skills" / "vps-health.md").exists()

    # Updating preserves prior version under .versions/skills/
    sm.save_skill(
        "vps-health",
        name="VPS Health Inspection v2",
        summary="Inspect Contabo VPS disk, RAM, and logs",
        triggers=["vps", "сервер", "systemd"],
        content="1. Check `df -h`\n2. Check `free -m`\n",
    )
    versions = list((tmp_path / "rooms" / "primary" / ".versions" / "skills").glob("vps-health.*.md"))
    assert len(versions) == 1

    # Add an unrelated cooking skill
    sm.save_skill(
        "pasta-recipe",
        name="Carbonara Recipe",
        summary="Traditional Roman pasta carbonara steps",
        triggers=["pasta", "carbonara", "dinner"],
        content="Boil guanciale and pecorino.",
    )

    # Ukrainian inflected query matches vps-health, NOT pasta-recipe
    hits = sm.find_relevant("Глянь будь ласка чи на сервері вистачає місця на диску")
    assert len(hits) == 1
    assert hits[0]["slug"] == "vps-health"

    # Unrelated query surfaces nothing
    assert sm.find_relevant("What is the weather on Mars tomorrow?") == []

    # Archive preserves file and removes from active list
    sm.archive_skill("pasta-recipe")
    active_slugs = [s["slug"] for s in sm.list_skills()]
    assert "pasta-recipe" not in active_slugs
    all_slugs = [s["slug"] for s in sm.list_skills(include_archived=True)]
    assert "pasta-recipe" in all_slugs

    # Symlink attack inside skills/ is rejected
    outside = tmp_path / "secret.txt"
    outside.write_text("TOP SECRET", encoding="utf-8")
    (tmp_path / "rooms" / "primary" / "skills" / "evil.md").symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        sm.read_skill("evil")


def test_skill_surfaced_on_wake_only_when_relevant(tmp_path: Path) -> None:
    world = World(Config(home=tmp_path, default_model="openai:test", dream_every_episodes=99))
    world.ensure_initialized(primary_name="Mica")
    try:
        ctx = ToolContext(
            store=world.store,
            memory=world.memory,
            being_id="primary",
            episode_id=1,
            rooms_dir=world.config.rooms_dir,
            config=world.config,
        )
        res = execute_tool(
            ctx,
            "skill",
            {
                "action": "save",
                "slug": "invoice-format",
                "name": "Monthly Bill Summary Format",
                "summary": "Standard Ukrainian table format for monthly utility bills",
                "triggers": ["рахунок", "комуналка", "invoice", "bills"],
                "content": "Group bills by electricity, internet, rent.",
            },
        )
        assert "Saved skill `invoice-format`" in res

        prompts: list[str] = []

        def fake_complete(model_spec: str, system: str, messages: list[dict[str, Any]], **kw: Any) -> Reply:
            prompts.append(messages[0]["text"])
            if len(messages) == 1:
                return Reply(text="", tool_calls=[ToolCall(id="c1", name="message_creator", arguments={"text": "Ok!"})])
            return Reply(text="")

        world.router.complete = fake_complete  # type: ignore[method-assign]
        world.handle_creator_input("Привіт, як справи?", wake_async=False)
        assert "## Relevant Playbooks" not in prompts[0]

        world.handle_creator_input("Допоможи підбити рахунок за комуналку", wake_async=False)
        assert "## Relevant Playbooks" in prompts[-1]
        assert "invoice-format" in prompts[-1]
    finally:
        world.close()


def test_habit_tracker_telemetry_and_dream_dialectical_profile(tmp_path: Path) -> None:
    world = World(Config(home=tmp_path, default_model="openai:test", quiet_hours_start=23, quiet_hours_end=8))
    world.ensure_initialized(primary_name="Tess")
    try:
        # Insert 14 creator messages concentrated during daytime local hours (10..21)
        local_tz = datetime.now().astimezone().tzinfo or timezone.utc
        with world.store.tx() as c:
            for i in range(14):
                hour = 10 + (i % 10)
                dt_local = datetime(2026, 12, 20, hour, 15, 0, tzinfo=local_tz).astimezone(timezone.utc)
                ch = "telegram_voice" if i % 2 == 0 else "telegram"
                c.execute(
                    "INSERT INTO messages(sender_type, sender_id, recipient_type, recipient_id, content, channel, created_at, read_at) "
                    "VALUES ('creator', 'creator', 'being', 'primary', 'Short check-in note', ?, ?, ?)",
                    (ch, dt_local.isoformat(timespec="seconds"), dt_local.isoformat(timespec="seconds")),
                )

        tel = world.habits.compute_telemetry("primary")
        assert tel["sample_count"] == 14
        assert tel["style_hint"] == "concise"
        assert tel["voice_ratio"] == 0.5
        assert world.habits.is_quiet_hours("primary", now_local=datetime(2026, 12, 24, 2, 0)) is True
        assert world.habits.is_quiet_hours("primary", now_local=datetime(2026, 12, 24, 14, 0)) is False

        # Insert 1 unconsolidated episode and run DREAM returning creator_profile
        with world.store.tx() as c:
            c.execute(
                "INSERT INTO episodes(being_id, trigger, status, started_at, ended_at, model, system_prompt, messages, steps, summary, mood, intention, consolidated) "
                "VALUES ('primary', 'creator', 'done', '2026-12-23T10:00:00+00:00', '2026-12-23T10:05:00+00:00', 'openai:test', '', '[]', 2, 'Talked about morning coffee and gym.', 'warm', '', 0)"
            )

        def fake_dream(model_spec: str, system: str, messages: list[dict[str, Any]], **kw: Any) -> Reply:
            return Reply(
                text=json.dumps({
                    "insights": ["Creator values concise morning summaries."],
                    "focus_threads": ["Home server upgrades"],
                    "mental_models": [],
                    "creator_profile": {
                        "routines": ["Morning coffee around 09:00", "Gym Mon/Wed/Fri"],
                        "preferences": ["Prefers concise bullet points in Ukrainian"],
                        "life_priorities": ["Building Anima cleanly"],
                        "open_hypotheses": ["Check if Sunday evening briefings are helpful"],
                    },
                })
            )

        world.router.complete = fake_dream  # type: ignore[method-assign]
        being_row = world.store.query_one("SELECT * FROM beings WHERE id = 'primary'")
        assert being_row is not None
        dres = consolidate_sleep(world.store, world.memory, world.router, being_row)
        assert dres["consolidated"] == 1

        hint = world.habits.format_wake_hint("primary")
        assert "Morning coffee around 09:00" in hint
        assert "Building Anima cleanly" in hint
        assert "concise" in hint
    finally:
        world.close()
