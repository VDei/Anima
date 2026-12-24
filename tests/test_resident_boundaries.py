"""Cross-resident routing, wake ownership and external delivery regressions."""

from __future__ import annotations

import json
import smtplib
import threading
import urllib.request
from datetime import datetime, timezone
from unittest.mock import Mock, patch

import pytest

from anima.config import Config
from anima.core.being import create_being_record
from anima.core.world import World
from anima.providers.base import Reply, ToolCall
from anima.tools.registry import ToolContext, execute_tool
from anima.web.server import create_server


def rest():
    return Reply(tool_calls=[ToolCall(id="s", name="sleep", arguments={"summary": "Finished."})])


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "_lookup_env_or_dotenv", lambda *a: "")
    world = World(Config(home=tmp_path, default_model="openai:mica", server_mode=False))
    try:
        world.ensure_initialized(primary_name="Mica")
        create_being_record(world.store, name="Nora", kind="companion", parent_id="primary", model="openai:nora")
        with world.store.tx() as db:
            db.execute("UPDATE beings SET state=?, next_wake_at='2099-12-31T23:59:00+00:00'",
                       (json.dumps({"birth_done": True}),))
        world.router.complete_with_failover = Mock(return_value=(rest(), "openai:mica"))
        yield world
    finally:
        world.close()


def outgoing(home):
    return [r["content"] for r in home.store.query("SELECT content FROM messages WHERE recipient_type='creator'")]


@pytest.mark.parametrize("final", ["", "Private journal entry", "A different private thought"])
def test_peer_thought_never_becomes_a_creator_letter(home, final):
    home.federation.receive_inbox({"text": "Peer letter", "expect_reply": True}, wake_async=False)
    answers = iter(["Private journal entry", "", final])

    def respond(*args, messages, **kw):
        if len(messages) == 1:
            home.handle_creator_input("Are you there?", skip_wake=True)
        return Reply(text=next(answers)), "openai:mica"

    home.router.complete_with_failover.side_effect = respond
    assert home.step_once()[0]["ok"]
    assert outgoing(home) == []
    journal = home.store.query_one("SELECT messages FROM episodes WHERE trigger='peer'")
    assert "Private journal entry" in journal["messages"]


def test_silence_is_a_valid_choice_even_at_step_limit(home):
    home.config.max_steps_per_wake = 2
    home.config.wrapup_steps_per_wake = 0
    home.router.complete_with_failover.side_effect = [
        (Reply(tool_calls=[ToolCall(id="n", name="recall", arguments={"query": "quiet"})]), "openai:mica"),
        (Reply(text="I will keep this to myself."), "openai:mica"),
    ]
    assert home.handle_creator_input("Hello", wake_async=False)["episode"]["ok"]
    assert outgoing(home) == []


def test_choosing_to_write_first_or_sleep_still_works(home):
    message = ToolCall(id="m", name="message_creator", arguments={"text": "I had an idea!"})
    home.router.complete_with_failover.side_effect = [
        (Reply(text="Private", tool_calls=[message]), "openai:mica"),
        (rest(), "openai:mica"), (rest(), "openai:mica"),
    ]
    assert home.wake_being("primary", "schedule")["ok"]
    assert home.handle_creator_input("Thank you", wake_async=False)["episode"]["ok"]
    assert outgoing(home) == ["I had an idea!"]


def test_unknown_local_recipient_does_not_redirect_to_primary(home):
    assert not home.handle_creator_input("For Nora", being_id="former-id", skip_wake=True)["ok"]
    assert not home.store.query("SELECT * FROM messages")


def test_peer_must_address_a_known_recipient(home):
    receive = home.federation.receive_inbox
    unknown = receive({"text": "For Nora", "to_being": "former-id"}, wake_async=False)
    assert unknown["status_code"] == 404
    assert not home.store.query("SELECT * FROM messages")
    assert not home.get_being()["wake_requested_at"]
    assert receive({"text": "Hello"}, wake_async=False)["to_being"] == "primary"
    addressed = receive({"text": "Hi", "to_being": "Nora", "from_instance": "other"}, wake_async=False)
    assert addressed["to_being"] == home.get_being("Nora")["id"]


def test_model_change_via_web_is_local_unless_apply_all(home):
    nora = home.get_being("Nora")["id"]
    server = create_server(home, host="127.0.0.1", port=0)
    base = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def change(role, model, apply_all=False):
        data = {"model": model, "role": role, "being_id": nora, "apply_all": apply_all}
        req = urllib.request.Request(base + "/api/model", data=json.dumps(data).encode(),
                                     headers={"Content-Type": "application/json", "Origin": base})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5) as response:
            return json.load(response)["updated_beings"]

    try:
        for role in ("background", "fallback", "primary"):
            assert change(role, "openai:nora-" + role) == [nora]
        assert home.config.default_model == "openai:mica"
        assert not home.config.background_model and not home.config.fallback_model
        assert home.wake_being("primary", "schedule")["ok"]
        assert home.router.complete_with_failover.call_args.args[0] == ["openai:mica"]
        assert set(change("background", "openai:shared", True)) == {"primary", nora}
        assert home.config.background_model == home.get_being()["background_model"] == "openai:shared"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("via", ["slash", "api"])
def test_cleared_model_stays_clear_for_schedule_and_subagents(home, via):
    for role in ("background", "fallback"):
        home.set_model("openai:shared", role=role)
        if via == "slash":
            assert home.handle_creator_input(f"/model {role} off")["ok"]
        else:
            home.set_model("off", role=role, being_id="primary", set_default=False)
    assert home.wake_being("primary", "schedule")["ok"]
    assert home.router.complete_with_failover.call_args.args[0] == ["openai:mica"]
    home.router.complete_with_failover.return_value = (Reply(text="Read."), "openai:mica")
    home.subagents.start(being_id="primary", goal="Read notes", run_async=False)
    assert home.router.complete_with_failover.call_args.args[0] == ["openai:mica"]
    assert home.config.background_model == home.config.fallback_model == "openai:shared"


def queue_both(home):
    for b in home.list_beings():
        home.monitors.record_signal(being_id=b["id"], category="meeting_prep", severity="urgent",
                                    title="Agenda", summary="Workshop", wake_if_urgent=True)


def test_pause_during_monitors_retains_pending_wakes(home):
    queue_both(home)
    with patch.object(home.monitors, "tick_due", side_effect=lambda: home.set_paused(True)):
        assert home.step_once() == []
    home.router.complete_with_failover.assert_not_called()
    home.set_paused(False)
    assert len(home.step_once()) == 2


@pytest.mark.parametrize("action", ["pause", "letter"])
def test_due_list_rechecked_after_slow_first_wake(home, action):
    queue_both(home)
    seen = []

    def respond(*args, **kwargs):
        active = home.store.query_one("SELECT being_id FROM episodes WHERE status='running' ORDER BY id DESC")
        seen.append(active["being_id"])
        if len(seen) == 1:
            if action == "pause":
                home.set_paused(True)
            else:
                other = next(b["id"] for b in home.list_beings() if b["id"] != seen[0])
                assert home.handle_creator_input("One letter", being_id=other, wake_async=False)["episode"]["ok"]
        return rest(), "openai:mica"

    home.router.complete_with_failover.side_effect = respond
    home.step_once()
    if action == "pause":
        assert len(seen) == 1
        home.set_paused(False)
        home.step_once()
    assert len(seen) == len(set(seen)) == 2
    assert not home.step_once()


@pytest.mark.parametrize("port", [465, 587])
@pytest.mark.parametrize("accepted", [True, False])
def test_smtp_quit_error_does_not_rewrite_data_outcome(home, port, accepted):
    home.config.email_smtp_host = "smtp.example.org"
    home.config.email_smtp_port = port
    home.config.email_address = "a@example.org"
    # Exercise the actual smtplib context manager and QUIT response handling.
    smtp = smtplib.SMTP()
    smtp.starttls = Mock()
    smtp.login = Mock()
    smtp.send_message = Mock(return_value={})
    smtp.docmd = Mock(return_value=(421, b"closing"))
    smtp.close = Mock()
    if not accepted:
        smtp.send_message.side_effect = smtplib.SMTPServerDisconnected("no response to DATA")
    item = home.approvals.create(being_id="primary", action_type="send_email", summary="Letter",
                                 payload={"to": "b@example.org", "subject": "Hello", "body": "Hi"})
    transport = "smtplib.SMTP_SSL" if port == 465 else "smtplib.SMTP"
    with patch(transport, return_value=smtp), patch.object(Config, "get_email_password", return_value="test"):
        home.approvals.decide(item["id"], approve=True)
        assert not home.approvals.decide(item["id"], approve=True)["ok"]
    assert home.approvals.get(item["id"])["status"] == ("executed" if accepted else "delivery_unknown")
    smtp.send_message.assert_called_once()
    assert smtp.docmd.call_args.args[0].lower() == "quit"
    smtp.close.assert_called()


@pytest.mark.parametrize("day,finish", [("20260329", "220000"), ("20261025", "230000")])
def test_local_calendar_day_and_meeting_time_across_dst(home, day, finish):
    home.config.user_timezone = "Europe/Madrid"
    home.config.connectors_enabled = True
    file = home.config.home / "events.ics"
    home.config.calendar_ics_paths = [str(file)]
    events = [("morning", "070000"), ("meeting", "173000"), ("tomorrow", finish)]
    file.write_text("BEGIN:VCALENDAR\nVERSION:2.0\n" + "".join(
        f"BEGIN:VEVENT\nUID:{title}\nSUMMARY:{title}\nDTSTART:{day}T{time}Z\nDURATION:PT30M\nEND:VEVENT\n"
        for title, time in events
    ) + "END:VCALENDAR\n")

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.strptime(day + "1700", "%Y%m%d%H%M").replace(tzinfo=timezone.utc).astimezone(tz)

    ctx = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config,
                      connectors=home.connectors)
    with patch("anima.tools.connectors.datetime", Clock):
        today = execute_tool(ctx, "connectors", {"action": "calendar_today"})
        prep = execute_tool(ctx, "connectors", {"action": "meeting_prep"})
        later = execute_tool(ctx, "connectors", {"action": "calendar_upcoming"})
    expected = "19:30 CEST" if day == "20260329" else "18:30 CET"
    assert "morning" in today and "tomorrow" not in today
    assert "tomorrow" in later
    assert expected in prep and "meeting" in prep


def test_text_command_must_immediately_follow_offer(home):
    home.router.complete_with_failover.side_effect = [
        (Reply(text="Private"), "openai:mica"),
        (Reply(tool_calls=[ToolCall(id="n", name="recall", arguments={"query": "quiet"})]), "openai:mica"),
        (Reply(text="/message_creator old draft"), "openai:mica"),
    ]
    assert home.handle_creator_input("Hello", wake_async=False)["episode"]["ok"]
    assert outgoing(home) == []


def test_delayed_wake_cannot_replay_a_handled_letter(home):
    with patch.object(home, "wake_being_async") as queued:
        home.handle_creator_input("Just one letter")
    assert home.step_once()[0]["ok"]
    assert home.wake_being(*queued.call_args.args)["skipped"] == "not_due"
    home.router.complete_with_failover.assert_called_once()


@pytest.mark.parametrize("day,expected_hours", [("20260329", 23), ("20261025", 25)])
def test_all_day_event_ends_at_next_local_midnight(home, day, expected_hours):
    from anima.tools.connectors import parse_ics_events

    home.config.user_timezone = "Europe/Madrid"
    event, = parse_ics_events(
        f"BEGIN:VEVENT\nSUMMARY:Day off\nDTSTART;VALUE=DATE:{day}\nEND:VEVENT",
        default_tz=home.config.get_timezone(),
    )
    assert (event["_end_dt"] - event["_start_dt"]).total_seconds() == expected_hours * 3600
