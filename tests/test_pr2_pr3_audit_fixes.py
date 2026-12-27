"""Regression tests for the 13 PR #2/#3 audit fixes and removal of intrusive sleep/identity overrides."""

from __future__ import annotations

import io
import json
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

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
        # Signal stays unconsumed until checkpoint_tool commits the tool result to episodes.messages!
        sig = world.store.query_one("SELECT episode_id, consumed_at FROM life_signals WHERE dedup_key=?", (f"subagent_done:{data['id']}",))
        assert sig is not None
        assert sig["consumed_at"] is None
        assert f"subagent_done:{data['id']}" in ctx.inline_consumed_signals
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


def test_review_recovered_specs_does_not_wipe_newer_cli_outage(tmp_path: Path) -> None:
    cfg = Config(home=tmp_path, default_model="openai:main", fallback_model="anthropic:backup")
    daemon = World(cfg)
    daemon.ensure_initialized(primary_name="Mica")
    try:
        # 1. Daemon answers successfully -> sync clears _recovered_specs cleanly.
        daemon.router.has_answered("openai:main")
        daemon._persist_lost_models()
        assert not daemon.router._recovered_specs

        # 2. A separate CLI process hits an outage later and saves lost_models.
        cli = World(Config(home=tmp_path, default_model="openai:main", fallback_model="anthropic:backup"))
        try:
            way = cli.router._mark_of("openai:main")
            ts = (datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat(timespec="seconds")
            cli.router.lost["openai:main"] = {"since": ts, "last": ts, "said": "HTTP 401 revoked", "way": way}
            cli.close()
        finally:
            try:
                cli.close()
            except Exception:
                pass

        # 3. Daemon's next sync MUST preserve the newer CLI outage instead of wiping it!
        merged = daemon._persist_lost_models()
        assert merged is not None and "openai:main" in merged
        assert "openai:main" in daemon.router.lost
    finally:
        daemon.close()


def test_review_api_media_blocks_inline_html_svg_js_execution(tmp_path: Path) -> None:
    from anima.web.server import create_server

    cfg = Config(home=tmp_path, default_model="openai:main")
    world = World(cfg)
    world.ensure_initialized(primary_name="Mica")
    media_dir = tmp_path / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    (media_dir / "evil.html").write_text("<html><script>alert(1)</script></html>", encoding="utf-8")
    (media_dir / "evil.svg").write_text("<svg onload='alert(1)'></svg>", encoding="utf-8")
    # Valid 1x1 PNG
    png_bytes = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc`\x00\x00"
        b"\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    (media_dir / "ok.png").write_bytes(png_bytes)

    server = create_server(world, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        for bad in ("evil.html", "evil.svg"):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/media/{bad}", timeout=5) as resp:
                assert resp.headers.get("Content-Type") == "application/octet-stream"
                assert "attachment;" in str(resp.headers.get("Content-Disposition") or "")
                assert resp.headers.get("X-Content-Type-Options") == "nosniff"
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/media/ok.png", timeout=5) as resp:
            assert resp.headers.get("Content-Type") == "image/png"
            assert not resp.headers.get("Content-Disposition")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        world.close()


def test_review_github_connector_blocks_repo_path_traversal(tmp_path: Path) -> None:
    from anima.tools.connectors import ConnectorManager

    cfg = Config(home=tmp_path, github_token="ghp_test_token_1234567890")
    mgr = ConnectorManager(cfg)
    for bad in ("../gists", "../user", "./repo", "owner/.."):
        with pytest.raises(ValueError, match="owner/name"):
            mgr.fetch_github("github_repo", repo=bad)


def test_review_sync_background_task_with_same_turn_sleep_consumes_signal_once(tmp_path: Path) -> None:
    cfg = Config(home=tmp_path, default_model="openai:main")
    world = World(cfg)
    world.ensure_initialized(primary_name="Mica")
    try:
        # Subagent completes synchronously inside the same turn where the resident also calls sleep.
        def _fake_complete(*args: Any, **kwargs: Any) -> tuple[Reply, str]:
            # Distinguish parent episode vs subagent call
            if "background subagent" in str(kwargs.get("system") or "").lower():
                return Reply(text="Verified inline result"), "openai:main"
            return (
                Reply(tool_calls=[
                    ToolCall(id="t1", name="background_task", arguments={"action": "start", "goal": "Quick check"}),
                    ToolCall(id="s1", name="sleep", arguments={"summary": "Done"}),
                ]),
                "openai:main",
            )

        world.router.complete_with_failover = MagicMock(side_effect=_fake_complete)
        res = world.wake_being("primary", "manual")
        assert res["ok"] is True
        # Signal MUST be consumed atomically when checkpoint_tool saved the tool result — zero duplicate news!
        assert not world.monitors.unconsumed_signals("primary")
    finally:
        world.close()


def test_review_email_v5_upgrade_keeps_new_cc_mail_and_dedups_upgraded_html_cc(tmp_path: Path) -> None:
    import hashlib
    from anima.channels import email_channel as mail

    maildir = tmp_path / "maildir"
    (maildir / "new").mkdir(parents=True)
    (maildir / "cur").mkdir(parents=True)
    cfg = Config(
        home=tmp_path,
        email_channel_enabled=True,
        email_triage_enabled=True,
        email_maildir_path=str(maildir),
        email_allowed_senders=["creator@example.com"],
        default_model="openai:main",
    )
    world = World(cfg)
    world.ensure_initialized(primary_name="Mica")
    try:
        # 1. Pre-v5 plain email m1 exists in kv before addr_format (v5).
        m1_raw = (
            b"From: creator@example.com\r\n"
            b"To: mica@example.com\r\n"
            b"Subject: Same Thread\r\n"
            b"Message-ID: <upgrade-cc-1@example.com>\r\n"
            b"Date: Sun, 27 Dec 2026 10:00:00 +0000\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
            b"Please confirm.\r\n"
        )
        p1 = mail._parse_mime_bytes(m1_raw)
        for v in ("email_rendered_receipts_v2", "email_rendered_receipts_v3", "email_rendered_receipts_v4"):
            world.store.kv_set(v, True)
        old_plain = (
            p1["message_id"], "creator@example.com", "creator@example.com", True,
            "mica@example.com", p1["date_raw"], "Same Thread", p1["body"].replace("\r\n", "\n"), [], [],
        )
        world.store.kv_set(world.email_channel._seen_key(repr(old_plain)), True)

        # Re-poll m1 on v5 (like Maildir move) -> bumps m1 receipt above v5 boundary without redelivering.
        (maildir / "cur" / "m1.eml").write_bytes(m1_raw)
        r1 = world.email_channel.poll_once()
        assert r1["creator_delivered"] == 0

        # New m2 arrives with SAME Message-ID + body + Cc: boss@example.com -> MUST be delivered!
        m2_raw = m1_raw.replace(b"To: mica@example.com\r\n", b"To: mica@example.com\r\nCc: boss@example.com\r\n")
        (maildir / "new" / "m2.eml").write_bytes(m2_raw)
        r2 = world.email_channel.poll_once()
        assert r2["creator_delivered"] == 1

        # Re-polling m1 again (moved/renamed) MUST NOT redeliver m1!
        (maildir / "cur" / "m1.eml").rename(maildir / "cur" / "m1:2,S.eml")
        r3 = world.email_channel.poll_once()
        assert r3["creator_delivered"] == 0

        # 2. Pre-v5 HTML+Cc email whose link spacing changed in v5 -> MUST NOT redeliver on upgrade!
        html_cc = (
            b"From: creator@example.com\r\n"
            b"To: mica@example.com\r\n"
            b"Cc: team@example.com\r\n"
            b"Subject: HTML Upgrade\r\n"
            b"Message-ID: <upgrade-html-cc@example.com>\r\n"
            b"Date: Sun, 27 Dec 2026 10:05:00 +0000\r\n"
            b"Content-Type: multipart/alternative; boundary=bnd\r\n\r\n"
            b"--bnd\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nSee here.\r\n"
            b"--bnd\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
            b"<p>See <a href=\"https://example.com/doc\">here</a>.</p>\r\n--bnd--\r\n"
        )
        p_html = mail._parse_mime_bytes(html_cc)
        body_lf = p_html["body"].replace("\r\n", "\n")
        # Simulate pre-v5 pages receipt written BEFORE v5 boundary
        with world.store.tx() as c:
            c.execute("DELETE FROM kv WHERE key='email_rendered_receipts_v5'")
        old_pages = (
            p_html["message_id"], "creator@example.com", "creator@example.com", True,
            "mica@example.com", p_html["date_raw"], "HTML Upgrade", repr((body_lf, p_html["pages"])), [], [],
        )
        world.store.kv_set(world.email_channel._seen_key(repr(old_pages)), True)
        (maildir / "cur" / "html_cc.eml").write_bytes(html_cc)
        r4 = world.email_channel.poll_once()
        assert r4["creator_delivered"] == 0
    finally:
        world.close()


def test_review_searxng_single_soft_captcha_allows_empty_while_timeout_still_raises() -> None:
    from anima.tools import web as web_mod

    def _resp(payload: dict[str, Any]) -> Any:
        m = MagicMock()
        m.read.return_value = json.dumps(payload).encode("utf-8")
        m.__enter__.return_value = m
        m.__exit__.return_value = False
        return m

    fake_opener = MagicMock()
    # 1. Single soft CAPTCHA/Suspended engine while other engines returned 0 results -> returns [] cleanly
    fake_opener.open.return_value = _resp({"results": [], "unresponsive_engines": [["google", "CAPTCHA"]]})
    with patch.object(web_mod, "_http_opener", return_value=fake_opener):
        assert web_mod._search_searxng("rare_identifier_xyz", "http://127.0.0.1:8888") == []

    # 2. Timeout even on 1 engine OR multiple unresponsive engines -> STILL raises RuntimeError!
    fake_opener.open.return_value = _resp({"results": [], "unresponsive_engines": [["google", "timeout"]]})
    with patch.object(web_mod, "_http_opener", return_value=fake_opener):
        with pytest.raises(RuntimeError, match="unresponsive"):
            web_mod._search_searxng("rare_identifier_xyz", "http://127.0.0.1:8888")

    fake_opener.open.return_value = _resp({"results": [], "unresponsive_engines": [["google", "CAPTCHA"], ["bing", "Suspended"]]})
    with patch.object(web_mod, "_http_opener", return_value=fake_opener):
        with pytest.raises(RuntimeError, match="unresponsive"):
            web_mod._search_searxng("rare_identifier_xyz", "http://127.0.0.1:8888")


@pytest.mark.parametrize("left,punctuation", [("", "…"), ("", "»"), ("", "。"), ("", "."), ("«", "»"), ("(", ")"), ("“", "”"), ("「", "」"),
                                                ('"', '".'), ("'", "'."), ("„", "“.")])
def test_alternative_with_punctuation_preserves_link_and_omits_struck_text(left, punctuation):
    from email.message import EmailMessage
    from email.policy import SMTP

    mail = EmailMessage(policy=SMTP)
    mail["Subject"] = "Invoice update"
    mail["From"] = "bill@example.com"
    end = "." if left else punctuation
    mail.set_content(f"Перегляньте {left}запрошення{punctuation} Status: overdue{end} Now paid.", cte="quoted-printable")
    mail.add_alternative(f'Перегляньте {left}<a href="https://pay.example.com/1">запрошення</a>{punctuation} '
                         f'Status: <s>overdue</s>{end} Now paid.', subtype="html", cte="quoted-printable")
    parsed = _parse_mime_bytes(mail.as_bytes())
    assert "https://pay.example.com/1" in parsed["linked"]
    assert "overdue" not in parsed["triage_text"].lower()
    assert classify_email_triage(parsed["subject"], parsed["from_raw"], parsed["triage_text"])["severity"] != "urgent"


def test_idle_daemon_does_not_revive_a_failure_cleared_by_cli(tmp_path):
    from contextlib import closing

    spec = "openai:main"
    with closing(World(Config(home=tmp_path, default_model=spec))) as daemon:
        daemon.ensure_initialized(primary_name="Mica")
        daemon.router._note_failure(spec, ProviderError("overloaded", status=503))
        assert spec in daemon._persist_lost_models()
        with closing(World(Config(home=tmp_path, default_model=spec))) as cli:
            cli.router.has_answered(spec)
        assert not daemon.store.kv_get("lost_models")
        assert not daemon._persist_lost_models()
        assert not daemon.router.away()
        daemon.router._note_failure(spec, ProviderError("offline again", status=503))
        assert daemon._persist_lost_models()[spec]["said"] == "offline again"


def test_inline_report_is_seen_once_when_restarting_after_checkpoint(tmp_path):
    from contextlib import closing

    class StopAfterCheckpoint(BaseException):
        pass

    cfg = Config(home=tmp_path, default_model="openai:main")
    report = "The research result was thirty-seven"
    def interrupt(*args, system, messages, **kwargs):
        if "background research subagent" in system:
            return Reply(text=report), "openai:main"
        if messages[-1]["role"] == "tool":
            assert report in messages[-1]["content"]
            raise StopAfterCheckpoint
        call = ToolCall(id="t", name="background_task", arguments={"action": "start", "goal": "Check status"})
        return Reply(tool_calls=[call]), "openai:main"

    with closing(World(cfg)) as world:
        world.ensure_initialized(primary_name="Mica")
        world.router.complete_with_failover = interrupt
        with pytest.raises(StopAfterCheckpoint):
            world.wake_being("primary", "manual")
    with closing(World(cfg)) as restarted:
        prompts = []
        def finish(*args, messages, **kwargs):
            prompts.append(json.dumps(messages))
            return Reply(tool_calls=[ToolCall(id="s", name="sleep", arguments={"summary": "Finished"})]), "openai:main"
        restarted.router.complete_with_failover = finish
        assert restarted.wake_being("primary", "manual")["ok"]
        assert restarted.wake_being("primary", "manual")["ok"]
        assert [p.count(report) for p in prompts] == [1, 0]
        assert len(restarted.store.query("SELECT id FROM background_tasks")) == 1
        assert not restarted.monitors.unconsumed_signals("primary")


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_failure_racing_with_a_cli_recovery_does_not_inherit_the_old_outage(tmp_path, when):
    from contextlib import closing

    spec = "openai:main"
    def home():
        return closing(World(Config(home=tmp_path, default_model=spec, fallback_model="anthropic:backup")))

    with home() as daemon:
        daemon.ensure_initialized(primary_name="Mica")
        daemon.router._note_failure(spec, ProviderError("old failure", status=503))
        daemon.router.lost[spec]["since"] = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        daemon._persist_lost_models()
        with home() as cli:
            if when == "before":
                daemon.router._note_failure(spec, ProviderError("earlier failure", status=503))
            cli.router.has_answered(spec)
        if when == "after":
            daemon.router._note_failure(spec, ProviderError("new outage", status=503))
        daemon._tell_of_lost_models()
        assert bool(daemon.router.away()) == (when == "after")
        assert not daemon.router.away(days=1)
        assert not daemon.store.query("SELECT id FROM life_signals WHERE dedup_key LIKE 'model_away:%'")
