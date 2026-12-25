"""Models get the parameters that they take, commands and backups end cleanly, and what the command line says is true."""

import io
import json
import os
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs

import pytest

from anima import cli
from anima import store as store_module
from anima.config import Config
from anima.core.being import BeingRoom
from anima.core.world import World
from anima.providers import router as router_module
from anima.providers.base import ProviderError, Reply, ToolCall, http_json
from anima.providers.chatgpt import PLAN_SCOPE, ChatGPTAuth
from anima.providers.router import ModelRouter
from anima.store import Store, damage_in
from anima.tools import server
from anima.tools.output_buffer import OutputBuffer
from anima.tools.registry import MONITOR_SETTINGS, TOOL_SCHEMAS, ToolContext, execute_tool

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
    """A local server. `answers` gets the path and the body, and returns a status and an object."""
    servers = []

    def serve(answers):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass

            def do_GET(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                status, said = answers(self.path, body)
                data = json.dumps(said).encode()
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


def test_a_background_task_gives_the_signatures_back_too(home, service):
    seen = []
    connect(home, service(gemini(seen, [STEPS[0], None])), "gemini:gemini-3-flash-preview")
    task = home.subagents.start(being_id="primary", goal="When does the train leave?", run_async=False)
    assert task["result_summary"] == "At nine." and seen == [[], [["thought1"]]]


@pytest.mark.parametrize("model, signature", [("gemini-3-pro-preview", "skip_thought_signature_validator"), ("gemini-2.5-flash", None)])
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
    ("gemini:gemini-2.5-pro", {"generationConfig": {"maxOutputTokens": 4096, "temperature": 0.75}}),
])
def test_a_model_gets_no_parameter_that_it_refuses(tmp_path, service, model, expected):
    assert sent(tmp_path, service, model) == expected


@pytest.mark.parametrize("model, expected", [
    ("openai:o3@medium", {"reasoning_effort": "medium"}), ("unsloth:any@low", {"reasoning_effort": "low"}),
    ("anthropic:claude-opus-5-6@xhigh", {"output_config": {"effort": "xhigh"}}), ("anthropic:claude-sonnet-4-6@xhigh", {"output_config": {"effort": "high"}}),
    ("anthropic:claude-opus-4-5@none", {"output_config": {"effort": "low"}}), ("anthropic:claude-haiku-4-5@high", {}),
    ("gemini:gemini-3.1-pro-preview@medium", {"thinkingConfig": {"thinkingLevel": "medium"}}),
    ("gemini:gemini-3.1-pro-preview@none", {"thinkingConfig": {"thinkingLevel": "low"}}),
    ("gemini:gemini-flash-latest@none", {"thinkingConfig": {"thinkingLevel": "minimal"}}),
    ("gemini:gemini-2.5-flash@medium", {"thinkingConfig": {"thinkingBudget": 8192}, "maxOutputTokens": 4096 + 8192}),
    ("gemini:gemini-2.5-flash@none", {"thinkingConfig": {"thinkingBudget": 0}}), ("gemini:gemini-2.5-pro@none", {"thinkingConfig": {"thinkingBudget": 128}}),
    ("gemini:gemini-2.0-flash@high", {}), ("ollama:gpt-oss:20b@xhigh", {"think": "high"}), ("ollama:qwen3@none", {"think": False}), ("ollama:qwen3@high", {}),
])
def test_the_effort_reaches_each_service_in_its_own_words(tmp_path, service, model, expected):
    got = sent(tmp_path, service, model)
    got |= got.pop("generationConfig", {})
    usual = {"max_tokens", "max_completion_tokens", "temperature", "options"} | ({"maxOutputTokens"} - set(expected))
    assert {key: value for key, value in got.items() if key not in usual} == expected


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


@pytest.mark.parametrize("header, seconds", [("7", 7.0), ("Fri, 25 Dec 2026 10:00:00 GMT", 0.0), (None, 0.0)])
def test_the_pause_that_a_provider_asks_for_is_read(header, seconds):
    refusal = urllib.error.HTTPError("http://x/v1", 429, "Too Many Requests", {"Retry-After": header} if header else {}, io.BytesIO(b"slow down"))
    with patch.object(urllib.request.OpenerDirector, "open", side_effect=refusal), pytest.raises(ProviderError) as caught:
        http_json("http://x/v1", payload={})
    assert (caught.value.status, caught.value.retry_after) == (429, seconds)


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


@pytest.mark.skipif(sys.platform == "win32", reason="sh")
def test_a_command_that_times_out_is_stopped_and_what_it_has_left_behind_is_not(tmp_path):
    beat = "while true; do echo x >> {}; sleep 0.05; done"
    (tmp_path / "own_group.py").write_text("""import os, signal, sys, time
os.setpgid(0, 0)
signal.signal(signal.SIGTERM, lambda *args: (open("saved", "w").close(), sys.exit()))
while True:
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
        for pid in ((tmp_path / "pid").read_text(), said.get("quick", {}).get("stdout")):
            if pid:
                os.kill(int(pid), 9)


# ---- her own code

@pytest.fixture
def source(tmp_path):
    """A copy of the source without tests, so that only the start of the home decides."""
    repo = tmp_path / "repo"
    shutil.copytree(Path(cli.__file__).parent, repo / "anima", ignore=shutil.ignore_patterns("__pycache__"))
    config = Config(home=tmp_path / "home", self_repo_path=str(repo))

    def edit(path, old, new):
        before = (repo / path).read_text()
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


def test_self_code_keeps_a_copy_and_rolls_back_if_the_tests_fail(tmp_path):
    repo, config = tmp_path / "repo", Config(home=tmp_path / "home", self_repo_path=str(tmp_path / "repo"))
    for folder in ("anima", "tests"):
        (repo / folder).mkdir(parents=True)
    (repo / "pyproject.toml").write_text('[tool.pytest.ini_options]\npythonpath = ["."]\n')
    (repo / "anima/__init__.py").write_text("")
    (repo / "anima/x.py").write_text("V = 1\n")
    (repo / "tests/test_store.py").write_text("from anima.x import V\ndef test_v(): assert V < 3\n")
    for value, kept in ((3, False), (2, True)):
        result = server.self_code_action(config, "primary", action="write", path="anima/x.py", content=f"V = {value}\n")
        assert result["ok"] == kept and ("1 passed" if kept else "assert 3 < 3") in result["check_output"]
        assert (repo / "anima/x.py").read_text() == f"V = {value if kept else 1}\n"
    assert {path.read_text() for path in (tmp_path / "home/self-backups").iterdir()} == {"V = 1\n"}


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


def test_the_journal_shows_as_many_wakings_as_asked_for(home, capsys):
    with home.store.tx() as c:
        c.executemany("INSERT INTO episodes(being_id, trigger, status, started_at, model, system_prompt, summary) "
                      "VALUES ('primary', 'schedule', 'done', '2026-01-01T10:00:00+00:00', 'm', '', ?)", [(f"Waking {n}",) for n in range(40)])
    assert command(home, "journal", "--limit", "35") == 0
    said = capsys.readouterr().out
    assert said.count("Summary: Waking") == 35 and "Waking 39" in said and "Waking 4\n" not in said


def test_nobody_loses_her_primary_model_by_switching_it_off(home):
    said = home.handle_creator_input("/model off", wake_async=False)
    assert not said["ok"] and "Model not changed" in said["reply"] and home.get_being()["model"] == "openai:main"
    assert home.handle_creator_input("/model fallback off", wake_async=False)["ok"]


def test_a_finished_training_names_its_steps(home, capsys):
    with patch.object(World, "train_lora", return_value={"ok": True, "samples": 30, "adapter_path": "/a"}):
        assert command(home, "train-lora", "--iters", "80") == 0
    assert "30 samples, 80 iters" in capsys.readouterr().out
