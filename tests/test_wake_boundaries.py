"""Cross-process delivery, upgrade and privacy guarantees for a shared home."""

import argparse
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from unittest.mock import Mock, patch

import pytest

from anima import cli
from anima.channels.telegram import TelegramBridge
from anima.config import Config
from anima.core.being import create_being_record
from anima.core.world import World
from anima.providers.base import ProviderError, Reply, ToolCall
from anima.store import Store
from anima.tools.registry import ToolContext, execute_tool


def tool(name, **args):
    return Reply(tool_calls=[ToolCall(id=name, name=name, arguments=args)]), "openai:main"


def sleep(*args, **kwargs):
    return tool("sleep", summary="Resting", wake_in_hours=11, intention="Finish research later")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "_lookup_env_or_dotenv", lambda *args: "")
    config = Config(home=tmp_path, default_model="openai:main", background_model="openai:bg",
                    user_timezone="UTC", quiet_hours_start=0, quiet_hours_end=0)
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

    home.router.complete_with_failover.side_effect = [tool("list_notes"), ProviderError("offline")]
    with patch.object(cli, "_world", return_value=home), patch.object(home, "close"), patch.object(
            home.proactive, "trigger_briefing", side_effect=enqueue):
        code = cli.cmd_briefing(argparse.Namespace(being="primary", wake=True))
    assert code == 1 and "failed" in capsys.readouterr().out
    assert home.router.complete_with_failover.call_count == 2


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
