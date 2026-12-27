"""Sleep-active deterministic monitor engine (zero LLM calls on quiet ticks).

Runs inside `world.step_once()` even while beings are sleeping:
- `http`: service uptime, status code, latency, optional content-hash / price-change tracking
- `calendar`: schedule conflict detection and upcoming meeting-prep alerts
- `email_triage`: delegates to EmailChannel for bills/invoices and security/account alerts
- `system_metric`: pure-stdlib disk / RAM / load-average health checks (no shell needed)

Triage policy:
- `severity == 'urgent'` -> inserts into `life_signals` AND wakes the sleeping being immediately
- `severity in ('normal', 'info')` -> stores quietly in `life_signals` for the next wake or briefing
"""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import json
import logging
import math
import os
import queue
import re
import shutil
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from ..store import Store, utc_now
from ..tools.connectors import (
    DECLINED,
    PARTIAL_CALENDAR,
    RDATE_GROUP_GAP,
    STALE_REVISION,
    TEXT_ONLY_COMMAND,
    _is_public_url,
    _revision_key,
    beginning,
    calendar_address,
    detect_calendar_conflicts,
    meeting_title,
    program_hours,
    upcoming_meeting_prep,
    wrap_untrusted_external,
)
from ..tools.web import (
    NotPublicError, PublicHops, _NoRedirectHandler, _read_bounded, ascii_url, deadline_handlers, decode_text, page_charset, page_text, proxy_handlers, unpacked, visible_text,
)
from .habits import cut_short

if TYPE_CHECKING:
    from ..core.world import World

log = logging.getLogger("anima.monitors")

PAGE_SECONDS = 15.0  # for a page as a whole; the heartbeat waits for it
MAX_WATCHED_BYTES = 5_000_000  # shop pages are large
VALID_MONITOR_KINDS = ("http", "calendar", "email_triage", "system_metric")


def _http_config(cfg: dict[str, Any], *, saved: bool = False) -> dict[str, Any]:
    """Accept only explicit booleans. Recover legacy false without enabling anything."""
    checked = dict(cfg)
    for key in ("allow_private", "track_change", "urgent_on_down", "urgent_on_change"):
        if key in checked and not isinstance(checked[key], bool):
            if saved and isinstance(checked[key], str) and checked[key].strip().lower() == "false":
                checked[key] = False
            else:
                raise ValueError(f"HTTP monitor config.{key} must be a JSON boolean.")
    status = checked.get("expected_status", 200)
    if saved and isinstance(status, str) and status.strip().isdecimal():
        status = int(status)
    if type(status) is not int or not 100 <= status <= 599:
        raise ValueError("HTTP monitor expected_status must be an integer from 100 to 599.")
    return checked


def _metric_thresholds(cfg: dict[str, Any], *, saved: bool = False) -> tuple[float, float, float]:
    def threshold(key: str, default: float) -> float:
        value = cfg.get(key, default)
        if saved and isinstance(value, str):
            value = float(value)
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError(f"Monitor {key} must be a non-negative finite number.")
        return float(value)
    return threshold("disk_pct_warn", 90), threshold("mem_pct_warn", 90), threshold("load_warn", 0)


def _calendar_versions(rows: list[dict]) -> list[tuple[dict, dict]]:
    """Reconstruct missing RDATE neighbours from pre-upgrade sibling receipts."""
    versions = []
    groups = {}
    for row in rows:
        if row["category"] not in ("meeting_prep", "calendar_conflict"):
            continue
        detail = row.get("_before_scan") or json.loads(row["detail"])
        versions.append((row, detail))
        events = (detail,) if row["category"] == "meeting_prep" else (detail["event_a"], detail["event_b"])
        for event in events:
            if (event.get("extra_starts") or event.get("recurrence_id") or not event.get("uid")
                    or ("series_slot" in event and not str(event["series_slot"]).startswith("date:"))):
                continue
            key = (event["uid"], event.get("sequence"), event.get("revision_time"))
            groups.setdefault(key, []).append(event)
    for events in groups.values():
        dated = [(int(datetime.fromisoformat(event["start"]).timestamp()), event) for event in events]
        times = sorted({t for t, _ in dated})
        indices = {t: i for i, t in enumerate(times)}
        for stamp, event in dated:
            i = indices[stamp]
            begin = max(0, min(i - 16, len(times) - 33))
            event["extra_starts"] = times[begin:begin + 33]
    return versions


def _meetings_in(entry: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Titles and times of a meeting, or of the two that overlap. A copy in another calendar has the same, but an ID of its own."""
    return sorted((ev["title"], ev["start"], ev["end"]) for ev in ((entry["event_a"], entry["event_b"]) if "event_a" in entry else (entry,)))


def _same_explicit_date(before: dict, after: dict) -> bool:
    """Match edited RDATEs once each, preserving unchanged instants first.

    Explicit dates have no individual ID. With equal numbers of additions
    and removals, match by time order. Otherwise use the ordered subset with
    the least total displacement. Both windows are bounded by the parser.
    """
    old = int(datetime.fromisoformat(before["start"]).timestamp())
    new = int(datetime.fromisoformat(after["start"]).timestamp())
    first = set(before.get("extra_starts") or [old])
    second = set(after.get("extra_starts") or [new])
    if old in second or new in first:
        return False
    left, right = sorted(first - second), sorted(second - first)
    if not left or not right:
        return False

    # A distant insertion and removal must not steal a local edit just
    # because the overall count is unchanged. Match nearby edits first.
    group = {}
    previous = None
    for stamp in sorted(left + right):
        if previous is None or stamp - previous > RDATE_GROUP_GAP:
            anchor = stamp
        group[stamp] = anchor
        previous = stamp
    paired = {group[t] for t in left} & {group[t] for t in right}
    if group[old] in paired or group[new] in paired:
        if group[old] != group[new]:
            return False
        groups = {group[old]}
    else:
        groups = set(group.values()) - paired
    left = [t for t in left if group[t] in groups]
    right = [t for t in right if group[t] in groups]

    def ranks(event, times, target, candidates):
        # Remove unchanged dates and unrelated groups before comparing
        # ranks. The current format counts dates outside the window. Old
        # receipts recorded only the absolute position and total size.
        slot = event.get("series_slot") or ""
        prefix = suffix = 0
        window = re.fullmatch(r"date:window:([0-9]+)/([0-9]+)", slot)
        legacy = re.fullmatch(r"date:([0-9]+)/([0-9]+)", slot)
        if window:
            prefix, suffix = map(int, window.groups())
        elif legacy:
            position, total = map(int, legacy.groups())
            prefix = max(0, position - sorted(times).index(target))
            suffix = max(0, total - prefix - len(times))
            if min(candidates) - min(times) > RDATE_GROUP_GAP:
                prefix = 0
            if max(times) - max(candidates) > RDATE_GROUP_GAP:
                suffix = 0
        return prefix + candidates.index(target), prefix + len(candidates) + suffix

    i, n = ranks(before, first, old, left)
    j, m = ranks(after, second, new, right)
    if n > len(left) or m > len(right):
        if n == m:
            return i == j
        if n > m:
            left, right = right, left
            old, new, i, j, n, m = new, old, j, i, m, n
        extra = m - n
        if not 0 <= j - i <= extra:
            return False
        start_a, start_b = i - left.index(old), j - right.index(new)
        begin = max(start_a, start_b)
        end = min(start_a + len(left), start_b + len(right) - extra)
        if not begin <= i < end:
            # A large insertion leaves no complete common rank window.
            # Only carry forward unambiguous mutual nearest neighbours.
            return (min(right, key=lambda t: (abs(t - old), t)) == new and
                    min(left, key=lambda t: (abs(t - new), t)) == old)
        left = left[begin - start_a:end - start_a]
        right = right[begin - start_b:end + extra - start_b]
    if len(left) == len(right):
        return (old, new) in zip(left, right)
    if len(left) > len(right):
        left, right = right, left
        old, new = new, old
    # best[i] pairs the first i starts on the shorter side with a
    # subsequence of the longer side, breaking ties by earlier date.
    best = [(0, ())] + [None] * len(left)
    for count, candidate in enumerate(right, 1):
        for i in range(min(count, len(left)), 0, -1):
            cost, chosen = best[i - 1]
            option = (cost + abs(left[i - 1] - candidate), chosen + (candidate,))
            if best[i] is None or option < best[i]:
                best[i] = option
    return (old, new) in zip(left, best[-1][1])


def _same_config(left: Any, right: Any) -> bool:
    # Python equates False with 0 and 60.0 with 60. Their validation and
    # behavior as monitor settings differ, while JSON key order never matters.
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def _same_monitor(current: dict[str, Any], requested: dict[str, Any]) -> bool:
    fields = ("being_id", "name", "kind", "enabled", "interval_minutes", "cooldown_minutes")
    return (all(current[k] == requested[k] for k in fields)
            and _same_config(current["config"], requested["config"]))


def _calendar_windows(cfg: dict[str, Any], *, saved: bool = False) -> tuple[int, int, int]:
    """Zero minutes opts out of prep or escalation. A scan needs a positive horizon."""
    def number(key: str, default: int, minimum: int = 0) -> int:
        value = cfg.get(key, default)
        if saved and isinstance(value, str) and value.strip().isdecimal():
            value = int(value)
        if type(value) is not int or value < minimum:
            raise ValueError(f"Calendar config.{key} must be an integer >= {minimum}.")
        return value

    hours, urgent = number("hours_ahead", 36, 1), number("urgent_prep_minutes", 25)
    # Who sets only the urgent one gets it: the usual 60 of the other must not cut it. Nothing is seen beyond the hours.
    return hours, number("meeting_prep_minutes", max(60, min(urgent, 60 * hours))), urgent


def _reminder_window(hours: int, prep: int, urgent: int) -> int:
    """An ordinary reminder still has a deadline when escalation is off."""
    return min(hours * 60, prep, urgent if urgent > 0 else prep)


_FIELD_RE = re.compile(r"<input\b", re.IGNORECASE)
_VALUE_RE = re.compile(r"""\svalue\s*=\s*(?:"([^"]*)|'([^']*)|([^\s>"']+))""", re.IGNORECASE)
_HIDDEN_FIELD_RE = re.compile(r"""\stype\s*=\s*["']?hidden""", re.IGNORECASE)  # it holds the token of the form


def _seen_text(markup: str) -> str:
    """The text of a page, with the captions of buttons and the values of fields, which a reader sees as well."""
    out, at = [], 0
    while (start := _FIELD_RE.search(markup, at)) and (end := markup.find(">", start.end())) >= 0:  # a pattern for the whole tag would be slow
        field = markup[start.end():end]
        value = None if _HIDDEN_FIELD_RE.search(field) else _VALUE_RE.search(field)
        out += [markup[at:start.start()], f" {value[value.lastindex]} " if value and value.lastindex else " "]
        at = end + 1
    return visible_text("".join([*out, markup[at:]]))


def _squeezed(text: str) -> str:
    """Without the blanks, for a price or word in which a tag stands: `€<b>199</b>`. And without the marks that `with_bars` puts around a raised number or
    an old price."""
    return re.sub(r"\s+|~~", "", re.sub(r"\^\(([^()]*)\)", r"\1", text))


_UNSEEN_RE = re.compile(r"[\u00ad\u034f\u180e\u200b-\u200f\u2060-\u2064\ufeff]")  # soft hyphens, blanks without a width and the like


def _stands_in(words: str, text: str) -> bool:
    """Whether a reader finds it there. `99 EUR` does not stand in `199 EUR` or `1.99 EUR`, but in `1 99 EUR` it may, where the first number is that of another cell."""
    if (wanted := _squeezed(words)) not in _squeezed(text):
        return False
    first, last = (r"(?<!\d)(?<!\d[.,'\u2019])" if wanted[:1].isdigit() else ""), (r"(?!\d)" if wanted[-1:].isdigit() else "")
    return not first and not last or bool(re.search(first + r"[\s~^()]*".join(map(re.escape, wanted)) + last, text))


def _ways(capitals: str, text: str) -> list[str]:
    """How it is written there, as words of its own: `OK` is not in `Broken`."""
    found = re.findall(r"(?<!\w)" + r"\s+".join(map(re.escape, capitals.split())) + r"(?!\w)", text, re.IGNORECASE)
    return [" ".join(one.split()) for one in found]


def _text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]


def _site(url: str) -> str:
    """The last two parts of the name in a URL. Servers that share them mostly come and go together."""
    return ".".join(url.partition("://")[2].partition("/")[0].rpartition("@")[2].partition(":")[0].lower().rstrip(".").split(".")[-2:])


def _ask_server(url: str) -> int | None:
    """2 if any answer comes, 1 if only the name is found, 0 if not even that. None for a server in the own network."""
    found = 1
    try:
        if not _is_public_url(url, raise_dns_error=True)[0]:
            return None
    except ConnectionError:
        if not urllib.request.getproxies():
            return 0
        found = 0  # but the proxy may know the name
    except ValueError:  # that cannot be a name
        return None
    parts = urllib.parse.urlsplit(url)
    root = urllib.request.Request(f"{parts.scheme}://{parts.netloc}/", method="HEAD", headers={"User-Agent": "Anima/1.0 Monitor"})
    try:  # over https, the sign-in page of a hotel cannot answer for others
        urllib.request.build_opener(_NoRedirectHandler(), *deadline_handlers(5.0, public_only=True)).open(root, timeout=5.0).close()
    except urllib.error.HTTPError as exc:
        exc.close()
    except Exception:
        return found
    return 2


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _read_linux_mem_pct() -> float | None:
    meminfo = Path("/proc/meminfo")
    if not meminfo.exists():
        return None
    try:
        vals: dict[str, int] = {}
        for ln in meminfo.read_text(encoding="utf-8", errors="replace").splitlines():
            if ":" not in ln:
                continue
            k, rest = ln.split(":", 1)
            toks = rest.strip().split()
            if toks and toks[0].isdigit():
                vals[k.strip()] = int(toks[0])
        total = vals.get("MemTotal", 0)
        avail = vals.get("MemAvailable", vals.get("MemFree", 0))
        if total > 0:
            return round((1.0 - avail / total) * 100.0, 1)
    except OSError:
        return None
    return None


class MonitorEngine:
    """Manage persistent watchers and triaged life signals."""

    def __init__(self, world: "World") -> None:
        self.world = world
        self.store: Store = world.store
        self._recent_briefing: tuple[int, float, int, dict[str, str]] | None = None

    # ---- Life Signals ----

    def triage_owner(self) -> str:
        row = self.store.query_one(
            "SELECT being_id FROM monitors WHERE enabled=1 AND kind='email_triage' "
            "AND (being_id='primary' OR triage_authorized=1) ORDER BY id LIMIT 1"
        )
        return row["being_id"] if row else "primary"

    def _can_receive_mail(self, being_id: str, detail: dict[str, Any]) -> bool:
        return being_id == "primary" or (
            being_id == self.triage_owner()
            and bool(detail.get("sender_address"))
            and detail.get("mailbox") == self.world.email_channel.mailbox_key()
            and not self.world.email_channel.is_creator_address(detail["sender_address"])
        )

    def _prompt_disabled(self, category: str, detail: dict[str, Any]) -> bool:
        cfg = self.world.config
        if category == "life_checkin":
            return not (cfg.life_partner_mode and cfg.life_checkin_enabled)
        if category == "briefing" and not detail.get("manual"):
            return not (cfg.life_partner_mode and cfg.morning_briefing_enabled)
        return False

    @staticmethod
    def _includes_calendar(summary: str, detail: dict[str, Any]) -> bool:
        # Legacy briefings lack a separate version without connector content.
        return bool(detail.get("without_calendar") or detail.get("calendar_events") or "\n\nCalendar" in summary)

    @staticmethod
    def _briefing_base(detail: dict[str, Any]) -> str:
        base = detail.get("without_calendar") or f"Morning Briefing Context ({detail.get('day', '')})"
        # Earlier snapshots also embedded a stale count of pending alerts.
        return re.sub(r"\n\nQueued Life Signals & Alerts: [^\n]*", "", base, count=1)

    def _calendar_revoked(self, detail: dict[str, Any]) -> bool:
        if not self.world.config.connectors_enabled:
            return True
        current = self.world.connectors.calendar_source_ids()
        if "calendar_sources" not in detail:
            # Old snapshots do not identify their individual feeds.
            return not current
        return not set(detail["calendar_sources"]).issubset(current)

    def remember_briefing(self, signal_id: int, generation: int, stamp: dict[str, str]) -> None:
        """Reuse only a committed, immediate external read for its own briefing."""
        receipt = (signal_id, time.monotonic(), generation, dict(stamp))
        self.store.after_commit(lambda: setattr(self, "_recent_briefing", receipt))

    def refresh_calendar_before_wake(self, being_id: str) -> None:
        """Recheck delayed work even when no calendar monitor is due."""
        cfg = self.world.config
        if not cfg.connectors_enabled:
            return
        self._upgrade_calendar_keys(being_id)
        rows = self.store.query(
            "SELECT id, category, summary, detail FROM life_signals WHERE being_id=? AND consumed_at IS NULL "
            "AND (category='briefing' OR dedup_key LIKE 'cal_prep:%' OR dedup_key LIKE 'cal_conflict:%')",
            (being_id,),
        )
        now = datetime.now(timezone.utc)
        through = None
        for row in rows:
            detail = json.loads(row["detail"])
            if row["category"] == "briefing":
                if self._includes_calendar(row["summary"], detail):
                    through = max(through or now, now + timedelta(hours=24))
                continue
            events = (detail["event_a"], detail["event_b"]) if row["category"] == "calendar_conflict" else (detail,)
            for event in events:
                # The scan end is exclusive. A monitor can cover more than
                # the 24-hour briefing, including both sides of a conflict.
                start = _parse_iso(event["start"]) or now
                through = max(through or now, start + timedelta(seconds=1))
        if through is None:
            return
        horizon = max(24, math.ceil((through - now).total_seconds() / 3600))
        # The direct read reconciles existing work only. Its callback defers
        # changes to reserved prompts until we recheck under the wake lock.
        connectors = self.world.connectors
        recent, self._recent_briefing = self._recent_briefing, None
        if (recent and len(rows) == 1 and recent[0] == rows[0]["id"] and not cfg.calendar_ics_paths
                and time.monotonic() - recent[1] < 5 and recent[2] == self.store.kv_get("pause_generation", 0)
                and detail.get("calendar_sources") == connectors.calendar_source_ids()
                and connectors.calendar_read_current(recent[3])):
            return
        previous = {"digest": self.store.kv_get("calendar_snapshot")}
        try:
            connectors.fetch_calendar_events(hours_ahead=horizon, hours_behind=0, now_utc=now)
        except (OSError, ValueError, OverflowError, RuntimeError) as exc:
            log.warning("Calendar refresh unavailable before wake: %s", exc)
            self.reconcile_calendar_read([], [], ["Calendar unavailable. The schedule could not be verified."],
                                         now, now + timedelta(hours=24), previous)
        cfg.refresh()
        self.dismiss_disabled_prompts(locked_being=being_id)

    def briefing_cooldown(self, being_id: str, now: datetime) -> bool:
        # A long pause or retry can separate queueing from delivery. Avoid
        # prompting twice, including after a restart. Withdrawn rows have
        # a consumption time but no episode.
        cutoff = (now.astimezone(timezone.utc) - timedelta(hours=4)).isoformat(timespec="seconds")
        if self.store.query_one(
            "SELECT 1 FROM life_signals WHERE being_id=? AND category='briefing' "
            "AND (consumed_at IS NULL OR (episode_id IS NOT NULL AND consumed_at BETWEEN ? AND ?)) LIMIT 1",
            (being_id, cutoff, (now.astimezone(timezone.utc) + timedelta(minutes=2)).isoformat(timespec="seconds")),  # not from a clock that ran fast
        ):
            return True
        for key in ("last_briefing_at", "last_manual_briefing_at"):
            queued = _parse_iso(self.store.kv_get(f"{key}:{being_id}"))
            if queued and timedelta(minutes=-2) < now - queued < timedelta(hours=4):
                return True
        return False

    def dismiss_disabled_prompts(
        self, *, locked_being: str | None = None, before_calendar_refresh: bool = False,
    ) -> None:
        """Retire automatic work only. Never interrupt a live wake."""
        if locked_being:
            self.apply_deferred_scans(locked_being)
        rows = self.store.query(
            "SELECT id, being_id, category, detail, episode_id, dedup_key, created_at, summary FROM life_signals "
            "WHERE consumed_at IS NULL AND (episode_id IS NULL OR being_id=?) "
            "AND (category IN ('briefing','life_checkin','meeting_prep','calendar_conflict') "
            "OR dedup_key LIKE 'email:%') ORDER BY id DESC", (locked_being,),
        )
        now = datetime.now(timezone.utc)
        cfg = self.world.config
        pending = []
        checkins = set()
        for row in rows:
            category = row["category"]
            needed = {"cal_prep": {"start"}, "cal_conflict": {"event_a", "event_b"}}.get(row["dedup_key"].partition(":")[0], set())
            try:
                detail = json.loads(row["detail"])
                if not isinstance(detail, dict) or not needed <= detail.keys():
                    raise ValueError
            except (ValueError, TypeError):
                if needed:  # a reminder that can no longer be checked against the calendar
                    pending.append(row)
                    continue
                detail, row["detail"] = {}, "{}"
                with self.store.tx() as c:  # its text is intact and still arrives
                    c.execute("UPDATE life_signals SET detail='{}' WHERE id=?", (row["id"],))
            retire = self._prompt_disabled(category, detail)
            if category == "life_checkin":
                bid = row["being_id"]
                last = self.store.query_one(
                    "SELECT id, created_at FROM messages WHERE (sender_type='creator' AND recipient_id=?) "
                    "OR (sender_id=? AND recipient_type='creator') ORDER BY id DESC LIMIT 1", (bid, bid),
                )
                # IDs cover messages arriving within the same second. Older
                # queues have only their creation timestamp.
                sent = None
                if last:
                    prior = detail.get("last_message_id")
                    retire |= last["id"] > prior if prior is not None else last["created_at"] >= row["created_at"]
                    threshold = max(4.0, float(cfg.life_checkin_min_hours or 18.0))
                    sent = _parse_iso(last["created_at"])
                    if sent and detail.get("min_hours") != threshold:
                        retire |= (now - sent).total_seconds() < threshold * 3600
                retire |= (self.world.habits.is_quiet_hours(bid) or self.briefing_cooldown(bid, now)
                           or self.world.proactive.upcoming_briefing(bid, now))
                if not retire and last and row["dedup_key"] == "life_checkin":
                    # Older releases could queue a duplicate after downtime.
                    retire = bid in checkins
                    checkins.add(bid)
                # Keep the existing wake/backoff, but refresh elapsed hours
                # after downtime before the first turn can consume the prompt.
                if (not retire and last and sent and "hours_idle" in detail
                        and row["dedup_key"] == "life_checkin"):
                    idle = max(0, (now - sent).total_seconds() / 3600)
                    if int(idle) != int(detail["hours_idle"]):
                        detail["hours_idle"] = math.floor(idle * 10) / 10
                        row["refresh_checkin"] = (
                            f"Gentle life check-in ({int(idle)}h since last exchange)",
                            re.sub(r"^It has been ~\d+ hours", f"It has been ~{int(idle)} hours", row["summary"]),
                            json.dumps(detail),
                        )
                        pending.append(row)
            elif category == "briefing" and not retire:
                schedule = [cfg.morning_briefing_time, cfg.user_timezone]
                today = now.astimezone(cfg.get_timezone()).date().isoformat()
                if not detail.get("manual") and str(detail.get("day") or today) < today:
                    retire = True
                elif not detail.get("manual") and detail.get("schedule", schedule) != schedule:
                    retire = True
                elif self._includes_calendar(row["summary"], detail) and self._calendar_revoked(detail):
                    row["replacement"] = self._briefing_base(detail)
                    if cfg.connectors_enabled:
                        # The heartbeat scrubs old data before its scan. Leave
                        # the non-calendar sections available for that rebuild.
                        row["calendar_detail"] = dict(calendar_events=0, calendar_conflicts=0,
                                                      without_calendar=row["replacement"], calendar_sources=[])
                    retire = True
            elif row["dedup_key"].startswith(("cal_prep:", "cal_conflict:")):
                events = [detail] if category == "meeting_prep" else [detail["event_a"], detail["event_b"]]
                retire = self._calendar_revoked(detail)
                if retire:
                    row["rescan_calendar"] = True  # a quick re-enable can still precede the meeting
                # A rescheduled event may outlive its original slot. Keep
                # that slot for the imminent pre-wake reconciliation. If
                # housekeeping expires it instead, make the next scan due
                # immediately, even after a pause or daemon restart.
                # Prep ends at the meeting's start. A conflict stays
                # relevant throughout the actual overlap.
                start = _parse_iso(detail.get("start")) if category == "meeting_prep" else None
                elapsed = (start is not None and start < now) or any(
                    end is not None and end <= now for end in (_parse_iso(event.get("end")) for event in events)
                )
                if elapsed and not retire and not (before_calendar_refresh and row["being_id"] == locked_being):
                    retire = True
                    row["rescan_calendar"] = True
            elif row["dedup_key"].startswith("email:"):
                retire = not cfg.email_triage_enabled
                if not retire and not self._can_receive_mail(row["being_id"], detail):
                    row["return_mail"] = True
                    retire = True
            if retire:
                if category == "briefing" and not detail.get("manual"):
                    row["reschedule"] = detail.get("queued_at")
                pending.append(row)
        self._dismiss_pending(pending, locked_being=locked_being)

    def _dismiss_pending(
        self, pending: list[dict[str, Any]], *, locked_being: str | None = None,
    ) -> None:
        if not pending:
            return
        now = utc_now()
        with self.store.tx() as c:
            # Only the holder of the being's wake lock can abandon a saved
            # first prompt. No model response or tool action has occurred yet.
            reserved = {r["episode_id"] for r in pending if r["being_id"] == locked_being and r["episode_id"] is not None}
            for eid in reserved:
                retired = c.execute(
                    "UPDATE episodes SET status='failed', ended_at=?, summary='Signal withdrawn before delivery' "
                    "WHERE id=? AND being_id=? AND status='running' AND steps=0", (now, eid, locked_being),
                )
                if not retired.rowcount:
                    continue
                c.execute("UPDATE messages SET read_at=NULL, read_episode_id=NULL WHERE read_episode_id=?", (eid,))
                c.execute("UPDATE life_signals SET episode_id=NULL WHERE episode_id=? AND consumed_at IS NULL", (eid,))
                b_row = c.execute("SELECT state FROM beings WHERE id=?", (locked_being,)).fetchone()
                if b_row is not None:
                    try:
                        state = json.loads(b_row["state"] or "{}")
                    except Exception:
                        state = {}
                    state["active_episode_id"] = None
                    c.execute(
                        "UPDATE beings SET status='sleeping', state=?, wake_requested_at=COALESCE(wake_requested_at, ?) WHERE id=?",
                        (json.dumps(state), now, locked_being),
                    )
            affected = set()
            rescan = set()
            for row in pending:
                if "refresh_checkin" in row:
                    c.execute(
                        "UPDATE life_signals SET title=?, summary=?, detail=? "
                        "WHERE id=? AND consumed_at IS NULL AND episode_id IS NULL",
                        (*row["refresh_checkin"], row["id"]),
                    )
                    continue
                if row.get("return_mail"):
                    # Revoke an undelivered delegation without losing the bill.
                    changed = c.execute(
                        "SELECT severity FROM life_signals WHERE id=? AND being_id=? AND consumed_at IS NULL AND episode_id IS NULL",
                        (row["id"], row["being_id"]),
                    ).fetchone()
                    if changed:
                        c.execute("UPDATE life_signals SET being_id='primary' WHERE id=?", (row["id"],))
                        affected.add(row["being_id"])
                        if changed["severity"] == "urgent":
                            c.execute("UPDATE beings SET wake_requested_at=COALESCE(wake_requested_at, ?) "
                                      "WHERE id='primary'", (now,))
                    continue
                if "replacement" in row:
                    detail = json.loads(row["detail"])
                    detail.update(row.get("calendar_detail", dict(
                        calendar_events=0, calendar_conflicts=0, without_calendar="", calendar_sources=[],
                    )))
                    c.execute(
                        "UPDATE life_signals SET summary=?, detail=? WHERE id=? AND consumed_at IS NULL AND episode_id IS NULL",
                        (row["replacement"], json.dumps(detail), row["id"]),
                    )
                    continue
                changed = c.execute(
                    "UPDATE life_signals SET consumed_at=?, dedup_key='' WHERE id=? AND consumed_at IS NULL AND episode_id IS NULL",
                    (now, row["id"]),
                )
                if changed.rowcount:
                    bid = row["being_id"]
                    affected.add(bid)
                    if row.get("rescan_calendar"):
                        rescan.add(bid)
                    if row.get("reschedule") and self.store.kv_get(f"last_briefing_at:{bid}") == row["reschedule"]:
                        self.store.kv_set(f"last_briefing_at:{bid}", "")
                        self.store.kv_set(f"last_briefing_day:{bid}", "")
            for bid in rescan:
                self._request_calendar_scan(bid, retry_incomplete=True)
            if affected:
                self.store.after_commit(lambda: self.world.publish("home_status", {}))
            for bid in affected:
                cleared = c.execute(
                    "UPDATE beings SET wake_requested_at=NULL WHERE id=? "
                    "AND NOT EXISTS (SELECT 1 FROM messages WHERE recipient_type='being' AND recipient_id=? "
                    "AND read_at IS NULL AND requests_wake=1) "
                    "AND NOT EXISTS (SELECT 1 FROM life_signals WHERE being_id=? AND severity='urgent' AND consumed_at IS NULL) "
                    "AND NOT EXISTS (SELECT 1 FROM episodes WHERE being_id=? AND status='running')",
                    (bid, bid, bid, bid),
                )
                if cleared.rowcount:
                    retry_key = f"signal_retry:{bid}"
                    prior = self.store.kv_get(retry_key)
                    if prior:
                        c.execute(
                            "UPDATE beings SET next_wake_at=? WHERE id=? AND next_wake_at=?",
                            (prior["scheduled"], bid, prior["retry_at"]),
                        )
                        c.execute("DELETE FROM kv WHERE key=?", (retry_key,))

    def record_signal(
        self,
        *,
        being_id: str,
        category: str,
        severity: str,
        title: str,
        summary: str,
        detail: dict[str, Any] | None = None,
        dedup_key: str = "",
        cooldown_minutes: int = 60,
        wake_if_urgent: bool = True,
        checkpoint: dict[str, str] | None = None,
        still_current: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        sev = str(severity or "normal").strip().lower()
        if sev not in ("urgent", "normal", "info"):
            sev = "normal"
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat(timespec="seconds")

        clean_title = str(title or "").replace("\r", " ").replace("\n", " ").strip()[:200]
        woke = False
        with self.store.tx() as c:
            if still_current and not still_current():
                return {"created": False, "deduped": False, "skipped": "configuration_changed", "woke_being": False}
            if self._prompt_disabled(category, detail or {}):
                return {"created": False, "deduped": False, "skipped": "disabled", "woke_being": False}
            if dedup_key:
                cutoff = (now_dt - timedelta(minutes=max(1, int(cooldown_minutes)))).isoformat(timespec="seconds")
                soon = (now_dt + timedelta(minutes=2)).isoformat(timespec="seconds")
                dup = self.store.query_one(
                    # The cooldown can expire while a resident is still asleep.
                    # Keep one pending reminder for a given occurrence and priority, and one alert for a given outage.
                    # Times that lie ahead are from a clock that ran fast and has been set right since.
                    "SELECT id FROM life_signals WHERE being_id = ? AND dedup_key = ? AND (created_at BETWEEN ? AND ? OR (? AND consumed_at IS NULL) "
                    "OR (? AND (consumed_at IS NULL OR consumed_at BETWEEN ? AND ?)) OR (? AND episode_id IS NOT NULL)) LIMIT 1",
                    (being_id, dedup_key[:160], cutoff, soon, dedup_key.startswith(("http_down:", "sys_metric:")),
                     category in ("meeting_prep", "calendar_conflict", "life_checkin"),
                     cutoff, soon, category in ("meeting_prep", "calendar_conflict")),  # its key changes with the meeting
                )
                if dup:
                    return {"created": False, "deduped": True, "id": int(dup["id"]), "woke_being": False}
            cur = c.execute(
                "INSERT INTO life_signals(being_id, category, severity, title, summary, detail, dedup_key, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    being_id,
                    str(category or "info")[:40],
                    sev,
                    clean_title,
                    str(summary or "")[:2800 if category == "meeting_prep" else 2000],
                    json.dumps(detail or {}, ensure_ascii=False),
                    str(dedup_key or "")[:160],
                    now,
                ),
            )
            sig_id = int(cur.lastrowid)
            if category == "metric_alert" and ":" in dedup_key:
                self._unread_alerts(being_id, dedup_key.rpartition(":")[0])
            # Checkpoints must never become visible before their signal.
            for key, value in (checkpoint or {}).items():
                self.store.kv_set(key, value)
            if sev == "urgent" and wake_if_urgent:
                c.execute(
                    "UPDATE beings SET wake_requested_at = COALESCE(wake_requested_at, ?) WHERE id = ?",
                    (now, being_id),
                )
                woke = True

        self.store.log_event(
            "life_signal",
            {"id": sig_id, "category": category, "severity": sev, "title": title[:120], "woke_being": woke},
            being_id=being_id,
        )
        event = {"id": sig_id, "being_id": being_id, "category": category, "severity": sev,
                 "title": title, "woke_being": woke}
        self.store.after_commit(lambda: self.world.publish("life_signal", event))
        return {"created": True, "deduped": False, "id": sig_id, "severity": sev, "woke_being": woke}

    def _alerts_of(self, being_id: str, kind: str, minutes: int) -> list[dict[str, Any]]:
        """What one monitor has told in the last minutes, not one whose name only begins alike, nor a clock that ran fast. `kind` is the key without its end."""
        since, soon = ((datetime.now(timezone.utc) + timedelta(minutes=by)).isoformat(timespec="seconds") for by in (-minutes, 2))
        return [row for row in self.store.query(
            "SELECT severity, detail, dedup_key FROM life_signals WHERE being_id=? AND category='metric_alert' AND created_at > ? AND created_at < ?",
            (being_id, since, soon)) if row["dedup_key"].rpartition(":")[0] == kind]

    def _unread_alerts(self, being_id: str, kind: str) -> list[dict[str, Any]]:
        """What a monitor has seen while nobody could read it, of which the last three are enough. `kind` is the key without its end."""
        rows = [row for row in self.store.query(
            "SELECT id, dedup_key FROM life_signals WHERE being_id=? AND category='metric_alert' AND consumed_at IS NULL "
            "AND episode_id IS NULL ORDER BY id DESC", (being_id,)) if row["dedup_key"].rpartition(":")[0] == kind]
        if len(rows) > 3:
            with self.store.tx() as c:
                # Retire the individual content hash, keeping the monitor's
                # cooldown until it expires or the target is replaced.
                c.executemany("UPDATE life_signals SET consumed_at=?, dedup_key=? WHERE id=? AND consumed_at IS NULL AND episode_id IS NULL",
                              [(utc_now(), f"{kind}:trimmed-{row['id']}" if kind.startswith("http_chg:") else "", row["id"])
                               for row in rows[3:]])
        return rows[:3]

    def _wake_for(
        self, being_id: str, key: str, still_current: Callable[[], bool] | None = None,
    ) -> list[dict[str, Any]]:
        """A change that has come within the cooldown of another one, and has stayed. If she has not read of it yet, it wakes her now."""
        with self.store.tx() as c:
            if still_current and not still_current():
                return []
            row = self.store.query_one("SELECT id FROM life_signals WHERE being_id=? AND dedup_key=? AND severity='normal' AND consumed_at IS NULL "
                                       "AND episode_id IS NULL ORDER BY id DESC LIMIT 1", (being_id, key))
            if not row:
                return []
            c.execute("UPDATE life_signals SET severity='urgent' WHERE id=?", (row["id"],))
            now = utc_now()
            # Preserve when the change was observed. Its cooldown starts
            # when it actually requests a wake, potentially much later.
            self.store.kv_set(f"promoted:{being_id}:{key.rpartition(':')[0]}", now)
            c.execute("UPDATE beings SET wake_requested_at = COALESCE(wake_requested_at, ?) WHERE id = ?", (now, being_id))
        return [{"created": False, "deduped": False, "id": int(row["id"]), "severity": "urgent", "woke_being": True}]

    def _is_over(self, being_id: str, kind: str, still_current: Callable[[], bool] | None = None) -> None:
        """Only the current scan can resolve an alert that she has not yet read."""
        with self.store.tx() as c:
            if still_current and not still_current():
                return
            for row in self._unread_alerts(being_id, kind):
                if row["dedup_key"] != (key := f"{kind}:over-{row['id']}"):
                    c.execute("UPDATE life_signals SET dedup_key=?, summary=summary || ? WHERE id=? AND consumed_at IS NULL AND episode_id IS NULL",
                              (key, f"\nAt {self._event_time(utc_now())} it was in order again.", row["id"]))

    def connection(self, url: str = "") -> tuple[int, bool] | None:
        """How many of the servers that the home uses anyway can be found, and whether one of them answers. None if there are none.

        Servers of the same site as `url`, and those that are known to be down, tell nothing about the own connection.
        """
        cfg = self.world.config
        used = ["https://api.telegram.org"] if cfg.get_telegram_token() else []
        used += [cfg.provider_settings(row["model"].partition(":")[0]).get("base_url") for row in self.store.query("SELECT DISTINCT model FROM beings")]
        used += map(calendar_address, cfg.calendar_ics_urls or [])
        used += [monitor["config"].get("url") for monitor in self.list_monitors()
                 if monitor["kind"] == "http" and monitor["enabled"] and not monitor["last_state"].get("down")]
        others = {_site(str(one)): str(one) for one in used if one and _site(str(one)) != _site(url)}
        answers: queue.Queue[int | None] = queue.Queue()
        for one in others.values():
            threading.Thread(target=lambda one=one: answers.put(_ask_server(one)), daemon=True).start()
        found, told, until = 0, False, time.monotonic() + 8
        for _ in others:
            try:
                answer = answers.get(timeout=max(0.0, until - time.monotonic()))
            except queue.Empty:  # without a network, a name can be looked up in vain for half a minute
                return found, False
            if answer == 2:
                return found + 1, True
            found, told = found + (answer or 0), told or answer is not None
        return (found, False) if told else None

    def unconsumed_signals(
        self, being_id: str, *, limit: int = 15, priority_id: int | None = None,
    ) -> list[dict[str, Any]]:
        rows = self.store.query(
            "SELECT * FROM life_signals WHERE being_id = ? AND consumed_at IS NULL "
            "ORDER BY CASE WHEN id=? THEN -1 WHEN severity='urgent' THEN 0 WHEN severity='normal' THEN 1 ELSE 2 END, "
            # A waking shows only a few. Mail and the others come by turns, so that neither holds up the other.
            "ROW_NUMBER() OVER (PARTITION BY severity, dedup_key LIKE 'email:%' ORDER BY id), dedup_key LIKE 'email:%' LIMIT ?",
            (being_id, priority_id, limit),
        )
        for r in rows:
            try:
                r["detail"] = json.loads(r.get("detail") or "{}")
            except Exception:
                r["detail"] = {}
            # A meeting can wait in the queue. Do not present its scan-time
            # countdown as the time remaining when the resident wakes.
            if r["category"] == "meeting_prep" and r["dedup_key"].startswith("cal_prep:"):
                start = _parse_iso(r["detail"].get("start"))
                if start:
                    seconds = (start - datetime.now(timezone.utc)).total_seconds()
                    minutes = max(0, math.ceil(seconds / 60))
                    r["detail"]["minutes_until"] = minutes
                    r["title"] = f"Upcoming meeting in {minutes}m" if seconds >= 0 else "Meeting"
        return rows

    def recent_signals(self, being_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.store.query(
            "SELECT * FROM life_signals WHERE being_id = ? "
            "ORDER BY CASE WHEN consumed_at IS NOT NULL THEN 3 WHEN severity='urgent' THEN 0 "
            "WHEN severity='normal' THEN 1 ELSE 2 END, id DESC LIMIT ?",
            (being_id, limit),
        )
        for r in rows:
            try:
                r["detail"] = json.loads(r.get("detail") or "{}")
            except Exception:
                r["detail"] = {}
        return rows

    def model_signals(self, being_id: str, *, limit: int = 12, offset: int = 0) -> list[dict[str, Any]]:
        """Show pending signals before history, paginating after visibility checks."""
        visible = []
        # Withdrawn signals have a timestamp but no receiving episode.
        scanned = 0
        while len(visible) < limit:
            rows = self.store.query(
                "SELECT * FROM life_signals WHERE being_id=? AND (consumed_at IS NULL OR episode_id IS NOT NULL) "
                "ORDER BY CASE WHEN consumed_at IS NOT NULL THEN 3 WHEN severity='urgent' THEN 0 "
                "WHEN severity='normal' THEN 1 ELSE 2 END, CASE WHEN consumed_at IS NULL THEN id ELSE -id END "
                "LIMIT ? OFFSET ?", (being_id, max(32, limit), scanned),
            )
            if not rows:
                break
            scanned += len(rows)
            for signal in rows:
                try:
                    detail = json.loads(signal["detail"] or "{}")
                except ValueError:  # one damaged record must not hide all others
                    detail = {}
                signal["detail"] = detail if isinstance(detail, dict) else {}
                if not self._model_visible(being_id, signal):
                    continue
                if offset:
                    offset -= 1
                    continue
                visible.append(signal)
                if len(visible) == limit:
                    break
        return visible

    def _model_visible(self, being_id: str, signal: dict[str, Any]) -> bool:
        cfg = self.world.config
        category = signal["category"]
        detail = signal["detail"]
        if self._prompt_disabled(category, detail):
            return False
        if signal["dedup_key"].startswith("email:"):
            if not cfg.email_triage_enabled or not self._can_receive_mail(being_id, detail):
                return False
        if category in ("calendar_conflict", "meeting_prep"):
            if not cfg.connectors_enabled or (signal["dedup_key"].startswith("cal_") and self._calendar_revoked(detail)):
                return False
        if category == "briefing" and self._includes_calendar(signal["summary"], detail):
            return not self._calendar_revoked(detail)
        return True

    def prune_old_signals(self, *, ttl_days: int = 30) -> int:
        """Delete consumed life_signals older than `ttl_days` to keep SQLite bounded."""
        days = max(1, int(ttl_days or 30))
        # Delivery may follow creation by months after downtime. Keep each
        # receipt for the full check-in cooldown even when it exceeds the TTL.
        now = datetime.now(timezone.utc)
        cutoff = (now - timedelta(days=days)).isoformat(timespec="seconds")
        hours = max(4.0, float(self.world.config.life_checkin_min_hours or 18.0))
        checkin_cutoff = (now - timedelta(hours=hours)).isoformat(timespec="seconds")
        # An overlap that repeats wakes her only the first time, also if it comes back once a year.
        overlap_cutoff = (now - timedelta(days=max(days, 400))).isoformat(timespec="seconds")
        with self.store.tx() as c:
            cur = c.execute(
                "DELETE FROM life_signals WHERE consumed_at < ? "
                "AND (category != 'life_checkin' OR consumed_at < ?) AND (category != 'calendar_conflict' OR consumed_at < ?)",
                (cutoff, checkin_cutoff, overlap_cutoff),
            )
            return int(cur.rowcount or 0)

    # ---- Monitor CRUD ----

    def _retire_monitor_receipts(self, row) -> None:
        """End the old target's cooldown without dropping its delivery history."""
        if row["kind"] not in ("http", "system_metric"):
            return
        receipts = self.store.query(
            "SELECT id, being_id, dedup_key, episode_id, consumed_at FROM life_signals "
            "WHERE being_id=? AND category='metric_alert' AND dedup_key != ''", (row["being_id"],),
        )
        matching = []
        for receipt in receipts:
            kind, _, key = receipt["dedup_key"].partition(":")
            if kind in {"http_down", "http_chg", "sys_metric"} and key.rpartition(":")[0] == row["name"]:
                matching.append(receipt)
        self._withdraw_alerts(row["being_id"], [r for r in matching if r["consumed_at"] is None])
        with self.store.tx() as c:
            c.execute("DELETE FROM kv WHERE key=?", (f"promoted:{row['being_id']}:http_chg:{row['name']}",))
            c.executemany("UPDATE life_signals SET dedup_key='' WHERE id=?", [(r["id"],) for r in matching])

    def _calendar_monitor_windows(self, bid: str, now: datetime) -> list[tuple[datetime, int, int, int]]:
        windows = []
        for monitor in self.list_monitors(bid):
            if monitor["kind"] == "calendar" and monitor["enabled"]:
                try:
                    hours, prep, urgent = _calendar_windows(monitor["config"], saved=True)
                    windows.append((now + timedelta(hours=hours), prep, urgent, monitor["cooldown_minutes"]))
                except (ValueError, OverflowError):
                    continue
        return windows

    def upgrade_calendar_subscriptions(self) -> None:
        """Reconcile alerts queued by builds that ignored monitor edits."""
        key = "calendar_subscriptions_v1"
        if self.store.kv_get(key):
            return
        with self.store.tx() as c:
            if self.store.kv_get(key):
                return
            pending = c.execute(
                "SELECT DISTINCT being_id FROM life_signals WHERE consumed_at IS NULL "
                "AND (dedup_key LIKE 'cal_prep:%' OR dedup_key LIKE 'cal_conflict:%')"
            ).fetchall()
            for row in pending:
                self._calendar_settings_changed(row["being_id"], upgrade=True)
            self.store.kv_set(key, True)

    def _calendar_settings_changed(self, bid: str, *, upgrade: bool = False) -> None:
        """Reconcile the shared queue against all remaining subscriptions."""
        now = datetime.now(timezone.utc)
        windows = self._calendar_monitor_windows(bid, now)
        stale, routine = [], []
        for row in self.store.query(
            "SELECT id, being_id, category, detail, severity, episode_id FROM life_signals "
            "WHERE being_id=? AND consumed_at IS NULL "
            "AND (dedup_key LIKE 'cal_prep:%' OR dedup_key LIKE 'cal_conflict:%')", (bid,),
        ):
            detail = json.loads(row["detail"])
            if row["category"] == "calendar_conflict":
                start = max(datetime.fromisoformat(detail[k]["start"]) for k in ("event_a", "event_b"))
                if any(start < end for end, _, _, _ in windows):
                    continue
            else:
                start = datetime.fromisoformat(detail["start"])
                minutes = math.ceil((start - now).total_seconds() / 60)
                eligible = [(urgent, cooldown) for end, prep, urgent, cooldown in windows
                            if now <= start < end and prep > 0 and minutes <= prep]
                if eligible:
                    if row["severity"] != "urgent" or any(u > 0 and minutes <= u for u, _ in eligible):
                        continue
                    detail.update(minutes_until=minutes, _sources=detail.get("calendar_sources", []))
                    routine.append((detail, max(cooldown for _, cooldown in eligible)))
            row["settings_change"] = True
            stale.append(row)
        if stale or not upgrade:
            self._request_calendar_scan(bid, retry_incomplete=upgrade)
        if stale:
            self._withdraw_alerts(bid, stale)
        for event, cooldown in routine:
            self._calendar_signals(bid, [], [event], -1, cooldown, lambda: True)

    def add_monitor(
        self,
        *,
        being_id: str = "primary",
        name: str,
        kind: str,
        config: dict[str, Any] | None = None,
        interval_minutes: int = 15,
        cooldown_minutes: int = 60,
        enabled: bool | None = None,
    ) -> dict[str, Any]:
        k = str(kind or "").strip().lower()
        if k not in VALID_MONITOR_KINDS:
            raise ValueError(f"Monitor kind must be one of: {', '.join(VALID_MONITOR_KINDS)}")
        clean_name = str(name or "").strip()
        if len(clean_name) > 80:
            raise ValueError("Monitor name exceeds 80 characters.")
        if not clean_name:
            raise ValueError("Monitor name is required.")
        if config is not None and not isinstance(config, dict):
            raise ValueError("Monitor config must be a JSON object.")
        cfg_obj = dict(config or {})
        if k == "calendar":
            _calendar_windows(cfg_obj)
        if k == "system_metric":
            _metric_thresholds(cfg_obj)
        if k == "http":
            cfg_obj = _http_config(cfg_obj)
            if not self.world.config.web_enabled:
                raise ValueError("HTTP monitors require web access.")
            url = str(cfg_obj.get("url") or "").strip()
            if not url:
                raise ValueError("HTTP monitor requires config.url.")
            if not cfg_obj.get("allow_private"):
                ok, reason = _is_public_url(url)
                if not ok:
                    raise ValueError(f"HTTP monitor URL blocked: {reason}")
        interval = max(1, min(1440, int(interval_minutes or 15)))
        cooldown = max(1, min(10080, int(cooldown_minutes or 60)))
        now = utc_now()
        with self.store.tx() as c:
            previous = c.execute("SELECT * FROM monitors WHERE being_id=? AND name=?",
                                 (being_id, clean_name)).fetchone()
            encoded = json.dumps(cfg_obj, ensure_ascii=False)
            if previous:
                if previous["kind"] == k and _same_config(self._decode_monitor(previous)["config"], cfg_obj):
                    encoded = previous["config"]  # Object key order is immaterial.
                else:
                    self._retire_monitor_receipts(previous)
            if enabled is None:
                enabled = previous is None or bool(previous["enabled"])
            c.execute(
                "INSERT INTO monitors(being_id, name, kind, config, interval_minutes, cooldown_minutes, enabled, created_at, triage_authorized) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(being_id, name) DO UPDATE SET "
                "  last_alert_at = CASE WHEN monitors.kind = excluded.kind AND monitors.config = excluded.config THEN monitors.last_alert_at END, "
                "  last_checked_at = CASE WHEN monitors.kind != excluded.kind OR monitors.config != excluded.config THEN NULL ELSE monitors.last_checked_at END, "
                "  last_state = CASE WHEN monitors.kind != excluded.kind OR monitors.config != excluded.config THEN '{}' ELSE monitors.last_state END, "
                "  kind = excluded.kind, config = excluded.config, interval_minutes = excluded.interval_minutes, "
                "  cooldown_minutes = excluded.cooldown_minutes, enabled = excluded.enabled, triage_authorized = excluded.triage_authorized",
                (being_id, clean_name, k, encoded, interval, cooldown, int(enabled), now, int(enabled)),
            )
            row = c.execute("SELECT * FROM monitors WHERE being_id = ? AND name = ?", (being_id, clean_name)).fetchone()
            if previous and previous["kind"] == "calendar" and (
                k != "calendar" or previous["config"] != encoded or previous["enabled"] != int(enabled)
            ):
                self._calendar_settings_changed(being_id)
            self.store.after_commit(lambda: self.world.publish("home_status", {}))
        return self._decode_monitor(dict(row))

    def list_monitors(self, being_id: str | None = None) -> list[dict[str, Any]]:
        if being_id:
            rows = self.store.query("SELECT * FROM monitors WHERE being_id = ? ORDER BY id ASC", (being_id,))
        else:
            rows = self.store.query("SELECT * FROM monitors ORDER BY id ASC")
        return [self._decode_monitor(r) for r in rows]

    def toggle_monitor(self, monitor_id: int, enabled: bool) -> dict[str, Any] | None:
        with self.store.tx() as c:
            previous = c.execute("SELECT enabled FROM monitors WHERE id=?", (int(monitor_id),)).fetchone()
            c.execute("UPDATE monitors SET enabled = ?, triage_authorized = ? WHERE id = ?",
                      (int(enabled), int(enabled), int(monitor_id)))
            row = c.execute("SELECT * FROM monitors WHERE id = ?", (int(monitor_id),)).fetchone()
            if row:
                if row["kind"] == "calendar" and previous["enabled"] != int(enabled):
                    self._calendar_settings_changed(row["being_id"])
                self.store.after_commit(lambda: self.world.publish("home_status", {}))
        return self._decode_monitor(dict(row)) if row else None

    def remove_monitor(self, monitor_id: int, *, being_id: str | None = None) -> bool:
        with self.store.tx() as c:
            removed = c.execute("SELECT * FROM monitors WHERE id = ? AND being_id = COALESCE(?, being_id)", (int(monitor_id), being_id or None)).fetchone()
            if removed:
                c.execute("DELETE FROM monitors WHERE id = ?", (int(monitor_id),))
                c.execute("DELETE FROM kv WHERE key=?", (f"monitor_scan:{monitor_id}",))
                self._retire_monitor_receipts(removed)
                if removed["kind"] == "calendar":
                    self._calendar_settings_changed(removed["being_id"])
                self.store.after_commit(lambda: self.world.publish("home_status", {}))
            return removed is not None

    @staticmethod
    def last_look(monitor: dict[str, Any]) -> str:
        """What is wrong with the thing that it watches, or with its last look."""
        if monitor["enabled"] and monitor["last_state"].get("down"):
            return f"down: {monitor['last_state'].get('error') or 'not as expected'}"
        return f"last look incomplete: {monitor['problem']}" if monitor["problem"] else ""

    @staticmethod
    def problem(monitor: dict[str, Any]) -> str:
        """Why its last look has told it nothing, or not all."""
        state = monitor["last_state"]
        poll = state.get("last_poll") or {}
        warnings = state.get("warnings") or poll.get("warnings") or []
        if state.get("skipped") == "triage_disabled":
            warnings = ["Alerts about mail are switched off in the settings."]
        elif poll.get("skipped") == "disabled":
            warnings = ["No mailbox is set up yet."]
        return "" if state.get("down") else cut_short(str(state.get("last_error") or state.get("error") or " ".join(warnings)), 400)

    def watch_first_calendar(self, *, first: bool = True) -> str:
        """Once: a home that gets its first calendar reminds of its meetings and reports conflicts without being asked. Returns the name of the new monitor."""
        with self.store.tx():
            if first and not self.world.connectors.calendar_source_ids() or self.store.kv_get("calendar_watched"):
                return ""
            self.store.kv_set("calendar_watched", True)
            # A home that has had one before may do without a monitor on purpose.
            if not first or self.store.query_one("SELECT 1 FROM monitors WHERE kind = 'calendar' LIMIT 1"):
                return ""
            taken = {row["name"] for row in self.store.query("SELECT name FROM monitors WHERE being_id = 'primary'")}  # it would replace that one
            name = next(name for n in itertools.count(1) if (name := "Calendar" if n == 1 else f"Calendar {n}") not in taken)
            self.add_monitor(being_id="primary", name=name, kind="calendar")
            return name

    def _decode_monitor(self, row: dict[str, Any]) -> dict[str, Any]:
        out = dict(row)
        for field in ("config", "last_state"):
            try:
                out[field] = json.loads(out.get(field) or "{}")
            except Exception:
                out[field] = {}
        out["enabled"] = bool(out.get("enabled"))
        out["problem"] = self.problem(out)
        return out

    # ---- Execution ----

    def run_monitor(self, monitor: dict[str, Any], *, now_utc: datetime | None = None) -> dict[str, Any]:
        now_dt = now_utc or datetime.now(timezone.utc)
        now = now_dt.isoformat(timespec="seconds")
        mid = int(monitor["id"])
        bid = str(monitor["being_id"])
        kind = str(monitor["kind"])
        cfg = monitor.get("config") or {}
        sources = self.world.connectors.calendar_sources() if kind == "calendar" else None
        # A manual check and a daemon tick can overlap across processes.
        # Reserve a generation without holding SQLite over network IO.
        # All calendar monitors for one resident reconcile the same queue.
        scan_key = f"calendar_scan:{bid}" if kind == "calendar" else f"monitor_scan:{mid}"
        self.world.config.refresh()
        # Before anything is saved, as such a monitor is due at every heartbeat until its switch is on again.
        if kind == "calendar" and not self.world.config.connectors_enabled:
            return {"monitor_id": mid, "name": monitor["name"], "kind": kind, "signals": [],
                    "state": {"skipped": "connectors_disabled"}}
        if kind == "http" and not self.world.config.web_enabled:
            return {"monitor_id": mid, "name": monitor["name"], "kind": kind, "signals": [],
                    "state": {"skipped": "web_disabled"}}
        generation = uuid.uuid4().hex
        with self.store.tx():
            raw = self.store.query_one("SELECT * FROM monitors WHERE id=?", (mid,))
            current = self._decode_monitor(raw) if raw else None
            if not current or not _same_monitor(current, monitor):
                return {"monitor_id": mid, "name": monitor["name"], "kind": kind, "signals": [],
                        "state": {"skipped": "configuration_changed"}}
            self.store.kv_set(scan_key, generation)
        prev_state = current["last_state"]
        retry_incomplete = kind == "calendar" and prev_state.pop("retry_incomplete", False)
        cooldown = int(current.get("cooldown_minutes") or 60)
        new_state = dict(prev_state)
        emitted: list[dict[str, Any]] = []

        def still_current() -> bool:
            if self.store.kv_get(scan_key) != generation:
                return False
            self.world.config.refresh()
            if kind == "http" and not self.world.config.web_enabled:
                return False
            if kind == "calendar" and sources != self.world.connectors.calendar_sources():
                return False
            row = self.store.query_one("SELECT * FROM monitors WHERE id=?", (mid,))
            if not row:
                return False
            current = self._decode_monitor(row)
            return _same_monitor(current, monitor)

        try:
            if kind == "http":
                emitted, new_state = self._check_http(bid, monitor["name"], cfg, prev_state, cooldown, still_current)
            elif kind == "calendar":
                emitted, new_state = self._check_calendar(bid, cfg, cooldown, now_dt, still_current)
                if any(w == PARTIAL_CALENDAR or "unavailable" in w for w in new_state.get("warnings", ())):
                    new_state["failed_reads"] = prev_state.get("failed_reads", 0) + 1
            elif kind == "email_triage":
                if self.world.config.email_triage_enabled:
                    res = self.world.email_channel.poll_once(being_id=bid, wake_async=False, defer_wake=True)
                    new_state = {"last_poll": res, "checked_at": now}
                else:
                    new_state = {"skipped": "triage_disabled"}
            elif kind == "system_metric":
                emitted, new_state = self._check_system_metric(bid, monitor["name"], cfg, cooldown, still_current, prev_state=prev_state)
        except Exception as exc:
            log.warning("Monitor #%s (%s) check error: %s", mid, monitor["name"], exc)
            new_state["last_error"] = str(exc)[:240]
            if kind == "calendar":
                new_state["failed_reads"] = prev_state.get("failed_reads", 0) + 1
                new_state["calendar_sources"] = self.world.connectors.calendar_source_ids()
                new_state["attendance_for"] = self.world.connectors.calendar_owner_key()

        last_alert = now if any(s.get("created") for s in emitted) else None
        with self.store.tx() as c:
            if not still_current():
                return {"monitor_id": mid, "name": monitor["name"], "kind": kind, "signals": [],
                        "state": {"skipped": "configuration_changed"}}
            if kind == "calendar" and (failures := new_state.get("failed_reads", 0)):
                with contextlib.suppress(ValueError, OverflowError):
                    hours, prep, urgent = _calendar_windows(cfg, saved=True)
                    urgent = min(prep, urgent)
                    # A third scan is too late if the meeting starts by
                    # the next retry. Zero never promotes ordinary prep.
                    if failures < 3:
                        urgent = min(urgent, 2 ** (failures - 1))
                    if urgent > 0:
                        self._wake_for_known_meetings(bid, now_dt, urgent, hours)
            c.execute(
                "UPDATE monitors SET last_checked_at = ?, last_state = ?, last_alert_at = COALESCE(?, last_alert_at) WHERE id = ?",
                (None if retry_incomplete and (new_state.get("warnings") or new_state.get("last_error")) else now,
                 json.dumps(new_state, ensure_ascii=False), last_alert, mid),
            )
            self.store.after_commit(lambda: self.world.publish("home_status", {}))
        return {"monitor_id": mid, "name": monitor["name"], "kind": kind, "signals": emitted, "state": new_state}

    def run_monitor_by_id(self, monitor_id: int, *, being_id: str | None = None) -> dict[str, Any]:
        if being_id:
            row = self.store.query_one("SELECT * FROM monitors WHERE id = ? AND being_id = ?", (int(monitor_id), being_id))
        else:
            row = self.store.query_one("SELECT * FROM monitors WHERE id = ?", (int(monitor_id),))
        if not row:
            raise ValueError(f"Monitor #{monitor_id} not found.")
        return self.run_monitor(self._decode_monitor(row))

    def tick_due(self, *, now_utc: datetime | None = None, being_id: str | None = None) -> list[dict[str, Any]]:
        self.world.config.refresh()
        now_dt = now_utc or datetime.now(timezone.utc)
        rows = self.store.query(
            "SELECT id FROM monitors WHERE enabled = 1 AND (? IS NULL OR being_id = ?) ORDER BY id ASC",
            (being_id, being_id),
        )
        results: list[dict[str, Any]] = []
        # A previous network check may have taken seconds. Dispatch only
        # the currently enabled definition, including its latest interval.
        for item in rows:
            raw = self.store.query_one("SELECT * FROM monitors WHERE id=? AND enabled=1", (item["id"],))
            if not raw:
                continue
            mon = self._decode_monitor(raw)
            last_dt = _parse_iso(mon.get("last_checked_at"))
            interval = timedelta(minutes=max(1, int(mon.get("interval_minutes") or 15)))
            if mon["kind"] == "calendar":
                try:  # at least one look has to fall into the time in which a meeting wakes her
                    hours, prep, urgent = _calendar_windows(mon["config"], saved=True)
                    window = _reminder_window(hours, prep, urgent)
                    # The horizon is exclusive. Leave a heartbeat margin
                    # even when this monitor only checks for overlaps.
                    horizon = min(1440, hours * 60 - 1)
                    interval = min(interval, timedelta(minutes=min(window or horizon, horizon)))
                except ValueError:
                    pass
            if failed := mon["last_state"].get("failed_reads"):  # a meeting may begin before the next regular look
                interval = min(interval, timedelta(minutes=2 ** min(10, failed - 1)))
            if mon["kind"] == "calendar" and self.world.config.connectors_enabled:
                if (mon["last_state"].get("calendar_sources") != self.world.connectors.calendar_source_ids()
                        or mon["last_state"].get("attendance_for") != self.world.connectors.calendar_owner_key()):
                    last_dt = None
                elif mon["last_state"].get("put_off") and not self.world.habits.is_quiet_hours(
                        mon["being_id"], now_local=now_dt.astimezone(self.world.config.get_timezone())):
                    last_dt = None  # an overlap has waited for the end of the quiet hours, and the next regular look may be too late
                elif last_dt and (moment := _parse_iso(mon["last_state"].get("urgent_from"))) and last_dt < moment <= now_dt:
                    last_dt = None  # from now on the next meeting wakes her, and that must not wait for the next regular look
            if last_dt is not None and timedelta(0) <= now_dt - last_dt < interval:  # a clock that ran ahead may have been set right
                continue
            results.append(self.run_monitor(mon, now_utc=now_dt))
        return results

    def _check_http(
        self,
        being_id: str,
        name: str,
        cfg: dict[str, Any],
        prev_state: dict[str, Any],
        cooldown: int,
        still_current: Callable[[], bool] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        cfg = _http_config(cfg, saved=True)
        url = str(cfg.get("url") or "").strip()
        expected = int(cfg.get("expected_status") or 200)
        must_contain = str(cfg.get("must_contain") or "")
        track_change = cfg.get("track_change", False)
        urgent_on_down = cfg.get("urgent_on_down", True)
        urgent_on_change = cfg.get("urgent_on_change", False)
        # Older monitors stored a 200 maintenance page as their baseline
        # even when it failed must_contain. Discard only that ambiguous hash
        # before any early return, including a second, different outage.
        if (must_contain and prev_state.get("down") and prev_state.get("status") == expected
                and not prev_state.get("validated_baseline")):
            prev_state = dict(prev_state, content_hash="")
        kept = {key: prev_state.get(key) or "" for key in ("content_hash", "hash_of", "seen_as")}
        if prev_state.get("was_seen") and not kept["seen_as"]:  # an earlier build has noted it under this name, and capitals not as they are written
            kept["seen_as"] = "?" if must_contain.isupper() else must_contain

        # No answer at all is mostly the fault of the own network. So such a site is looked at again after one and after two
        # minutes before it is reported, and other servers are tried. That comes first, as the network may come back meanwhile.
        silent = prev_state.get("failed_reads", 0)
        told = bool(prev_state.get("down") and not prev_state.get("status"))
        found, answered = (self.connection(url) if silent >= 2 and not told else None) or (0, True)

        t0 = asked = time.monotonic()
        status = 0
        body_text = ""
        body, charset, is_page = b"", None, False
        err_msg = ""
        unknown_name = False
        inspection_error = ""

        def inspect_body(resp: Any) -> str:
            nonlocal inspection_error, body, charset, is_page
            if status != expected or not (track_change or must_contain):
                return ""
            try:
                headers = getattr(resp, "headers", None)
                charset = headers.get_content_charset() if headers else None
                body = _read_bounded(resp, MAX_WATCHED_BYTES, timeout=PAGE_SECONDS)
                body = unpacked(body, resp, MAX_WATCHED_BYTES) if headers else body
                text = page_text(body, charset)
                is_page = "<html" in text[:500].lower() or "html" in str(headers.get("Content-Type") if headers else "").lower() and not text.lstrip().startswith("<?xml")
                if time.monotonic() - asked >= PAGE_SECONDS:  # we have hung up, which looks like the end of the page
                    raise TimeoutError(f"the page took longer than {PAGE_SECONDS:.0f} seconds")
                return text
            except Exception as exc:
                inspection_error = f"Content check incomplete: {exc}"
                return ""

        # Both outcomes stop the request. Only an unavailable host is a
        # downtime event. A blocked address is a policy error.
        if not cfg.get("allow_private"):
            try:
                ok, reason = _is_public_url(url, raise_dns_error=True)
                if not ok:
                    return [], {"error": reason, **kept}
            except ConnectionError as exc:
                err_msg, unknown_name = str(exc), True
        if still_current and not still_current():
            return [], {}
        if not err_msg:
            try:
                private = bool(cfg.get("allow_private"))
                # A URL without allow_private has just passed the address check.
                proxy = proxy_handlers(url) if private else ()
                asked = time.monotonic()
                opener = urllib.request.build_opener(
                    # Many addresses lead on, like example.com to www.example.com. Who expects such an answer wants to see it.
                    *proxy, _NoRedirectHandler() if 300 <= expected < 400 else PublicHops(own_server=private),
                    *deadline_handlers(PAGE_SECONDS, public_only=not private),
                    urllib.request.HTTPCookieProcessor(),  # some sites lead on in a circle until they get their cookie back
                )
                req = urllib.request.Request(ascii_url(url), headers={"User-Agent": "Anima/1.0 Monitor"})
                with opener.open(req, timeout=PAGE_SECONDS) as resp:
                    status = int(resp.status)
                    body_text = inspect_body(resp)
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
                try:
                    body_text = inspect_body(exc)
                finally:
                    try:
                        exc.close()
                    except Exception:
                        pass
                if status != expected:
                    err_msg = str(exc)
            except Exception as exc:
                blocked = exc if isinstance(exc, NotPublicError) else getattr(exc, "reason", None)
                if isinstance(blocked, NotPublicError):  # not an outage, also if the site leads to such an address
                    return [], {"error": str(blocked), **kept}
                err_msg, unknown_name = str(exc), isinstance(getattr(exc, "reason", None), socket.gaierror)
                if time.monotonic() - asked >= PAGE_SECONDS:
                    err_msg = f"No complete answer within {PAGE_SECONDS:.0f} seconds"
        if still_current and not still_current():
            return [], {}
        ms = int((time.monotonic() - t0) * 1000)

        emitted: list[dict[str, Any]] = []
        if inspection_error:
            return [], {"status": status, "latency_ms": ms, "down": False, "error": inspection_error[:200], **kept}
        shown = _seen_text(body_text) if is_page else body_text  # the source of a page has form tokens and the like, which are new at every look
        # The scripts of a page often hold all words that its buttons can have. So once a reader has seen the text, it counts only where he sees it.
        # A style sheet can show `In stock` in capitals. With a small letter at its beginning it can be a part of `Not in stock`, and counts only if it was so before.
        seen, wanted, written = _UNSEEN_RE.sub("", shown if is_page else visible_text(body_text)), _UNSEEN_RE.sub("", must_contain), kept["seen_as"]
        if visible := bool(wanted) and _stands_in(wanted, seen):
            kept["seen_as"] = wanted
        elif wanted.isupper() and written != wanted:
            ways = _ways(wanted, seen) or _ways(wanted, seen.upper())  # where the page has a sharp s
            own = [one for one in ways if one[0].isupper()]
            if visible := bool(own or ways and written in ("", "?", *ways)):
                kept["seen_as"] = next((one for one in own or ([written] if written in ways else ways) if one != wanted), "?")
        missing = must_contain and not visible and (kept["seen_as"] or must_contain not in body_text)
        is_down = bool((status != expected) or err_msg or missing)
        here = cfg.get("allow_private") and urllib.parse.urlsplit(url).hostname in ("localhost", "127.0.0.1", "::1")
        if is_down and not status and not told and not here:
            # The home has no connection if it finds no other name, or if none of several servers answers. A single one may be down, too.
            cut_off = not answered and (not found or found > 1 and not unknown_name)
            if cut_off or silent < (2 if answered or unknown_name else 3):
                return [], {"status": prev_state.get("status", 0), "latency_ms": ms, **kept,
                            "validated_baseline": prev_state.get("validated_baseline", False), "down": bool(prev_state.get("down")),
                            "error": err_msg[:200], "failed_reads": silent + 1}
        def resting() -> bool:
            """A page can show how many people look at it, or a clock. Within the cooldown one new text wakes her, and the others wait."""
            now = datetime.now(timezone.utc)
            since, soon = ((now + timedelta(minutes=by)).isoformat(timespec="seconds") for by in (-cooldown, 2))
            if since < self.store.kv_get(f"promoted:{being_id}:http_chg:{name}", "") <= soon:
                return True
            return any(alert["severity"] == "urgent" for alert in self._alerts_of(being_id, f"http_chg:{name}", cooldown))

        # A maintenance page may return 200. Only validated content is a
        # baseline for change detection after the site recovers.
        before = kept["content_hash"].removeprefix("seen:")  # one build has written it so
        content_hash, hash_of = before, kept["hash_of"]
        if not is_down and track_change:
            content_hash, hash_of = _text_hash(shown), "seen"
        new_state = {
            "status": status,
            "latency_ms": ms,
            "content_hash": content_hash,
            "hash_of": hash_of,
            "seen_as": kept["seen_as"],
            "validated_baseline": bool(content_hash),
            "down": is_down,
            "error": err_msg[:200],
        }
        if not is_down:
            self._is_over(being_id, f"http_down:{name}", still_current)
        if is_down:
            detail_msg = err_msg or (f"HTTP {status} (expected {expected})" if status != expected else f"Missing expected text '{must_contain}'")
            sig = self.record_signal(
                still_current=still_current,
                being_id=being_id,
                category="metric_alert",
                severity="urgent" if urgent_on_down else "normal",
                title=f"Monitor '{name}' alert ({status or 'offline'})",
                summary=wrap_untrusted_external(f"monitor:{name}", f"URL: {url}\nIssue: {detail_msg}\nLatency: {ms}ms"),
                detail={"monitor": name, "url": url, "status": status, "latency_ms": ms},
                dedup_key=f"http_down:{name}:down",  # in one outage a proxy answers with 502, 504 and 503 in turn
                cooldown_minutes=cooldown,
                wake_if_urgent=True,
            )
            emitted.append(sig)
        elif (track_change and before and content_hash and before != content_hash
                # Earlier builds have compared the source, and read it as UTF-8, only its beginning, as the header alone says, or with fewer characters.
                and (kept["hash_of"] == "seen" or before not in [_text_hash(body_text), _text_hash(visible_text(body_text)), *(
                    _text_hash(decode_text(*read)) for read in ((body, None), (body[:250_000], None), (body, charset), (body, page_charset(body, charset))))])):
            sig = self.record_signal(
                still_current=still_current,
                being_id=being_id,
                category="metric_alert",
                severity="urgent" if urgent_on_change and not resting() else "normal",
                title=f"Monitor '{name}' content changed",
                summary=wrap_untrusted_external(f"monitor:{name}", f"URL: {url}\nContent hash changed ({before} -> {content_hash})."),
                detail={"monitor": name, "url": url, "old_hash": before, "new_hash": content_hash},
                dedup_key=f"http_chg:{name}:{content_hash}",
                cooldown_minutes=cooldown,
                wake_if_urgent=True,
            )
            if sig["deduped"]:  # she has heard of this text a while ago, and of another one since. If it stays, the first look after the cooldown tells it
                new_state.update(content_hash=before, hash_of=kept["hash_of"])
            emitted.append(sig)
        elif urgent_on_change and content_hash and not resting():
            emitted += self._wake_for(being_id, f"http_chg:{name}:{content_hash}", still_current)
        return emitted, new_state

    def _retire_calendar_alerts(
        self, being_id: str, now: datetime, end: datetime,
        events: list[dict[str, Any]], conflicts: list[dict[str, Any]], *, scan_warnings: list[str],
        upcoming: list[dict[str, Any]], urgent_minutes: int, cancellations: list[dict[str, Any]], promote: set[str],
    ) -> list[dict[str, Any]]:
        """Withdraw only stale, unreserved alerts inside a verified calendar window."""
        def slot(event: dict[str, Any]) -> tuple[str, str, str]:
            return (event.get("uid", ""), event["start"], event["title"])

        def conflict_slot(event: dict[str, Any]) -> tuple[str, str, str, str]:
            return (*slot(event), event["end"])

        def identity(event: dict[str, Any]) -> tuple[str, str, str]:
            return (event.get("uid", ""), event["start"], "" if event.get("uid") else event["title"])

        # Missing sources cannot disprove an alert, but a known replacement
        # of its occurrence can change the title, duration or availability.
        observed_ranges = {(e["uid"], e["observed_range"]) for e in cancellations if "observed_range" in e}
        ranges = {}
        for change in cancellations:
            if "range_uid" in change:
                ranges.setdefault(change["range_uid"], {})[change["boundary"]] = change["rank"]
        cancelled = {(e["cancelled_uid"], e["cancelled_slot"]) for e in cancellations if "cancelled_uid" in e}
        cached_exclusions = {(e["excluded_uid"], e["excluded_slot"]): e["rank"]
                             for e in cancellations if "excluded_uid" in e}
        verified_series = {e["uid"] for e in cancellations if e.get("verified_series")}
        removed = {(e["removed_uid"], e["removed_slot"]) for e in cancellations if "removed_uid" in e}
        stale_slots = {(e["stale_uid"], e["stale_slot"]) for e in cancellations if "stale_uid" in e}
        complete = not (set(scan_warnings) - {PARTIAL_CALENDAR, STALE_REVISION})

        def verified(event):
            if not complete or not stale_slots:
                return complete
            uid = _revision_key(event.get("uid", ""))
            stamp = _parse_iso(event.get("recurrence_id") or event["start"])
            if (anchor := event.get("range_start")) and (uid, _revision_key(_parse_iso(anchor))) in stale_slots:
                return False
            return (uid, "") not in stale_slots and (uid, _revision_key(stamp)) not in stale_slots

        busy = [e for e in events if not e.get("transparent") and not e.get("all_day")]
        revised = {e["uid"]: e["replacement_start"] for e in cancellations if e.get("master")}
        series = {e["uid"]: tuple(e["series_revision"]) for e in cancellations if "series_revision" in e}
        exclusions = {(e["uid"], e["start"]): tuple(e["excluded_revision"]) for e in cancellations
                      if "excluded_revision" in e}
        # An EXDATE concerns the original slot, not necessarily the
        # detached event currently shown at that time.
        observed = {identity(e) for e in cancellations + events if "start" in e and "excluded_revision" not in e}
        # Detached occurrences keep their original slot even after multiple
        # moves. An unrelated feed outage cannot undo an explicit cancellation.
        replacements = {(e["uid"], e["start"]): e["replacement_start"] for e in cancellations
                        if "start" in e and "replacement_start" in e}
        active = {conflict_slot(e): e for e in busy}

        def superseded(event: dict[str, Any]) -> bool:
            # A shorter monitor window can omit an unchanged later slot.
            uid = event.get("uid")
            moved = uid in revised and revised[uid] != event["start"]
            original = event.get("recurrence_id")
            generated = event.get("range_start")
            if removed and uid and conflict_slot(event) not in active:
                series_id = _revision_key(uid)
                key = (series_id, _revision_key(_parse_iso(original)) if original else "")
                if key in removed:
                    return True
                if generated and ((series_id, "") in removed or
                                  (series_id, _revision_key(_parse_iso(generated))) in removed):
                    return True
            revision = (event.get("sequence", 0), event.get("revision_time", ""))
            if uid and (not original or event.get("range_start")) and conflict_slot(event) not in active:
                boundaries = ranges.get(_revision_key(uid), {})
                anchor = max((t for t in boundaries if t <= (original or event["start"])), default=None)
                if anchor:
                    rank = boundaries[anchor]
                    if (rank[-1] or event.get("range_start") != anchor
                            or tuple(rank[:2]) > revision and datetime.fromisoformat(event["start"]) < end):  # beyond it, nobody has looked
                        return True
                elif generated:
                    # The cache includes even unavailable range owners. A
                    # missing boundary therefore also covers an explicit
                    # replacement with a single-slot exception.
                    return True
                # A range-derived slot disappears when the master is
                # shortened or the range moves it outside the window. Keep
                # a confirmed shift if either source is simply unavailable.
                if (generated and (uid, generated) in observed_ranges and uid in verified_series
                        and datetime.fromisoformat(event["start"]) < end):
                    return True
            if uid and (cancelled or cached_exclusions):
                series_id = _revision_key(uid)
                key = (series_id, _revision_key(_parse_iso(original or event["start"])))
                if (series_id, "") in cancelled or key in cancelled:
                    return True
                if key in cached_exclusions and (not original or generated or cached_exclusions[key] > revision):
                    return True
            # A complete read of the series replaces its generated slots
            # even if the publisher did not increment the revision. Detached
            # occurrences have their own revisions and source histories.
            if (not original and (uid in verified_series or series.get(uid, (-1, "")) > revision)
                    and datetime.fromisoformat(event["start"]) < end):
                moved = True
            if not original and (uid, event["start"]) in exclusions:
                moved = True
            if original and (uid, original) in replacements:
                moved = replacements[uid, original] != event["start"]
            elif original and (uid, original) in exclusions:
                # The unavailable source may still own a newer detached move.
                moved = moved or exclusions[uid, original] > revision
            elif original and (uid, original, "") in observed:
                moved = True
            return (moved or identity(event) in observed) and conflict_slot(event) not in active

        live = {slot(e) for e in busy}
        prep = {slot(e): e for e in upcoming}
        copies = {(ev["title"], ev["start"], ev["end"]): ev for ev in upcoming}
        overlaps = {frozenset((conflict_slot(c["event_a"]), conflict_slot(c["event_b"]))) for c in conflicts}
        owner = self.world.connectors.calendar_owner_key()
        pending = self.store.query(
            "SELECT id, being_id, category, detail, episode_id, severity, summary FROM life_signals "
            "WHERE being_id=? AND consumed_at IS NULL "
            "AND (dedup_key LIKE 'cal_prep:%' OR dedup_key LIKE 'cal_conflict:%' OR category='briefing')", (being_id,),
        )
        # Include retained neighbours when reconstructing old schedules.
        # Otherwise a date that stayed put could absorb a different move.
        for item, version in _calendar_versions(pending):
            item["_before_scan"] = version

        def gone(detail: dict[str, Any]) -> bool:
            pair = (detail["event_a"], detail["event_b"])
            return bool(min(datetime.fromisoformat(e["end"]) for e in pair) <= now or any(superseded(e) for e in pair)
                        or (max(datetime.fromisoformat(e["start"]) for e in pair) < end and all(map(verified, pair))
                            and frozenset(map(conflict_slot, pair)) not in overlaps))

        def not_expected(meeting: dict[str, Any]) -> bool:
            start = datetime.fromisoformat(meeting["start"])
            return bool(start < now or superseded(meeting) or (verified(meeting) and start < end and slot(meeting) not in live))

        stale = []
        calendar = None
        deferred_key = f"deferred_scan:{being_id}"
        deferred = self.store.kv_get(deferred_key, {})
        restored = False
        for row in pending:
            # A matching feed alone cannot restore a disabled subscription
            # while a model is still processing the earlier prompt.
            if deferred.get(str(row["id"]), {}).get("settings_change"):
                continue
            detail = json.loads(row["detail"])
            retained = ()
            if row["category"] == "briefing" and self._includes_calendar(row["summary"], detail):
                if calendar is None:
                    horizon = now + timedelta(hours=24)
                    scoped = [
                        e for e in events if datetime.fromisoformat(e["start"]) < horizon
                        and (datetime.fromisoformat(e["end"]) > now or datetime.fromisoformat(e["start"]) >= now)
                    ]
                    calendar = self.world.connectors.summarize_calendar_events(scoped, scan_warnings, now)
                base = self._briefing_base(detail)
                heading, _, notes = base.partition("\n\n")
                replacement = "\n\n".join(filter(None, (heading, self.world.proactive.calendar_section(calendar), notes)))
                if len(replacement) > 1900:
                    replacement = replacement[:1880].rstrip() + "\n… (truncated)"
                source_ids = self.world.connectors.calendar_source_ids()
                reserved = row["episode_id"] and str(row["id"]) in deferred
                if reserved or row["summary"] != replacement or detail.get("calendar_sources") != source_ids:
                    row["replacement"] = replacement
                    row["calendar_detail"] = dict(calendar_sources=source_ids, calendar_events=len(calendar["events"]),
                                                  calendar_conflicts=len(calendar["conflicts"]), without_calendar=base)
                    stale.append(row)
            elif row["category"] != "briefing" and self._calendar_revoked(detail):
                stale.append(row)
            elif row["category"] == "meeting_prep":
                current = prep.get(slot(detail))
                if not current and (slot(detail) in live or verified(detail)):
                    # A second feed can supply a richer copy while the
                    # original is still live. Carry a pending reminder's
                    # priority to the selected copy in this same scan.
                    mirror = copies.get((detail["title"], detail["start"], detail["end"]))
                    if mirror and mirror.get("_sources") != detail.get("calendar_sources"):
                        row["_mirror"] = mirror
                        stale.append(row)
                        continue
                changed = current and any(
                    current.get(field) != detail.get(field) for field in ("end", "location", "attendees", "description")
                )
                promoted = (current and current["minutes_until"] <= urgent_minutes and row["severity"] != "urgent"
                            and self._prep_key(current, "urgent") in promote)
                if changed or promoted or not_expected(detail):
                    stale.append(row)
                else:
                    retained = (detail,)
            elif row["category"] == "calendar_conflict":
                if gone(detail):
                    stale.append(row)
                else:
                    retained = (detail["event_a"], detail["event_b"])
            # A revision-only edit preserves the alert and its wake. Carry
            # the observed rank forward even when just one half of a conflict
            # is visible, so an older EXDATE cannot withdraw it on a later outage.
            if (retained and str(row["id"]) in deferred
                    and all(conflict_slot(ev) in active for ev in retained)):
                # The calendar returned to the version in the live prompt.
                # On failure the original reservation should be retried.
                del deferred[str(row["id"])]
                restored = True
            updated = False
            if (retained and row["category"] == "meeting_prep" and row["severity"] == "normal"
                    and slot(detail) in prep and detail.get("prep_for") != owner):
                detail["prep_for"] = owner
                updated = True
            for event in retained:
                observed_event = active.get(conflict_slot(event))
                if observed_event is None:
                    continue
                for key in ("sequence", "revision_time", "recurrence_id", "range_start", "series_slot", "series_day", "extra_starts"):
                    if observed_event.get(key) != event.get(key):
                        event[key] = observed_event.get(key)
                        updated = True
            if updated:
                with self.store.tx() as c:
                    c.execute("UPDATE life_signals SET detail=? WHERE id=? AND consumed_at IS NULL",
                              (json.dumps(detail, ensure_ascii=False), row["id"]))
        if restored:
            self.store.kv_set(deferred_key, deferred)
        self._withdraw_alerts(being_id, stale)
        # What she has heard of is not told again. But once it is off altogether, and not only moved, it is news if it comes back.
        # A reminder keeps its cooldown, as she may not have noticed that the meeting was off for a while.
        cooldown = (datetime.now(timezone.utc) - timedelta(minutes=90)).isoformat(timespec="seconds")
        with self.store.tx() as c:
            for row in self.store.query(
                "SELECT id, category, detail, severity, consumed_at FROM life_signals WHERE being_id=? "
                "AND ((consumed_at IS NOT NULL AND (dedup_key LIKE 'cal_prep:%' OR dedup_key LIKE 'cal_conflict:%')) "
                "OR (episode_id IS NOT NULL AND severity='normal' AND dedup_key LIKE 'cal_prep:%'))", (being_id,),
            ):
                try:
                    told = json.loads(row["detail"])
                    if row["category"] == "meeting_prep":
                        # A provider may still be reading the old schedule.
                        # Keep its receipt intact, but track which copy is
                        # confirmed for a later alarm, even during that call.
                        known = told.get("confirmed_as", told)
                        withdrawn = not_expected(known)
                        if row["severity"] == "normal" and datetime.fromisoformat(told["start"]) >= now:
                            current = prep.get(slot(known)) or prep.get(slot(told))
                            # If a feed is missing, two distinct meetings
                            # on it can share the title and time of one copy.
                            if not current and (slot(known) in live or verified(known)):
                                current = copies.get((told["title"], told["start"], told["end"]))
                            changed = False
                            eligible = told.get("prep_for")
                            if current:
                                verified_as = dict(current)
                                verified_as["calendar_sources"] = verified_as.pop("_sources", [])
                                if (self._prep_key(verified_as, "") != self._prep_key(known, "")
                                        or verified_as["calendar_sources"] != known.get("calendar_sources")):
                                    told["confirmed_as"] = verified_as
                                    changed = True
                                eligible = owner
                                withdrawn = False
                            elif withdrawn or self._calendar_revoked(known):
                                eligible = None
                            if changed or eligible != told.get("prep_for"):
                                told["prep_for"] = eligible
                                c.execute("UPDATE life_signals SET detail=? WHERE id=?", (json.dumps(told, ensure_ascii=False), row["id"]))
                        off = (row["consumed_at"] and row["consumed_at"] < cooldown and withdrawn
                               and not any(self._same_occurrence(known, ev) for ev in upcoming))
                    else:
                        off = gone(told) and not any(self._same_conflict(told, conf) or _meetings_in(told) == _meetings_in(conf) for conf in conflicts)
                except (KeyError, TypeError, ValueError):  # a damaged record must not stop the calendar
                    continue
                if off:
                    c.execute("UPDATE life_signals SET dedup_key='cal_over:' || id WHERE id=?", (row["id"],))
        return stale

    def _keep_missing_rooms(
        self, bid: str, upcoming: list[dict[str, Any]], missing: set[str], owner: str,
    ) -> None:
        """A sparse mirror is not evidence that a room was removed from an unavailable feed."""
        def slot(event):
            return event.get("title"), event.get("start"), event.get("end")

        counts = Counter(map(slot, upcoming))
        sparse = {slot(e): e for e in upcoming if not e.get("location") and counts[slot(e)] == 1}
        if not sparse:
            return
        rooms = {}
        for row in self.store.query(
            "SELECT detail, severity FROM life_signals WHERE being_id=? AND dedup_key LIKE 'cal_prep:%' "
            "AND (consumed_at IS NULL OR episode_id IS NOT NULL) ORDER BY id DESC", (bid,),
        ):
            with contextlib.suppress(ValueError, TypeError, KeyError):
                detail = json.loads(row["detail"])
                if detail.get("prep_for", owner) != owner:
                    continue
                old = detail.get("confirmed_as", detail)
                current = sparse.get(slot(old))
                sources = set(old.get("calendar_sources") or []) & missing
                if not current or not sources or self._calendar_revoked(old):
                    continue
                if row["severity"] == "urgent" and current.get("uid") != old.get("uid"):
                    continue  # another urgent reminder can be a separate parallel session
                if current.get("uid") == old.get("uid"):
                    before = (old.get("sequence", 0), old.get("revision_time") or "")
                    if (current.get("sequence", 0), current.get("revision_time") or "") > before:
                        continue
                # Only the latest receipt per occurrence counts, including an explicit removal.
                rooms.setdefault(slot(old), {}).setdefault(old.get("uid"), (old, sources))
        for key, choices in rooms.items():
            current = sparse[key]
            if len(choices) > 1 and current.get("uid") not in choices:
                continue
            old, sources = choices.get(current.get("uid"), next(iter(choices.values())))
            if old.get("location"):
                for field in ("location", "description", "attendees"):
                    if not current.get(field) and old.get(field):
                        current[field] = old[field]
                current["_sources"] = sorted(set(current.get("_sources") or []) | sources)

    def reconcile_calendar_read(
        self, events: list[dict[str, Any]], cancellations: list[dict[str, Any]], warnings: list[str],
        now: datetime, end: datetime, stamp: dict[str, str], *,
        monitor_being: str | None = None, urgent_minutes: int = -1,
        selected_meetings: list[dict[str, Any]] | None = None,
        selected_conflicts: list[dict[str, Any]] | None = None,
    ) -> None:
        """Correct existing notifications without subscribing anyone to new ones."""
        def occurrence(event):
            return (event.get("uid") or event["title"], event["start"])

        def pair(conflict):
            return frozenset(occurrence(conflict[k]) for k in ("event_a", "event_b"))

        targets = self.store.query(
            "SELECT DISTINCT being_id FROM life_signals WHERE (consumed_at IS NULL AND category='briefing') "
            "OR dedup_key LIKE 'cal_prep:%' OR dedup_key LIKE 'cal_conflict:%'",
        )
        if not targets:
            return
        conflicts = detect_calendar_conflicts(events, now_utc=now)
        upcoming = upcoming_meeting_prep(events, now_utc=now, within_minutes=int((end - now).total_seconds() / 60))
        with self.store.tx():
            if not self.world.connectors.calendar_read_current(stamp):
                return
            for target in targets:
                bid = target["being_id"]
                # Selected items will be published by the requesting monitor.
                # Refresh all other already-queued items without changing their priority.
                selected = {occurrence(ev): ev for ev in selected_meetings or []} if bid == monitor_being else {}
                selected_pairs = {pair(c) for c in selected_conflicts or []} if bid == monitor_being else set()
                local_upcoming = upcoming
                if missing := set(stamp.get("unavailable", "").split()):
                    local_upcoming = [dict(ev) for ev in upcoming]
                    self._keep_missing_rooms(bid, local_upcoming, missing, stamp["attendance_for"])
                    for ev in local_upcoming:
                        chosen = selected.get(occurrence(ev))
                        if chosen and ev.get("location") and not chosen.get("location"):
                            chosen.update({field: ev[field] for field in ("location", "description", "attendees", "_sources")})
                stale = self._retire_calendar_alerts(
                    bid, now, end, events, conflicts, scan_warnings=warnings, upcoming=local_upcoming,
                    urgent_minutes=urgent_minutes, cancellations=cancellations,
                    promote={self._prep_key(ev, "urgent") for ev in selected.values()},
                )
                # A pre-wake read may itself discover that a reminder
                # elapsed while its feed was unavailable. Check again on
                # the next heartbeat without reviving the old wake.
                if warnings and monitor_being is None and any(r["category"] != "briefing" for r in stale):
                    self._request_calendar_scan(bid)
                # Only a replacement at a previously queued time inherits
                # its priority. For a move, re-evaluate the resident's own
                # monitor windows before withdrawing the pending wake.
                prep = {occurrence(r.get("_mirror") or json.loads(r["detail"])): r["severity"] for r in stale
                        if r["category"] == "meeting_prep"}
                pairs = {pair(json.loads(r["detail"])) for r in stale if r["category"] == "calendar_conflict"}
                if prep or pairs:
                    self._refresh_calendar_moves(bid, now, stale, local_upcoming, conflicts, occurrence, pair,
                                                 selected, selected_pairs)
                for key in selected.keys() & prep.keys():
                    selected[key]["_retain_urgent"] = prep.pop(key) == "urgent"
                pairs -= selected_pairs
                if prep or pairs:
                    refresh = [dict(ev, _retain_urgent=prep[occurrence(ev)] == "urgent")
                               for ev in local_upcoming if occurrence(ev) in prep]
                    overlaps = [dict(conf) for conf in conflicts if pair(conf) in pairs]
                    self._calendar_signals(bid, overlaps, refresh, -1, 0, lambda: True)

    @staticmethod
    def _same_occurrence(before, after):
        if not before.get("uid"):
            return not after.get("uid") and (before["title"], before["start"]) == (after["title"], after["start"])
        if before["uid"] != after.get("uid"):
            return False
        # Detached changes and reversions retain the original recurrence ID.
        if before.get("recurrence_id") or after.get("recurrence_id"):
            return (before.get("recurrence_id") or before["start"]) == (after.get("recurrence_id") or after["start"])
        if before["start"] == after["start"]:
            return True
        # Legacy receipts have only the UID and original time. For an
        # explicit date, still require the nearest replacement below.
        current = after.get("series_slot") or "day:0"
        previous = before.get("series_slot", current) or "day:0"
        if previous.startswith("date:") or current.startswith("date:"):
            if not (previous.startswith("date:") and current.startswith("date:")):
                return False
            return _same_explicit_date(before, after)
        # A series may be rebased to today or converted to a standalone
        # meeting. Daily/weekly rules generate at most one start per local
        # day. Also recognize a nearby edit that crossed local midnight.
        if previous == current or (before.get("series_day") and before["series_day"] == after.get("series_day")):
            return True
        return abs(datetime.fromisoformat(before["start"]) - datetime.fromisoformat(after["start"])) < timedelta(hours=12)

    @classmethod
    def _same_conflict(cls, before, after):
        a, b = before["event_a"], before["event_b"]
        x, y = after["event_a"], after["event_b"]
        same = cls._same_occurrence
        return (same(a, x) and same(b, y)) or (same(a, y) and same(b, x))

    @classmethod
    def _repeats(cls, told: dict[str, Any], conflict: dict[str, Any], zone: Any = None) -> bool:
        """Whether she has heard of the same overlap on another day, like that of a daily call with the block of every morning."""
        def series(conf: dict[str, Any]) -> list[str]:
            return sorted(conf[key]["uid"] for key in ("event_a", "event_b") if conf[key].get("uid") and conf[key].get("series_slot"))

        def shape(conf: dict[str, Any]) -> list[tuple[str, str]]:  # some programs write each date of a timetable as an entry of its own
            return sorted((conf[key]["title"], begins(conf, key).strftime("%H:%M")) for key in ("event_a", "event_b"))

        def begins(conf: dict[str, Any], key: str = "event_a") -> datetime:
            return datetime.fromisoformat(conf[key]["start"]).astimezone(zone)

        try:
            alike = told["overlap_minutes"] == conflict["overlap_minutes"] and not cls._same_conflict(told, conflict)
            return alike and (len(series(conflict)) == 2 and series(told) == series(conflict) or (  # `Busy` and `Busy` say nothing
                shape(told) == shape(conflict) and begins(told).date() != begins(conflict).date() and conflict["event_a"]["title"] != conflict["event_b"]["title"]))
        except (KeyError, TypeError, ValueError):  # a damaged record must not stop the calendar
            return False

    def _refresh_calendar_moves(
        self, bid, now, stale, upcoming, conflicts, occurrence, pair, selected, selected_pairs,
    ) -> None:
        """A moved event can start before the next monitor tick."""
        windows = self._calendar_monitor_windows(bid, now)
        if not windows:
            return

        moved = self._same_occurrence
        same_pair = self._same_conflict

        versions = _calendar_versions(stale)
        old = [data for row, data in versions if row["category"] == "meeting_prep"]
        old_pairs = [data for row, data in versions if row["category"] == "calendar_conflict"]
        unchanged_times = {occurrence(ev) for ev in old}
        unchanged_pairs = {pair(conflict) for conflict in old_pairs}
        for event in upcoming:
            key = occurrence(event)
            if key in unchanged_times or not any(moved(prev, event) for prev in old):
                continue
            start = datetime.fromisoformat(event["start"])
            eligible = [(urgent, cooldown) for end, prep, urgent, cooldown in windows
                        if start < end and prep > 0 and event["minutes_until"] <= prep]
            if not eligible:
                continue
            urgent = max(threshold for threshold, _ in eligible)
            if key in selected:
                if urgent > 0 and event["minutes_until"] <= urgent:
                    selected[key]["_retain_urgent"] = True
                continue
            cooldown = max(value for _, value in eligible)
            self._calendar_signals(bid, [], [dict(event)], urgent or -1, cooldown, lambda: True)

        quiet_until = self.world.habits.quiet_until(bid, now_local=now.astimezone(self.world.config.get_timezone()))
        for conflict in conflicts:
            if pair(conflict) in unchanged_pairs or pair(conflict) in selected_pairs:
                continue
            if not any(same_pair(prev, conflict) for prev in old_pairs):
                continue
            start = max(datetime.fromisoformat(conflict[k]["start"]) for k in ("event_a", "event_b"))
            if quiet_until and start >= quiet_until + timedelta(hours=2):
                continue
            eligible = [cooldown for end, _, _, cooldown in windows if start < end]
            if eligible:
                self._calendar_signals(bid, [dict(conflict)], [], -1, max(eligible), lambda: True)

    def apply_deferred_scans(self, being_id: str) -> None:
        """Reconcile first-turn reservations under the wake lock on failure or restart."""
        key = f"deferred_scan:{being_id}"
        with self.store.tx() as c:
            changes = self.store.kv_get(key)
            if not changes:
                return
            pending = []
            for sid, change in changes.items():
                row = self.store.query_one(
                    "SELECT id, being_id, detail, episode_id FROM life_signals WHERE id=? AND being_id=? "
                    "AND consumed_at IS NULL AND (episode_id IS NULL OR episode_id=?)",
                    (int(sid), being_id, change["episode_id"]),
                )
                if row:
                    if change.get("settings_change"):
                        row["rescan_calendar"] = True
                    if "replacement" in change:
                        row.update(replacement=change["replacement"], calendar_detail=change["calendar_detail"])
                    pending.append(row)
            self._dismiss_pending(pending, locked_being=being_id)
            c.execute("DELETE FROM kv WHERE key=?", (key,))

    def _withdraw_alerts(self, being_id: str, stale: list[dict[str, Any]]) -> None:
        if any(row["episode_id"] is not None for row in stale):
            # A scanner may overlap a live provider call in another process.
            # Only rebuild an interrupted prompt if we can own the wake.
            lock = self.world._lock_for(being_id)
            if lock.acquire():
                try:
                    self.apply_deferred_scans(being_id)
                    self._dismiss_pending(stale, locked_being=being_id)
                finally:
                    lock.release()
                return
            # The live prompt is immutable. Checkpoint scan changes in the
            # same transaction as the scan, without changing its ownership.
            # The full meeting version is part of the key. Retain the live
            # reservation until we know if it was delivered.
            key = f"deferred_scan:{being_id}"
            with self.store.tx():
                changes = self.store.kv_get(key, {})
                for row in stale:
                    if row["episode_id"] is None:
                        continue
                    fields = ("episode_id", "replacement", "calendar_detail", "settings_change")
                    changes[str(row["id"])] = {k: row[k] for k in fields if k in row}
                self.store.kv_set(key, changes)
        self._dismiss_pending(stale)

    def _next_conflicts(self, being_id: str, conflicts: list[dict[str, Any]], program: set[tuple[str, str]]) -> list[dict[str, Any]]:
        """Of very many overlaps, tell ten new ones at a time, as many as one waking shows.

        In a program every two entries that run side by side overlap. Ten of these in a day are enough, and they come after the others.
        """
        if not conflicts:
            return []

        def entries(conflict: dict[str, Any]) -> list[tuple[str, str, str]]:
            return [(conflict[key]["title"], conflict[key]["start"], conflict[key]["end"]) for key in ("event_a", "event_b")]

        self._upgrade_calendar_keys(being_id)
        rows = self.store.query("SELECT id, dedup_key, title, created_at, consumed_at, episode_id FROM life_signals "
                                "WHERE being_id=? AND category='calendar_conflict' ORDER BY id", (being_id,))
        yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
        very_many = len(conflicts) > 30 or any(", one of " in row["title"] and row["created_at"] >= yesterday for row in rows)  # in the afternoon fewer are left
        # Two entries of one calendar that overlap are no crowd because others of another calendar, like a rota, run beside both of them.
        beside = {two: Counter(entry for conflict in conflicts if two or len(conflict["_sources"]) < 2 for entry in entries(conflict)) for two in (False, True)}
        alone, crowd = {}, {}
        for conflict in sorted(conflicts, key=lambda conflict: conflict["event_b"]["start"]):
            of_a_program = any((source, start[:13]) in program for source in conflict["_sources"] or [""] for _, start, _ in entries(conflict))
            many = of_a_program or very_many and min(beside[len(conflict["_sources"]) > 1][entry] for entry in entries(conflict)) > 2
            (crowd if many else alone)[self._conflict_key(conflict)] = conflict
        unread = [row["id"] for row in rows if row["dedup_key"] in crowd and row["consumed_at"] is None and row["episode_id"] is None]
        surplus = set(unread[10:])  # earlier builds have made an alert for every pair
        with self.store.tx() as c:
            c.executemany("UPDATE life_signals SET consumed_at=?, dedup_key='' WHERE id=? AND consumed_at IS NULL AND episode_id IS NULL",
                          [(utc_now(), one) for one in surplus])
        known = {row["dedup_key"] for row in rows if row["id"] not in surplus}
        today = sum(row["id"] in unread or ", one of " in row["title"] and row["created_at"] >= yesterday for row in rows if row["id"] not in surplus)
        # An entry of another calendar among them may be one of the creator's own.
        others = sorted((key for key in crowd if key not in known), key=lambda key: len(crowd[key]["_sources"]) < 2)
        new = [conflict for key, conflict in alone.items() if key not in known]
        new += [dict(crowd[key], _crowd=len(crowd)) for key in others[:max(0, 10 - today)]]
        return [conflict for key, conflict in {**alone, **crowd}.items() if key in known] + new[:10]

    def _next_meetings(self, being_id: str, upcoming: list[dict[str, Any]], crowded: set[tuple[str, str]], urgent: int = 0) -> list[dict[str, Any]]:
        """Ten at a time, as many as one waking shows, first those that do not begin together with many others.

        Ten of a program in a day are enough, and they come after the others.
        """
        minute = Counter((*ev["_sources"], ev["start"]) for ev in upcoming)
        own, program = [], []
        for ev in sorted(upcoming, key=lambda ev: (ev["minutes_until"] > urgent, minute[(*ev["_sources"], ev["start"])])) if len(upcoming) > 10 else upcoming:
            in_program = all((source, ev["start"][:13]) in crowded for source in ev["_sources"] or [""])
            (program if in_program else own).append(ev)
        if not program:
            return own[:10]
        told = set()
        for row in self.store.query("SELECT detail FROM life_signals WHERE being_id=? AND category='meeting_prep' AND created_at >= ?",
                                    (being_id, (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds"))):
            with contextlib.suppress(KeyError, TypeError, ValueError):  # a damaged record must not stop the calendar
                if (detail := json.loads(row["detail"])).get("program"):
                    told.add(self._prep_key(detail, ""))
        known = [ev for ev in program if self._prep_key(ev, "") in told]
        new = [ev for ev in program if self._prep_key(ev, "") not in told][:max(0, 10 - len(told))]
        return own[:10] + [dict(ev, program=True) for ev in known + new]

    @staticmethod
    def _conflict_key(conflict: dict[str, Any]) -> str:
        pair = sorted((ev.get("uid", ""), ev["start"], ev["end"], ev["title"])
                      for ev in (conflict["event_a"], conflict["event_b"]))
        return "cal_conflict:" + hashlib.sha256(json.dumps(pair).encode()).hexdigest()

    @staticmethod
    def _prep_key(ev: dict[str, Any], severity: str) -> str:
        # A long UID or a common title prefix must not collapse distinct meetings. Only as much counts as earlier builds have
        # known of a meeting. Otherwise all of them would be told again after the update.
        guests = [name.removesuffix(DECLINED) for name in (ev.get("attendees") or [])[:12]]
        identity = (severity, ev.get("uid", ""), ev["start"], ev["title"], ev.get("end"),
                    (ev.get("location") or "")[:200], guests, (ev.get("description") or "")[:600])
        return "cal_prep:v2-" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()

    def _event_time(self, iso_str: str) -> str:
        dt = _parse_iso(iso_str)
        if not dt:
            return iso_str[:16]
        loc = dt.astimezone(self.world.config.get_timezone())
        return f"{loc.strftime('%Y-%m-%d %H:%M')} {loc.tzname() or 'UTC'}"

    def _meeting_summary(self, ev: dict[str, Any]) -> str:
        place, notes = ev.get("location") or "", ev.get("description") or ""
        att_str = f"\nAttendees: {', '.join(ev['attendees'])}" if ev.get("attendees") else ""
        loc_str = f"\nLocation: {beginning(place, 200)}" if place else ""
        desc_str = f"\nNotes: {beginning(notes, 600)}" if notes else ""
        within = ", within_minutes=1440" * ((ev.get("minutes_until") or 0) > 120)  # without it the tool looks two hours ahead
        more = f"\n(connectors(action='meeting_prep'{within}) shows more of it.)" * (len(place) > 200 or len(notes) > 600)
        return wrap_untrusted_external(
            "calendar",
            f"Event: {meeting_title(ev['title'])}\nStarts at {self._event_time(ev['start'])}. Ends at {self._event_time(ev['end'])}."
            f"{loc_str}{att_str}{desc_str}{more}",
        )

    def _upgrade_calendar_keys(self, being_id: str) -> None:
        # Earlier meeting hashes omitted notes, attendees and location.
        # Retain the delivery timestamp and rebuild truncated pending notes.
        rows = self.store.query(
            "SELECT id, detail, dedup_key, severity, category, consumed_at, episode_id FROM life_signals "
            "WHERE being_id=? AND "
            "((category='calendar_conflict' AND dedup_key LIKE 'cal_conflict:%:%') OR "
            "(category='meeting_prep' AND dedup_key LIKE 'cal_prep:%' AND dedup_key NOT LIKE 'cal_prep:v2-%'))",
            (being_id,),
        )
        if rows:
            with self.store.tx() as c:
                for row in rows:
                    detail = json.loads(row["detail"])
                    key = (self._conflict_key(detail) if row["category"] == "calendar_conflict"
                           else self._prep_key(detail, row["severity"]))
                    if (row["category"] == "meeting_prep" and row["consumed_at"] is None
                            and row["episode_id"] is None and detail.get("end")):
                        c.execute("UPDATE life_signals SET summary=? WHERE id=? AND dedup_key=? "
                                  "AND consumed_at IS NULL AND episode_id IS NULL",
                                  (self._meeting_summary(detail), row["id"], row["dedup_key"]))
                    c.execute("UPDATE life_signals SET dedup_key=? WHERE id=? AND dedup_key=?",
                              (key, row["id"], row["dedup_key"]))

    def _check_calendar(
        self,
        being_id: str,
        cfg: dict[str, Any],
        cooldown: int,
        now_dt: datetime,
        still_current: Callable[[], bool],
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        if not self.world.config.connectors_enabled:
            return [], {"skipped": "connectors_disabled"}
        hours_ahead, prep_mins, urgent_prep_mins = _calendar_windows(cfg, saved=True)
        if urgent_prep_mins == 0:
            urgent_prep_mins = -1
        for _ in range(2):
            stamp = {}
            warnings: list[str] = []
            cancellations = []
            verified_events = []
            events = self.world.connectors.fetch_calendar_events(
                hours_ahead=hours_ahead, now_utc=now_dt, warnings=warnings, cancellations=cancellations,
                still_current=still_current, stamp=stamp, verified_events=verified_events,
            )
            if not still_current():
                return [], {}
            conflicts = detect_calendar_conflicts(events, now_utc=now_dt)
            program = program_hours(events)  # the whole hour counts, and not what is left of it now
            next_conflicts = self._next_conflicts(being_id, conflicts, program)
            put_off = 0
            if quiet_until := self.world.habits.quiet_until(being_id, now_local=now_dt.astimezone(self.world.config.get_timezone())):
                # What begins two hours later than they end, or still later, can wait for the end of the quiet hours. See tick_due().
                near = [conf for conf in next_conflicts if datetime.fromisoformat(conf["event_b"]["start"]) < quiet_until + timedelta(hours=2)]
                next_conflicts, put_off = near, len(next_conflicts) - len(near)
            ahead = upcoming_meeting_prep(events, now_utc=now_dt, within_minutes=60 * hours_ahead)
            before = timedelta(minutes=_reminder_window(hours_ahead, prep_mins, urgent_prep_mins))
            moments = [datetime.fromisoformat(ev["start"]) - before for ev in ahead] if before > timedelta() else []
            upcoming = [ev for ev in ahead if prep_mins and ev["minutes_until"] <= prep_mins]
            configured_count = len(upcoming)
            upcoming = self._next_meetings(being_id, upcoming, program, urgent_prep_mins)
            with self.store.tx():
                if not still_current():
                    return [], {}
                if not self.world.connectors.calendar_read_current(stamp):
                    continue
                self.reconcile_calendar_read(
                    verified_events, cancellations, warnings, now_dt, now_dt + timedelta(hours=max(24, hours_ahead)),
                    stamp, monitor_being=being_id, urgent_minutes=urgent_prep_mins,
                    selected_meetings=upcoming, selected_conflicts=next_conflicts,
                )
                # Reconcile and publish one scan together. Another monitor can
                # cover the same event with a different threshold.
                emitted = self._calendar_signals(being_id, next_conflicts, upcoming, urgent_prep_mins, cooldown, still_current, events)
            if any(event.get("only_text") for event in events):
                warnings.append(TEXT_ONLY_COMMAND)
            return emitted, {
                "events_seen": len(events), "conflicts": len(conflicts), "upcoming": configured_count,
                "calendar_sources": self.world.connectors.calendar_source_ids(),
                "attendance_for": stamp.get("attendance_for") or self.world.connectors.calendar_owner_key(),
                "warnings": list(dict.fromkeys(warnings)), "put_off": put_off,
                "urgent_from": min((moment.isoformat() for moment in moments if moment > now_dt), default=""),  # of the next meeting, see tick_due()
            }
        return [], {"warnings": ["Calendar changed during both scans. Check again."]}

    def _wake_for_known_meetings(self, being_id: str, now: datetime, urgent_minutes: int, hours: int) -> None:
        """A calendar cannot be read. A reminder that waits for her next waking must not wait beyond its meeting."""
        with self.store.tx() as c:
            told, urgent_keys, promote = [], set(), []
            promoted_meetings: set[tuple[Any, Any, Any]] = set()
            owner = self.world.connectors.calendar_owner_key()
            rows = c.execute(
                "SELECT id, severity, detail, consumed_at, episode_id FROM life_signals "
                "WHERE being_id=? AND dedup_key LIKE 'cal_prep:%' "
                "AND (consumed_at IS NULL OR episode_id IS NOT NULL) "
                "ORDER BY severity DESC, consumed_at IS NOT NULL, id DESC",
                (being_id,),
            ).fetchall()
            # Pre-collect richest known details (location/description/attendees) per meeting slot
            # so promoting a sparse copy never loses location from an unavailable calendar.
            richest: dict[tuple[Any, Any, Any], dict[str, Any]] = {}
            for r in rows:
                with contextlib.suppress(KeyError, TypeError, ValueError):
                    d = json.loads(r["detail"])
                    if r["severity"] == "normal":
                        d = d.get("confirmed_as", d)
                    slot_k = (d.get("title"), d["start"], d.get("end"))
                    bucket = richest.setdefault(slot_k, {})
                    for fld in ("location", "description", "attendees"):
                        if d.get(fld) and len(str(d[fld])) > len(str(bucket.get(fld) or "")):
                            bucket[fld] = d[fld]
            # A read receipt can point to the same revision as an unread
            # correction. Promote the waiting row before consulting history.
            for row in rows:
                with contextlib.suppress(KeyError, TypeError, ValueError):  # a damaged record must not stop the calendar
                    raw_detail = json.loads(row["detail"])
                    detail = raw_detail
                    if row["severity"] == "normal":
                        if detail.get("prep_for", owner if row["consumed_at"] is None else None) != owner:
                            continue
                        detail = detail.get("confirmed_as", detail)
                    meeting, sources = (detail.get("title"), detail["start"], detail.get("end")), detail.get("calendar_sources")
                    if row["severity"] == "urgent":
                        urgent_keys.add(self._prep_key(detail, "urgent"))
                        told += [(meeting, sources)] * bool(sources)
                        continue
                    remaining = datetime.fromisoformat(detail["start"]) - now
                    if (timedelta() <= remaining <= timedelta(minutes=urgent_minutes) and remaining < timedelta(hours=hours)
                            and not self._calendar_revoked(detail)):
                        key = self._prep_key(detail, "urgent")
                        if key in urgent_keys or (row["episode_id"] is not None and row["consumed_at"] is None):
                            if row["consumed_at"] is None and row["episode_id"] is None and (key in urgent_keys or meeting in promoted_meetings):
                                c.execute("UPDATE life_signals SET consumed_at=?, dedup_key='' WHERE id=?", (utc_now(), row["id"]))
                            continue
                        if copy := next((one for one in told if one[0] == meeting and one[1] != sources), None):
                            told.remove(copy)  # his other calendar has it as well, and has just woken her
                            if row["consumed_at"] is None and row["episode_id"] is None:
                                c.execute("UPDATE life_signals SET consumed_at=?, dedup_key='' WHERE id=?", (utc_now(), row["id"]))
                            continue
                        enriched = dict(detail)
                        for fld, val in richest.get(meeting, {}).items():
                            if not enriched.get(fld):
                                enriched[fld] = val
                        enriched["minutes_until"] = math.ceil(remaining.total_seconds() / 60)
                        urgent_keys.add(key)
                        told += [(meeting, sources)] * bool(sources)
                        promoted_meetings.add(meeting)
                        if row["consumed_at"] is not None:
                            # Preserve the read receipt and queue the same
                            # urgent signal a successful scan would create.
                            promote.append(dict(enriched, _sources=sources or []))
                            continue
                        merged_detail = dict(raw_detail)
                        for fld in ("location", "description", "attendees", "minutes_until"):
                            if enriched.get(fld):
                                merged_detail[fld] = enriched[fld]
                        c.execute(
                            "UPDATE life_signals SET severity='urgent', dedup_key=?, summary=?, detail=? WHERE id=?",
                            (key, self._meeting_summary(enriched), json.dumps(merged_detail, ensure_ascii=False), row["id"]),
                        )
                        c.execute("UPDATE beings SET wake_requested_at=COALESCE(wake_requested_at, ?) WHERE id=?", (utc_now(), being_id))
            if promote:
                # Each existing alarm has already matched at most one
                # receipt above. Reusing it for every same-time meeting
                # here would hide distinct entries from the missing feed.
                self._calendar_signals(being_id, [], promote, urgent_minutes, 0, lambda: True, copies_matched=True)
                # Ensure no duplicate unconsumed NORMAL copy stays alongside the newly promoted URGENT signal
                for p_ev in promote:
                    pm = (p_ev.get("title"), p_ev["start"], p_ev.get("end"))
                    for stale_row in c.execute(
                        "SELECT id, detail FROM life_signals WHERE being_id=? AND severity='normal' "
                        "AND dedup_key LIKE 'cal_prep:%' AND consumed_at IS NULL AND episode_id IS NULL",
                        (being_id,),
                    ).fetchall():
                        with contextlib.suppress(KeyError, TypeError, ValueError):
                            sd = json.loads(stale_row["detail"])
                            sd = sd.get("confirmed_as", sd)
                            if (sd.get("title"), sd["start"], sd.get("end")) == pm:
                                c.execute("UPDATE life_signals SET consumed_at=?, dedup_key='' WHERE id=?", (utc_now(), stale_row["id"]))

    def _request_calendar_scan(self, being_id: str, *, retry_incomplete: bool = False) -> None:
        """Invalidate an in-flight result as well as the saved interval."""
        with self.store.tx() as c:
            self.store.kv_set(f"calendar_scan:{being_id}", uuid.uuid4().hex)
            watched = "FROM monitors WHERE being_id=? AND kind='calendar' AND enabled=1"
            rows = c.execute(f"SELECT id, last_state {watched}", (being_id,)).fetchall()
            c.execute(f"UPDATE monitors SET last_checked_at=NULL WHERE id IN (SELECT id {watched})", (being_id,))
            # If downtime outlasted the notification, allow one extra
            # attempt after a transient failure. The first check consumes
            # this flag even if the source remains unavailable.
            if retry_incomplete:
                for row in rows:
                    state = self._decode_monitor(row)["last_state"]
                    state["retry_incomplete"] = True
                    c.execute("UPDATE monitors SET last_state=? WHERE id=?", (json.dumps(state), row["id"]))

    def acknowledge_calendar(self, being_id: str, shown: list[int]) -> None:
        """Only delivered revisions supersede earlier cooldowns.

        Run inside the response checkpoint, with the alerts that she has just read. An intermediate change
        withdrawn while the resident slept must not trigger another wake.
        """
        marks = ",".join("?" for _ in shown)
        delivered = self.store.query(
            f"SELECT category, detail FROM life_signals WHERE id IN ({marks}) "
            "AND (dedup_key LIKE 'cal_prep:%' OR dedup_key LIKE 'cal_conflict:%')", tuple(shown),
        )
        if not delivered:
            return
        if self.store.kv_get(f"deferred_scan:{being_id}"):
            # A change made during the model call may have been suppressed
            # by the previous delivery's cooldown. Repeat the check on the
            # next heartbeat, even if a concurrent scan is just finishing.
            self._request_calendar_scan(being_id)

        def pair_key(conflict):
            return tuple(sorted(conflict[key].get("uid", "") for key in ("event_a", "event_b")))

        meetings = {}
        pairs = {}
        for row in delivered:
            data = json.loads(row["detail"])
            if row["category"] == "meeting_prep":
                meetings.setdefault(data.get("uid", ""), []).append(data)
            else:
                pairs.setdefault(pair_key(data), []).append(data)
        receipts = self.store.query(
            "SELECT id, category, detail FROM life_signals WHERE being_id=? AND consumed_at IS NOT NULL AND episode_id IS NOT NULL "
            f"AND id NOT IN ({marks}) AND (dedup_key LIKE 'cal_prep:%' OR dedup_key LIKE 'cal_conflict:%')", (being_id, *shown),
        )
        obsolete = []
        for receipt, old in _calendar_versions(receipts):
            if receipt["category"] == "meeting_prep":
                versions = [ev for ev in meetings.get(old.get("uid", ""), ()) if self._same_occurrence(old, ev)]
                changed = versions and all(self._prep_key(ev, "") != self._prep_key(old, "") for ev in versions)
            else:
                versions = [c for c in pairs.get(pair_key(old), ()) if self._same_conflict(old, c)]
                changed = versions and all(self._conflict_key(c) != self._conflict_key(old) for c in versions)
            if changed:
                obsolete.append((receipt["id"],))
        if obsolete:
            with self.store.tx() as c:
                c.executemany("UPDATE life_signals SET dedup_key='cal_history:' || id WHERE id=?", obsolete)

    def _calendar_signals(
        self, being_id: str, conflicts: list[dict[str, Any]], upcoming: list[dict[str, Any]],
        urgent_prep_mins: int, cooldown: int, still_current: Callable[[], bool], events: list[dict[str, Any]] | None = None,
        *, copies_matched: bool = False,
    ) -> list[dict[str, Any]]:
        def entries(one: dict[str, Any]) -> set[tuple[str, str, str]]:
            return {(ev.get("uid") or "", ev["title"], ev["start"]) for ev in ((one["event_a"], one["event_b"]) if "event_a" in one else (one,))}

        def place(one: dict[str, Any]) -> str:  # only a reminder names it
            return str(one.get("location") or "")[:200]

        emitted: list[dict[str, Any]] = []
        there = None if events is None else {(ev.get("uid") or "", ev["title"], ev["start"]) for ev in events}
        if conflicts or upcoming:
            self._upgrade_calendar_keys(being_id)
        told, known = [], []
        for row in self.store.query(
            "SELECT category, severity, detail, episode_id, dedup_key FROM life_signals WHERE being_id=? "
            "AND category IN ('calendar_conflict','meeting_prep') AND (episode_id IS NOT NULL OR consumed_at IS NULL)", (being_id,),
        ) if conflicts or upcoming else ():
            with contextlib.suppress(KeyError, TypeError, ValueError):  # a damaged record must not stop the calendar
                detail = json.loads(row["detail"])
                if row["category"] == "meeting_prep" or not row["dedup_key"].startswith("cal_over:"):  # an overlap that he has solved is news again
                    known.append((_meetings_in(detail), row["severity"], set(detail.get("calendar_sources") or ()), there is not None and not entries(detail) <= there, detail))
                told += [detail] * (row["category"] == "calendar_conflict" and row["episode_id"] is not None)

        renamed = {source for source, ids in (self.store.kv_get("calendar_ids") or {}).items() if "" in ids}

        def is_copy(entry: dict[str, Any], severity: str) -> bool:
            """She knows of it from another calendar, which cannot be read now. Or this one could not be read before, or it has got a new ID."""
            def version(ev: dict[str, Any]) -> tuple[int, str]:
                return ev.get("sequence", 0), ev.get("revision_time", "")

            meetings, own = _meetings_in(entry), set(entry.get("_sources") or ())
            last = max((before for one, *_, before in known if one == meetings and before.get("uid") == entry.get("uid")), key=version, default={})
            for one, how, sources, gone, before in known:
                if one != meetings or not sources or (how != "urgent" and severity == "urgent"):
                    continue
                if not (sources != own or own <= renamed or gone and place(before) == place(entry)):
                    continue
                # A higher revision can make an older mirror cease to
                # contribute details. A corrected room or joining link
                # must still get through if a different feed now wins. But a feed
                # that was away for a while says nothing new when it is back.
                if (entry.get("uid") and entry["uid"] == before.get("uid") and version(entry) > version(last)
                        and any(entry.get(k) and entry[k] != last.get(k) for k in ("location", "description", "attendees"))):
                    continue
                return True
            return False

        for conf in conflicts:
            if is_copy(conf, "normal"):
                continue
            a, b = conf["event_a"], conf["event_b"]
            dkey = self._conflict_key(conf)
            conf["calendar_sources"] = conf.pop("_sources", [])
            others = f", one of {crowd}" if (crowd := conf.pop("_crowd", 0)) else ""
            sig = self.record_signal(
                still_current=still_current,
                being_id=being_id,
                category="calendar_conflict",
                severity="normal" if any(self._repeats(one, conf, self.world.config.get_timezone()) for one in told) else "urgent",  # then it waits for her next waking
                title=f"Calendar conflict ({conf['overlap_minutes']}m overlap{others})",
                summary=wrap_untrusted_external(
                    "calendar",
                    f"'{a['title']}' ({self._event_time(a['start'])}) overlaps with "
                    f"'{b['title']}' ({self._event_time(b['start'])}) by {conf['overlap_minutes']} minutes.",
                ),
                detail=conf,
                dedup_key=dkey,
                cooldown_minutes=max(cooldown, 180),
                wake_if_urgent=True,
            )
            emitted.append(sig)

        for ev in upcoming:
            urgent = ev.pop("_retain_urgent", False) or int(ev["minutes_until"]) <= urgent_prep_mins
            sev = "urgent" if urgent else "normal"
            if not copies_matched and is_copy(ev, sev):
                continue
            dkey = self._prep_key(ev, sev)
            if sev == "normal" and self.store.query_one(
                "SELECT 1 FROM life_signals WHERE being_id=? AND dedup_key=? LIMIT 1",
                (being_id, self._prep_key(ev, "urgent")),
            ):
                continue
            if not urgent:
                ev["prep_for"] = self.world.connectors.calendar_owner_key()
            ev["calendar_sources"] = ev.pop("_sources", [])
            sig = self.record_signal(
                still_current=still_current,
                being_id=being_id,
                category="meeting_prep",
                severity=sev,
                title="Meeting preparation",
                summary=self._meeting_summary(ev),
                detail=ev,
                dedup_key=dkey,
                cooldown_minutes=max(cooldown, 90),
                wake_if_urgent=True,
            )
            emitted.append(sig)

        return emitted

    def _check_system_metric(
        self,
        being_id: str,
        name: str,
        cfg: dict[str, Any],
        cooldown: int,
        still_current: Callable[[], bool],
        prev_state: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        disk_warn, mem_warn, load_warn = _metric_thresholds(cfg, saved=True)
        disk_path = str(cfg.get("path") or self.world.config.home)
        usage = shutil.disk_usage(disk_path)
        disk_pct = round((usage.used / max(1, usage.total)) * 100.0, 1)
        mem_pct = _read_linux_mem_pct()
        load_1m = None
        if hasattr(os, "getloadavg"):
            try:
                load_1m = round(os.getloadavg()[0], 2)
            except OSError:
                load_1m = None

        issues: list[str] = []
        steps: dict[str, int] = {}
        warnings = []
        if "mem_pct_warn" in cfg and mem_pct is None:
            warnings.append("RAM usage unavailable on this host.")
        if load_warn > 0 and load_1m is None:
            warnings.append("CPU load unavailable on this host.")
        if disk_pct >= disk_warn:
            issues.append(f"Disk usage {disk_pct}% >= {disk_warn}% on {disk_path}")
            steps["Disk"] = int(disk_pct - disk_warn) // 4
        if mem_pct is not None and mem_pct >= mem_warn:
            issues.append(f"RAM usage {mem_pct}% >= {mem_warn}%")
            steps["RAM"] = int(mem_pct - mem_warn) // 4
        if load_warn > 0 and load_1m is not None and load_1m >= load_warn:
            issues.append(f"CPU load {load_1m} >= {load_warn}")
            steps["CPU"] = int(load_1m / load_warn).bit_length()  # twice as much, four times as much

        emitted: list[dict[str, Any]] = []
        # At its limit a value goes up and down all day. It is over when it is clearly below: three points for the disk and the memory, a fifth for the load.
        near = {"Disk": disk_pct > disk_warn - 3, "RAM": mem_pct is not None and mem_pct > mem_warn - 3, "CPU": load_1m is not None and load_1m > 0.8 * load_warn > 0}
        known = prev_state.get("known")
        if known is None:  # an earlier build has only noted what was above its limit at the last look, or a little below
            known = {**{one: int(one == "CPU") for one in prev_state.get("still") or ()}, **{str(one).split(" ")[0]: 99 for one in prev_state.get("issues") or ()}, **(prev_state.get("steps") or {})}
        # How bad it was, as far as she knows. Once it was a little below its limit, a little above it is no news, but a memory that fills up again is.
        known = {one: step if one in steps else min(step, 1) for one, step in known.items() if one in steps or near.get(one)}
        nothing_new = all(step <= known.get(one, -1) for one, step in steps.items())
        state = {"disk_pct": disk_pct, "mem_pct": mem_pct, "load_1m": load_1m, "issues": issues, "warnings": warnings,
                 "steps": steps, "known": {**known, **{one: max(step, known.get(one, 0)) for one, step in steps.items()}}}
        if issues:
            told = [json.loads(alert["detail"]).get("steps") or {} for alert in self._alerts_of(being_id, f"sys_metric:{name}", 24 * 60)]
            if nothing_new and all(any(one in earlier for earlier in told) for one in steps):
                return emitted, state  # he has heard of it when it was as bad or worse. On the way back it is no news
            sig = self.record_signal(
                still_current=still_current,
                being_id=being_id,
                category="metric_alert",
                severity="urgent",
                title=f"System health alert ({name})",
                summary="; ".join(issues),
                detail=state,
                dedup_key=f"sys_metric:{name}:" + "|".join(f"{one}{step}" for one, step in steps.items()),
                # A disk stays full for weeks, and so does the memory of some servers. He hears of it once a day, or when it has got worse or was over.
                cooldown_minutes=max(cooldown, 24 * 60) if nothing_new else cooldown,
                wake_if_urgent=True,
            )
            emitted.append(sig)
            if sig["deduped"]:  # it was over, and is back within the cooldown. If it stays, the first look after that tells it
                state["known"] = known
        elif not known:
            self._is_over(being_id, f"sys_metric:{name}", still_current)
        return emitted, state
