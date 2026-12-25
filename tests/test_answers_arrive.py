"""The creator writes, and hears from her: also if the model objects to a text, is away, or makes a mistake."""

import json
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import pytest

from anima import cli
from anima.config import Config
from anima.core import world as world_module
from anima.core.being import create_being_record
from anima.core.episode import _keep_letter
from anima.core.world import World
from anima.providers.base import ProviderError, Reply, ToolCall, safe_json_loads
from anima.providers.router import ModelRouter

from homes import SILENT
from test_refusals_and_outages import answer, conversation, home, letters_to_creator, photo, ten_minutes_later, tool  # noqa: F401

MAIN = "openai:main"
FLAGGED = ProviderError("HTTP 400: Invalid prompt: your prompt was flagged", status=400)


def is_check(messages):
    return "Connection check" in messages[0]["text"]


# ---- a text that the model objects to

def objects_to(*words, seen=None):
    def model(*args, messages, **kwargs):
        if any(word in json.dumps(messages, ensure_ascii=False) for word in words):
            raise FLAGGED
        if not is_check(messages) and seen is not None:
            seen.append(messages[0]["text"])
        return (Reply(text="OK"), MAIN) if is_check(messages) else answer(messages=messages)
    return model


def test_one_letter_that_the_model_refuses_does_not_hold_up_the_others(home):  # noqa: F811
    seen = []
    home.router.complete_with_failover.side_effect = objects_to("forbidden words", seen=seen)
    home.set_paused(True)
    for text in ("When does the train leave?", "Some forbidden words", "And how are you?"):
        home.handle_creator_input(text)
    home.set_paused(False)
    ten_minutes_later(home)
    assert letters_to_creator(home) == ["Here is my answer"]
    assert "When does the train leave?" in seen[0] and "And how are you?" in seen[0] and "letters/received_2.txt" in seen[0]
    assert (home.config.rooms_dir / "primary" / "letters" / "received_2.txt").read_text() == "Some forbidden words"
    home.handle_creator_input("Another day", wake_async=False)  # and the text does not come back with the recent conversation
    assert len(letters_to_creator(home)) == 2 and "Another day" in seen[-1]
    assert {row["status"] for row in home.store.query("SELECT status FROM episodes")} == {"done"}


@pytest.mark.parametrize("words", [("forbidden", "banned"), ("Letter",)])
def test_several_refused_letters_are_all_left_out(home, words):  # noqa: F811
    home.router.complete_with_failover.side_effect = objects_to(*words)
    home.set_paused(True)
    for n in range(8):
        home.handle_creator_input(f"Letter {n} {'forbidden' if n % 2 else 'banned'}")
    home.set_paused(False)
    ten_minutes_later(home)
    assert letters_to_creator(home) == ["Here is my answer"] and not home.store.query("SELECT id FROM messages WHERE read_at IS NULL AND recipient_type='being'")


def test_a_refused_alert_is_left_out_as_well(home):  # noqa: F811
    seen = []
    home.router.complete_with_failover.side_effect = objects_to("forbidden", seen=seen)
    home.monitors.record_signal(being_id="primary", category="email", severity="urgent", title="Mail", summary="forbidden words")
    home.handle_creator_input("When does the train leave?", wake_async=False)
    assert "When does the train leave?" in seen[0] and "refused the request with it" in seen[0] and letters_to_creator(home)


def test_a_refused_tool_result_is_left_out_and_the_letter_is_answered(home):  # noqa: F811
    def model(*args, messages, **kwargs):
        if len(messages) == 1 and not is_check(messages):
            return tool("room_file", action="read", path="page.txt")
        if messages[-1]["role"] == "tool" and "forbidden" in messages[-1]["content"]:
            raise FLAGGED
        return (Reply(text="OK"), MAIN) if is_check(messages) else answer(messages=messages)

    home.router.complete_with_failover.side_effect = model
    (home.config.rooms_dir / "primary").mkdir(parents=True, exist_ok=True)
    (home.config.rooms_dir / "primary" / "page.txt").write_text("forbidden words")
    home.handle_creator_input("What does the page say?", wake_async=False)
    assert letters_to_creator(home) == ["Here is my answer"]


def test_nothing_is_left_out_while_the_provider_turns_everybody_down(home):  # noqa: F811
    home.router.complete_with_failover.side_effect = FLAGGED
    home.handle_creator_input("When does the train leave?", wake_async=False)
    assert len(home.router.complete_with_failover.call_args_list) == 2  # the letter and the check
    home.router.complete_with_failover.side_effect = answer
    ten_minutes_later(home)
    assert "When does the train leave?" in home.router.complete_with_failover.call_args_list[2].kwargs["messages"][0]["text"]


def test_a_blocked_prompt_of_gemini_counts_as_a_refusal():
    from anima.providers import gemini
    with patch.object(gemini, "http_json", return_value={"promptFeedback": {"blockReason": "SAFETY"}}), pytest.raises(ProviderError) as caught:
        gemini.complete_gemini(base_url="http://127.0.0.1:1", api_key="x", model="m", system="s", messages=[{"role": "user", "text": "x"}], tools=[],
                               max_tokens=10)
    assert caught.value.refused and "SAFETY" in str(caught.value)


@pytest.mark.parametrize("first, second", [("a" * 5000, "a" * 5000 + "b" * 5000), ("x" * 900, "y" * 5000 + "x" * 900 + "z" * 5000)])
def test_a_letter_that_contains_another_one_is_shortened_too(home, first, second):  # noqa: F811
    def model(*args, messages, **kwargs):
        if len(messages[0]["text"]) > 13_000:
            raise ProviderError("prompt is too long", status=400)
        return answer(messages=messages)

    home.router.complete_with_failover.side_effect = model
    home.set_paused(True)
    home.handle_creator_input(first)
    home.handle_creator_input(second)
    home.set_paused(False)
    ten_minutes_later(home)
    assert letters_to_creator(home) == ["Here is my answer"]
    assert "Not shown" not in home.router.complete_with_failover.call_args.kwargs["messages"][0]["text"]  # she reads the beginning


def test_a_kept_letter_that_was_cut_off_is_written_again(home):  # noqa: F811
    room = home.config.rooms_dir / "primary"
    name, = _keep_letter(room, 7, "whole text")
    (room / name).write_text("who")
    assert _keep_letter(room, 7, "whole text") == [name] and (room / name).read_text() == "whole text"


# ---- a provider that is away

@pytest.mark.parametrize("error", [
    ProviderError("HTTP 500", retryable=True, status=500), ProviderError("Request timed out", retryable=True, status=408),
    ProviderError("Remote end closed connection", retryable=True), ProviderError("Invalid JSON"), ProviderError("credit balance is too low", status=400),
], ids=["500", "timeout", "hang-up", "garbled", "credit"])
def test_a_conversation_waits_for_the_provider_whatever_the_outage_looks_like(home, error):  # noqa: F811
    home.router.complete_with_failover.side_effect = lambda *a, **k: tool("list_notes")
    away = [False]

    def model(*args, messages, **kwargs):
        if away[0]:
            raise error
        away[0] = not is_check(messages) and len(messages) == 1
        return tool("list_notes") if away[0] else answer(messages=messages)

    home.router.complete_with_failover.side_effect = model
    home.handle_creator_input("When does my flight leave?", wake_async=False)
    for _ in range(12):
        ten_minutes_later(home)
    row = home.store.query_one("SELECT status, summary FROM episodes")
    assert row["status"] == "running" and str(error) in row["summary"] and "goes on later" in row["summary"]  # and he can see why
    home.router.complete_with_failover.side_effect = answer
    ten_minutes_later(home)
    assert letters_to_creator(home) == ["Here is my answer"]
    assert home.store.query_one("SELECT summary FROM episodes")["summary"] == "Answered"


@pytest.mark.parametrize("backup_used, after_two_hours", [(False, "running"), (True, "failed")])
def test_a_backup_that_objects_does_not_end_the_conversation_of_a_model_that_is_away(tmp_path, monkeypatch, backup_used, after_two_hours):
    """If the backup has worked lately it can answer the newer letters, so they do not wait for ever."""
    monkeypatch.setattr(Config, "_lookup_env_or_dotenv", lambda *args: "")
    with closing(World(Config(home=tmp_path, default_model=MAIN, fallback_model="gemini:small", user_timezone="UTC", **SILENT))) as home:  # noqa: F811
        home.ensure_initialized(primary_name="Mica")
        with home.store.tx() as c:
            c.execute("UPDATE beings SET state='{\"birth_done\": true}', next_wake_at='2099-12-31T23:59:00+00:00', fallback_model='gemini:small'")
            if backup_used:
                c.execute("INSERT INTO episodes(being_id, trigger, status, started_at, model, system_prompt, messages, steps) "
                          "VALUES ('primary', 'schedule', 'done', ?, 'gemini:small', '', '[]', 1)", (datetime.now(timezone.utc).isoformat(),))
        away = [False]

        def complete(spec, *, messages, **kwargs):
            home.router._last_resolved_spec = spec
            if spec == MAIN and away[0]:
                raise ProviderError("overloaded", status=503)
            if is_check(messages):
                return Reply(text="OK")
            if spec != MAIN:
                raise ProviderError("exceeds the available context size", status=400)
            away[0] = len(messages) == 1
            return (tool("list_notes") if away[0] else answer(messages=messages))[0]

        home.router.complete = complete
        home.handle_creator_input("When does my flight leave?", wake_async=False)
        for _ in range(6):
            home.router.clear_cooldown()
            ten_minutes_later(home)
        assert home.store.query_one("SELECT status FROM episodes ORDER BY id DESC")["status"] == "running"
        with home.store.tx() as c:
            state = json.loads(c.execute("SELECT resume_state FROM episodes ORDER BY id DESC").fetchone()["resume_state"])
            state["broke_since"] = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
            c.execute("UPDATE episodes SET resume_state=? WHERE status='running'", (json.dumps(state),))
        for _ in range(3):
            home.router.clear_cooldown()
            ten_minutes_later(home)
        assert home.store.query_one("SELECT status FROM episodes WHERE trigger='creator'")["status"] == after_two_hours


def test_the_router_tells_what_each_model_has_said(tmp_path):
    router = ModelRouter(Config(home=tmp_path))
    errors = {"a:1": ProviderError("away", status=503), "b:1": ProviderError("too long", status=400)}
    router.complete = Mock(side_effect=lambda spec, **kwargs: (_ for _ in ()).throw(errors[spec]))
    with pytest.raises(ProviderError) as caught:
        router.complete_with_failover(["a:1", "b:1"], system="", messages=[])
    assert caught.value is errors["b:1"] and caught.value.failures == [("a:1", errors["a:1"]), ("b:1", errors["b:1"])]
    router.clear_cooldown("b:1")
    with pytest.raises(ProviderError) as caught:
        router.complete_with_failover(["a:1", "b:1"], system="", messages=[])
    assert caught.value.failures == [("b:1", errors["b:1"]), ("a:1", None)]  # still resting
    with pytest.raises(ProviderError) as caught:
        router.complete_with_failover(["a:1"], system="", messages=[], timeout=5.0)
    assert caught.value.failures == [("a:1", errors["a:1"])] and router.complete.call_args.kwargs["timeout"] == 5.0
    del router.complete
    with patch("anima.providers.router.complete_openai_compat", return_value=Reply(text="OK")) as asked:
        for limit in (5.0, None):
            router.complete("openrouter:x", system="", messages=[], timeout=limit)
    short, usual = (call.kwargs["timeout"] for call in asked.call_args_list)
    assert short == 5.0 and usual > 60


# ---- mistakes in her own reply

def test_an_answer_that_could_not_be_sent_keeps_her_awake(home):  # noqa: F811
    bad = Reply(tool_calls=[ToolCall(id="1", name="message_creator", arguments={"message": "It leaves at nine"}),
                            ToolCall(id="2", name="sleep", arguments={"summary": "Told my creator"})])
    home.router.complete_with_failover.side_effect = [(bad, MAIN), tool("message_creator", text="It leaves at nine"), tool("sleep", summary="Told")]
    home.handle_creator_input("When does the train leave?", wake_async=False)
    assert letters_to_creator(home) == ["It leaves at nine"]
    assert "was not sent" in conversation(home)[2]["content"] or any("was not sent" in str(m.get("content")) for m in conversation(home))


@pytest.mark.parametrize("sends", [True, False])
def test_a_private_text_and_sleep_are_questioned_once(home, sends):  # noqa: F811
    first = Reply(text="The train leaves at nine.", tool_calls=[ToolCall(id="1", name="sleep", arguments={"summary": "Told my creator"})])
    then = [tool("message_creator", text="At nine"), tool("sleep", summary="Told")] if sends else [tool("sleep", summary="Silent on purpose")]
    home.router.complete_with_failover.side_effect = [(first, MAIN), *then]
    home.handle_creator_input("When does the train leave?", wake_async=False)
    assert letters_to_creator(home) == (["At nine"] if sends else [])
    assert home.store.query_one("SELECT summary FROM episodes")["summary"] == ("Told" if sends else "Silent on purpose")


def test_a_waking_without_a_letter_ends_without_a_question(home):  # noqa: F811
    first = Reply(text="A quiet day.", tool_calls=[ToolCall(id="1", name="sleep", arguments={"summary": "Quiet"})])
    home.router.complete_with_failover.side_effect = [(first, MAIN)]
    assert home.wake_being("primary", "schedule")["ok"]


def test_replies_of_small_models_are_read(home):  # noqa: F811
    assert safe_json_loads('{"text": "one\ntwo"}') == {"text": "one\ntwo"}
    reply = Reply(text="Good \ud83d", thinking="\ud83d", tool_calls=[ToolCall(id="1", name="message_creator", arguments={"text": "Night \ud83d", "voice": False})])
    assert (reply.text, reply.thinking, reply.tool_calls[0].arguments) == ("Good ?", "?", {"text": "Night ?", "voice": False})
    home.router.complete_with_failover.side_effect = [(reply, MAIN), tool("sleep", summary="Said")]
    home.handle_creator_input("Good night", wake_async=False)
    assert letters_to_creator(home) == ["Night ?"]


def test_wake_now_treats_a_waiting_letter_as_one(home):  # noqa: F811
    home.handle_creator_input("When does the train leave?", skip_wake=True)
    home.router.complete_with_failover.side_effect = [(Reply(text="At nine."), MAIN), (Reply(text="/message_creator At nine."), MAIN)]
    assert home.wake_being("primary", "manual")["ok"]
    assert letters_to_creator(home) == ["At nine."]


# ---- briefings

@pytest.mark.parametrize("manual", [True, False])
def test_a_briefing_is_written_for_the_creator(home, manual):  # noqa: F811
    home.config.mutate(lambda c: setattr(c, "morning_briefing_enabled", True))
    home.proactive.trigger_briefing("primary", manual=manual)
    home.router.complete_with_failover.side_effect = [(Reply(text="Two meetings today."), MAIN), (Reply(text="/message_creator Two meetings today."), MAIN)]
    home.wake_being("primary", "pending")
    prompt = home.router.complete_with_failover.call_args_list[0].kwargs["messages"][0]["text"]
    assert ("has just asked you" in prompt) == manual and "Write it with `message_creator`" in prompt
    assert letters_to_creator(home) == ["Two meetings today."]


def test_companions_do_not_repeat_the_briefing_and_a_newborn_gets_none(home):  # noqa: F811
    home.config.mutate(lambda c: setattr(c, "morning_briefing_enabled", True))
    nora = create_being_record(home.store, name="Nora", kind="companion", parent_id="primary", model=MAIN)["id"]
    morning = datetime(2026, 3, 17, 8, 30, tzinfo=timezone.utc)
    assert home.proactive.tick_due(now_local=morning)["briefings"] == ["primary"]
    with home.store.tx() as c:
        c.execute("UPDATE beings SET state='{\"birth_done\": true}', status='sleeping' WHERE id=?", (nora,))
    assert home.proactive.tick_due(now_local=morning)["briefings"] == [nora]
    said = {row["being_id"]: row["summary"] for row in home.store.query("SELECT being_id, summary FROM life_signals WHERE category='briefing'")}
    assert "daily briefing for your creator. Write it" in said["primary"] and "The primary resident writes" in said[nora]


# ---- the clock of the computer

class Clock:
    def __init__(self, monkeypatch):
        self.wall, self.ticks = 1_800_000_000.0, 5000.0
        monkeypatch.setattr(world_module.time, "time", lambda: self.wall)
        monkeypatch.setattr(world_module.time, "monotonic", lambda: self.ticks)


def test_after_a_sleep_the_first_heartbeats_wait_for_the_network(home, monkeypatch):  # noqa: F811
    clock = Clock(monkeypatch)
    home._clock = clock.wall, clock.ticks
    steps = Mock(return_value=[])
    monkeypatch.setattr(home, "step_once", steps)
    for passed, ticked, expected in ((4, 4, 1), (3600 * 8, 4, 1), (4, 4, 1), (12, 12, 1), (4, 4, 2), (90, 90, 3)):  # the last one is just a slow heartbeat
        clock.wall += passed
        clock.ticks += ticked
        home.pulse()
        assert steps.call_count == expected, (passed, ticked)


@pytest.mark.parametrize("uptime, waits", [(30.0, True), (5000.0, False)])
def test_a_computer_that_has_just_started_gets_time_to_connect(home, monkeypatch, uptime, waits):  # noqa: F811
    clock = Clock(monkeypatch)
    clock.ticks = uptime
    home._clock = clock.wall, clock.ticks
    steps = Mock(return_value=[])
    monkeypatch.setattr(home, "step_once", steps)
    home.start_daemon()
    home.pulse()
    assert steps.called != waits
    clock.wall += 21
    clock.ticks += 21
    home.pulse()
    assert steps.called


def test_a_clock_that_was_ahead_does_not_let_her_oversleep(home, monkeypatch):  # noqa: F811
    clock = Clock(monkeypatch)
    home._clock = clock.wall, clock.ticks
    monkeypatch.setattr(home, "step_once", Mock(return_value=[]))
    with home.store.tx() as c:
        c.execute("UPDATE beings SET next_wake_at='2030-01-01T10:10:00+00:00'")
    home.store.kv_set("signal_retry:primary", {"scheduled": None, "retry_at": "2030-01-01T10:10:00+00:00"})
    clock.wall += 4 - 3 * 3600
    clock.ticks += 4
    home.pulse()
    assert home.get_being()["next_wake_at"] == "2030-01-01T07:10:00+00:00"
    assert home.store.kv_get("signal_retry:primary") == {"scheduled": None, "retry_at": "2030-01-01T07:10:00+00:00"}


def test_nobody_sleeps_for_a_month(home):  # noqa: F811
    for hours, due in ((72, []), (720, ["primary"])):  # also if the clock was set right while the home was off
        with home.store.tx() as c:
            c.execute("UPDATE beings SET next_wake_at=?", ((datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat(timespec="seconds"),))
        assert home._due() == due


# ---- the command line

@pytest.mark.parametrize("paused", [True, False])
def test_say_tells_that_the_letter_is_stored(home, capsys, paused):  # noqa: F811
    home.set_paused(paused)
    skipped = {"ok": True, "message_id": 1, "being_id": "primary", "waking": True, "episode": {"ok": True, "skipped": "already_awake"}}
    with patch.object(cli, "_world", return_value=home), patch.object(home, "close"), \
            patch.object(home, "handle_creator_input", home.handle_creator_input if paused else Mock(return_value=skipped)):
        assert cli.main(["say", "Hello"]) == 0
    assert "Letter stored" in capsys.readouterr().out
