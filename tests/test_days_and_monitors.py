"""Calendars and monitors over days: networks that fail for a moment, full days, odd time zones, and monitors that see nothing."""

import http.server
import json
import sys
import threading
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import pytest

from anima.config import Config
from anima.core.world import World
from anima.tools.registry import ToolContext, execute_tool
from anima.web.server import create_server

from homes import SILENT

NOON = datetime(2026, 3, 17, 12, tzinfo=timezone.utc)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "_lookup_env_or_dotenv", lambda *args: "")
    with closing(World(Config(home=tmp_path / "home", default_model="openai:main", user_timezone="UTC", **{**SILENT, "connectors_enabled": True}))) as world:
        world.ensure_initialized(primary_name="Mica")
        yield world


def event(uid, start, minutes=60, zone="", **more):
    form = "%Y%m%dT%H%M%S" + ("" if zone else "Z")
    lines = [f"UID:{uid}", f"SUMMARY:{more.pop('SUMMARY', uid)}", f"DTSTART{f';TZID={zone}' if zone else ''}:{start:{form}}", f"DURATION:PT{minutes}M"]
    return "\n".join(["BEGIN:VEVENT", *lines, *(f"{key.replace('_', '-')}:{value}" for key, value in more.items()), "END:VEVENT"])


def calendar(home, *events, name="a.ics"):
    path = home.config.home / name
    path.write_text("\n".join(["BEGIN:VCALENDAR", *events, "END:VCALENDAR"]))
    home.config.calendar_ics_paths = [str(path)]
    return path


def signals(home, category=""):
    return home.store.query("SELECT category, severity, title, consumed_at FROM life_signals WHERE category LIKE ? ORDER BY id", (category or "%",))


def tools_of(home):
    context = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config, connectors=home.connectors, monitors=home.monitors,
                          approvals=home.approvals)
    return lambda tool, /, **args: execute_tool(context, tool, args)


def test_a_read_that_fails_once_does_not_cost_the_reminder(home):
    path = calendar(home, event("Interview", NOON))
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    text = path.read_text()
    for minutes in range(60, 0, -1):
        path.write_text(text[:40] if minutes in (15, 14) else text)  # a sync program is just writing it
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=minutes))
        if minutes == 14:
            assert not [s for s in signals(home) if s["severity"] == "urgent"]
        if minutes == 12:  # it looks again after 1, 2, 4 minutes, and not after a quarter of an hour
            assert [s["severity"] for s in signals(home, "meeting_prep") if not s["consumed_at"]] == ["urgent"]


def test_a_calendar_check_that_breaks_down_is_repeated_soon(home):
    calendar(home, event("Interview", NOON))
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    looks = []
    with patch.object(home.monitors, "_check_calendar", side_effect=lambda *args: looks.append(args[3]) or 1 / 0):
        for minutes in range(20):
            home.monitors.tick_due(now_utc=NOON + timedelta(minutes=minutes))
    assert [(at - NOON) // timedelta(minutes=1) for at in looks] == [0, 1, 3, 7, 15]


def test_an_interval_of_an_hour_does_not_miss_meetings(home):
    calendar(home, event("Interview", NOON))
    home.monitors.add_monitor(kind="calendar", name="Calendar", interval_minutes=60)
    for minutes in range(110, 0, -1):
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=minutes))
    assert any(s["severity"] == "urgent" for s in signals(home, "meeting_prep"))


def test_a_monitor_with_a_time_from_the_future_is_due(home):
    calendar(home)
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    assert home.monitors.tick_due(now_utc=NOON + timedelta(days=30))  # the clock of the computer was a month ahead
    assert home.monitors.tick_due(now_utc=NOON)


def test_the_same_overlap_is_told_once(home):
    calendar(home, event("Interview", NOON), event("Dentist", NOON + timedelta(minutes=30)))
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    for hours in range(24, 3, -1):
        home.monitors.tick_due(now_utc=NOON - timedelta(hours=hours))
        with home.store.tx() as c:  # she has woken up and read it, and an hour passes
            for row in home.store.query("SELECT id, created_at FROM life_signals"):
                earlier = (datetime.fromisoformat(row["created_at"]) - timedelta(hours=1)).isoformat(timespec="seconds")
                c.execute("UPDATE life_signals SET created_at=?, consumed_at=?, episode_id=1 WHERE id=?", (earlier, earlier, row["id"]))
    assert len(signals(home, "calendar_conflict")) == 1


def test_an_entry_in_an_unknown_time_zone_does_not_hide_the_others(home):
    odd = event("Old", NOON + timedelta(days=9), zone="W. Europe Standard Time")
    standup = event("Standup", NOON - timedelta(days=5), 15, RRULE="FREQ=DAILY")
    moved = event("Standup", NOON + timedelta(hours=3), 15, RECURRENCE_ID=f"{NOON:%Y%m%dT%H%M%SZ}", SEQUENCE=1)
    dentist = event("Dentist", NOON + timedelta(hours=1))

    def listed():
        events = home.connectors.fetch_calendar_events(now_utc=NOON - timedelta(hours=4), hours_ahead=12)
        return [(e["title"], e["start"][11:16]) for e in events]

    calendar(home, odd, standup, moved, dentist)
    assert listed() == [("Dentist", "13:00"), ("Standup", "15:00")]
    calendar(home, odd, standup)  # the move was undone, the dentist deleted
    assert listed() == [("Standup", "12:00")]


def test_an_entry_that_can_no_longer_be_read_keeps_its_reminder(home):
    calendar(home, event("Interview", NOON))
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    home.monitors.tick_due(now_utc=NOON - timedelta(minutes=55))
    assert [s["title"] for s in signals(home, "meeting_prep") if not s["consumed_at"]]
    calendar(home, event("Interview", NOON, zone="W. Europe Standard Time"), event("Dentist", NOON + timedelta(days=2)))
    home.monitors.tick_due(now_utc=NOON - timedelta(minutes=35))
    assert [s["title"] for s in signals(home, "meeting_prep") if not s["consumed_at"]]
    calendar(home, event("Dentist", NOON + timedelta(days=2)))
    home.monitors.tick_due(now_utc=NOON - timedelta(minutes=19))
    assert not [s for s in signals(home, "meeting_prep") if not s["consumed_at"]]  # but not if it was deleted


def test_a_moved_series_of_dates_has_no_gap_where_the_clocks_skip_midnight(home):
    home.config.user_timezone = "Africa/Cairo"
    market = ["BEGIN:VEVENT", "UID:x", "SUMMARY:Market", "DTSTART;VALUE=DATE:20260410", "RRULE:FREQ=WEEKLY;COUNT=4", "END:VEVENT"]
    moved = ["BEGIN:VEVENT", "UID:x", "SUMMARY:Market", "SEQUENCE:1", "RECURRENCE-ID;VALUE=DATE;RANGE=THISANDFUTURE:20260417", "DTSTART;VALUE=DATE:20260418", "END:VEVENT"]
    calendar(home, "\n".join(market), "\n".join(moved))
    events = home.connectors.fetch_calendar_events(now_utc=datetime(2026, 4, 9, 12, tzinfo=timezone.utc), hours_ahead=24 * 28)
    assert [f"{datetime.fromisoformat(e['start']).astimezone(ZoneInfo('Africa/Cairo')):%m-%d}" for e in events] == ["04-10", "04-18", "04-25", "05-02"]


@pytest.mark.parametrize("zone, first, step, last", [
    ("Africa/Cairo", "2026-04-17", 7, "2026-05-01"), ("Asia/Beirut", "2026-03-27", 1, "2026-03-31"),
    ("Africa/Cairo", "2026-04-24", 1, "2026-04-26"), ("Europe/Kyiv", "2026-03-28", 1, "2026-03-30"),  # the first begins on such a day
])
def test_dates_exist_also_where_the_clocks_skip_midnight(home, zone, first, step, last):
    home.config.user_timezone = zone
    here = ZoneInfo(zone)
    day = datetime.fromisoformat(first)
    count = (datetime.fromisoformat(last) - day).days // step + 1
    calendar(home, "\n".join(["BEGIN:VEVENT", "UID:x", "SUMMARY:Market", f"DTSTART;VALUE=DATE:{day:%Y%m%d}", f"DTEND;VALUE=DATE:{day + timedelta(days=1):%Y%m%d}",
                              f"RRULE:FREQ={'WEEKLY' if step == 7 else 'DAILY'};COUNT={count}", "END:VEVENT"]))
    events = home.connectors.fetch_calendar_events(now_utc=day.replace(tzinfo=timezone.utc) - timedelta(hours=12), hours_ahead=24 * 14 + 12)
    spans = [tuple(datetime.fromisoformat(e[side]) for side in ("start", "end")) for e in events]
    assert spans == [tuple((day + timedelta(days=n * step + more)).replace(tzinfo=here).astimezone(timezone.utc) for more in (0, 1)) for n in range(count)]
    assert f"{spans[-1][0].astimezone(here):%Y-%m-%d}" == last


def test_the_briefing_of_a_full_day_names_every_meeting_and_the_conflict(home):
    guests = {f"ATTENDEE;CN=Guest number {n}": f"mailto:guest{n}@example.org" for n in range(3)}
    day = [event(f"Meeting about topic {n}", NOON + timedelta(minutes=45 * n), 45, LOCATION="https://video.example.org/j/" + "9" * 40, **guests) for n in range(8)]
    calendar(home, *day, event("Board call", NOON + timedelta(minutes=45 * 7 + 15), 45, LOCATION="Room 4", **guests))
    home.proactive.trigger_briefing("primary", now_local=NOON - timedelta(hours=3), manual=True)
    summary = home.store.query_one("SELECT summary FROM life_signals WHERE category='briefing'")["summary"]
    assert "CONFLICT" in summary and "Board call" in summary and all(f"topic {n}" in summary for n in range(8))
    assert len(summary) < 1900 and "truncated" not in summary
    calendar(home, *(event(f"Talk {n} " + "x" * 70, NOON + timedelta(minutes=10 * n), 5) for n in range(40)))
    home.proactive.trigger_briefing("primary", now_local=NOON - timedelta(hours=3), manual=True)
    summary = home.store.query_one("SELECT summary FROM life_signals WHERE category='briefing' ORDER BY id DESC")["summary"]
    assert "more, see connectors(action='calendar_upcoming')" in summary


# ---- monitors that see nothing, or something else

def test_a_monitor_that_sees_nothing_says_so_in_every_list(home, capsys):
    home.config.calendar_ics_paths = [str(home.config.home / "gone.ics")]
    home.config.save()
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    home.monitors.tick_due()
    from anima import cli
    with patch.object(cli, "_world", return_value=home), patch.object(home, "close"):
        cli.main(["monitor", "list"])
    for said in (tools_of(home)("monitor", action="list"), home.handle_creator_input("/monitors")["reply"], capsys.readouterr().out,
                 json.dumps(home.activity_snapshot()["monitors"])):
        assert "Calendar file #1 unavailable." in said


@pytest.fixture
def site():
    class Page(http.server.BaseHTTPRequestHandler):
        body, kind = b"", "text/html"

        def log_message(self, *args): pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", self.kind)
            self.send_header("Content-Length", str(len(self.body)))
            self.end_headers()
            self.wfile.write(self.body)

    server = http.server.HTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    Page.url = f"http://127.0.0.1:{server.server_port}"
    yield Page
    server.shutdown()
    server.server_close()


def test_a_large_page_is_watched_and_other_encodings_are_read(home, site):
    price = home.monitors.add_monitor(kind="http", name="Price", config={"url": site.url, "allow_private": True, "track_change": True})
    for text in ("$10", "$11"):
        site.body = (text + " " * 400_000).encode()
        result = home.monitors.run_monitor(price)
    assert result["signals"][0]["created"]
    site.kind, site.body = "text/html; charset=windows-1251", "Є в наявності".encode("windows-1251")
    stock = home.monitors.add_monitor(kind="http", name="Stock", config={"url": site.url, "allow_private": True, "must_contain": "наявності"})
    assert not home.monitors.run_monitor(stock)["signals"]
    site.kind, site.body = "text/html; charset=utf8mb4", "Є в наявності".encode()  # there is no such charset
    assert not home.monitors.run_monitor(stock)["signals"] and [m["problem"] for m in home.monitors.list_monitors()] == ["", ""]


def test_a_command_that_prints_text_is_no_calendar(home):
    home.config.calendar_cli_cmd = f"{sys.executable} -c \"print('Interview at 09:30')\""
    monitor = home.monitors.add_monitor(kind="calendar", name="Calendar")
    assert "need iCalendar data" in home.monitors.run_monitor(monitor)["state"]["warnings"][0]
    assert "Interview at 09:30" in tools_of(home)("connectors", action="calendar_today")


def test_who_can_connect_a_calendar_is_told_how(home):
    monitor = home.monitors.add_monitor(kind="calendar", name="Calendar")
    assert home.monitors.run_monitor(monitor)["state"]["warnings"] == ["No calendar is connected yet."]  # the page shows this to the creator
    assert "propose_source" in tools_of(home)("connectors", action="calendar_upcoming")


@pytest.mark.parametrize("way", ["page", "approval"])
def test_the_first_calendar_is_watched_without_being_asked(home, way):
    path = calendar(home, event("Interview", NOON))
    home.config.calendar_ics_paths = []
    home.config.save()
    server = create_server(home, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def connect(value):
        if way == "approval":
            item = home.approvals.create(being_id="primary", action_type="add_connector", summary="Calendar",
                                         payload={"kind": "calendar_ics_path", "value": value})
            return home.approvals.decide(item["id"], approve=True)["result"]
        import urllib.request
        request = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/api/settings", json.dumps({"calendar_ics_paths": [value]}).encode(),
                                         {"Content-Type": "application/json"})
        return urllib.request.urlopen(request, timeout=5).read().decode()

    try:
        said = connect(str(path))
        assert [m["name"] for m in home.monitors.list_monitors()] == ["Calendar"] and (way == "page" or "watched from now on" in said)
        home.monitors.remove_monitor(home.monitors.list_monitors()[0]["id"], being_id="primary")
        connect("/other.ics")
        assert not home.monitors.list_monitors()  # he has removed it, so it stays away
    finally:
        server.shutdown()
        server.server_close()
