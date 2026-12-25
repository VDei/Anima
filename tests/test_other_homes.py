"""Letters between homes, with real listeners. Every new home is called Anima, addresses change, and computers sleep."""

import errno
import json
import re
import socket
import threading
import urllib.error
from contextlib import closing
from unittest.mock import patch

import pytest

from anima.channels.federation import create_federation_server
from anima.config import Config
from anima.core.being import create_being_record
from anima.core.world import World
from anima.memory.lora import export_lora_dataset
from anima.tools.registry import ToolContext, execute_tool


class Home:
    def __init__(self, folder, name):
        self.world = World(Config(home=folder, default_model="openai:main", federation_enabled=True, federation_token="t" * 20,
                                  federation_cooldown_seconds=0, federation_max_per_hour=0))
        self.world.ensure_initialized(primary_name=name)
        self.world.set_paused(True)
        self.hub = self.world.federation
        self.server = create_federation_server(self.world, host="127.0.0.1", port=0)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def write(self, peer, text, **more):
        context = ToolContext(self.world.store, self.world.memory, "primary", None, self.world.config.rooms_dir, self.world.config, federation=self.hub)
        return execute_tool(context, "message_peer", {"peer": peer, "text": text, **more})

    def letters(self):
        rows = self.world.store.query("SELECT content FROM messages WHERE sender_type = 'peer' ORDER BY id")
        return [(json.loads(re.search(r"Reply address: (\{.*\})", row["content"])[1]), row["content"].splitlines()[-2]) for row in rows]

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.world.close()


@pytest.fixture
def homes(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "_lookup_env_or_dotenv", lambda *args: "")
    opened = []

    def start(*names):
        opened.extend(Home(tmp_path / str(len(opened) + n), name) for n, name in enumerate(names))
        return opened[-len(names):]

    yield start
    for home in opened:
        home.close()


@pytest.mark.parametrize("pinged", [(), ("server",), ("server", "phone")])
@pytest.mark.parametrize("moment", ["before", "after"])
def test_an_answer_reaches_its_author_among_homes_of_one_name(homes, pinged, moment):
    mac, phone, server = homes("Anima", "Anima", "Anima")
    for alias, home in (("phone", phone), ("server", server)):
        mac.hub.add_peer(name=alias, url=home.url)
        home.hub.add_peer(name="mac", url=mac.url)
    if moment == "before":
        assert all(mac.hub.ping_peer(alias)["ok"] for alias in pinged)
    assert "Delivered" in phone.write("mac", "What is the garage code?")
    if moment == "after":
        assert all(mac.hub.ping_peer(alias)["ok"] for alias in pinged)
    (address, text), = mac.letters()
    assert address["peer"] == "phone" and "garage" in text
    assert "Delivered" in mac.write(**address, text="The code is 4711.")
    assert [text for _, text in phone.letters()] == ["The code is 4711."] and not server.letters()
    assert "Delivered" in server.write("mac", "Hello") and "Delivered" in phone.write("mac", "Thanks")  # both can go on writing


@pytest.mark.parametrize("change", ["address", "again", "alias", "token"])
def test_a_home_whose_entry_was_changed_can_go_on_writing(homes, change):
    here, there = homes("Tess", "Anima")
    there.hub.add_peer(name="tess", url=here.url)
    here.hub.add_peer(name="phone", url=there.url if change != "address" else "http://127.0.0.1:9")
    if change != "address":
        assert here.hub.ping_peer("phone")["ok"]
    assert "Delivered" in there.write("tess", "Good morning")
    if change == "address":
        assert "Peer unreachable" in here.write(**here.letters()[0][0] | {"peer": "phone"}, text="Hi")
        here.hub.add_peer(name="phone", url=there.url)
    elif change == "token":
        here.hub.add_peer(name="phone", url=there.url, token_env="OTHER")
        here.hub.add_peer(name="phone", url=there.url, token_env="FEDERATION_TOKEN")
    else:
        assert here.hub.remove_peer("phone")
        here.hub.add_peer(name="phone" if change == "again" else "laptop", url=there.url)
    alias = "laptop" if change == "alias" else "phone"
    assert "Delivered" in there.write("tess", "Your disk is almost full")  # she names no thread, and nobody here has pressed Ping
    address, text = here.letters()[-1]
    assert text == "Your disk is almost full" and address["peer"] == alias
    assert "Delivered" in here.write(**address, text="Thank you")
    assert there.letters()[-1][1] == "Thank you"


def test_a_home_that_was_removed_is_not_let_in_and_a_new_one_of_its_name_is(homes):
    here, old, new = homes("Tess", "Anima", "Anima")
    for home in (old, new):
        home.hub.add_peer(name="tess", url=here.url)
    here.hub.add_peer(name="old", url=old.url)
    assert "Delivered" in old.write("tess", "One")
    assert here.hub.remove_peer("old")
    assert "no longer registered" in old.write("tess", "Two")
    here.hub.add_peer(name="new", url=new.url)
    assert "Delivered" in new.write("tess", "Three")
    assert "no longer registered" in old.write("tess", "Four", thread_id="another")
    assert [text for _, text in here.letters()] == ["One", "Three"] and here.letters()[-1][0]["peer"] == "new"


def test_a_home_that_gets_another_entry_goes_on_with_its_threads(homes):
    here, there = homes("Mica", "Tess")
    there.hub.add_peer(name="mica", url=here.url)
    here.hub.add_peer(name="tess", url=there.url)
    assert "Delivered" in here.write("tess", "One", thread_id="trip")
    assert here.hub.remove_peer("tess")
    here.hub.add_peer(name="teresa", url=there.url)
    assert here.hub.ping_peer("teresa")["ok"]
    assert "Delivered" in there.write(**there.letters()[-1][0], text="Two")
    address, text = here.letters()[-1]
    assert (address["peer"], address["thread_id"], text) == ("teresa", "trip", "Two") and "Delivered" in here.write(**address, text="Three")


def test_a_thread_that_the_other_home_has_forgotten_is_started_anew(homes):
    here, there = homes("Tess", "Mica")
    there.hub.add_peer(name="tess", url=here.url)
    here.hub.add_peer(name="mica", url=there.url)
    assert "Delivered" in there.write("tess", "One")
    thread = here.letters()[0][0]["thread_id"]
    receive = here.hub.receive_inbox
    refusal = {"ok": False, "status_code": 409, "error": "Ambiguous or stale peer thread."}
    with patch.object(here.hub, "receive_inbox", side_effect=lambda payload, **kw: refusal if payload["thread_id"] == thread else receive(payload, **kw)):
        assert "Delivered" in there.write("tess", "Two")
        assert "409" in there.write("tess", "Three", thread_id=thread)  # but this one she has named herself
    assert [text for _, text in here.letters()] == ["One", "Two"]


@pytest.mark.parametrize("error", [TimeoutError("timed out"), OSError(errno.EHOSTUNREACH, "No route to host"), OSError(errno.ENETUNREACH, "Network is unreachable"),
                                   OSError(errno.EHOSTDOWN, "Host is down"), ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")])
def test_a_computer_that_sleeps_is_unreachable_and_costs_nothing(homes, error):
    here, there = homes("Tess", "Mica")
    here.hub.add_peer(name="mica", url=there.url)
    with patch.object(socket, "create_connection", side_effect=error):
        assert "Peer unreachable" in here.write("mica", "Hello")
    assert not here.world.store.kv_get("fed_rl:out:mica") and not there.letters()
    assert "exchange #1" in here.write("mica", "Hello")
    real = here.hub._signed_request

    def lost(*args, **kwargs):
        real(*args, **kwargs)
        raise error

    with patch.object(here.hub, "_signed_request", side_effect=lost):  # the letter went, only the answer is missing
        assert "unconfirmed" in here.write("mica", "Again")
    with patch.object(here.hub, "_signed_request", side_effect=urllib.error.URLError(error)):
        assert "Peer unreachable" in here.write("mica", "Again")


def test_an_answer_tells_who_has_answered(homes):
    here, there = homes("Mica", "Tess")
    here.hub.add_peer(name="tess", url=there.url)
    with patch.object(here.hub, "ping_peer", side_effect=AssertionError):  # nobody has asked before
        assert "Delivered" in here.write("tess", "Hello")
    assert here.hub._known_as(here.hub.get_peer("tess")) == ("\x1f" + there.hub.instance_id(), "tess")


def test_a_limit_names_the_home_that_has_reached_it(homes):
    here, there = homes("Mica", "Tess")
    here.hub.add_peer(name="tess", url=there.url)
    there.world.config.mutate(lambda c: setattr(c, "federation_max_per_hour", 1))
    said = [here.write("tess", text) for text in ("One", "Two")]
    assert "reached for 'Mica'" in said[1] and here.hub.instance_id() not in said[1]


def test_a_copied_home_becomes_a_home_of_its_own(homes):
    here, copy, third = homes("Mica", "Mica", "Tess")
    copy.world.store.kv_set("fed_id", here.hub.instance_id())
    for alias, home in (("one", here), ("two", copy)):
        third.hub.add_peer(name=alias, url=home.url)
        home.hub.add_peer(name="tess", url=third.url)
    here.hub.add_peer(name="copy", url=copy.url)
    assert here.hub.ping_peer("copy")["ok"] and here.hub.instance_id() != copy.hub.instance_id()
    assert "Delivered" in here.write("tess", "One") and "Delivered" in copy.write("tess", "Two")
    own = here.hub.instance_id()
    here.world.config.federation_listen_port = int(here.url.rpartition(":")[2])
    here.hub.add_peer(name="myself", url=here.url)  # a mistake, but no copy
    assert here.hub.ping_peer("myself")["ok"] and here.hub.instance_id() == own
    assert [(address["peer"], text) for address, text in third.letters()] == [("one", "One"), ("two", "Two")]


def test_the_training_data_pairs_an_answer_with_its_own_question(homes, tmp_path):
    here, there = homes("Tess", "Mica")
    store = here.world.store
    nora = create_being_record(store, name="Nora", kind="companion", parent_id="primary", model="openai:nora")["id"]
    here.hub.add_peer(name="mica", url=there.url)
    here.world.handle_creator_input("When did the last backup run?", skip_wake=True)
    here.write("mica", "When did your backup run?")
    with store.tx() as c:
        for sender, recipient, text in (("primary", nora, "Do you know it?"), (nora, "primary", "At 23:00"), ("primary", "creator", "It ran at 23:00.")):
            c.execute("INSERT INTO messages(sender_type, sender_id, recipient_type, recipient_id, content, channel, created_at) VALUES ('being', ?, ?, ?, ?, 'web', 'x')",
                      (sender, "creator" if recipient == "creator" else "being", recipient, text))
    export_lora_dataset(here.world.store, "primary", tmp_path / "out")
    pairs = [[m["content"] for m in json.loads(line)["messages"][1:]] for file in (tmp_path / "out").rglob("*.jsonl") for line in file.read_text().splitlines()]
    assert ["When did the last backup run?", "It ran at 23:00."] in pairs
    assert not any("[To peer" in text for pair in pairs for text in pair)


def test_a_task_that_ran_within_the_call_does_not_wake_her_again(homes):
    here, = homes("Tess")
    started = []
    here.world.subagents.start = lambda **options: started.append(options) or {"ok": True}
    context = ToolContext(here.world.store, here.world.memory, "primary", None, here.world.config.rooms_dir, here.world.config, subagents=here.world.subagents)
    for running in (False, True):
        with patch.object(World, "daemon_running", running):
            execute_tool(context, "background_task", {"action": "start", "goal": "Trains", "notify_when_done": True})
    assert [(o["run_async"], o["notify_when_done"]) for o in started] == [(False, False), (True, True)]
