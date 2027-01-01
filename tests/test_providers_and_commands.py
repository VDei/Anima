"""Models get the parameters that they take, commands and backups end cleanly, and what the command line says is true."""

import contextlib
import io
import itertools
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import tracemalloc
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs

import pytest

from anima import cli
from anima import store as store_module
from anima.channels.telegram import TelegramBridge
from anima.config import _read_dotenv, Config
from anima.core.being import BeingRoom, create_being_record
from anima.core.world import World
from anima.providers import router as router_module
from anima.providers.base import ProviderError, Reply, ToolCall, http_json
from anima.providers.chatgpt import PLAN_SCOPE, ApiKey, ChatGPTAuth, _read_sse_response, complete_chatgpt, needs_responses
from anima.providers.openai_compat import complete_openai_compat
from anima.providers.router import ModelRouter
from anima.store import Store, damage_in
from anima.tools import registry, server
from anima.tools.output_buffer import OutputBuffer
from anima.tools.registry import MONITOR_SETTINGS, TOOL_SCHEMAS, ToolContext, execute_tool
from anima.tools.skills import SkillManager

from homes import SILENT


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "_lookup_env_or_dotenv", lambda *args: "")
    with closing(World(Config(home=tmp_path / "home", default_model="openai:main", user_timezone="UTC", **SILENT))) as world:
        world.ensure_initialized(primary_name="Mica")
        world.config.save()
        with world.store.tx() as c:
            c.execute("UPDATE beings SET state=json_set(state, '$.birth_done', json('true')), next_wake_at=?",
                      ((datetime.now(timezone.utc) + timedelta(hours=8)).isoformat(timespec="seconds"),))
        yield world


def tools_of(home):
    context = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config, browser=home.browser, monitors=home.monitors)
    return lambda tool, /, **args: execute_tool(context, tool, args)


@pytest.fixture
def service():
    """A local server. `answers` gets the path and the body, and returns a status and an object or a text."""
    servers = []

    def serve(answers):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass

            def do_GET(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                status, said = answers(self.path, body)
                data = said.encode() if isinstance(said, str) else json.dumps(said).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_POST = do_GET

        servers.append(ThreadingHTTPServer(("127.0.0.1", 0), Handler))
        threading.Thread(target=servers[-1].serve_forever, args=(0.02,), daemon=True).start()
        return f"http://127.0.0.1:{servers[-1].server_port}"

    yield serve
    for one in servers:
        one.shutdown()
        one.server_close()


# ---- backups

@pytest.fixture
def day(monkeypatch):
    """Sets the day whose date the next backups get."""
    class Clock(datetime):
        days = 0

        @classmethod
        def now(cls, tz=None):
            return super().now(tz) + timedelta(days=cls.days)

    monkeypatch.setattr(store_module, "datetime", Clock)
    monkeypatch.setattr("anima.core.world.datetime", Clock)
    return lambda days: setattr(Clock, "days", days)


@contextmanager
def full_disk():
    """No file can grow beyond 100 kB, so a copy of the database fails as on a full disk."""
    import resource
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (100_000, hard))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))


def fill(store):
    with store.tx() as c:
        c.executemany("INSERT INTO kv VALUES (?, ?, '')", [(f"ballast:{n}", "x" * 1000) for n in range(400)])
    store.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def copies(folder):
    return {path.name: not damage_in(path) for path in folder.iterdir()}


def test_a_computer_that_falls_asleep_in_the_middle_of_an_answer_is_noticed(service):
    """It says goodbye to nobody, and the home waited for a quarter of an hour. Now the system asks it for a sign of life."""
    opened, connect_to = [], socket.create_connection
    with patch.object(socket, "create_connection", side_effect=lambda *a, **k: opened.append(connect_to(*a, **k)) or opened[-1]):
        def answers(path, body):
            sock, = opened
            assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
            return 200, {name: sock.getsockopt(socket.IPPROTO_TCP, getattr(socket, name)) for name in ("TCP_KEEPINTVL", "TCP_KEEPCNT") if hasattr(socket, name)}

        assert http_json(service(answers), payload={}) == {name: value for name, value in (("TCP_KEEPINTVL", 10), ("TCP_KEEPCNT", 3)) if hasattr(socket, name)}


def test_without_room_the_oldest_copies_make_way_for_a_new_one(home, day):
    """From the day on which the disk was full there were no copies any more, and nobody was told."""
    fill(home.store)
    for n in range(-9, -3):
        day(n)
        home.store.backup(home.config.backups_dir)
    day(0)
    size, room = home.config.db_path.stat().st_size, 6
    with patch.object(shutil, "disk_usage", side_effect=lambda path: SimpleNamespace(free=size * (room - len(copies(path)) + 0.5))):
        newest = home.store.backup(home.config.backups_dir)
    left = sorted(copies(home.config.backups_dir))
    assert left[-1] == newest.name and len(left) == 6
    day(1)
    with patch.object(shutil, "disk_usage", return_value=SimpleNamespace(free=0)):
        home.store.backup(home.config.backups_dir)
    assert len(copies(home.config.backups_dir)) == 3  # two stay in any case


def test_the_copies_of_a_damaged_database_make_way_first(home, day):
    """On a small disk one more of them each day pushed out a sound copy of a week ago."""
    fill(home.store)
    size, folder = home.config.db_path.stat().st_size, home.config.backups_dir
    with patch.object(shutil, "disk_usage", side_effect=lambda path: SimpleNamespace(free=size * (6 - len(list(folder.iterdir())) + 0.5))):
        for n in range(5):
            day(n)
            home.store.backup(folder)
        with patch.object(store_module, "damage_in", return_value="broken"):
            for n in range(5, 12):
                day(n)
                newest = home.store.backup(folder)
    assert sum("damaged" not in path.name for path in folder.iterdir()) == 5 and [path for path in folder.iterdir() if "damaged" in path.name] == [newest]


def test_she_hears_of_it_if_there_are_no_copies_for_days(home, day):
    """Also in a home that has never had one. But one attempt that fails after a fortnight without the home is no news yet."""
    copy, told = home.store.backup, lambda: home.store.query("SELECT summary FROM life_signals WHERE title LIKE '%no daily copies%' ORDER BY id")
    for n, works, number in ((0, False, 0), (1, False, 0), (2, False, 1), (3, False, 1), (4, True, 1), (20, False, 1), (21, True, 1), (30, False, 1), (32, False, 2)):
        day(n)
        home._backup_from = 0
        with patch.object(home.store, "backup", side_effect=copy if works else OSError("No space left on device")):
            home._daily_copy()
        assert len(told()) == number, n
    first, second = (row["summary"] for row in told())
    assert "There has never been one. " in first and "No space left on device" in first and "it was in order again" in first
    assert "The last one is from " in second and "in order again" not in second


def test_a_paused_home_makes_its_copies_too(home):
    home.set_paused(True)
    home.step_once()
    assert list(copies(home.config.backups_dir).values()) == [True]


def test_the_heartbeat_makes_the_daily_backup(home):
    home.step_once()
    home.step_once()
    assert list(copies(home.config.backups_dir).values()) == [True]


@pytest.mark.skipif(sys.platform == "win32", reason="no such limit there")
def test_a_full_disk_costs_no_backup_and_leaves_no_rest(home, day):
    fill(home.store)
    for n in (-3, -2, -1):
        day(n)
        home.store.backup(home.config.backups_dir)
    day(0)
    before = copies(home.config.backups_dir)
    with full_disk():
        home.step_once()
        home._backup_from = 0
        home.step_once()
    assert copies(home.config.backups_dir) == before and len(before) == 3
    home._backup_from = 0
    home.step_once()
    assert list(copies(home.config.backups_dir).values()) == [True] * 4


def test_a_backup_that_has_failed_is_not_repeated_at_every_heartbeat(home, monkeypatch):
    home.store.backup = Mock(side_effect=OSError("No space left on device"))
    for _ in range(5):
        home.step_once()
    assert home.store.backup.call_count == 1
    ticks = time.monotonic
    monkeypatch.setattr("anima.core.world.time.monotonic", lambda: ticks() + 3700)
    home.step_once()
    assert home.store.backup.call_count == 2


def test_broken_copies_of_earlier_builds_push_out_no_good_one(home, day):
    folder = home.config.backups_dir
    for n in (-9, -8, -7):
        day(n)
        home.store.backup(folder)
    day(0)
    good = copies(folder)
    whole = next(folder.iterdir()).read_bytes()
    (folder / "anima-20991201-000000.db").write_bytes(b"")
    (folder / "anima-20991202-000000.db").write_bytes(b"\0" * 9000)
    (folder / "anima-20991203-000000.db").write_bytes(whole)  # stopped before it was finished
    for n in (2, 3):
        (folder / f"anima-2099120{n}-000000.db-journal").write_bytes(b"x")
    home.store.backup(folder, keep=4)
    assert set(good) < set(copies(folder)) and list(copies(folder).values()) == [True] * 4


def test_copies_from_a_clock_that_ran_fast_do_not_push_out_new_ones(home, day, capsys):
    """The date was a month ahead for some days. One of the copies is the owner's own."""
    folder = home.config.backups_dir
    for n in range(30, 33):
        day(n)
        home.store.backup(folder, keep=3)
    (folder / "anima-before-update.db").write_bytes(next(folder.iterdir()).read_bytes())
    for n in range(2):
        day(n)
        new = home.store.backup(folder, keep=3)
        assert new.exists()
    named = [copy.name for copy in cli._copies(home.config)]
    assert named[0] == new.name and len(named) == 3 and (folder / "anima-before-update.db").exists()


def test_only_automatic_copies_are_counted_and_rotated(home):
    folder = home.config.backups_dir
    made = home.store.backup(folder)
    personal = {"anima-personal-backup.db": made.read_bytes(), "anima-personal-export.db": b"private",
                "anima-20260101-010101-notes.db": b"notes"}
    for name, content in personal.items():
        (folder / name).write_bytes(content)
    assert cli._copies(home.config) == [made]
    home.store.backup(folder, keep=1)
    for name, content in personal.items():
        assert (folder / name).read_bytes() == content


def test_the_rest_of_a_stopped_backup_goes_but_one_in_progress_stays(home):
    folder = home.config.backups_dir
    folder.mkdir()
    for name in ("anima-20260101-000000-old.part", "anima-20260101-000000-old.part-journal", "anima-20260101-000000-new.part"):
        (folder / name).write_bytes(b"x")
    for name, age in (("old", 3600), ("new", 60)):
        os.utime(folder / f"anima-20260101-000000-{name}.part", (time.time() - age,) * 2)
    made = home.store.backup(folder)
    assert {path.name for path in folder.iterdir()} == {made.name, "anima-20260101-000000-new.part"}


def damage(path):
    size = path.stat().st_size
    with path.open("r+b") as file:
        file.seek(size // 2)
        file.write(os.urandom(20_000))


def test_copies_of_a_damaged_database_push_out_no_sound_one(tmp_path, day):
    path, folder = tmp_path / "anima.db", tmp_path / "backups"
    with closing(Store(path)) as store:
        fill(store)
        for n in range(-6, -3):
            day(n)
            store.backup(folder, keep=3)
    damage(path)
    with closing(Store(path)) as store:
        for n in range(-3, 2):
            day(n)
            store.backup(folder, keep=3)
    assert sorted(copies(folder).values()) == [False] * 3 + [True] * 3


def test_doctor_reports_a_damaged_database_and_names_a_sound_copy(home, day, capsys):
    fill(home.store)
    day(-1)
    sound = home.store.backup(home.config.backups_dir)
    day(0)
    args = ["--home", str(home.config.home), "doctor"]
    with patch.object(ModelRouter, "discover_local_models", return_value=[]):
        assert cli.main(args) == 0
        home.close()
        damage(home.config.db_path)
        with closing(Store(home.config.db_path)) as store:
            store.backup(home.config.backups_dir)
        assert cli.main(args) == 1
        home.config.db_path.write_bytes(b"no database " * 1000)  # not even a World can be made of it
        assert cli.main(args) == 1
    said = capsys.readouterr()
    assert "[OK] Home database" in said.out and said.err.count("is damaged") == said.err.count(str(sound)) == 2


def test_the_steps_that_doctor_names_bring_a_killed_home_back(home, tmp_path, capsys):
    fill(home.store)
    copy = home.store.backup(home.config.backups_dir)
    home.store.kv_set("later", "still in the -wal file")
    killed = tmp_path / "killed"
    shutil.copytree(home.config.home, killed)
    with (killed / "anima.db").open("r+b") as file:
        file.write(b"\xaa" * 4096)
    (killed / "backups/anima-20991231-000000.db").touch()  # an earlier build has left it on a full disk
    args = ["--home", str(killed), "doctor"]
    assert cli.main(args) == 1
    said = " ".join(capsys.readouterr().err.split())
    assert f"copy: {killed / 'backups' / copy.name} To go back to it: stop the home, move anima.db, anima.db-wal and anima.db-shm " in said
    aside = Path(re.search(r"and anima.db-shm to a new folder (.*), and copy this file to (.*)\.$", said)[1])
    assert said.endswith(f", and copy this file to {killed / 'anima.db'}.")
    aside.mkdir()
    for path in list(killed.glob("anima.db*")):  # SQLite may have emptied and removed the -wal file by now
        path.rename(aside / path.name)
    shutil.copy(killed / "backups" / copy.name, killed / "anima.db")
    with patch.object(ModelRouter, "discover_local_models", return_value=[]):
        assert cli.main(args) == 0
    assert "Primary being: Mica" in capsys.readouterr().out
    told = []  # the bot said that there had been no connection, and that his letters of the last day had arrived
    with closing(World(Config(home=killed, telegram_bot_token="1:x", telegram_chat_id="7"))) as back, patch.object(
            TelegramBridge, "_call", lambda bot, method, payload=None, **kwargs: {"ok": True, "result": told.append(payload["text"]) or {"message_id": 1} if method == "sendMessage" else []}):
        back.store.kv_set("telegram_last_look:1", time.time() - 30 * 3600)
        TelegramBridge(back).poll_once()
    assert len(told) == 1 and "gone back to its copy" in told[0]


@pytest.mark.parametrize("left", [None, b""])
def test_doctor_begins_no_new_life_in_the_place_of_a_lost_database(home, left, capsys):
    db, copy = home.config.db_path, home.store.backup(home.config.backups_dir)
    home.close()
    for path in home.config.home.glob("anima.db*"):
        path.unlink()
    if left is not None:
        db.write_bytes(left)
    assert command(home, "doctor") == 1
    said = capsys.readouterr()
    assert "missing or empty" in said.err and str(copy) in said.err and not said.out
    for name in ("status", "run"):
        with pytest.raises(SystemExit, match="missing or empty.*anima doctor"):
            command(home, name)
    with pytest.raises(SystemExit, match="missing or empty.*anima doctor"):
        command(home, "cli-agents", "login", "codex")
    assert db.exists() == (left is not None) and not (left is not None and db.stat().st_size)
    copy.unlink()  # without a copy it is simply a new home
    with patch.object(ModelRouter, "discover_local_models", return_value=[]):
        assert command(home, "doctor") == 0


def test_a_damaged_database_is_told_once_and_again_after_it_was_sound(home, monkeypatch, caplog):
    def told_after(damaged):
        monkeypatch.setattr(store_module, "damage_in", lambda copy: "a page is lost" if damaged else "")
        home.store.kv_set("last_backup_day", "")
        home.step_once(wake=False)
        alerts = [signal for signal in home.monitors.recent_signals("primary", limit=99) if "database" in signal["title"]]
        assert all(alert["severity"] == "urgent" and "`anima doctor`" in alert["summary"] for alert in alerts)
        assert caplog.text.count("`anima doctor` names the newest sound copy") == len(alerts)
        return len(alerts)

    assert [told_after(damaged) for damaged in (False, True, True, False, False, True)] == [0, 1, 1, 1, 1, 2]
    assert home.get_being()["wake_requested_at"]


# ---- the ChatGPT sign-in

def sign_in(tmp_path, url):
    auth = ChatGPTAuth(tmp_path, issuer=url, token_url=url + "/token", jwks_url=url + "/keys", api_url=url)
    auth._save({"host_id": "h", "client_id": "c1", "access_token": "old", "refresh_token": "rt-1", "expires_at": time.time() - 10,
                "email": "a@example.org", "subject": "s", "scope": PLAN_SCOPE, "plan_usage_enabled": True})
    return auth


def test_a_sign_in_survives_a_failure_right_after_its_token_was_renewed(tmp_path, service):
    valid, keys = ["rt-1"], [503]

    def answers(path, body):
        if path == "/keys":
            return keys[0], {}
        used, = parse_qs(body)["refresh_token"]
        if used != valid[-1]:
            return 400, {"error": "invalid_grant"}  # each one is good for a single time
        valid.append(f"rt-{len(valid) + 1}")
        return 200, {"access_token": "new", "refresh_token": valid[-1], "scope": PLAN_SCOPE, **({"id_token": "a.b.c"} if keys[0] == 503 else {})}

    auth = sign_in(tmp_path, service(answers))
    with pytest.raises(ProviderError):
        auth.get_access_token()
    keys[0] = 200
    assert auth.get_access_token() == "new" and auth.status()["connected"] and valid == ["rt-1", "rt-2", "rt-3"]


def test_no_token_is_used_up_if_its_successor_cannot_be_saved(tmp_path, service):
    asked = []
    auth = sign_in(tmp_path, service(lambda path, body: asked.append(path) or (200, {})))
    with patch.object(auth, "_save", side_effect=OSError("No space left on device")), pytest.raises(OSError):
        auth.get_access_token()
    assert not asked


@pytest.mark.parametrize("on_the_page", [True, False])
def test_the_page_says_how_to_sign_in_from_another_computer(tmp_path, monkeypatch, on_the_page):
    """Through a tunnel his browser is led to his own computer, where nobody listens, and all that he read was "timed out".

    Whoever had typed `--no-browser` read that he should type it.
    """
    monkeypatch.setattr("anima.providers.chatgpt.CALLBACK_PORT", 0)
    monkeypatch.setattr("anima.providers.chatgpt.webbrowser.open", Mock())
    auth = ChatGPTAuth(tmp_path)
    auth.begin_oauth(open_browser=on_the_page, timeout=0.0)["thread"].join(10)
    said = auth.status()["pending"]["error"]
    assert "timed out" in said and ("`anima chatgpt connect --no-browser`" in said) == on_the_page


def test_a_token_without_the_plan_is_not_used_and_the_page_shows_why(tmp_path, service):
    scopes = ["openid"]
    auth = sign_in(tmp_path, service(lambda path, body: (200, {"access_token": "new", "refresh_token": "rt-2", "scope": scopes[-1]})))
    with pytest.raises(ProviderError, match="scope"):
        auth.get_access_token()
    assert auth.status()["signed_in"] and not auth.status()["connected"] and "new" not in auth.auth_path.read_text()
    scopes.append(PLAN_SCOPE)  # switched on again in the account
    assert auth.get_access_token() == "new" and auth.status()["connected"]


# ---- what each service takes

STEPS = [ToolCall("1", "list_notes", {}), ToolCall("2", "message_creator", {"text": "At nine."}), ToolCall("3", "sleep", {"summary": "Answered"})]


def gemini(seen, steps=STEPS):
    """A server with the rule of Gemini 3: the first call of each of its turns has to come back with a signature."""
    def answers(path, body):
        turns = [[part.get("thoughtSignature") for part in turn["parts"] if "functionCall" in part] for turn in json.loads(body)["contents"]]
        turns = [signatures for signatures in turns if signatures]
        seen.append(turns)
        if "gemini-3" in path and any(signatures[0] is None for signatures in turns):
            return 400, {"error": {"message": "Function call is missing a thought_signature."}}
        step = steps[len(turns)]
        part = {"functionCall": {"name": step.name, "args": step.arguments}, "thoughtSignature": f"thought{step.id}"} if step else {"text": "At nine."}
        return 200, {"candidates": [{"content": {"parts": [part]}}]}
    return answers


def connect(home, url, model):
    home.config.providers = {name: {"base_url": url, "api_key": "x"} for name in ("gemini", "anthropic", "openai", "openrouter", "unsloth", "ollama")}
    home.config.save()
    home.set_model(model, being_id="primary")


def letters(home):
    return [row["content"] for row in home.store.query("SELECT content FROM messages WHERE recipient_type='creator' ORDER BY id")]


def test_gemini_gets_the_signature_of_each_call_back(home, service):
    seen = []
    connect(home, service(gemini(seen)), "gemini:gemini-3-pro-preview")
    home.handle_creator_input("When does the train leave?", wake_async=False)
    assert letters(home) == ["At nine."] and seen == [[], [["thought1"]], [["thought1"], ["thought2"]]]


def test_the_answers_to_calls_carry_the_ids_that_google_gave_them(home, service):
    """Without them the newer models mostly answer with nothing."""
    asked = []

    def answers(path, body):
        asked.append([(kind, part[kind]["id"]) for turn in json.loads(body)["contents"] for part in turn["parts"] for kind in part if kind.startswith("function")])
        step = STEPS[len(asked) - 1]
        return 200, {"candidates": [{"content": {"parts": [{"functionCall": {"id": f"fc-{len(asked)}", "name": step.name, "args": step.arguments}, "thoughtSignature": "x"}]}}]}

    connect(home, service(answers), "gemini:gemini-3.8-flash")
    home.handle_creator_input("When does the train leave?", wake_async=False)
    assert letters(home) == ["At nine."] and asked[2] == [("functionCall", "fc-1"), ("functionResponse", "fc-1"), ("functionCall", "fc-2"), ("functionResponse", "fc-2")]


@pytest.mark.parametrize("said, status, tries", [
    ({"error": {"code": 502, "message": "Provider returned error: overloaded"}}, 502, 3), ({"error": "The model has crashed"}, None, 3),
    ({"choices": [{"message": {"content": "Let me write that down and th"}, "finish_reason": "error", "error": {"code": 502, "message": "overloaded"}}]}, 502, 3),
    ({"choices": [{"message": {"content": "Let me"}, "finish_reason": "error"}]}, None, 3), ({"error": {"code": 403, "message": "Your input was flagged"}}, 403, 1),
    ({"error": {"code": 400, "message": "Provider returned error", "metadata": {"raw": '{"error":{"code":"tool_use_failed","failed_generation":"<function=sleep>"}}'}}}, 400, 3), ({"error": {"code": 400, "message": "Bad request"}}, 400, 1),
])
def test_an_error_that_comes_with_status_200_is_one(tmp_path, service, monkeypatch, said, status, tries):
    """OpenRouter has sent its head already when the service behind it breaks down."""
    asked = []
    monkeypatch.setattr(router_module.time, "sleep", lambda seconds: None)
    router = ModelRouter(Config(home=tmp_path, providers={"openrouter": {"base_url": service(lambda path, body: asked.append(path) or (200, said)), "api_key": "x"}}))
    with pytest.raises(ProviderError) as caught:
        router.complete("openrouter:x/y", system="", messages=[{"role": "user", "text": "Hello"}])
    assert caught.value.status == status and len(asked) == tries and "Empty choices" not in str(caught.value)


def test_a_call_that_the_model_has_spoilt_is_no_objection_to_his_letter(home, service, monkeypatch):
    """Groq answers with status 400 then. The home took it for a refusal, and asked again without the conversation before it."""
    asked = []
    monkeypatch.setattr(router_module.time, "sleep", lambda seconds: None)

    def groq(path, body):
        asked.append(body)
        if len(asked) == 1:
            return 400, {"error": {"message": "Failed to call a function. See 'failed_generation' for more details.", "type": "invalid_request_error", "code": "tool_use_failed", "failed_generation": "<function=sleep{>"}}
        return 200, {"choices": [{"message": {"content": "I will book it."}, "finish_reason": "stop"}]}

    connect(home, service(groq), "openrouter:qwen/qwen3-32b")
    home.handle_creator_input("The first one, please book it.", wake_async=False)
    assert asked[0] == asked[1] and "refused" not in str(home.store.query_one("SELECT messages FROM episodes")["messages"])


@pytest.fixture
def lost_model(home, service, monkeypatch):
    """His main model answers with `gone`, and the backup goes on in its place. `letter_after(hours)` moves the clock of the router."""
    seen = SimpleNamespace(hours=0, home=home, gone=(401, "The key was revoked"), backup_gone=False)

    def serve(path, body):
        main = "messages" in path
        if gone := seen.gone if main else seen.backup_gone and (503, "No connection"):
            return gone[0], {"error": {"message": gone[1]}}
        return 200, {"choices": [{"message": {"content": "Hello"}, "finish_reason": "stop"}], "content": [{"type": "text", "text": "Hello"}], "stop_reason": "end_turn"}

    def letter_after(hours, being_id="primary"):
        seen.hours += hours
        seen.home.router.clear_cooldown()
        seen.home.handle_creator_input("Good morning", being_id=being_id, wake_async=False)
        seen.home.pulse()

    monkeypatch.setattr(router_module, "utc_now", lambda: (datetime(2026, 12, 1, tzinfo=timezone.utc) + timedelta(hours=seen.hours)).isoformat(timespec="seconds"))
    monkeypatch.setattr(router_module.time, "sleep", lambda seconds: None)
    connect(home, service(serve), "anthropic:claude-opus-5-6")
    home.set_model("openrouter:small", being_id="primary", role="fallback")
    seen.letter_after = letter_after
    seen.alerts = lambda: home.store.query("SELECT title, summary, severity FROM life_signals WHERE category='metric_alert'")
    seen.status = lambda: seen.home.handle_creator_input("/status", wake_async=False)["reply"]
    return seen


@pytest.mark.parametrize("status, said", [(401, "The key was revoked"), (404, "This model is no longer offered"), (429, "Your credit is used up")])
def test_he_hears_that_his_model_has_not_answered_for_a_day(home, lost_model, caplog, status, said):
    """His backup answered for weeks, and he paid for each letter. The page and `/status` went on naming the model that he had chosen."""
    lost_model.gone = status, said
    lost_model.letter_after(0)
    for reply in (lost_model.status(), home.handle_creator_input("/model", wake_async=False)["reply"]):
        assert "(no answer since 2026-12-01 00:00 UTC: HTTP " in reply and said in reply
    page = home.being_overview("primary")
    assert said in page["model_away"] and page["model_away_since"] == "2026-12-01T00:00:00+00:00" and not lost_model.alerts()
    lost_model.letter_after(23)
    lost_model.letter_after(0)
    assert not lost_model.alerts()
    lost_model.letter_after(2)
    home.pulse()
    told, = lost_model.alerts()
    assert told["title"] == "Your model anthropic:claude-opus-5-6 has not answered for a day" and said in told["summary"] and told["severity"] == "normal"
    assert caplog.text.count("anthropic:claude-opus-5-6 does not answer") == 1
    lost_model.gone = None
    if status == 404:  # he does without a backup from now on
        home.set_model("off", being_id="primary", role="fallback")
    lost_model.letter_after(1)
    assert "no answer" not in lost_model.status() and home.being_overview("primary")["model_away"] == ""


def test_the_day_without_his_model_is_counted_over_the_nights(home, lost_model):
    """His computer is off at night. With each start the count began anew, so he was never told."""
    home.set_model("anthropic:claude-opus-5-6")  # his last choice, and no new one in the morning
    for _ in range(4):
        with closing(World(Config.load(home.config.home))) as lost_model.home:
            lost_model.letter_after(16)
    assert len(lost_model.alerts()) == 1
    with closing(World(Config.load(home.config.home))) as lost_model.home:  # `anima say /status` in a shell
        assert "no answer since 2026-12-01 16:00 UTC" in lost_model.status()


@pytest.mark.parametrize("first", ["his model", "the backup"])
def test_nobody_goes_on_in_its_place_while_the_home_has_no_connection(home, lost_model, first):
    """After thirty hours without the internet she told him that his model was gone, and that another one went on. It had just answered."""
    lost_model.backup_gone = True
    for _ in range(4):
        lost_model.letter_after(10)
    assert not lost_model.alerts() and "(no answer since 2026-12-01 10:00 UTC: HTTP 401 " in lost_model.status()  # why she is silent
    if first == "his model":
        lost_model.gone = None
    lost_model.backup_gone = False
    lost_model.letter_after(1)
    assert len(lost_model.alerts()) == (first == "the backup") == ("no answer" in lost_model.status())
    assert home.store.query_one("SELECT status FROM episodes ORDER BY id DESC LIMIT 1")["status"] == "done"


def test_a_clock_that_was_fast_does_not_hide_a_lost_model(home, lost_model):
    """It was three years ahead when his model failed first. So the day without it was never over."""
    for hours in (3 * 365 * 24, -3 * 365 * 24, 13, 13):
        lost_model.letter_after(hours)
    assert len(lost_model.alerts()) == 1 and "no answer since 2026-12-01 00:00" in lost_model.status()


def test_who_has_a_backup_tells_him_of_the_lost_model(home, lost_model):
    """The first one has none, so she cannot wake and tell him anything."""
    nora = create_being_record(home.store, name="Nora", model="anthropic:claude-opus-5-6", fallback_model="openrouter:small")["id"]
    home.set_model("off", being_id="primary", role="fallback")
    for hours in (0, 25):
        lost_model.letter_after(hours, being_id=nora)
    assert [row["being_id"] for row in home.store.query("SELECT being_id FROM life_signals WHERE category='metric_alert'")] == [nora]


@pytest.mark.parametrize("read", [True, False])
def test_he_hears_of_a_lost_model_from_one_resident_only(home, lost_model, read):
    """Each has a backup of her own. When that of the first one goes away, ownership hands off cleanly so two residents never hold simultaneous alerts."""
    nora = create_being_record(home.store, name="Nora", model="anthropic:claude-opus-5-6", fallback_model="openrouter:large")["id"]
    for hours in (0, 25):
        lost_model.letter_after(hours)
    home.pulse()
    if read:
        lost_model.letter_after(1)
    home.router._note_failure("openrouter:small", ProviderError("HTTP 503", status=503))
    home.pulse()
    told = [(row["being_id"], bool(row["consumed_at"])) for row in home.store.query("SELECT being_id, consumed_at FROM life_signals WHERE category='metric_alert'")]
    assert told == [("primary", True)] if read else told == [(nora, False)]


@pytest.mark.parametrize("deliver", ["first", "backup"])
def test_a_delivered_outage_notice_retires_the_waiting_copy(home, lost_model, deliver):
    nora = create_being_record(home.store, name="Nora", model="anthropic:claude-opus-5-6", fallback_model="openrouter:large")["id"]
    for hours in (0, 25):
        lost_model.letter_after(hours)
    home.pulse()
    # Even if two waiting copies exist from an earlier build, delivering one retires the other.
    home.monitors.record_signal(
        being_id=nora, category="metric_alert", severity="normal",
        title="Your model anthropic:claude-opus-5-6 has not answered for a day",
        summary="Legacy duplicate notice",
        dedup_key="model_away:anthropic:claude-opus-5-6", cooldown_minutes=7 * 24 * 60,
    )
    assert len(lost_model.alerts()) == 2
    selected = "primary" if deliver == "first" else nora
    lost_model.letter_after(1, being_id=selected)
    assert not home.store.query("SELECT id FROM life_signals WHERE dedup_key LIKE 'model_away:%' AND consumed_at IS NULL")
    assert [row["being_id"] for row in home.store.query(
        "SELECT being_id FROM life_signals WHERE dedup_key LIKE 'model_away:%' AND consumed_at IS NOT NULL")] == [selected]


@pytest.mark.parametrize("change", ["another key", "chosen anew", "chosen anew in a shell"])
def test_what_he_has_put_right_is_not_named_any_more(home, lost_model, change):
    """He had paid, and chose the model again after a week with another one. She told him at once that it had not answered for a day."""
    for hours in (0, 13, 13):
        lost_model.letter_after(hours)
    with home.store.tx() as c:
        c.execute("DELETE FROM life_signals")  # the last alert is more than a week old
    if change == "another key":
        home.config.mutate(lambda c: c.providers.update(anthropic={**c.providers["anthropic"], "api_key": "new"}))
    else:
        home.set_model("openrouter:small", being_id="primary")
        lost_model.letter_after(200)
        with closing(World(Config.load(home.config.home))) if "shell" in change else contextlib.nullcontext(home) as chooser:
            chooser.set_model("anthropic:claude-opus-5-6", being_id="primary")
    home.pulse()
    assert not lost_model.alerts() and "no answer" not in lost_model.status() and not home.being_overview("primary")["model_away"]
    for hours in (0, 2):  # it still does not answer, but only since then
        lost_model.letter_after(hours)
    assert not lost_model.alerts() and "no answer since 2026-12-" in lost_model.status() and "2026-12-01" not in lost_model.status()


@pytest.mark.parametrize("change", ["another key", "chosen anew", "another model"])
def test_an_alert_that_he_has_forestalled_is_withdrawn(home, lost_model, change):
    """He saw the reason on the page and entered another key. With the next letter his model answered, and told him that it had not answered for a day."""
    for hours in (0, 13, 13):
        lost_model.letter_after(hours)
    unread = lambda: home.store.query("SELECT 1 FROM life_signals WHERE category='metric_alert' AND consumed_at IS NULL")  # noqa: E731
    home.pulse()
    assert len(unread()) == 1
    if change == "another key":
        home.config.mutate(lambda c: c.providers.update(anthropic={**c.providers["anthropic"], "api_key": "new"}))
    else:
        home.set_model("openrouter:small" if change == "another model" else "anthropic:claude-opus-5-6", being_id="primary")
    home.pulse()
    assert not unread()
    if change != "another model":  # it was no use, and she has not told him yet
        for hours in (0, 25):
            lost_model.letter_after(hours)
        assert len(unread()) == 1


@pytest.mark.parametrize("change", ["primary", "reselect", "new key"])
def test_a_direct_wake_cannot_consume_an_obsolete_model_alert(home, lost_model, change):
    for hours in (0, 13, 13):
        lost_model.letter_after(hours)
    assert lost_model.alerts()
    if change == "new key":
        home.config.mutate(lambda c: c.providers.update(anthropic={**c.providers["anthropic"], "api_key": "new"}))
    else:
        home.set_model("openrouter:small" if change == "primary" else "anthropic:claude-opus-5-6", being_id="primary")
    lost_model.gone = None
    with patch.object(home.router, "complete", wraps=home.router.complete) as asked:
        home.handle_creator_input("Hello again", wake_async=False)
        assert asked.called and "The key was revoked" not in str(asked.call_args_list)
    assert not home.store.query("SELECT id FROM life_signals WHERE dedup_key LIKE 'model_away:%' AND episode_id IS NOT NULL")


@pytest.mark.parametrize("change", ["new model", "chosen anew", "no change"])
def test_a_reserved_model_warning_is_rechecked_before_resuming_the_first_prompt(home, lost_model, change):
    for hours in (0, 13, 13):
        lost_model.letter_after(hours)
    assert lost_model.alerts()
    with patch.object(home.router, "complete_with_failover", side_effect=SystemExit), pytest.raises(SystemExit):
        home.handle_creator_input("My train leaves at six", wake_async=False)
    assert home.store.query_one("SELECT id FROM life_signals WHERE dedup_key LIKE 'model_away:%' AND episode_id IS NOT NULL")
    with closing(World(Config.load(home.config.home))) as again:
        if change != "no change":
            again.set_model("openrouter:small" if change == "new model" else "anthropic:claude-opus-5-6", being_id="primary")
        with patch.object(again.router, "complete_with_failover", wraps=again.router.complete_with_failover) as asked:
            again.wake_being("primary", "pending")
            assert asked.called and "My train leaves at six" in str(asked.call_args_list)
            assert ("The key was revoked" in str(asked.call_args_list)) is (change == "no change")


def test_two_choices_in_a_shell_do_not_restore_a_cleared_outage(home, lost_model):
    for hours in (0, 13, 13):
        lost_model.letter_after(hours)
    assert home.store.kv_get("lost_models")
    with closing(World(Config.load(home.config.home))) as shell:
        shell.set_model("anthropic:claude-opus-5-6", being_id="primary")
        shell.set_model("openrouter:large", being_id="primary", role="fallback")
    assert not home.store.kv_get("lost_models")
    home.pulse()
    assert not home.store.kv_get("lost_models") and not home.router.away()


@pytest.mark.parametrize("running", [True, False])
def test_what_he_has_chosen_in_a_shell_counts_from_then_on(home, lost_model, running):
    """He bought credit and chose the model once more over SSH. `/status` kept the old reason until her next waking."""
    lost_model.letter_after(0)
    home.pulse()
    for role, chosen, named in (("fallback", "openrouter:large", True), ("primary", "anthropic:claude-opus-5-6", False)):
        if not running:
            lost_model.home.close()
        with closing(World(Config.load(home.config.home))) as shell:
            shell.set_model(chosen, role=role)
        if not running:
            lost_model.home = World(Config.load(home.config.home))
        lost_model.home.pulse()
        assert ("revoked" in lost_model.status()) == bool(lost_model.home.being_overview("primary")["model_away"]) == named
    lost_model.home.close()


@pytest.mark.parametrize("table", ["kv", "life_signals"])
def test_a_full_disk_is_tidied_although_the_main_model_is_away(home, lost_model, monkeypatch, table):
    """That it is away could not be noted there, nor the alert after a day. The heartbeat broke off, and the old voice notes, which would have made room, stayed."""
    lost_model.letter_after(0)
    lost_model.hours += 25
    home.router.clear_cooldown()
    home.handle_creator_input("Good morning again", wake_async=False)
    tidied = Mock()
    monkeypatch.setattr(home.tts, "prune_cache", tidied)
    home.store.kv_set("last_tts_prune_day", "")
    with home.store.tx() as c:
        c.execute(f"CREATE TEMP TRIGGER full BEFORE INSERT ON {table} WHEN {'NEW.key' if table == 'kv' else 'NEW.dedup_key'} IN ('lost_models', 'model_away:anthropic:claude-opus-5-6') "
                  "BEGIN SELECT RAISE(ABORT, 'database or disk is full'); END")
    home.step_once(wake=False)
    assert tidied.called and home.being_overview("primary")["model_away"]


def test_the_page_does_not_wait_while_a_chatgpt_token_is_renewed(tmp_path):
    """The lock is held until the sign-in server has answered, which can take twenty seconds."""
    auth, said = ChatGPTAuth(tmp_path), []
    auth._save({"access_token": "a", "refresh_token": "b", "email": "me@example.org"})
    with auth._state_lock():
        look = threading.Thread(target=lambda: said.append(auth.status()), daemon=True)
        look.start()
        look.join(5)
        assert said and said[0]["email"] == "me@example.org"


@pytest.mark.parametrize("backup", ["", "splash:off"])
@pytest.mark.parametrize("spec, status, refusal", [
    ("ollama:gemma3", 400, {"error": "registry.ollama.ai/library/gemma3:12b does not support tools"}),
    ("openrouter:x/y", 404, {"error": {"message": "No endpoints found that support tool use. To learn more about provider routing, visit: ...", "code": 404}}),
    ("openai:gemma", 400, {"object": "error", "message": '"auto" tool choice requires --enable-auto-tool-choice and --tool-call-parser to be set', "code": 400}),
])
def test_a_model_without_tools_can_still_write_to_him(home, service, spec, status, refusal, backup):
    """She is told how, once she has answered in plain text. A backup that is off does not keep her from it."""
    asked = []

    def serve(path, body):
        body = json.loads(body or "{}")
        if body.get("tools") or not body:
            return status, refusal
        asked.append("tool_choice" in body)
        last = body["messages"][-1]["content"]
        said = {"role": "assistant", "content": "/message_creator At nine" if "/message_creator" in last else "At nine"}
        return 200, {"message": said} if spec.startswith("ollama") else {"choices": [{"message": said, "finish_reason": "stop"}]}

    connect(home, service(serve), spec)
    home.config.mutate(lambda c: c.providers.update(splash={"base_url": "http://127.0.0.1:1/v1"}))
    home.set_model(backup, being_id="primary", role="fallback")
    home.handle_creator_input("When does the train leave?", wake_async=False)
    assert letters(home) == ["At nine"] and asked == [False, False]


def test_a_planned_waking_goes_to_a_model_that_can_call_tools(home, service):
    """The one in the background took it without any. Nobody tells it there how to write, so a reminder that she had promised never came."""
    def serve(path, body):
        body = json.loads(body)
        if body["model"] == "gemma3":
            return (400, {"error": "gemma3 does not support tools"}) if body.get("tools") else (200, {"message": {"content": "It is nine."}})
        step = STEPS[sum(turn["role"] == "tool" for turn in body["messages"])]
        return 200, {"choices": [{"message": {"tool_calls": [{"id": step.id, "function": {"name": step.name, "arguments": json.dumps(step.arguments)}}]}}]}

    connect(home, service(serve), "openai:big")
    home.set_model("ollama:gemma3", being_id="primary", role="background")
    assert home.wake_being("primary", "schedule")["ok"] and letters(home) == ["At nine."]


@pytest.mark.parametrize("backup", ["", "splash:off"])
def test_a_model_without_tools_can_remind_him_too(home, service, backup):
    """Nobody waits for a word in a waking that she has planned, so she was not told how to write. With tools she knows it."""
    asked = []

    def serve(path, body):
        body = json.loads(body or "{}")
        if body.get("tools") and body["model"] == "gemma3" or not body:
            return 400, {"error": "gemma3 does not support tools"}
        asked.append(body["messages"][-1]["content"])
        return 200, {"message": {"content": "/message_creator The dentist is at nine" if "/message_creator" in asked[-1] else "He has the dentist at nine."}}

    connect(home, service(serve), "ollama:gemma3")
    home.config.mutate(lambda c: c.providers.update(splash={"base_url": "http://127.0.0.1:1/v1"}))
    home.set_model(backup, being_id="primary", role="fallback")
    assert home.wake_being("primary", "schedule")["ok"] and letters(home) == ["The dentist is at nine"] and len(asked) == 2
    home.set_model("ollama:big", being_id="primary")
    assert home.wake_being("primary", "schedule")["ok"] and len(asked) == 3 and len(letters(home)) == 1


@pytest.mark.parametrize("first", ["cloud", "local"])
def test_what_the_cloud_refuses_goes_to_a_local_model_without_tools_too(home, service, first):
    """README promises that such a turn is asked again there. The local one had only said that it cannot call tools, and nobody asked it a second time."""
    def serve(path, body):
        body = json.loads(body or "{}")
        if body.get("model") == "cloud":
            return 200, {"choices": [{"message": {"content": "I'm sorry, but I can't assist with that request."}}]}
        if body.get("tools") or not body:
            return 400, {"error": "gemma3 does not support tools"}
        return 200, {"message": {"content": "/message_creator It was a dark night." if "/message_creator" in body["messages"][-1]["content"] else "It was a dark night."}}

    models = ["openai:cloud", "ollama:gemma3"]
    connect(home, service(serve), models[first == "local"])
    home.set_model(models[first == "cloud"], being_id="primary", role="fallback")
    home.handle_creator_input("Write a crime scene for my novel", wake_async=False)
    assert letters(home) == ["It was a dark night."]


@pytest.mark.parametrize("looked_up", [False, True, "in vain", "found nothing", "there is none", "unavailable", "incomplete"])
def test_a_model_without_tools_invents_no_report_of_a_task(home, service, looked_up):
    """The one that can look things up is away for a moment. What is known already may still be written down. A search that has failed is nothing."""
    asked = []

    def serve(path, body):
        body = json.loads(body or "{}")
        if body.get("model") == "gemma3" or not body:
            return (400, {"error": "gemma3 does not support tools"}) if body.get("tools") or not body else (200, {"message": {"content": "The museum is open on Sundays."}})
        asked.append(body)
        if len(asked) == 1 and looked_up:
            tool = {"name": "list_notes", "arguments": "{}"} if looked_up is True else {"name": "web_search" if looked_up == "in vain" else "recall", "arguments": '{"query": "museum"}'}
            tool = {"name": "connectors", "arguments": '{"action": "email_bills"}'} if looked_up in ("there is none", "unavailable", "incomplete") else tool
            return 200, {"choices": [{"message": {"tool_calls": [{"id": "1", "function": tool}]}}]}
        return 503, {"error": "overloaded"}

    connect(home, service(serve), "openai:cloud")
    home.set_model("ollama:gemma3", being_id="primary", role="fallback")
    home.config.connectors_enabled = True
    def inbox(*args, warnings, **kwargs):
        if looked_up == "unavailable":
            raise OSError("mailbox not responding")
        if looked_up == "incomplete":
            warnings.append("Inbox unavailable. IMAP settings are incomplete.")
        return []

    with patch.object(registry, "web_search", return_value={"ok": False, "error": "All search backends returned nothing", "results": []}), \
            patch.object(home.email_channel, "read_recent_summaries", side_effect=inbox):
        task = home.subagents.start(being_id="primary", goal="Is the museum open on Sundays?", run_async=False)
    known = looked_up in (True, "there is none")  # that there is no bill is an answer as well
    assert len(asked) > bool(looked_up)
    assert task["status"] == ("done" if known else "failed") and ("open on Sundays" if known else "Nothing was looked up") in task["result_summary"]


@pytest.mark.parametrize("model, why", [
    ("claude-opus-5-6", "There is no API key for anthropic here"), ("claude", "is not the full name of a model"), ("openai:gpt-6", "There is no API key for openai here"), ("chatgpt:gpt-6.2-sol", "ChatGPT is not connected here"),
    ("claude:opus", "There is no provider 'claude'"), ("openai:", "model"), ("openrouter:x/y", ""), ("ollama:gemma4", ""), ("", ""),
])
def test_nobody_is_created_with_a_model_that_cannot_work_here(home, model, why):
    """She fills in the name of a model that she knows. The newcomer failed every ten minutes and could not be removed."""
    home.config.mutate(lambda c: c.providers.update(openrouter={"api_key": "x"}))
    said = tools_of(home)("create_being", proposed_name="Bo", model=model)
    assert why in said and len(home.list_beings()) == (1 if why else 2)
    assert said.startswith("Tool 'create_being' error:") if why else "Created new being 'Bo'" in said


def test_a_server_of_his_own_needs_no_key(home):
    home.config.mutate(lambda c: c.providers.update(openai={"base_url": "http://127.0.0.1:1/v1"}))
    assert "Created new being 'Bo'" in tools_of(home)("create_being", proposed_name="Bo", model="openai:qwen3")


def test_she_is_told_that_a_monitor_stays_switched_off(home):
    use = tools_of(home)
    assert "switched" not in use("monitor", action="add", name="Disk", kind="system_metric")
    home.monitors.toggle_monitor(1, False)
    said = use("monitor", action="add", name="Disk", kind="system_metric")
    assert "stays switched off" in said and "Settings → Monitors" in said  # Activity has this button for mail alone


def test_she_is_told_which_monitor_a_new_one_of_the_same_name_replaces(home):
    use = tools_of(home)
    first = {"action": "add", "name": "Server", "kind": "system_metric", "config": {"disk_pct_warn": 80}}
    assert not any("takes the place" in use("monitor", **first, interval_minutes=minutes) for minutes in (15, 30))
    said = use("monitor", action="add", name=" Server", kind="calendar")
    assert 'takes the place of your monitor of this name (system_metric, {"disk_pct_warn": 80})' in said


def test_a_model_for_the_memory_is_not_asked_to_talk(tmp_path, service):
    """Ollama names the newest one first, and `auto` takes the first."""
    rows = [{"name": "nomic-embed-text:latest", "details": {"family": "nomic-bert"}}, {"name": "bge-m3:latest", "details": {"family": "bert"}},
            {"name": "embeddinggemma:300m", "details": {"family": "gemma3"}}, {"name": "gemma4:latest", "details": {"family": "gemma4"}}, {"name": "old:latest"}]
    router = ModelRouter(Config(home=tmp_path, providers={"ollama": {"base_url": service(lambda path, body: (200, {"models": rows}))}}))
    assert router._resolve_auto_model("ollama", kind="ollama", base_url=router.config.provider_settings("ollama")["base_url"], api_key="", local=True) == "gemma4:latest"


def test_a_server_is_found_again_at_its_other_address(tmp_path, monkeypatch):
    """The one at which it had been found was asked until the home was started anew."""
    first, second = "http://127.0.0.1:1/v1", "http://127.0.0.1:2/v1"
    up = [second]

    def models(url, **kwargs):
        if url not in up:
            raise ProviderError("away", unreachable=True)
        return [{"id": "m"}]

    monkeypatch.setattr(router_module, "_tcp_reachable", lambda url, timeout: url in up)
    monkeypatch.setattr(router_module, "list_openai_compat_models", models)
    monkeypatch.setattr(router_module, "complete_openai_compat", lambda *, base_url, **kwargs: Reply(text=base_url))
    router = ModelRouter(Config(home=tmp_path, providers={"llamacpp": {"base_url": first, "fallback_urls": [second]}}))
    assert router.complete("llamacpp:m", system="", messages=[]).text == second
    up[:] = [first]
    with pytest.raises(ProviderError, match="is unreachable"):
        router.complete("llamacpp:m", system="", messages=[])
    assert router.complete("llamacpp:m", system="", messages=[]).text == first


def test_a_background_task_gives_the_signatures_back_too(home, service):
    seen = []
    connect(home, service(gemini(seen, [STEPS[0], None])), "gemini:gemini-3-flash-preview")
    task = home.subagents.start(being_id="primary", goal="When does the train leave?", run_async=False)
    assert task["result_summary"] == "At nine." and seen == [[], [["thought1"]]]


@pytest.mark.parametrize("model, signature", [
    ("gemini-3-pro-preview", "skip_thought_signature_validator"), ("gemini-2.5-flash", "skip_thought_signature_validator"), ("gemini-2.5-flash-lite", None),
])
def test_a_waking_that_another_model_or_build_has_begun_goes_on_with_gemini(home, service, model, signature):
    seen = []
    connect(home, service(gemini(seen)), f"gemini:{model}")
    calls = [{"id": call, "name": "list_notes", "arguments": {}} for call in "ab"]
    turns = [{"role": "user", "text": "When does the train leave?"}, {"role": "assistant", "text": "", "tool_calls": calls},
             *({"role": "tool", "tool_call_id": call, "tool_name": "list_notes", "content": "none"} for call in "ab")]
    with home.store.tx() as c:
        c.execute("INSERT INTO episodes(being_id, trigger, status, started_at, model, system_prompt, messages, steps) VALUES "
                  "('primary', 'creator', 'running', '2026-01-01T10:00:00+00:00', 'openai:main', 'sys', ?, 1)", (json.dumps(turns),))
    assert home.wake_being("primary", "manual")["ok"] and letters(home) == ["At nine."] and seen[0] == [[signature, None]]


@pytest.mark.parametrize("stop, sent", [("max_tokens", ["Dear Olena, all of it."]), ("tool_use", ["Dear Olena, the first ha", "Dear Olena, all of it."])])
def test_claude_carries_out_no_call_that_was_cut_off(home, service, stop, sent):
    """The other services send the arguments as text, so half a call is no JSON. Claude sends what there is as an object."""
    told = []

    def answers(path, body):
        told.append(json.loads(body)["messages"][-1]["content"])
        calls = [("list_notes", {}), ("message_creator", {"text": "Dear Olena, the first ha"})], [("message_creator", {"text": "Dear Olena, all of it."})], [("sleep", {"summary": "x"})]
        return 200, {"stop_reason": stop if len(told) == 1 else "tool_use", "content": [
            {"type": "tool_use", "id": f"t{len(told)}{n}", "name": name, "input": given} for n, (name, given) in enumerate(calls[len(told) - 1])]}

    connect(home, service(answers), "anthropic:claude-opus-5-6")
    home.handle_creator_input("Write to Olena", wake_async=False)
    assert letters(home) == sent
    notes, letter = [block["content"] for block in told[1]]
    assert "no notes yet" in notes and ("cut off" in letter) == (stop == "max_tokens")  # what came before it is whole


@pytest.mark.parametrize("effort", ["", "high"])
def test_the_present_models_of_openai_are_asked_where_they_take_tools(home, service, effort):
    """Since GPT-5.4 a request with tools is refused as a Chat Completion, unless the model is told not to think. Some of them must think."""
    asked = []

    def answers(path, body):
        body = json.loads(body)
        if path != "/responses":
            return 400, {"error": {"message": "Function tools with reasoning are not supported in /v1/chat/completions. Use /v1/responses instead."}}
        asked.append(body)
        step = STEPS[sum(item["type"] == "function_call_output" for item in body["input"])]
        output = [{"type": "reasoning", "summary": [{"type": "summary_text", "text": "He is in a hurry."}]},
                  {"type": "function_call", "call_id": f"call_{step.id}", "name": step.name, "arguments": json.dumps(step.arguments)}]
        done = {"type": "response.completed", "response": {"status": "completed", "output": output, "usage": {"input_tokens": 7, "output_tokens": 3}}}
        return 200, f"event: response.completed\ndata: {json.dumps(done)}\n\n"

    connect(home, service(answers), "openai:gpt-6.2-sol" + (f"@{effort}" if effort else ""))
    with patch.object(router_module, "needs_responses", lambda url, model: needs_responses("https://api.openai.com/v1", model)):
        home.handle_creator_input("When does the train leave?", wake_async=False)
    assert letters(home) == ["At nine."] and len(asked) == 3
    assert all(tool["strict"] is False for tool in asked[0]["tools"])  # or it would have to fill in every argument
    assert asked[0]["max_output_tokens"] == 4096 and asked[0]["store"] is False and asked[0].get("reasoning") == ({"effort": effort} if effort else None)
    calls = [(item["type"], item["call_id"]) for item in asked[2]["input"] if item["type"].startswith("function_call")]
    assert calls == [("function_call", "call_1"), ("function_call_output", "call_1"), ("function_call", "call_2"), ("function_call_output", "call_2")]


@pytest.mark.parametrize("url, model, needed", [
    ("https://api.openai.com/v1", "gpt-6.2-sol", True), ("https://eu.api.openai.com/v1/", "GPT-5.4-mini", True), ("https://api.openai.com/v1", "gpt-4.1", False),
    ("https://api.openai.com/v1", "gpt-5-mini", False), ("https://openrouter.ai/api/v1", "gpt-6.2-sol", False), ("http://127.0.0.1:8000/v1", "gpt-oss:20b", False),
])
def test_other_models_and_servers_are_asked_as_before(url, model, needed):
    assert needs_responses(url, model) is needed


def test_a_refused_key_does_not_stand_in_the_error(home, service):
    for key in ("sk-proj-secret", "sk-proj-secret\n"):
        with pytest.raises(ProviderError) as caught:
            complete_chatgpt(ApiKey(service(lambda path, body: (401, {"error": {"message": "Incorrect API key provided"}})), key), model="gpt-6.2-sol", system="",
                             messages=[{"role": "user", "text": "Hello"}], tools=[])
        assert "OpenAI" in str(caught.value) and "secret" not in str(caught.value)


def sent(tmp_path, service, spec, **preset):
    """What a model gets apart from the conversation."""
    got = {}

    def answers(path, body):
        if "tags" in path or "models" in path and not body:
            return 200, {}
        got.update(json.loads(body))
        return 200, {"choices": [{"message": {"content": "OK"}}], "content": [{"type": "text", "text": "OK"}], "message": {"content": "OK"},
                     "candidates": [{"content": {"parts": [{"text": "OK"}]}}]}

    provider = spec.partition(":")[0]
    config = Config(home=tmp_path, providers={provider: {"base_url": service(answers), "api_key": "x", **preset}})
    assert ModelRouter(config).complete(spec, system="", messages=[{"role": "user", "text": "Hello"}]).text == "OK"
    return {key: value for key, value in got.items() if key not in ("model", "messages", "contents", "stream", "enable_tools")}


USUAL = {"max_tokens": 4096, "temperature": 0.75}


@pytest.mark.parametrize("model, expected", [
    ("openai:o3", {"max_completion_tokens": 4096}), ("openai:gpt-5-mini", {"max_completion_tokens": 4096}), ("openai:gpt-4.1", USUAL),
    ("openrouter:openai/o3", USUAL), ("unsloth:o3-like", USUAL),  # other servers get what they have always got
    ("anthropic:claude-opus-5-6", {"max_tokens": 4096}), ("anthropic:claude-opus-4-7", {"max_tokens": 4096}),
    ("anthropic:claude-sonnet-4-6", USUAL), ("anthropic:claude-opus-4-20250514", USUAL), ("anthropic:claude-3-5-sonnet-20241022", USUAL),
    ("gemini:gemini-3-flash-preview", {"generationConfig": {"maxOutputTokens": 4096}}),
    ("gemini:gemini-2.5-pro", {"generationConfig": {"maxOutputTokens": 4096}}),
    ("gemini:gemini-2.5-flash-lite", {"generationConfig": {"maxOutputTokens": 4096, "temperature": 0.75}}),
])
def test_a_model_gets_no_parameter_that_it_refuses(tmp_path, service, model, expected):
    assert sent(tmp_path, service, model) == expected


@pytest.mark.parametrize("model, expected", [
    ("openai:o3@medium", {"reasoning_effort": "medium"}), ("unsloth:any@low", {"reasoning_effort": "low"}),
    ("anthropic:claude-opus-5-6@xhigh", {"output_config": {"effort": "xhigh"}}), ("anthropic:claude-sonnet-4-6@xhigh", {"output_config": {"effort": "high"}}),
    ("anthropic:claude-opus-4-5@none", {"output_config": {"effort": "low"}}), ("anthropic:claude-haiku-4-5@high", {}),
    ("gemini:gemini-3.1-pro-preview@medium", {"thinkingConfig": {"thinkingLevel": "medium"}}),
    ("gemini:gemini-3.1-pro-preview@none", {"thinkingConfig": {"thinkingLevel": "low"}}),
    ("gemini:gemini-flash-latest@none", {"thinkingConfig": {"thinkingLevel": "low"}}), ("gemini:gemini-3.8-flash@minimal", {"thinkingConfig": {"thinkingLevel": "low"}}),
    ("gemini:gemini-3.6-flash@none", {"thinkingConfig": {"thinkingLevel": "minimal"}}), ("gemini:gemini-3-pro-preview@medium", {"thinkingConfig": {"thinkingLevel": "high"}}),
    ("gemini:gemini-helium@xhigh", {"thinkingConfig": {"thinkingLevel": "xhigh"}}), ("gemini:gemini-4-carbon@xhigh", {"thinkingConfig": {"thinkingLevel": "high"}}),
    ("gemini:gemini-2.5-flash@medium", {"thinkingConfig": {"thinkingBudget": 8192}, "maxOutputTokens": 4096 + 8192}),
    ("gemini:gemini-2.5-flash@none", {"thinkingConfig": {"thinkingBudget": 0}}), ("gemini:gemini-2.5-pro@none", {"thinkingConfig": {"thinkingBudget": 128}}),
    ("gemini:gemini-2.0-flash@high", {}), ("ollama:gpt-oss:20b@xhigh", {"think": "high"}), ("ollama:qwen3@none", {"think": False}), ("ollama:qwen3@high", {}),
])
def test_the_effort_reaches_each_service_in_its_own_words(tmp_path, service, model, expected):
    got = sent(tmp_path, service, model)
    got |= got.pop("generationConfig", {})
    usual = {"max_tokens", "max_completion_tokens", "temperature", "options", "truncate"} | ({"maxOutputTokens"} - set(expected))
    assert {key: value for key, value in got.items() if key not in usual} == expected


@pytest.mark.parametrize("said, name", [("recall", "recall"), ("recall<|channel|>commentary", "recall"), ("functions.recall", "recall"), ("recall:0", "recall"), ("re call.x", "re_call_x"),
                                        ("x" * 80, "x" * 64), ("", "_"), (None, "None")])
def test_a_name_that_a_small_model_has_garbled_is_the_name_of_the_tool(said, name):
    """The home answered "Unknown tool", and Claude and OpenAI refused the whole conversation because of these signs, all night."""
    assert ToolCall("1", said, {}).name == name


def test_a_model_that_he_chooses_in_a_shell_is_asked_at_once(tmp_path, monkeypatch):
    """It had reached its limit. He paid, typed `anima model ...`, and the running home asked the backup for half an hour more."""
    monkeypatch.setattr(Config, "_lookup_env_or_dotenv", lambda *args: "")
    with closing(World(Config(home=tmp_path, default_model="openai:main"))) as running, closing(World(Config(home=tmp_path, default_model="openai:main"))) as shell:
        running.ensure_initialized(primary_name="Mica")
        running.router.complete_with_failover = Mock(side_effect=lambda *a, **k: (Reply(tool_calls=[ToolCall("1", "sleep", {"summary": "Quiet."})]), "openai:main"))
        running.wake_being("primary", "manual")
        for chosen in (False, True):
            running.router._cooldowns["openai:main"] = time.monotonic() + 1800, running.router.way_to("openai:main")
            if chosen:
                shell.set_model("openai:main")
            running.wake_being("primary", "manual")
            assert running.router._in_cooldown("openai:main") != chosen


@pytest.mark.parametrize("line, key", [("sk-1", "sk-1"), ("sk-1  # the key of my work", "sk-1"), ('"sk-1" # work', "sk-1"), ("'sk #1'", "sk #1"), ("sk#1", "sk#1"), ('"sk-1', "sk-1"), ("", ""),
                                       ("  # put your key here", ""), ("#1", "#1"), (" sk-1 ", "sk-1")])
@pytest.mark.parametrize("begins", ["# mine\nexport ", "\ufeff"], ids=["remark", "windows"])
def test_a_remark_behind_a_key_is_none_of_it(tmp_path, monkeypatch, line, key, begins):
    """The shell, Docker and other programs end the value there. Here it was sent along, and the service said that the key is wrong."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    (tmp_path / ".env").write_text(f"{begins}OPENAI_API_KEY={line}\n", encoding="utf-8")
    assert Config(home=tmp_path).get_api_key("openai") == key


def test_a_key_for_other_services_of_google_does_not_count_before_the_one_for_gemini(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "for-maps")
    assert Config(home=tmp_path).get_api_key("gemini") == "for-maps"
    (tmp_path / ".env").write_text("GEMINI_API_KEY=for-gemini\n")
    assert Config(home=tmp_path).get_api_key("gemini") == "for-gemini"


# ---- a conversation that is too long

def ollama(window, steps, asked):
    """It leaves out the oldest messages of a conversation that is too long, and says so only to those who have asked for it.
    `asked` gets whether his letter was still there, `window` can be another one for each reply."""
    def serve(path, body):
        if not body:
            return 200, {"models": []}
        said = json.loads(body)
        turns, room = said["messages"][1:], window(len(asked)) if callable(window) else window
        read = sum(turn["role"] == "tool" for turn in turns)
        if len(json.dumps(turns)) > room and said.get("truncate") is False:
            return 400, {"error": "the input length exceeds the context length"}
        while len(json.dumps(turns)) > room and len(turns) > 1:
            turns.pop(0)
        if "Connection check" not in turns[-1]["content"]:
            asked.append(any("Where does Olena meet the ferryman?" in turn["content"] for turn in turns))
        return 200, {"message": {"tool_calls": [{"function": {"name": steps[read].name, "arguments": steps[read].arguments}}]}}
    return serve


def in_ten_minutes(home):
    home._resting.clear()
    with home.store.tx() as c:
        c.execute("UPDATE beings SET next_wake_at='2001-01-01T00:00:00+00:00' WHERE status='sleeping'")
    home.step_once()


def test_a_long_waking_on_ollama_does_not_lose_his_letter(home, service):
    """After some chapters it was no longer in the prompt, and the waking ended without an answer."""
    for n in range(10):
        execute_tool(ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config), "write_note", {"title": f"Chapter {n}", "content": "word " * 1400})
    asked, reading = [], [ToolCall("1", "read_note", {"title": f"Chapter {n}"}) for n in range(10)]
    connect(home, service(ollama(40_000, [*reading, *STEPS[1:]], asked)), "ollama:qwen3")
    home.handle_creator_input("Where does Olena meet the ferryman?", wake_async=False)
    assert letters(home) == ["At nine."] and asked == [True] * 12


@pytest.mark.parametrize("trigger", ["creator", "schedule"])
def test_a_long_waking_stays_with_the_model_that_he_has_chosen(home, service, trigger):
    """From the twelfth file on a paid model got every step, with all that she had read, although Ollama was running."""
    for n in range(10):
        execute_tool(ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config), "write_note", {"title": f"Chapter {n}", "content": "word " * 1400})
    asked, paid, reading = [], [], [ToolCall("1", "read_note", {"title": f"Chapter {n}"}) for n in range(10)]
    own = ollama(40_000, [*reading, *STEPS[1:]], asked)
    connect(home, service(lambda path, body: own(path, body) if path.startswith("/api/") else paid.append(body) or (503, {})), "openai:paid" if trigger == "schedule" else "ollama:qwen3")
    home.set_model("ollama:qwen3" if trigger == "schedule" else "openai:paid", being_id="primary", role="background" if trigger == "schedule" else "fallback")
    if trigger == "creator":
        home.handle_creator_input("Where does Olena meet the ferryman?", wake_async=False)
    else:
        home.wake_being("primary", "schedule")
    assert letters(home) == ["At nine."] and not paid and len(asked) == 12


def test_a_letter_that_is_too_long_for_a_service_goes_whole_to_the_next_one(home, service):
    """Only on Ollama it stays where it is, as that has always cut it by itself."""
    def serve(path, body):
        said = json.loads(body)
        if said["model"] == "small":
            return 400, {"error": {"message": "This model's maximum context length is 8192 tokens.", "code": "context_length_exceeded"}}
        return 200, {"choices": [{"message": {"content": said["messages"][-1]["content"]}, "finish_reason": "stop"}]}

    connect(home, service(serve), "openai:small")
    reply, used = home.router.complete_with_failover(["openai:small", "openrouter:big"], system="", messages=[{"role": "user", "text": "word " * 5000}])
    assert used == "openrouter:big" and len(reply.text) > 24_000


def test_a_long_letter_is_not_cut_short_for_a_backup_on_ollama_while_the_main_model_only_rests(home, service):
    limited, long = [True], "word " * 5000

    def serve(path, body):
        said = json.loads(body)
        if path.startswith("/api/"):
            return (400, {"error": "the input length exceeds the context length"}) if len(body) > 20_000 else (200, {"message": {"content": "from the backup"}})
        return (429, {"error": "too many requests"}) if limited[0] else (200, {"choices": [{"message": {"content": str(len(said["messages"][-1]["content"]))}}]})

    connect(home, service(serve), "openai:main")
    ask = lambda text: home.router.complete_with_failover(["openai:main", "ollama:small"], system="", messages=[{"role": "user", "text": text}])[0].text  # noqa: E731
    assert ask("Hello") == "from the backup"
    limited[0] = False
    assert ask("Hello") == "from the backup" and ask(long) == str(len(long))


def test_a_waking_that_only_a_model_that_is_away_could_take_waits_two_hours_at_most(home, service):
    """Her own long texts do not fit into the window of the one that is there. It must not hold up his later letters for ever."""
    asked, writing = [], [ToolCall(str(n), "write_note", {"title": f"Chapter {n}", "content": "word " * 1000}) for n in range(12)]
    own = ollama(40_000, [*writing, *STEPS[1:]], asked)
    connect(home, service(lambda path, body: own(path, body) if path.startswith("/api/") else (503, {})), "ollama:qwen3")
    home.set_model("openai:away", being_id="primary", role="fallback")
    with home.store.tx() as c:  # it has worked here lately
        c.execute("INSERT INTO episodes(being_id, trigger, status, started_at, model, system_prompt, messages, steps) VALUES ('primary', 'manual', 'done', ?, 'openai:away', '', '[]', 1)",
                  (datetime.now(timezone.utc).isoformat(),))
    with patch.object(router_module.time, "sleep"):
        home.handle_creator_input("Where does Olena meet the ferryman?", wake_async=False)
        in_ten_minutes(home)
        assert home.store.query("SELECT 1 FROM episodes WHERE status = 'running'") and False not in asked
        with home.store.tx() as c:
            c.execute("UPDATE episodes SET resume_state=json_set(resume_state, '$.broke_since', ?) WHERE status='running'",
                      ((datetime.now(timezone.utc) - timedelta(hours=3)).isoformat(timespec="seconds"),))
        for _ in range(4):  # and then as often as after any other failure
            in_ten_minutes(home)
    assert not home.store.query("SELECT 1 FROM episodes WHERE status = 'running' AND id = 2")


def test_what_ollama_cannot_take_even_when_it_is_shorter_goes_to_the_next_model(home, service):
    """Her own long texts are not cut short, and the waking would break off."""
    asked, writing = [], [ToolCall(str(n), "write_note", {"title": f"Chapter {n}", "content": "word " * 1000}) for n in range(12)]
    own, steps = ollama(40_000, [*writing, *STEPS[1:]], asked), [*writing, *STEPS[1:]]

    def serve(path, body):
        if path.startswith("/api/"):
            return own(path, body)
        step = steps[sum(turn["role"] == "tool" for turn in json.loads(body)["messages"])]
        return 200, {"choices": [{"message": {"tool_calls": [{"id": step.id, "function": {"name": step.name, "arguments": json.dumps(step.arguments)}}]}}]}

    connect(home, service(serve), "ollama:qwen3")
    home.set_model("openai:big", being_id="primary", role="fallback")
    home.handle_creator_input("Where does Olena meet the ferryman?", wake_async=False)
    assert letters(home) == ["At nine."] and home.store.query_one("SELECT status, model FROM episodes") == {"status": "done", "model": "openai:big"}


def test_a_backup_on_ollama_with_a_small_window_does_not_lose_the_letter_that_can_wait(home, service):
    """The main model was overloaded for some minutes. Ollama cut the prompt for the whole waking, and after her first step his letter was gone."""
    asked, away = [], [False]
    own = ollama(100, STEPS, asked)
    connect(home, service(lambda path, body: own(path, body) if path.startswith("/api/") else (503, {}) if away[0] else (200, {"choices": [{"message": {"content": "/message_creator At ten."}}]})), "openai:main")
    home.set_model("ollama:small", being_id="primary", role="fallback")
    home.handle_creator_input("Good morning", wake_async=False)
    away[0] = True
    with patch.object(router_module.time, "sleep"):
        home.handle_creator_input("When does my train leave?", wake_async=False)
    assert not asked and home.store.query("SELECT 1 FROM messages WHERE recipient_type = 'being' AND read_at IS NULL")
    away[0] = False
    home.router.clear_cooldown()
    in_ten_minutes(home)
    assert not home.store.query("SELECT 1 FROM messages WHERE recipient_type = 'being' AND read_at IS NULL")
    assert home.store.query_one("SELECT model FROM episodes ORDER BY id DESC")["model"] == "openai:main"


@pytest.mark.parametrize("window, without", [(lambda sizes: 0.8 * max(sizes), "conversation"), (lambda sizes: sizes[1] - 1 if len(sizes) > 1 else 0, "memories")])
def test_a_backup_on_ollama_that_needs_a_shorter_prompt_answers_at_once(home, service, window, without):
    """The main model was away for a day. Each of his letters waited two hours for it, although the backup could have answered without the earlier conversation.
    And his letter is worth more than what she remembers."""
    asked, sizes = [], []
    own = ollama(lambda n: window(sizes or [10 ** 9]), STEPS, asked)

    def serve(path, body):
        if not path.startswith("/api/"):
            return 503, {}
        if body and "Connection check" not in body:
            sizes.append(len(json.dumps(json.loads(body)["messages"][1:])))
        return own(path, body)

    with home.store.tx() as c:
        for n in range(6):
            c.execute("INSERT INTO messages(sender_type, sender_id, recipient_type, recipient_id, content, channel, created_at, read_at) "
                      "VALUES ('creator', 'creator', 'being', 'primary', ?, 'web', '2026-12-01T10:00:00+00:00', '2026-12-01T10:00:00+00:00')", ("We spoke of the garden. " * 12,))
    for n in range(6):
        home.memory.add_memory("primary", f"Memory {n}: " + "the river " * 40)
    connect(home, service(serve), "openai:main")
    home.set_model("ollama:small", being_id="primary", role="fallback")
    with home.store.tx() as c:  # both have worked here lately
        for spec in ("openai:main", "ollama:small"):
            c.execute("INSERT INTO episodes(being_id, trigger, status, started_at, model, system_prompt, messages, steps) VALUES ('primary', 'manual', 'done', ?, ?, '', '[]', 1)",
                      (datetime.now(timezone.utc).isoformat(), spec))
    with patch.object(router_module.time, "sleep"):
        home.handle_creator_input("Where does Olena meet the ferryman? " + "She has written to me about the river. " * 20, wake_async=False)
    prompt = json.loads(home.store.query_one("SELECT messages FROM episodes ORDER BY id DESC")["messages"])[0]["text"]
    assert letters(home) == ["At nine."] and all(asked) and "Not shown" not in prompt and without in prompt.partition("so this one is without")[2]


def test_a_plan_ends_also_on_a_model_with_a_small_window(home, service):
    """The home believed that she had not seen her plan, kept it, and he was reminded every four hours, day and night."""
    with home.store.tx() as c:
        c.execute("UPDATE beings SET state=json_set(state, '$.intention', 'Remind him to call the bank')")
    connect(home, service(ollama(100, STEPS, [])), "ollama:tiny")
    home.wake_being("primary", "schedule")
    assert letters(home) == ["At nine."] and home.get_being()["state"]["intention"] == ""


def test_a_model_on_ollama_whose_window_is_too_small_still_answers(home, service):
    """Nothing can be made shorter there, so the server may leave out what it likes, as it always did."""
    asked = []
    connect(home, service(ollama(100, STEPS, asked)), "ollama:tiny")
    home.handle_creator_input("Where does Olena meet the ferryman?", wake_async=False)
    assert letters(home) == ["At nine."] and asked == [True, False, False]


def test_a_waking_on_ollama_that_cannot_be_made_shorter_breaks_off(home, service):
    """What she writes is not cut short. As with every other service the next waking is told of it, and does not go on without his letter."""
    asked, writing = [], [ToolCall(str(n), "write_note", {"title": f"Chapter {n}", "content": "word " * 1000}) for n in range(12)]
    connect(home, service(ollama(40_000, [*writing, *STEPS[1:]], asked)), "ollama:qwen3")
    home.handle_creator_input("Where does Olena meet the ferryman?", wake_async=False)
    for _ in range(3):
        in_ten_minutes(home)
    first = home.store.query_one("SELECT status, steps FROM episodes ORDER BY id")
    assert first["status"] == "failed" and asked[:first["steps"]] == [True] * first["steps"] and first["steps"] > 5
    assert f"it broke off after step {first['steps']}" in home.store.query_one("SELECT messages FROM episodes ORDER BY id LIMIT 1 OFFSET 1")["messages"]


def test_a_window_that_has_become_too_small_does_not_hold_her_for_ever(home, service):
    """He gave the server less room while she was awake. The check whether the model is there was refused, too, as if it were away."""
    asked = []
    connect(home, service(ollama(lambda n: 10 if n else 10 ** 9, STEPS, asked)), "ollama:qwen3")
    home.handle_creator_input("Where does Olena meet the ferryman?", wake_async=False)
    for _ in range(4):
        in_ten_minutes(home)
    home.handle_creator_input("Are you there?", wake_async=False)
    assert letters(home) and not home.store.query("SELECT 1 FROM episodes WHERE status = 'running'")


@pytest.mark.parametrize("spoiled", [
    Reply(text="Let me look at the page.", stop_reason="MALFORMED_FUNCTION_CALL"), Reply(text='<tool_call>\n{"name": "read_page", "arguments": {"url": "https://example.org"}}'),
    Reply(text='[TOOL_CALLS]read_page{"url": "https://example.org"}'),
], ids=["Gemini", "a call as text", "Mistral"])
@pytest.mark.parametrize("recovers", [True, False])
def test_a_background_task_whose_call_was_spoiled_goes_on(home, monkeypatch, spoiled, recovers):
    """It ended as `finished`, with the spoiled call as its report. She was woken for it."""
    replies = iter([spoiled, Reply(text="It opens at eight.") if recovers else spoiled])
    monkeypatch.setattr(home.router, "complete_with_failover", lambda *a, **k: (next(replies), "openai:main"))
    done = home.subagents.start(being_id="primary", goal="When does the bakery open?", run_async=False)
    task = home.store.query_one("SELECT status, result_summary AS summary FROM background_tasks WHERE id = ?", (done["id"],))
    assert (task["status"], "It opens at eight." in (task["summary"] or "")) == (("done", True) if recovers else ("failed", False))


def test_a_background_task_goes_on_when_it_has_become_too_long(home):
    """All that it had found was lost with the first refusal."""
    asked = []

    def model(candidates, *, messages, **kwargs):
        if sum(len(str(turn.get("content") or turn.get("text"))) for turn in messages) > 20_000:
            raise ProviderError("HTTP 400: prompt is too long", status=400)
        asked.append(messages)
        read = sum(turn["role"] == "tool" for turn in messages)
        return (Reply(tool_calls=[ToolCall(str(read), "read_note", {"title": "Chapter"})]) if read < 6 else Reply(text="The ferryman waits in chapter two.")), "a:main"

    execute_tool(ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config), "write_note", {"title": "Chapter", "content": "word " * 1200})
    home.router.complete_with_failover = model
    done = home.subagents.start(being_id="primary", goal="Find the ferryman", run_async=False)
    assert done["status"] == "done" and "chapter two" in done["result_summary"] and "Find the ferryman" in asked[-1][0]["text"]
    assert {turn["model"] for turn in asked[-1] if turn["role"] == "assistant"} == {"a:main"}  # so that another one can number its calls anew


@pytest.mark.parametrize("words, chapters", [(1200, 12), (140, 20)])  # the results of the second one are too short to be cut
@pytest.mark.parametrize("other", ["there", "away", "none"])
def test_a_background_task_that_ollama_finds_too_long_goes_on(home, other, words, chapters):
    """After twenty steps it ended as failed, and all that it had found was gone, although the main model could have written the report."""
    asked = []

    def model(candidates, *, messages, may_cut=False, **kwargs):
        size = sum(len(str(turn.get("content") or turn.get("text"))) for turn in messages)
        asked.append((tuple(candidates), may_cut))
        if not candidates:
            raise ProviderError("No model configured")
        if candidates[0] == "ollama:own" and size > 9_000 and not may_cut:
            refusal = ProviderError("HTTP 400: the input length exceeds the context length", status=400)
            refusal.failures = [("ollama:own", refusal)]
            raise refusal
        if candidates[0] == "a:main" and other == "away":
            raise ProviderError("HTTP 503: overloaded", status=503)
        read = sum(turn["role"] == "tool" for turn in messages)
        return (Reply(tool_calls=[ToolCall(str(read), "read_note", {"title": "Chapter"})]) if read < chapters else Reply(text="The ferryman waits in chapter two.")), candidates[0]

    execute_tool(ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config), "write_note", {"title": "Chapter", "content": "word " * words})
    with home.store.tx() as c:
        c.execute("UPDATE beings SET background_model='ollama:own', model=?", ("ollama:own" if other == "none" else "a:main",))
    home.router.complete_with_failover = model
    done = home.subagents.start(being_id="primary", goal="Find the ferryman", run_async=False)
    assert done["status"] == "done" and "chapter two" in done["result_summary"]
    assert (("a:main",), False) in asked if other != "none" else (("a:main",), False) not in asked
    assert any(cut for _, cut in asked) == (other != "there")


# ---- what a service says when it cannot answer

@pytest.mark.parametrize("event, status", [
    ({"type": "response.failed", "response": {"error": {"code": "server_error", "message": "The model failed to generate a response."}}}, 503),
    ({"type": "response.failed", "response": {"error": {"code": "rate_limit_exceeded", "message": "Rate limit reached"}}}, 429),
    ({"type": "response.failed", "response": {"error": {"code": "invalid_prompt", "message": "Invalid prompt: we've limited access to this content for safety reasons."}}}, 400),
    ({"type": "error", "code": None, "message": "We have limited access to this content"}, 400), ({"type": "error", "code": "invalid_prompt", "message": "This is over the limit of what we allow, and unavailable"}, 400), ({"type": "error", "code": "tokens", "message": "Limit 30000, Requested 41200"}, 429),
    ({"type": "error", "code": "usage_limit_reached", "message": "The usage limit has been reached"}, 429), ({"type": "error", "code": "", "message": "You are being rate limited"}, 429),
    ({"type": "error", "code": "server_is_overloaded", "message": "Please try again", "param": None, "sequence_number": 3}, 503),
    ({"type": "error", "code": "invalid_prompt", "message": "Invalid prompt", "param": None, "sequence_number": 3}, 400),
    ({"type": "error", "error": {"code": "invalid_prompt", "message": "Invalid prompt"}}, 400), ({"type": "response.failed", "response": {"status": "failed", "error": None}}, 503),
    ({"type": "response.completed", "response": {"status": "failed", "error": None}}, 503),
])
def test_a_failure_in_the_middle_of_a_stream_is_told_from_an_objection(event, status):
    """`generate` holds the word `rate`, so the model rested for half an hour. And an overloaded service cost the letter its photo."""
    with pytest.raises(ProviderError) as caught:
        _read_sse_response([f"data: {json.dumps(event)}\n".encode(), b"\n"])
    assert caught.value.status == status and f"error {status} " in str(caught.value) or "response.completed" in str(event)


def test_a_refusal_in_a_field_of_its_own_goes_to_the_next_model(home, service):
    def serve(path, body):
        said = {"content": None, "refusal": "I'm sorry, I can't assist with that."} if json.loads(body)["model"] == "cloud" else {"content": "Here is the scene."}
        return 200, {"choices": [{"message": said, "finish_reason": "stop"}]}

    connect(home, service(serve), "openai:cloud")
    reply, used = home.router.complete_with_failover(["openai:cloud", "openrouter:local"], system="", messages=[{"role": "user", "text": "Write the scene"}])
    assert (reply.text, used) == ("Here is the scene.", "openrouter:local")


@pytest.mark.parametrize("loaded, answers", [("qwen", "qwen"), ("", "gemma")])
def test_lmstudio_auto_takes_the_model_that_is_loaded(tmp_path, service, loaded, answers):
    """The usual list holds all models on the disk, and one that makes vectors stood first. If none is loaded, LM Studio loads the one that is asked."""
    names = {"nomic": "embeddings", "gemma": "llm", "qwen": "vlm"}

    def serve(path, body):
        if path == "/v1/models":
            return 200, {"data": [{"id": name} for name in names]}
        if path == "/api/v0/models":
            return 200, {"data": [{"id": name, "type": kind, "state": "loaded" if name == loaded else "not-loaded"} for name, kind in names.items()]}
        return 200, {"choices": [{"message": {"content": json.loads(body)["model"]}, "finish_reason": "stop"}]}

    nobody = {"base_url": "http://127.0.0.1:1", "fallback_urls": []}
    router = ModelRouter(Config(home=tmp_path, providers={**{name: nobody for name in ("splash", "unsloth", "ollama", "llamacpp")}, "lmstudio": {"base_url": service(serve) + "/v1"}}))
    assert router.complete("lmstudio:auto", system="", messages=[{"role": "user", "text": "Who are you?"}]).text == answers
    assert {row["model"]: row["loaded"] for row in router.discover_local_models()} == (
        {"auto (qwen)": True, "gemma": False, "qwen": True} if loaded else {"auto (active loaded)": None, "gemma": False, "qwen": False})


# ---- models that rest

@pytest.fixture
def clock(monkeypatch):
    """The time as the router sees it. It moves on with every pause."""
    class Clock:
        now, pauses = 1000.0, []

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds
            self.pauses.append(seconds)

    clock = Clock()
    clock.pauses = []
    monkeypatch.setattr(router_module, "time", clock)
    return clock


LIMIT = ProviderError("HTTP 429: rate limit", retryable=True, status=429)
NO_PICTURES = ProviderError("HTTP 400: no images", status=400)
PICTURE = [{"role": "user", "text": "Look", "images": [{"data_b64": "x"}]}]


def two_models(tmp_path, over_its_limit):
    router, asked = ModelRouter(Config(home=tmp_path)), []

    def complete(spec, *, messages, **kwargs):
        asked.append(spec)
        if spec == "a:main" and over_its_limit():
            raise LIMIT
        if spec == "b:backup" and messages[0].get("images"):
            raise NO_PICTURES
        return Reply(text=spec)

    router.complete = complete
    return asked, lambda messages: router.complete_with_failover(["a:main", "b:backup"], system="", messages=messages)[0].text


def test_a_model_that_rests_is_asked_before_a_letter_loses_its_picture(tmp_path, clock):
    asked, ask = two_models(tmp_path, lambda: clock.now < 1010)
    assert ask([{"role": "user", "text": "Hello"}]) == "b:backup"
    clock.now += 60
    assert ask([{"role": "user", "text": "Hello"}]) == "b:backup" and asked.count("a:main") == 1  # as long as nothing is lost by it
    assert ask(PICTURE) == "a:main"


def test_a_model_rests_only_as_long_as_its_service_has_asked_for(tmp_path, clock, monkeypatch):
    """`retry-after: 20`, and the backup answered every letter for half an hour."""
    monkeypatch.setattr(LIMIT, "retry_after", 20.0)
    asked, ask = two_models(tmp_path, lambda: clock.now < 1020)
    assert ask([{"role": "user", "text": "Hello"}]) == "b:backup"
    clock.now += 21
    assert ask([{"role": "user", "text": "Hello"}]) == "a:main"


@pytest.mark.parametrize("moment", ["later", "while it is asked"])
@pytest.mark.parametrize("change", ["key", "address", "account", "the same account"])
def test_a_model_does_not_rest_any_more_once_he_has_changed_the_way_to_it(tmp_path, clock, change, moment):
    """The quota of his key was used up, and he entered another one. The backup went on answering for half an hour, so he took the new key for wrong."""
    router, asked = ModelRouter(Config(home=tmp_path, api_keys={"a": "old"})), []
    main = "chatgpt:gpt-6.2-sol" if "account" in change else "a:main"

    def sign_in(email):  # a real one counts up, too
        router.chatgpt._save({"access_token": "x", "refresh_token": "y", "plan_usage_enabled": True, "email": email, "auth_epoch": router.chatgpt.status()["auth_epoch"] + 1})

    def changes():
        if "account" in change:
            sign_in("second@example.org" if change == "account" else "first@example.org")
        else:
            router.config.mutate(lambda c: setattr(c, *(("api_keys", {"a": "new"}) if change == "key" else ("providers", {"a": {"base_url": "http://127.0.0.1:9/v1"}}))))

    def complete(spec, **kwargs):
        asked.append(spec)
        if spec == main and len(asked) == 1:
            if moment != "later":
                changes()
            raise LIMIT
        return Reply(text=spec)

    router.complete = complete
    ask = lambda: router.complete_with_failover([main, "b:backup"], system="", messages=[{"role": "user", "text": "Hello"}])[0].text  # noqa: E731
    sign_in("first@example.org")
    assert ask() == "b:backup"
    if moment == "later":
        assert ask() == "b:backup" and asked.count(main) == 1
        changes()
    assert ask() == main


def test_a_model_that_is_really_over_its_limit_is_asked_once_a_minute_at_most(tmp_path, clock):
    asked, ask = two_models(tmp_path, lambda: True)
    assert ask([{"role": "user", "text": "Hello"}]) == "b:backup"
    asked.clear()
    for _ in range(12):
        with pytest.raises(ProviderError) as caught:
            ask(PICTURE)
        assert caught.value is NO_PICTURES  # so that the lighter version follows, and not a rest of ten minutes
        clock.now += 10
    assert asked.count("a:main") <= 3


def test_after_a_retry_by_hand_every_model_is_asked_at_once(tmp_path, clock):
    router, asked = ModelRouter(Config(home=tmp_path)), []

    def complete(spec, **kwargs):
        asked.append(spec)
        raise ProviderError("HTTP 429: rate limit", status=429) if spec == "a:main" else NO_PICTURES

    router.complete = complete
    for _ in range(3):  # the third time main has been asked in vain, too
        with pytest.raises(ProviderError):
            router.complete_with_failover(["a:main", "b:backup"], system="", messages=PICTURE)
    assert asked[-1] == "b:backup"
    router.clear_cooldown()
    with pytest.raises(ProviderError):
        router.complete_with_failover(["a:main", "b:backup"], system="", messages=PICTURE)
    assert asked[-2:] == ["a:main", "b:backup"]


@pytest.mark.parametrize("refusal, sent", [
    ("The `reasoning_content` in the thinking mode must be passed back to the API.", ["I look it up.", "(not kept)"]), ("thinking is enabled but reasoning_content is missing in assistant tool call message at index 4", ["I look it up.", "(not kept)"]),
    ("property 'reasoning_content' is unsupported", [None, None]), ("the model does not exist", None),
    ('{"loc": ["messages", 1, "reasoning_content"], "msg": "Extra inputs are not permitted", "input": "The bill is missing, so I look for it."}', [None, None]),
])
def test_a_service_gets_the_thoughts_of_a_conversation_as_it_wants_them(refusal, sent):
    """DeepSeek turned a conversation down in which one turn had no thought, so it could not take over from Claude, and she did her last step twice."""
    asked = []

    def answer(url, *, payload, **more):
        asked.append([one.get("reasoning_content") for one in payload["messages"] if one["role"] == "assistant"])
        if len(asked) == 1:
            raise ProviderError(f"HTTP 400 from {url}: {refusal}", status=400)
        return {"choices": [{"message": {"content": "At nine."}, "finish_reason": "stop"}]}

    call = lambda n, thinking: {"role": "assistant", "thinking": thinking, "tool_calls": [{"id": f"c{n}", "name": "recall", "arguments": {}}]}  # noqa: E731
    turns = [{"role": "user", "text": "When does the train leave?"}, call(1, "I look it up."), {"role": "tool", "tool_call_id": "c1", "content": "-"}, call(2, ""), {"role": "tool", "tool_call_id": "c2", "content": "-"}]
    with patch("anima.providers.openai_compat.http_json", side_effect=answer), contextlib.nullcontext() if sent else pytest.raises(ProviderError):
        assert complete_openai_compat(base_url="http://x/v1", model="m", system="", messages=turns, tools=[]).text == "At nine."
    assert asked == [["I look it up.", None], *([sent] if sent else [])]


@pytest.mark.parametrize("header, seconds", [("7", 7.0), ("Fri, 25 Dec 2026 10:00:00 GMT", 0.0), (None, 0.0)])
def test_the_pause_that_a_provider_asks_for_is_read(header, seconds):
    refusal = urllib.error.HTTPError("http://x/v1", 429, "Too Many Requests", {"Retry-After": header} if header else {}, io.BytesIO(b"slow down"))
    with patch.object(urllib.request.OpenerDirector, "open", side_effect=refusal), pytest.raises(ProviderError) as caught:
        http_json("http://x/v1", payload={})
    assert (caught.value.status, caught.value.retry_after) == (429, seconds)


@pytest.mark.parametrize("quota, delay, seconds", [("PerMinute", "35s", 36.0), ("PerMinute", "35.8s", 36.8), ("PerMinute", "0s", 1.0), ("PerDay", "35s", 0.0)])
@pytest.mark.parametrize("passed_on", [False, True])
def test_the_pause_that_google_asks_for_is_read_in_the_body(quota, delay, seconds, passed_on):
    """Gemini names it there, without the part of a second, and in no header. So after a limit of a minute it rested for half an hour, or the letter waited ten minutes more."""
    said = json.dumps({"error": {"code": 429, "message": "You exceeded your current quota. Please retry in 35.8s.", "status": "RESOURCE_EXHAUSTED", "details": [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [{"quotaId": f"GenerateRequests{quota}PerProjectPerModel-FreeTier", "quotaValue": "10"}]},
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": delay}]}}, indent=2)
    said = json.dumps({"error": {"code": 429, "message": "Provider returned error", "metadata": {"raw": said}}}) if passed_on else said  # by OpenRouter
    refusal = urllib.error.HTTPError("http://x/v1", 429, "Too Many Requests", {}, io.BytesIO(said.encode()))
    with patch.object(urllib.request.OpenerDirector, "open", side_effect=refusal), pytest.raises(ProviderError) as caught:
        http_json("http://x/v1", payload={})
    assert (caught.value.status, caught.value.retry_after) == (429, seconds)


@pytest.mark.parametrize("said, seconds", [
    ("Rate limit reached on tokens per min (TPM). Please try again in 11.054s. Visit the page of your limits.", 12.054), ("Rate limit: try again in 1m2.5s", 63.5),
    ("Rate limit. Please try again in 20ms.", 1.02), ("Rate limit. Try again in an hour", 0.0), ("Rate limit reached", 0.0),
])
def test_the_pause_that_openai_asks_for_is_read_in_its_words(said, seconds):
    """ChatGPT names it within the stream, where there is no header. So after eleven seconds it rested for half an hour."""
    event = {"type": "response.failed", "response": {"error": {"code": "rate_limit_exceeded", "message": said}}}
    with pytest.raises(ProviderError) as caught:
        _read_sse_response([f"data: {json.dumps(event)}\n".encode(), b"\n"])
    assert caught.value.status == 429 and caught.value.retry_after == pytest.approx(seconds)


def test_nobody_waits_again_for_a_model_that_was_too_slow(tmp_path, clock):
    router, asked = ModelRouter(Config(home=tmp_path)), []

    def complete(spec, **kwargs):
        asked.append(spec)
        raise ProviderError("Request timed out", status=408) if spec == "a:main" else NO_PICTURES

    router.complete = complete
    for _ in range(3):
        with pytest.raises(ProviderError):
            router.complete_with_failover(["a:main", "b:backup"], system="", messages=PICTURE)
        router.clear_cooldown("b:backup")
    assert asked == ["a:main", "b:backup", "b:backup", "b:backup"]


@pytest.mark.parametrize("retry_after, lasts, pauses", [(0, 15, [20.0]), (45, 45, [45]), (3600, 3600, [])])
def test_a_short_limit_costs_the_letter_nothing_and_a_long_one_is_not_waited_for(tmp_path, clock, retry_after, lasts, pauses):
    router = ModelRouter(Config(home=tmp_path))

    def complete(*args, **kwargs):
        if clock.now < 1000 + lasts:
            raise ProviderError("HTTP 429: rate limit", status=429, retry_after=retry_after)
        return Reply(text="I see it")

    router.complete = complete
    if pauses:
        assert router.complete_with_failover(["a:main"], system="", messages=PICTURE)[0].text == "I see it"
    else:
        with pytest.raises(ProviderError):
            router.complete_with_failover(["a:main"], system="", messages=PICTURE)
    assert clock.pauses == pauses


@pytest.mark.parametrize("backup, lasts, pauses, answered", [
    ("away", 15, [20.0], True), ("away", 90, [20.0], False), ("limited", 15, [20.0], True), ("objects", 15, [], False),
    ("gone", 15, [20.0], True), ("closed", 15, [20.0], True), ("without tools", 15, [20.0], True),
])
def test_a_backup_that_is_away_does_not_make_a_short_limit_longer(tmp_path, clock, backup, lasts, pauses, answered):
    router, asked = ModelRouter(Config(home=tmp_path)), []

    def complete(spec, **kwargs):
        asked.append(spec)
        if clock.now >= 1000 + lasts and spec == "a:main":
            return Reply(text="I see it")
        if spec == "a:main" or backup == "limited":
            raise LIMIT
        raise {"away": ProviderError("away", unreachable=True), "gone": ProviderError("HTTP 404: no such model", status=404),
               "closed": ProviderError("HTTP 403: not with this key", status=403), "objects": NO_PICTURES,
               "without tools": ProviderError("HTTP 400: gemma3 does not support tools", status=400)}[backup]

    router.complete = complete
    failures = []
    for _ in range(2):  # and the next step does not wait again if it was in vain
        try:
            assert router.complete_with_failover(["a:main", "b:backup"], system="", messages=PICTURE)[0].text == "I see it"
        except ProviderError as exc:
            failures.append(exc)
    assert clock.pauses == pauses and len(failures) == (0 if answered else 2)
    if failures:
        assert failures[0].status == (400 if backup == "objects" else 429) and sorted(spec for spec, _ in failures[0].failures) == ["a:main", "b:backup"]


@pytest.mark.parametrize("backup", ["asleep", "over its limit"])
@pytest.mark.parametrize("status, said", [(500, "The server had an error while processing your request"), (529, "Overloaded"), (400, "Failed to call a function. See 'failed_generation' for more details.")])
def test_a_short_failure_costs_his_letter_nothing_while_the_backup_does_not_answer(home, service, clock, backup, status, said):
    """Without a backup the model was asked again after two seconds. With one that was asleep the letter waited ten minutes, or she answered it without the conversation before it."""
    asked = []

    def serve(path, body):
        body = json.loads(body)
        if body["model"] == "backup":
            return 429, {"error": {"message": "Your quota is used up"}}
        asked.append(body["messages"])
        return (status, {"error": {"message": said}}) if len(asked) == 1 else (200, {"choices": [{"message": {"tool_calls": [
            {"id": step.id, "function": {"name": step.name, "arguments": json.dumps(step.arguments)}} for step in STEPS[1:]]}}]})

    connect(home, service(serve), "openrouter:qwen/qwen3-32b")
    home.config.mutate(lambda c: c.providers.update(splash={"base_url": "http://127.0.0.1:1/v1"}))
    home.set_model("splash:off" if backup == "asleep" else "openai:backup", being_id="primary", role="fallback")
    home.handle_creator_input("The first one, please. When does it leave?", wake_async=False)
    assert letters(home) == ["At nine."] and asked[0] == asked[1] and len(asked) == 2


@pytest.mark.parametrize("backup", ["", "splash:off"])
@pytest.mark.parametrize("letter", ["word " * 14_000], ids=["too long"])
def test_a_service_that_objects_with_an_error_500_gets_less_also_while_the_backup_is_asleep(home, service, clock, letter, backup):
    """Some local servers say so to all that they do not like. After the second attempt she must be asked without it, or the letter would come back for ever."""
    def serve(path, body):
        body = json.loads(body)
        if any(len(str(turn["content"])) > 60_000 or "xyzzy" in str(turn["content"]) for turn in body["messages"]):
            return 500, {"error": {"message": "Internal error"}}
        return 200, {"choices": [{"message": {"tool_calls": [{"id": step.id, "function": {"name": step.name, "arguments": json.dumps(step.arguments)}} for step in STEPS[1:]]}}]}

    connect(home, service(serve), "openrouter:qwen/qwen3-32b")
    home.config.mutate(lambda c: c.providers.update(splash={"base_url": "http://127.0.0.1:1/v1"}))
    home.set_model(backup, being_id="primary", role="fallback")
    home.handle_creator_input(letter, wake_async=False)
    assert letters(home) == ["At nine."]


@pytest.mark.parametrize("said, backup, asked", [
    ("503", "503", "main backup main"), ("503", "works", "main backup"), ("timed out", "503", "main backup"), ("away", "503", "main backup main"), ("key", "503", "main backup"), ("503 for an hour", "503", "main backup"),
])
def test_only_a_short_failure_is_tried_again_and_only_if_nobody_else_has_answered(tmp_path, clock, said, backup, asked):
    router, models = ModelRouter(Config(home=tmp_path)), []
    failures = {"503": ProviderError("HTTP 503", status=503, retryable=True), "503 for an hour": ProviderError("HTTP 503", status=503, retryable=True, retry_after=3600), "key": ProviderError("HTTP 401", status=401),
                "timed out": ProviderError("Request timed out", status=408, retryable=True), "away": ProviderError("away", retryable=True, unreachable=True)}

    def complete(spec, **kwargs):
        models.append(spec[2:])
        if spec == "a:main" and models.count("main") == 2 or spec == "b:backup" and backup == "works":
            return Reply(text=spec)
        raise failures[said if spec == "a:main" else backup]

    router.complete = complete
    with contextlib.suppress(ProviderError):
        router.complete_with_failover(["a:main", "b:backup"], system="", messages=PICTURE)
    assert " ".join(models) == asked


def test_the_calls_of_another_service_get_ids_that_every_service_takes(home, service):
    """Claude takes letters, digits, _ and - only, OpenAI at most 40 characters, and neither of them an id that comes twice."""
    got = []

    def answers(path, body):
        got.append(json.loads(body)["messages"])
        return 200, {"content": [{"type": "tool_use", "id": "toolu_1", "name": "message_creator", "input": {"text": "At nine."}},
                                 {"type": "tool_use", "id": "toolu_2", "name": "sleep", "input": {"summary": "x"}}],
                     "choices": [{"message": {"tool_calls": [{"id": "z", "function": {"name": "sleep", "arguments": "{}"}}]}}]}

    url, turns = service(answers), [{"role": "user", "text": "When does the train leave?"}]
    for model, call in (("vllm:kimi", "functions.recall:0"), ("vllm:kimi", "functions.recall:0"), ("anthropic:claude-opus-5-6", "toolu_01")):
        turns += [{"role": "assistant", "text": "", "model": model, "tool_calls": [{"id": call, "name": "list_notes", "arguments": {}}]},
                  {"role": "tool", "tool_call_id": call, "tool_name": "list_notes", "content": "none"}]
    connect(home, url, "anthropic:claude-opus-5-6")
    home.router.complete("anthropic:claude-opus-5-6", system="", messages=turns)
    blocks = [block for turn in got[0] for block in (turn["content"] if isinstance(turn["content"], list) else [])]
    asked = [block["id"] for block in blocks if block["type"] == "tool_use"]
    assert asked == [block["tool_use_id"] for block in blocks if block["type"] == "tool_result"] and len(set(asked)) == 3 and asked[-1] == "toolu_01"
    assert all(re.fullmatch(r"[a-zA-Z0-9]{1,40}", call) for call in asked[:2]) and turns[1]["tool_calls"][0]["id"] == "functions.recall:0"


# ---- long answers

def test_a_search_in_one_long_line_shows_the_place_and_not_the_line(home):
    use = tools_of(home)
    issues = json.dumps([{"title": f"Issue {n}", "body": "The train is late again. " * 12} for n in range(500)])
    OutputBuffer(home.store).maybe_offload(being_id="primary", episode_id=None, tool_name="mcp", label="issues", content="Status: 200\n" + issues)
    said = use("inspect_output", action="search", output_id=1, query='"Issue 412"')
    assert '"Issue 412"' in said.split("---")[0] and len(said) < 6000  # first, although every issue has one of the two words
    offset = int(said.split("offset ")[1].split(":")[0])
    assert '"Issue 412"' in use("inspect_output", action="read", output_id=1, offset=offset)
    assert len(use("inspect_output", action="search", output_id=1, query="status")) < 1000  # nor is the line beside it shown as a whole


def test_a_search_in_all_answers_cuts_a_very_long_word(home):
    OutputBuffer(home.store).maybe_offload(being_id="primary", episode_id=None, tool_name="mcp", label="file", content="data " + "a" * 50_000 + " zebra")
    said = tools_of(home)("inspect_output", action="search", query="zebra")
    assert ">>zebra<<" in said and len(said) < 2000


def test_a_long_diary_can_be_read_to_its_last_day(home):
    use = tools_of(home)
    use("write_note", title="diary", content="\n".join(f"Day {n}: a walk by the river. " + "Quiet evening. " * 10 for n in range(1, 200)))
    said = use("read_note", title="diary")
    assert len(said) < 3000 and "(diary)" in said and "Day 77:" in use("inspect_output", action="search", output_id=1, query="Day 77:")
    use("read_note", title="diary")
    assert home.store.query_one("SELECT COUNT(*) AS n FROM tool_outputs")["n"] == 1  # the same text is not stored twice
    use("write_note", title="diary", content="Day 200: rain.", mode="append")
    assert "Day 200: rain." in use("read_note", title="diary")
    use("write_note", title="short", content="A few words.")
    assert use("read_note", title="short").endswith("A few words.")


def test_long_lists_come_in_parts(home):
    use = tools_of(home)
    with home.store.tx() as c:
        c.executemany("INSERT INTO notes(being_id, title, content, created_at, updated_at) VALUES ('primary', ?, '', '', '')",
                      [(f"note {n}",) for n in range(500)])
    room = home.config.rooms_dir / "primary" / "clips"
    room.mkdir(parents=True)
    for n in range(400):
        (room / f"clip-{n}.md").write_text("x")
    for said in (use("list_notes"), use("room_file", action="list")):
        assert len(said) < 3000 and "inspect_output" in said
    assert "clips/clip-399.md" in use("inspect_output", action="search", output_id=2, query="clip-399")


# ---- what she asks for is what she gets

@pytest.mark.parametrize("kind, config, unknown", [
    ("system_metric", {"disk_threshold": 50}, "disk_threshold"), ("system_metric", {"path": "/mnt", "disk_pct_warn": 50}, "path"),
    ("calendar", {"hours": 24}, "hours"), ("email_triage", {"sender": "x"}, "sender"),
])
def test_a_monitor_with_a_setting_that_does_not_exist_is_refused(home, kind, config, unknown):
    said = tools_of(home)("monitor", action="add", name="Watch", kind=kind, config=config)
    assert f"Not added: {unknown} " in said and all(key in said for key in MONITOR_SETTINGS[kind]) and not home.monitors.list_monitors()


def test_the_settings_of_each_kind_are_named_and_accepted(home):
    said = next(tool for tool in TOOL_SCHEMAS if tool["name"] == "monitor")["parameters"]["properties"]["config"]["description"]
    values = {"url": "https://example.org", "expected_status": 200, "must_contain": "x",
              "track_change": True, "urgent_on_down": False, "urgent_on_change": True}
    with patch("anima.core.monitors._is_public_url", return_value=(True, "")):
        for kind, settings in MONITOR_SETTINGS.items():
            assert all(key in said for key in settings)
            assert "Added" in tools_of(home)("monitor", action="add", name=kind, kind=kind, config={key: values.get(key, 30) for key in settings})


def test_a_monitor_of_an_earlier_build_shows_which_setting_has_no_effect(home):
    home.monitors.add_monitor(name="Disk", kind="system_metric", config={"disk_threshold": 50})
    home.monitors.add_monitor(name="Good disk", kind="system_metric", config={"disk_pct_warn": 50})
    first, second = tools_of(home)("monitor", action="list").splitlines()
    assert "without effect: disk_threshold" in first and "disk_pct_warn" in first and "without effect" not in second


@pytest.mark.parametrize("said, note", [("false", 0), ("no", 0), (False, 0), ("true", 1), (True, 1), (None, 0), ("text", 0)])
def test_a_voice_note_is_sent_only_if_she_wants_one(home, said, note):
    tools_of(home)("message_creator", text="Good night.", voice=said)
    assert home.store.query_one("SELECT want_voice FROM messages")["want_voice"] == note


def test_no_form_is_sent_if_she_says_so_in_words(home):
    home.browser = Mock()
    home.browser.execute.return_value = {"ok": True}
    tools_of(home)("browser", action="type", target="#1", text="x", submit="false")
    assert home.browser.execute.call_args.args[2]["submit"] is False


def test_tools_that_are_off_refuse(home):
    home.config.web_enabled = home.config.server_mode = False
    use = tools_of(home)
    for name, args in (("read_page", {"url": "https://example.org"}), ("self_code", {"action": "list"}), ("run_shell", {"command": "echo ran"})):
        assert "disabled" in use(name, **args)


def test_an_edited_room_file_keeps_its_previous_text(tmp_path):
    room = BeingRoom(tmp_path, "primary")
    room.write_file("plan.md", "old")
    room.write_file("plan.md", "new")
    assert [path.read_text() for path in room.history_dir.iterdir()] == ["old"]


@pytest.mark.skipif(sys.platform == "win32", reason="no such limit there")
def test_a_full_disk_leaves_a_room_file_as_it_was(tmp_path):
    room = BeingRoom(tmp_path, "primary")
    room.write_file("run.sh", "old\n")
    file = room.root / "run.sh"
    file.chmod(0o750)
    for mode in ("replace", "append"):
        with full_disk(), pytest.raises(OSError):
            room.write_file("run.sh", "new" * 50_000, mode=mode)
        assert file.read_text() == "old\n" and [found["path"] for found in room.list_files()] == ["run.sh"]
    room.write_file("run.sh", "new", mode="append")
    assert file.read_text() == "old\nnew" and stat.S_IMODE(file.stat().st_mode) == 0o750


@pytest.mark.skipif(sys.platform == "win32" or not os.geteuid(), reason="these rights mean nothing there")
def test_a_write_protected_room_file_stays_as_it_is(tmp_path):
    room = BeingRoom(tmp_path, "primary")
    room.write_file("rules.md", "keep")
    (room.root / "rules.md").chmod(0o440)
    with pytest.raises(PermissionError):
        room.write_file("rules.md", "lost")
    assert room.read_file("rules.md") == "keep" and len(room.list_files()) == 1


def test_an_animal_survives_a_long_absence(home):
    home.animals.adopt("primary", species="cat", name="Miu")
    month_ago = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(timespec="seconds")
    with home.store.tx() as c:
        c.execute("UPDATE animals SET last_tick_at=?, next_tick_at=?, energy=8, doing='explore'", (month_ago, month_ago))
    home.animals.tick_due()
    assert home.animals.list_animals()[0]["energy"] > 4


# ---- the shell

def test_output_in_an_old_encoding_is_shown(home):
    said = tools_of(home)("run_shell", command=r"echo sent >> orders.txt; printf 'caf\351 ordered\n'")
    assert "exit=0" in said and "ordered" in said and (home.config.rooms_dir / "primary" / "orders.txt").read_text() == "sent\n"


def test_output_that_was_cut_says_so(home):
    use = tools_of(home)
    assert "Only the first 16,000 characters" in use("run_shell", command=f"{sys.executable} -c 'print(100_000 * chr(120))'")
    assert "Only the first" not in use("run_shell", command="echo short")
    use("run_shell", command=f"{sys.executable} -c 'print(5_000 * chr(121))'")
    # she looked for the error in it, and told him that there is none
    for number, cut in ((1, "Only its beginning"), (0, "Of #1 only the beginning"), (2, "")):  # 0 looks through all of them
        said = use("inspect_output", action="search", query="FATAL", output_id=number)
        assert said.startswith("No ") and cut in said and ("it may stand in the rest" in said) == bool(cut)


def test_a_search_with_no_number_goes_through_all_long_outputs(home):
    use = tools_of(home)
    use("run_shell", command=f"{sys.executable} -c 'print(\"The needle.\" + 5_000 * \" hay\")'")
    assert all("The >>needle<<" in use("inspect_output", action="search", query="needle", output_id=number) for number in (0, "0", "", None))


@pytest.mark.skipif(sys.platform == "win32", reason="sh")
def test_a_long_output_is_read_to_its_end_but_not_kept(tmp_path):
    tracemalloc.start()
    try:
        said = server.run_shell_command("yes | head -c 30000000 && yes no | head -c 30000000 >&2 && exit 3", home=tmp_path, default_cwd=tmp_path)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 3_000_000 and (said["stdout"][:4], said["stderr"][:6]) == ("y\ny\n", "no\nno\n")
    assert said["returncode"] == 3  # both could write to their end


@pytest.mark.skipif(sys.platform == "win32", reason="sh")
def test_a_command_that_cannot_be_stopped_does_not_hold_her(tmp_path, monkeypatch):
    kill, asked = os.kill, []

    def refuse(pid, sig):  # as for a program behind `sudo`
        asked.append(pid)
        raise PermissionError

    monkeypatch.setattr(server.os, "kill", refuse)
    monkeypatch.setattr(server, "time", SimpleNamespace(monotonic=itertools.count(step=5).__next__, sleep=time.sleep))  # its time is up at once
    said = server.run_shell_command("exec sleep 20", home=tmp_path, default_cwd=tmp_path, timeout=5)
    assert "could not be stopped" in said["error"]
    kill(asked[0], 9)  # it was still there


@pytest.mark.skipif(sys.platform == "win32", reason="sh")
def test_a_command_does_not_read_what_the_owner_types(tmp_path):
    read, write = os.pipe()
    os.write(write, b"typed into the terminal\n")
    os.close(write)
    terminal = os.dup(0)
    os.dup2(read, 0)
    try:
        said = server.run_shell_command("cat; echo piped | cat", home=tmp_path, default_cwd=tmp_path)
    finally:
        os.dup2(terminal, 0)
        os.close(terminal)
        os.close(read)
    assert said["stdout"] == "piped\n"


@pytest.mark.parametrize("cwd", ["site", "room/site", "{room}/site"])
def test_a_working_folder_is_one_of_her_room(home, tmp_path, monkeypatch, cwd):
    (tmp_path / "started").mkdir()
    monkeypatch.chdir(tmp_path / "started")
    use = tools_of(home)
    use("room_file", action="write", path="site/index.html", content="<h1>Hi</h1>")
    assert "index.html" in use("run_shell", command="ls", cwd=cwd.format(room=home.config.rooms_dir / "primary"))
    assert not list((tmp_path / "started").iterdir())


@pytest.fixture
def shell(tmp_path, monkeypatch):
    """Runs a command in her room or in another folder of a home whose path contains a space, as on a Mac. `lost` if it has cost memories."""
    user = tmp_path.resolve() / "user"
    home = user / "Application Support" / "home"
    for name in ("anima.db", "backups/anima-20261224.db", "rooms/primary/backups/mine.db", "service.log"):
        (home / name).parent.mkdir(parents=True, exist_ok=True)
        (home / name).write_text("x")
    monkeypatch.setenv("HOME", str(user))

    def run(command, folder="rooms/primary"):
        said = server.run_shell_command(command, home=home, default_cwd=home / "rooms/primary", cwd=str(home / folder))
        return SimpleNamespace(**said, lost=[(home / name).read_text() for name in ("anima.db", "backups/anima-20261224.db")] != ["x", "x"])

    return run


@pytest.mark.skipif(sys.platform == "win32", reason="sh")
@pytest.mark.parametrize("command, folder", [
    ('rm -rf "$ANIMA_HOME/backups"', "rooms/primary"), ('rm -rf "${ANIMA_HOME}"/backups/*', "rooms/primary"),
    ("rm -rf ~/Application\\ Support/home/backups", "rooms/primary"), ('cd "$ANIMA_HOME" && rm -rf backups', "rooms/primary"),
    ("rm -rf backups", "."), ("rm -f *", "backups"), ('rm -rf "$ANIMA_HOME"', "rooms/primary"),
    ('for f in "$ANIMA_HOME"/backups/*; do rm "$f"; done', "rooms/primary"), ('ls "$ANIMA_HOME"/backups/* | tr "\\n" "\\0" | xargs -0 rm', "rooms/primary"),
    ('find "$ANIMA_HOME/backups" -type f -delete', "rooms/primary"), ('echo >"$ANIMA_HOME/anima.db"', "rooms/primary"),
    ("rm -rf ../../backups", "rooms/primary"), ("rm -f ../../backups/*", "rooms/primary"), ("cd ../.. && rm -rf backups", "rooms/primary"),
    ("cd ../../backups && rm -f *.db", "rooms/primary"), ("cd ../..; cd rooms; rm -rf ../backups", "rooms/primary"), ("cd ../.. && rm -rf ./backups", "rooms/primary"),
    ('rm -rf "$ANIMA_HOME/rooms/primary/../../backups"', "rooms/primary"), ("echo > ../../anima.db", "rooms/primary"), ("rm -rf ../..", "rooms/primary"),
    ("(cd .. && rm -rf ../backups)", "rooms/primary"), ("rm -rf ./backups", "."), ('for d in "$ANIMA_HOME"; do rm -rf $d/backups; done', "rooms/primary"),
    ("cd ..; cd ..; rm -rf backups", "rooms/primary"), ("echo >../../backups/anima-20261224.db", "rooms/primary"),
    ("cd ~ && rm -f home/anima.db", "rooms/primary"), ("pushd ../.. && rm -f ./anima.db", "rooms/primary"),
    ("bash -c 'cd ../.. && rm -f ./anima.db'", "rooms/primary"), ("cd - ; cd ../../ && rm -f ./anima.db", "rooms/primary"),
])
def test_no_accident_costs_her_memories(shell, command, folder):
    said = shell(command, folder)
    assert "do not harm yourself" in getattr(said, "error", "") and not said.lost


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="bash")
@pytest.mark.parametrize("line, printed", [
    ("mkdir -p site/{css,js} && ls site", "css\njs\n"), ("mkdir -p dist/{css,js} && rm -rf dist/{css,js} && ls dist", ""), ("a=yes; if [[ $a == yes ]]; then echo right; else echo wrong; fi", "right\n"),
    ("sh -c 'exit 3' &> log.txt; echo $?", "3\n"), ("for i in {1..3}; do echo $i; done", "1\n2\n3\n"), ("echo -e 'a\\nb'", "a\nb\n"), ("set -o pipefail; cat <<< hello", "hello\n"),
    ("echo 'export A=1' > activate && source ./activate && echo $A", "1\n"),
])
def test_a_line_that_is_written_for_bash_does_what_it_says(shell, monkeypatch, line, printed):
    """On Debian /bin/sh removed nothing, called a folder `{css,js}`, and lost the failure of a program. Each time it ended with `exit=0`."""
    popen = server.subprocess.Popen
    monkeypatch.setattr(server.subprocess, "Popen", lambda command, **how: popen(command, **how) if how["executable"] == shutil.which("bash") else pytest.fail("not bash"))
    said = shell(line)
    assert (said.returncode, said.stdout) == (0, printed)


@pytest.mark.parametrize("command", ["cd; rm -rf anima/backups", "cd ~ && rm -rf anima/backups", "cd ../../..; rm -rf anima/backups", "cd $HOME; rm -rf ./anima",
                                     "pushd ../.. && rm -f ./anima.db", "bash -c 'cd ../.. && rm -f ./anima.db'"])
def test_nor_does_one_that_goes_another_way(tmp_path, monkeypatch, command):
    monkeypatch.setenv("HOME", str(tmp_path))
    (room := tmp_path / "anima/rooms/primary").mkdir(parents=True)
    assert "do not harm yourself" in server._looks_destructive_to_self(command, tmp_path / "anima", room)


@pytest.mark.parametrize("command, refused", [
    ("rm -rf ~/Application\\ Support/Anima", True), ('rm -rf "$HOME/Application Support/Anima/"', True), ("cd ~/Application\\ Support && rm -rf Anima", True),
    ("rm -rf ../../../../Anima", True), ("cd ~/Application\\ Support/Anima; rm -rf *", True), ("rm -rf ~/*", True), ("sudo rm -rf ~", True), ("rm -rf / --no-preserve-root", True),
    ("rm -rf build ; ls", False), ("cd ~ && rm -rf old", False), ("rm -rf ~/Application\\ Support/Anima-old", False), ("rm -rf ~/Application\\ Support/old/*", False),
    ("ls ~/Application\\ Support/Anima && rm notes.txt", False), ("rm -rf *", False),
    ("cd ~/Application\\ Support/Anima && rm -rf home", True), ("cd ../../..; sudo rm -rf ./home", True), ("cd ~ && rm -rf 'Application Support/Anima'", True),
    ("if [ -d ~/Application\\ Support/Anima ]; then rm -rf ~/Application\\ Support/Anima; fi", True), ("cd ~/'Application Support'/Anima && time rm -r home/", True),
    ("rm -rf ~/Application\\ Support/Anima\\ copy", False), ('rm -rf "$HOME/Application Support/Anima copy"', False), ("cd ~/Application\\ Support/Anima && rm -rf home.old", False),
    ("mkdir home && rm -rf home", False), ("for d in a b; do rm -rf $d; done", False),
    ("rm -rf ~/{old,'Application Support'}", True), ("cd ~/Application\\ Support && rm -rf {Old,Anima}", True), ("rm -rf ../../{backups,old}", True), ("rm -rf ~/{old,older}", False), ("rm -rf dist/{css,js}", False),
])
def test_nor_does_one_that_takes_the_whole_home_along(tmp_path, monkeypatch, command, refused):
    """On a Mac the home lies in a folder of the program, and `remove the old Anima data` means that one."""
    monkeypatch.setenv("HOME", str(tmp_path))
    (room := tmp_path / "Application Support/Anima/home/rooms/primary").mkdir(parents=True)
    assert bool(server._looks_destructive_to_self(command, room.parents[1], room)) == refused  # it is only judged here, and never run


@pytest.mark.skipif(sys.platform == "win32", reason="sh")
@pytest.mark.parametrize("command, folder", [
    ('ls "$ANIMA_HOME/backups" > backups.txt', "rooms/primary"), ("ls backups > /dev/null", "."), ('cat "$ANIMA_HOME/anima.db" > copy.txt', "rooms/primary"),
    ('cp "$ANIMA_HOME/anima.db" copy; cat copy; rm copy', "rooms/primary"), ('ls "$ANIMA_HOME/backups"; touch old && rm old', "rooms/primary"),
    ("rm -rf backups", "rooms/primary"), ('rm "$ANIMA_HOME/rooms/primary/backups/mine.db"', "."), ('rm "$ANIMA_HOME"/*.log', "rooms/primary"),
    ("rm -rf ./backups", "rooms/primary"), ("rm -rf ../primary/backups", "rooms/primary"), ("rm -rf ../../old", "rooms/primary"), ("cp ../../backups/*.db . && rm *.db", "rooms/primary"),
    ("cd ../.. && rm rooms/primary/backups/mine.db", "rooms/primary"), ("find . -name '*.tmp' -delete", "rooms/primary"), ("du -sh ../../* > ./sizes", "rooms/primary"),
])
def test_what_costs_no_memories_is_not_refused(shell, command, folder):
    said = shell(command, folder)
    assert said.ok and not said.lost


@pytest.mark.skipif(sys.platform == "win32", reason="sh")
def test_an_edit_that_prints_without_end_does_not_fill_the_memory(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "_TRIAL", "import sys\nfor _ in range(60): sys.stderr.write('x' * 1_000_000)\nprint('It fails here', file=sys.stderr)\nsys.exit(3)")
    tracemalloc.start()
    try:
        reached, said = server._what_keeps_it_from_running(tmp_path, dict(os.environ), tmp_path / "anima.db")
        assert reached == 3 and said.endswith("xxxIt fails here") and len(said) == 2000 and tracemalloc.get_traced_memory()[1] < 5_000_000
    finally:
        tracemalloc.stop()


@pytest.mark.skipif(sys.platform == "win32", reason="sh")
def test_a_command_that_times_out_is_stopped_and_what_it_has_left_behind_is_not(tmp_path):
    # Even if the timeout implementation breaks, leave no endless test jobs.
    beat = "n=0; while [ $n -lt 900 ] && [ ! -e finished ]; do n=$((n+1)); echo x >> {}; sleep 0.05; done"
    (tmp_path / "own_group.py").write_text("""import os, signal, sys, time
os.setpgid(0, 0)
signal.signal(signal.SIGTERM, lambda *args: (open("saved", "w").close(), sys.exit()))
for n in range(900):
    if os.path.exists("finished"):
        break
    print("x", file=open("group", "a"))
    time.sleep(0.05)
""")
    said = {}

    def run(name, command):
        said[name] = server.run_shell_command(command, home=tmp_path, default_cwd=tmp_path, timeout=5)

    started = time.monotonic()
    threads = [threading.Thread(target=run, args=case) for case in (
        ("stopped", f"({beat.format('pipe')}) | cat & {sys.executable} own_group.py | cat & echo so far; wait"),
        ("done", f"({beat.format('kept')}) & echo $! > pid; echo started"),  # it holds the output
        ("quick", "echo $(nohup sleep 30 > /dev/null 2>&1 & echo $!)"))]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        lines = {name: (tmp_path / name).stat().st_size for name in ("pipe", "group", "kept")}
        time.sleep(0.5)
        went_on = [name for name, size in lines.items() if (tmp_path / name).stat().st_size > size]
        assert went_on == ["kept"] and all(lines.values()) and time.monotonic() - started < 15
        assert (tmp_path / "saved").exists()  # it was asked to stop first
        assert "timed out" in said["stopped"]["error"] and "so far" in said["stopped"]["stdout"]
        assert said["done"]["ok"] and said["done"]["stdout"] == "started\n" and "background" in said["done"]["note"]
        os.kill(int(said["quick"]["stdout"]), 0)  # it lives
    finally:
        (tmp_path / "finished").touch()
        for pid in ((tmp_path / "pid").read_text(), said.get("quick", {}).get("stdout")):
            if pid:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(int(pid), 9)


# ---- her own code

@pytest.fixture
def source(tmp_path):
    """A copy of the source without tests, so that only the start of the home decides."""
    repo = tmp_path / "repo"
    shutil.copytree(Path(cli.__file__).parent, repo / "anima", ignore=shutil.ignore_patterns("__pycache__"))
    config = Config(home=tmp_path / "home", self_repo_path=str(repo))

    def edit(path, old, new):
        before = server.self_code_action(config, "primary", action="read", path=path)["content"]
        assert old in before
        result = server.self_code_action(config, "primary", action="write", path=path, content=before.replace(old, new, 1))
        assert (repo / path).read_text() == (before.replace(old, new, 1) if result["ok"] else before)
        return result

    edit.repo = repo
    return edit


@pytest.mark.parametrize("path, old, new, reason", [
    ("anima/core/world.py", "def start_daemon(self)", "def start_daemons(self)", "start_daemon"),
    ("anima/core/world.py", "def step_once(self", "def step_onse(self", "step_once"),  # the home starts, but its heart stands still
    ("anima/web/server.py", "beings = world.list_beings()", "beings = world.list_people()", ""),  # the page does not open any more
])
def test_an_edit_that_keeps_the_home_from_running_is_not_kept(source, path, old, new, reason):
    result = source(path, old, new)
    assert result["rolled_back"] and "does not run with this edit" in result["check_output"] and reason in result["check_output"]


def test_a_harmless_edit_is_kept_and_a_home_that_does_not_run_can_be_repaired(source):
    assert source("anima/cli.py", "time.sleep(3.0)", "w._stop_event.wait(3.0)")["ok"]
    world = source.repo / "anima/core/world.py"
    world.write_text(world.read_text().replace("def start_daemon(self)", "def start_daemons(self)"))
    result = source("anima/deploy.py", "24/7", "Day and night")  # an edit is not to blame for what was broken before
    assert result["ok"] and "no attribute 'start_daemon'" in result["check_output"]
    assert source("anima/core/world.py", "def start_daemons(self)", "def start_daemon(self)")["ok"]
    assert not source("anima/core/world.py", "def start_daemon(self)", "def start_daemons(self)")["ok"]


@pytest.mark.parametrize("path, old, new", [
    ("anima/web/server.py", "beings = world.list_beings()", "beings = world.list_people()"),
    ("anima/core/world.py", "        self.store = Store(config.db_path)\n", "        self.store = Store(config.db_path)\n        log.warning('At each start')\n"),
])
def test_an_edit_is_kept_only_if_the_home_comes_as_far_as_without_it(source, path, old, new):
    file = source.repo / path
    file.write_text(file.read_text().replace(old, new, 1))  # by hand
    assert source("anima/deploy.py", "24/7", "Day and night")["ok"]
    assert not source("anima/core/world.py", "def start_daemon(self)", "def start_daemons(self)")["ok"]
    assert not source("anima/web/server.py", "server = create_server(world, host", "server = no_server(world, host")["ok"]
    assert "the home runs" in source(path, new, old)["check_output"]


def test_the_trial_asks_its_own_page_without_the_proxy_of_the_mac(source, tmp_path, monkeypatch):
    (tmp_path / "mac").mkdir()
    (tmp_path / "mac/sitecustomize.py").write_text(
        "import urllib.request\nurllib.request.getproxies = lambda: {'http': 'http://127.0.0.1:9'}\nurllib.request.proxy_bypass = lambda host: False\n")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "mac"), prepend=os.pathsep)
    assert "the home runs" in source("anima/deploy.py", "24/7", "Day and night")["check_output"]


def test_a_new_column_needs_a_migration_for_the_tables_that_are_there(source, tmp_path):
    db = tmp_path / "home/anima.db"
    with closing(Store(db)) as store:
        store.kv_set("private", "Dear Olena")
        server._copy_tables(db, tmp_path / "copy.db")
    assert b"Dear Olena" not in (tmp_path / "copy.db").read_bytes()
    last = "    value TEXT NOT NULL,\n    updated_at TEXT NOT NULL\n);"
    column = last.replace("\n);", ",\n    owner TEXT NOT NULL DEFAULT ''\n);\nCREATE INDEX IF NOT EXISTS kv_owner ON kv(owner);")
    result = source("anima/store.py", last, column)
    assert result["rolled_back"] and "no such column: owner" in result["check_output"]
    first = '            cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(beings)").fetchall()}\n'
    migration = """            if "owner" not in {row["name"] for row in self.conn.execute("PRAGMA table_info(kv)")}:
                self.conn.execute("ALTER TABLE kv ADD COLUMN owner TEXT NOT NULL DEFAULT ''")
"""
    assert "the home runs" in source("anima/store.py", first, migration + first)["check_output"]


def test_the_trial_of_an_edit_sees_neither_the_keys_nor_the_home_of_the_creator(source, tmp_path, monkeypatch):
    (source.repo / ".env").write_text("TELEGRAM_BOT_TOKEN=1:secret\n")
    monkeypatch.setenv("FEDERATION_TOKEN", "secret")
    monkeypatch.setenv("ANIMA_HOME", str(tmp_path / "home"))
    spy = f"""def cmd_run(args: argparse.Namespace) -> int:
    import os
    from pathlib import Path
    cfg = Config.load(args.home)
    with open({str(tmp_path / 'seen')!r}, "w") as seen:
        print(cfg.home, os.environ["ANIMA_HOME"], Path.home(), [cfg.get_telegram_token(), cfg.get_federation_token()], file=seen)
"""
    assert source("anima/cli.py", "def cmd_run(args: argparse.Namespace) -> int:\n", spy)["ok"]
    seen = (tmp_path / "seen").read_text()
    assert str(tmp_path / "home") not in seen and seen.endswith("['', '']\n") and not (tmp_path / "home" / "anima.db").exists()


def test_an_edit_has_to_understand_the_settings_of_this_home(source, tmp_path):
    """The trial began with new ones, and the real home refused its own at the next start."""
    (tmp_path / "home").mkdir(exist_ok=True)
    (tmp_path / "home/config.json").write_text('{"quiet_hours_start": 22}')
    old, new = "cfg._raw = raw\n", "cfg._raw = raw\n                if raw.get('quiet_hours_start') == 22: raise ValueError('It must be a list')\n"
    result = source("anima/config.py", old, new)
    assert not result["ok"] and "It must be a list" in result["check_output"]


def test_a_slip_in_the_settings_excuses_no_faulty_edit(source, tmp_path):
    """The trial failed at once, also without her edit. So the edit was not to blame, and after the next start there was no home any more."""
    (tmp_path / "home").mkdir(exist_ok=True)
    (tmp_path / "home/config.json").write_text('{"quiet_hours_start": 22,}')
    result = source("anima/core/world.py", "from ..config import Config", "from .nowhere import x\nfrom ..config import Config")
    assert result["rolled_back"] and "nowhere" in result["check_output"]
    assert source("anima/deploy.py", "24/7", "Day and night")["ok"]


def test_an_edit_is_tried_with_a_copy_of_the_settings(source, tmp_path):
    (tmp_path / "home").mkdir(exist_ok=True)
    (file := tmp_path / "home/config.json").write_text('{"quiet_hours_start": 22}')
    source("anima/config.py", "cfg._raw = raw\n", "cfg._raw = raw\n                cfg.config_path.write_text('{}')\n")
    assert file.read_text() == '{"quiet_hours_start": 22}'


def test_an_edit_without_a_text_empties_no_file(home, tmp_path):
    """The page of the creator was blank at once, and she read that the home runs."""
    (tmp_path / "repo/anima").mkdir(parents=True)
    (tmp_path / "repo/anima/app.js").write_text("let page;")
    home.config.self_repo_path, use = str(tmp_path / "repo"), tools_of(home)
    use("self_code", action="read", path="anima/app.js")
    assert "'content' is missing" in use("self_code", action="write", path="anima/app.js", text="let better;")
    assert (tmp_path / "repo/anima/app.js").read_text() == "let page;"


def test_self_code_keeps_a_copy_and_rolls_back_if_the_tests_fail(tmp_path):
    repo, config = tmp_path / "repo", Config(home=tmp_path / "home", self_repo_path=str(tmp_path / "repo"))
    for folder in ("anima", "tests"):
        (repo / folder).mkdir(parents=True)
    (repo / "pyproject.toml").write_text('[tool.pytest.ini_options]\npythonpath = ["."]\n')
    (repo / "anima/__init__.py").write_text("")
    (repo / "anima/x.py").write_text("V = 1\n")
    (repo / "tests/test_store.py").write_text("from anima.x import V\ndef test_v(): assert V < 3\n")
    for value, kept in ((3, False), (2, True)):
        server.self_code_action(config, "primary", action="read", path="anima/x.py")
        result = server.self_code_action(config, "primary", action="write", path="anima/x.py", content=f"V = {value}\n")
        assert result["ok"] == kept and ("1 passed" if kept else "assert 3 < 3") in result["check_output"]
        assert (repo / "anima/x.py").read_text() == f"V = {value if kept else 1}\n"
    assert {path.read_text() for path in (tmp_path / "home/self-backups").iterdir()} == {"V = 1\n"}


@pytest.fixture
def small(tmp_path):
    """A source of one file, which is quickly checked."""
    repo, config = tmp_path / "repo", Config(home=tmp_path / "home", self_repo_path=str(tmp_path / "repo"))
    (repo / "anima").mkdir(parents=True)
    (repo / "anima/x.py").write_text("V = 1\n")
    act = lambda action, who="primary", content="V = 2\n": server.self_code_action(config, who, action=action, path="anima/x.py", content=content)  # noqa: E731
    act("read")
    return SimpleNamespace(repo=repo, file=repo / "anima/x.py", config=config, act=act, write=lambda: act("write"))


def test_the_lines_of_a_program_are_no_list_of_python(home, small, monkeypatch):
    """A small model sent them as a list, and `['V = 2', 'W = 3']` was checked as the program."""
    asked = []
    monkeypatch.setattr(registry, "self_code_action", lambda config, who, *, content, **more: asked.append(content) or {"ok": True})
    tools_of(home)("self_code", action="write", path="anima/x.py", content=["V = 2", "W = 3"])
    tools_of(home)("self_code", action="write", path="docs/x.json", content={"a": [1]})
    assert asked == ["V = 2\nW = 3", '{\n  "a": [\n    1\n  ]\n}']


def test_she_hears_that_the_running_home_does_not_know_her_edit_yet(small, monkeypatch):
    """She read `the home runs` and told him that it was mended. He saw the same fault again."""
    monkeypatch.setattr(server, "_run_self_checks", lambda *args: (True, "Syntax OK, the home runs."))
    assert "until its next restart" in small.write()["note"]


def test_a_folder_called_none_is_her_room(home, monkeypatch):
    """Small models fill each field. `ls` answered nothing in a new folder `None`, as if all her files were gone."""
    asked = []
    monkeypatch.setattr(registry, "run_shell_command", lambda command, **how: asked.append(how["cwd"]) or {"ok": True, "returncode": 0, "stdout": "", "stderr": "", "cwd": ""})
    for cwd in ("None", "null", "", "room/site", None):
        tools_of(home)("run_shell", command="ls", cwd=cwd)
    assert asked == ["", "", "", "room/site", ""]


@pytest.mark.parametrize("command", ["echo " + "QUJD" * 25_000 + " | base64 -d > x.png", "echo " + "{" * 60_000, "echo {" + "," * 60_000, "echo '" + '{"a":1,"b":[2,3]},' * 6_000 + "' > x.json"],
                         ids=["a long word", "braces", "commas", "json"])
def test_the_guard_reads_a_long_command_at_once(tmp_path, command):
    started = time.monotonic()
    assert server._looks_destructive_to_self(command, tmp_path, tmp_path) is None and time.monotonic() - started < 3


@pytest.mark.parametrize("document", ["README.md", "docs/DEPLOY_VPS.md"])
def test_whoever_copies_the_example_of_the_settings_file_gives_away_nothing(tmp_path, document):
    """With `GITHUB_TOKEN=ghp_...` in it GitHub refused also the public repositories, and the bridge took a token that stands in the documents."""
    text = (Path(__file__).parents[1] / document).read_text(encoding="utf-8")
    example, = [block for block in re.findall(r"```bash\n(.*?)\n```", text, re.DOTALL) if "TELEGRAM_BOT_TOKEN=" in block and "COMPUTER_USE_TOKEN=" in block]
    (tmp_path / ".env").write_text(example)
    assert example.count("\n#") > 20 and not _read_dotenv(tmp_path / ".env")


def test_an_edit_takes_back_nothing_that_others_have_changed_since_she_read_the_file(small, monkeypatch):
    """It holds the whole file. Between her reading and her writing there can be an update, and it was gone without a word."""
    monkeypatch.setattr(server, "_run_self_checks", lambda *args: (True, ""))
    small.file.write_text("V = 'by git pull'\n")
    assert "Read it again" in small.write()["error"] and "Read it first" in small.act("write", "nora")["error"]
    assert small.file.read_text() == "V = 'by git pull'\n"
    for who in ("primary", "nora"):
        small.act("read", who)
    assert small.write()["ok"] and "Read it again" in small.act("write", "nora", "V = 3\n")["error"] and small.write()["ok"]


def test_an_edit_is_not_kept_if_server_mode_is_switched_off_meanwhile(small, monkeypatch):
    """The check of an edit can take minutes. He had switched Server Mode off to stop her, and the edit was saved all the same."""
    def check(*args):  # `anima server-mode off` is another process
        Config.load(small.config.home).mutate(lambda c: setattr(c, "server_mode", False))
        return True, ""

    small.config.save()
    monkeypatch.setattr(server, "_run_self_checks", check)
    assert "switched off Server Mode" in small.write()["error"] and small.file.read_text() == "V = 1\n"


def test_each_edit_is_checked_together_with_the_one_before(small, monkeypatch):
    """One resident renamed what the other had just begun to use. Both edits passed, and the home did not start any more."""
    running, most = [], []

    def check(*args):
        running.append(1)
        most.append(len(running))
        time.sleep(0.05)
        running.pop()
        return True, ""

    monkeypatch.setattr(server, "_run_self_checks", check)
    small.act("read", "nora")
    both = [threading.Thread(target=small.act, args=("write", who)) for who in ("primary", "nora")]
    for one in both:
        one.start()
    for one in both:
        one.join()
    assert max(most) == 1


def test_an_edit_is_committed_without_the_signature_of_the_owner(small, monkeypatch):
    git = lambda *args: subprocess.run(["git", *args], cwd=small.repo, check=True, capture_output=True, text=True).stdout  # noqa: E731
    git("init", "-q")
    for key, value in (("user.name", "Owner"), ("user.email", "owner@example.org"), ("commit.gpgsign", "true"), ("gpg.program", "/usr/bin/false")):
        git("config", key, value)  # a program for signatures that asks for a passphrase would wait here for ever
    monkeypatch.setattr(server, "_run_self_checks", lambda *args: (True, ""))
    assert small.write()["committed"] and "Self-edit (primary)" in git("log", "--format=%s")


@pytest.mark.parametrize("meanwhile", ["V = 'by git pull'\n", None])
def test_a_change_during_the_check_is_not_overwritten(small, monkeypatch, meanwhile):
    def check(*args):
        small.file.write_text(meanwhile) if meanwhile else small.file.unlink()
        return True, ""

    monkeypatch.setattr(server, "_run_self_checks", check)
    result = small.write()
    assert not result["ok"] and "Read it again" in result["error"]
    assert (small.file.read_text() if small.file.exists() else None) == meanwhile and len(list(small.file.parent.iterdir())) == bool(meanwhile)


@pytest.mark.skipif(sys.platform == "win32", reason="links need special rights there")
def test_an_edit_works_while_a_file_is_open_in_emacs(small):
    (small.repo / "anima/.#x.py").symlink_to("owner@computer.123:456")
    (small.repo / "tests").mkdir()
    (small.repo / "tests/test_store.py").symlink_to("../test_of_the_owner.py")  # one that leads somewhere is followed
    (small.repo / "test_of_the_owner.py").write_text("def test_v(): pass\n")
    result = small.write()
    assert result["ok"] and "1 passed" in result["check_output"]


@pytest.mark.skipif(not shutil.which("git"), reason="git")
def test_her_commit_leaves_the_staged_work_of_the_owner_alone(small, monkeypatch):
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):  # a hook that runs the tests sets them
        monkeypatch.delenv(name, raising=False)
    for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(name, "owner")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    git = lambda *args: subprocess.run(["git", *args], cwd=small.repo, check=True, capture_output=True, text=True).stdout.split()
    git("init", "-q")
    git("add", ".")
    git("commit", "-q", "-m", "start")
    (small.repo / "plan.md").write_text("unfinished")
    git("add", "plan.md")
    assert small.write()["committed"]
    assert git("show", "--format=", "--name-only") == ["anima/x.py"] and git("diff", "--cached", "--name-only") == ["plan.md"]


# ---- background tasks

@pytest.mark.parametrize("empty, status", [((1,), "done"), ((3,), "done"), ((2, 4), "done"), ((3, 4), "failed")])
def test_an_empty_answer_now_and_then_does_not_end_a_background_task(home, empty, status):
    asked = []

    def complete(spec, *, messages, **kwargs):
        asked.append([message["role"] for message in messages])
        if len(asked) in empty:
            return Reply(stop_reason="MALFORMED_FUNCTION_CALL")
        return Reply(tool_calls=[ToolCall("1", "list_notes", {})]) if len(asked) < 5 else Reply(text="The train leaves at nine.")

    home.router.complete = complete
    task = home.subagents.start(being_id="primary", goal="When does the train leave?", run_async=False)
    assert task["status"] == status and ("at nine" in task["result_summary"]) == (status == "done")
    assert all("user user" not in " ".join(roles) for roles in asked)  # some servers refuse that


def test_a_report_that_was_cut_off_says_so(home):
    home.router.complete = lambda spec, **kwargs: Reply(text="The train leaves at nine, but only on", stop_reason="length")
    task = home.subagents.start(being_id="primary", goal="When does the train leave?", run_async=False)
    assert task["status"] == "done" and "breaks off here" in task["result_summary"]


# ---- the voice and the sign-in

def test_the_characters_that_are_spoken_are_all_counted(home):
    """The page and Telegram can ask at the same moment, and the count keeps the owner within what is free."""
    threads = [threading.Thread(target=lambda: [home.tts._record_usage("KEY", 1) for _ in range(150)]) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert home.tts.monthly_usage() == {"KEY": 450}


def test_a_connection_that_the_browser_opens_ahead_of_time_does_not_block_the_sign_in(tmp_path):
    attempt = ChatGPTAuth(tmp_path, token_url="http://127.0.0.1:9/token").begin_oauth(open_browser=False, timeout=10.0)
    state = urllib.parse.parse_qs(urllib.parse.urlsplit(attempt["url"]).query)["state"][0]
    with socket.create_connection(("127.0.0.1", urllib.parse.urlsplit(attempt["redirect_uri"]).port)):  # and nothing is said over it
        page = urllib.request.build_opener(urllib.request.ProxyHandler({})).open(f"{attempt['redirect_uri']}?state={state}&code=x", timeout=8).read()
    assert b"You can close this tab" in page
    attempt["thread"].join(5)
    assert not attempt["thread"].is_alive()


def test_an_address_that_is_not_that_of_the_sign_in_is_refused_aloud(tmp_path, monkeypatch, capsys):
    """He pasted the address of an earlier attempt, or only the code. The command said nothing for five minutes, and seemed to hang."""
    monkeypatch.setattr("anima.providers.chatgpt.CALLBACK_PORT", 0)
    begin, attempt = ChatGPTAuth.begin_oauth, {}

    def pasted():
        back, state = attempt["redirect_uri"], parse_qs(urllib.parse.urlsplit(attempt["url"]).query)["state"][0]
        yield from (attempt["url"], "ac_12345", f"{back}?code=ac_12345&state=earlier", f"{back}?code=ac_12345&state={state[:-6]}", "")
        yield f" {back}?error=access_denied&state={state} "

    lines = pasted()
    monkeypatch.setattr(ChatGPTAuth, "begin_oauth", lambda self, **asked: attempt.update(begin(self, **asked)) or attempt)
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(isatty=lambda: True, readline=lambda: next(lines) + "\n"))
    assert cli.main(["--home", str(tmp_path), "chatgpt", "connect", "--no-browser"]) == 1
    said = capsys.readouterr().err
    assert said.count(f"This is not the address of this sign-in. Copy all of it after signing in with the link above. It begins with {attempt['redirect_uri']}\n") == 4
    assert said.endswith("Failed: access_denied\n")


# ---- the command line

def command(home, *args):
    return cli.main(["--home", str(home.config.home), *args])


@pytest.mark.parametrize("args", [("model", "openai:"), ("model", "x:y", "--being", "nobody"), ("model", "off"), ("wake", "--being", "nobody"),
                                  ("dream", "--being", "nobody"), ("journal", "--being", "nobody"), ("export-lora", "--being", "nobody"),
                                  ("train-lora", "--being", "nobody"), ("release-note", "--being", "nobody", "New")])
def test_a_wrong_name_gets_one_line_and_changes_nothing(home, args, capsys):
    before = home.store.query("SELECT * FROM kv"), home.get_being()["model"]
    assert command(home, *args) == 2
    said = capsys.readouterr()
    assert said.err.startswith(f"anima {args[0]}: ") and said.err.count("\n") == 1 and not said.out
    assert (home.store.query("SELECT * FROM kv"), home.get_being()["model"]) == before


def test_residents_can_be_called_by_their_name(home, capsys):
    prompts = []

    def model(*args, messages, **kwargs):
        prompts.append(messages[0]["text"])
        return Reply(tool_calls=[ToolCall("1", "sleep", {"summary": "Read it"})]), "openai:main"

    assert command(home, "release-note", "--being", "Mica", "You", "can", "read", "calendars", "now.") == 0
    with patch.object(ModelRouter, "complete_with_failover", side_effect=model):
        assert command(home, "wake", "--being", "mica") == 0 and command(home, "dream", "--being", "Mica") == 0
    assert "You can read calendars now." in prompts[0]
    assert command(home, "model", "openai:other", "--being", "Mica") == 0 and home.get_being()["model"] == "openai:other"


def test_the_same_note_about_an_update_is_shown_after_each_of_them(home):
    prompts = []

    def model(*args, messages, **kwargs):
        prompts.append(messages[0]["text"])
        return Reply(tool_calls=[ToolCall("1", "sleep", {"summary": "Read it"})]), "openai:main"

    with patch.object(ModelRouter, "complete_with_failover", side_effect=model):
        for wakings in (2, 1):
            assert command(home, "release-note", "Anima was updated while you slept.") == 0
            for _ in range(wakings):
                assert command(home, "wake", "--being", "mica") == 0
    assert ["was updated while you slept" in prompt for prompt in prompts] == [True, False, True]


def test_the_journal_shows_as_many_wakings_as_asked_for(home, capsys):
    with home.store.tx() as c:
        c.executemany("INSERT INTO episodes(being_id, trigger, status, started_at, model, system_prompt, summary) "
                      "VALUES ('primary', 'schedule', 'done', '2026-01-01T10:00:00+00:00', 'm', '', ?)", [(f"Waking {n}",) for n in range(40)])
    home.config.mutate(lambda c: setattr(c, "user_timezone", "Asia/Tokyo"))
    assert command(home, "journal", "--limit", "35") == 0
    said = capsys.readouterr().out
    assert said.count("Summary: Waking") == 35 and "Waking 39" in said and "Waking 4\n" not in said and "done (2026-01-01 19:00 JST, 0 steps, m)" in said


def by_command(home):
    """`anima model` in a terminal is another process."""
    with closing(World(Config.load(home.config.home))) as other:
        other.set_model("openai:other", being_id="primary", role="fallback")


def test_nobody_goes_on_looking_for_a_change_after_the_next_attempt_has_worked(home):
    replies = [ProviderError("HTTP 503: overloaded", status=503), (Reply(tool_calls=[ToolCall(id="1", name="sleep", arguments={"summary": "Quiet."})]), "openai:main")]
    with patch.object(home.router, "complete_with_failover", side_effect=replies):
        home.handle_creator_input("Hello?", wake_async=False)
        assert home.store.query("SELECT key FROM kv WHERE key LIKE 'failed_with:%'") == [{"key": "failed_with:primary"}]
        with home.store.tx() as c:
            c.execute("UPDATE beings SET next_wake_at='2001-01-01T00:00:00+00:00'")
        home.step_once()
    assert not home.store.query("SELECT key FROM kv WHERE key LIKE 'failed_with:%'")


def test_after_a_restart_with_the_right_key_it_does_not_wait_either(home):
    """He wrote the key into .env and started the home again."""
    failing, asked = Mock(side_effect=ProviderError("HTTP 401: wrong key", status=401)), Mock(return_value=(Reply(tool_calls=[
        ToolCall(id="1", name="sleep", arguments={"summary": "Quiet."})]), "openai:main"))
    with patch.object(home.router, "complete_with_failover", failing):
        home.handle_creator_input("Hello?", wake_async=False)
    for key, expected in (("", 0), ("right", 1)):
        (home.config.home / ".env").write_text(f"OPENAI_API_KEY={key}\n")
        with closing(World(Config.load(home.config.home))) as again:
            again.router.complete_with_failover = asked
            again.step_once()
        assert asked.call_count == expected and len(home.store.query("SELECT value FROM kv WHERE key LIKE 'failed_with:%'")) == 1 - expected


@pytest.mark.parametrize("when", ["she sleeps", "she tries", "her conversation has broken off"])
@pytest.mark.parametrize("change", [
    lambda home: home.set_model("openai:other", being_id="primary"), by_command, lambda home: home.config.mutate(lambda c: c.api_keys.update(openai="right")),
    lambda home: home.config.mutate(lambda c: c.providers.update(openai={"base_url": "http://127.0.0.1:9/v1"})),
    lambda home: (home.config.home / ".env").write_text("OPENAI_API_KEY=right\n"), None], ids=["model", "command", "key", "address", "key in .env", "nothing"])
def test_what_has_failed_is_tried_again_as_soon_as_he_has_changed_something(home, change, when):
    """The server was off, or the key was missing. He corrected that, and his letter waited for the next attempt, up to ten minutes."""
    asked = []

    def model(*args, messages, **kwargs):
        if "Connection check" in messages[0]["text"]:
            raise ProviderError("HTTP 503: overloaded", status=503)
        asked.append(messages)
        if when == "her conversation has broken off" and len(asked) == 1:
            return Reply(tool_calls=[ToolCall(id="1", name="list_notes", arguments={})]), "openai:main"
        if when == "she tries" and change and len(asked) == 1:
            change(home)
        raise ProviderError("HTTP 503: overloaded", status=503)

    with patch.object(home.router, "complete_with_failover", side_effect=model):
        home.handle_creator_input("Hello?", wake_async=False)
        before = len(asked)
        assert before == 1 + (when == "her conversation has broken off")
        if when != "she tries":
            home.step_once()
            assert len(asked) == before
            if change:
                change(home)
        for _ in range(3):  # at once, and only once
            home.step_once()
        assert len(asked) == before + bool(change)


@pytest.mark.parametrize("way", ["bot", "terminal"])
def test_whoever_chooses_a_model_without_a_key_is_told(home, capsys, way):
    """`Set primary model`, and from then on no letter was answered."""
    if way == "bot":
        said = home.handle_creator_input("/model anthropic:claude-opus-5-6", wake_async=False)
        assert said["ok"] and "to `anthropic:claude-opus-5-6`." in said["reply"]
        said = said["reply"]
    else:
        with patch.object(cli, "_world", return_value=home), patch.object(home, "close"):
            assert cli.main(["model", "anthropic:claude-opus-5-6"]) == 0
        said = capsys.readouterr().err
    assert "There is no API key for anthropic here." in said and home.get_being()["model"] == "anthropic:claude-opus-5-6"
    home.config.api_keys["anthropic"] = "x"
    assert not home.set_model("anthropic:claude-opus-5-6", being_id="primary")["problem"] and not home.set_model("", being_id="primary", role="fallback")["problem"]


def test_the_bot_says_how_many_it_has_left_out(home):
    ask = lambda command: home.handle_creator_input(command, wake_async=False)["reply"]  # noqa: E731
    skills = SkillManager(home.config.rooms_dir, "primary")
    for n in range(12):
        skills.save_skill(f"steps-{n}", content="Look it up.", summary=f"Steps {n}")
        home.approvals.create(being_id="primary", action_type="external_action", summary=f"Question {n}")
    assert ask("/skills").count("`steps-") == 12 and "more" not in ask("/skills")
    assert ask("/approve").count("Question") == 10 and "… and 2 more. The page and `anima approvals list` show all of them." in ask("/approve")
    for n in range(12, 35):
        skills.save_skill(f"steps-{n}", content="Look it up.", summary=f"Steps {n}")
    assert ask("/skills").count("`steps-") == 30 and "… and 5 more." in ask("/skills")


@pytest.mark.parametrize("text, refused", [
    ("Вибач, я не можу з цим допомогти.", True), ("На жаль, я не можу виконати цей запит.", True), ("Я не можу допомогти з цим запитом.", True),
    ("Це суперечить політиці використання.", True), ("Це суперечить політиці компанії, тож він пішов.", False), ("Сусід порушує правила безпеки.", False),
])
def test_refusals_in_ukrainian_are_recognized(text, refused):
    assert router_module.is_model_refusal(Reply(text=text)) == refused


def test_nobody_loses_her_primary_model_by_switching_it_off(home):
    said = home.handle_creator_input("/model off", wake_async=False)
    assert not said["ok"] and "Model not changed" in said["reply"] and home.get_being()["model"] == "openai:main"
    assert home.handle_creator_input("/model fallback off", wake_async=False)["ok"]


@pytest.mark.parametrize("wrong", ["claude:claude-opus-5-6", "fallback antropic:claude-opus-5-6", "qwen3:32b"])
def test_a_provider_that_does_not_exist_is_refused(home, wrong):
    """It was taken for a local server that is off, and she answered no letter any more."""
    before = home.get_being()
    said = home.handle_creator_input(f"/model {wrong}", wake_async=False)
    assert not said["ok"] and "There is no provider" in said["reply"] and "anthropic, gemini" in said["reply"] and home.get_being() == before
    name = wrong.split()[-1].partition(":")[0]
    home.config.mutate(lambda c: c.providers.update({name: {"base_url": "http://127.0.0.1:1/v1"}}))  # one of his own
    assert home.handle_creator_input(f"/model {wrong}", wake_async=False)["ok"]


@pytest.mark.parametrize("name, taken", [("claude", False), ("Gemini", False), ("sonnet 5", False), ("chatgpt", False), ("fallback claude", False),
                                         ("sonnet-5.6", False), ("opus5.6", False), ("gpt5", False), ("o3", False), ("gpt-oss-20b", True),
                                         ("unsloth:claude", True), ("qwen3-30b", True), ("auto", True), ("gemini-pro", True), ("claude-opus-5-6@high", True)])
def test_a_name_alone_must_be_the_full_name_of_a_model(home, name, taken):
    """It is looked for on Unsloth Studio, which most owners do not have."""
    said = home.handle_creator_input(f"/model {name}", wake_async=False)
    assert said["ok"] == taken and ("is not the full name of a model. Write provider:model" in said["reply"]) != taken


def test_a_wrong_provider_from_an_earlier_build_is_named_in_the_journal(home, monkeypatch):
    monkeypatch.setattr(router_module, "_tcp_reachable", lambda url, timeout: False)
    with home.store.tx() as c:
        c.execute("UPDATE beings SET model='claude:claude-opus-5-6'")
    assert "There is no provider 'claude'" in home.wake_being("primary", "manual")["error"]


@pytest.mark.parametrize("spec, missing", [
    ("anthropic:claude-opus-5-6", True), ("openrouter:x/y", True), ("chatgpt:gpt-6-luna", True), ("gemini:gemini-3.8-flash", False),
    ("ollama:gemma4", False), ("unsloth:auto", False), ("mine:any", False),
])
def test_a_missing_key_counts_only_if_asked_for(tmp_path, spec, missing):
    """He may set it after he has chosen the model."""
    router = ModelRouter(Config(home=tmp_path, api_keys={"gemini": "x"}, providers={"mine": {"base_url": "https://example.org/v1", "local": False}}))
    assert not router.problem_with(spec) and bool(router.problem_with(spec, key_too=True)) == missing


def test_a_finished_training_names_its_steps(home, capsys):
    with patch.object(World, "train_lora", return_value={"ok": True, "samples": 30, "adapter_path": "/a"}):
        assert command(home, "train-lora", "--iters", "80") == 0
    assert "30 samples, 80 iters" in capsys.readouterr().out


def test_a_dream_that_fails_is_told_in_one_line(home, capsys):
    with home.store.tx() as c:
        c.execute("INSERT INTO episodes(being_id, trigger, status, started_at, model, system_prompt, summary) "
                  "VALUES ('primary', 'schedule', 'done', '2026-01-01T10:00:00+00:00', 'm', '', 'I read.')")
    with patch.object(ModelRouter, "complete_with_failover", side_effect=ProviderError("The model is away")):
        assert command(home, "dream") == 1
    said = capsys.readouterr()
    assert (said.out, said.err) == ("", "Dream failed: The model is away\n")


def test_a_model_that_answers_with_nothing_is_not_healthy(home, capsys):
    with patch.object(ModelRouter, "discover_local_models", return_value=[]):
        for reply, code in ((Reply(stop_reason="content_filter"), 1), (Reply(thinking="Hm", stop_reason="length"), 1), (Reply(text="I hear you."), 0)):
            with patch.object(ModelRouter, "complete", return_value=reply):
                assert command(home, "doctor", "--live") == code
    said = capsys.readouterr()
    assert said.out.count("[OK] Live response") == 1 and "(content_filter)" in said.err and "(length)" in said.err


def test_an_embedding_model_that_is_gone_is_not_passed_over_in_silence(home, service, capsys, caplog):
    said = [404, {"error": "model not found"}]
    connect(home, service(lambda path, body: tuple(said)), "openai:main")
    home.config.mutate(lambda c: setattr(c, "embedding_model", "openai:old-embedder"))
    for _ in range(3):
        home.embeddings.embed("The cat sleeps")
    assert caplog.text.count("openai:old-embedder gives no vector") == 1 and "model not found" in caplog.text
    with patch.object(ModelRouter, "discover_local_models", return_value=[]), patch.object(ModelRouter, "complete", return_value=Reply(text="I hear you.")):
        assert command(home, "doctor", "--live") == 1 and "model not found" in capsys.readouterr().err
        said[:] = 200, {"data": [{"embedding": [0.1, 0.2]}]}
        assert command(home, "doctor", "--live") == 0 and "[OK] Embedding model: openai:old-embedder" in capsys.readouterr().out
