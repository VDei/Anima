"""Offline regression coverage for wake delivery, daemon recovery and Life Partner.

Each test uses a new home, fake provider calls and local fixtures only.
"""
from __future__ import annotations

import argparse
import json
import threading
import time
from datetime import datetime, timezone
from unittest.mock import Mock, patch

import pytest

from anima import cli
from anima.config import Config
from anima.core.world import World
from anima.providers.base import ProviderError, Reply, ToolCall

from homes import SILENT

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
    config = Config(home=home, default_model=MODEL, server_mode=False, **SILENT)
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
        # Exercise the actual daemon initialization and one heartbeat.
        second.start_background(interval=0.2)
        second._network_from = 0.0  # also on a computer that has just started
        for _ in range(80):
            if second.store.query("SELECT 1 FROM episodes WHERE status='done'"):
                break
            time.sleep(0.05)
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
    world.config.morning_briefing_enabled = True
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
    world.config.morning_briefing_enabled = True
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


@pytest.mark.parametrize("triage", [False, True])
def test_monitor_owner_cannot_redirect_creator_mail(world, tmp_path, triage):
    from email.message import EmailMessage

    from anima.core.being import create_being_record

    child = create_being_record(world.store, name="Nora", kind="companion", model=MODEL, parent_id="primary")
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    message = EmailMessage()
    message["From"] = "sender@example.org"
    message["Subject"] = "Minutes"
    message.set_content("See attachment.")
    message.add_attachment("Private notes", filename="minutes.txt")
    (inbox / "notes.eml").write_bytes(message.as_bytes())
    world.config.email_channel_enabled = True
    world.config.email_maildir_path = str(inbox)
    world.config.email_allowed_senders = ["sender@example.org"]
    world.config.email_triage_enabled = triage
    world.monitors.add_monitor(being_id=child["id"], kind="email_triage", name="Bills")
    world.monitors.tick_due()
    world.email_channel.tick_due()
    assert world.store.query("SELECT recipient_id FROM messages WHERE channel='email'") == [{"recipient_id": "primary"}]
    assert list((world.config.rooms_dir / "primary" / "inbox").glob("*minutes.txt"))
    assert not list((world.config.rooms_dir / child["id"] / "inbox").glob("*minutes.txt"))


@pytest.mark.parametrize("multipart", [False, True])
def test_legacy_mime_charset_allows_next_imap_uid(world, multipart):
    class LegacyMailbox(Mailbox):
        unavailable = False

        def uid(self, op, *args):
            if op != "FETCH" or args != ("41", "(BODY.PEEK[])"):
                return super().uid(op, *args)
            body = b"Content-Type: text/plain; charset=unknown-8bit\r\n\r\nlegacy"
            if multipart:
                body = b"Content-Type: multipart/mixed; boundary=X\r\n\r\n--X\r\n" + body + b"\r\n--X--\r\n"
            return "OK", [(b"", mail(41).replace(b"\r\nhello", body))]

    world.config.email_channel_enabled = True
    world.config.email_allowed_senders = ["sender@example.org"]
    world.config.email_imap_host = "imap.example.org"
    world.config.email_username = "test"
    with patch("anima.channels.email_channel.imaplib.IMAP4_SSL", return_value=LegacyMailbox()), patch.object(
        world.config, "get_email_password", return_value="dummy"
    ):
        assert world.email_channel.poll_once(defer_wake=True)["creator_delivered"] == 2
        assert world.email_channel.poll_once(defer_wake=True)["creator_delivered"] == 0
    assert "legacy" in world.store.query_one("SELECT content FROM messages ORDER BY id")["content"]
    cursor = world.store.query_one("SELECT value FROM kv WHERE key LIKE 'email_imap_cursor:%'")
    assert json.loads(cursor["value"])["last_uid"] == 42


def test_failed_first_turn_requeues_only_the_reserved_inbox_after_restart(world):
    world.config.federation_cooldown_seconds = 0
    assert world.federation.receive_inbox({"text": "old peer note", "expect_reply": True}, wake_async=False)["ok"]
    assert world.step_once()[0]["ok"]
    assert world.federation.receive_inbox({"text": "new peer note", "expect_reply": True}, wake_async=False)["ok"]
    world.router.complete_with_failover.side_effect = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        world.step_once()
    world.start_daemon()
    world.router.complete_with_failover.side_effect = ProviderError("unavailable")
    assert not world.step_once()[0]["ok"]
    assert world.step_once() == []
    unread = world.store.query("SELECT content FROM messages WHERE read_at IS NULL")
    assert len(unread) == 1 and "new peer note" in unread[0]["content"]
    with world.store.tx() as c:
        c.execute("UPDATE beings SET next_wake_at='2020-01-01T00:00:00+00:00'")
    world.router.complete_with_failover.side_effect = sleep_reply
    assert world.step_once()[0]["ok"]
    prompt = world.router.complete_with_failover.call_args.kwargs["messages"][0]["text"]
    assert "trigger: peer" in prompt and "new peer note" in prompt and "old peer note" not in prompt
    assert not world.store.query("SELECT id FROM messages WHERE read_at IS NULL")
    assert world.step_once() == []


def test_cli_say_completes_background_tool_before_exit(tmp_path):
    w = initialized(tmp_path)

    def model(*args, system, messages, **kwargs):
        if "read-only background research subagent" in system:
            return Reply(text="Research completed"), MODEL
        if len(messages) == 1:
            call = ToolCall(id="bg", name="background_task", arguments={"action": "start", "goal": "Check notes"})
            return Reply(tool_calls=[call]), MODEL
        assert "Research completed" in str(messages)
        return sleep_reply()

    w.router.complete_with_failover.side_effect = model
    with patch.object(cli, "_world", return_value=w):
        assert cli.cmd_say(argparse.Namespace(to="primary", message=["Check notes"])) == 0
    reopened = initialized(tmp_path)
    try:
        assert reopened.subagents.list_tasks()[0]["status"] == "done"
    finally:
        reopened.close()


def test_daemon_preserves_live_task_from_another_world(world, tmp_path):
    other = initialized(tmp_path)
    started, release = threading.Event(), threading.Event()

    def model(*args, **kwargs):
        started.set()
        release.wait(5)
        return Reply(text="Finished research"), MODEL

    world.router.complete_with_failover.side_effect = model
    try:
        tid = world.subagents.start(being_id="primary", goal="Review notes")["id"]
        assert started.wait(2)
        worker = world.subagents._threads[tid]
        other.start_daemon()
        assert other.subagents.get_task(tid)["status"] == "running"
        release.set()
        worker.join(3)
        assert other.subagents.get_task(tid)["status"] == "done"
        assert other.monitors.unconsumed_signals("primary")[0]["category"] == "subagent_done"
    finally:
        release.set()
        other.close()


@pytest.mark.parametrize("limit,second_ok", [(1, False), (2, True)])
def test_outbound_reservations_across_worlds(world, tmp_path, limit, second_ok):
    other = initialized(tmp_path)
    started, release = threading.Event(), threading.Event()
    sent, results = [], []

    def transport(*args, payload, **kwargs):
        sent.append(payload["turn"])
        if payload["text"] == "first":
            started.set()
            release.wait(5)
        return {"ok": True}

    def send(home, text):
        return home.federation.send_to_peer(from_being_id="primary", peer_name="tess", text=text, thread_id="one")

    world.federation.add_peer(name="tess", url="http://127.0.0.1:8421")
    for home in (world, other):
        home.config.federation_enabled = True
        home.config.federation_token = "test"
        home.config.federation_cooldown_seconds = 0
        home.config.federation_max_per_hour = limit
        home.federation._signed_request = transport
    worker = threading.Thread(target=lambda: results.append(send(world, "first")))
    worker.start()
    try:
        assert started.wait(2)
        second = send(other, "second")
        assert second["ok"] is second_ok
        assert sent == ([1, 2] if second_ok else [1])
        if second_ok:
            assert second["turn"] == 2
    finally:
        release.set()
        worker.join(3)
        other.close()
    assert results[0]["turn"] == 1
    assert len(world.store.kv_get("fed_rl:out:tess")) == limit


def calendar_fixture(world, tmp_path, *events):
    path = tmp_path / "calendar.ics"
    entries = "".join(f"BEGIN:VEVENT\n{data}\nEND:VEVENT\n" for data in events)
    path.write_text(f"BEGIN:VCALENDAR\nVERSION:2.0\n{entries}END:VCALENDAR\n", encoding="utf-8")
    world.config.connectors_enabled = True
    world.config.calendar_ics_paths = [str(path)]


def test_explicit_date_time_keeps_prep_and_date_is_all_day(world, tmp_path):
    calendar_fixture(
        world, tmp_path,
        "UID:timed\nDTSTART;VALUE=DATE-TIME:20261221T090500Z\nDTEND;VALUE=DATE-TIME:20261221T093000Z",
        "UID:day\nDTSTART;VALUE=DATE:20261221\nDTEND;VALUE=DATE:20261222",
    )
    summary = world.connectors.format_calendar_summary(now_utc=MORNING)
    assert [ev["all_day"] for ev in summary["events"]] == [True, False]
    assert [ev["minutes_until"] for ev in summary["meeting_prep"]] == [30]


@pytest.mark.parametrize("exception,starts", [
    ("STATUS:CANCELLED", []),
    ("DTSTART:20261221T100000Z\nDTEND:20261221T103000Z", ["10:00"]),
    ("DTSTART:20261225T100000Z\nDTEND:20261225T103000Z", []),
])
def test_recurrence_exception_replaces_only_original_slot(world, tmp_path, exception, starts):
    calendar_fixture(
        world, tmp_path,
        "UID:sync\nRECURRENCE-ID:20261221T090000Z\n" + exception,
        "UID:sync\nDTSTART:20261220T090000Z\nDTEND:20261220T093000Z\nRRULE:FREQ=DAILY;COUNT=3",
    )
    events = world.connectors.fetch_calendar_events(now_utc=MORNING, hours_ahead=26)
    assert [e["start"][11:16] for e in events] == starts + ["09:00"]
    assert events[-1]["start"].startswith("2026-12-22")


@pytest.mark.parametrize("end,urgent", [("081500", False), ("083500", False), ("084500", True)])
def test_calendar_only_wakes_for_live_or_future_overlap(world, tmp_path, end, urgent):
    calendar_fixture(
        world, tmp_path,
        "UID:first\nDTSTART:20261221T074500Z\nDTEND:20261221T090000Z",
        f"UID:second\nDTSTART:20261221T080000Z\nDTEND:20261221T{end}Z",
    )
    world.monitors.add_monitor(kind="calendar", name="Agenda")
    world.monitors.tick_due(now_utc=MORNING)
    assert bool(world.get_being()["wake_requested_at"]) is urgent
    assert bool(world.connectors.format_calendar_summary(now_utc=MORNING)["conflicts"]) is urgent


def test_telegram_notifies_all_pending_approvals_once_in_fifo_order(world):
    from anima.channels.telegram import TelegramBridge

    world.config.telegram_bot_token = "test"
    world.config.telegram_chat_id = "1"
    for i in range(6):
        world.approvals.create(being_id="primary", action_type="external_action", summary=f"Request {i}")
    bridge = TelegramBridge(world)
    bridge.send_text = Mock()
    for _ in range(3):
        bridge.deliver_pending()
    assert bridge.send_text.call_count == 6
    for i, call in enumerate(bridge.send_text.call_args_list):
        assert f"Request {i}" in call.args[1]


def test_opted_out_letters_remain_in_history_but_never_become_habit_samples(world, tmp_path):
    world.handle_creator_input("before", skip_wake=True)
    world.config.life_partner_mode = False
    world.handle_creator_input("private", channel="telegram_voice", skip_wake=True)
    world.config.life_partner_mode = True
    world.handle_creator_input("after", skip_wake=True)
    reopened = initialized(tmp_path)
    try:
        tel = reopened.habits.compute_telemetry("primary")
        assert tel["sample_count"] == 2 and tel["voice_ratio"] == 0
        assert any(letter["content"] == "private" for letter in reopened.conversation("primary"))
        assert reopened.step_once()[0]["ok"]
        assert "private" in reopened.router.complete_with_failover.call_args.kwargs["messages"][0]["text"]
        dream = {"insights": ["A memory I want to keep."], "creator_profile": {"routines": ["private"]}}
        reopened.router.complete_with_failover.return_value = (Reply(text=json.dumps(dream)), MODEL)
        reopened.router.complete_with_failover.side_effect = None
        assert reopened.dream_being("primary")["consolidated"] == 1
        assert "creator_profile" not in reopened.router.complete_with_failover.call_args.kwargs["system"]
        assert not reopened.habits.get_snapshot("primary")["profile"].get("routines")
        assert reopened.store.query_one("SELECT id FROM memories WHERE kind='dream'")
    finally:
        reopened.close()


def queue_automatic_prompts(world):
    world.config.morning_briefing_enabled = world.config.life_checkin_enabled = True
    # This wake must still be due when the crash is injected.
    assert world.proactive.trigger_briefing()["signal"]["created"]
    world.monitors.record_signal(
        being_id="primary", category="life_checkin", severity="urgent",
        title="Automatic check-in", summary="Diary prompt", dedup_key="life_checkin",
    )


def test_disabling_life_partner_retires_queued_prompts_without_changing_sleep(world):
    scheduled = world.get_being()["next_wake_at"]
    queue_automatic_prompts(world)
    assert world.get_being()["wake_requested_at"]
    world.config.life_partner_mode = False
    assert world.step_once() == []
    assert world.get_being()["next_wake_at"] == scheduled
    world.router.complete_with_failover.assert_not_called()
    world.config.life_partner_mode = True
    assert not world.monitors.unconsumed_signals("primary")
    world.config.morning_briefing_enabled = False  # between 08:30 and 11:00 UTC a new one is due
    assert world.step_once() == []


@pytest.mark.parametrize("source", ["creator", "monitor", "manual", "schedule"])
def test_disabling_prompts_preserves_independent_wakes(world, source):
    queue_automatic_prompts(world)
    world.config.life_partner_mode = False
    if source == "creator":
        world.handle_creator_input("Real letter", skip_wake=True)
        expected = "Real letter"
    elif source == "monitor":
        emit(world, 7)
        expected = "ALERT[7]"
    elif source == "manual":
        world.proactive.trigger_briefing(now_local=MORNING, manual=True)
        expected = "Morning Briefing Context"
    else:
        with world.store.tx() as c:
            c.execute("UPDATE beings SET next_wake_at='2020-01-01T00:00:00+00:00'")
        expected = "trigger: schedule"
    assert world.step_once()[0]["ok"]
    prompt = world.router.complete_with_failover.call_args.kwargs["messages"][0]["text"]
    assert expected in prompt
    assert "Automatic check-in" not in prompt
    assert prompt.count("Morning Briefing Context") == int(source == "manual")


def test_inbox_backlog_does_not_bypass_provider_backoff(world):
    for i in range(21):
        world.handle_creator_input(f"Mail {i}", skip_wake=True)
    world.router.complete_with_failover.side_effect = ProviderError("unavailable")
    assert not world.step_once()[0]["ok"]
    assert world.step_once() == []
    assert len(world.store.query("SELECT id FROM messages WHERE read_at IS NULL")) == 21
    assert world.router.complete_with_failover.call_count == 1
    world.router.complete_with_failover.side_effect = sleep_reply
    with world.store.tx() as c:
        c.execute("UPDATE beings SET next_wake_at='2020-01-01T00:00:00+00:00'")
    assert world.step_once()[0]["ok"]
    assert world.step_once()[0]["ok"]
    assert not world.store.query("SELECT id FROM messages WHERE read_at IS NULL")


@pytest.mark.parametrize("with_tool", [False, True])
def test_failure_keeps_the_conversation_then_requeues_mid_episode_letter_only(world, with_tool):
    world.config.federation_cooldown_seconds = 0

    def model(*args, messages, **kwargs):
        if len(messages) == 1 and "Connection check" not in messages[0]["text"]:
            world.federation.receive_inbox({"text": "later note", "expect_reply": True}, wake_async=False)
            calls = [ToolCall(id="t", name="list_notes", arguments={})] if with_tool else []
            return Reply(text="Working", tool_calls=calls), MODEL
        if "Connection check" in messages[0]["text"]:
            return Reply(text="OK"), MODEL
        assert "prior note" in messages[0]["text"]
        raise ProviderError("prompt is too long", status=400)  # also without the later note

    world.router.complete_with_failover.side_effect = model
    world.federation.receive_inbox({"text": "prior note", "expect_reply": True}, wake_async=False)
    assert not world.step_once()[0]["ok"]
    assert not world.store.query("SELECT id FROM messages WHERE read_at IS NULL")  # both wait in the open conversation
    assert world.step_once() == []
    with world.store.tx() as c:
        c.execute("UPDATE beings SET next_wake_at='2020-01-01T00:00:00+00:00'")
    assert not world.step_once()[0]["ok"]  # it cannot go on, so it ends here
    unread = world.store.query("SELECT content FROM messages WHERE read_at IS NULL")
    assert len(unread) == 1 and "later note" in unread[0]["content"]
    assert world.step_once() == []
    world.router.complete_with_failover.side_effect = sleep_reply
    with world.store.tx() as c:
        c.execute("UPDATE beings SET next_wake_at='2020-01-01T00:00:00+00:00'")
    assert world.step_once()[0]["ok"]
    prompt = world.router.complete_with_failover.call_args.kwargs["messages"][0]["text"]
    assert "later note" in prompt and "prior note" not in prompt


@pytest.mark.parametrize("with_letter", [False, True])
def test_disable_after_crash_before_automatic_first_turn(world, with_letter):
    if with_letter:
        world.handle_creator_input("Important update", skip_wake=True)
    queue_automatic_prompts(world)
    world.router.complete_with_failover.side_effect = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        world.step_once()
    world.config.life_partner_mode = False
    world.router.complete_with_failover = Mock(side_effect=sleep_reply)
    world.start_daemon()
    if with_letter:
        assert world.step_once()[0]["ok"]
        prompt = world.router.complete_with_failover.call_args.kwargs["messages"][0]["text"]
        assert "Important update" in prompt
        assert "Morning Briefing Context" not in prompt and "Automatic check-in" not in prompt
    else:
        assert world.step_once() == []
        world.router.complete_with_failover.assert_not_called()
    assert not world.monitors.unconsumed_signals("primary")
    assert not world.store.query("SELECT id FROM episodes WHERE status='running'")


def test_disabling_automated_prompts_during_prompt_build(world):
    queue_automatic_prompts(world)

    def toggle(*args, **kwargs):
        world.config.life_partner_mode = False
        world.monitors.dismiss_disabled_prompts()
        return []

    with patch.object(world.memory, "associate", side_effect=toggle):
        world.step_once()
    world.router.complete_with_failover.assert_not_called()
    assert world.step_once() == []


def test_fyi_stays_quiet_until_a_natural_wake_when_prompts_are_disabled(world):
    world.federation.receive_inbox({"text": "Read later", "expect_reply": False}, wake_async=False)
    queue_automatic_prompts(world)
    world.config.life_partner_mode = False
    assert world.step_once() == []
    with world.store.tx() as c:
        c.execute("UPDATE beings SET next_wake_at='2020-01-01T00:00:00+00:00'")
    assert world.step_once()[0]["ok"]
    prompt = world.router.complete_with_failover.call_args.kwargs["messages"][0]["text"]
    assert "trigger: schedule" in prompt and "Read later" in prompt


@pytest.mark.parametrize("failed", [1, 5])
def test_telegram_skips_failed_notification_and_retries_only_unsent(world, failed):
    from anima.channels.telegram import TelegramBridge

    world.config.telegram_bot_token = "test"
    world.config.telegram_chat_id = "1"
    for i in range(6):
        world.approvals.create(being_id="primary", action_type="external_action", summary=f"Request {i}")
    bridge = TelegramBridge(world)

    def notify(chat, text):
        if any(f"Request {i}" in text for i in range(failed)):
            raise TimeoutError()

    bridge.send_text = Mock(side_effect=notify)
    bridge.deliver_pending()
    bridge.deliver_pending()
    assert all(world.store.kv_get(f"tg_approval_notified:{i}") for i in range(failed + 1, 7))
    assert not world.store.kv_get("tg_approval_notified:1")
    bridge.send_text = Mock()
    bridge.deliver_pending()
    assert bridge.send_text.call_count == failed
    assert all(world.store.kv_get(f"tg_approval_notified:{i}") for i in range(1, 7))


@pytest.mark.parametrize("gateway", [False, True])
def test_federation_timeout_keeps_reservation_after_possible_acceptance(world, gateway):
    from urllib.error import HTTPError

    world.config.federation_enabled = True
    world.config.federation_token = "test"
    world.config.federation_cooldown_seconds = 0
    world.config.federation_max_per_hour = 1
    world.federation.add_peer(name="tess", url="http://127.0.0.1:8421")
    error = HTTPError("http://peer.test", 504, "Gateway timeout", {}, None) if gateway else TimeoutError("lost response")
    world.federation._signed_request = Mock(side_effect=error)
    msg = dict(from_being_id="primary", peer_name="tess", text="Hello")
    assert world.federation.send_to_peer(**msg)["delivery_unknown"]
    assert not world.federation.send_to_peer(**msg)["ok"]
    assert world.store.kv_get(world.federation._thread_key("tess", "primary", "primary"))["turn"] == 1
    world.federation._signed_request.assert_called_once()


@pytest.fixture
def calendar_clock(monkeypatch):
    # The scanner and the actual wake must see the same synthetic morning.
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return MORNING.astimezone(tz) if tz else MORNING.replace(tzinfo=None)

    monkeypatch.setattr("anima.core.monitors.datetime", Clock)


@pytest.mark.parametrize("interrupted", [False, True])
def test_verified_cancellations_retire_alerts_but_missing_source_does_not(world, tmp_path, interrupted, calendar_clock):
    a = "UID:a\nSUMMARY:One\nDTSTART:20261221T085000Z\nDTEND:20261221T093000Z"
    b = "UID:b\nSUMMARY:Two\nDTSTART:20261221T085500Z\nDTEND:20261221T094500Z"
    calendar_fixture(world, tmp_path, a, b)
    mon = world.monitors.add_monitor(kind="calendar", name="Agenda")
    world.monitors.run_monitor(mon, now_utc=MORNING)
    assert len(world.monitors.unconsumed_signals("primary")) == 3
    if interrupted:
        world.router.complete_with_failover.side_effect = KeyboardInterrupt()
        with pytest.raises(KeyboardInterrupt):
            world.wake_being("primary", "urgent_signal")
        world.router.complete_with_failover = Mock(side_effect=sleep_reply)
        world.start_daemon()
    (tmp_path / "calendar.ics").unlink()
    world.monitors.run_monitor(mon, now_utc=MORNING)
    assert len(world.monitors.unconsumed_signals("primary")) == 3
    calendar_fixture(world, tmp_path, a + "\nSTATUS:CANCELLED", b + "\nSTATUS:CANCELLED")
    world.monitors.run_monitor(mon, now_utc=MORNING)
    assert not world.monitors.unconsumed_signals("primary")
    assert not world.get_being()["wake_requested_at"]
    assert world.step_once() == []
    world.router.complete_with_failover.assert_not_called()


def test_turning_off_habit_updates_during_dream_preserves_memory_only(world):
    world.wake_being("primary")

    def consolidate(*args, **kwargs):
        world.config.life_partner_mode = False
        return Reply(text=json.dumps({
            "insights": ["A thought worth retaining."],
            "creator_profile": {"routines": ["A routine inferred too late."]},
        })), MODEL

    world.router.complete_with_failover.side_effect = consolidate
    assert world.dream_being("primary")["consolidated"] == 1
    world.config.life_partner_mode = True
    assert not world.habits.get_snapshot("primary")["profile"].get("routines")
    assert world.store.query_one("SELECT id FROM memories WHERE kind='dream'")


def test_calendar_rescan_does_not_interrupt_a_live_thought(world, tmp_path, calendar_clock):
    meeting = "UID:focus\nSUMMARY:Focus\nDTSTART:20261221T085000Z\nDTEND:20261221T093000Z"
    calendar_fixture(world, tmp_path, meeting)
    mon = world.monitors.add_monitor(kind="calendar", name="Agenda")
    world.monitors.run_monitor(mon, now_utc=MORNING)

    def responding(*args, **kwargs):
        calendar_fixture(world, tmp_path, meeting + "\nSTATUS:CANCELLED")
        world.monitors.run_monitor(mon, now_utc=MORNING)
        assert world.get_being()["status"] == "awake"
        assert world.store.query_one("SELECT id FROM episodes WHERE status='running'")
        return sleep_reply()

    world.router.complete_with_failover.side_effect = responding
    assert world.wake_being("primary", "urgent_signal")["ok"]
    assert world.store.query_one("SELECT status FROM episodes")["status"] == "done"


def test_confirmed_peer_rejection_restores_quota_and_turn(world):
    from urllib.error import HTTPError

    world.config.federation_enabled = True
    world.config.federation_token = "test"
    world.config.federation_max_per_hour = 1
    world.federation.add_peer(name="tess", url="http://127.0.0.1:8421")
    world.federation._signed_request = Mock(side_effect=[
        HTTPError("http://peer.test", 429, "Rate limited", {}, None), {"ok": True},
    ])
    msg = dict(from_being_id="primary", peer_name="tess", text="Hello")
    assert not world.federation.send_to_peer(**msg)["ok"]
    assert world.federation.send_to_peer(**msg)["turn"] == 1
    assert len(world.store.kv_get("fed_rl:out:tess")) == 1
