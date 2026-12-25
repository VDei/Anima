"""What the owner changes in the settings of the page is either saved as shown or refused with a reason."""

import json
import threading
import urllib.error
import urllib.request
from contextlib import closing

import pytest

from anima.config import Config
from anima.core.world import World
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


def test_an_emptied_field_is_really_empty_or_back_at_its_default(home, save):
    usual = home.config.provider_settings("splash")["base_url"]
    assert save(provider_urls={"splash": "http://127.0.0.1:3/v1"}, telegram_chat_id="42", user_timezone="Europe/Kyiv")[0] == 200
    assert home.config.provider_settings("splash")["base_url"] == "http://127.0.0.1:3/v1"
    assert save(provider_urls={"splash": ""}, telegram_chat_id="", user_timezone="")[0] == 200
    for config in (home.config, Config.load(home.config.home)):
        assert config.provider_settings("splash")["base_url"] == usual and config.telegram_chat_id == config.user_timezone == ""
