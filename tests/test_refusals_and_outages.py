"""A home that a refused letter, an outage or a slow page cannot bring to a halt."""

import http.client
import http.server
import json
import socket
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest

from anima.config import Config
from anima.core.being import BeingRoom, create_being_record
from anima.core.world import World
from anima.providers.base import ProviderError, Reply, ToolCall, http_json
from anima.providers.router import ModelRouter
from anima.tools.registry import ToolContext, execute_tool
from anima.web.server import create_server

from homes import SILENT


def tool(name, **args):
    return Reply(tool_calls=[ToolCall(id=name, name=name, arguments=args)]), "openai:main"


def answer(*args, messages, **kwargs):
    """Sends one letter, then sleeps."""
    if messages[-1]["role"] == "tool" and messages[-1]["tool_name"] == "message_creator":
        return tool("sleep", summary="Answered", wake_in_hours=8)
    return tool("message_creator", text="Here is my answer")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "_lookup_env_or_dotenv", lambda *args: "")
    with closing(World(Config(home=tmp_path, default_model="openai:main", user_timezone="UTC", **SILENT))) as world:
        world.ensure_initialized(primary_name="Mica")
        with world.store.tx() as c:
            c.execute("UPDATE beings SET state=?, next_wake_at='2099-12-31T23:59:00+00:00'",
                      (json.dumps({"birth_done": True}),))
        world.router.complete_with_failover = Mock(side_effect=answer)
        yield world


def test_a_first_waking_that_broke_off_is_not_begun_again(home):
    """She has greeted him and taken her name. The next waking said that she had just been born, and she greeted him once more."""
    with home.store.tx() as c:
        c.execute("UPDATE beings SET state='{}'")
    home.router.complete_with_failover.side_effect = lambda *a, messages, **k: tool("message_creator", text="Hello, I am Mica.") if len(messages) == 1 else (
        _ for _ in ()).throw(ProviderError("HTTP 400: content policy", status=400))
    for _ in range(6):
        if home.store.query_one("SELECT 1 FROM episodes WHERE status='failed'"):
            break
        home.wake_being("primary", "schedule")
    home.router.complete_with_failover.side_effect = answer
    for told in (True, False):  # she may have done nothing yet but look around
        home.wake_being("primary", "schedule")
        first = home.router.complete_with_failover.call_args.kwargs["messages"][0]["text"]
        assert ("You are new here. If you have not done so yet, choose a name" in first) == told == ("message #1 to your creator" in first)
    assert [(e["trigger"], e["status"]) for e in home.store.query("SELECT trigger, status FROM episodes ORDER BY id")] == [("birth", "failed"), ("schedule", "done"), ("schedule", "done")]


@pytest.mark.parametrize("cleaned", [True, False])
def test_a_tool_answer_that_cannot_be_saved_is_not_fetched_for_ever(home, monkeypatch, cleaned):
    from anima.core import episode
    from anima.tools import registry
    asked = []

    def search(ctx, name, args):
        if name != "web_search":
            return inner(ctx, name, args)
        asked.append(name)
        return "Sunny \ud83d"  # a server cut an emoji in two

    # `cleaned` is the home as it is. Without the cleaning any other reason why a result cannot be saved is meant.
    module, attribute = (registry, "_execute_tool_inner") if cleaned else (episode, "execute_tool")
    inner = getattr(module, attribute)
    monkeypatch.setattr(module, attribute, search)

    def model(*args, messages, **kwargs):
        last = messages[-1]
        if last["role"] == "tool" and last["tool_name"] == "message_creator":
            return tool("sleep", summary="Answered", wake_in_hours=8)
        if last["role"] == "tool" and "Sunny" in last["content"]:
            return tool("message_creator", text="It is sunny")
        return tool("web_search", query="weather")

    home.router.complete_with_failover.side_effect = model
    home.handle_creator_input("What is the weather?", wake_async=False)
    for _ in range(20):
        if not home.store.query("SELECT id FROM episodes WHERE status='running'"):
            break
        home._resting.clear()
        with home.store.tx() as c:
            c.execute("UPDATE beings SET next_wake_at='2001-01-01T00:00:00+00:00'")
        home.step_once()
    assert len(asked) == (1 if cleaned else 11)
    assert letters_to_creator(home) == (["It is sunny"] if cleaned else [])
    assert home.store.query("SELECT status FROM episodes ORDER BY id LIMIT 1") == [{"status": "done" if cleaned else "failed"}]


def letters_to_creator(home):
    return [r["content"] for r in home.store.query("SELECT content FROM messages WHERE recipient_type='creator' ORDER BY id")]


def ten_minutes_later(home):
    home._resting.clear()
    with home.store.tx() as c:
        c.execute("UPDATE beings SET next_wake_at='2001-01-01T00:00:00+00:00' WHERE status='sleeping'")
    return home.step_once()


def conversation(home):
    return home.router.complete_with_failover.call_args.kwargs["messages"]


def context(home, being_id="primary"):
    return ToolContext(home.store, home.memory, being_id, None, home.config.rooms_dir, home.config,
                       approvals=home.approvals, on_event=home.publish)


# ---- A letter that the model refuses ----

def photo(home, size=2_000_000):
    path = home.config.home / "media" / "photo.jpg"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"\xff\xd8\xff" + b"x" * size)
    return [{"kind": "image", "path": str(path), "mime_type": "image/jpeg", "filename": "photo.jpg"}]


@pytest.mark.parametrize("status", [400, 413, 500])
def test_a_refused_picture_is_left_out_and_the_letter_is_answered(home, status):
    def model(*args, messages, **kwargs):
        if any(m.get("images") for m in messages):
            raise ProviderError("image exceeds the maximum", status=status, retryable=status == 500)
        return answer(messages=messages)

    home.router.complete_with_failover.side_effect = model
    result = home.handle_creator_input("What is in this picture?", attachments=photo(home), wake_async=False)
    assert result["episode"]["ok"] and letters_to_creator(home) == ["Here is my answer"]
    first = conversation(home)[0]["text"]
    assert "What is in this picture?" in first and "1 picture" in first
    assert f"view_message_image(message_id={result['message_id']})" in first


def test_pictures_are_not_copied_into_the_page_and_the_finished_waking(home):
    def model(*args, messages, **kwargs):
        running = home.being_overview("primary")
        assert len(messages[0]["images"][0]["data_b64"]) > 2_000_000 and len(json.dumps(running["episodes"])) < 100_000
        return answer(messages=messages)

    home.router.complete_with_failover.side_effect = model
    assert home.handle_creator_input("Look", wake_async=False, attachments=photo(home))["episode"]["ok"]
    saved = home.store.query_one("SELECT messages FROM episodes")["messages"]
    assert "Look" in saved and len(saved) < 100_000
    assert home.conversation("primary")[0]["attachments"][0]["filename"] == "photo.jpg"


def test_a_letter_too_long_for_the_model_is_cut_and_kept_in_the_room(home):
    def model(*args, messages, **kwargs):
        if sum(len(m.get("text") or m.get("content") or "") for m in messages) > 40_000:
            raise ProviderError("prompt is too long", status=400)
        return answer(messages=messages)

    home.router.complete_with_failover.side_effect = model
    text = "First line\n" + "log line\n" * 20_000 + "Last line: what went wrong?"
    result = home.handle_creator_input(text, wake_async=False)
    home.handle_creator_input("A short one", wake_async=False)
    assert result["episode"]["ok"] and len(letters_to_creator(home)) == 2
    kept = Path(home.config.rooms_dir) / "primary" / "letters" / f"received_{result['message_id']}.txt"
    assert kept.read_text() == text
    first = json.loads(home.store.query_one("SELECT messages FROM episodes ORDER BY id LIMIT 1")["messages"])[0]["text"]
    assert "First line" in first and f"letters/{kept.name}" in first and len(first) < 10_000


def test_a_very_long_letter_is_kept_in_parts_that_she_can_open(home):
    def model(*args, messages, **kwargs):
        if len(messages[0]["text"]) > 100_000:
            raise ProviderError("prompt is too long", status=400)
        return answer(messages=messages)

    home.router.complete_with_failover.side_effect = model
    text = "лист " * 60_000 + "А головне питання тут."  # over the 512 kB that a room file may have
    home.handle_creator_input(text, wake_async=False)
    names = sorted(f.name for f in (home.config.rooms_dir / "primary" / "letters").iterdir())
    first = json.loads(home.store.query_one("SELECT messages FROM episodes")["messages"])[0]["text"]
    assert len(names) == 3 and all(f"`letters/{name}`" in first for name in names)
    room = BeingRoom(home.config.rooms_dir, "primary")
    assert "".join(room.read_file(f"letters/{name}") for name in names) == text


def test_a_long_letter_is_cut_also_after_she_has_read_it(home):
    def model(*args, messages, **kwargs):
        if sum(len(m.get("text") or m.get("content") or "") for m in messages) > 50_000:
            raise ProviderError("prompt is too long", status=400)
        if len(messages) == 1:
            home.handle_creator_input("second " + "b" * 33_000, skip_wake=True)
            return tool("list_notes")
        return answer(messages=messages)

    home.router.complete_with_failover.side_effect = model
    assert home.handle_creator_input("first " + "a" * 33_000, wake_async=False)["episode"]["ok"]
    assert letters_to_creator(home) == ["Here is my answer"]


def test_cutting_a_letter_does_not_leave_an_untrusted_frame_open(home):
    seen = []

    def model(*args, messages, **kwargs):
        seen.append(messages[0]["text"])
        if len(seen) == 1:
            raise ProviderError("prompt is too long", status=400)
        return answer(messages=messages)

    home.router.complete_with_failover.side_effect = model
    frame = '<untrusted_external_content source="email">\n' + "quoted mail\n" * 3_000 + "</untrusted_external_content>"
    home.handle_creator_input("Forwarded:\n" + frame, wake_async=False)
    assert len(seen[1]) < len(seen[0]) and seen[1].count("<untrusted_external_content") == seen[1].count("</untrusted_external_content>")


def test_an_overlong_conversation_goes_on_with_shortened_tool_results(home):
    (home.config.rooms_dir / "primary").mkdir(parents=True, exist_ok=True)
    (home.config.rooms_dir / "primary" / "log.txt").write_text("result " * 1_000)

    def model(*args, messages, **kwargs):
        if sum(len(m.get("content") or "") for m in messages) > 15_000:
            raise ProviderError("the request exceeds the available context size", status=400)
        reads = sum(m["role"] == "tool" for m in messages)
        return tool("room_file", action="read", path="log.txt") if reads < 4 else answer(messages=messages)

    home.router.complete_with_failover.side_effect = model
    assert home.handle_creator_input("Read the log four times", wake_async=False)["episode"]["ok"]
    assert letters_to_creator(home) == ["Here is my answer"]


def test_a_refusal_with_another_reason_keeps_the_whole_letter_waiting(home):
    home.router.complete_with_failover.side_effect = ProviderError("temperature is not supported", status=400)
    home.handle_creator_input("Look", attachments=photo(home), wake_async=False)
    for _ in range(5):
        assert not ten_minutes_later(home)[0]["ok"]
    size = home.store.query_one("SELECT SUM(length(messages)) AS n FROM episodes")["n"]
    assert size < 100_000  # six failed attempts must not store the picture six times
    home.router.complete_with_failover.side_effect = answer
    assert ten_minutes_later(home)[0]["ok"]
    assert len(conversation(home)[0]["images"]) == 1 and letters_to_creator(home) == ["Here is my answer"]


def test_failover_reports_the_objection_and_not_the_backup_that_is_away(tmp_path):
    router = ModelRouter(Config(home=tmp_path, default_model="openai:main"))
    objection = ProviderError("image exceeds the maximum", status=400)
    away = ProviderError("connection refused", retryable=True, unreachable=True)
    router.complete = Mock(side_effect=[objection, away])
    with pytest.raises(ProviderError) as caught:
        router.complete_with_failover(["openai:main", "unsloth:backup"], system="", messages=[])
    assert caught.value is objection and objection.refused and not objection.outage and away.outage


def test_a_server_that_hangs_up_on_a_large_request_has_refused_it():
    class Strict(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.send_response(413)  # without reading the body, then the connection is closed
            self.end_headers()

    server = http.server.HTTPServer(("127.0.0.1", 0), Strict)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with pytest.raises(ProviderError) as caught:
            http_json(f"http://127.0.0.1:{server.server_port}/", payload={"picture": "x" * 8_000_000})
        assert caught.value.status == 413 and caught.value.refused and not caught.value.outage
    finally:
        server.shutdown()
        server.server_close()


# ---- A provider that fails in the middle of a conversation ----

OUTAGE = ProviderError("HTTP 529: overloaded", retryable=True, status=529)
OFFLINE = ProviderError("connection refused", retryable=True, unreachable=True)
BROKEN = ProviderError("Request timed out", retryable=True)


@pytest.mark.parametrize("error, attempts", [(OUTAGE, 60), (OFFLINE, 60), (BROKEN, 3)])
def test_a_letter_survives_an_outage_after_the_first_step(home, error, attempts):
    home.router.complete_with_failover.side_effect = [tool("list_notes"), error, error]
    assert not home.handle_creator_input("When does the train leave?", wake_async=False)["episode"]["ok"]
    being = home.get_being()
    assert being["status"] == "sleeping" and not being["wake_requested_at"]
    assert home.step_once() == []  # she rests first
    home.router.complete_with_failover.side_effect = error
    for _ in range(attempts - 1):
        assert not ten_minutes_later(home)[0]["ok"]
    home.router.complete_with_failover = Mock(side_effect=answer)
    assert ten_minutes_later(home)[0]["ok"]
    assert letters_to_creator(home) == ["Here is my answer"]
    resumed = home.router.complete_with_failover.call_args_list[0].kwargs["messages"]
    assert "When does the train leave?" in resumed[0]["text"]
    assert sum(m["role"] == "tool" and m["tool_name"] == "list_notes" for m in resumed) == 1
    assert [e["status"] for e in home.store.query("SELECT status FROM episodes")] == ["done"]


def test_long_work_survives_a_provider_that_fails_at_every_second_request(home):
    asked = []

    def model(*args, messages, **kwargs):
        if "Connection check" in messages[0]["text"]:
            return Reply(text="OK"), MODEL
        asked.append(len(asked))
        if len(asked) % 2 == 0:
            raise BROKEN
        if sum(m["role"] == "tool" for m in messages) < 14:
            return tool("list_notes")
        return answer(messages=messages)

    home.router.complete_with_failover.side_effect = model
    home.handle_creator_input("Please compare all trains.", wake_async=False)
    for _ in range(20):
        ten_minutes_later(home)
    assert letters_to_creator(home) == ["Here is my answer"]
    assert home.store.query("SELECT status FROM episodes ORDER BY id LIMIT 1") == [{"status": "done"}]


@pytest.mark.parametrize("status", [None, 403, 404, 429, 503])  # none of them has to be about everybody
def test_a_conversation_that_cannot_go_on_does_not_keep_newer_letters_waiting(home, status):
    def model(*args, messages, **kwargs):
        if "poisoned" in messages[0]["text"].split("## Unread Messages")[-1]:
            if len(messages) == 1:
                return tool("list_notes")
            raise ProviderError("not this one", status=status)
        return answer(messages=messages)

    home.router.complete_with_failover.side_effect = model
    home.handle_creator_input("poisoned", wake_async=False)
    home.handle_creator_input("And how are you?", skip_wake=True)
    for _ in range(6):
        ten_minutes_later(home)
    assert letters_to_creator(home) == ["Here is my answer"]


def test_an_approval_survives_an_outage_after_the_first_step(home):
    item = home.approvals.create(being_id="primary", action_type="external_action", summary="Cancel the plan")
    home.approvals.decide(item["id"], approve=True)
    home.router.complete_with_failover.side_effect = [tool("list_notes"), OUTAGE, OUTAGE]
    assert not home.step_once()[0]["ok"]
    home.router.complete_with_failover = Mock(side_effect=answer)
    assert ten_minutes_later(home)[0]["ok"]
    assert "Cancel the plan" in conversation(home)[0]["text"]


def test_a_long_interruption_is_mentioned_once_with_the_present_time(home):
    home.router.complete_with_failover.side_effect = [tool("list_notes"), OFFLINE]
    home.handle_creator_input("Good evening", wake_async=False)
    with home.store.tx() as c:
        saved = json.loads(c.execute("SELECT resume_state FROM episodes").fetchone()[0])
        saved["at"] = "2026-01-01T20:00:00+00:00"
        c.execute("UPDATE episodes SET resume_state=?", (json.dumps(saved),))
    home.router.complete_with_failover.side_effect = OFFLINE
    ten_minutes_later(home)
    home.router.complete_with_failover = Mock(side_effect=answer)
    assert ten_minutes_later(home)[0]["ok"]
    notes = [m for m in conversation(home) if m["role"] == "user" and "interrupted" in m["text"]]
    assert len(notes) == 1 and time.strftime("%Y-", time.gmtime()) in notes[0]["text"]


def test_after_a_night_with_the_home_switched_off_she_knows_the_time(home):
    home.router.complete_with_failover.side_effect = [tool("list_notes"), KeyboardInterrupt]
    with pytest.raises(KeyboardInterrupt):  # the home is stopped in the middle of the conversation
        home.handle_creator_input("Wake me at seven", wake_async=False)
    with home.store.tx() as c:
        saved = json.loads(c.execute("SELECT resume_state FROM episodes").fetchone()[0])
        c.execute("UPDATE episodes SET resume_state=?", (json.dumps({**saved, "at": "2026-01-01T22:00:00+00:00"}),))
    home.router.complete_with_failover = Mock(side_effect=answer)
    home.start_daemon()
    ten_minutes_later(home)
    assert "You were interrupted here for" in conversation(home)[-3]["text"] and letters_to_creator(home) == ["Here is my answer"]
    assert json.loads(home.store.query_one("SELECT resume_state FROM episodes")["resume_state"])["at"] > "2026-01-02"


def test_an_outage_leaves_no_copies_of_her_prompt(home):
    home.router.complete_with_failover.side_effect = OFFLINE
    home.handle_creator_input("Hello", wake_async=False)
    for _ in range(3):
        ten_minutes_later(home)
    rows = home.store.query("SELECT system_prompt, messages FROM episodes")
    assert len(rows) == 4 and not any(row["system_prompt"] for row in rows) and all("Hello" in row["messages"] for row in rows)


# ---- An approved request ----

def test_an_approved_request_comes_back_with_all_its_details(home):
    summary = ("Cancel the old hosting plan at Example Host before the renewal on 30 December, "
               "and keep the domain example.org registered there")
    asked = execute_tool(context(home), "request_approval", {
        "action_type": "external_action", "summary": summary, "payload": {"plan": "VPS-4471-B", "keep": "example.org"}})
    assert "#1" in asked
    home.approvals.decide(1, approve=True, note="Go ahead, but not before Monday")
    assert home.step_once()[0]["ok"]
    first = conversation(home)[0]["text"]
    assert summary in first and "VPS-4471-B" in first and "not before Monday" in first


def test_several_decisions_fit_into_one_waking(home):
    home.email_channel.send_approved_email = Mock(return_value={"ok": True, "to": "a@example.org", "subject": "Hi"})
    for i in range(4):
        home.approvals.create(being_id="primary", action_type="send_email", summary=f"Write to person {i}",
                              payload={"to": f"p{i}@example.org", "subject": f"Hello {i}", "body": "A sentence. " * 80})
        home.approvals.decide(i + 1, approve=True)
    assert home.step_once()[0]["ok"] and home.step_once() == []
    assert all(f"p{i}@example.org" in conversation(home)[0]["text"] for i in range(4))


def test_a_large_request_is_cut_short_in_the_notice(home):
    steps = [f"Step {i}: move record {i} to the new server" for i in range(300)]
    execute_tool(context(home), "request_approval", {"action_type": "run_task", "summary": "Move the records", "payload": {"steps": steps}})
    home.approvals.decide(1, approve=True)
    assert home.step_once()[0]["ok"]
    first = conversation(home)[0]["text"]
    assert "Step 0:" in first and "get_approval(approval_id=1)" in first and len(first) < 6_000


def test_a_payload_sent_as_text_is_not_dropped(home):
    ctx = context(home)
    execute_tool(ctx, "request_approval", {"action_type": "other", "summary": "Order", "payload": '{"item": "lamp"}'})
    execute_tool(ctx, "request_approval", {"action_type": "other", "summary": "Order", "payload": "two lamps"})
    assert home.approvals.get(1)["payload"] == {"item": "lamp"}
    assert "two lamps" in home.approvals.format_payload_preview(home.approvals.get(2))


# ---- Models of companions ----

def test_a_new_companion_gets_the_models_of_the_one_who_invites_her(home):
    home.handle_creator_input("/model openai:chosen", wake_async=False)
    home.handle_creator_input("/model fallback unsloth:backup", wake_async=False)
    execute_tool(context(home), "create_being", {"proposed_name": "Nora", "wish": "Welcome"})
    nora = home.get_being("Nora")
    assert (nora["model"], nora["background_model"], nora["fallback_model"]) == ("openai:chosen", "", "unsloth:backup")
    execute_tool(context(home), "create_being", {"proposed_name": "Tess", "wish": "Hi", "model": "splash:other"})
    assert home.get_being("Tess")["model"] == "splash:other"


def test_a_role_that_the_inviting_one_has_switched_off_stays_off(home):
    home.set_model("unsloth:backup", role="fallback")
    home.handle_creator_input("/model fallback off", wake_async=False)
    execute_tool(context(home), "create_being", {"proposed_name": "Nora", "wish": "Welcome"})
    with closing(World(Config.load(home.config.home))) as reopened:
        assert reopened.config.fallback_model == "unsloth:backup" and not reopened.get_being("Nora")["fallback_model"]


def test_companions_of_an_older_home_keep_the_shared_models(home):
    older = create_being_record(home.store, name="Nora", kind="companion", parent_id="primary", model="openai:nora")["id"]
    cleared = create_being_record(home.store, name="Tess", kind="companion", parent_id="primary", model="openai:tess",
                                  fallback_model="unsloth:backup")["id"]
    home.set_model("off", role="fallback", being_id=cleared)
    home.config.background_model, home.config.fallback_model = "openai:shared", "unsloth:backup"
    home.config.save()
    with home.store.tx() as c:
        c.execute("DELETE FROM kv WHERE key='upgrade:shared_models'")
        c.execute("CREATE TRIGGER full BEFORE UPDATE OF background_model ON beings BEGIN SELECT RAISE(ABORT, 'database or disk is full'); END")
    with pytest.raises(sqlite3.Error, match="full"):  # the first start breaks off here. The next one took that for done, and she had no backup any more
        World(Config.load(home.config.home))
    with home.store.tx() as c:
        c.execute("DROP TRIGGER full")
    for _ in range(2):
        with closing(World(Config.load(home.config.home))) as reopened:
            assert reopened.get_being(older)["fallback_model"] == "unsloth:backup"
            assert reopened.get_being(older)["background_model"] == "openai:shared"
            assert reopened.get_being(cleared)["fallback_model"] == ""  # switched off on purpose


# ---- Requests that are turned away ----

@pytest.mark.parametrize("headers, expected", [
    ({"Origin": "http://other.example", "Content-Type": "application/json"}, 403),
    ({"Content-Type": "text/plain"}, 415),
])
def test_a_request_that_is_turned_away_ends_the_connection(home, headers, expected):
    server = create_server(home, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        body = b'{"text": "Hello"}'
        head = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        with socket.create_connection(server.server_address, timeout=5) as conn:
            conn.sendall(f"POST /api/message HTTP/1.1\r\nHost: 127.0.0.1\r\n{head}Content-Length: {len(body)}\r\n\r\n".encode())
            answer = b""
            while chunk := conn.recv(4096):  # ends only if the server hangs up; the body has not been read
                answer += chunk
        assert f" {expected} ".encode() in answer.split(b"\r\n")[0] and b"Connection: close" in answer
    finally:
        server.shutdown()
        server.server_close()


def test_a_client_that_is_still_sending_gets_to_see_why_it_is_turned_away(home):
    server = create_server(home, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        for _ in range(5):
            conn = http.client.HTTPConnection(*server.server_address, timeout=5)
            conn.request("POST", "/api/message", body=b"x" * 3_000_000, headers={"Content-Type": "text/plain"})
            response = conn.getresponse()
            assert response.status == 415 and "application/json" in json.loads(response.read())["error"]
            conn.close()
    finally:
        server.shutdown()
        server.server_close()


# ---- Pages that take their time ----

@pytest.fixture
def slow_page():
    class Slow(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            try:
                if self.path == "/headers":
                    self.wfile.write(b"HTTP/1.1 200 OK\r\n")
                else:
                    self.send_response(200)
                    self.send_header("Content-Length", "100000")
                    self.end_headers()
                while True:
                    self.wfile.write(b"X-Wait: 1\r\n" if self.path == "/headers" else b"x")
                    time.sleep(0.1)
            except OSError:
                pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("path", ["/headers", "/body"])
def test_a_page_that_trickles_does_not_hold_the_home(home, slow_page, path, monkeypatch):
    monkeypatch.setattr("anima.core.monitors.PAGE_SECONDS", 1.0)
    monitor = home.monitors.add_monitor(being_id="primary", name="Shop", kind="http", config={
        "url": slow_page + path, "allow_private": True, "must_contain": "in stock"})
    start = time.monotonic()
    home.step_once()
    assert time.monotonic() - start < 4
    row = home.store.query_one("SELECT last_checked_at, last_state FROM monitors WHERE id=?", (monitor["id"],))
    assert row["last_checked_at"] and "Content check incomplete" in json.loads(row["last_state"])["error"]
    assert not home.store.query("SELECT id FROM life_signals")  # half a page does not prove that a text is missing


def test_a_long_waking_does_not_hold_up_the_reminders_of_others(home, tmp_path):
    from datetime import datetime, timedelta, timezone
    start = datetime.now(timezone.utc) + timedelta(minutes=12)
    calendar = tmp_path / "me.ics"
    home.config.connectors_enabled, home.config.calendar_ics_paths = True, [str(calendar)]
    calendar.write_text("BEGIN:VCALENDAR\nEND:VCALENDAR\n")
    nora = create_being_record(home.store, name="Nora", kind="companion", parent_id="primary", model="openai:main")["id"]
    home.monitors.add_monitor(being_id="primary", kind="calendar", name="Calendar")
    with home.store.tx() as c:
        c.execute("UPDATE beings SET state=?, next_wake_at='2099-01-01T00:00:00+00:00', wake_requested_at=NULL", (json.dumps({"birth_done": True}),))
        c.execute("UPDATE beings SET next_wake_at='2001-01-01T00:00:00+00:00' WHERE id=?", (nora,))
    working, told, order = threading.Event(), threading.Event(), []

    def model(*args, system, messages, **kwargs):
        order.append("Nora" if "Nora" in system.split("# Your Self (")[1][:200] else "Mica")
        if order[-1] == "Nora":
            working.set()
            assert told.wait(15)  # she goes on working until Mica has heard of the meeting
        elif "Dentist" in messages[0]["text"]:
            order.append("told")
            told.set()
        return tool("sleep", summary="Done", wake_in_hours=8)

    home.router.complete_with_failover.side_effect = model
    home.start_background(interval=0.05)
    home._network_from = 0.0  # also on a computer that has just started
    assert working.wait(10)
    calendar.write_text(f"BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:1\nSUMMARY:Dentist\nDTSTART:{start:%Y%m%dT%H%M%SZ}\nEND:VEVENT\nEND:VCALENDAR\n")
    with home.store.tx() as c:
        c.execute("UPDATE monitors SET last_checked_at=NULL")
    assert told.wait(10), "the reminder has waited for Nora"
    assert order == ["Nora", "Mica", "told"]


def test_a_home_that_stops_waits_for_a_waking_that_is_about_to_end(home):
    with home.store.tx() as c:
        c.execute("UPDATE beings SET state=?, next_wake_at='2001-01-01T00:00:00+00:00'", (json.dumps({"birth_done": True}),))
    thinking = threading.Event()

    def model(*args, **kwargs):
        thinking.set()
        time.sleep(0.4)
        return tool("sleep", summary="Done", wake_in_hours=8)

    home.router.complete_with_failover.side_effect = model
    home.start_background(interval=0.05)
    home._network_from = 0.0
    assert thinking.wait(10)
    home.stop_background()
    assert not home._waker.is_alive() and home.store.query_one("SELECT status FROM episodes")["status"] == "done"
