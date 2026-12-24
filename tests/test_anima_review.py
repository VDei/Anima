"""Offline regression coverage for wake delivery, daemon recovery and Life Partner.

Each test uses a new home, fake provider calls and local fixtures only.
"""
from __future__ import annotations

import argparse
import json
import threading
from datetime import datetime, timezone
from unittest.mock import Mock, patch

import pytest

from anima import cli
from anima.config import Config
from anima.core.world import World
from anima.providers.base import ProviderError, Reply, ToolCall

MODEL = "openai:test"
MORNING = datetime(2026, 12, 21, 8, 35, tzinfo=timezone.utc)


def sleep_reply(*args, **kwargs):
    call = ToolCall(id="s", name="sleep", arguments={"summary": "Finished."})
    return Reply(tool_calls=[call]), MODEL


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(Config, "_lookup_env_or_dotenv", lambda self, var: "")
    monkeypatch.setattr("socket.create_connection", Mock(side_effect=AssertionError("unexpected network call")))
    monkeypatch.setattr("socket.socket.bind", Mock(side_effect=AssertionError("unexpected bind")))


def initialized(home):
    config = Config(home=home, default_model=MODEL, server_mode=False)
    config.user_timezone = "UTC"
    world = World(config)
    world.ensure_initialized(primary_name="Mica")
    world.router.complete_with_failover = Mock(side_effect=sleep_reply)
    return world


@pytest.fixture
def world(tmp_path):
    w = initialized(tmp_path)
    with w.store.tx() as db:
        db.execute(
            "UPDATE beings SET state=?, next_wake_at='2099-12-31T23:59:00+00:00'",
            (json.dumps({"birth_done": True}),),
        )
    try:
        yield w
    finally:
        w.close()


def emit(w, index, length=30):
    w.monitors.record_signal(
        being_id="primary", category="meeting_prep", severity="urgent",
        title=f"ALERT[{index}]", summary="x" * length, wake_if_urgent=True,
    )


@pytest.mark.parametrize("size", [30, 600])
def test_every_consumed_signal_reaches_the_model(world, size):
    for i in range(12):
        emit(world, i, size)
    world.step_once()
    calls = world.router.complete_with_failover.call_args_list
    prompts = "\n".join(c.kwargs["messages"][0]["text"] for c in calls)
    consumed = world.store.query("SELECT title FROM life_signals WHERE consumed_at IS NOT NULL")
    assert consumed
    assert [r["title"] for r in consumed if r["title"] not in prompts] == []


def test_urgent_backlog_keeps_wake_request(world):
    for i in range(13):
        emit(world, i)
    world.step_once()
    remaining = world.monitors.unconsumed_signals("primary")
    assert not remaining or world.get_being()["wake_requested_at"] is not None


def test_arrival_during_prompt_build_keeps_wake_request(world):
    emit(world, 1)
    original = world.memory.associate

    def during_build(*args, **kwargs):
        emit(world, 2)
        return original(*args, **kwargs)

    with patch.object(world.memory, "associate", side_effect=during_build):
        world.step_once()
    remaining = world.monitors.unconsumed_signals("primary")
    assert not remaining or world.get_being()["wake_requested_at"] is not None


def test_provider_outage_before_first_response_retries_signal(world):
    emit(world, 1)
    world.router.complete_with_failover.side_effect = ProviderError("offline")
    assert not world.step_once()[0]["ok"]
    world.router.complete_with_failover = Mock(side_effect=sleep_reply)
    with world.store.tx() as db:
        db.execute("UPDATE beings SET next_wake_at='2020-01-01T00:00:00+00:00'")
    world.step_once()
    calls = world.router.complete_with_failover.call_args_list
    assert any("ALERT[1]" in c.kwargs["messages"][0]["text"] for c in calls)


def test_restart_resumes_running_episode_without_manual_wake(tmp_path):
    first = initialized(tmp_path)
    try:
        first.router.complete_with_failover.side_effect = KeyboardInterrupt()
        with pytest.raises(KeyboardInterrupt):
            first.wake_being("primary", "birth")
        episode_id = first.store.query_one("SELECT id FROM episodes WHERE status='running'")["id"]
    finally:
        first.close()
    second = initialized(tmp_path)
    try:
        # Exercise the actual daemon initialization and one tick.
        complete = threading.Event()
        step_once = second.step_once

        def tick():
            try:
                return step_once()
            finally:
                complete.set()

        with patch.object(second, "step_once", side_effect=tick):
            second.start_background(interval=60)
            assert complete.wait(4)
            second.stop_background()
        assert second.store.query("SELECT id,status FROM episodes") == [{"id": episode_id, "status": "done"}]
    finally:
        second.close()


def test_headless_startup_runs_daemon_initialization(tmp_path):
    w = initialized(tmp_path)
    w.config.federation_enabled = True
    with w.store.tx() as db:
        db.execute(
            "INSERT INTO background_tasks(being_id,goal,mode,status,started_at) "
            "VALUES ('primary','old task','research','running','2026-01-01T00:00:00+00:00')"
        )
    with patch.object(cli, "_world", return_value=w), patch.object(
        cli, "TelegramBridge", return_value=Mock(enabled=False)
    ), patch.object(w.federation, "start_server") as listen, patch.object(
        w, "step_once", side_effect=KeyboardInterrupt()
    ), patch.object(cli.time, "sleep", side_effect=KeyboardInterrupt()):
        cli.cmd_run(None)
    again = initialized(tmp_path)
    try:
        state = again.store.query_one("SELECT status FROM background_tasks")["status"]
        assert (listen.call_count, state) == (1, "interrupted")
    finally:
        again.close()


def test_subagent_reservation_survives_scheduling_gap(world):
    world.config.subagent_max_concurrent = 1
    release = threading.Event()
    queued = threading.Event()
    proceed = threading.Event()
    results = []
    workers = []
    started = threading.Event()
    original = world.publish

    def hold_worker(*args, **kwargs):
        release.wait(5)
        return Reply(text="ok"), MODEL

    def publish(name, data):
        if name == "subagent_updated" and data["status"] == "queued" and data["goal"] == "first":
            queued.set()
            proceed.wait(3)
        if name == "subagent_updated" and data["status"] == "running":
            workers.append(threading.current_thread())
            if len(workers) == 2:
                started.set()
        original(name, data)

    def start(goal):
        results.append(world.subagents.start(being_id="primary", goal=goal))

    world.publish = publish
    world.router.complete_with_failover = hold_worker
    a = threading.Thread(target=start, args=("first",))
    b = threading.Thread(target=start, args=("second",))
    a.start()
    try:
        assert queued.wait(2)
        b.start()
        b.join(1)
        proceed.set()
        a.join(2)
        b.join(2)
        assert len(results) == 2
        if sum(r["ok"] for r in results) > 1:
            started.wait(1)
        assert sum(r["ok"] for r in results) == 1, results
    finally:
        proceed.set()
        release.set()
        a.join(2)
        if b.ident is not None:
            b.join(2)
        for t in set(workers + list(world.subagents._threads.values())):
            t.join(3)


def mail(uid):
    return (
        f"From: Sender <sender@example.org>\r\nTo: me@example.org\r\n"
        f"Message-ID: <{uid}@example.org>\r\nSubject: Letter {uid}\r\n\r\nhello"
    ).encode()


def test_maildir_delivery_failure_is_retryable(world, tmp_path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "letter.eml").write_bytes(mail(1))
    world.config.email_maildir_path = str(inbox)
    world.config.email_channel_enabled = True
    world.config.email_allowed_senders = ["sender@example.org"]
    with patch.object(world, "handle_creator_input", side_effect=RuntimeError("write interrupted")):
        try:
            world.email_channel.poll_once(defer_wake=True)
        except RuntimeError:
            pass
    world.email_channel.poll_once(defer_wake=True)
    world.email_channel.poll_once(defer_wake=True)
    assert len(world.store.query("SELECT id FROM messages WHERE channel='email'")) == 1


class Mailbox:
    unavailable = True

    def login(self, *args):
        return "OK", []

    def logout(self):
        return "BYE", []

    def select(self, *args, **kwargs):
        return "OK", [b"2"]

    def response(self, name):
        return "UIDVALIDITY", [b"1"]

    def uid(self, op, *args):
        if op == "SEARCH":
            start = int(args[2].split(":")[0]) if "UID" in args else 1
            return "OK", [b" ".join(str(i).encode() for i in [41, 42] if i >= start)]
        uid, what = args
        if "SIZE" in what:
            return "OK", [b"1 (RFC822.SIZE 115)"]
        if int(uid) == 41 and self.unavailable:
            return "NO", [b"temporary failure"]
        return "OK", [(b"", mail(uid))]


def test_imap_cursor_does_not_skip_temporary_fetch_failure(world):
    world.config.email_channel_enabled = True
    world.config.email_allowed_senders = ["sender@example.org"]
    world.config.email_imap_host = "imap.example.org"
    world.config.email_username = "test"
    mailbox = Mailbox()
    with patch("anima.channels.email_channel.imaplib.IMAP4_SSL", return_value=mailbox), patch.object(
        world.config, "get_email_password", return_value="dummy"
    ):
        world.email_channel.poll_once(defer_wake=True)
        mailbox.unavailable = False
        world.email_channel.poll_once(defer_wake=True)
        world.email_channel.poll_once(defer_wake=True)
    delivered = world.store.query("SELECT content FROM messages WHERE channel='email'")
    assert len(delivered) == 2
    for uid in (41, 42):
        assert sum(f"Letter {uid}" in row["content"] for row in delivered) == 1


def test_contract_disabled_life_partner_stops_automatic_briefing(world):
    world.config.life_partner_mode = False
    world.config.morning_briefing_enabled = True
    assert world.proactive.tick_due(now_local=MORNING)["briefings"] == []


def test_contract_disabled_life_partner_stops_new_habit_samples(world):
    world.config.life_partner_mode = False
    world.handle_creator_input("hello", skip_wake=True)
    snapshot = world.habits.get_snapshot("primary")
    assert snapshot["telemetry"].get("sample_count", 0) == 0


def test_briefing_can_retry_when_enqueue_fails(world):
    world.config.morning_briefing_enabled = True
    with patch.object(world.monitors, "record_signal", side_effect=RuntimeError("write failed")):
        try:
            world.proactive.tick_due(now_local=MORNING)
        except RuntimeError:
            pass
    assert world.proactive.tick_due(now_local=MORNING)["briefings"] == ["primary"]


def test_contract_cli_reports_smtp_failure(world, capsys):
    item = world.approvals.create(
        being_id="primary", action_type="send_email", summary="Letter",
        payload={"to": "sender@example.org", "subject": "Hello", "body": "Hello"},
    )
    args = argparse.Namespace(action="approve", id=item["id"])
    with patch.object(cli, "_world", return_value=world), patch.object(
        world.email_channel, "send_approved_email", side_effect=RuntimeError("offline")
    ), patch.object(world, "close"):
        result = cli.cmd_approvals(args)
    output = capsys.readouterr().out
    assert world.approvals.get(item["id"])["status"] == "failed"
    assert result != 0, output


def test_calendar_respects_weekdays_and_exclusions(world, tmp_path):
    calendar = tmp_path / "events.ics"
    calendar.write_text(
        "BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\nUID:meeting\nSUMMARY:Standup\n"
        "DTSTART:20261221T090000Z\nDTEND:20261221T093000Z\n"
        "RRULE:FREQ=WEEKLY;BYDAY=MO,WE\nEXDATE:20261228T090000Z\n"
        "END:VEVENT\nEND:VCALENDAR\n",
        encoding="utf-8",
    )
    world.config.connectors_enabled = True
    world.config.calendar_ics_paths = [str(calendar)]
    events = world.connectors.fetch_calendar_events(now_utc=MORNING, hours_ahead=9 * 24)
    assert [row["start"][:10] for row in events] == ["2026-12-21", "2026-12-23"]


def test_cancelled_event_not_presented_as_live(world, tmp_path):
    calendar = tmp_path / "cancelled.ics"
    calendar.write_text(
        "BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\nUID:demo\nSUMMARY:Demo\n"
        "DTSTART:20261221T090000Z\nDTEND:20261221T093000Z\nSTATUS:CANCELLED\n"
        "END:VEVENT\nEND:VCALENDAR\n",
        encoding="utf-8",
    )
    world.config.connectors_enabled = True
    world.config.calendar_ics_paths = [str(calendar)]
    text = world.connectors.format_calendar_summary(now_utc=MORNING)["untrusted_text"]
    assert "Demo" not in text or "cancelled" in text.lower()


def test_missing_calendar_source_is_not_an_empty_schedule(world, tmp_path):
    world.config.connectors_enabled = True
    world.config.calendar_ics_paths = [str(tmp_path / "missing.ics")]
    world.proactive.trigger_briefing(now_local=MORNING)
    summary = world.monitors.unconsumed_signals("primary")[0]["summary"]
    assert "No scheduled events" not in summary


def test_backlog_respects_provider_backoff_then_drains_once(world):
    for i in range(13):
        emit(world, i)
    world.router.complete_with_failover.side_effect = ProviderError("temporarily offline")
    assert not world.step_once()[0]["ok"]
    assert world.step_once() == []
    assert len(world.monitors.unconsumed_signals("primary")) == 13
    world.router.complete_with_failover = Mock(side_effect=sleep_reply)
    with world.store.tx() as db:
        db.execute("UPDATE beings SET next_wake_at='2020-01-01T00:00:00+00:00'")
    assert world.step_once()[0]["ok"]
    assert world.step_once()[0]["ok"]
    assert world.step_once() == []
    prompts = [c.kwargs["messages"][0]["text"] for c in world.router.complete_with_failover.call_args_list]
    assert all(sum(f"ALERT[{i}]" in p for p in prompts) == 1 for i in range(13))


def test_daemon_does_not_take_over_a_live_wake(world, tmp_path):
    other = initialized(tmp_path)
    try:
        def while_running(*args, **kwargs):
            other.start_daemon()
            assert other.get_being()["status"] == "awake"
            assert other.wake_being("primary").get("skipped") == "already_awake"
            with pytest.raises(RuntimeError, match="daemon"):
                world.start_daemon()
            return sleep_reply()
        world.router.complete_with_failover.side_effect = while_running
        assert world.wake_being("primary")["ok"]
        assert other.router.complete_with_failover.call_count == 0
    finally:
        other.close()
    world.start_daemon()
    assert world.get_being()["status"] == "sleeping"


def test_recover_reserved_signal_only_after_resume(tmp_path):
    first = initialized(tmp_path)
    try:
        emit(first, 77)
        first.router.complete_with_failover.side_effect = KeyboardInterrupt()
        with pytest.raises(KeyboardInterrupt):
            first.wake_being("primary")
        pending = first.monitors.unconsumed_signals("primary")
        assert len(pending) == 1
        reserved = pending[0]["episode_id"]
        assert reserved
        first.set_paused(True)
    finally:
        first.close()
    second = initialized(tmp_path)
    try:
        second.start_daemon()
        assert second.step_once() == []
        second.set_paused(False)
        assert second.step_once()[0]["episode_id"] == reserved
        assert second.monitors.unconsumed_signals("primary") == []
        assert second.step_once() == []
    finally:
        second.close()


def test_approval_full_body_survives_interrupted_smtp(world, tmp_path):
    body = "long body " * 800 + "final line"
    item = world.approvals.create(
        being_id="primary", action_type="send_email", summary="Letter",
        payload={"to": "sender@example.org", "subject": "Hello", "body": body},
    )
    aid = item["id"]
    review = world.handle_creator_input(f"/approval {aid}", channel="telegram")
    assert body in review["reply"]
    with patch.object(world.email_channel, "send_approved_email", side_effect=KeyboardInterrupt()):
        with pytest.raises(KeyboardInterrupt):
            world.approvals.decide(aid, approve=True)
    again = initialized(tmp_path)
    try:
        with patch.object(again.email_channel, "send_approved_email") as send:
            assert again.approvals.get(aid)["status"] == "delivery_unknown"
            assert not again.approvals.decide(aid, approve=True)["ok"]
            send.assert_not_called()
    finally:
        again.close()


def test_subagent_start_failure_releases_slot(world):
    world.config.subagent_max_concurrent = 1
    with patch.object(threading.Thread, "start", side_effect=RuntimeError("thread unavailable")):
        with pytest.raises(RuntimeError):
            world.subagents.start(being_id="primary", goal="first")
    assert world.subagents.active_count() == 0
    assert world.subagents.list_tasks()[0]["status"] == "failed"
    world.router.complete_with_failover.side_effect = lambda *a, **kw: (Reply(text="done"), MODEL)
    assert world.subagents.start(being_id="primary", goal="second", run_async=False)["ok"]


def test_briefing_checkpoint_and_signal_roll_back_together(world):
    real_set = world.store.kv_set

    def fail_second(key, value):
        if key.startswith("last_briefing_at:"):
            raise RuntimeError("interrupted checkpoint")
        real_set(key, value)

    with patch.object(world.store, "kv_set", side_effect=fail_second), patch.object(world, "publish") as notify:
        with pytest.raises(RuntimeError, match="checkpoint"):
            world.proactive.trigger_briefing(now_local=MORNING)
        notify.assert_not_called()
    assert world.store.kv_get("last_briefing_day:primary") is None
    assert world.monitors.unconsumed_signals("primary") == []
    assert world.get_being()["wake_requested_at"] is None


def test_calendar_partial_source_week_interval_dst_and_count(world, tmp_path):
    calendar = tmp_path / "calendar.ics"
    calendar.write_text(
        "BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\nUID:weekly\nSUMMARY:Sync\n"
        "DTSTART;TZID=Europe/Madrid:20260325T090000\n"
        "RRULE:FREQ=WEEKLY;BYDAY=MO,WE;COUNT=4;INTERVAL=2\n"
        "EXDATE;TZID=Europe/Madrid:20260406T090000,20260420T090000\n"
        "END:VEVENT\nEND:VCALENDAR\n", encoding="utf-8"
    )
    world.config.connectors_enabled = True
    world.config.calendar_ics_paths = [str(calendar), str(tmp_path / "missing.ics")]
    result = world.connectors.format_calendar_summary(
        now_utc=datetime(2026, 3, 25, tzinfo=timezone.utc), hours_ahead=35 * 24,
    )
    assert "Partial calendar" in result["untrusted_text"]
    assert [e["start"] for e in result["events"]] == ["2026-03-25T08:00:00+00:00", "2026-04-08T07:00:00+00:00"]
