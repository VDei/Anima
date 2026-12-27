"""Regression tests for the 13 PR #2/#3 audit fixes and removal of intrusive sleep/identity overrides."""

from __future__ import annotations

import io
import json
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from anima.channels.email_channel import _parse_mime_bytes
from anima.config import Config
from anima.core.being import create_being_record
from anima.core.world import World
from anima.providers.base import ProviderError, Reply, ToolCall
from anima.tools.connectors import _meetings, classify_email_triage
from anima.tools.registry import ToolContext, execute_tool
from anima.tools.web import _search_searxng


def test_bug1_calendar_keeps_both_simultaneous_same_title_meetings_when_other_calendar_has_richer_copy() -> None:
    start = "2026-12-28T10:00:00+00:00"
    end = "2026-12-28T11:00:00+00:00"
    events = [
        {"uid": "a1", "title": "Sync", "start": start, "end": end, "location": "Room A", "_source_id": "calA"},
        {"uid": "a2", "title": "Sync", "start": start, "end": end, "location": "Room B", "_source_id": "calA"},
        {
            "uid": "a1",
            "title": "Sync",
            "start": start,
            "end": end,
            "location": "Room A",
            "description": "Detailed agenda for the first sync meeting only",
            "_source_id": "calB",
        },
    ]
    merged = _meetings(events)
    assert len(merged) == 2
    locs = {m.get("location") for m in merged}
    assert locs == {"Room A", "Room B"}
    room_a = next(m for m in merged if m.get("location") == "Room A")
    assert "Detailed agenda" in room_a.get("description", "")


def test_bug2_promote_calendar_alerts_no_duplicate_normal_urgent_and_preserves_location(tmp_path: Path) -> None:
    cal_a = tmp_path / "calA.ics"
    cal_b = tmp_path / "calB.ics"
    cal_a.write_text("BEGIN:VCALENDAR\nEND:VCALENDAR\n", encoding="utf-8")
    cal_b.write_text("BEGIN:VCALENDAR\nEND:VCALENDAR\n", encoding="utf-8")
    cfg = Config(home=tmp_path, user_timezone="UTC", calendar_ics_paths=[str(cal_a), str(cal_b)])
    world = World(cfg)
    world.ensure_initialized()
    try:
        now = datetime(2026, 12, 28, 9, 45, 0, tzinfo=timezone.utc)
        start_s = (now + timedelta(minutes=15)).isoformat(timespec="seconds")
        end_s = (now + timedelta(minutes=75)).isoformat(timespec="seconds")
        owner = world.connectors.calendar_owner_key()
        src_ids = world.connectors.calendar_source_ids()
        assert len(src_ids) == 2
        # Consumed normal reminder from unavailable Calendar A (has location!)
        det_a = {
            "uid": "u1", "title": "Design Review", "start": start_s, "end": end_s,
            "location": "Zoom Room 42", "calendar_sources": [src_ids[0]], "prep_for": owner,
        }
        # Unconsumed normal reminder from Calendar B (sparse, missing location)
        det_b = {
            "uid": "u2", "title": "Design Review", "start": start_s, "end": end_s,
            "location": "", "calendar_sources": [src_ids[1]], "prep_for": owner,
        }
        with world.store.tx() as c:
            c.execute(
                "INSERT INTO life_signals(being_id, category, severity, title, summary, detail, dedup_key, created_at, consumed_at, episode_id) "
                "VALUES ('primary', 'meeting_prep', 'normal', 'Meeting preparation', 'sA', ?, 'cal_prep:normal:a', ?, ?, 1)",
                (json.dumps(det_a), now.isoformat(timespec="seconds"), now.isoformat(timespec="seconds")),
            )
            c.execute(
                "INSERT INTO life_signals(being_id, category, severity, title, summary, detail, dedup_key, created_at) "
                "VALUES ('primary', 'meeting_prep', 'normal', 'Meeting preparation', 'sB', ?, 'cal_prep:normal:b', ?)",
                (json.dumps(det_b), now.isoformat(timespec="seconds")),
            )

        world.monitors._wake_for_known_meetings("primary", now, urgent_minutes=30, hours=2)

        unconsumed = world.store.query(
            "SELECT severity, summary, detail FROM life_signals WHERE being_id='primary' AND consumed_at IS NULL"
        )
        # Exactly ONE unconsumed signal (URGENT, no duplicate NORMAL alongside it) and location preserved!
        assert len(unconsumed) == 1
        assert unconsumed[0]["severity"] == "urgent"
        assert "Zoom Room 42" in unconsumed[0]["summary"]
        assert json.loads(unconsumed[0]["detail"]).get("location") == "Zoom Room 42"
    finally:
        world.close()


def test_bug3_html_links_after_punctuation_preserved_and_crossed_out_overdue_not_urgent() -> None:
    raw = (
        b"From: Billing <bill@example.com>\r\n"
        b"To: user@example.com\r\n"
        b"Subject: Invoice update\r\n"
        b'Content-Type: multipart/alternative; boundary="b"\r\n\r\n'
        b"--b\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
        b"Click here. Status: overdue. Now paid.\r\n"
        b"--b\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
        b'<p>Click <a href="https://pay.example.com/1">here</a>. Status: <s>overdue</s>. Now paid.</p>\r\n'
        b"--b--\r\n"
    )
    parsed = _parse_mime_bytes(raw)
    assert "https://pay.example.com/1" in parsed["linked"]
    assert "overdue" not in parsed["triage_text"].lower()
    triage = classify_email_triage(parsed["subject"], parsed["from_raw"], parsed["triage_text"])
    assert triage["severity"] != "urgent"


def test_bug4_email_dedup_respects_cc_and_reply_to_changes(tmp_path: Path) -> None:
    maildir = tmp_path / "maildir"
    (maildir / "new").mkdir(parents=True)
    (maildir / "cur").mkdir(parents=True)
    cfg = Config(
        home=tmp_path,
        email_channel_enabled=True,
        email_triage_enabled=True,
        email_maildir_path=str(maildir),
        email_allowed_senders=["boss@example.com"],
    )
    world = World(cfg)
    world.ensure_initialized()
    try:
        mail1 = (
            b"Message-ID: <same-id@example.com>\r\n"
            b"From: boss@example.com\r\n"
            b"To: mica@example.com\r\n"
            b"Cc: alice@example.com\r\n"
            b"Reply-To: reply1@example.com\r\n"
            b"Date: Sun, 27 Dec 2026 10:00:00 +0000\r\n"
            b"Subject: Follow up\r\n\r\n"
            b"Please check the doc.\r\n"
        )
        (maildir / "new" / "m1.eml").write_bytes(mail1)
        r1 = world.email_channel.poll_once()
        assert r1["creator_delivered"] == 1

        # Second message with same Message-ID and body, but CHANGED Cc and Reply-To -> must NOT be dropped!
        mail2 = (
            b"Message-ID: <same-id@example.com>\r\n"
            b"From: boss@example.com\r\n"
            b"To: mica@example.com\r\n"
            b"Cc: bob@example.com\r\n"
            b"Reply-To: reply2@example.com\r\n"
            b"Date: Sun, 27 Dec 2026 10:00:00 +0000\r\n"
            b"Subject: Follow up\r\n\r\n"
            b"Please check the doc.\r\n"
        )
        (maildir / "new" / "m2.eml").write_bytes(mail2)
        r2 = world.email_channel.poll_once()
        assert r2["creator_delivered"] == 1
    finally:
        world.close()


def test_bug5_sync_background_task_signal_stays_unconsumed_until_reply_checkpoint(tmp_path: Path) -> None:
    cfg = Config(home=tmp_path)
    world = World(cfg)
    world.ensure_initialized()
    try:
        with world.store.tx() as c:
            ep_id = c.execute(
                "INSERT INTO episodes(being_id, trigger, started_at, status, model, system_prompt) "
                "VALUES ('primary', 'creator', '2026-12-27T10:00:00+00:00', 'running', 'test:m', 'sys')"
            ).lastrowid
        world.router.complete_with_failover = MagicMock(return_value=(Reply(text="Verified summary of research findings."), "test:m"))
        ctx = ToolContext(
            store=world.store,
            memory=world.memory,
            being_id="primary",
            episode_id=int(ep_id),
            rooms_dir=world.config.rooms_dir,
            config=world.config,
            subagents=world.subagents,
            monitors=world.monitors,
        )
        out = execute_tool(ctx, "background_task", {"action": "start", "goal": "Check server status"})
        data = json.loads(out)
        assert data["ok"] is True
        # Signal must be bound to episode_id with consumed_at STILL NULL so a crash before reply preserves it!
        sig = world.store.query_one("SELECT episode_id, consumed_at FROM life_signals WHERE dedup_key=?", (f"subagent_done:{data['id']}",))
        assert sig is not None
        assert sig["episode_id"] == int(ep_id)
        assert sig["consumed_at"] is None
    finally:
        world.close()


def test_bug6_searxng_all_engines_unresponsive_raises_not_verified_empty() -> None:
    payload = json.dumps({
        "results": [],
        "unresponsive_engines": [["google", "timeout"], ["duckduckgo", "timeout"]],
    }).encode("utf-8")

    class _FakeResp:
        def read(self, n: int = -1) -> bytes:
            return payload

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    with patch("anima.tools.web._http_opener") as mock_opener:
        mock_opener.return_value.open.return_value = _FakeResp()
        try:
            _search_searxng("test query", "http://127.0.0.1:8880")
            assert False, "Expected RuntimeError when SearXNG reports unresponsive_engines and 0 results"
        except RuntimeError as exc:
            assert "unresponsive" in str(exc).lower()


def test_bug7_recall_empty_query_marks_lookup_unverified(tmp_path: Path) -> None:
    cfg = Config(home=tmp_path)
    world = World(cfg)
    world.ensure_initialized()
    try:
        ctx = ToolContext(
            store=world.store,
            memory=world.memory,
            being_id="primary",
            episode_id=None,
            rooms_dir=world.config.rooms_dir,
            config=world.config,
        )
        res = execute_tool(ctx, "recall", {"query": "   "})
        assert "non-empty" in res.lower()
        assert ctx.lookup_verified is False

        res2 = execute_tool(ctx, "recall", {"query": "!!!"})
        assert ctx.lookup_verified is False
        assert res2
    finally:
        world.close()


def test_bug8_and_bug9_model_away_single_resident_and_persisted_across_cli_runs(tmp_path: Path) -> None:
    cfg = Config(home=tmp_path, default_model="openai:main", fallback_model="anthropic:backup")
    world = World(cfg)
    world.ensure_initialized()
    try:
        second = create_being_record(
            world.store,
            name="Tess",
            kind="companion",
            parent_id="primary",
            model="openai:main",
            fallback_model="anthropic:backup",
        )["id"]
        # Simulate primary model failing for >24h
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=26)).isoformat(timespec="seconds")
        now_ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        way = world.router._mark_of("openai:main")
        world.router.lost["openai:main"] = {"since": old_ts, "last": now_ts, "said": "HTTP 401 revoked", "way": way}

        # Bug #8: calling _tell_of_lost_models twice must NOT issue duplicate signals to both residents
        world._tell_of_lost_models()
        world._tell_of_lost_models()
        sigs = world.store.query("SELECT being_id FROM life_signals WHERE dedup_key='model_away:openai:main' AND consumed_at IS NULL")
        assert len(sigs) == 1
        assert sigs[0]["being_id"] == "primary"

        # Bug #9: closing World (like CLI exit) persists lost_models so a new CLI World instance remembers it!
        world.close()
        world2 = World(Config(home=tmp_path, default_model="openai:main", fallback_model="anthropic:backup"))
        try:
            assert "openai:main" in world2.router.away(days=1)
        finally:
            world2.close()
    finally:
        try:
            world.close()
        except Exception:
            pass


def test_cleanup_never_strips_self_identity_and_never_nannies_sleep(tmp_path: Path) -> None:
    cfg = Config(home=tmp_path, default_model="openai:main", user_timezone="UTC")
    world = World(cfg)
    world.ensure_initialized(primary_name="Mica")
    try:
        # 1. Pre-existing future alarm + intention: calling sleep with a new intention/time MUST succeed
        # immediately without being deferred or concatenated!
        future = (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat(timespec="seconds")
        with world.store.tx() as c:
            c.execute(
                "UPDATE beings SET state=? WHERE id='primary'",
                (json.dumps({"birth_done": True, "mood": "calm", "intention": "Old task at 18:00", "alarm": future}),),
            )
        calls = 0

        def _reply(*args: Any, **kwargs: Any) -> tuple[Reply, str]:
            nonlocal calls
            calls += 1
            return Reply(tool_calls=[ToolCall(id="s1", name="sleep", arguments={"summary": "Done", "intention": "Read book", "wake_in_hours": 3})]), "openai:main"

        world.router.complete_with_failover = MagicMock(side_effect=_reply)
        res = world.wake_being("primary", "manual")
        assert res["ok"] is True
        assert calls == 1  # No extra nanny turn bouncing sleep()!
        st = json.loads(world.store.query_one("SELECT state FROM beings WHERE id='primary'")["state"])
        assert st["intention"] == "Read book"  # Never glued with "Old task at 18:00"!

        # 2. Refusal (400) MUST NOT strip `# Your Self` out of the system prompt!
        seen_systems: list[str] = []

        def _refuse(*args: Any, **kwargs: Any) -> tuple[Reply, str]:
            seen_systems.append(str(kwargs.get("system") or ""))
            raise ProviderError("HTTP 400 content_policy", retryable=False, status=400)

        world.router.complete_with_failover = MagicMock(side_effect=_refuse)
        res2 = world.wake_being("primary", "manual")
        assert res2["ok"] is False
        assert seen_systems
        assert all("# Your Self (" in s for s in seen_systems)
        assert all("without your own texts about yourself" not in s for s in seen_systems)
    finally:
        world.close()
