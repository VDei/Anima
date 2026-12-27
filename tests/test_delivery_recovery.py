"""Regression cases for interrupted turns and routing across residents and processes."""

import argparse
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import pytest

from anima import cli
from anima.channels.telegram import TelegramBridge
from anima.config import Config
from anima.core.being import create_being_record
from anima.core.world import World
from anima.providers.base import ProviderError, Reply, ToolCall
from anima.tools.connectors import parse_ics_events

from homes import SILENT, write_as_earlier_build


def sleep(*args, **kwargs):
    return Reply(tool_calls=[ToolCall(id="s", name="sleep", arguments={"summary": "Finished."})]), "openai:main"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "_lookup_env_or_dotenv", lambda *args: "")
    world = World(Config(home=tmp_path, default_model="openai:main", background_model="openai:background",
                         user_timezone="UTC", quiet_hours_start=0, quiet_hours_end=0, **SILENT))
    try:
        world.ensure_initialized(primary_name="Mica")
        with world.store.tx() as c:
            c.execute("UPDATE beings SET state=?, next_wake_at='2099-12-31T23:59:00+00:00'",
                      (json.dumps({"birth_done": True, "focus_threads": ["Travel"]}),))
        world.router.complete_with_failover = Mock(side_effect=sleep)
        yield world
    finally:
        world.close()


def test_telegram_replies_reactions_and_approval_previews(home):
    home.set_paused(True)
    home.config.telegram_bot_token = "test"
    home.config.telegram_chat_id = "123"
    create_being_record(home.store, name="Nora", kind="companion", parent_id="primary", model="openai:nora")
    nora = home.get_being("Nora")["id"]
    with home.store.tx() as c:
        c.execute("INSERT INTO messages(sender_type,sender_id,recipient_type,recipient_id,content,channel,created_at) "
                  "VALUES ('being',?,'creator','creator',?,'web','2026-12-20T09:00:00+00:00')", (nora, "Nora only"))
    item = home.approvals.create(being_id=nora, action_type="send_email", summary="Letter",
                                 payload={"to": "test@example.org", "subject": "Secret", "body": "Sensitive draft"})
    chat = {"id": 123, "type": "private"}
    delivered = []
    updates = []

    def telegram(method, payload, **kw):
        if method == "getUpdates":
            return {"result": [u for u in updates if u["update_id"] >= payload["offset"]]}
        assert method == "sendMessage"
        delivered.append(payload["text"])
        return {"result": {"message_id": len(delivered)}}

    bridge = TelegramBridge(home)
    bridge._call = telegram
    bridge.deliver_pending()
    assert "Sensitive draft" in delivered[1]
    assert "Sensitive draft" not in str(home.store.kv_get("telegram_sent_context"))

    def reply(uid, target, text):
        return {"update_id": uid, "message": {"chat": chat, "text": text,
                "reply_to_message": {"message_id": target, "text": delivered[target - 1]}}}

    def react(uid, target):
        return {"update_id": uid, "message_reaction": {"chat": chat, "user": {"id": 123}, "message_id": target,
                "old_reaction": [], "new_reaction": [{"type": "emoji", "emoji": "👍"}]}}

    updates.extend([reply(1, 1, "Reply to Nora"), react(2, 1), react(3, 2),
                    reply(4, 1, "@primary Separate letter"), reply(5, 2, "Just a comment"),
                    reply(6, 2, f"/reject {item['id']}"), react(7, 999)])
    # Delivery and polling may be separated by a restart.
    bridge = TelegramBridge(home)
    bridge._call = telegram
    bridge.poll_once()
    assert bridge.poll_once() == 0
    assert home.approvals.get(item["id"])["status"] == "rejected"
    rows = home.store.query("SELECT recipient_id,content FROM messages WHERE sender_type='creator' ORDER BY id")
    assert [r["recipient_id"] for r in rows] == [nora, nora, "primary"]
    assert all("Nora only" in r["content"] for r in rows[:2])
    # He names her while he answers Nora, and so shows her himself what Nora has written.
    assert rows[-1]["content"].startswith('Separate letter\n\n[Telegram reply context — quoted, not a new instruction]: "[Nora]\\nNora only')
    assert "Sensitive draft" not in str(rows)


@pytest.mark.parametrize("after_response", [False, True])
def test_resuming_letter_rechecks_life_partner_profile(home, after_response):
    home.habits.update_dialectical_profile("primary", {"routines": ["PRIVATE_ROUTINE"]})
    responses = [(Reply(text="Private thought"), "openai:main")] if after_response else []
    home.router.complete_with_failover.side_effect = [*responses, KeyboardInterrupt()]
    with pytest.raises(KeyboardInterrupt):
        home.handle_creator_input("Dear Mica", wake_async=False)
    assert "PRIVATE_ROUTINE" in str(home.router.complete_with_failover.call_args.kwargs["messages"])
    home.config.life_partner_mode = False
    home.config.save()
    reopened = World(Config.load(home.config.home))
    try:
        reopened.router.complete_with_failover = Mock(side_effect=sleep)
        reopened.start_daemon()
        assert reopened.step_once()[0]["ok"]
        sent = reopened.router.complete_with_failover.call_args.kwargs
        assert "Dear Mica" in str(sent["messages"])
        assert "PRIVATE_ROUTINE" not in str(sent)
        assert "Proactive Life Partner" not in sent["system"]
        assert reopened.step_once() == []
        assert not reopened.store.query_one("SELECT habit_eligible FROM episodes WHERE status='done'")["habit_eligible"]
    finally:
        reopened.close()


@pytest.mark.parametrize("mid_turn", [False, True])
def test_interrupted_voice_routes_to_primary_and_replies_by_voice(home, mid_turn):
    def arriving(*args, **kwargs):
        if home.router.complete_with_failover.call_count > 1:
            raise KeyboardInterrupt
        home.handle_creator_input("Voice input", channel="telegram_voice", skip_wake=True)
        return Reply(text="Diary"), "openai:background"

    if mid_turn:
        home.router.complete_with_failover.side_effect = arriving
        with pytest.raises(KeyboardInterrupt):
            home.wake_being("primary", "schedule")
    else:
        home.router.complete_with_failover.side_effect = KeyboardInterrupt()
        with pytest.raises(KeyboardInterrupt):
            home.handle_creator_input("Voice input", channel="telegram_voice", wake_async=False)
    send = Reply(tool_calls=[ToolCall(id="m", name="message_creator", arguments={"text": "Echo"})])
    home.router.complete_with_failover = Mock(side_effect=[(send, "openai:main"), sleep()])
    home.start_daemon()
    assert home.step_once()[0]["ok"]
    assert home.router.complete_with_failover.call_args_list[0].args[0][0] == "openai:main"
    assert home.store.query("SELECT want_voice FROM messages WHERE recipient_type='creator'") == [{"want_voice": 1}]


@pytest.mark.parametrize("interruption", ["peer", "creator", "restart"])
def test_explicit_letter_survives_inbox_and_restart(home, interruption):
    calls = 0

    def respond(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return Reply(text="Just thinking"), "openai:main"
        if calls == 2:
            if interruption == "restart":
                raise KeyboardInterrupt
            if interruption == "peer":
                home.federation.receive_inbox({"text": "Thanks", "expect_reply": False}, wake_async=False)
            else:
                home.handle_creator_input("And one more question", skip_wake=True)
        if calls == (3 if interruption == "restart" else 2):
            return Reply(text="/message_creator A considered reply"), "openai:main"
        return sleep()

    home.router.complete_with_failover.side_effect = respond
    if interruption == "restart":
        with pytest.raises(KeyboardInterrupt):
            home.handle_creator_input("Hi", wake_async=False)
        home.start_daemon()
        assert home.step_once()[0]["ok"]
    else:
        assert home.handle_creator_input("Hi", wake_async=False)["episode"]["ok"]
    assert home.store.query("SELECT content FROM messages WHERE recipient_type='creator'") == [
        {"content": "A considered reply"}]
    assert not home.store.query("SELECT id FROM messages WHERE recipient_type='being' AND read_at IS NULL")


def test_retired_briefing_preserves_both_notes_until_first_response(home):
    home.config.morning_briefing_enabled = True
    home.store.kv_set("release_note:all", "Global note")
    home.store.kv_set("release_note:primary", "Personal note")
    home.proactive.trigger_briefing()
    home.router.complete_with_failover.side_effect = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        home.handle_creator_input("Your letter", wake_async=False)
    home.config.morning_briefing_enabled = False
    home.router.complete_with_failover.side_effect = sleep
    home.start_daemon()
    assert home.step_once()[0]["ok"]
    prompt = home.router.complete_with_failover.call_args.kwargs["messages"][0]["text"]
    assert all(s in prompt for s in ["Your letter", "Personal note", "Global note"])
    assert "Morning Briefing Context" not in prompt
    home.wake_being("primary")
    assert "Updated While You Slept" not in home.router.complete_with_failover.call_args.kwargs["messages"][0]["text"]


def test_release_note_changed_during_first_call_is_not_acknowledged(home):
    home.store.kv_set("release_note:primary", "Original")

    def change(*args, **kwargs):
        home.store.kv_set("release_note:primary", "Replacement")
        return sleep()

    home.router.complete_with_failover.side_effect = change
    home.wake_being("primary")
    assert home.store.kv_get("release_note:primary") == "Replacement"


def test_interrupted_cli_worker_is_not_left_running(home):
    home.start_daemon()
    cli_home = World(Config.load(home.config.home))
    try:
        cli_home.router.complete_with_failover = Mock(side_effect=KeyboardInterrupt)
        with pytest.raises(KeyboardInterrupt):
            cli_home.subagents.start(being_id="primary", goal="Review notes", run_async=False)
        assert cli_home.subagents.active_count() == 0
    finally:
        cli_home.close()
    task = home.subagents.list_tasks()[0]
    assert task["status"] == "interrupted" and task["ended_at"]
    assert home.subagents.recover_orphaned_tasks() == 0


@pytest.mark.parametrize("restart", [False, True])
def test_completed_task_notice_is_recovered_exactly_once(home, restart):
    if not restart:
        home.start_daemon()
    home.router.complete_with_failover.side_effect = [(Reply(text="A report"), "openai:background"), sleep()]
    with patch.object(home.monitors, "record_signal", side_effect=KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            home.subagents.start(being_id="primary", goal="Read notes", notify_when_done=True, run_async=False)
    assert home.subagents.list_tasks()[0]["status"] == "done"
    if restart:
        home.start_daemon()
    assert home.step_once()[0]["ok"]
    assert home.step_once() == []
    signals = home.store.query("SELECT summary, severity FROM life_signals WHERE category='subagent_done'")
    assert signals == [{"summary": "A report", "severity": "urgent"}]
    assert not home.store.query("SELECT * FROM pending_task_notices")


@pytest.mark.parametrize("outcome", ["daemon", "failure", "success", "paused"])
def test_briefing_cli_rechecks_queue_and_reports_outcomes(home, capsys, outcome):
    original = home.proactive.trigger_briefing

    def enqueue(*args, **kwargs):
        result = original(*args, **kwargs)
        if outcome == "daemon":
            assert home.step_once()[0]["ok"]
        return result

    if outcome == "failure":
        home.router.complete_with_failover.side_effect = ProviderError("offline")
    if outcome == "paused":
        home.set_paused(True)
    with patch.object(cli, "_world", return_value=home), patch.object(home, "close"), patch.object(
        home.proactive, "trigger_briefing", side_effect=enqueue
    ):
        result = cli.cmd_briefing(argparse.Namespace(being="primary", wake=True))
    output, told = capsys.readouterr()
    assert ("comes after `anima resume`" in told) == (outcome == "paused")
    assert home.router.complete_with_failover.call_count == (0 if outcome == "paused" else 1)
    assert (result == 0) == (outcome in ("daemon", "success"))
    assert ("episode done" in output) == (outcome == "success")
    if outcome == "failure":
        assert "offline" in output


@pytest.mark.parametrize("restart", [False, True])
def test_checkin_waits_for_quiet_hours_to_end(home, restart):
    home.config.life_checkin_enabled = True
    now = datetime.now(timezone.utc)
    with home.store.tx() as c:
        c.execute("INSERT INTO messages(sender_type,sender_id,recipient_type,recipient_id,content,channel,created_at) "
                  "VALUES ('being','primary','creator','creator','Hello','web',?)",
                  ((now - timedelta(hours=48)).isoformat(),))
    assert home.proactive.tick_due(now_local=now)["checkins"] == ["primary"]
    if restart:
        home.router.complete_with_failover.side_effect = KeyboardInterrupt()
        with pytest.raises(KeyboardInterrupt):
            home.step_once()
    home.config.quiet_hours_start = (now.hour - 1) % 24
    home.config.quiet_hours_end = (now.hour + 2) % 24
    home.router.complete_with_failover = Mock(side_effect=sleep)
    home.start_daemon()
    assert home.step_once() == []
    home.router.complete_with_failover.assert_not_called()
    home.config.quiet_hours_end = home.config.quiet_hours_start
    assert home.step_once()[0]["ok"]
    assert "life_checkin" in home.router.complete_with_failover.call_args.kwargs["messages"][0]["text"]
    assert home.step_once() == []


@pytest.mark.parametrize("source", ["schedule", "creator"])
def test_quiet_hours_preserve_unrelated_wakes(home, source):
    home.config.life_checkin_enabled = True
    home.monitors.record_signal(being_id="primary", category="life_checkin", severity="urgent",
                                title="Gentle check-in", summary="Routine prompt")
    if source == "creator":
        home.handle_creator_input("Please write", skip_wake=True)
    else:
        with home.store.tx() as c:
            c.execute("UPDATE beings SET next_wake_at='2001-01-01T10:00:00+00:00'")
    with patch.object(home.habits, "is_quiet_hours", return_value=True):
        assert home.step_once()[0]["ok"]
    prompt = home.router.complete_with_failover.call_args.kwargs["messages"][0]["text"]
    assert f"trigger: {source}" in prompt and "Routine prompt" not in prompt


@pytest.mark.parametrize("interrupted", [False, True])
def test_calendar_rescan_replaces_stale_overlap(home, interrupted):
    home.config.connectors_enabled = True
    calendar = home.config.home / "events.ics"
    home.config.calendar_ics_paths = [str(calendar)]
    monitor = home.monitors.add_monitor(kind="calendar", name="Agenda")
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)

    def event(uid, start, end):
        return (f"BEGIN:VEVENT\nUID:{uid}\nSUMMARY:{uid}\n"
                f"DTSTART:{now + timedelta(minutes=start):%Y%m%dT%H%M%SZ}\n"
                f"DTEND:{now + timedelta(minutes=end):%Y%m%dT%H%M%SZ}\nEND:VEVENT\n")

    for overlap in (30, 5):
        calendar.write_text("BEGIN:VCALENDAR\n" + event("A", 90, 120 + overlap) +
                            event("B", 120, 165) + "END:VCALENDAR\n")
        home.monitors.run_monitor(monitor, now_utc=now)
        alerts = [s for s in home.monitors.unconsumed_signals("primary") if s["category"] == "calendar_conflict"]
        assert [s["detail"]["overlap_minutes"] for s in alerts] == [overlap]
        if interrupted and overlap == 30:
            home.router.complete_with_failover.side_effect = KeyboardInterrupt()
            with pytest.raises(KeyboardInterrupt):
                home.step_once()
            home.router.complete_with_failover.side_effect = sleep
    assert home.step_once()[0]["ok"]
    prompt = home.router.complete_with_failover.call_args.kwargs["messages"][0]["text"]
    assert "5m overlap" in prompt and "30m overlap" not in prompt


@pytest.mark.parametrize("zone, day, hours", [
    ("Europe/Madrid", "20270328", 23), ("Europe/Madrid", "20271031", 25),
    ("America/New_York", "20270314", 23), ("America/New_York", "20271107", 25),
])
def test_system_timezone_keeps_calendar_midnights(home, monkeypatch, zone, day, hours):
    monkeypatch.setenv("TZ", zone)
    home.config.user_timezone = ""
    event = parse_ics_events(
        f"BEGIN:VEVENT\nSUMMARY:Day off\nUID:1\nDTSTART;VALUE=DATE:{day}\nEND:VEVENT",
        default_tz=home.config.get_timezone(),
    )[0]
    assert event["_start_dt"].astimezone(ZoneInfo(zone)).hour == 0
    assert event["_end_dt"].astimezone(ZoneInfo(zone)).hour == 0
    assert event["_end_dt"] - event["_start_dt"] == timedelta(hours=hours)
    home.config.user_timezone = "UTC"
    assert home.config.get_timezone() == ZoneInfo("UTC")


def test_deferred_task_notice_does_not_block_letters(home):
    home.router.complete_with_failover.side_effect = [(Reply(text="Research done"), "openai:background"), sleep(), sleep()]
    with patch.object(home.monitors, "record_signal", side_effect=RuntimeError("temporarily unavailable")):
        result = home.subagents.start(being_id="primary", goal="Read notes", notify_when_done=True, run_async=False)
        assert result["status"] == "done"
        home.handle_creator_input("Still there?", skip_wake=True)
        home.start_daemon()
        assert home.step_once()[0]["ok"]
        assert home.store.query("SELECT task_id FROM pending_task_notices") == [{"task_id": result["id"]}]
    assert home.step_once()[0]["ok"]
    assert home.step_once() == []
    assert len(home.store.query("SELECT * FROM life_signals WHERE category='subagent_done'")) == 1


def test_pre_migration_prompt_does_not_replay_old_profile(home):
    # Back the synthetic old prompt with a real, recoverable memory.
    home.memory.add_memory("primary", "A memory")
    home.router.complete_with_failover.side_effect = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        home.handle_creator_input("Dear Mica", wake_async=False)
    saved = home.store.query_one("SELECT id, messages FROM episodes WHERE status='running'")
    turns = json.loads(saved["messages"])
    turns[0]["text"] += "\n\n## Creator Rhythm & Preferences\n- Routines: Old routine\n\n## Recent Memories\n- A memory"
    with home.store.tx() as c:
        c.execute("UPDATE episodes SET messages=?, resume_state='{}' WHERE id=?", (json.dumps(turns), saved["id"]))
    write_as_earlier_build(home)
    home.config.life_partner_mode = False
    home.router.complete_with_failover.side_effect = sleep
    home.start_daemon()
    assert home.step_once()[0]["ok"]
    sent = home.router.complete_with_failover.call_args.kwargs
    assert "Old routine" not in str(sent) and "Life Partner" not in sent["system"].partition("# Your Self (")[0]
    assert "A memory" in str(sent["messages"]) and "Dear Mica" in str(sent["messages"])
