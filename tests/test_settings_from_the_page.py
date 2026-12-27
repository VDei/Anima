"""What the owner changes in the settings of the page is either saved as shown or refused with a reason."""

import json
import sys
import threading
import urllib.error
import urllib.request
import zoneinfo
from contextlib import closing
from unittest.mock import patch

import pytest

from anima import cli
from anima.config import Config
from anima.core.world import World
from anima.providers.base import ProviderError
from anima.timezones import _first_words, find_zone
from anima.web.server import create_server


@pytest.fixture
def home(tmp_path):
    with closing(World(Config(home=tmp_path, default_model="openai:main"))) as world:
        world.ensure_initialized()
        world.set_paused(True)
        yield world


@pytest.fixture
def save(home):
    """POST /api/settings. Returns the status and the answer."""
    server = create_server(home, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()

    def post(**fields):
        request = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/api/settings", data=json.dumps(fields).encode(),
                                         headers={"Content-Type": "application/json"})
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=10) as answer:
                return answer.status, json.load(answer)
        except urllib.error.HTTPError as exc:
            return exc.code, json.load(exc)
    yield post
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("field,longest,too_long", [
    ("calendar_cli_cmd", "x" * 1000, "x" * 1001), ("email_maildir_path", "/" * 1000, "/" * 1001),
    ("calendar_ics_paths", [f"/{n}.ics" for n in range(20)], [f"/{n}.ics" for n in range(21)]),
    ("email_allowed_senders", [f"{n}@example.org" for n in range(30)], [f"{n}@example.org" for n in range(31)]),
])
def test_a_value_is_refused_rather_than_cut(home, save, field, longest, too_long):
    assert save(**{field: longest})[0] == 200 and getattr(home.config, field) == longest
    status, answer = save(**{field: too_long, "email_address": "other@example.org"})
    assert status == 400 and field in answer["error"]
    assert getattr(home.config, field) == longest and not home.config.email_address  # nothing of it was saved


@pytest.mark.parametrize("field, never, works, said", [
    ("telegram_bot_token", "Done! Use 123:abc", "123:abc-DEF_1", "not that of a Telegram bot"), ("telegram_chat_id", "@vlad", "-1001234", "The chat ID is a number"),
    ("email_allowed_senders", ["me@example.org", "Vlad"], ["Vlad <me@example.org>"], "'Vlad' holds no email address"),
    ("provider_urls", {"splash": "100.64.0.2:8000/v1"}, {"splash": "http://100.64.0.2:8000/v1"}, "begins with http://"),
    ("provider_url", {"provider": "splash", "base_url": "100.64.0.2:8000/v1"}, {"provider": "splash", "base_url": "HTTP://100.64.0.2:8000/v1"}, "begins with http://"),
    ("lora_auto_monthly", True, False, "needs a base model"),
    ("calendar_cli_cmd", "cat work.ics | grep -v Private", "find /srv/cal -name '*.ics' -exec cat {} \\;", "only a shell understands '|'"),
])
def test_what_would_never_work_is_not_saved(home, save, field, never, works, said):
    """`Settings saved`, and then no bot, no letter, no model and no training, and nobody said why."""
    before = home.config.to_dict()
    status, answer = save(**{field: never, "ui_language": "uk"})
    assert status == 400 and said in answer["error"] and home.config.to_dict() == before
    assert save(**{field: works, "ui_language": "uk"})[0] == 200 and home.config.ui_language == "uk"


def test_a_calendar_command_of_an_earlier_build_does_not_hold_up_the_other_settings(home, save):
    """`python3 cal.py 2>/dev/null` works, as the script ignores the last word. The page sends it with every `Save`, and his quiet hours were not saved."""
    old = "python3 cal.py 2>/dev/null"
    home.config.mutate(lambda c: setattr(c, "calendar_cli_cmd", old))
    assert save(calendar_cli_cmd=old, quiet_hours_start=21)[0] == 200 and home.config.quiet_hours_start == 21
    assert save(calendar_cli_cmd=old + " -v")[0] == 400 and home.config.calendar_cli_cmd == old


def test_an_embedding_model_without_its_provider_is_saved_only_if_it_gives_vectors(home, save):
    """`Settings saved`, and no text ever got a vector: a name alone is looked for on Unsloth Studio. Only the log said so."""
    home.config.mutate(lambda c: setattr(c, "providers", {"attic": {"base_url": "http://127.0.0.1:9/v1"}}))
    with patch("anima.memory.embeddings.http_json", side_effect=ProviderError("no such model", status=404)) as asked:
        for name in ("nonsense", "nomic-embed-text", "bge-m3", "text-embedding-3-small", "qwen3-embedding:0.6b", "ollama:"):
            status, answer = save(embedding_model=name)
            assert status == 400 and f"'{name}' gives no vector" in answer["error"] and not home.config.embedding_model
        asked.reset_mock()
        for name in ("ollama:nomic-embed-text", "gemini-embedding-2", "attic:bge-m3", "unsloth:bge-m3", ""):  # it may not be installed yet
            assert save(embedding_model=name)[0] == 200 and home.config.embedding_model == name
        home.config.mutate(lambda c: setattr(c, "embedding_model", "bge-m3"))  # as an earlier build has saved it
        assert save(embedding_model="bge-m3", quiet_hours_start=21)[0] == 200 and home.config.quiet_hours_start == 21
        asked.assert_not_called()
    with patch("anima.memory.embeddings.http_json", return_value={"data": [{"embedding": [0.1, 0.2]}]}):  # he has it on Unsloth Studio
        assert save(embedding_model="nomic-embed-text")[0] == 200 and home.config.embedding_model == "nomic-embed-text"


@pytest.mark.parametrize("studio", [{"api_keys": {"unsloth": "sk-unsloth-1"}}, {"provider_urls": {"unsloth": "http://127.0.0.1:9/v1"}}])
def test_an_embedding_model_is_saved_together_with_the_key_or_the_address_of_its_server(home, save, studio):
    """The home asked the server without them, and refused the whole save: `gives no vector`."""
    with patch("anima.memory.embeddings.http_json", side_effect=ProviderError("no key", status=401)):
        assert save(embedding_model="bge-m3:latest", **studio)[0] == 400  # `bge-m3` is no provider
        assert save(embedding_model="nomic-embed-text", **studio)[0] == 200 and home.config.embedding_model == "nomic-embed-text"


@pytest.mark.parametrize("phone", [True, False])
def test_a_phone_without_time_zones_is_told_which_package_brings_them(home, save, monkeypatch, capsys, phone):
    """Android has none. All meetings of iCloud and Outlook were missing, the page refused Europe/Kyiv, and no text named the package."""
    if phone:
        for package in ("tzdata", "tzdata.zoneinfo"):  # it may be installed here
            monkeypatch.setitem(sys.modules, package, None)
        zoneinfo.reset_tzpath([])
        _first_words.cache_clear()
        find_zone.cache_clear()
    try:
        status, answer = save(user_timezone="Europe/Kyiv")
        assert (status, "Android need `pip install tzdata`" in answer.get("error", "")) == ((400, True) if phone else (200, False))
        assert cli.main(["--home", str(home.config.home), "doctor"]) == 0
        assert ("No time zone is known here" in capsys.readouterr().err) == phone
    finally:
        zoneinfo.reset_tzpath()
        _first_words.cache_clear()
        find_zone.cache_clear()


def test_the_monthly_training_can_be_switched_on_together_with_its_model(home, save):
    assert save(lora_auto_monthly=True, lora_base_model="some/model")[0] == 200
    assert save(lora_auto_monthly=True)[0] == 200  # it is there already
    assert save(lora_auto_monthly=True, lora_base_model="")[0] == save(lora_base_model="")[0] == 400
    home.config.lora_base_model = ""  # as an earlier build has saved it
    assert save(ui_language="uk")[0] == save(lora_auto_monthly=False)[0] == 200


def test_an_emptied_field_is_really_empty_or_back_at_its_default(home, save):
    usual = home.config.provider_settings("splash")["base_url"]
    home.config.providers["splash"] = None  # as somebody has written it into config.json
    assert save(provider_urls={"splash": ""})[0] == save(provider_url={"provider": "splash", "base_url": "http://127.0.0.1:2/v1"})[0] == 200
    home.config.providers["splash"] = None
    assert save(provider_urls={"splash": "http://127.0.0.1:3/v1"}, telegram_chat_id="42", user_timezone="Europe/Kyiv")[0] == 200
    assert home.config.provider_settings("splash")["base_url"] == "http://127.0.0.1:3/v1"
    assert save(provider_urls={"splash": ""}, telegram_chat_id="", user_timezone="")[0] == 200
    for config in (home.config, Config.load(home.config.home)):
        assert config.provider_settings("splash")["base_url"] == usual and config.telegram_chat_id == config.user_timezone == ""
