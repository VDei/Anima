"""Opt-in, zero-migration scheduled events manager with wake clamping and quiet-check caps.

Prevents `sleep()` from overshooting upcoming meetings/events, avoids spammy polling
when waiting in a quiet room, prevents falsely marking ended events as cancelled on
reschedules, and exposes clear display status semantics (`event_waiting` vs `sleeping`).
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from ..store import Store, utc_now

DEFAULT_LEAD_MINUTES = 5
MAX_QUIET_CHECKS_PER_EVENT = 2
MAX_EVENTS_STORED = 200
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _parse_utc(raw: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(raw or "").strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clean(raw: Any, max_chars: int = 160) -> str:
    val = re.sub(r"\s+", " ", _CTRL_RE.sub("", str(raw or ""))).strip()
    return val[:max_chars]


class ScheduledEventManager:
    """KV-backed scheduled event tracker (`scheduled_events:<being_id>`)."""

    def __init__(self, store: Store) -> None:
        self.store = store

    @staticmethod
    def _kv_key(being_id: str) -> str:
        return f"scheduled_events:{being_id}"

    def _load(self, conn: Any, being_id: str) -> dict[str, dict[str, Any]]:
        row = conn.execute("SELECT value FROM kv WHERE key = ?", (self._kv_key(being_id),)).fetchone()
        if not row or not row["value"]:
            return {}
        try:
            data = json.loads(row["value"])
            return data if isinstance(data, dict) else {}
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}

    def _save(self, conn: Any, being_id: str, events: dict[str, dict[str, Any]]) -> None:
        if len(events) > MAX_EVENTS_STORED:
            ordered = sorted(events.items(), key=lambda kv: str(kv[1].get("starts_at") or ""))
            events = dict(ordered[-MAX_EVENTS_STORED:])
        conn.execute(
            "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (self._kv_key(being_id), json.dumps(events, ensure_ascii=False), utc_now()),
        )

    def upsert_event(
        self,
        being_id: str,
        event_id: str,
        *,
        title: str,
        starts_at: str,
        ends_at: str = "",
        lead_minutes: int = DEFAULT_LEAD_MINUTES,
        channel: str = "",
    ) -> dict[str, Any]:
        eid = _clean(event_id, 80)
        start_dt = _parse_utc(starts_at)
        if not eid or len(str(event_id).strip()) > 80 or start_dt is None or start_dt.year in (1, 9999):
            return {"ok": False, "error": "event_id_and_valid_starts_at_required"}
        end_dt = _parse_utc(ends_at) if ends_at else (start_dt + timedelta(hours=1))
        if end_dt is None or end_dt <= start_dt:
            return {"ok": False, "error": "invalid_event_end"}
        try:
            lead = max(0, min(120, int(lead_minutes)))
        except (ValueError, TypeError, OverflowError):
            return {"ok": False, "error": "invalid_lead_minutes"}

        with self.store.tx() as c:
            events = self._load(c, being_id)
            prev = events.get(eid) or {}
            if not prev and len(events) >= MAX_EVENTS_STORED:
                expired = [i for i, ev in events.items() if ev["status"] != "scheduled" or ev["ends_at"] <= _iso_utc(datetime.now(timezone.utc))]
                if not expired:
                    return {"ok": False, "error": "event_limit_reached"}
                del events[expired[0]]
            rescheduled = bool(prev) and (
                prev.get("starts_at") != _iso_utc(start_dt) or prev.get("lead_minutes") != lead
                or prev.get("status") != "scheduled"
            )
            entry = {
                "id": eid,
                "title": _clean(title, 160) or eid,
                "starts_at": _iso_utc(start_dt),
                "ends_at": _iso_utc(end_dt),
                "lead_minutes": lead,
                "channel": _clean(channel, 40),
                "status": "scheduled",
                "revision": int(prev.get("revision", 0)) + int(not prev or rescheduled),
                "quiet_checks": 0 if rescheduled else int(prev.get("quiet_checks") or 0),
                "updated_at": utc_now(),
            }
            events[eid] = entry
            self._save(c, being_id, events)
        return {"ok": True, "rescheduled": rescheduled, "event": entry}

    def cancel_event(self, being_id: str, event_id: str, *, now: datetime | None = None) -> dict[str, Any]:
        """Cancel an upcoming event; never falsely marks an already-ended event as cancelled."""
        eid = _clean(event_id, 80)
        now_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with self.store.tx() as c:
            events = self._load(c, being_id)
            ev = events.get(eid)
            if not ev:
                return {"ok": False, "error": "event_not_found", "event_id": eid}
            end_dt = _parse_utc(ev.get("ends_at"))
            if end_dt and end_dt <= now_dt:
                ev["status"] = "ended"
                ev["updated_at"] = _iso_utc(now_dt)
                self._save(c, being_id, events)
                return {"ok": True, "already_ended": True, "event": dict(ev)}
            ev["status"] = "cancelled"
            ev["updated_at"] = _iso_utc(now_dt)
            self._save(c, being_id, events)
        return {"ok": True, "already_ended": False, "event": dict(ev)}

    def list_events(self, being_id: str, *, include_cancelled: bool = False) -> list[dict[str, Any]]:
        with self.store.tx() as c:
            items = list(self._load(c, being_id).values())
        if not include_cancelled:
            items = [e for e in items if e.get("status") != "cancelled"]
        items.sort(key=lambda e: str(e.get("starts_at") or ""))
        return items

    def record_quiet_check(
        self,
        being_id: str,
        event_id: str,
        *,
        max_checks: int = MAX_QUIET_CHECKS_PER_EVENT,
    ) -> dict[str, Any]:
        """Increment quiet waiting checks for an event; returns `cap_reached=True` at limit."""
        eid = _clean(event_id, 80)
        limit = max(1, int(max_checks))
        with self.store.tx() as c:
            events = self._load(c, being_id)
            ev = events.get(eid)
            if not ev:
                return {"ok": False, "error": "event_not_found", "cap_reached": True}
            if ev["status"] != "scheduled":
                return {"ok": False, "error": "event_not_scheduled", "cap_reached": True}
            checks = min(limit, int(ev.get("quiet_checks") or 0) + 1)
            ev["quiet_checks"] = checks
            ev["updated_at"] = utc_now()
            self._save(c, being_id, events)
        return {"ok": True, "quiet_checks": checks, "cap_reached": checks >= limit}

    def clamp_next_wake_at(
        self,
        being_id: str,
        proposed_wake_at: str,
        *,
        now: datetime | None = None,
    ) -> str:
        """Clamp a proposed sleep wake time so it does not overshoot an upcoming event lead window."""
        prop_dt = _parse_utc(proposed_wake_at)
        now_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        if prop_dt is None:
            return str(proposed_wake_at or "")
        earliest = prop_dt
        for ev in self.list_events(being_id):
            if ev.get("status") != "scheduled":
                continue
            start_dt = _parse_utc(ev.get("starts_at"))
            end_dt = _parse_utc(ev.get("ends_at"))
            if not start_dt or (end_dt and end_dt <= now_dt):
                continue
            lead_dt = start_dt - timedelta(minutes=int(ev.get("lead_minutes") or 0))
            checks = int(ev.get("quiet_checks") or 0)
            if checks >= MAX_QUIET_CHECKS_PER_EVENT:
                continue
            if lead_dt <= now_dt < start_dt:
                target = start_dt if checks else now_dt
            elif now_dt < lead_dt < earliest:
                target = lead_dt
            else:
                continue
            if target < earliest:
                earliest = target
        return _iso_utc(earliest)

    def wake_context(self, being_id: str, now: datetime) -> tuple[str, dict[str, str]]:
        """Return visible events and the exact schedule versions due for a check."""
        lines, due = [], {}
        for ev in self.list_events(being_id):
            start, end = _parse_utc(ev["starts_at"]), _parse_utc(ev["ends_at"])
            if ev["status"] != "scheduled" or not start or not end or end <= now:
                continue
            if len(lines) < 12:
                lines.append(f"- {ev['id']}: {ev['title']} ({ev['starts_at']} to {ev['ends_at']}, lead {ev['lead_minutes']} min)")
            if start - timedelta(minutes=ev["lead_minutes"]) <= now < start:
                due[ev["id"]] = str(ev.get("revision", 0))

        return ("## Scheduled events (UTC)\n" + "\n".join(lines) if lines else ""), due

    def finish_wake(self, being_id: str, proposed: str, due: dict[str, str], now: datetime) -> str:
        # Called inside the episode finalization transaction. A rescheduled
        # event must not inherit the check of an older version.
        if due:
            with self.store.tx() as c:
                events = self._load(c, being_id)
                for eid, revision in due.items():
                    ev = events.get(eid)
                    if ev and ev["status"] == "scheduled" and str(ev.get("revision", 0)) == revision:
                        ev["quiet_checks"] = min(MAX_QUIET_CHECKS_PER_EVENT, ev.get("quiet_checks", 0) + 1)
                        ev["updated_at"] = utc_now()
                self._save(c, being_id, events)
        clamped = self.clamp_next_wake_at(being_id, proposed, now=now)
        return datetime.fromisoformat(clamped.replace("Z", "+00:00")).isoformat(timespec="seconds")

    def display_status(self, being_id: str, *, active: bool = False, now: datetime | None = None) -> str:
        """Return clear UI/API status semantics (`active`, `event_waiting`, or `sleeping`)."""
        if active:
            return "active"
        now_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        for ev in self.list_events(being_id):
            if ev.get("status") != "scheduled":
                continue
            start_dt = _parse_utc(ev.get("starts_at"))
            end_dt = _parse_utc(ev.get("ends_at"))
            if start_dt and end_dt and (start_dt - timedelta(minutes=int(ev.get("lead_minutes") or 0))) <= now_dt < end_dt:
                return "event_waiting"
        return "sleeping"
