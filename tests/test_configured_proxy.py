"""Site monitors, calendar links and peers use the configured proxy for public hosts, and only for those."""
import http.server
import socket
import threading
import urllib.request
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from anima.config import Config
from anima.core.world import World
from anima.tools import web
from anima.tools.browser import RemoteBrowserClient
from anima.tools.deskdive import RemoteComputerClient

NAMES = {"shop.example.org": "93.184.216.34", "cal.example.org": "93.184.216.35", "peer.example.org": "93.184.216.36",
         "home.example.org": "100.64.0.11", "vps.tail1.ts.net": "100.64.0.12",  # Tailscale addresses
         "mac.tail1.ts.net": "100.64.0.13", "mac.local": "192.168.1.13",
         "api.tavily.com": "10.10.34.35"}  # what a filtering DNS makes of it


@pytest.fixture
def proxy(monkeypatch):
    """A forward proxy that answers for the internet. Direct connections go nowhere, except to this computer."""
    start = datetime.now(timezone.utc) + timedelta(hours=1)
    page = (f"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:1\r\nDTSTART:{start:%Y%m%dT%H%M%SZ}\r\nSUMMARY:Dentist\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n").encode()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            server.seen.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)

        def do_CONNECT(self):
            server.seen.append(self.path)
            self.send_error(502)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.seen, server.direct = [], []
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{server.server_port}")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    lookup, connect = socket.getaddrinfo, socket.socket.connect

    def resolve(host, port, *args, **kwargs):
        if host in ("far.example.org", "gone.tail1.ts.net"):
            raise socket.gaierror(socket.EAI_NONAME, "only the proxy can look this name up")
        return lookup(NAMES.get(host, host), port, *args, **kwargs)

    def dial(sock, address):
        if address[0] != "127.0.0.1":
            server.direct.append(address[0])
            raise ConnectionRefusedError("direct connections go nowhere here")
        return connect(sock, address)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket.socket, "connect", dial)
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def home(tmp_path):
    config = Config(home=tmp_path, connectors_enabled=True, calendar_ics_urls=["http://cal.example.org/me.ics"],
                    federation_enabled=True, federation_token="secret", federation_listen_port=0)
    with closing(World(config)) as world:
        world.ensure_initialized(primary_name="Mica")
        yield world


def check(home, url, **config):
    return home.monitors.run_monitor(home.monitors.add_monitor(name=url, kind="http", config={"url": url, **config}))


def test_public_sites_and_calendars_go_through_the_proxy(home, proxy):
    for allow_private in (False, True):
        result = check(home, "http://shop.example.org/", allow_private=allow_private)
        assert result["state"]["down"] is False and not result["signals"]
        assert proxy.seen.pop() == "http://shop.example.org/"
    assert [e["title"] for e in home.connectors.fetch_calendar_events(hours_ahead=24)] == ["Dentist"]
    assert proxy.seen == ["http://cal.example.org/me.ics"] and not proxy.direct


def test_a_local_service_is_asked_directly(home, proxy):
    result = check(home, f"http://127.0.0.1:{proxy.server_port}/up", allow_private=True)
    assert result["state"]["down"] is False
    assert proxy.seen == ["/up"]  # through a proxy this would be the whole URL


@pytest.mark.parametrize("url, address", [
    ("http://100.64.0.9:8427", "100.64.0.9"), ("https://vps.tail1.ts.net", "100.64.0.12"), ("https://home.example.org", "100.64.0.11"),
])
def test_private_peers_never_reach_the_proxy(home, proxy, url, address):
    home.federation.add_peer(name="Tess", url=url)
    assert home.federation.ping_peer("Tess")["ok"] is False
    assert proxy.direct == [address] and not proxy.seen


@pytest.mark.parametrize("host, address", [("mac.tail1.ts.net", "100.64.0.13"), ("mac.local", "192.168.1.13"), ("172.20.0.5", "172.20.0.5")])
def test_bridges_and_the_own_search_never_send_their_token_to_the_proxy(proxy, host, address):
    url = f"http://{host}:8425"
    for opener in (RemoteComputerClient(base_url=url, token="secret")._opener(url), RemoteBrowserClient(base_url=url, token="secret")._opener(),
                   web._http_opener(url)):
        with pytest.raises(OSError):
            opener.open(url, timeout=1)
    assert proxy.direct == [address] * 3 and not proxy.seen
    web._http_opener("http://peer.example.org/").open("http://peer.example.org/", timeout=1).close()
    assert proxy.seen == ["http://peer.example.org/"]


@pytest.mark.parametrize("host, refused", [("peer.example.org", True), ("93.184.216.34", True), ("home.example.org", False), ("mac.tail1.ts.net", False), ("172.20.0.5", False), ("127.0.0.1", False)])
def test_a_bridge_gets_nothing_in_readable_text_over_the_internet(home, proxy, monkeypatch, host, refused):
    """Its token, what she types and the pictures of the screen went out like that, where letters to another home are refused."""
    monkeypatch.setattr("anima.tools.deskdive._tcp_reachable", lambda *a, **k: False)
    monkeypatch.setattr("anima.tools.browser._tcp_reachable", lambda *a, **k: False)
    for said in (RemoteComputerClient(f"http://{host}:8425", "secret").execute_action("type_text", {"text": "4711"}), RemoteBrowserClient(f"{host}:8426", "secret").execute("s", "open", {})):
        assert not said["ok"] and ("Plain http would show" in said["error"]) == refused
    if refused:
        assert RemoteComputerClient(f"http://{host}:8425", "secret").health() == {} and not proxy.seen


def test_a_model_on_a_computer_in_the_house_is_asked_directly(proxy):
    from anima.providers.base import ProviderError
    from anima.providers.openai_compat import complete_openai_compat
    from anima.providers.openai_compat import list_openai_compat_models
    for url in ("http://mac.local:8000/v1", "https://api.tavily.com/v1"):  # the network leads this name to an address of its own
        with pytest.raises(ProviderError):
            complete_openai_compat(base_url=url, api_key="secret", model="qwen3", system="", messages=[{"role": "user", "text": "Hello"}], tools=[], timeout=2)
        with pytest.raises(ProviderError):
            list_openai_compat_models(url, api_key="secret", local=False)
    assert proxy.direct == ["192.168.1.13"] * 2 and proxy.seen == ["api.tavily.com:443"] * 2


def test_the_proxy_gets_neither_too_much_nor_too_little(proxy):
    """While Tailscale is off its names are unknown. And some networks answer outside names with an address of their own."""
    gone = "http://gone.tail1.ts.net:9000/"
    with pytest.raises(OSError):
        urllib.request.build_opener(*web.proxy_handlers(gone)).open(gone, timeout=1)
    assert not proxy.seen and not proxy.direct
    assert not web.proxy_handlers(gone.replace("http:", "https:"))  # encrypted, so the proxy may find a public one
    with pytest.raises(OSError):
        web._http_opener("https://api.tavily.com/search", block_redirects=True).open("https://api.tavily.com/search", timeout=1)
    assert proxy.seen == ["api.tavily.com:443"] and not proxy.direct


@pytest.mark.parametrize("name", ["peer.example.org", "far.example.org"])
def test_a_public_https_peer_goes_through_the_proxy(home, proxy, name):
    home.federation.add_peer(name="Tess", url=f"https://{name}")
    result = home.federation.send_to_peer(from_being_id="primary", peer_name="Tess", text="Hello", to_being="primary")
    assert proxy.seen == [f"{name}:443"] and not proxy.direct
    assert "unreachable" in result["error"] and "delivery_unknown" not in result  # the letter never left
