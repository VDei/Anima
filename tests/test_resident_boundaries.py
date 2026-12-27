"""Cross-resident routing, wake ownership and external delivery regressions."""

from __future__ import annotations

import itertools
import json
import smtplib
import threading
import urllib.request
from datetime import datetime, timezone
from unittest.mock import Mock, patch

import pytest

from anima.config import Config
from anima.core.being import create_being_record, resolve_being
from anima.core.world import World
from anima.providers.base import Reply, ToolCall
from anima.tools.registry import ToolContext, execute_tool
from anima.web.server import create_server

from homes import SILENT


def rest():
    return Reply(tool_calls=[ToolCall(id="s", name="sleep", arguments={"summary": "Finished."})])


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "_lookup_env_or_dotenv", lambda *a: "")
    world = World(Config(home=tmp_path, default_model="openai:mica", server_mode=False, **SILENT))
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
    answers = itertools.chain(["Private journal entry", ""], itertools.repeat(final))

    def respond(*args, messages, **kw):
        if "Connection check" in str(messages[0]):
            return Reply(text="OK"), "openai:mica"
        if len(messages) == 1:
            home.handle_creator_input("Are you there?", skip_wake=True)
        return Reply(text=next(answers)), "openai:mica"

    home.router.complete_with_failover.side_effect = respond
    result = home.step_once()[0]
    for _ in range(0 if final else 2):  # his letter comes back before it is given up
        assert not result["ok"]
        with home.store.tx() as c:
            c.execute("UPDATE beings SET next_wake_at='2001-01-01T00:00:00+00:00' WHERE id='primary'")
        home._resting.clear()
        result = home.step_once()[0]
    assert result["ok"]
    assert outgoing(home) == []
    journal = home.store.query_one("SELECT messages FROM episodes WHERE trigger='peer'")
    assert "Private journal entry" in journal["messages"]


def test_two_residents_who_answer_each_other_politely_come_to_rest(home):
    """Each letter woke the other one, day and night. After 60 in an hour the next ones wait until she wakes by herself."""
    nora = home.get_being("Nora")["id"]
    use = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config)
    said = [execute_tool(use, "message_being", {"to": "Nora", "text": f"Thank you, {n}", "expect_reply": True}) for n in range(62)]
    assert ["does not wake her" in text for text in said] == [False] * 60 + [True] * 2
    asked = home.store.query("SELECT requests_wake FROM messages WHERE recipient_id=? ORDER BY id", (nora,))
    assert [row["requests_wake"] for row in asked] == [1] * 60 + [0] * 2
    back = ToolContext(home.store, home.memory, nora, None, home.config.rooms_dir, home.config)
    assert "does not wake" not in execute_tool(back, "message_being", {"to": "Mica", "text": "Hello", "expect_reply": True})  # counted for each direction
    for when, wakes in ((datetime.now(timezone.utc).isoformat(timespec="seconds"), False), ("2026-01-01T00:00:00+00:00", True)):
        with home.store.tx() as c:
            c.execute("UPDATE messages SET created_at=?", (when,))
            c.execute("UPDATE beings SET wake_requested_at=NULL")
        said = execute_tool(use, "message_being", {"to": "Nora", "text": "Good morning", "expect_reply": True})
        assert ("does not wake her" not in said) == wakes == bool(home.get_being("Nora")["wake_requested_at"])


@pytest.mark.parametrize("limit", [0, -1])
def test_without_a_limit_each_letter_wakes(home, limit):
    home.config.federation_max_per_hour = limit
    use = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config)
    said = [execute_tool(use, "message_being", {"to": "Nora", "text": f"Letter {n}", "expect_reply": True}) for n in range(70)]
    assert not [text for text in said if "does not wake" in text] and home.get_being("Nora")["wake_requested_at"]


def test_a_name_is_known_with_any_apostrophe(home):
    """Each keyboard has another one, and the bot answered that it does not know her."""
    create_being_record(home.store, name="Дар'я", kind="companion", parent_id="primary", model="openai:nora")
    assert {resolve_being(home.store, name)["name"] for name in ("Дар'я", "дар\u2019я", "Дар\u02bcя", "ДАР`Я")} == {"Дар'я"}
    use = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config)
    execute_tool(use, "write_note", {"title": "Сім'я", "content": "Мама"})
    assert "Updated note 'Сім'я'" in execute_tool(use, "write_note", {"title": "Сім\u2019я", "content": "Тато", "mode": "append"})
    assert "Мама\nТато" in execute_tool(use, "read_note", {"title": "Сім\u02bcя"})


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


def test_text_command_also_counts_after_she_has_looked_something_up(home):
    """The home has named this way once in this waking. A small model looks into its memory first, and then its letter was lost without a word."""
    home.router.complete_with_failover.side_effect = [
        (Reply(text="Private"), "openai:mica"),
        (Reply(tool_calls=[ToolCall(id="n", name="recall", arguments={"query": "train"})]), "openai:mica"),
        (Reply(text="/message_creator At nine"), "openai:mica"),
    ]
    assert home.handle_creator_input("Hello", wake_async=False)["episode"]["ok"]
    assert outgoing(home) == ["At nine"]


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


def test_peer_threads_are_private_to_each_pair_but_quota_is_shared(home):
    home.config.federation_cooldown_seconds = 0
    home.config.federation_max_per_hour = 4
    peer = {"from_instance": "Tess", "text": "Happy to help, thanks!"}
    receive = home.federation.receive_inbox
    assert receive(dict(peer, thread_id="private-appointment"), wake_async=False)["turn"] == 1
    assert receive(peer, wake_async=False)["turn"] == 2
    for target in (dict(peer, to_being="Nora"), dict(peer, from_being_id="friend")):
        result = receive(target, wake_async=False)
        assert result["turn"] == 1 and result["woke"]
        assert "private-appointment" not in result["thread_id"]
    assert receive(dict(peer, to_being="Nora"), wake_async=False)["status_code"] == 429


def test_outbound_thread_and_rollback_are_scoped_to_the_pair(home):
    from urllib.error import HTTPError

    home.config.federation_enabled = True
    home.config.federation_token = "test"
    home.config.federation_cooldown_seconds = 0
    hub = home.federation
    hub.add_peer(name="Tess", url="http://127.0.0.1:1")
    hub._signed_request = Mock(return_value={"ok": True})

    def send(source="primary", dest="primary", thread=""):
        return hub.send_to_peer(from_being_id=source, peer_name="Tess", to_being=dest,
                                text="Hello", thread_id=thread)

    assert send(thread="private-appointment")["turn"] == 1
    assert send(home.get_being("Nora")["id"])["turn"] == 1
    assert send(dest="Bob")["turn"] == 1
    hub._signed_request.side_effect = HTTPError("http://peer.test", 404, "gone", {}, None)
    assert not send()["ok"]
    hub._signed_request.side_effect = None
    follow_up = send()
    assert follow_up["turn"] == 2 and follow_up["thread_id"] == "private-appointment"


def test_pause_during_prompt_build_defers_inbox_until_resume(home):
    home.handle_creator_input("Please wait", skip_wake=True)
    with patch.object(home.memory, "associate", side_effect=lambda *a, **k: home.set_paused(True) or []):
        assert home.step_once() == []
    assert not home.store.query("SELECT * FROM episodes")
    assert home.store.query_one("SELECT read_at FROM messages")["read_at"] is None
    home.router.complete_with_failover.assert_not_called()
    home.set_paused(False)
    assert home.step_once()[0]["ok"]
    home.router.complete_with_failover.assert_called_once()


@pytest.mark.parametrize("another_letter", [False, True])
def test_daemon_resumes_interrupted_cli_wake_without_restart(home, another_letter):
    home.start_daemon()
    cli = World(Config.load(home.config.home))
    try:
        cli.router.complete_with_failover = Mock(side_effect=KeyboardInterrupt)
        with pytest.raises(KeyboardInterrupt):
            cli.handle_creator_input("Initial", wake_async=False)
    finally:
        cli.close()
    original = home.store.query_one("SELECT id FROM episodes WHERE status='running'")["id"]
    if another_letter:
        resumed = home.handle_creator_input("Follow-up", wake_async=False)["episode"]
    else:
        resumed = home.step_once()[0]
    assert resumed["episode_id"] == original
    home.step_once()
    assert not home.store.query("SELECT * FROM messages WHERE read_at IS NULL")
    assert not home.step_once()


def test_private_text_does_not_escape_as_a_summary(home, capsys):
    from anima.cli import main

    private = "I am keeping this to myself."
    with patch("anima.providers.router.ModelRouter.complete_with_failover", return_value=(Reply(text=private), "openai:mica")):
        assert main(["--home", str(home.config.home), "say", "Hello"]) == 0
    assert private not in capsys.readouterr().out
    journal = home.store.query_one("SELECT summary, messages FROM episodes")
    assert private not in journal["summary"]
    assert private in journal["messages"]


@pytest.mark.parametrize("cancel_at", ["reply", "tool", "report"])
def test_worker_observes_cancellation_from_another_home_process(home, cancel_at):
    other = World(Config.load(home.config.home))
    calls = []

    def cancel():
        task = other.subagents.list_tasks()[0]
        assert other.subagents.cancel(task["id"])["ok"]

    def respond(*args, **kwargs):
        if not calls and cancel_at == "reply":
            cancel()
        if cancel_at == "report":
            cancel()
            return Reply(text="long " * 120), "openai:mica"
        if calls:
            return Reply(text="long " * 120), "openai:mica"
        return Reply(tool_calls=[ToolCall(id=str(i), name="list_notes", arguments={}) for i in range(2)]), "openai:mica"

    def run_tool(*args):
        if not calls and cancel_at == "tool":
            cancel()
        calls.append(1)
        return "ok"

    try:
        with patch("anima.core.subagent.execute_tool", side_effect=run_tool):
            home.router.complete_with_failover.side_effect = respond
            result = home.subagents.start(being_id="primary", goal="Review notes", run_async=False)
        assert result["status"] == "cancelled"
        assert not result["report_path"] and not result["result_summary"]
        assert len(calls) == int(cancel_at == "tool")
        home.router.complete_with_failover.assert_called_once()
        assert not list(home.config.rooms_dir.rglob("task_*.md"))
        assert ["Your creator has stopped it, so there is no report." in one["summary"] for one in home.monitors.unconsumed_signals("primary")] == [True]
    finally:
        other.close()


def test_a_task_knows_the_day_and_runs_only_once_at_a_time(home):
    """`Which trains go to Lviv tomorrow?` The task was never told which day it is. And a small model starts it four times."""
    begun, go = threading.Event(), threading.Event()

    def answer(*args, messages, **kwargs):
        begun.set()
        assert go.wait(5)
        return Reply(text="Two trains. " * 60), "openai:mica"

    home.router.complete_with_failover.side_effect = answer
    first = home.subagents.start(being_id="primary", goal="Trains to Lviv tomorrow", run_async=True)
    try:
        assert begun.wait(5)
        again = [home.subagents.start(being_id="primary", goal="Trains to Lviv tomorrow", run_async=True) for _ in range(3)]
        assert {one["id"] for one in again} == {first["id"]} and "not started once more" in again[0]["note"]
        assert "wakes you" in home.subagents.start(being_id="primary", goal="Trains to Lviv tomorrow", run_async=True, notify_when_done=True)["note"]
        assert home.store.query_one("SELECT notify_when_done FROM background_tasks")["notify_when_done"] == 1
        assert home.subagents.cancel(first["id"], being_id="primary")["ok"]
    finally:
        go.set()
    if worker := home.subagents._threads.get(first["id"]):
        worker.join(5)
    home.subagents.deliver_pending_notices()
    asked = home.router.complete_with_failover.call_args.kwargs["messages"][0]["text"]
    assert asked.startswith(f"It is {datetime.now(home.config.get_timezone()):%Y-%m-%d} ") and not home.monitors.unconsumed_signals("primary")  # she has stopped it herself


def test_a_report_that_she_has_read_as_an_answer_is_no_news(home):
    """In a waking from the command line the task runs within her call. Its report stood among the news of her next waking as well."""
    home.router.complete_with_failover.side_effect = lambda *a, **k: (Reply(text="It is open on Sundays. " * 30), "openai:mica")
    ctx = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config, subagents=home.subagents)
    assert "open on Sundays" in execute_tool(ctx, "background_task", {"action": "start", "goal": "Is the museum open?"})
    assert home.store.query_one("SELECT COUNT(*) AS n FROM life_signals")["n"] == 1 and not home.monitors.unconsumed_signals("primary")


def test_exact_id_wins_over_names_and_ambiguous_names_are_rejected(home):
    nora = home.get_being("Nora")["id"]
    with home.store.tx() as c:
        c.execute("UPDATE beings SET name=? WHERE id='primary'", (nora,))
    other = create_being_record(home.store, kind="companion", name="Nora", model="openai:other")
    ctx = ToolContext(home.store, home.memory, other["id"], None, home.config.rooms_dir, home.config)
    execute_tool(ctx, "message_being", {"to": nora, "text": "Personal"})
    execute_tool(ctx, "message_being", {"to": "Nora", "text": "Ambiguous"})
    rejected = home.federation.receive_inbox({"to_being": "Nora", "text": "Ambiguous"}, wake_async=False)
    assert not rejected["ok"]
    assert home.store.query("SELECT recipient_id FROM messages") == [{"recipient_id": nora}]


@pytest.mark.parametrize("kind,setting", [("briefing", "morning_briefing_enabled"), ("life_checkin", "life_checkin_enabled")])
def test_feature_opt_out_clears_queued_and_late_automatic_signals_only(home, kind, setting):
    assert home.config.life_partner_mode
    setattr(home.config, setting, True)

    def queue():
        return home.monitors.record_signal(being_id="primary", category=kind, severity="urgent",
                                           title="Automatic", summary="Automated notice")

    assert queue()["created"]
    setattr(home.config, setting, False)
    assert home.step_once() == []
    assert not queue()["created"]
    assert not home.monitors.unconsumed_signals("primary")
    assert home.proactive.trigger_briefing(manual=True)["signal"]["created"]
    assert home.step_once()[0]["ok"]
    assert home.config.life_partner_mode


def test_meeting_escalation_and_room_change_replace_outdated_prep(home):
    from datetime import timedelta

    now = datetime.now(timezone.utc).replace(microsecond=0)
    start = now + timedelta(minutes=50)
    home.config.connectors_enabled = True
    file = home.config.home / "events.ics"
    home.config.calendar_ics_paths = [str(file)]
    mon = home.monitors.add_monitor(kind="calendar", name="Calendar")
    for offset, room in [(0, "Room A"), (5, "Room B"), (30, "Room C")]:
        file.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:team\nSUMMARY:Standup\n"
                        f"DTSTART:{start:%Y%m%dT%H%M%SZ}\nLOCATION:{room}\nEND:VEVENT\nEND:VCALENDAR\n")
        home.monitors.run_monitor(mon, now_utc=now + timedelta(minutes=offset))
        pending = home.monitors.unconsumed_signals("primary")
        assert len(pending) == 1 and room in pending[0]["summary"]
    assert pending[0]["severity"] == "urgent"
    assert home.step_once()[0]["ok"]
    prompt = home.router.complete_with_failover.call_args.kwargs["messages"][0]["text"]
    assert "Room C" in prompt and "Room A" not in prompt and "Room B" not in prompt
    assert "20m left" not in prompt


def test_cli_name_routes_both_letter_and_response(home, capsys):
    from anima.cli import main

    reply = rest()
    reply.tool_calls.insert(0, ToolCall(id="letter", name="message_creator", arguments={"text": "From Nora"}))
    with patch("anima.providers.router.ModelRouter.complete_with_failover", return_value=(reply, "openai:nora")):
        assert main(["--home", str(home.config.home), "say", "--to", "Nora", "Hello"]) == 0
    assert capsys.readouterr().out.strip() == "From Nora"
    assert not home.conversation("primary")


@pytest.mark.parametrize("target", ["Nora", "missing", ""])
def test_telegram_does_not_redirect_unknown_or_ambiguous_addressees(home, target):
    from anima.channels.telegram import TelegramBridge

    home.set_paused(True)
    home.config.telegram_bot_token = "test-token"
    home.config.telegram_chat_id = "123"
    create_being_record(home.store, kind="companion", name="Nora", model="openai:other")
    bridge = TelegramBridge(home)
    messages = [
        {"caption": "@" + target, "document": {"file_id": "unused", "file_name": "letter.txt"}},
        {"text": "@primary @Nora is mentioned in this letter"},
    ]
    bridge._call = Mock(return_value={"result": [
        {"update_id": i, "message": {"chat": {"id": 123}, **msg}} for i, msg in enumerate(messages, 10)
    ]})
    with patch.object(bridge, "_download_file", return_value=b"secret") as download, patch.object(bridge, "send_text") as notify:
        bridge.poll_once()
    download.assert_not_called()
    notify.assert_called_once()
    assert home.store.kv_get("telegram_offset") == 12
    assert home.store.query("SELECT recipient_id,content FROM messages") == [
        {"recipient_id": "primary", "content": "@Nora is mentioned in this letter"}
    ]


def test_telegram_resolves_target_only_once(home):
    from anima.channels.telegram import TelegramBridge

    home.set_paused(True)
    home.config.telegram_bot_token = "test-token"
    home.config.telegram_chat_id = "123"
    bridge = TelegramBridge(home)
    bridge._call = Mock(return_value={"result": [
        {"update_id": 1, "message": {"chat": {"id": 123}, "text": "@primary @Nora is in this letter"}},
        {"update_id": 2, "message": {"chat": {"id": 123}, "text": "@Nora Hi there"}},
    ]})
    assert bridge.poll_once() == 2
    assert [r["content"] for r in home.conversation("primary")] == ["@Nora is in this letter"]
    assert [r["content"] for r in home.conversation(home.get_being("Nora")["id"])] == ["Hi there"]
