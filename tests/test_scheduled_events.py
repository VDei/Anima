"""Tests for scheduled events, wake clamping, quiet-check caps, and display status semantics.

All test data is synthetic.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from anima.core.scheduled_events import ScheduledEventManager
from anima.store import Store, utc_now


def _make_store(tmp_path: Path) -> Store:
    store = Store(tmp_path / "anima.db")
    with store.tx() as c:
        c.execute(
            "INSERT INTO beings (id, name, status, created_at, model, identity, state) "
            "VALUES ('primary', 'Mira', 'sleeping', ?, 'test:mock', '{}', '{}')",
            (utc_now(),),
        )
    return store


def test_clamp_next_wake_at_respects_lead_window(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    sem = ScheduledEventManager(store)
    now = datetime(2025, 6, 15, 12, 0, tzinfo=timezone.utc)

    sem.upsert_event(
        "primary",
        "evt-1",
        title="Weekly standup",
        starts_at="2025-06-15T13:00:00Z",
        ends_at="2025-06-15T13:30:00Z",
        lead_minutes=5,
    )
    proposed = (now + timedelta(hours=4)).isoformat().replace("+00:00", "Z")
    assert sem.clamp_next_wake_at("primary", proposed, now=now) == "2025-06-15T12:55:00Z"
    assert sem.display_status("primary", active=False, now=now) == "sleeping"
    assert sem.display_status("primary", active=False, now=datetime(2025, 6, 15, 12, 56, tzinfo=timezone.utc)) == "event_waiting"
    assert sem.display_status("primary", active=True, now=datetime(2025, 6, 15, 12, 56, tzinfo=timezone.utc)) == "active"


def test_quiet_check_cap_reschedule_and_safe_cancel(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    sem = ScheduledEventManager(store)

    sem.upsert_event(
        "primary",
        "evt-2",
        title="Design review",
        starts_at="2025-06-15T15:00:00Z",
        ends_at="2025-06-15T16:00:00Z",
    )
    assert sem.record_quiet_check("primary", "evt-2")["cap_reached"] is False
    assert sem.record_quiet_check("primary", "evt-2")["cap_reached"] is True

    # Rescheduling resets quiet check count
    resch = sem.upsert_event(
        "primary",
        "evt-2",
        title="Design review",
        starts_at="2025-06-15T17:00:00Z",
        ends_at="2025-06-15T18:00:00Z",
    )
    assert resch["rescheduled"] is True and resch["event"]["quiet_checks"] == 0

    # Cancelling an already-ended event marks it 'ended', not 'cancelled'
    after_end = datetime(2025, 6, 15, 19, 0, tzinfo=timezone.utc)
    ended = sem.cancel_event("primary", "evt-2", now=after_end)
    assert ended["ok"] and ended["already_ended"] is True
    assert ended["event"]["status"] == "ended"
