"""Tests for sleep-active monitors (urgent wake vs normal digest), morning briefings, life check-ins, and approvals."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from anima.channels.telegram import TelegramBridge
from anima.config import Config
from anima.core.world import World
from anima.providers.base import Reply, ToolCall
from anima.tools.registry import ToolContext, execute_tool


def test_sleep_monitors_urgent_wake_vs_normal_digest_and_cooldown(tmp_path: Path) -> None:
    state = {"status": 200, "body": "price=100"}

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(state["status"])
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(state["body"].encode("utf-8"))

        def log_message(self, format, *args):
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    world = World(Config(home=tmp_path, default_model="openai:test"))
    world.ensure_initialized(primary_name="Mica")
    # Put Mica to sleep with future next_wake_at
    future = (datetime.now(timezone.utc) + timedelta(hours=6)).isoformat(timespec="seconds")
    with world.store.tx() as c:
        c.execute("UPDATE beings SET status = 'sleeping', next_wake_at = ?, wake_requested_at = NULL WHERE id = 'primary'", (future,))

    try:
        # 1. Add HTTP monitor tracking content changes (normal) + downtime (urgent)
        mon = world.monitors.add_monitor(
            being_id="primary",
            name="shop-watch",
            kind="http",
            config={"url": f"http://127.0.0.1:{port}/", "allow_private": True, "track_change": True, "urgent_on_change": False, "urgent_on_down": True},
            interval_minutes=5,
            cooldown_minutes=60,
        )
        # Baseline check -> 0 alerts, Mica stays asleep
        world.monitors.run_monitor_by_id(mon["id"])
        assert world.store.query_one("SELECT wake_requested_at FROM beings WHERE id = 'primary'")["wake_requested_at"] is None

        # Content changes -> normal signal recorded, Mica STILL NOT woken!
        state["body"] = "price=85"
        r_chg = world.monitors.run_monitor_by_id(mon["id"])
        assert len(r_chg["signals"]) == 1 and r_chg["signals"][0]["severity"] == "normal"
        assert world.store.query_one("SELECT wake_requested_at FROM beings WHERE id = 'primary'")["wake_requested_at"] is None

        # Service goes down (HTTP 503) -> URGENT signal wakes sleeping Mica immediately!
        state["status"] = 503
        r_down = world.monitors.run_monitor_by_id(mon["id"])
        assert len(r_down["signals"]) == 1 and r_down["signals"][0]["severity"] == "urgent"
        assert r_down["signals"][0]["woke_being"] is True
        assert world.store.query_one("SELECT wake_requested_at FROM beings WHERE id = 'primary'")["wake_requested_at"] is not None

        # Repeating same 503 within cooldown is deduplicated (no spam storm!)
        r_dup = world.monitors.run_monitor_by_id(mon["id"])
        assert r_dup["signals"][0]["deduped"] is True

        # System metric monitor works cleanly without shell
        sys_mon = world.monitors.add_monitor(
            being_id="primary",
            name="disk-check",
            kind="system_metric",
            config={"disk_pct_warn": 1.0},  # guaranteed to trigger on any non-empty disk
            interval_minutes=10,
        )
        r_sys = world.monitors.run_monitor_by_id(sys_mon["id"])
        assert r_sys["state"]["disk_pct"] > 0
        assert r_sys["signals"][0]["severity"] == "urgent"

        # step_once wakes Mica with trigger='urgent_signal' and consumes pending signals atomically
        seen_prompts: list[str] = []

        def fake_wake(model_spec: str, system: str, messages: list[dict[str, Any]], **kw: Any) -> Reply:
            seen_prompts.append(messages[0]["text"])
            return Reply(text="", tool_calls=[ToolCall(id="s1", name="sleep", arguments={"summary": "Handled alerts."})])

        world.router.complete = fake_wake  # type: ignore[method-assign]
        res_step = world.step_once()
        assert len(res_step) == 1
        assert "## Pending Life Signals & Monitors" in seen_prompts[0]
        assert "shop-watch" in seen_prompts[0]
        assert world.monitors.unconsumed_signals("primary") == []
    finally:
        srv.shutdown()
        srv.server_close()
        world.close()


def test_morning_briefing_life_checkin_and_quiet_hours(tmp_path: Path) -> None:
    ics_file = tmp_path / "cal.ics"
    ics_file.write_text(
        "BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:m1\nSUMMARY:Morning Standup\n"
        "DTSTART:20261224T093000Z\nDTEND:20261224T100000Z\nEND:VEVENT\nEND:VCALENDAR\n",
        encoding="utf-8",
    )
    cfg = Config(
        home=tmp_path,
        default_model="openai:test",
        connectors_enabled=True,
        calendar_ics_paths=[str(ics_file)],
        morning_briefing_enabled=True,
        morning_briefing_time="08:30",
        life_checkin_enabled=True,
        life_checkin_min_hours=12.0,
        quiet_hours_start=23,
        quiet_hours_end=8,
    )
    world = World(cfg)
    world.ensure_initialized(primary_name="Tess")
    try:
        with world.store.tx() as c:
            c.execute(
                "UPDATE beings SET status = 'sleeping', wake_requested_at = NULL, state = ? WHERE id = 'primary'",
                ('{"mood":"calm","intention":"","focus_threads":["Finish winter trip plan"],"birth_done":true}',),
            )
            old_ts = (datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)).isoformat(timespec="seconds")
            c.execute(
                "INSERT INTO messages(sender_type, sender_id, recipient_type, recipient_id, content, channel, created_at, read_at) "
                "VALUES ('creator', 'creator', 'being', 'primary', 'Planning winter trip', 'telegram', ?, ?)",
                (old_ts, old_ts),
            )

        # At 02:00 local (quiet hours, before 08:30): neither briefing nor check-in fires!
        t_night = datetime(2026, 12, 24, 2, 0, tzinfo=timezone.utc)
        r_night = world.proactive.tick_due(now_local=t_night)
        assert r_night == {"briefings": [], "checkins": []}

        # At 08:45 local: morning briefing fires ONCE with calendar + focus threads!
        t_morning = datetime(2026, 12, 24, 8, 45, tzinfo=timezone.utc)
        r_morn = world.proactive.tick_due(now_local=t_morning)
        assert r_morn["briefings"] == ["primary"]
        sigs = world.monitors.unconsumed_signals("primary")
        assert any(s["category"] == "briefing" and "Morning Standup" in s["summary"] and "Finish winter trip plan" in s["summary"] for s in sigs)

        # Second tick same morning does NOT duplicate briefing
        r_morn2 = world.proactive.tick_due(now_local=datetime(2026, 12, 24, 9, 0, tzinfo=timezone.utc))
        assert r_morn2["briefings"] == []

        # No competing check-in while the morning briefing is still pending.
        afternoon = datetime(2026, 12, 24, 15, 0, tzinfo=timezone.utc)
        assert not world.proactive.tick_due(now_local=afternoon)["checkins"]
        # Simulate delivery at 10:00 on the same clock as the scheduler.
        delivered = t_morning.replace(hour=10, minute=0).isoformat(timespec="seconds")
        with world.store.tx() as c:
            c.execute("UPDATE life_signals SET consumed_at=?, episode_id=1 WHERE category='briefing'", (delivered,))
        assert not world.proactive.tick_due(now_local=afternoon.replace(hour=13))["checkins"]
        # At 15:00 local (outside quiet hours, >12h idle): gentle life check-in fires!
        r_aft = world.proactive.tick_due(now_local=afternoon)
        assert r_aft["checkins"] == ["primary"]
    finally:
        world.close()


def test_human_in_the_loop_approval_queue_and_telegram_alert(tmp_path: Path, monkeypatch) -> None:
    world = World(Config(home=tmp_path, telegram_bot_token="TOK", telegram_chat_id="555"))
    world.ensure_initialized(primary_name="Mica")
    world.set_paused(True)
    sent_emails: list[dict[str, str]] = []
    monkeypatch.setattr(
        world.email_channel,
        "send_approved_email",
        lambda *, to_addr, subject, body, expected_account: (sent_emails.append(
            {"to": to_addr, "subject": subject, "body": body, "account": expected_account}) or {"ok": True, "to": to_addr, "subject": subject}),
    )
    try:
        ctx = ToolContext(
            store=world.store,
            memory=world.memory,
            being_id="primary",
            episode_id=1,
            rooms_dir=world.config.rooms_dir,
            config=world.config,
            approvals=world.approvals,
        )
        out = execute_tool(
            ctx,
            "request_approval",
            {
                "action_type": "send_email",
                "summary": "Send landlord reply about heating check",
                "payload": {"to": "landlord@example.com", "subject": "Heating check", "body": "Confirmed for Friday 10:00."},
            },
        )
        assert "approval #1" in out
        assert sent_emails == []  # NOT sent before creator approval!

        # Telegram bridge alerts creator once for approval #1
        tg = TelegramBridge(world)
        tg_texts: list[str] = []
        monkeypatch.setattr(tg, "send_text", lambda cid, txt: (tg_texts.append(txt) or {"ok": True}))
        tg.deliver_pending()
        tg.deliver_pending()  # second pass must NOT re-alert
        assert len(tg_texts) == 1
        assert "/approve 1" in tg_texts[0]

        # Approve via slash command -> executes email ONCE, second /approve fails safely!
        r_ok = world.handle_creator_input("/approve #1", channel="telegram", wake_async=False)
        assert r_ok["ok"] and "executed" in r_ok["reply"]
        assert len(sent_emails) == 1 and sent_emails[0]["to"] == "landlord@example.com"
        assert sent_emails[0]["account"] == world.email_channel.smtp_identity()["smtp_account"]

        r_dup = world.handle_creator_input("/approve 1", channel="telegram", wake_async=False)
        assert not r_dup["ok"] and "already" in r_dup["reply"]
        assert len(sent_emails) == 1
    finally:
        world.close()
