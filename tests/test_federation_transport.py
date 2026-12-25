"""The token stays at home, the signature is the only key, and plain http stays off the internet."""
import socket
import threading
import time
from contextlib import closing

import pytest

from anima.channels.federation import _sign_body, create_federation_server
from anima.config import Config
from anima.core.world import World

TOKEN = "спільний-секрет-2026"  # not Latin on purpose: a header could not carry it


@pytest.fixture
def two(tmp_path):
    def make(name):
        w = World(Config(home=tmp_path / name, federation_enabled=True, federation_instance_name=name,
                         federation_token=TOKEN, federation_cooldown_seconds=0))
        w.ensure_initialized(primary_name=name)
        w.set_paused(True)
        return w
    with closing(make("Mica")) as mica, closing(make("Tess")) as tess:
        srv = create_federation_server(tess, host="127.0.0.1", port=0)
        threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True).start()
        mica.federation.add_peer(name="tess", url=f"http://127.0.0.1:{srv.server_address[1]}")
        yield mica.federation, tess.federation
        srv.shutdown()
        srv.server_close()


def signed(token, body, ts=None):
    ts = str(int(time.time())) if ts is None else str(ts)
    return {"X-Anima-Timestamp": ts, "X-Anima-Signature": _sign_body(token, ts, body)}


def test_token_is_not_in_the_request(two, monkeypatch):
    mica, tess = two
    seen, verify = [], tess.verify_request
    monkeypatch.setattr(tess, "verify_request", lambda h, b: seen.append(f"{dict(h)} {b.decode()}") or verify(h, b))
    assert mica.ping_peer("tess")["ok"]
    assert mica.send_to_peer(from_being_id="primary", peer_name="tess", text="Hello")["ok"]
    assert len(seen) == 2 and not any(TOKEN in s or "Authorization" in s for s in seen)


def test_only_an_untouched_letter_signed_with_the_token_is_accepted(two):
    check, now, body = two[1].verify_request, int(time.time()), b'{"text": "Monday"}'
    good = signed(TOKEN, body, now)
    assert check(signed("another token", body), body)[:2] == (False, 401)
    assert check(good, b'{"text": "Friday"}')[:2] == (False, 401)
    assert check({**good, "X-Anima-Timestamp": str(now + 1)}, body)[:2] == (False, 401)
    assert check(signed(TOKEN, body, now - 301), body)[:2] == (False, 401)
    assert check({"Authorization": f"Bearer {TOKEN}"}, body)[:2] == (False, 401)
    # A home of an earlier version also sends the token. Its letters still arrive.
    assert check({**good, "Authorization": f"Bearer {TOKEN}"}, body) == (True, 200, "")


@pytest.mark.parametrize("url, ok", [
    ("http://127.0.0.1:8427", True), ("http://[::1]:8427", True), ("http://192.168.1.20:8427", True),
    ("http://100.64.0.2:8427", True), ("http://[fd7a:115c:a1e0::1]:8427", True), ("http://tess:8427", True),
    ("http://tess.local:8427", True), ("http://tess.tail1234.ts.net:8427", True), ("https://anima.example.com", True),
    ("http://8.8.8.8:8427", False), ("http://100.128.0.1:8427", False), ("http://[::ffff:8.8.8.8]:8427", False),
    ("http://anima.example.com:8427", False), ("http://unknown.example.com:8427", False), ("http://tess.fritz.box:8427", True),
    ("http://nas.fritz.box:8427", False),  # one of its addresses is on the internet
    ("http://behind-a-vpn-tool.example.com:8427", False),  # it answers every name with an address of its own
])
def test_plain_http_to_the_internet_is_refused(two, monkeypatch, url, ok):
    look_up, names = socket.getaddrinfo, {"anima.example.com": "93.184.216.34", "tess.fritz.box": "192.168.178.20",
                                           "behind-a-vpn-tool.example.com": "198.18.0.5"}

    def getaddrinfo(host, *args, **kwargs):
        if host == "unknown.example.com":
            raise socket.gaierror("no such name")
        both = ["192.168.178.21", "2003:e5::20"] if host == "nas.fritz.box" else [names.get(host, host)]
        return [info for name in both for info in look_up(name, *args, **kwargs)]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    if ok:
        assert two[0].add_peer(name="other", url=url)["url"] == url
    else:
        with pytest.raises(ValueError, match="unknown" if "unknown" in url else "https://"):
            two[0].add_peer(name="other", url=url)


def test_a_peer_saved_earlier_with_an_internet_address_gets_nothing(two, monkeypatch):
    mica = two[0]
    with mica.store.tx() as c:
        c.execute("UPDATE federation_peers SET url='http://8.8.8.8:8427'")
    monkeypatch.setattr("socket.create_connection", lambda *a, **k: pytest.fail("connected"))
    assert "https://" in mica.ping_peer("tess")["error"]
    sent = mica.send_to_peer(from_being_id="primary", peer_name="tess", text="Hello")
    assert not sent["ok"] and "https://" in sent["error"] and "delivery_unknown" not in sent
    assert not mica.store.kv_get("fed_rl:out:tess")
