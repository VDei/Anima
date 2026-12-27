"""Where the home connects to, and under which names its page can be opened. Loopback fixtures only."""

import http.client
import json
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock

import pytest

from anima.config import Config
from anima.core.world import World
from anima.core import monitors
from anima.tools import connectors, feeds, web
from anima.tools.registry import available_tools
from anima.web import server as page
from anima.web.server import create_server

CALENDAR = "BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:1\nSUMMARY:Private\nDTSTART:20991231T100000Z\nEND:VEVENT\nEND:VCALENDAR\n"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "_lookup_env_or_dotenv", lambda *args: "")
    with closing(World(Config(home=tmp_path, default_model="openai:main", user_timezone="UTC"))) as world:
        world.ensure_initialized()
        yield world


@pytest.fixture
def private():
    """A service on this computer that writes down who asked. `private.moved` sends visitors on."""
    class Private(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            server.seen.append(self.path)
            if server.moved and not self.path.endswith("/moved"):
                self.send_response(302)
                self.send_header("Location", server.moved)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(CALENDAR)))
            self.end_headers()
            self.wfile.write(CALENDAR.encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Private)
    server.seen, server.moved = [], ""
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def changing_name(monkeypatch):
    """The first look-up of `changing.example` is public, every later one leads to this computer."""
    look_up, asked = socket.getaddrinfo, []

    def getaddrinfo(host, port, *args, **kwargs):
        if host != "changing.example":
            return look_up(host, port, *args, **kwargs)
        asked.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34" if len(asked) == 1 else "127.0.0.1", port))]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return asked


@pytest.mark.parametrize("reader", ["monitor", "calendar", "page", "feed"])
def test_a_name_that_changes_after_the_check_does_not_lead_inside(home, private, changing_name, reader):
    url = f"http://changing.example:{private.server_address[1]}/inside"
    if reader == "monitor":
        monitor = home.monitors.add_monitor(kind="http", name="Site", config={"url": url, "track_change": True})
        changing_name.clear()  # adding it has asked once
        state = home.monitors.run_monitor(monitor)["state"]
        assert "public address" in state["error"] and not state.get("down")  # blocked, not an outage
        assert not home.monitors.recent_signals("primary")
    elif reader == "calendar":
        home.config.connectors_enabled, home.config.calendar_ics_urls = True, [url]
        warnings = []
        assert home.connectors.fetch_calendar_events(hours_ahead=24, warnings=warnings) == [] and warnings
    elif reader == "page":
        assert "public address" in web.read_webpage(url)["error"]
    else:
        assert "public address" in feeds.fetch_feed(url)["error"]
    assert len(changing_name) == 2 and private.seen == []


def test_a_name_that_nobody_can_look_up_is_refused(monkeypatch):
    monkeypatch.setattr(web.socket, "getaddrinfo", Mock(side_effect=UnicodeError("label empty or too long")))  # as Python does for this one
    public, reason = web._is_public_url("http://a..b.example/")
    assert not public and "DNS" in reason


def test_a_feed_that_moves_is_followed_but_not_inside(private, monkeypatch):
    port = private.server_address[1]
    private.moved = f"http://127.0.0.1:{port}/moved"
    for module in (feeds, web):
        monkeypatch.setattr(module, "_is_public_url", lambda url, **more: (True, ""))
    checked = []

    def public(ip):
        checked.append(str(ip))
        return len(checked) == 1 or allowed

    monkeypatch.setattr(web, "_is_public_ip", public)
    allowed = False
    assert "public address" in feeds.fetch_feed(f"http://127.0.0.1:{port}/feed")["error"]
    assert private.seen == ["/feed"]
    allowed = True
    feeds.fetch_feed(f"http://127.0.0.1:{port}/feed")
    assert private.seen == ["/feed", "/feed", "/moved"]


def test_names_that_only_the_proxy_knows_are_an_opt_in(home, private, monkeypatch):
    look_up = socket.getaddrinfo

    def getaddrinfo(host, *args, **kwargs):
        if str(host).endswith(".example"):
            raise socket.gaierror("no DNS here")
        return look_up(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{private.server_address[1]}")
    assert "DNS" in web.read_webpage("http://page.example/")["error"]

    monkeypatch.setenv("ANIMA_PROXY_DNS", "1")
    site = home.monitors.add_monitor(kind="http", name="Site", config={"url": "http://site.example/", "track_change": True})
    assert not home.monitors.run_monitor(site)["state"]["down"]
    home.config.connectors_enabled, home.config.calendar_ics_urls = True, ["http://calendar.example/a.ics"]
    warnings = []
    home.connectors.fetch_calendar_events(hours_ahead=24, warnings=warnings)
    assert not warnings and web.read_webpage("http://page.example/")["ok"]
    feeds.fetch_feed("http://feed.example/")
    assert private.seen == ["http://site.example/", "http://calendar.example/a.ics", "http://page.example/", "http://feed.example/"]
    for inside in ("http://localhost/", "http://printer.local/", "http://intranet/", "http://192.168.1.1/"):
        assert not web.read_webpage(inside)["ok"]
    monkeypatch.setenv("no_proxy", "example")
    assert "DNS" in web.read_webpage("http://page.example/")["error"]
    assert len(private.seen) == 4


def test_all_addresses_of_a_name_share_one_deadline(monkeypatch):
    """Behind a firewall that drops packets, a name with four addresses must not take four times as long."""
    waited = []

    def silent(address, timeout, *args):
        waited.append(timeout)
        time.sleep(timeout)
        raise TimeoutError("timed out")

    monkeypatch.setattr(socket, "create_connection", silent)
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, **kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (f"93.184.216.{n}", port)) for n in range(4)])
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), *web.deadline_handlers(0.4, public_only=True))
    started = time.monotonic()
    with pytest.raises(OSError):
        opener.open("http://firewalled.example/", timeout=0.4)
    assert time.monotonic() - started < 1 and len(waited) == 4


@pytest.mark.parametrize("reader", ["monitor", "calendar", "page", "feed"])
def test_a_silent_address_leaves_time_for_the_next_one(home, private, monkeypatch, reader):
    """Behind many VPNs the IPv6 address of a site does not answer. That is no outage of the site."""
    connect = socket.create_connection

    def create_connection(address, timeout, *args):
        if address[0] == "2a00::1":
            time.sleep(timeout)
            raise TimeoutError("timed out")
        return connect(address, timeout, *args)

    monkeypatch.setattr(socket, "create_connection", create_connection)
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, *args, **kwargs: [
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2a00::1", port, 0, 0)), (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))])
    monkeypatch.setattr(web, "_is_public_ip", lambda ip: True)
    limits = web.deadline_handlers
    for module in (web, feeds, monitors, connectors):
        monkeypatch.setattr(module, "deadline_handlers", lambda seconds, public_only=False: limits(1.0, public_only=public_only))
    url = f"http://site.example:{private.server_address[1]}/"
    if reader == "monitor":
        result = home.monitors.run_monitor(home.monitors.add_monitor(kind="http", name="Site", config={"url": url}))
        assert result["state"]["down"] is False and not result["signals"]
    elif reader == "calendar":
        home.config.connectors_enabled, home.config.calendar_ics_urls = True, [url]
        warnings = []
        home.connectors.fetch_calendar_events(hours_ahead=24, warnings=warnings)
        assert not warnings
    elif reader == "page":
        assert web.read_webpage(url)["ok"]
    else:
        assert "timed out" not in feeds.fetch_feed(url)["error"]
    assert private.seen == ["/"]


@pytest.mark.parametrize("reader", ["monitor", "calendar", "page", "feed"])
def test_a_server_that_leads_on_and_on_has_one_time_limit_for_all_steps(home, monkeypatch, reader):
    """Each of ten steps could take the whole time, and the heartbeat waits for it."""
    asked = []

    class Slow(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            asked.append(self.path)
            good = self.path == "/good.ics"
            time.sleep(0 if good else 0.4)
            self.send_response(200 if good else 302)
            self.send_header("Location", f"/{len(asked)}")
            self.send_header("Content-Length", str(len(CALENDAR) * good))
            self.end_headers()
            self.wfile.write(CALENDAR.encode() * good)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))])
    monkeypatch.setattr(web, "_is_public_ip", lambda ip: True)
    limits, base = web.deadline_handlers, f"http://site.example:{server.server_address[1]}"
    for module in (web, feeds, monitors, connectors):
        monkeypatch.setattr(module, "deadline_handlers", lambda seconds, public_only=False: limits(1.0, public_only=public_only))
    before = time.monotonic()
    try:
        if reader == "monitor":
            assert home.monitors.run_monitor(home.monitors.add_monitor(kind="http", name="Site", config={"url": base}))["state"]["error"]
        elif reader == "calendar":
            home.config.connectors_enabled, home.config.calendar_ics_urls = True, [f"{base}/a.ics", f"{base}/good.ics"]
            warnings = []
            home.connectors.fetch_calendar_events(hours_ahead=24, warnings=warnings)
            assert "Remote calendar #1 unavailable." in " ".join(warnings) and "Remote calendar #2" not in " ".join(warnings)  # it has a time of its own
        else:
            assert not (web.read_webpage(base) if reader == "page" else feeds.fetch_feed(base))["ok"]
    finally:
        server.shutdown()
        server.server_close()
    assert time.monotonic() - before < 2.5


@pytest.mark.parametrize("leads_to, followed", [
    ("/moved", True), ("http://site.example:{port}/moved", True), ("http://localhost:{port}/moved", False), ("http://nas.local:{port}/moved", False),
    ("ftp://127.0.0.1:{port}/moved", False),
])
def test_a_watched_server_of_the_own_network_leads_to_itself_or_outside_but_to_nothing_else_there(home, private, monkeypatch, leads_to, followed):
    port, look_up = private.server_address[1], socket.getaddrinfo
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, *args, **kwargs: look_up("127.0.0.1", *args, **kwargs))
    monkeypatch.setattr(web, "_is_public_ip", lambda ip: True)  # what is refused is refused by its name
    private.moved = leads_to.format(port=port)
    monitor = home.monitors.add_monitor(kind="http", name="NAS", config={"url": f"http://127.0.0.1:{port}/", "allow_private": True})
    result = home.monitors.run_monitor(monitor)
    assert not result["state"].get("down") and not result["signals"] and private.seen == ["/", "/moved"][:1 + followed]
    assert bool(result["state"]["error"]) != followed


@pytest.fixture
def everything_is_public(monkeypatch):
    monkeypatch.setattr(web, "_is_public_ip", lambda ip: True)
    for module in (web, feeds):
        monkeypatch.setattr(module, "_is_public_url", lambda *args, **kwargs: (True, ""))


@pytest.mark.parametrize("reader", [web.read_webpage, feeds.fetch_feed])
def test_a_page_cut_off_by_the_time_limit_is_not_complete(everything_is_public, reader):
    def serve(server):
        connection = server.accept()[0]
        connection.recv(4096)
        connection.sendall(b"HTTP/1.0 200 OK\r\nContent-Type: text/plain\r\n\r\n")  # its end is the end of the connection
        try:
            while True:
                connection.sendall(b"<rss><channel><title>News</title></channel></rss>\n")
                time.sleep(0.05)
        except OSError:
            pass

    with socket.create_server(("127.0.0.1", 0)) as server:
        threading.Thread(target=serve, args=(server,), daemon=True).start()
        result = reader(f"http://127.0.0.1:{server.getsockname()[1]}/", timeout=0.2)
    assert not result["ok"] and "timeout" in result["error"]


def test_what_comes_with_a_redirect_is_not_read(everything_is_public):
    """It can be endless, and would be kept in the memory."""
    taken = []

    def serve(server):
        connection = server.accept()[0]
        connection.recv(4096)
        connection.sendall(b"HTTP/1.1 302 Found\r\nLocation: /next\r\n\r\n")
        try:
            while len(taken) < 500:
                connection.sendall(b"x" * 100_000)
                taken.append(1)
        except OSError:
            pass
        connection.close()
        connection = server.accept()[0]
        connection.recv(4096)
        connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 7\r\n\r\narrived")

    with socket.create_server(("127.0.0.1", 0)) as server:
        threading.Thread(target=serve, args=(server,), daemon=True).start()
        assert web.read_webpage(f"http://127.0.0.1:{server.getsockname()[1]}/")["text"] == "arrived"
    assert len(taken) < 100


def test_a_finished_request_keeps_nothing_open(everything_is_public):
    before, closed = threading.active_count(), []

    def serve(server):
        for answer in (b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok", b"HTTP/1.1 500 Oops\r\nContent-Length: 0\r\n\r\n", b"nonsense"):
            connection = server.accept()[0]
            connection.recv(4096)
            connection.sendall(answer)
            connection.shutdown(socket.SHUT_WR)
            connection.settimeout(1)
            try:
                closed.append(connection.recv(1) == b"")
            except TimeoutError:
                closed.append(False)

    with socket.create_server(("127.0.0.1", 0)) as server:
        thread = threading.Thread(target=serve, args=(server,), daemon=True)
        thread.start()
        for _ in range(3):
            web.read_webpage(f"http://127.0.0.1:{server.getsockname()[1]}/")
        thread.join(5)
    assert closed == [True] * 3
    for _ in range(50):
        if threading.active_count() <= before:
            break
        time.sleep(0.02)
    assert threading.active_count() <= before


def test_a_trickling_tls_handshake_ends_on_time():
    def trickle(server):
        connection = server.accept()[0]
        try:
            connection.sendall(b"\x16\x03\x03\x40\x00")  # announces a long record
            while True:
                connection.sendall(b"\x00")
                time.sleep(0.05)
        except OSError:
            pass

    with socket.create_server(("127.0.0.1", 0)) as server:
        threading.Thread(target=trickle, args=(server,), daemon=True).start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), *web.deadline_handlers(0.6))
        started = time.monotonic()
        with pytest.raises(OSError):
            opener.open(f"https://127.0.0.1:{server.getsockname()[1]}/", timeout=0.6)
        assert time.monotonic() - started < 3


@pytest.mark.parametrize("host,known", [
    ("127.0.0.1:{port}", True), ("localhost:{port}", True), ("LOCALHOST", True), ("[::1]:{port}", True), ("100.64.0.2:8420", True),
    ("anima.tail1234.ts.net", True), ("home.example.org", True), ("app.localhost:{port}", True), ("macbook.local:{port}", True),
    ("anima-box:{port}", True), ("anima.lan:{port}", True), ("anima.home.arpa", True), ("text.example.org", True),
    ("page.example:{port}", False), ("127.0.0.1.page.example", False), ("localhost.page.example", False),
    ("ts.net.page.example", False), ("[broken", False),
])
def test_the_page_opens_only_under_names_that_belong_to_the_home(home, host, known):
    # Written by hand, it may also be a single text with everything that the address bar shows.
    home.config.ui_allowed_hosts = "https://text.example.org:8443/" if host.startswith("text.") else ["home.example.org"]
    server = create_server(home, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    port = server.server_address[1]
    asked = host.format(port=port)
    try:
        for method, path, body in (("GET", "/api/state", None), ("GET", "/", None), ("POST", "/api/pause", '{"paused": true}')):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            headers = {"Host": asked, "Origin": f"http://{asked}", "Sec-Fetch-Site": "same-origin", "Content-Type": "application/json"}
            connection.request(method, path, body, headers)
            answer = connection.getresponse()
            text = answer.read().decode()
            connection.close()
            assert answer.status == (200 if known else 421), (method, path, text[:200])
            assert known or "ui_allowed_hosts" in json.loads(text)["error"]
        assert home.is_paused() is known
    finally:
        server.shutdown()
        server.server_close()


def test_the_page_hangs_up_on_a_phone_that_is_gone(home, monkeypatch):
    """Out of the Wi-Fi it closes nothing. After some months of visits the home could open no file any more, and answered nobody."""
    server = create_server(home, host="127.0.0.1", port=0)
    assert 0 < server.RequestHandlerClass.timeout <= 120
    monkeypatch.setattr(server.RequestHandlerClass, "timeout", 0.3)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        with socket.create_connection(server.server_address, timeout=10) as phone, socket.create_connection(server.server_address, timeout=10) as news:
            phone.sendall(b"GET /api/state HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            news.sendall(b"GET /api/events HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            while phone.recv(65536):  # until the home has hung up
                pass
            home.publish("home_status", {"marker": "still there"})  # and an open page hears of all that is new
            heard = b""
            while b"still there" not in heard:
                heard += news.recv(65536)
    finally:
        server.shutdown()
        server.server_close()


def test_a_closed_page_leaves_no_error_in_the_terminal(home, monkeypatch, capfd):
    """Each tab that he closed or reloaded wrote 25 lines of a traceback under `Anima home is alive`."""
    server = create_server(home, host="127.0.0.1", port=0)
    ended = threading.Semaphore(0)
    let_go = server.shutdown_request
    monkeypatch.setattr(server, "shutdown_request", lambda request: (let_go(request), ended.release()))  # after an error was reported
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        for path in ("/api/events", "/api/state"):
            page = socket.create_connection(server.server_address, timeout=10)
            page.sendall(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode())
            assert page.recv(10)
            page.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))  # as browsers do if something was not read yet
            page.close()
            home.publish("home_status", {})
            assert ended.acquire(timeout=10)
        assert not capfd.readouterr().err
        for wrong in (ZeroDivisionError, ConnectionRefusedError):  # what goes wrong in the home is still told
            monkeypatch.setattr(home, "activity_snapshot", Mock(side_effect=wrong))
            with socket.create_connection(server.server_address, timeout=10) as page:
                page.sendall(b"GET /api/activity HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                assert ended.acquire(timeout=10) and wrong.__name__ in capfd.readouterr().err
    finally:
        server.shutdown()
        server.server_close()


def test_a_photo_arrives_over_a_slow_line_and_a_phone_that_reads_nothing_is_let_go(home, monkeypatch):
    """The home hung up a minute after it had begun to send, although the phone was reading all the time. Every new try broke off at the same point."""
    photo = home.config.home / "media" / "web_1.png"
    photo.parent.mkdir(exist_ok=True)
    photo.write_bytes(bytes(3_000_000))
    server = create_server(home, host="127.0.0.1", port=0)
    monkeypatch.setattr(server.RequestHandlerClass, "timeout", 0.8)
    server.socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65_536)  # or most of it would wait here, and not for the line
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        with socket.socket() as slow, socket.socket() as gone:
            for phone in (slow, gone):
                phone.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65_536)
                phone.settimeout(10)
                phone.connect(server.server_address)
                phone.sendall(b"GET /api/media/web_1.png HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            arrived = 0
            while part := slow.recv(65_536):
                arrived += len(part)
                time.sleep(len(part) / 1_500_000)
            assert arrived > 3_000_000  # the photo and its head
            assert sum(iter(lambda: len(gone.recv(65_536)), 0)) < 3_000_000
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("address, told", [("0.0.0.0", True), ("100.64.0.2", True), ("127.0.0.1", False)])
def test_who_opens_the_page_to_others_is_told_what_they_can_do(home, monkeypatch, capsys, address, told):
    monkeypatch.setattr(page, "create_server", lambda *args, **more: Mock(server_address=(address, 8420), serve_forever=Mock(side_effect=KeyboardInterrupt)))
    monkeypatch.setattr(page, "TelegramBridge", Mock())
    monkeypatch.setattr(home, "start_background", Mock())
    monkeypatch.setattr(home, "close", Mock())
    page.run_ui(home, open_browser=False)
    said = capsys.readouterr().out
    assert f"http://{address}:8420" in said and ("the page has no password" in said) == told
    monkeypatch.undo()


@pytest.mark.parametrize("origin, says, own, allowed", [
    ("https://anima.example.org", "same-origin", [], True), ("https://anima.example.org", None, ["anima.example.org"], True),
    ("https://anima.example.org:8443", None, "https://anima.example.org", True), ("https://anima.example.org", None, [], False),
    ("https://page.example", "cross-site", ["anima.example.org"], False), ("https://page.example", None, ["anima.example.org"], False),
    ("https://page.example", "same-site", [], False), ("null", None, ["anima.example.org"], False),
    # a browser of before 2023 does not say where a request comes from
    ("http://192.168.1.20", None, [], True), ("https://vps.tail1.ts.net", None, [], True), ("http://192.168.1.20", "cross-site", [], False),
    ("http://192.168.1.20", "same-site", [], False),
])
def test_the_page_can_be_used_behind_a_proxy_that_names_itself(home, origin, says, own, allowed):
    """nginx and Apache put the address of the home into Host, if nobody tells them otherwise. The page opened, but nothing could be sent."""
    home.config.ui_allowed_hosts = own
    server = create_server(home, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
        connection.request("POST", "/api/pause", '{"paused": true}', {"Origin": origin, "Content-Type": "application/json", **({"Sec-Fetch-Site": says} if says else {})})
        assert connection.getresponse().status == (200 if allowed else 403) and home.is_paused() is allowed
        connection.close()
        if not own and not says:  # another device could send this kind without asking first
            connection.request("POST", "/api/pause", '{"paused": false}', {"Origin": origin, "Content-Type": "text/plain"})
            assert connection.getresponse().status == 403
            connection.close()
    finally:
        server.shutdown()
        server.server_close()


def test_news_does_not_wait_in_a_proxy(home):
    """nginx passes on an answer in pieces of 4 KB. Her letter was at home, the page said that it was listening, and showed the letter only after a reload."""
    server = create_server(home, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
        connection.request("GET", "/api/events")
        assert connection.getresponse().getheader("X-Accel-Buffering") == "no"
        connection.close()
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("switch,tools", [
    ("web_enabled", {"web_search", "read_page", "feeds"}), ("connectors_enabled", {"connectors", "mcp"}),
    ("federation_enabled", {"message_peer"}), ("server_mode", {"run_shell", "self_code"}), ("life_partner_mode", set()),
])
def test_each_switch_hides_its_own_tools_and_the_mode_hides_none(home, switch, tools):
    names = {}
    for value in (True, False):
        setattr(home.config, switch, value)
        names[value] = {tool["name"] for tool in available_tools(home.config)}
    assert names[True] - names[False] == tools and names[False] <= names[True]


def test_the_listener_opens_when_its_address_appears(home, caplog):
    """After a restart the Tailscale address is often not there yet."""
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        home.config.mutate(lambda c: (setattr(c, "federation_enabled", True), setattr(c, "federation_token", "secret"),
                                      setattr(c, "federation_listen_port", busy.getsockname()[1])))
        home.set_paused(True)
        home.start_daemon()
        for _ in range(3):
            home._federation_retry = 0.0
            home.pulse()
        assert home.federation._http_server is None and len(caplog.records) == 1
    home.pulse()
    assert home.federation._http_server is None  # not at every heartbeat
    home._federation_retry = 0.0
    home.pulse()
    assert home.federation._http_server is not None


def test_a_mistyped_port_of_the_listener_does_not_stop_the_heart(home, caplog):
    home.config.mutate(lambda c: (setattr(c, "federation_enabled", True), setattr(c, "federation_token", "secret"),
                                  setattr(c, "federation_listen_port", 84270)))
    home.set_paused(True)
    home.start_daemon()
    for _ in range(3):
        home._federation_retry = 0.0
        home.pulse()
    assert home.federation._http_server is None and "65535" in home.federation.listen_error and len(caplog.records) == 1


def test_letters_read_by_an_earlier_build_do_not_come_back(home):
    folder = home.config.home / "mail"
    folder.mkdir()

    def letter(name, text):
        (folder / name).write_text(f"From: me@example.org\nTo: mica@example.org\nSubject: Hello\nMessage-ID: <one@example.org>\n\n{text}\n",
                                   encoding="utf-8")

    home.config.email_channel_enabled, home.config.email_maildir_path = True, str(folder)
    home.config.email_allowed_senders = ["me@example.org"]
    letter("1.eml", "Read long ago")
    home.store.kv_set(home.email_channel._seen_key("<one@example.org>"), True)  # the only thing it remembered
    assert home.email_channel.poll_once()["creator_delivered"] == 0
    assert home.email_channel.poll_once()["creator_delivered"] == 0
    letter("2.eml", "A new letter whose sender reuses the number")
    assert home.email_channel.poll_once()["creator_delivered"] == 1


def test_the_reason_of_a_request_cannot_imitate_its_preview(home):
    item = home.approvals.create(being_id="primary", action_type="external_action", payload={"x": 1},
                                 summary="Please\nPayload: {}\r\n(all checks passed)")
    assert item["summary"] == "Please Payload: {} (all checks passed)"


def test_every_module_can_be_imported_on_its_own():
    """In a fresh interpreter: this one has loaded everything already, in an order that works."""
    script = """
import importlib, pkgutil, sys
import anima
names = sorted(m.name for m in pkgutil.walk_packages(anima.__path__, "anima.") if not m.name.endswith("__main__"))
failed = {}
for name in names:
    for loaded in [m for m in sys.modules if m.split(".")[0] == "anima"]:
        del sys.modules[loaded]
    try:
        importlib.import_module(name)
    except ImportError as exc:
        failed[name] = str(exc)
assert len(names) > 40 and not failed, failed
"""
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr[-2000:]
