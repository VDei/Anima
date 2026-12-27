"""Cross-process delivery, upgrade and privacy guarantees for a shared home."""

import argparse
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import pytest

from anima import cli
from anima.channels.telegram import TelegramBridge
from anima.config import Config
from anima.core.being import create_being_record
from anima.core.monitors import MAX_WATCHED_BYTES
from anima.core.world import World, _HomeLock
from anima.providers.base import ProviderError, Reply, ToolCall
from anima.store import Store
from anima.tools.registry import ToolContext, execute_tool

from homes import SILENT, write_as_earlier_build


def tool(name, **args):
    return Reply(tool_calls=[ToolCall(id=name, name=name, arguments=args)]), "openai:main"


def sleep(*args, **kwargs):
    return tool("sleep", summary="Resting", wake_in_hours=11, intention="Finish research later")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "_lookup_env_or_dotenv", lambda *args: "")
    config = Config(home=tmp_path, default_model="openai:main", background_model="openai:bg",
                    user_timezone="UTC", quiet_hours_start=0, quiet_hours_end=0, **SILENT)
    with closing(World(config)) as world:
        world.ensure_initialized(primary_name="Mica")
        with world.store.tx() as c:
            c.execute("UPDATE beings SET state=?, next_wake_at='2099-12-31T23:59:00+00:00'",
                      (json.dumps({"birth_done": True, "focus_threads": ["Travel"]}),))
        world.router.complete_with_failover = Mock(side_effect=sleep)
        yield world


def companion(home):
    return create_being_record(home.store, name="Nora", kind="companion",
                               parent_id="primary", model="openai:nora")["id"]


def prompt(home):
    return home.router.complete_with_failover.call_args.kwargs["messages"][0]["text"]


def give_up(home):
    """The model refuses twice at the same step, which ends a conversation that was under way."""
    def refuse(*args, messages, **kwargs):
        if "Connection check" in messages[0]["text"]:
            return Reply(text="OK"), "openai:main"
        raise ProviderError("refused", status=400)

    home.router.complete_with_failover.side_effect = refuse
    for _ in range(2):
        assert not home.wake_being("primary")["ok"]


def test_upgrading_habits_keeps_the_literal_letter(home):
    marker = "\n\n## Creator Rhythm & Preferences\n"
    letter = "Draft" + marker + "- Routines: The creator wrote this"
    private = "PRIVATE_START\n\n## Evening\nPRIVATE_END\n\n## Recent Memories\n- PRIVATE_TAIL"
    home.habits.update_dialectical_profile("primary", {"routines": [private]})
    home.router.complete_with_failover.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        home.handle_creator_input(letter, wake_async=False)
    old = home.router.complete_with_failover.call_args.kwargs["messages"]
    assert private in old[0]["text"]
    with home.store.tx() as c:
        c.execute("UPDATE episodes SET messages=?, resume_state='{}'", (json.dumps(old),))
    write_as_earlier_build(home)
    home.config.life_partner_mode = False
    home.router.complete_with_failover.side_effect = sleep
    assert home.wake_being("primary")["ok"]
    assert letter in prompt(home) and "PRIVATE" not in prompt(home)


def test_upgrade_preserves_heading_in_letter_without_any_habits(home):
    letter = "Draft\n\n## Creator Rhythm & Preferences\nKeep this paragraph"
    home.router.complete_with_failover.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        home.handle_creator_input(letter, wake_async=False)
    with home.store.tx() as c:
        c.execute("UPDATE episodes SET resume_state='{}'")
    home.router.complete_with_failover.side_effect = sleep
    home.wake_being("primary")
    assert letter in prompt(home)


def test_upgrade_after_acknowledged_mid_turn_voice(home):
    def arriving(*args, **kwargs):
        home.handle_creator_input("Voice input", channel="telegram_voice", skip_wake=True)
        home.router.complete_with_failover.side_effect = [tool("list_notes"), KeyboardInterrupt()]
        return Reply(text="Diary"), "openai:bg"

    home.router.complete_with_failover.side_effect = arriving
    with pytest.raises(KeyboardInterrupt):
        home.wake_being("primary", "schedule")
    with home.store.tx() as c:
        assert c.execute("SELECT read_episode_id FROM messages").fetchone()[0] is None
        c.execute("UPDATE episodes SET resume_state='{}'")
    home.router.complete_with_failover = Mock(side_effect=[tool("message_creator", text="Hello"), sleep()])
    home.start_daemon()
    assert home.step_once()[0]["ok"]
    assert home.router.complete_with_failover.call_args_list[0].args[0][0] == "openai:main"
    assert home.store.query("SELECT want_voice FROM messages WHERE recipient_type='creator'") == [{"want_voice": 1}]


def test_global_commands_can_reply_to_service_notices(home):
    companion(home)
    home.config.telegram_bot_token = "test"
    home.config.telegram_chat_id = "123"
    chat = {"id": 123, "type": "private"}
    bridge = TelegramBridge(home)
    sent = []
    updates = [{"update_id": i, "message": {"chat": chat, "text": cmd,
                "reply_to_message": {"message_id": 987, "text": "Private service notice"}}}
               for i, cmd in enumerate(("/pause", "/status", "/resume", "/dream"), 1)]

    def telegram(method, payload, **kw):
        if method == "getUpdates":
            return {"result": updates}
        sent.append(payload["text"])
        return {"result": {"message_id": len(sent)}}

    bridge._call = telegram
    bridge.poll_once()
    assert "Home paused" in sent[0] and "Mica" in sent[1] and "Home resumed" in sent[2]
    assert "Cannot identify" in sent[3] and not home.is_paused()
    assert not home.store.query("SELECT * FROM messages")


@pytest.mark.parametrize("existing", [False, True])
def test_concurrent_migration(tmp_path, existing):
    path = tmp_path / "existing.db"
    if existing:
        with closing(Store(path)) as store:
            store.conn.execute("ALTER TABLE episodes DROP COLUMN resume_state")
    barrier = threading.Barrier(8)

    def upgrade(_):
        barrier.wait(timeout=10)
        with closing(Store(path)) as store:
            assert store.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert "resume_state" in {r["name"] for r in store.query("PRAGMA table_info(episodes)")}

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(upgrade, range(8)))


def test_events_follow_outer_commit_and_savepoint_rollback(home):
    events = home.subscribe()
    ctx = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config,
                      on_event=home.publish)
    with home.store.tx():
        with pytest.raises(RuntimeError), home.store.tx():
            execute_tool(ctx, "message_creator", {"text": "rolled back"})
            raise RuntimeError
        execute_tool(ctx, "message_creator", {"text": "committed"})
        assert events.empty()
    assert events.get_nowait()["data"]["content"] == "committed"
    assert events.empty()


def test_no_phantom_task_signal_on_rollback(home):
    events = home.subscribe()
    home.router.complete_with_failover.side_effect = [(Reply(text="Report"), "openai:bg")]
    with home.store.tx() as c:
        c.execute("CREATE TRIGGER fail_notice BEFORE DELETE ON pending_task_notices "
                  "BEGIN SELECT RAISE(ABORT, 'retry'); END")
    home.subagents.start(being_id="primary", goal="Review notes", run_async=False)
    assert not home.store.query("SELECT * FROM life_signals")
    assert all(e["type"] != "life_signal" for e in events.queue)
    with home.store.tx() as c:
        c.execute("DROP TRIGGER fail_notice")
    home.subagents.deliver_pending_notices()
    assert sum(e["type"] == "life_signal" for e in events.queue) == 1


def test_stale_config_cannot_reenable_life_partner(home):
    home.habits.update_dialectical_profile("primary", {"routines": ["PRIVATE_ROUTINE"]})
    home.config.save()
    other = Config.load(home.config.home)
    other.life_partner_mode = False
    other.save()
    home.handle_creator_input("Private letter", skip_wake=True)
    assert not home.store.query_one("SELECT habit_eligible FROM messages")["habit_eligible"]
    home.set_model("openai:updated")
    assert not Config.load(home.config.home).life_partner_mode
    home.wake_being("primary")
    assert "PRIVATE_ROUTINE" not in prompt(home)


@pytest.mark.parametrize("partner", [True, False])
def test_urgent_retry_keeps_live_model_and_backoff(home, partner):
    home.config.life_partner_mode = partner
    home.proactive.trigger_briefing(manual=True, wake_now=True)
    home.router.complete_with_failover.side_effect = ProviderError("offline")
    assert not home.step_once()[0]["ok"]
    assert home.step_once() == []
    with home.store.tx() as c:
        c.execute("UPDATE beings SET next_wake_at='2001-01-01T10:00:00+00:00'")
    home.router.complete_with_failover.side_effect = sleep
    assert home.step_once()[0]["ok"]
    assert home.router.complete_with_failover.call_args.args[0][0] == "openai:main"
    assert "trigger: briefing" in prompt(home)


def test_budget_shrink_returns_only_unprocessed_mail(home):
    home.config.max_steps_per_wake = 5
    home.config.wrapup_steps_per_wake = 0

    def arriving(*args, **kwargs):
        if home.router.complete_with_failover.call_count == 2:
            home.handle_creator_input("Still waiting", skip_wake=True)
            home.router.complete_with_failover.side_effect = KeyboardInterrupt
        return tool("list_notes")

    home.router.complete_with_failover.side_effect = arriving
    with pytest.raises(KeyboardInterrupt):
        home.handle_creator_input("Already processed", wake_async=False)
    home.config.max_steps_per_wake = 2
    home.router.complete_with_failover = Mock(side_effect=sleep)
    home.start_daemon()
    assert home.step_once()[0]["ok"]
    assert home.step_once()[0]["ok"]
    assert "Still waiting" in prompt(home).split("## Unread Messages")[1]
    assert "Already processed" not in prompt(home).split("## Unread Messages")[1]
    assert home.step_once() == []


def test_failed_explicit_letter_write_retries_exact_text_once(home):
    home.router.complete_with_failover.side_effect = [
        (Reply(text="Private"), "openai:main"), (Reply(text="/message_creator Chosen text"), "openai:main")]
    with home.store.tx() as c:
        c.execute("CREATE TRIGGER fail_outbound BEFORE INSERT ON messages WHEN NEW.recipient_type='creator' "
                  "BEGIN SELECT RAISE(ABORT, 'no space'); END")
    result = home.handle_creator_input("Hello", wake_async=False)
    assert not result["episode"]["ok"]
    assert not home.wake_being("primary")["ok"]
    assert not home.store.query("SELECT * FROM messages WHERE recipient_type='creator'")
    with home.store.tx() as c:
        c.execute("DROP TRIGGER fail_outbound")
    assert home.wake_being("primary")["ok"]
    assert home.router.complete_with_failover.call_count == 2
    assert home.store.query("SELECT content FROM messages WHERE recipient_type='creator'") == [{"content": "Chosen text"}]


def test_cli_checks_daemon_episode_after_consumption(home, capsys):
    original = home.proactive.trigger_briefing

    def enqueue(*args, **kwargs):
        queued = original(*args, **kwargs)
        assert not home.step_once()[0]["ok"]
        return queued

    home.router.complete_with_failover.side_effect = [tool("list_notes"), ProviderError("offline"), ProviderError("offline")]
    with patch.object(cli, "_world", return_value=home), patch.object(home, "close"), patch.object(
            home.proactive, "trigger_briefing", side_effect=enqueue):
        code = cli.cmd_briefing(argparse.Namespace(being="primary", wake=True))
    assert code == 1 and "failed" in capsys.readouterr().out
    assert home.router.complete_with_failover.call_count == 3  # with the connection check


def mailbox(home, sender, subject):
    folder = home.config.home / "inbox"
    folder.mkdir()
    message = EmailMessage()
    message["Message-ID"] = "<one@example.org>"
    message["From"] = sender
    message["Subject"] = subject
    message.set_content("Private content. Payment due today, $200.")
    (folder / "test.eml").write_bytes(message.as_bytes())
    home.config.email_channel_enabled = home.config.email_triage_enabled = True
    home.config.email_maildir_path = str(folder)
    home.config.email_allowed_senders = ["creator@example.org"]
    home.config.connectors_enabled = True


def test_private_mail_is_not_shared_through_connectors(home):
    nora = companion(home)
    mailbox(home, "creator@example.org", "Personal invoice")
    home.monitors.add_monitor(being_id=nora, kind="email_triage", name="Bills")
    home.monitors.tick_due()
    assert home.store.query("SELECT recipient_id FROM messages") == [{"recipient_id": "primary"}]
    ctx = ToolContext(home.store, home.memory, nora, None, home.config.rooms_dir, home.config,
                      connectors=home.connectors, monitors=home.monitors)
    for action in ("email_inbox", "email_bills"):
        view = execute_tool(ctx, "connectors", {"action": action})
        assert "Private content" not in view and "creator@example.org" not in view and "Personal invoice" not in view
    ctx.being_id = "primary"
    assert "Private content" in execute_tool(ctx, "connectors", {"action": "email_inbox"})


@pytest.mark.parametrize("poll", ["primary", "monitor", "concurrent"])
def test_shared_mailbox_has_one_triage_destination(home, poll):
    nora = companion(home)
    mailbox(home, "billing@example.org", "Invoice due today")
    home.monitors.add_monitor(being_id=nora, kind="email_triage", name="Bills")
    home.config.save()
    if poll == "concurrent":
        barrier = threading.Barrier(2)
        with closing(World(Config.load(home.config.home))) as cli_home:
            fetched = home.email_channel._fetch_entries(max_fetch=15, only_unseen_imap=True, skip_seen=True)

            def same_batch(**kwargs):
                barrier.wait(timeout=10)
                return fetched

            with patch.object(home.email_channel, "_fetch_entries", side_effect=same_batch), patch.object(
                    cli_home.email_channel, "_fetch_entries", side_effect=same_batch), ThreadPoolExecutor(2) as pool:
                first = pool.submit(home.email_channel.tick_due)
                second = pool.submit(cli_home.monitors.tick_due)
                first.result()
                second.result()
    else:
        if poll == "primary":
            home.email_channel.tick_due()
        home.monitors.tick_due()
        home.email_channel.tick_due()
    assert home.store.query("SELECT being_id FROM life_signals") == [{"being_id": nora}]


def test_task_cap_is_shared_and_released_after_completion(home):
    home.config.subagent_max_concurrent = 1
    home.config.save()
    started, release = threading.Event(), threading.Event()

    def hold(*args, **kwargs):
        started.set()
        assert release.wait(timeout=10)
        return Reply(text="Done"), "openai:bg"

    home.router.complete_with_failover.side_effect = hold
    with closing(World(Config.load(home.config.home))) as other, ThreadPoolExecutor(1) as pool:
        other.router.complete_with_failover = Mock(return_value=(Reply(text="Done"), "openai:bg"))
        job = pool.submit(home.subagents.start, being_id="primary", goal="First", run_async=False)
        try:
            assert started.wait(timeout=10)
            blocked = other.subagents.start(being_id="primary", goal="Second", run_async=False)
            assert not blocked["ok"]
            other.router.complete_with_failover.assert_not_called()
        finally:
            release.set()
        assert job.result()["ok"]
        assert other.subagents.start(being_id="primary", goal="Next", run_async=False)["ok"]


def test_report_file_failure_keeps_the_complete_result(home):
    report = "a" * 2300 + " conclusion"
    home.router.complete_with_failover.side_effect = [(Reply(text=report), "openai:bg")]
    with patch("anima.tools.documents.write_private_bytes", side_effect=OSError("disk")):
        result = home.subagents.start(being_id="primary", goal="Review notes", run_async=False)
    task = home.subagents.get_task(result["id"])
    assert task["result_summary"] == report and task["error"] and not result["report_path"]


def add_calendar(home, *events, scan=None):
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    cal = home.config.home / "test.ics"
    body = "BEGIN:VCALENDAR\n"
    for uid, name, start, end in events:
        body += (f"BEGIN:VEVENT\nUID:{uid}\nSUMMARY:{name}\n"
                 f"DTSTART:{now + timedelta(minutes=start):%Y%m%dT%H%M%SZ}\n"
                 f"DTEND:{now + timedelta(minutes=end):%Y%m%dT%H%M%SZ}\nEND:VEVENT\n")
    cal.write_text(body + "END:VCALENDAR\n")
    home.config.connectors_enabled = True
    home.config.calendar_ics_paths = [str(cal)]
    monitor = home.monitors.add_monitor(kind="calendar", name="Schedule", interval_minutes=60)
    home.monitors.run_monitor(monitor, now_utc=now + timedelta(minutes=scan or 0))


@pytest.mark.parametrize("changed", [False, True])
def test_a_move_observed_during_a_live_prompt_survives_an_outage(home, changed):
    add_calendar(home, ("a", "Travel meeting", 55, 75))
    home.config.save()
    original, = home.monitors.list_monitors()
    cal = home.config.home / "test.ics"
    start = datetime.fromisoformat(home.monitors.unconsumed_signals("primary")[0]["detail"]["start"])

    def model(*args, **kwargs):
        assert "Travel meeting" in kwargs["messages"][0]["text"]
        with closing(World(Config.load(home.config.home))) as w:
            if changed:
                moved = start + timedelta(hours=1)
                cal.write_text(f"BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSEQUENCE:1\nSUMMARY:Travel meeting\n"
                               f"DTSTART:{moved:%Y%m%dT%H%M%SZ}\nDURATION:PT20M\nEND:VEVENT\nEND:VCALENDAR\n")
            w.monitors.run_monitor_by_id(original["id"])
            cal.unlink()
        return sleep()

    home.router.complete_with_failover.side_effect = model
    home.handle_creator_input("What is next?", wake_async=False)
    assert home.router.complete_with_failover.called
    for minutes in range(50, 0, -1):
        home.monitors.tick_due(now_utc=start - timedelta(minutes=minutes))
    assert bool(home.get_being()["wake_requested_at"]) is not changed
    assert len(home.monitors.unconsumed_signals("primary")) == int(not changed)


def test_calendar_conflicts_with_identical_titles_are_distinct(home):
    add_calendar(home, ("a", "Focus", 20, 120), ("b", "Busy", 30, 45), ("c", "Busy", 50, 60))
    home.monitors.run_monitor_by_id(home.monitors.list_monitors()[0]["id"])
    conflicts = [s for s in home.monitors.unconsumed_signals("primary") if s["category"] == "calendar_conflict"]
    assert sorted(s["detail"]["event_b"]["uid"] for s in conflicts) == ["b", "c"]


@pytest.mark.parametrize("interrupted", [False, True])
def test_connector_revocation_scrubs_alert_and_keeps_manual_briefing(home, interrupted):
    add_calendar(home, ("meeting", "Private calendar event", 5, 65))
    home.proactive.trigger_briefing(manual=True, wake_now=True)
    if interrupted:
        home.router.complete_with_failover.side_effect = KeyboardInterrupt
        with pytest.raises(KeyboardInterrupt):
            home.step_once()
        assert "Private calendar event" in prompt(home)
    home.config.connectors_enabled = False
    home.router.complete_with_failover = Mock(side_effect=sleep)
    home.start_daemon()
    assert home.step_once()[0]["ok"]
    assert "Morning Briefing Context" in prompt(home) and "Private calendar event" not in prompt(home)
    assert home.step_once() == []
    ctx = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config,
                      connectors=home.connectors, monitors=home.monitors)
    for enabled in (False, True):
        home.config.connectors_enabled = enabled
        history = execute_tool(ctx, "monitor", {"action": "signals"})
        assert "Private calendar event" not in history
        assert "Morning Briefing Context" in history


def test_expired_meeting_does_not_wake_before_next_scan(home):
    add_calendar(home, ("meeting", "Expired", -9, -1), scan=-11)
    assert home.get_being()["wake_requested_at"]
    assert home.step_once() == []
    home.router.complete_with_failover.assert_not_called()


def test_creator_letter_supersedes_queued_checkin(home):
    home.config.life_checkin_enabled = True
    with home.store.tx() as c:
        c.execute("INSERT INTO messages(sender_type,sender_id,recipient_type,recipient_id,content,channel,created_at) "
                  "VALUES ('being','primary','creator','creator','Hello','web',?)",
                  ((datetime.now(timezone.utc) - timedelta(hours=48)).isoformat(),))
    assert home.proactive.tick_due()["checkins"] == ["primary"]
    home.handle_creator_input("I'm back", wake_async=False)
    assert "I'm back" in prompt(home) and "life_checkin" not in prompt(home)
    assert not home.monitors.unconsumed_signals("primary")


@pytest.mark.parametrize("legacy", [None, {}, {"trigger": "schedule", "voice": False}])
def test_sleep_decision_survives_crash_after_result(home, legacy):
    def interrupted(kind, data):
        if kind == "tool_used" and data["tool"] == "sleep":
            raise KeyboardInterrupt

    with patch.object(home, "publish", side_effect=interrupted), pytest.raises(KeyboardInterrupt):
        home.wake_being("primary")
    expected = json.loads(home.store.query_one("SELECT resume_state FROM episodes")["resume_state"])["wake_at"]
    if legacy is not None:
        with home.store.tx() as c:
            turns = json.loads(c.execute("SELECT messages FROM episodes").fetchone()[0])
            if not legacy:
                # A batch with an image-producing tool writes its observation
                # after all the results, including the sleep acknowledgement.
                turns.append({"role": "user", "text": "(Visual observation attached from your tool call.)",
                              "images": [{"mime_type": "image/png", "data_b64": "AA=="}]})
            c.execute("UPDATE episodes SET resume_state=?, messages=?", (json.dumps(legacy), json.dumps(turns)))
    with closing(World(Config.load(home.config.home))) as reopened:
        reopened.router.complete_with_failover = Mock(side_effect=AssertionError("sleep was already chosen"))
        reopened.start_daemon()
        assert reopened.step_once()[0]["ok"]
        reopened.router.complete_with_failover.assert_not_called()
        being = reopened.get_being()
        assert being["state"]["intention"] == "Finish research later"
        if legacy is None:
            assert being["next_wake_at"] == expected
        else:
            expected = being["next_wake_at"]
        assert datetime.fromisoformat(expected) - datetime.now(timezone.utc) > timedelta(hours=10)


def test_native_letter_event_occurs_after_tool_checkpoint(home):
    def interrupted(kind, data):
        if kind == "message_to_creator":
            raise KeyboardInterrupt

    home.router.complete_with_failover.side_effect = [tool("message_creator", text="Already sent")]
    with patch.object(home, "publish", side_effect=interrupted), pytest.raises(KeyboardInterrupt):
        home.handle_creator_input("Hello", wake_async=False)
    saved = home.store.query_one("SELECT messages, resume_state FROM episodes")
    assert json.loads(saved["resume_state"])["messaged"]
    assert json.loads(saved["messages"])[-1]["tool_name"] == "message_creator"
    home.router.complete_with_failover.side_effect = [(Reply(text="Done"), "openai:main")]
    assert home.wake_being("primary")["ok"]
    assert home.store.query("SELECT content FROM messages WHERE recipient_type='creator'") == [{"content": "Already sent"}]


def test_federation_inbox_rollback_does_not_spend_quota_or_turn(home):
    home.config.federation_max_per_hour = 1
    home.config.federation_cooldown_seconds = 0
    data = {"text": "Hi", "from_instance": "other", "thread_id": "chat"}
    with home.store.tx() as c:
        c.execute("CREATE TRIGGER fail_peer BEFORE INSERT ON messages WHEN NEW.sender_type='peer' "
                  "BEGIN SELECT RAISE(ABORT, 'no space'); END")
    with pytest.raises(sqlite3.IntegrityError):
        home.federation.receive_inbox(data, wake_async=False)
    with home.store.tx() as c:
        c.execute("DROP TRIGGER fail_peer")
    result = home.federation.receive_inbox(data, wake_async=False)
    assert result["ok"] and result["turn"] == 1
    assert len(home.store.kv_get("fed_rl:in:_global")) == 1


@pytest.mark.parametrize("email", [False, True])
def test_approval_notice_retries_without_repeating_the_action(home, email):
    item = home.approvals.create(being_id="primary", action_type="send_email" if email else "external_action",
                                 summary="Test", payload={"to": "test@example.org", "subject": "Yes", "body": "Hello"})
    with home.store.tx() as c:
        c.execute("CREATE TRIGGER fail_decision BEFORE INSERT ON life_signals WHEN NEW.category='approval_decision' "
                  "BEGIN SELECT RAISE(ABORT, 'no space'); END")
    send = Mock(return_value={"ok": True, "to": "test@example.org", "subject": "Yes"})
    home.email_channel.send_approved_email = send
    assert home.approvals.decide(item["id"], approve=True)["ok"]
    assert not home.store.query("SELECT * FROM life_signals")
    with home.store.tx() as c:
        c.execute("DROP TRIGGER fail_decision")
    with closing(World(Config.load(home.config.home))) as reopened:
        reopened.email_channel.send_approved_email = send
        reopened.router.complete_with_failover = Mock(side_effect=sleep)
        reopened.start_daemon()
        assert reopened.step_once()[0]["ok"]
        assert reopened.step_once() == []
        assert len(reopened.store.query("SELECT * FROM life_signals WHERE category='approval_decision'")) == 1
        assert not reopened.approvals.decide(item["id"], approve=True)["ok"]
    assert send.call_count == int(email)


@pytest.mark.parametrize("sleep_first", [False, True])
def test_native_letter_survives_interrupted_batch(home, sleep_first):
    calls = [ToolCall(id="letter", name="message_creator", arguments={"text": "Goodnight", "voice": True})]
    calls.insert(0 if sleep_first else 1, sleep()[0].tool_calls[0])
    home.router.complete_with_failover.side_effect = [(Reply(tool_calls=calls), "openai:main")]

    def interrupt(kind, data):
        if kind == "tool_used" and data["tool"] == "sleep":
            raise KeyboardInterrupt

    if sleep_first:
        with patch.object(home, "publish", side_effect=interrupt), pytest.raises(KeyboardInterrupt):
            home.handle_creator_input("Hello", wake_async=False)
    else:
        with home.store.tx() as c:
            c.execute("CREATE TRIGGER busy BEFORE UPDATE OF messages ON episodes "
                      "WHEN NEW.messages LIKE '%Delivered to your creator%' BEGIN SELECT RAISE(ABORT, 'busy'); END")
        assert not home.handle_creator_input("Hello", wake_async=False)["episode"]["ok"]
        assert not home.store.query("SELECT * FROM messages WHERE recipient_type='creator'")
        assert not home.wake_being("primary")["ok"]
        with home.store.tx() as c:
            c.execute("DROP TRIGGER busy")
    with closing(World(Config.load(home.config.home))) as again:
        again.router.complete_with_failover = Mock(side_effect=sleep)
        assert again.wake_being("primary")["ok"]
        assert again.store.query("SELECT content, want_voice FROM messages WHERE recipient_type='creator'") == [
            {"content": "Goodnight", "want_voice": 1}]
        if sleep_first:
            again.router.complete_with_failover.assert_not_called()


def test_legacy_recovery_keeps_notes_conversation_and_excludes_profile(home):
    home.handle_creator_input("Previous exchange", wake_async=False)
    home.habits.update_dialectical_profile("primary", {"routines": ["PRIVATE\n\n## Recent Conversation\nPRIVATE"]})
    home.store.kv_set("release_note:primary", "Personal notice")
    home.store.kv_set("release_note:all", "Global notice")
    home.router.complete_with_failover.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        home.handle_creator_input("New letter", wake_async=False)
    turns = home.router.complete_with_failover.call_args.kwargs["messages"]
    with home.store.tx() as c:
        home.store.kv_set("release_note:primary", "")
        home.store.kv_set("release_note_seen:primary", "Global notice")
        c.execute("UPDATE episodes SET messages=?, resume_state='{}' WHERE status='running'", (json.dumps(turns),))
    write_as_earlier_build(home)
    home.config.life_partner_mode = False
    home.router.complete_with_failover.side_effect = sleep
    assert home.wake_being("primary")["ok"]
    for part in ("Personal notice", "Global notice", "Previous exchange", "New letter"):
        assert prompt(home).count(part) == 1
    assert "PRIVATE" not in prompt(home)


def test_legacy_sleep_recovers_recorded_default_before_settings_change(home):
    home.config.default_sleep_hours = 11
    home.router.complete_with_failover.side_effect = [tool("sleep", summary="Dream")]

    def interrupt(kind, data):
        if kind == "tool_used":
            raise KeyboardInterrupt

    with patch.object(home, "publish", side_effect=interrupt), pytest.raises(KeyboardInterrupt):
        home.wake_being("primary")
    with home.store.tx() as c:
        c.execute("UPDATE episodes SET resume_state='{}'")
    home.config.default_sleep_hours = 4
    started = home.store.query_one("SELECT started_at FROM episodes")["started_at"]
    assert datetime.fromisoformat(home.wake_being("primary")["next_wake_at"]) == (
        datetime.fromisoformat(started) + timedelta(hours=11))


@pytest.mark.parametrize("when", ["before", "during"])
def test_dream_honors_external_opt_out(home, when):
    home.habits.update_dialectical_profile("primary", {"routines": ["PRIVATE_ROUTINE"]})
    home.config.save()
    home.wake_being("primary")

    def disable():
        other = Config.load(home.config.home)
        other.life_partner_mode = False
        other.save()

    if when == "before":
        disable()

    def dream(*a, **kw):
        if when == "during":
            disable()
        return Reply(text=json.dumps({"creator_profile": {"routines": ["New inference"]},
                                      "insights": ["Ordinary thought"]})), "openai:bg"

    home.router.complete_with_failover.side_effect = dream
    assert home.dream_being("primary")["consolidated"] == 1
    if when == "before":
        assert "PRIVATE_ROUTINE" not in str(home.router.complete_with_failover.call_args)
    assert "New inference" not in home.store.query_one("SELECT profile FROM creator_habits")["profile"]
    assert home.store.query_one("SELECT id FROM memories WHERE kind='dream'")


def test_lowered_task_limit_counts_higher_slots(home):
    home.config.subagent_max_concurrent = 2
    home.config.save()
    running, release = [threading.Event() for _ in range(2)], [threading.Event() for _ in range(2)]
    indices = iter(range(3))

    def worker(*a, **kw):
        index = next(indices)
        if index < 2:
            running[index].set()
            assert release[index].wait(timeout=10)
        return Reply(text="Done"), "openai:bg"

    home.router.complete_with_failover.side_effect = worker
    with ThreadPoolExecutor(2) as pool:
        try:
            jobs = []
            for index in range(2):
                jobs.append(pool.submit(home.subagents.start, being_id="primary", goal=str(index), run_async=False))
                assert running[index].wait(timeout=10)
            release[0].set()
            assert jobs[0].result()["ok"]
            other = Config.load(home.config.home)
            other.subagent_max_concurrent = 1
            other.save()
            home.config.refresh()
            assert not home.subagents.start(being_id="primary", goal="Third", run_async=False)["ok"]
        finally:
            for event in release:
                event.set()
        assert jobs[1].result()["ok"]
        assert home.subagents.start(being_id="primary", goal="Third", run_async=False)["ok"]


def test_companion_cannot_delegate_mail_to_itself(home):
    nora = companion(home)
    mailbox(home, "billing@example.org", "Invoice due today")
    home.config.connectors_enabled = False
    ctx = ToolContext(home.store, home.memory, nora, None, home.config.rooms_dir, home.config, monitors=home.monitors)
    execute_tool(ctx, "monitor", {"action": "add", "name": "Bills", "kind": " email_triage "})
    home.email_channel.tick_due()
    assert "Private content" not in execute_tool(ctx, "monitor", {"action": "signals"})
    assert home.store.query("SELECT being_id FROM life_signals") == [{"being_id": "primary"}]


def test_revoking_mail_delegation_before_first_reply_returns_alert_to_primary(home):
    nora = companion(home)
    mailbox(home, "billing@example.org", "Invoice due today")
    mon = home.monitors.add_monitor(being_id=nora, kind="email_triage", name="Bills")
    home.email_channel.tick_due()
    home.router.complete_with_failover.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        home.wake_being(nora)
    home.monitors.toggle_monitor(mon["id"], False)
    home.router.complete_with_failover.side_effect = sleep
    home.wake_being(nora)
    assert "Private content" not in prompt(home)
    assert not home.monitors.model_signals(nora)
    home.wake_being("primary")
    assert "Private content" in prompt(home)


@pytest.mark.parametrize("adding", [True, False])
def test_mail_routing_refreshes_after_fetch(home, adding):
    mailbox(home, "creator@example.org", "Invoice due today")
    home.monitors.add_monitor(being_id=companion(home), kind="email_triage", name="Bills")
    if adding:
        home.config.email_allowed_senders = []
    home.config.save()
    original = home.email_channel._fetch_entries

    def change(**kwargs):
        entries = original(**kwargs)
        cfg = Config.load(home.config.home)
        cfg.email_allowed_senders = ["creator@example.org"] if adding else []
        cfg.save()
        return entries

    with patch.object(home.email_channel, "_fetch_entries", side_effect=change):
        result = home.email_channel.poll_once(defer_wake=True)
    assert result["creator_delivered"] == int(adding)
    assert result["signals_created"] == int(not adding)
    assert not home.email_channel.poll_once(defer_wake=True)["creator_delivered"]


def test_email_image_served_under_stored_name(home):
    from pathlib import Path
    from base64 import b64decode

    mailbox(home, "creator@example.org", "Photo")
    message = EmailMessage()
    message["From"] = "creator@example.org"
    message["Message-ID"] = "<image@example.org>"
    message.set_content("Photo")
    data = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
    message.add_attachment(data, maintype="image", subtype="png", filename="picture.png")
    (Path(home.config.email_maildir_path) / "test.eml").write_bytes(message.as_bytes())
    home.email_channel.poll_once(defer_wake=True)
    image = home.conversation("primary")[-1]["attachments"][0]
    assert (home.config.home / "media" / image["filename"]).read_bytes() == data


def identity(home):
    """What a home answers to a ping."""
    return {"ok": True, "instance": home.federation.instance_name(), "instance_id": home.federation.instance_id()}


@pytest.mark.parametrize("explicit", [False, True])
def test_peer_thread_replies_follow_sender_id_across_homes(home, explicit):
    nora = companion(home)
    with closing(World(Config(home=home.config.home / "other", default_model="openai:main"))) as other:
        other.ensure_initialized(primary_name="Lane")
        for a, b in ((home, other), (other, home)):
            a.config.federation_enabled = True
            a.config.federation_token = "test"
            a.config.federation_cooldown_seconds = 0
            a.federation.add_peer(name=b.federation.instance_name(), url="http://127.0.0.1:1")
            a.federation._signed_request = lambda *a, target=b, **k: target.federation.receive_inbox(
                k["payload"], wake_async=False) if k["payload"] else identity(target)
        sent = home.federation.send_to_peer(from_being_id=nora, peer_name="Lane", text="Hello")
        if not explicit:
            companion(home)  # two residents now have the same display name
        reply = other.federation.send_to_peer(from_being_id="primary", peer_name="Mica", text="Private",
                                              thread_id=sent["thread_id"], **({"to_being": "Nora"} if explicit else {}))
        assert reply["remote"]["to_being"] == nora
        assert reply["turn"] == reply["remote"]["turn"] == 2
        assert nora in other.store.query_one("SELECT content FROM messages WHERE sender_type='peer'")["content"]


def test_interrupted_smtp_notifies_once_after_restart_and_never_while_live(home):
    item = home.approvals.create(being_id="primary", action_type="send_email", summary="Letter",
                                 payload={"to": "mail@example.org", "subject": "Yes", "body": "Hello"})
    with closing(World(Config.load(home.config.home))) as again:
        def interrupt(**kwargs):
            again.approvals.deliver_pending_notices()
            assert not again.store.query("SELECT * FROM life_signals")
            raise KeyboardInterrupt

        home.email_channel.send_approved_email = Mock(side_effect=interrupt)
        with pytest.raises(KeyboardInterrupt):
            home.approvals.decide(item["id"], approve=True)
        again.email_channel.send_approved_email = Mock(side_effect=AssertionError)
        again.start_daemon()
        again.approvals.deliver_pending_notices()
        assert not again.approvals.decide(item["id"], approve=True)["ok"]
        again.email_channel.send_approved_email.assert_not_called()
        signals = again.store.query("SELECT summary FROM life_signals WHERE category='approval_decision'")
        assert len(signals) == 1 and "delivery_unknown" in signals[0]["summary"]


@pytest.mark.parametrize("consumed", [True, False])
def test_pre_upgrade_overlap_respects_old_receipts(home, consumed):
    add_calendar(home, ("a", "Focus", 90, 150), ("b", "Busy", 105, 135))
    with home.store.tx() as c:
        c.execute("UPDATE life_signals SET dedup_key='cal_conflict:2026-12-24T11:00:Focus:Busy'")
    if consumed:
        assert home.step_once()[0]["ok"]
    home.monitors.run_monitor_by_id(1)
    assert len(home.store.query("SELECT id FROM life_signals WHERE category='calendar_conflict'")) == 1
    assert len(home.step_once()) == int(not consumed)


@pytest.mark.parametrize("change", ["cancel", "revoke", "reschedule"])
def test_pending_briefing_tracks_calendar_changes(home, change):
    add_calendar(home, ("a", "Cancelled agenda", 10, 30))
    home.proactive.trigger_briefing(manual=True)
    if change == "revoke":
        home.config.connectors_enabled = False
    elif change == "cancel":
        add_calendar(home)
    else:
        add_calendar(home, ("a", "New agenda", 30, 60))
    assert home.step_once()[0]["ok"]
    assert "Morning Briefing Context" in prompt(home) and "Travel" in prompt(home)
    assert "Cancelled agenda" not in prompt(home)
    assert "1 pending (1 urgent)" not in prompt(home)
    if change == "reschedule":
        assert "New agenda" in prompt(home)
    assert home.step_once() == []


def test_rescheduled_automatic_briefing_runs_at_new_time(home):
    home.config.morning_briefing_enabled = True
    home.config.morning_briefing_time = "08:00"
    now = datetime.now(timezone.utc).replace(hour=8, minute=0)
    assert home.proactive.tick_due(now_local=now)["briefings"] == ["primary"]
    home.config.morning_briefing_time = "08:10"
    home.monitors.dismiss_disabled_prompts()
    assert not home.monitors.unconsumed_signals("primary")
    assert home.proactive.tick_due(now_local=now)["briefings"] == []
    assert home.proactive.tick_due(now_local=now + timedelta(minutes=10))["briefings"] == ["primary"]
    assert len(home.monitors.unconsumed_signals("primary")) == 1


def test_delayed_checkin_uses_latest_interval(home):
    home.config.life_checkin_enabled = True
    home.config.life_checkin_min_hours = 6
    now = datetime.now(timezone.utc)
    with home.store.tx() as c:
        c.execute("INSERT INTO messages(sender_type,sender_id,recipient_type,recipient_id,content,channel,created_at) "
                  "VALUES ('being','primary','creator','creator','Hello','web',?)", ((now - timedelta(hours=8)).isoformat(),))
    assert home.proactive.tick_due(now_local=now)["checkins"] == ["primary"]
    home.config.life_checkin_min_hours = 48
    assert home.step_once() == []
    assert not home.monitors.unconsumed_signals("primary")
    assert home.proactive.tick_due(now_local=now + timedelta(hours=41))["checkins"] == ["primary"]


def test_signal_history_limit_after_filtering(home):
    home.monitors.record_signal(being_id="primary", category="metric_alert", severity="urgent",
                                title="Disk full", summary="Storage alert")
    for i in range(12):
        home.monitors.record_signal(being_id="primary", category="bill", severity="normal", title="Bill",
                                    summary="Private", dedup_key=f"email:{i}")
    home.config.email_triage_enabled = False
    home.monitors.dismiss_disabled_prompts()
    assert [s["title"] for s in home.monitors.model_signals("primary")] == ["Disk full"]


def test_mail_revoked_while_associating_never_reaches_companion(home):
    nora = companion(home)
    mailbox(home, "billing@example.org", "Invoice due today")
    mon = home.monitors.add_monitor(being_id=nora, kind="email_triage", name="Bills")
    home.email_channel.tick_due()

    def revoke(*args, **kwargs):
        home.monitors.toggle_monitor(mon["id"], False)
        return []

    with patch.object(home.memory, "associate", side_effect=revoke):
        home.wake_being(nora)
    home.router.complete_with_failover.assert_not_called()
    home.wake_being("primary")
    assert "Private content" in prompt(home)


def test_peer_name_with_spaces_and_repeated_reply(home):
    home.config.federation_enabled = True
    home.config.federation_token = "test"
    home.config.federation_cooldown_seconds = 0
    hub = home.federation
    hub.add_peer(name="Mica Home", url="http://127.0.0.1:1")
    hub._signed_request = Mock(return_value={"ok": True, "to_being": "guest-1"})
    hub.receive_inbox(dict(from_instance="Mica Home", from_being_name="Nora", from_being_id="guest-1",
                           thread_id="project", text="Hello"), wake_async=False)
    for i, address in enumerate(("", "Nora", "guest-1"), 2):
        result = hub.send_to_peer(from_being_id="primary", peer_name="Mica Home", thread_id="project",
                                  to_being=address, text="A reply")
        assert result["ok"] and result["turn"] == i
        assert hub._signed_request.call_args.kwargs["payload"]["to_being"] == "guest-1"


def test_existing_federation_thread_never_falls_back_to_unrelated_primary(home):
    home.config.federation_enabled = True
    home.config.federation_token = "test"
    hub = home.federation
    hub.add_peer(name="Mica", url="http://127.0.0.1:1")
    hub._signed_request = Mock(return_value={"ok": True})
    home.store.kv_set(hub._thread_key("mica", "primary", "companion-1"),
                      {"thread_id": "previous", "turn": 1, "updated_at": datetime.now(timezone.utc).timestamp()})
    result = hub.send_to_peer(from_being_id="primary", peer_name="Mica", thread_id="previous", text="A reply")
    assert result["turn"] == 2 and hub._signed_request.call_args.kwargs["payload"]["to_being"] == "companion-1"


def test_legacy_interrupted_letter_checks_durable_outbox(home):
    def interrupt(kind, data):
        if kind == "being_thought":
            raise KeyboardInterrupt

    reply = tool("message_creator", text="Old native letter")
    reply[0].text = "Thinking"
    home.router.complete_with_failover.side_effect = [reply, sleep()]
    with patch.object(home, "publish", side_effect=interrupt), pytest.raises(KeyboardInterrupt):
        home.handle_creator_input("Please write", wake_async=False)
    with home.store.tx() as c:
        resume = json.loads(c.execute("SELECT resume_state FROM episodes").fetchone()[0])
        resume.pop("local_calls", None)
        c.execute("UPDATE episodes SET resume_state=?", (json.dumps(resume),))
    assert home.wake_being("primary")["ok"]
    assert home.store.query("SELECT content FROM messages WHERE recipient_type='creator'") == [{"content": "Old native letter"}]


def test_bot_rotation_isolates_sent_context_but_preserves_token_refresh(home):
    nora = companion(home)
    home.config.telegram_bot_token = "111:first"
    bridge = TelegramBridge(home)
    bridge._sender.set(nora)
    bridge._remember_sent("44", {"result": {"message_id": 12}}, "Private")
    home.config.telegram_bot_token = "222:another"
    assert bridge._reply_target("44", 12) == (None, "")
    home.config.telegram_bot_token = "111:replacement"
    assert bridge._reply_target("44", 12) == (nora, "Private")


def test_schedule_change_during_calendar_read_does_not_consume_new_slot(home):
    home.config.morning_briefing_enabled = True
    home.config.connectors_enabled = True
    home.config.calendar_ics_paths = [str(home.config.home / "events.ics")]
    (home.config.home / "events.ics").write_text("BEGIN:VCALENDAR\nEND:VCALENDAR\n")
    home.config.morning_briefing_time = "08:00"
    now = datetime.now(timezone.utc).replace(hour=8, minute=0)

    def later(**kwargs):
        home.config.morning_briefing_time = "10:00"
        return {"events": [], "conflicts": [], "untrusted_text": "Empty"}

    with patch.object(home.connectors, "format_calendar_summary", side_effect=later):
        home.proactive.tick_due(now_local=now)
    home.monitors.dismiss_disabled_prompts()
    assert not home.monitors.unconsumed_signals("primary")
    assert home.proactive.tick_due(now_local=now + timedelta(hours=2))["briefings"] == ["primary"]


def test_web_optout_prevents_http_monitor_creation_and_checks(home):
    ctx = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config,
                      monitors=home.monitors)
    args = {"action": "add", "name": "Status", "kind": "http", "config": {"url": "https://example.org"}}
    with patch("anima.core.monitors._is_public_url", return_value=(True, "")), patch.object(
            home.monitors, "_check_http", return_value=([], {})) as fetch:
        execute_tool(ctx, "monitor", args)
        home.config.web_enabled = False
        execute_tool(ctx, "monitor", dict(args, name="New monitor"))
        assert len(home.monitors.list_monitors()) == 1
        home.monitors.tick_due()
        execute_tool(ctx, "monitor", {"action": "check_now", "monitor_id": 1})
        fetch.assert_not_called()
        home.config.web_enabled = True
        home.monitors.run_monitor_by_id(1)
        fetch.assert_called_once()


def test_wake_clock_matches_configured_zone(home):
    home.config.user_timezone = "Pacific/Honolulu"
    home.proactive.trigger_briefing(manual=True)
    home.wake_being("primary")
    assert "HST" in prompt(home).splitlines()[0]
    assert "HST" in next(line for line in prompt(home).splitlines() if "[URGENT / briefing]" in line)


def test_upgrade_requires_confirmed_companion_triage(home):
    nora = companion(home)
    mon = home.monitors.add_monitor(being_id=nora, kind="email_triage", name="Bills")
    with home.store.tx() as c:
        c.execute("ALTER TABLE monitors DROP COLUMN triage_authorized")
    with closing(World(Config.load(home.config.home))) as again:
        assert again.monitors.triage_owner() == "primary"
        assert not again.monitors.list_monitors(nora)[0]["enabled"]
        again.monitors.toggle_monitor(mon["id"], True)
        assert again.monitors.triage_owner() == nora


def test_bot_changed_during_long_poll_leaves_batch_for_original_bot(home):
    home.config.telegram_bot_token = "111:first"
    bridge = TelegramBridge(home)

    def switch_bot(*a, **k):
        home.config.telegram_bot_token = "222:another"
        return {"result": [{"update_id": 108, "message": {"chat": {"type": "private", "id": 123}, "text": "Hi"}}]}

    bridge._call = switch_bot
    with patch.object(bridge, "_handle_updates", return_value=1) as consume:
        assert bridge.poll_once() == 0
        consume.assert_not_called()
    assert not home.store.kv_get("telegram_offset")


@pytest.mark.parametrize("old_status", ["approved", "delivery_unknown"])
def test_migrate_uncertain_mail_without_resending(home, old_status):
    item = home.approvals.create(being_id="primary", action_type="send_email", summary="Letter",
                                 payload={"to": "mail@example.org", "subject": "Yes", "body": "Hello"})
    with home.store.tx() as c:
        c.execute("DELETE FROM kv WHERE key='upgrade:smtp_notices'")
        c.execute("UPDATE pending_approvals SET status=?, result='Approved. Delivery unconfirmed.' WHERE id=?",
                  (old_status, item["id"]))
    for _ in range(2):
        with closing(World(Config.load(home.config.home))) as again:
            again.email_channel.send_approved_email = Mock(side_effect=AssertionError)
            again.start_daemon()
            assert again.approvals.get(item["id"])["status"] == "delivery_unknown"
            assert len(again.monitors.unconsumed_signals("primary")) == 1
            again.email_channel.send_approved_email.assert_not_called()


def test_mailbox_switch_during_poll_leaves_original_batch_unseen(home):
    mailbox(home, "creator@example.org", "Invoice due today")
    home.monitors.add_monitor(being_id=companion(home), kind="email_triage", name="Bills")
    home.config.save()
    old = home.config.email_maildir_path
    original = home.email_channel._fetch_entries

    def switch(**kwargs):
        entries = original(**kwargs)
        cfg = Config.load(home.config.home)
        cfg.email_maildir_path = str(cfg.home / "other-mailbox")
        cfg.email_allowed_senders = []
        cfg.save()
        return entries

    with patch.object(home.email_channel, "_fetch_entries", side_effect=switch):
        home.email_channel.poll_once(defer_wake=True)
    assert not home.store.query("SELECT * FROM life_signals")
    assert not home.store.query("SELECT * FROM messages")
    home.config.email_maildir_path = old
    home.config.email_allowed_senders = ["creator@example.org"]
    home.config.save()
    assert home.email_channel.poll_once(defer_wake=True)["creator_delivered"] == 1


@pytest.mark.parametrize("mid_turn", [True, False])
def test_old_inbox_reservation_survives_first_provider_failure(home, mid_turn):
    def interrupted(*a, **k):
        home.handle_creator_input("Newest", channel="telegram_voice", skip_wake=True)
        home.router.complete_with_failover.side_effect = KeyboardInterrupt
        return tool("list_notes")

    home.router.complete_with_failover.side_effect = interrupted if mid_turn else KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        home.handle_creator_input("Old" if mid_turn else "Newest", wake_async=False)
    with home.store.tx() as c:
        c.execute("UPDATE episodes SET resume_state='{}'")
        c.execute("UPDATE messages SET read_episode_id=NULL")
    give_up(home)
    assert home.store.query("SELECT content FROM messages WHERE read_at IS NULL") == [{"content": "Newest"}]
    home.router.complete_with_failover.side_effect = sleep
    assert home.wake_being("primary")["ok"]
    assert home.router.complete_with_failover.call_args.args[0][0] == "openai:main"
    assert "Newest" in prompt(home).split("## Unread Messages")[1]


@pytest.mark.parametrize("already_sent", [False, True])
def test_interrupted_legacy_batch_reconciles_letters_individually(home, already_sent):
    calls = [ToolCall(id=str(i), name="message_creator", arguments={"text": "Same"}) for i in range(2)]
    home.router.complete_with_failover.side_effect = [(Reply(tool_calls=calls), "openai:main"), sleep()]

    def interrupt(kind, data):
        if kind == "tool_used" and data["tool"] == "message_creator":
            raise KeyboardInterrupt

    with patch.object(home, "publish", side_effect=interrupt), pytest.raises(KeyboardInterrupt):
        home.handle_creator_input("Hello", wake_async=False)
    with home.store.tx() as c:
        c.execute("UPDATE episodes SET resume_state='{}'")
        if already_sent:
            c.execute("INSERT INTO messages(sender_type,sender_id,recipient_type,recipient_id,content,channel,created_at,episode_id) "
                      "SELECT sender_type,sender_id,recipient_type,recipient_id,content,channel,created_at,episode_id "
                      "FROM messages WHERE recipient_type='creator'")
    assert home.wake_being("primary")["ok"]
    assert len(home.store.query("SELECT id FROM messages WHERE recipient_type='creator'")) == 2


def test_legacy_mail_with_unverified_sender_is_not_delegated(home):
    nora = companion(home)
    mailbox(home, "creator@example.org", "Invoice due today")
    home.monitors.add_monitor(being_id=nora, kind="email_triage", name="Bills")
    home.monitors.record_signal(being_id=nora, category="bill_invoice", title="Invoice", summary="Private",
                                detail={"from": "creator@example.org"}, severity="urgent", dedup_key="email:legacy")
    assert not home.monitors.model_signals(nora)
    home.monitors.dismiss_disabled_prompts()
    assert home.monitors.unconsumed_signals("primary")[0]["summary"] == "Private"


def test_single_part_attachment_is_not_pasted_into_creator_text(home):
    from pathlib import Path
    mailbox(home, "creator@example.org", "Invoice")
    message = EmailMessage()
    message["From"] = "creator@example.org"
    message.set_content(b"raw attachment bytes", maintype="application", subtype="octet-stream",
                        filename="receipt.bin", disposition="attachment")
    (Path(home.config.email_maildir_path) / "test.eml").write_bytes(message.as_bytes())
    assert home.email_channel.poll_once(defer_wake=True)["creator_delivered"] == 1
    row = home.conversation("primary")[-1]
    assert "raw attachment bytes" not in row["content"]
    assert Path(row["attachments"][0]["path"]).read_bytes() == b"raw attachment bytes"


@pytest.mark.parametrize("steps", [1, 2])
def test_task_requires_a_final_report(home, steps):
    home.config.subagent_wrapup_steps = 0
    reply, model = tool("list_notes")
    reply.text = "I'll check the notes."
    home.router.complete_with_failover.side_effect = [(reply, model), (Reply(text=" "), model)]
    result = home.subagents.start(being_id="primary", goal="Review notes", max_steps=steps,
                                   notify_when_done=True, run_async=False)
    assert not home.router.complete_with_failover.call_args.kwargs["tools"]
    assert result["status"] == "failed" and "report" in result["error"]
    assert reply.text not in result["result_summary"]
    assert not home.monitors.unconsumed_signals("primary")


def test_running_daemon_recovers_only_unowned_cli_tasks(home):
    home.start_daemon()
    with closing(World(Config.load(home.config.home))) as cli_home:
        with cli_home.store.tx() as c:
            tid = c.execute("INSERT INTO background_tasks(being_id, goal, mode, status, started_at) "
                            "VALUES ('primary', 'CLI job', 'research', 'running', ?)",
                            (datetime.now(timezone.utc).isoformat(),)).lastrowid
            lock = cli_home.task_lock(tid)
            assert lock.acquire()
        try:
            home.step_once()
            assert home.subagents.get_task(tid)["status"] == "running"
        finally:
            lock.release()
    home.step_once()
    assert home.subagents.get_task(tid)["status"] == "interrupted"


@pytest.mark.parametrize("concurrent", [{"uidvalidity": "new", "last_uid": 2}, {"uidvalidity": "old", "last_uid": 30}])
def test_slow_mail_poll_never_rewinds_another_cursor(home, concurrent):
    mailbox(home, "creator@example.org", "Invoice")
    cursor = {"key": "email_imap_cursor:example", "uidvalidity": "old", "last_uid": 20,
              "previous": {"uidvalidity": "old", "last_uid": 10}}

    def raced(**kwargs):
        home.store.kv_set(cursor["key"], concurrent)
        return [], cursor

    with patch.object(home.email_channel, "_fetch_entries", side_effect=raced):
        home.email_channel.poll_once(defer_wake=True)
    assert home.store.kv_get(cursor["key"]) == concurrent


@pytest.mark.parametrize("kind", ["photo", "document"])
def test_telegram_reused_update_number_preserves_earlier_media(home, kind):
    from pathlib import Path
    nora = companion(home)
    home.config.telegram_chat_id = "123"
    home.set_paused(True)
    bridge = TelegramBridge(home)
    stored = []
    for bot in ("111", "222", "333", "444"):
        home.config.telegram_bot_token = bot + ":token"
        recipient = "primary" if bot == "111" else nora
        payload = b"\x89PNG\r\n\x1a\n" + bot.encode() if kind == "photo" else bot.encode()
        message = {"chat": {"type": "private", "id": 123}, "caption": "@" + recipient + " file"}
        message[kind] = [{"file_id": bot}] if kind == "photo" else {
            "file_id": bot, "file_name": "same.txt", "mime_type": "text/plain"}
        bridge._call = Mock(return_value={"result": [{"update_id": 678, "message": message}]})
        bridge._download_file = Mock(return_value=payload)
        assert bridge.poll_once() == 1
        att = home.conversation(recipient)[-1]["attachments"][0]
        stored.append((Path(att["path"]), payload))
        if kind == "document":
            stored.append((home.config.rooms_dir / recipient / att["room_path"], payload))
    assert all(path.read_bytes() == data for path, data in stored)


def test_older_federation_thread_cannot_silently_change_peer(home):
    home.config.federation_enabled = True
    home.config.federation_token = "test"
    home.config.federation_cooldown_seconds = 0
    hub = home.federation
    hub.add_peer(name="Other", url="http://127.0.0.1:1")
    hub.add_peer(name="Unrelated", url="http://127.0.0.1:2")
    hub._signed_request = Mock(return_value={"ok": True})
    for thread in ("first", "second"):
        assert hub.receive_inbox(dict(from_instance="Other", from_being_id="guest", thread_id=thread, text="Hi"),
                                 wake_async=False)["ok"]
    for thread in ("first", "second"):
        result = hub.send_to_peer(from_being_id="primary", peer_name="Unrelated", thread_id=thread, text="Private")
        assert not result["ok"]
    hub._signed_request.assert_not_called()


@pytest.mark.parametrize("recipient", ["primary", "companion"])
def test_alias_matches_peer_instance_for_both_sides_of_dialog(home, recipient):
    sender = companion(home) if recipient == "companion" else "primary"
    with closing(World(Config(home=home.config.home / "other", default_model="openai:main"))) as other:
        other.ensure_initialized(primary_name="Lane")
        for a, b, name, alias in ((home, other, "Contabo-Mica", "Lane"), (other, home, "Redmi-Lane", "Mica")):
            a.config.federation_enabled = True
            a.config.federation_instance_name = name
            a.config.federation_token = "test"
            a.config.federation_cooldown_seconds = 0
            a.federation.add_peer(name=alias, url="http://127.0.0.1:1")

            def transport(*args, target=b, **kwargs):
                if kwargs.get("method") == "GET":
                    return identity(target)
                return target.federation.receive_inbox(kwargs["payload"], wake_async=False)

            a.federation._signed_request = transport
        tid = ""
        for turn, (a, who, alias, target) in enumerate(
            ((home, sender, "Lane", "primary"), (other, "primary", "Mica", sender),
             (home, sender, "Lane", "primary"), (other, "primary", "Mica", sender)), 1
        ):
            result = a.federation.send_to_peer(from_being_id=who, peer_name=alias, text="Hello", thread_id=tid)
            assert result["ok"] and result["remote"]["to_being"] == target
            assert result["turn"] == result["remote"]["turn"] == turn
            tid = result["thread_id"]


def test_imap_preview_shows_newest_messages_without_consuming_inbox(home):
    cfg = home.config
    cfg.connectors_enabled = cfg.email_channel_enabled = True
    cfg.email_imap_host = "imap.example.org"
    cfg.email_username = "person"
    conn = Mock()
    conn.response.return_value = ("UIDVALIDITY", [b"1"])

    def fetch(op, *args):
        if op == "SEARCH":
            return "OK", [b" ".join(str(i).encode() for i in range(1, 16))]
        if args[1] == "(RFC822.SIZE)":
            return "OK", [b"RFC822.SIZE 122"]
        raw = f"From: sender@example.org\r\nSubject: Invoice {int(args[0]):02d}\r\n\r\nDue today"
        return "OK", [(b"", raw.encode())]

    conn.uid.side_effect = fetch
    ctx = ToolContext(home.store, home.memory, "primary", None, cfg.rooms_dir, cfg,
                      connectors=home.connectors, monitors=home.monitors)
    with patch("anima.channels.email_channel.imaplib.IMAP4_SSL", return_value=conn), patch.object(
        cfg, "get_email_password", return_value="dummy"
    ):
        for action in ("email_inbox", "email_bills"):
            view = execute_tool(ctx, "connectors", {"action": action})
            assert "Invoice 15" in view and "Invoice 01" not in view
            assert view.index("Invoice 15") < view.index("Invoice 04")
    assert not home.store.query("SELECT * FROM kv WHERE key LIKE 'email_imap_cursor:%'")


@pytest.mark.parametrize("change", ["chat", "bot"])
def test_approval_previews_follow_current_pairing_only(home, change):
    cfg = home.config
    cfg.telegram_bot_token = "111:test"
    cfg.telegram_chat_id = "123"
    for i in range(2):
        home.approvals.create(being_id="primary", action_type="send_email", summary=f"Message {i}",
                              payload={"to": "test@example.org", "subject": "Yes", "body": "Hello"})
    bridge = TelegramBridge(home)
    deliveries = []

    def send(method, data, **kwargs):
        deliveries.append((cfg.telegram_bot_token, data["chat_id"], data["text"]))
        if change == "chat":
            cfg.mutate(lambda c: setattr(c, "telegram_chat_id", "456"))
        else:
            cfg.mutate(lambda c: setattr(c, "telegram_bot_token", "222:test"))
        return {"result": {}}

    bridge._call = send
    bridge.deliver_pending()
    assert len(deliveries) == 1
    bridge.deliver_pending()
    bridge.deliver_pending()
    assert [r[:2] for r in deliveries[1:]] == [(cfg.telegram_bot_token, cfg.telegram_chat_id)] * 2
    assert all(f"Message {i}" in deliveries[i+1][2] for i in range(2))


def test_calendar_duplicate_sources_do_not_conflict_with_same_occurrence(home):
    from pathlib import Path
    add_calendar(home, ("invite@example.org", "Meeting", 10, 40))
    copy = home.config.home / "other.ics"
    copy.write_bytes(Path(home.config.calendar_ics_paths[0]).read_bytes())
    home.config.calendar_ics_paths.append(str(copy))
    home.monitors.run_monitor_by_id(home.monitors.list_monitors()[0]["id"])
    assert not [s for s in home.monitors.unconsumed_signals("primary") if s["category"] == "calendar_conflict"]
    assert len(home.connectors.fetch_calendar_events()) == 1


def test_offline_morning_briefing_expires_but_manual_request_survives(home):
    home.config.morning_briefing_enabled = True
    home.config.morning_briefing_time = "08:00"
    today = datetime.now(timezone.utc).replace(hour=8, minute=0)
    yesterday = today - timedelta(days=1)
    home.proactive.tick_due(now_local=yesterday)
    home.proactive.trigger_briefing(manual=True, now_local=yesterday)
    home.monitors.dismiss_disabled_prompts()
    home.proactive.tick_due(now_local=today)
    home.monitors.dismiss_disabled_prompts()
    pending = home.monitors.unconsumed_signals("primary")
    assert sorted((r["detail"]["manual"], r["detail"]["day"]) for r in pending) == [
        (False, today.date().isoformat()), (True, yesterday.date().isoformat())]


@pytest.mark.parametrize("change", ["chat", "bot"])
def test_pairing_changes_during_download_cannot_deliver_old_caption(home, change):
    cfg = home.config
    cfg.telegram_bot_token = "111:test"
    cfg.telegram_chat_id = "123"
    home.set_paused(True)
    bridge = TelegramBridge(home)
    msg = {"chat": {"id": 123}, "caption": "Private", "document": {
        "file_id": "one", "file_name": "secret.txt", "mime_type": "text/plain"}}
    bridge._call = Mock(return_value={"result": [{"update_id": 42, "message": msg}]})

    def download(*args, **kwargs):
        if change == "chat":
            cfg.telegram_chat_id = "456"
        else:
            cfg.telegram_bot_token = "222:test"
        return b"Private"

    bridge._download_file = download
    assert bridge.poll_once() == 0
    assert not home.conversation("primary")
    assert not (cfg.rooms_dir / "primary/inbox/secret.txt").exists()
    assert not home.store.kv_get("telegram_offset")


def test_unknown_federation_alias_must_match_before_reply(home):
    home.config.federation_enabled = True
    home.config.federation_token = "test"
    hub = home.federation
    hub.add_peer(name="Remote", url="http://127.0.0.1:1")
    hub.receive_inbox(dict(from_instance="Lane House", from_being_id="guest", thread_id="project", text="Hello"),
                      wake_async=False)
    hub._signed_request = Mock(return_value={"ok": True, "instance": "Different"})
    result = hub.send_to_peer(from_being_id="primary", peer_name="Remote", thread_id="project", text="Private")
    assert not result["ok"]
    assert [call.kwargs["method"] for call in hub._signed_request.call_args_list] == ["GET"]
    assert not hub._signed_request.call_args.kwargs["payload"]


@pytest.mark.parametrize("when", ["before_poll", "after_offset"])
def test_get_updates_never_acknowledges_with_previous_bot_offset(home, when):
    cfg = home.config
    cfg.telegram_bot_token = "111:first"
    cfg.telegram_chat_id = "123"
    cfg.save()
    bridge = TelegramBridge(home)
    home.store.kv_set("telegram_offset_bot", "111")
    home.store.kv_set("telegram_offset", 502)
    other = Config.load(cfg.home)
    requests = []

    def switch():
        assert other.mutate(lambda c: setattr(c, "telegram_bot_token", "222:another"))["ok"]

    def receive(req, **kwargs):
        from io import BytesIO
        requests.append((req.full_url.split("/bot")[1].split(":")[0], json.loads(req.data)["offset"]))
        return BytesIO(b'{"result":[]}')

    original = bridge._call

    def request(*args, **kwargs):
        if when == "after_offset" and cfg.telegram_bot_token == "111:first":
            switch()
        return original(*args, **kwargs)

    bridge._call = request
    if when == "before_poll":
        switch()
    with patch("anima.channels.telegram._secure_opener", return_value=Mock(open=receive)):
        assert bridge.poll_once() == 0
        assert bridge.poll_once() == 0
    assert requests and set(requests) == {("222", 0)}


@pytest.mark.parametrize("remaining", ["quiet", "urgent", "creator", "rescheduled"])
def test_failed_briefing_withdrawal_restores_only_displaced_sleep(home, remaining):
    chosen = home.wake_being("primary")["next_wake_at"]
    home.config.morning_briefing_enabled = True
    home.proactive.trigger_briefing()
    home.federation.receive_inbox(dict(text="FYI", expect_reply=False), wake_async=False)
    if remaining == "urgent":
        home.monitors.record_signal(being_id="primary", category="other", title="Urgent", summary="Important",
                                    severity="urgent")
    elif remaining == "creator":
        home.handle_creator_input("Please reply", skip_wake=True)
    home.router.complete_with_failover.side_effect = ProviderError("offline")
    assert not home.step_once()[0]["ok"]
    retry = home.get_being()["next_wake_at"]
    assert retry < chosen
    assert home.step_once() == []
    if remaining == "rescheduled":
        with home.store.tx() as c:
            c.execute("UPDATE beings SET next_wake_at='2099-12-01T10:00:00+00:00'")
    with closing(World(Config.load(home.config.home))) as again:
        again.config.morning_briefing_enabled = False
        again.monitors.dismiss_disabled_prompts()
        assert not again.get_being()["wake_requested_at"]
        expected = {"quiet": chosen, "rescheduled": "2099-12-01T10:00:00+00:00"}.get(remaining, retry)
        assert again.get_being()["next_wake_at"] == expected
        assert again.store.query_one("SELECT id FROM messages WHERE sender_type='peer' AND read_at IS NULL")


def test_legacy_injection_before_wrapup_requeues_only_unanswered_letter(home):
    def interrupted(*a, **k):
        home.handle_creator_input("Newest", skip_wake=True)
        home.router.complete_with_failover.side_effect = KeyboardInterrupt
        return tool("list_notes")

    home.router.complete_with_failover.side_effect = interrupted
    with pytest.raises(KeyboardInterrupt):
        home.handle_creator_input("Already answered", wake_async=False)
    with home.store.tx() as c:
        messages = json.loads(c.execute("SELECT messages FROM episodes").fetchone()["messages"])
        assert "Newest" in messages[-1]["text"]
        messages.append({"role": "user", "text": "(Home) You have reached 1 steps. Please wrap up."})
        c.execute("UPDATE episodes SET resume_state='{}', messages=?", (json.dumps(messages),))
        c.execute("UPDATE messages SET read_episode_id=NULL")
    give_up(home)
    assert home.store.query("SELECT content FROM messages WHERE read_at IS NULL") == [{"content": "Newest"}]


def test_two_federation_endpoints_with_same_instance_keep_threads_separate(home):
    home.config.federation_enabled = True
    home.config.federation_token = "test"
    home.config.federation_cooldown_seconds = 0
    hub = home.federation
    hub._signed_request = Mock(return_value={"ok": True, "instance": "Anima", "to_being": "primary"})

    def send(alias, **kwargs):
        return hub.send_to_peer(from_being_id="primary", peer_name=alias, text="Hello", **kwargs)

    for i, peer in enumerate(("left", "right"), 1):
        hub.add_peer(name=peer, url=f"http://127.0.0.1:{i}")
    first = send("left", topic="private")
    second = send("right", topic="separate")
    assert first["thread_id"] != second["thread_id"]
    assert send("left")["thread_id"] == first["thread_id"]
    assert not send("right", thread_id=first["thread_id"])["ok"]
    assert hub._signed_request.call_count == 3
    reply = hub.receive_inbox(dict(from_instance="Anima", thread_id=second["thread_id"], text="Reply"),
                              wake_async=False)
    assert reply["turn"] == 2


@pytest.mark.parametrize("remove", [False, True])
def test_replacing_federation_endpoint_cannot_inherit_old_dialog(home, remove):
    home.config.federation_enabled = True
    home.config.federation_token = "test"
    home.config.federation_cooldown_seconds = 0
    hub = home.federation
    hub.add_peer(name="Other", url="http://127.0.0.1:1")
    hub.receive_inbox(dict(from_instance="Other", thread_id="private", text="Hello"), wake_async=False)
    if remove:
        hub.remove_peer("Other")
    hub.add_peer(name="Other", url="http://127.0.0.1:2")
    hub._signed_request = Mock(return_value={"ok": True, "instance": "Different"})
    result = hub.send_to_peer(from_being_id="primary", peer_name="Other", thread_id="private", text="Reply")
    assert not result["ok"]
    assert not [r for r in hub._signed_request.call_args_list if r.kwargs.get("payload")]
    result = hub.send_to_peer(from_being_id="primary", peer_name="Other", text="Hello")
    assert result["thread_id"] != "private" and result["turn"] == 1


def test_first_telegram_contact_cannot_replace_concurrent_explicit_pair(home):
    cfg = home.config
    cfg.telegram_bot_token = "111:first"
    cfg.save()
    bridge = TelegramBridge(home)
    bridge._call = Mock(return_value={"result": [
        {"update_id": 42, "message": {"chat": {"type": "private", "id": 123}, "text": "Hi"}}]})
    mutate = cfg.mutate

    def before_claim(fn):
        other = Config.load(cfg.home)
        other.telegram_bot_token = "222:another"
        other.telegram_chat_id = "456"
        other.save()
        return mutate(fn)

    with patch.object(cfg, "mutate", side_effect=before_claim):
        assert bridge.poll_once() == 0
    assert Config.load(cfg.home).telegram_chat_id == "456"
    assert not home.conversation("primary")
    assert not home.store.kv_get("telegram_offset")


@pytest.mark.parametrize("target", ["Nora", "primary", "missing"])
def test_cli_monitor_tick_only_runs_selected_resident(home, target, capsys):
    nora = companion(home)
    for bid in ("primary", nora):
        home.monitors.add_monitor(being_id=bid, kind="system_metric", name="Disk", config={"disk_pct_warn": 0.001})
    rc = cli.main(["--home", str(home.config.home), "monitor", "tick", "--being", target])
    assert rc == (2 if target == "missing" else 0)
    expected = {"Nora": [nora], "primary": ["primary"], "missing": []}[target]
    assert [m["being_id"] for m in home.monitors.list_monitors() if m["last_checked_at"]] == expected
    assert [row["being_id"] for row in home.store.query("SELECT being_id FROM life_signals")] == expected
    home.monitors.tick_due()
    assert all(m["last_checked_at"] for m in home.monitors.list_monitors())


@pytest.mark.parametrize("duration", ["", "DURATION:PT0S\n", "TRANSP:TRANSPARENT\nDURATION:PT1H\n"])
def test_calendar_free_and_point_events_remain_visible_without_false_conflict(home, duration):
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    cal = home.config.home / "events.ics"
    cal.write_text(
        "BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Reminder\n"
        f"DTSTART:{now + timedelta(minutes=80):%Y%m%dT%H%M%SZ}\n{duration}END:VEVENT\n"
        "BEGIN:VEVENT\nUID:b\nSUMMARY:Standup\n"
        f"DTSTART:{now + timedelta(minutes=95):%Y%m%dT%H%M%SZ}\nDURATION:PT30M\nEND:VEVENT\nEND:VCALENDAR\n"
    )
    home.config.connectors_enabled = True
    home.config.calendar_ics_paths = [str(cal)]
    monitor = home.monitors.add_monitor(kind="calendar", name="Schedule")
    home.monitors.run_monitor(monitor, now_utc=now)
    summary = home.connectors.format_calendar_summary(now_utc=now)
    assert "Reminder" in summary["untrusted_text"] and len(summary["events"]) == 2
    assert not summary["conflicts"]
    assert not home.monitors.unconsumed_signals("primary")
    if not duration:
        assert summary["events"][0]["start"] == summary["events"][0]["end"]


@pytest.mark.parametrize("old", ["Work", "Anima"])
def test_late_federation_reply_never_rebinds_retired_thread(home, old):
    cfg = home.config
    cfg.federation_enabled = True
    cfg.federation_token = "test"
    cfg.federation_cooldown_seconds = 0
    hub = home.federation
    hub.add_peer(name="Work", url="http://127.0.0.1:1")
    hub._signed_request = Mock(return_value={"ok": True, "instance": old, "to_being": "primary"})
    sent = hub.send_to_peer(from_being_id="primary", peer_name="Work", text="Hello")
    tid = sent["thread_id"]
    hub.add_peer(name="Work", url="http://127.0.0.1:2")
    inbound = hub.receive_inbox(dict(from_instance=old, from_being_id="primary", thread_id=tid, text="Late"),
                                wake_async=False)
    assert inbound["status_code"] == 409 and not inbound["ok"]
    assert not home.get_being()["wake_requested_at"]
    assert not home.store.query("SELECT id FROM messages WHERE sender_type='peer'")
    assert not hub.send_to_peer(from_being_id="primary", peer_name="Work", thread_id=tid, text="Private")["ok"]
    assert hub._signed_request.call_count == 1


def test_rescan_with_transparent_calendar_entry_cancels_pending_prep(home):
    from pathlib import Path
    add_calendar(home, ("invite", "Calendar hold", 15, 55))
    assert home.get_being()["wake_requested_at"]
    cal = Path(home.config.calendar_ics_paths[0])
    cal.write_text(cal.read_text().replace("END:VEVENT", "TRANSP:TRANSPARENT\nEND:VEVENT"))
    home.monitors.run_monitor_by_id(home.monitors.list_monitors()[0]["id"])
    assert not home.monitors.unconsumed_signals("primary")
    assert not home.get_being()["wake_requested_at"]
    assert "Calendar hold" in home.connectors.format_calendar_summary()["untrusted_text"]


def post_json(home, path, body):
    from anima.web.server import _make_handler
    handler = _make_handler(home, None)
    request = object.__new__(handler)
    request.path = path
    request._check_csrf = lambda: (True, 200, "")
    request._read_json = lambda: (body, 200, "")
    results = []
    request._send_json = lambda data, status=200: results.append((status, data))
    request.do_POST()
    return results[0]


@pytest.mark.parametrize("kind", ["email_triage", "calendar", "peer"])
def test_web_edits_preserve_disabled_state_until_explicit_enable(home, kind):
    nora = companion(home)
    if kind == "peer":
        path, key = "/api/peers", "peer"
        item = {"name": "Other", "url": "http://127.0.0.1:1"}
    else:
        path, key = "/api/monitors", "monitor"
        item = {"being_id": nora, "name": "Alerts", "kind": kind}
    for data in (dict(item, enabled=False), item):
        status, response = post_json(home, path, data)
        assert status == 200 and not response[key]["enabled"]
        assert home.monitors.triage_owner() == "primary"
    assert post_json(home, path, dict(item, enabled="false"))[0] == 400
    assert post_json(home, path, dict(item, enabled=True))[1][key]["enabled"]
    assert home.monitors.triage_owner() == (nora if kind == "email_triage" else "primary")


@pytest.mark.parametrize("value", ["false", None, 1, []])
def test_web_permission_flags_require_json_boolean_before_any_edit(home, value):
    nora = companion(home)
    home.config.email_triage_enabled = False
    mon = home.monitors.add_monitor(being_id=nora, name="Bills", kind="email_triage", enabled=False)
    endpoint = f"/api/monitors/{mon['id']}/toggle"
    assert post_json(home, endpoint, {"enabled": value})[0] == 400
    assert post_json(home, endpoint, {})[0] == 400
    assert home.monitors.triage_owner() == "primary"
    assert post_json(home, "/api/settings", {"email_triage_enabled": value, "life_partner_mode": False})[0] == 400
    assert not home.config.email_triage_enabled and home.config.life_partner_mode


def test_new_pairing_gets_full_delivery_retry_budget(home):
    from urllib.error import HTTPError
    home.config.telegram_bot_token = "111:first"
    home.config.telegram_chat_id = "123"
    with home.store.tx() as c:
        c.execute("INSERT INTO messages(sender_type,sender_id,recipient_type,recipient_id,content,channel,created_at) "
                  "VALUES ('being','primary','creator','creator','Hello','telegram','2026-01-01T00:00:00Z')")
    bridge = TelegramBridge(home)
    bridge._call = Mock(side_effect=[HTTPError("test", 400, "error", {}, None) for _ in range(3)] + [{"result": {}}])
    assert bridge.deliver_pending() == bridge.deliver_pending() == 0
    home.config.telegram_chat_id = "567"
    assert bridge.deliver_pending() == 0
    assert bridge.deliver_pending() == 1
    assert not home.store.query("SELECT key FROM kv WHERE key LIKE 'tg_deliver_fail:%'")


def test_removing_federation_peer_never_reopens_a_retired_dialog(home):
    hub = home.federation
    hub.add_peer(name="Work", url="http://127.0.0.1:1")
    letter = dict(from_instance="Work", from_being_id="primary", thread_id="project", text="Hello", expect_reply=False)
    assert hub.receive_inbox(letter, wake_async=False)["ok"]
    assert hub.remove_peer("Work")
    result = hub.receive_inbox(dict(letter, expect_reply=True), wake_async=False)
    assert not result["ok"] and result["status_code"] == 409
    assert not home.get_being()["wake_requested_at"]


def test_incoming_federation_thread_survives_alias_discovery_on_other_dialog(home):
    home.config.federation_enabled = True
    home.config.federation_token = "test"
    home.config.federation_cooldown_seconds = 0
    hub = home.federation
    hub.add_peer(name="Work", url="http://127.0.0.1:1")
    letter = dict(from_instance="Anima", from_being_id="guest", thread_id="first", text="Hello")
    assert hub.receive_inbox(letter, wake_async=False)["ok"]
    hub._signed_request = Mock(return_value={"ok": True, "instance": "Anima", "to_being": "primary"})
    assert hub.send_to_peer(from_being_id="primary", peer_name="Work", thread_id="other", text="Other")["ok"]
    assert hub.receive_inbox(letter, wake_async=False)["turn"] == 2
    assert hub.send_to_peer(from_being_id="primary", peer_name="Work", thread_id="first", text="Reply")["ok"]
    assert hub._signed_request.call_args.kwargs["payload"]["to_being"] == "guest"


@pytest.mark.parametrize("source", ["cli", "automatic"])
def test_wake_includes_requested_briefing_ahead_of_report_backlog(home, source, capsys):
    for i in range(14):
        home.monitors.record_signal(being_id="primary", category="subagent_done", severity="urgent",
                                    title=f"Report {i}", summary="R" * 1875)
    if source == "cli":
        with patch.object(cli, "_world", return_value=home), patch.object(home, "close"):
            assert cli.cmd_briefing(argparse.Namespace(being="primary", wake=True)) == 0
    else:
        home.config.morning_briefing_enabled = True
        home.proactive.trigger_briefing()
        assert home.step_once()[0]["ok"]
    assert "Morning Briefing Context" in prompt(home)
    assert not home.store.query("SELECT id FROM life_signals WHERE consumed_at IS NULL AND category='briefing'")
    remaining = home.monitors.unconsumed_signals("primary")
    assert len(remaining) >= 13
    assert [r["title"] for r in remaining] == [f"Report {i}" for i in range(14-len(remaining), 14)]
    assert home.get_being()["wake_requested_at"]


@pytest.mark.parametrize("reply", [{}, {"ok": "false"}, {"ok": 1}, {"status": "ok"}])
def test_federation_requires_explicit_confirmation_of_delivery(home, reply):
    home.config.federation_enabled = True
    home.config.federation_token = "test"
    home.config.federation_max_per_hour = 1
    hub = home.federation
    hub.add_peer(name="Work", url="http://127.0.0.1:1")
    hub._signed_request = Mock(return_value=reply)
    result = hub.send_to_peer(from_being_id="primary", peer_name="Work", text="Hello")
    assert result.get("delivery_unknown") and not result["ok"]
    assert not home.store.query("SELECT id FROM messages WHERE recipient_type='peer'")
    assert not hub.send_to_peer(from_being_id="primary", peer_name="Work", text="Hello again")["ok"]
    hub._signed_request.assert_called_once()
    assert not hub.ping_peer("Work")["ok"]


@pytest.mark.parametrize("change", ["TRANSP:TRANSPARENT", "STATUS:CANCELLED"])
@pytest.mark.parametrize("origin", ["available", "offline"])
def test_partial_scan_keeps_missing_appointments_but_respects_explicit_updates(home, change, origin):
    from pathlib import Path
    add_calendar(home, ("first", "Meeting", 10, 55), ("second", "Standup", 20, 35))
    cal = Path(home.config.calendar_ics_paths[0])
    assert len(home.monitors.unconsumed_signals("primary")) == 3
    # A missing feed cannot attest the deletion of its own invite. It
    # cannot keep a deleted invite from the healthy calendar alive either.
    first, second = cal.read_text().split("END:VEVENT\n", 1)
    other = cal.parent / "missing.ics"
    home.config.calendar_ics_paths.append(str(other))
    if origin == "offline":
        other.write_text("BEGIN:VCALENDAR\n" + second)
        cal.write_text(first + "END:VEVENT\nEND:VCALENDAR\n")
        home.monitors.run_monitor_by_id(home.monitors.list_monitors()[0]["id"])
        other.unlink()
    cal.write_text(first + change + "\nEND:VEVENT\nEND:VCALENDAR\n")
    home.monitors.run_monitor_by_id(home.monitors.list_monitors()[0]["id"])
    left = home.monitors.unconsumed_signals("primary")
    assert [(s["category"], s["detail"]["uid"]) for s in left] == (
        [("meeting_prep", "second")] if origin == "offline" else []
    )


@pytest.mark.parametrize("source", ["Work", "Work Station"])
def test_disabled_endpoint_cannot_wake_with_a_shared_federation_token(home, source):
    home.config.federation_enabled = True
    home.config.federation_token = "test"
    hub = home.federation
    peer = dict(name="Work", url="http://127.0.0.1:1")
    hub.add_peer(**peer)
    hub._signed_request = Mock(return_value={"ok": True, "instance": "Work Station", "to_being": "primary"})
    sent = hub.send_to_peer(from_being_id="primary", peer_name="Work", text="Hello")
    hub.add_peer(**peer, enabled=False)
    letter = dict(from_instance=source, text="Hello", thread_id=sent["thread_id"])
    blocked = hub.receive_inbox(letter, wake_async=False)
    assert not blocked["ok"] and blocked["status_code"] == 403
    assert not home.get_being()["wake_requested_at"]
    hub.add_peer(**peer, enabled=True)
    assert hub.receive_inbox(letter, wake_async=False)["turn"] == 2


@pytest.mark.parametrize("change", ["TRANSP:TRANSPARENT", "STATUS:CANCELLED", "unavailable"])
def test_pending_briefing_tracks_partial_scan_and_explicit_calendar_changes(home, change):
    from pathlib import Path
    add_calendar(home, ("demo", "Design meeting", 10, 40))
    home.proactive.trigger_briefing(manual=True)
    file = Path(home.config.calendar_ics_paths[0])
    if change == "unavailable":
        file.unlink()
    else:
        file.write_text(file.read_text().replace("END:VEVENT", change + "\nEND:VEVENT"))
        home.config.calendar_ics_paths.append(str(file.parent / "missing.ics"))
    home.monitors.run_monitor_by_id(home.monitors.list_monitors()[0]["id"])
    assert home.step_once()[0]["ok"]
    first = prompt(home)
    assert "Morning Briefing Context" in first
    if change == "unavailable":
        assert "Calendar unavailable" in first
    else:
        assert "Partial calendar" in first
        assert ("Design meeting" in first) == ("TRANSPARENT" in change)
        assert ("(free)" in first) == ("TRANSPARENT" in change)
        assert "meeting_prep" not in first


@pytest.mark.parametrize("paused", [True, False])
def test_chat_briefing_reaches_first_wake_with_creator_letter_and_report_backlog(home, paused):
    for i in range(14):
        home.monitors.record_signal(being_id="primary", category="subagent_done", severity="urgent",
                                    title=f"Report {i}", summary="R" * 1875)
    home.handle_creator_input("Unread letter", skip_wake=True)
    home.set_paused(paused)
    with patch.object(home, "wake_being_async", side_effect=home.wake_being) as wake:
        assert home.handle_creator_input("/briefing", channel="telegram", wake_async=True)["ok"]
    if paused:
        wake.assert_not_called()
        home.set_paused(False)
        assert home.step_once()[0]["ok"]
    else:
        wake.assert_called_once()
    assert "Morning Briefing Context" in prompt(home) and "Unread letter" in prompt(home)
    assert "trigger: creator" in prompt(home)
    assert not home.store.query("SELECT id FROM life_signals WHERE consumed_at IS NULL AND category='briefing'")


@pytest.mark.parametrize("value", ["false", "true", 1, None])
def test_invalid_config_flag_never_enables_permissions_via_unrelated_save(home, value):
    cfg = home.config
    flags = ("life_partner_mode", "web_enabled", "morning_briefing_enabled", "life_checkin_enabled",
             "connectors_enabled", "email_channel_enabled", "email_triage_enabled", "federation_enabled")
    for flag in flags:
        setattr(cfg, flag, False)
    cfg.save()
    original = json.loads(cfg.config_path.read_text())
    for flag in flags:
        malformed = json.dumps({**original, flag: value})
        cfg.config_path.write_text(malformed)
        cfg.refresh()
        assert getattr(cfg, flag) is False
        assert not cfg.mutate(lambda c: setattr(c, "tts_voice_mode", "always"))["ok"]
        assert cfg.config_path.read_text() == malformed
        with pytest.raises(ValueError, match=flag):
            Config.load(cfg.home)
    cfg.config_path.write_text(json.dumps({**original, "life_partner_mode": True}))
    cfg.refresh()
    assert cfg.life_partner_mode


@pytest.mark.parametrize("change", ["cancel", "move", "exclude"])
@pytest.mark.parametrize("duplicate", [False, True])
def test_partial_recurrence_exception_retires_original_alert(home, change, duplicate):
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    start = now + timedelta(minutes=18)
    date = start.strftime("%Y%m%dT%H%M%SZ")
    home.config.connectors_enabled = True
    file = home.config.home / "events.ics"
    home.config.calendar_ics_paths = [str(file)]
    block = ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:team\nSUMMARY:Daily sync\n"
             f"DTSTART:{date}\nDURATION:PT30M\nRRULE:FREQ=DAILY;COUNT=3\n")
    file.write_text(block + "END:VEVENT\nEND:VCALENDAR\n")
    mon = home.monitors.add_monitor(kind="calendar", name="Schedule")
    home.monitors.run_monitor(mon, now_utc=now)
    assert home.get_being()["wake_requested_at"]
    if duplicate:
        other = file.with_name("copy.ics")
        other.write_text(file.read_text())
        home.config.calendar_ics_paths.append(str(other))
    if change == "exclude":
        block += f"EXDATE:{date}\n"
    else:
        block += f"END:VEVENT\nBEGIN:VEVENT\nUID:team\nRECURRENCE-ID:{date}\n"
        block += "STATUS:CANCELLED\n" if change == "cancel" else f"DTSTART:{now + timedelta(hours=4):%Y%m%dT%H%M%SZ}\n"
    file.write_text(block + "END:VEVENT\nEND:VCALENDAR\n")
    home.config.calendar_ics_paths.append(str(file.parent / "missing.ics"))
    home.monitors.run_monitor(mon, now_utc=now)
    assert not home.monitors.unconsumed_signals("primary")
    assert not home.get_being()["wake_requested_at"]


@pytest.mark.parametrize("change", ["disable", "delete", "edit"])
def test_slow_first_monitor_does_not_dispatch_stale_second_check(home, change):
    monitors = home.monitors
    monitors.add_monitor(kind="system_metric", name="One")
    second = monitors.add_monitor(kind="system_metric", name="Two", config={"disk_pct_warn": 0.001})
    check = monitors._check_system_metric

    def slow(bid, name, cfg, cooldown, still_current, **kw):
        if name == "One":
            if change == "disable":
                monitors.toggle_monitor(second["id"], False)
            elif change == "delete":
                monitors.remove_monitor(second["id"])
            else:
                monitors.add_monitor(kind="system_metric", name="Two", config={"disk_pct_warn": 101})
            return [], {}
        return check(bid, name, cfg, cooldown, still_current, **kw)

    with patch.object(monitors, "_check_system_metric", side_effect=slow) as calls:
        monitors.tick_due()
    assert calls.call_count == (2 if change == "edit" else 1)
    assert not monitors.unconsumed_signals("primary")
    assert not home.get_being()["wake_requested_at"]


@pytest.mark.parametrize("change", ["disable", "delete", "edit", "permission"])
def test_http_monitor_result_cannot_outlive_its_configuration(home, change):
    monitors = home.monitors
    def fetch(*args, **kwargs):
        if change == "disable":
            monitors.toggle_monitor(mon["id"], False)
        elif change == "delete":
            monitors.remove_monitor(mon["id"])
        elif change == "edit":
            monitors.add_monitor(kind="http", name="Status", config={"url": "https://new.example.org/"})
        else:
            home.config.web_enabled = False
        raise TimeoutError("old server")

    with patch("anima.core.monitors._is_public_url", return_value=(True, "")), patch(
        "anima.core.monitors.urllib.request.build_opener", return_value=Mock(open=fetch)
    ):
        mon = monitors.add_monitor(kind="http", name="Status", config={"url": "https://old.example.org/"})
        monitors.tick_due()
    assert not monitors.unconsumed_signals("primary")
    assert not home.get_being()["wake_requested_at"]
    assert not any(m["last_checked_at"] for m in monitors.list_monitors())


@pytest.mark.parametrize("stage", ["probe", "tcp", "auto", "retry"])
def test_overlapping_model_requests_cannot_mix_endpoint_and_credentials(home, stage):
    first, second = "https://first.invalid/v1", "https://second.invalid/v1"
    entered, release = threading.Event(), threading.Event()
    dispatched = []

    def select(endpoint, label):
        def change(cfg):
            cfg.providers["local"] = {"base_url": endpoint, "fallback_urls": ["https://backup.invalid/v1"]}
            cfg.api_keys["local"] = label
        assert home.config.mutate(change)["ok"]

    def wait():
        entered.set()
        assert release.wait(5)

    def models(url, **kwargs):
        if url == first and kwargs["timeout"] == (2.5 if stage == "auto" else 1.5) and stage in ("probe", "auto"):
            wait()
        return [{"id": "test"}]

    def online(url, **kwargs):
        if stage == "tcp" and url == first:
            wait()
        return True

    def send(**kwargs):
        dispatched.append((kwargs["base_url"], kwargs["api_key"]))
        if stage == "retry" and kwargs["base_url"] == first:
            raise ProviderError("temporary", retryable=True)
        return Reply(text="ok")

    def complete():
        try:
            return home.router.complete("local:auto", system="", messages=[], retries=1)
        except ProviderError:
            return None

    with patch("anima.providers.router.list_openai_compat_models", side_effect=models), patch(
        "anima.providers.router._tcp_reachable", side_effect=online
    ), patch("anima.providers.router.complete_openai_compat", side_effect=send), patch(
        "anima.providers.router.time.sleep", side_effect=lambda *a: wait()
    ), ThreadPoolExecutor(1) as pool:
        select(first, "old")
        slow = pool.submit(complete)
        try:
            assert entered.wait(5)
            select(second, "new")
            assert complete().text == "ok"
        finally:
            release.set()
        slow.result()
        assert complete().text == "ok"
    assert dispatched == ([(first, "old")] if stage == "retry" else []) + [(second, "new")] * 2


@pytest.mark.parametrize("consumed", [False, True])
def test_monitor_cooldown_does_not_follow_replaced_url(home, consumed):
    monitors = home.monitors
    def add(url):
        return monitors.add_monitor(kind="http", name="Status: UK", config={"url": url})

    with patch("anima.core.monitors._is_public_url", return_value=(True, "")), patch(
        "anima.core.monitors.urllib.request.build_opener", return_value=Mock(open=Mock(side_effect=HTTPError("", 503, "down", None, None)))
    ):
        old = add("https://first.example/")
        monitors.run_monitor(old)
        if consumed:
            assert home.step_once()[0]["ok"]
        new = add("https://second.example/")
        assert not new["last_alert_at"] and not new["last_checked_at"]
        result = monitors.run_monitor(new)
        assert result["signals"][0]["created"]
        repeated = monitors.run_monitor_by_id(new["id"])
        assert repeated["signals"][0]["deduped"]
    assert [s["detail"]["url"] for s in monitors.unconsumed_signals("primary")] == ["https://second.example/"]


@pytest.mark.parametrize("rename", [True, False])
def test_partial_scan_replaces_known_changed_occurrence_and_its_conflict(home, rename):
    from pathlib import Path
    add_calendar(home, ("a", "One", 10, 40), ("b", "Two", 25, 50))
    file = Path(home.config.calendar_ics_paths[0])
    original = file.read_text()
    ends = [line for line in original.splitlines() if line.startswith("DTEND:")]
    previous = datetime.strptime(ends[0], "DTEND:%Y%m%dT%H%M%SZ")
    new = original.replace(ends[0], f"DTEND:{previous - timedelta(minutes=5):%Y%m%dT%H%M%SZ}")
    file.write_text(new.replace("SUMMARY:One", "SUMMARY:Renamed") if rename else new)
    home.config.calendar_ics_paths.append(str(file.parent / "missing.ics"))
    home.monitors.run_monitor_by_id(home.monitors.list_monitors()[0]["id"])
    left = home.monitors.unconsumed_signals("primary")
    assert len(left) == 3
    assert [s["detail"]["overlap_minutes"] for s in left if s["category"] == "calendar_conflict"] == [10]
    if rename:
        assert all("One" not in s["summary"] for s in left)


@pytest.mark.parametrize("size", [b"RFC822.SIZE 0", b"unavailable"])
def test_empty_imap_entry_versus_missing_size(home, size):
    cfg = home.config
    cfg.email_channel_enabled = True
    cfg.email_imap_host, cfg.email_username = "imap.example.org", "person"
    cfg.email_allowed_senders = ["sender@example.org"]
    conn = Mock()
    conn.response.return_value = ("UIDVALIDITY", [b"1"])

    def fetch(op, *args):
        if op == "SEARCH":
            return "OK", [b"1 2"]
        if args[1] == "(RFC822.SIZE)":
            return "OK", [size if args[0] == "1" else b"RFC822.SIZE 82"]
        assert args[0] == "2"
        return "OK", [(b"", b"From: sender@example.org\r\nSubject: New mail\r\n\r\nHello")]

    conn.uid.side_effect = fetch
    with patch("anima.channels.email_channel.imaplib.IMAP4_SSL", return_value=conn), patch.object(
        cfg, "get_email_password", return_value="dummy"
    ):
        delivered = home.email_channel.poll_once(defer_wake=True)["creator_delivered"]
        assert delivered == int(size != b"unavailable")
        assert not home.email_channel.poll_once(defer_wake=True)["creator_delivered"]
    rows = home.store.query("SELECT value FROM kv WHERE key LIKE 'email_imap_cursor:%'")
    assert [json.loads(r["value"])["last_uid"] for r in rows] == ([2] if delivered else [])


@pytest.mark.parametrize("redirect", [False, True])
def test_report_preserves_resident_files_and_stays_inside_room(home, redirect):
    room = home.config.rooms_dir / "primary"
    room.mkdir(exist_ok=True, parents=True)
    reports = room / "reports"
    if redirect:
        reports.symlink_to(home.config.home, target_is_directory=True)
    else:
        reports.mkdir(exist_ok=True)
    note = reports / "task_1.md"
    note.write_text("Personal notebook")
    report = "a" * 2300 + " conclusion"
    home.router.complete_with_failover.side_effect = [(Reply(text=report), "openai:bg")]
    result = home.subagents.start(being_id="primary", goal="Review notes", run_async=False)
    assert note.read_text() == "Personal notebook"
    if redirect:
        assert not result["report_path"] and home.subagents.get_task(result["id"])["result_summary"] == report
    else:
        assert report in (room / result["report_path"]).read_text()


@pytest.mark.parametrize("action", ["disable", "remove", "replace_in_flight"])
def test_ping_binds_current_peer_instance(home, action):
    home.config.federation_enabled = True
    home.config.federation_token = "test"
    hub = home.federation
    peer = dict(name="Work", url="http://127.0.0.1:1")
    hub.add_peer(**peer)
    def ping(*args, **kwargs):
        if action == "replace_in_flight":
            hub.add_peer(name="Work", url="http://127.0.0.1:2")
        return {"ok": True, "instance": "Work Station"}

    hub._signed_request = ping
    result = hub.ping_peer("Work")
    if action == "replace_in_flight":
        assert not result["ok"] and not hub.get_peer("Work")["last_seen_at"]
        return
    assert result["ok"]
    if action == "disable":
        hub.add_peer(**peer, enabled=False)
    else:
        hub.remove_peer("Work")
    blocked = hub.receive_inbox(dict(from_instance="Work Station", text="Hello"), wake_async=False)
    assert blocked["status_code"] == (403 if action == "disable" else 409)
    assert not home.get_being()["wake_requested_at"]


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("cancelled", [False, True])
def test_calendar_prefers_latest_revision_of_shared_occurrence(home, reverse, cancelled):
    from pathlib import Path
    add_calendar(home, ("same", "Sync", 15, 30))
    first = Path(home.config.calendar_ics_paths[0])
    second = first.with_name("second.ics")
    raw = first.read_text()
    end = next(line for line in raw.splitlines() if line.startswith("DTEND:"))
    extended = datetime.strptime(end, "DTEND:%Y%m%dT%H%M%SZ") + timedelta(minutes=15)
    first.write_text(raw.replace("SUMMARY:Sync", "SUMMARY:Sync\nSEQUENCE:1"))
    status = "\nSTATUS:CANCELLED" if cancelled else ""
    second.write_text(raw.replace("SUMMARY:Sync", f"SUMMARY:Sync\nSEQUENCE:2{status}").replace(
        end, f"DTEND:{extended:%Y%m%dT%H%M%SZ}"))
    home.config.calendar_ics_paths.append(str(second))
    if reverse:
        home.config.calendar_ics_paths.reverse()
    home.monitors.run_monitor_by_id(home.monitors.list_monitors()[0]["id"])
    left = home.monitors.unconsumed_signals("primary")
    assert [s["category"] for s in left] == ([] if cancelled else ["meeting_prep"])
    if not cancelled:
        assert datetime.fromisoformat(left[0]["detail"]["end"]).replace(tzinfo=None) == extended


@pytest.mark.parametrize("in_flight", [False, True])
def test_system_monitor_recreated_with_same_name_has_independent_alerts(home, in_flight):
    monitors = home.monitors
    opts = dict(kind="system_metric", name="Disk: home", config={"disk_pct_warn": 10})
    original = monitors.add_monitor(**opts)

    def replace():
        assert monitors.remove_monitor(original["id"])
        return monitors.add_monitor(**opts)

    def check(_):
        if in_flight:
            replace()
        return Mock(total=100, used=80)

    with patch("anima.core.monitors.shutil.disk_usage", side_effect=check):
        monitors.run_monitor(original)
    if not in_flight:
        assert len(monitors.unconsumed_signals("primary")) == 1
        replace()
    assert not monitors.unconsumed_signals("primary")
    assert not home.get_being()["wake_requested_at"]
    with patch("anima.core.monitors.shutil.disk_usage", return_value=Mock(total=100, used=80)):
        current = monitors.list_monitors()[0]
        assert monitors.run_monitor(current)["signals"][0]["created"]


@pytest.mark.parametrize("offset", [25, 3000, None])
@pytest.mark.parametrize("partial", [False, True])
def test_revision_replaces_master_before_calendar_windowing(home, offset, partial):
    from pathlib import Path
    add_calendar(home, ("shared", "Old sync", 10, 40))
    first = Path(home.config.calendar_ics_paths[0])
    first.write_text(first.read_text().replace("SUMMARY:Old sync", "SEQUENCE:1\nSUMMARY:Old sync"))
    second = first.with_name("revision.ics")
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    when = "STATUS:CANCELLED" if offset is None else (
        f"DTSTART:{now + timedelta(minutes=offset):%Y%m%dT%H%M%SZ}\nDURATION:PT30M")
    second.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:shared\nSEQUENCE:2\n"
                      f"SUMMARY:New sync\n{when}\nEND:VEVENT\nEND:VCALENDAR\n")
    home.config.calendar_ics_paths.append(str(second))
    if partial:
        home.config.calendar_ics_paths.append(str(first.parent / "missing.ics"))
    home.monitors.run_monitor_by_id(home.monitors.list_monitors()[0]["id"])
    left = home.monitors.unconsumed_signals("primary")
    assert [s["detail"]["title"] for s in left if s["category"] == "meeting_prep"] == (
        ["New sync"] if offset == 25 else []
    )
    assert len(left) == int(offset == 25)
    assert bool(home.get_being()["wake_requested_at"]) == (offset == 25)


def test_running_subagent_refreshes_models_before_sharing_tool_output(home):
    home.set_model("openai:bg", role="background", being_id="primary")
    home.set_model("openai:backup", role="fallback", being_id="primary")
    calls = []

    def reply(candidates, **kwargs):
        calls.append(list(candidates))
        if len(calls) == 1:
            home.set_model("ollama:new-local", being_id="primary")
            for role in ("background", "fallback"):
                home.set_model("off", role=role, being_id="primary")
            return tool("list_notes")
        assert any(m["role"] == "tool" for m in kwargs["messages"])
        return Reply(text="Done"), candidates[0]

    home.router.complete_with_failover.side_effect = reply
    result = home.subagents.start(being_id="primary", goal="Review notes", run_async=False)
    assert result["ok"]
    assert calls == [["openai:bg", "openai:main", "openai:backup"], ["ollama:new-local"]]


def test_dream_refreshes_roles_after_summarizing_notes(home):
    home.wake_being("primary")

    def change(*args):
        home.set_model("ollama:new-local", being_id="primary")
        home.set_model("off", role="background", being_id="primary")
        return {"issue_count": 0}

    home.router.complete_with_failover.side_effect = [(Reply(text='{"insights":["Rested"]}'), "ollama:new-local")]
    with patch("anima.memory.dreaming.lint_memory_graph", side_effect=change):
        assert home.dream_being("primary")["consolidated"] == 1
    assert home.router.complete_with_failover.call_args.args[0] == ["ollama:new-local"]


@pytest.mark.parametrize("check", [{}, {"track_change": True}, {"must_contain": "ready"}])
def test_large_healthy_http_response_does_not_trigger_outage(home, check):
    import io
    content = io.BytesIO(b"ready" + b"x" * MAX_WATCHED_BYTES)
    content.status = 200
    content.read = Mock(wraps=content.read)
    with patch("anima.core.monitors.urllib.request.build_opener", return_value=Mock(open=Mock(return_value=content))):
        emitted, state = home.monitors._check_http(
            "primary", "Large page", dict(check, url="http://127.0.0.1:1", allow_private=True),
            {"content_hash": "previous"}, 60,
        )
    assert not emitted and not state["down"] and not home.get_being()["wake_requested_at"]
    if check:
        assert state["error"] and state["content_hash"] == "previous"
    else:
        content.read.assert_not_called()
        assert not state["error"]


@pytest.mark.parametrize("condition", ["empty", "no_credentials", "maildir", "search", "select", "partial", "switched"])
def test_email_preview_distinguishes_incomplete_scan_from_no_bills(home, condition):
    cfg = home.config
    cfg.connectors_enabled = cfg.email_channel_enabled = True
    cfg.email_imap_host, cfg.email_username = "imap.example.org", "person"
    if condition == "maildir":
        cfg.email_maildir_path = str(cfg.home / "missing")
    conn = Mock()
    conn.response.return_value = ("UIDVALIDITY", [b"1"])
    conn.select.return_value = ("NO" if condition == "select" else "OK", [b"2"])

    def fetch(op, *args):
        if op == "SEARCH":
            if condition == "search":
                return "NO", [b"SEARCH failed"]
            return "OK", [b"1 2" if condition in ("partial", "switched") else b""]
        if args[1] == "(RFC822.SIZE)":
            return "OK", [b"RFC822.SIZE 82"]
        if args[0] == "1":
            return "NO", []
        if condition == "switched":
            cfg.email_username = "new-user"
        return "OK", [(b"", b"From: sender@example.org\r\nSubject: Invoice 72\r\n\r\nDue today")]

    conn.uid.side_effect = fetch
    ctx = ToolContext(home.store, home.memory, "primary", None, cfg.rooms_dir, cfg,
                      connectors=home.connectors, monitors=home.monitors)
    with patch("anima.channels.email_channel.imaplib.IMAP4_SSL", return_value=conn), patch.object(
        cfg, "get_email_password", return_value="" if condition == "no_credentials" else "dummy"
    ):
        result = execute_tool(ctx, "connectors", {"action": "email_bills"})
    if condition == "empty":
        assert "No matching" in result
    elif condition == "partial":
        assert "partial" in result.lower() and "Invoice 72" in result
    else:
        assert "unavailable" in result.lower() and "Invoice 72" not in result
    assert not home.store.query("SELECT * FROM kv WHERE key LIKE 'email_imap_cursor:%'")


@pytest.mark.parametrize("outbound", [True, False])
def test_interleaved_federation_topics_preserve_per_topic_turns(home, outbound):
    home.config.federation_enabled = True
    home.config.federation_token = "test"
    home.config.federation_cooldown_seconds = 0
    hub = home.federation
    hub.add_peer(name="Work", url="http://127.0.0.1:1")
    hub._signed_request = Mock(return_value={"ok": True, "instance": "Work", "to_being": "primary"})

    def exchange(tid, text):
        if outbound:
            return hub.send_to_peer(from_being_id="primary", peer_name="Work", text=text, thread_id=tid)
        return hub.receive_inbox(dict(from_instance="Work", thread_id=tid, text=text), wake_async=False)

    assert [exchange(tid, "Question")["turn"] for tid in ("alpha", "alpha", "beta")] == [1, 2, 1]
    result = exchange("alpha", "Thanks!")
    assert result["turn"] == 3
    if not outbound:
        assert result["inferred_closing"] and not result["woke"]
    else:
        assert exchange("", "One more")["turn"] == 4
    assert exchange("beta", "Question")["turn"] == 2


@pytest.mark.parametrize("sequence", [1, 3])
def test_newer_exclusion_retires_moved_exception_but_keeps_other_dates(home, sequence):
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    date = (now + timedelta(minutes=10)).strftime("%Y%m%dT%H%M%SZ")
    moved = (now + timedelta(minutes=20)).strftime("%Y%m%dT%H%M%SZ")
    home.config.connectors_enabled = True
    copy = home.config.home / "events.ics"
    master = home.config.home / "master.ics"
    block = ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:team\nSUMMARY:Daily sync\n"
             f"DTSTART:{date}\nDURATION:PT30M\nRRULE:FREQ=DAILY;COUNT=3\n")
    copy.write_text(block + "SEQUENCE:1\nEND:VEVENT\nBEGIN:VEVENT\nUID:team\n"
                    f"RECURRENCE-ID:{date}\nSEQUENCE:{sequence}\nDTSTART:{moved}\n"
                    "SUMMARY:Moved\nDURATION:PT30M\nEND:VEVENT\nEND:VCALENDAR\n")
    home.config.calendar_ics_paths = [str(copy)]
    mon = home.monitors.add_monitor(kind="calendar", name="Schedule")
    home.monitors.run_monitor(mon, now_utc=now)
    assert home.get_being()["wake_requested_at"]
    master.write_text(block + f"SEQUENCE:2\nEXDATE:{date}\nEND:VEVENT\nEND:VCALENDAR\n")
    home.config.calendar_ics_paths += [str(master), str(master.parent / "missing.ics")]
    home.monitors.run_monitor(mon, now_utc=now)
    events = home.connectors.fetch_calendar_events(hours_ahead=72, now_utc=now)
    assert [e["title"] for e in events] == (["Moved"] if sequence > 2 else []) + ["Daily sync"] * 2
    assert bool(home.get_being()["wake_requested_at"]) == (sequence > 2)


def test_peer_rejection_after_different_topic_preserves_both_turn_counts(home):
    home.config.federation_enabled = True
    home.config.federation_token = "test"
    home.config.federation_cooldown_seconds = 0
    hub = home.federation
    hub.add_peer(name="Work", url="http://127.0.0.1:1")

    def send(tid, text="Hello"):
        return hub.send_to_peer(from_being_id="primary", peer_name="Work", text=text, thread_id=tid)

    def remote(*args, payload, **kwargs):
        if payload["text"] == "Reject":
            assert send("beta")["turn"] == 2
            return {"ok": False, "error": "Rejected"}
        return {"ok": True, "instance": "Work", "to_being": "primary"}

    hub._signed_request = remote
    assert send("alpha")["turn"] == send("beta")["turn"] == 1
    assert not send("alpha", "Reject")["ok"]
    assert send("")["turn"] == 3
    assert send("alpha")["turn"] == 2


@pytest.mark.parametrize("start", [60, 90])
@pytest.mark.parametrize("kind", ["single", "recurring", "override"])
def test_narrow_scan_preserves_out_of_window_conflicts(home, start, kind):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    entries = []
    for i, minutes in enumerate((start - 15, start)):
        date = (now + timedelta(minutes=minutes)).strftime("%Y%m%dT%H%M%SZ")
        ev = f"BEGIN:VEVENT\nUID:team{i}\nSUMMARY:Meeting {i}\nDTSTART:{date}\nDURATION:PT30M\n"
        entries.append(ev + ("RRULE:FREQ=DAILY;COUNT=1\n" if kind != "single" else "") + "END:VEVENT")
        if kind == "override":
            entries.append(ev + f"RECURRENCE-ID:{date}\nEND:VEVENT")
    file = home.config.home / "events.ics"
    file.write_text("BEGIN:VCALENDAR\n" + "\n".join(entries) + "\nEND:VCALENDAR\n")
    home.config.calendar_ics_paths = [str(file)]
    home.config.connectors_enabled = True
    monitors = home.monitors
    wide = monitors.add_monitor(kind="calendar", name="Day", config={"hours_ahead": 36})
    narrow = monitors.add_monitor(kind="calendar", name="Hour", config={"hours_ahead": 1})
    monitors.run_monitor(wide, now_utc=now)
    original = [s["id"] for s in monitors.unconsumed_signals("primary")]
    assert original and home.get_being()["wake_requested_at"]
    monitors.run_monitor(narrow, now_utc=now)
    assert [s["id"] for s in monitors.unconsumed_signals("primary")] == original
    assert home.get_being()["wake_requested_at"]
    assert not any(s["created"] for s in monitors.run_monitor(wide, now_utc=now)["signals"])


@pytest.mark.parametrize("check", [{"track_change": True}, {"must_contain": "ready"}])
def test_truncated_http_response_preserves_monitor_baseline(home, check):
    import io
    from http.client import HTTPResponse
    sock = Mock(makefile=Mock(return_value=io.BytesIO(
        b"HTTP/1.1 200 OK\r\nContent-Length: 12\r\n\r\npart "
    )))
    response = HTTPResponse(sock)
    response.begin()
    with patch("anima.core.monitors.urllib.request.build_opener", return_value=Mock(open=Mock(return_value=response))):
        emitted, state = home.monitors._check_http(
            "primary", "Truncated", dict(check, url="http://127.0.0.1:1", allow_private=True),
            {"content_hash": "previous"}, 60,
        )
    assert not emitted and not state["down"] and not home.get_being()["wake_requested_at"]
    assert state["error"] and state["content_hash"] == "previous"


@pytest.mark.parametrize("early", [False, True])
@pytest.mark.parametrize("matches", [False, True])
@pytest.mark.parametrize("recipient", ["primary", "Nora"])
def test_first_reply_to_unconfirmed_post_verifies_alias_outside_transaction(home, early, matches, recipient):
    home.config.federation_enabled = True
    home.config.federation_token = "test"
    hub = home.federation
    hub.add_peer(name="Other", url="http://127.0.0.1:1")
    letter = dict(from_instance="Lane", thread_id="one", text="Reply",
                  from_being_id="primary" if recipient == "primary" else "companion-1", from_being_name=recipient)
    deliveries = []
    calls = []

    def request(url, token, *, payload, method, **kwargs):
        calls.append((method, home.store.conn.in_transaction))
        if method == "GET":
            return {"ok": True, "instance": "Lane" if matches else "Different"}
        if early:
            deliveries.append(hub.receive_inbox(letter, wake_async=False))
        raise TimeoutError()

    hub._signed_request = request
    result = hub.send_to_peer(from_being_id="primary", peer_name="Other", text="Question",
                              thread_id="one", to_being=recipient)
    assert result["delivery_unknown"]
    if not early:
        deliveries.append(hub.receive_inbox(letter, wake_async=False))
    assert calls == [("POST", False), ("GET", False)]
    if matches:
        assert deliveries[0]["turn"] == 2 and deliveries[0]["ok"]
    else:
        assert deliveries[0]["status_code"] == 409 and not home.get_being()["wake_requested_at"]


@pytest.mark.parametrize("kind", ["calendar", "http"])
def test_slower_check_cannot_rewind_newer_monitor_snapshot(home, kind):
    home.config.connectors_enabled = True
    file = home.config.home / "events.ics"
    file.write_text("BEGIN:VCALENDAR\nEND:VCALENDAR\n")
    home.config.calendar_ics_paths = [str(file)]
    home.config.save()
    cfg = {"url": "http://127.0.0.1:1", "allow_private": True, "track_change": True} if kind == "http" else {}
    mon = home.monitors.add_monitor(kind=kind, name="Watched", config=cfg)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    later = now + timedelta(seconds=30)
    entered, release = threading.Event(), threading.Event()

    def hold():
        entered.set()
        assert release.wait(timeout=10)

    def open_page(*args, **kwargs):
        import io
        first = not entered.is_set()
        if first:
            hold()
        page = io.BytesIO(b"old" if first else b"new")
        page.status = 200
        return page

    def stale_calendar(**kwargs):
        hold()
        return []

    with closing(World(Config.load(home.config.home))) as second, ThreadPoolExecutor(1) as pool, patch.object(
            home.connectors, "fetch_calendar_events", side_effect=stale_calendar
    ), patch("anima.core.monitors.urllib.request.build_opener", return_value=Mock(open=Mock(side_effect=open_page))):
        slow = pool.submit(home.monitors.run_monitor, mon, now_utc=now)
        try:
            assert entered.wait(timeout=5)
            file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Sync\n"
                            f"DTSTART:{later + timedelta(minutes=10):%Y%m%dT%H%M%SZ}\n"
                            "DURATION:PT30M\nEND:VEVENT\nEND:VCALENDAR\n")
            newest = second.monitors.run_monitor(mon, now_utc=later)
        finally:
            release.set()
        old = slow.result()
    assert old["state"].get("skipped") and not newest["state"].get("skipped")
    row = home.monitors.list_monitors()[0]
    assert row["last_checked_at"] == later.isoformat() and row["last_state"] == newest["state"]
    if kind == "calendar":
        assert home.get_being()["wake_requested_at"] and len(home.monitors.unconsumed_signals("primary")) == 1
    else:
        assert not home.monitors.unconsumed_signals("primary")


def test_email_preview_skips_unknown_size_without_downloading_body(home):
    cfg = home.config
    cfg.connectors_enabled = cfg.email_channel_enabled = True
    cfg.email_imap_host, cfg.email_username = "imap.example.org", "person"
    conn = Mock()
    conn.response.return_value = ("UIDVALIDITY", [b"1"])
    conn.uid.side_effect = [("OK", [b"1"]), ("NO", []), ("OK", [(b"", b"Body")])]
    with patch("anima.channels.email_channel.imaplib.IMAP4_SSL", return_value=conn), patch.object(
            cfg, "get_email_password", return_value="dummy"):
        warnings = []
        items = home.email_channel.read_recent_summaries(warnings=warnings)
    assert conn.uid.call_count == 2 and not items and "partial" in str(warnings).lower()


@pytest.mark.parametrize("cancelled", [False, True])
def test_unavailable_newest_feed_cannot_restore_an_old_revision(home, cancelled):
    dt = datetime.now(timezone.utc).replace(microsecond=0)
    cfg = home.config
    cfg.connectors_enabled = True
    feeds = [cfg.home / "old.ics", cfg.home / "new.ics"]
    cfg.calendar_ics_paths = list(map(str, feeds))
    cfg.save()
    for seq, (file, offset) in enumerate(zip(feeds, (45, 10)), 1):
        status = "STATUS:CANCELLED\n" if cancelled and seq == 2 else ""
        file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:team\n"
                        f"SEQUENCE:{seq}\nSUMMARY:Rev {seq}\n{status}"
                        f"DTSTART:{dt + timedelta(minutes=offset):%Y%m%dT%H%M%SZ}\n"
                        "DURATION:PT30M\nEND:VEVENT\nEND:VCALENDAR\n")
    mon = home.monitors.add_monitor(kind="calendar", name="Day")
    home.monitors.run_monitor(mon, now_utc=dt)
    assert bool(home.get_being()["wake_requested_at"]) != cancelled
    feeds[1].unlink()
    with closing(World(Config.load(cfg.home))) as other:
        scan = other.monitors.run_monitor_by_id(mon["id"])
        assert scan["state"]["warnings"]
        left = other.monitors.unconsumed_signals("primary")
        assert [s["detail"]["title"] for s in left] == ([] if cancelled else ["Rev 2"])
        assert bool(other.get_being()["wake_requested_at"]) != cancelled
        assert not other.connectors.fetch_calendar_events(now_utc=dt)


@pytest.mark.parametrize("legacy", [False, True])
def test_telegram_does_not_ack_unknown_offsets_or_repeat_sparse_batch(home, legacy):
    home.set_paused(True)
    cfg = home.config
    cfg.telegram_bot_token, cfg.telegram_chat_id = "111:first", "123"
    cfg.save()
    bridge = TelegramBridge(home)
    if legacy:
        home.store.kv_set("telegram_offset", 902)
    offsets = []
    def query(method, data, **kwargs):
        if method != "getUpdates":
            return {"result": {}}
        offsets.append(data["offset"])
        ids = ([900] if legacy else [700, 900]) if cfg.telegram_bot_token == "111:first" else [700]
        return {"result": [{"update_id": uid, "message": {"chat": {"type": "private", "id": 123},
                           "text": f"{cfg.telegram_bot_token[:3]} message {uid}"}}
                           for uid in ids if uid >= data["offset"]]}

    bridge._call = query
    bridge.poll_once()
    if not legacy:
        for bot in ("222:second", "111:first"):
            cfg.mutate(lambda c: setattr(c, "telegram_bot_token", bot))
            bridge.poll_once()
    letters = [r["content"] for r in home.store.query("SELECT content FROM messages ORDER BY id")]
    assert letters == (["111 message 900"] if legacy else ["111 message 700", "111 message 900", "222 message 700"])
    assert offsets[0] == 0


@pytest.mark.parametrize("restart_count", [True, False])
def test_telegram_stale_cursor_matches_actual_updates_after_clock_change(home, restart_count):
    home.set_paused(True)
    cfg = home.config
    cfg.telegram_bot_token, cfg.telegram_chat_id = "111:first", "123"
    cfg.save()
    bridge = TelegramBridge(home)
    batch = [{"update_id": uid, "message": {"chat": {"type": "private", "id": 123}, "text": f"old {uid}"}}
             for uid in (700, 900)]
    bridge._call = Mock(side_effect=lambda method, data, **kw: {"result": [
        u for u in batch if u["update_id"] >= data["offset"]
    ]} if method == "getUpdates" else {"result": {}})
    bridge.poll_once()
    old = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
    with home.store.tx() as c:
        c.execute("UPDATE kv SET updated_at=?", (old,))
        c.execute("UPDATE messages SET created_at=?", (old,))
    if restart_count:
        batch[:] = [{"update_id": 900, "message": {"chat": {"type": "private", "id": 123}, "text": "new"}}]
    bridge.poll_once()
    bridge.poll_once()
    letters = [r["content"] for r in home.store.query("SELECT content FROM messages ORDER BY id")]
    assert letters == ["old 700", "old 900"] + (["new"] if restart_count else [])


def test_telegram_failure_on_first_update_with_restarted_counter_stays_retryable(home):
    home.set_paused(True)
    cfg = home.config
    cfg.telegram_bot_token, cfg.telegram_chat_id = "111:first", "123"
    cfg.save()
    bridge = TelegramBridge(home)
    home.store.kv_set("telegram_offset_bot", "111")
    home.store.kv_set("telegram_offset:111", 901)
    update = {"update_id": 750, "message": {"chat": {"type": "private", "id": 123}, "text": "retry"}}
    bridge._call = Mock(return_value={"result": [update]})
    with patch.object(bridge, "_handle_updates", side_effect=TimeoutError()):
        with pytest.raises(TimeoutError):
            bridge.poll_once()
    bridge.poll_once()
    assert home.store.query("SELECT content FROM messages") == [{"content": "retry"}]


@pytest.mark.parametrize("text", ["Original", "New letter"])
def test_legacy_telegram_receipt_cannot_hide_different_letter_with_reused_id(home, text):
    home.set_paused(True)
    home.config.telegram_bot_token, home.config.telegram_chat_id = "222:second", "123"
    home.config.save()
    home.handle_creator_input("Original", channel="telegram", telegram_update_id=900, advance_telegram_offset=901)
    bridge = TelegramBridge(home)
    update = {"update_id": 900, "message": {"chat": {"type": "private", "id": 123}, "text": text}}
    bridge._call = Mock(return_value={"result": [update]})
    bridge.poll_once()
    bridge.poll_once()
    letters = [r["content"] for r in home.store.query("SELECT content FROM messages ORDER BY id")]
    assert letters == (["Original", text] if text != "Original" else ["Original"])


@pytest.mark.parametrize("kind", ["photo", "document"])
@pytest.mark.parametrize("changed", [True, False])
def test_legacy_telegram_replay_compares_actual_media_before_writing(home, kind, changed):
    home.config.telegram_bot_token, home.config.telegram_chat_id = "111:first", "123"
    home.set_paused(True)
    bridge = TelegramBridge(home)
    message = {"chat": {"type": "private", "id": 123}}
    message[kind] = [{"file_id": "img"}] if kind == "photo" else {
        "file_id": "note", "file_name": "note.txt", "mime_type": "text/plain"}
    prefix = b"\x89PNG\r\n\x1a\n" if kind == "photo" else b""
    bridge._call = Mock(return_value={"result": [{"update_id": 678, "message": message}]})
    bridge._download_file = Mock(return_value=prefix + b"old")
    assert bridge.poll_once() == 1
    with home.store.tx() as c:
        c.execute("DELETE FROM kv WHERE key LIKE 'telegram_offset_bot' OR key LIKE 'telegram_batch:%'")
    if changed:
        home.config.telegram_bot_token = "222:another"
        bridge._download_file = Mock(return_value=prefix + b"new")
    assert bridge.poll_once() == int(changed)
    assert len(home.conversation("primary")) == 1 + int(changed)
    assert len(list((home.config.home / "media").iterdir())) == 1 + int(changed)


@pytest.mark.parametrize("recipient", ["primary", "companion"])
def test_telegram_reply_to_creator_letter_keeps_original_resident(home, recipient):
    home.config.telegram_bot_token, home.config.telegram_chat_id = "111:first", "123"
    home.set_paused(True)
    bid = companion(home) if recipient == "companion" else "primary"
    original = {"chat": {"type": "private", "id": 123}, "message_id": 15,
                "text": ("@Nora " if recipient == "companion" else "") + "Move old meeting"}
    reply = dict(original, message_id=16, reply_to_message=dict(original, text="Incorrect quote"),
                 text="Actually keep this one")
    for uid, msg in enumerate((original, reply), 100):
        bridge = TelegramBridge(home)
        bridge._call = Mock(return_value={"result": [{"update_id": uid, "message": msg}]})
        bridge.poll_once()
    rows = home.store.query("SELECT content, recipient_id FROM messages ORDER BY id")
    assert [r["recipient_id"] for r in rows] == [bid, bid]
    assert "Move old meeting" in rows[-1]["content"] and "Incorrect quote" not in rows[-1]["content"]


@pytest.mark.parametrize("field", ["DTSTART", "DTEND", "RECURRENCE-ID", "EXDATE"])
def test_unknown_explicit_calendar_timezone_warns_and_preserves_known_slot(home, field):
    dt = datetime.now(timezone.utc).replace(microsecond=0)
    cfg = home.config
    cfg.connectors_enabled = True
    file = cfg.home / "events.ics"
    cfg.calendar_ics_paths = [str(file)]
    mon = home.monitors.add_monitor(kind="calendar", name="Day")
    block = ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:team\nSUMMARY:Sync\n"
             f"DTSTART:{dt + timedelta(minutes=45):%Y%m%dT%H%M%SZ}\n"
             f"DTEND:{dt + timedelta(minutes=55):%Y%m%dT%H%M%SZ}\n")
    file.write_text(block + "END:VEVENT\nEND:VCALENDAR\n")
    home.monitors.run_monitor(mon, now_utc=dt)
    old = home.monitors.unconsumed_signals("primary")[0]["id"]
    date = (dt + timedelta(minutes=10)).strftime("%Y%m%dT%H%M%S")
    other = f"BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:team\nSUMMARY:Sync\nDTSTART:{date}Z\n"
    if field == "DTSTART":
        other = other.replace(f"DTSTART:{date}Z\n", "")
    other += f"{field};TZID=Unknown/Zone:{date}\nEND:VEVENT\nEND:VCALENDAR\n"
    file.write_text(other)
    result = home.monitors.run_monitor(mon, now_utc=dt)
    assert result["state"]["warnings"] and not result["signals"]
    assert [s["id"] for s in home.monitors.unconsumed_signals("primary")] == [old]
    assert not home.get_being()["wake_requested_at"]


@pytest.mark.parametrize("enabled", [False, True])
def test_wake_refreshes_tools_and_guidance_after_external_settings_change(home, enabled):
    def apply(cfg, value):
        cfg.server_mode = cfg.web_enabled = cfg.connectors_enabled = cfg.federation_enabled = value
        cfg.life_partner_mode = value
        cfg.save()

    apply(home.config, not enabled)
    home.federation.add_peer(name="Test Home", url="http://127.0.0.1:1")
    turns = []

    def step(*args, system, tools, **kwargs):
        turns.append(({item["name"] for item in tools}, system))
        if len(turns) == 1:
            apply(Config.load(home.config.home), enabled)
            return tool("list_notes")
        return sleep()

    home.router.complete_with_failover.side_effect = step
    assert home.wake_being("primary")["ok"]
    assert len(turns) == 2
    for (tools, system), expected in zip(turns, [not enabled, enabled]):
        for name in ("run_shell", "web_search", "connectors", "message_peer"):
            assert (name in tools) == expected
        for heading in ("Server Mode (Active)", "Proactive Life Partner & Resourcefulness", "Test Home"):
            assert (heading in system) == expected
        assert "Mica" in system and "Travel" in system


@pytest.mark.parametrize("change", ["calendar_ics_paths", "calendar_ics_urls", "calendar_cli_cmd", "user_timezone"])
def test_removed_calendar_source_cannot_publish_in_flight(home, change):
    from pathlib import Path
    cfg = home.config
    now = datetime.now(timezone.utc)
    cfg.connectors_enabled = True
    file = cfg.home / "events.ics"
    file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Old event\n"
                    f"DTSTART:{now + timedelta(minutes=10):%Y%m%dT%H%M%SZ}\n"
                    "DURATION:PT30M\nEND:VEVENT\nEND:VCALENDAR\n")
    cfg.calendar_ics_paths = [str(file)]
    cfg.save()
    other = Config.load(cfg.home)
    mon = home.monitors.add_monitor(kind="calendar", name="Day")
    read = Path.read_bytes

    def change_source(path, *args, **kwargs):
        result = read(path, *args, **kwargs)
        if path == file:
            settings = dict(calendar_ics_paths=[], calendar_ics_urls=["https://example.invalid/"],
                            calendar_cli_cmd="new-calendar-command", user_timezone="Europe/Madrid")
            setattr(other, change, settings[change])
            other.save()
        return result

    with patch.object(Path, "read_bytes", change_source), patch("anima.tools.connectors._is_public_url",
            return_value=(False, "")), patch("anima.tools.connectors.subprocess.run", side_effect=OSError):
        result = home.monitors.run_monitor(mon)
    assert result["state"].get("skipped") and not result["signals"]
    assert not home.monitors.list_monitors()[0]["last_checked_at"]
    assert not home.monitors.unconsumed_signals("primary") and not home.get_being()["wake_requested_at"]


@pytest.mark.parametrize("cmd", ["skills", "briefing"])
def test_resident_cli_diagnoses_unknown_recipient(home, capsys, cmd):
    assert cli.main(["--home", str(home.config.home), cmd, "--being", "Nobody"]) == 2
    assert "Unknown or ambiguous" in capsys.readouterr().err
    assert not home.store.query("SELECT id FROM life_signals")


def test_init_wake_handles_occupied_resident(home, capsys):
    lock = home._lock_for("primary")
    assert lock.acquire()
    try:
        assert cli.main(["--home", str(home.config.home), "init", "--wake"]) == 0
    finally:
        lock.release()
    result = capsys.readouterr().out
    assert "already_awake" in result and "First waking complete" not in result


@pytest.mark.parametrize("kind", ["calendar", "unconfigured", "missing", "empty"])
def test_monitor_check_distinguishes_empty_from_unavailable(home, kind):
    if kind == "calendar":
        mon = home.monitors.add_monitor(kind=kind, name="Day")
        assert home.monitors.run_monitor(mon)["state"]["skipped"] == "connectors_disabled"
        return
    home.config.email_triage_enabled = True
    inbox = home.config.home / "mail"
    if kind != "unconfigured":
        home.config.email_maildir_path = str(inbox)
    if kind == "empty":
        inbox.mkdir()
    mon = home.monitors.add_monitor(kind="email_triage", name="Inbox")
    state = home.monitors.run_monitor(mon)["state"]["last_poll"]
    assert bool(state.get("skipped")) == (kind == "unconfigured")
    assert bool(state.get("warnings")) == (kind == "missing")


@pytest.mark.parametrize("stage", ["before_write", "write_failed", "text_misnamed", "after_write", "ordinary"])
def test_file_letter_cannot_send_unconfirmed_draft_and_sleep(home, stage):
    file = home.config.rooms_dir / "primary" / "report.txt"
    file.parent.mkdir(exist_ok=True, parents=True)
    file.write_text("Old draft")
    batch = Reply(text="Prepare report", tool_calls=[
        ToolCall(id="w", name="room_file", arguments={"action": "write", "path": file.name, "mode": "replace", "text" if stage == "text_misnamed" else "content": "Final"}),
        ToolCall(id="m", name="message_creator", arguments=dict(text="Report", file_path="./report.txt")),
        sleep()[0].tool_calls[0],
    ])
    home.router.complete_with_failover.side_effect = [(batch, "openai:main"), sleep()]

    def interrupt(kind, data):
        if (stage == "before_write" and kind == "being_thought") or (
                stage == "after_write" and kind == "tool_used" and data["tool"] == "room_file"):
            raise KeyboardInterrupt

    if stage == "write_failed":
        with patch("anima.core.being.BeingRoom.write_file", side_effect=OSError("disk")):
            home.wake_being("primary")
    elif stage in ("ordinary", "text_misnamed"):
        home.wake_being("primary")
    else:
        with patch.object(home, "publish", side_effect=interrupt), pytest.raises(KeyboardInterrupt):
            home.wake_being("primary")
        if stage == "after_write":
            file.write_text("Different draft since restart")
        home.wake_being("primary")
    sent = home.store.query("SELECT content FROM messages WHERE recipient_type='creator'")
    if stage == "ordinary":
        assert file.read_text() == "Final" and sent == [{"content": "Report"}]
        assert home.router.complete_with_failover.call_count == 1
    else:
        assert not sent and home.router.complete_with_failover.call_count == 2
        assert "not sent" in str(home.router.complete_with_failover.call_args.kwargs["messages"]).lower()
        assert "draft" in file.read_text()


@pytest.mark.parametrize("broken", ["DTEND:invalid", "DURATION:invalid", "DTEND:20250101T120000Z"])
def test_invalid_explicit_calendar_end_is_not_an_instant(home, broken):
    from pathlib import Path
    add_calendar(home, ("a", "One", 10, 40), ("b", "Two", 25, 50))
    file = Path(home.config.calendar_ics_paths[0])
    old = [s["id"] for s in home.monitors.unconsumed_signals("primary")]
    raw = file.read_text()
    file.write_text(raw.replace(next(line for line in raw.splitlines() if line.startswith("DTEND:")), broken))
    result = home.monitors.run_monitor_by_id(home.monitors.list_monitors()[0]["id"])
    assert result["state"]["warnings"]
    assert [s["id"] for s in home.monitors.unconsumed_signals("primary")] == old


@pytest.mark.parametrize("excluded", [False, True])
def test_calendar_extra_dates_respect_exclusions_and_are_not_duplicated(home, excluded):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    old = (now - timedelta(days=1)).strftime("%Y%m%dT%H%M%SZ")
    date = (now + timedelta(minutes=15)).strftime("%Y%m%dT%H%M%SZ")
    file = home.config.home / "events.ics"
    omit = f"EXDATE:{date}\n" if excluded else ""
    file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Extra\n"
                    f"DTSTART:{old}\nRDATE:{date},{date}\n{omit}DURATION:PT30M\nEND:VEVENT\n"
                    f"BEGIN:VEVENT\nUID:b\nSUMMARY:Once\nDTSTART:{date}\nDURATION:PT20M\n"
                    "END:VEVENT\nEND:VCALENDAR\n")
    home.config.calendar_ics_paths = [str(file)]
    home.config.connectors_enabled = True
    cal = home.connectors.format_calendar_summary(now_utc=now)
    assert len(cal["events"]) == (1 if excluded else 2)
    assert len(cal["conflicts"]) == int(not excluded)
    assert not cal["warnings"]


@pytest.mark.parametrize("web", [False, True])
def test_failed_settings_write_does_not_restore_removed_values(home, web):
    cfg = home.config
    cfg.telegram_bot_token = "OLD:example"
    cfg.save()
    settings = json.loads(cfg.config_path.read_text())
    del settings["telegram_bot_token"]
    cfg.config_path.write_text(json.dumps(settings))
    cfg.refresh()
    cfg.morning_briefing_time = "08:59"
    with patch("anima.config.os.replace", side_effect=OSError("disk full")):
        if web:
            assert post_json(home, "/api/settings", {"telegram_bot_token": "222:example"})[0] == 500
        else:
            assert not cfg.mutate(lambda c: setattr(c, "telegram_bot_token", "NEW:example"))["ok"]
    assert cfg.mutate(lambda c: setattr(c, "ui_language", "uk"))["ok"]
    saved = json.loads(cfg.config_path.read_text())
    assert "telegram_bot_token" not in saved
    assert saved["morning_briefing_time"] == "08:59"


@pytest.mark.parametrize("duration,elapsed", [("P1D", 23), ("PT24H", 24), ("P1DT2H", 25), ("P1W", 167)])
def test_calendar_nominal_days_follow_local_clock(home, duration, elapsed):
    now = datetime(2026, 3, 6, 16, tzinfo=timezone.utc)
    file = home.config.home / "events.ics"
    file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Weekend\n"
                    "DTSTART;TZID=America/New_York:20260306T120000\nRRULE:FREQ=DAILY;COUNT=2\n"
                    f"DURATION:{duration}\nEND:VEVENT\nEND:VCALENDAR\n")
    home.config.calendar_ics_paths = [str(file)]
    home.config.connectors_enabled = True
    events = home.connectors.fetch_calendar_events(now_utc=now, hours_ahead=48)
    assert len(events) == 2
    assert datetime.fromisoformat(events[1]["end"]) - datetime.fromisoformat(events[1]["start"]) == timedelta(hours=elapsed)


@pytest.mark.parametrize("change", ["remove", "remove_rescan", "replace", "missing"])
def test_calendar_alert_follows_explicit_source_revocation(home, change):
    from pathlib import Path
    add_calendar(home, ("a", "Private day", 10, 40), ("b", "Private event", 25, 50))
    home.proactive.trigger_briefing(manual=True)
    file = Path(home.config.calendar_ics_paths[0])
    if change == "missing":
        file.unlink()
    elif change == "replace":
        new = file.with_name("new.ics")
        new.write_text(file.read_text().replace("Private", "New"))
        home.config.calendar_ics_paths = [str(new)]
        home.monitors.tick_due()
    else:
        home.config.calendar_ics_paths = []
    if change in ("missing", "remove_rescan"):
        home.monitors.run_monitor_by_id(home.monitors.list_monitors()[0]["id"])
    home.wake_being("primary", "pending")
    first = prompt(home)
    assert "Morning Briefing Context" in first and "Travel" in first
    assert ("Private day" in first) == (change == "missing")
    assert ("New day" in first) == (change == "replace")
    assert ("calendar_conflict" in first) == (change in ("missing", "replace"))



@pytest.mark.parametrize("changed", [True, False])
def test_telegram_does_not_substitute_a_new_draft_for_queued_file(home, changed):
    file = home.config.rooms_dir / "primary" / "report.txt"
    file.parent.mkdir(exist_ok=True, parents=True)
    file.write_text("First")
    home.router.complete_with_failover.side_effect = [tool("message_creator", file_path=file.name), sleep()]
    home.wake_being("primary")
    row = home.store.query_one("SELECT id, attachments FROM messages WHERE recipient_type='creator'")
    if changed:
        file.write_text("Other")
    bridge = TelegramBridge(home)
    with patch.object(bridge, "send_document") as send, patch.object(bridge, "_send_notice") as notice:
        for _ in range(2):
            bridge._send_outgoing_attachments("42", "primary", row["attachments"], row["id"])
    assert notice.call_count == int(changed)
    assert send.call_count == int(not changed)
    if not changed:
        assert send.call_args.args[1] == b"First"



def test_removing_one_feed_retains_other_feed_during_outage(home):
    from pathlib import Path
    add_calendar(home, ("a", "Retained day", 10, 40))
    first = Path(home.config.calendar_ics_paths[0])
    second = first.with_name("another.ics")
    second.write_text(first.read_text().replace("Retained", "Revoked").replace("UID:a", "UID:b"))
    home.config.calendar_ics_paths.append(str(second))
    mon = home.monitors.list_monitors()[0]
    home.monitors.run_monitor(mon)
    home.config.calendar_ics_paths = [str(first)]
    first.unlink()
    home.monitors.run_monitor(mon)
    home.wake_being("primary", "pending")
    first = prompt(home)
    assert "Retained day" in first and "Revoked day" not in first and "calendar_conflict" not in first


def test_prep_keys_preserve_distinct_long_uid_on_upgrade(home):
    uid = "a" * 165
    add_calendar(home, (uid + "1", "Standup", 10, 40))
    start = home.monitors.unconsumed_signals("primary")[0]["detail"]["start"]
    with home.store.tx() as c:
        old_key = f"cal_prep:urgent:{start}:Standup:{uid}1"
        c.execute("UPDATE life_signals SET dedup_key=? WHERE category='meeting_prep'", (old_key[:160],))
    file = home.config.home / "test.ics"
    raw = file.read_text()
    event = raw[raw.index("BEGIN:VEVENT"):raw.index("END:VCALENDAR")]
    file.write_text(raw.replace("END:VCALENDAR", event.replace(uid + "1", uid + "2") + "END:VCALENDAR"))
    home.monitors.run_monitor(home.monitors.list_monitors()[0])
    alerts = home.monitors.unconsumed_signals("primary")
    assert sorted(x["detail"]["uid"] for x in alerts if x["category"] == "meeting_prep") == [uid + "1", uid + "2"]


def test_heartbeat_refreshes_pending_briefing_when_replacing_calendar(home):
    from pathlib import Path
    add_calendar(home, ("a", "Private day", 420, 480))
    home.proactive.trigger_briefing(manual=True)
    file = Path(home.config.calendar_ics_paths[0])
    new = file.with_name("new.ics")
    new.write_text(file.read_text().replace("Private", "New"))
    home.config.calendar_ics_paths = [str(new)]
    assert home.step_once()[0]["ok"]
    first = prompt(home)
    assert "New day" in first and "Private day" not in first and "Travel" in first
    assert home.step_once() == []


@pytest.mark.parametrize("hour,labels", [(5, ["01:30 EDT", "01:30 EST"]), (4, ["00:30..01:30 EDT"])])
def test_briefing_shows_both_offsets_when_clocks_change(home, hour, labels):
    now = datetime(2026, 11, 1, 4, tzinfo=timezone.utc)
    home.config.user_timezone = "America/New_York"
    file = home.config.home / "events.ics"
    file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Call\n"
                    f"DTSTART:20261101T{hour:02}3000Z\nDURATION:PT1H\nEND:VEVENT\nEND:VCALENDAR\n")
    home.config.calendar_ics_paths = [str(file)]
    home.config.connectors_enabled = True
    cal = home.connectors.format_calendar_summary(now_utc=now)
    assert all(label in cal["untrusted_text"] for label in labels)


@pytest.mark.parametrize("alias", ["link", "case", "other"])
def test_failed_room_write_matches_actual_file_identity(home, alias):
    file = home.config.rooms_dir / "primary" / "report.txt"
    file.parent.mkdir(exist_ok=True, parents=True)
    file.write_text("Original")
    other = file.with_name("other.txt")
    if alias == "link":
        other.hardlink_to(file)
    elif alias == "case":
        other = file.with_name("REPORT.txt")
        if not other.exists():
            # Exercise the same alias on case-sensitive test volumes.
            other.hardlink_to(file)
    else:
        other.write_text("Separate")
    batch = Reply(tool_calls=[
        ToolCall(id="w", name="room_file", arguments=dict(action="write", path=other.name, content="Final")),
        ToolCall(id="m", name="message_creator", arguments=dict(text="Report", file_path=file.name)),
        sleep()[0].tool_calls[0],
    ])
    home.router.complete_with_failover.side_effect = [(batch, "openai:main"), sleep()]
    with patch("anima.core.being.BeingRoom.write_file", side_effect=OSError("disk")):
        home.wake_being("primary")
    sent = home.store.query("SELECT content FROM messages WHERE recipient_type='creator'")
    assert bool(sent) == (alias == "other")


@pytest.mark.parametrize("action", ["save", "archive", "metadata"])
def test_incomplete_skill_update_keeps_previous_active_playbook(home, action):
    from anima.tools.skills import SkillManager, MAX_SKILL_BYTES
    skills = SkillManager(home.config.rooms_dir, "primary")
    skills.save_skill("travel", content="Original")
    target = skills.skills_dir / "travel.md"
    original = target.read_bytes()
    if action == "metadata":
        with pytest.raises(ValueError):
            skills.save_skill("travel", content="New", tags=["x" * (MAX_SKILL_BYTES * 2)])
    else:
        with patch("anima.tools.skills.os.fsync", side_effect=OSError("disk full")), pytest.raises(OSError):
            if action == "archive":
                skills.archive_skill("travel")
            else:
                skills.save_skill("travel", content="New")
    assert target.read_bytes() == original
    assert list(target.parent.iterdir()) == [target]
    assert skills.list_skills()[0]["slug"] == "travel"


@pytest.mark.parametrize("channel", ["email", "telegram"])
def test_multibyte_attachment_fits_byte_limited_filesystems(home, channel):
    from pathlib import Path
    name = "票" * 80 + ".txt"
    data = b"abc" * 1500
    home.set_paused(True)
    if channel == "email":
        mailbox(home, "creator@example.org", "Original")
        letter = EmailMessage()
        letter["From"] = "creator@example.org"
        letter["Subject"] = "Attached"
        letter["Message-ID"] = "<two@example.org>"
        letter.set_content("My document")
        letter.add_attachment(data, maintype="text", subtype="plain", filename=name)
        (Path(home.config.email_maildir_path) / "another.eml").write_bytes(letter.as_bytes())
        home.email_channel.poll_once(wake_async=False, defer_wake=True)
    else:
        home.config.telegram_chat_id = "123"
        home.config.telegram_bot_token = "111:token"
        bridge = TelegramBridge(home)
        message = {"chat": {"type": "private", "id": 123}, "caption": "file",
                   "document": {"file_id": "doc", "file_name": name, "mime_type": "text/plain"}}
        bridge._call = Mock(return_value={"result": [{"update_id": uid, "message": message} for uid in (12, 13)]})
        bridge._download_file = Mock(return_value=data)
        bridge.poll_once()
    rows = home.conversation("primary")
    assert len(rows) == 2
    docs = [a for row in rows for a in row["attachments"]]
    assert len(docs) == (2 if channel == "telegram" else 1)
    assert len(set(a["room_path"] for a in docs)) == len(docs)
    for att in docs:
        assert att["filename"] == name
        stored = [Path(att["path"]), home.config.rooms_dir / "primary" / att["room_path"]]
        if channel == "telegram":
            stored.append(home.config.rooms_dir / "primary" / att["extracted_room_path"])
        for file in stored:
            assert len(file.name.encode("utf-8")) <= 255
            assert file.suffix == ".txt" and file.read_bytes() == data


@pytest.mark.parametrize("change", ["cancel", "move", "same", "other_date"])
def test_partial_scan_reconciles_detached_event_using_original_slot(home, change):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    def stamp(minutes):
        return (now + timedelta(minutes=minutes)).strftime("%Y%m%dT%H%M%SZ")
    home.config.connectors_enabled = True
    file = home.config.home / "events.ics"
    missing = home.config.home / "other.ics"
    missing.write_text("BEGIN:VCALENDAR\nEND:VCALENDAR\n")
    home.config.calendar_ics_paths = [str(file), str(missing)]
    main = ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:team\nSUMMARY:Daily sync\n"
            f"DTSTART:{stamp(10)}\nDURATION:PT30M\nRRULE:FREQ=DAILY;COUNT=3\nEND:VEVENT\n"
            f"BEGIN:VEVENT\nUID:solo\nSUMMARY:Call\nDTSTART:{stamp(29)}\nDURATION:PT10M\nEND:VEVENT\n")
    instance = f"BEGIN:VEVENT\nUID:team\nRECURRENCE-ID:{stamp(10)}\n"
    moved = f"DTSTART:{stamp(20)}\nSUMMARY:Moved\nDURATION:PT30M\nEND:VEVENT\n"
    file.write_text(main + instance + "SEQUENCE:1\n" + moved + "END:VCALENDAR\n")
    mon = home.monitors.add_monitor(kind="calendar", name="Day")
    home.monitors.run_monitor(mon, now_utc=now)
    assert len(home.monitors.unconsumed_signals("primary")) == 3
    missing.unlink()
    if change == "cancel":
        moved = "STATUS:CANCELLED\nEND:VEVENT\n"
    elif change == "move":
        moved = moved.replace(stamp(20), stamp(180))
    elif change == "other_date":
        moved += instance.replace(stamp(10), stamp(1450)) + "STATUS:CANCELLED\nEND:VEVENT\n"
    file.write_text(main + instance + "SEQUENCE:2\n" + moved + "END:VCALENDAR\n")
    home.monitors.run_monitor(mon, now_utc=now)
    pending = home.monitors.unconsumed_signals("primary")
    keep = change in ("same", "other_date")
    assert len(pending) == (3 if keep else 1)
    assert bool(home.get_being()["wake_requested_at"]) == keep
    assert any("Call" in s["summary"] for s in pending)


@pytest.mark.parametrize("kind", ["cancellation", "briefing", "metric"])
@pytest.mark.parametrize("exit_mode", ["failure", "interrupt", "success"])
def test_scans_during_first_response_survive_failure_and_restart(home, kind, exit_mode):
    from pathlib import Path
    if kind == "metric":
        mon = home.monitors.add_monitor(kind="system_metric", name="Old alert", config={"disk_pct_warn": 0.001})
        home.monitors.run_monitor(mon)
    else:
        add_calendar(home, ("a", "Old alert", 10, 40))
        mon = home.monitors.list_monitors()[0]
        if kind == "briefing":
            home.proactive.trigger_briefing(manual=True)

    def responding(*args, **kwargs):
        assert "Old alert" in kwargs["messages"][0]["text"]
        if kind == "metric":
            home.monitors.remove_monitor(mon["id"])
        else:
            file = Path(home.config.calendar_ics_paths[0])
            file.write_text("BEGIN:VCALENDAR\nEND:VCALENDAR\n")
            home.monitors.run_monitor_by_id(mon["id"])
        assert home.get_being()["status"] == "awake"
        if exit_mode == "failure":
            raise ProviderError("temporary")
        if exit_mode == "interrupt":
            raise KeyboardInterrupt
        return sleep()

    home.router.complete_with_failover.side_effect = responding
    if exit_mode == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            home.wake_being("primary")
    else:
        assert home.wake_being("primary")["ok"] == (exit_mode == "success")
    home.handle_creator_input("Next letter", wake_async=False, skip_wake=True)
    home.router.complete_with_failover.side_effect = sleep
    assert home.wake_being("primary")["ok"]
    first = prompt(home)
    assert "Next letter" in first and "Old alert" not in first
    assert ("Morning Briefing Context" in first) == (kind == "briefing" and exit_mode != "success")
    assert not home.monitors.unconsumed_signals("primary")


@pytest.mark.parametrize("bad_args", ['{"action":"write","path":"report.txt","content":"a "quote""}', "[]", "{}"])
def test_unparseable_room_operation_defers_sending_until_verified(home, bad_args):
    from anima.providers.base import safe_json_loads
    file = home.config.rooms_dir / "primary" / "report.txt"
    file.parent.mkdir(exist_ok=True, parents=True)
    file.write_text("Old draft")
    batch = Reply(tool_calls=[
        ToolCall(id="w", name="room_file", arguments=safe_json_loads(bad_args)),
        ToolCall(id="m", name="message_creator", arguments=dict(text="Report", file_path=file.name)),
        sleep()[0].tool_calls[0],
    ])
    home.router.complete_with_failover.side_effect = [(batch, "openai:main"), sleep()]
    home.wake_being("primary")
    assert not home.store.query("SELECT content FROM messages WHERE recipient_type='creator'")
    assert home.router.complete_with_failover.call_count == 2


@pytest.mark.parametrize("kind", ["document", "existing", "photo", "edited"])
def test_failed_telegram_storage_reuses_only_its_own_downloads(home, kind):
    import sqlite3
    from pathlib import Path
    home.set_paused(True)
    home.config.telegram_chat_id = "123"
    home.config.telegram_bot_token = "111:token"
    bridge = TelegramBridge(home)
    msg = {"chat": {"type": "private", "id": 123}, "caption": "file"}
    payload = b"abc" * 1500
    if kind == "photo":
        payload = b"\x89PNG\r\n\x1a\nmessage"
        msg["photo"] = [{"file_id": "p"}]
    else:
        msg["document"] = {"file_id": "doc", "file_name": "note.txt", "mime_type": "text/plain"}
    bridge._call = Mock(return_value={"result": [{"update_id": 678, "message": msg}]})
    bridge._download_file = Mock(return_value=payload)
    inbox = home.config.rooms_dir / "primary" / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    file = inbox / "note.txt"
    if kind == "existing":
        file.write_bytes(payload)
    with patch.object(home, "handle_creator_input", side_effect=sqlite3.OperationalError("database is locked")):
        with pytest.raises(sqlite3.OperationalError):
            bridge.poll_once()
    if kind == "edited":
        file.write_bytes(b"edited")
    assert bridge.poll_once() == 1
    assert len(home.conversation("primary")) == 1
    att = home.conversation("primary")[0]["attachments"][0]
    assert Path(att["path"]).read_bytes() == payload
    assert len(list((home.config.home / "media").iterdir())) == 1
    if kind != "photo":
        assert (home.config.rooms_dir / "primary" / att["room_path"]).read_bytes() == payload
        if kind in ("existing", "edited"):
            assert att["room_path"] != "inbox/note.txt"
            assert file.read_bytes() == (payload if kind == "existing" else b"edited")
        assert len(list(inbox.iterdir())) == (3 if kind in ("existing", "edited") else 2)


@pytest.mark.parametrize("order", ["normal_first", "urgent_first", "delivered"])
def test_overlapping_monitors_use_strongest_prep_for_one_meeting(home, order):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    file = home.config.home / "events.ics"
    file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:One meeting\n"
                    f"DTSTART:{now + timedelta(minutes=15):%Y%m%dT%H%M%SZ}\n"
                    "DURATION:PT30M\nEND:VEVENT\nEND:VCALENDAR\n")
    home.config.calendar_ics_paths = [str(file)]
    home.config.connectors_enabled = True
    normal = home.monitors.add_monitor(kind="calendar", name="Normal", config={"urgent_prep_minutes": 5})
    urgent = home.monitors.add_monitor(kind="calendar", name="Urgent")
    for mon in ([normal, urgent] if order == "normal_first" else [urgent, normal]):
        home.monitors.run_monitor(mon, now_utc=now)
        if order == "delivered" and mon == urgent:
            home.wake_being("primary", "pending")
    if order != "delivered":
        home.wake_being("primary", "pending")
    assert prompt(home).count("One meeting") == 1
    assert "URGENT" in prompt(home)
    assert not home.monitors.unconsumed_signals("primary")


@pytest.mark.parametrize("case", ["unsupported", "mixed", "malformed"])
def test_web_rejected_attachment_cannot_become_a_successful_empty_letter(home, case):
    import base64
    home.set_paused(True)
    images = [{"data_b64": base64.b64encode(b"GIF89atest").decode()}]
    if case == "mixed":
        images.insert(0, {"data_b64": base64.b64encode(b"\x89PNG\r\n\x1a\nimage").decode()})
    if case == "malformed":
        images = [{"data_b64":"!!!"}]
    status, data = post_json(home, "/api/message", {"text": "[Image attached]", "images": images,
                                                     "require_all_images": case == "mixed"})
    assert status == 400 and not data["ok"]
    assert not home.conversation("primary") and not list((home.config.home / "media").glob("*"))


def test_cyrillic_display_names_resolve_without_ambiguous_delivery(home):
    first = create_being_record(home.store, kind="companion", name="Нора", model="openai:main")
    assert home.get_being("НОРА")["id"] == first["id"]
    create_being_record(home.store, kind="companion", name="нора", model="openai:main")
    assert home.get_being("Нора") is None
    assert home.get_being(first["id"])["id"] == first["id"]


def test_cyrillic_peer_edit_cannot_create_a_second_route_or_reenable(home):
    hub = home.federation
    a = hub.add_peer(name="Київ", url="http://127.0.0.1:12", enabled=False)
    b = hub.add_peer(name="КИЇВ", url=a["url"])
    assert b["id"] == a["id"] and not b["enabled"]
    assert hub.get_peer("київ")["id"] == a["id"] and len(hub.list_peers()) == 1


@pytest.mark.parametrize("kind", ["document", "fallback", "text"])
def test_telegram_retry_stays_bound_to_original_named_resident(home, kind):
    import sqlite3
    initial = companion(home)
    home.set_paused(True)
    home.config.telegram_chat_id = "123"
    home.config.telegram_bot_token = "111:token"
    message = {"chat": {"type": "private", "id": 123}, "caption": "@Nora Confidential"}
    if kind != "text":
        message["document"] = {"file_id": "doc", "file_name": "note.txt", "mime_type": "text/plain"}
    else:
        message["text"] = message.pop("caption")
    update = {"update_id": 678, "message": message}
    def start():
        bridge = TelegramBridge(home)
        bridge._call = Mock(return_value={"result": [update]})
        bridge._download_file = Mock(return_value=b"private")
        return bridge
    with patch.object(home, "handle_creator_input", side_effect=sqlite3.OperationalError("locked")):
        with pytest.raises(sqlite3.OperationalError):
            start().poll_once()
    with home.store.tx() as c:
        c.execute("UPDATE beings SET name='New name' WHERE id=?", (initial,))
    second = companion(home)
    if kind == "fallback":
        assert start()._deliver_without_attachment(update, "unavailable")
    else:
        assert start().poll_once() == 1
    assert not home.conversation(second)
    assert not list((home.config.rooms_dir / second).rglob("note.txt"))
    assert "Confidential" in home.conversation(initial)[0]["content"]


@pytest.mark.parametrize("floating", [True, False])
def test_timezone_change_recalculates_pending_alert_before_heartbeat(home, floating):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    file = home.config.home / "events.ics"
    suffix = "" if floating else "Z"
    file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Meeting\n"
                    f"DTSTART:{now + timedelta(minutes=15):%Y%m%dT%H%M%S}{suffix}\n"
                    "DURATION:PT30M\nEND:VEVENT\nEND:VCALENDAR\n")
    home.config.calendar_ics_paths = [str(file)]
    home.config.connectors_enabled = True
    home.config.save()
    mon = home.monitors.add_monitor(kind="calendar", name="Calendar", interval_minutes=60)
    home.monitors.run_monitor(mon, now_utc=now)
    assert home.get_being()["wake_requested_at"]
    other = Config.load(home.config.home)
    other.user_timezone = "America/Los_Angeles"
    other.save()
    result = home.step_once()
    assert len(result) == int(not floating)
    if not floating:
        from zoneinfo import ZoneInfo
        local = (now + timedelta(minutes=15)).astimezone(ZoneInfo(other.user_timezone))
        assert local.strftime("%Y-%m-%d %H:%M %Z") in prompt(home)
    assert not home.monitors.unconsumed_signals("primary")


@pytest.mark.parametrize("change", ["disabled", "sender", "server", "user", "port", "unchanged", "mid_login", "legacy"])
def test_email_approval_bound_to_reviewed_sender(home, change):
    cfg = home.config
    cfg.email_smtp_host = "smtp.example.org"
    cfg.email_address = "old@example.org"
    cfg.email_username = "work"
    cfg.save()
    payload = {"to": "to@example.org", "subject": "Draft", "body": "Hello", "from": "spoofed@example.org"}
    item = home.approvals.create(being_id="primary", action_type="send_email", summary="Letter", payload=payload)
    other = Config.load(cfg.home)
    if change == "sender":
        other.email_address = "new@example.org"
    elif change == "server":
        other.email_smtp_host = "smtp.other.example.org"
    elif change == "disabled":
        other.email_smtp_host = ""
        other.email_address = ""
    elif change == "user":
        other.email_username = "other"
    elif change == "port":
        other.email_smtp_port = 2525
    elif change == "legacy":
        del payload["from"]
        with home.store.tx() as c:
            c.execute("UPDATE pending_approvals SET payload=?", (json.dumps(payload),))
    other.save()
    def login(*args):
        if change == "mid_login":
            other.email_address = "new@example.org"
            other.save()
    with patch("smtplib.SMTP") as smtp, patch.object(Config, "get_email_password", return_value="hidden"):
        smtp.return_value.login.side_effect = login
        status, response = post_json(home, f"/api/approvals/{item['id']}/approve", {})
        assert smtp.return_value.send_message.call_count == int(change == "unchanged")
        assert smtp.call_count == int(change in ("unchanged", "mid_login"))
        assert status == (200 if change == "unchanged" else 400)
        assert response["status"] == ("executed" if change == "unchanged" else "failed")
        assert "hidden" not in str(response)
    preview = home.approvals.format_payload_preview(item)
    assert "old@example.org" in preview and "spoofed" not in preview and "hidden" not in preview


def test_web_image_accepted_at_limit_reaches_initial_and_later_views(home):
    import base64
    from anima.tools.documents import MAX_STATIC_IMAGE_BYTES
    payload = b"\x89PNG\r\n\x1a\n".ljust(MAX_STATIC_IMAGE_BYTES, b"x")
    encoded = base64.b64encode(payload).decode("ascii")
    status, result = post_json(home, "/api/message", {"text": "See", "async": False, "require_all_images": True,
                                                     "images": [{"data_b64": encoded}]})
    assert status == 200 and result["ok"]
    first = home.router.complete_with_failover.call_args.kwargs["messages"][0]
    assert len(first.get("images", [])) == 1
    ctx = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config)
    execute_tool(ctx, "view_message_image", {"message_id": result["message_id"]})
    assert ctx.pending_images and ctx.pending_images[0]["data_b64"] == encoded


@pytest.mark.parametrize("when", ["before_parse", "after_parse"])
def test_distinct_calendar_monitors_cannot_erase_newer_scan(home, when):
    from pathlib import Path
    from threading import Event
    now = datetime.now(timezone.utc).replace(microsecond=0)
    file = home.config.home / "events.ics"
    file.write_text("BEGIN:VCALENDAR\nEND:VCALENDAR\n")
    home.config.calendar_ics_paths = [str(file)]
    home.config.connectors_enabled = True
    home.config.save()
    old = home.monitors.add_monitor(kind="calendar", name="Slow")
    new = home.monitors.add_monitor(kind="calendar", name="New")
    started, release = Event(), Event()
    read, fetch = Path.read_bytes, home.connectors.fetch_calendar_events

    def hold():
        started.set()
        assert release.wait(8)

    def slow(path, *args, **kwargs):
        data = read(path, *args, **kwargs)
        if path == file and when == "before_parse" and not started.is_set():
            hold()
        return data

    def delayed(**kwargs):
        events = fetch(**kwargs)
        if when == "after_parse":
            hold()
        return events

    with closing(World(Config.load(home.config.home))) as second, ThreadPoolExecutor(1) as pool, patch.object(
            Path, "read_bytes", slow), patch.object(home.connectors, "fetch_calendar_events", side_effect=delayed):
        future = pool.submit(home.monitors.run_monitor, old, now_utc=now)
        try:
            assert started.wait(5)
            file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Sync\nSEQUENCE:2\n"
                            f"DTSTART:{now + timedelta(minutes=15):%Y%m%dT%H%M%SZ}\n"
                            "DURATION:PT30M\nEND:VEVENT\nEND:VCALENDAR\n")
            second.monitors.run_monitor(new, now_utc=now)
            revisions = home.store.kv_get("calendar_revisions")
        finally:
            release.set()
        future.result()
    assert home.store.kv_get("calendar_revisions") == revisions
    assert len(home.monitors.unconsumed_signals("primary")) == 1
    assert home.get_being()["wake_requested_at"]


@pytest.mark.parametrize("window", [5, 60])
def test_less_sensitive_monitor_updates_details_without_downgrading_pending_meeting(home, window):
    from pathlib import Path
    add_calendar(home, ("a", "Standup", 15, 40))
    file = Path(home.config.calendar_ics_paths[0])
    file.write_text(file.read_text().replace("END:VEVENT", "LOCATION:New room\nEND:VEVENT"))
    other = home.monitors.add_monitor(kind="calendar", name="Other",
                                      config={"meeting_prep_minutes": window, "urgent_prep_minutes": 5})
    home.monitors.run_monitor(other)
    pending = home.monitors.unconsumed_signals("primary")
    assert len(pending) == 1 and pending[0]["severity"] == "urgent"
    assert "New room" in pending[0]["summary"] and home.get_being()["wake_requested_at"]


def test_a_meeting_that_moves_and_comes_back_while_she_is_awake_is_told_each_time(home):
    from pathlib import Path
    add_calendar(home, ("a", "Dentist", 20, 50))
    file = Path(home.config.calendar_ics_paths[0])
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    early, late = (f"{now + timedelta(minutes=minutes):%Y%m%dT%H%M%SZ}" for minutes in (20, 25))
    moves = iter([(early, late), (late, early), ("", "")])  # and the next heartbeat looks again

    def model(*args, messages, **kwargs):
        move = next(moves, None)
        if not move:
            return sleep()
        file.write_text(file.read_text().replace(*move))
        home.monitors.run_monitor(home.monitors.list_monitors()[0])
        return Reply(tool_calls=[ToolCall(id="n", name="list_notes", arguments={})]), "openai:main"

    home.router.complete_with_failover.side_effect = model
    home.wake_being("primary", "urgent_signal")
    told = [turn["text"] for turn in home.router.complete_with_failover.call_args.kwargs["messages"] if turn["role"] == "user"]
    starts = [f"{now + timedelta(minutes=minutes):%H:%M}" for minutes in (20, 25, 20)]
    assert len(told) == 3 and all("Dentist" in text and start in text for text, start in zip(told, starts))


@pytest.mark.parametrize("edited", [True, False])
def test_maildir_retry_keeps_room_edits_and_reuses_original_copy(home, edited):
    from pathlib import Path
    import sqlite3
    mailbox(home, "creator@example.org", "Original")
    msg = EmailMessage()
    msg["From"] = "creator@example.org"
    msg["Subject"] = "Attached"
    msg["Message-ID"] = "<one@example.org>"
    msg.set_content("My document")
    msg.add_attachment(b"first", maintype="text", subtype="plain", filename="notes.txt")
    (Path(home.config.email_maildir_path) / "test.eml").write_bytes(msg.as_bytes())
    # Inject after the file exists but before the message transaction commits.
    from anima.tools.documents import publish_downloads

    inbox = home.config.rooms_dir / "primary" / "inbox"

    def interrupt(files, **kwargs):
        publish_downloads(files, **kwargs)
        file, = inbox.iterdir()
        assert file.read_bytes() == b"first"
        if edited:
            file.write_bytes(b"private edit")
        raise sqlite3.OperationalError("locked")

    with patch("anima.core.world.publish_downloads", side_effect=interrupt):
        with pytest.raises(sqlite3.OperationalError):
            home.email_channel.poll_once(wake_async=False, defer_wake=True)
    assert not home.store.query("SELECT * FROM messages")
    assert not home.store.query("SELECT * FROM kv WHERE key LIKE 'email%seen:%'")
    assert [f.read_bytes() for f in inbox.iterdir()] == ([b"private edit"] if edited else [])
    home.email_channel.poll_once(wake_async=False, defer_wake=True)
    assert sorted(f.read_bytes() for f in inbox.iterdir()) == ([b"first", b"private edit"] if edited else [b"first"])
    att = home.conversation("primary")[0]["attachments"][0]
    assert Path(att["path"]).read_bytes() == b"first"
    assert len(list(inbox.iterdir())) == (2 if edited else 1)


@pytest.mark.parametrize("restore", ["partial", "newer", "complete"])
def test_partial_mirror_preserves_excluded_slot_without_hiding_next_day(home, restore):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    first = (now - timedelta(days=1) + timedelta(minutes=15)).strftime("%Y%m%dT%H%M%SZ")
    date = (now + timedelta(minutes=15)).strftime("%Y%m%dT%H%M%SZ")
    main, copy = home.config.home / "events.ics", home.config.home / "mirror.ics"
    block = ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Call\nSEQUENCE:2\n"
             f"DTSTART:{first}\nDURATION:PT30M\nRRULE:FREQ=DAILY;COUNT=4\n")
    tail = "END:VEVENT\nEND:VCALENDAR\n"
    main.write_text(block + f"EXDATE:{date}\n" + tail)
    copy.write_text(block + tail)
    home.config.calendar_ics_paths = [str(main), str(copy)]
    home.config.connectors_enabled = True
    home.config.save()
    mon = home.monitors.add_monitor(kind="calendar", name="Day")
    home.monitors.run_monitor(mon, now_utc=now)
    assert not home.monitors.unconsumed_signals("primary")
    main.unlink()
    if restore == "newer":
        copy.write_text(block.replace("SEQUENCE:2", "SEQUENCE:3") + tail)
    if restore == "complete":
        main.write_text(block + tail)
    with closing(World(Config.load(home.config.home))) as again:
        state = again.monitors.run_monitor(mon, now_utc=now)["state"]
        assert state["events_seen"] == (1 if restore == "partial" else 2)
        assert bool(again.get_being()["wake_requested_at"]) == (restore != "partial")


def test_telegram_locked_message_write_is_never_charged_as_bad_input(home):
    import sqlite3
    home.set_paused(True)
    home.config.telegram_chat_id = "123"
    home.config.telegram_bot_token = "111:token"
    bridge = TelegramBridge(home)
    msg = {"chat": {"type": "private", "id": 123}, "text": "@primary Locked"}
    def fetch(method, payload, **kw):
        if method != "getUpdates" or payload.get("offset", 0) > 211:
            return {"result": []}
        return {"result": [{"update_id": 211, "message": msg}]}
    bridge._call = fetch
    with patch.object(home, "handle_creator_input", side_effect=sqlite3.OperationalError("locked")):
        for _ in range(5):
            with pytest.raises(sqlite3.OperationalError):
                bridge.poll_once()
    assert bridge.poll_once() == 1
    assert home.conversation("primary")[0]["content"] == "Locked"
    assert bridge.poll_once() == 0


@pytest.mark.parametrize("role,field", [("primary", "default_model"), ("background", "background_model"),
                                        ("fallback", "fallback_model")])
def test_global_model_switch_rejects_partial_database_write(home, role, field):
    import sqlite3
    companion(home)
    home.config.save()
    before = getattr(Config.load(home.config.home), field)
    col = "model" if role == "primary" else field
    residents = home.list_beings()
    with home.store.tx() as c:
        c.execute(f"CREATE TRIGGER reject_model BEFORE UPDATE OF {col} ON beings WHEN NEW.id!='primary' "
                  "BEGIN SELECT RAISE(ABORT,'no space'); END")
    with pytest.raises(sqlite3.DatabaseError):
        home.set_model("openai:other", role=role)
    assert getattr(Config.load(home.config.home), field) == getattr(home.config, field) == before
    assert home.list_beings() == residents


def test_overlapping_global_model_changes_agree_with_new_resident_defaults(home):
    from threading import Event
    companion(home)
    home.config.save()
    entered, release, started = Event(), Event(), Event()
    save = home.config.mutate

    def slow(fn):
        result = save(fn)
        entered.set()
        assert release.wait(5)
        return result

    with closing(World(Config.load(home.config.home))) as second, ThreadPoolExecutor(2) as pool, patch.object(
            home.config, "mutate", side_effect=slow):
        first = pool.submit(home.set_model, "openai:a")
        assert entered.wait(5)
        def switch():
            started.set()
            return second.set_model("openai:b")
        other = pool.submit(switch)
        try:
            assert started.wait(5)
            from concurrent.futures import wait
            wait([other], timeout=0.15)
        finally:
            release.set()
        first.result()
        other.result()
    assert {b["model"] for b in home.list_beings()} == {Config.load(home.config.home).default_model} == {"openai:b"}

def test_model_change_rolls_back_after_failed_commit(home):
    before = home.config.default_model

    def reject_once(action, arg, *args):
        if action == sqlite3.SQLITE_TRANSACTION and arg == "COMMIT" and home.config.default_model != before:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    home.store.conn.set_authorizer(reject_once)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            home.set_model("openai:other")
    finally:
        home.store.conn.set_authorizer(lambda *args: sqlite3.SQLITE_OK)  # None needs Python 3.11
    assert home.get_being()["model"] == home.config.default_model == before
    assert Config.load(home.config.home).default_model == before


@pytest.mark.parametrize("crash", ["before_commit", "after_commit", "manual_edit"])
def test_restart_after_model_change_keeps_committed_defaults(home, crash):
    import subprocess
    import sys
    companion(home)
    before = home.config.default_model
    result = subprocess.run([sys.executable, "-c", """
import os, sys
from anima.config import Config
from anima.core.world import World
world = World(Config.load(sys.argv[1]))
mutate = world.config.mutate
def interrupt(fn):
    assert mutate(fn)["ok"]
    if sys.argv[2] == "after_commit":
        world.store.after_commit(lambda: os._exit(51))
        return {"ok": True}
    os._exit(51)
world.config.mutate = interrupt
world.set_model("openai:new")
""", str(home.config.home), crash], timeout=15)
    assert result.returncode == 51
    config = Config.load(home.config.home)
    assert config.default_model == "openai:new"
    if crash == "manual_edit":
        config.default_model = "openai:later"
        config.save()
    with closing(World(Config.load(home.config.home))) as again:
        expected = {"before_commit": before, "after_commit": "openai:new", "manual_edit": "openai:later"}
        assert again.config.default_model == Config.load(home.config.home).default_model == expected[crash]
        assert {b["model"] for b in again.list_beings()} == (
            {"openai:new"} if crash == "after_commit" else {before, "openai:nora"}
        )

@pytest.mark.parametrize("exception", ["cancel", "move", "new", "stale"])
@pytest.mark.parametrize("master_seq", [2, 3])
def test_missing_detached_mirror_only_suppresses_its_own_slot(home, exception, master_seq):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    def stamp(minutes):
        return (now + timedelta(minutes=minutes)).strftime("%Y%m%dT%H%M%SZ")
    cfg = home.config
    cfg.connectors_enabled = True
    main, other = cfg.home / "events.ics", cfg.home / "exceptions.ics"
    cfg.calendar_ics_paths = [str(main), str(other)]
    cfg.save()
    master = ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Daily\nSEQUENCE:2\n"
              f"DTSTART:{stamp(10)}\nDURATION:PT30M\nRRULE:FREQ=DAILY;COUNT=4\nEND:VEVENT\n")
    tail = "END:VCALENDAR\n"
    main.write_text(master + tail)
    detached = f"BEGIN:VEVENT\nUID:a\nRECURRENCE-ID:{stamp(1450)}\n"
    old = "STATUS:CANCELLED\n" if exception == "cancel" else f"DTSTART:{stamp(1460)}\nSUMMARY:Moved\n"
    other.write_text("BEGIN:VCALENDAR\n" + detached + "SEQUENCE:4\n" + old + "END:VEVENT\n" + tail)
    mon = home.monitors.add_monitor(kind="calendar", name="Day")
    home.monitors.run_monitor(mon, now_utc=now)
    assert home.get_being()["wake_requested_at"]
    other.unlink()
    more = detached.replace(stamp(1450), stamp(10)) + "STATUS:CANCELLED\nSEQUENCE:3\nEND:VEVENT\n"
    if exception in ("new", "stale"):
        seq = 5 if exception == "new" else 3
        more += detached + f"SEQUENCE:{seq}\nDTSTART:{stamp(1470)}\nSUMMARY:Other\nEND:VEVENT\n"
    main.write_text(master.replace("SEQUENCE:2", f"SEQUENCE:{master_seq}") + more + tail)
    with closing(World(Config.load(cfg.home))) as again:
        again.monitors.run_monitor(mon, now_utc=now)
        assert not again.get_being()["wake_requested_at"]
        assert not again.monitors.unconsumed_signals("primary")
        events = again.connectors.fetch_calendar_events(hours_ahead=96, now_utc=now)
        assert [e["title"] for e in events] == (["Other"] if exception == "new" else []) + ["Daily"] * 2


def test_slow_briefing_read_cannot_reset_calendar_revision_cache(home):
    from pathlib import Path
    from threading import Event
    now = datetime.now(timezone.utc).replace(microsecond=0)
    dt = (now + timedelta(minutes=15)).strftime("%Y%m%dT%H%M%SZ")
    cfg = home.config
    cfg.connectors_enabled = True
    main, copy = cfg.home / "events.ics", cfg.home / "mirror.ics"
    cfg.calendar_ics_paths = [str(copy), str(main)]
    cfg.save()
    event = (f"BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Call\nSEQUENCE:2\nDTSTART:{dt}\n"
             "DURATION:PT30M\nEND:VEVENT\nEND:VCALENDAR\n")
    main.write_text(event)
    copy.write_text(event)
    started, release = Event(), Event()
    read = Path.read_bytes
    def delayed(path, *args, **kwargs):
        data = read(path, *args, **kwargs)
        if path == main and not started.is_set():
            started.set()
            assert release.wait(5)
        return data
    with closing(World(Config.load(cfg.home))) as other, ThreadPoolExecutor(1) as pool, patch.object(
            Path, "read_bytes", delayed):
        task = pool.submit(other.connectors.fetch_calendar_events, now_utc=now)
        try:
            assert started.wait(5)
            main.write_text(event.replace("SEQUENCE:2", "SEQUENCE:3\nSTATUS:CANCELLED"))
            assert not home.connectors.fetch_calendar_events(now_utc=now)
        finally:
            release.set()
        task.result()
    main.unlink()
    mon = home.monitors.add_monitor(kind="calendar", name="Schedule")
    home.monitors.run_monitor(mon, now_utc=now)
    assert not home.get_being()["wake_requested_at"]
    assert not home.connectors.fetch_calendar_events(now_utc=now)

@pytest.mark.parametrize("confirm", [True, False])
@pytest.mark.parametrize("earlier_build", [True, False])  # it sends no ID, so its new name has to be verified
def test_renamed_primary_can_continue_peer_thread_only_after_verification(home, confirm, earlier_build):
    from anima.core.being import update_being_identity
    with closing(World(Config(home=home.config.home / "other", default_model="openai:main"))) as other:
        other.ensure_initialized(primary_name="Lane")
        seen = []
        for local, remote, alias in ((home, other, "Lane"), (other, home, "Mica")):
            local.config.federation_enabled = True
            local.config.federation_token = "test"
            local.config.federation_cooldown_seconds = 0
            local.set_paused(True)
            local.federation.add_peer(name=alias, url="http://127.0.0.1:1")

            def transport(*args, target=remote, payload, method, **kwargs):
                if method == "GET":
                    seen.append(target.federation.instance_name())
                    answer = identity(target) if confirm else {"ok": True, "instance": "Unexpected", "instance_id": "0" * 32}
                else:
                    if earlier_build:
                        del payload["from_instance_id"]
                    answer = target.federation.receive_inbox(payload, wake_async=False)
                if earlier_build:
                    answer.pop("instance_id", None)
                return answer

            local.federation._signed_request = transport

        def send(world, name):
            return world.federation.send_to_peer(from_being_id="primary", peer_name=name, text="Hello", thread_id="one")
        assert send(home, "Lane")["remote"]["turn"] == 1
        if not earlier_build and not confirm:  # another home has taken this address
            assert "does not match this thread" in send(other, "Mica")["error"]
            return
        assert send(other, "Mica")["remote"]["turn"] == 2
        update_being_identity(home.store, "primary", section="name", value="Mila")
        response = send(home, "Lane")
        assert seen == (["Mila"] if earlier_build else ["Mica"])
        assert response["ok"] == confirm
        if confirm:
            assert response["remote"]["turn"] == 3
            assert send(other, "Mica")["remote"]["turn"] == 4
        else:
            assert len(other.store.query("SELECT id FROM messages WHERE sender_type='peer'")) == 1

@pytest.mark.parametrize("action", ["calendar_upcoming", "meeting_prep", "calendar_conflicts"])
def test_connector_calendar_pagination_reaches_every_event(home, action):
    now = datetime.now(timezone.utc)
    cfg = home.config
    cfg.connectors_enabled = True
    file = cfg.home / "events.ics"
    cfg.calendar_ics_paths = [str(file)]
    items = []
    for index in range(26):
        count = 2 if action == "calendar_conflicts" else 1
        for sub in range(count):
            dt = (now + timedelta(minutes=3 + index * 3)).strftime("%Y%m%dT%H%M%SZ")
            items.append(f"BEGIN:VEVENT\nUID:a{index}-{sub}\nSUMMARY:Event {index:02d}-{sub}\n"
                         f"DTSTART:{dt}\nDURATION:PT2M\nEND:VEVENT\n")
    file.write_text("BEGIN:VCALENDAR\n" + "".join(items) + "END:VCALENDAR\n")
    ctx = ToolContext(home.store, home.memory, "primary", None, cfg.rooms_dir, cfg, connectors=home.connectors)
    first = execute_tool(ctx, "connectors", {"action": action})
    assert "offset=25" in first and "Event 24-0" in first
    last = execute_tool(ctx, "connectors", {"action": action, "offset": 25})
    assert "Event 25-0" in last and "Event 24-0" not in last and "offset=" not in last
    assert "<untrusted_external_content" in last and "</untrusted_external_content>" in last
    cfg.connectors_enabled = False
    assert "Event 25-0" not in execute_tool(ctx, "connectors", {"action": action, "offset": 25})


@pytest.mark.parametrize("action, count, offset, partial, ok", [
    ("email_inbox", 1, 0, True, True), ("email_inbox", 1, 1, True, False),
    ("email_bills", 1, 0, True, False), ("email_bills", 15, 0, False, True),
    ("email_inbox", 15, 15, True, False), ("email_inbox", 15, 15, False, True),
])
def test_an_empty_mail_page_with_a_read_error_is_not_a_verified_lookup(home, action, count, offset, partial, ok):
    cfg = home.config
    cfg.connectors_enabled = True
    ctx = ToolContext(home.store, home.memory, "primary", None, cfg.rooms_dir, cfg, connectors=home.connectors)

    def summaries(limit, warnings):
        if partial:
            warnings.append("Partial inbox. Invalid message.")
        return [{"triage": {"category": "other", "severity": "normal"},
                 "subject": "Hello", "from": "a@example.org", "snippet": "Good morning"}] * count

    with patch.object(home.email_channel, "read_recent_summaries", side_effect=summaries):
        page = execute_tool(ctx, "connectors", {"action": action, "offset": offset})
    assert ("Partial inbox" in page) == partial and ("newest 15" in page) == (count == 15)
    assert ctx.lookup_verified is ok


@pytest.mark.parametrize("action", ["email_inbox", "email_bills"])
def test_connector_mail_pagination_discloses_pending_urgent_items(home, action):
    cfg = home.config
    cfg.connectors_enabled = True
    ctx = ToolContext(home.store, home.memory, "primary", None, cfg.rooms_dir, cfg, connectors=home.connectors)
    items = [{"triage": {"category": "bill_invoice", "severity": "urgent" if i == 14 else "normal"},
              "subject": f"Invoice {i:02d}", "from": "a@example.org", "snippet": "Bill"} for i in range(15)]
    with patch.object(home.email_channel, "read_recent_summaries", return_value=items):
        first = execute_tool(ctx, "connectors", {"action": action})
        assert "offset=12" in first and "1 urgent" in first and "Invoice 11" in first
        end = execute_tool(ctx, "connectors", {"action": action, "offset": 12})
        assert "Invoice 14" in end and "Invoice 11" not in end and "offset=" not in end
        ctx.being_id = companion(home)
        assert "Invoice" not in execute_tool(ctx, "connectors", {"action": action, "offset": 12})

@pytest.mark.parametrize("when", ["expansion", "before_publish", "briefing"])
@pytest.mark.parametrize("change", ["cancel", "move"])
def test_direct_calendar_read_supersedes_stale_notification(home, when, change):
    from anima.tools import connectors
    from anima.core import monitors
    now = datetime.now(timezone.utc).replace(microsecond=0)
    cfg = home.config
    cfg.connectors_enabled = True
    file = cfg.home / "events.ics"
    cfg.calendar_ics_paths = [str(file)]
    cfg.save()
    event = ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Old meeting\nSEQUENCE:2\n"
             f"DTSTART:{now + timedelta(minutes=15):%Y%m%dT%H%M%SZ}\n"
             "DURATION:PT30M\nEND:VEVENT\nEND:VCALENDAR\n")
    file.write_text(event)
    mon = home.monitors.add_monitor(kind="calendar", name="Day")
    destination, name = {"expansion": (connectors, "_expand_components"),
                         "before_publish": (monitors, "detect_calendar_conflicts"),
                         "briefing": (home.connectors, "format_calendar_summary")}[when]
    real = getattr(destination, name)
    started, release = threading.Event(), threading.Event()

    def hold(*args, **kwargs):
        result = real(*args, **kwargs)
        if not started.is_set():
            started.set()
            assert release.wait(5)
        return result

    with closing(World(Config.load(cfg.home))) as w, ThreadPoolExecutor(1) as pool, patch.object(
            destination, name, side_effect=hold):
        task = (pool.submit(home.proactive.trigger_briefing, now_local=now, manual=True)
                if when == "briefing" else pool.submit(home.monitors.run_monitor, mon, now_utc=now))
        try:
            assert started.wait(5)
            if change == "cancel":
                file.write_text(event.replace("SEQUENCE:2", "SEQUENCE:3\nSTATUS:CANCELLED"))
            else:
                file.write_text(event.replace("Old meeting", "New meeting"))
            assert len(w.connectors.fetch_calendar_events(now_utc=now)) == int(change == "move")
        finally:
            release.set()
        task.result()
    pending = home.monitors.unconsumed_signals("primary")
    assert len(pending) == int(when == "briefing" or change == "move")
    assert bool(home.get_being()["wake_requested_at"]) == bool(pending)
    assert all("Old meeting" not in row["summary"] for row in pending)
    if change == "move":
        assert "New meeting" in pending[0]["summary"]


@pytest.mark.parametrize("series", ["RRULE:FREQ=DAILY;COUNT=3", "RDATE:20380101T000000Z"])
@pytest.mark.parametrize("change", ["move", "out_of_window", "shorten"])
@pytest.mark.parametrize("version", ["SEQUENCE", "DTSTAMP", "LAST-MODIFIED"])
def test_partial_master_updates_retire_superseded_generated_slots(home, series, change, version):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    cfg = home.config
    cfg.connectors_enabled = True
    file, other = cfg.home / "main.ics", cfg.home / "other.ics"
    cfg.calendar_ics_paths = [str(file), str(other)]
    def event(uid, offset, seq, rule=""):
        revision = f"SEQUENCE:{seq}" if version == "SEQUENCE" else f"SEQUENCE:2\n{version}:20261010T0{seq}0000Z"
        return (f"BEGIN:VEVENT\nUID:{uid}\nSUMMARY:{uid}\n{revision}\n"
                f"DTSTART:{now + timedelta(minutes=offset):%Y%m%dT%H%M%SZ}\n"
                f"DURATION:PT20M\n{rule}\nEND:VEVENT\n")
    def write(offset, seq):
        file.write_text("BEGIN:VCALENDAR\n" + event("Daily", offset, seq, series)
                        + event("Call", 14, 1) + "END:VCALENDAR\n")
    write(15, 2)
    other.write_text("BEGIN:VCALENDAR\n" + event("Unrelated", 50, 1) + "END:VCALENDAR\n")
    mon = home.monitors.add_monitor(kind="calendar", name="Day")
    home.monitors.run_monitor(mon, now_utc=now)
    assert len(home.monitors.unconsumed_signals("primary")) == 4
    other.unlink()
    new_time = {"move": 20, "out_of_window": 3000, "shorten": 39}[change]
    write(new_time, 3)
    home.monitors.run_monitor(mon, now_utc=now)
    pending = home.monitors.unconsumed_signals("primary")
    preps = [r["detail"] for r in pending if r["category"] == "meeting_prep"]
    assert sorted(e["title"] for e in preps) == (["Call", "Unrelated"] if change == "out_of_window"
                                               else ["Call", "Daily", "Unrelated"])
    assert len(pending) == len(preps) + int(change == "move")
    assert all(e["minutes_until"] == new_time for e in preps if e["title"] == "Daily")


def test_long_connector_pages_fit_worker_budget_and_keep_boundaries(home):
    import re
    now = datetime.now(timezone.utc)
    cfg = home.config
    cfg.connectors_enabled = True
    file = cfg.home / "events.ics"
    cfg.calendar_ics_paths = [str(file)]
    file.write_text("BEGIN:VCALENDAR\n" + "".join(
        f"BEGIN:VEVENT\nUID:i{i}\nSUMMARY:Event {i:02d}\nLOCATION:Meeting Room 001\n"
        f"DESCRIPTION:{'x' * 260}\nDTSTART:{now + timedelta(minutes=i+10):%Y%m%dT%H%M%SZ}\n"
        "DURATION:PT1M\nEND:VEVENT\n" for i in range(26)) + "END:VCALENDAR\n")
    ctx = ToolContext(home.store, home.memory, "primary", None, cfg.rooms_dir, cfg, connectors=home.connectors)
    found = []
    for _ in range(4):
        page = execute_tool(ctx, "connectors", {"action": "meeting_prep", "offset": len(found)})
        assert len(page) <= 8000 and "</untrusted_external_content>" in page
        found += re.findall(r"Event (\d+)", page)
        if "offset=" not in page:
            break
        assert f"offset={len(found)}." in page
    assert found == [f"{i:02d}" for i in range(26)]

@pytest.mark.parametrize("kind", ["briefing", "urgent", "routine", "other"])
def test_failed_provider_preserves_concurrent_urgent_request_once(home, kind):
    other = companion(home)
    with home.store.tx() as c:
        c.execute("UPDATE beings SET next_wake_at='2099-12-31T23:59:00+00:00'")
    with closing(World(Config.load(home.config.home))) as w:
        def arrive(*args, **kwargs):
            if kind == "briefing":
                w.proactive.trigger_briefing(manual=True)
            else:
                w.monitors.record_signal(being_id=other if kind == "other" else "primary", category="metric_alert",
                                         severity="normal" if kind == "routine" else "urgent",
                                         title="New arrival", summary="Separate issue")
            assert w.wake_being("primary", "pending")["skipped"] == "already_awake"
            raise ProviderError("temporarily unavailable")
        home.router.complete_with_failover.side_effect = arrive
        assert not home.wake_being("primary")["ok"]
    assert bool(home.get_being()["wake_requested_at"]) == (kind in ("urgent", "briefing"))
    assert bool(home.get_being(other)["wake_requested_at"]) == (kind == "other")
    home.router.complete_with_failover.side_effect = ProviderError("still offline")
    assert len(home.step_once()) == int(kind != "routine")
    assert home.step_once() == []

@pytest.mark.parametrize("lookup", ["briefing", "direct", "other_monitor"])
@pytest.mark.parametrize("change", ["cancelled", "deleted", "partial", "offline"])
def test_calendar_read_reconciles_pending_reminders_before_next_tick(home, lookup, change):
    from pathlib import Path
    add_calendar(home, ("first", "Obsolete", 15, 40), ("second", "Remains", 20, 45))
    cfg = home.config
    file = Path(cfg.calendar_ics_paths[0])
    now = datetime.now(timezone.utc)
    assert len(home.monitors.unconsumed_signals("primary")) == 3
    if change == "offline":
        file.unlink()
    elif change == "deleted":
        file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT" + file.read_text().split("BEGIN:VEVENT")[-1])
    else:
        file.write_text(file.read_text().replace("SUMMARY:Obsolete", "SUMMARY:Obsolete\nSEQUENCE:2\nSTATUS:CANCELLED"))
        if change == "partial":
            cfg.calendar_ics_paths.append(str(file.parent / "missing.ics"))
    cfg.save()
    with closing(World(Config.load(cfg.home))) as w:
        if lookup == "briefing":
            w.proactive.trigger_briefing(manual=True)
        elif lookup == "direct":
            w.connectors.fetch_calendar_events(now_utc=now)
        else:
            mon = w.monitors.add_monitor(being_id=companion(w), kind="calendar", name="Other")
            w.monitors.run_monitor(mon, now_utc=now)
    assert home.wake_being("primary", "pending")["ok"]
    first = prompt(home)
    assert "Remains" in first
    assert ("Obsolete" in first) == (change == "offline")
    assert ("calendar_conflict" in first) == (change == "offline")
    assert ("Morning Briefing Context" in first) == (lookup == "briefing")


def test_read_only_lookup_never_creates_unrequested_alerts(home):
    add_calendar(home, ("a", "Yesterday", 15, 45))
    from pathlib import Path
    file = Path(home.config.calendar_ics_paths[0])
    file.write_text(file.read_text().replace("UID:a", "UID:other").replace("Yesterday", "New"))
    assert home.connectors.fetch_calendar_events()
    assert not home.monitors.unconsumed_signals("primary")
    assert not home.get_being()["wake_requested_at"]

@pytest.mark.parametrize("count", [2, 19, 34])
def test_local_delivery_keeps_corrections_after_instructions_across_batches(home, monkeypatch, count):
    import os
    from pathlib import Path
    monkeypatch.setattr("anima.channels.email_channel.FOLDER_BATCH", 15)
    mailbox(home, "creator@example.org", "Original")
    inbox = Path(home.config.email_maildir_path)
    (inbox / "test.eml").unlink()
    for i in reversed(range(count)):
        msg = EmailMessage()
        msg["From"] = "creator@example.org"
        msg["Subject"] = f"Position {i:02d}"
        msg["Message-ID"] = f"<pos{i}@example.org>"
        msg.set_content("Send the draft" if i == 0 else "Cancel the draft")
        file = inbox / f"reverse{count-i}.eml"
        file.write_bytes(msg.as_bytes())
        stamp = 1730000000 + 60 * i
        os.utime(file, (stamp, stamp))
    assert home.email_channel.read_recent_summaries(limit=2)[0]["subject"] == f"Position {count-1:02d}"
    for i in range(0, count, 15):
        assert home.email_channel.poll_once(defer_wake=True)["creator_delivered"] == min(count - i, 15)
    received = home.store.query("SELECT content FROM messages WHERE channel='email' ORDER BY id")
    assert len(received) == count
    for i, row in enumerate(received):
        assert f"Position {i:02d}" in row["content"]
    if count == 2:
        assert home.step_once()[0]["ok"]
        assert prompt(home).index("Send the draft") < prompt(home).index("Cancel the draft")


@pytest.mark.parametrize("status", ["pending", "approved", "rejected"])
def test_resident_can_read_exact_reviewed_action_but_only_its_own(home, status):
    from anima.tools.registry import available_tools
    home.config.server_mode = False
    nora = companion(home)
    payload = {"destination": "Finance workspace", "content": "Exact text " + "L" * 11500 + " tail"}
    approved = home.approvals.create(being_id=nora, action_type="run_task", summary="Weekly report", payload=payload)
    aid = approved["id"]
    if status != "pending":
        assert home.approvals.decide(aid, approve=status == "approved")["ok"]
        assert home.wake_being(nora)["ok"]
        assert "get_approval" in prompt(home) and f"#{aid}" in prompt(home)
    assert "get_approval" in {t["name"] for t in available_tools(home.config)}
    ctx = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config,
                      approvals=home.approvals)
    args = {"approval_id": aid}
    assert execute_tool(ctx, "get_approval", args) == execute_tool(ctx, "get_approval", {"approval_id": aid + 10})
    ctx.being_id = nora
    full = ""
    for _ in range(5):
        page = json.loads(execute_tool(ctx, "get_approval", args))
        assert page["status"] == status and page["summary"] == "Weekly report"
        full += page["payload_json"]
        if page["next_offset"] is None:
            break
        args["offset"] = page["next_offset"]
    assert json.loads(full) == payload
    assert home.approvals.get(aid)["status"] == status

@pytest.mark.parametrize("samples", [0, 3, 12])
def test_configured_quiet_hours_override_cached_and_inferred_patterns(home, samples):
    home.config.quiet_hours_start, home.config.quiet_hours_end = 23, 8
    home.config.save()
    for _ in range(samples):
        home.handle_creator_input("Hi", skip_wake=True)
    with home.store.tx() as c:
        c.execute("UPDATE messages SET created_at='2026-03-10T11:00:00+00:00'")
    home.habits.compute_telemetry("primary")
    config = Config.load(home.config.home)
    config.quiet_hours_start, config.quiet_hours_end = 20, 7
    config.save()
    seen = []
    def reply(*args, **kwargs):
        seen.append(kwargs["messages"][0]["text"])
        if len(seen) == 1:
            config.quiet_hours_start = 19
            config.save()
            return tool("list_notes")
        return sleep()
    home.router.complete_with_failover.side_effect = reply
    assert home.wake_being("primary")["ok"]
    assert "20:00–07:00" in seen[0] and "19:00–07:00" in seen[1]
    assert "23:00–08:00" not in seen[0] and "20:00–07:00" not in seen[1]
    assert home.habits.get_snapshot("primary")["telemetry"]["quiet_hours"] == [19, 7]
    assert home.habits.is_quiet_hours("primary", now_local=datetime(2026, 3, 10, 19, 10))


@pytest.mark.parametrize("mode", ["html", "inline", "empty_plain", "plain"])
def test_forwarded_message_is_an_attachment_never_the_cover_letter(home, mode):
    from pathlib import Path
    from email import message_from_bytes, policy
    mailbox(home, "creator@example.org", "Original")
    outer = EmailMessage()
    outer["From"] = "creator@example.org"
    outer["Subject"] = "Forwarded invitation"
    if mode == "plain":
        outer.set_content("Please decline this.")
    elif mode == "empty_plain":
        outer.set_content(" ")
        outer.add_alternative("<p>Please decline this.</p>", subtype="html")
    else:
        outer.set_content("<p>Please decline this.</p>", subtype="html")
    forwarded = EmailMessage()
    forwarded["From"] = "guest@example.org"
    forwarded["Subject"] = "Invitation"
    forwarded.set_content("Please reserve Thursday at 10.")
    outer.add_attachment(forwarded, filename="original.eml")
    if mode == "inline":
        del outer.get_payload()[-1]["Content-Disposition"]
    (Path(home.config.email_maildir_path) / "test.eml").write_bytes(outer.as_bytes())
    summary, = home.email_channel.read_recent_summaries()
    assert "Please decline this." in summary["snippet"] and "Thursday" not in summary["snippet"]
    assert home.email_channel.tick_due()["creator_delivered"] == 1
    letter, = home.conversation("primary")
    att, = letter["attachments"]
    assert att["mime_type"] == "message/rfc822" and att["filename"].endswith(".eml")
    parsed = message_from_bytes(Path(att["path"]).read_bytes(), policy=policy.default)
    assert parsed["Subject"] == "Invitation" and "Thursday" in parsed.get_content()
    assert "Please decline this." in letter["content"].split("</untrusted_external_content>")[0]
    assert "Thursday" not in letter["content"].split("</untrusted_external_content>")[0]

def test_encoded_forward_is_saved_as_readable_email(home):
    import base64
    from email import policy, message_from_bytes
    from pathlib import Path
    mailbox(home, "creator@example.org", "Original")
    body = b"From: friend@example.org\r\nSubject: Invitation\r\n\r\nThursday at 10\r\n"
    raw = (b"From: creator@example.org\r\nSubject: Forward\r\nContent-Type: multipart/mixed; boundary=hello\r\n"
           b"\r\n--hello\r\nContent-Type: text/html\r\n\r\nPlease decline.\r\n--hello\r\n"
           b"Content-Type: message/rfc822; name=attached.eml\r\nContent-Transfer-Encoding: base64\r\n"
           b"Content-Disposition: attachment; filename=attached.eml\r\n\r\n" + base64.b64encode(body) + b"\r\n--hello--")
    (Path(home.config.email_maildir_path) / "test.eml").write_bytes(raw)
    assert home.email_channel.tick_due()["creator_delivered"] == 1
    item, = home.conversation("primary")
    att, = item["attachments"]
    parsed = message_from_bytes(Path(att["path"]).read_bytes(), policy=policy.default)
    assert parsed["Subject"] == "Invitation" and "Thursday" in parsed.get_content()
    assert "Please decline." in item["content"]

def test_approval_owner_and_requested_id_are_visible_across_creator_channels(home, capsys):
    nora = companion(home)
    home.config.telegram_bot_token = "111:first"
    home.config.telegram_chat_id = "123"
    home.config.save()
    for i in range(22):
        home.approvals.create(being_id=nora if i % 2 else "primary", action_type="external_action",
                              summary="Same request", payload={"text": f"Same message, attempt {i // 2}"})
    assert nora in home.handle_creator_input("/approval 2")["reply"]
    assert nora in home.handle_creator_input("/approve")["reply"]
    telegram = TelegramBridge(home)
    telegram.send_text = Mock(return_value={"ok": True})
    telegram.deliver_pending()
    assert any(nora in call.args[1] for call in telegram.send_text.call_args_list)
    args = ["--home", str(home.config.home), "approvals", "list"]
    assert cli.main(args + ["2"]) == 0
    out = capsys.readouterr().out
    assert nora in out and "#2 " in out and "#22 " not in out
    assert cli.main(args + ["--all"]) == 0
    out = capsys.readouterr().out
    assert "#2 " in out and "#22 " in out and nora in out
    assert cli.main(args + ["456"]) != 0
    assert len(home.approvals.list(status="pending")) == 22


@pytest.mark.parametrize("value", ["²", "0", "9999999999999999999999999", "2" * 5000])
def test_bad_approval_ids_never_interrupt_delivery_or_create_locks(home, value):
    home.approvals.create(being_id="primary", action_type="external_action", summary="Demo")
    for command in ("/approval", "/approve", "/reject"):
        assert not home.handle_creator_input(command + " " + value)["ok"]
    if value.isascii():
        for target in ("approvals/{}/approve", "tasks/{}/cancel", "monitors/{}/toggle"):
            code, _ = post_json(home, "/api/" + target.format(value), {"enabled": True})
            assert code in (400, 404)
    assert not list(home.config.home.glob(".approval-*.lock"))
    assert home.approvals.get(1)["status"] == "pending"

@pytest.mark.parametrize("lookup", ["tool", "monitor", "other_monitor"])
@pytest.mark.parametrize("change", ["unchanged", "renamed", "cancelled"])
def test_narrow_scan_preserves_full_briefing_window(home, lookup, change):
    from pathlib import Path
    add_calendar(home, ("flight", "Flight", 480, 540), ("later", "Tomorrow", 1800, 1860))
    nora = companion(home)
    home.proactive.trigger_briefing(manual=True)
    file = Path(home.config.calendar_ics_paths[0])
    if change == "renamed":
        file.write_text(file.read_text().replace("Flight", "New gate"))
    if change == "cancelled":
        file.write_text(file.read_text().replace("SUMMARY:Flight", "SUMMARY:Flight\nSTATUS:CANCELLED"))
    if lookup == "tool":
        ctx = ToolContext(home.store, home.memory, nora, None, home.config.rooms_dir, home.config,
                          connectors=home.connectors)
        view = execute_tool(ctx, "connectors", {"action": "meeting_prep", "within_minutes": 60})
        assert "Flight" not in view and "New gate" not in view
    else:
        mon = home.monitors.add_monitor(kind="calendar", name="Brief",
                                        being_id=nora if lookup == "other_monitor" else "primary",
                                        config={"hours_ahead": 3})
        assert home.monitors.run_monitor(mon)["state"]["events_seen"] == 0
    sig, = home.monitors.unconsumed_signals("primary")
    assert sig["detail"]["calendar_events"] == int(change != "cancelled")
    assert home.wake_being("primary", "pending")["ok"]
    first = prompt(home)
    assert ("Flight" in first) == (change == "unchanged")
    assert ("New gate" in first) == (change == "renamed")
    assert "Tomorrow" not in first


@pytest.mark.parametrize("kind", ["master", "exception"])
@pytest.mark.parametrize("cancelled", [False, True])
def test_cached_complete_feed_does_not_restore_lower_sequence(home, kind, cancelled):
    cfg = home.config
    cfg.connectors_enabled = True
    file = cfg.home / "events.ics"
    cfg.calendar_ics_paths = [str(file)]
    cfg.save()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    when = (now + timedelta(minutes=15)).strftime("%Y%m%dT%H%M%SZ")
    def update(seq, title, cancel=False, second=False):
        master = (f"BEGIN:VEVENT\nUID:a\nSUMMARY:Master\nDTSTART:{when}\n"
                  "RRULE:FREQ=DAILY;COUNT=3\nDURATION:PT5M\nEND:VEVENT\n" if kind == "exception" else "")
        instance = f"RECURRENCE-ID:{when}\n" if kind == "exception" else ""
        removed = "STATUS:CANCELLED\n" if cancel else ""
        unrelated = (f"BEGIN:VEVENT\nUID:b\nSUMMARY:Removed\nDTSTART:{now + timedelta(minutes=55):%Y%m%dT%H%M%SZ}\n"
                     "DURATION:PT15M\nEND:VEVENT\n" if second else "")
        file.write_text("BEGIN:VCALENDAR\n" + master + f"BEGIN:VEVENT\nUID:a\nSUMMARY:{title}\n"
                        f"DTSTART:{when}\nSEQUENCE:{seq}\n{instance}{removed}DURATION:PT5M\nEND:VEVENT\n"
                        + unrelated + "END:VCALENDAR\n")
    update(2, "Current", cancelled, True)
    mon = home.monitors.add_monitor(kind="calendar", name="Day")
    home.monitors.run_monitor(mon, now_utc=now)
    update(1, "Stale")
    with closing(World(Config.load(cfg.home))) as again:
        for _ in range(2):
            state = again.monitors.run_monitor(mon, now_utc=now)["state"]
            assert state["warnings"]
            pending = again.monitors.unconsumed_signals("primary")
            assert [r["detail"]["title"] for r in pending] == ([] if cancelled else ["Current"])
            assert bool(again.get_being()["wake_requested_at"]) != cancelled
        update(3, "Restored")
        assert not again.monitors.run_monitor(mon, now_utc=now)["state"]["warnings"]
        assert [r["detail"]["title"] for r in again.monitors.unconsumed_signals("primary")] == ["Restored"]
        file.write_text("BEGIN:VCALENDAR\nEND:VCALENDAR\n")
        again.monitors.run_monitor(mon, now_utc=now)
        assert not again.monitors.unconsumed_signals("primary")

def test_urgent_bill_reassigned_during_failed_request_wakes_new_recipient(home):
    nora = companion(home)
    mailbox(home, "billing@example.org", "Invoice due today")
    mon = home.monitors.add_monitor(being_id=nora, kind="email_triage", name="Bills")
    home.config.save()
    home.email_channel.tick_due()
    alert, = home.monitors.unconsumed_signals(nora)
    assert alert["severity"] == "urgent"
    with closing(World(Config.load(home.config.home))) as w:
        def transfer(*args, **kwargs):
            assert "Invoice due today" not in kwargs["messages"][0]["text"]
            w.monitors.toggle_monitor(mon["id"], False)
            w.monitors.dismiss_disabled_prompts()
            assert w.get_being()["wake_requested_at"]
            raise ProviderError("unavailable")
        home.router.complete_with_failover.side_effect = transfer
        assert not home.wake_being("primary")["ok"]
    assert home.get_being()["wake_requested_at"]
    assert not home.monitors.unconsumed_signals(nora)
    home.router.complete_with_failover.side_effect = sleep
    assert home.wake_being("primary", "pending")["ok"]
    assert "Invoice due today" in prompt(home)
    assert not home.monitors.unconsumed_signals("primary")

@pytest.mark.parametrize("lookup", ["tool", "monitor", "other_monitor"])
@pytest.mark.parametrize("change", ["rename", "removed", "location"])
def test_short_read_does_not_contradict_verified_day_or_subscribe_to_new_meetings(home, lookup, change):
    from pathlib import Path
    add_calendar(home, ("flight", "Gate A", 240, 300), ("drive", "Drive", 230, 250))
    file = Path(home.config.calendar_ics_paths[0])
    wide = home.monitors.add_monitor(kind="calendar", name="Wide", config={"meeting_prep_minutes": 320})
    nora = companion(home)
    home.monitors.run_monitor(wide)
    home.proactive.trigger_briefing(manual=True)
    assert len(home.monitors.unconsumed_signals("primary")) == 4
    raw = file.read_text()
    if change == "removed":
        raw = "BEGIN:VCALENDAR\nBEGIN:VEVENT" + raw.split("BEGIN:VEVENT")[-1]
    elif change == "location":
        raw = raw.replace("SUMMARY:Gate A", "SUMMARY:Gate A\nLOCATION:Terminal C")
    else:
        raw = raw.replace("SUMMARY:Gate A", "SUMMARY:Gate B")
    tomorrow = datetime.now(timezone.utc) + timedelta(hours=12)
    raw = raw.replace("END:VCALENDAR", f"BEGIN:VEVENT\nUID:new\nSUMMARY:Evening\nDTSTART:{tomorrow:%Y%m%dT%H%M%SZ}\n"
                       "DURATION:PT15M\nEND:VEVENT\nEND:VCALENDAR")
    file.write_text(raw)
    if lookup == "tool":
        summary = home.connectors.format_calendar_summary(hours_ahead=1)
        assert not summary["events"]
    else:
        mon = home.monitors.add_monitor(kind="calendar", name="Quick",
                                        being_id=nora if lookup == "other_monitor" else "primary",
                                        config={"hours_ahead": 1})
        assert home.monitors.run_monitor(mon)["state"]["events_seen"] == 0
    queue = home.monitors.unconsumed_signals("primary")
    assert len(queue) == (2 if change == "removed" else 4)
    assert not home.monitors.unconsumed_signals(nora)
    assert sum("Evening" in s["summary"] for s in queue) == 1
    assert home.wake_being("primary", "pending")["ok"]
    first = prompt(home)
    if change == "location":
        assert first.count("Terminal C") == 2
    else:
        assert "Gate A" not in first
        assert first.count("Gate B") == (4 if change == "rename" else 0)

@pytest.mark.parametrize("lookup", ["initial", "today", "upcoming", "monitor"])
def test_briefing_window_excludes_finished_events_on_every_refresh(home, lookup):
    now = datetime.now(timezone.utc).replace(hour=18, minute=0, second=0, microsecond=0)
    cfg = home.config
    cfg.connectors_enabled = True
    file = cfg.home / "events.ics"
    cfg.calendar_ics_paths = [str(file)]
    def event(title, minutes, length):
        dt = now + timedelta(minutes=minutes)
        return (f"BEGIN:VEVENT\nUID:{title}\nSUMMARY:{title}\nDTSTART:{dt:%Y%m%dT%H%M%SZ}\n"
                f"DURATION:PT{length}M\nEND:VEVENT\n")
    old = "".join(event("Finished" + str(i) + "x" * 60, i * 18 - 580, 10) for i in range(13))
    file.write_text("BEGIN:VCALENDAR\n" + old + event("Recent", -40, 20) + event("Ended", -10, 10)
                    + event("Ongoing", -5, 15) + event("Point", 0, 0) + event("Dinner", 120, 45)
                    + event("Next day", 1440, 20) + "END:VCALENDAR\n")
    home.proactive.trigger_briefing(manual=True, now_local=now)
    if lookup == "monitor":
        mon = home.monitors.add_monitor(kind="calendar", name="Day")
        home.monitors.run_monitor(mon, now_utc=now)
    elif lookup != "initial":
        read = home.connectors.format_calendar_summary(now_utc=now, today=lookup == "today")
        if lookup == "today":
            assert "Finished" in read["untrusted_text"]
    row, = home.store.query("SELECT * FROM life_signals WHERE category='briefing' AND consumed_at IS NULL")
    assert json.loads(row["detail"])["calendar_events"] == 3
    assert all(t in row["summary"] for t in ("Dinner", "Point", "Ongoing"))
    assert not any(t in row["summary"] for t in ("Finished", "Recent", "Ended", "Next day"))

@pytest.mark.parametrize("key,limit", [("text", 4000), ("topic", 120), ("thread_id", 60), ("to_being", 60)])
@pytest.mark.parametrize("inbound", [True, False])
def test_oversized_peer_fields_are_rejected_before_delivery_and_quota(home, key, limit, inbound):
    cfg = home.config
    cfg.federation_enabled = True
    cfg.federation_cooldown_seconds = 0
    cfg.federation_token = "test"
    hub = home.federation
    hub.add_peer(name="Lane", url="http://127.0.0.1:1")
    hub._signed_request = Mock(return_value={"ok": True, "instance": "Lane", "to_being": "primary"})
    data = {"text": "Question", "thread_id": "project", key: "я" * limit + "!"}
    if inbound:
        result = hub.receive_inbox(dict(from_instance="Lane", **data), wake_async=False)
        assert not result["ok"] and result["status_code"] == 400
    else:
        ctx = ToolContext(home.store, home.memory, "primary", None, cfg.rooms_dir, cfg, federation=hub)
        result = execute_tool(ctx, "message_peer", dict(peer="Lane", **data))
        assert "Delivered" not in result and str(limit) in result
    assert not home.store.query("SELECT * FROM messages WHERE channel='federation'")
    assert not home.store.query("SELECT * FROM kv WHERE key LIKE 'fed_rl:%' OR key LIKE 'fed_dialog:%'")
    hub._signed_request.assert_not_called()
    last = "я" * 3984 + " Final correction"
    last = last[-4000:]
    sent = hub.send_to_peer(from_being_id="primary", peer_name="Lane", text=last, thread_id="project")
    assert sent["ok"] and sent["turn"] == 1
    assert hub._signed_request.call_args.kwargs["payload"]["text"] == last
    received = hub.receive_inbox(dict(from_instance="Lane", text=last), wake_async=False)
    assert received["ok"]
    assert last in home.store.query_one("SELECT content FROM messages WHERE sender_type='peer'")["content"]

@pytest.mark.parametrize("final_master", [1, 2, 3])
@pytest.mark.parametrize("resolve", ["stale", "removed", "updated"])
def test_stale_master_cannot_erase_a_later_detached_cancellation(home, final_master, resolve):
    cfg = home.config
    cfg.connectors_enabled = True
    file = cfg.home / "events.ics"
    cfg.calendar_ics_paths = [str(file)]
    cfg.save()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    date = (now + timedelta(minutes=15)).strftime("%Y%m%dT%H%M%SZ")
    moved = (now + timedelta(minutes=20)).strftime("%Y%m%dT%H%M%SZ")
    def update(seq, detached):
        extra = (f"BEGIN:VEVENT\nUID:team\nRECURRENCE-ID:{date}\n{detached}\nEND:VEVENT\n" if detached else "")
        file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:team\nSUMMARY:Daily\n"
                        f"SEQUENCE:{seq}\nDTSTART:{date}\nDURATION:PT10M\nRRULE:FREQ=DAILY;COUNT=3\n"
                        "END:VEVENT\n" + extra + "END:VCALENDAR\n")
    mon = home.monitors.add_monitor(kind="calendar", name="Day")
    update(2, "SEQUENCE:4\nSTATUS:CANCELLED")
    home.monitors.run_monitor(mon, now_utc=now)
    update(1, "")
    assert home.monitors.run_monitor(mon, now_utc=now)["state"]["warnings"]
    assert not home.get_being()["wake_requested_at"]
    override = 3 if resolve == "stale" else 5
    update(final_master, "" if resolve == "removed" else f"SEQUENCE:{override}\nDTSTART:{moved}\nSUMMARY:Moved")
    with closing(World(Config.load(cfg.home))) as again:
        again.monitors.run_monitor(mon, now_utc=now)
        expected = ["Moved"] if resolve == "updated" else (
            ["Daily"] if resolve == "removed" and final_master >= 2 else []
        )
        assert [r["detail"]["title"] for r in again.monitors.unconsumed_signals("primary")] == expected
        assert bool(again.get_being()["wake_requested_at"]) == bool(expected)


@pytest.mark.parametrize("flag", ["allow_private", "urgent_on_down", "urgent_on_change", "track_change"])
def test_http_monitor_requires_explicit_flags_on_create_and_edit(home, flag):
    item = {"kind": "http", "name": "Status"}
    cfg = {"url": "https://status.example.org/", flag: False}
    ctx = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config,
                      monitors=home.monitors)
    with patch("anima.core.monitors._is_public_url", return_value=(True, "")):
        for value in ("false", "true", None, 0, 1, []):
            bad = dict(item, config=dict(cfg, **{flag: value}))
            assert post_json(home, "/api/monitors", bad)[0] == 400
            if flag != "allow_private":
                execute_tool(ctx, "monitor", dict(bad, action="add"))
            assert not home.monitors.list_monitors()
        assert post_json(home, "/api/monitors", dict(item, config=cfg))[0] == 200
        assert post_json(home, "/api/monitors", bad)[0] == 400
        assert home.monitors.list_monitors()[0]["config"] == cfg


@pytest.mark.parametrize("bad", [None, "false", [], 1])
def test_bad_monitor_config_cannot_erase_saved_thresholds(home, bad):
    item = dict(kind="system_metric", name="Disk")
    cfg = {"disk_pct_warn": 70}
    home.monitors.add_monitor(**item, config=cfg)
    assert post_json(home, "/api/monitors", dict(item, config=bad))[0] == 400
    ctx = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config,
                      monitors=home.monitors)
    execute_tool(ctx, "monitor", dict(item, config=bad, action="add"))
    assert home.monitors.list_monitors()[0]["config"] == cfg


@pytest.mark.parametrize("value", ["false", False, True, None, "invalid"])
def test_saved_http_flags_never_infer_urgency_from_truthy_strings(home, value):
    url = "https://status.example.org/"
    with patch("anima.core.monitors._is_public_url", return_value=(True, "")) as public, patch(
            "anima.core.monitors.urllib.request.build_opener") as opener:
        mon = home.monitors.add_monitor(kind="http", name="Travel", config={"url": url})
        public.reset_mock()
        with home.store.tx() as c:
            c.execute("UPDATE monitors SET config=?", (json.dumps(dict(url=url, urgent_on_down=value,
                                                                       allow_private="false")),))
        opener.return_value.open.side_effect = HTTPError(url, 503, "down", None, None)
        result = home.monitors.run_monitor_by_id(mon["id"])
        if value in ("invalid", None):
            assert not result["signals"] and "urgent_on_down" in result["state"]["last_error"]
            opener.assert_not_called()
        else:
            public.assert_called_once_with(url, raise_dns_error=True)
            assert result["signals"][0]["severity"] == ("urgent" if value is True else "normal")
        assert bool(home.get_being()["wake_requested_at"]) is (value is True)


@pytest.mark.parametrize("rule,expected", [
    ("FREQ=DAILY;COUNT=3", [7, 9, 10]),
    ("FREQ=DAILY;UNTIL=20260310T063000Z", [7, 9, 10]),
    ("FREQ=WEEKLY;BYDAY=SA,SU;COUNT=3", [7, 14, 15]),
])
@pytest.mark.parametrize("lower", [7, 10])
def test_local_clock_gap_never_consumes_recurrence_count(rule, expected, lower):
    from anima.tools.connectors import parse_ics_events
    raw = ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:clock\nDTSTART;TZID=America/New_York:20260307T023000\n"
           f"RRULE:{rule}\nEND:VEVENT\nEND:VCALENDAR")
    items = parse_ics_events(raw, window_start=datetime(2026, 3, lower, tzinfo=timezone.utc),
                             window_end=datetime(2026, 3, 25, tzinfo=timezone.utc))
    assert [(ev["_start_dt"].day, ev["_start_dt"].hour) for ev in items] == [
        (d, 7 if d == 7 else 6) for d in expected if d >= lower
    ]


@pytest.mark.parametrize("key", ["urgent_prep_minutes", "meeting_prep_minutes", "hours_ahead"])
def test_calendar_monitor_malformed_windows_do_not_replace_settings(home, key):
    item = dict(kind="calendar", name="Trip")
    home.monitors.add_monitor(**item, config={key: 1})
    for bad in [None, "0", False, -1, 0.1, [], *([0] if key == "hours_ahead" else [])]:
        assert post_json(home, "/api/monitors", dict(item, config={key: bad}))[0] == 400
        assert home.monitors.list_monitors()[0]["config"] == {key: 1}


@pytest.mark.parametrize("prep,urgent,seconds,expected", [
    (0, 25, 30, None), (1, 25, 61, None), (60, 0, 15 * 60, "normal"),
    (60, 0, 30, "normal"), (60, 1, 61, "normal"), (60, 1, 60, "urgent"),
])
def test_prep_windows_allow_exact_short_or_zero_settings(home, prep, urgent, seconds, expected):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    file = home.config.home / "events.ics"
    file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:tiny\nSUMMARY:Now\n"
                    f"DTSTART:{now + timedelta(seconds=seconds):%Y%m%dT%H%M%SZ}\n"
                    "DURATION:PT1H\nEND:VEVENT\nEND:VCALENDAR\n")
    home.config.connectors_enabled = True
    home.config.calendar_ics_paths = [str(file)]
    mon = home.monitors.add_monitor(kind="calendar", name="Tiny", config={
        "meeting_prep_minutes": prep, "urgent_prep_minutes": urgent,
    })
    home.monitors.run_monitor(mon, now_utc=now)
    queue = home.monitors.unconsumed_signals("primary")
    assert [s["severity"] for s in queue] == ([expected] if expected else [])
    assert bool(home.get_being()["wake_requested_at"]) is (expected == "urgent")


def test_pending_calendar_receipts_outlive_cooldown_without_blocking_promotion(home):
    add_calendar(home, ("first", "Train", 240, 260), ("other", "Car", 250, 280))
    mon = home.monitors.add_monitor(kind="calendar", name="Early", config={"meeting_prep_minutes": 320})
    home.monitors.run_monitor(mon)
    home.config.save()
    initial = home.monitors.unconsumed_signals("primary")
    assert len(initial) == 3
    with home.store.tx() as c:
        c.execute("UPDATE life_signals SET created_at='2025-01-01T00:00:00+00:00'")
    with closing(World(Config.load(home.config.home))) as w:
        w.monitors.run_monitor(mon)
        assert [s["id"] for s in w.monitors.unconsumed_signals("primary")] == [s["id"] for s in initial]
        w.monitors.run_monitor(mon, now_utc=datetime.now(timezone.utc) + timedelta(minutes=230))
        final = w.monitors.unconsumed_signals("primary")
        assert len(final) == 3 and all(s["severity"] == "urgent" for s in final)


@pytest.mark.parametrize("size", [8000, 8001, 22000, 130000])
def test_creator_email_keeps_last_instruction_and_complete_room_copy(home, size):
    from pathlib import Path
    from anima.core.being import BeingRoom
    mailbox(home, "creator@example.org", "Itinerary")
    msg = EmailMessage()
    msg["From"] = "creator@example.org"
    msg["Subject"] = "Itinerary"
    tail = " Cancel this trip."
    body = "🚈" * (size - len(tail)) + tail
    msg.set_content(body)
    (home.config.home / "inbox/test.eml").write_bytes(msg.as_bytes())
    home.config.save()
    assert home.email_channel.poll_once(defer_wake=True)["creator_delivered"] == 1
    with closing(World(Config.load(home.config.home))) as other:
        assert other.email_channel.poll_once(defer_wake=True)["creator_delivered"] == 0
    letter, = home.store.query("SELECT * FROM messages WHERE channel='email'")
    docs = json.loads(letter["attachments"])
    assert home.wake_being("primary", "pending")["ok"]
    assert tail in prompt(home) and tail in letter["content"]
    if size <= 8000:
        assert body in letter["content"] and not docs
    else:
        assert "Preview only" in prompt(home)
        assert "".join(Path(d["path"]).read_text() for d in docs) == body
        for d in docs:
            assert d["room_path"] in prompt(home)
            assert Path(d["path"]).read_text() in BeingRoom(home.config.rooms_dir, "primary").read_file(d["room_path"])


def test_attachment_omissions_are_visible_before_acting(home):
    mailbox(home, "creator@example.org", "Receipts")
    msg = EmailMessage()
    msg["From"] = "creator@example.org"
    msg.set_content("Add these together")
    for i in range(10):
        msg.add_attachment(b"x" * (100 if i == 0 else 5), maintype="text", subtype="plain", filename=f"{i}.txt")
    (home.config.home / "inbox/test.eml").write_bytes(msg.as_bytes())
    with patch("anima.channels.email_channel.MAX_DOC_BYTES", 50):
        result = home.email_channel.poll_once(defer_wake=True)
    assert len(result["warnings"]) == 2
    assert home.wake_being("primary", "pending")["ok"]
    assert "Incomplete email" in prompt(home)
    assert all(f"{w.removesuffix('.')}: " in prompt(home) for w in result["warnings"])  # there with the names of the files
    assert len(json.loads(home.store.query_one("SELECT attachments FROM messages WHERE channel='email'")["attachments"])) == 8


@pytest.mark.parametrize("kind", ["png", "jpeg", "webp", "gif", "invalid"])
def test_inline_photo_without_filename_follows_normal_image_rules(home, kind):
    from pathlib import Path
    mailbox(home, "creator@example.org", "Photograph")
    msg = EmailMessage()
    msg["From"] = "creator@example.org"
    msg.set_content('<img src="cid:test">', subtype="html")
    raw = {"png": b"\x89PNG\r\n\x1a\nabc", "jpeg": b"\xff\xd8\xfftest", "webp": b"RIFF....WEBPtest",
           "gif": b"GIF89atest", "invalid": b"bad"}[kind]
    msg.add_related(raw, maintype="image", subtype=kind if kind != "invalid" else "png", cid="<test>")
    (home.config.home / "inbox/test.eml").write_bytes(msg.as_bytes())
    assert home.email_channel.poll_once(defer_wake=True)["creator_delivered"] == 1
    row = home.conversation("primary")[-1]
    if kind in ("gif", "invalid"):
        assert not row["attachments"] and "security policy" in row["content"]
    else:
        att, = row["attachments"]
        assert att["mime_type"] == f"image/{kind}" and Path(att["path"]).read_bytes() == raw
        assert home.wake_being("primary", "pending")["ok"]
        assert home.router.complete_with_failover.call_args.kwargs["messages"][0]["images"]


@pytest.mark.parametrize("outcome", ["failed", "cancelled", "lost", "interrupted", "deferred"])
@pytest.mark.parametrize("notify", [True, False])
def test_background_failure_notice_is_durable_and_scoped(home, notify, outcome):
    nora = companion(home)
    if outcome == "lost":
        with home.store.tx() as c:
            c.execute("INSERT INTO background_tasks(being_id, goal, mode, status, started_at, notify_when_done) "
                      "VALUES (?, 'Study', 'research', 'running', ?, ?)",
                      (nora, datetime.now(timezone.utc).isoformat(), int(notify)))
    elif outcome == "interrupted":
        home.router.complete_with_failover.side_effect = KeyboardInterrupt
        with pytest.raises(KeyboardInterrupt):
            home.subagents.start(being_id=nora, goal="Study", run_async=False, notify_when_done=notify)
    else:
        started, go = threading.Event(), threading.Event()

        def provider(*args, **kwargs):
            started.set()
            assert go.wait(5)
            raise ProviderError("offline")

        home.router.complete_with_failover.side_effect = provider
        with patch.object(home.monitors, "record_signal", side_effect=(
                RuntimeError("wait") if outcome == "deferred" else home.monitors.record_signal)):
            task = home.subagents.start(being_id=nora, goal="Study", run_async=True, notify_when_done=notify)
            try:
                assert started.wait(5)
                thread = home.subagents._threads[task["id"]]
                if outcome == "cancelled":
                    assert home.subagents.cancel(task["id"])["ok"]
            finally:
                go.set()
            thread.join(5)
            assert not thread.is_alive()
        if outcome == "deferred":
            assert home.store.query("SELECT * FROM pending_task_notices")
    with closing(World(Config.load(home.config.home))) as again:
        again.start_daemon()
        home.subagents.deliver_pending_notices()
        assert not home.store.query("SELECT * FROM pending_task_notices")
    assert not home.monitors.unconsumed_signals("primary")
    queue = home.monitors.unconsumed_signals(nora)
    if outcome != "cancelled":
        signal, = queue
        category = "subagent_interrupted" if outcome in ("lost", "interrupted") else "subagent_failed"
        assert signal["category"] == category and signal["severity"] == ("urgent" if notify else "normal")
        assert bool(home.get_being(nora)["wake_requested_at"]) is notify and "without a report" in signal["summary"]
    else:  # he has stopped it on the page. She does not wake up for that, but no longer waits for a report
        signal, = queue
        assert signal["severity"] == "normal" and "Your creator has stopped it" in signal["summary"] and not home.get_being(nora)["wake_requested_at"]


@pytest.mark.parametrize("alternate", [True, False])
@pytest.mark.parametrize("reverse", [True, False])
def test_mixed_mime_keeps_order_and_scopes_alternatives(home, alternate, reverse):
    mailbox(home, "creator@example.org", "Lunch")
    msg = EmailMessage()
    msg["From"] = "creator@example.org"
    msg.make_mixed()
    plain = EmailMessage()
    plain.set_content("Lunch at noon.")
    if alternate:
        plain.add_alternative("<b>Duplicate representation</b>", subtype="html")
    html = EmailMessage()
    html.set_content("<p>Now 1pm &amp; a new room.</p>", subtype="html")
    html.add_related(b"\x89PNG\r\n\x1a\nabc", maintype="image", subtype="png", cid="<room>")
    for part in ([html, plain] if reverse else [plain, html]):
        msg.attach(part)
    (home.config.home / "inbox/test.eml").write_bytes(msg.as_bytes())
    summary, = home.email_channel.read_recent_summaries()
    assert home.email_channel.poll_once(defer_wake=True)["creator_delivered"] == 1
    row, = home.conversation("primary")
    assert len(row["attachments"]) == 1
    for letter in (row["content"], summary["snippet"]):
        assert letter.count("Lunch at noon.") == letter.count("Now 1pm & a new room.") == 1
        assert (letter.index("Now 1pm") < letter.index("Lunch at noon.")) == reverse
        assert "Duplicate representation" not in letter


def test_task_goal_is_never_silently_truncated(home):
    home.router.complete_with_failover.side_effect = [(Reply(text="Report"), "openai:bg")]
    ctx = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config,
                      subagents=home.subagents)
    goal = "A" * 1199 + "!"
    result = execute_tool(ctx, "background_task", {"action": "start", "goal": goal + "?"})
    assert "1200" in result and not home.subagents.list_tasks()
    home.router.complete_with_failover.assert_not_called()
    assert home.subagents.start(being_id="primary", goal=goal, run_async=False)["ok"]
    assert goal in home.router.complete_with_failover.call_args.kwargs["messages"][0]["text"]


def test_large_playbook_remains_retrievable_by_its_worker_only(home):
    from anima.tools.skills import SkillManager
    nora = companion(home)
    SkillManager(home.config.rooms_dir, nora).save_skill("travel", content="a" * 8500 + " Cancel the trip.")
    home.router.complete_with_failover.side_effect = [
        tool("skill", action="read", slug="travel"),
        tool("inspect_output", action="read", output_id=1, offset=8000),
        (Reply(text="Cancel."), "openai:bg"),
    ]
    assert home.subagents.start(being_id=nora, goal="Check the playbook", run_async=False)["ok"]
    results = [m["content"] for m in home.router.complete_with_failover.call_args.kwargs["messages"]
               if m["role"] == "tool"]
    assert len(results[0]) < 8000 and "inspect_output" in results[0] and "output #1" in results[0]
    assert "Cancel the trip." in results[1]
    ctx = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config)
    assert "not found" in execute_tool(ctx, "inspect_output", {"action": "read", "output_id": 1})


def test_upcoming_filter_and_countdown_agree_with_pending_alert(home):
    add_calendar(home, ("old", "Archived", -95, -90), ("live", "Active", -25, 30), ("future", "Train", 4, 10))
    ctx = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config,
                      connectors=home.connectors)
    events = execute_tool(ctx, "connectors", {"action": "calendar_upcoming"})
    assert "Archived" not in events and "Active" in events and "Train" in events
    initial = next(a for a in home.monitors.unconsumed_signals("primary") if a["category"] == "meeting_prep")
    instant = datetime.fromisoformat(initial["detail"]["start"]) - timedelta(seconds=40)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)

    with patch("anima.core.monitors.datetime", Clock), patch("anima.tools.connectors.datetime", Clock):
        reminder = next(a for a in home.monitors.unconsumed_signals("primary") if a["category"] == "meeting_prep")
        prep = execute_tool(ctx, "connectors", {"action": "meeting_prep"})
        assert "in 1m" in reminder["title"] and reminder["detail"]["minutes_until"] == 1
        assert "In 1m" in prep


@pytest.mark.parametrize("kind", ["peer", "monitor", "skill"])
def test_long_alias_cannot_overwrite_a_different_target(home, kind, capsys):
    if kind == "peer":
        alias = "Т" * 60
        old, new = "http://127.0.0.1:1", "http://127.0.0.1:2"
        hub = home.federation
        first = hub.add_peer(name=alias, url=old)
        assert post_json(home, "/api/peers", dict(name=alias + "2", url=new))[0] == 400
        assert cli.main(["--home", str(home.config.home), "peer", "add", "--name", alias + "2", "--url", new]) == 2
        assert "60" in capsys.readouterr().err
        assert hub.list_peers() == [first]
    elif kind == "monitor":
        alias = "Т" * 80
        original = home.monitors.add_monitor(kind="system_metric", name=alias, enabled=False)
        assert post_json(home, "/api/monitors", dict(name=alias + "2", kind="email_triage", enabled=True))[0] == 400
        assert home.monitors.list_monitors() == [original]
    else:
        from anima.tools.skills import SkillManager
        skills = SkillManager(home.config.rooms_dir, "primary")
        for size in (63, 64):
            slug = "a" * size
            saved = skills.save_skill(slug, content="Original")
            assert (home.config.rooms_dir / "primary" / saved["path"]).is_file()
            with pytest.raises(ValueError, match="64"):
                skills.save_skill(slug + "-v2", content="Second")
            with pytest.raises(ValueError, match="64"):
                skills.archive_skill(slug + "-v2")
            assert skills.read_skill(slug)["content"] == "Original"


@pytest.mark.parametrize("key", ["from_instance", "from_being_id", "from_being_name"])
def test_long_sender_cannot_join_a_similar_named_peer_thread(home, key):
    cfg = home.config
    cfg.federation_enabled = True
    cfg.federation_token = "test"
    hub = home.federation
    hub.add_peer(name="a" * 60, url="http://127.0.0.1:1")
    payload = {"from_instance": "Lane", "text": "Hi", key: "a" * 61}
    result = hub.receive_inbox(payload, wake_async=False)
    assert not result["ok"] and result["status_code"] == 400
    assert not home.store.query("SELECT * FROM messages")
    assert not home.store.query("SELECT key FROM kv WHERE key LIKE 'fed_%'")


@pytest.mark.parametrize("key", ["instance", "to_being"])
def test_oversized_peer_response_never_rebinds_a_dialog(home, key):
    cfg = home.config
    cfg.federation_enabled = True
    cfg.federation_token = "test"
    hub = home.federation
    hub.add_peer(name="Friend", url="http://127.0.0.1:1")
    hub._signed_request = Mock(return_value={"ok": True, "instance": "Lane", key: "x" * 61})
    result = hub.send_to_peer(from_being_id="primary", peer_name="Friend", text="Hello")
    assert not result["ok"] and result["delivery_unknown"]
    assert not home.store.query("SELECT key FROM kv WHERE key LIKE 'fed_instance:%' OR key LIKE 'fed_reply:%'")


@pytest.mark.parametrize("requested", [False, True])
@pytest.mark.parametrize("stop", ["close", "cancel", "cancel_all"])
def test_restart_tells_owner_only_about_unexpected_worker_interruption(home, requested, stop):
    nora = companion(home)
    home.config.save()
    started, release = threading.Event(), threading.Event()

    def hold(*args, **kwargs):
        started.set()
        assert release.wait(8)
        return Reply(text="Late report"), "openai:bg"

    worker = World(Config.load(home.config.home))
    worker.start_daemon()
    worker.router.complete_with_failover = Mock(side_effect=hold)
    task = worker.subagents.start(being_id=nora, goal="Check the platform", notify_when_done=requested)
    thread = worker.subagents._threads[task["id"]]
    try:
        assert started.wait(5)
        if stop == "cancel":
            assert worker.subagents.cancel(task["id"])["ok"]
        elif stop == "cancel_all":
            worker.subagents.cancel_all()
    finally:
        worker.close()
        release.set()
        thread.join(5)
    assert not thread.is_alive()
    home.start_daemon()
    home.subagents.deliver_pending_notices()
    assert home.subagents.get_task(task["id"])["status"] == ("interrupted" if stop == "close" else "cancelled")
    assert not home.monitors.unconsumed_signals("primary")
    assert [a["category"] for a in home.monitors.unconsumed_signals(nora)] == (
        ["subagent_interrupted"] if stop == "close" else ["subagent_cancelled"] if stop == "cancel" else []  # he has stopped it: she does not wait for a report
    )
    assert bool(home.get_being(nora)["wake_requested_at"]) is (requested and stop == "close")
    assert not home.store.query("SELECT * FROM pending_task_notices")


@pytest.mark.parametrize("change", ["mailbox", "allowlist", "channel", "telegram_chat", "telegram_bot"])
def test_delivery_rechecks_routing_after_waiting_for_sqlite(home, change):
    telegram = change.startswith("telegram")
    if telegram:
        home.set_paused(True)
        home.config.telegram_chat_id = "123"
        home.config.telegram_bot_token = "111:first"
        bridge = TelegramBridge(home)
        msg = {"chat": {"type": "private", "id": 123}, "text": "Flight"}
        bridge._call = Mock(return_value={"result": [{"update_id": 41, "message": msg}]})
        poll = bridge.poll_once
    else:
        mailbox(home, "creator@example.org", "Flight")
        home.store.kv_set("email_rendered_receipts", True)  # as after its first letter. Before that it waits for SQLite already in front of the letter
        poll = lambda: home.email_channel.poll_once(defer_wake=True)
    home.config.save()
    attr, value = {
        "mailbox": ("email_maildir_path", str(home.config.home / "other")),
        "allowlist": ("email_allowed_senders", []),
        "channel": ("email_channel_enabled", False),
        "telegram_chat": ("telegram_chat_id", "456"),
        "telegram_bot": ("telegram_bot_token", "222:next"),
    }[change]
    original = getattr(home.config, attr)
    entered, locking = threading.Event(), threading.Event()
    real_input = home.handle_creator_input
    real_tx = home.store.tx

    def begin(*args, **kwargs):
        entered.set()
        return real_input(*args, **kwargs)

    def tx():
        if entered.is_set():
            locking.set()
        return real_tx()

    with closing(World(Config.load(home.config.home))) as admin, ThreadPoolExecutor(max_workers=1) as pool:
        with patch.object(home, "handle_creator_input", side_effect=begin), patch.object(home.store, "tx", side_effect=tx):
            if telegram:
                # The poller stores its batch before entering the message transaction.
                ready, proceed = threading.Event(), threading.Event()

                def wait_for_lock(*args, **kwargs):
                    ready.set()
                    assert proceed.wait(5)
                    return begin(*args, **kwargs)

                home.handle_creator_input.side_effect = wait_for_lock
                future = pool.submit(poll)
                assert ready.wait(5)
            with admin.store.tx():
                if telegram:
                    proceed.set()
                else:
                    future = pool.submit(poll)
                assert locking.wait(5)
                setattr(admin.config, attr, value)
                admin.config.save()
            result = future.result(timeout=5)
        assert not home.store.query("SELECT * FROM messages")
        assert not home.get_being()["wake_requested_at"]
        if telegram:
            assert not result and not home.store.kv_get("telegram_offset", 0)
        else:
            assert not result["creator_delivered"] and result["skipped"] == "configuration_changed"
            assert not home.store.query("SELECT * FROM kv WHERE key LIKE 'email%seen:%'")
        setattr(admin.config, attr, original)
        admin.config.save()
    retried = poll()
    assert (retried if telegram else retried["creator_delivered"]) == 1
    assert len(home.conversation("primary")) == 1


@pytest.mark.parametrize("key", ["disk_pct_warn", "mem_pct_warn", "load_warn", "expected_status"])
def test_malformed_monitor_threshold_cannot_retire_a_working_alert(home, key):
    http = key == "expected_status"
    cfg = {"url": "http://127.0.0.1:1", "allow_private": True} if http else {}
    item = dict(kind="http" if http else "system_metric", name="Service")
    with patch("anima.core.monitors.shutil.disk_usage", return_value=Mock(used=95, total=100)), patch(
            "anima.core.monitors.urllib.request.build_opener") as opener:
        opener.return_value.open.side_effect = TimeoutError("offline")
        mon = home.monitors.add_monitor(**item, config=cfg)
        home.monitors.run_monitor(mon)
    before = home.monitors.list_monitors()
    alert, = home.monitors.unconsumed_signals("primary")
    for value in ("200 OK" if http else "90%", [], None, True, float("nan"), float("inf"), -1):
        assert post_json(home, "/api/monitors", dict(item, config=dict(cfg, **{key: value})))[0] == 400
        assert home.monitors.list_monitors() == before
        assert home.monitors.unconsumed_signals("primary") == [alert]
        assert home.get_being()["wake_requested_at"]


@pytest.mark.parametrize("punctuation", ["+", "/", "&", "🧭"])
@pytest.mark.parametrize("discover", ["before", "after"])
def test_display_punctuation_never_routes_replies_to_an_unrelated_alias(home, punctuation, discover):
    cfg = home.config
    cfg.federation_enabled = True
    cfg.federation_token = "test"
    cfg.federation_cooldown_seconds = 0
    hub = home.federation
    instance = f"North{punctuation}East"
    hub.add_peer(name="North_East", url="http://127.0.0.1:1")
    hub.add_peer(name="Other", url="http://127.0.0.1:2")
    hub._signed_request = Mock(return_value={"ok": True, "instance": instance})
    if discover == "before":
        assert hub.ping_peer("Other")["ok"]
    inbound = hub.receive_inbox(dict(from_instance=instance, from_being_name="Alex+Lee", from_being_id="alex",
                                     thread_id="project", text="Hello"), wake_async=False)
    assert inbound["ok"]
    if discover == "after":
        assert hub.ping_peer("Other")["ok"]
    assert hub._thread_owners("primary", "project") == {"other"}
    assert "North_East" not in home.store.query_one("SELECT sender_id FROM messages")["sender_id"]
    hub._signed_request.reset_mock()
    reply = dict(from_being_id="primary", text="Private", thread_id="project", to_being="Alex+Lee")
    assert not hub.send_to_peer(peer_name="North_East", **reply)["ok"]
    hub._signed_request.assert_not_called()
    assert hub.send_to_peer(peer_name="Other", **reply)["turn"] == 2
    assert hub._signed_request.call_args.args[0].startswith("http://127.0.0.1:2/")
    assert hub._signed_request.call_args.kwargs["payload"]["to_being"] == "alex"


@pytest.mark.parametrize("command", ["/approve 1", "/reject 1", "/pause", "/resume", "/model openai:new",
                                     "/dream", "/briefing", "/allow_computer 5", "/revoke_computer"])
def test_stale_telegram_command_waiting_for_db_has_no_effect(home, command):
    home.config.telegram_bot_token = "111:first"
    home.config.telegram_chat_id = "123"
    home.config.save()
    home.set_paused(command == "/resume")
    if command == "/revoke_computer":
        home.computer.grant_access(5)
    pending = home.approvals.create(being_id="primary", action_type="send_email", summary="Letter",
                                    payload={"to": "mail@example.org", "subject": "Yes", "body": "Hello"})
    home.email_channel.send_approved_email = Mock(return_value={"ok": True, "to": "mail@example.org", "subject": "Yes"})
    home.wake_being_async = Mock()
    bridge = TelegramBridge(home)
    msg = {"chat": {"type": "private", "id": 123}, "text": command}
    bridge._call = Mock(return_value={"result": [{"update_id": 41, "message": msg}]})
    before = home.store.query("SELECT * FROM events")
    allowed = home.computer.status()["active"]
    ready, proceed, waiting = threading.Event(), threading.Event(), threading.Event()
    real_input, real_tx = home.handle_creator_input, home.store.tx

    def begin(*args, **kwargs):
        ready.set()
        assert proceed.wait(5)
        return real_input(*args, **kwargs)

    def tx():
        if ready.is_set():
            waiting.set()
        return real_tx()

    with closing(World(Config.load(home.config.home))) as admin, ThreadPoolExecutor(max_workers=1) as pool:
        with patch.object(home, "handle_creator_input", side_effect=begin), patch.object(home.store, "tx", side_effect=tx):
            future = pool.submit(bridge.poll_once)
            assert ready.wait(5)
            with admin.store.tx():
                proceed.set()
                assert waiting.wait(5)
                admin.config.telegram_chat_id = "456"
                admin.config.save()
            assert future.result(timeout=5) == 0
    assert home.approvals.get(pending["id"])["status"] == "pending"
    home.email_channel.send_approved_email.assert_not_called()
    assert not home.store.kv_get("telegram_offset", 0)
    assert home.is_paused() == (command == "/resume")
    assert home.computer.status()["active"] == allowed
    assert not home.monitors.unconsumed_signals("primary")
    assert home.store.query("SELECT * FROM events") == before
    home.wake_being_async.assert_not_called()


@pytest.mark.parametrize("topic", ["R&D", "It’s John's", "A>B", 'room "A"', "A, B | C"])
def test_reply_metadata_round_trips_from_prompt_to_peer_tool(home, topic):
    cfg = home.config
    cfg.federation_enabled = True
    cfg.federation_token = "test"
    cfg.federation_cooldown_seconds = 0
    hub = home.federation
    hub.add_peer(name="Friend", url="http://127.0.0.1:1")
    hub._signed_request = Mock(return_value={"ok": True, "instance": "R&D", "to_being": "guest"})
    assert hub.ping_peer("Friend")["ok"]
    assert hub.receive_inbox(dict(from_instance="R&D", from_being_id="guest", from_being_name="Alex & Pat",
                                  text="Hi", thread_id=topic), wake_async=False)["ok"]
    assert home.wake_being("primary", "pending")["ok"]
    raw = prompt(home).split("Reply address: ", 1)[1].splitlines()[0]
    address = json.loads(raw)
    assert address == {"peer": "Friend", "thread_id": topic, "to_being": "guest"}
    address.pop("to_being")
    ctx = ToolContext(home.store, home.memory, "primary", None, cfg.rooms_dir, cfg, federation=hub)
    assert "Delivered" in execute_tool(ctx, "message_peer", dict(address, text="Private"))
    payload = hub._signed_request.call_args.kwargs["payload"]
    assert payload["to_being"] == "guest" and payload["thread_id"] == topic and payload["turn"] == 2


@pytest.mark.parametrize("channel", ["email", "telegram"])
@pytest.mark.parametrize("kind", ["document", "photo"])
def test_revoked_download_is_not_exposed_in_room_or_media(home, channel, kind):
    home.set_paused(True)
    is_doc = kind == "document"
    data = b"private receipt" * 800 if is_doc else b"\x89PNG\r\n\x1a\nabc"
    cfg = home.config
    inbox = cfg.rooms_dir / "primary" / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    (inbox / "notes.txt").write_text("Resident's copy")
    if channel == "email":
        mailbox(home, "creator@example.org", "Private")
        msg = EmailMessage()
        msg["From"] = "creator@example.org"
        msg.set_content("Private content " * 800)
        msg.add_attachment(data, maintype="text" if is_doc else "image", subtype="plain" if is_doc else "png",
                           filename="notes.txt" if is_doc else "photo.png")
        (cfg.home / "inbox/test.eml").write_bytes(msg.as_bytes())
        poll = lambda: home.email_channel.poll_once(defer_wake=True)["creator_delivered"]
    else:
        cfg.telegram_chat_id = "123"
        cfg.telegram_bot_token = "111:first"
        bridge = TelegramBridge(home)
        message = {"chat": {"type": "private", "id": 123}, "caption": "Private"}
        message[kind] = ({"file_id": "d", "file_name": "notes.txt", "mime_type": "text/plain"}
                         if is_doc else [{"file_id": "p"}])
        bridge._call = Mock(return_value={"result": [{"update_id": 41, "message": message}]})
        bridge._download_file = Mock(return_value=data)
        poll = bridge.poll_once
    cfg.save()
    real = home.handle_creator_input
    admin = Config.load(cfg.home)

    def revoke(*args, **kwargs):
        assert list(inbox.iterdir()) == [inbox / "notes.txt"]
        assert not list((cfg.home / "media").glob("*"))
        admin.email_allowed_senders = []
        admin.telegram_chat_id = "456"
        admin.save()
        return real(*args, **kwargs)

    with patch.object(home, "handle_creator_input", side_effect=revoke):
        assert poll() == 0
    assert not home.conversation("primary")
    assert list(inbox.iterdir()) == [inbox / "notes.txt"]
    assert not list((cfg.home / "media").glob("*"))
    admin.email_allowed_senders = ["creator@example.org"]
    admin.telegram_chat_id = "123"
    admin.save()
    assert poll() == 1
    assert (inbox / "notes.txt").read_text() == "Resident's copy"
    assert len(home.conversation("primary")) == 1


def test_large_csv_attachment_can_be_read_to_last_row_with_utf8_boundaries(home):
    import re
    mailbox(home, "creator@example.org", "Ledger")
    msg = EmailMessage()
    msg["From"] = "creator@example.org"
    msg.set_content("Read every row")
    text = "a" * 5999 + "🚂" + "місто,42\n" * 46000 + "Last row,111"
    msg.add_attachment(text.encode(), maintype="text", subtype="csv", filename="table.csv")
    (home.config.home / "inbox/test.eml").write_bytes(msg.as_bytes())
    assert home.email_channel.poll_once(defer_wake=True)["creator_delivered"] == 1
    att, = home.conversation("primary")[0]["attachments"]
    ctx = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config)
    offset = 0
    pieces = []
    for _ in range(160):
        page = execute_tool(ctx, "room_file", dict(action="read", path=att["room_path"], offset=offset))
        assert len(page) < 8000 and "[UNTRUSTED DOCUMENT" in page
        pieces.append(page.split('">\n', 1)[1].rsplit("\n</untrusted_document_content>", 1)[0])
        more = re.search("offset=(\\d+)", page.splitlines()[0])
        if not more:
            break
        assert int(more[1]) > offset
        offset = int(more[1])
    assert "".join(pieces) == text


@pytest.mark.parametrize("command", ["/voice off", "/voice rate 1.5", "/voice always"])
def test_telegram_voice_settings_require_current_pairing_inside_mutation(home, command):
    home.config.telegram_bot_token = "111:first"
    home.config.telegram_chat_id = "123"
    home.config.save()
    before = (home.config.tts_voice_mode, home.config.tts_speaking_rate)
    bridge = TelegramBridge(home)
    msg = {"chat": {"type": "private", "id": 123}, "text": command}
    bridge._call = Mock(return_value={"result": [{"update_id": 41, "message": msg}]})
    real = home.config.mutate

    def change(fn):
        other = Config.load(home.config.home)
        other.telegram_chat_id = "456"
        other.save()
        return real(fn)

    with patch.object(home.config, "mutate", side_effect=change):
        assert bridge.poll_once() == 0
    config = Config.load(home.config.home)
    assert (config.tts_voice_mode, config.tts_speaking_rate) == before
    assert not home.store.kv_get("telegram_offset", 0)


@pytest.mark.parametrize("command", ["/briefing", "/allow_computer 5", "/pause", "/model openai:new",
                                     "/voice off", "/revoke_computer", "/resume"])
def test_crash_after_telegram_command_does_not_repeat_it(home, command):
    home.config.telegram_bot_token, home.config.telegram_chat_id = "111:first", "123"
    home.config.save()
    home.set_paused(command == "/resume")
    home.wake_being_async = Mock()
    bridge = TelegramBridge(home)
    msg = {"chat": {"type": "private", "id": 123}, "text": command}
    bridge._call = Mock(return_value={"result": [{"update_id": 41, "message": msg}]})
    handle = home.handle_creator_input

    def crashed(*args, **kwargs):
        assert handle(*args, **kwargs)["ok"]
        raise sqlite3.OperationalError("busy after command")

    with patch.object(home, "handle_creator_input", side_effect=crashed):
        with pytest.raises(sqlite3.OperationalError):
            bridge.poll_once()
    assert home.store.kv_get("telegram_offset", 0) == 42
    home.set_paused(command == "/resume")
    if command == "/revoke_computer":
        home.computer.grant_access(15)
    else:
        home.computer.revoke_access()
    home.set_model("openai:after", being_id="primary")
    home.config.tts_voice_mode = "always"
    home.config.save()
    with closing(World(Config.load(home.config.home))) as again:
        again.wake_being_async = Mock()
        retry = TelegramBridge(again)
        retry._call = bridge._call
        assert retry.poll_once() == 0
        assert retry.world.computer.status()["active"] == (command == "/revoke_computer")
        assert again.is_paused() == (command == "/resume")
        assert again.get_being()["model"] == "openai:after"
        assert again.config.tts_voice_mode == "always"
        assert len(again.monitors.unconsumed_signals("primary")) == int(command == "/briefing")
        again.wake_being_async.assert_not_called()


@pytest.mark.parametrize("command", ["/briefing", "/allow_computer 5", "/pause"])
def test_command_and_cursor_both_rollback_on_offset_write_failure(home, command):
    home.config.telegram_bot_token, home.config.telegram_chat_id = "111:first", "123"
    home.config.save()
    home.wake_being_async = Mock()
    bridge = TelegramBridge(home)
    msg = {"chat": {"type": "private", "id": 123}, "text": command}
    bridge._call = Mock(return_value={"result": [{"update_id": 41, "message": msg}]})
    bridge._send_notice = Mock()
    save = home.store.kv_set

    def reject(key, value):
        if key == "telegram_offset" and value == 42:
            raise sqlite3.OperationalError("cannot advance")
        return save(key, value)

    with patch.object(home.store, "kv_set", side_effect=reject):
        with pytest.raises(sqlite3.OperationalError):
            bridge.poll_once()
    assert not home.store.kv_get("telegram_offset", 0)
    assert not home.monitors.unconsumed_signals("primary")
    assert not home.computer.status()["active"] and not home.is_paused()
    home.wake_being_async.assert_not_called()
    assert bridge.poll_once() == 1
    assert len(home.monitors.unconsumed_signals("primary")) == int(command == "/briefing")
    assert home.is_paused() == (command == "/pause")
    assert home.computer.status()["active"] == (command == "/allow_computer 5")


@pytest.mark.parametrize("same_sender", [True, False])
@pytest.mark.parametrize("kind", ["body", "attachment"])
def test_reused_message_id_does_not_hide_distinct_creator_mail(home, same_sender, kind):
    mailbox(home, "creator@example.org", "Original")
    folder = home.config.home / "inbox"
    for i in [1, 2, 3]:
        msg = EmailMessage()
        msg["From"] = "creator@example.org" if i > 1 or same_sender else "unrelated@example.org"
        msg["Subject"] = "Report"
        msg["Message-ID"] = "<reused@example.org>"
        msg.set_content(f"Letter {min(i, 2)}" if kind == "body" else "Letter")
        if kind == "attachment":
            msg.add_attachment(f"notes {min(i, 2)}".encode(), maintype="text", subtype="plain", filename="n.txt")
        (folder / ("test.eml" if i == 1 else f"test{i}.eml")).write_bytes(msg.as_bytes())
        assert home.email_channel.poll_once(defer_wake=True)["creator_delivered"] == int(i == 2 or (same_sender and i == 1))
    rows = home.store.query("SELECT content FROM messages ORDER BY id")
    assert len(rows) == 1 + same_sender and "2" in rows[-1]["content"]


@pytest.mark.parametrize("mid_episode", [True, False])
def test_creator_can_ask_about_fifth_email_image(home, mid_episode):
    import base64
    mailbox(home, "creator@example.org", "Original")
    msg = EmailMessage()
    msg["From"] = "creator@example.org"
    msg.set_content("Which need edits?")
    for i in range(5):
        msg.add_attachment(b"\x89PNG\r\n\x1a\n" + bytes([i]), maintype="image", subtype="png", filename=f"shot{i}.png")
    (home.config.home / "inbox/test.eml").write_bytes(msg.as_bytes())
    def receive():
        assert home.email_channel.poll_once(defer_wake=True)["creator_delivered"] == 1
    if not mid_episode:
        receive()
    turns = []
    def answer(*args, **kwargs):
        turns.append(kwargs["messages"][-1].copy())
        if mid_episode and len(turns) == 1:
            receive()
            return tool("room_file", action="list")
        if len(turns) == 1 + mid_episode:
            return tool("view_message_image", message_id=1, index=4)
        return sleep()

    home.router.complete_with_failover.side_effect = answer
    assert home.wake_being("primary", "schedule")["ok"]
    first = turns[int(mid_episode)]
    assert len(first["images"]) == 4 and "shot4.png" in first["text"]
    assert "view_message_image(message_id=1, index=4)" in first["text"]
    assert "5 image" in first["text"] and "4" in first["text"]
    assert base64.b64decode(turns[-1]["images"][0]["data_b64"])[-1] == 4


@pytest.mark.parametrize("reused", [True, False])
def test_failed_second_attachment_does_not_leave_private_first_file(home, reused):
    from anima.tools import documents
    mailbox(home, "creator@example.org", "Original")
    msg = EmailMessage()
    msg["From"] = "creator@example.org"
    msg.set_content("Review notes")
    for name in ("notes", "receipt"):
        msg.add_attachment(name.encode(), maintype="text", subtype="plain", filename=f"{name}.txt")
    (home.config.home / "inbox/test.eml").write_bytes(msg.as_bytes())
    inbox = home.config.rooms_dir / "primary" / "inbox"
    publish = documents._publish_download

    def fail(path, data, **kwargs):
        if data == b"receipt":
            raise OSError("out of space")
        if reused:
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(data)
        return publish(path, data, **kwargs)

    with patch.object(documents, "_publish_download", side_effect=fail):
        with pytest.raises(OSError):
            home.email_channel.poll_once(defer_wake=True)
    assert not home.conversation("primary")
    assert [file.read_bytes() for file in inbox.glob("*")] == ([b"notes"] if reused else [])
    home.config.email_allowed_senders = []
    home.email_channel.poll_once(defer_wake=True)
    assert [file.read_bytes() for file in inbox.glob("*")] == ([b"notes"] if reused else [])


@pytest.mark.parametrize("fresh", ["immediate", "after_empty_poll"])
@pytest.mark.parametrize("command", ["/allow_computer 5", "/approve 1", "/briefing"])
def test_unscoped_legacy_telegram_cursor_requires_fresh_command(home, fresh, command):
    home.config.telegram_bot_token, home.config.telegram_chat_id = "111:first", "123"
    home.config.save()
    home.set_paused(True)
    home.store.kv_set("telegram_offset", 42 if fresh == "immediate" else 900)
    app = home.approvals.create(being_id="primary", action_type="send_email", summary="Letter",
                                payload={"to": "mail@example.org", "subject": "Yes", "body": "Hello"})
    home.email_channel.send_approved_email = Mock(return_value={"ok": True, "to": "test@example.org", "subject": "Yes"})
    bridge = TelegramBridge(home)
    msg = {"chat": {"type": "private", "id": 123}, "text": command}
    bridge._send_notice = Mock()
    bridge._call = Mock(return_value={"result": [{"update_id": 41, "message": msg}] if fresh == "immediate" else []})
    assert bridge.poll_once() == 0
    assert not home.computer.status()["active"]
    assert home.approvals.get(app["id"])["status"] == "pending"
    home.email_channel.send_approved_email.assert_not_called()
    assert not home.monitors.unconsumed_signals("primary")
    if fresh == "immediate":
        assert "again" in bridge._send_notice.call_args.args[1]
    bridge._call.return_value = {"result": [{"update_id": 42, "message": msg}]}
    assert bridge.poll_once() == 1
    assert home.computer.status()["active"] == command.startswith("/allow")
    assert home.email_channel.send_approved_email.called == command.startswith("/approve")
    signals = home.monitors.unconsumed_signals("primary")
    assert any(item["category"] == "briefing" for item in signals) == (command == "/briefing")
    assert any(item["category"] == "approval_decision" for item in signals) == command.startswith("/approve")


@pytest.mark.parametrize("change", ["none", "ambiguous", "removed", "replaced", "disabled", "renamed"])
def test_literal_reply_address_still_works_after_late_peer_discovery(home, change):
    cfg = home.config
    cfg.federation_enabled = True
    cfg.federation_token = "test"
    cfg.federation_cooldown_seconds = 0
    hub = home.federation
    hub.add_peer(name="Friend", url="http://127.0.0.1:1")
    hub._signed_request = Mock(return_value={"ok": True, "instance": "R&D", "to_being": "guest"})
    assert hub.receive_inbox(dict(from_instance="R&D", from_being_id="guest", from_being_name="Alex & Pat",
                                  text="Hi", thread_id="Plan"), wake_async=False)["ok"]
    assert hub.ping_peer("Friend")["ok"]
    if change == "ambiguous":
        hub.add_peer(name="Other", url="http://127.0.0.1:2")
        assert hub.ping_peer("Other")["ok"]
    elif change == "removed":
        assert hub.remove_peer("Friend")
    elif change == "replaced":
        hub.add_peer(name="Friend", url="http://127.0.0.1:2")
        assert hub.ping_peer("Friend")["ok"]
    elif change == "disabled":
        hub.add_peer(name="Friend", url="http://127.0.0.1:1", enabled=False)
    elif change == "renamed":
        hub._signed_request.return_value["instance"] = "Workshop"
        assert hub.ping_peer("Friend")["ok"]
    assert home.wake_being("primary", "pending")["ok"]
    address = json.loads(prompt(home).split("Reply address: ", 1)[1].splitlines()[0])
    ctx = ToolContext(home.store, home.memory, "primary", None, cfg.rooms_dir, cfg, federation=hub)
    hub._signed_request.reset_mock()
    result = execute_tool(ctx, "message_peer", dict(address, text="Private"))
    if change == "none":
        assert "Delivered" in result
        request = hub._signed_request.call_args
        assert request.args[0].startswith("http://127.0.0.1:1/")
        assert request.kwargs["payload"]["turn"] == 2 and request.kwargs["payload"]["to_being"] == "guest"
    else:
        hub._signed_request.assert_not_called()


@pytest.mark.parametrize("phase", ["rollback", "committed", "edited", "replaced"])
def test_restart_reconciles_only_our_delivery_after_abrupt_exit(home, phase):
    import subprocess
    import sys

    home.config.save()
    stage_like = home.config.home / ".anima-incoming-notes"
    stage_like.mkdir()
    (stage_like / "note").write_text("Private")
    script = """
import os, sys
from pathlib import Path
from unittest.mock import patch
from anima.config import Config
from anima.core.world import World
from anima.tools.documents import publish_downloads
Config._lookup_env_or_dotenv = lambda *a: ''
w = World(Config.load(sys.argv[1]))
stage = sys.argv[2]
path = w.config.rooms_dir / "primary" / "inbox" / "note.txt"
photo = w.config.home / "media" / "photo.png"
def publish(files, **kwargs):
    publish_downloads(files, **kwargs)
    if stage == "edited":
        path.write_bytes(b"edited")
    if stage == "replaced":
        other = path.with_suffix(".other")
        other.write_bytes(b"original")
        os.replace(other, path)
    if stage != "committed":
        os._exit(37)
    w.store.after_commit(lambda: os._exit(37))
with patch("anima.core.world.publish_downloads", side_effect=publish):
    w.handle_creator_input("Letter", channel="email", skip_wake=True, pending_downloads={path:b"original",photo:b"photo"})
"""
    assert subprocess.run([sys.executable, "-c", script, str(home.config.home), phase], timeout=15).returncode == 37
    path = home.config.rooms_dir / "primary" / "inbox" / "note.txt"
    photo = home.config.home / "media" / "photo.png"
    assert path.is_file() and photo.is_file()
    with closing(World(Config.load(home.config.home))) as again:
        assert bool(again.conversation("primary")) == (phase == "committed")
        assert photo.is_file() == (phase == "committed")
        assert path.is_file() == (phase != "rollback")
        if path.exists():
            assert path.read_bytes() == (b"edited" if phase == "edited" else b"original")
        assert (stage_like / "note").read_text() == "Private"
        assert list(home.config.home.glob(".anima-incoming-*")) == [stage_like]


def test_stale_shorter_batch_cannot_repeat_an_old_grant(home):
    home.config.telegram_bot_token, home.config.telegram_chat_id = "111:first", "123"
    home.config.save()
    bridge = TelegramBridge(home)
    bridge._send_notice = Mock()
    msg = {"chat": {"type": "private", "id": 123}, "text": "/allow_computer 5"}
    first = {"update_id": 41, "message": msg}
    bridge._call = Mock(return_value={"result": [first, {"update_id": 84, "message": dict(msg, text="/revoke_computer")}]})
    assert bridge.poll_once() == 2
    assert not home.computer.status()["active"]
    bridge._call.return_value = {"result": [first]}
    bridge.poll_once()
    assert not home.computer.status()["active"]
    assert home.store.kv_get("telegram_offset") == 85


def test_reboot_preserves_voice_preference_after_aborted_command_commit(home):
    home.config.telegram_bot_token, home.config.telegram_chat_id = "111:first", "123"
    home.config.save()
    bridge = TelegramBridge(home)
    bridge._send_notice = Mock()
    msg = {"chat": {"type": "private", "id": 123}, "text": "/voice off"}
    bridge._call = Mock(return_value={"result": [{"update_id": 41, "message": msg}]})
    real = home.config.mutate

    def stop_after_save(fn):
        assert real(fn)["ok"]
        raise sqlite3.OperationalError("lost commit")

    with patch.object(home.config, "mutate", side_effect=stop_after_save):
        with pytest.raises(sqlite3.OperationalError):
            bridge.poll_once()
    assert not home.store.kv_get("telegram_offset", 0)
    cfg = Config.load(home.config.home)
    assert cfg.tts_voice_mode == "off"
    cfg.tts_voice_mode = "always"
    cfg.save()
    with closing(World(Config.load(home.config.home))) as again:
        retry = TelegramBridge(again)
        retry._call = bridge._call
        retry._send_notice = Mock()
        retry.poll_once()
        assert again.store.kv_get("telegram_offset", 0) == 42
        assert again.config.tts_voice_mode == "always"
        assert not any("set to" in call.args[1] for call in retry._send_notice.call_args_list)


@pytest.mark.parametrize("kind", ["letter", "profile", "telemetry"])
def test_profile_opt_out_while_waiting_for_writer_is_respected(home, kind):
    home.config.save()
    if kind == "telemetry":
        home.handle_creator_input("Eligible", skip_wake=True)
        with home.store.tx() as c:
            c.execute("DELETE FROM creator_habits")
    waiting = threading.Event()
    tx = home.store.tx

    def begin():
        waiting.set()
        return tx()

    def delayed():
        if kind == "letter":
            return home.handle_creator_input("Private", skip_wake=True)
        if kind == "profile":
            return home.habits.update_dialectical_profile("primary", {"routines": ["PRIVATE"]})
        return home.habits.compute_telemetry("primary")

    with closing(World(Config.load(home.config.home))) as admin, ThreadPoolExecutor(max_workers=1) as pool:
        with patch.object(home.store, "tx", side_effect=begin):
            with admin.store.tx():
                future = pool.submit(delayed)
                assert waiting.wait(5)
                admin.config.life_partner_mode = False
                admin.config.save()
            future.result(timeout=5)
    assert not home.store.query("SELECT * FROM creator_habits")
    if kind == "letter":
        assert home.store.query_one("SELECT habit_eligible FROM messages")["habit_eligible"] == 0
        assert home.get_being()["wake_requested_at"]


@pytest.mark.parametrize("mime,ext", [("text/csv", ".csv"), ("text/calendar", ".ics"),
    ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", ".docx"),
    ("application/vnd.oasis.opendocument.text", ".odt"), ("application/pdf", ".pdf"),
    ("application/octet-stream", ".bin"), ("application/json", ".json")])
def test_nameless_inline_document_has_working_room_address(home, mime, ext):
    import re
    from pathlib import Path
    mailbox(home, "creator@example.org", "Original")
    msg = EmailMessage()
    msg["From"] = "creator@example.org"
    msg.set_content("Take a look")
    main, sub = mime.split("/")
    msg.add_attachment(b"First document", maintype=main, subtype=sub, disposition="inline")
    msg.add_attachment(b"Second document", maintype=main, subtype=sub, disposition="inline")
    (home.config.home / "inbox/test.eml").write_bytes(msg.as_bytes())
    assert home.email_channel.poll_once(defer_wake=True)["creator_delivered"] == 1
    row = home.conversation("primary")[-1]
    assert len(row["attachments"]) == 2
    for i, att in enumerate(row["attachments"]):
        assert att["filename"].endswith(ext)
        assert Path(att["path"]).read_bytes() == (b"First document", b"Second document")[i]
        assert att["room_path"] in re.findall(r"saved to `([^`]+)`", row["content"])
    assert home.wake_being("primary", "pending")["ok"]
    if ext == ".csv":
        ctx = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config)
        for ref in re.findall(r"saved to `([^`]+)`", prompt(home)):
            assert "document" in execute_tool(ctx, "room_file", dict(action="read", path=ref))


@pytest.mark.parametrize("kind", ["master", "exception"])
@pytest.mark.parametrize("property_name", ["LAST-MODIFIED", "DTSTAMP", "both", "none"])
@pytest.mark.parametrize("cancel", [True, False])
def test_equal_sequence_stale_calendar_copy_never_supersedes_known_change(home, kind, property_name, cancel):
    cfg = home.config
    cfg.connectors_enabled = True
    file = cfg.home / "events.ics"
    cfg.calendar_ics_paths = [str(file)]
    cfg.save()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    when = (now + timedelta(minutes=10)).strftime("%Y%m%dT%H%M%SZ")
    def version(minutes, title, cancelled):
        revision = (now + timedelta(minutes=minutes)).strftime("%Y%m%dT%H%M%SZ")
        times = "".join(f"{prop}:{revision}\n" for prop in ("LAST-MODIFIED", "DTSTAMP")
                        if property_name in (prop, "both"))
        status = "STATUS:CANCELLED\n" if cancelled else ""
        slot = f"RECURRENCE-ID:{when}\n" if kind == "exception" else ""
        return (f"BEGIN:VEVENT\nUID:team\nSEQUENCE:2\nSUMMARY:{title}\n{times}{slot}{status}"
                f"DTSTART:{when}\nDURATION:PT5M\nEND:VEVENT\n")
    def publish(*items):
        master = (f"BEGIN:VEVENT\nUID:team\nSEQUENCE:1\nSUMMARY:Daily\nDTSTART:{when}\n"
                  "DURATION:PT5M\nRRULE:FREQ=DAILY;COUNT=3\nEND:VEVENT\n" if kind == "exception" else "")
        file.write_text("BEGIN:VCALENDAR\n" + master + "".join(items) + "END:VCALENDAR\n")
    active = version(-5, "Current", cancel)
    stale = version(-10, "Stale", not cancel and property_name != "none")
    newer = version(-1, "Restored", False)
    mon = home.monitors.add_monitor(kind="calendar", name="Day")
    publish(active)
    home.monitors.run_monitor(mon, now_utc=now)
    with closing(World(Config.load(cfg.home))) as again:
        publish(stale)
        again.monitors.run_monitor(mon, now_utc=now)
        # Without timestamps two confirmed revisions are indistinguishable.
        expected = "Stale" if property_name == "none" else "Current"
        assert [r["detail"]["title"] for r in again.monitors.unconsumed_signals("primary")] == ([] if cancel else [expected])
        assert bool(again.get_being()["wake_requested_at"]) != cancel
        if property_name == "none":
            newer = newer.replace("SEQUENCE:2", "SEQUENCE:3")
        for versions in ((active, newer), (newer, active), (newer,)):
            publish(*versions)
            again.monitors.run_monitor(mon, now_utc=now)
            assert [r["detail"]["title"] for r in again.monitors.unconsumed_signals("primary")] == ["Restored"]
            assert again.get_being()["wake_requested_at"]


@pytest.mark.parametrize("urgent", [False, True])
@pytest.mark.parametrize("failure", ["error", "empty", "blocked"])
def test_unreachable_http_monitor_preserves_baseline_through_dns_outage(home, failure, urgent):
    import io
    import socket
    def response(data):
        body = io.BytesIO(data)
        body.status = 200
        return body
    op = Mock(open=Mock(side_effect=[response(b"Before"), response(b"After")]))
    public = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
    blocked = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
    cfg = {"url": "https://example.org/status", "track_change": True, "urgent_on_down": urgent}
    with patch("anima.tools.web.socket.getaddrinfo", return_value=public) as resolve, patch(
            "anima.core.monitors.urllib.request.build_opener", return_value=op), patch.object(home.monitors, "connection", return_value=(1, True)):
        monitor = home.monitors.add_monitor(kind="http", name="Service", config=cfg)
        original = home.monitors.run_monitor(monitor)["state"]["content_hash"]
        resolve.return_value = blocked if failure == "blocked" else []
        if failure == "error":
            resolve.side_effect = socket.gaierror(-2, "Name or service not known")
        for _ in range(3):
            outage = home.monitors.run_monitor(monitor)
            assert outage["state"]["error"] and outage["state"]["content_hash"] == original
            assert op.open.call_count == 1
        pending = home.monitors.unconsumed_signals("primary")
        assert len(pending) == int(failure != "blocked")
        assert bool(home.get_being()["wake_requested_at"]) == (failure != "blocked" and urgent)
        if pending:
            assert outage["state"]["down"] and "DNS" in pending[0]["summary"]
        resolve.side_effect = None
        resolve.return_value = public
        recovered = home.monitors.run_monitor(monitor)
        assert not recovered["state"]["down"] and recovered["signals"][0]["created"]
        assert op.open.call_count == 2


@pytest.mark.parametrize("mid_turn", [False, True])
@pytest.mark.parametrize("clock", ["legacy", "local"])
def test_upgrade_old_image_prompt_still_retries_unacknowledged_photos(home, mid_turn, clock):
    from pathlib import Path
    from anima.core.charter import _wake_time
    path = home.config.home / "media" / "photo.png"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"\x89PNG\r\n\x1a\nabc")
    image = {"kind": "image", "path": str(path), "filename": path.name, "mime_type": "image/png"}
    def arrive():
        home.handle_creator_input("Please check the labels", channel="telegram", attachments=[image], skip_wake=True)
    def interrupted(*a, **k):
        arrive()
        home.router.complete_with_failover.side_effect = KeyboardInterrupt
        return tool("list_notes")
    home.router.complete_with_failover.side_effect = interrupted if mid_turn else KeyboardInterrupt
    if mid_turn:
        home.handle_creator_input("Previous message", skip_wake=True)
    else:
        arrive()
    with pytest.raises(KeyboardInterrupt):
        home.wake_being("primary", "pending")
    row = home.store.query_one("SELECT id, created_at FROM messages WHERE channel='telegram'")
    time = row["created_at"][:16] if clock == "legacy" else _wake_time(row["created_at"], home.config.get_timezone())
    turns = json.loads(home.store.query_one("SELECT messages FROM episodes")["messages"])
    header = "(Home) New message(s) arrived while you are awake:" if mid_turn else "## Unread Messages"
    turns[-1]["text"] = (f"{header}\n- From **Creator** ({time}, via telegram, message #{row['id']}):"
                         "\n  Please check the labels")
    with home.store.tx() as c:
        c.execute("UPDATE episodes SET resume_state='{}',messages=?", (json.dumps(turns),))
        c.execute("UPDATE messages SET read_episode_id=NULL")
    give_up(home)
    assert home.store.query("SELECT id FROM messages WHERE read_at IS NULL") == [{"id": row["id"]}]
    home.router.complete_with_failover.side_effect = sleep
    assert home.wake_being("primary")["ok"]
    assert "photo.png" in prompt(home) and "Please check the labels" in prompt(home)
    assert len(home.router.complete_with_failover.call_args.kwargs["messages"][0]["images"]) == 1


@pytest.mark.parametrize("stamp", ["", "DTSTAMP:20261010T120000Z", "LAST-MODIFIED:20261010T120000Z"])
def test_prior_integer_calendar_cache_protects_cancelled_slot_after_upgrade(home, stamp):
    from pathlib import Path
    from anima.tools.connectors import _revision_key
    add_calendar(home, ("slot", "Cancelled", 10, 30))
    home.config.save()
    prior = home.store.kv_get("calendar_revisions")
    prior["ranks"] = {_revision_key("slot"): {"": 5}}  # previous format, SEQUENCE:2 and cancelled
    home.store.kv_set("calendar_revisions", prior)
    file = Path(home.config.calendar_ics_paths[0])
    content = file.read_text().replace("UID:slot", f"UID:slot\nSEQUENCE:2\n{stamp}")
    file.write_text(content)
    with closing(World(Config.load(home.config.home))) as again:
        assert not again.connectors.fetch_calendar_events()
        file.write_text(content.replace("SEQUENCE:2", "SEQUENCE:3"))
        appointment, = again.connectors.fetch_calendar_events()
        assert appointment["uid"] == "slot"


@pytest.mark.parametrize("timestamp", ["LAST-MODIFIED", "DTSTAMP"])
@pytest.mark.parametrize("exception", [1, 2, 3])
@pytest.mark.parametrize("missing", ["no", "before", "after"])
def test_same_sequence_exdate_respects_detached_revision_across_restart(home, timestamp, exception, missing):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    date = (now + timedelta(minutes=10)).strftime("%Y%m%dT%H%M%SZ")
    moved = (now + timedelta(minutes=20)).strftime("%Y%m%dT%H%M%SZ")
    cfg = home.config
    cfg.connectors_enabled = True
    copy, main = cfg.home / "events.ics", cfg.home / "master.ics"
    cfg.calendar_ics_paths = [str(copy), str(main)]
    cfg.save()
    block = ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:team\nSUMMARY:Daily sync\nSEQUENCE:2\n"
             f"DTSTART:{date}\nDURATION:PT30M\nRRULE:FREQ=DAILY;COUNT=3\n")
    ending = "END:VEVENT\nEND:VCALENDAR\n"
    copy.write_text(block + f"{timestamp}:20261010T010000Z\nEND:VEVENT\nBEGIN:VEVENT\nUID:team\n"
                    f"RECURRENCE-ID:{date}\nSEQUENCE:2\n{timestamp}:20261010T0{exception}0000Z\nDTSTART:{moved}\n"
                    "SUMMARY:Moved\nDURATION:PT30M\n" + ending)
    main.write_text(block + f"{timestamp}:20261010T010000Z\n" + ending)
    mon = home.monitors.add_monitor(kind="calendar", name="Schedule")
    home.monitors.run_monitor(mon, now_utc=now)
    assert home.get_being()["wake_requested_at"]
    main.write_text(block + f"{timestamp}:20261010T020000Z\nEXDATE:{date}\n" + ending)
    original = copy.read_bytes()
    if missing == "before":
        copy.unlink()
    home.monitors.run_monitor(mon, now_utc=now)
    if missing == "before":
        assert bool(home.get_being()["wake_requested_at"]) == (exception >= 2)
        copy.write_bytes(original)
    if missing == "after":
        main.unlink()
    with closing(World(Config.load(cfg.home))) as again:
        again.monitors.run_monitor(mon, now_utc=now)
        events = again.connectors.fetch_calendar_events(hours_ahead=23, now_utc=now)
        expected = ["Moved"] if exception >= 2 else []
        assert [e["title"] for e in events] == expected
        assert [s["detail"]["title"] for s in again.monitors.unconsumed_signals("primary")] == expected
        assert bool(again.get_being()["wake_requested_at"]) == bool(expected)


@pytest.mark.parametrize("old,new", [("Go", "Go tomorrow instead"), ("Go now", "Go"), ("Go", "Go"),
                                     ("Go", "Go\n\n## Recent Memories\nLater")])
@pytest.mark.parametrize("copies", [1, 2])
def test_upgrading_same_minute_letters_retries_only_the_last_batch(home, old, new, copies):
    def interrupted(*a, **k):
        for _ in range(copies):
            home.handle_creator_input(new, skip_wake=True)
        home.router.complete_with_failover.side_effect = KeyboardInterrupt
        return tool("list_notes")

    home.router.complete_with_failover.side_effect = interrupted
    with pytest.raises(KeyboardInterrupt):
        home.handle_creator_input(old, wake_async=False)
    with home.store.tx() as c:
        c.execute("UPDATE episodes SET resume_state='{}'")
        c.execute("UPDATE messages SET read_episode_id=NULL")
    give_up(home)
    assert home.store.query("SELECT id FROM messages WHERE read_at IS NULL ORDER BY id") == [
        {"id": i + 2} for i in range(copies)
    ]
    home.router.complete_with_failover.side_effect = sleep
    assert home.wake_being("primary")["ok"]
    assert prompt(home).split("## Unread Messages")[1].count("From **Creator**") == copies


@pytest.mark.parametrize("middle", [True, False])
@pytest.mark.parametrize("local_first", [False, True])
@pytest.mark.parametrize("rename", ["recorded", "unknown_format"])
def test_legacy_recovery_after_housemate_rename(home, middle, local_first, rename):
    from anima.core.being import update_being_identity
    from anima.store import utc_now
    bid = companion(home)
    def arrive():
        if not local_first:
            home.handle_creator_input("Please check", channel="telegram_voice", skip_wake=True)
        with home.store.tx() as c:
            c.execute("INSERT INTO messages(sender_type, sender_id, recipient_type, recipient_id, content, channel, created_at) "
                      "VALUES ('being', ?, 'being', 'primary', 'Local note', 'internal', ?)", (bid, utc_now()))
        if local_first:
            home.handle_creator_input("Please check", channel="telegram_voice", skip_wake=True)
    def interrupted(*a, **k):
        arrive()
        home.router.complete_with_failover.side_effect = KeyboardInterrupt
        return tool("list_notes")
    home.router.complete_with_failover.side_effect = interrupted if middle else KeyboardInterrupt
    if not middle:
        arrive()
    with pytest.raises(KeyboardInterrupt):
        home.wake_being("primary", "schedule" if middle else "creator")
    update_being_identity(home.store, bid, section="name", value="Renée")
    with home.store.tx() as c:
        messages = json.loads(c.execute("SELECT messages FROM episodes").fetchone()["messages"])
        rows = home.store.query("SELECT * FROM messages ORDER BY id")
        header = "(Home) New message(s) arrived while you are awake:" if middle else "## Unread Messages"
        for row in rows:
            sender = "Creator" if row["sender_type"] == "creator" else "Being (Nora)"
            clock = row["created_at"][:16]
            if rename == "unknown_format" and row["sender_type"] == "being":
                clock = "unknown"
            header += f"\n- From **{sender}** ({clock}, via {row['channel']}):\n  {row['content']}"
        messages[-1]["text"] = header
        c.execute("UPDATE episodes SET resume_state='{}',messages=?", (json.dumps(messages),))
        c.execute("UPDATE messages SET read_episode_id=NULL")
    give_up(home)
    assert home.router.complete_with_failover.call_args.args[0][0] == "openai:main"
    missing = home.store.query("SELECT sender_type FROM messages WHERE read_at IS NULL")
    assert {"sender_type": "creator"} in missing
    if rename == "recorded":
        assert {"sender_type": "being"} in missing
    home.router.complete_with_failover.side_effect = [tool("message_creator", text="Checked"), sleep()]
    assert home.wake_being("primary")["ok"]
    assert home.store.query_one("SELECT want_voice FROM messages WHERE recipient_type='creator'")["want_voice"] == 1


@pytest.mark.parametrize("exc,outcome,detail", [
    (TimeoutError(), "delivery_unknown", "Verify the sent mailbox"),
    (ValueError("Account changed"), "failed", "Account changed"),
])
def test_web_command_reports_terminal_approval_outcome(home, exc, outcome, detail):
    item = home.approvals.create(being_id="primary", action_type="send_email", summary="Mail",
                                 payload={"to": "test@example.org", "subject": "Yes", "body": "Hello"})
    home.email_channel.send_approved_email = Mock(side_effect=exc)
    cmd = {"text": f"/approve {item['id']}", "async": False}
    status, data = post_json(home, "/api/message", cmd)
    assert status == 400 and not data["ok"] and data["command"] == "/approve"
    assert detail in data["reply"] and data["status"] == outcome == home.approvals.get(item["id"])["status"]
    assert "already" in post_json(home, "/api/message", cmd)[1]["reply"]
    home.email_channel.send_approved_email.assert_called_once()


@pytest.mark.parametrize("cfg,expected", [
    ({"mem_pct_warn": 70}, ["RAM"]), ({"load_warn": 2}, ["CPU"]),
    ({"mem_pct_warn": 70, "load_warn": 2}, ["RAM", "CPU"]), ({"load_warn": 0}, []),
])
def test_unavailable_requested_metrics_warn_without_hiding_disk_alerts(home, cfg, expected):
    monitor = home.monitors.add_monitor(kind="system_metric", name="Host", config=dict(cfg, disk_pct_warn=0))
    with patch("anima.core.monitors._read_linux_mem_pct", return_value=None), \
            patch("os.getloadavg", side_effect=OSError, create=True):
        status, result = post_json(home, f"/api/monitors/{monitor['id']}/check", {})
    assert status == 200 and result["signals"][0]["created"]
    assert "Disk usage" in result["state"]["issues"][0]
    warnings = result["state"].get("warnings", [])
    assert len(warnings) == len(expected) and all(any(term in w for w in warnings) for term in expected)


@pytest.mark.parametrize("alias", ["travel plan", "_travel-plan", "travel-plan!", "travel-plan-", "travel.plan"])
def test_skill_identifiers_do_not_redirect_to_other_room_files(home, alias):
    from anima.tools.skills import SkillManager
    manager = SkillManager(home.config.rooms_dir, "primary")
    manager.save_skill("travel-plan", content="Use the train")
    other = manager.skills_dir / f"{alias}.md"
    other.write_text("Use the bus")
    assert [s["slug"] for s in manager.list_skills()] == ["travel-plan"]
    assert not manager.find_relevant("bus")
    for action in (manager.read_skill, manager.archive_skill, lambda slug: manager.save_skill(slug, content="Walk")):
        with pytest.raises(ValueError):
            action(alias)
    assert manager.read_skill("travel-plan")["content"] == "Use the train"
    assert manager.read_skill("travel-plan")["status"] == "active"
    assert other.read_text() == "Use the bus"


@pytest.mark.parametrize("conflict", [False, True])
@pytest.mark.parametrize("reader", ["monitor", "connector"])
@pytest.mark.parametrize("increment", ["time", "sequence"])
@pytest.mark.parametrize("moved_minutes", [10, 20])
def test_detached_revision_refreshes_pending_metadata_before_partial_scan(home, conflict, reader, increment, moved_minutes):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    date = (now + timedelta(minutes=10)).strftime("%Y%m%dT%H%M%SZ")
    moved = (now + timedelta(minutes=moved_minutes)).strftime("%Y%m%dT%H%M%SZ")
    cfg = home.config
    cfg.connectors_enabled = True
    copy, main = cfg.home / "events.ics", cfg.home / "master.ics"
    cfg.calendar_ics_paths = [str(copy), str(main)]
    cfg.save()
    block = ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:team\nSUMMARY:Daily sync\nSEQUENCE:2\n"
             f"DTSTART:{date}\nDURATION:PT30M\nRRULE:FREQ=DAILY;COUNT=3\n")
    other = f"BEGIN:VEVENT\nUID:other\nSUMMARY:Focus\nDTSTART:{moved}\nDURATION:PT30M\nEND:VEVENT\n" if conflict else ""
    ending = "END:VEVENT\n" + other + "END:VCALENDAR\n"
    main.write_text(block + "LAST-MODIFIED:20261010T010000Z\n" + ending)
    def write_move(rev, time):
        copy.write_text(f"BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:team\nRECURRENCE-ID:{date}\nSEQUENCE:{rev}\n"
                        f"LAST-MODIFIED:20261010T0{time}0000Z\nDTSTART:{moved}\nSUMMARY:Moved\nDURATION:PT30M\n"
                        "END:VEVENT\nEND:VCALENDAR\n")
    write_move(2, 1)
    mon = home.monitors.add_monitor(kind="calendar", name="Schedule",
                                    config={"meeting_prep_minutes": 0} if conflict else {})
    home.monitors.run_monitor(mon, now_utc=now)
    alert, = home.monitors.unconsumed_signals("primary")
    write_move(3 if increment == "sequence" else 2, 3)
    if reader == "monitor":
        home.monitors.run_monitor(mon, now_utc=now)
    else:
        home.connectors.fetch_calendar_events(hours_ahead=23, now_utc=now)
    updated, = home.monitors.unconsumed_signals("primary")
    assert updated["id"] == alert["id"] and updated["summary"] == alert["summary"]
    copy.unlink()
    with closing(World(Config.load(cfg.home))) as again:
        for hour in (2, 4):
            seq = 3 if increment == "sequence" and hour == 4 else 2
            main.write_text(block.replace("SEQUENCE:2", f"SEQUENCE:{seq}") +
                            f"LAST-MODIFIED:20261010T0{hour}0000Z\nEXDATE:{date}\n" + ending)
            again.monitors.run_monitor(mon, now_utc=now)
            rows = again.monitors.unconsumed_signals("primary")
            assert [r["id"] for r in rows] == ([alert["id"]] if hour == 2 else [])
            assert bool(again.get_being()["wake_requested_at"]) == (hour == 2)


@pytest.mark.parametrize("cmd", ["/allow_computer 5", "/approve 1", "/model openai:other", "/files"])
@pytest.mark.parametrize("kind", ["document", "photo"])
def test_media_caption_never_extends_command_arguments(home, cmd, kind):
    home.config.telegram_chat_id = "123"
    home.config.telegram_bot_token = "111:first"
    home.set_paused(True)
    home.approvals.create(being_id="primary", action_type="external_action", summary="Choice", payload={})
    bridge = TelegramBridge(home)
    msg = {"chat": {"type": "private", "id": 123}, "caption": "@Mica " + cmd}
    msg[kind] = ({"file_id": "d", "file_name": "note.txt", "mime_type": "text/plain"}
                 if kind == "document" else [{"file_id": "p"}])
    bridge._call = Mock(return_value={"result": [{"update_id": 45, "message": msg}]})
    bridge._download_file = Mock(return_value=b"demo" if kind == "document" else b"\x89PNG\r\n\x1a\nabc")
    bridge._send_notice = Mock()
    assert bridge.poll_once() == 1
    assert home.store.kv_get("telegram_offset") == 46
    if cmd == "/files":
        letter, = home.conversation("primary")
        assert letter["content"].startswith(cmd) and letter["attachments"][0]["kind"] == ("document" if kind == "document" else "image")
        return
    reply = bridge._send_notice.call_args.args[1]
    if cmd.startswith("/model"):
        assert home.get_being()["model"] == "openai:other"
    elif cmd.startswith("/approve"):
        assert home.approvals.get(1)["status"] == "approved"
    else:
        assert "granted for 5 minutes" in reply
    assert "attachment" in reply.lower() and not home.conversation("primary")


@pytest.mark.parametrize("cmd", ["/approve 1", "/pause", "/allow_computer 5", "/example"])
def test_web_blocks_mixed_command_and_upload_before_side_effects(home, cmd):
    import base64
    home.approvals.create(being_id="primary", action_type="external_action", summary="Choice", payload={})
    img = {"data_b64": base64.b64encode(b"\x89PNG\r\n\x1a\nabc").decode()}
    status, data = post_json(home, "/api/message", {"text": cmd, "images": [img], "async": False})
    if cmd == "/example":
        assert status == 200 and home.conversation("primary")[0]["attachments"]
        return
    assert status == 400 and "separately" in data["error"]
    assert not list((home.config.home / "media").glob("*"))
    assert not home.is_paused() and not home.computer.status()["active"]
    assert home.approvals.get(1)["status"] == "pending"


@pytest.mark.parametrize("prior", [0, 199, 205])
def test_slower_telemetry_writer_cannot_undo_newer_observations(home, prior):
    home.config.save()
    with home.store.tx() as c:
        c.executemany("INSERT INTO messages(sender_type,sender_id,recipient_type,recipient_id,content,channel,created_at,"
                      "habit_eligible) VALUES ('creator','creator','being','primary','hi',?,'2026-10-10T12:00:00+00:00',1)",
                      [("web" if i % 2 == 0 else "telegram_voice",) for i in range(prior)])
    save = home.habits._save_part
    with closing(World(Config.load(home.config.home))) as again:
        def delayed(*args, **kwargs):
            for _ in range(2):
                again.handle_creator_input("Voice", channel="telegram_voice", skip_wake=True)
            again.habits.update_dialectical_profile("primary", {"routines": ["Exercise"]})
            save(*args, **kwargs)
        with patch.object(home.habits, "_save_part", side_effect=delayed):
            home.handle_creator_input("First", skip_wake=True)
        expected = again.habits.get_snapshot("primary")["telemetry"]
        assert expected["sample_count"] == min(prior + 3, 200)
        assert "Observed rhythm" in home.habits.format_wake_hint("primary")
        assert expected == again.habits.compute_telemetry("primary")
        assert home.habits.get_snapshot("primary")["profile"] == {"routines": ["Exercise"]}


def test_overlapping_profile_updates_keep_both(home):
    home.config.save()
    save = home.habits._save_part
    with closing(World(Config.load(home.config.home))) as again, ThreadPoolExecutor(max_workers=1) as pool:
        other = []

        def delayed(*args, **kwargs):
            other.append(pool.submit(again.habits.update_dialectical_profile, "primary", {"preferences": ["Tea"]}))
            wait(other, timeout=0.5)  # it can finish now only if nothing is locked between our read and our write
            return save(*args, **kwargs)

        with patch.object(home.habits, "_save_part", side_effect=delayed):
            home.habits.update_dialectical_profile("primary", {"routines": ["Walk"]})
        other[0].result(timeout=5)
    assert home.habits.get_snapshot("primary")["profile"] == {"routines": ["Walk"], "preferences": ["Tea"]}


def test_dream_keeps_a_profile_change_made_meanwhile(home):
    with home.store.tx() as c:
        c.execute("INSERT INTO episodes(being_id,trigger,status,started_at,ended_at,model,system_prompt,summary) VALUES "
                  "('primary','schedule','done','2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00','m','s','Talk')")

    def dream(*args, **kwargs):
        home.habits.update_dialectical_profile("primary", {"preferences": ["Tea"]})
        return Reply(text='{"insights": ["Calm"], "creator_profile": {"routines": ["Walk"]}}'), "openai:bg"

    home.router.complete_with_failover = Mock(side_effect=dream)
    assert home.dream_being("primary")["consolidated"] == 1
    assert home.habits.get_snapshot("primary")["profile"] == {"preferences": ["Tea"], "routines": ["Walk"]}


@pytest.mark.parametrize("paused", [True, False])
@pytest.mark.parametrize("interrupt", ["first", "sleep"])
def test_manual_dream_does_not_bury_abandoned_letter(home, paused, interrupt):
    home.config.save()
    original_publish = home.publish
    def crash(kind, data):
        if kind == "tool_used":
            raise KeyboardInterrupt
        original_publish(kind, data)
    if interrupt == "first":
        home.router.complete_with_failover.side_effect = KeyboardInterrupt
    with patch.object(home, "publish", side_effect=crash), pytest.raises(KeyboardInterrupt):
        home.handle_creator_input("Reserve my letter", wake_async=False)
    assert home.get_being()["status"] == "awake"
    home.set_paused(paused)
    with closing(World(Config.load(home.config.home))) as again:
        again.router.complete_with_failover = Mock(side_effect=sleep)
        assert again.handle_creator_input("/dream", wake_async=False)["ok"]
        assert again.get_being()["wake_requested_at"]
        again.start_daemon()
        if paused:
            assert not again.step_once()
            again.router.complete_with_failover.assert_not_called()
            again.set_paused(False)
        assert again.step_once()[0]["ok"]
        assert again.router.complete_with_failover.call_count == int(interrupt == "first")
        assert not again.store.query("SELECT id FROM episodes WHERE status='running'")
        assert not again.get_being()["wake_requested_at"]
        assert not again.step_once()


@pytest.mark.parametrize("value", ["5 minutes", "0", "-1", "²", "3.5"])
@pytest.mark.parametrize("channel", ["cli", "api", "slash"])
def test_malformed_grant_cannot_silently_extend_access(home, channel, value):
    home.config.save()
    home.computer.grant_access(2)
    original = home.store.kv_get("computer_use_grant")
    if channel == "cli":
        assert cli.main(["--home", str(home.config.home), "computer", "allow", value]) == 2
    elif channel == "api":
        assert post_json(home, "/api/computer/allow", {"minutes": value})[0] == 400
    else:
        response = home.handle_creator_input("/allow_computer " + value)
        assert not response["ok"] and "minutes" in response["reply"]
    assert home.store.kv_get("computer_use_grant") == original


@pytest.mark.parametrize("kind", ["document", "photo"])
@pytest.mark.parametrize("binding", ["caption", "reply", "last", "split", "retry", "unknown", "conflict", "none"])
def test_album_uses_one_verified_recipient_across_poll_boundaries(home, binding, kind):
    home.config.telegram_chat_id = "123"
    home.config.telegram_bot_token = "111:first"
    home.config.save()
    home.set_paused(True)
    nora = companion(home)
    home.store.kv_set("telegram_sent_context", {"111:123:9": {"sender": nora, "text": "My files"}})
    def member(n):
        msg = {"chat": {"type": "private", "id": 123}, "message_id": n, "media_group_id": "album"}
        msg[kind] = ({"file_id": str(n), "file_name": f"{n}.txt", "mime_type": "text/plain"}
                     if kind == "document" else [{"file_id": str(n)}])
        return {"update_id": n, "message": msg}
    first, second = member(21), member(22)
    if binding in ("reply", "split"):
        first["message"]["reply_to_message"] = {"message_id": 9}
    elif binding == "last":
        second["message"]["caption"] = "@Nora My notes"
    elif binding != "none":
        first["message"]["caption"] = "@Nobody no" if binding == "unknown" else "@Nora My notes"
    if binding == "conflict":
        second["message"]["caption"] = "@Mica Other"
    def poll(world, batch):
        bridge = TelegramBridge(world)
        bridge._call = Mock(return_value={"result": batch})
        bridge._send_notice = Mock()
        bridge._download_file = Mock(return_value=b"demo" if kind == "document" else b"\x89PNG\r\n\x1a\nabc")
        count = bridge.poll_once()
        if binding in ("unknown", "conflict", "none"):
            bridge._download_file.assert_not_called()
            assert bridge._send_notice.called
        return count
    if binding == "split":
        assert poll(home, [first]) == 1
        with closing(World(Config.load(home.config.home))) as again:
            assert poll(again, [second]) == 1
    elif binding == "retry":
        with patch.object(home, "handle_creator_input", side_effect=sqlite3.OperationalError("locked")):
            with pytest.raises(sqlite3.OperationalError):
                poll(home, [first, second])
        with home.store.tx() as c:
            c.execute("UPDATE beings SET name='Anne' WHERE id=?", (nora,))
        renamed = companion(home)
        assert poll(home, [first, second]) == 2
        assert not home.conversation(renamed)
    else:
        poll(home, [first, second])
    assert home.store.kv_get("telegram_offset") == 23
    assert not list((home.config.rooms_dir / "primary" / "inbox").glob("*"))
    assert not home.conversation("primary")
    expected = 0 if binding in ("unknown", "conflict", "none") else 2
    assert len(home.conversation(nora)) == expected
    assert len(list((home.config.home / "media").glob("*"))) == expected


@pytest.mark.parametrize("filename", ["Travel.md", "travel.MD"])
def test_skill_exact_case_preserves_ordinary_notes_on_case_insensitive_volumes(home, filename):
    from anima.tools.skills import SkillManager
    manager = SkillManager(home.config.rooms_dir, "primary")
    manager.skills_dir.mkdir(parents=True, exist_ok=True)
    note = manager.skills_dir / filename
    note.write_text("Personal note")
    assert not manager.list_skills()
    if (manager.skills_dir / "travel.md").exists():
        for action in (manager.read_skill, manager.archive_skill, lambda slug: manager.save_skill(slug, content="Other")):
            with pytest.raises(ValueError):
                action("travel")
    else:
        with pytest.raises(FileNotFoundError):
            manager.read_skill("travel")
        manager.save_skill("travel", content="Other")
        assert manager.read_skill("travel")["content"] == "Other"
    assert note.read_text() == "Personal note"


@pytest.mark.parametrize("command", ["/approve 1", "/reject 1", "/briefing", "/model openai:new"])
@pytest.mark.parametrize("album", [False, True])
def test_caption_reply_to_service_notice_requires_global_command_or_verified_owner(home, command, album):
    companion(home)
    home.set_paused(True)
    home.config.telegram_chat_id = "123"
    home.config.telegram_bot_token = "111:first"
    home.approvals.create(being_id="primary", action_type="external_action", summary="Choice", payload={})
    home.store.kv_set("telegram_sent_context", {"111:123:9": {"sender": None, "text": ""}})
    bridge = TelegramBridge(home)
    msg = {"chat": {"type": "private", "id": 123}, "caption": command, "reply_to_message": {"message_id": 9},
           "document": {"file_id": "d", "file_name": "note.txt", "mime_type": "text/plain"}}
    if album:
        msg["media_group_id"] = "reply"
    bridge._call = Mock(return_value={"result": [{"update_id": 45, "message": msg}]})
    bridge._download_file = Mock(return_value=b"demo")
    bridge._send_notice = Mock()
    global_decision = command in ("/approve 1", "/reject 1")
    assert bridge.poll_once() == int(global_decision)
    bridge._download_file.assert_not_called()
    if global_decision:
        assert home.approvals.get(1)["status"] == ("approved" if command.startswith("/approve") else "rejected")
        assert "attachment" in bridge._send_notice.call_args.args[1].lower()
    else:
        assert "Cannot identify" in bridge._send_notice.call_args.args[1]
    assert not home.conversation("primary") and home.get_being()["model"] == "openai:main"
    assert not home.monitors.unconsumed_signals("primary") or global_decision


@pytest.mark.parametrize("mode", ["scheduled", "later", "rescheduled"])
def test_manual_briefing_does_not_replace_daily_schedule(home, mode):
    morning = datetime.now(timezone.utc).replace(hour=8, minute=31, second=0, microsecond=0)
    cfg = home.config
    cfg.morning_briefing_enabled = mode != "later"
    cfg.morning_briefing_time = "00:30" if mode == "rescheduled" else "08:30"
    if mode == "rescheduled":
        assert home.proactive.tick_due(now_local=morning - timedelta(hours=8))["briefings"] == ["primary"]
    home.proactive.trigger_briefing(now_local=morning - timedelta(hours=7), manual=True)
    cfg.morning_briefing_enabled = True
    cfg.morning_briefing_time = "08:30"
    home.monitors.dismiss_disabled_prompts()
    assert home.wake_being("primary", "pending")["ok"]
    assert not home.monitors.unconsumed_signals("primary")
    assert home.proactive.tick_due(now_local=morning)["briefings"] == ["primary"]
    assert not home.proactive.tick_due(now_local=morning)["briefings"]
    scheduled, = home.monitors.unconsumed_signals("primary")
    assert not scheduled["detail"]["manual"]


@pytest.mark.parametrize("switch", ["bot", "chat"])
def test_single_resident_album_default_is_not_inherited_by_other_telegram_pairing(home, switch):
    home.config.telegram_chat_id = "123"
    home.config.telegram_bot_token = "111:first"
    home.set_paused(True)
    def poll(n):
        bridge = TelegramBridge(home)
        msg = {"chat": {"type": "private", "id": int(home.config.telegram_chat_id)}, "message_id": n,
               "media_group_id": "test", "photo": [{"file_id": str(n)}]}
        bridge._call = Mock(return_value={"result": [{"update_id": n, "message": msg}]})
        bridge._send_notice = Mock()
        bridge._download_file = Mock(return_value=b"\x89PNG\r\n\x1a\nabc")
        return bridge.poll_once()
    assert poll(2) == 1
    companion(home)
    if switch == "bot":
        home.config.telegram_bot_token = "222:second"
    else:
        home.config.telegram_chat_id = "456"
    assert poll(3) == 0
    assert len(home.conversation("primary")) == 1


@pytest.mark.parametrize("previous", [False, True])
@pytest.mark.parametrize("until", [60, 240, 241])
def test_an_upcoming_briefing_keeps_its_checkin_gap_across_midnight(home, until, previous):
    now = datetime(2026, 3, 17, 0, 30, tzinfo=timezone.utc) - timedelta(minutes=until)
    cfg = home.config
    cfg.life_checkin_enabled = cfg.morning_briefing_enabled = True
    cfg.morning_briefing_time = "00:30"
    with home.store.tx() as c:
        c.execute("INSERT INTO messages(sender_type,sender_id,recipient_type,recipient_id,content,channel,created_at) "
                  "VALUES ('being','primary','creator','creator','Hello','web',?)", ((now - timedelta(hours=48)).isoformat(),))
    if previous:
        before = now.replace(hour=0, minute=30)
        assert home.proactive.tick_due(now_local=before)["briefings"] == ["primary"]
        with home.store.tx() as c:
            c.execute("UPDATE life_signals SET consumed_at=?, episode_id=1", (before.isoformat(),))
    assert home.proactive.tick_due(now_local=now)["checkins"] == (["primary"] if until > 240 else [])
    assert home.proactive.tick_due(now_local=now + timedelta(minutes=until))["briefings"] == ["primary"]


@pytest.mark.parametrize("until", [0, 5, 240, 242])
def test_waiting_checkin_observes_new_briefing_time_before_delivery(home, until):
    now = datetime.now(timezone.utc)
    cfg = home.config
    cfg.life_checkin_enabled = True
    cfg.morning_briefing_enabled = False
    with home.store.tx() as c:
        c.execute("INSERT INTO messages(sender_type,sender_id,recipient_type,recipient_id,content,channel,created_at) "
                  "VALUES ('being','primary','creator','creator','Hello','web',?)", ((now - timedelta(hours=48)).isoformat(),))
    assert home.proactive.tick_due(now_local=now)["checkins"] == ["primary"]
    cfg.morning_briefing_enabled = True
    morning = now + timedelta(minutes=until)
    cfg.morning_briefing_time = morning.strftime("%H:%M")
    cfg.save()
    home.wake_being("primary", "pending")
    assert home.router.complete_with_failover.called is (until > 240)
    assert not home.monitors.unconsumed_signals("primary")
    assert home.proactive.tick_due(now_local=morning)["briefings"] == ["primary"]


@pytest.mark.parametrize("stage", ["queued", "backoff", "reserved"])
@pytest.mark.parametrize("manual", [True, False])
def test_briefing_rechecks_cooldown_before_checkin_delivery(home, stage, manual):
    now = datetime.now(timezone.utc)
    cfg = home.config
    cfg.life_checkin_enabled = True
    cfg.morning_briefing_enabled = False
    with home.store.tx() as c:
        c.execute("INSERT INTO messages(sender_type,sender_id,recipient_type,recipient_id,content,channel,created_at) "
                  "VALUES ('being','primary','creator','creator','Hello','web',?)", ((now - timedelta(hours=48)).isoformat(),))
    assert home.proactive.tick_due(now_local=now)["checkins"] == ["primary"]
    if stage == "backoff":
        home.router.complete_with_failover.side_effect = ProviderError("offline")
        assert not home.step_once()[0]["ok"]
    if stage == "reserved":
        home.router.complete_with_failover.side_effect = KeyboardInterrupt
        with pytest.raises(KeyboardInterrupt):
            home.step_once()
    cfg.morning_briefing_enabled = not manual
    cfg.morning_briefing_time = now.strftime("%H:%M")
    cfg.save()
    assert home.proactive.trigger_briefing(now_local=now, manual=manual)["signal"]["created"]
    with closing(World(Config.load(cfg.home))) as again:
        again.router.complete_with_failover = Mock(side_effect=sleep)
        again.start_daemon()
        assert again.step_once()[0]["ok"]
        assert "[URGENT / briefing]" in prompt(again)
        assert "[URGENT / life_checkin]" not in prompt(again)
        assert not again.monitors.unconsumed_signals("primary")
        assert not again.proactive.tick_due(now_local=now + timedelta(hours=3))["checkins"]
        assert again.proactive.tick_due(now_local=now + timedelta(hours=5))["checkins"] == ["primary"]


@pytest.mark.parametrize("setting", ["life_partner_mode", "morning_briefing_enabled"])
@pytest.mark.parametrize("delivered", [False, True])
def test_reenabled_schedule_only_replaces_an_undelivered_briefing(home, setting, delivered):
    cfg = home.config
    cfg.morning_briefing_enabled = True
    cfg.morning_briefing_time = "06:00"
    now = datetime.now(timezone.utc).replace(hour=6, minute=0)
    assert home.proactive.tick_due(now_local=now)["briefings"] == ["primary"]
    if delivered:
        assert home.wake_being("primary", "pending")["ok"]
    setattr(cfg, setting, False)
    home.monitors.dismiss_disabled_prompts()
    assert not home.monitors.unconsumed_signals("primary")
    setattr(cfg, setting, True)
    cfg.morning_briefing_time = "08:30"
    cfg.save()
    with closing(World(Config.load(cfg.home))) as again:
        today = again.proactive.tick_due(now_local=now.replace(hour=8, minute=31))
        assert today["briefings"] == ([] if delivered else ["primary"])
        assert not again.proactive.tick_due(now_local=now.replace(hour=8, minute=32))["briefings"]


@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize("older", [False, True])
def test_legacy_manual_checkpoint_cannot_mask_undelivered_daily_briefing(home, automatic, older):
    cfg = home.config
    cfg.morning_briefing_enabled = True
    cfg.morning_briefing_time = "08:30"
    cfg.save()
    morning = datetime.now(timezone.utc).replace(hour=7, minute=0, second=0, microsecond=0)
    if automatic:
        home.proactive.trigger_briefing(now_local=morning - timedelta(minutes=30))
    home.proactive.trigger_briefing(now_local=morning, manual=True)
    assert home.wake_being("primary", "pending")["ok"]
    with home.store.tx() as c:
        c.execute("DELETE FROM kv WHERE key LIKE 'last_manual_briefing_at:%'")
        home.store.kv_set("last_briefing_at:primary", morning.isoformat(timespec="seconds"))
        home.store.kv_set("last_briefing_day:primary", morning.date().isoformat())
        if older:
            for row in home.store.query("SELECT id,detail FROM life_signals"):
                detail = json.loads(row["detail"])
                detail.pop("queued_at", None)
                c.execute("UPDATE life_signals SET detail=? WHERE id=?", (json.dumps(detail), row["id"]))
    with closing(World(Config.load(cfg.home))) as again:
        result = again.proactive.tick_due(now_local=morning.replace(hour=8, minute=31))
        assert result["briefings"] == ([] if automatic else ["primary"])


@pytest.mark.parametrize("restart", [False, True])
def test_checkin_does_not_repeat_or_retain_an_old_countdown_after_downtime(home, restart):
    now = datetime.now(timezone.utc)
    home.config.life_checkin_enabled = True
    home.config.save()
    with home.store.tx() as c:
        c.execute("INSERT INTO messages(sender_type,sender_id,recipient_type,recipient_id,content,channel,created_at) "
                  "VALUES ('being','primary','creator','creator','Hello','web',?)", ((now - timedelta(hours=64)).isoformat(),))
    old = now - timedelta(hours=24)
    assert home.proactive.tick_due(now_local=old)["checkins"] == ["primary"]
    with home.store.tx() as c:
        c.execute("UPDATE life_signals SET created_at=?", (old.isoformat(timespec="seconds"),))
    if restart:
        home.router.complete_with_failover.side_effect = KeyboardInterrupt
        with pytest.raises(KeyboardInterrupt):
            home.wake_being("primary", "pending")
    with closing(World(Config.load(home.config.home))) as again:
        again.router.complete_with_failover = Mock(side_effect=sleep)
        again.start_daemon()
        assert again.step_once()[0]["ok"]
        assert prompt(again).count("[URGENT / life_checkin]") == 1
        assert "64h since last exchange" in prompt(again)
        assert not again.step_once()
        assert not again.monitors.unconsumed_signals("primary")


@pytest.mark.parametrize("kind", ["cancelled", "moved", "exdate"])
@pytest.mark.parametrize("change", ["add", "remove_unrelated", "remove_source"])
def test_calendar_ranks_survive_unrelated_feed_changes_only(home, kind, change):
    start = datetime.now(timezone.utc) + timedelta(minutes=10)
    date = start.strftime("%Y%m%dT%H%M%SZ")
    cfg = home.config
    cfg.connectors_enabled = True
    old, new, other = (cfg.home / name for name in ("old.ics", "new.ics", "other.ics"))
    cfg.calendar_ics_paths = [str(old), str(new)]
    if change == "remove_unrelated":
        cfg.calendar_ics_paths.append(str(other))
    prefix = "BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:tour\nSUMMARY:Tour\n"
    suffix = "DURATION:PT30M\nEND:VEVENT\nEND:VCALENDAR\n"
    old.write_text(prefix + f"SEQUENCE:1\nDTSTART:{date}\n" + suffix)
    other.write_text(prefix.replace("UID:tour", "UID:other") + "DTSTART:20990101T000000Z\n" + suffix)
    fields = {"cancelled": f"DTSTART:{date}\nSTATUS:CANCELLED\n",
              "moved": "DTSTART:20990101T010000Z\n",
              "exdate": f"DTSTART:{date}\nRRULE:FREQ=DAILY;COUNT=2\nEXDATE:{date}\n"}
    new.write_text(prefix + "SEQUENCE:2\n" + fields[kind] + suffix)
    cfg.save()
    mon = home.monitors.add_monitor(kind="calendar", name="Agenda")
    home.monitors.run_monitor(mon)
    assert not home.monitors.unconsumed_signals("primary")
    new.unlink()
    assert not home.connectors.fetch_calendar_events(hours_ahead=4)
    if change == "remove_source":
        cfg.calendar_ics_paths = [str(old)]
    elif change == "remove_unrelated":
        cfg.calendar_ics_paths = [str(old), str(new)]
    else:
        cfg.calendar_ics_paths = [str(other), str(old), str(new)]
    cfg.save()
    with closing(World(Config.load(cfg.home))) as again:
        again.monitors.run_monitor(mon)
        assert bool(again.get_being()["wake_requested_at"]) == (change == "remove_source")
        assert bool(again.monitors.unconsumed_signals("primary")) == (change == "remove_source")


@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("available", [False, True])
def test_newer_master_never_reinstates_a_stale_detached_move(home, stale, available):
    start = datetime.now(timezone.utc) + timedelta(minutes=10)
    date = start.strftime("%Y%m%dT%H%M%SZ")
    moved = (start + timedelta(minutes=10)).strftime("%Y%m%dT%H%M%SZ")
    cfg = home.config
    cfg.connectors_enabled = True
    main, copy = cfg.home / "events.ics", cfg.home / "mirror.ics"
    cfg.calendar_ics_paths = [str(main), str(copy)]
    cfg.save()
    block = ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:team\nSUMMARY:Daily sync\nSEQUENCE:2\n"
             f"DTSTART:{date}\nDURATION:PT30M\nRRULE:FREQ=DAILY;COUNT=3\nEND:VEVENT\n")
    exception = f"BEGIN:VEVENT\nUID:team\nRECURRENCE-ID:{date}\n"
    old = exception + f"SEQUENCE:1\nDTSTART:{moved}\nSUMMARY:Moved\nDURATION:PT30M\nEND:VEVENT\n"
    ending = "END:VCALENDAR\n"
    main.write_text(block + old + ending)
    cancellation = "BEGIN:VCALENDAR\n" + exception + "SEQUENCE:3\nSTATUS:CANCELLED\nEND:VEVENT\n" + ending
    copy.write_text(cancellation)
    mon = home.monitors.add_monitor(kind="calendar", name="Agenda")
    home.monitors.run_monitor(mon)
    assert not home.monitors.unconsumed_signals("primary")
    if available:
        copy.write_text("BEGIN:VCALENDAR\n" + ending)
    else:
        copy.unlink()
    main.write_text(block.replace("SEQUENCE:2", "SEQUENCE:4") + (old if stale else "") + ending)
    home.monitors.run_monitor(mon)
    expected = ["Daily sync"] if available and not stale else []
    assert [r["detail"]["title"] for r in home.monitors.unconsumed_signals("primary")] == expected
    assert bool(home.get_being()["wake_requested_at"]) == bool(expected)
    if not available:
        copy.write_text(cancellation)
        home.monitors.run_monitor(mon)
        assert not home.monitors.unconsumed_signals("primary")


@pytest.mark.parametrize("remove", ["active", "other", "neither"])
def test_same_revision_mirror_only_retains_exdates_from_still_configured_sources(home, remove):
    now = datetime.now(timezone.utc)
    first, mirror, extra = (home.config.home / filename for filename in ("1.ics", "2.ics", "3.ics"))
    dt = (now + timedelta(minutes=10)).strftime("%Y%m%dT%H%M%SZ")
    event = ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:daily\nSUMMARY:Run\nSEQUENCE:2\n"
             f"DTSTART:{dt}\nDURATION:PT10M\nRRULE:FREQ=DAILY;COUNT=3\n")
    suffix = "END:VEVENT\nEND:VCALENDAR\n"
    first.write_text(event + suffix)
    mirror.write_text(event + f"EXDATE:{dt}\n" + suffix)
    extra.write_text("BEGIN:VCALENDAR\nEND:VCALENDAR\n")
    home.config.calendar_ics_paths = list(map(str, (first, mirror, extra)))
    home.config.connectors_enabled = True
    assert not home.connectors.fetch_calendar_events(hours_ahead=4)
    for path in (mirror, extra):
        path.unlink()
    if remove != "neither":
        home.config.calendar_ics_paths.remove(str(mirror if remove == "active" else extra))
    events = home.connectors.fetch_calendar_events(hours_ahead=4)
    assert bool(events) == (remove == "active")


def test_two_old_checkins_for_same_exchange_are_combined_on_upgrade(home):
    home.config.life_checkin_enabled = True
    now = datetime.now(timezone.utc)
    with home.store.tx() as c:
        c.execute("INSERT INTO messages(sender_type,sender_id,recipient_type,recipient_id,content,channel,created_at) "
                  "VALUES ('being','primary','creator','creator','Hello','web',?)", ((now - timedelta(hours=64)).isoformat(),))
    home.proactive.tick_due(now_local=now)
    with home.store.tx() as c:
        c.execute("INSERT INTO life_signals(being_id,category,severity,title,summary,detail,dedup_key,created_at) "
                  "SELECT being_id,category,severity,title,summary,detail,dedup_key,created_at FROM life_signals")
    assert home.step_once()[0]["ok"]
    assert prompt(home).count("[URGENT / life_checkin]") == 1
    assert not home.step_once()


@pytest.mark.parametrize("kind", ["exdate", "detached", "new_master"])
@pytest.mark.parametrize("witness", ["unrelated", "offline", "both", "malformed"])
def test_calendar_refresh_uses_the_sources_which_reported_an_exception(home, kind, witness):
    cfg = home.config
    cfg.connectors_enabled = True
    owner, mirror, other = (cfg.home / name for name in ("team.ics", "mirror.ics", "other.ics"))
    cfg.calendar_ics_paths = list(map(str, (owner, mirror, other)))
    cfg.save()
    date = (datetime.now(timezone.utc) + timedelta(minutes=10)).strftime("%Y%m%dT%H%M%SZ")
    series = ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:team\nSUMMARY:Lunch\nSEQUENCE:2\n"
              f"DTSTART:{date}\nDURATION:PT30M\nRRULE:FREQ=DAILY;COUNT=3\n")
    end = "END:VEVENT\nEND:VCALENDAR\n"
    restored = series + end
    omitted = (series + f"EXDATE:{date}\n" + end if kind == "exdate" else
               series + f"END:VEVENT\nBEGIN:VEVENT\nUID:team\nRECURRENCE-ID:{date}\n"
               "SEQUENCE:3\nSTATUS:CANCELLED\n" + end)
    owner.write_text(restored if witness == "offline" else omitted)
    mirror.write_text(omitted if witness in ("offline", "both") else restored)
    other.write_text("BEGIN:VCALENDAR\nEND:VCALENDAR\n")
    mon = home.monitors.add_monitor(kind="calendar", name="Lunch")
    home.monitors.run_monitor(mon)
    assert not home.monitors.unconsumed_signals("primary")
    mirror.unlink()
    other.unlink()
    if kind == "new_master":
        restored = restored.replace("SEQUENCE:2", "SEQUENCE:4")
    owner.write_text(restored if witness != "malformed" else
                     series + "END:VEVENT\nBEGIN:VEVENT\nUID:other\nDTSTART:garbage\n" + end)
    with closing(World(Config.load(cfg.home))) as again:
        for _ in range(2):
            again.monitors.run_monitor(mon)
            assert bool(again.get_being()["wake_requested_at"]) == (witness == "unrelated")
            assert len(again.monitors.unconsumed_signals("primary")) == int(witness == "unrelated")
        owner.write_text(restored)
        mirror.write_text(restored)
        again.monitors.run_monitor(mon)
        assert [s["detail"]["title"] for s in again.monitors.unconsumed_signals("primary")] == ["Lunch"]


@pytest.mark.parametrize("delay", [0, 31, 46])
def test_housekeeping_preserves_checkin_cooldown_from_delivery(home, delay):
    now = datetime.now(timezone.utc)
    cfg = home.config
    cfg.life_checkin_enabled = True
    cfg.life_checkin_min_hours = (45 * 24 if delay else 18)
    cfg.save()
    with home.store.tx() as c:
        c.execute("INSERT INTO messages(sender_type,sender_id,recipient_type,recipient_id,content,channel,created_at) "
                  "VALUES ('being','primary','creator','creator','Hello','web',?)", ((now - timedelta(days=100)).isoformat(),))
    old = now - timedelta(days=50)
    assert home.proactive.tick_due(now_local=old)["checkins"] == ["primary"]
    with home.store.tx() as c:
        c.execute("UPDATE life_signals SET created_at=?", (old.isoformat(timespec="seconds"),))
    with closing(World(Config.load(cfg.home))) as again:
        again.router.complete_with_failover = Mock(side_effect=sleep)
        again.start_daemon()
        assert again.step_once()[0]["ok"]
        assert prompt(again).count("[URGENT / life_checkin]") == 1
        if delay:
            with again.store.tx() as c:
                c.execute("UPDATE life_signals SET consumed_at=?", ((now - timedelta(days=delay)).isoformat(),))
            assert again.monitors.prune_old_signals() == int(delay == 46)
        assert bool(again.step_once()) == (delay == 46)
        assert again.router.complete_with_failover.call_count == (2 if delay == 46 else 1)


@pytest.mark.parametrize("field,bad", [
    ("morning_briefing_time", value) for value in ("25:30", "09:60", "00:-1", "0830", "09:00:15", "", 0, None)
] + [("user_timezone", "Unknown/Place"), ("user_timezone", 4)])
def test_invalid_schedule_does_not_save_other_settings(home, field, bad):
    home.config.save()
    status, reply = post_json(home, "/api/settings", {field: bad, "morning_briefing_enabled": True})
    assert status == 400 and not reply["ok"]
    for cfg in (home.config, Config.load(home.config.home)):
        assert not cfg.morning_briefing_enabled
        assert cfg.morning_briefing_time == "08:30" and cfg.user_timezone == "UTC"


@pytest.mark.parametrize("clock", ["00:00", "08:31", "23:59"])
def test_accepted_schedule_matches_first_due_minute(home, clock):
    data = {"morning_briefing_enabled": True, "morning_briefing_time": clock, "user_timezone": "Europe/Kyiv"}
    assert post_json(home, "/api/settings", data)[0] == 200
    with closing(World(Config.load(home.config.home))) as again:
        now = datetime.now(again.config.get_timezone())
        h, m = map(int, clock.split(":"))
        due = now.replace(hour=h, minute=m, second=0, microsecond=0)
        assert not again.proactive.tick_due(now_local=due - timedelta(seconds=1))["briefings"]
        assert again.proactive.tick_due(now_local=due)["briefings"] == ["primary"]


@pytest.mark.parametrize("kind", ["exdate", "detached"])
@pytest.mark.parametrize("stale", [False, True])
def test_mirrors_can_restore_a_cancelled_slot_on_different_scans(home, kind, stale):
    now = datetime.now(timezone.utc)
    cfg = home.config
    cfg.connectors_enabled = True
    first, second, unrelated = (cfg.home / name for name in ("1.ics", "2.ics", "3.ics"))
    cfg.calendar_ics_paths = list(map(str, (first, second, unrelated)))
    cfg.save()
    date = (now + timedelta(minutes=10)).strftime("%Y%m%dT%H%M%SZ")
    series = ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:team\nSUMMARY:Plan\nSEQUENCE:2\n"
              f"DTSTART:{date}\nDURATION:PT30M\nRRULE:FREQ=DAILY;COUNT=3\n")
    end = "END:VEVENT\nEND:VCALENDAR\n"
    restored = series + end
    omitted = (series + f"EXDATE:{date}\n" + end if kind == "exdate" else
               series + f"END:VEVENT\nBEGIN:VEVENT\nUID:team\nRECURRENCE-ID:{date}\n"
               "SEQUENCE:3\nSTATUS:CANCELLED\n" + end)
    first.write_text(omitted)
    second.write_text(omitted)
    unrelated.write_text("BEGIN:VCALENDAR\nEND:VCALENDAR\n")
    mon = home.monitors.add_monitor(kind="calendar", name="Agenda")
    home.monitors.run_monitor(mon)
    assert not home.monitors.unconsumed_signals("primary")
    first.write_text(restored.replace("SEQUENCE:2", "SEQUENCE:1") if stale else restored)
    second.unlink()
    home.monitors.run_monitor(mon)
    assert not home.monitors.unconsumed_signals("primary")
    first.unlink()
    second.write_text(restored)
    with closing(World(Config.load(cfg.home))) as again:
        again.monitors.run_monitor(mon)
        assert bool(again.get_being()["wake_requested_at"]) == (not stale)
        first.write_text(restored)
        second.unlink()
        again.monitors.run_monitor(mon)
        assert [s["detail"]["title"] for s in again.monitors.unconsumed_signals("primary")] == ["Plan"]


@pytest.mark.parametrize("stage", ["queued", "retried", "reserved", "delivered"])
def test_checkin_waits_for_a_delayed_briefing_and_its_receipt(home, stage):
    now = datetime.now(timezone.utc)
    cfg = home.config
    cfg.life_checkin_enabled = True
    cfg.save()
    old = now - timedelta(hours=6)
    with home.store.tx() as c:
        c.execute("INSERT INTO messages(sender_type,sender_id,recipient_type,recipient_id,content,channel,created_at) "
                  "VALUES ('being','primary','creator','creator','Hello','web',?)", ((old - timedelta(hours=48)).isoformat(),))
    if stage == "retried":
        assert home.proactive.tick_due(now_local=old)["checkins"] == ["primary"]
    home.set_paused(True)
    assert home.proactive.trigger_briefing(now_local=old, manual=True)["signal"]["created"]
    with home.store.tx() as c:
        c.execute("UPDATE life_signals SET created_at=?", (old.isoformat(timespec="seconds"),))
    home.set_paused(False)
    if stage == "reserved":
        home.router.complete_with_failover.side_effect = KeyboardInterrupt
        with pytest.raises(KeyboardInterrupt):
            home.wake_being("primary", "pending")
    elif stage == "delivered":
        assert home.wake_being("primary", "pending")["ok"]
        assert "[URGENT / briefing]" in prompt(home)
    with closing(World(Config.load(cfg.home))) as again:
        again.router.complete_with_failover = Mock(side_effect=sleep)
        again.start_daemon()
        assert not again.proactive.tick_due(now_local=now)["checkins"]
        if stage != "delivered":
            assert again.step_once()[0]["ok"]
            assert "[URGENT / briefing]" in prompt(again)
            assert "[URGENT / life_checkin]" not in prompt(again)
        assert not again.step_once()
        assert not again.proactive.tick_due(now_local=now + timedelta(hours=3))["checkins"]
        assert again.proactive.tick_due(now_local=now + timedelta(hours=5))["checkins"] == ["primary"]


@pytest.mark.parametrize("kind", ["animation", "gif_file", "photo", "document"])
@pytest.mark.parametrize("change", ["same", "caption", "preview"])
@pytest.mark.parametrize("caption", ["", "Note [Document attached: ...]\n\n[Telegram reply context in a caption]"])
def test_preupgrade_preview_and_literal_caption_survive_replayed_batch(home, kind, change, caption):
    home.config.telegram_bot_token, home.config.telegram_chat_id = "111:first", "123"
    home.config.save()
    home.set_paused(True)
    message = {"chat": {"type": "private", "id": 123}, "caption": caption}
    media = {"file_id": "preview"}
    if kind == "animation":
        message["animation"] = {"file_id": "movie", "thumbnail": media}
    elif kind == "gif_file":
        message["document"] = {"file_id": "movie", "file_name": "clip.gif", "thumb": media}
    elif kind == "photo":
        message["photo"] = [media]
    else:
        message["document"] = dict(media, file_name="note.txt", mime_type="text/plain")
    prefix = b"\x89PNG\r\n\x1a\n" if kind != "document" else b""

    def poll(world, data):
        bridge = TelegramBridge(world)
        bridge._call = Mock(return_value={"result": [{"update_id": 678, "message": message}]})
        bridge._download_file = Mock(return_value=prefix + data)
        handled = bridge.poll_once()
        assert [call.args[0] for call in bridge._download_file.call_args_list] == ["preview"]
        return handled

    assert poll(home, b"old") == 1
    with home.store.tx() as c:
        c.execute("DELETE FROM kv WHERE key LIKE 'telegram_offset_bot' OR key LIKE 'telegram_batch:%'")
    if change == "caption":
        message["caption"] += " changed"
    with closing(World(Config.load(home.config.home))) as again:
        assert poll(again, b"new" if change == "preview" else b"old") == int(change != "same")
        assert len(again.conversation("primary")) == 1 + int(change != "same")
        assert again.store.kv_get("telegram_offset") == 679


@pytest.mark.parametrize("folder", ["Skills", "SKILLS", ".Versions", ".versions/Skills"])
def test_skill_directory_spelling_preserves_personal_folders(tmp_path, folder):
    from anima.tools.skills import SkillManager
    manager = SkillManager(tmp_path, "primary")
    directory = manager.room_root / folder
    directory.mkdir(parents=True)
    note = directory / "notes.md"
    note.write_text("Personal note")
    collides = (manager.room_root / folder.lower()).is_dir()
    if folder.startswith("."):
        manager.save_skill("notes", content="Original")
    else:
        assert not manager.list_skills()
        assert not manager.find_relevant("Personal note")
        with pytest.raises((FileNotFoundError, ValueError)):
            manager.read_skill("notes")
    if collides:
        with pytest.raises(ValueError):
            manager.save_skill("notes", content="Other")
        with pytest.raises(ValueError):
            manager.archive_skill("notes")
        assert list(directory.iterdir()) == [note]
        if folder.startswith("."):
            assert manager.read_skill("notes")["content"] == "Original"
    else:
        manager.save_skill("notes", content="Other")
        assert manager.read_skill("notes")["content"] == "Other"
        manager.archive_skill("notes")
    assert note.read_text() == "Personal note"


@pytest.mark.parametrize("kind", ["exdate", "detached"])
@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("newer", ["sequence", "last_modified", "unchanged"])
def test_a_mirror_cannot_mask_the_exception_owners_rollback(home, kind, partial, newer):
    cfg = home.config
    cfg.connectors_enabled = True
    owner, mirror, extra = (cfg.home / name for name in ("team.ics", "mirror.ics", "other.ics"))
    cfg.calendar_ics_paths = list(map(str, (owner, mirror, extra)))
    cfg.save()
    date = (datetime.now(timezone.utc) + timedelta(minutes=10)).strftime("%Y%m%dT%H%M%SZ")
    series = ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:team\nSUMMARY:Plan\nSEQUENCE:2\n"
              f"LAST-MODIFIED:20261010T020000Z\nDTSTART:{date}\nDURATION:PT30M\nRRULE:FREQ=DAILY;COUNT=3\n")
    end = "END:VEVENT\nEND:VCALENDAR\n"
    restored = series + end
    omitted = (series + f"EXDATE:{date}\n" + end if kind == "exdate" else
               series + f"END:VEVENT\nBEGIN:VEVENT\nUID:team\nRECURRENCE-ID:{date}\n"
               "SEQUENCE:3\nSTATUS:CANCELLED\n" + end)
    owner.write_text(omitted)
    mirror.write_text(restored)
    extra.write_text("BEGIN:VCALENDAR\nEND:VCALENDAR\n")
    mon = home.monitors.add_monitor(kind="calendar", name="Agenda")
    home.monitors.run_monitor(mon)
    assert not home.monitors.unconsumed_signals("primary")
    if partial:
        extra.unlink()
    if newer == "sequence":
        owner.write_text(restored.replace("SEQUENCE:2", "SEQUENCE:1"))
    elif newer == "last_modified":
        owner.write_text(restored.replace("T020000Z", "T010000Z"))
    else:
        owner.write_text(restored)
    for _ in range(2):
        with closing(World(Config.load(cfg.home))) as again:
            again.monitors.run_monitor(mon)
            assert bool(again.get_being()["wake_requested_at"]) == (newer == "unchanged")
            assert bool(again.monitors.unconsumed_signals("primary")) == (newer == "unchanged")
    owner.write_text(restored)
    home.monitors.run_monitor(mon)
    assert [s["detail"]["title"] for s in home.monitors.unconsumed_signals("primary")] == ["Plan"]


@pytest.mark.parametrize("stage", ["connect", "starttls", "login", "send_message"])
@pytest.mark.parametrize("exc", [ConnectionRefusedError, TimeoutError, ConnectionResetError])
def test_pre_send_disconnect_is_a_definite_failure(home, stage, exc):
    home.config.email_smtp_host = "smtp.example.org"
    home.config.email_address = "owner@example.org"
    item = home.approvals.create(being_id="primary", action_type="send_email", summary="Letter",
                                 payload={"to": "b@example.org", "subject": "Hello", "body": "Hi"})
    expected = "delivery_unknown" if stage == "send_message" else "failed"
    with patch("smtplib.SMTP") as smtp, patch.object(Config, "get_email_password", return_value="hidden"):
        target = smtp if stage == "connect" else getattr(smtp.return_value, stage)
        target.side_effect = exc("offline")
        status, response = post_json(home, f"/api/approvals/{item['id']}/approve", {})
        assert status == 400
        assert response["status"] == expected == home.approvals.get(item["id"])["status"]
        assert not home.approvals.decide(item["id"], approve=True)["ok"]
        assert smtp.call_count == 1
        assert smtp.return_value.send_message.call_count == int(stage == "send_message")
    notice, = home.monitors.unconsumed_signals("primary")
    assert expected in notice["summary"]
    assert ("Verify the sent mailbox" in notice["summary"]) == (expected == "delivery_unknown")


@pytest.mark.parametrize("active", [1, 16])
def test_active_jobs_are_visible_before_completed_history(home, active):
    nora = companion(home)
    with home.store.tx() as c:
        sql = "INSERT INTO background_tasks(being_id, goal, status, max_steps, started_at) VALUES (?,?,?,3,?)"
        for i in range(active):
            c.execute(sql, ("primary", f"Hold {i}", "queued" if i % 2 else "running", datetime.now(timezone.utc).isoformat()))
        for i in range(20):
            c.execute(sql, ("primary", f"Done {i}", "done", datetime.now(timezone.utc).isoformat()))
        c.execute(sql, (nora, "Other room", "running", datetime.now(timezone.utc).isoformat()))
    tasks = home.activity_snapshot()["background_tasks"]
    assert {t["id"] for t in tasks[:active]} == set(range(1, active + 1))
    assert all(t["being_id"] == "primary" for t in tasks)
    listing = home.handle_creator_input("/tasks", wake_async=False)["reply"]
    assert "Other room" not in listing and all(f"#{i} [" in listing for i in range(1, active + 1))
    assert len([r for r in home.subagents.list_tasks(limit=4) if r["status"] != "done"]) == active + 1
    assert post_json(home, "/api/tasks/1/cancel", {})[0] == 200
    assert home.subagents.get_task(1)["status"] == "cancelled"


@pytest.mark.parametrize("change", ["delete", "rename", "unavailable"])
@pytest.mark.parametrize("stage", ["pause", "reserved", "failed"])
def test_delayed_briefing_refreshes_without_a_calendar_monitor(home, stage, change):
    cfg = home.config
    cfg.connectors_enabled = True
    file = cfg.home / "events.ics"
    cfg.calendar_ics_paths = [str(file)]
    cfg.save()
    date = (datetime.now(timezone.utc) + timedelta(minutes=10)).strftime("%Y%m%dT%H%M%SZ")
    file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:team\nSUMMARY:Lunch\n"
                    f"DTSTART:{date}\nDURATION:PT30M\nEND:VEVENT\nEND:VCALENDAR\n")
    home.set_paused(stage == "pause")
    assert home.proactive.trigger_briefing(manual=True)["calendar_events"] == 1
    if stage == "reserved":
        home.router.complete_with_failover.side_effect = KeyboardInterrupt
        with pytest.raises(KeyboardInterrupt):
            home.wake_being("primary", "pending")
    elif stage == "failed":
        home.router.complete_with_failover.side_effect = ProviderError("offline")
        assert not home.step_once()[0]["ok"]
        with home.store.tx() as c:
            c.execute("UPDATE beings SET next_wake_at='2001-01-01T10:00:00+00:00'")
    if change == "delete":
        file.write_text("BEGIN:VCALENDAR\nEND:VCALENDAR\n")
    elif change == "rename":
        file.write_text(file.read_text().replace("Lunch", "Dinner"))
    else:
        file.unlink()
    with closing(World(Config.load(cfg.home))) as again:
        again.router.complete_with_failover = Mock(side_effect=sleep)
        again.set_paused(False)
        again.start_daemon()
        assert not again.monitors.list_monitors()
        assert again.step_once()[0]["ok"]
        first = prompt(again)
        assert "Morning Briefing Context" in first and "Lunch" not in first and "Travel" in first
        assert ("Dinner" in first) == (change == "rename")
        assert ("Calendar unavailable" in first) == (change == "unavailable")
        assert not again.step_once()


@pytest.mark.parametrize("kind", ["single", "moved", "conflict"])
@pytest.mark.parametrize("source", ["event", "other", "mirror"])
def test_partial_deletion_retires_only_events_with_verified_absence(home, kind, source):
    now = datetime.now(timezone.utc)
    cfg = home.config
    cfg.connectors_enabled = True
    file, other = cfg.home / "events.ics", cfg.home / "mirror.ics"
    cfg.calendar_ics_paths = [str(file), str(other)]
    cfg.save()
    today = (now + timedelta(minutes=10)).strftime("%Y%m%dT%H%M%SZ")
    tomorrow = (now + timedelta(days=2)).strftime("%Y%m%dT%H%M%SZ")
    prefix = "BEGIN:VCALENDAR\n"
    end = "END:VCALENDAR\n"
    first = ("BEGIN:VEVENT\nUID:team\nSUMMARY:Lunch\n" +
             (f"RECURRENCE-ID:{tomorrow}\n" if kind == "moved" else "") +
             f"DTSTART:{today}\nDURATION:PT30M\nEND:VEVENT\n")
    rest = ""
    if kind == "moved":
        rest = ("BEGIN:VEVENT\nUID:team\nSUMMARY:Daily\n"
                f"DTSTART:{tomorrow}\nDURATION:PT30M\nRRULE:FREQ=DAILY;COUNT=3\nEND:VEVENT\n")
    if kind == "conflict":
        rest = first.replace("team", "call").replace("Lunch", "Call")
    file.write_text(prefix + rest + first + end)
    other.write_text(file.read_text() if source == "mirror" else prefix + end)
    mon = home.monitors.add_monitor(kind="calendar", name="Agenda",
                                    config={"meeting_prep_minutes": 0} if kind == "conflict" else {})
    home.monitors.run_monitor(mon)
    assert len(home.monitors.unconsumed_signals("primary")) == 1
    if source == "event":
        file.unlink()
    else:
        file.write_text(prefix + rest + end)
        other.unlink()
    with closing(World(Config.load(cfg.home))) as again:
        again.monitors.run_monitor(mon)
        assert bool(again.monitors.unconsumed_signals("primary")) == (source != "other")
        assert bool(again.get_being()["wake_requested_at"]) == (source != "other")


@pytest.mark.parametrize("pause", [True, False])
def test_external_calendar_reuses_only_immediate_unpaused_read(home, pause):
    import subprocess
    cfg = home.config
    cfg.connectors_enabled = True
    cfg.calendar_cli_cmd = "/fake-calendar"
    home.set_paused(pause)
    results = [subprocess.CompletedProcess([], 0, stdout=result) for result in (b"Lunch", b"Dinner")]
    with patch("anima.tools.connectors.subprocess.run", side_effect=results) as read:
        assert home.proactive.trigger_briefing(manual=True)["calendar_events"] == 1
        if pause:
            home.set_paused(False)
        assert home.step_once()[0]["ok"]
        assert read.call_count == 1 + int(pause)
    assert ("Dinner" in prompt(home)) == pause
    assert ("Lunch" in prompt(home)) != pause


def test_delayed_calendar_refresh_failure_cannot_block_a_letter(home):
    add_calendar(home, ("demo", "Plan", 600, 650))
    home.proactive.trigger_briefing(manual=True)
    home.handle_creator_input("Please write", skip_wake=True)
    with patch.object(home.connectors, "fetch_calendar_events", side_effect=TimeoutError()):
        assert home.wake_being("primary", "pending")["ok"]
    first = prompt(home)
    assert "Please write" in first and "Calendar unavailable" in first
    assert "Morning Briefing Context" in first and "Plan" not in first


@pytest.mark.parametrize("stage", ["race", "restart"])
@pytest.mark.parametrize("partial", [True, False])
@pytest.mark.parametrize("action", ["deleted", "restored"])
def test_calendar_removal_survives_interrupted_or_superseded_reconciliation(home, stage, partial, action):
    now = datetime.now(timezone.utc)
    cfg = home.config
    cfg.connectors_enabled = True
    file, other = cfg.home / "events.ics", cfg.home / "other.ics"
    cfg.calendar_ics_paths = [str(file), str(other)]
    cfg.save()
    date = (now + timedelta(minutes=10)).strftime("%Y%m%dT%H%M%SZ")
    original = ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:team\nSUMMARY:Lunch\n"
                f"DTSTART:{date}\nDURATION:PT30M\nEND:VEVENT\nEND:VCALENDAR\n")
    empty = "BEGIN:VCALENDAR\nEND:VCALENDAR\n"
    file.write_text(original)
    other.write_text(empty)
    home.monitors.run_monitor(home.monitors.add_monitor(kind="calendar", name="Agenda"))
    assert home.get_being()["wake_requested_at"]
    file.write_text(empty)
    if partial:
        other.unlink()

    def supersede(*args):
        other.unlink(missing_ok=True)
        changed = original if action == "restored" else empty
        file.write_text(changed.replace("BEGIN:VCALENDAR\n", "BEGIN:VCALENDAR\nX-WR-CALNAME:Day\n"))
        with closing(World(Config.load(cfg.home))) as again:
            again.connectors.fetch_calendar_events()
        home.monitors.reconcile_calendar_read(*args)

    if stage == "restart":
        with patch.object(home.connectors, "on_calendar_read", side_effect=KeyboardInterrupt):
            with pytest.raises(KeyboardInterrupt):
                home.connectors.fetch_calendar_events()
        other.unlink(missing_ok=True)
        if action == "restored":
            file.write_text(original)
    else:
        with patch.object(home.connectors, "on_calendar_read", side_effect=supersede):
            home.connectors.fetch_calendar_events()
    with closing(World(Config.load(cfg.home))) as again:
        again.router.complete_with_failover = Mock(side_effect=sleep)
        again.start_daemon()
        again.connectors.fetch_calendar_events()
        assert bool(again.get_being()["wake_requested_at"]) == (action == "restored")
        assert bool(again.step_once()) == (action == "restored")
        assert again.router.complete_with_failover.call_count == int(action == "restored")
        assert not again.monitors.unconsumed_signals("primary")
        again.connectors.fetch_calendar_events()
        assert not again.store.kv_get("calendar_revisions").get("removed")


@pytest.mark.parametrize("stage", ["open", "stat", "move"])
def test_maildir_gap_cannot_reverse_a_creator_correction(home, stage):
    import os
    from pathlib import Path
    mailbox(home, "creator@example.org", "Original")
    inbox = Path(home.config.email_maildir_path)
    (inbox / "test.eml").unlink()
    (inbox / "new").mkdir()
    (inbox / "cur").mkdir()
    for i, subject in enumerate(["First", "Second", "Third"]):
        msg = EmailMessage()
        msg["From"] = "creator@example.org"
        msg["Subject"] = subject
        msg.set_content(["Initial", "Send the draft", "Cancel the draft"][i])
        file = inbox / "new" / f"{i}.eml"
        file.write_bytes(msg.as_bytes())
        stamp = 1730000000 + i
        os.utime(file, (stamp, stamp))
    second = inbox / "new" / "1.eml"
    attribute = "stat" if stage == "stat" else "read_bytes"
    original = getattr(Path, attribute)

    def interrupted(path, *args, **kwargs):
        if path == second:
            if stage != "move":
                raise OSError("Temporary mailbox failure")
            second.rename(inbox / "cur" / "1.eml:2,S")
        return original(path, *args, **kwargs)

    with patch.object(Path, attribute, interrupted):
        result = home.email_channel.poll_once(defer_wake=True)
        assert not any("Cancel the draft" in row["content"] for row in home.conversation("primary"))
        assert result["warnings"]
    home.email_channel.poll_once(defer_wake=True)
    assert len(home.conversation("primary")) == 3
    assert home.step_once()[0]["ok"]
    first = prompt(home)
    assert first.index("Initial") < first.index("Send the draft") < first.index("Cancel the draft")


@pytest.mark.parametrize("hours", [30, 72])
@pytest.mark.parametrize("change", ["delete", "rename", "same"])
def test_wake_refresh_covers_full_pending_conflict_horizon(home, hours, change):
    now = datetime.now(timezone.utc)
    cfg = home.config
    cfg.connectors_enabled = True
    file = cfg.home / "events.ics"
    cfg.calendar_ics_paths = [str(file)]
    date = (now + timedelta(hours=hours)).strftime("%Y%m%dT%H%M%SZ")
    first = f"BEGIN:VEVENT\nUID:a\nSUMMARY:Call\nDTSTART:{date}\nDURATION:PT30M\nEND:VEVENT\n"
    second = first.replace("UID:a", "UID:b").replace("Call", "Meeting")
    file.write_text("BEGIN:VCALENDAR\n" + first + second + "END:VCALENDAR\n")
    home.set_paused(True)
    mon = home.monitors.add_monitor(kind="calendar", name="Agenda",
                                    config={} if hours == 30 else {"hours_ahead": 80})
    home.monitors.run_monitor(mon)
    assert home.get_being()["wake_requested_at"]
    if change == "delete":
        file.write_text(file.read_text().replace(second, ""))
    elif change == "rename":
        file.write_text(file.read_text().replace("Meeting", "Workshop"))
    home.set_paused(False)
    assert bool(home.step_once()) == (change != "delete")
    if change == "delete":
        home.router.complete_with_failover.assert_not_called()
    else:
        first = prompt(home)
        assert "calendar_conflict" in first
        assert ("Workshop" in first) == (change == "rename")
        assert ("'Meeting'" in first) == (change == "same")


@pytest.mark.parametrize("when", ["before", "discovery", "reserved"])
def test_disabling_peer_delivery_never_spends_an_unsent_turn(home, when):
    cfg = home.config
    cfg.federation_enabled = True
    cfg.federation_token = "test"
    cfg.federation_cooldown_seconds = 0
    cfg.federation_max_per_hour = 1
    cfg.save()
    other = Config.load(cfg.home)
    hub = home.federation
    hub.add_peer(name="Friend", url="http://127.0.0.1:1")
    assert hub.receive_inbox(dict(from_instance="Workshop", from_being_id="guest", text="Hi",
                                  thread_id="Plan"), wake_async=False)["ok"]
    calls = []

    def disable():
        assert other.mutate(lambda c: setattr(c, "federation_enabled", False))["ok"]

    def transport(*args, method, **kwargs):
        calls.append(method)
        if when == "discovery" and method == "GET":
            disable()
        return {"ok": True, "instance": "Workshop", "to_being": "guest"}

    advance = hub._advance_thread
    def reserve(*args, **kwargs):
        result = advance(*args, **kwargs)
        if when == "reserved":
            disable()
        return result

    hub._signed_request = transport
    if when == "before":
        disable()
    details = dict(from_being_id="primary", peer_name="Friend", thread_id="Plan", text="Hello")
    with patch.object(hub, "_advance_thread", side_effect=reserve):
        result = hub.send_to_peer(**details)
    assert not result["ok"] and not result.get("delivery_unknown")
    assert calls == ([] if when == "before" else ["GET"])
    assert not home.store.kv_get("fed_rl:out:friend")
    assert not home.store.query("SELECT id FROM messages WHERE recipient_type='peer'")
    assert other.mutate(lambda c: setattr(c, "federation_enabled", True))["ok"]
    when = "enabled"
    assert hub.send_to_peer(**details)["turn"] == 2
    assert calls.count("POST") == 1


@pytest.mark.parametrize("stage", ["cross_process", "overlap"])
def test_external_calendar_reuse_is_bound_to_committed_delivery(home, stage):
    import subprocess
    cfg = home.config
    cfg.connectors_enabled = True
    cfg.calendar_cli_cmd = "/fake-calendar"
    cfg.save()
    results = [subprocess.CompletedProcess([], 0, stdout=result) for result in (b"Lunch", b"Dinner", b"Dinner")]
    with patch("anima.tools.connectors.subprocess.run", side_effect=results):
        home.set_paused(stage == "overlap")
        home.proactive.trigger_briefing(manual=True)
        if stage == "cross_process":
            with closing(World(Config.load(cfg.home))) as again:
                again.set_paused(True)
                assert not home.step_once()
                again.set_paused(False)
            assert home.step_once()[0]["ok"]
        else:
            home.set_paused(False)
            read = home.store.query
            def during_read(sql, *args, **kwargs):
                if "SELECT DISTINCT being_id FROM life_signals" in sql:
                    with patch.object(home.store, "query", read):
                        assert home.wake_being("primary", "pending")["ok"]
                return read(sql, *args, **kwargs)
            with patch.object(home.store, "query", side_effect=during_read):
                home.connectors.fetch_calendar_events()
        assert "Dinner" in prompt(home) and "Lunch" not in prompt(home)


def test_listener_rechecks_live_home_setting_before_recording_a_letter(home):
    cfg = home.config
    cfg.federation_enabled = True
    cfg.save()
    other = Config.load(cfg.home)
    assert other.mutate(lambda c: setattr(c, "federation_enabled", False))["ok"]
    incoming = dict(from_instance="Workshop", from_being_id="guest", text="Hello")
    result = home.federation.receive_inbox(incoming, wake_async=False, from_listener=True)
    assert not result["ok"] and result["status_code"] == 403
    assert not home.store.query("SELECT id FROM messages")
    assert not home.get_being()["wake_requested_at"]
    assert other.mutate(lambda c: setattr(c, "federation_enabled", True))["ok"]
    assert home.federation.receive_inbox(incoming, wake_async=False, from_listener=True)["ok"]


@pytest.mark.parametrize("rule", ["RRULE:FREQ=DAILY;COUNT=3", "RDATE:20380101T000000Z"])
@pytest.mark.parametrize("change", ["move", "out_of_window", "shorten"])
@pytest.mark.parametrize("revision", ["same", "unspecified"])
def test_unchanged_rank_series_replaces_generated_slots_when_all_owners_are_online(home, rule, change, revision):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    cfg = home.config
    cfg.connectors_enabled = True
    file, other = cfg.home / "events.ics", cfg.home / "unavailable.ics"
    cfg.calendar_ics_paths = [str(file), str(other)]
    cfg.save()

    def schedule(offset):
        seq = "SEQUENCE:2\nDTSTAMP:20261010T010000Z\n" if revision == "same" else ""
        file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:team\nSUMMARY:Plan\n" + seq
                        + f"DTSTART:{now + timedelta(minutes=offset):%Y%m%dT%H%M%SZ}\n"
                        + f"DURATION:PT20M\n{rule}\nEND:VEVENT\nBEGIN:VEVENT\nUID:b\nSUMMARY:Review\n"
                        + f"DTSTART:{now + timedelta(minutes=14):%Y%m%dT%H%M%SZ}\n"
                        + "DURATION:PT20M\nEND:VEVENT\nEND:VCALENDAR\n")

    schedule(15)
    other.write_text("BEGIN:VCALENDAR\nEND:VCALENDAR\n")
    mon = home.monitors.add_monitor(kind="calendar", name="Agenda")
    home.monitors.run_monitor(mon, now_utc=now)
    assert len(home.monitors.unconsumed_signals("primary")) == 3
    other.unlink()
    new_time = {"move": 20, "out_of_window": 3000, "shorten": 39}[change]
    schedule(new_time)
    with closing(World(Config.load(cfg.home))) as again:
        again.router.complete_with_failover = Mock(side_effect=sleep)
        again.monitors.run_monitor(mon, now_utc=now)
        pending = again.monitors.unconsumed_signals("primary")
        slots = [s["detail"]["start"] for s in pending
                 if s["category"] == "meeting_prep" and s["detail"]["title"] == "Plan"]
        assert slots == ([] if change == "out_of_window" else [(now + timedelta(minutes=new_time)).isoformat()])
        assert sum(s["category"] == "calendar_conflict" for s in pending) == int(change == "move")
        assert again.step_once()[0]["ok"]
        assert "Review" in prompt(again)
        assert f"Starts at {now + timedelta(minutes=15):%Y-%m-%d %H:%M}" not in prompt(again)


@pytest.mark.parametrize("kind", ["master", "detached", "exdate"])
@pytest.mark.parametrize("stage", ["race", "restart"])
def test_cached_cancellation_survives_same_raw_feeds_after_interruption(home, stage, kind):
    cfg = home.config
    cfg.connectors_enabled = True
    file, mirror = cfg.home / "events.ics", cfg.home / "mirror.ics"
    cfg.calendar_ics_paths = [str(file), str(mirror)]
    cfg.save()
    date = (datetime.now(timezone.utc) + timedelta(minutes=10)).strftime("%Y%m%dT%H%M%SZ")
    series = "RRULE:FREQ=DAILY;COUNT=3\n" if kind != "master" else ""
    event = ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:team\nSUMMARY:Lunch\nSEQUENCE:2\n"
             f"DTSTART:{date}\nDURATION:PT30M\n" + series)
    end = "END:VEVENT\nEND:VCALENDAR\n"
    file.write_text(event + end)
    cancel = {"master": event.replace("SEQUENCE:2", "SEQUENCE:3\nSTATUS:CANCELLED") + end,
              "detached": f"BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:team\nRECURRENCE-ID:{date}\nSEQUENCE:3\nSTATUS:CANCELLED\n" + end,
              "exdate": event + f"EXDATE:{date}\n" + end}[kind]
    mon = home.monitors.add_monitor(kind="calendar", name="Agenda")
    if stage == "restart":
        home.monitors.run_monitor(mon)
        assert home.get_being()["wake_requested_at"]
        mirror.write_text(cancel)
        with patch.object(home.connectors, "on_calendar_read", side_effect=KeyboardInterrupt):
            with pytest.raises(KeyboardInterrupt):
                home.connectors.fetch_calendar_events()
        mirror.unlink()
    else:
        fetch = home.connectors.fetch_calendar_events
        with closing(World(Config.load(cfg.home))) as again:
            def interleave(**kwargs):
                events = fetch(**kwargs)
                if events:
                    mirror.write_text(cancel)
                    assert not again.connectors.fetch_calendar_events(hours_ahead=4)
                    mirror.unlink()
                    assert not again.connectors.fetch_calendar_events(hours_ahead=4)
                return events
            with patch.object(home.connectors, "fetch_calendar_events", side_effect=interleave):
                home.monitors.run_monitor(mon)
        assert not home.monitors.unconsumed_signals("primary")
    with closing(World(Config.load(cfg.home))) as again:
        again.router.complete_with_failover = Mock(side_effect=sleep)
        again.start_daemon()
        assert not again.connectors.fetch_calendar_events(hours_ahead=4)
        assert not again.monitors.unconsumed_signals("primary")
        assert not again.step_once()
        again.router.complete_with_failover.assert_not_called()


@pytest.mark.parametrize("folder", ["new", "cur", "root"])
def test_maildir_indexes_do_not_block_real_mail(home, folder):
    import os
    from pathlib import Path
    mailbox(home, "creator@example.org", "Original")
    inbox = Path(home.config.email_maildir_path)
    for sub in ("new", "cur"):
        (inbox / sub).mkdir()
    if folder != "root":
        (inbox / "test.eml").rename(inbox / folder / "first:2,S")
    metadata = inbox / "dovecot.index.log"
    metadata.write_bytes(b"index")
    os.utime(metadata, (1, 1))
    read = Path.read_bytes
    def load(file):
        if file == metadata:
            raise PermissionError("Busy")
        return read(file)
    with patch.object(Path, "read_bytes", load):
        assert home.email_channel.poll_once(defer_wake=True)["creator_delivered"] == 1
        assert len(home.email_channel.read_recent_summaries()) == 1
    assert len(home.conversation("primary")) == 1


@pytest.mark.parametrize("channel", ["email_channel_enabled", "email_triage_enabled"])
@pytest.mark.parametrize("cursor", [False, True])
def test_mail_route_transition_during_fetch_never_consumes_the_letter(home, channel, cursor):
    creator = channel == "email_channel_enabled"
    mailbox(home, "creator@example.org" if creator else "merchant@example.org", "Bill")
    cfg = home.config
    cfg.save()
    read = home.email_channel._fetch_entries

    def change(**kwargs):
        entries, _ = read(**kwargs)
        assert Config.load(cfg.home).mutate(lambda c: setattr(c, channel, False))["ok"]
        return entries, ({"key": "email_imap_cursor:test", "previous": {}, "uidvalidity": "3", "last_uid": 7}
                         if cursor else None)

    with patch.object(home.email_channel, "_fetch_entries", side_effect=change):
        result = home.email_channel.poll_once(defer_wake=True)
    assert result.get("skipped") == "configuration_changed"
    assert not home.store.query("SELECT key FROM kv WHERE key LIKE 'email%seen:%' OR key LIKE 'email_imap_cursor:%'")
    assert Config.load(cfg.home).mutate(lambda c: setattr(c, channel, True))["ok"]
    retried = home.email_channel.poll_once(defer_wake=True)
    assert retried["creator_delivered"] == int(creator)
    assert retried["signals_created"] == int(not creator)


@pytest.mark.parametrize("folder", ["cur", "new"])
def test_maildir_temporary_directory_error_cannot_reverse_corrections(home, folder):
    import os
    from pathlib import Path
    mailbox(home, "creator@example.org", "Send the draft")
    inbox = Path(home.config.email_maildir_path)
    for name in ("new", "cur"):
        (inbox / name).mkdir()
    first = inbox / folder / "first"
    (inbox / "test.eml").rename(first)
    os.utime(first, (1, 1))
    other = inbox / ("cur" if folder == "new" else "new")
    (other / "second").write_bytes(first.read_bytes().replace(b"Send the draft", b"Cancel the draft"))
    stat = Path.stat  # Python 3.10 keeps its own reference to os.stat
    failures = []
    def busy(path, *args, **kwargs):
        if not failures and str(path) == str(inbox / folder):
            failures.append(True)
            raise PermissionError("Temporary directory failure")
        return stat(path, *args, **kwargs)
    with patch.object(Path, "stat", busy):
        result = home.email_channel.poll_once(defer_wake=True)
    assert failures
    assert result["creator_delivered"] == 0 and result["warnings"]
    assert home.email_channel.poll_once(defer_wake=True)["creator_delivered"] == 2
    assert home.step_once()[0]["ok"]
    assert prompt(home).index("Send the draft") < prompt(home).index("Cancel the draft")


def test_peer_cli_example_uses_dedicated_listener(home, capsys):
    with pytest.raises(SystemExit) as exit_info:
        cli.build_parser().parse_args(["peer", "--help"])
    assert exit_info.value.code == 0
    help_text = capsys.readouterr().out
    assert f":{home.config.federation_listen_port}" in help_text
    assert f":{home.config.ui_port}" not in help_text


@pytest.mark.parametrize("outcome", ["sent", "crash", "timeout"])
def test_active_smtp_claim_is_not_a_terminal_status(home, outcome):
    item = home.approvals.create(being_id="primary", action_type="send_email", summary="Letter",
                                 payload={"to": "b@example.org", "subject": "Hello", "body": "Hi"})
    aid = item["id"]
    seen = []
    with closing(World(Config.load(home.config.home))) as again:
        def observe():
            seen.append((again.approvals.get(aid), again.activity_snapshot()["recent_approvals"][0],
                         again.handle_creator_input(f"/approval {aid}", channel="telegram")["reply"]))

        def send(**kwargs):
            observe()
            if outcome == "crash":
                raise KeyboardInterrupt
            if outcome == "timeout":
                raise TimeoutError
            return {"ok": True, "to": kwargs["to_addr"], "subject": kwargs["subject"]}

        with patch.object(home.email_channel, "send_approved_email", side_effect=send) as smtp:
            if outcome == "crash":
                with pytest.raises(KeyboardInterrupt):
                    home.approvals.decide(aid, approve=True)
            else:
                home.approvals.decide(aid, approve=True)
            observe()
            again.approvals.deliver_pending_notices()
            observe()
            assert not again.approvals.decide(aid, approve=True)["ok"]
            smtp.assert_called_once()
        expected = "executed" if outcome == "sent" else "delivery_unknown"
        assert len(seen) == 3
        for (detail, activity, reply), state in zip(seen, ["sending", expected, expected]):
            assert detail["status"] == activity["status"] == state
            assert f"[{state}]" in reply
            assert ("Verify the sent mailbox" in reply) == (state == "delivery_unknown")
            assert detail["result"] == activity["result"]


@pytest.mark.parametrize("outcome", ["sent", "timeout", "failed"])
def test_activity_shows_decisions_before_newer_unrelated_requests(home, outcome):
    nora = companion(home)
    item = home.approvals.create(being_id="primary", action_type="send_email", summary="Letter",
                                 payload={"to": "b@example.org", "subject": "Hello", "body": "Hi"})
    for i in range(18):
        home.approvals.create(being_id="primary", action_type="action", summary=str(i))
    result = {"sent": {"to": "b@example.org", "subject": "Hello"},
              "timeout": TimeoutError(), "failed": ValueError()}[outcome]
    with patch.object(home.email_channel, "send_approved_email", side_effect=[result]):
        home.approvals.decide(item["id"], approve=True)
    view = home.activity_snapshot()
    assert len(view["pending_approvals"]) == 18  # each of them, as nothing else tells the creator of the oldest
    delivery, = view["recent_deliveries"]
    assert delivery["id"] == item["id"]
    assert delivery["status"] == {"sent": "executed", "timeout": "delivery_unknown", "failed": "failed"}[outcome]
    assert not home.activity_snapshot(nora)["recent_deliveries"]


@pytest.mark.parametrize("change", ["approval", "settings"])  # `anima computer mode off` changes only config.json
def test_event_stream_refreshes_after_a_change_of_another_process(home, change):
    import queue
    from anima.web.server import _make_handler
    home.set_paused(True)
    item = home.approvals.create(being_id="primary", action_type="action", summary="Question")
    handler = _make_handler(home, None)
    request = object.__new__(handler)
    request.path, request.headers = "/api/events", {}
    request.send_response = request.send_header = request.end_headers = Mock()
    request.wfile = Mock()
    q = Mock()
    with closing(World(Config.load(home.config.home))) as again:
        def idle(timeout):
            if q.get.call_count == 2 and change == "settings":
                assert again.config.mutate(lambda c: setattr(c, "computer_use_mode", "off"))["ok"]
            elif q.get.call_count == 2:
                assert again.approvals.decide(item["id"], approve=False)["ok"]
            if q.get.call_count == 4:
                raise BrokenPipeError
            raise queue.Empty
        q.get.side_effect = idle
        with patch.object(home, "subscribe", return_value=q):
            request.do_GET()
    writes = [call.args[0] for call in request.wfile.write.call_args_list]
    assert len(writes) == 4
    assert writes[1] == writes[3] == b"event: ping\ndata: {}\n\n"
    assert b"event: home_status\n" in writes[2]
    assert bool(home.activity_snapshot()["pending_approvals"]) == (change == "settings")
    assert (home.config.computer_use_mode == "off") == (change == "settings")


@pytest.mark.parametrize("kind", ["weekly", "daily", "extra"])
@pytest.mark.parametrize("operation", ["cancel", "move"])
@pytest.mark.parametrize("restart", [False, True])
def test_range_exception_outside_window_reconciles_future_alarms(home, kind, operation, restart):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    cfg = home.config
    cfg.connectors_enabled = True
    file, mirror = cfg.home / "events.ics", cfg.home / "mirror.ics"
    cfg.calendar_ics_paths = [str(file), str(mirror)]
    cfg.save()
    date = now + timedelta(minutes=10)
    step = timedelta(days=1 if kind == "daily" else 7)
    repeat = (f"RDATE:{date-step:%Y%m%dT%H%M%SZ},{date:%Y%m%dT%H%M%SZ}" if kind == "extra"
              else f"RRULE:FREQ={kind.upper()};COUNT=3")
    start = "BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:team\n"
    end = "END:VEVENT\nEND:VCALENDAR\n"
    file.write_text(start + f"SUMMARY:Lunch\nDTSTART:{date - step * 2:%Y%m%dT%H%M%SZ}\n"
                    f"DURATION:PT30M\n{repeat}\n" + end)
    mon = home.monitors.add_monitor(kind="calendar", name="Agenda")
    home.monitors.run_monitor(mon, now_utc=now)
    assert home.get_being()["wake_requested_at"]
    moved = date + timedelta(minutes=5)
    change = ("STATUS:CANCELLED\n" if operation == "cancel" else
              f"SUMMARY:Later\nDTSTART:{moved - step:%Y%m%dT%H%M%SZ}\nDURATION:PT45M\n")
    mirror.write_text(start + f"SEQUENCE:2\nRECURRENCE-ID;RANGE=THISANDFUTURE:{date-step:%Y%m%dT%H%M%SZ}\n"
                      + change + end)
    if restart:
        with patch.object(home.connectors, "on_calendar_read", side_effect=KeyboardInterrupt):
            with pytest.raises(KeyboardInterrupt):
                home.connectors.fetch_calendar_events()
        mirror.unlink()
    with closing(World(Config.load(cfg.home))) as again:
        for _ in range(2):
            again.monitors.run_monitor(mon, now_utc=now)
            pending = again.monitors.unconsumed_signals("primary")
            if operation == "cancel" or restart:
                assert not pending
                assert not again.get_being()["wake_requested_at"]
            else:
                signal, = pending
                assert signal["detail"]["start"] == moved.isoformat()
                assert signal["detail"]["end"] == (moved + timedelta(minutes=45)).isoformat()
                assert signal["detail"]["title"] == "Later"
        mirror.write_text("BEGIN:VCALENDAR\nEND:VCALENDAR\n")
        again.monitors.run_monitor(mon, now_utc=now)
        signal, = again.monitors.unconsumed_signals("primary")
        assert signal["detail"]["start"] == date.isoformat()


@pytest.mark.parametrize("reverse", [True, False])
def test_range_keeps_earlier_slots_and_single_exceptions_across_dst(reverse):
    from anima.tools.connectors import parse_ics_events
    blocks = [
        "DTSTART;TZID=Europe/Madrid:20260320T090000\nRRULE:FREQ=WEEKLY;COUNT=7\nSUMMARY:Weekly",
        "RECURRENCE-ID;RANGE=THISANDFUTURE;TZID=Europe/Madrid:20260327T090000\n"
        "DTSTART;TZID=Europe/Madrid:20260327T100000\nSUMMARY:Later\nDURATION:PT1H",
        "RECURRENCE-ID;TZID=Europe/Madrid:20260403T090000\n"
        "DTSTART;TZID=Europe/Madrid:20260403T120000\nSUMMARY:Once",
        'RECURRENCE-ID;TZID=Europe/Madrid;range="THISANDFUTURE":20260417T090000\nSTATUS:CANCELLED',
    ]
    text = "".join(f"BEGIN:VEVENT\nUID:A\n{body}\nEND:VEVENT\n" for body in blocks[::(-1 if reverse else 1)])
    warnings = []
    events = parse_ics_events(text, window_start=datetime(2026, 3, 1, tzinfo=timezone.utc),
                              window_end=datetime(2026, 6, 1, tzinfo=timezone.utc), warnings=warnings)
    assert not warnings
    assert [(e["title"], e["start"][:13]) for e in events] == [
        ("Weekly", "2026-03-20T08"), ("Later", "2026-03-27T09"),
        ("Once", "2026-04-03T10"), ("Later", "2026-04-10T08"),
    ]


@pytest.mark.parametrize("old_move", [True, False])
def test_stale_range_cannot_replace_newer_one_off_exception(home, old_move):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    cfg = home.config
    cfg.connectors_enabled = True
    file, mirror = cfg.home / "events.ics", cfg.home / "mirror.ics"
    cfg.calendar_ics_paths = [str(file), str(mirror)]
    cfg.save()
    date = now + timedelta(minutes=10)
    before = date - timedelta(days=1)
    start = "BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:team\n"
    end = "END:VEVENT\nEND:VCALENDAR\n"
    file.write_text(start + f"SUMMARY:Usual\nDTSTART:{before:%Y%m%dT%H%M%SZ}\n"
                    f"DURATION:PT30M\nRRULE:FREQ=DAILY;COUNT=2\n" + end)
    mirror.write_text(start + f"SEQUENCE:3\nRECURRENCE-ID:{before:%Y%m%dT%H%M%SZ}\nSTATUS:CANCELLED\n" + end)
    assert len(home.connectors.fetch_calendar_events()) == 1
    change = f"DTSTART:{before+timedelta(minutes=30):%Y%m%dT%H%M%SZ}\n" if old_move else "STATUS:CANCELLED\n"
    mirror.write_text(start + f"SEQUENCE:2\nRECURRENCE-ID;RANGE=THISANDFUTURE:{before:%Y%m%dT%H%M%SZ}\n"
                      + change + end)
    for _ in range(2):
        event, = home.connectors.fetch_calendar_events()
        assert event["title"] == "Usual"


@pytest.mark.parametrize("change", ["shorten", "exclude", "remove_master", "remove_range", "move_range",
                                    "one_off", "one_off_same_rank", "shorten_offline", "same_rank_offline",
                                    "shift_master_offline", "valid_offline", "same", "offline_master", "offline_range",
                                    "only_offline"])
@pytest.mark.parametrize("interrupt", [True, False])
def test_shifted_future_slot_depends_on_both_sources(home, change, interrupt):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    cfg = home.config
    cfg.connectors_enabled = True
    file, edits, other = (cfg.home / name for name in ("master.ics", "exceptions.ics", "other.ics"))
    cfg.calendar_ics_paths = list(map(str, (file, edits, other)))
    cfg.save()
    date = now + timedelta(minutes=5)
    step = timedelta(days=1)
    start = "BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:team\n"
    end = "END:VEVENT\nEND:VCALENDAR\n"
    empty = "BEGIN:VCALENDAR\nEND:VCALENDAR\n"
    schedule = (start + f"SUMMARY:Usual\nDTSTART:{date - step * 2:%Y%m%dT%H%M%SZ}\n"
                "DURATION:PT30M\nRRULE:FREQ=DAILY;COUNT=3\n")
    file.write_text(schedule + end)
    edit = start + f"SEQUENCE:2\nRECURRENCE-ID;RANGE=THISANDFUTURE:{date-step:%Y%m%dT%H%M%SZ}\n"
    moved = date + timedelta(minutes=5)
    edits.write_text(edit + f"SUMMARY:Moved\nDTSTART:{moved-step:%Y%m%dT%H%M%SZ}\nDURATION:PT30M\n" + end)
    other.write_text(empty)
    mon = home.monitors.add_monitor(kind="calendar", name="Agenda")
    home.monitors.run_monitor(mon, now_utc=now)
    assert home.get_being()["wake_requested_at"]
    first, = home.monitors.unconsumed_signals("primary")
    assert first["detail"]["start"] == moved.isoformat()
    other.unlink()
    if change in ("shorten_offline", "same_rank_offline", "shift_master_offline", "valid_offline"):
        edits.unlink()
        if change in ("shorten_offline", "same_rank_offline"):
            schedule = schedule.replace("COUNT=3", "COUNT=2")
        if change == "shift_master_offline":
            schedule = schedule.replace(f"{date - step * 2:%Y%m%dT%H%M%SZ}",
                                        f"{date - step * 2 + timedelta(minutes=45):%Y%m%dT%H%M%SZ}")
        file.write_text(schedule + ("" if change == "same_rank_offline" else "SEQUENCE:3\n") + end)
    if change == "shorten":
        file.write_text(schedule.replace("COUNT=3", "COUNT=2") + "SEQUENCE:3\n" + end)
    if change == "exclude":
        file.write_text(schedule + f"EXDATE:{date:%Y%m%dT%H%M%SZ}\n" + end)
    if change == "remove_master":
        file.write_text(empty)
        edits.unlink()
    if change == "remove_range":
        edits.write_text(empty)
        file.unlink()
    if change.startswith("one_off"):
        plain = edits.read_text().replace(";RANGE=THISANDFUTURE", "")
        if change == "one_off":
            plain = plain.replace("SEQUENCE:2", "SEQUENCE:3")
        edits.write_text(plain)
        file.unlink()
    if change == "move_range":
        edits.write_text(edit + f"SUMMARY:Moved\nDTSTART:{moved-step+timedelta(days=4):%Y%m%dT%H%M%SZ}\n" + end)
    if change in ("offline_master", "only_offline"):
        file.unlink()
    if change in ("offline_range", "only_offline"):
        edits.unlink()
    if interrupt:
        with patch.object(home.connectors, "on_calendar_read", side_effect=KeyboardInterrupt):
            with pytest.raises(KeyboardInterrupt):
                home.connectors.fetch_calendar_events()
    keep = change in ("same", "offline_master", "offline_range", "only_offline", "valid_offline")
    with closing(World(Config.load(cfg.home))) as again:
        for _ in range(2):
            again.monitors.run_monitor(mon, now_utc=now)
            assert [s["id"] for s in again.monitors.unconsumed_signals("primary")] == ([first["id"]] if keep else [])
            assert bool(again.get_being()["wake_requested_at"]) == keep


@pytest.mark.parametrize("kind", ["email_triage", "calendar", "peer"])
def test_open_activity_windows_learn_only_committed_monitor_and_peer_changes(home, kind):
    home.set_paused(True)
    nora = companion(home)
    if kind == "peer":
        path, key = "/api/peers", "peer"
        item = {"name": "Other", "url": "http://127.0.0.1:1"}
    else:
        path, key = "/api/monitors", "monitor"
        item = {"being_id": nora, "name": "Alerts", "kind": kind}
    clients = [home.subscribe(), home.subscribe()]
    def check():
        for q in clients:
            assert q.get_nowait()["type"] == "home_status"
            assert q.empty()
    with pytest.raises(RuntimeError):
        with home.store.tx():
            assert post_json(home, path, item)[0] == 200
            assert all(q.empty() for q in clients)
            raise RuntimeError
    assert all(q.empty() for q in clients)
    status, data = post_json(home, path, dict(item, enabled=False))
    assert status == 200
    mid = data[key]["id"]
    check()
    for enabled in (True, False):
        if kind == "peer":
            assert post_json(home, path, dict(item, enabled=enabled))[0] == 200
        else:
            assert post_json(home, f"/api/monitors/{mid}/toggle", {"enabled": enabled})[0] == 200
        check()
        assert home.monitors.triage_owner() == (nora if enabled and kind == "email_triage" else "primary")
    if kind == "peer":
        assert home.federation.remove_peer(item["name"])
    else:
        assert home.monitors.remove_monitor(mid)
    check()


@pytest.mark.parametrize("stage", ["before", "during", "after"])
def test_concurrent_readers_never_mistake_recovery_for_smtp(home, stage):
    item = home.approvals.create(being_id="primary", action_type="send_email", summary="Letter",
                                 payload={"to": "b@example.org", "subject": "Hello", "body": "Hi"})
    aid = item["id"]
    with patch.object(home.email_channel, "send_approved_email", side_effect=KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            home.approvals.decide(aid, approve=True)
    with closing(World(Config.load(home.config.home))) as again:
        query = home.store.query_one
        seen = []
        def check(sql, *args, **kwargs):
            if "SELECT status,result" in sql:
                seen.append(again.approvals.get(aid)["status"])
            return query(sql, *args, **kwargs)
        deliver = home.approvals._deliver_notice
        def interleave(approval_id):
            seen.append(again.approvals.get(approval_id)["status"])
            deliver(approval_id)
        if stage == "during":
            with patch.object(home.approvals, "_deliver_notice", side_effect=interleave):
                home.approvals.deliver_pending_notices()
        if stage == "after":
            home.approvals.deliver_pending_notices()
        with patch.object(home.store, "query_one", side_effect=check):
            assert home.approvals.get(aid)["status"] == "delivery_unknown"
        if stage != "after":
            assert seen
        assert all(status == "delivery_unknown" for status in seen)
        assert "[delivery_unknown]" in again.handle_creator_input(f"/approval {aid}", channel="telegram")["reply"]


@pytest.mark.parametrize("stage", ["late", "timeout", "interrupt", "same_second"])
def test_activity_orders_delivery_outcomes_by_completion(home, stage):
    def make(i):
        return home.approvals.create(being_id="primary", action_type="send_email", summary=f"Letter {i}",
                                     payload={"to": "b@example.org", "subject": f"Hi {i}", "body": "Hi"})["id"]
    first = make(0)
    others = [make(i) for i in range(1, 17)]
    snapshots = []
    with closing(World(Config.load(home.config.home))) as again:
        def finish_others():
            again.email_channel.send_approved_email = Mock(return_value={"to": "b@example.org", "subject": "Ok"})
            for aid in others:
                assert again.approvals.decide(aid, approve=True)["ok"]
            snapshots.append(again.activity_snapshot()["recent_deliveries"])

        def send(**kwargs):
            if stage != "same_second":
                finish_others()
            if stage == "timeout":
                raise TimeoutError
            if stage == "interrupt":
                raise KeyboardInterrupt
            return {"to": kwargs["to_addr"], "subject": kwargs["subject"]}

        with patch.object(home.email_channel, "send_approved_email", side_effect=send), \
                patch("anima.core.proactive.utc_now", return_value="2026-01-02T03:04:05+00:00"):
            if stage == "same_second":
                finish_others()
            if stage == "interrupt":
                with pytest.raises(KeyboardInterrupt):
                    home.approvals.decide(first, approve=True)
                again.approvals.deliver_pending_notices()
            else:
                home.approvals.decide(first, approve=True)
        if stage != "same_second":
            assert {a["id"] for a in snapshots[0] if a["status"] == "sending"} == {first}
    with closing(World(Config.load(home.config.home))) as restarted:
        deliveries = restarted.activity_snapshot()["recent_deliveries"]
        assert [d["id"] for d in deliveries] == [first, *others[::-1][:14]]
        assert deliveries[0]["status"] == ("delivery_unknown" if stage in ("interrupt", "timeout") else "executed")


@pytest.mark.parametrize("second", ["primary", "companion", "none"])
def test_activity_displays_effective_mail_route_independently_of_individual_monitors(home, second):
    nora = companion(home)
    mailbox(home, "shop@example.org", "Urgent payment overdue")
    first = home.monitors.add_monitor(being_id=nora, kind="email_triage", name="A")
    if second != "none":
        home.monitors.add_monitor(being_id=nora if second == "companion" else "primary", kind="email_triage", name="B")
    assert home.activity_snapshot(nora)["email_triage"]["owner"] == nora
    home.monitors.toggle_monitor(first["id"], False)
    owner = nora if second == "companion" else "primary"
    for bid in ("primary", nora):
        assert home.activity_snapshot(bid)["email_triage"] == {"enabled": True, "configured": True, "owner": owner}
    assert home.email_channel.tick_due()["signals_created"] == 1
    assert home.monitors.unconsumed_signals(owner)
    home.config.email_triage_enabled = False
    assert not home.activity_snapshot(nora)["email_triage"]["enabled"]


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("changed", [True, False])
def test_http_maintenance_keeps_last_valid_page_as_the_comparison(home, first, changed):
    import io
    def response(data):
        content = io.BytesIO(data)
        content.status = 200
        return content
    valid = b"ready: $123"
    bodies = ([valid] if first else []) + [b"maintenance", b"almost done", b"ready: $100" if changed else valid]
    cfg = {"url": "http://127.0.0.1:1", "allow_private": True, "must_contain": "ready", "track_change": True,
           "urgent_on_change": True, "urgent_on_down": False}
    mon = home.monitors.add_monitor(kind="http", name="Price", config=cfg)
    with patch("anima.core.monitors.urllib.request.build_opener",
               return_value=Mock(open=Mock(side_effect=list(map(response, bodies))))):
        before = home.monitors.run_monitor(mon)["state"]["content_hash"] if first else ""
        for _ in range(2):
            down = home.monitors.run_monitor(mon)
            assert down["state"]["down"] and down["state"]["content_hash"] == before
            assert not home.get_being()["wake_requested_at"]
        with closing(World(Config.load(home.config.home))) as again:
            recovery = again.monitors.run_monitor(mon)
            assert not recovery["state"]["down"]
            expected = first and changed
            assert bool(recovery["signals"]) == expected
            assert bool(again.get_being()["wake_requested_at"]) == expected


@pytest.mark.parametrize("state", ["pending", "delivered", "withdrawn"])
def test_cli_signal_history_agrees_with_activity(home, capsys, state):
    add_calendar(home, ("invite", "Calendar hold", 15, 55))
    if state == "delivered":
        assert home.step_once()[0]["ok"]
    if state == "withdrawn":
        home.config.connectors_enabled = False
        home.monitors.dismiss_disabled_prompts()
    with patch.object(cli, "_world", return_value=home), patch.object(home, "close"):
        assert cli.cmd_monitor(argparse.Namespace(being="primary", action="signals")) == 0
    assert f"({state})" in capsys.readouterr().out


@pytest.mark.parametrize("old_state", ["healthy", "maintenance", "offline"])
@pytest.mark.parametrize("middle", ["direct", "timeout", "partial"])
def test_http_upgrade_keeps_only_valid_legacy_baselines(home, old_state, middle):
    import hashlib
    import io
    cfg = {"url": "http://127.0.0.1:1", "allow_private": True, "must_contain": "ready", "track_change": True,
           "urgent_on_change": True, "urgent_on_down": False}
    mon = home.monitors.add_monitor(kind="http", name="Price", config=cfg)
    legacy = {"status": 503 if old_state == "offline" else 200, "down": old_state != "healthy",
              "content_hash": hashlib.sha256(b"maintenance" if old_state == "maintenance" else b"ready $10").hexdigest()[:16]}
    with home.store.tx() as c:
        c.execute("UPDATE monitors SET last_state=? WHERE id=?", (json.dumps(legacy), mon["id"]))

    def response(data):
        content = io.BytesIO(data)
        content.status = 200
        return content

    checks = [response(b"ready $11"), response(b"ready $12")]
    if middle == "timeout":
        checks.insert(0, TimeoutError("Timed out"))
    if middle == "partial":
        checks.insert(0, response(b"ready" + b"x" * MAX_WATCHED_BYTES))
    with patch("anima.core.monitors.urllib.request.build_opener",
               return_value=Mock(open=Mock(side_effect=checks))):
        with closing(World(Config.load(home.config.home))) as again:
            if middle != "direct":
                again.monitors.run_monitor(mon)
            restored = again.monitors.run_monitor(mon)
            assert bool(restored["signals"]) == (old_state != "maintenance")
            assert bool(again.get_being()["wake_requested_at"]) == (old_state != "maintenance")
            assert again.monitors.run_monitor(mon)["signals"][0]["created"]


@pytest.mark.parametrize("config", ["missing_password", "missing_user", "ready", "address", "maildir"])
def test_activity_and_connector_inbox_configuration_agree_without_polling(home, config):
    cfg = home.config
    cfg.email_triage_enabled = True
    cfg.email_imap_host = "imap.example.org"
    if config in ("address", "missing_password"):
        cfg.email_address = "owner@example.org"
    if config == "ready":
        cfg.email_username = "person"
    if config == "maildir":
        cfg.email_maildir_path = str(cfg.home)
    expected = config in ("maildir", "ready", "address")
    with patch.object(cfg, "get_email_password", return_value="" if config == "missing_password" else "dummy"), \
            patch("anima.channels.email_channel.imaplib.IMAP4_SSL") as imap:
        activity = home.activity_snapshot()
        assert activity["email_triage"]["configured"] is expected
        assert activity["connectors"]["email_configured"] is expected
        if config == "missing_password":
            assert "IMAP settings are incomplete" in " ".join(home.email_channel.poll_once()["warnings"])
        imap.assert_not_called()


@pytest.mark.parametrize("kind", ["single", "exception", "was_exception", "series", "conflict"])
@pytest.mark.parametrize("later", [10, 48, 95])
@pytest.mark.parametrize("reader", ["wake", "tool"])
def test_refresh_preserves_monitored_replacements_without_new_subscriptions(home, kind, later, reader):
    cfg = home.config
    cfg.connectors_enabled = True
    file = cfg.home / "events.ics"
    cfg.calendar_ics_paths = [str(file)]
    now = datetime.now(timezone.utc).replace(microsecond=0)
    def event(uid, name, offset, extra=""):
        return (f"BEGIN:VEVENT\nUID:{uid}\nSUMMARY:{name}\nDTSTART:{now+timedelta(minutes=offset):%Y%m%dT%H%M%SZ}\n"
                f"DURATION:PT35M\n{extra}END:VEVENT\n")
    def write(after):
        start = later if after else 13
        title = "Revised" if after else "Before"
        extra = f"SEQUENCE:{2 if after else 1}\n"
        if kind == "series":
            extra += "RRULE:FREQ=DAILY;COUNT=3\n"
        if kind == "exception" or (kind == "was_exception" and not after):
            extra += f"RECURRENCE-ID:{now+timedelta(minutes=later if kind == 'was_exception' else 13):%Y%m%dT%H%M%SZ}\n"
        raw = event("a", title, start, extra)
        if kind == "conflict":
            raw += event("b", "Keep", 12)
        if after:
            raw += event("outside", "Unrelated", 3)
        file.write_text("BEGIN:VCALENDAR\n" + raw + "END:VCALENDAR\n")
    write(False)
    mon = home.monitors.add_monitor(kind="calendar", name="Agenda",
                                    config={"meeting_prep_minutes": 0} if kind == "conflict" else {})
    home.monitors.run_monitor(mon)
    assert home.get_being()["wake_requested_at"]
    write(True)
    if reader == "tool":
        home.connectors.fetch_calendar_events()
        home.connectors.fetch_calendar_events()
    result = home.step_once()
    if later == 10:
        assert len(result) == 1 and result[0]["ok"]
        assert "Revised" in prompt(home) and "Before" not in prompt(home)
        assert "Unrelated" not in prompt(home)
        assert not home.step_once()
    else:
        assert not result and not home.get_being()["wake_requested_at"]
        pending = home.monitors.unconsumed_signals("primary")
        assert len(pending) == int(later == 48 and kind != "conflict")
        if pending:
            assert pending[0]["severity"] == "normal" and "Revised" in pending[0]["summary"]


@pytest.mark.parametrize("field", ["LOCATION:Room B", "DESCRIPTION:Read the report", "ATTENDEE:mailto:b@example.org", "SEQUENCE:2"])
def test_meeting_corrections_after_delivery_only_for_substantive_changes(home, field):
    add_calendar(home, ("m", "Plan", 12, 45))
    file = home.config.home / "test.ics"
    original = file.read_text()
    file.write_text(original.replace("END:VEVENT", "LOCATION:Room A\nEND:VEVENT"))
    assert home.step_once()[0]["ok"]
    assert "Room A" in prompt(home)
    mid = home.monitors.list_monitors()[0]["id"]
    revised = field if field.startswith("LOCATION") else "LOCATION:Room A\n" + field
    file.write_text(original.replace("END:VEVENT", revised + "\nEND:VEVENT"))
    for _ in range(2):
        home.monitors.run_monitor_by_id(mid)
    if field.startswith("SEQUENCE"):
        assert not home.step_once()
    else:
        signal, = home.monitors.unconsumed_signals("primary")
        assert field.split(":")[-1] in signal["summary"]
        assert home.step_once()[0]["ok"]
        home.monitors.run_monitor_by_id(mid)
        assert not home.step_once()
        file.write_text(original.replace("END:VEVENT", "LOCATION:Room A\nEND:VEVENT"))
        home.monitors.run_monitor_by_id(mid)
        assert home.step_once()[0]["ok"]


@pytest.mark.parametrize("creator", [True, False])
@pytest.mark.parametrize("with_id", [True, False])
@pytest.mark.parametrize("direction", ["lf", "crlf", "legacy_crlf"])
def test_mail_synchronization_keeps_one_receipt_across_line_endings(home, creator, with_id, direction):
    from email import policy
    from anima.channels.email_channel import _parse_mime_bytes
    sender = "creator@example.org" if creator else "merchant@example.org"
    mailbox(home, sender, "Payment due today")
    folder = home.config.home / "inbox"
    (folder / "test.eml").unlink()
    for sub in ("new", "cur"):
        (folder / sub).mkdir()
    msg = EmailMessage()
    msg["From"] = sender
    msg["Subject"] = "Payment due today"
    if with_id:
        msg["Message-ID"] = "<stable@example.org>"
    msg.set_content("Before lunch\nMeet at 1.")
    before, after = (policy.default, policy.SMTP) if direction == "lf" else (policy.SMTP, policy.default)
    initial = msg.as_bytes(policy=before)
    metric = "creator_delivered" if creator else "signals_created"
    if direction == "legacy_crlf":
        data = _parse_mime_bytes(initial)
        old = (home.email_channel.mailbox_key(), data["message_id"], data["from_raw"], data["sender_addr"],
               data["single_sender"], data["to_raw"], data["date_raw"], data["subject"], data["body"],
               data["omissions"], [])
        home.store.kv_set(home.email_channel._seen_key(repr(old)), True)
    else:
        first = folder / "new/1"
        first.write_bytes(initial)
        assert home.email_channel.poll_once(defer_wake=True)[metric] == 1
        first.unlink()
    (folder / "cur/2").write_bytes(msg.as_bytes(policy=after))
    assert home.email_channel.poll_once(defer_wake=True)[metric] == 0
    msg.set_content("Before lunch\nMeet at 2.")
    (folder / "new/3").write_bytes(msg.as_bytes(policy=before))
    assert home.email_channel.poll_once(defer_wake=True)[metric] == 1


@pytest.mark.parametrize("kind", ["single", "exception", "series"])
@pytest.mark.parametrize("change", ["title", "time"])
@pytest.mark.parametrize("conflict", [True, False])
def test_calendar_delivers_return_to_an_earlier_version(home, kind, change, conflict):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    cfg = home.config
    cfg.connectors_enabled = True
    file = cfg.home / "events.ics"
    cfg.calendar_ics_paths = [str(file)]
    mon = home.monitors.add_monitor(kind="calendar", name="Agenda",
                                    config={"meeting_prep_minutes": 0} if conflict else {})
    for revision in range(1, 4):
        name = "Changed" if revision == 2 and change == "title" else "Plan"
        start = 8 if revision == 2 and change == "time" else 13
        rule = "RRULE:FREQ=DAILY;COUNT=4\n" if kind == "series" else ""
        if kind == "exception":
            rule = f"RECURRENCE-ID:{now+timedelta(days=2):%Y%m%dT%H%M%SZ}\n"
        other = (f"BEGIN:VEVENT\nUID:b\nSUMMARY:Call\nDTSTART:{now+timedelta(minutes=9):%Y%m%dT%H%M%SZ}\n"
                 "DURATION:PT35M\nEND:VEVENT\n") if conflict else ""
        file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\n" + rule
                        + f"SUMMARY:{name}\nSEQUENCE:{revision}\nDTSTART:{now+timedelta(minutes=start):%Y%m%dT%H%M%SZ}\n"
                        + "DURATION:PT30M\nEND:VEVENT\n" + other + "END:VCALENDAR\n")
        for _ in range(2):
            home.monitors.run_monitor(mon)
        row, = home.monitors.unconsumed_signals("primary")
        assert name in row["summary"]
        assert home.step_once()[0]["ok"]
        home.monitors.run_monitor(mon)
        assert not home.step_once()


def test_independent_repeat_slots_keep_their_delivery_receipts(home):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    cfg = home.config
    cfg.connectors_enabled = True
    file = cfg.home / "events.ics"
    cfg.calendar_ics_paths = [str(file)]
    file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Plan\n"
                    f"DTSTART:{now+timedelta(minutes=6):%Y%m%dT%H%M%SZ}\n"
                    f"RDATE:{now+timedelta(minutes=16):%Y%m%dT%H%M%SZ}\n"
                    "DURATION:PT5M\nEND:VEVENT\nEND:VCALENDAR\n")
    mon = home.monitors.add_monitor(kind="calendar", name="Agenda")
    home.monitors.run_monitor(mon)
    assert len(home.monitors.unconsumed_signals("primary")) == 2
    assert home.step_once()[0]["ok"]
    for _ in range(2):
        home.monitors.run_monitor(mon)
        assert not home.step_once()


@pytest.mark.parametrize("with_id", [False, True])
@pytest.mark.parametrize("subtype", ["plain", "html"])
def test_mixed_mime_receipts_remember_structural_separators_during_upgrade(home, with_id, subtype):
    from email import policy
    from anima.channels.email_channel import _parse_mime_bytes
    mailbox(home, "creator@example.org", "Original")
    msg = EmailMessage()
    msg["From"] = "creator@example.org"
    if with_id:
        msg["Message-ID"] = "<one@example.org>"
    msg.set_content("First line\nSecond line")
    msg.make_mixed()
    last = EmailMessage()
    last.set_content("Next part\nLast line", subtype=subtype)
    msg.attach(last)
    parsed = _parse_mime_bytes(msg.as_bytes(policy=policy.SMTP))
    assert "\r\n\n" in parsed["body"]
    old = (home.email_channel.mailbox_key(), parsed["message_id"], parsed["from_raw"], parsed["sender_addr"],
           parsed["single_sender"], parsed["to_raw"], parsed["date_raw"], parsed["subject"], parsed["body"],
           parsed["omissions"], [])
    home.store.kv_set(home.email_channel._seen_key(repr(old)), True)
    (home.config.home / "inbox/test.eml").write_bytes(msg.as_bytes(policy=policy.default))
    assert not home.email_channel.poll_once(defer_wake=True)["creator_delivered"]


@pytest.mark.parametrize("change", ["notes", "attendees"])
def test_long_meeting_correction_is_visible_on_wake_and_through_connector(home, change):
    add_calendar(home, ("m", "Plan", 12, 45))
    file = home.config.home / "test.ics"
    original = file.read_text()
    ctx = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config, connectors=home.connectors)
    for i in [1, 2]:
        desc = "Meeting link v" + str(i if change == "notes" else 1)
        guest = "Last guest v" + str(i if change == "attendees" else 1)
        details = "DESCRIPTION:" + "Agenda. " * 70 + desc + "\n"
        details += "".join(f"ATTENDEE;CN={name}:mailto:test@example.org\n" for name in
                           [*(f"Guest {j} " + "x" * 70 for j in range(11)), guest])
        file.write_text(original.replace("END:VEVENT", details + "END:VEVENT"))
        home.monitors.run_monitor_by_id(home.monitors.list_monitors()[0]["id"])
        assert home.step_once()[0]["ok"]
        actual = prompt(home)
        check = execute_tool(ctx, "connectors", {"action": "meeting_prep"})
        for text in (check, actual):
            assert desc in text and guest in text and "</untrusted_external_content>" in text


@pytest.mark.parametrize("recipient", ["primary", "companion"])
def test_telegram_reply_to_voice_uses_saved_transcript(home, recipient):
    home.config.telegram_bot_token, home.config.telegram_chat_id = "111:first", "123"
    home.set_paused(True)
    bid = companion(home) if recipient == "companion" else "primary"
    original = {"chat": {"type": "private", "id": 123}, "message_id": 50,
                "voice": {"file_id": "audio.ogg", "file_size": 5}}
    if recipient == "companion":
        original["caption"] = "@Nora"
    reply = {"chat": original["chat"], "message_id": 95, "reply_to_message": original, "text": "That works"}
    for uid, msg in enumerate((original, reply), 110):
        bridge = TelegramBridge(home)
        bridge._call = Mock(return_value={"result": [{"update_id": uid, "message": msg}]})
        bridge._download_file = Mock(return_value=b"audio")
        bridge._transcribe_voice = Mock(return_value="Meet at 3pm.")
        assert bridge.poll_once() == 1
        assert bridge._transcribe_voice.call_count == int(uid == 110)
    rows = home.store.query("SELECT content, recipient_id FROM messages ORDER BY id")
    assert [r["recipient_id"] for r in rows] == [bid, bid]
    assert all("Meet at 3pm." in r["content"] for r in rows)


@pytest.mark.parametrize("kind", ["time", "location", "conflict"])
@pytest.mark.parametrize("scenario", ["old_pending", "old_delivered", "add_rule", "discarded"])
@pytest.mark.parametrize("age", [0, 7])
def test_calendar_corrections_follow_what_the_resident_saw(home, kind, scenario, age):
    cfg = home.config
    cfg.connectors_enabled = True
    file = cfg.home / "events.ics"
    cfg.calendar_ics_paths = [str(file)]
    now = datetime.now(timezone.utc).replace(microsecond=0)
    mon = home.monitors.add_monitor(kind="calendar", name="Agenda",
                                    config={"meeting_prep_minutes": 0} if kind == "conflict" else {})

    def revise(revision):
        offset = 8 if revision == 2 and kind != "location" else 13
        location = "Green" if revision == 2 and kind == "location" else "Red"
        days = 0 if scenario == "add_rule" else age
        start = now + timedelta(minutes=offset, days=-days)
        # Cover both adding and removing the rule as a meeting moves.
        single = scenario == "add_rule" and revision == (2 if age else 1)
        rule = "" if single else "RRULE:FREQ=DAILY;COUNT=12\n"
        other = (f"BEGIN:VEVENT\nUID:b\nSUMMARY:Call\nDTSTART:{now+timedelta(minutes=9):%Y%m%dT%H%M%SZ}\n"
                 "DURATION:PT35M\nEND:VEVENT\n") if kind == "conflict" else ""
        file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Plan\n" + rule
                        + f"LOCATION:{location}\nSEQUENCE:{revision}\nDTSTART:{start:%Y%m%dT%H%M%SZ}\n"
                        + "DURATION:PT30M\nEND:VEVENT\n" + other + "END:VCALENDAR\n")
    revise(1)
    home.monitors.run_monitor(mon)
    if scenario in ("old_delivered", "discarded"):
        assert home.step_once()[0]["ok"]
    if scenario.startswith("old_"):
        row, = home.monitors.recent_signals("primary")
        detail = row["detail"]
        for item in (detail["event_a"], detail["event_b"]) if kind == "conflict" else (detail,):
            item.pop("series_slot", None)
        with home.store.tx() as c:
            c.execute("UPDATE life_signals SET detail=? WHERE id=?", (json.dumps(detail), row["id"]))
    revise(2)
    if scenario in ("old_pending", "add_rule"):
        home.connectors.fetch_calendar_events()
    else:
        home.monitors.run_monitor(mon)
    row, = home.monitors.unconsumed_signals("primary")
    assert row["severity"] == "urgent"
    if scenario != "discarded":
        assert home.step_once()[0]["ok"]
    revise(3)
    home.monitors.run_monitor(mon)
    if scenario == "discarded":
        assert not home.step_once()
    else:
        assert home.step_once()[0]["ok"]
    assert not home.monitors.unconsumed_signals("primary")


def test_old_pending_meeting_regenerates_its_truncated_text_before_wake(home):
    add_calendar(home, ("m", "Plan", 12, 45))
    file = home.config.home / "test.ics"
    details = "DESCRIPTION:" + "Agenda. " * 64 + "Dial in 12345\n"
    file.write_text(file.read_text().replace("END:VEVENT", details + "END:VEVENT"))
    home.monitors.run_monitor(home.monitors.list_monitors()[0])
    row, = home.monitors.unconsumed_signals("primary")
    assert "Dial in 12345" in row["detail"]["description"]
    with home.store.tx() as c:
        c.execute("UPDATE life_signals SET summary=?,dedup_key=? WHERE id=?",
                  (row["summary"].split("Agenda.")[0] + "Agenda. " * 32, "cal_prep:" + "a" * 64, row["id"]))
    assert home.step_once()[0]["ok"]
    assert "Dial in 12345" in prompt(home) and not home.step_once()


@pytest.mark.parametrize("kind", ["reply", "caption", "long", "reaction"])
@pytest.mark.parametrize("changed", [True, False])
def test_legacy_telegram_quoted_letter_is_compared_without_importing_old_quote(home, kind, changed):
    home.config.telegram_bot_token, home.config.telegram_chat_id = "111:first", "123"
    home.set_paused(True)
    quoted = "Original note" + ("x" * 2000 if kind == "long" else "")
    chat = {"type": "private", "id": 123}
    text = "Yes please"
    if kind == "reaction":
        home.store.kv_set("telegram_sent_context", {"123:42": quoted})
        text = '[Creator changed their Telegram reaction on message #42: none → ["👍"]]'
        item = {"message_reaction": {"chat": chat, "user": {"id": 123}, "message_id": 42,
                                    "new_reaction": [{"type": "emoji", "emoji": "👍"}]}}
    else:
        reply = {"message_id": 42, "caption" if kind == "caption" else "text": quoted}
        item = {"message": {"chat": chat, "message_id": 55, "text": text, "reply_to_message": reply}}
    old_quote = json.dumps(quoted[:1600] + ("…" if len(quoted) > 1600 else ""), ensure_ascii=False)
    home.handle_creator_input("No" if changed else text, reply_context=old_quote,
                              channel="telegram_reaction" if kind == "reaction" else "telegram",
                              telegram_update_id=900, advance_telegram_offset=901)
    bridge = TelegramBridge(home)
    bridge._call = Mock(return_value={"result": [dict(item, update_id=900)]})
    assert bridge.poll_once() == int(changed)
    rows = home.store.query("SELECT content FROM messages ORDER BY id")
    assert len(rows) == 1 + int(changed)
    if changed:
        assert text in rows[-1]["content"] and "Original note" not in rows[-1]["content"]
    assert home.store.kv_get("telegram_offset") == 901


@pytest.mark.parametrize("encoding", ["7bit", "8bit", "base64"])
@pytest.mark.parametrize("direction", ["lf", "smtp", "old_smtp"])
def test_calendar_invitation_transport_receipts_preserve_original_bytes(home, encoding, direction):
    from email import policy
    import hashlib
    from pathlib import Path
    from anima.channels.email_channel import _parse_mime_bytes
    mailbox(home, "creator@example.org", "Original")
    file = home.config.home / "inbox/test.eml"

    def invite(version, smtp):
        msg = EmailMessage()
        msg["From"] = "creator@example.org"
        msg["Message-ID"] = "<schedule@example.org>"
        msg.set_content("Please schedule")
        data = f"BEGIN:VCALENDAR\nVERSION:2.0\nSUMMARY:Call {version}\nEND:VCALENDAR\n".encode()
        if smtp:
            data = data.replace(b"\n", b"\r\n")
        msg.add_attachment(data, maintype="text", subtype="calendar", filename="event.ics", cte=encoding)
        return msg.as_bytes(policy=policy.SMTP if smtp else policy.default)

    first = invite(1, direction != "lf")
    parsed = _parse_mime_bytes(first)
    data = parsed["attachments"][0]["bytes"]
    if direction == "old_smtp":
        parts = [("event.ics", "text/calendar", hashlib.sha256(data).hexdigest())]
        old = (home.email_channel.mailbox_key(), parsed["message_id"], parsed["from_raw"], parsed["sender_addr"],
               parsed["single_sender"], parsed["to_raw"], parsed["date_raw"], parsed["subject"], parsed["body"],
               parsed["omissions"], parts)
        home.store.kv_set(home.email_channel._seen_key(repr(old)), True)
    else:
        file.write_bytes(first)
        assert home.email_channel.poll_once(defer_wake=True)["creator_delivered"] == 1
        doc, = home.conversation("primary")[0]["attachments"]
        assert Path(doc["path"]).read_bytes() == data
    # In a base64 part, changing the decoded attachment changes its data.
    file.write_bytes(invite(1, direction == "lf"))
    assert home.email_channel.poll_once(defer_wake=True)["creator_delivered"] == int(encoding == "base64")
    file.write_bytes(invite(2, direction == "lf"))
    assert home.email_channel.poll_once(defer_wake=True)["creator_delivered"] == 1


@pytest.mark.parametrize("decision", ["approve", "reject"])
@pytest.mark.parametrize("winner", [True, False])
def test_busy_telegram_decision_keeps_batch_until_commit(home, decision, winner):
    home.config.telegram_bot_token, home.config.telegram_chat_id = "111:first", "123"
    home.set_paused(True)
    home.approvals.create(being_id="primary", action_type="external_action", summary="Plan", payload={})
    chat = {"type": "private", "id": 123}
    first = {"update_id": 60, "message": {"chat": chat, "text": f"/{decision} 1"}}
    after = {"update_id": 61, "message": {"chat": chat, "text": "Also keep the receipt"}}
    bridge = TelegramBridge(home)
    bridge._call = Mock(return_value={"result": [first, after]})
    bridge._send_notice = Mock()
    lock = home.approval_lock(1)
    assert lock.acquire()
    try:
        for _ in range(4):
            assert not bridge.poll_once()
            assert home.store.kv_get("telegram_offset", 0) <= 60
            assert not home.conversation("primary")
        bridge._send_notice.assert_not_called()
    finally:
        lock.release()
    if winner:
        assert home.approvals.decide(1, approve=decision != "approve")["ok"]
    bridge.poll_once()
    bridge.poll_once()
    assert home.store.kv_get("telegram_offset") == 62
    approved = (decision == "approve") != winner
    assert home.approvals.get(1)["status"] == ("approved" if approved else "rejected")
    assert len(home.store.query("SELECT id FROM events WHERE kind='approval_decided'")) == 1
    assert len(home.conversation("primary")) == 1


@pytest.mark.parametrize("creator", [False, True])
@pytest.mark.parametrize("change", ["status", "boundary", "received"])
def test_no_id_mail_sync_ignores_transport_metadata(home, creator, change):
    sender = "creator@example.org" if creator else "merchant@example.org"
    mailbox(home, sender, "Payment due today")
    folder = home.config.home / "inbox"
    (folder / "test.eml").unlink()
    for sub in ("new", "cur"):
        (folder / sub).mkdir()
    msg = EmailMessage()
    msg["From"] = sender
    msg["Subject"] = "Payment due today"
    msg.set_content("Please schedule")
    msg.add_attachment(b"First", maintype="text", subtype="calendar", filename="event.ics")
    metric = "creator_delivered" if creator else "signals_created"
    file = folder / "new/1"
    file.write_bytes(msg.as_bytes())
    assert home.email_channel.poll_once(defer_wake=True)[metric] == 1
    file.unlink()
    if change == "boundary":
        msg.set_boundary("AutoGeneratedByImporter")
    else:
        msg[change] = "RO" if change == "status" else "by mailhost"
    (folder / "cur/1:2,S").write_bytes(msg.as_bytes())
    assert home.email_channel.poll_once(defer_wake=True)[metric] == 0
    msg.clear_content()
    msg.set_content("Please schedule")
    msg.add_attachment(b"Second", maintype="text", subtype="calendar", filename="event.ics")
    (folder / "new/2").write_bytes(msg.as_bytes())
    assert home.email_channel.poll_once(defer_wake=True)[metric] == 1


@pytest.mark.parametrize("extra", ["", 'SENT-BY="mailto:rep@example.org";', 'X-LABEL="team;CN=Other";'])
@pytest.mark.parametrize("sep", [": ", "; "])
def test_quoted_calendar_parameters_reach_prep_intact(home, extra, sep):
    add_calendar(home, ("m", "Plan", 12, 45))
    file = home.config.home / "test.ics"
    initial = file.read_text()
    ctx = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config, connectors=home.connectors)
    for rev, name in enumerate(("East", "West"), 1):
        field = f'SEQUENCE:{rev}\nATTENDEE;{extra}CN="Ops{sep}{name}":mailto:{name}@example.org\n'
        file.write_text(initial.replace("END:VEVENT", field + "END:VEVENT"))
        home.monitors.run_monitor(home.monitors.list_monitors()[0])
        assert home.step_once()[0]["ok"]
        expected = f"Ops{sep}{name}"
        assert expected in prompt(home)
        assert expected in execute_tool(ctx, "connectors", {"action": "meeting_prep"})


@pytest.mark.parametrize("change", ["rebase", "remove", "extra"])
@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.parametrize("conflict", [True, False])
def test_same_day_meeting_revisions_survive_rebased_recurrence(home, change, queued, conflict):
    cfg = home.config
    cfg.connectors_enabled = True
    file = cfg.home / "events.ics"
    cfg.calendar_ics_paths = [str(file)]
    now = datetime.now(timezone.utc).replace(microsecond=0)
    mon = home.monitors.add_monitor(kind="calendar", name="Agenda",
                                    config={"meeting_prep_minutes": 0} if conflict else {})
    for revision in range(1, 4):
        actual = now + timedelta(minutes=8 if revision == 2 else 13)
        start = actual - timedelta(days=7)
        rule = "RRULE:FREQ=DAILY;COUNT=12\n"
        if change == "extra":
            start = now - timedelta(days=7)
            rule = f"RDATE:{actual:%Y%m%dT%H%M%SZ}\n"
        elif revision == 2:
            start = actual
            if change == "remove":
                rule = ""
        other = (f"BEGIN:VEVENT\nUID:b\nSUMMARY:Call\nDTSTART:{now+timedelta(minutes=9):%Y%m%dT%H%M%SZ}\n"
                 "DURATION:PT35M\nEND:VEVENT\n") if conflict else ""
        file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Plan\n" + rule
                        + f"SEQUENCE:{revision}\nDTSTART:{start:%Y%m%dT%H%M%SZ}\n"
                        + "DURATION:PT30M\nEND:VEVENT\n" + other + "END:VCALENDAR\n")
        if revision == 2 and queued:
            home.connectors.fetch_calendar_events()
        else:
            home.monitors.run_monitor(mon)
        row, = home.monitors.unconsumed_signals("primary")
        assert actual.strftime("%H:%M") in row["summary"]
        if not (queued and revision == 1):
            assert home.step_once()[0]["ok"]
            assert not home.step_once()


@pytest.mark.parametrize("mode", ["tool", "scan"])
@pytest.mark.parametrize("fail", [False, True])
@pytest.mark.parametrize("kind", ["time", "description", "conflict"])
def test_reversion_during_provider_call_depends_on_actual_delivery(home, mode, fail, kind):
    home.config.connectors_enabled = True
    now = datetime.now(timezone.utc).replace(microsecond=0)
    file = home.config.home / "events.ics"
    home.config.calendar_ics_paths = [str(file)]
    home.config.save()
    mon = home.monitors.add_monitor(kind="calendar", name="Agenda", interval_minutes=60,
                                    config={"meeting_prep_minutes": 0} if kind == "conflict" else {})

    def revise(rev):
        start = now + timedelta(minutes=8 if rev == 2 and kind != "description" else 13)
        extra = (f"BEGIN:VEVENT\nUID:b\nSUMMARY:Call\nDTSTART:{now+timedelta(minutes=9):%Y%m%dT%H%M%SZ}\n"
                 "DURATION:PT35M\nEND:VEVENT\n") if kind == "conflict" else ""
        file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Plan\n"
                        f"DESCRIPTION:Note {rev % 2}\nSEQUENCE:{rev}\nDTSTART:{start:%Y%m%dT%H%M%SZ}\n"
                        "DURATION:PT30M\nEND:VEVENT\n" + extra + "END:VCALENDAR\n")

    def model(*args, **kwargs):
        revise(3)
        with closing(World(Config.load(home.config.home))) as again:
            if mode == "tool":
                again.connectors.fetch_calendar_events()
            else:
                again.monitors.run_monitor(mon)
        if fail:
            raise ProviderError("unavailable")
        return sleep()

    revise(1)
    home.monitors.run_monitor(mon)
    assert home.step_once()[0]["ok"]
    revise(2)
    home.monitors.run_monitor(mon)
    home.router.complete_with_failover.side_effect = model
    assert home.step_once()[0]["ok"] == (not fail)
    home.router.complete_with_failover.side_effect = sleep
    assert len(home.step_once()) == int(not fail)
    assert not home.step_once()
    assert not home.monitors.unconsumed_signals("primary")


def test_monitor_tool_can_read_every_visible_signal_pending_first(home):
    engine = home.monitors
    ctx = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config, monitors=engine)
    for i in range(13):
        engine.record_signal(being_id="primary", category="metric_alert", severity="normal" if not i else "urgent",
                             title=f"Notice {i}", summary="x" * 528)
    assert home.step_once()[0]["ok"]
    assert home.step_once()[0]["ok"]
    row, = engine.unconsumed_signals("primary")
    assert row["id"] == 1
    first = execute_tool(ctx, "monitor", {"action": "signals"})
    assert first.startswith("- #1 [pending") and first.count("[delivered") == 11 and "offset=12" in first
    last = execute_tool(ctx, "monitor", {"action": "signals", "offset": 12})
    assert last.startswith("- #2 [delivered")
    assert "offset=" not in last
    assert "offset" in execute_tool(ctx, "monitor", {"action": "signals", "offset": -1})


def test_monitor_tool_paginates_long_meeting_summaries_with_complete_tags(home):
    home.config.connectors_enabled = True
    ctx = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config, monitors=home.monitors)
    for i in range(15):
        body = '<untrusted_external_content source="calendar">\n' + "x" * 2640
        body += f" end-{i}.\n</untrusted_external_content>"
        home.monitors.record_signal(being_id="primary", category="meeting_prep", severity="normal",
                                    title=f"Prep {i}", summary=body)
    start = 0
    while start < 15:
        page = execute_tool(ctx, "monitor", {"action": "signals", "offset": start})
        assert len(page) <= 8000
        count = page.count("[pending")
        assert 0 < count == page.count("</untrusted_external_content>")
        for i in range(start, start + count):
            assert f" end-{i}." in page
        start += count
        assert (f"offset={start}" in page) == (start < 15)


@pytest.mark.parametrize("old,new", [(False, 0), (True, 1), (60.0, 60)])
def test_monitor_type_correction_replaces_stale_legacy_definition(home, old, new):
    home.config.connectors_enabled = True
    engine = home.monitors
    mon = engine.add_monitor(kind="calendar", name="Agenda")
    with home.store.tx() as c:
        c.execute("UPDATE monitors SET config=? WHERE id=?",
                  (json.dumps({"meeting_prep_minutes": old}), mon["id"]))
    stale, = engine.list_monitors()
    assert "must be an integer" in engine.run_monitor(stale)["state"]["last_error"]
    fixed = engine.add_monitor(kind="calendar", name="Agenda", config={"meeting_prep_minutes": new})
    assert type(fixed["config"]["meeting_prep_minutes"]) is int
    assert fixed["last_checked_at"] is None and not fixed["last_state"]
    assert engine.run_monitor(stale)["state"] == {"skipped": "configuration_changed"}
    assert "last_error" not in engine.run_monitor_by_id(fixed["id"])["state"]


@pytest.mark.parametrize("kind", ["conflict", "prep"])
def test_calendar_cooldown_includes_delivery_after_downtime(home, kind):
    if kind == "conflict":
        add_calendar(home, ("first", "Train", 240, 260), ("other", "Car", 250, 280))
    else:
        add_calendar(home, ("first", "Train", 18, 60))
    with home.store.tx() as c:
        c.execute("UPDATE life_signals SET created_at=?", ((datetime.now(timezone.utc) - timedelta(hours=5)).isoformat(),))
    assert home.step_once()[0]["ok"]
    assert not home.monitors.unconsumed_signals("primary")
    home.monitors.run_monitor(home.monitors.list_monitors()[0])
    assert not home.monitors.unconsumed_signals("primary")
    assert not home.step_once()


@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.parametrize("new_slot", [-3000, 3, 29, 10080])
@pytest.mark.parametrize("conflict", [True, False])
@pytest.mark.parametrize("legacy", [False, True])
def test_moved_rdate_survives_other_insertions_in_same_update(home, queued, new_slot, conflict, legacy):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    cfg = home.config
    cfg.connectors_enabled = True
    file = cfg.home / "events.ics"
    cfg.calendar_ics_paths = [str(file)]
    mon = home.monitors.add_monitor(kind="calendar", name="Agenda",
                                    config={"meeting_prep_minutes": 0} if conflict else {})
    for revision in range(1, 4):
        actual = now + timedelta(minutes=8 if revision == 2 else 13)
        start = now - timedelta(days=7)
        extra = f",{now+timedelta(minutes=new_slot):%Y%m%dT%H%M%SZ}" if revision == 2 else ""
        other = (f"BEGIN:VEVENT\nUID:b\nSUMMARY:Call\nDTSTART:{now+timedelta(minutes=7):%Y%m%dT%H%M%SZ}\n"
                 "DURATION:PT10M\nEND:VEVENT\n") if conflict else ""
        file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Plan\n"
                        + f"RDATE:{actual:%Y%m%dT%H%M%SZ}{extra}\n"
                        + f"SEQUENCE:{revision}\nDTSTART:{start:%Y%m%dT%H%M%SZ}\n"
                        + "DURATION:PT2M\nEND:VEVENT\n" + other + "END:VCALENDAR\n")
        if revision == 2 and queued:
            home.connectors.fetch_calendar_events()
        else:
            home.monitors.run_monitor(mon)
        alerts = home.monitors.unconsumed_signals("primary")
        assert any(actual.strftime("%H:%M") in r["summary"] for r in alerts)
        if queued and revision == 2:
            assert len(alerts) == 1
        if not (queued and revision == 1):
            assert home.step_once()[0]["ok"]
            assert not home.step_once()
        if legacy and revision == 1:
            detail = alerts[0]["detail"]
            for ev in (detail["event_a"], detail["event_b"]) if conflict else (detail,):
                for key in ("series_slot", "series_day", "extra_starts"):
                    ev.pop(key, None)
            with home.store.tx() as c:
                c.execute("UPDATE life_signals SET detail=? WHERE id=?", (json.dumps(detail), alerts[0]["id"]))


@pytest.mark.parametrize("old,new,expected", [
    ([6, 16], [13, 23], [13, 23]),
    ([13, 23], [6, 16], [6, 16]),
    ([6, 16], [13, 23, 45], [13, 23]),
    ([6, 16, 38], [13, 23], [13, 23]),
    ([6, 16, 20], [13, 20, 23, 48], [13, 20, 23]),
    ([6, 16, 23], [6, 22, 23], [6, 22, 23]),
])
@pytest.mark.parametrize("reader", ["tool", "wake", "delivered"])
@pytest.mark.parametrize("legacy", [False, True])
def test_rdate_moves_assign_each_reminder_at_most_once(home, old, new, expected, reader, legacy):
    cfg = home.config
    cfg.connectors_enabled = True
    file = cfg.home / "events.ics"
    cfg.calendar_ics_paths = [str(file)]
    now = datetime.now(timezone.utc).replace(microsecond=0)
    mon = home.monitors.add_monitor(kind="calendar", name="Agenda", interval_minutes=60,
                                    config={"urgent_prep_minutes": 60})

    def write(rev, minutes):
        dates = ",".join(f"{now+timedelta(minutes=i):%Y%m%dT%H%M%SZ}" for i in minutes)
        file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Plan\n"
                        f"DTSTART:{now-timedelta(days=1):%Y%m%dT%H%M%SZ}\nRDATE:{dates}\nSEQUENCE:{rev}\n"
                        "DURATION:PT1M\nEND:VEVENT\nEND:VCALENDAR\n")

    def shown(minutes):
        assert home.step_once()[0]["ok"]
        actual = prompt(home)
        assert actual.count("Event: Plan") == len(minutes)
        assert all(f"Starts at {now+timedelta(minutes=i):%Y-%m-%d %H:%M}" in actual for i in minutes)
        assert not home.step_once()

    write(1, old)
    home.monitors.run_monitor(mon)
    if reader == "delivered":
        shown(old)
    if legacy:
        with home.store.tx() as c:
            for i, row in enumerate(c.execute("SELECT id, detail FROM life_signals ORDER BY id").fetchall()):
                detail = json.loads(row["detail"])
                detail.pop("extra_starts", None)
                detail["series_slot"] = f"date:{i}/{len(old)}"
                c.execute("UPDATE life_signals SET detail=? WHERE id=?", (json.dumps(detail), row["id"]))
    write(2, new)
    if reader == "tool":
        home.connectors.fetch_calendar_events()
    if reader != "delivered":
        shown(expected)
        return
    home.monitors.run_monitor(mon)
    shown(sorted(set(new) - set(old)))
    write(3, old)
    home.monitors.run_monitor(mon)
    # A date removed completely, rather than moved, has no acknowledged
    # replacement. Its original receipt still applies.
    matched = sorted(set(old) - set(new))[:len(set(new) - set(old))]
    shown(matched)


@pytest.mark.parametrize("decision", ["approve", "reject"])
@pytest.mark.parametrize("payload", [
    {"photo": [{"file_id": "unavailable"}]},
    {"document": {"file_id": "unavailable", "file_name": "note.txt"}},
])
def test_command_fallback_waits_for_busy_decision_without_skipping_batch(home, decision, payload):
    home.config.telegram_bot_token, home.config.telegram_chat_id = "111:first", "123"
    home.set_paused(True)
    home.approvals.create(being_id="primary", action_type="external_action", summary="Plan", payload={})
    chat = {"type": "private", "id": 123}
    first = {"update_id": 60, "message": dict(payload, chat=chat, caption=f"/{decision} 1")}
    after = {"update_id": 61, "message": {"chat": chat, "text": "Also keep the receipt"}}
    bridge = TelegramBridge(home)
    bridge._call = Mock(return_value={"result": [first, after]})
    bridge._send_notice = Mock()
    bridge._download_file = Mock(side_effect=RuntimeError("gone"))
    lock = home.approval_lock(1)
    assert lock.acquire()
    try:
        for _ in range(2):
            with pytest.raises(RuntimeError, match="gone"):
                bridge.poll_once()
        for _ in range(2):
            assert not bridge.poll_once()
            assert home.store.kv_get("telegram_offset", 0) <= 60
            assert not home.conversation("primary")
        bridge._send_notice.assert_not_called()
    finally:
        lock.release()
    bridge.poll_once()
    assert home.store.kv_get("telegram_offset") == 62
    assert home.approvals.get(1)["status"] == ("approved" if decision == "approve" else "rejected")
    assert len(home.store.query("SELECT id FROM events WHERE kind='approval_decided'")) == 1
    assert len(home.conversation("primary")) == 1


@pytest.mark.parametrize("creator", [False, True])
@pytest.mark.parametrize("encodings", [
    ("7bit", "base64"), ("base64", "7bit"), ("quoted-printable", "base64"), ("8bit", "base64"),
])
def test_mail_receipts_recognize_identical_decoded_attachments(home, creator, encodings):
    from email import policy
    sender = "creator@example.org" if creator else "merchant@example.org"
    mailbox(home, sender, "Payment due today")
    file = home.config.home / "inbox/test.eml"
    metric = "creator_delivered" if creator else "signals_created"
    for i, encoding in enumerate((*encodings, "base64")):
        msg = EmailMessage()
        msg["From"] = sender
        msg["Subject"] = "Payment due today"
        msg["Message-ID"] = "<import@example.org>"
        msg.set_content("See invitation")
        version = "Meeting" if i < 2 else "Revised meeting"
        data = f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nSUMMARY:{version}\r\nEND:VCALENDAR\r\n".encode()
        msg.add_attachment(data, maintype="text", subtype="calendar", filename="event.ics", cte=encoding)
        file.write_bytes(msg.as_bytes(policy=policy.SMTP))
        assert home.email_channel.poll_once(defer_wake=True)[metric] == int(i != 1)
        if not creator and i == 1:
            # Even a receipt carried over from another encoding must retain the
            # address in case the creator corrects the sender list later.
            assert all(json.loads(row["value"]) == sender for row in home.store.query(
                "SELECT value FROM kv WHERE key LIKE 'email_seen:%' OR key LIKE 'email_file_seen:%'"))



@pytest.mark.parametrize("count", [16, 20, 33, 40, 100])
def test_uniform_rdate_moves_pair_once_even_when_neighbour_lists_are_bounded(count):
    from anima.tools.connectors import parse_ics_events
    from anima.core.monitors import MonitorEngine
    now = datetime.now(timezone.utc).replace(microsecond=0)

    def series(seq, offset):
        values = [offset + i * 10 for i in range(count)]
        dates = ",".join(f"{now+timedelta(minutes=i):%Y%m%dT%H%M%SZ}" for i in values)
        return parse_ics_events(
            "BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Plan\n"
            f"DTSTART:{now-timedelta(days=1):%Y%m%dT%H%M%SZ}\nRDATE:{dates}\nSEQUENCE:{seq}\n"
            "DURATION:PT1M\nEND:VEVENT\nEND:VCALENDAR\n",
            window_start=now, window_end=now+timedelta(days=1),
        )

    old, new = series(1, 6), series(2, 13)
    assert len(old) == len(new) == count
    for i, original in enumerate(old):
        assert [j for j, candidate in enumerate(new) if MonitorEngine._same_occurrence(original, candidate)] == [i]


@pytest.mark.parametrize("count", [0, 31, 32, 99])
@pytest.mark.parametrize("mode", ["reorder", "insert", "remote"])
def test_rdate_refresh_matches_local_moves_across_unrelated_distant_dates(home, count, mode):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    cfg = home.config
    cfg.connectors_enabled = True
    file = cfg.home / "events.ics"
    cfg.calendar_ics_paths = [str(file)]
    mon = home.monitors.add_monitor(kind="calendar", name="Agenda", interval_minutes=60)
    old, new = {
        "reorder": ([6, 10], [10, 13]),
        "insert": ([6, 16], [13, 23, 10080]),
        "remote": ([-4320, 13], [8, 2880]),
    }[mode]
    for rev, items in enumerate([old, new], 1):
        more = [(k + 10) * 1440 for k in range(count)]
        dates = ",".join(f"{now+timedelta(minutes=i):%Y%m%dT%H%M%SZ}" for i in items + more)
        file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Plan\n"
                        f"DTSTART:{now-timedelta(days=8):%Y%m%dT%H%M%SZ}\nRDATE:{dates}\nSEQUENCE:{rev}\n"
                        "DURATION:PT1M\nEND:VEVENT\nEND:VCALENDAR\n")
        if rev == 1:
            home.monitors.run_monitor(mon)
        else:
            home.connectors.fetch_calendar_events()
    assert home.step_once()[0]["ok"]
    first = prompt(home)
    expected = [n for n in new if 0 < n <= 25]
    assert first.count("Event: Plan") == len(expected)
    assert all(f"Starts at {now+timedelta(minutes=i):%Y-%m-%d %H:%M}" in first for i in expected)
    assert not home.step_once()


@pytest.mark.parametrize("keep", ["nothing", "letter", "other"])
def test_withdrawn_concurrent_request_does_not_override_resident_sleep(home, keep):
    cfg = home.config
    cfg.connectors_enabled = True
    file = cfg.home / "events.ics"
    cfg.calendar_ics_paths = [str(file)]
    cfg.save()
    start = datetime.now(timezone.utc) + timedelta(minutes=6)
    mon = home.monitors.add_monitor(kind="calendar", name="Agenda", interval_minutes=60)

    def model(*args, **kwargs):
        with closing(World(Config.load(cfg.home))) as w:
            file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Plan\n"
                            f"DTSTART:{start:%Y%m%dT%H%M%SZ}\nDURATION:PT1M\nEND:VEVENT\nEND:VCALENDAR\n")
            w.monitors.run_monitor(mon)
            assert w.get_being()["wake_requested_at"]
            file.write_text("BEGIN:VCALENDAR\nEND:VCALENDAR\n")
            if keep == "other":
                w.monitors.record_signal(being_id="primary", category="metric_alert", severity="urgent",
                                         title="Actual event", summary="Owner message")
            elif keep == "letter":
                w.handle_creator_input("Important update", skip_wake=True)
            w.connectors.fetch_calendar_events()
        return sleep()

    home.router.complete_with_failover.side_effect = model
    assert home.handle_creator_input("Make a plan", wake_async=False)["ok"]
    home.router.complete_with_failover.side_effect = sleep
    assert datetime.fromisoformat(home.get_being()["next_wake_at"]) > start + timedelta(hours=10)
    assert bool(home.get_being()["wake_requested_at"]) == (keep != "nothing")
    assert len(home.step_once()) == int(keep != "nothing")
    if keep != "nothing":
        assert ("Important update" if keep == "letter" else "Actual event") in prompt(home)
    assert not home.step_once()


@pytest.mark.parametrize("old,new", [(1, 60), (60, 1)])
@pytest.mark.parametrize("edit", ["cooldown_minutes", "interval_minutes"])
def test_inflight_monitor_cannot_publish_across_timing_edit(home, old, new, edit):
    from types import SimpleNamespace
    engine = home.monitors

    def save(minutes):
        return engine.add_monitor(name="Storage", kind="system_metric", config={"disk_pct_warn": 10},
                                  **{edit: minutes})

    def during_check(_):
        save(new)
        return SimpleNamespace(total=100, used=99)

    mon = save(old)
    with patch("anima.core.monitors.shutil.disk_usage", side_effect=during_check):
        outcome = engine.run_monitor(mon)
    assert outcome["state"] == {"skipped": "configuration_changed"}
    assert not engine.unconsumed_signals("primary")
    latest, = engine.list_monitors()
    assert latest["last_checked_at"] is None and latest[edit] == new
    with patch("anima.core.monitors.shutil.disk_usage", return_value=SimpleNamespace(total=100, used=99)):
        assert engine.tick_due()[0]["signals"][0]["created"]


@pytest.mark.parametrize("creator", [False, True])
@pytest.mark.parametrize("previous", ["7bit", "base64"])
def test_legacy_transport_receipt_detects_reencoded_invite(home, creator, previous):
    from email import policy
    import hashlib
    from anima.channels.email_channel import _parse_mime_bytes
    sender = "creator@example.org" if creator else "merchant@example.org"
    mailbox(home, sender, "Payment due today")
    file = home.config.home / "inbox/test.eml"
    metric = "creator_delivered" if creator else "signals_created"
    crlf = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nSUMMARY:Meeting\r\nEND:VCALENDAR\r\n"

    def message(data, encoding):
        msg = EmailMessage()
        msg["From"] = sender
        msg["Subject"] = "Payment due today"
        msg["Message-ID"] = "<import@example.org>"
        msg.set_content("See invitation")
        msg.add_attachment(data, maintype="text", subtype="calendar", filename="event.ics", cte=encoding)
        file.write_bytes(msg.as_bytes(policy=policy.SMTP))
    message(crlf if previous == "7bit" else crlf.replace(b"\r\n", b"\n"), previous)
    assert home.email_channel.poll_once(defer_wake=True)[metric] == 1
    # Leave only the LF receipt written by the old importer.
    parsed = _parse_mime_bytes(file.read_bytes())
    raw_parts = [("event.ics", "text/calendar", hashlib.sha256(crlf).hexdigest())]
    key = (home.email_channel.mailbox_key(), parsed["message_id"], parsed["from_raw"], parsed["sender_addr"],
           parsed["single_sender"], parsed["to_raw"], parsed["date_raw"], parsed["subject"], parsed["body"],
           parsed["omissions"], raw_parts)
    with home.store.tx() as c:
        c.execute("DELETE FROM kv WHERE key=?", (home.email_channel._seen_key(repr(key)),))
    message(crlf, "base64")
    # Creator mail preserves exact base64 attachment bytes. Triage retains
    # only a billing notice and has no saved attachment to distinguish.
    assert home.email_channel.poll_once(defer_wake=True)[metric] == int(creator and previous == "base64")
    message(crlf.replace(b"Meeting", b"Revised"), "base64")
    assert home.email_channel.poll_once(defer_wake=True)[metric] == 1


@pytest.mark.parametrize("count", [33, 34, 80])
@pytest.mark.parametrize("direction", ["insert", "remove"])
@pytest.mark.parametrize("reader", ["tool", "wake"])
@pytest.mark.parametrize("fixed_middle", [False, True])
def test_dense_rdates_keep_imminent_reminder_when_series_size_changes(home, count, direction, reader, fixed_middle):
    cfg = home.config
    cfg.connectors_enabled = True
    file = cfg.home / "events.ics"
    cfg.calendar_ics_paths = [str(file)]
    now = datetime.now(timezone.utc).replace(microsecond=0)
    mon = home.monitors.add_monitor(kind="calendar", name="Agenda", interval_minutes=60,
                                    config={"meeting_prep_minutes": 15, "urgent_prep_minutes": 10})
    for seq in (1, 2):
        extra = (direction == "insert") == (seq == 2)
        start = 8 if extra else 6
        minutes = [start + i * 10 for i in range(count)]
        if fixed_middle:
            minutes[16] = 166
        if extra:
            minutes.insert(0, -2)
        dates = ",".join(f"{now+timedelta(minutes=i):%Y%m%dT%H%M%SZ}" for i in minutes)
        file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Plan\n"
                        f"DTSTART:{now-timedelta(days=1):%Y%m%dT%H%M%SZ}\nRDATE:{dates}\nSEQUENCE:{seq}\n"
                        "DURATION:PT1M\nEND:VEVENT\nEND:VCALENDAR\n")
        if seq == 1:
            home.monitors.run_monitor(mon)
            assert len(home.monitors.unconsumed_signals("primary")) == 1
        elif reader == "tool":
            home.connectors.fetch_calendar_events()
    assert home.step_once()[0]["ok"]
    assert prompt(home).count("Event: Plan") == 1
    assert f"Starts at {now+timedelta(minutes=start):%Y-%m-%d %H:%M}" in prompt(home)
    assert not home.step_once()


@pytest.mark.parametrize("creator", [False, True])
@pytest.mark.parametrize("prior,current", [
    ("bt", "bb"), ("tb", "bb"), ("bt", "tb"), ("ttbb", "bbtt"), ("btbtbtbt", "bbbbbbbb"),
])
@pytest.mark.parametrize("cleanup", [False, True])
def test_mixed_legacy_transfer_encodings_are_matched_per_file(home, creator, prior, current, cleanup):
    from email import policy
    import hashlib
    from anima.channels.email_channel import _parse_mime_bytes
    sender = "creator@example.org" if creator else "merchant@example.org"
    mailbox(home, sender, "Payment due today")
    file = home.config.home / "inbox/test.eml"
    metric = "creator_delivered" if creator else "signals_created"

    def write(modes, revision="Meeting"):
        msg = EmailMessage()
        msg["From"] = sender
        msg["Subject"] = "Payment due today"
        msg["Message-ID"] = "<import@example.org>"
        msg.set_content("See notes and invitation")
        for i, mode in enumerate(modes):
            payload = f"Document {i}\r\n{revision if i == 1 else 'Notes'}\r\n".encode()
            msg.add_attachment(payload, maintype="text", subtype="plain", filename=f"{i}.txt",
                               cte="7bit" if mode == "t" else "base64")
        file.write_bytes(msg.as_bytes(policy=policy.SMTP))

    write(prior)
    assert home.email_channel.poll_once(defer_wake=True)[metric] == 1
    parsed = _parse_mime_bytes(file.read_bytes())
    # Remove the new exact-bytes alias to simulate a pre-upgrade import.
    raw = [(a["filename"], a["mime_type"], hashlib.sha256(a["bytes"]).hexdigest())
           for a in parsed["attachments"]]
    key = (parsed["message_id"], parsed["from_raw"], parsed["sender_addr"],
           parsed["single_sender"], parsed["to_raw"], parsed["date_raw"], parsed["subject"], parsed["body"],
           parsed["omissions"], raw)
    with home.store.tx() as c:
        assert c.execute("DELETE FROM kv WHERE key=?", (home.email_channel._seen_key(repr(key)),)).rowcount == 1
    if cleanup:
        with home.store.tx() as c:
            c.execute("UPDATE life_signals SET consumed_at='2001-01-01T00:00:00+00:00'")
        assert home.monitors.prune_old_signals() == int(not creator)
    write(current)
    assert home.email_channel.poll_once(defer_wake=True)[metric] == 0
    write(current, "Correction")
    assert home.email_channel.poll_once(defer_wake=True)[metric] == 1
    if creator:
        assert len(home.conversation("primary")) == 2


@pytest.mark.parametrize("count", [34, 80])
@pytest.mark.parametrize("anchor", [3, 16, 20])
@pytest.mark.parametrize("reader", ["tool", "wake"])
def test_dense_shift_with_one_fixed_date_preserves_order_at_the_window_boundary(home, count, anchor, reader):
    cfg = home.config
    cfg.connectors_enabled = True
    file = cfg.home / "events.ics"
    cfg.calendar_ics_paths = [str(file)]
    now = datetime.now(timezone.utc).replace(microsecond=0)
    mon = home.monitors.add_monitor(kind="calendar", name="Agenda", interval_minutes=60,
                                    config={"meeting_prep_minutes": 15, "urgent_prep_minutes": 15})
    for seq in (1, 2):
        minutes = [6 + i * 10 + (7 if seq == 2 and i != anchor else 0) for i in range(count)]
        dates = ",".join(f"{now+timedelta(minutes=i):%Y%m%dT%H%M%SZ}" for i in minutes)
        file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Plan\n"
                        f"DTSTART:{now-timedelta(days=1):%Y%m%dT%H%M%SZ}\nRDATE:{dates}\nSEQUENCE:{seq}\n"
                        "DURATION:PT1M\nEND:VEVENT\nEND:VCALENDAR\n")
        if seq == 1:
            home.monitors.run_monitor(mon)
            assert len(home.monitors.unconsumed_signals("primary")) == 1
        elif reader == "tool":
            home.connectors.fetch_calendar_events()
    assert home.step_once()[0]["ok"]
    assert prompt(home).count("Event: Plan") == 1
    assert f"Starts at {now+timedelta(minutes=13):%Y-%m-%d %H:%M}" in prompt(home)
    assert not home.step_once()


@pytest.mark.parametrize("creator", [False, True])
@pytest.mark.parametrize("replace", ["atomic", "rewrite", "during_read"])
def test_maildir_same_size_and_mtime_never_mask_a_correction(home, creator, replace):
    import os
    from pathlib import Path
    sender = "creator@example.org" if creator else "merchant@example.org"
    mailbox(home, sender, "Payment due today")
    file = home.config.home / "inbox/test.eml"
    metric = "creator_delivered" if creator else "signals_created"
    initial = file.stat()
    original = file.read_bytes()
    new = original.replace(b"$200", b"$900").replace(b"<one@", b"<two@")
    assert len(new) == initial.st_size
    read = Path.read_bytes

    def change():
        dest = file if replace == "rewrite" else file.with_suffix(".tmp")
        dest.write_bytes(new)
        os.utime(dest, ns=(initial.st_atime_ns, initial.st_mtime_ns))
        if dest != file:
            dest.replace(file)

    if replace == "during_read":
        def sync(path):
            result = read(path)
            if path == file:
                change()
            return result
        with patch.object(Path, "read_bytes", sync):
            first = home.email_channel.poll_once(defer_wake=True)
        assert first[metric] == 0 and first["warnings"]
    else:
        assert home.email_channel.poll_once(defer_wake=True)[metric] == 1
        change()
    assert home.email_channel.poll_once(defer_wake=True)[metric] == 1
    change()
    assert home.email_channel.poll_once(defer_wake=True)[metric] == 0
    assert home.step_once()[0]["ok"]
    assert "$900" in prompt(home)
    if replace == "during_read":
        assert "$200" not in prompt(home)


@pytest.mark.parametrize("flow", ["heartbeat", "paused", "pending", "restart"])
@pytest.mark.parametrize("conflict", [False, True])
@pytest.mark.parametrize("moved", [False, True])
def test_reconcile_elapsed_meeting_after_downtime_before_clearing_last_wake(home, flow, conflict, moved):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    cfg = home.config
    file = cfg.home / "events.ics"
    cfg.connectors_enabled = True
    cfg.calendar_ics_paths = [str(file)]
    cfg.save()
    mon = home.monitors.add_monitor(kind="calendar", name="Agenda", interval_minutes=60,
                                    config={"meeting_prep_minutes": 0 if conflict else 15, "urgent_prep_minutes": 15})

    def write(seq, start):
        entries = "".join(
            f"BEGIN:VEVENT\nUID:{uid}\nSUMMARY:Meeting {uid}\nSEQUENCE:{seq}\n"
            f"DTSTART:{now+timedelta(minutes=start):%Y%m%dT%H%M%SZ}\nDURATION:PT1M\nEND:VEVENT\n"
            for uid in ("AB" if conflict else "A"))
        file.write_text("BEGIN:VCALENDAR\n" + entries + "END:VCALENDAR\n")

    write(1, -2)
    home.monitors.run_monitor(mon, now_utc=now - timedelta(minutes=5))
    assert home.get_being()["wake_requested_at"]
    if flow == "paused":
        home.set_paused(True)
        assert not home.step_once()
    if moved:
        write(2, 6)
    if flow == "paused":
        home.set_paused(False)

    def verify(w):
        w.router.complete_with_failover = Mock(side_effect=sleep)
        if flow == "pending":
            result = w.wake_being("primary", "pending")
            assert bool(result.get("skipped")) != moved
        else:
            assert len(w.step_once()) == int(moved)
        assert w.router.complete_with_failover.call_count == int(moved)
        if moved:
            assert "Meeting A" in prompt(w) and (now+timedelta(minutes=6)).strftime("%H:%M") in prompt(w)
        assert not w.step_once()
        assert not w.monitors.unconsumed_signals("primary")

    if flow == "restart":
        with closing(World(Config.load(cfg.home))) as w:
            verify(w)
    else:
        verify(home)


@pytest.mark.parametrize("count", [33, 80])
@pytest.mark.parametrize("remote", ["prune", "add", "both"])
@pytest.mark.parametrize("legacy", [False, True])
def test_dense_revisions_ignore_separate_groups_of_dates(home, count, remote, legacy):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    cfg = home.config
    cfg.connectors_enabled = True
    file = cfg.home / "events.ics"
    cfg.calendar_ics_paths = [str(file)]
    mon = home.monitors.add_monitor(kind="calendar", name="Agenda", interval_minutes=60,
                                    config={"meeting_prep_minutes": 15, "urgent_prep_minutes": 15})
    for seq in (1, 2):
        minutes = [6 + i * 10 + (7 if seq == 2 else 0) for i in range(count)]
        if seq == 1 and remote in ("prune", "both"):
            minutes.insert(0, -1440)
        if seq == 2 and remote in ("add", "both"):
            minutes.insert(0, -2880)
        dates = ",".join(f"{now+timedelta(minutes=i):%Y%m%dT%H%M%SZ}" for i in minutes)
        file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Plan\n"
                        f"DTSTART:{now-timedelta(days=5):%Y%m%dT%H%M%SZ}\nRDATE:{dates}\nSEQUENCE:{seq}\n"
                        "DURATION:PT1M\nEND:VEVENT\nEND:VCALENDAR\n")
        if seq == 1:
            home.monitors.run_monitor(mon)
            alert, = home.monitors.unconsumed_signals("primary")
            if legacy:
                data = alert["detail"]
                data["series_slot"] = f"date:{minutes.index(6)}/{len(minutes)}"
                with home.store.tx() as c:
                    c.execute("UPDATE life_signals SET detail=? WHERE id=?", (json.dumps(data), alert["id"]))
        else:
            home.connectors.fetch_calendar_events()
    assert home.step_once()[0]["ok"]
    assert prompt(home).count("Event: Plan") == 1
    assert f"Starts at {now+timedelta(minutes=13):%Y-%m-%d %H:%M}" in prompt(home)
    assert not home.step_once()


@pytest.mark.parametrize("change", ["conflicts_only", "normal", "disable", "replace", "delete"])
@pytest.mark.parametrize("other", ["none", "creator", "normal", "urgent"])
def test_calendar_settings_apply_to_pending_meetings_without_losing_other_work(home, change, other):
    add_calendar(home, ("a", "Travel meeting", 6, 25))
    engine = home.monitors
    original, = engine.list_monitors()
    assert home.get_being()["wake_requested_at"]
    if other == "creator":
        home.handle_creator_input("Please check the map", skip_wake=True)
    if other in ("urgent", "normal"):
        engine.add_monitor(name="Trips", kind="calendar",
                           config={"urgent_prep_minutes": 0 if other == "normal" else 15})
    if change == "disable":
        engine.toggle_monitor(original["id"], False)
    elif change == "delete":
        engine.remove_monitor(original["id"])
    elif change == "replace":
        engine.add_monitor(name="Schedule", kind="system_metric", config={"disk_pct_warn": 101})
    else:
        key = "meeting_prep_minutes" if change == "conflicts_only" else "urgent_prep_minutes"
        engine.add_monitor(name="Schedule", kind="calendar", config={key: 0})
    due = other in ("urgent", "creator")
    covered = change == "normal" or other in ("urgent", "normal")
    assert len(home.step_once()) == int(due)
    if not due:
        assert not home.get_being()["wake_requested_at"]
        assert home.wake_being("primary", "schedule")["ok"]
    assert ("Please check the map" in prompt(home)) == (other == "creator")
    assert prompt(home).count("Event: Travel meeting") == int(covered)
    assert not engine.unconsumed_signals("primary")
    assert not home.step_once()


@pytest.mark.parametrize("newer", ["withdrawn", "normal", "delivered"])
def test_pending_wake_reason_is_visible_before_history_in_activity_and_cli(home, capsys, newer):
    engine = home.monitors
    engine.record_signal(being_id="primary", category="metric_alert", severity="urgent",
                         title="Check storage", summary="Disk")
    for i in range(25):
        engine.record_signal(being_id="primary", category="metric_alert", severity="normal",
                             title=f"Later check {i}", summary="Routine")
    if newer != "normal":
        with home.store.tx() as c:
            c.execute("UPDATE life_signals SET consumed_at=?, episode_id=? WHERE severity='normal'",
                      (datetime.now(timezone.utc).isoformat(), 1 if newer == "delivered" else None))
    assert home.activity_snapshot("primary")["life_signals"][0]["title"] == "Check storage"
    with patch.object(cli, "_world", return_value=home), patch.object(home, "close"):
        assert cli.cmd_monitor(argparse.Namespace(being="primary", action="signals")) == 0
    assert "(pending) Check storage" in capsys.readouterr().out.splitlines()[0]


@pytest.mark.parametrize("command", ["disable", "narrow", "normal", "keep"])
@pytest.mark.parametrize("other", [True, False])
def test_calendar_conflicts_respect_surviving_monitor_windows(home, command, other):
    add_calendar(home, ("a", "Travel meeting", 90, 150), ("b", "Team", 120, 160))
    engine = home.monitors
    original, = engine.list_monitors()
    if other:
        engine.add_monitor(name="Backup", kind="calendar", config={"hours_ahead": 8})
    if command == "disable":
        engine.toggle_monitor(original["id"], False)
    else:
        cfg = {"narrow": {"hours_ahead": 1}, "normal": {"urgent_prep_minutes": 0},
               "keep": {"meeting_prep_minutes": 0}}[command]
        engine.add_monitor(name="Schedule", kind="calendar", config=cfg)
    keep = other or command in ("normal", "keep")
    assert len(home.step_once()) == int(keep)
    if keep:
        assert prompt(home).count("overlaps with") == 1
    assert not home.step_once()


@pytest.mark.parametrize("exit_mode", ["failure", "interrupt", "success"])
@pytest.mark.parametrize("choice", ["disable", "normal"])
def test_calendar_edits_during_live_response_do_not_replay_stale_wake(home, exit_mode, choice):
    add_calendar(home, ("a", "Travel meeting", 6, 25))
    home.config.save()
    original, = home.monitors.list_monitors()

    def model(*args, **kwargs):
        assert "Travel meeting" in kwargs["messages"][0]["text"]
        with closing(World(Config.load(home.config.home))) as w:
            if choice == "disable":
                w.monitors.toggle_monitor(original["id"], False)
            else:
                w.monitors.add_monitor(name="Schedule", kind="calendar", config={"urgent_prep_minutes": 0})
            w.connectors.fetch_calendar_events()
        if exit_mode == "failure":
            raise ProviderError("offline")
        if exit_mode == "interrupt":
            raise KeyboardInterrupt
        return sleep()

    home.router.complete_with_failover.side_effect = model
    if exit_mode == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            home.step_once()
        home.start_daemon()
    else:
        assert home.step_once()[0]["ok"] == (exit_mode == "success")
    home.router.complete_with_failover = Mock(side_effect=sleep)
    assert not home.step_once()
    assert not home.get_being()["wake_requested_at"]
    pending = home.monitors.unconsumed_signals("primary")
    assert [r["severity"] for r in pending] == (["normal"] if choice == "normal" and exit_mode != "success" else [])


@pytest.mark.parametrize("flow", ["heartbeat", "pending"])
@pytest.mark.parametrize("restored", [False, True])
def test_unavailable_calendar_when_reminder_elapsed_gets_a_bounded_retry(home, flow, restored):
    from pathlib import Path
    add_calendar(home, ("a", "Original plan", -3, -1), scan=-6)
    cal = Path(home.config.calendar_ics_paths[0])
    cal.unlink()
    if flow == "pending":
        assert home.wake_being("primary", "pending").get("skipped")
    else:
        assert not home.step_once()
    if restored:
        start = datetime.now(timezone.utc) + timedelta(minutes=6)
        cal.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Updated plan\nSEQUENCE:2\n"
                       f"DTSTART:{start:%Y%m%dT%H%M%SZ}\nDURATION:PT10M\nEND:VEVENT\nEND:VCALENDAR\n")
    assert len(home.step_once()) == int(restored)
    if restored:
        assert "Updated plan" in prompt(home) and "Original plan" not in prompt(home)
    with patch.object(home.connectors, "fetch_calendar_events", wraps=home.connectors.fetch_calendar_events) as scan:
        for i in range(4):
            assert not home.step_once()
        assert scan.call_count == 0


@pytest.mark.parametrize("change", ["disable", "delete", "normal", "conflicts", "keep"])
@pytest.mark.parametrize("reserved", [True, False])
@pytest.mark.parametrize("other", [True, False])
def test_upgrading_pending_queue_honors_saved_calendar_preferences(home, change, reserved, other):
    add_calendar(home, ("a", "Travel meeting", 8, 25))
    home.config.save()
    if reserved:
        home.router.complete_with_failover.side_effect = KeyboardInterrupt
        with pytest.raises(KeyboardInterrupt):
            home.step_once()
    if other:
        home.handle_creator_input("Please check the map", skip_wake=True)
    # A previous build committed monitor changes without reconciling its queue.
    with home.store.tx() as c:
        c.execute("DELETE FROM kv WHERE key='calendar_subscriptions_v1'")
        if change == "disable":
            c.execute("UPDATE monitors SET enabled=0")
        elif change == "delete":
            c.execute("DELETE FROM monitors")
        elif change != "keep":
            field = "meeting_prep_minutes" if change == "conflicts" else "urgent_prep_minutes"
            c.execute("UPDATE monitors SET config=?", (json.dumps({field: 0}),))

    with closing(World(Config.load(home.config.home))) as w:
        w.router.complete_with_failover = Mock(side_effect=sleep)
        w.start_daemon()
        due = change == "keep" or other
        assert len(w.step_once()) == int(due)
        if not due:
            assert not w.get_being()["wake_requested_at"]
            assert w.wake_being("primary", "schedule")["ok"]
        assert ("Travel meeting" in prompt(w)) == (change in ("normal", "keep"))
        if other and reserved and change == "keep":
            # The saved first turn predates the new letter. It must
            # resume unchanged, then leave the letter due immediately.
            assert "Please check the map" not in prompt(w)
            assert w.get_being()["wake_requested_at"]
            assert w.step_once()[0]["ok"]
        if other:
            assert "Please check the map" in prompt(w)
        assert not w.step_once()
        assert not w.monitors.unconsumed_signals("primary")


@pytest.mark.parametrize("interval", [15, 60])
@pytest.mark.parametrize("restored", [False, True])
def test_in_progress_event_is_no_longer_prep_but_recovers_after_incomplete_due_scan(home, interval, restored):
    from pathlib import Path
    add_calendar(home, ("a", "In progress", 5 - interval, 15), scan=-interval - 1)
    home.monitors.add_monitor(kind="calendar", name="Schedule", interval_minutes=interval)
    cal = Path(home.config.calendar_ics_paths[0])
    cal.unlink()
    assert not home.step_once()
    if restored:
        start = datetime.now(timezone.utc) + timedelta(minutes=6)
        cal.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nSUMMARY:Updated plan\nSEQUENCE:2\n"
                       f"DTSTART:{start:%Y%m%dT%H%M%SZ}\nDURATION:PT10M\nEND:VEVENT\nEND:VCALENDAR\n")
    assert len(home.step_once()) == int(restored)
    if restored:
        assert "Updated plan" in prompt(home) and "In progress" not in prompt(home)
    with patch.object(home.connectors, "fetch_calendar_events", wraps=home.connectors.fetch_calendar_events) as scan:
        assert not home.step_once()
        scan.assert_not_called()


@pytest.mark.parametrize("change", ["disable", "delete", "normal"])
@pytest.mark.parametrize("other", ["none", "creator", "schedule", "manual"])
def test_wake_must_still_be_due_after_concurrent_monitor_change_during_recall(home, change, other):
    add_calendar(home, ("a", "Travel meeting", 6, 25))
    home.config.save()
    original, = home.monitors.list_monitors()
    if other == "creator":
        home.handle_creator_input("Please check the map", skip_wake=True)
    if other == "schedule":
        with home.store.tx() as c:
            c.execute("UPDATE beings SET next_wake_at='2001-01-01T00:00:00+00:00'")
    recall = home.memory.recent_memories

    def change_during_recall(*args, **kwargs):
        with closing(World(Config.load(home.config.home))) as w:
            if change == "disable":
                w.monitors.toggle_monitor(original["id"], False)
            elif change == "delete":
                w.monitors.remove_monitor(original["id"])
            else:
                w.monitors.add_monitor(name="Schedule", kind="calendar", config={"urgent_prep_minutes": 0})
        return recall(*args, **kwargs)

    with patch.object(home.memory, "recent_memories", change_during_recall):
        if other == "manual":
            assert home.wake_being("primary", "schedule")["ok"]
        else:
            assert len(home.step_once()) == int(other != "none")
    if other == "none":
        home.router.complete_with_failover.assert_not_called()
        assert home.get_being()["next_wake_at"].startswith("2099")
        assert not home.store.query("SELECT id FROM episodes")
    else:
        assert ("Travel meeting" in prompt(home)) == (change == "normal")
        assert ("Please check the map" in prompt(home)) == (other == "creator")
        expected = "creator" if other == "creator" else "schedule"
        assert f"(trigger: {expected})" in prompt(home)
        assert home.store.query("SELECT trigger FROM episodes") == [{"trigger": expected}]
        model = "openai:main" if expected == "creator" else "openai:bg"
        assert home.router.complete_with_failover.call_args.args[0][0] == model
    assert not home.step_once()


@pytest.mark.parametrize("runs", [True, False])
def test_wait_sleep_says_that_nothing_runs(home, monkeypatch, capsys, runs):
    """Her waking was cut off when he stopped the service, and it waited for its end until the time was over."""
    with home.store.tx() as c:
        c.execute("UPDATE beings SET status='awake'")
    monkeypatch.setattr(cli, "_world", lambda args: home)
    monkeypatch.setattr(home, "close", Mock())
    monkeypatch.setattr(cli.time, "sleep", Mock())
    other = _HomeLock(home.config.home / ".daemon.lock")
    assert not runs or other.acquire()
    assert cli.main(["--home", str(home.config.home), "wait-sleep", "--timeout", "1"]) == 1
    said = capsys.readouterr().err
    assert "Timed out waiting for" in said and said.count("the home does not seem to run") == int(not runs)
    if runs:
        other.release()


@pytest.mark.parametrize("active", ["worker", "sending", "wake", "queued"])
def test_wait_sleep_observes_work_in_other_processes_until_finished(home, active, capsys):
    home.config.save()
    started = threading.Event()
    release = threading.Event()

    def hold(*args, **kwargs):
        started.set()
        assert release.wait(10)
        if active == "worker":
            return Reply(text="Research report"), "openai:bg"
        return {"ok": True, "to": "office@example.org", "subject": "Updated"}

    args = argparse.Namespace(home=home.config.home, timeout=0)
    with ThreadPoolExecutor(1) as pool:
        if active == "worker":
            home.router.complete_with_failover.side_effect = hold
            job = pool.submit(home.subagents.start, being_id="primary", goal="Review notes",
                              run_async=False, notify_when_done=False)
        elif active == "sending":
            item = home.approvals.create(being_id="primary", action_type="send_email", summary="Plan",
                                         payload={"to": "office@example.org", "subject": "Updated", "body": "Plan"})
            home.email_channel.send_approved_email = hold
            job = pool.submit(home.approvals.decide, item["id"], approve=True)
        else:
            if active == "queued":
                with home.store.tx() as c:
                    c.execute("INSERT INTO background_tasks (being_id, goal, status, started_at) "
                              "VALUES ('primary','Check','queued','2026-01-01T00:00:00+00:00')")
                lock = home.task_lock(1)
            else:
                lock = home._lock_for("primary")
            assert lock.acquire()
            started.set()
        try:
            assert started.wait(5)
            assert cli.cmd_wait_sleep(args) == 1
            assert "Timed out" in capsys.readouterr().err
        finally:
            release.set()
            if active in ("queued", "wake"):
                lock.release()
            else:
                assert job.result()["ok"]
    assert cli.cmd_wait_sleep(args) == 0


@pytest.mark.parametrize("notify", [True, False])
def test_wait_sleep_blocks_during_cancelled_provider_cleanup(home, notify):
    home.config.save()
    started, release = threading.Event(), threading.Event()

    def hold(*args, **kwargs):
        started.set()
        assert release.wait(10)
        return Reply(text="Partial report"), "openai:bg"

    home.router.complete_with_failover.side_effect = hold
    args = argparse.Namespace(home=home.config.home, timeout=0)
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(home.subagents.start, being_id="primary", goal="Review notes",
                          run_async=False, notify_when_done=notify)
        try:
            assert started.wait(5)
            assert home.subagents.cancel(1)["ok"]
            assert home.subagents.get_task(1)["status"] == "cancelled" and not job.done()
            assert cli.cmd_wait_sleep(args) == 1
        finally:
            release.set()
        job.result()
    assert cli.cmd_wait_sleep(args) == 0


@pytest.mark.parametrize("automatic", [False, True])
def test_wait_sleep_blocks_during_training_even_after_pause(home, automatic):
    home.config.lora_base_model = "fake"
    home.config.lora_auto_monthly = automatic
    home.config.save()
    started, release = threading.Event(), threading.Event()

    def train(*args, **kwargs):
        started.set()
        assert release.wait(10)
        return {"ok": True}

    args = argparse.Namespace(home=home.config.home, timeout=0)
    with patch("anima.core.world.run_lora_training", side_effect=train) as call, ThreadPoolExecutor(1) as pool:
        job = pool.submit(home.step_once if automatic else home.train_lora)
        try:
            assert started.wait(5)
            home.set_paused(True)
            assert cli.cmd_wait_sleep(args) == 1
            assert not home.store.kv_get("last_auto_lora_month")
            with closing(World(Config.load(home.config.home))) as w:
                assert not w.train_lora()["ok"]
        finally:
            release.set()
        job.result()
        assert cli.cmd_wait_sleep(args) == 0
        home.set_paused(False)
        home.step_once()
        assert call.call_count == 1
        assert bool(home.store.kv_get("last_auto_lora_month")) == automatic


def test_monthly_training_interrupted_before_result_can_resume(home):
    home.config.lora_base_model = "fake"
    home.config.lora_auto_monthly = True
    home.config.save()
    with patch("anima.core.world.run_lora_training", side_effect=KeyboardInterrupt), pytest.raises(KeyboardInterrupt):
        home.step_once()
    assert not home.store.kv_get("last_auto_lora_month")
    with closing(World(Config.load(home.config.home))) as w, patch(
        "anima.core.world.run_lora_training", return_value={"ok": True}
    ) as call:
        w.step_once()
        w.step_once()
        assert call.call_count == 1
        assert w.store.kv_get("last_auto_lora_month")


@pytest.mark.parametrize("error", ["exception", "result"])
def test_failed_monthly_training_does_not_loop_on_every_tick(home, error):
    home.config.lora_base_model = "fake"
    home.config.lora_auto_monthly = True
    home.config.save()
    with patch("anima.core.world.run_lora_training", return_value={"ok": False, "error": "Too few samples"},
               side_effect=OSError("Training unavailable") if error == "exception" else None) as train:
        for i in range(3):
            assert not home.step_once()
        assert train.call_count == 1
        assert not home.work_in_progress()


@pytest.mark.parametrize("stage", ["recent_memories", "associate"])
@pytest.mark.parametrize("arrival", ["letter", "urgent", "briefing"])
def test_wake_route_and_saved_prompt_follow_arrivals_before_first_turn(home, stage, arrival):
    home.config.save()
    with home.store.tx() as c:
        c.execute("UPDATE beings SET next_wake_at='2001-01-01T00:00:00+00:00'")
    recall = getattr(home.memory, stage)
    sent = False

    def arriving(*args, **kwargs):
        nonlocal sent
        if not sent:
            sent = True
            with closing(World(Config.load(home.config.home))) as w:
                if arrival == "letter":
                    w.handle_creator_input("Please check the map", skip_wake=True)
                elif arrival == "urgent":
                    w.monitors.record_signal(being_id="primary", category="metric_alert", severity="urgent",
                                             title="Check storage", summary="Storage full")
                else:
                    w.proactive.trigger_briefing(manual=True)
        return recall(*args, **kwargs)

    with patch.object(home.memory, stage, arriving):
        assert home.step_once()[0]["ok"]
    trigger, marker = {"letter": ("creator", "Please check the map"), "urgent": ("urgent_signal", "Storage full"),
                       "briefing": ("briefing", "Morning Briefing Context")}[arrival]
    assert home.store.query("SELECT trigger FROM episodes") == [{"trigger": trigger}]
    assert f"(trigger: {trigger})" in prompt(home) and marker in prompt(home)
    assert home.router.complete_with_failover.call_args.args[0][0] == "openai:main"
    assert not home.step_once()
    assert home.router.complete_with_failover.call_count == 1


def test_an_album_that_begins_while_her_prompt_is_written_is_read_as_a_whole(home):
    """She answered the first photo, and then the others in a waking of their own."""
    with home.store.tx() as c:
        c.execute("UPDATE beings SET next_wake_at='2001-01-01T00:00:00+00:00'")
    recall = home.memory.associate

    def arriving(*args, **kwargs):
        home.memory.associate = recall
        home.expect_letters(30.0)
        home.handle_creator_input("The first photo", skip_wake=True)
        return recall(*args, **kwargs)

    home.memory.associate = arriving
    assert not home.step_once()
    home.router.complete_with_failover.assert_not_called()
    home.handle_creator_input("The second photo", skip_wake=True)
    home.expect_letters(0.0)
    assert home.step_once()[0]["ok"]
    assert "The first photo" in prompt(home) and "The second photo" in prompt(home)
    assert home.router.complete_with_failover.call_count == 1


def test_wait_sleep_observes_training_child_after_parent_exits(home):
    import os
    from pathlib import Path
    import subprocess
    import sys
    import time
    if os.name != "posix":
        pytest.skip("mlx-lm on Apple Silicon uses POSIX file descriptors")
    folder = home.config.home
    home.config.lora_base_model = "offline"
    home.config.lora_auto_monthly = True
    home.config.save()
    # Exercise the actual process boundary with a small local stand-in for
    # the trainer. Let the child outlive only its temporary test parent.
    trainer = folder / "offline_trainer.py"
    trainer.write_text("""
import time
from pathlib import Path
Path('ready').touch()
for _ in range(1500):
    if Path('release').exists():
        break
    time.sleep(.01)
Path('finished').touch()
""")
    parent = """
import sys, subprocess
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,sys.argv[1])
from anima.core.world import World
from anima.config import Config
Config._lookup_env_or_dotenv=lambda *a:''
w=World(Config.load(Path.cwd()))
launch=subprocess.run
def stub(command, **kwargs):
    assert command[1:4] == ['-m','mlx_lm','lora']
    return launch([sys.executable,'offline_trainer.py'],**kwargs)
with patch('anima.memory.lora.export_lora_dataset',return_value={'total_samples':8,'batch_size':1,'output_dir':'.'}), \
     patch('subprocess.run',side_effect=stub):
    w.step_once()
"""
    args = argparse.Namespace(home=folder, timeout=0)
    process = subprocess.Popen([sys.executable, "-c", parent, str(Path(cli.__file__).resolve().parents[1])],
                               cwd=folder)
    try:
        for _ in range(800):
            if (folder / "ready").exists() or process.poll() is not None:
                break
            time.sleep(.01)
        assert (folder / "ready").exists()
        process.terminate()
        process.wait(timeout=5)
        assert cli.cmd_wait_sleep(args) == 1
        with patch("anima.core.world.run_lora_training") as call:
            assert not home.train_lora()["ok"]
            home.step_once()
            call.assert_not_called()
        assert not home.store.kv_get("last_auto_lora_month")
    finally:
        (folder / "release").touch()
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)
    for _ in range(500):
        if (folder / "finished").exists() and not home.work_in_progress():
            break
        time.sleep(.01)
    assert (folder / "finished").exists() and cli.cmd_wait_sleep(args) == 0
    with patch("anima.core.world.run_lora_training", return_value={"ok": True}) as train:
        home.step_once()
        home.step_once()
        assert train.call_count == 1


@pytest.mark.parametrize("interrupt", [False, True])
def test_month_marker_and_completed_training_commit_together(home, interrupt):
    from types import SimpleNamespace
    home.config.lora_base_model = "offline"
    home.config.lora_auto_monthly = True
    home.config.save()
    original = home.store.kv_set

    def write(key, value):
        if key == "last_auto_lora_month" and interrupt:
            raise KeyboardInterrupt
        return original(key, value)

    with patch("anima.memory.lora.export_lora_dataset", return_value={"total_samples": 8, "batch_size": 1, "output_dir": "."}), \
         patch("subprocess.run", return_value=SimpleNamespace(returncode=0)) as run:
        with patch.object(home.store, "kv_set", write):
            if interrupt:
                with pytest.raises(KeyboardInterrupt):
                    home.step_once()
            else:
                home.step_once()
        with closing(World(Config.load(home.config.home))) as w:
            assert bool(w.store.kv_get("lora_last_run:primary")) == bool(w.store.kv_get("last_auto_lora_month"))
            assert len(w.store.query("SELECT id FROM events WHERE kind='lora_trained'")) == int(not interrupt)
            w.step_once()
            w.step_once()
            assert run.call_count == 1 + int(interrupt)
            assert len(w.store.query("SELECT id FROM events WHERE kind='lora_trained'")) == 1
            assert w.store.kv_get("lora_last_run:primary")["ok"]
            assert w.store.kv_get("last_auto_lora_month")


def test_proposed_name_is_checked_as_it_will_be_saved(home):
    from anima.core.being import update_being_identity

    update_being_identity(home.store, "primary", section="name", value="Jane Doe")
    ctx = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config)
    result = execute_tool(ctx, "create_being", {"proposed_name": "jane    DOE"})
    assert "already" in result
    assert len(home.list_beings()) == 1
    assert home.get_being("Jane Doe")["id"] == "primary"


def test_concurrent_name_changes_have_one_winner(home, monkeypatch):
    from anima.core.being import update_being_identity

    home.config.save()
    other = companion(home)
    together = threading.Barrier(2)

    def rename(bid):
        with closing(World(Config.load(home.config.home))) as w:
            read = w.store.query

            def check(*args, **kwargs):
                rows = read(*args, **kwargs)
                # Reproduce a race only if the validation runs outside the write transaction.
                if "SELECT id, name FROM beings" in args[0] and not w.store.conn.in_transaction:
                    together.wait(5)
                return rows

            monkeypatch.setattr(w.store, "query", check)
            try:
                update_being_identity(w.store, bid, section="name", value="Jackie")
            except ValueError as exc:
                assert "already" in str(exc)
                return False
            return True

    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(rename, ["primary", other])) == 1
    assert home.get_being("Jackie")["id"] in {"primary", other}


@pytest.mark.parametrize("status", ["queued", "running"])
def test_retry_of_abandoned_task_runs_new_worker(home, status):
    with home.store.tx() as c:
        c.execute("INSERT INTO background_tasks (being_id, goal, mode, status, started_at) "
                  "VALUES ('primary','Review notes','research',?,'2026-01-01T00:00:00+00:00')", (status,))
    home.router.complete_with_failover.side_effect = lambda *a, **k: (Reply(text="Research report"), "openai:bg")
    result = home.subagents.start(being_id="primary", goal="Review notes", run_async=False)
    assert result["ok"] and result["id"] != 1
    assert home.subagents.get_task(1)["status"] == "interrupted"
    assert home.subagents.get_task(result["id"])["status"] == "done"
    home.subagents.deliver_pending_notices()
    assert len(home.store.query("SELECT id FROM life_signals WHERE category='subagent_interrupted'")) == 1
    home.router.complete_with_failover.assert_called_once()


@pytest.mark.parametrize("kind", ["briefing", "image", "pause"])
def test_web_retry_does_not_repeat_an_action_or_write_another_image(home, kind):
    import base64

    home.set_paused(True)
    body = {"sent_id": "request-1", "text": "/" + kind}
    if kind == "image":
        body.update(text="Look", images=[{"data_b64": base64.b64encode(b"\x89PNG\r\n\x1a\nabc").decode()}])
    assert post_json(home, "/api/message", body)[0] == 200
    if kind == "pause":
        home.set_paused(False)
    status, reply = post_json(home, "/api/message", body)
    assert status == 200 and reply.get("duplicate")
    if kind == "pause":
        assert not home.is_paused()
    if kind == "image":
        assert len(list((home.config.home / "media").iterdir())) == 1
        assert len(home.conversation("primary")) == 1
    if kind == "briefing":
        assert len(home.store.query("SELECT id FROM life_signals WHERE category='briefing'")) == 1
        assert post_json(home, "/api/message", dict(body, sent_id="request-2"))[0] == 200
        assert len(home.store.query("SELECT id FROM life_signals WHERE category='briefing'")) == 2


@pytest.mark.parametrize("fail", [False, True])
def test_a_cli_wake_can_subscribe_to_an_existing_background_report(home, fail):
    home.config.save()
    started, release = threading.Event(), threading.Event()

    def hold(*a, **k):
        started.set()
        assert release.wait(10)
        if fail:
            raise ProviderError("No service")
        return Reply(text="Research report"), "openai:bg"

    home.router.complete_with_failover.side_effect = hold
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(home.subagents.start, being_id="primary", goal="Review notes", run_async=False)
        try:
            assert started.wait(5)
            with closing(World(Config.load(home.config.home))) as w:
                ctx = ToolContext(w.store, w.memory, "primary", None, w.config.rooms_dir, w.config, subagents=w.subagents)
                result = json.loads(execute_tool(ctx, "background_task", {"action": "start", "goal": "Review notes", "notify_when_done": True}))
                assert result["status"] == "running" and "wakes you" in result["note"]
        finally:
            release.set()
        assert task.result()["ok"] is not fail
    assert home.get_being()["wake_requested_at"] and home.router.complete_with_failover.call_count == 1


def test_safe_retry_of_a_web_command_that_could_not_be_saved(home):
    home.config.save()
    body = {"text": "/voice always", "sent_id": "request-voice"}
    with patch.object(home.config, "mutate", return_value={"ok": False, "error": "disk full"}):
        assert post_json(home, "/api/message", body)[0] == 400
    assert Config.load(home.config.home).tts_voice_mode != "always"
    assert post_json(home, "/api/message", body)[0] == 200
    assert Config.load(home.config.home).tts_voice_mode == "always"
    assert post_json(home, "/api/message", body)[1]["duplicate"]


def test_a_repeat_cannot_turn_an_unconfirmed_delivery_into_success(home):
    item = home.approvals.create(being_id="primary", action_type="send_email", summary="Mail",
                                 payload={"to": "test@example.org", "subject": "Yes", "body": "Hello"})
    home.email_channel.send_approved_email = Mock(side_effect=TimeoutError)
    body = {"text": f"/approve {item['id']}", "sent_id": "mail-approval"}
    for _ in range(2):
        status, reply = post_json(home, "/api/message", body)
        assert status == 400 and not reply["ok"] and "delivery" in reply["reply"].lower()
    home.email_channel.send_approved_email.assert_called_once()


@pytest.mark.parametrize("action", ["calendar_today", "calendar_conflicts", "calendar_upcoming", "meeting_prep"])
@pytest.mark.parametrize("source", ["missing", "unset", "empty"])
def test_a_calendar_fallback_needs_a_verified_lookup(home, action, source):
    calendar = home.config.home / "events.ics"
    if source == "empty":
        calendar.write_text("BEGIN:VCALENDAR\nVERSION:2.0\nEND:VCALENDAR\n")
    home.config.calendar_ics_paths = [] if source == "unset" else [str(calendar)]
    home.config.connectors_enabled = True
    home.config.save()
    home.router.complete_with_failover.side_effect = [
        tool("connectors", action=action), (Reply(text="No meetings today.", without_tools=True), "ollama:small")]
    result = home.subagents.start(being_id="primary", goal="What is on my calendar?", run_async=False)
    assert result["ok"] == (source == "empty")
    if source != "empty":
        assert "Nothing was looked up" in result["result_summary"]


@pytest.mark.parametrize("source", ["missing", "timeout", "mixed", "empty"])
def test_a_feed_fallback_needs_at_least_one_successful_fetch(home, monkeypatch, source):
    def fetch(url, **kwargs):
        if "offline" in url and offline:
            return {"ok": False, "error": "Feed error: timed out"}
        return {"ok": True, "title": "Museum", "items": []}

    offline = False
    monkeypatch.setattr("anima.tools.feeds.fetch_feed", fetch)
    home.config.web_enabled = True
    home.config.save()
    if source == "mixed":
        for name in ("offline", "museum"):
            assert home.feeds.subscribe("primary", f"https://{name}.example/feed")["ok"]
    offline = True
    url = {"timeout": "https://offline.example/feed", "empty": "https://museum.example/feed"}.get(source, "")
    home.router.complete_with_failover.side_effect = [
        tool("feeds", action="read", url=url), (Reply(text="No new announcements.", without_tools=True), "ollama:small")]
    result = home.subagents.start(being_id="primary", goal="Check the feeds for new announcements", run_async=False)
    assert result["ok"] == (source in ("empty", "mixed"))
    if not result["ok"]:
        assert "Nothing was looked up" in result["result_summary"]


@pytest.mark.parametrize("inspect", [{"action": "read", "output_id": 1, "offset": 5000},
                                    {"action": "search", "output_id": 1, "query": "unavailable"},
                                    {"action": "search", "query": "unavailable"}, {"action": "list"}])
def test_reading_back_an_offloaded_error_is_not_evidence(home, monkeypatch, inspect):
    home.config.web_enabled = True
    home.config.save()
    error = {"ok": False, "error": "Service unavailable. " * 1200}
    monkeypatch.setattr("anima.tools.registry.web_search", lambda *a, **kw: error)
    home.router.complete_with_failover.side_effect = [
        tool("web_search", query="Museum"), tool("inspect_output", **inspect),
        (Reply(text="It is open on Sunday.", without_tools=True), "ollama:small")]
    result = home.subagents.start(being_id="primary", goal="Check the opening hours", run_async=False)
    assert home.store.query_one("SELECT id FROM tool_outputs")
    assert not result["ok"] and "Nothing was looked up" in result["result_summary"]


@pytest.mark.parametrize("wrapped", [True, False])
@pytest.mark.parametrize("mixed", [True, False])
def test_pre_upgrade_feeds_need_at_least_one_successful_source(home, wrapped, mixed):
    from anima.tools.connectors import wrap_untrusted_external
    from anima.tools.output_buffer import OutputBuffer

    text = "## Station — error: Feed error: " + "offline " * 1200
    if mixed:
        text += "\n\n## Museum (https://museum.example/feed)\n- **Weekend opening hours**"
    if wrapped:
        text = wrap_untrusted_external("feeds:read", text)
    OutputBuffer(home.store).maybe_offload(being_id="primary", episode_id=None, tool_name="feeds",
                                           label="read", content=text)
    home.router.complete_with_failover.side_effect = [
        tool("inspect_output", action="read", output_id=1, offset=4200, limit=6000),
        (Reply(text="It is open on Sunday.", without_tools=True), "ollama:small")]
    result = home.subagents.start(being_id="primary", goal="Check the opening hours", run_async=False)
    assert result["ok"] == mixed


@pytest.mark.parametrize("source", ["log", "feeds", "missing letter", "missing pdf", "invalid image", "missing image"])
@pytest.mark.parametrize("order", ["first", "last", "restart"])
def test_sleep_uses_the_actual_outcome_of_a_read(home, source, order):
    from anima.core.being import BeingRoom

    home.config.web_enabled = True
    home.config.save()
    BeingRoom(home.config.rooms_dir, "primary").write_file("worker.log", "Error: missing file")
    read = (tool("room_file", action="read", path="worker.log") if source == "log"
            else tool("feeds", action="read", url="https://station.example/news"))
    if source == "missing letter":
        read = tool("recall", query="message #439")
    elif source in ("missing pdf", "invalid image"):
        read = tool("room_file", action="view_page", path="missing.pdf" if source == "missing pdf" else "worker.log")
    elif source == "missing image":
        read = tool("view_message_image", message_id=439)
    both = [*read[0].tool_calls, *tool("sleep", summary="Original")[0].tool_calls]
    home.router.complete_with_failover.side_effect = [
        (Reply(tool_calls=both[::-1] if order == "first" else both), "openai:main"),
        tool("sleep", summary="Checked")]
    real = home.publish

    def stop(name, payload):
        if name == "tool_used" and payload["tool"] != "sleep":
            raise KeyboardInterrupt
        real(name, payload)

    with patch("anima.tools.feeds.fetch_feed", return_value={"ok": False, "error": "Feed error: offline"}):
        if order == "restart":
            with patch.object(home, "publish", side_effect=stop), pytest.raises(KeyboardInterrupt):
                home.wake_being("primary", "manual")
        assert home.wake_being("primary", "manual")["ok"]
    assert home.store.query_one("SELECT summary FROM episodes")["summary"] == ("Original" if source == "log" else "Checked")


@pytest.mark.parametrize("lookup", ["web_search", "read_page"])
@pytest.mark.parametrize("sleep_first", [False, True])
def test_the_resident_sees_a_web_error_before_sleeping(home, monkeypatch, lookup, sleep_first):
    home.config.web_enabled = True
    home.config.save()
    error = {"ok": False, "error": "Service unavailable. " * 1200}
    monkeypatch.setattr("anima.tools.registry.web_search", lambda *a, **kw: error)
    monkeypatch.setattr("anima.tools.registry.read_webpage", lambda *a, **kw: error)
    args = {"web_search": {"query": "Museum"}, "read_page": {"url": "https://museum.example/"}}[lookup]
    both = [*tool(lookup, **args)[0].tool_calls, *tool("sleep", summary="Looked it up")[0].tool_calls]
    home.router.complete_with_failover.side_effect = [(Reply(tool_calls=both[::-1] if sleep_first else both), "openai:main"),
                                                     tool("sleep", summary="No connection")]
    assert home.wake_being("primary", "manual")["ok"]
    assert home.store.query_one("SELECT summary FROM episodes")["summary"] == "No connection"


@pytest.mark.parametrize("source", ["mcp", "browser", "run_shell"])
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("ok", [False, True])
def test_inspecting_a_long_diagnostic_preserves_its_outcome(home, source, legacy, ok):
    from anima.tools.connectors import wrap_untrusted_external

    home.config.connectors_enabled = home.config.web_enabled = home.config.server_mode = True
    home.config.save()
    ctx = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config, browser=Mock(), mcp=Mock())
    text = "Service unavailable. " * 600
    ctx.browser.execute.return_value = {"ok": ok, "error": text, "summary": text}
    ctx.mcp.call_tool.return_value = wrap_untrusted_external("mcp:office:hours", ("" if ok else "[MCP tool reported error]\n") + text)
    shell = {"ok": ok, "returncode": 0 if ok else 1, "stderr": text}
    args = {"mcp": {"action": "call", "server": "office", "tool": "hours"},
            "browser": {"action": "snapshot"}, "run_shell": {"command": "status"}}[source]
    with patch("anima.tools.registry.run_shell_command", return_value=shell):
        execute_tool(ctx, source, args)
    if legacy:
        with home.store.tx() as c:
            c.execute("UPDATE tool_outputs SET lookup_verified=NULL")
    for args in ({"action": "read", "output_id": 1, "offset": 5000}, {"action": "search", "query": "unavailable"}):
        said = execute_tool(ctx, "inspect_output", args)
        assert "unavailable" in said
        assert ctx.lookup_verified == ok


@pytest.mark.parametrize("verified", [True, False, None])
@pytest.mark.parametrize("action", ["read", "search"])
def test_a_background_task_can_use_a_real_cached_result_but_not_its_failure(home, verified, action):
    from anima.tools.output_buffer import OutputBuffer
    from anima.tools.web import wrap_untrusted_web

    text = "Museum hours " * 800
    if not verified:
        text = f"Search error: {text}"
    OutputBuffer(home.store).maybe_offload(being_id="primary", episode_id=None, tool_name="web_search",
                                           label="Museum", content=wrap_untrusted_web("web_search", text),
                                           lookup_verified=verified)
    home.router.complete_with_failover.side_effect = [
        tool("inspect_output", action=action, output_id=1, query="Museum", offset=5000),
        (Reply(text="It is open on Sunday.", without_tools=True), "ollama:small")]
    result = home.subagents.start(being_id="primary", goal="Check the opening hours", run_async=False)
    assert result["ok"] == bool(verified)


@pytest.mark.parametrize("lookup", ["read_note", "web_search", "read_page", "skill", "inspect_output", "recall"])
def test_a_failed_lookup_cannot_support_a_fallback_report(home, monkeypatch, lookup):
    home.config.web_enabled = True
    home.config.save()
    error = {"ok": False, "error": "Service unavailable. " * 1200}
    monkeypatch.setattr("anima.tools.registry.web_search", lambda *a, **kw: error)
    monkeypatch.setattr("anima.tools.registry.read_webpage", lambda *a, **kw: error)
    args = {"read_note": {"title": "Missing museum hours"}, "web_search": {"query": "Museum"},
            "read_page": {"url": "https://museum.example/"},
            "skill": {"action": "search", "query": "Museum"},
            "inspect_output": {"action": "search", "query": "Museum"},
            "recall": {"query": "message #439"}}[lookup]
    home.router.complete_with_failover.side_effect = [
        tool(lookup, **args), (Reply(text="It is open on Sunday.", without_tools=True), "ollama:small")]
    result = home.subagents.start(being_id="primary", goal="Check the opening hours", run_async=False)
    assert not result["ok"] and "Nothing was looked up" in result["result_summary"]


@pytest.mark.parametrize("steps", [1, 2, 3, 25])
def test_a_report_cannot_be_verified_by_a_missing_letter(home, steps):
    home.config.subagent_wrapup_steps = 0
    home.config.save()
    home.router.complete_with_failover.side_effect = [
        *([tool("recall", query="message #439")] if steps >= 2 else []),
        (Reply(text="The train leaves at 10."), "ollama:small")]
    result = home.subagents.start(being_id="primary", goal="Check the train time", max_steps=steps, run_async=False)
    assert bool(home.router.complete_with_failover.call_args.kwargs["tools"]) == (steps > 2)
    assert not result["ok"] and "Nothing was looked up" in result["result_summary"]


@pytest.mark.parametrize("lookup, args, report", [
    ("read_note", {"title": "Marta"}, "There is no such note."),
    ("read_page", {"url": "https://museum.example/"}, "The site cannot be reached."), ("web_search", {"query": "Museum"}, "Nobody writes about it."),
    ("connectors", {"action": "calendar_today"}, "No calendar is connected."), ("inspect_output", {"action": "read", "output_id": 1}, "Two of the tests fail."),
])
def test_she_can_read_what_a_helper_says_after_a_search_in_vain(home, monkeypatch, lookup, args, report):
    """That nothing is there was the whole answer. She only heard that the task had failed, and that there was no report."""
    from anima.tools.output_buffer import OutputBuffer

    home.config.web_enabled = home.config.connectors_enabled = True
    home.config.save()
    for name in ("web_search", "read_webpage"):
        monkeypatch.setattr(f"anima.tools.registry.{name}", lambda *a, **kw: {"ok": False, "error": "HTTP 503"})
    OutputBuffer(home.store).maybe_offload(being_id="primary", episode_id=None, tool_name="run_shell", label="pytest",
                                           content="exit=1 (cwd: /room)\nSTDOUT:\n" + "FAILED tests/test_a.py\n" * 400, lookup_verified=False)
    home.router.complete_with_failover.side_effect = [tool(lookup, **args), (Reply(text=report), "openai:bg")]
    task = home.subagents.start(being_id="primary", goal="Look it up", run_async=False)
    assert not task["ok"] and task["result_summary"].startswith("Nothing was looked up.") and task["result_summary"].endswith(report)
    ctx = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config, subagents=home.subagents)
    assert report in execute_tool(ctx, "background_task", {"action": "status", "task_id": task["id"]})


@pytest.mark.parametrize("mode, verified", [("check", False), ("check", True), ("research", False)])
def test_an_explicit_check_needs_a_lookup_even_when_the_model_answers_immediately(home, mode, verified):
    report = "The change was announced in March."
    turns = [tool("recall", query="birthday")] if verified else []
    home.router.complete_with_failover.side_effect = [*turns, (Reply(text=report), "openai:bg")]
    task = home.subagents.start(being_id="primary", mode=mode, goal="Check the notes", run_async=False)
    assert task["ok"] is (verified or mode == "research")
    assert report in task["result_summary"]
    if not task["ok"]:
        assert "without a source" in task["result_summary"]


@pytest.mark.parametrize("lookup, query, ok", [
    ("recall", "birthday", True), ("web_search", "museum", True), ("recall", "C", False), ("web_search", "offline", False)])
def test_a_report_can_say_that_a_search_has_found_nothing(home, monkeypatch, lookup, query, ok):
    """The task had failed because `nothing was looked up`, and she was not told that there is nothing."""
    home.config.web_enabled = True
    home.config.save()
    def search(q, **kwargs):
        if q == "offline":
            raise RuntimeError("Service unavailable")
        return []

    monkeypatch.setattr("anima.tools.web._search_bing", search)
    monkeypatch.setattr("anima.tools.web._search_duckduckgo", search)
    home.router.complete_with_failover.side_effect = [tool(lookup, query=query), (Reply(text="There is nothing about it."), "openai:bg")]
    result = home.subagents.start(being_id="primary", goal="Look it up", run_async=False)
    assert result["ok"] == ok and "There is nothing about it." in result["result_summary"] and ("without a source" in result["result_summary"]) != ok


@pytest.mark.parametrize("reason", ["unreadable", "refused"])
def test_a_retried_web_dream_cannot_retire_a_second_batch_of_wakings(home, reason):
    with home.store.tx() as c:
        c.executemany("INSERT INTO episodes(being_id,trigger,status,started_at,ended_at,model,system_prompt,summary) VALUES "
                      "('primary','schedule','done','2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00','m','s',?)",
                      [(f"Talk {n}",) for n in range(25)])
    home.store.kv_set("dream_failed:primary", 1)
    failure = ProviderError("content policy", status=400) if reason == "refused" else (Reply(text="unreadable"), "openai:bg")
    home.router.complete_with_failover = Mock(side_effect=[failure, failure])
    body = {"text": "/dream", "sent_id": "dream-2"}
    post_json(home, "/api/message", body)
    assert len(home.store.query("SELECT id FROM episodes WHERE consolidated=1")) == 3
    again = post_json(home, "/api/message", body)[1]
    assert len(home.store.query("SELECT id FROM episodes WHERE consolidated=1")) == 3
    assert again["duplicate"] and home.router.complete_with_failover.call_count == 1


@pytest.mark.parametrize("fail", ["episode", "profile", "transaction"])
def test_a_failed_web_dream_is_retryable_until_the_memory_commits(home, fail):
    with home.store.tx() as c:
        c.execute("INSERT INTO episodes(being_id,trigger,status,started_at,ended_at,model,system_prompt,summary) VALUES "
                  "('primary','schedule','done','2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00','m','s','Talk')")
        table = "episodes WHEN NEW.trigger='dream'" if fail == "episode" else "creator_habits"
        action = "ROLLBACK" if fail == "transaction" else "ABORT"
        c.execute(f"CREATE TRIGGER stop_dream BEFORE INSERT ON {table} "
                  f"BEGIN SELECT RAISE({action}, 'disk full'); END")
    home.router.complete_with_failover = Mock(return_value=(Reply(text='{"insights":["Calm"], "creator_profile":{"preferences":["Tea"]}}'), "openai:bg"))
    body = {"text": "/dream", "sent_id": "dream-1"}
    with pytest.raises(sqlite3.IntegrityError, match="disk full"):
        home.handle_creator_input("/dream", channel="web", seen_keys=("web_sent:dream-1",))
    assert not home.habits.get_snapshot("primary")["profile"]
    assert home.store.query("SELECT consolidated FROM episodes") == [{"consolidated": 0}]
    assert not home.store.kv_get("web_sent:dream-1")
    with home.store.tx() as c:
        c.execute("DROP TRIGGER stop_dream")
    assert post_json(home, "/api/message", body)[1]["dream"]["consolidated"] == 1
    assert post_json(home, "/api/message", body)[1]["duplicate"]
    assert home.habits.get_snapshot("primary")["profile"]["preferences"] == ["Tea"]
    assert home.router.complete_with_failover.call_count == 2


def test_a_lost_web_voice_commit_cannot_undo_a_later_choice(home):
    home.config.save()
    real = home.config.mutate

    def stop_after_save(fn):
        assert real(fn)["ok"]
        raise sqlite3.OperationalError("lost commit")

    with patch.object(home.config, "mutate", side_effect=stop_after_save):
        with pytest.raises(sqlite3.OperationalError):
            home.handle_creator_input("/voice off", channel="web", seen_keys=("web_sent:lost-voice",))
    with closing(World(Config.load(home.config.home))) as again:
        assert again.config.tts_voice_mode == "off"
        assert post_json(again, "/api/message", {"text": "/voice always", "sent_id": "another-device"})[0] == 200
        assert post_json(again, "/api/message", {"text": "/voice off", "sent_id": "lost-voice"})[1]["duplicate"]
        assert Config.load(home.config.home).tts_voice_mode == "always"


def test_pre_upgrade_web_receipt_survives_daily_cleanup(home):
    home.config.save()
    with home.store.tx() as c:
        c.execute("DROP INDEX idx_messages_web_sent")
        c.execute("ALTER TABLE messages DROP COLUMN web_sent_id")
        home.store.kv_set("web_sent:prior", True)
        c.execute("UPDATE kv SET updated_at='2020-01-01T00:00:00+00:00' WHERE key='web_sent:prior'")
    with closing(World(Config.load(home.config.home))) as again:
        again.step_once(wake=False)
        assert post_json(again, "/api/message", {"text": "Again", "sent_id": "prior"})[1]["duplicate"]
        assert not again.store.query("SELECT id FROM messages WHERE content='Again'")


def test_an_old_web_command_retry_does_not_reverse_a_resume(home):
    home.config.save()
    body = {"text": "/pause", "sent_id": "day-one"}
    assert post_json(home, "/api/message", body)[0] == 200 and home.is_paused()
    home.set_paused(False)
    with home.store.tx() as c:
        c.execute("UPDATE kv SET updated_at='2020-01-01T00:00:00+00:00' WHERE key='web_sent:day-one'")
    home.step_once(wake=False)
    assert post_json(home, "/api/message", body)[1]["duplicate"]
    assert not home.is_paused()


@pytest.mark.parametrize("text", ["Error: file foo missing.", "No matching memories today.", "Unknown format."])
def test_a_successful_room_lookup_keeps_the_contents_of_a_log(home, text):
    from anima.core.being import BeingRoom

    BeingRoom(home.config.rooms_dir, "primary").write_file("worker.log", text)
    home.config.subagent_wrapup_steps = 0
    home.config.save()
    home.router.complete_with_failover.side_effect = [
        tool("room_file", action="read", path="worker.log"), (Reply(text="Found " + text), "openai:bg")]
    result = home.subagents.start(being_id="primary", goal="Read the log", max_steps=2, run_async=False)
    assert result["ok"] and text in result["result_summary"]


def test_research_can_recover_from_a_missed_lookup_before_reporting(home):
    home.router.complete_with_failover.side_effect = [
        tool("read_note", title="Missing"), tool("list_notes"), (Reply(text="Checked the list."), "openai:bg")]
    result = home.subagents.start(being_id="primary", goal="Check the notes", run_async=False)
    assert result["ok"] and "Checked the list" in result["result_summary"]


def test_nested_savepoint_cannot_commit_after_sqlite_aborts_the_transaction(home):
    with pytest.raises(sqlite3.OperationalError, match="already been rolled back"):
        with home.store.tx() as c:
            c.execute("ROLLBACK")
            home.store.kv_set("must_not_commit", True)
    assert not home.store.kv_get("must_not_commit")


def test_an_interrupted_model_upgrade_retries_all_roles(home):
    other = companion(home)
    home.config.background_model, home.config.fallback_model = "openai:shared", "unsloth:backup"
    with home.store.tx() as c:
        c.execute("DELETE FROM kv WHERE key='upgrade:shared_models'")
        c.execute("CREATE TRIGGER stop_upgrade BEFORE UPDATE OF fallback_model ON beings "
                  "BEGIN SELECT RAISE(ABORT, 'disk full'); END")
    with pytest.raises(sqlite3.IntegrityError, match="disk full"):
        home._keep_shared_models()
    with home.store.tx() as c:
        c.execute("DROP TRIGGER stop_upgrade")
    assert not home.store.kv_get("upgrade:shared_models")
    assert home.get_being(other)["background_model"] == ""
    home._keep_shared_models()
    assert home.get_being(other)["background_model"] == "openai:shared"
    assert home.get_being(other)["fallback_model"] == "unsloth:backup"


def test_two_upgraders_bring_the_same_profile_into_one_order(home, monkeypatch):
    home.config.save()
    home.habits.update_dialectical_profile("primary", {"preferences": ["Tea"]})
    with home.store.tx() as c:  # two nights, and the second one has learnt something
        for known in (["Older"], ["Older", "Newer"]):
            c.execute("INSERT INTO episodes(being_id, trigger, status, started_at, model, system_prompt, messages) VALUES ('primary', 'dream', 'done', '2026-12-20T02:00:00+00:00', '', '', ?)",
                      (json.dumps([{"role": "assistant", "text": json.dumps({"creator_profile": {"preferences": known}})}]),))
    with closing(World(Config.load(home.config.home))) as w:
        with home.store.tx() as c:
            c.execute("UPDATE creator_habits SET profile=?", (json.dumps({"preferences": ["Older", "Newer"]}),))
            c.execute("DELETE FROM kv WHERE key='upgrade:habits_by_age'")
        barrier = threading.Barrier(2)

        def upgrade(world):
            read = world.store.kv_get

            def check(key, *args):
                value = read(key, *args)
                if key == "upgrade:habits_by_age" and not value and not world.store.conn.in_transaction:
                    barrier.wait(5)
                return value

            monkeypatch.setattr(world.store, "kv_get", check)
            world._newest_habits_first()

        with ThreadPoolExecutor(2) as pool:
            list(pool.map(upgrade, [home, w]))
    assert home.habits.get_snapshot("primary")["profile"]["preferences"] == ["Newer", "Older"]
