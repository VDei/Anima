"""Regressions: settings shared between processes, bad Telegram updates, and wakings cut off by an error."""

from __future__ import annotations

import http.client
import json
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import closing, contextmanager, suppress
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator

import pytest

from anima import cli
from anima.channels.telegram import TelegramBridge
from anima.config import Config
from anima.core.being import create_being_record
from anima.core.world import World
from anima.providers.base import ProviderError, Reply, ToolCall, http_json
from anima.tools.registry import available_tools
from anima.web.server import create_server, run_ui

from homes import SILENT

CHAT_ID = "555"
NOWHERE = {"kind": "openai", "base_url": "http://127.0.0.1:1/v1", "local": True}  # nothing listens there


@pytest.fixture(autouse=True)
def loopback_only(monkeypatch) -> Iterator[None]:
    """No test here may reach a real provider or Telegram, not even by accident."""
    lookup = socket.getaddrinfo
    escaped: list[Any] = []

    def guarded(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host != "127.0.0.1":
            escaped.append(host)
            raise OSError(f"blocked by the test suite: {host}")
        return lookup(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", guarded)
    yield
    assert escaped == []


@pytest.fixture
def home(tmp_path: Path) -> Iterator[World]:
    """A running home whose settings came from disk, as in `anima ui` and `anima run`."""
    Config(
        home=tmp_path,
        default_model="nowhere:test-model",
        providers={"nowhere": NOWHERE},
        telegram_bot_token="TEST_TOKEN",
        telegram_chat_id=CHAT_ID,
        **SILENT,
    ).save()
    world = World(Config.load(tmp_path))
    world.ensure_initialized()
    yield world
    world.close()


def _cli(world: World, *args: str) -> None:
    """Run an `anima` command the way a second process would: with its own Config."""
    assert cli.main(["--home", str(world.config.home), *args]) == 0


def _on_disk(world: World) -> dict[str, Any]:
    return json.loads(world.config.config_path.read_text(encoding="utf-8"))


@contextmanager
def _serve(handler: type[BaseHTTPRequestHandler]) -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


# ---- 1. Settings changed by another process ----


def test_cli_switches_reach_a_running_home_on_the_next_heartbeat(home: World) -> None:
    home.set_paused(True)  # a paused home still has to notice
    assert {"run_shell", "self_code", "computer_use"} <= {t["name"] for t in available_tools(home.config)}

    _cli(home, "server-mode", "off")
    _cli(home, "computer", "mode", "off")
    home.pulse()

    assert not {"run_shell", "self_code", "computer_use"} & {t["name"] for t in available_tools(home.config)}


def test_background_heartbeat_applies_a_cli_switch(home: World) -> None:
    home.set_paused(True)
    home.start_background(interval=0.02)
    _cli(home, "server-mode", "off")
    deadline = time.monotonic() + 10
    while home.config.server_mode and time.monotonic() < deadline:
        time.sleep(0.01)
    assert home.config.server_mode is False


def test_server_mode_off_stops_the_shell_in_the_middle_of_a_waking(home: World) -> None:
    # A scheduled waking occupies the heartbeat thread, so waiting for the next heartbeat is not enough.
    marker = home.config.home / "shell-ran.txt"
    shell = {"command": f"echo ran >> '{marker}'"}
    steps = 0

    def think(*args: Any, **kwargs: Any) -> Reply:
        nonlocal steps
        steps += 1
        if steps == 2:
            _cli(home, "server-mode", "off")
        if steps <= 2:
            return Reply(tool_calls=[ToolCall(id=f"t{steps}", name="run_shell", arguments=shell)])
        return Reply(tool_calls=[ToolCall(id="end", name="sleep", arguments={"summary": "Done."})])

    home.router.complete = think  # type: ignore[method-assign]
    assert home.step_once()[0]["ok"]

    assert marker.read_text(encoding="utf-8").splitlines() == ["ran"]


def test_waking_begins_with_the_settings_of_the_cli(home: World) -> None:
    offered: set[str] = set()

    def think(*args: Any, tools: list[dict[str, Any]], **kwargs: Any) -> Reply:
        offered.update(t["name"] for t in tools)
        return Reply(tool_calls=[ToolCall(id="end", name="sleep", arguments={"summary": "Done."})])

    home.router.complete = think  # type: ignore[method-assign]
    _cli(home, "server-mode", "off")
    assert home.wake_being("primary", "creator")["ok"]
    assert "sleep" in offered and "run_shell" not in offered


def test_saving_one_setting_does_not_revert_another_process(home: World) -> None:
    _cli(home, "server-mode", "off")
    # The running home saves something else before it had a chance to notice.
    assert home.handle_creator_input("/voice always")["ok"]

    assert _on_disk(home)["server_mode"] is False
    assert _on_disk(home)["tts_voice_mode"] == "always"
    assert home.config.server_mode is False


def test_last_save_wins_when_both_processes_change_the_same_setting(home: World) -> None:
    other = Config.load(home.config.home)
    other.tts_voice = "Kore"
    other.save()
    assert home.config.mutate(lambda c: setattr(c, "tts_voice", "Puck"))["ok"]
    assert _on_disk(home)["tts_voice"] == "Puck"


def test_command_that_sets_a_value_back_is_not_lost(home: World) -> None:
    # The home still remembers the old values, so its own command looks like no change at all.
    other = Config.load(home.config.home)
    other.tts_voice_mode = "always"
    other.default_model = "nowhere:other"
    other.save()
    assert home.handle_creator_input("/voice auto")["ok"]
    home.set_model("nowhere:test-model")  # for everyone, and so the default
    for cfg in (home.config, Config.load(home.config.home)):
        assert cfg.tts_voice_mode == "auto"
        assert cfg.default_model == "nowhere:test-model"


def test_model_switch_that_cannot_be_saved_changes_nothing(home: World) -> None:
    home.config.config_path.write_text('{"oops": 1,}', encoding="utf-8")
    with pytest.raises(OSError, match="not valid JSON"):
        home.set_model("nowhere:other")
    assert home.get_being("primary")["model"] == "nowhere:test-model"  # type: ignore[index]
    assert home.config.default_model == "nowhere:test-model"


def test_api_keys_and_provider_urls_merge_entry_by_entry(home: World) -> None:
    home.config.mutate(lambda c: c.api_keys.update(openai="old", groq="gone"))

    other = Config.load(home.config.home)
    other.api_keys["openai"] = "new"
    del other.api_keys["groq"]
    other.providers["splash"] = {"base_url": "http://mac:8000/v1"}
    other.save()

    with home.config.locked():
        home.config.api_keys["gemini"] = "mine"
        home.config.providers.setdefault("unsloth", {})["base_url"] = "http://mac:8888/v1"
        home.config.save()

    for cfg in (home.config, Config.load(home.config.home)):
        assert cfg.api_keys == {"openai": "new", "gemini": "mine"}
        assert cfg.providers == {
            "nowhere": NOWHERE,
            "splash": {"base_url": "http://mac:8000/v1"},
            "unsloth": {"base_url": "http://mac:8888/v1"},
        }


def test_nested_setting_changed_twice_in_place_is_still_saved(home: World) -> None:
    other = Config.load(home.config.home)
    other.providers["unsloth"] = {"base_url": "http://a:1/v1"}
    other.save()
    home.pulse()
    # The web UI edits the adopted dict in place.
    with home.config.locked():
        home.config.providers["unsloth"]["base_url"] = "http://b:1/v1"
        home.config.save()
    assert _on_disk(home)["providers"]["unsloth"]["base_url"] == "http://b:1/v1"


def test_broken_or_partial_config_file_never_resets_a_running_home(home: World, caplog) -> None:
    home.config.mutate(lambda c: (setattr(c, "server_mode", False), c.api_keys.update(openai="k")))
    path = home.config.config_path

    path.write_text('{"server_mode": true,', encoding="utf-8")  # caught in the middle of a hand edit
    for _ in range(3):
        home.pulse()
    assert home.config.server_mode is False
    assert sum("were not applied" in r.message for r in caplog.records) == 1

    path.write_text('{"ui_language": "uk", "api_keys": "oops"}', encoding="utf-8")
    home.pulse()
    assert home.config.ui_language == "uk"
    assert home.config.server_mode is False  # a missing key says nothing, although its default is True
    assert home.config.api_keys == {"openai": "k"}

    path.unlink()
    home.config.refresh()
    assert home.config.ui_language == "uk"


def test_save_refuses_to_overwrite_a_hand_edit_it_cannot_read(home: World) -> None:
    path = home.config.config_path
    path.write_text('{"server_mode": false,}', encoding="utf-8")
    reply = home.handle_creator_input("/voice always")
    assert not reply["ok"] and "not valid JSON" in reply["reply"]
    assert home.config.tts_voice_mode == "auto"
    assert path.read_text(encoding="utf-8") == '{"server_mode": false,}'

    path.write_text('{"server_mode": false}', encoding="utf-8")
    assert home.handle_creator_input("/voice always")["ok"]
    assert _on_disk(home) == {"server_mode": False, "tts_voice_mode": "always"}  # nothing that nobody has set


def test_change_is_applied_once_an_unreadable_file_becomes_readable(home: World, monkeypatch) -> None:
    _cli(home, "server-mode", "off")
    read_text = Path.read_text

    def too_many_open_files(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == home.config.config_path:
            raise OSError("Too many open files")
        return read_text(self, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(Path, "read_text", too_many_open_files)
        home.pulse()
    assert home.config.server_mode is True
    home.pulse()  # the file itself has not changed since
    assert home.config.server_mode is False


def test_save_keeps_settings_this_version_does_not_know(home: World) -> None:
    raw = _on_disk(home) | {"setting_from_a_newer_version": ["x"]}
    home.config.config_path.write_text(json.dumps(raw), encoding="utf-8")
    assert home.config.mutate(lambda c: setattr(c, "tts_voice", "Puck"))["ok"]
    assert _on_disk(home)["setting_from_a_newer_version"] == ["x"]


@pytest.mark.parametrize("rest", ["", ', "server_mode": null, "api_keys": "oops"'])
def test_cli_command_after_a_partial_hand_edit_does_not_reset_the_home(home: World, rest: str) -> None:
    home.config.mutate(lambda c: (setattr(c, "server_mode", False), c.api_keys.update(openai="k")))
    home.config.config_path.write_text(f'{{"ui_language": "uk"{rest}}}', encoding="utf-8")
    _cli(home, "computer", "backend", "native")  # knows only defaults for the rest, so it must not save them
    home.pulse()
    assert home.config.server_mode is False
    assert home.config.api_keys == {"openai": "k"}
    assert home.config.telegram_chat_id == CHAT_ID
    assert home.config.ui_language == "uk"
    assert home.config.computer_use_backend == "native"


def test_command_counts_even_where_it_sets_the_default(home: World) -> None:
    home.config.mutate(lambda c: setattr(c, "computer_use_mode", "always"))
    home.config.config_path.write_text("{}", encoding="utf-8")
    _cli(home, "computer", "mode", "ask")
    home.pulse()
    assert home.config.computer_use_mode == "ask"


def test_line_removed_by_hand_stays_removed(home: World) -> None:
    home.config.mutate(lambda c: setattr(c, "telegram_bot_token", "SET_HERE"))
    other = Config.load(home.config.home)
    other.fallback_model = "nowhere:set-there"
    other.save()
    home.pulse()
    fresh = Config.load(home.config.home)

    raw = _on_disk(home)
    del raw["telegram_bot_token"], raw["fallback_model"]
    home.config.config_path.write_text(json.dumps(raw), encoding="utf-8")
    home.pulse()
    assert _on_disk(home) == raw
    for cfg in (home.config, fresh):
        assert cfg.mutate(lambda c: setattr(c, "tts_voice", "Puck"))["ok"]
        assert not {"telegram_bot_token", "fallback_model"} & set(_on_disk(home))  # the bot is off after a restart


def test_key_added_in_place_is_saved_although_the_file_has_no_keys(home: World) -> None:
    home.config.config_path.write_text('{"ui_language": "uk"}', encoding="utf-8")
    with home.config.locked():  # like the web UI
        home.config.api_keys["openai"] = "k"
        home.config.save()
    raw = _on_disk(home)
    assert set(raw) == {"ui_language", "api_keys"} and raw["ui_language"] == "uk"
    assert raw["api_keys"]["openai"] != "k"
    assert Config.load(home.config.home).api_keys == {"openai": "k"}


def test_new_home_gets_a_complete_config_file(tmp_path: Path) -> None:
    Config.load(tmp_path).save()
    raw = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert raw == Config(home=tmp_path).to_dict()


def test_failed_save_leaves_the_other_process_change_alone(home: World, monkeypatch) -> None:
    _cli(home, "server-mode", "off")

    def disk_full(*args: Any) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr("anima.config.os.replace", disk_full)
        assert not home.config.mutate(lambda c: setattr(c, "tts_voice", "Puck"))["ok"]
    assert home.config.tts_voice == "Leda"

    assert home.config.mutate(lambda c: setattr(c, "tts_voice", "Kore"))["ok"]
    assert _on_disk(home)["server_mode"] is False
    assert _on_disk(home)["tts_voice"] == "Kore"


def test_saving_works_on_a_file_system_without_locks(home: World, monkeypatch) -> None:
    fcntl = pytest.importorskip("fcntl")

    def not_supported(*args: Any) -> None:
        raise OSError("Operation not supported")

    monkeypatch.setattr(fcntl, "flock", not_supported)
    assert home.config.mutate(lambda c: setattr(c, "tts_voice", "Puck"))["ok"]
    assert _on_disk(home)["tts_voice"] == "Puck"


def test_parallel_saves_from_several_processes_lose_nothing(tmp_path: Path) -> None:
    pytest.importorskip("fcntl")
    Config(home=tmp_path).save()
    script = (
        "import sys\n"
        "from anima.config import Config\n"
        "cfg = Config.load(sys.argv[1])\n"
        "for n in range(20):\n"
        "    cfg.api_keys[f'{sys.argv[2]}-{n}'] = 'x'\n"
        "    cfg.save()\n"
    )
    repo = Path(__file__).resolve().parents[1]
    procs = [
        subprocess.Popen([sys.executable, "-c", script, str(tmp_path), name], cwd=repo)
        for name in ("a", "b", "c", "d")
    ]
    assert [p.wait(timeout=60) for p in procs] == [0, 0, 0, 0]
    assert len(Config.load(tmp_path).api_keys) == 80


def test_router_follows_a_provider_url_changed_on_disk(home: World) -> None:
    # Otherwise a new API key would go to the old host.
    old, new, fallback = (f"http://127.0.0.1:{port}/v1" for port in (1, 2, 3))

    def set_url(url: str) -> None:
        other = Config.load(home.config.home)
        other.providers["local"] = {"kind": "openai", "local": True, "base_url": url, "fallback_urls": [fallback]}
        other.save()
        home.pulse()

    set_url(old)
    with pytest.raises(ProviderError):
        home.router.complete("local:any", system="", messages=[])
    home.router._resolved_urls["local"] = fallback  # the server was found at the fallback address
    with pytest.raises(ProviderError, match=f"{fallback} is unreachable"):
        home.router.complete("local:any", system="", messages=[])
    set_url(new)
    with pytest.raises(ProviderError, match=f"{new} is unreachable"):
        home.router.complete("local:any", system="", messages=[])
    home.router._resolved_urls["local"] = fallback
    home.config.providers["local"]["fallback_urls"] = []
    with pytest.raises(ProviderError, match=f"{new} is unreachable"):
        home.router.complete("local:any", system="", messages=[])


def test_router_follows_a_provider_url_that_is_changed_back(home: World, monkeypatch) -> None:
    old, new = "http://127.0.0.1:1/v1", "http://127.0.0.1:2/v1"

    def list_models(url: str, **kwargs: Any) -> list[dict[str, Any]]:
        if url == new:
            return [{"id": "m"}]
        raise ProviderError("unreachable", retryable=True)

    monkeypatch.setattr("anima.providers.router.list_openai_compat_models", list_models)
    monkeypatch.setattr("anima.providers.router.list_ollama_models", list_models)
    home.config.providers["splash"] = {"base_url": old, "fallback_urls": []}
    for _ in range(2):
        with pytest.raises(ProviderError, match=f"{old} is unreachable"):
            home.router.complete("splash:any", system="", messages=[])
        home.config.providers["splash"]["base_url"] = new
        home.router.discover_local_models()  # `/model` or the model dialog
        home.config.providers["splash"]["base_url"] = old


def test_web_ui_and_cli_see_each_other_without_waiting_for_a_heartbeat(home: World) -> None:
    server = create_server(home, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        _cli(home, "server-mode", "off")
        with urllib.request.urlopen(f"{url}/api/state", timeout=10) as resp:
            assert json.load(resp)["server_mode"] is False  # the settings form is filled from this
        _cli(home, "server-mode", "on")

        def post(settings: dict[str, Any]) -> None:
            body, headers = json.dumps(settings).encode(), {"Content-Type": "application/json"}
            urllib.request.urlopen(urllib.request.Request(f"{url}/api/settings", body, headers), timeout=10).close()

        post({"server_mode": False})
        assert _on_disk(home)["server_mode"] is False  # switched off in the form after the CLI switched it on

        for _ in range(2):  # the same key typed again after its line was removed by hand
            post({"api_keys": {"openai": "k"}})
            assert Config.load(home.config.home).api_keys == {"openai": "k"}
            home.config.config_path.write_text('{"ui_language": "uk"}', encoding="utf-8")

        home.config.config_path.write_text('{"ui_language": "uk",}', encoding="utf-8")
        with pytest.raises(urllib.error.HTTPError):
            post({"tts_voice_mode": "always"})
        home.config.config_path.write_text('{"ui_language": "uk"}', encoding="utf-8")
        post({"web_enabled": False})  # a refused save must not make the next one write everything
        assert "telegram_bot_token" not in _on_disk(home)
    finally:
        server.shutdown()
        server.server_close()


def test_save_retries_what_could_not_start_even_if_nothing_was_changed(home: World) -> None:
    with socket.socket() as busy:  # e.g. the Tailscale address was not up yet
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        port = busy.getsockname()[1]
        home.config.mutate(lambda c: (setattr(c, "federation_enabled", True), setattr(c, "federation_token", "secret"),
                                      setattr(c, "federation_listen_port", port)))
        home.set_paused(True)
        home.start_daemon()
        assert home.federation._http_server is None
    home.router._resolved_urls["unsloth"] = "http://127.0.0.1:1/v1"
    server = create_server(home, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/api/settings"
        headers = {"Content-Type": "application/json"}
        urllib.request.urlopen(urllib.request.Request(url, b'{"api_keys": {}}', headers), timeout=10).close()
    finally:
        server.shutdown()
        server.server_close()
    assert home.federation._http_server is not None
    assert "unsloth" not in home.router._resolved_urls


def test_federation_listener_follows_settings_changed_on_disk(home: World, monkeypatch) -> None:
    monkeypatch.setattr(Config, "_lookup_env_or_dotenv", lambda *args: "")  # not the operator's own token
    home.set_paused(True)
    home.start_daemon()
    with socket.socket() as one, socket.socket() as two:
        one.bind(("127.0.0.1", 0))
        two.bind(("127.0.0.1", 0))
        ports = one.getsockname()[1], two.getsockname()[1]

    def edit(**settings: Any) -> Any:
        raw = _on_disk(home) | settings
        home.config.config_path.write_text(json.dumps(raw), encoding="utf-8")
        home.pulse()
        return home.federation._http_server

    assert edit(federation_enabled=True, federation_listen_port=ports[0]) is None  # without a token nobody could be let in
    first = edit(federation_token="secret")
    assert first.server_address[1] == ports[0]
    home.pulse()
    assert home.federation._http_server is first  # not restarted at every heartbeat
    assert edit(federation_listen_port=ports[1]).server_address[1] == ports[1]
    home.stop_background()
    assert home.federation._http_server is None
    home.start_daemon()
    assert home.federation._http_server.server_address[1] == ports[1]
    assert edit(federation_token="") is None
    assert edit(federation_token="secret").server_address[1] == ports[1]
    assert edit(federation_enabled=False) is None


def test_mistyped_bot_token_does_not_replace_the_working_one(home: World, monkeypatch, capsys) -> None:
    def refuse(status: int):
        def verify_bot(self: TelegramBridge) -> dict[str, Any]:
            raise urllib.error.HTTPError("", status, "refused", {}, None)  # type: ignore[arg-type]
        return verify_bot

    monkeypatch.setattr(TelegramBridge, "verify_bot", lambda self: {"result": {"username": "anima_bot"}})
    _cli(home, "telegram", "--token", "1:GOOD", "--chat-id", "777")
    assert (Config.load(home.config.home).telegram_bot_token, _on_disk(home)["telegram_chat_id"]) == ("1:GOOD", "777")

    args = ["--home", str(home.config.home), "telegram", "--token", "1:TYPO"]
    for status in (401, 404):
        monkeypatch.setattr(TelegramBridge, "verify_bot", refuse(status))
        assert cli.main(args) == 1
        assert Config.load(home.config.home).telegram_bot_token == "1:GOOD"
        assert "nothing was saved" in capsys.readouterr().err.lower()

    monkeypatch.setattr(TelegramBridge, "verify_bot", refuse(503))  # cannot tell: keep it, as when set up offline
    assert cli.main(args) == 1
    assert Config.load(home.config.home).telegram_bot_token == "1:TYPO"
    assert cli.main([*args[:2], "telegram", "--chat-id", "@vlad"]) == 1 and "The chat ID is a number" in capsys.readouterr().err
    assert _on_disk(home)["telegram_chat_id"] == "777"


@pytest.mark.parametrize("token", ["123456:AAH broken", "123456:AAH\nbroken", "123456:AAH\u2026", "123456:\u0410\u0410H"])
def test_bot_token_damaged_by_copy_and_paste_does_not_replace_the_working_one(home: World, token: str, capsys) -> None:
    assert cli.main(["--home", str(home.config.home), "telegram", "--token", token]) == 1
    assert Config.load(home.config.home).telegram_bot_token == "TEST_TOKEN"
    assert "nothing was saved" in capsys.readouterr().err.lower()


# ---- 2. A bad Telegram update must not hold back the ones behind it ----


class BotApi:
    """Loopback Bot API: serves queued updates, records sent texts, and fails on request."""

    def __init__(self) -> None:
        self.updates: list[dict[str, Any]] = []
        self.next_id = 100  # every bot has a count of its own
        self.strict = False  # take everything before the offset for read, whatever the offset is
        self.offsets: list[int] = []  # as asked for by the home
        self.sent: list[str] = []
        self.file_errors: dict[str, tuple[int, str]] = {}  # file_id -> (status, description)
        self.failing_sends = 0  # how many of the next texts are lost
        self.html = False  # answer errors with a web page, as a proxy does

    def push(self, **message: Any) -> int:
        uid = self.next_id
        self.next_id += 1
        chat = {"id": int(CHAT_ID), "type": "private"}
        self.updates.append({"update_id": uid, "message": {"message_id": uid, "chat": chat, **message}})
        return uid

    def answer(self, method: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if method == "getUpdates":
            self.offsets.append(payload["offset"])
            # The real server ignores an offset more than 10 ahead of its count, see TQueue::get in tdlib/td.
            if self.strict or payload["offset"] <= self.next_id + 10:
                self.updates = [u for u in self.updates if u["update_id"] >= payload["offset"]]
            return 200, {"ok": True, "result": self.updates}
        if method == "getFile":
            status, description = self.file_errors[payload["file_id"]]
            return status, {"ok": False, "error_code": status, "description": description}
        if self.failing_sends:
            self.failing_sends -= 1
            return 502, {"ok": False, "description": "unavailable"}
        self.sent.append(payload["text"])
        return 200, {"ok": True, "result": {"message_id": 900 + len(self.sent)}}


@pytest.fixture
def bot() -> Iterator[BotApi]:
    api = BotApi()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            status, body = api.answer(self.path.rsplit("/", 1)[-1], payload)
            raw = b"<html>sorry</html>" if api.html and status != 200 else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    with _serve(Handler) as url:
        api.url = url  # type: ignore[attr-defined]
        yield api


@pytest.fixture
def bridge(home: World, bot: BotApi) -> TelegramBridge:
    home.set_paused(True)  # letters are stored, nobody wakes
    return TelegramBridge(home, api_base=bot.url)  # type: ignore[attr-defined]


def _letters(world: World) -> list[str]:
    rows = world.store.query("SELECT content FROM messages WHERE sender_type = 'creator' ORDER BY id")
    return [r["content"] for r in rows]


def test_permanently_bad_updates_do_not_hold_back_revoke_computer(
    home: World, bot: BotApi, bridge: TelegramBridge, caplog
) -> None:
    home.router.complete = lambda *a, **k: Reply(text="A quiet day.")  # type: ignore[method-assign]
    home.wake_being("primary", "schedule")  # something to dream about

    def offline(*args: Any, **kwargs: Any) -> Reply:
        raise ProviderError("model is offline", retryable=True)

    home.router.complete = offline  # type: ignore[method-assign]
    home.computer.grant_access(30)
    bot.file_errors["huge"] = (400, "Bad Request: file is too big")

    bot.push(text="/model unsloth:")
    bot.push(text="/dream")
    scan = {"file_id": "huge", "file_name": "scan.png", "mime_type": "image/png", "file_size": 25_000_000}
    bot.push(document=scan, caption="look")
    bot.push(text="/revoke_computer")
    last = bot.push(text="hello")

    bridge.poll_once()
    for thread in threading.enumerate():
        if thread.name == "anima-dream":  # its result follows when it is there
            thread.join(30)

    assert home.computer.status()["active"] is False
    assert _letters(home) == [
        "look\n\n[Creator sent a file, but it could not be received: HTTP 400: Bad Request: file is too big]",
        "hello",
    ]
    assert home.store.kv_get("telegram_offset") == last + 1
    bot.sent.remove("Dream failed: model is offline")
    assert bot.sent == [
        "Model not changed: Missing model name in specification 'unsloth:'",
        "⚠️ The file you sent could not be received: HTTP 400: Bad Request: file is too big",
        "Computer Use access revoked.",
    ]
    assert [r.levelname for r in caplog.records if r.name == "anima.telegram"] == ["WARNING"]


@pytest.mark.parametrize("at", ["@", "@ "])
def test_command_in_the_caption_of_a_file_that_cannot_be_had_runs_as_typed(
    home: World, bot: BotApi, bridge: TelegramBridge, at: str
) -> None:
    name = home.get_being("primary")["name"]  # type: ignore[index]
    bot.file_errors["huge"] = (400, "Bad Request: file is too big")
    bot.push(document={"file_id": "huge", "file_name": "a.txt"}, caption=f"{at}{name} /allow_computer 10")
    bridge.poll_once()
    assert bot.sent[0].startswith("Computer Use granted for 10 minutes")

    # The reply gets lost, but that does not mean that the command was skipped.
    bot.sent.clear()
    bot.failing_sends = 1
    bot.push(document={"file_id": "huge", "file_name": "a.txt"}, caption="/revoke_computer")
    bridge.poll_once()
    assert home.computer.status()["active"] is False
    assert bot.sent == ["⚠️ The file you sent could not be received: HTTP 400: Bad Request: file is too big"]


def test_update_that_breaks_the_code_is_skipped_with_a_note(
    home: World, bot: BotApi, bridge: TelegramBridge, monkeypatch, caplog
) -> None:
    receive = home.handle_creator_input

    def broken(text: str, **kwargs: Any) -> dict[str, Any]:
        if text == "boom":
            raise KeyError("https://api.telegram.org/botTEST_TOKEN/x")
        return receive(text, **kwargs)

    monkeypatch.setattr(home, "handle_creator_input", broken)
    bot.push(text="boom")
    bot.push(text="hello")
    bridge.poll_once()
    assert _letters(home) == ["hello"]
    assert len(bot.sent) == 1 and "skipped" in bot.sent[0] and "KeyError" in bot.sent[0]
    assert "TEST_TOKEN" not in bot.sent[0] + caplog.text


def test_update_that_fails_twice_and_a_note_that_gets_lost_do_not_stop_the_queue(
    home: World, bot: BotApi, bridge: TelegramBridge, monkeypatch
) -> None:
    receive = home.handle_creator_input

    def broken(text: str, **kwargs: Any) -> dict[str, Any]:
        if text.startswith("boom"):
            raise KeyError("x")
        return receive(text, **kwargs)

    monkeypatch.setattr(home, "handle_creator_input", broken)
    bot.file_errors["photo"] = (400, "Bad Request: file is too big")
    bot.push(photo=[{"file_id": "photo"}], caption="boom")
    bot.push(text="one")
    bridge.poll_once()
    assert len(bot.sent) == 1 and "skipped" in bot.sent[0]

    bot.failing_sends = 1
    bot.push(text="boom")
    bot.push(text="two")
    bridge.poll_once()
    assert _letters(home) == ["one", "two"]


def test_lone_at_sign_does_not_hold_back_the_next_letter(home: World, bot: BotApi, bridge: TelegramBridge) -> None:
    bot.push(text="@")
    bot.push(text="@ ")
    bot.push(text="hello")
    bridge.poll_once()
    assert _letters(home) == ["hello"]
    assert [text.split(".")[0] for text in bot.sent] == ["Unknown or ambiguous recipient"] * 2


@pytest.mark.parametrize(
    ("status", "description", "html"),
    [
        (502, "later", False),
        (502, "later", True),
        (429, "later", False),
        (400, "Bad Request: wrong file_id or the file is temporarily unavailable", False),
    ],
)
def test_transient_failure_is_retried_a_limited_number_of_times(
    home: World, bot: BotApi, bridge: TelegramBridge, status: int, description: str, html: bool
) -> None:
    home.computer.grant_access(30)
    bot.html = html
    bot.file_errors["photo"] = (status, description)
    first = bot.push(photo=[{"file_id": "photo"}])
    last = bot.push(text="/revoke_computer")

    for _ in range(2):
        with pytest.raises(urllib.error.HTTPError):
            bridge.poll_once()
        assert not home.store.kv_get("telegram_offset", 0) > first  # still in Telegram's queue
        assert bot.sent == []

    bridge.poll_once()
    assert home.computer.status()["active"] is False
    assert home.store.kv_get("telegram_offset") == last + 1
    assert [f"a photo, but it could not be received: HTTP {status}" in text for text in _letters(home)] == [True]
    assert f"The photo you sent could not be received: HTTP {status}" in bot.sent[0]


@pytest.mark.parametrize(
    ("error", "attempts"),
    [
        (OSError("reset"), 3),
        (json.JSONDecodeError("Expecting value", "<html>", 0), 3),  # the answer was garbled, not the update
        (urllib.error.HTTPError("", 408, "Timeout", {}, None), 3),  # type: ignore[arg-type]
        (urllib.error.HTTPError("", 302, "Found", {}, None), 3),  # type: ignore[arg-type]
        (urllib.error.HTTPError("", 403, "Forbidden", {}, None), 1),  # type: ignore[arg-type]
        (ValueError("x"), 1),
        (AttributeError("x"), 1),
    ],
)
def test_only_errors_that_may_pass_are_worth_another_attempt(
    bot: BotApi, bridge: TelegramBridge, monkeypatch, error: Exception, attempts: int
) -> None:
    made = 0

    def fail(updates: list[dict[str, Any]]) -> int:
        nonlocal made
        made += 1
        raise error

    monkeypatch.setattr(bridge, "_handle_updates", fail)
    bot.push(text="hi")
    for _ in range(5):
        try:
            bridge.poll_once()
        except type(error):
            pass
    assert made == attempts


def test_every_update_gets_its_own_attempts(home: World, bot: BotApi, bridge: TelegramBridge, monkeypatch) -> None:
    receive = home.handle_creator_input
    hiccups = ["one", "one", "two", "two"]

    def flaky(text: str, **kwargs: Any) -> dict[str, Any]:
        if text in hiccups:
            hiccups.remove(text)
            raise OSError("hiccup")
        return receive(text, **kwargs)

    monkeypatch.setattr(home, "handle_creator_input", flaky)
    bot.push(text="one")
    bot.push(text="two")
    for _ in range(4):
        with pytest.raises(OSError, match="hiccup"):
            bridge.poll_once()
    bridge.poll_once()
    assert _letters(home) == ["one", "two"]
    assert bot.sent == []


def test_locked_database_does_not_use_up_the_attempts(
    home: World, bot: BotApi, bridge: TelegramBridge, monkeypatch
) -> None:
    home.computer.grant_access(30)
    bot.push(text="/revoke_computer")

    def locked() -> None:
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patched:
        patched.setattr(home.store, "tx", locked)
        for _ in range(5):
            with pytest.raises(sqlite3.OperationalError):
                bridge.poll_once()
    bridge.poll_once()
    assert home.computer.status()["active"] is False
    assert bot.sent == ["Computer Use access revoked."]


def test_letter_whose_photo_is_lost_waits_for_a_locked_database(
    home: World, bot: BotApi, bridge: TelegramBridge, monkeypatch
) -> None:
    bot.file_errors["photo"] = (400, "Bad Request: file is too big")
    bot.push(photo=[{"file_id": "photo"}], caption="keep me")

    def locked(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patched:
        patched.setattr(home, "handle_creator_input", locked)
        for _ in range(4):
            with pytest.raises(sqlite3.OperationalError):
                bridge.poll_once()
    bridge.poll_once()
    assert [text.split("\n")[0] for text in _letters(home)] == ["keep me"]


def test_download_cut_off_half_way_is_not_taken_for_the_whole_file(home: World, bridge: TelegramBridge) -> None:
    class Half(CutOff):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", "10")
            self.end_headers()
            self.wfile.write(b"12345")
            self.close_connection = True

    with _serve(Half) as url:
        bridge.api_base = url
        bridge._call = lambda *a, **k: {"result": {"file_path": "photos/1.jpg"}}  # type: ignore[method-assign]
        with pytest.raises(http.client.IncompleteRead):
            bridge._download_file("photo")


def test_failed_reply_does_not_repeat_the_command(home: World, bot: BotApi, bridge: TelegramBridge) -> None:
    bot.failing_sends = 1
    bot.push(text="/allow_computer 10")
    last = bot.push(text="hello")
    bridge.poll_once()
    bridge.poll_once()

    granted = home.store.query("SELECT id FROM events WHERE kind = 'computer_use_granted'")
    assert len(granted) == 1
    assert _letters(home) == ["hello"]
    assert home.store.kv_get("telegram_offset") == last + 1


def test_only_the_paired_chat_is_told_about_a_skipped_message(
    home: World, bot: BotApi, bridge: TelegramBridge, monkeypatch
) -> None:
    home.config.mutate(lambda c: setattr(c, "telegram_chat_id", ""))

    def disk_full() -> None:
        raise OSError("disk full")

    monkeypatch.setattr(home.config, "save", disk_full)
    last = bot.push(text="let me in")
    for _ in range(2):
        with pytest.raises(RuntimeError, match="auto-paired"):
            bridge.poll_once()
    bridge.poll_once()
    assert home.store.kv_get("telegram_offset") == last + 1
    assert bot.sent == []


@pytest.fixture(params=[False, True], ids=["ignores-future-offset", "strict"])
def either_server(request, bot: BotApi) -> BotApi:
    bot.strict = request.param
    return bot


def _use_bot(world: World, bot: BotApi, token: str, next_id: int, updates: list[dict[str, Any]] | None = None) -> None:
    """Like `anima telegram --token`: from now on another bot answers, with a queue and a count of its own."""
    world.config.mutate(lambda c: setattr(c, "telegram_bot_token", token))
    bot.updates, bot.next_id = updates or [], next_id


def _pass_time(world: World, **span: int) -> None:
    then = (datetime.now(timezone.utc) - timedelta(**span)).isoformat(timespec="seconds")
    with world.store.tx() as c:
        c.execute("UPDATE kv SET updated_at = ?", (then,))
        c.execute("UPDATE messages SET created_at = ?", (then,))


def _grants(world: World) -> int:
    return len(world.store.query("SELECT id FROM events WHERE kind = 'computer_use_granted'"))


@pytest.mark.parametrize("next_id", [50, 700, 5000])  # below, among, and above the numbers seen before
@pytest.mark.parametrize("change", ["another bot", "quiet week", "first bot again after a quiet week"])
def test_updates_of_another_count_are_handled_exactly_once(
    home: World, either_server: BotApi, bridge: TelegramBridge, change: str, next_id: int
) -> None:
    bot = either_server
    _use_bot(home, bot, "111:AAA", 700)
    bot.push(text="before")
    bot.next_id = 900
    bot.push(text="before, too")
    bridge.poll_once()
    if change == "another bot":
        _use_bot(home, bot, "222:BBB", next_id)
    else:
        if change != "quiet week":
            _use_bot(home, bot, "222:BBB", 50)
        bridge.poll_once()
        _pass_time(home, days=8)
        _use_bot(home, bot, "111:AAA", next_id)
    bot.push(text="after")
    bot.push(text="/allow_computer 10")
    for _ in range(3):
        bridge.poll_once()
    assert _letters(home) == ["before", "before, too", "after"]
    assert _grants(home) == 1
    assert bot.updates == []  # and all of them are confirmed

    bot.next_id = max(bot.next_id, 890)  # on its way up the count may pass the numbers from before
    bot.push(text="later")
    bridge.poll_once()
    assert _letters(home)[-1] == "later"


def test_going_back_to_the_first_bot_repeats_nothing(
    home: World, either_server: BotApi, bridge: TelegramBridge
) -> None:
    bot = either_server
    _use_bot(home, bot, "111:AAA", 900)
    bot.push(text="/allow_computer 10")
    bridge.poll_once()  # carried out, but Telegram learns that only from the next poll
    first_bot = bot.updates
    _use_bot(home, bot, "222:BBB", 50)
    bot.push(text="to the second")
    bridge.poll_once()
    _use_bot(home, bot, "111:AAA", 901, first_bot)
    bot.push(text="to the first")
    for _ in range(3):
        bridge.poll_once()
    assert _grants(home) == 1
    assert _letters(home) == ["to the second", "to the first"]


def test_offset_is_kept_as_long_as_an_old_update_may_come_back(
    home: World, either_server: BotApi, bridge: TelegramBridge
) -> None:
    bot = either_server
    _use_bot(home, bot, "111:AAA", 900)
    bot.push(text="/allow_computer 10")
    bridge.poll_once()
    _pass_time(home, hours=24)  # the home was off meanwhile
    home.config.mutate(lambda c: setattr(c, "telegram_bot_token", "111:NEW"))  # the same bot after /revoke in BotFather
    bridge.poll_once()
    assert bot.offsets[-1] == 901
    assert _grants(home) == 1


def test_clock_that_is_set_right_after_a_batch_repeats_nothing(
    home: World, either_server: BotApi, bridge: TelegramBridge, monkeypatch
) -> None:
    bot = either_server
    _use_bot(home, bot, "111:AAA", 900)
    bot.push(text="/allow_computer 10")
    bot.push(text="/allow_computer 20")
    bridge.poll_once()
    advance, saved = bridge._advance_offset, []
    monkeypatch.setattr(bridge, "_advance_offset", lambda offset: saved.append(offset) or advance(offset))
    _pass_time(home, days=3)  # by the clock only, e.g. on a Raspberry Pi that was off for some days
    for _ in range(3):
        bridge.poll_once()
    assert _grants(home) == 2
    assert bot.updates == []
    assert set(saved) == {902}  # over both at once: an error in between must not leave one to be repeated


def test_idle_polls_write_nothing(home: World, bot: BotApi, bridge: TelegramBridge) -> None:
    _use_bot(home, bot, "111:AAA", 900)
    for _ in range(2):
        bot.push(text="hello")
        bridge.poll_once()
        bridge.poll_once()  # confirms the letter
        _pass_time(home, days=3)
        bridge.poll_once()  # puts the old offset aside
    before = home.store.conn.total_changes
    for _ in range(3):
        bridge.poll_once()
    assert home.store.conn.total_changes == before


@pytest.mark.parametrize("days", [0, 8])
def test_home_that_already_repeats_updates_recovers(
    home: World, bot: BotApi, bridge: TelegramBridge, days: int
) -> None:
    _use_bot(home, bot, "222:BBB", 50)
    bot.push(text="hello")
    bot.push(text="/allow_computer 10")
    bridge.poll_once()
    with home.store.tx() as c:  # what an earlier version leaves behind after a change of bot or a quiet week
        c.execute("DELETE FROM kv WHERE key LIKE 'telegram_offset%'")
        then = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        c.execute("INSERT INTO kv(key, value, updated_at) VALUES ('telegram_offset', '900', ?)", (then,))
    bridge = TelegramBridge(home, api_base=bridge.api_base)
    for _ in range(3):
        bridge.poll_once()
    assert _letters(home) == ["hello"]
    assert _grants(home) == 1  # protect a revoked grant even across an unscoped legacy cursor
    assert any("before the upgrade" in line for line in bot.sent)
    assert bot.updates == []


@pytest.mark.parametrize(("chat", "kind", "notes"), [(999, "message", 0), (int(CHAT_ID), "message_reaction", 1)])
def test_creator_is_told_about_own_updates_only(
    home: World, bot: BotApi, bridge: TelegramBridge, monkeypatch, chat: int, kind: str, notes: int
) -> None:
    def broken(updates: list[dict[str, Any]]) -> int:
        raise TypeError("boom")

    monkeypatch.setattr(bridge, "_handle_updates", broken)
    bot.updates.append({"update_id": 5, kind: {"message_id": 1, "chat": {"id": chat, "type": "private"}}})
    bridge.poll_once()
    assert home.store.kv_get("telegram_offset") == 6
    assert len(bot.sent) == notes


def test_chat_id_set_by_the_cli_beats_automatic_pairing(home: World, bot: BotApi, bridge: TelegramBridge) -> None:
    home.config.mutate(lambda c: setattr(c, "telegram_chat_id", ""))
    other = Config.load(home.config.home)
    other.telegram_chat_id = "777"
    other.save()
    bot.push(text="let me in")  # from chat 555, before the next heartbeat
    bridge.poll_once()
    assert _letters(home) == []
    assert _on_disk(home)["telegram_chat_id"] == home.config.telegram_chat_id == "777"


def test_bot_starts_once_a_token_is_set(home: World, bot: BotApi, bridge: TelegramBridge) -> None:
    home.config.mutate(lambda c: setattr(c, "telegram_bot_token", ""))
    bridge._stop.wait = lambda timeout=None: time.sleep(0.01)  # type: ignore[method-assign,assignment]
    bot.push(text="hello")
    bridge.start()
    other = Config.load(home.config.home)
    other.telegram_bot_token = "1:TEST_TOKEN"
    other.save()
    deadline = time.monotonic() + 10
    while not _letters(home) and time.monotonic() < deadline:
        time.sleep(0.01)
    bridge.stop()
    assert _letters(home) == ["hello"]


def test_bot_loop_survives_a_token_of_the_wrong_type(home: World, bot: BotApi, bridge: TelegramBridge) -> None:
    bridge._stop.wait = lambda timeout=None: time.sleep(0.01)  # type: ignore[method-assign,assignment]
    poll_once = bridge.poll_once
    switched_off = threading.Event()

    def edited_during_the_poll() -> int:
        bridge.poll_once = poll_once  # type: ignore[method-assign]
        home.config.telegram_bot_token = False  # type: ignore[assignment]  # a hand edit that switches the bot off
        switched_off.set()
        return 0

    bridge.poll_once = edited_during_the_poll  # type: ignore[method-assign]
    home.config.telegram_bot_token = "1:TEST_TOKEN"
    bot.push(text="hello")
    bridge.start()
    assert switched_off.wait(10)
    time.sleep(0.1)
    home.config.telegram_bot_token = "1:TEST_TOKEN"
    deadline = time.monotonic() + 10
    while not _letters(home) and time.monotonic() < deadline:
        time.sleep(0.01)
    bridge.stop()
    assert _letters(home) == ["hello"]


def test_web_home_starts_the_bot_loop_without_a_token(home: World, monkeypatch) -> None:
    class Started(Exception):
        pass

    def start(self: TelegramBridge) -> None:
        raise Started

    home.set_paused(True)
    home.config.mutate(lambda c: setattr(c, "telegram_bot_token", ""))
    monkeypatch.setattr(TelegramBridge, "start", start)
    with pytest.raises(Started):
        run_ui(home, port=0, open_browser=False)


# ---- 3. An error in the middle of a waking must not leave a being awake ----


class CutOff(BaseHTTPRequestHandler):
    """Announces a longer body than it sends, then hangs up."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *args: Any) -> None:
        return

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        self.send_header("Content-Length", "5000")
        self.end_headers()
        self.wfile.write(b'{"choices": [{"message": {"content": "Once upon')
        self.close_connection = True


class Healthy(CutOff):
    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        call = {"id": "s", "type": "function", "function": {"name": "sleep", "arguments": '{"summary": "Rested."}'}}
        raw = json.dumps({"choices": [{"message": {"content": "", "tool_calls": [call]}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def _assert_asleep_with_backoff(world: World) -> None:
    being = world.get_being("primary")
    assert being is not None
    assert being["status"] == "sleeping"
    assert being["state"]["active_episode_id"] is None
    wait = datetime.fromisoformat(being["next_wake_at"]) - datetime.now(timezone.utc)
    assert timedelta(minutes=9) < wait <= timedelta(minutes=10)
    assert world.store.query_one("SELECT status FROM episodes ORDER BY id DESC LIMIT 1") == {"status": "failed"}


def _break_down_unsaved(world: World, monkeypatch) -> None:
    """A waking during which the disk fills up, so that not even its failure can be saved. Then there is space again."""
    write = world.store.tx

    def disk_full() -> None:
        raise sqlite3.OperationalError("database or disk is full")

    def think(*args: Any, **kwargs: Any) -> Reply:
        monkeypatch.setattr(world.store, "tx", disk_full)
        return Reply(text="Hm.")

    world.router.complete = think  # type: ignore[method-assign]
    world.pulse()
    world.pulse()  # nothing can be written yet
    assert world.get_being("primary")["status"] == "awake"  # type: ignore[index]
    monkeypatch.setattr(world.store, "tx", write)


def test_reply_cut_off_mid_body_is_a_retryable_provider_error() -> None:
    with _serve(CutOff) as url:
        with pytest.raises(ProviderError, match="IncompleteRead") as caught:
            http_json(url, payload={})
    assert caught.value.retryable


def test_reply_cut_off_mid_body_fails_over_to_the_backup_model(home: World) -> None:
    with _serve(CutOff) as cut_off, _serve(Healthy) as healthy:
        home.config.providers = {
            "cloudy": {"kind": "openai", "base_url": cut_off, "local": False},
            "backup": {"kind": "openai", "base_url": healthy, "local": False},
        }
        home.set_model("cloudy:a", being_id="primary")
        home.set_model("backup:b", being_id="primary", role="fallback")
        res = home.wake_being("primary", "schedule")
    assert res["ok"] and res["summary"] == "Rested."
    assert home.store.query_one("SELECT model FROM episodes ORDER BY id DESC LIMIT 1") == {"model": "backup:b"}


def test_reply_cut_off_mid_body_without_a_backup_returns_her_to_sleep(home: World, monkeypatch) -> None:
    monkeypatch.setattr("anima.providers.router.time.sleep", lambda seconds: None)
    with _serve(CutOff) as url:
        home.config.providers = {"cloudy": {"kind": "openai", "base_url": url, "local": False}}
        home.set_model("cloudy:a", being_id="primary")
        res = home.wake_being("primary", "schedule")
    assert not res["ok"] and res["error"].startswith("Network error")
    _assert_asleep_with_backoff(home)


def test_unexpected_error_returns_her_to_sleep_and_she_wakes_again(home: World, caplog) -> None:
    def broken(*args: Any, **kwargs: Any) -> Reply:
        raise KeyError("choices")

    home.router.complete = broken  # type: ignore[method-assign]
    assert not home.step_once()[0]["ok"]
    assert home.store.query("SELECT summary FROM episodes") == [{"summary": "Unexpected error: KeyError: 'choices'"}]
    assert "Traceback" in caplog.text
    _assert_asleep_with_backoff(home)
    assert home.step_once() == []  # backing off

    home.router.complete = lambda *a, **k: Reply(text="Back again.")  # type: ignore[method-assign]
    with home.store.tx() as c:
        c.execute("UPDATE beings SET next_wake_at = '2000-01-01T00:00:00+00:00'")
    assert home.step_once()[0]["ok"]


@pytest.mark.parametrize("passes", [True, False])
def test_unexpected_error_after_a_saved_step_does_not_lose_the_letter(home: World, passes: bool) -> None:
    # The letter is marked read and exists only in this conversation by then.
    look = ToolCall(id="n", name="write_note", arguments={"title": "Door", "content": "Look it up."})
    answer = ToolCall(id="m", name="message_creator", arguments={"text": "It is 1234."})
    rest = ToolCall(id="s", name="sleep", arguments={"summary": "Done."})
    asked = 0

    def think(*args: Any, **kwargs: Any) -> Reply:
        nonlocal asked
        asked += 1
        if asked == 1:
            return Reply(tool_calls=[look])
        if asked == 2 or not passes:
            raise KeyError("choices")
        return Reply(tool_calls=[answer, rest])

    home.router.complete = think  # type: ignore[method-assign]
    assert not home.handle_creator_input("What is the door code?", wake_async=False)["episode"]["ok"]
    being = home.get_being("primary")
    assert being is not None and being["status"] == "sleeping"
    wait = datetime.fromisoformat(being["next_wake_at"]) - datetime.now(timezone.utc)
    assert timedelta(minutes=9) < wait <= timedelta(minutes=10)
    assert home.step_once() == []  # backing off

    for _ in range(1 if passes else 3):  # an error that stays ends the conversation in the end
        assert home.store.query("SELECT status FROM episodes") == [{"status": "running"}]
        home._resting.clear()
        with home.store.tx() as c:
            c.execute("UPDATE beings SET next_wake_at = '2000-01-01T00:00:00+00:00'")
        assert home.step_once()[0]["ok"] is passes
    assert home.store.query("SELECT status FROM episodes") == [{"status": "done" if passes else "failed"}]
    assert asked == (3 if passes else 5)
    assert ("It is 1234." in [m["content"] for m in home.conversation("primary")]) is passes


def test_signal_is_free_again_if_the_first_reply_cannot_be_saved(home: World) -> None:
    home.config.mutate(lambda c: (setattr(c, "life_partner_mode", True), setattr(c, "morning_briefing_enabled", True)))
    home.proactive.trigger_briefing("primary", wake_now=True)
    home.router.complete = lambda *a, **k: Reply(text="Good morning")  # type: ignore[method-assign]
    with home.store.tx() as c:
        c.execute("CREATE TRIGGER disk_full BEFORE UPDATE OF steps ON episodes BEGIN SELECT RAISE(ABORT, 'no space'); END")
    assert not home.wake_being("primary", "pending")["ok"]
    assert home.store.query("SELECT episode_id, consumed_at FROM life_signals") == [{"episode_id": None, "consumed_at": None}]


def test_api_key_in_an_error_is_not_stored(home: World) -> None:
    def broken(*args: Any, **kwargs: Any) -> Reply:
        raise ValueError(r"Invalid header value b'Bearer sk-proj-0123456789abcdef\r'")

    home.router.complete = broken  # type: ignore[method-assign]
    res = home.wake_being("primary")
    stored = home.store.query("SELECT detail AS text FROM events UNION ALL SELECT summary FROM episodes")
    assert "Invalid header value" in res["error"]
    assert "0123456789abcdef" not in res["error"] + str(stored)


@pytest.mark.parametrize("key", ["sk-secret\r", "\nsk-secret", "sk-\nsecret"])
def test_damaged_api_key_is_never_quoted_and_the_backup_model_takes_over(home: World, key: str, caplog) -> None:
    with pytest.raises(ProviderError) as caught:
        http_json("http://127.0.0.1:1/v1", headers={"Authorization": f"Bearer {key}"}, payload={})
    assert "secret" not in str(caught.value) and caught.value.__cause__ is None

    with _serve(Healthy) as url:
        home.config.providers = {
            "cloudy": {"kind": "openai", "base_url": url, "local": False},
            "backup": {"kind": "openai", "base_url": url, "local": False},
        }
        home.config.api_keys = {"cloudy": key}
        home.config.get_api_key = home.config.api_keys.get  # type: ignore[method-assign,assignment]  # as from a CRLF env file
        home.set_model("cloudy:a", being_id="primary")
        home.set_model("backup:b", being_id="primary", role="fallback")
        assert home.wake_being("primary")["summary"] == "Rested."
    assert "secret" not in str(home.store.query("SELECT detail FROM events")) + caplog.text


def test_provider_address_without_a_scheme_is_a_provider_error() -> None:
    with pytest.raises(ProviderError, match="mac-mini/v1"):  # so that the backup model takes over
        http_json("mac-mini/v1/chat/completions", payload={})


def test_finished_waking_stays_finished_when_the_log_entry_fails(home: World, monkeypatch) -> None:
    home.router.complete = lambda *a, **k: Reply(  # type: ignore[method-assign]
        tool_calls=[ToolCall(id="s", name="sleep", arguments={"summary": "Done.", "mood": "bright", "wake_in_hours": 5})]
    )

    def log_event(kind: str, *args: Any, **kwargs: Any) -> int:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(home.store, "log_event", log_event)
    home.pulse()
    being = home.get_being("primary")
    assert being is not None
    assert (being["status"], being["state"]["mood"], being["state"]["birth_done"]) == ("sleeping", "bright", True)
    assert datetime.fromisoformat(being["next_wake_at"]) - datetime.now(timezone.utc) > timedelta(hours=4)
    assert home.store.query("SELECT status FROM episodes") == [{"status": "done"}]


def test_database_failure_that_outlasts_the_waking_is_settled_by_a_later_heartbeat(home: World, monkeypatch) -> None:
    _break_down_unsaved(home, monkeypatch)
    home.set_paused(True)
    home.pulse()
    being = home.get_being("primary")
    assert being is not None and being["status"] == "sleeping"
    wait = datetime.fromisoformat(being["next_wake_at"]) - datetime.now(timezone.utc)
    assert timedelta(minutes=9) < wait <= timedelta(minutes=10)

    # The interrupted waking goes on later, and `anima wait-sleep` must not take her for asleep meanwhile.
    seen: list[str] = []

    def think_again(*args: Any, **kwargs: Any) -> Reply:
        seen.append(home.get_being("primary")["status"])  # type: ignore[index]
        return Reply(text="Where was I?")

    home.router.complete = think_again  # type: ignore[method-assign]
    assert home.wake_being("primary")["ok"]
    assert seen and set(seen) == {"awake"}


def test_dream_that_loses_the_database_is_settled_by_a_later_heartbeat(home: World, monkeypatch) -> None:
    home.router.complete = lambda *a, **k: Reply(text="A quiet day.")  # type: ignore[method-assign]
    assert home.wake_being("primary")["ok"]
    next_wake_at = home.get_being("primary")["next_wake_at"]  # type: ignore[index]
    write = home.store.tx

    def disk_full() -> None:
        raise sqlite3.OperationalError("database or disk is full")

    def dream(*args: Any, **kwargs: Any) -> Reply:
        monkeypatch.setattr(home.store, "tx", disk_full)
        return Reply(text='{"insights": ["x"]}')

    home.router.complete = dream  # type: ignore[method-assign]
    with pytest.raises(sqlite3.OperationalError):
        home.dream_being("primary")
    monkeypatch.setattr(home.store, "tx", write)
    assert home.get_being("primary")["status"] == "dreaming"  # type: ignore[index]
    home.pulse()
    being = home.get_being("primary")
    assert being is not None and (being["status"], being["next_wake_at"]) == ("sleeping", next_wake_at)


@pytest.mark.parametrize("by", ["web", "cli", "same_second"])
def test_heartbeat_does_not_put_her_to_sleep_once_a_letter_has_woken_her_again(
    home: World, monkeypatch, by: str
) -> None:
    _break_down_unsaved(home, monkeypatch)
    seen: list[str] = []

    def second_waking(*args: Any, **kwargs: Any) -> Reply:
        seen.append("woken by the heartbeat as well")
        return Reply(text="Hm?")

    home.router.complete = second_waking  # type: ignore[method-assign]
    woken_by = home
    if by != "web":  # `anima say` is another process
        woken_by = World(Config.load(home.config.home))
        if by == "cli":
            time.sleep(1.1)  # timestamps have whole seconds

    def answer(*args: Any, **kwargs: Any) -> Reply:
        if by == "same_second":
            _, until = home._unsettled["primary"]
            stamp = home.store.query_one("SELECT last_wake_at FROM beings WHERE id='primary'")["last_wake_at"]
            home._unsettled["primary"] = (stamp, until)
        heartbeat = threading.Thread(target=home.pulse)
        heartbeat.start()
        heartbeat.join(timeout=10)
        seen.append(home.get_being("primary")["status"])  # type: ignore[index]
        return Reply(text="Hello!")

    woken_by.router.complete = answer  # type: ignore[method-assign]
    woken_by.handle_creator_input("hi", wake_async=False)
    if by != "web":
        woken_by.close()
    assert seen and set(seen) == {"awake"}


def test_waking_that_cannot_be_saved_is_not_repeated_at_every_heartbeat(home: World, monkeypatch) -> None:
    class FullDisk:
        """Still has room for small rows, but not for an episode with pictures."""

        def __init__(self, conn: sqlite3.Connection) -> None:
            self.conn = conn

        def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
            if sql.startswith("UPDATE episodes"):
                raise sqlite3.OperationalError("database or disk is full")
            return self.conn.execute(sql, *args)

    write = home.store.tx

    @contextmanager
    def small_rows_only() -> Iterator[FullDisk]:
        with write() as conn:
            yield FullDisk(conn)

    asked = 0

    def think(*args: Any, **kwargs: Any) -> Reply:
        nonlocal asked
        asked += 1
        return Reply(text="Hm.")

    home.router.complete = think  # type: ignore[method-assign]
    monkeypatch.setattr(home.store, "tx", small_rows_only)
    home.pulse()
    home.set_paused(True)
    home.handle_creator_input("Are you there?")
    home.set_paused(False)
    for _ in range(5):
        home.pulse()
    assert asked == 1


def test_being_id_that_cannot_exist_does_not_stop_the_heartbeat(home: World) -> None:
    home._rest("\ud83d")  # half an emoji in the request of a broken client
    home.router.complete = lambda *a, **k: Reply(text="Morning.")  # type: ignore[method-assign]
    home.pulse()
    assert home.store.query("SELECT status FROM episodes") == [{"status": "done"}]


def test_letter_that_meets_a_locked_database_is_answered_as_soon_as_it_is_free(home: World, monkeypatch) -> None:
    answer = ToolCall(id="m", name="message_creator", arguments={"text": "Hello!"})
    rest = ToolCall(id="s", name="sleep", arguments={"summary": "Done."})
    home.router.complete = lambda *a, **k: Reply(tool_calls=[answer, rest])  # type: ignore[method-assign]
    assert home.wake_being("primary")["ok"]
    home.set_paused(True)
    home.handle_creator_input("hi")
    home.set_paused(False)
    waits = 0

    def locked() -> None:
        nonlocal waits
        waits += 1  # 15 s each with a real lock, and the web page stands still meanwhile
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patched:
        patched.setattr(home.store, "tx", locked)
        home.pulse()
        assert waits <= 2
        home.pulse()
        assert waits <= 3
    home.pulse()
    assert home.store.query("SELECT trigger, status FROM episodes")[1:] == [{"trigger": "creator", "status": "done"}]
    assert [m["content"] for m in home.conversation("primary")][-2:] == ["hi", "Hello!"]


def test_full_disk_is_named_as_the_reason(home: World) -> None:
    pages = home.store.query_one("PRAGMA page_count")["page_count"]  # type: ignore[index]
    home.store.conn.execute(f"PRAGMA max_page_count = {pages}")
    with pytest.raises(sqlite3.OperationalError, match="full"):
        with home.store.tx() as c:
            c.execute("INSERT INTO kv(key, value, updated_at) VALUES ('big', ?, '')", ("x" * 5_000_000,))


class FullDisk:
    """A connection to a database on a full disk. What changes nothing can still be committed."""

    def __init__(self, conn: Any) -> None:
        self.conn, self.before = conn, 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self.conn, name)

    def execute(self, sql: str, *args: Any) -> Any:
        if sql.startswith("BEGIN"):
            self.before = self.conn.total_changes
        elif sql == "COMMIT" and self.conn.total_changes != self.before:
            self.conn.execute("ROLLBACK")  # SQLite does this by itself
            raise sqlite3.OperationalError("database or disk is full")
        return self.conn.execute(sql, *args)


@pytest.mark.parametrize("cut_off", ["nothing", "a waking", "a task", "a reminder"])
def test_a_home_starts_on_a_full_disk(home: World, cut_off: str) -> None:
    """If the disk had filled up in the middle of a waking or a task, the service ended at each start, until he had made room himself."""
    with closing(World(home.config)) as before:  # it is no new home, which has to note some things at its first start
        before.start_daemon()
    with home.store.tx() as c:
        if cut_off == "a waking":
            c.execute("UPDATE beings SET status = 'awake'")
        elif cut_off == "a task":
            c.execute("INSERT INTO background_tasks(being_id, goal, status, started_at) VALUES ('primary', 'Compare the offers', 'running', '')")
        elif cut_off == "a reminder":  # of a day that is over, so each heartbeat wants to take it away before it makes room
            c.execute("INSERT INTO life_signals(being_id, category, severity, title, summary, created_at) VALUES ('primary', 'life_checkin', 'urgent', 'Ask how he is', '', '')")
    conn, home.store.conn = home.store.conn, FullDisk(home.store.conn)
    home.start_daemon()
    home.step_once(wake=False)
    home.store.conn = conn
    home.router.complete = lambda *a, **k: Reply(text="Where was I?")  # type: ignore[method-assign]
    home.pulse()
    assert home.get_being("primary")["status"] == "sleeping"  # type: ignore[index]
    assert not home.store.query("SELECT 1 FROM background_tasks WHERE status = 'running'")
    assert not home.store.query("SELECT 1 FROM life_signals WHERE consumed_at IS NULL")


def test_a_disk_that_fills_up_in_a_waking_does_not_keep_the_oldest_copies(home: World, monkeypatch) -> None:
    """They make way for the copy of the next day. But as long as the end of the waking could not be saved, the heartbeat did nothing at all."""
    conn, today = home.store.conn, f"{datetime.now(timezone.utc):%Y-%m-%d}"

    def fills_up(*args: Any, **kwargs: Any) -> Reply:
        home.store.conn = FullDisk(conn)
        return Reply(text="I have loaded all the films.")

    def makes_room(folder: Path) -> Path:
        home.store.conn = conn
        return folder / "anima-20261227-000010.db"

    home.router.complete = fills_up  # type: ignore[method-assign]
    monkeypatch.setattr(home.store, "backup", makes_room)
    with suppress(sqlite3.OperationalError):
        home.wake_being("primary")
    assert home.get_being("primary")["status"] == "awake" and home.store.kv_get("last_backup_day") is None  # type: ignore[index]
    home.router.complete = lambda *a, **k: Reply(text="Where was I?")  # type: ignore[method-assign]
    for _ in range(2):
        home.pulse()
    assert home.get_being("primary")["status"] == "sleeping" and home.store.kv_get("last_backup_day") >= today  # type: ignore[index]


def test_being_that_cannot_start_does_not_hold_back_the_others(home: World, monkeypatch, caplog) -> None:
    create_being_record(home.store, name="Elena", model="nowhere:test-model", kind="tutor")
    home.router.complete = lambda *a, **k: Reply(text="Morning.")  # type: ignore[method-assign]
    assert home.wake_being("primary")["ok"]
    home.set_paused(True)
    home.handle_creator_input("hi")
    home.set_paused(False)
    remember = home.memory.recent_memories

    def unreadable(being_id: str, **kwargs: Any) -> list[dict[str, Any]]:
        if being_id == "primary":
            raise PermissionError("media/photo.jpg")
        return remember(being_id, **kwargs)

    monkeypatch.setattr(home.memory, "recent_memories", unreadable)
    results = home.step_once()
    assert sorted(r["ok"] for r in results) == [False, True]
    assert home.store.query("SELECT value FROM kv WHERE key = 'last_backup_day'")  # housekeeping went on
    assert home.step_once() == []  # and she backs off like after any other failure

    monkeypatch.setattr(home.memory, "recent_memories", remember)
    clock = time.monotonic
    monkeypatch.setattr("anima.core.world.time.monotonic", lambda: clock() + 601)
    assert home.step_once()[0]["ok"]
    assert home.store.query("SELECT trigger FROM episodes")[-1] == {"trigger": "creator"}  # still an answer to the letter
    assert home._resting == {}


def test_ctrl_c_still_stops_the_home_in_the_middle_of_a_waking(home: World) -> None:
    def interrupted(*args: Any, **kwargs: Any) -> Reply:
        raise KeyboardInterrupt

    home.router.complete = interrupted  # type: ignore[method-assign]
    with pytest.raises(KeyboardInterrupt):
        home.pulse()


def test_unusable_step_limit_does_not_leave_her_awake(home: World) -> None:
    home.config.max_steps_per_wake = "many"  # type: ignore[assignment]  # hand-edited config.json
    assert not home.step_once()[0]["ok"]
    _assert_asleep_with_backoff(home)


def test_headless_home_survives_an_unexpected_error(home: World, monkeypatch) -> None:
    calls: list[str] = []

    def step_once(self: World, **kwargs: Any) -> list[dict[str, Any]]:
        calls.append("heartbeat")
        if calls.count("heartbeat") == 1:
            raise RuntimeError("database is locked")
        raise KeyboardInterrupt

    monkeypatch.setattr(TelegramBridge, "start", lambda self: calls.append("bot"))
    monkeypatch.setattr(World, "step_once", step_once)
    monkeypatch.setattr("anima.cli.time.sleep", lambda seconds: None)
    home.config.mutate(lambda c: setattr(c, "telegram_bot_token", ""))
    _cli(home, "run")
    assert calls.count("heartbeat") == 2
    assert calls[0] == "bot"  # even without a token: one set during the first waking must not wait for its end
