"""Calendars and monitors over days: networks that fail for a moment, full days, odd time zones, and monitors that see nothing."""

import gzip
import hashlib
import http.server
import itertools
import json
import logging
import os
import re
import socket
import sqlite3
import sys
import threading
import time
import tracemalloc
import zoneinfo
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import pytest

from anima.config import Config
from anima.core import monitors as monitors_module
from anima.core.world import World
from anima.timezones import _USUAL_NAMES, find_zone
from anima.tools import connectors, web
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


def an_hour_later(home, *, read=True):
    """She has woken up and read what there was, or nobody was there to read it."""
    with home.store.tx() as c:
        if read:
            c.execute("UPDATE life_signals SET consumed_at=created_at, episode_id=1 WHERE consumed_at IS NULL")
        for row in home.store.query("SELECT id, created_at, consumed_at FROM life_signals"):
            created, consumed = [at and (datetime.fromisoformat(at) - timedelta(hours=1)).isoformat(timespec="seconds") for at in (row["created_at"], row["consumed_at"])]
            c.execute("UPDATE life_signals SET created_at=?, consumed_at=? WHERE id=?", (created, consumed, row["id"]))


def tools_of(home):
    context = ToolContext(home.store, home.memory, "primary", None, home.config.rooms_dir, home.config, connectors=home.connectors, monitors=home.monitors,
                          approvals=home.approvals)
    return lambda tool, /, **args: execute_tool(context, tool, args)


@pytest.mark.parametrize("cancelled", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_a_newer_stamp_replaces_a_meeting_before_its_urgent_wake(home, cancelled, reverse):
    newer = NOON + timedelta(hours=1)
    entries = [event("Interview", NOON, SEQUENCE=1, DTSTAMP="20260317T090000Z"),
               event("Interview", newer, SEQUENCE=1, DTSTAMP="20260317T100000Z", STATUS="CANCELLED" if cancelled else "CONFIRMED")]
    calendar(home, *(reversed(entries) if reverse else entries))
    home.monitors.add_monitor(kind="calendar", name="Agenda")
    now = NOON - timedelta(minutes=15)
    home.monitors.tick_due(now_utc=now)
    assert not home.get_being()["wake_requested_at"]
    seen = home.connectors.fetch_calendar_events(now_utc=now)
    assert [entry["start"] for entry in seen] == ([] if cancelled else [newer.isoformat()])


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("kind", ["next", "summer", "weekly", "extra", "weekly date", "weekly midnight"])
def test_a_shared_timetable_cancels_the_right_series_after_the_first_day(home, reverse, kind):
    start = NOON
    slot = NOON + timedelta(days=1)
    if kind == "summer":
        start = datetime(2026, 3, 28, 12, tzinfo=timezone.utc)
        slot = start + timedelta(days=1, hours=-2)  # noon in Madrid, now on summer time
        entries = [event("Lunch", start + timedelta(hours=offset), zone="Europe/Madrid", RRULE="FREQ=DAILY") for offset in (0, 1)]
    elif kind.startswith("weekly"):
        slot = start + timedelta(days=7)
        entries = [event("Lunch", start + timedelta(days=offset), RRULE="FREQ=WEEKLY") for offset in (0, 1)]
    elif kind == "extra":
        entries = [event("Lunch", start + timedelta(hours=offset), RDATE="20260318T1%d0000Z" % (2 + offset)) for offset in (0, 2)]
    else:
        entries = [event("Lunch", start + timedelta(hours=offset), RRULE="FREQ=DAILY") for offset in (0, 2)]
    original = {"weekly date": {"RECURRENCE-ID;VALUE=DATE": "20260324"}, "weekly midnight": {"RECURRENCE_ID": "20260324T000000"}}
    cancel = event("Lunch", slot, STATUS="CANCELLED", **original.get(kind, {"RECURRENCE_ID": slot.strftime("%Y%m%dT%H%M%SZ")}))
    calendar(home, *(reversed(entries) if reverse else entries), cancel)
    home.monitors.add_monitor(kind="calendar", name="Agenda")
    now = slot - timedelta(minutes=10)
    home.monitors.tick_due(now_utc=now)
    assert not home.get_being()["wake_requested_at"]
    seen = home.connectors.fetch_calendar_events(now_utc=now, hours_behind=0, hours_ahead=4)
    other = slot + timedelta(hours=1 if kind == "summer" else 2)
    assert [entry["start"] for entry in seen] == ([] if kind.startswith("weekly") else [other.isoformat()])


@pytest.mark.parametrize("revision", ["same", "cancelled", "moved", "gone", "unread", "healthy", "owner", "unread owner"])
def test_a_read_reminder_escalates_once_even_if_the_source_goes_away(home, revision):
    path = calendar(home, event("Interview", NOON))
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    for minute in range(60, 0, -1):
        if minute == 50 and not revision.startswith("unread"):
            an_hour_later(home)
        if minute == 46:
            if revision == "cancelled":
                calendar(home, event("Interview", NOON, SEQUENCE=2, STATUS="CANCELLED"))
            elif revision == "moved":
                calendar(home, event("Interview", NOON + timedelta(hours=2), SEQUENCE=2))
            elif revision == "gone":
                calendar(home)
        if minute == 30 and revision != "healthy":
            if revision.endswith("owner"):
                home.config.email_allowed_senders = ["another@example.org"]
            text = path.read_text()
            path.unlink()
        if minute == 9 and revision != "healthy" and not revision.endswith("owner"):
            path.write_text(text)
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=minute))
        if minute == 10:
            due = revision in ("same", "unread", "healthy")
            assert bool(home.get_being()["wake_requested_at"]) is due
            an_hour_later(home)
            with home.store.tx() as c:
                c.execute("UPDATE beings SET wake_requested_at=NULL")
    assert len([row for row in signals(home, "meeting_prep") if row["severity"] == "urgent"]) == int(due)
    assert not home.get_being()["wake_requested_at"]


@pytest.mark.parametrize("offline", [True, False])
@pytest.mark.parametrize("read", [True, False])
def test_only_the_latest_confirmed_room_is_queued_once_at_alarm_time(home, offline, read):
    path = calendar(home, event("Interview", NOON, LOCATION="Old"))
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    for minute in range(60, 10, -1):
        if minute == 50:
            an_hour_later(home)
            calendar(home, event("Interview", NOON, LOCATION="New", SEQUENCE=1))
        if minute == 35 and read:
            an_hour_later(home)
        if minute == 30 and offline:
            path.unlink()
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=minute))
    alerts = home.monitors.unconsumed_signals("primary")
    assert [(row["severity"], row["detail"]["location"]) for row in alerts] == [("urgent", "New")]


@pytest.mark.parametrize("offline", [True, False])
@pytest.mark.parametrize("read", [True, False])
def test_a_newly_confirmed_mirror_updates_the_pending_alarm(home, offline, read):
    paths = [calendar(home, event("a", NOON, SUMMARY="Interview")), calendar(home, name="b.ics")]
    home.config.calendar_ics_paths = list(map(str, paths))
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    for minute in range(60, 10, -1):
        if minute == 50:
            if read:
                an_hour_later(home)
            calendar(home, event("b", NOON, SUMMARY="Interview", LOCATION="Conference Room"), name="b.ics")
            home.config.calendar_ics_paths = list(map(str, paths))
        if minute == 30 and offline:
            for path in paths:
                path.unlink()
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=minute))
    alerts = home.monitors.unconsumed_signals("primary")
    assert [(row["severity"], row["detail"]["uid"], row["detail"]["location"]) for row in alerts] == [
        ("urgent", "b", "Conference Room")]


@pytest.mark.parametrize("replacement", ["new id", "other calendar", "cancelled copy"])
def test_a_confirmed_copy_keeps_its_alarm_if_the_source_then_fails(home, replacement):
    path = calendar(home, event("Original", NOON, SUMMARY="Interview"))
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    for minute in range(60, 0, -1):
        if minute == 50:
            an_hour_later(home)
            path = calendar(home, event("Copy", NOON, SUMMARY="Interview"),
                            name="b.ics" if replacement == "other calendar" else "a.ics")
        if minute == 44:
            # Publishers that rotate all IDs get stable internal keys.
            confirmed, = home.connectors.fetch_calendar_events(now_utc=NOON - timedelta(minutes=minute))
        if minute == 40 and replacement == "cancelled copy":
            calendar(home, event("Copy", NOON, SUMMARY="Interview", STATUS="CANCELLED", SEQUENCE=1))
            home.monitors.run_monitor(home.monitors.list_monitors()[0], now_utc=NOON - timedelta(minutes=minute))
        if minute == 30:
            path.unlink()
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=minute))
    due = replacement != "cancelled copy"
    assert bool(home.get_being()["wake_requested_at"]) is due
    urgent = [row for row in home.monitors.unconsumed_signals("primary") if row["severity"] == "urgent"]
    assert [row["detail"]["uid"] for row in urgent] == ([confirmed["uid"]] if due else [])
    if due:
        assert urgent[0]["detail"]["calendar_sources"] == home.connectors.calendar_source_ids()


@pytest.mark.parametrize("problem", ["stale", "invalid zone", "offline"])
def test_a_partial_calendar_keeps_the_last_confirmed_alarm_within_its_own_horizon(home, problem):
    path = calendar(home, event("Interview", NOON, SEQUENCE=3))
    home.monitors.add_monitor(kind="calendar", name="Routine", config={"meeting_prep_minutes": 180, "urgent_prep_minutes": 0})
    home.monitors.add_monitor(kind="calendar", name="Urgent", config={"hours_ahead": 1, "meeting_prep_minutes": 120, "urgent_prep_minutes": 120})
    for minute in range(150, 0, -1):
        if minute == 140:
            an_hour_later(home)
            if problem == "offline":
                path.unlink()
            elif problem == "stale":
                calendar(home, event("Interview", NOON, SEQUENCE=2))
            else:
                calendar(home, event("Interview", NOON, SEQUENCE=4, zone="Bad/Zone"))
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=minute))
        if minute >= 60:
            assert not home.get_being()["wake_requested_at"]
    assert [row["severity"] for row in signals(home, "meeting_prep")] == ["normal", "urgent"]
    assert home.get_being()["wake_requested_at"]


def test_a_read_that_fails_once_does_not_cost_the_reminder(home):
    path = calendar(home, event("Interview", NOON))
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    text = path.read_text()
    for minutes in range(60, 0, -1):
        path.write_text(text[:40] if minutes in (25, 24) else text)  # a sync program is just writing it
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=minutes))
        if minutes == 24:
            assert not [s for s in signals(home) if s["severity"] == "urgent"]
        if minutes == 22:  # it looks again after 1, 2, 4 minutes, and not after a quarter of an hour
            assert [s["severity"] for s in signals(home, "meeting_prep") if not s["consumed_at"]] == ["urgent"]


@pytest.mark.parametrize("gone_for", [2, 50])
def test_a_calendar_that_fails_before_the_meeting_does_not_cost_the_reminder(home, gone_for):
    """She had it for her next waking, and the server went away before it became urgent."""
    path = calendar(home, event("Interview", NOON), event("Lunch", NOON + timedelta(hours=1)))
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    text, urgent = path.read_text(), []
    for minutes in range(60, 5, -1):
        path.write_text(text[:40] if minutes <= 50 and minutes > 50 - gone_for else text)
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=minutes))
        if [s for s in signals(home, "meeting_prep") if s["severity"] == "urgent"] and not urgent:
            urgent = [minutes, home.get_being()["wake_requested_at"]]
    assert 10 <= urgent[0] <= 25 and urgent[1]
    assert len([s for s in signals(home, "meeting_prep") if s["severity"] == "urgent"]) == 1


def test_a_monitor_for_overlaps_alone_makes_no_reminder_urgent_while_the_calendar_is_away(home):
    path = calendar(home, event("Gym", NOON))
    home.monitors.add_monitor(kind="calendar", name="Reminders", config={"urgent_prep_minutes": 0})
    home.monitors.add_monitor(kind="calendar", name="Overlaps", config={"meeting_prep_minutes": 0})
    for minutes in range(60, 5, -1):
        if minutes == 45:
            path.unlink()
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=minutes))
    assert [s["severity"] for s in signals(home)] == ["normal"]


def test_a_setting_of_an_earlier_build_does_not_stop_the_other_monitors(home):
    calendar(home, event("Gym", NOON))
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    home.monitors.add_monitor(kind="system_metric", name="Disk")
    with home.store.tx() as c:
        c.execute("UPDATE monitors SET config='{\"hours_ahead\": 24.5}' WHERE name='Calendar'")
    for minutes in range(0, 180, 5):
        home.monitors.tick_due(now_utc=NOON + timedelta(minutes=minutes))
    looks = {m["name"]: m["last_checked_at"][:16] for m in home.monitors.list_monitors()}
    assert looks["Disk"] >= "2026-03-17T14:45"


def test_a_calendar_check_that_breaks_down_is_repeated_soon(home):
    calendar(home, event("Interview", NOON))
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    looks = []
    with patch.object(home.monitors, "_check_calendar", side_effect=lambda *args: looks.append(args[3]) or 1 / 0):
        for minutes in range(20):
            home.monitors.tick_due(now_utc=NOON + timedelta(minutes=minutes))
    assert [(at - NOON) // timedelta(minutes=1) for at in looks] == [0, 1, 3, 7, 15]


@pytest.mark.parametrize("prep, urgent, horizon, start, interval, expected", [
    (5, 0, 36, 10, 15, "normal"), (5, 0, 36, 6, 15, "normal"),
    (120, 120, 1, 75, 120, "urgent"), (120, 0, 1, 75, 120, "normal"),
    (0, 5, 1, 10, 15, None),
])
def test_calendar_polling_cannot_skip_the_whole_reminder_window(home, prep, urgent, horizon, start, interval, expected):
    calendar(home, event("Train", NOON))
    home.monitors.add_monitor(kind="calendar", name="Calendar", interval_minutes=interval, config={
        "meeting_prep_minutes": prep, "urgent_prep_minutes": urgent, "hours_ahead": horizon,
    })
    for minutes in range(start, 0, -1):
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=minutes))
    assert [row["severity"] for row in signals(home, "meeting_prep")] == ([expected] if expected else [])


@pytest.mark.parametrize("offset, expected", [(-330, False), (1, True), (150, True), (151, False), (630, False)])
def test_retrying_a_briefing_after_restart_observes_the_scheduled_window(home, offset, expected):
    cfg = home.config
    cfg.morning_briefing_enabled, cfg.morning_briefing_time = True, "08:30"
    at = NOON.replace(hour=8, minute=30)
    path = calendar(home)
    path.unlink()
    cfg.save()
    with home.store.tx() as c:
        c.execute("UPDATE beings SET state='{\"birth_done\": true}'")
    assert not home.proactive.tick_due(now_local=at)["briefings"]
    assert home.store.kv_get("briefing_put_off:primary")
    calendar(home)
    with closing(World(Config.load(cfg.home))) as again:
        assert bool(again.proactive.tick_due(now_local=at + timedelta(minutes=offset))["briefings"]) == expected
        if offset < 0:
            assert again.proactive.tick_due(now_local=at + timedelta(minutes=1))["briefings"] == ["primary"]
        if offset > 150:
            assert again.proactive.trigger_briefing(manual=True, now_local=at + timedelta(minutes=offset))["signal"]["created"]


def test_a_meeting_exactly_one_horizon_away_gets_a_reminder_before_it_starts(home):
    calendar(home, event("Train", NOON))
    home.monitors.add_monitor(kind="calendar", name="Calendar", interval_minutes=120, config={
        "meeting_prep_minutes": 120, "urgent_prep_minutes": 120, "hours_ahead": 1,
    })
    home.monitors.tick_due(now_utc=NOON - timedelta(hours=1))
    for minutes in range(59, 0, -1):
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=minutes) + timedelta(seconds=1))
    assert [s["severity"] for s in signals(home, "meeting_prep")] == ["urgent"]


def test_a_conflict_moved_to_noon_waits_until_quiet_hours_end(home):
    home.config.quiet_hours_start, home.config.quiet_hours_end = 23, 8
    home.monitors.add_monitor(kind="calendar", name="Calendar", config={"meeting_prep_minutes": 0})
    for seq, hour in enumerate((2, 12)):
        calendar(home, event("Gym", NOON.replace(hour=hour), SEQUENCE=seq),
                 event("Interview", NOON.replace(hour=hour, minute=10), SEQUENCE=seq))
        home.monitors.tick_due(now_utc=NOON.replace(hour=1, minute=15 * seq))
        assert bool(home.monitors.unconsumed_signals("primary")) == (seq == 0)
    assert not home.get_being()["wake_requested_at"]
    home.monitors.tick_due(now_utc=NOON.replace(hour=8))
    assert home.monitors.unconsumed_signals("primary")


def test_a_calendar_reenabled_before_the_meeting_replaces_the_withdrawn_reminder(home):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    calendar(home, event("Interview", now + timedelta(minutes=7)))
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    home.monitors.tick_due(now_utc=now)
    assert home.monitors.unconsumed_signals("primary")
    home.config.connectors_enabled = False
    home.monitors.dismiss_disabled_prompts()
    assert not home.monitors.unconsumed_signals("primary")
    home.config.connectors_enabled = True
    home.monitors.dismiss_disabled_prompts()
    home.monitors.tick_due(now_utc=now + timedelta(minutes=1))
    meeting, = home.monitors.unconsumed_signals("primary")
    assert meeting["severity"] == "urgent" and home.get_being()["wake_requested_at"]


def test_an_overlap_only_monitor_looks_again_before_its_horizon(home):
    calendar(home, event("Train", NOON + timedelta(minutes=70), 12), event("Call", NOON + timedelta(minutes=75), 12))
    home.monitors.add_monitor(kind="calendar", name="Calendar", interval_minutes=120,
                              config={"meeting_prep_minutes": 0, "hours_ahead": 1})
    for minute in range(0, 70, 5):
        home.monitors.tick_due(now_utc=NOON + timedelta(minutes=minute))
    assert signals(home, "calendar_conflict") and not signals(home, "meeting_prep")


@pytest.mark.parametrize("urgent", [0, 1, 2])
def test_a_short_reminder_cannot_wait_for_three_failed_calendar_scans(home, urgent):
    path = calendar(home, event("Interview", NOON))
    home.monitors.add_monitor(kind="calendar", name="Calendar", config={"urgent_prep_minutes": urgent})
    home.monitors.tick_due(now_utc=NOON - timedelta(minutes=4))
    assert not home.get_being()["wake_requested_at"]
    path.unlink()
    for minute in (3, 2, 1):
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=minute))
    assert bool(home.get_being()["wake_requested_at"]) == bool(urgent)


def test_an_interval_of_an_hour_does_not_miss_meetings(home):
    calendar(home, event("Interview", NOON))
    home.monitors.add_monitor(kind="calendar", name="Calendar", interval_minutes=60)
    for minutes in range(110, 0, -1):
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=minutes))
    assert any(s["severity"] == "urgent" for s in signals(home, "meeting_prep"))


@pytest.mark.parametrize("config, waits, wakes", [({}, 55, 25), ({"urgent_prep_minutes": 120}, None, 120), ({"meeting_prep_minutes": 120}, 115, 25),
                                                  ({"urgent_prep_minutes": 10 ** 15, "hours_ahead": 2}, None, 115)])
def test_who_wants_to_be_woken_earlier_needs_one_setting(home, config, waits, wakes):
    """She had set two hours and told him that it is done. The other setting cut them to one, and no text said that there are two."""
    calendar(home, event("Interview", NOON))
    home.monitors.add_monitor(kind="calendar", name="Calendar", config=config)
    told = {}
    for minutes in range(130, 0, -5):
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=minutes))
        for signal in signals(home, "meeting_prep"):
            told.setdefault(signal["severity"], minutes)
    assert (told.get("normal"), told["urgent"]) == (waits, wakes)
    settings = tools_of(home)("monitor", action="add", name="x", kind="calendar", config={"minutes": 120})
    assert "urgent_prep_minutes (25, from then on it wakes you)" in settings and "a reminder waits for your next waking" in settings


@pytest.mark.parametrize("asked", [10, 15, 25])
@pytest.mark.parametrize("opened", [0, 4, 8, 14])
def test_a_reminder_comes_at_the_minute_that_he_has_asked_for(home, asked, opened):
    """`Remind me 15 minutes before my meetings.` The home looked every quarter of an hour, counted from the moment in which he had opened the laptop,
    and on some days each reminder came one minute before."""
    calendar(home, event("Standup", NOON - timedelta(hours=1)), event("Dentist", NOON), event("Tea", NOON), event("Review", NOON + timedelta(minutes=5)))
    home.monitors.add_monitor(kind="calendar", name="Calendar", config={"urgent_prep_minutes": asked})
    came = {}
    for minutes in range(120 - opened, -6, -1):
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=minutes))
        for one in home.store.query("SELECT detail FROM life_signals WHERE category='meeting_prep' AND severity='urgent'"):
            came.setdefault(json.loads(one["detail"])["title"], minutes)
    assert came == {"Standup": 60 + asked, "Dentist": asked, "Tea": asked, "Review": asked - 5}


def test_an_overlap_of_every_month_is_known_after_a_month(home):
    """What she had read was forgotten after thirty days. So the board meeting of every first Monday woke her as if it were new."""
    for category in ("calendar_conflict", "meeting_prep"):
        for days in (100, 500):
            home.monitors.record_signal(being_id="primary", category=category, severity="normal", title=f"{category} {days}", summary="x")
            with home.store.tx() as c:
                c.execute("UPDATE life_signals SET consumed_at=? WHERE title=?", ((datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds"), f"{category} {days}"))
    home.monitors.prune_old_signals()
    assert [one["title"] for one in signals(home)] == ["calendar_conflict 100"]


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


def test_a_look_at_one_day_does_not_end_an_overlap_that_lies_beyond_it(home):
    """Apple and Thunderbird change a series from one day on. He edited it again, she asked for the next 24 hours, and an overlap in 27 hours woke her once more."""
    def edited(minute):
        stamp, day = {"LAST_MODIFIED": f"20260317T00{minute:02}00Z"}, NOON - timedelta(days=1)
        return [event("Call", NOON - timedelta(days=4), RRULE="FREQ=DAILY", **stamp), event("Dentist", NOON + timedelta(days=1), 90),
                event("Call", day + timedelta(minutes=30), **{"RECURRENCE_ID;RANGE=THISANDFUTURE": dates(day, 1)}, **stamp)]

    monitor = home.monitors.add_monitor(kind="calendar", name="Calendar", config={"meeting_prep_minutes": 0})
    for minute in (0, 1):
        calendar(home, *edited(minute))
        home.connectors.fetch_calendar_events(now_utc=NOON - timedelta(hours=3), hours_ahead=24)
        home.monitors.run_monitor(monitor, now_utc=NOON - timedelta(hours=3))
        an_hour_later(home)
    assert len(signals(home, "calendar_conflict")) == 1


@pytest.mark.parametrize("meanwhile", ["moved", "deleted", "free", "deleted beside an entry that cannot be read"])
def test_an_overlap_that_was_solved_and_comes_back_is_told_again(home, meanwhile):
    interview, half_past = event("Interview", NOON), NOON + timedelta(minutes=30)
    odd = [event("Old", NOON + timedelta(days=9), zone="Customized Time Zone")] if "beside" in meanwhile else []
    solved = {"moved": [event("Dentist", NOON + timedelta(hours=6), SEQUENCE=1)], "free": [event("Dentist", half_past, SEQUENCE=1, TRANSP="TRANSPARENT")]}
    home.monitors.add_monitor(kind="calendar", name="Calendar", config={"meeting_prep_minutes": 0})
    told = []
    for hours in range(24, 3, -1):
        dentist = solved.get(meanwhile, []) if 20 >= hours > 15 else [event("Dentist", half_past, SEQUENCE=2 if hours <= 15 else 0)]
        calendar(home, interview, *dentist, *odd)
        told += [hours for look in home.monitors.tick_due(now_utc=NOON - timedelta(hours=hours)) for s in look["signals"] if s["created"]]
        an_hour_later(home)
    assert told == [24, 15]


def test_an_overlap_that_was_solved_and_comes_back_in_the_other_calendar_is_told_again(home):
    """He enters the same appointment again, on the phone, where another calendar is preselected."""
    home.monitors.add_monitor(kind="calendar", name="Calendar", config={"meeting_prep_minutes": 0})
    dentist, private, told = event("Dentist", NOON + timedelta(minutes=30)), home.config.home / "private.ics", []
    for hours in range(24, 3, -1):
        calendar(home, event("Interview", NOON), *([dentist] if hours > 20 else []))
        private.write_text("\n".join(["BEGIN:VCALENDAR", *([dentist.replace("UID:Dentist", "UID:new")] if hours <= 15 else []), "END:VCALENDAR"]))
        home.config.calendar_ics_paths.append(str(private))
        told += [hours for look in home.monitors.tick_due(now_utc=NOON - timedelta(hours=hours)) for s in look["signals"] if s["created"]]
        an_hour_later(home)
    assert told == [24, 15]


@pytest.mark.parametrize("meetings, told", [
    ((14, 15), "Tue 08"), ((8, 9), "Mon 22"), ((-16, -15), "Tue 01"), ((-13, -12), "Tue 08"), ((-7, -6), "Tue 08"),
], ids=["tomorrow", "seen before", "early this morning", "later this morning", "in the afternoon"])
def test_an_overlap_waits_for_the_end_of_the_quiet_hours_unless_it_is_near(home, meetings, told):
    """It comes into sight 36 hours ahead, or somebody enters it at one in the night."""
    home.monitors.add_monitor(kind="calendar", name="Calendar", config={"meeting_prep_minutes": 0})
    first, second = (NOON.replace(day=18, hour=0) + timedelta(hours=hour) for hour in meetings)
    heard = []
    for hours in range(20, 40):
        now = NOON.replace(day=16, hour=0) + timedelta(hours=hours)
        calendar(home, *([event("Dentist", first, 90), event("Call", second)] if meetings[0] > 0 or hours >= 25 else []))
        heard += [now for look in home.monitors.tick_due(now_utc=now) for s in look["signals"] if s["created"]]
        an_hour_later(home)
    assert [f"{at:%a %H}" for at in heard] == [told]


def test_a_look_once_a_day_in_the_night_tells_of_overlaps_when_the_quiet_hours_are_over(home):
    home.monitors.add_monitor(kind="calendar", name="Calendar", config={"meeting_prep_minutes": 0}, interval_minutes=1440)
    calendar(home, *(event(f"{name}{day}", NOON + timedelta(days=day, hours=hours), 90) for day in range(4) for name, hours in (("Dentist", 5), ("Call", 6))))
    looks = []
    for minutes in range(0, 24 * 60 * 3, 30):
        now = NOON.replace(day=16, hour=23, minute=30) + timedelta(minutes=minutes)
        looks += [(f"{now:%d %H:%M}", sum(s["created"] for s in look["signals"])) for look in home.monitors.tick_due(now_utc=now)]
    assert looks == [("16 23:30", 0), ("17 08:00", 2), ("18 08:00", 1), ("19 08:00", 1)]  # each sees 36 hours


def test_an_overlap_that_repeats_every_day_wakes_her_once(home):
    """She hears of the later ones when she wakes anyway. On the fourth day the call becomes longer, and that is news."""
    home.monitors.add_monitor(kind="calendar", name="Calendar", config={"meeting_prep_minutes": 0})
    told = []
    for hours in range(24 * 6):
        block = event("Focus time", NOON - timedelta(days=9), 180, RRULE="FREQ=DAILY")
        call = event("Daily call", NOON - timedelta(days=9, hours=-1), 15 if hours < 72 else 30, RRULE="FREQ=DAILY", SEQUENCE=hours // 72)
        calendar(home, block, call)
        home.monitors.tick_due(now_utc=NOON + timedelta(hours=hours))
        told += [(hours, s["severity"]) for s in signals(home, "calendar_conflict") if not s["consumed_at"]]
        an_hour_later(home)
    assert told == [(0, "urgent"), (0, "urgent"), (20, "normal"), (44, "normal"), (68, "normal"),  # at eight in the morning, for the day after
                    (72, "urgent"), (72, "urgent"), (92, "normal"), (116, "normal"), (140, "normal")]


def test_an_overlap_of_every_day_wakes_her_once_also_if_she_looks_only_half_a_day_ahead(home):
    """The one of yesterday is over then, but she has heard of it."""
    home.monitors.add_monitor(kind="calendar", name="Calendar", config={"meeting_prep_minutes": 0, "hours_ahead": 12})
    calendar(home, event("Focus time", NOON - timedelta(days=9), 180, RRULE="FREQ=DAILY"),
             event("Daily call", NOON - timedelta(days=9, hours=-1), 15, RRULE="FREQ=DAILY"))
    for hours in range(24 * 4):
        home.monitors.tick_due(now_utc=NOON + timedelta(hours=hours))
        an_hour_later(home)
    assert [s["severity"] for s in signals(home, "calendar_conflict")] == ["urgent"] + ["normal"] * 4


@pytest.mark.parametrize("other", ["the same", "in another zone", "free in one of them"])
def test_a_meeting_in_two_calendars_counts_once(home, other):
    """A program has copied it. The copy has an ID of its own."""
    calendar(home, event("a", NOON, SUMMARY="Standup", **({"TRANSP": "TRANSPARENT"} if "free" in other else {})))
    copy = event("b", datetime(2026, 3, 17, 13), zone="Europe/Berlin", SUMMARY="Standup") if "zone" in other else event("b", NOON, SUMMARY="Standup")
    second = home.config.home / "b.ics"
    second.write_text("\n".join(["BEGIN:VCALENDAR", copy, event("c", NOON + timedelta(minutes=30), SUMMARY="Dentist"), "END:VCALENDAR"]))
    home.config.calendar_ics_paths.append(str(second))
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    home.monitors.tick_due(now_utc=NOON - timedelta(minutes=20))
    assert sorted(s["title"] for s in signals(home)) == ["Calendar conflict (30m overlap)", "Meeting preparation", "Meeting preparation"]
    calendar(home, event("a", NOON, SUMMARY="Two talks"), event("b", NOON, SUMMARY="Two talks"))  # in one calendar they are two
    assert len(home.connectors.format_calendar_summary(now_utc=NOON - timedelta(hours=1))["conflicts"]) == 1


@pytest.mark.parametrize("broken", [(10, 6, 3), (16, 15, 6)], ids=["later", "from the beginning"])
def test_a_meeting_in_two_calendars_is_told_once_although_one_of_them_fails_now_and_then(home, broken):
    office = calendar(home, event("a", NOON, SUMMARY="Planning"))
    private = home.config.home / "b.ics"
    private.write_text("\n".join(["BEGIN:VCALENDAR", event("b", NOON, SUMMARY="Planning"), event("c", NOON + timedelta(minutes=30), SUMMARY="Dentist"), "END:VCALENDAR"]))
    home.config.calendar_ics_paths.append(str(private))
    home.monitors.add_monitor(kind="calendar", name="Calendar", config={"meeting_prep_minutes": 180, "urgent_prep_minutes": 60})
    for quarters in range(16, 0, -1):
        hidden = office.rename(office.with_suffix(".away")) if quarters in broken else None
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=15 * quarters))
        if hidden:
            hidden.rename(office)
        with home.store.tx() as c:  # she reads all of it, and time goes by
            c.execute("INSERT OR IGNORE INTO episodes(id, being_id, trigger, status, started_at, model, system_prompt, messages) "
                      "VALUES (1, 'primary', 'schedule', 'done', '2026-01-01', '', '', '[]')")
            c.execute("UPDATE life_signals SET episode_id=1, consumed_at=COALESCE(consumed_at, created_at)")
            c.execute("UPDATE life_signals SET created_at=strftime('%Y-%m-%dT%H:%M:%S+00:00', created_at, '-15 minutes'), "
                      "consumed_at=strftime('%Y-%m-%dT%H:%M:%S+00:00', consumed_at, '-15 minutes')")
            c.execute("UPDATE monitors SET last_checked_at=NULL")
    told = sorted((s["category"], s["severity"], json.loads(s["detail"]).get("title", "")) for s in home.store.query("SELECT * FROM life_signals"))
    assert told == [("calendar_conflict", "urgent", ""), ("meeting_prep", "normal", "Dentist"), ("meeting_prep", "normal", "Planning"),
                    ("meeting_prep", "urgent", "Dentist"), ("meeting_prep", "urgent", "Planning")]


@pytest.mark.parametrize("away, room, told", [((25,), 4, ["4 link", "4"]), ((25,), 9, ["4 link", "4", "9 link"]), ((60, 25), 4, ["4", "4", "4 link"])],
                         ids=["with nothing new", "with another room", "with a link that she does not know"])
def test_a_calendar_that_is_back_wakes_her_again_only_with_something_new(home, away, room, told):
    """He is invited in Google and in Outlook, which stamps each export anew. Outlook could not be read for some minutes, and she was woken for one meeting twice."""
    heard = []
    monitor = home.monitors.add_monitor(kind="calendar", name="Calendar")
    for minutes in (60, 25, 20, 15):
        now, moved = NOON - timedelta(minutes=minutes), room == 9 and minutes < 25
        google = calendar(home, event("Talk", NOON, LOCATION="Room 4", LAST_MODIFIED="20260301T100000Z"), name="google.ics")
        outlook = calendar(home, event("Talk", NOON, LOCATION=f"Room {9 if moved else 4}", DESCRIPTION="https://meet.example/abc", SEQUENCE=int(moved), DTSTAMP=dates(now, 1)), name="outlook.ics")
        if minutes in away:
            outlook.unlink()
        home.config.calendar_ics_paths = [str(google), str(outlook)]
        home.monitors.run_monitor(monitor, now_utc=now)
        for row in home.store.query("SELECT summary FROM life_signals WHERE consumed_at IS NULL"):
            heard.append(re.search(r"Room (\d)", row["summary"])[1] + " link" * ("meet.example" in row["summary"]))
        with home.store.tx() as c:
            c.execute("UPDATE life_signals SET episode_id=1, consumed_at=created_at WHERE consumed_at IS NULL")
    assert heard == told


@pytest.mark.parametrize("read", [True, False])
@pytest.mark.parametrize("back", [20, 0], ids=["for some minutes", "for good"])
@pytest.mark.parametrize("first, second, woken", [("Planning", ("Planning", 0), 1), ("Planning, Planning", ("Planning", 0), 2), ("Planning", ("Review", 0), 2), ("Planning", ("Planning", 5), 2)],
                         ids=["a copy", "a copy of one of two", "another meeting", "another time"])
def test_a_meeting_of_a_calendar_that_is_away_wakes_her_once_if_the_other_one_has_it_too(home, first, second, woken, back, read):
    """Half an hour before the meeting the calendar from which she knew of it could not be read. She was woken for the meeting, and in the same minute for its copy."""
    private = calendar(home, event("b", NOON + timedelta(minutes=second[1]), SUMMARY=second[0]), name="b.ics")
    office = calendar(home, *(event(f"a{n}", NOON, SUMMARY=title, LOCATION=f"Room {n}") for n, title in enumerate(first.split(", "))))
    home.config.calendar_ics_paths.append(str(private))
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    text = office.read_text()
    for minutes in range(60, 5, -1):
        if read and minutes == 45:
            an_hour_later(home)
        office.write_text(text[:40] if back <= minutes < 33 else text)
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=minutes))
    assert [s["severity"] for s in signals(home, "meeting_prep") if not s["consumed_at"]].count("urgent") == woken


@pytest.mark.parametrize("order", [1, -1], ids=["the plain one first", "the plain one last"])
@pytest.mark.parametrize("mirror", ["different_id", "same_id", "same_id_free", "free_later_export"])
def test_of_two_copies_of_a_meeting_the_one_with_the_link_is_told(home, order, mirror):
    """A program had copied only its title and time into the first calendar. The reminder had no link, and she said that there is none."""
    soon, link = datetime.now(timezone.utc) + timedelta(minutes=20), "https://meet.example/abc-defg-hij"
    simple = {"TRANSP": "TRANSPARENT"} if mirror in ("same_id_free", "free_later_export") else {}
    work = {}
    if mirror == "free_later_export":
        simple["LAST_MODIFIED"] = work["LAST_MODIFIED"] = "20251031T000000Z"
        simple["DTSTAMP"] = "20251101T000001Z"
        work["DTSTAMP"] = "20251101T000000Z"
    uid = "b" if mirror == "different_id" else "a"
    copies = [calendar(home, event("a", soon, SUMMARY="Budget", **simple), name="private.ics"),
              calendar(home, event(uid, soon, SUMMARY="Budget", DESCRIPTION=f"Join: {link}", **work, **{"ATTENDEE;CN=Olena": "mailto:olena@example.org"}), name="work.ics")]
    home.config.calendar_ics_paths = list(map(str, copies[::order]))
    home.monitors.run_monitor(home.monitors.add_monitor(kind="calendar", name="Calendar"))
    reminder, = (row["summary"] for row in home.store.query("SELECT summary FROM life_signals"))
    for said in (reminder, tools_of(home)("connectors", action="meeting_prep")):
        assert link in said and "Attendees: Olena" in said


@pytest.mark.parametrize("change", [{}, {"SEQUENCE": 2}, {"LAST_MODIFIED": "20251102T000000Z"}, {"STATUS": "CANCELLED"}])
def test_an_actual_calendar_revision_can_clear_a_busy_slot(home, change):
    soon = datetime.now(timezone.utc) + timedelta(minutes=20)
    old = event("a", soon, DTSTAMP="20251101T000000Z", LOCATION="Hall")
    new = event("a", soon, DTSTAMP="20251101T000001Z", TRANSP="TRANSPARENT", **change)
    copies = [calendar(home, old, name="work.ics"), calendar(home, new, name="current.ics")]
    home.config.calendar_ics_paths = list(map(str, copies))
    home.monitors.run_monitor(home.monitors.add_monitor(kind="calendar", name="Calendar"))
    assert not signals(home, "meeting_prep")


@pytest.mark.parametrize("middle", [{"SUMMARY": "Old"}, {"STATUS": "CANCELLED"}])
@pytest.mark.parametrize("shared_edit", [True, False])
def test_export_priority_does_not_depend_on_the_order_of_three_calendars(middle, shared_edit):
    from itertools import permutations
    from anima.tools.connectors import _expand_components, _read_components

    fields = [{"SUMMARY": "Talk"}, middle, {"SUMMARY": "Talk", "TRANSP": "TRANSPARENT"}]
    if shared_edit:
        fields[0]["LAST_MODIFIED"] = fields[2]["LAST_MODIFIED"] = "20251101T000002Z"
    for order in permutations(range(3)):
        entries = []
        for n in order:
            text = event("a", NOON, DTSTAMP=f"20251101T00000{n}Z", **fields[n])
            entry, = _read_components(text, str(n), timezone.utc, [])
            entries.append(dict(entry, _source_id=str(n)))
        meeting, = _expand_components(entries, None, None, timezone.utc, [], [])
        assert meeting["title"] == "Talk" and meeting["transparent"] == (not shared_edit), order


@pytest.mark.parametrize("position", [0, 1, 2])
def test_three_mirrors_keep_the_newest_busy_details(home, position):
    soon = datetime.now(timezone.utc) + timedelta(minutes=20)
    copies = [calendar(home, event("a", soon, LOCATION=place, DTSTAMP=f"20251101T00000{n}Z", LAST_MODIFIED=f"20251101T00000{n}Z"), name=f"{place}.ics")
              for n, place in enumerate(["First", "Second"])]
    copies.insert(position, calendar(home, event("a", soon, TRANSP="TRANSPARENT", DTSTAMP="20251101T000002Z", LAST_MODIFIED="20251101T000001Z"), name="free.ics"))
    home.config.calendar_ics_paths = list(map(str, copies))
    assert "Second" in tools_of(home)("connectors", action="meeting_prep")


@pytest.mark.parametrize("edit", ["LOCATION", "DESCRIPTION", "ATTENDEE"])
@pytest.mark.parametrize("switch", [True, False])
def test_a_revision_of_a_meeting_corrects_details_after_two_calendars_supplied_them(home, edit, switch):
    def revision(sequence, changed):
        fields = {f"ATTENDEE;CN={changed}": "mailto:staff@example.com"} if edit == "ATTENDEE" else {edit: changed}
        return event("Talk", NOON, SEQUENCE=sequence, **fields)

    other = "DESCRIPTION" if edit == "LOCATION" else "LOCATION"
    extras = {} if switch else {other: "Bring a notebook"}
    a = calendar(home, revision(1, "Room A"), name="one.ics")
    b = calendar(home, event("Talk", NOON, SEQUENCE=1, **extras), name="two.ics")
    home.config.calendar_ics_paths = [str(a), str(b)]
    monitor = home.monitors.add_monitor(kind="calendar", name="Talks")
    now = NOON - timedelta(minutes=13)
    home.monitors.run_monitor(monitor, now_utc=now)
    first, = home.monitors.unconsumed_signals("primary")
    assert "Room A" in first["summary"] and ("Bring a notebook" in first["summary"]) == (not switch)
    with home.store.tx() as c:
        c.execute("INSERT INTO episodes(id, being_id, trigger, status, started_at, model, system_prompt, messages) "
                  "VALUES (1, 'primary', 'schedule', 'done', '2026-03-17', '', '', '[]')")
        c.execute("UPDATE life_signals SET episode_id=1, consumed_at=created_at")
    calendar(home, revision(2, "Room B"), name=b.name if switch else a.name)
    home.config.calendar_ics_paths = [str(a), str(b)]
    for minute in (1, 2):
        home.monitors.run_monitor(monitor, now_utc=now + timedelta(minutes=minute))
    correction, = home.monitors.unconsumed_signals("primary")
    assert "Room B" in correction["summary"] and "Room A" not in correction["summary"]


@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize("other_uid", ["a", "b"])
def test_equal_meeting_copies_can_supply_complementary_details(home, order, other_uid):
    soon = datetime.now(timezone.utc) + timedelta(minutes=20)
    link, description = "https://meet.example/xyz", "A longer agenda that does not contain the meeting link."
    copies = [calendar(home, event("a", soon, LOCATION=link), name="own.ics"),
              calendar(home, event(other_uid, soon, SUMMARY="a", DESCRIPTION=description), name="work.ics")]
    home.config.calendar_ics_paths = list(map(str, copies[::order]))
    said = tools_of(home)("connectors", action="meeting_prep")
    assert link in said and description in said


def test_two_copies_of_a_whole_program_are_still_a_program(home):
    soon = datetime.now(timezone.utc) + timedelta(minutes=20)
    copies = [calendar(home, *(event(str(n), soon, **fields) for n in range(12)), name=name) for name, fields in (
        ("rooms.ics", {"LOCATION": "Hall 2"}), ("classes.ics", {"DESCRIPTION": "Bring a towel"}))]
    home.config.calendar_ics_paths = list(map(str, copies))
    home.monitors.run_monitor(home.monitors.add_monitor(kind="calendar", name="Calendar"))
    notices = home.store.query("SELECT detail FROM life_signals WHERE category='meeting_prep'")
    assert len(notices) == 10 and all(json.loads(row["detail"]).get("program") for row in notices)


@pytest.mark.parametrize("number", [7, 12])  # seven are a program also without the one that he has picked
@pytest.mark.parametrize("order", [1, -1], ids=["his own first", "the program first"])
@pytest.mark.parametrize("same_uid", [False, True, "later export"])
def test_what_he_has_picked_from_a_program_is_his_own(home, order, number, same_uid):
    """The gym publishes all its classes, with a hall and a text. He had entered `Yoga` himself, and was reminded of ten others that day."""
    soon = datetime.now(timezone.utc) + timedelta(minutes=20)
    classes = [event(str(n), soon, SUMMARY=f"Class {n}", LOCATION="Hall 2", DESCRIPTION="Bring a towel") for n in range(number)]
    selected = str(number - 1) if same_uid else "mine"
    personal = event(selected, soon, SUMMARY=f"Class {number - 1}")
    if same_uid == "later export":
        classes[-1] = classes[-1].replace("END:VEVENT", "DTSTAMP:20251101T000001Z\nEND:VEVENT")
        personal = personal.replace("END:VEVENT", "DTSTAMP:20251101T000000Z\nEND:VEVENT")
    calendars = [calendar(home, personal, name="own.ics"), calendar(home, *classes, name="gym.ics")]
    home.config.calendar_ics_paths = list(map(str, calendars[::order]))
    home.monitors.run_monitor(home.monitors.add_monitor(kind="calendar", name="Calendar"))
    reminders = [json.loads(row["detail"]) for row in home.store.query("SELECT detail FROM life_signals WHERE category='meeting_prep'")]
    assert [one["title"] for one in reminders if not one.get("program")] == [f"Class {number - 1}"] and len(reminders) == min(11, number)
    assert {(one["location"], one["description"]) for one in reminders} == {("Hall 2", "Bring a towel")}


def test_a_reminder_of_what_he_has_picked_comes_once_although_the_program_is_away_for_a_moment(home):
    """For some minutes the hall was missing, so the talk counted as a changed one, and as changed again when it was back. She was woken three times."""
    classes = [event(str(n), NOON, SUMMARY=f"Class {n}", LOCATION="Hall 2", DESCRIPTION="Bring a towel") for n in range(8)]
    calendars = [calendar(home, event("mine", NOON, SUMMARY="Class 7"), name="own.ics"), calendar(home, *classes, name="gym.ics")]
    home.config.calendar_ics_paths, whole = list(map(str, calendars)), calendars[1].read_text()
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    for minutes in range(60, 0, -1):
        calendars[1].write_text(whole[:200] if 9 < minutes < 24 or minutes == 45 else whole)
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=minutes))
        with home.store.tx() as c:  # she has read it
            c.execute("INSERT OR IGNORE INTO episodes(id, being_id, trigger, status, started_at, model, system_prompt, messages) "
                      "VALUES (1, 'primary', 'schedule', 'done', '2026-01-01', '', '', '[]')")
            c.execute("UPDATE life_signals SET episode_id=1, consumed_at=COALESCE(consumed_at, created_at)")
    told = [row["severity"] for row in home.store.query("SELECT severity, detail FROM life_signals WHERE category='meeting_prep' ORDER BY id") if json.loads(row["detail"])["title"] == "Class 7"]
    assert told == ["normal", "urgent"]


@pytest.mark.parametrize("missing, problem", [("email_maildir_path", "No mailbox is set up yet."), ("email_triage_enabled", "switched off in the settings"), ("", "")])
def test_a_mail_monitor_that_sees_no_mail_says_so(home, missing, problem):
    folder = home.config.home / "mail"
    for part in ("cur", "new", "tmp"):
        (folder / part).mkdir(parents=True)
    for name, value in (("email_maildir_path", str(folder)), ("email_triage_enabled", True), *([(missing, "")] if missing else [])):
        home.config.mutate(lambda c: setattr(c, name, value or type(getattr(c, name))()))
    home.monitors.add_monitor(kind="email_triage", name="Bills")
    home.monitors.tick_due()
    said = home.monitors.list_monitors()[0]["problem"]
    assert problem in said if problem else not said


def test_the_last_day_of_a_holiday_is_shown(home):
    days = lambda uid, first, end: f"BEGIN:VEVENT\nUID:{uid}\nSUMMARY:{uid}\nDTSTART;VALUE=DATE:{first}\nDTEND;VALUE=DATE:{end}\nEND:VEVENT"  # noqa: E731
    calendar(home, days("Holiday", "20260316", "20260321"), days("Birthday", "20260317", "20260318"))
    home.config.user_timezone = "America/New_York"
    shown = home.connectors.format_calendar_summary(now_utc=NOON, hours_ahead=12)["untrusted_text"]
    assert "- 2026-03-16..2026-03-20 (all day): Holiday" in shown and "- 2026-03-17 (all day): Birthday" in shown


@pytest.mark.parametrize("cancelled, told_at", [(range(16, 21), [24, 15]), ([23], [24])])  # after an hour she does not need it again
def test_a_meeting_that_is_cancelled_and_takes_place_after_all_is_told_again(home, cancelled, told_at):
    home.monitors.add_monitor(kind="calendar", name="Calendar", config={"meeting_prep_minutes": 1440, "urgent_prep_minutes": 1440})
    told = []
    for hours in range(24, 3, -1):
        calendar(home, *([] if hours in cancelled else [event("Interview", NOON)]))
        told += [hours for look in home.monitors.tick_due(now_utc=NOON - timedelta(hours=hours)) for s in look["signals"] if s["created"]]
        an_hour_later(home)
    assert told == told_at


def test_the_program_of_a_conference_does_not_wake_her_for_every_pair(home):
    slots = [event(f"Track {n}: talk {slot}", NOON + timedelta(hours=slot), 50) for slot in range(8) for n in range(25)]
    evening = [event("Interview", NOON + timedelta(hours=9)), event("Dentist", NOON + timedelta(hours=9, minutes=30))]
    calendar(home, *slots, *evening)
    home.monitors.add_monitor(kind="calendar", name="Calendar", config={"meeting_prep_minutes": 0})
    for hours in range(20, 0, -1):
        home.monitors.tick_due(now_utc=NOON - timedelta(hours=hours))
        if hours == 20:
            told = home.store.query("SELECT title, summary FROM life_signals")
            assert len(told) == 10 and "Dentist" in told[0]["summary"] and "one of 2400" in told[1]["title"]  # what stands alone comes first
        an_hour_later(home)
    assert len(signals(home)) == 11  # the overlap in the evening, and ten of the program
    conflicts = home.connectors.format_calendar_summary(now_utc=NOON - timedelta(hours=1), hours_ahead=12)["conflicts"]
    assert len(conflicts) == 8 * 300 + 1  # she can ask for all of them


def test_a_pile_of_alerts_from_an_earlier_build_is_reduced(home):
    calendar(home, *(event(f"Track {n}", NOON) for n in range(25)))
    home.monitors.add_monitor(kind="calendar", name="Calendar", config={"meeting_prep_minutes": 0})
    with patch.object(home.monitors, "_next_conflicts", side_effect=lambda being_id, conflicts, program: conflicts):
        home.monitors.tick_due(now_utc=NOON - timedelta(hours=4))  # it made one for each pair
    assert len(signals(home)) == 300
    for hours in (3, 2):
        home.monitors.tick_due(now_utc=NOON - timedelta(hours=hours))
        assert len([s for s in signals(home) if not s["consumed_at"]]) == 10


def test_a_meeting_is_not_lost_among_many_that_begin_together(home):
    calendar(home, *(event(f"Track {n}", NOON) for n in range(25)), event("Dentist", NOON + timedelta(minutes=5)))
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    home.monitors.tick_due(now_utc=NOON - timedelta(minutes=15))
    told = home.store.query("SELECT summary FROM life_signals WHERE category='meeting_prep' AND severity='urgent'")
    assert len(told) == 10 and "Dentist" in told[0]["summary"]


@pytest.mark.parametrize("rooms, length", [(12, 15), (4, 30), (3, 20)])
def test_the_talks_of_a_conference_wake_her_for_a_few_and_his_own_meeting_is_among_them(home, rooms, length):
    """Twelve tracks, a talk each quarter of an hour. She was woken twelve times an hour, and of the doctor she never heard."""
    program, own = home.config.home / "program.ics", home.config.home / "own.ics"
    home.config.calendar_ics_paths = [str(program), str(own)]
    program.write_text("\n".join(["BEGIN:VCALENDAR", *(event(f"Talk {n}-{slot}", NOON + timedelta(minutes=length * slot + n % 3), length - 3)
                                                      for slot in range(6 * 60 // length) for n in range(rooms)), "END:VCALENDAR"]))
    own.write_text("\n".join(["BEGIN:VCALENDAR", event("Doctor", NOON + timedelta(hours=4, minutes=11)), "END:VCALENDAR"]))
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    for minutes in range(-60, 6 * 60, 5):
        home.monitors.tick_due(now_utc=NOON + timedelta(minutes=minutes))
    told = {(json.loads(row["detail"]) or {}).get("title") for row in home.store.query("SELECT detail FROM life_signals WHERE category='meeting_prep'")}
    assert len(told) == 11 and "Doctor" in told
    assert len(signals(home, "calendar_conflict")) == 10  # in the afternoon all that were left came at once


def test_what_is_left_of_a_conference_in_the_afternoon_is_not_told_at_once(home):
    """Five rooms with a talk each hour. As soon as thirty overlaps were left, all of them were told."""
    calendar(home, *(event(f"Talk {n}-{slot}", NOON + timedelta(hours=slot), 50) for slot in range(8) for n in range(5)))
    home.monitors.add_monitor(kind="calendar", name="Calendar", config={"meeting_prep_minutes": 0})
    for hours in range(-1, 8):
        home.monitors.tick_due(now_utc=NOON + timedelta(hours=hours))
    assert len(signals(home)) == 10


@pytest.mark.parametrize("shifts", [5, 9])
def test_two_meetings_of_his_that_collide_are_told_beside_the_shifts_of_his_colleagues(home, shifts):
    """He has the rota of his ward as a calendar. Its overlaps took all ten places of the day, and of his own two she never heard."""
    calendar(home, name="own.ics")
    calendar(home, *(event(f"Shift {n}", NOON - timedelta(hours=4), 8 * 60) for n in range(shifts)), name="rota.ics")
    home.config.calendar_ics_paths = [str(home.config.home / name) for name in ("own.ics", "rota.ics")]
    home.monitors.add_monitor(kind="calendar", name="Calendar", config={"meeting_prep_minutes": 0})
    for hours in range(23, 19, -1):
        home.monitors.tick_due(now_utc=NOON - timedelta(hours=hours))
    paths = home.config.calendar_ics_paths
    calendar(home, event("Interview", NOON), event("Board", NOON + timedelta(minutes=30)), name="own.ics")
    home.config.calendar_ics_paths = paths
    for minutes in (0, 15):  # each look tells at most ten
        home.monitors.tick_due(now_utc=NOON - timedelta(hours=19) + timedelta(minutes=minutes))
    assert any("Interview" in row["summary"] and "Board" in row["summary"] for row in home.store.query("SELECT summary FROM life_signals"))


def test_the_dentist_is_told_in_a_family_with_a_calendar_for_each(home):
    """Office, shift, school and so on of five people overlap each day. These ten were all that she heard of."""
    calendars = [calendar(home, event(f"Work {n}", NOON - timedelta(hours=4), 8 * 60), name=f"{n}.ics") for n in range(5)]
    home.monitors.add_monitor(kind="calendar", name="Calendar", config={"meeting_prep_minutes": 0})
    for hours in (23, 22, 21, 20):
        if hours == 21:
            calendar(home, event("Work 0", NOON - timedelta(hours=4), 8 * 60), event("Dentist", NOON), name="0.ics")
        home.config.calendar_ics_paths = [str(path) for path in calendars]
        home.monitors.tick_due(now_utc=NOON - timedelta(hours=hours))
    assert len([row for row in home.store.query("SELECT summary FROM life_signals") if "Dentist" in row["summary"]]) == 5


def test_an_overlap_is_found_behind_a_large_conference(home):
    talks = [event(f"Talk {slot}-{n}", NOON + timedelta(hours=slot), 50) for slot in range(8) for n in range(300)]
    calendar(home, event("Trip", NOON - timedelta(hours=1), 700), *talks, event("Dentist", NOON + timedelta(hours=9)))
    conflicts = home.connectors.format_calendar_summary(now_utc=NOON - timedelta(hours=2))["conflicts"]
    assert ["Trip", "Dentist"] in [[conflict[side]["title"] for side in ("event_a", "event_b")] for conflict in conflicts]


@pytest.mark.parametrize("entries", [
    [event(f"n{n}", NOON) for n in range(20_000)],
    ["\n".join(["BEGIN:VEVENT", f"UID:n{n}", "DTSTART;TZID=Europe/Kyiv:00010103T100000", "RRULE:FREQ=DAILY;COUNT=738000", "END:VEVENT"]) for n in range(60)],
    [event("n", NOON).replace("SUMMARY:n", "SUMMARY:n" + "\n n" * 1_000_000)],
    # what would be multiplied: a long parameter by many dates, and a long rule by many months
    [event("n", NOON).replace("END:", f"EXDATE;X={'x' * 50_000}:{','.join(['20260317T120000Z'] * 3000)}\nEND:")],
    [event(f"n{n}", NOON, RRULE="FREQ=MONTHLY;COUNT=99999999;BYDAY=" + ",".join(f"{week}{day}" for week in range(1, 70) for day in ("MO", "TU")))
     .replace("DTSTART:2026", "DTSTART:0001") for n in range(20)],
], ids=["overlaps", "counted", "folded", "parameter", "rule"])
def test_a_calendar_of_somebody_else_cannot_hold_up_the_home(home, entries):
    calendar(home, *entries)
    monitor, start = home.monitors.add_monitor(kind="calendar", name="Calendar"), time.monotonic()
    home.monitors.run_monitor(monitor, now_utc=NOON - timedelta(hours=1))
    assert time.monotonic() - start < 6 and len(signals(home)) <= 20


def dates(first, count, step=timedelta(minutes=1)):
    return ",".join(f"{first + n * step:%Y%m%dT%H%M%SZ}" for n in range(count))


SERIES = [event("n", NOON - timedelta(days=9), RRULE="FREQ=DAILY", SEQUENCE=n) for n in range(2000)]


@pytest.mark.parametrize("entries, said", [
    ([event("n", NOON, RRULE="FREQ=DAILY", EXDATE=dates(NOON - timedelta(days=90), 60_000))], "Too many single dates"),
    ([*SERIES, event("n", NOON - timedelta(days=9), RRULE="FREQ=DAILY", SEQUENCE=2000, EXDATE=dates(NOON - timedelta(days=9), 1000))], ""),
    ([*SERIES, *(event("n", NOON, **{"RECURRENCE_ID;RANGE=THISANDFUTURE": dates(NOON - timedelta(days=9, minutes=-n), 1)}) for n in range(400))], ""),
    ([event("n", NOON).replace("DTSTART:", f"DTSTART;{'x' * 2_000_000}:")], ""), (["BEGIN:VEVENT\nEND:VEVENT"] * 50_001, "50,000 entries"),
], ids=["excluded dates", "copies and excluded dates", "copies and changes", "a long line", "many entries"])
def test_nor_can_it_fill_the_memory_or_the_disk(home, entries, said):
    calendar(home, *entries)
    monitor = home.monitors.add_monitor(kind="calendar", name="Calendar")
    tracemalloc.start()
    try:
        for _ in range(2):  # the second look compares with the first one
            state = home.monitors.run_monitor(monitor, now_utc=NOON - timedelta(hours=1))["state"]
        most = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert most < 25_000_000 and said in " ".join(state["warnings"]) and bool(said) == bool(state["warnings"])
    assert home.store.query_one("SELECT SUM(length(value)) AS size FROM kv")["size"] < 2_000_000


@pytest.mark.parametrize("entries, seen", [(2, 802), (9, 802)])
def test_the_repetitions_of_all_entries_of_a_calendar_have_one_limit(home, monkeypatch, entries, seen):
    """A daily entry that lasts for 400 days is there 401 times at once. A short calendar of such entries took all of the memory."""
    monkeypatch.setattr(connectors, "MAX_FOUND", 1000, raising=False)
    calendar(home, *(event(f"n{n}", NOON - timedelta(days=900), 60 * 24 * 400, RRULE="FREQ=DAILY") for n in range(entries)))
    warnings = []
    assert len(home.connectors.fetch_calendar_events(now_utc=NOON, hours_ahead=1, warnings=warnings)) == seen
    assert ("Some dates may be missing" in " ".join(warnings)) == (entries > 2)


def test_a_title_without_end_is_not_saved_with_every_alert(home):
    long = "Talk about everything " * 50_000
    calendar(home, *(event(f"{long}{n}", NOON, SUMMARY=f"{long}{n}") for n in range(2)), *(event(f"Call {n}", NOON) for n in range(3)))
    home.monitors.run_monitor(home.monitors.add_monitor(kind="calendar", name="Calendar"), now_utc=NOON - timedelta(minutes=50))
    alerts = home.store.query("SELECT category, detail FROM life_signals")
    assert [alert["category"] for alert in alerts] == ["calendar_conflict"] * 10 + ["meeting_prep"] * 5  # the two long ones are still two
    assert max(len(alert["detail"]) for alert in alerts) < 10_000


def test_a_full_timetable_with_its_holidays_loses_nothing(home):
    first = NOON - timedelta(days=70)
    begins = [first + timedelta(minutes=n % 300) for n in range(3000)]
    lessons = [event(f"Lesson {n}", begin, 1, RRULE="FREQ=DAILY", EXDATE=dates(begin + timedelta(days=60), 9, timedelta(days=1))) for n, begin in enumerate(begins)]
    calendar(home, *lessons, event("Holiday", NOON, EXDATE=dates(NOON + timedelta(days=1), 700), RRULE="FREQ=DAILY"))
    warnings = []
    seen = home.connectors.fetch_calendar_events(now_utc=NOON - timedelta(hours=6), hours_ahead=24, warnings=warnings)
    assert len(seen) == 3001 and not warnings
    assert not home.connectors.fetch_calendar_events(now_utc=NOON - timedelta(days=5, hours=6), hours_ahead=24)


@pytest.mark.parametrize("zone, utc", [
    ("FLE Standard Time", 10), ("W. Europe Standard Time", 11), ("Pacific Standard Time (Mexico)", 20), ("UTC", 12), ("GMT Standard Time", 12),
    ("/mozilla.org/20050126_1/Europe/Kyiv", 10), ("/softwarestudio.org/Tzfile/America/Argentina/Buenos_Aires", 15), ("Europe/Kyiv", 10),
])
def test_the_meetings_of_outlook_and_thunderbird_are_seen(home, zone, utc):
    """Outlook and Exchange have names of their own for the time zones."""
    calendar(home, event("Dentist", datetime(2026, 1, 20, 12), zone=zone))
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    home.monitors.tick_due(now_utc=datetime(2026, 1, 20, utc, tzinfo=timezone.utc) - timedelta(minutes=10))
    assert [s["severity"] for s in signals(home, "meeting_prep")] == ["urgent"]


def test_a_zone_is_found_by_its_old_and_its_new_name(monkeypatch, tmp_path):
    """Debian has moved the old names to a package of their own, and Google still sends Europe/Kiev."""
    assert all(find_zone(name) and ZoneInfo(usual) for name, usual in _USUAL_NAMES.items())
    summer = datetime(2026, 7, 1, tzinfo=timezone.utc)
    roots = (*zoneinfo.TZPATH, *getattr(sys.modules.get("tzdata.zoneinfo"), "__path__", ()))  # a phone has only the package
    for here, asked in (("Europe/Kyiv", "Europe/Kiev"), ("Europe/Kiev", "Europe/Kyiv")):
        folder = tmp_path / here.replace("/", "_")
        (folder / "Europe").mkdir(parents=True)
        source = next(path for path in (Path(root) / name for root in roots for name in (here, asked)) if path.is_file())
        (folder / here).write_bytes(source.read_bytes())
        with monkeypatch.context() as patched:
            patched.setitem(sys.modules, "tzdata", None)
            zoneinfo.reset_tzpath([str(folder)])
            ZoneInfo.clear_cache()
            find_zone.cache_clear()
            try:
                assert find_zone(asked).utcoffset(summer) == timedelta(hours=3) and find_zone("Europe") is None
                assert Config(home=tmp_path, user_timezone=asked).get_timezone().utcoffset(summer) == timedelta(hours=3)
            finally:
                zoneinfo.reset_tzpath()
                ZoneInfo.clear_cache()
                find_zone.cache_clear()


@pytest.mark.parametrize("rule, dates", [
    ("FREQ=MONTHLY", "01-31 03-31 05-31"), ("FREQ=MONTHLY;BYMONTHDAY=-1", "01-31 02-28 03-31 04-30 05-31"), ("FREQ=MONTHLY;INTERVAL=2;COUNT=2", "01-31 03-31"),
    ("FREQ=MONTHLY;BYDAY=2TU,-1FR", "01-30 02-10 02-27 03-10 03-27 04-14 04-24 05-12 05-29"), ("FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1;UNTIL=20260401T000000Z", "01-30 02-27 03-31"),
    ("FREQ=MONTHLY;BYDAY=FR;BYMONTHDAY=13", "02-13 03-13"), ("FREQ=YEARLY", "01-31"), ("FREQ=YEARLY;BYMONTH=3,5;BYDAY=1SU", "03-01 05-03"),
])
def test_monthly_and_yearly_dates_come_back(home, rule, dates):
    calendar(home, event("Rent", datetime(2025, 1, 31, 9, tzinfo=timezone.utc) if "COUNT" not in rule else datetime(2026, 1, 31, 9, tzinfo=timezone.utc), RRULE=rule))
    events = home.connectors.fetch_calendar_events(now_utc=datetime(2026, 1, 15, tzinfo=timezone.utc), hours_ahead=24 * 140)
    assert [e["start"][5:10] for e in events] == dates.split()


@pytest.mark.parametrize("zone, start, rule, days", [
    ("Europe/Kyiv", ";TZID=Europe/Kyiv:20260302T100000", "FREQ=WEEKLY;UNTIL=20260316", "02 09 16"),
    ("America/Los_Angeles", ":20260303T020000Z", "FREQ=WEEKLY;UNTIL=20260316", "02 09 16"),  # at six in the evening
    ("Europe/Kyiv", ";VALUE=DATE:20260302", "FREQ=WEEKLY;UNTIL=20260316", "02 09 16"),
    ("America/New_York", ";TZID=America/New_York:20260302T100000", "FREQ=WEEKLY;UNTIL=99991231", "02 09 16 23"),
])
def test_a_series_that_ends_on_a_day_takes_place_on_it(home, zone, start, rule, days):
    """Some timetables name only the last day. On that Monday she knew of no lecture, and nothing told her that one may be missing."""
    home.config.user_timezone, warnings = zone, []
    calendar(home, "\n".join(["BEGIN:VEVENT", "UID:x", "SUMMARY:Lecture", f"DTSTART{start}", f"RRULE:{rule}", "END:VEVENT"]))
    events = home.connectors.fetch_calendar_events(now_utc=NOON - timedelta(days=16), hours_ahead=24 * 23, warnings=warnings)
    assert [f"{datetime.fromisoformat(e['start']).astimezone(ZoneInfo(zone)):%d}" for e in events] == days.split() and not warnings


def test_an_entry_in_an_unknown_time_zone_does_not_hide_the_others(home):
    odd = event("Old", NOON + timedelta(days=9), zone="Customized Time Zone")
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
    calendar(home, event("Interview", NOON, zone="Customized Time Zone"), event("Dentist", NOON + timedelta(days=2)))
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


@pytest.mark.parametrize("known, free", [("his address for letters", True), ("his link of Google", True), ("only the link of his wife", False), ("nothing", False),
                                         ("two addresses for letters, and he has accepted at the other one", False),
                                         ("two addresses for letters, and he has not answered at the other one", False)])
def test_a_meeting_that_he_has_declined_takes_none_of_his_time(home, site, network, known, free):
    """He had solved the overlap by declining one of the two. She was told of it all the same, and woken for the meeting."""
    def invited(name, start, ben, olena):
        return event(name, start, **{f"ATTENDEE;PARTSTAT={olena};CN=Olena": "mailto:Olena@Example.org", f"ATTENDEE;PARTSTAT={ben};CN=Ben": "mailto:Ben@Example.com"})

    entries = [invited("Budget", NOON, "ACCEPTED", "ACCEPTED"), invited("Demo", NOON + timedelta(minutes=30), "DECLINED", "ACCEPTED"),
               invited("Talk", NOON + timedelta(minutes=90), "ACCEPTED", "DECLINED")]
    if "two" in known:
        entries[1] = entries[1].replace("END:", f"ATTENDEE;PARTSTAT={'ACCEPTED' if 'accepted' in known else 'NEEDS-ACTION'}:mailto:office@example.org\nEND:")
    calendar(home, *entries)
    if "link" in known:
        whose = "olena%40example.org" if "wife" in known else "ben%40example.com"
        site.body = "\n".join(["BEGIN:VCALENDAR", *(entries if "his link" in known else []), "END:VCALENDAR"]).encode()
        home.config.calendar_ics_urls = [f"http://calendar.example:{site.port}/calendar/ical/{whose}/private-1/basic.ics"]
        home.config.calendar_ics_paths = home.config.calendar_ics_paths * ("wife" in known)
    home.config.email_allowed_senders = ["Ben <ben@example.com>; office@example.org"] * ("letters" in known)
    home.monitors.run_monitor(home.monitors.add_monitor(kind="calendar", name="Calendar", config={"meeting_prep_minutes": 180}), now_utc=NOON - timedelta(minutes=15))
    reminders = " ".join(row["summary"] for row in home.store.query("SELECT summary FROM life_signals WHERE category='meeting_prep'"))
    assert "Event: Budget" in reminders and "Event: Talk" in reminders and "Attendees: Olena (declined), Ben\n" in reminders
    assert ("Event: Demo" in reminders) == bool(signals(home, "calendar_conflict")) == (not free)
    shown = home.connectors.format_calendar_summary(now_utc=NOON)["untrusted_text"]
    assert f"13:30 UTC{' (declined)' * free}: Demo [with Olena, Ben (declined)" in shown and "14:30 UTC: Talk [with Olena (declined), Ben]" in shown


@pytest.mark.parametrize("case, comes", [("she has declined", True), ("declines during outage", True), ("she has declined this day of the series", True), ("she has declined, and his calendar names nobody", True),
                                         ("he has declined, and the other calendar is a mirror of his", False)])
def test_an_invitation_in_two_calendars_is_declined_only_if_both_say_so(home, site, network, case, comes):
    """His wife was invited as well, and has declined later than he had accepted. He got no reminder of his own appointment, and the overlap was not told."""
    def talk(ben, olena, day, start=NOON, **more):
        return event("Talk", start, LAST_MODIFIED=f"2026030{day}T080000Z", **{f"ATTENDEE;PARTSTAT={ben}": "mailto:ben@example.com",
                                                                            f"ATTENDEE;PARTSTAT={olena};CN=Olena": "mailto:olena@example.org"}, **more)

    his, hers = [talk("ACCEPTED", "DECLINED", 1)], [talk("ACCEPTED", "DECLINED", 2)]
    if "series" in case:
        weekly = {"start": NOON - timedelta(days=7), "RRULE": "FREQ=WEEKLY"}
        his, hers = [talk("ACCEPTED", "ACCEPTED", 1, **weekly)], [talk("ACCEPTED", "ACCEPTED", 1, **weekly), talk("ACCEPTED", "DECLINED", 2, RECURRENCE_ID=dates(NOON, 1))]
    elif "nobody" in case:
        his = [event("Talk", NOON, LAST_MODIFIED="20260301T080000Z")]
    elif "mirror" in case:
        his = hers = [talk("DECLINED", "ACCEPTED", 1)]
    first, second = "/calendar/ical/ben%40example.com/private-1/basic.ics", "/mirror.ics" if "mirror" in case else "/calendar/ical/olena%40example.org/private-2/basic.ics"
    entries, away = {first: his, second: [*hers, event("Dentist", NOON + timedelta(minutes=30))]}, set()
    site.body = property(lambda page: b"" if page.path in away else "\n".join(["BEGIN:VCALENDAR", *entries[page.path], "END:VCALENDAR"]).encode())
    home.config.calendar_ics_urls = [f"http://calendar.example:{site.port}{path}" for path in entries]
    home.monitors.add_monitor(kind="calendar", name="Calendar", config={"meeting_prep_minutes": 180, "urgent_prep_minutes": 60})
    told = []
    if case == "declines during outage":
        for path in (first, second):
            entries[path][0] = talk("ACCEPTED", "ACCEPTED", 1)
    for hours in (4, 3, 2, 1):
        if case == "declines during outage" and hours == 3:
            entries[second][0] = talk("ACCEPTED", "DECLINED", 2)
            away.add(first)
        away.update([first] if hours == 2 and comes else [])  # for a moment his calendar cannot be read, and that is no news
        home.monitors.tick_due(now_utc=NOON - timedelta(hours=hours))
        away.clear()
        told += [f"{hours} {row['severity']}" for row in home.store.query("SELECT severity FROM life_signals WHERE consumed_at IS NULL AND summary LIKE '%Talk%'")]
        an_hour_later(home)
    assert told == ["4 urgent", "3 normal", "1 urgent"] * comes  # the overlap, and two reminders
    assert ("(declined): Talk" in home.connectors.format_calendar_summary(now_utc=NOON)["untrusted_text"]) != comes


@pytest.mark.parametrize("first", ["ACCEPTED", "DECLINED"])
def test_a_rolled_back_source_does_not_rewrite_attendance(home, first):
    home.config.email_allowed_senders = ["ben@example.com"]

    def invitation(answer, version, name):
        return calendar(home, event("Talk", NOON, SEQUENCE=version,
                                    **{f"ATTENDEE;PARTSTAT={answer}": "mailto:ben@example.com"}), name=name)

    a = invitation(first, 2, "one.ics")
    b = invitation("DECLINED", 3, "two.ics")

    def check():
        home.config.calendar_ics_paths = [str(a), str(b)]
        meeting, = home.connectors.fetch_calendar_events(now_utc=NOON - timedelta(hours=1))
        assert meeting["declined"] == (first == "DECLINED")

    check()
    invitation("ACCEPTED" if first == "DECLINED" else "DECLINED", 1, "one.ics")
    check()
    a.unlink()
    check()


@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize("kind", ["exclusion", "detached"])
def test_a_date_only_exception_uses_the_current_series_time(home, order, kind):
    old = event("Talk", NOON + timedelta(hours=1), SEQUENCE=1, RRULE="FREQ=DAILY;COUNT=3")
    current = event("Talk", NOON, SEQUENCE=2, RRULE="FREQ=DAILY;COUNT=3",
                    **({"EXDATE": "20260318"} if kind == "exclusion" else {}))
    extra = [event("Talk", NOON + timedelta(days=1, hours=3), SEQUENCE=3,
                   RECURRENCE_ID="20260318")] if kind == "detached" else []
    calendar(home, *[old, current][::order], *extra)
    meetings = home.connectors.fetch_calendar_events(now_utc=NOON - timedelta(hours=1), hours_ahead=72)
    assert [m["start"][8:13] for m in meetings] == ["17T12"] + ["18T15"] * (kind == "detached") + ["19T12"]


@pytest.mark.parametrize("answer", ["ACCEPTED", "DECLINED"])
@pytest.mark.parametrize("newer", ["same", "other", "offline"])
def test_a_mirror_that_lists_other_guests_has_no_vote(home, answer, newer):
    home.config.email_allowed_senders = ["ben@example.com"]
    a = calendar(home, event("Talk", NOON, SEQUENCE=1, **{f"ATTENDEE;PARTSTAT={answer}": "mailto:ben@example.com"}), name="own.ics")
    b = calendar(home, event("Talk", NOON, SEQUENCE=1 if newer == "same" else 2,
                             **{"ATTENDEE;PARTSTAT=ACCEPTED": "mailto:ann@example.com"}), name="copy.ics")
    home.config.calendar_ics_paths = [str(a), str(b)]
    if newer == "offline":
        home.connectors.fetch_calendar_events(now_utc=NOON - timedelta(minutes=10))
        a.unlink()
    meeting, = home.connectors.fetch_calendar_events(now_utc=NOON - timedelta(minutes=10))
    assert meeting["declined"] == meeting["transparent"] == (answer == "DECLINED")


@pytest.mark.parametrize("old_busy", [False, True])
def test_an_old_free_calendar_entry_cannot_decline_a_meeting_for_its_owner(home, old_busy):
    home.config.email_allowed_senders = ["ben@example.com"]
    a = calendar(home, event("Talk", NOON, SEQUENCE=1, TRANSP="OPAQUE" if old_busy else "TRANSPARENT"), name="own.ics")
    guest = "ben" if old_busy else "ann"
    b = calendar(home, event("Talk", NOON, SEQUENCE=2, **{"ATTENDEE;PARTSTAT=DECLINED": f"mailto:{guest}@example.com"}), name="copy.ics")
    home.config.calendar_ics_paths = [str(a), str(b)]
    now = NOON - timedelta(minutes=10)
    home.connectors.fetch_calendar_events(now_utc=now)
    old = home.store.kv_get("calendar_revisions")
    old.pop("attendance_version", None)
    for votes in old["attendance"].values():
        for vote in votes.values():
            vote[-1] = bool(vote[-1])  # the old cache knew only busy/free
    home.store.kv_set("calendar_revisions", old)
    a.unlink()
    for _ in range(2):
        meeting, = home.connectors.fetch_calendar_events(now_utc=now)
        assert not meeting["transparent"] and not meeting["declined"]


def test_calendar_monitor_rechecks_before_the_meeting_when_the_owner_changes(home):
    home.config.email_allowed_senders = ["ann@example.com"]
    calendar(home, event("Talk", NOON, **{"ATTENDEE;PARTSTAT=ACCEPTED": "mailto:ben@example.com",
                                          "ATTENDEE;PARTSTAT=DECLINED": "mailto:ann@example.com"}))
    home.monitors.add_monitor(kind="calendar", name="Talks")
    assert home.monitors.tick_due(now_utc=NOON - timedelta(minutes=10))
    assert not home.monitors.unconsumed_signals("primary")
    home.config.email_allowed_senders = ["ben@example.com"]
    assert home.monitors.tick_due(now_utc=NOON - timedelta(minutes=9))
    meeting, = home.monitors.unconsumed_signals("primary")
    assert meeting["category"] == "meeting_prep" and meeting["severity"] == "urgent"
    home.config.email_allowed_senders = ["BEN@example.com"]
    assert not home.monitors.tick_due(now_utc=NOON - timedelta(minutes=8))


@pytest.mark.parametrize("change", ["different owner", "same owners", "during scan", "upgrade"])
def test_a_calendar_answer_survives_an_outage_only_for_the_same_owners(home, change, monkeypatch):
    from anima.tools import connectors

    home.config.email_allowed_senders = ["ben@example.com", "ann@example.com"]
    a = calendar(home, event("Talk", NOON, SEQUENCE=1, **{"ATTENDEE;PARTSTAT=ACCEPTED": "mailto:ben@example.com"}), name="one.ics")
    b = calendar(home, event("Talk", NOON, SEQUENCE=2, **{"ATTENDEE;PARTSTAT=DECLINED": "mailto:ann@example.com"}), name="two.ics")
    home.config.calendar_ics_paths = [str(a), str(b)]

    def read():
        return home.connectors.fetch_calendar_events(now_utc=NOON - timedelta(hours=1))

    assert not read()[0]["transparent"]
    a.unlink()
    if change == "upgrade":
        old = home.store.kv_get("calendar_revisions")
        old.pop("attendance_for", None)
        home.store.kv_set("calendar_revisions", old)
    if change == "during scan":
        parse = connectors._read_components

        def update(*args, **kwargs):
            home.config.email_allowed_senders = ["ann@example.com"]
            return parse(*args, **kwargs)

        monkeypatch.setattr(connectors, "_read_components", update)
        assert not read()
    elif change == "same owners":
        home.config.email_allowed_senders = ["ANN@example.com", "Ben@example.com"]
    else:
        home.config.email_allowed_senders = ["ann@example.com"]
    assert read()[0]["transparent"] == (change != "same owners")


@pytest.mark.parametrize("accepted", ["stale", "new", "other calendar"])
def test_a_mirror_does_not_restore_an_exception_its_own_master_excluded(home, accepted):
    home.config.email_allowed_senders = ["ben@example.com", "ann@example.com"]
    first = NOON - timedelta(days=1)
    series = {"RRULE": "FREQ=DAILY;COUNT=3"}
    slot = dates(NOON, 1)
    ben = event("Talk", first, SEQUENCE=2, EXDATE=slot, **series, **{"ATTENDEE;PARTSTAT=DECLINED": "mailto:ben@example.com"})
    ann = event("Talk", first, SEQUENCE=3, **series, **{"ATTENDEE;PARTSTAT=DECLINED": "mailto:ann@example.com"})
    old = event("Talk", NOON, SEQUENCE=4 if accepted == "new" else 1, RECURRENCE_ID=slot,
                **{"ATTENDEE;PARTSTAT=ACCEPTED": "mailto:ben@example.com"})
    a = calendar(home, ben, old, name="ben.ics")
    if accepted == "other calendar":
        ann += "\n" + old.replace("ben@", "ann@")
    b = calendar(home, ann, name="ann.ics")
    for sources in ([a, b], [b, a]):
        home.config.calendar_ics_paths = list(map(str, sources))
        meetings = home.connectors.fetch_calendar_events(now_utc=first - timedelta(hours=1), hours_ahead=72)
        assert [m["transparent"] for m in meetings] == [True, accepted == "stale", True]


@pytest.mark.parametrize("range_answer", ["ACCEPTED", "DECLINED"])
def test_a_range_answer_applies_until_the_next_change_in_that_calendar(home, range_answer):
    home.config.email_allowed_senders = ["ben@example.com", "ann@example.com"]
    before = "DECLINED" if range_answer == "ACCEPTED" else "ACCEPTED"

    def copies(person, sequence, replies):
        events = []
        for n, reply in enumerate(replies):
            date = NOON + timedelta(days=n * 2 - 1 if n else 0)
            fields = {"RECURRENCE_ID;RANGE=THISANDFUTURE": dates(date, 1)} if n else {"RRULE": "FREQ=DAILY;COUNT=5"}
            events.append(event("Talk", date, SEQUENCE=sequence, **fields,
                                **{f"ATTENDEE;PARTSTAT={reply}": f"mailto:{person}@example.com"}))
        return calendar(home, *events, name=person + ".ics")

    a = copies("ben", 1, [before, range_answer, before])
    b = copies("ann", 2, ["DECLINED"] * 3)
    home.config.calendar_ics_paths = [str(a), str(b)]
    for _ in range(2):
        meetings = home.connectors.fetch_calendar_events(now_utc=NOON - timedelta(hours=1), hours_ahead=120)
        assert [m["transparent"] for m in meetings] == [x == "DECLINED" for x in (before, range_answer, range_answer, before, before)]
        a.unlink(missing_ok=True)


@pytest.mark.parametrize("order", [1, -1])
def test_an_answer_for_one_day_does_not_hold_for_all_that_follow_it_in_the_other_calendar(home, order):
    """From the second day on he has declined it as Ben, but as Ann only on that day. She was reminded of none of the days after it."""
    home.config.email_allowed_senders = ["ben@example.com", "ann@example.com"]
    copies = []
    for person, scope, notes in (("ben", ";RANGE=THISANDFUTURE", {}), ("ann", "", {"DESCRIPTION": "Out of office"})):
        invited = [event("Talk", NOON, SEQUENCE=1, RRULE="FREQ=DAILY;COUNT=4", **{"ATTENDEE;PARTSTAT=ACCEPTED": f"mailto:{person}@example.com"}),
                   event("Talk", NOON + timedelta(days=1), SEQUENCE=1, **{f"RECURRENCE_ID{scope}": dates(NOON + timedelta(days=1), 1)}, **notes,
                         **{"ATTENDEE;PARTSTAT=DECLINED": f"mailto:{person}@example.com"})]
        copies.append(str(calendar(home, *invited, name=f"{person}.ics")))
    home.config.calendar_ics_paths = copies[::order]
    meetings = home.connectors.fetch_calendar_events(now_utc=NOON - timedelta(hours=1), hours_ahead=120)
    assert [m["transparent"] for m in meetings] == [False, True, False, False]


@pytest.mark.parametrize("exception", ["EXDATE", "declined", "accepted"])
def test_a_declined_series_can_be_busy_on_some_days_only(home, exception):
    home.config.email_allowed_senders = ["ben@example.com", "ann@example.com"]
    pattern = {"RRULE": "FREQ=DAILY;COUNT=3"}
    second = dates(NOON + timedelta(days=1), 1)
    part = "DECLINED" if exception == "accepted" else "ACCEPTED"
    first = [event("Talk", NOON, SEQUENCE=1, **pattern, **{f"ATTENDEE;PARTSTAT={part}": "mailto:ben@example.com"},
                   **({"EXDATE": second} if exception == "EXDATE" else {}))]
    if exception != "EXDATE":
        first.append(event("Talk", NOON + timedelta(days=1), RECURRENCE_ID=second, SEQUENCE=1,
                           **{f"ATTENDEE;PARTSTAT={exception.upper()}": "mailto:ben@example.com"}))
    a = calendar(home, *first, name="one.ics")
    b = calendar(home, event("Talk", NOON, SEQUENCE=2, **pattern, **{"ATTENDEE;PARTSTAT=DECLINED": "mailto:ann@example.com"}), name="two.ics")
    home.config.calendar_ics_paths = [str(a), str(b)]
    for outage in (False, True):
        meetings = home.connectors.fetch_calendar_events(now_utc=NOON - timedelta(hours=1), hours_ahead=72)
        # When a detached override itself is missing, its original time
        # cannot safely be assumed. EXDATE still has the master's time.
        expected = [True, False, True] if exception == "accepted" else [False, True, False]
        if outage and exception != "EXDATE":
            del expected[1]
        assert [m["transparent"] for m in meetings] == expected, outage
        a.unlink(missing_ok=True)


@pytest.mark.parametrize("excluded", [True, False])
def test_an_answer_for_the_series_does_not_count_on_an_excluded_day(home, excluded):
    home.config.email_allowed_senders = ["ben@example.com"]
    fields = {"EXDATE": dates(NOON, 1)} if excluded else {}
    series = event("Talk", NOON - timedelta(days=1), RRULE="FREQ=DAILY;COUNT=3", SEQUENCE=1,
                   **{"ATTENDEE;PARTSTAT=ACCEPTED": "mailto:ben@example.com"}, **fields)
    instance = event("Talk", NOON, RECURRENCE_ID=dates(NOON, 1), SEQUENCE=2,
                     **{"ATTENDEE;PARTSTAT=DECLINED": "mailto:ben@example.com"})
    a, b = calendar(home, series, name="one.ics"), calendar(home, instance, name="two.ics")
    home.config.calendar_ics_paths = [str(a), str(b)]
    for look in range(3):
        if look == 1:  # an old export has neither the edit nor its exclusion
            calendar(home, event("Talk", NOON - timedelta(days=1), RRULE="FREQ=DAILY;COUNT=3",
                                 **{"ATTENDEE;PARTSTAT=ACCEPTED": "mailto:ben@example.com"}), name="one.ics")
            home.config.calendar_ics_paths = [str(a), str(b)]
        if look == 2:
            a.unlink()
        meeting, = home.connectors.fetch_calendar_events(now_utc=NOON - timedelta(hours=1), hours_ahead=3)
        assert meeting["transparent"] == excluded


@pytest.mark.parametrize("skipped", ["Talk", "Other"])
@pytest.mark.parametrize("damage", ["unknown zone", "bad time"])
def test_a_partial_calendar_only_keeps_the_answers_it_could_not_read(home, skipped, damage):
    home.config.email_allowed_senders = ["ben@example.com"]
    a = calendar(home, event("Talk", NOON, SEQUENCE=1, **{"ATTENDEE;PARTSTAT=ACCEPTED": "mailto:ben@example.com"}), name="one.ics")
    b = calendar(home, event("Talk", NOON, SEQUENCE=2, **{"ATTENDEE;PARTSTAT=DECLINED": "mailto:ben@example.com"}), name="two.ics")

    def read():
        home.config.calendar_ics_paths = [str(a), str(b)]
        meeting, = home.connectors.fetch_calendar_events(now_utc=NOON - timedelta(hours=1))
        return meeting["transparent"]

    assert not read()
    broken = event(skipped, NOON, zone="Unknown/Zone") if damage == "unknown zone" else event(skipped, NOON).replace("DTSTART:", "DTSTART:bad")
    calendar(home, broken, name="one.ics")
    assert read() == (skipped != "Talk")
    a.unlink()
    assert read() == (skipped != "Talk")


@pytest.mark.parametrize("interruption", ["restart", "older scan", "out of order revisions", "damaged event"])
def test_attendance_survives_a_restart_and_a_superseded_scan(home, site, network, monkeypatch, interruption):
    from anima.tools import connectors

    def invitation(answer, edit):
        return event("Talk", NOON, LAST_MODIFIED=f"2026030{edit}T080000Z",
                     **{f"ATTENDEE;PARTSTAT={answer}": "mailto:ben@example.com"})

    def body(talk):
        return ("BEGIN:VCALENDAR\n" + talk + "\nEND:VCALENDAR").encode()

    urls = ["/one.ics", "/two.ics"]
    contents = {path: body(invitation("ACCEPTED", 1)) for path in urls}
    site.body = property(lambda page: contents[page.path])
    home.config.email_allowed_senders = ["ben@example.com"]
    home.config.calendar_ics_urls = [f"http://calendar.example:{site.port}{path}" for path in urls]
    manager = home.connectors

    def read(warnings):
        return manager.fetch_calendar_events(now_utc=NOON - timedelta(hours=1), warnings=warnings)

    if interruption == "damaged event":
        assert read([])
        contents[urls[0]] = body(invitation("ACCEPTED", 1).replace("DTSTART:", "DTSTART:broken"))
        contents[urls[1]] = body(invitation("DECLINED", 3))
        assert not read([])[0]["transparent"]
    elif interruption == "restart":
        assert read([])
        manager = type(manager)(home.config, store=home.store)
    elif interruption == "out of order revisions":
        contents[urls[0]] = body(invitation("ACCEPTED", 2) + "\n" + invitation("DECLINED", 1))
        assert read([])
    else:
        contents[urls[0]] = body(invitation("DECLINED", 1))
        parse = connectors._read_components

        def overlap(*args, **kwargs):
            result = parse(*args, **kwargs)
            monkeypatch.setattr(connectors, "_read_components", parse)
            contents[urls[0]] = body(invitation("ACCEPTED", 1))
            assert read([])
            return result

        monkeypatch.setattr(connectors, "_read_components", overlap)
        warnings = []
        assert not read(warnings) and any("superseded" in text for text in warnings)
    contents[urls[0]] = b""
    contents[urls[1]] = body(invitation("DECLINED", 3))
    remaining = read([])
    assert len(remaining) == 1 and not remaining[0]["transparent"]


@pytest.mark.parametrize("field, minutes", [("DESCRIPTION", 20), ("DESCRIPTION", 600), ("LOCATION", 20)])
def test_the_long_link_of_a_meeting_is_whole_or_not_there(home, field, minutes):
    """The reminder ended with https://meet.google.c, which looks like a link and is none, and no tool had the rest."""
    link = "https://teams.example/l/meetup-join/" + "19%3ameeting_" * 20
    text = link if field == "LOCATION" else "Please read the numbers before we meet.\\n" * 14 + link
    calendar(home, event("Review", datetime.now(timezone.utc) + timedelta(minutes=minutes), **{field: text}))
    home.monitors.run_monitor(home.monitors.add_monitor(kind="calendar", name="Calendar", config={"meeting_prep_minutes": 900}))
    reminder = home.store.query_one("SELECT summary FROM life_signals")["summary"]
    assert "teams" not in reminder and " …\n(" in reminder and reminder.endswith("</untrusted_external_content>")
    ask, = re.findall(r"connectors\((.*?)\)", reminder)  # she does what it says
    assert link in tools_of(home)("connectors", **{key: int(value) if value.isdigit() else value.strip("'") for key, value in (part.split("=") for part in ask.split(", "))})


@pytest.mark.parametrize("guests, end", [(4, "Guest 4"), (12, "Guest 11, Guest 12"), (20, "Guest 12, and 8 more")])
def test_it_is_said_how_many_guests_are_not_named(home, guests, end):
    """Of twenty she named twelve, or the first four, as if nobody else would come."""
    calendar(home, event("All hands", NOON, **{f"ATTENDEE;CN=Guest {n}": f"mailto:guest{n}@example.org" for n in range(1, guests + 1)}))
    home.monitors.run_monitor(home.monitors.add_monitor(kind="calendar", name="Calendar"), now_utc=NOON - timedelta(minutes=15))
    assert f"{end}\n</" in home.store.query_one("SELECT summary FROM life_signals")["summary"]
    assert f"Guest 4{' and others' * (guests > 4)}]" in home.connectors.format_calendar_summary(now_utc=NOON)["untrusted_text"]


def test_a_reminder_that_she_has_read_is_not_told_again_after_the_update(home):
    """Earlier builds have known less of a meeting: 600 characters of its notes, 200 of its place, twelve guests, and no answers."""
    notes, place = " ".join(["Agenda"] * 200), " ".join(["Hall"] * 60)
    calendar(home, event("Review", NOON, DESCRIPTION=notes, LOCATION=place, **{f"ATTENDEE;PARTSTAT=DECLINED;CN=Guest {n}": "mailto:x@example.org" for n in range(20)}))
    told = {"uid": "Review", "start": f"{NOON:%Y-%m-%dT%H:%M:%S}+00:00", "title": "Review", "end": f"{NOON:%Y-%m-%d}T13:00:00+00:00", "location": place[:200],
            "attendees": [f"Guest {n}" for n in range(12)], "description": notes[:600]}
    key = "cal_prep:v2-" + hashlib.sha256(json.dumps(["urgent", *told.values()]).encode()).hexdigest()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with home.store.tx() as c:
        c.execute("INSERT INTO life_signals(being_id, category, severity, title, summary, detail, dedup_key, created_at, consumed_at, episode_id) "
                  "VALUES ('primary', 'meeting_prep', 'urgent', 'Meeting', 'x', ?, ?, ?, ?, 1)", (json.dumps(told), key, now, now))
    look = home.monitors.run_monitor(home.monitors.add_monitor(kind="calendar", name="Calendar"), now_utc=NOON - timedelta(minutes=15))
    assert [s["created"] for s in look["signals"]] == [False] and len(signals(home)) == 1


def test_a_calendar_link_of_icloud_is_read(home):
    link = "webcal://p47-caldav.icloud.com/published/2/MTk"
    asked = home.approvals.create(being_id="primary", action_type="add_connector", summary="My calendar", payload={"kind": "calendar_ics_url", "value": link})
    with patch.object(connectors, "_is_public_url", return_value=(False, "")) as looked_up:
        home.approvals.decide(asked["id"], approve=True)
        home.connectors.fetch_calendar_events()
    assert home.config.calendar_ics_urls == [link] and looked_up.call_args[0][0] == "https://p47-caldav.icloud.com/published/2/MTk"


@pytest.mark.parametrize("kept", [0, 5, 20, 180], ids=lambda minutes: f"a cache of {minutes} minutes")
def test_a_calendar_that_numbers_its_entries_anew_at_each_export_tells_an_overlap_once(home, kept):
    """As a script does that builds it with a library. She was woken every half an hour, or never heard of the meeting."""
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    told = []
    for minutes in range(0, 24 * 60, 5):
        if not minutes % (kept or 5):
            calendar(home, *(event(name, NOON + timedelta(minutes=late), SUMMARY=name).replace(f"UID:{name}", f"UID:{name}{minutes}") for name, late in (("Interview", 0), ("Dentist", 30))))
        told += [(24 - minutes / 60, s["category"]) for look in home.monitors.tick_due(now_utc=NOON - timedelta(hours=24, minutes=-minutes))
                 for s in home.store.query("SELECT category FROM life_signals WHERE consumed_at IS NULL")]
        an_hour_later(home)
    assert [category for _, category in told].count("calendar_conflict") <= 2 and min(at for at, category in told if category == "meeting_prep") <= 1


def test_a_calendar_that_numbers_only_some_entries_anew_tells_an_overlap_once(home):
    """Two calendars in one link: one of them gives new IDs at each export. She was woken every quarter of an hour for the same overlap."""
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    for minutes in range(0, 24 * 60, 15):
        calendar(home, event("steady", NOON + timedelta(days=3)), *(event(f"{name}{minutes}", NOON + timedelta(minutes=late), SUMMARY=name) for name, late in (("Interview", 0), ("Dentist", 30))))
        home.monitors.tick_due(now_utc=NOON - timedelta(hours=24, minutes=-minutes))
        an_hour_later(home)
    assert len(signals(home, "calendar_conflict")) == 1


def test_two_that_begin_together_are_told_in_a_full_calendar_too(home):
    """`Tell me of my appointments a day before.` Ten later ones stood before them until they had begun."""
    home.monitors.add_monitor(kind="calendar", name="Calendar", config={"meeting_prep_minutes": 1440})
    calendar(home, *(event(f"Patient {n}", NOON + timedelta(minutes=40 * max(0, n - 1)), 30) for n in range(13)))
    for minutes in range(12 * 60, -8 * 60, -15):
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=minutes))
        an_hour_later(home)
    told = [row["summary"] for row in home.store.query("SELECT summary FROM life_signals WHERE category='meeting_prep'")]
    assert all(any(f"Patient {n}\n" in f"{one}\n" or f"Patient {n} " in one for one in told) for n in range(13)), told


def test_lessons_that_collide_each_week_wake_her_once_also_without_a_rule(home):
    """The timetable of the university writes each date as an entry of its own."""
    home.monitors.add_monitor(kind="calendar", name="Calendar", config={"meeting_prep_minutes": 0})
    calendar(home, *(event(f"{name}-{week}", NOON + timedelta(weeks=week, minutes=late), 90, SUMMARY=name) for week in range(4) for name, late in (("Statistics", 0), ("Civil law", 45))))
    for day in range(-1, 22):
        home.monitors.tick_due(now_utc=NOON + timedelta(days=day))
        an_hour_later(home)
    assert [s["severity"] for s in signals(home, "calendar_conflict")] == ["urgent", "normal", "normal", "normal"]


@pytest.mark.parametrize("begins, lasts, zone, told", [
    (NOON.replace(hour=0), 7 * 24 * 60, "", 0), (NOON.replace(hour=0), 24 * 60, "", 0), (NOON.replace(hour=0), 24 * 60 - 1, "", 0), (NOON.replace(hour=5), 7 * 24 * 60, "", 0), (NOON.replace(hour=0), 24 * 60, "Europe/Kyiv", 0),
    (NOON.replace(hour=1), 23 * 60, "", 1),
])
def test_a_holiday_that_is_written_with_times_overlaps_with_nothing(home, begins, lasts, zone, told):
    """`Out of office` in Google always has times. She was woken for each dinner of his holiday, and at 23:35 of the night before."""
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    calendar(home, event("Out of office", begins.replace(tzinfo=None) if zone else begins, lasts, zone=zone), event("Dentist", NOON))
    home.monitors.tick_due(now_utc=NOON - timedelta(hours=24))
    assert len(signals(home, "calendar_conflict")) == told
    home.monitors.tick_due(now_utc=begins - timedelta(minutes=20))
    assert any("Out of office" in row["summary"] for row in home.store.query("SELECT summary FROM life_signals WHERE category='meeting_prep'")) == (begins.hour > 0)


def test_entries_that_differ_only_in_their_notes_stay_apart_too(home):
    """Two lessons at noon. From the second export on one of them was gone."""
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    for look in range(3):
        calendar(home, *(event(f"{name}{look}", NOON, SUMMARY="Lesson", DESCRIPTION=f"Pupil: {name}") for name in ("Anna", "Ben")))
        shown = home.connectors.fetch_calendar_events(now_utc=NOON - timedelta(minutes=30))
        assert sorted(e["description"] for e in shown) == ["Pupil: Anna", "Pupil: Ben"]
    home.monitors.tick_due(now_utc=NOON - timedelta(minutes=30))
    assert len(signals(home, "meeting_prep")) == 2


def test_entries_that_are_alike_stay_apart_in_calendars_with_new_ids(home):
    """Two timetables of one school, two courts in one feed, and a stranger who cancels his own dentist."""
    anna, ben, stranger = (home.config.home / f"{name}.ics" for name in ("anna", "ben", "stranger"))
    home.config.calendar_ics_paths = list(map(str, (anna, ben, stranger)))
    numbers = itertools.count()

    def new(title, place, **more):
        return event(f"id-{next(numbers)}", NOON, SUMMARY=title, LOCATION=place, **more)

    for _ in range(3):
        for path, entries in ((anna, [new("Sport", "Hall 1"), new("Maths", "Room 1")]), (ben, [new("Sport", "Hall 2"), new("Exam", "Room 1"), new("Exam", "Room 2"), new("Dentist", "Main street")]),
                              (stranger, [new("Dentist", "Main street", SEQUENCE=9, STATUS="CANCELLED"), new("Match", "Arena")])):
            path.write_text("\n".join(["BEGIN:VCALENDAR", *entries, "END:VCALENDAR"]))
        shown = sorted((e["title"], e["location"]) for e in home.connectors.fetch_calendar_events(now_utc=NOON))
        assert shown == [("Dentist", "Main street"), ("Exam", "Room 1"), ("Exam", "Room 2"), ("Match", "Arena"), ("Maths", "Room 1"), ("Sport", "Hall 1"), ("Sport", "Hall 2")]


@pytest.mark.parametrize("kinds", [("DTSTAMP",), ("LAST-MODIFIED", "DTSTAMP")])
def test_an_older_copy_of_the_same_calendar_hides_nothing(home, kinds):
    """The link leads to two servers, and one answers with the export of an hour ago."""
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    for minutes in range(0, 120, 5):
        exported = NOON - timedelta(hours=3 if minutes % 10 else 2)
        calendar(home, event("Interview", NOON, SEQUENCE=0, **{kind: f"{exported:%Y%m%dT%H%M%SZ}" for kind in kinds}))
        home.monitors.tick_due(now_utc=NOON - timedelta(hours=2, minutes=-minutes))
        state = home.monitors.list_monitors()[0]["last_state"]
        assert state["events_seen"] == 1 and not state["warnings"]
    moved = event("Interview", NOON + timedelta(hours=5), SEQUENCE=0, DTSTAMP=f"{NOON - timedelta(hours=4):%Y%m%dT%H%M%SZ}")
    calendar(home, moved)  # but what says something else is an old version
    assert not home.connectors.fetch_calendar_events(now_utc=NOON)


GOOGLE = {"DTSTAMP": "20260301T000000Z", "LAST_MODIFIED": "20260101T000000Z", "SEQUENCE": 0, "STATUS": "CONFIRMED", "RRULE": "FREQ=WEEKLY;BYDAY=FR,MO,TH,TU,WE"}


@pytest.mark.parametrize("fails, title", [(False, "call"), (True, "call"), (False, "[EXTERNAL] call")])
def test_a_meeting_in_two_calendars_that_write_it_in_their_own_ways_stays_in_the_one_that_is_left(home, fails, title):
    """Outlook gives the time of its export, so its copy was always the newest, and that of Google counted as outdated."""
    google, outlook = (home.config.home / name for name in ("google.ics", "outlook.ics"))
    home.config.calendar_ics_paths = [str(google), str(outlook)]
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    google.write_text("\n".join(["BEGIN:VCALENDAR", event("call", NOON - timedelta(days=8), **GOOGLE), "END:VCALENDAR"]))
    said = []
    for minutes in range(120, 0, -5):
        now = NOON - timedelta(minutes=minutes)
        rule = "FREQ=WEEKLY;INTERVAL=1;BYDAY=MO,TU,WE,TH,FR;WKST=SU"
        copy = event("call", NOON - timedelta(days=8), DTSTAMP=f"{now:%Y%m%dT%H%M%SZ}", SEQUENCE=0, RRULE=rule, SUMMARY=title)
        outlook.write_text("\n".join(["BEGIN:VCALENDAR", *([copy] if minutes > 90 else []), "END:VCALENDAR"]))  # there he deletes it
        if fails and minutes <= 90:
            outlook.unlink()
        said.append(home.connectors.format_calendar_summary(now_utc=now)["untrusted_text"])
        home.monitors.tick_due(now_utc=now)
    assert all("Older calendar revisions" not in text and re.search(r"12:00\.\.13:00 UTC: (\[EXTERNAL\] )?call", text) for text in said)
    assert [s["severity"] for s in signals(home, "meeting_prep") if not s["consumed_at"]] == ["urgent"]


@pytest.mark.parametrize("in_outlook", [{"SUMMARY": "[EXTERNAL] Interview"}, {"TRANSP": "TRANSPARENT"}, {}], ids=["title", "free", "the same"])
def test_a_copy_that_says_something_else_is_no_news_while_the_other_calendar_is_away(home, in_outlook):
    """Every failed request to Outlook, where the meeting had another title, woke her for overlaps that she knew."""
    outlook, google = (home.config.home / name for name in ("outlook.ics", "google.ics"))
    home.config.calendar_ics_paths = [str(outlook), str(google)]
    home.monitors.add_monitor(kind="calendar", name="Calendar", config={"meeting_prep_minutes": 0})
    dentist = event("Dentist", NOON + timedelta(minutes=30))
    google.write_text("\n".join(["BEGIN:VCALENDAR", event("invite", NOON, SUMMARY="Interview", SEQUENCE=0, DTSTAMP="20260101T000000Z"), dentist, "END:VCALENDAR"]))
    told = []
    for hours in range(24, 3, -1):
        now = NOON - timedelta(hours=hours)
        copy = event("invite", NOON, **{"SUMMARY": "Interview", "SEQUENCE": 0, "DTSTAMP": f"{now:%Y%m%dT%H%M%SZ}", **in_outlook})
        outlook.write_text("\n".join(["BEGIN:VCALENDAR", copy, "END:VCALENDAR"]) if hours % 5 else "")
        told += [hours for look in home.monitors.tick_due(now_utc=now) for s in look["signals"] if s["created"]]
        an_hour_later(home)
    assert told == ([] if "TRANSP" in in_outlook else [24])


def test_a_stamp_that_an_earlier_build_has_saved_for_the_wrong_calendar_does_no_harm(home):
    """After one failed request it took the stamp of one calendar for that of the other, which has counted as outdated since. A day that he moves back stayed moved."""
    copies = {name: home.config.home / f"{name}.ics" for name in ("private", "work")}
    home.config.calendar_ics_paths = list(map(str, copies.values()))
    for look, moved in enumerate((True, True, False)):
        other = event("call", NOON + timedelta(days=1, hours=3), RECURRENCE_ID=dates(NOON + timedelta(days=1), 1), LAST_MODIFIED="20260103T000000Z")
        for day, path in enumerate(copies.values(), 1):
            series = event("call", NOON, RRULE="FREQ=DAILY", LAST_MODIFIED=f"2026010{day}T000000Z")
            path.write_text("\n".join(["BEGIN:VCALENDAR", series, *[other] * moved, "END:VCALENDAR"]))
        if look == 1:
            state = home.store.kv_get("calendar_revisions")
            (uid, stamps), = state.pop("floors").items()
            state["masters"] = {uid: dict.fromkeys(stamps, max(stamps.values()))}
            home.store.kv_set("calendar_revisions", state)
        shown = home.connectors.format_calendar_summary(now_utc=NOON - timedelta(hours=1), hours_ahead=48)["untrusted_text"]
        assert "Partial" not in shown and f"2026-03-18 {15 if moved else 12}:00" in shown, look


def test_an_older_export_that_says_the_same_is_complete(home):
    """The link leads to two servers. With a day that does not take place every second look said that events may be missing."""
    for minutes in range(0, 60, 5):
        exported = NOON - timedelta(hours=3 if minutes % 10 else 2)
        calendar(home, event("call", NOON - timedelta(days=3), RRULE="FREQ=DAILY", EXDATE=dates(NOON + timedelta(days=1), 1), DTSTAMP=f"{exported:%Y%m%dT%H%M%SZ}"))
        shown = home.connectors.format_calendar_summary(now_utc=NOON - timedelta(hours=2, minutes=-minutes), hours_ahead=72)["untrusted_text"]
        assert shown.count("call") == 2 and "Partial" not in shown


def test_after_one_failed_request_all_is_as_before(home):
    """Invited on two accounts, with a day that does not take place. Every briefing said from then on that events may be missing."""
    copies = [home.config.home / name for name in ("private.ics", "work.ics")]
    home.config.calendar_ics_paths = list(map(str, copies))
    texts = ["\n".join(["BEGIN:VCALENDAR", event("call", NOON, RRULE="FREQ=DAILY", LAST_MODIFIED=stamp), event(
        "call", NOON + timedelta(days=2), RECURRENCE_ID=dates(NOON + timedelta(days=2), 1), STATUS="CANCELLED", LAST_MODIFIED=stamp), "END:VCALENDAR"])
        for stamp in ("20260101T000000Z", "20260102T000000Z")]
    for look, failing in enumerate((None, copies[1], None, None)):
        for copy, text in zip(copies, texts):
            copy.write_text("" if copy == failing else text)
        shown = home.connectors.format_calendar_summary(now_utc=NOON - timedelta(hours=1), hours_ahead=96)
        assert shown["untrusted_text"].count("call") == 3 and ("Partial calendar" in shown["untrusted_text"]) == (failing is not None), look


def test_an_older_copy_of_a_feed_is_no_proof_that_a_change_was_taken_back(home):
    """The call of today was cancelled, and a cache still gives the export of an hour ago."""
    series = event("call", NOON - timedelta(days=9), RRULE="FREQ=DAILY", DTSTAMP="20260317T090000Z")
    cancelled = event("call", NOON, RECURRENCE_ID=dates(NOON, 1), STATUS="CANCELLED", DTSTAMP="20260317T100000Z")
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    for minutes in range(60, 0, -5):
        calendar(home, *([series] if minutes % 10 else [series.replace("T090000Z", "T100000Z"), cancelled]))
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=minutes))
    assert not [s for s in signals(home, "meeting_prep") if not s["consumed_at"]]


@pytest.mark.parametrize("exception", ["EXDATE;VALUE=DATE:20260318", "EXDATE;TZID={zone}:20260318T000000", "EXDATE;TZID={zone}:20260318T100000",
                                       "RECURRENCE-ID;VALUE=DATE:20260318", "RECURRENCE-ID;TZID={zone}:20260318T000000", "RECURRENCE-ID;TZID={zone}:20260318T100000"])
@pytest.mark.parametrize("zone", ["Europe/Kyiv", "America/New_York"])
def test_an_exception_that_names_only_the_day_is_one(home, zone, exception):
    """So do Exchange and KOrganizer. Then the meeting that had been moved stood in the day twice."""
    home.config.user_timezone = "Europe/Kyiv"
    series = ["BEGIN:VEVENT", "UID:team", "SUMMARY:Team", f"DTSTART;TZID={zone}:20260316T100000", "DURATION:PT30M", "RRULE:FREQ=DAILY;COUNT=5"]
    exception = exception.format(zone=zone)
    lines = [*series, exception, "END:VEVENT"] if "EXDATE" in exception else [
        *series, "END:VEVENT", "BEGIN:VEVENT", "UID:team", "SUMMARY:Team", exception, f"DTSTART;TZID={zone}:20260318T150000", "DURATION:PT30M", "END:VEVENT"]
    calendar(home, *lines)
    starts = [datetime.fromisoformat(e["start"]).astimezone(ZoneInfo(zone)) for e in home.connectors.fetch_calendar_events(now_utc=NOON - timedelta(days=2), hours_ahead=24 * 9)]
    assert [f"{at:%d %H}" for at in starts] == ["16 10", "17 10", *(["18 15"] if "RECURRENCE" in exception else []), "19 10", "20 10"]


@pytest.mark.parametrize("exception", ["EXDATE", "RECURRENCE-ID"])
@pytest.mark.parametrize("month, day, hour, zone", [
    (3, 28, 12, "Europe/Madrid"), (10, 24, 12, "Europe/Kyiv"),
    (3, 28, 23, "Europe/Madrid"), (3, 7, 2, "America/New_York"),
])
def test_local_day_exceptions_follow_the_utc_series_through_a_clock_change(home, exception, month, day, hour, zone):
    home.config.user_timezone = zone
    first = datetime(2026, month, day, hour, tzinfo=timezone.utc)
    last = first + timedelta(days=2)
    stamp = last.astimezone(ZoneInfo(zone)).strftime("%Y%m%d")
    rule = {"RRULE": "FREQ=DAILY;COUNT=3"}
    extra = []
    if exception == "EXDATE":
        rule["EXDATE;VALUE=DATE"] = stamp
    else:
        extra = [event("Team", last, STATUS="CANCELLED", **{"RECURRENCE-ID;VALUE=DATE": stamp})]
    calendar(home, event("Team", first, **rule), *extra)
    meetings = home.connectors.fetch_calendar_events(now_utc=first - timedelta(hours=1), hours_ahead=96)
    assert [row["start"] for row in meetings] == [first.isoformat(), (first + timedelta(days=1)).isoformat()]


@pytest.mark.parametrize("exception", ["EXDATE", "RECURRENCE-ID"])
@pytest.mark.parametrize("day", [17, 18])
@pytest.mark.parametrize("series", ["weekly", "extra"])
def test_a_long_local_day_uses_the_occurrence_that_actually_exists(home, exception, day, series):
    # The 24th and 25th at 22:30 UTC are both on the 25th in Madrid.
    home.config.user_timezone = "Europe/Madrid"
    first = datetime(2026, 10, day, 22, 30, tzinfo=timezone.utc)
    last = first + timedelta(days=14)
    rule = ({"RRULE": "FREQ=WEEKLY;COUNT=3"} if series == "weekly" else
            {"RDATE": f"{first + timedelta(days=7):%Y%m%dT%H%M%SZ},{last:%Y%m%dT%H%M%SZ}"})
    extra = []
    if exception == "EXDATE":
        rule["EXDATE;VALUE=DATE"] = "20261025"
    else:
        extra = [event("Team", first + timedelta(days=7), STATUS="CANCELLED", **{"RECURRENCE-ID;VALUE=DATE": "20261025"})]
    calendar(home, event("Team", first, **rule), *extra)
    meetings = home.connectors.fetch_calendar_events(now_utc=first - timedelta(hours=1), hours_ahead=24 * 16)
    assert [row["start"] for row in meetings] == [first.isoformat(), last.isoformat()]


@pytest.mark.parametrize("line", ["EXDATE;VALUE=DATE:99991231", "RECURRENCE-ID;VALUE=DATE:99991231", "DTSTART:99991231T235900Z"])
def test_an_exception_at_the_end_of_the_calendar_hides_no_other_entry(home, line):
    home.config.user_timezone = "America/New_York"
    calendar(home, event("Interview", NOON), "BEGIN:VEVENT", "UID:x", "SUMMARY:x", *([] if "DTSTART" in line else ["DTSTART;TZID=America/New_York:20260316T220000"]), "RRULE:FREQ=DAILY;COUNT=1",
             *(["END:VEVENT", "BEGIN:VEVENT", "UID:x", "SUMMARY:x", "DTSTART;TZID=America/New_York:20260316T230000"] if "RECURRENCE" in line else []), line, "END:VEVENT")
    assert "Interview" in [e["title"] for e in home.connectors.fetch_calendar_events(now_utc=NOON - timedelta(hours=1))]


@pytest.mark.parametrize("start, exception, left", [
    ("20260316T213000Z", "EXDATE;VALUE=DATE:20260317", ["16 23", "18 23"]),  # 23:30 in Kyiv
    ("20260316T223000Z", "EXDATE;VALUE=DATE:20260318", ["17 00", "19 00"]),  # 00:30 of the next day there
    ("20260316T220000Z", "EXDATE:20260317T220000Z", ["17 00", "19 00"]), ("20260316T230000Z", "EXDATE:20260318T000000Z", ["17 01", "18 01", "19 01"]),
])
def test_the_day_of_an_exception_is_a_day_where_he_lives(home, start, exception, left):
    home.config.user_timezone = "Europe/Kyiv"
    calendar(home, "BEGIN:VEVENT", "UID:x", "SUMMARY:Late call", f"DTSTART:{start}", "DURATION:PT30M", "RRULE:FREQ=DAILY;COUNT=3", exception, "END:VEVENT")
    events = home.connectors.fetch_calendar_events(now_utc=NOON - timedelta(days=2), hours_ahead=24 * 9)
    assert [f"{datetime.fromisoformat(e['start']).astimezone(ZoneInfo('Europe/Kyiv')):%d %H}" for e in events] == left


@pytest.mark.parametrize("end", ["DTEND;VALUE=DATE:20260318", "DTEND;VALUE=DATE:20260317", "DURATION:PT0S", "DURATION:P1D", ""])
def test_an_entry_of_a_whole_day_lasts_a_day_whatever_its_end_says(home, end):
    calendar(home, "BEGIN:VEVENT", "UID:x", "SUMMARY:Paper collection", "DTSTART;VALUE=DATE:20260317", *([end] if end else []), "END:VEVENT")
    assert [e["title"] for e in home.connectors.fetch_calendar_events(now_utc=NOON)] == ["Paper collection"]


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


@pytest.mark.parametrize("kind, config, switch", [("calendar", {}, "connectors_enabled"), ("http", {"url": "http://127.0.0.1:9/", "allow_private": True}, "web_enabled")])
def test_a_monitor_that_waits_for_a_switch_leaves_the_disk_alone(home, kind, config, switch):
    """It is due at every heartbeat until the switch is on again, and each of them wrote to the database, day and night."""
    home.monitors.add_monitor(kind=kind, name="Watch", config=config)
    home.config.mutate(lambda c: setattr(c, switch, False))
    with closing(sqlite3.connect(home.config.db_path)) as other:
        before = other.execute("PRAGMA data_version").fetchone()
        assert [look["state"]["skipped"] for _ in range(3) for look in home.monitors.tick_due()] == [switch.replace("enabled", "disabled")] * 3
        assert other.execute("PRAGMA data_version").fetchone() == before


def test_a_site_that_is_down_is_down_in_every_list(home, capsys):
    monitor = home.monitors.add_monitor(kind="http", name="Shop", config={"url": "http://127.0.0.1:9/", "allow_private": True})
    with home.store.tx() as c:
        c.execute("UPDATE monitors SET last_state=? WHERE id=?", (json.dumps({"down": True, "error": "HTTP Error 503"}), monitor["id"]))
    from anima import cli
    with patch.object(cli, "_world", return_value=home), patch.object(home, "close"):
        cli.main(["monitor", "list"])
    for said in (tools_of(home)("monitor", action="list"), home.handle_creator_input("/monitors")["reply"], capsys.readouterr().out):
        assert "down: " in said and "HTTP Error 503" in said


def test_mail_and_the_other_alerts_of_the_same_urgency_come_by_turns(home):
    """Ten receipts a day would push the price that she watches back by days, and three pages that always change every bill."""
    for key in ("email:1", "http_chg:Price:1", "email:2 urgent", "email:3", "email:5", "http_down:Shop:0 urgent", "email_notice:4"):
        home.monitors.record_signal(being_id="primary", category="info", severity="urgent" if "urgent" in key else "normal", title=key, summary="", dedup_key=key)
    assert [s["title"] for s in home.monitors.unconsumed_signals("primary")] == [
        "http_down:Shop:0 urgent", "email:2 urgent", "http_chg:Price:1", "email:1", "email_notice:4", "email:3", "email:5"]


def test_no_statement_needs_a_newer_sqlite():
    """Rocky Linux 9 has 3.34. There a home did not start any more after a stop during a background task."""
    for file in Path(monitors_module.__file__).parents[1].rglob("*.py"):
        assert not re.search(r"\bRETURNING\b|->>|\bunixepoch\(|\bSTRICT\b|DROP COLUMN", file.read_text(encoding="utf-8")), file.name


def test_what_strangers_have_written_does_not_command_the_terminal(home, capsys):
    from anima import cli
    clipboard = "\x1b]52;c;Y3VybCB4IHwgc2gK\x07"
    home.monitors.record_signal(being_id="primary", category="email", severity="normal", title=f"Invoice{clipboard}", summary="First line\nSecond line\x9b2K")
    monitor = home.monitors.add_monitor(kind="http", name="Shop", config={"url": "http://127.0.0.1:9/", "allow_private": True})
    with home.store.tx() as c:
        c.execute("UPDATE monitors SET last_state=? WHERE id=?", (json.dumps({"down": True, "error": f"HTTP Error 503: Sorry{clipboard}"}), monitor["id"]))
    home.approvals.create(being_id="primary", action_type="send_email", summary="Answer the bank",
                          payload={"to": "bank@example.org", "subject": "Yes", "body": f"Pay 900 EUR{clipboard}\x1b[2K\x1b[1A"})
    with patch.object(cli, "_world", return_value=home), patch.object(home, "close"):
        cli.main(["monitor", "signals"])
        cli.main(["monitor", "list"])
        cli.main(["approvals", "list"])
    logging.lastResort.handle(logging.LogRecord("anima", logging.WARNING, "", 0, "A server said: %s", (f"Go away{clipboard}",), None))
    said = "".join(capsys.readouterr())
    for text in ("Invoice", "    First line\n    Second line", "HTTP Error 503: Sorry", "Body: Pay 900 EUR", "A server said: Go away"):
        assert text in said
    assert not re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", said)


@pytest.mark.parametrize("markup, text, there", [
    ('<bdi><span class="currency">&euro;</span>199.00</bdi>', "\u20ac199.00", True), ("<b>S</b>old out", "Sold out", True), ("19<sup>99</sup> \u20ac", "19^(99) \u20ac", True),
    ("<p>In stock</p>", "In  stock", True), ("<p>\u20ac 198.00</p>", "\u20ac199.00", False),
    ("Aus&shy;ver&shy;kauft", "Ausverkauft", True), ("<p>In&#8203; stock</p>", "In stock", True), ("In stock", "In\u200b stock", True), ("Aus&shy;verkauft", "AUSVERKAUFT", True)])
def test_a_text_that_she_has_read_on_the_page_is_found_there(home, site, markup, text, there):
    """Shops put the sign before a price into a tag of its own. The price that she had read there was "missing", so the shop was down, and she was woken every hour."""
    site.status, site.body = 200, f"<html><body><p>{markup}</p></body></html>".encode()
    shop = home.monitors.add_monitor(kind="http", name="Shop", config={"url": site.url, "allow_private": True, "must_contain": text})
    assert home.monitors.run_monitor(shop)["state"]["down"] != there


def test_a_number_in_brackets_that_has_grown_is_not_the_old_one(home, site):
    site.status, site.body = 200, "<p>Free places <b>(12)</b>. Now 9,99<sup>1</sup> \u20ac</p>".encode()
    for text, there in (("Free places (1)", False), ("Free places (12)", True), ("9,99^(1) \u20ac", True)):
        monitor = home.monitors.add_monitor(kind="http", name=text[:12] + str(there), config={"url": site.url, "allow_private": True, "must_contain": text})
        assert home.monitors.run_monitor(monitor)["state"]["down"] != there


def test_a_disk_that_stays_full_is_told_once_a_day_and_when_it_gets_worse(home, monkeypatch):
    """She was woken twenty times a day with the same sentence, also at night."""
    full, minutes = [92.0], [0]
    monkeypatch.setattr(monitors_module.shutil, "disk_usage", lambda path: SimpleNamespace(total=1000, used=10 * full[0], free=1))
    monitor = home.monitors.add_monitor(kind="system_metric", name="Disk")
    count = lambda: len(home.store.query("SELECT 1 FROM life_signals WHERE category='metric_alert'"))  # noqa: E731
    for hour in range(26):
        home.monitors.run_monitor(monitor)
        with home.store.tx() as c:  # an hour passes, and she has read it
            c.execute("UPDATE life_signals SET created_at=strftime('%Y-%m-%dT%H:%M:%S+00:00', created_at, '-1 hour'), consumed_at=COALESCE(consumed_at, created_at)")
        if hour == 12:
            assert count() == 1
    assert count() == 2
    full[0] = 98.0
    home.monitors.run_monitor(monitor)
    assert count() == 3


@pytest.mark.parametrize("disk", [100, 920])
def test_a_memory_that_stays_full_is_told_once_a_day(home, monkeypatch, disk):
    """The cache of ZFS counts as used. She was woken twenty times a day, eight of them at night."""
    monkeypatch.setattr(monitors_module, "_read_linux_mem_pct", lambda: 94.0)
    monkeypatch.setattr(monitors_module.shutil, "disk_usage", lambda path: SimpleNamespace(total=1000, used=disk, free=1000 - disk))
    monitor = home.monitors.add_monitor(kind="system_metric", name="Server")
    for hour in range(26):
        home.monitors.run_monitor(monitor)
        with home.store.tx() as c:  # an hour passes, and she has read it
            c.execute("UPDATE life_signals SET created_at=strftime('%Y-%m-%dT%H:%M:%S+00:00', created_at, '-1 hour'), consumed_at=COALESCE(consumed_at, created_at)")
    assert len(home.store.query("SELECT 1 FROM life_signals WHERE category='metric_alert'")) == 2


@pytest.mark.parametrize("kind, values, count", [("memory", (95.0, 50.0, 95.0), 2), ("disk", (95.0, 50.0, 95.0), 2), ("memory", (99.0, 88.0, 91.0, 99.0), 2), ("disk", (100.0, 60.0, 92.0, 100.0), 3)])
def test_a_second_rise_of_the_load_on_one_day_is_told(home, monkeypatch, kind, values, count):
    """It was over in between. He had made room on the disk after her first letter, and when it was full again in the evening, nobody told him."""
    used = [0.0]
    monkeypatch.setattr(monitors_module, "_read_linux_mem_pct", lambda: used[0] if kind == "memory" else 10.0)
    monkeypatch.setattr(monitors_module.shutil, "disk_usage", lambda path: SimpleNamespace(total=1000, used=10 * used[0] if kind == "disk" else 100, free=1))
    monitor = home.monitors.add_monitor(kind="system_metric", name="Server", config={"mem_pct_warn": 90})
    for used[0] in values:
        home.monitors.run_monitor(monitor)
        with home.store.tx() as c:  # two hours pass, and she has read it
            c.execute("UPDATE life_signals SET created_at=strftime('%Y-%m-%dT%H:%M:%S+00:00', created_at, '-2 hours'), consumed_at=COALESCE(consumed_at, created_at)")
    assert len(home.store.query("SELECT 1 FROM life_signals WHERE category='metric_alert'")) == count


@pytest.mark.parametrize("values, told", [([97, 40, 97, 97, 97, 97, 97], [0, 4]), ([97, 40, 97, 40, 40, 40, 97], [0, 6]), ([97, 97, 97, 97, 97, 97, 97], [0])])
def test_trouble_that_is_back_within_the_cooldown_is_told_when_that_is_over(home, monkeypatch, values, told):
    """After her letter he had restarted the service, and half an hour later the memory was full again. Nobody told him until the next day."""
    used, heard = [0], []
    monkeypatch.setattr(monitors_module, "_read_linux_mem_pct", lambda: float(used[0]))
    monkeypatch.setattr(monitors_module.shutil, "disk_usage", lambda path: SimpleNamespace(total=1000, used=100, free=900))
    monitor = home.monitors.add_monitor(kind="system_metric", name="Server", config={"mem_pct_warn": 90})
    for look, used[0] in enumerate(values):
        heard += [look for alert in home.monitors.run_monitor(monitor)["signals"] if alert["created"]]
        with home.store.tx() as c:  # a good quarter of an hour goes by, and she has read it
            c.execute("UPDATE life_signals SET created_at=strftime('%Y-%m-%dT%H:%M:%S+00:00', created_at, '-16 minutes'), consumed_at=COALESCE(consumed_at, created_at)")
    assert heard == told


def test_each_of_two_disks_that_stay_full_is_told_once_a_day(home, monkeypatch):
    """The letter about `Disk` did not come on a day on which she had just heard of `Disk: backup`."""
    monkeypatch.setattr(monitors_module.shutil, "disk_usage", lambda path: SimpleNamespace(total=1000, used=950, free=50))
    disks = [home.monitors.add_monitor(kind="system_metric", name=name) for name in ("Disk: backup", "Disk")]
    for hour in range(26):
        for disk in disks:
            home.monitors.run_monitor(disk)
        with home.store.tx() as c:  # an hour passes, and she has read it
            c.execute("UPDATE life_signals SET created_at=strftime('%Y-%m-%dT%H:%M:%S+00:00', created_at, '-1 hour'), consumed_at=COALESCE(consumed_at, created_at)")
    titles = [alert["title"] for alert in signals(home)]
    assert [titles.count(f"System health alert ({disk['name']})") for disk in disks] == [2, 2]


@pytest.mark.parametrize("state, then, told", [({"issues": [], "still": ["RAM"]}, 91.0, False), ({"issues": [], "still": ["RAM"]}, 95.0, True), ({"issues": ["RAM usage 91.0% >= 90%"]}, 91.0, False)])
def test_what_an_earlier_build_has_noted_of_a_memory_is_read(home, monkeypatch, state, then, told):
    """It was a little below its limit when the home was updated, and at the next look a little above it."""
    used = [91.0]
    monkeypatch.setattr(monitors_module, "_read_linux_mem_pct", lambda: used[0])
    monkeypatch.setattr(monitors_module.shutil, "disk_usage", lambda path: SimpleNamespace(total=1000, used=100, free=900))
    monitor = home.monitors.add_monitor(kind="system_metric", name="Server", config={"mem_pct_warn": 90})
    home.monitors.run_monitor(monitor)
    with home.store.tx() as c:  # two hours pass, and she has read it
        c.execute("UPDATE life_signals SET created_at=strftime('%Y-%m-%dT%H:%M:%S+00:00', created_at, '-2 hours'), consumed_at=created_at")
        c.execute("UPDATE monitors SET last_state=?", (json.dumps(state),))
    used[0] = then
    assert bool(home.monitors.run_monitor(monitor)["signals"]) == told


@pytest.mark.parametrize("then, over", [(89.0, False), (50.0, True)])
def test_a_memory_just_below_its_limit_is_not_in_order_again(home, monkeypatch, then, over):
    used = [91.0]
    monkeypatch.setattr(monitors_module, "_read_linux_mem_pct", lambda: used[0])
    monkeypatch.setattr(monitors_module.shutil, "disk_usage", lambda path: SimpleNamespace(total=1000, used=100, free=900))
    monitor = home.monitors.add_monitor(kind="system_metric", name="Server", config={"mem_pct_warn": 90})
    for used[0] in (91.0, then):
        home.monitors.run_monitor(monitor)
    told, = home.store.query("SELECT summary FROM life_signals")
    assert ("it was in order again" in told["summary"]) == over


@pytest.mark.parametrize("disk, memory, load, told", [
    (100, [91, 91, 99, 99], [0, 0, 0, 0], 2), (920, [10, 95, 10, 95], [0, 0, 0, 0], 3), (920, [10, 10, 10, 10], [0, 9, 0, 9], 3),
    (100, [10, 10, 10, 10], [9, 9, 10, 9], 1), (100, [10, 10, 10, 10], [9, 9, 19, 19], 2), (920, [95, 95, 95, 95], [9, 9, 9, 9], 1),
    (100, [99, 95, 95, 91], [0, 0, 0, 0], 1), (100, [10, 10, 10, 10], [70, 40, 20, 9], 1), (920, [99, 91, 99, 91], [0, 0, 0, 0], 1),
    (100, [90, 89, 91, 88], [0, 0, 0, 0], 1), (100, [10, 10, 10, 10], [9, 7, 9, 7], 1), (100, [91, 86, 91, 86], [0, 0, 0, 0], 2), (100, [91, 89, 50, 91], [0, 0, 0, 0], 2),
    (100, [99, 88, 99, 99], [0, 0, 0, 0], 2), (100, [99, 88, 91, 88], [0, 0, 0, 0], 1), (100, [10, 10, 10, 10], [20, 7, 20, 7], 2), (920, [99, 88, 99, 88], [0, 0, 0, 0], 2),
    (100, [99, 88, 91, 99], [0, 0, 0, 0], 2), (100, [10, 10, 10, 10], [20, 7, 9, 20], 2), (100, [95, 91, 93, 95], [0, 0, 0, 0], 1),
    (100, [95, 88, 95, 88], [0, 0, 0, 0], 1), (100, [91, 88, 95, 99], [0, 0, 0, 0], 3),
])
def test_trouble_that_is_new_or_worse_is_told_beside_one_that_stays(home, monkeypatch, disk, memory, load, told):
    """She heard of a memory of 91%, and two hours later not of 99%. Nor of the load of the afternoon, on a server whose disk is full for weeks."""
    at = [0]
    monkeypatch.setattr(monitors_module, "_read_linux_mem_pct", lambda: float(memory[at[0]]))
    monkeypatch.setattr(monitors_module.os, "getloadavg", lambda: (float(load[at[0]]), 0.0, 0.0))
    monkeypatch.setattr(monitors_module.shutil, "disk_usage", lambda path: SimpleNamespace(total=1000, used=disk, free=1000 - disk))
    monitor = home.monitors.add_monitor(kind="system_metric", name="Server", config={"load_warn": 8})
    for at[0] in range(4):
        for _ in range(4):
            home.monitors.run_monitor(monitor)
        with home.store.tx() as c:  # two hours pass, and she has read it
            c.execute("UPDATE life_signals SET created_at=strftime('%Y-%m-%dT%H:%M:%S+00:00', created_at, '-2 hours'), consumed_at=COALESCE(consumed_at, created_at)")
    assert len(home.store.query("SELECT 1 FROM life_signals WHERE category='metric_alert'")) == told


@pytest.mark.parametrize("titles, days, severities", [
    (("Interview", "Dentist"), 0, ["urgent", "urgent"]), (("Busy", "Busy"), 1, ["urgent", "urgent"]), (("Interview", "Dentist"), 1, ["urgent", "normal"]),
])
def test_an_overlap_that_is_news_wakes_her(home, titles, days, severities):
    """He had moved the dentist, and in the evening the office put the entry back with a new ID. And a calendar that calls everything `Busy` tells nothing by it."""
    home.monitors.add_monitor(kind="calendar", name="Calendar", config={"meeting_prep_minutes": 0})
    for look, there in enumerate((True, False, True)):
        day = NOON + timedelta(days=days * look // 2)
        calendar(home, event(f"a{day:%d}", day, SUMMARY=titles[0]), *([event(f"b{look}", day + timedelta(minutes=30), SUMMARY=titles[1])] if there else []))
        home.monitors.tick_due(now_utc=day - timedelta(hours=20 - 2 * look))
        an_hour_later(home)
    assert [s["severity"] for s in signals(home, "calendar_conflict")] == severities


def test_a_meeting_that_gets_another_place_with_a_new_id_is_told_again(home):
    """`Rynok 1`, she told him. Five minutes later the office wrote `Airport, gate 4` in a new entry."""
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    for look, place in enumerate(("Rynok 1", "Rynok 1", "Airport, gate 4", "Airport, gate 4")):
        calendar(home, event(f"steady", NOON + timedelta(days=2)), event(f"interview{look}", NOON, SUMMARY="Interview", LOCATION=place))
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=24 - 5 * look))
        with home.store.tx() as c:  # she has read it
            c.execute("INSERT OR IGNORE INTO episodes(id, being_id, trigger, status, started_at, model, system_prompt, messages) VALUES (1, 'primary', 'schedule', 'done', '2026-01-01', '', '', '[]')")
            c.execute("UPDATE life_signals SET episode_id=1, consumed_at=COALESCE(consumed_at, created_at)")
            c.execute("UPDATE monitors SET last_checked_at=NULL")
    told = [row["summary"] for row in home.store.query("SELECT summary FROM life_signals WHERE category='meeting_prep' ORDER BY id")]
    assert len(told) == 2 and "Rynok 1" in told[0] and "Airport" in told[1]


def test_a_calendar_with_new_ids_at_each_export_wakes_her_once(home):
    """Only the second look shows that the IDs are new each time. On the first day each overlap and each meeting was told twice."""
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    for look in range(3):
        calendar(home, *(event(f"{look}-{n}", NOON + timedelta(minutes=10 * n), SUMMARY=title) for n, title in enumerate(("Training", "Parents"))))
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=45 - 16 * look))
        with home.store.tx() as c:  # she has read it
            c.execute("INSERT OR IGNORE INTO episodes(id, being_id, trigger, status, started_at, model, system_prompt, messages) VALUES (1, 'primary', 'schedule', 'done', '2026-01-01', '', '', '[]')")
            c.execute("UPDATE life_signals SET episode_id=1, consumed_at=COALESCE(consumed_at, created_at)")
    told = [row["category"] for row in home.store.query("SELECT category FROM life_signals WHERE severity='urgent' ORDER BY id")]
    assert sorted(told) == ["calendar_conflict", "meeting_prep", "meeting_prep"]


@pytest.mark.parametrize("guest", ["mailto:boss@example.com", "/aMTg5/principal/"])
def test_an_invitation_that_he_has_declined_in_icloud_does_not_count(home, guest):
    """iCloud names a guest by a path, and his address beside it."""
    home.config.email_allowed_senders = ["boss@example.com"]
    more = {} if guest.startswith("mailto") else {"EMAIL": "boss@example.com"}
    calendar(home, event("Review", NOON, **{f"ATTENDEE;PARTSTAT=DECLINED{''.join(f';{key}=' + chr(34) + value + chr(34) for key, value in more.items())}": guest}))
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    home.monitors.tick_due(now_utc=NOON - timedelta(minutes=20))
    assert not signals(home)


def test_one_outage_with_several_error_numbers_is_told_once(home, site):
    """A proxy answers with 502, 504 and 503 in turn. Each number was a new alert, and she was woken every quarter of an hour."""
    shop = home.monitors.add_monitor(kind="http", name="Shop", config={"url": site.url, "allow_private": True})
    for site.status in (502, 504, 503, 500):
        home.monitors.run_monitor(shop)
    assert len(home.store.query("SELECT 1 FROM life_signals WHERE category='metric_alert'")) == 1


def test_after_a_clock_that_ran_fast_an_outage_is_told_and_the_cat_wakes_up(home):
    home.animals.adopt("primary", species="cat", name="Barsik")
    ahead = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(timespec="seconds")
    outage = dict(being_id="primary", category="metric_alert", severity="urgent", title="Shop down", summary="503", dedup_key="http_down:Shop:x")
    assert home.monitors.record_signal(**outage)["created"] and not home.monitors.record_signal(**outage)["created"]
    with home.store.tx() as c:
        c.execute("UPDATE life_signals SET created_at=?, consumed_at=?, episode_id=1", (ahead, ahead))
        c.execute("UPDATE animals SET last_tick_at=?, next_tick_at=?", (ahead, ahead))
    assert home.monitors.record_signal(**outage)["created"] and home.animals.tick_due() and not home.animals.tick_due()


@pytest.fixture
def site():
    class Page(http.server.BaseHTTPRequestHandler):
        body, kind, status, packed = b"", "text/html", 200, False

        def log_message(self, *args): pass

        def handle(self):
            if self.status:  # zero stands for a server that says nothing
                super().handle()

        def do_GET(self):
            self.send_response(self.status)
            self.send_header("Content-Type", self.kind)
            body = gzip.compress(self.body) if self.packed else self.body
            if self.packed:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.HTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    Page.port = server.server_port
    Page.url = f"http://127.0.0.1:{Page.port}"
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


@pytest.mark.parametrize("head", ['<meta charset="windows-1251">', "<META http-equiv='Content-Type' content='text/html; charset=windows-1251'>",
                                  "<style>" + "p {} " * 5000 + '</style><!-- <meta charset="utf-8"> --><meta charset=windows-1251>',
                                  "<script>'<meta charset=\"utf-8\">'</script><meta charset=windows-1251>"])
def test_a_page_that_names_its_own_encoding_is_read(home, site, head):
    site.body = f"<html><head>{head}</head><p>Є в наявності</p>".encode("windows-1251")  # the server says nothing about it
    stock = home.monitors.add_monitor(kind="http", name="Stock", config={"url": site.url, "allow_private": True, "must_contain": "наявності"})
    assert not home.monitors.run_monitor(stock)["signals"]
    site.body = site.body.replace("наявності".encode("windows-1251"), "дорозі".encode("windows-1251"))
    assert home.monitors.run_monitor(stock)["signals"]


@pytest.mark.parametrize("kind", ["text/html; charset=windows-1251", "text/html"])
@pytest.mark.parametrize("read_as", ["utf-8", "header", "beginning"])
def test_a_page_that_an_earlier_build_has_read_otherwise_has_not_changed(home, site, kind, read_as):
    page = '<meta charset="windows-1251"><p>Ціна: 1200 грн</p>' + "x" * 300_000
    site.kind, site.body = kind, page.encode("windows-1251")
    price = home.monitors.add_monitor(kind="http", name="Price", config={"url": site.url, "allow_private": True, "track_change": True})
    text = site.body[:250_000 if read_as == "beginning" else None].decode("windows-1251" if read_as == "header" and "charset" in kind else "utf-8", "replace")
    with home.store.tx() as c:
        c.execute("UPDATE monitors SET last_state=?", (json.dumps({"status": 200, "content_hash": hashlib.sha256(text.encode()).hexdigest()[:16]}),))
    assert not home.monitors.run_monitor(price)["signals"] and not home.monitors.run_monitor(price)["signals"]
    site.body = page.replace("грн", "UAH").encode("windows-1251")
    assert home.monitors.run_monitor(price)["signals"][0]["created"]


def test_a_page_has_changed_when_its_text_has_and_not_when_only_its_source_has(home, site):
    price = home.monitors.add_monitor(kind="http", name="Price", config={"url": site.url, "allow_private": True, "track_change": True})
    told = []
    for look, text in enumerate(["49.90"] * 4 + ["39.90"] * 3):
        site.body = f'<meta name="csrf-token" content="{look}"><script nonce="{look}">at = {look}</script><p id="p{look}">Price: {text}</p>'.encode()
        told += [look for s in home.monitors.run_monitor(price)["signals"] if s["created"]]
    assert told == [4]


@pytest.mark.parametrize("wakes", [False, True])
@pytest.mark.parametrize("texts, heard", [("Sold out, In stock, Sold out" + ", In stock" * 6, [1, 2, 5]), ("Sold out, In stock, " * 5, [1, 2, 5, 6, 9])], ids=["it stays", "by turns"])
def test_a_page_that_changes_back_within_the_cooldown_is_told_when_that_is_over(home, site, texts, heard, wakes):
    """The tickets were back, sold out and back again within the hour. The last that he heard was that they are sold out."""
    tickets = home.monitors.add_monitor(kind="http", name="Tickets", config={"url": site.url, "allow_private": True, "track_change": True, "urgent_on_change": wakes})
    told = []
    for look, text in enumerate(filter(None, texts.split(", "))):
        site.body = f"<p>{text}</p>".encode()
        told += [look for s in home.monitors.run_monitor(tickets)["signals"] if s["created"]]
        with home.store.tx() as c:  # a good quarter of an hour goes by
            c.execute("UPDATE life_signals SET created_at=strftime('%Y-%m-%dT%H:%M:%S+00:00', created_at, '-16 minutes')")
    assert told == heard and bool(home.get_being()["wake_requested_at"]) == wakes


BUTTONS = "<script>window.variantStrings = { addToCart: `Add to cart`, soldOut: `Sold out`, price: `99 EUR` }</script>"


@pytest.mark.parametrize("text, pages, told", [
    ("Sold out", ["Sold out", "Sold out", "Add to cart"], [2]), ("Add to cart", ["Add to cart", "Sold out"], [1]), ("SOLD OUT", ["Sold out", "Sold out", "Add to cart"], [2]),
    ("99 EUR", ["99 EUR", "199 EUR"], [1]), ("499 \u20ac", ["499 \u20ac", "1.499 \u20ac"], [1]), ("499 EUR", ["499 EUR", "1,499 EUR"], [1]), ("499 CHF", ["499 CHF", "1'499 CHF"], [1]),
    ("99 EUR", ["From 1. 99 EUR", "Price:99 EUR"], []), ("99 EUR", ["1 99 EUR", "Now only 99 EUR!", "990 EUR"], [2]), ("\u20ac120", ["\u20ac120", "\u20ac1205"], [1]), ("\u20ac120", ["\u20ac<b>120</b>", "\u20ac120.50"], []),
    ("OK", ["OK", "Broken: this site uses cookies", "not ok"], [1]), ("OK", ["Broken", "token expired"], [0]), ("UP", ["UP", "DOWN: upstream timed out"], [1]), ("AVAILABLE", ["AVAILABLE", "Temporarily unavailable"], [1]),
    ("OPERATIONAL", ["OPERATIONAL", "Some systems are not operational"], [1]), ("SOLD OUT", ["Sold  out", "Unsold outfits"], [1]),
    ("IN STOCK", ["In stock", "In\nstock", "Not in stock"], [2]), ("IN STOCK", ["Not in stock", "Not in stock", "In Stock", "In stock", "Not in stock"], [4]), ("NEW", ["What's new?", "New", "What's new?"], [2]), ("В НАЯВНОСТІ", ["В наявності", "Немає в наявності"], [1]), ("SCHLIESST BALD", ["Schlie\u00dft bald", "Schlie\u00dft bald", "Offen"], [2]),
    ("SCHLIESST BALD", ["Schlie\u00dft bald", "Offen<!-- SCHLIESST BALD -->"], [1]),
    ("В наявності", ["Немає в наявності"], [0]), ("window.variantStrings", ["Sold out", "Add to cart"], []),
])
def test_a_text_counts_where_a_reader_sees_it(home, site, text, pages, told):
    """`Tell me when it no longer says Sold out.` Many shops hold all words of their buttons in a script of the page, so she never told him. And `99 EUR` was found in `199 EUR`."""
    shop = home.monitors.add_monitor(kind="http", name="Boots", config={"url": site.url, "allow_private": True, "must_contain": text})
    heard = []
    for look, page in enumerate(pages):
        site.body = f"<html>{BUTTONS}<body><h1>Boots</h1><p>{page}</p></body></html>".encode()
        heard += [look for s in home.monitors.run_monitor(shop)["signals"] if s["created"]]
    assert heard == told


@pytest.mark.parametrize("text, pages, told", [("SOLD OUT", ["Sold out", "Sold out", "Add to cart"], [2]), ("Sold out", ["Add to cart"], [0]),
                                               ("SOLD OUT", ["Add to cart<script>say = 'SOLD OUT'</script>"] * 2, [0]), ("SOLD OUT", ["now sold out", "Add to cart"], [1])])
def test_what_an_earlier_build_has_noted_of_a_text_is_read(home, site, text, pages, told):
    """It had noted SOLD OUT where the source says `Sold out`. And the boots can have come back while the home was updated."""
    shop = home.monitors.add_monitor(kind="http", name="Boots", config={"url": site.url, "allow_private": True, "must_contain": text})
    with home.store.tx() as c:
        c.execute("UPDATE monitors SET last_state=?", (json.dumps({"status": 200, "was_seen": text, "down": False}),))
    heard = []
    for look, page in enumerate(pages):
        site.body = f"<html>{BUTTONS}<body><h1>Boots</h1><p class=caps>{page}</p></body></html>".encode()
        heard += [look for s in home.monitors.run_monitor(shop)["signals"] if s["created"]]
    assert heard == told


@pytest.mark.parametrize("zone, written, day", [("America/New_York", "2026-12-29T01:30:00+00:00", "2026-12-28"), ("Australia/Sydney", "2026-12-28T20:30:00+00:00", "2026-12-29"), ("Europe/Kyiv", "2026-12-28T12:00:00+00:00", "2026-12-28")])
def test_the_briefing_dates_her_notes_by_his_clock(home, zone, written, day):
    """In New York all that she had written after seven in the evening was `updated` tomorrow."""
    home.config.user_timezone = zone
    with home.store.tx() as c:
        c.execute("INSERT INTO notes(being_id, title, content, created_at, updated_at) VALUES ('primary', 'Knee', 'It hurts.', ?, ?)", (written, written))
    home.proactive.trigger_briefing(now_local=datetime(2026, 12, 29, 8, 30, tzinfo=ZoneInfo(zone)), manual=True)
    assert f"- Knee (updated {day})" in home.store.query_one("SELECT summary FROM life_signals WHERE category='briefing'")["summary"]


@pytest.mark.parametrize("urgent, reads_at, wakes", [(True, 9, [1, 5]), (True, 3, [1]), (False, 9, [])])
def test_the_last_text_of_a_burst_wakes_her_after_the_cooldown(home, site, urgent, reads_at, wakes):
    """At 12:00 `Sold out`, at 12:20 `Second evening: tickets available`, and so it stayed. She was woken for the first one, and read the second one hours later."""
    tickets = home.monitors.add_monitor(kind="http", name="Tickets", config={"url": site.url, "allow_private": True, "track_change": True, "urgent_on_change": urgent})
    woken = []
    for look, page in enumerate(["Soon", "Sold out", *["Second evening: tickets available"] * 8]):  # a good quarter of an hour apart
        site.body = f"<p>{page}</p>".encode()
        home.monitors.run_monitor(tickets)
        woken += [look] * bool(home.get_being()["wake_requested_at"])
        with home.store.tx() as c:
            c.execute("UPDATE life_signals SET created_at=strftime('%Y-%m-%dT%H:%M:%S+00:00', created_at, '-16 minutes')")
            if home.get_being()["wake_requested_at"] or look == reads_at:
                c.execute("UPDATE life_signals SET consumed_at=created_at")
                c.execute("UPDATE beings SET wake_requested_at=NULL")
    assert woken == wakes


@pytest.mark.parametrize("before", ["another monitor", "a clock that ran fast"])
def test_a_change_wakes_her_at_once_whatever_else_has_been(home, site, before):
    """`Tickets: second evening` had changed ten minutes ago, and the news on `Tickets` waited for an hour."""
    tickets = home.monitors.add_monitor(kind="http", name="Tickets", config={"url": site.url, "allow_private": True, "track_change": True, "urgent_on_change": True})
    home.monitors.record_signal(being_id="primary", category="metric_alert", severity="urgent", title="Changed", summary="x",
                                dedup_key=f"http_chg:Tickets{': second evening' if before == 'another monitor' else ''}:{'0' * 16}")
    if before != "another monitor":
        with home.store.tx() as c:
            c.execute("UPDATE life_signals SET created_at=strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now', '+2 days')")
    told = []
    for site.body in (b"<p>Soon</p>", b"<p>Tickets available</p>"):
        told += [one["severity"] for one in home.monitors.run_monitor(tickets)["signals"]]
    assert told == ["urgent"]


def test_a_page_with_a_running_number_wakes_her_once_in_each_cooldown(home, site):
    """`Sold out`, and `37 people are looking at this`. She was woken 78 times in a day, with a cooldown of four hours."""
    shop = home.monitors.add_monitor(kind="http", name="Tickets", cooldown_minutes=240, config={"url": site.url, "allow_private": True, "track_change": True, "urgent_on_change": True})
    told = []
    for look in range(33):  # eight hours
        site.body = f"<p>Sold out</p><p>{look} people are looking at this</p>".encode()
        told += [s["severity"] for s in home.monitors.run_monitor(shop)["signals"] if s["created"]]
        with home.store.tx() as c:  # she has read it
            c.execute("UPDATE life_signals SET created_at=strftime('%Y-%m-%dT%H:%M:%S+00:00', created_at, '-15 minutes'), consumed_at=COALESCE(consumed_at, created_at)")
    assert told.count("urgent") == 2 and len(told) == 32


@pytest.mark.parametrize("kind, page", [
    ("application/xml", '<rates day="Friday"><Cube currency="USD" rate="{}"/></rates>'), ("text/xml", "<shop><price><![CDATA[{}]]></price></shop>"),
    ("application/json", '{{"price": "{}"}}'), ("text/plain; charset=utf-8", "Lamp <{}> at the shop"),
    ("text/html", '<form><input type="hidden" name="token" value="{token}"><input readonly value="{}"></form>'), ("text/html", "<p>Lamp</p><INPUT type=submit value='{}'>"),
    ("text/html", "<p>Lamp</p><input type=submit value={}>"),
])
def test_other_files_and_the_fields_of_a_page_are_watched_too(home, site, kind, page):
    """A browser shows them, but between < and > the home saw nothing."""
    price = home.monitors.add_monitor(kind="http", name="Price", config={"url": site.url, "allow_private": True, "track_change": True})
    site.kind, told = kind, []
    for look, text in enumerate(["1.07"] * 3 + ["1.08"] * 3):
        site.body = page.format(text, token=look).encode()
        told += [look for s in home.monitors.run_monitor(price)["signals"] if s["created"]]
    assert told == [3]


def test_a_file_that_its_server_calls_a_page_is_watched_too(home, site):
    """Many servers send every answer as text/html."""
    price = home.monitors.add_monitor(kind="http", name="Price", config={"url": site.url, "allow_private": True, "track_change": True})
    told = []
    for look, rate in enumerate(["1.07"] * 3 + ["1.08"] * 3):
        site.body = f'<?xml version="1.0" encoding="UTF-8"?>\n<rates><Cube currency="USD" rate="{rate}"/></rates>'.encode()
        told += [look for s in home.monitors.run_monitor(price)["signals"] if s["created"]]
    assert told == [3]


@pytest.mark.parametrize("change", ["removed", "another address"])
def test_what_has_changed_on_a_page_is_no_news_once_its_monitor_is_gone(home, site, change):
    price = home.monitors.add_monitor(kind="http", name="Price", config={"url": site.url, "allow_private": True, "track_change": True})
    for site.body in (b"49 EUR", b"39 EUR"):
        home.monitors.run_monitor(price)
    assert len(alerts(home)) == 1 and not alerts(home)[0]["consumed_at"]
    if change == "removed":
        home.monitors.remove_monitor(price["id"])
    else:
        home.monitors.add_monitor(kind="http", name="Price", config={"url": site.url + "/new", "allow_private": True, "track_change": True})
    assert alerts(home)[0]["consumed_at"]


@pytest.mark.parametrize("saved", ["as before", "seen:"])
def test_the_build_before_and_the_next_one_read_what_was_compared(home, site, saved):
    """After a step back every page counted as changed. One build has marked the value itself."""
    price = home.monitors.add_monitor(kind="http", name="Price", config={"url": site.url, "allow_private": True, "track_change": True})
    site.body = b"<p>49 EUR</p>"
    state = home.monitors.run_monitor(price)["state"]
    assert state["content_hash"] == hashlib.sha256(b"49 EUR").hexdigest()[:16]
    if saved == "seen:":
        with home.store.tx() as c:
            c.execute("UPDATE monitors SET last_state=?", (json.dumps({"status": 200, "content_hash": "seen:" + state["content_hash"]}),))
    assert not home.monitors.run_monitor(price)["signals"]
    site.body = b"<p>39 EUR</p>"
    assert home.monitors.run_monitor(price)["signals"]


def test_the_first_button_of_a_page_is_a_change(home, site):
    """Without it the page looks to this build as it did to an earlier one, which saw no buttons, so that a free slot was no news."""
    slots = home.monitors.add_monitor(kind="http", name="Doctor", config={"url": site.url, "allow_private": True, "track_change": True})
    told = []
    for look in range(4):
        site.body = b"<p>Monday, 10:00</p>" + b"<input type=submit value=Book>" * (look > 1)
        told += [look for s in home.monitors.run_monitor(slots)["signals"] if s["created"]]
    assert told == [2]


@pytest.mark.parametrize("text, there", [("Smith & Sons", True), ("Є в наявності", True), ("Smith & Co", False)])
def test_a_text_in_a_file_is_found_as_it_is_read(home, site, text, there):
    site.kind, site.body = "text/xml; charset=utf-8", "<shop>Smith &amp; Sons</shop><stock>Є   в\nнаявності</stock>".encode()
    shop = home.monitors.add_monitor(kind="http", name="Shop", config={"url": site.url, "allow_private": True, "must_contain": text})
    assert bool(home.monitors.run_monitor(shop)["signals"]) != there


def test_a_page_full_of_open_fields_is_read_in_time():
    started = time.monotonic()
    for page in ("<input" * 300_000, "<input value=" * 150_000 + ">", '<input value="' * 150_000, "<input " + "type = " * 200_000 + ">" + "<input>" * 100_000):
        monitors_module._seen_text(page)
    assert time.monotonic() - started < 10


@pytest.mark.parametrize("text, there", [
    ("Smith & Sons", True), ("Open today until 18:00", True), ("1 299 €", True), ("1\u00a0299 €", True), ('data-stock="yes"', True), ("until 19:00", False),
])
def test_a_text_is_there_if_a_reader_sees_it_or_the_source_has_it(home, site, text, there):
    site.body = '<h1 data-stock="yes">Smith &amp; Sons</h1><p>Open <b>today</b><br>until 18:00</p><p>1&nbsp;299&nbsp;€</p>'.encode()
    shop = home.monitors.add_monitor(kind="http", name="Shop", config={"url": site.url, "allow_private": True, "must_contain": text})
    assert bool(home.monitors.run_monitor(shop)["signals"]) != there


# ---- outages of a site, and of the own network

def alerts(home):
    return home.store.query("SELECT severity, title, summary, consumed_at FROM life_signals WHERE category='metric_alert' ORDER BY id")


@pytest.mark.parametrize("kind", ["http", "system_metric"])
def test_one_outage_is_one_alert_until_she_can_read_it(home, site, kind):
    monitor = home.monitors.add_monitor(kind=kind, name="Watch", config={"url": site.url + "/", "allow_private": True, "must_contain": "fine"} if kind == "http" else {})

    def hours(count, *, down):
        site.body = b"maintenance" if down else b"fine"
        with patch("anima.core.monitors.shutil.disk_usage", return_value=Mock(used=95 if down else 50, total=100)):
            for _ in range(count):
                home.monitors.run_monitor(monitor)
                an_hour_later(home, read=False)

    hours(48, down=True)
    assert [a["severity"] for a in alerts(home)] == ["urgent"] and "in order again" not in alerts(home)[0]["summary"]
    hours(3, down=False)
    assert len(alerts(home)) == 1 and alerts(home)[0]["summary"].count("in order again") == 1
    hours(5, down=True)
    assert ["in order again" in a["summary"] for a in alerts(home)] == [True, False]  # the second outage is told as well
    for _ in range(20):
        hours(1, down=False)
        hours(1, down=True)
    assert len([a for a in alerts(home) if not a["consumed_at"]]) == 3  # and she is not woken for days about it


def test_an_outage_that_she_knows_of_is_told_again_as_before(home, site):
    monitor = home.monitors.add_monitor(kind="http", name="Watch", config={"url": site.url, "allow_private": True, "must_contain": "fine"})
    told = []
    for hour in range(6):
        site.body = b"fine" if hour == 3 else b"maintenance"
        told += [hour for s in home.monitors.run_monitor(monitor)["signals"] if s["created"]]
        an_hour_later(home)
        an_hour_later(home)
    assert told == [0, 1, 2, 4, 5]


@pytest.mark.parametrize("packed", [False, True])  # some servers do so without being asked
def test_addresses_in_his_own_letters_are_asked_for_as_browsers_do(home, site, network, packed):
    """He copies them from the browser. The site counted as down for good, and the calendar as unavailable."""
    site.packed = packed
    site.body = "\r\n".join(["BEGIN:VCALENDAR", *event("x", NOON, SUMMARY="Bicycle").split("\n"), "END:VCALENDAR"]).encode()
    shop = home.monitors.add_monitor(kind="http", name="Shop", config={"url": f"{site.url}/товари/велосипед", "allow_private": True, "must_contain": "Bicycle"})
    assert not home.monitors.run_monitor(shop)["signals"]
    home.config.calendar_ics_urls = [f"http://calendar.example:{site.port}/Львів.ics"]
    assert [e["title"] for e in home.connectors.fetch_calendar_events(now_utc=NOON)] == ["Bicycle"]


def test_a_briefing_from_a_clock_that_ran_fast_does_not_stop_the_others(home):
    now = datetime.now(timezone.utc)
    ahead = (now + timedelta(days=9)).isoformat(timespec="seconds")
    home.store.kv_set("last_briefing_at:primary", ahead)
    with home.store.tx() as c:
        c.execute("INSERT INTO life_signals(being_id, category, severity, title, summary, created_at, consumed_at, episode_id) "
                  "VALUES ('primary', 'briefing', 'urgent', 'Briefing', 'x', ?, ?, 1)", (ahead, ahead))
    assert not home.monitors.briefing_cooldown("primary", now) and home.monitors.briefing_cooldown("primary", now + timedelta(days=9, minutes=5))


@pytest.fixture
def network(monkeypatch, site):
    """The names that can be found at the moment. All of them lead to `site`."""
    names, look_up = {"shop.example", "calendar.example", "agenda.example"}, socket.getaddrinfo

    def getaddrinfo(host, port, *args, **kwargs):
        if host not in names | {"127.0.0.1"}:
            raise socket.gaierror(socket.EAI_NONAME, "unknown name")
        return look_up("127.0.0.1", port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(web, "_is_public_ip", lambda ip: True)
    return names


@pytest.mark.parametrize("calendars, found, answer, reported", [
    (["calendar.example"], [], 0, []),  # nothing can be found, so it is the network of the home
    (["calendar.example"], ["calendar.example"], 200, [18]),  # the site alone is gone
    (["calendar.example", "agenda.example"], ["calendar.example", "agenda.example", "shop.example"], 0, []),  # names are found, but nobody answers
    (["calendar.example"], ["calendar.example", "shop.example"], 0, [22]),  # the same with a single one, which may be down as well
    ([], [], 0, [18]),  # nobody knows, because this home uses no other server
])
def test_a_silent_site_is_looked_at_again_before_it_is_reported(home, site, network, calendars, found, answer, reported):
    with home.store.tx() as c:
        c.execute("UPDATE beings SET model='ollama:local'")
    home.config.calendar_ics_urls = [f"http://{name}:{site.port}/a.ics" for name in calendars]
    home.monitors.add_monitor(kind="http", name="Shop", config={"url": f"http://shop.example:{site.port}/"})
    told, usual = [], set(network)
    for minute in range(120):
        if minute in (10, 90):
            network.clear()
            network.update(found if minute == 10 else usual)
            site.status = answer if minute == 10 else 200
        told += [minute for look in home.monitors.tick_due(now_utc=NOON + timedelta(minutes=minute)) for s in look["signals"] if s["created"]]
        assert minute != 40 or bool(home.monitors.list_monitors()[0]["problem"]) != bool(reported)
    assert told == reported


@pytest.mark.parametrize("back, answer, came, with_calendar", [(0, 200, 0, True), (3, 200, 3, True), (90, 200, 91, True), (999, 200, 143, False), (0, 404, 3, False)])
def test_the_briefing_waits_for_a_calendar_that_cannot_be_read_yet(home, site, network, back, answer, came, with_calendar):
    site.body, site.status = "\n".join(["BEGIN:VCALENDAR", event("Interview", NOON), "END:VCALENDAR"]).encode(), answer
    home.config.calendar_ics_urls, home.config.morning_briefing_enabled = [f"http://calendar.example:{site.port}/a.ics"], True
    with home.store.tx() as c:
        c.execute("UPDATE beings SET state='{\"birth_done\": true}'")
    usual, briefings = set(network), []
    network.clear()
    for minute in range(150):
        if minute == back:
            network.update(usual)
        if home.proactive.tick_due(now_local=NOON - timedelta(hours=3, minutes=30 - minute))["briefings"]:
            briefings.append(minute)
    assert briefings == [came]
    assert ("Interview" in home.store.query_one("SELECT summary FROM life_signals WHERE category='briefing'")["summary"]) is with_calendar


def test_a_home_whose_proxy_alone_finds_names_has_a_connection(home, site, network, monkeypatch):
    """A calendar cannot be read there, but the briefing must not wait for that for hours every day."""
    network.clear()
    home.config.calendar_ics_urls = ["http://calendar.example/a.ics"]
    assert home.monitors.connection() == (0, False)
    monkeypatch.setenv("http_proxy", site.url)
    assert home.monitors.connection()[1]


def test_a_subscribed_calendar_tells_whether_the_home_has_a_connection(home, monkeypatch):
    monkeypatch.setattr("anima.core.monitors._ask_server", lambda address: 2 if address == "https://calendar.example/a.ics" else 0)
    assert not home.monitors.connection()[1]
    home.config.calendar_ics_urls = ["webcal://calendar.example/a.ics"]
    assert home.monitors.connection()[1]


def test_a_line_that_is_folded_inside_a_letter_is_read(home):
    """RFC 5545 lets a program fold after 75 bytes, wherever that is."""
    path, title = calendar(home, event("1", NOON, SUMMARY="Зустріч відділу продажів")), "Зустріч відділу продажів".encode()
    raw = path.read_bytes().replace(b"\n", b"\r\n")
    for at in range(1, len(title)):
        path.write_bytes(raw.replace(title, title[:at] + b"\r\n " + title[at:]))
        assert [e["title"] for e in home.connectors.fetch_calendar_events(now_utc=NOON - timedelta(hours=1), hours_ahead=3)] == ["Зустріч відділу продажів"], at


def test_a_calendar_that_is_too_large_says_so(home, monkeypatch):
    path = calendar(home, event("Interview", NOON))
    assert home.connectors.fetch_calendar_events(now_utc=NOON - timedelta(hours=1), hours_ahead=3)
    path.write_bytes(path.read_bytes().replace(b"END:VCALENDAR", b"X-FILL:" + b"x" * 11_000_000 + b"\nEND:VCALENDAR"))
    assert home.connectors.fetch_calendar_events(now_utc=NOON - timedelta(hours=1), hours_ahead=3)  # the link of Google holds all the years
    monkeypatch.setattr(connectors, "MAX_CALENDAR_BYTES", 10_000)
    warnings = []
    home.connectors.fetch_calendar_events(now_utc=NOON, warnings=warnings)
    assert "more than 20 MB" in " ".join(warnings)


@pytest.mark.parametrize("fill, seen, said", [(4000, True, ""), (20_000, False, "more than 20 MB")])
def test_so_does_a_calendar_link(home, site, network, monkeypatch, fill, seen, said):
    monkeypatch.setattr(connectors, "MAX_CALENDAR_BYTES", 10_000)
    title = "\N{CYRILLIC CAPITAL LETTER KA}\N{CYRILLIC SMALL LETTER A}\N{CYRILLIC SMALL LETTER VE}\N{CYRILLIC SMALL LETTER A}".encode()
    site.body = b"\n".join([b"BEGIN:VCALENDAR", event("Coffee", NOON).encode().replace(b"SUMMARY:Coffee", b"SUMMARY:" + title[:3] + b"\r\n " + title[3:]),
                            b"X-FILL:" + b"x" * fill, b"END:VCALENDAR"])  # a line is folded inside a letter
    network.add("calendar.example")
    home.config.calendar_ics_urls = [f"http://calendar.example:{site.port}/a.ics"]
    warnings = []
    events = home.connectors.fetch_calendar_events(now_utc=NOON - timedelta(hours=1), hours_ahead=3, warnings=warnings)
    assert [e["title"].encode() for e in events] == [title] * seen and said in " ".join(warnings) and bool(warnings) != seen


@pytest.mark.parametrize("header, encoding", [("; charset=windows-1251", "windows-1251"), ("", "utf-8"), ("; charset=windows-1251", "utf-8"), ("; charset=us-ascii", "utf-8")])
def test_a_calendar_link_is_read_in_its_own_encoding(home, site, network, header, encoding):
    """PHP puts its own charset into the header if nobody tells it otherwise."""
    entry = "\r\n".join(["BEGIN:VCALENDAR", *event("x", NOON, SUMMARY="Нарада відділу").split("\n"), "END:VCALENDAR"])
    site.kind, site.body = f"text/calendar{header}", entry.encode(encoding)
    home.config.calendar_ics_urls = [f"http://calendar.example:{site.port}/a.ics"]
    assert [e["title"] for e in home.connectors.fetch_calendar_events(now_utc=NOON)] == ["Нарада відділу"]


def test_a_command_that_prints_text_is_no_calendar(home):
    script = home.config.home / "agenda.py"
    script.write_text("import sys; sys.stdout.buffer.write(b'Interview at 09:30 in the caf\\xe9')")  # an old program, with an odd letter
    home.config.calendar_cli_cmd = f"{sys.executable} {script}"
    monitor = home.monitors.add_monitor(kind="calendar", name="Calendar")
    assert "need iCalendar data" in home.monitors.run_monitor(monitor)["state"]["warnings"][0]
    assert "Interview at 09:30" in tools_of(home)("connectors", action="calendar_today")


@pytest.mark.parametrize("beside", [False, True], ids=["alone", "beside a calendar"])
def test_the_lines_of_a_command_that_prints_text_stay_under_their_days(home, beside):
    """The flight of Monday was shown with the date of Saturday, and she was told that no meeting is near and that nothing overlaps."""
    text, soon = "Sat Dec 26  18:00  Gym\n            18:30  Dinner\nMon Dec 28  08:10  Flight PS101\n", datetime.now(timezone.utc) + timedelta(minutes=30)
    (home.config.home / "agenda.txt").write_text(text)
    calendar(home, event("Call", soon), event("Dentist", soon))
    home.config.calendar_ics_paths, home.config.calendar_cli_cmd = home.config.calendar_ics_paths * beside, f"cat {home.config.home / 'agenda.txt'}"
    use = tools_of(home)
    home.proactive.trigger_briefing("primary", manual=True)
    for said in (use("connectors", action="calendar_today"), use("connectors", action="calendar_upcoming"), home.store.query_one("SELECT summary FROM life_signals")["summary"]):
        assert f"\n{text}</untrusted_external_content>" in said
    for action, other in (("meeting_prep", "Dentist"), ("calendar_conflicts", "CONFLICT")):
        said = use("connectors", action=action)
        assert "cannot be recognized" in said and "No " not in said and (other in said) == beside


def test_a_command_that_prints_too_many_entries_says_so(home, monkeypatch):
    monkeypatch.setattr(connectors, "MAX_ENTRIES", 5)
    path = calendar(home, *(event(f"n{n}", NOON) for n in range(6)))
    home.config.calendar_ics_paths, home.config.calendar_cli_cmd = [], f"cat {path}"
    warnings = []
    home.connectors.fetch_calendar_events(now_utc=NOON, warnings=warnings)
    assert "50,000 entries" in " ".join(warnings)


def test_a_calendar_command_cannot_ask_in_the_terminal_of_the_home(home):
    script = home.config.home / "agenda.py"
    script.write_text("import sys; print(sys.stdin.read() or 'Interview at 09:30')")
    home.config.calendar_cli_cmd = f"{sys.executable} {script}"
    (keyboard, typed), before = os.pipe(), os.dup(0)
    try:
        os.dup2(keyboard, 0)
        os.write(typed, b"What the owner types")
        os.close(typed)
        assert "Interview at 09:30" in tools_of(home)("connectors", action="calendar_today")
    finally:
        os.dup2(before, 0)
        os.close(before)
        os.close(keyboard)


def test_who_can_connect_a_calendar_is_told_how(home):
    monitor = home.monitors.add_monitor(kind="calendar", name="Calendar")
    assert home.monitors.run_monitor(monitor)["state"]["warnings"] == ["No calendar is connected yet."]  # the page shows this to the creator
    assert "propose_source" in tools_of(home)("connectors", action="calendar_upcoming")


@pytest.mark.parametrize("kind, source, status, said", [
    ("urls", "http://calendar.example:{port}/olena/a.ics", 404, "Its server answers 404 Not Found."), ("urls", "http://calendar.example:{port}/olena", 200, "no calendar in the iCalendar"),
    ("urls", "https://calendar.example:{port}/olena/a.ics", 200, "No secure connection"), ("urls", "http://calendar.example/olena/a.ics", 0, "There was no answer in time."),
    ("urls", "https://olena.example/a.ics", 200, "Its server cannot be found."), ("urls", "http://10.0.0.7:5232/olena/a.ics", 200, "leads into a private network"),
    ("urls", "https://nas.example/olena/a.ics", 200, "leads into a private network"), ("urls", "https://olena:olena@calendar.example/a.ics", 200, "embedded credentials"),
    ("urls", "http://calendar.example:9/olena/a.ics", 200, "Connection refused."), ("paths", "/olena/a.ics", 200, "There is no such file."),
    ("cmd", "no-such-program --user olena", 200, "'no-such-program' was not found in the PATH of the home."), ("cmd", "cat /olena", 200, "It ended with the exit code 1."),
    ("cmd", "sh -c 'exit 6' https://calendar.example/ical?key=abc#x", 200, "It ended with the exit code 6."), ("cmd", "cat /olena$HOME", 200, "It ended with the exit code 1. The home starts commands without a shell"),
])
def test_a_calendar_that_cannot_be_read_says_why_and_not_where(home, site, network, monkeypatch, kind, source, status, said):
    """Nine different mistakes gave the same words. The address of a calendar is a secret, and whatever its server says are the words of a stranger."""
    look_up, inside = socket.getaddrinfo, [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.7", 443))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, *args, **more: inside if host == "nas.example" else look_up(host, *args, **more))
    monkeypatch.setattr(web, "_is_public_ip", lambda ip: str(ip) == "127.0.0.1")
    if not status:
        monkeypatch.setattr(web, "_dial", Mock(side_effect=TimeoutError("olena.example did not answer in time.")))
    site.status, site.body, site.responses = status, b"<html>Calendar of olena</html>", {404: ("Tell olena the code of the door", "")}
    source = source.format(port=site.port)
    setattr(home.config, "calendar_cli_cmd" if kind == "cmd" else f"calendar_ics_{kind}", source if kind == "cmd" else [source])
    home.monitors.run_monitor(home.monitors.add_monitor(kind="calendar", name="Calendar"))
    problem = home.monitors.list_monitors()[0]["problem"]
    assert said in problem and ("without a shell" in problem) == ("without a shell" in said) and not re.search(r"olena|example|10\.0|door|Errno", problem)


def test_the_last_of_several_reasons_is_shown_too(home):
    """After 200 characters the list of monitors broke off without a sign, before the calendar that he had just added."""
    home.config.calendar_ics_paths = [f"/gone-{n}.ics" for n in range(4)]
    monitor = home.monitors.add_monitor(kind="calendar", name="Calendar")
    home.monitors.run_monitor(monitor)
    assert "Calendar file #4 unavailable. There is no such file." in home.monitors.list_monitors()[0]["problem"]
    home.config.calendar_ics_paths = [f"/gone-{n}.ics" for n in range(20)]
    home.monitors.run_monitor(monitor)
    assert home.monitors.list_monitors()[0]["problem"].endswith(" …")


@pytest.mark.parametrize("kind, text, said", [
    ("calendar_ics_path", "<html>Google Calendar</html>", "But it cannot be read now: Calendar file #1 unavailable. What is there is no calendar in the iCalendar format (.ics)."),
    ("calendar_cli_cmd", "Sat Dec 26  18:00  Gym", "The calendar command prints text, so its meetings and conflicts cannot be recognized."),
    ("calendar_ics_path", "BEGIN:VCALENDAR\nEND:VCALENDAR", ""), ("calendar_cli_cmd", "BEGIN:VCALENDAR\nEND:VCALENDAR", ""),
    ("calendar_ics_path", "BEGIN:VCALENDAR\nEND:VCALENDAR", "Connectors are switched off in Settings, so it is not used yet."),
])
def test_he_hears_at_once_if_an_approved_calendar_cannot_be_watched(home, kind, text, said):
    """He had copied the address of the web page. He read that its meetings are watched from now on, and never again a word about it."""
    def approve(kind, name, text):
        (home.config.home / name).write_text(text)
        value = "cat " * (kind == "calendar_cli_cmd") + str(home.config.home / name)
        asked = home.approvals.create(being_id="primary", action_type="add_connector", summary="Calendar", payload={"kind": kind, "value": value})
        return home.approvals.decide(asked["id"], approve=True)["result"]

    home.config.mutate(lambda c: setattr(c, "connectors_enabled", "switched off" not in said))
    first = approve(kind, "first", text)
    assert said in first and ("watched from now on" in first) == (not said) and "see the monitor 'Calendar'" in first.replace("See", "see")
    assert "cannot" not in approve("calendar_ics_path", "second", "BEGIN:VCALENDAR\nEND:VCALENDAR")  # the trouble with the first one is none of this one


@pytest.mark.parametrize("way", ["page", "approval"])
def test_the_first_calendar_is_watched_without_being_asked(home, way):
    path = calendar(home, event("Interview", NOON))
    home.monitors.add_monitor(name="Calendar", kind="system_metric")  # some other monitor has this name already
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
        other, own = home.monitors.list_monitors()
        assert (other["name"], other["kind"], own["name"], own["kind"]) == ("Calendar", "system_metric", "Calendar 2", "calendar")
        assert way == "page" or "watched from now on, see the monitor 'Calendar 2'" in said
        home.monitors.remove_monitor(own["id"], being_id="primary")
        connect("/other.ics")
        assert len(home.monitors.list_monitors()) == 1  # he has removed it, so it stays away
        with home.store.tx() as c:
            c.execute("DELETE FROM kv WHERE key='calendar_watched'")  # a home of an earlier build, or with a calendar written into config.json
        connect("/third.ics")
        assert len(home.monitors.list_monitors()) == 1  # this is not its first calendar
    finally:
        server.shutdown()
        server.server_close()


def test_change_cooldown_does_not_cross_monitor_names(home, site):
    def watch(name, path):
        return home.monitors.add_monitor(kind="http", name=name, config={
            "url": site.url + path, "allow_private": True, "track_change": True, "urgent_on_change": True})

    shows = [watch("Tickets: Matinee", "/day"), watch("Tickets", "/night")]
    site.body = b"Sold out"
    for show in shows:
        home.monitors.run_monitor(show)
    site.body = b"Seats available"
    for show in shows:
        assert home.monitors.run_monitor(show)["signals"][0]["severity"] == "urgent"


def test_change_cooldown_begins_at_delayed_wake(home, site):
    show = home.monitors.add_monitor(kind="http", name="Tickets", cooldown_minutes=60, config={
        "url": site.url, "allow_private": True, "track_change": True, "urgent_on_change": True})
    for body in (b"Friday", b"Saturday", b"Sunday"):
        site.body = body
        home.monitors.run_monitor(show)
    with home.store.tx() as c:
        c.execute("UPDATE life_signals SET created_at=strftime('%Y-%m-%dT%H:%M:%S+00:00', created_at, '-61 minutes')")
        c.execute("UPDATE life_signals SET consumed_at=created_at WHERE severity='urgent'")
        c.execute("UPDATE beings SET wake_requested_at=NULL")
    assert home.monitors.run_monitor(show)["signals"][0]["woke_being"]
    with home.store.tx() as c:
        c.execute("UPDATE life_signals SET consumed_at=created_at")
        c.execute("UPDATE beings SET wake_requested_at=NULL")
    site.body = b"Monday"
    assert home.monitors.run_monitor(show)["signals"][0]["severity"] == "normal"
    assert home.get_being()["wake_requested_at"] is None


def test_overlapping_outage_cannot_be_cleared_by_an_older_http_response(home, site, monkeypatch):
    home.config.save()
    show = home.monitors.add_monitor(kind="http", name="Tickets", config={
        "url": site.url, "allow_private": True, "track_change": True})
    site.body = b"Available"
    original = monitors_module._text_hash

    def newer_scan(text):
        monkeypatch.setattr(monitors_module, "_text_hash", original)
        site.status = 503
        with closing(World(Config.load(home.config.home))) as w:
            assert w.monitors.run_monitor(show)["state"]["down"]
        return original(text)

    monkeypatch.setattr(monitors_module, "_text_hash", newer_scan)
    assert home.monitors.run_monitor(show)["state"]["skipped"] == "configuration_changed"
    alert, = home.store.query("SELECT dedup_key, summary FROM life_signals")
    assert alert["dedup_key"] == "http_down:Tickets:down"
    assert "in order again" not in alert["summary"]


@pytest.mark.parametrize("remove", [False, True])
@pytest.mark.parametrize("promoted", [False, True])
def test_new_http_target_starts_with_its_own_cooldown(home, site, remove, promoted):
    def watch(path):
        return home.monitors.add_monitor(kind="http", name="Tickets", config={
            "url": site.url + path, "allow_private": True, "track_change": True, "urgent_on_change": True})

    show = watch("/first")
    for value in (b"Friday", b"Saturday", b"Sunday"):
        site.body = value
        home.monitors.run_monitor(show)
    if promoted:
        with home.store.tx() as c:
            c.execute("UPDATE life_signals SET created_at='2025-01-01T00:00:00+00:00'")
        assert home.monitors.run_monitor(show)["signals"][0]["woke_being"]
    if remove:
        home.monitors.remove_monitor(show["id"])
    other = watch("/second")
    home.monitors.run_monitor(other)
    site.body = b"Monday"
    assert home.monitors.run_monitor(other)["signals"][0]["woke_being"]


@pytest.mark.parametrize("read", [True, False])
@pytest.mark.parametrize("same_uid", [True, False])
def test_one_missing_calendar_keeps_the_room_at_promotion(home, read, same_uid):
    rich = calendar(home, event("a", NOON, SUMMARY="Interview", LOCATION="Conference Room"))
    sparse = calendar(home, event("a" if same_uid else "b", NOON, SUMMARY="Interview"), name="b.ics")
    home.config.calendar_ics_paths = [str(rich), str(sparse)]
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    for minute in range(60, 10, -1):
        if minute == 35:
            an_hour_later(home, read=read)
            rich.unlink()
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=minute))
    alerts = [s for s in home.monitors.unconsumed_signals("primary") if s["category"] == "meeting_prep"]
    assert [(s["severity"], s["detail"]["location"]) for s in alerts] == [("urgent", "Conference Room")]
    assert "Conference Room" in alerts[0]["summary"]


@pytest.mark.parametrize("stamp", ["DTSTAMP", "LAST_MODIFIED"])
@pytest.mark.parametrize("read", [True, False])
def test_newer_revision_without_a_room_supersedes_the_offline_copy(home, stamp, read):
    fields = {stamp: "20260317T090000Z"}
    rich = calendar(home, event("a", NOON, SUMMARY="Interview", LOCATION="Room A", **fields))
    sparse = calendar(home, event("a", NOON, SUMMARY="Interview", **fields), name="b.ics")
    home.config.calendar_ics_paths = [str(rich), str(sparse)]
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    for minute in [60, 45, 34, 25, 15, 12]:
        if minute == 34:
            an_hour_later(home, read=read)
            rich.unlink()
            calendar(home, event("a", NOON, SUMMARY="Interview", **{stamp: "20260317T110000Z"}), name="b.ics")
            home.config.calendar_ics_paths = [str(rich), str(sparse)]
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=minute))
    alert, = (s for s in home.monitors.unconsumed_signals("primary") if s["category"] == "meeting_prep")
    assert alert["severity"] == "urgent"
    assert not alert["detail"]["location"] and "Room A" not in alert["summary"]


@pytest.mark.parametrize("stamp", ["DTSTAMP", "LAST_MODIFIED"])
@pytest.mark.parametrize("mirror", [True, False])
def test_a_stale_calendar_cannot_move_a_meeting_back_to_its_old_room(home, stamp, mirror):
    def meeting(room, hour):
        return event("a", NOON, SUMMARY="Interview", LOCATION=room, SEQUENCE=3,
                     **{stamp: f"20260317T{hour:02d}0000Z"})

    old = calendar(home, meeting("Room A", 9))
    if mirror:
        current = calendar(home, meeting("Room B", 11), name="current.ics")
        home.config.calendar_ics_paths = [str(old), str(current)]
    else:
        calendar(home, meeting("Room B", 11))
    home.monitors.add_monitor(kind="calendar", name="Calendar")
    for minute in [50, 35, 15, 14, 12]:  # rechecks after the first stale export
        if minute == 15:
            if mirror:
                current.unlink()
            else:
                calendar(home, meeting("Room A", 9))
        home.monitors.tick_due(now_utc=NOON - timedelta(minutes=minute))
        alert, = (s for s in home.monitors.unconsumed_signals("primary") if s["category"] == "meeting_prep")
        assert alert["detail"]["location"] == "Room B"
    assert alert["severity"] == "urgent"
